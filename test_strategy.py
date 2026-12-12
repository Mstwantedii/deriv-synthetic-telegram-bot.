import asyncio

import pytest

from main import (
    ALLOWED_ALIASES,
    FALLBACK_MARKETS,
    history_error,
    market_alias,
    market_decimals,
    normalize,
    snap_signal_to_market,
)
from main import SignalBot
from backtest import exit_for_candle
from deriv_client import DerivClient
from performance import summarize_r
from strategy import Candle, Signal, analyze, recent_fvg_after, recent_structure_shift, recent_sweep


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
    candles[216] = Candle(216 * 60, 104.3, 104.55, 104.25, 104.5)
    candles[217] = Candle(217 * 60, 104.55, 105.0, 104.5, 104.65)
    candles[218] = Candle(218 * 60, 104.8, 104.9, 104.75, 104.85)
    candles[219] = Candle(219 * 60, 104.68, 104.8, 104.6, 104.7)
    return candles


def bearish_entry_setup() -> list[Candle]:
    candles = falling_candles(220)
    level = max(candle.high for candle in candles[192:212])
    sweep_close = level - 0.02
    candles[212] = Candle(212 * 60, sweep_close, level + 0.2, sweep_close - 0.1, sweep_close)
    candles[216] = Candle(216 * 60, 105.7, 105.75, 105.45, 105.5)
    candles[217] = Candle(217 * 60, 105.5, 105.6, 105.0, 105.4)
    candles[218] = Candle(218 * 60, 105.2, 105.3, 105.1, 105.25)
    candles[219] = Candle(219 * 60, 105.38, 105.4, 105.2, 105.35)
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


def test_opposing_secondary_trend_blocks_setup() -> None:
    signal = analyze(
        "1HZ75V",
        rising_candles(220),
        bullish_confirmation(),
        bullish_entry_setup(),
        "4h",
        falling_candles(220),
    )
    assert signal is None


def test_5m_confirmation_can_follow_a_liquidity_sweep() -> None:
    candles = bullish_entry_setup()
    sweep = recent_sweep(candles, "buy")
    assert sweep is not None and sweep[0] < len(candles) - 1
    shift = recent_structure_shift(candles, "buy", sweep[0])
    assert shift is not None
    fvg = recent_fvg_after(candles, shift, "buy")
    assert fvg is not None and fvg[0] < len(candles) - 1


def test_supported_market_allowlist_excludes_requested_indices() -> None:
    assert ALLOWED_ALIASES == {"v50", "v75", "v50s", "v75s", "jump50", "jump75"}
    assert market_alias("Volatility 75 Index") == "v75"
    assert market_alias("Volatility 50 (1s) Index") == "v50s"
    assert market_alias("Jump 50 Index") == "jump50"
    for name in (
        "Volatility 10 Index",
        "Volatility 25 Index",
        "Volatility 100 Index",
        "Volatility 10 (1s) Index",
        "Volatility 25 (1s) Index",
        "Volatility 100 (1s) Index",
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


def test_price_tick_rounding_preserves_at_least_three_to_one_rr() -> None:
    market = {"pip": "0.1"}
    buy = snap_signal_to_market(Signal("buy", "R_75", 100.04, 98.96, 0, "test"), market)
    sell = snap_signal_to_market(Signal("sell", "R_75", 100.04, 101.06, 0, "test"), market)

    assert buy.entry == 100.0
    assert buy.stop == 98.9
    assert (buy.take_profit - buy.entry) / (buy.entry - buy.stop) >= 3
    assert sell.entry == 100.0
    assert sell.stop == 101.1
    assert (sell.entry - sell.take_profit) / (sell.stop - sell.entry) >= 3


def test_history_validation_rejects_stale_or_gapped_candles() -> None:
    fresh = [Candle(epoch, 10, 11, 9, 10) for epoch in (820, 880, 940)]
    stale = [Candle(epoch, 10, 11, 9, 10) for epoch in (640, 700, 760)]
    gapped = [Candle(epoch, 10, 11, 9, 10) for epoch in (820, 880, 1000)]

    assert history_error(fresh, interval=60, minimum=3, now=1000) is None
    assert history_error(stale, interval=60, minimum=3, now=1000) == "latest completed candle is stale"
    assert history_error(gapped, interval=60, minimum=3, now=1000) == "gap in recent candle history"



def test_result_command_accounting_uses_actual_exit_price(tmp_path) -> None:
    bot = SignalBot(tmp_path / "results.sqlite3")
    market = {
        "alias": "v75",
        "display_name": "Volatility 75 Index",
        "symbol": "R_75",
    }
    signal = Signal("buy", "R_75", 100.0, 98.0, 106.0, "test")
    setup_id, is_new = bot.save_setup(123, market, signal)
    assert is_new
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


def test_result_rejects_non_finite_exit_price(tmp_path) -> None:
    bot = SignalBot(tmp_path / "invalid-result.sqlite3")
    market = {
        "alias": "v75",
        "display_name": "Volatility 75 Index",
        "symbol": "R_75",
    }
    setup_id, _ = bot.save_setup(
        123, market, Signal("buy", "R_75", 100.0, 98.0, 106.0, "test")
    )
    sent = []

    async def capture_message(_session, _chat_id, text, _reply_markup=None):
        sent.append(text)

    bot.send_message = capture_message
    asyncio.run(bot.record_result(None, 123, setup_id, "win", float("inf")))

    assert "positive finite" in sent[0]
    assert bot.db.execute(
        "SELECT outcome FROM setups WHERE id = ?", (setup_id,)
    ).fetchone()[0] is None
    bot.db.close()


def test_identical_completed_candle_setup_is_not_logged_twice(tmp_path) -> None:
    bot = SignalBot(tmp_path / "dedupe.sqlite3")
    market = {
        "alias": "v75",
        "display_name": "Volatility 75 Index",
        "symbol": "R_75",
    }
    signal = Signal("buy", "R_75", 100.0, 98.0, 106.0, "test", trigger_epoch=12345)

    first_id, first_created = bot.save_setup(123, market, signal)
    second_id, second_created = bot.save_setup(123, market, signal)

    assert first_created
    assert not second_created
    assert second_id == first_id
    assert bot.db.execute("SELECT COUNT(*) FROM setups").fetchone()[0] == 1
    bot.db.close()


def test_performance_summary_reports_expectancy_profit_factor_and_drawdown() -> None:
    stats = summarize_r([3.0, -1.0, 2.0, -2.0, 0.0])

    assert stats["trades"] == 5
    assert stats["win_rate"] == 50
    assert stats["net_r"] == 2
    assert stats["expectancy_r"] == 0.4
    assert stats["profit_factor"] == pytest.approx(1.6666666667)
    assert stats["max_drawdown_r"] == 2


def test_backtest_resolves_same_bar_stop_and_target_conservatively() -> None:
    position = {
        "direction": "buy",
        "entry": 100.0,
        "stop": 98.0,
        "take_profit": 106.0,
    }
    candle = Candle(0, 100.0, 107.0, 97.0, 102.0)

    result = exit_for_candle(position, candle)

    assert result is not None
    assert result["result"] == "loss"
    assert result["realized_r"] == -1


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


def test_market_menu_uses_local_allowlist_without_deriv_symbol_lookup(tmp_path) -> None:
    bot = SignalBot(tmp_path / "offline-markets.sqlite3")

    async def fail_if_called():
        raise AssertionError("market menu must not depend on Deriv active-symbol endpoint")

    bot.client.get_active_symbols = fail_if_called
    markets = asyncio.run(bot.load_markets(refresh=True))

    assert [market["alias"] for market in markets] == [
        "v50", "v75", "v50s", "v75s", "jump50", "jump75"
    ]
    assert bot.market_catalog_is_fallback
    bot.db.close()


def test_deriv_client_tries_secondary_websocket_endpoint(monkeypatch) -> None:
    calls = []
    sentinel = object()

    async def connect(url, **_kwargs):
        calls.append(url)
        if len(calls) == 1:
            raise OSError("primary endpoint unavailable")
        return sentinel

    monkeypatch.setattr("deriv_client.websockets.connect", connect)
    client = DerivClient("123", lambda *_: None)

    connected = asyncio.run(client.connect())

    assert connected is sentinel
    assert len(calls) == 2
    assert "ws.derivws.com" in calls[0]
    assert "ws.binaryws.com" in calls[1]


def test_non_numeric_deriv_app_id_falls_back_to_public_id() -> None:
    client = DerivClient("looks-like-an-account-token", lambda *_: None)

    assert client.app_id == "1089"
    assert client.app_id_was_invalid


def test_setup_returns_deriv_connection_error_instead_of_false_no_setup(tmp_path) -> None:
    bot = SignalBot(tmp_path / "deriv-errors.sqlite3")

    async def fail_get_candles(*_args):
        raise RuntimeError("Deriv endpoints unavailable (HTTP 520)")

    bot.client.get_candles = fail_get_candles
    market = FALLBACK_MARKETS[0].copy()

    signal, trend, error = asyncio.run(bot.get_setup(market))

    assert signal is None
    assert trend == ""
    assert "Deriv endpoints unavailable" in error
    bot.db.close()


def test_start_and_end_toggle_persistent_chat_monitoring(tmp_path) -> None:
    database_path = tmp_path / "monitor.sqlite3"
    bot = SignalBot(database_path)
    sent = []

    async def capture_message(_session, _chat_id, text, reply_markup=None):
        sent.append((text, reply_markup))

    async def capture_telegram_request(_session, method, _payload):
        assert method == "answerCallbackQuery"
        return {}

    bot.send_message = capture_message
    bot.telegram_request = capture_telegram_request

    async def exercise():
        await bot.handle_command(None, {"chat": {"id": 11}, "text": "/start"})
        assert bot.monitoring_enabled(11)
        assert "Monitoring is ON" in sent[-1][0]
        assert sent[-1][1]["inline_keyboard"][0][0]["callback_data"] == "monitor:off"

        await bot.handle_command(None, {"chat": {"id": 11}, "text": "/end"})
        assert not bot.monitoring_enabled(11)
        assert "Monitoring is OFF" in sent[-1][0]
        assert sent[-1][1]["inline_keyboard"][0][0]["callback_data"] == "monitor:on"

        await bot.handle_callback(
            None,
            {"id": "callback-1", "data": "monitor:on", "message": {"chat": {"id": 11}}},
        )
        assert bot.monitoring_enabled(11)
        await bot.handle_callback(
            None,
            {"id": "callback-2", "data": "monitor:off", "message": {"chat": {"id": 11}}},
        )
        assert not bot.monitoring_enabled(11)

    asyncio.run(exercise())
    bot.db.close()

    restarted_bot = SignalBot(database_path)
    assert not restarted_bot.monitoring_enabled(11)
    restarted_bot.set_monitoring(11, True)
    assert restarted_bot.should_notify_monitor_error(11, "feed unavailable")
    assert not restarted_bot.should_notify_monitor_error(11, "feed unavailable")
    restarted_bot.clear_monitor_error(11)
    assert restarted_bot.should_notify_monitor_error(11, "feed unavailable")
    restarted_bot.db.close()


def test_status_reports_deriv_candle_feed_failure(tmp_path) -> None:
    bot = SignalBot(tmp_path / "status.sqlite3")
    sent = []

    async def unavailable_candles(*_args):
        raise RuntimeError("websocket unavailable")

    async def capture_message(_session, _chat_id, text, reply_markup=None):
        sent.append((text, reply_markup))

    bot.client.get_candles = unavailable_candles
    bot.send_message = capture_message

    asyncio.run(
        bot.handle_command(None, {"chat": {"id": 13}, "text": "/status"})
    )

    assert "Monitoring: OFF" in sent[0][0]
    assert "Deriv feed: unavailable (websocket unavailable)." in sent[0][0]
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


def test_plain_pair_name_is_accepted_as_setup_request(tmp_path) -> None:
    bot = SignalBot(tmp_path / "plain-pair.sqlite3")
    bot.market_catalog = [market.copy() for market in FALLBACK_MARKETS]
    sent = []

    async def report(_session, _chat_id, market):
        sent.append(market["alias"])

    bot.report_setup = report
    asyncio.run(bot.handle_command(None, {"chat": {"id": 7}, "text": "V75"}))

    assert sent == ["v75"]
    bot.db.close()
