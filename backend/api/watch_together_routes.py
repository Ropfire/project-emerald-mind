"""FastAPI routes for Watch-Together (`/api/watch/*`) protected by `MONIKA_API_TOKEN`."""
from __future__ import annotations

import json
import logging
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field

from backend.api.deps import api_credentials_valid
from backend.watch_together.service import WatchConflictError
from backend.watch_together.url_safety import sanitize_media_url

logger = logging.getLogger("monika.api.watch_together")


class WatchStartRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    title: str = Field(..., min_length=1, max_length=240)
    media_key: Optional[str] = Field(default=None, max_length=160)
    media_type: str = Field(default="video", max_length=32)
    source: str = Field(default="dashboard", max_length=32)
    genre: str = Field(default="", max_length=160)
    preset: Optional[str] = Field(default=None, max_length=32)
    mood: Optional[str] = Field(default=None, max_length=48)
    duration_seconds: float = Field(default=0.0, ge=0.0)
    position_seconds: float = Field(default=0.0, ge=0.0)
    audio_language: str = Field(default="ru", max_length=16)
    subtitles_srt: Optional[str] = None
    is_season_finale: bool = False
    is_18_plus: bool = False
    series_key: Optional[str] = Field(default=None, max_length=120)
    series_title: Optional[str] = Field(default=None, max_length=200)
    season_number: Optional[int] = None
    episode_number: Optional[int] = None
    poster_url: Optional[str] = Field(default=None, max_length=500)
    stream_url: Optional[str] = Field(default=None, max_length=1000)
    playback_owner_client: Optional[str] = Field(default=None, max_length=32)
    audio_output_target: str = Field(default="mas", max_length=32)
    conflict_policy: str = Field(default="replace", max_length=24)
    background_plan: bool = False


class WatchPositionRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    position_seconds: Optional[float] = Field(default=None, ge=0.0)
    is_paused: Optional[bool] = None
    subtitles_srt: Optional[str] = None
    visual_context: Optional[str] = Field(default=None, max_length=1000)


class WatchDiscussRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    user_message: Optional[str] = Field(default=None, max_length=1500)
    current_time_sec: Optional[float] = Field(default=None, ge=0.0)
    visual_context: Optional[str] = Field(default=None, max_length=1000)


class WatchQuietRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    minutes: float = Field(default=10.0, ge=0.0, le=120.0)


class WatchLookAwayRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    enabled: bool = True


class WatchSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    preset: Optional[str] = Field(default=None, max_length=32)
    mood: Optional[str] = Field(default=None, max_length=48)
    auto_pause_on_dialogue: Optional[bool] = None
    ambilight_enabled: Optional[bool] = None


class WatchFinishRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    user_rating: Optional[float] = Field(default=None, ge=0.0, le=10.0)
    monika_rating: Optional[float] = Field(default=None, ge=0.0, le=10.0)
    summary: str = Field(default="", max_length=2000)
    theories: Optional[List[Dict[str, Any]]] = None
    recommended_by: str = Field(default="player", max_length=64)
    tease_note: Optional[str] = Field(default=None, max_length=300)
    explicit_remember: bool = False
    watched_seconds: Optional[float] = Field(default=None, ge=0.0)
    duration_seconds: Optional[float] = Field(default=None, ge=0.0)


class WatchUtteranceRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    utterance: str = Field(..., min_length=1, max_length=1500)
    explicit_remember: bool = False


class WatchlistCreateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    title: str = Field(..., min_length=1, max_length=240)
    media_key: Optional[str] = Field(default=None, max_length=160)
    media_type: str = Field(default="movie", max_length=32)
    source_hint: str = Field(default="manual", max_length=48)
    recommended_by: str = Field(default="player", max_length=64)
    priority: int = Field(default=0, ge=0, le=100)
    notes: str = Field(default="", max_length=500)
    poster_url: Optional[str] = Field(default=None, max_length=500)
    is_18_plus: bool = False


class WatchlistStatusRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    status: str = Field(..., max_length=24)


class SeriesTheoryRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    series_title: str = Field(default="", max_length=200)
    theory_text: str = Field(..., min_length=1, max_length=600)
    episode: Optional[str] = Field(default=None, max_length=48)
    status: str = Field(default="open", max_length=24)
    evidence: str = Field(default="", max_length=500)
    theory_id: Optional[str] = Field(default=None, max_length=32)


class JellyfinPauseRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    session_id: Optional[str] = Field(default=None, max_length=120)
    paused: bool = True


class WatchRemarkAckRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    remark_id: str = Field(..., min_length=1, max_length=64)
    client_id: str = Field(default="mas", max_length=32)
    played: bool = True


class WatchSpeechStateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    speaking: bool
    client_id: str = Field(default="mas", max_length=32)


class WatchDetachRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    client_id: str = Field(default="mas", max_length=32)
    finish_session: bool = False


class WatchMpvCommandRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    command: str = Field(..., max_length=16)


class ChannelArbitrationRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    channel: str = Field(..., max_length=32)
    watch_together_active: Optional[bool] = None
    voice_call_active: Optional[bool] = None
    mas_last_active_ago_s: Optional[float] = Field(default=None, ge=0.0)


async def _require_api_auth(request: Request) -> None:
    auth = request.headers.get("authorization")
    cookie_tok = request.cookies.get("monika_api_token")
    if not api_credentials_valid(auth, cookie_tok):
        raise HTTPException(status_code=401, detail="Unauthorized")


def watch_together_router(
    service_provider: Optional[Callable[[], Any]] = None,
) -> APIRouter:
    """Build `/api/watch/*` router protected by `MONIKA_API_TOKEN`."""
    router = APIRouter(
        prefix="/api/watch",
        tags=["watch_together"],
        dependencies=[Depends(_require_api_auth)],
    )

    def _get_service():
        svc = service_provider() if callable(service_provider) else service_provider
        if svc is None:
            raise HTTPException(status_code=503, detail="WatchTogetherService unavailable")
        return svc

    @router.get("/status")
    async def watch_status() -> Dict[str, Any]:
        svc = _get_service()
        return {"status": "ok", **svc.get_state()}

    @router.post("/start")
    async def watch_start(req: WatchStartRequest) -> Dict[str, Any]:
        svc = _get_service()
        allowed_bases = [str(getattr(getattr(svc, "jellyfin", None), "base_url", "") or "")]
        payload = req.model_dump()
        try:
            if payload.get("stream_url"):
                payload["stream_url"] = sanitize_media_url(
                    payload["stream_url"],
                    allowed_private_base_urls=allowed_bases,
                    raise_on_invalid=True,
                )
            if payload.get("poster_url"):
                payload["poster_url"] = sanitize_media_url(
                    payload["poster_url"],
                    allowed_private_base_urls=allowed_bases,
                    raise_on_invalid=True,
                )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        try:
            return await svc.start_session(**payload)
        except WatchConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/position")
    async def watch_position(req: WatchPositionRequest) -> Dict[str, Any]:
        svc = _get_service()
        return await svc.update_position(
            req.position_seconds,
            is_paused=req.is_paused,
            subtitles_srt=req.subtitles_srt,
            visual_context=req.visual_context,
        )

    @router.post("/discuss")
    async def watch_discuss(req: WatchDiscussRequest) -> Dict[str, Any]:
        svc = _get_service()
        return await svc.discuss_now(
            user_message=req.user_message,
            current_time_sec=req.current_time_sec,
            visual_context=req.visual_context,
        )

    @router.post("/quiet")
    async def watch_quiet(req: WatchQuietRequest) -> Dict[str, Any]:
        svc = _get_service()
        return {"status": "ok", **svc.mute_for(req.minutes)}

    @router.post("/look-away")
    async def watch_look_away(req: WatchLookAwayRequest) -> Dict[str, Any]:
        svc = _get_service()
        return {"status": "ok", **svc.set_look_away(req.enabled)}

    @router.post("/settings")
    async def watch_settings(req: WatchSettingsRequest) -> Dict[str, Any]:
        svc = _get_service()
        try:
            state = svc.update_settings(
                preset=req.preset,
                mood=req.mood,
                auto_pause_on_dialogue=req.auto_pause_on_dialogue,
                ambilight_enabled=req.ambilight_enabled,
            )
            return {"status": "ok", **state}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/finish")
    async def watch_finish(req: WatchFinishRequest) -> Dict[str, Any]:
        svc = _get_service()
        return await svc.finish_session(**req.model_dump())

    @router.post("/detach")
    async def watch_detach(req: WatchDetachRequest) -> Dict[str, Any]:
        svc = _get_service()
        return {"status": "ok", **svc.detach_client(req.client_id, finish_session_flag=req.finish_session)}

    @router.post("/remark-ack")
    async def watch_remark_ack(req: WatchRemarkAckRequest) -> Dict[str, Any]:
        svc = _get_service()
        return {"status": "ok", **svc.acknowledge_remark(req.remark_id, client_id=req.client_id, played=req.played)}

    @router.post("/speech-state")
    async def watch_speech_state(req: WatchSpeechStateRequest) -> Dict[str, Any]:
        svc = _get_service()
        return {"status": "ok", **svc.set_speech_state(req.speaking, client_id=req.client_id)}

    @router.get("/remarks/{remark_id}/audio.wav")
    async def watch_remark_audio(remark_id: str) -> Response:
        svc = _get_service()
        wav = svc.get_remark_audio(remark_id)
        if not wav:
            if hasattr(svc, "is_remark_tts_pending") and svc.is_remark_tts_pending(remark_id):
                from fastapi.responses import JSONResponse

                return JSONResponse(
                    content={"status": "pending", "remark_id": remark_id},
                    status_code=202,
                    headers={"Cache-Control": "no-store"},
                )
            raise HTTPException(status_code=404, detail="Remark audio not found or redacted")
        return Response(content=wav, media_type="audio/wav", headers={"Cache-Control": "no-store"})

    @router.post("/mpv/command")
    async def watch_mpv_command(req: WatchMpvCommandRequest) -> Dict[str, Any]:
        svc = _get_service()
        try:
            return {"status": "ok", **svc.issue_mpv_playback_command(req.command)}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/utterance")
    async def watch_utterance(req: WatchUtteranceRequest) -> Dict[str, Any]:
        svc = _get_service()
        res = await svc.shared_store.process_watch_utterance(
            req.utterance,
            explicit_remember=req.explicit_remember,
        )
        return {"status": "ok", **res}

    @router.get("/shelf")
    async def watch_shelf(limit: int = Query(default=40, ge=1, le=200)) -> Dict[str, Any]:
        svc = _get_service()
        shelf = await svc.shared_store.get_shelf(privacy_state=svc.privacy_state, limit=limit)
        return {"status": "ok", **shelf}

    @router.get("/watchlist")
    async def get_watchlist(
        status: Optional[str] = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> Dict[str, Any]:
        svc = _get_service()
        items = await svc.shared_store.list_watchlist(
            status=status,
            limit=limit,
            privacy_state=svc.privacy_state,
        )
        return {"status": "ok", "items": items}

    @router.post("/watchlist")
    async def add_watchlist_item(req: WatchlistCreateRequest) -> Dict[str, Any]:
        svc = _get_service()
        try:
            item = await svc.shared_store.add_to_watchlist(**req.model_dump())
            return {"status": "ok", "item": item}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.patch("/watchlist/{item_id}")
    async def update_watchlist_item(item_id: str, req: WatchlistStatusRequest) -> Dict[str, Any]:
        svc = _get_service()
        try:
            item = await svc.shared_store.update_watchlist_status(item_id, req.status)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if item is None:
            raise HTTPException(status_code=404, detail="Watchlist item not found")
        return {"status": "ok", "item": item}

    @router.get("/series/{series_key}")
    async def get_series(series_key: str) -> Dict[str, Any]:
        svc = _get_service()
        card = await svc.shared_store.get_series_card(series_key, privacy_state=svc.privacy_state)
        if card is None:
            raise HTTPException(status_code=404, detail="Series card not found")
        return {"status": "ok", "series": card}

    @router.post("/series/{series_key}/theories")
    async def upsert_series_theory(series_key: str, req: SeriesTheoryRequest) -> Dict[str, Any]:
        svc = _get_service()
        card = await svc.shared_store.add_or_update_theory(
            series_key=series_key,
            series_title=req.series_title or series_key,
            theory_text=req.theory_text,
            episode=req.episode,
            status=req.status,
            evidence=req.evidence,
            theory_id=req.theory_id,
        )
        return {"status": "ok", "series": card}

    @router.get("/jellyfin/session")
    async def jellyfin_poll_session() -> Dict[str, Any]:
        """Read-only poll of current Jellyfin playback session (no state mutation on GET)."""
        svc = _get_service()
        sess = await svc.jellyfin.poll_active_session()
        if sess is None:
            return {"status": "ok", "active": False, "session": None}
        return {"status": "ok", "active": True, "session": sess.to_dict()}

    @router.post("/jellyfin/attach")
    async def jellyfin_attach_session() -> Dict[str, Any]:
        svc = _get_service()
        sess = await svc.jellyfin.poll_active_session()
        if sess is None:
            return {"status": "ok", "active": False, "session": None, "attached": None}
        attached = await svc.start_from_jellyfin_session(sess)
        return {"status": "ok", "active": True, "session": sess.to_dict(), "attached": attached}

    @router.get("/jellyfin/unwatched")
    async def jellyfin_unwatched(limit: int = Query(default=20, ge=1, le=50)) -> Dict[str, Any]:
        svc = _get_service()
        items = await svc.jellyfin.list_unwatched(limit=limit)
        new_eps = await svc.jellyfin.check_new_episodes(limit=limit)
        return {"status": "ok", "unwatched": items, "new_episodes": new_eps}

    @router.post("/jellyfin/pause")
    async def jellyfin_pause(req: JellyfinPauseRequest) -> Dict[str, Any]:
        svc = _get_service()
        sid = req.session_id or (svc.active_session.jellyfin_session_id if svc.active_session else None)
        if not sid:
            raise HTTPException(status_code=400, detail="No Jellyfin session_id available")
        ok = await (svc.jellyfin.pause(sid) if req.paused else svc.jellyfin.unpause(sid))
        if ok and svc.active_session is not None and svc.active_session.jellyfin_session_id == sid:
            svc.active_session.is_paused = bool(req.paused)
        return {"status": "ok" if ok else "failed", "paused": bool(req.paused), "session_id": sid}

    @router.post("/channel-arbitration")
    async def channel_arbitration(req: ChannelArbitrationRequest) -> Dict[str, Any]:
        svc = _get_service()
        res = svc.can_channel_speak(
            req.channel,
            watch_together_active=req.watch_together_active,
            voice_call_active=req.voice_call_active,
            mas_last_active_ago_s=req.mas_last_active_ago_s,
        )
        return {"status": "ok", **res}

    return router


async def _handle_watch_websocket(ws: WebSocket, service_provider: Optional[Callable[[], Any]]) -> None:
    from backend.security.action_log import log_action

    if not api_credentials_valid(
        ws.headers.get("authorization"),
        ws.cookies.get("monika_api_token"),
        ws.query_params.get("token"),
    ):
        log_action("ws", "ws.watch.denied", status="denied", actor="unknown")
        await ws.close(code=1008)
        return

    svc = service_provider() if callable(service_provider) else service_provider
    if svc is None:
        await ws.close(code=1013)
        return

    await ws.accept()
    svc.ws_hub.register(ws)
    try:
        await ws.send_text(json.dumps({"event": "watch_together.state", "state": svc.get_state()}, ensure_ascii=False))
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            if not isinstance(msg, dict):
                continue
            mtype = str(msg.get("type") or "").strip().lower()
            if mtype == "ping":
                await ws.send_text(json.dumps({"event": "pong"}))
            elif mtype == "remark_ack":
                svc.acknowledge_remark(
                    str(msg.get("remark_id") or ""),
                    client_id=str(msg.get("client_id") or "ws_client"),
                    played=bool(msg.get("played", True)),
                )
            elif mtype == "speech_state":
                svc.set_speech_state(bool(msg.get("speaking")), client_id=str(msg.get("client_id") or "ws_client"))
            elif mtype == "detach":
                svc.detach_client(
                    str(msg.get("client_id") or "ws_client"),
                    finish_session_flag=bool(msg.get("finish_session", False)),
                )
            elif mtype == "position" and msg.get("position_seconds") is not None:
                res = await svc.update_position(
                    float(msg["position_seconds"]),
                    is_paused=msg.get("is_paused"),
                )
                await ws.send_text(json.dumps({"event": "watch_together.position_ack", **res}, ensure_ascii=False))
    except WebSocketDisconnect:
        pass
    finally:
        svc.ws_hub.unregister(ws)


def watch_together_ws_router(
    service_provider: Optional[Callable[[], Any]] = None,
) -> APIRouter:
    """Build `/ws/watch` WebSocket router protected by `MONIKA_API_TOKEN`."""
    ws_router = APIRouter(tags=["watch_together_ws"])

    @ws_router.websocket("/ws/watch")
    async def watch_ws_endpoint(ws: WebSocket) -> None:
        await _handle_watch_websocket(ws, service_provider)

    return ws_router


__all__ = [
    "ChannelArbitrationRequest",
    "JellyfinPauseRequest",
    "SeriesTheoryRequest",
    "WatchDetachRequest",
    "WatchDiscussRequest",
    "WatchFinishRequest",
    "WatchLookAwayRequest",
    "WatchMpvCommandRequest",
    "WatchPositionRequest",
    "WatchQuietRequest",
    "WatchRemarkAckRequest",
    "WatchSettingsRequest",
    "WatchSpeechStateRequest",
    "WatchStartRequest",
    "WatchUtteranceRequest",
    "WatchlistCreateRequest",
    "WatchlistStatusRequest",
    "watch_together_router",
    "watch_together_ws_router",
]
