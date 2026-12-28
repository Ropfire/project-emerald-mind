"""Monika Coding Sandbox and Holy Graph workshop domain toolset (double-locked)."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple

from pydantic import Field

from backend.agent.tools.base import (
    BaseToolset,
    ToolArgsBase,
    ToolDeps,
    ToolError,
    ToolSpec,
    parse_int,
    require_str,
)
from backend.agent.tools.policies import resolve_turn_meta


class SandboxRunPythonArgs(ToolArgsBase):
    script_rel_path: str = Field(description="Относительный путь внутри monika_lab/")
    code: Optional[str] = Field(default=None, description="Опциональный исходный код для записи перед запуском")
    pytest_mode: bool = False
    timeout_seconds: Optional[int] = Field(default=None, ge=1, le=60)
    allow_network: bool = False


class SandboxValidateRpyArgs(ToolArgsBase):
    source: str
    filename: Optional[str] = Field(default="em_creation_widget.rpy", description="Имя файла вида em_creation_*.rpy")


class SandboxWriteLabArgs(ToolArgsBase):
    rel_path: str
    content: str


class SandboxReadLabArgs(ToolArgsBase):
    rel_path: str


class SandboxListLabArgs(ToolArgsBase):
    subdir: Optional[str] = None


class SandboxProposeCreationArgs(ToolArgsBase):
    title: str
    filename: str
    source: str
    kind: Literal["rpy_widget", "rpy_minigame"] = "rpy_widget"
    description: Optional[str] = None


class SandboxProposeRecipeArgs(ToolArgsBase):
    title: str
    yaml_text: str
    filename: Optional[str] = "monika_recipe.yaml"


class SandboxProposePatchArgs(ToolArgsBase):
    title: str
    target_file: str
    diff_text: str


class SandboxProposeProjectArgs(ToolArgsBase):
    title: str
    description: Optional[str] = None
    ring: int = Field(default=1, ge=0, le=3)


def _check_sandbox(_ctx: Any, deps: ToolDeps) -> Tuple[bool, str]:
    if deps.guard is not None and not all(
        deps.guard.is_allowed(act) for act in ("sandbox_run_python", "sandbox_validate_rpy")
    ):
        return False, "sandbox_disabled"
    return True, "ok"


def _resolve_sandbox_components(deps: ToolDeps) -> Tuple[Any, Any, Any]:
    from backend.sandbox.executor import SandboxExecutor

    sb = deps.resolve(deps.sandbox_provider)
    executor = None
    artifacts = None
    progression = None
    if isinstance(sb, dict):
        executor = sb.get("executor")
        artifacts = sb.get("artifacts")
        progression = sb.get("progression")
    elif sb is not None:
        executor = sb
        artifacts = getattr(sb, "artifact_registry", None)
        progression = getattr(sb, "progression", None)
    if executor is None:
        executor = SandboxExecutor()
    return executor, artifacts, progression


async def _handle_write_lab(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    from backend.sandbox.workspace import WorkspaceError

    executor, _, _ = _resolve_sandbox_components(deps)
    try:
        return executor.workspace.write_text(require_str(args, "rel_path"), str(args.get("content") or ""))
    except WorkspaceError as exc:
        raise ToolError(str(exc)) from exc


async def _handle_read_lab(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    from backend.sandbox.workspace import WorkspaceError

    executor, _, _ = _resolve_sandbox_components(deps)
    rel = require_str(args, "rel_path")
    try:
        return {"path": rel, "content": executor.workspace.read_text(rel)}
    except WorkspaceError as exc:
        raise ToolError(str(exc)) from exc


async def _handle_list_lab(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    from backend.sandbox.workspace import WorkspaceError

    executor, _, _ = _resolve_sandbox_components(deps)
    subdir = str(args.get("subdir") or "").strip() or None
    try:
        return {"files": executor.workspace.list_files(subdir=subdir), "stats": executor.workspace.stats()}
    except WorkspaceError as exc:
        raise ToolError(str(exc)) from exc


async def _handle_validate_rpy(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    executor, _, _ = _resolve_sandbox_components(deps)
    src = require_str(args, "source")
    fname = str(args.get("filename") or "em_creation_widget.rpy").strip()
    return executor.validate_rpy(src, filename=fname).to_dict()


async def _handle_run_python(args: Dict[str, Any], ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    from backend.sandbox.workspace import WorkspaceError

    executor, _, _ = _resolve_sandbox_components(deps)
    meta = resolve_turn_meta(ctx, deps.privacy_state)
    rel = require_str(args, "script_rel_path")
    try:
        res = await executor.run_python(
            rel,
            code=args.get("code") if isinstance(args.get("code"), str) else None,
            pytest_mode=bool(args.get("pytest_mode", False)),
            timeout_seconds=args.get("timeout_seconds"),
            allow_network=bool(args.get("allow_network", False)),
            hitl_approved=meta.hitl_approved,
        )
        return res.to_dict()
    except WorkspaceError as exc:
        raise ToolError(str(exc)) from exc


async def _handle_propose_creation(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    from backend.sandbox.workspace import WorkspaceError

    executor, artifacts, _ = _resolve_sandbox_components(deps)
    title = require_str(args, "title")
    fname = require_str(args, "filename")
    src = require_str(args, "source")
    kind = str(args.get("kind") or "rpy_widget").strip()
    if kind not in ("rpy_widget", "rpy_minigame"):
        kind = "rpy_widget"
    try:
        report = executor.validate_rpy(src, filename=fname)
        if not report.valid:
            return {"ok": False, "status": "ast_rejected", "ast_report": report.to_dict()}
        clean_name = Path(fname).name
        executor.workspace.write_text(f"creations_draft/{clean_name}", src)
        if artifacts is not None and hasattr(artifacts, "register_artifact"):
            rec = await artifacts.register_artifact(
                kind=kind,
                title=title,
                filename=clean_name,
                content=src,
                ast_report=report.to_dict(),
                description=str(args.get("description") or ""),
            )
            return {"ok": True, "status": "awaiting_approval", "artifact": rec, "ast_report": report.to_dict()}
        return {
            "ok": True,
            "status": "awaiting_approval",
            "kind": kind,
            "title": title,
            "filename": clean_name,
            "sha256": report.sha256,
            "ast_report": report.to_dict(),
        }
    except WorkspaceError as exc:
        raise ToolError(str(exc)) from exc


async def _handle_propose_recipe(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    from backend.sandbox.workspace import WorkspaceError

    executor, artifacts, _ = _resolve_sandbox_components(deps)
    title = require_str(args, "title")
    yaml_text = require_str(args, "yaml_text")
    fname = Path(str(args.get("filename") or "monika_recipe.yaml").strip()).name
    try:
        report = executor.validate_yaml(yaml_text)
        if not report.valid:
            return {"ok": False, "status": "yaml_rejected", "ast_report": report.to_dict()}
        executor.workspace.write_text(f"recipes_draft/{fname}", yaml_text)
        if artifacts is not None and hasattr(artifacts, "register_artifact"):
            rec = await artifacts.register_artifact(
                kind="yaml_recipe",
                title=title,
                filename=fname,
                content=yaml_text,
                ast_report=report.to_dict(),
            )
            return {"ok": True, "status": "awaiting_approval", "artifact": rec, "ast_report": report.to_dict()}
        return {"ok": True, "status": "awaiting_approval", "kind": "yaml_recipe", "title": title, "filename": fname, "sha256": report.sha256}
    except WorkspaceError as exc:
        raise ToolError(str(exc)) from exc


async def _handle_propose_patch(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    from backend.sandbox.workspace import WorkspaceError

    executor, artifacts, _ = _resolve_sandbox_components(deps)
    title = require_str(args, "title")
    target_file = require_str(args, "target_file")
    diff_text = require_str(args, "diff_text")
    fname = f"patch_{Path(target_file).stem}.patch"
    try:
        executor.workspace.write_text(f"drafts/{fname}", diff_text)
        if artifacts is not None and hasattr(artifacts, "register_artifact"):
            rec = await artifacts.register_artifact(
                kind="core_patch_diff",
                title=title,
                filename=fname,
                content=diff_text,
                description=f"Patch for {target_file}",
            )
            return {"ok": True, "status": "awaiting_approval", "artifact": rec}
        return {"ok": True, "status": "awaiting_approval", "kind": "core_patch_diff", "title": title, "target_file": target_file, "filename": fname}
    except WorkspaceError as exc:
        raise ToolError(str(exc)) from exc


async def _handle_propose_project(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    _, _, progression = _resolve_sandbox_components(deps)
    title = require_str(args, "title")
    desc = str(args.get("description") or "").strip()
    ring = max(0, min(3, parse_int(args, "ring", 1)))
    if progression is not None and hasattr(progression, "propose_custom_project"):
        proj = await progression.propose_custom_project(title=title, description=desc, ring=ring)
        return {"ok": True, "project": proj}
    return {"ok": True, "status": "proposed", "title": title, "description": desc, "ring": ring}


class SandboxToolset(BaseToolset):
    domain = "sandbox"

    def build_specs(self) -> List[ToolSpec]:
        d = self.domain
        return [
            ToolSpec("sandbox_run_python", d, "Выполнить Python-скрипт или pytest в изолированной песочнице monika_lab/ (--network=none)", _handle_run_python, SandboxRunPythonArgs, check_fn=_check_sandbox, read_only=False, mutating=True, group="sandbox"),
            ToolSpec("sandbox_validate_rpy", d, "Проверить .rpy код творения Моники через whitelist AST и парсер Python 2.7", _handle_validate_rpy, SandboxValidateRpyArgs, check_fn=_check_sandbox, group="sandbox"),
            ToolSpec("sandbox_write_lab", d, "Записать черновик кода/заметки/теста в изолированную папку monika_lab/", _handle_write_lab, SandboxWriteLabArgs, check_fn=_check_sandbox, read_only=False, mutating=True, group="sandbox"),
            ToolSpec("sandbox_read_lab", d, "Прочитать файл из изолированной папки monika_lab/", _handle_read_lab, SandboxReadLabArgs, check_fn=_check_sandbox, group="sandbox"),
            ToolSpec("sandbox_list_lab", d, "Показать файлы в изолированной папке monika_lab/", _handle_list_lab, SandboxListLabArgs, check_fn=_check_sandbox, group="sandbox"),
            ToolSpec("sandbox_propose_creation", d, "Отправить проверенный .rpy виджет/мини-игру (em_creation_*.rpy) на HITL-одобрение игроку", _handle_propose_creation, SandboxProposeCreationArgs, check_fn=_check_sandbox, read_only=False, mutating=True, group="sandbox"),
            ToolSpec("sandbox_propose_recipe", d, "Проверить и отправить пользовательский YAML-рецепт на HITL-одобрение", _handle_propose_recipe, SandboxProposeRecipeArgs, check_fn=_check_sandbox, read_only=False, mutating=True, group="sandbox"),
            ToolSpec("sandbox_propose_patch", d, "Подготовить unified .patch для ручного ревью ядра (никогда не применяется автоматически)", _handle_propose_patch, SandboxProposePatchArgs, check_fn=_check_sandbox, read_only=False, mutating=True, group="sandbox"),
            ToolSpec("sandbox_propose_project", d, "Зарегистрировать пользовательский учебный проект на карте Holy Graph", _handle_propose_project, SandboxProposeProjectArgs, check_fn=_check_sandbox, read_only=False, mutating=True, group="sandbox"),
        ]
