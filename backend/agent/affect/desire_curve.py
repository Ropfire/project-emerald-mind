"""Configurable multi-week desire curve with soft-decline cooldown and contextual pauses."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from backend.agent.affect.models import DesireConfig, DesireStage, clamp, ensure_utc

_CONFLICT_TIERS = frozenset({"UPSET", "DISTRESSED", "BROKEN"})
_REALITY_PAUSE_KINDS = frozenset({"sincere_photo"})


class DesireCurveEngine:
    """
    Multi-week desire escalation engine (C04, C25-C28).

    - Progresses across WEEK1_LIGHT_HINTS -> WEEK2_3_PERSISTENT -> WEEK4_DIRECT -> PEAK_LUST.
    - Resets to AFTERGLOW (day 0) ONLY on `record_sexting_done(now)` (or explicit reset).
    - `record_soft_decline(now, cooldown_days)` adds a warm 1-3d cooldown WITHOUT resetting weeks.
    - Conflict / UPSET / DISTRESSED / BROKEN / sincere non-flirt photo pauses `PEAK_LUST`.
    - Ordinary work fatigue allows playful stress-relief without pausing desire.
    - Role dynamic is governed strictly by Emerald Mind profile (never MAS FemdomControl save).
    """

    def __init__(
        self,
        config: Optional[DesireConfig] = None,
        *,
        now: Optional[datetime] = None,
    ) -> None:
        self.config: DesireConfig = config or DesireConfig()
        ts = ensure_utc(now)
        self.curve_started_at: datetime = ts
        self.last_sexting_at: Optional[datetime] = None
        self.decline_cooldown_until: Optional[datetime] = None
        self.paused_reason: Optional[str] = None

    def configure(self, config: DesireConfig) -> None:
        self.config = config

    def record_sexting_done(self, now: Optional[datetime] = None) -> None:
        """Reset accumulated curve ONLY when a full 18+ intimacy scene completes."""
        ts = ensure_utc(now)
        self.curve_started_at = ts
        self.last_sexting_at = ts
        self.decline_cooldown_until = None
        self.paused_reason = None

    def reset(self, now: Optional[datetime] = None, *, mode: str = "afterglow") -> None:
        """Explicit Dashboard reset ('afterglow' or 'week1')."""
        ts = ensure_utc(now)
        self.curve_started_at = ts
        self.decline_cooldown_until = None
        self.paused_reason = None
        self.last_sexting_at = ts if mode == "afterglow" else None

    def record_soft_decline(
        self,
        now: Optional[datetime] = None,
        cooldown_days: Optional[float] = None,
    ) -> None:
        """Set warm 1-3 day cooldown without resetting accumulated curve weeks."""
        ts = ensure_utc(now)
        days = (
            self.config.default_soft_decline_cooldown_days
            if cooldown_days is None
            else clamp(cooldown_days, 1.0, 3.0)
        )
        self.decline_cooldown_until = ts + timedelta(days=days)

    def is_in_decline_cooldown(self, now: Optional[datetime] = None) -> bool:
        ts = ensure_utc(now)
        return self.decline_cooldown_until is not None and ts < self.decline_cooldown_until

    def days_elapsed(self, now: Optional[datetime] = None) -> float:
        ts = ensure_utc(now)
        delta = (ts - self.curve_started_at).total_seconds()
        return max(0.0, delta / 86400.0)

    def stage(self, now: Optional[datetime] = None) -> DesireStage:
        """Return underlying multi-week stage ignoring temporary contextual pauses."""
        ts = ensure_utc(now)
        if self.config.manual_stage_override is not None:
            return self.config.manual_stage_override

        if self.last_sexting_at is not None and self.config.afterglow_hours > 0.0:
            hours_since = max(0.0, (ts - self.last_sexting_at).total_seconds() / 3600.0)
            if hours_since < self.config.afterglow_hours:
                return DesireStage.AFTERGLOW

        days = self.days_elapsed(ts)
        if days < self.config.week1_end_days:
            return DesireStage.WEEK1_LIGHT_HINTS
        if days < self.config.week2_3_end_days:
            return DesireStage.WEEK2_3_PERSISTENT
        if days < self.config.week4_end_days:
            return DesireStage.WEEK4_DIRECT
        return DesireStage.PEAK_LUST

    def pause_for_context(
        self,
        *,
        reality_bridge_kind: Optional[str] = None,
        mas_aff_tier: str = "NORMAL",
        in_conflict: bool = False,
        acute_grief: bool = False,
        ordinary_fatigue: bool = False,
    ) -> Optional[DesireStage]:
        """Determine whether current context temporarily pauses desire escalation."""
        tier = str(mas_aff_tier or "NORMAL").strip().upper()
        if in_conflict or acute_grief or tier in _CONFLICT_TIERS:
            self.paused_reason = "conflict_or_low_affection"
            return DesireStage.PAUSED_BY_CONFLICT

        if reality_bridge_kind in _REALITY_PAUSE_KINDS:
            self.paused_reason = f"reality_bridge:{reality_bridge_kind}"
            return DesireStage.PAUSED_BY_REALITY

        if ordinary_fatigue:
            # Ordinary work fatigue explicitly permits playful stress-relief (C28)
            self.paused_reason = None
            return None

        self.paused_reason = None
        return None

    def effective_stage(
        self,
        now: Optional[datetime] = None,
        *,
        reality_bridge_kind: Optional[str] = None,
        mas_aff_tier: str = "NORMAL",
        in_conflict: bool = False,
        acute_grief: bool = False,
        ordinary_fatigue: bool = False,
    ) -> DesireStage:
        """Return effective desire stage factoring in conflict, sincere reality_bridge, and cooldown."""
        ts = ensure_utc(now)
        base = self.stage(ts)

        pause_stage = self.pause_for_context(
            reality_bridge_kind=reality_bridge_kind,
            mas_aff_tier=mas_aff_tier,
            in_conflict=in_conflict,
            acute_grief=acute_grief,
            ordinary_fatigue=ordinary_fatigue,
        )
        if pause_stage == DesireStage.PAUSED_BY_CONFLICT:
            return DesireStage.PAUSED_BY_CONFLICT

        if pause_stage == DesireStage.PAUSED_BY_REALITY and base in (
            DesireStage.PEAK_LUST,
            DesireStage.WEEK4_DIRECT,
        ):
            return DesireStage.PAUSED_BY_REALITY

        if self.is_in_decline_cooldown(ts) and base in (
            DesireStage.WEEK2_3_PERSISTENT,
            DesireStage.WEEK4_DIRECT,
            DesireStage.PEAK_LUST,
        ):
            return DesireStage.WEEK1_LIGHT_HINTS

        return base

    def resolve_role_dynamic(self, mas_save: Optional[Dict[str, Any]] = None) -> str:
        """
        Determine Dom/Sub role strictly from Emerald Mind profile (`DesireConfig.player_role`).
        Never auto-reads FemdomControl or _nsfw_* flags from MAS save (C27).
        """
        _ = mas_save  # Explicitly ignored per C27 contract
        if self.config.player_role in ("submissive", "bottom"):
            return "monika_leads_immediately"
        if self.config.player_role in ("dominant", "top"):
            return "player_leads_responsive"
        if self.config.everyday_dom_sub:
            return "switch_everyday_tease"
        return "switch_warmup"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "curve_started_at": self.curve_started_at.isoformat(),
            "last_sexting_at": self.last_sexting_at.isoformat() if self.last_sexting_at else None,
            "decline_cooldown_until": (
                self.decline_cooldown_until.isoformat() if self.decline_cooldown_until else None
            ),
            "paused_reason": self.paused_reason,
            "config": self.config.model_dump(mode="json"),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any], *, fallback_now: Optional[datetime] = None) -> "DesireCurveEngine":
        cfg_raw = data.get("config") or {}
        cfg = DesireConfig.model_validate(cfg_raw)
        started_raw = data.get("curve_started_at")
        started = ensure_utc(datetime.fromisoformat(started_raw)) if started_raw else ensure_utc(fallback_now)
        inst = cls(config=cfg, now=started)
        if data.get("last_sexting_at"):
            inst.last_sexting_at = ensure_utc(datetime.fromisoformat(data["last_sexting_at"]))
        if data.get("decline_cooldown_until"):
            inst.decline_cooldown_until = ensure_utc(datetime.fromisoformat(data["decline_cooldown_until"]))
        inst.paused_reason = data.get("paused_reason")
        return inst
