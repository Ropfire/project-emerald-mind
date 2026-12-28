"""Permission profiles and an append-only audit trail for tool calls."""
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

PROFILES = ("SAFE", "DEVELOPER", "UNRESTRICTED")

# SAFE can read anything it is allowed by the OS, manage Monika's own notes and reminders,
# and never writes outside notes/DB or runs code.
_SAFE_ACTIONS = {
    "read_file",
    "list_dir",
    "search_web",
    "fetch_url",
    "get_weather",
    "get_date_context",
    "system_info",
    "write_note",
    "read_note",
    "list_notes",
    "set_reminder",
    "list_reminders",
    "complete_reminder",
    "search_memory",
    "search_episodes",
    "remember_fact",
    "get_gift_history",
    "read_diary",
    "mas_action",
    "room_music_play",
    "room_music_search",
    "room_music_pause",
    "room_music_stop",
    "room_music_volume",
    "request_screen_glance",
    "search_screen_memory",
    "ha_list_devices",
    "ha_get_state",
    "ha_control_device",
    "ha_activate_scene",
    "ha_camera_snapshot",
    "capability_search",
    "capability_call",
    "recipe_list",
    "recipe_run",
    "recipe_status",
    "discover_tools",
    "lifekit_weather_168h",
    "lifekit_calc",
    "lifekit_convert_units",
    "lifekit_currency",
    "lifekit_random_choice",
    "lifekit_time_calc",
    "lifekit_translate",
    "lifekit_quick_notes_read",
    "lifekit_quick_notes_save",
    "lifekit_timer_start",
    "lifekit_timer_list",
    "lifekit_countdown_create",
    "lifekit_countdown_list",
    "lifekit_recipe_save",
    "lifekit_recipe_list",
    "lifekit_food_log",
    "lifekit_shopping_list",
    "lifekit_shopping_add",
    "lifekit_shopping_toggle",
    "search_feed_history",
}
ALLOWED_ACTIONS = {
    "SAFE": set(_SAFE_ACTIONS),
    "DEVELOPER": set(_SAFE_ACTIONS),
    "UNRESTRICTED": set(_SAFE_ACTIONS),
}
# Execution is deliberately absent from every profile in this phase.
FORBIDDEN_ACTIONS = {"run_shell", "run_python", "write_file", "delete_file", "git", "code_edit"}

# Double-locked sandbox actions: permitted ONLY when profile is DEVELOPER/UNRESTRICTED AND sandbox.enabled is True.
_SANDBOX_ACTIONS = frozenset({
    "sandbox_run_python",
    "sandbox_validate_rpy",
    "sandbox_write_lab",
    "sandbox_read_lab",
    "sandbox_list_lab",
    "sandbox_propose_creation",
    "sandbox_propose_recipe",
    "sandbox_propose_patch",
    "sandbox_propose_project",
})


class SecurityGuard:
    def __init__(self, profile: str, audit_path: str, sandbox_enabled: Optional[bool] = None):
        self.profile = profile.upper()
        if self.profile not in PROFILES:
            raise ValueError("Unknown security profile: %s" % profile)
        self.audit_path = Path(audit_path)
        self._sandbox_enabled = None if sandbox_enabled is None else bool(sandbox_enabled)

    def is_sandbox_enabled(self) -> bool:
        """Return whether the sandbox opt-in flag is active."""
        if self._sandbox_enabled is not None:
            return self._sandbox_enabled
        env_val = os.getenv("MONIKA_SANDBOX_ENABLED")
        if env_val is not None and env_val.strip() != "":
            return env_val.strip().lower() in ("1", "true", "yes", "on")
        try:
            from backend.config import config

            return bool(getattr(getattr(config, "sandbox", None), "enabled", False))
        except Exception:
            return False

    def is_allowed(self, action: str) -> bool:
        if action in FORBIDDEN_ACTIONS:
            return False
        if action in _SANDBOX_ACTIONS:
            return self.profile in ("DEVELOPER", "UNRESTRICTED") and self.is_sandbox_enabled()
        return action in ALLOWED_ACTIONS[self.profile]

    def check(self, action: str, params: Optional[Dict[str, Any]] = None) -> bool:
        allowed = self.is_allowed(action)
        self.audit(action, params or {}, allowed)
        return allowed

    def audit(self, action: str, params: Dict[str, Any], allowed: bool) -> None:
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        from backend.time_utils import local_now

        record = {
            "ts": local_now().isoformat(),
            "profile": self.profile,
            "action": action,
            "allowed": allowed,
            "params": _mask(params),
        }
        with open(str(self.audit_path), "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        try:
            from backend.security.action_log import log_action

            log_action(
                "tool",
                f"tool.{action}",
                status="ok" if allowed else "denied",
                actor="agent",
                details={"profile": self.profile, "params": record["params"]},
            )
        except Exception:
            pass


SECRET_MARKERS = ("key", "token", "password", "secret", "authorization", "cookie")


def _mask(params: Dict[str, Any]) -> Dict[str, Any]:
    masked = {}
    for name, value in params.items():
        if any(marker in name.lower() for marker in SECRET_MARKERS):
            masked[name] = "***"
        elif isinstance(value, str) and len(value) > 200:
            masked[name] = value[:200] + "…"
        else:
            masked[name] = value
    return masked


def default_guard() -> SecurityGuard:
    """
    Профиль берётся из MONIKA_SECURITY_PROFILE, иначе из config.yaml.

    Раньше config.yaml игнорировался: правка `security.profile` не влияла
    ни на что, что вводило в заблуждение при настройке.
    """
    from backend.config import config

    profile = os.getenv("MONIKA_SECURITY_PROFILE") or config.security.profile
    root = Path(__file__).resolve().parents[2]
    audit = config.security.audit_log_path
    audit_path = Path(audit) if Path(audit).is_absolute() else root / audit
    return SecurityGuard(profile, str(audit_path))
