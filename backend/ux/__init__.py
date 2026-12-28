"""Track 2 UX services: smart anti-repeat greetings and on-demand quick replies."""
from backend.ux.greetings import (
    DEFAULT_UX_SETTINGS,
    GREETING_CHANNELS,
    QUICK_REPLY_STYLES,
    TIME_SLOTS,
    GreetingService,
    UxSettingsStore,
    classify_absence,
    extract_opening_prefix,
    jaccard_similarity,
    normalize_words,
    resolve_time_slot,
)
from backend.ux.quick_replies import (
    DISMISS_CALLBACK_DATA,
    DISMISS_OPTION_LABEL,
    QUICK_REPLY_CHANNELS,
    QuickRepliesService,
)

__all__ = [
    "DEFAULT_UX_SETTINGS",
    "DISMISS_CALLBACK_DATA",
    "DISMISS_OPTION_LABEL",
    "GREETING_CHANNELS",
    "QUICK_REPLY_CHANNELS",
    "QUICK_REPLY_STYLES",
    "TIME_SLOTS",
    "GreetingService",
    "QuickRepliesService",
    "UxSettingsStore",
    "classify_absence",
    "extract_opening_prefix",
    "jaccard_similarity",
    "normalize_words",
    "resolve_time_slot",
]
