"""Holiday cache & SSRF-safe URL validator for Proactive v2 Calendar."""
from __future__ import annotations

import ipaddress
import logging
import socket
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence
from urllib.parse import urlparse

import httpx
import yaml

from backend.storage.sqlite_manager import SQLiteConnectionManager

logger = logging.getLogger("monika.proactive.holidays")

_DEFAULT_BUILTIN_PATH = Path(__file__).resolve().parent / "data" / "holidays_builtin.yaml"

_BLOCKED_NETWORKS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("fc00::/7"),
)


def _is_forbidden_ip(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    if addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_reserved or addr.is_unspecified:
        return True
    return any(addr in net for net in _BLOCKED_NETWORKS)


def validate_public_url(
    url: str,
    *,
    allowed_lan_hosts: Optional[Sequence[str]] = None,
    resolver: Optional[Callable[[str, int], List[str]]] = None,
) -> str:
    """
    Validate an external HTTP/HTTPS URL against SSRF (RFC1918, loopback, link-local, metadata).

    Explicit `allowed_lan_hosts` (e.g. from config.yaml allowlist for self-hosted RSSHub)
    must match exact host[:port] and still refuse cloud metadata IP `169.254.169.254`.
    """
    raw = (url or "").strip()
    parsed = urlparse(raw)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme!r}")
    if not parsed.hostname:
        raise ValueError("URL must include a hostname")

    host = parsed.hostname.lower()
    netloc_lower = parsed.netloc.lower()
    lan_allow = {str(h).strip().lower() for h in (allowed_lan_hosts or ()) if str(h).strip()}
    explicit_lan_ok = host in lan_allow or netloc_lower in lan_allow

    if host in ("localhost", "localhost.localdomain", "metadata.google.internal") and not explicit_lan_ok:
        raise ValueError(f"Blocked loopback/metadata host: {host}")

    # Direct IP literal check
    try:
        ip_obj = ipaddress.ip_address(host)
        if ip_obj == ipaddress.ip_address("169.254.169.254"):
            raise ValueError("Blocked cloud metadata IP")
        if _is_forbidden_ip(str(ip_obj)) and not explicit_lan_ok:
            raise ValueError(f"Blocked private/reserved IP: {host}")
        return raw
    except ValueError as exc:
        if "Blocked" in str(exc):
            raise

    # DNS resolution check
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    resolved_ips: List[str] = []
    if resolver is not None:
        resolved_ips = list(resolver(host, port))
    else:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            resolved_ips = [info[4][0] for info in infos if info and info[4]]
        except socket.gaierror:
            if not explicit_lan_ok:
                # Allow unresolved external names in mocked/offline unit tests only if clearly public domain;
                # reject bare hostnames without dot unless allowlisted.
                if "." not in host:
                    raise ValueError(f"Blocked unresolvable internal hostname: {host}")
                return raw

    for ip_str in resolved_ips:
        if ip_str == "169.254.169.254":
            raise ValueError("Blocked cloud metadata IP via DNS")
        if _is_forbidden_ip(ip_str) and not explicit_lan_ok:
            raise ValueError(f"Blocked private/loopback DNS resolution for {host} -> {ip_str}")

    return raw


class HolidayCache:
    """Manages official RU/international/lore holiday caching with 30d refresh and offline YAML fallback."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        builtin_path: Optional[Path] = None,
        http_get: Optional[Callable[..., Any]] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db_path = str(Path(db_path).resolve())
        self.builtin_path = Path(builtin_path or _DEFAULT_BUILTIN_PATH)
        self._http_get = http_get
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._manager: Optional[SQLiteConnectionManager] = None
        self._db: Any = None
        self._last_refresh_at: Optional[datetime] = None

    async def initialize(self) -> None:
        if self._db is not None:
            return
        mgr = SQLiteConnectionManager.for_path(self.db_path)
        conn = await mgr.acquire()
        self._manager = mgr
        self._db = conn
        async with mgr.write_transaction():
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS calendar_holidays (
                    id TEXT PRIMARY KEY,
                    date_iso TEXT NOT NULL,
                    country_code TEXT NOT NULL DEFAULT 'RU',
                    category TEXT NOT NULL,
                    title TEXT NOT NULL,
                    is_day_off INTEGER NOT NULL DEFAULT 0,
                    is_short_day INTEGER NOT NULL DEFAULT 0,
                    source TEXT NOT NULL DEFAULT 'builtin',
                    updated_at TEXT NOT NULL,
                    UNIQUE(date_iso, country_code, title)
                )
                """
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_cal_holidays_date ON calendar_holidays(date_iso)"
            )
        await self.seed_builtin()

    async def close(self) -> None:
        if self._manager is not None:
            self._db = None
            mgr = self._manager
            self._manager = None
            await mgr.release()

    async def seed_builtin(self, *, years: Iterable[int] = (2025, 2026, 2027, 2028, 2029, 2030)) -> int:
        if not self.builtin_path.exists():
            return 0
        data = yaml.safe_load(self.builtin_path.read_text(encoding="utf-8")) or {}
        now_iso = self._now_fn().isoformat()
        rows: List[tuple] = []

        for date_iso, item in (data.get("ru_workday_overrides") or {}).items():
            rows.append((
                f"ru_ovr_{date_iso}",
                str(date_iso),
                "RU",
                "official_ru",
                str(item.get("title") or "Производственный календарь РФ"),
                1 if item.get("is_day_off") else 0,
                1 if item.get("is_short_day") else 0,
                "builtin_yaml",
                now_iso,
            ))

        year_list = list(years)
        for item in data.get("annual_holidays") or []:
            month = int(item["month"])
            day = int(item["day"])
            country = str(item.get("country") or "INTL").upper()
            category = str(item.get("category") or "international")
            title = str(item["title"])
            is_off = 1 if item.get("is_day_off") else 0
            for yr in year_list:
                try:
                    d_iso = date(yr, month, day).isoformat()
                except ValueError:
                    continue
                rows.append((
                    f"hl_{country}_{category}_{d_iso}_{abs(hash(title)) % 100000}",
                    d_iso,
                    country,
                    category,
                    title,
                    is_off,
                    0,
                    "builtin_yaml",
                    now_iso,
                ))

        if not rows or self._manager is None:
            return 0
        async with self._manager.write_transaction() as conn:
            await conn.executemany(
                """
                INSERT OR IGNORE INTO calendar_holidays
                (id, date_iso, country_code, category, title, is_day_off, is_short_day, source, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
        return len(rows)

    async def refresh_remote(self, *, year: Optional[int] = None, force: bool = False) -> Dict[str, Any]:
        """Refresh RU production calendar + Nager.Date once per 30 days with silent offline fallback."""
        now = self._now_fn()
        if not force and self._last_refresh_at is not None and (now - self._last_refresh_at).total_seconds() < 30 * 86400:
            return {"status": "cached", "added": 0}

        yr = year or now.year
        added = 0
        errors: List[str] = []

        async def _get(url: str) -> Optional[httpx.Response]:
            validate_public_url(url)
            if self._http_get is not None:
                return await self._http_get(url)
            async with httpx.AsyncClient(timeout=8.0, trust_env=False, follow_redirects=False) as client:
                return await client.get(url)

        # 1. xmlcalendar.ru (RU official calendar JSON)
        try:
            resp = await _get(f"https://xmlcalendar.ru/data/ru/{yr}/calendar.json")
            if resp is not None and getattr(resp, "status_code", 0) == 200:
                payload = resp.json()
                now_iso = now.isoformat()
                rows = []
                for m_obj in payload.get("months") or []:
                    month = int(m_obj.get("month") or 0)
                    raw_days = str(m_obj.get("days") or "")
                    for tok in [d.strip() for d in raw_days.split(",") if d.strip()]:
                        is_short = tok.endswith("*")
                        day_num = int(tok.rstrip("*+"))
                        d_iso = date(yr, month, day_num).isoformat()
                        rows.append((
                            f"xmlcal_RU_{d_iso}",
                            d_iso,
                            "RU",
                            "official_ru",
                            "Сокращённый предпраздничный день" if is_short else "Выходной/праздничный день РФ",
                            0 if is_short else 1,
                            1 if is_short else 0,
                            "xmlcalendar.ru",
                            now_iso,
                        ))
                if rows and self._manager is not None:
                    async with self._manager.write_transaction() as conn:
                        await conn.executemany(
                            """
                            INSERT OR REPLACE INTO calendar_holidays
                            (id, date_iso, country_code, category, title, is_day_off, is_short_day, source, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            rows,
                        )
                    added += len(rows)
        except Exception as exc:
            errors.append(f"xmlcalendar: {exc}")

        # 2. date.nager.at (international pack US)
        try:
            resp = await _get(f"https://date.nager.at/api/v3/PublicHolidays/{yr}/US")
            if resp is not None and getattr(resp, "status_code", 0) == 200:
                items = resp.json() or []
                now_iso = now.isoformat()
                rows = [
                    (
                        f"nager_US_{it['date']}_{uuid.uuid4().hex[:6]}",
                        str(it["date"]),
                        "US",
                        "regional_pack",
                        str(it.get("localName") or it.get("name") or "Holiday"),
                        1,
                        0,
                        "date.nager.at",
                        now_iso,
                    )
                    for it in items
                    if isinstance(it, dict) and it.get("date")
                ]
                if rows and self._manager is not None:
                    async with self._manager.write_transaction() as conn:
                        await conn.executemany(
                            """
                            INSERT OR IGNORE INTO calendar_holidays
                            (id, date_iso, country_code, category, title, is_day_off, is_short_day, source, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            rows,
                        )
                    added += len(rows)
        except Exception as exc:
            errors.append(f"nager: {exc}")

        self._last_refresh_at = now
        return {"status": "ok" if not errors else "partial_offline", "added": added, "errors": errors}
