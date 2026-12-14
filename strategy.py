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


# ---------------------------------------------------------------------------
# Multi-timeframe engine: 15m bias/zones + 5m triggers, confluence scored.
# ---------------------------------------------------------------------------
import logging
from dataclasses import field, replace

log = logging.getLogger("strategy")

CATEGORY_SETUP = "setup"
CATEGORY_NO_SETUP = "no_valid_setup"
CATEGORY_INSUFFICIENT = "insufficient_data"
CATEGORY_DATA_ERROR = "data_error"
CATEGORY_INDICATOR = "indicator_error"
CATEGORY_CONFLICT = "conflicting_structure"
CATEGORY_RISK = "risk_rejected"


@dataclass(frozen=True)
class StrategyConfig:
    min_candles_5m: int = 300
    min_candles_15m: int = 200
    window_5m: int = 150
    window_15m: int = 300
    swing_k: int = 3
    sweep_lookback: int = 20
    sweep_max_age: int = 12
    break_max_age: int = 12
    zone_max_age: int = 30
    breakout_retest_window: int = 24
    min_score: float = 60.0
    min_rr: float = 3.0
    stop_atr_buffer: float = 0.2
    min_risk_atr: float = 0.5
    max_risk_atr: float = 6.0
    rsi_overbought: float = 75.0
    rsi_oversold: float = 25.0
    displacement_atr: float = 1.5


# Starting points only; they have not been tuned on live data.
SYMBOL_OVERRIDES: dict[str, dict] = {
    "JD50": {"stop_atr_buffer": 0.4, "max_risk_atr": 8.0},
    "JD75": {"stop_atr_buffer": 0.4, "max_risk_atr": 8.0},
}

SCORE_WEIGHTS = {
    "htf_bias": 25, "sweep": 15, "structure_break": 15, "fvg": 10, "order_block": 10,
    "zone_retest": 10, "htf_zone": 10, "candlestick": 5, "breakout_retest": 5,
    "ema": 5, "rsi": 5,
}


def config_for(symbol: str, base: StrategyConfig | None = None) -> StrategyConfig:
    return replace(base or StrategyConfig(), **SYMBOL_OVERRIDES.get(symbol, {}))


@dataclass
class Analysis:
    symbol: str
    state: str = "WAIT"
    category: str = CATEGORY_NO_SETUP
    reasons: list[str] = field(default_factory=list)
    score: Optional[float] = None
    bias: str = "unknown"
    structure: str = "unknown"
    setup: str = "none"
    components: dict[str, bool] = field(default_factory=dict)
    signal: Optional[Signal] = None

    def reason_text(self) -> str:
        return "; ".join(self.reasons)


def find_swings(candles: Sequence[Candle], k: int) -> tuple[list[tuple[int, float]], list[tuple[int, float]]]:
    highs, lows = [], []
    for i in range(k, len(candles) - k):
        # strict on the left, tolerant on the right: equal highs/lows yield one swing
        left, right = candles[i - k:i], candles[i + 1:i + k + 1]
        if candles[i].high > max(c.high for c in left) and candles[i].high >= max(c.high for c in right):
            highs.append((i, candles[i].high))
        if candles[i].low < min(c.low for c in left) and candles[i].low <= min(c.low for c in right):
            lows.append((i, candles[i].low))
    return highs, lows


def structure_trend(highs: list, lows: list) -> str:
    if len(highs) < 2 or len(lows) < 2:
        return "unknown"
    higher_high = highs[-1][1] > highs[-2][1]
    higher_low = lows[-1][1] > lows[-2][1]
    if higher_high and higher_low:
        return "bullish"
    if not higher_high and not higher_low:
        return "bearish"
    return "range"


def htf_bias(candles_15m: Sequence[Candle], cfg: StrategyConfig):
    closes = [c.close for c in candles_15m]
    e20, e50, e200 = ema(closes, 20), ema(closes, 50), ema(closes, 200)
    highs, lows = find_swings(candles_15m, cfg.swing_k)
    structure = structure_trend(highs, lows)
    if None in (e20, e50, e200):
        return "unknown", structure, "indicator"
    price = closes[-1]
    if e20 > e50 > e200 and price > e50:
        ema_dir = "bullish"
    elif e20 < e50 < e200 and price < e50:
        ema_dir = "bearish"
    else:
        ema_dir = "neutral"
    opposite = {"bullish": "bearish", "bearish": "bullish"}
    if structure in opposite and ema_dir == opposite[structure]:
        return "conflict", structure, ema_dir
    if structure in opposite and ema_dir in (structure, "neutral"):
        return structure, structure, ema_dir
    return "neutral", structure, ema_dir


def htf_zones(candles: Sequence[Candle], atr_value: float, cfg: StrategyConfig) -> list[dict]:
    """Unmitigated supply/demand zones: last opposite candle before a displacement candle."""
    zones = []
    for i in range(1, len(candles)):
        move = candles[i].close - candles[i].open
        if abs(move) < cfg.displacement_atr * atr_value:
            continue
        base = candles[i - 1]
        if move > 0 and base.close < base.open:
            kind, low, high = "demand", base.low, base.high
        elif move < 0 and base.close > base.open:
            kind, low, high = "supply", base.low, base.high
        else:
            continue
        later = candles[i + 1:]
        mitigated = any(
            (c.close < low) if kind == "demand" else (c.close > high) for c in later
        )
        if not mitigated:
            zones.append({"kind": kind, "low": low, "high": high, "index": i})
    return zones


def _unmitigated(candles, after: int, direction: str, low: float, high: float) -> bool:
    for c in candles[after + 1:]:
        if direction == "buy" and c.close < low:
            return False
        if direction == "sell" and c.close > high:
            return False
    return True


def find_break(candles: Sequence[Candle], direction: str, cfg: StrategyConfig):
    """Most recent fresh close beyond the latest confirmed swing. Returns (index, label)."""
    last = len(candles) - 1
    for b in range(last - 1, max(last - cfg.break_max_age, cfg.swing_k * 2 + 2) - 1, -1):
        highs, lows = find_swings(candles[:b], cfg.swing_k)
        prior = structure_trend(highs, lows)
        if direction == "buy" and highs:
            level = highs[-1][1]
            if candles[b].close > level >= candles[b - 1].close:
                return b, "BOS" if prior == "bullish" else "CHoCH"
        if direction == "sell" and lows:
            level = lows[-1][1]
            if candles[b].close < level <= candles[b - 1].close:
                return b, "BOS" if prior == "bearish" else "CHoCH"
    return None


def find_order_block(candles: Sequence[Candle], break_index: int, direction: str):
    for j in range(break_index - 1, max(break_index - 10, 0) - 1, -1):
        c = candles[j]
        if direction == "buy" and c.close < c.open:
            return j, c.low, c.high
        if direction == "sell" and c.close > c.open:
            return j, c.low, c.high
    return None


def find_fvg(candles: Sequence[Candle], break_index: int, direction: str):
    for i in range(len(candles) - 2, max(break_index, 2) - 1, -1):
        if direction == "buy" and candles[i].low > candles[i - 2].high:
            return i, candles[i - 2].high, candles[i].low
        if direction == "sell" and candles[i].high < candles[i - 2].low:
            return i, candles[i].high, candles[i - 2].low
    return None


def candlestick_pattern(candles: Sequence[Candle], direction: str) -> Optional[str]:
    prev, cur = candles[-2], candles[-1]
    body = abs(cur.close - cur.open)
    upper = cur.high - max(cur.open, cur.close)
    lower = min(cur.open, cur.close) - cur.low
    if direction == "buy":
        if prev.close < prev.open and cur.close > cur.open and cur.close > prev.open and cur.open <= prev.close:
            return "bullish engulfing"
        if body > 0 and lower >= 2 * body and upper <= body:
            return "hammer"
    else:
        if prev.close > prev.open and cur.close < cur.open and cur.close < prev.open and cur.open >= prev.close:
            return "bearish engulfing"
        if body > 0 and upper >= 2 * body and lower <= body:
            return "shooting star"
    return None


def breakout_retest(candles, levels: list[float], direction: str, atr_value: float, window: int) -> Optional[float]:
    last = candles[-1]
    recent = candles[-window:]
    for level in levels:
        broke = any(
            (right.close > level >= left.close) if direction == "buy"
            else (right.close < level <= left.close)
            for left, right in zip(recent, recent[1:-1])
        )
        if not broke:
            continue
        near = abs((last.low if direction == "buy" else last.high) - level) <= 0.25 * atr_value
        held = last.close > level if direction == "buy" else last.close < level
        if near and held:
            return level
    return None


def analyze_mtf(
    symbol: str,
    candles_5m: Sequence[Candle],
    candles_15m: Sequence[Candle],
    config: StrategyConfig | None = None,
) -> Analysis:
    """Completed candles only. 15m candles must already be filtered to those closed
    at or before the close of the last 5m candle."""
    cfg = config_for(symbol, config)
    result = Analysis(symbol)
    if len(candles_5m) < cfg.min_candles_5m or len(candles_15m) < cfg.min_candles_15m:
        result.category = CATEGORY_INSUFFICIENT
        result.reasons.append(
            f"insufficient history: {len(candles_5m)}/{cfg.min_candles_5m} 5m, "
            f"{len(candles_15m)}/{cfg.min_candles_15m} 15m candles"
        )
        return result
    c5 = list(candles_5m[-cfg.window_5m:])
    c15 = list(candles_15m[-cfg.window_15m:])
    atr5, atr15 = atr(c5), atr(c15)
    rsi5 = rsi([c.close for c in c5])
    ema20_5 = ema([c.close for c in c5], 20)
    ema50_5 = ema([c.close for c in c5], 50)
    if None in (atr5, atr15, rsi5, ema20_5, ema50_5) or atr5 <= 0 or atr15 <= 0:
        result.category = CATEGORY_INDICATOR
        result.reasons.append("indicator calculation failed (ATR/RSI/EMA unavailable or zero)")
        return result

    bias, structure, ema_dir = htf_bias(c15, cfg)
    result.bias, result.structure = bias, structure
    if bias == "conflict":
        result.category = CATEGORY_CONFLICT
        result.reasons.append(f"15m structure is {structure} but EMA20/50/200 is {ema_dir}")
        return result
    if bias == "neutral":
        result.reasons.append(
            f"no 15m bias: structure {structure}, EMA alignment {ema_dir}"
        )
        return result
    direction = "buy" if bias == "bullish" else "sell"
    components = {name: False for name in SCORE_WEIGHTS}
    components["htf_bias"] = True
    result.components = components
    notes = result.reasons

    sweep = recent_sweep(c5, direction, cfg.sweep_lookback, cfg.sweep_max_age)
    components["sweep"] = sweep is not None
    brk = find_break(c5, direction, cfg)
    if brk is None:
        notes.append(f"{direction}: no BOS/CHoCH in the last {cfg.break_max_age} 5m candles")
        result.setup = "waiting for structure break"
        return _finish(result, cfg, components, None)
    components["structure_break"] = True
    break_index, label = brk
    last = len(c5) - 1

    zones = []
    fvg = find_fvg(c5, break_index, direction)
    if fvg and _unmitigated(c5, fvg[0], direction, fvg[1], fvg[2]):
        components["fvg"] = True
        zones.append(("FVG", fvg[0], fvg[1], fvg[2]))
    ob = find_order_block(c5, break_index, direction)
    if ob and _unmitigated(c5, break_index, direction, ob[1], ob[2]):
        components["order_block"] = True
        zones.append(("OB", ob[0], ob[1], ob[2]))
    zones = [z for z in zones if last - z[1] <= cfg.zone_max_age]
    if not zones:
        notes.append(f"{direction}: {label} found but no unmitigated FVG/order block")
        result.setup = f"{label} without entry zone"
        return _finish(result, cfg, components, None)

    zone = None
    for candidate in zones:
        _, idx, low, high = candidate
        candle = c5[-1]
        touched = candle.low <= high and candle.high >= low
        held = candle.close >= low if direction == "buy" else candle.close <= high
        if idx < last and last > break_index and touched and held:
            zone = candidate
            break
    if zone is None:
        notes.append(f"{direction}: {label} and zone found; waiting for retest of {'/'.join(z[0] for z in zones)}")
        result.setup = f"{label} + {'/'.join(z[0] for z in zones)}, awaiting retest"
        return _finish(result, cfg, components, None)
    components["zone_retest"] = True
    zone_name, _, zone_low, zone_high = zone
    result.setup = f"{direction} {label} + {zone_name} retest"

    demand_supply = htf_zones(c15, atr15, cfg)
    wanted = "demand" if direction == "buy" else "supply"
    swing_h, swing_l = find_swings(c15, cfg.swing_k)
    levels = [p for _, p in (swing_l if direction == "buy" else swing_h)]
    tolerance = 0.5 * atr5
    in_zone = any(
        z["kind"] == wanted and z["low"] - tolerance <= zone_high and z["high"] + tolerance >= zone_low
        for z in demand_supply
    )
    near_level = any(zone_low - tolerance <= p <= zone_high + tolerance for p in levels)
    components["htf_zone"] = in_zone or near_level
    break_levels = [p for _, p in (swing_h if direction == "buy" else swing_l)]
    components["breakout_retest"] = breakout_retest(
        c5, break_levels, direction, atr5, cfg.breakout_retest_window
    ) is not None
    pattern = candlestick_pattern(c5, direction)
    components["candlestick"] = pattern is not None
    ema_ok = ema20_5 > ema50_5 if direction == "buy" else ema20_5 < ema50_5
    components["ema"] = ema_ok
    rsi_ok = (
        (40 <= rsi5 <= cfg.rsi_overbought) if direction == "buy"
        else (100 - cfg.rsi_overbought <= rsi5 <= 60)
    )
    components["rsi"] = rsi_ok

    entry = min(max(c5[-1].close, zone_low), zone_high)
    if direction == "buy":
        anchor = min(zone_low, sweep[1]) if sweep else zone_low
        stop = anchor - cfg.stop_atr_buffer * atr5
        risk = entry - stop
    else:
        anchor = max(zone_high, sweep[1]) if sweep else zone_high
        stop = anchor + cfg.stop_atr_buffer * atr5
        risk = stop - entry
    score = _score(components)
    result.score = score
    if score < cfg.min_score:
        missing = [n for n, ok in components.items() if not ok]
        notes.append(f"confluence {score:.0f} < required {cfg.min_score:.0f}; missing: {', '.join(missing)}")
        return result
    if risk <= 0 or risk < cfg.min_risk_atr * atr5:
        result.category = CATEGORY_RISK
        notes.append(f"stop distance {max(risk, 0):.5g} below minimum {cfg.min_risk_atr} x ATR")
        return result
    if risk > cfg.max_risk_atr * atr5:
        result.category = CATEGORY_RISK
        notes.append(f"stop distance {risk:.5g} above maximum {cfg.max_risk_atr} x ATR")
        return result

    take_profit = entry + cfg.min_rr * risk if direction == "buy" else entry - cfg.min_rr * risk
    detail = [n for n, ok in components.items() if ok]
    result.signal = Signal(
        direction, symbol, entry, stop, take_profit,
        "5m " + result.setup + f" | 15m {bias} | confluence {score:.0f}: " + ", ".join(detail),
        timeframe="5m", trigger_epoch=c5[break_index].epoch,
    )
    result.state = direction.upper()
    result.category = CATEGORY_SETUP
    notes.append("all mandatory conditions met and confluence threshold passed")
    log.info("%s %s score=%.0f %s", symbol, result.state, score, result.setup)
    return result


def _score(components: dict[str, bool]) -> float:
    earned = sum(w for name, w in SCORE_WEIGHTS.items() if components.get(name))
    return 100.0 * earned / sum(SCORE_WEIGHTS.values())


def _finish(result: Analysis, cfg: StrategyConfig, components: dict, _unused) -> Analysis:
    result.score = _score(components)
    return result
