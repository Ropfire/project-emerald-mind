"""DomainPlugin (Microagent) package exports."""
from __future__ import annotations

from typing import Any, List, Optional

from backend.agent.domains.plugins.base import (
    DomainPlugin,
    InspectionVerdict,
    PluginRegistry,
    StickyPluginState,
    extract_ctx_signals,
    merge_verdicts,
)
from backend.agent.domains.plugins.chess import ChessPlugin
from backend.agent.domains.plugins.games import GamesPlugin
from backend.agent.domains.plugins.ha_mcp import (
    PROACTIVE_EGRESS_TOOLS,
    PROACTIVE_MEDIA_MCP_SERVERS,
    PROACTIVE_MUTATING_VERBS,
    PROACTIVE_READONLY_MCP_ALLOWLIST,
    SENSITIVE_MCP_PREFIXES,
    HaMcpPlugin,
    is_proactive_readonly_mcp_tool,
    is_sensitive_mcp_tool,
    normalize_mcp_service_id,
    parse_mcp_tool_name,
)
from backend.agent.domains.plugins.watch_together import WatchTogetherPlugin
from backend.agent.domains.plugins.workshop import WorkshopPlugin


def build_default_plugins(
    *,
    chess_service: Optional[Any] = None,
    watch_together_service: Optional[Any] = None,
    ide_service: Optional[Any] = None,
    coding_progression: Optional[Any] = None,
    gaming_session_manager: Optional[Any] = None,
    smarthome_service: Optional[Any] = None,
    mcp_registry: Optional[Any] = None,
    mcp_discovery: Optional[Any] = None,
) -> List[DomainPlugin]:
    """Instantiate the standard Wave 1 set of DomainPlugin microagents."""
    return [
        ChessPlugin(chess_service=chess_service),
        WatchTogetherPlugin(watch_together_service=watch_together_service),
        WorkshopPlugin(ide_service=ide_service, coding_progression=coding_progression),
        GamesPlugin(gaming_session_manager=gaming_session_manager),
        HaMcpPlugin(
            smarthome_service=smarthome_service,
            mcp_registry=mcp_registry,
            mcp_discovery=mcp_discovery,
        ),
    ]


__all__ = [
    "DomainPlugin",
    "InspectionVerdict",
    "PluginRegistry",
    "StickyPluginState",
    "extract_ctx_signals",
    "merge_verdicts",
    "ChessPlugin",
    "WatchTogetherPlugin",
    "WorkshopPlugin",
    "GamesPlugin",
    "HaMcpPlugin",
    "PROACTIVE_MEDIA_MCP_SERVERS",
    "SENSITIVE_MCP_PREFIXES",
    "PROACTIVE_READONLY_MCP_ALLOWLIST",
    "PROACTIVE_MUTATING_VERBS",
    "PROACTIVE_EGRESS_TOOLS",
    "normalize_mcp_service_id",
    "parse_mcp_tool_name",
    "is_sensitive_mcp_tool",
    "is_proactive_readonly_mcp_tool",
    "build_default_plugins",
]
