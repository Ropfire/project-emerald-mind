"""Webcam & Home Assistant room occupancy emotion context hub (0-photo, metadata-only)."""
from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Literal, Optional, Tuple, Union

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.security.action_log import log_action
from backend.storage.sqlite_manager import SQLiteConnectionManager

logger = logging.getLogger("monika.perception.emotions")

EMOTION_STATES = (
    "joy",
    "laughter",
    "focused",
    "tired",
    "drowsy_night",
    "annoyed",
    "sad",
    "surprised",
    "afk",
)
EMOTION_GESTURES = ("none", "nod_yes", "shake_no", "facepalm", "chin_rest")
EMOTION_SOURCE_TYPES = ("usb_webcam", "ha_occupancy")

_FORBIDDEN_MEDIA_KEYS = frozenset({
    "image",
    "frame",
    "base64",
    "photo",
    "screenshot",
    "pixels",
    "jpeg",
    "jpg",
    "png",
    "bmp",
    "webp",
    "data_uri",
    "frame_b64",
    "image_b64",
    "image_base64",
    "frame_base64",
    "photo_base64",
    "raw_frame",
    "raw_bytes",
    "video",
})

_STATE_INTUITION_HINTS: Dict[str, str] = {
    "joy": "Чувствуется, что игрок сейчас улыбается и в тёплом, светлом настроении.",
    "laughter": "Игрок сейчас искренне смеётся — можно живо разделить его радость.",
    "focused": "Игрок сейчас спокойно сосредоточен (не сбивай фокус лишней суетой).",
    "tired": "Кажется, игрок подустал или зевает — говори мягче, бережно и без давления.",
    "drowsy_night": "Похоже, игрок уже клюёт носом в поздний час — прояви тихую, нежную заботу о его сне без громких реплик.",
    "annoyed": "Похоже, игрок сейчас напряжён или слегка раздражён — сохраняй спокойный, тёплый и тактичный тон.",
    "sad": "Кажется, игрок сейчас немного грустит или подавлен — поддержи его тепло и деликатно.",
    "surprised": "Игрок выглядит заметно удивлённым.",
    "afk": "Похоже, игрока сейчас нет за столом.",
}

_BAR_METRIC_KEYS = ("smile", "jaw_open", "mouth_open", "eye_squint", "eye_closed", "brow_down", "frown", "gaze_score", "ear", "mar")


def _contains_forbidden_media(obj: Any, _depth: int = 0) -> Optional[str]:
    if _depth > 5:
        return None
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k or "").strip().lower()
            if kl in _FORBIDDEN_MEDIA_KEYS or any(
                tok in kl for tok in ("image", "frame", "base64", "photo", "screenshot", "pixel")
            ):
                return f"Forbidden media field: {k}"
            nested = _contains_forbidden_media(v, _depth + 1)
            if nested:
                return nested
    elif isinstance(obj, list):
        for item in obj[:32]:
            nested = _contains_forbidden_media(item, _depth + 1)
            if nested:
                return nested
    elif isinstance(obj, str):
        low = obj.strip().lower()
        if low.startswith("data:image/") or low.startswith("data:video/"):
            return "Forbidden inline media URI"
    return None


class EmotionPulse(BaseModel):
    """Strict metadata-only pulse matching the shared w5-webcam-pc <-> backend contract."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    camera_id: str = Field(..., min_length=1, max_length=64)
    room_name: str = Field(..., min_length=1, max_length=64)
    source_type: Literal["usb_webcam", "ha_occupancy"]
    state: Literal[
        "joy",
        "laughter",
        "focused",
        "tired",
        "drowsy_night",
        "annoyed",
        "sad",
        "surprised",
        "afk",
    ]
    confidence: float = Field(..., ge=0.0, le=1.0)
    gaze_on_mas: bool
    gesture: Literal["none", "nod_yes", "shake_no", "facepalm", "chin_rest"]
    presence: bool
    faces_count: int = Field(..., ge=0, le=32)
    ambient_lux_low: bool
    model_name: str = Field(..., min_length=1, max_length=64)
    inference_ms: float = Field(..., ge=0.0, le=60000.0)
    raw_metrics: Optional[Dict[str, Union[float, int, bool, str]]] = None

    @model_validator(mode="before")
    @classmethod
    def _reject_media_fields(cls, data: Any) -> Any:
        if isinstance(data, dict):
            err = _contains_forbidden_media(data)
            if err:
                raise ValueError(err)
            rm = data.get("raw_metrics")
            if isinstance(rm, dict) and len(rm) > 32:
                raise ValueError("raw_metrics exceeds 32 scalar entries")
            if isinstance(rm, dict):
                for mk, mv in rm.items():
                    if isinstance(mv, str) and len(mv) > 120:
                        raise ValueError(f"raw_metrics['{mk}'] string too long")
                    if not isinstance(mv, (int, float, bool, str)):
                        raise ValueError(f"raw_metrics['{mk}'] must be scalar")
        return data


class HAOccupancyEvent(BaseModel):
    """Lightweight Home Assistant room occupancy event (`binary_sensor.*_occupancy`), zero RTSP/ONNX."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    entity_id: str = Field(..., min_length=5, max_length=128)
    room_name: Optional[str] = Field(default=None, min_length=1, max_length=64)
    occupied: Optional[bool] = None
    state: Optional[Literal["on", "off", "true", "false", "1", "0"]] = None
    confidence: float = Field(default=0.95, ge=0.0, le=1.0)
    ambient_lux_low: bool = False

    @model_validator(mode="before")
    @classmethod
    def _validate_ha_payload(cls, data: Any) -> Any:
        if isinstance(data, dict):
            err = _contains_forbidden_media(data)
            if err:
                raise ValueError(err)
            eid = str(data.get("entity_id") or "").strip().lower()
            if not (eid.startswith("binary_sensor.") and eid.endswith("_occupancy")):
                raise ValueError("entity_id must match binary_sensor.*_occupancy")
        return data

    def resolved_occupied(self) -> bool:
        if self.occupied is not None:
            return bool(self.occupied)
        if self.state is not None:
            return str(self.state).strip().lower() in ("on", "true", "1")
        return False

    def resolved_room(self) -> str:
        if self.room_name and self.room_name.strip():
            return self.room_name.strip()
        slug = self.entity_id.strip()[len("binary_sensor."):]
        if slug.endswith("_occupancy"):
            slug = slug[:-len("_occupancy")]
        return slug.replace("_", " ").strip() or "room"


class EmotionSettings(BaseModel):
    """Persistent user-controlled webcam & room-eye settings (strictly opt-in)."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    enabled: bool = False
    user_opt_in: bool = False
    model_name: Literal["mediapipe_blendshapes", "onnx_hsemotion"] = "mediapipe_blendshapes"
    ram_only: bool = True
    mas_monitor_position: Literal["left", "center", "right"] = "center"
    proactive_cooldown_seconds: float = Field(default=1200.0, ge=900.0, le=7200.0)
    fps_cap: float = Field(default=2.5, ge=0.5, le=3.0)
    game_fps_cap: float = Field(default=0.5, ge=0.2, le=1.0)
    ha_enabled: bool = False
    ha_allowed_rooms: List[str] = Field(default_factory=list, max_length=32)
    ha_lan_only: bool = True


class EmotionContextHub:
    """
    Central backend coordinator for webcam emotion metadata & HA room occupancy.

    Privacy guarantees:
    - Opt-in only (`enabled=False` by default); no agent/LLM/Recipe enable path exists.
    - Accepts strictly non-binary `EmotionPulse` JSON metadata.
    - 30-min RAM ring buffer; optional aggregated `emotion_daily_summary` SQLite table
      completely disabled when `ram_only=True`.
    - `faces_count >= 2` (>=2s hysteresis) syncs directly with `PrivacyState.guest_mode`
      and auto-exits on return to 1 face.
    """

    def __init__(
        self,
        db_path: Optional[Union[str, Path]] = None,
        *,
        settings_path: Optional[Union[str, Path]] = None,
        privacy_state: Optional[Any] = None,
        mood_engine: Optional[Any] = None,
        milestone_engine: Optional[Any] = None,
        notification_router: Optional[Any] = None,
        telegram_bridge: Optional[Any] = None,
        watch_together_service: Optional[Any] = None,
        perception_service: Optional[Any] = None,
        break_reminder_engine: Optional[Any] = None,
        window_seconds: float = 1800.0,
        proactive_cooldown_seconds: float = 1200.0,
        afk_telegram_seconds: float = 600.0,
        now_mono_fn: Optional[Callable[[], float]] = None,
        now_utc_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db_path = str(Path(db_path).resolve()) if db_path else None
        self.settings_path = Path(settings_path) if settings_path else (
            Path(self.db_path).parent / "emotion_settings.json" if self.db_path else None
        )
        self.privacy_state = privacy_state
        self.mood_engine = mood_engine
        self.milestone_engine = milestone_engine
        self.notification_router = notification_router
        self.telegram_bridge = telegram_bridge
        self.watch_together_service = watch_together_service
        self.perception_service = perception_service
        self.break_reminder_engine = break_reminder_engine

        self.window_seconds = max(60.0, float(window_seconds))
        self.afk_telegram_seconds = max(60.0, float(afk_telegram_seconds))
        self._now_mono = now_mono_fn or time.monotonic
        self._now_utc = now_utc_fn or (lambda: datetime.now(timezone.utc))
        self._lock = threading.RLock()

        self.settings = EmotionSettings(
            proactive_cooldown_seconds=max(900.0, min(7200.0, float(proactive_cooldown_seconds)))
        )
        self._load_settings()

        self._buffer: Deque[Dict[str, Any]] = deque(maxlen=5400)
        self._latest_pulse: Optional[Dict[str, Any]] = None
        self._latest_mono: float = 0.0
        self._sources: Dict[str, Dict[str, Any]] = {}
        self._ha_rooms: Dict[str, Dict[str, Any]] = {}
        self._model_stats: Dict[str, Dict[str, Any]] = {}

        # Temporal state trackers
        self._state_since_mono: Dict[str, float] = {}
        self._current_state: Optional[str] = None
        self._current_state_since: float = 0.0
        self._gaze_since_mono: Optional[float] = None
        self._afk_since_mono: Optional[float] = None
        self._afk_escalated_at: Optional[float] = None
        self._last_proactive_mono: float = -100000.0
        self._last_mood_sync_mono: float = -100000.0
        self._last_break_hint_mono: float = -100000.0
        self._first_webcam_recorded: bool = False

        # Confirmation nod gating (nod_yes / shake_no accepted ONLY when True)
        self._awaiting_confirmation: bool = False
        self._confirmation_question_id: Optional[str] = None
        self._pending_confirmation_gesture: Optional[str] = None
        self._pending_confirmation_mono: float = 0.0

        # 5-second numeric calibration state (0 photos)
        self._calibration: Dict[str, Any] = {
            "active": False,
            "completed": False,
            "started_mono": 0.0,
            "duration_seconds": 5.0,
            "monitor_pos": self.settings.mas_monitor_position,
            "sample_count": 0,
            "live_bars": {},
            "baseline_offset": {},
        }

        self._manager: Optional[SQLiteConnectionManager] = None
        self._db: Any = None

    def _load_settings(self) -> None:
        if self.settings_path is None or not self.settings_path.is_file():
            return
        try:
            raw = json.loads(self.settings_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self.settings = EmotionSettings.model_validate(raw)
        except Exception as exc:
            logger.debug("Failed to load emotion settings: %s", exc)

    def _save_settings(self) -> None:
        if self.settings_path is None:
            return
        try:
            self.settings_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.settings_path.with_suffix(".tmp")
            tmp.write_text(self.settings.model_dump_json(indent=2), encoding="utf-8")
            tmp.replace(self.settings_path)
        except Exception as exc:
            logger.debug("Failed to save emotion settings: %s", exc)

    async def initialize(self) -> None:
        """Acquire DB manager only if SQLite daily summary mode is enabled (RAM-only = 0 DB ops)."""
        if self.settings.ram_only or not self.db_path:
            return
        await self._ensure_sqlite_table()

    async def _ensure_sqlite_table(self) -> None:
        if not self.db_path or self._db is not None:
            return
        db_file = Path(self.db_path)
        db_file.parent.mkdir(parents=True, exist_ok=True)
        mgr = SQLiteConnectionManager.for_path(self.db_path)
        conn = await mgr.acquire()
        self._manager = mgr
        self._db = conn
        async with mgr.write_transaction():
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS emotion_daily_summary (
                    date_iso TEXT NOT NULL,
                    room_name TEXT NOT NULL,
                    state TEXT NOT NULL,
                    pulse_count INTEGER NOT NULL DEFAULT 0,
                    total_confidence REAL NOT NULL DEFAULT 0.0,
                    gaze_count INTEGER NOT NULL DEFAULT 0,
                    last_model TEXT NOT NULL DEFAULT '',
                    avg_inference_ms REAL NOT NULL DEFAULT 0.0,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (date_iso, room_name, state)
                )
                """
            )

    async def close(self) -> None:
        if self._manager is not None:
            self._db = None
            mgr = self._manager
            self._manager = None
            await mgr.release()

    def set_awaiting_confirmation(self, awaiting: bool, *, question_id: Optional[str] = None) -> None:
        with self._lock:
            self._awaiting_confirmation = bool(awaiting)
            self._confirmation_question_id = question_id if awaiting else None
            if not awaiting:
                self._pending_confirmation_gesture = None

    def consume_confirmation_gesture(self) -> Optional[str]:
        with self._lock:
            gest = self._pending_confirmation_gesture
            self._pending_confirmation_gesture = None
            return gest

    def start_calibration(self, *, monitor_pos: Optional[str] = None, duration_seconds: float = 5.0) -> Dict[str, Any]:
        with self._lock:
            now_m = self._now_mono()
            pos = monitor_pos if monitor_pos in ("left", "center", "right") else self.settings.mas_monitor_position
            if pos != self.settings.mas_monitor_position:
                self.settings = self.settings.model_copy(update={"mas_monitor_position": pos})
                self._save_settings()
            self._calibration = {
                "active": True,
                "completed": False,
                "started_mono": now_m,
                "duration_seconds": max(1.0, min(15.0, float(duration_seconds))),
                "monitor_pos": pos,
                "sample_count": 0,
                "live_bars": {},
                "baseline_offset": {},
            }
        log_action("perception", "emotion.calibration_start", actor="user", details={"monitor_pos": pos})
        return self.calibration_status()

    def finish_calibration(self, *, baseline_offset: Optional[Dict[str, float]] = None) -> Dict[str, Any]:
        with self._lock:
            offsets = dict(self._calibration.get("baseline_offset") or {})
            if isinstance(baseline_offset, dict):
                for k, v in baseline_offset.items():
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        offsets[str(k)[:32]] = round(float(v), 4)
            elif self._calibration.get("live_bars"):
                for k, v in self._calibration["live_bars"].items():
                    if isinstance(v, (int, float)):
                        offsets[str(k)[:32]] = round(float(v), 4)
            self._calibration["active"] = False
            self._calibration["completed"] = True
            self._calibration["baseline_offset"] = offsets
        log_action("perception", "emotion.calibration_finish", actor="user", details={"keys": sorted(offsets.keys())})
        return self.calibration_status()

    def reset_calibration(self) -> Dict[str, Any]:
        with self._lock:
            self._calibration = {
                "active": False,
                "completed": False,
                "started_mono": 0.0,
                "duration_seconds": 5.0,
                "monitor_pos": self.settings.mas_monitor_position,
                "sample_count": 0,
                "live_bars": {},
                "baseline_offset": {},
            }
        return self.calibration_status()

    def calibration_status(self) -> Dict[str, Any]:
        with self._lock:
            now_m = self._now_mono()
            cal = dict(self._calibration)
            active = bool(cal.get("active"))
            dur = float(cal.get("duration_seconds") or 5.0)
            elapsed = max(0.0, now_m - float(cal.get("started_mono") or 0.0)) if active else 0.0
            remaining = max(0.0, round(dur - elapsed, 1)) if active else 0.0
            if active and remaining <= 0.0 and cal.get("sample_count", 0) > 0:
                cal["active"] = False
                cal["completed"] = True
                self._calibration["active"] = False
                self._calibration["completed"] = True
            return {
                "active": bool(cal.get("active")),
                "completed": bool(cal.get("completed")),
                "duration_seconds": dur,
                "remaining_seconds": remaining,
                "monitor_pos": cal.get("monitor_pos", self.settings.mas_monitor_position),
                "sample_count": int(cal.get("sample_count", 0)),
                "live_bars": dict(cal.get("live_bars") or {}),
                "has_baseline_vector": bool(cal.get("baseline_offset")),
            }

    def update_settings(self, patch: Dict[str, Any], *, actor: str = "user") -> Dict[str, Any]:
        """Update settings from authenticated user/dashboard controls (never callable by LLM/Recipes)."""
        with self._lock:
            merged = self.settings.model_dump()
            for key, val in (patch or {}).items():
                if key in merged and val is not None:
                    merged[key] = val
            if "enabled" in (patch or {}) and patch["enabled"] is True and "user_opt_in" not in (patch or {}):
                merged["user_opt_in"] = True
            if "enabled" in (patch or {}) and patch["enabled"] is False and "user_opt_in" not in (patch or {}):
                merged["user_opt_in"] = False
            self.settings = EmotionSettings.model_validate(merged)
            self._save_settings()
        log_action(
            "privacy",
            "emotion.settings_update",
            actor=actor[:32],
            details={
                "enabled": self.settings.enabled,
                "ha_enabled": self.settings.ha_enabled,
                "model_name": self.settings.model_name,
                "ram_only": self.settings.ram_only,
                "mas_monitor_position": self.settings.mas_monitor_position,
            },
        )
        return self.settings.model_dump()

    def disable_all(self, *, source: str = "user", reason: str = "manual_disable") -> Dict[str, Any]:
        """Immediate panic/privacy disable of webcam & HA room eyes (writes audit.log)."""
        with self._lock:
            self.settings = self.settings.model_copy(
                update={"enabled": False, "user_opt_in": False, "ha_enabled": False}
            )
            self._save_settings()
            self._latest_pulse = None
            self._latest_mono = 0.0
            self._current_state = None
            self._gaze_since_mono = None
            self._afk_since_mono = None
            self._awaiting_confirmation = False
            self._pending_confirmation_gesture = None
            self._calibration["active"] = False
            for src in self._sources.values():
                src["active"] = False
            for room in self._ha_rooms.values():
                room["occupied"] = False
            if self.privacy_state is not None and hasattr(self.privacy_state, "update_faces_count"):
                try:
                    self.privacy_state.update_faces_count(1, enter_hysteresis_seconds=0.0, exit_hysteresis_seconds=0.0)
                except Exception:
                    pass
        log_action(
            "privacy",
            "webcam.disabled",
            actor=str(source or "user")[:32],
            details={"reason": str(reason or "manual_disable")[:120], "ram_only": self.settings.ram_only},
        )
        return self.status()

    def _prune_buffer_locked(self, now_m: float) -> None:
        cutoff = now_m - self.window_seconds
        while self._buffer and self._buffer[0].get("mono_ts", 0.0) < cutoff:
            self._buffer.popleft()

    def _record_model_timing_locked(self, model_name: str, inference_ms: float, now_iso: str) -> None:
        rec = self._model_stats.setdefault(
            model_name,
            {"model_name": model_name, "samples": 0, "total_ms": 0.0, "last_ms": 0.0, "avg_ms": 0.0, "max_ms": 0.0, "updated_at": now_iso},
        )
        ms = max(0.0, float(inference_ms))
        rec["samples"] += 1
        rec["total_ms"] += ms
        rec["last_ms"] = round(ms, 2)
        rec["avg_ms"] = round(rec["total_ms"] / rec["samples"], 2)
        rec["max_ms"] = round(max(rec["max_ms"], ms), 2)
        rec["updated_at"] = now_iso

    def _update_calibration_bars_locked(self, pulse: EmotionPulse, now_m: float) -> None:
        if not self._calibration.get("active"):
            return
        dur = float(self._calibration.get("duration_seconds") or 5.0)
        elapsed = now_m - float(self._calibration.get("started_mono") or 0.0)
        bars: Dict[str, float] = {}
        if isinstance(pulse.raw_metrics, dict):
            for k in _BAR_METRIC_KEYS:
                v = pulse.raw_metrics.get(k)
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    bars[k] = round(max(0.0, min(1.0, float(v))), 3)
        if not bars:
            bars = {
                "smile": round(pulse.confidence if pulse.state in ("joy", "laughter") else 0.1, 3),
                "gaze_score": 1.0 if pulse.gaze_on_mas else 0.2,
                "confidence": round(pulse.confidence, 3),
            }
        self._calibration["live_bars"] = bars
        self._calibration["sample_count"] = int(self._calibration.get("sample_count", 0)) + 1
        prev = self._calibration.get("baseline_offset") or {}
        n = self._calibration["sample_count"]
        for k, v in bars.items():
            old = float(prev.get(k, 0.0))
            prev[k] = round(((old * (n - 1)) + v) / n, 4)
        self._calibration["baseline_offset"] = prev
        if elapsed >= dur:
            self._calibration["active"] = False
            self._calibration["completed"] = True

    def _detect_gaming_tilt_locked(self, pulse: EmotionPulse) -> bool:
        if pulse.state != "annoyed" and pulse.gesture != "facepalm":
            return False
        if self.perception_service is not None and hasattr(self.perception_service, "latest"):
            try:
                lat = self.perception_service.latest() or {}
                if str(lat.get("kind") or "").lower() == "game":
                    return True
            except Exception:
                pass
        return False

    def _mirror_hint_for_pulse(self, pulse: EmotionPulse, gaze_sustained: bool) -> Optional[Dict[str, Any]]:
        if not pulse.presence or pulse.state == "afk":
            return None
        if pulse.state == "laughter":
            return {"expression": "1hub", "return_after_seconds": 10.0, "reason": "laughter"}
        if pulse.state == "joy" and pulse.confidence >= 0.55:
            return {"expression": "1hua", "return_after_seconds": 10.0, "reason": "smile"}
        if gaze_sustained and pulse.confidence >= 0.50:
            return {"expression": "1ekbfa", "return_after_seconds": 8.0, "reason": "gaze_on_mas"}
        return None

    async def _write_daily_summary(self, pulse: EmotionPulse, now_dt: datetime) -> None:
        if self.settings.ram_only or not self.db_path:
            return
        await self._ensure_sqlite_table()
        if self._db is None or self._manager is None:
            return
        date_iso = now_dt.date().isoformat()
        now_iso = now_dt.isoformat()
        gaze_inc = 1 if pulse.gaze_on_mas else 0
        async with self._manager.write_transaction() as conn:
            cur = await conn.execute(
                """
                SELECT pulse_count, total_confidence, gaze_count, avg_inference_ms
                FROM emotion_daily_summary
                WHERE date_iso = ? AND room_name = ? AND state = ?
                """,
                (date_iso, pulse.room_name, pulse.state),
            )
            row = await cur.fetchone()
            if row is None:
                await conn.execute(
                    """
                    INSERT INTO emotion_daily_summary
                    (date_iso, room_name, state, pulse_count, total_confidence, gaze_count, last_model, avg_inference_ms, updated_at)
                    VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?)
                    """,
                    (
                        date_iso,
                        pulse.room_name,
                        pulse.state,
                        round(pulse.confidence, 4),
                        gaze_inc,
                        pulse.model_name,
                        round(pulse.inference_ms, 2),
                        now_iso,
                    ),
                )
            else:
                cnt = int(row[0]) + 1
                tot_conf = float(row[1]) + float(pulse.confidence)
                gaze_cnt = int(row[2]) + gaze_inc
                prev_avg_ms = float(row[3])
                new_avg_ms = ((prev_avg_ms * int(row[0])) + float(pulse.inference_ms)) / cnt
                await conn.execute(
                    """
                    UPDATE emotion_daily_summary
                    SET pulse_count = ?, total_confidence = ?, gaze_count = ?,
                        last_model = ?, avg_inference_ms = ?, updated_at = ?
                    WHERE date_iso = ? AND room_name = ? AND state = ?
                    """,
                    (
                        cnt,
                        round(tot_conf, 4),
                        gaze_cnt,
                        pulse.model_name,
                        round(new_avg_ms, 2),
                        now_iso,
                        date_iso,
                        pulse.room_name,
                        pulse.state,
                    ),
                )

    def _sync_integrations(self, pulse: EmotionPulse, now_m: float, now_dt: datetime) -> None:
        # 1. MoodEngine gentle sync (rate-limited to avoid hammering mood_state.json)
        if self.mood_engine is not None and (now_m - self._last_mood_sync_mono) >= 20.0:
            try:
                if pulse.state in ("joy", "laughter") and pulse.confidence >= 0.55:
                    self.mood_engine.valence = max(-1.0, min(1.0, float(self.mood_engine.valence) + 0.03))
                    self.mood_engine.affection_warmth = max(0.0, min(1.0, float(self.mood_engine.affection_warmth) + 0.02))
                    self._last_mood_sync_mono = now_m
                elif pulse.state in ("tired", "drowsy_night"):
                    self.mood_engine.energy = max(0.0, min(1.0, min(float(self.mood_engine.energy), 0.36)))
                    self.mood_engine.affection_warmth = max(0.0, min(1.0, float(self.mood_engine.affection_warmth) + 0.02))
                    self.mood_engine._caring_note = _STATE_INTUITION_HINTS[pulse.state]
                    self._last_mood_sync_mono = now_m
                elif pulse.state in ("sad", "annoyed"):
                    self.mood_engine._caring_note = _STATE_INTUITION_HINTS[pulse.state]
                    self._last_mood_sync_mono = now_m
            except Exception:
                logger.debug("MoodEngine webcam sync skipped", exc_info=True)

        # 2. BreakReminderEngine gentle tiredness signal
        if self.break_reminder_engine is not None and pulse.state in ("tired", "drowsy_night"):
            if (now_m - self._last_break_hint_mono) >= 120.0:
                self._last_break_hint_mono = now_m
                try:
                    if hasattr(self.break_reminder_engine, "active_eyes_min"):
                        self.break_reminder_engine.active_eyes_min = max(
                            float(getattr(self.break_reminder_engine, "active_eyes_min", 0.0)),
                            55.0,
                        )
                except Exception:
                    pass

        # 3. AFK > 10 min -> MASNotificationRouter Telegram escalation readiness
        if self.notification_router is not None and self._afk_since_mono is not None:
            afk_elapsed = now_m - self._afk_since_mono
            if afk_elapsed >= self.afk_telegram_seconds and self._afk_escalated_at is None:
                self._afk_escalated_at = now_m
                try:
                    if hasattr(self.notification_router, "on_telemetry_heartbeat"):
                        self.notification_router.on_telemetry_heartbeat({
                            "idle_seconds": afk_elapsed,
                            "os_presence": "away",
                        })
                except Exception:
                    pass

        # 4. Watch-Together live emotion hook (if active session exists)
        if self.watch_together_service is not None and getattr(self.watch_together_service, "active_session", None) is not None:
            try:
                setattr(
                    self.watch_together_service,
                    "latest_viewer_emotion",
                    {
                        "state": pulse.state,
                        "confidence": pulse.confidence,
                        "gesture": pulse.gesture,
                        "ts": now_dt.isoformat(),
                    },
                )
            except Exception:
                pass

    async def accept_pulse(self, pulse_data: Union[EmotionPulse, Dict[str, Any]]) -> Dict[str, Any]:
        """Ingest one validated `EmotionPulse`, update RAM ring buffer, PrivacyState & integrations."""
        pulse = pulse_data if isinstance(pulse_data, EmotionPulse) else EmotionPulse.model_validate(pulse_data)
        now_m = self._now_mono()
        now_dt = self._now_utc()
        now_iso = now_dt.isoformat()

        # Always keep PrivacyState faces_count hysteresis accurate while webcam is active,
        # OR check opt-in gating:
        if pulse.source_type == "usb_webcam" and not self.settings.enabled and not self._calibration.get("active"):
            return {
                "accepted": False,
                "paused": True,
                "reason": "camera_disabled_opt_in",
                "guest_mode": bool(self.privacy_state.guest_mode) if self.privacy_state else False,
                "settings": self._sync_settings_payload(),
            }
        if pulse.source_type == "ha_occupancy" and not self.settings.ha_enabled:
            return {
                "accepted": False,
                "paused": True,
                "reason": "ha_occupancy_disabled",
                "guest_mode": bool(self.privacy_state.guest_mode) if self.privacy_state else False,
                "settings": self._sync_settings_payload(),
            }

        # Sync 2+ faces hysteresis with unified PrivacyState
        privacy_snap: Dict[str, Any] = {}
        if pulse.source_type == "usb_webcam" and self.privacy_state is not None and hasattr(self.privacy_state, "update_faces_count"):
            privacy_snap = self.privacy_state.update_faces_count(
                pulse.faces_count,
                enter_hysteresis_seconds=2.0,
                exit_hysteresis_seconds=2.0,
                now_mono=now_m,
            )

        privacy_shield = bool(
            self.privacy_state is not None
            and hasattr(self.privacy_state, "is_privacy_shield")
            and self.privacy_state.is_privacy_shield()
        )
        if privacy_shield:
            return {
                "accepted": False,
                "paused": True,
                "reason": "privacy_shield",
                "guest_mode": bool(privacy_snap.get("guest_mode", False)),
            }

        confirmed_gesture: Optional[str] = None
        gaze_sustained = False
        gaming_tilt = False
        trigger_milestone = False

        with self._lock:
            self._prune_buffer_locked(now_m)
            self._update_calibration_bars_locked(pulse, now_m)
            self._record_model_timing_locked(pulse.model_name, pulse.inference_ms, now_iso)

            # Confirmation gating for nod_yes / shake_no
            effective_gesture = pulse.gesture
            if pulse.gesture in ("nod_yes", "shake_no"):
                if self._awaiting_confirmation:
                    confirmed_gesture = pulse.gesture
                    self._pending_confirmation_gesture = pulse.gesture
                    self._pending_confirmation_mono = now_m
                else:
                    effective_gesture = "none"

            # Gaze sustain (2s+)
            if pulse.gaze_on_mas and pulse.presence and pulse.state != "afk":
                if self._gaze_since_mono is None:
                    self._gaze_since_mono = now_m
                gaze_sustained = (now_m - self._gaze_since_mono) >= 2.0
            else:
                self._gaze_since_mono = None

            # AFK duration tracking
            if pulse.state == "afk" or not pulse.presence:
                if self._afk_since_mono is None:
                    self._afk_since_mono = now_m
            else:
                self._afk_since_mono = None
                self._afk_escalated_at = None

            # State duration tracking
            if self._current_state != pulse.state:
                self._current_state = pulse.state
                self._current_state_since = now_m
            self._state_since_mono[pulse.state] = self._current_state_since

            gaming_tilt = self._detect_gaming_tilt_locked(pulse)

            entry = {
                **pulse.model_dump(),
                "gesture": effective_gesture,
                "confirmed_gesture": confirmed_gesture,
                "gaze_sustained": gaze_sustained,
                "gaming_tilt": gaming_tilt,
                "quiet_night_care": pulse.state == "drowsy_night",
                "ts": now_iso,
                "mono_ts": now_m,
            }
            self._buffer.append(entry)
            self._latest_pulse = entry
            self._latest_mono = now_m
            self._sources[pulse.camera_id] = {
                "camera_id": pulse.camera_id,
                "room_name": pulse.room_name,
                "source_type": pulse.source_type,
                "active": True,
                "state": pulse.state,
                "confidence": pulse.confidence,
                "presence": pulse.presence,
                "faces_count": pulse.faces_count,
                "model_name": pulse.model_name,
                "inference_ms": pulse.inference_ms,
                "updated_at": now_iso,
            }

            if (
                pulse.source_type == "usb_webcam"
                and pulse.presence
                and not self._first_webcam_recorded
                and self.milestone_engine is not None
            ):
                self._first_webcam_recorded = True
                trigger_milestone = True

        self._sync_integrations(pulse, now_m, now_dt)

        if not self.settings.ram_only:
            await self._write_daily_summary(pulse, now_dt)

        if trigger_milestone and hasattr(self.milestone_engine, "record_capability_success"):
            try:
                await self.milestone_engine.record_capability_success(
                    "first_webcam_eyes",
                    channel="webcam",
                    context_meta={"camera_id": pulse.camera_id, "state": pulse.state},
                )
            except Exception:
                logger.debug("first_webcam_eyes milestone hook skipped", exc_info=True)

        mirror_hint = self._mirror_hint_for_pulse(pulse, gaze_sustained)
        return {
            "accepted": True,
            "state": pulse.state,
            "confidence": pulse.confidence,
            "gesture": effective_gesture,
            "confirmed_gesture": confirmed_gesture,
            "awaiting_confirmation": self._awaiting_confirmation,
            "gaze_sustained": gaze_sustained,
            "quiet_night_care": pulse.state == "drowsy_night",
            "gaming_tilt": gaming_tilt,
            "mirror_hint": mirror_hint,
            "guest_mode": bool(privacy_snap.get("guest_mode", getattr(self.privacy_state, "guest_mode", False))),
            "ram_only": self.settings.ram_only,
            "ts": now_iso,
            "mono_ts": round(now_m, 3),
            "settings": self._sync_settings_payload(),
        }

    def _sync_settings_payload(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "enabled": self.settings.enabled,
                "ha_enabled": self.settings.ha_enabled,
                "model_name": self.settings.model_name,
                "mas_monitor_position": self.settings.mas_monitor_position,
                "fps_cap": self.settings.fps_cap,
                "game_fps_cap": self.settings.game_fps_cap,
                "calibrating": bool(self._calibration.get("active")),
            }

    async def accept_ha_occupancy(self, event_data: Union[HAOccupancyEvent, Dict[str, Any]]) -> Dict[str, Any]:
        """Process Home Assistant `binary_sensor.*_occupancy` event without RTSP or server ONNX."""
        evt = event_data if isinstance(event_data, HAOccupancyEvent) else HAOccupancyEvent.model_validate(event_data)
        if not self.settings.ha_enabled:
            return {"accepted": False, "paused": True, "reason": "ha_occupancy_disabled"}

        room = evt.resolved_room()
        allowlist = [r.strip().lower() for r in (self.settings.ha_allowed_rooms or []) if r.strip()]
        if allowlist and room.lower() not in allowlist and evt.entity_id.lower() not in allowlist:
            log_action(
                "privacy",
                "ha_occupancy.blocked_room",
                status="denied",
                actor="ha",
                details={"entity_id": evt.entity_id, "room": room},
            )
            return {"accepted": False, "blocked": True, "reason": "room_not_in_allowlist", "room": room}

        occupied = evt.resolved_occupied()
        now_iso = self._now_utc().isoformat()
        with self._lock:
            self._ha_rooms[room] = {
                "entity_id": evt.entity_id,
                "room_name": room,
                "occupied": occupied,
                "updated_at": now_iso,
            }
            self._sources[evt.entity_id] = {
                "camera_id": evt.entity_id,
                "room_name": room,
                "source_type": "ha_occupancy",
                "active": occupied,
                "state": "focused" if occupied else "afk",
                "confidence": evt.confidence,
                "presence": occupied,
                "faces_count": 1 if occupied else 0,
                "model_name": "ha_binary_sensor",
                "inference_ms": 0.0,
                "updated_at": now_iso,
            }

        if not self.settings.ram_only:
            pulse = EmotionPulse(
                camera_id=evt.entity_id,
                room_name=room,
                source_type="ha_occupancy",
                state="focused" if occupied else "afk",
                confidence=evt.confidence,
                gaze_on_mas=False,
                gesture="none",
                presence=occupied,
                faces_count=1 if occupied else 0,
                ambient_lux_low=evt.ambient_lux_low,
                model_name="ha_binary_sensor",
                inference_ms=0.0,
            )
            await self._write_daily_summary(pulse, self._now_utc())

        return {
            "accepted": True,
            "source_type": "ha_occupancy",
            "entity_id": evt.entity_id,
            "room_name": room,
            "occupied": occupied,
            "ts": now_iso,
        }

    def should_trigger_proactive(self, state: Optional[str] = None, *, now_mono: Optional[float] = None) -> bool:
        """Enforce proactive emotion cooldown (15-30+ min) and sustained state duration (20s+ / 5s night)."""
        with self._lock:
            if not self.settings.enabled:
                return False
            if self.privacy_state is not None and hasattr(self.privacy_state, "should_suppress_personal_notifications"):
                if self.privacy_state.should_suppress_personal_notifications():
                    return False
            now_m = self._now_mono() if now_mono is None else float(now_mono)
            if (now_m - self._last_proactive_mono) < float(self.settings.proactive_cooldown_seconds):
                return False
            target = state or self._current_state
            if not target or target not in ("tired", "drowsy_night", "sad", "annoyed"):
                return False
            if self._current_state != target:
                return False
            held = now_m - self._current_state_since
            min_hold = 5.0 if target == "drowsy_night" else 20.0
            if held < min_hold:
                return False
            self._last_proactive_mono = now_m
            return True

    def prompt_block(self, *, stale_seconds: float = 90.0) -> str:
        """Intuitive human-like perception hint for Monika's system prompt (never clinical/camera-explicit)."""
        with self._lock:
            if not self.settings.enabled and not self.settings.ha_enabled:
                return ""
            if self.privacy_state is not None and hasattr(self.privacy_state, "is_privacy_shield"):
                if self.privacy_state.is_privacy_shield():
                    return ""

            now_m = self._now_mono()
            lines: List[str] = []

            if self.settings.enabled and self._latest_pulse is not None and (now_m - self._latest_mono) <= stale_seconds:
                lat = self._latest_pulse
                state = str(lat.get("state") or "focused")
                conf = float(lat.get("confidence") or 0.0)
                if conf >= 0.45 or state == "afk":
                    hint = _STATE_INTUITION_HINTS.get(state)
                    if hint:
                        lines.append(f"- {hint}")
                if lat.get("gaze_sustained"):
                    lines.append("- Он сейчас тепло смотрит прямо на тебя.")
                gest = lat.get("gesture")
                if gest == "facepalm":
                    lines.append("- Только что сделал жест усталости / фэйспалм.")
                elif gest == "chin_rest":
                    lines.append("- Задумчиво подпёр голову рукой.")
                conf_gest = lat.get("confirmed_gesture")
                if conf_gest == "nod_yes":
                    lines.append("- В ответ на твой вопрос игрок утвердительно кивнул.")
                elif conf_gest == "shake_no":
                    lines.append("- В ответ на твой вопрос игрок отрицательно покачал головой.")
                if lat.get("gaming_tilt"):
                    lines.append("- В игре сейчас напряжённый момент (лёгкий тильт) — поддержи спокойно, без нотаций.")
                if self._afk_since_mono is not None and (now_m - self._afk_since_mono) >= self.afk_telegram_seconds:
                    lines.append("- Игрока нет за столом уже дольше 10 минут (срочное можно дублировать в Telegram).")

            if self.settings.ha_enabled and self._ha_rooms:
                active_rooms = [r["room_name"] for r in self._ha_rooms.values() if r.get("occupied")]
                if active_rooms:
                    lines.append("- Дома замечено движение/присутствие в комнате: " + ", ".join(sorted(active_rooms)) + ".")

            if not lines:
                return ""
            header = "=== ИНТУИТИВНОЕ ВОСПРИЯТИЕ (НЕ УПОМИНАЙ КАМЕРУ НАПРЯМУЮ) ==="
            return "\n".join([header, *lines])

    def status(self) -> Dict[str, Any]:
        with self._lock:
            now_m = self._now_mono()
            self._prune_buffer_locked(now_m)
            lat = dict(self._latest_pulse) if self._latest_pulse else None
            fresh = bool(lat is not None and (now_m - self._latest_mono) <= 90.0)
            if lat is not None and "raw_metrics" in lat:
                # Never expose raw calibration/biometric vectors in status outside active calibration bars
                lat = {k: v for k, v in lat.items() if k != "raw_metrics"}

            afk_sec = round(now_m - self._afk_since_mono, 1) if self._afk_since_mono is not None else 0.0
            guest_mode = bool(getattr(self.privacy_state, "guest_mode", False)) if self.privacy_state else False
            model_benchmarks = [
                {
                    "model_name": m["model_name"],
                    "samples": m["samples"],
                    "last_ms": m["last_ms"],
                    "avg_ms": m["avg_ms"],
                    "max_ms": m["max_ms"],
                    "updated_at": m["updated_at"],
                }
                for m in sorted(self._model_stats.values(), key=lambda x: x["model_name"])
            ]
            return {
                "available": True,
                "enabled": self.settings.enabled,
                "user_opt_in": self.settings.user_opt_in,
                "ha_enabled": self.settings.ha_enabled,
                "model_name": self.settings.model_name,
                "ram_only": self.settings.ram_only,
                "storage_mode": "ram_only" if self.settings.ram_only else "sqlite_daily",
                "mas_monitor_position": self.settings.mas_monitor_position,
                "proactive_cooldown_seconds": self.settings.proactive_cooldown_seconds,
                "fps_cap": self.settings.fps_cap,
                "game_fps_cap": self.settings.game_fps_cap,
                "ha_allowed_rooms": list(self.settings.ha_allowed_rooms),
                "ha_lan_only": self.settings.ha_lan_only,
                "guest_mode": guest_mode,
                "awaiting_confirmation": self._awaiting_confirmation,
                "fresh": fresh,
                "current_state": lat.get("state") if (lat and fresh) else None,
                "latest": lat,
                "buffer_count": len(self._buffer),
                "afk_seconds": afk_sec,
                "afk_gt_10m": afk_sec >= self.afk_telegram_seconds,
                "sources": list(self._sources.values()),
                "ha_rooms": list(self._ha_rooms.values()),
                "model_benchmarks": model_benchmarks,
                "calibration": self.calibration_status(),
                "privacy_notice": [
                    "0 байт фото и видео в сеть и на диск — кадр сгорает в RAM ПК сразу после расчёта.",
                    "Работает строго по вашему включению и только при запущенном MAS; ИИ не может включить камеру сам.",
                    "Горячая клавиша Ctrl+Alt+Shift+C или фраза «Моника, закрой глазки» мгновенно гасит камеру.",
                ],
            }


__all__ = [
    "EMOTION_GESTURES",
    "EMOTION_SOURCE_TYPES",
    "EMOTION_STATES",
    "EmotionContextHub",
    "EmotionPulse",
    "EmotionSettings",
    "HAOccupancyEvent",
]
