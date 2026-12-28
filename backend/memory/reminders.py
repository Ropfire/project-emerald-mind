"""Smart reminders and recurring promises store backed by SQLite (aiosqlite + RFC-5545 rrule)."""
from __future__ import annotations

import asyncio
import calendar
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Union

import aiosqlite
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from backend.storage.sqlite_manager import SQLiteConnectionManager

logger = logging.getLogger("monika.reminders")

_VALID_STATUSES = {"pending", "completed"}
AUTO_AGENDA_TTL_HOURS = 48
AUTO_AGENDA_MAX_MENTIONS = 2
OVERDUE_GRACE_HOURS = 24.0
_DAY_CODE_TO_IDX = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}
_RU_WEEKDAY_MAP = {
    "понедельник": "MO", "понедельникам": "MO", "пн": "MO",
    "вторник": "TU", "вторникам": "TU", "вт": "TU",
    "среда": "WE", "среду": "WE", "средам": "WE", "ср": "WE",
    "четверг": "TH", "четвергам": "TH", "чт": "TH",
    "пятница": "FR", "пятницу": "FR", "пятницам": "FR", "пт": "FR",
    "суббота": "SA", "субботу": "SA", "субботам": "SA", "сб": "SA",
    "воскресенье": "SU", "воскресеньям": "SU", "вс": "SU",
}


def _parse_iso_utc(value: Optional[Union[str, datetime]]) -> Optional[datetime]:
    """Parses a datetime or ISO-8601 string and normalizes to timezone-aware UTC."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError as exc:
            raise ValueError(f"Некорректный формат даты/времени due_at: {value!r}") from exc
    else:
        raise ValueError("due_at должен быть строкой ISO-8601 или datetime")

    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_russian_recurrence(phrase: str) -> Optional[Dict[str, str]]:
    """Parse natural Russian recurrence phrase into RFC-5545-like rrule & human confirmation."""
    clean = (phrase or "").strip().lower()
    if not clean:
        return None

    time_m = re.search(r"(?:в\s+)?(\d{1,2})[:.](\d{2})", clean)
    by_time = ""
    if time_m:
        hh = max(0, min(23, int(time_m.group(1))))
        mm = max(0, min(59, int(time_m.group(2))))
        by_time = f";BYHOUR={hh};BYMINUTE={mm}"

    if "рабоч" in clean or "будн" in clean:
        return {"rrule": f"FREQ=WORKDAYS_RU{by_time}", "summary": "по рабочим дням РФ"}

    if "последн" in clean and "месяц" in clean:
        return {"rrule": f"FREQ=MONTHLY;BYMONTHDAY=-1{by_time}", "summary": "в последний день каждого месяца"}

    every_h = re.search(r"кажды[ей]\s+(\d{1,3})\s*час", clean)
    if every_h:
        iv = max(1, int(every_h.group(1)))
        return {"rrule": f"FREQ=HOURLY;INTERVAL={iv}", "summary": f"каждые {iv} ч."}

    every_d = re.search(r"кажды[ей]\s+(\d{1,3})\s*(?:дн|день)", clean)
    if every_d:
        iv = max(1, int(every_d.group(1)))
        return {"rrule": f"FREQ=DAILY;INTERVAL={iv}{by_time}", "summary": f"каждые {iv} дн."}

    matched_days = []
    for token, code in _RU_WEEKDAY_MAP.items():
        if re.search(rf"\b{re.escape(token)}\b", clean) and code not in matched_days:
            matched_days.append(code)
    if matched_days:
        return {"rrule": f"FREQ=WEEKLY;BYDAY={','.join(matched_days)}{by_time}", "summary": f"по дням ({','.join(matched_days)})"}

    if "ежеднев" in clean or "каждый день" in clean:
        return {"rrule": f"FREQ=DAILY{by_time}", "summary": "ежедневно"}
    if "выходн" in clean:
        return {"rrule": f"FREQ=WEEKLY;BYDAY=SA,SU{by_time}", "summary": "по выходным"}
    return None


def _parse_rrule_parts(rrule: str) -> Dict[str, str]:
    parts: Dict[str, str] = {}
    for seg in (rrule or "").strip().split(";"):
        if "=" in seg:
            k, v = seg.split("=", 1)
            parts[k.strip().upper()] = v.strip().upper()
    return parts


def compute_next_occurrence(
    rrule: str,
    base_dt: datetime,
    *,
    is_workday_fn: Optional[Callable[[datetime], bool]] = None,
) -> Optional[datetime]:
    """Compute next occurrence strictly after `base_dt` for supported LifeKit rrule schemes."""
    parts = _parse_rrule_parts(rrule)
    freq = parts.get("FREQ")
    if not freq:
        return None

    interval = max(1, int(parts.get("INTERVAL") or 1))
    ref = base_dt if base_dt.tzinfo else base_dt.replace(tzinfo=timezone.utc)

    def _apply_time(dt: datetime) -> datetime:
        hh = int(parts["BYHOUR"]) if "BYHOUR" in parts else dt.hour
        mm = int(parts["BYMINUTE"]) if "BYMINUTE" in parts else dt.minute
        return dt.replace(hour=max(0, min(23, hh)), minute=max(0, min(59, mm)), second=0, microsecond=0)

    if freq == "HOURLY":
        return ref + timedelta(hours=interval)

    if freq == "DAILY":
        nxt = _apply_time(ref + timedelta(days=interval))
        if nxt <= ref:
            nxt = _apply_time(nxt + timedelta(days=1))
        return nxt

    if freq == "WORKDAYS_RU":
        work_check = is_workday_fn or (lambda d: d.weekday() < 5)
        cand = _apply_time(ref + timedelta(days=1))
        for _ in range(31):
            if work_check(cand):
                return cand
            cand = _apply_time(cand + timedelta(days=1))
        return cand

    if freq == "WEEKLY":
        byday_raw = parts.get("BYDAY") or ""
        target_days = [_DAY_CODE_TO_IDX[c.strip()] for c in byday_raw.split(",") if c.strip() in _DAY_CODE_TO_IDX]
        if not target_days:
            target_days = [ref.weekday()]
        for offset in range(1, 15):
            cand = _apply_time(ref + timedelta(days=offset))
            if cand.weekday() in target_days:
                return cand
        return _apply_time(ref + timedelta(days=7 * interval))

    if freq == "MONTHLY":
        bymonthday = int(parts.get("BYMONTHDAY") or ref.day)
        year, month = ref.year, ref.month + interval
        while month > 12:
            year += 1
            month -= 12
        last_day = calendar.monthrange(year, month)[1]
        day = last_day if bymonthday == -1 else max(1, min(last_day, bymonthday))
        return _apply_time(ref.replace(year=year, month=month, day=day))

    return None


def _row_to_dict(row: aiosqlite.Row) -> Dict[str, Any]:
    keys = row.keys()
    return {
        "id": row["id"],
        "text": row["text"],
        "due_at": row["due_at"],
        "status": row["status"],
        "source": row["source"],
        "created_at": row["created_at"],
        "completed_at": row["completed_at"],
        "notified_at": row["notified_at"],
        "rrule": row["rrule"] if "rrule" in keys else None,
        "repeat_mode": row["repeat_mode"] if "repeat_mode" in keys else "calendar",
        "importance": row["importance"] if "importance" in keys else "normal",
        "group_tag": row["group_tag"] if "group_tag" in keys else "general",
        "paused": bool(row["paused"]) if "paused" in keys else False,
        "preferred_channel": row["preferred_channel"] if "preferred_channel" in keys else "auto",
        "streak_count": int(row["streak_count"] or 0) if "streak_count" in keys else 0,
        "last_completed_at": row["last_completed_at"] if "last_completed_at" in keys else None,
        "snooze_until": row["snooze_until"] if "snooze_until" in keys else None,
        "linked_fact_id": row["linked_fact_id"] if "linked_fact_id" in keys else None,
        "mention_count": int(row["mention_count"] or 0) if "mention_count" in keys else 0,
        "max_mentions": row["max_mentions"] if "max_mentions" in keys else None,
        "expires_at": row["expires_at"] if "expires_at" in keys else None,
    }


class ReminderStore:
    """
    SQLite-backed store for Monika's one-shot and recurring (`rrule`) reminders and promises.
    """

    def __init__(
        self,
        db_path: Union[str, Path],
        *,
        is_workday_fn: Optional[Callable[[datetime], bool]] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ):
        self.db_path = str(Path(db_path).resolve().absolute())
        self._is_workday_fn = is_workday_fn
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._db: Optional[aiosqlite.Connection] = None
        self._manager: Optional[SQLiteConnectionManager] = None
        self._initialize_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()

    async def initialize(self) -> None:
        async with self._initialize_lock:
            if self._db is not None:
                return
            mgr = SQLiteConnectionManager.for_path(self.db_path)
            connection = await mgr.acquire()
            self._manager = mgr
            self._write_lock = mgr.write_lock
            self._db = connection
            try:
                async with mgr.write_transaction():
                    await connection.execute(
                        """
                        CREATE TABLE IF NOT EXISTS reminders (
                            id TEXT PRIMARY KEY,
                            text TEXT NOT NULL,
                            due_at TEXT,
                            status TEXT NOT NULL DEFAULT 'pending',
                            source TEXT NOT NULL DEFAULT 'chat',
                            created_at TEXT NOT NULL,
                            completed_at TEXT,
                            notified_at TEXT
                        )
                        """
                    )
                    cur = await connection.execute("PRAGMA table_info(reminders)")
                    cols = {r[1] for r in await cur.fetchall()}
                    migrations = (
                        ("rrule", "TEXT"),
                        ("repeat_mode", "TEXT NOT NULL DEFAULT 'calendar'"),
                        ("importance", "TEXT NOT NULL DEFAULT 'normal'"),
                        ("group_tag", "TEXT DEFAULT 'general'"),
                        ("paused", "INTEGER NOT NULL DEFAULT 0"),
                        ("preferred_channel", "TEXT DEFAULT 'auto'"),
                        ("streak_count", "INTEGER NOT NULL DEFAULT 0"),
                        ("last_completed_at", "TEXT"),
                        ("snooze_until", "TEXT"),
                        ("linked_fact_id", "TEXT"),
                        ("mention_count", "INTEGER NOT NULL DEFAULT 0"),
                        ("max_mentions", "INTEGER"),
                        ("expires_at", "TEXT"),
                    )
                    for col_name, col_def in migrations:
                        if col_name not in cols:
                            await connection.execute(f"ALTER TABLE reminders ADD COLUMN {col_name} {col_def}")
                    await connection.execute("CREATE INDEX IF NOT EXISTS idx_reminders_status ON reminders(status)")
                    await connection.execute("CREATE INDEX IF NOT EXISTS idx_reminders_due_at ON reminders(due_at)")
                    await connection.execute("CREATE INDEX IF NOT EXISTS idx_reminders_linked_fact ON reminders(linked_fact_id)")
            except BaseException:
                self._db = None
                self._manager = None
                await mgr.release()
                raise

    async def close(self) -> None:
        mgr = self._manager
        self._manager = None
        if mgr is not None:
            self._db = None
            await mgr.release()
        elif self._db is not None:
            await self._db.close()
            self._db = None

    async def _ensure_db(self) -> aiosqlite.Connection:
        if self._db is None:
            await self.initialize()
        assert self._db is not None
        return self._db

    async def add(
        self,
        text: str,
        due_at: Optional[Union[str, datetime]] = None,
        source: str = "chat",
        *,
        rrule: Optional[str] = None,
        repeat_mode: str = "calendar",
        importance: str = "normal",
        group_tag: str = "general",
        preferred_channel: str = "auto",
        linked_fact_id: Optional[str] = None,
        max_mentions: Optional[int] = None,
        ttl_hours: Optional[float] = None,
        expires_at: Optional[Union[str, datetime]] = None,
    ) -> Dict[str, Any]:
        clean_text = (text or "").strip()
        if not clean_text:
            raise ValueError("Текст напоминания не может быть пустым")
        if len(clean_text) > 500:
            raise ValueError("Текст напоминания слишком длинный (максимум 500 символов)")

        now_dt = self._now_fn()
        due_dt = _parse_iso_utc(due_at)
        due_iso = due_dt.isoformat() if due_dt is not None else None
        clean_source = (source or "chat").strip()[:64] or "chat"
        rmode = repeat_mode if repeat_mode in ("calendar", "from_completion") else "calendar"
        imp = importance if importance in ("normal", "important") else "normal"
        grp = (group_tag or "general").strip().lower()[:32] or "general"
        chan = preferred_channel if preferred_channel in ("auto", "mas", "telegram", "speaker") else "auto"
        reminder_id = str(uuid.uuid4())
        created_iso = now_dt.isoformat()

        eff_max_mentions: Optional[int] = max_mentions
        if eff_max_mentions is None and clean_source == "auto_agenda":
            eff_max_mentions = AUTO_AGENDA_MAX_MENTIONS
        if eff_max_mentions is not None:
            eff_max_mentions = max(1, int(eff_max_mentions))

        exp_dt = _parse_iso_utc(expires_at)
        if exp_dt is None:
            if ttl_hours is not None:
                exp_dt = now_dt + timedelta(hours=max(0.01, float(ttl_hours)))
            elif clean_source == "auto_agenda":
                exp_dt = now_dt + timedelta(hours=AUTO_AGENDA_TTL_HOURS)
        expires_iso = exp_dt.isoformat() if exp_dt is not None else None

        db = await self._ensure_db()
        async with self._write_lock:
            await db.execute(
                """
                INSERT INTO reminders
                (id, text, due_at, status, source, created_at, completed_at, notified_at,
                 rrule, repeat_mode, importance, group_tag, paused, preferred_channel, streak_count,
                 linked_fact_id, mention_count, max_mentions, expires_at)
                VALUES (?, ?, ?, 'pending', ?, ?, NULL, NULL, ?, ?, ?, ?, 0, ?, 0, ?, 0, ?, ?)
                """,
                (
                    reminder_id, clean_text, due_iso, clean_source, created_iso,
                    rrule, rmode, imp, grp, chan,
                    linked_fact_id, eff_max_mentions, expires_iso,
                ),
            )
            await db.commit()

        try:
            from backend.security.action_log import log_action

            log_action(
                "reminder",
                "reminder.add",
                actor=clean_source,
                details={
                    "id": reminder_id,
                    "due_at": due_iso,
                    "rrule": rrule,
                    "group_tag": grp,
                    "linked_fact_id": linked_fact_id,
                },
            )
        except Exception:
            pass

        return {
            "id": reminder_id,
            "text": clean_text,
            "due_at": due_iso,
            "status": "pending",
            "source": clean_source,
            "created_at": created_iso,
            "completed_at": None,
            "notified_at": None,
            "rrule": rrule,
            "repeat_mode": rmode,
            "importance": imp,
            "group_tag": grp,
            "paused": False,
            "preferred_channel": chan,
            "streak_count": 0,
            "last_completed_at": None,
            "snooze_until": None,
            "linked_fact_id": linked_fact_id,
            "mention_count": 0,
            "max_mentions": eff_max_mentions,
            "expires_at": expires_iso,
        }

    async def add_auto_agenda(
        self,
        text: str,
        *,
        due_at: Optional[Union[str, datetime]] = None,
        linked_fact_id: Optional[str] = None,
        ttl_hours: float = AUTO_AGENDA_TTL_HOURS,
        max_mentions: int = AUTO_AGENDA_MAX_MENTIONS,
        group_tag: str = "auto_agenda",
    ) -> str:
        """Create an auto_agenda reminder with hard TTL=48h and max_mentions=2, returning its ID."""
        eff_due = due_at if due_at is not None else self._now_fn()
        item = await self.add(
            text=text,
            due_at=eff_due,
            source="auto_agenda",
            group_tag=group_tag,
            linked_fact_id=linked_fact_id,
            ttl_hours=ttl_hours,
            max_mentions=max_mentions,
        )
        return str(item["id"])

    async def expire_stale_auto_agenda(
        self,
        now: Optional[Union[str, datetime]] = None,
        *,
        overdue_grace_hours: float = OVERDUE_GRACE_HOURS,
    ) -> List[str]:
        """Auto-complete stale auto_agenda entries AND notified ordinary reminders past due_at + grace."""
        db = await self._ensure_db()
        now_dt = _parse_iso_utc(now) if now is not None else self._now_fn()
        assert now_dt is not None
        now_iso = now_dt.isoformat()
        grace_delta = timedelta(hours=max(0.0, float(overdue_grace_hours)))

        expired_ids: List[str] = []
        async with self._write_lock:
            cursor = await db.execute(
                """
                SELECT * FROM reminders
                WHERE status = 'pending'
                  AND (
                      source = 'auto_agenda'
                      OR expires_at IS NOT NULL
                      OR max_mentions IS NOT NULL
                      OR (due_at IS NOT NULL AND notified_at IS NOT NULL AND rrule IS NULL)
                  )
                """
            )
            rows = await cursor.fetchall()
            for row in rows:
                item = _row_to_dict(row)
                should_expire = False
                eff_max = item.get("max_mentions")
                if eff_max is None and item.get("source") == "auto_agenda":
                    eff_max = AUTO_AGENDA_MAX_MENTIONS
                if eff_max is not None and int(item.get("mention_count") or 0) >= int(eff_max):
                    should_expire = True

                if not should_expire:
                    exp_raw = item.get("expires_at")
                    exp_dt = None
                    if exp_raw:
                        try:
                            exp_dt = _parse_iso_utc(exp_raw)
                        except ValueError:
                            exp_dt = None
                    elif item.get("source") == "auto_agenda" and item.get("created_at"):
                        try:
                            created_dt = _parse_iso_utc(item["created_at"])
                            if created_dt is not None:
                                exp_dt = created_dt + timedelta(hours=AUTO_AGENDA_TTL_HOURS)
                        except ValueError:
                            exp_dt = None
                    if exp_dt is not None and exp_dt <= now_dt:
                        should_expire = True

                if (
                    not should_expire
                    and not item.get("rrule")
                    and item.get("due_at")
                    and item.get("notified_at")
                ):
                    snooze_active = False
                    if item.get("snooze_until"):
                        try:
                            sn_dt = _parse_iso_utc(item["snooze_until"])
                            snooze_active = sn_dt is not None and sn_dt > now_dt
                        except ValueError:
                            snooze_active = False
                    if not snooze_active:
                        try:
                            due_dt = _parse_iso_utc(item["due_at"])
                        except ValueError:
                            due_dt = None
                        if due_dt is not None and due_dt + grace_delta <= now_dt:
                            should_expire = True

                if should_expire:
                    expired_ids.append(item["id"])

            if expired_ids:
                ph = ",".join("?" for _ in expired_ids)
                await db.execute(
                    f"""
                    UPDATE reminders
                    SET status = 'completed', completed_at = COALESCE(completed_at, ?)
                    WHERE id IN ({ph}) AND status = 'pending'
                    """,
                    (now_iso, *expired_ids),
                )
                await db.commit()

        return expired_ids

    async def record_mention(
        self,
        reminder_id: str,
        *,
        now: Optional[Union[str, datetime]] = None,
    ) -> Dict[str, Any]:
        """Increment mention_count and auto-complete auto_agenda once max_mentions is reached."""
        db = await self._ensure_db()
        now_dt = _parse_iso_utc(now) if now is not None else self._now_fn()
        assert now_dt is not None
        now_iso = now_dt.isoformat()

        async with self._write_lock:
            resolved = await self._resolve_id(db, reminder_id)
            if not resolved:
                return {"id": reminder_id, "found": False, "mention_count": 0, "auto_completed": False}
            cur = await db.execute("SELECT * FROM reminders WHERE id = ?", (resolved,))
            row = await cur.fetchone()
            if row is None:
                return {"id": resolved, "found": False, "mention_count": 0, "auto_completed": False}
            item = _row_to_dict(row)
            new_count = int(item.get("mention_count") or 0) + 1
            eff_max = item.get("max_mentions")
            if eff_max is None and item.get("source") == "auto_agenda":
                eff_max = AUTO_AGENDA_MAX_MENTIONS
            auto_completed = bool(
                item.get("status") == "pending"
                and eff_max is not None
                and new_count >= int(eff_max)
            )
            if auto_completed:
                await db.execute(
                    """
                    UPDATE reminders
                    SET mention_count = ?, status = 'completed', completed_at = COALESCE(completed_at, ?)
                    WHERE id = ?
                    """,
                    (new_count, now_iso, resolved),
                )
            else:
                await db.execute(
                    "UPDATE reminders SET mention_count = ? WHERE id = ?",
                    (new_count, resolved),
                )
            await db.commit()
        return {
            "id": resolved,
            "found": True,
            "mention_count": new_count,
            "max_mentions": eff_max,
            "auto_completed": auto_completed,
        }

    async def list_active(
        self,
        limit: int = 50,
        *,
        now: Optional[Union[str, datetime]] = None,
    ) -> List[Dict[str, Any]]:
        """Expire stale auto_agenda entries and return currently active pending reminders."""
        await self.expire_stale_auto_agenda(now=now)
        return await self.list_reminders(status="pending", limit=limit)

    async def complete_by_linked_fact(
        self,
        fact_id: str,
        *,
        now: Optional[Union[str, datetime]] = None,
    ) -> List[str]:
        """Complete all pending reminders linked to the given expectation fact_id."""
        db = await self._ensure_db()
        now_dt = _parse_iso_utc(now) if now is not None else self._now_fn()
        assert now_dt is not None
        now_iso = now_dt.isoformat()
        completed_ids: List[str] = []
        async with self._write_lock:
            cur = await db.execute(
                "SELECT id FROM reminders WHERE linked_fact_id = ? AND status = 'pending'",
                (fact_id,),
            )
            rows = await cur.fetchall()
            completed_ids = [r["id"] for r in rows]
            if completed_ids:
                ph = ",".join("?" for _ in completed_ids)
                await db.execute(
                    f"""
                    UPDATE reminders
                    SET status = 'completed', completed_at = COALESCE(completed_at, ?),
                        last_completed_at = ?
                    WHERE id IN ({ph}) AND status = 'pending'
                    """,
                    (now_iso, now_iso, *completed_ids),
                )
                await db.commit()
        return completed_ids

    async def _resolve_id(self, db: aiosqlite.Connection, reminder_id: str) -> Optional[str]:
        raw = (reminder_id or "").strip()
        if not raw:
            return None
        cursor = await db.execute("SELECT id FROM reminders WHERE id = ?", (raw,))
        row = await cursor.fetchone()
        if row:
            return row["id"]
        if len(raw) >= 8:
            cursor = await db.execute("SELECT id FROM reminders WHERE id LIKE ? LIMIT 2", (f"{raw}%",))
            matches = await cursor.fetchall()
            if len(matches) == 1:
                return matches[0]["id"]
        return None

    async def get(self, reminder_id: str) -> Optional[Dict[str, Any]]:
        db = await self._ensure_db()
        resolved = await self._resolve_id(db, reminder_id)
        if not resolved:
            return None
        cursor = await db.execute("SELECT * FROM reminders WHERE id = ?", (resolved,))
        row = await cursor.fetchone()
        return _row_to_dict(row) if row else None

    async def list_reminders(
        self,
        status: Optional[str] = "pending",
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        db = await self._ensure_db()
        bounded_limit = max(1, min(int(limit), 200))
        params: List[Any] = []
        where_clause = ""
        if status and status != "all":
            if status not in _VALID_STATUSES:
                raise ValueError(f"Некорректный статус напоминаний: {status!r}")
            where_clause = "WHERE status = ?"
            params.append(status)

        query = f"""
            SELECT * FROM reminders
            {where_clause}
            ORDER BY (due_at IS NULL) ASC, due_at ASC, created_at DESC
            LIMIT ?
        """
        params.append(bounded_limit)
        cursor = await db.execute(query, params)
        rows = await cursor.fetchall()
        return [_row_to_dict(row) for row in rows]

    async def due_reminders(
        self,
        now: Optional[Union[str, datetime]] = None,
        *,
        unnotified_only: bool = False,
    ) -> List[Dict[str, Any]]:
        db = await self._ensure_db()
        now_dt = _parse_iso_utc(now) if now is not None else self._now_fn()
        assert now_dt is not None

        await self.expire_stale_auto_agenda(now=now_dt)

        sql = "SELECT * FROM reminders WHERE status = 'pending' AND COALESCE(paused, 0) = 0 AND due_at IS NOT NULL"
        if unnotified_only:
            sql += " AND notified_at IS NULL"
        sql += " ORDER BY due_at ASC, created_at ASC"

        cursor = await db.execute(sql)
        rows = await cursor.fetchall()
        due: List[Dict[str, Any]] = []
        for row in rows:
            item = _row_to_dict(row)
            eff_max = item.get("max_mentions")
            if eff_max is None and item.get("source") == "auto_agenda":
                eff_max = AUTO_AGENDA_MAX_MENTIONS
            if eff_max is not None and int(item.get("mention_count") or 0) >= int(eff_max):
                continue
            if item.get("expires_at"):
                try:
                    exp_dt = _parse_iso_utc(item["expires_at"])
                    if exp_dt is not None and exp_dt <= now_dt:
                        continue
                except ValueError:
                    pass
            if item.get("snooze_until"):
                try:
                    sn_dt = _parse_iso_utc(item["snooze_until"])
                    if sn_dt is not None and sn_dt > now_dt:
                        continue
                except ValueError:
                    pass
            try:
                due_dt = _parse_iso_utc(item["due_at"])
            except ValueError:
                continue
            if due_dt is not None and due_dt <= now_dt:
                due.append(item)
        return due

    async def complete(
        self,
        reminder_id: str,
        *,
        now: Optional[Union[str, datetime]] = None,
    ) -> bool:
        """Complete a one-shot reminder OR advance a recurring `rrule` reminder and increment streak."""
        db = await self._ensure_db()
        now_dt = _parse_iso_utc(now) if now is not None else self._now_fn()
        assert now_dt is not None
        completed_iso = now_dt.isoformat()

        async with self._write_lock:
            resolved = await self._resolve_id(db, reminder_id)
            if not resolved:
                return False
            cur = await db.execute("SELECT * FROM reminders WHERE id = ?", (resolved,))
            row = await cur.fetchone()
            if row is None:
                return False
            item = _row_to_dict(row)
            rrule = item.get("rrule")
            if rrule:
                base_dt = (
                    now_dt
                    if item.get("repeat_mode") == "from_completion" or not item.get("due_at")
                    else (_parse_iso_utc(item["due_at"]) or now_dt)
                )
                next_dt = compute_next_occurrence(rrule, base_dt, is_workday_fn=self._is_workday_fn)
                if next_dt is not None:
                    new_streak = int(item.get("streak_count") or 0) + 1
                    cursor = await db.execute(
                        """
                        UPDATE reminders
                        SET due_at = ?, status = 'pending', notified_at = NULL, snooze_until = NULL,
                            streak_count = ?, last_completed_at = ?
                        WHERE id = ?
                        """,
                        (next_dt.isoformat(), new_streak, completed_iso, resolved),
                    )
                    await db.commit()
                    return (cursor.rowcount or 0) > 0

            cursor = await db.execute(
                """
                UPDATE reminders
                SET status = 'completed', completed_at = COALESCE(completed_at, ?),
                    last_completed_at = ?, streak_count = streak_count + 1
                WHERE id = ?
                """,
                (completed_iso, completed_iso, resolved),
            )
            await db.commit()
        ok = (cursor.rowcount or 0) > 0
        try:
            from backend.security.action_log import log_action

            log_action("reminder", "reminder.complete", status="ok" if ok else "skipped", details={"id": resolved})
        except Exception:
            pass
        return ok

    async def snooze(
        self,
        reminder_id: str,
        *,
        minutes: int = 30,
        now: Optional[Union[str, datetime]] = None,
    ) -> Optional[str]:
        db = await self._ensure_db()
        now_dt = _parse_iso_utc(now) if now is not None else self._now_fn()
        assert now_dt is not None
        until_iso = (now_dt + timedelta(minutes=max(1, int(minutes)))).isoformat()
        async with self._write_lock:
            resolved = await self._resolve_id(db, reminder_id)
            if not resolved:
                return None
            await db.execute("UPDATE reminders SET snooze_until = ? WHERE id = ?", (until_iso, resolved))
            await db.commit()
        return until_iso

    async def skip_occurrence(
        self,
        reminder_id: str,
        *,
        now: Optional[Union[str, datetime]] = None,
    ) -> bool:
        db = await self._ensure_db()
        now_dt = _parse_iso_utc(now) if now is not None else self._now_fn()
        assert now_dt is not None
        async with self._write_lock:
            resolved = await self._resolve_id(db, reminder_id)
            if not resolved:
                return False
            cur = await db.execute("SELECT * FROM reminders WHERE id = ?", (resolved,))
            row = await cur.fetchone()
            if row is None:
                return False
            item = _row_to_dict(row)
            rrule = item.get("rrule")
            if rrule:
                base_dt = _parse_iso_utc(item.get("due_at")) or now_dt
                next_dt = compute_next_occurrence(rrule, base_dt, is_workday_fn=self._is_workday_fn)
                if next_dt is not None:
                    await db.execute(
                        "UPDATE reminders SET due_at = ?, notified_at = NULL, snooze_until = NULL WHERE id = ?",
                        (next_dt.isoformat(), resolved),
                    )
                    await db.commit()
                    return True
            await db.execute(
                "UPDATE reminders SET status = 'completed', completed_at = ? WHERE id = ?",
                (now_dt.isoformat(), resolved),
            )
            await db.commit()
        return True

    async def pause_group(self, group_tag: str, *, paused: bool = True) -> int:
        db = await self._ensure_db()
        grp = (group_tag or "general").strip().lower()
        async with self._write_lock:
            cursor = await db.execute(
                "UPDATE reminders SET paused = ? WHERE group_tag = ? AND status = 'pending'",
                (1 if paused else 0, grp),
            )
            await db.commit()
            return int(cursor.rowcount or 0)

    async def delete(self, reminder_id: str) -> bool:
        db = await self._ensure_db()
        async with self._write_lock:
            cursor = await db.execute("DELETE FROM reminders WHERE id = ?", (reminder_id,))
            await db.commit()
        return (cursor.rowcount or 0) > 0

    async def mark_notified(
        self,
        reminder_id: str,
        now: Optional[Union[str, datetime]] = None,
    ) -> bool:
        db = await self._ensure_db()
        notified_dt = _parse_iso_utc(now) if now is not None else self._now_fn()
        assert notified_dt is not None
        async with self._write_lock:
            cursor = await db.execute(
                "UPDATE reminders SET notified_at = ? WHERE id = ?",
                (notified_dt.isoformat(), reminder_id),
            )
            await db.commit()
        return (cursor.rowcount or 0) > 0

    async def count_pending(self) -> int:
        db = await self._ensure_db()
        cursor = await db.execute("SELECT COUNT(*) AS cnt FROM reminders WHERE status = 'pending'")
        row = await cursor.fetchone()
        return int(row["cnt"]) if row else 0

    async def format_due_prompt_block(
        self,
        now: Optional[Union[str, datetime]] = None,
        *,
        record_mentions: bool = False,
    ) -> str:
        due = await self.due_reminders(now=now)
        if not due:
            return ""
        lines = [
            "=== АКТУАЛЬНЫЕ НАПОМИНАНИЯ И ОБЕЩАНИЯ ===",
            "Подошло время мягко и естественно напомнить игроку.",
            "После упоминания или если событие уже обсудили/завершили, обязательно закрой напоминание вызовом complete_reminder(id=...).",
        ]
        for item in due[:8]:
            due_str = ""
            if item.get("due_at"):
                try:
                    dt = _parse_iso_utc(item["due_at"])
                    if dt is not None:
                        due_str = f" [{dt.astimezone().strftime('%Y-%m-%d %H:%M')}]"
                except ValueError:
                    due_str = f" [{item['due_at']}]"
            agenda_hint = ""
            if item.get("source") == "auto_agenda":
                max_m = int(item.get("max_mentions") or AUTO_AGENDA_MAX_MENTIONS)
                cur_m = int(item.get("mention_count") or 0)
                agenda_hint = f" [auto_agenda {cur_m}/{max_m}]"
                if record_mentions:
                    await self.record_mention(item["id"], now=now)
            lines.append(f"- {item['text']}{due_str}{agenda_hint} (id: {item['id']})")
        return "\n".join(lines)


class CreateReminderRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=500, description="Текст напоминания")
    due_at: Optional[str] = Field(default=None, description="Срок напоминания (ISO-8601)")
    source: str = Field(default="dashboard", max_length=64, description="Источник создания")
    rrule: Optional[str] = Field(default=None, description="Правило повторения (rrule)")
    repeat_mode: str = Field(default="calendar")
    importance: str = Field(default="normal")
    group_tag: str = Field(default="general")
    preferred_channel: str = Field(default="auto")


class PauseGroupRequest(BaseModel):
    group_tag: str
    paused: bool = True


def reminders_router(store_provider: Callable[[], Optional[ReminderStore]]) -> APIRouter:
    router = APIRouter(tags=["reminders"])

    def _get_store() -> ReminderStore:
        store = store_provider()
        if store is None:
            raise HTTPException(status_code=503, detail="Reminders store unavailable")
        return store

    @router.get("/api/reminders")
    async def list_reminders_endpoint(
        status: str = Query(default="pending"),
        limit: int = Query(default=50, ge=1, le=200),
    ):
        store = _get_store()
        try:
            items = await store.list_reminders(status=status, limit=limit)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"status": "ok", "count": len(items), "reminders": items}

    @router.post("/api/reminders")
    async def create_reminder_endpoint(req: CreateReminderRequest):
        store = _get_store()
        try:
            item = await store.add(
                text=req.text,
                due_at=req.due_at,
                source=req.source,
                rrule=req.rrule,
                repeat_mode=req.repeat_mode,
                importance=req.importance,
                group_tag=req.group_tag,
                preferred_channel=req.preferred_channel,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"status": "ok", "reminder": item}

    @router.post("/api/reminders/{reminder_id}/complete")
    async def complete_reminder_endpoint(reminder_id: str):
        store = _get_store()
        updated = await store.complete(reminder_id)
        if not updated:
            raise HTTPException(status_code=404, detail="Reminder not found")
        return {"status": "ok", "id": reminder_id, "completed": True}

    @router.post("/api/reminders/{reminder_id}/snooze")
    async def snooze_reminder_endpoint(reminder_id: str, minutes: int = 30):
        store = _get_store()
        until = await store.snooze(reminder_id, minutes=minutes)
        if until is None:
            raise HTTPException(status_code=404, detail="Reminder not found")
        return {"status": "ok", "id": reminder_id, "snooze_until": until}

    @router.post("/api/reminders/{reminder_id}/skip")
    async def skip_reminder_endpoint(reminder_id: str):
        store = _get_store()
        ok = await store.skip_occurrence(reminder_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Reminder not found")
        return {"status": "ok", "id": reminder_id, "skipped": True}

    @router.post("/api/reminders/pause-group")
    async def pause_group_endpoint(req: PauseGroupRequest):
        store = _get_store()
        affected = await store.pause_group(req.group_tag, paused=req.paused)
        return {"status": "ok", "group_tag": req.group_tag, "paused": req.paused, "affected": affected}

    @router.delete("/api/reminders/{reminder_id}")
    async def delete_reminder_endpoint(reminder_id: str):
        store = _get_store()
        deleted = await store.delete(reminder_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Reminder not found")
        return {"status": "ok", "id": reminder_id, "deleted": True}

    return router
