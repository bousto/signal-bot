#!/usr/bin/env python3
"""
strategy_sr.py - Kenny's top-down support/resistance strategy on closed 5-minute bars.

Port of the backtest in topdown.py / backtest.py:
  NQ: levels 1h + 4h swings + prior RTH high/low + overnight high/low,
      VWAP direction, 15m 200 SMA direction, stop 1x 15m ATR(14)
  GC: same levels and VWAP direction, no moving-average filter, stop 1x 15m ATR(14)

Default SR_SESSION=full watches the whole Globex session. SR_SESSION=morning
restores the original morning windows used by the backtest.

4h swings are included because the saved best-config trades used them
(levels="topdown"). Set include_4h=False to drop them.

The engine walks every session in order so one-position-at-a-time and the
two-loss daily stop match the backtest. It does not place orders.
"""
from __future__ import annotations

import os
import re

import numpy as np
import pandas as pd

from market_clock import market_open

TZ = "America/New_York"

INSTR = {
    "NQ": dict(
        tick=0.25, buffer=2.0, merge=2.0,
        rth=("09:30", "16:00"), on_end="09:30", win=("09:30", "11:30"),
        pv=20.0, comm=4.0, ma_filter="sma200_15m",
    ),
    "GC": dict(
        tick=0.10, buffer=0.5, merge=0.5,
        rth=("08:20", "13:30"), on_end="08:20", win=("08:20", "11:00"),
        pv=100.0, comm=4.0, ma_filter=None,
    ),
}

SYMBOL_TO_INST = {
    "NQ=F": "NQ", "MNQ=F": "NQ",
    "GC=F": "GC", "MGC=F": "GC",
}

# Isolated bad prints corrected in the backtest data.
BAD_PRINTS = {
    "NQ": [("2026-10-30 15:00", "open_high")],
    "GC": [("2026-11-09 09:25", "open_low")],
}


def instrument_for(symbol):
    key = symbol.strip().upper()
    if key in SYMBOL_TO_INST:
        return SYMBOL_TO_INST[key]
    if key in INSTR:
        return key
    raise ValueError(f"{symbol} is not an NQ or gold futures symbol supported by the S/R strategy.")


def tmin(value):
    hour, minute = value.split(":")
    return int(hour) * 60 + int(minute)


def parse_windows(value):
    windows = []
    for part in value.split(","):
        part = part.strip()
        m = re.fullmatch(r"(\d{2}):(\d{2})-(\d{2}):(\d{2})", part)
        if not m:
            raise ValueError(f"Invalid SR window {part!r}; use HH:MM-HH:MM in New York time.")
        h0, m0, h1, m1 = map(int, m.groups())
        if not (0 <= h0 < 24 and 0 <= h1 < 24 and 0 <= m0 < 60 and 0 <= m1 < 60):
            raise ValueError(f"Invalid SR window {part!r}.")
        w0, w1 = h0 * 60 + m0, h1 * 60 + m1
        if w0 == w1:
            raise ValueError("SR window start and end must differ; use full for the whole session.")
        windows.append((w0, w1))
    return windows


def session_config(symbol, session=None):
    inst = instrument_for(symbol)
    global_mode = (os.getenv("SR_SESSION") or "full").strip().lower()
    if session is None:
        if global_mode not in ("full", "morning"):
            raise ValueError("SR_SESSION must be full or morning.")
        # Validate both overrides so a configuration error is not silently ignored.
        for name in INSTR:
            override = (os.getenv(f"SR_WINDOW_{name}") or "").strip().lower()
            if override and override not in ("full", "morning"):
                parse_windows(override)
        mode = (os.getenv(f"SR_WINDOW_{inst}") or global_mode).strip().lower()
    else:
        mode = session.strip().lower()
    if mode == "full":
        return mode, [(18 * 60, 17 * 60)]
    if mode == "morning":
        w = INSTR[inst]["win"]
        return mode, [(tmin(w[0]), tmin(w[1]))]
    return "custom", parse_windows(mode)


def describe_session(symbol, session=None):
    mode, windows = session_config(symbol, session)
    def fmt(n):
        return f"{n // 60:02d}:{n % 60:02d}"
    text = ", ".join(f"{fmt(a)}-{fmt(b)}" for a, b in windows)
    return f"{mode} ({text} ET)"


def in_windows(minute, windows):
    for start, end in windows:
        if start < end:
            if start <= minute < end:
                return True
        elif minute >= start or minute < end:
            return True
    return False


def normalize_bars(df):
    """Accept Yahoo-style or backtest CSV bars and return ET-indexed OHLCV."""
    out = df.copy()
    if not isinstance(out.index, pd.DatetimeIndex):
        time_col = next((c for c in out.columns if str(c).lower() in ("datetime", "timestamp", "date", "time")), None)
        if time_col is None:
            raise ValueError("Bars need a datetime index or column.")
        out.index = pd.to_datetime(out[time_col], utc=True)
        out = out.drop(columns=[time_col])
    if out.index.tz is None:
        out.index = out.index.tz_localize("UTC")
    out.index = out.index.tz_convert(TZ)
    rename = {}
    for col in out.columns:
        low = str(col).strip().lower().replace(" ", "_")
        if low in ("open", "high", "low", "close", "volume"):
            rename[col] = low.capitalize()
    out = out.rename(columns=rename)
    need = ["Open", "High", "Low", "Close", "Volume"]
    missing = [c for c in need if c not in out.columns]
    if missing:
        raise ValueError(f"Bars are missing columns: {missing}")
    out = out[need].astype(float).sort_index()
    out = out[~out.index.duplicated(keep="last")]
    return out.dropna(subset=["Open", "High", "Low", "Close"])


def clean_bad_prints(df, inst):
    df = df.copy()
    for ts, kind in BAD_PRINTS.get(inst, []):
        t = pd.Timestamp(ts, tz=TZ)
        if t not in df.index:
            continue
        i = df.index.get_loc(t)
        if i == 0 or i + 1 >= len(df):
            continue
        pc = df.Close.iloc[i - 1]
        df.iat[i, df.columns.get_loc("Open")] = pc
        if kind == "open_high":
            df.iat[i, df.columns.get_loc("High")] = max(pc, df.High.iloc[i + 1], df.Close.iloc[i])
        else:
            df.iat[i, df.columns.get_loc("Low")] = min(pc, df.Low.iloc[i + 1], df.Close.iloc[i])
    return df


def resample(df5, rule, offset_hours=0):
    x = df5.copy()
    naive = x.index.tz_localize(None)
    if offset_hours:
        naive = naive - pd.Timedelta(hours=offset_hours)
    x.index = naive
    h = x.resample(rule, label="left", closed="left").agg(
        {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}
    ).dropna()
    idx = h.index + pd.Timedelta(hours=offset_hours) if offset_hours else h.index
    h.index = idx.tz_localize(TZ, ambiguous="NaT", nonexistent="shift_forward")
    return h[h.index.notna()]


def swings_tf(bars, bar_hours, n, tag):
    """Fractal pivots, n bars each side. confirm_time = close of the n-th bar to the right."""
    highs = bars.High.values
    lows = bars.Low.values
    idx = bars.index
    out = []
    dur = pd.Timedelta(hours=bar_hours)
    for i in range(n, len(bars) - n):
        conf = idx[i + n] + dur
        if all(highs[i] > highs[i - k] for k in range(1, n + 1)) and all(highs[i] > highs[i + k] for k in range(1, n + 1)):
            out.append((conf, float(highs[i]), idx[i], tag))
        if all(lows[i] < lows[i - k] for k in range(1, n + 1)) and all(lows[i] < lows[i + k] for k in range(1, n + 1)):
            out.append((conf, float(lows[i]), idx[i], tag))
    out.sort(key=lambda item: item[0])
    return out


def prep_15m(df5):
    m = resample(df5, "15min")
    m["ema20"] = m.Close.ewm(span=20, adjust=False).mean()
    prev = m.Close.shift(1)
    tr = pd.concat([m.High - m.Low, (m.High - prev).abs(), (m.Low - prev).abs()], axis=1).max(axis=1)
    m["atr14"] = tr.ewm(alpha=1 / 14, adjust=False).mean()
    m["end"] = m.index + pd.Timedelta(minutes=15)
    m["sma200"] = m.Close.rolling(200, min_periods=200).mean()
    return m


def _as_utc_naive(ts):
    return np.datetime64(pd.Timestamp(ts).tz_convert("UTC").tz_localize(None))


def lookup_15m(m, t):
    i = np.searchsorted(m.end.values, _as_utc_naive(t), side="right") - 1
    if i < 0:
        return None
    return m.iloc[i]


def ma_allows(name, m15, bar_end, direction):
    row = lookup_15m(m15, bar_end)
    if row is None:
        return False
    ref = row.Close
    val = row["sma200"] if name == "sma200_15m" else row["ema20"]
    if val != val:
        return False
    up = ref > val
    if direction == 1:
        return bool(up)
    return bool((not up) and ref != val)


def source_of(name):
    srcs = set()
    for part in str(name).split("+"):
        if part in ("PDH", "PDL", "ONH", "ONL"):
            srcs.add("daily/overnight")
        elif part == "SW4H":
            srcs.add("4h")
        elif part in ("SW1H", "SW"):
            srcs.add("1h")
    if len(srcs) > 1:
        return "mixed (" + " + ".join(sorted(srcs)) + ")"
    return srcs.pop() if srcs else "unknown"


def prepare(df, inst):
    d = df.copy()
    d["start"] = d.index
    d["end"] = d.index + pd.Timedelta(minutes=5)
    d["sess"] = (d.index + pd.Timedelta(hours=6)).date
    d["mend_start"] = d.index.hour * 60 + d.index.minute
    d["volavg"] = d.Volume.shift(1).rolling(20, min_periods=20).mean()
    tp = (d.High + d.Low + d.Close) / 3
    vol = d.Volume.clip(lower=0)
    pv = (tp * vol).groupby(d.sess).cumsum()
    cv = vol.groupby(d.sess).cumsum()
    d["vwap"] = np.where(cv > 0, pv / cv.replace(0, np.nan), np.nan)
    d["vwap"] = d.groupby("sess").vwap.ffill()
    d["prev_close"] = d.Close.shift(1)
    return d


def build_day_levels(d, inst):
    cfg = INSTR[inst]
    r0, r1 = tmin(cfg["rth"][0]), tmin(cfg["rth"][1])
    on_end = tmin(cfg["on_end"])
    sessions = list(pd.unique(d.sess))
    rth = {}
    for sess, group in d.groupby("sess"):
        minute = group.mend_start
        selected = group[(minute >= r0) & (minute < r1)]
        if len(selected):
            rth[sess] = (selected.High.max(), selected.Low.min())
    levels = {}
    for k, sess in enumerate(sessions):
        group = d[d.sess == sess]
        prev = None
        for prior in reversed(sessions[:k]):
            if prior in rth:
                prev = rth[prior]
                break
        minute = group.mend_start
        overnight = group[(minute >= 18 * 60) | (minute < on_end)]
        onhl = (overnight.High.max(), overnight.Low.min()) if len(overnight) else None
        static = []
        if prev:
            static += [("PDH", prev[0]), ("PDL", prev[1])]
        if onhl:
            static += [("ONH", onhl[0]), ("ONL", onhl[1])]
        levels[sess] = dict(static=static, has_prev=prev is not None)
    return levels, sessions


def merge_levels(levels, tol):
    levels = sorted(levels, key=lambda item: item[1])
    out = []
    for name, price in levels:
        if out and abs(price - out[-1][1]) <= tol:
            out[-1] = (out[-1][0] + "+" + name, out[-1][1])
        else:
            out.append((name, price))
    return out


def run_strategy(df5, symbol, include_4h=True, vol_mult=1.5, swing_days_1h=5,
                 swing_days_4h=20, retest_window_bars=12, session=None):
    """Return one row per completed or still-open trade, matching the backtest."""
    inst = instrument_for(symbol)
    cfg = INSTR[inst]
    raw = clean_bad_prints(normalize_bars(df5), inst)
    d = prepare(raw, inst)
    h1 = resample(raw, "1h")
    h4 = resample(raw, "4h", 18)
    m15 = prep_15m(raw)
    sw1 = swings_tf(h1, 1, 2, "SW1H")
    sw4 = swings_tf(h4, 4, 2, "SW4H") if include_4h else []
    day_levels, _sessions = build_day_levels(d, inst)
    mode, windows = session_config(symbol, session)
    w0, w1 = tmin(cfg["win"][0]), tmin(cfg["win"][1])
    overnight_end = tmin(cfg["on_end"])
    tick = cfg["tick"]
    cost_pts = 2 * tick + cfg["comm"] / cfg["pv"]
    ma_filter = cfg["ma_filter"]
    rows = d.reset_index(drop=True)
    trades = []

    def record(pos, exit_time, px, why, bars_held, sess):
        if px is None:
            gross = net = result_r = np.nan
        else:
            gross = (px - pos["entry"]) * pos["dir"]
            net = gross - cost_pts
            result_r = net / pos["risk"]
        trades.append(dict(
            instrument=inst,
            symbol=symbol,
            session=str(sess),
            setup=pos["setup"],
            direction="long" if pos["dir"] == 1 else "short",
            level_type=pos["lname"],
            level_source=source_of(pos["lname"]),
            level=round(pos["level"], 2),
            bar_time=pos["bar_time"],
            entry_time=pos["entry_time"],
            entry=round(pos["entry"], 2),
            stop=round(pos["stop"], 2),
            target=round(pos["target"], 2),
            risk_pts=round(pos["risk"], 2),
            exit_time=str(exit_time) if exit_time is not None else "",
            exit=round(px, 2) if px is not None else np.nan,
            exit_reason=why,
            gross_pts=round(gross, 3) if px is not None else np.nan,
            cost_pts=round(cost_pts, 3),
            net_pts=round(net, 3) if px is not None else np.nan,
            R=round(result_r, 4) if px is not None else np.nan,
            vwap=round(pos["vwap"], 2) if pos["vwap"] == pos["vwap"] else None,
            atr15=pos["atr"],
            vol_ratio=round(pos["vol_ratio"], 2),
            bars_held=bars_held,
            status="open" if why == "open" else "closed",
        ))
        return result_r

    latest_session = rows.sess.iloc[-1] if len(rows) else None
    for sess, group in rows.groupby("sess"):
        info = day_levels[sess]
        if not info["has_prev"]:
            continue
        indexes = group.index.tolist()
        pending, pos, losses, day_done = [], None, 0, False
        for j_pos, i in enumerate(indexes):
            r = rows.loc[i]
            bar_end = r.end
            mend_end = bar_end.hour * 60 + bar_end.minute
            mend_start = r.mend_start
            if mode == "morning":
                in_window_entry = (mend_end > w0) and (mend_end <= w1) and not (mend_start >= 17 * 60)
                is_last_window_bar = mend_end == w1
                flatten_now = is_last_window_bar
            else:
                bar_open = market_open(r.start.to_pydatetime())
                after_cutoff = 16 * 60 + 30 < mend_end < 18 * 60
                in_window_entry = bar_open and not after_cutoff and in_windows(int(mend_start), windows)
                is_last_window_bar = False
                flatten_now = 16 * 60 + 55 <= mend_end < 18 * 60

            if pos is not None and i > pos["entry_i"]:
                ex = None
                if pos["dir"] == 1:
                    if r.Open <= pos["stop"]:
                        ex = (r.Open, "stop_gap")
                    elif r.Low <= pos["stop"]:
                        ex = (pos["stop"], "stop")
                    elif r.Open >= pos["target"]:
                        ex = (r.Open, "target_gap")
                    elif r.High >= pos["target"]:
                        ex = (pos["target"], "target")
                else:
                    if r.Open >= pos["stop"]:
                        ex = (r.Open, "stop_gap")
                    elif r.High >= pos["stop"]:
                        ex = (pos["stop"], "stop")
                    elif r.Open <= pos["target"]:
                        ex = (r.Open, "target_gap")
                    elif r.Low <= pos["target"]:
                        ex = (pos["target"], "target")
                if ex is None and flatten_now:
                    ex = (r.Close, "time")
                if ex is None and j_pos == len(indexes) - 1 and sess != latest_session:
                    ex = (r.Close, "session_end")
                if ex is not None:
                    px, why = ex
                    result_r = record(pos, bar_end, px, why, i - pos["entry_i"], sess)
                    if result_r < 0:
                        losses += 1
                        if losses >= 2:
                            day_done = True
                    pos = None
                    continue

            if pos is not None:
                continue

            levels = list(info["static"])
            if mode != "morning":
                # Current overnight range is used only after it is complete.
                if mend_start >= 18 * 60 or mend_start < overnight_end:
                    levels = [(name, price) for name, price in levels if name not in ("ONH", "ONL")]
            cut1 = bar_end - pd.Timedelta(days=swing_days_1h + 3)
            for conf, price, pivot_time, tag in sw1:
                if conf <= bar_end and pivot_time >= cut1:
                    levels.append((tag, price))
            if include_4h:
                cut4 = bar_end - pd.Timedelta(days=swing_days_4h + 8)
                for conf, price, pivot_time, tag in sw4:
                    if conf <= bar_end and pivot_time >= cut4:
                        levels.append((tag, price))
            levels = merge_levels(levels, cfg["merge"])
            prices = [price for _, price in levels]
            prev_close, high, low, close = r.prev_close, r.High, r.Low, r.Close
            vol, vol_avg = r.Volume, r.volavg
            if not (vol_avg == vol_avg) or vol_avg <= 0 or prev_close != prev_close:
                continue
            high_vol = vol >= vol_mult * vol_avg
            low_vol = vol < vol_avg

            cont_signal = None
            still = []
            for pending_break in pending:
                level = pending_break["level"]
                if i - pending_break["bar_i"] > retest_window_bars:
                    continue
                if pending_break["dir"] == 1:
                    if close < level:
                        continue
                    if low <= level and close > level and low_vol and i > pending_break["bar_i"]:
                        if cont_signal is None:
                            cont_signal = dict(pending_break)
                        continue
                else:
                    if close > level:
                        continue
                    if high >= level and close < level and low_vol and i > pending_break["bar_i"]:
                        if cont_signal is None:
                            cont_signal = dict(pending_break)
                        continue
                still.append(pending_break)
            pending = still

            if high_vol:
                for name, level in levels:
                    if prev_close <= level and close > level:
                        pending.append(dict(level=level, dir=1, bar_i=i, name=name))
                    elif prev_close >= level and close < level:
                        pending.append(dict(level=level, dir=-1, bar_i=i, name=name))

            if not in_window_entry or day_done or is_last_window_bar:
                continue

            sig = None
            if high_vol:
                longs = [(name, level) for name, level in levels if prev_close > level and low <= level and close > level]
                shorts = [(name, level) for name, level in levels if prev_close < level and high >= level and close < level]
                if longs and not shorts:
                    name, level = min(longs, key=lambda item: item[1])
                    sig = dict(setup="rejection", dir=1, level=level, lname=name)
                elif shorts and not longs:
                    name, level = max(shorts, key=lambda item: item[1])
                    sig = dict(setup="rejection", dir=-1, level=level, lname=name)
            if sig is None and cont_signal is not None:
                level = cont_signal["level"]
                sig = dict(
                    setup="continuation",
                    dir=cont_signal["dir"],
                    level=level,
                    lname=cont_signal["name"],
                )
            if sig is None:
                continue

            m = lookup_15m(m15, bar_end)
            atr = float(m.atr14) if m is not None else np.nan
            vwap = r.vwap
            if vwap != vwap:
                continue
            if sig["dir"] == 1 and not close > vwap:
                continue
            if sig["dir"] == -1 and not close < vwap:
                continue
            if ma_filter and not ma_allows(ma_filter, m15, bar_end, sig["dir"]):
                continue
            if atr != atr:
                continue

            entry = float(close)
            stop = entry - sig["dir"] * atr
            risk = (entry - stop) * sig["dir"]
            if risk <= tick:
                continue
            two_r = entry + sig["dir"] * 2 * risk
            if sig["dir"] == 1:
                nxt = [price for price in prices if price > entry + tick]
                target = min(two_r, min(nxt)) if nxt else two_r
            else:
                nxt = [price for price in prices if price < entry - tick]
                target = max(two_r, max(nxt)) if nxt else two_r

            pos = dict(
                setup=sig["setup"], dir=sig["dir"], level=sig["level"], lname=sig["lname"],
                entry=entry, stop=stop, target=target, risk=risk, entry_i=i,
                bar_time=r.start, entry_time=bar_end,
                vwap=r.vwap, vol_ratio=vol / vol_avg, atr=round(atr, 2),
            )

        if pos is not None:
            # Session is still in progress, or the last bar did not close the trade.
            # The backtest closes leftovers at the session's last bar. If that last
            # bar is the newest downloaded bar and the session has not ended, keep it open.
            last = rows.loc[indexes[-1]]
            session_finished = j_pos == len(indexes) - 1 and _session_complete(last, sess, rows)
            if session_finished:
                record(pos, last.end, last.Close, "session_end", None, sess)
            else:
                record(pos, None, None, "open", None, sess)
            pos = None
    return pd.DataFrame(trades)


def _session_complete(last_row, sess, rows):
    """True when later data exists for a newer session, so this session is over."""
    later = rows[rows.sess > sess]
    return len(later) > 0


def format_alert(trade, detected_late_min=None):
    side = str(trade["direction"]).upper()
    entry_time = pd.Timestamp(trade["entry_time"])
    if entry_time.tzinfo is None:
        entry_time = entry_time.tz_localize(TZ)
    else:
        entry_time = entry_time.tz_convert(TZ)
    lines = [
        f"SIGNAL {side} {trade['symbol']}",
        f"Setup: {trade['setup']}",
        f"Level: {float(trade['level']):.2f} ({trade['level_type']}, {trade['level_source']})",
        f"Entry: {float(trade['entry']):.2f}",
        f"Stop: {float(trade['stop']):.2f}",
        f"Target: {float(trade['target']):.2f}",
        f"R: {float(trade['risk_pts']):.2f} pts",
        f"Time: {entry_time:%Y-%m-%d %H:%M} ET",
    ]
    if detected_late_min is not None and detected_late_min >= 1:
        lines.append(f"(detected {detected_late_min:.0f} min after that bar closed)")
    return "\n".join(lines)


def format_result(trade):
    side = str(trade["direction"]).upper()
    return (
        f"RESULT {side} {trade['symbol']} {trade['setup']} "
        f"entry {float(trade['entry']):.2f} -> exit {float(trade['exit']):.2f} "
        f"({trade['exit_reason']}) | {float(trade['R']):+.2f}R"
    )
