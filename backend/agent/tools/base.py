"""Core abstractions for modular Wave 1 toolsets: ToolSpec, BaseToolset, ToolDeps, ToolCall, ToolResult."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple, Type, Union

from pydantic import BaseModel, ConfigDict, ValidationError

from backend.security.guard import SecurityGuard
from backend.tools import notes_manager


class ToolError(Exception):
    """Domain-level tool validation, access, or execution error."""


class ToolArgsBase(BaseModel):
    """Base Pydantic v2 model for tool arguments preserving unknown optional kwargs."""

    model_config = ConfigDict(extra="allow")


@dataclass(frozen=True)
class ToolCall:
    """Normalized tool invocation passed through ToolInspectionPipeline and ToolRouter."""

    name: str
    arguments: Dict[str, Any] = field(default_factory=dict)
    call_id: str = ""
    raw_arguments: Optional[str] = None
    malformed_arguments: bool = False


@dataclass
class ToolResult:
    """Structured outcome returned by ToolRouter.execute()."""

    tool_name: str
    call_id: str = ""
    ok: bool = True
    data: Dict[str, Any] = field(default_factory=dict)
    serialized: str = ""
    status: str = "ok"  # ok | error | denied | ask | deduplicated
    error: Optional[str] = None
    tainted: bool = False
    injection_hits: List[str] = field(default_factory=list)
    deduplicated: bool = False
    queued_mas_actions: List[str] = field(default_factory=list)
    pending_approval: Optional[Dict[str, Any]] = None
    truncated: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tool_name": self.tool_name,
            "call_id": self.call_id,
            "ok": self.ok,
            "status": self.status,
            "data": self.data,
            "serialized": self.serialized,
            "error": self.error,
            "tainted": self.tainted,
            "injection_hits": list(self.injection_hits),
            "deduplicated": self.deduplicated,
            "queued_mas_actions": list(self.queued_mas_actions),
            "pending_approval": self.pending_approval,
            "truncated": self.truncated,
        }


def normalize_tool_call(
    call: Union[ToolCall, Dict[str, Any], str],
    args: Optional[Dict[str, Any]] = None,
) -> ToolCall:
    """Coerce OpenAI tool_call dicts, flat dicts, or (name, args) into a frozen ToolCall."""
    if isinstance(call, ToolCall):
        return call
    if isinstance(call, str):
        if args is not None and not isinstance(args, dict):
            return ToolCall(name=call.strip(), arguments={}, malformed_arguments=True)
        return ToolCall(name=call.strip(), arguments=dict(args or {}))
    if isinstance(call, dict):
        call_id = str(call.get("id") or call.get("call_id") or "")
        fn = call.get("function")
        if isinstance(fn, dict):
            name = str(fn.get("name") or "").strip()
            raw_args = fn.get("arguments")
        else:
            name = str(call.get("name") or "").strip()
            raw_args = call.get("arguments") if "arguments" in call else call.get("args")
        if raw_args is None or raw_args == "":
            return ToolCall(name=name, arguments={}, call_id=call_id, raw_arguments="")
        if isinstance(raw_args, dict):
            return ToolCall(name=name, arguments=dict(raw_args), call_id=call_id)
        if isinstance(raw_args, str):
            try:
                parsed = json.loads(raw_args)
            except ValueError:
                return ToolCall(
                    name=name,
                    arguments={},
                    call_id=call_id,
                    raw_arguments=raw_args,
                    malformed_arguments=True,
                )
            if not isinstance(parsed, dict):
                return ToolCall(
                    name=name,
                    arguments={},
                    call_id=call_id,
                    raw_arguments=raw_args,
                    malformed_arguments=True,
                )
            return ToolCall(name=name, arguments=parsed, call_id=call_id, raw_arguments=raw_args)
        return ToolCall(name=name, arguments={}, call_id=call_id, malformed_arguments=True)
    if hasattr(call, "name") or hasattr(call, "tool_name"):
        name = str(getattr(call, "name", None) or getattr(call, "tool_name", None) or "").strip()
        call_id = str(getattr(call, "call_id", None) or getattr(call, "id", None) or "")
        raw_args = getattr(call, "arguments", {})
        if raw_args is None or raw_args == "":
            return ToolCall(name=name, arguments={}, call_id=call_id)
        if isinstance(raw_args, dict):
            return ToolCall(name=name, arguments=dict(raw_args), call_id=call_id)
        if isinstance(raw_args, str):
            try:
                parsed = json.loads(raw_args)
            except ValueError:
                return ToolCall(name=name, arguments={}, call_id=call_id, raw_arguments=raw_args, malformed_arguments=True)
            if not isinstance(parsed, dict):
                return ToolCall(name=name, arguments={}, call_id=call_id, raw_arguments=raw_args, malformed_arguments=True)
            return ToolCall(name=name, arguments=parsed, call_id=call_id, raw_arguments=raw_args)
        return ToolCall(name=name, arguments={}, call_id=call_id, malformed_arguments=True)
    return ToolCall(name="", arguments={}, malformed_arguments=True)


def _clean_json_schema_node(node: Any) -> Any:
    """Recursively normalize Pydantic JSON schema into deterministic OpenAI-compatible JSON."""
    if isinstance(node, list):
        return [_clean_json_schema_node(item) for item in node]
    if not isinstance(node, dict):
        return node

    working = dict(node)
    working.pop("title", None)

    any_of = working.get("anyOf")
    if isinstance(any_of, list) and len(any_of) == 2:
        non_null = [b for b in any_of if isinstance(b, dict) and b.get("type") != "null"]
        nulls = [b for b in any_of if isinstance(b, dict) and b.get("type") == "null"]
        if len(non_null) == 1 and len(nulls) == 1:
            merged = dict(non_null[0])
            for k, v in working.items():
                if k != "anyOf" and k not in merged:
                    merged[k] = v
            working = merged

    if working.get("default") is None and "default" in working:
        working.pop("default", None)

    out: Dict[str, Any] = {}
    for key in sorted(working.keys()):
        val = working[key]
        if key == "required" and isinstance(val, list):
            out[key] = sorted(str(item) for item in val)
        else:
            out[key] = _clean_json_schema_node(val)
    return out


def build_parameters_schema(
    args_model: Optional[Type[BaseModel]] = None,
    parameters_override: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Produce a canonically sorted JSON Schema object for an OpenAI tool parameter block."""
    if parameters_override is not None:
        raw = dict(parameters_override)
    elif args_model is not None:
        raw = args_model.model_json_schema()
        raw.pop("$defs", None)
    else:
        raw = {"type": "object", "properties": {}}
    cleaned = _clean_json_schema_node(raw)
    if not isinstance(cleaned, dict):
        return {"properties": {}, "type": "object"}
    cleaned.setdefault("type", "object")
    cleaned.setdefault("properties", {})
    return {k: cleaned[k] for k in sorted(cleaned.keys())}


def _pick_attr(source: Any, *names: str, default: Any = None) -> Any:
    if source is None:
        return default
    for attr in names:
        if isinstance(source, dict) and attr in source and source[attr] is not None:
            return source[attr]
        if hasattr(source, attr):
            val = getattr(source, attr)
            if val is not None:
                return val
    return default


class ToolDeps:
    """Adapter normalizing MonikaDeps, dicts, or explicit provider kwargs for all 8 tool domains."""

    def __init__(
        self,
        *,
        guard: Optional[SecurityGuard] = None,
        notes_dir: Optional[Union[str, Path]] = None,
        diary_dir: Optional[Union[str, Path]] = None,
        reminder_store: Optional[Any] = None,
        memory_store: Optional[Any] = None,
        perception_provider: Optional[Any] = None,
        vision_provider: Optional[Any] = None,
        smarthome_provider: Optional[Any] = None,
        recipe_provider: Optional[Any] = None,
        gift_store_provider: Optional[Any] = None,
        lifekit_provider: Optional[Any] = None,
        proactive_provider: Optional[Any] = None,
        milestone_provider: Optional[Any] = None,
        emotion_hub_provider: Optional[Any] = None,
        sandbox_provider: Optional[Any] = None,
        meme_provider: Optional[Any] = None,
        telegram_provider: Optional[Any] = None,
        privacy_state: Optional[Any] = None,
        mcp_registry: Optional[Any] = None,
        mcp_discovery: Optional[Any] = None,
        trace_store: Optional[Any] = None,
        hitl_manager: Optional[Any] = None,
    ) -> None:
        self.guard = guard
        self.notes_dir = Path(notes_dir) if notes_dir is not None else Path("backend/data/notes")
        self.diary_dir = Path(diary_dir) if diary_dir is not None else self.notes_dir.parent
        self.reminder_store = reminder_store
        self.memory_store = memory_store
        self.perception_provider = perception_provider
        self.vision_provider = vision_provider
        self.smarthome_provider = smarthome_provider
        self.recipe_provider = recipe_provider
        self.gift_store_provider = gift_store_provider
        self.lifekit_provider = lifekit_provider
        self.proactive_provider = proactive_provider
        self.milestone_provider = milestone_provider
        self.emotion_hub_provider = emotion_hub_provider
        self.sandbox_provider = sandbox_provider
        self.meme_provider = meme_provider
        self.telegram_provider = telegram_provider
        self.privacy_state = privacy_state
        self.mcp_registry = mcp_registry
        self.mcp_discovery = mcp_discovery
        self.trace_store = trace_store
        self.hitl_manager = hitl_manager
        self._notes_mgr: Optional[notes_manager.NotesManager] = None

    @classmethod
    def from_any(cls, deps: Any) -> "ToolDeps":
        if isinstance(deps, cls):
            return deps
        notes_dir = _pick_attr(deps, "notes_dir", default=Path("backend/data/notes"))
        diary_dir = _pick_attr(deps, "diary_dir", default=Path(notes_dir).parent)
        return cls(
            guard=_pick_attr(deps, "guard", "security_guard"),
            notes_dir=notes_dir,
            diary_dir=diary_dir,
            reminder_store=_pick_attr(deps, "reminder_store", "reminders"),
            memory_store=_pick_attr(deps, "memory_store", "memory"),
            perception_provider=_pick_attr(deps, "perception_provider", "perception_service", "perception"),
            vision_provider=_pick_attr(deps, "vision_provider", "vision_analyzer", "vision"),
            smarthome_provider=_pick_attr(deps, "smarthome_provider", "smarthome_service", "smarthome"),
            recipe_provider=_pick_attr(deps, "recipe_provider", "recipe_engine", "recipes"),
            gift_store_provider=_pick_attr(deps, "gift_store_provider", "gift_store", "gifts"),
            lifekit_provider=_pick_attr(deps, "lifekit_provider", "lifekit_services", "lifekit"),
            proactive_provider=_pick_attr(deps, "proactive_provider", "proactive_services"),
            milestone_provider=_pick_attr(deps, "milestone_provider", "milestone_engine", "milestones"),
            emotion_hub_provider=_pick_attr(deps, "emotion_hub_provider", "emotion_hub"),
            sandbox_provider=_pick_attr(deps, "sandbox_provider", "sandbox_executor", "sandbox"),
            meme_provider=_pick_attr(deps, "meme_provider", "meme_service", "memes"),
            telegram_provider=_pick_attr(deps, "telegram_provider", "telegram_bridge", "telegram"),
            privacy_state=_pick_attr(deps, "privacy_state"),
            mcp_registry=_pick_attr(deps, "mcp_registry"),
            mcp_discovery=_pick_attr(deps, "mcp_discovery"),
            trace_store=_pick_attr(deps, "trace_store"),
            hitl_manager=_pick_attr(deps, "hitl_manager", "hitl"),
        )

    @property
    def notes(self) -> notes_manager.NotesManager:
        if self._notes_mgr is None:
            self._notes_mgr = notes_manager.NotesManager(self.notes_dir)
        return self._notes_mgr

    @staticmethod
    def resolve(provider_or_obj: Any) -> Any:
        return provider_or_obj() if callable(provider_or_obj) else provider_or_obj

    def is_smarthome_enabled(self) -> bool:
        sh = self.resolve(self.smarthome_provider)
        return bool(sh is not None and getattr(sh, "enabled", False))

    def get_hitl_manager(self) -> Optional[Any]:
        if self.hitl_manager is not None:
            return self.hitl_manager
        if self.mcp_registry is not None and hasattr(self.mcp_registry, "hitl"):
            return self.mcp_registry.hitl
        return None


def require_str(args: Dict[str, Any], key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ToolError("Параметр '%s' обязателен" % key)
    return value.strip()


def parse_int(args: Dict[str, Any], key: str, default: int) -> int:
    value = args.get(key, default)
    if value is None:
        return default
    if isinstance(value, bool):
        raise ToolError("Параметр '%s' должен быть числом" % key)
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ToolError("Параметр '%s' должен быть числом" % key) from exc


CheckFn = Callable[[Any, ToolDeps], Tuple[bool, str]]
ToolHandler = Callable[[Dict[str, Any], Any, ToolDeps], Awaitable[Dict[str, Any]]]


@dataclass(frozen=True)
class ToolSpec:
    """Declarative definition for one active agent tool."""

    name: str
    domain: str
    description: str
    handler: ToolHandler
    args_model: Optional[Type[BaseModel]] = None
    parameters_override: Optional[Dict[str, Any]] = None
    check_fn: Optional[CheckFn] = None
    read_only: bool = True
    mutating: bool = False
    exfiltration_read: bool = False
    external_tainted: bool = False
    requires_hitl: bool = False
    group: str = ""

    def to_openai_schema(self) -> Dict[str, Any]:
        return {
            "function": {
                "description": self.description,
                "name": self.name,
                "parameters": build_parameters_schema(self.args_model, self.parameters_override),
            },
            "type": "function",
        }

    def validate_args(self, raw_args: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        payload = dict(raw_args or {})
        if self.args_model is None:
            return payload
        try:
            validated = self.args_model.model_validate(payload)
        except ValidationError as exc:
            first = exc.errors()[0] if exc.errors() else {}
            loc = ".".join(str(p) for p in first.get("loc", ()))
            msg = first.get("msg", "некорректные аргументы")
            raise ToolError(f"Некорректные аргументы для '{self.name}' ({loc}): {msg}") from exc
        data = validated.model_dump(exclude_none=False)
        for k, v in payload.items():
            if k not in data:
                data[k] = v
        return data


class BaseToolset:
    """Base class for each of the 8 tool domain modules."""

    domain: str = "core"

    def build_specs(self) -> List[ToolSpec]:
        raise NotImplementedError
