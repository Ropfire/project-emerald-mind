"""Proactive v2 package: unified router, presence, calendar, break reminders, and filtered feeds."""
from backend.proactive.models import (
    DWELL_CATEGORY_MATRIX,
    PRESET_CONFIGS,
    ProactiveCandidate,
    ProactiveRoutingDecision,
)
from backend.proactive.presence import PresenceService
from backend.proactive.holiday_cache import HolidayCache, validate_public_url
from backend.proactive.calendar_store import CalendarStore
from backend.proactive.router import ProactiveRouter
from backend.proactive.break_reminders import BreakReminderEngine
from backend.proactive.activity_invites import ActivityInviteEngine

__all__ = [
    "ActivityInviteEngine",
    "BreakReminderEngine",
    "CalendarStore",
    "DWELL_CATEGORY_MATRIX",
    "HolidayCache",
    "PRESET_CONFIGS",
    "PresenceService",
    "ProactiveCandidate",
    "ProactiveRouter",
    "ProactiveRoutingDecision",
    "validate_public_url",
]
