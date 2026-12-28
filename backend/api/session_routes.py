"""FastAPI routes for MAS standard farewell/exit and startup lifecycle events."""
from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field


class MasSessionEventRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    event_id: str = Field(default="", max_length=120)
    event_kind: Literal["exit", "start"]
    farewell_label: str = Field(default="", max_length=120)
    farewell_prompt: str = Field(default="", max_length=200)
    greeting_label: str = Field(default="", max_length=120)
    greeting_type: str = Field(default="", max_length=80)
    closed_self: bool = False
    taking_monika: bool = False
    just_crashed: bool = False
    forced_quit: bool = False
    session_duration_seconds: Optional[float] = None
    away_seconds: Optional[float] = None
    affection: Optional[float] = None
    player_name: Optional[str] = Field(default=None, max_length=80)
    exited_at: Optional[float] = None
    native_lines: List[Dict[str, str]] = Field(default_factory=list)
    pending_exit: Optional[Dict[str, Any]] = None


def mas_session_router(store_provider) -> APIRouter:
    router = APIRouter()

    def _get_store():
        st = store_provider() if callable(store_provider) else store_provider
        if st is None:
            raise HTTPException(status_code=503, detail="MasSessionLifecycleStore unavailable")
        return st

    @router.get("/api/session/mas-state")
    async def get_mas_session_state():
        st = _get_store()
        return {"status": "ok", **st.snapshot()}

    @router.post("/api/session/mas-event")
    async def post_mas_session_event(req: MasSessionEventRequest):
        st = _get_store()
        payload = req.model_dump()
        if req.event_kind == "exit":
            return await st.record_exit(payload)
        return await st.record_start(payload)

    return router
