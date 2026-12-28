"""Unified CalendarStore: holidays, personal dates, RFC-5545 .ics feeds, workdays, and MAS db.mcal bridge."""
from __future__ import annotations

import logging
import os
import re
import uuid
from datetime import date, datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence
from urllib.parse import urljoin
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from backend.proactive.holiday_cache import HolidayCache, validate_public_url
from backend.proactive.models import ProactiveCandidate
from backend.storage.sqlite_manager import SQLiteConnectionManager

logger = logging.getLogger("monika.proactive.calendar")

_PRIVATE_EVENT_RE = re.compile(r"\[(?:private|личное|приват)\]", re.IGNORECASE)


def _unfold_ics_lines(raw_text: str) -> List[str]:
    lines: List[str] = []
    for raw_line in (raw_text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw_line.startswith((" ", "\t")) and lines:
            lines[-1] += raw_line[1:]
        else:
            lines.append(raw_line)
    return lines


_FALLBACK_TZ_HOURS: Dict[str, int] = {
    "UTC": 0,
    "GMT": 0,
    "EUROPE/MOSCOW": 3,
    "ASIA/YEKATERINBURG": 5,
    "ASIA/OMSK": 6,
    "ASIA/NOVOSIBIRSK": 7,
    "ASIA/KRASNOYARSK": 7,
    "ASIA/IRKUTSK": 8,
    "ASIA/VLADIVOSTOK": 10,
}


def _resolve_tz(tzid: Optional[str]) -> timezone | ZoneInfo:
    if not tzid:
        return timezone.utc
    try:
        return ZoneInfo(tzid)
    except (ZoneInfoNotFoundError, ValueError):
        hrs = _FALLBACK_TZ_HOURS.get(tzid.strip().upper())
        if hrs is not None:
            return timezone(timedelta(hours=hrs))
        return timezone.utc


def _extract_tzid(key_part: str) -> Optional[str]:
    m = re.search(r"(?:^|;)TZID=([^;:]+)", key_part or "", re.IGNORECASE)
    if not m:
        return None
    return m.group(1).strip().strip('"')


def _parse_ics_dt(raw_val: str, tzid: Optional[str] = None) -> Optional[datetime]:
    val = (raw_val or "").strip()
    if not val:
        return None
    try:
        if len(val) == 8 and val.isdigit():
            d = datetime.strptime(val, "%Y%m%d").date()
            return datetime.combine(d, dt_time(9, 0), tzinfo=timezone.utc)
        if val.endswith("Z"):
            return datetime.strptime(val, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        if "T" in val:
            naive = datetime.strptime(val[:15], "%Y%m%dT%H%M%S")
            if tzid:
                return naive.replace(tzinfo=_resolve_tz(tzid)).astimezone(timezone.utc)
            return naive.replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return None


def _expand_rrule_occurrences(
    start_dt: datetime,
    rrule_str: str,
    window_start: datetime,
    window_end: datetime,
    max_occurrences: int = 120,
) -> List[datetime]:
    """Expand common RFC-5545 RRULEs (DAILY/WEEKLY/MONTHLY/YEARLY with INTERVAL/UNTIL/COUNT)."""
    if not rrule_str:
        return [start_dt] if window_start <= start_dt <= window_end else []
    parts: Dict[str, str] = {}
    for seg in str(rrule_str).split(";"):
        if "=" in seg:
            k, v = seg.split("=", 1)
            parts[k.strip().upper()] = v.strip().upper()
    freq = parts.get("FREQ")
    if freq not in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY"):
        return [start_dt] if window_start <= start_dt <= window_end else []
    try:
        interval = max(1, int(parts.get("INTERVAL", "1")))
    except ValueError:
        interval = 1
    count_limit: Optional[int] = None
    if "COUNT" in parts:
        try:
            count_limit = max(1, int(parts["COUNT"]))
        except ValueError:
            count_limit = None
    until_dt: Optional[datetime] = _parse_ics_dt(parts["UNTIL"]) if "UNTIL" in parts else None

    out: List[datetime] = []
    cur = start_dt
    emitted = 0
    guard = 0
    while cur <= window_end and guard < 2000 and len(out) < max_occurrences:
        guard += 1
        if until_dt is not None and cur > until_dt:
            break
        emitted += 1
        if cur >= window_start:
            out.append(cur)
        if count_limit is not None and emitted >= count_limit:
            break
        if freq == "DAILY":
            cur = cur + timedelta(days=interval)
        elif freq == "WEEKLY":
            cur = cur + timedelta(weeks=interval)
        elif freq == "MONTHLY":
            y = cur.year + (cur.month - 1 + interval) // 12
            m = (cur.month - 1 + interval) % 12 + 1
            d = min(cur.day, 28)
            cur = cur.replace(year=y, month=m, day=d)
        elif freq == "YEARLY":
            try:
                cur = cur.replace(year=cur.year + interval)
            except ValueError:
                cur = cur.replace(year=cur.year + interval, day=28)
    return out


def parse_ics_events(raw_text: str) -> List[Dict[str, Any]]:
    """Parse VEVENT items from RFC-5545 .ics text, honoring CLASS:PRIVATE privacy redaction."""
    events: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    for line in _unfold_ics_lines(raw_text):
        upper = line.upper()
        if upper == "BEGIN:VEVENT":
            cur = {"uid": "", "summary": "", "start_at": None, "end_at": None, "is_private": False, "rrule": ""}
            continue
        if upper == "END:VEVENT":
            if cur is not None and cur.get("start_at"):
                if cur["is_private"]:
                    s_dt = _parse_ics_dt_iso(cur["start_at"])
                    e_dt = _parse_ics_dt_iso(cur.get("end_at"))
                    if s_dt and e_dt:
                        cur["summary"] = f"Занято с {s_dt.strftime('%H:%M')} до {e_dt.strftime('%H:%M')}"
                    elif s_dt:
                        cur["summary"] = f"Личное событие в {s_dt.strftime('%H:%M')}"
                    else:
                        cur["summary"] = "Занято (личное событие)"
                events.append(cur)
            cur = None
            continue
        if cur is None or ":" not in line:
            continue
        key_part, val = line.split(":", 1)
        key = key_part.split(";", 1)[0].strip().upper()
        if key == "UID":
            cur["uid"] = val.strip()
        elif key == "SUMMARY":
            summary = val.strip().replace("\\n", " ").replace("\\,", ",")
            if _PRIVATE_EVENT_RE.search(summary):
                cur["is_private"] = True
            cur["summary"] = summary
        elif key == "CLASS" and val.strip().upper() in ("PRIVATE", "CONFIDENTIAL"):
            cur["is_private"] = True
        elif key == "DTSTART":
            dt = _parse_ics_dt(val, tzid=_extract_tzid(key_part))
            if dt is not None:
                cur["start_at"] = dt.isoformat()
        elif key == "DTEND":
            dt = _parse_ics_dt(val, tzid=_extract_tzid(key_part))
            if dt is not None:
                cur["end_at"] = dt.isoformat()
        elif key == "RRULE":
            cur["rrule"] = val.strip()
    return events


def _parse_ics_dt_iso(iso_val: Optional[str]) -> Optional[datetime]:
    if not iso_val:
        return None
    try:
        dt = datetime.fromisoformat(str(iso_val).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


class CalendarStore:
    """
    Unified calendar store on SQLite (WAL) managing holidays, personal dates, .ics feeds,
    workday logic (`is_workday`), and read-only / opt-in MAS `db.mcal` bridge.
    """

    def __init__(
        self,
        db_path: str | Path,
        *,
        allowed_lan_hosts: Optional[Sequence[str]] = None,
        proxy_url: Optional[str] = None,
        write_mas_mcal: bool = False,
        http_get: Optional[Callable[..., Any]] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db_path = str(Path(db_path).resolve())
        self.allowed_lan_hosts = list(allowed_lan_hosts or ())
        self.proxy_url = proxy_url or os.getenv("MONIKA_SEARCH_PROXY") or os.getenv("MONIKA_TELEGRAM_PROXY") or None
        self.write_mas_mcal = bool(write_mas_mcal)
        self.sync_mas_dates = False
        self._http_get = http_get
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self.holiday_cache = HolidayCache(self.db_path, http_get=http_get, now_fn=self._now_fn)
        self._manager: Optional[SQLiteConnectionManager] = None
        self._db: Any = None
        # In-memory MAS native calendar snapshot & workday cache for fast sync hooks
        self.mas_native_state: Dict[str, Any] = {
            "mas_native_event_seen": False,
            "seen_event_labels": [],
            "player_bday": None,
            "first_session": None,
            "mas_user_events": [],
            "updated_at": None,
        }
        self._day_off_cache: Dict[str, bool] = {}

    async def initialize(self) -> None:
        if self._db is not None:
            return
        await self.holiday_cache.initialize()
        mgr = SQLiteConnectionManager.for_path(self.db_path)
        conn = await mgr.acquire()
        self._manager = mgr
        self._db = conn
        async with mgr.write_transaction():
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS calendar_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS personal_dates (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    month INTEGER NOT NULL,
                    day INTEGER NOT NULL,
                    year_opt INTEGER,
                    kind TEXT NOT NULL DEFAULT 'personal',
                    rrule TEXT,
                    source TEXT NOT NULL DEFAULT 'manual',
                    mas_sync_id TEXT,
                    importance TEXT NOT NULL DEFAULT 'major',
                    notes TEXT DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1
                )
                """
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS external_ics_feeds (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    url TEXT NOT NULL UNIQUE,
                    etag TEXT,
                    last_modified TEXT,
                    last_synced_at TEXT,
                    status TEXT NOT NULL DEFAULT 'active',
                    error_count INTEGER NOT NULL DEFAULT 0,
                    enabled INTEGER NOT NULL DEFAULT 1
                )
                """
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS external_ics_events (
                    id TEXT PRIMARY KEY,
                    feed_id TEXT NOT NULL,
                    uid TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    start_at TEXT NOT NULL,
                    end_at TEXT,
                    is_private INTEGER NOT NULL DEFAULT 0,
                    rrule TEXT DEFAULT '',
                    UNIQUE(feed_id, uid, start_at)
                )
                """
            )
            # Seed Monika's canonical birthday if missing
            await conn.execute(
                """
                INSERT OR IGNORE INTO personal_dates
                (id, title, month, day, year_opt, kind, rrule, source, mas_sync_id, importance, notes, enabled)
                VALUES ('monika_bday', 'День рождения Моники', 9, 22, 2017, 'birthday', 'FREQ=YEARLY', 'canon', 'em_cal_monika_bday', 'major', 'Годовщина DDLC и ДР Моники', 1)
                """
            )
        await self._refresh_day_off_cache()

    async def close(self) -> None:
        if self._manager is not None:
            self._db = None
            mgr = self._manager
            self._manager = None
            await mgr.release()
        await self.holiday_cache.close()

    async def _refresh_day_off_cache(self) -> None:
        if self._db is None:
            return
        cur = await self._db.execute(
            "SELECT date_iso, MAX(is_day_off) AS off_flag FROM calendar_holidays WHERE country_code = 'RU' GROUP BY date_iso"
        )
        rows = await cur.fetchall()
        self._day_off_cache = {str(r[0]): bool(r[1]) for r in rows}
        cur_s = await self._db.execute("SELECT value FROM calendar_settings WHERE key = 'sync_mas_dates'")
        row_s = await cur_s.fetchone()
        if row_s is not None:
            self.sync_mas_dates = str(row_s[0]).strip().lower() in ("1", "true", "yes", "on")
        cur_w = await self._db.execute("SELECT value FROM calendar_settings WHERE key = 'write_mas_mcal'")
        row_w = await cur_w.fetchone()
        if row_w is not None:
            self.write_mas_mcal = str(row_w[0]).strip().lower() in ("1", "true", "yes", "on")

    async def set_write_mas_mcal(self, enabled: bool) -> Dict[str, Any]:
        self.write_mas_mcal = bool(enabled)
        if self._manager is not None:
            async with self._manager.write_transaction() as conn:
                await conn.execute(
                    "INSERT OR REPLACE INTO calendar_settings (key, value) VALUES ('write_mas_mcal', ?)",
                    ("1" if self.write_mas_mcal else "0",),
                )
        return {"enabled": self.write_mas_mcal}

    def is_workday_sync(self, target_dt: datetime | date) -> bool:
        """Fast synchronous workday check (used by ReminderStore RRULE hook & tests)."""
        d = target_dt.date() if isinstance(target_dt, datetime) else target_dt
        d_iso = d.isoformat()
        if d_iso in self._day_off_cache:
            return not self._day_off_cache[d_iso]
        return d.weekday() < 5

    async def is_workday(self, target_dt: datetime | date) -> bool:
        d = target_dt.date() if isinstance(target_dt, datetime) else target_dt
        d_iso = d.isoformat()
        if self._db is not None:
            cur = await self._db.execute(
                "SELECT is_day_off FROM calendar_holidays WHERE date_iso = ? AND country_code = 'RU' ORDER BY is_day_off DESC LIMIT 1",
                (d_iso,),
            )
            row = await cur.fetchone()
            if row is not None:
                off = bool(row[0])
                self._day_off_cache[d_iso] = off
                return not off
        return d.weekday() < 5

    async def add_personal_date(
        self,
        *,
        title: str,
        month: int,
        day: int,
        year_opt: Optional[int] = None,
        kind: str = "personal",
        rrule: str = "FREQ=YEARLY",
        importance: str = "major",
        notes: str = "",
        source: str = "manual",
        date_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        assert self._manager is not None and self._db is not None
        did = date_id or f"pd_{uuid.uuid4().hex[:10]}"
        mas_id = f"em_cal_{did}"
        async with self._manager.write_transaction() as conn:
            await conn.execute(
                """
                INSERT OR REPLACE INTO personal_dates
                (id, title, month, day, year_opt, kind, rrule, source, mas_sync_id, importance, notes, enabled)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (did, title.strip()[:120], int(month), int(day), year_opt, kind, rrule, source, mas_id, importance, notes.strip()[:300]),
            )
        return {"id": did, "title": title.strip()[:120], "month": int(month), "day": int(day), "kind": kind, "rrule": rrule, "importance": importance}

    async def list_personal_dates(self) -> List[Dict[str, Any]]:
        if self._db is None:
            return []
        cur = await self._db.execute("SELECT * FROM personal_dates WHERE enabled = 1 ORDER BY month, day")
        rows = await cur.fetchall()
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in rows]

    async def delete_personal_date(self, date_id: str) -> bool:
        if self._manager is None:
            return False
        async with self._manager.write_transaction() as conn:
            cur = await conn.execute("DELETE FROM personal_dates WHERE id = ?", (date_id,))
            return (cur.rowcount or 0) > 0

    async def add_ics_feed(self, *, name: str, url: str) -> Dict[str, Any]:
        validate_public_url(url, allowed_lan_hosts=self.allowed_lan_hosts)
        assert self._manager is not None
        fid = f"ics_{uuid.uuid4().hex[:8]}"
        async with self._manager.write_transaction() as conn:
            await conn.execute(
                """
                INSERT INTO external_ics_feeds (id, name, url, status, error_count, enabled)
                VALUES (?, ?, ?, 'active', 0, 1)
                """,
                (fid, name.strip()[:80], url.strip()),
            )
        return {"id": fid, "name": name.strip()[:80], "url": url.strip()}

    async def list_ics_feeds(self) -> List[Dict[str, Any]]:
        if self._db is None:
            return []
        cur = await self._db.execute("SELECT * FROM external_ics_feeds ORDER BY id")
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in await cur.fetchall()]

    async def delete_ics_feed(self, feed_id: str) -> bool:
        if self._manager is None:
            return False
        async with self._manager.write_transaction() as conn:
            await conn.execute("DELETE FROM external_ics_events WHERE feed_id = ?", (feed_id,))
            cur = await conn.execute("DELETE FROM external_ics_feeds WHERE id = ?", (feed_id,))
            return (cur.rowcount or 0) > 0

    async def sync_all_ics_feeds(self) -> List[Dict[str, Any]]:
        feeds = await self.list_ics_feeds()
        results: List[Dict[str, Any]] = []
        for f in feeds:
            if not f.get("enabled") or str(f.get("url") or "").startswith("local://"):
                continue
            res = await self.sync_ics_feed(str(f["id"]))
            results.append({"id": f["id"], "url": f["url"], **res})
        return results

    async def import_ics_text(self, *, name: str, raw_ics: str, feed_id: Optional[str] = None) -> Dict[str, Any]:
        assert self._manager is not None
        fid = feed_id or f"local_{uuid.uuid4().hex[:8]}"
        events = parse_ics_events(raw_ics)
        async with self._manager.write_transaction() as conn:
            await conn.execute(
                """
                INSERT OR IGNORE INTO external_ics_feeds (id, name, url, status, error_count, enabled)
                VALUES (?, ?, ?, 'active', 0, 1)
                """,
                (fid, name.strip()[:80], f"local://{fid}"),
            )
            for idx, ev in enumerate(events):
                uid = ev.get("uid") or f"ev_{idx}_{abs(hash(ev['summary'])) % 100000}"
                await conn.execute(
                    """
                    INSERT OR REPLACE INTO external_ics_events
                    (id, feed_id, uid, summary, start_at, end_at, is_private, rrule)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"{fid}_{uid[:40]}",
                        fid,
                        uid,
                        ev["summary"],
                        ev["start_at"],
                        ev.get("end_at"),
                        1 if ev.get("is_private") else 0,
                        ev.get("rrule") or "",
                    ),
                )
        return {"feed_id": fid, "imported": len(events), "events": events}

    async def sync_ics_feed(self, feed_id: str) -> Dict[str, Any]:
        assert self._db is not None and self._manager is not None
        cur = await self._db.execute("SELECT * FROM external_ics_feeds WHERE id = ? AND enabled = 1", (feed_id,))
        row = await cur.fetchone()
        if row is None:
            return {"status": "not_found", "imported": 0}
        cols = [d[0] for d in cur.description]
        feed = dict(zip(cols, row))
        url = str(feed["url"])
        validate_public_url(url, allowed_lan_hosts=self.allowed_lan_hosts)

        headers: Dict[str, str] = {}
        if feed.get("etag"):
            headers["If-None-Match"] = str(feed["etag"])
        if feed.get("last_modified"):
            headers["If-Modified-Since"] = str(feed["last_modified"])

        async def _fetch(target_url: str, hdrs: Dict[str, str]) -> httpx.Response:
            validate_public_url(target_url, allowed_lan_hosts=self.allowed_lan_hosts)
            if self._http_get is not None:
                return await self._http_get(target_url, headers=hdrs)
            try:
                async with httpx.AsyncClient(timeout=12.0, trust_env=False, follow_redirects=False, proxy=self.proxy_url) as client:
                    return await client.get(target_url, headers=hdrs)
            except Exception:
                if self.proxy_url:
                    async with httpx.AsyncClient(timeout=12.0, trust_env=False, follow_redirects=False) as client:
                        return await client.get(target_url, headers=hdrs)
                raise

        current_url = url
        try:
            resp = await _fetch(current_url, headers)
            hops = 0
            while getattr(resp, "status_code", 0) in (301, 302, 303, 307, 308) and hops < 3:
                loc = resp.headers.get("location")
                if not loc:
                    break
                current_url = urljoin(current_url, loc)
                validate_public_url(current_url, allowed_lan_hosts=self.allowed_lan_hosts)
                resp = await _fetch(current_url, headers)
                hops += 1
        except Exception as exc:
            logger.debug("ICS sync failed for %s: %s", url, exc)
            async with self._manager.write_transaction() as conn:
                await conn.execute(
                    "UPDATE external_ics_feeds SET error_count = error_count + 1, status = 'error' WHERE id = ?",
                    (feed_id,),
                )
            return {"status": "network_error", "imported": 0}

        now_iso = self._now_fn().isoformat()
        if resp.status_code == 304:
            async with self._manager.write_transaction() as conn:
                await conn.execute(
                    "UPDATE external_ics_feeds SET last_synced_at = ?, error_count = 0 WHERE id = ?",
                    (now_iso, feed_id),
                )
            return {"status": "not_modified", "imported": 0}

        if resp.status_code != 200:
            async with self._manager.write_transaction() as conn:
                await conn.execute(
                    "UPDATE external_ics_feeds SET error_count = error_count + 1, status = 'error' WHERE id = ?",
                    (feed_id,),
                )
            return {"status": f"http_{resp.status_code}", "imported": 0}

        res = await self.import_ics_text(name=feed["name"], raw_ics=resp.text[:5_000_000], feed_id=feed_id)
        new_etag = resp.headers.get("etag") or feed.get("etag")
        new_lm = resp.headers.get("last-modified") or feed.get("last_modified")
        async with self._manager.write_transaction() as conn:
            await conn.execute(
                "UPDATE external_ics_feeds SET etag = ?, last_modified = ?, last_synced_at = ?, status = 'active', error_count = 0 WHERE id = ?",
                (new_etag, new_lm, now_iso, feed_id),
            )
        return {"status": "ok", "imported": res["imported"]}

    async def query_window(
        self,
        start_dt: datetime,
        end_dt: datetime,
        *,
        reminder_store: Optional[Any] = None,
        countries: Sequence[str] = ("RU", "INTL"),
    ) -> List[Dict[str, Any]]:
        """Aggregate holidays, personal dates, .ics events, and ReminderStore items inside [start_dt, end_dt]."""
        if self._db is None:
            return []
        s_date = start_dt.date()
        e_date = end_dt.date()
        items: List[Dict[str, Any]] = []

        # 1. Holidays
        placeholders = ",".join("?" for _ in countries)
        cur = await self._db.execute(
            f"SELECT date_iso, country_code, category, title, is_day_off, is_short_day FROM calendar_holidays WHERE date_iso BETWEEN ? AND ? AND country_code IN ({placeholders}) ORDER BY date_iso",
            (s_date.isoformat(), e_date.isoformat(), *[c.upper() for c in countries]),
        )
        for r in await cur.fetchall():
            items.append({
                "kind": "holiday",
                "category": r[2],
                "date_iso": r[0],
                "country": r[1],
                "title": r[3],
                "is_day_off": bool(r[4]),
                "is_short_day": bool(r[5]),
            })

        # 2. Personal dates (annual projection across years touched by window)
        p_cur = await self._db.execute("SELECT * FROM personal_dates WHERE enabled = 1")
        p_cols = [d[0] for d in p_cur.description]
        for row in await p_cur.fetchall():
            pd = dict(zip(p_cols, row))
            for yr in range(s_date.year, e_date.year + 1):
                try:
                    occ = date(yr, int(pd["month"]), int(pd["day"]))
                except ValueError:
                    continue
                if s_date <= occ <= e_date:
                    items.append({
                        "kind": "personal_date",
                        "id": pd["id"],
                        "category": pd["kind"],
                        "date_iso": occ.isoformat(),
                        "title": pd["title"],
                        "importance": pd["importance"],
                        "notes": pd.get("notes") or "",
                    })

        # 3. ICS events (expanding simple RRULE recurrences inside window)
        i_cur = await self._db.execute("SELECT * FROM external_ics_events ORDER BY start_at")
        i_cols = [d[0] for d in i_cur.description]
        for row in await i_cur.fetchall():
            ev = dict(zip(i_cols, row))
            ev_dt = _parse_ics_dt_iso(ev["start_at"])
            if ev_dt is None:
                continue
            rrule = str(ev.get("rrule") or "").strip()
            ev_end_dt = _parse_ics_dt_iso(ev.get("end_at"))
            dur = (ev_end_dt - ev_dt) if (ev_end_dt is not None and ev_end_dt >= ev_dt) else None
            for occ_dt in _expand_rrule_occurrences(ev_dt, rrule, start_dt, end_dt):
                occ_end = (occ_dt + dur).isoformat() if dur is not None else ev.get("end_at")
                items.append({
                    "kind": "ics_event",
                    "id": ev["id"],
                    "title": ev["summary"],
                    "start_at": occ_dt.isoformat(),
                    "end_at": occ_end,
                    "is_private": bool(ev["is_private"]),
                })

        # 4. Reminders
        if reminder_store is not None and hasattr(reminder_store, "list_reminders"):
            try:
                rems = await reminder_store.list_reminders(status="pending", include_paused=False)
                for rem in rems:
                    due = _parse_ics_dt_iso(rem.get("due_at"))
                    if due is not None and start_dt <= due <= end_dt:
                        items.append({
                            "kind": "reminder",
                            "id": rem["id"],
                            "title": rem["text"],
                            "start_at": rem["due_at"],
                            "importance": rem.get("importance") or "normal",
                        })
            except Exception:
                pass
        return items

    def evaluate_calendar_candidates(
        self,
        events: List[Dict[str, Any]],
        *,
        now: Optional[datetime] = None,
    ) -> List[ProactiveCandidate]:
        """Convert upcoming window events into ProactiveCandidates with multi-day arcs and MAS dedup."""
        cur_now = now or self._now_fn()
        if cur_now.tzinfo is None:
            cur_now = cur_now.replace(tzinfo=timezone.utc)
        candidates: List[ProactiveCandidate] = []
        mas_seen = bool(self.mas_native_state.get("mas_native_event_seen"))

        for ev in events:
            kind = ev.get("kind")
            if kind in ("ics_event", "reminder"):
                st = _parse_ics_dt_iso(ev.get("start_at"))
                if st is None:
                    continue
                mins_left = (st - cur_now).total_seconds() / 60.0
                if -5 <= mins_left <= 30:
                    candidates.append(
                        ProactiveCandidate(
                            category="calendar",
                            source="ics" if kind == "ics_event" else "reminder",
                            priority="critical" if mins_left <= 15 else "high",
                            base_score=1.35,
                            ttl_seconds=1800,
                            is_deadline_soon=True,
                            dedup_key=f"cal_30m:{ev.get('id')}:{st.date().isoformat()}",
                            payload={"title": ev["title"], "minutes_left": max(0, int(round(mins_left))), "phase": "30m"},
                        )
                    )
                elif 1410 <= mins_left <= 1470:
                    candidates.append(
                        ProactiveCandidate(
                            category="calendar",
                            source="ics" if kind == "ics_event" else "reminder",
                            priority="normal",
                            base_score=0.85,
                            ttl_seconds=7200,
                            dedup_key=f"cal_24h:{ev.get('id')}:{st.date().isoformat()}",
                            payload={"title": ev["title"], "phase": "24h"},
                        )
                    )
            elif kind == "personal_date" or (kind == "holiday" and ev.get("category") in ("official_ru", "international", "geek_lore", "cute_flavor")):
                d_iso = str(ev.get("date_iso") or "")
                try:
                    ev_day = date.fromisoformat(d_iso)
                except ValueError:
                    continue
                delta_days = (ev_day - cur_now.date()).days
                major = (kind == "personal_date" and ev.get("importance") == "major") or ("Новый год" in str(ev.get("title")))
                if major and 1 <= delta_days <= 5:
                    phase = "eve" if delta_days == 1 else "prep_arc"
                    candidates.append(
                        ProactiveCandidate(
                            category="calendar",
                            source="personal_date",
                            priority="normal",
                            base_score=0.9,
                            ttl_seconds=14400,
                            dedup_key=f"cal_{phase}:{ev.get('title')}:{d_iso}",
                            payload={"title": ev["title"], "days_left": delta_days, "phase": phase},
                        )
                    )
                elif delta_days == 0:
                    prio = "high" if major else ("low" if ev.get("category") == "cute_flavor" else "normal")
                    candidates.append(
                        ProactiveCandidate(
                            category="calendar",
                            source="personal_date" if kind == "personal_date" else "holiday",
                            priority=prio,
                            base_score=1.2 if major else 0.75,
                            ttl_seconds=43200,
                            dedup_key=f"cal_day:{ev.get('category')}:{ev.get('title')}:{d_iso}",
                            payload={
                                "title": ev["title"],
                                "category": ev.get("category"),
                                "mas_native_event_seen": mas_seen,
                                "phase": "continue_mas_context" if mas_seen else "same_day",
                            },
                        )
                    )
        return candidates

    def ingest_mas_calendar_snapshot(self, snapshot: Dict[str, Any]) -> Dict[str, Any]:
        """Read-only MAS -> Backend ingestion of db.mcal / player_bday / mas_getEVL_last_seen."""
        snap = snapshot if isinstance(snapshot, dict) else {}
        seen_events = [str(x) for x in (snap.get("seen_events_today") or []) if x]
        self.mas_native_state = {
            "mas_native_event_seen": bool(snap.get("mas_native_event_seen")) or bool(seen_events),
            "seen_event_labels": seen_events[:16],
            "player_bday": snap.get("player_bday"),
            "first_session": snap.get("first_session"),
            "mas_user_events": list(snap.get("calendar_entries") or [])[:50],
            "updated_at": self._now_fn().isoformat(),
        }
        return dict(self.mas_native_state)

    @staticmethod
    def _parse_mas_md(raw_val: Any) -> Optional[tuple[int, int, Optional[int]]]:
        """Parse YYYY-MM-DD / ISO datetime / MM-DD string into (month, day, year_opt)."""
        s = str(raw_val or "").strip()
        if not s:
            return None
        m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", s)
        if m:
            yr, mo, dy = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if 1 <= mo <= 12 and 1 <= dy <= 31:
                return (mo, dy, yr)
        m2 = re.match(r"^(\d{1,2})-(\d{1,2})$", s)
        if m2:
            mo, dy = int(m2.group(1)), int(m2.group(2))
            if 1 <= mo <= 12 and 1 <= dy <= 31:
                return (mo, dy, None)
        return None

    async def set_sync_mas_dates(self, enabled: bool) -> Dict[str, Any]:
        self.sync_mas_dates = bool(enabled)
        if self._manager is not None:
            async with self._manager.write_transaction() as conn:
                await conn.execute(
                    "INSERT OR REPLACE INTO calendar_settings (key, value) VALUES ('sync_mas_dates', ?)",
                    ("1" if self.sync_mas_dates else "0",),
                )
                if not self.sync_mas_dates:
                    await conn.execute("DELETE FROM personal_dates WHERE source = 'mas_import'")
        imported = 0
        if self.sync_mas_dates:
            imported = await self.sync_mas_dates_to_personal()
        return {"enabled": self.sync_mas_dates, "imported": imported}

    async def sync_mas_dates_to_personal(self, snapshot: Optional[Dict[str, Any]] = None) -> int:
        """Materialize player_bday, first_session, and mas_user_events into personal_dates (source='mas_import')."""
        if not self.sync_mas_dates or self._manager is None:
            return 0
        state = self.ingest_mas_calendar_snapshot(snapshot) if isinstance(snapshot, dict) else self.mas_native_state
        rows_to_upsert: List[tuple[Any, ...]] = []
        pb = self._parse_mas_md(state.get("player_bday"))
        if pb:
            rows_to_upsert.append(("mas_player_bday", "День рождения игрока (MAS)", pb[0], pb[1], pb[2], "birthday", "FREQ=YEARLY", "mas_import", "major", "Из настроек MAS"))
        fs = self._parse_mas_md(state.get("first_session"))
        if fs:
            rows_to_upsert.append(("mas_anniversary", "Годовщина с Моникой (MAS)", fs[0], fs[1], fs[2], "anniversary", "FREQ=YEARLY", "mas_import", "major", "Первая встреча в MAS"))
        for idx, ev in enumerate(state.get("mas_user_events") or []):
            if not isinstance(ev, dict):
                continue
            title = str(ev.get("title") or ev.get("label") or ev.get("name") or "").strip()[:100]
            if not title:
                continue
            md = self._parse_mas_md(ev.get("date") or ev.get("date_iso"))
            if md is None and ev.get("month") and ev.get("day"):
                try:
                    mo, dy = int(ev["month"]), int(ev["day"])
                    if 1 <= mo <= 12 and 1 <= dy <= 31:
                        md = (mo, dy, int(ev["year"]) if ev.get("year") else None)
                except (ValueError, TypeError):
                    md = None
            if md:
                eid = f"mas_ev_{idx}_{md[0]}_{md[1]}"
                rows_to_upsert.append((eid, f"{title} (MAS)", md[0], md[1], md[2], "personal", "FREQ=YEARLY", "mas_import", "normal", "Из календаря MAS"))
        if not rows_to_upsert:
            return 0
        async with self._manager.write_transaction() as conn:
            for r in rows_to_upsert:
                await conn.execute(
                    """
                    INSERT OR REPLACE INTO personal_dates
                    (id, title, month, day, year_opt, kind, rrule, source, importance, notes, enabled)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                    """,
                    r,
                )
        return len(rows_to_upsert)

    async def build_mas_sync_payload(self) -> Dict[str, Any]:
        """Backend -> MAS payload for db.mcal (`write_mas_mcal` is strictly opt-in, default False)."""
        if not self.write_mas_mcal:
            return {"enabled": False, "backup_required": True, "events": []}
        events: List[Dict[str, Any]] = []
        for pd in await self.list_personal_dates():
            rrule_str = str(pd.get("rrule") or "").upper()
            yr = int(pd["year_opt"]) if pd.get("year_opt") else None
            # MAS zz_calendar checks `selected_year in year_param`: [] = every year, [YYYY] = specific year
            year_param: List[int] = [] if ("FREQ=YEARLY" in rrule_str or yr is None) else [yr]
            clean_lbl = str(pd["title"]).replace("[", "(").replace("]", ")")[:64]
            events.append({
                "id": str(pd["id"]).replace("em_cal_", ""),
                "label": clean_lbl,
                "month": int(pd["month"]),
                "day": int(pd["day"]),
                "year_param": year_param,
                "time_range": "",
                "kind": "personal",
            })
        if self._db is not None:
            cur = await self._db.execute(
                "SELECT date_iso, title FROM calendar_holidays WHERE category IN ('official_ru', 'geek_lore') AND substr(date_iso, 1, 4) = ? ORDER BY date_iso LIMIT 40",
                (str(self._now_fn().year),),
            )
            for d_iso, title in await cur.fetchall():
                try:
                    d_obj = date.fromisoformat(str(d_iso))
                except ValueError:
                    continue
                events.append({
                    "id": f"hl_{d_iso}",
                    "label": str(title).replace("[", "(").replace("]", ")")[:64],
                    "month": d_obj.month,
                    "day": d_obj.day,
                    "year_param": [d_obj.year],
                    "time_range": "",
                    "kind": "holiday",
                })
        # Also include upcoming non-private external .ics events (next 45 days) in MAS db.mcal
        try:
            tz_local = _resolve_tz("Asia/Yekaterinburg")
            now_utc = self._now_fn()
            if now_utc.tzinfo is None:
                now_utc = now_utc.replace(tzinfo=timezone.utc)
            win_items = await self.query_window(now_utc - timedelta(days=1), now_utc + timedelta(days=45))
            seen_ics_keys: set[str] = set()
            for it in win_items:
                if it.get("kind") != "ics_event" or it.get("is_private"):
                    continue
                st = _parse_ics_dt_iso(it.get("start_at"))
                if st is None:
                    continue
                st_loc = st.astimezone(tz_local)
                local_d = st_loc.date()
                en = _parse_ics_dt_iso(it.get("end_at"))
                if en is not None:
                    en_loc = en.astimezone(tz_local)
                    time_range = f"{st_loc.strftime('%H:%M')}-{en_loc.strftime('%H:%M')}"
                else:
                    time_range = st_loc.strftime("%H:%M")
                short_id = re.sub(r"[^a-zA-Z0-9_]", "_", f"ics_{it.get('id', '')}_{local_d.isoformat()}")[:48]
                if short_id in seen_ics_keys:
                    continue
                seen_ics_keys.add(short_id)
                events.append({
                    "id": short_id,
                    "label": str(it.get("title") or "Событие").replace("[", "(").replace("]", ")")[:80],
                    "month": local_d.month,
                    "day": local_d.day,
                    "year_param": [local_d.year],
                    "time_range": time_range,
                    "kind": "ics",
                })
                if len(seen_ics_keys) >= 60:
                    break
        except Exception as exc:
            logger.debug("ICS events inclusion in MAS sync skipped: %s", exc)
        return {"enabled": True, "backup_required": True, "prefix": "em_cal_", "events": events}
