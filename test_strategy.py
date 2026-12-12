import asyncio

from main import ALLOWED_ALIASES, market_alias, market_decimals, normalize
from main import SignalBot
from strategy import Candle, Signal, analyze, has_fvg_after, has_structure_shift, recent_sweep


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


def bullish_entry_setup() -> list[Candle]:
    candles = rising_candles(220)
    level = min(candle.low for candle in candles[192:212])
    sweep_close = level + 0.02
    candles[212] = Candle(212 * 60, sweep_close, sweep_close + 0.1, level - 0.2, sweep_close)
    candles[217] = Candle(217 * 60, 104.0, 104.1, 103.9, 104.0)
    candles[218] = Candle(218 * 60, 104.2, 104.3, 104.1, 104.2)
    candles[219] = Candle(219 * 60, 104.7, 104.8, 104.4, 104.7)
    return candles


def bearish_entry_setup() -> list[Candle]:
    candles = falling_candles(220)
    level = max(candle.high for candle in candles[192:212])
    sweep_close = level - 0.02
    candles[212] = Candle(212 * 60, sweep_close, level + 0.2, sweep_close - 0.1, sweep_close)
    candles[217] = Candle(217 * 60, 106.0, 106.1, 105.9, 106.0)
    candles[218] = Candle(218 * 60, 105.8, 105.9, 105.7, 105.8)
    candles[219] = Candle(219 * 60, 105.3, 105.4, 105.0, 105.3)
    return candles


def bullish_confirmation() -> list[Candle]:
    candles = rising_candles(220)
    candles[-1] = Candle(219 * 900, 106.0, 106.1, 105.9, 106.5)
    return candles


def bearish_confirmation() -> list[Candle]:
    candles = falling_candles(220)
    candles[-1] = Candle(219 * 900, 104.0, 104.1, 103.9, 103.5)
    return candles


def test_analyze_returns_no_signal_without_complete_setup() -> None:
    signal = analyze(
        "1HZ75V",
        rising_candles(220),
        rising_candles(220),
        rising_candles(220),
        "4h",
    )
    assert signal is None


def test_bullish_setup_uses_4h_trend_15m_confirmation_and_5m_entry() -> None:
    signal = analyze(
        "1HZ75V",
        rising_candles(220),
        bullish_confirmation(),
        bullish_entry_setup(),
        "4h",
    )
    assert signal is not None
    assert signal.direction == "buy"
    assert signal.timeframe == "5m"
    assert signal.stop < signal.entry < signal.take_profit
    assert abs((signal.take_profit - signal.entry) / (signal.entry - signal.stop) - 3) < 1e-9


def test_bearish_setup_uses_1h_trend_15m_confirmation_and_5m_entry() -> None:
    signal = analyze(
        "1HZ75V",
        falling_candles(220),
        bearish_confirmation(),
        bearish_entry_setup(),
        "1h",
    )
    assert signal is not None
    assert signal.direction == "sell"
    assert signal.take_profit < signal.entry < signal.stop
    assert abs((signal.entry - signal.take_profit) / (signal.stop - signal.entry) - 3) < 1e-9


def test_5m_confirmation_can_follow_a_liquidity_sweep() -> None:
    candles = bullish_entry_setup()
    sweep = recent_sweep(candles, "buy")
    assert sweep is not None and sweep[0] < len(candles) - 1
    assert has_structure_shift(candles, "buy")
    assert has_fvg_after(candles, sweep[0], "buy")


def test_supported_market_allowlist_excludes_requested_indices() -> None:
    assert ALLOWED_ALIASES == {
        "v50", "v75", "v10s", "v25s", "v50s", "v75s", "v100s", "jump50", "jump75"
    }
    assert market_alias("Volatility 75 Index") == "v75"
    assert market_alias("Volatility 50 (1s) Index") == "v50s"
    assert market_alias("Jump 50 Index") == "jump50"
    for name in (
        "Volatility 10 Index",
        "Volatility 25 Index",
        "Volatility 100 Index",
        "Volatility 150 (1s) Index",
        "Jump 10 Index",
        "Jump 25 Index",
        "Jump 100 Index",
    ):
        assert market_alias(name) is None


def test_price_precision_uses_deriv_pip_size() -> None:
    assert market_decimals({"pip": "0.01"}) == 2
    assert market_decimals({"pip": "0.0001"}) == 4
    assert market_decimals({}) == 5
    assert normalize("Volatility 75 (1s)") == "volatility751s"


def test_result_command_accounting_uses_actual_exit_price(tmp_path) -> None:
    bot = SignalBot(tmp_path / "results.sqlite3")
    market = {
        "alias": "v75",
        "display_name": "Volatility 75 Index",
        "symbol": "R_75",
    }
    signal = Signal("buy", "R_75", 100.0, 98.0, 106.0, "test")
    setup_id = bot.save_setup(123, market, signal)
    sent = []

    async def capture_message(_session, _chat_id, text, _reply_markup=None):
        sent.append(text)

    bot.send_message = capture_message
    asyncio.run(bot.record_result(None, 123, setup_id, "win", 104.0))

    row = bot.db.execute(
        "SELECT outcome, realized_r FROM setups WHERE id = ?", (setup_id,)
    ).fetchone()
    assert row == ("win", 2.0)
    assert "2.00R" in sent[0]
    bot.db.close()


def test_scan_command_prompts_for_pair_or_scan_all(tmp_path) -> None:
    bot = SignalBot(tmp_path / "markets.sqlite3")
    bot.market_catalog = [
        {"alias": "v75", "display_name": "Volatility 75 Index", "symbol": "R_75"},
    ]
    sent = []

    async def capture_message(_session, _chat_id, text, reply_markup=None):
        sent.append((text, reply_markup))

    bot.send_message = capture_message
    asyncio.run(bot.handle_command(None, {"chat": {"id": 7}, "text": "/scan"}))

    assert "Choose a pair to scan" in sent[0][0]
    callback_data = [
        button["callback_data"]
        for row in sent[0][1]["inline_keyboard"]
        for button in row
    ]
    assert callback_data == ["scan:v75", "scan:all"]
    bot.db.close()


def test_setup_command_prompts_for_pair_without_timeframe_request(tmp_path) -> None:
    bot = SignalBot(tmp_path / "setup.sqlite3")
    bot.market_catalog = [
        {"alias": "jump50", "display_name": "Jump 50 Index", "symbol": "JD50"},
    ]
    sent = []

    async def capture_message(_session, _chat_id, text, reply_markup=None):
        sent.append((text, reply_markup))

    bot.send_message = capture_message
    asyncio.run(bot.handle_command(None, {"chat": {"id": 7}, "text": "/setup"}))

    assert "Choose a pair for setup" in sent[0][0]
    assert sent[0][1]["inline_keyboard"][0][0]["callback_data"] == "setup:jump50"
    bot.db.close()
