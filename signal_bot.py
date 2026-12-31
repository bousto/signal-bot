#!/usr/bin/env python3
"""
signal_bot.py - watches for the factor rules that survived research.py and ALERTS you.

It does NOT place trades. On every newly closed bar it:
  1. downloads recent bars (Yahoo),
  2. rebuilds the exact same factors research.py uses,
  3. checks the latest closed bar against each rule in rules.json,
  4. sends an alert (console + optional Telegram / Discord) and logs it to signals.csv,
  5. scores older logged signals once their hold period is over (paper-trade forward test).

Usage:
  python research.py --yf NQ=F --interval 15m --period 60d --horizon 4 --cost 0.5   # makes rules.json
  python signal_bot.py --yf NQ=F --interval 15m --period 30d                         # runs forever
  python signal_bot.py --yf NQ=F --interval 15m --period 30d --once                  # single check (cron)
  python signal_bot.py --yf NQ=F --interval 15m --period 30d --test-alert            # test notifications
  add --dry-run to print Discord payloads without sending or saving

Optional environment variables for alerts:
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, DISCORD_WEBHOOK_URL
"""
import argparse
import http.client
import csv
import json
import math
import os
import re
import shutil
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import pandas as pd

import research
import strategy_sr
from market_clock import market_open

NY = research.NY
LOG_COLS = ["bar_time", "symbol", "factor", "bucket", "side", "entry", "horizon",
            "exit", "gross", "net", "status", "discord_pending"]


# ---------------------------------------------------------------- helpers
def interval_minutes(interval):
    if interval.endswith("m"):
        return int(interval[:-1])
    if interval.endswith("h"):
        return int(interval[:-1]) * 60
    sys.exit("Only minute/hour intervals (e.g. 5m, 15m, 1h) are supported.")


def session_of(ts):
    """Same session definition research.py uses (futures day rolls at 18:00 ET)."""
    return (ts.tz_convert(NY) + pd.Timedelta(hours=6)).date()


def fetch_closed_bars(symbol, interval, period):
    df = None
    for attempt in range(3):
        try:
            df = research.load_yf(symbol, interval, period)
            break
        except (Exception, SystemExit) as e:
            print(f"[fetch attempt {attempt + 1}/3 failed] {e}", file=sys.stderr)
            time.sleep(5 * (attempt + 1))
    if df is None:
        raise RuntimeError("Could not download data from Yahoo after 3 tries.")
    # Yahoo includes the bar that is still forming - drop it.
    bar_len = pd.Timedelta(minutes=interval_minutes(interval))
    now = pd.Timestamp.now(tz="UTC")
    return df[df.index + bar_len <= now]


def load_rules(path):
    if not os.path.exists(path):
        sys.exit(f"{path} not found. Run research.py first to create it.")
    with open(path) as fh:
        data = json.load(fh)
    if not data.get("rules"):
        sys.exit("rules.json has no surviving rules. Nothing to watch for - that is an honest result.")
    return data


# ---------------------------------------------------------------- alerts
DRY_RUN = False
USER_AGENT = "DiscordBot (https://github.com/bousto/signal-bot, 1.0)"
_discord_next_send = 0.0
_delivery_failed = False
_discord_failed = False


class DeliveryError(RuntimeError):
    """A notification error whose message never contains a credential."""


def load_dotenv(path=".env"):
    """Load simple KEY=VALUE entries for local runs; real environment wins."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8-sig") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].lstrip()
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            key, value = key.strip(), value.strip()
            if key not in ("DISCORD_WEBHOOK_URL", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
             "STRATEGY", "SR_SESSION", "SR_WINDOW_NQ", "SR_WINDOW_GC", "SR_INCLUDE_4H"):
                continue
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            if not os.getenv(key):
                os.environ[key] = value


def discord_webhook():
    hook = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
    if not hook:
        return ""
    try:
        p = urllib.parse.urlsplit(hook)
        valid_host = (p.hostname or "").lower() in {
            "discord.com", "discordapp.com", "ptb.discord.com", "canary.discord.com",
            "ptb.discordapp.com", "canary.discordapp.com",
        }
        valid = (p.scheme == "https" and valid_host and not p.username and not p.password
                 and p.port in (None, 443) and not p.fragment
                 and re.fullmatch(r"/api/(?:v\d+/)?webhooks/\d+/[A-Za-z0-9_-]+/?", p.path)
                 and not any(c.isspace() or ord(c) < 32 for c in hook))
    except ValueError:
        valid = False
    if not valid:
        raise DeliveryError(
            "DISCORD_WEBHOOK_URL is not a valid Discord webhook URL. "
            "Copy the full URL from Discord channel settings > Integrations > Webhooks. "
            "A bot token or channel URL will not work."
        )
    p = urllib.parse.urlsplit(hook)
    query = [(k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True) if k != "wait"]
    query.append(("wait", "true"))
    return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path.rstrip("/"), urllib.parse.urlencode(query), ""))


def discord_payloads(text):
    """Split messages at Discord's 2,000-character limit."""
    chunks = []
    remaining = text
    while len(remaining) > 2000:
        cut_at = remaining.rfind("\n", 0, 2000)
        if cut_at < 1000:
            cut_at = 2000
        chunks.append(remaining[:cut_at])
        remaining = remaining[cut_at:]
        if remaining.startswith("\n"):
            remaining = remaining[1:]
    if remaining or not chunks:
        chunks.append(remaining)
    return [{"content": chunk, "allowed_mentions": {"parse": []}} for chunk in chunks]


def _seconds(value):
    try:
        n = float(value)
        return n if math.isfinite(n) and n >= 0 else None
    except (TypeError, ValueError):
        return None


def _post(url, payload, as_json, discord=False):
    global _discord_next_send
    headers = {"User-Agent": USER_AGENT}
    if as_json:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    else:
        data = urllib.parse.urlencode(payload).encode()

    attempts = 4
    for attempt in range(attempts):
        if discord and _discord_next_send:
            wait = _discord_next_send - time.monotonic()
            if wait > 0:
                if wait > 60:
                    raise DeliveryError(f"Discord rate limit requires waiting {wait:.1f}s; try again later.")
                time.sleep(wait)
            _discord_next_send = 0.0
        delay = float(2 ** attempt)
        error = ""
        retry = False
        try:
            req = urllib.request.Request(url, data=data, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=15) as response:
                response.read()
                h = response.headers or {}
                if discord and h.get("X-RateLimit-Remaining") == "0":
                    reset = _seconds(h.get("X-RateLimit-Reset-After"))
                    if reset is not None:
                        _discord_next_send = time.monotonic() + reset
                return
        except urllib.error.HTTPError as e:
            code = e.code
            try:
                body = e.read(4096).decode("utf-8", errors="replace")
            except Exception:
                body = ""
            finally:
                e.close()
            h = e.headers or {}
            detail = {}
            try:
                parsed = json.loads(body)
                if isinstance(parsed, dict):
                    detail = parsed
            except ValueError:
                pass

            hints = {
                400: "Discord rejected the message payload." if discord else "The service rejected the message.",
                401: "Authentication failed; check the configured credentials.",
                403: "Access forbidden; check the webhook and its channel permissions." if discord else "Access forbidden.",
                404: "Webhook not found or deleted; copy a new webhook URL from Discord." if discord else "Notification endpoint not found.",
                429: "Rate limited.",
            }
            error = f"HTTP {code}: {hints.get(code, 'Notification request failed.')}"
            if code == 403 and "1010" in body:
                error = "HTTP 403: Cloudflare blocked the request (error 1010)."
            if isinstance(detail.get("code"), int):
                error += f" (API code {detail['code']})"

            if code == 429:
                retry = True
                wait = _seconds(detail.get("retry_after"))
                if wait is None:
                    wait = _seconds(h.get("Retry-After"))
                if wait is not None:
                    delay = wait
            elif code in (500, 502, 503, 504):
                retry = True
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException, OSError) as e:
            # Exception text can contain the webhook URL or Telegram token.
            error = f"Network error ({type(e).__name__})."
            retry = True
        except (ValueError, TypeError) as e:
            raise DeliveryError(f"Invalid notification request ({type(e).__name__}).") from None

        if not retry or attempt == attempts - 1:
            raise DeliveryError(error + (f" (after {attempt + 1} attempts)" if attempt else "")) from None
        if delay > 60:
            if discord:
                _discord_next_send = time.monotonic() + delay
            raise DeliveryError(error + f" Server requested a {delay:.1f}s wait; not retrying in this run.") from None
        print(f"[notification retry] {error} Retrying in {delay:.2f}s.", file=sys.stderr)
        time.sleep(delay)


def send_discord(text):
    global _delivery_failed, _discord_failed
    try:
        hook = discord_webhook()
        if not hook:
            return True
        for payload in discord_payloads(text):
            if DRY_RUN:
                print("[dry run] Discord payload: " + json.dumps(payload), flush=True)
            else:
                _post(hook, payload, as_json=True, discord=True)
        return True
    except Exception as e:
        _delivery_failed = True
        _discord_failed = True
        detail = str(e) if isinstance(e, DeliveryError) else type(e).__name__
        print(f"[discord failed] {detail}", file=sys.stderr)
        return False


def notify(text):
    global _delivery_failed
    print(text, flush=True)
    if DRY_RUN:
        for payload in discord_payloads(text):
            print("[dry run] Discord payload: " + json.dumps(payload), flush=True)
        return True

    ok = True
    tok = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if tok and chat:
        try:
            _post(f"https://api.telegram.org/bot{tok}/sendMessage",
                  {"chat_id": chat, "text": text}, as_json=False)
        except Exception as e:
            ok = False
            _delivery_failed = True
            detail = str(e) if isinstance(e, DeliveryError) else type(e).__name__
            print(f"[telegram failed] {detail}", file=sys.stderr)
    discord_ok = send_discord(text)
    return ok and discord_ok


# ---------------------------------------------------------------- logging / scoring
def read_log(path):
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return pd.DataFrame(columns=LOG_COLS)
    log = pd.read_csv(path)
    if "discord_pending" not in log.columns:
        log["discord_pending"] = ""
    log["discord_pending"] = log["discord_pending"].fillna("").astype(object)
    return log


def write_log(path, log):
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".signals-", suffix=".csv", dir=directory)
    try:
        with os.fdopen(fd, "w", newline="") as fh:
            log.to_csv(fh, index=False)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def append_log(path, row):
    row = dict(row)
    row.setdefault("discord_pending", "")
    if os.path.exists(path) and os.path.getsize(path) == 0:
        os.remove(path)
    if os.path.exists(path):
        with open(path, newline="") as fh:
            header = next(csv.reader(fh), [])
        if header != LOG_COLS:
            if set(header) - set(LOG_COLS):
                raise ValueError(f"{path} has unexpected columns; refusing to overwrite it.")
            write_log(path, read_log(path)[LOG_COLS])
    new = not os.path.exists(path)
    with open(path, "a", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=LOG_COLS)
        if new:
            w.writeheader()
        w.writerow(row)
        fh.flush()


_NUMERIC_INTERVAL = re.compile(r"^\s*([\[(])\s*([^,]+),\s*([^\]\)]+)\s*([\])])\s*$")


def bucket_key(value):
    """Treat pandas 2 '(0, 30]' and pandas 3 '(0.0, 30.0]' as the same bucket."""
    if not isinstance(value, str):
        return None
    m = _NUMERIC_INTERVAL.match(value)
    if m:
        try:
            return (m.group(1), float(m.group(2)), float(m.group(3)), m.group(4))
        except ValueError:
            pass
    return value


def already_logged(path, bar_time, factor, bucket, symbol=None):
    if not os.path.exists(path):
        return False
    log = read_log(path)
    if log.empty:
        return False
    keys = log.bucket.map(bucket_key)
    hit = (log.bar_time == bar_time) & (log.factor == factor) & keys.map(lambda k: k == bucket_key(bucket))
    if symbol is not None:
        hit &= log.symbol == symbol
    return bool(hit.any())


def pending_items(value):
    if not isinstance(value, str) or not value:
        return []
    return json.loads(value)


def encode_pending(items):
    return json.dumps(items) if items else ""


def notify_record(text, kind, expires=None):
    global _discord_failed
    _discord_failed = False
    notify(text)
    if _discord_failed:
        return [{"kind": kind, "text": text, "expires": expires}]
    return []


def retry_pending(path, symbol):
    """Retry only Discord messages that previously failed for this symbol."""
    if not os.path.exists(path):
        return
    log = read_log(path)
    changed = False
    now = pd.Timestamp.now(tz="UTC")
    for i, row in log[log.symbol == symbol].iterrows():
        items = pending_items(row.discord_pending)
        if not items:
            continue
        remaining = []
        unavailable = False
        for item in items:
            if item.get("expires") and now >= pd.Timestamp(item["expires"]):
                print(f"[discord] Dropped an undelivered signal whose holding period ended: "
                      f"{row.symbol} {row.factor} at {row.bar_time}", file=sys.stderr)
                continue
            if not os.getenv("DISCORD_WEBHOOK_URL", "").strip() and not DRY_RUN:
                global _delivery_failed
                _delivery_failed = True
                print("[discord failed] Undelivered messages remain, but DISCORD_WEBHOOK_URL is not set.",
                      file=sys.stderr)
                remaining.append(item)
                continue
            if unavailable:
                remaining.append(item)
                continue
            text = "(Delayed alert: retrying a previous Discord delivery)\n" + item["text"]
            if DRY_RUN:
                notify(text)
                success = True
            else:
                success = send_discord(text)
            if not success:
                unavailable = True
                remaining.append(item)
        if remaining != items:
            log.at[i, "discord_pending"] = encode_pending(remaining)
            # Save each delivered message immediately to reduce duplicate retries after a crash.
            write_log(path, log)
            changed = True
    return changed


def resolve_open(path, df, cost_default, symbol=None, rules=None):
    """Score logged signals whose hold period is over."""
    if not os.path.exists(path):
        return
    log = read_log(path)
    for col in ("exit", "gross", "net"):
        log[col] = pd.to_numeric(log[col], errors="coerce").astype(float)
    log["status"] = log["status"].astype(object)
    changed = False
    for i, row in log[log.status == "open"].iterrows():
        if symbol is not None and row.symbol != symbol:
            continue
        pos = df.index.get_indexer([pd.Timestamp(row.bar_time)])[0]
        if pos < 0:
            continue
        j = pos + int(row.horizon)
        if j >= len(df):
            continue
        cost = cost_default
        for r in rules or []:
            if (r["factor"] == row.factor and bucket_key(r["bucket"]) == bucket_key(row.bucket)
                    and r["side"] == row.side and int(r["horizon"]) == int(row.horizon)):
                cost = float(r["cost"])
                break
        sign = 1 if row.side == "LONG" else -1
        exit_px = float(df.close.iloc[j])
        gross = sign * (exit_px - float(row.entry))
        log.loc[i, ["exit", "gross", "net", "status"]] = [exit_px, gross, gross - cost, "closed"]
        changed = True
        text = (f"RESULT {row.side} {row.symbol} {row.factor} [{row.bucket}] "
                f"entry {row.entry:.2f} -> exit {exit_px:.2f} | net {gross - cost:+.2f} pts")
        items = pending_items(row.discord_pending)
        items += notify_record(text, "result")
        log.at[i, "discord_pending"] = encode_pending(items)
    if changed:
        write_log(path, log)


def print_summary(path):
    if not os.path.exists(path):
        return
    log = read_log(path)
    done = log[log.status == "closed"]
    if len(done):
        print(f"[forward test] {len(done)} closed signals | avg net {done.net.mean():+.2f} pts | "
              f"win rate {100 * (done.net > 0).mean():.0f}% | total {done.net.sum():+.2f} pts")


# ---------------------------------------------------------------- core check
def check_once(args, rules_data):
    symbol = args.yf
    interval = args.interval
    df = fetch_closed_bars(symbol, interval, args.period)
    if len(df) < 400:
        raise RuntimeError(f"Only {len(df)} bars - need ~400+ for indicators (vol regime needs 300). "
                           "Use a longer --period.")
    d, feats, _ = research.build_factors(df)
    last_ts = d.index[-1]
    bar_min = interval_minutes(interval)

    for r in rules_data["rules"]:
        if r["factor"] not in feats:
            print(f"WARNING: factor {r['factor']!r} is unavailable for this data; this rule cannot fire. "
                  "Yahoo data has no bid/ask volume for real order-flow rules.", file=sys.stderr)

    retry_pending(args.log, symbol)
    resolve_open(args.log, d, rules_data["rules"][0]["cost"], symbol=symbol, rules=rules_data["rules"])

    # age check: don't alert on stale data (market closed / Yahoo lag)
    age_min = (pd.Timestamp.now(tz="UTC") - last_ts).total_seconds() / 60
    if age_min > bar_min * 3:
        print(f"[{datetime.now():%H:%M:%S}] latest bar is {age_min:.0f} min old - market closed or data delayed.")
        return

    sent = 0
    # Scan the last `lookback` closed bars (not just the newest) so a delayed
    # GitHub Actions run doesn't silently skip a bar. Already-logged signals are ignored.
    first = max(0, len(d) - max(1, args.lookback))
    for pos in range(first, len(d)):
        bar_ts = d.index[pos]
        for r in rules_data["rules"]:
            s = feats.get(r["factor"])
            if s is None or bucket_key(s.iloc[pos]) != bucket_key(r["bucket"]):
                continue
            # research.py skipped trades whose hold crosses into the next session, so do the same
            exit_ts = bar_ts + pd.Timedelta(minutes=bar_min * r["horizon"])
            exit_close = exit_ts + pd.Timedelta(minutes=bar_min)
            if session_of(exit_ts) != session_of(bar_ts):
                continue
            if symbol in ("NQ=F", "MNQ=F", "GC=F", "MGC=F", "ES=F", "MES=F"):
                # CME futures pause daily at 17:00 ET. The exit is the close of the final held bar.
                local_start = bar_ts.tz_convert(NY)
                close_local = local_start.normalize() + pd.Timedelta(hours=17)
                if local_start.hour >= 18:
                    close_local = (local_start.tz_localize(None).normalize() + pd.Timedelta(days=1, hours=17)).tz_localize(NY)
                if local_start >= close_local or exit_close > close_local:
                    continue
            bar_age = (pd.Timestamp.now(tz="UTC") - bar_ts).total_seconds() / 60
            if bar_age > bar_min * (3 + max(1, args.lookback) - 1):
                print(f"Skipping stale {symbol} bar from {bar_ts.tz_convert(NY):%Y-%m-%d %H:%M} New York time.")
                continue
            key_time = bar_ts.isoformat()
            if already_logged(args.log, key_time, r["factor"], r["bucket"], symbol=symbol):
                continue
            entry = float(d.close.iloc[pos])
            close_ts = bar_ts + pd.Timedelta(minutes=bar_min)
            behind = max(0, (pd.Timestamp.now(tz="UTC") - close_ts).total_seconds() / 60)
            late = f"\n(detected {behind:.0f} min after that bar closed)" if behind >= 1 else ""
            text = (f"SIGNAL {r['side']} {symbol} @ {entry:.2f}\n"
                    f"Rule: {r['factor']} = {r['bucket']}\n"
                    f"Hold {r['horizon']} bars ({r['horizon'] * bar_min} min) | "
                    f"backtest test_net {r['test_net']:+.2f} pts, test_t {r['test_t']:.1f}\n"
                    f"Bar closed {close_ts.tz_convert(NY):%Y-%m-%d %H:%M} New York time{late}")
            pending = notify_record(text, "signal", expires=exit_close.isoformat())
            append_log(args.log, {"bar_time": key_time, "symbol": symbol, "factor": r["factor"],
                                  "bucket": r["bucket"], "side": r["side"], "entry": entry,
                                  "horizon": r["horizon"], "exit": "", "gross": "", "net": "",
                                  "status": "open", "discord_pending": encode_pending(pending)})
            sent += 1
    print(f"{sent} new signal(s) in this check.")
    print(f"[{datetime.now():%H:%M:%S}] checked bar {last_ts.tz_convert(NY):%m-%d %H:%M} NY - done.")
    print_summary(args.log)



# ---------------------------------------------------------------- S/R strategy
SR_LOG_COLS = [
    "bar_time", "entry_time", "symbol", "setup", "direction", "level_type", "level_source",
    "level", "entry", "stop", "target", "risk_pts", "exit_time", "exit", "exit_reason",
    "R", "status", "discord_pending",
]


def choose_strategy(args):
    requested = (args.strategy or os.getenv("STRATEGY") or "auto").strip().lower()
    if requested in ("sr", "research"):
        return requested
    if requested != "auto":
        raise SystemExit("STRATEGY must be auto, sr, or research.")
    try:
        strategy_sr.instrument_for(args.yf)
        return "sr"
    except ValueError:
        return "research"


def read_sr_log(path):
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return pd.DataFrame(columns=SR_LOG_COLS)
    log = pd.read_csv(path)
    if "entry_time" not in log.columns or "setup" not in log.columns:
        return pd.DataFrame(columns=SR_LOG_COLS)
    if "discord_pending" not in log.columns:
        log["discord_pending"] = ""
    log["discord_pending"] = log["discord_pending"].fillna("").astype(object)
    return log


def write_sr_log(path, log):
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".signals-", suffix=".csv", dir=directory)
    try:
        with os.fdopen(fd, "w", newline="") as fh:
            log.reindex(columns=SR_LOG_COLS).to_csv(fh, index=False)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def sr_key(symbol, entry_time, setup, direction):
    ts = pd.Timestamp(entry_time)
    if ts.tzinfo is None:
        ts = ts.tz_localize(strategy_sr.TZ)
    return (symbol, ts.tz_convert("UTC").isoformat(), str(setup), str(direction))


def fetch_5m(symbol, period):
    df = None
    for attempt in range(3):
        try:
            df = research.load_yf(symbol, "5m", period)
            break
        except (Exception, SystemExit) as e:
            print(f"[fetch attempt {attempt + 1}/3 failed] {e}", file=sys.stderr)
            time.sleep(5 * (attempt + 1))
    if df is None or df.empty:
        raise RuntimeError("Could not download 5-minute data from Yahoo after 3 tries.")
    now = pd.Timestamp.now(tz="UTC")
    closed = df[df.index + pd.Timedelta(minutes=5) <= now]
    if closed.empty:
        raise RuntimeError("Yahoo returned no closed 5-minute bars.")
    return closed


def retry_sr_pending(path, symbol):
    if not os.path.exists(path):
        return
    log = read_sr_log(path)
    now = pd.Timestamp.now(tz="UTC")
    for i, row in log[log.symbol == symbol].iterrows():
        items = pending_items(row.discord_pending)
        if not items:
            continue
        remaining = []
        unavailable = False
        for item in items:
            if item.get("expires") and now >= pd.Timestamp(item["expires"]):
                print(f"[discord] Dropped an undelivered S/R alert after its window: {symbol} {row.entry_time}",
                      file=sys.stderr)
                continue
            if not os.getenv("DISCORD_WEBHOOK_URL", "").strip() and not DRY_RUN:
                global _delivery_failed
                _delivery_failed = True
                print("[discord failed] Undelivered messages remain, but DISCORD_WEBHOOK_URL is not set.",
                      file=sys.stderr)
                remaining.append(item)
                continue
            if unavailable:
                remaining.append(item)
                continue
            text = "(Delayed alert: retrying a previous Discord delivery)\n" + item["text"]
            success = True if DRY_RUN else send_discord(text)
            if DRY_RUN:
                notify(text)
            if not success:
                unavailable = True
                remaining.append(item)
        if remaining != items:
            log.at[i, "discord_pending"] = encode_pending(remaining)
            write_sr_log(path, log)


def check_sr(args):
    symbol = args.yf
    strategy_sr.instrument_for(symbol)
    strategy_sr.session_config(symbol)
    if not args.csv and not DRY_RUN and not market_open(pd.Timestamp.now(tz="UTC").to_pydatetime()):
        print("CME Globex is closed; skipping this run.")
        return
    period = args.period if args.period_explicit else "60d"
    if args.csv:
        raw = pd.read_csv(args.csv)
        df = strategy_sr.normalize_bars(raw)
        now = pd.Timestamp.now(tz="UTC")
        df = df[df.index + pd.Timedelta(minutes=5) <= now]
    else:
        df = fetch_5m(symbol, period)
    if len(df) < 700:
        raise RuntimeError(f"Only {len(df)} closed 5-minute bars - need more history for the 15m 200 SMA and swing levels.")

    include_4h = os.getenv("SR_INCLUDE_4H", "1").strip().lower() not in ("0", "false", "no")
    trades = strategy_sr.run_strategy(df, symbol, include_4h=include_4h)
    log_path = args.log
    retry_sr_pending(log_path, symbol)

    log = read_sr_log(log_path)
    known = set()
    if len(log):
        for row in log.itertuples():
            known.add(sr_key(row.symbol, row.entry_time, row.setup, row.direction))

    # Update outcomes for signals that were already alerted.
    changed = False
    if len(log) and len(trades):
        by_key = {}
        for trade in trades.itertuples(index=False):
            by_key[sr_key(trade.symbol, trade.entry_time, trade.setup, trade.direction)] = trade
        for i, row in log[log.symbol == symbol].iterrows():
            trade = by_key.get(sr_key(row.symbol, row.entry_time, row.setup, row.direction))
            if trade is None or row.status == "closed" or trade.status != "closed":
                continue
            log.at[i, "exit_time"] = trade.exit_time
            log.at[i, "exit"] = trade.exit
            log.at[i, "exit_reason"] = trade.exit_reason
            log.at[i, "R"] = trade.R
            log.at[i, "status"] = "closed"
            changed = True
            text = strategy_sr.format_result(trade._asdict() if hasattr(trade, "_asdict") else trade)
            items = pending_items(log.at[i, "discord_pending"])
            items += notify_record(text, "result")
            log.at[i, "discord_pending"] = encode_pending(items)
        if changed and not DRY_RUN:
            write_sr_log(log_path, log)

    last_end = df.index[-1] + pd.Timedelta(minutes=5)
    age_min = (pd.Timestamp.now(tz="UTC") - last_end).total_seconds() / 60
    if age_min > 5 * 3:
        print(f"[{datetime.now():%H:%M:%S}] latest closed 5m bar ended {age_min:.0f} min ago - market closed or data delayed.")
        return

    lookback = max(1, args.lookback)
    cutoff = pd.Timestamp.now(tz="UTC") - pd.Timedelta(minutes=5 * lookback + 5)
    sent = 0
    if len(trades):
        for trade in trades.itertuples(index=False):
            entry_time = pd.Timestamp(trade.entry_time)
            if entry_time.tzinfo is None:
                entry_time = entry_time.tz_localize(strategy_sr.TZ)
            entry_utc = entry_time.tz_convert("UTC")
            key = sr_key(symbol, trade.entry_time, trade.setup, trade.direction)
            if key in known:
                continue
            if entry_utc < cutoff:
                continue
            late = (pd.Timestamp.now(tz="UTC") - entry_utc).total_seconds() / 60
            text = strategy_sr.format_alert(trade._asdict(), detected_late_min=late)
            if trade.status == "closed":
                text += f"\nAlready {trade.exit_reason} at {float(trade.exit):.2f} before this alert."
            expires = entry_utc + pd.Timedelta(hours=3)
            local_entry = entry_utc.tz_convert(strategy_sr.TZ)
            close_day = local_entry.tz_localize(None).normalize()
            if local_entry.hour >= 18:
                close_day += pd.Timedelta(days=1)
            daily_close = (close_day + pd.Timedelta(hours=16, minutes=55)).tz_localize(strategy_sr.TZ).tz_convert("UTC")
            expires = min(expires, daily_close)
            pending = notify_record(text, "signal", expires=expires.isoformat())
            row = {
                "bar_time": pd.Timestamp(trade.bar_time).isoformat(),
                "entry_time": entry_time.isoformat(),
                "symbol": symbol,
                "setup": trade.setup,
                "direction": trade.direction,
                "level_type": trade.level_type,
                "level_source": trade.level_source,
                "level": trade.level,
                "entry": trade.entry,
                "stop": trade.stop,
                "target": trade.target,
                "risk_pts": trade.risk_pts,
                "exit_time": trade.exit_time if trade.status == "closed" else "",
                "exit": trade.exit if trade.status == "closed" else "",
                "exit_reason": trade.exit_reason if trade.status == "closed" else "",
                "R": trade.R if trade.status == "closed" else "",
                "status": trade.status,
                "discord_pending": encode_pending(pending),
            }
            if not DRY_RUN:
                exists = os.path.exists(log_path) and os.path.getsize(log_path) > 0
                with open(log_path, "a", newline="") as fh:
                    writer = csv.DictWriter(fh, fieldnames=SR_LOG_COLS)
                    if not exists:
                        writer.writeheader()
                    writer.writerow(row)
            known.add(key)
            sent += 1
    print(f"{sent} new S/R signal(s) in this check.")
    print(f"[{datetime.now():%H:%M:%S}] checked {symbol} 5m through {last_end.tz_convert(strategy_sr.TZ):%m-%d %H:%M} ET - done.")


def seconds_to_next_bar(bar_min, buffer_s=20):
    now = datetime.now(timezone.utc)
    secs_into = (now.minute * 60 + now.second + now.hour * 3600) % (bar_min * 60)
    return bar_min * 60 - secs_into + buffer_s


def validate_rules(args, rules_data):
    source = rules_data.get("source")
    source_type = rules_data.get("source_type")
    is_yf = source_type == "yf" or (
        source_type is None and isinstance(source, str)
        and (source.endswith("=F") or source.endswith("=X"))
    )
    if is_yf and source.upper() != args.yf.upper():
        raise SystemExit(f"Rules in {args.rules} were researched on {source}, not {args.yf}. "
                         "Use the matching rules file or research this symbol first.")
    if rules_data.get("interval") != args.interval:
        raise SystemExit(f"Rules were researched on {rules_data.get('interval')} bars but you are running "
                         f"{args.interval}. Rules only mean something on the same bar size.")


def main():
    global DRY_RUN, _delivery_failed, _discord_failed
    ap = argparse.ArgumentParser(description="Alert when research.py's surviving rules fire.")
    ap.add_argument("--yf", required=True, help="Yahoo symbol, e.g. NQ=F or GC=F")
    ap.add_argument("--interval", default="15m")
    ap.add_argument("--period", default="30d", help="history to pull each check (needs ~400+ bars)")
    ap.add_argument("--rules", default="rules.json")
    ap.add_argument("--log", default="signals.csv")
    ap.add_argument("--lookback", type=int, default=1,
                    help="also scan this many most recent closed bars (use 3 on GitHub Actions)")
    ap.add_argument("--once", action="store_true", help="check one time and exit (for cron)")
    ap.add_argument("--test-alert", action="store_true", help="send a test notification and exit")
    ap.add_argument("--dry-run", action="store_true",
                    help="check once and print Discord payloads without sending or changing the signal log")
    ap.add_argument("--strategy", choices=["auto", "sr", "research"], default=None,
                    help="sr = support/resistance engine (default for NQ and gold); research = rules.json")
    ap.add_argument("--csv", default=None, help="optional 5-minute CSV instead of Yahoo, for replay")
    args = ap.parse_args()
    args.period_explicit = any(a == "--period" or a.startswith("--period=") for a in sys.argv[1:])

    DRY_RUN = args.dry_run
    _delivery_failed = False
    _discord_failed = False
    if not DRY_RUN:
        load_dotenv()
    try:
        hook = discord_webhook()
    except DeliveryError as e:
        if not DRY_RUN:
            raise SystemExit(str(e)) from None
        print(f"WARNING: {e}", file=sys.stderr)
        hook = ""

    telegram = bool(os.getenv("TELEGRAM_BOT_TOKEN", "").strip() and os.getenv("TELEGRAM_CHAT_ID", "").strip())
    if args.test_alert:
        if not DRY_RUN and not hook and not telegram:
            raise SystemExit("No notification channel configured. Set DISCORD_WEBHOOK_URL "
                             "(or both Telegram variables).")
        if not notify("Test alert from signal_bot.py - notifications are working."):
            raise SystemExit(1)
        return

    strategy = choose_strategy(args)
    if strategy == "sr":
        try:
            session_text = strategy_sr.describe_session(args.yf)
        except ValueError as e:
            raise SystemExit(str(e)) from None
        if args.log == "signals.csv":
            args.log = "sr_signals.csv"
        if not DRY_RUN and not args.csv and not market_open() and args.once:
            print("CME Globex is closed; skipping this run.")
            return
        print(f"Watching {args.yf} with the support/resistance strategy on closed 5-minute bars. "
              f"Session: {session_text}. Alerts only - no orders are placed.")
        if not DRY_RUN and not hook and not telegram:
            print("WARNING: DISCORD_WEBHOOK_URL is not set. Signals will only be printed to the console.",
                  file=sys.stderr)
        if DRY_RUN:
            with tempfile.TemporaryDirectory(prefix="signal-dry-run-") as tmp:
                original = args.log
                args.log = os.path.join(tmp, "sr_signals.csv")
                if os.path.exists(original):
                    shutil.copyfile(original, args.log)
                check_sr(args)
            return
        while True:
            _delivery_failed = False
            _discord_failed = False
            failed = False
            try:
                check_sr(args)
            except Exception:
                traceback.print_exc()
                failed = True
            if args.once:
                if failed or _delivery_failed:
                    raise SystemExit(1)
                break
            time.sleep(seconds_to_next_bar(5))
        return

    rules_data = load_rules(args.rules)
    validate_rules(args, rules_data)
    print(f"Watching {args.yf} {args.interval} with {len(rules_data['rules'])} rule(s). "
          f"Rules researched on {rules_data.get('data_range')}. Alerts only - no orders are placed.")
    if not DRY_RUN and not hook and not telegram:
        print("WARNING: DISCORD_WEBHOOK_URL is not set. Signals will only be printed to the console.",
              file=sys.stderr)

    bar_min = interval_minutes(args.interval)
    if DRY_RUN:
        with tempfile.TemporaryDirectory(prefix="signal-dry-run-") as tmp:
            original = args.log
            args.log = os.path.join(tmp, "signals.csv")
            if os.path.exists(original):
                shutil.copyfile(original, args.log)
            check_once(args, rules_data)
        return

    while True:
        _delivery_failed = False
        _discord_failed = False
        failed = False
        try:
            check_once(args, rules_data)
        except Exception:
            traceback.print_exc()
            failed = True
        if args.once:
            if failed or _delivery_failed:
                raise SystemExit(1)
            break
        time.sleep(seconds_to_next_bar(bar_min))


if __name__ == "__main__":
    main()
