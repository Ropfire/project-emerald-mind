"""Frozen turn contracts, usage limits, and protocol-based MonikaDeps for TurnEngine."""
from __future__ import annotations

import inspect
import json
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Literal, Optional, Protocol, Sequence, runtime_checkable

TurnMode = Literal["interactive", "proactive", "idle"]
TurnPriority = Literal["high", "normal", "low"]
TurnStatus = Literal["ok", "aborted", "error"]
InspectionDecision = Literal["allow", "ask", "deny"]


@dataclass(frozen=True)
class StageCapabilities:
    """Channel rendering capabilities consumed by PromptAssembler and output guardrails."""

    supports_boxes: bool
    supports_mas_actions: bool
    supports_emoji: bool
    supports_stickers: bool
    max_box_chars: int
    max_bubbles: Optional[int] = None

    @classmethod
    def for_channel(cls, channel: str) -> "StageCapabilities":
        key = str(channel or "mas").strip().lower()
        if key == "mas":
            return STAGE_MAS
        if key == "telegram":
            return STAGE_TELEGRAM
        if key == "android":
            return STAGE_ANDROID
        return STAGE_DASHBOARD


STAGE_MAS = StageCapabilities(
    supports_boxes=True,
    supports_mas_actions=True,
    supports_emoji=False,
    supports_stickers=False,
    max_box_chars=180,
    max_bubbles=None,
)
STAGE_TELEGRAM = StageCapabilities(
    supports_boxes=False,
    supports_mas_actions=False,
    supports_emoji=True,
    supports_stickers=True,
    max_box_chars=800,
    max_bubbles=None,
)
STAGE_DASHBOARD = StageCapabilities(
    supports_boxes=False,
    supports_mas_actions=False,
    supports_emoji=True,
    supports_stickers=False,
    max_box_chars=4000,
    max_bubbles=None,
)
STAGE_ANDROID = StageCapabilities(
    supports_boxes=False,
    supports_mas_actions=False,
    supports_emoji=True,
    supports_stickers=False,
    max_box_chars=1200,
    max_bubbles=None,
)


@dataclass(frozen=True)
class TurnPolicy:
    """Immutable execution policy controlling mode, channel, priority, and limits."""

    mode: TurnMode = "interactive"
    channel: str = "mas"
    priority: TurnPriority = "normal"
    structured_dialogue: bool = True
    max_steps: int = 6
    max_tool_calls: int = 12
    allow_memory_write: bool = True

    @property
    def is_background(self) -> bool:
        return self.priority == "low" or self.mode in ("proactive", "idle")


@dataclass(frozen=True)
class TurnContext:
    """Frozen per-turn context shared across prompt assembly, tools, and streaming."""

    turn_id: str
    policy: TurnPolicy
    capabilities: StageCapabilities
    budget_profile: Any = None
    privacy_flags: dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @classmethod
    def create(
        cls,
        *,
        policy: Optional[TurnPolicy] = None,
        capabilities: Optional[StageCapabilities] = None,
        budget_profile: Any = None,
        privacy_flags: Optional[dict[str, Any]] = None,
        turn_id: Optional[str] = None,
    ) -> "TurnContext":
        eff_policy = policy or TurnPolicy()
        eff_caps = capabilities or StageCapabilities.for_channel(eff_policy.channel)
        return cls(
            turn_id=turn_id or f"turn_{uuid.uuid4().hex[:12]}",
            policy=eff_policy,
            capabilities=eff_caps,
            budget_profile=budget_profile,
            privacy_flags=dict(privacy_flags or {}),
            created_at=datetime.now(timezone.utc),
        )

    @property
    def is_tainted(self) -> bool:
        return bool(self.privacy_flags.get("tainted", False))

    @property
    def is_guest(self) -> bool:
        return bool(self.privacy_flags.get("guest_mode", False))

    @property
    def is_temporary_chat(self) -> bool:
        return bool(self.privacy_flags.get("temporary_chat", False))

    def with_privacy_flags(self, **updates: Any) -> "TurnContext":
        merged = dict(self.privacy_flags)
        merged.update(updates)
        return replace(self, privacy_flags=merged)


@dataclass(frozen=True)
class UsageLimits:
    """Hard bounds preventing runaway tool loops, token blowups, or hung turns."""

    max_steps: int = 6
    max_tool_calls: int = 12
    max_model_retries: int = 1
    max_prompt_tokens: Optional[int] = None
    max_completion_tokens: Optional[int] = None
    max_total_tokens: Optional[int] = None
    wall_timeout_seconds: Optional[float] = None

    @classmethod
    def from_policy(
        cls,
        policy: TurnPolicy,
        *,
        max_model_retries: int = 1,
        max_total_tokens: Optional[int] = None,
        wall_timeout_seconds: Optional[float] = None,
    ) -> "UsageLimits":
        return cls(
            max_steps=max(1, int(policy.max_steps)),
            max_tool_calls=max(0, int(policy.max_tool_calls)),
            max_model_retries=max(0, int(max_model_retries)),
            max_total_tokens=max_total_tokens,
            wall_timeout_seconds=wall_timeout_seconds,
        )

    def bind_policy(self, policy: TurnPolicy) -> "UsageLimits":
        return UsageLimits(
            max_steps=min(self.max_steps, max(1, int(policy.max_steps))),
            max_tool_calls=min(self.max_tool_calls, max(0, int(policy.max_tool_calls))),
            max_model_retries=self.max_model_retries,
            max_prompt_tokens=self.max_prompt_tokens,
            max_completion_tokens=self.max_completion_tokens,
            max_total_tokens=self.max_total_tokens,
            wall_timeout_seconds=self.wall_timeout_seconds,
        )

    def check_step_budget(self, steps_executed: int, elapsed_seconds: float, usage: dict[str, int]) -> Optional[str]:
        if steps_executed >= self.max_steps:
            return "usage_limit_steps"
        if self.wall_timeout_seconds is not None and elapsed_seconds >= self.wall_timeout_seconds:
            return "usage_limit_timeout"
        if self.max_prompt_tokens is not None and usage.get("prompt_tokens", 0) > self.max_prompt_tokens:
            return "usage_limit_prompt_tokens"
        if self.max_completion_tokens is not None and usage.get("completion_tokens", 0) > self.max_completion_tokens:
            return "usage_limit_completion_tokens"
        if self.max_total_tokens is not None and usage.get("total_tokens", 0) > self.max_total_tokens:
            return "usage_limit_tokens"
        return None


@dataclass(frozen=True)
class TurnInput:
    """Normalized incoming user or background trigger payload."""

    text: str
    kind: str = "message"
    attachments: list[dict[str, Any]] = field(default_factory=list)
    source: str = ""
    user_id: Optional[str] = None
    conversation_id: Optional[str] = None
    metadata: dict[str, Any] = field(default_factory=dict)
    received_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass(frozen=True)
class TurnResult:
    """Immutable outcome produced by TurnEngine or SessionArbiter."""

    turn_id: str
    status: TurnStatus = "ok"
    text: str = ""
    dialogues: list[dict[str, Any]] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    pending_approvals: list[dict[str, Any]] = field(default_factory=list)
    steps_executed: int = 0
    tool_calls_executed: int = 0
    aborted_reason: Optional[str] = None
    usage: dict[str, int] = field(default_factory=dict)
    trace_id: Optional[str] = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ToolCallRequest:
    """Canonical representation of a single model-requested tool invocation."""

    call_id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)

    @property
    def id(self) -> str:
        return self.call_id

    @property
    def tool_name(self) -> str:
        return self.name

    def to_openai_dict(self) -> dict[str, Any]:
        return {
            "id": self.call_id,
            "type": "function",
            "function": {
                "name": self.name,
                "arguments": json.dumps(self.arguments, ensure_ascii=False, sort_keys=True),
            },
        }


@dataclass(frozen=True)
class ToolExecutionResult:
    """Outcome of running (or rejecting) a single tool call."""

    call_id: str
    name: str
    output: Any = None
    is_error: bool = False
    error: Optional[str] = None
    decision: InspectionDecision = "allow"
    inspector: str = ""


@dataclass(frozen=True)
class ModelStepResponse:
    """Normalized LLM step output consumed by TurnEngine."""

    content: str = ""
    tool_calls: tuple[ToolCallRequest, ...] = ()
    usage: dict[str, int] = field(default_factory=dict)
    reasoning_content: Optional[str] = None
    finish_reason: Optional[str] = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class GuardrailOutcome:
    """Normalized output guardrail result for GuardAndEmit."""

    text: str
    dialogues: list[dict[str, Any]] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)


class ModelRetry(Exception):
    """Raised by tool argument validation to request bounded LLM self-correction."""

    def __init__(self, message: str, *, tool_name: Optional[str] = None, call_id: Optional[str] = None) -> None:
        super().__init__(message)
        self.message = str(message)
        self.tool_name = tool_name
        self.call_id = call_id


@runtime_checkable
class InspectionVerdictProtocol(Protocol):
    decision: InspectionDecision
    inspector: str
    reason: str


@runtime_checkable
class PromptBuilderProtocol(Protocol):
    def prepare(self, ctx: TurnContext, user_input: TurnInput) -> Any: ...


@runtime_checkable
class LLMGatewayProtocol(Protocol):
    def complete(
        self,
        ctx: TurnContext,
        messages: list[dict[str, Any]],
        tools: Optional[list[dict[str, Any]]] = None,
    ) -> Any: ...


@runtime_checkable
class ToolRouterProtocol(Protocol):
    def export_frozen_schemas(self) -> list[dict[str, Any]]: ...
    def execute(self, ctx: TurnContext, name: str, arguments: dict[str, Any], *, call_id: str = "") -> Any: ...


@runtime_checkable
class ToolInspectionPipelineProtocol(Protocol):
    def inspect(self, ctx: TurnContext, call: ToolCallRequest) -> Any: ...


@runtime_checkable
class OutputGuardrailsProtocol(Protocol):
    def apply(
        self,
        ctx: TurnContext,
        raw_text: str,
        *,
        pending_approvals: Optional[list[dict[str, Any]]] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> Any: ...


@runtime_checkable
class RunHooksProtocol(Protocol):
    def on_turn_start(self, ctx: TurnContext, user_input: TurnInput) -> Any: ...
    def on_step(self, ctx: TurnContext, step_index: int, next_step: Any) -> Any: ...
    def on_tool(
        self,
        ctx: TurnContext,
        call: ToolCallRequest,
        verdict: Any,
        result: Optional[ToolExecutionResult],
    ) -> Any: ...
    def on_turn_end(self, ctx: TurnContext, result: TurnResult) -> Any: ...


@runtime_checkable
class HITLManagerProtocol(Protocol):
    def create_request(
        self,
        server_id: str,
        tool_name: str,
        arguments: Optional[dict[str, Any]] = None,
        *,
        channel: str = "mas",
        summary_ru: Optional[str] = None,
        ttl_seconds: Optional[float] = None,
    ) -> dict[str, Any]: ...


@dataclass(frozen=True)
class MonikaDeps:
    """Protocol-based dependency container injected into TurnEngine."""

    llm_gateway: LLMGatewayProtocol
    prompt_builder: Optional[PromptBuilderProtocol] = None
    tool_router: Optional[ToolRouterProtocol] = None
    inspection_pipeline: Optional[ToolInspectionPipelineProtocol] = None
    output_guardrails: Optional[OutputGuardrailsProtocol] = None
    hooks: Optional[RunHooksProtocol] = None
    hitl_manager: Optional[HITLManagerProtocol] = None
    speech_arbiter: Optional[Any] = None
    extra: dict[str, Any] = field(default_factory=dict)


async def maybe_await(value: Any) -> Any:
    """Await coroutines/awaitables seamlessly while passing plain values through."""
    if inspect.isawaitable(value):
        return await value
    return value


def parse_tool_call(raw: Any, fallback_idx: int = 0) -> ToolCallRequest:
    """Coerce ToolCallRequest, OpenAI dict, or attribute object into ToolCallRequest."""
    if isinstance(raw, ToolCallRequest):
        return raw
    if isinstance(raw, dict):
        fn = raw.get("function") if isinstance(raw.get("function"), dict) else {}
        call_id = str(raw.get("id") or raw.get("call_id") or f"call_{fallback_idx}")
        name = str(fn.get("name") or raw.get("name") or raw.get("tool_name") or "").strip()
        raw_args = fn.get("arguments") if "arguments" in fn else raw.get("arguments", {})
    else:
        call_id = str(getattr(raw, "call_id", None) or getattr(raw, "id", None) or f"call_{fallback_idx}")
        name = str(getattr(raw, "name", None) or getattr(raw, "tool_name", None) or "").strip()
        raw_args = getattr(raw, "arguments", {})

    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args) if raw_args.strip() else {}
        except json.JSONDecodeError:
            parsed = {"_raw": raw_args}
        args = parsed if isinstance(parsed, dict) else {"value": parsed}
    elif isinstance(raw_args, dict):
        args = dict(raw_args)
    else:
        args = {}
    return ToolCallRequest(call_id=call_id, name=name, arguments=args)


def normalize_model_response(raw: Any) -> ModelStepResponse:
    """Normalize ModelStepResponse, OpenAI completion dict, or simplified dict."""
    if isinstance(raw, ModelStepResponse):
        return raw
    if isinstance(raw, str):
        return ModelStepResponse(content=raw)
    if isinstance(raw, dict):
        choices = raw.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            content = str(msg.get("content") or "")
            raw_calls = msg.get("tool_calls") or []
            reasoning = msg.get("reasoning_content")
            finish_reason = choices[0].get("finish_reason")
        else:
            content = str(raw.get("content") or raw.get("text") or "")
            raw_calls = raw.get("tool_calls") or []
            reasoning = raw.get("reasoning_content")
            finish_reason = raw.get("finish_reason")
        usage_raw = raw.get("usage") if isinstance(raw.get("usage"), dict) else {}
        meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
    else:
        content = str(getattr(raw, "content", None) or getattr(raw, "text", None) or "")
        raw_calls = getattr(raw, "tool_calls", None) or []
        reasoning = getattr(raw, "reasoning_content", None)
        finish_reason = getattr(raw, "finish_reason", None)
        usage_raw = getattr(raw, "usage", None)
        usage_raw = dict(usage_raw) if isinstance(usage_raw, dict) else {}
        meta_raw = getattr(raw, "metadata", None)
        meta = dict(meta_raw) if isinstance(meta_raw, dict) else {}

    parsed_calls = tuple(parse_tool_call(c, idx) for idx, c in enumerate(raw_calls or ()))
    usage = _extract_usage_counts(usage_raw)
    return ModelStepResponse(
        content=content,
        tool_calls=parsed_calls,
        usage=usage,
        reasoning_content=str(reasoning) if reasoning is not None else None,
        finish_reason=str(finish_reason) if finish_reason is not None else None,
        metadata=meta,
    )


def _extract_usage_counts(raw: dict[str, Any]) -> dict[str, int]:
    prompt_tokens = int(raw.get("prompt_tokens") or 0)
    completion_tokens = int(raw.get("completion_tokens") or 0)
    total_tokens = int(raw.get("total_tokens") or (prompt_tokens + completion_tokens))
    details = raw.get("prompt_tokens_details")
    cached = int(raw.get("cached_tokens") or (details.get("cached_tokens", 0) if isinstance(details, dict) else 0) or 0)
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "cached_tokens": cached,
    }


def merge_usage(acc: dict[str, int], delta: dict[str, int]) -> None:
    for key in ("prompt_tokens", "completion_tokens", "total_tokens", "cached_tokens"):
        acc[key] = acc.get(key, 0) + int(delta.get(key, 0) or 0)


def normalize_guardrail_output(raw: Any, fallback_text: str) -> GuardrailOutcome:
    """Coerce output guardrail return value into GuardrailOutcome."""
    if isinstance(raw, GuardrailOutcome):
        return raw
    if isinstance(raw, str):
        return GuardrailOutcome(text=raw)
    if isinstance(raw, dict):
        return GuardrailOutcome(
            text=str(raw.get("text", fallback_text) or ""),
            dialogues=list(raw.get("dialogues") or []),
            actions=list(raw.get("actions") or []),
            metadata=dict(raw.get("metadata") or {}),
        )
    if raw is None:
        return GuardrailOutcome(text=fallback_text)
    return GuardrailOutcome(
        text=str(getattr(raw, "text", fallback_text) or ""),
        dialogues=list(getattr(raw, "dialogues", None) or []),
        actions=list(getattr(raw, "actions", None) or []),
        metadata=dict(getattr(raw, "metadata", None) or {}),
    )


def build_pending_approval(
    ctx: TurnContext,
    call: ToolCallRequest,
    verdict: Any,
    hitl_manager: Optional[HITLManagerProtocol],
) -> dict[str, Any]:
    """Create a non-blocking HITL pending approval entry via HITLManager or fallback dict."""
    v_meta = getattr(verdict, "metadata", None)
    meta_dict = v_meta if isinstance(v_meta, dict) else {}
    inspector = str(getattr(verdict, "inspector", "") or "inspection_pipeline")
    reason = str(getattr(verdict, "reason", "") or "requires_user_approval")
    server_id = str(
        getattr(verdict, "server_id", "")
        or meta_dict.get("server_id")
        or call.arguments.get("server_id")
        or "tool"
    )
    tool_name = str(meta_dict.get("tool_name") or call.name)
    summary_ru = getattr(verdict, "summary_ru", None) or meta_dict.get("summary_ru")
    if hitl_manager is not None:
        record = dict(
            hitl_manager.create_request(
                server_id,
                tool_name,
                call.arguments,
                channel=ctx.policy.channel,
                summary_ru=summary_ru,
            )
        )
        record.setdefault("inspector", inspector)
        record.setdefault("reason", reason)
        record.setdefault("call_id", call.call_id)
        return record
    return {
        "request_id": f"hitl_{uuid.uuid4().hex[:12]}",
        "server_id": server_id,
        "tool_name": tool_name,
        "arguments": dict(call.arguments),
        "channel": ctx.policy.channel,
        "summary_ru": summary_ru or f"Подтвердить действие {tool_name}",
        "status": "pending",
        "inspector": inspector,
        "reason": reason,
        "call_id": call.call_id,
    }


def extract_dedup_mas_payload(verdict: Any) -> Optional[dict[str, Any]]:
    """Return deduplicated mas_action payload when RepetitionInspector suppressed a duplicate."""
    meta = getattr(verdict, "metadata", None)
    if isinstance(meta, dict) and meta.get("deduplicated"):
        return {
            "queued": True,
            "action": str(meta.get("canonical_action") or ""),
            "deduplicated": True,
        }
    return None


def serialize_tool_output(value: Any) -> str:
    """Convert arbitrary tool return payload into a safe string for message history."""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        return str(value)


def normalize_prepared_prompt(
    prepared: Any,
    user_input: TurnInput,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Coerce prompt builder return value into (messages, extra_metadata)."""
    if isinstance(prepared, dict) and "messages" in prepared:
        msgs = [dict(m) for m in (prepared.get("messages") or [])]
        meta = dict(prepared.get("metadata") or {})
        return msgs, meta
    if isinstance(prepared, Sequence) and not isinstance(prepared, (str, bytes)):
        return [dict(m) for m in prepared], {}
    return [{"role": "user", "content": user_input.text}], {}


_DEFAULT_ALLOW_VERDICT = type("_AllowVerdict", (), {"decision": "allow", "inspector": "default", "reason": "ok"})()


def extract_verdict_fields(verdict: Any) -> tuple[str, str, str]:
    """Extract (decision, inspector, reason) from any InspectionVerdict-like object."""
    v = verdict if verdict is not None else _DEFAULT_ALLOW_VERDICT
    return (
        str(getattr(v, "decision", "allow") or "allow").lower(),
        str(getattr(v, "inspector", "") or ""),
        str(getattr(v, "reason", "") or ""),
    )


def build_assistant_tool_message(
    tool_calls: Sequence[ToolCallRequest],
    assistant_text: str = "",
    reasoning_content: Optional[str] = None,
) -> dict[str, Any]:
    """Construct OpenAI/DeepSeek assistant message preserving intra-turn reasoning_content."""
    msg: dict[str, Any] = {
        "role": "assistant",
        "content": assistant_text or "",
        "tool_calls": [c.to_openai_dict() for c in tool_calls],
    }
    if reasoning_content is not None:
        msg["reasoning_content"] = reasoning_content
    return msg


def new_usage_counters() -> dict[str, int]:
    return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cached_tokens": 0}
