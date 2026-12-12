import argparse
import asyncio
import json

from deriv_client import DerivClient
from strategy import Candle, analyze


def resample(candles: list[Candle], seconds: int) -> list[Candle]:
    grouped = {}
    for candle in candles:
        bucket = candle.epoch - candle.epoch % seconds
        if bucket not in grouped:
            grouped[bucket] = [candle.open, candle.high, candle.low, candle.close, bucket]
        else:
            item = grouped[bucket]
            item[1] = max(item[1], candle.high)
            item[2] = min(item[2], candle.low)
            item[3] = candle.close
    return [Candle(epoch=item[4], open=item[0], high=item[1], low=item[2], close=item[3])
            for _, item in sorted(grouped.items())]


async def run_backtest(app_id: str, symbol: str, count: int) -> dict:
    client = DerivClient(app_id, lambda *args: None)
    candles_5m = await client.get_candles(symbol, 300, count)
    candles_15m = resample(candles_5m, 900)
    candles_1h = resample(candles_5m, 3600)
    candles_4h = resample(candles_5m, 14400)
    trades = []
    active = None

    for index, current in enumerate(candles_5m):
        if active is not None:
            if active["direction"] == "buy":
                if current.low <= active["stop"]:
                    active["result"] = "loss"
                    trades.append(active)
                    active = None
                elif current.high >= active["take_profit"]:
                    active["result"] = "win"
                    trades.append(active)
                    active = None
            else:
                if current.high >= active["stop"]:
                    active["result"] = "loss"
                    trades.append(active)
                    active = None
                elif current.low <= active["take_profit"]:
                    active["result"] = "win"
                    trades.append(active)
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

    wins = sum(1 for trade in trades if trade["result"] == "win")
    losses = sum(1 for trade in trades if trade["result"] == "loss")
    return {
        "symbol": symbol,
        "closed_trades": len(trades),
        "wins": wins,
        "losses": losses,
        "win_rate": round(wins / len(trades) * 100, 2) if trades else 0,
        "net_r": round(wins * 3 - losses, 2),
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
