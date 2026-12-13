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
    timeframe: str = "15m"
    trigger_epoch: int = 0


def ema(values: Sequence[float], period: int) -> Optional[float]:
    if len(values) < period:
        return None
    multiplier = 2 / (period + 1)
    result = fmean(values[:period])
    for value in values[period:]:
        result = value * multiplier + result * (1 - multiplier)
    return result


def rsi(values: Sequence[float], period: int = 14) -> Optional[float]:
    if len(values) <= period:
        return None
    changes = [right - left for left, right in zip(values[-period - 1:-1], values[-period:])]
    average_gain = fmean(max(change, 0) for change in changes)
    average_loss = fmean(max(-change, 0) for change in changes)
    if average_loss == 0:
        return 100.0
    return 100 - 100 / (1 + average_gain / average_loss)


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
            level = min(candle.low for candle in prior)
            if current.low < level and current.close > level:
                return index, current.low
        else:
            level = max(candle.high for candle in prior)
            if current.high > level and current.close < level:
                return index, current.high
    return None


def has_structure_shift(
    candles: Sequence[Candle],
    direction: str,
    lookback: int = 5,
) -> bool:
    if len(candles) < lookback + 1:
        return False
    prior = candles[-lookback - 1:-1]
    if direction == "buy":
        return candles[-1].close > max(candle.high for candle in prior)
    return candles[-1].close < min(candle.low for candle in prior)


def recent_structure_shift(
    candles: Sequence[Candle],
    direction: str,
    after_index: int,
    lookback: int = 5,
    max_age: int = 8,
) -> Optional[int]:
    first = max(after_index + 1, len(candles) - max_age, lookback)
    for index in range(len(candles) - 2, first - 1, -1):
        prior = candles[index - lookback:index]
        if direction == "buy" and candles[index].close > max(c.high for c in prior):
            return index
        if direction == "sell" and candles[index].close < min(c.low for c in prior):
            return index
    return None


def recent_fvg_after(
    candles: Sequence[Candle],
    start_index: int,
    direction: str,
    max_age: int = 8,
) -> Optional[tuple[int, float, float]]:
    first = max(start_index + 1, len(candles) - max_age - 1, 2)
    for index in range(len(candles) - 2, first - 1, -1):
        if direction == "buy" and candles[index].low > candles[index - 2].high:
            return index, candles[index - 2].high, candles[index].low
        if direction == "sell" and candles[index].high < candles[index - 2].low:
            return index, candles[index].high, candles[index - 2].low
    return None


def analyze(
    symbol: str,
    candles_15m: Sequence[Candle],
) -> Optional[Signal]:
    signal, _ = analyze_with_reason(symbol, candles_15m)
    return signal


def analyze_with_reason(
    symbol: str,
    candles_15m: Sequence[Candle],
) -> tuple[Optional[Signal], str]:
    if len(candles_15m) < 200:
        return None, "insufficient 15m candles"

    closes = [candle.close for candle in candles_15m]
    ema50 = ema(closes, 50)
    ema200 = ema(closes, 200)
    momentum = rsi(closes)
    volatility = atr(candles_15m)
    if None in (ema50, ema200, momentum, volatility):
        return None, "indicators unavailable"

    trend_up = ema50 > ema200 and closes[-1] > ema50
    trend_down = ema50 < ema200 and closes[-1] < ema50

    rejected = []
    for direction, trend_ok, momentum_ok in (
        ("buy", trend_up, momentum > 50),
        ("sell", trend_down, momentum < 50),
    ):
        if not trend_ok:
            rejected.append(f"{direction}: EMA trend not aligned")
            continue
        if not momentum_ok:
            rejected.append(f"{direction}: RSI momentum not aligned")
            continue
        sweep = recent_sweep(candles_15m, direction)
        if sweep is None:
            rejected.append(f"{direction}: no recent liquidity sweep")
            continue
        shift_index = recent_structure_shift(candles_15m, direction, sweep[0])
        if shift_index is None:
            rejected.append(f"{direction}: no structure shift after sweep")
            continue
        fvg = recent_fvg_after(candles_15m, shift_index, direction)
        if fvg is None:
            rejected.append(f"{direction}: no fair-value gap after shift")
            continue

        _, zone_low, zone_high = fvg
        zone_midpoint = (zone_low + zone_high) / 2
        retest = candles_15m[-1]
        if direction == "buy":
            if not (retest.low <= zone_midpoint <= retest.close and retest.close > zone_low):
                rejected.append(f"{direction}: latest candle did not confirm midpoint retest")
                continue
            entry = zone_midpoint
            stop = sweep[1] - 0.2 * volatility
            risk = entry - stop
            if risk <= 0:
                rejected.append(f"{direction}: invalid stop distance")
                continue
            return Signal(
                "buy",
                symbol,
                entry,
                stop,
                entry + 3 * risk,
                "15m EMA trend + RSI momentum + liquidity sweep + structure shift + FVG midpoint retest",
                timeframe="15m",
                trigger_epoch=candles_15m[-1].epoch,
            ), ""

        if not (retest.high >= zone_midpoint >= retest.close and retest.close < zone_high):
            rejected.append(f"{direction}: latest candle did not confirm midpoint retest")
            continue
        entry = zone_midpoint
        stop = sweep[1] + 0.2 * volatility
        risk = stop - entry
        if risk <= 0:
            rejected.append(f"{direction}: invalid stop distance")
            continue
        return Signal(
            "sell",
            symbol,
            entry,
            stop,
            entry - 3 * risk,
            "15m EMA trend + RSI momentum + liquidity sweep + structure shift + FVG midpoint retest",
            timeframe="15m",
            trigger_epoch=candles_15m[-1].epoch,
        ), ""
    return None, "; ".join(rejected)
