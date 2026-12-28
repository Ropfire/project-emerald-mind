"""BrowserContextService: PC Native Messaging + Firefox Android context, privacy fence, 24h buffer, site opinions & 1-click save."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import html
import json
import logging
from pathlib import Path
import re
import secrets
import time
from typing import Any, Callable, Dict, List, Optional, Tuple, Union
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
import uuid

import aiosqlite

from backend.diagnostics.redactor import SecretRedactor
from backend.hygiene.prompt_fence import TrustTier, fence_external_data, strip_mas_tags
from backend.storage.sqlite_manager import SQLiteConnectionManager

logger = logging.getLogger("monika.perception.browser")

MAX_BROWSER_TEXT_BYTES = 12288  # 12 KiB strict cap
VALID_BROWSER_SOURCES = frozenset({"pc_browser", "mobile_browser"})
VALID_SITE_TYPES = frozenset(
    {"generic", "youtube", "github", "habr", "steam", "shikimori", "reddit", "wikipedia", "pdf"}
)
VALID_BROWSER_MODES = frozenset({"quiet", "soft", "active"})
VALID_REPLY_CHANNELS = frozenset({"mas", "telegram", "dashboard", "bubble"})
VALID_SENTIMENTS = frozenset({"love", "like", "neutral", "dislike", "block"})
VALID_LIST_MODES = frozenset({"blacklist", "whitelist"})
VALID_SAVE_CATEGORIES = frozenset({"recipe", "watchlist", "wishlist", "note"})

_SENSITIVE_QUERY_KEYS = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "auth",
        "auth_token",
        "key",
        "api_key",
        "apikey",
        "code",
        "secret",
        "password",
        "passwd",
        "session",
        "session_id",
        "sid",
        "jwt",
        "sig",
        "signature",
        "fbclid",
        "gclid",
        "yclid",
        "ref",
        "si",
    }
)

_BLOCKED_SCHEMES = frozenset(
    {"chrome", "edge", "about", "moz-extension", "chrome-extension", "file", "view-source", "data", "javascript"}
)

_SENSITIVE_DOMAINS = (
    "gosuslugi.ru",
    "nalog.gov.ru",
    "sberbank.ru",
    "online.sberbank.ru",
    "tbank.ru",
    "tinkoff.ru",
    "vtb.ru",
    "alfabank.ru",
    "gazprombank.ru",
    "raiffeisen.ru",
    "paypal.com",
    "wise.com",
    "revolut.com",
    "mail.google.com",
    "mail.yandex.ru",
    "mail.ru",
    "outlook.live.com",
    "proton.me",
)

_BLOCKED_LOCAL_HOSTS = frozenset({"127.0.0.1", "192.168.1.1", "10.0.0.1", "router.asus.com"})
_SENSITIVE_PATH_RE = re.compile(r"/(?:login|signin|sign-in|auth|oauth|checkout|pay|payment|billing)(?:/|$|\?)", re.IGNORECASE)
_MESSENGER_DOMAINS = ("web.telegram.org", "vk.com", "vk.ru")


def truncate_utf8_bytes(text: str, max_bytes: int = MAX_BROWSER_TEXT_BYTES) -> str:
    raw = str(text or "")
    encoded = raw.encode("utf-8", errors="ignore")
    if len(encoded) <= max_bytes:
        return raw
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def sanitize_browser_url(raw_url: Optional[str]) -> str:
    """Strip credentials, fragments, sensitive query params (?token=/?key=/?code=), and utm_*."""
    raw = str(raw_url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
    except Exception:
        return ""
    scheme = (parsed.scheme or "").lower()
    if scheme in _BLOCKED_SCHEMES:
        return f"{scheme}://{parsed.netloc}{parsed.path}"[:200]
    if scheme not in ("http", "https", ""):
        return ""

    host = (parsed.hostname or "").lower()
    port = f":{parsed.port}" if parsed.port else ""
    netloc = f"{host}{port}" if host else (parsed.netloc.split("@")[-1].lower())

    safe_query: List[Tuple[str, str]] = []
    for k, v in parse_qsl(parsed.query, keep_blank_values=False):
        kl = k.lower()
        if kl.startswith("utm_") or kl in _SENSITIVE_QUERY_KEYS:
            continue
        safe_query.append((k, v))

    clean = parsed._replace(
        scheme=scheme or "https",
        netloc=netloc,
        query=urlencode(safe_query, doseq=True),
        fragment="",
    )
    return urlunparse(clean)[:1024]


def extract_domain(url: str, explicit_domain: Optional[str] = None) -> str:
    dom = str(explicit_domain or "").strip().lower()
    if not dom and url:
        try:
            dom = (urlparse(url).hostname or "").strip().lower()
        except Exception:
            dom = ""
    if dom.startswith("www."):
        dom = dom[4:]
    return dom[:160]


def is_messenger_url(url: str, domain: str) -> bool:
    d = domain.lower()
    if d == "web.telegram.org" or d.endswith(".telegram.org"):
        return True
    if d == "vk.com" or d.endswith(".vk.com") or d == "vk.ru" or d.endswith(".vk.ru"):
        path = (urlparse(url).path or "").lower() if url else ""
        if path.startswith("/im") or "sel=" in (url or "").lower():
            return True
    return False


def is_builtin_sensitive_url(url: str, domain: str) -> Tuple[bool, str]:
    raw = str(url or "").strip()
    if raw:
        try:
            parsed = urlparse(raw)
            scheme = (parsed.scheme or "").lower()
            if scheme in _BLOCKED_SCHEMES:
                return True, f"blocked_scheme:{scheme}"
            host = (parsed.hostname or "").lower()
            if host in _BLOCKED_LOCAL_HOSTS:
                return True, "blocked_local_admin"
            if _SENSITIVE_PATH_RE.search(parsed.path or ""):
                return True, "blocked_sensitive_path"
        except Exception:
            pass
    d = domain.lower()
    if d in _BLOCKED_LOCAL_HOSTS:
        return True, "blocked_local_admin"
    for bad in _SENSITIVE_DOMAINS:
        if d == bad or d.endswith(f".{bad}") or bad in d:
            return True, f"blocked_sensitive_domain:{bad}"
    return False, ""


def detect_save_category(
    snapshot: Dict[str, Any],
    *,
    explicit_category: Optional[str] = None,
) -> str:
    """Auto-classify browser page into `recipe` | `watchlist` | `wishlist` | `note`."""
    if explicit_category:
        cat = str(explicit_category).strip().lower()
        if cat in VALID_SAVE_CATEGORIES:
            return cat

    meta = snapshot.get("metadata") if isinstance(snapshot.get("metadata"), dict) else {}
    schema_type = str(meta.get("@type") or meta.get("schema_type") or "").lower()
    if "recipe" in schema_type or meta.get("recipe") or meta.get("ingredients"):
        return "recipe"

    site_type = str(snapshot.get("site_type") or "generic").strip().lower()
    domain = extract_domain(str(snapshot.get("url") or ""), str(snapshot.get("domain") or ""))
    if site_type in ("youtube", "shikimori") or any(
        d in domain for d in ("youtube.com", "youtu.be", "shikimori.one", "shikimori.me", "myanimelist.net", "kinopoisk.ru", "twitch.tv")
    ):
        return "watchlist"

    if site_type == "steam" or "store.steampowered.com" in domain:
        return "wishlist"

    return "note"


def _render_pairing_qr_svg(payload_text: str) -> str:
    """Deterministic zero-dependency SVG visual matrix card for offline pairing display."""
    digest = hashlib.sha256(payload_text.encode("utf-8")).digest()
    size = 21
    cell = 8
    margin = 16
    dim = size * cell + margin * 2
    rects: List[str] = [f'<rect width="{dim}" height="{dim}" fill="#ffffff" rx="8"/>']

    def _draw_finder(ox: int, oy: int) -> None:
        for r in range(7):
            for c in range(7):
                if r in (0, 6) or c in (0, 6) or (2 <= r <= 4 and 2 <= c <= 4):
                    x = margin + (ox + c) * cell
                    y = margin + (oy + r) * cell
                    rects.append(f'<rect x="{x}" y="{y}" width="{cell}" height="{cell}" fill="#1a0b2e"/>')

    _draw_finder(0, 0)
    _draw_finder(size - 7, 0)
    _draw_finder(0, size - 7)

    bit_idx = 0
    for r in range(size):
        for c in range(size):
            in_tl = r < 8 and c < 8
            in_tr = r < 8 and c >= size - 8
            in_bl = r >= size - 8 and c < 8
            if in_tl or in_tr or in_bl:
                continue
            b = digest[(bit_idx // 8) % len(digest)]
            if (b >> (bit_idx % 8)) & 1:
                x = margin + c * cell
                y = margin + r * cell
                rects.append(f'<rect x="{x}" y="{y}" width="{cell}" height="{cell}" fill="#1a0b2e"/>')
            bit_idx += 1

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {dim} {dim}" width="{dim}" height="{dim}" '
        f'role="img" aria-label="QR код сопряжения Firefox Android">'
        + "".join(rects)
        + "</svg>"
    )


class BrowserContextService:
    """
    Manages sanitized PC & Mobile browser context, 24h TTL `browser_day_buffer` (no FTS5!),
    `site_opinions` memory, `18+` `is_spicy_tease` private branch, Tier C `prompt_fence`,
    Watch-Together bridge, 1-click save router, and Android QR pairing.
    """

    def __init__(
        self,
        db_path: Union[str, Path],
        *,
        diary_dir: Optional[Union[str, Path]] = None,
        memory_store: Optional[Any] = None,
        privacy_state: Optional[Any] = None,
        watch_together_service: Optional[Any] = None,
        kitchen_store: Optional[Any] = None,
        shopping_store: Optional[Any] = None,
        feed_poller: Optional[Any] = None,
        notes_manager: Optional[Any] = None,
        fresh_seconds: float = 180.0,
        buffer_ttl_seconds: int = 86400,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db_path = str(Path(db_path).resolve().absolute())
        self.diary_dir = (
            Path(diary_dir).resolve().absolute()
            if diary_dir is not None
            else (Path(self.db_path).resolve().parent.parent / "memory_diary")
        )
        self.memory_store = memory_store
        self.privacy_state = privacy_state
        self.watch_together_service = watch_together_service
        self.kitchen_store = kitchen_store
        self.shopping_store = shopping_store
        self.feed_poller = feed_poller
        self.notes_manager = notes_manager
        self.fresh_seconds = max(10.0, float(fresh_seconds))
        self.buffer_ttl_seconds = max(60, int(buffer_ttl_seconds))
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))

        self._redactor = SecretRedactor()
        self._db: Optional[aiosqlite.Connection] = None
        self._manager: Optional[SQLiteConnectionManager] = None
        self._init_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()

        # Separate live slots for PC and Mobile (never leaked to TraceStore or FTS5)
        self._slots: Dict[str, Dict[str, Any]] = {}
        self._recent_trail: List[str] = []
        self._tab_overload_hinted_at: float = 0.0
        self._settings_cache: Dict[str, Any] = {
            "list_mode": "blacklist",
            "blacklist_domains": [],
            "whitelist_domains": [],
            "mode": "soft",
            "reply_channel": "mas",
            "messengers_enabled": False,
            "allow_18_plus_tease": False,
            "wifi_only_mobile": True,
            "mobile_pairing_token": "",
        }
        self._opinions_cache: Dict[str, Dict[str, Any]] = {}

    def _now(self) -> datetime:
        dt = self._now_fn()
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt

    async def initialize(self) -> None:
        async with self._init_lock:
            if self._db is not None:
                return
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
            mgr = SQLiteConnectionManager.for_path(self.db_path)
            conn = await mgr.acquire()
            self._manager = mgr
            self._write_lock = mgr.write_lock
            self._db = conn
            try:
                async with mgr.write_transaction():
                    await conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS browser_day_buffer (
                            id TEXT PRIMARY KEY,
                            source TEXT NOT NULL,
                            url TEXT NOT NULL,
                            domain TEXT NOT NULL,
                            title TEXT NOT NULL,
                            site_type TEXT NOT NULL DEFAULT 'generic',
                            is_messenger INTEGER NOT NULL DEFAULT 0,
                            is_spicy_tease INTEGER NOT NULL DEFAULT 0,
                            tease_note TEXT NOT NULL DEFAULT '',
                            created_epoch REAL NOT NULL,
                            created_at TEXT NOT NULL
                        )
                        """
                    )
                    await conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_browser_buf_epoch ON browser_day_buffer(created_epoch DESC)"
                    )
                    await conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS site_opinions (
                            domain TEXT PRIMARY KEY,
                            sentiment TEXT NOT NULL,
                            note TEXT NOT NULL DEFAULT '',
                            updated_at TEXT NOT NULL
                        )
                        """
                    )
                    await conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS browser_settings (
                            key TEXT PRIMARY KEY,
                            value_json TEXT NOT NULL,
                            updated_at TEXT NOT NULL
                        )
                        """
                    )
                await self._load_settings_and_opinions()
                await self.prune_day_buffer()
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

    async def _load_settings_and_opinions(self) -> None:
        assert self._db is not None
        cur = await self._db.execute("SELECT key, value_json FROM browser_settings")
        for key, val_json in await cur.fetchall():
            try:
                val = json.loads(val_json)
            except Exception:
                continue
            if key in self._settings_cache:
                self._settings_cache[key] = val

        if not self._settings_cache.get("mobile_pairing_token"):
            tok = secrets.token_urlsafe(32)
            self._settings_cache["mobile_pairing_token"] = tok
            await self._persist_setting("mobile_pairing_token", tok)

        cur2 = await self._db.execute("SELECT domain, sentiment, note, updated_at FROM site_opinions")
        self._opinions_cache.clear()
        for dom, sent, note, upd in await cur2.fetchall():
            self._opinions_cache[str(dom).lower()] = {
                "domain": str(dom).lower(),
                "sentiment": str(sent),
                "note": str(note or ""),
                "updated_at": str(upd or ""),
            }

    async def _persist_setting(self, key: str, value: Any) -> None:
        conn = await self._ensure_db()
        now_iso = self._now().isoformat()
        async with self._write_lock:
            await conn.execute(
                """
                INSERT INTO browser_settings (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                """,
                (key, json.dumps(value, ensure_ascii=False), now_iso),
            )
            await conn.commit()

    def _redact_str(self, value: Optional[str], *, max_len: int = 12288) -> str:
        raw = str(value or "")
        if not raw:
            return ""
        if len(raw) > max_len:
            raw = raw[:max_len]
        s1, _ = self._redactor.redact_text(raw)
        s2, _ = self._redactor.self_audit_text(s1)
        return strip_mas_tags(s2)

    def _redact_dict(self, data: Any) -> Dict[str, Any]:
        if not isinstance(data, dict):
            return {}
        cleaned, _ = self._redactor.redact_structure(data)
        return cleaned if isinstance(cleaned, dict) else {}

    def _privacy_flags(self) -> Tuple[bool, bool, bool]:
        """Return `(intimacy_18_plus_allowed, guest_mode, privacy_shield)`."""
        ps = self.privacy_state
        if ps is None:
            return False, False, False
        guest = bool(ps.is_guest_mode() if hasattr(ps, "is_guest_mode") else getattr(ps, "guest_mode", False))
        shield = bool(ps.is_privacy_shield() if hasattr(ps, "is_privacy_shield") else getattr(ps, "privacy_shield", False))
        intimacy_allowed = bool(ps.is_intimacy_allowed()) if hasattr(ps, "is_intimacy_allowed") else bool(getattr(ps, "intimacy_18_plus", False) and not guest and not shield)
        return intimacy_allowed, guest, shield

    def is_privacy_paused(self) -> bool:
        _, _, shield = self._privacy_flags()
        return shield

    def validate_mobile_token(self, token: Optional[str]) -> bool:
        expected = str(self._settings_cache.get("mobile_pairing_token") or "").strip()
        if not expected or len(expected) < 24 or not token:
            return False
        import hmac

        return hmac.compare_digest(token.strip().encode("utf-8"), expected.encode("utf-8"))

    async def get_qr_pairing_info(self, *, base_url: str = "") -> Dict[str, Any]:
        await self._ensure_db()
        tok = str(self._settings_cache.get("mobile_pairing_token") or "")
        if not tok:
            tok = secrets.token_urlsafe(32)
            self._settings_cache["mobile_pairing_token"] = tok
            await self._persist_setting("mobile_pairing_token", tok)

        clean_base = str(base_url or "https://monika.local:23334").rstrip("/")
        pairing_payload = json.dumps(
            {
                "v": 1,
                "server_url": clean_base,
                "token": tok,
                "wifi_only": bool(self._settings_cache.get("wifi_only_mobile", True)),
            },
            ensure_ascii=False,
        )
        svg = _render_pairing_qr_svg(pairing_payload)
        return {
            "status": "ok",
            "server_url": clean_base,
            "pairing_token": tok,
            "wifi_only": bool(self._settings_cache.get("wifi_only_mobile", True)),
            "qr_payload": pairing_payload,
            "qr_svg": svg,
        }

    def get_settings(self) -> Dict[str, Any]:
        out = dict(self._settings_cache)
        out.pop("mobile_pairing_token", None)
        out["has_mobile_pairing_token"] = bool(self._settings_cache.get("mobile_pairing_token"))
        return out

    async def update_settings(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        await self._ensure_db()
        if "list_mode" in updates and str(updates["list_mode"]).lower() in VALID_LIST_MODES:
            val = str(updates["list_mode"]).lower()
            self._settings_cache["list_mode"] = val
            await self._persist_setting("list_mode", val)
        for list_key in ("blacklist_domains", "whitelist_domains"):
            if list_key in updates and isinstance(updates[list_key], list):
                cleaned = sorted(
                    {
                        extract_domain("", str(x))
                        for x in updates[list_key]
                        if extract_domain("", str(x))
                    }
                )[:200]
                self._settings_cache[list_key] = cleaned
                await self._persist_setting(list_key, cleaned)
        if "add_blacklist" in updates and updates["add_blacklist"]:
            dom = extract_domain("", str(updates["add_blacklist"]))
            if dom:
                cur = list(self._settings_cache.get("blacklist_domains") or [])
                if dom not in cur:
                    cur.append(dom)
                self._settings_cache["blacklist_domains"] = sorted(set(cur))
                await self._persist_setting("blacklist_domains", self._settings_cache["blacklist_domains"])
        if "remove_blacklist" in updates and updates["remove_blacklist"]:
            dom = extract_domain("", str(updates["remove_blacklist"]))
            cur = [d for d in (self._settings_cache.get("blacklist_domains") or []) if d != dom]
            self._settings_cache["blacklist_domains"] = cur
            await self._persist_setting("blacklist_domains", cur)
        if "add_whitelist" in updates and updates["add_whitelist"]:
            dom = extract_domain("", str(updates["add_whitelist"]))
            if dom:
                cur = list(self._settings_cache.get("whitelist_domains") or [])
                if dom not in cur:
                    cur.append(dom)
                self._settings_cache["whitelist_domains"] = sorted(set(cur))
                await self._persist_setting("whitelist_domains", self._settings_cache["whitelist_domains"])
        if "remove_whitelist" in updates and updates["remove_whitelist"]:
            dom = extract_domain("", str(updates["remove_whitelist"]))
            cur = [d for d in (self._settings_cache.get("whitelist_domains") or []) if d != dom]
            self._settings_cache["whitelist_domains"] = cur
            await self._persist_setting("whitelist_domains", cur)

        if "mode" in updates and str(updates["mode"]).lower() in VALID_BROWSER_MODES:
            val = str(updates["mode"]).lower()
            self._settings_cache["mode"] = val
            await self._persist_setting("mode", val)
        if "reply_channel" in updates and str(updates["reply_channel"]).lower() in VALID_REPLY_CHANNELS:
            val = str(updates["reply_channel"]).lower()
            self._settings_cache["reply_channel"] = val
            await self._persist_setting("reply_channel", val)
        for bool_key in ("messengers_enabled", "allow_18_plus_tease", "wifi_only_mobile"):
            if bool_key in updates and updates[bool_key] is not None:
                val = bool(updates[bool_key])
                self._settings_cache[bool_key] = val
                await self._persist_setting(bool_key, val)
        return self.get_settings()

    def _is_domain_blocked_by_policy(self, url: str, domain: str, *, is_messenger: bool) -> Tuple[bool, str]:
        builtin_blocked, reason = is_builtin_sensitive_url(url, domain)
        if builtin_blocked:
            return True, reason

        if is_messenger or is_messenger_url(url, domain):
            if not bool(self._settings_cache.get("messengers_enabled", False)):
                return True, "messenger_disabled"

        op = self._opinions_cache.get(domain)
        if op and op.get("sentiment") == "block":
            return True, "site_opinion_blocked"

        list_mode = str(self._settings_cache.get("list_mode") or "blacklist")
        bl = set(self._settings_cache.get("blacklist_domains") or [])
        wl = set(self._settings_cache.get("whitelist_domains") or [])

        if list_mode == "whitelist":
            if domain not in wl and not any(domain.endswith(f".{w}") for w in wl):
                return True, "not_in_whitelist"
        else:
            if domain in bl or any(domain.endswith(f".{b}") for b in bl):
                return True, "user_blacklist"

        return False, ""

    def sanitize_snapshot(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("BrowserSnapshot must be a JSON object")

        source = str(payload.get("source") or "pc_browser").strip().lower()
        if source not in VALID_BROWSER_SOURCES:
            source = "pc_browser"

        raw_url = str(payload.get("url") or "")
        clean_url = sanitize_browser_url(raw_url)
        domain = extract_domain(clean_url or raw_url, payload.get("domain"))
        title = self._redact_str(str(payload.get("title") or "").strip(), max_len=300)

        raw_text = truncate_utf8_bytes(str(payload.get("text") or ""), MAX_BROWSER_TEXT_BYTES)
        clean_text = truncate_utf8_bytes(self._redact_str(raw_text, max_len=MAX_BROWSER_TEXT_BYTES), MAX_BROWSER_TEXT_BYTES)

        site_type = str(payload.get("site_type") or "generic").strip().lower()
        if site_type not in VALID_SITE_TYPES:
            site_type = "generic"

        metadata = self._redact_dict(payload.get("metadata") or {})

        video_clean: Optional[Dict[str, Any]] = None
        raw_video = payload.get("video")
        if isinstance(raw_video, dict):
            raw_vid_id = str(raw_video.get("video_id") or "").strip()[:32]
            video_clean = {
                "time_sec": max(0.0, float(raw_video.get("time_sec") or 0.0)),
                "duration_sec": max(0.0, float(raw_video.get("duration_sec") or 0.0)),
                "paused": bool(raw_video.get("paused", False)),
                "subtitles_text": self._redact_str(str(raw_video.get("subtitles_text") or ""), max_len=1500),
                "video_id": raw_vid_id,
            }

        tab_id: Optional[int] = None
        raw_tab_id = payload.get("tab_id")
        if raw_tab_id is not None and not isinstance(raw_tab_id, bool):
            try:
                tab_id = int(raw_tab_id)
            except (TypeError, ValueError):
                tab_id = None

        try:
            tab_count = max(0, int(payload.get("tab_count") or 0))
        except (TypeError, ValueError):
            tab_count = 0

        raw_trail = payload.get("recent_trail")
        trail_clean: List[str] = []
        if isinstance(raw_trail, list):
            for item in raw_trail[:5]:
                s = self._redact_str(str(item or "").strip(), max_len=160)
                if s:
                    trail_clean.append(s)

        mode = str(payload.get("mode") or self._settings_cache.get("mode") or "soft").strip().lower()
        if mode not in VALID_BROWSER_MODES:
            mode = "soft"

        reply_channel = str(payload.get("reply_channel") or self._settings_cache.get("reply_channel") or "mas").strip().lower()
        if reply_channel not in VALID_REPLY_CHANNELS:
            reply_channel = "mas"

        is_messenger = bool(payload.get("is_messenger", False)) or is_messenger_url(clean_url or raw_url, domain)
        is_18_plus_hint = bool(payload.get("is_18_plus_hint", False))
        try:
            ts = float(payload.get("timestamp") or self._now().timestamp())
        except (TypeError, ValueError):
            ts = self._now().timestamp()

        return {
            "source": source,
            "url": clean_url,
            "domain": domain,
            "title": title,
            "text": clean_text,
            "site_type": site_type,
            "metadata": metadata,
            "video": video_clean,
            "tab_count": tab_count,
            "recent_trail": trail_clean,
            "mode": mode,
            "reply_channel": reply_channel,
            "is_messenger": is_messenger,
            "is_18_plus_hint": is_18_plus_hint,
            "timestamp": ts,
        }

    async def accept_snapshot(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        conn = await self._ensure_db()
        if payload.get("incognito") is True:
            return {"accepted": False, "blocked": True, "reason": "incognito"}
        if payload.get("privacy_mode") is True or self.is_privacy_paused():
            return {"accepted": False, "paused": True, "privacy_mode": True}

        snap = self.sanitize_snapshot(payload)
        raw_url = str(payload.get("url") or "")
        blocked, reason = self._is_domain_blocked_by_policy(
            raw_url or snap["url"],
            snap["domain"],
            is_messenger=snap["is_messenger"],
        )
        if blocked:
            return {
                "accepted": False,
                "blocked": True,
                "reason": reason,
                "source": snap["source"],
                "domain": snap["domain"],
            }

        now = self._now()
        now_epoch = now.timestamp()
        now_iso = now.isoformat()
        intimacy_allowed, guest_mode, _ = self._privacy_flags()
        spicy_allowed = bool(
            snap["is_18_plus_hint"]
            and intimacy_allowed
            and not guest_mode
            and bool(self._settings_cache.get("allow_18_plus_tease", True) if self.privacy_state is not None else False)
        )
        # Note: if privacy_state explicitly allows intimacy_18_plus, honor it even if extension toggle sent is_18_plus_hint=True
        if snap["is_18_plus_hint"] and intimacy_allowed and not guest_mode:
            spicy_allowed = True

        spicy_flag = 1 if spicy_allowed else 0
        tease_note = f"Заглянул(а) на {snap['domain'] or '18+ страницу'}" if spicy_allowed else ""

        snap["no_memory_consolidation"] = True
        snap["tainted"] = True
        snap["is_spicy_tease"] = bool(spicy_flag)
        snap["received_at_epoch"] = now_epoch

        self._slots[snap["source"]] = snap
        for t in snap["recent_trail"]:
            if t not in self._recent_trail:
                self._recent_trail.append(t)
        if snap["title"] and snap["title"] not in self._recent_trail:
            self._recent_trail.append(snap["title"])
        self._recent_trail = self._recent_trail[-10:]

        # Persist ONLY compact 24h day buffer metadata (never raw page/messenger text, never FTS5!)
        row_id = f"br_{uuid.uuid4().hex[:12]}"
        async with self._write_lock:
            await conn.execute(
                """
                INSERT INTO browser_day_buffer (
                    id, source, url, domain, title, site_type, is_messenger,
                    is_spicy_tease, tease_note, created_epoch, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row_id,
                    snap["source"],
                    snap["url"],
                    snap["domain"],
                    snap["title"][:240],
                    snap["site_type"],
                    1 if snap["is_messenger"] else 0,
                    spicy_flag,
                    tease_note,
                    now_epoch,
                    now_iso,
                ),
            )
            cutoff = now_epoch - float(self.buffer_ttl_seconds)
            await conn.execute("DELETE FROM browser_day_buffer WHERE created_epoch < ?", (cutoff,))
            await conn.commit()

        # Forward <video> pulse to WatchTogetherService if active
        watch_res: Optional[Dict[str, Any]] = None
        if snap.get("video") and self.watch_together_service is not None and hasattr(self.watch_together_service, "ingest_browser_video_pulse"):
            try:
                vid = snap["video"]
                watch_res = await self.watch_together_service.ingest_browser_video_pulse(
                    time_sec=float(vid.get("time_sec") or 0.0),
                    duration_sec=float(vid.get("duration_sec") or 0.0),
                    paused=bool(vid.get("paused", False)),
                    subtitles_text=str(vid.get("subtitles_text") or ""),
                    title=snap["title"],
                    url=snap["url"],
                    domain=snap["domain"],
                    tab_id=payload.get("tab_id") if isinstance(payload.get("tab_id"), int) and not isinstance(payload.get("tab_id"), bool) else None,
                    video_id=str(vid.get("video_id") or ""),
                )
            except Exception as exc:
                logger.debug("Watch-Together browser pulse failed: %s", exc)

        return {
            "accepted": True,
            "paused": False,
            "blocked": False,
            "source": snap["source"],
            "domain": snap["domain"],
            "title": snap["title"],
            "site_type": snap["site_type"],
            "tainted": True,
            "no_memory_consolidation": True,
            "is_spicy_tease": bool(spicy_flag),
            "watch_active": bool((watch_res or {}).get("active", False)),
            "watch_command": (watch_res or {}).get("command"),
        }

    async def prune_day_buffer(self) -> int:
        conn = await self._ensure_db()
        cutoff = self._now().timestamp() - float(self.buffer_ttl_seconds)
        async with self._write_lock:
            cur = await conn.execute("DELETE FROM browser_day_buffer WHERE created_epoch < ?", (cutoff,))
            await conn.commit()
            return int(cur.rowcount or 0)

    async def clear_day_buffer(self) -> int:
        conn = await self._ensure_db()
        self._slots.clear()
        self._recent_trail.clear()
        async with self._write_lock:
            cur = await conn.execute("DELETE FROM browser_day_buffer")
            await conn.commit()
            return int(cur.rowcount or 0)

    async def list_day_buffer(
        self,
        *,
        limit: int = 40,
        for_diagnostics: bool = False,
    ) -> List[Dict[str, Any]]:
        conn = await self._ensure_db()
        await self.prune_day_buffer()
        _, guest_mode, shield = self._privacy_flags()
        intimacy_allowed, _, _ = self._privacy_flags()
        hide_spicy = for_diagnostics or guest_mode or shield or not intimacy_allowed

        sql = "SELECT id, source, url, domain, title, site_type, is_messenger, is_spicy_tease, tease_note, created_epoch, created_at FROM browser_day_buffer"
        if hide_spicy:
            sql += " WHERE is_spicy_tease = 0"
        sql += " ORDER BY created_epoch DESC LIMIT ?"

        cur = await conn.execute(sql, (max(1, min(200, int(limit))),))
        rows = await cur.fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            out.append(
                {
                    "id": r[0],
                    "source": r[1],
                    "url": r[2],
                    "domain": r[3],
                    "title": r[4],
                    "site_type": r[5],
                    "is_messenger": bool(r[6]),
                    "is_spicy_tease": False if hide_spicy else bool(r[7]),
                    "tease_note": "" if hide_spicy else str(r[8] or ""),
                    "created_epoch": float(r[9]),
                    "created_at": r[10],
                }
            )
        return out

    async def set_site_opinion(self, domain: str, sentiment: str, note: str = "") -> Dict[str, Any]:
        conn = await self._ensure_db()
        dom = extract_domain("", domain)
        if not dom:
            raise ValueError("Domain cannot be empty")
        sent = str(sentiment or "neutral").strip().lower()
        if sent not in VALID_SENTIMENTS:
            raise ValueError(f"Unsupported sentiment {sentiment!r}")
        clean_note = self._redact_str(str(note or "").strip(), max_len=240)
        now_iso = self._now().isoformat()

        async with self._write_lock:
            await conn.execute(
                """
                INSERT INTO site_opinions (domain, sentiment, note, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(domain) DO UPDATE SET sentiment = excluded.sentiment, note = excluded.note, updated_at = excluded.updated_at
                """,
                (dom, sent, clean_note, now_iso),
            )
            await conn.commit()

        entry = {"domain": dom, "sentiment": sent, "note": clean_note, "updated_at": now_iso}
        self._opinions_cache[dom] = entry
        if sent == "block":
            for src, slot in list(self._slots.items()):
                if slot.get("domain") == dom:
                    self._slots.pop(src, None)
        return entry

    def get_site_opinion_cached(self, domain: str) -> Optional[Dict[str, Any]]:
        dom = extract_domain("", domain)
        if not dom:
            return None
        if dom in self._opinions_cache:
            return dict(self._opinions_cache[dom])
        for k, val in self._opinions_cache.items():
            if dom.endswith(f".{k}"):
                return dict(val)
        return None

    async def get_site_opinion(self, domain: str) -> Optional[Dict[str, Any]]:
        await self._ensure_db()
        return self.get_site_opinion_cached(domain)

    async def list_site_opinions(self) -> List[Dict[str, Any]]:
        await self._ensure_db()
        return sorted(self._opinions_cache.values(), key=lambda x: x.get("updated_at", ""), reverse=True)

    async def delete_site_opinion(self, domain: str) -> bool:
        conn = await self._ensure_db()
        dom = extract_domain("", domain)
        if not dom:
            return False
        async with self._write_lock:
            cur = await conn.execute("DELETE FROM site_opinions WHERE domain = ?", (dom,))
            await conn.commit()
        self._opinions_cache.pop(dom, None)
        return (cur.rowcount or 0) > 0

    def _is_slot_fresh(self, slot: Optional[Dict[str, Any]], now_epoch: float) -> bool:
        if not slot:
            return False
        rec = float(slot.get("received_at_epoch") or 0.0)
        return (now_epoch - rec) <= self.fresh_seconds

    def is_extension_online(self, *, now: Optional[datetime] = None) -> bool:
        if self.is_privacy_paused():
            return False
        now_ep = (now or self._now()).timestamp()
        return any(self._is_slot_fresh(slot, now_ep) for slot in self._slots.values())

    def get_recent_titles(self, limit: int = 8) -> List[str]:
        titles: List[str] = []
        for slot in self._slots.values():
            t = str(slot.get("title") or "").strip()
            if t and t not in titles:
                titles.append(t)
        for t in reversed(self._recent_trail):
            if t and t not in titles:
                titles.append(t)
        return titles[:limit]

    def build_prompt_details(
        self,
        *,
        now: Optional[datetime] = None,
    ) -> Tuple[str, bool, List[str], Dict[str, Any]]:
        """
        Return `(prompt_text, tainted, injection_hits, flags)` for fresh browser slots.
        All page text/subtitles are quarantined via Tier C `prompt_fence` (`tainted=True`)
        and strictly flagged `no_memory_consolidation=True`.
        """
        flags: Dict[str, Any] = {
            "no_memory_consolidation": False,
            "has_messenger": False,
            "has_spicy_tease": False,
        }
        if self.is_privacy_paused():
            return "", False, [], flags

        now_ep = (now or self._now()).timestamp()
        active_slots = [
            slot
            for src in ("pc_browser", "mobile_browser")
            for slot in [self._slots.get(src)]
            if self._is_slot_fresh(slot, now_ep)
        ]
        if not active_slots:
            return "", False, [], flags

        intimacy_allowed, guest_mode, _ = self._privacy_flags()
        lines = ["=== ЧЕМ ИГРОК ЗАНЯТ В БРАУЗЕРЕ ==="]
        untrusted_chunks: List[str] = []
        has_messenger = False

        for slot in active_slots:
            src_lbl = "ПК-браузер" if slot["source"] == "pc_browser" else "Телефон (Firefox Android)"
            dom = slot.get("domain") or "—"
            stype = slot.get("site_type") or "generic"
            title = slot.get("title") or "Без названия"
            lines.append(f"- {src_lbl}: {dom} ({stype}) — «{title}»")

            op = self.get_site_opinion_cached(dom)
            if op and op.get("sentiment") in ("love", "like", "dislike"):
                lines.append(f"- Отношение игрока к {dom}: {op['sentiment']}" + (f" ({op['note']})" if op.get("note") else ""))

            tab_count = int(slot.get("tab_count") or 0)
            if tab_count > 40:
                lines.append(f"- Открытых вкладок в окне: {tab_count} (>40 — можно один раз тепло и по-доброму подколоть про коллекцию вкладок).")

            if slot.get("is_messenger"):
                has_messenger = True
                lines.append("- Активен веб-мессенджер: относись деликатно, не сохраняй чужую переписку в долговременную память.")

            if slot.get("is_spicy_tease") and intimacy_allowed and not guest_mode:
                flags["has_spicy_tease"] = True
                lines.append("- Примечание 18+: игрок заглянул на пикантную страницу — можно добродушно и игриво подколоть без грубости.")

            body_parts: List[str] = []
            if slot.get("text"):
                body_parts.append(slot["text"])
            vid = slot.get("video")
            if isinstance(vid, dict) and vid.get("subtitles_text"):
                body_parts.append(f"[Субтитры видео {vid.get('time_sec', 0):.0f}с]\n{vid['subtitles_text']}")
            if body_parts:
                untrusted_chunks.append(f"[{src_lbl} | {dom}]\n" + "\n".join(body_parts))

        tainted = True
        injection_hits: List[str] = []
        if untrusted_chunks:
            fence_source = "browser_messenger" if has_messenger else "browser_page"
            fenced = fence_external_data(
                "\n\n".join(untrusted_chunks),
                tier=TrustTier.TIER_C_UNTRUSTED,
                source=fence_source,
                max_chars=700,
            )
            lines.append(fenced.text)
            tainted = fenced.tainted
            injection_hits = list(fenced.injection_hits)

        flags["no_memory_consolidation"] = bool(has_messenger or injection_hits)
        flags["has_messenger"] = has_messenger
        return "\n".join(lines), tainted, injection_hits, flags

    def prompt_block(self, *, now: Optional[datetime] = None) -> str:
        text, _, _, _ = self.build_prompt_details(now=now)
        return text

    async def save_from_browser(
        self,
        *,
        snapshot: Optional[Dict[str, Any]] = None,
        category: Optional[str] = None,
        add_shopping_list: bool = False,
        selected_text: str = "",
        note: str = "",
    ) -> Dict[str, Any]:
        """1-click save router: Recipe (LifeKit + optional HA shopping list) | Watchlist | Wishlist | Monika Notes."""
        await self._ensure_db()
        snap = self.sanitize_snapshot(snapshot) if isinstance(snapshot, dict) else (
            self._slots.get("pc_browser") or self._slots.get("mobile_browser") or {}
        )
        if not snap:
            raise ValueError("No browser snapshot available to save")

        raw_url = str((snapshot or {}).get("url") or snap.get("url") or "")
        blocked, reason = self._is_domain_blocked_by_policy(
            raw_url or snap.get("url", ""),
            snap.get("domain", ""),
            is_messenger=bool(snap.get("is_messenger")),
        )
        if blocked:
            return {"status": "blocked", "saved": False, "reason": reason}

        chosen_cat = detect_save_category(snap, explicit_category=category)
        title = self._redact_str(str(snap.get("title") or snap.get("domain") or "Страница из браузера"), max_len=160) or "Сохранение из браузера"
        clean_url = snap.get("url") or ""
        domain = snap.get("domain") or ""
        meta = snap.get("metadata") if isinstance(snap.get("metadata"), dict) else {}
        extra_text = self._redact_str(selected_text or note or snap.get("text") or "", max_len=2000)

        if chosen_cat == "recipe":
            raw_ing = meta.get("ingredients") or (meta.get("recipe") or {}).get("ingredients") or []
            raw_steps = meta.get("steps") or meta.get("instructions") or (meta.get("recipe") or {}).get("steps") or []
            ingredients = [self._redact_str(str(x), max_len=160) for x in raw_ing if str(x).strip()] if isinstance(raw_ing, list) else []
            steps = [self._redact_str(str(x), max_len=400) for x in raw_steps if str(x).strip()] if isinstance(raw_steps, list) else []
            if not ingredients and extra_text:
                ingredients = [ln.strip("-• ") for ln in extra_text.splitlines() if ln.strip()][:15]
            if not steps:
                steps = [extra_text[:400] or f"Рецепт сохранён со страницы {clean_url or domain}"]

            recipe_res: Dict[str, Any] = {"title": title, "ingredients": ingredients, "steps": steps, "source_url": clean_url}
            if self.kitchen_store is not None and hasattr(self.kitchen_store, "save_recipe"):
                recipe_res = await self.kitchen_store.save_recipe(
                    title=title,
                    ingredients=ingredients,
                    steps=steps,
                    tags=["browser", domain] if domain else ["browser"],
                    source_url=clean_url,
                    notes=self._redact_str(note, max_len=300),
                    is_external=True,
                )

            shopping_added: List[Dict[str, Any]] = []
            if add_shopping_list and ingredients and self.shopping_store is not None and hasattr(self.shopping_store, "add_item"):
                for ing in ingredients[:20]:
                    try:
                        shopping_added.append(await self.shopping_store.add_item(ing))
                    except Exception as exc:
                        logger.debug("Shopping item add skipped for %r: %s", ing, exc)

            return {
                "status": "ok",
                "saved": True,
                "category": "recipe",
                "recipe": recipe_res,
                "shopping_added": shopping_added,
                "shopping_added_count": len(shopping_added),
            }

        if chosen_cat == "watchlist":
            shared = getattr(self.watch_together_service, "shared_store", None) if self.watch_together_service is not None else None
            mtype = "youtube" if snap.get("site_type") == "youtube" or "youtu" in domain else ("anime" if snap.get("site_type") == "shikimori" else "video")
            if shared is not None and hasattr(shared, "add_to_watchlist"):
                wl_res = await shared.add_to_watchlist(
                    title=title,
                    media_key=clean_url or None,
                    media_type=mtype,
                    source_hint=domain or "browser",
                    notes=extra_text[:240],
                    poster_url=meta.get("image") or meta.get("poster_url"),
                    is_18_plus=bool(snap.get("is_18_plus_hint")),
                )
            else:
                wl_res = {"title": title, "media_key": clean_url, "media_type": mtype, "source_hint": domain}
            return {"status": "ok", "saved": True, "category": "watchlist", "item": wl_res}

        if chosen_cat == "wishlist":
            app_id = 0
            m_app = re.search(r"/app/(\d+)", clean_url)
            if m_app:
                app_id = int(m_app.group(1))
            elif isinstance(meta.get("app_id"), int):
                app_id = int(meta["app_id"])
            genre = str(meta.get("genre") or "").strip()[:60]
            wish_note = self._redact_str(note or clean_url, max_len=250)
            if self.feed_poller is not None and hasattr(self.feed_poller, "add_wishlist_item"):
                w_res = await self.feed_poller.add_wishlist_item(
                    title=title,
                    app_id=app_id,
                    genre=genre,
                    note=wish_note,
                )
            else:
                conn = await self._ensure_db()
                wid = f"mw_{uuid.uuid4().hex[:8]}"
                now_iso = self._now().isoformat()
                async with self._write_lock:
                    await conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS monika_wishlist (
                            id TEXT PRIMARY KEY,
                            title TEXT NOT NULL,
                            app_id INTEGER NOT NULL DEFAULT 0,
                            genre TEXT NOT NULL DEFAULT '',
                            note TEXT NOT NULL DEFAULT '',
                            dev_connector_idea INTEGER NOT NULL DEFAULT 0,
                            created_at TEXT NOT NULL
                        )
                        """
                    )
                    await conn.execute(
                        "INSERT INTO monika_wishlist (id, title, app_id, genre, note, dev_connector_idea, created_at) VALUES (?, ?, ?, ?, ?, 0, ?)",
                        (wid, title[:120], app_id, genre, wish_note, now_iso),
                    )
                    await conn.commit()
                w_res = {"id": wid, "title": title[:120], "app_id": app_id, "genre": genre, "note": wish_note}
            return {"status": "ok", "saved": True, "category": "wishlist", "item": w_res}

        # Default: Monika Notes
        from backend.tools.notes_manager import NotesManager

        nm = self.notes_manager or NotesManager(self.diary_dir / "notes")
        body_lines = []
        if clean_url:
            body_lines.append(f"Источник: {clean_url}")
        if extra_text:
            body_lines.append("")
            body_lines.append(extra_text)
        else:
            body_lines.append("")
            body_lines.append(f"Сохранённая страница с {domain or 'браузера'}.")
        note_res = nm.write_note(title, "\n".join(body_lines))
        return {"status": "ok", "saved": True, "category": "note", "item": note_res}

    async def overview_snapshot(self) -> Dict[str, Any]:
        await self._ensure_db()
        now_ep = self._now().timestamp()
        _, guest_mode, shield = self._privacy_flags()

        def _format_slot(src: str) -> Optional[Dict[str, Any]]:
            s = self._slots.get(src)
            if not s:
                return None
            fresh = self._is_slot_fresh(s, now_ep)
            return {
                "source": src,
                "fresh": fresh,
                "online": fresh and not shield,
                "url": s.get("url") or "",
                "domain": s.get("domain") or "",
                "title": "[Скрыто в гостевом режиме]" if (s.get("is_spicy_tease") and guest_mode) else (s.get("title") or ""),
                "site_type": s.get("site_type") or "generic",
                "mode": s.get("mode") or "soft",
                "reply_channel": s.get("reply_channel") or "mas",
                "tab_count": int(s.get("tab_count") or 0),
                "is_messenger": bool(s.get("is_messenger")),
                "video": s.get("video"),
                "timestamp": s.get("timestamp"),
            }

        pc_slot = _format_slot("pc_browser")
        mob_slot = _format_slot("mobile_browser")
        opinions = await self.list_site_opinions()
        day_buf = await self.list_day_buffer(limit=25, for_diagnostics=False)

        return {
            "available": True,
            "online": self.is_extension_online(),
            "privacy_mode": shield,
            "guest_mode": guest_mode,
            "pc_browser": pc_slot,
            "mobile_browser": mob_slot,
            "settings": self.get_settings(),
            "site_opinions": opinions,
            "day_buffer_count": len(day_buf),
            "day_buffer": day_buf[:12],
        }

    async def export_monidoctor_safe(self, limit: int = 30) -> Dict[str, Any]:
        """Sanitized metadata summary for MoniDoctor (0 raw page/messenger text, 0 is_spicy_tease)."""
        items = await self.list_day_buffer(limit=limit, for_diagnostics=True)
        return {
            "count": len(items),
            "excluded_spicy_tease": True,
            "excluded_raw_text": True,
            "domains": sorted({str(it.get("domain") or "") for it in items if it.get("domain")})[:20],
        }


__all__ = [
    "BrowserContextService",
    "MAX_BROWSER_TEXT_BYTES",
    "VALID_BROWSER_MODES",
    "VALID_BROWSER_SOURCES",
    "VALID_LIST_MODES",
    "VALID_REPLY_CHANNELS",
    "VALID_SAVE_CATEGORIES",
    "VALID_SENTIMENTS",
    "VALID_SITE_TYPES",
    "detect_save_category",
    "extract_domain",
    "is_builtin_sensitive_url",
    "is_messenger_url",
    "sanitize_browser_url",
    "truncate_utf8_bytes",
]
