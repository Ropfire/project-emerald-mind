"""Hardened in-container runner for Monika isolated sandbox."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", line_buffering=True)

MAX_OUTPUT_BYTES = 32768
DEFAULT_TIMEOUT_SECONDS = 30
MAX_TIMEOUT_SECONDS = 60
WORKSPACE_ROOT = Path(os.getenv("MONIKA_SANDBOX_WORKSPACE", "/workspace")).resolve(strict=False)


def _apply_posix_rlimits(timeout_seconds: int) -> None:
    if os.name != "posix":
        return
    try:
        import resource

        cpu_limit = max(2, min(int(timeout_seconds) + 2, MAX_TIMEOUT_SECONDS + 5))
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_limit, cpu_limit))
        # Disallow core dumps and restrict max created file size to 16 MiB
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        resource.setrlimit(resource.RLIMIT_FSIZE, (16 * 1024 * 1024, 16 * 1024 * 1024))
        resource.setrlimit(resource.RLIMIT_NOFILE, (256, 256))
    except Exception:
        pass


def _resolve_target(rel_path: str, workspace_root: Path) -> Path:
    raw = str(rel_path or "").strip().replace("\\", "/")
    if not raw or "\x00" in raw or raw.startswith("/") or ":" in raw.split("/", 1)[0]:
        raise ValueError(f"Unsafe script path: {rel_path!r}")
    parts = [p for p in raw.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise ValueError(f"Path traversal not allowed: {rel_path!r}")
    candidate = workspace_root.joinpath(*parts)
    if candidate.is_symlink():
        raise ValueError(f"Symlink target rejected: {rel_path!r}")
    resolved = candidate.resolve(strict=False)
    if not resolved.is_relative_to(workspace_root):
        raise ValueError(f"Escaped workspace root: {rel_path!r}")
    if not resolved.is_file():
        raise FileNotFoundError(f"Target script not found: {rel_path!r}")
    return resolved


def _cap_bytes(raw: bytes, limit: int = MAX_OUTPUT_BYTES) -> str:
    if not raw:
        return ""
    if len(raw) <= limit:
        return raw.decode("utf-8", errors="replace")
    suffix = b"\n...[truncated]"
    head = raw[: max(0, limit - len(suffix))]
    return (head + suffix).decode("utf-8", errors="replace")


def _clean_child_env(workspace_root: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": "/tmp",
        "TMPDIR": "/tmp",
        "MPLBACKEND": "Agg",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONPATH": str(workspace_root),
    }


def run_target(
    rel_path: str,
    *,
    pytest_mode: bool = False,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    workspace_root: Path = WORKSPACE_ROOT,
) -> dict:
    timeout = max(1, min(int(timeout_seconds), MAX_TIMEOUT_SECONDS))
    target = _resolve_target(rel_path, workspace_root)
    cmd = (
        [sys.executable, "-m", "pytest", str(target), "-q", "--tb=short"]
        if pytest_mode
        else [sys.executable, "-I", str(target)]
    )
    t0 = time.perf_counter()
    timed_out = False
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(workspace_root),
            env=_clean_child_env(workspace_root),
            capture_output=True,
            timeout=timeout,
            preexec_fn=(lambda: _apply_posix_rlimits(timeout)) if os.name == "posix" else None,
        )
        exit_code = int(proc.returncode)
        stdout = _cap_bytes(proc.stdout)
        stderr = _cap_bytes(proc.stderr)
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        exit_code = 124
        stdout = _cap_bytes(exc.stdout or b"")
        stderr = _cap_bytes((exc.stderr or b"") + f"\nTimeoutError: exceeded {timeout}s".encode("utf-8"))

    duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "ok": (exit_code == 0 and not timed_out),
        "exit_code": exit_code,
        "stdout": stdout,
        "stderr": stderr,
        "duration_ms": duration_ms,
        "timed_out": timed_out,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Monika isolated sandbox entrypoint")
    parser.add_argument("script_rel_path", help="Relative path to script or test file inside /workspace")
    parser.add_argument("--pytest", action="store_true", help="Run via pytest")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SECONDS, help="Timeout in seconds (<=60)")
    args = parser.parse_args(argv)
    try:
        payload = run_target(
            args.script_rel_path,
            pytest_mode=bool(args.pytest),
            timeout_seconds=int(args.timeout),
        )
    except Exception as exc:
        payload = {
            "ok": False,
            "exit_code": 2,
            "stdout": "",
            "stderr": f"{type(exc).__name__}: {exc}",
            "duration_ms": 0.0,
            "timed_out": False,
        }
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0 if payload.get("ok") else int(payload.get("exit_code") or 1)


if __name__ == "__main__":
    raise SystemExit(main())
