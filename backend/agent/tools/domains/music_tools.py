"""Room music playback and tagged SubWave/Navidrome library search domain toolset."""
from __future__ import annotations

import random
from typing import Any, Dict, List, Literal, Optional

from pydantic import Field

from backend.agent.tools.base import (
    BaseToolset,
    ToolArgsBase,
    ToolDeps,
    ToolError,
    ToolSpec,
    parse_int,
)


class RoomMusicPlayArgs(ToolArgsBase):
    source: Literal["navidrome", "subwave"] = Field(
        description="Источник: 'navidrome' (трек из библиотеки) или 'subwave' (живой эфир радио)"
    )
    query: Optional[str] = Field(default=None, description="Поисковый запрос (название, артист, жанр или настроение на русском/английском)")
    moods: Optional[str] = Field(
        default=None,
        description="Настроения через запятую: calm, melancholic, energetic, driving, reflective, romantic, night, evening, morning, focus, atmospheric, rainy, sunny, workout, celebratory",
    )
    energy: Optional[Literal["low", "medium", "high"]] = Field(default=None, description="Уровень энергии трека")
    genre: Optional[str] = Field(default=None, description="Жанр (например: 'Jazz and Blues', 'Lo-Fi', 'Soundtrack', 'Рок', 'Метал', 'Electronic', 'Поп')")
    track_id: Optional[str] = Field(default=None, description="Точный ID трека (опционально)")
    title: Optional[str] = Field(default=None, description="Название трека (опционально)")
    artist: Optional[str] = Field(default=None, description="Исполнитель (опционально)")
    volume: Optional[int] = Field(default=None, ge=0, le=100, description="Громкость 0-100 (опционально)")


class RoomMusicSearchArgs(ToolArgsBase):
    query: Optional[str] = Field(default=None, description="Текст запроса (артист, название или описание настроения)")
    moods: Optional[str] = Field(default=None, description="Настроения через запятую: calm, melancholic, energetic, driving, reflective, romantic, night, focus, atmospheric, rainy, workout")
    energy: Optional[Literal["low", "medium", "high"]] = None
    genre: Optional[str] = Field(default=None, description="Жанр (например 'Jazz and Blues', 'Lo-Fi', 'Рок', 'Soundtrack')")
    limit: int = Field(default=10, ge=1, le=20)


class RoomMusicPauseArgs(ToolArgsBase):
    resume: bool = Field(default=False, description="true - возобновить, false - пауза (по умолчанию false)")


class RoomMusicStopArgs(ToolArgsBase):
    pass


class RoomMusicVolumeArgs(ToolArgsBase):
    volume: int = Field(ge=0, le=100)


async def _handle_music_search(args: Dict[str, Any], _ctx: Any, _deps: ToolDeps) -> Dict[str, Any]:
    from backend.music import get_room_music_service

    svc = get_room_music_service()
    return await svc.search_library(
        str(args.get("query") or "").strip(),
        moods=str(args.get("moods") or "").strip(),
        energy=str(args.get("energy") or "").strip(),
        genre=str(args.get("genre") or "").strip(),
        limit=max(1, min(20, parse_int(args, "limit", 10))),
    )


async def _handle_music_play(args: Dict[str, Any], _ctx: Any, _deps: ToolDeps) -> Dict[str, Any]:
    from backend.music import get_room_music_service

    svc = get_room_music_service()
    src = str(args.get("source") or "").strip().lower()
    track_id = str(args.get("track_id") or "").strip()
    query = str(args.get("query") or "").strip()
    moods = str(args.get("moods") or "").strip()
    energy = str(args.get("energy") or "").strip()
    genre = str(args.get("genre") or "").strip()
    title = str(args.get("title") or "").strip()
    artist = str(args.get("artist") or "").strip()
    volume = args.get("volume")
    alternatives: List[Dict[str, Any]] = []

    if src == "navidrome" and not track_id and (query or moods or genre or energy):
        found = await svc.search_library(query, moods=moods, energy=energy, genre=genre, limit=12)
        hits = found.get("tracks") or []
        if not hits:
            raise ToolError(f"В библиотеке ничего не найдено ({query or genre or moods or energy})")
        pool = hits[:8] if (moods or genre or energy or len(query.split()) <= 2) else hits[:2]
        picked = random.choice(pool)
        track_id = str(picked.get("id") or picked.get("track_id") or "").strip()
        title = title or str(picked.get("title") or picked.get("name") or track_id)
        artist = artist or str(picked.get("artist") or "")
        alternatives = [
            {
                "id": h.get("id"),
                "title": h.get("title"),
                "artist": h.get("artist"),
                "genre": h.get("genre"),
                "moods": h.get("moods") or [],
                "energy": h.get("energy"),
            }
            for h in hits[:5]
            if h.get("id") != track_id
        ]
    elif src == "subwave" and not title:
        np_info = await svc.get_subwave_now_playing()
        title = np_info["title"]
        artist = np_info["artist"]

    try:
        st = svc.play(
            source=src,
            track_id=track_id,
            title=title,
            artist=artist,
            volume=int(volume) if volume is not None else None,
        )
    except ValueError as exc:
        raise ToolError(str(exc)) from exc

    out: Dict[str, Any] = {
        "ok": True,
        "hint": "Добавь [action:music:stop] в ответ, чтобы выключить встроенное пианино MAS.",
        **st,
    }
    if alternatives:
        out["alternatives"] = alternatives
    return out


async def _handle_music_pause(args: Dict[str, Any], _ctx: Any, _deps: ToolDeps) -> Dict[str, Any]:
    from backend.music import get_room_music_service

    svc = get_room_music_service()
    return svc.resume() if bool(args.get("resume")) else svc.pause()


async def _handle_music_stop(_args: Dict[str, Any], _ctx: Any, _deps: ToolDeps) -> Dict[str, Any]:
    from backend.music import get_room_music_service

    return get_room_music_service().stop()


async def _handle_music_volume(args: Dict[str, Any], _ctx: Any, _deps: ToolDeps) -> Dict[str, Any]:
    from backend.music import get_room_music_service

    return get_room_music_service().set_volume(parse_int(args, "volume", 55))


class MusicToolset(BaseToolset):
    domain = "music"

    def build_specs(self) -> List[ToolSpec]:
        return [
            ToolSpec(
                "room_music_play",
                self.domain,
                "Включить музыку из размеченной библиотеки (2500+ треков SubWave/Navidrome по настроению, жанру, энергии, запросу или track_id) или живой эфир радио SubWave прямо в комнате на ПК игрока. Добавляй [action:music:stop], чтобы выключить встроенное пианино MAS.",
                _handle_music_play,
                RoomMusicPlayArgs,
                read_only=False,
                mutating=True,
                group="core",
            ),
            ToolSpec(
                "room_music_search",
                self.domain,
                "Умный поиск по размеченной библиотеке SubWave/Navidrome (2500+ треков с тегами moods, energy, genre) - помогает подобрать трек по атмосфере, прежде чем включить его через room_music_play.",
                _handle_music_search,
                RoomMusicSearchArgs,
                group="core",
            ),
            ToolSpec(
                "room_music_pause",
                self.domain,
                "Поставить на паузу или возобновить музыку в комнате (Navidrome / SubWave).",
                _handle_music_pause,
                RoomMusicPauseArgs,
                read_only=False,
                mutating=True,
                group="core",
            ),
            ToolSpec(
                "room_music_stop",
                self.domain,
                "Остановить внешний плеер музыки в комнате (Navidrome / SubWave).",
                _handle_music_stop,
                RoomMusicStopArgs,
                read_only=False,
                mutating=True,
                group="core",
            ),
            ToolSpec(
                "room_music_volume",
                self.domain,
                "Изменить громкость внешнего плеера музыки в комнате (0-100).",
                _handle_music_volume,
                RoomMusicVolumeArgs,
                read_only=False,
                mutating=True,
                group="core",
            ),
        ]
