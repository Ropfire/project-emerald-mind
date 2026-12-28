"""MoniDoctor: fast parallel pre-flight health check (<= 3.0s budget)."""
from __future__ import annotations

import asyncio
import json
import os
import platform
import shutil
import sqlite3
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from backend.diagnostics.redactor import SecretRedactor

_CATEGORY_KEYWORDS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("voice", ("tts", "stt", "7865", "7870", "whisper", "qwen3", "fish", "audio", "voice", "sounddevice")),
    ("telegram-ha", ("telegram", "home assistant", "smarthome", "8123", "ha_", "getupdates")),
    ("llm", ("cliproxy", "openrouter", "kinetic", "lmstudio", "deepseek", "llm", "429", "401", "8317", "10809")),
    ("memory", ("sqlite", "memory.db", "fts5", "database is locked", "integrity_check", "episodes", "facts")),
    ("translation", ("translate", "translation", "encoding", "unicode", "font", "cp1251")),
    ("mas-client", ("renpy", "spaceroom", "mas_", "ddlc", "frame_dark", "traceback", "rpyc")),
)


def classify_error_category(signature: str) -> str:
    low = (signature or "").lower()
    if not low:
        return "other"
    for cat, words in _CATEGORY_KEYWORDS:
        if any(w in low for w in words):
            return cat
    return "other"


def _git_short_commit(root: Path) -> str:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(root),
            stderr=subprocess.DEVNULL,
            timeout=0.8,
        )
        return out.decode("utf-8", "replace").strip()
    except Exception:
        return "unknown"


_QUICK_CHECK_CACHE_TTL = 3600.0
_QUICK_CHECK_CACHE: Dict[str, Tuple[float, str]] = {}


def clear_quick_check_cache() -> None:
    _QUICK_CHECK_CACHE.clear()


def _sqlite_health_sync(db_path: Path) -> Dict[str, Any]:
    if not db_path.is_file():
        return {"status": "warn", "detail": "memory.db не найден", "size_mb": 0.0, "tables": {}}
    resolved_key = str(db_path.resolve())
    size_mb = round(db_path.stat().st_size / (1024 * 1024), 2)
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=1.5)
    try:
        cur = conn.cursor()
        journal = cur.execute("PRAGMA journal_mode").fetchone()
        now_mono = time.monotonic()
        cached = _QUICK_CHECK_CACHE.get(resolved_key)
        if cached is not None and (now_mono - cached[0]) < _QUICK_CHECK_CACHE_TTL:
            quick_val = cached[1]
        else:
            quick = cur.execute("PRAGMA quick_check(1)").fetchone()
            quick_val = str(quick[0]) if quick else "unknown"
            _QUICK_CHECK_CACHE[resolved_key] = (now_mono, quick_val)
        tables_raw = cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        counts: Dict[str, int] = {}
        for (tname,) in tables_raw:
            try:
                cnt = cur.execute(f'SELECT COUNT(*) FROM "{tname}"').fetchone()
                counts[tname] = int(cnt[0]) if cnt else 0
            except Exception:
                counts[tname] = -1
        ok = quick_val.lower() == "ok"
        return {
            "status": "ok" if ok else "error",
            "detail": f"WAL={journal[0] if journal else '?'}, size={size_mb} MB, quick_check={quick_val}",
            "size_mb": size_mb,
            "journal_mode": journal[0] if journal else "unknown",
            "integrity": quick_val,
            "tables": counts,
        }
    finally:
        conn.close()


async def _tcp_probe(url: str, timeout: float = 0.8) -> Tuple[bool, str]:
    if not url:
        return False, "не настроен"
    parsed = urlparse(url if "://" in url else f"http://{url}")
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if not host:
        return False, "некорректный адрес"
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        return True, f"{host}:{port} доступен"
    except Exception as exc:
        return False, f"{host}:{port} недоступен ({type(exc).__name__})"


def _scan_recent_errors(action_log_path: Optional[Path]) -> Tuple[int, str]:
    if action_log_path is None or not action_log_path.is_file():
        return 0, ""
    try:
        size = action_log_path.stat().st_size
        with open(action_log_path, "rb") as fh:
            if size > 512 * 1024:
                fh.seek(size - 512 * 1024)
                fh.readline()
            raw = fh.read().decode("utf-8", "replace")
    except OSError:
        return 0, ""

    err_count = 0
    latest_sig = ""
    for line in raw.splitlines()[-300:]:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if obj.get("status") == "error":
            err_count += 1
            act = str(obj.get("action") or "error")
            det = obj.get("details") or {}
            err_name = str(det.get("error") or det.get("reason") or "")
            latest_sig = f"{act}:{err_name}" if err_name else act
    return err_count, latest_sig


def _system_resources_sync(project_root: Path) -> Dict[str, Any]:
    usage = shutil.disk_usage(str(project_root))
    free_gb = round(usage.free / (1024 ** 3), 2)
    cpu_pct = None
    ram_free_mb = None
    ram_pct = None
    try:
        import psutil

        vm = psutil.virtual_memory()
        ram_free_mb = round(vm.available / (1024 ** 2), 1)
        ram_pct = round(vm.percent, 1)
        cpu_pct = round(psutil.cpu_percent(interval=None), 1)
    except Exception:
        pass

    status = "ok"
    warnings: List[str] = []
    if free_gb < 1.0:
        status = "warn"
        warnings.append(f"мало диска ({free_gb} ГБ)")
    if ram_free_mb is not None and ram_free_mb < 512.0:
        status = "warn"
        warnings.append(f"мало RAM ({ram_free_mb} МБ)")

    detail = f"Disk free {free_gb} GB"
    if ram_free_mb is not None:
        detail += f", RAM free {ram_free_mb} MB ({ram_pct}%)"
    if cpu_pct is not None:
        detail += f", CPU {cpu_pct}%"
    if warnings:
        detail += " — " + ", ".join(warnings)
    return {
        "status": status,
        "detail": detail,
        "disk_free_gb": free_gb,
        "ram_free_mb": ram_free_mb,
        "ram_percent": ram_pct,
        "cpu_percent": cpu_pct,
    }


async def run_moni_doctor(runtime: Any) -> Dict[str, Any]:
    """Run all MoniDoctor health checks in parallel within a strict <= 3.0s budget."""
    started = time.perf_counter()
    cfg = runtime.get("config") if hasattr(runtime, "get") else getattr(runtime, "config", None)
    llm = runtime.get("llm_client") if hasattr(runtime, "get") else getattr(runtime, "llm_client", None)
    voice = runtime.get("voice_service") if hasattr(runtime, "get") else getattr(runtime, "voice_service", None)
    tg = runtime.get("telegram_bridge") if hasattr(runtime, "get") else getattr(runtime, "telegram_bridge", None)
    sh = runtime.get("smarthome_service") if hasattr(runtime, "get") else getattr(runtime, "smarthome_service", None)
    start_t = float(runtime.get("start_time", 0.0) if hasattr(runtime, "get") else getattr(runtime, "start_time", 0.0))

    project_root = Path(__file__).resolve().parents[2]
    db_path = (
        Path(cfg.memory.get_resolved_db_path())
        if cfg is not None and hasattr(cfg, "memory")
        else project_root / "backend" / "data" / "memory.db"
    )
    action_log_path = (
        Path(cfg.security.get_resolved_action_log())
        if cfg is not None and hasattr(cfg, "security")
        else project_root / "backend" / "data" / "actions.log"
    )

    proxy_url = (os.getenv("MONIKA_SEARCH_PROXY") or os.getenv("MONIKA_TELEGRAM_PROXY") or "").strip()

    async def _chk_sqlite():
        try:
            res = await asyncio.wait_for(asyncio.to_thread(_sqlite_health_sync, db_path), timeout=1.5)
            tel_db_path = db_path.parent / "telemetry.db"
            if tel_db_path.is_file():
                tel_res = await asyncio.wait_for(asyncio.to_thread(_sqlite_health_sync, tel_db_path), timeout=1.5)
                res["telemetry_db"] = tel_res
                res["detail"] = f"{res['detail']}; telemetry={tel_res.get('size_mb', 0)} MB ({tel_res.get('integrity', '?')})"
                if tel_res.get("status") == "error":
                    res["status"] = "error"
            return res
        except Exception as exc:
            return {"status": "error", "detail": f"SQLite check error: {type(exc).__name__}"}

    async def _chk_proxy():
        if not proxy_url:
            return {"status": "ok", "detail": "прокси не задан (прямое соединение)"}
        ok, msg = await _tcp_probe(proxy_url, timeout=0.8)
        return {"status": "ok" if ok else "warn", "detail": msg}

    async def _chk_sys():
        try:
            return await asyncio.wait_for(asyncio.to_thread(_system_resources_sync, project_root), timeout=1.0)
        except Exception as exc:
            return {"status": "warn", "detail": f"Resource check error: {type(exc).__name__}"}

    async def _chk_git():
        try:
            return await asyncio.wait_for(asyncio.to_thread(_git_short_commit, project_root), timeout=0.9)
        except Exception:
            return "unknown"

    sqlite_res, proxy_res, sys_res, git_sha = await asyncio.gather(
        _chk_sqlite(), _chk_proxy(), _chk_sys(), _chk_git()
    )

    err_count, latest_sig = _scan_recent_errors(action_log_path)
    redactor = SecretRedactor()
    latest_sig_clean, _ = redactor.redact_text(latest_sig)
    auto_category = classify_error_category(latest_sig_clean)

    # LLM summary (no network stall)
    provider = getattr(llm, "default_provider", "unknown") if llm is not None else "unknown"
    model = llm.active_model() if (llm is not None and hasattr(llm, "active_model")) else "unknown"
    llm_check = {
        "name": "llm_provider",
        "title": "LLM Провайдер",
        "status": "ok" if model else "warn",
        "detail": f"{provider} / {model or 'модель не задана'}",
    }

    # Hygiene & Runtime stability (24h summary)
    wd = runtime.get("event_loop_watchdog") if hasattr(runtime, "get") else getattr(runtime, "event_loop_watchdog", None)
    sup = runtime.get("task_supervisor") if hasattr(runtime, "get") else getattr(runtime, "task_supervisor", None)
    audit = runtime.get("prompt_audit") if hasattr(runtime, "get") else getattr(runtime, "prompt_audit", None)
    agent_loop = runtime.get("agent_loop") if hasattr(runtime, "get") else getattr(runtime, "agent_loop", None)

    wd_snap = wd.snapshot() if wd is not None and hasattr(wd, "snapshot") else {}
    sup_snap = sup.snapshot() if sup is not None and hasattr(sup, "snapshot") else {}
    hyg_snap = agent_loop.hygiene_snapshot() if (agent_loop is not None and hasattr(agent_loop, "hygiene_snapshot")) else {}
    usage_1d: Dict[str, Any] = {}
    if audit is not None and hasattr(audit, "get_token_usage"):
        try:
            usage_1d = await asyncio.wait_for(audit.get_token_usage(window="1d"), timeout=0.8)
        except Exception:
            usage_1d = {}

    p95_lag = float(wd_snap.get("p95_lag_ms", 0.0) or 0.0)
    degraded_tasks = int(sup_snap.get("degraded_count", 0) or 0)
    kv_pct = float((usage_1d.get("totals") or {}).get("kv_cache_pct", 0.0) or 0.0)
    bg_pct = float((usage_1d.get("background_budget") or {}).get("pct", 0.0) or 0.0)
    stats_24h = hyg_snap.get("stats_24h") or {}
    high_leaks = (hyg_snap.get("leak_telemetry") or {}).get("high_leak_models") or []
    hyg_status = "ok"
    if wd_snap.get("deadlocked") or degraded_tasks > 0 or high_leaks:
        hyg_status = "error"
    elif wd_snap.get("warnings", 0) > 0 or bg_pct >= 80.0:
        hyg_status = "warn"
    hygiene_summary = {
        "p95_lag_ms": p95_lag,
        "degraded_tasks": degraded_tasks,
        "kv_cache_pct": kv_pct,
        "bg_budget_pct": bg_pct,
        "tool_leaks_24h": int(stats_24h.get("tool_leaks", 0) or 0),
        "prompt_leaks_24h": int(stats_24h.get("prompt_leaks", 0) or 0),
        "turn_check_retries_24h": int(stats_24h.get("turn_check_retries", 0) or 0),
        "high_leak_models": list(high_leaks),
    }
    hygiene_check = {
        "name": "hygiene_runtime",
        "title": "Гигиена LLM и Watchdog",
        "status": hyg_status,
        "detail": (
            f"p95_lag={p95_lag}ms, degraded_tasks={degraded_tasks}, "
            f"KV={kv_pct}%, leaks={hygiene_summary['tool_leaks_24h']}, "
            f"retries={hygiene_summary['turn_check_retries_24h']}, bg_budget={bg_pct}%"
        ),
    }

    # Voice stack summary
    if voice is None:
        voice_check = {"name": "voice_stack", "title": "Голос (TTS/STT)", "status": "warn", "detail": "VoiceService не подключён"}
    else:
        silent = bool(getattr(voice, "silent_mode", False))
        stt_b = getattr(voice, "stt_backend", None) or "auto"
        voice_check = {
            "name": "voice_stack",
            "title": "Голос (TTS/STT)",
            "status": "ok",
            "detail": f"Silent={silent}, STT={stt_b}",
        }

    # Integrations (Telegram + HA)
    tg_running = bool(tg.status().get("running")) if (tg is not None and hasattr(tg, "status")) else False
    sh_enabled = bool(getattr(sh, "enabled", False)) if sh is not None else False
    int_check = {
        "name": "integrations",
        "title": "Интеграции (TG / HA)",
        "status": "ok",
        "detail": f"Telegram={'ON' if tg_running else 'OFF'}, HomeAssistant={'ON' if sh_enabled else 'OFF'}",
    }

    uptime_s = round(max(0.0, time.time() - start_t), 1) if start_t > 0 else 0.0
    backend_check = {
        "name": "backend_http",
        "title": "Бэкенд FastAPI",
        "status": "ok",
        "detail": f"v0.2.0, uptime={uptime_s}s, git={git_sha}, Python {platform.python_version()}",
    }

    checks = [
        backend_check,
        {"name": "sqlite_health", "title": "База памяти (SQLite)", **sqlite_res},
        llm_check,
        hygiene_check,
        {"name": "proxy_xray", "title": "Прокси / Сеть", **proxy_res},
        voice_check,
        int_check,
        {"name": "system_resources", "title": "Ресурсы сервера", **sys_res},
    ]

    overall = "ok"
    if any(c.get("status") == "error" for c in checks):
        overall = "error"
    elif any(c.get("status") == "warn" for c in checks) or err_count >= 3:
        overall = "warn"

    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
    return {
        "status": overall,
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "duration_ms": elapsed_ms,
        "git_commit": git_sha,
        "platform": platform.platform(),
        "python_version": platform.python_version(),
        "recent_error_count": err_count,
        "latest_error_signature": latest_sig_clean,
        "auto_category": auto_category,
        "hygiene_24h": hygiene_summary,
        "checks": checks,
    }
