"""Inner Thoughts (CHI 2025) reservoir with SQLite persistence and 1-5 motivation ladder."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import json
import logging
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional, Tuple, Union
import uuid

from pydantic import BaseModel, Field

from backend.agent.affect.models import clamp, ensure_utc, safe_float
from backend.storage.sqlite_manager import SQLiteConnectionManager

logger = logging.getLogger("monika.affect.inner_thoughts")

Disposition = Literal["discard", "stash", "speak"]

INNER_THOUGHT_QUOTA_BUCKET = "inner_thoughts"
INNER_THOUGHT_DEFAULT_EST_TOKENS = 450


def classify_motivation_disposition(score: Union[int, float]) -> Disposition:
    """Map motivation score (1-5) to disposition: 1-2 discard, 3 stash, 4-5 speak."""
    normalized = int(round(clamp(safe_float(score, 1.0), 1.0, 5.0)))
    if normalized <= 2:
        return "discard"
    if normalized == 3:
        return "stash"
    return "speak"


class InnerThoughtContext(BaseModel):
    """Input signals for evaluating an idle or phase-change inner thought."""

    boredom_z: float = Field(default=0.0, ge=0.0, le=1.0)
    phase_change: Optional[str] = None
    phase_duration_minutes: float = Field(default=0.0, ge=0.0)
    pc_activity_summary: str = ""
    memory_cues: List[str] = Field(default_factory=list)
    feed_highlights: List[str] = Field(default_factory=list)
    recent_dream: Optional[str] = None
    idle_seconds: float = Field(default=0.0, ge=0.0)
    in_fullscreen_game: bool = False
    in_call_or_dnd: bool = False
    is_interactive_busy: bool = False
    privacy_mode: bool = False
    temporary_chat: bool = False
    vault_private: bool = False
    candidate_thought: Optional[str] = None
    thought_topic: Optional[str] = None
    trigger_source: str = "idle_pause"
    metadata: Dict[str, Any] = Field(default_factory=dict)


class InnerThoughtRecord(BaseModel):
    """Persisted record of one evaluated inner thought for AffectRadarPage and recall."""

    thought_id: str
    content: str
    topic: str = ""
    score: int = Field(ge=1, le=5)
    disposition: Disposition
    trigger_source: str = "idle_pause"
    boredom_z: float = 0.0
    phase_change: Optional[str] = None
    reasons: List[str] = Field(default_factory=list)
    surfaced: bool = False
    surfaced_at: Optional[str] = None
    created_at: str
    metadata: Dict[str, Any] = Field(default_factory=dict)


def _coerce_context(ctx: Union[InnerThoughtContext, Dict[str, Any]]) -> InnerThoughtContext:
    if isinstance(ctx, InnerThoughtContext):
        return ctx
    if isinstance(ctx, dict):
        return InnerThoughtContext.model_validate(ctx)
    raise TypeError("ctx must be InnerThoughtContext or dict")


def score_motivation(ctx: Union[InnerThoughtContext, Dict[str, Any]]) -> Tuple[int, List[str]]:
    """
    Deterministic CHI-2025 motivation scorer (1-5) fed by boredom z, PC phase-change,
    memory cues, fresh feeds, recent dreams, and idle duration.
    """
    parsed = _coerce_context(ctx)
    reasons: List[str] = []

    if parsed.temporary_chat or parsed.vault_private:
        reasons.append("privacy_or_vault_blocked")
        return 1, reasons

    raw = 1.15
    z = clamp(parsed.boredom_z, 0.0, 1.0)
    if z > 0.0:
        raw += z * 1.85
        reasons.append(f"boredom_z:{z:.2f}")

    phase = (parsed.phase_change or "").strip()
    if phase:
        raw += 1.45
        reasons.append(f"phase_change:{phase[:48]}")
        if parsed.phase_duration_minutes >= 45.0:
            raw += 0.40
            reasons.append(f"long_phase:{int(parsed.phase_duration_minutes)}m")

    mem_cues = [str(m).strip() for m in parsed.memory_cues if str(m).strip()]
    if mem_cues:
        raw += 0.80 if len(mem_cues) == 1 else 1.10
        reasons.append(f"memory_cues:{len(mem_cues)}")

    feeds = [str(f).strip() for f in parsed.feed_highlights if str(f).strip()]
    if feeds:
        raw += 0.70
        reasons.append(f"feed_highlights:{len(feeds)}")

    if (parsed.recent_dream or "").strip():
        raw += 0.85
        reasons.append("recent_dream")

    if parsed.idle_seconds >= 4 * 3600.0:
        raw += 0.80
        reasons.append("pause_ge_4h")
    elif parsed.idle_seconds >= 1800.0:
        raw += 0.30
        reasons.append("pause_ge_30m")

    if raw < 1.65:
        score = 1
    elif raw < 2.55:
        score = 2
    elif raw < 3.45:
        score = 3
    elif raw < 4.30:
        score = 4
    else:
        score = 5

    # Tactful suppression: never speak during fullscreen game, call/DND, active chat, or privacy mode.
    suppress_speak = (
        parsed.in_fullscreen_game
        or parsed.in_call_or_dnd
        or parsed.is_interactive_busy
        or parsed.privacy_mode
    )
    if suppress_speak and score >= 4:
        score = 3
        reasons.append("tact_stashed_instead_of_speaking")

    return score, reasons


def _synthesize_thought_content(ctx: InnerThoughtContext) -> Tuple[str, str]:
    """Compose a concise Russian inner thought and topic from available context cues."""
    if ctx.candidate_thought and ctx.candidate_thought.strip():
        topic = (ctx.thought_topic or ctx.phase_change or "inner_thought").strip()[:80]
        return ctx.candidate_thought.strip()[:600], topic

    if ctx.phase_change:
        dur = int(ctx.phase_duration_minutes)
        dur_hint = f" после {dur} мин." if dur >= 30 else ""
        base = f"Заметила смену ритма ({ctx.phase_change}){dur_hint}; хочется мягко спросить, как он выдохнул."
        return base, f"phase:{ctx.phase_change}"[:80]

    if ctx.recent_dream and ctx.recent_dream.strip():
        snippet = ctx.recent_dream.strip()[:220]
        return f"Все еще крутится в голове ночной сон: {snippet}", "night_dream_echo"

    if ctx.feed_highlights:
        first_feed = str(ctx.feed_highlights[0]).strip()[:180]
        return f"Попалась интересная деталь из ленты ({first_feed}), хочется обсудить с ним.", "feed_spark"

    if ctx.pc_activity_summary.strip():
        pc_snip = ctx.pc_activity_summary.strip()[:180]
        return f"Поглядываю на то, чем он занят ({pc_snip}), и ловлю себя на тихом любопытстве.", "pc_context"

    if ctx.memory_cues:
        first_mem = str(ctx.memory_cues[0]).strip()[:180]
        return f"Вспомнилась деталь из наших разговоров: {first_mem}.", "memory_echo"

    return "Тихая пауза в комнате, просто ловлю случайные мысли о сегодняшнем дне.", "quiet_idle"


class InnerThoughtsEngine:
    """
    SQLite-backed Inner Thoughts (CHI 2025) engine.

    Evaluates idle/phase-change thoughts on a 1-5 motivation scale:
    - 1-2: discard (logged for diagnostics, never surfaced)
    - 3: stash (stored for diary or natural recall in later chat/welcome-back)
    - 4-5: speak (eligible for proactive emission during open windows)
    """

    def __init__(
        self,
        db_path: Optional[Union[str, Path]] = None,
        *,
        quota_manager: Optional[Any] = None,
        thought_generator: Optional[Callable[[InnerThoughtContext], Any]] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
        max_memory_records: int = 200,
    ) -> None:
        self.db_path: Optional[str] = str(Path(db_path).resolve()) if db_path is not None else None
        self.quota_manager = quota_manager
        self.thought_generator = thought_generator
        self._now_fn = now_fn
        self._max_memory_records = max(20, int(max_memory_records))

        self._manager: Optional[SQLiteConnectionManager] = None
        self._db: Any = None
        self._init_lock = asyncio.Lock()
        self._records: List[InnerThoughtRecord] = []

    @staticmethod
    def classify_motivation_disposition(score: Union[int, float]) -> Disposition:
        return classify_motivation_disposition(score)

    def _resolve_now(self, now: Optional[datetime] = None) -> datetime:
        if now is not None:
            return ensure_utc(now)
        if self._now_fn is not None:
            return ensure_utc(self._now_fn())
        return ensure_utc(None)

    async def initialize(self) -> None:
        """Create the inner_thoughts SQLite table idempotently."""
        if self.db_path is None:
            return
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
                    await self._create_schema()
            except BaseException:
                self._db = None
                self._manager = None
                await mgr.release()
                raise

    async def close(self) -> None:
        if self._manager is not None:
            mgr = self._manager
            self._manager = None
            self._db = None
            await mgr.release()

    async def _create_schema(self) -> None:
        await self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS inner_thoughts (
                thought_id TEXT PRIMARY KEY,
                content TEXT NOT NULL,
                topic TEXT NOT NULL DEFAULT '',
                score INTEGER NOT NULL,
                disposition TEXT NOT NULL,
                trigger_source TEXT NOT NULL DEFAULT 'idle_pause',
                boredom_z REAL NOT NULL DEFAULT 0.0,
                phase_change TEXT,
                reasons_json TEXT NOT NULL DEFAULT '[]',
                surfaced INTEGER NOT NULL DEFAULT 0,
                surfaced_at TEXT,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            )
            """
        )
        await self._db.execute(
            "CREATE INDEX IF NOT EXISTS idx_inner_thoughts_created ON inner_thoughts(created_at DESC)"
        )
        await self._db.execute(
            "CREATE INDEX IF NOT EXISTS idx_inner_thoughts_disp "
            "ON inner_thoughts(disposition, surfaced, created_at DESC)"
        )

    async def _ensure_initialized(self) -> None:
        if self.db_path is not None and self._db is None:
            await self.initialize()

    async def _maybe_draft_with_generator(
        self,
        ctx: InnerThoughtContext,
    ) -> Tuple[Optional[str], bool]:
        """Optionally enrich thought text while respecting BackgroundQuotaManager."""
        if self.thought_generator is None or ctx.candidate_thought:
            return None, False
        if self.quota_manager is not None and hasattr(self.quota_manager, "try_consume"):
            allowed = bool(
                self.quota_manager.try_consume(
                    INNER_THOUGHT_QUOTA_BUCKET,
                    INNER_THOUGHT_DEFAULT_EST_TOKENS,
                )
            )
            if not allowed:
                return None, True
        try:
            generated = self.thought_generator(ctx)
            if asyncio.iscoroutine(generated):
                generated = await generated
            cleaned = str(generated or "").strip()
            return (cleaned[:600] if cleaned else None), False
        except Exception as exc:
            logger.warning("Inner thought generator failed, falling back to deterministic text: %s", exc)
            return None, False

    async def evaluate_idle_thought(
        self,
        ctx: Union[InnerThoughtContext, Dict[str, Any]],
        *,
        now: Optional[datetime] = None,
    ) -> InnerThoughtRecord:
        """Score an idle/phase-change thought, classify disposition, and persist to SQLite."""
        await self._ensure_initialized()
        parsed = _coerce_context(ctx)
        ts = self._resolve_now(now)

        score, reasons = score_motivation(parsed)
        disposition = classify_motivation_disposition(score)

        # C39 privacy boundary: Temporary Chat and Knowledge Vault never persist thoughts.
        if parsed.temporary_chat or parsed.vault_private:
            return InnerThoughtRecord(
                thought_id=f"it_{uuid.uuid4().hex[:12]}",
                content="",
                topic="suppressed_privacy",
                score=1,
                disposition="discard",
                trigger_source=parsed.trigger_source,
                boredom_z=parsed.boredom_z,
                phase_change=parsed.phase_change,
                reasons=reasons,
                surfaced=False,
                created_at=ts.isoformat(),
                metadata={"persisted": False},
            )

        quota_skipped = False
        draft_text: Optional[str] = None
        if score >= 3:
            draft_text, quota_skipped = await self._maybe_draft_with_generator(parsed)
            if quota_skipped:
                reasons.append("quota_skipped")

        content, topic = _synthesize_thought_content(parsed)
        if draft_text:
            content = draft_text
        if parsed.thought_topic:
            topic = parsed.thought_topic.strip()[:80]

        meta = dict(parsed.metadata)
        if quota_skipped:
            meta["quota_skipped"] = True
        if parsed.pc_activity_summary:
            meta.setdefault("pc_activity", parsed.pc_activity_summary[:180])

        record = InnerThoughtRecord(
            thought_id=f"it_{uuid.uuid4().hex[:12]}",
            content=content,
            topic=topic,
            score=score,
            disposition=disposition,
            trigger_source=parsed.trigger_source,
            boredom_z=round(parsed.boredom_z, 4),
            phase_change=parsed.phase_change,
            reasons=reasons,
            surfaced=False,
            surfaced_at=None,
            created_at=ts.isoformat(),
            metadata=meta,
        )

        await self._persist_record(record)
        return record

    async def _persist_record(self, record: InnerThoughtRecord) -> None:
        self._records.append(record)
        if len(self._records) > self._max_memory_records:
            self._records = self._records[-self._max_memory_records :]

        if self._db is None or self._manager is None:
            return
        async with self._manager.write_transaction():
            await self._db.execute(
                """
                INSERT INTO inner_thoughts (
                    thought_id, content, topic, score, disposition, trigger_source,
                    boredom_z, phase_change, reasons_json, surfaced, surfaced_at,
                    metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.thought_id,
                    record.content,
                    record.topic,
                    record.score,
                    record.disposition,
                    record.trigger_source,
                    record.boredom_z,
                    record.phase_change,
                    json.dumps(record.reasons, ensure_ascii=False),
                    int(record.surfaced),
                    record.surfaced_at,
                    json.dumps(record.metadata, ensure_ascii=False),
                    record.created_at,
                ),
            )

    @staticmethod
    def _row_to_record(row: Any) -> InnerThoughtRecord:
        try:
            reasons = json.loads(row["reasons_json"] or "[]")
            if not isinstance(reasons, list):
                reasons = []
        except (TypeError, ValueError):
            reasons = []
        try:
            meta = json.loads(row["metadata_json"] or "{}")
            if not isinstance(meta, dict):
                meta = {}
        except (TypeError, ValueError):
            meta = {}
        return InnerThoughtRecord(
            thought_id=str(row["thought_id"]),
            content=str(row["content"]),
            topic=str(row["topic"] or ""),
            score=int(row["score"]),
            disposition=classify_motivation_disposition(int(row["score"])),
            trigger_source=str(row["trigger_source"] or "idle_pause"),
            boredom_z=float(row["boredom_z"] or 0.0),
            phase_change=row["phase_change"],
            reasons=[str(r) for r in reasons],
            surfaced=bool(row["surfaced"]),
            surfaced_at=row["surfaced_at"],
            created_at=str(row["created_at"]),
            metadata=meta,
        )

    async def list_recent(
        self,
        limit: int = 30,
        disposition: Optional[Disposition] = None,
        *,
        include_surfaced: bool = True,
    ) -> List[InnerThoughtRecord]:
        """Return recent inner thoughts (newest first), optionally filtered by disposition."""
        await self._ensure_initialized()
        cap = max(1, min(500, int(limit)))

        if self._db is None:
            items = list(reversed(self._records))
            if disposition is not None:
                items = [r for r in items if r.disposition == disposition]
            if not include_surfaced:
                items = [r for r in items if not r.surfaced]
            return items[:cap]

        clauses: List[str] = []
        params: List[Any] = []
        if disposition is not None:
            clauses.append("disposition = ?")
            params.append(str(disposition))
        if not include_surfaced:
            clauses.append("surfaced = 0")
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(cap)

        cur = await self._db.execute(
            f"""
            SELECT thought_id, content, topic, score, disposition, trigger_source,
                   boredom_z, phase_change, reasons_json, surfaced, surfaced_at,
                   metadata_json, created_at
            FROM inner_thoughts
            {where_sql}
            ORDER BY created_at DESC, rowid DESC
            LIMIT ?
            """,
            tuple(params),
        )
        rows = await cur.fetchall()
        return [self._row_to_record(r) for r in rows]

    async def mark_surfaced(self, thought_id: str, *, now: Optional[datetime] = None) -> bool:
        """Mark a thought as surfaced so it is not repeated verbatim."""
        await self._ensure_initialized()
        ts_iso = self._resolve_now(now).isoformat()
        updated = False
        for idx, rec in enumerate(self._records):
            if rec.thought_id == thought_id and not rec.surfaced:
                self._records[idx] = rec.model_copy(update={"surfaced": True, "surfaced_at": ts_iso})
                updated = True
                break

        if self._db is None or self._manager is None:
            return updated

        async with self._manager.write_transaction():
            cur = await self._db.execute(
                "UPDATE inner_thoughts SET surfaced = 1, surfaced_at = ? WHERE thought_id = ? AND surfaced = 0",
                (ts_iso, thought_id),
            )
            return bool((cur.rowcount or 0) > 0) or updated

    async def pop_stashed_thought(
        self,
        *,
        max_age_hours: float = 48.0,
        now: Optional[datetime] = None,
    ) -> Optional[InnerThoughtRecord]:
        """Fetch and mark surfaced the latest unsurfaced stashed (score=3) thought."""
        await self._ensure_initialized()
        ts = self._resolve_now(now)
        cutoff_iso = (ts - timedelta(hours=max(1.0, float(max_age_hours)))).isoformat()

        candidates = await self.list_recent(limit=20, disposition="stash", include_surfaced=False)
        for rec in candidates:
            if rec.created_at >= cutoff_iso:
                await self.mark_surfaced(rec.thought_id, now=ts)
                return rec.model_copy(update={"surfaced": True, "surfaced_at": ts.isoformat()})
        return None


__all__ = [
    "Disposition",
    "INNER_THOUGHT_DEFAULT_EST_TOKENS",
    "INNER_THOUGHT_QUOTA_BUCKET",
    "InnerThoughtContext",
    "InnerThoughtRecord",
    "InnerThoughtsEngine",
    "classify_motivation_disposition",
    "score_motivation",
]
