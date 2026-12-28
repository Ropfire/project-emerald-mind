"""Thread-based EventLoopWatchdog (mid-freeze stack capture), ThreadHealthProbe, and TaskSupervisor."""
from __future__ import annotations

import asyncio
import faulthandler
import hashlib
import io
import json
import logging
import os
import sys
import threading
import time
import traceback
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Awaitable, Callable, Deque, Dict, List, Optional

from fastapi import APIRouter, HTTPException

from backend.security.action_log import log_action

logger = logging.getLogger("monika.runtime.watchdog")


def _format_main_thread_stack(thread_id: Optional[int]) -> Tuple[str, str]:
    """Capture stack of main asyncio thread right during a freeze; highlight backend/ frames."""
    if not thread_id:
        return "", ""
    frames = sys._current_frames()
    frame = frames.get(thread_id)
    if frame is None:
        return "", ""
    extracted = traceback.extract_stack(frame)
    lines: List[str] = []
    for fs in extracted[-16:]:
        fn = str(fs.filename).replace("\\", "/")
        marker = ">> " if "/backend/" in fn else "   "
        lines.append(f"{marker}{fs.filename}:{fs.lineno} in {fs.name}: {fs.line or ''}")
    rendered = "\n".join(lines)
    stack_hash = hashlib.blake2b(rendered.encode("utf-8", errors="ignore"), digest_size=8).hexdigest()
    return rendered, stack_hash


class EventLoopWatchdog:
    """
    Lightweight daemon-thread monitor for the asyncio event loop (<0.1% CPU, 0 DB access).
    Measures real `lag_ms` mid-freeze via `call_soon_threadsafe(probe_evt.set)`.
    """

    def __init__(
        self,
        *,
        enabled: bool = True,
        probe_interval_seconds: float = 1.5,
        micro_freeze_ms: float = 1000.0,
        warning_ms: float = 3500.0,
        critical_ms: float = 15000.0,
        deadlock_ms: float = 45000.0,
        grace_period_seconds: float = 15.0,
        on_deadlock: str = "health_503",
        on_critical_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self.enabled = bool(enabled)
        self.probe_interval_seconds = max(0.02, float(probe_interval_seconds))
        self.micro_freeze_ms = float(micro_freeze_ms)
        self.warning_ms = float(warning_ms)
        self.critical_ms = float(critical_ms)
        self.deadlock_ms = float(deadlock_ms)
        self.grace_period_seconds = max(0.0, float(grace_period_seconds))
        self.on_deadlock = str(on_deadlock or "health_503").strip().lower()
        self._on_critical_cb = on_critical_cb

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._main_thread_id: Optional[int] = None
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._started_mono: float = 0.0

        self._lock = threading.Lock()
        self._lags: Deque[float] = deque(maxlen=60)
        self._micro_freezes: int = 0
        self._warnings: int = 0
        self._criticals: int = 0
        self._deadlocked: bool = False
        self._current_lag_ms: float = 0.0
        self._last_stack: str = ""
        self._last_stack_hash: str = ""
        self._last_stack_repeats: int = 0
        self._last_critical_dump: str = ""

    def start(self, loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
        if not self.enabled:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._loop = loop or asyncio.get_running_loop()
        self._main_thread_id = threading.get_ident()
        self._started_mono = time.monotonic()
        self._stop_event.clear()
        self._deadlocked = False
        self._thread = threading.Thread(target=self._run, name="monika-loop-watchdog", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        t = self._thread
        self._thread = None
        if t is not None and t.is_alive():
            t.join(timeout=1.5)

    def is_deadlocked(self) -> bool:
        with self._lock:
            return bool(self._deadlocked)

    def should_return_503(self) -> bool:
        return self.on_deadlock == "health_503" and self.is_deadlocked()

    def _record_lag(self, lag_ms: float) -> None:
        with self._lock:
            self._lags.append(round(lag_ms, 2))
            self._current_lag_ms = round(lag_ms, 2)
            if lag_ms >= self.micro_freeze_ms:
                self._micro_freezes += 1

    def _handle_freeze_thresholds(
        self,
        elapsed_ms: float,
        *,
        warned: bool,
        crit_done: bool,
        dead_done: bool,
    ) -> tuple[bool, bool, bool]:
        if elapsed_ms >= self.warning_ms and not warned:
            warned = True
            stack_txt, s_hash = _format_main_thread_stack(self._main_thread_id)
            with self._lock:
                self._warnings += 1
                self._current_lag_ms = round(elapsed_ms, 2)
                if s_hash and s_hash == self._last_stack_hash:
                    self._last_stack_repeats += 1
                else:
                    self._last_stack_hash = s_hash
                    self._last_stack = stack_txt
                    self._last_stack_repeats = 1
                repeats = self._last_stack_repeats
            log_action(
                "runtime",
                "watchdog.freeze_warning",
                status="warning",
                actor="watchdog",
                details={
                    "lag_ms": round(elapsed_ms, 1),
                    "stack_hash": s_hash,
                    "repeats": repeats,
                    "stack": stack_txt[:1500],
                },
            )

        if elapsed_ms >= self.critical_ms and not crit_done:
            crit_done = True
            buf = io.StringIO()
            try:
                faulthandler.dump_traceback(file=buf, all_threads=True)
            except Exception:
                pass
            dump_txt = buf.getvalue()[:4000]
            with self._lock:
                self._criticals += 1
                self._last_critical_dump = dump_txt
            log_action(
                "runtime",
                "watchdog.freeze_critical",
                status="error",
                actor="watchdog",
                details={"lag_ms": round(elapsed_ms, 1), "dump_len": len(dump_txt)},
            )
            if self._on_critical_cb is not None:
                try:
                    self._on_critical_cb({"lag_ms": round(elapsed_ms, 1), "stack_hash": self._last_stack_hash})
                except Exception:
                    pass

        if elapsed_ms >= self.deadlock_ms and not dead_done:
            dead_done = True
            with self._lock:
                self._deadlocked = True
            log_action(
                "runtime",
                "watchdog.deadlock",
                status="error",
                actor="watchdog",
                details={"lag_ms": round(elapsed_ms, 1), "policy": self.on_deadlock},
            )
            if self.on_deadlock == "hard_exit":
                os._exit(1)

        return warned, crit_done, dead_done

    def _run(self) -> None:
        step_s = min(0.05, max(0.01, self.warning_ms / 4000.0))
        while not self._stop_event.is_set():
            if self._stop_event.wait(self.probe_interval_seconds):
                break
            if (time.monotonic() - self._started_mono) < self.grace_period_seconds:
                continue
            # Auto-pause when debugger trace is active
            if sys.gettrace() is not None:
                continue
            loop = self._loop
            if loop is None or loop.is_closed():
                continue

            probe_evt = threading.Event()
            sent_mono = time.monotonic()
            try:
                loop.call_soon_threadsafe(probe_evt.set)
            except RuntimeError:
                continue

            warned = False
            crit_done = False
            dead_done = False
            while not probe_evt.is_set() and not self._stop_event.is_set():
                probe_evt.wait(step_s)
                if probe_evt.is_set():
                    break
                elapsed_ms = (time.monotonic() - sent_mono) * 1000.0
                warned, crit_done, dead_done = self._handle_freeze_thresholds(
                    elapsed_ms, warned=warned, crit_done=crit_done, dead_done=dead_done
                )

            if probe_evt.is_set():
                lag_ms = (time.monotonic() - sent_mono) * 1000.0
                self._record_lag(lag_ms)
                with self._lock:
                    self._deadlocked = False

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            lags = sorted(self._lags)
            n = len(lags)
            p50 = lags[n // 2] if n else 0.0
            p95 = lags[min(n - 1, int(n * 0.95))] if n else 0.0
            mx = lags[-1] if n else 0.0
            return {
                "enabled": self.enabled,
                "p50_lag_ms": round(p50, 2),
                "p95_lag_ms": round(p95, 2),
                "max_lag_ms": round(mx, 2),
                "current_lag_ms": self._current_lag_ms,
                "samples": n,
                "micro_freezes": self._micro_freezes,
                "warnings": self._warnings,
                "criticals": self._criticals,
                "deadlocked": self._deadlocked,
                "on_deadlock": self.on_deadlock,
                "last_stack_hash": self._last_stack_hash,
                "last_stack_repeats": self._last_stack_repeats,
                "last_stack_preview": self._last_stack[:600],
            }


class ThreadHealthProbe:
    """
    Separate thread-based HTTP health probe (`ThreadingHTTPServer` on 127.0.0.1).
    Fixes Catch-22: keeps serving HTTP 503 during asyncio event loop freeze.
    """

    def __init__(self, watchdog: EventLoopWatchdog, *, host: str = "127.0.0.1", port: int = 23338) -> None:
        self.watchdog = watchdog
        self.host = host
        self.port = int(port)
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def bound_port(self) -> Optional[int]:
        if self._server is None:
            return None
        return int(self._server.server_port)

    def start(self) -> bool:
        if self._server is not None:
            return True
        wd = self.watchdog

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if self.path not in ("/health", "/"):
                    self.send_response(404)
                    self.end_headers()
                    return
                snap = wd.snapshot()
                code = 503 if wd.should_return_503() else 200
                body = json.dumps({
                    "status": "deadlocked" if code == 503 else "healthy",
                    "deadlocked": bool(snap.get("deadlocked")),
                    "p95_lag_ms": snap.get("p95_lag_ms", 0.0),
                    "current_lag_ms": snap.get("current_lag_ms", 0.0),
                }).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        try:
            self._server = ThreadingHTTPServer((self.host, self.port), _Handler)
            self._thread = threading.Thread(
                target=self._server.serve_forever,
                name="monika-thread-health-probe",
                daemon=True,
            )
            self._thread.start()
            return True
        except OSError as exc:
            logger.debug("ThreadHealthProbe failed to bind %s:%s (%s)", self.host, self.port, exc)
            self._server = None
            return False

    def stop(self) -> None:
        srv = self._server
        self._server = None
        if srv is not None:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
        t = self._thread
        self._thread = None
        if t is not None and t.is_alive():
            t.join(timeout=1.0)


class TaskSupervisor:
    """Supervises background asyncio coroutines with exponential backoff restart & status."""

    def __init__(
        self,
        *,
        backoff_schedule: tuple[float, ...] = (5.0, 15.0, 60.0),
        max_consecutive_failures: int = 5,
        on_failure_cb: Optional[Callable[[str, str], Awaitable[None]]] = None,
    ) -> None:
        self.backoff_schedule = tuple(float(x) for x in backoff_schedule) or (5.0, 15.0, 60.0)
        self.max_consecutive_failures = max(1, int(max_consecutive_failures))
        self._on_failure_cb = on_failure_cb
        self._entries: Dict[str, Dict[str, Any]] = {}
        self._stopping = False

    def register(
        self,
        name: str,
        factory: Callable[[], Awaitable[Any]],
        *,
        auto_start: bool = True,
        on_start: Optional[Callable[[asyncio.Task], None]] = None,
    ) -> None:
        key = str(name or "").strip()
        if not key:
            raise ValueError("Task name required")
        self._entries[key] = {
            "name": key,
            "factory": factory,
            "on_start": on_start,
            "status": "stopped",
            "restarts": 0,
            "consecutive_failures": 0,
            "last_error": None,
            "last_traceback": None,
            "task": None,
            "started_at": None,
        }
        if auto_start:
            self.start_task(key)

    def get_task(self, name: str) -> Optional[asyncio.Task]:
        entry = self._entries.get(name)
        return entry.get("task") if entry is not None else None

    def start_task(self, name: str) -> bool:
        entry = self._entries.get(name)
        if entry is None:
            return False
        existing: Optional[asyncio.Task] = entry.get("task")
        if existing is not None and not existing.done():
            return True
        self._stopping = False
        entry["status"] = "running"
        entry["started_at"] = time.time()
        task = asyncio.create_task(self._runner(name), name=f"sup:{name}")
        entry["task"] = task
        on_start = entry.get("on_start")
        if callable(on_start):
            try:
                on_start(task)
            except Exception:
                logger.exception("Supervisor on_start hook failed for task '%s'", name)
        return True

    async def _runner(self, name: str) -> None:
        entry = self._entries[name]
        while not self._stopping:
            entry["status"] = "running"
            try:
                await entry["factory"]()
                # Clean normal return -> stopped unless restarted
                entry["status"] = "stopped"
                return
            except asyncio.CancelledError:
                entry["status"] = "stopped"
                raise
            except Exception as exc:
                tb = traceback.format_exc()
                entry["consecutive_failures"] += 1
                entry["last_error"] = f"{type(exc).__name__}: {exc}"
                entry["last_traceback"] = tb[-2000:]
                log_action(
                    "runtime",
                    "supervisor.task_crashed",
                    status="error",
                    actor="supervisor",
                    details={
                        "task": name,
                        "consecutive_failures": entry["consecutive_failures"],
                        "error": entry["last_error"],
                    },
                )
                if self._on_failure_cb is not None:
                    try:
                        await self._on_failure_cb(name, entry["last_error"])
                    except Exception:
                        pass

                if entry["consecutive_failures"] >= self.max_consecutive_failures:
                    entry["status"] = "degraded"
                    logger.error("Supervisor marked task '%s' degraded after %d failures", name, entry["consecutive_failures"])
                    return

                entry["status"] = "restarting"
                entry["restarts"] += 1
                idx = min(entry["consecutive_failures"] - 1, len(self.backoff_schedule) - 1)
                delay = self.backoff_schedule[idx]
                await asyncio.sleep(delay)

    async def restart_task(self, name: str) -> Dict[str, Any]:
        entry = self._entries.get(name)
        if entry is None:
            raise KeyError(name)
        old: Optional[asyncio.Task] = entry.get("task")
        if old is not None and not old.done():
            old.cancel()
            try:
                await old
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        entry["consecutive_failures"] = 0
        self.start_task(name)
        return self.task_status(name)

    def task_status(self, name: str) -> Dict[str, Any]:
        e = self._entries[name]
        return {
            "name": e["name"],
            "status": e["status"],
            "restarts": e["restarts"],
            "consecutive_failures": e["consecutive_failures"],
            "last_error": e["last_error"],
            "last_traceback": e["last_traceback"],
        }

    def snapshot(self) -> Dict[str, Any]:
        tasks = [self.task_status(k) for k in sorted(self._entries.keys())]
        degraded = sum(1 for t in tasks if t["status"] == "degraded")
        return {
            "count": len(tasks),
            "degraded_count": degraded,
            "tasks": tasks,
        }

    async def stop_all(self) -> None:
        self._stopping = True
        tasks = [e["task"] for e in self._entries.values() if e.get("task") is not None and not e["task"].done()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for e in self._entries.values():
            e["status"] = "stopped"
            e["task"] = None


def runtime_router(
    watchdog_provider: Callable[[], Optional[EventLoopWatchdog]],
    supervisor_provider: Callable[[], Optional[TaskSupervisor]],
) -> APIRouter:
    router = APIRouter(tags=["runtime"])

    @router.get("/api/runtime/status")
    async def get_runtime_status():
        wd = watchdog_provider() if callable(watchdog_provider) else watchdog_provider
        sup = supervisor_provider() if callable(supervisor_provider) else supervisor_provider
        return {
            "status": "ok",
            "watchdog": wd.snapshot() if wd is not None else {"enabled": False},
            "supervisor": sup.snapshot() if sup is not None else {"count": 0, "tasks": []},
        }

    @router.post("/api/runtime/tasks/{name}/restart")
    async def restart_runtime_task(name: str):
        sup = supervisor_provider() if callable(supervisor_provider) else supervisor_provider
        if sup is None:
            raise HTTPException(status_code=503, detail="TaskSupervisor недоступен")
        try:
            task_info = await sup.restart_task(name)
            return {"status": "ok", "task": task_info}
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Задача '{name}' не зарегистрирована")

    return router
