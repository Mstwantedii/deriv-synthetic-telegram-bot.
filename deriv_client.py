import asyncio
import json
import re
from typing import Callable
from urllib.parse import quote

import websockets

from strategy import Candle


def is_valid_app_id(app_id: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", app_id))


class DerivClient:
    ENDPOINTS = (
        "wss://ws.derivws.com/websockets/v3",
        "wss://ws.binaryws.com/websockets/v3",
    )

    def __init__(self, app_id: str, on_candle: Callable[[str, int, Candle], None]):
        self.app_id = app_id if is_valid_app_id(app_id) else "1089"
        self.app_id_was_invalid = app_id != self.app_id
        self.on_candle = on_candle
        self._counter = 0

    async def connect(self):
        failures = []
        for endpoint in self.ENDPOINTS:
            try:
                return await websockets.connect(
                    f"{endpoint}?app_id={quote(self.app_id, safe='')}",
                    open_timeout=6,
                    close_timeout=5,
                    ping_interval=20,
                    ping_timeout=20,
                )
            except (OSError, websockets.WebSocketException, asyncio.TimeoutError) as exc:
                status = getattr(exc, "status_code", None)
                detail = f"HTTP {status}" if status else type(exc).__name__
                failures.append(f"{endpoint.split('/')[2]}: {detail}")
        raise RuntimeError("Deriv endpoints unavailable (" + "; ".join(failures) + ")")

    async def receive_response(self, websocket, request_id: int) -> dict:
        while True:
            raw = await asyncio.wait_for(websocket.recv(), timeout=10)
            message = json.loads(raw)
            if message.get("req_id") != request_id:
                continue
            if "error" in message:
                error = message["error"]
                raise RuntimeError(
                    f"Deriv API error {error.get('code', 'unknown')}: "
                    f"{error.get('message', 'request failed')}"
                )
            return message

    async def get_active_symbols(self) -> list[dict]:
        websocket = await self.connect()
        async with websocket:
            request_id = self._next_id()
            await websocket.send(json.dumps({
                "active_symbols": "brief",
                "product_type": "basic",
                "req_id": request_id,
            }))
            message = await self.receive_response(websocket, request_id)
            return message.get("active_symbols", [])

    async def get_candles(self, symbol: str, granularity: int, count: int = 500) -> list[Candle]:
        candles = []
        websocket = await self.connect()
        async with websocket:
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
            message = await self.receive_response(websocket, request_id)
            for item in message["candles"]:
                candles.append(Candle(
                    epoch=int(item["epoch"]),
                    open=float(item["open"]),
                    high=float(item["high"]),
                    low=float(item["low"]),
                    close=float(item["close"]),
                ))
            return candles

    async def get_latest_price(self, symbol: str) -> float:
        websocket = await self.connect()
        async with websocket:
            request_id = self._next_id()
            await websocket.send(json.dumps({
                "ticks_history": symbol, "style": "ticks", "count": 1,
                "end": "latest", "req_id": request_id,
            }))
            message = await self.receive_response(websocket, request_id)
            prices = message.get("history", {}).get("prices", [])
            if not prices:
                raise RuntimeError("no tick returned")
            return float(prices[-1])

    @staticmethod
    def _parse_candles(items: list[dict]) -> list[Candle]:
        return [
            Candle(
                epoch=int(item["epoch"]), open=float(item["open"]), high=float(item["high"]),
                low=float(item["low"]), close=float(item["close"]),
            )
            for item in items
        ]

    async def get_candles_history(
        self,
        symbol: str,
        granularity: int,
        count: int,
        since_epoch: int | None = None,
        end_epoch: int | None = None,
        page_size: int = 1000,
        retries: int = 3,
    ) -> list[Candle]:
        """Page backwards with ticks_history (candles) until `count` candles are
        collected, `since_epoch` is reached, or Deriv has no older data.
        Returns candles sorted oldest-first with duplicates removed."""
        collected: dict[int, Candle] = {}
        end: int | str = end_epoch if end_epoch is not None else "latest"
        last_error: Exception | None = None
        for attempt in range(retries):
            try:
                websocket = await self.connect()
                async with websocket:
                    while len(collected) < count:
                        request_id = self._next_id()
                        await websocket.send(json.dumps({
                            "ticks_history": symbol,
                            "style": "candles",
                            "adjust_start_time": 1,
                            "count": min(page_size, count - len(collected)),
                            "granularity": granularity,
                            "end": end,
                            "req_id": request_id,
                        }))
                        message = await self.receive_response(websocket, request_id)
                        page = self._parse_candles(message.get("candles", []))
                        fresh = [c for c in page if c.epoch not in collected]
                        if not fresh:
                            break
                        collected.update((c.epoch, c) for c in fresh)
                        oldest = min(c.epoch for c in fresh)
                        if since_epoch is not None and oldest <= since_epoch:
                            break
                        end = oldest - 1
                return sorted(collected.values(), key=lambda c: c.epoch)
            except (OSError, RuntimeError, asyncio.TimeoutError, websockets.WebSocketException) as exc:
                last_error = exc
                if isinstance(exc, RuntimeError) and "Deriv API error" in str(exc):
                    raise
                await asyncio.sleep(min(2 ** attempt, 8))
        raise RuntimeError(
            f"history request failed after {retries} attempts: "
            f"{type(last_error).__name__}: {last_error}"
        )

    async def subscribe(self, symbol: str, granularity: int) -> None:
        websocket = await self.connect()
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
async def _connect_public(self):
    from websockets.asyncio.client import connect
    return await connect(
        "wss://api.derivws.com/trading/v1/options/ws/public",
        max_size=None,
    )

DerivClient.connect = _connect_public