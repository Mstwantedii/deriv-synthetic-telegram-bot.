import asyncio
import json
import math
import time

import pytest

import deriv_client
import strategy
from strategy import next_step
from backtest import (
    ExecutionModel, compare_symbol, exit_for_candle, fill_position, resample, simulate,
)
from validation import clean_candles, render_report, tag_regime, trade_stats, wilson_interval
from candle_store import CandleStore, sync_symbol
from deriv_client import DerivClient
from main import FALLBACK_MARKETS, SignalBot
from strategy import (
    CATEGORY_CONFLICT, CATEGORY_DATA_ERROR, CATEGORY_INSUFFICIENT, CATEGORY_RISK,
    CATEGORY_SETUP, Candle, StrategyConfig, analyze_mtf, find_swings,
)


def base_candles(count: int) -> list[Candle]:
    out = []
    for i in range(count):
        close = 100 + 0.02 * i + 0.6 * math.sin(i / 6)
        open_ = 100 + 0.02 * (i - 1) + 0.6 * math.sin((i - 1) / 6)
        out.append(Candle(i * 300, open_, max(open_, close) + 0.05, min(open_, close) - 0.05, close))
    return out


def bullish_scenario(count: int = 1412) -> list[Candle]:
    """Uptrend, then sweep of the recent low, BOS above the last swing high, FVG and a retest."""
    candles = base_candles(count)
    t = candles[-1].epoch + 300
    highs, _ = find_swings(candles[-150:], 3)
    high = highs[-1][1]
    low = min(c.low for c in candles[-20:])
    extra = []

    def add(o, h, lw, c):
        nonlocal t
        extra.append(Candle(t, o, h, lw, c))
        t += 300

    add(low + 0.1, low + 0.25, low - 0.3, low + 0.15)
    start, steps = low + 0.15, 6
    for i in range(steps):
        o = start + i * (high - 0.5 - start) / steps
        c = start + (i + 1) * (high - 0.5 - start) / steps
        add(o, c + 0.03, o - 0.03, c)
    add(high - 0.5, high - 0.2, high - 0.55, high - 0.3)
    add(high - 0.3, high + 0.9, high - 0.35, high + 0.8)
    add(high + 0.8, high + 1.0, high + 0.35, high + 0.9)
    add(high + 0.9, high + 0.95, high + 0.1, high + 0.4)
    add(high + 0.3, high + 0.65, high + 0.15, high + 0.6)
    return candles + extra


def mirror(candles: list[Candle]) -> list[Candle]:
    return [Candle(c.epoch, 400 - c.open, 400 - c.low, 400 - c.high, 400 - c.close) for c in candles]


def split(c5: list[Candle]) -> tuple[list[Candle], list[Candle]]:
    c15 = [c for c in resample(c5, 900) if c.epoch + 900 <= c5[-1].epoch + 300]
    return c5, c15


def test_bullish_and_bearish_setups_need_15m_bias_and_5m_trigger() -> None:
    buy = analyze_mtf("R_75", *split(bullish_scenario()))
    sell = analyze_mtf("R_75", *split(mirror(bullish_scenario())))

    assert (buy.state, buy.category, buy.bias) == ("BUY", CATEGORY_SETUP, "bullish")
    assert buy.signal.timeframe == "5m" and buy.signal.stop < buy.signal.entry < buy.signal.take_profit
    assert (sell.state, sell.bias) == ("SELL", "bearish")
    assert sell.signal.take_profit < sell.signal.entry < sell.signal.stop
    assert buy.score is not None and buy.score >= StrategyConfig().min_score


def test_wait_reports_awaiting_retest_and_threshold_gap() -> None:
    c5, c15 = split(bullish_scenario()[:-2])
    waiting = analyze_mtf("R_75", c5, c15)
    assert waiting.state == "WAIT"
    assert "retest" in waiting.reason_text()

    strict = StrategyConfig(min_score=99.0)
    low_score = analyze_mtf("R_75", *split(bullish_scenario()), strict)
    assert low_score.state == "WAIT" and "confluence" in low_score.reason_text()
    assert "missing:" in low_score.reason_text()


def test_no_trade_categories_are_distinguished(monkeypatch) -> None:
    short = analyze_mtf("R_75", base_candles(50), base_candles(50))
    assert short.category == CATEGORY_INSUFFICIENT and "50/300" in short.reason_text()

    flat = [Candle(i * 300, 100, 100, 100, 100) for i in range(1500)]
    assert analyze_mtf("R_75", *split(flat)).category == strategy.CATEGORY_INDICATOR

    monkeypatch.setattr(strategy, "htf_bias", lambda *_: ("conflict", "bearish", "bullish"))
    conflict = analyze_mtf("R_75", *split(bullish_scenario()))
    assert conflict.category == CATEGORY_CONFLICT and "bearish" in conflict.reason_text()

    monkeypatch.undo()
    risky = analyze_mtf("R_75", *split(bullish_scenario()), StrategyConfig(max_risk_atr=0.1))
    assert risky.category == CATEGORY_RISK and risky.signal is None


def test_symbol_specific_config_applies_overrides() -> None:
    assert strategy.config_for("JD75").stop_atr_buffer != strategy.config_for("R_75").stop_atr_buffer


def test_future_candles_do_not_change_earlier_decisions() -> None:
    c5 = bullish_scenario(1450) + base_candles(1)[:0]
    full = simulate("R_75", *split(c5), StrategyConfig(), 0, 1430)
    altered = c5[:1430] + [Candle(c.epoch, 50, 51, 49, 50) for c in c5[1430:]]
    same = simulate("R_75", *split(altered), StrategyConfig(), 0, 1430)
    assert full == same


def test_candle_store_dedupes_stores_only_completed_and_persists(tmp_path) -> None:
    path = tmp_path / "h.sqlite3"
    store = CandleStore(path)
    candles = [Candle(i * 300, 1, 2, 0.5, 1.5) for i in (0, 1, 2, 4)]
    assert store.upsert("R_50", 300, candles, now=4 * 300 + 299) == 3
    assert store.upsert("R_50", 300, candles, now=4 * 300 + 299) == 0
    assert store.upsert("R_50", 300, candles, now=4 * 300 + 300) == 1
    assert store.find_gaps("R_50", 300) == [(900, 900)]
    store.close()

    reopened = CandleStore(path)
    assert reopened.count("R_50", 300) == 4 and reopened.count("R_50", 900) == 0
    reopened.close()


class FakeHistoryClient:
    def __init__(self, candles: list[Candle], fail: bool = False):
        self.candles, self.fail, self.calls = candles, fail, []

    async def get_candles_history(self, symbol, granularity, count, since_epoch=None, end_epoch=None, **_):
        self.calls.append((granularity, count, since_epoch, end_epoch))
        if self.fail:
            raise RuntimeError("network down")
        pool = [c for c in self.candles if end_epoch is None or c.epoch <= end_epoch]
        return pool[-count:]


def test_sync_is_incremental_repairs_gaps_and_never_raises(tmp_path) -> None:
    store = CandleStore(tmp_path / "s.sqlite3")
    series = [Candle(i * 300, 1, 2, 0.5, 1.5) for i in range(100)]
    now = 100 * 300 + 10
    client = FakeHistoryClient(series)
    first = asyncio.run(sync_symbol(client, store, "R_50", 300, target=100, now=now))
    assert first["ok"] and store.count("R_50", 300) == 100

    store.db.execute("DELETE FROM candles WHERE epoch BETWEEN ? AND ?", (50 * 300, 52 * 300))
    store.db.commit()
    client.calls.clear()
    series.append(Candle(100 * 300, 1, 2, 0.5, 1.5))
    asyncio.run(sync_symbol(client, store, "R_50", 300, target=100, now=101 * 300 + 10))
    assert store.count("R_50", 300) == 101 and store.find_gaps("R_50", 300) == []
    assert client.calls[0][2] == 99 * 300  # tail request only asks for new candles

    failing = asyncio.run(sync_symbol(FakeHistoryClient([], fail=True), store, "R_50", 300, now=now))
    assert not failing["ok"] and "network down" in store.sync_status("R_50", 300)["last_error"]
    store.close()


class FakeSocket:
    def __init__(self, pages, drop_first=False):
        self.pages, self.sent, self.queue = pages, [], []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def send(self, raw):
        request = json.loads(raw)
        self.sent.append(request)
        end = request["end"]
        pool = [c for c in self.pages if end == "latest" or c["epoch"] <= end]
        page = pool[-request["count"]:]
        self.queue.append(json.dumps({"req_id": request["req_id"], "candles": page}))

    async def recv(self):
        return self.queue.pop(0)


def test_client_pages_backwards_with_ticks_history_candles(monkeypatch) -> None:
    raw = [
        {"epoch": i * 300, "open": 1, "high": 2, "low": 0.5, "close": 1.5} for i in range(2500)
    ]
    sockets = []

    async def connect(self):
        sockets.append(FakeSocket(raw))
        return sockets[-1]

    monkeypatch.setattr(DerivClient, "connect", connect)
    client = DerivClient("1089", lambda *_: None)
    candles = asyncio.run(client.get_candles_history("R_75", 300, 2000))

    assert len(candles) == 2000 and candles[-1].epoch == 2499 * 300
    assert [c.epoch for c in candles] == sorted({c.epoch for c in candles})
    sent = sockets[0].sent
    assert [r["count"] for r in sent] == [1000, 1000]
    assert sent[0]["ticks_history"] == "R_75" and sent[0]["style"] == "candles"
    assert sent[0]["granularity"] == 300 and sent[1]["end"] == 1500 * 300 - 1


def test_client_retries_then_reports_failure(monkeypatch) -> None:
    attempts = []

    async def connect(self):
        attempts.append(1)
        raise OSError("down")

    async def no_sleep(_):
        return None

    monkeypatch.setattr(DerivClient, "connect", connect)
    monkeypatch.setattr(deriv_client.asyncio, "sleep", no_sleep)
    with pytest.raises(RuntimeError, match="after 3 attempts"):
        asyncio.run(DerivClient("1089", lambda *_: None).get_candles_history("R_75", 300, 10))
    assert len(attempts) == 3


def test_bot_analysis_history_and_marketstatus_reports(tmp_path, monkeypatch) -> None:
    scenario = bullish_scenario()
    c5, c15 = split(scenario)
    monkeypatch.setattr(time, "time", lambda: scenario[-1].epoch + 300 + 20)
    bot = SignalBot(tmp_path / "bot.sqlite3")
    market = FALLBACK_MARKETS[1].copy()

    class Client(FakeHistoryClient):
        async def get_latest_price(self, symbol):
            return 105.6

    async def history(symbol, granularity, count, **kwargs):
        return await FakeHistoryClient.get_candles_history(
            Client(c5 if granularity == 300 else resample(c5, 900)), symbol, granularity, count, **kwargs
        )

    bot.client.get_candles_history = history
    bot.client.get_latest_price = Client([]).get_latest_price

    signal, reason, error = asyncio.run(bot.get_setup(market))
    assert not error and signal is not None and signal.direction == "buy"

    history_text = bot.history_report([market])
    assert "5m: 1" in history_text or "5m: 2" in history_text
    assert "gaps 0" in history_text and "synced" in history_text

    status = asyncio.run(bot.market_status_report([market]))
    for expected in ("Price: 105.60 (live)", "15m bias: bullish", "BUY", "confluence", "Why:"):
        assert expected in status
    bot.db.close()
    bot.store.close()


def test_bot_reports_data_failure_not_no_trade(tmp_path) -> None:
    bot = SignalBot(tmp_path / "fail.sqlite3")

    async def down(*_args, **_kwargs):
        raise RuntimeError("socket closed")

    bot.client.get_candles_history = down
    analysis, error = asyncio.run(bot.get_analysis(FALLBACK_MARKETS[0].copy()))
    assert analysis.category == CATEGORY_DATA_ERROR and "socket closed" in error
    bot.db.close()
    bot.store.close()


def test_default_engine_never_calls_ema_and_scores_price_action_components(monkeypatch) -> None:
    def forbidden(*_args, **_kwargs):
        raise AssertionError("EMA must not be used by the default engine")

    monkeypatch.setattr(strategy, "ema", forbidden)
    result = analyze_mtf("R_75", *split(bullish_scenario()))

    assert result.state == "BUY"
    assert result.components["displacement"] and "ema" not in result.components
    assert "premium_discount" in result.components


def test_legacy_engine_remains_available_for_comparison() -> None:
    legacy = analyze_mtf("R_75", *split(bullish_scenario()), StrategyConfig(legacy_ema=True))
    assert "ema" in legacy.components and "displacement" not in legacy.components


def test_broken_15m_structure_is_reported_as_conflict_not_traded() -> None:
    c5, c15 = split(bullish_scenario())
    last = c15[-1]
    broken = c15[:-1] + [Candle(last.epoch, last.open, last.high, 50, 50)]
    bias, structure, detail = strategy.htf_bias(broken, StrategyConfig())
    assert (bias, structure) == ("conflict", "bullish") and "swing low" in detail


def test_entry_is_filled_at_next_candle_open_never_on_signal_candle() -> None:
    c5, c15 = split(bullish_scenario())
    pending = {"direction": "buy", "stop": 100.0, "take_profit": 106.0, "signal_epoch": 0}
    nxt = Candle(300, 102.0, 107.0, 101.0, 106.5)
    position = fill_position(pending, nxt, ExecutionModel(0.0))
    assert position["entry"] == 102.0 and position["entry_epoch"] == 300

    sim = simulate("R_75", c5, c15, StrategyConfig())
    assert sim["open_at_end"] and not sim["trades"]  # signal on the final candle: no later candle to fill on


def test_spread_hurts_both_sides_and_stop_wins_same_candle_ties() -> None:
    model = ExecutionModel(spread_bps=100)  # 1% full spread
    buy = fill_position({"direction": "buy", "stop": 90.0, "take_profit": 130.0}, Candle(0, 100, 101, 99, 100), model)
    sell = fill_position({"direction": "sell", "stop": 110.0, "take_profit": 70.0}, Candle(0, 100, 101, 99, 100), model)
    assert buy["entry"] > 100 > sell["entry"]

    both = {"direction": "buy", "entry": 100.0, "stop": 99.0, "take_profit": 102.0}
    assert exit_for_candle(both, Candle(0, 100, 103, 98, 100))["realized_r"] == -1
    target = {"direction": "buy", "entry": 100.0, "stop": 99.0, "take_profit": 102.0}
    assert exit_for_candle(target, Candle(0, 100, 102.5, 99.5, 102), 0.0)["realized_r"] == 2
    assert exit_for_candle(target, Candle(0, 100, 102.05, 99.5, 102), 0.1) is None  # bid never reached target


def test_invalid_stops_and_targets_are_rejected_not_traded() -> None:
    inverted_stop = {"direction": "buy", "stop": 105.0, "take_profit": 110.0}
    assert fill_position(inverted_stop, Candle(0, 100, 101, 99, 100), ExecutionModel()) is None
    zero_reward = {"direction": "sell", "stop": 105.0, "take_profit": 100.0}
    assert fill_position(zero_reward, Candle(0, 100, 101, 99, 100), ExecutionModel()) is None


def test_duplicate_and_missing_candles_are_cleaned_and_reported() -> None:
    candles = [Candle(i * 300, 1, 2, 0.5, 1.5) for i in (0, 1, 2, 5, 6)]
    candles += [Candle(300, 1, 2, 0.5, 1.8), Candle(9000, float("nan"), 2, 0.5, 1)]
    clean, report = clean_candles(candles, 300)
    assert [c.epoch for c in clean] == [0, 300, 600, 1500, 1800]
    assert report["duplicates_removed"] == 1 and report["invalid_removed"] == 1
    assert report["gap_count"] == 1 and report["missing_candles"] == 2
    assert next(c for c in clean if c.epoch == 300).close == 1.8  # last duplicate wins


def test_simulation_refuses_to_trade_across_missing_candles() -> None:
    scenario = bullish_scenario()
    gapped = scenario[:-5] + [Candle(c.epoch + 300, c.open, c.high, c.low, c.close) for c in scenario[-5:]]
    c15 = [c for c in resample(scenario, 900) if c.epoch + 900 <= gapped[-1].epoch + 300]
    sim = simulate("R_75", gapped, c15, StrategyConfig())
    assert sim["skipped"].get("gap_in_recent_window", 0) > 0
    assert not sim["trades"] and not sim["open_at_end"]


def test_compare_symbol_uses_identical_data_and_labels_backtest() -> None:
    c5, c15 = split(bullish_scenario())
    c5 = c5 + c5[-3:]  # duplicate timestamps must not change the dataset both engines see
    both = compare_symbol("R_75", c5, c15, spread_bps=2.0)
    assert both["result_type"] == "backtest" and "NOT live" in both["disclaimer"]
    assert set(both["engines"]) == {"legacy_ema", "ema_free", "ema_free_no_inverse"}
    assert both["dataset"]["5m"]["duplicates_removed"] == 3
    seen = {engine["segments"]["train"]["candles"] + engine["segments"]["validation"]["candles"]
            + engine["segments"]["out_of_sample"]["candles"] for engine in both["engines"].values()}
    assert seen == {both["dataset"]["5m"]["usable"]}


def test_insufficient_history_is_reported_instead_of_a_result() -> None:
    c5, c15 = split(base_candles(200))
    result = compare_symbol("R_75", c5, c15)
    assert "insufficient history" in result["error"] and "engines" not in result


def test_small_samples_are_flagged_and_never_called_reliable() -> None:
    trades = [{"realized_r": 3.0, "planned_rr": 3.0}] * 5 + [{"realized_r": -1.0, "planned_rr": 3.0}]
    stats = trade_stats(trades)
    assert not stats["sample_ok"] and "INSUFFICIENT SAMPLE" in stats["sample_note"]
    low, high = wilson_interval(5, 6)
    assert low < 50 < 100 and high <= 100  # a 5/6 record is statistically very uncertain
    assert trade_stats([{"realized_r": 1.0, "planned_rr": 3.0}] * 40)["sample_ok"]


def test_regime_tags_use_only_data_up_to_the_signal_candle() -> None:
    candles = base_candles(900)
    altered = candles[:600] + [Candle(c.epoch, 1, 2, 0.5, 1) for c in candles[600:]]
    assert tag_regime(candles, 599) == tag_regime(altered, 599)
    assert set(tag_regime(candles, 599)) == {"trend", "volatility"}


def test_inverse_key_level_is_detected_after_resistance_flips_to_support() -> None:
    cfg = StrategyConfig()
    swing = [Candle(i * 900, 100, 100.2, 99.8, 100) for i in range(30)]
    swing[10] = Candle(10 * 900, 100, 105, 99.8, 100)           # swing high 105
    flipped = swing[:15] + [Candle(i * 900, 106, 106.3, 105.5, 106) for i in range(15, 30)]
    assert 105 in strategy.inverse_levels(flipped, cfg, "buy")
    failed = flipped[:25] + [Candle(25 * 900, 106, 106.3, 103, 104)] + flipped[26:]
    assert 105 not in strategy.inverse_levels(failed, cfg, "buy")  # closed back below: not a held flip
    assert 105 not in strategy.inverse_levels(flipped, cfg, "sell")


def test_conflicting_structure_blocks_a_trade_without_mocks() -> None:
    c5, c15 = split(bullish_scenario())
    last = c15[-1]
    broken = c15[:-1] + [Candle(last.epoch, last.open, last.high, 50, 50)]
    result = analyze_mtf("R_75", c5, broken)
    assert result.category == CATEGORY_CONFLICT and result.signal is None


def test_report_marks_backtest_and_low_samples_per_symbol() -> None:
    c5, c15 = split(bullish_scenario())
    results = [compare_symbol("R_75", c5, c15, spread_bps=s) for s in (0.0, 2.0)]
    meta = {"engines": ["legacy_ema", "ema_free", "ema_free_no_inverse"], "spread_bps": [0.0, 2.0], "fixed_min_score": None}
    report = render_report(results, meta)
    assert "BACKTEST — historical simulation only" in report
    assert "## R_75 — spread 0.0 bps" in report and "## R_75 — spread 2.0 bps" in report
    assert "LOW SAMPLE" in report and "Pooled hold-out summary (secondary" in report


def test_core_setup_qualifies_without_every_component_and_is_graded() -> None:
    buy = analyze_mtf("R_75", *split(bullish_scenario()))
    assert buy.state == "BUY" and buy.grade in {"B", "A", "A+"}
    assert not all(buy.components.values())  # a trade does not need every condition
    assert f"grade {buy.grade}" in buy.signal.reason


def test_precision_gates_reject_unconfirmed_setups_and_missing_rejection() -> None:
    c5, c15 = split(bullish_scenario())
    impossible = analyze_mtf("R_75", c5, c15, StrategyConfig(min_confirmations=99))
    assert impossible.state == "WAIT" and "required confirmations" in impossible.reason_text()

    last = c5[-1]
    bearish_close = c5[:-1] + [Candle(last.epoch, last.close, last.high, last.low, last.close - 0.0001)]
    result = analyze_mtf("R_75", bearish_close, split(bearish_close)[1])
    assert result.state == "WAIT" and "rejection" in result.reason_text()


def test_signal_and_wait_messages_break_the_setup_down() -> None:
    import main
    market = {"display_name": "Volatility 75 Index", "symbol": "R_75", "alias": "v75", "pip": 0.01}
    buy = analyze_mtf("R_75", *split(bullish_scenario()))
    text = main.format_signal(buy.signal, market)
    assert text.startswith("🟢 BUY SIGNAL") and "Technical analysis" in text
    assert "15M: Bullish structure" in text and "Stop loss:" in text and "Take profit:" in text
    assert "EMA" not in text and "Setup quality: Grade" in text

    waiting = analyze_mtf("R_75", *split(bullish_scenario()[:-2]))
    wait_text = main.format_wait(waiting, market)
    assert wait_text.startswith("⏳ WAIT") and "Checklist:" in wait_text and "✅ 15M bias" in wait_text
    assert "Next: Structure broke; waiting for price to return" in wait_text

    conflict = analyze_mtf("R_75", *split(bullish_scenario())[:1], [])
    assert "Wait for" in next_step(conflict) or "Data" in next_step(conflict)
