"""Thin <250 LOC 4-step async TurnEngine state machine."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Optional, Union

from backend.agent.engine.stuck_detector import StuckDetector, is_context_overflow_error
from backend.agent.engine.turn_context import (
    ModelRetry, MonikaDeps, ToolCallRequest, ToolExecutionResult, TurnContext,
    TurnInput, TurnResult, UsageLimits, build_assistant_tool_message,
    build_pending_approval, extract_dedup_mas_payload, extract_verdict_fields,
    maybe_await, merge_usage, new_usage_counters, normalize_guardrail_output,
    normalize_model_response, normalize_prepared_prompt, serialize_tool_output,
)
from backend.agent.engine.turn_events import (
    BoxReady, EventSink, StatusChanged, ToolFinished, ToolStarted,
    TurnAborted, TurnCompleted, TurnStarted, emit_event,
)

logger = logging.getLogger("monika.engine.turn")


@dataclass(frozen=True)
class ContinueWithTools:
    tool_calls: tuple[ToolCallRequest, ...]
    assistant_text: str = ""
    reasoning_content: Optional[str] = None


@dataclass(frozen=True)
class FinalOutput:
    text: str
    pending_approvals: tuple[dict[str, Any], ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Abort:
    reason: str
    detail: str = ""


NextStep = Union[ContinueWithTools, FinalOutput, Abort]


class TurnEngine:
    """Linear 4-step orchestrator: Prepare -> ModelStep -> ToolStep -> GuardAndEmit."""

    def __init__(self, deps: MonikaDeps, *, default_limits: Optional[UsageLimits] = None) -> None:
        self.deps = deps
        self._default_limits = default_limits

    async def run(
        self,
        ctx: TurnContext,
        user_input: TurnInput,
        event_sink: Optional[EventSink] = None,
        *,
        cancel_event: Optional[asyncio.Event] = None,
    ) -> TurnResult:
        t0 = time.perf_counter()
        limits = self._default_limits.bind_policy(ctx.policy) if self._default_limits else UsageLimits.from_policy(ctx.policy)
        detector, usage, retries = StuckDetector(), new_usage_counters(), {}
        steps, tool_calls = 0, 0

        await emit_event(event_sink, TurnStarted(ctx.turn_id, ctx.policy.channel, ctx.policy.mode, ctx.policy.priority, user_input.kind))
        await self._call_hook("on_turn_start", ctx, user_input)
        if cancel_event is not None and cancel_event.is_set():
            return await self._emit_abort(ctx, Abort("cancelled"), 0, 0, usage, t0, event_sink)

        messages, frozen_tools, prep_meta = await self._prepare(ctx, user_input, event_sink)
        final_step: NextStep = Abort("empty_loop")

        while True:
            if cancel_event is not None and cancel_event.is_set():
                final_step = Abort("cancelled")
                break
            limit_hit = limits.check_step_budget(steps, time.perf_counter() - t0, usage)
            if limit_hit is not None:
                final_step = Abort(limit_hit, f"Exceeded limit at step {steps}")
                break

            steps += 1
            step_res = await self._model_step(ctx, messages, frozen_tools, steps, usage, detector, event_sink)
            await self._call_hook("on_step", ctx, steps, step_res)
            if isinstance(step_res, (FinalOutput, Abort)):
                final_step = step_res
                break

            outcome, ran = await self._tool_step(ctx, messages, step_res, steps, tool_calls, limits, retries, detector, event_sink, cancel_event)
            tool_calls += ran
            if outcome is not None:
                final_step = outcome
                break

        if isinstance(final_step, Abort):
            return await self._emit_abort(ctx, final_step, steps, tool_calls, usage, t0, event_sink)
        meta = {**prep_meta, **final_step.metadata, "model_retries": sum(retries.values())}
        return await self._guard_and_emit(ctx, FinalOutput(final_step.text, final_step.pending_approvals, meta), steps, tool_calls, usage, t0, event_sink)

    async def _prepare(self, ctx: TurnContext, user_input: TurnInput, sink: Optional[EventSink]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
        await emit_event(sink, StatusChanged(ctx.turn_id, "preparing"))
        raw = await maybe_await(self.deps.prompt_builder.prepare(ctx, user_input)) if self.deps.prompt_builder else None
        messages, meta = normalize_prepared_prompt(raw, user_input)
        frozen_tools = list(self.deps.tool_router.export_frozen_schemas()) if (self.deps.tool_router and ctx.policy.max_tool_calls > 0) else []
        frozen_tools = self._filter_tools_for_mode(ctx, frozen_tools)
        return messages, frozen_tools, meta

    def _filter_tools_for_mode(self, ctx: TurnContext, tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not tools or ctx.policy.mode not in ("proactive", "idle"):
            return tools
        from backend.agent.tools.policies import IDLE_TOOL_NAMES, evaluate_proactive_tool_access

        raw_router = getattr(self.deps.tool_router, "router", self.deps.tool_router)
        deps_obj = getattr(raw_router, "deps", None)
        smarthome_fn = getattr(deps_obj, "is_smarthome_enabled", None)
        smarthome_on = bool(smarthome_fn()) if callable(smarthome_fn) else False

        filtered: list[dict[str, Any]] = []
        for schema in tools:
            if isinstance(schema, dict):
                fn_block = schema.get("function")
                t_name = str((fn_block.get("name") if isinstance(fn_block, dict) else None) or schema.get("name") or "").strip()
            else:
                t_name = str(getattr(schema, "name", "") or "").strip()
            if not t_name:
                continue
            if ctx.policy.mode == "idle":
                if t_name in IDLE_TOOL_NAMES:
                    filtered.append(schema)
                continue
            allowed, _ = evaluate_proactive_tool_access(
                t_name,
                guest_mode=ctx.is_guest,
                privacy_shield=bool(ctx.privacy_flags.get("privacy_shield", False)),
                tainted=ctx.is_tainted,
                injection_detected=bool(ctx.privacy_flags.get("injection_detected", False)),
                sensitive_archive_read=bool(ctx.privacy_flags.get("sensitive_archive_read", False)),
                smarthome_enabled=smarthome_on,
            )
            if allowed:
                filtered.append(schema)
        return filtered

    async def _model_step(
        self, ctx: TurnContext, messages: list[dict[str, Any]], tools: list[dict[str, Any]], step: int, usage: dict[str, int], detector: StuckDetector, sink: Optional[EventSink]
    ) -> NextStep:
        await emit_event(sink, StatusChanged(ctx.turn_id, "thinking", step_index=step))
        try:
            raw = await maybe_await(self.deps.llm_gateway.complete(ctx, messages, tools=tools))
        except Exception as exc:
            if is_context_overflow_error(str(exc)):
                v = detector.record_context_overflow(str(exc))
                return Abort(v.abort_reason or "context_overflow", v.detail or str(exc))
            return Abort("llm_error", str(exc))

        resp = normalize_model_response(raw)
        merge_usage(usage, resp.usage)
        if resp.tool_calls:
            return ContinueWithTools(resp.tool_calls, resp.content, resp.reasoning_content)
        if not resp.content.strip():
            stuck = detector.record_monologue(resp.content)
            if stuck.is_stuck:
                return Abort(stuck.abort_reason or "stuck_monologue_loop", stuck.detail)
        return FinalOutput(resp.content, metadata=dict(resp.metadata))

    async def _tool_step(
        self, ctx: TurnContext, messages: list[dict[str, Any]], step: ContinueWithTools, step_idx: int, already: int,
        limits: UsageLimits, retries: dict[str, int], detector: StuckDetector, sink: Optional[EventSink], cancel_event: Optional[asyncio.Event],
    ) -> tuple[Optional[NextStep], int]:
        await emit_event(sink, StatusChanged(ctx.turn_id, "calling_tools", step_index=step_idx))
        messages.append(build_assistant_tool_message(step.tool_calls, step.assistant_text, step.reasoning_content))
        pending: list[dict[str, Any]] = []
        ran = 0

        for call in step.tool_calls:
            if cancel_event is not None and cancel_event.is_set():
                return Abort("cancelled"), ran
            if already + ran >= limits.max_tool_calls:
                return Abort("usage_limit_tool_calls", f"Limit {limits.max_tool_calls} reached"), ran

            verdict = await maybe_await(self.deps.inspection_pipeline.inspect(ctx, call)) if self.deps.inspection_pipeline else None
            decision, inspector, reason = extract_verdict_fields(verdict)
            await emit_event(sink, ToolStarted(ctx.turn_id, call.call_id, call.name, call.arguments, step_idx))
            tc = time.perf_counter()

            if decision == "ask":
                entry = build_pending_approval(ctx, call, verdict, self.deps.hitl_manager)
                pending.append(entry)
                res = ToolExecutionResult(call.call_id, call.name, entry, False, None, "ask", inspector)
                await emit_event(sink, ToolFinished(ctx.turn_id, call.call_id, call.name, "ask", False, (time.perf_counter() - tc) * 1000.0, None, inspector, step_idx))
                await self._call_hook("on_tool", ctx, call, verdict, res)
                continue

            if decision == "deny":
                dedup = extract_dedup_mas_payload(verdict)
                if dedup is not None:
                    res = ToolExecutionResult(call.call_id, call.name, dedup, False, None, "allow", inspector)
                else:
                    err = f"Tool '{call.name}' denied by {inspector or 'policy'}: {reason}"
                    res = ToolExecutionResult(call.call_id, call.name, None, True, err, "deny", inspector)
                abort_retry = None
            else:
                ran += 1
                res, abort_retry = await self._execute_tool(ctx, call, inspector, limits, retries)

            content = res.error if (res.is_error and res.error) else serialize_tool_output(res.output)
            messages.append({"role": "tool", "tool_call_id": call.call_id, "name": call.name, "content": content})
            stuck = detector.record_tool_step(call.name, call.arguments, content, is_error=res.is_error, error=res.error)
            await emit_event(sink, ToolFinished(ctx.turn_id, call.call_id, call.name, decision, res.is_error, (time.perf_counter() - tc) * 1000.0, res.error, inspector, step_idx))
            await self._call_hook("on_tool", ctx, call, verdict, res)
            if abort_retry is not None:
                return abort_retry, ran
            if stuck.is_stuck:
                return Abort(stuck.abort_reason or "stuck_repeated_tool_error", stuck.detail), ran

        if pending:
            await emit_event(sink, StatusChanged(ctx.turn_id, "awaiting_approval", step_index=step_idx))
            return FinalOutput(step.assistant_text.strip() or pending[0].get("summary_ru") or "Подтверди действие?", tuple(pending)), ran
        return None, ran

    async def _execute_tool(
        self, ctx: TurnContext, call: ToolCallRequest, inspector: str, limits: UsageLimits, retries: dict[str, int]
    ) -> tuple[ToolExecutionResult, Optional[Abort]]:
        if self.deps.tool_router is None:
            return ToolExecutionResult(call.call_id, call.name, None, True, "No tool_router configured", "allow", inspector), None
        try:
            raw = await maybe_await(self.deps.tool_router.execute(ctx, call.name, call.arguments, call_id=call.call_id))
            return (raw, None) if isinstance(raw, ToolExecutionResult) else (ToolExecutionResult(call.call_id, call.name, raw, False, None, "allow", inspector), None)
        except ModelRetry as exc:
            count = retries.get(call.name, 0) + 1
            retries[call.name] = count
            if count > limits.max_model_retries:
                err = f"ModelRetry exhausted for {call.name}: {exc.message}"
                return ToolExecutionResult(call.call_id, call.name, None, True, err, "allow", inspector), Abort("model_retry_exhausted", err)
            return ToolExecutionResult(call.call_id, call.name, None, True, f"ModelRetry ({count}/{limits.max_model_retries}): {exc.message}", "allow", inspector), None
        except Exception as exc:
            return ToolExecutionResult(call.call_id, call.name, None, True, str(exc), "allow", inspector), None

    async def _guard_and_emit(
        self, ctx: TurnContext, final: FinalOutput, steps: int, tool_calls: int, usage: dict[str, int], t0: float, sink: Optional[EventSink]
    ) -> TurnResult:
        await emit_event(sink, StatusChanged(ctx.turn_id, "guarding"))
        raw = await maybe_await(self.deps.output_guardrails.apply(ctx, final.text, pending_approvals=list(final.pending_approvals), metadata=dict(final.metadata))) if self.deps.output_guardrails else None
        guarded = normalize_guardrail_output(raw, final.text)
        boxes = guarded.dialogues or ([{"text": guarded.text, "emo": "smile"}] if guarded.text else [])
        for idx, box in enumerate(boxes):
            await emit_event(sink, BoxReady(ctx.turn_id, idx, str(box.get("text") or ""), str(box.get("emo") or box.get("expression") or "smile"), box.get("pose"), bool(box.get("keep", False)), idx == len(boxes) - 1))
        result = TurnResult(ctx.turn_id, "ok", guarded.text, list(guarded.dialogues), list(guarded.actions), list(final.pending_approvals), steps, tool_calls, None, usage, None, {**final.metadata, **guarded.metadata})
        await emit_event(sink, TurnCompleted(ctx.turn_id, "ok", steps, tool_calls, len(result.pending_approvals), (time.perf_counter() - t0) * 1000.0))
        await self._call_hook("on_turn_end", ctx, result)
        return result

    async def _emit_abort(self, ctx: TurnContext, abort: Abort, steps: int, tool_calls: int, usage: dict[str, int], t0: float, sink: Optional[EventSink]) -> TurnResult:
        result = TurnResult(ctx.turn_id, "aborted", "", [], [], [], steps, tool_calls, abort.reason, usage, None, {"abort_detail": abort.detail} if abort.detail else {})
        await emit_event(sink, TurnAborted(ctx.turn_id, abort.reason, steps, (time.perf_counter() - t0) * 1000.0))
        await self._call_hook("on_turn_end", ctx, result)
        return result

    async def _call_hook(self, name: str, *args: Any) -> None:
        fn = getattr(self.deps.hooks, name, None) if self.deps.hooks is not None else None
        if callable(fn):
            try:
                await maybe_await(fn(*args))
            except Exception as exc:
                logger.debug("RunHook %s error: %s", name, exc)
