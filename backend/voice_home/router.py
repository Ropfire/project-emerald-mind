"""FastAPI routes for Voice Home (`/api/voice-home/*`, `/api/voice/alice-webhook/*`, `/api/voice/speaker-clip/*`)."""
from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from backend.api.deps import api_credentials_valid

logger = logging.getLogger("monika.voice_home.router")


class MasterSwitchRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    enabled: bool


class SayOnSpeakerRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    text: str = Field(..., min_length=1, max_length=1200)
    speaker_id: Optional[str] = Field(default=None, max_length=120)
    scenario: Optional[str] = Field(default="manual", max_length=48)
    emotion: str = Field(default="smile", max_length=48)
    whisper: Optional[bool] = None
    urgent: bool = False
    explicit_call: bool = True


class RegisterSpeakerRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    entity_id: str = Field(..., min_length=3, max_length=140)
    name: Optional[str] = Field(default=None, max_length=80)
    room: str = Field(default="Комната", max_length=60)
    volume: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    night_volume: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    supports_local_mp3: bool = True
    enabled: bool = True
    make_active: bool = False


class ActiveSpeakerRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    entity_id: Optional[str] = Field(default=None, max_length=140)
    scenario: Optional[str] = Field(default=None, max_length=48)


class VoiceHomeSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    enabled: Optional[bool] = None
    music_mode: Optional[str] = Field(default=None, max_length=32)
    whisper_enabled: Optional[bool] = None
    room_audio_on_speaker: Optional[bool] = None
    follow_active_room: Optional[bool] = None
    day_volume: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    night_volume: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    alice_attitude: Optional[str] = Field(default=None, max_length=32)
    quiet_hours: Optional[Dict[str, Any]] = None
    morning_config: Optional[Dict[str, Any]] = None
    welcome_delay_seconds: Optional[float] = Field(default=None, ge=60.0, le=120.0)


class GuestModeRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    enabled: bool
    ttl_minutes: Optional[float] = Field(default=None, ge=1.0, le=1440.0)
    source: str = Field(default="dashboard", max_length=48)


class GoodNightRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    active: bool = True
    speak_on_speaker: bool = True
    dim_lights: bool = True


def _require_api_auth(request: Request) -> None:
    if not api_credentials_valid(
        request.headers.get("authorization"),
        request.cookies.get("monika_api_token"),
        None,
    ):
        raise HTTPException(status_code=401, detail="Unauthorized")


def voice_home_router(
    *,
    speaker_provider: Callable[[], Any],
    alice_provider: Callable[[], Any],
    scenarios_provider: Callable[[], Any],
) -> APIRouter:
    """Create FastAPI router for Voice Home management, signed clips, and private Alice webhook."""
    router = APIRouter(tags=["voice_home"])

    def _req_speaker() -> Any:
        sm = speaker_provider()
        if sm is None:
            raise HTTPException(status_code=503, detail="SpeakerManager is not initialized")
        return sm

    def _req_alice() -> Any:
        ad = alice_provider()
        if ad is None:
            raise HTTPException(status_code=503, detail="AliceDialogManager is not initialized")
        return ad

    def _req_scenarios() -> Any:
        sc = scenarios_provider()
        if sc is None:
            raise HTTPException(status_code=503, detail="HomeScenariosEngine is not initialized")
        return sc

    @router.get("/api/voice-home/status", dependencies=[Depends(_require_api_auth)])
    async def get_voice_home_status():
        sm = speaker_provider()
        ad = alice_provider()
        sc = scenarios_provider()
        if sm is None and ad is None and sc is None:
            return {"available": False, "enabled": False}
        morning_preview = None
        if sc is not None and hasattr(sc, "calculate_morning_wake"):
            try:
                morning_preview = await sc.calculate_morning_wake()
            except Exception:
                morning_preview = None
        return {
            "available": True,
            "enabled": bool(getattr(sm, "enabled", False)),
            "speaker": sm.status() if sm is not None else {},
            "alice": ad.status() if ad is not None else {},
            "scenarios": sc.status() if sc is not None else {},
            "morning_preview": morning_preview,
            "logs": sm.get_logs(limit=25) if sm is not None else [],
        }

    @router.post("/api/voice-home/master", dependencies=[Depends(_require_api_auth)])
    async def toggle_master_switch(req: MasterSwitchRequest):
        sm = _req_speaker()
        enabled = sm.set_enabled(req.enabled)
        return {"status": "ok", "enabled": enabled}

    @router.post("/api/voice-home/say", dependencies=[Depends(_require_api_auth)])
    async def say_on_speaker(req: SayOnSpeakerRequest):
        sm = _req_speaker()
        sc = scenarios_provider()
        style = None
        if req.whisper is True:
            style = "whisper"
        elif req.whisper is None and sc is not None and sc.is_quiet_hours():
            style = "whisper"
        return await sm.speak(
            req.text,
            scenario=req.scenario,
            speaker_id=req.speaker_id,
            emotion=req.emotion,
            style=style,
            urgent=req.urgent,
            explicit_call=req.explicit_call,
            importance="important",
        )

    @router.get("/api/voice-home/speakers", dependencies=[Depends(_require_api_auth)])
    async def list_speakers():
        sm = _req_speaker()
        return {
            "active_speaker_id": sm.active_speaker_id,
            "speakers": list(sm.speakers.values()),
            "discovered_ha": sm.discover_ha_speakers(),
            "scenario_speaker_map": dict(sm.scenario_speaker_map),
        }

    @router.post("/api/voice-home/speakers", dependencies=[Depends(_require_api_auth)])
    async def upsert_speaker(req: RegisterSpeakerRequest):
        sm = _req_speaker()
        try:
            entry = sm.register_speaker(
                req.entity_id,
                name=req.name,
                room=req.room,
                volume=req.volume,
                night_volume=req.night_volume,
                supports_local_mp3=req.supports_local_mp3,
                enabled=req.enabled,
                make_active=req.make_active,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"status": "ok", "speaker": entry, "active_speaker_id": sm.active_speaker_id}

    @router.delete("/api/voice-home/speakers/{entity_id}", dependencies=[Depends(_require_api_auth)])
    async def delete_speaker(entity_id: str):
        sm = _req_speaker()
        removed = sm.remove_speaker(entity_id)
        if not removed:
            raise HTTPException(status_code=404, detail="Speaker not found")
        return {"status": "ok", "removed": entity_id}

    @router.post("/api/voice-home/speakers/active", dependencies=[Depends(_require_api_auth)])
    async def set_active_or_scenario_speaker(req: ActiveSpeakerRequest):
        sm = _req_speaker()
        try:
            if req.scenario:
                mapping = sm.set_scenario_speaker(req.scenario, req.entity_id)
                return {"status": "ok", "scenario_speaker_map": mapping}
            if req.entity_id:
                sp = sm.set_active_speaker(req.entity_id)
                return {"status": "ok", "active_speaker": sp}
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        raise HTTPException(status_code=400, detail="entity_id or scenario is required")

    @router.post("/api/voice-home/settings", dependencies=[Depends(_require_api_auth)])
    async def update_voice_home_settings(req: VoiceHomeSettingsRequest):
        sm = _req_speaker()
        ad = alice_provider()
        sc = scenarios_provider()
        try:
            sm.update_settings(
                enabled=req.enabled,
                music_mode=req.music_mode,
                whisper_enabled=req.whisper_enabled,
                room_audio_on_speaker=req.room_audio_on_speaker,
                follow_active_room=req.follow_active_room,
                day_volume=req.day_volume,
                night_volume=req.night_volume,
            )
            if req.alice_attitude is not None and ad is not None:
                ad.set_attitude(req.alice_attitude)
            if sc is not None:
                if req.quiet_hours is not None:
                    sc.update_quiet_hours(**{
                        k: req.quiet_hours.get(k)
                        for k in ("enabled", "weekday_start", "weekday_end", "weekend_start", "weekend_end")
                        if k in req.quiet_hours
                    })
                if req.morning_config is not None:
                    sc.update_morning_config(req.morning_config)
                if req.welcome_delay_seconds is not None:
                    sc.welcome_delay_seconds = max(60.0, min(120.0, float(req.welcome_delay_seconds)))
                    sc._save_state()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "status": "ok",
            "speaker": sm.status(),
            "alice": ad.status() if ad is not None else {},
            "scenarios": sc.status() if sc is not None else {},
        }

    @router.post("/api/voice-home/guest-mode", dependencies=[Depends(_require_api_auth)])
    async def toggle_guest_mode(req: GuestModeRequest):
        sc = _req_scenarios()
        snap = sc.set_guest_mode(req.enabled, ttl_minutes=req.ttl_minutes, source=req.source)
        return {"status": "ok", **snap}

    @router.post("/api/voice-home/good-night", dependencies=[Depends(_require_api_auth)])
    async def toggle_good_night(req: GoodNightRequest):
        sc = _req_scenarios()
        if req.active:
            return {"status": "ok", **(await sc.activate_good_night(speak_on_speaker=req.speak_on_speaker, dim_lights=req.dim_lights))}
        return {"status": "ok", **sc.deactivate_good_night()}

    @router.get("/api/voice-home/morning-preview", dependencies=[Depends(_require_api_auth)])
    async def preview_morning_wake():
        sc = _req_scenarios()
        return await sc.calculate_morning_wake()

    @router.post("/api/voice-home/morning-trigger", dependencies=[Depends(_require_api_auth)])
    async def trigger_morning_routine():
        sc = _req_scenarios()
        return await sc.execute_morning_routine(explicit_call=True)

    @router.get("/api/voice-home/logs", dependencies=[Depends(_require_api_auth)])
    async def get_speaker_logs(limit: int = Query(default=30, ge=1, le=100)):
        sm = _req_speaker()
        return {"count": len(sm.get_logs(limit=limit)), "logs": sm.get_logs(limit=limit)}

    # --- Self-Authenticated Routes (exempt from global Bearer middleware) ---

    @router.post("/api/voice/alice-webhook/{secret}")
    async def alice_webhook(secret: str, request: Request):
        ad = _req_alice()
        try:
            payload = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc
        status_code, body = await ad.handle_webhook(secret, payload)
        if status_code >= 400:
            raise HTTPException(status_code=status_code, detail=body.get("detail", "Forbidden"))
        return body

    @router.get("/api/voice/speaker-clip/{clip_id}.mp3")
    async def get_speaker_clip(
        clip_id: str,
        exp: str = Query(..., min_length=1, max_length=24),
        sig: str = Query(..., min_length=8, max_length=128),
    ):
        sm = _req_speaker()
        audio, info, status_code = sm.get_signed_clip(clip_id, exp, sig)
        if status_code >= 400 or audio is None:
            raise HTTPException(status_code=status_code, detail=info)
        return Response(
            content=audio,
            media_type=info,
            headers={"Cache-Control": "no-store"},
        )

    return router
