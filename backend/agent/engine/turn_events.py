"""Typed streaming and lifecycle events emitted by TurnEngine."""
from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Literal, Optional, Union

logger = logging.getLogger("monika.engine.events")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class TurnStarted:
    turn_id: str
    channel: str
    mode: str
    priority: str
    input_kind: str = "message"
    kind: Literal["turn_started"] = "turn_started"
    timestamp: datetime = field(default_factory=_utc_now)


@dataclass(frozen=True)
class StatusChanged:
    turn_id: str
    status: str
    detail: str = ""
    step_index: int = 0
    kind: Literal["status_changed"] = "status_changed"
    timestamp: datetime = field(default_factory=_utc_now)


@dataclass(frozen=True)
class ToolStarted:
    turn_id: str
    call_id: str
    tool_name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    step_index: int = 0
    kind: Literal["tool_started"] = "tool_started"
    timestamp: datetime = field(default_factory=_utc_now)


@dataclass(frozen=True)
class ToolFinished:
    turn_id: str
    call_id: str
    tool_name: str
    decision: str = "allow"
    is_error: bool = False
    duration_ms: float = 0.0
    error: Optional[str] = None
    inspector: str = ""
    step_index: int = 0
    kind: Literal["tool_finished"] = "tool_finished"
    timestamp: datetime = field(default_factory=_utc_now)


@dataclass(frozen=True)
class BoxReady:
    turn_id: str
    box_index: int
    text: str
    emotion: str = "smile"
    pose: Optional[str] = None
    keep: bool = False
    is_final: bool = False
    kind: Literal["box_ready"] = "box_ready"
    timestamp: datetime = field(default_factory=_utc_now)


@dataclass(frozen=True)
class TurnCompleted:
    turn_id: str
    status: str
    steps_executed: int
    tool_calls_executed: int
    pending_approvals_count: int = 0
    duration_ms: float = 0.0
    kind: Literal["turn_completed"] = "turn_completed"
    timestamp: datetime = field(default_factory=_utc_now)


@dataclass(frozen=True)
class TurnAborted:
    turn_id: str
    reason: str
    steps_executed: int = 0
    duration_ms: float = 0.0
    kind: Literal["turn_aborted"] = "turn_aborted"
    timestamp: datetime = field(default_factory=_utc_now)


TurnEvent = Union[
    TurnStarted,
    StatusChanged,
    ToolStarted,
    ToolFinished,
    BoxReady,
    TurnCompleted,
    TurnAborted,
]

EventSink = Callable[[TurnEvent], Union[Awaitable[None], None]]


async def emit_event(sink: Optional[EventSink], event: TurnEvent) -> None:
    """Safely dispatch a TurnEvent to a sync or async EventSink."""
    if sink is None:
        return
    try:
        res = sink(event)
        if inspect.isawaitable(res):
            await res
    except Exception as exc:
        logger.debug("EventSink error on %s: %s", event.kind, exc)
