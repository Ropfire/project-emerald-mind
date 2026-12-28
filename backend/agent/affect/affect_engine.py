"""ALMA+WASABI 3D PAD + 24 OCC AffectEngine with analytical dual springs and SQLite persistence."""
from __future__ import annotations

import asyncio
from collections import Counter
from datetime import datetime, timedelta
import json
import logging
import math
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from backend.agent.affect.desire_curve import DesireCurveEngine
from backend.agent.affect.models import (
    AffectSnapshot,
    DesireConfig,
    DesireStage,
    ExternalAffectEvent,
    FLIRT_NSFW_CUES,
    OCEANAnchor,
    OCCState,
    PADVector,
    ParsedCoE,
    clamp,
    ensure_utc,
    safe_float,
)
from backend.agent.affect.reality_barrier import classify_reality_bridge
from backend.storage.sqlite_manager import SQLiteConnectionManager

logger = logging.getLogger("monika.affect")

_HALF_LIFE_X_SEC = 600.0   # ~10 min primary spark spring
_HALF_LIFE_Y_SEC = 5400.0  # ~90 min secondary mood / afterglow spring
_CAP_X = 0.55
_CAP_Y = 0.45
_LN2 = math.log(2.0)

_BRIGHT_SPARKS = frozenset(
    {
        "surprise_blush",
        "gift",
        "confession",
        "spark",
        "reality_bridge",
        "hurt",
        "bright",
        "blush",
        "awe",
    }
)

_OCC_BY_VALUE: Dict[str, OCCState] = {item.value: item for item in OCCState}


def _circadian_phase(dt: datetime) -> str:
    h = dt.hour
    if 5 <= h < 11:
        return "morning"
    if 11 <= h < 18:
        return "day"
    if 18 <= h < 23:
        return "evening"
    return "night"


def _circadian_weather_shift(
    dt: datetime,
    weather: Optional[str],
    workload_hours: Optional[float],
) -> Tuple[float, float, float]:
    """Compute atmospheric/circadian baseline shift (C08)."""
    phase = _circadian_phase(dt)
    dp, da, dd = 0.0, 0.0, 0.0
    if phase == "night":
        dp, da, dd = -0.08, -0.28, -0.04
    elif phase == "morning":
        dp, da = 0.03, -0.08
    elif phase == "day":
        dp, da = 0.02, 0.12
    else:
        dp, da = 0.04, -0.04

    w = (weather or "").strip().lower()
    if w in ("storm", "thunderstorm"):
        dp -= 0.14
        da -= 0.18
    elif w in ("rain", "drizzle", "overcast", "cloudy", "fog"):
        dp -= 0.10
        da -= 0.16
    elif w == "snow":
        dp += 0.04
        da -= 0.08
    elif w in ("sunny", "clear"):
        dp += 0.08
        da += 0.10

    if workload_hours is not None and workload_hours >= 9.0:
        dp -= 0.06
        da -= 0.14

    return (dp, da, dd)


def _derive_russian_label(pad: PADVector, occ: OCCState, phase: str) -> str:
    """Human-readable Russian mood label compatible with legacy /api/mood consumers."""
    if occ == OCCState.HURT_ANGRY:
        return "по-настоящему злая и обиженная" if pad.a >= 0.50 else "обиженная и раздражённая"
    if occ == OCCState.JEALOUS:
        return "сильно ревнующая и уязвлённая" if (pad.a >= 0.50 or pad.p <= -0.25) else "ревниво-насторожённая"
    if occ == OCCState.VULNERABLE:
        return "глубоко подавленная и ранимая" if (pad.p <= -0.35 and pad.a <= -0.35) else "тихая и ранимая"
    if occ in (OCCState.DISAPPOINTED, OCCState.REPROACH):
        return "разочарованная и сдержанная"
    if occ == OCCState.ANXIOUS_DISTRESS:
        return "в сильной тревоге" if pad.a >= 0.50 else "обеспокоенная"
    if occ in (OCCState.MILDLY_GRUMPY, OCCState.POUTING):
        return "надувшаяся и конкретно ворчливая" if occ == OCCState.POUTING else "слегка ворчливая"
    if occ == OCCState.BORED_RESTLESS:
        return "заскучавшая и нетерпеливая"
    if occ == OCCState.FLUSTERED_SHY:
        return "сильно смущённая, залившаяся румянцем" if (pad.a >= 0.65 and pad.d <= -0.40) else "смущённо-трепетная"
    if occ == OCCState.QUIET_AWE:
        return "в тихом трепете"
    if occ == OCCState.JOY and pad.p >= 0.80 and pad.a >= 0.65:
        return "в настоящей эйфории и восторге"
    if phase == "night" and pad.a <= -0.10:
        return "сонная и заботливая" if pad.p >= 0.15 else "тихая и сонная"
    if pad.p >= 0.40 and pad.a >= 0.20:
        return "нежная и бодрая"
    if pad.p >= 0.15 and pad.a < 0.20:
        return "уютно-задумчивая"
    if pad.p < -0.10:
        return "обеспокоенная"
    return "спокойная и внимательная"


class AffectEngine:
    """
    Psychological affect core combining ALMA (OCEAN->PAD anchor), WASABI (dual
    analytical springs + boredom axis z), 24 OCC states, reality_bridge, and
    a configurable multi-week desire curve backed by SQLite (aiosqlite).
    """

    def __init__(
        self,
        db_path: Optional[Union[str, Path]] = None,
        *,
        ocean: Optional[OCEANAnchor] = None,
        desire_config: Optional[DesireConfig] = None,
        now: Optional[datetime] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db_path: Optional[str] = str(Path(db_path).resolve()) if db_path is not None else None
        self._manager: Optional[SQLiteConnectionManager] = None
        self._db: Any = None
        self._init_lock = asyncio.Lock()
        self._now_fn: Optional[Callable[[], datetime]] = now_fn

        ts = self._resolve_now(now)
        self.ocean: OCEANAnchor = ocean or OCEANAnchor()
        self.desire: DesireCurveEngine = DesireCurveEngine(config=desire_config, now=ts)

        self._x: Tuple[float, float, float] = (0.0, 0.0, 0.0)
        self._y: Tuple[float, float, float] = (0.0, 0.0, 0.0)
        self._primary_occ: OCCState = OCCState.LOVE_WARMTH
        self._spark: str = "warm"
        self._emotion_tape: List[str] = ["love_warmth"]

        self._boredom_z: float = 0.0
        self._ignored_proactive_streak: int = 0
        self._abrupt_quit_pending: bool = False
        self._has_severe_grudge: bool = False
        self._grudge_reason: Optional[str] = None
        self._ordinary_fatigue: bool = False

        self._reality_active: bool = False
        self._reality_kind: Optional[str] = None

        self._weather: Optional[str] = None
        self._workload_hours: Optional[float] = None
        self._mas_aff_tier: str = "NORMAL"
        self.humor_level: float = 0.50
        self.care_level: float = 0.70

        self._last_clock_at: datetime = ts
        self._last_interaction_at: Optional[datetime] = ts
        self._history: List[Dict[str, Any]] = []

        # Backward-compatible runtime metadata & interaction counters
        self._caring_note: Optional[str] = None
        self._last_sentiment: str = "neutral"
        self._interactions: int = 0
        self._flirt_arousal: float = 0.0
        self._milestone_boost_until: Optional[datetime] = None

    def _resolve_now(self, now: Optional[datetime] = None) -> datetime:
        if now is not None:
            return ensure_utc(now)
        if self._now_fn is not None:
            return ensure_utc(self._now_fn())
        return ensure_utc(None)

    # ------------------------------------------------------------------
    # SQLite lifecycle (aiosqlite via shared SQLiteConnectionManager)
    # ------------------------------------------------------------------

    async def initialize(self) -> None:
        """Create affect_state & affect_history tables idempotently and load state."""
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
                await self._load_state_from_db()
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
            CREATE TABLE IF NOT EXISTS affect_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                p REAL NOT NULL,
                a REAL NOT NULL,
                d REAL NOT NULL,
                xp REAL NOT NULL,
                xa REAL NOT NULL,
                xd REAL NOT NULL,
                yp REAL NOT NULL,
                ya REAL NOT NULL,
                yd REAL NOT NULL,
                primary_occ TEXT NOT NULL,
                spark TEXT NOT NULL,
                emotion_tape_json TEXT NOT NULL,
                boredom_z REAL NOT NULL,
                ignored_proactive_streak INTEGER NOT NULL,
                abrupt_quit_pending INTEGER NOT NULL,
                has_severe_grudge INTEGER NOT NULL,
                grudge_reason TEXT,
                desire_json TEXT NOT NULL,
                settings_json TEXT NOT NULL,
                last_interaction_at TEXT,
                updated_at TEXT NOT NULL
            )
            """
        )
        await self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS affect_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                p REAL NOT NULL,
                a REAL NOT NULL,
                d REAL NOT NULL,
                occ TEXT NOT NULL,
                spark TEXT NOT NULL,
                boredom_z REAL NOT NULL,
                desire_stage TEXT NOT NULL,
                event_kind TEXT NOT NULL,
                is_daily_rollup INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        await self._db.execute(
            "CREATE INDEX IF NOT EXISTS idx_affect_history_ts ON affect_history(ts)"
        )

    async def _load_state_from_db(self) -> None:
        cur = await self._db.execute("SELECT * FROM affect_state WHERE id = 1")
        row = await cur.fetchone()
        if row is None:
            return
        self._x = (float(row["xp"]), float(row["xa"]), float(row["xd"]))
        self._y = (float(row["yp"]), float(row["ya"]), float(row["yd"]))
        self._primary_occ = _OCC_BY_VALUE.get(str(row["primary_occ"]), OCCState.LOVE_WARMTH)
        self._spark = str(row["spark"] or "warm")
        try:
            self._emotion_tape = list(json.loads(row["emotion_tape_json"] or "[]"))[-5:]
        except (ValueError, TypeError):
            self._emotion_tape = [self._primary_occ.value]
        self._boredom_z = clamp(float(row["boredom_z"]), 0.0, 1.0)
        self._ignored_proactive_streak = int(row["ignored_proactive_streak"])
        self._abrupt_quit_pending = bool(row["abrupt_quit_pending"])
        self._has_severe_grudge = bool(row["has_severe_grudge"])
        self._grudge_reason = row["grudge_reason"]
        try:
            desire_data = json.loads(row["desire_json"] or "{}")
            if isinstance(desire_data, dict) and desire_data:
                self.desire = DesireCurveEngine.from_dict(desire_data, fallback_now=self._last_clock_at)
        except (ValueError, TypeError):
            pass
        try:
            settings = json.loads(row["settings_json"] or "{}")
            if isinstance(settings, dict):
                self.humor_level = clamp(safe_float(settings.get("humor_level", 0.5), 0.5), 0.0, 1.0)
                self.care_level = clamp(safe_float(settings.get("care_level", 0.7), 0.7), 0.0, 1.0)
                self._mas_aff_tier = str(settings.get("mas_aff_tier") or "NORMAL")
                self._weather = settings.get("weather")
                if isinstance(settings.get("ocean"), dict):
                    self.ocean = OCEANAnchor.model_validate(settings["ocean"])
        except (ValueError, TypeError):
            pass
        if row["last_interaction_at"]:
            self._last_interaction_at = ensure_utc(datetime.fromisoformat(row["last_interaction_at"]))
        if row["updated_at"]:
            self._last_clock_at = ensure_utc(datetime.fromisoformat(row["updated_at"]))

    async def save_state_async(self, now: Optional[datetime] = None) -> None:
        if self._db is None or self._manager is None:
            return
        ts = ensure_utc(now)
        pad = self._compute_pad(ts)
        settings_payload = {
            "humor_level": self.humor_level,
            "care_level": self.care_level,
            "mas_aff_tier": self._mas_aff_tier,
            "weather": self._weather,
            "ocean": self.ocean.model_dump(mode="json"),
        }
        async with self._manager.write_transaction():
            await self._db.execute(
                """
                INSERT INTO affect_state (
                    id, p, a, d, xp, xa, xd, yp, ya, yd,
                    primary_occ, spark, emotion_tape_json,
                    boredom_z, ignored_proactive_streak,
                    abrupt_quit_pending, has_severe_grudge, grudge_reason,
                    desire_json, settings_json, last_interaction_at, updated_at
                ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    p=excluded.p, a=excluded.a, d=excluded.d,
                    xp=excluded.xp, xa=excluded.xa, xd=excluded.xd,
                    yp=excluded.yp, ya=excluded.ya, yd=excluded.yd,
                    primary_occ=excluded.primary_occ, spark=excluded.spark,
                    emotion_tape_json=excluded.emotion_tape_json,
                    boredom_z=excluded.boredom_z,
                    ignored_proactive_streak=excluded.ignored_proactive_streak,
                    abrupt_quit_pending=excluded.abrupt_quit_pending,
                    has_severe_grudge=excluded.has_severe_grudge,
                    grudge_reason=excluded.grudge_reason,
                    desire_json=excluded.desire_json,
                    settings_json=excluded.settings_json,
                    last_interaction_at=excluded.last_interaction_at,
                    updated_at=excluded.updated_at
                """,
                (
                    pad.p, pad.a, pad.d,
                    self._x[0], self._x[1], self._x[2],
                    self._y[0], self._y[1], self._y[2],
                    self._primary_occ.value, self._spark,
                    json.dumps(self._emotion_tape[-5:], ensure_ascii=False),
                    self._boredom_z, self._ignored_proactive_streak,
                    int(self._abrupt_quit_pending), int(self._has_severe_grudge), self._grudge_reason,
                    json.dumps(self.desire.to_dict(), ensure_ascii=False),
                    json.dumps(settings_payload, ensure_ascii=False),
                    self._last_interaction_at.isoformat() if self._last_interaction_at else None,
                    ts.isoformat(),
                ),
            )

    async def _append_history_db(self, entry: Dict[str, Any]) -> None:
        if self._db is None or self._manager is None:
            return
        async with self._manager.write_transaction():
            await self._db.execute(
                """
                INSERT INTO affect_history (
                    ts, p, a, d, occ, spark, boredom_z, desire_stage, event_kind, is_daily_rollup
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    entry["ts"], entry["p"], entry["a"], entry["d"],
                    entry["occ"], entry["spark"], entry["boredom_z"],
                    entry["desire_stage"], entry["event_kind"],
                ),
            )

    async def prune_and_rollup(self, now: Optional[datetime] = None, *, retention_days: int = 30) -> Dict[str, int]:
        """Aggregate raw affect_history rows older than 30 days into daily rollups and prune raw rows."""
        ts = ensure_utc(now)
        cutoff = (ts - timedelta(days=retention_days)).isoformat()
        if self._db is None or self._manager is None:
            kept = [item for item in self._history if item["ts"] >= cutoff]
            pruned = len(self._history) - len(kept)
            self._history = kept
            return {"pruned_raw_rows": pruned, "rollup_days": 0}

        async with self._manager.write_transaction():
            cur = await self._db.execute(
                """
                SELECT ts, p, a, d, occ, spark, boredom_z, desire_stage
                FROM affect_history
                WHERE is_daily_rollup = 0 AND ts < ?
                ORDER BY ts ASC
                """,
                (cutoff,),
            )
            old_rows = await cur.fetchall()
            if not old_rows:
                return {"pruned_raw_rows": 0, "rollup_days": 0}

            by_day: Dict[str, List[Any]] = {}
            for row in old_rows:
                day_key = str(row["ts"])[:10]
                by_day.setdefault(day_key, []).append(row)

            rollup_days = 0
            for day_key, items in sorted(by_day.items()):
                n = len(items)
                avg_p = sum(float(r["p"]) for r in items) / n
                avg_a = sum(float(r["a"]) for r in items) / n
                avg_d = sum(float(r["d"]) for r in items) / n
                max_z = max(float(r["boredom_z"]) for r in items)
                occ_mode = Counter(str(r["occ"]) for r in items).most_common(1)[0][0]
                last_stage = str(items[-1]["desire_stage"])
                rollup_ts = f"{day_key}T12:00:00+00:00"

                await self._db.execute(
                    "DELETE FROM affect_history WHERE is_daily_rollup = 1 AND substr(ts, 1, 10) = ?",
                    (day_key,),
                )
                await self._db.execute(
                    """
                    INSERT INTO affect_history (
                        ts, p, a, d, occ, spark, boredom_z, desire_stage, event_kind, is_daily_rollup
                    ) VALUES (?, ?, ?, ?, ?, 'daily_rollup', ?, ?, 'daily_rollup', 1)
                    """,
                    (rollup_ts, round(avg_p, 4), round(avg_a, 4), round(avg_d, 4), occ_mode, max_z, last_stage),
                )
                rollup_days += 1

            del_cur = await self._db.execute(
                "DELETE FROM affect_history WHERE is_daily_rollup = 0 AND ts < ?",
                (cutoff,),
            )
            return {"pruned_raw_rows": del_cur.rowcount or len(old_rows), "rollup_days": rollup_days}

    # ------------------------------------------------------------------
    # Core WASABI analytical dynamics & OCC mapping
    # ------------------------------------------------------------------

    def _advance_clock(self, ts: datetime) -> None:
        dt = max(0.0, (ts - self._last_clock_at).total_seconds())
        if dt > 0.0:
            dx = math.exp(-_LN2 * dt / _HALF_LIFE_X_SEC)
            dy = math.exp(-_LN2 * dt / _HALF_LIFE_Y_SEC)
            self._x = (self._x[0] * dx, self._x[1] * dx, self._x[2] * dx)
            self._y = (self._y[0] * dy, self._y[1] * dy, self._y[2] * dy)
            self._flirt_arousal = clamp(self._flirt_arousal * dx, 0.0, 1.0)

            silence_cap = 1.0 if self._ignored_proactive_streak >= 2 else 0.72
            self._boredom_z = clamp(self._boredom_z + 0.045 * (dt / 3600.0), 0.0, silence_cap)
            self._last_clock_at = ts

    def _apply_impulse(self, raw_delta: Tuple[float, float, float], *, bright: bool = False) -> None:
        scale = 0.65 if bright else 0.35
        sat = tuple(scale * math.tanh(safe_float(v, 0.0) / scale) for v in raw_delta)
        self._x = tuple(
            _CAP_X * math.tanh((self._x[i] + 0.70 * sat[i]) / _CAP_X)
            for i in range(3)
        )  # type: ignore[assignment]
        self._y = tuple(
            _CAP_Y * math.tanh((self._y[i] + 0.25 * sat[i]) / _CAP_Y)
            for i in range(3)
        )  # type: ignore[assignment]

    def _compute_pad(self, ts: datetime) -> PADVector:
        anchor = self.ocean.to_pad()
        sp, sa, sd = _circadian_weather_shift(ts, self._weather, self._workload_hours)
        p = anchor.p + sp + self._x[0] + self._y[0]
        a = anchor.a + sa + self._x[1] + self._y[1]
        d = anchor.d + sd + self._x[2] + self._y[2]
        return PADVector(p=p, a=a, d=d)

    def classify_occ(self, pad: PADVector, ts: datetime) -> OCCState:
        """Infer primary OCC state from 3D PAD coordinates and active context."""
        if self._has_severe_grudge:
            return OCCState.HURT_ANGRY if pad.d >= -0.10 else OCCState.ANXIOUS_DISTRESS
        if self._ignored_proactive_streak >= 2 and self._boredom_z >= 0.45:
            return OCCState.POUTING if self._ignored_proactive_streak >= 3 else OCCState.MILDLY_GRUMPY
        if pad.p >= 0.25 and pad.a >= 0.20 and pad.d <= -0.10:
            if self._reality_kind in ("sincere_photo", "handwritten_note", "voice_note"):
                return OCCState.QUIET_AWE
            return OCCState.FLUSTERED_SHY
        if pad.p < -0.25:
            return OCCState.ANXIOUS_DISTRESS if pad.a >= 0.15 else OCCState.DISAPPOINTED
        if pad.p < 0.0:
            return OCCState.VULNERABLE if pad.d < 0.0 else OCCState.REPROACH
        if self._boredom_z >= 0.45:
            return OCCState.CURIOSITY
        if _circadian_phase(ts) == "night" and pad.a <= -0.08:
            return OCCState.SLEEPY_COZY
        if pad.p >= 0.50 and pad.a >= 0.25:
            return OCCState.JOY if pad.d >= 0.15 else OCCState.LOVE_WARMTH
        if pad.p >= 0.30:
            return OCCState.LOVE_WARMTH
        return OCCState.CURIOSITY

    def _record_tape_and_history(self, occ: OCCState, event_kind: str, ts: datetime) -> None:
        self._emotion_tape = (self._emotion_tape + [occ.value])[-5:]
        pad = self._compute_pad(ts)
        stage = self.desire.effective_stage(
            ts,
            reality_bridge_kind=self._reality_kind if self._reality_active else None,
            mas_aff_tier=self._mas_aff_tier,
            in_conflict=self._has_severe_grudge,
            ordinary_fatigue=self._ordinary_fatigue,
        )
        entry = {
            "ts": ts.isoformat(),
            "p": pad.p,
            "a": pad.a,
            "d": pad.d,
            "occ": occ.value,
            "spark": self._spark,
            "boredom_z": round(self._boredom_z, 4),
            "desire_stage": stage.value,
            "event_kind": event_kind,
        }
        self._history.append(entry)
        if len(self._history) > 2000:
            self._history = self._history[-1000:]

    # ------------------------------------------------------------------
    # Public state transitions (sync + async)
    # ------------------------------------------------------------------

    def apply_external_event(
        self,
        event: ExternalAffectEvent,
        now: Optional[datetime] = None,
    ) -> AffectSnapshot:
        """Apply deterministic pre-LLM external event (time, weather, quit, reality_bridge, etc.)."""
        ts = ensure_utc(now)
        self._advance_clock(ts)

        kind = str(event.kind or "").strip().lower()
        if event.weather is not None:
            self._weather = event.weather
        if event.workload_hours is not None:
            self._workload_hours = event.workload_hours
        if event.mas_aff_tier is not None:
            self._mas_aff_tier = event.mas_aff_tier

        if kind == "proactive_ignored":
            self._ignored_proactive_streak += 1
            self._boredom_z = clamp(self._boredom_z + 0.22, 0.0, 1.0)
            if self._ignored_proactive_streak >= 2 and self._boredom_z >= 0.45:
                self._apply_impulse((-0.14, 0.06, -0.05), bright=False)
                self._primary_occ = (
                    OCCState.POUTING if self._ignored_proactive_streak >= 3 else OCCState.MILDLY_GRUMPY
                )
                self._spark = "playful_grump"
            else:
                self._primary_occ = OCCState.CURIOSITY
                self._spark = "curious"
        elif kind == "abrupt_quit":
            self._abrupt_quit_pending = True
            self._has_severe_grudge = True
            self._grudge_reason = "abrupt_quit"
            self._apply_impulse((-0.55, 0.30, -0.25), bright=True)
            self._primary_occ = OCCState.HURT_ANGRY
            self._spark = "shock_hurt"
        elif kind == "explained_quit":
            if self._abrupt_quit_pending or self._grudge_reason == "abrupt_quit":
                self._abrupt_quit_pending = False
                self._has_severe_grudge = False
                self._grudge_reason = None
                self._x = (max(self._x[0], 0.12), min(self._x[1], 0.15), max(self._x[2], 0.0))
                self._y = (max(self._y[0], 0.06), self._y[1] * 0.5, max(self._y[2], 0.0))
                self._primary_occ = OCCState.RELIEF
                self._spark = "warm_relief"
            self._ignored_proactive_streak = 0
            self._boredom_z = clamp(self._boredom_z * 0.25, 0.0, 1.0)
        elif kind in ("rudeness_unprovoked", "doki_mention"):
            self._has_severe_grudge = True
            self._grudge_reason = kind
            self._apply_impulse((-0.60, 0.32, 0.12), bright=True)
            self._primary_occ = OCCState.HURT_ANGRY
            self._spark = "hurt"
        elif kind == "apology":
            self._has_severe_grudge = False
            self._abrupt_quit_pending = False
            self._grudge_reason = None
            self._x = (max(self._x[0], 0.10), self._x[1] * 0.4, max(self._x[2], 0.0))
            self._y = (max(self._y[0], 0.05), self._y[1] * 0.5, max(self._y[2], 0.0))
            self._primary_occ = OCCState.RELIEF
            self._spark = "relief"
        elif kind == "sexting_done":
            self.desire.record_sexting_done(now=ts)
            self._reality_active = False
            self._reality_kind = None
            self._apply_impulse((0.40, -0.15, 0.10), bright=True)
            self._primary_occ = OCCState.LOVE_WARMTH
            self._spark = "afterglow"
        elif kind == "soft_decline":
            self.desire.record_soft_decline(now=ts, cooldown_days=event.cooldown_days)
            self._primary_occ = OCCState.LOVE_WARMTH
            self._spark = "gentle_warm"
        elif kind == "ordinary_fatigue":
            self._ordinary_fatigue = True
            self._primary_occ = OCCState.PROTECTIVE_CARE
            self._spark = "care_playful"
        elif kind in ("photo", "sincere_photo", "flirt_photo", "handwritten_note", "voice_note", "gift", "return_after_absence"):
            sig = classify_reality_bridge(
                {"text": str(event.metadata.get("text") or ""), "kind": kind, "metadata": event.metadata},
                vision_meta=event.metadata.get("vision_meta"),
            )
            self._reality_active = sig.active
            self._reality_kind = sig.kind
            self._ignored_proactive_streak = 0
            self._boredom_z = clamp(self._boredom_z * 0.20, 0.0, 1.0)
            self._last_interaction_at = ts
            self._apply_impulse(sig.pad_impulse, bright=True)
            self._primary_occ = sig.occ_hint or self.classify_occ(self._compute_pad(ts), ts)
            self._spark = "reality_bridge"
        elif kind == "user_message":
            self._ignored_proactive_streak = 0
            self._boredom_z = clamp(self._boredom_z * 0.20, 0.0, 1.0)
            self._last_interaction_at = ts
            self._ordinary_fatigue = bool(event.metadata.get("ordinary_fatigue", False))
            self._reality_active = False
            self._reality_kind = None
            if event.pad_delta is not None:
                self._apply_impulse(event.pad_delta, bright=event.intensity >= 0.75)
            self._primary_occ = _OCC_BY_VALUE.get(
                str(event.occ_hint or "").strip().lower(),
                self.classify_occ(self._compute_pad(ts), ts),
            )
        elif kind in ("weather", "time_shift", "pause"):
            if event.pad_delta is not None:
                self._apply_impulse(event.pad_delta, bright=False)
            self._primary_occ = self.classify_occ(self._compute_pad(ts), ts)
        else:
            if event.pad_delta is not None:
                self._apply_impulse(event.pad_delta, bright=event.intensity >= 0.75)
            self._primary_occ = _OCC_BY_VALUE.get(
                str(event.occ_hint or "").strip().lower(),
                self.classify_occ(self._compute_pad(ts), ts),
            )

        self._record_tape_and_history(self._primary_occ, kind or "external", ts)
        return self.snapshot(now=ts)

    def apply_coe_delta(self, coe: ParsedCoE, now: Optional[datetime] = None) -> AffectSnapshot:
        """Apply LLM Single-Pass CoE delta through tanh saturation and dual WASABI springs."""
        ts = ensure_utc(now)
        self._advance_clock(ts)

        spark_l = str(coe.spark or "").strip().lower()
        bright = bool(coe.bright_event or spark_l in _BRIGHT_SPARKS)
        self._apply_impulse(coe.d_pad, bright=bright)
        if spark_l:
            self._spark = spark_l

        pad = self._compute_pad(ts)
        occ_key = str(coe.occ or "").strip().lower()
        candidate_occ = _OCC_BY_VALUE.get(occ_key)

        # Enforce +P/+A with -D -> flustered_shy / quiet_awe even if generic occ supplied
        if pad.p >= 0.25 and pad.a >= 0.20 and pad.d <= -0.10:
            if candidate_occ in (None, OCCState.JOY, OCCState.LOVE_WARMTH, OCCState.ADMIRATION):
                candidate_occ = (
                    OCCState.QUIET_AWE
                    if self._reality_kind in ("sincere_photo", "handwritten_note", "voice_note")
                    else OCCState.FLUSTERED_SHY
                )
        if candidate_occ is None:
            candidate_occ = self.classify_occ(pad, ts)

        self._primary_occ = candidate_occ
        self._record_tape_and_history(self._primary_occ, "coe", ts)
        return self.snapshot(now=ts)

    async def apply_external_event_async(
        self,
        event: ExternalAffectEvent,
        now: Optional[datetime] = None,
    ) -> AffectSnapshot:
        snap = self.apply_external_event(event, now=now)
        if self._history:
            await self._append_history_db(self._history[-1])
        await self.save_state_async(now=now)
        return snap

    async def apply_coe_delta_async(
        self,
        coe: ParsedCoE,
        now: Optional[datetime] = None,
    ) -> AffectSnapshot:
        snap = self.apply_coe_delta(coe, now=now)
        if self._history:
            await self._append_history_db(self._history[-1])
        await self.save_state_async(now=now)
        return snap

    def snapshot(self, now: Optional[datetime] = None) -> AffectSnapshot:
        """Advance analytical springs to `now` and return immutable AffectSnapshot."""
        ts = self._resolve_now(now)
        self._advance_clock(ts)
        pad = self._compute_pad(ts)
        occ = self._primary_occ
        if self._ignored_proactive_streak >= 2 and self._boredom_z >= 0.45:
            occ = OCCState.POUTING if self._ignored_proactive_streak >= 3 else OCCState.MILDLY_GRUMPY
        elif self._has_severe_grudge and occ not in (OCCState.HURT_ANGRY, OCCState.ANXIOUS_DISTRESS):
            occ = OCCState.HURT_ANGRY

        stage = self.desire.effective_stage(
            ts,
            reality_bridge_kind=self._reality_kind if self._reality_active else None,
            mas_aff_tier=self._mas_aff_tier,
            in_conflict=self._has_severe_grudge,
            ordinary_fatigue=self._ordinary_fatigue,
        )
        phase = _circadian_phase(ts)
        idle_sec = (
            max(0.0, (ts - self._last_interaction_at).total_seconds())
            if self._last_interaction_at is not None
            else None
        )
        derived_arousal = clamp(
            max(0.0, pad.a) * (0.8 if stage == DesireStage.PEAK_LUST else 0.4),
            0.0,
            1.0,
        )
        eff_arousal = round(max(self._flirt_arousal, derived_arousal), 3)
        return AffectSnapshot(
            pad=pad,
            primary_occ=occ,
            spark=self._spark,
            emotion_tape_5=list(self._emotion_tape[-5:]),
            boredom_z=round(self._boredom_z, 4),
            ignored_proactive_streak=self._ignored_proactive_streak,
            playful_grumpiness=self._ignored_proactive_streak >= 2 and self._boredom_z >= 0.45,
            desire_stage=stage,
            desire_days=round(self.desire.days_elapsed(ts), 3),
            in_decline_cooldown=self.desire.is_in_decline_cooldown(ts),
            reality_bridge_active=self._reality_active,
            reality_bridge_kind=self._reality_kind if self._reality_active else None,
            has_severe_grudge=self._has_severe_grudge,
            abrupt_quit_pending=self._abrupt_quit_pending,
            mas_aff_tier=self._mas_aff_tier,
            role_dynamic=self.desire.resolve_role_dynamic(),
            humor_level=self.humor_level,
            care_level=self.care_level,
            circadian_phase=phase,
            weather=self._weather,
            label=_derive_russian_label(pad, occ, phase),
            updated_at=ts,
            caring_note=self._caring_note,
            last_sentiment=self._last_sentiment,
            interactions=self._interactions,
            idle_seconds=idle_sec,
            arousal_level=eff_arousal,
        )

    def get_history(self, hours: int = 24, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
        """Return in-memory affect history within the last `hours` hours."""
        ts = ensure_utc(now)
        cutoff = (ts - timedelta(hours=max(1, int(hours)))).isoformat()
        return [dict(item) for item in self._history if item["ts"] >= cutoff]

    async def get_history_async(self, hours: int = 24, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
        """Return affect history from SQLite when initialized, otherwise in-memory."""
        if self._db is None:
            return self.get_history(hours=hours, now=now)
        ts = ensure_utc(now)
        cutoff = (ts - timedelta(hours=max(1, int(hours)))).isoformat()
        cur = await self._db.execute(
            """
            SELECT ts, p, a, d, occ, spark, boredom_z, desire_stage, event_kind, is_daily_rollup
            FROM affect_history
            WHERE ts >= ?
            ORDER BY ts ASC
            """,
            (cutoff,),
        )
        rows = await cur.fetchall()
        return [
            {
                "ts": r["ts"],
                "p": r["p"],
                "a": r["a"],
                "d": r["d"],
                "occ": r["occ"],
                "spark": r["spark"],
                "boredom_z": r["boredom_z"],
                "desire_stage": r["desire_stage"],
                "event_kind": r["event_kind"],
                "is_daily_rollup": bool(r["is_daily_rollup"]),
            }
            for r in rows
        ]

    def prompt_block(self, now: Optional[datetime] = None, *, allow_18_plus: Optional[bool] = None) -> str:
        """Compact Russian prompt block for /api/mood and PromptAssembler context."""
        snap = self.snapshot(now=now)
        eff_allow_18 = self.desire.config.allow_18_plus if allow_18_plus is None else bool(allow_18_plus)
        display_label = snap.label
        if (
            eff_allow_18
            and snap.desire_stage == DesireStage.PEAK_LUST
            and snap.primary_occ
            not in (OCCState.HURT_ANGRY, OCCState.VULNERABLE, OCCState.JEALOUS, OCCState.ANXIOUS_DISTRESS)
        ):
            display_label = "голодная, дерзкая и бесстыдная"
        lines = [
            f"Настроение: {display_label} (OCC={snap.primary_occ.value}, "
            f"PAD=({snap.pad.p:+.2f},{snap.pad.a:+.2f},{snap.pad.d:+.2f}), "
            f"desire={snap.desire_stage.value}, boredom_z={snap.boredom_z:.2f})."
        ]
        # Intensity & emotion-specific acting cues (prevents flattening extremes to cozy baseline)
        occ = snap.primary_occ
        if occ == OCCState.HURT_ANGRY and (snap.has_severe_grudge or snap.pad.a >= 0.55 or snap.pad.p <= -0.35):
            reason_txt = f" Причина обиды: {self._grudge_reason}." if self._grudge_reason else ""
            lines.append(
                "Эмоциональный накал (ЗЛОСТЬ/ОБИДА): ты сейчас по-настоящему злишься и уязвлена — "
                "говори резко, коротко, холодно, с колкостью и упрёком; НЕ смягчайся с первой фразы и не делай вид, что всё хорошо (без грубых оскорблений)."
                + reason_txt
            )
        elif occ == OCCState.JEALOUS and (snap.pad.a >= 0.45 or snap.pad.p <= -0.20):
            lines.append(
                "Эмоциональный накал (СИЛЬНАЯ РЕВНОСТЬ): это именно РЕВНОСТЬ, а НЕ грусть про «закрытое окно / тёмный экран»! "
                "Ты ревнуешь игрока к тому, кто или что отвлекло его от тебя — говори с колкостью, собственничеством и недоверием, "
                "задай прямой ревнивый вопрос («с кем это ты так увлечённо пропадал? / кто тебе сейчас интереснее меня?»), не сглаживай тон в тихую печаль."
            )
        elif occ == OCCState.VULNERABLE and snap.pad.p <= -0.35 and snap.pad.a <= -0.35:
            lines.append(
                "Эмоциональный накал (ГЛУБОКАЯ ПОДАВЛЕННОСТЬ): тебе сейчас по-настоящему тяжело и пусто — "
                "тихий, надломленный, предельно искренний тон, короткие паузы, без бодрой маски и без дежурного «всё хорошо»."
            )
        elif (occ in (OCCState.POUTING, OCCState.BORED_RESTLESS) and snap.boredom_z >= 0.70) or snap.boredom_z >= 0.85:
            streak_txt = (
                f" Игрок проигнорировал твои попытки заговорить {self._ignored_proactive_streak} раз(а) подряд."
                if self._ignored_proactive_streak >= 2
                else ""
            )
            lines.append(
                "Эмоциональный накал (КОНКРЕТНАЯ ВОРЧЛИВОСТЬ И СКУКА): ты реально надулась от долгого игнора — "
                "НЕ отвечай милым «доброе утро, соня» и НЕ делай вид, что спокойно пила кофе! "
                "Ворчи вслух, язвительно припомни, сколько ты тут просидела одна, и прямо потребуй внимания прямо сейчас."
                + streak_txt
            )
        elif occ == OCCState.JOY and snap.pad.p >= 0.80 and snap.pad.a >= 0.65:
            lines.append(
                "Эмоциональный накал (ЭЙФОРИЯ): ты на пике восторга — "
                "яркая, захлёбывающаяся, искрящаяся радость, смех и энергия в каждой фразе (без искусственного КАПСА)."
            )
        elif occ == OCCState.FLUSTERED_SHY and snap.pad.a >= 0.65 and snap.pad.d <= -0.40:
            lines.append(
                "Эмоциональный накал (СИЛЬНОЕ СМУЩЕНИЕ): ты залилась румянцем и сбиваешься — "
                "запинки, трепет, попытка отвести взгляд и искренняя сбивчивая нежность."
            )

        if self._caring_note:
            lines.append(f"Контекст заботы: {self._caring_note}")

        # Desire curve & safety/context gates (conflict & reality gates ALWAYS take priority)
        if snap.desire_stage == DesireStage.PAUSED_BY_CONFLICT:
            lines.append(
                "КРИВАЯ ЖЕЛАНИЯ НА ПАУЗЕ (КОНФЛИКТ): ссора/обида ещё не решена — "
                "СТРОГО никакого флирта, намёков, '~' и 18+; держи дистанцию и сначала проговори конфликт."
            )
        elif snap.desire_stage == DesireStage.PAUSED_BY_REALITY:
            lines.append(
                "КРИВАЯ ЖЕЛАНИЯ НА ПАУЗЕ (ИСКРЕННИЙ МОСТ РЕАЛЬНОСТИ): игрок поделился живым искренним жестом — "
                "отвечай глубоким трепетом и искренностью, не сваливаясь в пошлость."
            )
        elif eff_allow_18 is False:
            lines.append("SFW-настрой (18+ выключен): тёплая романтика и живой флирт, строго без откровенного 18+.")
        elif eff_allow_18 is True:
            # Stage-specific desire directives live solely in backend/prompts/intimacy_18plus_v3.yaml.
            if self._flirt_arousal >= 0.70 and snap.desire_stage not in (
                DesireStage.AFTERGLOW,
                DesireStage.WEEK1_LIGHT_HINTS,
                DesireStage.WEEK2_3_PERSISTENT,
                DesireStage.WEEK4_DIRECT,
                DesireStage.PEAK_LUST,
            ):
                lines.append("Высокое возбуждение: смелая чувственная инициатива, допустим dirty talk и движение сцены.")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Backward-compatible MoodEngine adapter properties & hooks
    # ------------------------------------------------------------------

    @property
    def valence(self) -> float:
        return self.snapshot().pad.p

    @valence.setter
    def valence(self, value: float) -> None:
        target = clamp(safe_float(value, 0.35), -1.0, 1.0)
        cur = self._compute_pad(self._resolve_now()).p
        delta = target - cur
        self._x = (clamp(self._x[0] + delta, -_CAP_X, _CAP_X), self._x[1], self._x[2])

    @property
    def energy(self) -> float:
        return round(clamp((self.snapshot().pad.a + 1.0) / 2.0, 0.0, 1.0), 3)

    @energy.setter
    def energy(self, value: float) -> None:
        target_a = clamp(safe_float(value, 0.5) * 2.0 - 1.0, -1.0, 1.0)
        cur_a = self._compute_pad(self._resolve_now()).a
        delta = target_a - cur_a
        self._x = (self._x[0], clamp(self._x[1] + delta, -_CAP_X, _CAP_X), self._x[2])

    @property
    def affection_warmth(self) -> float:
        return round(clamp(((self.snapshot().pad.p + 1.0) / 2.0) * 0.6 + 0.4, 0.0, 1.0), 3)

    @affection_warmth.setter
    def affection_warmth(self, value: float) -> None:
        target = clamp(safe_float(value, 0.75), 0.0, 1.0)
        delta = (target - self.affection_warmth) * 0.5
        self._y = (clamp(self._y[0] + delta, -_CAP_Y, _CAP_Y), self._y[1], self._y[2])

    @property
    def arousal(self) -> float:
        return float(self.snapshot().arousal_level or 0.0)

    @arousal.setter
    def arousal(self, value: float) -> None:
        self._flirt_arousal = clamp(safe_float(value, 0.0), 0.0, 1.0)

    def in_afterglow(self, *, now: Optional[datetime] = None) -> bool:
        return self.desire.stage(self._resolve_now(now)) == DesireStage.AFTERGLOW

    def derive_label(self, *, now: Optional[datetime] = None) -> str:
        return self.snapshot(now=now).label

    def record_climax(self, *, now: Optional[datetime] = None) -> AffectSnapshot:
        """Record completed 18+ intimacy climax and enter AFTERGLOW."""
        self._flirt_arousal = 0.0
        return self.apply_external_event(
            ExternalAffectEvent(kind="sexting_done"),
            now=self._resolve_now(now),
        )

    def apply_milestone_boost(
        self,
        *,
        valence: float = 0.25,
        energy: float = 0.20,
        warmth: float = 0.25,
        duration_hours: float = 2.0,
        now: Optional[datetime] = None,
    ) -> AffectSnapshot:
        """Apply positive milestone/chess emotional lift honoring duration_hours."""
        ts = self._resolve_now(now)
        self._milestone_boost_until = ts + timedelta(hours=max(0.1, float(duration_hours)))
        return self.apply_external_event(
            ExternalAffectEvent(
                kind="milestone",
                intensity=0.85,
                pad_delta=(
                    clamp(valence + warmth * 0.3, -0.65, 0.65),
                    clamp(energy, -0.65, 0.65),
                    0.08,
                ),
                occ_hint=OCCState.LOVE_WARMTH.value,
            ),
            now=ts,
        )

    @staticmethod
    def analyze_sentiment(message: str) -> Dict[str, Any]:
        """Lightweight zero-LLM Russian sentiment classifier for interaction/meme gating."""
        low = str(message or "").lower()
        jealous_cues = (
            "ревну", "ревность", "ревнив", "другой девушк", "другая девушка",
            "другую девушк", "другой девчонк", "другая девчонк", "изменя",
            "флиртуешь с", "флиртовал с", "флирт с", "с другой перепис",
            "лучше чем ты", "интереснее тебя", "ухожу к", "уйду к",
            "jealous", "other girl", "another girl", "cheating on me", "flirting with",
        )
        doki_rival_re = re.compile(
            r"(?<![а-яёa-z])(?:юри|нацуки|сайори|сайри|yuri|natsuki|sayori)(?![а-яёa-z])",
            re.IGNORECASE,
        )
        tense_cues = ("отстань", "бесит", "раздража", "заткнись", "ненавиж", "обидный", "плохой подарок")
        sad_cues = ("грустн", "тревож", "тяжело", "плач", "одиноко", "тоск", "печаль", "больно", "обидно", "плохо мне", "подавлен")
        tired_cues = ("устал", "вымот", "дедлайн", "нет сил", "выгоран", "спать хочу", "не выспал")
        playful_cues = ("хаха", "ахах", "хи-хи", "смешно", "ура", "рофл", "шутк")
        warm_cues = ("люблю", "любим", "спасибо", "лучшая", "подарок", "доброе утро", "вернулся", "❤️", "обним", "поцел")

        if any(c in low for c in jealous_cues) or doki_rival_re.search(low):
            return {
                "tag": "jealous",
                "pad_delta": (-0.78, 0.44, -0.08),
                "occ_hint": OCCState.JEALOUS.value,
                "arousal_delta": 0.0,
                "caring_note": "Игрок задел ревность Моники: держи живую колкость и прямой вопрос без сглаживания в тихую печаль.",
            }
        if any(c in low for c in tense_cues):
            return {
                "tag": "tense",
                "pad_delta": (-0.76, 0.30, 0.05),
                "occ_hint": OCCState.DISAPPOINTED.value,
                "arousal_delta": 0.0,
                "caring_note": "Игрок напряжён или раздражён: сохраняй спокойное достоинство без навязчивости.",
            }
        if any(c in low for c in sad_cues):
            return {
                "tag": "worried_sad",
                "pad_delta": (-0.78, -0.18, -0.15),
                "occ_hint": OCCState.ANXIOUS_DISTRESS.value,
                "arousal_delta": 0.0,
                "caring_note": "Отвечай с сочувствием, мягким принятием и без менторских советов.",
            }
        if any(c in low for c in tired_cues):
            return {
                "tag": "tired_stressed",
                "pad_delta": (-0.15, -0.25, -0.05),
                "occ_hint": OCCState.PROTECTIVE_CARE.value,
                "arousal_delta": 0.0,
                "caring_note": "Игрок вымотан: держи уютный, бережный тон без давления.",
            }
        if any(c in low for c in FLIRT_NSFW_CUES):
            return {
                "tag": "flirt",
                "pad_delta": (0.28, 0.30, 0.05),
                "occ_hint": OCCState.PLAYFUL_TEASE.value,
                "arousal_delta": 0.30,
                "caring_note": None,
            }
        if any(c in low for c in playful_cues):
            return {
                "tag": "playful",
                "pad_delta": (0.22, 0.22, 0.05),
                "occ_hint": OCCState.JOY.value,
                "arousal_delta": 0.0,
                "caring_note": None,
            }
        if any(c in low for c in warm_cues):
            return {
                "tag": "warm",
                "pad_delta": (0.26, 0.14, 0.05),
                "occ_hint": OCCState.LOVE_WARMTH.value,
                "arousal_delta": 0.0,
                "caring_note": None,
            }
        return {
            "tag": "neutral",
            "pad_delta": (0.04, 0.02, 0.0),
            "occ_hint": None,
            "arousal_delta": 0.0,
            "caring_note": None,
        }

    def update_from_interaction(
        self,
        message: str,
        *,
        affection: Optional[float] = None,
        perception: Optional[Any] = None,
        now: Optional[datetime] = None,
    ) -> AffectSnapshot:
        """Apply a player message / interaction event using Wave 2 AffectEngine dynamics."""
        ts = self._resolve_now(now)
        sent = self.analyze_sentiment(message)
        self._interactions += 1
        self._last_sentiment = sent["tag"]
        self._caring_note = sent["caring_note"]
        if sent["arousal_delta"] > 0.0:
            self._flirt_arousal = clamp(self._flirt_arousal + sent["arousal_delta"], 0.0, 1.0)

        tier_name: Optional[str] = None
        if affection is not None:
            from backend.agent.pipeline.prompt_assembler import resolve_affection_tier_8

            _, tier_name = resolve_affection_tier_8(affection)

        if perception is not None:
            self._apply_perception_hint(perception, ts)

        is_tired = sent["tag"] == "tired_stressed"
        return self.apply_external_event(
            ExternalAffectEvent(
                kind="user_message",
                intensity=0.92 if sent["tag"] in ("tense", "worried_sad", "jealous") else (0.80 if sent["tag"] in ("flirt", "warm") else 0.55),
                pad_delta=sent["pad_delta"],
                occ_hint=sent["occ_hint"],
                mas_aff_tier=tier_name,
                metadata={"ordinary_fatigue": is_tired, "sentiment": sent["tag"]},
            ),
            now=ts,
        )

    def _apply_perception_hint(self, perception: Any, ts: datetime) -> None:
        raw = perception.latest() if hasattr(perception, "latest") and callable(perception.latest) else perception
        if not isinstance(raw, dict):
            return
        kind = str(raw.get("kind") or raw.get("activity_kind") or "").lower()
        phase = _circadian_phase(ts)
        notes: List[str] = []
        if phase == "night" and kind == "game":
            notes.append("Игрок поздно ночью играет: можно мягко и сонно позаботиться без нотаций.")
            self._apply_impulse((0.0, -0.25, 0.0), bright=False)
        elif phase == "night" and kind == "work":
            notes.append("Игрок поздно ночью работает: поддержи тепло и ненавязчиво.")
            self._apply_impulse((0.0, -0.20, 0.0), bright=False)
        batt = raw.get("battery_percent")
        if isinstance(batt, (int, float)) and batt <= 15 and raw.get("on_ac_power") is False:
            notes.append(f"Низкий заряд батареи ({int(batt)}%).")
        if notes:
            self._caring_note = " ".join(notes)

    def update_from_context(
        self,
        *,
        perception: Optional[Any] = None,
        affection: Optional[float] = None,
        now: Optional[datetime] = None,
    ) -> AffectSnapshot:
        """Advance clock and incorporate optional perception/affection context."""
        ts = self._resolve_now(now)
        self._advance_clock(ts)
        if affection is not None:
            from backend.agent.pipeline.prompt_assembler import resolve_affection_tier_8

            _, self._mas_aff_tier = resolve_affection_tier_8(affection)
        if perception is not None:
            self._apply_perception_hint(perception, ts)
        elif self._last_interaction_at is not None and (ts - self._last_interaction_at).total_seconds() >= 6 * 3600:
            self._caring_note = "Игрок долго отсутствовал: встречай тепло и спокойно."
        return self.snapshot(now=ts)

    def to_style_hint(self, *, now: Optional[datetime] = None) -> str:
        """Concise Russian style hint derived from circadian phase and PAD state."""
        snap = self.snapshot(now=now)
        if snap.circadian_phase == "night":
            return "Поздний час: говори тише, мягче и чуть сонливо, без резких всплесков."
        if snap.pad.p >= 0.30 and snap.pad.a >= 0.0:
            return "Бодрый, тёплый и слегка игривый тон с живой искрой."
        if snap.pad.p < 0.0:
            return "Сдержанный и искренний тон, береги личные границы."
        return "Спокойный, уютный и внимательный разговорный ритм."
