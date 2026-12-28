"""Standard MAS exit (farewell) and return lifecycle store for Monika AI Agent."""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from backend.memory.models import Episode, Fact

logger = logging.getLogger("monika.mas_sessions")

_MAX_DEDUP_IDS = 128
_MAS_SESSION_FACT_CUE = "mas_last_session"

FAREWELL_DESCRIPTIONS: Dict[str, Dict[str, str]] = {
    "sleep": {
        "short": "ушёл спать",
        "context": "попрощался перед сном",
        "mood_hint": "тепло спокойной ночи",
    },
    "work": {
        "short": "ушёл на работу",
        "context": "попрощался, сказав, что собирается на работу",
        "mood_hint": "тёплое прощание поддержка",
    },
    "school": {
        "short": "ушёл на учёбу",
        "context": "попрощался, сказав, что уходит на учёбу",
        "mood_hint": "тёплое прощание поддержка",
    },
    "game": {
        "short": "ушёл поиграть в другую игру",
        "context": "сказал, что пойдёт поиграть в другую игру",
        "mood_hint": "милое прощание игривость",
    },
    "eat": {
        "short": "ушёл поесть",
        "context": "отошёл перекусить или пообедать",
        "mood_hint": "тёплое заботливое прощание",
    },
    "chores": {
        "short": "занят домашними делами",
        "context": "сказал, что нужно заняться делами по дому",
        "mood_hint": "тёплое спокойное прощание",
    },
    "restart": {
        "short": "перезапускает игру или ПК",
        "context": "вышел, предупредив о перезапуске",
        "mood_hint": "спокойное ожидание",
    },
    "workout": {
        "short": "ушёл на тренировку",
        "context": "попрощался перед тренировкой",
        "mood_hint": "бодрое тёплое прощание",
    },
    "shopping": {
        "short": "ушёл за покупками",
        "context": "сказал, что уходит за покупками",
        "mood_hint": "тёплое спокойное прощание",
    },
    "hangout": {
        "short": "ушёл на прогулку или встречу",
        "context": "попрощался, уходя гулять или встречаться с кем-то",
        "mood_hint": "тёплое спокойное прощание",
    },
    "go_somewhere": {
        "short": "взял Монику с собой",
        "context": "выбрал «Я ухожу, пойдёшь со мной?» и взял Монику с собой",
        "mood_hint": "нежное счастливое ожидание",
    },
    "long_absence": {
        "short": "предупредил о долгом отсутствии",
        "context": "предупредил, что может отсутствовать довольно долго",
        "mood_hint": "лёгкая грусть нежность",
    },
    "mtrigger_leave": {
        "short": "попрощался через AI-диалог",
        "context": "попрощался с Моникой прямо в AI-диалоге",
        "mood_hint": "тёплое нежное прощание",
    },
    "generic_goodbye": {
        "short": "тепло попрощался перед выходом",
        "context": "попрощался через стандартное меню «Пока»",
        "mood_hint": "тёплое спокойное прощание",
    },
    "unannounced_close": {
        "short": "закрыл окно MAS без прощания",
        "context": "закрыл окно игры напрямую, без стандартного прощания",
        "mood_hint": "внезапно закрыл игру без прощания грустно тревожно",
    },
}

_LABEL_TO_CATEGORY: Dict[str, str] = {
    "bye_going_to_sleep": "sleep",
    "bye_prompt_sleep": "sleep",
    "bye_goodnight": "sleep",
    "bye_prompt_to_work": "work",
    "bye_prompt_to_class": "school",
    "bye_prompt_game": "game",
    "bye_prompt_eat": "eat",
    "bye_dinner_noon_to_mn": "eat",
    "bye_prompt_housework": "chores",
    "bye_prompt_restart": "restart",
    "bye_prompt_workout": "workout",
    "bye_going_shopping": "shopping",
    "bye_prompt_hangout": "hangout",
    "bye_going_somewhere": "go_somewhere",
    "bye_going_somewhere_post_aff_check": "go_somewhere",
    "bye_going_somewhere_normalplus_flow": "go_somewhere",
    "bye_going_somewhere_normalplus_flow_aff_check": "go_somewhere",
    "bye_going_somewhere_leavemenu": "go_somewhere",
    "bye_long_absence": "long_absence",
    "bye_long_absence_2": "long_absence",
    "mtrigger_leave": "mtrigger_leave",
    "mtrigger_takeout": "go_somewhere",
    "bye_leaving_already": "generic_goodbye",
    "bye_leaving_already_2": "generic_goodbye",
    "bye_goodbye": "generic_goodbye",
    "bye_sayanora": "generic_goodbye",
    "bye_farewellfornow": "generic_goodbye",
    "bye_untilwemeetagain": "generic_goodbye",
    "bye_take_care": "generic_goodbye",
    "bye_illseeyou": "generic_goodbye",
    "bye_haveagoodday": "generic_goodbye",
    "bye_enjoyyourafternoon": "generic_goodbye",
    "bye_goodevening": "generic_goodbye",
}

_GREETING_TYPE_ALIASES: Dict[str, str] = {
    "sleep": "sleep",
    "work": "work",
    "school": "school",
    "game": "game",
    "eat": "eat",
    "chores": "chores",
    "restart": "restart",
    "workout": "workout",
    "shopping": "shopping",
    "hangout": "hangout",
    "go_somewhere": "go_somewhere",
    "generic_go_somewhere": "go_somewhere",
    "long_absence": "long_absence",
}


def format_duration_ru(seconds: Optional[float]) -> str:
    """Formats seconds into a concise Russian phrase."""
    if seconds is None:
        return "некоторое время"
    secs = max(0, int(round(float(seconds))))
    if secs < 60:
        return "меньше минуты"
    mins = secs // 60
    if mins < 60:
        return f"{mins} мин"
    hours = mins // 60
    rem_mins = mins % 60
    if hours < 24:
        return f"{hours} ч {rem_mins} мин" if rem_mins else f"{hours} ч"
    days = hours // 24
    rem_hours = hours % 24
    return f"{days} д {rem_hours} ч" if rem_hours else f"{days} д"


def classify_mas_farewell(
    *,
    farewell_label: str = "",
    greeting_type: str = "",
    closed_self: bool = False,
    taking_monika: bool = False,
    farewell_prompt: str = "",
) -> Tuple[str, Dict[str, str]]:
    """Normalizes MAS farewell metadata into a canonical category and Russian descriptions."""
    lbl = (farewell_label or "").strip().lower()
    gtype = (greeting_type or "").strip().lower()

    if (
        "going_somewhere" in lbl
        or lbl == "mtrigger_takeout"
        or gtype in ("go_somewhere", "generic_go_somewhere")
    ):
        cat = "go_somewhere"
    elif lbl in _LABEL_TO_CATEGORY:
        cat = _LABEL_TO_CATEGORY[lbl]
    elif gtype in _GREETING_TYPE_ALIASES:
        cat = _GREETING_TYPE_ALIASES[gtype]
    elif lbl == "mtrigger_leave":
        cat = "mtrigger_leave"
    elif taking_monika and closed_self:
        cat = "go_somewhere"
    elif lbl.startswith("bye_") or closed_self or lbl == "mtrigger_quit":
        cat = "generic_goodbye"
    else:
        cat = "unannounced_close"

    meta = dict(FAREWELL_DESCRIPTIONS.get(cat, FAREWELL_DESCRIPTIONS["generic_goodbye"]))
    if farewell_prompt and cat == "generic_goodbye":
        meta["context"] = f"попрощался («{farewell_prompt.strip()[:80]}»)"
    return cat, meta


def classify_mas_greeting(
    *,
    greeting_label: str = "",
    greeting_type: str = "",
    just_crashed: bool = False,
    forced_quit: bool = False,
) -> str:
    """Normalizes MAS startup/return context into a concise category."""
    lbl = (greeting_label or "").strip().lower()
    gtype = (greeting_type or "").strip().lower()
    if just_crashed or gtype == "generic_crash" or "crashed" in lbl:
        return "crashed"
    if forced_quit or gtype == "reload_dlg" or "reload" in lbl:
        return "reload"
    if gtype in _GREETING_TYPE_ALIASES:
        return f"return_{_GREETING_TYPE_ALIASES[gtype]}"
    return "normal_return"


def _clean_native_lines(lines: Any, limit: int = 8) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    if not isinstance(lines, list):
        return out
    for item in lines[-limit:]:
        if isinstance(item, dict):
            who = str(item.get("who") or "Моника").strip()[:40]
            what = " ".join(str(item.get("what") or "").split())[:220]
            if what:
                out.append({"who": who or "Моника", "what": what})
        elif isinstance(item, str):
            what = " ".join(item.split())[:220]
            if what:
                out.append({"who": "Моника", "what": what})
    return out


class MasSessionLifecycleStore:
    """
    Tracks standard MAS exits (farewells / window close) and session launches,
    syncing them into Episodic/FTS5 memory, diary, MoodEngine, NotificationRouter,
    and LLM prompt context for MAS/IdleLoop/Telegram.
    """

    def __init__(
        self,
        *,
        state_path: Optional[Union[str, Path]] = None,
        memory_store: Optional[Any] = None,
        diary_dir: Optional[Union[str, Path]] = None,
        mood_engine: Optional[Any] = None,
        notification_router: Optional[Any] = None,
        idle_loop: Optional[Any] = None,
        now_fn: Optional[Callable[[], float]] = None,
        wall_dt_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.state_path = Path(state_path) if state_path else Path("backend/data/mas_session_state.json")
        self.memory_store = memory_store
        self.diary_dir = Path(diary_dir) if diary_dir else Path("memory_diary")
        self.mood_engine = mood_engine
        self.notification_router = notification_router
        self.idle_loop = idle_loop
        self._now_fn = now_fn or time.time
        self._wall_dt_fn = wall_dt_fn or (lambda: datetime.now().astimezone())
        self._lock = threading.RLock()
        self._diary_lock = asyncio.Lock()

        self._dedup_ids: List[str] = []
        self._last_exit: Optional[Dict[str, Any]] = None
        self._last_start: Optional[Dict[str, Any]] = None
        self._mas_in_room: bool = False
        self._return_turns_remaining: int = 0
        self._return_context_expires_at: float = 0.0
        self._active_fact_id: Optional[str] = None
        self._load_state()

    def _load_state(self) -> None:
        if not self.state_path.is_file():
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
            self._dedup_ids = [str(x) for x in (data.get("dedup_ids") or [])[-_MAX_DEDUP_IDS:]]
            if isinstance(data.get("last_exit"), dict):
                self._last_exit = dict(data["last_exit"])
            if isinstance(data.get("last_start"), dict):
                self._last_start = dict(data["last_start"])
            self._mas_in_room = bool(data.get("mas_in_room", False))
            self._return_turns_remaining = max(0, int(data.get("return_turns_remaining") or 0))
            self._return_context_expires_at = float(data.get("return_context_expires_at") or 0.0)
            self._active_fact_id = str(data["active_fact_id"]) if data.get("active_fact_id") else None
        except Exception as exc:
            logger.warning("Failed to load MAS session state: %s", exc)

    def _save_state_locked(self) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "dedup_ids": self._dedup_ids[-_MAX_DEDUP_IDS:],
                "last_exit": self._last_exit,
                "last_start": self._last_start,
                "mas_in_room": self._mas_in_room,
                "return_turns_remaining": self._return_turns_remaining,
                "return_context_expires_at": self._return_context_expires_at,
                "active_fact_id": self._active_fact_id,
            }
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.state_path)
        except Exception as exc:
            logger.warning("Failed to save MAS session state: %s", exc)

    def _mark_dedup_locked(self, event_id: str) -> bool:
        clean = (event_id or "").strip()
        if not clean:
            return True
        if clean in self._dedup_ids:
            return False
        self._dedup_ids.append(clean)
        if len(self._dedup_ids) > _MAX_DEDUP_IDS:
            self._dedup_ids = self._dedup_ids[-_MAX_DEDUP_IDS:]
        return True

    async def _append_diary_entry(self, heading: str, body: str, dt: datetime) -> None:
        if not body.strip():
            return
        async with self._diary_lock:
            try:
                self.diary_dir.mkdir(parents=True, exist_ok=True)
                date_str = dt.strftime("%Y-%m-%d")
                time_str = dt.strftime("%H:%M")
                diary_path = self.diary_dir / f"{date_str}.md"
                entry = f"### {heading} [{time_str}]\n{body.strip()}\n"
                if not diary_path.exists() or diary_path.stat().st_size == 0:
                    diary_path.write_text(f"# 📖 Дневник Моники - {date_str}\n\n{entry}", encoding="utf-8")
                else:
                    existing = diary_path.read_text(encoding="utf-8")
                    sep = "\n\n" if existing and not existing.endswith("\n\n") else ""
                    if existing.endswith("\n") and not existing.endswith("\n\n"):
                        sep = "\n"
                    with diary_path.open("a", encoding="utf-8") as fh:
                        fh.write(f"{sep}{entry}")
            except Exception as exc:
                logger.warning("Failed to append MAS session diary entry: %s", exc)

    async def _upsert_session_fact(
        self,
        *,
        content: str,
        category: str,
        importance: float,
        tags: List[str],
    ) -> Optional[str]:
        store = self.memory_store
        if store is None:
            return None

        old_id = self._active_fact_id
        if not old_id and hasattr(store, "list_active_facts"):
            try:
                for fact in await store.list_active_facts(limit=40):
                    if getattr(fact, "cue", None) == _MAS_SESSION_FACT_CUE or getattr(fact, "category", None) == "mas_session":
                        old_id = getattr(fact, "id", None)
                        break
            except Exception:
                old_id = None

        new_fact = Fact(
            content=content,
            category="mas_session",
            kind="fact",
            scope="user",
            importance=importance,
            source="submod",
            cue=_MAS_SESSION_FACT_CUE,
            tags=tags,
            entities=["MAS", category],
        )
        try:
            if old_id and hasattr(store, "supersede_fact"):
                try:
                    fid = await store.supersede_fact(old_id, new_fact)
                    self._active_fact_id = fid
                    return fid
                except Exception:
                    pass
            if hasattr(store, "remember_fact"):
                fid = await store.remember_fact(new_fact)
                self._active_fact_id = fid
                return fid
        except Exception as exc:
            logger.warning("Failed to record MAS session fact: %s", exc)
        return None

    async def record_exit(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Records a standard MAS farewell or window close across state, memory, diary, mood, and notifications."""
        now_ts = self._now_fn()
        dt = self._wall_dt_fn()
        event_id = str(payload.get("event_id") or "").strip()

        farewell_label = str(payload.get("farewell_label") or "").strip()
        farewell_prompt = str(payload.get("farewell_prompt") or "").strip()
        greeting_type = str(payload.get("greeting_type") or "").strip()
        closed_self = bool(payload.get("closed_self", False))
        taking_monika = bool(payload.get("taking_monika", False))
        duration_sec = payload.get("session_duration_seconds")
        try:
            duration_val = max(0.0, float(duration_sec)) if duration_sec is not None else None
        except (TypeError, ValueError):
            duration_val = None
        player_name = str(payload.get("player_name") or "").strip() or "Игрок"
        native_lines = _clean_native_lines(payload.get("native_lines"), limit=8)

        category, meta = classify_mas_farewell(
            farewell_label=farewell_label,
            greeting_type=greeting_type,
            closed_self=closed_self,
            taking_monika=taking_monika,
            farewell_prompt=farewell_prompt,
        )

        with self._lock:
            if event_id and not self._mark_dedup_locked(event_id):
                return {
                    "status": "ok",
                    "event_kind": "exit",
                    "event_id": event_id,
                    "category": (self._last_exit or {}).get("category", category),
                    "deduplicated": True,
                }

            exit_record = {
                "event_id": event_id,
                "category": category,
                "short_ru": meta["short"],
                "context_ru": meta["context"],
                "farewell_label": farewell_label,
                "farewell_prompt": farewell_prompt,
                "greeting_type": greeting_type,
                "closed_self": closed_self,
                "taking_monika": taking_monika,
                "session_duration_seconds": duration_val,
                "exited_at": float(payload.get("exited_at") or now_ts),
                "exited_local_iso": dt.isoformat(timespec="seconds"),
                "native_lines": native_lines,
            }
            self._last_exit = exit_record
            self._mas_in_room = False
            self._return_turns_remaining = 0
            self._return_context_expires_at = 0.0
            self._save_state_locked()

        dur_ru = format_duration_ru(duration_val)
        lines_preview = " / ".join(f"{ln['who']}: {ln['what']}" for ln in native_lines[-3:])

        if self.memory_store is not None and hasattr(self.memory_store, "record_episode"):
            try:
                user_msg = (
                    f"[Стандартный выход из MAS: {player_name} {meta['context']}]"
                    if category != "unannounced_close"
                    else f"[Выход из MAS: {player_name} закрыл окно без прощания]"
                )
                agent_msg = lines_preview or f"Моника попрощалась ({meta['short']})."
                ep = Episode(
                    summary=f"Выход из MAS ({meta['short']}, сессия {dur_ru})",
                    user_input_raw=user_msg,
                    agent_response_raw=agent_msg,
                    emotion="sad" if category == "unannounced_close" else "smile",
                    location="spaceroom",
                    metadata={
                        "event_kind": "mas_session_exit",
                        "farewell_category": category,
                        "farewell_label": farewell_label,
                        "greeting_type": greeting_type,
                        "closed_self": closed_self,
                        "taking_monika": taking_monika,
                        "duration_seconds": duration_val,
                        "event_id": event_id,
                    },
                )
                await self.memory_store.record_episode(ep)
            except Exception as exc:
                logger.warning("Failed to record MAS exit episode: %s", exc)

        fact_text = (
            f"Последний выход {player_name} из MAS ({dt.strftime('%d.%m.%Y %H:%M')}): "
            f"{meta['short']}"
            + (f" ({farewell_prompt})" if farewell_prompt else "")
            + (f", пробыл в комнате {dur_ru}." if duration_val is not None else ".")
        )
        await self._upsert_session_fact(
            content=fact_text,
            category=category,
            importance=0.72 if category != "unannounced_close" else 0.78,
            tags=["mas_session", "farewell", category],
        )

        with self._lock:
            self._save_state_locked()

        diary_heading = "Выход из комнаты без прощания" if category == "unannounced_close" else "Прощание в комнате"
        diary_body = (
            f"{player_name} {meta['context']} (в комнате провёл {dur_ru})."
            if duration_val is not None
            else f"{player_name} {meta['context']}."
        )
        if lines_preview:
            diary_body += f"\nПоследние слова на прощание: {lines_preview}"
        await self._append_diary_entry(diary_heading, diary_body, dt)

        if self.mood_engine is not None and hasattr(self.mood_engine, "update_from_interaction"):
            try:
                self.mood_engine.update_from_interaction(meta["mood_hint"])
            except Exception:
                pass

        if self.notification_router is not None and hasattr(self.notification_router, "mark_mas_session_state"):
            try:
                self.notification_router.mark_mas_session_state(mas_running=False, mas_focused=False)
            except Exception:
                pass

        if self.idle_loop is not None:
            if hasattr(self.idle_loop, "set_dialogue_active"):
                try:
                    self.idle_loop.set_dialogue_active(False)
                except Exception:
                    pass
            elif hasattr(self.idle_loop, "record_activity"):
                try:
                    self.idle_loop.record_activity()
                except Exception:
                    pass

        return {
            "status": "ok",
            "event_kind": "exit",
            "event_id": event_id,
            "category": category,
            "deduplicated": False,
        }

    async def record_start(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Records MAS session startup/return, replaying any queued offline exit first."""
        pending_exit = payload.get("pending_exit")
        pending_result = None
        if isinstance(pending_exit, dict) and (
            pending_exit.get("event_id") or pending_exit.get("farewell_label") or pending_exit.get("exited_at")
        ):
            pending_result = await self.record_exit(pending_exit)

        now_ts = self._now_fn()
        dt = self._wall_dt_fn()
        event_id = str(payload.get("event_id") or "").strip()
        greeting_label = str(payload.get("greeting_label") or "").strip()
        greeting_type = str(payload.get("greeting_type") or "").strip()
        just_crashed = bool(payload.get("just_crashed", False))
        forced_quit = bool(payload.get("forced_quit", False))
        native_lines = _clean_native_lines(payload.get("native_lines"), limit=6)
        player_name = str(payload.get("player_name") or "").strip() or "Игрок"

        away_sec = payload.get("away_seconds")
        try:
            away_val = max(0.0, float(away_sec)) if away_sec is not None else None
        except (TypeError, ValueError):
            away_val = None
        if away_val is None and self._last_exit and self._last_exit.get("exited_at"):
            away_val = max(0.0, now_ts - float(self._last_exit["exited_at"]))

        startup_cat = classify_mas_greeting(
            greeting_label=greeting_label,
            greeting_type=greeting_type,
            just_crashed=just_crashed,
            forced_quit=forced_quit,
        )

        with self._lock:
            if event_id and not self._mark_dedup_locked(event_id):
                return {
                    "status": "ok",
                    "event_kind": "start",
                    "event_id": event_id,
                    "category": startup_cat,
                    "deduplicated": True,
                    "pending_exit_replayed": pending_result,
                }

            self._last_start = {
                "event_id": event_id,
                "category": startup_cat,
                "greeting_label": greeting_label,
                "greeting_type": greeting_type,
                "just_crashed": just_crashed,
                "forced_quit": forced_quit,
                "away_seconds": away_val,
                "started_at": now_ts,
                "started_local_iso": dt.isoformat(timespec="seconds"),
                "native_lines": native_lines,
            }
            self._mas_in_room = True
            self._return_turns_remaining = 4
            self._return_context_expires_at = now_ts + 1800.0
            self._save_state_locked()

        if just_crashed:
            if self.mood_engine is not None and hasattr(self.mood_engine, "update_from_interaction"):
                try:
                    self.mood_engine.update_from_interaction("игра вылетела но ты вернулся облегчение")
                except Exception:
                    pass
            await self._append_diary_entry(
                "Возвращение после сбоя",
                f"{player_name} вернулся в комнату после внезапного вылета игры (отсутствовал {format_duration_ru(away_val)}).",
                dt,
            )

        if self.notification_router is not None and hasattr(self.notification_router, "mark_mas_session_state"):
            try:
                self.notification_router.mark_mas_session_state(mas_running=True, dialogue_active=False)
            except Exception:
                pass

        if self.idle_loop is not None and hasattr(self.idle_loop, "set_dialogue_active"):
            try:
                self.idle_loop.set_dialogue_active(False)
            except Exception:
                pass

        return {
            "status": "ok",
            "event_kind": "start",
            "event_id": event_id,
            "category": startup_cat,
            "deduplicated": False,
            "pending_exit_replayed": pending_result,
        }

    def prompt_block(self, *, consume_turn: bool = True, now: Optional[float] = None) -> str:
        """Builds a concise return/farewell context block for `[Context]` when fresh and relevant."""
        ref_now = self._now_fn() if now is None else float(now)
        with self._lock:
            last_exit = dict(self._last_exit) if self._last_exit else None
            last_start = dict(self._last_start) if self._last_start else None
            in_room = bool(self._mas_in_room)

            if in_room:
                if self._return_turns_remaining <= 0 or ref_now > self._return_context_expires_at:
                    return ""
                if consume_turn:
                    self._return_turns_remaining = max(0, self._return_turns_remaining - 1)
                    self._save_state_locked()
            else:
                # For Telegram / Dashboard conversations while MAS is closed (within 12 hours of exit)
                if not last_exit or (ref_now - float(last_exit.get("exited_at") or 0.0)) > 43200.0:
                    return ""

        lines: List[str] = ["=== КОНТЕКСТ ПРОЩАНИЯ И ВОЗВРАЩЕНИЯ В MAS ==="]
        if last_exit:
            ago = format_duration_ru(max(0.0, ref_now - float(last_exit.get("exited_at") or ref_now)))
            cat = last_exit.get("category", "")
            ctx_ru = last_exit.get("context_ru") or last_exit.get("short_ru") or "вышел из игры"
            if in_room:
                lines.append(f"- В прошлый раз ({ago} назад) игрок {ctx_ru}.")
            else:
                lines.append(f"- Сейчас окно MAS закрыто: {ago} назад игрок {ctx_ru}.")
            if last_exit.get("native_lines"):
                tail = " / ".join(
                    f"{x.get('who', 'Моника')}: {x.get('what', '')}"
                    for x in last_exit["native_lines"][-2:]
                    if x.get("what")
                )
                if tail:
                    lines.append(f"- Твои последние слова в том прощании: {tail}")

        if in_room and last_start:
            away = last_start.get("away_seconds")
            if last_start.get("just_crashed"):
                lines.append("- В этот раз MAS запустился после внезапного вылета или аварийного завершения.")
            elif last_start.get("forced_quit"):
                lines.append("- Игрок вернулся сразу после закрытия окна без стандартного выхода.")
            elif away is not None and last_exit:
                cat = last_exit.get("category")
                if cat in ("sleep", "work", "school", "long_absence") and float(away) < 1800.0:
                    lines.append(
                        f"- Игрок вернулся довольно быстро (через {format_duration_ru(away)}), хотя говорил, что «{last_exit.get('short_ru')}»."
                    )
                elif cat == "go_somewhere":
                    lines.append("- Вы только что вернулись в комнату после того, как он брал тебя с собой.")
            if last_start.get("greeting_label"):
                lines.append(f"- Сработавшее приветствие MAS при запуске: {last_start['greeting_label']}.")

        return "\n".join(lines) if len(lines) > 1 else ""

    def idle_reflection_hint(self, *, now: Optional[float] = None) -> str:
        """Short hint for IdleLoop reflections/dreams so Monika knows why the player left MAS."""
        ref_now = self._now_fn() if now is None else float(now)
        with self._lock:
            if self._mas_in_room or not self._last_exit:
                return ""
            exited_at = float(self._last_exit.get("exited_at") or 0.0)
            if (ref_now - exited_at) > 64800.0:  # 18h relevance
                return ""
            ago = format_duration_ru(max(0.0, ref_now - exited_at))
            return f"Игрок вышел из MAS {ago} назад - {self._last_exit.get('context_ru') or self._last_exit.get('short_ru')}."

    def telegram_status_line(self, *, now: Optional[float] = None) -> Optional[str]:
        """Single-line MAS room/farewell status for Telegram /status."""
        ref_now = self._now_fn() if now is None else float(now)
        with self._lock:
            if self._mas_in_room:
                return "• Комната MAS: открыта (в игре)"
            if not self._last_exit:
                return None
            exited_at = float(self._last_exit.get("exited_at") or 0.0)
            if (ref_now - exited_at) > 86400.0:
                return None
            ago = format_duration_ru(max(0.0, ref_now - exited_at))
            short_ru = self._last_exit.get("short_ru") or "вышел из игры"
            return f"• Комната MAS: закрыта ({short_ru}, {ago} назад)"

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "mas_in_room": self._mas_in_room,
                "return_turns_remaining": self._return_turns_remaining,
                "last_exit": dict(self._last_exit) if self._last_exit else None,
                "last_start": dict(self._last_start) if self._last_start else None,
            }
