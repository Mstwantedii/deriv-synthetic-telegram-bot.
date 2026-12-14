import argparse
import asyncio
import json
from collections import Counter
from dataclasses import dataclass, replace

from candle_store import GRANULARITIES, TARGET_CANDLES, CandleStore, sync_symbol
from deriv_client import DerivClient
from strategy import Candle, StrategyConfig, analyze_mtf, config_for
from validation import (
    BACKTEST_BANNER, clean_candles, regime_breakdown, render_report, tag_regime, trade_stats,
)

ENGINE_FLAGS = {
    "legacy_ema": {"legacy_ema": True, "inverse_levels": False, "min_score": 60.0, "require_rejection": False},
    "ema_free": {},
    "ema_free_no_inverse": {"inverse_levels": False},
}
DEFAULT_THRESHOLDS = (0.0, 50.0, 60.0, 70.0)
MIN_TRAIN_TRADES = 10


@dataclass(frozen=True)
class ExecutionModel:
    """Deriv candles contain no bid/ask, so the spread is an explicit assumption:
    full spread in basis points of price, split evenly around the candle price."""
    spread_bps: float = 0.0

    def half(self, price: float) -> float:
        return price * self.spread_bps / 20000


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


def exit_for_candle(position: dict, candle: Candle, half_spread: float = 0.0) -> dict | None:
    """Longs exit on the bid (price - half spread), shorts on the ask (price + half spread).
    The stop wins if stop and target are both touched in the same candle."""
    h = half_spread
    if position["direction"] == "buy":
        stopped = candle.low - h <= position["stop"]
        targeted = candle.high - h >= position["take_profit"]
        if stopped:
            exit_price = min(candle.open - h, position["stop"])
        elif targeted:
            exit_price = max(candle.open - h, position["take_profit"])
        else:
            return None
        realized_r = (exit_price - position["entry"]) / (position["entry"] - position["stop"])
    else:
        stopped = candle.high + h >= position["stop"]
        targeted = candle.low + h <= position["take_profit"]
        if stopped:
            exit_price = max(candle.open + h, position["stop"])
        elif targeted:
            exit_price = min(candle.open + h, position["take_profit"])
        else:
            return None
        realized_r = (position["entry"] - exit_price) / (position["stop"] - position["entry"])
    return {
        "result": "win" if realized_r > 0 else "loss",
        "exit_price": exit_price,
        "realized_r": realized_r,
    }


def fill_position(pending: dict, candle: Candle, execution: ExecutionModel) -> dict | None:
    """Fill at the open of the candle AFTER the signal candle (longs pay the ask, shorts hit the bid).
    Returns None when the stop or target is no longer on the correct side of the fill."""
    half = execution.half(candle.open)
    buy = pending["direction"] == "buy"
    entry = candle.open + half if buy else candle.open - half
    risk = entry - pending["stop"] if buy else pending["stop"] - entry
    reward = pending["take_profit"] - entry if buy else entry - pending["take_profit"]
    if not (risk > 0 and reward > 0):
        return None
    return {**pending, "entry": entry, "entry_epoch": candle.epoch, "planned_rr": reward / risk}


def run_starts(candles: list[Candle], step: int = 300) -> list[int]:
    """Index of the first candle of the gap-free run that contains each candle."""
    starts: list[int] = []
    for i, candle in enumerate(candles):
        if i and candle.epoch - candles[i - 1].epoch == step:
            starts.append(starts[-1])
        else:
            starts.append(i)
    return starts


def simulate(
    symbol: str,
    candles_5m: list[Candle],
    candles_15m: list[Candle],
    config: StrategyConfig,
    start: int = 0,
    end: int | None = None,
    execution: ExecutionModel = ExecutionModel(),
) -> dict:
    """Walk 5m candles chronologically over [start, end). A decision at candle i sees only
    candles closed by i's close; the resulting trade is filled at the open of candle i+1."""
    end = len(candles_5m) if end is None else end
    trades, taken, active, pending = [], set(), None, None
    skipped: Counter = Counter()
    run_start = run_starts(candles_5m)
    ready_15m = 0
    for index in range(max(start, config.min_candles_5m - 1), end):
        current = candles_5m[index]
        if pending is not None:
            if current.epoch - candles_5m[index - 1].epoch != 300:
                skipped["gap_before_fill"] += 1
            else:
                active = fill_position(pending, current, execution)
                if active is None:
                    skipped["invalid_stop_or_target_at_fill"] += 1
            pending = None
        if active is not None:
            result = exit_for_candle(active, current, execution.half(current.open))
            if result:
                trades.append({**active, **result, "exit_epoch": current.epoch})
                active = None
            continue
        if index - run_start[index] + 1 < config.window_5m:
            skipped["gap_in_recent_window"] += 1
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
        if signal is None:
            skipped[f"no_signal:{analysis.category}"] += 1
            continue
        if (signal.direction, signal.trigger_epoch) in taken:
            skipped["duplicate_signal"] += 1
            continue
        taken.add((signal.direction, signal.trigger_epoch))
        pending = {
            "symbol": symbol,
            "direction": signal.direction,
            "signal_epoch": current.epoch,
            "signal_entry_reference": signal.entry,
            "stop": signal.stop,
            "take_profit": signal.take_profit,
            "score": analysis.score,
            "regime": tag_regime(candles_5m, index),
        }
    return {
        "trades": trades,
        "open_at_end": active is not None or pending is not None,
        "skipped": dict(skipped),
    }


def engine_config(symbol: str, engine: str, min_score: float | None = None) -> StrategyConfig:
    config = replace(config_for(symbol), **ENGINE_FLAGS[engine])
    return config if min_score is None else replace(config, min_score=min_score)


def split_points(count: int) -> tuple[int, int]:
    return int(count * 0.6), int(count * 0.8)


def evaluate_engine(
    symbol: str,
    candles_5m: list[Candle],
    candles_15m: list[Candle],
    engine: str,
    execution: ExecutionModel,
    thresholds: tuple[float, ...] = DEFAULT_THRESHOLDS,
    fixed_min_score: float | None = None,
    min_train_trades: int = MIN_TRAIN_TRADES,
) -> dict:
    """The confluence threshold is chosen on train only (best expectancy with enough
    trades) unless fixed; validation and out-of-sample use it without further tuning."""
    n = len(candles_5m)
    train_end, validation_end = split_points(n)
    chosen, selected = fixed_min_score, False
    if fixed_min_score is None:
        best = None
        for threshold in thresholds:
            config = engine_config(symbol, engine, threshold)
            sim = simulate(symbol, candles_5m, candles_15m, config, 0, train_end, execution)
            stats = trade_stats(sim["trades"])
            if stats["trades"] >= min_train_trades and stats["expectancy_r"] is not None:
                if best is None or stats["expectancy_r"] > best:
                    best, chosen, selected = stats["expectancy_r"], threshold, True
        if chosen is None:
            chosen = engine_config(symbol, engine).min_score
    config = engine_config(symbol, engine, chosen)
    bounds = {
        "train": (0, train_end),
        "validation": (train_end, validation_end),
        "out_of_sample": (validation_end, n),
    }
    sims = {
        name: simulate(symbol, candles_5m, candles_15m, config, a, b, execution)
        for name, (a, b) in bounds.items()
    }
    skipped: Counter = Counter()
    for sim in sims.values():
        skipped.update(sim["skipped"])
    holdout = sims["validation"]["trades"] + sims["out_of_sample"]["trades"]
    for trade in holdout:
        trade["engine"] = engine
    segments = {
        name: {
            **trade_stats(sim["trades"]),
            "candles": bounds[name][1] - bounds[name][0],
            "unresolved_open": sim["open_at_end"],
        }
        for name, sim in sims.items()
    }
    return {
        "engine": engine,
        "chosen_min_score": chosen,
        "threshold_selected_on_train": selected,
        "segments": segments,
        "holdout": trade_stats(holdout),
        "holdout_trades": holdout,
        "regimes": regime_breakdown(holdout),
        "skipped": dict(skipped),
    }


def compare_symbol(
    symbol: str,
    candles_5m: list[Candle],
    candles_15m: list[Candle],
    engines: tuple[str, ...] = tuple(ENGINE_FLAGS),
    spread_bps: float = 0.0,
    fixed_min_score: float | None = None,
) -> dict:
    """Run every engine on the SAME cleaned candles, split points and execution model."""
    c5, report5 = clean_candles(candles_5m, 300)
    c15, report15 = clean_candles(candles_15m, 900)
    result = {
        "symbol": symbol,
        "result_type": "backtest",
        "disclaimer": BACKTEST_BANNER,
        "spread_bps": spread_bps,
        "dataset": {"5m": report5, "15m": report15},
    }
    minimum = engine_config(symbol, "ema_free").min_candles_5m + 100
    if len(c5) < minimum:
        result["error"] = f"insufficient history: {len(c5)} usable 5m candles; need at least {minimum}"
        return result
    train_end, validation_end = split_points(len(c5))
    result["split_epochs"] = {
        "train_start": c5[0].epoch,
        "validation_start": c5[train_end].epoch,
        "out_of_sample_start": c5[validation_end].epoch,
    }
    execution = ExecutionModel(spread_bps)
    result["engines"] = {
        name: evaluate_engine(symbol, c5, c15, name, execution, fixed_min_score=fixed_min_score)
        for name in engines
    }
    return result


async def load_symbol(app_id: str, symbol: str, count: int, store: CandleStore, refresh: bool):
    if refresh:
        client = DerivClient(app_id, lambda *args: None)
        for granularity in GRANULARITIES:
            outcome = await sync_symbol(client, store, symbol, granularity, max(count, TARGET_CANDLES))
            if not outcome["ok"]:
                print(f"warning: sync {symbol}/{granularity}s failed: {outcome['error']}")
    return store.load(symbol, 300, count), store.load(symbol, 900, count // 3 + 50)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Reproducible per-symbol engine comparison on stored Deriv history (BACKTEST only)"
    )
    parser.add_argument("--app-id", default="1089")
    parser.add_argument("--symbols", nargs="+", default=["R_50", "R_75", "1HZ50V", "1HZ75V", "JD50", "JD75"])
    parser.add_argument("--engines", nargs="+", choices=list(ENGINE_FLAGS), default=list(ENGINE_FLAGS))
    parser.add_argument("--count", type=int, default=TARGET_CANDLES)
    parser.add_argument("--spread-bps", type=float, nargs="+", default=[0.0, 2.0],
                        help="assumed full spread in basis points of price; one run per value")
    parser.add_argument("--min-score", type=float, default=None,
                        help="force the same confluence threshold for all engines instead of train selection")
    parser.add_argument("--database", default="candle-history.sqlite3")
    parser.add_argument("--offline", action="store_true", help="use stored candles only (no network)")
    parser.add_argument("--output", default="backtest-results.json")
    parser.add_argument("--report", default="comparison-report.md")
    args = parser.parse_args()
    store = CandleStore(args.database)
    results = []
    for symbol in args.symbols:
        c5, c15 = asyncio.run(load_symbol(args.app_id, symbol, args.count, store, not args.offline))
        for spread in args.spread_bps:
            results.append(compare_symbol(symbol, c5, c15, tuple(args.engines), spread, args.min_score))
    meta = {"engines": args.engines, "spread_bps": args.spread_bps, "fixed_min_score": args.min_score}
    with open(args.report, "w", encoding="utf-8") as output:
        output.write(render_report(results, meta))
    with open(args.output, "w", encoding="utf-8") as output:
        json.dump({"result_type": "backtest", "disclaimer": BACKTEST_BANNER, "meta": meta, "results": results},
                  output, indent=2)
    print(f"{BACKTEST_BANNER}\nWrote {args.report} and {args.output}")


if __name__ == "__main__":
    main()
