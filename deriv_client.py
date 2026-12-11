import asyncio
import json
from typing import Callable

import websockets

from strategy import Candle


class DerivClient:
    def __init__(self, app_id: str, on_candle: Callable[[str, int, Candle], None]):
        self.app_id = app_id
        self.on_candle = on_candle
        self._counter = 0

    async def get_active_symbols(self) -> list[dict]:
        async with websockets.connect(
            f"wss://ws.derivws.com/websockets/v3?app_id={self.app_id}",
            ping_interval=20,
            ping_timeout=20,
        ) as websocket:
            request_id = self._next_id()
            await websocket.send(json.dumps({
                "active_symbols": "brief",
                "product_type": "basic",
                "req_id": request_id,
            }))
            while True:
                message = json.loads(await websocket.recv())
                if message.get("req_id") == request_id:
                    if "error" in message:
                        raise RuntimeError(message["error"]["message"])
                    return message.get("active_symbols", [])

    async def get_candles(self, symbol: str, granularity: int, count: int = 500) -> list[Candle]:
        candles = []
        async with websockets.connect(
            f"wss://ws.derivws.com/websockets/v3?app_id={self.app_id}",
            ping_interval=20,
            ping_timeout=20,
        ) as websocket:
            request_id = self._next_id()
            await websocket.send(json.dumps({
                "ticks_history": symbol,
                "style": "candles",
                "adjust_start_time": 1,
                "count": count,
                "granularity": granularity,
                "end": "latest",
                "req_id": request_id,
            }))
            while True:
                message = json.loads(await websocket.recv())
                if message.get("req_id") == request_id:
                    if "error" in message:
                        raise RuntimeError(message["error"]["message"])
                    for item in message["candles"]:
                        candles.append(Candle(
                            epoch=int(item["epoch"]),
                            open=float(item["open"]),
                            high=float(item["high"]),
                            low=float(item["low"]),
                            close=float(item["close"]),
                        ))
                    return candles

    async def subscribe(self, symbol: str, granularity: int) -> None:
        websocket = await websockets.connect(
            f"wss://ws.derivws.com/websockets/v3?app_id={self.app_id}",
            ping_interval=20,
            ping_timeout=20,
        )
        async with websocket:
            await websocket.send(json.dumps({
                "ticks_history": symbol,
                "style": "candles",
                "adjust_start_time": 1,
                "count": 500,
                "granularity": granularity,
                "end": "latest",
                "subscribe": 1,
            }))
            async for raw in websocket:
                message = json.loads(raw)
                if "error" in message:
                    raise RuntimeError(message["error"]["message"])
                data = message.get("candles")
                if data:
                    for item in data:
                        self.on_candle(symbol, granularity, Candle(
                            epoch=int(item["epoch"]),
                            open=float(item["open"]),
                            high=float(item["high"]),
                            low=float(item["low"]),
                            close=float(item["close"]),
                        ))
                elif "ohlc" in message:
                    item = message["ohlc"]
                    self.on_candle(symbol, granularity, Candle(
                        epoch=int(item["epoch"]),
                        open=float(item["open"]),
                        high=float(item["high"]),
                        low=float(item["low"]),
                        close=float(item["close"]),
                    ))

    def _next_id(self) -> int:
        self._counter += 1
        return self._counter
