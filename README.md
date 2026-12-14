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
- `/marketstatus` shows, per market, price, last candle, candle counts, 15m bias, 5m setup, confluence score and why a signal is or isn't generated.
- `/history` shows stored 5m/15m candle counts, gaps and last sync status for every market.
- `/status` reports whether monitoring is on and tests the live Deriv candle connection; `/help` lists commands.

Setups use completed candles only: 15m candles set the bias and 5m candles trigger entries (see *Strategy and history* below). The bot requires at least 200 completed candles, checks freshness and recent gaps, and uses price action only: 15m swing structure sets the bias, then 5m BOS/CHoCH, displacement, fair-value gap or order block, and a retest. A no-setup result reports the first unmet condition for buy and sell; data failures are reported separately. Entry, stop, and target are rounded to the configured market precision; the target is kept at least 3R from the stop. The entry is a historical midpoint reference, not a live quote: check the current bid/ask and spread because a different fill changes the risk/reward. This is not a guarantee of execution or profit.

Repeated `/setup` requests for the same market, direction, and completed 15m trigger candle are logged once. The `/result` report separates actual exit-price results from button-declared target/stop hits and shows sample count, win rate, expectancy, net R, profit factor, and maximum drawdown. Use actual exit prices for evidence; button-selected outcomes assume exact target/stop fills. Results persist locally in `trade-results.sqlite3`, which is ignored by Git.

## Strategy and history

- **History**: `ticks_history` candles (5m and 15m, target 2,000 each) are paged backwards, retried on failure, and stored in `candle-history.sqlite3` (override with `HISTORY_DATABASE`). Only completed candles are stored; duplicates are ignored, gaps are detected and re-requested, and each scan fetches only new candles. Markets come from `active_symbols` (filtered to the allowed list), falling back to the configured mappings if that call fails.
- **15m bias**: swing structure alone (HH/HL bullish, LH/LL bearish). Ranging structure gives no bias; a trend whose latest close already broke its last swing is reported as conflicting structure. No EMA or moving-average filter is used anywhere in the default engine.
- **5m trigger** (in the bias direction): BOS/CHoCH, then an unmitigated FVG or order block, then a retest on the latest completed candle. Liquidity sweeps, displacement, premium/discount position in the 15m range, 15m supply/demand/S-R zones, candlestick patterns, breakout-retest and a minor RSI confirmation add to a confluence score (nothing but structure can create a trade). ATR is used only for stop placement and the risk check. The score is the weighted share of conditions actually detected; a setup does not need every component: the structural core (bias, break, FVG/order block, retest) qualifies it, `min_confirmations` (default 1) extra confirmations are required, and the score only grades it (A+/A/B). Precision gates: the retest candle must close in the trade direction (`require_rejection`) and the entry is tightened to the flipped level when present. `min_score` defaults to 0 (the backtest picks 0/50/60/70 on train only) Per-symbol overrides live in `SYMBOL_OVERRIDES` in `strategy.py` and are untuned.
- **Diagnostics**: every no-trade result is categorised (no valid setup, insufficient data, data/API failure, indicator failure, conflicting structure, risk rejected) and logged with its reason. Set `LOG_LEVEL=DEBUG` for more.
- **Inverse levels**: a 15m swing level broken by a close and held since (resistance turned support, or the mirror) narrows the entry band and adds a minor score component (`StrategyConfig.inverse_levels`).
- **Backtest / comparison**: see "Backtest and tests" below.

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
python backtest.py --symbols R_50 R_75 1HZ50V 1HZ75V JD50 JD75 --count 2000 --spread-bps 0 2   # fetch + compare
python backtest.py --offline --symbols R_75      # stored candles only
python backtest.py --offline --min-score 60      # same threshold for every engine
pytest -q
```

Outputs `comparison-report.md` and `backtest-results.json`. Engines compared on identical cleaned candles, split epochs and execution model: `legacy_ema` (comparison only), `ema_free` (default) and `ema_free_no_inverse`. Reports are per symbol and per spread, with train/validation/out-of-sample segments, market regimes (reporting only), win rate with 95% CI, profit factor, expectancy (R), net R, max drawdown, average planned RR and max consecutive losses.

Assumptions: signals use completed candles; entry fills at the next candle's open; the spread is an assumed basis-point value (Deriv candles have no bid/ask); same-candle stop and target counts as a stop; gaps fill at the open; slippage and commissions are not modelled; decisions are skipped across missing candles. Segments under 30 trades are flagged LOW SAMPLE and must not be read as reliable. These are backtest results, not live results; `/result` performance is separately labelled live/forward.
