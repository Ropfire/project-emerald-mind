"""FastAPI routes for Wave 5 Dashboard: Affect Radar, Calibration, Dossier, Quarantine/Vault & Eval Feedback."""
from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
import inspect
import json
import logging
import math
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Callable, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
import yaml

from backend.agent.affect.models import DesireStage, clamp, safe_float
from backend.api.deps import api_credentials_valid
from backend.profile.dossier_schema import DOSSIER_BLOCK_MAP, export_schema_metadata

logger = logging.getLogger("monika.dashboard.calibration")

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_GOLDEN_DATASET_PATH = REPO_ROOT / "evals" / "golden_dataset.yaml"

MIN_NIGHT_DREAM_RESERVE_TOKENS = 100_000
_WINDOW_HOURS: Dict[str, int] = {
    "24h": 24,
    "7d": 24 * 7,
    "30d": 24 * 30,
}
_POSE_HINT_MAP: Dict[str, int] = {
    "1": 1,
    "steeple": 1,
    "steepling": 1,
    "2": 2,
    "cross": 2,
    "crossed": 2,
    "arms_crossed": 2,
    "3": 3,
    "point": 3,
    "point_right": 3,
    "4": 4,
    "raised": 4,
    "raised_point": 4,
    "5": 5,
    "lean": 5,
    "leaning": 5,
    "6": 6,
    "down": 6,
    "arms_down": 6,
    "7": 7,
    "low": 7,
    "low_point": 7,
}
_STAGE_MAP: Dict[str, DesireStage] = {
    "afterglow": DesireStage.AFTERGLOW,
    "week1": DesireStage.WEEK1_LIGHT_HINTS,
    "week2_3": DesireStage.WEEK2_3_PERSISTENT,
    "week4": DesireStage.WEEK4_DIRECT,
    "peak_lust": DesireStage.PEAK_LUST,
}
_ALLOWED_DESIRE_WEEK_KEYS = frozenset(
    {"week1_end_days", "week2_3_end_days", "week4_end_days", "afterglow_hours"}
)
_ALLOWED_IT_KEYS = frozenset(
    {"discard_max", "stash_min", "stash_max", "speak_min", "stash", "speak"}
)
_ALLOWED_QUOTA_KEYS = frozenset(
    {
        "daily_total",
        "daily_total_tokens",
        "night_dream_reserve",
        "min_night_dream_reserve_tokens",
        "consolidation",
        "inner_thoughts",
        "idle_loop",
        "night_dream",
        "condenser",
        "proactive",
    }
)
_QUOTA_BUCKET_KEYS = frozenset(
    {"consolidation", "inner_thoughts", "idle_loop", "night_dream", "condenser", "proactive"}
)
_ALLOWED_VISION_TOP_KEYS = frozenset({"cloud_only", "bg_screen", "user_photo"})

_MISSING = object()
_EVAL_YAML_LOCK = asyncio.Lock()


async def _require_api_auth(request: Request) -> None:
    auth = request.headers.get("authorization")
    cookie_tok = request.cookies.get("monika_api_token")
    query_tok = request.query_params.get("token")
    if not api_credentials_valid(auth, cookie_tok, query_tok):
        raise HTTPException(status_code=401, detail="Unauthorized")


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _resolve_deps(deps_provider: Any) -> Any:
    if callable(deps_provider):
        return deps_provider()
    return deps_provider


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


def _finite_float(value: Any, default: float = 0.0) -> float:
    return safe_float(value, default)


def _check_finite(val: Optional[float], label: str) -> Optional[float]:
    if val is None:
        return None
    if isinstance(val, bool) or not math.isfinite(float(val)):
        raise ValueError(f"{label} must be a finite number")
    return float(val)


class CalibrationPatch(BaseModel):
    """Strict calibration payload for Desire, Personality, System-2, Quotas, VLM & Temp Chat."""

    model_config = ConfigDict(extra="forbid")

    desire_weeks: Optional[Dict[str, float]] = None
    week1_end_days: Optional[float] = Field(default=None, gt=0.0, le=365.0)
    week2_3_end_days: Optional[float] = Field(default=None, gt=0.0, le=365.0)
    week4_end_days: Optional[float] = Field(default=None, gt=0.0, le=365.0)
    afterglow_hours: Optional[float] = Field(default=None, ge=0.0, le=72.0)
    player_role: Optional[Literal["switch", "submissive", "bottom", "dominant", "top"]] = None
    allow_18_plus: Optional[bool] = None
    humor_level: Optional[float] = Field(default=None, ge=0.0, le=100.0)
    care_level: Optional[float] = Field(default=None, ge=0.0, le=100.0)
    everyday_dom_sub: Optional[bool] = None
    system2_sensitivity: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    inner_thoughts_thresholds: Optional[Dict[str, int]] = None
    background_quotas: Optional[Dict[str, int]] = None
    vision_routing: Optional[Dict[str, Any]] = None
    temporary_chat: Optional[bool] = None

    @field_validator(
        "week1_end_days",
        "week2_3_end_days",
        "week4_end_days",
        "afterglow_hours",
        "humor_level",
        "care_level",
        "system2_sensitivity",
        mode="after",
    )
    @classmethod
    def _validate_finite_scalars(cls, v: Optional[float], info: Any) -> Optional[float]:
        return _check_finite(v, info.field_name)

    @field_validator("desire_weeks", mode="after")
    @classmethod
    def _validate_desire_weeks(cls, v: Optional[Dict[str, float]]) -> Optional[Dict[str, float]]:
        if v is None:
            return None
        cleaned: Dict[str, float] = {}
        for k, raw in v.items():
            key = str(k).strip()
            if key not in _ALLOWED_DESIRE_WEEK_KEYS:
                raise ValueError(f"Unsupported desire_weeks key: {key}")
            if isinstance(raw, bool) or not math.isfinite(float(raw)):
                raise ValueError(f"desire_weeks.{key} must be a finite number")
            val = float(raw)
            if key == "afterglow_hours":
                if val < 0.0 or val > 72.0:
                    raise ValueError("desire_weeks.afterglow_hours must be in [0, 72]")
            elif val <= 0.0 or val > 365.0:
                raise ValueError(f"desire_weeks.{key} must be in (0, 365]")
            cleaned[key] = val
        return cleaned

    @field_validator("inner_thoughts_thresholds", mode="after")
    @classmethod
    def _validate_inner_thoughts_thresholds(
        cls, v: Optional[Dict[str, int]]
    ) -> Optional[Dict[str, int]]:
        if v is None:
            return None
        cleaned: Dict[str, int] = {}
        for k, raw in v.items():
            key = str(k).strip()
            if key not in _ALLOWED_IT_KEYS:
                raise ValueError(f"Unsupported inner_thoughts_thresholds key: {key}")
            if isinstance(raw, bool):
                raise ValueError(f"inner_thoughts_thresholds.{key} must be an integer")
            ival = int(raw)
            if ival < 1 or ival > 5:
                raise ValueError(f"inner_thoughts_thresholds.{key} must be in 1..5")
            cleaned[key] = ival
        stash_val = cleaned.get("stash", cleaned.get("stash_min"))
        speak_val = cleaned.get("speak", cleaned.get("speak_min"))
        if stash_val is not None and speak_val is not None and speak_val < stash_val:
            raise ValueError("speak threshold must be >= stash threshold")
        return cleaned

    @field_validator("background_quotas", mode="after")
    @classmethod
    def _validate_background_quotas(cls, v: Optional[Dict[str, int]]) -> Optional[Dict[str, int]]:
        if v is None:
            return None
        cleaned: Dict[str, int] = {}
        for k, raw in v.items():
            key = str(k).strip()
            if key not in _ALLOWED_QUOTA_KEYS:
                raise ValueError(f"Unsupported background_quotas key: {key}")
            if isinstance(raw, bool):
                raise ValueError(f"background_quotas.{key} must be an integer")
            ival = int(raw)
            if ival < 0:
                raise ValueError(f"background_quotas.{key} must be non-negative")
            cleaned[key] = ival

        for reserve_key in ("night_dream_reserve", "min_night_dream_reserve_tokens", "night_dream"):
            if reserve_key in cleaned and cleaned[reserve_key] < MIN_NIGHT_DREAM_RESERVE_TOKENS:
                raise ValueError(
                    f"background_quotas.{reserve_key} must be >= {MIN_NIGHT_DREAM_RESERVE_TOKENS}"
                )
        for total_key in ("daily_total", "daily_total_tokens"):
            if total_key in cleaned and cleaned[total_key] < MIN_NIGHT_DREAM_RESERVE_TOKENS:
                raise ValueError(
                    f"background_quotas.{total_key} must be >= {MIN_NIGHT_DREAM_RESERVE_TOKENS}"
                )
        return cleaned

    @field_validator("vision_routing", mode="after")
    @classmethod
    def _validate_vision_routing(cls, v: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if v is None:
            return None
        for k, val in v.items():
            key = str(k).strip()
            if key not in _ALLOWED_VISION_TOP_KEYS:
                raise ValueError(f"Unsupported vision_routing key: {key}")
            if key in ("bg_screen", "user_photo"):
                if not isinstance(val, dict):
                    raise ValueError(f"vision_routing.{key} must be an object")
                if "timeout_seconds" in val:
                    tval = _check_finite(float(val["timeout_seconds"]), f"vision_routing.{key}.timeout_seconds")
                    if tval is None or tval <= 0.0:
                        raise ValueError(f"vision_routing.{key}.timeout_seconds must be > 0")
                if "max_dim" in val:
                    if isinstance(val["max_dim"], bool) or int(val["max_dim"]) < 64:
                        raise ValueError(f"vision_routing.{key}.max_dim must be >= 64")
        return v


class DesireResetStageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stage: Literal["afterglow", "week1", "week2_3", "week4", "peak_lust"] = "afterglow"


class DashboardDossierPatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    data: Dict[str, Any] = Field(default_factory=dict)
    source: str = Field(default="dashboard", max_length=64)
    merge: bool = True
    export_markdown: bool = False


class QuarantineDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approve", "retract"]
    reason: str = Field(default="", max_length=500)


class VaultToggleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vault_private: bool


class SandboxChatMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["user", "assistant"]
    content: str = Field(..., min_length=1, max_length=2000)


class SandboxChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str = Field(..., min_length=1, max_length=2000)
    history: List[SandboxChatMessage] = Field(default_factory=list, max_length=12)
    humor_level: Optional[float] = Field(default=None, ge=0.0, le=100.0)
    care_level: Optional[float] = Field(default=None, ge=0.0, le=100.0)
    system2_sensitivity: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    desire_stage: Optional[str] = Field(default=None, max_length=40)


_SANDBOX_EMO_RE = re.compile(r"\[e:([a-zA-Z0-9_]+)\]")


def _detect_sandbox_emotion(reply: str, *, humor_level: float, care_level: float) -> Dict[str, Any]:
    """Extract MAS expression tag and return a lightweight emotion preview without mutating AffectEngine."""
    m = _SANDBOX_EMO_RE.search(reply or "")
    tag = m.group(1) if m else None
    clean_reply = _SANDBOX_EMO_RE.sub("", reply or "").strip()
    label = "Теплая и спокойная"
    if tag:
        if "b" in tag and "u" in tag:
            label = "Смущённо-довольная"
        elif "w" in tag or "k" in tag:
            label = "Игривая / подмигивает"
        elif "c" in tag or "d" in tag or "f" in tag:
            label = "Грустная / задумчивая"
        elif "s" in tag or "o" in tag:
            label = "Удивлённая"
        elif "a" in tag:
            label = "Радостная"
        elif "g" in tag:
            label = "Лёгкое раздражение"
    elif humor_level >= 75:
        label = "Шутливая и бодрая"
    elif care_level >= 75:
        label = "Заботливая и мягкая"
    return {"tag": tag, "label": label, "clean_reply": clean_reply or (reply or "").strip()}


def _has_configured_llm_key(llm_client: Any) -> bool:
    """Best-effort check whether active LLM profile or config has credentials (always True for local profiles)."""
    pm = getattr(llm_client, "profile_manager", None)
    if pm is not None and hasattr(pm, "get_for_channel"):
        prof = pm.get_for_channel("llm", "mas")
        if isinstance(prof, dict):
            prov = str(prof.get("provider") or "").strip().lower()
            if prof.get("is_local") or prov in ("lmstudio", "ollama", "local"):
                return True
            if str(prof.get("api_key") or "").strip():
                return True
            if prov in ("cliproxy", "kinetic") and str(os.environ.get("CLIPROXY_API_KEY") or "").strip():
                return True
            # Explicit custom cloud profile without a key
            if prov not in ("cliproxy", "kinetic"):
                return False
    cfg = getattr(llm_client, "config", None)
    if cfg is not None:
        llm_cfg = getattr(cfg, "llm", None)
        if llm_cfg is not None:
            cp = getattr(llm_cfg, "cliproxy", None)
            if cp is not None and str(getattr(cp, "api_key", "") or "").strip():
                return True
            if str(os.environ.get("CLIPROXY_API_KEY") or "").strip():
                return True
            if str(getattr(llm_cfg, "provider", "") or "").lower() in ("lmstudio", "ollama", "local"):
                return True
            return False
    return True


class EvalFeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    turn_id: str = Field(..., min_length=1, max_length=200)
    trace_id: Optional[str] = Field(default=None, max_length=200)
    rating: Literal["up", "down"]
    note: str = Field(default="", max_length=2000)
    category: str = Field(default="spark", min_length=1, max_length=64)

    @field_validator("turn_id", "category", mode="after")
    @classmethod
    def _strip_non_empty(cls, v: str, info: Any) -> str:
        cleaned = str(v or "").strip()
        if not cleaned:
            raise ValueError(f"{info.field_name} must not be empty")
        return cleaned


def _resolve_affect_engine(deps: Any) -> Any:
    eng = _dep(deps, "affect_engine") or _dep(deps, "mood_engine")
    if eng is None:
        agent = _dep(deps, "agent_loop")
        if agent is not None:
            eng = getattr(agent, "affect_engine", None) or getattr(
                getattr(agent, "core_pipeline", None), "affect_engine", None
            )
    return eng


def _resolve_inner_thoughts(deps: Any) -> Any:
    eng = _dep(deps, "inner_thoughts_engine") or _dep(deps, "inner_thoughts")
    if eng is None:
        agent = _dep(deps, "agent_loop")
        if agent is not None:
            eng = getattr(agent, "inner_thoughts", None)
    return eng


def _resolve_dossier_store(deps: Any) -> Any:
    ds = _dep(deps, "dossier_store")
    if ds is None:
        agent = _dep(deps, "agent_loop")
        if agent is not None:
            ds = getattr(agent, "dossier_store", None) or getattr(
                getattr(agent, "core_pipeline", None), "dossier_store", None
            )
    return ds


def _resolve_graphiti_service(deps: Any) -> Any:
    gs = _dep(deps, "graphiti_service")
    if gs is None:
        agent = _dep(deps, "agent_loop")
        if agent is not None:
            gs = getattr(agent, "graphiti_service", None)
    return gs


def _resolve_reasoning_router(deps: Any) -> Any:
    rr = _dep(deps, "reasoning_router")
    if rr is None:
        agent = _dep(deps, "agent_loop")
        if agent is not None:
            rr = getattr(agent, "reasoning_router", None)
    return rr


def _resolve_quota_manager(deps: Any) -> Any:
    qm = _dep(deps, "bg_quota_manager") or _dep(deps, "quota_manager")
    if qm is None:
        agent = _dep(deps, "agent_loop")
        if agent is not None:
            qm = getattr(agent, "quota_manager", None)
    return qm


def _sanitize_history_row(item: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "ts": str(item.get("ts") or ""),
        "p": round(clamp(_finite_float(item.get("p"), 0.0), -1.0, 1.0), 4),
        "a": round(clamp(_finite_float(item.get("a"), 0.0), -1.0, 1.0), 4),
        "d": round(clamp(_finite_float(item.get("d"), 0.0), -1.0, 1.0), 4),
        "occ": str(item.get("occ") or "love_warmth"),
        "spark": str(item.get("spark") or "warm"),
        "boredom_z": round(clamp(_finite_float(item.get("boredom_z"), 0.0), 0.0, 1.0), 4),
        "desire_stage": str(item.get("desire_stage") or "WEEK1_LIGHT_HINTS"),
        "event_kind": str(item.get("event_kind") or "snapshot"),
        "is_daily_rollup": bool(item.get("is_daily_rollup", False)),
    }


def _normalize_snapshot_payload(raw: Any) -> Dict[str, Any]:
    if raw is None:
        return {
            "available": False,
            "pad": {"p": 0.35, "a": 0.10, "d": 0.15},
            "primary_occ": "love_warmth",
            "spark": "warm",
            "emotion_tape_5": ["love_warmth"],
            "boredom_z": 0.0,
            "ignored_proactive_streak": 0,
            "desire_stage": "WEEK1_LIGHT_HINTS",
            "desire_days": 0.0,
            "in_decline_cooldown": False,
            "reality_bridge_active": False,
            "reality_bridge_kind": None,
            "has_severe_grudge": False,
            "role_dynamic": "switch_warmup",
            "humor_level": 0.5,
            "care_level": 0.7,
            "circadian_phase": "day",
            "label": "спокойная и внимательная",
            "arousal_level": 0.0,
        }
    if hasattr(raw, "model_dump"):
        data = raw.model_dump(mode="json")
    elif isinstance(raw, dict):
        data = dict(raw)
    else:
        data = {}

    pad_raw = data.get("pad") if isinstance(data.get("pad"), dict) else {}
    p_val = clamp(_finite_float(pad_raw.get("p", data.get("valence", 0.35)), 0.35), -1.0, 1.0)
    a_val = clamp(_finite_float(pad_raw.get("a", 0.10), 0.10), -1.0, 1.0)
    d_val = clamp(_finite_float(pad_raw.get("d", 0.15), 0.15), -1.0, 1.0)
    data["available"] = bool(data.get("available", True))
    data["pad"] = {"p": round(p_val, 4), "a": round(a_val, 4), "d": round(d_val, 4)}
    data["boredom_z"] = round(clamp(_finite_float(data.get("boredom_z"), 0.0), 0.0, 1.0), 4)
    data["desire_days"] = round(max(0.0, _finite_float(data.get("desire_days"), 0.0)), 3)
    data["humor_level"] = round(clamp(_finite_float(data.get("humor_level"), 0.5), 0.0, 1.0), 4)
    data["care_level"] = round(clamp(_finite_float(data.get("care_level"), 0.7), 0.0, 1.0), 4)
    if data.get("arousal_level") is not None:
        data["arousal_level"] = round(clamp(_finite_float(data.get("arousal_level"), 0.0), 0.0, 1.0), 4)
    if data.get("idle_seconds") is not None:
        data["idle_seconds"] = round(max(0.0, _finite_float(data.get("idle_seconds"), 0.0)), 2)
    return data


def _extract_pose_from_box(item: Any) -> tuple[Optional[int], Optional[str]]:
    if not isinstance(item, dict):
        return None, None
    sprite = str(
        item.get("sprite") or item.get("expr") or item.get("expression") or ""
    ).strip()
    if sprite and sprite[0] in "1234567":
        return int(sprite[0]), sprite
    pose_raw = item.get("pose")
    if isinstance(pose_raw, int) and not isinstance(pose_raw, bool) and 1 <= pose_raw <= 7:
        return pose_raw, f"pose_{pose_raw}"
    if pose_raw is not None:
        norm = str(pose_raw).strip().lower()
        if norm in _POSE_HINT_MAP:
            p = _POSE_HINT_MAP[norm]
            return p, f"pose_{p}"
    return None, None


async def _compute_pose_histogram(memory_store: Any, hours: int) -> tuple[Dict[str, int], bool]:
    hist: Dict[str, int] = {str(i): 0 for i in range(1, 8)}
    if memory_store is None:
        return hist, True

    cutoff_iso = (datetime.now(timezone.utc) - timedelta(hours=max(1, int(hours)))).isoformat()
    raw_dialogues: List[str] = []

    db = getattr(memory_store, "_db", None)
    if db is not None:
        try:
            cur = await db.execute(
                """
                SELECT dialogues_json
                FROM episodes
                WHERE dialogues_json IS NOT NULL
                  AND timestamp >= ?
                ORDER BY timestamp ASC
                LIMIT 300
                """,
                (cutoff_iso,),
            )
            rows = await cur.fetchall()
            for r in rows:
                val = r[0] if not isinstance(r, Mapping) else r.get("dialogues_json")
                if val:
                    raw_dialogues.append(str(val))
        except Exception as exc:
            logger.debug("episodes.dialogues_json query skipped: %s", exc)
    elif hasattr(memory_store, "get_recent_episodes"):
        try:
            episodes = await _maybe_await(memory_store.get_recent_episodes(limit=100))
            for ep in episodes or []:
                ts_raw = getattr(ep, "timestamp", None)
                if isinstance(ts_raw, datetime):
                    ep_iso = ts_raw.isoformat()
                else:
                    ep_iso = str(ts_raw or "")
                if ep_iso and ep_iso < cutoff_iso:
                    continue
                dlg = getattr(ep, "dialogues_json", None)
                if dlg is None and isinstance(getattr(ep, "metadata", None), dict):
                    dlg = ep.metadata.get("dialogues_json")
                if dlg is not None:
                    raw_dialogues.append(dlg if isinstance(dlg, str) else json.dumps(dlg))
        except Exception as exc:
            logger.debug("get_recent_episodes pose histogram skipped: %s", exc)

    recent_tokens: List[str] = []
    for raw in raw_dialogues:
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError):
            continue
        if not isinstance(parsed, list):
            continue
        for box in parsed:
            pose_num, token = _extract_pose_from_box(box)
            if pose_num is not None and 1 <= pose_num <= 7:
                key = str(pose_num)
                hist[key] = hist.get(key, 0) + 1
                if token:
                    recent_tokens.append(token)

    window = recent_tokens[-12:]
    if len(window) < 4:
        anti_stick_ok = True
    else:
        max_count = max(Counter(window).values())
        anti_stick_ok = (max_count / float(len(window))) <= 0.35

    return hist, anti_stick_ok


def _default_vision_routing(deps: Any) -> Dict[str, Any]:
    cfg = _dep(deps, "config")
    perc = getattr(cfg, "perception", None) if cfg is not None else None
    vis = getattr(perc, "vision", None) if perc is not None else None
    if vis is not None and hasattr(vis, "model_dump"):
        return vis.model_dump(mode="json")
    return {
        "cloud_only": True,
        "bg_screen": {
            "provider": "cliproxy",
            "model": "deepseek-v4.1-flash-1214",
            "fallback_provider": "",
            "fallback_model": "",
            "max_dim": 1024,
            "timeout_seconds": 10.0,
        },
        "user_photo": {
            "provider": "cliproxy",
            "model": "deepseek-v4.1-flash-1214",
            "fallback_provider": "cliproxy",
            "fallback_model": "glm-5.3-flash",
            "max_dim": 1600,
            "timeout_seconds": 25.0,
        },
    }


def _read_temporary_chat(deps: Any, local_state: Dict[str, Any]) -> bool:
    if "temporary_chat" in local_state:
        return bool(local_state["temporary_chat"])
    ux_store = _dep(deps, "ux_settings_store")
    if ux_store is not None and hasattr(ux_store, "get_all"):
        try:
            settings = ux_store.get_all()
            if isinstance(settings, dict) and "temporary_chat" in settings:
                return bool(settings["temporary_chat"])
        except Exception:
            pass
    ps = _dep(deps, "privacy_state")
    if ps is not None and hasattr(ps, "temporary_chat"):
        return bool(getattr(ps, "temporary_chat"))
    return False


def _set_temporary_chat(deps: Any, local_state: Dict[str, Any], enabled: bool) -> None:
    flag = bool(enabled)
    local_state["temporary_chat"] = flag
    ux_store = _dep(deps, "ux_settings_store")
    if ux_store is not None and hasattr(ux_store, "update"):
        try:
            ux_store.update({"temporary_chat": flag})
        except Exception:
            logger.debug("Failed to persist temporary_chat in ux_settings_store", exc_info=True)
    ps = _dep(deps, "privacy_state")
    if ps is not None:
        try:
            setattr(ps, "temporary_chat", flag)
        except Exception:
            pass
    agent = _dep(deps, "agent_loop")
    if agent is not None:
        try:
            setattr(agent, "temporary_chat", flag)
        except Exception:
            pass


async def _record_offline_graphiti_marker(
    memory_store: Any,
    deps: Any,
    *,
    fact_id: str,
    reason: str,
    error_msg: str,
) -> None:
    """Persist an offline Graphiti edge-invalidation marker so reconnect flushes it."""
    now_iso = datetime.now(timezone.utc).isoformat()
    next_iso = (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat()
    cfg = _dep(deps, "config")
    g_cfg = getattr(cfg, "graphiti", None) if cfg is not None else None
    group_id = str(getattr(g_cfg, "group_id", "monika_main") or "monika_main")
    payload_json = json.dumps({"invalidated_at": now_iso, "reason": reason}, ensure_ascii=False)

    db = getattr(memory_store, "_db", None)
    if db is not None:
        try:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS graphiti_retry_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    op TEXT NOT NULL,
                    fact_id TEXT NOT NULL,
                    group_id TEXT NOT NULL DEFAULT 'monika_main',
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    next_retry_at TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(op, fact_id, group_id)
                )
                """
            )
            await db.execute(
                """
                INSERT INTO graphiti_retry_queue (
                    op, fact_id, group_id, payload_json, status, attempts,
                    last_error, next_retry_at, created_at, updated_at
                ) VALUES ('invalidate_fact_edge', ?, ?, ?, 'pending', 1, ?, ?, ?, ?)
                ON CONFLICT(op, fact_id, group_id) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    status = 'pending',
                    attempts = graphiti_retry_queue.attempts + 1,
                    last_error = excluded.last_error,
                    next_retry_at = excluded.next_retry_at,
                    updated_at = excluded.updated_at
                """,
                (fact_id, group_id, payload_json, error_msg[:300], next_iso, now_iso, now_iso),
            )
            cur_tbl = await db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='graphiti_edges'"
            )
            if await cur_tbl.fetchone():
                await db.execute(
                    """
                    UPDATE graphiti_edges
                    SET invalidated_at = COALESCE(invalidated_at, ?),
                        valid_to = COALESCE(valid_to, ?),
                        invalidation_reason = COALESCE(invalidation_reason, ?)
                    WHERE fact_id = ?
                    """,
                    (now_iso, now_iso, reason, fact_id),
                )
            await db.commit()
        except Exception as exc:
            logger.warning("Failed to record SQLite offline graphiti marker for %s: %s", fact_id, exc)


async def _invalidate_graphiti_safe(
    graphiti_service: Any,
    memory_store: Any,
    deps: Any,
    *,
    fact_id: str,
    reason: str,
) -> Dict[str, Any]:
    if graphiti_service is None or not hasattr(graphiti_service, "invalidate_fact_edge"):
        await _record_offline_graphiti_marker(
            memory_store,
            deps,
            fact_id=fact_id,
            reason=reason,
            error_msg="graphiti_service_unavailable",
        )
        return {
            "graphiti_synced": False,
            "graphiti_queued": True,
            "graphiti_error": "graphiti_service_unavailable",
        }
    try:
        inv = await _maybe_await(graphiti_service.invalidate_fact_edge(fact_id, reason=reason))
        if isinstance(inv, dict):
            synced = bool(inv.get("remote_synced", False))
            queued = bool(inv.get("queued_for_retry", not synced))
            err = inv.get("error")
        else:
            synced = bool(getattr(inv, "remote_synced", False))
            queued = bool(getattr(inv, "queued_for_retry", not synced))
            err = getattr(inv, "error", None)
        return {
            "graphiti_synced": synced,
            "graphiti_queued": queued,
            "graphiti_error": str(err) if err else None,
        }
    except Exception as exc:
        err_msg = str(exc) or exc.__class__.__name__
        logger.warning(
            "GraphitiService.invalidate_fact_edge offline/failed for %s (%s); queuing marker",
            fact_id,
            err_msg,
        )
        await _record_offline_graphiti_marker(
            memory_store,
            deps,
            fact_id=fact_id,
            reason=reason,
            error_msg=err_msg,
        )
        return {
            "graphiti_synced": False,
            "graphiti_queued": True,
            "graphiti_error": err_msg,
        }


def _atomic_write_yaml(target_path: Path, data: Any) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = yaml.safe_dump(
        data,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )
    fd, tmp_name = tempfile.mkstemp(
        prefix=".golden_",
        suffix=".tmp",
        dir=str(target_path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _build_calibration_snapshot(deps: Any, local_state: Dict[str, Any]) -> Dict[str, Any]:
    eng = _resolve_affect_engine(deps)
    rr = _resolve_reasoning_router(deps)
    qm = _resolve_quota_manager(deps)
    cfg = _dep(deps, "config")
    ps = _dep(deps, "privacy_state")

    if eng is not None and hasattr(eng, "desire"):
        d_cfg = eng.desire.config
        desire_weeks = {
            "week1_end_days": float(d_cfg.week1_end_days),
            "week2_3_end_days": float(d_cfg.week2_3_end_days),
            "week4_end_days": float(d_cfg.week4_end_days),
            "afterglow_hours": float(d_cfg.afterglow_hours),
        }
        player_role = str(d_cfg.player_role)
        allow_18_plus = bool(d_cfg.allow_18_plus)
        everyday_dom_sub = bool(d_cfg.everyday_dom_sub)
        snap = eng.snapshot()
        desire_stage = snap.desire_stage.value
        desire_days = float(snap.desire_days)
        humor_pct = round(clamp(float(eng.humor_level) * 100.0, 0.0, 100.0), 2)
        care_pct = round(clamp(float(eng.care_level) * 100.0, 0.0, 100.0), 2)
    else:
        desire_weeks = dict(
            local_state.get(
                "desire_weeks",
                {
                    "week1_end_days": 7.0,
                    "week2_3_end_days": 21.0,
                    "week4_end_days": 28.0,
                    "afterglow_hours": 12.0,
                },
            )
        )
        player_role = str(local_state.get("player_role", "switch"))
        allow_18_plus = bool(local_state.get("allow_18_plus", False))
        everyday_dom_sub = bool(local_state.get("everyday_dom_sub", False))
        desire_stage = str(local_state.get("desire_stage", "WEEK1_LIGHT_HINTS"))
        desire_days = float(local_state.get("desire_days", 0.0))
        humor_pct = round(clamp(float(local_state.get("humor_level", 50.0)), 0.0, 100.0), 2)
        care_pct = round(clamp(float(local_state.get("care_level", 70.0)), 0.0, 100.0), 2)

    if ps is not None and hasattr(ps, "intimacy_18_plus"):
        allow_18_plus = bool(ps.intimacy_18_plus)

    if rr is not None and hasattr(rr, "sensitivity"):
        sys2_sens = round(clamp(float(rr.sensitivity), 0.0, 1.0), 4)
    else:
        sys2_sens = round(clamp(float(local_state.get("system2_sensitivity", 0.5)), 0.0, 1.0), 4)

    it_thresh = dict(
        local_state.get(
            "inner_thoughts_thresholds",
            {"discard_max": 2, "stash_min": 3, "stash_max": 3, "speak_min": 4},
        )
    )

    if qm is not None and hasattr(qm, "status"):
        q_status = dict(qm.status())
        q_status["night_dream_reserve"] = int(
            q_status.get("night_dream_reserve_tokens", MIN_NIGHT_DREAM_RESERVE_TOKENS)
        )
    else:
        bq_cfg = getattr(cfg, "background_quotas", None) if cfg is not None else None
        q_status = dict(
            local_state.get(
                "background_quotas",
                {
                    "daily_total": int(getattr(bq_cfg, "daily_total_tokens", 5_000_000) or 5_000_000),
                    "night_dream_reserve": max(
                        MIN_NIGHT_DREAM_RESERVE_TOKENS,
                        int(getattr(bq_cfg, "min_night_dream_reserve_tokens", 250_000) or 250_000),
                    ),
                    "buckets": {},
                },
            )
        )

    vision_routing = local_state.get("vision_routing") or _default_vision_routing(deps)
    return {
        "desire_weeks": desire_weeks,
        "desire_stage": desire_stage,
        "desire_days": desire_days,
        "player_role": player_role,
        "allow_18_plus": allow_18_plus,
        "humor_level": humor_pct,
        "care_level": care_pct,
        "everyday_dom_sub": everyday_dom_sub,
        "system2_sensitivity": sys2_sens,
        "inner_thoughts_thresholds": it_thresh,
        "background_quotas": q_status,
        "vision_routing": vision_routing,
        "temporary_chat": _read_temporary_chat(deps, local_state),
    }


def calibration_router(deps_provider: Callable[[], Any]) -> APIRouter:
    """Create FastAPI router for Wave 5 Dashboard Radar, Calibration, Dossier, Quarantine/Vault & Eval Feedback."""
    router = APIRouter(tags=["dashboard"], dependencies=[Depends(_require_api_auth)])
    local_state: Dict[str, Any] = {}

    @router.get("/api/dashboard/affect/radar")
    async def get_affect_radar(window: Literal["24h", "7d", "30d"] = Query(default="24h")):
        deps = _resolve_deps(deps_provider)
        hours = _WINDOW_HOURS[window]
        eng = _resolve_affect_engine(deps)
        it_eng = _resolve_inner_thoughts(deps)
        store = _dep(deps, "memory_store")

        raw_snap = None
        raw_history: List[Dict[str, Any]] = []
        desire_payload: Dict[str, Any] = {
            "stage": "WEEK1_LIGHT_HINTS",
            "days": 0.0,
            "days_elapsed": 0.0,
            "in_decline_cooldown": False,
            "reality_bridge_active": False,
            "reality_bridge_kind": None,
            "allow_18_plus": False,
            "paused_reason": None,
            "role_dynamic": "switch_warmup",
            "curve_started_at": None,
            "last_sexting_at": None,
            "decline_cooldown_until": None,
            "config": {},
        }

        if eng is not None:
            if hasattr(eng, "snapshot"):
                raw_snap = await _maybe_await(eng.snapshot())
            if hasattr(eng, "get_history_async"):
                raw_history = list(await eng.get_history_async(hours=hours) or [])
            elif hasattr(eng, "get_history"):
                raw_history = list(eng.get_history(hours=hours) or [])

        snap_dict = _normalize_snapshot_payload(raw_snap)
        if eng is not None and hasattr(eng, "desire"):
            des = eng.desire
            days_val = round(max(0.0, _finite_float(snap_dict.get("desire_days"), 0.0)), 3)
            des_cfg_dict = des.config.model_dump(mode="json") if hasattr(des, "config") else {}
            ps = _dep(deps, "privacy_state")
            allow_18_val = bool(des_cfg_dict.get("allow_18_plus", False))
            if ps is not None and hasattr(ps, "intimacy_18_plus"):
                allow_18_val = bool(ps.intimacy_18_plus)
            desire_payload = {
                "stage": str(snap_dict.get("desire_stage") or "WEEK1_LIGHT_HINTS"),
                "days": days_val,
                "days_elapsed": days_val,
                "in_decline_cooldown": bool(snap_dict.get("in_decline_cooldown", False)),
                "reality_bridge_active": bool(snap_dict.get("reality_bridge_active", False)),
                "reality_bridge_kind": snap_dict.get("reality_bridge_kind"),
                "allow_18_plus": allow_18_val,
                "paused_reason": getattr(des, "paused_reason", None),
                "role_dynamic": str(snap_dict.get("role_dynamic") or "switch_warmup"),
                "curve_started_at": des.curve_started_at.isoformat() if getattr(des, "curve_started_at", None) else None,
                "last_sexting_at": des.last_sexting_at.isoformat() if getattr(des, "last_sexting_at", None) else None,
                "decline_cooldown_until": (
                    des.decline_cooldown_until.isoformat() if getattr(des, "decline_cooldown_until", None) else None
                ),
                "config": des_cfg_dict,
            }

        sanitized_all = [_sanitize_history_row(item) for item in raw_history if isinstance(item, dict)]
        history_rows = [row for row in sanitized_all if not row["is_daily_rollup"]]
        rollup_rows = [row for row in sanitized_all if row["is_daily_rollup"]]

        thoughts_out: List[Dict[str, Any]] = []
        if it_eng is not None and hasattr(it_eng, "list_recent"):
            try:
                recs = await _maybe_await(it_eng.list_recent(limit=30))
                for rec in recs or []:
                    if hasattr(rec, "model_dump"):
                        thoughts_out.append(rec.model_dump(mode="json"))
                    elif isinstance(rec, dict):
                        thoughts_out.append(dict(rec))
            except Exception:
                logger.warning("Failed to list inner thoughts for radar", exc_info=True)

        pose_histogram, anti_stick_ok = await _compute_pose_histogram(store, hours=hours)

        return {
            "status": "ok",
            "window": window,
            "snapshot": snap_dict,
            "history": history_rows,
            "rollups": rollup_rows,
            "desire": desire_payload,
            "inner_thoughts": thoughts_out,
            "pose_histogram": pose_histogram,
            "anti_stick_ok": anti_stick_ok,
            "temporary_chat": _read_temporary_chat(deps, local_state),
        }

    @router.get("/api/dashboard/calibration")
    async def get_calibration():
        deps = _resolve_deps(deps_provider)
        return {
            "status": "ok",
            "calibration": _build_calibration_snapshot(deps, local_state),
        }

    @router.put("/api/dashboard/calibration")
    async def update_calibration(req: CalibrationPatch):
        deps = _resolve_deps(deps_provider)
        eng = _resolve_affect_engine(deps)
        rr = _resolve_reasoning_router(deps)
        qm = _resolve_quota_manager(deps)
        cfg = _dep(deps, "config")
        ps = _dep(deps, "privacy_state")

        if req.humor_level is not None:
            if eng is not None:
                eng.humor_level = round(clamp(req.humor_level / 100.0, 0.0, 1.0), 4)
            local_state["humor_level"] = float(req.humor_level)

        if req.care_level is not None:
            if eng is not None:
                eng.care_level = round(clamp(req.care_level / 100.0, 0.0, 1.0), 4)
            local_state["care_level"] = float(req.care_level)

        # Merge desire updates
        dw_updates: Dict[str, Any] = {}
        if req.desire_weeks:
            dw_updates.update(req.desire_weeks)
        for field_name in ("week1_end_days", "week2_3_end_days", "week4_end_days", "afterglow_hours"):
            val = getattr(req, field_name)
            if val is not None:
                dw_updates[field_name] = val
        if req.player_role is not None:
            dw_updates["player_role"] = req.player_role
            local_state["player_role"] = req.player_role
        if req.allow_18_plus is not None:
            dw_updates["allow_18_plus"] = bool(req.allow_18_plus)
            local_state["allow_18_plus"] = bool(req.allow_18_plus)
        if req.everyday_dom_sub is not None:
            dw_updates["everyday_dom_sub"] = bool(req.everyday_dom_sub)
            local_state["everyday_dom_sub"] = bool(req.everyday_dom_sub)

        if eng is not None and hasattr(eng, "desire"):
            if dw_updates:
                cfg_data = eng.desire.config.model_dump()
                cfg_data.update(dw_updates)
                eng.desire.configure(type(eng.desire.config).model_validate(cfg_data))
            if hasattr(eng, "save_state_async"):
                await eng.save_state_async()
        elif dw_updates:
            cur_dw = dict(
                local_state.get(
                    "desire_weeks",
                    {
                        "week1_end_days": 7.0,
                        "week2_3_end_days": 21.0,
                        "week4_end_days": 28.0,
                        "afterglow_hours": 12.0,
                    },
                )
            )
            for k in _ALLOWED_DESIRE_WEEK_KEYS:
                if k in dw_updates:
                    cur_dw[k] = dw_updates[k]
            local_state["desire_weeks"] = cur_dw

        if req.allow_18_plus is not None and ps is not None and hasattr(ps, "update"):
            ps.update(intimacy_18_plus=bool(req.allow_18_plus), source="dashboard_calibration", reason="calibration_put")

        if req.system2_sensitivity is not None:
            sens = round(clamp(req.system2_sensitivity, 0.0, 1.0), 4)
            local_state["system2_sensitivity"] = sens
            if rr is not None and hasattr(rr, "sensitivity"):
                rr.sensitivity = sens

        if req.inner_thoughts_thresholds is not None:
            cur_it = dict(
                local_state.get(
                    "inner_thoughts_thresholds",
                    {"discard_max": 2, "stash_min": 3, "stash_max": 3, "speak_min": 4},
                )
            )
            cur_it.update(req.inner_thoughts_thresholds)
            if "stash" in req.inner_thoughts_thresholds and "stash_min" not in req.inner_thoughts_thresholds:
                cur_it["stash_min"] = req.inner_thoughts_thresholds["stash"]
            elif "stash_min" in req.inner_thoughts_thresholds:
                cur_it["stash"] = req.inner_thoughts_thresholds["stash_min"]
            if "speak" in req.inner_thoughts_thresholds and "speak_min" not in req.inner_thoughts_thresholds:
                cur_it["speak_min"] = req.inner_thoughts_thresholds["speak"]
            elif "speak_min" in req.inner_thoughts_thresholds:
                cur_it["speak"] = req.inner_thoughts_thresholds["speak_min"]
            local_state["inner_thoughts_thresholds"] = cur_it

        if req.background_quotas is not None:
            bq = dict(req.background_quotas)
            reserve_val = bq.get(
                "night_dream_reserve",
                bq.get("min_night_dream_reserve_tokens"),
            )
            new_total = bq.get("daily_total", bq.get("daily_total_tokens"))

            if qm is not None and hasattr(qm, "update_quotas"):
                if reserve_val is not None:
                    qm._min_night_dream_reserve = max(MIN_NIGHT_DREAM_RESERVE_TOKENS, int(reserve_val))
                eff_total = int(new_total) if new_total is not None else int(getattr(qm, "daily_total", 5_000_000))
                if reserve_val is not None and eff_total < int(reserve_val):
                    raise HTTPException(
                        status_code=422,
                        detail="daily_total must be >= night_dream_reserve",
                    )
                share_updates: Dict[str, float] = {}
                for bkey in _QUOTA_BUCKET_KEYS:
                    if bkey in bq:
                        share_updates[bkey] = clamp(float(bq[bkey]) / max(1, eff_total), 0.0, 1.0)
                qm.update_quotas(
                    daily_total=eff_total if new_total is not None else None,
                    bucket_shares=share_updates or None,
                )
            else:
                cur_q = dict(
                    local_state.get(
                        "background_quotas",
                        {"daily_total": 5_000_000, "night_dream_reserve": 250_000, "buckets": {}},
                    )
                )
                if new_total is not None:
                    cur_q["daily_total"] = int(new_total)
                if reserve_val is not None:
                    cur_q["night_dream_reserve"] = int(reserve_val)
                buckets = dict(cur_q.get("buckets") or {})
                for bkey in _QUOTA_BUCKET_KEYS:
                    if bkey in bq:
                        buckets[bkey] = int(bq[bkey])
                cur_q["buckets"] = buckets
                local_state["background_quotas"] = cur_q

            bq_cfg = getattr(cfg, "background_quotas", None) if cfg is not None else None
            if bq_cfg is not None:
                if new_total is not None and hasattr(bq_cfg, "daily_total_tokens"):
                    bq_cfg.daily_total_tokens = int(new_total)
                if reserve_val is not None and hasattr(bq_cfg, "min_night_dream_reserve_tokens"):
                    bq_cfg.min_night_dream_reserve_tokens = int(reserve_val)

        if req.vision_routing is not None:
            cur_vis = dict(local_state.get("vision_routing") or _default_vision_routing(deps))
            for k, v in req.vision_routing.items():
                if k in ("bg_screen", "user_photo") and isinstance(v, dict):
                    merged_sub = dict(cur_vis.get(k) or {})
                    merged_sub.update(v)
                    cur_vis[k] = merged_sub
                else:
                    cur_vis[k] = v
            local_state["vision_routing"] = cur_vis
            perc = getattr(cfg, "perception", None) if cfg is not None else None
            vis_obj = getattr(perc, "vision", None) if perc is not None else None
            if vis_obj is not None:
                if "cloud_only" in req.vision_routing and hasattr(vis_obj, "cloud_only"):
                    vis_obj.cloud_only = bool(req.vision_routing["cloud_only"])
                for pkey in ("bg_screen", "user_photo"):
                    patch_sub = req.vision_routing.get(pkey)
                    target_sub = getattr(vis_obj, pkey, None)
                    if isinstance(patch_sub, dict) and target_sub is not None:
                        for sub_k, sub_v in patch_sub.items():
                            if hasattr(target_sub, sub_k):
                                setattr(target_sub, sub_k, sub_v)

        if req.temporary_chat is not None:
            _set_temporary_chat(deps, local_state, req.temporary_chat)

        return {
            "status": "ok",
            "calibration": _build_calibration_snapshot(deps, local_state),
        }

    @router.post("/api/dashboard/calibration/desire-reset")
    async def reset_calibration_desire(req: Optional[DesireResetStageRequest] = None):
        deps = _resolve_deps(deps_provider)
        eng = _resolve_affect_engine(deps)
        if eng is None or not hasattr(eng, "desire"):
            raise HTTPException(status_code=503, detail="AffectEngine unavailable")

        stage_key = req.stage if req is not None else "afterglow"
        des = eng.desire
        cfg_data = des.config.model_dump()

        if stage_key in ("afterglow", "week1"):
            cfg_data["manual_stage_override"] = None
            des.configure(type(des.config).model_validate(cfg_data))
            des.reset(mode=stage_key)
        else:
            target_stage = _STAGE_MAP[stage_key]
            cfg_data["manual_stage_override"] = target_stage
            des.configure(type(des.config).model_validate(cfg_data))
            des.last_sexting_at = None
            des.decline_cooldown_until = None
            des.paused_reason = None

        if hasattr(eng, "save_state_async"):
            await eng.save_state_async()

        snap = eng.snapshot()
        return {
            "status": "ok",
            "stage": stage_key,
            "desire_stage": snap.desire_stage.value,
            "desire_days": snap.desire_days,
            "manual_stage_override": (
                des.config.manual_stage_override.value
                if des.config.manual_stage_override is not None
                else None
            ),
        }

    @router.get("/api/dashboard/dossier")
    async def get_dashboard_dossier(lang: str = "ru"):
        deps = _resolve_deps(deps_provider)
        ds = _resolve_dossier_store(deps)
        if ds is None:
            return {
                "status": "unavailable",
                "available": False,
                "dossier": {
                    "schema_version": 1,
                    "blocks": {},
                    "updated_at": None,
                    "last_markdown_export_at": None,
                },
                "schema": export_schema_metadata(lang=lang),
                "proposals": [],
                "proposals_pending_count": 0,
                "hierarchy": ["manual_dossier", "monika_notes", "mas_flag_lorebook"],
            }
        dossier = await ds.get_dossier()
        proposals = await ds.list_proposals(status="pending")
        return {
            "status": "ok",
            "available": True,
            "dossier": dossier.model_dump(mode="json"),
            "schema": export_schema_metadata(lang=lang),
            "proposals": [p.model_dump(mode="json") for p in proposals],
            "proposals_pending_count": len(proposals),
            "hierarchy": ["manual_dossier", "monika_notes", "mas_flag_lorebook"],
        }

    @router.put("/api/dashboard/dossier/{block_id}")
    async def update_dashboard_dossier_block(block_id: str, req: DashboardDossierPatchRequest):
        deps = _resolve_deps(deps_provider)
        ds = _resolve_dossier_store(deps)
        if ds is None:
            raise HTTPException(status_code=503, detail="DossierStore unavailable")
        if block_id not in DOSSIER_BLOCK_MAP:
            raise HTTPException(status_code=400, detail=f"Unknown dossier block_id: {block_id}")
        try:
            updated = await ds.update_block(
                block_id,
                req.data,
                source=req.source or "dashboard",
                merge=req.merge,
                export_markdown=req.export_markdown,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"status": "ok", "block": updated.model_dump(mode="json")}

    @router.post("/api/dashboard/dossier/proposals/{proposal_id}/{decision}")
    async def resolve_dashboard_dossier_proposal(
        proposal_id: str,
        decision: Literal["approve", "reject"],
        export_markdown: bool = Query(default=False),
    ):
        deps = _resolve_deps(deps_provider)
        ds = _resolve_dossier_store(deps)
        if ds is None:
            raise HTTPException(status_code=503, detail="DossierStore unavailable")
        try:
            resolved = await ds.resolve_proposal(
                proposal_id,
                decision,
                export_markdown=export_markdown,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"status": "ok", "proposal": resolved.model_dump(mode="json")}

    @router.post("/api/dashboard/dossier/export-md")
    async def export_dashboard_dossier_markdown(allow_18_plus: bool = Query(default=False)):
        deps = _resolve_deps(deps_provider)
        ds = _resolve_dossier_store(deps)
        if ds is None:
            raise HTTPException(status_code=503, detail="DossierStore unavailable")
        ps = _dep(deps, "privacy_state")
        eff_18 = bool(allow_18_plus)
        if ps is not None and hasattr(ps, "is_intimacy_allowed") and not ps.is_intimacy_allowed():
            eff_18 = False
        return await ds.export_markdown_files(allow_18_plus=eff_18)

    @router.post("/api/dashboard/facts/{fact_id}/quarantine-decision")
    async def decide_fact_quarantine(fact_id: str, req: QuarantineDecisionRequest):
        deps = _resolve_deps(deps_provider)
        store = _dep(deps, "memory_store")
        if store is None:
            raise HTTPException(status_code=503, detail="MemoryStore unavailable")

        if req.decision == "approve":
            if not hasattr(store, "confirm_quarantined_fact"):
                raise HTTPException(status_code=501, detail="Quarantine confirm not supported")
            ok = await store.confirm_quarantined_fact(fact_id)
            if not ok:
                raise HTTPException(status_code=404, detail="Факт не найден")
            return {
                "status": "ok",
                "fact_id": fact_id,
                "decision": "approve",
                "quarantine_status": "active",
                "graphiti_synced": False,
                "graphiti_queued": False,
            }

        reason = req.reason.strip() or "Отозвано из карантина через Dashboard"
        ok = await store.retract_fact(fact_id, reason)
        if not ok:
            raise HTTPException(status_code=404, detail="Факт не найден")

        graphiti_svc = _resolve_graphiti_service(deps)
        g_res = await _invalidate_graphiti_safe(
            graphiti_svc,
            store,
            deps,
            fact_id=fact_id,
            reason=reason,
        )
        return {
            "status": "ok",
            "fact_id": fact_id,
            "decision": "retract",
            "quarantine_status": "retracted",
            "reason": reason[:120],
            **g_res,
        }

    @router.post("/api/dashboard/facts/{fact_id}/vault")
    async def toggle_fact_vault(fact_id: str, req: VaultToggleRequest):
        deps = _resolve_deps(deps_provider)
        store = _dep(deps, "memory_store")
        if store is None:
            raise HTTPException(status_code=503, detail="MemoryStore unavailable")
        if not hasattr(store, "set_vault_private"):
            raise HTTPException(status_code=501, detail="Knowledge Vault not supported")

        ok = await store.set_vault_private(fact_id, bool(req.vault_private))
        if not ok:
            raise HTTPException(status_code=404, detail="Факт не найден")

        emb_store = _dep(deps, "embedding_store")
        if emb_store is not None and hasattr(emb_store, "set_vault_private"):
            try:
                await emb_store.set_vault_private(fact_id, bool(req.vault_private))
            except Exception:
                logger.warning("Failed to update embedding_store vault_private for %s", fact_id, exc_info=True)

        g_res = {"graphiti_synced": False, "graphiti_queued": False, "graphiti_error": None}
        if req.vault_private:
            graphiti_svc = _resolve_graphiti_service(deps)
            g_res = await _invalidate_graphiti_safe(
                graphiti_svc,
                store,
                deps,
                fact_id=fact_id,
                reason="vault_private",
            )

        return {
            "status": "ok",
            "fact_id": fact_id,
            "vault_private": bool(req.vault_private),
            **g_res,
        }

    @router.post("/api/calibration/sandbox-chat")
    async def calibration_sandbox_chat(req: SandboxChatRequest):
        """Ephemeral calibration preview chat: zero DB writes, zero AffectEngine mutations, zero config changes."""
        from backend.agent.engine.turn_context import TurnContext, TurnPolicy
        from backend.agent.pipeline.prompt_assembler import PromptAssembler, PromptInputs

        deps = _resolve_deps(deps_provider)
        llm_client = _dep(deps, "llm_client")
        if llm_client is None:
            agent_loop = _dep(deps, "agent_loop")
            llm_client = getattr(agent_loop, "llm_client", None) if agent_loop is not None else None
        if llm_client is None:
            raise HTTPException(
                status_code=503,
                detail="LLM-клиент не настроен. Проверь профиль в разделе «Настройки → Профили LLM».",
            )
        if not _has_configured_llm_key(llm_client):
            raise HTTPException(
                status_code=400,
                detail="Не задан API-ключ для активного облачного LLM-профиля. Укажи ключ в разделе «Настройки → Профили LLM» или переключись на локальный профиль.",
            )

        eng = _resolve_affect_engine(deps)
        ps = _dep(deps, "privacy_state")
        allow_18 = bool(ps.is_intimacy_allowed()) if ps is not None and hasattr(ps, "is_intimacy_allowed") else False

        eff_humor = float(req.humor_level) if req.humor_level is not None else (
            float(getattr(eng, "humor_level", 0.5)) * 100.0 if eng is not None else 50.0
        )
        eff_care = float(req.care_level) if req.care_level is not None else (
            float(getattr(eng, "care_level", 0.7)) * 100.0 if eng is not None else 70.0
        )
        eff_sys2 = float(req.system2_sensitivity) if req.system2_sensitivity is not None else (
            float(getattr(getattr(eng, "inner_thoughts", None), "system2_sensitivity", 0.5)) if eng is not None else 0.5
        )
        eff_stage = req.desire_stage if (allow_18 and req.desire_stage) else None

        player_name = "Игрок"
        affection = 800.0
        store = _dep(deps, "memory_store")
        if store is not None and hasattr(store, "get_core_memory"):
            try:
                core = await _maybe_await(store.get_core_memory())
                if core is not None:
                    player_name = str(getattr(core, "player_name", player_name) or player_name)
                    affection = float(getattr(core, "affection_level", affection) or affection)
            except Exception:
                pass

        assembler = PromptAssembler.from_default()
        ctx = TurnContext.create(
            policy=TurnPolicy(channel="mas", mode="dialogue"),
            turn_id="calibration_sandbox_preview",
            privacy_flags={"guest_mode": True, "privacy_shield": True},
        )
        hist_dicts = [{"role": m.role, "content": m.content} for m in req.history]
        inputs = PromptInputs(
            player_name=player_name,
            affection=affection,
            user_message=req.message,
            history=hist_dicts,
            humor_level=clamp(eff_humor / 100.0, 0.0, 1.0),
            care_level=clamp(eff_care / 100.0, 0.0, 1.0),
            allow_18_plus=allow_18,
            desire_stage=eff_stage,
        )
        assembled = assembler.assemble(ctx, inputs)
        try:
            raw_reply = await llm_client.generate(
                assembled.messages,
                temperature=0.7,
                max_tokens=512,
                channel="mas",
                raise_on_error=True,
            )
        except Exception as exc:
            raise HTTPException(
                status_code=502,
                detail=f"Не удалось получить ответ от LLM: {str(exc)[:240]}",
            ) from exc

        preview = _detect_sandbox_emotion(str(raw_reply or ""), humor_level=eff_humor, care_level=eff_care)
        return {
            "reply": preview["clean_reply"],
            "raw_reply": str(raw_reply or ""),
            "emotion_preview": {
                "tag": preview["tag"],
                "label": preview["label"],
            },
            "applied_overrides": {
                "humor_level": round(eff_humor, 1),
                "care_level": round(eff_care, 1),
                "system2_sensitivity": round(eff_sys2, 2),
                "allow_18_plus": allow_18,
            },
            "persisted": False,
        }

    @router.post("/api/dashboard/evals/feedback")
    async def submit_eval_feedback(req: EvalFeedbackRequest):
        deps = _resolve_deps(deps_provider)
        raw_path = _dep(deps, "golden_dataset_path")
        target_path = Path(raw_path) if raw_path else DEFAULT_GOLDEN_DATASET_PATH
        now_iso = datetime.now(timezone.utc).isoformat()
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", req.turn_id).strip("_") or "turn"
        case_id = f"live_feedback_{slug}"

        # Optional trace enrichment when trace_store is available
        trace_prompt = ""
        trace_channel = "mas"
        trace_store = _dep(deps, "trace_store")
        if trace_store is not None and req.trace_id and hasattr(trace_store, "get"):
            try:
                tr = await _maybe_await(trace_store.get(req.trace_id))
                if isinstance(tr, dict):
                    trace_prompt = str(tr.get("user_message") or tr.get("input") or "")[:500]
                    ch = str(tr.get("channel") or "mas").strip().lower()
                    if ch in ("mas", "proactive", "telegram"):
                        trace_channel = ch
            except Exception:
                pass

        async with _EVAL_YAML_LOCK:
            is_list_root = False
            dataset: Any
            if target_path.is_file():
                loaded = yaml.safe_load(target_path.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    is_list_root = True
                    dataset = loaded
                    cases = loaded
                elif isinstance(loaded, dict):
                    dataset = loaded
                    cases = dataset.setdefault("cases", [])
                    if not isinstance(cases, list):
                        cases = []
                        dataset["cases"] = cases
                else:
                    dataset = {
                        "version": "1.0",
                        "dataset_id": "emerald_mind_golden_v1",
                        "cases": [],
                    }
                    cases = dataset["cases"]
            else:
                dataset = {
                    "version": "1.0",
                    "dataset_id": "emerald_mind_golden_v1",
                    "cases": [],
                }
                cases = dataset["cases"]

            existing_case = None
            for item in cases:
                if isinstance(item, dict) and item.get("source_turn_id") == req.turn_id:
                    existing_case = item
                    break

            action = "updated"
            if existing_case is not None:
                existing_case["rating"] = req.rating
                existing_case["note"] = req.note
                existing_case["category"] = req.category
                if req.trace_id is not None:
                    existing_case["trace_id"] = req.trace_id
                existing_case["calibration"] = {"rating": req.rating, "note": req.note}
                existing_case["updated_at"] = now_iso
                saved_case = existing_case
            else:
                action = "created"
                existing_ids = {str(c.get("id")) for c in cases if isinstance(c, dict)}
                unique_id = case_id
                suffix = 2
                while unique_id in existing_ids:
                    unique_id = f"{case_id}_{suffix}"
                    suffix += 1
                saved_case = {
                    "id": unique_id,
                    "source": "audit_real",
                    "origin": "dashboard_live_feedback",
                    "source_turn_id": req.turn_id,
                    "trace_id": req.trace_id,
                    "category": req.category,
                    "channel": trace_channel,
                    "affection_tier": "LOVE",
                    "rating": req.rating,
                    "note": req.note,
                    "turns": [
                        {
                            "role": "user",
                            "content": trace_prompt or f"[Dashboard feedback for turn {req.turn_id}]",
                        }
                    ],
                    "calibration": {"rating": req.rating, "note": req.note},
                    "created_at": now_iso,
                    "updated_at": now_iso,
                }
                cases.append(saved_case)

            payload_to_write = cases if is_list_root else dataset
            await asyncio.to_thread(_atomic_write_yaml, target_path, payload_to_write)

        return {
            "status": "ok",
            "action": action,
            "case": saved_case,
            "dataset_path": str(target_path),
            "total_cases": len(cases),
        }

    return router


__all__ = [
    "CalibrationPatch",
    "DashboardDossierPatchRequest",
    "DesireResetStageRequest",
    "EvalFeedbackRequest",
    "QuarantineDecisionRequest",
    "VaultToggleRequest",
    "calibration_router",
]
