"""Isolated narrow Docker socket worker (no direct docker.sock exposure in main backend)."""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional
import uuid

from fastapi import FastAPI, Header, HTTPException
import httpx
from pydantic import BaseModel, Field

logger = logging.getLogger("monika.sandbox.socket_worker")

DEFAULT_SANDBOX_IMAGE = "monika-sandbox-py:latest"
DEFAULT_NETWORK_NAME = "monika-sandbox-net"
MAX_ALLOWED_TIMEOUT_SECONDS = 60
MAX_ALLOWED_MEMORY_MB = 2048
MAX_OUTPUT_BYTES = 32768

_SAFE_REL_PATH_RE = re.compile(r"^[A-Za-z0-9_./-]{1,200}$")


class SocketWorkerError(Exception):
    """Raised when the isolated Docker socket worker rejects or fails a sandbox run."""


class WorkerRunRequest(BaseModel):
    script_rel_path: str
    host_monika_lab_path: str
    memory_mb: int = 512
    cpus: float = 1.0
    pids_limit: int = 64
    timeout_seconds: int = 30
    allow_network: bool = False
    pytest_mode: bool = False
    allow_gpus: bool = False


class WorkerRunResponse(BaseModel):
    ok: bool
    exit_code: int = 0
    stdout: str = ""
    stderr: str = ""
    duration_ms: float = 0.0
    timed_out: bool = False
    container_name: str = ""
    docker_cmd: List[str] = Field(default_factory=list)
    error: Optional[str] = None


def _validate_rel_path(rel_path: str) -> str:
    norm = str(rel_path or "").strip().replace("\\", "/")
    if (
        not norm
        or norm.startswith("/")
        or ".." in norm.split("/")
        or not _SAFE_REL_PATH_RE.fullmatch(norm)
    ):
        raise ValueError(f"Unsafe script_rel_path: {rel_path!r}")
    return norm


def build_docker_run_command(
    *,
    image: str,
    host_monika_lab_path: str,
    script_rel_path: str,
    container_name: str,
    memory_mb: int = 512,
    cpus: float = 1.0,
    pids_limit: int = 64,
    timeout_seconds: int = 30,
    allow_network: bool = False,
    pytest_mode: bool = False,
    allow_gpus: bool = False,
) -> List[str]:
    """Build the hardened ephemeral `docker run --rm` argument list."""
    clean_rel = _validate_rel_path(script_rel_path)
    host_path = str(host_monika_lab_path or "").strip()
    if not host_path:
        raise ValueError("host_monika_lab_path is required")
    pinned_image = str(image or DEFAULT_SANDBOX_IMAGE).strip() or DEFAULT_SANDBOX_IMAGE

    mem = max(128, min(int(memory_mb), MAX_ALLOWED_MEMORY_MB))
    cpu_val = max(0.25, min(float(cpus), 4.0))
    pids = max(16, min(int(pids_limit), 256))
    timeout = max(1, min(int(timeout_seconds), MAX_ALLOWED_TIMEOUT_SECONDS))
    network_arg = DEFAULT_NETWORK_NAME if allow_network else "none"

    cmd: List[str] = [
        "docker",
        "run",
        "--rm",
        "--name",
        container_name,
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--user=65534:65534",
        f"--memory={mem}m",
        f"--memory-swap={mem}m",
        f"--cpus={cpu_val}",
        f"--pids-limit={pids}",
        "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=64m",
        f"--network={network_arg}",
    ]
    if allow_gpus:
        cmd.extend(["--gpus", "all"])
    cmd.extend([
        "-v",
        f"{host_path}:/workspace:rw",
        "-w",
        "/workspace",
        pinned_image,
        "python",
        "/opt/runner/exec_entry.py",
        clean_rel,
        "--timeout",
        str(timeout),
    ])
    if pytest_mode:
        cmd.append("--pytest")
    return cmd


def _cap_text(text: str, limit: int = MAX_OUTPUT_BYTES) -> str:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= limit:
        return text
    suffix = b"\n...[truncated]"
    return (raw[: max(0, limit - len(suffix))] + suffix).decode("utf-8", errors="replace")


class DockerSocketWorkerService:
    """Isolated sidecar service that owns the narrow `docker run --rm` boundary."""

    def __init__(
        self,
        *,
        allowed_image: str = DEFAULT_SANDBOX_IMAGE,
        max_memory_mb: int = 512,
        worker_allow_gpus: bool = False,
        worker_allow_network: bool = False,
    ) -> None:
        self.allowed_image = str(allowed_image or DEFAULT_SANDBOX_IMAGE).strip()
        self.max_memory_mb = max(128, min(int(max_memory_mb), MAX_ALLOWED_MEMORY_MB))
        self.worker_allow_gpus = bool(worker_allow_gpus)
        self.worker_allow_network = bool(worker_allow_network)

    async def execute_run(self, req: WorkerRunRequest) -> WorkerRunResponse:
        if req.allow_gpus and not self.worker_allow_gpus:
            raise SocketWorkerError("GPU passthrough is disabled by socket-worker policy")
        if req.allow_network and not self.worker_allow_network:
            raise SocketWorkerError("Network mode is disabled by socket-worker policy")

        effective_mem = min(int(req.memory_mb), self.max_memory_mb)
        timeout = max(1, min(int(req.timeout_seconds), MAX_ALLOWED_TIMEOUT_SECONDS))
        cid = f"monika-sbx-{uuid.uuid4().hex[:12]}"
        cmd = build_docker_run_command(
            image=self.allowed_image,
            host_monika_lab_path=req.host_monika_lab_path,
            script_rel_path=req.script_rel_path,
            container_name=cid,
            memory_mb=effective_mem,
            cpus=req.cpus,
            pids_limit=req.pids_limit,
            timeout_seconds=timeout,
            allow_network=bool(req.allow_network and self.worker_allow_network),
            pytest_mode=bool(req.pytest_mode),
            allow_gpus=bool(req.allow_gpus and self.worker_allow_gpus),
        )

        t0 = time.perf_counter()
        timed_out = False
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=float(timeout + 5))
            rc = int(proc.returncode or 0)
        except asyncio.TimeoutError:
            timed_out = True
            rc = 124
            try:
                kill_proc = await asyncio.create_subprocess_exec(
                    "docker", "kill", cid,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(kill_proc.wait(), timeout=5.0)
            except Exception:
                pass
            try:
                proc.kill()
            except Exception:
                pass
            stdout_b, stderr_b = await proc.communicate()

        duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        raw_out = (stdout_b or b"").decode("utf-8", errors="replace").strip()
        raw_err = (stderr_b or b"").decode("utf-8", errors="replace").strip()

        # Parse structured JSON output from `/opt/runner/exec_entry.py` if present
        parsed: Optional[Dict[str, Any]] = None
        if raw_out:
            last_line = raw_out.splitlines()[-1].strip()
            if last_line.startswith("{") and last_line.endswith("}"):
                try:
                    candidate = json.loads(last_line)
                    if isinstance(candidate, dict) and "exit_code" in candidate:
                        parsed = candidate
                except json.JSONDecodeError:
                    parsed = None

        if parsed is not None:
            return WorkerRunResponse(
                ok=bool(parsed.get("ok")) and not timed_out,
                exit_code=int(parsed.get("exit_code", rc)),
                stdout=_cap_text(str(parsed.get("stdout") or "")),
                stderr=_cap_text(str(parsed.get("stderr") or raw_err)),
                duration_ms=float(parsed.get("duration_ms") or duration_ms),
                timed_out=bool(parsed.get("timed_out") or timed_out),
                container_name=cid,
                docker_cmd=cmd,
            )

        return WorkerRunResponse(
            ok=(rc == 0 and not timed_out),
            exit_code=rc,
            stdout=_cap_text(raw_out),
            stderr=_cap_text(raw_err),
            duration_ms=duration_ms,
            timed_out=timed_out,
            container_name=cid,
            docker_cmd=cmd,
        )


def create_socket_worker_app(
    service: Optional[DockerSocketWorkerService] = None,
    *,
    auth_token: Optional[str] = None,
) -> FastAPI:
    svc = service or DockerSocketWorkerService(
        allowed_image=os.getenv("MONIKA_SANDBOX_IMAGE", DEFAULT_SANDBOX_IMAGE),
        max_memory_mb=int(os.getenv("MONIKA_SANDBOX_MEMORY_MB", "512") or "512"),
        worker_allow_gpus=os.getenv("MONIKA_SANDBOX_ALLOW_GPUS", "").lower() in ("1", "true", "yes"),
        worker_allow_network=os.getenv("MONIKA_SANDBOX_ALLOW_NETWORK", "").lower() in ("1", "true", "yes"),
    )
    expected_token = (
        auth_token
        if auth_token is not None
        else os.getenv("MONIKA_SANDBOX_SOCKET_WORKER_TOKEN", "").strip()
    )

    app = FastAPI(title="Monika Isolated Docker Socket Worker", version="1.0.0")

    def _verify_auth(authorization: Optional[str]) -> None:
        if not expected_token:
            return
        supplied = ""
        if authorization and authorization.lower().startswith("bearer "):
            supplied = authorization[7:].strip()
        if not supplied or not hmac.compare_digest(supplied, expected_token):
            raise HTTPException(status_code=401, detail="Unauthorized socket-worker token")

    @app.get("/health")
    async def health() -> Dict[str, Any]:
        return {
            "status": "ok",
            "allowed_image": svc.allowed_image,
            "max_memory_mb": svc.max_memory_mb,
            "allow_gpus": svc.worker_allow_gpus,
            "allow_network": svc.worker_allow_network,
        }

    @app.post("/run", response_model=WorkerRunResponse)
    async def run_sandbox(
        req: WorkerRunRequest,
        authorization: Optional[str] = Header(default=None),
    ) -> WorkerRunResponse:
        _verify_auth(authorization)
        try:
            return await svc.execute_run(req)
        except (ValueError, SocketWorkerError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return app


class SocketWorkerClient:
    """Async HTTP client used by `SandboxExecutor` instead of touching `/var/run/docker.sock`."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:23340",
        *,
        token: str = "",
        timeout_seconds: float = 70.0,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        self.base_url = str(base_url or "http://127.0.0.1:23340").rstrip("/")
        self.token = str(token or "").strip()
        self.timeout_seconds = max(5.0, float(timeout_seconds))
        self.transport = transport

    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    async def health(self) -> Dict[str, Any]:
        async with httpx.AsyncClient(
            base_url=self.base_url,
            timeout=5.0,
            transport=self.transport,
        ) as client:
            resp = await client.get("/health", headers=self._headers())
            resp.raise_for_status()
            return dict(resp.json())

    async def run(self, req: WorkerRunRequest) -> WorkerRunResponse:
        async with httpx.AsyncClient(
            base_url=self.base_url,
            timeout=self.timeout_seconds,
            transport=self.transport,
        ) as client:
            resp = await client.post("/run", json=req.model_dump(), headers=self._headers())
            if resp.status_code >= 400:
                detail = resp.text
                try:
                    detail = resp.json().get("detail", detail)
                except Exception:
                    pass
                raise SocketWorkerError(f"Socket worker rejected request ({resp.status_code}): {detail}")
            return WorkerRunResponse(**resp.json())


def main() -> None:
    import uvicorn

    host = os.getenv("MONIKA_SOCKET_WORKER_HOST", "127.0.0.1")
    port = int(os.getenv("MONIKA_SOCKET_WORKER_PORT", "23340") or "23340")
    uvicorn.run(create_socket_worker_app(), host=host, port=port)


if __name__ == "__main__":
    main()
