"""FastAPI routes for Track 2 UX features: smart greetings, quick replies, and UX settings."""
from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from backend.api.deps import api_credentials_valid

logger = logging.getLogger("monika.api.ux")


class GreetingRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    channel: str = Field(default="mas", max_length=24)
    player_name: Optional[str] = Field(default=None, max_length=80)
    affection: Optional[float] = None
    absence_seconds: Optional[float] = None
    away_seconds: Optional[float] = None
    farewell_reason: Optional[str] = Field(default=None, max_length=120)
    greeting_type: Optional[str] = Field(default=None, max_length=80)
    departure_warning: Optional[bool] = None
    just_crashed: bool = False
    forced_quit: bool = False
    weather: Optional[Any] = None
    holiday: Optional[str] = Field(default=None, max_length=160)
    local_hour: Optional[int] = Field(default=None, ge=0, le=23)
    use_precache: bool = True
    force_live: bool = False
    context: Dict[str, Any] = Field(default_factory=dict)


class QuickRepliesRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    channel: str = Field(default="telegram", max_length=24)
    session_id: str = Field(default="default", max_length=64)
    style: Optional[str] = Field(default=None, max_length=32)
    last_monika_message: str = Field(default="", max_length=2000)
    recent_turns: List[Dict[str, Any]] = Field(default_factory=list)


class UxSettingsUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    smart_greeting_enabled: Optional[bool] = None
    greeting_precache_enabled: Optional[bool] = None
    greeting_precache_ttl_seconds: Optional[int] = Field(default=None, ge=60, le=86400)
    use_weather: Optional[bool] = None
    use_telegram_bridge: Optional[bool] = None
    use_calendar_holidays: Optional[bool] = None
    use_idle_dreams: Optional[bool] = None
    use_mood_context: Optional[bool] = None
    use_time_slot_focus: Optional[bool] = None
    quick_replies_enabled: Optional[bool] = None
    quick_replies_style: Optional[str] = Field(default=None, max_length=32)
    telegram_quick_replies_button: Optional[bool] = None
    greeting_hooks: Optional[Dict[str, bool]] = None


async def _require_api_auth(request: Request) -> None:
    auth = request.headers.get("authorization")
    cookie_tok = request.cookies.get("monika_api_token")
    if not api_credentials_valid(auth, cookie_tok):
        raise HTTPException(status_code=401, detail="Unauthorized")


def ux_router(
    deps: Any = None,
    *,
    greeting_service_provider: Optional[Callable[[], Any]] = None,
    quick_replies_provider: Optional[Callable[[], Any]] = None,
    settings_provider: Optional[Callable[[], Any]] = None,
) -> APIRouter:
    router = APIRouter(dependencies=[Depends(_require_api_auth)])

    def _get_greeting_service() -> Any:
        svc = greeting_service_provider() if greeting_service_provider is not None else (
            deps.get("greeting_service") if deps is not None else None
        )
        if svc is None:
            raise HTTPException(status_code=503, detail="GreetingService unavailable")
        return svc

    def _get_quick_replies_service() -> Any:
        svc = quick_replies_provider() if quick_replies_provider is not None else (
            deps.get("quick_replies_service") if deps is not None else None
        )
        if svc is None:
            raise HTTPException(status_code=503, detail="QuickRepliesService unavailable")
        return svc

    def _get_settings_store() -> Any:
        st = settings_provider() if settings_provider is not None else (
            deps.get("ux_settings_store") if deps is not None else None
        )
        if st is None:
            gs = greeting_service_provider() if greeting_service_provider is not None else (
                deps.get("greeting_service") if deps is not None else None
            )
            if gs is not None and getattr(gs, "settings_store", None) is not None:
                return gs.settings_store
            qs = quick_replies_provider() if quick_replies_provider is not None else (
                deps.get("quick_replies_service") if deps is not None else None
            )
            if qs is not None and getattr(qs, "settings_store", None) is not None:
                return qs.settings_store
        if st is None:
            raise HTTPException(status_code=503, detail="UxSettingsStore unavailable")
        return st

    @router.get("/api/ux/greeting")
    async def get_ux_greeting(
        channel: str = Query(default="mas"),
        player_name: Optional[str] = Query(default=None),
        absence_seconds: Optional[float] = Query(default=None),
        farewell_reason: Optional[str] = Query(default=None),
        departure_warning: Optional[bool] = Query(default=None),
        just_crashed: bool = Query(default=False),
        forced_quit: bool = Query(default=False),
        weather: Optional[str] = Query(default=None),
        holiday: Optional[str] = Query(default=None),
        local_hour: Optional[int] = Query(default=None, ge=0, le=23),
        use_precache: bool = Query(default=True),
        force_live: bool = Query(default=False),
    ) -> Dict[str, Any]:
        svc = _get_greeting_service()
        ctx: Dict[str, Any] = {}
        if weather:
            ctx["weather"] = weather
        if holiday:
            ctx["holiday"] = holiday
        try:
            return await svc.get_greeting(
                channel=channel,
                player_name=player_name,
                absence_seconds=absence_seconds,
                farewell_reason=farewell_reason,
                departure_warning=departure_warning,
                just_crashed=just_crashed,
                forced_quit=forced_quit,
                local_hour=local_hour,
                context=ctx,
                use_precache=use_precache,
                force_live=force_live,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/ux/greeting")
    async def post_ux_greeting(req: GreetingRequest) -> Dict[str, Any]:
        svc = _get_greeting_service()
        ctx = dict(req.context or {})
        if req.weather is not None:
            ctx.setdefault("weather", req.weather)
        if req.holiday:
            ctx.setdefault("holiday", req.holiday)
        eff_absence = req.absence_seconds if req.absence_seconds is not None else req.away_seconds
        eff_reason = req.farewell_reason or req.greeting_type
        try:
            return await svc.get_greeting(
                channel=req.channel,
                player_name=req.player_name,
                absence_seconds=eff_absence,
                farewell_reason=eff_reason,
                departure_warning=req.departure_warning,
                just_crashed=req.just_crashed,
                forced_quit=req.forced_quit,
                local_hour=req.local_hour,
                context=ctx,
                use_precache=req.use_precache,
                force_live=req.force_live,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/chat/quick-replies")
    async def post_quick_replies(req: QuickRepliesRequest) -> Dict[str, Any]:
        svc = _get_quick_replies_service()
        settings = svc.settings_store.get_all() if getattr(svc, "settings_store", None) else {}
        if settings and not settings.get("quick_replies_enabled", True):
            raise HTTPException(status_code=403, detail="Quick replies are disabled in UX settings")
        try:
            return await svc.suggest_replies(
                channel=req.channel,
                session_id=req.session_id,
                style=req.style,
                last_monika_message=req.last_monika_message,
                recent_turns=req.recent_turns,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/ux/settings")
    async def get_ux_settings() -> Dict[str, Any]:
        store = _get_settings_store()
        return {"status": "ok", "settings": store.get_all()}

    @router.post("/api/ux/settings")
    async def post_ux_settings(req: UxSettingsUpdateRequest) -> Dict[str, Any]:
        store = _get_settings_store()
        patch = {k: v for k, v in req.model_dump(exclude_none=True).items()}
        try:
            updated = store.update(patch)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        gs = greeting_service_provider() if greeting_service_provider is not None else (
            deps.get("greeting_service") if deps is not None else None
        )
        if gs is not None and hasattr(gs, "invalidate_precache"):
            try:
                await gs.invalidate_precache()
            except Exception:
                logger.debug("Failed to invalidate greeting precache after settings update", exc_info=True)

        return {"status": "ok", "settings": updated}

    return router
