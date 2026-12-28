"""Base DomainPlugin (Microagent) contract and sticky activation registry."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Literal, Optional, Sequence, Tuple

try:
    from backend.agent.tools.inspectors import InspectionVerdict
except ImportError:  # Standalone fallback prior to parallel tools module integration

    @dataclass(frozen=True)
    class InspectionVerdict:  # type: ignore[no-redef]
        decision: Literal["allow", "ask", "deny"]
        inspector: str
        reason: str = ""


_DECISION_RANK: Dict[str, int] = {"allow": 0, "ask": 1, "deny": 2}


def merge_verdicts(verdicts: Iterable[Optional[InspectionVerdict]]) -> Optional[InspectionVerdict]:
    """Combine plugin verdicts enforcing strict Deny > Ask > Allow precedence."""
    best: Optional[InspectionVerdict] = None
    best_rank = -1
    for verdict in verdicts:
        if verdict is None:
            continue
        rank = _DECISION_RANK.get(str(verdict.decision).lower(), 0)
        if rank > best_rank:
            best = verdict
            best_rank = rank
            if best_rank >= 2:
                return best
    return best


def extract_ctx_signals(
    ctx: Any,
    user_text: str = "",
    state: Optional[Dict[str, Any]] = None,
) -> Tuple[str, Dict[str, Any]]:
    """Extract lowercase user text and merged runtime state from TurnContext or test stub."""
    merged_state: Dict[str, Any] = {}
    if isinstance(ctx, dict):
        merged_state.update(ctx)
    elif ctx is not None:
        for attr in ("metadata", "state", "privacy_flags", "extra", "context"):
            val = getattr(ctx, attr, None)
            if isinstance(val, dict):
                merged_state.update(val)
        for flag in (
            "chess_active",
            "chess_state",
            "watch_together_active",
            "wt_session",
            "video_title",
            "workshop_active",
            "sandbox_active",
            "ide_active",
            "ide_context",
            "game_active",
            "in_fullscreen_game",
            "dwell_category",
            "ha_active",
            "ha_event",
            "mcp_enabled",
            "channel",
            "location",
            "mode",
            "tainted",
            "injection_detected",
            "sensitive_archive_read",
            "guest_mode",
            "privacy_shield",
            "hitl_approved",
            "smarthome_enabled",
            "active_game",
            "video_id",
            "tab_id",
        ):
            if hasattr(ctx, flag):
                merged_state[flag] = getattr(ctx, flag)
        policy = getattr(ctx, "policy", None)
        if policy is not None:
            for p_attr in ("mode", "channel", "priority"):
                if hasattr(policy, p_attr):
                    merged_state.setdefault(p_attr, getattr(policy, p_attr))

    if isinstance(state, dict):
        merged_state.update(state)

    resolved_text = str(user_text or "").strip()
    if not resolved_text and ctx is not None:
        if isinstance(ctx, dict):
            resolved_text = str(ctx.get("text") or ctx.get("user_text") or ctx.get("message") or "").strip()
        else:
            for t_attr in ("text", "user_text", "message"):
                cand = getattr(ctx, t_attr, None)
                if isinstance(cand, str) and cand.strip():
                    resolved_text = cand.strip()
                    break
    if not resolved_text:
        resolved_text = str(merged_state.get("text") or merged_state.get("user_text") or "").strip()

    return resolved_text, merged_state


class DomainPlugin(ABC):
    """Optional domain microagent with keyword/state activation, sticky TTL, and hooks."""

    name: str = "base"
    sticky_turns: int = 2
    keywords: Tuple[str, ...] = ()
    tool_prefixes: Tuple[str, ...] = ()

    @abstractmethod
    def should_activate(
        self,
        ctx: Any,
        user_text: str = "",
        state: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Return True if this domain microagent should activate on the current turn."""

    @abstractmethod
    def microagent_prompt(
        self,
        ctx: Any,
        state: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Return a concise domain instruction block injected into the dynamic [Context] tail."""

    def inspect_tool(
        self,
        ctx: Any,
        tool_name: str,
        arguments: Optional[Dict[str, Any]] = None,
        state: Optional[Dict[str, Any]] = None,
    ) -> Optional[InspectionVerdict]:
        """Optional domain-level tool inspection hook; return None to defer."""
        _ = (ctx, tool_name, arguments, state)
        return None

    def filter_output(
        self,
        ctx: Any,
        output: Dict[str, Any],
        state: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Optional domain-level post-filter on parsed output payload."""
        _ = (ctx, state)
        return output


@dataclass
class StickyPluginState:
    """Tracks remaining sticky turns per (session_key, plugin_name)."""

    remaining: Dict[Tuple[str, str], int] = field(default_factory=dict)

    def refresh(self, session_key: str, plugin_name: str, ttl: int) -> None:
        turns = max(1, min(3, int(ttl)))
        self.remaining[(session_key, plugin_name)] = turns

    def consume_if_sticky(self, session_key: str, plugin_name: str) -> bool:
        key = (session_key, plugin_name)
        left = self.remaining.get(key, 0)
        if left <= 0:
            self.remaining.pop(key, None)
            return False
        if left == 1:
            self.remaining.pop(key, None)
        else:
            self.remaining[key] = left - 1
        return True

    def get_remaining(self, session_key: str, plugin_name: str) -> int:
        return self.remaining.get((session_key, plugin_name), 0)

    def reset_session(self, session_key: str) -> None:
        to_delete = [k for k in self.remaining if k[0] == session_key]
        for k in to_delete:
            del self.remaining[k]


class PluginRegistry:
    """Manages DomainPlugin registration, sticky activation (2-3 turns), and hook fan-out."""

    def __init__(self, plugins: Optional[Sequence[DomainPlugin]] = None) -> None:
        self._plugins: List[DomainPlugin] = []
        self._by_name: Dict[str, DomainPlugin] = {}
        self._sticky = StickyPluginState()
        for plugin in plugins or ():
            self.register(plugin)

    def register(self, plugin: DomainPlugin) -> None:
        name = str(getattr(plugin, "name", "") or "").strip()
        if not name:
            raise ValueError("DomainPlugin must define a non-empty name")
        if name in self._by_name:
            self._plugins = [p for p in self._plugins if p.name != name]
        self._plugins.append(plugin)
        self._by_name[name] = plugin

    def get(self, name: str) -> Optional[DomainPlugin]:
        return self._by_name.get(name)

    @property
    def plugins(self) -> Tuple[DomainPlugin, ...]:
        return tuple(self._plugins)

    def sticky_remaining(self, plugin_name: str, session_key: str = "default") -> int:
        return self._sticky.get_remaining(session_key, plugin_name)

    def reset_session(self, session_key: str = "default") -> None:
        self._sticky.reset_session(session_key)

    def resolve_active(
        self,
        ctx: Any,
        *,
        user_text: str = "",
        state: Optional[Dict[str, Any]] = None,
        session_key: str = "default",
    ) -> List[DomainPlugin]:
        """Activate matching plugins and keep previously triggered plugins sticky for 2-3 turns."""
        active: List[DomainPlugin] = []
        for plugin in self._plugins:
            triggered = False
            try:
                triggered = bool(plugin.should_activate(ctx, user_text=user_text, state=state))
            except TypeError:
                triggered = bool(plugin.should_activate(ctx))
            if triggered:
                self._sticky.refresh(session_key, plugin.name, plugin.sticky_turns)
                active.append(plugin)
            elif self._sticky.consume_if_sticky(session_key, plugin.name):
                active.append(plugin)
        return active

    def collect_prompts(
        self,
        ctx: Any,
        active_plugins: Sequence[DomainPlugin],
        *,
        state: Optional[Dict[str, Any]] = None,
    ) -> List[Tuple[str, str]]:
        blocks: List[Tuple[str, str]] = []
        for plugin in active_plugins:
            try:
                prompt = plugin.microagent_prompt(ctx, state=state)
            except TypeError:
                prompt = plugin.microagent_prompt(ctx)
            cleaned = str(prompt or "").strip()
            if cleaned:
                blocks.append((plugin.name, cleaned))
        return blocks

    def inspect_tool(
        self,
        ctx: Any,
        active_plugins: Sequence[DomainPlugin],
        tool_name: str,
        arguments: Optional[Dict[str, Any]] = None,
        *,
        state: Optional[Dict[str, Any]] = None,
    ) -> Optional[InspectionVerdict]:
        verdicts: List[Optional[InspectionVerdict]] = []
        for plugin in active_plugins:
            try:
                verdict = plugin.inspect_tool(ctx, tool_name, arguments=arguments, state=state)
            except TypeError:
                verdict = plugin.inspect_tool(ctx, tool_name, arguments)
            verdicts.append(verdict)
        return merge_verdicts(verdicts)

    def apply_output_filters(
        self,
        ctx: Any,
        active_plugins: Sequence[DomainPlugin],
        output: Dict[str, Any],
        *,
        state: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        current = dict(output)
        for plugin in active_plugins:
            try:
                updated = plugin.filter_output(ctx, current, state=state)
            except TypeError:
                updated = plugin.filter_output(ctx, current)
            if isinstance(updated, dict):
                current = updated
        return current

    filter_outputs = apply_output_filters
