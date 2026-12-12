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
- `/start` turns on persistent automatic monitoring; `/end` turns it off. The monitor button toggles the same state.
- `/status` reports whether monitoring is on and tests the live Deriv candle connection; `/help` lists commands.

The setup uses a 4-hour trend if 200 completed 4h candles are available; when 200 completed 1h candles are also available, both trends must agree. Otherwise it falls back to a 1-hour trend with 200 completed candles. It then checks fresh, consecutive 15-minute and 5-minute candles, 15-minute trend/structure confirmation, and a 5-minute liquidity sweep followed by structure shift, fair-value gap, and a confirmed midpoint retest before issuing an entry. Stale, malformed, or gapped recent data is rejected instead of guessed. Entry, stop, and target are rounded to the market's quote precision; the target is kept at least 3R from the stop. This remains a technical setup, not a guarantee of execution or profit, and it cannot account for spread or slippage.

Repeated `/setup` requests for the same market, direction, and completed 5m trigger candle are logged once. The `/result` report separates actual exit-price results from button-declared target/stop hits and shows sample count, win rate, expectancy, net R, profit factor, and maximum drawdown. Use actual exit prices for evidence; button-selected outcomes assume exact target/stop fills. Results persist locally in `trade-results.sqlite3`, which is ignored by Git.

## Run in Codespaces

```bash
source .venv/bin/activate
pip install -r requirements.txt
python main.py
```

Set `TELEGRAM_BOT_TOKEN` in the ignored `.env` file. `DERIV_APP_ID` must be a numeric Deriv application ID (the default is `1089`); it is not your Deriv account API token. A non-numeric value is ignored and the default is used. Set `MONITOR_INTERVAL_SECONDS` to adjust the automatic scan interval (default 300 seconds, minimum 60 seconds). Do not put Telegram or Deriv account tokens in source files or commit them.

The market menu is built from the local allowlist, so it remains available when Deriv's optional active-symbol request is down. Live setup generation still requires fresh candles from Deriv; the WebSocket client tries both supported Deriv endpoints and `/status` checks whether candle data is currently reachable. If that check fails, the host's network or Deriv service must be fixed; code cannot supply missing live prices. You can send `V75` as plain text, or use `/setup` and choose the pair.

`/start` and `/end` control per-chat monitoring state persisted in the local database. Repeated monitoring data-error messages are limited to once every six hours unless the error changes. Monitoring only runs while this process is running.

Keep one process polling a Telegram bot token. Stop any previous `bot.py`/`main.py` process before starting the current `main.py`; Telegram returns HTTP 409 if another process is already polling.

Codespaces can stop or suspend when idle; no Python change can guarantee commands work while the Codespace is stopped or the network/Deriv is unavailable. For genuine 24/7 availability, run this bot on an always-on server or container host and configure restart-on-failure. Do not run duplicate instances with the same Telegram token.

## Backtest and tests

```bash
python backtest.py --symbol 1HZ75V --count 15000
pytest -q
```

Backtests use complete resampled candles, treat same-candle stop/target ambiguity as a stop first, and report expectancy, profit factor, and drawdown. They do not model spread, slippage, or all execution details. Backtests are historical estimates only; confirm data availability and verify strategy performance over a large out-of-sample sample before risking money.
