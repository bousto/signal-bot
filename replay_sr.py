#!/usr/bin/env python3
"""Replay the S/R engine on the saved backtest bars and compare trade lists."""
import argparse
from pathlib import Path

import pandas as pd
import strategy_sr as sr

DEFAULTS = {
    "NQ=F": ("NQ", "trades_NQ_topdown_vwap_atr1x_sma200_15m.csv"),
    "GC=F": ("GC", "trades_GC_topdown_vwap_atr1x.csv"),
}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--backtest", default="/workspace/backtest")
    args = ap.parse_args()
    root = Path(args.backtest)
    for symbol, (inst, ref) in DEFAULTS.items():
        bars = pd.read_csv(root / "data" / f"{inst}F_5m.csv", index_col=0)
        bars.index = pd.to_datetime(bars.index, utc=True)
        got = sr.run_strategy(bars, symbol, include_4h=True, session="morning")
        exp = pd.read_csv(root / "results" / ref)
        g = got.copy()
        e = exp.copy()
        g["entry_time"] = pd.to_datetime(g.entry_time, utc=True)
        e["entry_time"] = pd.to_datetime(e.entry_time, utc=True)
        merged = e.merge(
            g, on=["entry_time", "direction", "setup"], how="outer",
            suffixes=("_bt", "_bot"), indicator=True,
        )
        matched = int((merged._merge == "both").sum())
        print(f"{symbol}: backtest {len(exp)} trades, engine {len(got)} trades, matched {matched}")
        print(merged._merge.value_counts().to_string())
        both = merged[merged._merge == "both"]
        for col in ["level", "entry", "stop", "target", "risk_pts"]:
            delta = (both[f"{col}_bt"] - both[f"{col}_bot"]).abs()
            print(f"  {col}: max abs diff {delta.max():.4f}, mismatches {(delta > 0.011).sum()}")
        print(f"  level_type mismatches: {(both.level_type_bt != both.level_type_bot).sum()}")
        print(f"  exit_reason mismatches: {(both.exit_reason_bt != both.exit_reason_bot).sum()}")
        sample = both.sort_values("entry_time").head(3)
        cols = ["entry_time", "setup", "direction", "level_type_bt", "entry_bt", "stop_bt", "target_bt", "exit_reason_bt"]
        print(sample[cols].to_string(index=False))
        print()



def hour_bucket(entry_time):
    """Bucket by the start of the 5-minute trigger bar, in New York time."""
    t = pd.Timestamp(entry_time).tz_convert(sr.TZ) - pd.Timedelta(minutes=5)
    minute = t.hour * 60 + t.minute
    if minute >= 18 * 60 or minute < 3 * 60:
        return "Asia"
    if minute < 9 * 60 + 30:
        return "London"
    if minute < 12 * 60:
        return "NY AM"
    if minute < 17 * 60:
        return "NY PM"
    return "Closed"


def count_recent(days, csv_dir=None):
    """Print full-session signal counts only. Never sends notifications."""
    import research
    rows = []
    for symbol, (inst, _) in DEFAULTS.items():
        if csv_dir:
            bars = sr.normalize_bars(pd.read_csv(Path(csv_dir) / f"{inst}F_5m.csv"))
        else:
            bars = sr.normalize_bars(research.load_yf(symbol, "5m", "60d"))
        now = pd.Timestamp.now(tz="UTC")
        bars = bars[bars.index + pd.Timedelta(minutes=5) <= now]
        trades = sr.run_strategy(bars, symbol, session="full")
        sessions = pd.Series((bars.index + pd.Timedelta(hours=6)).date, index=bars.index)
        selected = list(pd.unique(sessions))[-days:]
        counts = {name: 0 for name in ("Asia", "London", "NY AM", "NY PM")}
        if len(trades):
            recent = trades[trades.session.isin([str(x) for x in selected])]
            for entry in recent.entry_time:
                bucket = hour_bucket(entry)
                if bucket not in counts:
                    raise ValueError(f"Signal outside market hours: {entry}")
                counts[bucket] += 1
        rows.append(dict(symbol=symbol, first_session=str(selected[0]),
                         last_session=str(selected[-1]), **counts, total=sum(counts.values())))
        print(f"{symbol}: latest closed bar starts {bars.index[-1]:%Y-%m-%d %H:%M} ET")
    print(pd.DataFrame(rows).to_string(index=False))
    print("Signal counts only; this is not a measure of trading performance.")


if __name__ == "__main__":
    import sys
    if "--days" in sys.argv:
        ap = argparse.ArgumentParser(description="Dry-run full-session signal counts.")
        ap.add_argument("--days", type=int, required=True, help="number of recent futures sessions")
        ap.add_argument("--csv-dir", help="read NQF_5m.csv and GCF_5m.csv instead of Yahoo")
        a = ap.parse_args()
        if a.days < 1:
            ap.error("--days must be positive")
        count_recent(a.days, a.csv_dir)
    else:
        main()
