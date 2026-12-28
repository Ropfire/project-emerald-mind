"""Modular Telegram Smartphone package for Project Emerald Mind."""
from __future__ import annotations

from backend.bridges.telegram.debounce import (
    CallbackGuard,
    IncomingBurst,
    MessageRingCache,
    SlidingDebouncer,
    evaluate_edit_diff,
)
from backend.bridges.telegram.decision_layer import (
    DecisionResult,
    build_telegram_decision_instruction,
    parse_decision_output,
)
from backend.bridges.telegram.formatting import (
    build_pillow_card,
    escape_tg_html,
    normalize_tg_monika_speech,
    split_mas_bubbles,
)
from backend.bridges.telegram.media_and_creations import (
    MAX_ATTACHMENT_BYTES,
    MAX_PDF_PAGES,
    MAX_PDF_TEXT_BYTES,
    StickerCacheManager,
    build_4x4_sticker_grid,
    extract_pdf_text_bounded,
    extract_video_note_audio_and_frame,
    process_incoming_attachment,
)
from backend.bridges.telegram.outbox import TelegramOutbox
from backend.bridges.telegram.presence_and_rhythm import (
    PLAYER_STATES,
    TelegramPresenceTracker,
    build_mas_handoff_greeting,
    detect_player_status_from_text,
)
from backend.bridges.telegram.transport import (
    ALLOWED_UPDATES,
    TelegramBridge,
    parse_allowed_users,
    telegram_router,
)

__all__ = [
    "CallbackGuard",
    "DecisionResult",
    "IncomingBurst",
    "MAX_ATTACHMENT_BYTES",
    "MAX_PDF_PAGES",
    "MAX_PDF_TEXT_BYTES",
    "MessageRingCache",
    "PLAYER_STATES",
    "SlidingDebouncer",
    "StickerCacheManager",
    "TelegramOutbox",
    "TelegramPresenceTracker",
    "build_4x4_sticker_grid",
    "build_mas_handoff_greeting",
    "build_pillow_card",
    "build_telegram_decision_instruction",
    "detect_player_status_from_text",
    "escape_tg_html",
    "evaluate_edit_diff",
    "extract_pdf_text_bounded",
    "extract_video_note_audio_and_frame",
    "normalize_tg_monika_speech",
    "parse_decision_output",
    "process_incoming_attachment",
    "split_mas_bubbles",
]
