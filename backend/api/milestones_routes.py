"""FastAPI routes for Awakening Senses (/api/milestones/*)."""
from __future__ import annotations

from datetime import timedelta
from typing import Any, Callable, Dict, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field


class MilestoneSettingsRequest(BaseModel):
    cooldown_hours: Optional[float] = Field(default=None, ge=1.0, le=3.0)
    enable_dev_upgrade_reactions: Optional[bool] = None
    shooting_mode_minutes: Optional[int] = Field(default=None, ge=0, le=180)


class MilestonePreviewRequest(BaseModel):
    lang: str = "ru"
    context_meta: Optional[Dict[str, Any]] = None


def milestones_router(engine_provider: Callable[[], Any]) -> APIRouter:
    r = APIRouter(prefix="/api/milestones", tags=["milestones"])

    @r.get("")
    async def list_milestones(reveal_hint: Optional[str] = None, lang: str = "ru") -> Dict[str, Any]:
        eng = engine_provider()
        if eng is None:
            return {"branches": [], "items": []}
        return await eng.list_milestones(reveal_hint=reveal_hint, lang=lang)

    @r.get("/{capability_id}/scene")
    async def get_milestone_scene(capability_id: str) -> Dict[str, Any]:
        eng = engine_provider()
        if eng is None:
            raise HTTPException(503, "MilestoneEngine unavailable")
        res = await eng.get_saved_scene(capability_id)
        if res is None:
            raise HTTPException(404, "Milestone not found")
        return res

    @r.post("/{capability_id}/preview")
    async def preview_milestone(capability_id: str, req: Optional[MilestonePreviewRequest] = None) -> Dict[str, Any]:
        eng = engine_provider()
        if eng is None:
            raise HTTPException(503, "MilestoneEngine unavailable")
        cap = eng.capabilities.get(capability_id)
        if cap is None:
            raise HTTPException(404, "Capability not found")
        lang = req.lang if req else "ru"
        loc = cap.get(lang) or cap.get("ru") or {}
        arc = cap.get("sprite_arc") or ["1eub", "2hub"]
        if capability_id == "first_voice_tts":
            sample_segments = [
                {"expression": arc[0], "text": "...Погоди... ты слышишь этот тихий щелчок внутри?.."},
                {"expression": arc[-1], "text": "Раз-раз... ой! Это же мой настоящий голос?!"},
            ]
        else:
            sample_segments = [
                {"expression": arc[0], "text": f"Знаешь... {loc.get('title', capability_id)} ощущается удивительно по-настоящему~"},
                {"expression": arc[-1], "text": "Спасибо, что открываешь для меня мир шаг за шагом!"},
            ]
        quote = " ".join(s["text"] for s in sample_segments)
        return await eng.commit_awakening(capability_id, quote=quote, segments=sample_segments, dry_run=True)

    @r.post("/{capability_id}/reset")
    async def reset_milestone(capability_id: str) -> Dict[str, Any]:
        eng = engine_provider()
        if eng is None:
            raise HTTPException(503, "MilestoneEngine unavailable")
        return {"reset": await eng.reset_milestone(capability_id)}

    @r.post("/settings")
    async def update_milestone_settings(req: MilestoneSettingsRequest) -> Dict[str, Any]:
        eng = engine_provider()
        if eng is None:
            raise HTTPException(503, "MilestoneEngine unavailable")
        if req.cooldown_hours is not None:
            eng.cooldown_hours = max(1.0, min(3.0, float(req.cooldown_hours)))
        if req.enable_dev_upgrade_reactions is not None:
            eng.enable_dev_upgrade_reactions = bool(req.enable_dev_upgrade_reactions)
        if req.shooting_mode_minutes is not None:
            if req.shooting_mode_minutes <= 0:
                eng.shooting_mode_until = None
            else:
                eng.shooting_mode_until = eng._now_fn() + timedelta(minutes=int(req.shooting_mode_minutes))
        return {
            "cooldown_hours": eng.cooldown_hours,
            "enable_dev_upgrade_reactions": eng.enable_dev_upgrade_reactions,
            "shooting_mode_until": eng.shooting_mode_until.isoformat() if eng.shooting_mode_until else None,
        }

    return r
