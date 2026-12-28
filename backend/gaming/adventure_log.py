"""AdventureLogStore: SQLite adventure_log + colony_chronicles + gaming_habits + Photo Album + Awakening hook."""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import re
from typing import Any, Callable, Dict, List, Optional
import uuid

from backend.perception.vision import VisionValidationError, detect_image_mime
from backend.storage.sqlite_manager import SQLiteConnectionManager

logger = logging.getLogger("monika.gaming.adventure_log")

MIN_PERSIST_DURATION_SECONDS = 300.0  # < 5 minutes never pollutes adventure_log / facts FTS5!

_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{4,64}$")

_MINOR_NEW_GAME_JOY_CAPABILITY: Dict[str, Any] = {
    "id": "minor_new_game_joy",
    "branch": "games",
    "tier": "minor",
    "priority": 11,
    "affection_gain": 2,
    "ru": {
        "title": "Новый мир вдвоём",
        "director_frame": "Ты впервые заглянула вместе с игроком в новую игру — короткая тёплая радость от совместного открытия.",
        "sprite_arc": ["1sua", "1hub"],
        "voice_tags": ["[excited]"],
        "hint": "Запусти любую новую игру вместе с Моникой.",
        "support_hint": "Игровая сессия получилась слишком короткой — заглянем ещё раз.",
    },
    "en": {
        "title": "New World Together",
        "director_frame": "Brief shared excitement entering a new game together.",
        "sprite_arc": ["1sua", "1hub"],
        "voice_tags": ["[excited]"],
        "hint": "Start a new game session with Monika.",
        "support_hint": "Session was brief — next time!",
    },
}


class AdventureLogStore:
    """
    Isolated gaming memory & chronicles store in `memory.db` (WAL mode, compatible with `chess_games`):
    - Sessions < 5 minutes (`< 300s`) and noisy combat events are NEVER written to `facts` FTS5.
    - Completed sessions (`>= 300s`) write 1 summary card to `adventure_log`, update `gaming_habits`,
      and export a readable note to `memory_diary/gaming/`.
    - Supports `colony_chronicles`, photo moments (`📸`), and Awakening Senses (`MilestoneEngine`).
    """

    def __init__(
        self,
        db_path: str | Path,
        *,
        diary_dir: Optional[str | Path] = None,
        milestone_engine: Optional[Any] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db_path = str(Path(db_path).resolve())
        base_diary = Path(diary_dir) if diary_dir else Path(self.db_path).resolve().parent.parent / "memory_diary"
        self.gaming_diary_dir = base_diary / "gaming"
        self.photos_dir = self.gaming_diary_dir / "photos"
        self.milestone_engine = milestone_engine
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))

        self._manager: Optional[SQLiteConnectionManager] = None
        self._db: Any = None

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
                CREATE TABLE IF NOT EXISTS adventure_log (
                    id TEXT PRIMARY KEY,
                    game_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    result TEXT NOT NULL,
                    duration_seconds REAL NOT NULL,
                    highlights_json TEXT DEFAULT '[]',
                    photo_path TEXT DEFAULT '',
                    diary_path TEXT DEFAULT '',
                    summary_text TEXT DEFAULT '',
                    company_mode INTEGER NOT NULL DEFAULT 0,
                    finished_at TEXT NOT NULL
                )
                """
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS colony_chronicles (
                    id TEXT PRIMARY KEY,
                    game_id TEXT NOT NULL,
                    colony_name TEXT NOT NULL,
                    day_in_game INTEGER NOT NULL DEFAULT 1,
                    entry_type TEXT NOT NULL DEFAULT 'chronicle',
                    summary TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS gaming_habits (
                    game_id TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    sessions_count INTEGER NOT NULL DEFAULT 0,
                    total_seconds REAL NOT NULL DEFAULT 0.0,
                    last_played_at TEXT NOT NULL,
                    preferred_style TEXT NOT NULL DEFAULT 'meta',
                    notes_json TEXT DEFAULT '{}'
                )
                """
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS gaming_photos (
                    id TEXT PRIMARY KEY,
                    game_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    caption TEXT NOT NULL DEFAULT '',
                    image_path TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )

        await self._ensure_gaming_milestones()

    async def _ensure_gaming_milestones(self) -> None:
        me = self.milestone_engine
        if me is None:
            return
        caps = getattr(me, "capabilities", None)
        if isinstance(caps, dict) and "minor_new_game_joy" not in caps:
            caps["minor_new_game_joy"] = dict(_MINOR_NEW_GAME_JOY_CAPABILITY)
            if getattr(me, "_db", None) is not None and hasattr(me, "_sync_catalog_and_migrate"):
                try:
                    await me._sync_catalog_and_migrate()
                except Exception:
                    pass

    async def close(self) -> None:
        if self._manager is not None:
            self._db = None
            mgr = self._manager
            self._manager = None
            await mgr.release()

    async def trigger_awakening_on_transfer(self, *, game_id: str, mode: str, title: str) -> None:
        me = self.milestone_engine
        if me is None:
            return
        await self._ensure_gaming_milestones()
        try:
            if mode == "embodied" and hasattr(me, "record_capability_success"):
                await me.record_capability_success(
                    "first_game_embodiment",
                    channel="gaming",
                    context_meta={"game_id": game_id, "title": title, "mode": mode},
                )
            if hasattr(me, "record_capability_success"):
                await me.record_capability_success(
                    "minor_new_game_joy",
                    channel="gaming",
                    context_meta={"game_id": game_id, "title": title},
                )
        except Exception:
            logger.debug("Gaming milestone hook skipped", exc_info=True)

    async def record_session_end(
        self,
        *,
        session_id: str,
        game_id: str,
        title: str,
        mode: str,
        duration_seconds: float,
        result: str = "completed",
        highlights: Optional[List[str]] = None,
        summary_text: str = "",
        company_mode: bool = False,
        preferred_style: str = "meta",
        photo_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        dur = max(0.0, float(duration_seconds or 0.0))
        if dur < MIN_PERSIST_DURATION_SECONDS:
            return {
                "persisted": False,
                "reason": "short_session_under_5_min",
                "duration_seconds": dur,
            }

        if self._db is None or self._manager is None:
            return {"persisted": False, "reason": "store_not_initialized"}

        now = self._now_fn()
        now_iso = now.isoformat()
        clean_highlights = [str(h).strip()[:200] for h in (highlights or []) if str(h).strip()][:12]
        clean_summary = (summary_text or f"Сыграли вместе в {title} ({int(dur // 60)} мин).").strip()[:1000]

        diary_path = ""
        try:
            self.gaming_diary_dir.mkdir(parents=True, exist_ok=True)
            safe_slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", game_id).strip("_") or "game"
            md_file = self.gaming_diary_dir / f"{now.strftime('%Y-%m-%d')}_{safe_slug}_{session_id[:8]}.md"
            lines = [
                f"# Игровая сессия: {title}",
                f"- Дата: {now.strftime('%Y-%m-%d %H:%M')}",
                f"- Режим: {mode} | Стиль: {preferred_style} | Длительность: {int(dur // 60)} мин",
                f"- Итог: {result}",
                "",
                clean_summary,
            ]
            if clean_highlights:
                lines.append("")
                lines.append("## Яркие моменты")
                for h in clean_highlights:
                    lines.append(f"- {h}")
            md_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
            diary_path = str(md_file)
        except Exception as exc:
            logger.warning("Failed to export gaming diary markdown: %s", exc)

        entry_id = f"adv_{uuid.uuid4().hex[:12]}"
        async with self._manager.write_transaction():
            await self._db.execute(
                """
                INSERT INTO adventure_log (
                    id, game_id, title, mode, result, duration_seconds,
                    highlights_json, photo_path, diary_path, summary_text,
                    company_mode, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry_id,
                    game_id,
                    title,
                    mode,
                    result,
                    dur,
                    json.dumps(clean_highlights, ensure_ascii=False),
                    photo_id or "",
                    diary_path,
                    clean_summary,
                    1 if company_mode else 0,
                    now_iso,
                ),
            )
            await self._db.execute(
                """
                INSERT INTO gaming_habits (
                    game_id, display_name, sessions_count, total_seconds, last_played_at, preferred_style, notes_json
                ) VALUES (?, ?, 1, ?, ?, ?, '{}')
                ON CONFLICT(game_id) DO UPDATE SET
                    display_name = excluded.display_name,
                    sessions_count = gaming_habits.sessions_count + 1,
                    total_seconds = gaming_habits.total_seconds + excluded.total_seconds,
                    last_played_at = excluded.last_played_at,
                    preferred_style = excluded.preferred_style
                """,
                (game_id, title, dur, now_iso, preferred_style),
            )

        return {
            "persisted": True,
            "id": entry_id,
            "diary_path": diary_path,
            "duration_seconds": dur,
        }

    async def add_colony_chronicle(
        self,
        *,
        game_id: str,
        colony_name: str,
        summary: str,
        day_in_game: int = 1,
        entry_type: str = "chronicle",
    ) -> Dict[str, Any]:
        if self._db is None or self._manager is None:
            return {"ok": False}
        cid = f"col_{uuid.uuid4().hex[:12]}"
        now_iso = self._now_fn().isoformat()
        async with self._manager.write_transaction():
            await self._db.execute(
                """
                INSERT INTO colony_chronicles (id, game_id, colony_name, day_in_game, entry_type, summary, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (cid, game_id, colony_name[:120], int(day_in_game), entry_type[:48], summary[:1000], now_iso),
            )
        return {"ok": True, "id": cid}

    async def save_photo_moment(
        self,
        *,
        game_id: str,
        title: str,
        caption: str = "",
        image_bytes: Optional[bytes] = None,
        image_b64: Optional[str] = None,
    ) -> Dict[str, Any]:
        if self._db is None or self._manager is None:
            return {"saved": False, "reason": "store_not_initialized"}
        raw = image_bytes
        if raw is None and image_b64:
            cleaned = image_b64.split(",", 1)[-1].strip()
            try:
                raw = base64.b64decode(cleaned, validate=True)
            except Exception:
                return {"saved": False, "reason": "invalid_base64"}
        if not raw:
            return {"saved": False, "reason": "empty_image"}
        if len(raw) > 4 * 1024 * 1024:
            return {"saved": False, "reason": "image_too_large"}

        try:
            mime = detect_image_mime(raw)
        except VisionValidationError:
            return {"saved": False, "reason": "invalid_image_magic_header"}

        ext = ".png" if mime == "image/png" else ".jpg"
        pid = f"pic_{uuid.uuid4().hex[:12]}"
        self.photos_dir.mkdir(parents=True, exist_ok=True)
        out_path = self.photos_dir / f"{pid}{ext}"
        out_path.write_bytes(raw)
        now_iso = self._now_fn().isoformat()
        async with self._manager.write_transaction():
            await self._db.execute(
                """
                INSERT INTO gaming_photos (id, game_id, title, caption, image_path, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (pid, game_id, title[:120], caption[:300], out_path.name, now_iso),
            )
        return {"saved": True, "id": pid, "filename": out_path.name, "created_at": now_iso}

    async def list_entries(self, limit: int = 30) -> List[Dict[str, Any]]:
        if self._db is None:
            return []
        cur = await self._db.execute(
            """
            SELECT id, game_id, title, mode, result, duration_seconds, highlights_json,
                   photo_path, diary_path, summary_text, company_mode, finished_at
            FROM adventure_log
            ORDER BY finished_at DESC
            LIMIT ?
            """,
            (max(1, min(200, int(limit))),),
        )
        rows = await cur.fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            try:
                hl = json.loads(r[6] or "[]")
            except Exception:
                hl = []
            out.append({
                "id": r[0],
                "game_id": r[1],
                "title": r[2],
                "mode": r[3],
                "result": r[4],
                "duration_seconds": r[5],
                "highlights": hl,
                "photo_path": r[7],
                "diary_path": r[8],
                "summary_text": r[9],
                "company_mode": bool(r[10]),
                "finished_at": r[11],
            })
        return out

    async def list_habits(self, limit: int = 30) -> List[Dict[str, Any]]:
        if self._db is None:
            return []
        cur = await self._db.execute(
            """
            SELECT game_id, display_name, sessions_count, total_seconds, last_played_at, preferred_style
            FROM gaming_habits
            ORDER BY last_played_at DESC
            LIMIT ?
            """,
            (max(1, min(100, int(limit))),),
        )
        rows = await cur.fetchall()
        return [
            {
                "game_id": r[0],
                "display_name": r[1],
                "sessions_count": r[2],
                "total_seconds": r[3],
                "last_played_at": r[4],
                "preferred_style": r[5],
            }
            for r in rows
        ]

    async def list_photos(self, limit: int = 30) -> List[Dict[str, Any]]:
        if self._db is None:
            return []
        cur = await self._db.execute(
            """
            SELECT id, game_id, title, caption, image_path, created_at
            FROM gaming_photos
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (max(1, min(100, int(limit))),),
        )
        rows = await cur.fetchall()
        return [
            {
                "id": r[0],
                "game_id": r[1],
                "title": r[2],
                "caption": r[3],
                "filename": r[4],
                "created_at": r[5],
            }
            for r in rows
        ]

    async def get_photo_file(self, photo_id: str) -> Optional[Path]:
        if self._db is None or not _SAFE_ID_RE.match(str(photo_id or "")):
            return None
        cur = await self._db.execute("SELECT image_path FROM gaming_photos WHERE id = ?", (photo_id,))
        row = await cur.fetchone()
        if not row or not row[0]:
            return None
        fname = Path(str(row[0])).name
        candidate = (self.photos_dir / fname).resolve(strict=False)
        base = self.photos_dir.resolve(strict=False)
        if not candidate.is_relative_to(base) or not candidate.is_file():
            return None
        return candidate
