import argparse
import contextlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import market_clock
import signal_bot as bot
import strategy_sr as sr

ENV = ("SR_SESSION", "SR_WINDOW_NQ", "SR_WINDOW_GC", "SR_INCLUDE_4H")


def synthetic():
    idx = pd.date_range("2026-12-20 18:00", "2026-12-30 16:55", freq="5min", tz=sr.TZ)
    idx = idx[[market_clock.market_open(t.to_pydatetime()) for t in idx]]
    rng = np.random.default_rng(7)
    close = 10000 + np.cumsum(rng.normal(0, 8, len(idx)))
    opened = np.r_[close[0], close[:-1]]
    high = np.maximum(opened, close) + rng.uniform(0, 5, len(idx))
    low = np.minimum(opened, close) - rng.uniform(0, 5, len(idx))
    volume = rng.integers(100, 400, len(idx)).astype(float)
    volume[rng.random(len(idx)) < 0.2] *= 3
    return pd.DataFrame(dict(Open=opened, High=high, Low=low, Close=close, Volume=volume), index=idx)


class FullSessionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = synthetic()

    def setUp(self):
        clean = {k: "" for k in ENV}
        p = patch.dict(os.environ, clean)
        p.start()
        self.addCleanup(p.stop)

    def test_market_hours_and_dst(self):
        cases = [
            ("2026-12-27 22:55+00:00", False),  # Sunday 17:55 EST
            ("2026-12-27 23:00+00:00", True),   # Sunday 18:00 EST
            ("2026-07-05 21:55+00:00", False),  # Sunday 17:55 EDT
            ("2026-07-05 22:00+00:00", True),   # Sunday 18:00 EDT
            ("2026-12-28 21:55+00:00", True),
            ("2026-12-28 22:00+00:00", False),  # daily break
            ("2026-12-28 22:55+00:00", False),
            ("2026-12-28 23:00+00:00", True),
            ("2027-01-01 21:55+00:00", True),
            ("2027-01-01 22:00+00:00", False),  # Friday close
            ("2027-01-02 15:00+00:00", False),
        ]
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(market_clock.market_open(pd.Timestamp(value).to_pydatetime()), expected)

    def test_configuration(self):
        self.assertEqual(sr.session_config("NQ=F")[0], "full")
        self.assertEqual(sr.session_config("GC=F")[0], "full")
        os.environ["SR_SESSION"] = "morning"
        os.environ["SR_WINDOW_NQ"] = "18:00-02:00,09:30-12:00"
        self.assertEqual(sr.session_config("NQ=F"), ("custom", [(1080, 120), (570, 720)]))
        self.assertEqual(sr.session_config("GC=F"), ("morning", [(500, 660)]))
        os.environ["SR_WINDOW_GC"] = "full"
        self.assertEqual(sr.session_config("GC=F")[0], "full")
        os.environ["SR_WINDOW_NQ"] = "25:00-02:00"
        with self.assertRaises(ValueError):
            sr.session_config("NQ=F")
        os.environ["SR_WINDOW_NQ"] = ""
        os.environ["SR_SESSION"] = "bad"
        with self.assertRaises(ValueError):
            sr.session_config("NQ=F")

    def test_full_session_entries_exits_and_loss_limit(self):
        for symbol in ("NQ=F", "GC=F"):
            with self.subTest(symbol=symbol):
                trades = sr.run_strategy(self.data, symbol)
                self.assertGreater(len(trades), 0)
                entries = pd.to_datetime(trades.entry_time, utc=True).dt.tz_convert(sr.TZ)
                minutes = entries.dt.hour * 60 + entries.dt.minute
                self.assertTrue(((minutes > 18 * 60) | (minutes <= 16 * 60 + 30)).any())
                self.assertFalse(((minutes > 990) & (minutes <= 1080)).any())
                self.assertTrue(all(t.weekday() not in (5, 6) or (t.weekday() == 6 and t.hour >= 18) for t in entries))
                self.assertTrue(((entries.dt.hour >= 18) | (entries.dt.hour < 3)).any())
                closed = trades[trades.status == "closed"]
                for _, t in closed.iterrows():
                    start = pd.Timestamp(t.entry_time)
                    end = pd.Timestamp(t.exit_time)
                    # An exit at the session close belongs to the preceding session.
                    exit_session = (end - pd.Timedelta(minutes=5) + pd.Timedelta(hours=6)).date()
                    self.assertEqual(str(exit_session), t.session)
                    self.assertGreaterEqual(end, start)
                self.assertLessEqual((closed.R < 0).groupby(closed.session).sum().max(), 2)

    def test_custom_window_crosses_midnight(self):
        trades = sr.run_strategy(self.data, "GC=F", session="20:00-02:00")
        self.assertGreater(len(trades), 0)
        starts = pd.to_datetime(trades.bar_time, utc=True).dt.tz_convert(sr.TZ)
        self.assertTrue(((starts.dt.hour >= 20) | (starts.dt.hour < 2)).all())

    def test_overnight_signals_do_not_use_future_bars(self):
        cutoff = pd.Timestamp("2026-12-29 02:00", tz=sr.TZ)
        prefix = self.data[self.data.index + pd.Timedelta(minutes=5) <= cutoff]
        for symbol in ("NQ=F", "GC=F"):
            full = sr.run_strategy(self.data, symbol)
            part = sr.run_strategy(prefix, symbol)
            expected = full[pd.to_datetime(full.entry_time, utc=True) <= cutoff]
            cols = ["entry_time", "direction", "setup", "level_type", "level", "entry", "stop", "target"]
            pd.testing.assert_frame_equal(
                expected[cols].reset_index(drop=True), part[cols].reset_index(drop=True),
                check_dtype=False,
            )
            starts = pd.to_datetime(full.bar_time, utc=True).dt.tz_convert(sr.TZ)
            end = sr.tmin(sr.INSTR[sr.instrument_for(symbol)]["on_end"])
            overnight = (starts.dt.hour >= 18) | (starts.dt.hour * 60 + starts.dt.minute < end)
            self.assertFalse(full.loc[overnight, "level_type"].str.contains("ONH|ONL").any())

    def test_new_signal_remains_open_and_can_be_logged(self):
        # Stop the data immediately after an entry, as a live run would.
        all_trades = sr.run_strategy(self.data, "NQ=F")
        entry = pd.Timestamp(all_trades.iloc[0].entry_time).tz_convert("UTC")
        prefix = self.data[self.data.index + pd.Timedelta(minutes=5) <= entry]
        now = entry + pd.Timedelta(seconds=20)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sr.csv")
            args = argparse.Namespace(yf="NQ=F", period="60d", period_explicit=False,
                                      csv=None, log=path, lookback=1)
            data = prefix.copy()
            data.index = data.index.tz_convert("UTC")
            out = io.StringIO()
            with patch.object(bot, "fetch_5m", return_value=data), \
                 patch.object(pd.Timestamp, "now", return_value=now), \
                 patch.dict(os.environ, {"DISCORD_WEBHOOK_URL": "", "TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""}), \
                 contextlib.redirect_stdout(out):
                bot.check_sr(args)
                bot.check_sr(args)
            log = bot.read_sr_log(path)
            self.assertEqual(len(log), 1)
            self.assertEqual(log.iloc[0].status, "open")
            self.assertEqual(out.getvalue().count("SIGNAL "), 1)

    def test_closed_market_skips_without_fetching_or_writing(self):
        now = pd.Timestamp("2027-01-02 12:00", tz=sr.TZ).tz_convert("UTC")
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sr.csv")
            argv = ["signal_bot.py", "--yf", "NQ=F", "--once", "--log", path]
            with patch.object(sys, "argv", argv), \
                 patch.object(bot, "load_dotenv"), \
                 patch.object(bot, "market_open", return_value=False), \
                 patch.object(bot, "fetch_5m", side_effect=AssertionError("must not fetch")), \
                 patch.dict(os.environ, {"DISCORD_WEBHOOK_URL": "", "TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""}), \
                 contextlib.redirect_stdout(io.StringIO()):
                bot.main()
                args = argparse.Namespace(yf="NQ=F", csv=None, log=path)
                with patch.object(bot, "DRY_RUN", False), patch.object(pd.Timestamp, "now", return_value=now):
                    bot.check_sr(args)
            self.assertFalse(os.path.exists(path))

    def test_workflow_precheck_writes_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = os.path.join(tmp, "out")
            for opened, manual, expected in [(False, "false", "false"), (True, "false", "true"), (False, "true", "true")]:
                Path(output).write_text("")
                with patch.object(sys, "argv", ["market_clock.py", "--workflow"]), \
                     patch.object(market_clock, "market_open", return_value=opened), \
                     patch.dict(os.environ, {"GITHUB_OUTPUT": output, "RUN_MANUAL": manual}), \
                     contextlib.redirect_stdout(io.StringIO()):
                    market_clock.main()
                self.assertEqual(Path(output).read_text(), f"run={expected}\n")


if __name__ == "__main__":
    unittest.main()
