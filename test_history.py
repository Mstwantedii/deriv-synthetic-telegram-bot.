import asyncio
import json
import math
import time

import pytest

import deriv_client
import strategy
from backtest import backtest_symbol, compare_engines, exit_for_candle, resample, simulate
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


def test_backtest_has_no_same_candle_lookahead_and_chronological_split() -> None:
    long = bullish_scenario()
    c5, c15 = split(long)
    sim = simulate("R_75", c5, c15, StrategyConfig())
    assert sim["open_at_end"] and not sim["trades"]  # signal on the last candle: no exit candle exists yet

    result = backtest_symbol("R_75", c5, c15)
    assert result["train"]["candles"] + result["validation"]["candles"] + result["out_of_sample"]["candles"] == len(c5)
    assert exit_for_candle(
        {"direction": "buy", "entry": 100, "stop": 99, "take_profit": 103}, Candle(0, 100, 104, 100, 103)
    )["realized_r"] == 3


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


def test_compare_engines_uses_identical_dataset() -> None:
    c5, c15 = split(bullish_scenario())
    both = compare_engines("R_75", c5, c15)
    assert both["legacy_ema"]["engine"] == "legacy_ema" and both["ema_free"]["engine"] == "ema_free"
    assert both["legacy_ema"]["candles_5m"] == both["ema_free"]["candles_5m"] == len(c5)
