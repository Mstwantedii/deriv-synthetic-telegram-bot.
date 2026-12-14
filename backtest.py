import argparse
import asyncio
import json
import time

from deriv_client import DerivClient
from performance import summarize_r
from candle_store import GRANULARITIES, TARGET_CANDLES, CandleStore, sync_symbol
from dataclasses import replace

from strategy import Candle, StrategyConfig, analyze_mtf, config_for


def resample(candles: list[Candle], seconds: int) -> list[Candle]:
    grouped = {}
    for candle in candles:
        bucket = candle.epoch - candle.epoch % seconds
        if bucket not in grouped:
            grouped[bucket] = [candle.open, candle.high, candle.low, candle.close, bucket, 1]
        else:
            item = grouped[bucket]
            item[1] = max(item[1], candle.high)
            item[2] = min(item[2], candle.low)
            item[3] = candle.close
            item[5] += 1
    expected_bars = seconds // 300
    return [
        Candle(epoch=item[4], open=item[0], high=item[1], low=item[2], close=item[3])
        for _, item in sorted(grouped.items())
        if item[5] == expected_bars
    ]


def exit_for_candle(position: dict, candle: Candle) -> dict | None:
    if position["direction"] == "buy":
        stopped = candle.low <= position["stop"]
        targeted = candle.high >= position["take_profit"]
        if stopped:
            exit_price = min(candle.open, position["stop"])
        elif targeted:
            exit_price = max(candle.open, position["take_profit"])
        else:
            return None
        realized_r = (exit_price - position["entry"]) / (position["entry"] - position["stop"])
    else:
        stopped = candle.high >= position["stop"]
        targeted = candle.low <= position["take_profit"]
        if stopped:
            exit_price = max(candle.open, position["stop"])
        elif targeted:
            exit_price = min(candle.open, position["take_profit"])
        else:
            return None
        realized_r = (position["entry"] - exit_price) / (position["stop"] - position["entry"])
    return {
        "result": "win" if realized_r > 0 else "loss",
        "exit_price": exit_price,
        "realized_r": realized_r,
    }


def simulate(
    symbol: str,
    candles_5m: list[Candle],
    candles_15m: list[Candle],
    config: StrategyConfig,
    start: int = 0,
    end: int | None = None,
) -> dict:
    """Walk 5m candles chronologically over [start, end). Each decision sees only candles
    that had closed by then; entries are evaluated from the NEXT candle onward."""
    end = len(candles_5m) if end is None else end
    trades, taken, active = [], set(), None
    ready_15m = 0
    first = max(start, config.min_candles_5m - 1)
    for index in range(first, end):
        current = candles_5m[index]
        if active is not None:
            result = exit_for_candle(active, current)
            if result:
                trades.append({**active, **result, "exit_epoch": current.epoch})
                active = None
            continue
        close_time = current.epoch + 300
        while ready_15m < len(candles_15m) and candles_15m[ready_15m].epoch + 900 <= close_time:
            ready_15m += 1
        analysis = analyze_mtf(
            symbol,
            candles_5m[max(0, index - 399):index + 1],
            candles_15m[max(0, ready_15m - 400):ready_15m],
            config,
        )
        signal = analysis.signal
        if signal is None or (signal.direction, signal.trigger_epoch) in taken:
            continue
        taken.add((signal.direction, signal.trigger_epoch))
        active = {
            "direction": signal.direction,
            "entry_epoch": current.epoch,
            "entry": signal.entry,
            "stop": signal.stop,
            "take_profit": signal.take_profit,
            "planned_rr": abs(signal.take_profit - signal.entry) / abs(signal.entry - signal.stop),
            "score": analysis.score,
        }
    return {"trades": trades, "open_at_end": active is not None}


def summarize_segment(name: str, sim: dict, candles: int) -> dict:
    stats = summarize_r(trade["realized_r"] for trade in sim["trades"])
    planned = [trade["planned_rr"] for trade in sim["trades"]]
    return {
        "segment": name,
        "candles": candles,
        "valid_setups": len(sim["trades"]) + int(sim["open_at_end"]),
        "closed_trades": stats["trades"],
        "wins": stats["wins"],
        "losses": stats["losses"],
        "win_rate": _round(stats["win_rate"], 2),
        "profit_factor": _round(stats["profit_factor"], 3),
        "max_drawdown_r": _round(stats["max_drawdown_r"], 3),
        "avg_planned_rr": _round(sum(planned) / len(planned), 3) if planned else None,
        "avg_win_r": _round(stats["avg_win_r"], 3),
        "avg_loss_r": _round(stats["avg_loss_r"], 3),
        "expectancy_r": _round(stats["expectancy_r"], 4),
        "net_r": _round(stats["net_r"], 3),
        "max_consecutive_losses": stats["max_consecutive_losses"],
    }


def _round(value, digits):
    return None if value is None else round(value, digits)


def backtest_symbol(
    symbol: str,
    candles_5m: list[Candle],
    candles_15m: list[Candle],
    thresholds: tuple[float, ...] = (50.0, 60.0, 70.0),
    min_train_trades: int = 5,
    legacy: bool = False,
) -> dict:
    """Chronological 60/20/20 train/validation/out-of-sample split. The confluence
    threshold is chosen on train only (best expectancy with enough trades); validation
    and out-of-sample are then reported with that threshold and nothing else is tuned."""
    base = replace(config_for(symbol), legacy_ema=legacy)
    n = len(candles_5m)
    train_end, validation_end = int(n * 0.6), int(n * 0.8)
    result = {
        "symbol": symbol, "engine": "legacy_ema" if legacy else "ema_free",
        "candles_5m": n, "candles_15m": len(candles_15m),
    }
    if n < base.min_candles_5m + 100:
        result["error"] = f"insufficient history: {n} 5m candles"
        return result
    best, train_summaries = None, {}
    for threshold in thresholds:
        cfg = replace(base, min_score=threshold)
        sim = simulate(symbol, candles_5m, candles_15m, cfg, 0, train_end)
        summary = summarize_segment("train", sim, train_end)
        train_summaries[threshold] = summary
        expectancy = summary["expectancy_r"]
        if summary["closed_trades"] >= min_train_trades and expectancy is not None:
            if best is None or expectancy > train_summaries[best]["expectancy_r"]:
                best = threshold
    chosen = best if best is not None else base.min_score
    cfg = replace(base, min_score=chosen)
    validation = simulate(symbol, candles_5m, candles_15m, cfg, train_end, validation_end)
    oos = simulate(symbol, candles_5m, candles_15m, cfg, validation_end, n)
    result.update({
        "chosen_min_score": chosen,
        "threshold_selected_on_train": best is not None,
        "train": train_summaries[chosen] if chosen in train_summaries else None,
        "validation": summarize_segment("validation", validation, validation_end - train_end),
        "out_of_sample": summarize_segment("out_of_sample", oos, n - validation_end),
        "trades": validation["trades"] + oos["trades"],
    })
    return result


def compare_engines(symbol: str, candles_5m: list[Candle], candles_15m: list[Candle]) -> dict:
    """Run the previous EMA engine and the EMA-free engine on the identical dataset and split."""
    return {
        "symbol": symbol,
        "legacy_ema": backtest_symbol(symbol, candles_5m, candles_15m, legacy=True),
        "ema_free": backtest_symbol(symbol, candles_5m, candles_15m, legacy=False),
    }


async def run_backtest(
    app_id: str, symbol: str, count: int, store: CandleStore | None = None, refresh: bool = True,
    compare: bool = False,
) -> dict:
    store = store or CandleStore("candle-history.sqlite3")
    if refresh:
        client = DerivClient(app_id, lambda *args: None)
        for granularity in GRANULARITIES:
            outcome = await sync_symbol(client, store, symbol, granularity, max(count, TARGET_CANDLES))
            if not outcome["ok"]:
                print(f"warning: sync {symbol}/{granularity}s failed: {outcome['error']}")
    candles_5m = store.load(symbol, 300, count)
    candles_15m = store.load(symbol, 900, count // 3 + 50)
    if compare:
        return compare_engines(symbol, candles_5m, candles_15m)
    return backtest_symbol(symbol, candles_5m, candles_15m)


def main() -> None:
    parser = argparse.ArgumentParser(description="Backtest the multi-timeframe strategy on stored history")
    parser.add_argument("--app-id", default="1089")
    parser.add_argument("--symbols", nargs="+", default=["R_50", "R_75", "1HZ50V", "1HZ75V", "JD50", "JD75"])
    parser.add_argument("--count", type=int, default=TARGET_CANDLES)
    parser.add_argument("--database", default="candle-history.sqlite3")
    parser.add_argument("--offline", action="store_true", help="use stored candles only")
    parser.add_argument("--compare", action="store_true", help="compare legacy EMA engine with EMA-free engine")
    parser.add_argument("--output", default="backtest-results.json")
    args = parser.parse_args()
    store = CandleStore(args.database)
    results = [
        asyncio.run(run_backtest(args.app_id, symbol, args.count, store, not args.offline, args.compare))
        for symbol in args.symbols
    ]
    with open(args.output, "w", encoding="utf-8") as output:
        json.dump(results, output, indent=2)
    for item in results:
        print(json.dumps({k: v for k, v in item.items() if k != "trades"}, indent=2))


if __name__ == "__main__":
    main()
