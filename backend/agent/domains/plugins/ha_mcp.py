"""Home Assistant & Homelab MCP microagent plugin with 3-layer Defense-in-Depth inspection."""
from __future__ import annotations

import re
from typing import Any, Dict, Optional, Tuple

from backend.agent.domains.plugins.base import DomainPlugin, InspectionVerdict, extract_ctx_signals

PROACTIVE_MEDIA_MCP_SERVERS = frozenset({
    "jellyfin",
    "jellyseerr",
    "arr",
    "subwave",
    "navidrome",
    "bookorbit",
    "mealie",
    "metube",
    "monitoring",
    "planka",
    "obsidian",
    "linkding",
    "qbittorrent",
    "portal",
    "network",
    "docker_ops",
    "upsnap",
})

SENSITIVE_MCP_PREFIXES: Tuple[str, ...] = (
    "immich",
    "paperless",
    "nextcloud",
    "dawarich",
    "zenmoney",
)

PROACTIVE_READONLY_MCP_ALLOWLIST = PROACTIVE_MEDIA_MCP_SERVERS | frozenset(SENSITIVE_MCP_PREFIXES)

PROACTIVE_MUTATING_VERBS = frozenset({
    "create", "add", "update", "edit", "delete", "remove", "pause", "resume",
    "wake", "stop", "start", "restart", "upload", "write", "send", "set",
    "toggle", "complete", "approve", "reject", "exec", "drop", "purge",
    "announce", "segment", "queue", "rm", "prune", "kill", "patch", "put", "post",
})

PROACTIVE_READONLY_TOKENS = frozenset({
    "get", "list", "search", "read", "check", "status", "ping", "find", "lookup",
    "summary", "stats", "recent", "today", "memories", "memory", "calendar",
    "events", "overview", "info", "count", "history", "browse", "view", "show",
    "now", "playing", "health", "devices", "metrics", "timeline", "trips",
    "places", "spending", "balance", "accounts", "transactions", "albums",
    "assets", "books", "recipes", "boards", "cards", "notes", "bookmarks",
    "torrents", "containers", "logs", "watchlist", "series", "movies", "tracks",
    "queue_status",
})

PROACTIVE_EGRESS_TOOLS = frozenset({"search_web", "fetch_url"})
HA_MUTATING_TOOLS = frozenset({"ha_control_device", "ha_activate_scene", "ha_camera_snapshot", "ha_call_service"})
HA_READONLY_TOOLS = frozenset({"ha_list_devices", "ha_get_state"})

_HA_MCP_KEYWORD_RE = re.compile(
    r"\b(?:"
    r"умн\w*\s+дом\w*|свет\s+в\s+комнате|включи\s+свет|выключи\s+свет|ламп\w*|розетк\w*|"
    r"кондиционер\w*|датчик\w*|сценари[йя]\s+дома|home\s*assistant|алис[аеу]|"
    r"сервер\w*|докер|docker|immich|jellyfin|obsidian|обсидиан|planka|планк\w*|"
    r"mealie|subwave|navidrome|bookorbit|linkding|zenmoney|paperless|nextcloud|"
    r"dawarich|qbittorrent|торрент\w*|adguard|upsnap|mcp"
    r")\b",
    re.IGNORECASE,
)
_KNOWN_SERVERS_SORTED: Tuple[str, ...] = tuple(
    sorted(
        PROACTIVE_READONLY_MCP_ALLOWLIST | frozenset({"paperless_ngx", "paperless-ngx", "adguard"}),
        key=len,
        reverse=True,
    )
)
_MCP_INTERNAL_LEAK_RE = re.compile(r"\bmcp__[a-z0-9_-]+__[a-z0-9_-]+\b", re.IGNORECASE)


def normalize_mcp_service_id(server_id: str) -> str:
    sid = re.sub(r"[^a-z0-9_-]+", "_", (server_id or "").strip().lower()).strip("_")
    if sid in ("paperless-ngx", "paperless_ngx") or sid.startswith(("paperless-", "paperless_")):
        return "paperless"
    if sid.startswith("adguard"):
        return "network"
    return sid


def parse_mcp_tool_name(tool_name: str, server_id: Optional[str] = None) -> Tuple[str, str]:
    raw = (tool_name or "").strip()
    low = raw.lower()
    if server_id:
        norm_sid = normalize_mcp_service_id(server_id)
        if low.startswith(f"mcp__{server_id.lower()}__"):
            return norm_sid, low.split("__", 2)[2]
        return norm_sid, low
    if low.startswith("mcp__"):
        parts = low.split("__", 2)
        if len(parts) == 3 and parts[1] and parts[2]:
            return normalize_mcp_service_id(parts[1]), parts[2]
        if len(parts) == 2 and parts[1]:
            return normalize_mcp_service_id(parts[1]), ""
    for prefix in _KNOWN_SERVERS_SORTED:
        if low.startswith(prefix + "_") or low.startswith(prefix + "-"):
            return normalize_mcp_service_id(prefix), low[len(prefix) + 1 :]
    if low.startswith("mcp_") and "_" in low[4:]:
        sid_part, rest = low[4:].split("_", 1)
        return normalize_mcp_service_id(sid_part), rest
    return "", low


def is_sensitive_mcp_tool(tool_name: str, *, server_id: Optional[str] = None) -> bool:
    sid, _ = parse_mcp_tool_name(tool_name, server_id=server_id)
    if sid in SENSITIVE_MCP_PREFIXES:
        return True
    low = (tool_name or "").strip().lower()
    return any(
        low == pref or low.startswith(f"mcp__{pref}") or low.startswith(f"{pref}_") or low.startswith(f"{pref}-")
        for pref in SENSITIVE_MCP_PREFIXES
    )


def is_proactive_readonly_mcp_tool(
    tool_name: str,
    *,
    tool_meta: Optional[Dict[str, Any]] = None,
    server_id: Optional[str] = None,
    permission: Optional[str] = None,
) -> bool:
    sid, raw_tool = parse_mcp_tool_name(tool_name, server_id=server_id)
    if not sid or sid not in PROACTIVE_READONLY_MCP_ALLOWLIST or not raw_tool:
        return False

    try:
        from backend.mcp.security import DEFAULT_HITL_TOOLS, is_hard_denied

        if is_hard_denied(sid, raw_tool) or is_hard_denied(server_id or sid, tool_name):
            return False
        full_low = (tool_name or "").strip().lower()
        if raw_tool in DEFAULT_HITL_TOOLS or full_low in DEFAULT_HITL_TOOLS:
            return False
    except Exception:
        pass

    eff_perm = str(permission or (tool_meta.get("permission") if isinstance(tool_meta, dict) else "") or "").strip().lower()
    if eff_perm in ("hitl", "deny", "hard_deny"):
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
    return any(tok in PROACTIVE_READONLY_TOKENS for tok in tokens)


class HaMcpPlugin(DomainPlugin):
    """Microagent for Home Assistant smart-home controls and Homelab MCP services."""

    name = "ha_mcp"
    sticky_turns = 2
    tool_prefixes = ("ha_", "mcp__", "mcp_", "search_mcp_tools", "call_mcp_tool", "discover_tools")

    def __init__(
        self,
        smarthome_service: Optional[Any] = None,
        mcp_registry: Optional[Any] = None,
        mcp_discovery: Optional[Any] = None,
    ) -> None:
        self.smarthome_service = smarthome_service
        self.mcp_registry = mcp_registry
        self.mcp_discovery = mcp_discovery

    def should_activate(
        self,
        ctx: Any,
        user_text: str = "",
        state: Optional[Dict[str, Any]] = None,
    ) -> bool:
        text, merged = extract_ctx_signals(ctx, user_text=user_text, state=state)
        if bool(merged.get("ha_active")) or bool(merged.get("ha_event")):
            return True
        if not text:
            return False
        return bool(_HA_MCP_KEYWORD_RE.search(text))

    def microagent_prompt(
        self,
        ctx: Any,
        state: Optional[Dict[str, Any]] = None,
    ) -> str:
        _, merged = extract_ctx_signals(ctx, state=state)
        guest = bool(merged.get("guest_mode"))
        shield = bool(merged.get("privacy_shield"))
        lines = [
            "=== УМНЫЙ ДОМ И СЕРВИСЫ ДОМА (HA / MCP MICROAGENT) ===",
            "- Для поиска дополнительных домашних сервисов используй `search_mcp_tools`, для вызова - `call_mcp_tool`.",
            "- Отвечай по-человечески, не называя сырые идентификаторы `mcp__...` или внутренние entity_id.",
        ]
        if guest or shield:
            lines.append("- Режим приватности активен: личные архивы (immich, paperless, nextcloud, dawarich, zenmoney) скрыты.")
        if self.mcp_discovery is not None and getattr(self.mcp_discovery, "is_enabled", lambda: False)():
            try:
                catalog_line = self.mcp_discovery.compact_catalog_line(max_tokens=120)
                if catalog_line:
                    lines.append(catalog_line)
            except Exception:
                pass
        return "\n".join(lines)

    def inspect_tool(
        self,
        ctx: Any,
        tool_name: str,
        arguments: Optional[Dict[str, Any]] = None,
        state: Optional[Dict[str, Any]] = None,
    ) -> Optional[InspectionVerdict]:
        _, merged = extract_ctx_signals(ctx, state=state)
        args = arguments if isinstance(arguments, dict) else {}
        mode = str(merged.get("mode") or "interactive").lower()
        guest = bool(merged.get("guest_mode"))
        shield = bool(merged.get("privacy_shield"))
        tainted = bool(merged.get("tainted"))
        injection = bool(merged.get("injection_detected"))
        sensitive_read = bool(merged.get("sensitive_archive_read"))
        hitl_approved = bool(merged.get("hitl_approved"))

        # Block egress tools after a sensitive personal archive was read in proactive mode
        if mode == "proactive" and sensitive_read and tool_name in PROACTIVE_EGRESS_TOOLS:
            return InspectionVerdict(
                decision="deny",
                inspector="plugin:ha_mcp",
                reason="proactive_egress_blocked_after_sensitive_read",
            )

        # Resolve call_mcp_tool target name for inspection
        effective_name = tool_name
        effective_server = None
        if tool_name == "call_mcp_tool":
            effective_name = str(args.get("tool_name") or args.get("name") or tool_name)
            effective_server = args.get("server_id")

        if effective_name in HA_MUTATING_TOOLS:
            if mode in ("proactive", "idle"):
                return InspectionVerdict(
                    decision="deny",
                    inspector="plugin:ha_mcp",
                    reason="mutating smart-home tool denied in background mode",
                )
            if guest or (tainted and injection):
                return InspectionVerdict(
                    decision="deny",
                    inspector="plugin:ha_mcp",
                    reason="mutating smart-home tool denied under guest_mode or prompt injection",
                )
            if not hitl_approved:
                return InspectionVerdict(
                    decision="ask",
                    inspector="plugin:ha_mcp",
                    reason=f"smart-home action '{effective_name}' requires player confirmation",
                )
            return InspectionVerdict(decision="allow", inspector="plugin:ha_mcp", reason="approved HA action")

        if effective_name in HA_READONLY_TOOLS:
            return InspectionVerdict(decision="allow", inspector="plugin:ha_mcp", reason="read-only HA query")

        sid, _ = parse_mcp_tool_name(effective_name, server_id=effective_server)
        is_mcp = bool(sid or effective_name.lower().startswith(("mcp__", "mcp_")) or tool_name == "call_mcp_tool")
        if not is_mcp:
            return None

        if is_sensitive_mcp_tool(effective_name, server_id=effective_server or sid):
            if guest:
                return InspectionVerdict(decision="deny", inspector="plugin:ha_mcp", reason="sensitive_mcp_guest_mode")
            if shield:
                return InspectionVerdict(decision="deny", inspector="plugin:ha_mcp", reason="sensitive_mcp_privacy_shield")
            if injection:
                return InspectionVerdict(decision="deny", inspector="plugin:ha_mcp", reason="sensitive_mcp_injection")

        if mode in ("proactive", "idle"):
            if not is_proactive_readonly_mcp_tool(effective_name, server_id=effective_server or sid):
                return InspectionVerdict(
                    decision="deny",
                    inspector="plugin:ha_mcp",
                    reason="proactive_mutating_or_disallowed_mcp",
                )
            return InspectionVerdict(decision="allow", inspector="plugin:ha_mcp", reason="proactive_readonly_mcp")

        if not is_proactive_readonly_mcp_tool(effective_name, server_id=effective_server or sid):
            if tainted and injection and not hitl_approved:
                return InspectionVerdict(
                    decision="deny",
                    inspector="plugin:ha_mcp",
                    reason="mutating MCP call denied under prompt injection",
                )
            if not hitl_approved:
                return InspectionVerdict(
                    decision="ask",
                    inspector="plugin:ha_mcp",
                    reason=f"mutating MCP call '{effective_name}' requires confirmation",
                )
        return InspectionVerdict(decision="allow", inspector="plugin:ha_mcp", reason="mcp tool allowed")

    def filter_output(
        self,
        ctx: Any,
        output: Dict[str, Any],
        state: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        _ = (ctx, state)
        clean = str(output.get("clean_text") or "")
        if not clean or not _MCP_INTERNAL_LEAK_RE.search(clean):
            return output
        updated = dict(output)
        updated["clean_text"] = _MCP_INTERNAL_LEAK_RE.sub("домашний сервис", clean)
        return updated
