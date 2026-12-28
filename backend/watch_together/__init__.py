"""Watch-Together subsystem (Jellyfin, 5-min Lookahead Planner & STT, Shared Experiences, Channel Arbitration)."""

from backend.watch_together.jellyfin_client import (
    JellyfinClient,
    JellyfinError,
    JellyfinSession,
    normalize_lang_code,
)
from backend.watch_together.lookahead_stt import (
    LookaheadSTT,
    SubtitleCue,
    compute_media_hash,
    format_srt,
    parse_srt,
    split_wav_into_vad_chunks,
)
from backend.watch_together.planner import (
    LookaheadPlanner,
    PlannedRemark,
    load_monika_tastes,
)
from backend.watch_together.service import (
    ActiveWatchSession,
    CHANNEL_PRIORITY_ORDER,
    MAS_FOREGROUND_WINDOW_SECONDS,
    WATCH_MOODS,
    WATCH_PRESETS,
    WatchTogetherService,
)
from backend.watch_together.shared_experiences import (
    BOOKMARK_AUTO_DROP_DAYS,
    LONG_YOUTUBE_CREDITS_SECONDS,
    MIN_WATCH_DURATION_SECONDS,
    SERIES_CARD_MAX_LINES,
    SharedExperiencesStore,
    extract_personal_life_facts,
    extract_watchlist_title,
    should_trigger_credits_discussion,
)

__all__ = [
    "ActiveWatchSession",
    "BOOKMARK_AUTO_DROP_DAYS",
    "CHANNEL_PRIORITY_ORDER",
    "JellyfinClient",
    "JellyfinError",
    "JellyfinSession",
    "LONG_YOUTUBE_CREDITS_SECONDS",
    "LookaheadPlanner",
    "LookaheadSTT",
    "MAS_FOREGROUND_WINDOW_SECONDS",
    "MIN_WATCH_DURATION_SECONDS",
    "PlannedRemark",
    "SERIES_CARD_MAX_LINES",
    "SharedExperiencesStore",
    "SubtitleCue",
    "WATCH_MOODS",
    "WATCH_PRESETS",
    "WatchTogetherService",
    "compute_media_hash",
    "extract_personal_life_facts",
    "extract_watchlist_title",
    "format_srt",
    "load_monika_tastes",
    "normalize_lang_code",
    "parse_srt",
    "should_trigger_credits_discussion",
    "split_wav_into_vad_chunks",
]
