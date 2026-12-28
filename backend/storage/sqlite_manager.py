"""Shared async SQLite connection manager (1 connection + 1 write lock + BEGIN IMMEDIATE per DB path)."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Dict, Optional, Union
import weakref

import aiosqlite


class _RollbackOnErrorLock:
    """Async lock wrapper that rolls back any dangling transaction if an exception escapes."""

    def __init__(self, manager: "SQLiteConnectionManager", lock: asyncio.Lock) -> None:
        self._manager = manager
        self._lock = lock

    def locked(self) -> bool:
        return self._lock.locked()

    async def acquire(self) -> bool:
        return await self._lock.acquire()

    def release(self) -> None:
        self._lock.release()

    async def __aenter__(self) -> "_RollbackOnErrorLock":
        await self._lock.acquire()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        try:
            if exc_type is not None:
                conn = self._manager._conn
                if conn is not None and conn.in_transaction:
                    try:
                        await conn.rollback()
                    except Exception:
                        pass
        finally:
            self._lock.release()
        return False


class SQLiteConnectionManager:
    """
    Coordinates a single shared `aiosqlite.Connection` and single `asyncio.Lock`
    per resolved database file path (scoped to the active asyncio event loop).

    Eliminates `database is locked` contention when multiple stores
    (MemoryStore, ReminderStore, NoticeQueue, RecipeEngine) share `memory.db`,
    or when TraceStore + TelemetryStore share `telemetry.db`.
    """

    _loop_registries: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, SQLiteConnectionManager]]" = (
        weakref.WeakKeyDictionary()
    )

    def __init__(self, db_path: Union[str, Path]) -> None:
        self.db_path = str(Path(db_path).resolve().absolute())
        self._conn: Optional[aiosqlite.Connection] = None
        self._init_lock = asyncio.Lock()
        self._raw_write_lock = asyncio.Lock()
        self._write_lock = _RollbackOnErrorLock(self, self._raw_write_lock)
        self._ref_count = 0
        self._loop_ref: Optional[weakref.ReferenceType[asyncio.AbstractEventLoop]] = None

    @classmethod
    def for_path(cls, db_path: Union[str, Path]) -> "SQLiteConnectionManager":
        resolved = str(Path(db_path).resolve().absolute())
        loop = asyncio.get_running_loop()
        per_loop = cls._loop_registries.get(loop)
        if per_loop is None:
            per_loop = {}
            cls._loop_registries[loop] = per_loop
        mgr = per_loop.get(resolved)
        if mgr is None:
            mgr = cls(resolved)
            mgr._loop_ref = weakref.ref(loop)
            per_loop[resolved] = mgr
        return mgr

    @classmethod
    async def close_all(cls) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        per_loop = cls._loop_registries.get(loop)
        if not per_loop:
            return
        for mgr in list(per_loop.values()):
            await mgr.force_close()

    def _unregister(self) -> None:
        if self._loop_ref is None:
            return
        loop = self._loop_ref()
        if loop is None:
            return
        per_loop = self._loop_registries.get(loop)
        if per_loop is not None and per_loop.get(self.db_path) is self:
            per_loop.pop(self.db_path, None)

    @property
    def write_lock(self) -> _RollbackOnErrorLock:
        return self._write_lock

    @property
    def connection(self) -> Optional[aiosqlite.Connection]:
        return self._conn

    @property
    def ref_count(self) -> int:
        return self._ref_count

    async def acquire(self) -> aiosqlite.Connection:
        """Open (if needed) and return the shared WAL connection, incrementing ref_count."""
        async with self._init_lock:
            if self._conn is None:
                Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
                conn = await aiosqlite.connect(self.db_path)
                conn.row_factory = aiosqlite.Row
                try:
                    await conn.execute("PRAGMA journal_mode=WAL")
                    await conn.execute("PRAGMA busy_timeout=5000")
                    await conn.execute("PRAGMA synchronous=NORMAL")
                    await conn.execute("PRAGMA foreign_keys=ON")
                except BaseException:
                    await conn.close()
                    raise
                self._conn = conn
            self._ref_count += 1
            return self._conn

    async def release(self) -> None:
        """Decrement ref_count and close the underlying connection when the last user releases it."""
        async with self._init_lock:
            if self._ref_count > 0:
                self._ref_count -= 1
            if self._ref_count <= 0 and self._conn is not None:
                async with self._raw_write_lock:
                    conn = self._conn
                    self._conn = None
                    self._ref_count = 0
                    self._unregister()
                    if conn is not None:
                        await conn.close()

    async def force_close(self) -> None:
        """Unconditionally close the shared connection (e.g. shutdown cleanup)."""
        async with self._init_lock:
            async with self._raw_write_lock:
                conn = self._conn
                self._conn = None
                self._ref_count = 0
                self._unregister()
                if conn is not None:
                    await conn.close()

    @asynccontextmanager
    async def write_transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        """Serialize writes via single asyncio.Lock + BEGIN IMMEDIATE + commit/rollback."""
        auto_acquired = self._conn is None
        if auto_acquired:
            await self.acquire()
        assert self._conn is not None
        conn = self._conn
        try:
            async with self._raw_write_lock:
                await conn.execute("BEGIN IMMEDIATE")
                try:
                    yield conn
                    if conn.in_transaction:
                        await conn.commit()
                except BaseException:
                    try:
                        if conn.in_transaction:
                            await conn.rollback()
                    except Exception:
                        pass
                    raise
        finally:
            if auto_acquired:
                await self.release()
