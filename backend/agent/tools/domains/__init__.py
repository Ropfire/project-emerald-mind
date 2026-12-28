"""8 modular tool domain exports for Wave 1 ToolRouter."""
from __future__ import annotations

from typing import List

from backend.agent.tools.base import BaseToolset
from backend.agent.tools.domains.lifekit_tools import LifeKitToolset
from backend.agent.tools.domains.mas_tools import MasToolset
from backend.agent.tools.domains.mcp_bridge import McpBridgeToolset
from backend.agent.tools.domains.memory_tools import MemoryToolset
from backend.agent.tools.domains.music_tools import MusicToolset
from backend.agent.tools.domains.perception_tools import PerceptionToolset
from backend.agent.tools.domains.sandbox_tools import SandboxToolset
from backend.agent.tools.domains.web_tools import WebToolset


def build_all_domain_toolsets() -> List[BaseToolset]:
    """Instantiate all 8 active tool domain toolsets in canonical order."""
    return [
        MemoryToolset(),
        MasToolset(),
        MusicToolset(),
        WebToolset(),
        LifeKitToolset(),
        PerceptionToolset(),
        SandboxToolset(),
        McpBridgeToolset(),
    ]


__all__ = [
    "LifeKitToolset",
    "MasToolset",
    "McpBridgeToolset",
    "MemoryToolset",
    "MusicToolset",
    "PerceptionToolset",
    "SandboxToolset",
    "WebToolset",
    "build_all_domain_toolsets",
]
