"""FastAPI routes for MAS client notifications, ACK, settings, and test trigger."""
from __future__ import annotations

from typing import Any, Dict, Literal, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field


class EnqueueNotificationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_type: Literal["proactive", "reminder", "long_reply", "recipe_notice"] = "proactive"
    title: str = Field(default="Моника", max_length=80)
    text: str = Field(..., min_length=1, max_length=2000)
    full_payload: Dict[str, Any] = Field(default_factory=dict)
    is_private_or_18plus: bool = False
    player_name: str = Field(default="Игрок", max_length=80)


class UpdateNotificationSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    toast_enabled: Optional[bool] = None
    flash_enabled: Optional[bool] = None
    sound_enabled: Optional[bool] = None
    privacy_mode: Optional[Literal["smart", "intrigue", "preview"]] = None
    sound_mode: Optional[Literal["mas_default", "custom"]] = None
    custom_sound_path: Optional[str] = Field(default=None, max_length=260)
    sound_volume: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    dnd_system: Optional[bool] = None
    dnd_fullscreen: Optional[bool] = None
    dnd_calls: Optional[bool] = None
    dnd_night: Optional[bool] = None
    night_start_hour: Optional[int] = Field(default=None, ge=0, le=23)
    night_end_hour: Optional[int] = Field(default=None, ge=0, le=23)
    dnd_manual_minutes: Optional[float] = Field(default=None, ge=0.0, le=1440.0)
    escalation_mode: Optional[Literal["smart_escalation", "pc_only_while_running", "always_both"]] = None
    escalation_delay_seconds: Optional[int] = Field(default=None, ge=300, le=600)
    afk_threshold_seconds: Optional[int] = Field(default=None, ge=60, le=7200)


class DialogueStateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    active: bool
    source: Optional[str] = Field(default=None, max_length=40)
    seq: Optional[int] = Field(default=None, ge=0)


def notifications_router(router_provider, idle_loop_provider=None) -> APIRouter:
    router = APIRouter()

    def _get_service():
        svc = router_provider() if callable(router_provider) else router_provider
        if svc is None:
            raise HTTPException(status_code=503, detail="Notifications router unavailable")
        return svc

    @router.get("/api/notifications/pending")
    async def get_pending():
        svc = _get_service()
        return svc.get_pending_for_mas()

    @router.post("/api/notifications/{alert_id}/ack")
    async def ack_notification(alert_id: str):
        svc = _get_service()
        if not svc.ack_alert(alert_id):
            raise HTTPException(status_code=404, detail="Notification not found")
        return {"status": "ok", "acked": alert_id}

    @router.post("/api/notifications/enqueue")
    async def enqueue_notification(req: EnqueueNotificationRequest):
        svc = _get_service()
        return await svc.enqueue_alert(
            event_type=req.event_type,
            title=req.title,
            text=req.text,
            full_payload=req.full_payload,
            is_private_or_18plus=req.is_private_or_18plus,
            player_name=req.player_name,
        )

    @router.get("/api/notifications/settings")
    async def get_settings():
        svc = _get_service()
        return svc.get_settings_snapshot()

    @router.post("/api/notifications/settings")
    async def update_settings(req: UpdateNotificationSettingsRequest):
        svc = _get_service()
        svc.update_settings(req.model_dump(exclude_none=False))
        return svc.get_settings_snapshot()

    @router.get("/api/notifications/dialogue-state")
    async def get_dialogue_state():
        svc = _get_service()
        snap = svc.get_settings_snapshot()
        tel = snap.get("telemetry") or {}
        return {
            "status": "ok",
            "dialogue_active": bool(tel.get("dialogue_active", False)),
            "dialogue_source": tel.get("dialogue_source"),
        }

    @router.post("/api/notifications/dialogue-state")
    async def set_dialogue_state(req: DialogueStateRequest):
        svc = _get_service()
        state = svc.set_dialogue_active(req.active, source=req.source, seq=req.seq)
        idle = idle_loop_provider() if callable(idle_loop_provider) else idle_loop_provider
        if (not state.get("stale_ignored")) and idle is not None and hasattr(idle, "set_dialogue_active"):
            idle.set_dialogue_active(req.active)
        return {"status": "ok", **state}

    @router.post("/api/notifications/test")
    async def send_test_notification():
        svc = _get_service()
        return await svc.enqueue_alert(
            event_type="proactive",
            title="Моника (Тест)",
            text="Проверка уведомлений MAS работает отлично~",
            full_payload={"response": "Проверка уведомлений MAS работает отлично~", "expression": "1hub"},
            is_private_or_18plus=False,
            force=True,
        )

    return router
