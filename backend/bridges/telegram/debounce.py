"""Sliding pre-AgentLoop debouncer (3.5s..12s), 30-msg ring cache, edit diff, and callback TTL guard."""
from __future__ import annotations

import asyncio
import difflib
import json
import logging
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Deque, Dict, List, Optional, Union

import aiosqlite

from backend.storage.sqlite_manager import SQLiteConnectionManager

logger = logging.getLogger("monika.telegram.debounce")


@dataclass
class BufferedMessage:
    message_id: int
    chat_id: int
    user_id: int
    text: str
    reply_to_message_id: Optional[int] = None
    reply_quote: str = ""
    attachments: List[Dict[str, Any]] = field(default_factory=list)
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass
class IncomingBurst:
    chat_id: int
    user_id: int
    messages: List[BufferedMessage]

    @property
    def combined_text(self) -> str:
        return "\n".join(m.text for m in self.messages if m.text).strip()

    @property
    def last_message_id(self) -> int:
        return self.messages[-1].message_id if self.messages else 0

    @property
    def reply_quotes(self) -> List[str]:
        return [m.reply_quote for m in self.messages if m.reply_quote]

    @property
    def all_attachments(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for m in self.messages:
            out.extend(m.attachments)
        return out


class SlidingDebouncer:
    """
    Merges rapid consecutive player messages BEFORE entering AgentLoop.
    Never calls task.cancel() on an in-flight AgentLoop turn; messages arriving while
    AgentLoop is busy wait safely in the per-chat buffer for the very next turn.
    """

    def __init__(
        self,
        on_burst_ready: Callable[[IncomingBurst], Awaitable[Any]],
        *,
        short_delay_s: float = 3.5,
        long_delay_s: float = 1.5,
        max_wait_s: float = 12.0,
        now_monotonic: Optional[Callable[[], float]] = None,
    ) -> None:
        self._on_burst_ready = on_burst_ready
        self.short_delay_s = max(0.05, float(short_delay_s))
        self.long_delay_s = max(0.05, float(long_delay_s))
        self.max_wait_s = max(self.short_delay_s, float(max_wait_s))
        self._now_mono = now_monotonic or (lambda: asyncio.get_running_loop().time())

        self._buffers: Dict[int, List[BufferedMessage]] = {}
        self._first_ts: Dict[int, float] = {}
        self._timers: Dict[int, asyncio.Task] = {}
        self._chat_locks: Dict[int, asyncio.Lock] = {}
        self._in_flight: set[int] = set()

    def is_chat_in_flight(self, chat_id: int) -> bool:
        return chat_id in self._in_flight

    def has_pending(self, chat_id: int) -> bool:
        return bool(self._buffers.get(chat_id))

    async def push(self, msg: BufferedMessage) -> None:
        chat_id = msg.chat_id
        buf = self._buffers.setdefault(chat_id, [])
        if not buf:
            self._first_ts[chat_id] = self._now_mono()
        buf.append(msg)

        # Cancel ONLY the pre-AgentLoop timer (never an active AgentLoop turn!)
        old_timer = self._timers.pop(chat_id, None)
        if old_timer is not None and not old_timer.done():
            old_timer.cancel()

        is_long_or_question = len(msg.text) > 160 or (msg.text.endswith("?") and len(msg.text) > 25)
        delay = self.long_delay_s if is_long_or_question else self.short_delay_s
        elapsed = max(0.0, self._now_mono() - self._first_ts.get(chat_id, self._now_mono()))
        remaining_cap = max(0.05, self.max_wait_s - elapsed)
        effective_delay = min(delay, remaining_cap)

        self._timers[chat_id] = asyncio.create_task(self._wait_and_flush(chat_id, effective_delay))

    def replace_pending_text(self, chat_id: int, message_id: int, new_text: str) -> bool:
        """Silently replace text if message is still waiting inside pre-AgentLoop debounce buffer."""
        buf = self._buffers.get(chat_id)
        if not buf:
            return False
        for item in buf:
            if item.message_id == message_id:
                item.text = new_text
                return True
        return False

    async def _wait_and_flush(self, chat_id: int, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        await self.flush_chat(chat_id)

    async def flush_chat(self, chat_id: int) -> None:
        lock = self._chat_locks.setdefault(chat_id, asyncio.Lock())
        async with lock:
            buf = self._buffers.pop(chat_id, None)
            self._first_ts.pop(chat_id, None)
            self._timers.pop(chat_id, None)
            if not buf:
                return
            burst = IncomingBurst(chat_id=chat_id, user_id=buf[0].user_id, messages=list(buf))
            self._in_flight.add(chat_id)
            try:
                await self._on_burst_ready(burst)
            finally:
                self._in_flight.discard(chat_id)

    async def shutdown(self) -> None:
        for task in list(self._timers.values()):
            if not task.done():
                task.cancel()
        self._timers.clear()


def evaluate_edit_diff(old_text: str, new_text: str, *, typo_threshold: float = 0.70) -> Dict[str, Any]:
    """Compare edited message against original: >=0.70 similarity = minor typo (silent update)."""
    a = (old_text or "").strip()
    b = (new_text or "").strip()
    if not a and not b:
        return {"meaning_changed": False, "ratio": 1.0}
    ratio = difflib.SequenceMatcher(None, a.lower(), b.lower()).ratio()
    return {
        "meaning_changed": ratio < typo_threshold,
        "ratio": round(ratio, 3),
        "old_text": a,
        "new_text": b,
    }


class MessageRingCache:
    """Ring cache of last 30 Telegram messages per chat (RAM + SQLite persistence)."""

    def __init__(self, db_path: Optional[Union[str, Path]] = None, *, maxlen: int = 30) -> None:
        self.maxlen = max(5, int(maxlen))
        self.db_path = str(Path(db_path).resolve().absolute()) if db_path else None
        self._cache: Dict[int, Deque[Dict[str, Any]]] = {}
        self._manager: Optional[SQLiteConnectionManager] = None
        self._db: Optional[aiosqlite.Connection] = None

    async def initialize(self) -> None:
        if not self.db_path or self._db is not None:
            return
        mgr = SQLiteConnectionManager.for_path(self.db_path)
        conn = await mgr.acquire()
        self._manager = mgr
        self._db = conn
        async with mgr.write_transaction() as tx:
            await tx.execute(
                """
                CREATE TABLE IF NOT EXISTS telegram_message_cache (
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    role TEXT NOT NULL,
                    text TEXT NOT NULL,
                    reply_to_id INTEGER,
                    ts TEXT NOT NULL,
                    PRIMARY KEY (chat_id, message_id)
                )
                """
            )
        cur = await self._db.execute(
            "SELECT chat_id, message_id, role, text, reply_to_id, ts FROM telegram_message_cache ORDER BY ts ASC"
        )
        for chat_id, message_id, role, text, reply_to_id, ts in await cur.fetchall():
            dq = self._cache.setdefault(int(chat_id), deque(maxlen=self.maxlen))
            dq.append(
                {
                    "message_id": int(message_id),
                    "role": role,
                    "text": text,
                    "reply_to_id": reply_to_id,
                    "ts": ts,
                }
            )

    async def close(self) -> None:
        if self._manager is not None:
            await self._manager.release()
            self._manager = None
            self._db = None

    async def record(
        self,
        chat_id: int,
        message_id: int,
        role: str,
        text: str,
        *,
        reply_to_id: Optional[int] = None,
        ts: Optional[str] = None,
    ) -> None:
        if not message_id:
            return
        ts_val = ts or datetime.now(timezone.utc).isoformat()
        entry = {
            "message_id": int(message_id),
            "role": str(role),
            "text": str(text or ""),
            "reply_to_id": reply_to_id,
            "ts": ts_val,
        }
        dq = self._cache.setdefault(int(chat_id), deque(maxlen=self.maxlen))
        # Update existing or append
        replaced = False
        for idx, ex in enumerate(dq):
            if ex["message_id"] == int(message_id):
                dq[idx] = entry
                replaced = True
                break
        if not replaced:
            dq.append(entry)

        if self._manager is not None:
            async with self._manager.write_transaction() as tx:
                await tx.execute(
                    """
                    INSERT INTO telegram_message_cache (chat_id, message_id, role, text, reply_to_id, ts)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(chat_id, message_id) DO UPDATE SET
                        text = excluded.text,
                        ts = excluded.ts
                    """,
                    (int(chat_id), int(message_id), str(role), str(text or ""), reply_to_id, ts_val),
                )

    def lookup(self, chat_id: int, message_id: int) -> Optional[Dict[str, Any]]:
        dq = self._cache.get(int(chat_id))
        if not dq:
            return None
        for item in dq:
            if item["message_id"] == int(message_id):
                return dict(item)
        return None


class CallbackGuard:
    """Enforces TTL expiration and idempotency lock on Telegram inline callback queries."""

    def __init__(
        self,
        *,
        default_ttl_seconds: float = 900.0,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.default_ttl_seconds = float(default_ttl_seconds)
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._issued_at: Dict[str, datetime] = {}
        self._consumed: Dict[str, datetime] = {}
        self._locks: Dict[str, asyncio.Lock] = {}

    def register_token(self, token: str, *, ttl_seconds: Optional[float] = None) -> None:
        ttl = float(ttl_seconds if ttl_seconds is not None else self.default_ttl_seconds)
        self._issued_at[token] = self._now_fn() + timedelta(seconds=ttl)

    def lock_for(self, key: str) -> asyncio.Lock:
        return self._locks.setdefault(key, asyncio.Lock())

    def try_consume(self, key: str, *, ttl_seconds: Optional[float] = None) -> Tuple_Result:  # type: ignore[name-defined]
        now = self._now_fn()
        if key in self._consumed:
            return False, "duplicate"
        exp = self._issued_at.get(key)
        if exp is not None and exp < now:
            return False, "expired"
        if ttl_seconds is not None and exp is None:
            # No pre-registration; allow consume once
            pass
        self._consumed[key] = now
        # Bound memory
        if len(self._consumed) > 512:
            oldest = sorted(self._consumed.items(), key=lambda x: x[1])[:128]
            for k, _ in oldest:
                self._consumed.pop(k, None)
        return True, "ok"


Tuple_Result = Any
