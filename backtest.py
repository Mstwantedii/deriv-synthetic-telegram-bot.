import argparse
import asyncio
import json
import time

from deriv_client import DerivClient
from performance import summarize_r
from strategy import Candle, analyze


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


async def run_backtest(app_id: str, symbol: str, count: int) -> dict:
    client = DerivClient(app_id, lambda *args: None)
    candles_5m = await client.get_candles(symbol, 300, count)
    now = time.time()
    candles_5m = [candle for candle in candles_5m if candle.epoch + 300 <= now]
    candles_15m = resample(candles_5m, 900)
    candles_1h = resample(candles_5m, 3600)
    candles_4h = resample(candles_5m, 14400)
    trades = []
    active = None

    for index, current in enumerate(candles_5m):
        if active is not None:
            result = exit_for_candle(active, current)
            if result:
                trades.append({**active, **result})
                active = None
            continue

        epoch = current.epoch
        history_15m = [c for c in candles_15m if c.epoch + 900 <= epoch + 300]
        history_1h = [c for c in candles_1h if c.epoch + 3600 <= epoch + 300]
        history_4h = [c for c in candles_4h if c.epoch + 14400 <= epoch + 300]
        history_5m = candles_5m[max(0, index - 499):index + 1]
        if len(history_4h) >= 200:
            trend, trend_label = history_4h[-240:], "4h"
        elif len(history_1h) >= 200:
            trend, trend_label = history_1h[-240:], "1h"
        else:
            continue
        secondary_trend = history_1h[-240:] if trend_label == "4h" and len(history_1h) >= 200 else None
        signal = analyze(
            symbol,
            trend,
            history_15m[-240:],
            history_5m,
            trend_label,
            secondary_trend,
        )
        if signal:
            active = {
                "direction": signal.direction,
                "entry_epoch": current.epoch,
                "entry": signal.entry,
                "stop": signal.stop,
                "take_profit": signal.take_profit,
            }
            result = exit_for_candle(active, current)
            if result:
                trades.append({**active, **result})
                active = None

    stats = summarize_r(trade["realized_r"] for trade in trades)
    return {
        "symbol": symbol,
        "closed_trades": len(trades),
        "wins": stats["wins"],
        "losses": stats["losses"],
        "breakeven": stats["breakeven"],
        "win_rate": round(stats["win_rate"], 2) if stats["win_rate"] is not None else None,
        "expectancy_r": round(stats["expectancy_r"], 4) if stats["expectancy_r"] is not None else None,
        "profit_factor": round(stats["profit_factor"], 4) if stats["profit_factor"] is not None else None,
        "max_drawdown_r": round(stats["max_drawdown_r"], 4),
        "net_r": round(stats["net_r"], 4),
        "trades": trades,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Backtest the Deriv synthetic SMC strategy")
    parser.add_argument("--app-id", default="1089")
    parser.add_argument("--symbol", default="R_100")
    parser.add_argument("--count", type=int, default=15000)
    parser.add_argument("--output", default="backtest-results.json")
    args = parser.parse_args()
    result = asyncio.run(run_backtest(args.app_id, args.symbol, args.count))
    with open(args.output, "w", encoding="utf-8") as output:
        json.dump(result, output, indent=2)
    print(json.dumps({key: value for key, value in result.items() if key != "trades"}, indent=2))


if __name__ == "__main__":
    main()
