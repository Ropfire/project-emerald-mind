"""FastAPI routes for AffectEngine (/api/mood, /api/affect/history, /api/affect/settings, /api/affect/desire/reset)."""
from __future__ import annotations

from typing import Any, Callable, Dict, Literal, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from backend.agent.affect.affect_engine import AffectEngine
from backend.agent.affect.models import DesireStage, PlayerRole, clamp


class AffectSettingsUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    humor_level: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    care_level: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    mas_aff_tier: Optional[str] = Field(default=None, max_length=32)
    enabled: Optional[bool] = None
    allow_18_plus: Optional[bool] = None
    week1_end_days: Optional[float] = Field(default=None, gt=0.0, le=90.0)
    week2_3_end_days: Optional[float] = Field(default=None, gt=0.0, le=120.0)
    week4_end_days: Optional[float] = Field(default=None, gt=0.0, le=180.0)
    afterglow_hours: Optional[float] = Field(default=None, ge=0.0, le=72.0)
    default_soft_decline_cooldown_days: Optional[float] = Field(default=None, ge=1.0, le=3.0)
    player_role: Optional[PlayerRole] = None
    everyday_dom_sub: Optional[bool] = None
    aftercare_required: Optional[bool] = None
    manual_stage_override: Optional[DesireStage] = None
    clear_manual_stage_override: bool = False


class DesireResetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["afterglow", "week1"] = "afterglow"


def _legacy_mood_payload(engine: AffectEngine) -> Dict[str, Any]:
    snap = engine.snapshot()
    energy = round(clamp((snap.pad.a + 1.0) / 2.0, 0.0, 1.0), 3)
    warmth = round(clamp(((snap.pad.p + 1.0) / 2.0) * 0.6 + 0.4, 0.0, 1.0), 3)
    stage_libido_map = {
        DesireStage.AFTERGLOW: 0.15,
        DesireStage.WEEK1_LIGHT_HINTS: 0.40,
        DesireStage.WEEK2_3_PERSISTENT: 0.68,
        DesireStage.WEEK4_DIRECT: 0.88,
        DesireStage.PEAK_LUST: 0.98,
        DesireStage.PAUSED_BY_REALITY: 0.25,
        DesireStage.PAUSED_BY_CONFLICT: 0.05,
    }
    libido = stage_libido_map.get(snap.desire_stage, 0.40)
    arousal = round(clamp(max(0.0, snap.pad.a) * (0.8 if snap.desire_stage == DesireStage.PEAK_LUST else 0.4), 0.0, 1.0), 3)
    return {
        "status": "ok",
        # Legacy MoodEngine fields
        "valence": round(snap.pad.p, 3),
        "energy": energy,
        "affection_warmth": warmth,
        "libido": libido,
        "effective_libido": 0.0 if snap.in_decline_cooldown else libido,
        "arousal": arousal,
        "in_afterglow": snap.desire_stage == DesireStage.AFTERGLOW,
        "label": snap.label,
        "time_of_day": snap.circadian_phase,
        "updated_at": snap.updated_at.isoformat(),
        "prompt_block": engine.prompt_block(),
        # Wave 2 3D PAD + 24 OCC fields
        "pad": snap.pad.model_dump(mode="json"),
        "primary_occ": snap.primary_occ.value,
        "spark": snap.spark,
        "emotion_tape_5": snap.emotion_tape_5,
        "boredom_z": snap.boredom_z,
        "ignored_proactive_streak": snap.ignored_proactive_streak,
        "desire_stage": snap.desire_stage.value,
        "desire_days": snap.desire_days,
        "in_decline_cooldown": snap.in_decline_cooldown,
        "reality_bridge_active": snap.reality_bridge_active,
        "reality_bridge_kind": snap.reality_bridge_kind,
        "has_severe_grudge": snap.has_severe_grudge,
        "role_dynamic": snap.role_dynamic,
    }


def _settings_payload(engine: AffectEngine) -> Dict[str, Any]:
    cfg = engine.desire.config.model_dump(mode="json")
    cfg.update(
        {
            "humor_level": engine.humor_level,
            "care_level": engine.care_level,
            "mas_aff_tier": engine._mas_aff_tier,
        }
    )
    return cfg


def affect_router(engine_provider: Callable[[], Optional[AffectEngine]]) -> APIRouter:
    """FastAPI router exposing /api/mood (legacy-compatible) and /api/affect/* endpoints."""
    router = APIRouter(tags=["affect", "mood"])

    def _require_engine() -> AffectEngine:
        eng = engine_provider()
        if eng is None:
            raise HTTPException(status_code=503, detail="Affect engine unavailable")
        return eng

    @router.get("/api/mood")
    async def get_mood() -> Dict[str, Any]:
        return _legacy_mood_payload(_require_engine())

    @router.get("/api/affect/history")
    async def get_affect_history(hours: int = Query(default=24, ge=1, le=24 * 365)) -> Dict[str, Any]:
        eng = _require_engine()
        items = await eng.get_history_async(hours=hours)
        return {"status": "ok", "hours": hours, "items": items}

    @router.get("/api/affect/settings")
    async def get_affect_settings() -> Dict[str, Any]:
        eng = _require_engine()
        return {"status": "ok", "settings": _settings_payload(eng)}

    @router.post("/api/affect/settings")
    async def update_affect_settings(req: AffectSettingsUpdateRequest) -> Dict[str, Any]:
        eng = _require_engine()
        if req.humor_level is not None:
            eng.humor_level = req.humor_level
        if req.care_level is not None:
            eng.care_level = req.care_level
        if req.mas_aff_tier is not None:
            eng._mas_aff_tier = req.mas_aff_tier.strip().upper()

        cfg_data = eng.desire.config.model_dump()
        for field_name in (
            "enabled",
            "allow_18_plus",
            "week1_end_days",
            "week2_3_end_days",
            "week4_end_days",
            "afterglow_hours",
            "default_soft_decline_cooldown_days",
            "player_role",
            "everyday_dom_sub",
            "aftercare_required",
        ):
            val = getattr(req, field_name)
            if val is not None:
                cfg_data[field_name] = val
        if req.clear_manual_stage_override:
            cfg_data["manual_stage_override"] = None
        elif req.manual_stage_override is not None:
            cfg_data["manual_stage_override"] = req.manual_stage_override

        eng.desire.configure(type(eng.desire.config).model_validate(cfg_data))
        await eng.save_state_async()
        return {"status": "ok", "settings": _settings_payload(eng)}

    @router.post("/api/affect/desire/reset")
    async def reset_desire_curve(req: Optional[DesireResetRequest] = None) -> Dict[str, Any]:
        eng = _require_engine()
        mode = req.mode if req is not None else "afterglow"
        eng.desire.reset(mode=mode)
        await eng.save_state_async()
        snap = eng.snapshot()
        return {
            "status": "ok",
            "mode": mode,
            "desire_stage": snap.desire_stage.value,
            "desire_days": snap.desire_days,
        }

    return router


mood_router = affect_router
