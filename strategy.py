from dataclasses import dataclass, field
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
    components: dict = field(default_factory=dict, compare=False)
    grade: str = ""
    score: Optional[float] = None
    setup: str = ""
    pattern: str = ""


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
    min_score: float = 0.0  # grading floor only; the structural core qualifies a setup
    min_confirmations: int = 1  # extra confirmations (sweep, displacement, ...) needed on top of the core
    require_rejection: bool = True  # retest candle must close in the trade direction
    min_rr: float = 3.0
    stop_atr_buffer: float = 0.2
    min_risk_atr: float = 0.5
    max_risk_atr: float = 6.0
    rsi_overbought: float = 75.0
    rsi_oversold: float = 25.0
    displacement_atr: float = 1.5
    break_displacement_atr: float = 1.0
    inverse_levels: bool = True  # role-reversal key levels (broken resistance -> support and vice versa)
    legacy_ema: bool = False  # previous EMA-based engine, kept only for comparison backtests


# Starting points only; they have not been tuned on live data.
SYMBOL_OVERRIDES: dict[str, dict] = {
    "JD50": {"stop_atr_buffer": 0.4, "max_risk_atr": 8.0},
    "JD75": {"stop_atr_buffer": 0.4, "max_risk_atr": 8.0},
}

# Bias, structure break, an FVG/order block and its retest form the core; these only add confirmation.
CONFIRMATIONS = (
    "sweep", "displacement", "premium_discount", "htf_zone", "candlestick", "breakout_retest", "inverse_level",
)


def grade_for(confirmations: int) -> str:
    return "A+" if confirmations >= 4 else "A" if confirmations >= 2 else "B"


SCORE_WEIGHTS = {
    "htf_bias": 20, "sweep": 15, "structure_break": 15, "displacement": 10, "fvg": 10,
    "order_block": 10, "zone_retest": 10, "premium_discount": 10, "htf_zone": 10,
    "candlestick": 5, "breakout_retest": 5, "inverse_level": 5, "rsi": 5,
}
LEGACY_SCORE_WEIGHTS = {
    "htf_bias": 25, "sweep": 15, "structure_break": 15, "fvg": 10, "order_block": 10,
    "zone_retest": 10, "htf_zone": 10, "candlestick": 5, "breakout_retest": 5,
    "ema": 5, "rsi": 5,
}


def weights_for(cfg: "StrategyConfig") -> dict[str, int]:
    if cfg.legacy_ema:
        return LEGACY_SCORE_WEIGHTS
    return {k: v for k, v in SCORE_WEIGHTS.items() if k != "inverse_level" or cfg.inverse_levels}


def config_for(symbol: str, base: StrategyConfig | None = None) -> StrategyConfig:
    return replace(base or StrategyConfig(), **SYMBOL_OVERRIDES.get(symbol, {}))


@dataclass
class Analysis:
    symbol: str
    state: str = "WAIT"
    category: str = CATEGORY_NO_SETUP
    reasons: list[str] = field(default_factory=list)
    score: Optional[float] = None
    grade: str = ""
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
    """15m bias from swing structure alone. Returns (bias, structure, detail).
    A trending structure whose latest close has already broken its last protected
    swing is reported as conflicting rather than traded."""
    highs, lows = find_swings(candles_15m, cfg.swing_k)
    structure = structure_trend(highs, lows)
    if cfg.legacy_ema:
        return _legacy_ema_bias(candles_15m, structure)
    price = candles_15m[-1].close
    if structure == "bullish" and price < lows[-1][1]:
        return "conflict", structure, "latest close is below the last 15m swing low"
    if structure == "bearish" and price > highs[-1][1]:
        return "conflict", structure, "latest close is above the last 15m swing high"
    if structure in ("bullish", "bearish"):
        return structure, structure, "swing structure"
    return "neutral", structure, "swing structure"


def _legacy_ema_bias(candles_15m: Sequence[Candle], structure: str):
    closes = [c.close for c in candles_15m]
    e20, e50, e200 = ema(closes, 20), ema(closes, 50), ema(closes, 200)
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
        return "conflict", structure, f"EMA20/50/200 is {ema_dir}"
    if structure in opposite and ema_dir in (structure, "neutral"):
        return structure, structure, ema_dir
    return "neutral", structure, ema_dir


def premium_discount(candles_15m: Sequence[Candle], cfg: StrategyConfig, price_low: float, price_high: float, direction: str) -> bool:
    """Buy entries should sit in the discount half, sells in the premium half, of the
    15m dealing range (last swing low to last swing high)."""
    highs, lows = find_swings(candles_15m, cfg.swing_k)
    if not highs or not lows:
        return False
    top, bottom = max(highs[-1][1], lows[-1][1]), min(highs[-1][1], lows[-1][1])
    if top <= bottom:
        return False
    equilibrium = (top + bottom) / 2
    midpoint = (price_low + price_high) / 2
    return midpoint <= equilibrium if direction == "buy" else midpoint >= equilibrium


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


def inverse_levels(candles_15m: Sequence[Candle], cfg: StrategyConfig, direction: str) -> list[float]:
    """Role-reversal levels from 15m swings. For buys: a swing high that was broken by a
    15m close and has held above since (now support). For sells: the mirror. Uses only
    swings already confirmed and closes after them, so it is free of look-ahead."""
    highs, lows = find_swings(candles_15m, cfg.swing_k)
    source = highs if direction == "buy" else lows
    found = []
    for index, level in source[-8:]:
        later = candles_15m[index + cfg.swing_k + 1:]
        beyond = (lambda c: c.close > level) if direction == "buy" else (lambda c: c.close < level)
        first = next((i for i, c in enumerate(later) if beyond(c)), None)
        if first is not None and all(beyond(c) for c in later[first:]):
            found.append(level)
    return found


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
    ema20_5 = ema([c.close for c in c5], 20) if cfg.legacy_ema else 0
    ema50_5 = ema([c.close for c in c5], 50) if cfg.legacy_ema else 0
    if None in (atr5, atr15, rsi5, ema20_5, ema50_5) or atr5 <= 0 or atr15 <= 0:
        result.category = CATEGORY_INDICATOR
        result.reasons.append("indicator calculation failed (ATR/RSI unavailable or zero range)")
        return result
    weights = weights_for(cfg)

    bias, structure, ema_dir = htf_bias(c15, cfg)
    result.bias, result.structure = bias, structure
    if bias == "conflict":
        result.category = CATEGORY_CONFLICT
        result.reasons.append(f"15m structure is {structure} but {ema_dir}")
        return result
    if bias == "neutral":
        result.reasons.append(
            f"no 15m bias: swing structure is {structure}"
        )
        return result
    direction = "buy" if bias == "bullish" else "sell"
    components = {name: False for name in weights}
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
    zone_name, _, zone_low, zone_high = zone
    retest = c5[-1]
    rejected = retest.close > retest.open if direction == "buy" else retest.close < retest.open
    if cfg.require_rejection and not rejected:
        notes.append(f"{direction}: zone touched but the retest candle closed against the trade; waiting for a rejection candle")
        result.setup = f"{label} + {zone_name}, retest without rejection"
        return _finish(result, cfg, components, None)
    components["zone_retest"] = True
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
    if cfg.legacy_ema:
        components["ema"] = ema20_5 > ema50_5 if direction == "buy" else ema20_5 < ema50_5
    else:
        body_needed = cfg.break_displacement_atr * atr5
        impulse = c5[max(break_index - 1, 0):break_index + 2]
        components["displacement"] = any(
            (c.close - c.open if direction == "buy" else c.open - c.close) >= body_needed
            for c in impulse
        )
        components["premium_discount"] = premium_discount(c15, cfg, zone_low, zone_high, direction)
    rsi_ok = (
        (40 <= rsi5 <= cfg.rsi_overbought) if direction == "buy"
        else (100 - cfg.rsi_overbought <= rsi5 <= 60)
    )
    components["rsi"] = rsi_ok

    entry_low, entry_high = zone_low, zone_high
    if cfg.inverse_levels and not cfg.legacy_ema:
        band = [
            (max(zone_low, lv - 0.25 * atr5), min(zone_high, lv + 0.25 * atr5))
            for lv in inverse_levels(c15, cfg, direction)
        ]
        band = [(lo, hi) for lo, hi in band if lo <= hi]
        components["inverse_level"] = bool(band)
        if band:
            # tighten the entry to where the zone and the flipped level agree
            entry_low, entry_high = band[-1]
    entry = min(max(c5[-1].close, entry_low), entry_high)
    if direction == "buy":
        anchor = min(zone_low, sweep[1]) if sweep else zone_low
        stop = anchor - cfg.stop_atr_buffer * atr5
        risk = entry - stop
    else:
        anchor = max(zone_high, sweep[1]) if sweep else zone_high
        stop = anchor + cfg.stop_atr_buffer * atr5
        risk = stop - entry
    score = _score(components, weights)
    result.score = score
    confirmed = [n for n in CONFIRMATIONS if components.get(n)]
    result.grade = grade_for(len(confirmed))
    if not cfg.legacy_ema and len(confirmed) < cfg.min_confirmations:
        result.setup += " (unconfirmed)"
        notes.append(
            f"core setup valid but {len(confirmed)}/{cfg.min_confirmations} required confirmations; "
            f"none of: {', '.join(n for n in CONFIRMATIONS if n in components and not components[n])}"
        )
        return result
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
        "5m " + result.setup + f" | 15m {bias} | grade {result.grade} | confluence {score:.0f}: " + ", ".join(detail),
        timeframe="5m", trigger_epoch=c5[break_index].epoch,
        components=dict(components), grade=result.grade, score=score,
        setup=result.setup, pattern=pattern or "",
    )
    result.state = direction.upper()
    result.category = CATEGORY_SETUP
    notes.append(f"core structure valid with {len(confirmed)} confirmation(s); grade {result.grade}")
    log.info("%s %s score=%.0f %s", symbol, result.state, score, result.setup)
    return result


def next_step(analysis: "Analysis") -> str:
    """Plain-language guidance on what has to happen before this instrument can qualify."""
    text = f"{analysis.setup} {analysis.reason_text()}".lower()
    if analysis.category == CATEGORY_CONFLICT:
        return "Wait for the 15m structure to re-form (a new higher-high/higher-low or lower-low/lower-high sequence)."
    if analysis.category == CATEGORY_INSUFFICIENT:
        return "Wait for more candle history to load (/history shows progress)."
    if analysis.category in (CATEGORY_DATA_ERROR, CATEGORY_INDICATOR):
        return "Data problem, not a market signal: check /status and the bot logs."
    if analysis.category == CATEGORY_RISK:
        return "Structure is valid but the stop distance fails risk limits; wait for a tighter entry zone."
    if analysis.bias == "neutral":
        return "Wait for a clear 15m trend (HH/HL or LH/LL) before looking for a 5m trigger."
    if "unconfirmed" in text:
        return "Core is valid; waiting for one more confirmation (sweep, displacement, premium/discount, 15m zone, candlestick, inverse level)."
    if "without rejection" in text:
        return "Price is in the zone; waiting for a candle that closes in the trade direction."
    if "awaiting retest" in text:
        return "Structure broke; waiting for price to return to the FVG/order block and close with a rejection candle."
    if "bos/choch" in text or "structure break" in text:
        direction = "above the last swing high" if analysis.bias == "bullish" else "below the last swing low"
        return f"Waiting for a 5m close {direction} (BOS/CHoCH) in the 15m {analysis.bias} direction."
    return "Waiting for the remaining structural conditions."


def _score(components: dict[str, bool], weights: dict[str, int]) -> float:
    earned = sum(w for name, w in weights.items() if components.get(name))
    return 100.0 * earned / sum(weights.values())


def _finish(result: Analysis, cfg: StrategyConfig, components: dict, _unused) -> Analysis:
    weights = weights_for(cfg)
    result.score = _score(components, weights)
    return result
