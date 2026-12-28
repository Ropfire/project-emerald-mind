"""Shared Experiences, Series Memory, Bookmarks (14d auto-drop), Watchlist, and FTS5 noise isolation."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Tuple
import uuid

import aiosqlite

from backend.memory.models import Fact
from backend.storage.sqlite_manager import SQLiteConnectionManager

logger = logging.getLogger("monika.watch_together.shared")

MIN_WATCH_DURATION_SECONDS = 180.0   # < 3 min ignored unless explicit remember
LONG_YOUTUBE_CREDITS_SECONDS = 1800.0  # > 30 min triggers full credits discussion
BOOKMARK_AUTO_DROP_DAYS = 14
SERIES_CARD_MAX_LINES = 15

_CINEMA_NOISE_PATTERNS = (
    r"^(?:ого|вау|ух ты|ничего себе|жесть|круто|класс|ага|угу|хаха|ахах|лол|кек|пипец|блин)[!?.…\s]*$",
    r"^(?:пауза|стоп|продолжай|играй|дальше|отмотай|перемотай|тише|громче|субтитры|озвучка)[!?.…\s\d]*$",
    r"^(?:ну и поворот|крутой момент|смешно|страшно|мило|скучно|норм(?:альная)? серия)[!?.…\s]*$",
)
_EXPLICIT_REMEMBER_RE = re.compile(r"\b(?:запомни|не забудь|запиши)\b", re.IGNORECASE)
_PERSONAL_FACT_PATTERNS: Tuple[Tuple[re.Pattern, str, str, float], ...] = (
    (re.compile(r"(?:меня\s+зовут|мо[ёе]\s+имя|зови\s+меня)\s+([А-Яа-яA-Za-zёЁ-]{2,40})", re.IGNORECASE), "identity", "fact", 0.95),
    (re.compile(r"(?:я\s+работаю|моя\s+работа|я\s+по\s+профессии)\s+([^.!?\n]{2,100})", re.IGNORECASE), "career", "fact", 0.85),
    (re.compile(r"(?:я\s+живу\s+в|мой\s+город)\s+([^.!?\n]{2,80})", re.IGNORECASE), "identity", "fact", 0.85),
    (re.compile(r"(?:у\s+меня\s+(?:завтра|скоро|в\s+\w+)|я\s+учусь\s+в)\s+([^.!?\n]{2,100})", re.IGNORECASE), "projects", "intent", 0.8),
    (re.compile(r"(?:я\s+аллергик|у\s+меня\s+аллергия\s+на|мне\s+нельзя)\s+([^.!?\n]{2,100})", re.IGNORECASE), "health", "rule", 0.9),
    (re.compile(r"(?:мой\s+любимый|моя\s+любимая|я\s+обожаю|я\s+не\s+люблю)\s+(?:кофе|чай|еду|музыку|книги|игры|кошек|собак|город|программирование|[^.!?\n]{3,80})", re.IGNORECASE), "preferences", "preference", 0.78),
)
_WATCHLIST_INTENT_RE = re.compile(
    r"(?:надо\s+бы\s+(?:глянуть|посмотреть)|хочу\s+посмотреть|давай\s+(?:потом\s+)?посмотрим|добавь\s+в\s+(?:вотчлист|список\s+просмотра))\s+[«\"']?([^»\"'.!?\n]{2,100})[»\"']?",
    re.IGNORECASE,
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_iso(dt: Optional[datetime] = None) -> str:
    return (dt or _utc_now()).isoformat(timespec="seconds")


def _slugify(title: str) -> str:
    translit = {
        "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "yo", "ж": "zh",
        "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o",
        "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "kh", "ц": "ts",
        "ч": "ch", "ш": "sh", "щ": "shch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    }
    low = (title or "watched").strip().lower()
    out_chars: List[str] = []
    for ch in low:
        if ch in translit:
            out_chars.append(translit[ch])
        elif ch.isascii() and (ch.isalnum() or ch in ("-", "_")):
            out_chars.append(ch)
        elif ch.isspace() or ch in (":", "/", "\\", "."):
            out_chars.append("-")
    slug = re.sub(r"-{2,}", "-", "".join(out_chars)).strip("-_")
    return (slug[:64] or "watched")


def _clamp_series_lines(text: str, max_lines: int = SERIES_CARD_MAX_LINES) -> str:
    lines = [ln.rstrip() for ln in (text or "").splitlines() if ln.strip()]
    return "\n".join(lines[:max_lines])


def should_trigger_credits_discussion(
    media_type: str,
    duration_seconds: float,
    *,
    is_season_finale: bool = False,
) -> str:
    """
    Determine post-watch discussion depth:
    - 'full' for movies/films, season finales, or YouTube > 30 min (> 1800s)
    - 'brief' (1-2 lively phrases) otherwise
    """
    mtype = (media_type or "").strip().lower()
    dur = float(duration_seconds or 0.0)
    if mtype in ("movie", "film", "anime_movie"):
        return "full"
    if bool(is_season_finale):
        return "full"
    if mtype in ("youtube", "video", "web_video") and dur > LONG_YOUTUBE_CREDITS_SECONDS:
        return "full"
    return "brief"


def extract_personal_life_facts(
    utterance: str,
    *,
    explicit_remember: bool = False,
) -> Tuple[bool, List[Fact]]:
    """
    Isolate cinema-session chatter from `facts` FTS5:
    Returns `(is_cinema_noise, extracted_personal_facts)`.
    Cinema reactions ("ого!", "отмотай!") produce `(True, [])` and are NEVER indexed in `facts`.
    Personal facts about the player's life (or explicit "запомни ...") are preserved cleanly.
    """
    clean = (utterance or "").strip()
    if not clean:
        return True, []

    remember = bool(explicit_remember or _EXPLICIT_REMEMBER_RE.search(clean))
    if not remember:
        for pat in _CINEMA_NOISE_PATTERNS:
            if re.match(pat, clean, flags=re.IGNORECASE):
                return True, []

    facts: List[Fact] = []
    for regex, category, kind, importance in _PERSONAL_FACT_PATTERNS:
        m = regex.search(clean)
        if m:
            facts.append(
                Fact(
                    content=f"Игрок: {m.group(0).strip()}",
                    category=category,
                    kind=kind,  # type: ignore[arg-type]
                    importance=importance,
                    confidence=0.9,
                    source="watch_together_personal",
                    cue=m.group(0).strip()[:40],
                    tags=[category, kind, "personal"],
                )
            )

    if remember and not facts:
        body = _EXPLICIT_REMEMBER_RE.sub("", clean).strip(" :,-—")
        if len(body) >= 3:
            facts.append(
                Fact(
                    content=f"Игрок просил запомнить: {body}",
                    category="general",
                    kind="fact",
                    importance=0.85,
                    confidence=0.95,
                    source="watch_together_explicit",
                    cue=body[:40],
                    tags=["explicit_remember"],
                )
            )

    if facts:
        return False, facts
    return True, []


def extract_watchlist_title(utterance: str) -> Optional[str]:
    m = _WATCHLIST_INTENT_RE.search(utterance or "")
    if not m:
        return None
    candidate = m.group(1).strip(" .,!?;:\"'«»")
    return candidate if len(candidate) >= 2 else None


class SharedExperiencesStore:
    """
    SQLite + Markdown store for Watch-Together memories:
    - `shared_experiences` (with `is_spicy_tease` gating & MoniDoctor exclusion)
    - `series_memory` (compact card <=15 lines + Monika theory tracker)
    - `watch_bookmarks` (auto-dropped after 14 days)
    - `watchlist`
    - Markdown cards in `memory_diary/watched/YYYY-MM-DD_<slug>.md`
    """

    def __init__(
        self,
        db_path: str,
        *,
        diary_dir: Optional[Path] = None,
        memory_store: Optional[Any] = None,
        privacy_state: Optional[Any] = None,
    ) -> None:
        self.db_path = str(Path(db_path).resolve().absolute())
        self.diary_dir = (
            Path(diary_dir).resolve().absolute()
            if diary_dir is not None
            else (Path(self.db_path).parent / "memory_diary")
        )
        self.watched_diary_dir = self.diary_dir / "watched"
        self.memory_store = memory_store
        self.privacy_state = privacy_state

        self._db: Optional[aiosqlite.Connection] = None
        self._manager: Optional[SQLiteConnectionManager] = None
        self._init_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()

    async def initialize(self) -> None:
        async with self._init_lock:
            if self._db is not None:
                return
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
            self.watched_diary_dir.mkdir(parents=True, exist_ok=True)
            mgr = SQLiteConnectionManager.for_path(self.db_path)
            conn = await mgr.acquire()
            self._manager = mgr
            self._write_lock = mgr.write_lock
            self._db = conn
            try:
                async with mgr.write_transaction():
                    await self._create_tables()
            except BaseException:
                self._db = None
                self._manager = None
                await mgr.release()
                raise

    async def close(self) -> None:
        async with self._init_lock:
            if self._manager is not None:
                await self._manager.release()
            self._manager = None
            self._db = None

    async def _create_tables(self) -> None:
        assert self._db is not None
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS shared_experiences (
                id TEXT PRIMARY KEY,
                media_key TEXT NOT NULL,
                title TEXT NOT NULL,
                media_type TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'jellyfin',
                watched_at TEXT NOT NULL,
                duration_seconds REAL NOT NULL DEFAULT 0,
                watched_seconds REAL NOT NULL DEFAULT 0,
                user_rating REAL,
                monika_rating REAL,
                summary TEXT NOT NULL DEFAULT '',
                reactions_json TEXT NOT NULL DEFAULT '[]',
                theories_json TEXT NOT NULL DEFAULT '[]',
                recommended_by TEXT NOT NULL DEFAULT 'player',
                poster_url TEXT,
                genres_json TEXT NOT NULL DEFAULT '[]',
                is_18_plus INTEGER NOT NULL DEFAULT 0,
                is_spicy_tease INTEGER NOT NULL DEFAULT 0,
                tease_note TEXT,
                diary_file TEXT,
                created_at TEXT NOT NULL
            )
        """)
        await self._db.execute("CREATE INDEX IF NOT EXISTS idx_se_watched_at ON shared_experiences(watched_at)")
        await self._db.execute("CREATE INDEX IF NOT EXISTS idx_se_media_key ON shared_experiences(media_key)")

        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS series_memory (
                id TEXT PRIMARY KEY,
                series_key TEXT NOT NULL UNIQUE,
                series_title TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'watching',
                last_season INTEGER,
                last_episode INTEGER,
                last_position_sec REAL NOT NULL DEFAULT 0,
                summary_lines TEXT NOT NULL DEFAULT '',
                characters_json TEXT NOT NULL DEFAULT '[]',
                theories_json TEXT NOT NULL DEFAULT '[]',
                is_18_plus INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            )
        """)

        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS watch_bookmarks (
                id TEXT PRIMARY KEY,
                media_key TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                media_type TEXT NOT NULL DEFAULT 'video',
                series_key TEXT,
                season_number INTEGER,
                episode_number INTEGER,
                position_seconds REAL NOT NULL DEFAULT 0,
                runtime_seconds REAL NOT NULL DEFAULT 0,
                poster_url TEXT,
                source TEXT NOT NULL DEFAULT 'jellyfin',
                status TEXT NOT NULL DEFAULT 'active',
                updated_at TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)

        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS watchlist (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                media_key TEXT NOT NULL UNIQUE,
                media_type TEXT NOT NULL DEFAULT 'movie',
                source_hint TEXT NOT NULL DEFAULT 'manual',
                recommended_by TEXT NOT NULL DEFAULT 'player',
                status TEXT NOT NULL DEFAULT 'planned',
                priority INTEGER NOT NULL DEFAULT 0,
                notes TEXT NOT NULL DEFAULT '',
                poster_url TEXT,
                is_18_plus INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)

    def _privacy_flags(self, privacy_state: Optional[Any] = None) -> Tuple[bool, bool, bool]:
        """Return `(intimacy_18_plus, guest_mode, privacy_shield)`."""
        ps = privacy_state if privacy_state is not None else self.privacy_state
        if ps is None:
            return False, False, False
        intimacy = bool(getattr(ps, "intimacy_18_plus", False))
        guest = bool(ps.is_guest_mode() if hasattr(ps, "is_guest_mode") else getattr(ps, "guest_mode", False))
        shield = bool(ps.is_privacy_shield() if hasattr(ps, "is_privacy_shield") else getattr(ps, "privacy_shield", False))
        return intimacy, guest, shield

    def _write_watched_markdown(
        self,
        *,
        title: str,
        media_type: str,
        source: str,
        watched_dt: datetime,
        duration_seconds: float,
        user_rating: Optional[float],
        monika_rating: Optional[float],
        summary: str,
        reactions: List[str],
        theories: List[Dict[str, Any]],
        recommended_by: str,
        poster_url: Optional[str],
        genres: List[str],
        is_18_plus: bool,
        is_spicy_tease: bool,
    ) -> Path:
        self.watched_diary_dir.mkdir(parents=True, exist_ok=True)
        date_str = watched_dt.strftime("%Y-%m-%d")
        slug = _slugify(title)
        fname = f"{date_str}_{slug}.md"
        target = (self.watched_diary_dir / fname).resolve(strict=False)
        if not target.is_relative_to(self.watched_diary_dir.resolve(strict=False)):
            raise ValueError("Unsafe watched diary path")

        lines = [
            f"# {title}",
            "",
            f"- **Дата:** {watched_dt.isoformat(timespec='seconds')}",
            f"- **Тип:** {media_type} ({source})",
            f"- **Длительность:** {round(duration_seconds / 60.0, 1)} мин",
            f"- **Жанры:** {', '.join(genres) if genres else '—'}",
            f"- **Кто посоветовал:** {recommended_by or 'player'}",
            f"- **Оценка игрока:** {user_rating if user_rating is not None else '—'}",
            f"- **Оценка Моники:** {monika_rating if monika_rating is not None else '—'}",
        ]
        if poster_url:
            lines.append(f"- **Постер:** {poster_url}")
        if is_18_plus:
            lines.append(f"- **Возрастной маркер:** 18+ (spicy_tease={'да' if is_spicy_tease else 'нет'})")
        lines.extend(["", "## Пересказ", summary or "Совместный просмотр без подробного конспекта."])
        if reactions:
            lines.extend(["", "## Реакции"])
            lines.extend(f"- {r}" for r in reactions)
        if theories:
            lines.extend(["", "## Теории Моники"])
            for th in theories:
                t_txt = th.get("theory") if isinstance(th, dict) else str(th)
                t_st = th.get("status", "open") if isinstance(th, dict) else "open"
                lines.append(f"- [{t_st}] {t_txt}")

        content = "\n".join(lines).strip() + "\n"
        tmp = target.with_suffix(".md.tmp")
        tmp.write_text(content, encoding="utf-8")
        tmp.replace(target)
        return target

    async def record_experience(
        self,
        *,
        media_key: str,
        title: str,
        media_type: str = "movie",
        source: str = "jellyfin",
        duration_seconds: float = 0.0,
        watched_seconds: float = 0.0,
        user_rating: Optional[float] = None,
        monika_rating: Optional[float] = None,
        summary: str = "",
        reactions: Optional[List[str]] = None,
        theories: Optional[List[Dict[str, Any]]] = None,
        recommended_by: str = "player",
        poster_url: Optional[str] = None,
        genres: Optional[List[str]] = None,
        is_18_plus: bool = False,
        tease_note: Optional[str] = None,
        is_season_finale: bool = False,
        explicit_remember: bool = False,
        watched_at: Optional[datetime] = None,
        privacy_state: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Save a watched experience to SQLite `shared_experiences` and `memory_diary/watched/`.
        Ignores clips `< 3 min` (`180s`) unless `explicit_remember=True`.
        Gates `is_spicy_tease` strictly on `intimacy_18_plus=True` and `guest_mode=False`.
        """
        await self.initialize()
        dur = float(duration_seconds or 0.0)
        watched = float(watched_seconds or 0.0)
        if max(dur, watched) < MIN_WATCH_DURATION_SECONDS and not explicit_remember:
            return {
                "skipped": True,
                "reason": "under_3_min",
                "duration_seconds": dur,
                "watched_seconds": watched,
            }

        intimacy_on, guest_on, shield_on = self._privacy_flags(privacy_state)
        spicy_allowed = bool(is_18_plus and intimacy_on and not guest_on and not shield_on)
        spicy_flag = 1 if spicy_allowed else 0
        safe_tease_note = (str(tease_note or "").strip()[:300] or None) if spicy_allowed else None

        dt = watched_at or _utc_now()
        exp_id = uuid.uuid4().hex[:16]
        react_list = [str(r) for r in (reactions or []) if str(r).strip()]
        theory_list = list(theories or [])
        genre_list = [str(g) for g in (genres or []) if str(g).strip()]
        credits_mode = should_trigger_credits_discussion(
            media_type,
            max(dur, watched),
            is_season_finale=is_season_finale,
        )

        diary_path = await asyncio.to_thread(
            self._write_watched_markdown,
            title=title,
            media_type=media_type,
            source=source,
            watched_dt=dt,
            duration_seconds=max(dur, watched),
            user_rating=user_rating,
            monika_rating=monika_rating,
            summary=summary,
            reactions=react_list,
            theories=theory_list,
            recommended_by=recommended_by,
            poster_url=poster_url,
            genres=genre_list,
            is_18_plus=bool(is_18_plus),
            is_spicy_tease=spicy_allowed,
        )

        assert self._db is not None
        async with self._write_lock:
            await self._db.execute(
                """
                INSERT INTO shared_experiences (
                    id, media_key, title, media_type, source, watched_at,
                    duration_seconds, watched_seconds, user_rating, monika_rating,
                    summary, reactions_json, theories_json, recommended_by,
                    poster_url, genres_json, is_18_plus, is_spicy_tease, tease_note,
                    diary_file, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    exp_id,
                    media_key,
                    title,
                    media_type,
                    source,
                    _utc_iso(dt),
                    dur,
                    watched,
                    user_rating,
                    monika_rating,
                    summary,
                    json.dumps(react_list, ensure_ascii=False),
                    json.dumps(theory_list, ensure_ascii=False),
                    recommended_by,
                    poster_url,
                    json.dumps(genre_list, ensure_ascii=False),
                    1 if is_18_plus else 0,
                    spicy_flag,
                    safe_tease_note,
                    str(diary_path),
                    _utc_iso(dt),
                ),
            )
            # Mark bookmark completed if it existed
            await self._db.execute(
                "UPDATE watch_bookmarks SET status = 'completed', updated_at = ? WHERE media_key = ?",
                (_utc_iso(dt), media_key),
            )
            await self._db.commit()

        return {
            "skipped": False,
            "id": exp_id,
            "media_key": media_key,
            "title": title,
            "media_type": media_type,
            "credits_discussion": credits_mode,
            "is_18_plus": bool(is_18_plus),
            "is_spicy_tease": bool(spicy_flag),
            "diary_file": str(diary_path),
        }

    def _row_to_experience(
        self,
        row: aiosqlite.Row,
        *,
        guest_mode: bool,
        intimacy_18_plus: bool,
        for_diagnostics: bool = False,
    ) -> Optional[Dict[str, Any]]:
        is_spicy = bool(row["is_spicy_tease"])
        if for_diagnostics and is_spicy:
            return None
        if guest_mode and is_spicy:
            return None

        hide_tease_fields = for_diagnostics or guest_mode or not intimacy_18_plus
        return {
            "id": row["id"],
            "media_key": row["media_key"],
            "title": row["title"],
            "media_type": row["media_type"],
            "source": row["source"],
            "watched_at": row["watched_at"],
            "duration_seconds": row["duration_seconds"],
            "watched_seconds": row["watched_seconds"],
            "user_rating": row["user_rating"],
            "monika_rating": row["monika_rating"],
            "summary": row["summary"],
            "reactions": json.loads(row["reactions_json"] or "[]"),
            "theories": json.loads(row["theories_json"] or "[]"),
            "recommended_by": row["recommended_by"],
            "poster_url": row["poster_url"],
            "genres": json.loads(row["genres_json"] or "[]"),
            "is_18_plus": False if for_diagnostics else bool(row["is_18_plus"]),
            "is_spicy_tease": False if hide_tease_fields else is_spicy,
            "tease_note": None if hide_tease_fields else row["tease_note"],
            "diary_file": row["diary_file"],
        }

    async def list_experiences(
        self,
        *,
        limit: int = 50,
        media_type: Optional[str] = None,
        for_diagnostics: bool = False,
        privacy_state: Optional[Any] = None,
    ) -> List[Dict[str, Any]]:
        await self.initialize()
        assert self._db is not None
        intimacy_on, guest_on, shield_on = self._privacy_flags(privacy_state)
        eff_guest = guest_on or shield_on

        sql = "SELECT * FROM shared_experiences"
        params: List[Any] = []
        if media_type:
            sql += " WHERE media_type = ?"
            params.append(media_type)
        sql += " ORDER BY watched_at DESC LIMIT ?"
        params.append(max(1, min(200, int(limit))))

        cur = await self._db.execute(sql, tuple(params))
        rows = await cur.fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            item = self._row_to_experience(
                r,
                guest_mode=eff_guest,
                intimacy_18_plus=intimacy_on,
                for_diagnostics=for_diagnostics,
            )
            if item is not None:
                out.append(item)
        return out

    async def get_spicy_teases(self, *, privacy_state: Optional[Any] = None, limit: int = 10) -> List[Dict[str, Any]]:
        """
        Return `is_spicy_tease` entries ONLY when `intimacy_18_plus=True` AND `guest_mode=False`.
        Strictly returns `[]` in guest mode or when `intimacy_18_plus` is off.
        """
        await self.initialize()
        intimacy_on, guest_on, shield_on = self._privacy_flags(privacy_state)
        if not intimacy_on or guest_on or shield_on:
            return []
        assert self._db is not None
        cur = await self._db.execute(
            "SELECT * FROM shared_experiences WHERE is_spicy_tease = 1 ORDER BY watched_at DESC LIMIT ?",
            (max(1, min(50, int(limit))),),
        )
        rows = await cur.fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            item = self._row_to_experience(r, guest_mode=False, intimacy_18_plus=True, for_diagnostics=False)
            if item is not None:
                out.append(item)
        return out

    async def export_monidoctor_safe(self, limit: int = 50) -> Dict[str, Any]:
        """Export sanitized Watch-Together summary for MoniDoctor (strictly excludes `is_spicy_tease`)."""
        items = await self.list_experiences(limit=limit, for_diagnostics=True)
        return {
            "count": len(items),
            "excluded_spicy_tease": True,
            "items": [
                {
                    "title": it["title"],
                    "media_type": it["media_type"],
                    "watched_at": it["watched_at"],
                    "duration_seconds": it["duration_seconds"],
                }
                for it in items
            ],
        }

    # --- Series Memory (<= 15 lines) & Theory Tracker -------------------

    async def upsert_series_card(
        self,
        *,
        series_key: str,
        series_title: str,
        summary_lines: str,
        status: str = "watching",
        last_season: Optional[int] = None,
        last_episode: Optional[int] = None,
        last_position_sec: float = 0.0,
        characters: Optional[List[str]] = None,
        theories: Optional[List[Dict[str, Any]]] = None,
        is_18_plus: bool = False,
    ) -> Dict[str, Any]:
        await self.initialize()
        assert self._db is not None
        clamped_summary = _clamp_series_lines(summary_lines, SERIES_CARD_MAX_LINES)
        now_iso = _utc_iso()

        cur = await self._db.execute("SELECT * FROM series_memory WHERE series_key = ?", (series_key,))
        existing = await cur.fetchone()

        async with self._write_lock:
            if existing is None:
                sid = uuid.uuid4().hex[:16]
                await self._db.execute(
                    """
                    INSERT INTO series_memory (
                        id, series_key, series_title, status, last_season, last_episode,
                        last_position_sec, summary_lines, characters_json, theories_json,
                        is_18_plus, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sid,
                        series_key,
                        series_title,
                        status,
                        last_season,
                        last_episode,
                        float(last_position_sec),
                        clamped_summary,
                        json.dumps(characters or [], ensure_ascii=False),
                        json.dumps(theories or [], ensure_ascii=False),
                        1 if is_18_plus else 0,
                        now_iso,
                    ),
                )
            else:
                merged_chars = characters if characters is not None else json.loads(existing["characters_json"] or "[]")
                merged_theories = theories if theories is not None else json.loads(existing["theories_json"] or "[]")
                await self._db.execute(
                    """
                    UPDATE series_memory
                    SET series_title = ?, status = ?, last_season = COALESCE(?, last_season),
                        last_episode = COALESCE(?, last_episode), last_position_sec = ?,
                        summary_lines = ?, characters_json = ?, theories_json = ?,
                        is_18_plus = ?, updated_at = ?
                    WHERE series_key = ?
                    """,
                    (
                        series_title or existing["series_title"],
                        status or existing["status"],
                        last_season,
                        last_episode,
                        float(last_position_sec),
                        clamped_summary,
                        json.dumps(merged_chars, ensure_ascii=False),
                        json.dumps(merged_theories, ensure_ascii=False),
                        1 if (is_18_plus or existing["is_18_plus"]) else 0,
                        now_iso,
                        series_key,
                    ),
                )
            await self._db.commit()

        return await self.get_series_card(series_key)  # type: ignore[return-value]

    async def add_or_update_theory(
        self,
        *,
        series_key: str,
        series_title: str,
        theory_text: str,
        episode: Optional[str] = None,
        status: str = "open",
        evidence: str = "",
        theory_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        await self.initialize()
        card = await self.get_series_card(series_key)
        theories = list(card["theories"]) if card else []
        if theory_id:
            updated = False
            for th in theories:
                if th.get("id") == theory_id:
                    th["theory"] = theory_text or th.get("theory", "")
                    th["status"] = status
                    if evidence:
                        th["evidence"] = evidence
                    if episode:
                        th["episode"] = episode
                    updated = True
                    break
            if not updated:
                theories.append({
                    "id": theory_id,
                    "theory": theory_text,
                    "episode": episode or "",
                    "status": status,
                    "evidence": evidence,
                    "created_at": _utc_iso(),
                })
        else:
            theories.append({
                "id": uuid.uuid4().hex[:10],
                "theory": theory_text,
                "episode": episode or "",
                "status": status,
                "evidence": evidence,
                "created_at": _utc_iso(),
            })

        return await self.upsert_series_card(
            series_key=series_key,
            series_title=card["series_title"] if card else series_title,
            summary_lines=card["summary_lines"] if card else "",
            status=card["status"] if card else "watching",
            last_season=card["last_season"] if card else None,
            last_episode=card["last_episode"] if card else None,
            last_position_sec=card["last_position_sec"] if card else 0.0,
            theories=theories,
        )

    async def get_series_card(
        self,
        series_key: str,
        *,
        privacy_state: Optional[Any] = None,
    ) -> Optional[Dict[str, Any]]:
        await self.initialize()
        assert self._db is not None
        _, guest_on, shield_on = self._privacy_flags(privacy_state)
        cur = await self._db.execute("SELECT * FROM series_memory WHERE series_key = ?", (series_key,))
        r = await cur.fetchone()
        if r is None:
            return None
        if bool(r["is_18_plus"]) and (guest_on or shield_on):
            return None
        return {
            "id": r["id"],
            "series_key": r["series_key"],
            "series_title": r["series_title"],
            "status": r["status"],
            "last_season": r["last_season"],
            "last_episode": r["last_episode"],
            "last_position_sec": r["last_position_sec"],
            "summary_lines": r["summary_lines"],
            "characters": json.loads(r["characters_json"] or "[]"),
            "theories": json.loads(r["theories_json"] or "[]"),
            "is_18_plus": bool(r["is_18_plus"]),
            "updated_at": r["updated_at"],
        }

    # --- Bookmarks (auto-dropped after 14d) -----------------------------

    async def save_bookmark(
        self,
        *,
        media_key: str,
        title: str,
        position_seconds: float,
        runtime_seconds: float = 0.0,
        media_type: str = "video",
        series_key: Optional[str] = None,
        season_number: Optional[int] = None,
        episode_number: Optional[int] = None,
        poster_url: Optional[str] = None,
        source: str = "jellyfin",
        updated_at: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        await self.initialize()
        assert self._db is not None
        now_iso = _utc_iso(updated_at)
        async with self._write_lock:
            cur = await self._db.execute("SELECT id FROM watch_bookmarks WHERE media_key = ?", (media_key,))
            row = await cur.fetchone()
            if row is None:
                bid = uuid.uuid4().hex[:16]
                await self._db.execute(
                    """
                    INSERT INTO watch_bookmarks (
                        id, media_key, title, media_type, series_key, season_number,
                        episode_number, position_seconds, runtime_seconds, poster_url,
                        source, status, updated_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
                    """,
                    (
                        bid, media_key, title, media_type, series_key, season_number,
                        episode_number, float(position_seconds), float(runtime_seconds),
                        poster_url, source, now_iso, now_iso,
                    ),
                )
            else:
                await self._db.execute(
                    """
                    UPDATE watch_bookmarks
                    SET title = ?, media_type = ?, series_key = COALESCE(?, series_key),
                        season_number = COALESCE(?, season_number),
                        episode_number = COALESCE(?, episode_number),
                        position_seconds = ?, runtime_seconds = CASE WHEN ? > 0 THEN ? ELSE runtime_seconds END,
                        poster_url = COALESCE(?, poster_url), source = ?, status = 'active', updated_at = ?
                    WHERE media_key = ?
                    """,
                    (
                        title, media_type, series_key, season_number, episode_number,
                        float(position_seconds), float(runtime_seconds), float(runtime_seconds),
                        poster_url, source, now_iso, media_key,
                    ),
                )
            await self._db.commit()
        return {"media_key": media_key, "position_seconds": float(position_seconds), "status": "active", "updated_at": now_iso}

    async def expire_stale_bookmarks(
        self,
        *,
        days: int = BOOKMARK_AUTO_DROP_DAYS,
        now: Optional[datetime] = None,
    ) -> int:
        """Auto-mark active bookmarks older than 14 days as `dropped`."""
        await self.initialize()
        assert self._db is not None
        ref = now or _utc_now()
        cutoff = _utc_iso(ref - timedelta(days=max(1, int(days))))
        now_iso = _utc_iso(ref)

        async with self._write_lock:
            cur = await self._db.execute(
                "SELECT id, series_key FROM watch_bookmarks WHERE status = 'active' AND updated_at < ?",
                (cutoff,),
            )
            stale = await cur.fetchall()
            if not stale:
                return 0
            await self._db.execute(
                "UPDATE watch_bookmarks SET status = 'dropped', updated_at = ? WHERE status = 'active' AND updated_at < ?",
                (now_iso, cutoff),
            )
            for row in stale:
                skey = row["series_key"]
                if skey:
                    await self._db.execute(
                        "UPDATE series_memory SET status = 'dropped', updated_at = ? WHERE series_key = ? AND status = 'watching'",
                        (now_iso, skey),
                    )
            await self._db.commit()
        return len(stale)

    async def list_bookmarks(self, *, status: str = "active", limit: int = 20) -> List[Dict[str, Any]]:
        await self.initialize()
        await self.expire_stale_bookmarks()
        assert self._db is not None
        cur = await self._db.execute(
            "SELECT * FROM watch_bookmarks WHERE status = ? ORDER BY updated_at DESC LIMIT ?",
            (status, max(1, min(100, int(limit)))),
        )
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

    # --- Watchlist ------------------------------------------------------

    async def add_to_watchlist(
        self,
        *,
        title: str,
        media_key: Optional[str] = None,
        media_type: str = "movie",
        source_hint: str = "manual",
        recommended_by: str = "player",
        priority: int = 0,
        notes: str = "",
        poster_url: Optional[str] = None,
        is_18_plus: bool = False,
    ) -> Dict[str, Any]:
        await self.initialize()
        assert self._db is not None
        clean_title = (title or "").strip()
        if not clean_title:
            raise ValueError("Watchlist title cannot be empty")
        mkey = (media_key or f"wl:{_slugify(clean_title)}").strip()
        now_iso = _utc_iso()
        wid = uuid.uuid4().hex[:16]
        async with self._write_lock:
            cur = await self._db.execute("SELECT * FROM watchlist WHERE media_key = ?", (mkey,))
            existing = await cur.fetchone()
            if existing is None:
                await self._db.execute(
                    """
                    INSERT INTO watchlist (
                        id, title, media_key, media_type, source_hint, recommended_by,
                        status, priority, notes, poster_url, is_18_plus, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'planned', ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        wid, clean_title, mkey, media_type, source_hint, recommended_by,
                        int(priority), notes, poster_url, 1 if is_18_plus else 0, now_iso, now_iso,
                    ),
                )
            else:
                wid = existing["id"]
                await self._db.execute(
                    """
                    UPDATE watchlist
                    SET title = ?, notes = CASE WHEN ? != '' THEN ? ELSE notes END,
                        priority = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (clean_title, notes, notes, int(priority), now_iso, wid),
                )
            await self._db.commit()
        cur = await self._db.execute("SELECT * FROM watchlist WHERE id = ?", (wid,))
        row = await cur.fetchone()
        return dict(row) if row else {"id": wid, "title": clean_title, "media_key": mkey}

    async def update_watchlist_status(self, item_id: str, status: str) -> Optional[Dict[str, Any]]:
        await self.initialize()
        assert self._db is not None
        allowed = {"planned", "watching", "watched", "dropped"}
        st = (status or "").strip().lower()
        if st not in allowed:
            raise ValueError(f"Invalid watchlist status: {status!r}")
        async with self._write_lock:
            await self._db.execute(
                "UPDATE watchlist SET status = ?, updated_at = ? WHERE id = ? OR media_key = ?",
                (st, _utc_iso(), item_id, item_id),
            )
            await self._db.commit()
        cur = await self._db.execute("SELECT * FROM watchlist WHERE id = ? OR media_key = ?", (item_id, item_id))
        row = await cur.fetchone()
        return dict(row) if row else None

    async def list_watchlist(
        self,
        *,
        status: Optional[str] = None,
        limit: int = 50,
        privacy_state: Optional[Any] = None,
    ) -> List[Dict[str, Any]]:
        await self.initialize()
        assert self._db is not None
        _, guest_on, shield_on = self._privacy_flags(privacy_state)
        sql = "SELECT * FROM watchlist"
        clauses: List[str] = []
        params: List[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if guest_on or shield_on:
            clauses.append("is_18_plus = 0")
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY priority DESC, updated_at DESC LIMIT ?"
        params.append(max(1, min(200, int(limit))))
        cur = await self._db.execute(sql, tuple(params))
        return [dict(r) for r in await cur.fetchall()]

    # --- Utterance Processing (Noise Isolation + Watchlist Capture) -----

    async def process_watch_utterance(
        self,
        utterance: str,
        *,
        explicit_remember: bool = False,
    ) -> Dict[str, Any]:
        """
        Process player speech during a Watch-Together session:
        - Isolates cinema chatter from `facts` FTS5
        - Saves genuine personal facts about the player to `memory_store`
        - Captures `"надо бы глянуть X"` into `watchlist`
        """
        is_noise, personal_facts = extract_personal_life_facts(utterance, explicit_remember=explicit_remember)
        saved_fact_ids: List[str] = []
        if personal_facts and self.memory_store is not None:
            saver = getattr(self.memory_store, "remember_fact", None) or getattr(self.memory_store, "add_fact", None)
            if callable(saver):
                for fact in personal_facts:
                    try:
                        fid = await saver(fact)
                        saved_fact_ids.append(str(fid))
                    except Exception as exc:
                        logger.warning("Failed to persist personal fact during watch: %s", exc)

        wl_added: Optional[Dict[str, Any]] = None
        wl_title = extract_watchlist_title(utterance)
        if wl_title:
            wl_added = await self.add_to_watchlist(
                title=wl_title,
                source_hint="chat_capture",
                recommended_by="player",
            )

        return {
            "is_cinema_noise": is_noise,
            "indexed_in_fts5": len(saved_fact_ids) > 0,
            "saved_fact_ids": saved_fact_ids,
            "watchlist_added": wl_added,
        }

    # --- Shelf / Stats / Anniversaries ---------------------------------

    async def get_anniversaries(
        self,
        *,
        min_rating: float = 9.0,
        window_days: int = 7,
        now: Optional[datetime] = None,
        privacy_state: Optional[Any] = None,
    ) -> List[Dict[str, Any]]:
        await self.initialize()
        assert self._db is not None
        intimacy_on, guest_on, shield_on = self._privacy_flags(privacy_state)
        ref = now or _utc_now()
        cur = await self._db.execute(
            """
            SELECT * FROM shared_experiences
            WHERE (COALESCE(user_rating, 0) >= ? OR COALESCE(monika_rating, 0) >= ?)
            ORDER BY watched_at DESC
            """,
            (float(min_rating), float(min_rating)),
        )
        rows = await cur.fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            if bool(r["is_spicy_tease"]) and (guest_on or shield_on or not intimacy_on):
                continue
            try:
                wdt = datetime.fromisoformat(str(r["watched_at"]).replace("Z", "+00:00"))
                if wdt.tzinfo is None:
                    wdt = wdt.replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            years = ref.year - wdt.year
            if years < 1:
                continue
            anniv = wdt.replace(year=ref.year)
            if abs((ref - anniv).days) <= window_days:
                out.append({
                    "id": r["id"],
                    "title": r["title"],
                    "years_ago": years,
                    "watched_at": r["watched_at"],
                    "user_rating": r["user_rating"],
                    "monika_rating": r["monika_rating"],
                    "poster_url": r["poster_url"],
                })
        return out

    async def get_shelf(self, *, privacy_state: Optional[Any] = None, limit: int = 40) -> Dict[str, Any]:
        await self.initialize()
        assert self._db is not None
        intimacy_on, guest_on, shield_on = self._privacy_flags(privacy_state)
        experiences = await self.list_experiences(limit=limit, privacy_state=privacy_state)
        bookmarks = await self.list_bookmarks(status="active", limit=20)
        watchlist = await self.list_watchlist(limit=30, privacy_state=privacy_state)

        series_sql = "SELECT * FROM series_memory"
        if guest_on or shield_on:
            series_sql += " WHERE is_18_plus = 0"
        series_sql += " ORDER BY updated_at DESC LIMIT 30"
        cur = await self._db.execute(series_sql)
        series_cards = [
            {
                "series_key": r["series_key"],
                "series_title": r["series_title"],
                "status": r["status"],
                "last_season": r["last_season"],
                "last_episode": r["last_episode"],
                "summary_lines": r["summary_lines"],
                "theories": json.loads(r["theories_json"] or "[]"),
                "is_18_plus": bool(r["is_18_plus"]),
                "updated_at": r["updated_at"],
            }
            for r in await cur.fetchall()
        ]

        cur_stats = await self._db.execute(
            "SELECT COUNT(*) AS cnt, COALESCE(SUM(CASE WHEN watched_seconds > 0 THEN watched_seconds ELSE duration_seconds END), 0) AS total_sec FROM shared_experiences"
        )
        st_row = await cur_stats.fetchone()
        total_watched_count = int(st_row["cnt"]) if st_row else 0
        total_hours = round((float(st_row["total_sec"]) if st_row else 0.0) / 3600.0, 2)

        return {
            "stats": {
                "total_watched": total_watched_count,
                "total_hours": total_hours,
                "active_bookmarks": len(bookmarks),
                "watchlist_count": len(watchlist),
            },
            "continue_watching": bookmarks,
            "experiences": experiences,
            "series_cards": series_cards,
            "watchlist": watchlist,
            "anniversaries": await self.get_anniversaries(privacy_state=privacy_state),
        }


__all__ = [
    "BOOKMARK_AUTO_DROP_DAYS",
    "LONG_YOUTUBE_CREDITS_SECONDS",
    "MIN_WATCH_DURATION_SECONDS",
    "SERIES_CARD_MAX_LINES",
    "SharedExperiencesStore",
    "extract_personal_life_facts",
    "extract_watchlist_title",
    "should_trigger_credits_discussion",
]
