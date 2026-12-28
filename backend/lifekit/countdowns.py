"""Countdowns (down & up with smart milestones + 3-day grace) and parallel named timers."""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Union

import aiosqlite

from backend.storage.sqlite_manager import SQLiteConnectionManager

_DEFAULT_MILESTONES: Dict[str, List[int]] = {
    "exam": [14, 7, 3, 1, 0],
    "holiday": [3, 1, 0],
    "release": [1, 0],
    "habit_up": [7, 14, 30, 100],
    "general": [7, 1, 0],
}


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


def _parse_date(val: str) -> date:
    s = str(val).strip()[:10]
    return date.fromisoformat(s)


class CountdownStore:
    """Stores both countdowns (direction='down') and count-ups (direction='up') in SQLite."""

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
                    CREATE TABLE IF NOT EXISTS lifekit_countdowns (
                        id TEXT PRIMARY KEY,
                        title TEXT NOT NULL,
                        target_date TEXT NOT NULL,
                        direction TEXT NOT NULL DEFAULT 'down',
                        category TEXT NOT NULL DEFAULT 'general',
                        milestones_json TEXT NOT NULL DEFAULT '[]',
                        quiet_mode INTEGER NOT NULL DEFAULT 0,
                        pinned_widget INTEGER NOT NULL DEFAULT 0,
                        annual_repeat INTEGER NOT NULL DEFAULT 0,
                        status TEXT NOT NULL DEFAULT 'active',
                        grace_until TEXT,
                        created_at TEXT NOT NULL
                    )
                    """
                )

    async def close(self) -> None:
        if self._manager is not None:
            await self._manager.release()
            self._manager = None
            self._db = None

    async def _ensure_init(self) -> None:
        if self._db is None:
            await self.initialize()

    async def create(
        self,
        *,
        title: str,
        target_date: str,
        direction: str = "down",
        category: str = "general",
        milestones: Optional[List[int]] = None,
        quiet_mode: bool = False,
        pinned_widget: bool = False,
        annual_repeat: bool = False,
    ) -> Dict[str, Any]:
        await self._ensure_init()
        assert self._manager is not None
        d_dir = direction if direction in ("down", "up") else "down"
        if d_dir == "up" and category == "general":
            cat = "habit_up"
        else:
            cat = category if category in _DEFAULT_MILESTONES else ("habit_up" if d_dir == "up" else "general")
        ms = milestones if milestones is not None else list(_DEFAULT_MILESTONES.get(cat, [7, 1, 0]))
        cid = str(uuid.uuid4())
        now_str = self._now_fn().isoformat()
        target_clean = _parse_date(target_date).isoformat()

        async with self._manager.write_transaction() as tx:
            await tx.execute(
                """
                INSERT INTO lifekit_countdowns
                    (id, title, target_date, direction, category, milestones_json, quiet_mode,
                     pinned_widget, annual_repeat, status, grace_until, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', NULL, ?)
                """,
                (
                    cid,
                    title.strip()[:160],
                    target_clean,
                    d_dir,
                    cat,
                    json.dumps(ms),
                    1 if quiet_mode else 0,
                    1 if pinned_widget else 0,
                    1 if annual_repeat else 0,
                    now_str,
                ),
            )
        return await self.get(cid)  # type: ignore[return-value]

    async def get(self, countdown_id: str) -> Optional[Dict[str, Any]]:
        await self._ensure_init()
        assert self._db is not None
        cur = await self._db.execute("SELECT * FROM lifekit_countdowns WHERE id = ?", (countdown_id,))
        row = await cur.fetchone()
        return self._to_dict(row) if row else None

    def _to_dict(self, row: aiosqlite.Row) -> Dict[str, Any]:
        today = self._now_fn().date()
        t_date = _parse_date(row[2])
        direction = row[3]
        days_delta = (today - t_date).days if direction == "up" else (t_date - today).days
        milestones = json.loads(row[5] or "[]")
        return {
            "id": row[0],
            "title": row[1],
            "target_date": row[2],
            "direction": direction,
            "category": row[4],
            "milestones": milestones,
            "quiet_mode": bool(row[6]),
            "pinned_widget": bool(row[7]),
            "annual_repeat": bool(row[8]),
            "status": row[9],
            "grace_until": row[10],
            "created_at": row[11],
            "days": days_delta,
            "milestone_hit": (not bool(row[6]) and days_delta in milestones),
        }

    async def list_countdowns(self, *, status: str = "active", pinned_only: bool = False) -> List[Dict[str, Any]]:
        await self._ensure_init()
        assert self._db is not None
        sql = "SELECT * FROM lifekit_countdowns WHERE 1=1"
        params: List[Any] = []
        if status and status != "all":
            sql += " AND status = ?"
            params.append(status)
        if pinned_only:
            sql += " AND pinned_widget = 1"
        sql += " ORDER BY pinned_widget DESC, target_date ASC"
        cur = await self._db.execute(sql, params)
        return [self._to_dict(r) for r in await cur.fetchall()]

    async def reschedule(self, countdown_id: str, new_target_date: str) -> Optional[Dict[str, Any]]:
        await self._ensure_init()
        assert self._manager is not None
        clean = _parse_date(new_target_date).isoformat()
        async with self._manager.write_transaction() as tx:
            await tx.execute(
                "UPDATE lifekit_countdowns SET target_date = ?, grace_until = NULL, status = 'active' WHERE id = ?",
                (clean, countdown_id),
            )
        return await self.get(countdown_id)

    async def tick_day(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        """Advance annual repeats, assign 3-day grace on Day X, archive after grace, and emit milestone hits."""
        await self._ensure_init()
        assert self._db is not None and self._manager is not None
        ref = now or self._now_fn()
        today = ref.date()

        cur = await self._db.execute("SELECT * FROM lifekit_countdowns WHERE status = 'active'")
        rows = await cur.fetchall()
        milestones_triggered: List[Dict[str, Any]] = []
        evening_questions: List[Dict[str, Any]] = []

        for r in rows:
            item = self._to_dict(r)
            cid = item["id"]
            t_date = _parse_date(item["target_date"])
            if item["direction"] == "down":
                days_left = (t_date - today).days
                if not item["quiet_mode"] and days_left in item["milestones"]:
                    milestones_triggered.append({"id": cid, "title": item["title"], "days": days_left})
                if days_left == 0:
                    if item["annual_repeat"]:
                        try:
                            next_year = t_date.replace(year=t_date.year + 1)
                        except ValueError:
                            next_year = date(t_date.year + 1, 2, 28)
                        async with self._manager.write_transaction() as tx:
                            await tx.execute(
                                "UPDATE lifekit_countdowns SET target_date = ? WHERE id = ?",
                                (next_year.isoformat(), cid),
                            )
                    else:
                        grace = (today + timedelta(days=3)).isoformat()
                        async with self._manager.write_transaction() as tx:
                            await tx.execute(
                                "UPDATE lifekit_countdowns SET grace_until = COALESCE(grace_until, ?) WHERE id = ?",
                                (grace, cid),
                            )
                        evening_questions.append({"id": cid, "title": item["title"]})
                elif days_left < 0 and item.get("grace_until"):
                    if today > _parse_date(item["grace_until"]):
                        async with self._manager.write_transaction() as tx:
                            await tx.execute(
                                "UPDATE lifekit_countdowns SET status = 'archived' WHERE id = ?",
                                (cid,),
                            )
            else:
                days_up = (today - t_date).days
                if not item["quiet_mode"] and days_up in item["milestones"]:
                    milestones_triggered.append({"id": cid, "title": item["title"], "days": days_up})

        return {"milestones_triggered": milestones_triggered, "evening_questions": evening_questions}


class TimerStore:
    """Parallel named timers persisted in `lifekit_timers`."""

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
                    CREATE TABLE IF NOT EXISTS lifekit_timers (
                        id TEXT PRIMARY KEY,
                        label TEXT NOT NULL,
                        duration_sec INTEGER NOT NULL,
                        ends_at TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'running',
                        channel_origin TEXT NOT NULL DEFAULT 'mas',
                        created_at TEXT NOT NULL
                    )
                    """
                )

    async def close(self) -> None:
        if self._manager is not None:
            await self._manager.release()
            self._manager = None
            self._db = None

    async def _ensure_init(self) -> None:
        if self._db is None:
            await self.initialize()

    async def start_timer(
        self,
        *,
        label: str,
        duration_sec: int,
        channel_origin: str = "mas",
    ) -> Dict[str, Any]:
        await self._ensure_init()
        assert self._manager is not None
        dur = max(1, int(duration_sec))
        now = self._now_fn()
        ends_at = now + timedelta(seconds=dur)
        tid = str(uuid.uuid4())[:12]
        async with self._manager.write_transaction() as tx:
            await tx.execute(
                """
                INSERT INTO lifekit_timers (id, label, duration_sec, ends_at, status, channel_origin, created_at)
                VALUES (?, ?, ?, ?, 'running', ?, ?)
                """,
                (tid, (label or "Таймер").strip()[:80], dur, ends_at.isoformat(), channel_origin, now.isoformat()),
            )
        return {
            "id": tid,
            "label": (label or "Таймер").strip()[:80],
            "duration_sec": dur,
            "ends_at": ends_at.isoformat(),
            "remaining_sec": dur,
            "status": "running",
            "channel_origin": channel_origin,
        }

    async def list_timers(self, *, status: str = "running") -> List[Dict[str, Any]]:
        await self._ensure_init()
        assert self._db is not None
        now = self._now_fn()
        sql = "SELECT id, label, duration_sec, ends_at, status, channel_origin, created_at FROM lifekit_timers"
        params: List[Any] = []
        if status != "all":
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY ends_at ASC"
        cur = await self._db.execute(sql, params)
        out: List[Dict[str, Any]] = []
        for tid, lbl, dur, ends_at, st, origin, created_at in await cur.fetchall():
            end_dt = _parse_iso(ends_at) or now
            rem = max(0, int((end_dt - now).total_seconds()))
            out.append(
                {
                    "id": tid,
                    "label": lbl,
                    "duration_sec": int(dur),
                    "ends_at": ends_at,
                    "remaining_sec": rem,
                    "status": st,
                    "channel_origin": origin,
                    "created_at": created_at,
                }
            )
        return out

    async def poll_due_timers(self) -> List[Dict[str, Any]]:
        await self._ensure_init()
        assert self._manager is not None
        running = await self.list_timers(status="running")
        fired = [t for t in running if t["remaining_sec"] <= 0]
        if fired:
            async with self._manager.write_transaction() as tx:
                for t in fired:
                    await tx.execute("UPDATE lifekit_timers SET status = 'fired' WHERE id = ?", (t["id"],))
                    t["status"] = "fired"
        return fired

    async def cancel_timer(self, timer_id: str) -> bool:
        await self._ensure_init()
        assert self._manager is not None
        async with self._manager.write_transaction() as tx:
            cur = await tx.execute("UPDATE lifekit_timers SET status = 'cancelled' WHERE id = ?", (timer_id,))
            return (cur.rowcount or 0) > 0
