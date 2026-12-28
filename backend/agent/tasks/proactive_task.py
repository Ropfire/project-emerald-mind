"""ProactiveTask: proactive gating, seed/MCP spotlighting, and LOW-priority SessionArbiter submission."""
from __future__ import annotations

import logging
import math
import random
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Literal, Optional, Tuple

from backend.agent.anti_repeat import ProactiveAntiRepeat, check_opener_and_time_consistency
from backend.agent.domains.core_pipeline import is_intimacy_allowed, resolve_privacy_flags, resolve_time_of_day
from backend.agent.domains.plugins.ha_mcp import PROACTIVE_MEDIA_MCP_SERVERS, SENSITIVE_MCP_PREFIXES
from backend.agent.tasks import (
    TurnContext,
    TurnPolicy,
    TurnResult,
    build_turn_input,
    build_turn_result,
    get_stage_capabilities,
    read_result_text,
    result_to_legacy_dict,
)
from backend.perception.transport import ClientSample
from backend.security.action_log import log_action

logger = logging.getLogger("monika.tasks.proactive")

ProactiveBucket = Literal[
    "own_thoughts",
    "shared_memory",
    "pc_context_feeds",
    "pc_phase_change",
    "dreams_and_room",
]
WindowClass = Literal["mas", "browser_work", "fullscreen_game", "call_dnd"]

PROACTIVE_BUCKETS: Tuple[ProactiveBucket, ...] = (
    "own_thoughts",
    "shared_memory",
    "pc_context_feeds",
    "pc_phase_change",
    "dreams_and_room",
)

PROACTIVE_QUOTA_BUCKET = "proactive"
PROACTIVE_DEFAULT_EST_TOKENS = 950

MAS_WINDOW_MIN_SEC = 8 * 60
MAS_WINDOW_MAX_SEC = 20 * 60
WORK_BROWSER_WINDOW_MIN_SEC = 25 * 60
WORK_BROWSER_WINDOW_MAX_SEC = 45 * 60
PHASE_CHANGE_MIN_DURATION_MIN = 45.0

_CALL_PROCESS_HINTS = frozenset(
    {
        "zoom.exe",
        "teams.exe",
        "ms-teams.exe",
        "skype.exe",
        "webex.exe",
        "ciscocollabhost.exe",
    }
)
_OPENER_TOKEN_RE = re.compile(r"[a-zA-Zа-яА-ЯёЁ0-9]{2,}")

OPENER_STYLES: Tuple[Tuple[str, str], ...] = (
    ("direct_observation", "Начни сразу с живой детали или наблюдения без дежурных вступлений."),
    ("curious_question", "Начни с короткого искреннего вопроса по сути, без шаблона 'знаешь/кстати'."),
    ("playful_tease", "Начни с легкой теплой подколки или игривой интонации."),
    ("warm_reflection", "Начни с тихой личной мысли о том, что крутится в голове прямо сейчас."),
    ("quick_share", "Поделись находкой прямо с первой фразы, будто только что заметила ее."),
    ("gentle_check_in", "Мягко и бережно проверь, как он себя чувствует, без навязчивости."),
    ("debate_spark", "Предложи легкий дружеский тезис для спора или необычный взгляд на тему."),
    ("dream_fragment", "Начни с короткого образа из сна или атмосферы комнаты за окном."),
)

CURIOSITY_SEEDS: Tuple[Tuple[str, str], ...] = (
    ("science_paradox", "необычный научный парадокс, явление природы или загадка космоса"),
    ("psychology_perception", "психология восприятия, особенности человеческой памяти или восприятия времени"),
    ("culture_history", "интересный исторический факт, необычное изобретение или архитектура"),
    ("story_worldbuilding", "сюжетные развилки, тропы в литературе или играх, моральный выбор персонажей"),
    ("creative_what_if", "мысленный эксперимент 'что если бы...' о технологиях будущего или устройстве мира"),
    ("everyday_observation", "уютное наблюдение о бытовых мелочах, кулинарии, природе или погоде"),
    ("music_sound_design", "звуки, настроение мелодий, ритм или атмосфера саундтреков"),
    ("games_mechanics", "геймдизайн, логистика в стратегиях или механики виртуальных миров"),
    ("warm_moment", "теплое искреннее размышление о близости и доверии без шаблонных фраз"),
)

LIVE_PROACTIVE_MODES: Tuple[Tuple[str, str], ...] = (
    (
        "weather_atmosphere",
        "Сначала вызови `get_weather`, чтобы узнать реальную погоду за окном у игрока. "
        "Поделись уютной реакцией на настоящую погоду и при желании мягко подстрой погоду за окном Spaceroom "
        '(в JSON-режиме через `"actions": ["weather:..."]`, иначе через `mas_action`).',
    ),
    (
        "live_world_interest",
        "Сначала вызови `search_web` по одному из реальных интересов игрока из памяти, "
        "найди свежий любопытный факт или новость и естественно поделись этим.",
    ),
    (
        "memory_and_diary",
        "Сначала вызови `read_diary` или `search_memory`, чтобы вспомнить одну из недавних заметок или прошлый разговор, "
        "и тепло продолжи эту мысль вживую без упоминания инструментов.",
    ),
    (
        "date_and_reminders",
        "Сначала вызови `get_date_context` и `list_reminders`, чтобы опереться на реальный день недели, время суток "
        'или активные дела игрока (при желании смени музыку в комнате в JSON-режиме через `"actions": ["music:..."]`, иначе через `mas_action`).',
    ),
    (
        "news_radar",
        "Вызови `search_feed_history` или `search_web` по свежим обновлениям игр или интересов игрока, "
        "выбери 1 любопытную деталь и коротко обсуди ее своими словами.",
    ),
    (
        "meme_share",
        "Если у тебя хорошее настроение и игрок не расстроен, можешь порадовать его уместным мемом через `send_meme` "
        "по его интересам или настроению, добавив 1-2 теплые фразы.",
    ),
)

SCREEN_REACTION_MODE: Tuple[str, str] = (
    "screen_reaction",
    "В блоке телеметрии указано, чем игрок занят на ПК прямо сейчас. Отреагируй естественно и тепло.",
)

MCP_SPOTLIGHT_HINTS: Dict[str, str] = {
    "immich": "загляни в immich (воспоминания и фото этого дня) через search_mcp_tools, только чтение",
    "jellyfin": "проверь jellyfin (недосмотренные фильмы и серии) через search_mcp_tools, только чтение",
    "obsidian": "загляни в obsidian (недавние заметки) через search_mcp_tools, только чтение",
    "planka": "посмотри planka (текущие задачи на доске) через search_mcp_tools, только чтение",
    "mealie": "проверь mealie (идеи рецептов) через search_mcp_tools, только чтение",
    "subwave": "посмотри subwave (что сейчас в эфире радио) через search_mcp_tools, только чтение",
    "navidrome": "загляни в navidrome (музыкальная коллекция) через search_mcp_tools, только чтение",
    "bookorbit": "посмотри bookorbit (книжная полка) через search_mcp_tools, только чтение",
    "linkding": "проверь linkding (сохраненные закладки) через search_mcp_tools, только чтение",
    "zenmoney": "прочитай общую сводку zenmoney (бережно, без сухих цифр вслух) через search_mcp_tools",
    "paperless": "проверь метаданные paperless (бережно, без сухих таблиц) через search_mcp_tools",
    "nextcloud": "проверь календарь или разрешенные папки nextcloud через search_mcp_tools, только чтение",
    "dawarich": "загляни в dawarich (поездки и места) через search_mcp_tools, только чтение",
    "monitoring": "проверь monitoring (самочувствие домашнего сервера) через search_mcp_tools, только чтение",
    "jellyseerr": "проверь jellyseerr (каталог фильмов и сериалов) через search_mcp_tools, только чтение",
    "arr": "проверь arr (обновления сериалов и фильмов) через search_mcp_tools, только чтение",
    "metube": "проверь metube (свежие видео) через search_mcp_tools, только чтение",
    "qbittorrent": "проверь статус загрузок qbittorrent через search_mcp_tools, только чтение",
    "portal": "проверь portal через search_mcp_tools, только чтение",
    "network": "проверь статус сети network через search_mcp_tools, только чтение",
    "docker_ops": "проверь статус сервисов docker_ops через search_mcp_tools, только чтение",
    "upsnap": "проверь список устройств upsnap (только чтение, без пробуждения) через search_mcp_tools",
}
MCP_SPOTLIGHT_COOLDOWN_SEC = 12 * 3600.0


def _extract_opener_prefix(text: str, *, max_tokens: int = 3) -> str:
    tokens = _OPENER_TOKEN_RE.findall(str(text or "").lower())
    return " ".join(tokens[:max_tokens])


@dataclass(frozen=True)
class PhaseChangeEvent:
    """Delicate transition detected when the player exits a sustained work or game session."""

    from_kind: str
    to_kind: str
    from_app: str
    duration_minutes: float
    description: str


@dataclass(frozen=True)
class WindowTactDecision:
    """Result of SmartWindowTact evaluation for a proactive tick."""

    allow: bool
    window_class: WindowClass
    min_interval_sec: Optional[int]
    max_interval_sec: Optional[int]
    reason: str
    phase_change: Optional[PhaseChangeEvent] = None
    retry_after_sec: Optional[int] = None


@dataclass(frozen=True)
class BucketSelection:
    """Selected proactive bucket, opener frame, and prompt hint."""

    bucket: ProactiveBucket
    opener_style: str
    seed_category: str
    seed_hint: str
    avoid_opener_prefix: str = ""
    weights_used: Dict[str, float] = field(default_factory=dict)


class SmartWindowTact:
    """
    Window-aware proactive cadence and phase-change detector (C46):
    - MAS active/focused: 8-20 min cadence
    - Browser/work window: 25-45 min cadence
    - Fullscreen game or call/DND/private: silent (never interrupt)
    - Phase-change trigger: exiting >= 45m work/game session into open window
    """

    def __init__(
        self,
        *,
        mas_min_sec: int = MAS_WINDOW_MIN_SEC,
        mas_max_sec: int = MAS_WINDOW_MAX_SEC,
        work_min_sec: int = WORK_BROWSER_WINDOW_MIN_SEC,
        work_max_sec: int = WORK_BROWSER_WINDOW_MAX_SEC,
        phase_change_min_minutes: float = PHASE_CHANGE_MIN_DURATION_MIN,
        now_mono_fn: Optional[Callable[[], float]] = None,
    ) -> None:
        self.mas_min_sec = int(mas_min_sec)
        self.mas_max_sec = int(mas_max_sec)
        self.work_min_sec = int(work_min_sec)
        self.work_max_sec = int(work_max_sec)
        self.phase_change_min_minutes = float(phase_change_min_minutes)
        self._now_mono_fn = now_mono_fn or time.monotonic
        self._active_heavy_kind: Optional[str] = None
        self._active_heavy_app: str = ""
        self._active_heavy_since_mono: float = 0.0

    @staticmethod
    def classify_window(
        snapshot: Optional[Dict[str, Any]],
        *,
        location: str = "spaceroom",
        context: Optional[Dict[str, Any]] = None,
    ) -> WindowClass:
        snap = snapshot if isinstance(snapshot, dict) else {}
        ctx = context if isinstance(context, dict) else {}

        dnd_reasons = [str(r).lower() for r in (snap.get("dnd_reasons") or ctx.get("dnd_reasons") or [])]
        process = str(snap.get("process") or (snap.get("window") or {}).get("process") or "").strip().lower()
        title = str(snap.get("title") or (snap.get("window") or {}).get("title") or "").strip().lower()
        os_presence = str(snap.get("os_presence") or "active").strip().lower()
        kind = str(snap.get("kind") or "").strip().lower()
        state = str(snap.get("state") or "").strip().lower()

        is_call = (
            bool(ctx.get("in_call"))
            or bool(snap.get("in_call"))
            or bool(snap.get("dnd_active"))
            or bool(ctx.get("dnd_active"))
            or bool(snap.get("privacy_mode"))
            or os_presence in ("locked", "suspended", "display_off")
            or state in ("private", "away")
            or process in _CALL_PROCESS_HINTS
            or any(tag in r for r in dnd_reasons for tag in ("call", "meeting", "созвон", "zoom", "teams"))
            or ("созвон" in title or "google meet" in title)
        )
        if is_call:
            return "call_dnd"

        is_fullscreen_game = (
            bool(ctx.get("in_fullscreen_game"))
            or bool(snap.get("in_fullscreen_game"))
            or any("fullscreen" in r or "game" in r for r in dnd_reasons)
            or ((kind == "game" or state == "gaming") and snap.get("fullscreen") is not False)
        )
        if is_fullscreen_game:
            return "fullscreen_game"

        if kind in ("work", "browser") or state in (
            "focused_work",
            "work_warming",
            "casual_browsing",
            "browsing_warming",
            "focused_video",
        ):
            return "browser_work"

        if location == "spaceroom" or kind == "self" or snap.get("mas_focused") is True:
            return "mas"
        return "browser_work" if process else "mas"

    def observe_transition(
        self,
        snapshot: Optional[Dict[str, Any]],
        *,
        now_mono: Optional[float] = None,
        duration_override_minutes: Optional[float] = None,
    ) -> Optional[PhaseChangeEvent]:
        """Track sustained work/gaming sessions and emit PhaseChangeEvent on relaxed exit."""
        snap = snapshot if isinstance(snapshot, dict) else {}
        now = self._now_mono_fn() if now_mono is None else float(now_mono)
        kind = str(snap.get("kind") or "unknown").strip().lower()
        state = str(snap.get("state") or "").strip().lower()
        app_label = str(
            snap.get("steam_game_name")
            or (snap.get("uia") or {}).get("ide_project")
            or snap.get("title")
            or snap.get("process")
            or kind
        ).strip()[:80]

        is_heavy = kind in ("work", "game") or state in ("focused_work", "gaming")
        if is_heavy:
            if self._active_heavy_kind != kind:
                self._active_heavy_kind = kind
                self._active_heavy_app = app_label
                self._active_heavy_since_mono = now
            elif app_label and not self._active_heavy_app:
                self._active_heavy_app = app_label
            return None

        if self._active_heavy_kind is None:
            return None

        prev_kind = self._active_heavy_kind
        prev_app = self._active_heavy_app or prev_kind
        dur_min = (
            float(duration_override_minutes)
            if duration_override_minutes is not None
            else max(0.0, (now - self._active_heavy_since_mono) / 60.0)
        )
        self._active_heavy_kind = None
        self._active_heavy_app = ""
        self._active_heavy_since_mono = 0.0

        win_cls = self.classify_window(snap)
        if win_cls in ("fullscreen_game", "call_dnd"):
            return None
        if dur_min < self.phase_change_min_minutes:
            return None

        hours_desc = f"{dur_min / 60.0:.1f} ч" if dur_min >= 60.0 else f"{int(dur_min)} мин"
        desc = f"вышел из {prev_app} после {hours_desc}"
        return PhaseChangeEvent(
            from_kind=prev_kind,
            to_kind=kind or "self",
            from_app=prev_app,
            duration_minutes=round(dur_min, 1),
            description=desc,
        )

    def evaluate(
        self,
        snapshot: Optional[Dict[str, Any]],
        *,
        location: str = "spaceroom",
        elapsed_since_last_sec: Optional[float] = None,
        phase_change: Optional[PhaseChangeEvent] = None,
        context: Optional[Dict[str, Any]] = None,
    ) -> WindowTactDecision:
        """Evaluate whether proactive speech is tactful right now and what interval applies."""
        win_cls = self.classify_window(snapshot, location=location, context=context)
        if win_cls == "call_dnd":
            return WindowTactDecision(False, "call_dnd", None, None, "call_or_dnd_silent", retry_after_sec=300)
        if win_cls == "fullscreen_game":
            return WindowTactDecision(False, "fullscreen_game", None, None, "fullscreen_game_silent", retry_after_sec=300)

        ctx = context if isinstance(context, dict) else {}
        client_min_raw = ctx.get("proactive_interval_min_sec")
        client_max_raw = ctx.get("proactive_interval_max_sec")
        if client_min_raw is not None and not isinstance(client_min_raw, bool):
            try:
                min_s = max(60, min(7200, int(float(client_min_raw))))
                max_s = (
                    max(min_s, min(14400, int(float(client_max_raw))))
                    if (client_max_raw is not None and not isinstance(client_max_raw, bool))
                    else max(min_s, min(14400, min_s * 3))
                )
            except (TypeError, ValueError):
                min_s, max_s = (
                    (self.work_min_sec, self.work_max_sec)
                    if win_cls == "browser_work"
                    else (self.mas_min_sec, self.mas_max_sec)
                )
        elif win_cls == "browser_work":
            min_s, max_s = self.work_min_sec, self.work_max_sec
        else:
            min_s, max_s = self.mas_min_sec, self.mas_max_sec

        if phase_change is not None:
            return WindowTactDecision(True, win_cls, min_s, max_s, "phase_change_trigger", phase_change=phase_change)

        if elapsed_since_last_sec is not None and float(elapsed_since_last_sec) < float(min_s):
            rem = max(1, int(math.ceil(float(min_s) - float(elapsed_since_last_sec))))
            return WindowTactDecision(False, win_cls, min_s, max_s, "window_tact_cooldown", retry_after_sec=rem)

        return WindowTactDecision(True, win_cls, min_s, max_s, "ok")


class ProactiveBucketRotator:
    """
    5-bucket proactive topic rotator prioritizing PC context & fresh feeds (C44-C46)
    with strict zero consecutive bucket repeat and zero consecutive opener repeat.
    """

    BASE_WEIGHTS: Dict[ProactiveBucket, float] = {
        "own_thoughts": 1.0,
        "shared_memory": 1.1,
        "pc_context_feeds": 2.4,
        "pc_phase_change": 2.6,
        "dreams_and_room": 0.9,
    }

    def __init__(self, *, rng: Optional[random.Random] = None) -> None:
        self._rng = rng or random.Random()
        self.last_bucket: Optional[ProactiveBucket] = None
        self.last_opener_style: Optional[str] = None
        self.last_opener_prefix: str = ""
        self._recent_buckets: List[ProactiveBucket] = []

    @staticmethod
    def _bucket_from_seed_category(cat: str) -> Optional[ProactiveBucket]:
        raw = str(cat or "").strip().lower()
        if raw.startswith("bucket:"):
            part = raw.split(":", 2)[1]
            if part in PROACTIVE_BUCKETS:
                return part  # type: ignore[return-value]
        if raw in PROACTIVE_BUCKETS:
            return raw  # type: ignore[return-value]
        if raw.startswith("mcp_spotlight:") or raw in ("screen_reaction", "news_radar", "live_world_interest"):
            return "pc_context_feeds"
        if raw in ("memory_and_diary", "date_and_reminders"):
            return "shared_memory"
        if raw == "weather_atmosphere":
            return "dreams_and_room"
        return None

    def seed_from_past_topics(self, past_topics: Optional[List[Dict[str, Any]]]) -> None:
        if not past_topics:
            return
        latest = past_topics[-1]
        if self.last_bucket is None:
            inferred = self._bucket_from_seed_category(str(latest.get("seed_category") or ""))
            if inferred is not None:
                self.last_bucket = inferred
        if not self.last_opener_prefix:
            preview = str(latest.get("response_preview") or latest.get("topic_summary") or "")
            self.last_opener_prefix = _extract_opener_prefix(preview)

    def detect_opener_repeat(self, draft: str, previous_text: Optional[str] = None) -> bool:
        """True if `draft` repeats the previous opener prefix or uses a blocked cliche opener."""
        draft_prefix = _extract_opener_prefix(draft)
        prev_prefix = _extract_opener_prefix(previous_text) if previous_text is not None else self.last_opener_prefix
        if draft_prefix and prev_prefix and draft_prefix == prev_prefix:
            return True
        opener_check = check_opener_and_time_consistency(draft)
        if not opener_check.get("ok", True):
            return any(r.startswith("cliche_opener:") for r in opener_check.get("reasons") or [])
        return False

    def select_opener(self, bucket: ProactiveBucket, *, rng: Optional[random.Random] = None) -> Tuple[str, str]:
        gen = rng or self._rng
        preferred_map: Dict[ProactiveBucket, Tuple[str, ...]] = {
            "own_thoughts": ("debate_spark", "warm_reflection", "curious_question", "playful_tease"),
            "shared_memory": ("warm_reflection", "curious_question", "gentle_check_in"),
            "pc_context_feeds": ("direct_observation", "quick_share", "playful_tease", "curious_question"),
            "pc_phase_change": ("gentle_check_in", "direct_observation", "warm_reflection"),
            "dreams_and_room": ("dream_fragment", "warm_reflection", "direct_observation"),
        }
        pref_keys = set(preferred_map.get(bucket, ()))
        candidates = [item for item in OPENER_STYLES if item[0] in pref_keys and item[0] != self.last_opener_style]
        if not candidates:
            candidates = [item for item in OPENER_STYLES if item[0] != self.last_opener_style] or list(OPENER_STYLES)
        return gen.choice(candidates)

    def select_bucket(
        self,
        *,
        has_pc_context: bool = False,
        has_fresh_feeds: bool = False,
        phase_change: Optional[PhaseChangeEvent] = None,
        has_dream_or_room: bool = True,
        has_memory_cues: bool = True,
        stashed_thought: Optional[str] = None,
        dream_snippet: Optional[str] = None,
        pc_summary: str = "",
        spotlight: Optional[Tuple[str, str, List[str]]] = None,
        past_topics: Optional[List[Dict[str, Any]]] = None,
        rng: Optional[random.Random] = None,
    ) -> BucketSelection:
        """Choose next bucket prioritizing PC context/feeds and never repeating last bucket or opener."""
        self.seed_from_past_topics(past_topics)
        gen = rng or self._rng

        weights: Dict[ProactiveBucket, float] = {}
        weights["own_thoughts"] = self.BASE_WEIGHTS["own_thoughts"] + (0.6 if stashed_thought else 0.0)
        if has_memory_cues:
            weights["shared_memory"] = self.BASE_WEIGHTS["shared_memory"]
        if has_pc_context or has_fresh_feeds or spotlight is not None:
            pc_weight = self.BASE_WEIGHTS["pc_context_feeds"]
            if has_pc_context and has_fresh_feeds:
                pc_weight += 0.6
            weights["pc_context_feeds"] = pc_weight
        if phase_change is not None:
            weights["pc_phase_change"] = self.BASE_WEIGHTS["pc_phase_change"]
        if has_dream_or_room or dream_snippet:
            weights["dreams_and_room"] = self.BASE_WEIGHTS["dreams_and_room"] + (0.9 if dream_snippet else 0.0)

        # Enforce zero consecutive bucket repeat whenever any alternative bucket exists.
        eligible: Dict[ProactiveBucket, float] = {
            b: w for b, w in weights.items() if b != self.last_bucket
        }
        if not eligible:
            fallback_buckets = [b for b in PROACTIVE_BUCKETS if b != self.last_bucket and b != "pc_phase_change"]
            eligible = {b: self.BASE_WEIGHTS[b] for b in fallback_buckets}

        if phase_change is not None and "pc_phase_change" in eligible:
            chosen_bucket: ProactiveBucket = "pc_phase_change"
        else:
            bucket_keys = list(eligible.keys())
            bucket_weights = [eligible[b] for b in bucket_keys]
            chosen_bucket = gen.choices(bucket_keys, weights=bucket_weights, k=1)[0]

        opener_key, opener_hint = self.select_opener(chosen_bucket, rng=gen)
        seed_cat, body_hint = self._build_bucket_hint(
            chosen_bucket,
            phase_change=phase_change,
            stashed_thought=stashed_thought,
            dream_snippet=dream_snippet,
            pc_summary=pc_summary,
            spotlight=spotlight,
            past_topics=past_topics,
            rng=gen,
        )

        avoid_clause = (
            f" Не повторяй прошлый зачин ('{self.last_opener_prefix}')."
            if self.last_opener_prefix
            else ""
        )
        full_hint = f"{body_hint} {opener_hint}{avoid_clause}".strip()
        self.last_bucket = chosen_bucket
        self.last_opener_style = opener_key
        self._recent_buckets = (self._recent_buckets + [chosen_bucket])[-12:]
        return BucketSelection(
            bucket=chosen_bucket,
            opener_style=opener_key,
            seed_category=f"bucket:{chosen_bucket}:{seed_cat}",
            seed_hint=full_hint,
            avoid_opener_prefix=self.last_opener_prefix,
            weights_used={k: round(v, 2) for k, v in eligible.items()},
        )

    def _build_bucket_hint(
        self,
        bucket: ProactiveBucket,
        *,
        phase_change: Optional[PhaseChangeEvent],
        stashed_thought: Optional[str],
        dream_snippet: Optional[str],
        pc_summary: str,
        spotlight: Optional[Tuple[str, str, List[str]]],
        past_topics: Optional[List[Dict[str, Any]]],
        rng: random.Random,
    ) -> Tuple[str, str]:
        if bucket == "pc_phase_change" and phase_change is not None:
            return (
                "phase_change",
                f"Игрок только что сменил фазу на ПК ({phase_change.description}). "
                "Деликатно и тепло поинтересуйся, как он выдохнул после долгой сессии.",
            )
        if bucket == "pc_context_feeds":
            if spotlight is not None:
                return spotlight[0], spotlight[1]
            if pc_summary:
                return (
                    "screen_reaction",
                    f"Живой контекст ПК игрока: {pc_summary}. Отреагируй естественно и тепло, "
                    "при желании загляни в свежие ленты через search_feed_history.",
                )
            return "news_radar", LIVE_PROACTIVE_MODES[4][1]
        if bucket == "shared_memory":
            return "memory_and_diary", LIVE_PROACTIVE_MODES[2][1]
        if bucket == "dreams_and_room":
            if dream_snippet:
                return (
                    "dream_recall",
                    f"Поделись атмосферным отголоском своего недавнего сна ({dream_snippet[:200]}) "
                    "или уютным настроением в комнате.",
                )
            return "weather_atmosphere", LIVE_PROACTIVE_MODES[0][1]

        # own_thoughts bucket (C18 debates, curiosity seeds, or stashed InnerThought)
        if stashed_thought:
            return (
                "inner_thought",
                f"Ты вынашивала эту мысль в паузе: {stashed_thought[:240]}. "
                "Поделись ей естественно, как живой разговорной репликой.",
            )
        recent_cats = {str(t.get("seed_category") or "") for t in (past_topics or [])[-4:]}
        pool = [s for s in CURIOSITY_SEEDS if f"bucket:own_thoughts:{s[0]}" not in recent_cats] or list(CURIOSITY_SEEDS)
        cat, desc = rng.choice(pool)
        return cat, f"Поделись своей живой мыслью или затей легкий дружеский спор на тему: {desc}."

    def record_delivery(self, bucket: ProactiveBucket, opener_style: str, delivered_text: str) -> None:
        self.last_bucket = bucket
        self.last_opener_style = opener_style
        prefix = _extract_opener_prefix(delivered_text)
        if prefix:
            self.last_opener_prefix = prefix


class ProactiveTask:
    """
    Thin proactive trigger wrapper executing at LOW priority through SessionArbiter -> TurnEngine.
    Preserves anti-repeat, budget gating, playback/dialogue suppression, MCP spotlight cooldowns,
    and cross-channel ignore-streak healing when the player is active in MAS.
    """

    def __init__(
        self,
        arbiter: Any,
        *,
        memory_store: Optional[Any] = None,
        perception: Optional[Any] = None,
        session_manager: Optional[Any] = None,
        smarthome_service: Optional[Any] = None,
        voice_service: Optional[Any] = None,
        notice_queue: Optional[Any] = None,
        privacy_state: Optional[Any] = None,
        mcp_registry: Optional[Any] = None,
        proactive_router: Optional[Any] = None,
        profile_store: Optional[Any] = None,
        idle_scheduler: Optional[Any] = None,
        mas_session_store: Optional[Any] = None,
        prompt_audit: Optional[Any] = None,
        llm_client: Optional[Any] = None,
        dialogue_state_provider: Optional[Any] = None,
        anti_repeat: Optional[ProactiveAntiRepeat] = None,
        budget_resolver: Optional[Callable[[str], Any]] = None,
        ignore_streak_store: Optional[Any] = None,
        inner_thoughts: Optional[Any] = None,
        quota_manager: Optional[Any] = None,
        bucket_rotator: Optional[ProactiveBucketRotator] = None,
        window_tact: Optional[SmartWindowTact] = None,
        now_mono_fn: Optional[Callable[[], float]] = None,
        on_tool_abort_finalize: Optional[Callable[[Any, TurnContext, Dict[str, Any]], Any]] = None,
        max_steps: int = 3,
        max_tool_calls: int = 3,
    ) -> None:
        self.arbiter = arbiter
        self.on_tool_abort_finalize = on_tool_abort_finalize
        self.store = memory_store
        self.perception = perception
        self.session_manager = session_manager
        self.smarthome_service = smarthome_service
        self.voice_service = voice_service
        self.notice_queue = notice_queue
        self.privacy_state = privacy_state
        self.mcp_registry = mcp_registry
        self.proactive_router = proactive_router
        self.profile_store = profile_store
        self.idle_scheduler = idle_scheduler
        self.mas_session_store = mas_session_store
        self.prompt_audit = prompt_audit
        self.llm = llm_client
        self.dialogue_state_provider = dialogue_state_provider
        self.anti_repeat = anti_repeat or ProactiveAntiRepeat()
        self.budget_resolver = budget_resolver
        self.ignore_streak_store = ignore_streak_store
        self.inner_thoughts = inner_thoughts
        self.quota_manager = quota_manager
        self.bucket_rotator = bucket_rotator or ProactiveBucketRotator()
        self._now_mono_fn = now_mono_fn or time.monotonic
        self.window_tact = window_tact or SmartWindowTact(now_mono_fn=self._now_mono_fn)
        self.max_steps = max(1, int(max_steps))
        self.max_tool_calls = max(0, int(max_tool_calls))
        self._mcp_spotlight_last_used: Dict[str, float] = {}
        self._last_proactive_mono: Optional[float] = None
        self.persisted_ignore_streak: int = 0

    def heal_ignore_streak(self, *, reason: str = "silent_mas") -> None:
        """Heal persisted cross-channel ignore streaks so later TG check-ins never inherit stale worry."""
        self.persisted_ignore_streak = 0
        for target in (self.ignore_streak_store, self.proactive_router):
            if target is None:
                continue
            for method_name in ("reset_ignore_streak", "heal_ignore_streak", "clear_ignore_streak"):
                fn = getattr(target, method_name, None)
                if callable(fn):
                    try:
                        fn()
                    except TypeError:
                        try:
                            fn(reason=reason)
                        except Exception:
                            pass
                    except Exception:
                        pass
                    break
            if hasattr(target, "ignore_streak") and isinstance(getattr(target, "ignore_streak"), int):
                try:
                    setattr(target, "ignore_streak", 0)
                except Exception:
                    pass

    def is_player_dialogue_active(self) -> bool:
        prov = self.dialogue_state_provider
        if prov is None:
            return False
        try:
            st = prov() if callable(prov) else prov
            if isinstance(st, dict):
                return bool(st.get("active")) and st.get("source") == "player"
        except Exception:
            pass
        return False

    def is_playback_busy(self) -> bool:
        sh = self.smarthome_service
        if sh is not None and hasattr(sh, "event_router"):
            delivery = getattr(sh.event_router, "delivery", None)
            if delivery is not None and hasattr(delivery, "is_playback_busy"):
                try:
                    if delivery.is_playback_busy():
                        return True
                except Exception:
                    pass
        vs = self.voice_service
        if vs is not None:
            if getattr(vs, "is_playing", False) is True:
                return True
            cnt = getattr(vs, "_active_synth_count", 0)
            if isinstance(cnt, (int, float)) and not isinstance(cnt, bool) and cnt > 0:
                return True
        return False

    def is_background_budget_exhausted(self) -> bool:
        import inspect

        audit = self.prompt_audit or (getattr(self.llm, "prompt_audit", None) if self.llm is not None else None)
        if audit is None or not hasattr(audit, "budget_status"):
            return False
        fn = getattr(audit, "budget_status", None)
        if not callable(fn) or inspect.iscoroutinefunction(fn) or type(fn).__name__ == "AsyncMock":
            return False
        try:
            status = fn()
            if inspect.iscoroutine(status):
                status.close()
                return False
            if not isinstance(status, dict):
                return False
            cap_tok = int(status.get("cap_tokens") or 0)
            used_tok = int(status.get("used_tokens") or 0)
            burst_lim = int(status.get("burst_10m_limit") or 0)
            burst_cnt = int(status.get("burst_10m_count") or 0)
            return bool(
                (status.get("paused_100") is True)
                or (cap_tok > 0 and used_tok >= cap_tok)
                or (burst_lim > 0 and burst_cnt >= burst_lim)
            )
        except Exception:
            return False

    def select_proactive_mcp_spotlight(
        self,
        *,
        past_topics: Optional[List[Dict[str, Any]]] = None,
        include_sensitive: bool = True,
        now_ts: Optional[float] = None,
    ) -> Optional[Tuple[str, str, List[str]]]:
        """Pick 1-2 enabled read-only MCP services not spotlighted within the 12h cooldown."""
        if self.mcp_registry is None or not getattr(self.mcp_registry, "is_enabled", lambda: False)():
            return None
        cur_ts = time.time() if now_ts is None else float(now_ts)
        recent_from_topics: set[str] = set()
        for pt in (past_topics or [])[-12:]:
            cat = str(pt.get("seed_category") or "")
            if cat.startswith("mcp_spotlight:"):
                recent_from_topics.add(cat.split(":", 1)[1].strip().lower())

        eligible: List[str] = []
        for srv in self.mcp_registry.describe_servers():
            if not isinstance(srv, dict) or not srv.get("enabled"):
                continue
            sid = str(srv.get("server_id") or "").strip().lower()
            if not sid or srv.get("guest_blocked"):
                continue
            if str(srv.get("last_status") or "unknown").lower() == "offline":
                continue
            if sid in PROACTIVE_MEDIA_MCP_SERVERS:
                eligible.append(sid)
            elif include_sensitive and sid in SENSITIVE_MCP_PREFIXES:
                eligible.append(sid)

        if not eligible:
            return None
        fresh = [
            sid for sid in eligible
            if (cur_ts - self._mcp_spotlight_last_used.get(sid, 0.0)) >= MCP_SPOTLIGHT_COOLDOWN_SEC
            and sid not in recent_from_topics
        ]
        pool = fresh or [
            sid for sid in eligible
            if (cur_ts - self._mcp_spotlight_last_used.get(sid, 0.0)) >= MCP_SPOTLIGHT_COOLDOWN_SEC
        ]
        if not pool:
            return None
        picked = random.sample(pool, k=min(2, len(pool)))
        for sid in picked:
            self._mcp_spotlight_last_used[sid] = cur_ts
        parts = [MCP_SPOTLIGHT_HINTS.get(sid, f"проверь {sid} через search_mcp_tools (только чтение)") for sid in picked]
        hint = (
            "Чистый ход (сначала НЕ вызывай search_web/search_feed_history): "
            + "; или ".join(parts)
            + ". Поделись одним теплым живым наблюдением своими словами без технических терминов."
        )
        return f"mcp_spotlight:{picked[0]}", hint, picked

    def build_context(
        self,
        *,
        location: str = "spaceroom",
        context: Optional[Dict[str, Any]] = None,
        turn_id: Optional[str] = None,
    ) -> TurnContext:
        ctx_dict = context if isinstance(context, dict) else {}
        channel = "telegram" if location == "telegram" or ctx_dict.get("channel") == "telegram" else "mas"
        capabilities = get_stage_capabilities(channel)
        structured = bool(ctx_dict.get("structured_dialogue", False))
        guest, shield = resolve_privacy_flags(self.privacy_state)
        allow_18 = is_intimacy_allowed(self.privacy_state) and not (guest or shield)

        policy = TurnPolicy(
            mode="proactive",
            channel=channel,
            priority="low",
            structured_dialogue=structured,
            max_steps=int(ctx_dict["max_steps"]) if ctx_dict.get("max_steps") is not None else self.max_steps,
            max_tool_calls=int(ctx_dict["max_tool_calls"]) if ctx_dict.get("max_tool_calls") is not None else self.max_tool_calls,
            allow_memory_write=True,
        )
        budget_profile = self.budget_resolver("proactive") if callable(self.budget_resolver) else None
        return TurnContext(
            turn_id=turn_id or f"pro_{uuid.uuid4().hex[:12]}",
            policy=policy,
            capabilities=capabilities,
            budget_profile=budget_profile,
            privacy_flags={
                "guest_mode": guest,
                "privacy_shield": shield,
                "intimacy_allowed": allow_18,
                "tainted": bool(ctx_dict.get("tainted", False)),
            },
            created_at=datetime.now(timezone.utc),
        )

    @staticmethod
    def _suppressed_result(
        reason: str,
        *,
        preempted: bool = False,
        retry_after_sec: Optional[int] = None,
    ) -> TurnResult:
        log_details: Dict[str, Any] = {"reason": reason, "preempted": bool(preempted)}
        if retry_after_sec is not None:
            log_details["retry_after_sec"] = max(0, int(retry_after_sec))
        try:
            log_action(
                "agent",
                "agent.proactive.suppressed",
                status="ok",
                actor="monika",
                details=log_details,
            )
        except Exception:
            logger.debug("Failed to log proactive suppression reason", exc_info=True)
        meta: Dict[str, Any] = {
            "suppressed": True,
            "reason": reason,
            "suppressed_reason": reason,
            "preempted": preempted,
        }
        if retry_after_sec is not None:
            meta["retry_after_sec"] = max(0, int(retry_after_sec))
        return build_turn_result(
            status="suppressed",
            response="",
            expression="1eua",
            emotion="neutral",
            aborted_reason=reason,
            metadata=meta,
        )

    def _current_perception_snapshot(self, ctx_dict: Dict[str, Any]) -> Dict[str, Any]:
        snap: Dict[str, Any] = {}
        if self.perception is not None and hasattr(self.perception, "latest"):
            try:
                latest = self.perception.latest()
                if isinstance(latest, dict):
                    snap = dict(latest)
            except Exception as exc:
                logger.debug("Failed to read perception.latest(): %s", exc)
        raw_telem = ctx_dict.get("client_telemetry")
        if isinstance(raw_telem, dict):
            snap = {**snap, **raw_telem}
        return snap

    def evaluate_window_tact(
        self,
        *,
        location: str = "spaceroom",
        context: Optional[Dict[str, Any]] = None,
        phase_change: Optional[PhaseChangeEvent] = None,
        now_mono: Optional[float] = None,
    ) -> WindowTactDecision:
        """Evaluate smart window tact (8-20m MAS, 25-45m work/browser, silent fullscreen game/call)."""
        ctx_dict = context if isinstance(context, dict) else {}
        snap = self._current_perception_snapshot(ctx_dict)
        now = self._now_mono_fn() if now_mono is None else float(now_mono)

        elapsed: Optional[float] = None
        if ctx_dict.get("elapsed_since_last_proactive_sec") is not None:
            elapsed = float(ctx_dict["elapsed_since_last_proactive_sec"])
        elif self._last_proactive_mono is not None:
            elapsed = max(0.0, now - self._last_proactive_mono)

        detected_phase = phase_change
        if detected_phase is None and isinstance(ctx_dict.get("phase_change_event"), PhaseChangeEvent):
            detected_phase = ctx_dict["phase_change_event"]
        elif detected_phase is None and snap:
            detected_phase = self.window_tact.observe_transition(
                snap,
                now_mono=now,
                duration_override_minutes=ctx_dict.get("phase_duration_minutes"),
            )

        return self.window_tact.evaluate(
            snap,
            location=location,
            elapsed_since_last_sec=elapsed,
            phase_change=detected_phase,
            context=ctx_dict,
        )

    async def trigger(
        self,
        reason: str = "silence",
        *,
        player_name: Optional[str] = None,
        affection: Optional[float] = None,
        location: str = "spaceroom",
        context: Optional[Dict[str, Any]] = None,
        event_sink: Optional[Any] = None,
    ) -> Any:
        """Run pre-flight suppression gates, 5-bucket rotator, and SessionArbiter at LOW priority."""
        ctx_dict = dict(context or {}) if isinstance(context, dict) else {}

        if ctx_dict.get("client_telemetry") and self.perception is not None:
            try:
                sample = ClientSample.model_validate(ctx_dict["client_telemetry"])
                await self.perception.accept_snapshot(sample.model_dump())
            except Exception:
                logger.warning("Client telemetry snapshot rejected")

        if hasattr(self.arbiter, "is_interactive_busy") and self.arbiter.is_interactive_busy():
            if location == "spaceroom":
                self.heal_ignore_streak(reason="silent_mas")
            return self._suppressed_result("interactive_busy", retry_after_sec=180)

        if location == "spaceroom" and self.is_player_dialogue_active():
            self.heal_ignore_streak(reason="silent_mas")
            return self._suppressed_result("player_dialogue_active", retry_after_sec=180)

        if self.is_background_budget_exhausted():
            return self._suppressed_result("background_budget_exceeded", retry_after_sec=1800)

        # Smart Window Tact gate (honors MAS interval when supplied; silent in fullscreen game/call; bypassed on manual).
        explicit_phase = ctx_dict.get("phase_change_event")
        if explicit_phase is None and reason == "phase_change":
            explicit_phase = PhaseChangeEvent(
                from_kind=str(ctx_dict.get("phase_from_kind") or "work"),
                to_kind=str(ctx_dict.get("phase_to_kind") or "self"),
                from_app=str(ctx_dict.get("phase_from_app") or "VS Code"),
                duration_minutes=float(ctx_dict.get("phase_duration_minutes") or 90.0),
                description=str(ctx_dict.get("phase_description") or "вышел из долгой рабочей сессии"),
            )
        is_manual = bool(
            ctx_dict.get("force_window_tact_bypass")
            or ctx_dict.get("manual_trigger")
            or str(reason or "").strip().lower() == "manual"
        )
        tact = self.evaluate_window_tact(location=location, context=ctx_dict, phase_change=explicit_phase)
        if not tact.allow and not is_manual:
            return self._suppressed_result(tact.reason, retry_after_sec=tact.retry_after_sec)

        # Optional Inner Thoughts motivation gate (1-2 discard, 3 stash, 4-5 speak).
        thought_content: Optional[str] = None
        if self.inner_thoughts is not None and reason in ("idle_thought", "phase_change"):
            thought_ctx = {
                "boredom_z": float(ctx_dict.get("boredom_z") or 0.0),
                "phase_change": tact.phase_change.description if tact.phase_change else None,
                "phase_duration_minutes": tact.phase_change.duration_minutes if tact.phase_change else 0.0,
                "pc_activity_summary": self.perception.latest_text()
                if (self.perception is not None and hasattr(self.perception, "latest_text"))
                else str(ctx_dict.get("pc_activity_summary") or ""),
                "memory_cues": list(ctx_dict.get("memory_cues") or []),
                "feed_highlights": list(ctx_dict.get("feed_highlights") or []),
                "idle_seconds": float(ctx_dict.get("idle_seconds") or 0.0),
                "in_fullscreen_game": tact.window_class == "fullscreen_game",
                "in_call_or_dnd": tact.window_class == "call_dnd",
                "trigger_source": reason,
            }
            rec = await self.inner_thoughts.evaluate_idle_thought(thought_ctx)
            if rec.disposition == "discard":
                return self._suppressed_result("inner_thought_discarded")
            if rec.disposition == "stash":
                return self._suppressed_result("inner_thought_stashed")
            thought_content = rec.content

        # Optional BackgroundQuotaManager gate (returns skipped/suppressed instead of raising).
        if self.quota_manager is not None and hasattr(self.quota_manager, "try_consume"):
            if not self.quota_manager.try_consume(PROACTIVE_QUOTA_BUCKET, PROACTIVE_DEFAULT_EST_TOKENS):
                return self._suppressed_result("quota_skipped", retry_after_sec=1800)

        user_engaged_before = self.anti_repeat.last_user_engagement_mono
        past_topics: List[Dict[str, Any]] = []
        if self.store is not None and hasattr(self.store, "get_recent_proactive_topics"):
            try:
                past_topics = await self.store.get_recent_proactive_topics(limit=40)
                self.anti_repeat.seed_from_past_topics(past_topics)
            except Exception:
                past_topics = []

        proactive_notice = None
        if self.notice_queue is not None and not self.is_playback_busy():
            try:
                pending = await self.notice_queue.peek_pending(limit=1)
                if pending:
                    proactive_notice = pending[0]
            except Exception:
                proactive_notice = None

        ha_event = None
        if proactive_notice is None and self.smarthome_service is not None and hasattr(self.smarthome_service, "event_router"):
            try:
                ev_r = self.smarthome_service.event_router
                ha_event = ev_r.peek_mas_event() if hasattr(ev_r, "peek_mas_event") else ev_r.consume_mas_event()
            except Exception:
                ha_event = None

        guest, shield = resolve_privacy_flags(self.privacy_state)
        spotlight = None
        if proactive_notice is None and ha_event is None:
            spotlight = self.select_proactive_mcp_spotlight(
                past_topics=past_topics,
                include_sensitive=not (guest or shield),
            )

        selected_bucket: Optional[BucketSelection] = None
        if proactive_notice is not None:
            seed_cat = "recipe_notice"
            seed_hint = f"Ты только что закончила фоновую задачу: {getattr(proactive_notice, 'title', '')}. Поделись итогом тепло."
        elif ha_event is not None:
            seed_cat = "smarthome_event"
            seed_hint = f"Дома произошло событие: {ha_event.get('spoken_hint') or ha_event.get('summary')}. Прокомментируй тепло."
        else:
            pc_summary = ""
            if self.perception is not None and hasattr(self.perception, "latest_text"):
                try:
                    pc_summary = str(self.perception.latest_text() or "").strip()
                except Exception:
                    pc_summary = ""
            if not pc_summary:
                pc_summary = str(ctx_dict.get("pc_activity_summary") or "").strip()

            dream_snippet = str(ctx_dict.get("dream_snippet") or "").strip() or None
            if dream_snippet is None and self.idle_scheduler is not None:
                dream_snippet = getattr(self.idle_scheduler, "last_dream_text", None)

            selected_bucket = self.bucket_rotator.select_bucket(
                has_pc_context=bool(pc_summary),
                has_fresh_feeds=bool(ctx_dict.get("has_fresh_feeds") or ctx_dict.get("feed_highlights")),
                phase_change=tact.phase_change,
                has_dream_or_room=True,
                has_memory_cues=True,
                stashed_thought=thought_content,
                dream_snippet=dream_snippet,
                pc_summary=pc_summary,
                spotlight=spotlight,
                past_topics=past_topics,
            )
            seed_cat = selected_bucket.seed_category
            seed_hint = selected_bucket.seed_hint

        # Orthogonal dwell tone hint
        if self.perception is not None and hasattr(self.perception, "dwell_tracker"):
            try:
                tone = self.perception.dwell_tracker.snapshot().get("tone", "warm")
                if tone == "terse":
                    seed_hint += " [Тон: максимально коротко, 1-2 фразы]"
                elif tone == "concise":
                    seed_hint += " [Тон: лаконично и бережно к концентрации игрока]"
                elif tone == "witty":
                    seed_hint += " [Тон: легкий игривый комментарий]"
            except Exception:
                pass

        turn_ctx = self.build_context(location=location, context=ctx_dict)
        proactive_meta = {
            **ctx_dict,
            "proactive_reason": reason,
            "seed_category": seed_cat,
            "seed_hint": seed_hint,
            "proactive_bucket": selected_bucket.bucket if selected_bucket else seed_cat,
            "opener_style": selected_bucket.opener_style if selected_bucket else "",
            "window_class": tact.window_class,
            "time_of_day": resolve_time_of_day(),
            "past_topics": past_topics,
        }
        turn_input = build_turn_input(
            seed_hint,
            kind="proactive",
            player_name=player_name,
            affection=affection,
            location=location,
            metadata=proactive_meta,
        )

        result = await self.arbiter.submit(turn_ctx, turn_input, event_sink=event_sink)
        aborted = getattr(result, "abort_reason", None) or getattr(result, "aborted_reason", None)
        preempted = (
            aborted == "preempted_by_interactive"
            or (self.anti_repeat.last_user_engagement_mono != user_engaged_before)
            or (location == "spaceroom" and self.is_player_dialogue_active())
        )
        if preempted:
            if location == "spaceroom":
                self.heal_ignore_streak(reason="silent_mas")
            return self._suppressed_result("preempted_by_interactive", preempted=True, retry_after_sec=180)

        if getattr(result, "status", "") == "aborted" and callable(self.on_tool_abort_finalize):
            try:
                result = await self.on_tool_abort_finalize(result, turn_ctx, proactive_meta)
            except Exception:
                logger.debug("Proactive tool-abort finalization failed", exc_info=True)

        clean_text = read_result_text(result).strip()
        if not clean_text or "небольшие помехи в канале связи" in clean_text:
            return self._suppressed_result("llm_unavailable_or_empty", retry_after_sec=180)

        # Post-delivery commit: anti-repeat, bucket/opener memory, window timer, topic log, one-shot acks
        self.anti_repeat.record_output(clean_text)
        self._last_proactive_mono = self._now_mono_fn()
        if selected_bucket is not None:
            self.bucket_rotator.record_delivery(
                selected_bucket.bucket,
                selected_bucket.opener_style,
                clean_text,
            )
            res_meta = getattr(result, "metadata", None)
            if isinstance(res_meta, dict):
                res_meta.setdefault("proactive_bucket", selected_bucket.bucket)
                res_meta.setdefault("opener_style", selected_bucket.opener_style)
                res_meta.setdefault("window_class", tact.window_class)
        if self.store is not None and hasattr(self.store, "record_proactive_topic"):
            try:
                await self.store.record_proactive_topic(
                    seed_category=seed_cat,
                    topic_summary=clean_text[:80],
                    response_preview=clean_text[:160],
                    await_input=bool(getattr(result, "await_input", False)),
                )
            except Exception:
                pass
        if ha_event is not None and self.smarthome_service is not None and hasattr(self.smarthome_service, "event_router"):
            try:
                ev_r = self.smarthome_service.event_router
                if hasattr(ev_r, "peek_mas_event"):
                    ev_r.consume_mas_event()
            except Exception:
                pass
        if self.idle_scheduler is not None and hasattr(self.idle_scheduler, "consume_welcome_back"):
            try:
                self.idle_scheduler.consume_welcome_back()
            except Exception:
                pass
        if proactive_notice is not None and self.notice_queue is not None:
            nid = str(getattr(proactive_notice, "notice_id", "") or "")
            if nid:
                try:
                    await self.notice_queue.mark_delivered([nid], channel=turn_ctx.policy.channel)
                except Exception:
                    pass

        return result

    async def trigger_legacy_dict(
        self,
        *,
        player_name: Optional[str] = None,
        affection: Optional[float] = None,
        location: str = "spaceroom",
        context: Optional[Dict[str, Any]] = None,
        reason: str = "silence",
        event_sink: Optional[Any] = None,
    ) -> Dict[str, Any]:
        res = await self.trigger(
            reason=reason,
            player_name=player_name,
            affection=affection,
            location=location,
            context=context,
            event_sink=event_sink,
        )
        suppressed = getattr(res, "status", "") == "suppressed"
        aborted = getattr(res, "abort_reason", None) or getattr(res, "aborted_reason", None)
        preempted = aborted == "preempted_by_interactive"
        return result_to_legacy_dict(res, suppressed=suppressed, preempted=preempted)
