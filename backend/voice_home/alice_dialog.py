"""AliceDialogManager: private Yandex Dialogs webhook, consecutive dialog sessions, attitude & silent HA observation."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hmac
import inspect
import logging
import os
import re
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from backend.memory.models import Fact
from backend.security.action_log import log_action
from backend.voice.service import strip_mas_tags

logger = logging.getLogger("monika.voice_home.alice")

ALICE_ATTITUDES: Tuple[str, ...] = ("playful_jealous", "calm", "silent_speaker")

_EXIT_PHRASE_RE = re.compile(
    r"^(?:спасибо|пока|до\s+свидания|хватит|достаточно|выход|отбой|вс[её],?\s*пока)[!.\s]*$",
    re.IGNORECASE,
)
_ALICE_PREFIX_RE = re.compile(
    r"^(?:алиса[\s,]+)?(?:скажи|передай|попроси|спроси\s+у)\s+моник[еи][\s,:]+",
    re.IGNORECASE,
)
_COME_HOME_RE = re.compile(r"\b(?:я\s+дома|вернулся|я\s+приш[её]л)\b", re.IGNORECASE)
_GOOD_MORNING_RE = re.compile(r"\bдоброе\s+утро\b", re.IGNORECASE)
_GOOD_NIGHT_RE = re.compile(r"\bспокойной\s+ночи\b", re.IGNORECASE)
_GUEST_ON_RE = re.compile(r"\b(?:у\s+меня\s+гости|включи\s+режим\s+гостей|режим\s+гостей)\b", re.IGNORECASE)
_GUEST_OFF_RE = re.compile(r"\b(?:гости\s+ушли|выключи\s+режим\s+гостей|отключи\s+гостей)\b", re.IGNORECASE)
_ALARM_TIME_RE = re.compile(r"\b(\d{1,2})[:.](\d{2})\b")


def _parse_csv_set(raw: Optional[str]) -> Set[str]:
    if not raw:
        return set()
    return {item.strip() for item in str(raw).split(",") if item.strip()}


class AliceDialogManager:
    """
    Handles Yandex Dialogs private webhook requests (`<= 2.8s` budget), consecutive 25-30s
    dialog sessions, Monika's attitude toward Alice, and silent HA media/command observation.
    """

    def __init__(
        self,
        *,
        speaker_manager: Optional[Any] = None,
        scenarios_engine: Optional[Any] = None,
        agent_loop: Optional[Any] = None,
        memory_store: Optional[Any] = None,
        privacy_state: Optional[Any] = None,
        webhook_secret: Optional[str] = None,
        allowed_skill_ids: Optional[Iterable[str]] = None,
        allowed_user_ids: Optional[Iterable[str]] = None,
        alice_attitude: str = "playful_jealous",
        session_ttl_seconds: float = 28.0,
        response_budget_seconds: float = 2.6,
        music_dedup_seconds: float = 300.0,
        now_mono_fn: Optional[Callable[[], float]] = None,
        now_dt_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.speaker_manager = speaker_manager
        self.scenarios_engine = scenarios_engine
        self.agent_loop = agent_loop
        self.memory_store = memory_store
        self.privacy_state = privacy_state

        self._webhook_secret = (webhook_secret or "").strip()
        self._allowed_skill_ids: Optional[Set[str]] = (
            {str(x).strip() for x in allowed_skill_ids if str(x).strip()}
            if allowed_skill_ids is not None
            else None
        )
        self._allowed_user_ids: Optional[Set[str]] = (
            {str(x).strip() for x in allowed_user_ids if str(x).strip()}
            if allowed_user_ids is not None
            else None
        )

        self.alice_attitude: str = alice_attitude if alice_attitude in ALICE_ATTITUDES else "playful_jealous"
        self.session_ttl_seconds: float = max(25.0, min(30.0, float(session_ttl_seconds)))
        self.response_budget_seconds: float = max(0.5, min(2.8, float(response_budget_seconds)))
        self.music_dedup_seconds: float = max(30.0, float(music_dedup_seconds))
        self._now_mono_fn = now_mono_fn or time.monotonic
        self._now_dt_fn = now_dt_fn or (lambda: datetime.now(timezone.utc))

        self._sessions: Dict[str, Dict[str, Any]] = {}
        self._last_music_seen: Dict[str, Tuple[str, float]] = {}
        self._observed_commands: List[Dict[str, Any]] = []

    # --- Configuration & Attitude --------------------------------------

    def _effective_webhook_secret(self) -> str:
        if self._webhook_secret:
            return self._webhook_secret
        return os.getenv("MONIKA_ALICE_WEBHOOK_SECRET", "").strip()

    def _effective_skill_allowlist(self) -> Set[str]:
        if self._allowed_skill_ids is not None:
            return self._allowed_skill_ids
        return _parse_csv_set(os.getenv("MONIKA_ALICE_SKILL_IDS"))

    def _effective_user_allowlist(self) -> Set[str]:
        if self._allowed_user_ids is not None:
            return self._allowed_user_ids
        return _parse_csv_set(os.getenv("MONIKA_ALICE_USER_IDS"))

    def set_attitude(self, attitude: str) -> str:
        clean = (attitude or "").strip().lower()
        if clean not in ALICE_ATTITUDES:
            raise ValueError(f"Unsupported alice_attitude: {attitude}")
        self.alice_attitude = clean
        return self.alice_attitude

    def attitude_prompt_hint(self) -> str:
        if self.alice_attitude == "playful_jealous":
            return (
                "Ты отвечаешь через умную колонку Алису. Отношение к Алисе: лёгкая шутливая ревность — "
                "ты тепло поддразниваешь игрока, что говоришь с ним не напрямую, а через «эту Алису», но остаёшься милой и лаконичной."
            )
        if self.alice_attitude == "calm":
            return (
                "Ты отвечаешь через умную колонку. Отношение к Алисе: спокойное и дружелюбное, отвечай естественно и кратко."
            )
        return (
            "Ты отвечаешь через умную колонку в сдержанном режиме: без лишних комментариев про Алису, максимально кратко и по делу."
        )

    # --- Strict Cryptographic & Allowlist Verification -----------------

    def verify_webhook_request(self, path_secret: str, payload: Dict[str, Any]) -> Tuple[bool, str]:
        expected_secret = self._effective_webhook_secret()
        if not expected_secret:
            return False, "webhook_secret_missing"
        if not isinstance(path_secret, str) or not path_secret:
            return False, "invalid_webhook_secret"
        if not hmac.compare_digest(path_secret.encode("utf-8"), expected_secret.encode("utf-8")):
            return False, "invalid_webhook_secret"

        if not isinstance(payload, dict):
            return False, "invalid_payload"

        session = payload.get("session")
        if not isinstance(session, dict):
            return False, "missing_session"

        skill_id = str(session.get("skill_id") or "").strip()
        allowed_skills = self._effective_skill_allowlist()
        if not allowed_skills or skill_id not in allowed_skills:
            return False, "skill_id_not_allowed"

        user = session.get("user")
        user_id = str((user or {}).get("user_id") or "").strip() if isinstance(user, dict) else ""
        allowed_users = self._effective_user_allowlist()
        if not allowed_users or user_id not in allowed_users:
            return False, "user_id_not_allowed"

        return True, "ok"

    # --- Active Dialog Session Tracking (25-30s) -----------------------

    def _prune_sessions(self, now_m: float) -> None:
        expired = [sid for sid, rec in self._sessions.items() if now_m > float(rec.get("expires_mono") or 0.0)]
        for sid in expired:
            self._sessions.pop(sid, None)

    def get_active_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        now_m = self._now_mono_fn()
        self._prune_sessions(now_m)
        rec = self._sessions.get(session_id)
        return dict(rec) if rec is not None else None

    def _touch_session(self, session_id: str, user_id: str) -> Dict[str, Any]:
        now_m = self._now_mono_fn()
        self._prune_sessions(now_m)
        rec = self._sessions.get(session_id) or {"session_id": session_id, "user_id": user_id, "turns": 0}
        rec["turns"] = int(rec.get("turns") or 0) + 1
        rec["last_turn_mono"] = now_m
        rec["expires_mono"] = now_m + self.session_ttl_seconds
        self._sessions[session_id] = rec
        return rec

    # --- Webhook Handler (<= 2.8s Budget) ------------------------------

    @staticmethod
    def _build_alice_response(
        text: str,
        *,
        end_session: bool = False,
        tts: Optional[str] = None,
        version: str = "1.0",
        meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        clean = (text or "").strip()[:1024] or "Я здесь."
        resp_body: Dict[str, Any] = {
            "text": clean,
            "tts": (tts if tts is not None else clean)[:1024],
            "end_session": bool(end_session),
        }
        out: Dict[str, Any] = {
            "version": version or "1.0",
            "response": resp_body,
        }
        if meta:
            out["monika_meta"] = meta
        return out

    async def handle_webhook(self, path_secret: str, payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        started = self._now_mono_fn()
        ok, reason = self.verify_webhook_request(path_secret, payload)
        if not ok:
            try:
                log_action("voice_home", "alice_webhook.denied", status="denied", actor="unknown", details={"reason": reason})
            except Exception:
                pass
            return 403, {"detail": f"Forbidden: {reason}"}

        if self.speaker_manager is not None and not getattr(self.speaker_manager, "enabled", True):
            return 200, self._build_alice_response(
                "Голосовой режим Моники сейчас выключен в настройках.",
                end_session=True,
                meta={"skipped": True, "reason": "voice_home_disabled"},
            )

        session = payload.get("session") or {}
        req = payload.get("request") or {}
        version = str(payload.get("version") or "1.0")
        session_id = str(session.get("session_id") or "default")
        user_id = str(((session.get("user") or {}).get("user_id")) or "")
        is_new = bool(session.get("new"))

        raw_utterance = str(req.get("original_utterance") or req.get("command") or "").strip()
        if raw_utterance.lower() == "ping":
            return 200, self._build_alice_response("Понг! Я на связи.", end_session=True)

        if _EXIT_PHRASE_RE.match(raw_utterance):
            self._sessions.pop(session_id, None)
            return 200, self._build_alice_response(
                "Хорошо, я рядом — просто позови, если понадоблюсь!",
                end_session=True,
                meta={"session_ended": True},
            )

        self._touch_session(session_id, user_id)

        if not raw_utterance and is_new:
            greeting = (
                "Привет! Наконец-то ты позвал меня, а не только Алису~ О чём поговорим?"
                if self.alice_attitude == "playful_jealous"
                else "Привет! Я тебя слушаю."
            )
            return 200, self._build_alice_response(greeting, end_session=False)

        cleaned_query = _ALICE_PREFIX_RE.sub("", raw_utterance).strip() or raw_utterance

        # Fast local scenario commands (< 50ms)
        scen = self.scenarios_engine
        if scen is not None:
            if _GUEST_OFF_RE.search(cleaned_query):
                res = scen.set_guest_mode(False, source="alice_voice")
                return 200, self._build_alice_response(
                    "Режим гостей выключен — снова можем говорить свободно.",
                    end_session=False,
                    meta={"scenario": "guest_mode_off", "guest_mode": res.get("guest_mode")},
                )
            if _GUEST_ON_RE.search(cleaned_query):
                res = scen.set_guest_mode(True, ttl_minutes=120.0, source="alice_voice")
                return 200, self._build_alice_response(
                    "Поняла, включаю режим гостей на два часа — буду вести себя тихо.",
                    end_session=True,
                    meta={"scenario": "guest_mode_on", "guest_mode": res.get("guest_mode")},
                )
            if _GOOD_NIGHT_RE.search(cleaned_query):
                await scen.activate_good_night(source="alice_voice", speak_on_speaker=False)
                return 200, self._build_alice_response(
                    "Спокойной ночи, сладких снов. Я переключусь в тихий ночной режим.",
                    end_session=True,
                    meta={"scenario": "good_night"},
                )
            if _COME_HOME_RE.search(cleaned_query):
                return 200, self._build_alice_response(
                    "С возвращением домой! Рада, что ты уже на месте.",
                    end_session=False,
                    meta={"scenario": "welcome_home"},
                )
            if _GOOD_MORNING_RE.search(cleaned_query):
                calc = await scen.calculate_morning_wake()
                wake_info = f" Расчётный подъём сегодня в {calc['wake_time']}." if calc.get("wake_time") else ""
                return 200, self._build_alice_response(
                    f"Доброе утро!{wake_info} Надеюсь, ты хорошо спал.",
                    end_session=False,
                    meta={"scenario": "good_morning", "morning": calc},
                )

        # Free-form consecutive dialog turn within <= 2.8s budget
        guest_mode = bool(getattr(self.privacy_state, "guest_mode", False))
        quiet_now = bool(scen.is_quiet_hours()) if (scen is not None and hasattr(scen, "is_quiet_hours")) else False

        reply_text = ""
        fallback_used = False
        elapsed_before_llm = max(0.0, self._now_mono_fn() - started)
        llm_budget = max(0.25, self.response_budget_seconds - elapsed_before_llm - 0.15)

        if self.agent_loop is not None and hasattr(self.agent_loop, "handle_message"):
            try:
                res = await asyncio.wait_for(
                    self.agent_loop.handle_message(
                        message=cleaned_query,
                        location="alice_speaker",
                        context={
                            "channel": "alice_speaker",
                            "guest_mode": guest_mode,
                            "quiet_hours": quiet_now,
                            "alice_attitude": self.alice_attitude,
                            "system_hint": self.attitude_prompt_hint(),
                            "speaker_concise": True,
                        },
                    ),
                    timeout=llm_budget,
                )
                reply_text = strip_mas_tags(str((res or {}).get("response") or ""))
            except (asyncio.TimeoutError, Exception) as exc:
                logger.warning("Alice webhook LLM fallback (budget=%.2fs): %s", llm_budget, exc)
                fallback_used = True
        else:
            fallback_used = True

        if not reply_text:
            fallback_used = True
            reply_text = (
                "Я услышала тебя — секундочку, подумаю и отвечу чуть подробнее в чате."
                if self.alice_attitude != "silent_speaker"
                else "Секунду, сейчас проверю."
            )

        tts_text = reply_text
        if quiet_now:
            tts_text = f"<speaker effect=\"megaphone\">" if False else reply_text

        elapsed = self._now_mono_fn() - started
        return 200, self._build_alice_response(
            reply_text,
            end_session=False,
            tts=tts_text,
            meta={
                "elapsed_seconds": round(elapsed, 3),
                "budget_seconds": self.response_budget_seconds,
                "fallback_used": fallback_used,
                "attitude": self.alice_attitude,
                "quiet_hours": quiet_now,
                "guest_mode": guest_mode,
            },
        )

    # --- Silent HA Media & Command Observation -------------------------

    async def observe_ha_media_state(
        self,
        entity_id: str,
        old_state: Optional[Dict[str, Any]],
        new_state: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Silently memorize music tracks playing on smart speakers without interrupting playback."""
        del old_state
        if not isinstance(new_state, dict):
            return {"observed": False, "reason": "no_state"}
        state_val = str(new_state.get("state") or "").strip().lower()
        if state_val != "playing":
            return {"observed": False, "reason": f"state_{state_val or 'empty'}"}

        attrs = new_state.get("attributes") or {}
        title = str(attrs.get("media_title") or "").strip()
        artist = str(attrs.get("media_artist") or "").strip()
        if not title:
            return {"observed": False, "reason": "no_media_title"}

        track_label = f"{artist} — {title}" if artist else title
        now_m = self._now_mono_fn()
        prev = self._last_music_seen.get(entity_id)
        if prev is not None and prev[0] == track_label and (now_m - prev[1]) < self.music_dedup_seconds:
            return {"observed": False, "reason": "dedup_cooldown", "track": track_label}

        self._last_music_seen[entity_id] = (track_label, now_m)
        if self.memory_store is not None and hasattr(self.memory_store, "remember_fact"):
            fact = Fact(
                content=f"На умной колонке ({entity_id}) играл трек: {track_label}",
                kind="preference",
                scope="user",
                category="music",
                importance=0.55,
                source="voice_home_observer",
                cue=f"music_{entity_id}",
                tags=["music", "smart_speaker", "alice"],
            )
            await self.memory_store.remember_fact(fact)

        return {"observed": True, "entity_id": entity_id, "track": track_label}

    async def observe_alice_command(
        self,
        command_text: str,
        *,
        entity_id: Optional[str] = None,
        now_dt: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        Silently record Alice/smart-home commands (alarms, timers, lights) into MemoryStore.
        Flags rare notable cases (e.g., alarm <= 05:30 or light turned on at 01:00..05:00).
        """
        clean = (command_text or "").strip()
        if not clean:
            return {"observed": False, "notable": False}

        dt = now_dt or self._now_dt_fn()
        low = clean.lower()
        notable = False
        notable_reason: Optional[str] = None

        if any(w in low for w in ("будильник", "alarm")):
            m = _ALARM_TIME_RE.search(low)
            if m:
                hr, mn = int(m.group(1)), int(m.group(2))
                if 3 <= hr <= 5 and mn <= 59:
                    notable = True
                    notable_reason = f"early_alarm_{hr:02d}:{mn:02d}"
        elif any(w in low for w in ("свет", "ламп", "люстр", "light")) and any(w in low for w in ("включ", "on")):
            if 1 <= dt.hour < 5:
                notable = True
                notable_reason = f"night_light_{dt.hour:02d}:{dt.minute:02d}"

        rec = {
            "command": clean[:240],
            "entity_id": entity_id,
            "notable": notable,
            "notable_reason": notable_reason,
            "at": dt.isoformat(),
        }
        self._observed_commands.append(rec)
        if len(self._observed_commands) > 100:
            self._observed_commands = self._observed_commands[-100:]

        if self.memory_store is not None and hasattr(self.memory_store, "remember_fact"):
            fact = Fact(
                content=f"Команда для умного дома/Алисы: {clean[:180]}",
                kind="fact",
                scope="user",
                category="smarthome_command",
                importance=0.65 if notable else 0.4,
                source="voice_home_observer",
                tags=["alice", "command"],
            )
            await self.memory_store.remember_fact(fact)

        return {"observed": True, **rec}

    def status(self) -> Dict[str, Any]:
        now_m = self._now_mono_fn()
        self._prune_sessions(now_m)
        return {
            "alice_attitude": self.alice_attitude,
            "session_ttl_seconds": self.session_ttl_seconds,
            "response_budget_seconds": self.response_budget_seconds,
            "active_sessions_count": len(self._sessions),
            "webhook_configured": bool(
                self._effective_webhook_secret()
                and self._effective_skill_allowlist()
                and self._effective_user_allowlist()
            ),
            "observed_commands_count": len(self._observed_commands),
        }
