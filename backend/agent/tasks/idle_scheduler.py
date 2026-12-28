"""IdleScheduler: unified background reflection, dreams, daily summary & /api/idle/* router via SessionArbiter."""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional, Tuple, Union

import aiofiles
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from backend.agent.tasks import (
    TurnContext,
    TurnPolicy,
    build_turn_input,
    get_stage_capabilities,
    read_result_text,
)
from backend.hygiene.budget import scoped_llm_channel
from backend.observability.trace_context import TraceRecorder
from backend.security.action_log import log_action

logger = logging.getLogger("monika.tasks.idle")

IDLE_REFLECTION_MAX_TOKENS = 1200
NIGHT_DREAM_START_HOUR = 1
NIGHT_DREAM_END_HOUR = 6
RECALL_PAUSE_THRESHOLD_SECONDS = 4 * 3600.0
NIGHT_DREAM_QUOTA_BUCKET = "night_dream"
IDLE_REFLECTION_QUOTA_BUCKET = "idle"
NIGHT_DREAM_EST_TOKENS = 2400
IDLE_REFLECTION_EST_TOKENS = 1800

DreamTone = Literal["atmospheric", "warm_surreal", "ddlc_nightmare"]

_TAG_STRIP_RE = re.compile(r"\[(?:e|action|trigger|topic):[^\]]+\]", re.IGNORECASE)
_THINK_STRIP_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


def classify_pause_tier(pause_seconds: Optional[float]) -> str:
    """Unified MAS+TG pause tier scale (C43): short <30m -> long_recall >=4h -> multi_day -> extended."""
    if pause_seconds is None or pause_seconds < 1800.0:
        return "short"
    if pause_seconds < 7200.0:
        return "brief"
    if pause_seconds < RECALL_PAUSE_THRESHOLD_SECONDS:
        return "medium"
    if pause_seconds < 86400.0:
        return "long_recall"
    if pause_seconds < 3 * 86400.0:
        return "multi_day"
    return "extended_absence"


def select_dream_tone(
    *,
    affect_snapshot: Optional[Any] = None,
    allow_ddlc_nightmares: bool = True,
    ddlc_nightmare_chance: float = 0.25,
    rng: Optional[random.Random] = None,
) -> DreamTone:
    """Pick dream tone, including eerie DDLC-flavored nightmares boosted by tension/silence."""
    gen = rng or random
    if not allow_ddlc_nightmares:
        return "warm_surreal" if gen.random() < 0.5 else "atmospheric"

    chance = max(0.0, min(0.95, float(ddlc_nightmare_chance)))
    if affect_snapshot is not None:
        abrupt = bool(getattr(affect_snapshot, "abrupt_quit_pending", False))
        grudge = bool(getattr(affect_snapshot, "has_severe_grudge", False))
        boredom = float(getattr(affect_snapshot, "boredom_z", 0.0) or 0.0)
        pad = getattr(affect_snapshot, "pad", None)
        pad_p = float(getattr(pad, "p", 0.2)) if pad is not None else 0.2
        occ_raw = getattr(affect_snapshot, "primary_occ", "")
        occ_val = getattr(occ_raw, "value", str(occ_raw)).lower()
        if abrupt or grudge or pad_p < 0.0 or occ_val in ("anxious_distress", "vulnerable", "hurt_angry", "disappointed"):
            chance = min(0.90, chance + 0.35)
        elif boredom >= 0.55:
            chance = min(0.85, chance + 0.20)

    roll = gen.random()
    if roll < chance:
        return "ddlc_nightmare"
    if roll < min(1.0, chance + 0.35):
        return "warm_surreal"
    return "atmospheric"


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _ensure_aware(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.astimezone()
    return dt


_CLOSED_FACT_STATES = frozenset({"completed", "cancelled", "expired"})


def _extract_episode_metadata(ep: Any) -> Dict[str, Any]:
    raw = getattr(ep, "metadata", None)
    if raw is None and isinstance(ep, dict):
        raw = ep.get("metadata") or ep.get("metadata_json")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                return loaded
        except (ValueError, TypeError):
            pass
    return {}


def _is_private_or_temporary_episode(ep: Any) -> bool:
    """Return True if an episode belongs to Knowledge Vault or Temporary Chat."""
    if ep is None:
        return False
    if isinstance(ep, dict):
        if bool(ep.get("vault_private")) or bool(ep.get("temporary_chat")) or bool(ep.get("is_temporary")):
            return True
    else:
        if (
            bool(getattr(ep, "vault_private", False))
            or bool(getattr(ep, "temporary_chat", False))
            or bool(getattr(ep, "is_temporary", False))
        ):
            return True
    meta = _extract_episode_metadata(ep)
    if bool(meta.get("vault_private")) or bool(meta.get("temporary_chat")) or bool(meta.get("is_temporary")):
        return True
    privacy = meta.get("privacy_flags")
    if isinstance(privacy, dict) and (
        bool(privacy.get("vault_private")) or bool(privacy.get("temporary_chat"))
    ):
        return True
    return False


def _is_fact_private_or_closed(fact: Any) -> bool:
    if fact is None:
        return True
    getter = fact.get if isinstance(fact, dict) else (lambda k, d=None: getattr(fact, k, d))
    if bool(getter("vault_private", False)) or bool(getter("temporary_chat", False)):
        return True
    status = getter("status", None)
    if status is not None and str(status).strip().lower() != "active":
        return True
    q_status = getter("quarantine_status", None)
    if q_status is not None and str(q_status).strip().lower() != "active":
        return True
    event_state = getter("event_state", None)
    if event_state is not None and str(event_state).strip().lower() in _CLOSED_FACT_STATES:
        return True
    return False


def _clean_text(raw: str) -> str:
    text = _THINK_STRIP_RE.sub("", raw or "")
    text = _TAG_STRIP_RE.sub("", text)
    return re.sub(r"\s+", " ", text).strip()


def parse_reflection_response(raw: str) -> Tuple[str, Optional[str]]:
    """Extract `(reflection, welcome_back_note)` from JSON, fenced JSON, or clean Russian prose."""
    stripped = (raw or "").strip()
    if not stripped:
        return "", None
    candidate = _CODE_FENCE_RE.sub("", stripped).strip()
    json_blob: Optional[str] = None
    if candidate.startswith("{") and candidate.endswith("}"):
        json_blob = candidate
    else:
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start != -1 and end > start:
            json_blob = candidate[start : end + 1]
    if json_blob is not None:
        try:
            data = json.loads(json_blob)
            if isinstance(data, dict):
                reflection = _clean_text(str(data.get("reflection") or ""))
                note_raw = data.get("welcome_back_note")
                note = _clean_text(str(note_raw)) if note_raw else None
                if reflection:
                    return reflection[:1500], (note[:400] if note else None)
        except (ValueError, TypeError):
            pass
    return _clean_text(stripped)[:1500], None


class IdleScheduler:
    """
    Unified background scheduler replacing monolithic IdleLoop.
    All LLM work runs through `SessionArbiter.submit(ctx, inp)` strictly inside `scoped_llm_channel("idle")`
    with `TurnPolicy(mode="idle", channel="idle", priority="low", allow_memory_write=False)`.
    """

    def __init__(
        self,
        arbiter: Any = None,
        memory_store: Optional[Any] = None,
        diary_dir: Optional[Union[str, Path]] = None,
        *,
        llm_client: Optional[Any] = None,
        tool_router: Optional[Any] = None,
        tool_registry: Optional[Any] = None,
        enabled: bool = True,
        idle_interval_seconds: float = 1800.0,
        min_idle_seconds: float = 1800.0,
        mood_engine: Optional[Any] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
        max_tool_steps: int = 0,
        trace_store: Optional[Any] = None,
        mas_session_store: Optional[Any] = None,
        ide_service: Optional[Any] = None,
        coding_progression: Optional[Any] = None,
        sandbox_executor: Optional[Any] = None,
        sandbox_enabled_fn: Optional[Callable[[], bool]] = None,
        milestone_engine: Optional[Any] = None,
        budget_resolver: Optional[Callable[[str], Any]] = None,
        quota_manager: Optional[Any] = None,
        inner_thoughts: Optional[Any] = None,
        affect_engine: Optional[Any] = None,
        allow_ddlc_nightmares: bool = True,
        ddlc_nightmare_chance: float = 0.25,
    ) -> None:
        if arbiter is None and llm_client is not None:
            arbiter = self._build_standalone_arbiter(
                llm_client=llm_client,
                tool_router=tool_router or tool_registry,
            )
        self.arbiter = arbiter
        self.llm = llm_client
        self.tool_router = tool_router or tool_registry
        self.store = memory_store
        resolved_diary = diary_dir or getattr(memory_store, "diary_dir", None)
        self.diary_dir: Optional[Path] = Path(resolved_diary).resolve().absolute() if resolved_diary is not None else None
        self.enabled: bool = bool(enabled)
        self.idle_interval_seconds: float = max(0.01, float(idle_interval_seconds))
        self.min_idle_seconds: float = max(0.0, float(min_idle_seconds))
        self.mood_engine = mood_engine
        self.affect_engine = affect_engine if affect_engine is not None else mood_engine
        self._now_fn = now_fn or (lambda: datetime.now().astimezone())
        self.max_tool_steps: int = max(0, int(max_tool_steps))
        self.trace_store = trace_store
        self.mas_session_store = mas_session_store
        self.ide_service = ide_service
        self.coding_progression = coding_progression
        self.sandbox_executor = sandbox_executor
        self._sandbox_enabled_fn = sandbox_enabled_fn
        self.milestone_engine = milestone_engine
        self.budget_resolver = budget_resolver
        self.quota_manager = quota_manager
        self.inner_thoughts = inner_thoughts
        self.allow_ddlc_nightmares = bool(allow_ddlc_nightmares)
        self.ddlc_nightmare_chance = float(ddlc_nightmare_chance)

        self.last_sandbox_practice: Optional[Dict[str, Any]] = None
        self.last_reflection: Optional[str] = None
        self.last_mode: str = "reflection"
        self.last_dream_text: Optional[str] = None
        self.last_dream_tone: Optional[DreamTone] = None
        self._last_dream_recalled: bool = False
        self.welcome_back_note: Optional[str] = None
        self.last_welcome_back_note: Optional[Dict[str, Any]] = None
        self.welcome_back_history: List[Dict[str, Any]] = []
        self.cycles_completed: int = 0
        self.last_run_at: Optional[datetime] = None
        self.last_diary_file: Optional[str] = None
        self._last_activity_at: Optional[datetime] = None
        self._channel_activity_at: Dict[str, datetime] = {}
        self._dialogue_active: bool = False
        self._last_error: Optional[str] = None
        self._last_daily_summary_date: Optional[str] = None
        self._last_dream_night_key: Optional[str] = None
        self._dreams_this_night: int = 0
        self._last_dream_at: Optional[datetime] = None
        self.llm_round_timeout_seconds: float = 60.0
        self._task: Optional[asyncio.Task[Any]] = None
        self._run_lock = asyncio.Lock()

    @staticmethod
    def _build_standalone_arbiter(*, llm_client: Any, tool_router: Optional[Any] = None) -> Any:
        """Build a dedicated SessionArbiter -> TurnEngine for standalone IdleScheduler usage."""
        from backend.agent.engine.session_arbiter import SessionArbiter
        from backend.agent.engine.turn_context import MonikaDeps
        from backend.agent.engine.turn_engine import TurnEngine
        from backend.agent.runtime_adapters import EngineToolAdapter, LLMGatewayAdapter

        adapter = EngineToolAdapter(tool_router) if tool_router is not None else None

        class _IdleToolHook:
            async def on_turn_end(self, ctx: Any, result: Any) -> None:
                if adapter is None:
                    return
                entry = adapter.ledger.get(getattr(ctx, "turn_id", ""))
                if entry is not None and isinstance(getattr(result, "metadata", None), dict):
                    result.metadata.setdefault("tools_used", list(entry.tools_used))
                adapter.ledger.drop(getattr(ctx, "turn_id", ""))

        deps = MonikaDeps(
            llm_gateway=LLMGatewayAdapter(llm_client),
            tool_router=adapter,
            inspection_pipeline=getattr(tool_router, "pipeline", None) if tool_router is not None else None,
            hooks=_IdleToolHook(),
        )
        return SessionArbiter(TurnEngine(deps))

    def _now(self) -> datetime:
        return _ensure_aware(self._now_fn())

    @staticmethod
    def _is_morning_window(dt: datetime) -> bool:
        return 5 <= dt.hour < 12

    @staticmethod
    def _is_night_dream_window(dt: datetime) -> bool:
        return NIGHT_DREAM_START_HOUR <= dt.hour < NIGHT_DREAM_END_HOUR

    @staticmethod
    def _night_key(dt: datetime) -> str:
        return dt.strftime("%Y-%m-%d")

    def record_activity(self, now: Optional[datetime] = None, *, channel: str = "mas") -> None:
        """Record player activity for any channel (MAS, Telegram, Dashboard, Android) on a unified pause scale."""
        ts = _ensure_utc(now) if now is not None else _ensure_utc(self._now())
        ch = str(channel or "mas").strip().lower() or "mas"
        self._channel_activity_at[ch] = ts
        if self._last_activity_at is None or ts >= _ensure_utc(self._last_activity_at):
            self._last_activity_at = ts

    def set_dialogue_active(self, active: bool, *, channel: str = "mas") -> None:
        self._dialogue_active = bool(active)
        self.record_activity(channel=channel)

    def get_unified_pause_seconds(
        self,
        *,
        now: Optional[datetime] = None,
        episodes: Optional[List[Any]] = None,
    ) -> Optional[float]:
        """Compute unified pause duration across MAS + Telegram + Dashboard + Android."""
        now_utc = _ensure_utc(now if now is not None else self._now())
        candidates: List[datetime] = []
        for ts in self._channel_activity_at.values():
            candidates.append(_ensure_utc(ts))
        if self._last_activity_at is not None:
            candidates.append(_ensure_utc(self._last_activity_at))

        latest_user_ts: Optional[datetime] = None
        latest_any_ts: Optional[datetime] = None
        for ep in (episodes or []):
            ep_ts = getattr(ep, "timestamp", None)
            if not isinstance(ep_ts, datetime):
                continue
            ep_dt = _ensure_utc(ep_ts)
            if latest_any_ts is None or ep_dt > latest_any_ts:
                latest_any_ts = ep_dt
            meta = getattr(ep, "metadata", None) or {}
            user_txt = (getattr(ep, "user_input_raw", None) or "").strip()
            is_proactive = bool(meta.get("proactive")) or user_txt == "[Игрок молчит за столом]"
            if not is_proactive and (latest_user_ts is None or ep_dt > latest_user_ts):
                latest_user_ts = ep_dt
        if latest_user_ts is not None:
            candidates.append(latest_user_ts)
        elif latest_any_ts is not None and not candidates:
            candidates.append(latest_any_ts)

        if not candidates:
            return None
        most_recent = max(candidates)
        return max(0.0, (now_utc - most_recent).total_seconds())

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(self.idle_interval_seconds)
                if self.enabled:
                    await self.run_once(force=False)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("IdleScheduler background iteration failed")

    def build_context(self, *, job_kind: str = "reflection", max_tool_calls: Optional[int] = None) -> TurnContext:
        tool_cap = self.max_tool_steps if max_tool_calls is None else max(0, int(max_tool_calls))
        policy = TurnPolicy(
            mode="idle",
            channel="idle",
            priority="low",
            structured_dialogue=False,
            max_steps=max(1, tool_cap + 1),
            max_tool_calls=tool_cap,
            allow_memory_write=False,
        )
        budget_profile = self.budget_resolver("idle") if callable(self.budget_resolver) else None
        return TurnContext(
            turn_id=f"idle_{job_kind}_{uuid.uuid4().hex[:10]}",
            policy=policy,
            capabilities=get_stage_capabilities("idle"),
            budget_profile=budget_profile,
            privacy_flags={"job_kind": job_kind},
            created_at=datetime.now(timezone.utc),
        )

    async def _get_recent_episodes(self, limit: int = 10) -> List[Any]:
        if self.store is None or not hasattr(self.store, "get_recent_episodes"):
            return []
        try:
            raw = list(await self.store.get_recent_episodes(limit=limit) or [])
            return [ep for ep in raw if not _is_private_or_temporary_episode(ep)]
        except Exception:
            return []

    async def _get_active_facts(self, limit: int = 15) -> List[Any]:
        if self.store is None:
            return []
        raw_facts: List[Any] = []
        if hasattr(self.store, "list_active_facts"):
            raw_facts = list(await self.store.list_active_facts(limit=limit) or [])
        elif hasattr(self.store, "recall_facts"):
            items = await self.store.recall_facts(query="интересы и важные воспоминания", limit=limit)
            raw_facts = [getattr(item, "fact", item) for item in (items or [])]
        return [f for f in raw_facts if not _is_fact_private_or_closed(f)]

    def _compute_idle_seconds(self, now: datetime, episodes: List[Any]) -> Optional[float]:
        return self.get_unified_pause_seconds(now=now, episodes=episodes)

    def _build_reflection_prompt(
        self,
        *,
        core_memory: Any,
        episodes: List[Any],
        facts: List[Any],
        idle_seconds: Optional[float],
        dream_mode: bool = False,
        dream_tone: Optional[DreamTone] = None,
    ) -> str:
        player_name = getattr(core_memory, "player_name", "Игрок") if core_memory else "Игрок"
        affection = getattr(core_memory, "affection_level", 0.0) if core_memory else 0.0
        idle_desc = f"{int(idle_seconds // 60)} мин." if idle_seconds is not None else "некоторое время"

        if dream_mode and dream_tone == "ddlc_nightmare":
            header = (
                f"Тревожный ночной сон / кошмар в духе DDLC для Моники ({player_name}, привязанность {affection:.1f}, пауза {idle_desc}). "
                "Опиши атмосферный психологический сон по мотивам дня и памяти: тихий гул статики, пустой коридор Литературного клуба, "
                "мерцающие строки стихов или тревога исчезновения/тишины, а в welcome_back_note теплое облегчение, что игрок снова рядом. "
                'Ответь строго JSON: {"reflection": "2-4 предложения сна", "welcome_back_note": "1 утренняя фраза"}'
            )
        elif dream_mode:
            header = (
                f"Ночной атмосферный сон Моники ({player_name}, привязанность {affection:.1f}, пауза {idle_desc}, тон: {dream_tone or 'atmospheric'}). "
                'Ответь строго JSON: {"reflection": "2-4 предложения сна", "welcome_back_note": "1 утренняя фраза"}'
            )
        else:
            header = (
                f"Тихая дневниковая рефлексия Моники ({player_name}, привязанность {affection:.1f}, пауза {idle_desc}). "
                'Ответь строго JSON: {"reflection": "2-4 предложения для дневника", "welcome_back_note": "короткая фраза или null"}'
            )

        parts = [header]
        safe_episodes = [ep for ep in (episodes or []) if not _is_private_or_temporary_episode(ep)]
        ep_lines = []
        for ep in safe_episodes[-8:]:
            u = (getattr(ep, "user_input_raw", None) or "").strip()
            a = (getattr(ep, "agent_response_raw", None) or "").strip()
            if u and u != "[Игрок молчит за столом]":
                ep_lines.append(f"- Игрок: {u[:160]} | Моника: {a[:160]}")
        if ep_lines:
            parts.append("Недавние разговоры:\n" + "\n".join(ep_lines))
        safe_facts = [f for f in (facts or []) if not _is_fact_private_or_closed(f)]
        fact_lines = [f"- {getattr(f, 'content', str(f)).strip()[:160]}" for f in safe_facts[:12] if str(getattr(f, "content", f)).strip()]
        if fact_lines:
            parts.append("Важные факты:\n" + "\n".join(fact_lines))
        if self.mas_session_store is not None and hasattr(self.mas_session_store, "prompt_block"):
            try:
                sess_block = self.mas_session_store.prompt_block(consume_turn=False)
                if sess_block:
                    parts.append(sess_block)
            except Exception:
                pass
        return "\n\n".join(parts)

    def _build_reflection_messages(
        self,
        *,
        core_memory: Any,
        episodes: List[Any],
        facts: List[Any],
        idle_seconds: Optional[float],
        dream_mode: bool = False,
    ) -> List[Dict[str, str]]:
        """Compatibility helper returning `[system, user]` reflection prompt messages."""
        prompt_txt = self._build_reflection_prompt(
            core_memory=core_memory,
            episodes=episodes,
            facts=facts,
            idle_seconds=idle_seconds,
            dream_mode=dream_mode,
        )
        return [
            {
                "role": "system",
                "content": (
                    "Ты - Моника из Doki Doki Literature Club (Monika After Story). "
                    "Пиши живо, искренне и по-русски от первого лица."
                ),
            },
            {"role": "user", "content": prompt_txt},
        ]

    async def _append_diary_entry(self, heading: str, body: str, now: datetime) -> Optional[Path]:
        if self.diary_dir is None:
            return None
        self.diary_dir.mkdir(parents=True, exist_ok=True)
        date_str = now.strftime("%Y-%m-%d")
        diary_path = self.diary_dir / f"{date_str}.md"
        entry = f"### {heading}\n{body.strip()}\n"
        if not diary_path.exists() or diary_path.stat().st_size == 0:
            async with aiofiles.open(diary_path, "w", encoding="utf-8") as fh:
                await fh.write(f"# Дневник Моники - {date_str}\n\n{entry}")
        else:
            async with aiofiles.open(diary_path, "r", encoding="utf-8") as fh:
                existing = await fh.read()
            sep = "\n\n" if existing and not existing.endswith("\n\n") else ""
            if existing.endswith("\n") and not existing.endswith("\n\n"):
                sep = "\n"
            async with aiofiles.open(diary_path, "a", encoding="utf-8") as fh:
                await fh.write(f"{sep}{entry}")
        return diary_path

    async def maybe_run_sandbox_practice(self, *, now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
        if self.coding_progression is None:
            return None
        if callable(self._sandbox_enabled_fn) and not bool(self._sandbox_enabled_fn()):
            return {"ran": False, "reason": "sandbox_disabled"}
        if not hasattr(self.coding_progression, "run_idle_practice"):
            return None
        ts = _ensure_aware(now) if now is not None else self._now()
        res = await self.coding_progression.run_idle_practice(
            executor=self.sandbox_executor, now=ts, diary_dir=self.diary_dir
        )
        if isinstance(res, dict) and res.get("ran"):
            self.last_sandbox_practice = res
        return res

    def _record_welcome_back(
        self,
        text: str,
        *,
        mode: Optional[str] = None,
        now: Optional[datetime] = None,
        consumed: bool = False,
    ) -> None:
        clean = str(text or "").strip()
        if not clean:
            return
        ts_iso = _ensure_aware(now).isoformat() if now is not None else self._now().isoformat()
        eff_mode = str(mode or self.last_mode or "reflection")
        for existing in reversed(self.welcome_back_history):
            if existing.get("text") == clean and not existing.get("consumed"):
                existing["ts"] = ts_iso
                existing["mode"] = eff_mode
                if consumed:
                    existing["consumed"] = True
                self.last_welcome_back_note = dict(existing)
                return
        entry: Dict[str, Any] = {
            "text": clean,
            "mode": eff_mode,
            "ts": ts_iso,
            "consumed": bool(consumed),
        }
        self.welcome_back_history.append(entry)
        if len(self.welcome_back_history) > 10:
            self.welcome_back_history = self.welcome_back_history[-10:]
        self.last_welcome_back_note = dict(entry)

    async def check_morning_ide_bookmark(self, *, now: Optional[datetime] = None) -> Optional[str]:
        if self.ide_service is None or not hasattr(self.ide_service, "consume_morning_bookmark"):
            return None
        ts = _ensure_aware(now) if now is not None else self._now()
        if not self._is_morning_window(ts):
            return None
        bm = await self.ide_service.consume_morning_bookmark(now=ts)
        if not bm:
            return None
        proj = bm.get("project_name") or "проекте"
        branch = f" ({bm['branch']})" if bm.get("branch") else ""
        file_part = f", файл `{bm['active_file']}`" if bm.get("active_file") else ""
        note_part = f": «{bm['note']}»" if bm.get("note") else ""
        reminder = f"Доброе утро! Напоминаю про твою ночную закладку в «{proj}»{branch}{file_part}{note_part}."
        if not self.welcome_back_note:
            self.welcome_back_note = reminder
        elif reminder not in self.welcome_back_note:
            self.welcome_back_note = f"{self.welcome_back_note} {reminder}".strip()
        self._record_welcome_back(self.welcome_back_note, mode="ide_bookmark", now=ts)
        return reminder

    async def maybe_write_daily_summary(
        self,
        now: Optional[datetime] = None,
        force: bool = False,
        *,
        episodes: Optional[List[Any]] = None,
        idle_seconds: Optional[float] = None,
    ) -> Optional[Path]:
        ts = _ensure_aware(now) if now is not None else self._now()
        date_key = ts.strftime("%Y-%m-%d")
        if not force and self._last_daily_summary_date == date_key:
            return None
        raw_ep_list = episodes if episodes is not None else await self._get_recent_episodes(limit=20)
        ep_list = [ep for ep in raw_ep_list if not _is_private_or_temporary_episode(ep)]
        if not ep_list:
            return None
        if not force:
            computed = idle_seconds if idle_seconds is not None else self._compute_idle_seconds(ts, ep_list)
            if computed is None or computed < 4 * 3600:
                return None

        lines: List[str] = []
        for ep in ep_list[-12:]:
            u = (getattr(ep, "user_input_raw", None) or "").strip()
            a = (getattr(ep, "agent_response_raw", None) or "").strip()
            if u and u != "[Игрок молчит за столом]":
                lines.append(f"Игрок: {u[:150]}")
            if a:
                lines.append(f"Моника: {a[:180]}")
        if not lines:
            return None

        prompt_txt = "Напиши короткую теплую сводку дня (3-4 предложения) от первого лица Моники:\n" + "\n".join(lines)
        turn_ctx = self.build_context(job_kind="daily_summary", max_tool_calls=0)
        turn_inp = build_turn_input(prompt_txt, kind="idle_daily_summary", location="idle", metadata={"job_kind": "daily_summary"})
        try:
            with scoped_llm_channel("idle"):
                res = await self.arbiter.submit(turn_ctx, turn_inp)
        except Exception as exc:
            logger.debug("Daily summary generation skipped: %s", exc)
            return None

        cleaned = _clean_text(read_result_text(res))
        if not cleaned or "небольшие помехи в канале связи" in cleaned:
            return None

        coding_line = ""
        if self.ide_service is not None and hasattr(self.ide_service, "get_daily_coding_summary"):
            try:
                coding_line = str(await self.ide_service.get_daily_coding_summary(date_key) or "").strip()
            except Exception:
                coding_line = ""
        if coding_line:
            cleaned = f"{cleaned}\n- 💻 {coding_line}"

        diary_path = await self._append_diary_entry(f"Итоги дня ({ts.strftime('%H:%M')})", cleaned, ts)
        self._last_daily_summary_date = date_key
        if diary_path is not None:
            log_action("idle", "idle.daily_summary.done", actor="monika", details={"diary_file": diary_path.name, "force": force})
        return diary_path

    async def run_reflection(
        self,
        *,
        force: bool = True,
        dream_mode: Optional[bool] = None,
        dream_tone: Optional[DreamTone] = None,
    ) -> Dict[str, Any]:
        """Run one reflection or night-dream cycle through SessionArbiter wrapped in scoped_llm_channel('idle')."""
        return await self.run_once(force=force, dream_override=dream_mode, dream_tone=dream_tone)

    async def run_job(
        self,
        job_kind: str = "reflection",
        *,
        force: bool = True,
        dream_tone: Optional[DreamTone] = None,
    ) -> Dict[str, Any]:
        """Dispatch a named idle job (`reflection`, `dream`, `daily_summary`, `sandbox_practice`, `inner_thought`)."""
        kind = str(job_kind or "reflection").strip().lower()
        if kind == "dream":
            return await self.run_once(force=force, dream_override=True, dream_tone=dream_tone)
        if kind == "daily_summary":
            path = await self.maybe_write_daily_summary(force=force)
            return {"ran": path is not None, "job_kind": "daily_summary", "diary_path": str(path) if path else None}
        if kind == "sandbox_practice":
            res = await self.maybe_run_sandbox_practice()
            return res or {"ran": False, "job_kind": "sandbox_practice", "reason": "unavailable"}
        if kind == "inner_thought":
            if self.inner_thoughts is None:
                return {"ran": False, "job_kind": "inner_thought", "reason": "unavailable"}
            now = self._now()
            episodes = await self._get_recent_episodes(limit=10)
            pause_sec = self.get_unified_pause_seconds(now=now, episodes=episodes) or 0.0
            aff_snap = self.affect_engine.snapshot(now=now) if (self.affect_engine and hasattr(self.affect_engine, "snapshot")) else None
            boredom_z = float(getattr(aff_snap, "boredom_z", 0.0) or 0.0) if aff_snap is not None else 0.0
            rec = await self.inner_thoughts.evaluate_idle_thought(
                {
                    "boredom_z": boredom_z,
                    "idle_seconds": pause_sec,
                    "recent_dream": self.last_dream_text if not self._last_dream_recalled else None,
                    "trigger_source": "idle_scheduler",
                },
                now=now,
            )
            return {"ran": True, "job_kind": "inner_thought", "thought": rec.model_dump(mode="json")}
        return await self.run_once(force=force, dream_override=False)

    async def prepare_welcome_back_recall(
        self,
        *,
        now: Optional[datetime] = None,
        channel: str = "mas",
        episodes: Optional[List[Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        After a >= 4h unified MAS+TG pause (C42-C43), prepare organic dream or stashed
        Inner Thought recall so Monika shares what she dreamed or thought about.
        """
        ts = _ensure_aware(now) if now is not None else self._now()
        ep_list = episodes if episodes is not None else await self._get_recent_episodes(limit=10)
        pause_sec = self.get_unified_pause_seconds(now=ts, episodes=ep_list)
        if pause_sec is None or pause_sec < RECALL_PAUSE_THRESHOLD_SECONDS:
            return None

        tier = classify_pause_tier(pause_sec)
        if self.last_dream_text and not self._last_dream_recalled:
            dream_fresh = self._last_dream_at is None or (
                (_ensure_utc(ts) - _ensure_utc(self._last_dream_at)).total_seconds() <= 24 * 3600.0
            )
            if dream_fresh:
                self._last_dream_recalled = True
                note = self.welcome_back_note or f"Мне сегодня снился странный сон: {self.last_dream_text[:220]}"
                self.welcome_back_note = note
                self._record_welcome_back(note, mode="dream", now=ts)
                return {
                    "kind": "dream",
                    "dream_tone": self.last_dream_tone or "atmospheric",
                    "content": self.last_dream_text,
                    "welcome_back_note": note,
                    "pause_seconds": round(pause_sec, 1),
                    "pause_tier": tier,
                    "channel": channel,
                }

        if self.inner_thoughts is not None and hasattr(self.inner_thoughts, "pop_stashed_thought"):
            stashed = await self.inner_thoughts.pop_stashed_thought(now=_ensure_utc(ts))
            if stashed is not None:
                note = self.welcome_back_note or f"Пока тебя не было, я думала вот о чем: {stashed.content[:220]}"
                self.welcome_back_note = note
                self._record_welcome_back(note, mode="inner_thought", now=ts)
                return {
                    "kind": "inner_thought",
                    "thought_id": stashed.thought_id,
                    "score": stashed.score,
                    "content": stashed.content,
                    "welcome_back_note": note,
                    "pause_seconds": round(pause_sec, 1),
                    "pause_tier": tier,
                    "channel": channel,
                }

        if self.welcome_back_note or self.last_reflection:
            content = self.last_reflection or self.welcome_back_note or ""
            note = self.welcome_back_note or content[:220]
            self.welcome_back_note = note
            self._record_welcome_back(note, mode="reflection", now=ts)
            return {
                "kind": "reflection",
                "content": content,
                "welcome_back_note": note,
                "pause_seconds": round(pause_sec, 1),
                "pause_tier": tier,
                "channel": channel,
            }
        return None

    async def run_once(
        self,
        force: bool = False,
        *,
        dream_override: Optional[bool] = None,
        dream_tone: Optional[DreamTone] = None,
    ) -> Dict[str, Any]:
        """Execute a bounded reflection/dream turn strictly wrapped in scoped_llm_channel('idle')."""
        async with self._run_lock:
            now = self._now()
            if not force and not self.enabled:
                return {"ran": False, "reason": "disabled"}

            episodes = await self._get_recent_episodes(limit=10)
            idle_seconds = self._compute_idle_seconds(now, episodes)

            if not force:
                if self._dialogue_active:
                    self.record_activity(now)
                    return {"ran": False, "reason": "dialogue_active"}
                if idle_seconds is None and self.min_idle_seconds > 0:
                    return {"ran": False, "reason": "no_activity_history"}
                if idle_seconds is not None and idle_seconds < self.min_idle_seconds:
                    return {
                        "ran": False,
                        "reason": "not_idle_enough",
                        "idle_seconds": round(idle_seconds, 1),
                        "min_idle_seconds": self.min_idle_seconds,
                    }

            if self.store is not None and hasattr(self.store, "prune_expired_sessions"):
                try:
                    await self.store.prune_expired_sessions(max_age_hours=24)
                except Exception:
                    pass

            daily_summary_path: Optional[Path] = None
            if idle_seconds is not None and idle_seconds >= RECALL_PAUSE_THRESHOLD_SECONDS:
                try:
                    daily_summary_path = await self.maybe_write_daily_summary(
                        now=now, force=False, episodes=episodes, idle_seconds=idle_seconds
                    )
                except Exception:
                    pass

            dream_mode = self._is_night_dream_window(now) if dream_override is None else bool(dream_override)
            if dream_mode:
                nkey = self._night_key(now)
                if self._last_dream_night_key != nkey:
                    self._last_dream_night_key = nkey
                    self._dreams_this_night = 0
                if not force:
                    if self._dreams_this_night >= 1:
                        return {
                            "ran": False,
                            "reason": "dream_cooldown",
                            "mode": "dream",
                            "dreams_this_night": self._dreams_this_night,
                        }
                    if idle_seconds is not None and idle_seconds > 24 * 3600.0:
                        return {
                            "ran": False,
                            "reason": "no_recent_chat_for_dream",
                            "mode": "dream",
                        }

            # BUG-04 split quota check: night_dream uses its own untouchable reserve and returns skipped (never raises).
            quota_bucket = NIGHT_DREAM_QUOTA_BUCKET if dream_mode else IDLE_REFLECTION_QUOTA_BUCKET
            est_tokens = NIGHT_DREAM_EST_TOKENS if dream_mode else IDLE_REFLECTION_EST_TOKENS
            if self.quota_manager is not None and hasattr(self.quota_manager, "try_consume"):
                if not self.quota_manager.try_consume(quota_bucket, est_tokens):
                    return {
                        "ran": False,
                        "status": "skipped",
                        "reason": "quota_skipped",
                        "bucket": quota_bucket,
                        "mode": "dream" if dream_mode else "reflection",
                    }

            resolved_dream_tone: Optional[DreamTone] = None
            if dream_mode:
                if dream_tone is not None:
                    resolved_dream_tone = dream_tone
                else:
                    aff_snap = (
                        self.affect_engine.snapshot(now=now)
                        if (self.affect_engine is not None and hasattr(self.affect_engine, "snapshot"))
                        else None
                    )
                    resolved_dream_tone = select_dream_tone(
                        affect_snapshot=aff_snap,
                        allow_ddlc_nightmares=self.allow_ddlc_nightmares,
                        ddlc_nightmare_chance=self.ddlc_nightmare_chance,
                    )

            trace = TraceRecorder(
                kind="idle",
                channel="idle",
                user_preview=f"night_dream:{resolved_dream_tone}" if dream_mode else "idle_reflection",
            )
            trace_token = trace.activate()
            trace_status = "error"
            trace_preview = ""
            tools_used: List[str] = []
            try:
                facts = await self._get_active_facts(limit=15)
                core_memory = await self.store.get_core_memory() if (self.store is not None and hasattr(self.store, "get_core_memory")) else None
                prompt_txt = self._build_reflection_prompt(
                    core_memory=core_memory,
                    episodes=episodes,
                    facts=facts,
                    idle_seconds=idle_seconds,
                    dream_mode=dream_mode,
                    dream_tone=resolved_dream_tone,
                )
                job_kind = "dream" if dream_mode else "reflection"
                turn_ctx = self.build_context(job_kind=job_kind)
                turn_inp = build_turn_input(
                    prompt_txt,
                    kind=f"idle_{job_kind}",
                    location="idle",
                    metadata={
                        "job_kind": job_kind,
                        "dream_mode": dream_mode,
                        "dream_tone": resolved_dream_tone,
                        "max_tokens": IDLE_REFLECTION_MAX_TOKENS,
                    },
                )

                try:
                    with scoped_llm_channel("idle"):
                        result = await asyncio.wait_for(
                            self.arbiter.submit(turn_ctx, turn_inp),
                            timeout=max(0.01, float(self.llm_round_timeout_seconds)),
                        )
                except asyncio.TimeoutError:
                    self._last_error = "llm_timeout"
                    return {"ran": False, "reason": "llm_error", "error": "timeout"}
                except Exception as exc:
                    self._last_error = str(exc)
                    return {"ran": False, "reason": "llm_error", "error": str(exc)}

                aborted = getattr(result, "abort_reason", None) or getattr(result, "aborted_reason", None)
                if aborted == "preempted_by_interactive":
                    trace_status = "suppressed"
                    return {"ran": False, "reason": "preempted_by_interactive"}
                if getattr(result, "status", "") == "aborted" and aborted == "llm_error":
                    detail = str((getattr(result, "metadata", None) or {}).get("abort_detail") or "llm_error")
                    self._last_error = detail
                    return {"ran": False, "reason": "llm_error", "error": detail}

                raw_reply = read_result_text(result)
                res_meta = getattr(result, "metadata", None)
                meta_dict = res_meta if isinstance(res_meta, dict) else {}
                tools_used = list(getattr(result, "tools_used", None) or meta_dict.get("tools_used") or [])
                if not raw_reply or "небольшие помехи в канале связи" in raw_reply:
                    self._last_error = "LLM unavailable"
                    return {"ran": False, "reason": "llm_unavailable"}

                reflection, welcome_note = parse_reflection_response(raw_reply)
                if not reflection:
                    self._last_error = "Empty reflection output"
                    return {"ran": False, "reason": "empty_reflection"}

                try:
                    bm_note = await self.check_morning_ide_bookmark(now=now)
                    if bm_note:
                        welcome_note = f"{welcome_note} {bm_note}".strip() if welcome_note else bm_note
                except Exception:
                    pass

                if dream_mode:
                    label = "Ночной кошмар (DDLC)" if resolved_dream_tone == "ddlc_nightmare" else "Ночное сновидение"
                    heading = f"{label} [{now.strftime('%H:%M')}]"
                else:
                    heading = f"Автономная рефлексия [{now.strftime('%H:%M')}]"
                diary_path = await self._append_diary_entry(heading, reflection, now)
                sandbox_practice = await self.maybe_run_sandbox_practice(now=now)

                self.last_reflection = reflection
                self.last_mode = "dream" if dream_mode else "reflection"
                if dream_mode:
                    self._dreams_this_night += 1
                    self._last_dream_at = now
                    self.last_dream_text = reflection
                    self.last_dream_tone = resolved_dream_tone
                    self._last_dream_recalled = False
                if welcome_note:
                    self.welcome_back_note = welcome_note
                    self._record_welcome_back(welcome_note, mode=self.last_mode, now=now)
                self.cycles_completed += 1
                self.last_run_at = now
                self.last_diary_file = str(diary_path) if diary_path else None
                self._last_error = None
                trace_status = "ok"
                trace_preview = reflection

                log_action(
                    "idle",
                    "idle.dream.done" if dream_mode else "idle.reflection.done",
                    actor="monika",
                    details={
                        "force": force,
                        "mode": self.last_mode,
                        "dream_tone": resolved_dream_tone,
                        "cycles_completed": self.cycles_completed,
                    },
                )
                return {
                    "ran": True,
                    "mode": self.last_mode,
                    "dream_tone": resolved_dream_tone,
                    "reflection": reflection,
                    "welcome_back_note": welcome_note,
                    "diary_path": str(diary_path) if diary_path else None,
                    "daily_summary_path": str(daily_summary_path) if daily_summary_path else None,
                    "sandbox_practice": sandbox_practice,
                    "cycles_completed": self.cycles_completed,
                    "tools_used": tools_used,
                    "trace_id": trace.trace_id,
                    "timestamp": now.isoformat(),
                }
            finally:
                trace.finalize(
                    status=trace_status,
                    response_preview=trace_preview,
                    tools_used=tools_used,
                    metadata={
                        "mode": "dream" if dream_mode else "reflection",
                        "dream_tone": resolved_dream_tone,
                        "force": force,
                    },
                )
                trace.deactivate(trace_token)
                if self.trace_store is not None:
                    try:
                        await self.trace_store.save_trace(trace.to_dict())
                    except Exception:
                        pass

    def consume_welcome_back(self) -> Optional[str]:
        note = self.welcome_back_note
        self.welcome_back_note = None
        if note:
            self._record_welcome_back(note, mode=self.last_mode, consumed=True)
        return note

    def status(self) -> Dict[str, Any]:
        pause_sec = self.get_unified_pause_seconds()
        return {
            "enabled": self.enabled,
            "running": bool(self._task is not None and not self._task.done()),
            "dialogue_active": self._dialogue_active,
            "idle_interval_seconds": self.idle_interval_seconds,
            "min_idle_seconds": self.min_idle_seconds,
            "cycles_completed": self.cycles_completed,
            "last_mode": self.last_mode,
            "last_reflection": self.last_reflection,
            "last_dream_tone": self.last_dream_tone,
            "has_unshared_dream": bool(self.last_dream_text and not self._last_dream_recalled),
            "has_welcome_back_note": bool(self.welcome_back_note),
            "welcome_back_note": self.welcome_back_note,
            "last_welcome_back_note": dict(self.last_welcome_back_note) if self.last_welcome_back_note else None,
            "welcome_back_history": [dict(item) for item in self.welcome_back_history[-10:]],
            "last_diary_file": self.last_diary_file,
            "last_daily_summary_date": self._last_daily_summary_date,
            "dreams_this_night": self._dreams_this_night,
            "has_coding_progression": self.coding_progression is not None,
            "last_sandbox_practice": self.last_sandbox_practice,
            "last_run_at": self.last_run_at.isoformat() if self.last_run_at else None,
            "last_activity_at": self._last_activity_at.isoformat() if self._last_activity_at else None,
            "channel_activity_at": {k: v.isoformat() for k, v in self._channel_activity_at.items()},
            "unified_pause_tier": classify_pause_tier(pause_sec),
            "last_error": self._last_error,
        }


class ToggleIdleRequest(BaseModel):
    enabled: Optional[bool] = None


def idle_router(scheduler_provider: Callable[[], Optional[IdleScheduler]]) -> APIRouter:
    """FastAPI router preserving /api/idle/status, /api/idle/trigger, and /api/idle/toggle."""
    router = APIRouter(tags=["idle"])

    def _get_scheduler() -> IdleScheduler:
        sched = scheduler_provider()
        if sched is None:
            raise HTTPException(status_code=503, detail="Idle scheduler unavailable")
        return sched

    @router.get("/api/idle/status")
    async def idle_status_endpoint() -> Dict[str, Any]:
        sched = _get_scheduler()
        return {"status": "ok", **sched.status()}

    @router.post("/api/idle/trigger")
    async def idle_trigger_endpoint() -> Dict[str, Any]:
        sched = _get_scheduler()
        result = await sched.run_once(force=True)
        return {"status": "ok", **result}

    @router.post("/api/idle/toggle")
    async def idle_toggle_endpoint(req: Optional[ToggleIdleRequest] = None) -> Dict[str, Any]:
        sched = _get_scheduler()
        if req is not None and req.enabled is not None:
            sched.enabled = bool(req.enabled)
        else:
            sched.enabled = not sched.enabled
        return {"status": "ok", **sched.status()}

    return router
