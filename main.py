import asyncio
import os
import time
from collections import defaultdict
from datetime import datetime, timezone

import aiohttp
from dotenv import load_dotenv

from deriv_client import DerivClient
from strategy import Candle, Signal, analyze


load_dotenv()

APP_ID = os.getenv("DERIV_APP_ID", "1089")
SYMBOLS = [s.strip() for s in os.getenv("DERIV_SYMBOLS", "R_100,R_50").split(",") if s.strip()]
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
ANALYSIS_INTERVAL = float(os.getenv("ANALYSIS_INTERVAL_SECONDS", "5"))
COOLDOWN_SECONDS = float(os.getenv("SIGNAL_COOLDOWN_SECONDS", "300"))

TIMEFRAMES = {900: "15m", 300: "5m", 60: "1m"}


class SignalBot:
    def __init__(self) -> None:
        self.candles = defaultdict(lambda: defaultdict(dict))
        self.last_signal = {}
        self.client = DerivClient(APP_ID, self.on_candle)

    def on_candle(self, symbol: str, granularity: int, candle: Candle) -> None:
        self.candles[symbol][granularity][candle.epoch] = candle

    def ordered(self, symbol: str, granularity: int) -> list[Candle]:
        return [self.candles[symbol][granularity][epoch]
                for epoch in sorted(self.candles[symbol][granularity])]

    async def send_telegram(self, signal: Signal) -> None:
        if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
            print(format_signal(signal))
            return
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        text = format_signal(signal) + f"\nTime: {timestamp}"
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        async with aiohttp.ClientSession() as session:
            async with session.post(url, json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            }) as response:
                if response.status >= 400:
                    print(f"Telegram error {response.status}: {await response.text()}")

    async def analyse_loop(self) -> None:
        while True:
            await asyncio.sleep(ANALYSIS_INTERVAL)
            now = time.time()
            for symbol in SYMBOLS:
                candles_15 = self.ordered(symbol, 900)
                candles_5 = self.ordered(symbol, 300)
                candles_1 = self.ordered(symbol, 60)
                signal = analyze(symbol, candles_15, candles_5, candles_1)
                if signal is None:
                    continue
                key = (symbol, signal.direction)
                if now - self.last_signal.get(key, 0) < COOLDOWN_SECONDS:
                    continue
                self.last_signal[key] = now
                await self.send_telegram(signal)

    async def run(self) -> None:
        print(f"Starting Deriv SMC signal bot for {', '.join(SYMBOLS)}")
        print(f"Analysis delay: {ANALYSIS_INTERVAL:g}s")
        tasks = [asyncio.create_task(self.analyse_loop())]
        for symbol in SYMBOLS:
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


def format_signal(signal: Signal) -> str:
    return (
        f"<b>{signal.direction.upper()} {signal.symbol}</b>\n"
        f"Entry: {signal.entry:.5f}\n"
        f"Stop: {signal.stop:.5f}\n"
        f"Take profit (1:3): {signal.take_profit:.5f}\n"
        f"Reason: {signal.reason}\n"
        f"<b>Signal only - validate manually; no trade was placed.</b>"
    )


if __name__ == "__main__":
    asyncio.run(SignalBot().run())
