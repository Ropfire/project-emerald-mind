"""SessionArbiter: non-overlapping turns, bounded followUp queue (<=5), TG coalescing, LOW preemption."""
from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections import deque
from dataclasses import dataclass, field, replace
from typing import Any, Deque, Optional, Protocol

from backend.agent.engine.turn_context import TurnContext, TurnInput, TurnResult
from backend.agent.engine.turn_events import EventSink

logger = logging.getLogger("monika.engine.session_arbiter")


class TurnEngineProtocol(Protocol):
    async def run(
        self,
        ctx: TurnContext,
        user_input: TurnInput,
        event_sink: Optional[EventSink] = None,
    ) -> TurnResult: ...


@dataclass
class FollowUpItem:
    """Queued interactive follow-up turn waiting behind the active interactive turn."""

    ctx: TurnContext
    user_input: TurnInput
    event_sink: Optional[EventSink] = None
    futures: list[asyncio.Future[TurnResult]] = field(default_factory=list)
    coalesced_turn_ids: list[str] = field(default_factory=list)
    enqueued_at: float = field(default_factory=time.monotonic)

    def __post_init__(self) -> None:
        if not self.coalesced_turn_ids:
            self.coalesced_turn_ids.append(self.ctx.turn_id)

    def can_coalesce_telegram(self, other_ctx: TurnContext, other_input: TurnInput) -> bool:
        """Consecutive plain Telegram text messages from the same chat coalesce into one slot."""
        if self.ctx.policy.channel.lower() != "telegram" or other_ctx.policy.channel.lower() != "telegram":
            return False
        if self.user_input.kind not in ("message", "text") or other_input.kind not in ("message", "text"):
            return False
        if self.user_input.attachments or other_input.attachments:
            return False
        if self.user_input.conversation_id != other_input.conversation_id:
            return False
        if self.user_input.user_id != other_input.user_id:
            return False
        return True

    def coalesce(self, other_ctx: TurnContext, other_input: TurnInput, future: Optional[asyncio.Future[TurnResult]] = None) -> None:
        merged_parts = [p for p in (self.user_input.text.strip(), other_input.text.strip()) if p]
        merged_meta = dict(self.user_input.metadata)
        merged_meta.update(other_input.metadata)
        self.coalesced_turn_ids.append(other_ctx.turn_id)
        merged_meta["coalesced_count"] = len(self.coalesced_turn_ids)
        merged_meta["coalesced_turn_ids"] = list(self.coalesced_turn_ids)
        self.user_input = replace(
            self.user_input,
            text="\n".join(merged_parts),
            metadata=merged_meta,
        )
        if future is not None:
            self.futures.append(future)

    def resolve(self, result: TurnResult) -> None:
        for fut in self.futures:
            if not fut.done():
                fut.set_result(result)

    def fail(self, exc: BaseException) -> None:
        for fut in self.futures:
            if not fut.done():
                fut.set_exception(exc)


@dataclass
class _TelegramBurst:
    item: FollowUpItem
    started_at: float
    timer_task: Optional[asyncio.Task[None]] = None


class SessionArbiter:
    """
    Single-session turn arbiter enforcing C49/T04 invariants:
    - Strictly one active turn executes at a time.
    - Active interactive turns are NEVER steered or cancelled mid-reply.
    - Additional interactive messages queue in followUp (hard cap 5).
    - Consecutive Telegram plain text messages coalesce over a 3-4s sliding window.
    - Active LOW background tasks (proactive/idle/watch-together) are immediately
      preempted and discarded on interactive arrival, never queued behind chat.
    """

    def __init__(
        self,
        engine: TurnEngineProtocol,
        *,
        max_followup: int = 5,
        tg_debounce_seconds: float = 3.5,
        tg_max_wait_seconds: float = 4.0,
    ) -> None:
        self._engine = engine
        self.max_followup = max(1, int(max_followup))
        self.tg_debounce_seconds = max(0.0, float(tg_debounce_seconds))
        self.tg_max_wait_seconds = max(self.tg_debounce_seconds, float(tg_max_wait_seconds))
        self._engine_accepts_cancel = self._detect_cancel_param(engine)

        self._interactive_active: bool = False
        self._active_turn_id: Optional[str] = None
        self._active_mode: Optional[str] = None

        self._bg_task: Optional[asyncio.Task[TurnResult]] = None
        self._bg_cancel_event: Optional[asyncio.Event] = None
        self._bg_preempted: bool = False
        self._bg_turn_id: Optional[str] = None

        self._followup_queue: Deque[FollowUpItem] = deque()
        self._runner_task: Optional[asyncio.Task[None]] = None
        self._tg_bursts: dict[tuple[Optional[str], Optional[str]], _TelegramBurst] = {}

    @staticmethod
    def _detect_cancel_param(engine: Any) -> bool:
        try:
            sig = inspect.signature(engine.run)
        except (TypeError, ValueError):
            return False
        for param in sig.parameters.values():
            if param.name == "cancel_event" or param.kind == inspect.Parameter.VAR_KEYWORD:
                return True
        return False

    def is_interactive_busy(self) -> bool:
        """True while an interactive turn is active or draining followUp items."""
        return self._interactive_active or bool(self._followup_queue) or (
            self._runner_task is not None and not self._runner_task.done()
        )

    @property
    def followup_depth(self) -> int:
        return len(self._followup_queue)

    @property
    def active_turn_id(self) -> Optional[str]:
        return self._active_turn_id

    @property
    def active_mode(self) -> Optional[str]:
        return self._active_mode

    def submit_followup(self, item: FollowUpItem) -> bool:
        """
        Enqueue an interactive FollowUpItem up to max_followup (default 5).
        Coalesces consecutive Telegram text messages at the tail without using a new slot.
        Returns True if accepted or coalesced, False if queue is full.
        """
        if self._followup_queue and self._followup_queue[-1].can_coalesce_telegram(item.ctx, item.user_input):
            tail = self._followup_queue[-1]
            tail.coalesce(item.ctx, item.user_input)
            for fut in item.futures:
                if fut not in tail.futures:
                    tail.futures.append(fut)
            return True

        if len(self._followup_queue) >= self.max_followup:
            return False

        self._followup_queue.append(item)
        try:
            asyncio.get_running_loop()
            self._ensure_runner()
        except RuntimeError:
            pass
        return True

    async def submit(
        self,
        ctx: TurnContext,
        inp: TurnInput,
        event_sink: Optional[EventSink] = None,
    ) -> TurnResult:
        """Submit an interactive or background turn through the unified arbiter."""
        if ctx.policy.is_background:
            return await self._submit_background(ctx, inp, event_sink)
        return await self._submit_interactive(ctx, inp, event_sink)

    async def _submit_background(
        self,
        ctx: TurnContext,
        inp: TurnInput,
        event_sink: Optional[EventSink],
    ) -> TurnResult:
        if self.is_interactive_busy() or bool(self._tg_bursts):
            return TurnResult(
                turn_id=ctx.turn_id,
                status="aborted",
                aborted_reason="preempted_by_interactive",
            )
        if self._bg_task is not None and not self._bg_task.done():
            return TurnResult(
                turn_id=ctx.turn_id,
                status="aborted",
                aborted_reason="background_busy",
            )

        cancel_ev = asyncio.Event()
        self._bg_cancel_event = cancel_ev
        self._bg_preempted = False
        self._bg_turn_id = ctx.turn_id
        self._active_turn_id = ctx.turn_id
        self._active_mode = ctx.policy.mode

        task = asyncio.create_task(self._invoke_engine(ctx, inp, event_sink, cancel_ev))
        self._bg_task = task
        try:
            result = await task
            if self._bg_preempted or cancel_ev.is_set():
                return TurnResult(
                    turn_id=ctx.turn_id,
                    status="aborted",
                    aborted_reason="preempted_by_interactive",
                )
            return result
        except asyncio.CancelledError:
            if self._bg_preempted or cancel_ev.is_set():
                return TurnResult(
                    turn_id=ctx.turn_id,
                    status="aborted",
                    aborted_reason="preempted_by_interactive",
                )
            raise
        finally:
            if self._bg_task is task:
                self._bg_task = None
                self._bg_cancel_event = None
                self._bg_turn_id = None
                if not self._interactive_active:
                    self._active_turn_id = None
                    self._active_mode = None

    async def _submit_interactive(
        self,
        ctx: TurnContext,
        inp: TurnInput,
        event_sink: Optional[EventSink],
    ) -> TurnResult:
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[TurnResult] = loop.create_future()

        # Immediately preempt any running LOW background turn before queueing/debouncing.
        self._signal_preempt_background()

        # Telegram plain text burst coalescing (3-4s sliding window) when idle.
        if (
            self.tg_debounce_seconds > 0.0
            and not self.is_interactive_busy()
            and ctx.policy.channel.lower() == "telegram"
            and inp.kind in ("message", "text")
            and not inp.attachments
        ):
            self._enqueue_tg_debounce(ctx, inp, event_sink, fut)
            return await fut

        # Non-TG or non-coalescable interactive arrival while idle: enqueue directly.
        item = FollowUpItem(ctx=ctx, user_input=inp, event_sink=event_sink, futures=[fut])
        if not self._interactive_active and (self._runner_task is None or self._runner_task.done()):
            self._interactive_active = True
            self._runner_task = asyncio.create_task(self._run_interactive_loop(item))
            return await fut

        accepted = self.submit_followup(item)
        if not accepted:
            return TurnResult(
                turn_id=ctx.turn_id,
                status="aborted",
                aborted_reason="followup_queue_full",
            )
        self._ensure_runner()
        return await fut

    def _enqueue_tg_debounce(
        self,
        ctx: TurnContext,
        inp: TurnInput,
        event_sink: Optional[EventSink],
        fut: asyncio.Future[TurnResult],
    ) -> None:
        key = (inp.user_id, inp.conversation_id)
        now = time.monotonic()
        burst = self._tg_bursts.get(key)
        if burst is None:
            item = FollowUpItem(ctx=ctx, user_input=inp, event_sink=event_sink, futures=[fut])
            burst = _TelegramBurst(item=item, started_at=now)
            self._tg_bursts[key] = burst
        else:
            burst.item.coalesce(ctx, inp, fut)
            if burst.timer_task is not None and not burst.timer_task.done():
                burst.timer_task.cancel()

        elapsed = now - burst.started_at
        remaining_cap = max(0.0, self.tg_max_wait_seconds - elapsed)
        delay = min(self.tg_debounce_seconds, remaining_cap)
        burst.timer_task = asyncio.create_task(self._flush_tg_burst_after(key, burst, delay))

    async def _flush_tg_burst_after(
        self,
        key: tuple[Optional[str], Optional[str]],
        burst: _TelegramBurst,
        delay: float,
    ) -> None:
        try:
            if delay > 0.0:
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        if self._tg_bursts.get(key) is not burst:
            return
        self._tg_bursts.pop(key, None)

        item = burst.item
        if not self._interactive_active and (self._runner_task is None or self._runner_task.done()):
            self._interactive_active = True
            self._runner_task = asyncio.create_task(self._run_interactive_loop(item))
            return

        if not self.submit_followup(item):
            item.resolve(
                TurnResult(
                    turn_id=item.ctx.turn_id,
                    status="aborted",
                    aborted_reason="followup_queue_full",
                )
            )
            return
        self._ensure_runner()

    def _signal_preempt_background(self) -> None:
        if self._bg_task is not None and not self._bg_task.done():
            self._bg_preempted = True
            if self._bg_cancel_event is not None:
                self._bg_cancel_event.set()
            self._bg_task.cancel()

    async def _await_background_stopped(self) -> None:
        bg = self._bg_task
        if bg is not None and not bg.done():
            self._signal_preempt_background()
            try:
                await asyncio.shield(bg)
            except (asyncio.CancelledError, Exception):
                pass

    def _ensure_runner(self) -> None:
        if self._runner_task is None or self._runner_task.done():
            if self._followup_queue:
                self._interactive_active = True
                first = self._followup_queue.popleft()
                self._runner_task = asyncio.create_task(self._run_interactive_loop(first))

    async def _run_interactive_loop(self, first_item: FollowUpItem) -> None:
        current: Optional[FollowUpItem] = first_item
        try:
            await self._await_background_stopped()
            while current is not None:
                self._interactive_active = True
                self._active_turn_id = current.ctx.turn_id
                self._active_mode = current.ctx.policy.mode
                try:
                    res = await self._invoke_engine(current.ctx, current.user_input, current.event_sink, None)
                    if len(current.coalesced_turn_ids) > 1:
                        merged_meta = dict(res.metadata)
                        merged_meta.setdefault("coalesced_count", len(current.coalesced_turn_ids))
                        merged_meta.setdefault("coalesced_turn_ids", list(current.coalesced_turn_ids))
                        res = replace(res, metadata=merged_meta)
                    current.resolve(res)
                except Exception as exc:
                    logger.exception("Interactive turn %s failed: %s", current.ctx.turn_id, exc)
                    current.fail(exc)

                current = self._followup_queue.popleft() if self._followup_queue else None
        finally:
            self._interactive_active = False
            self._active_turn_id = None
            self._active_mode = None
            if self._followup_queue:
                self._ensure_runner()

    async def _invoke_engine(
        self,
        ctx: TurnContext,
        inp: TurnInput,
        event_sink: Optional[EventSink],
        cancel_event: Optional[asyncio.Event],
    ) -> TurnResult:
        if self._engine_accepts_cancel:
            return await self._engine.run(ctx, inp, event_sink=event_sink, cancel_event=cancel_event)  # type: ignore[call-arg]
        return await self._engine.run(ctx, inp, event_sink=event_sink)

    async def close(self) -> None:
        """Cancel pending debounce timers and background tasks during shutdown."""
        for burst in list(self._tg_bursts.values()):
            if burst.timer_task is not None and not burst.timer_task.done():
                burst.timer_task.cancel()
            burst.item.resolve(TurnResult(turn_id=burst.item.ctx.turn_id, status="aborted", aborted_reason="shutdown"))
        self._tg_bursts.clear()
        self._signal_preempt_background()
        await self._await_background_stopped()
        while self._followup_queue:
            dropped = self._followup_queue.popleft()
            dropped.resolve(TurnResult(turn_id=dropped.ctx.turn_id, status="aborted", aborted_reason="shutdown"))
        if self._runner_task is not None and not self._runner_task.done():
            await asyncio.gather(self._runner_task, return_exceptions=True)
