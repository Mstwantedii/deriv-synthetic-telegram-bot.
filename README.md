# Deriv Synthetic Telegram Signal Bot

This bot scans Deriv synthetic indices for a **Liquidity Sweep + Market Structure Shift + Fair Value Gap** setup and sends entry-level alerts to Telegram. It is a signal/analysis tool, not an automated trade executor.

## Strategy

- **Trend timeframe** (15 minutes by default): EMA 50/EMA 200 determines broader trend.
- **5-minute chart:** EMA 50 confirms intermediate direction.
- **1-minute chart:** a recent liquidity sweep must be followed by MSS and FVG; RSI 14 and ATR 14 confirm the entry and stop.
- **Risk/reward:** 1:3 by default.
- Entries use the latest completed 1-minute candle close; the current unfinished candle is ignored.
- The 5/10/15/30-minute timeframe argument selects the trend timeframe. The structure and entry charts remain 5m and 1m.

This is pattern-based synthetic market analysis, not proof of institutional order flow. Test a setup statistically before risking funds.

## Run locally

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python main.py
```

Fill `.env` with:

- `TELEGRAM_BOT_TOKEN`
- Optional `TELEGRAM_CHAT_ID` for background alerts (send `/start` to the bot first).
- Optional `DERIV_APP_ID` (defaults to public test app ID `1089`)
- Optional `DERIV_SYMBOLS` for background alerts (comma-separated Deriv symbols, for example `R_100,R_75`).

The bot resolves market aliases such as `v75`, `v75s`, and `jump50` from Deriv's active-symbol catalogue. `/markets` lists markets Deriv currently reports as available. Volatility 150 (1s) is intentionally excluded.

Telegram commands:

```text
/signal v75 15Min
/signal jump50 5Min 5
/analyze v75
/scan 15Min
/markets
```

`/signal` returns a setup only when the full strategy conditions are confirmed; otherwise it explicitly reports no confirmed setup. A risk budget is informational only—the bot does not calculate contract size or place orders.

To create a Telegram bot, message `@BotFather`, run `/newbot`, and copy the returned token into `.env`. Send `/start` to the bot.

## Backtest

```bash
python backtest.py --symbol R_100 --count 5000
```

The result is written to `backtest-results.json`. Fetching more historical 1-minute data may require pagination and a registered Deriv app ID.

## Test

```bash
pip install pytest
pytest -q
```
