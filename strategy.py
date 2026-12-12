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
    timeframe: str = "5m"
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
    trend_candles: Sequence[Candle],
    confirmation_15m: Sequence[Candle],
    entry_5m: Sequence[Candle],
    trend_label: str = "4h",
    secondary_trend_candles: Optional[Sequence[Candle]] = None,
) -> Optional[Signal]:
    if len(trend_candles) < 200 or len(confirmation_15m) < 50 or len(entry_5m) < 30:
        return None

    trend_closes = [candle.close for candle in trend_candles]
    confirmation_closes = [candle.close for candle in confirmation_15m]
    entry_closes = [candle.close for candle in entry_5m]
    trend_ema50 = ema(trend_closes, 50)
    trend_ema200 = ema(trend_closes, 200)
    confirm_ema50 = ema(confirmation_closes, 50)
    momentum = rsi(entry_closes)
    volatility = atr(entry_5m)
    if None in (trend_ema50, trend_ema200, confirm_ema50, momentum, volatility):
        return None

    trend_up = trend_ema50 > trend_ema200 and trend_closes[-1] > trend_ema50
    trend_down = trend_ema50 < trend_ema200 and trend_closes[-1] < trend_ema50
    if secondary_trend_candles is not None:
        secondary_closes = [candle.close for candle in secondary_trend_candles]
        secondary_ema50 = ema(secondary_closes, 50)
        secondary_ema200 = ema(secondary_closes, 200)
        if secondary_ema50 is None or secondary_ema200 is None:
            return None
        trend_up = (
            trend_up
            and secondary_ema50 > secondary_ema200
            and secondary_closes[-1] > secondary_ema50
        )
        trend_down = (
            trend_down
            and secondary_ema50 < secondary_ema200
            and secondary_closes[-1] < secondary_ema50
        )
    confirmed_up = confirmation_closes[-1] > confirm_ema50 and has_structure_shift(
        confirmation_15m, "buy", lookback=5
    )
    confirmed_down = confirmation_closes[-1] < confirm_ema50 and has_structure_shift(
        confirmation_15m, "sell", lookback=5
    )

    for direction, trend_ok, confirmation_ok, momentum_ok in (
        ("buy", trend_up, confirmed_up, momentum > 50),
        ("sell", trend_down, confirmed_down, momentum < 50),
    ):
        sweep = recent_sweep(entry_5m, direction)
        if not (trend_ok and confirmation_ok and momentum_ok and sweep):
            continue
        shift_index = recent_structure_shift(entry_5m, direction, sweep[0])
        if shift_index is None:
            continue
        fvg = recent_fvg_after(entry_5m, shift_index, direction)
        if fvg is None:
            continue

        _, zone_low, zone_high = fvg
        zone_midpoint = (zone_low + zone_high) / 2
        retest = entry_5m[-1]
        if direction == "buy":
            if not (retest.low <= zone_midpoint <= retest.close and retest.close > zone_low):
                continue
            entry = zone_midpoint
            stop = sweep[1] - 0.2 * volatility
            risk = entry - stop
            if risk <= 0:
                continue
            return Signal(
                "buy",
                symbol,
                entry,
                stop,
                entry + 3 * risk,
                f"{trend_label} trend + 15m confirmation + 5m sweep/MSS + FVG midpoint retest",
                trigger_epoch=entry_5m[-1].epoch,
            )

        if not (retest.high >= zone_midpoint >= retest.close and retest.close < zone_high):
            continue
        entry = zone_midpoint
        stop = sweep[1] + 0.2 * volatility
        risk = stop - entry
        if risk <= 0:
            continue
        return Signal(
            "sell",
            symbol,
            entry,
            stop,
            entry - 3 * risk,
            f"{trend_label} trend + 15m confirmation + 5m sweep/MSS + FVG midpoint retest",
            trigger_epoch=entry_5m[-1].epoch,
        )
    return None
