"""RPG Coding Progression (levels 1-100), Holy Graph DAG, and 1/day Idle practice hook."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import re
from typing import Any, Callable, Dict, List, Optional
import uuid

import aiosqlite
import yaml

logger = logging.getLogger("monika.sandbox.progression")

DEFAULT_GRAPH_PATH = Path(__file__).resolve().parent / "curriculum_graph.yaml"
MIN_LEVEL = 1
MAX_LEVEL = 100


def xp_to_next(level: int) -> int:
    """Smooth RPG XP curve for levels 1..99 (returns 0 at level 100+)."""
    lvl = int(level)
    if lvl < MIN_LEVEL or lvl >= MAX_LEVEL:
        return 0
    return int(80 + 20 * lvl + 4 * (lvl ** 1.35))


def ring_for_level(level: int) -> int:
    """Map level 1..100 to Holy Graph ring 0..3 (milestones at 1 / 10 / 25 / 45)."""
    lvl = max(MIN_LEVEL, min(MAX_LEVEL, int(level)))
    if lvl >= 45:
        return 3
    if lvl >= 25:
        return 2
    if lvl >= 10:
        return 1
    return 0


def compute_level_from_xp(total_xp: int) -> Dict[str, Any]:
    """Compute `(level, xp_in_level, xp_to_next, progress_pct)` from cumulative XP."""
    remaining = max(0, int(total_xp))
    level = MIN_LEVEL
    while level < MAX_LEVEL:
        needed = xp_to_next(level)
        if needed <= 0 or remaining < needed:
            break
        remaining -= needed
        level += 1
    needed_next = xp_to_next(level)
    if level >= MAX_LEVEL or needed_next <= 0:
        return {
            "level": MAX_LEVEL,
            "xp_in_level": 0,
            "xp_to_next": 0,
            "progress_pct": 100.0,
        }
    pct = round(min(100.0, (remaining / float(needed_next)) * 100.0), 1)
    return {
        "level": level,
        "xp_in_level": remaining,
        "xp_to_next": needed_next,
        "progress_pct": pct,
    }


def _slugify(value: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_]+", "_", (value or "").strip().lower()).strip("_")
    return cleaned[:40] or "custom_topic"


class CurriculumGraph:
    """Validated DAG loader for `curriculum_graph.yaml`."""

    def __init__(self, graph_path: Optional[Path] = None) -> None:
        self.graph_path = Path(graph_path or DEFAULT_GRAPH_PATH)
        self.title: str = "Holy Graph"
        self.rings: List[Dict[str, Any]] = []
        self.nodes: List[Dict[str, Any]] = []
        self._by_id: Dict[str, Dict[str, Any]] = {}
        self.reload()

    def reload(self) -> None:
        if not self.graph_path.is_file():
            raise FileNotFoundError(f"Curriculum graph not found: {self.graph_path}")
        raw = yaml.safe_load(self.graph_path.read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict):
            raise ValueError("curriculum_graph.yaml must be a mapping")
        self.title = str(raw.get("title") or "Holy Graph")
        self.rings = [dict(r) for r in (raw.get("rings") or []) if isinstance(r, dict)]
        nodes_raw = [dict(n) for n in (raw.get("nodes") or []) if isinstance(n, dict)]

        seen: set[str] = set()
        normalized: List[Dict[str, Any]] = []
        for idx, node in enumerate(nodes_raw):
            nid = str(node.get("id") or "").strip()
            if not nid:
                raise ValueError(f"Curriculum node #{idx} is missing 'id'")
            if nid in seen:
                raise ValueError(f"Duplicate curriculum node id: {nid}")
            seen.add(nid)
            prereqs = [str(p).strip() for p in (node.get("prerequisites") or []) if str(p).strip()]
            normalized.append(
                {
                    "id": nid,
                    "title": str(node.get("title") or nid),
                    "ring": int(node.get("ring", 0)),
                    "min_level": max(MIN_LEVEL, min(MAX_LEVEL, int(node.get("min_level", 1)))),
                    "prerequisites": prereqs,
                    "category": str(node.get("category") or "cs_basics"),
                    "source_ref": str(node.get("source_ref") or ""),
                    "description": str(node.get("description") or ""),
                    "xp_reward": max(10, int(node.get("xp_reward", 50))),
                    "is_capstone": bool(node.get("is_capstone", False)),
                    "x": int(node.get("x", 100 + (idx % 8) * 90)),
                    "y": int(node.get("y", 100 + (idx // 8) * 90)),
                    "unlocks": [str(u) for u in (node.get("unlocks") or [])],
                    "is_custom": False,
                }
            )
        self.nodes = normalized
        self._by_id = {n["id"]: n for n in normalized}
        self.validate_dag()

    def validate_dag(self) -> List[str]:
        """Verify all prerequisites exist and the graph is strictly acyclic (Kahn's topo sort)."""
        in_degree: Dict[str, int] = {n["id"]: 0 for n in self.nodes}
        children: Dict[str, List[str]] = {n["id"]: [] for n in self.nodes}
        for node in self.nodes:
            nid = node["id"]
            for pre in node["prerequisites"]:
                if pre not in self._by_id:
                    raise ValueError(f"Node '{nid}' references unknown prerequisite '{pre}'")
                if pre == nid:
                    raise ValueError(f"Node '{nid}' cannot depend on itself")
                in_degree[nid] += 1
                children[pre].append(nid)

        queue = [nid for nid, deg in in_degree.items() if deg == 0]
        order: List[str] = []
        while queue:
            cur = queue.pop(0)
            order.append(cur)
            for nxt in children[cur]:
                in_degree[nxt] -= 1
                if in_degree[nxt] == 0:
                    queue.append(nxt)

        if len(order) != len(self.nodes):
            raise ValueError("Cycle detected in curriculum_graph.yaml")
        return order

    def get_node(self, node_id: str) -> Optional[Dict[str, Any]]:
        item = self._by_id.get(node_id)
        return dict(item) if item is not None else None


class CodingProgression:
    """Persistent RPG progression (1..100), Holy Graph projects, and 1/day Idle practice."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        graph_path: Optional[Path] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.graph = CurriculumGraph(graph_path)
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._db: Optional[aiosqlite.Connection] = None

    def _now(self) -> datetime:
        dt = self._now_fn()
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt

    async def _ensure_db(self) -> aiosqlite.Connection:
        if self._db is None:
            await self.initialize()
        assert self._db is not None
        return self._db

    async def initialize(self) -> None:
        if self._db is not None:
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(str(self.db_path))
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA synchronous=NORMAL")
        await conn.execute("PRAGMA busy_timeout=5000")

        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS coding_progression (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                level INTEGER NOT NULL DEFAULT 1,
                total_xp INTEGER NOT NULL DEFAULT 0,
                daily_xp_date TEXT NOT NULL DEFAULT '',
                daily_xp INTEGER NOT NULL DEFAULT 0,
                daily_xp_cap INTEGER NOT NULL DEFAULT 500,
                lessons_completed INTEGER NOT NULL DEFAULT 0,
                manual_override_level INTEGER DEFAULT NULL,
                ring INTEGER NOT NULL DEFAULT 0,
                last_idle_practice_date TEXT NOT NULL DEFAULT '',
                idle_practices_count INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT ''
            )
            """
        )

        # Compatibility migration when `ide_service.py` created `coding_progression` first
        async with conn.execute("PRAGMA table_info(coding_progression)") as cur:
            cols = {str(row["name"]) for row in await cur.fetchall()}
        for col_name, col_ddl in (
            ("manual_override_level", "INTEGER DEFAULT NULL"),
            ("ring", "INTEGER NOT NULL DEFAULT 0"),
            ("last_idle_practice_date", "TEXT NOT NULL DEFAULT ''"),
            ("idle_practices_count", "INTEGER NOT NULL DEFAULT 0"),
            ("updated_at", "TEXT NOT NULL DEFAULT ''"),
        ):
            if col_name not in cols:
                await conn.execute(f"ALTER TABLE coding_progression ADD COLUMN {col_name} {col_ddl}")

        await conn.execute(
            """
            INSERT OR IGNORE INTO coding_progression (id, level, total_xp, daily_xp_cap, ring, updated_at)
            VALUES (1, 1, 0, 500, 0, ?)
            """,
            (self._now().isoformat(),),
        )

        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS coding_projects (
                node_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                ring INTEGER NOT NULL DEFAULT 0,
                min_level INTEGER NOT NULL DEFAULT 1,
                prerequisites_json TEXT NOT NULL DEFAULT '[]',
                category TEXT NOT NULL DEFAULT 'custom',
                source_ref TEXT NOT NULL DEFAULT 'Игрок (Custom Track)',
                is_custom INTEGER NOT NULL DEFAULT 0,
                is_capstone INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'locked',
                manual_unlocked INTEGER NOT NULL DEFAULT 0,
                steps_json TEXT NOT NULL DEFAULT '[]',
                test_summary TEXT NOT NULL DEFAULT '',
                peer_review_verdict TEXT NOT NULL DEFAULT '',
                peer_review_comment TEXT NOT NULL DEFAULT '',
                xp_reward INTEGER NOT NULL DEFAULT 100,
                pos_x INTEGER NOT NULL DEFAULT 460,
                pos_y INTEGER NOT NULL DEFAULT 260,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT NOT NULL DEFAULT ''
            )
            """
        )

        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS coding_journal (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                node_id TEXT NOT NULL DEFAULT '',
                summary TEXT NOT NULL,
                xp_delta INTEGER NOT NULL DEFAULT 0,
                details_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            )
            """
        )
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_coding_journal_created ON coding_journal(id DESC)"
        )
        await conn.commit()
        self._db = conn

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    async def _log_journal(
        self,
        conn: aiosqlite.Connection,
        event_type: str,
        summary: str,
        *,
        node_id: str = "",
        xp_delta: int = 0,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        await conn.execute(
            """
            INSERT INTO coding_journal (event_type, node_id, summary, xp_delta, details_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                event_type,
                node_id,
                summary[:500],
                int(xp_delta),
                json.dumps(details or {}, ensure_ascii=False),
                self._now().isoformat(),
            ),
        )

    async def get_state(self) -> Dict[str, Any]:
        conn = await self._ensure_db()
        async with conn.execute("SELECT * FROM coding_progression WHERE id = 1") as cur:
            row = await cur.fetchone()
        data = dict(row) if row is not None else {}

        total_xp = max(0, int(data.get("total_xp") or 0))
        curve = compute_level_from_xp(total_xp)
        xp_level = curve["level"]
        override_raw = data.get("manual_override_level")
        override_level: Optional[int] = (
            max(MIN_LEVEL, min(MAX_LEVEL, int(override_raw)))
            if override_raw is not None
            else None
        )
        effective_level = override_level if override_level is not None else xp_level
        effective_ring = ring_for_level(effective_level)
        today = self._now().strftime("%Y-%m-%d")
        daily_xp = int(data.get("daily_xp") or 0) if data.get("daily_xp_date") == today else 0
        last_idle_date = str(data.get("last_idle_practice_date") or "")

        return {
            "xp_level": xp_level,
            "effective_level": effective_level,
            "manual_override_level": override_level,
            "manual_override_active": override_level is not None,
            "ring": effective_ring,
            "xp_ring": ring_for_level(xp_level),
            "total_xp": total_xp,
            "xp_in_level": curve["xp_in_level"],
            "xp_to_next": curve["xp_to_next"],
            "progress_pct": curve["progress_pct"],
            "daily_xp": daily_xp,
            "daily_xp_cap": int(data.get("daily_xp_cap") or 500),
            "lessons_completed": int(data.get("lessons_completed") or 0),
            "last_idle_practice_date": last_idle_date,
            "idle_practiced_today": last_idle_date == today,
            "idle_practices_count": int(data.get("idle_practices_count") or 0),
            "unlocked_capabilities": self._unlocked_capabilities_for_level(effective_level),
        }

    @staticmethod
    def _unlocked_capabilities_for_level(effective_level: int) -> List[str]:
        caps = ["python_lessons"]
        if effective_level >= 10:
            caps.extend(["yaml_recipes", "data_scripts"])
        if effective_level >= 25:
            caps.extend(["renpy_widgets", "em_api_get"])
        if effective_level >= 45:
            caps.extend(["rpy_minigames", "mini_mcp", "core_patch_diff"])
        return caps

    async def set_manual_override(self, level: Optional[int]) -> Dict[str, Any]:
        """Set manual override level (1..100) or clear override with None (Auto by XP)."""
        conn = await self._ensure_db()
        if level is not None:
            lvl_int = int(level)
            if lvl_int < MIN_LEVEL or lvl_int > MAX_LEVEL:
                raise ValueError(f"Level must be between {MIN_LEVEL} and {MAX_LEVEL}")
        else:
            lvl_int = None

        now_iso = self._now().isoformat()
        await conn.execute(
            """
            UPDATE coding_progression
            SET manual_override_level = ?, ring = ?, updated_at = ?
            WHERE id = 1
            """,
            (
                lvl_int,
                ring_for_level(lvl_int) if lvl_int is not None else ring_for_level((await self.get_state())["xp_level"]),
                now_iso,
            ),
        )
        msg = (
            f"Ручной переключатель уровня установлен на Ур. {lvl_int}"
            if lvl_int is not None
            else "Ручной переключатель сброшен (авто по XP)"
        )
        await self._log_journal(conn, "manual_override", msg, details={"level": lvl_int})
        await conn.commit()
        return await self.get_state()

    async def award_xp(
        self,
        amount: int,
        *,
        reason: str = "practice",
        node_id: Optional[str] = None,
        summary: str = "",
    ) -> Dict[str, Any]:
        conn = await self._ensure_db()
        delta = max(0, int(amount))
        today = self._now().strftime("%Y-%m-%d")
        async with conn.execute("SELECT * FROM coding_progression WHERE id = 1") as cur:
            row = await cur.fetchone()
        cur_state = dict(row) if row is not None else {}
        old_total = max(0, int(cur_state.get("total_xp") or 0))
        new_total = old_total + delta
        curve = compute_level_from_xp(new_total)
        cur_daily = int(cur_state.get("daily_xp") or 0) if cur_state.get("daily_xp_date") == today else 0
        new_daily = cur_daily + delta
        lessons = int(cur_state.get("lessons_completed") or 0) + (1 if reason in ("node_complete", "lesson", "defense") else 0)
        override_raw = cur_state.get("manual_override_level")
        eff_level = int(override_raw) if override_raw is not None else curve["level"]

        await conn.execute(
            """
            UPDATE coding_progression
            SET level = ?, total_xp = ?, daily_xp_date = ?, daily_xp = ?,
                lessons_completed = ?, ring = ?, updated_at = ?
            WHERE id = 1
            """,
            (
                curve["level"],
                new_total,
                today,
                new_daily,
                lessons,
                ring_for_level(eff_level),
                self._now().isoformat(),
            ),
        )
        await self._log_journal(
            conn,
            reason,
            summary or f"+{delta} XP ({reason})",
            node_id=node_id or "",
            xp_delta=delta,
        )
        await conn.commit()
        state = await self.get_state()
        state["xp_awarded"] = delta
        return state

    async def _load_project_rows(self, conn: aiosqlite.Connection) -> Dict[str, Dict[str, Any]]:
        async with conn.execute("SELECT * FROM coding_projects") as cur:
            rows = await cur.fetchall()
        out: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            d = dict(row)
            try:
                d["prerequisites"] = json.loads(d.get("prerequisites_json") or "[]")
            except Exception:
                d["prerequisites"] = []
            try:
                d["steps"] = json.loads(d.get("steps_json") or "[]")
            except Exception:
                d["steps"] = []
            out[d["node_id"]] = d
        return out

    async def get_holy_graph(self) -> Dict[str, Any]:
        conn = await self._ensure_db()
        state = await self.get_state()
        effective_level = int(state["effective_level"])
        proj_rows = await self._load_project_rows(conn)

        completed_ids = {
            nid for nid, row in proj_rows.items() if row.get("status") == "completed"
        }

        combined_nodes: List[Dict[str, Any]] = []
        edges: List[Dict[str, str]] = []

        # Base curriculum nodes
        for base in self.graph.nodes:
            nid = base["id"]
            db_row = proj_rows.get(nid, {})
            prereqs = list(base["prerequisites"])
            manual_unlocked = bool(db_row.get("manual_unlocked", 0))
            raw_status = str(db_row.get("status") or "locked")

            prereqs_met = all(p in completed_ids for p in prereqs)
            level_met = effective_level >= base["min_level"]
            override_unlocked = state["manual_override_active"] and level_met

            if raw_status == "completed":
                status = "completed"
            elif raw_status in ("in_progress", "ready_for_review", "needs_work"):
                status = raw_status
            elif manual_unlocked or override_unlocked or (prereqs_met and level_met):
                status = "available"
            else:
                status = "locked"

            combined_nodes.append(
                {
                    **base,
                    "status": status,
                    "manual_unlocked": manual_unlocked,
                    "steps": db_row.get("steps") or [
                        f"Изучить теорию: {base['source_ref'] or base['title']}",
                        "Реализовать решение в monika_lab/ и прогнать pytest",
                        "Защитить решение (Peer Review)",
                    ],
                    "test_summary": db_row.get("test_summary") or "",
                    "peer_review_verdict": db_row.get("peer_review_verdict") or "",
                    "peer_review_comment": db_row.get("peer_review_comment") or "",
                    "completed_at": db_row.get("completed_at") or "",
                }
            )
            for pre in prereqs:
                edges.append({"from": pre, "to": nid})

        # Custom player-proposed nodes
        custom_rows = [r for r in proj_rows.values() if int(r.get("is_custom") or 0) == 1]
        for idx, row in enumerate(custom_rows):
            nid = row["node_id"]
            prereqs = list(row.get("prerequisites") or [])
            raw_status = str(row.get("status") or "available")
            if raw_status == "locked" and (
                bool(row.get("manual_unlocked"))
                or all(p in completed_ids for p in prereqs)
            ):
                raw_status = "available"
            combined_nodes.append(
                {
                    "id": nid,
                    "title": row["title"],
                    "ring": int(row.get("ring", 3)),
                    "min_level": int(row.get("min_level", 1)),
                    "prerequisites": prereqs,
                    "category": row.get("category") or "custom",
                    "source_ref": row.get("source_ref") or "Проект игрока",
                    "description": row.get("description") or "",
                    "xp_reward": int(row.get("xp_reward") or 150),
                    "is_capstone": bool(row.get("is_capstone", 0)),
                    "x": int(row.get("pos_x") or (140 + (idx % 5) * 160)),
                    "y": int(row.get("pos_y") or 460),
                    "unlocks": [],
                    "is_custom": True,
                    "status": raw_status,
                    "manual_unlocked": bool(row.get("manual_unlocked", 0)),
                    "steps": row.get("steps") or [],
                    "test_summary": row.get("test_summary") or "",
                    "peer_review_verdict": row.get("peer_review_verdict") or "",
                    "peer_review_comment": row.get("peer_review_comment") or "",
                    "completed_at": row.get("completed_at") or "",
                }
            )
            for pre in prereqs:
                edges.append({"from": pre, "to": nid})

        return {
            "title": self.graph.title,
            "state": state,
            "rings": self.graph.rings,
            "nodes": combined_nodes,
            "edges": edges,
        }

    async def _upsert_base_node(
        self,
        conn: aiosqlite.Connection,
        node_id: str,
    ) -> Dict[str, Any]:
        async with conn.execute("SELECT * FROM coding_projects WHERE node_id = ?", (node_id,)) as cur:
            row = await cur.fetchone()
        if row is not None:
            return dict(row)

        base = self.graph.get_node(node_id)
        if base is None:
            raise ValueError(f"Unknown curriculum node: {node_id}")
        now_iso = self._now().isoformat()
        steps = [
            f"Изучить материал: {base['source_ref'] or base['title']}",
            "Написать код и unit-тесты в monika_lab/",
            "Пройти Peer Review / защиту проекта",
        ]
        await conn.execute(
            """
            INSERT INTO coding_projects (
                node_id, title, description, ring, min_level, prerequisites_json,
                category, source_ref, is_custom, is_capstone, status, manual_unlocked,
                steps_json, xp_reward, pos_x, pos_y, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, 'available', 0, ?, ?, ?, ?, ?, ?)
            """,
            (
                base["id"],
                base["title"],
                base["description"],
                base["ring"],
                base["min_level"],
                json.dumps(base["prerequisites"], ensure_ascii=False),
                base["category"],
                base["source_ref"],
                1 if base["is_capstone"] else 0,
                json.dumps(steps, ensure_ascii=False),
                base["xp_reward"],
                base["x"],
                base["y"],
                now_iso,
                now_iso,
            ),
        )
        async with conn.execute("SELECT * FROM coding_projects WHERE node_id = ?", (node_id,)) as cur:
            created = await cur.fetchone()
        return dict(created) if created is not None else {}

    async def unlock_node(self, node_id: str) -> Dict[str, Any]:
        """Manually unlock a specific curriculum or custom node regardless of prerequisites."""
        conn = await self._ensure_db()
        row = await self._upsert_base_node(conn, node_id)
        cur_status = str(row.get("status") or "locked")
        next_status = cur_status if cur_status in ("in_progress", "ready_for_review", "completed") else "available"
        await conn.execute(
            "UPDATE coding_projects SET manual_unlocked = 1, status = ?, updated_at = ? WHERE node_id = ?",
            (next_status, self._now().isoformat(), node_id),
        )
        await self._log_journal(
            conn,
            "manual_unlock",
            f"Узел '{node_id}' разблокирован вручную",
            node_id=node_id,
        )
        await conn.commit()
        return await self.get_holy_graph()

    async def propose_custom_project(
        self,
        title: str,
        description: str = "",
        *,
        prerequisites: Optional[List[str]] = None,
        ring: Optional[int] = None,
        min_level: Optional[int] = None,
        xp_reward: int = 160,
    ) -> Dict[str, Any]:
        """Add a player-proposed custom mentorship project node onto the Holy Graph."""
        clean_title = (title or "").strip()
        if not clean_title:
            raise ValueError("Название проекта не может быть пустым")

        conn = await self._ensure_db()
        state = await self.get_state()
        eff_level = int(state["effective_level"])
        ring_min_levels = {0: 1, 1: 10, 2: 25, 3: 45}
        if min_level is not None:
            node_min_level = max(MIN_LEVEL, min(MAX_LEVEL, int(min_level)))
        elif ring is not None:
            node_min_level = ring_min_levels.get(max(0, min(3, int(ring))), eff_level)
        else:
            node_min_level = eff_level
        resolved_ring = max(0, min(3, int(ring))) if ring is not None else ring_for_level(node_min_level)

        node_id = f"custom_{_slugify(clean_title)}_{uuid.uuid4().hex[:6]}"
        prereqs = [str(p).strip() for p in (prerequisites or []) if str(p).strip()]
        async with conn.execute("SELECT COUNT(*) FROM coding_projects WHERE is_custom = 1") as cur:
            cnt_row = await cur.fetchone()
        custom_idx = int(cnt_row[0]) if cnt_row else 0

        steps = [
            f"Сформулировать ТЗ и критерии приёмки для «{clean_title}»",
            "Написать прототип и автотесты pytest в monika_lab/",
            "Провести защиту проекта (Peer Review) перед игроком",
        ]
        now_iso = self._now().isoformat()
        pos_x = 120 + (custom_idx % 5) * 170
        pos_y = 545 + (custom_idx // 5) * 65

        await conn.execute(
            """
            INSERT INTO coding_projects (
                node_id, title, description, ring, min_level, prerequisites_json,
                category, source_ref, is_custom, is_capstone, status, manual_unlocked,
                steps_json, xp_reward, pos_x, pos_y, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'custom', 'Проект от игрока', 1, 0, 'available', 1, ?, ?, ?, ?, ?, ?)
            """,
            (
                node_id,
                clean_title[:140],
                (description or clean_title)[:1000],
                resolved_ring,
                node_min_level,
                json.dumps(prereqs, ensure_ascii=False),
                json.dumps(steps, ensure_ascii=False),
                max(50, min(800, int(xp_reward))),
                pos_x,
                pos_y,
                now_iso,
                now_iso,
            ),
        )
        await self._log_journal(
            conn,
            "custom_proposed",
            f"Добавлен пользовательский проект «{clean_title}»",
            node_id=node_id,
        )
        await conn.commit()

        graph = await self.get_holy_graph()
        created_node = next((n for n in graph["nodes"] if n["id"] == node_id), None)
        return {"node": created_node, "graph": graph}

    async def submit_for_review(self, node_id: str, test_summary: str = "") -> Dict[str, Any]:
        conn = await self._ensure_db()
        await self._upsert_base_node(conn, node_id)
        await conn.execute(
            """
            UPDATE coding_projects
            SET status = 'ready_for_review', test_summary = ?, updated_at = ?
            WHERE node_id = ?
            """,
            ((test_summary or "pytest passed")[:500], self._now().isoformat(), node_id),
        )
        await self._log_journal(
            conn,
            "submitted_review",
            f"Проект '{node_id}' отправлен на защиту (Peer Review)",
            node_id=node_id,
        )
        await conn.commit()
        graph = await self.get_holy_graph()
        node = next((n for n in graph["nodes"] if n["id"] == node_id), None)
        return {"node": node, "state": graph["state"]}

    async def peer_review_project(
        self,
        node_id: str,
        *,
        verdict: str,
        comment: str = "",
        reviewer: str = "player",
    ) -> Dict[str, Any]:
        """Complete or request revisions on a node via 42-style Peer Review defense."""
        clean_verdict = (verdict or "").strip().lower()
        if clean_verdict not in ("approved", "needs_work"):
            raise ValueError("verdict must be 'approved' or 'needs_work'")

        conn = await self._ensure_db()
        row = await self._upsert_base_node(conn, node_id)
        already_completed = str(row.get("status") or "") == "completed"
        now_iso = self._now().isoformat()

        if clean_verdict == "approved":
            await conn.execute(
                """
                UPDATE coding_projects
                SET status = 'completed', peer_review_verdict = 'approved',
                    peer_review_comment = ?, completed_at = ?, updated_at = ?
                WHERE node_id = ?
                """,
                ((comment or "Защита принята!")[:500], row.get("completed_at") or now_iso, now_iso, node_id),
            )
            await conn.commit()
            xp_reward = 0 if already_completed else max(10, int(row.get("xp_reward") or 100))
            state = await self.award_xp(
                xp_reward,
                reason="defense" if row.get("is_capstone") else "node_complete",
                node_id=node_id,
                summary=f"Защита проекта «{row.get('title', node_id)}» принята ({reviewer})",
            )
            graph = await self.get_holy_graph()
            node = next((n for n in graph["nodes"] if n["id"] == node_id), None)
            return {
                "verdict": "approved",
                "xp_awarded": xp_reward,
                "node": node,
                "state": state,
            }

        await conn.execute(
            """
            UPDATE coding_projects
            SET status = 'needs_work', peer_review_verdict = 'needs_work',
                peer_review_comment = ?, updated_at = ?
            WHERE node_id = ?
            """,
            ((comment or "Нужна доработка и дополнительные тесты")[:500], now_iso, node_id),
        )
        await self._log_journal(
            conn,
            "peer_review_rejected",
            f"Защита проекта '{node_id}' возвращена на доработку: {(comment or '').strip()[:120]}",
            node_id=node_id,
        )
        await conn.commit()
        graph = await self.get_holy_graph()
        node = next((n for n in graph["nodes"] if n["id"] == node_id), None)
        return {
            "verdict": "needs_work",
            "xp_awarded": 0,
            "node": node,
            "state": graph["state"],
        }

    async def run_idle_practice(
        self,
        *,
        executor: Any = None,
        now: Optional[datetime] = None,
        diary_dir: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """Run one self-directed study practice strictly capped at 1/day."""
        ts = now or self._now()
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        today = ts.strftime("%Y-%m-%d")

        conn = await self._ensure_db()
        async with conn.execute(
            "SELECT last_idle_practice_date, idle_practices_count FROM coding_progression WHERE id = 1"
        ) as cur:
            row = await cur.fetchone()
        last_date = str(row["last_idle_practice_date"] or "") if row is not None else ""
        if last_date == today:
            return {
                "ran": False,
                "reason": "daily_cap_reached",
                "date": today,
                "last_idle_practice_date": last_date,
            }

        graph = await self.get_holy_graph()
        candidates = [
            n for n in graph["nodes"]
            if n["status"] in ("available", "in_progress", "needs_work")
        ]
        if not candidates:
            candidates = [n for n in graph["nodes"] if n["status"] != "completed"]
        target = candidates[0] if candidates else None
        if target is None:
            return {"ran": False, "reason": "all_nodes_completed", "date": today}

        practice_note = (
            f"Потренировалась по узлу «{target['title']}» ({target['source_ref'] or 'Holy Graph'})"
        )
        sandbox_mode = "static"
        if executor is not None and hasattr(executor, "run_python"):
            try:
                sample_code = (
                    f"# Monika self-practice: {target['id']}\n"
                    f"def solve(x):\n"
                    f"    return x * 2\n"
                    f"assert solve(21) == 42\n"
                    f"print('practice ok: {target['id']}')\n"
                )
                exec_res = await executor.run_python(
                    f"lessons/practice_{target['id']}.py",
                    code=sample_code,
                    allow_network=False,
                )
                if isinstance(exec_res, dict):
                    sandbox_mode = str(exec_res.get("mode") or "sandbox")
                    ok_flag = bool(exec_res.get("ok"))
                    status_val = str(exec_res.get("status") or "checked")
                else:
                    sandbox_mode = str(getattr(exec_res, "mode", None) or "sandbox")
                    ok_flag = bool(getattr(exec_res, "ok", False))
                    status_val = str(getattr(exec_res, "status", None) or "checked")
                if ok_flag:
                    practice_note += " и прогнала проверочный тест в офлайн-песочнице."
                else:
                    practice_note += f" (статус песочницы: {status_val})."
            except Exception as exc:
                logger.debug("Idle sandbox practice fallback note: %s", exc)

        cur_count = int(row["idle_practices_count"] or 0) if row is not None else 0
        await conn.execute(
            """
            UPDATE coding_progression
            SET last_idle_practice_date = ?, idle_practices_count = ?, updated_at = ?
            WHERE id = 1
            """,
            (today, cur_count + 1, ts.isoformat()),
        )
        await conn.commit()

        state = await self.award_xp(
            25,
            reason="idle_practice",
            node_id=target["id"],
            summary=practice_note,
        )

        diary_path_str: Optional[str] = None
        if diary_dir is not None:
            d_dir = Path(diary_dir)
            d_dir.mkdir(parents=True, exist_ok=True)
            d_file = d_dir / f"{today}.md"
            entry = f"### Учебная практика Моники [{ts.strftime('%H:%M')}]\n{practice_note} (+25 XP)\n"
            if not d_file.exists() or d_file.stat().st_size == 0:
                d_file.write_text(f"# 📖 Дневник Моники — {today}\n\n{entry}", encoding="utf-8")
            else:
                existing = d_file.read_text(encoding="utf-8")
                sep = "\n\n" if existing and not existing.endswith("\n\n") else ("\n" if existing.endswith("\n") and not existing.endswith("\n\n") else "")
                d_file.write_text(f"{existing}{sep}{entry}", encoding="utf-8")
            diary_path_str = str(d_file)

        return {
            "ran": True,
            "date": today,
            "node_id": target["id"],
            "node_title": target["title"],
            "xp_awarded": 25,
            "sandbox_mode": sandbox_mode,
            "note": practice_note,
            "diary_path": diary_path_str,
            "state": state,
        }

    async def get_journal(self, limit: int = 30) -> List[Dict[str, Any]]:
        conn = await self._ensure_db()
        safe_limit = max(1, min(200, int(limit)))
        async with conn.execute(
            "SELECT * FROM coding_journal ORDER BY id DESC LIMIT ?", (safe_limit,)
        ) as cur:
            rows = await cur.fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["details"] = json.loads(d.get("details_json") or "{}")
            except Exception:
                d["details"] = {}
            out.append(d)
        return out
