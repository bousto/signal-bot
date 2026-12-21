"""
Multi-market signal bot (alerts only, it does NOT place trades).

Strategy: 9/21 EMA crossover on 15-minute bars, with RSI shown in the
alert for context. Sends alerts to a Discord webhook.

Env vars:
  DISCORD_WEBHOOK_URL  your Discord webhook (required to get alerts)
  SYMBOLS              comma-separated tickers, default "QQQ,GC=F"
                       QQQ  = Nasdaq-100 ETF
                       GC=F = COMEX gold futures (nearly 24h, Sun-Fri)
  TEST                 set to 1 to send a test message and exit
"""
import os
import sys

import pandas as pd
import requests
import yfinance as yf

SYMBOLS = [s.strip() for s in os.getenv("SYMBOLS", "QQQ,GC=F").split(",") if s.strip()]
NAMES = {"QQQ": "Nasdaq-100 (QQQ)", "^NDX": "Nasdaq-100 index", "GC=F": "Gold futures (GC)", "GLD": "Gold ETF (GLD)"}
INTERVAL = "15m"
FAST, SLOW, RSI_LEN = 9, 21, 14
MAX_AGE_MIN = 45  # skip if the newest bar is older than this (market closed)
WEBHOOK = os.getenv("DISCORD_WEBHOOK_URL")


def notify(msg: str) -> None:
    print(msg)
    if not WEBHOOK:
        print("(no DISCORD_WEBHOOK_URL set, printed only)")
        return
    try:
        r = requests.post(WEBHOOK, json={"content": msg}, timeout=15)
        r.raise_for_status()
    except requests.RequestException as e:
        print(f"Discord send failed: {e}", file=sys.stderr)


def rsi(close, n=RSI_LEN):
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + gain / loss)


def check(symbol: str) -> None:
    name = NAMES.get(symbol, symbol)
    df = yf.download(symbol, period="5d", interval=INTERVAL,
                     progress=False, auto_adjust=True)
    if df.empty:
        print(f"{symbol}: no data returned.")
        return
    if hasattr(df.columns, "levels"):  # newer yfinance returns multi-index columns
        df.columns = df.columns.get_level_values(0)

    close = df["Close"].dropna()
    if len(close) < SLOW + 3:
        print(f"{symbol}: not enough bars yet.")
        return

    # Skip stale data so a closed market doesn't re-send old signals.
    last_ts = close.index[-1]
    if last_ts.tzinfo is None:
        last_ts = last_ts.tz_localize("UTC")
    age_min = (pd.Timestamp.now(tz="UTC") - last_ts).total_seconds() / 60
    if age_min > MAX_AGE_MIN:
        print(f"{symbol}: market looks closed (newest bar {age_min:.0f} min old).")
        return

    fast = close.ewm(span=FAST, adjust=False).mean()
    slow = close.ewm(span=SLOW, adjust=False).mean()
    r = rsi(close)

    # The last row is usually the still-forming bar, so judge the last
    # *closed* bar (-2) against the one before it (-3).
    prev_above = fast.iloc[-3] > slow.iloc[-3]
    now_above = fast.iloc[-2] > slow.iloc[-2]
    price = float(close.iloc[-2])
    ts = close.index[-2]

    if now_above and not prev_above:
        notify(f"🟢 **{name} BUY signal** | {FAST}/{SLOW} EMA bullish cross\n"
               f"Price {price:.2f} | RSI {r.iloc[-2]:.0f} | bar {ts:%Y-%m-%d %H:%M %Z}")
    elif prev_above and not now_above:
        notify(f"🔴 **{name} SELL signal** | {FAST}/{SLOW} EMA bearish cross\n"
               f"Price {price:.2f} | RSI {r.iloc[-2]:.0f} | bar {ts:%Y-%m-%d %H:%M %Z}")
    else:
        print(f"{symbol}: no new cross. Price {price:.2f}")


def main() -> None:
    if os.getenv("TEST") == "1":
        notify(f"✅ Signal bot test message (watching {', '.join(SYMBOLS)}).")
        return
    for sym in SYMBOLS:
        try:
            check(sym)
        except Exception as e:  # one failing symbol shouldn't stop the others
            print(f"{sym}: error {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
