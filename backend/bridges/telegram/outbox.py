"""SQLite Outbox for resilient Telegram delivery with exponential backoff (1s..30s) and TTL."""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Union

import aiosqlite

from backend.storage.sqlite_manager import SQLiteConnectionManager

logger = logging.getLogger("monika.telegram.outbox")

_BACKOFF_STEPS = (1.0, 2.0, 4.0, 8.0, 16.0, 30.0)


def _parse_iso(val: Optional[str]) -> Optional[datetime]:
    if not val:
        return None
    try:
        dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


class TelegramOutbox:
    """Durable SQLite outbox preventing message loss on proxy/container restarts."""

    def __init__(
        self,
        db_path: Union[str, Path],
        *,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db_path = str(Path(db_path).resolve().absolute())
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._manager: Optional[SQLiteConnectionManager] = None
        self._db: Optional[aiosqlite.Connection] = None
        self._init_lock = asyncio.Lock()

    async def initialize(self) -> None:
        async with self._init_lock:
            if self._db is not None:
                return
            mgr = SQLiteConnectionManager.for_path(self.db_path)
            conn = await mgr.acquire()
            self._manager = mgr
            self._db = conn
            async with mgr.write_transaction() as tx:
                await tx.execute(
                    """
                    CREATE TABLE IF NOT EXISTS telegram_outbox (
                        id TEXT PRIMARY KEY,
                        chat_id INTEGER NOT NULL,
                        kind TEXT NOT NULL DEFAULT 'message',
                        payload_json TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'pending',
                        attempts INTEGER NOT NULL DEFAULT 0,
                        max_attempts INTEGER NOT NULL DEFAULT 8,
                        next_retry_at TEXT NOT NULL,
                        expires_at TEXT,
                        last_error TEXT,
                        created_at TEXT NOT NULL,
                        sent_at TEXT
                    )
                    """
                )
                await tx.execute(
                    "CREATE INDEX IF NOT EXISTS idx_tg_outbox_pending ON telegram_outbox(status, next_retry_at)"
                )

    async def close(self) -> None:
        if self._manager is not None:
            await self._manager.release()
            self._manager = None
            self._db = None

    async def _ensure_init(self) -> None:
        if self._db is None:
            await self.initialize()

    async def enqueue(
        self,
        chat_id: int,
        payload: Dict[str, Any],
        *,
        kind: str = "message",
        ttl_seconds: Optional[float] = None,
        max_attempts: int = 8,
    ) -> str:
        await self._ensure_init()
        assert self._manager is not None
        now = self._now_fn()
        item_id = str(uuid.uuid4())
        expires_at = (now + timedelta(seconds=float(ttl_seconds))).isoformat() if ttl_seconds else None
        async with self._manager.write_transaction() as tx:
            await tx.execute(
                """
                INSERT INTO telegram_outbox
                    (id, chat_id, kind, payload_json, status, attempts, max_attempts, next_retry_at, expires_at, created_at)
                VALUES (?, ?, ?, ?, 'pending', 0, ?, ?, ?, ?)
                """,
                (
                    item_id,
                    int(chat_id),
                    str(kind),
                    json.dumps(payload, ensure_ascii=False),
                    max(1, int(max_attempts)),
                    now.isoformat(),
                    expires_at,
                    now.isoformat(),
                ),
            )
        return item_id

    async def pending_count(self) -> int:
        await self._ensure_init()
        assert self._db is not None
        cur = await self._db.execute("SELECT COUNT(*) FROM telegram_outbox WHERE status = 'pending'")
        row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def flush(
        self,
        deliver_fn: Callable[[int, str, Dict[str, Any]], Awaitable[Any]],
        *,
        limit: int = 20,
    ) -> Dict[str, int]:
        """Attempt delivery of ready outbox entries, updating backoff or expiry."""
        await self._ensure_init()
        assert self._db is not None and self._manager is not None
        now = self._now_fn()
        now_str = now.isoformat()

        cur = await self._db.execute(
            """
            SELECT id, chat_id, kind, payload_json, attempts, max_attempts, next_retry_at, expires_at
            FROM telegram_outbox
            WHERE status = 'pending'
            ORDER BY created_at ASC
            LIMIT ?
            """,
            (max(1, int(limit)),),
        )
        rows = await cur.fetchall()

        sent_cnt = 0
        retry_cnt = 0
        expired_cnt = 0
        failed_cnt = 0

        for item_id, chat_id, kind, payload_json, attempts, max_attempts, next_retry_at, expires_at in rows:
            exp_dt = _parse_iso(expires_at)
            if exp_dt is not None and exp_dt <= now:
                async with self._manager.write_transaction() as tx:
                    await tx.execute(
                        "UPDATE telegram_outbox SET status = 'expired' WHERE id = ?",
                        (item_id,),
                    )
                expired_cnt += 1
                continue

            retry_dt = _parse_iso(next_retry_at)
            if retry_dt is not None and retry_dt > now:
                continue

            payload = json.loads(payload_json or "{}")
            try:
                await deliver_fn(int(chat_id), str(kind), payload)
                async with self._manager.write_transaction() as tx:
                    await tx.execute(
                        "UPDATE telegram_outbox SET status = 'sent', sent_at = ? WHERE id = ?",
                        (now_str, item_id),
                    )
                sent_cnt += 1
            except Exception as exc:
                new_attempts = int(attempts or 0) + 1
                err_txt = str(exc)[:240]
                if new_attempts >= int(max_attempts or 8):
                    async with self._manager.write_transaction() as tx:
                        await tx.execute(
                            "UPDATE telegram_outbox SET status = 'failed', attempts = ?, last_error = ? WHERE id = ?",
                            (new_attempts, err_txt, item_id),
                        )
                    failed_cnt += 1
                else:
                    delay_s = _BACKOFF_STEPS[min(new_attempts - 1, len(_BACKOFF_STEPS) - 1)]
                    next_dt = (now + timedelta(seconds=delay_s)).isoformat()
                    async with self._manager.write_transaction() as tx:
                        await tx.execute(
                            "UPDATE telegram_outbox SET attempts = ?, next_retry_at = ?, last_error = ? WHERE id = ?",
                            (new_attempts, next_dt, err_txt, item_id),
                        )
                    retry_cnt += 1

        return {"sent": sent_cnt, "retried": retry_cnt, "expired": expired_cnt, "failed": failed_cnt}
