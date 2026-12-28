"""Unified PresenceService resolving player availability across MAS, PC telemetry, and Telegram."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional

from backend.proactive.models import ProactiveCandidate


class PresenceService:
    """
    Single source of truth for player presence and smart channel escalation.

    Uses one configurable `away_telegram_minutes` threshold instead of scattered timeouts.
    """

    def __init__(
        self,
        *,
        away_telegram_minutes: float = 10.0,
        perception_provider: Optional[Callable[[], Any]] = None,
        mas_session_provider: Optional[Callable[[], Any]] = None,
        privacy_provider: Optional[Callable[[], Any]] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.away_telegram_minutes = max(1.0, float(away_telegram_minutes))
        self.perception_provider = perception_provider
        self.mas_session_provider = mas_session_provider
        self.privacy_provider = privacy_provider
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._mas_running: bool = False
        self._mas_focused: bool = False
        self._mas_heartbeat_at: Optional[datetime] = None

    def update_mas_state(self, *, running: bool, focused: Optional[bool] = None) -> None:
        self._mas_running = bool(running)
        if focused is not None:
            self._mas_focused = bool(focused)
        elif not running:
            self._mas_focused = False
        self._mas_heartbeat_at = self._now_fn()

    def get_snapshot(self) -> Dict[str, Any]:
        perc = self.perception_provider() if callable(self.perception_provider) else self.perception_provider
        priv = self.privacy_provider() if callable(self.privacy_provider) else self.privacy_provider
        mas_sess = self.mas_session_provider() if callable(self.mas_session_provider) else self.mas_session_provider

        sample: Dict[str, Any] = {}
        dwell_state = "idle"
        if perc is not None:
            latest = getattr(perc, "_latest", None)
            if isinstance(latest, dict):
                sample = dict(latest)
            elif hasattr(perc, "latest_snapshot") and callable(perc.latest_snapshot):
                try:
                    snap = perc.latest_snapshot()
                    if isinstance(snap, dict):
                        sample = snap
                except Exception:
                    pass
            dt = getattr(perc, "dwell_tracker", None)
            if dt is not None and hasattr(dt, "snapshot"):
                try:
                    dwell_state = str(dt.snapshot().get("state") or "idle")
                except Exception:
                    pass

        privacy_shield = False
        if priv is not None:
            try:
                if hasattr(priv, "is_privacy_shield") and priv.is_privacy_shield():
                    privacy_shield = True
            except Exception:
                pass

        mas_running = self._mas_running
        mas_focused = self._mas_focused
        if mas_sess is not None and hasattr(mas_sess, "status"):
            try:
                st = mas_sess.status()
                if isinstance(st, dict) and st.get("active"):
                    mas_running = True
            except Exception:
                pass

        window = sample.get("window") or {}
        proc = str(window.get("process") or "").lower()
        if "ddlc" in proc or "renpy" in proc or dwell_state == "self":
            mas_running = True
            if dwell_state == "self":
                mas_focused = True

        idle_seconds = sample.get("idle_seconds")
        os_presence = str(sample.get("os_presence") or "active").lower()
        away_threshold_sec = self.away_telegram_minutes * 60.0
        media = sample.get("media") or {}
        audible = bool(media.get("audible")) or bool(media.get("title"))

        is_away = (
            dwell_state == "away"
            or os_presence in ("locked", "suspended", "display_off")
            or (isinstance(idle_seconds, (int, float)) and float(idle_seconds) >= away_threshold_sec and not audible)
        )

        if privacy_shield or dwell_state == "private" or sample.get("privacy_mode"):
            presence_state = "private"
            effective_dwell = "private"
        elif is_away:
            presence_state = "away"
            effective_dwell = "away"
        elif mas_running and mas_focused:
            presence_state = "mas_focused"
            effective_dwell = dwell_state if dwell_state != "idle" else "self"
        else:
            presence_state = "pc_active"
            effective_dwell = dwell_state

        return {
            "presence_state": presence_state,
            "dwell_state": effective_dwell,
            "mas_running": mas_running,
            "mas_focused": mas_focused,
            "idle_seconds": float(idle_seconds) if isinstance(idle_seconds, (int, float)) else 0.0,
            "away_telegram_minutes": self.away_telegram_minutes,
            "os_presence": os_presence,
            "privacy_shield": privacy_shield,
        }

    def resolve_channel(
        self,
        candidate: ProactiveCandidate,
        *,
        telegram_bridge_enabled: bool = True,
        duplicate_urgent_to_telegram: bool = True,
        snapshot: Optional[Dict[str, Any]] = None,
    ) -> str:
        """
        Determines target delivery mode:
        - `mas_now`: player in MAS room
        - `mas_soft_queue`: player at PC, MAS minimized, low/normal priority
        - `mas_and_telegram`: player at PC, MAS minimized, high/critical priority
        - `telegram_now`: player away > away_telegram_minutes (or MAS not running & urgent/direct)
        - `defer`: hold until player returns
        - `drop`: silent in private mode
        """
        snap = snapshot or self.get_snapshot()
        state = snap["presence_state"]
        urgent = candidate.priority in ("high", "critical") or candidate.is_deadline_soon

        if state == "private":
            return "drop"

        if state == "mas_focused":
            return "mas_now"

        if state == "away":
            if telegram_bridge_enabled and candidate.category in ("calendar", "system_alert") and urgent:
                return "telegram_now"
            if telegram_bridge_enabled and candidate.category == "feed" and candidate.payload.get("hot_live_push"):
                return "telegram_now"
            return "defer"

        # pc_active: player at PC, MAS minimized or closed
        if snap["mas_running"]:
            if urgent and duplicate_urgent_to_telegram and telegram_bridge_enabled:
                return "mas_and_telegram"
            if urgent:
                return "mas_now"
            return "mas_soft_queue"

        # MAS is not running, player is active on PC
        if urgent and telegram_bridge_enabled:
            return "telegram_now"
        return "mas_soft_queue"
