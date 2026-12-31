import argparse
import contextlib
import csv
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import research
import signal_bot as bot

FAKE = "https://discord.com/api/webhooks/123/FAKE_TEST_TOKEN"


class Response(io.BytesIO):
    def __init__(self, headers=None):
        super().__init__(b"{}")
        self.headers = headers or {}


def http_error(code, body=b"", headers=None):
    return urllib.error.HTTPError(FAKE, code, "error", headers or {}, io.BytesIO(body))


class BotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = str(Path(self.tmp.name) / "signals.csv")
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.dict(os.environ, {
            "DISCORD_WEBHOOK_URL": FAKE,
            "TELEGRAM_BOT_TOKEN": "",
            "TELEGRAM_CHAT_ID": "",
        }))
        self.sleep = self.stack.enter_context(patch.object(bot.time, "sleep"))
        self.output = io.StringIO()
        self.stack.enter_context(contextlib.redirect_stdout(self.output))
        self.stack.enter_context(contextlib.redirect_stderr(self.output))
        self.stack.enter_context(patch.object(bot, "DRY_RUN", False))
        bot._discord_next_send = 0.0
        bot._delivery_failed = False
        bot._discord_failed = False
        self.requests = []
        self.responses = []

        def fake_open(req, timeout=None):
            self.requests.append(req)
            if self.responses:
                item = self.responses.pop(0)
                if isinstance(item, Exception):
                    raise item
                return item
            return Response()

        self.stack.enter_context(patch.object(bot.urllib.request, "urlopen", side_effect=fake_open))

    def scenario(self, symbol="NQ=F", when="2026-12-30 10:00"):
        end = pd.Timestamp(when, tz=research.NY).tz_convert("UTC")
        idx = pd.date_range(end=end, periods=420, freq="15min")
        close = pd.Series(range(420), dtype=float) + 1000
        df = pd.DataFrame({
            "open": close.values, "high": close.values + 2,
            "low": close.values - 2, "close": close.values,
            "volume": [1000.0] * 420,
        }, index=idx)
        d, feats, _ = research.build_factors(df)
        self.now = end + pd.Timedelta(minutes=16)
        self.df = df
        factors = {"RSI(14)": pd.Series(["(45.0, 55.0]"] * len(df), index=idx)}
        self.data = (d, factors, False)
        self.rules = {"source": symbol, "interval": "15m", "rules": [{
            "factor": "RSI(14)", "bucket": "(45, 55]", "side": "LONG",
            "horizon": 4, "cost": 0.5, "test_net": 1.5, "test_t": 1.2,
        }]}
        self.args = argparse.Namespace(yf=symbol, interval="15m", period="30d",
                                       log=self.log, lookback=1)
        return d

    def run_check(self):
        original = pd.Timestamp.now
        now = self.now

        def frozen(tz=None):
            return now.tz_convert(tz) if tz else now.tz_localize(None)

        with patch.object(bot, "fetch_closed_bars", return_value=self.df), \
             patch.object(research, "build_factors", return_value=self.data), \
             patch.object(pd.Timestamp, "now", side_effect=frozen):
            bot.check_once(self.args, self.rules)

    def test_discord_request_and_legacy_bucket(self):
        self.scenario()
        os.environ["DISCORD_WEBHOOK_URL"] = "  " + FAKE + "?thread_id=456\n"
        self.run_check()
        self.assertEqual(len(self.requests), 1)
        req = self.requests[0]
        self.assertEqual(req.get_method(), "POST")
        self.assertIn("thread_id=456", req.full_url)
        self.assertIn("wait=true", req.full_url)
        self.assertEqual(req.get_header("Content-type"), "application/json")
        self.assertTrue(req.get_header("User-agent"))
        payload = json.loads(req.data)
        self.assertIn("SIGNAL LONG NQ=F", payload["content"])
        self.assertIn("Bar closed 2026-12-30 10:15 New York time", payload["content"])
        self.assertIn("detected 1 min", payload["content"])
        self.run_check()
        self.assertEqual(len(self.requests), 1)

    def test_rate_limit_retries(self):
        self.responses = [
            http_error(429, b'{"retry_after": 1.5}'),
            http_error(429, b"not json", {"Retry-After": "2"}),
            Response({"X-RateLimit-Remaining": "0", "X-RateLimit-Reset-After": "3"}),
        ]
        self.assertTrue(bot.notify("hello"))
        self.assertEqual(len(self.requests), 3)
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [1.5, 2.0])
        bot.notify("next")
        self.assertGreater(self.sleep.call_args_list[-1].args[0], 2)

    def test_permanent_errors_are_reported_without_secret(self):
        for code in (400, 401, 403, 404):
            self.requests.clear()
            self.responses = [http_error(code, json.dumps({"message": FAKE}).encode())]
            self.assertFalse(bot.notify("hello"))
            self.assertEqual(len(self.requests), 1)
            self.assertIn(f"HTTP {code}", self.output.getvalue())
        self.assertNotIn("FAKE_TEST_TOKEN", self.output.getvalue())

    def test_network_and_server_errors_retry(self):
        self.responses = [
            urllib.error.URLError(FAKE),
            http_error(503),
            TimeoutError(FAKE),
            OSError(FAKE),
        ]
        self.assertFalse(bot.notify("hello"))
        self.assertEqual(len(self.requests), 4)
        self.assertNotIn("FAKE_TEST_TOKEN", self.output.getvalue())

    def test_long_rate_limit_defers(self):
        self.responses = [http_error(429, b'{"retry_after": 120}')]
        self.assertFalse(bot.notify("hello"))
        self.assertEqual(len(self.requests), 1)
        self.sleep.assert_not_called()

    def test_invalid_webhook_and_long_message(self):
        os.environ["DISCORD_WEBHOOK_URL"] = "not-a-webhook-FAKE_TEST_TOKEN"
        self.assertFalse(bot.notify("hello"))
        self.assertEqual(self.requests, [])
        self.assertNotIn("FAKE_TEST_TOKEN", self.output.getvalue())
        os.environ["DISCORD_WEBHOOK_URL"] = FAKE
        self.assertTrue(bot.notify("x" * 4100))
        chunks = [json.loads(r.data)["content"] for r in self.requests]
        self.assertEqual("".join(chunks), "x" * 4100)
        self.assertTrue(all(0 < len(c) <= 2000 for c in chunks))

    def test_failed_signal_is_retried_without_duplicate_telegram(self):
        self.scenario()
        os.environ["TELEGRAM_BOT_TOKEN"] = "fake"
        os.environ["TELEGRAM_CHAT_ID"] = "fake"
        self.responses = [Response(), http_error(404)]
        self.run_check()
        log = bot.read_log(self.log)
        self.assertEqual(len(bot.pending_items(log.discord_pending.iloc[0])), 1)
        self.requests.clear()
        self.run_check()
        self.assertEqual(len(self.requests), 1)
        self.assertIn("discord.com", self.requests[0].full_url)
        self.assertIn("Delayed alert", json.loads(self.requests[0].data)["content"])
        self.assertEqual(bot.read_log(self.log).discord_pending.iloc[0], "")
        self.run_check()
        self.assertEqual(len(self.requests), 1)

    def test_expired_pending_signal_is_not_sent(self):
        self.scenario()
        self.responses = [http_error(404)]
        self.run_check()
        self.now += pd.Timedelta(hours=3)
        self.requests.clear()
        self.run_check()
        # The same latest bar has already been logged; only its pending delivery remains.
        self.assertEqual(self.requests, [])
        self.assertEqual(bot.read_log(self.log).discord_pending.iloc[0], "")

    def legacy_row(self, df, pos, symbol):
        return dict(bar_time=df.index[pos].isoformat(), symbol=symbol, factor="RSI(14)",
                    bucket="(45, 55]", side="LONG", entry=float(df.close.iloc[pos]),
                    horizon=4, exit="", gross="", net="", status="open")

    def test_legacy_log_and_symbol_isolation(self):
        d = self.scenario()
        old_cols = bot.LOG_COLS[:-1]
        rows = [self.legacy_row(d, -10, "NQ=F"), self.legacy_row(d, -10, "GC=F")]
        with open(self.log, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=old_cols)
            w.writeheader()
            w.writerows(rows)
        bot.resolve_open(self.log, d, 0.5, symbol="NQ=F")
        log = bot.read_log(self.log)
        self.assertEqual(list(log.status), ["closed", "open"])
        self.assertTrue(bot.already_logged(self.log, d.index[-10].isoformat(), "RSI(14)",
                                          "(45.0, 55.0]", "NQ=F"))
        bot.append_log(self.log, self.legacy_row(d, -1, "GC=F"))
        self.assertEqual(list(pd.read_csv(self.log).columns), bot.LOG_COLS)
        bot.resolve_open(self.log, d, 1.0, symbol="GC=F")
        self.assertEqual(list(bot.read_log(self.log).status), ["closed", "closed", "open"])

    def test_symbols_do_not_suppress_each_other(self):
        d = self.scenario()
        bot.append_log(self.log, self.legacy_row(d, -1, "GC=F"))
        self.run_check()
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(list(bot.read_log(self.log).symbol), ["GC=F", "NQ=F"])

    def test_futures_daily_close(self):
        self.scenario(when="2026-12-30 16:00")
        self.run_check()
        self.assertEqual(self.requests, [])
        self.scenario(when="2026-12-30 18:00")
        self.run_check()
        self.assertEqual(len(self.requests), 1)

    def test_dst_evening(self):
        for day in ("2026-03-08", "2026-11-01"):
            if os.path.exists(self.log):
                os.remove(self.log)
            self.requests.clear()
            self.scenario(when=day + " 19:00")
            self.run_check()
            self.assertEqual(len(self.requests), 1)

    def test_stale_data(self):
        self.scenario()
        self.now += pd.Timedelta(hours=2)
        self.run_check()
        self.assertEqual(self.requests, [])

    def test_dry_run_does_not_send_or_change_log(self):
        d = self.scenario()
        bot.append_log(self.log, self.legacy_row(d, -10, "NQ=F"))
        before = Path(self.log).read_bytes()
        rules = Path(self.tmp.name) / "rules.json"
        rules.write_text(json.dumps(self.rules))
        real_check = bot.check_once

        def checked(args, data):
            self.args = args
            self._inner_check(args, data)

        def inner(args, data):
            with patch.object(bot, "fetch_closed_bars", return_value=self.df), \
                 patch.object(research, "build_factors", return_value=self.data), \
                 patch.object(pd.Timestamp, "now", return_value=self.now):
                real_check(args, data)
        self._inner_check = inner
        with patch.object(sys, "argv", ["signal_bot.py", "--yf", "NQ=F", "--rules", str(rules),
                                       "--log", self.log, "--dry-run", "--strategy", "research"]), \
             patch.object(bot, "check_once", side_effect=checked):
            bot.main()
        self.assertEqual(self.requests, [])
        self.assertEqual(Path(self.log).read_bytes(), before)
        self.assertIn("[dry run] Discord payload:", self.output.getvalue())

    def test_cli_failures(self):
        self.scenario()
        rules = Path(self.tmp.name) / "rules.json"
        rules.write_text(json.dumps(self.rules))
        base = ["signal_bot.py", "--yf", "NQ=F", "--rules", str(rules), "--log", self.log, "--strategy", "research"]
        with patch.object(bot, "load_dotenv"):
            with patch.object(sys, "argv", base + ["--test-alert"]):
                os.environ["DISCORD_WEBHOOK_URL"] = ""
                with self.assertRaises(SystemExit) as e:
                    bot.main()
                self.assertNotEqual(e.exception.code, 0)
                os.environ["DISCORD_WEBHOOK_URL"] = FAKE
                self.responses = [http_error(404)]
                with self.assertRaises(SystemExit) as e:
                    bot.main()
                self.assertEqual(e.exception.code, 1)
            with patch.object(sys, "argv", base + ["--once"]), \
                 patch.object(bot, "check_once", side_effect=RuntimeError("no data")), \
                 patch.object(bot.traceback, "print_exc"):
                with self.assertRaises(SystemExit) as e:
                    bot.main()
                self.assertEqual(e.exception.code, 1)
        self.args.yf = "GC=F"
        self.args.rules = str(rules)
        with self.assertRaises(SystemExit):
            bot.validate_rules(self.args, self.rules)

    def test_dotenv(self):
        path = Path(self.tmp.name) / ".env"
        path.write_text('DISCORD_WEBHOOK_URL="' + FAKE + '"\n')
        os.environ["DISCORD_WEBHOOK_URL"] = ""
        bot.load_dotenv(path)
        self.assertEqual(os.environ["DISCORD_WEBHOOK_URL"], FAKE)
        os.environ["DISCORD_WEBHOOK_URL"] = "existing"
        bot.load_dotenv(path)
        self.assertEqual(os.environ["DISCORD_WEBHOOK_URL"], "existing")


if __name__ == "__main__":
    unittest.main()
