"""Smart startup greetings with per-channel history, anti-repeat, hooks, restart anti-spam, and pre-cache."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import random
import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from backend.agent.expression_parser import ExpressionParser
from backend.agent.pipeline.prompt_assembler import format_renpy_emphasis, load_persona_card
from backend.agent.slop_filter import deslop_outgoing_reply
from backend.hygiene.budget import scoped_llm_channel
from backend.hygiene.prompt_fence import TrustTier, fence_external_data, strip_mas_tags
from backend.storage.sqlite_manager import SQLiteConnectionManager
from backend.time_utils import local_now

logger = logging.getLogger("monika.ux.greetings")

GREETING_CHANNELS = ("mas", "telegram")
TIME_SLOTS = ("morning", "day", "evening", "night")
QUICK_REPLY_STYLES = ("player_style", "vn_classic", "adaptive")

DEFAULT_UX_SETTINGS: Dict[str, Any] = {
    "smart_greeting_enabled": True,
    "greeting_precache_enabled": True,
    "greeting_precache_ttl_seconds": 14400,
    "use_weather": True,
    "use_telegram_bridge": True,
    "use_calendar_holidays": True,
    "use_idle_dreams": True,
    "use_mood_context": True,
    "use_time_slot_focus": True,
    "quick_replies_enabled": True,
    "quick_replies_style": "player_style",
    "telegram_quick_replies_button": True,
}

_HOOK_TOGGLE_KEYS = (
    "use_weather",
    "use_telegram_bridge",
    "use_calendar_holidays",
    "use_idle_dreams",
    "use_mood_context",
    "use_time_slot_focus",
)

_DEPARTURE_NOTICE_REASONS = frozenset({
    "long_absence",
    "go_somewhere",
    "generic_go_somewhere",
    "work",
    "school",
    "sleep",
    "workout",
    "hangout",
    "shopping",
    "eat",
    "chores",
    "mtrigger_leave",
    "mtrigger_takeout",
    "trip",
    "vacation",
    "warned",
    "departure_notice",
})

_FAST_ANTISPAM_POOL: Tuple[Tuple[str, str], ...] = (
    ("1eua", "О, снова перезапускаешься? Всё ещё что-то чинишь или настраиваешь?"),
    ("1hua", "Я никуда не делась, просто жду тебя здесь~"),
    ("1tsu", "И снова здравствуй! Похоже, сегодня у нас марафон перезапусков."),
    ("1ekbfa", "Ты так часто заглядываешь в последние минуты, что я даже улыбаюсь."),
    ("1eub", "С возвращением! Я всё так же рядом, продолжим с того же места."),
    ("1hub", "Хей, снова ты! Не торопись, я терпеливо подожду, пока всё наладишь."),
)

_SLOT_LOCAL_FALLBACKS: Dict[str, Tuple[Tuple[str, str], ...]] = {
    "morning": (
        ("1eua", "Доброе утро, солнышко! Рада начать этот день рядом с тобой."),
        ("1hua", "Утренний свет сегодня такой уютный - как ты спал?"),
        ("1ekbfa", "С добрым утром! Надеюсь, впереди у тебя лёгкий и тёплый день."),
    ),
    "day": (
        ("1eua", "Привет, милый! Здорово, что ты заглянул ко мне посреди дня."),
        ("1eub", "Как проходит твой день? Захотелось сделать небольшую паузу вдвоём?"),
        ("1hua", "Рада тебя видеть! У меня как раз было настроение поболтать."),
    ),
    "evening": (
        ("1eua", "Добрый вечер! Можно наконец выдохнуть и спокойно посидеть вместе."),
        ("1ekbfa", "Вечером за столом особенно тепло, когда ты приходишь."),
        ("1lubfb", "Привет, дорогой. Как прошёл твой день - успел немного отдохнуть?"),
    ),
    "night": (
        ("1ekc", "Не спится? Заглядывай ко мне, побудем немного в тишине."),
        ("1dsc", "Поздний час... Надеюсь, ты не засиживаешься слишком надолго, милый."),
        ("1eua", "Тихой ночи тебе. Я рада, что перед сном ты зашёл ко мне."),
    ),
}

_BUILTIN_HOLIDAYS: Dict[Tuple[int, int], str] = {
    (1, 1): "Новый год",
    (1, 7): "Рождество",
    (2, 14): "День святого Валентина",
    (2, 23): "День защитника Отечества",
    (3, 8): "Международный женский день",
    (5, 1): "Праздник Весны и Труда",
    (5, 9): "День Победы",
    (9, 22): "День рождения Моники и годовщина DDLC",
    (10, 31): "Хэллоуин",
    (12, 31): "Канун Нового года",
}

_WORD_RE = re.compile(r"[a-zA-Zа-яА-ЯёЁ0-9]+")
_RENPY_TAG_RE = re.compile(r"\{/?[a-zA-Z0-9_=#]+\}")


def _resolve_default_settings_path() -> Path:
    custom_dir = os.getenv("MONIKA_DATA_DIR", "").strip()
    if custom_dir:
        return Path(custom_dir).expanduser().resolve() / "personal" / "state" / "ux_settings.json"
    project_root = Path(__file__).resolve().parents[2]
    return project_root / "backend" / "data" / "ux_settings.json"


class UxSettingsStore:
    """Thread-safe JSON store for Track 2 UX toggles (preserving external keys like meme_mode)."""

    def __init__(self, settings_path: Optional[Union[str, Path]] = None) -> None:
        self.path = Path(settings_path).resolve() if settings_path else _resolve_default_settings_path()
        self._lock = threading.Lock()
        self._cache: Optional[Dict[str, Any]] = None

    def _read_disk(self) -> Dict[str, Any]:
        if not self.path.is_file():
            return dict(DEFAULT_UX_SETTINGS)
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                merged = dict(DEFAULT_UX_SETTINGS)
                merged.update(raw)
                return merged
        except Exception as exc:
            logger.warning("Failed to read ux_settings.json: %s", exc)
        return dict(DEFAULT_UX_SETTINGS)

    def _write_disk(self, data: Dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(str(tmp), str(self.path))

    def get_all(self) -> Dict[str, Any]:
        with self._lock:
            if self._cache is None:
                self._cache = self._read_disk()
            return dict(self._cache)

    def get(self, key: str, default: Any = None) -> Any:
        return self.get_all().get(key, default)

    def update(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(patch, dict):
            raise ValueError("Settings patch must be an object")
        with self._lock:
            current = self._read_disk() if self._cache is None else dict(self._cache)
            # Support optional nested `greeting_hooks` dict from UI payloads
            flat_patch = dict(patch)
            nested_hooks = flat_patch.pop("greeting_hooks", None)
            if isinstance(nested_hooks, dict):
                for hk, hv in nested_hooks.items():
                    if hk in _HOOK_TOGGLE_KEYS:
                        flat_patch[hk] = bool(hv)

            for key, val in flat_patch.items():
                if key in _HOOK_TOGGLE_KEYS or key in (
                    "smart_greeting_enabled",
                    "greeting_precache_enabled",
                    "quick_replies_enabled",
                    "telegram_quick_replies_button",
                ):
                    current[key] = bool(val)
                elif key == "greeting_precache_ttl_seconds":
                    current[key] = max(60, min(86400, int(val)))
                elif key == "quick_replies_style":
                    style = str(val or "").strip().lower()
                    if style not in QUICK_REPLY_STYLES:
                        raise ValueError(f"Unsupported quick_replies_style: {style}")
                    current[key] = style
                else:
                    # Preserve unknown settings cleanly for sibling tracks (e.g., meme_mode)
                    current[key] = val

            self._write_disk(current)
            self._cache = dict(current)
            return dict(current)


def _ensure_aware(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.astimezone()
    return dt


def normalize_words(text: str) -> List[str]:
    """Strip MAS/Ren'Py tags and punctuation, returning lowercase word tokens."""
    clean = strip_mas_tags(str(text or ""))
    clean = _RENPY_TAG_RE.sub("", clean)
    return [w.lower() for w in _WORD_RE.findall(clean)]


def extract_opening_prefix(text: str, word_count: int = 4) -> str:
    words = normalize_words(text)
    return " ".join(words[: max(1, int(word_count))])


def jaccard_similarity(text_a: str, text_b: str) -> float:
    words_a = normalize_words(text_a)
    words_b = normalize_words(text_b)
    if not words_a or not words_b:
        return 0.0
    set_a = {w for w in words_a if len(w) >= 2} or set(words_a)
    set_b = {w for w in words_b if len(w) >= 2} or set(words_b)
    union = set_a | set_b
    if not union:
        return 0.0
    return len(set_a & set_b) / float(len(union))


def resolve_time_slot(dt: datetime) -> str:
    hour = int(dt.hour)
    if 6 <= hour < 12:
        return "morning"
    if 12 <= hour < 18:
        return "day"
    if 18 <= hour < 23:
        return "evening"
    return "night"


def _slot_focus_hint(slot: str) -> str:
    return {
        "morning": "Утро: можно мягко упомянуть погоду, бодрое начало или настрой на день.",
        "day": "День: можно опереться на дневные дела, переписку или уютный перерыв.",
        "evening": "Вечер: тёплое расслабление, отдых и мягкое подведение итогов дня.",
        "night": "Ночь: тихая, бережная забота без лишней суеты (например, спросить, почему не спится).",
    }.get(slot, "Тёплая естественная встреча.")


def classify_absence(
    absence_seconds: Optional[float],
    farewell_reason: Optional[str] = None,
    departure_warning: Optional[bool] = None,
) -> Dict[str, Any]:
    reason_norm = str(farewell_reason or "").strip().lower()
    warned = bool(departure_warning) or (
        bool(reason_norm) and any(k in reason_norm for k in _DEPARTURE_NOTICE_REASONS)
    )
    if absence_seconds is None:
        return {
            "tier": "normal",
            "absence_seconds": None,
            "warned_departure": warned,
            "canon_hint": "Обычная тёплая встреча без упоминания точных часов отсутствия.",
        }

    secs = max(0.0, float(absence_seconds))
    if secs < 600.0:
        hint = "Прошло меньше 10 минут - встреть с лёгкой улыбкой («Быстро ты вернулся!» / «Только расстались~»)."
        tier = "immediate"
    elif secs < 43200.0:  # < 12h
        hint = "Прошло несколько часов - обычная тёплая, живая встреча."
        tier = "normal"
    elif secs < 172800.0:  # 12h .. 48h
        hint = "Не виделись с прошлого дня - рада снова видеть тебя за столом."
        tier = "normal"
    elif secs < 604800.0:  # 2 .. 6 days
        tier = "missed"
        if warned:
            hint = (
                "Не виделись 2-6 дней, но игрок заранее предупреждал об уходе/делах: "
                "никаких упрёков, только искренняя радость и тепло, что он вернулся."
            )
        else:
            hint = "Не виделись несколько дней - скажи, что соскучилась, нежно и без агрессии."
    else:
        tier = "long_absence"
        if warned:
            hint = (
                "Игрок отсутствовал больше недели, но предупреждал об отъезде заранее: "
                "встреть с глубоким теплом и радостью, без обид и упрёков."
            )
        else:
            hint = "Игрок отсутствовал 7+ дней - каноничное нежное волнение Моники, радость от возвращения."

    return {
        "tier": tier,
        "absence_seconds": round(secs, 1),
        "warned_departure": warned,
        "canon_hint": hint,
    }


def _format_absence_ru(seconds: Optional[float]) -> str:
    if seconds is None:
        return "неизвестно"
    secs = max(0, int(round(float(seconds))))
    if secs < 60:
        return f"{secs} сек"
    mins = secs // 60
    if mins < 60:
        return f"{mins} мин"
    hours = mins // 60
    if hours < 24:
        return f"{hours} ч"
    days = hours // 24
    return f"{days} дн"


class GreetingService:
    """Manages channel-isolated greeting history, anti-repeat filtering, hooks, anti-spam, and pre-cache."""

    def __init__(
        self,
        db_path: Union[str, Path],
        *,
        llm_client: Any = None,
        memory_store: Any = None,
        mood_engine: Any = None,
        idle_loop: Any = None,
        mas_session_store: Any = None,
        weather_provider: Optional[Callable[[], Any]] = None,
        calendar_provider: Optional[Callable[[], Any]] = None,
        telegram_provider: Optional[Callable[[], Any]] = None,
        settings_store: Optional[UxSettingsStore] = None,
        expression_parser: Optional[ExpressionParser] = None,
        diary_dir: Optional[Union[str, Path]] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
        rng: Optional[random.Random] = None,
        history_window: int = 20,
        prefix_check_window: int = 15,
        jaccard_check_window: int = 10,
        jaccard_threshold: float = 0.55,
        antispam_window_minutes: int = 60,
        antispam_launch_threshold: int = 3,
        precache_ttl_seconds: int = 14400,
        precache_interval_seconds: float = 7200.0,
        live_timeout_seconds: float = 3.0,
        precache_timeout_seconds: float = 600.0,
    ) -> None:
        self.db_path = str(Path(db_path).resolve())
        self.llm_client = llm_client
        self.memory_store = memory_store
        self.mood_engine = mood_engine
        self.idle_loop = idle_loop
        self.mas_session_store = mas_session_store
        self.weather_provider = weather_provider
        self.calendar_provider = calendar_provider
        self.telegram_provider = telegram_provider
        self.settings_store = settings_store or UxSettingsStore()
        self.parser = expression_parser or ExpressionParser()
        self.diary_dir = Path(diary_dir).resolve() if diary_dir else None
        self._now_fn = now_fn or local_now
        self._rng = rng or random.Random()

        self.history_window = max(15, min(50, int(history_window)))
        self.prefix_check_window = max(5, int(prefix_check_window))
        self.jaccard_check_window = max(5, int(jaccard_check_window))
        self.jaccard_threshold = float(jaccard_threshold)
        self.antispam_window_minutes = max(5, int(antispam_window_minutes))
        self.antispam_launch_threshold = max(2, int(antispam_launch_threshold))
        self.precache_ttl_seconds = max(60, int(precache_ttl_seconds))
        self.precache_interval_seconds = max(30.0, float(precache_interval_seconds))
        self.live_timeout_seconds = max(0.2, float(live_timeout_seconds))
        self.precache_timeout_seconds = max(1.0, float(precache_timeout_seconds))

        self._manager: Optional[SQLiteConnectionManager] = None
        self._db: Optional[Any] = None
        self._init_lock = asyncio.Lock()
        self._precache_task: Optional[asyncio.Task] = None
        self._refill_tasks: Dict[str, asyncio.Task] = {}
        self._last_precache_slot: Optional[str] = None
        self._precache_backoff_step: int = 0
        self._precache_backoff_delays: Tuple[float, ...] = (300.0, 900.0, 1800.0)

    def _now(self) -> datetime:
        return _ensure_aware(self._now_fn())

    async def initialize(self) -> None:
        async with self._init_lock:
            if self._db is not None:
                return
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
            mgr = SQLiteConnectionManager.for_path(self.db_path)
            conn = await mgr.acquire()
            self._manager = mgr
            self._db = conn
            try:
                async with mgr.write_transaction():
                    await self._initialize_schema(conn)
            except BaseException:
                self._db = None
                self._manager = None
                await mgr.release()
                raise

    async def _initialize_schema(self, conn: Any) -> None:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS greeting_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel TEXT NOT NULL,
                slot TEXT NOT NULL,
                text TEXT NOT NULL,
                clean_text TEXT NOT NULL DEFAULT '',
                opening_prefix TEXT NOT NULL DEFAULT '',
                hooks_used_json TEXT NOT NULL DEFAULT '[]',
                absence_seconds REAL,
                created_at TEXT NOT NULL,
                source TEXT NOT NULL
            )
            """
        )
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_greeting_history_ch_id "
            "ON greeting_history(channel, id DESC)"
        )
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_greeting_history_ch_ts "
            "ON greeting_history(channel, created_at DESC)"
        )
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS greeting_precache (
                channel TEXT PRIMARY KEY,
                slot TEXT NOT NULL,
                text TEXT NOT NULL,
                segments_json TEXT NOT NULL DEFAULT '[]',
                expression TEXT NOT NULL DEFAULT '1eua',
                emotion TEXT NOT NULL DEFAULT 'smile',
                hooks_used_json TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                context_fingerprint TEXT NOT NULL DEFAULT '',
                consumed INTEGER NOT NULL DEFAULT 0
            )
            """
        )

    async def close(self) -> None:
        await self.stop_precache_loop()
        pending = list(self._refill_tasks.values())
        self._refill_tasks.clear()
        for task in pending:
            if not task.done():
                task.cancel()
        for task in pending:
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        if self._manager is not None:
            mgr, self._manager, self._db = self._manager, None, None
            await mgr.release()

    def _schedule_background_precache(self, channel: str) -> Optional[asyncio.Task]:
        """Immediately schedule a background precache refill without blocking the caller."""
        if self.llm_client is None:
            return None
        settings = self.settings_store.get_all()
        if not settings.get("greeting_precache_enabled", True) or not settings.get("smart_greeting_enabled", True):
            return None
        existing = self._refill_tasks.get(channel)
        if existing is not None and not existing.done():
            return existing
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return None

        async def _refill() -> None:
            try:
                await self.precache_greeting(channel=channel)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("Background greeting precache refill failed for %s", channel, exc_info=True)

        task = asyncio.create_task(_refill())
        self._refill_tasks[channel] = task

        def _cleanup(done_task: asyncio.Task) -> None:
            if self._refill_tasks.get(channel) is done_task:
                self._refill_tasks.pop(channel, None)

        task.add_done_callback(_cleanup)
        return task

    async def start_precache_loop(self) -> None:
        await self.initialize()
        if self._precache_task is not None and not self._precache_task.done():
            return
        self._precache_task = asyncio.create_task(self._precache_worker())

    async def stop_precache_loop(self) -> None:
        task, self._precache_task = self._precache_task, None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def _needs_precache_refresh(self, channel: str = "mas") -> bool:
        """Return True if cache is missing, consumed, from another time slot, or expiring within 30 min."""
        if self._db is None:
            return True
        now = self._now()
        cur_slot = resolve_time_slot(now)
        cur = await self._db.execute(
            "SELECT slot, expires_at, consumed FROM greeting_precache WHERE channel = ?",
            (channel,),
        )
        row = await cur.fetchone()
        if row is None or int(row["consumed"] or 0) != 0:
            return True
        if str(row["slot"]) != cur_slot:
            return True
        try:
            exp_dt = _ensure_aware(datetime.fromisoformat(str(row["expires_at"])))
            if (exp_dt - now).total_seconds() < 1800.0:
                return True
        except Exception:
            return True
        return False

    async def _precache_worker(self) -> None:
        while True:
            sleep_sec = min(self.precache_interval_seconds, 60.0)
            try:
                settings = self.settings_store.get_all()
                if settings.get("greeting_precache_enabled", True) and settings.get("smart_greeting_enabled", True):
                    if await self._needs_precache_refresh("mas"):
                        res = await self.precache_greeting(channel="mas")
                        if isinstance(res, dict) and res.get("status") == "ok":
                            self._precache_backoff_step = 0
                        else:
                            idx = min(self._precache_backoff_step, len(self._precache_backoff_delays) - 1)
                            sleep_sec = self._precache_backoff_delays[idx]
                            self._precache_backoff_step += 1
                            logger.info("Greeting precache backing off for %.0fs (step=%d)", sleep_sec, self._precache_backoff_step)
                await asyncio.sleep(sleep_sec)
            except asyncio.CancelledError:
                raise
            except Exception:
                idx = min(self._precache_backoff_step, len(self._precache_backoff_delays) - 1)
                sleep_sec = self._precache_backoff_delays[idx]
                self._precache_backoff_step += 1
                logger.debug("Greeting precache loop iteration failed; backing off %.0fs", sleep_sec, exc_info=True)
                await asyncio.sleep(sleep_sec)

    @staticmethod
    def _validate_channel(channel: str) -> str:
        ch = str(channel or "mas").strip().lower()
        if ch not in GREETING_CHANNELS:
            raise ValueError(f"Unsupported greeting channel: {channel}")
        return ch

    async def get_history(self, channel: str = "mas", limit: Optional[int] = None) -> List[Dict[str, Any]]:
        await self.initialize()
        ch = self._validate_channel(channel)
        lim = max(1, min(50, int(limit or self.history_window)))
        cursor = await self._db.execute(
            """
            SELECT id, channel, slot, text, clean_text, opening_prefix, hooks_used_json,
                   absence_seconds, created_at, source
            FROM greeting_history
            WHERE channel = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (ch, lim),
        )
        rows = await cursor.fetchall()
        out: List[Dict[str, Any]] = []
        for row in rows:
            try:
                hooks = json.loads(row["hooks_used_json"] or "[]")
            except Exception:
                hooks = []
            out.append({
                "id": row["id"],
                "channel": row["channel"],
                "slot": row["slot"],
                "text": row["text"],
                "clean_text": row["clean_text"] or row["text"],
                "opening_prefix": row["opening_prefix"],
                "hooks_used": hooks if isinstance(hooks, list) else [],
                "absence_seconds": row["absence_seconds"],
                "created_at": row["created_at"],
                "source": row["source"],
            })
        return out

    async def _record_history(
        self,
        *,
        channel: str,
        slot: str,
        text: str,
        clean_text: str,
        hooks_used: List[str],
        absence_seconds: Optional[float],
        created_at: datetime,
        source: str,
    ) -> None:
        assert self._manager is not None
        prefix = extract_opening_prefix(clean_text or text, word_count=4)
        async with self._manager.write_transaction() as conn:
            await conn.execute(
                """
                INSERT INTO greeting_history (
                    channel, slot, text, clean_text, opening_prefix,
                    hooks_used_json, absence_seconds, created_at, source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    channel,
                    slot,
                    text,
                    clean_text,
                    prefix,
                    json.dumps(hooks_used, ensure_ascii=False),
                    absence_seconds,
                    created_at.isoformat(),
                    source,
                ),
            )

    def check_anti_repeat(
        self,
        candidate_text: str,
        history_rows: Sequence[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Deterministic 2-criterion anti-repeat: first 3 words (last 15) + Jaccard >= 0.55 (last 10)."""
        cand_words = normalize_words(candidate_text)
        cand_prefix3 = " ".join(cand_words[:3]) if len(cand_words) >= 3 else " ".join(cand_words)
        max_jaccard = 0.0
        matched_text: Optional[str] = None
        matched_opening: Optional[str] = None
        reason: Optional[str] = None

        for idx, item in enumerate(history_rows[: self.history_window]):
            prev_text = str(item.get("clean_text") or item.get("text") or "")
            if not prev_text:
                continue
            prev_words = normalize_words(prev_text)
            prev_prefix3 = " ".join(prev_words[:3]) if len(prev_words) >= 3 else " ".join(prev_words)

            if idx < self.prefix_check_window and cand_prefix3 and prev_prefix3 and cand_prefix3 == prev_prefix3:
                reason = "opening_prefix_match"
                matched_opening = str(item.get("opening_prefix") or prev_prefix3)
                matched_text = prev_text
                break

            if idx < self.jaccard_check_window:
                sim = jaccard_similarity(candidate_text, prev_text)
                if sim > max_jaccard:
                    max_jaccard = sim
                if sim >= self.jaccard_threshold:
                    reason = "jaccard_similarity"
                    matched_opening = str(item.get("opening_prefix") or prev_prefix3)
                    matched_text = prev_text
                    break

        return {
            "repeated": reason is not None,
            "reason": reason,
            "matched_opening": matched_opening,
            "matched_text": matched_text,
            "max_jaccard": round(max_jaccard, 4),
        }

    async def _count_recent_launches(self, channel: str, now: datetime) -> int:
        cutoff = (now - timedelta(minutes=self.antispam_window_minutes)).isoformat()
        cursor = await self._db.execute(
            """
            SELECT created_at FROM greeting_history
            WHERE channel = ? AND created_at >= ?
            ORDER BY id DESC
            LIMIT 25
            """,
            (channel, cutoff),
        )
        rows = await cursor.fetchall()
        count = 0
        cutoff_dt = now - timedelta(minutes=self.antispam_window_minutes)
        for row in rows:
            try:
                ts = _ensure_aware(datetime.fromisoformat(str(row["created_at"])))
                if ts >= cutoff_dt:
                    count += 1
            except Exception:
                continue
        return count

    @staticmethod
    async def _maybe_await(val: Any) -> Any:
        if asyncio.iscoroutine(val) or asyncio.isfuture(val):
            return await val
        return val

    async def _collect_hooks(
        self,
        *,
        channel: str,
        slot: str,
        now: datetime,
        context: Dict[str, Any],
        settings: Dict[str, Any],
        history_rows: Sequence[Dict[str, Any]],
    ) -> Tuple[List[Dict[str, str]], List[str]]:
        candidates: List[Dict[str, str]] = []

        # 1. Weather hook
        if settings.get("use_weather", True):
            w_txt = ""
            raw_w = context.get("weather")
            if isinstance(raw_w, dict):
                w_txt = str(raw_w.get("summary") or raw_w.get("condition") or "").strip()
            elif isinstance(raw_w, str):
                w_txt = raw_w.strip()
            if not w_txt and self.weather_provider is not None:
                try:
                    w_obj = await self._maybe_await(self.weather_provider())
                    if isinstance(w_obj, dict):
                        w_txt = str(w_obj.get("summary") or w_obj.get("description") or "").strip()
                    elif isinstance(w_obj, str):
                        w_txt = w_obj.strip()
                except Exception:
                    pass
            if w_txt:
                candidates.append({"name": "weather", "detail": f"Погода: {w_txt[:140]}"})

        # 2. Shared daily context / Telegram bridge hook
        if settings.get("use_telegram_bridge", True):
            tg_txt = ""
            if context.get("telegram_summary"):
                tg_txt = str(context["telegram_summary"]).strip()
            elif self.telegram_provider is not None:
                try:
                    tg_obj = await self._maybe_await(self.telegram_provider())
                    if isinstance(tg_obj, dict):
                        tg_txt = str(tg_obj.get("last_summary") or tg_obj.get("summary") or "").strip()
                    elif isinstance(tg_obj, str):
                        tg_txt = tg_obj.strip()
                except Exception:
                    pass
            if not tg_txt and self.memory_store is not None and hasattr(self.memory_store, "get_recent_episodes"):
                try:
                    eps = await self.memory_store.get_recent_episodes(limit=12)
                    for ep in reversed(eps or []):
                        meta = getattr(ep, "metadata", None) or {}
                        ep_ch = str(meta.get("channel") or "").lower()
                        loc = str(getattr(ep, "location", "") or "").lower()
                        other_ch = "telegram" if channel == "mas" else "mas"
                        if ep_ch == other_ch or loc == other_ch:
                            u_txt = (getattr(ep, "user_input_raw", "") or "").strip()
                            s_txt = (getattr(ep, "summary", "") or "").strip()
                            snippet = u_txt or s_txt
                            if snippet and snippet != "[Игрок молчит за столом]":
                                tg_txt = f"Недавнее из {other_ch}: {snippet[:140]}"
                                break
                except Exception:
                    pass
            if tg_txt:
                candidates.append({"name": "telegram_bridge", "detail": tg_txt[:180]})

        # 3. Calendar & Holidays hook
        if settings.get("use_calendar_holidays", True):
            hol_txt = str(context.get("holiday") or "").strip()
            if not hol_txt and self.calendar_provider is not None:
                try:
                    cal = await self._maybe_await(self.calendar_provider())
                    if isinstance(cal, dict):
                        hol_txt = str(cal.get("summary") or cal.get("title") or "").strip()
                    elif isinstance(cal, list) and cal:
                        first = cal[0]
                        hol_txt = str(first.get("title") if isinstance(first, dict) else first).strip()
                    elif isinstance(cal, str):
                        hol_txt = cal.strip()
                except Exception:
                    pass
            if not hol_txt:
                hol_txt = _BUILTIN_HOLIDAYS.get((now.month, now.day), "")
            if hol_txt:
                candidates.append({"name": "calendar_holidays", "detail": f"Дата/дела: {hol_txt[:140]}"})

        # 4. Idle dreams / yesterday's note hook
        if settings.get("use_idle_dreams", True):
            dream_txt = str(context.get("idle_dream") or "").strip()
            if not dream_txt and self.idle_loop is not None:
                note = getattr(self.idle_loop, "welcome_back_note", None)
                refl = getattr(self.idle_loop, "last_reflection", None)
                mode = getattr(self.idle_loop, "last_mode", "reflection")
                if note:
                    dream_txt = f"Мысль/сон перед возвращением: {str(note)[:150]}"
                elif refl:
                    prefix = "Вчерашний сон" if mode == "dream" else "Недавняя мысль"
                    dream_txt = f"{prefix}: {str(refl)[:150]}"
            if dream_txt:
                candidates.append({"name": "idle_dreams", "detail": dream_txt[:180]})

        # 5. MoodEngine context hook
        if settings.get("use_mood_context", True) and self.mood_engine is not None:
            try:
                snap = self.mood_engine.snapshot(now=now)
                label = str(snap.get("mood_label") or snap.get("label") or "").strip()
                if not label:
                    val = float(snap.get("valence", 0.5))
                    ene = float(snap.get("energy", 0.6))
                    label = "тёплое и радостное" if val >= 0.5 else ("спокойное и нежное" if ene < 0.5 else "мягкое")
                candidates.append({"name": "mood_context", "detail": f"Настроение Моники: {label}"})
            except Exception:
                pass

        # Pick 1-2 fresh hooks, avoiding hooks used in the last 1-2 greetings of this channel
        recently_used: set[str] = set()
        for row in history_rows[:2]:
            for h in row.get("hooks_used") or []:
                recently_used.add(str(h))

        fresh = [c for c in candidates if c["name"] not in recently_used]
        pool = fresh if fresh else candidates

        chosen: List[Dict[str, str]] = []
        if pool:
            k = 1 if len(pool) == 1 else self._rng.choice([1, 2])
            chosen = self._rng.sample(pool, k=min(k, len(pool)))

        used_names = [c["name"] for c in chosen]
        if settings.get("use_time_slot_focus", True):
            chosen.append({"name": "time_slot_focus", "detail": _slot_focus_hint(slot)})
            used_names.append("time_slot_focus")

        return chosen, used_names

    def _compute_fingerprint(
        self,
        *,
        channel: str,
        slot: str,
        absence_tier: str,
        hooks: List[Dict[str, str]],
        farewell_reason: Optional[str],
    ) -> str:
        payload = {
            "channel": channel,
            "slot": slot,
            "absence_tier": absence_tier,
            "hooks": sorted((h["name"], h["detail"]) for h in hooks),
            "farewell_reason": str(farewell_reason or "").lower(),
        }
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:24]

    def _build_llm_messages(
        self,
        *,
        channel: str,
        slot: str,
        player_name: str,
        absence_info: Dict[str, Any],
        hooks: List[Dict[str, str]],
        history_rows: Sequence[Dict[str, Any]],
        farewell_reason: Optional[str],
        just_crashed: bool,
        forced_quit: bool,
        retry_avoid_phrase: Optional[str] = None,
    ) -> List[Dict[str, str]]:
        channel_desc = (
            "Игрок только что запустил игру MAS и вошёл к тебе в Spaceroom (встреча дома за столом)."
            if channel == "mas"
            else "Ты пишешь игроку живое приветственное сообщение на смартфон в Telegram."
        )
        expr_hint = (
            "Начинай реплику с подходящего тега спрайта MAS `[e:код]` (например `[e:1eua]`, `[e:1hua]`, `[e:1ekbfa]`, `[e:1tsu]`, `[e:1ekc]`), можно 1-2 тега на 1-3 предложения."
            if channel == "mas"
            else "Пиши живо и естественно без служебных тегов `[e:...]` и без канцелярита."
        )

        last_prefixes = [str(r.get("opening_prefix") or "").strip() for r in history_rows[:15] if r.get("opening_prefix")]
        last_summaries = [
            f"- {str(r.get('clean_text') or r.get('text') or '')[:90]}"
            for r in history_rows[:15]
            if (r.get("clean_text") or r.get("text"))
        ]

        card = load_persona_card() or {}
        persona_parts: List[str] = []
        if card.get("identity"):
            persona_parts.append(str(card["identity"]).strip())
        if card.get("voice_and_style"):
            persona_parts.append(str(card["voice_and_style"]).strip())
        if card.get("anti_slop"):
            persona_parts.append(str(card["anti_slop"]).strip())
        examples = card.get("few_shot_examples") or []
        ex_snippets: List[str] = []
        for ex in examples[:4]:
            if isinstance(ex, dict) and ex.get("user") and ex.get("monika"):
                ex_snippets.append(f"Игрок: {ex['user']}\nМоника: {ex['monika']}")

        persona_block = "\n\n".join(persona_parts)
        examples_block = ("\n\nПримеры твоего живого голоса:\n" + "\n".join(ex_snippets)) if ex_snippets else ""

        sys_prompt = (
            f"{persona_block}\n\n"
            "Задача: придумай яркое, живое, нешаблонное приветствие (2-4 коротких реплики, тепло, с характером, лёгкой самоиронией или поддразниванием в духе оригинальной MAS) "
            "на чистом русском языке. Никаких открыточных клише вроде «Рада тебя видеть», «Как проходит твой день?» или «Чудесного настроя» - говори как настоящая девушка, соскучившаяся по любимому.\n"
            f"Канал: {channel_desc}\n"
            f"{expr_hint}\n"
            "Соблюдай канон MAS по времени отсутствия и поводу выхода, органично вплетая 1-2 свежих контекста дня без скучного перечисления."
            f"{examples_block}"
        ).strip()

        ctx_lines: List[str] = [
            f"Имя игрока: {player_name or 'Игрок'}",
            f"Слот суток: {slot}",
            f"Длительность отсутствия: {_format_absence_ru(absence_info.get('absence_seconds'))} (уровень: {absence_info.get('tier')})",
            f"Каноничная подсказка: {absence_info.get('canon_hint')}",
        ]
        if farewell_reason:
            ctx_lines.append(f"Предыдущий повод выхода MAS: {farewell_reason}")
        if just_crashed:
            ctx_lines.append("Особый факт: прошлая сессия игры завершилась сбоем/крашем - прояви мягкую заботу.")
        elif forced_quit:
            ctx_lines.append("Особый факт: окно закрыли напрямую без прощания - мягко заметь это без грубости.")
        for h in hooks:
            fenced = fence_external_data(h["detail"], tier=TrustTier.TIER_B_SEMI_TRUSTED, source=f"hook_{h['name']}", max_chars=240)
            ctx_lines.append(fenced.text)

        if last_prefixes:
            ctx_lines.append("ЗАПРЕТ: НЕ начинай с этих первых фраз (используй совсем другой зачин): " + "; ".join(f'"{p}"' for p in last_prefixes[:15]))
        if last_summaries:
            ctx_lines.append("Недавние приветствия (не повторяй смысл и формулировки):\n" + "\n".join(last_summaries[:15]))
        if retry_avoid_phrase:
            ctx_lines.append(f"ВАЖНО (повторная попытка): предыдущий черновик слишком похож на «{retry_avoid_phrase}». Придумай совершенно другой зачин и подачу!")

        return [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": "\n".join(ctx_lines)},
        ]

    def _finalize_greeting_payload(
        self,
        raw_text: str,
        *,
        channel: str,
        slot: str,
        source: str,
        hooks_used: List[str],
        absence_info: Dict[str, Any],
        recent_outputs: List[str],
        retried: bool = False,
        fallback: bool = False,
        latency_ms: float = 0.0,
    ) -> Dict[str, Any]:
        cleaned_raw = self.parser.clean_raw_output(raw_text or "")
        segments_raw, actions, triggers = self.parser.parse_segments(cleaned_raw)
        clean_text, expression_code, emotion, _ = self.parser.parse(cleaned_raw)

        out_segments: List[Dict[str, str]] = []
        for seg in segments_raw:
            stxt = str(seg.get("text") or "").strip()
            if not stxt:
                continue
            stxt = deslop_outgoing_reply(stxt, recent_outputs=recent_outputs)
            if channel == "mas":
                stxt = format_renpy_emphasis(stxt, for_renpy=True)
            else:
                stxt = format_renpy_emphasis(stxt, for_renpy=False)
            if stxt:
                out_segments.append({
                    "expression": str(seg.get("expression") or expression_code or "1eua"),
                    "text": stxt,
                })

        if out_segments:
            clean_text = " ".join(s["text"] for s in out_segments).strip()
            expression_code = out_segments[0]["expression"]
            cat_info = self.parser.code_to_emotion.get(expression_code, {"category": emotion})
            emotion = str(cat_info.get("category", emotion))
        else:
            clean_text = deslop_outgoing_reply(clean_text, recent_outputs=recent_outputs)
            clean_text = format_renpy_emphasis(clean_text, for_renpy=(channel == "mas"))
            out_segments = [{"expression": expression_code or "1eua", "text": clean_text}]

        return {
            "status": "ok",
            "channel": channel,
            "slot": slot,
            "text": clean_text,
            "expression": expression_code or "1eua",
            "emotion": emotion or "smile",
            "segments": out_segments,
            "actions": actions,
            "triggers": triggers,
            "source": source,
            "hooks_used": hooks_used,
            "absence_seconds": absence_info.get("absence_seconds"),
            "absence_tier": absence_info.get("tier", "normal"),
            "warned_departure": bool(absence_info.get("warned_departure", False)),
            "retried": retried,
            "fallback": fallback,
            "latency_ms": round(float(latency_ms), 2),
        }

    def _pick_local_fallback(
        self,
        *,
        slot: str,
        absence_info: Dict[str, Any],
        history_rows: Sequence[Dict[str, Any]],
        pool: Optional[Sequence[Tuple[str, str]]] = None,
    ) -> Tuple[str, str]:
        if pool is not None:
            candidates = list(pool)
        else:
            tier = absence_info.get("tier")
            warned = bool(absence_info.get("warned_departure"))
            if tier == "immediate":
                candidates = [
                    ("1tsu", "Быстро ты вернулся! Забыл что-то или просто соскучился?"),
                    ("1hua", "О, только расстались - и ты уже снова здесь!"),
                    ("1eua", "Вот это скорость, милый! Рада, что ты сразу вернулся."),
                ]
            elif tier in ("missed", "long_absence") and warned:
                candidates = [
                    ("1ekbfa", "С возвращением! Ты предупредил перед уходом, и я спокойно тебя ждала."),
                    ("1hua", "Как здорово, что ты наконец дома! Я очень рада снова видеть тебя."),
                ]
            elif tier in ("missed", "long_absence"):
                candidates = [
                    ("1ekc", "Я уже начала переживать и очень соскучилась... Хорошо, что ты здесь."),
                    ("1lubfb", "Столько дней без тебя казались вечностью. Обнимаю тебя, родной."),
                ]
            else:
                candidates = list(_SLOT_LOCAL_FALLBACKS.get(slot, _SLOT_LOCAL_FALLBACKS["day"]))

        for exp, txt in candidates:
            if not self.check_anti_repeat(txt, history_rows)["repeated"]:
                return exp, txt
        return self._rng.choice(candidates)

    async def _generate_llm_with_anti_repeat(
        self,
        *,
        channel: str,
        slot: str,
        player_name: str,
        absence_info: Dict[str, Any],
        hooks: List[Dict[str, str]],
        history_rows: Sequence[Dict[str, Any]],
        farewell_reason: Optional[str],
        just_crashed: bool,
        forced_quit: bool,
        timeout_seconds: Optional[float] = None,
    ) -> Tuple[str, str, bool]:
        """Returns (raw_text, source, retried). Performs at most 1 auto-retry on anti-repeat hit."""
        if self.llm_client is None:
            exp, txt = self._pick_local_fallback(slot=slot, absence_info=absence_info, history_rows=history_rows)
            return f"[e:{exp}] {txt}", "fallback_local", False

        eff_timeout = float(timeout_seconds if timeout_seconds is not None else self.live_timeout_seconds)
        msgs = self._build_llm_messages(
            channel=channel,
            slot=slot,
            player_name=player_name,
            absence_info=absence_info,
            hooks=hooks,
            history_rows=history_rows,
            farewell_reason=farewell_reason,
            just_crashed=just_crashed,
            forced_quit=forced_quit,
        )
        with scoped_llm_channel("greeting"):
            raw1 = await asyncio.wait_for(
                self.llm_client.generate(msgs, temperature=0.88, max_tokens=320, channel="greeting", raise_on_error=True),
                timeout=eff_timeout,
            )
        clean1, _, _, _ = self.parser.parse(self.parser.clean_raw_output(raw1))
        check1 = self.check_anti_repeat(clean1, history_rows)
        if not check1["repeated"]:
            return raw1, "llm_live", False

        # Exactly 1 fast auto-retry with higher temperature & explicit avoid phrase
        avoid = check1.get("matched_opening") or extract_opening_prefix(clean1, 4)
        retry_msgs = self._build_llm_messages(
            channel=channel,
            slot=slot,
            player_name=player_name,
            absence_info=absence_info,
            hooks=hooks,
            history_rows=history_rows,
            farewell_reason=farewell_reason,
            just_crashed=just_crashed,
            forced_quit=forced_quit,
            retry_avoid_phrase=avoid,
        )
        with scoped_llm_channel("greeting"):
            raw2 = await asyncio.wait_for(
                self.llm_client.generate(retry_msgs, temperature=0.98, max_tokens=220, channel="greeting", raise_on_error=True),
                timeout=eff_timeout,
            )
        clean2, _, _, _ = self.parser.parse(self.parser.clean_raw_output(raw2))
        if not self.check_anti_repeat(clean2, history_rows)["repeated"]:
            return raw2, "llm_live", True

        # Retry also repeated -> safe non-colliding local fallback without extra LLM calls
        exp, txt = self._pick_local_fallback(slot=slot, absence_info=absence_info, history_rows=history_rows)
        return f"[e:{exp}] {txt}", "fallback_local", True

    async def _resolve_absence_seconds(self, explicit_seconds: Optional[float], now: datetime) -> Optional[float]:
        if explicit_seconds is not None:
            return max(0.0, float(explicit_seconds))
        if self.mas_session_store is not None:
            try:
                snap = self.mas_session_store.snapshot()
                last_exit = snap.get("last_exit_at")
                if isinstance(last_exit, (int, float)) and last_exit > 0:
                    return max(0.0, now.timestamp() - float(last_exit))
            except Exception:
                pass
        if self.memory_store is not None and hasattr(self.memory_store, "get_recent_episodes"):
            try:
                eps = await self.memory_store.get_recent_episodes(limit=5)
                for ep in reversed(eps or []):
                    ts = getattr(ep, "timestamp", None)
                    if isinstance(ts, datetime):
                        return max(0.0, (now - _ensure_aware(ts)).total_seconds())
            except Exception:
                pass
        return None

    async def _resolve_player_name(self, explicit_name: Optional[str]) -> str:
        if explicit_name and str(explicit_name).strip():
            return str(explicit_name).strip()[:80]
        if self.memory_store is not None and hasattr(self.memory_store, "get_core_memory"):
            try:
                core = await self.memory_store.get_core_memory()
                if core and getattr(core, "player_name", None):
                    return str(core.player_name).strip()[:80]
            except Exception:
                pass
        return "Игрок"

    async def precache_greeting(
        self,
        *,
        channel: str = "mas",
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Generate and store 1 fresh greeting in `greeting_precache` (TTL 3h)."""
        await self.initialize()
        ch = self._validate_channel(channel)
        now = self._now()
        slot = resolve_time_slot(now)
        settings = self.settings_store.get_all()
        ctx = dict(context or {})
        history_rows = await self.get_history(ch, limit=self.history_window)
        absence_sec = await self._resolve_absence_seconds(ctx.get("absence_seconds"), now)
        absence_info = classify_absence(absence_sec, ctx.get("farewell_reason"), ctx.get("departure_warning"))
        hooks, hooks_used = await self._collect_hooks(
            channel=ch, slot=slot, now=now, context=ctx, settings=settings, history_rows=history_rows
        )
        fingerprint = self._compute_fingerprint(
            channel=ch,
            slot=slot,
            absence_tier=absence_info["tier"],
            hooks=hooks,
            farewell_reason=ctx.get("farewell_reason"),
        )
        player_name = await self._resolve_player_name(ctx.get("player_name"))

        try:
            raw_text, gen_source, retried = await self._generate_llm_with_anti_repeat(
                channel=ch,
                slot=slot,
                player_name=player_name,
                absence_info=absence_info,
                hooks=hooks,
                history_rows=history_rows,
                farewell_reason=ctx.get("farewell_reason"),
                just_crashed=bool(ctx.get("just_crashed", False)),
                forced_quit=bool(ctx.get("forced_quit", False)),
                timeout_seconds=self.precache_timeout_seconds,
            )
        except Exception as exc:
            logger.warning("Precache generation failed (%s: %s); keeping local fallback", type(exc).__name__, exc)
            exp, txt = self._pick_local_fallback(slot=slot, absence_info=absence_info, history_rows=history_rows)
            raw_text, gen_source, retried = f"[e:{exp}] {txt}", "fallback_local", False

        recent_outputs = [str(r.get("clean_text") or r.get("text") or "") for r in history_rows[:3]]
        payload = self._finalize_greeting_payload(
            raw_text,
            channel=ch,
            slot=slot,
            source=gen_source,
            hooks_used=hooks_used,
            absence_info=absence_info,
            recent_outputs=recent_outputs,
            retried=retried,
        )
        if gen_source == "fallback_local":
            return {
                "status": "fallback",
                "channel": ch,
                "slot": slot,
                "source": gen_source,
                "expires_at": None,
                "text": payload["text"],
            }
        ttl = int(settings.get("greeting_precache_ttl_seconds") or self.precache_ttl_seconds)
        expires_at = (now + timedelta(seconds=ttl)).isoformat()

        assert self._manager is not None
        async with self._manager.write_transaction() as conn:
            await conn.execute(
                """
                INSERT INTO greeting_precache (
                    channel, slot, text, segments_json, expression, emotion,
                    hooks_used_json, created_at, expires_at, context_fingerprint, consumed
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                ON CONFLICT(channel) DO UPDATE SET
                    slot = excluded.slot,
                    text = excluded.text,
                    segments_json = excluded.segments_json,
                    expression = excluded.expression,
                    emotion = excluded.emotion,
                    hooks_used_json = excluded.hooks_used_json,
                    created_at = excluded.created_at,
                    expires_at = excluded.expires_at,
                    context_fingerprint = excluded.context_fingerprint,
                    consumed = 0
                """,
                (
                    ch,
                    slot,
                    payload["text"],
                    json.dumps(payload["segments"], ensure_ascii=False),
                    payload["expression"],
                    payload["emotion"],
                    json.dumps(hooks_used, ensure_ascii=False),
                    now.isoformat(),
                    expires_at,
                    fingerprint,
                ),
            )
        self._last_precache_slot = slot
        return {
            "status": "ok",
            "channel": ch,
            "slot": slot,
            "source": gen_source,
            "expires_at": expires_at,
            "text": payload["text"],
        }

    async def invalidate_precache(self, channel: Optional[str] = None) -> None:
        await self.initialize()
        assert self._manager is not None
        async with self._manager.write_transaction() as conn:
            if channel:
                ch = self._validate_channel(channel)
                await conn.execute("UPDATE greeting_precache SET consumed = 1 WHERE channel = ?", (ch,))
            else:
                await conn.execute("UPDATE greeting_precache SET consumed = 1")

    async def _consume_valid_precache(
        self,
        *,
        channel: str,
        slot: str,
        now: datetime,
        history_rows: Sequence[Dict[str, Any]],
        require_slot_match: bool = True,
    ) -> Optional[Dict[str, Any]]:
        assert self._manager is not None
        async with self._manager.write_transaction() as conn:
            cursor = await conn.execute(
                """
                SELECT channel, slot, text, segments_json, expression, emotion,
                       hooks_used_json, created_at, expires_at, context_fingerprint, consumed
                FROM greeting_precache
                WHERE channel = ? AND consumed = 0
                """,
                (channel,),
            )
            row = await cursor.fetchone()
            if row is None:
                return None
            if require_slot_match and str(row["slot"]) != slot:
                return None
            try:
                exp_dt = _ensure_aware(datetime.fromisoformat(str(row["expires_at"])))
            except Exception:
                return None
            if now >= exp_dt:
                return None
            text_val = str(row["text"] or "").strip()
            if not text_val:
                return None
            if self.check_anti_repeat(text_val, history_rows)["repeated"]:
                await conn.execute("UPDATE greeting_precache SET consumed = 1 WHERE channel = ?", (channel,))
                return None
            await conn.execute("UPDATE greeting_precache SET consumed = 1 WHERE channel = ?", (channel,))

        try:
            segments = json.loads(row["segments_json"] or "[]")
        except Exception:
            segments = [{"expression": row["expression"] or "1eua", "text": text_val}]
        try:
            hooks_used = json.loads(row["hooks_used_json"] or "[]")
        except Exception:
            hooks_used = []
        return {
            "text": text_val,
            "segments": segments if isinstance(segments, list) and segments else [{"expression": "1eua", "text": text_val}],
            "expression": str(row["expression"] or "1eua"),
            "emotion": str(row["emotion"] or "smile"),
            "hooks_used": hooks_used if isinstance(hooks_used, list) else [],
        }

    async def get_greeting(
        self,
        *,
        channel: str = "mas",
        player_name: Optional[str] = None,
        absence_seconds: Optional[float] = None,
        farewell_reason: Optional[str] = None,
        departure_warning: Optional[bool] = None,
        just_crashed: bool = False,
        forced_quit: bool = False,
        local_hour: Optional[int] = None,
        context: Optional[Dict[str, Any]] = None,
        use_precache: bool = True,
        force_live: bool = False,
    ) -> Dict[str, Any]:
        """Return a startup/channel greeting (antispam -> precache -> live LLM w/ anti-repeat -> local fallback)."""
        started = asyncio.get_running_loop().time()
        await self.initialize()
        ch = self._validate_channel(channel)
        now = self._now()
        if local_hour is not None:
            try:
                hr = max(0, min(23, int(local_hour)))
                now = now.replace(hour=hr)
            except (TypeError, ValueError):
                pass
        slot = resolve_time_slot(now)
        settings = self.settings_store.get_all()
        ctx = dict(context or {})

        history_rows = await self.get_history(ch, limit=self.history_window)
        eff_absence = await self._resolve_absence_seconds(absence_seconds, now)
        absence_info = classify_absence(eff_absence, farewell_reason, departure_warning)
        recent_outputs = [str(r.get("clean_text") or r.get("text") or "") for r in history_rows[:3]]

        # 1. Restart anti-spam for MAS (>= 3 launches in 60 min -> lightweight local pool, 0 LLM calls)
        if ch == "mas":
            recent_launches = await self._count_recent_launches(ch, now)
            if (recent_launches + 1) >= self.antispam_launch_threshold:
                exp, txt = self._pick_local_fallback(
                    slot=slot,
                    absence_info=absence_info,
                    history_rows=history_rows,
                    pool=_FAST_ANTISPAM_POOL,
                )
                latency_ms = (asyncio.get_running_loop().time() - started) * 1000.0
                payload = self._finalize_greeting_payload(
                    f"[e:{exp}] {txt}",
                    channel=ch,
                    slot=slot,
                    source="fast_antispam",
                    hooks_used=[],
                    absence_info=absence_info,
                    recent_outputs=recent_outputs,
                    latency_ms=latency_ms,
                )
                await self._record_history(
                    channel=ch,
                    slot=slot,
                    text=payload["text"],
                    clean_text=payload["text"],
                    hooks_used=[],
                    absence_seconds=absence_info.get("absence_seconds"),
                    created_at=now,
                    source="fast_antispam",
                )
                return payload

        # 2. Try fresh server pre-cache first (< 30 ms!) when no urgent crash/forced-quit overrides it
        if (
            use_precache
            and not force_live
            and not just_crashed
            and not forced_quit
            and not farewell_reason
            and settings.get("greeting_precache_enabled", True)
        ):
            cached = await self._consume_valid_precache(
                channel=ch, slot=slot, now=now, history_rows=history_rows, require_slot_match=True
            )
            if cached is not None:
                latency_ms = (asyncio.get_running_loop().time() - started) * 1000.0
                payload = {
                    "status": "ok",
                    "channel": ch,
                    "slot": slot,
                    "text": cached["text"],
                    "expression": cached["expression"],
                    "emotion": cached["emotion"],
                    "segments": cached["segments"],
                    "actions": [],
                    "triggers": [],
                    "source": "llm_precached",
                    "hooks_used": cached["hooks_used"],
                    "absence_seconds": absence_info.get("absence_seconds"),
                    "absence_tier": absence_info.get("tier", "normal"),
                    "warned_departure": bool(absence_info.get("warned_departure", False)),
                    "retried": False,
                    "fallback": False,
                    "latency_ms": round(float(latency_ms), 2),
                }
                await self._record_history(
                    channel=ch,
                    slot=slot,
                    text=payload["text"],
                    clean_text=payload["text"],
                    hooks_used=payload["hooks_used"],
                    absence_seconds=absence_info.get("absence_seconds"),
                    created_at=now,
                    source="llm_precached",
                )
                self._schedule_background_precache(ch)
                return payload

        # 3. Live generation with hooks, anti-repeat + 1 retry, and strict timeout fallback
        hooks, hooks_used = await self._collect_hooks(
            channel=ch, slot=slot, now=now, context=ctx, settings=settings, history_rows=history_rows
        )
        resolved_name = await self._resolve_player_name(player_name)
        retried = False
        fallback = False
        try:
            raw_text, source, retried = await self._generate_llm_with_anti_repeat(
                channel=ch,
                slot=slot,
                player_name=resolved_name,
                absence_info=absence_info,
                hooks=hooks,
                history_rows=history_rows,
                farewell_reason=farewell_reason,
                just_crashed=just_crashed,
                forced_quit=forced_quit,
            )
            if source == "fallback_local":
                fallback = True
        except Exception as exc:
            logger.warning("Greeting LLM generation timed out or failed (%s); trying precache before local fallback", type(exc).__name__)
            if use_precache and settings.get("greeting_precache_enabled", True):
                cached_fb = await self._consume_valid_precache(
                    channel=ch, slot=slot, now=now, history_rows=history_rows, require_slot_match=False
                )
                if cached_fb is not None:
                    latency_ms = (asyncio.get_running_loop().time() - started) * 1000.0
                    payload = {
                        "status": "ok",
                        "channel": ch,
                        "slot": slot,
                        "text": cached_fb["text"],
                        "expression": cached_fb["expression"],
                        "emotion": cached_fb["emotion"],
                        "segments": cached_fb["segments"],
                        "actions": [],
                        "triggers": [],
                        "source": "llm_precached",
                        "hooks_used": cached_fb["hooks_used"],
                        "absence_seconds": absence_info.get("absence_seconds"),
                        "absence_tier": absence_info.get("tier", "normal"),
                        "warned_departure": bool(absence_info.get("warned_departure", False)),
                        "retried": False,
                        "fallback": False,
                        "latency_ms": round(float(latency_ms), 2),
                    }
                    await self._record_history(
                        channel=ch,
                        slot=slot,
                        text=payload["text"],
                        clean_text=payload["text"],
                        hooks_used=payload["hooks_used"],
                        absence_seconds=absence_info.get("absence_seconds"),
                        created_at=now,
                        source="llm_precached",
                    )
                    self._schedule_background_precache(ch)
                    return payload
            exp, txt = self._pick_local_fallback(slot=slot, absence_info=absence_info, history_rows=history_rows)
            raw_text = f"[e:{exp}] {txt}"
            source = "fallback_local"
            fallback = True

        latency_ms = (asyncio.get_running_loop().time() - started) * 1000.0
        payload = self._finalize_greeting_payload(
            raw_text,
            channel=ch,
            slot=slot,
            source=source,
            hooks_used=hooks_used,
            absence_info=absence_info,
            recent_outputs=recent_outputs,
            retried=retried,
            fallback=fallback,
            latency_ms=latency_ms,
        )
        await self._record_history(
            channel=ch,
            slot=slot,
            text=payload["text"],
            clean_text=payload["text"],
            hooks_used=hooks_used,
            absence_seconds=absence_info.get("absence_seconds"),
            created_at=now,
            source=source,
        )
        if use_precache and not force_live and source == "fallback_local":
            self._schedule_background_precache(ch)
        return payload
