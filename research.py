#!/usr/bin/env python3
"""
research.py - which factors actually predict the next few bars? (NQ / gold / anything)

It does NOT place trades. It scores factors on historical bars and tells you
which ones held up on data they were NOT tuned on.

Data (pick one):
  --yf NQ=F --interval 15m --period 60d     free Yahoo data (15m = last ~60 days only;
  --yf GC=F --interval 1h  --period 730d     1h goes back about 2 years)
  --csv mybars.csv                          your own export. Needs a time column plus
                                            open,high,low,close,volume. Optional columns
                                            bid_volume + ask_volume (real order flow).
  --synthetic                               random fake data, to test the tool itself

How it avoids fooling you:
  * Each factor is cut into fixed buckets (no peeking at future data).
  * The best side (long/short) of each bucket is chosen on the FIRST 60% of the data
    only, then graded on the LAST 40% it never saw.
  * Costs (--cost, in price points per round trip) are subtracted from every trade.
  * Forward moves that cross into a new session are skipped (gaps / contract rolls).
"""
import argparse
import json
import sys

import numpy as np
import pandas as pd

NY = "America/New_York"


# ----------------------------------------------------------------- data loading
def load_yf(sym, interval, period):
    import yfinance as yf
    df = yf.download(sym, period=period, interval=interval, progress=False, auto_adjust=False)
    if df is None or df.empty:
        sys.exit("No data came back from Yahoo.")
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    df.columns = [str(c).lower() for c in df.columns]
    idx = df.index
    df.index = idx.tz_convert("UTC") if idx.tz is not None else idx.tz_localize("UTC")
    df = df[["open", "high", "low", "close", "volume"]].dropna()
    df = df[~df.index.duplicated(keep="last")].sort_index()
    if df.empty:
        sys.exit("No usable price data came back from Yahoo.")
    return df


def load_csv(path, tz):
    df = pd.read_csv(path)
    df.columns = [c.strip().lower().replace(" ", "_") for c in df.columns]
    df = df.rename(columns={"bidvol": "bid_volume", "askvol": "ask_volume",
                            "bid_vol": "bid_volume", "ask_vol": "ask_volume"})
    tcol = next((c for c in ("timestamp", "datetime", "date_time", "time", "date") if c in df.columns), None)
    if tcol is None:
        sys.exit("CSV needs a timestamp/datetime column.")
    ts = pd.to_datetime(df[tcol])
    if ts.dt.tz is None:
        ts = ts.dt.tz_localize(tz, ambiguous="NaT", nonexistent="NaT")
    df.index = ts.dt.tz_convert("UTC")
    df = df[~df.index.isna()].sort_index()
    need = ["open", "high", "low", "close", "volume"]
    miss = [c for c in need if c not in df.columns]
    if miss:
        sys.exit(f"CSV is missing columns: {miss}")
    keep = need + [c for c in ("bid_volume", "ask_volume") if c in df.columns]
    return df[keep].dropna(subset=need)


def synthetic(days=300, minutes=15, seed=0):
    """Pure random walk: there is NO edge in this data on purpose."""
    rng = np.random.default_rng(seed)
    per_day = int(6.5 * 60 / minutes)
    idx = []
    for d in pd.bdate_range("2023-01-02", periods=days):
        start = pd.Timestamp(d).tz_localize(NY) + pd.Timedelta(hours=9, minutes=30)
        idx += [start + pd.Timedelta(minutes=minutes * i) for i in range(per_day)]
    idx = pd.DatetimeIndex(idx).tz_convert("UTC")
    n = len(idx)
    close = 15000 * np.exp(np.cumsum(rng.normal(0, 0.0008, n)))
    open_ = np.r_[close[0], close[:-1]]
    wick = np.abs(rng.normal(0, 0.0005, n)) * close
    tod = np.tile(np.linspace(0, 1, per_day), days)
    volume = (rng.lognormal(7, 0.5, n) * (1 + 6 * (tod - 0.5) ** 2)).round()
    ask_share = np.clip(rng.normal(0.5, 0.08, n), 0.1, 0.9)
    return pd.DataFrame({"open": open_, "high": np.maximum(open_, close) + wick,
                         "low": np.minimum(open_, close) - wick, "close": close,
                         "volume": volume, "ask_volume": (volume * ask_share).round(),
                         "bid_volume": (volume * (1 - ask_share)).round()}, index=idx)


# --------------------------------------------------------------------- factors
def rsi(close, n=14):
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + gain / loss)


def cut(s, bins):
    c = pd.cut(s, bins)
    return c.astype(str).where(c.notna())


def build_factors(df):
    d = df.copy()
    ny = d.index.tz_convert(NY)
    d["session"] = (ny + pd.Timedelta(hours=6)).date  # futures day rolls at 18:00 ET
    d["mins"] = ny.hour * 60 + ny.minute

    pc = d["close"].shift()
    tr = pd.concat([d.high - d.low, (d.high - pc).abs(), (d.low - pc).abs()], axis=1).max(axis=1)
    d["atr"] = tr.ewm(alpha=1 / 14, adjust=False).mean()
    d["rsi"] = rsi(d["close"])
    d["relvol"] = d["volume"] / d["volume"].rolling(20).mean().shift(1)

    tp = (d.high + d.low + d.close) / 3
    cum_pv = (tp * d.volume).groupby(d.session).cumsum()
    cum_v = d.volume.groupby(d.session).cumsum()
    d["vwap_dist"] = (d.close - cum_pv / cum_v) / d.atr
    d["trend"] = (d.close - d.close.ewm(span=50, adjust=False).mean()) / d.atr

    # volatility regime = where today's ATR% sits vs the last ~300 bars (no look-ahead)
    atr_pct = d.atr / d.close
    d["vol_rank"] = atr_pct.rolling(300, min_periods=100).apply(lambda x: (x[-1] >= x).mean(), raw=True)

    # prior-session high/low
    hi = d.groupby("session").high.max().shift(1)
    lo = d.groupby("session").low.min().shift(1)
    pdh, pdl = d.session.map(hi), d.session.map(lo)

    # opening range = 9:30-10:00 New York, usable after 10:00
    om = (d.mins >= 570) & (d.mins < 600)
    orb_hi = d.session.map(d.high.where(om).groupby(d.session).max())
    orb_lo = d.session.map(d.low.where(om).groupby(d.session).min())
    after = (d.mins >= 600) & (d.mins < 960)

    f = {}
    f["RSI(14)"] = cut(d.rsi, [0, 30, 45, 55, 70, 100])
    f["Relative volume (vs last 20 bars)"] = cut(d.relvol, [0, 0.7, 1, 1.5, 2.5, np.inf])
    f["Distance from session VWAP (in ATRs)"] = cut(d.vwap_dist, [-np.inf, -2, -1, -0.25, 0.25, 1, 2, np.inf])
    f["Trend: price vs 50 EMA (in ATRs)"] = cut(d.trend, [-np.inf, -1, -0.25, 0.25, 1, np.inf])
    f["Volatility regime (percentile)"] = cut(d.vol_rank, [0, 0.33, 0.66, 1.0])
    tod = pd.cut(d.mins, [-1, 179, 479, 569, 659, 839, 959, 1079, 1440],
                 labels=["00-03 overnight", "03-08 London", "08-09:30 pre-NY", "09:30-11 NY open",
                         "11-14 midday", "14-16 afternoon", "16-18 post", "18-24 Asia"])
    f["Time of day (New York)"] = tod.astype(str).where(tod.notna())
    orb = pd.Series(np.where(d.close > orb_hi, "above opening range",
                    np.where(d.close < orb_lo, "below opening range", "inside opening range")), index=d.index)
    f["Opening range (after 10:00)"] = orb.where(after & orb_hi.notna())
    prev = pd.Series(np.where(d.close > pdh, "above prior-day high",
                     np.where(d.close < pdl, "below prior-day low", "inside prior-day range")), index=d.index)
    f["Prior-day high/low"] = prev.where(pdh.notna())

    has_delta = {"bid_volume", "ask_volume"} <= set(d.columns)
    if has_delta:
        delta = d.ask_volume - d.bid_volume
        f["Order flow: bar delta / volume"] = cut(delta / d.volume.replace(0, np.nan), [-1, -0.2, -0.05, 0.05, 0.2, 1])
        cvd = delta.groupby(d.session).cumsum()
        px5, cv5 = d.close.diff(5), cvd.diff(5)
        div = pd.Series("no divergence", index=d.index)
        div[(px5 > 0) & (cv5 < 0)] = "price up, delta down (bearish divergence)"
        div[(px5 < 0) & (cv5 > 0)] = "price down, delta up (bullish divergence)"
        f["Order flow: delta divergence (5 bars)"] = div.where(px5.notna() & cv5.notna())
    else:
        rng_ = (d.high - d.low).replace(0, np.nan)
        clv = ((d.close - d.low) - (d.high - d.close)) / rng_
        f["Close location in bar (WEAK stand-in for order flow)"] = cut(clv, [-1, -0.6, -0.2, 0.2, 0.6, 1])

    # a few combos decided in advance (not hunted for)
    combos = {
        "oversold RSI<30 + volume spike": (d.rsi < 30) & (d.relvol > 1.5),
        "overbought RSI>70 + volume spike": (d.rsi > 70) & (d.relvol > 1.5),
        "break above opening range + volume spike": (orb == "above opening range") & after & (d.relvol > 1.5),
        "break below opening range + volume spike": (orb == "below opening range") & after & (d.relvol > 1.5),
        "stretched below VWAP (<-2 ATR) + RSI<35": (d.vwap_dist < -2) & (d.rsi < 35),
        "stretched above VWAP (>+2 ATR) + RSI>65": (d.vwap_dist > 2) & (d.rsi > 65),
    }
    for name, m in combos.items():
        f["Combo: " + name] = pd.Series(name, index=d.index).where(m.fillna(False))
    return d, f, has_delta


# ------------------------------------------------------------------ evaluation
def tstat(x, horizon):
    """t-stat with overlap penalty (neighbouring bars share the same forward move)."""
    n = len(x)
    if n < 5 or np.std(x) == 0:
        return 0.0
    return float(np.mean(x) / (np.std(x, ddof=1) / np.sqrt(n / horizon)))


def evaluate(d, feats, horizon, cost, min_n):
    fwd = (d.close.shift(-horizon) - d.close)
    valid = fwd.notna() & (d.session.shift(-horizon) == d.session)
    split = d.index[int(len(d) * 0.6)]
    is_train = d.index < split
    rows = []
    for fname, s in feats.items():
        for b in s.dropna().unique():
            m = ((s == b) & valid).to_numpy()
            tr_m, te_m = m & is_train, m & ~is_train
            if tr_m.sum() < min_n or te_m.sum() < min_n // 2:
                continue
            f = fwd.to_numpy()
            side = 1 if f[tr_m].mean() > 0 else -1   # chosen on TRAIN only
            tr_net, te_net = side * f[tr_m] - cost, side * f[te_m] - cost
            rows.append({"factor": fname, "bucket": b, "side": "LONG" if side == 1 else "SHORT",
                         "n_train": int(tr_m.sum()), "train_net": tr_net.mean(), "train_t": tstat(tr_net, horizon),
                         "n_test": int(te_m.sum()), "test_net": te_net.mean(), "test_t": tstat(te_net, horizon),
                         "test_win%": 100 * (te_net > 0).mean()})
    res = pd.DataFrame(rows)
    base = {}
    if len(res):
        f = fwd.to_numpy(); vm = valid.to_numpy()
        for nm, mask in (("train", is_train), ("test", ~is_train)):
            x = f[vm & mask]
            base[nm] = (x.mean(), len(x))
    return res, split, base


def main():
    ap = argparse.ArgumentParser(description="Score trading factors on historical bars.")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--csv"); g.add_argument("--yf"); g.add_argument("--synthetic", action="store_true")
    ap.add_argument("--interval", default="15m"); ap.add_argument("--period", default="60d")
    ap.add_argument("--tz", default=NY, help="timezone of CSV timestamps if they have none")
    ap.add_argument("--horizon", type=int, default=4, help="bars to hold after the signal")
    ap.add_argument("--cost", type=float, default=0.5,
                    help="round-trip cost in PRICE POINTS (commission + slippage). Use your own numbers.")
    ap.add_argument("--min-n", type=int, default=40)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--out", default="research_report.md")
    ap.add_argument("--rules-out", default="rules.json",
                    help="where to write the surviving rules for signal_bot.py")
    a = ap.parse_args()

    df = synthetic(seed=a.seed) if a.synthetic else load_yf(a.yf, a.interval, a.period) if a.yf else load_csv(a.csv, a.tz)
    d, feats, has_delta = build_factors(df)
    res, split, base = evaluate(d, feats, a.horizon, a.cost, a.min_n)
    if res.empty:
        sys.exit("Not enough data per bucket. Use more history or lower --min-n.")

    res = res.sort_values("test_t", ascending=False)
    surv = res[(res.train_t >= 2) & (res.test_net > 0) & (res.test_t >= 1) & (res.n_test >= 30)]
    pd.options.display.float_format = "{:.2f}".format
    pd.options.display.width = 200
    pd.options.display.max_colwidth = 60
    cols = ["factor", "bucket", "side", "n_train", "train_net", "train_t", "n_test", "test_net", "test_t", "test_win%"]

    lines = [f"# Factor research report",
             f"Bars: {len(d)} | {d.index[0]:%Y-%m-%d} to {d.index[-1]:%Y-%m-%d} | hold {a.horizon} bars | cost {a.cost} pts/round trip",
             f"Train/test split at {split:%Y-%m-%d}. Real order flow data: {'YES' if has_delta else 'NO (only a weak proxy was used)'}",
             f"Average raw move per {a.horizon}-bar hold (before costs, long side): train {base['train'][0]:+.2f} pts, test {base['test'][0]:+.2f} pts",
             f"Buckets tested: {len(res)}. With zero real edge, a few will still look good by luck.",
             "", f"## Survivors ({len(surv)}): positive on train AND still positive after costs on unseen test data"]
    lines.append(surv[cols].to_string(index=False) if len(surv) else "None. Nothing held up out-of-sample. That is a normal, honest result.")
    lines += ["", "## All buckets, best test result first", res[cols].to_string(index=False),
              "", "Columns: *_net = average points per trade after costs; *_t = t-stat (about 2+ is notable, 1-2 is weak);",
              "side is picked from the TRAIN period only; test_* is the honest grade."]
    text = "\n".join(lines)
    print(text)
    with open(a.out, "w") as fh:
        fh.write(text + "\n")
    print(f"\nSaved report to {a.out}")

    # export survivors so signal_bot.py can watch for them live
    rules = [{"factor": r.factor, "bucket": r.bucket, "side": r.side,
              "horizon": a.horizon, "cost": a.cost,
              "train_t": round(float(r.train_t), 2), "test_t": round(float(r.test_t), 2),
              "test_net": round(float(r.test_net), 2)} for r in surv.itertuples()]
    meta = {"source": a.yf or a.csv or "synthetic",
            "source_type": "yf" if a.yf else "csv" if a.csv else "synthetic", "interval": a.interval,
            "data_range": f"{d.index[0]:%Y-%m-%d} to {d.index[-1]:%Y-%m-%d}", "rules": rules}
    with open(a.rules_out, "w") as fh:
        json.dump(meta, fh, indent=2)
    print(f"Saved {len(rules)} surviving rule(s) to {a.rules_out}")


if __name__ == "__main__":
    main()
