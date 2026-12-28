"""Game integrations & gaming companion microagent plugin (sticky 2 turns)."""
from __future__ import annotations

import re
from typing import Any, Dict, Optional

from backend.agent.domains.plugins.base import DomainPlugin, InspectionVerdict, extract_ctx_signals

_GAMES_KEYWORD_RE = re.compile(
    r"\b(?:"
    r"rimworld|minecraft|майнкрафт|terraria|террари\w*|factorio|факторио|satisfactory|"
    r"stardew|skyrim|скайрим|ведьмак\w*|witcher|киберпанк\w*|cyberpunk|"
    r"dota|дота|cs2|кс2|baldur|elden\s+ring|hollow\s+knight|helldivers|"
    r"игровой\s+компаньон|поиграем|в\s+игре|прохождени[ея]|босс\w*\s+в\s+игре"
    r")\b",
    re.IGNORECASE,
)


class GamesPlugin(DomainPlugin):
    """Microagent for active game companion sessions and game discussion."""

    name = "games"
    sticky_turns = 2
    tool_prefixes = ("game_", "gaming_")

    def __init__(self, gaming_session_manager: Optional[Any] = None) -> None:
        self.gaming_session_manager = gaming_session_manager

    def _active_game_name(self, merged: Dict[str, Any]) -> str:
        explicit = str(merged.get("active_game") or "").strip()
        if explicit:
            return explicit
        mgr = self.gaming_session_manager
        if mgr is not None and hasattr(mgr, "active_game"):
            val = getattr(mgr, "active_game", None)
            if callable(val):
                try:
                    val = val()
                except Exception:
                    val = None
            if val:
                return str(val).strip()
        return ""

    def should_activate(
        self,
        ctx: Any,
        user_text: str = "",
        state: Optional[Dict[str, Any]] = None,
    ) -> bool:
        text, merged = extract_ctx_signals(ctx, user_text=user_text, state=state)
        if bool(merged.get("game_active")) or bool(self._active_game_name(merged)):
            return True
        if str(merged.get("dwell_category") or "").lower() == "gaming":
            return True
        if not text:
            return False
        return bool(_GAMES_KEYWORD_RE.search(text))

    def microagent_prompt(
        self,
        ctx: Any,
        state: Optional[Dict[str, Any]] = None,
    ) -> str:
        _, merged = extract_ctx_signals(ctx, state=state)
        game_name = self._active_game_name(merged)
        fullscreen = bool(merged.get("in_fullscreen_game"))
        lines = [
            "=== ИГРОВОЙ КОМПАНЬОН (GAMES MICROAGENT) ===",
            "- Вы в игровой сессии или обсуждаете игру. Поддерживай азарт игрока как живая подруга рядом, а не вики-справочник.",
        ]
        if game_name:
            lines.append(f"- Активная игра: {game_name[:100]}")
        if fullscreen:
            lines.append("- Игрок в полноэкранной игре: отвечай максимально емко (1-2 короткие фразы), не отвлекая от экрана.")
        return "\n".join(lines)

    def inspect_tool(
        self,
        ctx: Any,
        tool_name: str,
        arguments: Optional[Dict[str, Any]] = None,
        state: Optional[Dict[str, Any]] = None,
    ) -> Optional[InspectionVerdict]:
        _ = (arguments,)
        _, merged = extract_ctx_signals(ctx, state=state)
        if bool(merged.get("in_fullscreen_game")) and str(merged.get("mode") or "").lower() == "proactive":
            if tool_name in ("ha_control_device", "ha_activate_scene", "send_meme"):
                return InspectionVerdict(
                    decision="deny",
                    inspector="plugin:games",
                    reason="non-essential proactive side-effect blocked during fullscreen game",
                )
        return None
