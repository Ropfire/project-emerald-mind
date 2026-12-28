"""Core data models, preset definitions, and dwell-state routing matrix for Proactive v2."""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Optional


VALID_CATEGORIES = ("feed", "calendar", "break", "idle", "live_ambient", "system_alert")
VALID_PRIORITIES = ("critical", "high", "normal", "low")
PRIORITY_WEIGHT = {"critical": 4.0, "high": 2.5, "normal": 1.0, "low": 0.6}


@dataclass
class ProactiveCandidate:
    """Unified proactive item passed into ProactiveRouter."""

    category: str
    source: str
    priority: str = "normal"
    base_score: float = 0.6
    ttl_seconds: int = 3600
    tainted: bool = False
    dedup_key: str = ""
    cluster_id: str = ""
    url: Optional[str] = None
    media_kind: Optional[str] = None  # video | stream | game | music | article | None
    payload: Dict[str, Any] = field(default_factory=dict)
    candidate_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    created_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    player_already_saw: bool = False
    is_deadline_soon: bool = False  # True if deadline <= 30 min

    def __post_init__(self) -> None:
        if self.category not in VALID_CATEGORIES:
            self.category = "live_ambient"
        if self.priority not in VALID_PRIORITIES:
            self.priority = "normal"
        self.base_score = max(0.0, min(2.0, float(self.base_score)))
        if self.created_at is None:
            self.created_at = datetime.now(timezone.utc)
        if not self.dedup_key:
            self.dedup_key = f"{self.category}:{self.source}:{self.candidate_id}"


@dataclass
class ProactiveRoutingDecision:
    """Structured decision returned by ProactiveRouter (and recorded in Trace UI)."""

    action: str  # deliver_mas | deliver_telegram | deliver_both | queue_mas | defer | suppress | drop
    reason: str
    channel: str = "none"  # mas | telegram | both | mas_queue | none
    candidate_id: str = ""
    category: str = ""
    source: str = ""
    effective_score: float = 0.0
    dwell_state: str = "idle"
    presence_state: str = "pc_active"
    tainted: bool = False
    details: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "action": self.action,
            "reason": self.reason,
            "channel": self.channel,
            "candidate_id": self.candidate_id,
            "category": self.category,
            "source": self.source,
            "effective_score": round(self.effective_score, 4),
            "dwell_state": self.dwell_state,
            "presence_state": self.presence_state,
            "tainted": self.tainted,
            "details": dict(self.details),
        }


PRESET_CONFIGS: Dict[str, Dict[str, Any]] = {
    "silent": {
        "min_interval_seconds": None,  # infinity except critical deadlines
        "feeds_per_day": 0,
        "calendar_per_day": 3,  # only critical deadlines
        "breaks_enabled": False,
        "break_mode": "manual_only",
        "only_critical_deadlines": True,
        "diary_prep": False,
    },
    "quiet": {
        "min_interval_seconds": 90 * 60,
        "feeds_per_day": 2,
        "calendar_per_day": 4,
        "breaks_enabled": True,
        "break_mode": "soft",
        "only_critical_deadlines": False,
        "diary_prep": False,
    },
    "balanced": {
        "min_interval_seconds": 40 * 60,
        "feeds_per_day": 5,
        "calendar_per_day": 8,
        "breaks_enabled": True,
        "break_mode": "standard",
        "only_critical_deadlines": False,
        "diary_prep": True,
    },
    "lively": {
        "min_interval_seconds": 20 * 60,
        "feeds_per_day": 10,
        "calendar_per_day": 12,
        "breaks_enabled": True,
        "break_mode": "active",
        "only_critical_deadlines": False,
        "diary_prep": True,
    },
    "custom": {
        "min_interval_seconds": 40 * 60,
        "feeds_per_day": 5,
        "calendar_per_day": 8,
        "breaks_enabled": True,
        "break_mode": "standard",
        "only_critical_deadlines": False,
        "diary_prep": True,
    },
}

# DwellStateTracker state x candidate category -> gate policy
# Policies: allow, defer, deadline_only, critical_only, sleep_or_pause, anti_slack_check, defer_60s, away_escalation, silent
DWELL_CATEGORY_MATRIX: Dict[str, Dict[str, str]] = {
    "idle": {
        "feed": "allow",
        "calendar": "allow",
        "break": "allow",
        "idle": "allow",
        "live_ambient": "allow",
        "system_alert": "allow",
    },
    "self": {
        "feed": "allow",
        "calendar": "allow",
        "break": "allow",
        "idle": "allow",
        "live_ambient": "allow",
        "system_alert": "allow",
    },
    "casual_browsing": {
        "feed": "allow",
        "calendar": "allow",
        "break": "allow",
        "idle": "allow",
        "live_ambient": "allow",
        "system_alert": "allow",
    },
    "browsing_warming": {
        "feed": "allow",
        "calendar": "allow",
        "break": "allow",
        "idle": "allow",
        "live_ambient": "allow",
        "system_alert": "allow",
    },
    "work_warming": {
        "feed": "allow",
        "calendar": "allow",
        "break": "allow",
        "idle": "allow",
        "live_ambient": "allow",
        "system_alert": "allow",
    },
    "focused_work": {
        "feed": "defer",
        "calendar": "deadline_only",
        "break": "work_pause",
        "idle": "defer",
        "live_ambient": "defer",
        "system_alert": "critical_only",
    },
    "gaming": {
        "feed": "defer",
        "calendar": "deadline_only",
        "break": "gaming_pause",
        "idle": "defer",
        "live_ambient": "defer",
        "system_alert": "critical_only",
    },
    "focused_video": {
        "feed": "defer",
        "calendar": "deadline_only",
        "break": "video_pause",
        "idle": "defer",
        "live_ambient": "defer",
        "system_alert": "critical_only",
    },
    "transitioning": {
        "feed": "defer",
        "calendar": "defer",
        "break": "anti_slack_check",
        "idle": "defer",
        "live_ambient": "defer",
        "system_alert": "allow",
    },
    "stale_returning": {
        "feed": "defer",
        "calendar": "allow_after_60s",
        "break": "reset_if_away",
        "idle": "defer",
        "live_ambient": "defer",
        "system_alert": "allow",
    },
    "away": {
        "feed": "defer",
        "calendar": "away_escalation",
        "break": "pause_pc_timers",
        "idle": "allow",
        "live_ambient": "defer",
        "system_alert": "away_escalation",
    },
    "private": {
        "feed": "silent",
        "calendar": "silent",
        "break": "silent",
        "idle": "silent",
        "live_ambient": "silent",
        "system_alert": "silent",
    },
}
