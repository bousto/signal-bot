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

If research finds no survivors, `rules.json` is empty and the bot will refuse to run. That is a legitimate result, not a bug.

## Alerts (optional)

Set any of these environment variables, then test with `--test-alert`:

```bash
export TELEGRAM_BOT_TOKEN=...
export TELEGRAM_CHAT_ID=...
export DISCORD_WEBHOOK_URL=...
python signal_bot.py --yf NQ=F --interval 15m --test-alert
```

Never commit tokens. `.env` is in `.gitignore`.

## Important caveats

- A rule that survived one 60-day test among dozens of buckets can easily be luck. Treat `rules.json` as candidates, not proven edges. Re-run research on fresh data and compare.
- Let the bot paper-trade for weeks and check the `[forward test]` summary line before trusting anything with money.
- Free Yahoo futures data can be delayed and has gaps. The bot skips stale data, but verify against your broker's feed.
- Rules only apply to the symbol, bar size and cost assumptions they were researched with.
- Not financial advice. Trading futures carries substantial risk of loss.

## Running it on GitHub Actions (no server needed)

The workflow in `.github/workflows/signals.yml` runs `signal_bot.py --once` every 15 minutes on weekdays and commits `signals.csv` back to the repo, so the bot remembers past signals between runs.

1. **Commit `rules.json`.** Run `research.py` on your computer first, then commit the `rules.json` it creates. The Action reads it from the repo.
2. **Add secrets** (optional, for phone alerts): repo **Settings → Secrets and variables → Actions → Secrets**, then add `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` and/or `DISCORD_WEBHOOK_URL`.
3. **Change symbol or bar size** (optional): same page, **Variables** tab, add `SYMBOL` (e.g. `GC=F`) and `INTERVAL` (e.g. `15m`). Defaults are `NQ=F` and `15m`. These must match what `rules.json` was researched on.
4. **Turn it on:** go to the **Actions** tab, enable workflows if prompted, open **Signal bot**, and click **Run workflow**. Tick "test_alert" first to confirm notifications, then run it again without it.
5. **Watch it:** each run's log shows `checked bar ...`. New signals appear as alerts and as rows in `signals.csv`.

Things to know about Actions:
- **Use a private repo.** `signals.csv` and your rules would otherwise be public.
- **Schedules are not exact.** GitHub often starts scheduled runs 5-30 minutes late, and sometimes skips one. The bot scans the last 3 bars each run so it can still catch a signal, and marks it "detected N min after that bar closed". Late alerts matter if your hold time is short.
- **Free minutes:** public repos are unlimited. Private repos get a monthly allowance, and a run every 15 minutes uses a good chunk of it. The default schedule covers the US session only to save minutes.
- **Hours:** rules that fire in overnight or Asia buckets will be missed unless you widen the cron hours.
- **Inactivity:** GitHub disables scheduled workflows after about 60 days with no repo activity. The log commits usually count, but if it stops, re-enable it in the Actions tab.
- **Yahoo from cloud servers** sometimes rate-limits or blocks GitHub's IPs. The bot retries 3 times, but if runs keep failing, a small VPS or your own computer is more reliable.
