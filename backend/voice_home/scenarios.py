"""HomeScenariosEngine: CalendarStore morning 6/7/8 wake, welcome home, quiet hours, Good Night & Guest Mode."""
from __future__ import annotations

import asyncio
from datetime import date, datetime, time as dt_time, timedelta, timezone
import inspect
import json
import logging
from pathlib import Path
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("monika.voice_home.scenarios")

DEFAULT_MORNING_RULES: List[Dict[str, str]] = [
    {"first_event_before": "09:00", "wake_time": "06:00"},
    {"first_event_before": "11:00", "wake_time": "07:00"},
]


def _parse_hhmm(val: str, default: str = "08:00") -> Tuple[int, int]:
    raw = (val or default).strip()
    parts = raw.split(":", 1)
    try:
        hh = max(0, min(23, int(parts[0])))
        mm = max(0, min(59, int(parts[1]))) if len(parts) > 1 else 0
        return hh, mm
    except (TypeError, ValueError):
        d_parts = default.split(":", 1)
        return int(d_parts[0]), int(d_parts[1])


def _hhmm_str(hh: int, mm: int) -> str:
    return f"{hh:02d}:{mm:02d}"


def _minutes_of_day(hh: int, mm: int) -> int:
    return hh * 60 + mm


def _in_time_range(cur_min: int, start_hhmm: str, end_hhmm: str) -> bool:
    sh, sm = _parse_hhmm(start_hhmm, "23:00")
    eh, em = _parse_hhmm(end_hhmm, "07:00")
    s_min = _minutes_of_day(sh, sm)
    e_min = _minutes_of_day(eh, em)
    if s_min == e_min:
        return False
    if s_min < e_min:
        return s_min <= cur_min < e_min
    return cur_min >= s_min or cur_min < e_min


class HomeScenariosEngine:
    """
    Smart Home voice scenarios:
    - Morning wake time calculator from `CalendarStore` (06:00 / 07:00 / 08:00 editable) + MP3 pre-gen 1-2 min ahead
    - Welcome Home (1-2 min delay, skips < 30 min absences, quiet/TG at night, silent in Guest Mode)
    - Separate weekday/weekend quiet hours & Good Night status
    - Guest Mode with timer synced bidirectionally with `PrivacyState.guest_mode`
    """

    def __init__(
        self,
        *,
        speaker_manager: Optional[Any] = None,
        calendar_store: Optional[Any] = None,
        privacy_state: Optional[Any] = None,
        smarthome_service: Optional[Any] = None,
        telegram_bridge: Optional[Any] = None,
        reminder_store: Optional[Any] = None,
        weather_service: Optional[Any] = None,
        mcp_registry: Optional[Any] = None,
        state_file: Optional[str | Path] = None,
        now_dt_fn: Optional[Callable[[], datetime]] = None,
        now_mono_fn: Optional[Callable[[], float]] = None,
        welcome_delay_seconds: float = 90.0,
        min_absence_seconds: float = 1800.0,
    ) -> None:
        self.speaker_manager = speaker_manager
        self.calendar_store = calendar_store
        self.privacy_state = privacy_state
        self.smarthome_service = smarthome_service
        self.telegram_bridge = telegram_bridge
        self.reminder_store = reminder_store
        self.weather_service = weather_service
        self.mcp_registry = mcp_registry
        self._now_dt_fn = now_dt_fn or (lambda: datetime.now(timezone.utc))
        self._now_mono_fn = now_mono_fn or time.monotonic

        self.welcome_delay_seconds: float = max(60.0, min(120.0, float(welcome_delay_seconds)))
        self.min_absence_seconds: float = max(60.0, float(min_absence_seconds))

        self.morning_config: Dict[str, Any] = {
            "enabled": True,
            "rules": [dict(r) for r in DEFAULT_MORNING_RULES],
            "default_wake": "08:00",
            "weekend_wake": "09:00",
            "skip_holidays": True,
            "pregen_lead_minutes": 2,
            "smooth_light": True,
            "light_entity": "",
            "light_transition_seconds": 120,
            "weather_enabled": True,
            "agenda_enabled": True,
            "music_enabled": True,
            "music_source": "subwave",
        }
        self.quiet_hours: Dict[str, Any] = {
            "enabled": True,
            "weekday_start": "23:00",
            "weekday_end": "07:00",
            "weekend_start": "00:00",
            "weekend_end": "09:00",
        }
        self.good_night_active: bool = False
        self._local_guest_mode: bool = False
        self._last_left_mono: Optional[float] = None
        self._is_home: Optional[bool] = None
        self._pending_welcome_task: Optional[asyncio.Task] = None

        self._state_file = Path(state_file) if state_file else None
        if self._state_file is not None:
            self._load_state()

        if self.privacy_state is not None and hasattr(self.privacy_state, "subscribe"):
            self.privacy_state.subscribe(self._on_privacy_change)

    def _on_privacy_change(self, snap: Dict[str, Any]) -> None:
        self._local_guest_mode = bool(snap.get("guest_mode", False))

    # --- Persistence ---------------------------------------------------

    def _load_state(self) -> None:
        if self._state_file is None or not self._state_file.is_file():
            return
        try:
            data = json.loads(self._state_file.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
            if isinstance(data.get("morning_config"), dict):
                self.morning_config.update(data["morning_config"])
            if isinstance(data.get("quiet_hours"), dict):
                self.quiet_hours.update(data["quiet_hours"])
            if isinstance(data.get("good_night_active"), bool):
                self.good_night_active = data["good_night_active"]
            if data.get("welcome_delay_seconds") is not None:
                self.welcome_delay_seconds = max(60.0, min(120.0, float(data["welcome_delay_seconds"])))
        except Exception as exc:
            logger.warning("Failed to load voice_home scenarios %s: %s", self._state_file, exc)

    def _save_state(self) -> None:
        if self._state_file is None:
            return
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "morning_config": self.morning_config,
                "quiet_hours": self.quiet_hours,
                "good_night_active": self.good_night_active,
                "welcome_delay_seconds": self.welcome_delay_seconds,
            }
            tmp = self._state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._state_file)
        except Exception as exc:
            logger.warning("Failed to save voice_home scenarios %s: %s", self._state_file, exc)

    # --- Guest Mode (Synced with PrivacyState) -------------------------

    def is_guest_mode(self) -> bool:
        if self.privacy_state is not None:
            return bool(getattr(self.privacy_state, "guest_mode", False))
        return self._local_guest_mode

    def set_guest_mode(
        self,
        enabled: bool,
        *,
        ttl_minutes: Optional[float] = None,
        source: str = "voice_home",
    ) -> Dict[str, Any]:
        ttl_s = float(ttl_minutes) * 60.0 if (enabled and ttl_minutes is not None and float(ttl_minutes) > 0) else None
        self._local_guest_mode = bool(enabled)
        if self.privacy_state is not None and hasattr(self.privacy_state, "set_guest_mode"):
            snap = self.privacy_state.set_guest_mode(
                bool(enabled),
                ttl_seconds=ttl_s,
                source=source,
                reason="voice_home_guest_mode",
            )
            return dict(snap)
        return {"guest_mode": self._local_guest_mode, "source": source}

    # --- Quiet Hours & Good Night --------------------------------------

    def is_quiet_hours(self, dt: Optional[datetime] = None) -> bool:
        if self.good_night_active:
            return True
        if not self.quiet_hours.get("enabled", True):
            return False
        cur = dt or self._now_dt_fn()
        is_weekend = cur.weekday() >= 5
        start_s = str(self.quiet_hours.get("weekend_start" if is_weekend else "weekday_start") or ("00:00" if is_weekend else "23:00"))
        end_s = str(self.quiet_hours.get("weekend_end" if is_weekend else "weekday_end") or ("09:00" if is_weekend else "07:00"))
        cur_min = _minutes_of_day(cur.hour, cur.minute)
        return _in_time_range(cur_min, start_s, end_s)

    def update_quiet_hours(
        self,
        *,
        enabled: Optional[bool] = None,
        weekday_start: Optional[str] = None,
        weekday_end: Optional[str] = None,
        weekend_start: Optional[str] = None,
        weekend_end: Optional[str] = None,
    ) -> Dict[str, Any]:
        if enabled is not None:
            self.quiet_hours["enabled"] = bool(enabled)
        for key, val in (
            ("weekday_start", weekday_start),
            ("weekday_end", weekday_end),
            ("weekend_start", weekend_start),
            ("weekend_end", weekend_end),
        ):
            if val is not None and str(val).strip():
                hh, mm = _parse_hhmm(str(val))
                self.quiet_hours[key] = _hhmm_str(hh, mm)
        self._save_state()
        return dict(self.quiet_hours)

    async def activate_good_night(
        self,
        *,
        source: str = "manual",
        speak_on_speaker: bool = True,
        dim_lights: bool = True,
    ) -> Dict[str, Any]:
        self.good_night_active = True
        self._save_state()

        if dim_lights and self.smarthome_service is not None and self.smarthome_service.is_configured():
            light_eid = str(self.morning_config.get("light_entity") or "").strip()
            if light_eid.startswith("light."):
                try:
                    await self.smarthome_service.call_service(light_eid, "turn_off", params={"transition": 5})
                except Exception:
                    pass

        speak_res = None
        if speak_on_speaker and self.speaker_manager is not None and not self.is_guest_mode():
            speak_res = await self.speaker_manager.speak(
                "Спокойной ночи. Отдыхай, я буду рядом и тихо присмотрю за домом.",
                scenario="good_night",
                emotion="whisper",
                style="whisper",
                explicit_call=(source != "auto"),
            )
        return {"good_night_active": True, "source": source, "speak": speak_res}

    def deactivate_good_night(self) -> Dict[str, Any]:
        self.good_night_active = False
        self._save_state()
        return {"good_night_active": False}

    # --- Morning 6/7/8 Calculator & Routine ----------------------------

    def update_morning_config(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(updates, dict):
            return dict(self.morning_config)
        if "rules" in updates and isinstance(updates["rules"], list):
            cleaned_rules: List[Dict[str, str]] = []
            for r in updates["rules"]:
                if isinstance(r, dict) and r.get("first_event_before") and r.get("wake_time"):
                    bh, bm = _parse_hhmm(str(r["first_event_before"]))
                    wh, wm = _parse_hhmm(str(r["wake_time"]))
                    cleaned_rules.append({
                        "first_event_before": _hhmm_str(bh, bm),
                        "wake_time": _hhmm_str(wh, wm),
                    })
            if cleaned_rules:
                cleaned_rules.sort(key=lambda item: _parse_hhmm(item["first_event_before"]))
                self.morning_config["rules"] = cleaned_rules
        for bool_key in ("enabled", "skip_holidays", "smooth_light", "weather_enabled", "agenda_enabled", "music_enabled"):
            if bool_key in updates and updates[bool_key] is not None:
                self.morning_config[bool_key] = bool(updates[bool_key])
        for hhmm_key in ("default_wake", "weekend_wake"):
            if hhmm_key in updates and updates[hhmm_key]:
                hh, mm = _parse_hhmm(str(updates[hhmm_key]))
                self.morning_config[hhmm_key] = _hhmm_str(hh, mm)
        if "pregen_lead_minutes" in updates and updates["pregen_lead_minutes"] is not None:
            self.morning_config["pregen_lead_minutes"] = max(1, min(5, int(updates["pregen_lead_minutes"])))
        if "light_entity" in updates and updates["light_entity"] is not None:
            self.morning_config["light_entity"] = str(updates["light_entity"]).strip().lower()
        if "music_source" in updates and updates["music_source"] in ("subwave", "navidrome", "none"):
            self.morning_config["music_source"] = str(updates["music_source"])
        self._save_state()
        return dict(self.morning_config)

    async def calculate_morning_wake(self, target_date: Optional[date] = None) -> Dict[str, Any]:
        now_dt = self._now_dt_fn()
        day = target_date or now_dt.date()
        tz = now_dt.tzinfo or timezone.utc
        day_start = datetime.combine(day, dt_time(0, 0), tzinfo=tz)
        day_end = datetime.combine(day, dt_time(23, 59, 59), tzinfo=tz)

        is_workday = day.weekday() < 5
        events: List[Dict[str, Any]] = []
        if self.calendar_store is not None:
            if hasattr(self.calendar_store, "is_workday"):
                try:
                    res = self.calendar_store.is_workday(day)
                    is_workday = bool(await res if inspect.isawaitable(res) else res)
                except Exception:
                    pass
            if hasattr(self.calendar_store, "query_window"):
                try:
                    events = await self.calendar_store.query_window(
                        day_start,
                        day_end,
                        reminder_store=self.reminder_store,
                    )
                except Exception:
                    events = []

        timed_events: List[Tuple[int, str, str]] = []
        for ev in events:
            if ev.get("kind") not in ("ics_event", "reminder"):
                continue
            raw_start = ev.get("start_at")
            if not raw_start:
                continue
            try:
                ev_dt = datetime.fromisoformat(str(raw_start).replace("Z", "+00:00"))
            except ValueError:
                continue
            if ev_dt.tzinfo is None:
                ev_dt = ev_dt.replace(tzinfo=tz)
            else:
                ev_dt = ev_dt.astimezone(tz)
            if ev_dt.date() != day:
                continue
            ev_min = _minutes_of_day(ev_dt.hour, ev_dt.minute)
            timed_events.append((ev_min, _hhmm_str(ev_dt.hour, ev_dt.minute), str(ev.get("title") or "Событие")))

        timed_events.sort(key=lambda item: item[0])
        first_event = None
        if timed_events:
            first_event = {"time": timed_events[0][1], "title": timed_events[0][2], "minutes": timed_events[0][0]}

        wake_time = str(self.morning_config.get("default_wake") or "08:00")
        reason = "default_wake"

        rules = sorted(
            self.morning_config.get("rules") or DEFAULT_MORNING_RULES,
            key=lambda r: _parse_hhmm(str(r.get("first_event_before") or "23:59")),
        )
        if first_event is not None:
            matched = False
            for rule in rules:
                bh, bm = _parse_hhmm(str(rule["first_event_before"]))
                if first_event["minutes"] < _minutes_of_day(bh, bm):
                    wake_time = str(rule["wake_time"])
                    reason = f"first_event_before_{rule['first_event_before']}"
                    matched = True
                    break
            if not matched:
                reason = "after_rule_cutoffs"
        elif not is_workday and self.morning_config.get("skip_holidays", True):
            wake_time = str(self.morning_config.get("weekend_wake") or wake_time)
            reason = "holiday_or_weekend"

        wh, wm = _parse_hhmm(wake_time)
        lead_min = max(1, min(5, int(self.morning_config.get("pregen_lead_minutes") or 2)))
        wake_dt = datetime.combine(day, dt_time(wh, wm), tzinfo=tz)
        pregen_dt = wake_dt - timedelta(minutes=lead_min)

        return {
            "date": day.isoformat(),
            "is_workday": is_workday,
            "wake_time": _hhmm_str(wh, wm),
            "pregen_time": _hhmm_str(pregen_dt.hour, pregen_dt.minute),
            "pregen_lead_minutes": lead_min,
            "first_event": first_event,
            "events_count": len(timed_events),
            "reason": reason,
        }

    async def build_morning_text(self, target_date: Optional[date] = None) -> str:
        calc = await self.calculate_morning_wake(target_date)
        parts = [f"Доброе утро! Сейчас {calc['wake_time']}."]
        if self.morning_config.get("weather_enabled") and self.weather_service is not None:
            try:
                if hasattr(self.weather_service, "get_forecast_168h"):
                    w = await self.weather_service.get_forecast_168h()
                    if isinstance(w, dict) and w.get("temperature_c") is not None:
                        parts.append(f"За окном {w['temperature_c']} градусов, {w.get('condition', 'свежо')}.")
            except Exception:
                pass
        if self.morning_config.get("agenda_enabled") and calc.get("first_event"):
            fe = calc["first_event"]
            parts.append(f"Первое дело сегодня в {fe['time']} — {fe['title']}.")
        elif self.morning_config.get("agenda_enabled"):
            parts.append("Утренних ранних дел в календаре нет, можно просыпаться спокойно.")
        return " ".join(parts)

    async def pregenerate_morning(self, target_date: Optional[date] = None) -> Dict[str, Any]:
        if self.speaker_manager is None:
            return {"ok": False, "reason": "speaker_manager_unavailable"}
        text = await self.build_morning_text(target_date)
        calc = await self.calculate_morning_wake(target_date)
        key = f"morning:{calc['date']}"
        res = await self.speaker_manager.pregenerate_clip(key, text, emotion="smile")
        return {**res, "date": calc["date"], "wake_time": calc["wake_time"], "text": text}

    async def execute_morning_routine(
        self,
        *,
        target_date: Optional[date] = None,
        explicit_call: bool = False,
    ) -> Dict[str, Any]:
        self.good_night_active = False
        self._save_state()

        if not self.morning_config.get("enabled", True):
            return {"ok": False, "skipped": True, "reason": "morning_disabled"}
        if self.is_guest_mode() and not explicit_call:
            return {"ok": False, "skipped": True, "reason": "guest_mode_active"}

        calc = await self.calculate_morning_wake(target_date)
        text = await self.build_morning_text(target_date)

        # 1. Smooth light
        light_res = None
        light_eid = str(self.morning_config.get("light_entity") or "").strip()
        if self.morning_config.get("smooth_light") and light_eid.startswith("light.") and self.smarthome_service is not None:
            try:
                light_res = await self.smarthome_service.call_service(
                    light_eid,
                    "turn_on",
                    params={
                        "brightness_pct": 65,
                        "transition": int(self.morning_config.get("light_transition_seconds") or 120),
                    },
                )
            except Exception as exc:
                light_res = {"ok": False, "error": str(exc)}

        # 2. Speak via SpeakerManager using pre-generated clip if ready
        speak_res = None
        if self.speaker_manager is not None:
            speak_res = await self.speaker_manager.speak(
                text,
                scenario="morning",
                emotion="smile",
                pregen_key=f"morning:{calc['date']}",
                importance="important",
                explicit_call=explicit_call,
            )

        # 3. Optional SubWave / Music start
        music_res = None
        if self.morning_config.get("music_enabled") and self.morning_config.get("music_source") != "none":
            music_res = {"requested_source": self.morning_config.get("music_source"), "status": "queued"}

        return {
            "ok": True,
            "calc": calc,
            "text": text,
            "light": light_res,
            "speak": speak_res,
            "music": music_res,
        }

    # --- Welcome Home (1-2m delay, skip <30m, night/guest rules) ------

    async def handle_presence_transition(
        self,
        is_home: bool,
        *,
        delay_seconds: Optional[float] = None,
        wait_for_delay: bool = False,
    ) -> Dict[str, Any]:
        now_m = self._now_mono_fn()
        if not is_home:
            self._is_home = False
            self._last_left_mono = now_m
            if self._pending_welcome_task is not None and not self._pending_welcome_task.done():
                self._pending_welcome_task.cancel()
            return {"is_home": False, "left_recorded": True}

        was_home = self._is_home
        self._is_home = True
        if was_home is True:
            return {"triggered": False, "skipped": True, "reason": "already_home"}

        if self._last_left_mono is not None:
            absence_s = max(0.0, now_m - self._last_left_mono)
            if absence_s < self.min_absence_seconds:
                return {
                    "triggered": False,
                    "skipped": True,
                    "reason": "short_absence_under_30m",
                    "absence_seconds": round(absence_s, 1),
                }

        if self.is_guest_mode():
            return {"triggered": False, "skipped": True, "reason": "guest_mode_active"}

        effective_delay = self.welcome_delay_seconds if delay_seconds is None else max(0.0, float(delay_seconds))
        pregen_key = f"welcome:{int(now_m)}"
        greeting = "С возвращением домой! Рада, что ты уже на месте."

        if self.speaker_manager is not None and not self.is_quiet_hours():
            try:
                await self.speaker_manager.pregenerate_clip(pregen_key, greeting, emotion="happy")
            except Exception:
                pass

        async def _deliver_welcome() -> Dict[str, Any]:
            if effective_delay > 0:
                await asyncio.sleep(effective_delay)
            if self.is_guest_mode():
                return {"delivered": False, "skipped": True, "reason": "guest_mode_active"}
            if self.is_quiet_hours():
                tb = self.telegram_bridge
                if tb is not None and hasattr(tb, "send_proactive_message"):
                    try:
                        res = tb.send_proactive_message("С возвращением домой! Уже поздно, так что шепчу тебе здесь, чтобы не шуметь.")
                        if inspect.isawaitable(res):
                            await res
                        return {"delivered": True, "channel": "telegram_quiet"}
                    except Exception:
                        pass
                if self.speaker_manager is not None:
                    res_w = await self.speaker_manager.speak(
                        greeting,
                        scenario="welcome_home",
                        emotion="whisper",
                        style="whisper",
                        pregen_key=pregen_key,
                    )
                    return {"delivered": bool((res_w or {}).get("ok")), "channel": "speaker_whisper", "speak": res_w}
                return {"delivered": False, "skipped": True, "reason": "quiet_hours"}

            if self.speaker_manager is not None:
                res_s = await self.speaker_manager.speak(
                    greeting,
                    scenario="welcome_home",
                    emotion="happy",
                    pregen_key=pregen_key,
                    importance="important",
                )
                return {"delivered": bool((res_s or {}).get("ok")), "channel": "speaker", "speak": res_s}
            return {"delivered": False, "reason": "speaker_manager_unavailable"}

        if wait_for_delay:
            result = await _deliver_welcome()
            return {"triggered": True, "delay_seconds": effective_delay, "pregen_key": pregen_key, **result}

        if self._pending_welcome_task is not None and not self._pending_welcome_task.done():
            self._pending_welcome_task.cancel()
        self._pending_welcome_task = asyncio.create_task(_deliver_welcome())
        return {
            "triggered": True,
            "scheduled": True,
            "delay_seconds": effective_delay,
            "pregen_key": pregen_key,
        }

    async def shutdown(self) -> None:
        task, self._pending_welcome_task = self._pending_welcome_task, None
        if task is not None and not task.done():
            task.cancel()

    def status(self) -> Dict[str, Any]:
        return {
            "guest_mode": self.is_guest_mode(),
            "good_night_active": self.good_night_active,
            "quiet_hours_active": self.is_quiet_hours(),
            "quiet_hours": dict(self.quiet_hours),
            "morning_config": dict(self.morning_config),
            "welcome_delay_seconds": self.welcome_delay_seconds,
            "min_absence_seconds": self.min_absence_seconds,
        }
