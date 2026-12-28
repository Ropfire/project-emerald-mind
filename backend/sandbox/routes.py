"""FastAPI router for Wave 5.3 Coding Sandbox, Holy Graph RPG, and Artifacts HITL."""
from __future__ import annotations

from collections.abc import Mapping
import logging
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from backend.sandbox.artifacts import ArtifactRegistry
from backend.sandbox.executor import SandboxExecutor
from backend.sandbox.progression import CodingProgression
from backend.sandbox.workspace import WorkspaceError

logger = logging.getLogger("monika.sandbox.routes")


class SandboxConfigUpdateRequest(BaseModel):
    enabled: Optional[bool] = None
    allow_gpus: Optional[bool] = None
    allow_network: Optional[bool] = None
    allow_local_subprocess_fallback: Optional[bool] = None
    idle_daily_practice_enabled: Optional[bool] = None
    security_profile: Optional[str] = None


class SandboxValidateRequest(BaseModel):
    kind: str = Field(default="rpy", pattern="^(rpy|yaml|mini_mcp)$")
    filename: str = Field(default="em_creation_widget.rpy", max_length=120)
    source: str = Field(..., min_length=1, max_length=200_000)
    run_py27_check: bool = True


class SandboxRunRequest(BaseModel):
    script_rel_path: str = Field(default="lessons/sandbox_run.py", max_length=200)
    code: Optional[str] = Field(default=None, max_length=200_000)
    pytest_mode: bool = False
    timeout_seconds: Optional[int] = Field(default=None, ge=1, le=60)
    allow_network: bool = False
    allow_gpus: bool = False
    hitl_approved: bool = False


class CurriculumOverrideRequest(BaseModel):
    level: Optional[int] = Field(default=None, ge=1, le=100)


class ProposeProjectRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=140)
    description: str = Field(default="", max_length=1000)
    ring: Optional[int] = Field(default=None, ge=0, le=3)
    min_level: Optional[int] = Field(default=None, ge=1, le=100)
    prerequisites: List[str] = Field(default_factory=list)


class SubmitProjectRequest(BaseModel):
    test_summary: str = Field(default="pytest passed", max_length=500)


class PeerReviewRequest(BaseModel):
    verdict: str = Field(..., pattern="^(approved|needs_work)$")
    comment: str = Field(default="", max_length=500)
    reviewer: str = Field(default="player", max_length=64)


class RegisterArtifactRequest(BaseModel):
    artifact_type: str = Field(..., max_length=40)
    title: str = Field(..., min_length=1, max_length=180)
    filename: str = Field(..., min_length=1, max_length=120)
    content: str = Field(..., min_length=1, max_length=250_000)
    summary: str = Field(default="", max_length=600)
    diff_text: str = Field(default="", max_length=250_000)
    node_id: str = Field(default="", max_length=100)


class ArtifactDecisionRequest(BaseModel):
    reason: str = Field(default="", max_length=500)
    approved_by: str = Field(default="dashboard", max_length=64)


class BootReportRequest(BaseModel):
    status: str = Field(..., pattern="^(ok|crashed|quarantined)$")
    traceback_tail: str = Field(default="", max_length=2400)
    quarantined_file: str = Field(default="", max_length=160)


def _resolve(provider: Any) -> Any:
    return provider() if callable(provider) else provider


def _dep_get(deps: Any, name: str, default: Any = None) -> Any:
    if deps is None:
        return default
    if isinstance(deps, Mapping):
        return deps.get(name, default)
    getter = getattr(deps, "get", None)
    if callable(getter):
        val = getter(name, default)
        if val is not None:
            return val
    return getattr(deps, name, default)


def _get_security_profile(deps: Any) -> str:
    guard = _dep_get(deps, "security_guard")
    if guard is None:
        agent_loop = _dep_get(deps, "agent_loop")
        tool_reg = getattr(agent_loop, "tool_registry", None) if agent_loop is not None else None
        guard = getattr(tool_reg, "guard", None) if tool_reg is not None else None
    if guard is not None and getattr(guard, "profile", None):
        return str(guard.profile).upper()
    cfg = _dep_get(deps, "config")
    sec = getattr(cfg, "security", None) if cfg is not None else None
    if sec is not None and getattr(sec, "profile", None):
        return str(sec.profile).upper()
    return "SAFE"


def _set_security_profile_and_flag(deps: Any, *, profile: Optional[str], sandbox_enabled: Optional[bool]) -> None:
    cfg = _dep_get(deps, "config")
    sb_cfg = getattr(cfg, "sandbox", None) if cfg is not None else None
    sec_cfg = getattr(cfg, "security", None) if cfg is not None else None

    if sandbox_enabled is not None and sb_cfg is not None and hasattr(sb_cfg, "enabled"):
        sb_cfg.enabled = bool(sandbox_enabled)

    if profile is not None:
        clean_prof = profile.strip().upper()
        if clean_prof not in ("SAFE", "DEVELOPER", "UNRESTRICTED"):
            raise HTTPException(status_code=400, detail="Недопустимый профиль безопасности")
        if sec_cfg is not None and hasattr(sec_cfg, "profile"):
            sec_cfg.profile = clean_prof

    # Propagate to live SecurityGuard instance if attached
    guard = _dep_get(deps, "security_guard")
    if guard is None:
        agent_loop = _dep_get(deps, "agent_loop")
        tool_reg = getattr(agent_loop, "tool_registry", None) if agent_loop is not None else None
        guard = getattr(tool_reg, "guard", None) if tool_reg is not None else None
    if guard is not None:
        if profile is not None:
            guard.profile = profile.strip().upper()
        if sandbox_enabled is not None and hasattr(guard, "_sandbox_enabled"):
            guard._sandbox_enabled = bool(sandbox_enabled)


def sandbox_router(deps_provider: Callable[[], Any]) -> APIRouter:
    """Create FastAPI router for `/api/sandbox/*`."""
    router = APIRouter(tags=["sandbox"])

    def _ctx() -> tuple[Any, SandboxExecutor, CodingProgression, ArtifactRegistry]:
        deps = _resolve(deps_provider)
        executor: Optional[SandboxExecutor] = _dep_get(deps, "sandbox_executor")
        progression: Optional[CodingProgression] = _dep_get(deps, "coding_progression")
        artifacts: Optional[ArtifactRegistry] = _dep_get(deps, "sandbox_artifacts")
        if executor is None or progression is None or artifacts is None:
            raise HTTPException(status_code=503, detail="Подсистема песочницы не инициализирована")
        return deps, executor, progression, artifacts

    @router.get("/api/sandbox/status")
    async def get_sandbox_status():
        deps, executor, progression, artifacts = _ctx()
        profile = _get_security_profile(deps)
        snap = executor.status_snapshot()
        sandbox_enabled = bool(snap.get("enabled", False))
        double_lock_active = profile in ("DEVELOPER", "UNRESTRICTED") and sandbox_enabled
        mode = await executor.resolve_mode()
        worker_available = await executor.is_worker_available()
        preflight = executor.preflight_check(
            allow_network=False,
            allow_gpus=False,
            hitl_approved=False,
        )
        prog_state = await progression.get_state()
        pending_approvals = await artifacts.list_pending_approvals(limit=25)
        return {
            "status": "ok",
            "available": True,
            "security_profile": profile,
            "sandbox_enabled": sandbox_enabled,
            "double_lock_active": double_lock_active,
            "mode": mode,
            "worker_available": worker_available,
            "config": snap,
            "preflight": preflight,
            "workspace": snap.get("workspace") or {},
            "progression": prog_state,
            "pending_approvals_count": len(pending_approvals),
            "local_subprocess_warning": bool(snap.get("allow_local_subprocess_fallback", False)),
        }

    @router.post("/api/sandbox/config")
    async def update_sandbox_config(req: SandboxConfigUpdateRequest):
        deps, executor, _, _ = _ctx()
        _set_security_profile_and_flag(
            deps,
            profile=req.security_profile,
            sandbox_enabled=req.enabled,
        )
        cfg = executor.cfg
        if req.enabled is not None and hasattr(cfg, "enabled"):
            cfg.enabled = bool(req.enabled)
        if req.allow_gpus is not None and hasattr(cfg, "allow_gpus"):
            cfg.allow_gpus = bool(req.allow_gpus)
        if req.allow_network is not None and hasattr(cfg, "allow_network"):
            cfg.allow_network = bool(req.allow_network)
        if req.allow_local_subprocess_fallback is not None and hasattr(cfg, "allow_local_subprocess_fallback"):
            cfg.allow_local_subprocess_fallback = bool(req.allow_local_subprocess_fallback)
        if req.idle_daily_practice_enabled is not None and hasattr(cfg, "idle_daily_practice_enabled"):
            cfg.idle_daily_practice_enabled = bool(req.idle_daily_practice_enabled)

        return await get_sandbox_status()

    @router.get("/api/sandbox/workspace")
    async def get_sandbox_workspace(
        subdir: Optional[str] = None,
        file: Optional[str] = None,
    ):
        _, executor, _, _ = _ctx()
        try:
            if file:
                content = executor.workspace.read_text(file)
                return {
                    "status": "ok",
                    "file": file,
                    "content": content,
                    "stats": executor.workspace.stats(),
                }
            files = executor.workspace.list_files(subdir=subdir)
            return {
                "status": "ok",
                "subdir": subdir or "",
                "files": files,
                "stats": executor.workspace.stats(),
            }
        except WorkspaceError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.delete("/api/sandbox/workspace")
    async def clear_sandbox_workspace(
        subdir: Optional[str] = None,
        file: Optional[str] = None,
    ):
        _, executor, _, _ = _ctx()
        try:
            if file:
                removed = executor.workspace.delete_file(file)
                return {"status": "ok", "removed": removed, "file": file, "stats": executor.workspace.stats()}
            res = executor.workspace.clear(subdir=subdir)
            return {"status": "ok", **res, "stats": executor.workspace.stats()}
        except WorkspaceError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/api/sandbox/validate")
    async def validate_sandbox_source(req: SandboxValidateRequest):
        _, executor, _, _ = _ctx()
        if req.kind == "rpy":
            res = executor.validate_rpy(
                req.source,
                filename=req.filename,
                run_py27_check=req.run_py27_check,
            )
        elif req.kind == "yaml":
            res = executor.validate_yaml(req.source)
        else:
            res = executor.validate_mini_mcp(req.source)
        return {"status": "ok", "kind": req.kind, "validation": res.to_dict()}

    @router.post("/api/sandbox/run")
    async def run_sandbox_code(req: SandboxRunRequest):
        deps, executor, _, _ = _ctx()
        profile = _get_security_profile(deps)
        enabled = bool(getattr(executor.cfg, "enabled", False))
        if profile not in ("DEVELOPER", "UNRESTRICTED") or not enabled:
            raise HTTPException(
                status_code=403,
                detail="Запуск кода в песочнице заблокирован (требуется профиль DEVELOPER и sandbox.enabled=true)",
            )
        res = await executor.run_python(
            req.script_rel_path,
            code=req.code,
            pytest_mode=req.pytest_mode,
            timeout_seconds=req.timeout_seconds,
            allow_network=req.allow_network,
            allow_gpus=req.allow_gpus,
            hitl_approved=req.hitl_approved,
        )
        return {"status": "ok", "result": res.to_dict()}

    @router.get("/api/sandbox/curriculum")
    async def get_curriculum_graph():
        _, _, progression, _ = _ctx()
        graph = await progression.get_holy_graph()
        journal = await progression.get_journal(limit=25)
        return {"status": "ok", **graph, "journal": journal}

    @router.post("/api/sandbox/curriculum/override")
    async def set_curriculum_override(req: CurriculumOverrideRequest):
        _, _, progression, _ = _ctx()
        try:
            state = await progression.set_manual_override(req.level)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        graph = await progression.get_holy_graph()
        return {"status": "ok", "state": state, "graph": graph}

    @router.post("/api/sandbox/curriculum/{node_id}/unlock")
    async def unlock_curriculum_node(node_id: str):
        _, _, progression, _ = _ctx()
        try:
            graph = await progression.unlock_node(node_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        return {"status": "ok", "node_id": node_id, "graph": graph}

    @router.post("/api/sandbox/curriculum/propose")
    async def propose_curriculum_project(req: ProposeProjectRequest):
        _, _, progression, _ = _ctx()
        try:
            res = await progression.propose_custom_project(
                req.title,
                req.description,
                prerequisites=req.prerequisites,
                ring=req.ring,
                min_level=req.min_level,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"status": "ok", **res}

    @router.post("/api/sandbox/curriculum/{node_id}/submit")
    async def submit_curriculum_project(node_id: str, req: Optional[SubmitProjectRequest] = None):
        _, _, progression, _ = _ctx()
        try:
            res = await progression.submit_for_review(
                node_id,
                test_summary=(req.test_summary if req else "pytest passed"),
            )
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        return {"status": "ok", **res}

    @router.post("/api/sandbox/curriculum/{node_id}/review")
    async def review_curriculum_project(node_id: str, req: PeerReviewRequest):
        _, _, progression, _ = _ctx()
        try:
            res = await progression.peer_review_project(
                node_id,
                verdict=req.verdict,
                comment=req.comment,
                reviewer=req.reviewer,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"status": "ok", **res}

    @router.post("/api/sandbox/idle-practice")
    async def trigger_idle_sandbox_practice():
        deps, executor, progression, _ = _ctx()
        diary_dir = _dep_get(deps, "diary_dir")
        if diary_dir is None:
            cfg = _dep_get(deps, "config")
            mem = getattr(cfg, "memory", None) if cfg is not None else None
            if mem is not None and hasattr(mem, "get_resolved_diary_dir"):
                diary_dir = mem.get_resolved_diary_dir()
        res = await progression.run_idle_practice(
            executor=executor,
            diary_dir=Path(diary_dir) if diary_dir else None,
        )
        return {"status": "ok", **res}

    @router.get("/api/sandbox/artifacts")
    async def list_sandbox_artifacts(
        status: Optional[str] = None,
        artifact_type: Optional[str] = None,
        limit: int = Query(default=60, ge=1, le=200),
    ):
        _, _, _, artifacts = _ctx()
        items = await artifacts.list_artifacts(
            status=status,
            artifact_type=artifact_type,
            limit=limit,
        )
        return {"status": "ok", "count": len(items), "artifacts": items}

    @router.post("/api/sandbox/artifacts")
    async def create_sandbox_artifact(req: RegisterArtifactRequest):
        _, executor, _, artifacts = _ctx()
        ast_dict: Dict[str, Any] = {}
        if req.artifact_type in ("rpy_widget", "rpy_minigame"):
            v = executor.validate_rpy(req.content, filename=req.filename)
            ast_dict = v.to_dict()
            if not v.valid:
                raise HTTPException(
                    status_code=400,
                    detail={"message": "AST/Py2.7 валидация не пройдена", "errors": v.errors},
                )
        elif req.artifact_type == "yaml_recipe":
            v = executor.validate_yaml(req.content)
            ast_dict = v.to_dict()
            if not v.valid:
                raise HTTPException(
                    status_code=400,
                    detail={"message": "YAML валидация не пройдена", "errors": v.errors},
                )
        elif req.artifact_type == "mini_mcp":
            v = executor.validate_mini_mcp(req.content)
            ast_dict = v.to_dict()
            if not v.valid:
                raise HTTPException(
                    status_code=400,
                    detail={"message": "Mini-MCP AST валидация не пройдена", "errors": v.errors},
                )
        try:
            item = await artifacts.register_artifact(
                artifact_type=req.artifact_type,
                title=req.title,
                filename=req.filename,
                content=req.content,
                summary=req.summary,
                ast_report=ast_dict,
                diff_text=req.diff_text,
                node_id=req.node_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"status": "ok", "artifact": item}

    @router.post("/api/sandbox/artifacts/{artifact_id}/approve")
    async def approve_sandbox_artifact(artifact_id: str, req: Optional[ArtifactDecisionRequest] = None):
        _, _, _, artifacts = _ctx()
        try:
            item = await artifacts.approve_artifact(
                artifact_id,
                approved_by=(req.approved_by if req else "dashboard"),
            )
        except KeyError:
            raise HTTPException(status_code=404, detail="Артефакт не найден")
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        return {"status": "ok", "artifact": item}

    @router.post("/api/sandbox/artifacts/{artifact_id}/reject")
    async def reject_sandbox_artifact(artifact_id: str, req: Optional[ArtifactDecisionRequest] = None):
        _, _, _, artifacts = _ctx()
        try:
            item = await artifacts.reject_artifact(
                artifact_id,
                reason=(req.reason if req else ""),
            )
        except KeyError:
            raise HTTPException(status_code=404, detail="Артефакт не найден")
        return {"status": "ok", "artifact": item}

    @router.post("/api/sandbox/artifacts/{artifact_id}/quarantine")
    async def quarantine_sandbox_artifact(artifact_id: str, req: Optional[ArtifactDecisionRequest] = None):
        _, _, _, artifacts = _ctx()
        try:
            item = await artifacts.quarantine_artifact(
                artifact_id,
                reason=(req.reason if req else ""),
            )
        except KeyError:
            raise HTTPException(status_code=404, detail="Артефакт не найден")
        return {"status": "ok", "artifact": item}

    @router.get("/api/sandbox/artifacts/{artifact_id}/patch")
    async def download_sandbox_patch(artifact_id: str):
        _, _, _, artifacts = _ctx()
        item = await artifacts.get_artifact(artifact_id)
        if item is None:
            raise HTTPException(status_code=404, detail="Артефакт не найден")
        patch_body = item.get("diff_text") or item.get("content") or ""
        safe_fname = Path(str(item.get("filename") or f"{artifact_id}.patch")).name
        if item.get("artifact_type") == "core_patch_diff" and not safe_fname.endswith(".patch"):
            safe_fname = f"{Path(safe_fname).stem}.patch"
        return PlainTextResponse(
            content=patch_body,
            headers={"Content-Disposition": f'attachment; filename="{safe_fname}"'},
        )

    @router.get("/api/sandbox/creations/manifest")
    async def get_creations_manifest():
        _, _, _, artifacts = _ctx()
        items = await artifacts.get_creations_manifest()
        return {"status": "ok", "count": len(items), "creations": items}

    @router.get("/api/sandbox/creations/download")
    async def download_creation(
        id: str = Query(..., min_length=1, max_length=64),
        raw: bool = Query(default=False),
    ):
        _, _, _, artifacts = _ctx()
        item = await artifacts.get_artifact(id)
        if item is None:
            raise HTTPException(status_code=404, detail="Творение не найдено")
        if item.get("artifact_type") not in ("rpy_widget", "rpy_minigame"):
            raise HTTPException(status_code=400, detail="Артефакт не является MAS-творением")
        if item.get("status") not in ("approved", "installed"):
            raise HTTPException(status_code=403, detail="Творение не одобрено или находится в карантине")
        if raw:
            safe_fname = Path(str(item["filename"])).name
            return PlainTextResponse(
                content=item.get("content") or "",
                headers={"Content-Disposition": f'attachment; filename="{safe_fname}"'},
            )
        return {
            "status": "ok",
            "id": item["id"],
            "title": item["title"],
            "filename": item["filename"],
            "sha256": item["sha256"],
            "artifact_status": item["status"],
            "content": item.get("content") or "",
        }

    @router.post("/api/sandbox/creations/{artifact_id}/report_boot")
    async def report_creation_boot(artifact_id: str, req: BootReportRequest):
        _, _, progression, artifacts = _ctx()
        try:
            item = await artifacts.report_boot_status(
                artifact_id,
                status=req.status,
                traceback_tail=req.traceback_tail,
                quarantined_file=req.quarantined_file,
            )
        except KeyError:
            raise HTTPException(status_code=404, detail="Творение не найдено")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        xp_awarded = 0
        if req.status == "ok":
            state = await progression.award_xp(
                50,
                reason="creation_boot_ok",
                node_id=item.get("node_id") or "",
                summary=f"Творение «{item['title']}» успешно загружено в MAS",
            )
            xp_awarded = int(state.get("xp_awarded") or 0)

        return {"status": "ok", "artifact": item, "xp_awarded": xp_awarded}

    return router
