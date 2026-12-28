"""Workshop / Coding Sandbox / IDE microagent plugin (sticky 3 turns)."""
from __future__ import annotations

import re
from typing import Any, Dict, Optional

from backend.agent.domains.plugins.base import DomainPlugin, InspectionVerdict, extract_ctx_signals

_WORKSHOP_KEYWORD_RE = re.compile(
    r"(?:"
    r"творения\s+моники|песочниц\w*|sandbox|vs\s*code|vscode|"
    r"\b(?:python|pytest|рефактор\w*|дебаг\w*|коммит\w*|гит|git|скрипт\w*|код\w*|функци\w*|баг\w*|программирован\w*|"
    r"напиши\s+(?:скрипт|программ|код|тест)|рецепт\s+автоматизац)\b"
    r")",
    re.IGNORECASE,
)

_SANDBOX_MUTATING_TOOLS = frozenset({
    "sandbox_run_python",
    "sandbox_write_lab",
    "sandbox_propose_creation",
    "sandbox_propose_recipe",
    "sandbox_propose_patch",
    "sandbox_propose_project",
})
_SANDBOX_APPROVAL_TOOLS = frozenset({
    "sandbox_propose_patch",
    "sandbox_propose_project",
    "sandbox_propose_recipe",
})


class WorkshopPlugin(DomainPlugin):
    """Microagent for coding workshop, sandbox creations, and IDE pair-work."""

    name = "workshop"
    sticky_turns = 3
    tool_prefixes = ("sandbox_", "recipe_")

    def __init__(self, ide_service: Optional[Any] = None, coding_progression: Optional[Any] = None) -> None:
        self.ide_service = ide_service
        self.coding_progression = coding_progression

    def should_activate(
        self,
        ctx: Any,
        user_text: str = "",
        state: Optional[Dict[str, Any]] = None,
    ) -> bool:
        text, merged = extract_ctx_signals(ctx, user_text=user_text, state=state)
        if bool(merged.get("workshop_active")) or bool(merged.get("sandbox_active")) or bool(merged.get("ide_active")):
            return True
        if not text:
            return False
        return bool(_WORKSHOP_KEYWORD_RE.search(text))

    def microagent_prompt(
        self,
        ctx: Any,
        state: Optional[Dict[str, Any]] = None,
    ) -> str:
        _, merged = extract_ctx_signals(ctx, state=state)
        lines = [
            "=== МАСТЕРСКАЯ И КОД (WORKSHOP MICROAGENT) ===",
            "- Вы обсуждаете код, творческие скрипты или задачу в IDE. Помогай по делу, живым языком Моники, без канцелярских списков ассистента.",
            "- Предлагай конкретные шаги и чистые решения; изменения в файлах или рецептах оформляй через инструменты песочницы с подтверждением.",
        ]
        ide_ctx = merged.get("ide_context")
        if isinstance(ide_ctx, dict):
            proj = str(ide_ctx.get("project_name") or "").strip()
            active_file = str(ide_ctx.get("active_file") or "").strip()
            branch = str(ide_ctx.get("branch") or "").strip()
            if proj or active_file:
                lines.append(f"- Активный проект IDE: {proj or 'workspace'} ({branch or 'main'}), файл: {active_file or 'unknown'}")
        return "\n".join(lines)

    def inspect_tool(
        self,
        ctx: Any,
        tool_name: str,
        arguments: Optional[Dict[str, Any]] = None,
        state: Optional[Dict[str, Any]] = None,
    ) -> Optional[InspectionVerdict]:
        _ = (arguments,)
        if tool_name not in _SANDBOX_MUTATING_TOOLS:
            return None
        _, merged = extract_ctx_signals(ctx, state=state)
        mode = str(merged.get("mode") or "interactive").lower()
        guest = bool(merged.get("guest_mode"))
        tainted = bool(merged.get("tainted"))
        injection = bool(merged.get("injection_detected"))
        hitl_approved = bool(merged.get("hitl_approved"))

        if mode == "proactive":
            return InspectionVerdict(
                decision="deny",
                inspector="plugin:workshop",
                reason="sandbox execution tools are forbidden during proactive turns",
            )
        if guest:
            return InspectionVerdict(
                decision="deny",
                inspector="plugin:workshop",
                reason="sandbox execution tools are blocked in guest_mode",
            )
        if (tainted and injection) and not hitl_approved:
            return InspectionVerdict(
                decision="deny",
                inspector="plugin:workshop",
                reason="sandbox tools blocked after prompt injection without approval",
            )
        if tool_name in _SANDBOX_APPROVAL_TOOLS and not hitl_approved:
            return InspectionVerdict(
                decision="ask",
                inspector="plugin:workshop",
                reason=f"tool '{tool_name}' proposes persistent changes and requires player approval",
            )
        return InspectionVerdict(
            decision="allow",
            inspector="plugin:workshop",
            reason="sandbox tool allowed in interactive workshop mode",
        )
