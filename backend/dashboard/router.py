"""FastAPI router and data helpers for Monika AI Agent Web Dashboard v2."""
from collections.abc import Mapping
from datetime import datetime, timezone
import inspect
import json
import logging
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional, Tuple

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from backend.memory.models import CoreMemoryBlock, Fact

logger = logging.getLogger("monika.dashboard")

VALID_FACT_KINDS = ("rule", "preference", "fact", "milestone", "todo", "topic_ref", "intent", "procedural")
VALID_FACT_SCOPES = ("user", "agent", "session")
MAX_DIARY_READ_BYTES = 512 * 1024
MAX_AUDIT_READ_BYTES = 1024 * 1024


class CreateFactRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=2000)
    kind: Literal["rule", "preference", "fact", "milestone", "todo", "topic_ref", "intent", "procedural"] = "fact"
    scope: Literal["user", "agent", "session"] = "user"
    category: str = Field(default="general", min_length=1, max_length=64)
    importance: float = Field(default=0.7, ge=0.0, le=1.0)
    cue: Optional[str] = Field(default=None, max_length=200)
    tags: List[str] = Field(default_factory=list)


class RetractFactRequest(BaseModel):
    reason: str = Field(default="Отозвано через Dashboard", max_length=500)


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


_MISSING = object()


def _dep(deps: Any, name: str, default: Any = None) -> Any:
    if deps is None:
        return default
    if isinstance(deps, Mapping):
        return deps.get(name, default)
    val = getattr(deps, name, _MISSING)
    if val is not _MISSING:
        return val
    getter = getattr(deps, "get", None)
    if callable(getter):
        return getter(name, default)
    return default


def _resolve_deps(deps_provider: Any) -> Any:
    if callable(deps_provider):
        return deps_provider()
    return deps_provider


def _resolve_diary_dir(deps: Any) -> Optional[Path]:
    explicit = _dep(deps, "diary_dir")
    if explicit:
        return Path(explicit)
    store = _dep(deps, "memory_store")
    if store is not None and getattr(store, "diary_dir", None):
        return Path(store.diary_dir)
    cfg = _dep(deps, "config")
    mem_cfg = getattr(cfg, "memory", None)
    if mem_cfg is not None and hasattr(mem_cfg, "get_resolved_diary_dir"):
        return Path(mem_cfg.get_resolved_diary_dir())
    return None


def _resolve_audit_log_path(deps: Any) -> Optional[Path]:
    explicit = _dep(deps, "audit_log_path")
    if explicit:
        return Path(explicit)
    cfg = _dep(deps, "config")
    sec_cfg = getattr(cfg, "security", None)
    if sec_cfg is not None and hasattr(sec_cfg, "get_resolved_audit_log"):
        return Path(sec_cfg.get_resolved_audit_log())
    return None


def resolve_safe_diary_path(diary_root: Path, filename: str) -> Tuple[Path, str, str]:
    """Validate and resolve a diary/note Markdown file path without path traversal.

    Only permits:
      - `<diary_root>/<name>.md`
      - `<diary_root>/notes/<name>.md`

    Blocks `..`, backslashes, absolute paths, drive letters, null/control bytes,
    hidden dotfiles, non-.md extensions, deeper nesting, and symlinks.
    """
    if not isinstance(filename, str) or not filename.strip():
        raise HTTPException(status_code=400, detail="Некорректное имя файла")

    if (
        "\\" in filename
        or "\x00" in filename
        or ":" in filename
        or ".." in filename
        or filename.startswith("/")
        or filename.endswith("/")
        or any(ord(ch) < 32 for ch in filename)
    ):
        raise HTTPException(status_code=400, detail="Недопустимый путь к файлу")

    parts = filename.split("/")
    if len(parts) == 1:
        kind = "diary"
        leaf = parts[0]
        allowed_parent_rel = Path(".")
    elif len(parts) == 2 and parts[0] == "notes":
        kind = "note"
        leaf = parts[1]
        allowed_parent_rel = Path("notes")
    else:
        raise HTTPException(
            status_code=400,
            detail="Разрешены только файлы memory_diary/*.md и memory_diary/notes/*.md",
        )

    if not leaf or leaf in (".", "..") or leaf.startswith("."):
        raise HTTPException(status_code=400, detail="Недопустимое имя файла")

    if not leaf.lower().endswith(".md"):
        raise HTTPException(status_code=400, detail="Разрешены только Markdown-файлы (.md)")

    base_resolved = diary_root.resolve(strict=False)

    if kind == "note":
        notes_dir = diary_root / "notes"
        if notes_dir.is_symlink():
            raise HTTPException(status_code=403, detail="Доступ к символической ссылке запрещён")

    candidate = diary_root / allowed_parent_rel / leaf
    if candidate.is_symlink():
        raise HTTPException(status_code=403, detail="Доступ к символической ссылке запрещён")

    resolved = candidate.resolve(strict=False)
    expected_parent = (base_resolved / allowed_parent_rel).resolve(strict=False)

    if not resolved.is_relative_to(base_resolved) or resolved.parent != expected_parent:
        raise HTTPException(status_code=403, detail="Выход за пределы каталога дневника запрещён")

    if not resolved.is_file():
        raise HTTPException(status_code=404, detail="Файл дневника не найден")

    rel_norm = f"notes/{leaf}" if kind == "note" else leaf
    return resolved, rel_norm, kind


def list_diary_files(diary_root: Optional[Path]) -> List[Dict[str, Any]]:
    """Safely enumerate `*.md` files under `diary_root` and `diary_root/notes`."""
    if diary_root is None or not diary_root.is_dir() or diary_root.is_symlink():
        return []

    base_resolved = diary_root.resolve(strict=False)
    entries: List[Dict[str, Any]] = []

    def _collect(directory: Path, kind: str, prefix: str) -> None:
        if not directory.is_dir() or directory.is_symlink():
            return
        expected_parent = directory.resolve(strict=False)
        if not expected_parent.is_relative_to(base_resolved):
            return
        for item in directory.iterdir():
            if item.is_symlink() or item.name.startswith(".") or not item.name.lower().endswith(".md"):
                continue
            resolved = item.resolve(strict=False)
            if not resolved.is_file() or resolved.parent != expected_parent:
                continue
            try:
                stat = resolved.stat()
            except OSError:
                continue
            entries.append({
                "filename": f"{prefix}{item.name}",
                "title": item.stem,
                "kind": kind,
                "size": stat.st_size,
                "modified": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
            })

    _collect(diary_root, "diary", "")
    _collect(diary_root / "notes", "note", "notes/")
    entries.sort(key=lambda e: (e["modified"], e["filename"]), reverse=True)
    return entries


def tail_audit_log(
    audit_path: Optional[Path],
    *,
    limit: int = 100,
    action: Optional[str] = None,
    allowed: Optional[bool] = None,
) -> Dict[str, Any]:
    """Safely tail the last N JSONL entries from `audit.log` (newest first)."""
    safe_limit = max(1, min(500, int(limit)))
    if audit_path is None or not audit_path.is_file():
        return {
            "status": "ok",
            "path_exists": False,
            "count": 0,
            "entries": [],
        }

    file_size = audit_path.stat().st_size
    read_offset = max(0, file_size - MAX_AUDIT_READ_BYTES)
    with open(audit_path, "rb") as handle:
        if read_offset > 0:
            handle.seek(read_offset)
        raw_bytes = handle.read(MAX_AUDIT_READ_BYTES)

    text = raw_bytes.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if read_offset > 0 and lines:
        # Discard potentially truncated first line after seeking into the middle of a file.
        lines = lines[1:]

    action_filter = action.strip().lower() if action else ""
    parsed: List[Dict[str, Any]] = []
    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if not isinstance(obj, dict):
                obj = {"raw": line[:500], "parse_error": True}
        except json.JSONDecodeError:
            obj = {"raw": line[:500], "parse_error": True}

        if action_filter and action_filter not in str(obj.get("action", "")).lower():
            continue
        if allowed is not None and obj.get("allowed") is not allowed:
            continue
        parsed.append(obj)

    tailed = list(reversed(parsed[-safe_limit:]))
    return {
        "status": "ok",
        "path_exists": True,
        "count": len(tailed),
        "entries": tailed,
    }


async def _safe_mood_snapshot(mood_engine: Any, fallback_label: str) -> Dict[str, Any]:
    if mood_engine is not None and hasattr(mood_engine, "snapshot"):
        try:
            snap = await _maybe_await(mood_engine.snapshot())
            if isinstance(snap, dict):
                return {"available": True, **snap}
            if hasattr(snap, "to_legacy_dict") and callable(snap.to_legacy_dict):
                return {"available": True, **snap.to_legacy_dict()}
            if hasattr(snap, "model_dump") and callable(snap.model_dump):
                return {"available": True, **snap.model_dump(mode="json")}
        except Exception:
            logger.warning("Failed to read affect_engine.snapshot()", exc_info=True)
    return {
        "available": False,
        "label": fallback_label,
        "valence": None,
        "energy": None,
        "affection_warmth": None,
    }


async def _safe_voice_status(voice_service: Any) -> Dict[str, Any]:
    if voice_service is None:
        return {
            "available": False,
            "silent_mode": True,
            "tts_url": None,
            "stt_backend": None,
            "cache_entries": 0,
        }
    try:
        if hasattr(voice_service, "status"):
            st = await _maybe_await(voice_service.status())
            if isinstance(st, dict):
                return {"available": True, **st}
        cache_entries = getattr(voice_service, "cache_entries", None)
        if cache_entries is None:
            cache_obj = getattr(voice_service, "_cache", None)
            cache_entries = len(cache_obj) if cache_obj is not None else 0
        stt_backend = getattr(voice_service, "stt_backend", None)
        if stt_backend is None and hasattr(voice_service, "detect_stt_backend"):
            stt_backend = voice_service.detect_stt_backend()
        return {
            "available": True,
            "silent_mode": bool(getattr(voice_service, "silent_mode", True)),
            "tts_url": getattr(voice_service, "fish_audio_url", None),
            "stt_backend": stt_backend,
            "cache_entries": int(cache_entries),
        }
    except Exception:
        logger.warning("Failed to inspect voice_service", exc_info=True)
        return {"available": False, "silent_mode": True, "tts_url": None, "stt_backend": None, "cache_entries": 0}


async def _safe_idle_status(idle_loop: Any) -> Dict[str, Any]:
    if idle_loop is not None and hasattr(idle_loop, "status"):
        try:
            st = await _maybe_await(idle_loop.status())
            if isinstance(st, dict):
                return {"available": True, **st}
        except Exception:
            logger.warning("Failed to inspect idle_loop.status()", exc_info=True)
    return {
        "available": False,
        "enabled": False,
        "cycles_completed": 0,
        "last_reflection": None,
        "welcome_back_note": None,
    }


async def _safe_telegram_status(telegram_bridge: Any) -> Dict[str, Any]:
    if telegram_bridge is not None and hasattr(telegram_bridge, "status"):
        try:
            st = await _maybe_await(telegram_bridge.status())
            if isinstance(st, dict):
                return {"available": True, **st}
        except Exception:
            logger.warning("Failed to inspect telegram_bridge.status()", exc_info=True)
    return {"available": False, "running": False, "allowed_users_count": 0}


def _safe_perception_status(perception_service: Any, cfg: Any = None) -> Dict[str, Any]:
    p_cfg = getattr(cfg, "perception", None)
    enabled = bool(getattr(p_cfg, "enabled", perception_service is not None))
    if perception_service is None:
        return {
            "available": False,
            "enabled": enabled,
            "source_mode": getattr(p_cfg, "source_mode", None),
            "latest": {},
            "latest_text": "",
            "dwell": {},
        }
    try:
        latest = perception_service.latest() if hasattr(perception_service, "latest") else {}
        latest_text = perception_service.latest_text() if hasattr(perception_service, "latest_text") else ""
        dwell = (
            perception_service.dwell_tracker.snapshot()
            if hasattr(perception_service, "dwell_tracker") and perception_service.dwell_tracker is not None
            else {}
        )
        return {
            "available": True,
            "enabled": True,
            "source_mode": getattr(perception_service, "source_mode", getattr(p_cfg, "source_mode", None)),
            "latest": dict(latest) if isinstance(latest, dict) else {},
            "latest_text": str(latest_text or ""),
            "dwell": dwell,
        }
    except Exception:
        logger.warning("Failed to inspect perception_service", exc_info=True)
        return {"available": False, "enabled": enabled, "source_mode": None, "latest": {}, "latest_text": "", "dwell": {}}


async def _safe_ide_overview(ide_service: Any) -> Dict[str, Any]:
    if ide_service is None or not hasattr(ide_service, "overview_snapshot"):
        return {
            "available": False,
            "fresh": False,
            "active_project": None,
            "projects": [],
            "wakatime": {"days": 7, "total_seconds": 0, "total_minutes": 0.0, "by_project": [], "by_language": [], "by_day": {}},
            "night_bookmark": None,
            "coding_progression": {"level": 1, "total_xp": 0, "daily_xp": 0, "daily_xp_cap": 100, "lessons_completed": 0},
            "recent_events": [],
        }
    try:
        snap = await _maybe_await(ide_service.overview_snapshot())
        if isinstance(snap, dict):
            return {"available": True, **snap}
    except Exception:
        logger.warning("Failed to inspect ide_service.overview_snapshot()", exc_info=True)
    return {"available": False, "fresh": False, "active_project": None, "projects": [], "wakatime": {}, "night_bookmark": None}


async def _safe_browser_overview(browser_service: Any) -> Dict[str, Any]:
    if browser_service is None or not hasattr(browser_service, "overview_snapshot"):
        return {
            "available": False,
            "online": False,
            "privacy_mode": False,
            "guest_mode": False,
            "pc_browser": None,
            "mobile_browser": None,
            "settings": {},
            "site_opinions": [],
            "day_buffer_count": 0,
            "day_buffer": [],
        }
    try:
        snap = await _maybe_await(browser_service.overview_snapshot())
        if isinstance(snap, dict):
            return {"available": True, **snap}
    except Exception:
        logger.warning("Failed to inspect browser_service.overview_snapshot()", exc_info=True)
    return {
        "available": False,
        "online": False,
        "privacy_mode": False,
        "pc_browser": None,
        "mobile_browser": None,
        "settings": {},
        "site_opinions": [],
        "day_buffer_count": 0,
    }


async def _safe_vision_status(vision_analyzer: Any) -> Dict[str, Any]:
    if vision_analyzer is None:
        return {
            "available": False,
            "enabled": False,
            "active": False,
            "privacy_mode": False,
            "proactive_cooldown_seconds": 900,
        }
    try:
        st = await _maybe_await(vision_analyzer.status())
        if isinstance(st, dict):
            return {"available": True, **st}
    except Exception:
        logger.warning("Failed to inspect vision_analyzer.status()", exc_info=True)
    return {"available": False, "enabled": False, "active": False, "privacy_mode": False}


async def _safe_emotion_status(emotion_hub: Any) -> Dict[str, Any]:
    if emotion_hub is None or not hasattr(emotion_hub, "status"):
        return {
            "available": False,
            "enabled": False,
            "ha_enabled": False,
            "model_name": "mediapipe_blendshapes",
            "ram_only": True,
            "storage_mode": "ram_only",
            "guest_mode": False,
            "current_state": None,
            "sources": [],
            "model_benchmarks": [],
            "calibration": {"active": False, "completed": False, "live_bars": {}},
        }
    try:
        st = await _maybe_await(emotion_hub.status())
        if isinstance(st, dict):
            return {"available": True, **st}
    except Exception:
        logger.warning("Failed to inspect emotion_hub.status()", exc_info=True)
    return {"available": False, "enabled": False, "ha_enabled": False, "ram_only": True}


async def _safe_sessions_status(session_manager: Any, memory_store: Any) -> Dict[str, Any]:
    data: Dict[str, Any] = {
        "available": session_manager is not None,
        "active_session": None,
        "recent_completed": [],
        "persisted_sessions": [],
        "proactive_cooldown_seconds": 900,
    }
    if session_manager is not None and hasattr(session_manager, "snapshot_status"):
        try:
            snap = session_manager.snapshot_status()
            if isinstance(snap, dict):
                data.update(snap)
        except Exception:
            logger.warning("Failed to inspect session_manager.snapshot_status()", exc_info=True)
    if memory_store is not None and hasattr(memory_store, "get_recent_activity_sessions"):
        try:
            persisted = await memory_store.get_recent_activity_sessions(limit=8)
            data["persisted_sessions"] = persisted or []
        except Exception:
            logger.debug("Failed to read persisted activity_sessions", exc_info=True)
    return data


async def _safe_storage_status(storage_manager: Any) -> Dict[str, Any]:
    if storage_manager is None or not hasattr(storage_manager, "get_usage_report"):
        return {"available": False, "mode": "legacy", "personal": {}, "cache": {}}
    try:
        import asyncio
        report = await asyncio.to_thread(storage_manager.get_usage_report)
        if isinstance(report, dict):
            return {"available": True, **report}
    except Exception:
        logger.warning("Failed to inspect storage_manager.get_usage_report()", exc_info=True)
    return {"available": False, "mode": "legacy", "personal": {}, "cache": {}}


async def _safe_ux_status(ux_settings_store: Any, meme_service: Any) -> Dict[str, Any]:
    settings: Dict[str, Any] = {}
    if ux_settings_store is not None and hasattr(ux_settings_store, "get_all"):
        try:
            settings = dict(ux_settings_store.get_all())
        except Exception:
            settings = {}
    meme_settings: Dict[str, Any] = {}
    if meme_service is not None and hasattr(meme_service, "get_settings"):
        try:
            meme_settings = dict(meme_service.get_settings())
        except Exception:
            meme_settings = {}
    return {
        "available": bool(ux_settings_store is not None or meme_service is not None),
        "settings": settings,
        "memes": meme_settings,
    }


def _safe_mcp_overview(mcp_registry: Any) -> Dict[str, Any]:
    if mcp_registry is None:
        return {"available": False, "enabled": False, "servers_count": 0, "open_circuits": 0}
    try:
        servers = mcp_registry.describe_servers() if hasattr(mcp_registry, "describe_servers") else []
        open_circuits = sum(
            1
            for s in servers
            if isinstance(s.get("circuit_breaker"), dict) and s["circuit_breaker"].get("state") == "open"
        )
        return {
            "available": True,
            "enabled": bool(mcp_registry.is_enabled()) if hasattr(mcp_registry, "is_enabled") else False,
            "servers_count": len(servers),
            "open_circuits": open_circuits,
        }
    except Exception:
        logger.warning("Failed to inspect mcp_registry", exc_info=True)
        return {"available": False, "enabled": False, "servers_count": 0, "open_circuits": 0}


async def _safe_sandbox_overview(deps: Any) -> Dict[str, Any]:
    executor = _dep(deps, "sandbox_executor")
    progression = _dep(deps, "coding_progression")
    artifacts = _dep(deps, "sandbox_artifacts")
    if executor is None and progression is None and artifacts is None:
        return {
            "available": False,
            "enabled": False,
            "mode": "ast_only",
            "effective_level": 1,
            "ring": 0,
            "pending_approvals_count": 0,
        }
    out: Dict[str, Any] = {"available": True}
    if executor is not None:
        try:
            snap = executor.status_snapshot()
            out["enabled"] = bool(snap.get("enabled", False))
            out["allow_local_subprocess_fallback"] = bool(snap.get("allow_local_subprocess_fallback", False))
            out["mode"] = await _maybe_await(executor.resolve_mode())
        except Exception:
            out["enabled"] = False
            out["mode"] = "ast_only"
    if progression is not None and hasattr(progression, "get_state"):
        try:
            st = await _maybe_await(progression.get_state())
            if isinstance(st, dict):
                out["progression"] = st
                out["effective_level"] = st.get("effective_level", 1)
                out["ring"] = st.get("ring", 0)
        except Exception:
            pass
    if artifacts is not None and hasattr(artifacts, "list_pending_approvals"):
        try:
            pending = await _maybe_await(artifacts.list_pending_approvals(limit=25))
            out["pending_approvals_count"] = len(pending or [])
        except Exception:
            out["pending_approvals_count"] = 0
    return out


async def _safe_smarthome_status(smarthome_service: Any) -> Dict[str, Any]:
    if smarthome_service is None:
        return {
            "available": False,
            "enabled": False,
            "configured": False,
            "rest_connected": False,
            "ws_connected": False,
            "policy_mode": "allow_all",
            "recent_events": [],
        }
    try:
        st = await _maybe_await(smarthome_service.status())
        if isinstance(st, dict):
            return {"available": True, **st}
    except Exception:
        logger.warning("Failed to inspect smarthome_service.status()", exc_info=True)
    return {"available": False, "enabled": False, "configured": False}


async def _safe_watch_together_status(watch_together_service: Any) -> Dict[str, Any]:
    if watch_together_service is None:
        return {
            "available": False,
            "active": False,
            "preset": "Уютно",
            "mood": "Уютно",
            "look_away": False,
        }
    try:
        if hasattr(watch_together_service, "get_state"):
            st = await _maybe_await(watch_together_service.get_state())
        elif hasattr(watch_together_service, "get_status"):
            st = await _maybe_await(watch_together_service.get_status())
        elif hasattr(watch_together_service, "status"):
            st = await _maybe_await(watch_together_service.status())
        else:
            st = {
                "active": getattr(watch_together_service, "active_session", None) is not None,
                "preset": getattr(watch_together_service, "preset", "Уютно"),
                "mood": getattr(watch_together_service, "mood", "Уютно"),
                "look_away": bool(getattr(watch_together_service, "look_away", False)),
            }
        if isinstance(st, dict):
            return {"available": True, **st}
    except Exception:
        logger.warning("Failed to inspect watch_together_service", exc_info=True)
    return {"available": False, "active": False, "preset": "Уютно", "mood": "Уютно", "look_away": False}


async def _safe_voice_home_status(
    speaker_manager: Any,
    alice_dialog_manager: Any,
    home_scenarios_engine: Any,
) -> Dict[str, Any]:
    if speaker_manager is None and alice_dialog_manager is None and home_scenarios_engine is None:
        return {"available": False, "enabled": False}
    try:
        morning_preview = None
        if home_scenarios_engine is not None and hasattr(home_scenarios_engine, "calculate_morning_wake"):
            try:
                morning_preview = await _maybe_await(home_scenarios_engine.calculate_morning_wake())
            except Exception:
                morning_preview = None
        return {
            "available": True,
            "enabled": bool(getattr(speaker_manager, "enabled", False)),
            "speaker": speaker_manager.status() if speaker_manager is not None and hasattr(speaker_manager, "status") else {},
            "alice": alice_dialog_manager.status() if alice_dialog_manager is not None and hasattr(alice_dialog_manager, "status") else {},
            "scenarios": home_scenarios_engine.status() if home_scenarios_engine is not None and hasattr(home_scenarios_engine, "status") else {},
            "morning_preview": morning_preview,
        }
    except Exception:
        logger.warning("Failed to inspect voice_home services", exc_info=True)
        return {"available": False, "enabled": False}


async def _safe_phone_companion_status(phone_companion_service: Any) -> Dict[str, Any]:
    if phone_companion_service is None:
        return {"available": False, "devices_count": 0, "devices": []}
    try:
        if hasattr(phone_companion_service, "summary_status"):
            st = await _maybe_await(phone_companion_service.summary_status())
            if isinstance(st, dict):
                return {"available": True, **st}
        devices = phone_companion_service.list_devices() if hasattr(phone_companion_service, "list_devices") else []
        return {"available": True, "devices_count": len(devices), "devices": devices}
    except Exception:
        logger.warning("Failed to inspect phone_companion_service", exc_info=True)
        return {"available": False, "devices_count": 0, "devices": []}


async def _safe_traces_overview(trace_store: Any) -> Dict[str, Any]:
    if trace_store is None:
        return {
            "available": False,
            "count_24h": 0,
            "avg_duration_ms": 0.0,
            "p95_duration_ms": 0.0,
            "total_tokens_24h": 0,
            "error_count_24h": 0,
        }
    try:
        st = await _maybe_await(trace_store.stats(hours=24))
        if isinstance(st, dict):
            return {
                "available": True,
                "count_24h": int(st.get("count") or 0),
                "avg_duration_ms": float(st.get("avg_duration_ms") or 0.0),
                "p95_duration_ms": float(st.get("p95_duration_ms") or 0.0),
                "total_tokens_24h": int(st.get("total_tokens") or 0),
                "error_count_24h": int(st.get("error_count") or 0),
            }
    except Exception:
        logger.warning("Failed to inspect trace_store.stats()", exc_info=True)
    return {"available": False, "count_24h": 0, "avg_duration_ms": 0.0, "p95_duration_ms": 0.0, "total_tokens_24h": 0, "error_count_24h": 0}


async def _safe_speed_overview(prompt_audit: Any) -> Dict[str, Any]:
    empty: Dict[str, Any] = {
        "available": False,
        "llm_avg_tok_s": 0.0,
        "llm_avg_latency_ms": 0.0,
        "llm_p50_tok_s": 0.0,
        "llm_p95_tok_s": 0.0,
        "llm_provider_count": 0,
        "tts_avg_rtf": 0.0,
        "tts_avg_chars_per_sec": 0.0,
        "tts_avg_ttfa_ms": 0.0,
        "tts_cache_hit_pct": 0.0,
        "tts_avg_tok_s": 0.0,
        "stt_avg_rtf": 0.0,
        "stt_avg_latency_ms": 0.0,
    }
    if prompt_audit is None or not hasattr(prompt_audit, "get_generation_speed"):
        return empty
    try:
        sp = await _maybe_await(prompt_audit.get_generation_speed(window="1d"))
        if isinstance(sp, dict):
            llm_tot = (sp.get("llm") or {}).get("totals") or {}
            by_prov = (sp.get("llm") or {}).get("by_provider") or []
            tts = (sp.get("voice") or {}).get("tts") or {}
            stt = (sp.get("voice") or {}).get("stt") or {}
            return {
                "available": True,
                "llm_avg_tok_s": float(llm_tot.get("avg_tok_s") or 0.0),
                "llm_avg_latency_ms": float(llm_tot.get("avg_latency_ms") or 0.0),
                "llm_p50_tok_s": float(llm_tot.get("p50_tok_s") or 0.0),
                "llm_p95_tok_s": float(llm_tot.get("p95_tok_s") or 0.0),
                "llm_provider_count": len(by_prov),
                "tts_avg_rtf": float(tts.get("avg_rtf") or 0.0),
                "tts_avg_chars_per_sec": float(tts.get("avg_chars_per_sec") or 0.0),
                "tts_avg_ttfa_ms": float(tts.get("avg_ttfa_ms") or 0.0),
                "tts_cache_hit_pct": float(tts.get("cache_hit_pct") or 0.0),
                "tts_avg_tok_s": float(tts.get("avg_tok_s") or 0.0),
                "stt_avg_rtf": float(stt.get("avg_rtf") or 0.0),
                "stt_avg_latency_ms": float(stt.get("avg_latency_ms") or 0.0),
            }
    except Exception:
        logger.warning("Failed to inspect prompt_audit.get_generation_speed()", exc_info=True)
    return empty


async def _safe_recipes_overview(recipe_engine: Any, notice_queue: Any) -> Dict[str, Any]:
    out = {
        "available": recipe_engine is not None,
        "catalog_count": 0,
        "running_count": 0,
        "pending_approvals_count": 0,
        "pending_notices_count": 0,
    }
    if recipe_engine is not None:
        try:
            catalog = recipe_engine.list_recipes()
            out["catalog_count"] = len(catalog or [])
            approvals = await _maybe_await(recipe_engine.list_pending_approvals(limit=50))
            out["pending_approvals_count"] = len(approvals or [])
            running = await _maybe_await(recipe_engine.list_runs(status="running", limit=50))
            out["running_count"] = len(running or [])
        except Exception:
            logger.warning("Failed to inspect recipe_engine overview", exc_info=True)
    if notice_queue is not None:
        try:
            out["pending_notices_count"] = int(await _maybe_await(notice_queue.pending_count()))
        except Exception:
            logger.warning("Failed to inspect notice_queue.pending_count()", exc_info=True)
    return out


async def _safe_diagnostics_overview(deps: Any) -> Dict[str, Any]:
    """Lightweight diagnostics summary for the quiet Dashboard error banner."""
    out: Dict[str, Any] = {
        "available": True,
        "recent_error_count": 0,
        "latest_error_signature": "",
        "auto_category": "backend_api",
        "has_traceback": False,
        "allow_remote_bundle": True,
    }
    try:
        cfg = _dep(deps, "config")
        diag_cfg = getattr(cfg, "diagnostics", None)
        if diag_cfg is not None:
            out["allow_remote_bundle"] = bool(getattr(diag_cfg, "allow_remote_bundle", True))

        from backend.diagnostics.doctor import _scan_recent_errors, classify_error_category

        cfg_sec = getattr(cfg, "security", None) if cfg is not None else None
        action_log_path = (
            Path(cfg_sec.get_resolved_action_log())
            if cfg_sec is not None and hasattr(cfg_sec, "get_resolved_action_log")
            else Path(__file__).resolve().parents[2] / "backend" / "data" / "actions.log"
        )
        recent_cnt, latest_sig = _scan_recent_errors(action_log_path)
        trace_store = _dep(deps, "trace_store")
        if trace_store is not None:
            try:
                st = await _maybe_await(trace_store.stats(hours=24))
                if isinstance(st, dict):
                    recent_cnt = max(recent_cnt, int(st.get("error_count") or 0))
            except Exception:
                pass
        out["recent_error_count"] = recent_cnt
        out["latest_error_signature"] = latest_sig
        out["auto_category"] = classify_error_category(latest_sig)

        tb_path = Path(__file__).resolve().parents[2] / "traceback.txt"
        if tb_path.is_file():
            age_sec = datetime.now(timezone.utc).timestamp() - tb_path.stat().st_mtime
            if age_sec <= 86400:
                out["has_traceback"] = True
                if not latest_sig:
                    out["auto_category"] = "mas-client"
    except Exception:
        logger.debug("Diagnostics overview failed", exc_info=True)
    return out


async def _safe_gaming_overview(deps: Any) -> Dict[str, Any]:
    gs = _dep(deps, "gaming_services")
    if not isinstance(gs, dict) or gs.get("session_manager") is None:
        return {
            "available": False,
            "active_session": None,
            "mas_emptydesk": {"emptydesk_active": False},
            "anticheat_guard": {"blocked": False, "mode": "FULL"},
            "arbiter": {"offload_tts": False, "offload_stt": False},
            "settings": {},
            "callouts_count": 0,
        }
    try:
        sm = gs["session_manager"]
        snap = sm.overview_snapshot()
        adv = gs.get("adventure_log")
        snap["adventure_count"] = len(await adv.list_entries(limit=10)) if adv else 0
        snap["photos_count"] = len(await adv.list_photos(limit=10)) if adv else 0
        return snap
    except Exception:
        logger.warning("Failed to inspect gaming_services", exc_info=True)
        return {"available": False, "active_session": None}


async def _count_store_items(memory_store: Any) -> Tuple[int, int]:
    """Return `(active_facts_count, episodes_count)` cleanly for SQLite or fake stores."""
    facts_count = 0
    episodes_count = 0
    if memory_store is None:
        return 0, 0

    db = getattr(memory_store, "_db", None)
    if db is not None:
        try:
            cur = await db.execute("SELECT COUNT(*) FROM facts WHERE status = 'active'")
            row = await cur.fetchone()
            facts_count = int(row[0]) if row else 0

            cur_ep = await db.execute("SELECT COUNT(*) FROM episodes")
            row_ep = await cur_ep.fetchone()
            episodes_count = int(row_ep[0]) if row_ep else 0
            return facts_count, episodes_count
        except Exception:
            logger.debug("Direct SQL count failed, falling back to MemoryStore methods")

    if hasattr(memory_store, "list_active_facts"):
        try:
            facts = await memory_store.list_active_facts(limit=1000)
            facts_count = len(facts)
        except Exception:
            pass

    if hasattr(memory_store, "get_recent_episodes"):
        try:
            episodes = await memory_store.get_recent_episodes(limit=1000)
            episodes_count = len(episodes)
        except Exception:
            pass

    return facts_count, episodes_count


async def _count_pending_reminders(reminders_store: Any) -> int:
    if reminders_store is None:
        return 0
    try:
        if hasattr(reminders_store, "count_pending"):
            return int(await _maybe_await(reminders_store.count_pending()))
        if hasattr(reminders_store, "list_reminders"):
            items = await _maybe_await(reminders_store.list_reminders(status="pending", limit=500))
            return len(items) if items is not None else 0
        return 0
    except Exception:
        logger.warning("Failed to count reminders", exc_info=True)
        return 0


def dashboard_router(deps_provider: Callable[[], Any]) -> APIRouter:
    """Create the FastAPI router for Web Dashboard v2 and its API endpoints.

    `deps_provider()` should return a dict or object containing:
      - `memory_store` (required)
      - `llm_client` (optional)
      - `config` (optional)
      - `perception_service` (optional)
      - `voice_service` (optional)
      - `idle_loop` (optional)
      - `mood_engine` (optional)
      - `reminders_store` (optional)
      - `telegram_bridge` (optional)
      - `audit_log_path` (optional)
      - `diary_dir` (optional)
    """
    router = APIRouter(tags=["dashboard"])

    @router.get("/api/dashboard/overview")
    async def get_dashboard_overview():
        deps = _resolve_deps(deps_provider)
        store = _dep(deps, "memory_store")
        llm = _dep(deps, "llm_client")
        cfg = _dep(deps, "config")

        core = await store.get_core_memory() if store is not None else CoreMemoryBlock()
        facts_count, episodes_count = await _count_store_items(store)
        reminders_count = await _count_pending_reminders(_dep(deps, "reminders_store"))
        diary_files = list_diary_files(_resolve_diary_dir(deps))

        active_model = None
        provider = None
        if llm is not None:
            provider = getattr(llm, "default_provider", None)
            if hasattr(llm, "active_model"):
                try:
                    active_model = llm.active_model()
                except Exception:
                    active_model = None
        if provider is None and cfg is not None:
            provider = getattr(getattr(cfg, "llm", None), "default_provider", None)

        return {
            "status": "ok",
            "core_memory": core.model_dump(mode="json"),
            "llm": {
                "provider": provider or "unknown",
                "active_model": active_model or "unknown",
            },
            "mood": await _safe_mood_snapshot(_dep(deps, "affect_engine") or _dep(deps, "mood_engine"), core.monika_mood),
            "voice": await _safe_voice_status(_dep(deps, "voice_service")),
            "idle": await _safe_idle_status(_dep(deps, "idle_loop")),
            "telegram": await _safe_telegram_status(_dep(deps, "telegram_bridge")),
            "perception": _safe_perception_status(_dep(deps, "perception_service"), cfg),
            "ide": await _safe_ide_overview(_dep(deps, "ide_service")),
            "browser": await _safe_browser_overview(_dep(deps, "browser_service")),
            "vision": await _safe_vision_status(_dep(deps, "vision_analyzer")),
            "emotion": await _safe_emotion_status(_dep(deps, "emotion_hub")),
            "activity_sessions": await _safe_sessions_status(_dep(deps, "session_manager"), store),
            "smarthome": await _safe_smarthome_status(_dep(deps, "smarthome_service")),
            "voice_home": await _safe_voice_home_status(
                _dep(deps, "speaker_manager"),
                _dep(deps, "alice_dialog_manager"),
                _dep(deps, "home_scenarios_engine"),
            ),
            "phone_companion": await _safe_phone_companion_status(_dep(deps, "phone_companion_service")),
            "watch_together": await _safe_watch_together_status(_dep(deps, "watch_together_service")),
            "traces": await _safe_traces_overview(_dep(deps, "trace_store")),
            "speed": await _safe_speed_overview(_dep(deps, "prompt_audit")),
            "recipes": await _safe_recipes_overview(_dep(deps, "recipe_engine"), _dep(deps, "notice_queue")),
            "diagnostics": await _safe_diagnostics_overview(deps),
            "storage": await _safe_storage_status(_dep(deps, "storage_manager")),
            "ux": await _safe_ux_status(_dep(deps, "ux_settings_store"), _dep(deps, "meme_service")),
            "mcp": _safe_mcp_overview(_dep(deps, "mcp_registry")),
            "sandbox": await _safe_sandbox_overview(deps),
            "gaming": await _safe_gaming_overview(deps),
            "counts": {
                "facts": facts_count,
                "episodes": episodes_count,
                "reminders": reminders_count,
                "diary_files": len(diary_files),
            },
        }

    @router.get("/api/memory/episodes")
    async def list_recent_episodes(limit: int = Query(default=15, ge=1, le=100)):
        deps = _resolve_deps(deps_provider)
        store = _dep(deps, "memory_store")
        if store is None:
            raise HTTPException(status_code=503, detail="Хранилище памяти недоступно")
        if not hasattr(store, "get_recent_episodes"):
            return {"status": "ok", "count": 0, "episodes": []}
        items = await store.get_recent_episodes(limit=limit)
        return {
            "status": "ok",
            "count": len(items),
            "episodes": [ep.model_dump(mode="json") if hasattr(ep, "model_dump") else ep for ep in items],
        }

    @router.get("/api/memory/facts")
    async def list_or_search_facts(
        q: str = "",
        kind: Optional[str] = None,
        scope: Optional[str] = None,
        category: Optional[str] = None,
        include_history: bool = False,
        include_quarantined: bool = False,
        include_vault_private: bool = False,
        sort: Optional[str] = None,
        since_days: Optional[int] = Query(default=None, ge=1, le=3650),
        limit: int = Query(default=50, ge=1, le=200),
    ):
        deps = _resolve_deps(deps_provider)
        store = _dep(deps, "memory_store")
        if store is None:
            raise HTTPException(status_code=503, detail="Хранилище памяти недоступно")

        clean_kind = (kind or "").strip() or None
        if clean_kind is not None and clean_kind not in VALID_FACT_KINDS:
            raise HTTPException(status_code=400, detail="Неизвестный тип факта")

        clean_scope = (scope or "").strip().lower() or None
        if clean_scope is not None and clean_scope != "all" and clean_scope not in VALID_FACT_SCOPES:
            raise HTTPException(status_code=400, detail="Неизвестный скоуп факта")

        clean_cat = (category or "").strip() or None
        query_text = (q or "").strip()

        results: List[Dict[str, Any]] = []
        if query_text:
            fetch_limit = min(200, limit * 3) if (clean_kind or clean_scope) else limit
            try:
                items = await store.recall_facts(
                    query=query_text,
                    limit=fetch_limit,
                    category=clean_cat,
                    scope=clean_scope,
                    kinds=[clean_kind] if clean_kind else None,
                    include_quarantined=include_quarantined,
                    include_vault_private=include_vault_private,
                )
            except TypeError:
                try:
                    items = await store.recall_facts(
                        query=query_text,
                        limit=fetch_limit,
                        category=clean_cat,
                        scope=clean_scope,
                        kinds=[clean_kind] if clean_kind else None,
                    )
                except TypeError:
                    items = await store.recall_facts(query=query_text, limit=fetch_limit, category=clean_cat)
            for item in items:
                if clean_kind and item.fact.kind != clean_kind:
                    continue
                if clean_scope and clean_scope != "all" and getattr(item.fact, "scope", "user") != clean_scope:
                    continue
                payload = item.fact.model_dump(mode="json")
                payload["score"] = item.score
                payload["recency_score"] = item.recency_score
                payload["importance_score"] = item.importance_score
                payload["relevance_score"] = item.relevance_score
                payload["graph_boost"] = getattr(item, "graph_boost", 0.0)
                results.append(payload)
                if len(results) >= limit:
                    break
        else:
            try:
                facts = await store.list_active_facts(
                    kinds=[clean_kind] if clean_kind else None,
                    limit=limit if not clean_cat else min(200, limit * 3),
                    scope=clean_scope,
                    include_history=include_history,
                    include_quarantined=include_quarantined,
                    include_vault_private=include_vault_private,
                )
            except TypeError:
                try:
                    facts = await store.list_active_facts(
                        kinds=[clean_kind] if clean_kind else None,
                        limit=limit if not clean_cat else min(200, limit * 3),
                        scope=clean_scope,
                        include_history=include_history,
                    )
                except TypeError:
                    facts = await store.list_active_facts(
                        kinds=[clean_kind] if clean_kind else None,
                        limit=limit if not clean_cat else min(200, limit * 3),
                    )
            for fact in facts:
                if clean_cat and fact.category != clean_cat:
                    continue
                results.append(fact.model_dump(mode="json"))
                if len(results) >= limit:
                    break

        db = getattr(store, "_db", None)
        if results and db is not None:
            fact_ids = [str(r["id"]) for r in results if r.get("id")]
            if fact_ids:
                try:
                    placeholders = ",".join("?" for _ in fact_ids)
                    cur = await db.execute(
                        f"""
                        SELECT id, quarantine_status, vault_private, event_state, evidence_speaker
                        FROM facts
                        WHERE id IN ({placeholders})
                        """,
                        fact_ids,
                    )
                    meta_rows = await cur.fetchall()
                    meta_by_id: Dict[str, Dict[str, Any]] = {}
                    for mrow in meta_rows:
                        keys = set(mrow.keys()) if hasattr(mrow, "keys") else set()
                        fid = str(mrow["id"] if "id" in keys else mrow[0])
                        ev_state = (mrow["event_state"] if "event_state" in keys else None) or None
                        if ev_state == "none":
                            ev_state = None
                        meta_by_id[fid] = {
                            "quarantine_status": (mrow["quarantine_status"] if "quarantine_status" in keys else None) or "active",
                            "vault_private": bool(mrow["vault_private"]) if "vault_private" in keys else False,
                            "event_state": ev_state,
                            "evidence_speaker": (mrow["evidence_speaker"] if "evidence_speaker" in keys else None) or None,
                        }
                    for item in results:
                        fid = str(item.get("id") or "")
                        if fid in meta_by_id:
                            item.update(meta_by_id[fid])
                except Exception as exc:
                    logger.debug("Wave 5 fact metadata enrichment skipped: %s", exc)

        if since_days is not None and results:
            from datetime import datetime, timedelta, timezone
            cutoff = datetime.now(timezone.utc) - timedelta(days=int(since_days))

            def _after_cutoff(item: Dict[str, Any]) -> bool:
                raw_ts = str(item.get("created_at") or item.get("valid_from") or "").strip()
                if not raw_ts:
                    return False
                try:
                    dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    return dt >= cutoff
                except ValueError:
                    return False

            results = [item for item in results if _after_cutoff(item)]

        clean_sort = (sort or "").strip().lower()
        if results and clean_sort in ("newest", "oldest", "importance"):
            if clean_sort == "importance":
                results.sort(key=lambda r: (float(r.get("importance") or 0.0), str(r.get("created_at") or "")), reverse=True)
            elif clean_sort == "oldest":
                results.sort(key=lambda r: str(r.get("created_at") or ""))
            else:
                results.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)

        return {
            "status": "ok",
            "query": query_text,
            "kind": clean_kind or "",
            "scope": clean_scope or "",
            "sort": clean_sort,
            "since_days": since_days,
            "include_history": include_history,
            "include_quarantined": include_quarantined,
            "include_vault_private": include_vault_private,
            "count": len(results),
            "facts": results,
        }

    @router.post("/api/memory/facts")
    async def create_fact(req: CreateFactRequest):
        deps = _resolve_deps(deps_provider)
        store = _dep(deps, "memory_store")
        if store is None:
            raise HTTPException(status_code=503, detail="Хранилище памяти недоступно")

        clean_content = req.content.strip()
        if not clean_content:
            raise HTTPException(status_code=400, detail="Текст факта не может быть пустым")

        fact = Fact(
            content=clean_content,
            kind=req.kind,
            scope=req.scope,
            category=req.category.strip() or "general",
            importance=req.importance,
            source="user_input",
            cue=req.cue.strip() if req.cue else None,
            tags=[str(t).strip()[:40] for t in req.tags[:20] if str(t).strip()],
        )
        fact_id = await store.remember_fact(fact)
        return {
            "status": "ok",
            "id": fact_id,
            "fact": fact.model_dump(mode="json"),
        }

    @router.get("/api/memory/facts/{fact_id}/history")
    async def get_fact_history_endpoint(fact_id: str):
        deps = _resolve_deps(deps_provider)
        store = _dep(deps, "memory_store")
        if store is None:
            raise HTTPException(status_code=503, detail="Хранилище памяти недоступно")
        if not hasattr(store, "get_fact_history"):
            return {"fact_id": fact_id, "history": []}
        chain = await store.get_fact_history(fact_id)
        if not chain:
            raise HTTPException(status_code=404, detail="Факт не найден")
        return {
            "fact_id": fact_id,
            "count": len(chain),
            "history": [f.model_dump(mode="json") for f in chain],
        }

    @router.get("/api/memory/graph")
    async def get_memory_graph_endpoint(limit: int = Query(default=100, ge=1, le=300)):
        deps = _resolve_deps(deps_provider)
        store = _dep(deps, "memory_store")
        if store is None:
            raise HTTPException(status_code=503, detail="Хранилище памяти недоступно")
        if not hasattr(store, "get_entity_graph"):
            return {"entities": [], "edges": []}
        return await store.get_entity_graph(limit=limit)

    @router.post("/api/memory/deduplicate")
    async def deduplicate_memory_endpoint(dry_run: bool = Query(default=True)):
        deps = _resolve_deps(deps_provider)
        store = _dep(deps, "memory_store")
        if store is None:
            raise HTTPException(status_code=503, detail="Хранилище памяти недоступно")
        from backend.memory.consolidator import MemoryConsolidator

        consolidator = MemoryConsolidator(store)
        return await consolidator.deduplicate_active_facts(dry_run=dry_run)

    @router.get("/api/memory/export-graphiti")
    async def export_graphiti_endpoint():
        deps = _resolve_deps(deps_provider)
        store = _dep(deps, "memory_store")
        if store is None:
            raise HTTPException(status_code=503, detail="Хранилище памяти недоступно")
        if not hasattr(store, "export_graphiti_snapshot"):
            raise HTTPException(status_code=501, detail="Экспорт Graphiti не поддерживается")
        return await store.export_graphiti_snapshot()

    @router.post("/api/memory/facts/{fact_id}/retract")
    async def retract_fact(fact_id: str, req: Optional[RetractFactRequest] = None):
        deps = _resolve_deps(deps_provider)
        store = _dep(deps, "memory_store")
        if store is None:
            raise HTTPException(status_code=503, detail="Хранилище памяти недоступно")

        reason = (req.reason if req else "Отозвано через Dashboard").strip() or "Отозвано через Dashboard"
        ok = await store.retract_fact(fact_id, reason)
        if not ok:
            raise HTTPException(status_code=404, detail="Факт не найден")
        return {
            "status": "ok",
            "id": fact_id,
            "retracted": True,
            "reason": reason[:120],
        }

    @router.get("/api/diary")
    async def get_diary_list():
        deps = _resolve_deps(deps_provider)
        diary_dir = _resolve_diary_dir(deps)
        files = list_diary_files(diary_dir)
        return {
            "status": "ok",
            "count": len(files),
            "files": files,
            "diary": [f for f in files if f["kind"] == "diary"],
            "notes": [f for f in files if f["kind"] == "note"],
        }

    @router.get("/api/diary/{filename:path}")
    async def get_diary_file(filename: str):
        deps = _resolve_deps(deps_provider)
        diary_dir = _resolve_diary_dir(deps)
        if diary_dir is None:
            raise HTTPException(status_code=503, detail="Каталог дневника не настроен")

        resolved, rel_norm, kind = resolve_safe_diary_path(diary_dir, filename)
        stat = resolved.stat()
        if stat.st_size > MAX_DIARY_READ_BYTES:
            raise HTTPException(status_code=413, detail="Файл превышает допустимый размер чтения")

        content = resolved.read_text(encoding="utf-8", errors="replace")
        return {
            "status": "ok",
            "filename": rel_norm,
            "title": resolved.stem,
            "kind": kind,
            "size": stat.st_size,
            "modified": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
            "content": content,
        }

    @router.get("/api/audit")
    async def get_audit_log(
        limit: int = Query(default=100, ge=1, le=500),
        action: Optional[str] = None,
        allowed: Optional[bool] = None,
    ):
        deps = _resolve_deps(deps_provider)
        audit_path = _resolve_audit_log_path(deps)
        return tail_audit_log(audit_path, limit=limit, action=action, allowed=allowed)

    from backend.dashboard.calibration_routes import calibration_router

    router.include_router(calibration_router(deps_provider))

    return router
