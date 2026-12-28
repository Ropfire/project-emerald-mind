"""Universal isolated sandbox executor (Docker socket-worker / AST-only / opt-in local subprocess)."""
from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional

from backend.observability.trace_context import get_current_trace
from backend.sandbox.ast_validator import (
    MiniMcpValidator,
    RpyAstValidator,
    ValidationResult,
    YamlRecipeValidator,
)
from backend.sandbox.socket_worker import SocketWorkerClient, SocketWorkerError, WorkerRunRequest
from backend.sandbox.workspace import MonikaLabWorkspace, WorkspaceError

try:
    import psutil  # type: ignore
except Exception:  # pragma: no cover - psutil optional in minimal envs
    psutil = None  # type: ignore

MAX_OUTPUT_BYTES = 32768


@dataclass
class SandboxExecutionResult:
    ok: bool
    mode: str
    status: str
    exit_code: Optional[int] = None
    stdout: str = ""
    stderr: str = ""
    duration_ms: float = 0.0
    timed_out: bool = False
    error: Optional[str] = None
    ast_report: Optional[Dict[str, Any]] = None
    warnings: List[str] = field(default_factory=list)
    docker_cmd: Optional[List[str]] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _cap_bytes_str(raw: bytes, limit: int = MAX_OUTPUT_BYTES) -> str:
    if not raw:
        return ""
    if len(raw) <= limit:
        return raw.decode("utf-8", errors="replace")
    suffix = b"\n...[truncated]"
    return (raw[: max(0, limit - len(suffix))] + suffix).decode("utf-8", errors="replace")


def _check_windows_wslconfig() -> List[str]:
    if not sys.platform.startswith("win"):
        return []
    wsl_cfg = Path.home() / ".wslconfig"
    if not wsl_cfg.is_file():
        return [
            "Рекомендация для Windows Docker Desktop: создайте ~/.wslconfig "
            "с `memory=2GB` и `autoMemoryReclaim=dropcache`."
        ]
    try:
        content = wsl_cfg.read_text(encoding="utf-8", errors="replace").lower()
    except OSError:
        return []
    warnings: List[str] = []
    if "memory=" not in content or "automemoryreclaim" not in content:
        warnings.append(
            "Проверьте ~/.wslconfig: рекомендуется задать `memory=2GB` и `autoMemoryReclaim=dropcache`."
        )
    return warnings


class SandboxExecutor:
    """Executes Monika coding-arc code via isolated socket-worker, AST-only mode, or opt-in HITL fallback."""

    def __init__(
        self,
        config: Optional[Any] = None,
        workspace: Optional[MonikaLabWorkspace] = None,
        worker_client: Optional[SocketWorkerClient] = None,
        rpy_validator: Optional[RpyAstValidator] = None,
        yaml_validator: Optional[YamlRecipeValidator] = None,
        mcp_validator: Optional[MiniMcpValidator] = None,
    ) -> None:
        if config is None:
            from backend.config import config as global_config

            config = global_config
        self._root_config = config
        self.cfg = getattr(config, "sandbox", config)
        self.workspace = workspace or MonikaLabWorkspace(
            lab_root=(getattr(self.cfg, "lab_dir", "") or None),
            host_monika_lab_path=(getattr(self.cfg, "host_monika_lab_path", "") or None),
            max_mb=float(getattr(self.cfg, "max_lab_mb", 100) or 100),
        )
        self.worker_client = worker_client or SocketWorkerClient(
            base_url=str(getattr(self.cfg, "socket_worker_url", "http://127.0.0.1:23340")),
            token=str(getattr(self.cfg, "socket_worker_token", "") or ""),
            timeout_seconds=float(getattr(self.cfg, "max_timeout_seconds", 60) or 60) + 10.0,
        )
        self.rpy_validator = rpy_validator or RpyAstValidator(
            py27_executable=(getattr(self.cfg, "py27_executable", "") or None)
        )
        self.yaml_validator = yaml_validator or YamlRecipeValidator()
        self.mcp_validator = mcp_validator or MiniMcpValidator()
        max_conc = max(1, int(getattr(self.cfg, "max_concurrent", 1) or 1))
        self._semaphore = asyncio.Semaphore(max_conc)

    def preflight_check(
        self,
        *,
        allow_network: bool = False,
        allow_gpus: bool = False,
        hitl_approved: bool = False,
        platform_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Verify RAM, swap, GPU policy, Windows egress fail-closed policy, and HITL gates."""
        plat = str(platform_name or sys.platform).lower()
        warnings: List[str] = _check_windows_wslconfig() if plat.startswith("win") else []

        if allow_gpus and not bool(getattr(self.cfg, "allow_gpus", False)):
            return {
                "ok": False,
                "status": "gpu_forbidden",
                "error": "GPU passthrough (--gpus) отключён политикой безопасности/VRAM (GTX 1650 защищён).",
                "warnings": warnings,
            }

        if allow_network:
            if not hitl_approved:
                return {
                    "ok": False,
                    "status": "hitl_required",
                    "error": "Сетевой режим песочницы требует явного HITL-подтверждения игрока.",
                    "warnings": warnings,
                }
            if plat.startswith("win") and not str(getattr(self.cfg, "egress_proxy_url", "") or "").strip():
                return {
                    "ok": False,
                    "status": "network_blocked",
                    "error": "Fail-closed на Windows: allow_network=True запрещён без настроенного egress_proxy_url.",
                    "warnings": warnings,
                }

        if psutil is not None:
            try:
                vm = psutil.virtual_memory()
                avail_mb = vm.available / (1024 * 1024)
                min_ram = float(getattr(self.cfg, "min_available_ram_mb", 768) or 768)
                if avail_mb < min_ram:
                    return {
                        "ok": False,
                        "status": "resource_pressure",
                        "error": f"Недостаточно свободной RAM для песочницы ({avail_mb:.0f} МБ < {min_ram:.0f} МБ).",
                        "warnings": warnings,
                    }
                sw = psutil.swap_memory()
                max_swap_pct = float(getattr(self.cfg, "max_swap_used_percent", 90.0) or 90.0)
                if sw.total > 0 and float(sw.percent) >= max_swap_pct:
                    return {
                        "ok": False,
                        "status": "resource_pressure",
                        "error": f"Высокая загрузка swap ({sw.percent:.1f}% >= {max_swap_pct:.1f}%) — запуск отложен.",
                        "warnings": warnings,
                    }
            except Exception:
                pass

        return {"ok": True, "status": "ok", "error": None, "warnings": warnings}

    async def is_worker_available(self) -> bool:
        try:
            health = await self.worker_client.health()
            return bool(health and health.get("status") == "ok")
        except Exception:
            return False

    async def resolve_mode(self) -> str:
        if await self.is_worker_available():
            return "docker"
        if bool(getattr(self.cfg, "allow_local_subprocess_fallback", False)):
            return "local_subprocess"
        return "ast_only"

    async def run_python(
        self,
        script_rel_path: str,
        *,
        code: Optional[str] = None,
        pytest_mode: bool = False,
        timeout_seconds: Optional[int] = None,
        allow_network: bool = False,
        allow_gpus: bool = False,
        hitl_approved: bool = False,
        platform_name: Optional[str] = None,
    ) -> SandboxExecutionResult:
        """Run a Python script or pytest file inside `monika_lab/` under strict isolation."""
        trace = get_current_trace()
        span_ctx = (
            trace.span(
                "sandbox.run_python",
                kind="tool",
                attributes={"script": script_rel_path, "pytest_mode": pytest_mode},
            )
            if trace is not None
            else None
        )

        def _finish(res: SandboxExecutionResult) -> SandboxExecutionResult:
            if span_ctx is not None:
                pass
            return res

        async def _execute_inner() -> SandboxExecutionResult:
            try:
                self.workspace.resolve_safe_path(script_rel_path)
            except WorkspaceError as exc:
                return SandboxExecutionResult(
                    ok=False,
                    mode="workspace",
                    status="workspace_error",
                    error=str(exc),
                )

            pre = self.preflight_check(
                allow_network=allow_network,
                allow_gpus=allow_gpus,
                hitl_approved=hitl_approved,
                platform_name=platform_name,
            )
            if not pre["ok"]:
                return SandboxExecutionResult(
                    ok=False,
                    mode="preflight",
                    status=str(pre["status"]),
                    error=pre.get("error"),
                    warnings=list(pre.get("warnings") or []),
                )

            if code is not None:
                try:
                    self.workspace.write_text(script_rel_path, code)
                except WorkspaceError as exc:
                    return SandboxExecutionResult(
                        ok=False,
                        mode="workspace",
                        status="workspace_error",
                        error=str(exc),
                    )

            warnings = list(pre.get("warnings") or [])
            effective_timeout = max(
                1,
                min(
                    int(timeout_seconds or getattr(self.cfg, "timeout_seconds", 30) or 30),
                    int(getattr(self.cfg, "max_timeout_seconds", 60) or 60),
                ),
            )

            mode = await self.resolve_mode()
            if mode == "ast_only":
                return SandboxExecutionResult(
                    ok=False,
                    mode="ast_only",
                    status="docker_unavailable",
                    error=(
                        "Docker socket-worker недоступен, а локальный подпроцесс выключен (fail-closed). "
                        "Доступна статическая проверка `.rpy` и YAML."
                    ),
                    warnings=warnings,
                )

            if mode == "local_subprocess":
                warnings.append(
                    "ВНИМАНИЕ: используется локальный подпроцесс Python без Docker-изоляции сети и ФС!"
                )
                if not hitl_approved:
                    return SandboxExecutionResult(
                        ok=False,
                        mode="local_subprocess",
                        status="hitl_required",
                        error="Локальный подпроцесс без Docker требует явного HITL-подтверждения на каждый запуск.",
                        warnings=warnings,
                    )
                return await self._run_local_subprocess(
                    script_rel_path,
                    pytest_mode=pytest_mode,
                    timeout_seconds=min(effective_timeout, 20),
                    warnings=warnings,
                )

            # Docker mode via isolated socket-worker
            async with self._semaphore:
                self.workspace.sanitize_special_files()
                self.workspace.ensure_ownership(65534, 65534)
                try:
                    req = WorkerRunRequest(
                        script_rel_path=script_rel_path.replace("\\", "/"),
                        host_monika_lab_path=self.workspace.host_monika_lab_path,
                        memory_mb=int(getattr(self.cfg, "memory_mb", 512) or 512),
                        cpus=float(getattr(self.cfg, "cpus", 1.0) or 1.0),
                        pids_limit=int(getattr(self.cfg, "pids_limit", 64) or 64),
                        timeout_seconds=effective_timeout,
                        allow_network=bool(allow_network and hitl_approved),
                        pytest_mode=bool(pytest_mode),
                        allow_gpus=False,
                    )
                    resp = await self.worker_client.run(req)
                except SocketWorkerError as exc:
                    return SandboxExecutionResult(
                        ok=False,
                        mode="docker",
                        status="worker_error",
                        error=str(exc),
                        warnings=warnings,
                    )
                finally:
                    try:
                        self.workspace.sanitize_special_files()
                    except WorkspaceError:
                        pass

            return SandboxExecutionResult(
                ok=bool(resp.ok),
                mode="docker",
                status="ok" if resp.ok else ("timed_out" if resp.timed_out else "failed"),
                exit_code=resp.exit_code,
                stdout=resp.stdout,
                stderr=resp.stderr,
                duration_ms=resp.duration_ms,
                timed_out=resp.timed_out,
                error=resp.error,
                warnings=warnings,
                docker_cmd=list(resp.docker_cmd or []),
            )

        if span_ctx is not None:
            with span_ctx as sp:
                result = await _execute_inner()
                sp.set_attribute("mode", result.mode)
                sp.set_attribute("status", result.status)
                sp.set_attribute("ok", result.ok)
                if not result.ok:
                    sp.set_status("error", result.error or result.status)
                return _finish(result)
        return _finish(await _execute_inner())

    async def _run_local_subprocess(
        self,
        script_rel_path: str,
        *,
        pytest_mode: bool,
        timeout_seconds: int,
        warnings: List[str],
    ) -> SandboxExecutionResult:
        async with self._semaphore:
            self.workspace.sanitize_special_files()
            target = self.workspace.resolve_safe_path(script_rel_path)
            if not target.is_file():
                return SandboxExecutionResult(
                    ok=False,
                    mode="local_subprocess",
                    status="not_found",
                    error=f"Файл не найден: {script_rel_path}",
                    warnings=warnings,
                )
            cmd = (
                [sys.executable, "-m", "pytest", str(target), "-q", "--tb=short"]
                if pytest_mode
                else [sys.executable, "-I", str(target)]
            )
            clean_env = {
                "PATH": os.environ.get("PATH", ""),
                "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
                "TEMP": str(self.workspace.root / "outputs"),
                "TMP": str(self.workspace.root / "outputs"),
                "MPLBACKEND": "Agg",
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONIOENCODING": "utf-8",
                "PYTHONPATH": str(self.workspace.root),
            }
            t0 = time.perf_counter()
            timed_out = False

            def _run_sync() -> tuple[int, str, str, bool]:
                try:
                    proc = subprocess.run(
                        cmd,
                        cwd=str(self.workspace.root),
                        env=clean_env,
                        capture_output=True,
                        timeout=timeout_seconds,
                    )
                    return int(proc.returncode), _cap_bytes_str(proc.stdout), _cap_bytes_str(proc.stderr), False
                except subprocess.TimeoutExpired as exc:
                    return (
                        124,
                        _cap_bytes_str(exc.stdout or b""),
                        _cap_bytes_str((exc.stderr or b"") + b"\nTimeoutError"),
                        True,
                    )

            rc, out, err, timed_out = await asyncio.to_thread(_run_sync)
            self.workspace.sanitize_special_files()
            dur = round((time.perf_counter() - t0) * 1000.0, 2)
            return SandboxExecutionResult(
                ok=(rc == 0 and not timed_out),
                mode="local_subprocess",
                status="ok" if (rc == 0 and not timed_out) else ("timed_out" if timed_out else "failed"),
                exit_code=rc,
                stdout=out,
                stderr=err,
                duration_ms=dur,
                timed_out=timed_out,
                warnings=warnings,
            )

    def validate_rpy(
        self,
        source: str,
        filename: str = "em_creation_widget.rpy",
        *,
        run_py27_check: bool = True,
    ) -> ValidationResult:
        return self.rpy_validator.validate(source, filename=filename, run_py27_check=run_py27_check)

    def validate_yaml(self, yaml_text: str) -> ValidationResult:
        return self.yaml_validator.validate(yaml_text)

    def validate_mini_mcp(self, source: str) -> ValidationResult:
        return self.mcp_validator.validate(source)

    def status_snapshot(self) -> Dict[str, Any]:
        return {
            "enabled": bool(getattr(self.cfg, "enabled", False)),
            "image": str(getattr(self.cfg, "image", "monika-sandbox-py:latest")),
            "socket_worker_url": str(getattr(self.cfg, "socket_worker_url", "")),
            "memory_mb": int(getattr(self.cfg, "memory_mb", 512) or 512),
            "max_concurrent": int(getattr(self.cfg, "max_concurrent", 1) or 1),
            "allow_gpus": bool(getattr(self.cfg, "allow_gpus", False)),
            "allow_network": bool(getattr(self.cfg, "allow_network", False)),
            "allow_local_subprocess_fallback": bool(getattr(self.cfg, "allow_local_subprocess_fallback", False)),
            "workspace": self.workspace.stats(),
        }
