from dataclasses import dataclass
from statistics import fmean
from typing import Optional, Sequence


@dataclass(frozen=True)
class Candle:
    epoch: int
    open: float
    high: float
    low: float
    close: float


@dataclass(frozen=True)
class Signal:
    direction: str
    symbol: str
    entry: float
    stop: float
    take_profit: float
    reason: str
    timeframe: str = "1m"


def ema(values: Sequence[float], period: int) -> Optional[float]:
    if len(values) < period:
        return None
    k = 2 / (period + 1)
    result = fmean(values[:period])
    for value in values[period:]:
        result = value * k + result * (1 - k)
    return result


def rsi(values: Sequence[float], period: int = 14) -> Optional[float]:
    if len(values) <= period:
        return None
    gains = []
    losses = []
    for previous, current in zip(values[-period - 1:-1], values[-period:]):
        change = current - previous
        gains.append(max(change, 0))
        losses.append(max(-change, 0))
    average_gain = fmean(gains)
    average_loss = fmean(losses)
    if average_loss == 0:
        return 100.0
    rs = average_gain / average_loss
    return 100 - (100 / (1 + rs))


def atr(candles: Sequence[Candle], period: int = 14) -> Optional[float]:
    if len(candles) <= period:
        return None
    ranges = []
    for previous, current in zip(candles[-period - 1:-1], candles[-period:]):
        ranges.append(max(
            current.high - current.low,
            abs(current.high - previous.close),
            abs(current.low - previous.close),
        ))
    return fmean(ranges)


def recent_sweep(
    candles: Sequence[Candle],
    direction: str,
    lookback: int = 20,
    max_age: int = 8,
) -> Optional[tuple[int, float]]:
    first = max(lookback, len(candles) - max_age - 1)
    for index in range(len(candles) - 2, first - 1, -1):
        prior = candles[index - lookback:index]
        current = candles[index]
        if direction == "buy":
            level = min(c.low for c in prior)
            if current.low < level and current.close > level:
                return index, current.low
        else:
            level = max(c.high for c in prior)
            if current.high > level and current.close < level:
                return index, current.high
    return None


def has_mss(candles: Sequence[Candle], direction: str, lookback: int = 5) -> bool:
    if len(candles) < lookback + 1:
        return False
    prior = candles[-lookback - 1:-1]
    if direction == "buy":
        return candles[-1].close > max(c.high for c in prior)
    return candles[-1].close < min(c.low for c in prior)


def has_fvg_after(candles: Sequence[Candle], sweep_index: int, direction: str) -> bool:
    for index in range(max(sweep_index + 2, 2), len(candles)):
        if direction == "buy" and candles[index].low > candles[index - 2].high:
            return True
        if direction == "sell" and candles[index].high < candles[index - 2].low:
            return True
    return False


def analyze(
    symbol: str,
    candles_15m: Sequence[Candle],
    candles_5m: Sequence[Candle],
    candles_1m: Sequence[Candle],
) -> Optional[Signal]:
    if len(candles_1m) < 30:
        return None

    close_15m = [c.close for c in candles_15m]
    close_5m = [c.close for c in candles_5m]
    close_1m = [c.close for c in candles_1m]
    ema50_15 = ema(close_15m, 50)
    ema200_15 = ema(close_15m, 200)
    ema50_5 = ema(close_5m, 50)
    current_5m = candles_5m[-1].close if candles_5m else None
    momentum = rsi(close_1m, 14)
    volatility = atr(candles_1m, 14)
    if None in (ema50_15, ema200_15, ema50_5, current_5m, momentum, volatility):
        return None

    entry = candles_1m[-1].close

    bullish_trend = ema50_15 > ema200_15 and close_15m[-1] > ema50_15 and current_5m > ema50_5
    bullish_sweep = recent_sweep(candles_1m, "buy")
    if (
        bullish_trend
        and bullish_sweep is not None
        and has_mss(candles_1m, "buy")
        and has_fvg_after(candles_1m, bullish_sweep[0], "buy")
        and momentum > 50
    ):
        stop = bullish_sweep[1] - 0.2 * volatility
        risk = entry - stop
        if risk <= 0:
            return None
        return Signal("buy", symbol, entry, stop, entry + 3 * risk,
                      "Bullish trend + recent sell-side sweep + later MSS + FVG")

    bearish_trend = ema50_15 < ema200_15 and close_15m[-1] < ema50_15 and current_5m < ema50_5
    bearish_sweep = recent_sweep(candles_1m, "sell")
    if (
        bearish_trend
        and bearish_sweep is not None
        and has_mss(candles_1m, "sell")
        and has_fvg_after(candles_1m, bearish_sweep[0], "sell")
        and momentum < 50
    ):
        stop = bearish_sweep[1] + 0.2 * volatility
        risk = stop - entry
        if risk <= 0:
            return None
        return Signal("sell", symbol, entry, stop, entry - 3 * risk,
                      "Bearish trend + recent buy-side sweep + later MSS + FVG")
    return None
