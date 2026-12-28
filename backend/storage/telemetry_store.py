"""Dedicated SQLite telemetry store (`telemetry.db`) for perception_samples."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from backend.storage.sqlite_manager import SQLiteConnectionManager


class TelemetryStore:
    """
    Stores high-frequency `perception_samples` in `backend/data/telemetry.db`
    via `SQLiteConnectionManager` so `memory.db` remains lean and lock-free.
    """

    def __init__(self, db_path: Union[str, Path]) -> None:
        self.db_path = str(Path(db_path).resolve().absolute())
        self._manager: Optional[SQLiteConnectionManager] = None
        self._initialized = False

    @classmethod
    def for_memory_db(cls, memory_db_path: Union[str, Path]) -> "TelemetryStore":
        return cls(Path(str(memory_db_path)).resolve().parent / "telemetry.db")

    async def initialize(self) -> None:
        if self._initialized and self._manager is not None and self._manager.connection is not None:
            return
        mgr = SQLiteConnectionManager.for_path(self.db_path)
        await mgr.acquire()
        self._manager = mgr
        try:
            async with mgr.write_transaction() as conn:
                await conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS perception_samples (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        timestamp TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        process TEXT,
                        title TEXT,
                        media_title TEXT,
                        media_artist TEXT,
                        cpu_percent REAL,
                        memory_percent REAL,
                        battery_percent REAL,
                        on_ac_power INTEGER
                    )
                    """
                )
                await conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_perception_timestamp ON perception_samples(timestamp)"
                )
            self._initialized = True
        except BaseException:
            self._initialized = False
            await mgr.release()
            self._manager = None
            raise

    async def close(self) -> None:
        mgr = self._manager
        self._manager = None
        self._initialized = False
        if mgr is not None:
            await mgr.release()

    async def _ensure_mgr(self) -> SQLiteConnectionManager:
        if not self._initialized or self._manager is None or self._manager.connection is None:
            await self.initialize()
        assert self._manager is not None
        return self._manager

    async def record_perception_sample(self, sample: Dict[str, Any]) -> int:
        mgr = await self._ensure_mgr()
        async with mgr.write_transaction() as conn:
            cursor = await conn.execute(
                """
                INSERT INTO perception_samples
                (timestamp, kind, process, title, media_title, media_artist,
                 cpu_percent, memory_percent, battery_percent, on_ac_power)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sample.get("timestamp") or datetime.now(timezone.utc).isoformat(),
                    sample.get("kind") or "unknown",
                    sample.get("process"),
                    sample.get("title"),
                    sample.get("media_title"),
                    sample.get("media_artist"),
                    sample.get("cpu_percent"),
                    sample.get("memory_percent"),
                    sample.get("battery_percent"),
                    None if sample.get("on_ac_power") is None else int(bool(sample["on_ac_power"])),
                ),
            )
            return int(cursor.lastrowid or 0)

    async def get_recent_perception(self, limit: int = 20) -> List[Dict[str, Any]]:
        mgr = await self._ensure_mgr()
        assert mgr.connection is not None
        cursor = await mgr.connection.execute(
            "SELECT * FROM perception_samples ORDER BY timestamp DESC LIMIT ?",
            (int(limit),),
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def prune_perception(self, keep_days: int = 7) -> int:
        mgr = await self._ensure_mgr()
        cutoff = datetime.now(timezone.utc).timestamp() - keep_days * 86400
        cutoff_iso = datetime.fromtimestamp(cutoff, timezone.utc).isoformat()
        async with mgr.write_transaction() as conn:
            cursor = await conn.execute(
                "DELETE FROM perception_samples WHERE timestamp < ?",
                (cutoff_iso,),
            )
            return int(cursor.rowcount or 0)
