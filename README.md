# Factor Signal Bot

Two scripts:

- `research.py` scores factors (RSI, relative volume, VWAP distance, opening range, etc.) on historical bars. It picks the best side on the first 60% of the data and grades it on the last 40%, after costs. Rules that survive are written to `rules.json`.
- `signal_bot.py` watches for those rules on each newly closed bar and sends you an **alert**. It never places orders. Every signal is logged to `signals.csv` and scored once its hold period ends, so you get a live paper-trade record.

## Setup

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

## Workflow

```bash
# 1. Research (creates rules.json from whatever survives out-of-sample)
python research.py --yf NQ=F --interval 15m --period 60d --horizon 4 --cost 0.5

# 2. Run the bot (same symbol and interval as the research)
python signal_bot.py --yf NQ=F --interval 15m --period 30d

# or run one check at a time, e.g. from cron
python signal_bot.py --yf NQ=F --interval 15m --period 30d --once
```

If research finds no survivors, `rules.json` contains an empty rules list and the bot will refuse to run. That is a legitimate result, not a bug.

For a check that prints the Discord payload without sending anything or changing the signal log:

```bash
python signal_bot.py --yf NQ=F --interval 15m --period 30d --dry-run
```


## Support/resistance signals (default for NQ and gold)

For `NQ=F` and `GC=F`, the bot now uses `strategy_sr.py` by default. It does **not** need `rules.json`.

This is the top-down ruleset that was backtested during the morning windows:

- Levels: 1-hour swing highs/lows, 4-hour swing highs/lows, prior regular-session high/low, and overnight high/low from 18:00 ET to the session start. The saved best configs included 4-hour swings, so they are on by default. Set `SR_INCLUDE_4H=0` to drop them.
- Triggers on closed 5-minute bars: rejection or continuation, with trigger volume at least 1.5x the previous 20-bar average.
- Direction: longs only above session VWAP anchored at 18:00 ET, shorts only below. NQ also requires the last closed 15-minute close to be above (long) or below (short) the 15-minute 200 SMA.
- Stop: 1x the 15-minute ATR(14). Target: the next level or 2R, whichever is closer.
- Windows: by default, both instruments use the full CME Globex session, from Sunday 18:00 ET to Friday 17:00 ET, excluding the daily 17:00-18:00 ET break. This mode has not been separately backtested for performance. Overnight volume is thinner, so the relative 1.5x volume filter can trigger on less activity than during the regular session.
- In full or custom sessions, the last new entry is at 16:30 ET. Remaining paper trades are flattened at 16:55 ET, before the daily close. The bot only sends alerts; close any real position yourself.
- VWAP and the limit of 2 losing trades per day per symbol reset at 18:00 ET. Only one paper trade per symbol is open at a time. Two early overnight losses therefore stop signals for that symbol for the rest of that session.
- Overnight high/low becomes available only after the overnight range is complete: 09:30 ET for NQ and 08:20 ET for gold. Before then, the bot uses confirmed swing levels and the previous day's regular-session high/low. No unfinished overnight or current-day regular-session range is used.

### Session configuration

Set these environment variables locally, or create repository variables with the same names under **Settings → Secrets and variables → Actions → Variables**:

| Variable | Values |
|---|---|
| `SR_SESSION` | `full` (default) or `morning` (original NQ 09:30-11:30 ET and gold 08:20-11:00 ET, closed at the end of each window) |
| `SR_WINDOW_NQ`, `SR_WINDOW_GC` | Per-symbol override: `full`, `morning`, or one or more comma-separated `HH:MM-HH:MM` windows in ET |

Example: `SR_WINDOW_NQ=18:00-02:00,09:30-12:00`. Windows can cross midnight.
Custom windows still respect market hours, the 16:30 ET entry cutoff, and the 16:55 ET flatten time.
Trades opened during a custom window can remain open after that window ends until stop, target, or 16:55 ET.

Signals are logged to `sr_signals.csv`.

```bash
python signal_bot.py --yf NQ=F --once
python signal_bot.py --yf GC=F --dry-run
python signal_bot.py --yf NQ=F --strategy research --rules rules.json --once
```

Set `STRATEGY=research` to use the old `rules.json` path. `STRATEGY=sr` forces the support/resistance engine.

## Alerts (optional)

Set any of these environment variables, then test with `--test-alert`:

```bash
export TELEGRAM_BOT_TOKEN=...
export TELEGRAM_CHAT_ID=...
export DISCORD_WEBHOOK_URL=...
python signal_bot.py --yf NQ=F --interval 15m --test-alert
```

Create the Discord URL in the channel's **Edit Channel → Integrations → Webhooks → Copy Webhook URL**.
This bot uses a webhook, not a Discord bot token.
Local runs also read these variables from a `.env` file in the current working directory.
Environment variables take precedence over that file.

Failed Discord deliveries are saved in `signals.csv` and retried on the next check.
An undelivered entry signal expires when its holding period ends.
Run the offline tests with `python -m unittest discover -s tests -v`.

Never commit tokens. `.env` is in `.gitignore`.

## Important caveats

- A rule that survived one 60-day test among dozens of buckets can easily be luck. Treat `rules.json` as candidates, not proven edges. Re-run research on fresh data and compare.
- Let the bot paper-trade for weeks and check the `[forward test]` summary line before trusting anything with money.
- Free Yahoo futures data can be delayed and has gaps. The bot skips stale data, but verify against your broker's feed.
- Rules only apply to the symbol, bar size and cost assumptions they were researched with.
- Not financial advice. Trading futures carries substantial risk of loss.

## Running it on GitHub Actions (no server needed)

The workflow in `.github/workflows/signals.yml` runs `signal_bot.py --once` every 5 minutes and commits `sr_signals.csv` (and `signals.csv` if present) back to the repo, so the bot remembers past signals between runs.

1. **Choose the strategy.** The default support/resistance strategy needs no rules file. Only if you select `STRATEGY=research`, run `research.py` and commit `rules.json`.
2. **Add secrets** (optional, for phone alerts): repo **Settings → Secrets and variables → Actions → Secrets**, then add `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` and/or `DISCORD_WEBHOOK_URL`.
3. **Legacy research strategy for both markets** (optional): the default workflow already watches both NQ and gold. For `STRATEGY=research`, create and commit separate rules files:

   ```bash
   python research.py --yf NQ=F --interval 15m --period 60d --rules-out rules_NQ.json
   python research.py --yf GC=F --interval 15m --period 60d --rules-out rules_GC.json
   ```

   Then set the repository variable `SYMBOL` to `NQ=F,GC=F`. Each market needs at least one surviving rule; otherwise that market's check exits with an error.

4. **Change symbol or bar size** (optional): same page, **Variables** tab, add `SYMBOL` (e.g. `GC=F`) and `INTERVAL` (e.g. `15m`). Defaults are `NQ=F,GC=F` and `15m`. The support/resistance strategy always uses 5-minute bars. For the research strategy, symbol and interval must match `rules.json`.
5. **Turn it on:** go to the **Actions** tab, enable workflows if prompted, open **Signal bot**, and click **Run workflow**. Tick "test_alert" first to confirm notifications, then run it again without it.
6. **Watch it:** each run's log shows `checked bar ...`. New signals appear as alerts and as rows in `signals.csv`.

Things to know about Actions:
- **Use a private repo.** `signals.csv` and your rules would otherwise be public.
- **Schedules are not exact.** GitHub often starts scheduled runs 5-30 minutes late, and sometimes skips one. The workflow scans up to the last 12 bars for the support/resistance strategy so it can still catch a signal, and marks it "detected N min after that bar closed". Late alerts matter if your hold time is short.
- **Free minutes:** public repos are unlimited. Private repos get a monthly allowance, and a run every 15 minutes uses a good chunk of it. The default schedule checks every 5 minutes around the clock.
- **Closed market:** scheduled runs check New York time before installing dependencies. During the daily break and weekend they exit successfully without downloading data or committing logs. Manual dry runs can still load and print signals while the market is closed. Exchange holidays and early closes are not built into this clock; the bot skips stale data.
- **Inactivity:** GitHub disables scheduled workflows after about 60 days with no repo activity. The log commits usually count, but if it stops, re-enable it in the Actions tab.
- **Yahoo from cloud servers** sometimes rate-limits or blocks GitHub's IPs. The bot retries 3 times, but if runs keep failing, a small VPS or your own computer is more reliable.

Latency: GitHub Actions cron is not exact. A 5-minute schedule can still start several minutes late, and a run can be skipped. A 15-minute schedule can make an alert up to about 15 minutes late, plus any Yahoo delay. A small always-on host running the bot in a loop is more reliable for 5-minute entries.

The scheduled workflow watches `NQ=F,GC=F` unless the repository variable `SYMBOL` is set.

To count signals from a dry-run replay of recent sessions without sending anything:

```bash
python replay_sr.py --days 5
```

Replay buckets use the trigger bar's start time in ET: Asia 18:00-03:00, London 03:00-09:30, NY AM 09:30-12:00, and NY PM 12:00-17:00.
The original `python replay_sr.py` comparison uses morning mode because that is what the saved backtest used.
