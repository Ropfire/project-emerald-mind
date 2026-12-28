"""Smart MAS notification router with privacy protection, DND, AFK routing, and Telegram escalation."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import json
import logging
from pathlib import Path
import random
import threading
import time
from typing import Any, Callable, Dict, List, Literal, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger("monika.notifications")

INTRIGUE_MESSAGES = (
    "Моника хочет тебе кое-что сказать...",
    "{player}, заглянешь на секунду?",
    "У меня для тебя есть сообщение~",
    "Мне не терпится поделиться кое-чем...",
)


class NotificationSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    toast_enabled: bool = True
    flash_enabled: bool = True
    sound_enabled: bool = True
    privacy_mode: Literal["smart", "intrigue", "preview"] = "smart"
    sound_mode: Literal["mas_default", "custom"] = "mas_default"
    custom_sound_path: str = Field(default="", max_length=260)
    sound_volume: float = Field(default=0.8, ge=0.0, le=1.0)
    dnd_system: bool = True
    dnd_fullscreen: bool = True
    dnd_calls: bool = True
    dnd_night: bool = False
    night_start_hour: int = Field(default=23, ge=0, le=23)
    night_end_hour: int = Field(default=8, ge=0, le=23)
    dnd_manual_until: Optional[float] = None
    escalation_mode: Literal["smart_escalation", "pc_only_while_running", "always_both"] = "smart_escalation"
    escalate_mas_proactive_to_tg: bool = False
    escalation_delay_seconds: int = Field(default=420, ge=300, le=600)
    afk_threshold_seconds: int = Field(default=600, ge=60, le=7200)


@dataclass
class PendingAlert:
    id: str
    event_type: str  # proactive | reminder | long_reply | recipe_notice
    title: str
    preview_text: str
    toast_body: str
    raw_text: str = ""
    full_payload: Dict[str, Any] = field(default_factory=dict)
    is_private_or_18plus: bool = False
    created_at: float = 0.0
    pc_delivered_at: Optional[float] = None
    toast_dispatched_at: Optional[float] = None
    escalated_to_tg_at: Optional[float] = None
    acked_at: Optional[float] = None
    compacted: bool = False

    def to_mas_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "event_type": self.event_type,
            "title": self.title,
            "preview_text": self.preview_text,
            "toast_body": self.toast_body,
            "full_payload": dict(self.full_payload),
            "is_private_or_18plus": self.is_private_or_18plus,
            "created_at": self.created_at,
        }

    def to_toast_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "event_type": self.event_type,
            "title": self.title,
            "body": self.toast_body,
            "tag": "monika_mas_alert",
            "created_at": self.created_at,
        }


def _sanitize_preview(text: str, max_len: int = 110) -> str:
    cleaned = " ".join((text or "").replace("\r", " ").replace("\n", " ").split())
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 3].rstrip() + "..."


class MASNotificationRouter:
    """Routes MAS alerts across Windows Toast, MAS client queue, and Telegram with DND/AFK/Privacy."""

    def __init__(
        self,
        *,
        privacy_state: Any = None,
        telegram_provider: Optional[Callable[[], Any]] = None,
        settings_path: Optional[str | Path] = None,
        now_fn: Optional[Callable[[], float]] = None,
        wall_dt_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.privacy_state = privacy_state
        self.telegram_provider = telegram_provider
        self.settings_path = Path(settings_path) if settings_path else None
        self._now_fn = now_fn or time.time
        self._wall_dt_fn = wall_dt_fn or datetime.now
        self._lock = threading.RLock()

        self.settings = NotificationSettings()
        if self.settings_path is not None:
            self._load_settings()

        self._alerts: List[PendingAlert] = []
        self._telemetry: Dict[str, Any] = {
            "pc_idle_seconds": 0.0,
            "dnd_active": False,
            "dnd_reasons": [],
            "mas_running": False,
            "mas_focused": False,
            "dialogue_active": False,
            "dialogue_source": None,
            "last_dialogue_at": 0.0,
            "updated_at": 0.0,
        }
        self._dialogue_seq: int = 0
        self._last_tg_user_activity: float = 0.0

    def _load_settings(self) -> None:
        assert self.settings_path is not None
        if not self.settings_path.is_file():
            return
        try:
            data = json.loads(self.settings_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self.settings = NotificationSettings.model_validate(data)
        except Exception as exc:
            logger.warning("Failed to load notification settings: %s", exc)

    def _save_settings(self) -> None:
        if self.settings_path is None:
            return
        try:
            self.settings_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.settings_path.with_suffix(".tmp")
            tmp.write_text(self.settings.model_dump_json(indent=2), encoding="utf-8")
            tmp.replace(self.settings_path)
        except Exception as exc:
            logger.warning("Failed to save notification settings: %s", exc)

    def update_settings(self, patch: Dict[str, Any]) -> NotificationSettings:
        with self._lock:
            merged = self.settings.model_dump()
            patch_copy = dict(patch)
            dnd_minutes = patch_copy.pop("dnd_manual_minutes", None)
            if dnd_minutes is not None:
                mins = float(dnd_minutes)
                merged["dnd_manual_until"] = (self._now_fn() + mins * 60.0) if mins > 0 else None
            merged.update({k: v for k, v in patch_copy.items() if k in merged and v is not None})
            self.settings = NotificationSettings.model_validate(merged)
            self._save_settings()
            return self.settings.model_copy()

    def get_settings_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            now = self._now_fn()
            dnd_reasons = self._active_dnd_reasons_locked(now)
            return {
                "settings": self.settings.model_dump(),
                "telemetry": dict(self._telemetry),
                "active_dnd_reasons": dnd_reasons,
                "dnd_active": bool(dnd_reasons),
                "pending_count": sum(1 for a in self._alerts if a.acked_at is None and not a.compacted),
            }

    def record_telegram_activity(self) -> None:
        with self._lock:
            self._last_tg_user_activity = self._now_fn()

    def mark_mas_session_state(
        self,
        *,
        mas_running: bool,
        mas_focused: Optional[bool] = None,
        dialogue_active: Optional[bool] = None,
        dialogue_source: Optional[str] = None,
    ) -> None:
        with self._lock:
            self._telemetry["mas_running"] = bool(mas_running)
            if mas_focused is not None:
                self._telemetry["mas_focused"] = bool(mas_focused)
            elif not mas_running:
                self._telemetry["mas_focused"] = False
            if dialogue_active is not None:
                prev_dlg = bool(self._telemetry.get("dialogue_active", False))
                self._telemetry["dialogue_active"] = bool(dialogue_active)
                self._telemetry["dialogue_source"] = str(dialogue_source)[:40] if (dialogue_active and dialogue_source) else None
                if dialogue_active or prev_dlg:
                    self._telemetry["last_dialogue_at"] = self._now_fn()
                if not dialogue_active:
                    self._dialogue_seq = 0
            elif not mas_running:
                self._telemetry["dialogue_active"] = False
                self._telemetry["dialogue_source"] = None
                self._dialogue_seq = 0
            self._telemetry["updated_at"] = self._now_fn()

    def get_dialogue_state(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "active": bool(self._telemetry.get("dialogue_active", False)),
                "source": self._telemetry.get("dialogue_source"),
            }

    def set_dialogue_active(
        self,
        active: bool,
        source: Optional[str] = None,
        seq: Optional[int] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            if seq is not None:
                seq_val = int(seq)
                if seq_val < self._dialogue_seq:
                    return {
                        "dialogue_active": bool(self._telemetry.get("dialogue_active", False)),
                        "dialogue_source": self._telemetry.get("dialogue_source"),
                        "stale_ignored": True,
                    }
                self._dialogue_seq = seq_val
            prev_dlg = bool(self._telemetry.get("dialogue_active", False))
            if active:
                self._telemetry["mas_running"] = True
            self._telemetry["dialogue_active"] = bool(active)
            self._telemetry["dialogue_source"] = str(source)[:40] if (active and source) else None
            now_val = self._now_fn()
            if active or prev_dlg:
                self._telemetry["last_dialogue_at"] = now_val
            self._telemetry["updated_at"] = now_val
            return {
                "dialogue_active": bool(self._telemetry["dialogue_active"]),
                "dialogue_source": self._telemetry["dialogue_source"],
            }

    def _is_tg_recently_active_locked(self, now: float) -> bool:
        return self._last_tg_user_activity > 0 and (now - self._last_tg_user_activity) <= 120.0

    def _privacy_shield_active(self) -> bool:
        if self.privacy_state is None:
            return False
        try:
            return bool(self.privacy_state.privacy_shield or self.privacy_state.guest_mode)
        except Exception:
            return False

    def _build_toast_body(
        self,
        raw_text: str,
        *,
        is_private_or_18plus: bool,
        player_name: str,
    ) -> tuple[str, str]:
        preview = _sanitize_preview(raw_text, 110)
        must_hide = (
            bool(is_private_or_18plus)
            or self.settings.privacy_mode == "intrigue"
            or self._privacy_shield_active()
        )
        if must_hide:
            tpl = random.choice(INTRIGUE_MESSAGES)
            return preview, tpl.format(player=player_name or "Игрок")
        return preview, (preview or "У меня для тебя есть сообщение~")

    def _active_dnd_reasons_locked(self, now: float) -> List[str]:
        reasons: List[str] = []
        s = self.settings
        if s.dnd_manual_until is not None and now < float(s.dnd_manual_until):
            reasons.append("manual_dnd")
        if self._privacy_shield_active():
            reasons.append("privacy_state")

        if s.dnd_night:
            hr = self._wall_dt_fn().hour
            start, end = s.night_start_hour, s.night_end_hour
            in_night = (hr >= start or hr < end) if start > end else (start <= hr < end)
            if in_night:
                reasons.append("night_hours")

        tel_reasons = list(self._telemetry.get("dnd_reasons") or [])
        for r in tel_reasons:
            rl = str(r).lower()
            if rl in ("system_dnd", "quiet_time", "presentation_mode", "screen_locked") and s.dnd_system:
                if r not in reasons:
                    reasons.append(r)
            elif rl in ("fullscreen_game", "fullscreen", "busy") and s.dnd_fullscreen:
                if r not in reasons:
                    reasons.append(r)
            elif rl in ("voice_call", "call") and s.dnd_calls:
                if r not in reasons:
                    reasons.append(r)
        return reasons

    def _compact_stale_proactive_locked(self, now: float) -> None:
        stale_proactive = [
            a
            for a in self._alerts
            if a.acked_at is None
            and not a.compacted
            and a.event_type == "proactive"
            and (now - a.created_at) > 3600.0
        ]
        all_active_proactive = [
            a for a in self._alerts if a.acked_at is None and not a.compacted and a.event_type == "proactive"
        ]
        if len(all_active_proactive) >= 2 and stale_proactive:
            newest_id = max(all_active_proactive, key=lambda item: item.created_at).id
            for a in stale_proactive:
                if a.id != newest_id:
                    a.compacted = True

    async def _send_telegram_alert(self, alert: PendingAlert) -> bool:
        if self.telegram_provider is None:
            return False
        bridge = self.telegram_provider() if callable(self.telegram_provider) else self.telegram_provider
        if bridge is None:
            return False
        if hasattr(bridge, "is_configured") and not bridge.is_configured():
            return False
        is_private = alert.is_private_or_18plus or self._privacy_shield_active()
        body = alert.toast_body if is_private else (alert.raw_text or alert.preview_text or alert.toast_body)
        if alert.event_type == "proactive" and not is_private:
            msg = str(body or "").strip()
        else:
            prefix = {
                "reminder": "⏰ Напоминание",
                "recipe_notice": "⚙️ Фоновая задача",
                "smarthome": "🏠 Умный дом",
                "long_reply": "💬 Моника ответила",
                "proactive": "💚 Моника",
            }.get(alert.event_type, "💚 Моника")
            msg = f"{prefix}: {body}".strip()
        try:
            if hasattr(bridge, "send_proactive_message"):
                count = await bridge.send_proactive_message(msg)
                return count > 0
        except Exception as exc:
            logger.warning("Telegram notification escalation failed: %s", exc)
        return False

    async def enqueue_alert(
        self,
        *,
        event_type: str,
        title: str,
        text: str,
        full_payload: Optional[Dict[str, Any]] = None,
        is_private_or_18plus: bool = False,
        player_name: str = "Игрок",
        force: bool = False,
    ) -> Dict[str, Any]:
        now = self._now_fn()
        with self._lock:
            if not force and bool(self._telemetry.get("dialogue_active", False)) and event_type == "proactive":
                return {"alert_id": None, "route": "suppressed_dialogue_active", "escalated": False}
            preview, toast_body = self._build_toast_body(
                text, is_private_or_18plus=is_private_or_18plus, player_name=player_name
            )
            full_clean = _sanitize_preview(text, 2000)
            alert = PendingAlert(
                id=uuid.uuid4().hex[:12],
                event_type=event_type,
                title=title[:80] or "Моника",
                preview_text=preview,
                toast_body=toast_body,
                raw_text=full_clean,
                full_payload=dict(full_payload or {}),
                is_private_or_18plus=bool(is_private_or_18plus),
                created_at=now,
            )

            tel = dict(self._telemetry)
            idle_sec = float(tel.get("pc_idle_seconds") or 0.0)
            mas_running = bool(tel.get("mas_running", False))
            mas_focused = bool(tel.get("mas_focused", False))
            mode = self.settings.escalation_mode
            is_afk = idle_sec > float(self.settings.afk_threshold_seconds)

            if mas_running and mas_focused:
                alert.acked_at = now
                self._alerts.append(alert)
                self._trim_alerts_locked()
                return {"alert_id": alert.id, "route": "focused_noop", "escalated": False}

            skip_tg = (
                bool((full_payload or {}).get("skip_telegram_escalation"))
                or event_type == "long_reply"
                or (event_type == "proactive" and not self.settings.escalate_mas_proactive_to_tg)
            )
            if skip_tg:
                alert.escalated_to_tg_at = now

            self._alerts.append(alert)
            self._compact_stale_proactive_locked(now)
            self._trim_alerts_locked()

            immediate_tg = False
            suppress_pc = self._is_tg_recently_active_locked(now)
            if not skip_tg:
                if mode == "always_both":
                    immediate_tg = True
                elif mode == "smart_escalation":
                    if is_afk or not mas_running:
                        alert.toast_dispatched_at = now  # do not spam Windows Toast while AFK / MAS closed
                        alert.pc_delivered_at = now
                        immediate_tg = True
                elif mode == "pc_only_while_running":
                    if not mas_running:
                        immediate_tg = True

            if suppress_pc:
                alert.toast_dispatched_at = now

        escalated = False
        if immediate_tg:
            escalated = await self._send_telegram_alert(alert)
            if escalated:
                with self._lock:
                    alert.escalated_to_tg_at = now

        return {
            "alert_id": alert.id,
            "route": "telegram_immediate" if immediate_tg else "pc_queue",
            "escalated": escalated,
            "suppress_pc": suppress_pc,
        }

    def _trim_alerts_locked(self, max_items: int = 80) -> None:
        if len(self._alerts) > max_items:
            self._alerts = self._alerts[-max_items:]

    def on_telemetry_heartbeat(self, sample: Dict[str, Any], *, dispatch_toasts: bool = True) -> List[Dict[str, Any]]:
        now = self._now_fn()
        with self._lock:
            idle_val = sample.get("idle_seconds")
            if idle_val is not None:
                self._telemetry["pc_idle_seconds"] = float(idle_val)
            if sample.get("dnd_reasons") is not None:
                self._telemetry["dnd_reasons"] = [str(r) for r in (sample.get("dnd_reasons") or [])]
            if sample.get("dnd_active") is not None:
                self._telemetry["dnd_active"] = bool(sample.get("dnd_active"))
            if sample.get("mas_running") is not None:
                self._telemetry["mas_running"] = bool(sample.get("mas_running"))
            if sample.get("mas_focused") is not None:
                self._telemetry["mas_focused"] = bool(sample.get("mas_focused"))
            else:
                win = sample.get("window") or {}
                proc = str(win.get("process") or "").lower()
                if proc == "ddlc.exe":
                    self._telemetry["mas_running"] = True
                    self._telemetry["mas_focused"] = True
                elif proc:
                    self._telemetry["mas_focused"] = False
            self._telemetry["updated_at"] = now

            if not dispatch_toasts or not self.settings.toast_enabled:
                return []

            if float(self._telemetry.get("pc_idle_seconds") or 0.0) > float(self.settings.afk_threshold_seconds):
                return []
            if not bool(self._telemetry.get("mas_running", False)) or bool(self._telemetry.get("mas_focused", False)):
                return []
            if self._active_dnd_reasons_locked(now):
                return []
            if self._is_tg_recently_active_locked(now):
                return []
            if bool(self._telemetry.get("dialogue_active", False)):
                return []

            self._compact_stale_proactive_locked(now)
            out: List[Dict[str, Any]] = []
            for alert in self._alerts:
                if alert.acked_at is None and not alert.compacted and alert.toast_dispatched_at is None:
                    alert.toast_dispatched_at = now
                    out.append(alert.to_toast_dict())
            return out

    def get_pending_for_mas(self) -> Dict[str, Any]:
        now = self._now_fn()
        with self._lock:
            self._compact_stale_proactive_locked(now)
            dnd_reasons = self._active_dnd_reasons_locked(now)
            is_afk = float(self._telemetry.get("pc_idle_seconds") or 0.0) > float(self.settings.afk_threshold_seconds)
            dialogue_active = bool(self._telemetry.get("dialogue_active", False))
            items: List[Dict[str, Any]] = []
            if not dialogue_active:
                for alert in self._alerts:
                    if alert.acked_at is None and not alert.compacted:
                        if alert.pc_delivered_at is None:
                            alert.pc_delivered_at = now
                        items.append(alert.to_mas_dict())
            return {
                "items": items,
                "dialogue_active": dialogue_active,
                "dnd_active": bool(dnd_reasons),
                "dnd_reasons": dnd_reasons,
                "afk": is_afk,
                "channels": {
                    "toast_enabled": self.settings.toast_enabled,
                    "flash_enabled": self.settings.flash_enabled,
                    "sound_enabled": self.settings.sound_enabled,
                    "sound_mode": self.settings.sound_mode,
                    "custom_sound_path": self.settings.custom_sound_path,
                    "sound_volume": self.settings.sound_volume,
                },
            }

    def ack_alert(self, alert_id: str) -> bool:
        now = self._now_fn()
        with self._lock:
            for alert in self._alerts:
                if alert.id == alert_id:
                    if alert.acked_at is None:
                        alert.acked_at = now
                    return True
            return False

    async def check_escalations(self) -> int:
        now = self._now_fn()
        due: List[PendingAlert] = []
        with self._lock:
            if self.settings.escalation_mode != "smart_escalation":
                return 0
            dialogue_active = bool(self._telemetry.get("dialogue_active", False))
            self._compact_stale_proactive_locked(now)
            delay = float(self.settings.escalation_delay_seconds)
            for alert in self._alerts:
                if alert.event_type == "long_reply":
                    continue
                if alert.event_type == "proactive" and not self.settings.escalate_mas_proactive_to_tg:
                    continue
                if dialogue_active and alert.event_type == "proactive":
                    continue
                if (
                    alert.acked_at is None
                    and not alert.compacted
                    and alert.escalated_to_tg_at is None
                    and (now - alert.created_at) >= delay
                ):
                    due.append(alert)

        escalated_count = 0
        for alert in due:
            ok = await self._send_telegram_alert(alert)
            if ok:
                with self._lock:
                    alert.escalated_to_tg_at = now
                escalated_count += 1
        return escalated_count
