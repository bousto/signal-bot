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

Optional environment variables for alerts:
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, DISCORD_WEBHOOK_URL
"""
import argparse
import csv
import json
import os
import sys
import time
import traceback
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import pandas as pd

import research

NY = research.NY
LOG_COLS = ["bar_time", "symbol", "factor", "bucket", "side", "entry", "horizon",
            "exit", "gross", "net", "status"]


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
def _post(url, payload, as_json):
    if as_json:
        req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"})
    else:
        req = urllib.request.Request(url, data=urllib.parse.urlencode(payload).encode())
    urllib.request.urlopen(req, timeout=15).read()


def notify(text):
    print(text, flush=True)
    tok, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if tok and chat:
        try:
            _post(f"https://api.telegram.org/bot{tok}/sendMessage",
                  {"chat_id": chat, "text": text}, as_json=False)
        except Exception as e:
            print(f"[telegram failed] {e}", file=sys.stderr)
    hook = os.getenv("DISCORD_WEBHOOK_URL")
    if hook:
        try:
            _post(hook, {"content": text}, as_json=True)
        except Exception as e:
            print(f"[discord failed] {e}", file=sys.stderr)


# ---------------------------------------------------------------- logging / scoring
def append_log(path, row):
    new = not os.path.exists(path)
    with open(path, "a", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=LOG_COLS)
        if new:
            w.writeheader()
        w.writerow(row)


def already_logged(path, bar_time, factor, bucket):
    if not os.path.exists(path):
        return False
    log = pd.read_csv(path)
    hit = (log.bar_time == bar_time) & (log.factor == factor) & (log.bucket == bucket)
    return bool(hit.any())


def resolve_open(path, df, cost_default):
    """Score logged signals whose hold period is over."""
    if not os.path.exists(path):
        return
    log = pd.read_csv(path)
    changed = False
    for i, row in log[log.status == "open"].iterrows():
        pos = df.index.get_indexer([pd.Timestamp(row.bar_time)])[0]
        if pos < 0:
            continue
        j = pos + int(row.horizon)
        if j >= len(df):
            continue
        sign = 1 if row.side == "LONG" else -1
        exit_px = float(df.close.iloc[j])
        gross = sign * (exit_px - float(row.entry))
        log.loc[i, ["exit", "gross", "net", "status"]] = [exit_px, gross, gross - cost_default, "closed"]
        changed = True
        notify(f"RESULT {row.side} {row.symbol} {row.factor} [{row.bucket}] "
               f"entry {row.entry:.2f} -> exit {exit_px:.2f} | net {gross - cost_default:+.2f} pts")
    if changed:
        log.to_csv(path, index=False)


def print_summary(path):
    if not os.path.exists(path):
        return
    log = pd.read_csv(path)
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
        print(f"Only {len(df)} bars - need ~400+ for indicators (vol regime needs 300). "
              "Use a longer --period.")
        return
    d, feats, _ = research.build_factors(df)
    last_ts = d.index[-1]
    bar_min = interval_minutes(interval)

    resolve_open(args.log, d, rules_data["rules"][0]["cost"])

    # age check: don't alert on stale data (market closed / Yahoo lag)
    age_min = (pd.Timestamp.now(tz="UTC") - last_ts).total_seconds() / 60
    if age_min > bar_min * 3:
        print(f"[{datetime.now():%H:%M:%S}] latest bar is {age_min:.0f} min old - market closed or data delayed.")
        return

    # Scan the last `lookback` closed bars (not just the newest) so a delayed
    # GitHub Actions run doesn't silently skip a bar. Already-logged signals are ignored.
    first = max(0, len(d) - max(1, args.lookback))
    for pos in range(first, len(d)):
        bar_ts = d.index[pos]
        for r in rules_data["rules"]:
            s = feats.get(r["factor"])
            if s is None or s.iloc[pos] != r["bucket"]:
                continue
            # research.py skipped trades whose hold crosses into the next session, so do the same
            exit_ts = bar_ts + pd.Timedelta(minutes=bar_min * r["horizon"])
            if session_of(exit_ts) != session_of(bar_ts):
                continue
            key_time = bar_ts.isoformat()
            if already_logged(args.log, key_time, r["factor"], r["bucket"]):
                continue
            entry = float(d.close.iloc[pos])
            behind = (last_ts - bar_ts).total_seconds() / 60
            late = f"\n(detected {behind:.0f} min after that bar closed)" if behind > 0 else ""
            notify(f"SIGNAL {r['side']} {symbol} @ {entry:.2f}\n"
                   f"Rule: {r['factor']} = {r['bucket']}\n"
                   f"Hold {r['horizon']} bars ({r['horizon'] * bar_min} min) | "
                   f"backtest test_net {r['test_net']:+.2f} pts, test_t {r['test_t']:.1f}\n"
                   f"Bar closed {bar_ts.tz_convert(NY):%Y-%m-%d %H:%M} New York time{late}")
            append_log(args.log, {"bar_time": key_time, "symbol": symbol, "factor": r["factor"],
                                  "bucket": r["bucket"], "side": r["side"], "entry": entry,
                                  "horizon": r["horizon"], "exit": "", "gross": "", "net": "",
                                  "status": "open"})
    print(f"[{datetime.now():%H:%M:%S}] checked bar {last_ts.tz_convert(NY):%m-%d %H:%M} NY - done.")
    print_summary(args.log)


def seconds_to_next_bar(bar_min, buffer_s=20):
    now = datetime.now(timezone.utc)
    secs_into = (now.minute * 60 + now.second + now.hour * 3600) % (bar_min * 60)
    return bar_min * 60 - secs_into + buffer_s


def main():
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
    args = ap.parse_args()

    if args.test_alert:
        notify("Test alert from signal_bot.py - notifications are working.")
        return

    rules_data = load_rules(args.rules)
    if rules_data.get("interval") != args.interval:
        print(f"WARNING: rules were researched on {rules_data.get('interval')} bars but you are running "
              f"{args.interval}. Rules only mean something on the same bar size.")
    print(f"Watching {args.yf} {args.interval} with {len(rules_data['rules'])} rule(s). "
          f"Rules researched on {rules_data.get('data_range')}. Alerts only - no orders are placed.")

    bar_min = interval_minutes(args.interval)
    while True:
        try:
            check_once(args, rules_data)
        except Exception:
            traceback.print_exc()
        if args.once:
            break
        time.sleep(seconds_to_next_bar(bar_min))


if __name__ == "__main__":
    main()
