"""Unified ToolRouter with frozen sorted BC-5 schemas, safety budgets (2200/8000), and inspection pipeline."""
from __future__ import annotations

import copy
import hashlib
import json
import uuid
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union

from backend.agent.tools.base import (
    BaseToolset,
    ToolCall,
    ToolDeps,
    ToolError,
    ToolResult,
    ToolSpec,
    normalize_tool_call,
)
from backend.agent.tools.inspectors import (
    ApprovalInspector,
    DomainPolicyInspector,
    InspectionVerdict,
    RepetitionInspector,
    SecurityInspector,
    ToolInspectionPipeline,
)
from backend.agent.tools.policies import (
    DEFAULT_MAX_MCP_CALLS_PER_TURN,
    MAX_SINGLE_TOOL_CHARS,
    MAX_TOTAL_TOOL_CHARS,
    TAINTED_EXTERNAL_TOOLS,
    canonical_mas_action_key,
    is_sensitive_mcp_tool,
    resolve_turn_meta,
)
from backend.hygiene.budget import get_turn_hygiene_context, truncate_preserving_fence
from backend.hygiene.prompt_fence import TrustTier, detect_prompt_injection, fence_external_data
from backend.observability.trace_context import sanitize_trace_payload, start_span


@dataclass
class TurnToolBudget:
    """Enforces per-tool (2200 chars) and per-turn cumulative (8000 chars) result caps with fence preservation."""

    max_single_tool_chars: int = MAX_SINGLE_TOOL_CHARS
    max_total_tool_chars: int = MAX_TOTAL_TOOL_CHARS
    cumulative_chars: int = 0

    def format_result(
        self,
        tool_name: str,
        payload: Dict[str, Any],
        *,
        is_external: bool = False,
        nonce: Optional[str] = None,
    ) -> Tuple[str, bool, bool, List[str]]:
        """Return `(serialized_text, was_truncated, tainted, injection_hits)`."""
        tainted = bool(payload.get("tainted", False)) if isinstance(payload, dict) else False
        injection_hits: List[str] = list(payload.get("injection_hits") or []) if isinstance(payload, dict) else []
        truncated = False

        if isinstance(payload, dict) and payload.get("_mcp_fenced") and payload.get("fenced_text"):
            raw_fenced = str(payload["fenced_text"])
            serialized = truncate_preserving_fence(raw_fenced, self.max_single_tool_chars)
            truncated = len(serialized) < len(raw_fenced)
            tainted = tainted or bool(injection_hits)
        else:
            raw_json = json.dumps(payload, ensure_ascii=False)
            if len(raw_json) > self.max_single_tool_chars:
                raw_json = raw_json[: self.max_single_tool_chars]
                truncated = True
            if is_external or tainted:
                fenced = fence_external_data(
                    raw_json,
                    tier=TrustTier.TIER_C_UNTRUSTED,
                    source=tool_name or "tool",
                    nonce=nonce,
                    max_chars=self.max_single_tool_chars,
                )
                serialized = truncate_preserving_fence(fenced.text, self.max_single_tool_chars)
                if len(serialized) < len(fenced.text):
                    truncated = True
                tainted = True
                for hit in fenced.injection_hits:
                    if hit not in injection_hits:
                        injection_hits.append(hit)
            else:
                serialized = raw_json

        remaining = self.max_total_tool_chars - self.cumulative_chars
        if remaining <= 120:
            serialized = json.dumps(
                {"truncated": True, "reason": "tool_context_budget_reached"},
                ensure_ascii=False,
            )
            truncated = True
        elif len(serialized) > remaining:
            serialized = truncate_preserving_fence(
                serialized,
                max(120, remaining),
                suffix="...[truncated]",
            )
            truncated = True

        self.cumulative_chars += len(serialized)
        return serialized, truncated, tainted, injection_hits


class ToolRouter:
    """Central router owning 8 domain toolsets, frozen sorted BC-5 schemas, and ToolInspectionPipeline."""

    _DEPS_ATTRS = frozenset({
        "guard", "notes_dir", "diary_dir", "reminder_store", "memory_store",
        "perception_provider", "vision_provider", "smarthome_provider", "recipe_provider",
        "gift_store_provider", "lifekit_provider", "proactive_provider", "milestone_provider",
        "emotion_hub_provider", "sandbox_provider", "meme_provider", "telegram_provider",
        "privacy_state", "mcp_registry", "mcp_discovery", "trace_store", "hitl_manager", "notes",
    })

    def __init__(
        self,
        deps: Any = None,
        toolsets: Any = None,
        *,
        pipeline: Optional[ToolInspectionPipeline] = None,
        max_single_tool_chars: int = MAX_SINGLE_TOOL_CHARS,
        max_total_tool_chars: int = MAX_TOTAL_TOOL_CHARS,
        max_mcp_calls_per_turn: int = DEFAULT_MAX_MCP_CALLS_PER_TURN,
        **provider_kwargs: Any,
    ) -> None:
        from pathlib import Path as _Path
        from backend.security.guard import SecurityGuard as _SecGuard

        if isinstance(deps, _SecGuard) or (deps is None and provider_kwargs) or isinstance(toolsets, (str, _Path)):
            guard_val = deps if isinstance(deps, _SecGuard) else provider_kwargs.pop("guard", None)
            notes_val = toolsets if isinstance(toolsets, (str, _Path)) else provider_kwargs.pop("notes_dir", None)
            self.deps = ToolDeps(guard=guard_val, notes_dir=notes_val, **provider_kwargs)
            resolved_toolsets: Sequence[BaseToolset] = ()
            from backend.agent.tools.domains import build_all_domain_toolsets

            resolved_toolsets = build_all_domain_toolsets()
        else:
            self.deps = ToolDeps.from_any(deps)
            if toolsets is None:
                from backend.agent.tools.domains import build_all_domain_toolsets

                resolved_toolsets = build_all_domain_toolsets()
            else:
                resolved_toolsets = toolsets

        self.max_single_tool_chars = int(max_single_tool_chars)
        self.max_total_tool_chars = int(max_total_tool_chars)
        self._toolsets: Dict[str, BaseToolset] = {}
        self._specs: Dict[str, ToolSpec] = {}
        self._frozen_schemas: Optional[Tuple[Dict[str, Any], ...]] = None

        for ts in resolved_toolsets:
            self._toolsets[ts.domain] = ts
            for spec in ts.build_specs():
                if spec.name in self._specs:
                    raise ValueError(f"Duplicate tool registration: {spec.name}")
                self._specs[spec.name] = spec

        self._repetition_inspector = RepetitionInspector(max_mcp_calls_per_turn=max_mcp_calls_per_turn)
        self._approval_inspector = ApprovalInspector(self.deps, self._specs)
        self.pipeline = pipeline or ToolInspectionPipeline(
            [
                SecurityInspector(self.deps),
                self._approval_inspector,
                self._repetition_inspector,
                DomainPolicyInspector(self.deps, self._specs),
            ],
            trace_store=self.deps.trace_store,
        )

    def __getattr__(self, item: str) -> Any:
        if item in self._DEPS_ATTRS:
            deps = self.__dict__.get("deps")
            if deps is not None:
                return getattr(deps, item)
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {item!r}")

    def __setattr__(self, key: str, value: Any) -> None:
        if key in self._DEPS_ATTRS and "deps" in self.__dict__:
            setattr(self.__dict__["deps"], key, value)
            if key == "trace_store" and "pipeline" in self.__dict__ and self.__dict__["pipeline"] is not None:
                self.__dict__["pipeline"].trace_store = value
            return
        super().__setattr__(key, value)

    @classmethod
    def build_default(cls, deps: Any, **kwargs: Any) -> "ToolRouter":
        from backend.agent.tools.domains import build_all_domain_toolsets

        return cls(deps, build_all_domain_toolsets(), **kwargs)

    @classmethod
    def from_providers(
        cls,
        guard: Optional[Any] = None,
        notes_dir: Optional[Any] = None,
        **kwargs: Any,
    ) -> "ToolRouter":
        """Build default ToolRouter directly from SecurityGuard, notes_dir, and provider kwargs."""
        return cls.build_default(ToolDeps(guard=guard, notes_dir=notes_dir, **kwargs))

    def specs(self, allowed_names: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
        """Return frozen canonical schemas (optionally filtered by allowed_names for read-only discovery/MCP)."""
        all_schemas = self.export_frozen_schemas()
        if allowed_names is None:
            return all_schemas
        allow_set = {str(n) for n in allowed_names}
        return [s for s in all_schemas if (s.get("function") or {}).get("name") in allow_set]

    def select_turn_specs(self, user_message: str = "", *, channel: str = "mas") -> List[Dict[str, Any]]:
        """Keyword/channel-scoped subset helper for diagnostics/discovery (TurnEngine uses export_frozen_schemas per BC-5)."""
        ch = str(channel or "mas").strip().lower()
        if ch == "proactive":
            from backend.agent.tools.policies import PROACTIVE_TOOL_NAMES, evaluate_proactive_tool_access

            hyg = get_turn_hygiene_context()
            ps = self.deps.privacy_state
            guest = bool(getattr(ps, "guest_mode", False)() if callable(getattr(ps, "guest_mode", False)) else getattr(ps, "guest_mode", False))
            shield = bool(ps.is_privacy_shield()) if (ps is not None and hasattr(ps, "is_privacy_shield")) else False
            tainted = bool(getattr(hyg, "tainted", False)) if hyg is not None else False
            inj = bool(getattr(hyg, "injection_detected", False)) if hyg is not None else False
            sens_read = bool(getattr(hyg, "sensitive_archive_read", False)) if hyg is not None else False
            sh_on = self.deps.is_smarthome_enabled()

            allowed_names: List[str] = []
            for tname in sorted(PROACTIVE_TOOL_NAMES):
                if tname not in self._specs:
                    continue
                ok, _ = evaluate_proactive_tool_access(
                    tname,
                    guest_mode=guest,
                    privacy_shield=shield,
                    tainted=tainted,
                    injection_detected=inj,
                    sensitive_archive_read=sens_read,
                    smarthome_enabled=sh_on,
                )
                if ok:
                    allowed_names.append(tname)
            result_specs = self.specs(allowed_names=allowed_names)
            mreg = self.deps.mcp_registry
            if mreg is not None and getattr(mreg, "is_enabled", lambda: False)():
                for meta in mreg.list_tools_metadata():
                    full_name = str(meta.get("openai_name") or "")
                    sid = str(meta.get("server_id") or "")
                    raw_tname = str(meta.get("tool_name") or "")
                    if not full_name:
                        continue
                    ok, _ = evaluate_proactive_tool_access(
                        full_name,
                        tool_meta=meta,
                        server_id=sid,
                        guest_mode=guest,
                        privacy_shield=shield,
                        tainted=tainted,
                        injection_detected=inj,
                        sensitive_archive_read=sens_read,
                        smarthome_enabled=sh_on,
                    )
                    if ok:
                        result_specs.append({
                            "type": "function",
                            "function": {
                                "name": full_name,
                                "description": str(meta.get("description") or raw_tname),
                                "parameters": {"type": "object", "properties": {}},
                            },
                        })
            return result_specs

        low = str(user_message or "").lower()
        core = {
            "get_date_context", "get_weather", "system_info", "mas_action", "discover_tools",
            "search_memory", "remember_fact", "search_web", "list_reminders", "set_reminder",
            "complete_reminder", "read_diary", "write_note", "read_note",
            "search_mcp_tools", "call_mcp_tool",
        }
        if any(k in low for k in ("музык", "трек", "песн", "включ", "тихо", "послуш", "music", "play", "song")):
            core.update({"room_music_play", "room_music_search", "room_music_pause", "room_music_stop", "room_music_volume"})
        if any(k in low for k in ("свет", "ламп", "дом", "умный", "приглуш", "кондиц", "телевиз", "климат", "light", "ha_")):
            core.update({"ha_list_devices", "ha_get_state", "ha_control_device", "ha_activate_scene", "ha_camera_snapshot"})
        if any(k in low for k in ("экран", "скрин", "монитор", "screen")):
            core.update({"request_screen_glance", "search_screen_memory"})
        if any(k in low for k in ("файл", "папк", "код", "file", "dir")):
            core.update({"read_file", "list_dir"})
        if any(k in low for k in ("подар", "gift")):
            core.add("get_gift_history")
        return self.specs(allowed_names=core)

    @property
    def names(self) -> List[str]:
        return sorted(self._specs.keys())

    @property
    def domains(self) -> List[str]:
        return sorted(self._toolsets.keys())

    def get_spec(self, name: str) -> Optional[ToolSpec]:
        return self._specs.get(name)

    def has_tool(self, name: str) -> bool:
        if name in self._specs:
            return True
        reg = self.deps.mcp_registry
        return bool(reg is not None and hasattr(reg, "has_tool") and reg.has_tool(name))

    def export_frozen_schemas(self) -> List[Dict[str, Any]]:
        """Return ONE deterministically sorted canonical schema list identical across all channels (BC-5)."""
        if self._frozen_schemas is None:
            built = [self._specs[name].to_openai_schema() for name in sorted(self._specs.keys())]
            self._frozen_schemas = tuple(built)
        return copy.deepcopy(list(self._frozen_schemas))

    def schema_sha256(self) -> str:
        blob = json.dumps(self.export_frozen_schemas(), sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def describe(self) -> List[Dict[str, Any]]:
        """Public, secret-free tool catalog for Dashboard and /api/tools."""
        guard = self.deps.guard
        return [
            {
                "name": spec.name,
                "domain": spec.domain,
                "description": spec.description,
                "allowed": bool(guard.is_allowed(spec.name)) if guard is not None else True,
            }
            for spec in (self._specs[n] for n in sorted(self._specs.keys()))
        ]

    def new_turn_budget(self) -> TurnToolBudget:
        return TurnToolBudget(
            max_single_tool_chars=self.max_single_tool_chars,
            max_total_tool_chars=self.max_total_tool_chars,
        )

    def dedup_inline_actions(self, turn_id: str, raw_actions: Iterable[str]) -> List[str]:
        """Deduplicate inline JSON actions against already executed MAS actions in the same turn."""
        rep = self.pipeline.get_inspector(RepetitionInspector) or self._repetition_inspector
        return rep.dedup_inline_actions(turn_id, raw_actions)

    def inspect_call(self, ctx: Any, call: Union[ToolCall, Dict[str, Any]]) -> InspectionVerdict:
        return self.pipeline.inspect(ctx, call)

    async def execute(
        self,
        ctx: Any,
        call: Union[ToolCall, Dict[str, Any], None] = None,
        *,
        budget: Optional[TurnToolBudget] = None,
        skip_inspection: bool = False,
        **kwargs: Any,
    ) -> Any:
        if isinstance(ctx, str):
            raw_args = call if isinstance(call, dict) else {}
            ephemeral_ctx = kwargs.pop("ctx", None)
            if ephemeral_ctx is None:
                from types import SimpleNamespace

                pflags: Dict[str, Any] = {}
                if "turn_tainted" in kwargs:
                    pflags["tainted"] = bool(kwargs.pop("turn_tainted"))
                elif "tainted" in kwargs:
                    pflags["tainted"] = bool(kwargs.pop("tainted"))
                if "tainted_policy" in kwargs:
                    pflags["tainted_policy"] = kwargs.pop("tainted_policy")
                if "hitl_approved" in kwargs:
                    pflags["hitl_approved"] = bool(kwargs.pop("hitl_approved"))
                if "injection_detected" in kwargs:
                    pflags["injection_detected"] = bool(kwargs.pop("injection_detected"))
                if "tainted_sources" in kwargs:
                    pflags["tainted_sources"] = kwargs.pop("tainted_sources")
                ephemeral_ctx = SimpleNamespace(
                    turn_id=f"direct_{uuid.uuid4().hex[:10]}",
                    channel=kwargs.pop("channel", None),
                    privacy_flags=pflags,
                )
            return await self.execute_raw(ctx, raw_args, ctx=ephemeral_ctx)
        tool_call = normalize_tool_call(call if call is not None else {})
        meta = resolve_turn_meta(ctx, self.deps.privacy_state)
        hyg = get_turn_hygiene_context()
        eff_budget = budget if budget is not None else self.new_turn_budget()

        if tool_call.malformed_arguments:
            err = "Некорректные аргументы инструмента"
            data = {"error": err, "status": "error"}
            ser, trunc, _, _ = eff_budget.format_result(tool_call.name, data)
            return ToolResult(tool_call.name, tool_call.call_id, False, data, ser, "error", err, truncated=trunc)

        if not skip_inspection:
            verdict = self.pipeline.inspect(ctx, tool_call)
            if verdict.decision == "deny":
                if verdict.inspector == "RepetitionInspector" and verdict.metadata.get("deduplicated"):
                    canon = str(verdict.metadata.get("canonical_action") or "")
                    data = {"queued": True, "action": canon, "deduplicated": True}
                    ser, trunc, _, _ = eff_budget.format_result(tool_call.name, data)
                    return ToolResult(
                        tool_name=tool_call.name,
                        call_id=tool_call.call_id,
                        ok=True,
                        data=data,
                        serialized=ser,
                        status="deduplicated",
                        deduplicated=True,
                        truncated=trunc,
                    )
                data = {"error": verdict.reason, "status": "denied", "inspector": verdict.inspector}
                ser, trunc, _, _ = eff_budget.format_result(tool_call.name, data)
                return ToolResult(
                    tool_name=tool_call.name,
                    call_id=tool_call.call_id,
                    ok=False,
                    data=data,
                    serialized=ser,
                    status="denied",
                    error=verdict.reason,
                    truncated=trunc,
                )

            if verdict.decision == "ask":
                appr = self.pipeline.get_inspector(ApprovalInspector) or self._approval_inspector
                card = appr.record_pending_approval(ctx, tool_call, verdict)
                data = {"ok": False, "status": "hitl_pending", "hitl": card, "reason": verdict.reason}
                ser, trunc, _, _ = eff_budget.format_result(tool_call.name, data)
                return ToolResult(
                    tool_name=tool_call.name,
                    call_id=tool_call.call_id,
                    ok=False,
                    data=data,
                    serialized=ser,
                    status="ask",
                    error=verdict.reason,
                    pending_approval=card,
                    truncated=trunc,
                )

        spec = self._specs.get(tool_call.name)
        is_direct_mcp = bool(spec is None and self.deps.mcp_registry is not None and self.deps.mcp_registry.has_tool(tool_call.name))

        if meta.channel == "proactive" and hyg is not None:
            self._maybe_mark_sensitive_read(tool_call, hyg)

        with start_span(f"tool:{tool_call.name}", kind="tool", attributes={"args": tool_call.arguments}) as sp:
            try:
                if is_direct_mcp:
                    raw_result = await self.deps.mcp_registry.execute_tool_by_full_name(
                        tool_call.name,
                        dict(tool_call.arguments),
                        channel=meta.channel,
                        nonce=meta.nonce,
                        hitl_approved=meta.hitl_approved,
                    )
                elif spec is not None:
                    validated = spec.validate_args(tool_call.arguments)
                    if self.deps.guard is not None and not self.deps.guard.check(tool_call.name, validated):
                        raise ToolError(f"Действие запрещено профилем безопасности: {tool_call.name}")
                    raw_result = await spec.handler(validated, ctx, self.deps)
                else:
                    raise ToolError(f"Неизвестный инструмент: {tool_call.name}")
            except Exception as exc:
                err_msg = str(exc)
                if sp is not None:
                    sp.set_status("error", err_msg)
                data = {"error": err_msg, "status": "error"}
                ser, trunc, _, _ = eff_budget.format_result(tool_call.name, data)
                return ToolResult(
                    tool_name=tool_call.name,
                    call_id=tool_call.call_id,
                    ok=False,
                    data=data,
                    serialized=ser,
                    status="error",
                    error=err_msg,
                    truncated=trunc,
                )

            if sp is not None:
                sp.set_attribute("result", sanitize_trace_payload(raw_result))

        rep = self.pipeline.get_inspector(RepetitionInspector) or self._repetition_inspector
        rep.record_execution(meta.turn_id, tool_call)

        if isinstance(raw_result, dict) and raw_result.get("status") == "hitl_pending":
            ser, trunc, _, _ = eff_budget.format_result(tool_call.name, raw_result)
            return ToolResult(
                tool_name=tool_call.name,
                call_id=tool_call.call_id,
                ok=False,
                data=raw_result,
                serialized=ser,
                status="ask",
                error=str(raw_result.get("message") or "hitl_pending"),
                pending_approval=raw_result.get("hitl"),
                truncated=trunc,
            )

        is_external = (
            (spec is not None and spec.external_tainted)
            or tool_call.name in TAINTED_EXTERNAL_TOOLS
            or tool_call.name in ("capability_call", "call_mcp_tool")
            or is_direct_mcp
        )
        ser, trunc, tainted, inj_hits = eff_budget.format_result(
            tool_call.name,
            raw_result if isinstance(raw_result, dict) else {"value": raw_result},
            is_external=is_external,
            nonce=meta.nonce,
        )
        if is_external and hyg is not None:
            all_hits = list(inj_hits) or detect_prompt_injection(str(raw_result))
            hyg.mark_tainted(tool_call.name or "tool", injection=bool(all_hits))

        await self._record_milestones(tool_call.name, raw_result, meta.channel)

        queued_actions: List[str] = []
        if tool_call.name == "mas_action" and isinstance(raw_result, dict) and raw_result.get("queued") and raw_result.get("action"):
            canon = canonical_mas_action_key(raw_result["action"]) or str(raw_result["action"])
            queued_actions.append(canon)

        return ToolResult(
            tool_name=tool_call.name,
            call_id=tool_call.call_id,
            ok=True,
            data=raw_result if isinstance(raw_result, dict) else {"value": raw_result},
            serialized=ser,
            status="ok",
            tainted=tainted,
            injection_hits=inj_hits,
            queued_mas_actions=queued_actions,
            truncated=trunc,
        )

    async def execute_raw(self, name: str, args: Optional[Dict[str, Any]] = None, *, ctx: Any = None) -> Dict[str, Any]:
        """Convenience wrapper returning payload dict or raising ToolError on failure/denial/HITL."""
        res = await ToolRouter.execute(self, ctx, ToolCall(name=name, arguments=dict(args or {})))
        if res.status == "ask":
            raise ToolError(f"Требуется HITL подтверждение для '{name}': {res.error or 'hitl_required'}")
        if res.status in ("error", "denied"):
            raise ToolError(res.error or f"Tool '{name}' failed")
        return res.data

    def _check_tainted_gate(
        self,
        name: str,
        args: Optional[Dict[str, Any]] = None,
        *,
        channel: str = "mas",
        tainted_policy: str = "balanced",
        tainted: bool = True,
        injection_detected: bool = False,
        hitl_approved: bool = False,
        tainted_sources: Optional[Iterable[str]] = None,
        passive_context: bool = False,
    ) -> None:
        """Backward-compatible helper delegating taint checks to SecurityInspector."""
        from types import SimpleNamespace

        norm_ch = "mas" if str(channel or "").strip().lower() == "spaceroom" else str(channel or "mas").strip().lower()
        pflags: Dict[str, Any] = {
            "tainted": bool(tainted),
            "tainted_policy": str(tainted_policy or "balanced").strip().lower(),
            "injection_detected": bool(injection_detected),
            "injection_hits": 1 if injection_detected else 0,
            "hitl_approved": bool(hitl_approved),
            "passive_context_hint": bool(passive_context),
        }
        if tainted_sources is not None:
            pflags["tainted_sources"] = list(tainted_sources)
        ctx = SimpleNamespace(turn_id=f"gate_{uuid.uuid4().hex[:8]}", channel=norm_ch, privacy_flags=pflags)
        sec = self.pipeline.get_inspector(SecurityInspector) or SecurityInspector(self.deps)
        verdict = sec.inspect(ctx, ToolCall(name=name, arguments=dict(args or {})))
        if verdict.decision == "ask":
            raise ToolError(f"Требуется HITL подтверждение для '{name}': {verdict.reason}")
        if verdict.decision == "deny":
            raise ToolError(verdict.reason)

    def discover_tools(
        self,
        query: str = "",
        group: Optional[str] = None,
        *,
        channel: str = "mas",
        tainted: bool = False,
        injection_detected: bool = False,
        sensitive_archive_read: bool = False,
    ) -> Dict[str, Any]:
        """Synchronous discovery wrapper delegating to mcp_bridge._handle_discover_tools."""
        import asyncio
        from types import SimpleNamespace
        from backend.agent.tools.domains.mcp_bridge import _handle_discover_tools

        ctx = SimpleNamespace(
            turn_id=f"disc_{uuid.uuid4().hex[:8]}",
            channel=channel,
            privacy_flags={
                "tainted": bool(tainted),
                "injection_detected": bool(injection_detected),
                "sensitive_archive_read": bool(sensitive_archive_read),
            },
        )
        coro = _handle_discover_tools({"query": query, "group": group}, ctx, self.deps)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coro)
        # Running loop fallback: compute synchronously via a fresh event loop in a helper thread.
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, coro).result(timeout=5.0)

    def _dispatch(self, name: str, args: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Synchronous dispatch compatibility helper for unit tests."""
        import asyncio

        spec = self._specs.get(name)
        if spec is None:
            raise ToolError(f"Неизвестный инструмент: {name}")
        validated = spec.validate_args(dict(args or {}))
        coro = spec.handler(validated, None, self.deps)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coro)
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, coro).result(timeout=5.0)

    @staticmethod
    def _maybe_mark_sensitive_read(tool_call: ToolCall, hyg: Any) -> None:
        target = tool_call.name
        sid: Optional[str] = None
        if target == "call_mcp_tool":
            sid = str((tool_call.arguments or {}).get("server_id") or "").strip() or None
            target = str((tool_call.arguments or {}).get("full_name") or (tool_call.arguments or {}).get("tool_name") or "")
        if is_sensitive_mcp_tool(target, server_id=sid):
            hyg.mark_sensitive_archive_read()

    async def _record_milestones(self, name: str, res: Any, channel: str) -> None:
        me = self.deps.resolve(self.deps.milestone_provider)
        if me is None or not hasattr(me, "record_capability_success") or not isinstance(res, dict) or res.get("error"):
            return
        cap_map = {
            "search_web": ("first_web_search", lambda r: bool(r.get("results"))),
            "get_weather": ("first_weather_real", lambda r: bool(r)),
            "lifekit_weather_168h": ("minor_first_weather_outfit", lambda r: bool(r.get("clothing") or r.get("clothing_advice") or r.get("city"))),
            "lifekit_recipe_save": ("first_lifekit_recipe", lambda r: bool(r.get("id") or r.get("title"))),
        }
        if name not in cap_map:
            return
        cid, pred = cap_map[name]
        try:
            if pred(res):
                await me.record_capability_success(cid, channel=str(channel or "tool"), context_meta={"tool": name})
        except Exception:
            pass
