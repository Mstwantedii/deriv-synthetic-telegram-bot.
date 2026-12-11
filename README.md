# Deriv Synthetic Telegram Signal Bot

This bot scans Deriv synthetic indices for a **Liquidity Sweep + Market Structure Shift + Fair Value Gap** setup and sends signal alerts to Telegram. It is a signal/analysis tool, not an automated trade executor.

## Strategy

- **15-minute chart:** EMA 50/EMA 200 determines broader trend.
- **5-minute chart:** EMA 50 confirms the intermediate direction.
- **1-minute chart:** Liquidity sweep, MSS, FVG, RSI 14, and ATR 14 confirm entry.
- **Risk/reward:** 1:3 by default.
- **No candles are placed in advance:** analysis runs every 5 seconds by default.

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
- `TELEGRAM_CHAT_ID`
- Optional `DERIV_APP_ID` (defaults to public test app ID `1089`)
- Optional `DERIV_SYMBOLS` (comma-separated, for example `R_100,R_50`)

To create a Telegram bot, message `@BotFather`, run `/newbot`, and copy the returned token. Send `/start` to the bot, then obtain `chat_id` from `https://api.telegram.org/bot<TOKEN>/getUpdates`.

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
