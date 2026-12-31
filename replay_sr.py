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
        got = sr.run_strategy(bars, symbol, include_4h=True)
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


if __name__ == "__main__":
    main()
