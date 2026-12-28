"""In-memory room music player service (Navidrome + SubWave via homelab-mcp)."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import httpx

_STREAM_TTL_SECONDS = 7200
_VALID_SOURCES = frozenset({"navidrome", "subwave"})

_MOOD_ALIASES: Dict[str, str] = {
    "calm": "calm",
    "спокойн": "calm",
    "тих": "calm",
    "уют": "calm",
    "чилл": "calm",
    "chill": "calm",
    "расслаб": "calm",
    "soft": "calm",
    "melancholic": "melancholic",
    "груст": "melancholic",
    "печал": "melancholic",
    "меланхол": "melancholic",
    "sad": "melancholic",
    "energetic": "energetic",
    "энергич": "energetic",
    "бодр": "energetic",
    "весел": "energetic",
    "driving": "driving",
    "драйв": "driving",
    "reflective": "reflective",
    "задум": "reflective",
    "философ": "reflective",
    "romantic": "romantic",
    "романт": "romantic",
    "нежн": "romantic",
    "love": "romantic",
    "night": "night",
    "ноч": "night",
    "evening": "evening",
    "вечер": "evening",
    "morning": "morning",
    "утр": "morning",
    "focus": "focus",
    "работ": "focus",
    "фокус": "focus",
    "концентр": "focus",
    "код": "focus",
    "atmospheric": "atmospheric",
    "атмосфер": "atmospheric",
    "ambient": "atmospheric",
    "rainy": "rainy",
    "дожд": "rainy",
    "sunny": "sunny",
    "солнеч": "sunny",
    "workout": "workout",
    "трен": "workout",
    "спорт": "workout",
    "celebratory": "celebratory",
    "праздн": "celebratory",
    "cultural": "cultural",
}

_GENRE_ALIASES: Dict[str, str] = {
    "jazz": "Jazz and Blues",
    "джаз": "Jazz and Blues",
    "blues": "Jazz and Blues",
    "блюз": "Jazz and Blues",
    "lofi": "Lo-Fi",
    "lo-fi": "Lo-Fi",
    "лоуфай": "Lo-Fi",
    "лоу-фай": "Lo-Fi",
    "rock": "Рок",
    "рок": "Рок",
    "metal": "Метал",
    "метал": "Метал",
    "soundtrack": "Soundtrack",
    "саундтрек": "Soundtrack",
    "ost": "Soundtrack",
    "pop": "Поп",
    "поп": "Поп",
    "electronic": "Electronic",
    "электрон": "Electronic",
    "hip-hop": "Хип-хоп",
    "хип-хоп": "Хип-хоп",
    "рэп": "Рэп",
    "rap": "Рэп",
    "folk": "Фолк",
    "фолк": "Фолк",
    "retro": "Ретро",
    "ретро": "Ретро",
}


def resolve_library_filters(
    query: str = "",
    moods: str = "",
    energy: str = "",
    genre: str = "",
) -> Dict[str, str]:
    """Infer SubWave mood/genre/energy tags from free-form Russian/English queries."""
    q_low = str(query or "").strip().lower()
    out_moods = str(moods or "").strip().lower()
    out_genre = str(genre or "").strip()
    out_energy = str(energy or "").strip().lower()
    out_q = str(query or "").strip()

    if not out_genre and q_low:
        for kw, canonical in _GENRE_ALIASES.items():
            if kw in q_low:
                out_genre = canonical
                if q_low.strip() == kw or len(q_low.split()) <= 2:
                    out_q = ""
                break

    if not out_moods and q_low:
        matched_moods: List[str] = []
        for kw, canonical in _MOOD_ALIASES.items():
            if kw in q_low and canonical not in matched_moods:
                matched_moods.append(canonical)
        if matched_moods:
            out_moods = ",".join(matched_moods[:2])
            # Keep literal text only if user asked a specific artist/title besides mood words
            if len(q_low.split()) <= 2:
                out_q = ""

    if not out_energy and q_low:
        if any(k in q_low for k in ("тихо", "медлен", "спокой", "low", "calm")):
            out_energy = "low"
        elif any(k in q_low for k in ("бодр", "быстр", "энергич", "драйв", "high", "energetic")):
            out_energy = "high"

    if out_energy not in ("low", "medium", "high"):
        out_energy = ""

    return {"q": out_q, "moods": out_moods, "energy": out_energy, "genre": out_genre}


def _sanitize_id(raw: Any, max_len: int = 128) -> str:
    return "".join(ch for ch in str(raw or "").strip() if ch.isalnum() or ch in ("-", "_", "."))[:max_len]


class RoomMusicService:
    """Tracks desired playback state for the PC room music player (mpv/ffplay)."""

    def __init__(self, *, signing_secret: Optional[str] = None) -> None:
        self._secret = (
            signing_secret
            or os.getenv("MONIKA_API_TOKEN", "").strip()
            or os.getenv("MONIKA_TELEMETRY_TOKEN", "").strip()
            or secrets.token_hex(24)
        ).encode("utf-8")
        self.status: str = "stopped"  # stopped | playing | paused
        self.source: str = ""  # navidrome | subwave | ""
        self.track_id: str = ""
        self.title: str = ""
        self.artist: str = ""
        self.volume: int = 55
        self.ducked: bool = False
        self.version: int = 0
        self.updated_at: float = time.time()

    @staticmethod
    def _homelab_url() -> str:
        return os.getenv("HOMELAB_MCP_URL", "http://homelab-mcp:8765").strip().rstrip("/")

    @staticmethod
    def _homelab_token() -> str:
        return os.getenv("HOMELAB_MCP_MEDIA_TOKEN", "").strip()

    def homelab_headers(self) -> Dict[str, str]:
        tok = self._homelab_token()
        return {"Authorization": f"Bearer {tok}"} if tok else {}

    def upstream_stream_url(self, source: str, track_id: str = "") -> str:
        base = self._homelab_url()
        if source == "subwave":
            return f"{base}/stream/subwave"
        tid = _sanitize_id(track_id)
        if not tid:
            raise ValueError("Invalid track_id")
        return f"{base}/stream/navidrome/{quote(tid, safe='')}"

    def sign_stream_token(self, source: str, track_id: str = "", *, ttl: int = _STREAM_TTL_SECONDS) -> str:
        exp = int(time.time()) + max(60, int(ttl))
        tid = _sanitize_id(track_id) if source == "navidrome" else "live"
        msg = f"{source}:{tid}:{exp}".encode("utf-8")
        sig = hmac.new(self._secret, msg, hashlib.sha256).hexdigest()[:32]
        return f"{exp}.{sig}"

    def verify_stream_token(self, token: str, source: str, track_id: str = "") -> bool:
        raw = str(token or "").strip()
        if "." not in raw or source not in _VALID_SOURCES:
            return False
        exp_str, sig = raw.split(".", 1)
        try:
            exp = int(exp_str)
        except ValueError:
            return False
        if exp < int(time.time()):
            return False
        tid = _sanitize_id(track_id) if source == "navidrome" else "live"
        msg = f"{source}:{tid}:{exp}".encode("utf-8")
        expected = hmac.new(self._secret, msg, hashlib.sha256).hexdigest()[:32]
        return hmac.compare_digest(sig, expected)

    def _stream_path(self) -> str:
        if self.status == "stopped" or self.source not in _VALID_SOURCES:
            return ""
        tok = self.sign_stream_token(self.source, self.track_id)
        if self.source == "subwave":
            return f"/api/music/stream/subwave?t={tok}"
        tid = _sanitize_id(self.track_id)
        if not tid:
            return ""
        return f"/api/music/stream/navidrome/{quote(tid, safe='')}?t={tok}"

    def get_state(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "playing": self.status == "playing",
            "paused": self.status == "paused",
            "source": self.source,
            "track_id": self.track_id,
            "title": self.title,
            "artist": self.artist,
            "volume": self.volume,
            "ducked": self.ducked,
            "version": self.version,
            "updated_at": self.updated_at,
        }

    def get_hint(self) -> Dict[str, Any]:
        st = self.get_state()
        st["stream_path"] = self._stream_path()
        return st

    def _bump(self) -> None:
        self.version += 1
        self.updated_at = time.time()

    def play(
        self,
        *,
        source: str,
        track_id: str = "",
        title: str = "",
        artist: str = "",
        volume: Optional[int] = None,
    ) -> Dict[str, Any]:
        src = str(source or "").strip().lower()
        if src not in _VALID_SOURCES:
            raise ValueError("source must be 'navidrome' or 'subwave'")
        tid = _sanitize_id(track_id) if src == "navidrome" else "live"
        if src == "navidrome" and not tid:
            raise ValueError("track_id is required for navidrome")
        self.source = src
        self.track_id = tid
        self.title = str(title or ("SubWave Radio" if src == "subwave" else tid)).strip()[:200]
        self.artist = str(artist or ("Live Stream" if src == "subwave" else "")).strip()[:200]
        if volume is not None:
            self.volume = max(0, min(100, int(volume)))
        self.status = "playing"
        self._bump()
        return self.get_state()

    def pause(self) -> Dict[str, Any]:
        if self.status == "playing":
            self.status = "paused"
            self._bump()
        return self.get_state()

    def resume(self) -> Dict[str, Any]:
        if self.status == "paused" and self.source in _VALID_SOURCES:
            self.status = "playing"
            self._bump()
        return self.get_state()

    def stop(self) -> Dict[str, Any]:
        if self.status != "stopped" or self.source:
            self.status = "stopped"
            self.source = ""
            self.track_id = ""
            self.title = ""
            self.artist = ""
            self._bump()
        return self.get_state()

    def set_volume(self, volume: int) -> Dict[str, Any]:
        clamped = max(0, min(100, int(volume)))
        if clamped != self.volume:
            self.volume = clamped
            self._bump()
        return self.get_state()

    def set_ducked(self, ducked: bool) -> None:
        self.ducked = bool(ducked)

    async def _call_homelab_tool(self, service: str, tool: str, arguments: Dict[str, Any]) -> Any:
        url = f"{self._homelab_url()}/mcp/{service}"
        headers = {**self.homelab_headers(), "Content-Type": "application/json"}
        payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(url, json=payload, headers=headers)
            resp.raise_for_status()
            body = resp.json()
        result = body.get("result") or {}
        content = result.get("content") or []
        text = content[0].get("text", "") if content and isinstance(content[0], dict) else ""
        if result.get("isError"):
            raise RuntimeError(text or f"{service}.{tool} failed")
        try:
            return json.loads(text) if text else {}
        except json.JSONDecodeError:
            return {"raw": text}

    async def search_navidrome(self, query: str, limit: int = 15) -> List[Dict[str, Any]]:
        clean_q = str(query or "").strip()[:120]
        if not clean_q:
            return []
        data = await self._call_homelab_tool("navidrome", "navidrome_search", {"query": clean_q, "limit": max(1, min(25, int(limit)))})
        if isinstance(data, dict):
            for key in ("songs", "tracks", "results"):
                val = data.get(key)
                if isinstance(val, list):
                    return [t for t in val if isinstance(t, dict)]
        return []

    async def search_library(
        self,
        query: str = "",
        *,
        moods: str = "",
        energy: str = "",
        genre: str = "",
        limit: int = 15,
    ) -> Dict[str, Any]:
        """Smart search backed by SubWave's tagged/embedded 2,500+ library, with Navidrome fallback."""
        safe_limit = max(1, min(30, int(limit or 15)))
        filters = resolve_library_filters(query=query, moods=moods, energy=energy, genre=genre)

        # 1. Primary: SubWave tagged library (moods, energy, genre, query)
        if any(filters.values()):
            try:
                args: Dict[str, Any] = {"limit": safe_limit}
                if filters["q"]:
                    args["query"] = filters["q"]
                if filters["moods"]:
                    args["moods"] = filters["moods"]
                if filters["energy"]:
                    args["energy"] = filters["energy"]
                if filters["genre"]:
                    args["genre"] = filters["genre"]
                data = await self._call_homelab_tool("subwave", "subwave_browse_library", args)
                tracks = data.get("tracks") if isinstance(data, dict) else []
                if isinstance(tracks, list) and tracks:
                    return {
                        "source": "subwave_library",
                        "total": int(data.get("total", len(tracks)) or len(tracks)),
                        "filters": filters,
                        "tracks": tracks,
                    }
            except Exception:
                pass

        # 2. Fallback: raw Navidrome Subsonic search
        fallback_q = str(query or genre or moods or "").strip()
        if fallback_q:
            tracks = await self.search_navidrome(fallback_q, limit=safe_limit)
            return {
                "source": "navidrome",
                "total": len(tracks),
                "filters": filters,
                "tracks": tracks,
            }
        return {"source": "subwave_library", "total": 0, "filters": filters, "tracks": []}

    async def get_subwave_now_playing(self) -> Dict[str, str]:
        try:
            data = await self._call_homelab_tool("subwave", "subwave_status", {})
            np_obj = data.get("now_playing") if isinstance(data, dict) else None
            if isinstance(np_obj, dict):
                return {
                    "title": str(np_obj.get("title") or "SubWave Radio").strip(),
                    "artist": str(np_obj.get("artist") or "Live Stream").strip(),
                }
        except Exception:
            pass
        return {"title": "SubWave Radio", "artist": "Live Stream"}


_SINGLETON: Optional[RoomMusicService] = None


def get_room_music_service() -> RoomMusicService:
    global _SINGLETON
    if _SINGLETON is None:
        _SINGLETON = RoomMusicService()
    return _SINGLETON
