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
