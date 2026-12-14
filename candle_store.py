import logging
import sqlite3
import time
from pathlib import Path

from strategy import Candle

log = logging.getLogger("candle_store")

TARGET_CANDLES = 2000
GRANULARITIES = (300, 900)


class CandleStore:
    """Persistent completed-candle history keyed by (symbol, granularity, epoch)."""

    def __init__(self, path: str | Path) -> None:
        self.db = sqlite3.connect(path)
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS candles (
                symbol TEXT NOT NULL,
                granularity INTEGER NOT NULL,
                epoch INTEGER NOT NULL,
                open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL,
                PRIMARY KEY (symbol, granularity, epoch)
            ) WITHOUT ROWID
        """)
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS sync_status (
                symbol TEXT NOT NULL,
                granularity INTEGER NOT NULL,
                last_attempt INTEGER,
                last_success INTEGER,
                last_error TEXT,
                PRIMARY KEY (symbol, granularity)
            )
        """)
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    def upsert(self, symbol: str, granularity: int, candles: list[Candle], now: float | None = None) -> int:
        """Store completed candles only; returns the number of new rows."""
        now = time.time() if now is None else now
        before = self.count(symbol, granularity)
        self.db.executemany(
            "INSERT OR REPLACE INTO candles VALUES (?,?,?,?,?,?,?)",
            [
                (symbol, granularity, c.epoch, c.open, c.high, c.low, c.close)
                for c in candles
                if c.epoch + granularity <= now
            ],
        )
        self.db.commit()
        return self.count(symbol, granularity) - before

    def load(self, symbol: str, granularity: int, limit: int | None = None) -> list[Candle]:
        query = "SELECT epoch, open, high, low, close FROM candles WHERE symbol=? AND granularity=? ORDER BY epoch DESC"
        params: tuple = (symbol, granularity)
        if limit:
            query += " LIMIT ?"
            params += (limit,)
        rows = self.db.execute(query, params).fetchall()
        return [Candle(*row) for row in reversed(rows)]

    def count(self, symbol: str, granularity: int) -> int:
        return self.db.execute(
            "SELECT COUNT(*) FROM candles WHERE symbol=? AND granularity=?", (symbol, granularity)
        ).fetchone()[0]

    def bounds(self, symbol: str, granularity: int) -> tuple[int, int] | None:
        row = self.db.execute(
            "SELECT MIN(epoch), MAX(epoch) FROM candles WHERE symbol=? AND granularity=?",
            (symbol, granularity),
        ).fetchone()
        return None if row[0] is None else (row[0], row[1])

    def find_gaps(self, symbol: str, granularity: int, limit: int = TARGET_CANDLES) -> list[tuple[int, int]]:
        """Missing-candle ranges (first_missing_epoch, last_missing_epoch) in the newest `limit` candles."""
        candles = self.load(symbol, granularity, limit)
        gaps = []
        for left, right in zip(candles, candles[1:]):
            if right.epoch - left.epoch > granularity:
                gaps.append((left.epoch + granularity, right.epoch - granularity))
        return gaps

    def record_sync(self, symbol: str, granularity: int, error: str | None, now: float | None = None) -> None:
        now = int(time.time() if now is None else now)
        self.db.execute(
            """INSERT INTO sync_status (symbol, granularity, last_attempt, last_success, last_error)
               VALUES (?,?,?,?,?)
               ON CONFLICT(symbol, granularity) DO UPDATE SET
                 last_attempt=excluded.last_attempt,
                 last_success=COALESCE(excluded.last_success, sync_status.last_success),
                 last_error=excluded.last_error""",
            (symbol, granularity, now, None if error else now, error),
        )
        self.db.commit()

    def sync_status(self, symbol: str, granularity: int) -> dict:
        row = self.db.execute(
            "SELECT last_attempt, last_success, last_error FROM sync_status WHERE symbol=? AND granularity=?",
            (symbol, granularity),
        ).fetchone()
        return dict(zip(("last_attempt", "last_success", "last_error"), row or (None, None, None)))


async def sync_symbol(
    client,
    store: CandleStore,
    symbol: str,
    granularity: int,
    target: int = TARGET_CANDLES,
    now: float | None = None,
    max_gap_fills: int = 3,
) -> dict:
    """Bring stored history up to date: backfill to `target`, fetch the new tail, repair gaps.
    Never raises; failures are recorded in sync_status and returned."""
    now = time.time() if now is None else now
    stored = store.count(symbol, granularity)
    bounds = store.bounds(symbol, granularity)
    added = 0
    try:
        if bounds is None or stored < target * 0.5:
            fetched = await client.get_candles_history(symbol, granularity, target)
        else:
            missing_tail = int((now - bounds[1]) // granularity) + 1
            fetched = await client.get_candles_history(
                symbol, granularity, max(missing_tail, 2), since_epoch=bounds[1]
            )
        added += store.upsert(symbol, granularity, fetched, now)
        for gap_start, gap_end in store.find_gaps(symbol, granularity, target)[:max_gap_fills]:
            span = (gap_end - gap_start) // granularity + 1
            fetched = await client.get_candles_history(
                symbol, granularity, span + 1, since_epoch=gap_start, end_epoch=gap_end + granularity
            )
            added += store.upsert(symbol, granularity, fetched, now)
        if store.count(symbol, granularity) < target:
            oldest = store.bounds(symbol, granularity)[0]
            fetched = await client.get_candles_history(
                symbol, granularity, target - store.count(symbol, granularity), end_epoch=oldest - 1
            )
            added += store.upsert(symbol, granularity, fetched, now)
        store.record_sync(symbol, granularity, None, now)
        return {"ok": True, "added": added, "error": None}
    except Exception as exc:
        message = f"{type(exc).__name__}: {exc}"
        log.warning("sync failed for %s/%ss: %s", symbol, granularity, message)
        store.record_sync(symbol, granularity, message, now)
        return {"ok": False, "added": added, "error": message}
