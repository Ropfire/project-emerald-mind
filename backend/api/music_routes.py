"""FastAPI router for the MAS room music player (Navidrome & SubWave)."""
from __future__ import annotations

from typing import Any, Callable, Dict, Optional

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from backend.music.service import RoomMusicService, get_room_music_service


class PlayMusicRequest(BaseModel):
    source: str = Field(..., description="'navidrome' or 'subwave'")
    track_id: str = ""
    query: str = ""
    moods: str = ""
    energy: str = ""
    genre: str = ""
    title: str = ""
    artist: str = ""
    volume: Optional[int] = Field(default=None, ge=0, le=100)


class VolumeRequest(BaseModel):
    volume: int = Field(..., ge=0, le=100)


def room_music_router(
    *,
    service_provider: Optional[Callable[[], RoomMusicService]] = None,
) -> APIRouter:
    router = APIRouter(tags=["music"])
    _get_svc = service_provider or get_room_music_service

    @router.get("/api/music/status")
    async def music_status() -> Dict[str, Any]:
        return _get_svc().get_state()

    @router.post("/api/music/play")
    async def music_play(req: PlayMusicRequest) -> Dict[str, Any]:
        svc = _get_svc()
        src = str(req.source or "").strip().lower()
        track_id = str(req.track_id or "").strip()
        title = str(req.title or "").strip()
        artist = str(req.artist or "").strip()

        if src == "navidrome" and not track_id and (req.query.strip() or req.moods.strip() or req.genre.strip() or req.energy.strip()):
            res = await svc.search_library(
                req.query.strip(),
                moods=req.moods.strip(),
                energy=req.energy.strip(),
                genre=req.genre.strip(),
                limit=10,
            )
            hits = res.get("tracks") or []
            if not hits:
                raise HTTPException(status_code=404, detail=f"No tracks found for '{req.query.strip() or req.genre or req.moods}'")
            first = hits[0]
            track_id = str(first.get("id") or first.get("track_id") or "").strip()
            title = title or str(first.get("title") or first.get("name") or track_id)
            artist = artist or str(first.get("artist") or "")
        elif src == "subwave" and not title:
            np_info = await svc.get_subwave_now_playing()
            title = np_info["title"]
            artist = np_info["artist"]

        try:
            return svc.play(source=src, track_id=track_id, title=title, artist=artist, volume=req.volume)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/music/pause")
    async def music_pause() -> Dict[str, Any]:
        return _get_svc().pause()

    @router.post("/api/music/resume")
    async def music_resume() -> Dict[str, Any]:
        return _get_svc().resume()

    @router.post("/api/music/stop")
    async def music_stop() -> Dict[str, Any]:
        return _get_svc().stop()

    @router.post("/api/music/volume")
    async def music_volume(req: VolumeRequest) -> Dict[str, Any]:
        return _get_svc().set_volume(req.volume)

    @router.get("/api/music/search")
    async def music_search(
        q: str = Query("", max_length=120),
        moods: str = Query("", max_length=120),
        energy: str = Query("", max_length=16),
        genre: str = Query("", max_length=80),
        limit: int = Query(15, ge=1, le=30),
    ) -> Dict[str, Any]:
        if not any((q.strip(), moods.strip(), energy.strip(), genre.strip())):
            raise HTTPException(status_code=400, detail="Provide q, moods, energy, or genre")
        svc = _get_svc()
        try:
            data = await svc.search_library(q, moods=moods, energy=energy, genre=genre, limit=limit)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Music library search failed: {exc}") from exc
        return {"query": q, **data}

    async def _stream_proxy(request: Request, source: str, track_id: str, token: str) -> StreamingResponse:
        svc = _get_svc()
        if not svc.verify_stream_token(token, source, track_id):
            raise HTTPException(status_code=401, detail="Invalid or expired stream token")
        try:
            upstream_url = svc.upstream_stream_url(source, track_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        req_headers = svc.homelab_headers()
        if request.headers.get("range"):
            req_headers["Range"] = request.headers["range"]

        client = httpx.AsyncClient(timeout=httpx.Timeout(connect=10.0, read=None, write=10.0, pool=10.0), follow_redirects=True)
        try:
            up_req = client.build_request("GET", upstream_url, headers=req_headers)
            upstream = await client.send(up_req, stream=True)
        except Exception as exc:
            await client.aclose()
            raise HTTPException(status_code=502, detail=f"Stream upstream error: {exc}") from exc

        if upstream.status_code >= 400:
            code = upstream.status_code
            await upstream.aclose()
            await client.aclose()
            raise HTTPException(status_code=code, detail=f"Upstream returned HTTP {code}")

        resp_headers = {"Cache-Control": "no-cache, no-store, must-revalidate"}
        for hdr in ("content-length", "content-range", "accept-ranges"):
            if hdr in upstream.headers:
                val = upstream.headers[hdr]
                try:
                    val.encode("latin-1")
                    resp_headers[hdr] = val
                except UnicodeEncodeError:
                    pass
        media_type = upstream.headers.get("content-type") or "audio/mpeg"

        async def _iter_chunks():
            try:
                async for chunk in upstream.aiter_bytes(chunk_size=16384):
                    yield chunk
            finally:
                await upstream.aclose()
                await client.aclose()

        return StreamingResponse(
            _iter_chunks(),
            status_code=upstream.status_code,
            media_type=media_type,
            headers=resp_headers,
        )

    @router.get("/api/music/stream/subwave")
    async def stream_subwave(request: Request, t: str = Query(...)) -> StreamingResponse:
        return await _stream_proxy(request, "subwave", "live", t)

    @router.get("/api/music/stream/navidrome/{track_id}")
    async def stream_navidrome(track_id: str, request: Request, t: str = Query(...)) -> StreamingResponse:
        return await _stream_proxy(request, "navidrome", track_id, t)

    return router
