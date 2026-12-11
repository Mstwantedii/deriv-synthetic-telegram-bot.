from dataclasses import dataclass
from statistics import fmean
from typing import Iterable, Optional, Sequence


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


def recent_swing(candles: Sequence[Candle], lookback: int = 20) -> tuple[Optional[float], Optional[float]]:
    if len(candles) < lookback:
        return None, None
    window = candles[-lookback:-1]
    return max(c.high for c in window), min(c.low for c in window)


def has_bullish_mss(candles: Sequence[Candle]) -> bool:
    if len(candles) < 7:
        return False
    prior = candles[-6:-1]
    prior_high = max(c.high for c in prior)
    return candles[-1].close > prior_high


def has_bearish_mss(candles: Sequence[Candle]) -> bool:
    if len(candles) < 7:
        return False
    prior = candles[-6:-1]
    prior_low = min(c.low for c in prior)
    return candles[-1].close < prior_low


def has_bullish_fvg(candles: Sequence[Candle]) -> bool:
    if len(candles) < 3:
        return False
    return candles[-1].low > candles[-3].high


def has_bearish_fvg(candles: Sequence[Candle]) -> bool:
    if len(candles) < 3:
        return False
    return candles[-1].high < candles[-3].low


def detect_liquidity_sweep(candles: Sequence[Candle], lookback: int = 20) -> Optional[str]:
    if len(candles) < lookback + 1:
        return None
    window = candles[-lookback - 1:-1]
    current = candles[-1]
    prior_high = max(c.high for c in window)
    prior_low = min(c.low for c in window)
    if current.high > prior_high and current.close < prior_high:
        return "sell"
    if current.low < prior_low and current.close > prior_low:
        return "buy"
    return None


def analyze(
    symbol: str,
    candles_15m: Sequence[Candle],
    candles_5m: Sequence[Candle],
    candles_1m: Sequence[Candle],
) -> Optional[Signal]:
    if len(candles_1m) < 21:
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

    sweep = detect_liquidity_sweep(candles_1m)
    entry = candles_1m[-1].close

    bullish_trend = ema50_15 > ema200_15 and current_5m > ema50_5
    if (
        bullish_trend
        and sweep == "buy"
        and has_bullish_mss(candles_1m)
        and has_bullish_fvg(candles_1m)
        and momentum > 50
    ):
        _, prior_low = recent_swing(candles_1m)
        if prior_low is None:
            return None
        stop = min(prior_low, entry - 1.2 * volatility)
        risk = entry - stop
        if risk <= 0:
            return None
        return Signal("buy", symbol, entry, stop, entry + 3 * risk,
                      "15m/5m bullish trend + liquidity sweep + MSS + FVG")

    bearish_trend = ema50_15 < ema200_15 and current_5m < ema50_5
    if (
        bearish_trend
        and sweep == "sell"
        and has_bearish_mss(candles_1m)
        and has_bearish_fvg(candles_1m)
        and momentum < 50
    ):
        prior_high, _ = recent_swing(candles_1m)
        if prior_high is None:
            return None
        stop = max(prior_high, entry + 1.2 * volatility)
        risk = stop - entry
        if risk <= 0:
            return None
        return Signal("sell", symbol, entry, stop, entry - 3 * risk,
                      "15m/5m bearish trend + liquidity sweep + MSS + FVG")
    return None
