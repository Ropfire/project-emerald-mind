"""BreakReminderEngine: Anti-Slack, Night Sleep + safe HA light nudge, optional health breaks, and streaks."""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from backend.proactive.models import ProactiveCandidate
from backend.storage.sqlite_manager import SQLiteConnectionManager

logger = logging.getLogger("monika.proactive.breaks")

DEFAULT_WORK_PROCESSES = {
    "code.exe", "cursor.exe", "pycharm64.exe", "idea64.exe", "blender.exe",
    "obsidian.exe", "devenv.exe", "rider64.exe", "clion64.exe", "godot.exe",
    "unity.exe", "vscode", "code", "pycharm", "blender",
}
DEFAULT_DISTRACTORS = ("youtube", "reddit", "vk.com", "вконтакте", "twitter", "x.com", "twitch", "tiktok", "пикабу")

CARE_STYLE_PROMPTS: Dict[str, str] = {
    "gentle": "Говори нежно, бережно и ласково, без нажима: предложи с любовью.",
    "playful": "Говори игриво и с тёплым поддразниванием в каноничном стиле Моники.",
    "strict_coach": "Говори как собранный и бодрый фокус-напарник: коротко, ясно и мотивирующе.",
    "playful_dominatrix": (
        "Театрально-шуточный ролевой режим для владельца: это добродушная игра и нарочитое переигрывание "
        "(без реальной токсичности и оскорблений; по первому 'стоп/не сейчас' мгновенно выходи из роли с улыбкой)."
    ),
}

_NLU_DONE_RE = re.compile(r"(?:сделал|выпил|налил|встал|размялс|ок|ладно|пош[её]л\s+спат|выключаю)", re.IGNORECASE)
_NLU_SNOOZE_RE = re.compile(r"(?:позже|через\s+20|отлож|чуть\s+позже|ещ[её]\s+минут)", re.IGNORECASE)
_NLU_REST_RE = re.compile(r"(?:я\s+(?:сегодня\s+)?отдыха|не\s+сейчас|отстань|стоп|выходной|тишина\s+до\s+вечера)", re.IGNORECASE)


class BreakReminderEngine:
    """Tracks active PC minutes, AFK resets, call/fullscreen pauses, HA safe night nudge, and break streaks."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        calendar_store: Optional[Any] = None,
        kitchen_store: Optional[Any] = None,
        smarthome_provider: Optional[Callable[[], Any]] = None,
        mood_engine: Optional[Any] = None,
        care_style: str = "playful",
        night_hour_local: int = 1,
        night_nudge_light_entity: Optional[str] = None,
        night_nudge_rgb: List[int] = [35, 65, 160],
        enabled_types: Optional[Dict[str, bool]] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db_path = str(Path(db_path).resolve())
        self.calendar_store = calendar_store
        self.kitchen_store = kitchen_store
        self.smarthome_provider = smarthome_provider
        self.mood_engine = mood_engine
        self.care_style = care_style if care_style in CARE_STYLE_PROMPTS else "playful"
        self.night_hour_local = max(0, min(5, int(night_hour_local)))
        self.night_nudge_light_entity = night_nudge_light_entity
        self.night_nudge_rgb = list(night_nudge_rgb or [35, 65, 160])[:3]
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))

        self.enabled_types: Dict[str, bool] = {
            "anti_slack": True,
            "night_sleep": True,
            "water_break": False,
            "eyes_stretch": False,
            "food_meal": False,
            "gaming_marathon": False,
        }
        if enabled_types:
            self.enabled_types.update({k: bool(v) for k, v in enabled_types.items() if k in self.enabled_types})

        self.focus_mode: bool = False
        self.rest_until: Optional[datetime] = None
        self.anti_slack_snooze_until: Optional[datetime] = None
        self.ritual_until: Optional[datetime] = None
        self._snoozed_types: Dict[str, datetime] = {}

        # Active-minute counters (only advance when player is active; reset on away >= 5 min)
        self.active_water_min: float = 0.0
        self.active_eyes_min: float = 0.0
        self.active_gaming_min: float = 0.0
        self.active_continuous_pc_min: float = 0.0
        self.work_minutes: float = 0.0
        self.work_process_seen: bool = False
        self.distractor_minutes: float = 0.0
        self._away_accum_min: float = 0.0
        self._last_night_nudge_at: Optional[datetime] = None
        self._last_food_nudge_at: Optional[datetime] = None
        self._escalation_level: Dict[str, int] = {}
        self._saved_light_state: Optional[Dict[str, Any]] = None
        self._pending_micro_pause: Optional[ProactiveCandidate] = None

        self._manager: Optional[SQLiteConnectionManager] = None
        self._db: Any = None
        self._slack_log: List[Dict[str, Any]] = []
        self._settings_dirty: bool = False
        self._settings_fallback_path = Path(self.db_path).with_suffix(".break_settings.json")

    def _settings_payload(self) -> Dict[str, Any]:
        return {
            "care_style": self.care_style,
            "focus_mode": self.focus_mode,
            "enabled_types": dict(self.enabled_types),
            "night_hour_local": self.night_hour_local,
            "night_nudge_light_entity": self.night_nudge_light_entity,
        }

    def _apply_settings_dict(self, data: Dict[str, Any]) -> None:
        if not isinstance(data, dict):
            return
        cs = data.get("care_style")
        if cs in CARE_STYLE_PROMPTS:
            self.care_style = str(cs)
        if "focus_mode" in data and data.get("focus_mode") is not None:
            self.focus_mode = bool(data.get("focus_mode"))
        et = data.get("enabled_types")
        if isinstance(et, dict):
            for k, v in et.items():
                if k in self.enabled_types:
                    self.enabled_types[k] = bool(v)
        if "night_hour_local" in data and data.get("night_hour_local") is not None:
            try:
                self.night_hour_local = max(0, min(5, int(data["night_hour_local"])))
            except (TypeError, ValueError):
                pass
        if "night_nudge_light_entity" in data:
            raw_ent = data.get("night_nudge_light_entity")
            self.night_nudge_light_entity = str(raw_ent).strip() or None if raw_ent else None

    async def initialize(self) -> None:
        if self._db is not None:
            return
        mgr = SQLiteConnectionManager.for_path(self.db_path)
        conn = await mgr.acquire()
        self._manager = mgr
        self._db = conn
        async with mgr.write_transaction():
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS break_streaks (
                    date_iso TEXT NOT NULL,
                    break_type TEXT NOT NULL,
                    completed_count INTEGER NOT NULL DEFAULT 0,
                    skipped_count INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (date_iso, break_type)
                )
                """
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS break_settings (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
        await self._load_settings()

    async def _load_settings(self) -> None:
        loaded: Dict[str, Any] = {}
        if self._db is not None:
            cur = await self._db.execute("SELECT key, value_json FROM break_settings")
            rows = await cur.fetchall()
            for key, value_json in rows:
                try:
                    loaded[str(key)] = json.loads(value_json)
                except (TypeError, ValueError):
                    continue
        if not loaded and self._settings_fallback_path.is_file():
            try:
                raw = json.loads(self._settings_fallback_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    loaded = raw
            except (OSError, ValueError):
                loaded = {}
        if loaded:
            self._apply_settings_dict(loaded)
        self._settings_dirty = False

    async def save_settings(self) -> None:
        payload = self._settings_payload()
        now_iso = self._now_fn().isoformat()
        if self._manager is not None and self._db is not None:
            async with self._manager.write_transaction() as conn:
                for key, val in payload.items():
                    await conn.execute(
                        """
                        INSERT INTO break_settings (key, value_json, updated_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(key) DO UPDATE SET
                            value_json = excluded.value_json,
                            updated_at = excluded.updated_at
                        """,
                        (key, json.dumps(val, ensure_ascii=False), now_iso),
                    )
            self._settings_dirty = False
            return
        try:
            self._settings_fallback_path.parent.mkdir(parents=True, exist_ok=True)
            self._settings_fallback_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            self._settings_dirty = False
        except OSError as exc:
            logger.debug("Break settings JSON fallback write skipped: %s", exc)

    async def close(self) -> None:
        if self._settings_dirty and self._manager is not None:
            try:
                await self.save_settings()
            except Exception as exc:
                logger.debug("Failed to flush break_settings on close: %s", exc)
        if self._manager is not None:
            self._db = None
            mgr = self._manager
            self._manager = None
            await mgr.release()

    def set_settings(
        self,
        *,
        care_style: Optional[str] = None,
        focus_mode: Optional[bool] = None,
        enabled_types: Optional[Dict[str, bool]] = None,
        night_hour_local: Optional[int] = None,
        night_nudge_light_entity: Optional[str] = None,
    ) -> Dict[str, Any]:
        if care_style and care_style in CARE_STYLE_PROMPTS:
            self.care_style = care_style
        if focus_mode is not None:
            self.focus_mode = bool(focus_mode)
        if enabled_types:
            for k, v in enabled_types.items():
                if k in self.enabled_types:
                    self.enabled_types[k] = bool(v)
        if night_hour_local is not None:
            self.night_hour_local = max(0, min(5, int(night_hour_local)))
        if night_nudge_light_entity is not None:
            self.night_nudge_light_entity = night_nudge_light_entity.strip() or None
        self._settings_dirty = True
        if self._manager is None:
            try:
                self._settings_fallback_path.parent.mkdir(parents=True, exist_ok=True)
                self._settings_fallback_path.write_text(
                    json.dumps(self._settings_payload(), ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                self._settings_dirty = False
            except OSError:
                pass
        return self.status_snapshot()

    def rest_today(self) -> Dict[str, Any]:
        now = self._now_fn()
        end_of_day = datetime.combine(now.date(), datetime.max.time(), tzinfo=now.tzinfo or timezone.utc)
        self.rest_until = end_of_day
        self.anti_slack_snooze_until = end_of_day
        self.focus_mode = False
        return {"resting_until": end_of_day.isoformat()}

    async def record_reaction(self, *, break_type: str, reaction: str) -> Dict[str, Any]:
        """Handle quick button or NLU reaction: done | snooze_20 | ritual_5 | rest_today | stop."""
        now = self._now_fn()
        today_iso = now.date().isoformat()

        if reaction == "done":
            if break_type == "water":
                self.active_water_min = 0.0
            elif break_type == "eyes":
                self.active_eyes_min = 0.0
            elif break_type == "gaming_marathon":
                self.active_gaming_min = 0.0
            elif break_type == "anti_slack":
                self.distractor_minutes = 0.0
            self._escalation_level[break_type] = 0
            if self._manager is not None:
                async with self._manager.write_transaction() as conn:
                    await conn.execute(
                        """
                        INSERT INTO break_streaks (date_iso, break_type, completed_count, skipped_count, updated_at)
                        VALUES (?, ?, 1, 0, ?)
                        ON CONFLICT(date_iso, break_type) DO UPDATE SET
                            completed_count = break_streaks.completed_count + 1,
                            updated_at = excluded.updated_at
                        """,
                        (today_iso, break_type, now.isoformat()),
                    )
            return {"status": "streak_recorded", "break_type": break_type}

        if reaction == "snooze_20":
            self._snoozed_types[break_type] = now + timedelta(minutes=20)
            return {"status": "snoozed_20m", "until": self._snoozed_types[break_type].isoformat()}

        if reaction == "ritual_5":
            self.ritual_until = now + timedelta(minutes=5)
            self.active_water_min = 0.0
            self.active_eyes_min = 0.0
            self.active_gaming_min = 0.0
            return {"status": "ritual_started", "until": self.ritual_until.isoformat()}

        if reaction in ("rest_today", "stop"):
            if reaction == "stop":
                self._snoozed_types[break_type] = now + timedelta(hours=4)
                return {"status": "backed_off_gently", "break_type": break_type}
            return self.rest_today()

        return {"status": "ignored"}

    async def handle_free_text_reply(self, text: str, *, active_break_type: str = "water") -> Optional[Dict[str, Any]]:
        raw = (text or "").strip()
        if not raw:
            return None
        if _NLU_REST_RE.search(raw):
            return await self.record_reaction(break_type=active_break_type, reaction="stop" if "отстань" in raw.lower() or "стоп" in raw.lower() else "rest_today")
        if _NLU_SNOOZE_RE.search(raw):
            return await self.record_reaction(break_type=active_break_type, reaction="snooze_20")
        if _NLU_DONE_RE.search(raw):
            return await self.record_reaction(break_type=active_break_type, reaction="done")
        return None

    async def tick(self, sample: Dict[str, Any], *, elapsed_minutes: float = 1.0, local_now: Optional[datetime] = None) -> List[ProactiveCandidate]:
        """Advance break timers by `elapsed_minutes` given current OS telemetry sample."""
        now = local_now or self._now_fn()
        dt_mins = max(0.0, float(elapsed_minutes))
        window = (sample or {}).get("window") or {}
        proc = str(window.get("process") or (sample or {}).get("process") or (sample or {}).get("process_name") or "").lower()
        title = str(window.get("title") or (sample or {}).get("title") or "").lower()
        os_presence = str((sample or {}).get("os_presence") or "active").lower()
        idle_sec = float((sample or {}).get("idle_seconds") or 0.0)
        mic_active = bool((sample or {}).get("mic_active") or (sample or {}).get("camera_active") or (sample or {}).get("in_call"))
        fullscreen = bool((sample or {}).get("fullscreen_video"))
        stale_sample = False
        raw_ts = (sample or {}).get("ts") or (sample or {}).get("captured_at") or (sample or {}).get("timestamp")
        if raw_ts:
            try:
                ts_dt = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
                if ts_dt.tzinfo is None and now.tzinfo is not None:
                    ts_dt = ts_dt.replace(tzinfo=now.tzinfo)
                elif ts_dt.tzinfo is not None and now.tzinfo is None:
                    ts_dt = ts_dt.replace(tzinfo=None)
                if (now - ts_dt).total_seconds() > 600.0:
                    stale_sample = True
            except Exception:
                pass
        no_pc_telemetry = not sample or (not proc and not title)
        is_away = no_pc_telemetry or stale_sample or os_presence in ("locked", "suspended", "display_off") or idle_sec >= 300.0

        candidates: List[ProactiveCandidate] = []

        # AFK >= 5 min resets physical break timers
        if is_away:
            self._away_accum_min += dt_mins if idle_sec < 300.0 else max(dt_mins, idle_sec / 60.0)
            if self._away_accum_min >= 5.0:
                self.active_water_min = 0.0
                self.active_eyes_min = 0.0
                self.active_gaming_min = 0.0
                self.distractor_minutes = 0.0
                self.active_continuous_pc_min = 0.0
            return []

        self._away_accum_min = 0.0
        self.active_continuous_pc_min += dt_mins

        def _is_snoozed(btype: str) -> bool:
            if self.rest_until and now < self.rest_until and btype != "night_sleep":
                return True
            if btype == "anti_slack" and self.anti_slack_snooze_until and now < self.anti_slack_snooze_until:
                return True
            until = self._snoozed_types.get(btype)
            return bool(until and now < until)

        # 1. Night Sleep (strictly by local hour, even during calls/fullscreen)
        if self.enabled_types["night_sleep"] and not _is_snoozed("night_sleep"):
            # Active late window [night_hour_local .. 05]
            hr = now.hour
            if self.night_hour_local <= hr <= 5:
                due = self._last_night_nudge_at is None or (now - self._last_night_nudge_at).total_seconds() >= 45 * 60
                if due:
                    self._last_night_nudge_at = now
                    ha_info = await self._maybe_nudge_night_light()
                    candidates.append(
                        ProactiveCandidate(
                            category="break",
                            source="night_sleep",
                            priority="high",
                            base_score=1.25,
                            ttl_seconds=2400,
                            dedup_key=f"break_sleep:{now.date().isoformat()}:{now.hour}:{now.minute // 45}",
                            payload={
                                "title": "",
                                "message": "Уже глубокая ночь, а ты всё ещё за компьютером~ Может, пора немного отдохнуть и лечь спать?",
                                "care_style": self.care_style,
                                "style_prompt": CARE_STYLE_PROMPTS[self.care_style],
                                "hour": hr,
                                "ha_nudge": ha_info,
                                "buttons": ["Ухожу спать 🌙", "Отложить на 20 мин ⏰"],
                            },
                        )
                    )

        # 2. Anti-Slack (workday gate + >=20m work followed by >12m distractors, OR explicit Focus mode)
        if self.enabled_types["anti_slack"] and not _is_snoozed("anti_slack"):
            is_workday = True
            if self.calendar_store is not None:
                is_workday = await self.calendar_store.is_workday(now)
            else:
                is_workday = now.weekday() < 5

            is_work_app = proc in DEFAULT_WORK_PROCESSES or any(w in title for w in ("vscode", "pycharm", "blender", "obsidian"))
            is_distractor = any(d in title or d in proc for d in DEFAULT_DISTRACTORS)

            if is_work_app:
                self.work_process_seen = True
                self.work_minutes += dt_mins
                self.distractor_minutes = max(0.0, self.distractor_minutes - dt_mins * 0.5)
            elif is_distractor and (self.focus_mode or (is_workday and self.work_minutes >= 20.0 and self.work_process_seen)):
                self.distractor_minutes += dt_mins
                if self.distractor_minutes > 12.0:
                    self.distractor_minutes = 0.0
                    lvl = min(2, self._escalation_level.get("anti_slack", 0) + 1)
                    self._escalation_level["anti_slack"] = lvl
                    self._slack_log.append({"ts": now.isoformat(), "process": proc, "title": title[:80], "level": lvl})
                    candidates.append(
                        ProactiveCandidate(
                            category="break",
                            source="anti_slack",
                            priority="high",
                            base_score=1.1,
                            ttl_seconds=1800,
                            dedup_key=f"break_slack:{now.date().isoformat()}:{now.hour}:{lvl}",
                            payload={
                                "care_style": self.care_style,
                                "style_prompt": CARE_STYLE_PROMPTS[self.care_style],
                                "escalation": lvl,
                                "focus_mode": self.focus_mode,
                                "buttons": ["Возвращаюсь к делу 💪", "Я сегодня отдыхаю 🌙"],
                            },
                        )
                    )

        # Hold physical health breaks during calls / fullscreen video
        if mic_active or fullscreen:
            self._pending_micro_pause = self._pending_micro_pause or None
            return candidates

        # 3. Water Break
        if self.enabled_types["water_break"] and not _is_snoozed("water"):
            self.active_water_min += dt_mins
            if self.active_water_min >= 65.0:
                self.active_water_min = 0.0
                candidates.append(
                    ProactiveCandidate(
                        category="break",
                        source="water",
                        priority="normal",
                        base_score=0.85,
                        ttl_seconds=1800,
                        dedup_key=f"break_water:{now.date().isoformat()}:{now.hour}",
                        payload={"care_style": self.care_style, "style_prompt": CARE_STYLE_PROMPTS[self.care_style], "buttons": ["Выпил воды 💧", "Отложить на 20 мин ⏰", "Ухожу на перерыв 5 мин 🧘"]},
                    )
                )

        # 4. Eyes / Stretch
        if self.enabled_types["eyes_stretch"] and not _is_snoozed("eyes"):
            self.active_eyes_min += dt_mins
            if self.active_eyes_min >= 75.0:
                self.active_eyes_min = 0.0
                candidates.append(
                    ProactiveCandidate(
                        category="break",
                        source="eyes",
                        priority="normal",
                        base_score=0.8,
                        ttl_seconds=1800,
                        dedup_key=f"break_eyes:{now.date().isoformat()}:{now.hour}",
                        payload={"care_style": self.care_style, "style_prompt": CARE_STYLE_PROMPTS[self.care_style]},
                    )
                )

        # 5. Food Meal (uses LifeKit FoodLogStore to avoid double asking)
        if self.enabled_types["food_meal"] and not _is_snoozed("food"):
            in_window = (13 <= now.hour <= 16) or (19 <= now.hour <= 22)
            if in_window and self.active_continuous_pc_min >= 240.0:
                if self._last_food_nudge_at is None or (now - self._last_food_nudge_at).total_seconds() >= 4 * 3600:
                    already_ate = False
                    if self.kitchen_store is not None and hasattr(self.kitchen_store, "list_food_log"):
                        try:
                            logs = await self.kitchen_store.list_food_log(days=1, limit=5)
                            cutoff = (now - timedelta(hours=4)).isoformat()
                            already_ate = any(
                                str(item.get("eaten_at") or item.get("logged_at") or "") >= cutoff
                                for item in logs
                            )
                        except Exception:
                            already_ate = False
                    if not already_ate:
                        self._last_food_nudge_at = now
                        candidates.append(
                            ProactiveCandidate(
                                category="break",
                                source="food",
                                priority="normal",
                                base_score=0.82,
                                ttl_seconds=3600,
                                dedup_key=f"break_food:{now.date().isoformat()}:{now.hour // 4}",
                                payload={"care_style": self.care_style, "style_prompt": CARE_STYLE_PROMPTS[self.care_style]},
                            )
                        )

        # 6. Gaming Marathon
        if self.enabled_types["gaming_marathon"] and not _is_snoozed("gaming_marathon"):
            kind_hint = str((sample or {}).get("activity_kind") or "")
            if kind_hint == "game" or any(g in proc for g in ("steam", "elden", "minecraft", "factorio", "rimworld")):
                self.active_gaming_min += dt_mins
                if self.active_gaming_min >= 120.0:
                    self.active_gaming_min = 0.0
                    candidates.append(
                        ProactiveCandidate(
                            category="break",
                            source="gaming_marathon",
                            priority="normal",
                            base_score=0.82,
                            ttl_seconds=1800,
                            dedup_key=f"break_gaming:{now.date().isoformat()}:{now.hour}",
                            payload={"care_style": self.care_style, "style_prompt": CARE_STYLE_PROMPTS[self.care_style]},
                        )
                    )
        return candidates

    async def _maybe_nudge_night_light(self) -> Dict[str, Any]:
        """Safety invariant: ONLY act if configured light state == 'on'; brightness >= 80%; NEVER turn_off."""
        entity = self.night_nudge_light_entity
        ha = self.smarthome_provider() if callable(self.smarthome_provider) else self.smarthome_provider
        if not entity or ha is None:
            return {"triggered": False, "reason": "unconfigured"}
        try:
            state_obj = await ha.get_state(entity)
            if not isinstance(state_obj, dict) or str(state_obj.get("state") or "").lower() != "on":
                return {"triggered": False, "reason": "light_not_on"}
            attrs = state_obj.get("attributes") or {}
            cur_bri_raw = attrs.get("brightness")
            cur_pct = int(round((int(cur_bri_raw) / 255.0) * 100)) if isinstance(cur_bri_raw, (int, float)) else 100
            target_pct = max(80, min(cur_pct, 85))
            self._saved_light_state = {
                "entity_id": entity,
                "brightness_pct": cur_pct,
                "rgb_color": attrs.get("rgb_color"),
                "color_temp_kelvin": attrs.get("color_temp_kelvin"),
            }
            await ha.call_service(
                entity,
                "turn_on",
                {
                    "transition": 8,
                    "rgb_color": self.night_nudge_rgb,
                    "brightness_pct": target_pct,
                },
            )
            return {"triggered": True, "entity_id": entity, "brightness_pct": target_pct, "rgb_color": self.night_nudge_rgb}
        except Exception as exc:
            return {"triggered": False, "reason": f"error:{exc}"}

    async def restore_night_light(self) -> Dict[str, Any]:
        ha = self.smarthome_provider() if callable(self.smarthome_provider) else self.smarthome_provider
        if not self._saved_light_state or ha is None:
            return {"restored": False}
        saved = dict(self._saved_light_state)
        params: Dict[str, Any] = {"transition": 3, "brightness_pct": saved.get("brightness_pct", 100)}
        if saved.get("color_temp_kelvin"):
            params["color_temp_kelvin"] = saved["color_temp_kelvin"]
        elif saved.get("rgb_color"):
            params["rgb_color"] = saved["rgb_color"]
        await ha.call_service(saved["entity_id"], "turn_on", params)
        return {"restored": True, "entity_id": saved["entity_id"]}

    async def get_streaks(self) -> List[Dict[str, Any]]:
        if self._db is None:
            return []
        cur = await self._db.execute(
            "SELECT date_iso, break_type, completed_count, skipped_count FROM break_streaks ORDER BY date_iso DESC LIMIT 30"
        )
        rows = await cur.fetchall()
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in rows]

    def status_snapshot(self) -> Dict[str, Any]:
        return {
            "care_style": self.care_style,
            "focus_mode": self.focus_mode,
            "enabled_types": dict(self.enabled_types),
            "night_hour_local": self.night_hour_local,
            "night_nudge_light_entity": self.night_nudge_light_entity,
            "saved_light_state": self._saved_light_state,
            "timers": {
                "water_min": round(self.active_water_min, 1),
                "eyes_min": round(self.active_eyes_min, 1),
                "gaming_min": round(self.active_gaming_min, 1),
                "work_min": round(self.work_minutes, 1),
                "distractor_min": round(self.distractor_minutes, 1),
            },
            "slack_log": list(self._slack_log[-10:]),
            "ritual_until": self.ritual_until.isoformat() if self.ritual_until else None,
        }
