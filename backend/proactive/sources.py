"""FeedPoller, 11 feed connectors, monika_wishlist, feed_history FTS5, and conversational delivery formatting."""
from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import os
import re
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urljoin, urlparse

import httpx

from backend.proactive.holiday_cache import validate_public_url
from backend.proactive.models import ProactiveCandidate
from backend.proactive.news_filters import NewsFilterPipeline
from backend.storage.sqlite_manager import SQLiteConnectionManager

logger = logging.getLogger("monika.proactive.sources")

FEED_TTL_SECONDS: Dict[str, int] = {
    "twitch": 8 * 60,
    "youtube": 45 * 60,
    "reddit": 45 * 60,
    "x": 45 * 60,
    "vk": 45 * 60,
    "rss": 45 * 60,
    "steam": 180 * 60,
    "trends": 180 * 60,
    "anilist": 180 * 60,
    "it_dev": 180 * 60,
    "music": 180 * 60,
    "weather_alert": 15 * 60,
    "server_health": 12 * 60,
}

ALL_CONNECTOR_GROUPS = (
    "youtube",
    "twitch",
    "steam",
    "reddit",
    "trends",
    "x_vk",
    "custom_rss_tg",
    "anilist",
    "it_dev",
    "music",
    "local_weather_health",
)

DEFAULT_MAS_FEEDS: Tuple[Dict[str, str], ...] = (
    {
        "source_type": "rss",
        "name": "Monika After Story (GitHub Releases)",
        "url": "https://github.com/Monika-After-Story/MonikaModDev/releases.atom",
    },
    {
        "source_type": "steam",
        "name": "Doki Doki Literature Club (Steam News RU)",
        "url": "https://store.steampowered.com/feeds/news/app/698780/?l=russian",
    },
)

INTEREST_FEED_CATALOG: Tuple[Dict[str, Any], ...] = (
    {
        "keywords": ("python", "разработ", "код", "програм", "linux", "devops", "сервер"),
        "source_type": "it_dev",
        "name": "Хабр: Разработка и Python",
        "url": "https://habr.com/ru/rss/hubs/python/articles/?fl=ru",
    },
    {
        "keywords": ("нейросет", "llm", "ai", "ии", "ml", "нейрон", "deepseek", "qwen"),
        "source_type": "it_dev",
        "name": "Хабр: Искусственный интеллект",
        "url": "https://habr.com/ru/rss/hubs/artificial_intelligence/articles/?fl=ru",
    },
    {
        "keywords": ("игр", "гейм", "steam", "rpg", "indie", "инди", "стратег", "шутер"),
        "source_type": "rss",
        "name": "StopGame: Игровые новости",
        "url": "https://stopgame.ru/rss/news.xml",
    },
    {
        "keywords": ("rimworld", "римворлд"),
        "source_type": "steam",
        "name": "RimWorld (Steam News)",
        "url": "https://store.steampowered.com/feeds/news/app/294100/?l=russian",
    },
    {
        "keywords": ("war thunder", "танк", "tanks", "world of tanks"),
        "source_type": "steam",
        "name": "War Thunder (Steam News)",
        "url": "https://store.steampowered.com/feeds/news/app/236390/?l=russian",
    },
    {
        "keywords": ("аниме", "anime", "манга", "manga", "ранобэ"),
        "source_type": "anilist",
        "name": "Anime News Network",
        "url": "https://www.animenewsnetwork.com/all/rss.xml?ann-edition=w",
    },
    {
        "keywords": ("наук", "космос", "физик", "биоло", "технолог"),
        "source_type": "rss",
        "name": "N+1: Наука и технологии",
        "url": "https://nplus1.ru/rss",
    },
    {
        "keywords": ("музык", "саундтрек", "ost", "метал", "рок", "synth"),
        "source_type": "music",
        "name": "Pitchfork News",
        "url": "https://pitchfork.com/feed/feed-news/rss",
    },
)


def parse_youtube_takeout_csv(csv_text: str) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    reader = csv.DictReader(io.StringIO((csv_text or "").strip()))
    for row in reader:
        cid = (row.get("Channel Id") or row.get("channel_id") or row.get("Channel ID") or "").strip()
        title = (row.get("Channel Title") or row.get("title") or cid).strip()
        if cid:
            out.append({"source_type": "youtube", "name": title[:80], "url": f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}"})
    return out


def parse_opml(opml_text: str) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    try:
        root = ET.fromstring((opml_text or "").strip())
    except ET.ParseError:
        return []
    for node in root.iter("outline"):
        xml_url = (node.attrib.get("xmlUrl") or "").strip()
        title = (node.attrib.get("title") or node.attrib.get("text") or xml_url).strip()
        if xml_url:
            src_type = "youtube" if "youtube.com/feeds/videos.xml" in xml_url else "rss"
            out.append({"source_type": src_type, "name": title[:80], "url": xml_url})
    return out


def parse_rss_or_atom(xml_text: str, *, source: str) -> List[Dict[str, str]]:
    items: List[Dict[str, str]] = []
    try:
        root = ET.fromstring((xml_text or "").strip())
    except ET.ParseError:
        return []
    # Atom <entry>
    for entry in root.findall(".//{http://www.w3.org/2005/Atom}entry"):
        eid = (entry.findtext("{http://www.w3.org/2005/Atom}id") or "").strip()
        title = (entry.findtext("{http://www.w3.org/2005/Atom}title") or "").strip()
        summary = (entry.findtext("{http://www.w3.org/2005/Atom}summary") or entry.findtext("{http://www.w3.org/2005/Atom}content") or "").strip()
        link_el = entry.find("{http://www.w3.org/2005/Atom}link")
        link = link_el.attrib.get("href", "") if link_el is not None else ""
        if title:
            items.append({"source": source, "external_id": eid or link or title[:64], "title": title, "snippet": summary, "url": link})
    if items:
        return items[:15]
    # RSS 2.0 <item>
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        desc = (item.findtext("description") or "").strip()
        link = (item.findtext("link") or "").strip()
        guid = (item.findtext("guid") or link or title[:64]).strip()
        if title:
            items.append({"source": source, "external_id": guid, "title": title, "snippet": desc, "url": link})
    return items[:15]


def normalize_feed_url(url: str) -> str:
    """Normalize common human-pasted feed URLs (e.g. reddit.com/r/Sub/ -> /.rss)."""
    cleaned = (url or "").strip()
    if not cleaned:
        return cleaned
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if host in ("reddit.com", "www.reddit.com", "old.reddit.com"):
        path = parsed.path or ""
        if re.match(r"^/r/[A-Za-z0-9_]+(?:/(?:hot|new|top|rising))?/?$", path) and not path.endswith((".rss", ".json")):
            norm_path = path.rstrip("/") + ".rss"
            return parsed._replace(path=norm_path).geturl()
    return cleaned


class FeedPoller:
    """Async multi-source poller with ETag 304, Single-Flight, Semaphore(2), SSRF, Circuit Breaker, Wishlist & FTS5 history."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        news_filter: Optional[NewsFilterPipeline] = None,
        weather_service: Optional[Any] = None,
        allowed_lan_hosts: Optional[Sequence[str]] = None,
        proxy_url: Optional[str] = None,
        server_health_url: Optional[str] = None,
        dev_mode: bool = False,
        http_get: Optional[Callable[..., Any]] = None,
        http_post: Optional[Callable[..., Any]] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db_path = str(Path(db_path).resolve())
        self.news_filter = news_filter or NewsFilterPipeline(self.db_path, now_fn=now_fn)
        self.weather_service = weather_service
        self.allowed_lan_hosts = list(allowed_lan_hosts or ())
        self.proxy_url = proxy_url or os.getenv("MONIKA_SEARCH_PROXY") or os.getenv("MONIKA_TELEGRAM_PROXY") or None
        self.server_health_url = server_health_url
        self.dev_mode = bool(dev_mode)
        self._http_get = http_get
        self._http_post = http_post
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))

        self._sem = asyncio.Semaphore(2)
        self._inflight: Dict[str, asyncio.Task] = {}
        self._etag_cache: Dict[str, Tuple[Optional[str], Optional[str]]] = {}
        self._cb_state: Dict[str, Dict[str, Any]] = {}  # url -> {fails: int, open_until: datetime | None}
        self._last_polled: Dict[str, datetime] = {}

        self.enabled_groups: Dict[str, bool] = {g: True for g in ALL_CONNECTOR_GROUPS}
        self.discover_context_provider: Optional[Callable[[], Any]] = None
        self._manager: Optional[SQLiteConnectionManager] = None
        self._db: Any = None

    async def initialize(self) -> None:
        if self._db is not None:
            return
        await self.news_filter.initialize()
        mgr = SQLiteConnectionManager.for_path(self.db_path)
        conn = await mgr.acquire()
        self._manager = mgr
        self._db = conn
        async with mgr.write_transaction():
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS feed_subscriptions (
                    id TEXT PRIMARY KEY,
                    source_type TEXT NOT NULL,
                    name TEXT NOT NULL,
                    url TEXT NOT NULL UNIQUE,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    etag TEXT,
                    last_modified TEXT,
                    last_polled_at TEXT,
                    cb_failures INTEGER NOT NULL DEFAULT 0,
                    cb_open_until TEXT
                )
                """
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS monika_wishlist (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    app_id INTEGER DEFAULT 0,
                    genre TEXT DEFAULT '',
                    note TEXT DEFAULT '',
                    dev_connector_idea INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                )
                """
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS feed_history (
                    id TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    title TEXT NOT NULL,
                    snippet TEXT NOT NULL,
                    url TEXT DEFAULT '',
                    media_kind TEXT DEFAULT 'article',
                    shown_at TEXT NOT NULL
                )
                """
            )
            await conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS feed_history_fts USING fts5(
                    title, snippet, source, url,
                    content='feed_history',
                    content_rowid='rowid',
                    tokenize='unicode61'
                )
                """
            )
            await conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS feed_history_ai AFTER INSERT ON feed_history BEGIN
                    INSERT INTO feed_history_fts(rowid, title, snippet, source, url)
                    VALUES (new.rowid, new.title, new.snippet, new.source, new.url);
                END;
                """
            )
            await conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS feed_history_ad AFTER DELETE ON feed_history BEGIN
                    INSERT INTO feed_history_fts(feed_history_fts, rowid, title, snippet, source, url)
                    VALUES ('delete', old.rowid, old.title, old.snippet, old.source, old.url);
                END;
                """
            )
            await conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS feed_history_au AFTER UPDATE ON feed_history BEGIN
                    INSERT INTO feed_history_fts(feed_history_fts, rowid, title, snippet, source, url)
                    VALUES ('delete', old.rowid, old.title, old.snippet, old.source, old.url);
                    INSERT INTO feed_history_fts(rowid, title, snippet, source, url)
                    VALUES (new.rowid, new.title, new.snippet, new.source, new.url);
                END;
                """
            )
            # Seed Monika's default wishlist entries
            now_iso = self._now_fn().isoformat()
            for item in (self.news_filter.tastes.get("wishlist_defaults") or []):
                wid = f"mw_{re.sub(r'[^a-z0-9]+', '_', str(item['title']).lower())}"
                await conn.execute(
                    """
                    INSERT OR IGNORE INTO monika_wishlist (id, title, app_id, genre, note, dev_connector_idea, created_at)
                    VALUES (?, ?, ?, ?, ?, 0, ?)
                    """,
                    (wid, str(item["title"]), int(item.get("app_id") or 0), str(item.get("genre") or ""), str(item.get("note") or ""), now_iso),
                )

    async def close(self) -> None:
        if self._manager is not None:
            self._db = None
            mgr = self._manager
            self._manager = None
            await mgr.release()
        await self.news_filter.close()

    @staticmethod
    def _is_youtube_handle_url(url: str) -> bool:
        parsed = urlparse((url or "").strip())
        host = (parsed.hostname or "").lower()
        return host in ("youtube.com", "www.youtube.com", "m.youtube.com") and (
            parsed.path.startswith("/@") or parsed.path.startswith("/channel/")
        )

    async def _resolve_youtube_rss_url(self, url: str) -> Optional[str]:
        """Convert youtube.com/@handle or /channel/UC... into its Atom XML RSS feed URL."""
        cleaned = (url or "").strip()
        if not self._is_youtube_handle_url(cleaned):
            return None
        parsed = urlparse(cleaned)
        if parsed.path.startswith("/channel/UC"):
            cid = parsed.path.split("/channel/", 1)[1].split("/", 1)[0]
            if re.match(r"^UC[A-Za-z0-9_-]+$", cid):
                return f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}"
        resp = await self.fetch_url_safe(cleaned, max_bytes=2_000_000)
        if resp is None or getattr(resp, "status_code", 0) != 200:
            return None
        text = getattr(resp, "text", "") or ""
        patterns = (
            r'<link[^>]+type=["\']application/rss\+xml["\'][^>]+href=["\']https://www\.youtube\.com/feeds/videos\.xml\?channel_id=(UC[A-Za-z0-9_-]+)["\']',
            r'<link[^>]+href=["\']https://www\.youtube\.com/feeds/videos\.xml\?channel_id=(UC[A-Za-z0-9_-]+)["\'][^>]+type=["\']application/rss\+xml["\']',
            r'rel=["\']canonical["\'][^>]+href=["\']https://www\.youtube\.com/channel/(UC[A-Za-z0-9_-]+)["\']',
            r'"externalId"\s*:\s*"(UC[A-Za-z0-9_-]+)"',
            r'"channelId"\s*:\s*"(UC[A-Za-z0-9_-]+)"',
            r'channel_id=(UC[A-Za-z0-9_-]+)',
        )
        for pat in patterns:
            m = re.search(pat, text, re.IGNORECASE)
            if m:
                return f"https://www.youtube.com/feeds/videos.xml?channel_id={m.group(1)}"
        return None

    async def add_subscription(self, *, source_type: str, name: str, url: str) -> Dict[str, Any]:
        norm_url = normalize_feed_url(url)
        validate_public_url(norm_url, allowed_lan_hosts=self.allowed_lan_hosts)
        if self._is_youtube_handle_url(norm_url):
            resolved = await self._resolve_youtube_rss_url(norm_url)
            if resolved:
                norm_url = resolved
                source_type = "youtube"
        assert self._manager is not None
        sid = f"sub_{uuid.uuid4().hex[:8]}"
        async with self._manager.write_transaction() as conn:
            await conn.execute(
                "INSERT OR IGNORE INTO feed_subscriptions (id, source_type, name, url, enabled) VALUES (?, ?, ?, ?, 1)",
                (sid, source_type.strip(), name.strip()[:80], norm_url),
            )
        return {"id": sid, "source_type": source_type, "name": name, "url": norm_url}

    async def list_subscriptions(self) -> List[Dict[str, Any]]:
        if self._db is None:
            return []
        cur = await self._db.execute("SELECT * FROM feed_subscriptions ORDER BY source_type, name")
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in await cur.fetchall()]

    async def delete_subscription(self, sub_id: str) -> bool:
        if self._manager is None:
            return False
        async with self._manager.write_transaction() as conn:
            cur = await conn.execute("DELETE FROM feed_subscriptions WHERE id = ?", (sub_id,))
            return (cur.rowcount or 0) > 0

    async def import_youtube_csv(self, csv_text: str) -> int:
        subs = parse_youtube_takeout_csv(csv_text)
        cnt = 0
        for s in subs:
            await self.add_subscription(**s)
            cnt += 1
        return cnt

    async def import_opml_text(self, opml_text: str) -> int:
        subs = parse_opml(opml_text)
        cnt = 0
        for s in subs:
            await self.add_subscription(**s)
            cnt += 1
        return cnt

    def is_circuit_open(self, url: str) -> bool:
        st = self._cb_state.get(url)
        if not st or not st.get("open_until"):
            return False
        return self._now_fn() < st["open_until"]

    async def _record_cb_failure(self, url: str) -> None:
        st = self._cb_state.setdefault(url, {"fails": 0, "open_until": None})
        st["fails"] += 1
        if st["fails"] >= 3:
            st["open_until"] = self._now_fn() + timedelta(hours=6)

    async def _reset_cb(self, url: str) -> None:
        self._cb_state[url] = {"fails": 0, "open_until": None}
        if len(self._cb_state) > 200:
            for old_k in list(self._cb_state.keys())[: len(self._cb_state) - 200]:
                self._cb_state.pop(old_k, None)
        if len(self._last_polled) > 200:
            for old_k in list(self._last_polled.keys())[: len(self._last_polled) - 200]:
                self._last_polled.pop(old_k, None)

    async def fetch_url_safe(self, url: str, *, max_bytes: int = 524288) -> Optional[httpx.Response]:
        """Single-Flight + Semaphore(2) + SSRF check + ETag 304 + proxy fallback + Circuit Breaker."""
        validate_public_url(url, allowed_lan_hosts=self.allowed_lan_hosts)
        if self.is_circuit_open(url):
            return None

        if url in self._inflight and not self._inflight[url].done():
            return await self._inflight[url]

        async def _do_fetch() -> Optional[httpx.Response]:
            async with self._sem:
                headers: Dict[str, str] = {"User-Agent": "MonikaProactive/2.0 (RSS Reader)"}
                etag, lm = self._etag_cache.get(url, (None, None))
                if etag:
                    headers["If-None-Match"] = etag
                if lm:
                    headers["If-Modified-Since"] = lm

                async def _single(target: str) -> httpx.Response:
                    validate_public_url(target, allowed_lan_hosts=self.allowed_lan_hosts)
                    if self._http_get is not None:
                        return await self._http_get(target, headers=headers)
                    target_host = (urlparse(target).hostname or "").lower()
                    use_proxy = None if target_host in {h.lower() for h in self.allowed_lan_hosts} else self.proxy_url
                    try:
                        async with httpx.AsyncClient(timeout=12.0, trust_env=False, follow_redirects=False, proxy=use_proxy) as cli:
                            return await cli.get(target, headers=headers)
                    except Exception:
                        if use_proxy:
                            async with httpx.AsyncClient(timeout=12.0, trust_env=False, follow_redirects=False) as cli:
                                return await cli.get(target, headers=headers)
                        raise

                try:
                    current_url = url
                    resp = await _single(current_url)
                    hops = 0
                    while getattr(resp, "status_code", 0) in (301, 302, 303, 307, 308) and hops < 3:
                        loc = resp.headers.get("location")
                        if not loc:
                            break
                        current_url = urljoin(current_url, loc)
                        validate_public_url(current_url, allowed_lan_hosts=self.allowed_lan_hosts)
                        resp = await _single(current_url)
                        hops += 1
                    if resp.status_code == 304:
                        await self._reset_cb(url)
                        return resp
                    if resp.status_code >= 400:
                        await self._record_cb_failure(url)
                        return resp
                    if len(getattr(resp, "content", b"") or b"") > max_bytes:
                        return None
                    new_etag = resp.headers.get("etag") or etag
                    new_lm = resp.headers.get("last-modified") or lm
                    self._etag_cache[url] = (new_etag, new_lm)
                    if len(self._etag_cache) > 200:
                        for old_k in list(self._etag_cache.keys())[: len(self._etag_cache) - 200]:
                            self._etag_cache.pop(old_k, None)
                    await self._reset_cb(url)
                    return resp
                except Exception as exc:
                    logger.debug("Feed fetch failure for %s: %s", url, exc)
                    await self._record_cb_failure(url)
                    return None

        task = asyncio.create_task(_do_fetch())
        self._inflight[url] = task
        try:
            return await task
        finally:
            self._inflight.pop(url, None)

    async def check_twitch_live(self, channel_login: str, *, helix_token: Optional[str] = None, client_id: Optional[str] = None) -> Optional[Dict[str, str]]:
        """Twitch connector via Helix API or zero-key HTTP fallback (strictly no streamlink/yt-dlp subprocess)."""
        login = re.sub(r"[^a-zA-Z0-9_]", "", channel_login or "")
        if not login:
            return None
        if helix_token and client_id:
            url = f"https://api.twitch.tv/helix/streams?user_login={login}"
            validate_public_url(url)
            if self._http_get is not None:
                resp = await self._http_get(url, headers={"Client-Id": client_id, "Authorization": f"Bearer {helix_token}"})
                if getattr(resp, "status_code", 0) == 200:
                    data = (resp.json() or {}).get("data") or []
                    if data:
                        s = data[0]
                        return {"source": "twitch", "external_id": str(s.get("id") or login), "title": f"{login} в эфире: {s.get('title', '')}", "snippet": str(s.get("game_name") or ""), "url": f"https://www.twitch.tv/{login}"}
            return None
        resp = await self.fetch_url_safe(f"https://www.twitch.tv/{login}")
        if resp is not None and getattr(resp, "status_code", 0) == 200 and '"isLiveBroadcast":true' in getattr(resp, "text", ""):
            return {"source": "twitch", "external_id": f"{login}_{self._now_fn().date().isoformat()}", "title": f"{login} сейчас стримит на Twitch", "snippet": "Live stream", "url": f"https://www.twitch.tv/{login}"}
        return None

    async def poll_anilist_trending(self) -> List[Dict[str, str]]:
        """AniList GraphQL zero-key connector for anime/series updates only."""
        url = "https://graphql.anilist.co"
        validate_public_url(url)
        query = {"query": "{ Page(page:1, perPage:5) { media(type:ANIME, sort:TRENDING_DESC) { id title { romaji english } nextAiringEpisode { episode } siteUrl } } }"}
        try:
            if self._http_post is not None:
                resp = await self._http_post(url, json=query)
            else:
                async with httpx.AsyncClient(timeout=8.0, trust_env=False, follow_redirects=False, proxy=self.proxy_url) as cli:
                    resp = await cli.post(url, json=query)
            if getattr(resp, "status_code", 0) != 200:
                return []
            media = (((resp.json() or {}).get("data") or {}).get("Page") or {}).get("media") or []
            out = []
            for m in media:
                t = (m.get("title") or {}).get("english") or (m.get("title") or {}).get("romaji") or ""
                ep = (m.get("nextAiringEpisode") or {}).get("episode")
                if t:
                    out.append({"source": "anilist", "external_id": f"al_{m.get('id')}_{ep or 0}", "title": f"{t}" + (f" (новая серия {ep})" if ep else ""), "snippet": "AniList anime update", "url": str(m.get("siteUrl") or "")})
            return out
        except Exception:
            return []

    async def poll_local_weather_and_health(self, *, city: str = "Moscow") -> List[ProactiveCandidate]:
        """Group 11: shared WeatherService severe weather alert + home server 127.0.0.1 health check."""
        alerts: List[ProactiveCandidate] = []
        if self.weather_service is not None:
            fetch_fn = getattr(self.weather_service, "get_forecast_168h", None) or getattr(
                self.weather_service, "get_weather", None
            )
            if callable(fetch_fn):
                try:
                    w = await fetch_fn(city)
                    if isinstance(w, dict):
                        cond = str(w.get("condition") or "").lower()
                        temp = w.get("temperature_c") if w.get("temperature_c") is not None else w.get("temp_c")
                        if any(k in cond for k in ("гроза", "шторм", "storm", "ливень", "сильный снег")) or (
                            isinstance(temp, (int, float)) and temp <= -25
                        ):
                            alerts.append(
                                ProactiveCandidate(
                                    category="system_alert",
                                    source="weather_alert",
                                    priority="high",
                                    base_score=1.1,
                                    dedup_key=f"weather_alert:{city}:{self._now_fn().date().isoformat()}:{cond[:12]}",
                                    payload={"city": city, "condition": w.get("condition"), "temp_c": temp},
                                )
                            )
                except Exception:
                    pass
        if self.server_health_url:
            resp = await self.fetch_url_safe(self.server_health_url)
            if resp is None or getattr(resp, "status_code", 500) >= 500:
                alerts.append(
                    ProactiveCandidate(
                        category="system_alert",
                        source="server_health",
                        priority="critical",
                        base_score=1.4,
                        dedup_key=f"server_health_down:{self._now_fn().date().isoformat()}:{self._now_fn().hour}",
                        payload={"url": self.server_health_url, "status": getattr(resp, "status_code", "unreachable")},
                    )
                )
        return alerts

    async def poll_all(
        self,
        *,
        player_interests: Sequence[str] = (),
        player_taboos: Sequence[str] = (),
        active_titles: Sequence[str] = (),
        recent_browser_titles: Sequence[str] = (),
        force: bool = False,
        max_per_feed: int = 3,
    ) -> List[ProactiveCandidate]:
        """Poll active subscriptions + local triggers and return filtered, deduped, diversified ProactiveCandidates."""
        subs = await self.list_subscriptions()
        now = self._now_fn()
        raw_items: List[Dict[str, str]] = []

        for sub in subs:
            if not sub.get("enabled"):
                continue
            url = str(sub["url"])
            fetch_url = normalize_feed_url(url)
            src = str(sub["source_type"])
            feed_key = str(sub.get("id") or fetch_url)
            feed_name = str(sub.get("name") or src)
            if self._is_youtube_handle_url(fetch_url):
                resolved_yt = await self._resolve_youtube_rss_url(fetch_url)
                if resolved_yt:
                    fetch_url = resolved_yt
                    src = "youtube"
                    if self._manager is not None:
                        try:
                            async with self._manager.write_transaction() as conn:
                                await conn.execute(
                                    "UPDATE feed_subscriptions SET url = ?, source_type = 'youtube', cb_failures = 0 WHERE id = ?",
                                    (resolved_yt, str(sub["id"])),
                                )
                        except Exception:
                            pass
            ttl = FEED_TTL_SECONDS.get(src, 1800)
            last_p = self._last_polled.get(fetch_url)
            if not force and last_p is not None and (now - last_p).total_seconds() < ttl:
                continue
            self._last_polled[fetch_url] = now
            resp = await self.fetch_url_safe(fetch_url)
            if self._manager is not None:
                cb_fails = int((self._cb_state.get(fetch_url) or {}).get("fails", 0))
                try:
                    async with self._manager.write_transaction() as conn:
                        await conn.execute(
                            "UPDATE feed_subscriptions SET last_polled_at = ?, cb_failures = ? WHERE id = ?",
                            (now.isoformat(), cb_fails, str(sub["id"])),
                        )
                except Exception:
                    pass
            if resp is None or getattr(resp, "status_code", 0) != 200:
                continue
            text = getattr(resp, "text", "")
            sub_items: List[Dict[str, str]] = []
            if src == "reddit" and ("api.pullpush.io" in fetch_url or fetch_url.endswith(".json")):
                try:
                    payload = resp.json() or {}
                    if "api.pullpush.io" in fetch_url:
                        posts = payload.get("data") or []
                        for d in posts[:10]:
                            if not isinstance(d, dict):
                                continue
                            permalink = str(d.get("permalink") or "")
                            item_url = str(d.get("full_link") or (f"https://reddit.com{permalink}" if permalink else ""))
                            sub_items.append({
                                "source": "reddit",
                                "external_id": str(d.get("id") or ""),
                                "title": str(d.get("title") or ""),
                                "snippet": str(d.get("selftext") or "")[:300],
                                "url": item_url,
                            })
                    else:
                        posts = ((payload.get("data") or {}).get("children") or [])
                        for ch in posts[:10]:
                            d = ch.get("data") or {}
                            sub_items.append({"source": "reddit", "external_id": str(d.get("id") or ""), "title": str(d.get("title") or ""), "snippet": str(d.get("selftext") or "")[:300], "url": f"https://reddit.com{d.get('permalink', '')}"})
                except Exception:
                    pass
            elif src == "steam":
                try:
                    news = ((resp.json() or {}).get("appnews") or {}).get("newsitems") or []
                    for n in news[:8]:
                        sub_items.append({"source": "steam", "external_id": str(n.get("gid") or ""), "title": str(n.get("title") or ""), "snippet": str(n.get("contents") or "")[:300], "url": str(n.get("url") or "")})
                except Exception:
                    sub_items.extend(parse_rss_or_atom(text, source=src))
            else:
                sub_items.extend(parse_rss_or_atom(text, source=src))
            for item in sub_items:
                item["_feed_key"] = feed_key
                item["_feed_name"] = feed_name
                raw_items.append(item)

        buckets: Dict[str, List[ProactiveCandidate]] = {}
        for raw in raw_items:
            res = await self.news_filter.process_item(
                source=raw["source"],
                external_id=raw["external_id"],
                raw_title=raw["title"],
                raw_snippet=raw.get("snippet", ""),
                url=raw.get("url"),
                player_interests=player_interests,
                player_taboos=player_taboos,
                active_titles=active_titles,
                recent_browser_titles=recent_browser_titles,
            )
            if res.accepted:
                media_kind = "video" if raw["source"] == "youtube" else ("stream" if raw["source"] == "twitch" else ("game" if raw["source"] == "steam" else ("music" if raw["source"] == "music" else "article")))
                cand = ProactiveCandidate(
                    category="feed",
                    source=raw["source"],
                    priority="high" if res.cross_source_boost > 0 else "normal",
                    base_score=res.final_score,
                    tainted=True,
                    dedup_key=res.canonical_url or f"{raw['source']}:{raw['external_id']}",
                    cluster_id=res.cluster_id,
                    url=res.canonical_url or raw.get("url"),
                    media_kind=media_kind,
                    player_already_saw=res.player_already_saw,
                    payload={
                        "title": res.title,
                        "snippet": res.snippet,
                        "taste_label": res.taste_label,
                        "feed_name": raw.get("_feed_name", raw["source"]),
                    },
                )
                fkey = str(raw.get("_feed_key") or raw["source"])
                buckets.setdefault(fkey, []).append(cand)

        # Fair per-feed diversity cap + round-robin interleaving across active feeds
        cap = max(1, int(max_per_feed))
        capped_groups: List[List[ProactiveCandidate]] = []
        for group in buckets.values():
            group.sort(key=lambda c: c.base_score, reverse=True)
            capped_groups.append(group[:cap])
        capped_groups.sort(key=lambda g: g[0].base_score if g else 0.0, reverse=True)

        candidates: List[ProactiveCandidate] = []
        for slot in range(cap):
            for group in capped_groups:
                if slot < len(group):
                    candidates.append(group[slot])

        if self.enabled_groups.get("local_weather_health", True):
            local_cands = await self.poll_local_weather_and_health()
            local_cands.sort(key=lambda c: c.base_score, reverse=True)
            candidates.extend(local_cands)

        return candidates

    async def ensure_default_subscriptions(self) -> List[Dict[str, Any]]:
        """Idempotently ensure working default MAS/DDLC feeds exist in feed_subscriptions."""
        if self._db is None or self._manager is None:
            return []
        existing = {str(s.get("url") or "") for s in await self.list_subscriptions()}
        added: List[Dict[str, Any]] = []
        for entry in DEFAULT_MAS_FEEDS:
            norm = normalize_feed_url(entry["url"])
            if norm in existing:
                continue
            try:
                res = await self.add_subscription(
                    source_type=entry["source_type"],
                    name=entry["name"],
                    url=norm,
                )
                existing.add(norm)
                added.append(res)
            except Exception as exc:
                logger.debug("Default MAS feed skipped (%s): %s", entry["url"], exc)
        return added

    async def discover_recommended_feeds(
        self,
        *,
        interests: Sequence[str] = (),
        include_defaults: bool = True,
        max_add: int = 6,
    ) -> Dict[str, Any]:
        """Auto-discover and subscribe to direct RSS/Atom/Steam feeds matching player profile & wishlist."""
        if self._db is None or self._manager is None:
            return {"added": [], "matched_topics": [], "count": 0}
        corpus_parts: List[str] = [str(x) for x in interests if str(x or "").strip()]
        try:
            for w in await self.list_wishlist():
                corpus_parts.append(str(w.get("title") or ""))
                corpus_parts.append(str(w.get("genre") or ""))
        except Exception:
            pass
        if callable(self.discover_context_provider):
            try:
                ctx_vals = self.discover_context_provider()
                if asyncio.iscoroutine(ctx_vals):
                    ctx_vals = await ctx_vals
                if isinstance(ctx_vals, (list, tuple, set)):
                    corpus_parts.extend(str(x) for x in ctx_vals if x)
                elif isinstance(ctx_vals, dict):
                    for v in ctx_vals.values():
                        if isinstance(v, (list, tuple)):
                            corpus_parts.extend(str(x) for x in v if x)
                        elif v:
                            corpus_parts.append(str(v))
            except Exception as exc:
                logger.debug("discover_context_provider skipped: %s", exc)

        added: List[Dict[str, Any]] = []
        if include_defaults:
            added.extend(await self.ensure_default_subscriptions())

        corpus = " ".join(corpus_parts).lower()
        existing = {str(s.get("url") or "") for s in await self.list_subscriptions()}
        matched_topics: List[str] = []
        for cand in INTEREST_FEED_CATALOG:
            if len(added) >= max_add + (len(DEFAULT_MAS_FEEDS) if include_defaults else 0):
                break
            kws = cand.get("keywords") or ()
            hits = [kw for kw in kws if kw in corpus]
            if not hits:
                continue
            matched_topics.extend(hits[:2])
            norm = normalize_feed_url(cand["url"])
            if norm in existing:
                continue
            try:
                sub = await self.add_subscription(
                    source_type=str(cand["source_type"]),
                    name=str(cand["name"]),
                    url=norm,
                )
                existing.add(norm)
                added.append(sub)
            except Exception as exc:
                logger.debug("Interest feed add failed (%s): %s", cand["url"], exc)
        return {
            "added": added,
            "count": len(added),
            "matched_topics": sorted(set(matched_topics))[:12],
        }

    # --- Monika Wishlist CRUD ---
    async def list_wishlist(self) -> List[Dict[str, Any]]:
        if self._db is None:
            return []
        cur = await self._db.execute("SELECT * FROM monika_wishlist ORDER BY created_at DESC")
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in await cur.fetchall()]

    async def add_wishlist_item(self, *, title: str, app_id: int = 0, genre: str = "", note: str = "", dev_connector_idea: bool = False) -> Dict[str, Any]:
        assert self._manager is not None
        wid = f"mw_{uuid.uuid4().hex[:8]}"
        now_iso = self._now_fn().isoformat()
        async with self._manager.write_transaction() as conn:
            await conn.execute(
                "INSERT INTO monika_wishlist (id, title, app_id, genre, note, dev_connector_idea, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (wid, title.strip()[:120], int(app_id), genre.strip()[:60], note.strip()[:250], 1 if dev_connector_idea else 0, now_iso),
            )
        return {"id": wid, "title": title.strip()[:120], "app_id": int(app_id), "genre": genre, "note": note}

    async def remove_wishlist_item(self, item_id: str) -> bool:
        if self._manager is None:
            return False
        async with self._manager.write_transaction() as conn:
            cur = await conn.execute("DELETE FROM monika_wishlist WHERE id = ?", (item_id,))
            return (cur.rowcount or 0) > 0

    # --- feed_history + FTS5 ---
    async def record_feed_shown(self, candidate: ProactiveCandidate) -> str:
        assert self._manager is not None
        hid = f"fh_{candidate.candidate_id}"
        title = str(candidate.payload.get("title") or candidate.dedup_key)[:180]
        snippet = str(candidate.payload.get("snippet") or "")[:350]
        shown_at = self._now_fn().isoformat()
        async with self._manager.write_transaction() as conn:
            await conn.execute("DELETE FROM feed_history WHERE id = ?", (hid,))
            await conn.execute(
                "INSERT INTO feed_history (id, source, title, snippet, url, media_kind, shown_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (hid, candidate.source, title, snippet, candidate.url or "", candidate.media_kind or "article", shown_at),
            )
            cutoff = (self._now_fn() - timedelta(days=90)).isoformat()
            await conn.execute("DELETE FROM feed_history WHERE shown_at < ?", (cutoff,))
        return hid

    async def search_feed_history(self, query: str, *, limit: int = 8) -> List[Dict[str, Any]]:
        if self._db is None:
            return []
        tokens = [t for t in re.findall(r"[\wа-яА-ЯёЁ]+", query or "") if t][:6]
        if not tokens:
            cur = await self._db.execute("SELECT id, source, title, snippet, url, media_kind, shown_at FROM feed_history ORDER BY shown_at DESC LIMIT ?", (limit,))
        else:
            fts_match = " OR ".join(f'"{t}"' for t in tokens)
            cur = await self._db.execute(
                """
                SELECT h.id, h.source, h.title, h.snippet, h.url, h.media_kind, h.shown_at
                FROM feed_history h
                JOIN feed_history_fts fts ON fts.rowid = h.rowid
                WHERE feed_history_fts MATCH ?
                ORDER BY bm25(feed_history_fts)
                LIMIT ?
                """,
                (fts_match, limit),
            )
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in await cur.fetchall()]


def format_mas_feed_delivery(candidate: ProactiveCandidate, spoken_text: str) -> Dict[str, Any]:
    """Strip bare URLs from MAS room dialogue and attach clean open/copy action metadata."""
    clean_speech = re.sub(r"https?://\S+", "", spoken_text or "").strip()
    clean_speech = re.sub(r"\s{2,}", " ", clean_speech)
    actions = []
    if candidate.url and candidate.media_kind in ("video", "stream", "game", "music", "article"):
        actions.append({"label": "Открыть ссылку", "action": "open_url", "url": candidate.url})
        actions.append({"label": "Скопировать ссылку", "action": "copy_url", "url": candidate.url})
    return {"text": clean_speech, "actions": actions, "media_kind": candidate.media_kind}


def format_telegram_feed_delivery(candidate: ProactiveCandidate, spoken_text: str) -> Dict[str, Any]:
    """Single clean Telegram message with inline feedback buttons."""
    msg = (spoken_text or "").strip()
    if candidate.url and candidate.url not in msg:
        msg = f"{msg}\n{candidate.url}".strip()
    return {
        "text": msg,
        "reply_markup": {
            "inline_keyboard": [[
                {"text": "Интересно 👍", "callback_data": f"pf:pos:{candidate.category}:{candidate.source}"},
                {"text": "Меньше такого 👎", "callback_data": f"pf:dis:{candidate.category}:{candidate.source}"},
            ]]
        },
    }
