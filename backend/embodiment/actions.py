"""Whitelisted in-game embodiment actions shared with the Ren'Py client."""
import re
from typing import Dict, Iterable, List, Optional

# Values must match MAS catalogs; the client resolves and confirms them.
WEATHER = {"clear", "rain", "snow", "thunder", "overcast"}
WEATHER_ALIASES = {"sun": "clear", "sunny": "clear", "default": "clear"}
MINIGAMES = {"pong", "chess", "nou", "hangman"}
MUSIC = {"piano", "monika", "your_reality", "silence", "stop"}
MUSIC_ALIASES = {"calm": "piano"}
LOOKS = {"clothes", "hair"}
WARDROBE_PARAM_ACTIONS = {"clothes", "hair", "acs", "unwear_acs"}
INTIMACY_CLIMAX_ACTIONS = {"sexting_done", "nsfw_climax"}
REQUIRE_CONFIRMATION = {"islands", "minigame", "clothes", "hair"}
_SAFE_ITEM_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,79}$")


def parse_action(value: str) -> Optional[Dict[str, str]]:
    """Parse 'weather:rain', 'islands', 'minigame:chess', 'clothes:sweater_black' into a safe action."""
    if not value:
        return None
    parts = value.strip().lower().split(":", 1)
    name = parts[0]
    param = parts[1].strip() if len(parts) > 1 and parts[1].strip() else None

    if name == "islands":
        return {"type": "islands"}
    if name == "weather" and param is not None:
        resolved = WEATHER_ALIASES.get(param, param)
        if resolved in WEATHER:
            return {"type": "weather", "value": resolved}
    if name == "minigame" and param in MINIGAMES:
        return {"type": "minigame", "value": param}
    if name == "music" and param is not None:
        resolved = MUSIC_ALIASES.get(param, param)
        if resolved in MUSIC:
            return {"type": "music", "value": resolved}
    if name in WARDROBE_PARAM_ACTIONS and param is not None:
        if _SAFE_ITEM_ID_RE.match(param):
            return {"type": name, "value": param}
        return None
    if name in LOOKS and param is None:
        return {"type": name}
    if name in ("kiss", "hug", "holdme") and param is None:
        return {"type": "affection", "value": name}
    if name in INTIMACY_CLIMAX_ACTIONS and param is None:
        return {"type": name}
    return None


def normalize_actions(raw_actions: List[str]) -> List[Dict[str, str]]:
    """Drop unknown values instead of forwarding them to the game."""
    normalized: List[Dict[str, str]] = []
    seen = set()
    for raw in raw_actions or []:
        action = parse_action(raw)
        if not action:
            continue
        key = (action["type"], action.get("value"))
        if key in seen:
            continue
        seen.add(key)
        normalized.append(action)
    return normalized


def format_action(action: Dict[str, str]) -> str:
    """Return canonical string form for a parsed action dict."""
    if action["type"] == "affection":
        return action["value"]
    value = action.get("value")
    return f"{action['type']}:{value}" if value else action["type"]


def should_stop_room_music(action: Dict[str, str]) -> bool:
    """Return True when a built-in MAS music action should stop external room music."""
    if action.get("type") != "music":
        return False
    music_val = str(action.get("value") or "").strip().lower()
    return music_val not in ("", "stop", "silence", "none")


def stop_room_music_for_actions(actions: Iterable[str]) -> bool:
    """Stop external room music if any action switches built-in MAS music to a track."""
    parsed = normalize_actions(list(actions or []))
    if not any(should_stop_room_music(act) for act in parsed):
        return False
    try:
        from backend.music import get_room_music_service

        get_room_music_service().stop()
        return True
    except Exception:
        return False
