# Deriv Synthetic Telegram Setup Bot

This bot reads Deriv synthetic-index candles and reports rule-based technical setups. It never places orders, and no pattern can guarantee a win or exact fill.

## Supported markets

The active-symbol list is filtered to:

- Volatility 50 and 75
- Volatility 50s and 75s
- Jump 50 and 75

Volatility 10, 25, 100, 10s, 25s, 100s, 150s and Jump 10, 25, 100 are excluded. `/markets` shows which allowed markets Deriv currently exposes.

## Telegram commands

- `/scan` opens pair-selection buttons; choose one market or **Scan all allowed markets**.
- `/scan v75` scans one market directly; `/scan all` scans all allowed active markets.
- When a scan finds setups, use the displayed **Run setup** button to request a fresh, detailed setup. When none are found, the bot still offers a pair-selection button.
- `/setup` opens pair-selection buttons; `/setup v75` requests one setup directly.
- `/result` lists open setups and lets you record a win or loss.
- `/result win SETUP_ID EXIT_PRICE` or `/result loss SETUP_ID EXIT_PRICE` computes the actual R multiple from the recorded entry and stop.
- `/start` turns on persistent automatic monitoring and triggers a scan immediately; `/end` turns it off. The monitor button toggles the same state.
- `/status` reports whether monitoring is on and tests the live Deriv candle connection; `/help` lists commands.

Setups use completed 15-minute candles only. The bot requires at least 200 completed candles, checks freshness and recent gaps, and looks for aligned EMA50/EMA200 trend and RSI momentum, followed by a recent liquidity sweep, market-structure shift, fair-value gap, and midpoint retest. A no-setup result reports the first unmet condition for buy and sell; data failures are reported separately. Entry, stop, and target are rounded to the configured market precision; the target is kept at least 3R from the stop. The entry is a historical midpoint reference, not a live quote: check the current bid/ask and spread because a different fill changes the risk/reward. This is not a guarantee of execution or profit.

Repeated `/setup` requests for the same market, direction, and completed 15m trigger candle are logged once. The `/result` report separates actual exit-price results from button-declared target/stop hits and shows sample count, win rate, expectancy, net R, profit factor, and maximum drawdown. Use actual exit prices for evidence; button-selected outcomes assume exact target/stop fills. Results persist locally in `trade-results.sqlite3`, which is ignored by Git.

## Run in Codespaces

```bash
source .venv/bin/activate
pip install -r requirements.txt
python main.py
```

Set `TELEGRAM_BOT_TOKEN` in the ignored `.env` file. The public Deriv market-data connection does not use `DERIV_APP_ID` or a Deriv account API token. Set `MONITOR_INTERVAL_SECONDS` to adjust the automatic scan interval (default 60 seconds, minimum 60 seconds). `/start` triggers an immediate scan; the interval controls later retries. A 15-minute setup can only be confirmed after a 15m candle closes, so polling every five seconds cannot guarantee a valid entry that quickly. Do not put Telegram or Deriv account tokens in source files or commit them.

The market menu is built from the local allowlist, so it remains available when Deriv's optional active-symbol request is down. Live setup generation still requires fresh candles from Deriv's public WebSocket endpoint; `/status` checks whether candle data is currently reachable. If that check fails, the host's network or Deriv service must be fixed; code cannot supply missing live prices. You can send `V75` as plain text, or use `/setup` and choose the pair.

`/start` and `/end` control per-chat monitoring state persisted in the local database. Repeated monitoring data-error messages are limited to once every six hours unless the error changes. Monitoring only runs while this process is running.

Keep one process polling a Telegram bot token. Stop any previous `bot.py`/`main.py` process before starting the current `main.py`; Telegram returns HTTP 409 if another process is already polling.

Codespaces can stop or suspend when idle; no Python change can guarantee commands work while the Codespace is stopped or the network/Deriv is unavailable. For genuine 24/7 availability, run this bot on an always-on server or container host and configure restart-on-failure. Do not run duplicate instances with the same Telegram token.

## Backtest and tests

```bash
pip install -r requirements-dev.txt
python backtest.py --symbol 1HZ75V --count 15000
pytest -q
```

`python test_ws.py` is a manual connectivity check for Deriv's public WebSocket; it is not part of the `pytest` suite.

Backtests use complete resampled candles, treat same-candle stop/target ambiguity as a stop first, and report expectancy, profit factor, and drawdown. They do not model spread, slippage, or all execution details. Backtests are historical estimates only; confirm data availability and verify strategy performance over a large out-of-sample sample before risking money.
