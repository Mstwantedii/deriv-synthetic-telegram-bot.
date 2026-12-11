from main import market_alias, market_decimals, normalize, parse_timeframe, unknown_market_message
from strategy import Candle, analyze, has_fvg_after, has_mss, recent_sweep


def rising_candles(count: int, step: float = 0.02) -> list[Candle]:
    candles = []
    for index in range(count):
        close = 100 + index * step
        candles.append(Candle(index * 60, close, close + 0.08, close - 0.08, close))
    return candles


def falling_candles(count: int, step: float = 0.02) -> list[Candle]:
    candles = []
    for index in range(count):
        close = 110 - index * step
        candles.append(Candle(index * 60, close, close + 0.08, close - 0.08, close))
    return candles


def bullish_setup() -> list[Candle]:
    candles = rising_candles(220)
    level = min(c.low for c in candles[192:212])
    for index in range(212, 219):
        close = candles[index].close + 0.12
        candles[index] = Candle(index * 60, close, close + 0.06, close - 0.06, close)
    sweep_close = level + 0.02
    candles[212] = Candle(212 * 60, sweep_close, sweep_close + 0.1, level - 0.2, sweep_close)
    candles[217] = Candle(217 * 60, 104.0, 104.1, 103.9, 104.0)
    candles[218] = Candle(218 * 60, 104.2, 104.3, 104.1, 104.2)
    candles[219] = Candle(219 * 60, 104.7, 104.8, 104.4, 104.7)
    return candles


def bearish_setup() -> list[Candle]:
    candles = falling_candles(220)
    level = max(c.high for c in candles[192:212])
    for index in range(212, 219):
        close = candles[index].close - 0.12
        candles[index] = Candle(index * 60, close, close + 0.06, close - 0.06, close)
    sweep_close = level - 0.02
    candles[212] = Candle(212 * 60, sweep_close, level + 0.2, sweep_close - 0.1, sweep_close)
    candles[217] = Candle(217 * 60, 106.0, 106.1, 105.9, 106.0)
    candles[218] = Candle(218 * 60, 105.8, 105.9, 105.7, 105.8)
    candles[219] = Candle(219 * 60, 105.3, 105.4, 105.0, 105.3)
    return candles


def test_analyze_returns_no_signal_without_complete_setup() -> None:
    trend = rising_candles(220)
    structure = rising_candles(220)
    entry = rising_candles(220)

    assert analyze("R_100", trend, structure, entry) is None


def test_bullish_signal_uses_sweep_followed_by_mss_and_fvg() -> None:
    trend = rising_candles(220)
    structure = rising_candles(220)
    entry = bullish_setup()

    signal = analyze("R_100", trend, structure, entry)

    assert signal is not None
    assert signal.direction == "buy"
    assert signal.entry == entry[-1].close
    assert signal.stop < signal.entry < signal.take_profit
    assert "sweep" in signal.reason and "MSS" in signal.reason and "FVG" in signal.reason


def test_bearish_signal_uses_sweep_followed_by_mss_and_fvg() -> None:
    trend = falling_candles(220)
    structure = falling_candles(220)
    entry = bearish_setup()

    signal = analyze("R_100", trend, structure, entry)

    assert signal is not None
    assert signal.direction == "sell"
    assert signal.take_profit < signal.entry < signal.stop


def test_setup_components_allow_sweep_to_precede_confirmation() -> None:
    candles = bullish_setup()

    sweep = recent_sweep(candles, "buy")

    assert sweep is not None
    assert sweep[0] < len(candles) - 1
    assert has_mss(candles, "buy")
    assert has_fvg_after(candles, sweep[0], "buy")


def test_derived_market_aliases_and_exclude_volatility_150_one_second() -> None:
    assert market_alias("Volatility 75 Index") == "v75"
    assert market_alias("Volatility 50 (1s) Index") == "v50s"
    assert market_alias("Jump 100 Index") == "jump100"
    assert market_alias("Volatility 150 (1s) Index") is None
    assert normalize("1HZ150V") == "1hz150v"
    assert "excluded" in unknown_market_message("v150s")


def test_price_precision_uses_deriv_pip_size() -> None:
    assert market_decimals({"pip": "0.01"}) == 2
    assert market_decimals({"pip": "0.0001"}) == 4
    assert market_decimals({}) == 5


def test_command_timeframes_are_accepted() -> None:
    assert parse_timeframe("15Min") == (900, "15m")
    assert parse_timeframe("5m") == (300, "5m")
