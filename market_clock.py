#!/usr/bin/env python3
"""CME Globex weekly hours. Uses only the standard library for fast workflow checks."""
import argparse
import os
from datetime import datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/New_York")


def market_open(when=None):
    if when is None:
        when = datetime.now(TZ)
    if when.tzinfo is None:
        raise ValueError("Market clock requires a timezone-aware time.")
    t = when.astimezone(TZ)
    day = t.weekday()
    minute = t.hour * 60 + t.minute
    if day == 5:
        return False
    if day == 6:
        return minute >= 18 * 60
    if day == 4:
        return minute < 17 * 60
    return not (17 * 60 <= minute < 18 * 60)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workflow", action="store_true")
    args = ap.parse_args()
    manual = os.getenv("RUN_MANUAL") == "true"
    is_open = market_open()
    run = manual or is_open
    if args.workflow:
        with open(os.environ["GITHUB_OUTPUT"], "a") as out:
            out.write("run=" + ("true" if run else "false") + "\n")
    if not run:
        print("CME Globex is closed; skipping this run.")
    elif args.workflow:
        print("CME Globex is open." if is_open else "Manual run: checking signals while CME Globex is closed.")


if __name__ == "__main__":
    main()
