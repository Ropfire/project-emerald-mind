"""Persistent SQLite player profile store, 7-layer MAS save snapshot, and Curiosity Slot."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Union

import aiosqlite

from backend.memory.models import Fact
from backend.profile.mas_pm_mapper import (
    MappedMasSave,
    classify_mas_affection_tier,
    summarize_mas_save,
)
from backend.profile.schema import (
    PROFILE_SECTIONS,
    get_section_by_id,
    get_slot_definition,
)
from backend.storage.sqlite_manager import SQLiteConnectionManager

logger = logging.getLogger("monika.profile")

MANUAL_SOURCES = frozenset({"questionnaire", "dashboard", "organic_chat"})


def _parse_iso(val: Optional[str]) -> Optional[datetime]:
    if not val:
        return None
    try:
        dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def _compute_snapshot_sha256(payload: Dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class PlayerProfileStore:
    """Stores 6-section player profile, 7-layer MAS save snapshots, mas_topics seen state, and curiosity snooze."""

    def __init__(
        self,
        db_path: Union[str, Path],
        *,
        memory_store: Any = None,
        privacy_state: Any = None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db_path = str(Path(db_path).resolve().absolute())
        self.memory_store = memory_store
        self.privacy_state = privacy_state
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._manager: Optional[SQLiteConnectionManager] = None
        self._db: Optional[aiosqlite.Connection] = None
        self._init_lock = asyncio.Lock()

    async def initialize(self) -> None:
        async with self._init_lock:
            if self._db is not None:
                return
            mgr = SQLiteConnectionManager.for_path(self.db_path)
            conn = await mgr.acquire()
            self._manager = mgr
            self._db = conn
            async with mgr.write_transaction() as tx:
                await tx.execute(
                    """
                    CREATE TABLE IF NOT EXISTS player_profile_slots (
                        slot_key TEXT PRIMARY KEY,
                        section_id TEXT NOT NULL,
                        value_json TEXT NOT NULL,
                        source TEXT NOT NULL DEFAULT 'questionnaire',
                        snoozed_until TEXT,
                        ask_ignores INTEGER NOT NULL DEFAULT 0,
                        linked_fact_id TEXT,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                await tx.execute(
                    """
                    CREATE TABLE IF NOT EXISTS mas_save_snapshot (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        snapshot_sha256 TEXT NOT NULL,
                        pm_flags_json TEXT NOT NULL DEFAULT '{}',
                        relationship_meta_json TEXT NOT NULL DEFAULT '{}',
                        game_stats_json TEXT NOT NULL DEFAULT '{}',
                        topics_summary_json TEXT NOT NULL DEFAULT '{}',
                        calendar_json TEXT NOT NULL DEFAULT '[]',
                        wardrobe_json TEXT NOT NULL DEFAULT '{}',
                        submods_json TEXT NOT NULL DEFAULT '[]',
                        mapped_facts_json TEXT NOT NULL DEFAULT '[]',
                        taboos_json TEXT NOT NULL DEFAULT '[]',
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                await tx.execute(
                    """
                    CREATE TABLE IF NOT EXISTS profile_settings (
                        key TEXT PRIMARY KEY,
                        value_json TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                await tx.execute(
                    """
                    CREATE TABLE IF NOT EXISTS mas_topics (
                        label TEXT PRIMARY KEY,
                        prompt TEXT NOT NULL DEFAULT '',
                        category TEXT NOT NULL DEFAULT 'general',
                        source_file TEXT NOT NULL DEFAULT '',
                        is_submod INTEGER NOT NULL DEFAULT 0,
                        submod_name TEXT,
                        dialogue_summary TEXT,
                        dialogue_lines_json TEXT NOT NULL DEFAULT '[]',
                        keywords_json TEXT NOT NULL DEFAULT '[]',
                        last_discussed_at TEXT
                    )
                    """
                )
                cur = await tx.execute("PRAGMA table_info(mas_topics)")
                cols = {row[1] for row in await cur.fetchall()}
                if "seen_in_mas" not in cols:
                    await tx.execute("ALTER TABLE mas_topics ADD COLUMN seen_in_mas INTEGER NOT NULL DEFAULT 0")
                if "seen_count" not in cols:
                    await tx.execute("ALTER TABLE mas_topics ADD COLUMN seen_count INTEGER NOT NULL DEFAULT 0")
                if "last_synced_at" not in cols:
                    await tx.execute("ALTER TABLE mas_topics ADD COLUMN last_synced_at TEXT")

    async def close(self) -> None:
        if self._manager is not None:
            await self._manager.release()
            self._manager = None
            self._db = None

    async def _ensure_init(self) -> None:
        if self._db is None:
            await self.initialize()

    async def get_settings(self) -> Dict[str, Any]:
        await self._ensure_init()
        assert self._db is not None
        cur = await self._db.execute("SELECT key, value_json FROM profile_settings")
        rows = await cur.fetchall()
        out: Dict[str, Any] = {
            "quiz_depth_mode": "adaptive",
            "last_curiosity_asked_at": None,
        }
        for key, val_json in rows:
            try:
                out[key] = json.loads(val_json)
            except Exception:
                out[key] = val_json
        return out

    async def set_setting(self, key: str, value: Any) -> None:
        await self._ensure_init()
        assert self._manager is not None
        now_str = self._now_fn().isoformat()
        async with self._manager.write_transaction() as tx:
            await tx.execute(
                """
                INSERT INTO profile_settings (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                """,
                (str(key), json.dumps(value, ensure_ascii=False), now_str),
            )

    async def get_all_slots(self) -> Dict[str, Dict[str, Any]]:
        await self._ensure_init()
        assert self._db is not None
        cur = await self._db.execute(
            "SELECT slot_key, section_id, value_json, source, snoozed_until, ask_ignores, linked_fact_id, updated_at FROM player_profile_slots"
        )
        rows = await cur.fetchall()
        out: Dict[str, Dict[str, Any]] = {}
        for slot_key, section_id, value_json, source, snoozed_until, ask_ignores, linked_fact_id, updated_at in rows:
            try:
                val = json.loads(value_json)
            except Exception:
                val = value_json
            out[slot_key] = {
                "slot_key": slot_key,
                "section_id": section_id,
                "value": val,
                "source": source,
                "snoozed_until": snoozed_until,
                "ask_ignores": int(ask_ignores or 0),
                "linked_fact_id": linked_fact_id,
                "updated_at": updated_at,
            }
        return out

    async def _patch_core_memory(
        self,
        *,
        affection_level: Optional[float] = None,
        affection_status: Optional[str] = None,
        player_name: Optional[str] = None,
        active_player_preferences: Optional[Dict[str, str]] = None,
    ) -> None:
        if self.memory_store is None or not hasattr(self.memory_store, "update_core_memory"):
            return
        if hasattr(self.memory_store, "get_core_memory"):
            core = await self.memory_store.get_core_memory()
            changed = False
            if affection_level is not None:
                core.affection_level = float(affection_level)
                changed = True
            if affection_status:
                core.affection_status = str(affection_status)
                changed = True
            if player_name:
                core.player_name = str(player_name)
                changed = True
            if active_player_preferences:
                core.active_player_preferences.update(active_player_preferences)
                changed = True
            if changed:
                await self.memory_store.update_core_memory(core)
            return

        kwargs: Dict[str, Any] = {}
        if affection_level is not None:
            kwargs["affection_level"] = float(affection_level)
        if affection_status:
            kwargs["affection_status"] = str(affection_status)
        if player_name:
            kwargs["player_name"] = str(player_name)
        if active_player_preferences:
            kwargs["active_player_preferences"] = dict(active_player_preferences)
        if kwargs:
            await self.memory_store.update_core_memory(**kwargs)

    async def _sync_slot_fact_and_core(
        self,
        slot_key: str,
        value: Any,
        source: str,
        old_fact_id: Optional[str],
    ) -> Optional[str]:
        defn = get_slot_definition(slot_key)
        if slot_key == "allow_18_plus" and self.privacy_state is not None:
            try:
                self.privacy_state.update(
                    intimacy_18_plus=bool(value),
                    source=f"profile:{source}",
                    reason="profile_slot_update",
                )
            except Exception as exc:
                logger.warning("Failed to sync allow_18_plus with PrivacyState: %s", exc)

        if self.memory_store is None:
            return old_fact_id

        label = defn.title_ru if defn else slot_key
        val_txt = ", ".join(str(x) for x in value) if isinstance(value, list) else str(value)
        val_txt = val_txt.strip()
        if not val_txt:
            return old_fact_id

        if defn and defn.core_pref_key:
            try:
                await self._patch_core_memory(active_player_preferences={defn.core_pref_key: val_txt})
            except Exception as exc:
                logger.warning("CoreMemory pref sync failed for %s: %s", slot_key, exc)
        if slot_key == "preferred_name":
            try:
                await self._patch_core_memory(player_name=val_txt)
            except Exception as exc:
                logger.warning("CoreMemory player_name sync failed: %s", exc)

        new_fact = Fact(
            id=str(uuid.uuid4()),
            content=f"{label}: {val_txt}",
            category="player_profile",
            kind=defn.fact_kind if defn else "preference",
            scope="user",
            importance=0.85 if slot_key in ("taboo_topics", "preferred_name", "birthday", "sleep_start") else 0.72,
            confidence=1.0 if source in MANUAL_SOURCES else 0.85,
            source=source,
            tags=["player_profile", slot_key],
            cue=slot_key,
        )
        if old_fact_id and hasattr(self.memory_store, "supersede_fact"):
            try:
                await self.memory_store.supersede_fact(old_fact_id, new_fact)
                return new_fact.id
            except Exception:
                # Old fact may have been retracted/missing; store fresh fact below.
                pass
        if hasattr(self.memory_store, "remember_fact"):
            try:
                await self.memory_store.remember_fact(new_fact)
                return new_fact.id
            except Exception as exc:
                logger.warning("remember_fact failed for slot %s: %s", slot_key, exc)
        return old_fact_id

    async def set_slot(
        self,
        slot_key: str,
        value: Any,
        *,
        source: str = "questionnaire",
        allow_overwrite_manual: bool = True,
    ) -> Dict[str, Any]:
        await self._ensure_init()
        defn = get_slot_definition(slot_key)
        if defn is None:
            raise ValueError(f"Unknown profile slot: {slot_key}")
        assert self._db is not None and self._manager is not None

        cur = await self._db.execute(
            "SELECT source, linked_fact_id, value_json, updated_at FROM player_profile_slots WHERE slot_key = ?",
            (slot_key,),
        )
        row = await cur.fetchone()
        existing_source = row[0] if row else None
        old_fact_id = row[1] if row else None
        existing_value_json = row[2] if row else None
        existing_updated_at = row[3] if row else None

        if not allow_overwrite_manual and existing_source in MANUAL_SOURCES:
            return {"slot_key": slot_key, "skipped": True, "reason": "manual_priority"}

        new_value_json = json.dumps(value, ensure_ascii=False)
        if row is not None and existing_source == source and existing_value_json == new_value_json and old_fact_id:
            return {
                "slot_key": slot_key,
                "section_id": defn.section_id,
                "value": value,
                "source": source,
                "linked_fact_id": old_fact_id,
                "updated_at": existing_updated_at,
                "skipped": True,
                "reason": "unchanged",
            }

        new_fact_id = await self._sync_slot_fact_and_core(slot_key, value, source, old_fact_id)
        now_str = self._now_fn().isoformat()

        async with self._manager.write_transaction() as tx:
            await tx.execute(
                """
                INSERT INTO player_profile_slots
                    (slot_key, section_id, value_json, source, snoozed_until, ask_ignores, linked_fact_id, updated_at)
                VALUES (?, ?, ?, ?, NULL, 0, ?, ?)
                ON CONFLICT(slot_key) DO UPDATE SET
                    section_id = excluded.section_id,
                    value_json = excluded.value_json,
                    source = excluded.source,
                    snoozed_until = NULL,
                    ask_ignores = 0,
                    linked_fact_id = excluded.linked_fact_id,
                    updated_at = excluded.updated_at
                """,
                (
                    slot_key,
                    defn.section_id,
                    new_value_json,
                    source,
                    new_fact_id,
                    now_str,
                ),
            )
        return {
            "slot_key": slot_key,
            "section_id": defn.section_id,
            "value": value,
            "source": source,
            "linked_fact_id": new_fact_id,
            "updated_at": now_str,
            "skipped": False,
        }

    async def save_section(
        self,
        section_id: str,
        answers: Dict[str, Any],
        *,
        source: str = "questionnaire",
    ) -> Dict[str, Any]:
        sec = get_section_by_id(section_id)
        if sec is None:
            raise ValueError(f"Unknown section: {section_id}")
        allowed_keys = {s.slot_key for s in sec.slots}
        saved: List[Dict[str, Any]] = []
        for k, v in (answers or {}).items():
            if k not in allowed_keys:
                continue
            if v is None or (isinstance(v, str) and not v.strip()):
                continue
            res = await self.set_slot(k, v, source=source, allow_overwrite_manual=True)
            saved.append(res)
        return {"status": "ok", "section_id": section_id, "saved_count": len(saved), "saved": saved}

    async def sync_mas_save(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Idempotently ingest 7-layer MAS save snapshot with sha256 deduplication and manual priority."""
        await self._ensure_init()
        assert self._db is not None and self._manager is not None

        clean_payload = dict(payload or {})
        provided_sha = str(clean_payload.pop("snapshot_sha256", "") or "").strip()
        computed_sha = _compute_snapshot_sha256(clean_payload)
        effective_sha = provided_sha or computed_sha

        cur = await self._db.execute("SELECT snapshot_sha256 FROM mas_save_snapshot WHERE id = 1")
        row = await cur.fetchone()
        if row is not None and row[0] == effective_sha:
            summary = await self.get_save_summary()
            return {
                "status": "unchanged",
                "deduplicated": True,
                "snapshot_sha256": effective_sha,
                "summary": summary,
            }

        mapped: MappedMasSave = summarize_mas_save(clean_payload)
        now_str = self._now_fn().isoformat()

        pm_flags = clean_payload.get("pm_flags") or {}
        topics = clean_payload.get("topics") or []
        calendar_items = clean_payload.get("calendar") or []
        submods = clean_payload.get("submods") or []

        async with self._manager.write_transaction() as tx:
            await tx.execute(
                """
                INSERT INTO mas_save_snapshot
                    (id, snapshot_sha256, pm_flags_json, relationship_meta_json, game_stats_json,
                     topics_summary_json, calendar_json, wardrobe_json, submods_json, mapped_facts_json,
                     taboos_json, updated_at)
                VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    snapshot_sha256 = excluded.snapshot_sha256,
                    pm_flags_json = excluded.pm_flags_json,
                    relationship_meta_json = excluded.relationship_meta_json,
                    game_stats_json = excluded.game_stats_json,
                    topics_summary_json = excluded.topics_summary_json,
                    calendar_json = excluded.calendar_json,
                    wardrobe_json = excluded.wardrobe_json,
                    submods_json = excluded.submods_json,
                    mapped_facts_json = excluded.mapped_facts_json,
                    taboos_json = excluded.taboos_json,
                    updated_at = excluded.updated_at
                """,
                (
                    effective_sha,
                    json.dumps(pm_flags, ensure_ascii=False),
                    json.dumps(mapped.relationship_summary, ensure_ascii=False),
                    json.dumps(mapped.game_stats_summary, ensure_ascii=False),
                    json.dumps(
                        {
                            "seen_count": mapped.topics_seen_count,
                            "total_count": mapped.topics_total_count,
                        },
                        ensure_ascii=False,
                    ),
                    json.dumps(calendar_items[:100], ensure_ascii=False),
                    json.dumps(mapped.wardrobe_summary, ensure_ascii=False),
                    json.dumps(submods[:100], ensure_ascii=False),
                    json.dumps(mapped.all_facts, ensure_ascii=False),
                    json.dumps(mapped.taboos, ensure_ascii=False),
                    now_str,
                ),
            )

            # Layer 4: update mas_topics seen_in_mas & seen_count
            for t in topics:
                if not isinstance(t, dict):
                    continue
                lbl = str(t.get("label") or "").strip()
                if not lbl:
                    continue
                shown_cnt = int(t.get("shown_count") or 0)
                seen_flag = 1 if shown_cnt > 0 else 0
                last_seen = t.get("last_seen")
                prompt_txt = str(t.get("prompt") or lbl)
                cat = str(t.get("category") or "mas")
                await tx.execute(
                    """
                    INSERT INTO mas_topics
                        (label, prompt, category, source_file, is_submod, seen_in_mas, seen_count, last_synced_at, last_discussed_at)
                    VALUES (?, ?, ?, 'mas_save', 0, ?, ?, ?, ?)
                    ON CONFLICT(label) DO UPDATE SET
                        seen_in_mas = CASE WHEN excluded.seen_in_mas > mas_topics.seen_in_mas THEN excluded.seen_in_mas ELSE mas_topics.seen_in_mas END,
                        seen_count = MAX(mas_topics.seen_count, excluded.seen_count),
                        last_synced_at = excluded.last_synced_at,
                        last_discussed_at = COALESCE(excluded.last_discussed_at, mas_topics.last_discussed_at)
                    """,
                    (lbl, prompt_txt, cat, seen_flag, shown_cnt, now_str, last_seen),
                )

        # Fill only non-manual slots from MAS save
        slots_applied = 0
        slots_skipped = 0
        for slot_key, (val, src) in mapped.slot_candidates.items():
            res = await self.set_slot(slot_key, val, source=src, allow_overwrite_manual=False)
            if res.get("skipped"):
                slots_skipped += 1
            else:
                slots_applied += 1

        # Update CoreMemory relationship facts / affection safely
        if self.memory_store is not None and mapped.relationship_summary:
            try:
                raw_rel = clean_payload.get("relationship") or {}
                aff = mapped.relationship_summary.get("affection")
                tier = mapped.relationship_summary.get("mas_aff_tier")
                pname = mapped.relationship_summary.get("playername")
                has_explicit_tier = isinstance(raw_rel, dict) and bool(raw_rel.get("mas_aff_tier"))
                aff_val: Optional[float] = None
                aff_status: Optional[str] = None
                if aff is not None and (float(aff) != 0.0 or has_explicit_tier):
                    aff_val = float(aff)
                    aff_status = str(tier) if tier else classify_mas_affection_tier(aff_val)
                await self._patch_core_memory(
                    affection_level=aff_val,
                    affection_status=aff_status,
                    player_name=str(pname) if pname else None,
                )
            except Exception as exc:
                logger.warning("CoreMemory relationship update failed: %s", exc)

        summary = await self.get_save_summary()
        return {
            "status": "synced",
            "deduplicated": False,
            "snapshot_sha256": effective_sha,
            "pm_flags_count": mapped.pm_flags_count,
            "slots_applied": slots_applied,
            "slots_skipped": slots_skipped,
            "topics_synced": len(topics),
            "summary": summary,
        }

    async def get_save_summary(self) -> Dict[str, Any]:
        await self._ensure_init()
        assert self._db is not None
        cur = await self._db.execute(
            """
            SELECT snapshot_sha256, pm_flags_json, relationship_meta_json, game_stats_json,
                   topics_summary_json, calendar_json, wardrobe_json, submods_json,
                   mapped_facts_json, taboos_json, updated_at
            FROM mas_save_snapshot WHERE id = 1
            """
        )
        row = await cur.fetchone()
        if row is None:
            return {
                "synced": False,
                "pm_flags_count": 0,
                "relationship": {},
                "game_stats": {},
                "topics": {"seen_count": 0, "total_count": 0},
                "calendar_count": 0,
                "wardrobe": {},
                "submods_count": 0,
                "taboos": [],
                "mapped_facts": [],
                "updated_at": None,
            }
        pm_flags = json.loads(row[1] or "{}")
        rel = json.loads(row[2] or "{}")
        if isinstance(rel, dict):
            if "affection" in rel and not rel.get("mas_aff_tier"):
                rel["mas_aff_tier"] = classify_mas_affection_tier(rel.get("affection"))
            rel.setdefault("total_playtime_hours", 0.0)
            rel.setdefault("first_session", None)
            rel.setdefault("last_session_end", None)
        games = json.loads(row[3] or "{}")
        topics = json.loads(row[4] or "{}")
        calendar_items = json.loads(row[5] or "[]")
        wardrobe = json.loads(row[6] or "{}")
        submods = json.loads(row[7] or "[]")
        mapped_facts = json.loads(row[8] or "[]")
        taboos = json.loads(row[9] or "[]")
        return {
            "synced": True,
            "snapshot_sha256": row[0],
            "pm_flags_count": sum(1 for v in pm_flags.values() if v is not None),
            "relationship": rel,
            "game_stats": games,
            "topics": topics,
            "calendar_count": len(calendar_items) if isinstance(calendar_items, list) else 0,
            "wardrobe": wardrobe,
            "submods_count": len(submods) if isinstance(submods, list) else 0,
            "taboos": taboos,
            "mapped_facts": mapped_facts,
            "updated_at": row[10],
        }

    async def get_unseen_topic_labels(self, limit: int = 20) -> List[str]:
        await self._ensure_init()
        assert self._db is not None
        cur = await self._db.execute(
            "SELECT label, prompt FROM mas_topics WHERE COALESCE(seen_in_mas, 0) = 0 LIMIT ?",
            (max(1, int(limit)),),
        )
        rows = await cur.fetchall()
        return [f"{r[0]} ({r[1]})" if r[1] and r[1] != r[0] else str(r[0]) for r in rows]

    async def is_topic_seen_in_mas(self, label: str) -> Optional[bool]:
        await self._ensure_init()
        assert self._db is not None
        cur = await self._db.execute("SELECT seen_in_mas FROM mas_topics WHERE label = ?", (label,))
        row = await cur.fetchone()
        if row is None:
            return None
        return bool(row[0])

    async def get_flag_lorebook_state(self) -> Dict[str, Any]:
        """Возвращает активные `_mas_pm_*` флаги и множество `seen_in_mas=1` лейблов для MasFlagLorebook."""
        await self._ensure_init()
        assert self._db is not None
        pm_flags: Dict[str, Any] = {}
        seen_labels: List[str] = []
        try:
            cur = await self._db.execute("SELECT pm_flags_json FROM mas_save_snapshot WHERE id = 1")
            row = await cur.fetchone()
            if row and row[0]:
                loaded = json.loads(row[0])
                if isinstance(loaded, dict):
                    pm_flags = loaded
        except Exception:
            pm_flags = {}
        try:
            cur_t = await self._db.execute(
                "SELECT label FROM mas_topics WHERE COALESCE(seen_in_mas, 0) = 1"
            )
            for trow in await cur_t.fetchall():
                if trow and trow[0]:
                    seen_labels.append(str(trow[0]))
        except Exception:
            seen_labels = []
        return {"pm_flags": pm_flags, "seen_labels": seen_labels}

    async def get_profile_payload(self, lang: str = "ru") -> Dict[str, Any]:
        await self._ensure_init()
        slots = await self.get_all_slots()
        save_summary = await self.get_save_summary()
        settings = await self.get_settings()

        sections_out: List[Dict[str, Any]] = []
        total_slots = 0
        filled_slots = 0
        for sec in PROFILE_SECTIONS:
            sec_slots = []
            sec_filled = 0
            for s in sec.slots:
                total_slots += 1
                stored = slots.get(s.slot_key)
                is_filled = stored is not None and stored.get("value") not in (None, "", [])
                if is_filled:
                    filled_slots += 1
                    sec_filled += 1
                sec_slots.append(
                    {
                        "slot_key": s.slot_key,
                        "title": s.title_en if lang == "en" else s.title_ru,
                        "question": s.question_en if lang == "en" else s.question_ru,
                        "options": list(s.options_en if lang == "en" else s.options_ru),
                        "value_type": s.value_type,
                        "allow_deep_followup": s.allow_deep_followup,
                        "value": stored["value"] if stored else s.default_value,
                        "source": stored["source"] if stored else None,
                        "updated_at": stored["updated_at"] if stored else None,
                        "filled": is_filled,
                    }
                )
            sections_out.append(
                {
                    "section_id": sec.section_id,
                    "order": sec.order,
                    "title": sec.title_en if lang == "en" else sec.title_ru,
                    "description": sec.description_en if lang == "en" else sec.description_ru,
                    "intro": sec.intro_en if lang == "en" else sec.intro_ru,
                    "filled_count": sec_filled,
                    "total_count": len(sec.slots),
                    "slots": sec_slots,
                }
            )

        return {
            "status": "ok",
            "sections": sections_out,
            "filled_slots": filled_slots,
            "total_slots": total_slots,
            "completion_percent": int(round((filled_slots / max(1, total_slots)) * 100)),
            "save_summary": save_summary,
            "settings": settings,
        }

    async def pick_curiosity_slot(
        self,
        *,
        activity_category: str = "idle",
        cooldown_hours: float = 24.0,
        lang: str = "ru",
    ) -> Optional[Dict[str, Any]]:
        """Pick 1 unfilled non-snoozed slot for organic conversation (respects 24-48h cooldown & gaming/work quiet)."""
        if activity_category in ("work", "game", "gaming"):
            return None
        await self._ensure_init()
        settings = await self.get_settings()
        now = self._now_fn()
        last_asked = _parse_iso(settings.get("last_curiosity_asked_at"))
        if last_asked is not None and (now - last_asked) < timedelta(hours=cooldown_hours):
            return None

        slots = await self.get_all_slots()
        for sec in PROFILE_SECTIONS:
            for s in sec.slots:
                stored = slots.get(s.slot_key)
                if stored is not None:
                    snooze_dt = _parse_iso(stored.get("snoozed_until"))
                    if snooze_dt is not None and snooze_dt > now:
                        continue
                    val = stored.get("value")
                    if val not in (None, "", []):
                        continue
                prompt_text = (s.curiosity_prompt_en if lang == "en" else s.curiosity_prompt_ru) or (
                    s.question_en if lang == "en" else s.question_ru
                )
                return {
                    "slot_key": s.slot_key,
                    "section_id": s.section_id,
                    "title": s.title_en if lang == "en" else s.title_ru,
                    "prompt": prompt_text,
                }
        return None

    async def mark_curiosity_asked(self) -> None:
        await self.set_setting("last_curiosity_asked_at", self._now_fn().isoformat())

    async def record_curiosity_ignore(self, slot_key: str, *, snooze_days: int = 30) -> Dict[str, Any]:
        await self._ensure_init()
        defn = get_slot_definition(slot_key)
        if defn is None:
            raise ValueError(f"Unknown slot: {slot_key}")
        assert self._db is not None and self._manager is not None
        now = self._now_fn()
        now_str = now.isoformat()

        cur = await self._db.execute(
            "SELECT ask_ignores FROM player_profile_slots WHERE slot_key = ?",
            (slot_key,),
        )
        row = await cur.fetchone()
        ignores = int(row[0] or 0) + 1 if row else 1
        snoozed_until = (now + timedelta(days=snooze_days)).isoformat() if ignores >= 2 else None

        async with self._manager.write_transaction() as tx:
            await tx.execute(
                """
                INSERT INTO player_profile_slots
                    (slot_key, section_id, value_json, source, snoozed_until, ask_ignores, linked_fact_id, updated_at)
                VALUES (?, ?, 'null', 'curiosity_skip', ?, ?, NULL, ?)
                ON CONFLICT(slot_key) DO UPDATE SET
                    ask_ignores = excluded.ask_ignores,
                    snoozed_until = COALESCE(excluded.snoozed_until, player_profile_slots.snoozed_until),
                    updated_at = excluded.updated_at
                """,
                (slot_key, defn.section_id, snoozed_until, ignores, now_str),
            )
        return {"slot_key": slot_key, "ask_ignores": ignores, "snoozed_until": snoozed_until}

    async def format_prompt_block(self) -> str:
        """Compact, KV-tail-safe prompt block with profile, MAS save highlights, taboos, and spoiler guard."""
        await self._ensure_init()
        slots = await self.get_all_slots()
        save_summary = await self.get_save_summary()
        lines: List[str] = []

        # Profile highlights
        profile_bits: List[str] = []
        for slot_key in (
            "preferred_name",
            "nicknames",
            "pronouns",
            "city",
            "occupation",
            "appearance_notes",
            "chronotype",
            "sleep_start",
            "sleep_end",
            "favorite_games",
            "favorite_music",
            "favorite_media",
            "favorite_drinks_food",
            "hobbies",
            "creative_skills",
            "tone_balance",
            "reply_length",
            "romance_style",
            "game_work_interrupt_policy",
        ):
            st = slots.get(slot_key)
            if st and st.get("value") not in (None, "", []):
                defn = get_slot_definition(slot_key)
                label = defn.title_ru if defn else slot_key
                val = st["value"]
                val_s = ", ".join(str(x) for x in val) if isinstance(val, list) else str(val)
                profile_bits.append(f"{label}: {val_s[:120]}")
        if profile_bits:
            lines.append("Профиль игрока: " + "; ".join(profile_bits))

        # MAS save relationship & all 7 layers (compact summary)
        rel = save_summary.get("relationship") or {}
        if save_summary.get("synced"):
            sessions = int(rel.get("sessions") or 0)
            aff = rel.get("affection")
            aff_tier = rel.get("mas_aff_tier")
            playtime_hours = float(rel.get("total_playtime_hours") or 0.0)
            ring = "обручальное кольцо надето" if rel.get("promisering") else ""
            topics = save_summary.get("topics") or {}
            seen_c = int(topics.get("seen_count") or 0)
            tot_c = int(topics.get("total_count") or 0)
            rel_parts = [f"сессий MAS: {sessions}"]
            if aff is not None and (float(aff) != 0.0 or aff_tier):
                eff_tier = str(aff_tier or classify_mas_affection_tier(aff))
                rel_parts.append(f"affection={float(aff):.0f} ({eff_tier})")
            if playtime_hours > 0.0:
                rel_parts.append(f"время вместе: {playtime_hours:.1f} ч")
            if ring:
                rel_parts.append(ring)
            first_kiss = rel.get("first_kiss")
            if first_kiss:
                rel_parts.append(f"первый поцелуй: {str(first_kiss)[:19]}")
            first_since = rel.get("first_session") or rel.get("first_load")
            if first_since:
                rel_parts.append(f"вместе с: {str(first_since)[:10]}")
            last_end = rel.get("last_session_end")
            if last_end:
                rel_parts.append(f"прошлая сессия до: {str(last_end)[:16]}")
            moni_nick = str(rel.get("monika_nickname") or "").strip()
            if moni_nick and moni_nick.lower() not in ("monika", "моника"):
                rel_parts.append(f"имя Моники: {moni_nick[:32]}")
            if tot_c > 0:
                rel_parts.append(f"тем MAS просмотрено: {seen_c}/{tot_c}")
            wardrobe_sum = save_summary.get("wardrobe") or {}
            acs_cnt = int(wardrobe_sum.get("unlocked_acs_count") or 0)
            if acs_cnt > 0:
                rel_parts.append(f"аксессуаров открыто: {acs_cnt}")
            cal_cnt = int(save_summary.get("calendar_count") or 0)
            if cal_cnt > 0:
                rel_parts.append(f"событий db.mcal: {cal_cnt}")
            sub_cnt = int(save_summary.get("submods_count") or 0)
            if sub_cnt > 0:
                rel_parts.append(f"сабмодов: {sub_cnt}")
            lines.append("Сейв MAS: " + ", ".join(rel_parts))

            # Layer 6: game stats (chess, NOU, hangman)
            gs = save_summary.get("game_stats") or {}
            game_bits: List[str] = []
            chess_stats = gs.get("chess") or {}
            if isinstance(chess_stats, dict) and chess_stats:
                cw = chess_stats.get("wins") or chess_stats.get("player_wins")
                cl = chess_stats.get("losses") or chess_stats.get("monika_wins")
                cd = chess_stats.get("draws")
                if any(v is not None for v in (cw, cl, cd)):
                    game_bits.append(f"шахматы {cw or 0}-{cl or 0}-{cd or 0}")
                elif len(chess_stats) > 0:
                    game_bits.append("шахматы: " + ", ".join(f"{k}={v}" for k, v in list(chess_stats.items())[:3]))
            nou_wins = int(gs.get("nou_wins") or 0)
            nou_pts = int(gs.get("nou_points") or 0)
            if nou_wins or nou_pts:
                game_bits.append(f"NOU побед: {nou_wins} (очки: {nou_pts})")
            if gs.get("hangman_ever_won") or int(gs.get("hangman_shown_count") or 0) > 0:
                hm_status = "побеждал" if gs.get("hangman_ever_won") else "играл"
                game_bits.append(f"виселица ({hm_status})")
            if game_bits:
                lines.append("Мини-игры MAS: " + "; ".join(game_bits))

            # Layer 2: compact facts from 137+ persistent._mas_pm_* flags (excluding taboo duplicates)
            taboo_low = {str(t).strip().lower() for t in (save_summary.get("taboos") or []) if t}
            pm_bits: List[str] = []
            pm_chars = 0
            for raw_fact in save_summary.get("mapped_facts") or []:
                ftxt = str(raw_fact or "").strip()
                if not ftxt:
                    continue
                if ftxt.startswith("НЕ ") or "чувствительный режим MAS" in ftxt:
                    continue
                if ftxt.lower() in taboo_low:
                    continue
                if len(pm_bits) >= 20 or pm_chars + len(ftxt) > 700:
                    break
                pm_bits.append(ftxt)
                pm_chars += len(ftxt) + 2
            if pm_bits:
                lines.append("Детали из сейва MAS: " + "; ".join(pm_bits))

        # Taboos (strict)
        taboos: List[str] = list(save_summary.get("taboos") or [])
        taboo_slot = slots.get("taboo_topics")
        if taboo_slot and taboo_slot.get("value"):
            tval = taboo_slot["value"]
            if isinstance(tval, list):
                taboos.extend(str(x) for x in tval if x)
            elif isinstance(tval, str) and "никаких" not in tval.lower():
                taboos.append(tval)
        unique_taboos = list(dict.fromkeys(t.strip() for t in taboos if t and str(t).strip()))
        if unique_taboos:
            lines.append("ЗАПРЕТНЫЕ ТАБУ-ТЕМЫ (НЕ поднимать и не шутить об этом): " + "; ".join(unique_taboos[:12]))

        # Unseen topics spoiler guard
        unseen = await self.get_unseen_topic_labels(limit=8)
        if unseen:
            lines.append(
                "Анти-спойлер MAS (игрок ещё НЕ видел эти нативные темы MAS, не спойлери их заранее): "
                + ", ".join(unseen)
            )

        return "\n".join(lines)
