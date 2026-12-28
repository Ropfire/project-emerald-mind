"""ChessSessionManager implementing strict N.E.K.O. MemoryPolicy, freshness cancel (>2 ply), and PGN export."""
from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from backend.storage.sqlite_manager import SQLiteConnectionManager

logger = logging.getLogger("monika.chess.session")


class ChessSessionManager:
    """
    RAM buffer + SQLite `chess_games` (compatible with adventure_log).
    Strict MemoryPolicy:
    - Zero per-move writes into MemoryStore `facts` FTS5.
    - Stale check: if current_ply - req_ply > 2 -> cancel stale commentary.
    - Aborted games < 10s OR < 4 plies are discarded without DB/PGN pollution.
    - Valid finished games persist 1 summary card + PGN in memory_diary/gaming/chess/.
    """

    def __init__(
        self,
        db_path: str | Path,
        *,
        diary_dir: Optional[str | Path] = None,
        mood_engine: Optional[Any] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db_path = str(Path(db_path).resolve())
        base_diary = Path(diary_dir) if diary_dir else Path(self.db_path).resolve().parent.parent / "memory_diary"
        self.pgn_dir = base_diary / "gaming" / "chess"
        self.mood_engine = mood_engine
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))

        self.active_games: Dict[str, Dict[str, Any]] = {}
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
                CREATE TABLE IF NOT EXISTS chess_games (
                    id TEXT PRIMARY KEY,
                    mode TEXT NOT NULL,
                    result TEXT NOT NULL,
                    winner TEXT NOT NULL,
                    ply_count INTEGER NOT NULL,
                    duration_seconds REAL NOT NULL,
                    opening_eco TEXT,
                    opening_name TEXT,
                    highlights_json TEXT DEFAULT '[]',
                    pgn_path TEXT DEFAULT '',
                    summary_text TEXT DEFAULT '',
                    finished_at TEXT NOT NULL
                )
                """
            )

    async def close(self) -> None:
        if self._manager is not None:
            self._db = None
            mgr = self._manager
            self._manager = None
            await mgr.release()

    def register_move_state(
        self,
        *,
        game_id: str,
        ply_number: int,
        mode: str = "classic",
        opening_eco: Optional[str] = None,
        opening_name: Optional[str] = None,
        move_uci: str = "",
        tags: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        now = self._now_fn()
        sess = self.active_games.get(game_id)
        if sess is None:
            sess = {
                "game_id": game_id,
                "mode": mode,
                "started_at": now,
                "current_ply": ply_number,
                "opening_eco": opening_eco,
                "opening_name": opening_name,
                "moves": [],
                "highlights": [],
            }
            self.active_games[game_id] = sess
            if len(self.active_games) > 50:
                for old_gid in list(self.active_games.keys())[: len(self.active_games) - 50]:
                    self.active_games.pop(old_gid, None)
        if ply_number > sess["current_ply"]:
            sess["current_ply"] = ply_number
        if move_uci and (not sess["moves"] or sess["moves"][-1] != move_uci):
            sess["moves"].append(move_uci)
        if opening_name and not sess.get("opening_name"):
            sess["opening_eco"] = opening_eco
            sess["opening_name"] = opening_name
        for t in (tags or []):
            if t in ("blunder", "fork", "queen_capture", "promotion", "mate_in_1") and t not in sess["highlights"]:
                sess["highlights"].append(t)
        return sess

    def is_request_stale(self, *, game_id: str, req_ply: int) -> bool:
        sess = self.active_games.get(game_id)
        if sess is None:
            return False
        return (int(sess["current_ply"]) - int(req_ply)) > 2

    async def finish_game(
        self,
        *,
        game_id: str,
        result: str,  # "1-0" | "0-1" | "1/2-1/2" | "abort"
        winner: str,  # "player" | "monika" | "draw" | "aborted"
        mode: str = "classic",
        pgn_text: str = "",
        duration_seconds: Optional[float] = None,
        ply_count: Optional[int] = None,
    ) -> Dict[str, Any]:
        sess = self.active_games.pop(game_id, None) or {}
        now = self._now_fn()
        plies = int(ply_count if ply_count is not None else sess.get("current_ply") or 0)
        if duration_seconds is not None:
            dur = float(duration_seconds)
        elif sess.get("started_at") is not None:
            dur = max(0.0, (now - sess["started_at"]).total_seconds())
        else:
            dur = 0.0

        # MemoryPolicy: discard quick quit (<10s or <4 half-moves)
        if result == "abort" or dur < 10.0 or plies < 4:
            return {"persisted": False, "reason": "too_short", "duration_seconds": dur, "ply_count": plies}

        opening_eco = sess.get("opening_eco")
        opening_name = sess.get("opening_name") or ("Шахматы 960" if mode == "chess960" else "Классические шахматы")
        highlights = list(sess.get("highlights") or [])

        # Save .pgn file
        self.pgn_dir.mkdir(parents=True, exist_ok=True)
        safe_id = "".join(c for c in game_id if c.isalnum() or c in "-_")[:24] or uuid.uuid4().hex[:8]
        pgn_filename = f"chess_{now.strftime('%Y%m%d_%H%M%S')}_{safe_id}.pgn"
        pgn_file = self.pgn_dir / pgn_filename
        if not pgn_text.strip():
            pgn_text = (
                f'[Event "MAS {mode}"]\n'
                f'[Date "{now.strftime("%Y.%m.%d")}"]\n'
                f'[Result "{result}"]\n\n'
                + " ".join(sess.get("moves") or [])
                + f" {result}\n"
            )
        pgn_file.write_text(pgn_text, encoding="utf-8")

        if winner == "monika":
            summary = f"Победа Моники ({opening_name}, {plies} полуходов). Сказала тёплое напутствие без тильта."
        elif winner == "player":
            summary = f"Победа игрока ({opening_name}, {plies} полуходов). Отличный тактический расчёт!"
        else:
            summary = f"Боевая ничья ({opening_name}, {plies} полуходов)."

        if self._manager is not None:
            async with self._manager.write_transaction() as conn:
                await conn.execute(
                    """
                    INSERT OR REPLACE INTO chess_games
                    (id, mode, result, winner, ply_count, duration_seconds, opening_eco, opening_name, highlights_json, pgn_path, summary_text, finished_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        safe_id,
                        mode,
                        result,
                        winner,
                        plies,
                        round(dur, 1),
                        opening_eco,
                        opening_name,
                        json.dumps(highlights, ensure_ascii=False),
                        pgn_filename,
                        summary,
                        now.isoformat(),
                    ),
                )

        if self.mood_engine is not None and hasattr(self.mood_engine, "apply_milestone_boost"):
            try:
                self.mood_engine.apply_milestone_boost(valence=0.10, energy=0.10, warmth=0.12)
            except Exception:
                pass

        return {
            "persisted": True,
            "game_id": safe_id,
            "result": result,
            "winner": winner,
            "opening_name": opening_name,
            "pgn_filename": pgn_filename,
            "summary": summary,
        }

    async def get_history(self, *, limit: int = 25) -> Dict[str, Any]:
        if self._db is None:
            return {"games": [], "stats": {"player_wins": 0, "monika_wins": 0, "draws": 0, "favorite_opening": None}}
        cur = await self._db.execute(
            "SELECT * FROM chess_games ORDER BY finished_at DESC LIMIT ?",
            (limit,),
        )
        cols = [d[0] for d in cur.description]
        games = [dict(zip(cols, r)) for r in await cur.fetchall()]
        pw = sum(1 for g in games if g["winner"] == "player")
        mw = sum(1 for g in games if g["winner"] == "monika")
        dr = sum(1 for g in games if g["winner"] == "draw")
        openings: Dict[str, int] = {}
        for g in games:
            op = g.get("opening_name")
            if op:
                openings[op] = openings.get(op, 0) + 1
        fav = max(openings, key=openings.get) if openings else None
        return {
            "games": games,
            "stats": {"player_wins": pw, "monika_wins": mw, "draws": dr, "favorite_opening": fav},
        }

    async def get_pgn(self, game_id: str) -> Optional[str]:
        safe_id = "".join(c for c in game_id if c.isalnum() or c in "-_")
        if self._db is None or not safe_id:
            return None
        cur = await self._db.execute("SELECT pgn_path FROM chess_games WHERE id = ?", (safe_id,))
        row = await cur.fetchone()
        if row is None or not row[0]:
            return None
        target = (self.pgn_dir / Path(str(row[0])).name).resolve()
        if not target.is_relative_to(self.pgn_dir.resolve()) or not target.is_file():
            return None
        return target.read_text(encoding="utf-8")
