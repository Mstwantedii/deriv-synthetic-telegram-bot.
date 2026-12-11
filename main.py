import asyncio
import os
import re
import time
from collections import defaultdict

import aiohttp
from dotenv import load_dotenv

from deriv_client import DerivClient
from strategy import Candle, Signal, analyze


load_dotenv()

APP_ID = os.getenv("DERIV_APP_ID", "").strip() or "1089"
WATCH_SYMBOLS = [s.strip() for s in os.getenv("DERIV_SYMBOLS", "R_100,R_50").split(",") if s.strip()]
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
ANALYSIS_INTERVAL = float(os.getenv("ANALYSIS_INTERVAL_SECONDS", "5"))
SIGNAL_COOLDOWN_SECONDS = float(os.getenv("SIGNAL_COOLDOWN_SECONDS", "300"))

TIMEFRAMES = {900: "15m", 300: "5m", 60: "1m"}
REQUEST_TIMEFRAMES = {
    "5": 300, "5m": 300, "5min": 300,
    "10": 600, "10m": 600, "10min": 600,
    "15": 900, "15m": 900, "15min": 900,
    "30": 1800, "30m": 1800, "30min": 1800,
}


def normalize(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def market_alias(display_name: str) -> str | None:
    name = display_name.lower()
    if "volatility" in name:
        match = re.search(r"volatility\s*(\d+)", name)
        if not match:
            return None
        index = match.group(1)
        is_one_second = "1s" in name or "1 sec" in name
        if is_one_second and index == "150":
            return None
        return f"v{index}{'s' if is_one_second else ''}"
    if "jump" in name:
        match = re.search(r"jump\s*(\d+)", name)
        return f"jump{match.group(1)}" if match else None
    return None


def market_decimals(market: dict) -> int:
    pip = market.get("pip")
    if pip is None:
        return 5
    value = f"{float(pip):.12f}".rstrip("0").rstrip(".")
    return len(value.split(".", 1)[1]) if "." in value else 0


def format_signal(signal: Signal, display_name: str, timeframe: str, decimals: int = 5) -> str:
    return (
        f"{display_name} — {signal.direction.upper()} setup\n"
        f"Entry: {signal.entry:.{decimals}f} (confirmed 1m candle close)\n"
        f"Stop loss: {signal.stop:.{decimals}f}\n"
        f"Take profit (1:3 R:R): {signal.take_profit:.{decimals}f}\n"
        f"Analysis: {timeframe} trend / 5m structure / 1m entry\n"
        f"Confirmation: {signal.reason}\n"
        "Signal only; no trade was placed. Validate before acting."
    )


class SignalBot:
    def __init__(self) -> None:
        self.candles = defaultdict(lambda: defaultdict(dict))
        self.last_signal = {}
        self.client = DerivClient(APP_ID, self.on_candle)
        self.market_catalog: list[dict] | None = None

    def on_candle(self, symbol: str, granularity: int, candle: Candle) -> None:
        self.candles[symbol][granularity][candle.epoch] = candle

    def ordered(self, symbol: str, granularity: int) -> list[Candle]:
        return [self.candles[symbol][granularity][epoch]
                for epoch in sorted(self.candles[symbol][granularity])]

    async def load_markets(self) -> list[dict]:
        if self.market_catalog is not None:
            return self.market_catalog
        active_symbols = await self.client.get_active_symbols()
        markets = []
        seen_symbols = set()
        for item in active_symbols:
            display_name = str(item.get("display_name", ""))
            symbol = str(item.get("symbol", ""))
            alias = market_alias(display_name)
            if not alias or not symbol or symbol in seen_symbols:
                continue
            seen_symbols.add(symbol)
            markets.append({
                "symbol": symbol,
                "display_name": display_name,
                "alias": alias,
                "pip": item.get("pip"),
            })
        self.market_catalog = sorted(
            markets,
            key=lambda item: (
                1 if item["alias"].endswith("s") else 0,
                2 if item["alias"].startswith("jump") else 1,
                int(re.search(r"\d+", item["alias"]).group()),
            ),
        )
        return self.market_catalog

    async def resolve_market(self, value: str) -> dict | None:
        markets = await self.load_markets()
        key = normalize(value)
        if key in {"v150s", "volatility1501s", "1hz150v"}:
            return None
        for market in markets:
            if key in {
                normalize(market["alias"]),
                normalize(market["display_name"]),
                normalize(market["symbol"]),
            }:
                return market
        return None

    async def get_signal(
        self,
        market: dict,
        trend_granularity: int = 900,
    ) -> tuple[Signal | None, str]:
        try:
            trend, structure, entry = await asyncio.gather(
                self.client.get_candles(market["symbol"], trend_granularity, 240),
                self.client.get_candles(market["symbol"], 300, 240),
                self.client.get_candles(market["symbol"], 60, 500),
            )
        except Exception as exc:
            return None, f"Data error: {exc}"

        now = time.time()
        trend = [c for c in trend if c.epoch + trend_granularity <= now]
        structure = [c for c in structure if c.epoch + 300 <= now]
        entry = [c for c in entry if c.epoch + 60 <= now]
        if len(trend) < 200 or len(structure) < 50 or len(entry) < 30:
            return None, "Not enough completed candles yet"
        return analyze(market["symbol"], trend, structure, entry), ""

    async def send_telegram(self, session: aiohttp.ClientSession, chat_id: int, text: str) -> None:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        async with session.post(url, json={"chat_id": chat_id, "text": text}) as response:
            if response.status >= 400:
                raise RuntimeError(f"Telegram sendMessage returned {response.status}: {await response.text()}")

    async def handle_command(self, session: aiohttp.ClientSession, message: dict) -> None:
        chat_id = message["chat"]["id"]
        parts = (message.get("text") or "").strip().split()
        if not parts:
            return
        command = parts[0].split("@", 1)[0].lower()
        args = parts[1:]

        if command in {"/start", "/help"}:
            await self.send_telegram(session, chat_id, (
                "Deriv synthetic market signal bot\n"
                "/signal v75 [15Min] — analyse one market\n"
                "/scan [15Min] — scan supported Volatility and Jump indices\n"
                "/markets — list supported markets\n\n"
                "Analysis uses a trend timeframe, 5m structure, and confirmed 1m entry. "
                "No-trade means the complete setup was not confirmed."
            ))
            return

        if command == "/markets":
            markets = await self.load_markets()
            text = "Supported markets (150s excluded):\n" + "\n".join(
                f"{item['alias']} — {item['display_name']}" for item in markets
            )
            await self.send_telegram(session, chat_id, text or "No supported markets returned by Deriv.")
            return

        if command in {"/signal", "/analyze"}:
            if not args:
                await self.send_telegram(
                    session,
                    chat_id,
                    "Usage: /signal v75 [5Min|10Min|15Min|30Min] [risk budget, optional]",
                )
                return
            market = await self.resolve_market(args[0])
            if market is None:
                await self.send_telegram(session, chat_id, unknown_market_message(args[0]))
                return
            trend_granularity, timeframe = parse_timeframe(args[1] if len(args) > 1 else "15Min")
            signal, error = await self.get_signal(market, trend_granularity)
            if error:
                text = f"{market['display_name']}: {error}."
            elif signal is None:
                text = (
                    f"{market['display_name']}: no confirmed setup right now.\n"
                    f"Checked {timeframe} trend, 5m structure, and 1m sweep + MSS + FVG. "
                    "No entry is being recommended."
                )
            else:
                text = format_signal(
                    signal,
                    market["display_name"],
                    timeframe,
                    market_decimals(market),
                )
                if len(args) > 2:
                    try:
                        risk_budget = float(args[2].removeprefix("$"))
                        if risk_budget <= 0:
                            raise ValueError
                    except ValueError:
                        await self.send_telegram(
                            session,
                            chat_id,
                            "Risk budget must be positive, e.g. /signal jump50 5Min 5",
                        )
                        return
                    text += (
                        f"\nRisk budget requested: ${risk_budget:g}. "
                        "Position size is not calculated; confirm Deriv's contract value before trading."
                    )
            await self.send_telegram(session, chat_id, text)
            return

        if command == "/scan":
            trend_granularity, timeframe = parse_timeframe(args[0] if args else "15Min")
            try:
                markets = await self.load_markets()
            except Exception as exc:
                await self.send_telegram(session, chat_id, f"Could not load Deriv's active markets: {exc}")
                return
            semaphore = asyncio.Semaphore(3)

            async def scan_market(market: dict) -> str:
                async with semaphore:
                    signal, error = await self.get_signal(market, trend_granularity)
                if error:
                    return f"{market['display_name']}: {error}"
                if signal is None:
                    return f"{market['display_name']}: no trade"
                return (
                    f"{market['display_name']}: {signal.direction.upper()} "
                    f"entry {signal.entry:.{market_decimals(market)}f} | "
                    f"SL {signal.stop:.{market_decimals(market)}f} | "
                    f"TP {signal.take_profit:.{market_decimals(market)}f}"
                )

            results = await asyncio.gather(*(scan_market(market) for market in markets))
            await self.send_telegram(
                session,
                chat_id,
                f"Scan ({timeframe} trend / 5m structure / 1m entry)\n" + "\n".join(results),
            )
            return

        if command.startswith("/"):
            shorthand = await self.resolve_market(command[1:])
            if shorthand:
                trend_granularity, timeframe = parse_timeframe(args[0] if args else "15Min")
                signal, error = await self.get_signal(shorthand, trend_granularity)
                if error:
                    text = f"{shorthand['display_name']}: {error}."
                elif signal is None:
                    text = f"{shorthand['display_name']}: no confirmed setup right now."
                else:
                    text = format_signal(
                        signal,
                        shorthand["display_name"],
                        timeframe,
                        market_decimals(shorthand),
                    )
                await self.send_telegram(session, chat_id, text)
                return
        await self.send_telegram(session, chat_id, "Unknown command. Send /help to see available commands.")

    async def poll_telegram(self) -> None:
        if not TELEGRAM_BOT_TOKEN:
            print("Telegram commands disabled: set TELEGRAM_BOT_TOKEN in .env")
            return
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
        timeout = aiohttp.ClientTimeout(total=35)
        offset = None
        async with aiohttp.ClientSession(timeout=timeout) as session:
            while True:
                try:
                    payload = {"timeout": 25, "allowed_updates": ["message"]}
                    if offset is not None:
                        payload["offset"] = offset
                    async with session.post(url, json=payload) as response:
                        if response.status == 401:
                            print("Telegram rejected the bot token (HTTP 401). Replace TELEGRAM_BOT_TOKEN in .env.")
                            return
                        if response.status >= 400:
                            error_body = await response.text()
                            raise RuntimeError(
                                f"Telegram getUpdates returned HTTP {response.status}: {error_body}"
                            )
                        data = await response.json()
                    if not data.get("ok"):
                        raise RuntimeError(f"Telegram getUpdates failed: {data}")
                    for update in data.get("result", []):
                        offset = update["update_id"] + 1
                        message = update.get("message")
                        if message and message.get("text", "").startswith("/"):
                            try:
                                await self.handle_command(session, message)
                            except Exception as exc:
                                print(f"Telegram command failed: {exc}")
                                await self.send_telegram(
                                    session,
                                    message["chat"]["id"],
                                    f"Command failed: {exc}",
                                )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    print(f"Telegram polling error: {exc}")
                    await asyncio.sleep(5)

    async def analyse_loop(self) -> None:
        while True:
            await asyncio.sleep(ANALYSIS_INTERVAL)
            now = time.time()
            for symbol in WATCH_SYMBOLS:
                signal = analyze(
                    symbol,
                    self.ordered(symbol, 900),
                    self.ordered(symbol, 300),
                    self.ordered(symbol, 60),
                )
                if signal is None:
                    continue
                key = (symbol, signal.direction)
                if now - self.last_signal.get(key, 0) < SIGNAL_COOLDOWN_SECONDS:
                    continue
                self.last_signal[key] = now
                if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
                    async with aiohttp.ClientSession() as session:
                        await self.send_telegram(
                            session,
                            int(TELEGRAM_CHAT_ID),
                            format_signal(signal, symbol, "15m"),
                        )

    async def run(self) -> None:
        print(f"Starting Deriv SMC signal bot; background watch: {', '.join(WATCH_SYMBOLS)}")
        print(f"Analysis interval: {ANALYSIS_INTERVAL:g}s")
        tasks = [
            asyncio.create_task(self.poll_telegram()),
            asyncio.create_task(self.analyse_loop()),
        ]
        for symbol in WATCH_SYMBOLS:
            for granularity in TIMEFRAMES:
                tasks.append(asyncio.create_task(self.subscribe_loop(symbol, granularity)))
        await asyncio.gather(*tasks)

    async def subscribe_loop(self, symbol: str, granularity: int) -> None:
        while True:
            try:
                await self.client.subscribe(symbol, granularity)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"Deriv stream {symbol}/{granularity}s disconnected: {exc}")
                await asyncio.sleep(5)


def parse_timeframe(value: str) -> tuple[int, str]:
    key = normalize(value)
    if key not in REQUEST_TIMEFRAMES:
        raise ValueError("Timeframe must be 5Min, 10Min, 15Min, or 30Min")
    seconds = REQUEST_TIMEFRAMES[key]
    return seconds, f"{seconds // 60}m"


def unknown_market_message(value: str) -> str:
    key = normalize(value)
    if key in {"v150s", "volatility1501s", "1hz150v"}:
        return "Volatility 150 (1s) is not supported and has been excluded. Use /markets to see available indices."
    return f"Unknown or unavailable market '{value}'. Use /markets to see Deriv's supported indices."


if __name__ == "__main__":
    asyncio.run(SignalBot().run())
