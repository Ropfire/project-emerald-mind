"""Shared tool security/channel policy sets and classifiers preserved from tools_registry."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Set, Tuple

from backend.embodiment.actions import format_action, normalize_actions
from backend.hygiene.budget import get_turn_hygiene_context

MAX_SINGLE_TOOL_CHARS = 2200
MAX_TOTAL_TOOL_CHARS = 8000
DEFAULT_MAX_MCP_CALLS_PER_TURN = 5

PROACTIVE_TOOL_NAMES = frozenset({
    "discover_tools",
    "search_mcp_tools",
    "search_web",
    "get_weather",
    "get_date_context",
    "search_memory",
    "read_diary",
    "list_reminders",
    "mas_action",
    "request_screen_glance",
    "search_screen_memory",
    "search_feed_history",
    "send_meme",
})

PROACTIVE_MEDIA_MCP_SERVERS = frozenset({
    "jellyfin", "jellyseerr", "arr", "subwave", "navidrome", "bookorbit",
    "mealie", "metube", "monitoring", "planka", "obsidian", "linkding",
    "qbittorrent", "portal", "network", "docker_ops", "upsnap",
})

SENSITIVE_MCP_PREFIXES: Tuple[str, ...] = (
    "immich", "paperless", "nextcloud", "dawarich", "zenmoney",
)

PROACTIVE_READONLY_MCP_ALLOWLIST = PROACTIVE_MEDIA_MCP_SERVERS | frozenset(SENSITIVE_MCP_PREFIXES)

PROACTIVE_MUTATING_VERBS = frozenset({
    "create", "add", "update", "edit", "delete", "remove", "pause", "resume",
    "wake", "stop", "start", "restart", "upload", "write", "send", "set",
    "toggle", "complete", "approve", "reject", "exec", "drop", "purge",
    "announce", "segment", "queue", "rm", "prune", "kill", "patch", "put", "post",
})

_PROACTIVE_READONLY_TOKENS = frozenset({
    "get", "list", "search", "read", "check", "status", "ping", "find", "lookup",
    "summary", "stats", "recent", "today", "memories", "memory", "calendar",
    "events", "overview", "info", "count", "history", "browse", "view", "show",
    "now", "playing", "health", "devices", "metrics", "timeline", "trips",
    "places", "spending", "balance", "accounts", "transactions", "albums",
    "assets", "books", "recipes", "boards", "cards", "notes", "bookmarks",
    "torrents", "containers", "logs", "watchlist", "series", "movies", "tracks",
    "queue_status",
})

_PROACTIVE_MCP_KNOWN_SERVERS_SORTED: Tuple[str, ...] = tuple(
    sorted(
        PROACTIVE_READONLY_MCP_ALLOWLIST | frozenset({"paperless_ngx", "paperless-ngx", "adguard"}),
        key=len,
        reverse=True,
    )
)

IDLE_TOOL_NAMES = frozenset({
    "search_web",
    "fetch_url",
    "read_diary",
    "write_note",
    "search_memory",
    "search_screen_memory",
})

TAINTED_EXTERNAL_TOOLS = frozenset({"search_web", "fetch_url", "search_feed_history"})
PROACTIVE_EGRESS_TOOLS = frozenset({"search_web", "fetch_url"})
EXFILTRATION_READ_TOOLS = frozenset({"read_file", "list_dir", "fetch_url", "lifekit_quick_notes_read"})
MEMORY_WRITE_TOOLS = frozenset({"remember_fact", "write_note", "set_reminder", "complete_reminder"})

MUTATING_AND_HA_TOOLS = frozenset({
    "write_note", "set_reminder", "complete_reminder", "remember_fact",
    "mas_action", "room_music_play", "room_music_pause", "room_music_stop",
    "room_music_volume", "ha_control_device", "ha_activate_scene",
    "ha_camera_snapshot", "capability_call", "recipe_run",
    "lifekit_quick_notes_save", "lifekit_timer_start", "lifekit_countdown_create",
    "lifekit_recipe_save", "lifekit_food_log", "lifekit_shopping_add",
    "lifekit_shopping_toggle", "sandbox_run_python", "sandbox_write_lab",
    "sandbox_propose_creation", "sandbox_propose_recipe",
    "sandbox_propose_patch", "sandbox_propose_project",
})

# Low-risk companion/room actions allowed in chat when taint is purely passive PC context (injection_hits == 0).
PASSIVE_CONTEXT_SAFE_TOOLS = frozenset({
    "mas_action",
    "room_music_play",
    "room_music_pause",
    "room_music_stop",
    "room_music_volume",
    "remember_fact",
    "set_reminder",
    "complete_reminder",
    "lifekit_food_log",
    "lifekit_timer_start",
    "lifekit_countdown_create",
    "fetch_url",
})
PASSIVE_AMBIENT_TAINT_SOURCES = frozenset({"browser_page", "ide_code"})

TOOL_GROUPS: Dict[str, Tuple[str, ...]] = {
    "core": (
        "get_date_context", "get_weather", "system_info", "mas_action",
        "complete_reminder",
        "room_music_play", "room_music_search", "room_music_pause",
        "room_music_stop", "room_music_volume", "discover_tools",
    ),
    "memory": ("search_memory", "search_episodes", "remember_fact", "read_diary", "get_gift_history"),
    "notes": ("write_note", "read_note", "list_notes"),
    "reminders": ("set_reminder", "list_reminders", "complete_reminder"),
    "web": ("search_web", "fetch_url"),
    "files": ("read_file", "list_dir"),
    "screen": ("request_screen_glance", "search_screen_memory"),
    "smarthome": (
        "ha_list_devices", "ha_get_state", "ha_control_device",
        "ha_activate_scene", "ha_camera_snapshot", "capability_search", "capability_call",
    ),
    "recipes": ("recipe_list", "recipe_run", "recipe_status"),
    "lifekit": (
        "lifekit_weather_168h", "lifekit_calc", "lifekit_convert_units", "lifekit_currency",
        "lifekit_random_choice", "lifekit_time_calc", "lifekit_translate",
        "lifekit_quick_notes_read", "lifekit_quick_notes_save", "lifekit_timer_start",
        "lifekit_timer_list", "lifekit_countdown_create", "lifekit_countdown_list",
        "lifekit_recipe_save", "lifekit_recipe_list", "lifekit_food_log",
        "lifekit_shopping_list", "lifekit_shopping_add", "lifekit_shopping_toggle",
    ),
    "proactive": ("search_feed_history",),
    "camera": ("disable_camera_eyes",),
    "memes": ("send_meme",),
    "mcp": ("search_mcp_tools", "call_mcp_tool"),
    "sandbox": (
        "sandbox_run_python", "sandbox_validate_rpy", "sandbox_write_lab",
        "sandbox_read_lab", "sandbox_list_lab", "sandbox_propose_creation",
        "sandbox_propose_recipe", "sandbox_propose_patch", "sandbox_propose_project",
    ),
}


def canonical_mas_action_key(raw_action: Any) -> Optional[str]:
    """Normalize a raw mas_action argument into its canonical string key."""
    if not isinstance(raw_action, str) or not raw_action.strip():
        return None
    normalized = normalize_actions([raw_action])
    if not normalized:
        return None
    return format_action(normalized[0])


def _normalize_mcp_service_id(server_id: str) -> str:
    sid = re.sub(r"[^a-z0-9_-]+", "_", (server_id or "").strip().lower()).strip("_")
    if sid in ("paperless-ngx", "paperless_ngx") or sid.startswith(("paperless-", "paperless_")):
        return "paperless"
    if sid.startswith("adguard"):
        return "network"
    return sid


def parse_mcp_tool_name(tool_name: str, server_id: Optional[str] = None) -> Tuple[str, str]:
    """Return `(normalized_server_id, raw_tool_name)` for OpenAI MCP or prefixed tool names."""
    raw = (tool_name or "").strip()
    low = raw.lower()
    if server_id:
        norm_sid = _normalize_mcp_service_id(server_id)
        if low.startswith(f"mcp__{server_id.lower()}__"):
            return norm_sid, low.split("__", 2)[2]
        return norm_sid, low
    if low.startswith("mcp__"):
        parts = low.split("__", 2)
        if len(parts) == 3 and parts[1] and parts[2]:
            return _normalize_mcp_service_id(parts[1]), parts[2]
        if len(parts) == 2 and parts[1]:
            return _normalize_mcp_service_id(parts[1]), ""
    for prefix in _PROACTIVE_MCP_KNOWN_SERVERS_SORTED:
        if low.startswith(prefix + "_") or low.startswith(prefix + "-"):
            return _normalize_mcp_service_id(prefix), low[len(prefix) + 1 :]
    if low.startswith("mcp_") and "_" in low[4:]:
        sid_part, rest = low[4:].split("_", 1)
        return _normalize_mcp_service_id(sid_part), rest
    return "", low


def is_sensitive_mcp_tool(tool_name: str, *, server_id: Optional[str] = None) -> bool:
    """Return True if the tool belongs to one of the 5 sensitive personal MCP services."""
    sid, _ = parse_mcp_tool_name(tool_name, server_id=server_id)
    if sid in SENSITIVE_MCP_PREFIXES:
        return True
    low = (tool_name or "").strip().lower()
    return any(
        low == pref or low.startswith((f"mcp__{pref}", f"{pref}_", f"{pref}-"))
        for pref in SENSITIVE_MCP_PREFIXES
    )


def is_proactive_readonly_mcp_tool(
    tool_name: str,
    *,
    tool_meta: Optional[Dict[str, Any]] = None,
    server_id: Optional[str] = None,
    permission: Optional[str] = None,
) -> bool:
    """Deterministic Layer 1/2 classifier for autonomous read-only MCP calls in channel='proactive'."""
    from backend.mcp.security import DEFAULT_HITL_TOOLS, is_hard_denied

    sid, raw_tool = parse_mcp_tool_name(tool_name, server_id=server_id)
    if not sid or sid not in PROACTIVE_READONLY_MCP_ALLOWLIST or not raw_tool:
        return False
    if is_hard_denied(sid, raw_tool) or is_hard_denied(server_id or sid, tool_name):
        return False

    eff_perm = str(permission or (tool_meta.get("permission") if isinstance(tool_meta, dict) else "") or "").strip().lower()
    if eff_perm in ("hitl", "deny", "hard_deny"):
        return False

    full_low = (tool_name or "").strip().lower()
    if raw_tool in DEFAULT_HITL_TOOLS or full_low in DEFAULT_HITL_TOOLS:
        return False

    tokens = [tok for tok in re.split(r"[^a-z0-9]+", raw_tool) if tok]
    if not tokens or any(tok in PROACTIVE_MUTATING_VERBS for tok in tokens):
        return False

    explicit_ro: Optional[bool] = None
    if isinstance(tool_meta, dict):
        ann = tool_meta.get("annotations")
        if isinstance(ann, dict):
            if ann.get("destructiveHint") is True:
                return False
            if "readOnlyHint" in ann:
                explicit_ro = bool(ann["readOnlyHint"])
        if explicit_ro is None and "read_only" in tool_meta:
            explicit_ro = bool(tool_meta["read_only"])

    if explicit_ro is False:
        return False
    if explicit_ro is True:
        return True
    return any(tok in _PROACTIVE_READONLY_TOKENS for tok in tokens)


def extract_privacy_flags(
    privacy_state: Optional[Any],
    *,
    guest_mode: Optional[bool] = None,
    privacy_shield: Optional[bool] = None,
) -> Tuple[bool, bool]:
    """Resolve `(guest_mode, privacy_shield)` from explicit overrides or privacy_state."""
    g, s = guest_mode, privacy_shield
    if privacy_state is not None:
        if g is None:
            raw_g = privacy_state.get("guest_mode", False) if isinstance(privacy_state, dict) else getattr(privacy_state, "guest_mode", False)
            g = bool(raw_g() if callable(raw_g) else raw_g)
        if s is None:
            if isinstance(privacy_state, dict):
                s = bool(privacy_state.get("privacy_shield", False))
            elif callable(getattr(privacy_state, "is_privacy_shield", None)):
                s = bool(privacy_state.is_privacy_shield())
            else:
                raw_s = getattr(privacy_state, "privacy_shield", False)
                s = bool(raw_s() if callable(raw_s) else raw_s)
    return bool(g), bool(s)


def evaluate_proactive_tool_access(
    name: str,
    *,
    tool_meta: Optional[Dict[str, Any]] = None,
    server_id: Optional[str] = None,
    permission: Optional[str] = None,
    guest_mode: bool = False,
    privacy_shield: bool = False,
    tainted: bool = False,
    injection_detected: bool = False,
    sensitive_archive_read: bool = False,
    smarthome_enabled: bool = False,
) -> Tuple[bool, str]:
    """Evaluate 3-layer Defense-in-Depth policy for channel='proactive'. Returns (allowed, reason_code)."""
    clean = str(name or "").strip()
    if not clean:
        return False, "empty_tool_name"
    if clean in PROACTIVE_EGRESS_TOOLS and sensitive_archive_read:
        return False, "proactive_egress_blocked_after_sensitive_read"

    builtin_allowed = set(PROACTIVE_TOOL_NAMES)
    if smarthome_enabled:
        builtin_allowed.update({"ha_list_devices", "ha_get_state"})
    if clean in builtin_allowed:
        return True, "builtin_proactive"

    sid, _ = parse_mcp_tool_name(clean, server_id=server_id)
    if sid or clean.lower().startswith(("mcp__", "mcp_")) or server_id:
        if not is_proactive_readonly_mcp_tool(clean, tool_meta=tool_meta, server_id=server_id, permission=permission):
            return False, "proactive_mutating_or_disallowed_mcp"
        if is_sensitive_mcp_tool(clean, server_id=server_id or sid):
            if guest_mode:
                return False, "proactive_sensitive_guest_mode"
            if privacy_shield:
                return False, "proactive_sensitive_privacy_shield"
            if injection_detected:
                return False, "proactive_sensitive_injection"
        return True, "proactive_readonly_mcp"

    return False, "proactive_tool_not_allowed"


@dataclass(frozen=True)
class ResolvedTurnMeta:
    turn_id: str
    channel: str
    mode: str
    allow_memory_write: bool = True
    max_tool_calls: Optional[int] = None
    supports_mas_actions: bool = True
    guest_mode: bool = False
    privacy_shield: bool = False
    tainted: bool = False
    tainted_policy: str = "balanced"
    tainted_sources: Set[str] = field(default_factory=set)
    injection_detected: bool = False
    injection_hits: int = 0
    hitl_approved: bool = False
    sensitive_archive_read: bool = False
    nonce: Optional[str] = None
    desk_mode: bool = True
    screen_locked: bool = False
    ingress_mode: str = "wan"
    passive_context_hint: bool = False


def resolve_turn_meta(ctx: Any, privacy_state: Optional[Any] = None) -> ResolvedTurnMeta:
    """Extract normalized turn policy and privacy/taint metadata from TurnContext + hygiene ContextVar."""
    hyg = get_turn_hygiene_context()
    policy = getattr(ctx, "policy", None)
    caps = getattr(ctx, "capabilities", None)
    pflags = getattr(ctx, "privacy_flags", None)
    pdict = pflags if isinstance(pflags, dict) else {}

    turn_id = str(getattr(ctx, "turn_id", "") or "default")
    raw_channel = (
        getattr(policy, "channel", None)
        or getattr(ctx, "channel", None)
        or (hyg.channel if hyg is not None else "mas")
    )
    channel = str(raw_channel or "mas").strip().lower()
    if channel == "spaceroom":
        channel = "mas"

    raw_mode = getattr(policy, "mode", None) or getattr(ctx, "mode", None)
    if raw_mode:
        mode = str(raw_mode).strip().lower()
    elif channel in ("proactive", "idle"):
        mode = channel
    else:
        mode = "interactive"

    allow_mem = bool(getattr(policy, "allow_memory_write", True)) if policy is not None else True
    max_calls = getattr(policy, "max_tool_calls", None) if policy is not None else None
    supports_mas = bool(getattr(caps, "supports_mas_actions", True)) if caps is not None else True

    guest_override = pdict.get("guest_mode") if "guest_mode" in pdict else getattr(pflags, "guest_mode", None)
    shield_override = pdict.get("privacy_shield") if "privacy_shield" in pdict else getattr(pflags, "privacy_shield", None)
    guest_mode, privacy_shield = extract_privacy_flags(
        privacy_state,
        guest_mode=None if guest_override is None else bool(guest_override),
        privacy_shield=None if shield_override is None else bool(shield_override),
    )

    tainted = bool(pdict["tainted"]) if "tainted" in pdict else bool(hyg and hyg.tainted)
    t_policy = str(pdict.get("tainted_policy") or (hyg.tainted_policy if hyg is not None else "balanced")).strip().lower()
    if t_policy not in ("relaxed", "balanced", "strict"):
        t_policy = "balanced"

    raw_sources = pdict.get("tainted_sources")
    if raw_sources is None and hyg is not None:
        raw_sources = getattr(hyg, "tainted_sources", ())
    tainted_sources = {str(s).strip().lower() for s in (raw_sources or ()) if str(s).strip()}

    raw_hits = pdict.get("injection_hits", 0)
    inj_hits = len(raw_hits) if isinstance(raw_hits, (list, tuple, set)) else int(raw_hits or 0)
    inj_det = bool(pdict.get("injection_detected", False)) or bool(hyg and hyg.injection_detected) or inj_hits > 0
    if inj_det and inj_hits == 0:
        inj_hits = 1

    hitl_ok = bool(pdict["hitl_approved"]) if "hitl_approved" in pdict else bool(hyg and hyg.hitl_approved)
    sens_read = bool(pdict["sensitive_archive_read"]) if "sensitive_archive_read" in pdict else bool(hyg and hyg.sensitive_archive_read)
    nonce = pdict.get("nonce") or (hyg.nonce if hyg is not None else None)
    desk_mode = bool(pdict["desk_mode"]) if "desk_mode" in pdict else bool(getattr(hyg, "desk_mode", True))
    screen_locked = bool(pdict["screen_locked"]) if "screen_locked" in pdict else bool(getattr(hyg, "screen_locked", False))
    ingress_mode = str(pdict.get("ingress_mode") or getattr(hyg, "ingress_mode", "wan") or "wan").strip().lower()
    passive_hint = bool(pdict.get("passive_context", False))

    return ResolvedTurnMeta(
        turn_id=turn_id,
        channel=channel,
        mode=mode,
        allow_memory_write=allow_mem,
        max_tool_calls=None if max_calls is None else int(max_calls),
        supports_mas_actions=supports_mas,
        guest_mode=guest_mode,
        privacy_shield=privacy_shield,
        tainted=tainted,
        tainted_policy=t_policy,
        tainted_sources=tainted_sources,
        injection_detected=inj_det,
        injection_hits=inj_hits,
        hitl_approved=hitl_ok,
        sensitive_archive_read=sens_read,
        nonce=str(nonce) if nonce else None,
        desk_mode=desk_mode,
        screen_locked=screen_locked,
        ingress_mode=ingress_mode,
        passive_context_hint=passive_hint,
    )


def find_android_protected_ha_domain(
    tool_name: str,
    args: Dict[str, Any],
    smarthome: Any = None,
) -> Optional[str]:
    """Return blocked protected HA domain name if tool targets lock/alarm/siren, else None."""
    if tool_name not in ("ha_control_device", "ha_activate_scene", "ha_camera_snapshot", "capability_call"):
        return None
    protected = {"lock", "alarm_control_panel", "siren"}
    acl = getattr(smarthome, "acl", None) if smarthome is not None else None
    if acl is not None and getattr(acl, "protected_domains", None):
        protected.update(str(d).strip().lower() for d in acl.protected_domains if str(d).strip())
    nested = args.get("args") if isinstance(args.get("args"), dict) else {}
    cand_entity = str(args.get("entity_id") or nested.get("entity_id") or "").strip().lower()
    cand_domain = str(args.get("domain") or nested.get("domain") or "").strip().lower()
    eid_domain = cand_entity.split(".", 1)[0] if "." in cand_entity else ""
    cap_name = str(args.get("name") or "").strip().lower()
    if (
        cand_domain in protected
        or eid_domain in protected
        or any(cap_name.startswith(f"{dom}.") or f".{dom}." in cap_name for dom in protected)
    ):
        return eid_domain or cand_domain or "protected"
    return None
