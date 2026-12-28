"""FastAPI routes for VS Code / Antigravity / Cursor IDE integration."""
from __future__ import annotations

import logging
import os
from typing import Any, Callable, Dict, Optional

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from backend.api.deps import api_credentials_valid
from backend.diagnostics.redactor import SecretRedactor
from backend.hygiene.prompt_fence import TrustTier, fence_external_data
from backend.perception.ide_service import VALID_VISIBILITY_MODES, compute_project_id, is_secret_ide_path
from backend.perception.transport import telemetry_credentials_valid

logger = logging.getLogger("monika.api.ide")
_REDACTOR = SecretRedactor()

MAX_IDE_PAYLOAD_BYTES = 16384


class IdeVisibilityRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    project_id: Optional[str] = Field(default=None, max_length=64)
    project_name: Optional[str] = Field(default=None, max_length=120)
    root_hint: Optional[str] = Field(default=None, max_length=300)
    visibility_mode: str = Field(..., max_length=24)


class IdeBookmarkRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    project_id: Optional[str] = Field(default=None, max_length=64)
    project_name: Optional[str] = Field(default=None, max_length=120)
    branch: str = Field(default="", max_length=120)
    active_file: str = Field(default="", max_length=200)
    note: str = Field(default="", max_length=300)


class IdeActionRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    action: str = Field(..., min_length=1, max_length=48)
    snapshot: Optional[Dict[str, Any]] = None
    note: Optional[str] = Field(default=None, max_length=1500)
    project_name: Optional[str] = Field(default=None, max_length=120)
    root_hint: Optional[str] = Field(default=None, max_length=300)
    git_branch: Optional[str] = Field(default=None, max_length=120)
    active_file: Optional[str] = Field(default=None, max_length=240)
    language: Optional[str] = Field(default=None, max_length=40)
    selection: Optional[str] = Field(default=None, max_length=2000)
    code_around_cursor: Optional[str] = Field(default=None, max_length=2500)
    diagnostics: Optional[Any] = None
    terminal_last: Optional[Dict[str, Any]] = None
    message: Optional[str] = Field(default=None, max_length=1500)


class IdeChatRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    message: str = Field(..., min_length=1, max_length=4000)
    snapshot: Optional[Dict[str, Any]] = None
    chat_open: Optional[bool] = None
    project_name: Optional[str] = Field(default=None, max_length=120)
    active_file: Optional[str] = Field(default=None, max_length=240)
    selection: Optional[str] = Field(default=None, max_length=2000)
    mode: Optional[str] = Field(default=None, max_length=24)


def _sanitize_selection_for_prompt(active_file: Optional[str], selection: Optional[str]) -> str:
    if is_secret_ide_path(active_file):
        return ""
    raw = str(selection or "").strip()
    if not raw:
        return ""
    step1, _ = _REDACTOR.redact_text(raw[:2000])
    step2, _ = _REDACTOR.self_audit_text(step1)
    return step2


def ide_router(
    *,
    ide_service_provider: Callable[[], Any],
    perception_provider: Optional[Callable[[], Any]] = None,
    milestone_provider: Optional[Callable[[], Any]] = None,
    agent_loop_provider: Optional[Callable[[], Any]] = None,
    privacy_provider: Optional[Callable[[], Any]] = None,
) -> APIRouter:
    router = APIRouter(tags=["ide"])

    def _require_telemetry_token(authorization: Optional[str] = Header(default=None)) -> None:
        token = os.getenv("MONIKA_TELEMETRY_TOKEN", "")
        if len(token) < 32:
            raise HTTPException(status_code=503, detail="Client telemetry not paired")
        if not telemetry_credentials_valid(authorization):
            raise HTTPException(status_code=401, detail="Invalid telemetry credentials")

    def _require_api_auth(
        authorization: Optional[str] = Header(default=None),
        monika_api_token: Optional[str] = Cookie(default=None),
    ) -> None:
        if not api_credentials_valid(authorization, monika_api_token):
            raise HTTPException(status_code=401, detail="Unauthorized")

    def _get_ide_service():
        svc = ide_service_provider() if callable(ide_service_provider) else ide_service_provider
        if svc is None:
            raise HTTPException(status_code=503, detail="IDEService unavailable")
        return svc

    def _is_privacy_paused() -> bool:
        if privacy_provider is not None:
            priv = privacy_provider() if callable(privacy_provider) else privacy_provider
            if priv is not None:
                if hasattr(priv, "should_suppress_screen_capture") and priv.should_suppress_screen_capture():
                    return True
                if hasattr(priv, "is_privacy_shield") and priv.is_privacy_shield():
                    return True
        if perception_provider is not None:
            perc = perception_provider() if callable(perception_provider) else perception_provider
            if perc is not None and hasattr(perc, "latest"):
                lat = perc.latest() or {}
                if lat.get("privacy_mode"):
                    return True
        return False

    @router.post("/api/perception/ide", dependencies=[Depends(_require_telemetry_token)])
    async def receive_ide_snapshot(request: Request):
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > MAX_IDE_PAYLOAD_BYTES:
                raise HTTPException(status_code=413, detail="IDE snapshot too large")

        import json

        try:
            payload = json.loads(bytes(raw).decode("utf-8"))
        except Exception:
            raise HTTPException(status_code=422, detail="Invalid JSON payload")
        if not isinstance(payload, dict):
            raise HTTPException(status_code=422, detail="IDE snapshot must be an object")

        if _is_privacy_paused():
            return {"accepted": False, "paused": True, "privacy_mode": True}

        svc = _get_ide_service()
        result = await svc.accept_snapshot(payload)

        # Awakening Senses hook: mcp_named_vscode on first successful snapshot
        if result.get("accepted") and not result.get("ignored") and milestone_provider is not None:
            me = milestone_provider() if callable(milestone_provider) else milestone_provider
            if me is not None and hasattr(me, "record_capability_success"):
                try:
                    await me.record_capability_success(
                        "mcp_named_vscode",
                        channel="vscode",
                        context_meta={
                            "project": result.get("project_name"),
                            "self_project": bool(result.get("is_monika_self_project")),
                        },
                    )
                except Exception:
                    logger.debug("mcp_named_vscode milestone hook skipped", exc_info=True)

        return result

    @router.get("/api/ide/overview", dependencies=[Depends(_require_api_auth)])
    async def get_ide_overview():
        svc = _get_ide_service()
        return {"status": "ok", **(await svc.overview_snapshot())}

    @router.get("/api/ide/projects", dependencies=[Depends(_require_api_auth)])
    async def list_ide_projects(limit: int = Query(default=50, ge=1, le=200)):
        svc = _get_ide_service()
        projects = await svc.list_projects(limit=limit)
        return {"status": "ok", "count": len(projects), "projects": projects}

    @router.post("/api/ide/projects/{project_id}/visibility", dependencies=[Depends(_require_api_auth)])
    async def set_project_visibility_by_id(project_id: str, req: IdeVisibilityRequest):
        mode = req.visibility_mode.strip().lower()
        if mode not in VALID_VISIBILITY_MODES:
            raise HTTPException(status_code=400, detail="Invalid visibility_mode")
        svc = _get_ide_service()
        updated = await svc.set_project_visibility(project_id, mode)
        if not updated:
            raise HTTPException(status_code=404, detail="Project not found")
        return {"status": "ok", "project_id": project_id, "visibility_mode": mode}

    @router.post("/api/ide/visibility", dependencies=[Depends(_require_api_auth)])
    async def set_project_visibility(req: IdeVisibilityRequest):
        mode = req.visibility_mode.strip().lower()
        if mode not in VALID_VISIBILITY_MODES:
            raise HTTPException(status_code=400, detail="Invalid visibility_mode")
        svc = _get_ide_service()
        pid = req.project_id or compute_project_id(req.root_hint, req.project_name)
        updated = await svc.set_project_visibility(pid, mode)
        if not updated:
            await svc.accept_snapshot(
                {
                    "project_name": req.project_name or "Проект",
                    "root_hint": req.root_hint or "",
                    "visibility_mode": mode,
                    "force_visibility": True,
                }
            )
        return {"status": "ok", "project_id": pid, "visibility_mode": mode}

    @router.get("/api/ide/wakatime", dependencies=[Depends(_require_api_auth)])
    async def get_wakatime(days: int = Query(default=7, ge=1, le=90)):
        svc = _get_ide_service()
        return {"status": "ok", **(await svc.get_wakatime_stats(days=days))}

    @router.get("/api/ide/bookmarks", dependencies=[Depends(_require_api_auth)])
    async def get_ide_bookmark():
        svc = _get_ide_service()
        bm = await svc.get_pending_morning_bookmark()
        return {"status": "ok", "bookmark": bm}

    @router.post("/api/ide/bookmarks", dependencies=[Depends(_require_api_auth)])
    async def create_ide_bookmark(req: IdeBookmarkRequest):
        svc = _get_ide_service()
        bm = await svc.save_night_bookmark(
            project_name=req.project_name,
            project_id=req.project_id,
            branch=req.branch,
            active_file=req.active_file,
            note=req.note,
        )
        return {"status": "ok", "bookmark": bm}

    @router.post("/api/ide/action", dependencies=[Depends(_require_api_auth)])
    async def handle_ide_action(req: IdeActionRequest):
        svc = _get_ide_service()
        act = req.action.strip().lower()
        snap = dict(req.snapshot) if isinstance(req.snapshot, dict) else {}

        project_name = req.project_name or snap.get("project_name")
        root_hint = req.root_hint or snap.get("root_hint")
        git_branch = req.git_branch or snap.get("git_branch")
        active_file = req.active_file or snap.get("active_file")
        language = req.language or snap.get("language")
        selection = req.selection if req.selection is not None else snap.get("selection")
        code_around = req.code_around_cursor if req.code_around_cursor is not None else snap.get("code_around_cursor")
        diagnostics = req.diagnostics if req.diagnostics is not None else snap.get("diagnostics")
        terminal_last = req.terminal_last if req.terminal_last is not None else snap.get("terminal_last")

        if act in ("hide_project", "ignore_project"):
            pid = compute_project_id(root_hint, project_name)
            updated = await svc.set_project_visibility(pid, "ignored")
            if not updated:
                await svc.accept_snapshot(
                    {
                        **snap,
                        "project_name": project_name or "Проект",
                        "root_hint": root_hint or "",
                        "visibility_mode": "ignored",
                        "force_visibility": True,
                    }
                )
            return {
                "ok": True,
                "status": "ok",
                "action": act,
                "project_id": pid,
                "visibility_mode": "ignored",
                "xp_awarded": 0,
            }

        rpg_res = None
        xp_awarded = 0
        if act in ("teach_lesson", "lesson_xp", "lesson"):
            rpg_res = await svc.award_coding_xp(15, reason="lesson")
            xp_awarded = int(rpg_res.get("awarded") or 0)

        # Update snapshot if context was sent alongside explicit action
        if snap or project_name or active_file or selection or code_around:
            merged_snap = {
                **snap,
                "project_name": project_name or "Проект",
                "root_hint": root_hint or "",
                "git_branch": git_branch or "",
                "active_file": active_file or "",
                "language": language or "unknown",
                "selection": selection or "",
                "code_around_cursor": code_around or "",
                "diagnostics": diagnostics if diagnostics is not None else [],
                "terminal_last": terminal_last,
            }
            await svc.accept_snapshot(merged_snap)

        action_prompts = {
            "discuss": "Давай обсудим этот фрагмент кода. Что в нём интересного или спорного?",
            "discuss_selection": "Давай обсудим этот фрагмент кода. Что в нём интересного или спорного?",
            "explain_error": "Объясни, пожалуйста, эту ошибку простым и понятным языком.",
            "duck": "Включи режим резиновой уточки: помоги мне по шагам самому найти причину.",
            "rubber_duck": "Включи режим резиновой уточки: помоги мне по шагам самому найти причину.",
            "lesson_xp": "Разбери этот кусок как короткий наглядный урок.",
            "lesson": "Разбери этот кусок как короткий наглядный урок.",
            "teach_lesson": "Разбери этот кусок как короткий наглядный урок.",
            "brag_fix": "Ура, я починил это! Порадуйся со мной и оцени фикс.",
            "celebrate_fix": "Ура, я починил это! Порадуйся со мной и оцени фикс.",
        }
        user_msg = (req.message or req.note or action_prompts.get(act) or f"Посмотри на действие в редакторе: {act}").strip()
        safe_selection = _sanitize_selection_for_prompt(active_file, selection)
        if safe_selection:
            fenced = fence_external_data(safe_selection, tier=TrustTier.TIER_C_UNTRUSTED, source="ide_code", max_chars=1600)
            user_msg = f"{user_msg}\n\n{fenced.text}"

        loop = agent_loop_provider() if callable(agent_loop_provider) else agent_loop_provider
        if loop is not None and hasattr(loop, "handle_message"):
            res = await loop.handle_message(
                user_msg,
                location="vscode",
                context={"channel": "vscode", "tainted": True, "ide_action": act},
            )
            return {
                "ok": True,
                "status": "ok",
                "action": act,
                "reply": res.get("response", ""),
                "expression": res.get("expression", "1eua"),
                "emotion": res.get("emotion", "smile"),
                "xp_awarded": xp_awarded,
                "coding_progression": rpg_res,
            }

        return {
            "ok": True,
            "status": "ok",
            "action": act,
            "reply": "Запрос из редактора принят~",
            "xp_awarded": xp_awarded,
            "coding_progression": rpg_res,
        }

    @router.post("/api/ide/chat", dependencies=[Depends(_require_api_auth)])
    async def handle_ide_chat(req: IdeChatRequest):
        if _is_privacy_paused():
            return {
                "ok": True,
                "status": "ok",
                "paused": True,
                "reply": "Сейчас включён приватный режим наблюдения~",
            }

        svc = ide_service_provider() if callable(ide_service_provider) else ide_service_provider
        snap = dict(req.snapshot) if isinstance(req.snapshot, dict) else {}
        if snap and svc is not None:
            await svc.accept_snapshot(snap)

        active_file = req.active_file or snap.get("active_file")
        selection = req.selection if req.selection is not None else snap.get("selection")
        mode = req.mode or snap.get("mode")

        user_msg = req.message.strip()
        safe_selection = _sanitize_selection_for_prompt(active_file, selection)
        if safe_selection:
            fenced = fence_external_data(safe_selection, tier=TrustTier.TIER_C_UNTRUSTED, source="ide_code", max_chars=1600)
            user_msg = f"{user_msg}\n\n{fenced.text}"

        loop = agent_loop_provider() if callable(agent_loop_provider) else agent_loop_provider
        if loop is not None and hasattr(loop, "handle_message"):
            res = await loop.handle_message(
                user_msg,
                location="vscode",
                context={
                    "channel": "vscode",
                    "tainted": bool(safe_selection),
                    "ide_mode": mode,
                    "chat_open": req.chat_open,
                },
            )
            return {
                "ok": True,
                "status": "ok",
                "paused": False,
                "reply": res.get("response", ""),
                "expression": res.get("expression", "1eua"),
                "emotion": res.get("emotion", "smile"),
            }
        return {
            "ok": True,
            "status": "ok",
            "paused": False,
            "reply": "Моника сейчас не подключена к диалоговому циклу.",
        }

    return router
