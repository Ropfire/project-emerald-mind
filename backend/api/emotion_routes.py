"""FastAPI routes for webcam EmotionPulse ingestion, HA room occupancy, and privacy controls."""
from __future__ import annotations

import ipaddress
import json
import logging
import os
from typing import Any, Callable, Dict, List, Literal, Optional

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from backend.api.deps import api_credentials_valid, telemetry_credentials_valid
from backend.perception.emotions import EmotionPulse, HAOccupancyEvent

logger = logging.getLogger("monika.api.emotion")

MAX_EMOTION_PAYLOAD_BYTES = 16384


def require_telemetry_token(authorization: Optional[str] = Header(default=None)) -> None:
    """Fail-closed dependency protecting `/api/perception/emotion*` with MONIKA_TELEMETRY_TOKEN."""
    if not authorization or not str(authorization).strip():
        raise HTTPException(status_code=401, detail="Missing telemetry credentials")
    token = os.getenv("MONIKA_TELEMETRY_TOKEN", "")
    if len(token) < 32:
        raise HTTPException(status_code=403, detail="Client telemetry not paired")
    if not telemetry_credentials_valid(authorization):
        raise HTTPException(status_code=401, detail="Invalid telemetry credentials")


def require_telemetry_or_api_token(
    authorization: Optional[str] = Header(default=None),
    monika_api_token: Optional[str] = Cookie(default=None),
) -> None:
    """Fail-closed dependency accepting either valid MONIKA_TELEMETRY_TOKEN or valid MONIKA_API_TOKEN."""
    if telemetry_credentials_valid(authorization):
        return
    api_token = os.getenv("MONIKA_API_TOKEN", "").strip()
    if api_token and api_credentials_valid(authorization, monika_api_token):
        return
    if not authorization and not monika_api_token:
        raise HTTPException(status_code=401, detail="Unauthorized")
    tel_token = os.getenv("MONIKA_TELEMETRY_TOKEN", "")
    if not api_token and len(tel_token) < 32:
        raise HTTPException(status_code=403, detail="Client telemetry not paired")
    raise HTTPException(status_code=401, detail="Unauthorized")


class EmotionSettingsUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    enabled: Optional[bool] = None
    user_opt_in: Optional[bool] = None
    model_name: Optional[Literal["mediapipe_blendshapes", "onnx_hsemotion"]] = None
    ram_only: Optional[bool] = None
    mas_monitor_position: Optional[Literal["left", "center", "right"]] = None
    proactive_cooldown_seconds: Optional[float] = Field(default=None, ge=900.0, le=7200.0)
    fps_cap: Optional[float] = Field(default=None, ge=0.5, le=3.0)
    game_fps_cap: Optional[float] = Field(default=None, ge=0.2, le=1.0)
    ha_enabled: Optional[bool] = None
    ha_allowed_rooms: Optional[List[str]] = Field(default=None, max_length=32)
    ha_lan_only: Optional[bool] = None
    awaiting_confirmation: Optional[bool] = None
    confirmation_question_id: Optional[str] = Field(default=None, max_length=64)


class EmotionCalibrateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    action: Literal["start", "finish", "reset"] = "start"
    monitor_pos: Optional[Literal["left", "center", "right"]] = None
    duration_seconds: float = Field(default=5.0, ge=1.0, le=15.0)
    baseline_offset: Optional[Dict[str, float]] = None


class EmotionDisableRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(default="panic_disable", max_length=120)


def _is_lan_or_test_host(request: Request) -> bool:
    client = request.client
    if client is None:
        return True
    host = str(client.host or "").strip()
    if not host or host in ("testclient", "localhost"):
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return addr.is_loopback or addr.is_private or addr.is_link_local


def emotion_router(
    *,
    emotion_hub_provider: Callable[[], Any],
    privacy_provider: Optional[Callable[[], Any]] = None,
) -> APIRouter:
    router = APIRouter(tags=["emotion"])

    def _get_hub():
        hub = emotion_hub_provider() if callable(emotion_hub_provider) else emotion_hub_provider
        if hub is None:
            raise HTTPException(status_code=503, detail="EmotionContextHub unavailable")
        return hub

    def _require_api_auth(
        authorization: Optional[str] = Header(default=None),
        monika_api_token: Optional[str] = Cookie(default=None),
    ) -> None:
        if not api_credentials_valid(authorization, monika_api_token):
            raise HTTPException(status_code=401, detail="Unauthorized")

    async def _read_bounded_json(request: Request) -> Dict[str, Any]:
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > MAX_EMOTION_PAYLOAD_BYTES:
                raise HTTPException(status_code=413, detail="Emotion payload too large")
        try:
            data = json.loads(bytes(raw).decode("utf-8"))
        except Exception:
            raise HTTPException(status_code=422, detail="Invalid JSON payload")
        if not isinstance(data, dict):
            raise HTTPException(status_code=422, detail="Payload must be a JSON object")
        return data

    @router.post("/api/perception/emotion", dependencies=[Depends(require_telemetry_token)])
    async def receive_emotion_pulse(request: Request):
        payload = await _read_bounded_json(request)
        try:
            pulse = EmotionPulse.model_validate(payload)
        except ValidationError as exc:
            raise HTTPException(
                status_code=422,
                detail=[
                    {"loc": list(e.get("loc", ())), "msg": str(e.get("msg", "")), "type": str(e.get("type", ""))}
                    for e in exc.errors()
                ],
            )

        hub = _get_hub()
        return await hub.accept_pulse(pulse)

    @router.post("/api/perception/emotion/ha-occupancy", dependencies=[Depends(require_telemetry_token)])
    async def receive_ha_occupancy(request: Request):
        hub = _get_hub()
        if getattr(hub.settings, "ha_lan_only", True) and not _is_lan_or_test_host(request):
            raise HTTPException(status_code=403, detail="HA occupancy events restricted to LAN")
        payload = await _read_bounded_json(request)
        try:
            evt = HAOccupancyEvent.model_validate(payload)
        except ValidationError as exc:
            raise HTTPException(
                status_code=422,
                detail=[
                    {"loc": list(e.get("loc", ())), "msg": str(e.get("msg", "")), "type": str(e.get("type", ""))}
                    for e in exc.errors()
                ],
            )
        return await hub.accept_ha_occupancy(evt)

    @router.get("/api/emotion/status", dependencies=[Depends(_require_api_auth)])
    async def get_emotion_status():
        hub = _get_hub()
        st = hub.status()
        if privacy_provider is not None:
            ps = privacy_provider() if callable(privacy_provider) else privacy_provider
            if ps is not None and hasattr(ps, "snapshot"):
                st["privacy"] = ps.snapshot()
        return {"status": "ok", **st}

    @router.get("/api/perception/emotion/status", dependencies=[Depends(require_telemetry_or_api_token)])
    async def get_perception_emotion_status():
        return await get_emotion_status()

    @router.post("/api/emotion/settings", dependencies=[Depends(_require_api_auth)])
    async def update_emotion_settings(req: EmotionSettingsUpdateRequest):
        hub = _get_hub()
        patch = req.model_dump(exclude_none=True)
        awaiting = patch.pop("awaiting_confirmation", None)
        qid = patch.pop("confirmation_question_id", None)
        if awaiting is not None:
            hub.set_awaiting_confirmation(bool(awaiting), question_id=qid)
        updated = hub.update_settings(patch, actor="dashboard_api") if patch else hub.settings.model_dump()
        return {"status": "ok", "settings": updated, "emotion": hub.status()}

    @router.post("/api/perception/emotion/settings", dependencies=[Depends(require_telemetry_or_api_token)])
    async def update_perception_emotion_settings(req: EmotionSettingsUpdateRequest):
        return await update_emotion_settings(req)

    @router.post("/api/emotion/calibrate", dependencies=[Depends(_require_api_auth)])
    async def calibrate_emotion(req: EmotionCalibrateRequest):
        hub = _get_hub()
        if req.action == "start":
            cal = hub.start_calibration(monitor_pos=req.monitor_pos, duration_seconds=req.duration_seconds)
        elif req.action == "finish":
            cal = hub.finish_calibration(baseline_offset=req.baseline_offset)
        else:
            cal = hub.reset_calibration()
        return {"status": "ok", "calibration": cal, "emotion": hub.status()}

    @router.post("/api/perception/emotion/calibrate", dependencies=[Depends(require_telemetry_or_api_token)])
    async def calibrate_perception_emotion(req: EmotionCalibrateRequest):
        return await calibrate_emotion(req)

    @router.post("/api/emotion/disable", dependencies=[Depends(_require_api_auth)])
    async def disable_all_emotion_eyes(req: Optional[EmotionDisableRequest] = None):
        hub = _get_hub()
        reason = req.reason if req is not None else "panic_disable"
        st = hub.disable_all(source="api_panic", reason=reason)
        return {"status": "ok", "disabled": True, "emotion": st}

    @router.post("/api/perception/emotion/disable", dependencies=[Depends(require_telemetry_or_api_token)])
    async def disable_perception_emotion_eyes(req: Optional[EmotionDisableRequest] = None):
        return await disable_all_emotion_eyes(req)

    return router


__all__ = [
    "EmotionCalibrateRequest",
    "EmotionDisableRequest",
    "EmotionSettingsUpdateRequest",
    "MAX_EMOTION_PAYLOAD_BYTES",
    "emotion_router",
    "require_telemetry_or_api_token",
    "require_telemetry_token",
]
