import asyncio
import json

import websockets


URL = "wss://api.derivws.com/trading/v1/options/ws/public"


async def main() -> None:
    try:
        async with websockets.connect(URL, open_timeout=10, close_timeout=5) as ws:
            await ws.send(json.dumps({
                "ticks_history": "R_75",
                "style": "candles",
                "granularity": 60,
                "count": 5,
                "end": "latest",
            }))
            print(await asyncio.wait_for(ws.recv(), timeout=10))
    except Exception as exc:
        status = getattr(exc, "status_code", None)
        detail = f"HTTP {status}" if status else str(exc)
        raise RuntimeError(f"WebSocket test failed: {type(exc).__name__}: {detail}") from exc


if __name__ == "__main__":
    asyncio.run(main())
