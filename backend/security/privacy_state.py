"""Unified Wave 0 PrivacyState (guest_mode with TTL/hysteresis, intimacy_18_plus, privacy_shield)."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Union

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field

from backend.security.action_log import log_action


class PrivacyUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    guest_mode: Optional[bool] = None
    guest_ttl_seconds: Optional[float] = Field(default=None, ge=0.0, le=86400.0)
    intimacy_18_plus: Optional[bool] = None
    privacy_shield: Optional[bool] = None
    reason: Optional[str] = Field(default=None, max_length=120)
    source: str = Field(default="api", max_length=48)


class PrivacyState:
    """
    Shared source of truth for privacy boundaries across MCP, Alice/speakers,
    Webcam emotions, Watch-Together, MAS notifications, and Proactive v2.
    """

    def __init__(
        self,
        state_file: Optional[Union[str, Path]] = None,
        *,
        intimacy_18_plus: bool = False,
        privacy_shield: bool = False,
        guest_mode: bool = False,
        now_fn: Optional[Callable[[], float]] = None,
    ) -> None:
        self.state_file = Path(state_file) if state_file else None
        self._now_fn = now_fn or time.monotonic
        self._lock = threading.RLock()

        self._manual_guest_mode = bool(guest_mode)
        self._guest_expires_mono: Optional[float] = None
        self._auto_guest_mode = False
        self._faces_count = 1
        self._multi_face_since: Optional[float] = None
        self._single_face_since: Optional[float] = None

        self._intimacy_18_plus = bool(intimacy_18_plus)
        self._privacy_shield = bool(privacy_shield)
        self._last_source = "init"
        self._last_reason = "init"
        self._updated_at = datetime.now(timezone.utc).isoformat()
        self._listeners: List[Callable[[Dict[str, Any]], None]] = []

        if self.state_file is not None:
            self._load()

    def _load(self) -> None:
        assert self.state_file is not None
        if not self.state_file.is_file():
            return
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
            self._intimacy_18_plus = bool(data.get("intimacy_18_plus", self._intimacy_18_plus))
            self._privacy_shield = bool(data.get("privacy_shield", self._privacy_shield))
            self._manual_guest_mode = bool(data.get("manual_guest_mode", False))
            exp_epoch = data.get("guest_expires_epoch")
            rem = data.get("guest_remaining_seconds")
            if self._manual_guest_mode and isinstance(exp_epoch, (int, float)):
                remaining = float(exp_epoch) - time.time()
                if remaining > 0:
                    self._guest_expires_mono = self._now_fn() + remaining
                else:
                    self._manual_guest_mode = False
                    self._guest_expires_mono = None
            elif self._manual_guest_mode and isinstance(rem, (int, float)) and rem > 0:
                self._guest_expires_mono = self._now_fn() + float(rem)
            elif self._manual_guest_mode and data.get("had_ttl"):
                self._manual_guest_mode = False
                self._guest_expires_mono = None
            self._last_source = str(data.get("source") or "persisted")
            self._last_reason = str(data.get("reason") or "persisted")
        except Exception:
            pass

    def _persist_locked(self) -> None:
        if self.state_file is None:
            return
        try:
            now_m = self._now_fn()
            rem = None
            exp_epoch = None
            if self._manual_guest_mode and self._guest_expires_mono is not None:
                rem = max(0.0, self._guest_expires_mono - now_m)
                exp_epoch = time.time() + rem
            payload = {
                "manual_guest_mode": self._manual_guest_mode,
                "had_ttl": self._guest_expires_mono is not None,
                "guest_remaining_seconds": rem,
                "guest_expires_epoch": exp_epoch,
                "intimacy_18_plus": self._intimacy_18_plus,
                "privacy_shield": self._privacy_shield,
                "source": self._last_source,
                "reason": self._last_reason,
                "updated_at": self._updated_at,
            }
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.state_file)
        except Exception:
            pass

    def _expire_guest_ttl_locked(self, now_m: float) -> bool:
        if self._manual_guest_mode and self._guest_expires_mono is not None and now_m >= self._guest_expires_mono:
            self._manual_guest_mode = False
            self._guest_expires_mono = None
            self._last_source = "ttl_expired"
            self._last_reason = "guest_ttl_expired"
            self._updated_at = datetime.now(timezone.utc).isoformat()
            self._persist_locked()
            return True
        return False

    def subscribe(self, callback: Callable[[Dict[str, Any]], None]) -> None:
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def _notify(self, snap: Dict[str, Any]) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for cb in listeners:
            try:
                cb(dict(snap))
            except Exception:
                pass

    @property
    def guest_mode(self) -> bool:
        expired_snap: Optional[Dict[str, Any]] = None
        with self._lock:
            now_m = self._now_fn()
            if self._expire_guest_ttl_locked(now_m):
                expired_snap = self._snapshot_locked(now_m)
            val = bool(self._manual_guest_mode or self._auto_guest_mode)
        if expired_snap is not None:
            self._notify(expired_snap)
        return val

    @property
    def privacy_shield(self) -> bool:
        with self._lock:
            return bool(self._privacy_shield)

    @property
    def intimacy_18_plus(self) -> bool:
        with self._lock:
            return bool(self._intimacy_18_plus)

    def is_guest_mode(self) -> bool:
        return self.guest_mode

    def is_privacy_shield(self) -> bool:
        return self.privacy_shield

    def is_intimacy_allowed(self) -> bool:
        expired_snap: Optional[Dict[str, Any]] = None
        with self._lock:
            now_m = self._now_fn()
            if self._expire_guest_ttl_locked(now_m):
                expired_snap = self._snapshot_locked(now_m)
            val = bool(self._intimacy_18_plus and not (self._manual_guest_mode or self._auto_guest_mode) and not self._privacy_shield)
        if expired_snap is not None:
            self._notify(expired_snap)
        return val

    def should_suppress_personal_notifications(self) -> bool:
        return self.guest_mode or self.privacy_shield

    def should_suppress_screen_capture(self) -> bool:
        return self.guest_mode or self.privacy_shield

    def _apply_guest_mode_locked(self, enabled: bool, ttl_seconds: Optional[float], now_m: float) -> None:
        self._manual_guest_mode = bool(enabled)
        if self._manual_guest_mode and ttl_seconds is not None and float(ttl_seconds) > 0:
            self._guest_expires_mono = now_m + float(ttl_seconds)
        else:
            self._guest_expires_mono = None
        if not self._manual_guest_mode:
            self._auto_guest_mode = False
            self._multi_face_since = None

    def set_guest_mode(
        self,
        enabled: bool,
        *,
        ttl_seconds: Optional[float] = None,
        source: str = "manual",
        reason: str = "",
    ) -> Dict[str, Any]:
        with self._lock:
            now_m = self._now_fn()
            self._apply_guest_mode_locked(enabled, ttl_seconds, now_m)
            self._last_source = str(source or "manual")[:48]
            self._last_reason = str(reason or ("guest_on" if enabled else "guest_off"))[:120]
            self._updated_at = datetime.now(timezone.utc).isoformat()
            self._persist_locked()
            snap = self._snapshot_locked(now_m)
        log_action("security", "privacy.guest_mode", actor=self._last_source, details=snap)
        self._notify(snap)
        return snap

    def update(
        self,
        *,
        guest_mode: Optional[bool] = None,
        guest_ttl_seconds: Optional[float] = None,
        intimacy_18_plus: Optional[bool] = None,
        privacy_shield: Optional[bool] = None,
        source: str = "api",
        reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            now_m = self._now_fn()
            if guest_mode is not None:
                self._apply_guest_mode_locked(guest_mode, guest_ttl_seconds, now_m)
            if intimacy_18_plus is not None:
                self._intimacy_18_plus = bool(intimacy_18_plus)
            if privacy_shield is not None:
                self._privacy_shield = bool(privacy_shield)
            self._last_source = str(source or "api")[:48]
            self._last_reason = str(reason or "privacy_update")[:120]
            self._updated_at = datetime.now(timezone.utc).isoformat()
            self._persist_locked()
            snap = self._snapshot_locked(now_m)
        log_action("security", "privacy.update", actor=self._last_source, details=snap)
        self._notify(snap)
        return snap

    def update_faces_count(
        self,
        faces_count: int,
        *,
        enter_hysteresis_seconds: float = 2.0,
        exit_hysteresis_seconds: float = 2.0,
        now_mono: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Hysteresis detector for webcam `faces_count >= 2`:
        activates auto_guest_mode after >= enter_hysteresis_seconds of 2+ faces,
        and releases auto_guest_mode after >= exit_hysteresis_seconds of <= 1 face.
        """
        changed = False
        expired = False
        with self._lock:
            now_m = self._now_fn() if now_mono is None else float(now_mono)
            expired = self._expire_guest_ttl_locked(now_m)
            cnt = max(0, int(faces_count))
            self._faces_count = cnt

            if cnt >= 2:
                self._single_face_since = None
                if self._multi_face_since is None:
                    self._multi_face_since = now_m
                if not self._auto_guest_mode and (now_m - self._multi_face_since) >= max(0.0, enter_hysteresis_seconds):
                    self._auto_guest_mode = True
                    self._last_source = "webcam_faces"
                    self._last_reason = "faces_count>=2"
                    self._updated_at = datetime.now(timezone.utc).isoformat()
                    changed = True
            else:
                self._multi_face_since = None
                if self._single_face_since is None:
                    self._single_face_since = now_m
                if self._auto_guest_mode and (now_m - self._single_face_since) >= max(0.0, exit_hysteresis_seconds):
                    self._auto_guest_mode = False
                    self._last_source = "webcam_faces"
                    self._last_reason = "faces_count<=1"
                    self._updated_at = datetime.now(timezone.utc).isoformat()
                    changed = True

            snap = self._snapshot_locked(now_m)

        if changed:
            log_action("security", "privacy.auto_guest_mode", actor="webcam_faces", details=snap)
        if changed or expired:
            self._notify(snap)
        return snap

    def _snapshot_locked(self, now_m: float) -> Dict[str, Any]:
        self._expire_guest_ttl_locked(now_m)
        guest = bool(self._manual_guest_mode or self._auto_guest_mode)
        rem = None
        if self._manual_guest_mode and self._guest_expires_mono is not None:
            rem = round(max(0.0, self._guest_expires_mono - now_m), 1)
        return {
            "guest_mode": guest,
            "manual_guest_mode": self._manual_guest_mode,
            "auto_guest_mode": self._auto_guest_mode,
            "guest_ttl_remaining_seconds": rem,
            "intimacy_18_plus": self._intimacy_18_plus,
            "effective_intimacy_18_plus": bool(self._intimacy_18_plus and not guest and not self._privacy_shield),
            "privacy_shield": self._privacy_shield,
            "suppress_personal_notifications": bool(guest or self._privacy_shield),
            "suppress_screen_capture": bool(guest or self._privacy_shield),
            "faces_count": self._faces_count,
            "source": self._last_source,
            "reason": self._last_reason,
            "updated_at": self._updated_at,
        }

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            now_m = self._now_fn()
            expired = self._expire_guest_ttl_locked(now_m)
            snap = self._snapshot_locked(now_m)
        if expired:
            self._notify(snap)
        return snap


def privacy_router(privacy_provider: Callable[[], Optional[PrivacyState]]) -> APIRouter:
    router = APIRouter(tags=["security"])

    @router.get("/api/security/privacy")
    async def get_privacy_state():
        ps = privacy_provider() if callable(privacy_provider) else privacy_provider
        if ps is None:
            return {"status": "unavailable", "privacy": PrivacyState().snapshot()}
        return {"status": "ok", "privacy": ps.snapshot()}

    @router.post("/api/security/privacy")
    async def update_privacy_state(req: PrivacyUpdateRequest):
        ps = privacy_provider() if callable(privacy_provider) else privacy_provider
        if ps is None:
            return {"status": "unavailable", "privacy": PrivacyState().snapshot()}
        snap = ps.update(
            guest_mode=req.guest_mode,
            guest_ttl_seconds=req.guest_ttl_seconds,
            intimacy_18_plus=req.intimacy_18_plus,
            privacy_shield=req.privacy_shield,
            source=req.source,
            reason=req.reason,
        )
        return {"status": "ok", "privacy": snap}

    return router


def create_privacy_state(
    state_file: Optional[Union[str, Path]] = "backend/data/privacy_state.json",
    *,
    vision_analyzer: Optional[Any] = None,
    intimacy_18_plus: bool = False,
) -> PrivacyState:
    """Create PrivacyState and keep VisionAnalyzer privacy_mode synchronized."""
    ps = PrivacyState(state_file=state_file, intimacy_18_plus=bool(intimacy_18_plus))
    if vision_analyzer is not None and hasattr(vision_analyzer, "update_runtime_settings"):
        last_suppressed = [ps.should_suppress_screen_capture()]

        def _sync(snap: Dict[str, Any]) -> None:
            cur = bool(snap.get("suppress_screen_capture"))
            if cur == last_suppressed[0]:
                return
            last_suppressed[0] = cur
            try:
                vision_analyzer.update_runtime_settings(privacy_mode=cur)
            except Exception:
                pass

        ps.subscribe(_sync)
        if last_suppressed[0]:
            try:
                vision_analyzer.update_runtime_settings(privacy_mode=True)
            except Exception:
                pass
    return ps

