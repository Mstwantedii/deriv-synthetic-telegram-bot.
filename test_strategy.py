import asyncio
import time

import pytest

import main
from main import (
    ALLOWED_ALIASES,
    FALLBACK_MARKETS,
    format_signal,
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
from strategy import (
    Candle, Signal, analyze, analyze_with_reason, recent_fvg_after,
    recent_structure_shift, recent_sweep,
)


def rising_candles(count: int, step: float = 0.02) -> list[Candle]:
    candles = []
    for index in range(count):
        close = 100 + index * step
        candles.append(Candle(index * 900, close, close + 0.08, close - 0.08, close))
    return candles


def falling_candles(count: int, step: float = 0.02) -> list[Candle]:
    candles = []
    for index in range(count):
        close = 110 - index * step
        candles.append(Candle(index * 900, close, close + 0.08, close - 0.08, close))
    return candles


def bullish_15m_setup() -> list[Candle]:
    candles = rising_candles(240)
    level = min(candle.low for candle in candles[212:232])
    sweep_close = level + 0.02
    candles[232] = Candle(232 * 900, sweep_close, sweep_close + 0.1, level - 0.2, sweep_close)
    candles[236] = Candle(236 * 900, 105.02, 105.15, 104.98, 105.1)
    candles[237] = Candle(237 * 900, 105.1, 105.9, 105.0, 105.2)
    candles[238] = Candle(238 * 900, 105.3, 105.55, 105.25, 105.5)
    candles[239] = Candle(239 * 900, 105.3, 105.45, 105.1, 105.35)
    return candles


def bearish_15m_setup() -> list[Candle]:
    candles = falling_candles(240)
    level = max(candle.high for candle in candles[212:232])
    sweep_close = level - 0.02
    candles[232] = Candle(232 * 900, sweep_close, level + 0.2, sweep_close - 0.1, sweep_close)
    candles[236] = Candle(236 * 900, 104.9, 104.95, 104.75, 104.8)
    candles[237] = Candle(237 * 900, 104.75, 104.9, 104.4, 104.6)
    candles[238] = Candle(238 * 900, 104.55, 104.6, 104.4, 104.5)
    candles[239] = Candle(239 * 900, 104.65, 104.8, 104.5, 104.55)
    return candles


def test_analyze_returns_no_signal_without_complete_setup() -> None:
    assert analyze("1HZ75V", rising_candles(220)) is None


def test_bullish_setup_uses_only_completed_15m_candles() -> None:
    signal = analyze("1HZ75V", bullish_15m_setup())
    assert signal is not None
    assert signal.direction == "buy"
    assert signal.timeframe == "15m"
    assert signal.stop < signal.entry < signal.take_profit
    assert abs((signal.take_profit - signal.entry) / (signal.entry - signal.stop) - 3) < 1e-9


def test_bearish_setup_uses_only_completed_15m_candles() -> None:
    signal = analyze("1HZ75V", bearish_15m_setup())
    assert signal is not None
    assert signal.direction == "sell"
    assert signal.take_profit < signal.entry < signal.stop
    assert abs((signal.entry - signal.take_profit) / (signal.stop - signal.entry) - 3) < 1e-9


def test_15m_setup_requires_sweep_shift_and_fvg_retest() -> None:
    candles = bullish_15m_setup()
    sweep = recent_sweep(candles, "buy")
    assert sweep is not None and sweep[0] < len(candles) - 1
    shift = recent_structure_shift(candles, "buy", sweep[0])
    assert shift is not None
    fvg = recent_fvg_after(candles, shift, "buy")
    assert fvg is not None and fvg[0] < len(candles) - 1


def test_no_setup_explains_first_unmet_condition_for_each_direction() -> None:
    signal, reason = analyze_with_reason("R_75", rising_candles(240))
    assert signal is None
    assert "buy: no recent liquidity sweep" in reason
    assert "sell: EMA trend not aligned" in reason

    candles = bullish_15m_setup()
    last = candles[-1]
    candles[-1] = Candle(last.epoch, 105.4, 105.6, 105.3, 105.5)
    signal, reason = analyze_with_reason("R_75", candles)
    assert signal is None
    assert "buy: latest candle did not confirm midpoint retest" in reason


def test_setup_alert_labels_reference_and_confirmation_time() -> None:
    signal = Signal("buy", "R_75", 100, 98, 106, "test", trigger_epoch=900)
    text = format_signal(signal, FALLBACK_MARKETS[1])

    assert "Entry reference:" in text
    assert "1970-01-01 00:30 UTC" in text
    assert "may no longer be available" in text
    assert "current bid/ask, spread" in text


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


def test_deriv_client_connects_to_public_market_endpoint(monkeypatch) -> None:
    calls = []
    sentinel = object()

    async def connect(url, **_kwargs):
        calls.append(url)
        return sentinel

    monkeypatch.setattr("websockets.asyncio.client.connect", connect)
    client = DerivClient("123", lambda *_: None)

    connected = asyncio.run(client.connect())

    assert connected is sentinel
    assert calls == ["wss://api.derivws.com/trading/v1/options/ws/public"]


def test_alphanumeric_deriv_app_id_is_preserved() -> None:
    app_id = "AbC123xyz789"
    client = DerivClient(app_id, lambda *_: None)

    assert client.app_id == app_id
    assert not client.app_id_was_invalid


def test_status_configuration_message_identifies_invalid_app_id(monkeypatch) -> None:
    monkeypatch.setattr(main, "CONFIGURED_APP_ID", "bad/id")
    monkeypatch.setattr(main, "APP_ID_CONFIG_WARNING", True)
    monkeypatch.setattr(main, "APP_ID", "1089")

    message = main.app_id_configuration_message()

    assert "invalid format" in message
    assert "public market-data endpoint does not use it" in message
    assert "account API token" in message
    assert "bad/id" not in message


def test_setup_returns_deriv_connection_error_instead_of_false_no_setup(tmp_path) -> None:
    bot = SignalBot(tmp_path / "deriv-errors.sqlite3")
    calls = []

    async def fail_get_candles(symbol, granularity, count):
        calls.append((symbol, granularity, count))
        raise RuntimeError("Deriv endpoints unavailable (HTTP 520)")

    bot.client.get_candles = fail_get_candles
    market = FALLBACK_MARKETS[0].copy()

    signal, trend, error = asyncio.run(bot.get_setup(market))

    assert signal is None
    assert trend == ""
    assert "Deriv endpoints unavailable" in error
    assert calls == [(market["symbol"], 900, 240)]
    bot.db.close()


def test_setup_uses_only_fresh_completed_15m_candles(tmp_path) -> None:
    bot = SignalBot(tmp_path / "15m-setup.sqlite3")
    market = FALLBACK_MARKETS[0].copy()
    latest_epoch = int(time.time() // 900) * 900 - 900
    offset = latest_epoch - 239 * 900
    candles = [
        Candle(candle.epoch + offset, candle.open, candle.high, candle.low, candle.close)
        for candle in bullish_15m_setup()
    ]
    candles.append(Candle(latest_epoch + 900, 105.35, 105.6, 105.2, 105.5))
    calls = []

    async def get_candles(symbol, granularity, count):
        calls.append((symbol, granularity, count))
        return candles

    bot.client.get_candles = get_candles

    signal, reason, error = asyncio.run(bot.get_setup(market))

    assert not error
    assert calls == [(market["symbol"], 900, 240)]
    assert reason == ""
    assert signal is not None and signal.timeframe == "15m"
    assert signal.trigger_epoch == latest_epoch
    bot.db.close()


def test_scan_reports_reasons_and_distinguishes_unavailable_data(tmp_path) -> None:
    bot = SignalBot(tmp_path / "scan-diagnostics.sqlite3")
    sent = []

    async def get_setup(market):
        if market["alias"] == "v50":
            return None, "buy: no recent liquidity sweep; sell: EMA trend not aligned", ""
        return None, "", "feed unavailable"

    async def capture_message(_session, _chat_id, text, reply_markup=None):
        sent.append(text)

    bot.get_setup = get_setup
    bot.send_message = capture_message

    async def exercise():
        await bot.report_setup(None, 14, FALLBACK_MARKETS[0])
        await bot.scan_markets(None, 14, FALLBACK_MARKETS[:2])

    asyncio.run(exercise())

    assert "First unmet condition in each direction" in sent[0]
    assert "buy: no recent liquidity sweep" in sent[0]
    assert "v50: no setup (buy: no recent liquidity sweep" in sent[-1]
    assert "v75: data unavailable (feed unavailable)" in sent[-1]
    assert "Some markets could not be checked" in sent[-1]
    assert "No valid setup found" not in sent[-1]
    bot.db.close()


def test_monitor_start_scan_reports_no_valid_setup(tmp_path) -> None:
    bot = SignalBot(tmp_path / "monitor-no-setup.sqlite3")
    bot.market_catalog = [FALLBACK_MARKETS[0].copy()]
    bot.set_monitoring(14, True)
    sent = []

    async def no_setup(_market):
        return None, "15m", ""

    async def capture_message(_session, _chat_id, text, reply_markup=None):
        sent.append(text)

    bot.get_setup = no_setup
    bot.send_message = capture_message

    asyncio.run(bot.monitor_chat(None, 14, notify_no_setup=True))

    assert "no valid 15m setup found" in sent[0]
    assert bot.monitor_wakeup.is_set()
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
        assert bot.monitor_wakeup.is_set()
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
