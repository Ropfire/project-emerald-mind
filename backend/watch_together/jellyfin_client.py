"""Async Jellyfin client for Watch-Together with strict owner/device session filtering."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import logging
import os
import re
from typing import Any, Callable, Dict, Iterable, List, Optional, Set
from urllib.parse import quote

import httpx

logger = logging.getLogger("monika.watch_together.jellyfin")

_TICKS_PER_SECOND = 10_000_000.0
_TEXT_SUB_CODECS = frozenset({"srt", "subrip", "ass", "ssa", "vtt", "webvtt", "sub", "txt"})
_RATING_18_PLUS = frozenset({"NC-17", "18+", "XXX", "ADULT", "R18", "X", "TV-MA"})
_TAG_18_PLUS = frozenset({"18+", "adult", "erotica", "hentai", "nsfw"})

_LANG_ALIASES = {
    "rus": "ru",
    "ru": "ru",
    "russian": "ru",
    "eng": "en",
    "en": "en",
    "english": "en",
    "jpn": "ja",
    "ja": "ja",
    "jap": "ja",
    "japanese": "ja",
}


class JellyfinError(Exception):
    """Raised when Jellyfin API interaction fails or is misconfigured."""


def _split_csv_lower(raw: Optional[UnionStrOrIter]) -> Set[str]:
    if raw is None:
        return set()
    if isinstance(raw, str):
        parts = re.split(r"[,;]+", raw)
    else:
        parts = [str(x) for x in raw]
    return {p.strip().lower() for p in parts if p and p.strip()}


# Alias for clean typing without Python <3.10 issues
UnionStrOrIter = Any


def normalize_lang_code(lang: Optional[str]) -> str:
    low = (lang or "").strip().lower()
    if not low:
        return "ru"
    return _LANG_ALIASES.get(low, low[:2] if len(low) >= 2 else low)


def _detect_is_18_plus(item: Dict[str, Any]) -> bool:
    rating = str(item.get("OfficialRating") or "").strip().upper()
    if rating in _RATING_18_PLUS:
        return True
    for bucket in (item.get("Tags") or [], item.get("Genres") or []):
        if isinstance(bucket, list):
            for entry in bucket:
                if str(entry or "").strip().lower() in _TAG_18_PLUS:
                    return True
    return False


@dataclass
class JellyfinSession:
    session_id: str
    user_id: str
    user_name: str
    device_id: str
    device_name: str
    client: str
    item_id: str
    media_source_id: str
    title: str
    item_type: str
    series_name: Optional[str] = None
    season_number: Optional[int] = None
    episode_number: Optional[int] = None
    position_ticks: int = 0
    position_seconds: float = 0.0
    runtime_seconds: float = 0.0
    is_paused: bool = False
    audio_language: str = "ru"
    subtitles: List[Dict[str, Any]] = field(default_factory=list)
    genres: List[str] = field(default_factory=list)
    official_rating: Optional[str] = None
    is_18_plus: bool = False
    poster_url: Optional[str] = None
    stream_url: Optional[str] = None
    media_path: Optional[str] = None

    @property
    def media_key(self) -> str:
        return f"jellyfin:{self.item_id}"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class JellyfinClient:
    """Async httpx adapter for Jellyfin `/Sessions`, subtitles, playback pause, and unwatched discovery."""

    def __init__(
        self,
        *,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        allowed_users: Optional[Any] = None,
        allowed_devices: Optional[Any] = None,
        strict_owner_filter: bool = True,
        timeout_seconds: float = 8.0,
        http_client_factory: Optional[Callable[..., httpx.AsyncClient]] = None,
    ) -> None:
        raw_url = base_url if base_url is not None else (os.getenv("MONIKA_JELLYFIN_URL") or os.getenv("JELLYFIN_URL") or "")
        raw_key = api_key if api_key is not None else (os.getenv("MONIKA_JELLYFIN_API_KEY") or os.getenv("JELLYFIN_API_KEY") or "")
        self.base_url = str(raw_url or "").strip().rstrip("/")
        self.api_key = str(raw_key or "").strip()

        raw_users = allowed_users if allowed_users is not None else os.getenv("MONIKA_JELLYFIN_USER", "")
        raw_devices = allowed_devices if allowed_devices is not None else os.getenv("MONIKA_JELLYFIN_DEVICES", "")
        self.allowed_users: Set[str] = _split_csv_lower(raw_users)
        self.allowed_devices: Set[str] = _split_csv_lower(raw_devices)
        self.strict_owner_filter: bool = bool(strict_owner_filter)
        self.timeout_seconds: float = max(1.0, float(timeout_seconds))
        self._http_client_factory = http_client_factory

    def is_configured(self) -> bool:
        return bool(self.base_url and self.api_key)

    def _headers(self) -> Dict[str, str]:
        return {
            "X-Emby-Token": self.api_key,
            "Accept": "application/json",
        }

    def _build_client(self) -> httpx.AsyncClient:
        if self._http_client_factory is not None:
            return self._http_client_factory(timeout=self.timeout_seconds, trust_env=False)
        return httpx.AsyncClient(timeout=self.timeout_seconds, trust_env=False, follow_redirects=False)

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
    ) -> Any:
        if not self.is_configured():
            raise JellyfinError("Jellyfin URL or API key is not configured.")
        url = f"{self.base_url}{path}"
        async with self._build_client() as client:
            resp = await client.request(method, url, params=params, headers=self._headers())
            resp.raise_for_status()
            if not resp.content:
                return None
            return resp.json()

    async def _request_text(
        self,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        if not self.is_configured():
            raise JellyfinError("Jellyfin URL or API key is not configured.")
        url = f"{self.base_url}{path}"
        async with self._build_client() as client:
            resp = await client.get(url, params=params, headers={"X-Emby-Token": self.api_key})
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            return resp.text

    def session_matches_owner(self, raw_session: Dict[str, Any]) -> bool:
        """Strictly verify that a Jellyfin session belongs to the configured owner user/device."""
        if not isinstance(raw_session, dict):
            return False

        user_name = str(raw_session.get("UserName") or "").strip().lower()
        user_id = str(raw_session.get("UserId") or "").strip().lower()
        device_name = str(raw_session.get("DeviceName") or "").strip().lower()
        device_id = str(raw_session.get("DeviceId") or "").strip().lower()

        if self.strict_owner_filter and not self.allowed_users and not self.allowed_devices:
            return False

        if self.allowed_users:
            if user_name not in self.allowed_users and user_id not in self.allowed_users:
                return False

        if self.allowed_devices:
            if device_name not in self.allowed_devices and device_id not in self.allowed_devices:
                return False

        return True

    def _parse_session(self, raw: Dict[str, Any]) -> Optional[JellyfinSession]:
        item = raw.get("NowPlayingItem")
        if not isinstance(item, dict) or not item.get("Id"):
            return None

        play_state = raw.get("PlayState") or {}
        pos_ticks = int(play_state.get("PositionTicks") or 0)
        runtime_ticks = int(item.get("RunTimeTicks") or 0)
        audio_idx = play_state.get("AudioStreamIndex")
        streams = item.get("MediaStreams") or []

        audio_lang = "ru"
        subtitles: List[Dict[str, Any]] = []
        for st in streams:
            if not isinstance(st, dict):
                continue
            stype = str(st.get("Type") or "")
            if stype == "Audio":
                if audio_idx is not None and st.get("Index") == audio_idx:
                    audio_lang = normalize_lang_code(st.get("Language"))
                elif audio_idx is None and st.get("IsDefault"):
                    audio_lang = normalize_lang_code(st.get("Language"))
            elif stype == "Subtitle":
                codec = str(st.get("Codec") or "").strip().lower()
                subtitles.append(
                    {
                        "index": st.get("Index"),
                        "language": normalize_lang_code(st.get("Language")),
                        "raw_language": st.get("Language") or "",
                        "codec": codec,
                        "title": str(st.get("DisplayTitle") or st.get("Title") or ""),
                        "is_external": bool(st.get("IsExternal", False)),
                        "is_default": bool(st.get("IsDefault", False)),
                        "is_text": codec in _TEXT_SUB_CODECS or not codec,
                        "delivery_url": st.get("DeliveryUrl"),
                    }
                )

        item_id = str(item.get("Id") or "")
        media_sources = item.get("MediaSources") or []
        media_source_id = str(
            play_state.get("MediaSourceId")
            or (media_sources[0].get("Id") if media_sources and isinstance(media_sources[0], dict) else "")
            or item_id
        )
        media_path = item.get("Path")
        if not media_path and media_sources and isinstance(media_sources[0], dict):
            media_path = media_sources[0].get("Path")

        poster_url = f"{self.base_url}/Items/{quote(item_id)}/Images/Primary" if self.base_url else None
        stream_url = (
            f"{self.base_url}/Videos/{quote(item_id)}/stream?static=true&MediaSourceId={quote(media_source_id)}"
            if self.base_url
            else None
        )

        item_type = str(item.get("Type") or "Video")
        title = str(item.get("Name") or "Untitled")
        series_name = item.get("SeriesName")
        if item_type == "Episode" and series_name and title:
            s_num = item.get("ParentIndexNumber")
            e_num = item.get("IndexNumber")
            if s_num is not None and e_num is not None:
                title = f"{series_name} S{int(s_num):02d}E{int(e_num):02d} — {title}"

        return JellyfinSession(
            session_id=str(raw.get("Id") or ""),
            user_id=str(raw.get("UserId") or ""),
            user_name=str(raw.get("UserName") or ""),
            device_id=str(raw.get("DeviceId") or ""),
            device_name=str(raw.get("DeviceName") or ""),
            client=str(raw.get("Client") or ""),
            item_id=item_id,
            media_source_id=media_source_id,
            title=title,
            item_type=item_type,
            series_name=str(series_name) if series_name else None,
            season_number=int(item["ParentIndexNumber"]) if item.get("ParentIndexNumber") is not None else None,
            episode_number=int(item["IndexNumber"]) if item.get("IndexNumber") is not None else None,
            position_ticks=pos_ticks,
            position_seconds=round(pos_ticks / _TICKS_PER_SECOND, 3),
            runtime_seconds=round(runtime_ticks / _TICKS_PER_SECOND, 3),
            is_paused=bool(play_state.get("IsPaused", False)),
            audio_language=audio_lang,
            subtitles=subtitles,
            genres=[str(g) for g in (item.get("Genres") or []) if g],
            official_rating=str(item.get("OfficialRating")) if item.get("OfficialRating") else None,
            is_18_plus=_detect_is_18_plus(item),
            poster_url=poster_url,
            stream_url=stream_url,
            media_path=str(media_path) if media_path else None,
        )

    async def poll_active_session(self) -> Optional[JellyfinSession]:
        """Poll `/Sessions` and return the owner's active playback session (strictly filtered)."""
        if not self.is_configured():
            return None
        try:
            sessions_raw = await self._request_json("GET", "/Sessions")
        except Exception as exc:
            logger.warning("Jellyfin /Sessions poll failed: %s", exc)
            return None

        if not isinstance(sessions_raw, list):
            return None

        candidates: List[JellyfinSession] = []
        for raw in sessions_raw:
            if not self.session_matches_owner(raw):
                continue
            parsed = self._parse_session(raw)
            if parsed is not None:
                candidates.append(parsed)

        if not candidates:
            return None
        # Prefer actively playing over paused
        candidates.sort(key=lambda s: (s.is_paused, -s.position_ticks))
        return candidates[0]

    async def fetch_subtitles_srt(
        self,
        item_id: str,
        *,
        media_source_id: Optional[str] = None,
        subtitle_index: Optional[int] = None,
        language: Optional[str] = "ru",
        session: Optional[JellyfinSession] = None,
    ) -> Optional[str]:
        """Fetch text subtitles (.srt) for a Jellyfin item."""
        if not self.is_configured() or not item_id:
            return None

        source_id = media_source_id or (session.media_source_id if session else item_id) or item_id
        chosen_idx = subtitle_index
        delivery_url: Optional[str] = None

        if chosen_idx is None and session is not None and session.subtitles:
            pref_lang = normalize_lang_code(language)
            text_subs = [s for s in session.subtitles if s.get("is_text", True)] or list(session.subtitles)
            lang_matches = [s for s in text_subs if normalize_lang_code(s.get("language")) == pref_lang]
            picked = (
                (lang_matches[0] if lang_matches else None)
                or next((s for s in text_subs if s.get("is_default")), None)
                or (text_subs[0] if text_subs else None)
            )
            if picked is not None:
                chosen_idx = picked.get("index")
                delivery_url = picked.get("delivery_url")

        if chosen_idx is None and not delivery_url:
            return None

        if chosen_idx is not None:
            path = f"/Videos/{quote(item_id)}/{quote(source_id)}/Subtitles/{int(chosen_idx)}/0/Stream.srt"
            try:
                text = await self._request_text(path)
                if text and text.strip():
                    return text
            except Exception as exc:
                logger.debug("Jellyfin Stream.srt failed for %s: %s", item_id, exc)

        if delivery_url and str(delivery_url).startswith("/"):
            try:
                text = await self._request_text(str(delivery_url))
                if text and text.strip():
                    return text
            except Exception as exc:
                logger.debug("Jellyfin delivery_url failed for %s: %s", item_id, exc)

        return None

    async def pause(self, session_id: str) -> bool:
        if not self.is_configured() or not session_id:
            return False
        try:
            await self._request_json("POST", f"/Sessions/{quote(session_id)}/Playing/Pause")
            return True
        except Exception as exc:
            logger.warning("Jellyfin pause failed for session %s: %s", session_id, exc)
            return False

    async def unpause(self, session_id: str) -> bool:
        if not self.is_configured() or not session_id:
            return False
        try:
            await self._request_json("POST", f"/Sessions/{quote(session_id)}/Playing/Unpause")
            return True
        except Exception as exc:
            logger.warning("Jellyfin unpause failed for session %s: %s", session_id, exc)
            return False

    async def _resolve_owner_user_id(self, explicit_user_id: Optional[str] = None) -> Optional[str]:
        if explicit_user_id:
            if self.allowed_users and explicit_user_id.strip().lower() not in self.allowed_users:
                return None
            return explicit_user_id.strip()

        try:
            users = await self._request_json("GET", "/Users")
        except Exception as exc:
            logger.warning("Jellyfin /Users lookup failed: %s", exc)
            return None
        if not isinstance(users, list):
            return None

        for u in users:
            if not isinstance(u, dict):
                continue
            uid = str(u.get("Id") or "").strip()
            uname = str(u.get("Name") or "").strip().lower()
            if not self.allowed_users:
                if not self.strict_owner_filter and uid:
                    return uid
                continue
            if uname in self.allowed_users or uid.lower() in self.allowed_users:
                return uid
        return None

    async def list_unwatched(
        self,
        *,
        user_id: Optional[str] = None,
        limit: int = 20,
        include_item_types: str = "Movie,Series,Episode",
    ) -> List[Dict[str, Any]]:
        """List unwatched movies/series/episodes strictly for the owner account."""
        if not self.is_configured():
            return []
        uid = await self._resolve_owner_user_id(user_id)
        if not uid:
            return []
        cnt = max(1, min(50, int(limit or 20)))
        try:
            data = await self._request_json(
                "GET",
                f"/Users/{quote(uid)}/Items",
                params={
                    "Filters": "IsUnplayed",
                    "IsPlayed": "false",
                    "IncludeItemTypes": include_item_types,
                    "Recursive": "true",
                    "SortBy": "DateCreated",
                    "SortOrder": "Descending",
                    "Limit": cnt,
                    "Fields": "Genres,OfficialRating,RunTimeTicks,Overview",
                },
            )
        except Exception as exc:
            logger.warning("Jellyfin list_unwatched failed: %s", exc)
            return []

        items = (data or {}).get("Items") if isinstance(data, dict) else []
        out: List[Dict[str, Any]] = []
        for it in (items or [])[:cnt]:
            if not isinstance(it, dict):
                continue
            ticks = int(it.get("RunTimeTicks") or 0)
            iid = str(it.get("Id") or "")
            out.append(
                {
                    "id": iid,
                    "title": it.get("Name"),
                    "type": it.get("Type"),
                    "series_name": it.get("SeriesName"),
                    "season": it.get("ParentIndexNumber"),
                    "episode": it.get("IndexNumber"),
                    "year": it.get("ProductionYear"),
                    "genres": it.get("Genres") or [],
                    "duration_seconds": round(ticks / _TICKS_PER_SECOND, 1) if ticks else 0.0,
                    "is_18_plus": _detect_is_18_plus(it),
                    "poster_url": f"{self.base_url}/Items/{quote(iid)}/Images/Primary" if iid else None,
                }
            )
        return out

    async def check_new_episodes(
        self,
        *,
        user_id: Optional[str] = None,
        limit: int = 15,
        series_names: Optional[Iterable[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Check NextUp / latest unwatched episodes for tracked series."""
        if not self.is_configured():
            return []
        uid = await self._resolve_owner_user_id(user_id)
        if not uid:
            return []
        cnt = max(1, min(50, int(limit or 15)))
        wanted = {str(s).strip().lower() for s in (series_names or []) if str(s).strip()}

        raw_items: List[Dict[str, Any]] = []
        try:
            next_up = await self._request_json(
                "GET",
                "/Shows/NextUp",
                params={"UserId": uid, "Limit": cnt, "Fields": "Genres,OfficialRating,RunTimeTicks"},
            )
            if isinstance(next_up, dict) and isinstance(next_up.get("Items"), list):
                raw_items.extend(next_up["Items"])
        except Exception as exc:
            logger.debug("Jellyfin /Shows/NextUp failed: %s", exc)

        if not raw_items:
            try:
                latest = await self._request_json(
                    "GET",
                    f"/Users/{quote(uid)}/Items/Latest",
                    params={"IncludeItemTypes": "Episode", "IsPlayed": "false", "Limit": cnt},
                )
                if isinstance(latest, list):
                    raw_items.extend(latest)
            except Exception as exc:
                logger.debug("Jellyfin /Items/Latest failed: %s", exc)

        seen: Set[str] = set()
        results: List[Dict[str, Any]] = []
        for it in raw_items:
            if not isinstance(it, dict):
                continue
            iid = str(it.get("Id") or "")
            if not iid or iid in seen:
                continue
            seen.add(iid)
            s_name = str(it.get("SeriesName") or "").strip()
            if wanted and s_name.lower() not in wanted:
                continue
            ud = it.get("UserData") or {}
            if ud.get("Played") is True:
                continue
            results.append(
                {
                    "id": iid,
                    "series_name": s_name,
                    "episode_title": it.get("Name"),
                    "season": it.get("ParentIndexNumber"),
                    "episode": it.get("IndexNumber"),
                    "is_18_plus": _detect_is_18_plus(it),
                    "poster_url": f"{self.base_url}/Items/{quote(iid)}/Images/Primary" if iid else None,
                }
            )
            if len(results) >= cnt:
                break
        return results


__all__ = [
    "JellyfinClient",
    "JellyfinError",
    "JellyfinSession",
    "normalize_lang_code",
]
