import asyncio
import logging
import math
import os
import re
import sqlite3
import time
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
from pathlib import Path

import aiohttp
from dotenv import load_dotenv

from candle_store import GRANULARITIES, TARGET_CANDLES, CandleStore, sync_symbol
from deriv_client import DerivClient, is_valid_app_id
from performance import summarize_r
from strategy import (
    CATEGORY_DATA_ERROR, CATEGORY_INSUFFICIENT, Analysis, Candle, Signal,
    analyze_mtf, config_for, next_step,
)

log = logging.getLogger("bot")


load_dotenv(override=True)

DEFAULT_APP_ID = "1089"
CONFIGURED_APP_ID = os.getenv("DERIV_APP_ID", "").strip()
APP_ID = CONFIGURED_APP_ID if is_valid_app_id(CONFIGURED_APP_ID) else DEFAULT_APP_ID
APP_ID_CONFIG_WARNING = bool(CONFIGURED_APP_ID and not is_valid_app_id(CONFIGURED_APP_ID))
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
DATABASE_PATH = Path(os.getenv("RESULTS_DATABASE", "trade-results.sqlite3"))
HISTORY_DATABASE_PATH = Path(os.getenv("HISTORY_DATABASE", "candle-history.sqlite3"))
MONITOR_INTERVAL_SECONDS = max(60, int(os.getenv("MONITOR_INTERVAL_SECONDS", "60")))

ALLOWED_ALIASES = {
    "v50", "v75",
    "v50s", "v75s",
    "jump50", "jump75",
}
FALLBACK_MARKETS = [
    {"alias": "v50", "symbol": "R_50", "display_name": "Volatility 50 Index", "pip": 0.01},
    {"alias": "v75", "symbol": "R_75", "display_name": "Volatility 75 Index", "pip": 0.01},
    {"alias": "v50s", "symbol": "1HZ50V", "display_name": "Volatility 50 (1s) Index", "pip": 0.01},
    {"alias": "v75s", "symbol": "1HZ75V", "display_name": "Volatility 75 (1s) Index", "pip": 0.01},
    {"alias": "jump50", "symbol": "JD50", "display_name": "Jump 50 Index", "pip": 0.01},
    {"alias": "jump75", "symbol": "JD75", "display_name": "Jump 75 Index", "pip": 0.01},
]
SCAN_ALL_KEY = "scan:all"


def app_id_configuration_message() -> str:
    if APP_ID_CONFIG_WARNING:
        return (
            "DERIV_APP_ID has an invalid format; the public market-data endpoint does not use it. "
            "Do not put an account API token here."
        )
    return "The public Deriv market-data endpoint does not use DERIV_APP_ID."


def normalize(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def market_alias(display_name: str) -> str | None:
    name = display_name.lower()
    if "volatility" in name:
        match = re.search(r"volatility\s*(\d+)", name)
        if not match:
            return None
        index = match.group(1)
        is_one_second = bool(re.search(r"\(1s\)|1\s*second|1\s*sec", name))
        alias = f"v{index}{'s' if is_one_second else ''}"
        return alias if alias in ALLOWED_ALIASES else None
    if "jump" in name:
        match = re.search(r"jump\s*(\d+)", name)
        alias = f"jump{match.group(1)}" if match else ""
        return alias if alias in ALLOWED_ALIASES else None
    return None


def market_decimals(market: dict) -> int:
    pip = market.get("pip")
    if pip is None:
        return 5
    value = f"{float(pip):.12f}".rstrip("0").rstrip(".")
    return len(value.split(".", 1)[1]) if "." in value else 0


def format_price(value: float, market: dict) -> str:
    return f"{value:.{market_decimals(market)}f}"


def history_error(
    candles: list[Candle],
    interval: int,
    minimum: int,
    now: float,
) -> str | None:
    if len(candles) < minimum:
        return f"only {len(candles)} completed candles; need {minimum}"
    for candle in candles:
        values = (candle.open, candle.high, candle.low, candle.close)
        if not all(math.isfinite(value) for value in values):
            return "non-finite candle price"
        if candle.high < max(candle.open, candle.close) or candle.low > min(candle.open, candle.close):
            return "invalid candle OHLC values"
    if any(right.epoch <= left.epoch for left, right in zip(candles, candles[1:])):
        return "candle timestamps are unordered or duplicated"
    recent = candles[-20:]
    if any(
        right.epoch - left.epoch > interval * 1.5
        for left, right in zip(recent, recent[1:])
    ):
        return "gap in recent candle history"
    last_closed_at = candles[-1].epoch + interval
    if last_closed_at > now:
        return "latest candle is not complete"
    if now - last_closed_at > interval * 2:
        return "latest completed candle is stale"
    return None


def snap_signal_to_market(signal: Signal, market: dict) -> Signal:
    quantum = Decimal(1).scaleb(-market_decimals(market))
    entry = Decimal(str(signal.entry)).quantize(quantum, rounding=ROUND_HALF_UP)
    if signal.direction == "buy":
        stop = Decimal(str(signal.stop)).quantize(quantum, rounding=ROUND_FLOOR)
        risk = entry - stop
        target = (entry + 3 * risk).quantize(quantum, rounding=ROUND_CEILING)
    else:
        stop = Decimal(str(signal.stop)).quantize(quantum, rounding=ROUND_CEILING)
        risk = stop - entry
        target = (entry - 3 * risk).quantize(quantum, rounding=ROUND_FLOOR)
    if risk <= 0:
        raise ValueError("Rounded stop must remain beyond the entry price.")
    return replace(signal, entry=float(entry), stop=float(stop), take_profit=float(target))


def make_keyboard(rows: list[list[tuple[str, str]]]) -> dict:
    return {"inline_keyboard": [
        [{"text": label, "callback_data": data} for label, data in row]
        for row in rows
    ]}


def market_keyboard(markets: list[dict], action: str) -> dict:
    buttons = [
        (f"{market['alias']} · {market['display_name']}", f"{action}:{market['alias']}")
        for market in markets
    ]
    rows = [buttons[index:index + 2] for index in range(0, len(buttons), 2)]
    if action == "scan":
        rows.append([("Scan all allowed markets", SCAN_ALL_KEY)])
    return make_keyboard(rows)


def signal_keyboard(markets: list[dict]) -> dict | None:
    if not markets:
        return None
    rows = [
        [(f"Run setup: {market['alias']}", f"setup:{market['alias']}")]
        for market in markets[:8]
    ]
    rows.append([("Choose a pair for setup", "setup:choose")])
    return make_keyboard(rows)


def format_signal(signal: Signal, market: dict) -> str:
    if signal.trigger_epoch > 0:
        interval = 300 if signal.timeframe == "5m" else 900
        confirmed_at = datetime.fromtimestamp(signal.trigger_epoch + interval, timezone.utc)
        confirmation = f"{confirmed_at:%Y-%m-%d %H:%M UTC}"
    else:
        confirmation = "unavailable"
    buy = signal.direction == "buy"
    side = "Bullish" if buy else "Bearish"
    c = signal.components
    bullets = [f"15M: {side} structure"]
    if c.get("sweep"):
        bullets.append("5M: Liquidity sweep detected")
    kind = "CHoCH" if "CHoCH" in signal.setup else "BOS"
    bullets.append(f"5M: {side} {kind}")
    if c.get("displacement"):
        bullets.append("5M: Displacement (strong impulse candle)")
    zone = "Fair Value Gap" if "FVG" in signal.setup else "Order Block"
    bullets.append(f"5M: {zone} retest with rejection candle")
    if c.get("premium_discount"):
        bullets.append(f"15M: Price in {'discount' if buy else 'premium'} zone")
    if c.get("htf_zone"):
        bullets.append(f"15M: At {'demand' if buy else 'supply'} zone / swing level")
    if c.get("inverse_level"):
        bullets.append("15M: Inverse key level (flipped S/R) agrees with the entry")
    if c.get("breakout_retest"):
        bullets.append("5M: Breakout and retest")
    if c.get("candlestick"):
        bullets.append(f"5M: Candlestick confirmation ({signal.pattern})" if signal.pattern else "5M: Candlestick confirmation")
    if c.get("rsi"):
        bullets.append("RSI: Minor supporting confirmation")
    quality = (
        f"Grade {signal.grade} ({signal.score:.0f}/100 weighted confluence)"
        if signal.score is not None else "unavailable"
    )
    return (
        f"{'🟢' if buy else '🔴'} {signal.direction.upper()} SIGNAL\n"
        f"Instrument: {market['display_name']}\n"
        f"Entry timeframe: {'5' if signal.timeframe == '5m' else '15'} Minute (15 Minute bias)\n"
        f"Market bias: {side}\n"
        "\nTechnical analysis\n"
        + "\n".join(f"  • {b}" for b in bullets)
        + f"\n\nSetup quality: {quality}\n"
        f"Entry: {format_price(signal.entry, market)} (zone retest reference)\n"
        f"Stop loss: {format_price(signal.stop, market)}\n"
        f"Take profit: {format_price(signal.take_profit, market)} (3R)\n"
        f"Structure-break candle closed: {confirmation}\n"
        "\nThe reference may no longer be available. Check the current bid/ask, spread and "
        "broker price precision; "
        "a different fill changes the risk/reward. Setups are not guarantees; no trade was placed."
    )


CHECKLIST = (
    ("htf_bias", "15M bias"), ("structure_break", "5M BOS/CHoCH"), ("zone_retest", "FVG/OB retest"),
    ("sweep", "Liquidity sweep"), ("displacement", "Displacement"), ("premium_discount", "Premium/discount"),
    ("htf_zone", "15M zone"), ("candlestick", "Candlestick"), ("inverse_level", "Inverse level"),
)


def format_wait(analysis, market: dict) -> str:
    bias = {"bullish": "Bullish", "bearish": "Bearish"}.get(analysis.bias, analysis.bias.capitalize())
    lines = [f"⏳ WAIT — {market['display_name']}", f"15M bias: {bias}"]
    if analysis.components:
        marks = [
            f"{'✅' if analysis.components.get(key) else '❌'} {label}"
            for key, label in CHECKLIST if key in analysis.components
        ]
        lines.append("Checklist: " + "  ".join(marks))
        lines.append(f"Confluence so far: {analysis.score:.0f}/100" if analysis.score is not None else "")
    lines.append(f"Why not now: {analysis.reason_text()}")
    lines.append(f"Next: {next_step(analysis)}")
    lines.append("No entry is recommended.")
    return "\n".join(line for line in lines if line)


class SignalBot:
    def __init__(self, database_path: str | Path | None = None) -> None:
        self.client = DerivClient(APP_ID, lambda *_: None)
        history_path = (
            Path(database_path).with_suffix(".history.sqlite3")
            if database_path else HISTORY_DATABASE_PATH
        )
        self.store = CandleStore(history_path)
        self.analyses: dict[str, tuple[Analysis, float]] = {}
        self.data_semaphore = asyncio.Semaphore(4)
        self.update_tasks: set[asyncio.Task] = set()
        self.monitor_wakeup = asyncio.Event()
        self.pending_monitor_notices: set[int] = set()
        self.market_catalog: list[dict] | None = None
        self.market_catalog_is_fallback = False
        self.market_catalog_error: str | None = None
        self.db = sqlite3.connect(database_path or DATABASE_PATH)
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS setups (
                id INTEGER PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                alias TEXT NOT NULL,
                display_name TEXT NOT NULL,
                direction TEXT NOT NULL,
                entry REAL NOT NULL,
                stop REAL NOT NULL,
                target REAL NOT NULL,
                created_at INTEGER NOT NULL,
                outcome TEXT,
                realized_r REAL,
                trigger_epoch INTEGER NOT NULL DEFAULT 0,
                result_source TEXT NOT NULL DEFAULT 'declared_hit'
            )
        """)
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS monitors (
                chat_id INTEGER PRIMARY KEY,
                enabled INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
        """)
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS monitor_notices (
                chat_id INTEGER PRIMARY KEY,
                error_signature TEXT NOT NULL,
                notified_at INTEGER NOT NULL
            )
        """)
        columns = {
            row[1] for row in self.db.execute("PRAGMA table_info(setups)").fetchall()
        }
        if "trigger_epoch" not in columns:
            self.db.execute(
                "ALTER TABLE setups ADD COLUMN trigger_epoch INTEGER NOT NULL DEFAULT 0"
            )
        if "result_source" not in columns:
            self.db.execute(
                "ALTER TABLE setups ADD COLUMN result_source TEXT NOT NULL DEFAULT 'declared_hit'"
            )
        self.db.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS unique_setup_trigger
            ON setups (chat_id, alias, direction, trigger_epoch)
            WHERE trigger_epoch > 0
        """)
        self.db.commit()

    async def send_message(
        self,
        session: aiohttp.ClientSession,
        chat_id: int,
        text: str,
        reply_markup: dict | None = None,
    ) -> None:
        payload = {"chat_id": chat_id, "text": text}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        await self.telegram_request(session, "sendMessage", payload)

    async def telegram_request(
        self,
        session: aiohttp.ClientSession,
        method: str,
        payload: dict,
    ) -> dict:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
        try:
            async with session.post(url, json=payload) as response:
                data = await response.json()
                if response.status >= 400 or not data.get("ok"):
                    description = data.get("description", "request failed")
                    raise RuntimeError(f"Telegram {method} failed (HTTP {response.status}): {description}")
                return data
        except aiohttp.ClientError as exc:
            raise RuntimeError(f"Telegram {method} network error: {type(exc).__name__}") from None

    async def load_markets(self, refresh: bool = False) -> list[dict]:
        if self.market_catalog is not None and not refresh:
            return self.market_catalog
        # Keep command menus independent from Deriv's optional active-symbol endpoint.
        # Candle requests below still validate availability before any setup is issued.
        self.market_catalog = [market.copy() for market in FALLBACK_MARKETS]
        self.market_catalog_is_fallback = True
        self.market_catalog_error = "Using configured supported-pair mappings"
        return self.market_catalog

    async def resolve_market(self, value: str) -> dict | None:
        key = normalize(value)
        if key not in ALLOWED_ALIASES:
            return None
        for market in await self.load_markets():
            if key in {
                normalize(market["alias"]),
                normalize(market["display_name"]),
                normalize(market["symbol"]),
            }:
                return market
        return None

    async def get_analysis(self, market: dict) -> tuple[Analysis, str]:
        """Sync stored history, then analyze. Returns (analysis, data_error)."""
        symbol = market["symbol"]
        cfg = config_for(symbol)
        async with self.data_semaphore:
            syncs = {
                granularity: await sync_symbol(self.client, self.store, symbol, granularity)
                for granularity in GRANULARITIES
            }
        now = time.time()
        c5 = self.store.load(symbol, 300, TARGET_CANDLES)
        c15 = self.store.load(symbol, 900, TARGET_CANDLES)
        failed = [f"{g // 60}m: {r['error']}" for g, r in syncs.items() if not r["ok"]]
        analysis = Analysis(symbol)
        error = ""
        short = len(c5) < cfg.min_candles_5m or len(c15) < cfg.min_candles_15m
        stale = None if short else (
            history_error(c5, 300, cfg.min_candles_5m, now)
            or history_error(c15, 900, cfg.min_candles_15m, now)
        )
        if failed and (short or stale):
            error = "Deriv history request failed (" + "; ".join(failed) + ")"
        elif stale:
            error = f"Unreliable candle data: {stale}"
        if error:
            analysis.category = CATEGORY_DATA_ERROR
            analysis.reasons.append(error)
        else:
            c15 = [c for c in c15 if c.epoch + 900 <= c5[-1].epoch + 300] if c5 else c15
            analysis = analyze_mtf(symbol, c5, c15)
        self.analyses[symbol] = (analysis, now)
        log.info(
            "%s -> %s [%s] score=%s bias=%s 5m=%d 15m=%d: %s",
            symbol, analysis.state, analysis.category,
            "n/a" if analysis.score is None else f"{analysis.score:.0f}",
            analysis.bias, len(c5), len(c15), analysis.reason_text(),
        )
        return analysis, error

    async def get_setup(self, market: dict) -> tuple[Signal | None, str, str]:
        analysis, error = await self.get_analysis(market)
        if error:
            return None, "", error
        reason = analysis.reason_text()
        if analysis.category == CATEGORY_INSUFFICIENT:
            return None, "", reason
        return analysis.signal, reason if analysis.signal is None else "", ""

    async def discover_markets(self) -> bool:
        """Replace the fallback catalog with Deriv's active synthetic symbols when available."""
        try:
            symbols = await self.client.get_active_symbols()
        except Exception as exc:
            log.warning("active_symbols unavailable, keeping configured markets: %s", exc)
            return False
        found = []
        for item in symbols:
            alias = market_alias(item.get("display_name", ""))
            if not alias or item.get("is_trading_suspended") or "synthetic" not in str(item.get("market", "synthetic")):
                continue
            found.append({
                "alias": alias, "symbol": item["symbol"],
                "display_name": item["display_name"], "pip": item.get("pip", 0.01),
            })
        if not found:
            log.warning("active_symbols returned none of the allowed synthetic markets")
            return False
        self.market_catalog = sorted(found, key=lambda m: m["alias"])
        self.market_catalog_is_fallback = False
        self.market_catalog_error = None
        return True

    async def prefetch_history(self) -> None:
        await self.discover_markets()
        for market in await self.load_markets():
            for granularity in GRANULARITIES:
                result = await sync_symbol(self.client, self.store, market["symbol"], granularity)
                log.info("history %s/%ss: %s", market["symbol"], granularity, result)

    def history_report(self, markets: list[dict]) -> str:
        lines = ["Historical candle store (completed candles):"]
        for market in markets:
            parts = []
            for granularity in GRANULARITIES:
                symbol = market["symbol"]
                count = self.store.count(symbol, granularity)
                bounds = self.store.bounds(symbol, granularity)
                gaps = len(self.store.find_gaps(symbol, granularity)) if count else 0
                status = self.store.sync_status(symbol, granularity)
                span = (
                    f"{datetime.fromtimestamp(bounds[0], timezone.utc):%m-%d %H:%M} → "
                    f"{datetime.fromtimestamp(bounds[1], timezone.utc):%m-%d %H:%M}"
                    if bounds else "no data"
                )
                if status["last_error"]:
                    sync = "last sync FAILED: " + status["last_error"][:80]
                elif status["last_success"]:
                    sync = f"synced {datetime.fromtimestamp(status['last_success'], timezone.utc):%H:%M} UTC"
                else:
                    sync = "never synced"
                parts.append(f"  {granularity // 60}m: {count}/{TARGET_CANDLES}, gaps {gaps}, {span}, {sync}")
            lines.append(f"{market['alias']} ({market['symbol']})\n" + "\n".join(parts))
        return "\n".join(lines)

    async def market_status_report(self, markets: list[dict]) -> str:
        async def one(market: dict) -> str:
            analysis, error = await self.get_analysis(market)
            symbol = market["symbol"]
            c5_count = self.store.count(symbol, 300)
            c15_count = self.store.count(symbol, 900)
            last5 = self.store.bounds(symbol, 300)
            try:
                price = await self.client.get_latest_price(symbol)
                price_text = f"{format_price(price, market)} (live)"
            except Exception:
                closes = self.store.load(symbol, 300, 1)
                price_text = (
                    f"{format_price(closes[-1].close, market)} (last completed 5m close)"
                    if closes else "unavailable"
                )
            last_text = (
                f"{datetime.fromtimestamp(last5[1], timezone.utc):%Y-%m-%d %H:%M} UTC" if last5 else "none"
            )
            score = "n/a" if analysis.score is None else f"{analysis.score:.0f}/100"
            return (
                f"{market['alias']} ({symbol}) — {analysis.state}\n"
                f"  Price: {price_text}; last 5m candle: {last_text}\n"
                f"  Candles: {c5_count} x 5m, {c15_count} x 15m\n"
                f"  15m bias: {analysis.bias} (structure {analysis.structure})\n"
                f"  5m setup: {analysis.setup}; confluence {score}\n"
                f"  Data: {'ERROR' if error else 'OK'}; {analysis.category}\n"
                f"  Why: {analysis.reason_text()[:260]}\n"
                f"  Next: {next_step(analysis)}"
            )

        blocks = await asyncio.gather(*(one(market) for market in markets))
        return "Market status:\n\n" + "\n\n".join(blocks)

    def save_setup(self, chat_id: int, market: dict, signal: Signal) -> tuple[int, bool]:
        if signal.trigger_epoch > 0:
            existing = self.db.execute(
                """SELECT id FROM setups
                   WHERE chat_id = ? AND alias = ? AND direction = ? AND trigger_epoch = ?""",
                (chat_id, market["alias"], signal.direction, signal.trigger_epoch),
            ).fetchone()
            if existing:
                return int(existing[0]), False
        cursor = self.db.execute(
            """INSERT INTO setups
               (chat_id, alias, display_name, direction, entry, stop, target, created_at, trigger_epoch)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                chat_id,
                market["alias"],
                market["display_name"],
                signal.direction,
                signal.entry,
                signal.stop,
                signal.take_profit,
                int(time.time()),
                signal.trigger_epoch,
            ),
        )
        self.db.commit()
        return int(cursor.lastrowid), True

    def set_monitoring(self, chat_id: int, enabled: bool) -> None:
        self.db.execute(
            """INSERT INTO monitors (chat_id, enabled, updated_at) VALUES (?, ?, ?)
               ON CONFLICT(chat_id) DO UPDATE SET enabled = excluded.enabled,
               updated_at = excluded.updated_at""",
            (chat_id, int(enabled), int(time.time())),
        )
        self.db.commit()
        if enabled:
            self.pending_monitor_notices.add(chat_id)
            self.monitor_wakeup.set()
        else:
            self.pending_monitor_notices.discard(chat_id)

    def monitoring_enabled(self, chat_id: int) -> bool:
        row = self.db.execute(
            "SELECT enabled FROM monitors WHERE chat_id = ?", (chat_id,)
        ).fetchone()
        return bool(row and row[0])

    def enabled_monitors(self) -> list[int]:
        return [
            row[0] for row in self.db.execute(
                "SELECT chat_id FROM monitors WHERE enabled = 1"
            ).fetchall()
        ]

    def should_notify_monitor_error(self, chat_id: int, signature: str) -> bool:
        now = int(time.time())
        row = self.db.execute(
            "SELECT error_signature, notified_at FROM monitor_notices WHERE chat_id = ?",
            (chat_id,),
        ).fetchone()
        if row and row[0] == signature and now - row[1] < 6 * 60 * 60:
            return False
        self.db.execute(
            """INSERT INTO monitor_notices (chat_id, error_signature, notified_at)
               VALUES (?, ?, ?)
               ON CONFLICT(chat_id) DO UPDATE SET error_signature = excluded.error_signature,
               notified_at = excluded.notified_at""",
            (chat_id, signature, now),
        )
        self.db.commit()
        return True

    def clear_monitor_error(self, chat_id: int) -> None:
        self.db.execute("DELETE FROM monitor_notices WHERE chat_id = ?", (chat_id,))
        self.db.commit()

    def monitoring_keyboard(self, enabled: bool) -> dict:
        label = "🟢 Monitoring ON — turn off" if enabled else "⚪ Monitoring OFF — turn on"
        callback = "monitor:off" if enabled else "monitor:on"
        return make_keyboard([[(label, callback)]])

    async def show_monitor_status(
        self,
        session: aiohttp.ClientSession,
        chat_id: int,
    ) -> None:
        enabled = self.monitoring_enabled(chat_id)
        try:
            candles = await self.client.get_candles(FALLBACK_MARKETS[0]["symbol"], 900, 2)
            if not candles:
                feed_status = "Deriv feed: connected, but returned no candles."
            else:
                feed_status = (
                    f"Deriv feed: connected; latest returned 15m close "
                    f"{format_price(candles[-1].close, FALLBACK_MARKETS[0])}."
                )
        except Exception as exc:
            feed_status = f"Deriv feed: unavailable ({exc})."
        await self.send_message(
            session,
            chat_id,
            f"Monitoring: {'ON' if enabled else 'OFF'}.\n"
            f"Automatic scan interval: {MONITOR_INTERVAL_SECONDS // 60} minute(s).\n"
            f"{app_id_configuration_message()}\n"
            f"{feed_status}\n"
            "Monitoring needs this bot process and a working Deriv candle connection.",
            self.monitoring_keyboard(enabled),
        )

    async def monitor_loop(self) -> None:
        while True:
            self.monitor_wakeup.clear()
            try:
                async with aiohttp.ClientSession() as session:
                    for chat_id in self.enabled_monitors():
                        if not self.monitoring_enabled(chat_id):
                            continue
                        try:
                            await self.monitor_chat(
                                session,
                                chat_id,
                                notify_no_setup=chat_id in self.pending_monitor_notices,
                            )
                            self.pending_monitor_notices.discard(chat_id)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            self.pending_monitor_notices.discard(chat_id)
                            print(f"Monitor scan failed for chat {chat_id}: {type(exc).__name__}: {exc}")
                            signature = f"{type(exc).__name__}: {exc}"
                            if (
                                self.monitoring_enabled(chat_id)
                                and self.should_notify_monitor_error(chat_id, signature)
                            ):
                                await self.send_message(
                                    session,
                                    chat_id,
                                    f"Automatic scan could not complete: {type(exc).__name__}. "
                                    "Monitoring remains ON; use /status to check the Deriv feed.",
                                    self.monitoring_keyboard(True),
                                )
                try:
                    await asyncio.wait_for(
                        self.monitor_wakeup.wait(), timeout=MONITOR_INTERVAL_SECONDS
                    )
                except asyncio.TimeoutError:
                    pass
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"Monitor loop error: {type(exc).__name__}: {exc}")
                await asyncio.sleep(30)

    async def monitor_chat(
        self,
        session: aiohttp.ClientSession,
        chat_id: int,
        notify_no_setup: bool = False,
    ) -> None:
        markets = await self.load_markets()
        async def scan(market: dict) -> tuple[dict, Signal | None, str, str]:
            signal, reason, error = await self.get_setup(market)
            return market, signal, reason, error

        results = await asyncio.gather(*(scan(market) for market in markets))
        if not self.monitoring_enabled(chat_id):
            return
        found = []
        already_logged = False
        errors = []
        for market, signal, reason, error in results:
            if error:
                errors.append(f"{market['alias']}: {error}")
                continue
            if signal is None:
                continue
            try:
                signal = snap_signal_to_market(signal, market)
            except ValueError:
                continue
            setup_id, is_new = self.save_setup(chat_id, market, signal)
            if is_new:
                found.append((market, signal, setup_id))
            else:
                already_logged = True

        if found:
            self.clear_monitor_error(chat_id)
            for market, signal, setup_id in found:
                await self.send_message(
                    session,
                    chat_id,
                    "Automatic scan found a new setup:\n"
                    + format_signal(signal, market)
                    + f"\nSetup ID: {setup_id}",
                    make_keyboard([[
                        ("Record win/loss", f"result:choose:{setup_id}"),
                        ("Monitoring ON — turn off", "monitor:off"),
                    ]]),
                )
        elif errors:
            message = (
                "Automatic scan has no reliable Deriv data yet:\n"
                + "\n".join(errors[:3])
                + "\nMonitoring remains ON and will retry."
            )
            signature = "\n".join(errors[:3])
            if self.should_notify_monitor_error(chat_id, signature):
                await self.send_message(
                    session, chat_id, message, self.monitoring_keyboard(True)
                )
        else:
            self.clear_monitor_error(chat_id)
            if notify_no_setup:
                if already_logged:
                    text = (
                        "Initial automatic 15m scan complete: a valid setup was already logged; "
                        "no duplicate alert was sent."
                    )
                else:
                    text = (
                        "Initial automatic scan complete: no valid setup found on the allowed pairs. "
                        "No entry is recommended; monitoring will check again."
                    )
                await self.send_message(
                    session,
                    chat_id,
                    text,
                    self.monitoring_keyboard(True),
                )

    async def report_setup(
        self,
        session: aiohttp.ClientSession,
        chat_id: int,
        market: dict,
    ) -> None:
        signal, reason, error = await self.get_setup(market)
        if error:
            await self.send_message(session, chat_id, f"{market['display_name']}: {error}.")
            return
        if signal is None:
            await self.send_message(
                session,
                chat_id,
                format_wait(self.analyses[market["symbol"]][0], market)
                if market["symbol"] in self.analyses
                else f"{market['display_name']}: no valid setup. Why: {reason}. No entry is recommended.",
            )
            return
        try:
            signal = snap_signal_to_market(signal, market)
        except ValueError:
            await self.send_message(
                session,
                chat_id,
                f"{market['display_name']}: price tick rounding removed the valid risk distance; no setup issued.",
            )
            return
        setup_id, is_new = self.save_setup(chat_id, market, signal)
        if not is_new:
            await self.send_message(
                session,
                chat_id,
                f"This same {signal.timeframe} setup was already logged as #{setup_id}; duplicate alert suppressed.",
            )
            return
        await self.send_message(
            session,
            chat_id,
            format_signal(signal, market)
            + f"\nSetup ID: {setup_id} (record outcome with /result)",
            make_keyboard([[("Record win/loss", f"result:choose:{setup_id}")]]),
        )

    async def prompt_market(
        self,
        session: aiohttp.ClientSession,
        chat_id: int,
        action: str,
    ) -> None:
        try:
            markets = await self.load_markets()
        except Exception:
            markets = [market.copy() for market in FALLBACK_MARKETS]
        if not markets:
            await self.send_message(session, chat_id, "Deriv returned no supported markets.")
            return
        title = "Choose a pair to scan:" if action == "scan" else "Choose a pair for setup:"
        if self.market_catalog_is_fallback:
            title += (
                "\nShowing configured pairs. Deriv candle availability is checked during each scan."
            )
        await self.send_message(session, chat_id, title, market_keyboard(markets, action))

    async def scan_markets(
        self,
        session: aiohttp.ClientSession,
        chat_id: int,
        markets: list[dict],
    ) -> None:
        await self.send_message(session, chat_id, f"Scanning {len(markets)} selected market(s)...")
        semaphore = asyncio.Semaphore(3)

        async def scan_one(market: dict) -> tuple[dict, Signal | None, str, str]:
            async with semaphore:
                signal, reason, error = await self.get_setup(market)
            return market, signal, reason, error

        results = await asyncio.gather(*(scan_one(market) for market in markets))
        lines = []
        found = []
        has_errors = False
        for market, signal, reason, error in results:
            if error:
                has_errors = True
                lines.append(f"{market['alias']}: data unavailable ({error})")
            elif signal is None:
                lines.append(f"{market['alias']}: no setup ({reason})")
            else:
                try:
                    signal = snap_signal_to_market(signal, market)
                except ValueError:
                    lines.append(f"{market['alias']}: no setup after tick rounding")
                    continue
                found.append(market)
                lines.append(
                    f"{market['alias']}: {signal.direction.upper()} "
                    f"entry reference {format_price(signal.entry, market)}, "
                    f"SL {format_price(signal.stop, market)}, "
                    f"TP {format_price(signal.take_profit, market)} (3R)"
                )
        text = "Scan complete (completed 5m candles, 15m bias):\n" + "\n".join(lines)
        if len(text) > 3900:
            text = text[:3850] + "\n…List shortened."
        if found:
            await self.send_message(
                session,
                chat_id,
                text + "\n\nEntry references may no longer be available; check the current bid/ask "
                "and spread. Choose a pair to refresh the full 15m entry plan.",
                signal_keyboard(found),
            )
        else:
            await self.send_message(
                session,
                chat_id,
                text + ("\n\nSome markets could not be checked. " if has_errors else
                        "\n\nNo valid setup found. ")
                + "No entry is recommended. "
                "Choose a pair for a fresh 5m/15m check?",
                make_keyboard([[("Yes — choose pair", "setup:choose"), ("No", "dismiss")]]),
            )

    def open_setups(self, chat_id: int) -> list[tuple]:
        return self.db.execute(
            """SELECT id, alias, direction, entry, stop, target
               FROM setups WHERE chat_id = ? AND outcome IS NULL
               ORDER BY created_at DESC LIMIT 8""",
            (chat_id,),
        ).fetchall()

    def performance_text(self, chat_id: int) -> str:
        rows = self.db.execute(
            """SELECT outcome, realized_r, result_source FROM setups
               WHERE chat_id = ? AND outcome IS NOT NULL
               ORDER BY created_at, id""",
            (chat_id,),
        ).fetchall()
        actual = summarize_r(
            realized_r for _, realized_r, source in rows
            if source == "actual_exit" and realized_r is not None
        )
        declared = summarize_r(
            realized_r for _, realized_r, source in rows
            if source == "declared_hit" and realized_r is not None
        )

        def line(label: str, stats: dict) -> str:
            win_rate = "n/a" if stats["win_rate"] is None else f"{stats['win_rate']:.1f}%"
            expectancy = "n/a" if stats["expectancy_r"] is None else f"{stats['expectancy_r']:+.2f}R"
            profit_factor = (
                "n/a" if stats["profit_factor"] is None else f"{stats['profit_factor']:.2f}"
            )
            return (
                f"{label} (n={stats['trades']}): {stats['wins']}W/"
                f"{stats['losses']}L/{stats['breakeven']}BE; win rate {win_rate}; "
                f"expectancy {expectancy}; net {stats['net_r']:+.2f}R; "
                f"profit factor {profit_factor}; max drawdown {stats['max_drawdown_r']:.2f}R"
            )

        return (
            "Live/forward results recorded in this bot (NOT backtest; small samples are not predictive):\n"
            + line("Actual exit prices", actual)
            + "\n"
            + line("Declared TP/SL hits", declared)
        )

    async def show_result_options(
        self,
        session: aiohttp.ClientSession,
        chat_id: int,
    ) -> None:
        setups = self.open_setups(chat_id)
        text = self.performance_text(chat_id)
        if not setups:
            await self.send_message(session, chat_id, text + "\nNo open setups to record.")
            return
        rows = [[(f"#{row[0]} {row[1]} {row[2].upper()}", f"result:choose:{row[0]}")] for row in setups]
        await self.send_message(
            session,
            chat_id,
            text + "\n\nChoose an open setup to record its outcome:",
            make_keyboard(rows),
        )

    async def record_result(
        self,
        session: aiohttp.ClientSession,
        chat_id: int,
        setup_id: int,
        outcome: str,
        exit_price: float | None = None,
    ) -> None:
        row = self.db.execute(
            """SELECT direction, entry, stop, target, outcome
               FROM setups WHERE id = ? AND chat_id = ?""",
            (setup_id, chat_id),
        ).fetchone()
        if row is None:
            await self.send_message(session, chat_id, "Setup not found for this chat.")
            return
        direction, entry, stop, _target, existing = row
        if existing:
            await self.send_message(session, chat_id, f"Setup #{setup_id} already has result: {existing}.")
            return
        risk = abs(entry - stop)
        if exit_price is not None and (not math.isfinite(exit_price) or exit_price <= 0):
            await self.send_message(session, chat_id, "Exit price must be a positive finite number.")
            return
        if exit_price is not None and risk > 0:
            realized_r = ((exit_price - entry) if direction == "buy" else (entry - exit_price)) / risk
            outcome = "win" if realized_r > 0 else "loss" if realized_r < 0 else "breakeven"
            basis = f"actual exit {exit_price:g}"
        else:
            realized_r = 3.0 if outcome == "win" else -1.0
            basis = "assumed target hit" if outcome == "win" else "assumed stop hit"
        self.db.execute(
            """UPDATE setups SET outcome = ?, realized_r = ?, result_source = ?
               WHERE id = ? AND chat_id = ?""",
            (
                outcome,
                realized_r,
                "actual_exit" if exit_price is not None else "declared_hit",
                setup_id,
                chat_id,
            ),
        )
        self.db.commit()
        await self.send_message(
            session,
            chat_id,
            f"Recorded setup #{setup_id}: {outcome.upper()} ({realized_r:+.2f}R; {basis}).\n"
            + self.performance_text(chat_id)
            + "\nButtons assume exact TP/SL fills; use /result win ID EXIT_PRICE or "
            "/result loss ID EXIT_PRICE to log your actual exit.",
        )

    async def handle_command(
        self,
        session: aiohttp.ClientSession,
        message: dict,
    ) -> None:
        chat_id = message["chat"]["id"]
        parts = (message.get("text") or "").strip().split()
        if not parts:
            return
        command = parts[0].split("@", 1)[0].lower()
        args = parts[1:]
        if command == "/start":
            self.set_monitoring(chat_id, True)
            await self.send_message(
                session,
                chat_id,
                f"Monitoring is ON. I’m starting a 5m/15m scan now, then checking every "
                f"{MONITOR_INTERVAL_SECONDS // 60} minute(s) for new confirmed setups. "
                f"{app_id_configuration_message()} It needs completed candles from Deriv.\n"
                "Use /end to stop automatic scans or /status to check the feed.",
                self.monitoring_keyboard(True),
            )
            return
        if command == "/end":
            self.set_monitoring(chat_id, False)
            await self.send_message(
                session,
                chat_id,
                "Monitoring is OFF. Automatic scans for this chat have stopped. "
                "Use /start to turn them on again.",
                self.monitoring_keyboard(False),
            )
            return
        if command == "/status":
            await self.show_monitor_status(session, chat_id)
            return
        if command == "/history":
            markets = await self.load_markets()
            await self.send_message(session, chat_id, self.history_report(markets)[:4000])
            return
        if command == "/marketstatus":
            await self.send_message(session, chat_id, "Checking all markets (syncing candles)...")
            markets = await self.load_markets()
            await self.send_message(session, chat_id, (await self.market_status_report(markets))[:4000])
            return
        if command == "/help":
            await self.send_message(session, chat_id, (
                "Deriv synthetic setup bot\n"
                "/start — turn automatic monitoring ON\n"
                "/end — turn automatic monitoring OFF\n"
                "/status — check monitoring and Deriv feed\n"
                "/scan — choose a pair or scan all allowed pairs\n"
                "/setup — choose a pair for a 5m/15m setup\n"
                "/result — record win/loss and review R\n"
                "/markets — list supported pairs\n"
                "/marketstatus — per-market diagnostics and why no signal\n"
                "/history — stored candle counts and sync status\n"
                "You can also send a pair name like V75 directly.\n\n"
                "Allowed: v50, v75, v50s, v75s, jump50, jump75. "
                "Removed: v10, v25, v100, v10s, v25s, v100s, v150s, jump10, jump25, jump100."
            ))
            return
        if command == "/markets":
            markets = await self.load_markets(refresh=True)
            text = "Configured supported pairs:\n" + "\n".join(
                f"{market['alias']} — {market['display_name']}" for market in markets
            )
            if self.market_catalog_is_fallback:
                text += (
                    "\n\nThese are configured symbol mappings, not a live availability guarantee. "
                    "A setup is only generated if Deriv returns valid, fresh candle data."
                )
            await self.send_message(session, chat_id, text or "No requested pairs are active on Deriv.")
            return
        if command == "/scan":
            if not args:
                await self.prompt_market(session, chat_id, "scan")
                return
            if normalize(args[0]) in {"all", "allpairs", "allmarkets"}:
                markets = await self.load_markets()
            else:
                market = await self.resolve_market(args[0])
                if not market:
                    await self.send_message(session, chat_id, (
                        f"'{args[0]}' is unsupported or inactive. Use /markets. "
                        "Example: /scan v75"
                    ))
                    return
                markets = [market]
            await self.scan_markets(session, chat_id, markets)
            return
        if command in {"/setup", "/analyze"}:
            if not args:
                await self.prompt_market(session, chat_id, "setup")
                return
            market = await self.resolve_market(args[0])
            if not market:
                await self.send_message(session, chat_id, f"'{args[0]}' is unsupported or inactive. Use /markets.")
                return
            await self.report_setup(session, chat_id, market)
            return
        if command == "/result":
            if len(args) == 3 and args[0].lower() in {"win", "loss"}:
                try:
                    await self.record_result(session, chat_id, int(args[1]), args[0].lower(), float(args[2]))
                except ValueError:
                    await self.send_message(session, chat_id, "Usage: /result win|loss SETUP_ID EXIT_PRICE")
                return
            if len(args) == 2 and args[0].lower() in {"win", "loss"}:
                try:
                    await self.record_result(session, chat_id, int(args[1]), args[0].lower())
                except ValueError:
                    await self.send_message(session, chat_id, "Usage: /result win|loss SETUP_ID")
                return
            await self.show_result_options(session, chat_id)
            return
        alias_input = args[0] if command.startswith("/") and args else command.lstrip("/")
        if normalize(alias_input) in ALLOWED_ALIASES:
            market = await self.resolve_market(alias_input)
            if market is not None:
                await self.report_setup(session, chat_id, market)
                return
        await self.send_message(session, chat_id, "Unknown command. Send /help for commands.")

    async def handle_callback(
        self,
        session: aiohttp.ClientSession,
        callback: dict,
    ) -> None:
        callback_id = callback["id"]
        data = callback.get("data", "")
        message = callback.get("message", {})
        chat_id = message.get("chat", {}).get("id")
        if chat_id is None:
            await self.telegram_request(session, "answerCallbackQuery", {"callback_query_id": callback_id})
            return
        await self.telegram_request(session, "answerCallbackQuery", {"callback_query_id": callback_id})
        if data == "monitor:on":
            self.set_monitoring(chat_id, True)
            await self.send_message(
                session,
                chat_id,
                f"Monitoring is ON. I’ll scan every {MONITOR_INTERVAL_SECONDS // 60} minute(s). "
                "Use /end to stop.",
                self.monitoring_keyboard(True),
            )
            return
        if data == "monitor:off":
            self.set_monitoring(chat_id, False)
            await self.send_message(
                session,
                chat_id,
                "Monitoring is OFF. Use /start to turn it on again.",
                self.monitoring_keyboard(False),
            )
            return
        if data == "dismiss":
            await self.send_message(session, chat_id, "Okay. Use /scan or /setup any time.")
            return
        if data == "setup:choose":
            await self.prompt_market(session, chat_id, "setup")
            return
        if data == SCAN_ALL_KEY:
            await self.scan_markets(session, chat_id, await self.load_markets())
            return
        if data.startswith("scan:"):
            market = await self.resolve_market(data.split(":", 1)[1])
            if market:
                await self.scan_markets(session, chat_id, [market])
            else:
                await self.send_message(session, chat_id, "That pair is unavailable now. Use /markets.")
            return
        if data.startswith("setup:"):
            market = await self.resolve_market(data.split(":", 1)[1])
            if market:
                await self.report_setup(session, chat_id, market)
            else:
                await self.send_message(session, chat_id, "That pair is unavailable now. Use /markets.")
            return
        if data.startswith("result:choose:"):
            setup_id = int(data.rsplit(":", 1)[1])
            await self.send_message(
                session,
                chat_id,
                f"Record setup #{setup_id}. Did it reach the planned target or stop?",
                make_keyboard([[
                    ("Win (TP hit)", f"result:win:{setup_id}"),
                    ("Loss (SL hit)", f"result:loss:{setup_id}"),
                ]]),
            )
            return
        if data.startswith("result:"):
            _, outcome, setup_text = data.split(":", 2)
            if outcome in {"win", "loss"}:
                await self.record_result(session, chat_id, int(setup_text), outcome)

    async def configure_commands(self, session: aiohttp.ClientSession) -> None:
        await self.telegram_request(session, "setMyCommands", {
            "commands": [
                {"command": "start", "description": "Start monitoring and scan now"},
                {"command": "end", "description": "Stop automatic monitoring"},
                {"command": "status", "description": "Check monitor and Deriv data connection"},
                {"command": "help", "description": "Show available commands"},
                {"command": "scan", "description": "Choose a market or scan all allowed pairs"},
                {"command": "setup", "description": "Get a 15m setup for one market"},
                {"command": "result", "description": "Record an outcome and view R results"},
                {"command": "markets", "description": "List active supported pairs"},
                {"command": "marketstatus", "description": "Per-market diagnostics and signal reasons"},
                {"command": "history", "description": "Stored candle counts and sync status"},
            ]
        })

    async def poll_telegram(self) -> None:
        if not TELEGRAM_BOT_TOKEN:
            raise RuntimeError("Set TELEGRAM_BOT_TOKEN in .env before starting the bot.")
        timeout = aiohttp.ClientTimeout(total=35)
        offset = None
        failures = 0
        async with aiohttp.ClientSession(timeout=timeout) as session:
            try:
                await self.configure_commands(session)
                print("Telegram connected; polling for commands and button taps.")
            except RuntimeError as exc:
                print(f"Telegram startup failed: {exc}")
                return

            while True:
                payload = {"timeout": 25, "allowed_updates": ["message", "callback_query"]}
                if offset is not None:
                    payload["offset"] = offset
                try:
                    data = await self.telegram_request(session, "getUpdates", payload)
                    failures = 0
                    for update in data.get("result", []):
                        offset = update["update_id"] + 1
                        if "message" in update:
                            message = update["message"]
                            text = (message.get("text") or "").strip()
                            if text.startswith("/") or normalize(text) in ALLOWED_ALIASES:
                                self.schedule_update(session, update)
                        elif "callback_query" in update:
                            self.schedule_update(session, update)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    failures += 1
                    print(f"Telegram polling error: {exc}")
                    if "HTTP 401" in str(exc):
                        print("Check the saved TELEGRAM_BOT_TOKEN in .env; stopping command polling.")
                        return
                    if "HTTP 409" in str(exc):
                        print("Another process is polling this bot token. Stop duplicate bot.py/main.py processes.")
                        return
                    await asyncio.sleep(min(2 ** min(failures, 5), 30))

    def schedule_update(self, session: aiohttp.ClientSession, update: dict) -> None:
        task = asyncio.create_task(self.process_update(session, update))
        self.update_tasks.add(task)
        task.add_done_callback(self.update_tasks.discard)

    async def process_update(self, session: aiohttp.ClientSession, update: dict) -> None:
        message = update.get("message")
        callback = update.get("callback_query")
        chat_id = (
            message.get("chat", {}).get("id") if message
            else callback.get("message", {}).get("chat", {}).get("id") if callback
            else None
        )
        try:
            if message:
                await self.handle_command(session, message)
            elif callback:
                await self.handle_callback(session, callback)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"Telegram update handler error: {type(exc).__name__}: {exc}")
            if chat_id:
                try:
                    await self.send_message(
                        session,
                        chat_id,
                        f"Request failed: {type(exc).__name__}. Check Deriv connectivity and try again.",
                    )
                except Exception as send_exc:
                    print(f"Could not send command error response: {type(send_exc).__name__}")

    async def run(self) -> None:
        if not TELEGRAM_BOT_TOKEN:
            raise RuntimeError("TELEGRAM_BOT_TOKEN is empty; set it in .env.")
        if APP_ID_CONFIG_WARNING:
            print(
                "DERIV_APP_ID has an invalid format; the public market-data endpoint does not use it. "
                "Do not put a Deriv account API token in DERIV_APP_ID."
            )
        print("Starting Deriv setup bot.")
        monitor_task = asyncio.create_task(self.monitor_loop())
        prefetch_task = asyncio.create_task(self.prefetch_history())
        try:
            await self.poll_telegram()
        finally:
            monitor_task.cancel()
            prefetch_task.cancel()
            await asyncio.gather(monitor_task, prefetch_task, return_exceptions=True)
            for task in self.update_tasks:
                task.cancel()
            if self.update_tasks:
                await asyncio.gather(*self.update_tasks, return_exceptions=True)


def main() -> None:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    bot = SignalBot()
    try:
        asyncio.run(bot.run())
    finally:
        bot.db.close()
        bot.store.close()


if __name__ == "__main__":
    main()
