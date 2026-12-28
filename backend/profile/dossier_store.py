"""Async SQLite 15-block PlayerDossier store, legacy migrator, Markdown exporter, and diff-proposal workflow."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple, Union
import uuid

import aiosqlite

from backend.profile.dossier_schema import (
    DOSSIER_BLOCKS,
    DOSSIER_BLOCK_IDS,
    DOSSIER_BLOCK_MAP,
    MAS_FLAG_OVERRIDE_FIELDS,
    DossierBlockData,
    DossierProposal,
    PlayerDossier,
    resolve_legacy_slot_target,
)
from backend.profile.mas_pm_mapper import map_mas_pm_flags
from backend.storage.sqlite_manager import SQLiteConnectionManager

logger = logging.getLogger("monika.profile.dossier")

DEFAULT_CURIOSITY_COOLDOWN_HOURS = 48.0
_QUIET_ACTIVITIES = frozenset({"work", "game", "gaming", "call", "fullscreen_game"})
_VALID_DECISIONS = {
    "approve": "approved",
    "approved": "approved",
    "reject": "rejected",
    "rejected": "rejected",
}


def _parse_iso(val: Optional[str]) -> Optional[datetime]:
    if not val:
        return None
    try:
        dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _is_filled_value(val: Any) -> bool:
    if val is None:
        return False
    if isinstance(val, bool):
        return True
    if isinstance(val, str):
        return bool(val.strip())
    if isinstance(val, (list, tuple, set, dict)):
        return len(val) > 0
    return True


def _sanitize_value(val: Any) -> Any:
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, list):
        cleaned: List[Any] = []
        seen: Set[str] = set()
        for item in val:
            norm = item.strip() if isinstance(item, str) else item
            if not _is_filled_value(norm):
                continue
            key = json.dumps(norm, ensure_ascii=False, sort_keys=True, default=str)
            if key not in seen:
                seen.add(key)
                cleaned.append(norm)
        return cleaned
    if isinstance(val, dict):
        return {str(k).strip(): _sanitize_value(v) for k, v in val.items() if str(k).strip()}
    return val


def _format_value(val: Any) -> str:
    if isinstance(val, bool):
        return "да" if val else "нет"
    if isinstance(val, list):
        return ", ".join(str(x) for x in val if _is_filled_value(x))
    if isinstance(val, dict):
        parts = [f"{k}={v}" for k, v in val.items() if _is_filled_value(v)]
        return "; ".join(parts)
    return str(val).strip()


def _atomic_write_text(target_path: Path, content: str) -> None:
    resolved_dir = target_path.parent.resolve()
    resolved_dir.mkdir(parents=True, exist_ok=True)
    resolved_target = (resolved_dir / target_path.name).resolve()
    if resolved_target.parent != resolved_dir:
        raise ValueError(f"Refusing to write outside diary_dir: {target_path}")
    tmp_path = resolved_dir / f".{target_path.name}.{uuid.uuid4().hex}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, resolved_target)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


_CLOSED_EVENT_STATES = frozenset({"completed", "cancelled", "expired"})


def _is_note_eligible(note: Dict[str, Any]) -> Tuple[bool, bool]:
    """Return (eligible, was_vault_excluded) enforcing vault_private, status, event_state, valid_to, and quarantine gates."""
    if not isinstance(note, dict):
        return False, False
    if bool(note.get("vault_private", False)):
        return False, True
    if bool(note.get("temporary_chat", False)) or bool(note.get("is_temporary", False)):
        return False, False
    status = note.get("status")
    if status is not None and str(status).strip().lower() != "active":
        return False, False
    q_status = note.get("quarantine_status")
    if q_status is not None and str(q_status).strip().lower() != "active":
        return False, False
    event_state = note.get("event_state")
    if event_state is not None and str(event_state).strip().lower() in _CLOSED_EVENT_STATES:
        return False, False
    valid_to_raw = note.get("valid_to")
    if valid_to_raw:
        vt_dt = _parse_iso(str(valid_to_raw))
        if vt_dt is not None and vt_dt <= datetime.now(timezone.utc):
            return False, False
    if note.get("retracted") in (True, 1):
        return False, False
    if note.get("is_active") in (False, 0):
        return False, False
    if note.get("superseded_by"):
        return False, False
    return True, False


def _extract_populated_dossier_fields(dossier: PlayerDossier) -> Set[Tuple[str, str]]:
    populated: Set[Tuple[str, str]] = set()
    for blk_id, blk in dossier.blocks.items():
        for fk, val in (blk.data or {}).items():
            if _is_filled_value(val):
                populated.add((blk_id, fk))
    return populated


def _compute_overridden_mas_flags(
    populated_fields: Set[Tuple[str, str]],
    active_notes: List[Dict[str, Any]],
) -> Set[str]:
    overridden: Set[str] = set()
    note_fields: Set[Tuple[str, str]] = set()
    note_cues: Set[str] = set()
    for note in active_notes:
        bid = str(note.get("block_id") or "").strip()
        fk = str(note.get("field_key") or "").strip()
        if bid and fk:
            note_fields.add((bid, fk))
        cue = str(note.get("cue") or "").strip()
        if cue:
            note_cues.add(cue)
        for tag in (note.get("tags") or []):
            if isinstance(tag, str) and tag.strip():
                note_cues.add(tag.strip())

    covered = populated_fields | note_fields
    for flag_name, targets in MAS_FLAG_OVERRIDE_FIELDS.items():
        if flag_name in note_cues:
            overridden.add(flag_name)
            continue
        for target_pair in targets:
            if target_pair in covered or target_pair[1] in note_cues:
                overridden.add(flag_name)
                break
    return overridden


def _note_conflicts_with_dossier(note: Dict[str, Any], populated_fields: Set[Tuple[str, str]]) -> bool:
    bid = str(note.get("block_id") or "").strip()
    fk = str(note.get("field_key") or "").strip()
    if bid and fk and (bid, fk) in populated_fields:
        return True
    cue = str(note.get("cue") or "").strip()
    if cue:
        target = resolve_legacy_slot_target(cue)
        if target and target in populated_fields:
            return True
        if any(field_key == cue for _, field_key in populated_fields):
            return True
    return False


class DossierStore:
    """Authoritative SQLite store for the 15-block PlayerDossier, daily diff proposals, and Markdown sync."""

    def __init__(
        self,
        db_path: Union[str, Path],
        diary_dir: Union[str, Path] = "memory_diary",
        *,
        now_fn: Optional[Callable[[], datetime]] = None,
        auto_export_markdown: bool = False,
    ) -> None:
        self.db_path = str(Path(db_path).resolve().absolute())
        self.diary_dir = Path(diary_dir).resolve()
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._auto_export_markdown = bool(auto_export_markdown)
        self._manager: Optional[SQLiteConnectionManager] = None
        self._db: Optional[aiosqlite.Connection] = None
        self._init_lock = asyncio.Lock()

    async def __aenter__(self) -> "DossierStore":
        await self.initialize()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    async def initialize(self) -> None:
        async with self._init_lock:
            if self._db is not None:
                return
            mgr = SQLiteConnectionManager.for_path(self.db_path)
            conn = await mgr.acquire()
            self._manager = mgr
            self._db = conn
            now_str = self._now_fn().isoformat()
            async with mgr.write_transaction() as tx:
                await tx.execute(
                    """
                    CREATE TABLE IF NOT EXISTS player_dossier (
                        block_id TEXT PRIMARY KEY,
                        data_json TEXT NOT NULL DEFAULT '{}',
                        source TEXT NOT NULL DEFAULT 'manual',
                        version INTEGER NOT NULL DEFAULT 1,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                await tx.execute(
                    """
                    CREATE TABLE IF NOT EXISTS pending_dossier_proposals (
                        proposal_id TEXT PRIMARY KEY,
                        note_id TEXT NOT NULL,
                        block_id TEXT NOT NULL,
                        patch_json TEXT NOT NULL,
                        diff_preview_json TEXT NOT NULL DEFAULT '{}',
                        rationale TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'pending',
                        created_at TEXT NOT NULL,
                        resolved_at TEXT
                    )
                    """
                )
                await tx.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_dossier_proposals_status
                    ON pending_dossier_proposals(status, created_at)
                    """
                )
                await tx.execute(
                    """
                    CREATE TABLE IF NOT EXISTS dossier_meta (
                        key TEXT PRIMARY KEY,
                        value_json TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                for block_id in DOSSIER_BLOCK_IDS:
                    await tx.execute(
                        """
                        INSERT OR IGNORE INTO player_dossier (block_id, data_json, source, version, updated_at)
                        VALUES (?, '{}', 'default', 1, ?)
                        """,
                        (block_id, now_str),
                    )

            # Auto-migrate existing legacy player_profile_slots if present and not yet migrated
            migrated_at = await self._get_meta("legacy_migrated_at")
            if not migrated_at and await self._table_exists("player_profile_slots"):
                await self.migrate_from_legacy_slots(None, overwrite_existing=False)

    async def close(self) -> None:
        if self._manager is not None:
            await self._manager.release()
            self._manager = None
            self._db = None

    async def _ensure_init(self) -> None:
        if self._db is None:
            await self.initialize()

    async def _table_exists(self, table_name: str) -> bool:
        assert self._db is not None
        cur = await self._db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
            (table_name,),
        )
        return (await cur.fetchone()) is not None

    async def _get_meta(self, key: str, default: Any = None) -> Any:
        assert self._db is not None
        cur = await self._db.execute("SELECT value_json FROM dossier_meta WHERE key = ?", (key,))
        row = await cur.fetchone()
        if row is None:
            return default
        try:
            return json.loads(row[0])
        except Exception:
            return row[0]

    async def _set_meta(self, key: str, value: Any) -> None:
        assert self._manager is not None
        now_str = self._now_fn().isoformat()
        async with self._manager.write_transaction() as tx:
            await tx.execute(
                """
                INSERT INTO dossier_meta (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                (key, json.dumps(value, ensure_ascii=False), now_str),
            )

    async def get_dossier(self) -> PlayerDossier:
        await self._ensure_init()
        assert self._db is not None
        cur = await self._db.execute(
            "SELECT block_id, data_json, source, version, updated_at FROM player_dossier"
        )
        rows = await cur.fetchall()
        raw_map: Dict[str, DossierBlockData] = {}
        latest_ts: Optional[str] = None
        for row in rows:
            bid = str(row[0])
            if bid not in DOSSIER_BLOCK_MAP:
                continue
            try:
                parsed = json.loads(row[1] or "{}")
                if not isinstance(parsed, dict):
                    parsed = {}
            except Exception:
                parsed = {}
            upd = str(row[4]) if row[4] else None
            if upd and (latest_ts is None or upd > latest_ts):
                latest_ts = upd
            raw_map[bid] = DossierBlockData(
                block_id=bid,
                data=parsed,
                source=str(row[2] or "manual"),
                version=int(row[3] or 1),
                updated_at=upd,
            )

        ordered_blocks: Dict[str, DossierBlockData] = {}
        for bid in DOSSIER_BLOCK_IDS:
            ordered_blocks[bid] = raw_map.get(bid) or DossierBlockData(block_id=bid, data={}, source="default", version=1)

        last_export = await self._get_meta("last_markdown_export_at")
        return PlayerDossier(
            schema_version=1,
            blocks=ordered_blocks,
            updated_at=latest_ts,
            last_markdown_export_at=str(last_export) if last_export else None,
        )

    async def update_block(
        self,
        block_id: str,
        data: Dict[str, Any],
        *,
        source: str = "manual",
        merge: bool = True,
        export_markdown: Optional[bool] = None,
    ) -> DossierBlockData:
        await self._ensure_init()
        bid = str(block_id or "").strip()
        if bid not in DOSSIER_BLOCK_MAP:
            raise ValueError(f"Unknown dossier block_id: {bid}")
        if not isinstance(data, dict):
            raise ValueError("Block data must be a dictionary")
        assert self._db is not None and self._manager is not None

        now_str = self._now_fn().isoformat()
        async with self._manager.write_transaction() as tx:
            cur = await tx.execute(
                "SELECT data_json, version FROM player_dossier WHERE block_id = ?",
                (bid,),
            )
            row = await cur.fetchone()
            existing: Dict[str, Any] = {}
            version = 1
            if row is not None:
                try:
                    loaded = json.loads(row[0] or "{}")
                    if isinstance(loaded, dict):
                        existing = loaded
                except Exception:
                    existing = {}
                version = int(row[1] or 1) + 1

            merged: Dict[str, Any] = dict(existing) if merge else {}
            for raw_k, raw_v in data.items():
                k = str(raw_k or "").strip()
                if not k:
                    continue
                if raw_v is None:
                    merged.pop(k, None)
                    continue
                cleaned = _sanitize_value(raw_v)
                if isinstance(cleaned, str) and not cleaned:
                    merged.pop(k, None)
                    continue
                merged[k] = cleaned

            await tx.execute(
                """
                INSERT INTO player_dossier (block_id, data_json, source, version, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(block_id) DO UPDATE SET
                    data_json = excluded.data_json,
                    source = excluded.source,
                    version = excluded.version,
                    updated_at = excluded.updated_at
                """,
                (bid, json.dumps(merged, ensure_ascii=False), str(source or "manual"), version, now_str),
            )

        updated = DossierBlockData(
            block_id=bid,
            data=merged,
            source=str(source or "manual"),
            updated_at=now_str,
            version=version,
        )
        should_export = self._auto_export_markdown if export_markdown is None else bool(export_markdown)
        if should_export:
            await self.export_markdown_files()
        return updated

    async def migrate_from_legacy_slots(
        self,
        slots: Optional[Dict[str, Any]] = None,
        *,
        overwrite_existing: bool = False,
    ) -> Dict[str, Any]:
        """Zero-loss idempotent migration from legacy player_profile_slots dict or SQLite table."""
        await self._ensure_init()
        assert self._db is not None

        slot_entries: Dict[str, Tuple[Any, str]] = {}
        if slots is None:
            if await self._table_exists("player_profile_slots"):
                cur = await self._db.execute(
                    "SELECT slot_key, value_json, source FROM player_profile_slots"
                )
                for row in await cur.fetchall():
                    skey = str(row[0] or "").strip()
                    if not skey:
                        continue
                    try:
                        val = json.loads(row[1])
                    except Exception:
                        val = row[1]
                    slot_entries[skey] = (val, str(row[2] or "legacy_migration"))
        else:
            for raw_k, raw_v in (slots or {}).items():
                skey = str(raw_k or "").strip()
                if not skey:
                    continue
                if isinstance(raw_v, dict) and "value" in raw_v:
                    slot_entries[skey] = (raw_v.get("value"), str(raw_v.get("source") or "legacy_migration"))
                else:
                    slot_entries[skey] = (raw_v, "legacy_migration")

        dossier = await self.get_dossier()
        block_patches: Dict[str, Dict[str, Any]] = {}
        unmapped_bucket: Dict[str, Any] = dict(
            dossier.blocks["monika_custom_notes"].data.get("migrated_legacy_slots") or {}
        )
        migrated_count = 0
        skipped_count = 0
        unmapped_preserved = 0

        for skey, (raw_val, src) in slot_entries.items():
            if src == "curiosity_skip" and not _is_filled_value(raw_val):
                skipped_count += 1
                continue
            cleaned = _sanitize_value(raw_val)
            if not _is_filled_value(cleaned):
                skipped_count += 1
                continue
            target = resolve_legacy_slot_target(skey)
            if target is not None:
                bid, fkey = target
                existing_val = dossier.blocks[bid].data.get(fkey)
                if not overwrite_existing and _is_filled_value(existing_val):
                    skipped_count += 1
                    continue
                block_patches.setdefault(bid, {})[fkey] = cleaned
                migrated_count += 1
            else:
                if not overwrite_existing and skey in unmapped_bucket and _is_filled_value(unmapped_bucket[skey]):
                    skipped_count += 1
                    continue
                unmapped_bucket[skey] = cleaned
                unmapped_preserved += 1
                migrated_count += 1

        if unmapped_preserved > 0:
            block_patches.setdefault("monika_custom_notes", {})["migrated_legacy_slots"] = unmapped_bucket

        blocks_touched: List[str] = []
        for bid, patch in block_patches.items():
            await self.update_block(bid, patch, source="legacy_migration", merge=True, export_markdown=False)
            blocks_touched.append(bid)

        await self._set_meta("legacy_migrated_at", self._now_fn().isoformat())
        return {
            "migrated_count": migrated_count,
            "skipped_count": skipped_count,
            "unmapped_preserved": unmapped_preserved,
            "blocks_touched": blocks_touched,
        }

    async def sync_from_legacy_slot_update(
        self,
        slot_key: str,
        value: Any,
        *,
        source: str = "questionnaire",
    ) -> Optional[DossierBlockData]:
        """Keep player_dossier synced when MAS questionnaire or legacy PATCH /api/profile/slot updates a slot."""
        await self._ensure_init()
        target = resolve_legacy_slot_target(slot_key)
        if target is None:
            if not _is_filled_value(value):
                return None
            dossier = await self.get_dossier()
            extra = dict(dossier.blocks["monika_custom_notes"].data.get("migrated_legacy_slots") or {})
            extra[str(slot_key).strip()] = _sanitize_value(value)
            return await self.update_block(
                "monika_custom_notes",
                {"migrated_legacy_slots": extra},
                source=source,
                merge=True,
                export_markdown=False,
            )
        bid, fkey = target
        return await self.update_block(bid, {fkey: value}, source=source, merge=True, export_markdown=False)

    async def _load_notes_from_db(self) -> Tuple[List[Dict[str, Any]], int]:
        """Read Monika notes from SQLite facts table when present, excluding vault_private and quarantined rows."""
        assert self._db is not None
        if not await self._table_exists("facts"):
            return [], 0
        cur = await self._db.execute("PRAGMA table_info(facts)")
        cols = {str(r[1]) for r in await cur.fetchall()}
        if "content" not in cols:
            return [], 0

        select_cols = ["id", "content"]
        optional_cols = (
            "category",
            "scope",
            "kind",
            "cue",
            "tags_json",
            "status",
            "event_state",
            "valid_to",
            "quarantine_status",
            "vault_private",
            "retracted",
            "is_active",
            "superseded_by",
            "updated_at",
        )
        present_opt = [c for c in optional_cols if c in cols]
        all_cols = select_cols + present_opt
        sql = f"SELECT {', '.join(all_cols)} FROM facts ORDER BY rowid DESC LIMIT 200"
        cur_rows = await self._db.execute(sql)
        rows = await cur_rows.fetchall()

        active_notes: List[Dict[str, Any]] = []
        vault_excluded = 0
        for r in rows:
            item: Dict[str, Any] = {}
            for idx, col_name in enumerate(all_cols):
                item[col_name] = r[idx]
            if "tags_json" in item:
                try:
                    parsed_tags = json.loads(item["tags_json"] or "[]")
                    item["tags"] = parsed_tags if isinstance(parsed_tags, list) else []
                except Exception:
                    item["tags"] = []
            eligible, is_vault = _is_note_eligible(item)
            if is_vault:
                vault_excluded += 1
            if eligible:
                active_notes.append(item)
        return active_notes, vault_excluded

    async def _load_mas_flags_from_db(self) -> Dict[str, Any]:
        assert self._db is not None
        if not await self._table_exists("mas_save_snapshot"):
            return {}
        try:
            cur = await self._db.execute("SELECT pm_flags_json FROM mas_save_snapshot WHERE id = 1")
            row = await cur.fetchone()
            if row and row[0]:
                loaded = json.loads(row[0])
                return loaded if isinstance(loaded, dict) else {}
        except Exception as exc:
            logger.warning("Failed to load mas_save_snapshot pm_flags: %s", exc)
        return {}

    async def _resolve_active_notes(
        self,
        monika_notes: Optional[List[Dict[str, Any]]],
    ) -> Tuple[List[Dict[str, Any]], int]:
        if monika_notes is None:
            return await self._load_notes_from_db()
        active: List[Dict[str, Any]] = []
        vault_excluded = 0
        for note in monika_notes:
            eligible, is_vault = _is_note_eligible(note)
            if is_vault:
                vault_excluded += 1
            if eligible:
                active.append(note)
        return active, vault_excluded

    async def render_prompt_context(
        self,
        mas_flags: Optional[Dict[str, Any]] = None,
        allow_18_plus: bool = False,
        *,
        monika_notes: Optional[List[Dict[str, Any]]] = None,
        unseen_topics: Optional[List[str]] = None,
    ) -> str:
        """Render prompt context honoring strict hierarchy: Manual Dossier > Monika Notes > MasFlagLorebook."""
        await self._ensure_init()
        dossier = await self.get_dossier()
        populated_fields = _extract_populated_dossier_fields(dossier)
        active_notes, _ = await self._resolve_active_notes(monika_notes)
        raw_mas_flags = await self._load_mas_flags_from_db() if mas_flags is None else dict(mas_flags or {})

        sections: List[str] = []

        # Tier 1: Manual Dossier (highest priority)
        dossier_lines = self._render_dossier_tier_lines(dossier, allow_18_plus=allow_18_plus)
        if dossier_lines:
            sections.append("[Досье игрока (приоритет 1, ручной источник истины)]\n" + "\n".join(dossier_lines))

        # Tier 2: Confirmed active Monika Notes (non-vault, non-conflicting with Tier 1)
        note_lines: List[str] = []
        kept_notes: List[Dict[str, Any]] = []
        for note in active_notes:
            if _note_conflicts_with_dossier(note, populated_fields):
                continue
            txt = str(note.get("content") or "").strip()
            if not txt:
                continue
            kept_notes.append(note)
            if len(note_lines) < 20:
                note_lines.append(f"- {txt[:220]}")
        if note_lines:
            sections.append("[Заметки Моники (приоритет 2, подтвержденные наблюдения)]\n" + "\n".join(note_lines))

        # Tier 3: Read-only MasFlagLorebook (filtered by Tier 1 and Tier 2 overrides)
        overridden_flags = _compute_overridden_mas_flags(populated_fields, kept_notes)
        filtered_mas_flags = {
            k: v for k, v in raw_mas_flags.items() if str(k).strip() not in overridden_flags
        }
        mapped_mas = map_mas_pm_flags(filtered_mas_flags)
        mas_facts = [
            f for f in mapped_mas.all_facts
            if f and not f.startswith("НЕ ") and "чувствительный режим MAS" not in f
        ]
        if mas_facts:
            sections.append(
                "[Сейв MAS / MasFlagLorebook (приоритет 3, read-only)]\n- " + "; ".join(mas_facts[:20])
            )

        # Strict additive taboo guard (dossier + MAS taboos)
        taboos = self._collect_taboos(dossier, mapped_mas.taboos)
        if taboos:
            sections.append("ЗАПРЕТНЫЕ ТАБУ-ТЕМЫ (НЕ поднимать и не шутить об этом): " + "; ".join(taboos[:15]))

        if unseen_topics:
            sections.append(
                "Анти-спойлер MAS (не спойлери непросмотренные нативные темы): "
                + ", ".join(str(t) for t in unseen_topics[:8])
            )

        return "\n\n".join(sections)

    def _render_dossier_tier_lines(self, dossier: PlayerDossier, *, allow_18_plus: bool) -> List[str]:
        lines: List[str] = []
        for spec in DOSSIER_BLOCKS:
            if spec.requires_18_plus and not allow_18_plus:
                continue
            blk = dossier.blocks.get(spec.block_id)
            if blk is None or not blk.data:
                continue
            field_titles = {f.field_key: f.title_ru for f in spec.fields}
            bits: List[str] = []
            for fk, val in blk.data.items():
                if not _is_filled_value(val):
                    continue
                if spec.requires_18_plus and fk == "allow_18_plus":
                    continue
                label = field_titles.get(fk, fk)
                bits.append(f"{label}: {_format_value(val)[:160]}")
            if bits:
                lines.append(f"- {spec.title_ru}: " + "; ".join(bits))
        return lines

    def _collect_taboos(self, dossier: PlayerDossier, mas_taboos: Iterable[str]) -> List[str]:
        combined: List[str] = []
        b_data = dossier.blocks["boundaries_taboos"].data
        for key in ("taboo_topics", "hard_limits"):
            val = b_data.get(key)
            if isinstance(val, list):
                combined.extend(str(x).strip() for x in val if _is_filled_value(x))
            elif isinstance(val, str) and val.strip() and "никаких" not in val.lower():
                combined.append(val.strip())
        combined.extend(str(t).strip() for t in mas_taboos if t and str(t).strip())
        return list(dict.fromkeys(combined))

    async def export_markdown_files(
        self,
        *,
        monika_notes: Optional[List[Dict[str, Any]]] = None,
        allow_18_plus: bool = False,
    ) -> Dict[str, Any]:
        """Atomically export memory_diary/USER.md and MEMORY.md via os.replace, excluding vault_private=1 notes."""
        await self._ensure_init()
        dossier = await self.get_dossier()
        active_notes, vault_excluded = await self._resolve_active_notes(monika_notes)
        pending = await self.list_proposals(status="pending")
        now_str = self._now_fn().isoformat()

        include_18 = bool(
            allow_18_plus and bool(dossier.blocks["intimacy_18plus"].data.get("allow_18_plus", False))
        )
        user_md = self._build_user_markdown(dossier, now_str=now_str, include_18_plus=include_18)
        memory_md = self._build_memory_markdown(
            active_notes,
            pending_count=len(pending),
            vault_excluded=vault_excluded,
            now_str=now_str,
        )

        user_path = self.diary_dir / "USER.md"
        memory_path = self.diary_dir / "MEMORY.md"
        await asyncio.to_thread(_atomic_write_text, user_path, user_md)
        await asyncio.to_thread(_atomic_write_text, memory_path, memory_md)
        await self._set_meta("last_markdown_export_at", now_str)

        return {
            "status": "ok",
            "user_md": str(user_path),
            "memory_md": str(memory_path),
            "exported_at": now_str,
            "notes_exported": len(active_notes),
            "vault_excluded": vault_excluded,
        }

    def _build_user_markdown(self, dossier: PlayerDossier, *, now_str: str, include_18_plus: bool) -> str:
        lines = [
            "# Player Dossier (USER.md)",
            "",
            f"- Source of truth: SQLite `player_dossier` (schema v{dossier.schema_version})",
            "- Hierarchy: Manual Dossier > Confirmed Monika Notes > MasFlagLorebook",
            f"- Exported at: {now_str}",
            "",
        ]
        for spec in DOSSIER_BLOCKS:
            if spec.requires_18_plus and not include_18_plus:
                continue
            blk = dossier.blocks.get(spec.block_id)
            lines.append(f"## {spec.order}. {spec.title_ru} (`{spec.block_id}`)")
            if blk is None or not blk.data:
                lines.append("_Пока не заполнено._")
                lines.append("")
                continue
            field_titles = {f.field_key: f.title_ru for f in spec.fields}
            wrote_any = False
            for fk, val in blk.data.items():
                if not _is_filled_value(val):
                    continue
                label = field_titles.get(fk, fk)
                lines.append(f"- **{label}** (`{fk}`): {_format_value(val)}")
                wrote_any = True
            if not wrote_any:
                lines.append("_Пока не заполнено._")
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    def _build_memory_markdown(
        self,
        active_notes: List[Dict[str, Any]],
        *,
        pending_count: int,
        vault_excluded: int,
        now_str: str,
    ) -> str:
        lines = [
            "# Monika Confirmed Notes (MEMORY.md)",
            "",
            "- Source of truth: SQLite `facts` (active, non-vault notes only)",
            f"- Exported at: {now_str}",
            f"- Active notes exported: {len(active_notes)}",
            f"- Vault private notes excluded: {vault_excluded}",
            f"- Pending dossier diff proposals: {pending_count}",
            "",
        ]
        if not active_notes:
            lines.append("_Подтвержденных заметок пока нет._")
            lines.append("")
        else:
            for note in active_notes:
                content = str(note.get("content") or "").strip()
                if not content:
                    continue
                scope = str(note.get("scope") or note.get("category") or "user").strip()
                nid = str(note.get("id") or note.get("note_id") or "").strip()
                prefix = f"[{scope}]" + (f" ({nid})" if nid else "")
                lines.append(f"- {prefix} {content}")
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    async def propose_update(
        self,
        note_id: str,
        block_id: str,
        patch: Dict[str, Any],
        *,
        rationale: str = "",
    ) -> DossierProposal:
        """Queue a daily diff-proposal from a Monika note to a PlayerDossier block."""
        await self._ensure_init()
        nid = str(note_id or "").strip()
        bid = str(block_id or "").strip()
        if not nid:
            raise ValueError("note_id is required")
        if bid not in DOSSIER_BLOCK_MAP:
            raise ValueError(f"Unknown dossier block_id: {bid}")
        if not isinstance(patch, dict) or not patch:
            raise ValueError("patch must be a non-empty dictionary")
        assert self._db is not None and self._manager is not None

        clean_patch = {
            str(k).strip(): _sanitize_value(v)
            for k, v in patch.items()
            if str(k).strip()
        }
        if not clean_patch:
            raise ValueError("patch contains no valid keys")

        canonical_patch = json.dumps(clean_patch, ensure_ascii=False, sort_keys=True)
        cur = await self._db.execute(
            """
            SELECT proposal_id, note_id, block_id, patch_json, diff_preview_json, rationale, status, created_at, resolved_at
            FROM pending_dossier_proposals
            WHERE note_id = ? AND block_id = ? AND patch_json = ? AND status = 'pending'
            LIMIT 1
            """,
            (nid, bid, canonical_patch),
        )
        existing_row = await cur.fetchone()
        if existing_row is not None:
            return self._row_to_proposal(existing_row)

        dossier = await self.get_dossier()
        current_data = dossier.blocks[bid].data
        diff_preview = {
            k: {"before": current_data.get(k), "after": v}
            for k, v in clean_patch.items()
            if current_data.get(k) != v
        }

        proposal_id = f"prop_{uuid.uuid4().hex[:12]}"
        now_str = self._now_fn().isoformat()
        async with self._manager.write_transaction() as tx:
            await tx.execute(
                """
                INSERT INTO pending_dossier_proposals
                    (proposal_id, note_id, block_id, patch_json, diff_preview_json, rationale, status, created_at, resolved_at)
                VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, NULL)
                """,
                (
                    proposal_id,
                    nid,
                    bid,
                    canonical_patch,
                    json.dumps(diff_preview, ensure_ascii=False),
                    str(rationale or "").strip()[:400],
                    now_str,
                ),
            )

        return DossierProposal(
            proposal_id=proposal_id,
            note_id=nid,
            block_id=bid,
            patch=clean_patch,
            diff_preview=diff_preview,
            rationale=str(rationale or "").strip()[:400],
            status="pending",
            created_at=now_str,
            resolved_at=None,
        )

    async def list_proposals(
        self,
        *,
        status: Optional[str] = "pending",
        limit: int = 50,
    ) -> List[DossierProposal]:
        await self._ensure_init()
        assert self._db is not None
        safe_limit = max(1, min(200, int(limit)))
        if status is None or str(status).strip().lower() == "all":
            cur = await self._db.execute(
                """
                SELECT proposal_id, note_id, block_id, patch_json, diff_preview_json, rationale, status, created_at, resolved_at
                FROM pending_dossier_proposals
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (safe_limit,),
            )
        else:
            st = str(status).strip().lower()
            cur = await self._db.execute(
                """
                SELECT proposal_id, note_id, block_id, patch_json, diff_preview_json, rationale, status, created_at, resolved_at
                FROM pending_dossier_proposals
                WHERE status = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (st, safe_limit),
            )
        rows = await cur.fetchall()
        return [self._row_to_proposal(r) for r in rows]

    async def resolve_proposal(
        self,
        proposal_id: str,
        decision: str,
        *,
        export_markdown: bool = False,
    ) -> DossierProposal:
        """Approve (atomically merges patch into player_dossier) or reject a pending proposal."""
        await self._ensure_init()
        norm_decision = _VALID_DECISIONS.get(str(decision or "").strip().lower())
        if norm_decision is None:
            raise ValueError(f"Invalid proposal decision: {decision}")
        pid = str(proposal_id or "").strip()
        assert self._db is not None and self._manager is not None

        now_str = self._now_fn().isoformat()
        async with self._manager.write_transaction() as tx:
            cur = await tx.execute(
                """
                SELECT proposal_id, note_id, block_id, patch_json, diff_preview_json, rationale, status, created_at, resolved_at
                FROM pending_dossier_proposals
                WHERE proposal_id = ?
                """,
                (pid,),
            )
            row = await cur.fetchone()
            if row is None:
                raise KeyError(f"Unknown proposal_id: {pid}")
            prop = self._row_to_proposal(row)
            if prop.status != "pending":
                if prop.status == norm_decision:
                    return prop
                raise ValueError(f"Proposal {pid} already resolved as {prop.status}")

            if norm_decision == "approved":
                cur_blk = await tx.execute(
                    "SELECT data_json, version FROM player_dossier WHERE block_id = ?",
                    (prop.block_id,),
                )
                blk_row = await cur_blk.fetchone()
                existing_data: Dict[str, Any] = {}
                version = 1
                if blk_row is not None:
                    try:
                        loaded = json.loads(blk_row[0] or "{}")
                        if isinstance(loaded, dict):
                            existing_data = loaded
                    except Exception:
                        existing_data = {}
                    version = int(blk_row[1] or 1) + 1
                merged = dict(existing_data)
                for k, v in prop.patch.items():
                    if v is None:
                        merged.pop(k, None)
                    else:
                        merged[k] = _sanitize_value(v)
                await tx.execute(
                    """
                    UPDATE player_dossier
                    SET data_json = ?, source = 'proposal_approved', version = ?, updated_at = ?
                    WHERE block_id = ?
                    """,
                    (json.dumps(merged, ensure_ascii=False), version, now_str, prop.block_id),
                )

            await tx.execute(
                """
                UPDATE pending_dossier_proposals
                SET status = ?, resolved_at = ?
                WHERE proposal_id = ?
                """,
                (norm_decision, now_str, pid),
            )

        resolved = prop.model_copy(update={"status": norm_decision, "resolved_at": now_str})
        if export_markdown and norm_decision == "approved":
            await self.export_markdown_files()
        return resolved

    async def generate_daily_proposals(
        self,
        candidate_notes: List[Dict[str, Any]],
        *,
        max_proposals: int = 10,
    ) -> List[DossierProposal]:
        """IdleLoop daily diff-proposal batcher: queues non-vault note diffs without overwriting manual dossier."""
        await self._ensure_init()
        dossier = await self.get_dossier()
        created: List[DossierProposal] = []
        cap = max(1, int(max_proposals))
        for note in candidate_notes:
            if len(created) >= cap:
                break
            eligible, _ = _is_note_eligible(note)
            if not eligible:
                continue
            bid = str(note.get("block_id") or "").strip()
            if bid not in DOSSIER_BLOCK_MAP:
                continue
            patch = note.get("patch")
            if not isinstance(patch, dict) or not patch:
                continue
            current = dossier.blocks[bid].data
            effective = {k: v for k, v in patch.items() if current.get(k) != _sanitize_value(v)}
            if not effective:
                continue
            nid = str(note.get("note_id") or note.get("id") or f"note_{uuid.uuid4().hex[:8]}")
            prop = await self.propose_update(
                nid,
                bid,
                effective,
                rationale=str(note.get("rationale") or note.get("content") or "")[:300],
            )
            created.append(prop)
        return created

    async def pick_curiosity_field(
        self,
        *,
        activity_category: str = "idle",
        cooldown_hours: float = DEFAULT_CURIOSITY_COOLDOWN_HOURS,
        lang: str = "ru",
        allow_18_plus: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Pick 1 high-priority empty dossier field respecting >=48h cooldown, quiet activities, and snooze."""
        if str(activity_category or "").strip().lower() in _QUIET_ACTIVITIES:
            return None
        await self._ensure_init()
        now = self._now_fn()
        last_asked = _parse_iso(await self._get_meta("last_curiosity_asked_at"))
        if last_asked is not None and (now - last_asked) < timedelta(hours=float(cooldown_hours)):
            return None

        snooze_map = await self._get_meta("curiosity_snooze_map", {})
        if not isinstance(snooze_map, dict):
            snooze_map = {}

        dossier = await self.get_dossier()
        is_en = str(lang or "ru").lower().startswith("en")
        candidates: List[Tuple[int, int, Dict[str, Any]]] = []
        for blk_spec in DOSSIER_BLOCKS:
            if blk_spec.requires_18_plus and not allow_18_plus:
                continue
            blk_data = dossier.blocks[blk_spec.block_id].data
            for fld_idx, fld in enumerate(blk_spec.fields):
                if fld.curiosity_priority <= 0:
                    continue
                if fld.sensitive_18plus and not allow_18_plus:
                    continue
                if _is_filled_value(blk_data.get(fld.field_key)):
                    continue
                skey = f"{blk_spec.block_id}.{fld.field_key}"
                snooze_info = snooze_map.get(skey) or {}
                snooze_until = _parse_iso(snooze_info.get("snoozed_until"))
                if snooze_until is not None and snooze_until > now:
                    continue
                prompt_text = fld.curiosity_prompt_en if is_en else fld.curiosity_prompt_ru
                if not prompt_text:
                    continue
                candidates.append(
                    (
                        -fld.curiosity_priority,
                        blk_spec.order * 100 + fld_idx,
                        {
                            "block_id": blk_spec.block_id,
                            "field_key": fld.field_key,
                            "slot_key": fld.legacy_slot_key or fld.field_key,
                            "title": fld.title_en if is_en else fld.title_ru,
                            "prompt": prompt_text,
                        },
                    )
                )
        if not candidates:
            return None
        candidates.sort(key=lambda item: (item[0], item[1]))
        return candidates[0][2]

    async def mark_curiosity_asked(self, block_id: Optional[str] = None, field_key: Optional[str] = None) -> None:
        await self._ensure_init()
        now_str = self._now_fn().isoformat()
        await self._set_meta("last_curiosity_asked_at", now_str)
        if block_id and field_key:
            await self._set_meta("last_curiosity_target", {"block_id": block_id, "field_key": field_key, "at": now_str})

    async def record_curiosity_ignore(
        self,
        block_id: str,
        field_key: str,
        *,
        snooze_days: int = 30,
    ) -> Dict[str, Any]:
        await self._ensure_init()
        bid = str(block_id or "").strip()
        if bid not in DOSSIER_BLOCK_MAP:
            raise ValueError(f"Unknown dossier block_id: {bid}")
        fkey = str(field_key or "").strip()
        if not fkey:
            raise ValueError("field_key is required")

        now = self._now_fn()
        snooze_map = await self._get_meta("curiosity_snooze_map", {})
        if not isinstance(snooze_map, dict):
            snooze_map = {}
        key = f"{bid}.{fkey}"
        entry = dict(snooze_map.get(key) or {})
        ignores = int(entry.get("ask_ignores") or 0) + 1
        snoozed_until = (now + timedelta(days=int(snooze_days))).isoformat() if ignores >= 2 else entry.get("snoozed_until")
        entry["ask_ignores"] = ignores
        entry["snoozed_until"] = snoozed_until
        snooze_map[key] = entry
        await self._set_meta("curiosity_snooze_map", snooze_map)
        return {"block_id": bid, "field_key": fkey, "ask_ignores": ignores, "snoozed_until": snoozed_until}

    @staticmethod
    def _row_to_proposal(row: Any) -> DossierProposal:
        try:
            patch = json.loads(row[3] or "{}")
        except Exception:
            patch = {}
        try:
            diff_preview = json.loads(row[4] or "{}")
        except Exception:
            diff_preview = {}
        return DossierProposal(
            proposal_id=str(row[0]),
            note_id=str(row[1]),
            block_id=str(row[2]),
            patch=patch if isinstance(patch, dict) else {},
            diff_preview=diff_preview if isinstance(diff_preview, dict) else {},
            rationale=str(row[5] or ""),
            status=str(row[6] or "pending"),
            created_at=str(row[7] or ""),
            resolved_at=str(row[8]) if row[8] else None,
        )
