"""GameSessionManager: 3-tier event filter, Action Guard, Company Mode, Anti-Tilt, MAS emptydesk & settings."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import logging
from pathlib import Path
import re
import time
from typing import Any, Callable, Dict, List, Optional
import uuid

from backend.gaming.adapter_api import (
    AntiSpoilerGuard,
    AntiTiltGuard,
    EventPriority,
    GameActionGuard,
    GameActionRequest,
    GameMode,
    ModSafetyShield,
    NonMilitaryStyleChecker,
    StyleMode,
)

logger = logging.getLogger("monika.gaming.session")


@dataclass
class ActiveGameSession:
    session_id: str
    game_id: str
    title: str
    process_name: str = ""
    mode: str = GameMode.OBSERVER.value
    style_mode: str = StyleMode.META.value
    company_mode: bool = False
    anti_cheat_blocked: bool = False
    anti_cheat_name: str = ""
    anti_spoiler: bool = True
    completed_by_player: bool = False
    in_cutscene: bool = False
    player_name: str = "Игрок"
    started_mono: float = field(default_factory=time.monotonic)
    last_heartbeat_mono: float = field(default_factory=time.monotonic)
    last_heartbeat_ts: float = field(default_factory=time.time)
    last_notable_mono: float = 0.0
    last_ambient_mono: float = 0.0
    recent_failures: int = 0
    tilted: bool = False
    events_total: int = 0
    highlights: List[str] = field(default_factory=list)
    telemetry_source: str = "observer"


class GameSessionManager:
    """
    Central coordinator for gaming sessions:
    - 3-tier event filtering (`critical` / `notable` 2-3m cooldown / `ambient`) + Cutscene Guard
    - Strict typed `GameActionGuard` (0 eval, 20s deadlock timeout, !stop interrupt)
    - Company Mode (`company_mode=True`) privacy & command filtering
    - MAS `emptydesk` state machine (without touching `characters/monika`, 60s heartbeat auto-return, MoodEngine afterglow)
    - Persistent settings (`backend/data/gaming_settings.json`)
    """

    _ALLOWED_AFTERGLOW_EXPRESSIONS = (
        "1hua", "1eua", "1eka", "1hub", "1esa", "1sub", "1wud",
    )

    def __init__(
        self,
        *,
        callout_pool: Optional[Any] = None,
        adventure_log: Optional[Any] = None,
        observer_manager: Optional[Any] = None,
        mood_engine: Optional[Any] = None,
        voice_service: Optional[Any] = None,
        llm_client: Optional[Any] = None,
        settings_path: Optional[Path] = None,
        notable_cooldown_seconds: float = 150.0,
        ambient_cooldown_seconds: float = 240.0,
        emptydesk_timeout_seconds: float = 60.0,
        now_mono_fn: Optional[Callable[[], float]] = None,
    ) -> None:
        self.callout_pool = callout_pool
        self.adventure_log = adventure_log
        self.observer_manager = observer_manager
        self.mood_engine = mood_engine
        self.voice_service = voice_service
        self.llm_client = llm_client
        self.settings_path = Path(settings_path) if settings_path else None
        self.notable_cooldown_seconds = max(30.0, float(notable_cooldown_seconds))
        self.ambient_cooldown_seconds = max(60.0, float(ambient_cooldown_seconds))
        self.emptydesk_timeout_seconds = max(5.0, float(emptydesk_timeout_seconds))
        self._now_mono = now_mono_fn or time.monotonic

        self.active_session: Optional[ActiveGameSession] = None
        self.action_guard = GameActionGuard()
        self.mod_shield = ModSafetyShield()

        # MAS emptydesk state (strictly metadata in RAM; NEVER touches characters/monika)
        self.emptydesk_active: bool = False
        self.emptydesk_note: str = ""
        self.emptydesk_game_id: str = ""
        self.emptydesk_game_title: str = ""
        self.emptydesk_style_mode: str = StyleMode.META.value
        self.emptydesk_recall_requested: bool = False
        self.emptydesk_auto_returned: bool = False
        self.last_afterglow_hint: str = ""
        self.last_afterglow_lines: List[Dict[str, str]] = []
        self._last_session_snapshot: Dict[str, Any] = {}
        self.last_heartbeat_ts: Optional[float] = None

        # Anti-cheat & Arbiter live telemetry snapshot for Dashboard
        self.last_anticheat_state: Dict[str, Any] = {
            "blocked": False,
            "mode": "FULL",
            "anticheat": "",
            "reason": "clear",
            "foreground_process": "",
            "proxy_dll_warnings": [],
        }
        self.last_arbiter_state: Dict[str, Any] = {
            "offload_tts": False,
            "offload_stt": False,
            "unload_asr": False,
            "unload_webcam": False,
            "free_vram_gb": None,
            "free_ram_gb": None,
            "gpu_util_pct": None,
            "reason": "local_ok",
        }

        # Editable runtime settings
        self.settings: Dict[str, Any] = {
            "company_mode": False,
            "double_shield_18_plus": True,
            "allow_intimacy_18_plus": False,
            "style_mode": StyleMode.META.value,
            "anti_spoiler": True,
            "force_gpu_offload": False,
            "force_ram_offload": False,
            "non_military_style": True,
        }
        self._load_settings()

    def _load_settings(self) -> None:
        if self.settings_path is None or not self.settings_path.is_file():
            return
        try:
            data = json.loads(self.settings_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self.settings.update(data)
                self.mod_shield.double_shield_enabled = bool(self.settings.get("double_shield_18_plus", True))
                self.mod_shield.allow_intimacy_18_plus = bool(self.settings.get("allow_intimacy_18_plus", False))
        except Exception as exc:
            logger.debug("Failed to load gaming settings: %s", exc)

    def update_settings(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        for k in (
            "company_mode",
            "double_shield_18_plus",
            "allow_intimacy_18_plus",
            "style_mode",
            "anti_spoiler",
            "force_gpu_offload",
            "force_ram_offload",
            "non_military_style",
        ):
            if k in patch and patch[k] is not None:
                self.settings[k] = patch[k]

        self.mod_shield.double_shield_enabled = bool(self.settings.get("double_shield_18_plus", True))
        self.mod_shield.allow_intimacy_18_plus = bool(self.settings.get("allow_intimacy_18_plus", False))

        if self.active_session is not None:
            if "company_mode" in patch and patch["company_mode"] is not None:
                self.active_session.company_mode = bool(patch["company_mode"])
            if "style_mode" in patch and patch["style_mode"] is not None:
                self.active_session.style_mode = str(patch["style_mode"])
                self.emptydesk_style_mode = self.active_session.style_mode
            if "anti_spoiler" in patch and patch["anti_spoiler"] is not None:
                self.active_session.anti_spoiler = bool(patch["anti_spoiler"])

        if self.settings_path is not None:
            try:
                self.settings_path.parent.mkdir(parents=True, exist_ok=True)
                self.settings_path.write_text(
                    json.dumps(self.settings, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            except Exception as exc:
                logger.warning("Failed to persist gaming settings: %s", exc)
        return dict(self.settings)

    def _snapshot_session(self, sess: Optional[ActiveGameSession], *, duration_seconds: Optional[float] = None) -> Dict[str, Any]:
        if sess is None:
            return dict(self._last_session_snapshot) if self._last_session_snapshot else {}
        now = float(self._now_mono())
        dur = float(duration_seconds) if duration_seconds is not None else max(0.0, now - sess.started_mono)
        snap = {
            "game_id": sess.game_id,
            "title": sess.title,
            "player_name": sess.player_name,
            "style_mode": sess.style_mode,
            "company_mode": bool(sess.company_mode),
            "anti_spoiler": bool(sess.anti_spoiler),
            "duration_seconds": round(dur, 1),
            "events_total": int(sess.events_total),
            "recent_failures": int(sess.recent_failures),
            "tilted": bool(sess.tilted),
            "highlights": [str(h).strip() for h in (sess.highlights or [])[-8:] if str(h).strip()],
        }
        self._last_session_snapshot = snap
        return snap

    @classmethod
    def _normalize_afterglow_exp(cls, raw_exp: Any, default_code: str = "1hua") -> str:
        text = str(raw_exp or "").strip().lower()
        if text.startswith("monika "):
            text = text.split(" ", 1)[1].strip()
        code = text if text in cls._ALLOWED_AFTERGLOW_EXPRESSIONS else default_code
        return f"monika {code}"

    @staticmethod
    def _clean_afterglow_text(text: Any, max_len: int = 180) -> str:
        clean = NonMilitaryStyleChecker.humanize(str(text or "").strip())
        clean = re.sub(r"\*[^*]{1,80}\*", "", clean)
        clean = re.sub(r"\s+", " ", clean).strip(" \"'«»")
        if len(clean) > max_len:
            clean = clean[: max_len - 1].rstrip(" ,.;:-") + "…"
        return clean

    def _fallback_afterglow_lines(self, snap: Dict[str, Any], reason: str = "player_recall") -> List[Dict[str, str]]:
        title = str(snap.get("title") or self.emptydesk_game_title or "игру").strip()
        highlights = [self._clean_afterglow_text(h, 90) for h in (snap.get("highlights") or []) if str(h).strip()]
        dur_s = float(snap.get("duration_seconds") or 0.0)
        tilted = bool(snap.get("tilted") or int(snap.get("recent_failures") or 0) >= 3)
        if reason in ("crash_timeout_60s", "heartbeat_timeout_60s"):
            return [{
                "text": self._clean_afterglow_text(
                    f"Ой, похоже, «{title}» неожиданно закрылась — я сразу вернулась к тебе. Всё хорошо?"
                ),
                "expression": "monika 1eka",
            }]
        lines: List[Dict[str, str]] = []
        if tilted:
            lines.append({
                "text": self._clean_afterglow_text(
                    f"Уф, в «{title}» сегодня было непросто — давай немного переведём дух вместе."
                ),
                "expression": "monika 1eka",
            })
        elif dur_s >= 600.0:
            mins = max(1, int(round(dur_s / 60.0)))
            lines.append({
                "text": self._clean_afterglow_text(
                    f"Хорошо мы посидели в «{title}» — целых {mins} минут пролетели незаметно!"
                ),
                "expression": "monika 1hua",
            })
        else:
            lines.append({
                "text": self._clean_afterglow_text(
                    f"С возвращением за стол из «{title}»! Мне было приятно побыть рядом."
                ),
                "expression": "monika 1hua",
            })
        if highlights:
            sample = "; ".join(highlights[-2:])
            lines.append({
                "text": self._clean_afterglow_text(f"Особенно запомнилось: {sample}."),
                "expression": "monika 1eua",
            })
        return lines[:3]

    def _parse_afterglow_json(self, raw_text: str, default_code: str = "1hua") -> List[Dict[str, str]]:
        txt = str(raw_text or "").strip()
        if not txt:
            return []
        txt = re.sub(r"^```(?:json)?\s*", "", txt, flags=re.I)
        txt = re.sub(r"\s*```$", "", txt).strip()
        m = re.search(r"\[.*\]", txt, flags=re.S)
        payload_str = m.group(0) if m else txt
        try:
            parsed = json.loads(payload_str)
        except Exception:
            return []
        if not isinstance(parsed, list):
            return []
        out: List[Dict[str, str]] = []
        for item in parsed[:3]:
            if isinstance(item, dict):
                t = self._clean_afterglow_text(item.get("text"))
                exp = self._normalize_afterglow_exp(item.get("expression"), default_code=default_code)
            elif isinstance(item, str):
                t = self._clean_afterglow_text(item)
                exp = self._normalize_afterglow_exp(default_code, default_code=default_code)
            else:
                continue
            if t:
                out.append({"text": t, "expression": exp})
        return out

    async def generate_afterglow_lines(
        self,
        *,
        reason: str = "player_recall",
        snap: Optional[Dict[str, Any]] = None,
        timeout_s: float = 7.0,
    ) -> List[Dict[str, str]]:
        eff_snap = snap if snap is not None else self._snapshot_session(self.active_session)
        title = str(eff_snap.get("title") or self.emptydesk_game_title or "игру").strip()
        highlights = [self._clean_afterglow_text(h, 120) for h in (eff_snap.get("highlights") or []) if str(h).strip()]
        dur_s = float(eff_snap.get("duration_seconds") or 0.0)
        tilted = bool(eff_snap.get("tilted"))
        style_mode = str(eff_snap.get("style_mode") or "meta")
        company_mode = bool(eff_snap.get("company_mode"))
        anti_spoiler = bool(eff_snap.get("anti_spoiler", True))
        default_exp = "1eka" if (tilted or reason in ("crash_timeout_60s", "heartbeat_timeout_60s")) else "1hua"
        fallback = self._fallback_afterglow_lines(eff_snap, reason=reason)

        if self.llm_client is None or (not highlights and dur_s < 120.0 and not tilted):
            lines = fallback
        else:
            hl_block = "\n".join(f"- {h}" for h in highlights[-6:]) if highlights else "- (конкретные события не зафиксированы)"
            mins = max(0, int(round(dur_s / 60.0)))
            guards = []
            if company_mode:
                guards.append("Рядом могут быть друзья: без личных тайн и без 18+.")
            if anti_spoiler:
                guards.append("Не спойлери сюжет и концовки.")
            if style_mode == "lore":
                guards.append("Сохраняй лёгкое погружение в атмосферу игры.")
            else:
                guards.append("Говори как тёплая мета-Моника за своим столом в MAS.")
            sys_prompt = (
                "Ты Моника из Monika After Story. Вы с игроком только что вернулись в Spaceroom из игры.\n"
                "Ответь СТРОГО JSON-массивом из 1–3 коротких реплик:\n"
                '[{"text": "...", "expression": "1hua"}]\n'
                "Правила:\n"
                "- Каждая реплика <= 180 символов, живой русский язык, БЕЗ *звёздочек* и БЕЗ армейского жаргона.\n"
                "- Опирайся только на переданные факты, не выдумывай несуществующие события.\n"
                "- Допустимые expression: 1hua, 1eua, 1eka, 1hub, 1esa, 1sub, 1wud.\n"
                + "\n".join(f"- {g}" for g in guards)
            )
            user_prompt = (
                f"Игра: {title}\n"
                f"Длительность: {mins} мин\n"
                f"Причина возврата: {reason}\n"
                f"Игрок устал/тильтовал: {'да' if tilted else 'нет'}\n"
                f"События за сессию:\n{hl_block}"
            )
            messages = [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": user_prompt},
            ]
            lines = []
            try:
                if hasattr(self.llm_client, "generate"):
                    raw_res = await asyncio.wait_for(
                        self.llm_client.generate(
                            messages=messages,
                            temperature=0.75,
                            max_tokens=260,
                            channel="gaming_afterglow",
                            raise_on_error=True,
                        ),
                        timeout=timeout_s,
                    )
                elif hasattr(self.llm_client, "chat"):
                    raw_res = await asyncio.wait_for(
                        self.llm_client.chat(
                            messages=messages,
                            tools=[],
                            temperature=0.75,
                            max_tokens=260,
                            channel="gaming_afterglow",
                        ),
                        timeout=timeout_s,
                    )
                else:
                    raw_res = None
                if isinstance(raw_res, dict):
                    raw_txt = str(
                        raw_res.get("content")
                        or ((raw_res.get("choices") or [{}])[0].get("message") or {}).get("content")
                        or ""
                    )
                else:
                    raw_txt = str(raw_res or "")
                lines = self._parse_afterglow_json(raw_txt, default_code=default_exp)
            except Exception as exc:
                logger.warning("Afterglow LLM generation failed, using fallback: %s", exc)
                lines = []
            if not lines:
                lines = fallback

        self.last_afterglow_lines = lines
        if lines:
            self.last_afterglow_hint = lines[0]["text"]
            me = self.mood_engine
            if me is not None and hasattr(me, "_caring_note"):
                try:
                    me._caring_note = self.last_afterglow_hint
                except Exception:
                    pass
        return lines

    def _inject_afterglow(self, title: str, reason: str = "returned") -> str:
        snap = self._snapshot_session(self.active_session)
        snap.setdefault("title", title)
        lines = self._fallback_afterglow_lines(snap, reason=reason)
        self.last_afterglow_lines = lines
        hint = lines[0]["text"] if lines else f"Мы только что вернулись из «{title}» — тёплое послевкусие совместного приключения."
        self.last_afterglow_hint = hint
        me = self.mood_engine
        if me is not None:
            try:
                if hasattr(me, "valence"):
                    me.valence = min(1.0, float(getattr(me, "valence", 0.5)) + 0.08)
                if hasattr(me, "affection_warmth"):
                    me.affection_warmth = min(1.0, float(getattr(me, "affection_warmth", 0.75)) + 0.06)
                if hasattr(me, "_caring_note"):
                    me._caring_note = hint
                if hasattr(me, "_save_state"):
                    me._save_state()
            except Exception:
                pass
        return hint

    def _enter_emptydesk(self, sess: ActiveGameSession) -> None:
        if sess.mode == GameMode.EMBODIED.value and not sess.anti_cheat_blocked:
            self.emptydesk_active = True
            self.emptydesk_game_id = sess.game_id
            self.emptydesk_game_title = sess.title
            self.emptydesk_style_mode = sess.style_mode
            self.emptydesk_note = f"Ушла с {sess.player_name} в {sess.title}"
            self.emptydesk_recall_requested = False
            self.emptydesk_auto_returned = False

    def _leave_emptydesk(self, *, reason: str = "session_end", auto_returned: bool = False) -> Optional[str]:
        if not self.emptydesk_active:
            return None
        title = self.emptydesk_game_title or "игру"
        self.emptydesk_active = False
        self.emptydesk_auto_returned = auto_returned
        return self._inject_afterglow(title, reason=reason)

    async def start_session(
        self,
        *,
        game_id: str,
        title: str = "",
        process_name: str = "",
        mode: Optional[str] = None,
        style_mode: Optional[str] = None,
        company_mode: Optional[bool] = None,
        anti_cheat_blocked: bool = False,
        anti_cheat_name: str = "",
        player_name: str = "Игрок",
        telemetry_source: str = "observer",
    ) -> Dict[str, Any]:
        now = float(self._now_mono())
        prof = None
        if self.observer_manager is not None:
            prof = self.observer_manager.resolve_or_create_profile(
                game_id=game_id,
                process_name=process_name,
                title=title,
            )

        eff_mode = str(mode or (prof.mode if prof else GameMode.OBSERVER.value)).strip().lower()
        if anti_cheat_blocked:
            eff_mode = GameMode.READONLY.value

        eff_style = str(style_mode or self.settings.get("style_mode") or (prof.style_mode if prof else "meta")).strip().lower()
        eff_company = bool(self.settings.get("company_mode", False) if company_mode is None else company_mode)
        eff_title = (title or (prof.display_name if prof else game_id) or game_id).strip()

        sess = ActiveGameSession(
            session_id=f"gs_{uuid.uuid4().hex[:12]}",
            game_id=prof.game_id if prof else game_id.strip().lower(),
            title=eff_title,
            process_name=process_name.strip().lower(),
            mode=eff_mode,
            style_mode=eff_style,
            company_mode=eff_company,
            anti_cheat_blocked=bool(anti_cheat_blocked),
            anti_cheat_name=str(anti_cheat_name or ""),
            anti_spoiler=bool(self.settings.get("anti_spoiler", prof.anti_spoiler if prof else True)),
            completed_by_player=bool(prof.completed_by_player if prof else False),
            player_name=player_name or "Игрок",
            started_mono=now,
            last_heartbeat_mono=now,
            last_heartbeat_ts=time.time(),
            telemetry_source=telemetry_source,
        )
        self.active_session = sess
        self.last_heartbeat_ts = sess.last_heartbeat_ts
        self.last_anticheat_state = {
            "blocked": bool(anti_cheat_blocked),
            "mode": "READONLY" if anti_cheat_blocked else ("FULL" if eff_mode == "embodied" else "OBSERVER"),
            "anticheat": str(anti_cheat_name or ""),
            "reason": "anticheat_active" if anti_cheat_blocked else "clear",
            "foreground_process": sess.process_name,
        }
        self._enter_emptydesk(sess)

        if self.adventure_log is not None and not anti_cheat_blocked:
            await self.adventure_log.trigger_awakening_on_transfer(
                game_id=sess.game_id,
                mode=sess.mode,
                title=sess.title,
            )

        return {
            "session_id": sess.session_id,
            "game_id": sess.game_id,
            "title": sess.title,
            "mode": sess.mode,
            "style_mode": sess.style_mode,
            "company_mode": sess.company_mode,
            "anti_cheat_blocked": sess.anti_cheat_blocked,
            "emptydesk_active": self.emptydesk_active,
            "emptydesk_note": self.emptydesk_note,
        }

    def heartbeat(
        self,
        *,
        session_id: Optional[str] = None,
        anti_cheat_blocked: Optional[bool] = None,
        anti_cheat_name: Optional[str] = None,
        foreground_process: Optional[str] = None,
        in_cutscene: Optional[bool] = None,
    ) -> Dict[str, Any]:
        now = float(self._now_mono())
        sess = self.active_session
        if sess is None or (session_id and sess.session_id != session_id):
            return {"ok": False, "reason": "no_active_session"}

        sess.last_heartbeat_mono = now
        sess.last_heartbeat_ts = time.time()
        self.last_heartbeat_ts = sess.last_heartbeat_ts
        if in_cutscene is not None:
            sess.in_cutscene = bool(in_cutscene)
        if anti_cheat_blocked is not None:
            sess.anti_cheat_blocked = bool(anti_cheat_blocked)
            if anti_cheat_name is not None:
                sess.anti_cheat_name = str(anti_cheat_name)
            if sess.anti_cheat_blocked:
                sess.mode = GameMode.READONLY.value
                self.action_guard.interrupt(reason="anti_cheat_shield")
                self._leave_emptydesk(reason="anti_cheat_shield")
            self.last_anticheat_state = {
                "blocked": sess.anti_cheat_blocked,
                "mode": "READONLY" if sess.anti_cheat_blocked else ("FULL" if sess.mode == "embodied" else "OBSERVER"),
                "anticheat": sess.anti_cheat_name,
                "reason": "anticheat_active" if sess.anti_cheat_blocked else "clear",
                "foreground_process": foreground_process or sess.process_name,
            }

        deadlock = self.action_guard.check_deadlock(now_mono=now)
        return {
            "ok": True,
            "session_id": sess.session_id,
            "mode": sess.mode,
            "anti_cheat_blocked": sess.anti_cheat_blocked,
            "emptydesk_active": self.emptydesk_active,
            "deadlock_interrupted": deadlock,
        }

    def check_emptydesk_timeout(self) -> Dict[str, Any]:
        """Auto-return Monika to Spaceroom if heartbeat is lost > 60 seconds (e.g. game crash)."""
        now = float(self._now_mono())
        if self.emptydesk_active and self.active_session is not None:
            elapsed = now - self.active_session.last_heartbeat_mono
            if elapsed > self.emptydesk_timeout_seconds:
                afterglow = self._leave_emptydesk(reason="heartbeat_timeout_60s", auto_returned=True)
                self.active_session.mode = GameMode.OBSERVER.value
                return {
                    "emptydesk_active": False,
                    "auto_returned": True,
                    "elapsed_since_heartbeat": round(elapsed, 2),
                    "afterglow_hint": afterglow,
                }
        return {
            "emptydesk_active": self.emptydesk_active,
            "auto_returned": self.emptydesk_auto_returned,
        }

    def get_mas_status(self) -> Dict[str, Any]:
        self.check_emptydesk_timeout()
        sess = self.active_session
        return {
            "emptydesk_active": self.emptydesk_active,
            "game_id": self.emptydesk_game_id or (sess.game_id if sess else ""),
            "game_title": self.emptydesk_game_title or (sess.title if sess else ""),
            "mode": sess.mode if sess else "idle",
            "note_text": self.emptydesk_note,
            "style_mode": self.emptydesk_style_mode,
            "last_heartbeat_ts": sess.last_heartbeat_ts if sess else self.last_heartbeat_ts,
            "last_heartbeat_age_s": round(max(0.0, float(self._now_mono()) - sess.last_heartbeat_mono), 2) if sess else None,
            "auto_return_timeout_s": self.emptydesk_timeout_seconds,
            "auto_returned": self.emptydesk_auto_returned,
            "recall_requested": self.emptydesk_recall_requested,
            "afterglow_hint": self.last_afterglow_hint,
            "afterglow_lines": list(self.last_afterglow_lines),
        }

    def recall_to_spaceroom(self, reason: str = "player_recall") -> Dict[str, Any]:
        """Player pressed 'Позвать обратно' in MAS (sync fallback)."""
        self.emptydesk_recall_requested = True
        self._snapshot_session(self.active_session)
        afterglow = self._leave_emptydesk(reason=reason, auto_returned=False)
        if not afterglow and self.active_session:
            afterglow = self._inject_afterglow(self.active_session.title, reason=reason)
        self.action_guard.interrupt(reason=reason)
        return {
            "ok": True,
            "emptydesk_active": False,
            "recall_requested": True,
            "afterglow_hint": afterglow or self.last_afterglow_hint,
            "afterglow_lines": list(self.last_afterglow_lines),
        }

    async def recall_to_spaceroom_async(self, reason: str = "player_recall") -> Dict[str, Any]:
        """Player pressed 'Позвать обратно' in MAS — generates 1-3 contextual afterglow lines."""
        self.emptydesk_recall_requested = True
        snap = self._snapshot_session(self.active_session)
        afterglow = self._leave_emptydesk(reason=reason, auto_returned=False)
        if not afterglow and self.active_session:
            afterglow = self._inject_afterglow(self.active_session.title, reason=reason)
        self.action_guard.interrupt(reason=reason)
        lines = await self.generate_afterglow_lines(reason=reason, snap=snap)
        return {
            "ok": True,
            "emptydesk_active": False,
            "recall_requested": True,
            "afterglow_hint": self.last_afterglow_hint or afterglow,
            "afterglow_lines": lines,
        }

    async def end_session(
        self,
        *,
        session_id: Optional[str] = None,
        reason: str = "normal_exit",
        duration_seconds: Optional[float] = None,
        summary_hint: str = "",
        photo_b64: Optional[str] = None,
    ) -> Dict[str, Any]:
        now = float(self._now_mono())
        sess = self.active_session
        if sess is None:
            return {"ok": True, "persisted": False, "reason": "no_active_session"}

        dur = float(duration_seconds) if duration_seconds is not None else max(0.0, now - sess.started_mono)
        snap = self._snapshot_session(sess, duration_seconds=dur)
        afterglow = self._leave_emptydesk(reason=reason)
        if afterglow is not None:
            await self.generate_afterglow_lines(reason=reason, snap=snap)
            afterglow = self.last_afterglow_hint
        self.action_guard.interrupt(reason=reason)
        if self.observer_manager is not None:
            self.observer_manager.reset_session(sess.session_id)

        photo_id: Optional[str] = None
        if photo_b64 and self.adventure_log is not None:
            p_res = await self.adventure_log.save_photo_moment(
                game_id=sess.game_id,
                title=sess.title,
                caption=summary_hint or f"Финал сессии в {sess.title}",
                image_b64=photo_b64,
            )
            if p_res.get("saved"):
                photo_id = p_res.get("id")

        adv_res = {"persisted": False, "reason": "no_adventure_log"}
        if self.adventure_log is not None:
            adv_res = await self.adventure_log.record_session_end(
                session_id=sess.session_id,
                game_id=sess.game_id,
                title=sess.title,
                mode=sess.mode,
                duration_seconds=dur,
                result=reason,
                highlights=sess.highlights,
                summary_text=summary_hint,
                company_mode=sess.company_mode,
                preferred_style=sess.style_mode,
                photo_id=photo_id,
            )

        self.active_session = None
        return {
            "ok": True,
            "session_id": sess.session_id,
            "duration_seconds": round(dur, 2),
            "afterglow_hint": afterglow,
            "afterglow_lines": list(self.last_afterglow_lines),
            "adventure_log": adv_res,
        }

    def ingest_event(
        self,
        *,
        session_id: Optional[str] = None,
        game_id: str = "generic_steam",
        event_type: str = "combat",
        priority: str = EventPriority.NOTABLE.value,
        text: str = "",
        enemy_name: Optional[str] = None,
        action_request: Optional[Dict[str, Any]] = None,
        is_mod_18_plus: bool = False,
        mod_tag: str = "",
        player_failures: int = 0,
        event_ts_mono: Optional[float] = None,
    ) -> Dict[str, Any]:
        now = float(self._now_mono())
        sess = self.active_session
        prio = str(priority or EventPriority.NOTABLE.value).strip().lower()
        company_mode = bool(sess.company_mode if sess else self.settings.get("company_mode", False))
        anti_cheat = bool(sess.anti_cheat_blocked if sess else False)

        if anti_cheat:
            return {
                "accepted": False,
                "decision": "suppressed_anticheat",
                "suppressed_reason": "anti_cheat_guard_active",
                "callout_text": None,
            }

        # Instant !stop / !стой interrupt
        clean_text = str(text or "").strip()
        if clean_text.lower() in ("!стой", "!stop", "стой!", "stop!"):
            interrupt_res = self.action_guard.interrupt(reason="player_stop_command")
            return {
                "accepted": True,
                "decision": "interrupted",
                "interrupt": interrupt_res,
                "callout_text": "Всё, замерла! Стою на месте.",
            }

        # Cutscene guard suppresses ambient and low-priority noise
        if sess is not None and sess.in_cutscene and prio != EventPriority.CRITICAL.value:
            return {
                "accepted": False,
                "decision": "suppressed_cutscene",
                "suppressed_reason": "cutscene_guard",
                "callout_text": None,
            }

        # Tilt detection
        if player_failures > 0 and sess is not None:
            sess.recent_failures = max(sess.recent_failures, int(player_failures))
        tilted = AntiTiltGuard.detect_tilt(clean_text, recent_failures=(sess.recent_failures if sess else player_failures))
        if sess is not None and tilted:
            sess.tilted = True

        # 18+ mod double shield evaluation
        mod_eval = self.mod_shield.evaluate(
            text=clean_text,
            mod_tag=mod_tag,
            is_mod_18_plus=is_mod_18_plus,
            company_mode=company_mode,
        )
        if mod_eval["monika_excluded"] and mod_eval["safe_reaction"]:
            safe_msg = mod_eval["safe_reaction"]
            if company_mode:
                safe_msg = ModSafetyShield.sanitize_for_company_mode(safe_msg)
            return {
                "accepted": True,
                "decision": "mod_shield_handled",
                "mod_shield": mod_eval,
                "callout_text": safe_msg,
            }

        # Optional typed GameActionGuard validation
        action_res_dict = None
        if isinstance(action_request, dict) and action_request.get("action"):
            ares = self.action_guard.validate(
                GameActionRequest(
                    action=str(action_request["action"]),
                    params=action_request.get("params") or {},
                    issued_by=str(action_request.get("issued_by") or "monika"),
                    timeout_seconds=float(action_request.get("timeout_seconds") or 20.0),
                ),
                company_mode=company_mode,
                anti_cheat_blocked=anti_cheat,
            )
            action_res_dict = {
                "accepted": ares.accepted,
                "action": ares.action,
                "reason": ares.reason,
                "timeout_seconds": ares.timeout_seconds,
            }
            if not ares.accepted:
                return {
                    "accepted": False,
                    "decision": "action_rejected",
                    "action_result": action_res_dict,
                    "suppressed_reason": ares.reason,
                    "callout_text": None,
                }

        # 3-tier Event Filter cooldowns
        if sess is not None:
            sess.events_total += 1
            if prio == EventPriority.NOTABLE.value:
                if sess.last_notable_mono and (now - sess.last_notable_mono) < self.notable_cooldown_seconds:
                    return {
                        "accepted": False,
                        "decision": "cooldown_notable",
                        "suppressed_reason": "notable_cooldown",
                        "callout_text": None,
                    }
                sess.last_notable_mono = now
            elif prio == EventPriority.AMBIENT.value:
                if sess.last_ambient_mono and (now - sess.last_ambient_mono) < self.ambient_cooldown_seconds:
                    return {
                        "accepted": False,
                        "decision": "cooldown_ambient",
                        "suppressed_reason": "ambient_cooldown",
                        "callout_text": None,
                    }
                sess.last_ambient_mono = now

        # Critical / instant callout resolution (< 50 ms)
        callout = None
        if self.callout_pool is not None and prio == EventPriority.CRITICAL.value:
            cat = "tilt_support" if tilted else ("danger" if event_type in ("combat", "danger", "rocket", "tank") else event_type)
            callout = self.callout_pool.pick_instant_callout(
                category=cat,
                enemy_name=enemy_name,
                event_ts_mono=event_ts_mono,
            )
            if callout is None and event_ts_mono is not None:
                return {
                    "accepted": False,
                    "decision": "stale_event_cancelled",
                    "suppressed_reason": "freshness_12s_exceeded",
                    "callout_text": None,
                }

        callout_text = callout["text"] if callout else (NonMilitaryStyleChecker.humanize(clean_text) if clean_text else None)
        if callout_text:
            callout_text, _ = AntiTiltGuard.filter_reply(callout_text, tilted=tilted)
            if sess is not None:
                callout_text, _ = AntiSpoilerGuard.filter_reply(
                    callout_text,
                    anti_spoiler=sess.anti_spoiler,
                    completed_by_player=sess.completed_by_player,
                )
            if company_mode:
                callout_text = ModSafetyShield.sanitize_for_company_mode(callout_text)

        if sess is not None and prio in (EventPriority.CRITICAL.value, EventPriority.NOTABLE.value) and callout_text:
            if len(sess.highlights) < 12:
                sess.highlights.append(callout_text[:140])

        return {
            "accepted": True,
            "decision": "delivered",
            "priority": prio,
            "tilted": tilted,
            "action_result": action_res_dict,
            "callout": callout,
            "callout_text": callout_text,
            "clip_id": callout.get("clip_id") if callout else None,
            "latency_ms": callout.get("latency_ms", 0.0) if callout else 0.0,
        }

    def update_arbiter_state(self, state: Dict[str, Any]) -> Dict[str, Any]:
        self.last_arbiter_state = {
            "offload_tts": bool(state.get("offload_tts", False)),
            "offload_stt": bool(state.get("offload_stt", False)),
            "unload_asr": bool(state.get("unload_asr", False)),
            "unload_webcam": bool(state.get("unload_webcam", False)),
            "free_vram_gb": state.get("free_vram_gb"),
            "free_ram_gb": state.get("free_ram_gb"),
            "gpu_util_pct": state.get("gpu_util_pct"),
            "game_id": state.get("game_id"),
            "reason": str(state.get("reason") or "ok")[:160],
        }
        return dict(self.last_arbiter_state)

    def overview_snapshot(self) -> Dict[str, Any]:
        self.check_emptydesk_timeout()
        sess = self.active_session
        return {
            "available": True,
            "active_session": {
                "session_id": sess.session_id,
                "game_id": sess.game_id,
                "title": sess.title,
                "process_name": sess.process_name,
                "mode": sess.mode,
                "style_mode": sess.style_mode,
                "company_mode": sess.company_mode,
                "anti_cheat_blocked": sess.anti_cheat_blocked,
                "tilted": sess.tilted,
                "events_total": sess.events_total,
                "duration_seconds": round(max(0.0, float(self._now_mono()) - sess.started_mono), 1),
            } if sess else None,
            "mas_emptydesk": self.get_mas_status(),
            "anticheat_guard": dict(self.last_anticheat_state),
            "arbiter": dict(self.last_arbiter_state),
            "settings": dict(self.settings),
            "profiles": self.observer_manager.list_profiles() if self.observer_manager else [],
            "callouts_count": len(self.callout_pool.list_callouts()) if self.callout_pool else 0,
            "proxy_dll_warning": (
                "Важно: прокси-DLL загрузчики (BepInEx / UE4SS / ScriptHook) инжектятся ДО проверки античита — "
                "полностью удаляйте их из папки игры перед запуском любых онлайн-матчей."
            ),
        }
