"""Unified ProactiveRouter orchestrating presets, DwellStateTracker matrix, quotas, and EMA bandit."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from backend.observability.trace_context import TraceRecorder
from backend.proactive.models import (
    DWELL_CATEGORY_MATRIX,
    PRESET_CONFIGS,
    PRIORITY_WEIGHT,
    ProactiveCandidate,
    ProactiveRoutingDecision,
)
from backend.proactive.presence import PresenceService
from backend.storage.sqlite_manager import SQLiteConnectionManager

logger = logging.getLogger("monika.proactive.router")


class ProactiveRouter:
    """Central decision engine for what, when, and where Monika speaks proactively."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        presence_service: Optional[PresenceService] = None,
        memory_store: Optional[Any] = None,
        trace_store: Optional[Any] = None,
        preset: str = "balanced",
        custom_config: Optional[Dict[str, Any]] = None,
        telegram_enabled: bool = True,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db_path = str(Path(db_path).resolve())
        self.presence_service = presence_service or PresenceService(now_fn=now_fn)
        self.memory_store = memory_store
        self.trace_store = trace_store
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self.telegram_enabled = bool(telegram_enabled)
        self.preset = preset if preset in PRESET_CONFIGS else "balanced"
        self.custom_config = dict(custom_config or {})

        self._manager: Optional[SQLiteConnectionManager] = None
        self._db: Any = None
        self._deferred: List[ProactiveCandidate] = []
        self._seen_dedup_today: Dict[str, str] = {}
        self._last_ping_at: Optional[datetime] = None
        self._consecutive_ignores: int = 0
        self._ignore_backoff_until: Optional[datetime] = None
        self._stale_return_until: Optional[datetime] = None
        self._last_dwell_state: str = "idle"
        self._category_cooldowns: Dict[str, datetime] = {}
        self._daily_counts: Dict[str, Dict[str, int]] = {}  # date_iso -> {category: count}
        self._monthly_cute_count: Dict[str, int] = {}  # YYYY-MM -> count
        self._recent_decisions: List[Dict[str, Any]] = []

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
                CREATE TABLE IF NOT EXISTS proactive_weights (
                    weight_key TEXT PRIMARY KEY,
                    weight REAL NOT NULL DEFAULT 1.0,
                    positive_count INTEGER NOT NULL DEFAULT 0,
                    ignore_count INTEGER NOT NULL DEFAULT 0,
                    dismiss_count INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                )
                """
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS proactive_feedback_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    weight_key TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    hour_bucket INTEGER NOT NULL DEFAULT 12,
                    created_at TEXT NOT NULL
                )
                """
            )

    async def close(self) -> None:
        if self._manager is not None:
            self._db = None
            mgr = self._manager
            self._manager = None
            await mgr.release()

    def set_preset(self, preset: str, *, custom_config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if preset in PRESET_CONFIGS:
            self.preset = preset
        if custom_config is not None:
            self.custom_config.update(custom_config)
        return self.active_preset_config()

    def active_preset_config(self) -> Dict[str, Any]:
        base = dict(PRESET_CONFIGS.get(self.preset, PRESET_CONFIGS["balanced"]))
        if self.preset == "custom" and self.custom_config:
            base.update({k: v for k, v in self.custom_config.items() if v is not None})
        return base

    async def get_weight(self, key: str) -> float:
        if self._db is None:
            return 1.0
        cur = await self._db.execute(
            "SELECT weight, updated_at FROM proactive_weights WHERE weight_key = ?",
            (key,),
        )
        row = await cur.fetchone()
        if row is None:
            return 1.0
        weight = float(row[0])
        try:
            updated = datetime.fromisoformat(str(row[1]).replace("Z", "+00:00"))
            days = max(0.0, (self._now_fn() - updated).total_seconds() / 86400.0)
            if days > 0:
                decay = min(1.0, days / 7.0)
                weight = weight + (1.0 - weight) * decay
        except Exception:
            pass
        return max(0.2, min(2.0, weight))

    async def list_weights(self) -> List[Dict[str, Any]]:
        if self._db is None:
            return []
        cur = await self._db.execute(
            "SELECT weight_key, weight, positive_count, ignore_count, dismiss_count, updated_at FROM proactive_weights ORDER BY weight DESC"
        )
        rows = await cur.fetchall()
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in rows]

    async def record_feedback(
        self,
        *,
        source: str,
        category: str,
        outcome: str,  # positive | ignore | dismiss
        topic_hint: str = "",
    ) -> Dict[str, Any]:
        now = self._now_fn()
        key = f"{category}:{source}"
        cur_w = await self.get_weight(key)

        if outcome == "positive":
            new_w = max(0.2, min(2.0, cur_w + 0.15))
            self._consecutive_ignores = 0
            self._ignore_backoff_until = None
        elif outcome == "dismiss":
            new_w = max(0.2, min(2.0, cur_w - 0.20))
            self._category_cooldowns[category] = now + timedelta(hours=24)
            self._consecutive_ignores = 0
        else:  # ignore
            new_w = max(0.2, min(2.0, cur_w - 0.06))
            self._consecutive_ignores += 1
            if self._consecutive_ignores >= 3:
                self._ignore_backoff_until = now + timedelta(hours=2)

        if self._manager is not None:
            pos_inc = 1 if outcome == "positive" else 0
            ign_inc = 1 if outcome == "ignore" else 0
            dis_inc = 1 if outcome == "dismiss" else 0
            async with self._manager.write_transaction() as conn:
                await conn.execute(
                    """
                    INSERT INTO proactive_weights (weight_key, weight, positive_count, ignore_count, dismiss_count, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(weight_key) DO UPDATE SET
                        weight = excluded.weight,
                        positive_count = proactive_weights.positive_count + excluded.positive_count,
                        ignore_count = proactive_weights.ignore_count + excluded.ignore_count,
                        dismiss_count = proactive_weights.dismiss_count + excluded.dismiss_count,
                        updated_at = excluded.updated_at
                    """,
                    (key, new_w, pos_inc, ign_inc, dis_inc, now.isoformat()),
                )
                await conn.execute(
                    "INSERT INTO proactive_feedback_log (weight_key, outcome, hour_bucket, created_at) VALUES (?, ?, ?, ?)",
                    (key, outcome, now.hour, now.isoformat()),
                )

        # Long-term pattern consolidation (>=5 positive or >=4 dismiss in 14d -> MemoryStore)
        consolidated = await self._maybe_consolidate_pattern(key=key, outcome=outcome, topic_hint=topic_hint, now=now)
        return {
            "weight_key": key,
            "weight": round(new_w, 4),
            "consecutive_ignores": self._consecutive_ignores,
            "backoff_active": bool(self._ignore_backoff_until and now < self._ignore_backoff_until),
            "consolidated_fact": consolidated,
        }

    async def _maybe_consolidate_pattern(
        self,
        *,
        key: str,
        outcome: str,
        topic_hint: str,
        now: datetime,
    ) -> Optional[str]:
        if self._db is None or self.memory_store is None:
            return None
        since = (now - timedelta(days=14)).isoformat()
        cur = await self._db.execute(
            "SELECT COUNT(*) FROM proactive_feedback_log WHERE weight_key = ? AND outcome = ? AND created_at >= ?",
            (key, outcome, since),
        )
        row = await cur.fetchone()
        cnt = int(row[0]) if row else 0
        if (outcome == "positive" and cnt == 5) or (outcome == "dismiss" and cnt == 4):
            try:
                from backend.memory.models import Fact
                summary = (
                    f"Игрок охотно откликается на проактивные темы '{topic_hint or key}'"
                    if outcome == "positive"
                    else f"Игрок предпочитает не получать проактивные уведомления по '{topic_hint or key}'"
                )
                await self.memory_store.remember_fact(
                    Fact(
                        content=summary,
                        category="preferences",
                        kind="preference",
                        cue=f"proactive_pref_{key}",
                        tags=["proactive", key],
                        confidence=0.82,
                        importance=0.75,
                        source="proactive_router",
                    )
                )
                return summary
            except Exception as exc:
                logger.debug("Pattern consolidation skipped: %s", exc)
        return None

    async def route(
        self,
        candidate: ProactiveCandidate,
        *,
        dwell_state_override: Optional[str] = None,
        duplicate_urgent_to_telegram: bool = True,
    ) -> ProactiveRoutingDecision:
        now = self._now_fn()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        today_iso = now.date().isoformat()
        month_iso = today_iso[:7]
        cfg = self.active_preset_config()

        snap = self.presence_service.get_snapshot()
        dwell = dwell_state_override or snap["dwell_state"]
        presence = snap["presence_state"]
        if dwell == "stale_returning" and self._last_dwell_state != "stale_returning":
            self._stale_return_until = now + timedelta(seconds=60)
        self._last_dwell_state = dwell

        w_src = await self.get_weight(f"{candidate.category}:{candidate.source}")
        eff_score = candidate.base_score * PRIORITY_WEIGHT.get(candidate.priority, 1.0) * w_src

        def _finish(action: str, reason: str, channel: str = "none", **details: Any) -> ProactiveRoutingDecision:
            dec = ProactiveRoutingDecision(
                action=action,
                reason=reason,
                channel=channel,
                candidate_id=candidate.candidate_id,
                category=candidate.category,
                source=candidate.source,
                effective_score=eff_score,
                dwell_state=dwell,
                presence_state=presence,
                tainted=candidate.tainted,
                details=details,
            )
            self._recent_decisions.append({"ts": now.isoformat(), **dec.to_dict()})
            if len(self._recent_decisions) > 80:
                self._recent_decisions = self._recent_decisions[-80:]
            self._record_trace_span(dec)
            return dec

        # 0. Expiration & Daily Dedup
        if candidate.expires_at is not None and now > candidate.expires_at:
            return _finish("drop", "expired")
        if self._seen_dedup_today.get(candidate.dedup_key) == today_iso:
            return _finish("suppress", "duplicate_today")

        # 1. Preset Silent / Only Critical Deadlines
        if cfg.get("only_critical_deadlines"):
            if not (candidate.category in ("calendar", "system_alert") and (candidate.priority == "critical" or candidate.is_deadline_soon)):
                if candidate.category == "feed":
                    return _finish("suppress", "preset_silent_radar_only")
                return _finish("suppress", "preset_silent")

        # 2. Backoff & category cooldown (bypass for critical system/deadline/night_sleep)
        is_bypass_critical = candidate.priority == "critical" or candidate.is_deadline_soon or candidate.source == "night_sleep"
        if not is_bypass_critical:
            if self._ignore_backoff_until and now < self._ignore_backoff_until:
                return _finish("defer", "ignore_backoff_2h")
            cd_until = self._category_cooldowns.get(candidate.category)
            if cd_until and now < cd_until:
                return _finish("suppress", "category_dismiss_cooldown")

        # 3. Daily & Monthly Quotas
        day_counts = self._daily_counts.setdefault(today_iso, {})
        if candidate.category == "feed":
            if day_counts.get("feed", 0) >= int(cfg.get("feeds_per_day", 5)):
                return _finish("suppress", "daily_feed_quota")
        elif candidate.category == "calendar" and not candidate.is_deadline_soon and candidate.priority != "critical":
            if day_counts.get("calendar", 0) >= int(cfg.get("calendar_per_day", 8)):
                return _finish("suppress", "daily_calendar_quota")
        if candidate.payload.get("category") == "cute_flavor":
            if self._monthly_cute_count.get(month_iso, 0) >= 2:
                return _finish("suppress", "cute_flavor_monthly_quota")

        # 4. Minimum global ping interval (bypass for critical deadlines / night_sleep)
        min_iv = cfg.get("min_interval_seconds")
        if min_iv is not None and not is_bypass_critical and self._last_ping_at is not None:
            elapsed = (now - self._last_ping_at).total_seconds()
            if elapsed < float(min_iv):
                return _finish("defer", "min_interval_active", remaining_s=round(float(min_iv) - elapsed, 1))

        # 5. DwellStateTracker x Category Matrix
        gate = DWELL_CATEGORY_MATRIX.get(dwell, DWELL_CATEGORY_MATRIX["idle"]).get(candidate.category, "allow")
        if gate == "silent":
            return _finish("suppress", "dwell_private_silent")
        if gate == "defer":
            self._enqueue_deferred(candidate)
            return _finish("defer", f"dwell_{dwell}")
        if gate == "deadline_only":
            if not (candidate.is_deadline_soon or candidate.priority == "critical"):
                self._enqueue_deferred(candidate)
                return _finish("defer", f"dwell_{dwell}_non_deadline")
        if gate == "critical_only" and candidate.priority != "critical":
            self._enqueue_deferred(candidate)
            return _finish("defer", f"dwell_{dwell}_non_critical")
        if gate == "allow_after_60s" and self._stale_return_until and now < self._stale_return_until and not is_bypass_critical:
            return _finish("defer", "stale_returning_60s_quiet")
        if gate in ("work_pause", "gaming_pause", "video_pause", "pause_pc_timers"):
            if gate == "pause_pc_timers":
                return _finish("suppress", "away_pc_timers_paused")
            if candidate.source == "anti_slack" and gate == "work_pause":
                return _finish("suppress", "anti_slack_sleeps_in_work")
            if candidate.source in ("water", "eyes", "gaming_marathon") and candidate.priority != "critical":
                self._enqueue_deferred(candidate)
                return _finish("defer", f"break_waiting_micro_pause:{gate}")

        # 6. Channel Escalation via PresenceService
        channel_mode = self.presence_service.resolve_channel(
            candidate,
            telegram_bridge_enabled=self.telegram_enabled,
            duplicate_urgent_to_telegram=duplicate_urgent_to_telegram,
            snapshot=snap,
        )
        if channel_mode == "drop":
            return _finish("suppress", "presence_private_drop")
        if channel_mode == "defer":
            self._enqueue_deferred(candidate)
            return _finish("defer", f"presence_{presence}_wait_return")

        # Delivered! Update quotas & timestamps
        self._seen_dedup_today[candidate.dedup_key] = today_iso
        day_counts[candidate.category] = day_counts.get(candidate.category, 0) + 1
        if candidate.payload.get("category") == "cute_flavor":
            self._monthly_cute_count[month_iso] = self._monthly_cute_count.get(month_iso, 0) + 1
        self._last_ping_at = now

        if channel_mode == "mas_now":
            return _finish("deliver_mas", "mas_focused_immediate", channel="mas")
        if channel_mode == "mas_soft_queue":
            return _finish("queue_mas", "pc_active_mas_minimized_soft", channel="mas_queue")
        if channel_mode == "mas_and_telegram":
            return _finish("deliver_both", "urgent_mas_and_telegram", channel="both")
        return _finish("deliver_telegram", "away_or_mas_closed_urgent", channel="telegram")

    def _enqueue_deferred(self, candidate: ProactiveCandidate) -> None:
        if any(c.dedup_key == candidate.dedup_key for c in self._deferred):
            return
        self._deferred.append(candidate)
        if len(self._deferred) > 30:
            self._deferred.sort(key=lambda c: c.base_score, reverse=True)
            self._deferred = self._deferred[:30]

    def drain_deferred(self, *, max_items: int = 3) -> List[ProactiveCandidate]:
        now = self._now_fn()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        valid = [c for c in self._deferred if c.expires_at is None or c.expires_at > now]
        valid.sort(key=lambda c: PRIORITY_WEIGHT.get(c.priority, 1.0) * c.base_score, reverse=True)
        picked = valid[:max_items]
        picked_ids = {c.candidate_id for c in picked}
        self._deferred = [c for c in valid if c.candidate_id not in picked_ids]
        return picked

    def make_idle_candidate(self, reflection: str, welcome_back_note: Optional[str] = None) -> ProactiveCandidate:
        return ProactiveCandidate(
            category="idle",
            source="idle_loop",
            priority="low",
            base_score=0.55,
            ttl_seconds=14400,
            tainted=False,
            payload={"reflection": reflection[:600], "welcome_back_note": (welcome_back_note or "")[:300]},
        )

    def make_live_ambient_candidate(self, mode_key: str, prompt_hint: str) -> ProactiveCandidate:
        return ProactiveCandidate(
            category="live_ambient",
            source=mode_key,
            priority="normal",
            base_score=0.65,
            ttl_seconds=1800,
            tainted=False,
            payload={"mode_key": mode_key, "hint": prompt_hint},
        )

    def _record_trace_span(self, decision: ProactiveRoutingDecision) -> None:
        if self.trace_store is None:
            return
        try:
            rec = TraceRecorder(kind="proactive", channel=decision.channel, user_preview=f"proactive:{decision.category}")
            with rec.span("proactive.route", kind="tool", attributes={"category": decision.category, "source": decision.source, "dwell": decision.dwell_state}) as sp:
                for dk, dv in decision.to_dict().items():
                    sp.set_attribute(dk, dv)
            rec.finalize(response_preview=decision.action)
            if hasattr(self.trace_store, "save_trace"):
                import asyncio
                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(self.trace_store.save_trace(rec.to_dict()))
                except RuntimeError:
                    pass
        except Exception:
            pass

    def status_snapshot(self) -> Dict[str, Any]:
        now = self._now_fn()
        today_iso = now.date().isoformat()
        return {
            "preset": self.preset,
            "preset_config": self.active_preset_config(),
            "presence": self.presence_service.get_snapshot(),
            "deferred_count": len(self._deferred),
            "daily_counts": dict(self._daily_counts.get(today_iso, {})),
            "consecutive_ignores": self._consecutive_ignores,
            "backoff_until": self._ignore_backoff_until.isoformat() if self._ignore_backoff_until else None,
            "recent_decisions": list(self._recent_decisions[-20:]),
        }
