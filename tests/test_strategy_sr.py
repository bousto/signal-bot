import os
import sys
import unittest
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import strategy_sr as sr
import signal_bot as bot

BACKTEST = Path("/workspace/backtest")


def load_bars(inst):
    df = pd.read_csv(BACKTEST / "data" / f"{inst}F_5m.csv", index_col=0)
    df.index = pd.to_datetime(df.index, utc=True)
    return df


def compare(symbol, inst, ref_name):
    got = sr.run_strategy(load_bars(inst), symbol, include_4h=True, session="morning")
    exp = pd.read_csv(BACKTEST / "results" / ref_name)
    cols = ["entry_time", "setup", "direction", "level_type", "level", "entry", "stop", "target", "risk_pts", "exit_reason"]
    g = got[cols].copy()
    e = exp[cols].copy()
    g["entry_time"] = pd.to_datetime(g.entry_time, utc=True)
    e["entry_time"] = pd.to_datetime(e.entry_time, utc=True)
    merged = e.merge(g, on=["entry_time", "direction", "setup"], how="outer", suffixes=("_bt", "_bot"), indicator=True)
    return got, exp, merged


@unittest.skipUnless(BACKTEST.exists(), "backtest data is not on this machine")
class StrategyReplayTests(unittest.TestCase):
    def test_nq_matches_backtest(self):
        got, exp, merged = compare("NQ=F", "NQ", "trades_NQ_topdown_vwap_atr1x_sma200_15m.csv")
        self.assertEqual(len(exp), 53)
        self.assertEqual(len(got), len(exp))
        self.assertTrue((merged._merge == "both").all())
        for col in ["level", "entry", "stop", "target", "risk_pts"]:
            self.assertTrue(((merged[f"{col}_bt"] - merged[f"{col}_bot"]).abs() <= 0.011).all(), col)
        self.assertTrue((merged.level_type_bt == merged.level_type_bot).all())
        self.assertTrue((merged.exit_reason_bt == merged.exit_reason_bot).all())

    def test_gc_matches_backtest(self):
        got, exp, merged = compare("GC=F", "GC", "trades_GC_topdown_vwap_atr1x.csv")
        self.assertEqual(len(exp), 71)
        self.assertEqual(len(got), len(exp))
        self.assertTrue((merged._merge == "both").all())
        for col in ["level", "entry", "stop", "target", "risk_pts"]:
            self.assertTrue(((merged[f"{col}_bt"] - merged[f"{col}_bot"]).abs() <= 0.011).all(), col)
        self.assertTrue((merged.level_type_bt == merged.level_type_bot).all())
        self.assertTrue((merged.exit_reason_bt == merged.exit_reason_bot).all())

    def test_alert_contains_required_fields(self):
        got = sr.run_strategy(load_bars("NQ"), "NQ=F", session="morning")
        text = sr.format_alert(got.iloc[0].to_dict())
        for piece in ["SIGNAL", "NQ=F", "Setup:", "Level:", "Entry:", "Stop:", "Target:", "R:", "ET"]:
            self.assertIn(piece, text)


class StrategySelectionTests(unittest.TestCase):
    def test_default_strategy(self):
        args = type("A", (), {"strategy": None, "yf": "NQ=F"})()
        os.environ.pop("STRATEGY", None)
        self.assertEqual(bot.choose_strategy(args), "sr")
        args.yf = "GC=F"
        self.assertEqual(bot.choose_strategy(args), "sr")
        args.yf = "ES=F"
        self.assertEqual(bot.choose_strategy(args), "research")
        args.strategy = "research"
        args.yf = "NQ=F"
        self.assertEqual(bot.choose_strategy(args), "research")

    def test_missing_rules_does_not_block_sr(self):
        self.assertFalse(Path("/workspace/signal-bot/rules.json").exists())


if __name__ == "__main__":
    unittest.main()
