"""Unified Tasks package: StageCapabilities presets, contract helpers, Interactive, Proactive, and IdleScheduler."""
from __future__ import annotations

import inspect
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional

try:
    from backend.agent.engine.turn_context import (
        StageCapabilities,
        TurnContext,
        TurnInput,
        TurnPolicy,
        TurnResult,
    )
except ImportError:  # Standalone fallback prior to parallel engine builder merge

    @dataclass(frozen=True)
    class StageCapabilities:  # type: ignore[no-redef]
        supports_boxes: bool = True
        supports_mas_actions: bool = True
        supports_emoji: bool = False
        supports_stickers: bool = False
        max_box_chars: int = 180
        max_bubbles: Optional[int] = None

    @dataclass(frozen=True)
    class TurnPolicy:  # type: ignore[no-redef]
        mode: Literal["interactive", "proactive", "idle"] = "interactive"
        channel: str = "mas"
        priority: Literal["high", "normal", "low"] = "normal"
        structured_dialogue: bool = False
        max_steps: int = 3
        max_tool_calls: int = 5
        allow_memory_write: bool = True

    @dataclass(frozen=True)
    class TurnContext:  # type: ignore[no-redef]
        turn_id: str
        policy: TurnPolicy
        capabilities: StageCapabilities
        budget_profile: Any = None
        privacy_flags: Dict[str, Any] = field(default_factory=dict)
        created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @dataclass(frozen=True)
    class TurnInput:  # type: ignore[no-redef]
        text: str = ""
        kind: str = "text"
        player_name: Optional[str] = None
        affection: Optional[float] = None
        location: str = "spaceroom"
        image_data_uris: tuple[str, ...] = ()
        metadata: Dict[str, Any] = field(default_factory=dict)

    @dataclass(frozen=True)
    class TurnResult:  # type: ignore[no-redef]
        status: str = "ok"
        response: str = ""
        raw_response: str = ""
        expression: str = "1eua"
        emotion: str = "smile"
        segments: List[Dict[str, Any]] = field(default_factory=list)
        actions: List[str] = field(default_factory=list)
        tools_used: List[str] = field(default_factory=list)
        triggers: List[Dict[str, str]] = field(default_factory=list)
        await_input: bool = False
        pending_approvals: List[Dict[str, Any]] = field(default_factory=list)
        aborted_reason: Optional[str] = None
        steps_executed: int = 0
        trace_id: str = ""
        message_id: str = ""
        bubbles: List[str] = field(default_factory=list)
        metadata: Dict[str, Any] = field(default_factory=dict)


def _make_capabilities(
    *,
    supports_boxes: bool,
    supports_mas_actions: bool,
    supports_emoji: bool,
    supports_stickers: bool,
    max_box_chars: int,
    max_bubbles: Optional[int] = None,
) -> StageCapabilities:
    kwargs: Dict[str, Any] = {
        "supports_boxes": supports_boxes,
        "supports_mas_actions": supports_mas_actions,
        "supports_emoji": supports_emoji,
        "supports_stickers": supports_stickers,
        "max_box_chars": max_box_chars,
    }
    if is_dataclass(StageCapabilities) and any(f.name == "max_bubbles" for f in fields(StageCapabilities)):
        kwargs["max_bubbles"] = max_bubbles
    return StageCapabilities(**kwargs)


# Canonical per-channel stage capabilities.
# Telegram explicitly uses max_bubbles=None for dynamic multi-bubble splitting without a hard 3-bubble cap (C48).
CHANNEL_CAPABILITIES: Dict[str, StageCapabilities] = {
    "mas": _make_capabilities(
        supports_boxes=True,
        supports_mas_actions=True,
        supports_emoji=False,
        supports_stickers=False,
        max_box_chars=180,
        max_bubbles=None,
    ),
    "spaceroom": _make_capabilities(
        supports_boxes=True,
        supports_mas_actions=True,
        supports_emoji=False,
        supports_stickers=False,
        max_box_chars=180,
        max_bubbles=None,
    ),
    "telegram": _make_capabilities(
        supports_boxes=True,
        supports_mas_actions=False,
        supports_emoji=True,
        supports_stickers=True,
        max_box_chars=180,
        max_bubbles=None,
    ),
    "dashboard": _make_capabilities(
        supports_boxes=False,
        supports_mas_actions=False,
        supports_emoji=True,
        supports_stickers=False,
        max_box_chars=4000,
        max_bubbles=None,
    ),
    "android_screen": _make_capabilities(
        supports_boxes=True,
        supports_mas_actions=False,
        supports_emoji=True,
        supports_stickers=False,
        max_box_chars=240,
        max_bubbles=None,
    ),
    "idle": _make_capabilities(
        supports_boxes=False,
        supports_mas_actions=False,
        supports_emoji=False,
        supports_stickers=False,
        max_box_chars=1500,
        max_bubbles=1,
    ),
}


def get_stage_capabilities(channel: str) -> StageCapabilities:
    """Resolve frozen StageCapabilities for a given channel name."""
    key = str(channel or "mas").strip().lower()
    return CHANNEL_CAPABILITIES.get(key, CHANNEL_CAPABILITIES["mas"])


def build_turn_input(
    text: str,
    *,
    kind: str = "text",
    player_name: Optional[str] = None,
    affection: Optional[float] = None,
    location: str = "spaceroom",
    image_data_uris: Optional[List[str]] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> TurnInput:
    """Construct TurnInput defensively matching whichever optional fields TurnInput exposes."""
    full_meta: Dict[str, Any] = dict(metadata or {})
    if player_name is not None:
        full_meta.setdefault("player_name", player_name)
    if affection is not None:
        full_meta.setdefault("affection", affection)
    full_meta.setdefault("location", location)
    full_meta.setdefault("kind", kind)
    if image_data_uris:
        full_meta.setdefault("image_data_uris", list(image_data_uris))

    try:
        params = set(inspect.signature(TurnInput).parameters.keys())
    except (TypeError, ValueError):
        params = {"text", "kind", "metadata"}

    candidate: Dict[str, Any] = {
        "text": str(text or ""),
        "message": str(text or ""),
        "kind": kind,
        "player_name": player_name,
        "affection": affection,
        "location": location,
        "image_data_uris": tuple(image_data_uris or ()),
        "images": tuple(image_data_uris or ()),
        "metadata": full_meta,
        "context": full_meta,
        "extra": full_meta,
    }
    accepted = {k: v for k, v in candidate.items() if k in params}
    if "text" not in accepted and "message" in params:
        accepted["message"] = str(text or "")
    return TurnInput(**accepted)


def build_turn_result(
    *,
    status: str = "ok",
    response: str = "",
    raw_response: str = "",
    expression: str = "1eua",
    emotion: str = "smile",
    segments: Optional[List[Dict[str, Any]]] = None,
    actions: Optional[List[str]] = None,
    tools_used: Optional[List[str]] = None,
    triggers: Optional[List[Dict[str, str]]] = None,
    await_input: bool = False,
    pending_approvals: Optional[List[Dict[str, Any]]] = None,
    aborted_reason: Optional[str] = None,
    steps_executed: int = 0,
    trace_id: str = "",
    message_id: str = "",
    bubbles: Optional[List[str]] = None,
    metadata: Optional[Dict[str, Any]] = None,
    turn_id: str = "",
) -> TurnResult:
    """Construct TurnResult defensively matching whichever field names TurnResult defines."""
    seg_list = list(segments or [])
    act_list = list(actions or [])
    tool_list = list(tools_used or [])
    trig_list = list(triggers or [])
    appr_list = list(pending_approvals or [])
    bub_list = list(bubbles or [])
    meta_dict = dict(metadata or {})

    candidate: Dict[str, Any] = {
        "turn_id": turn_id,
        "status": status,
        "response": response,
        "text": response,
        "output": response,
        "output_text": response,
        "final_text": response,
        "clean_text": response,
        "content": response,
        "raw_response": raw_response or response,
        "raw_text": raw_response or response,
        "expression": expression,
        "emotion": emotion,
        "segments": seg_list,
        "boxes": seg_list,
        "actions": act_list,
        "tools_used": tool_list,
        "triggers": trig_list,
        "await_input": await_input,
        "pending_approvals": appr_list,
        "aborted_reason": aborted_reason,
        "abort_reason": aborted_reason,
        "steps_executed": steps_executed,
        "steps": steps_executed,
        "trace_id": trace_id,
        "message_id": message_id,
        "bubbles": bub_list,
        "metadata": meta_dict,
        "extra": meta_dict,
    }
    try:
        sig = inspect.signature(TurnResult)
        accepted: Dict[str, Any] = {}
        for pname, param in sig.parameters.items():
            if pname in candidate:
                accepted[pname] = candidate[pname]
            elif param.default is inspect.Parameter.empty:
                accepted[pname] = None
        return TurnResult(**accepted)
    except (TypeError, ValueError):
        return TurnResult(status=status, aborted_reason=aborted_reason)  # type: ignore[call-arg]


def read_result_text(result: Any) -> str:
    """Extract clean output text from a TurnResult or dict."""
    if isinstance(result, dict):
        for key in ("response", "text", "output", "output_text", "final_text", "clean_text", "content"):
            val = result.get(key)
            if isinstance(val, str) and val:
                return val
        return ""
    for attr in ("response", "text", "output", "output_text", "final_text", "clean_text", "content"):
        val = getattr(result, attr, None)
        if isinstance(val, str) and val:
            return val
    return ""


def result_to_legacy_dict(result: Any, *, suppressed: bool = False, preempted: bool = False) -> Dict[str, Any]:
    """Convert TurnResult into the legacy API response dict shape for seamless router cutover."""
    if isinstance(result, dict):
        out = dict(result)
        if suppressed:
            out["suppressed"] = True
        if preempted:
            out["preempted"] = True
        return out
    meta = getattr(result, "metadata", None) or {}
    segs = list(getattr(result, "segments", None) or getattr(result, "dialogues", None) or meta.get("segments") or [])
    payload: Dict[str, Any] = {
        "response": read_result_text(result),
        "expression": str(getattr(result, "expression", None) or meta.get("expression") or "1eua"),
        "segments": segs,
        "actions": list(getattr(result, "actions", None) or meta.get("actions") or []),
        "tools_used": list(getattr(result, "tools_used", None) or meta.get("tools_used") or []),
        "emotion": str(getattr(result, "emotion", None) or meta.get("emotion") or "smile"),
        "triggers": list(getattr(result, "triggers", None) or meta.get("triggers") or []),
        "await_input": bool(getattr(result, "await_input", False) or meta.get("await_input", False)),
        "message_id": str(getattr(result, "message_id", None) or meta.get("message_id") or ""),
        "raw_response": str(getattr(result, "raw_response", None) or meta.get("raw_response") or ""),
        "trace_id": str(getattr(result, "trace_id", None) or meta.get("trace_id") or ""),
        "pending_approvals": list(getattr(result, "pending_approvals", None) or meta.get("pending_approvals") or []),
        "milestone_affection_gain": int(meta.get("milestone_affection_gain", 0) or 0),
        "bubbles": list(getattr(result, "bubbles", None) or meta.get("bubbles") or []),
    }
    aborted = getattr(result, "abort_reason", None) or getattr(result, "aborted_reason", None)
    is_suppressed = suppressed or bool(meta.get("suppressed")) or aborted == "preempted_by_interactive"
    if is_suppressed:
        payload["suppressed"] = True
        sup_reason = str(meta.get("suppressed_reason") or meta.get("reason") or aborted or "").strip()
        if sup_reason:
            payload["suppressed_reason"] = sup_reason
    retry_after = meta.get("retry_after_sec")
    if retry_after is not None and not isinstance(retry_after, bool):
        try:
            payload["retry_after_sec"] = max(0, int(retry_after))
        except (TypeError, ValueError):
            pass
    if preempted or bool(meta.get("preempted")) or aborted == "preempted_by_interactive":
        payload["preempted"] = True
    return payload


from backend.agent.tasks.idle_scheduler import IdleScheduler, ToggleIdleRequest, idle_router  # noqa: E402
from backend.agent.tasks.interactive_task import InteractiveTask  # noqa: E402
from backend.agent.tasks.proactive_task import ProactiveTask  # noqa: E402

__all__ = [
    "StageCapabilities",
    "TurnPolicy",
    "TurnContext",
    "TurnInput",
    "TurnResult",
    "CHANNEL_CAPABILITIES",
    "get_stage_capabilities",
    "build_turn_input",
    "build_turn_result",
    "read_result_text",
    "result_to_legacy_dict",
    "InteractiveTask",
    "ProactiveTask",
    "IdleScheduler",
    "ToggleIdleRequest",
    "idle_router",
]
