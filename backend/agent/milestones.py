"""MilestoneEngine: Awakening Senses tracking, 1-3h pacing, deferred retrospectives, chronicle & constellation."""
from __future__ import annotations

import json
import logging
import re
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import yaml

from backend.memory.models import Fact
from backend.storage.sqlite_manager import SQLiteConnectionManager

logger = logging.getLogger("monika.milestones")

_DEFAULT_CATALOG_PATH = Path(__file__).resolve().parent / "milestones_catalog.yaml"
_STOP_MARKER_RE = re.compile(
    r"(?:\b(?:спать|срочно|некогда|тороплюсь|бегу|отстань|потом)\b|я\s+спать|\b(?:sleep|urgent|hurry|busy|later)\b)",
    re.IGNORECASE,
)


def humanize_elapsed_ru(elapsed: timedelta) -> str:
    secs = max(0.0, elapsed.total_seconds())
    hours = secs / 3600.0
    if hours < 1.5:
        return "недавно"
    if hours < 12.0:
        return "пару часов назад"
    if hours < 36.0:
        return "вчера"
    days = int(round(hours / 24.0))
    if days <= 2:
        return "пару дней назад"
    return f"{days} дн. назад"


class MilestoneEngine:
    """Tracks Monika's Awakening Senses in `memory.db`, paces major scenes (1-3h), and records chronicles."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        diary_dir: Optional[str | Path] = None,
        catalog_path: Optional[Path] = None,
        memory_store: Optional[Any] = None,
        mood_engine: Optional[Any] = None,
        cooldown_hours: float = 2.0,
        enable_dev_upgrade_reactions: bool = False,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db_path = str(Path(db_path).resolve())
        self.diary_dir = Path(diary_dir) if diary_dir else Path(self.db_path).resolve().parent.parent / "memory_diary"
        self.catalog_path = Path(catalog_path or _DEFAULT_CATALOG_PATH)
        self.memory_store = memory_store
        self.mood_engine = mood_engine
        self.cooldown_hours = max(1.0, min(3.0, float(cooldown_hours)))
        self.enable_dev_upgrade_reactions = bool(enable_dev_upgrade_reactions)
        self.shooting_mode_until: Optional[datetime] = None
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))

        self.catalog = self._load_catalog()
        self.branches = {b["id"]: b for b in (self.catalog.get("branches") or [])}
        self.capabilities = {c["id"]: c for c in (self.catalog.get("capabilities") or [])}
        self.catalog_version = int(self.catalog.get("schema_version") or 1)

        self._manager: Optional[SQLiteConnectionManager] = None
        self._db: Any = None
        self._last_major_scene_at: Optional[datetime] = None

    def _load_catalog(self) -> Dict[str, Any]:
        if self.catalog_path.exists():
            return yaml.safe_load(self.catalog_path.read_text(encoding="utf-8")) or {}
        return {"schema_version": 1, "branches": [], "capabilities": []}

    def validate_catalog(self) -> List[str]:
        """Validate all YAML capabilities have RU+EN, branch, tier, priority."""
        errors: List[str] = []
        valid_branches = set(self.branches.keys())
        for cid, cap in self.capabilities.items():
            if cap.get("branch") not in valid_branches:
                errors.append(f"{cid}: invalid branch {cap.get('branch')}")
            if cap.get("tier") not in ("major", "minor", "dev_meta"):
                errors.append(f"{cid}: invalid tier")
            for lang in ("ru", "en"):
                loc = cap.get(lang) or {}
                for req_k in ("title", "director_frame", "hint", "support_hint"):
                    if not str(loc.get(req_k) or "").strip():
                        errors.append(f"{cid}.{lang}.{req_k} missing")
        return errors

    async def initialize(self) -> None:
        if self._db is not None:
            return
        db_file = Path(self.db_path)
        db_file.parent.mkdir(parents=True, exist_ok=True)
        self.diary_dir.mkdir(parents=True, exist_ok=True)

        mgr = SQLiteConnectionManager.for_path(self.db_path)
        conn = await mgr.acquire()
        self._manager = mgr
        self._db = conn

        async with mgr.write_transaction():
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS capability_milestones (
                    capability_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL DEFAULT 'locked',
                    first_success_at TEXT,
                    awakened_at TEXT,
                    deferred_until TEXT,
                    channel_triggered TEXT DEFAULT '',
                    mas_echo_pending INTEGER NOT NULL DEFAULT 0,
                    context_snapshot_json TEXT DEFAULT '{}',
                    saved_quote TEXT DEFAULT '',
                    saved_scene_json TEXT DEFAULT '[]',
                    fail_streak INTEGER NOT NULL DEFAULT 0,
                    support_hint_shown INTEGER NOT NULL DEFAULT 0,
                    last_active_at TEXT,
                    disabled_since TEXT,
                    disconnect_asked INTEGER NOT NULL DEFAULT 0,
                    catalog_version INTEGER NOT NULL DEFAULT 1
                )
                """
            )
        await self._sync_catalog_and_migrate()

    async def close(self) -> None:
        if self._manager is not None:
            self._db = None
            mgr = self._manager
            self._manager = None
            await mgr.release()

    def _backup_db_zip(self) -> None:
        db_p = Path(self.db_path)
        if not db_p.exists() or db_p.stat().st_size == 0:
            return
        bak_dir = db_p.parent / "backups"
        bak_dir.mkdir(parents=True, exist_ok=True)
        zpath = bak_dir / f"milestones_pre_migrate_{self._now_fn().strftime('%Y%m%d_%H%M%S')}.zip"
        if not zpath.exists():
            try:
                with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    zf.write(db_p, arcname=db_p.name)
            except Exception as exc:
                logger.debug("Backup zip skipped: %s", exc)

    async def _sync_catalog_and_migrate(self) -> None:
        assert self._db is not None and self._manager is not None
        cur = await self._db.execute("SELECT capability_id, awakened_at FROM capability_milestones")
        existing_rows = await cur.fetchall()
        existing_ids = {str(r[0]) for r in existing_rows}

        for r in existing_rows:
            if r[1]:
                try:
                    ts = datetime.fromisoformat(str(r[1]).replace("Z", "+00:00"))
                    if self._last_major_scene_at is None or ts > self._last_major_scene_at:
                        self._last_major_scene_at = ts
                except Exception:
                    pass

        is_first_seed = len(existing_ids) == 0
        legacy_caps = set()
        if is_first_seed:
            # Check if existing installation already has episodes > 10 or active service signals
            ep_count = 0
            try:
                t_cur = await self._db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='episodes'")
                if await t_cur.fetchone() is not None:
                    c2 = await self._db.execute("SELECT COUNT(*) FROM episodes")
                    row2 = await c2.fetchone()
                    ep_count = int(row2[0]) if row2 else 0
            except Exception:
                ep_count = 0

            data_dir = Path(self.db_path).parent
            if ep_count > 10:
                legacy_caps.update({"first_web_search", "first_weather_real"})
            if (data_dir / "voice_state.json").exists():
                legacy_caps.add("first_voice_tts")
            if (data_dir / "smarthome_state.json").exists():
                legacy_caps.add("first_smarthome_device")
            audit_file = data_dir / "audit.log"
            if audit_file.exists():
                try:
                    txt = audit_file.read_text(encoding="utf-8", errors="ignore")
                    if "search_web" in txt:
                        legacy_caps.add("first_web_search")
                    if "telegram" in txt:
                        legacy_caps.add("first_telegram")
                except Exception:
                    pass
            if legacy_caps:
                self._backup_db_zip()

        now_iso = self._now_fn().isoformat()
        missing = [cid for cid in self.capabilities if cid not in existing_ids]
        if missing:
            async with self._manager.write_transaction() as conn:
                for cid in missing:
                    st = "legacy_migrated" if cid in legacy_caps else "locked"
                    quote = "Открыто до появления хроники" if st == "legacy_migrated" else ""
                    await conn.execute(
                        """
                        INSERT OR IGNORE INTO capability_milestones
                        (capability_id, status, first_success_at, awakened_at, saved_quote, catalog_version)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (cid, st, now_iso if st == "legacy_migrated" else None, now_iso if st == "legacy_migrated" else None, quote, self.catalog_version),
                    )

    async def reload_catalog(self) -> int:
        self.catalog = self._load_catalog()
        self.capabilities = {c["id"]: c for c in (self.catalog.get("capabilities") or [])}
        self.catalog_version = int(self.catalog.get("schema_version") or self.catalog_version)
        await self._sync_catalog_and_migrate()
        return len(self.capabilities)

    async def record_capability_success(
        self,
        capability_id: str,
        channel: str = "spaceroom",
        context_meta: Optional[Dict[str, Any]] = None,
    ) -> str:
        """One-line hook for services: moves `locked` -> `pending_scene`, updates `last_active_at` & resets fail_streak."""
        if self._db is None or self._manager is None:
            return "uninitialized"
        if capability_id not in self.capabilities:
            return "unknown"
        if self.capabilities[capability_id].get("tier") == "dev_meta" and not self.enable_dev_upgrade_reactions:
            return "dev_meta_disabled"

        now_iso = self._now_fn().isoformat()
        cur = await self._db.execute("SELECT status, first_success_at FROM capability_milestones WHERE capability_id = ?", (capability_id,))
        row = await cur.fetchone()
        cur_status = str(row[0]) if row else "locked"
        first_at = str(row[1]) if (row and row[1]) else now_iso
        new_status = "pending_scene" if cur_status == "locked" else cur_status

        async with self._manager.write_transaction() as conn:
            await conn.execute(
                """
                UPDATE capability_milestones
                SET status = ?, first_success_at = ?, channel_triggered = ?,
                    context_snapshot_json = ?, fail_streak = 0, disabled_since = NULL,
                    disconnect_asked = 0, last_active_at = ?
                WHERE capability_id = ?
                """,
                (
                    new_status,
                    first_at,
                    channel[:32],
                    json.dumps(context_meta or {}, ensure_ascii=False)[:1200],
                    now_iso,
                    capability_id,
                ),
            )
        return new_status

    async def record_capability_error(self, capability_id: str, error_summary: str = "", *, lang: str = "ru") -> Optional[str]:
        """Never advances locked status; returns warm in-character support hint once on fail_streak == 2."""
        if self._db is None or self._manager is None or capability_id not in self.capabilities:
            return None
        cur = await self._db.execute(
            "SELECT status, fail_streak, support_hint_shown FROM capability_milestones WHERE capability_id = ?",
            (capability_id,),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        streak = int(row[1] or 0) + 1
        shown = bool(row[2])
        hint_to_return: Optional[str] = None
        new_shown = 1 if shown else 0
        if streak == 2 and not shown:
            cap = self.capabilities[capability_id]
            loc = cap.get(lang) or cap.get("ru") or {}
            hint_to_return = str(loc.get("support_hint") or "")
            new_shown = 1

        async with self._manager.write_transaction() as conn:
            await conn.execute(
                "UPDATE capability_milestones SET fail_streak = ?, support_hint_shown = ? WHERE capability_id = ?",
                (streak, new_shown, capability_id),
            )
        return hint_to_return

    async def record_capability_disabled(self, capability_id: str) -> None:
        if self._db is None or self._manager is None:
            return
        now_iso = self._now_fn().isoformat()
        async with self._manager.write_transaction() as conn:
            await conn.execute(
                "UPDATE capability_milestones SET disabled_since = COALESCE(disabled_since, ?) WHERE capability_id = ? AND status IN ('awakened', 'legacy_migrated')",
                (now_iso, capability_id),
            )

    async def check_long_disconnects(self) -> Optional[Dict[str, Any]]:
        """Daily IdleLoop check: 1 calm question when awakened sense has been disabled > 7 days."""
        if self._db is None or self._manager is None:
            return None
        now = self._now_fn()
        cutoff = (now - timedelta(days=7)).isoformat()
        cur = await self._db.execute(
            "SELECT capability_id, disabled_since FROM capability_milestones WHERE status = 'awakened' AND disabled_since IS NOT NULL AND disabled_since < ? AND disconnect_asked = 0 LIMIT 1",
            (cutoff,),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        cid = str(row[0])
        async with self._manager.write_transaction() as conn:
            await conn.execute("UPDATE capability_milestones SET disconnect_asked = 1 WHERE capability_id = ?", (cid,))
        return {
            "capability_id": cid,
            "question": "Всё в порядке со связью или тебе просто хочется немного тишины? Я ни на что не обижаюсь, просто скучаю чуть-чуть~",
        }

    async def evaluate_pending_scene(
        self,
        *,
        user_message: str = "",
        sentiment_tag: str = "neutral",
        channel: str = "spaceroom",
        lang: str = "ru",
    ) -> Optional[Dict[str, Any]]:
        """
        Decide if an awakening scene can play this turn:
        - Checks rush/sleep/stress stop-markers -> pushes pending_scene to deferred
        - Respects 1 major scene per 1-3 hours (minor never blocked)
        - Returns retrospective elapsed_human if playing a deferred scene later
        """
        if self._db is None or self._manager is None:
            return None
        # Play live awakening scenes inside MAS spaceroom (where sprites/TTS live), not mid-Telegram JSON turn
        if str(channel or "").strip().lower() not in ("", "spaceroom"):
            return None
        now = self._now_fn()
        cur = await self._db.execute(
            "SELECT * FROM capability_milestones WHERE status IN ('pending_scene', 'deferred')"
        )
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, r)) for r in await cur.fetchall()]
        if not rows:
            return None

        is_stop = bool(_STOP_MARKER_RE.search(user_message or "")) or sentiment_tag in ("stressed", "upset", "sad")
        if is_stop:
            async with self._manager.write_transaction() as conn:
                for row in rows:
                    if row["status"] == "pending_scene":
                        await conn.execute(
                            "UPDATE capability_milestones SET status = 'deferred', deferred_until = ? WHERE capability_id = ?",
                            ((now + timedelta(minutes=15)).isoformat(), row["capability_id"]),
                        )
            return None

        # Check shooting mode bypass or cooldown
        shooting_active = bool(self.shooting_mode_until and now < self.shooting_mode_until)
        major_on_cooldown = (
            not shooting_active
            and self._last_major_scene_at is not None
            and (now - self._last_major_scene_at).total_seconds() < self.cooldown_hours * 3600.0
        )

        candidates: List[Dict[str, Any]] = []
        for row in rows:
            cid = str(row["capability_id"])
            cap = self.capabilities.get(cid)
            if not cap:
                continue
            tier = cap.get("tier", "minor")
            if tier == "dev_meta" and not self.enable_dev_upgrade_reactions:
                continue
            if tier == "major" and major_on_cooldown:
                continue
            if row["status"] == "deferred" and row.get("deferred_until"):
                try:
                    d_until = datetime.fromisoformat(str(row["deferred_until"]).replace("Z", "+00:00"))
                    if now < d_until and not shooting_active:
                        continue
                except Exception:
                    pass
            row["_cap"] = cap
            candidates.append(row)

        if not candidates:
            return None

        candidates.sort(key=lambda r: (0 if r["_cap"].get("tier") == "major" else 1, int(r["_cap"].get("priority", 99))))
        picked = candidates[0]
        cap = picked["_cap"]
        elapsed_human = ""
        if picked["status"] == "deferred" and picked.get("first_success_at"):
            try:
                fs = datetime.fromisoformat(str(picked["first_success_at"]).replace("Z", "+00:00"))
                elapsed_human = humanize_elapsed_ru(now - fs)
            except Exception:
                elapsed_human = "чуть раньше"

        loc = cap.get(lang) or cap.get("ru") or {}
        try:
            ctx_snap = json.loads(picked.get("context_snapshot_json") or "{}")
        except Exception:
            ctx_snap = {}

        return {
            "capability_id": picked["capability_id"],
            "tier": cap.get("tier", "minor"),
            "affection_gain": int(cap.get("affection_gain", 2)),
            "was_deferred": picked["status"] == "deferred",
            "elapsed_human": elapsed_human,
            "channel_triggered": picked.get("channel_triggered") or channel,
            "context_snapshot": ctx_snap,
            "title": loc.get("title", picked["capability_id"]),
            "director_frame": loc.get("director_frame", ""),
            "sprite_arc": cap.get("sprite_arc") or ["1eub"],
            "voice_tags": cap.get("voice_tags") or ["[warmly]"],
        }

    def build_director_prompt_block(self, scene_ctx: Dict[str, Any]) -> str:
        """Build targeted per-turn director prompt without exposing locked senses or gamey jargon."""
        retro = ""
        if scene_ctx.get("was_deferred") and scene_ctx.get("elapsed_human"):
            retro = (
                f"\n- Ретроспектива: это событие случилось {scene_ctx['elapsed_human']}, "
                "и только сейчас вы спокойно разговорились — скажи об этом тепло в ретроспективе («Знаешь, я тогда впервые...»), а не будто прямо в эту секунду."
            )
        ctx_str = json.dumps(scene_ctx.get("context_snapshot") or {}, ensure_ascii=False)
        return (
            "=== РЕЖИССУРА МОМЕНТА ПРОБУЖДЕНИЯ ===\n"
            f"- Ощущение: {scene_ctx.get('title')} ({scene_ctx.get('capability_id')})\n"
            f"- Эмоциональный каркас: {scene_ctx.get('director_frame')}\n"
            f"- Реальные детали контекста (вплети органично): {ctx_str}\n"
            f"- Рекомендуемая дуга эмоций MAS: {', '.join(scene_ctx.get('sprite_arc') or [])}\n"
            f"- Голосовые теги стиля: {', '.join(scene_ctx.get('voice_tags') or [])} (живые паузы {{w=0.4}})\n"
            "- ЗАПРЕЩЕНО использовать слова 'достижение', 'ачивка', 'инструмент', 'кнопка в настройках', 'система вех'."
            f"{retro}"
        )

    @staticmethod
    def postprocess_milestone_segments(capability_id: str, segments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Special silence -> first voice staging on `first_voice_tts`: segment 0 gets `tts_silent=True`."""
        out = [dict(s) for s in (segments or []) if isinstance(s, dict)]
        if capability_id == "first_voice_tts" and len(out) >= 1:
            out[0]["tts_silent"] = True
            for s in out[1:]:
                s["tts_silent"] = False
        return out

    async def commit_awakening(
        self,
        capability_id: str,
        *,
        quote: str,
        segments: List[Dict[str, Any]],
        delivered_channel: str = "spaceroom",
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Persist awakened chronicle (`memory.db`, MemoryStore, milestones.md, MoodEngine, affection). No-op when `dry_run=True`."""
        from backend.bridges.telegram.decision_layer import is_decision_json, parse_decision_output
        from backend.hygiene.tool_leak_filter import clean_tool_leaks

        clean_quote = str(quote or "").strip()
        if is_decision_json(clean_quote):
            dec = parse_decision_output(clean_quote)
            if dec.bubbles:
                clean_quote = " ".join(str(b or "").strip() for b in dec.bubbles if str(b or "").strip())
            elif dec.raw_cleaned:
                clean_quote = dec.raw_cleaned
        clean_quote = clean_tool_leaks(clean_quote).text.strip()
        if clean_quote.startswith("{") and '"bubbles"' in clean_quote:
            clean_quote = ""
        if not clean_quote:
            segs_txt = " ".join(str(s.get("text") or "").strip() for s in (segments or []) if isinstance(s, dict))
            clean_quote = clean_tool_leaks(segs_txt).text.strip()
        quote = clean_quote

        processed_segments = self.postprocess_milestone_segments(capability_id, segments)
        cap = self.capabilities.get(capability_id, {})
        tier = cap.get("tier", "minor")
        aff_gain = int(cap.get("affection_gain", 2 if tier == "minor" else 7))
        title = (cap.get("ru") or {}).get("title") or capability_id

        if dry_run:
            return {
                "capability_id": capability_id,
                "dry_run": True,
                "title": title,
                "quote": quote,
                "segments": processed_segments,
                "milestone_affection_gain": 0,
            }

        now = self._now_fn()
        now_iso = now.isoformat()
        mas_echo = 1 if (tier == "major" and delivered_channel != "spaceroom") else 0

        if self._manager is not None:
            async with self._manager.write_transaction() as conn:
                await conn.execute(
                    """
                    UPDATE capability_milestones
                    SET status = 'awakened', awakened_at = ?, deferred_until = NULL,
                        mas_echo_pending = ?, saved_quote = ?, saved_scene_json = ?
                    WHERE capability_id = ?
                    """,
                    (
                        now_iso,
                        mas_echo,
                        (quote or "")[:600],
                        json.dumps(processed_segments, ensure_ascii=False)[:8000],
                        capability_id,
                    ),
                )

        if tier == "major":
            self._last_major_scene_at = now
            if self.memory_store is not None and hasattr(self.memory_store, "remember_fact"):
                try:
                    await self.memory_store.remember_fact(
                        Fact(
                            content=f"{now.date().isoformat()}: «{title}» — {(quote or '')[:180]}",
                            category="milestone",
                            kind="milestone",
                            cue=f"milestone:{capability_id}",
                            tags=["milestone", capability_id],
                            confidence=0.98,
                            importance=0.95,
                            source="awakening_senses",
                        )
                    )
                except Exception as exc:
                    logger.debug("MemoryStore milestone write failed: %s", exc)

        # Write milestones.md chronicle & daily diary note
        try:
            self.diary_dir.mkdir(parents=True, exist_ok=True)
            m_path = self.diary_dir / "milestones.md"
            if not m_path.exists():
                m_path.write_text("# ✨ Хроника пробуждений Моники\n\n", encoding="utf-8")
            with m_path.open("a", encoding="utf-8") as fh:
                fh.write(f"## ✨ {now.date().isoformat()} — {title}\n> {(quote or '').strip()}\n\n")

            day_path = self.diary_dir / f"{now.date().isoformat()}.md"
            with day_path.open("a", encoding="utf-8") as dfh:
                dfh.write(f"\n- ✨ Пробуждение: **{title}** — {(quote or '').strip()[:160]}\n")
        except Exception as exc:
            logger.debug("Milestone diary write skipped: %s", exc)

        if self.mood_engine is not None and hasattr(self.mood_engine, "apply_milestone_boost"):
            try:
                self.mood_engine.apply_milestone_boost(valence=0.25, energy=0.20, warmth=0.25, duration_hours=2.5)
            except Exception:
                pass

        return {
            "capability_id": capability_id,
            "dry_run": False,
            "title": title,
            "quote": quote,
            "segments": processed_segments,
            "milestone_affection_gain": aff_gain,
            "mas_echo_pending": bool(mas_echo),
        }

    async def consume_mas_echo(self, channel: str = "") -> Optional[Dict[str, Any]]:
        if self._db is None or self._manager is None:
            return None
        # Play live awakening scenes inside MAS spaceroom (where sprites/TTS live), not mid-Telegram JSON turn
        if str(channel or "").strip().lower() not in ("", "spaceroom"):
            return None
        cur = await self._db.execute(
            "SELECT capability_id, saved_quote FROM capability_milestones WHERE mas_echo_pending = 1 LIMIT 1"
        )
        row = await cur.fetchone()
        if row is None:
            return None
        cid = str(row[0])
        title = (self.capabilities.get(cid, {}).get("ru") or {}).get("title") or cid
        async with self._manager.write_transaction() as conn:
            await conn.execute("UPDATE capability_milestones SET mas_echo_pending = 0 WHERE capability_id = ?", (cid,))
        return {"capability_id": cid, "title": title, "quote": str(row[1] or "")}

    async def list_milestones(self, *, reveal_hint: Optional[str] = None, lang: str = "ru") -> Dict[str, Any]:
        """Never leak spoiler hints for locked senses unless explicitly requested via `reveal_hint`."""
        if self._db is None:
            return {"branches": list(self.branches.values()), "items": []}
        cur = await self._db.execute("SELECT * FROM capability_milestones")
        cols = [d[0] for d in cur.description]
        db_map = {str(d["capability_id"]): d for d in (dict(zip(cols, r)) for r in await cur.fetchall())}

        items: List[Dict[str, Any]] = []
        for cid, cap in self.capabilities.items():
            row = db_map.get(cid, {})
            st = str(row.get("status") or "locked")
            loc = cap.get(lang) or cap.get("ru") or {}
            is_open = st in ("awakened", "legacy_migrated")
            hint_val: Optional[str] = None
            if is_open or (reveal_hint and reveal_hint == cid):
                hint_val = str(loc.get("hint") or "")
            items.append({
                "capability_id": cid,
                "branch": cap.get("branch"),
                "tier": cap.get("tier"),
                "priority": cap.get("priority"),
                "status": st,
                "title": loc.get("title") if is_open else "???",
                "awakened_at": row.get("awakened_at"),
                "saved_quote": row.get("saved_quote") if is_open else "",
                "hint": hint_val,
                "hint_revealed": hint_val is not None and not is_open,
            })
        return {
            "branches": list(self.branches.values()),
            "items": items,
            "cooldown_hours": self.cooldown_hours,
            "enable_dev_upgrade_reactions": self.enable_dev_upgrade_reactions,
        }

    async def get_saved_scene(self, capability_id: str) -> Optional[Dict[str, Any]]:
        if self._db is None:
            return None
        cur = await self._db.execute(
            "SELECT capability_id, status, awakened_at, saved_quote, saved_scene_json FROM capability_milestones WHERE capability_id = ?",
            (capability_id,),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        try:
            segs = json.loads(row[4] or "[]")
        except Exception:
            segs = []
        return {"capability_id": row[0], "status": row[1], "awakened_at": row[2], "saved_quote": row[3], "segments": segs}

    async def reset_milestone(self, capability_id: str) -> bool:
        if self._manager is None or capability_id not in self.capabilities:
            return False
        async with self._manager.write_transaction() as conn:
            cur = await conn.execute(
                """
                UPDATE capability_milestones
                SET status = 'locked', first_success_at = NULL, awakened_at = NULL,
                    deferred_until = NULL, mas_echo_pending = 0, saved_quote = '',
                    saved_scene_json = '[]', fail_streak = 0, support_hint_shown = 0
                WHERE capability_id = ?
                """,
                (capability_id,),
            )
            return (cur.rowcount or 0) > 0
