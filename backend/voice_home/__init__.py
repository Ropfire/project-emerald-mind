"""Voice Home (Alice & Smart Speakers via Home Assistant) subsystem."""
from backend.voice_home.alice_dialog import ALICE_ATTITUDES, AliceDialogManager
from backend.voice_home.router import voice_home_router
from backend.voice_home.scenarios import HomeScenariosEngine
from backend.voice_home.speaker_manager import (
    CHANNEL_PRIORITY_ORDER,
    MUSIC_MODES,
    SpeakerClipAuthError,
    SpeakerManager,
)

__all__ = [
    "ALICE_ATTITUDES",
    "AliceDialogManager",
    "CHANNEL_PRIORITY_ORDER",
    "HomeScenariosEngine",
    "MUSIC_MODES",
    "SpeakerClipAuthError",
    "SpeakerManager",
    "voice_home_router",
]
