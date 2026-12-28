"""SpeechArbiter: HIGH > NORMAL > LOW priority arbitration, music ducking, and music:stop safety."""
from __future__ import annotations

import asyncio
import heapq
import inspect
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, AsyncIterator, Callable, Literal, Optional

logger = logging.getLogger("monika.engine.speech_arbiter")


class SpeechPriority(IntEnum):
    """Speech priority levels ordered HIGH > NORMAL > LOW."""

    HIGH = 10
    NORMAL = 5
    LOW = 0

    def to_header_value(self) -> Literal["high", "normal", "low"]:
        if self >= SpeechPriority.HIGH:
            return "high"
        if self >= SpeechPriority.NORMAL:
            return "normal"
        return "low"

    @classmethod
    def from_header(cls, raw: Optional[str], *, default: "SpeechPriority" = NORMAL) -> "SpeechPriority":
        val = str(raw or "").strip().lower()
        if val == "high":
            return cls.HIGH
        if val == "normal":
            return cls.NORMAL
        if val == "low":
            return cls.LOW
        return default


class SpeechPreemptedError(RuntimeError):
    """Raised when a lower-priority speech acquisition is preempted before starting."""

    def __init__(self, turn_id: str, priority: SpeechPriority) -> None:
        super().__init__(f"Speech turn '{turn_id}' ({priority.name}) preempted by higher priority")
        self.turn_id = turn_id
        self.priority = priority


@dataclass
class SpeechHandle:
    """Tracks lifecycle and cancellation state for a registered or active speech task."""

    turn_id: str
    priority: SpeechPriority
    created_at: float = field(default_factory=time.monotonic)
    cancelled: bool = False
    active: bool = False
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    _on_cancel: Optional[Callable[[], Any]] = field(default=None, repr=False)

    def cancel(self) -> bool:
        """Idempotently cancel this speech handle and trigger its callback once."""
        if self.cancelled:
            return False
        self.cancelled = True
        self.cancel_event.set()
        if callable(self._on_cancel):
            try:
                res = self._on_cancel()
                if inspect.isawaitable(res):
                    try:
                        asyncio.get_running_loop().create_task(res)
                    except RuntimeError:
                        pass
            except Exception as exc:
                logger.debug("SpeechHandle on_cancel callback failed for %s: %s", self.turn_id, exc)
        return True


@dataclass(order=True)
class _Waiter:
    neg_priority: int
    seq: int
    handle: SpeechHandle = field(compare=False)
    ready: asyncio.Future[None] = field(compare=False)


class SpeechArbiter:
    """
    Coordinates exclusive speech synthesis/playback across live chat, streaming boxes,
    Watch-Together, proactive audio, and external room music (Navidrome/SubWave).
    """

    def __init__(
        self,
        *,
        room_music: Optional[Any] = None,
        duck_fn: Optional[Callable[[bool], Any]] = None,
        stop_fn: Optional[Callable[[], Any]] = None,
    ) -> None:
        self._handles: dict[str, SpeechHandle] = {}
        self._protected_turns: dict[str, int] = {}
        self._waiters: list[_Waiter] = []
        self._seq: int = 0
        self._current_speaker: Optional[SpeechHandle] = None
        self._duck_depth: int = 0
        self.music_ducked: bool = False

        self._room_music: Optional[Any] = None
        self._duck_fn: Optional[Callable[[bool], Any]] = None
        self._stop_fn: Optional[Callable[[], Any]] = None
        self.bind_room_music(room_music=room_music, duck_fn=duck_fn, stop_fn=stop_fn)

    def bind_room_music(
        self,
        room_music: Optional[Any] = None,
        *,
        duck_fn: Optional[Callable[[bool], Any]] = None,
        stop_fn: Optional[Callable[[], Any]] = None,
    ) -> None:
        """Bind RoomMusicService and/or explicit duck/stop callbacks."""
        if room_music is not None:
            self._room_music = room_music
        if duck_fn is not None:
            self._duck_fn = duck_fn
        if stop_fn is not None:
            self._stop_fn = stop_fn

    def register(
        self,
        turn_id: str,
        priority: SpeechPriority,
        *,
        on_cancel: Optional[Callable[[], Any]] = None,
    ) -> SpeechHandle:
        """Register a speech producer so higher-priority arrivals can preempt it."""
        handle = SpeechHandle(turn_id=str(turn_id), priority=SpeechPriority(priority), _on_cancel=on_cancel)
        self._handles[handle.turn_id] = handle
        return handle

    def unregister(self, turn_id: str) -> None:
        self._handles.pop(str(turn_id), None)
        self._protected_turns.pop(str(turn_id), None)

    def cancel_lower_than(
        self,
        priority: SpeechPriority,
        *,
        exclude_turn_id: Optional[str] = None,
    ) -> list[str]:
        """Cancel all unprotected registered/waiting handles with strictly lower priority."""
        threshold = SpeechPriority(priority)
        cancelled_ids: list[str] = []
        for tid, handle in list(self._handles.items()):
            if exclude_turn_id is not None and tid == exclude_turn_id:
                continue
            if handle.priority < threshold and not self._is_protected(tid):
                if handle.cancel():
                    cancelled_ids.append(tid)

        # Wake any cancelled waiters immediately so they do not hang.
        for waiter in list(self._waiters):
            if waiter.handle.cancelled and not waiter.ready.done():
                waiter.ready.set_exception(SpeechPreemptedError(waiter.handle.turn_id, waiter.handle.priority))
        return cancelled_ids

    def _is_protected(self, turn_id: str) -> bool:
        return self._protected_turns.get(turn_id, 0) > 0

    def duck_music(self, active: bool) -> bool:
        """Set room_music ducking state without ever stopping playback."""
        target = bool(active)
        self.music_ducked = target
        if callable(self._duck_fn):
            self._duck_fn(target)
        elif self._room_music is not None and hasattr(self._room_music, "set_ducked"):
            self._room_music.set_ducked(target)
        return self.music_ducked

    def handle_mas_music_action(self, action: str) -> dict[str, Any]:
        """
        Handle MAS music control actions safely (KNOWN_LANDMINES #11).
        MAS `music:stop` ONLY stops built-in MAS piano and NEVER stops external room_music.
        Only an explicit `room_music:stop` stops the external room player.
        """
        raw = str(action or "").strip().lower()
        if raw.startswith("[action:") and raw.endswith("]"):
            raw = raw[len("[action:") : -1].strip()

        if raw in ("music:stop", "mas:music:stop", "stop_piano", "piano:stop"):
            return {
                "action": raw,
                "room_music_stopped": False,
                "mas_piano_only": True,
            }

        if raw in ("room_music:stop", "external_music:stop"):
            if callable(self._stop_fn):
                self._stop_fn()
            elif self._room_music is not None and hasattr(self._room_music, "stop"):
                self._room_music.stop()
            self.music_ducked = False
            return {
                "action": raw,
                "room_music_stopped": True,
                "mas_piano_only": False,
            }

        return {
            "action": raw,
            "room_music_stopped": False,
            "mas_piano_only": False,
        }

    @asynccontextmanager
    async def hold_interruptions(self, turn_id: str) -> AsyncIterator[None]:
        """Temporarily shield a turn_id from preemption during a critical short phrase."""
        tid = str(turn_id)
        self._protected_turns[tid] = self._protected_turns.get(tid, 0) + 1
        try:
            yield
        finally:
            remaining = self._protected_turns.get(tid, 1) - 1
            if remaining <= 0:
                self._protected_turns.pop(tid, None)
            else:
                self._protected_turns[tid] = remaining

    @asynccontextmanager
    async def acquire_speech(
        self,
        priority: SpeechPriority,
        turn_id: str,
        *,
        duck_music: bool = True,
        on_cancel: Optional[Callable[[], Any]] = None,
        preempt_all_lower: bool = False,
    ) -> AsyncIterator[SpeechHandle]:
        """
        Acquire exclusive speech slot in priority order (HIGH > NORMAL > LOW).
        Preempts LOW background handles automatically (or all strictly lower handles
        when preempt_all_lower=True), overtakes lower priorities in the wait heap,
        and manages room music ducking.
        """
        prio = SpeechPriority(priority)
        tid = str(turn_id)
        handle = self._handles.get(tid)
        if handle is None or handle.cancelled:
            handle = self.register(tid, prio, on_cancel=on_cancel)
        else:
            handle.priority = prio
            if on_cancel is not None:
                handle._on_cancel = on_cancel

        preempt_threshold = prio if preempt_all_lower else SpeechPriority(min(int(prio), int(SpeechPriority.NORMAL)))
        self.cancel_lower_than(preempt_threshold, exclude_turn_id=tid)

        # Acquire slot immediately if idle, else wait in priority heap with atomic handoff.
        if self._current_speaker is None:
            self._current_speaker = handle
        else:
            loop = asyncio.get_running_loop()
            ready: asyncio.Future[None] = loop.create_future()
            self._seq += 1
            waiter = _Waiter(neg_priority=-int(prio), seq=self._seq, handle=handle, ready=ready)
            heapq.heappush(self._waiters, waiter)
            try:
                await ready
            except BaseException:
                handle.cancel()
                self._handles.pop(tid, None)
                if self._current_speaker is handle:
                    self._current_speaker = None
                    self._wake_next_waiter()
                raise

        if handle.cancelled:
            if self._current_speaker is handle:
                self._current_speaker = None
            self._handles.pop(tid, None)
            self._wake_next_waiter()
            raise SpeechPreemptedError(tid, prio)

        handle.active = True
        did_duck = False
        if duck_music:
            self._duck_depth += 1
            did_duck = True
            if self._duck_depth == 1:
                self.duck_music(True)

        try:
            yield handle
        finally:
            handle.active = False
            if self._current_speaker is handle:
                self._current_speaker = None
            self._handles.pop(tid, None)
            if did_duck:
                self._duck_depth = max(0, self._duck_depth - 1)
                if self._duck_depth == 0:
                    self.duck_music(False)
            self._wake_next_waiter()

    def _wake_next_waiter(self) -> None:
        if self._current_speaker is not None:
            return
        while self._waiters:
            nxt = heapq.heappop(self._waiters)
            if nxt.ready.done():
                continue
            if nxt.handle.cancelled:
                nxt.ready.set_exception(SpeechPreemptedError(nxt.handle.turn_id, nxt.handle.priority))
                continue
            self._current_speaker = nxt.handle
            nxt.ready.set_result(None)
            return

    @staticmethod
    def priority_header(priority: SpeechPriority) -> dict[str, str]:
        return {"X-TTS-Priority": SpeechPriority(priority).to_header_value()}

    def get_state(self) -> dict[str, Any]:
        return {
            "active_turn_id": self._current_speaker.turn_id if self._current_speaker else None,
            "active_priority": self._current_speaker.priority.to_header_value() if self._current_speaker else None,
            "registered_count": len(self._handles),
            "waiting_count": sum(1 for w in self._waiters if not w.ready.done()),
            "music_ducked": self.music_ducked,
        }
