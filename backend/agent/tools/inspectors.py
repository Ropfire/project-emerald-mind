"""ToolInspectionPipeline with strict Deny > Ask > Allow precedence and TraceStore verdict logging."""
from __future__ import annotations

import asyncio
import json
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Literal, Optional, Sequence, Tuple, Union

from backend.agent.tools.base import ToolCall, ToolDeps, ToolSpec, normalize_tool_call
from backend.agent.tools.policies import (
    DEFAULT_MAX_MCP_CALLS_PER_TURN,
    EXFILTRATION_READ_TOOLS,
    IDLE_TOOL_NAMES,
    MEMORY_WRITE_TOOLS,
    MUTATING_AND_HA_TOOLS,
    PASSIVE_AMBIENT_TAINT_SOURCES,
    PASSIVE_CONTEXT_SAFE_TOOLS,
    PROACTIVE_EGRESS_TOOLS,
    canonical_mas_action_key,
    evaluate_proactive_tool_access,
    find_android_protected_ha_domain,
    is_proactive_readonly_mcp_tool,
    parse_mcp_tool_name,
    resolve_turn_meta,
)
from backend.mcp.security import DEFAULT_HITL_TOOLS, is_guest_mode_blocked, is_hard_denied
from backend.observability.trace_context import get_current_trace
from backend.security.action_log import log_action

InspectionDecision = Literal["allow", "ask", "deny"]
DECISION_RANK: Dict[str, int] = {"allow": 0, "ask": 1, "deny": 2}


@dataclass(frozen=True)
class InspectionVerdict:
    decision: InspectionDecision
    inspector: str
    reason: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)


class BaseInspector:
    """Base class for deterministic synchronous tool-call inspectors."""

    name: str = "BaseInspector"

    def inspect(self, ctx: Any, call: ToolCall) -> InspectionVerdict:
        raise NotImplementedError


def _extract_mcp_target(call: ToolCall, deps: ToolDeps) -> Tuple[Optional[str], Optional[str], Optional[Dict[str, Any]]]:
    """Resolve `(server_id, raw_tool_name, tool_meta)` for call_mcp_tool or direct mcp__* calls."""
    args = call.arguments or {}
    raw_name = call.name
    explicit_sid: Optional[str] = None
    if call.name == "call_mcp_tool":
        explicit_sid = str(args.get("server_id") or "").strip() or None
        raw_name = str(args.get("full_name") or args.get("tool_name") or "").strip()
    elif not (raw_name.startswith(("mcp__", "mcp_")) or (deps.mcp_registry is not None and deps.mcp_registry.has_tool(raw_name))):
        return None, None, None

    reg = deps.mcp_registry
    if reg is not None and raw_name:
        try:
            resolved = reg.resolve_full_name(raw_name) if hasattr(reg, "resolve_full_name") else None
            if resolved is not None:
                sid, raw_tname = resolved
                return sid, raw_tname, _lookup_mcp_meta(reg, sid, raw_tname, raw_name)
            if explicit_sid:
                return explicit_sid, raw_name, _lookup_mcp_meta(reg, explicit_sid, raw_name, raw_name)
        except Exception:
            pass
    sid, raw_tname = parse_mcp_tool_name(raw_name, server_id=explicit_sid)
    return (sid or explicit_sid or None), (raw_tname or raw_name or None), None


def _lookup_mcp_meta(reg: Any, sid: str, raw_tname: str, full_name: str) -> Optional[Dict[str, Any]]:
    try:
        for meta in reg.list_tools_metadata(server_id=sid):
            if meta.get("tool_name") == raw_tname or meta.get("openai_name") == full_name:
                entry = reg.get_server(sid) if hasattr(reg, "get_server") else None
                raw_meta = next((t for t in (getattr(entry, "tools", None) or []) if t.get("name") == raw_tname), None)
                merged = dict(meta)
                if isinstance(raw_meta, dict) and isinstance(raw_meta.get("annotations"), dict):
                    merged["annotations"] = dict(raw_meta["annotations"])
                return merged
    except Exception:
        pass
    return None


class SecurityInspector(BaseInspector):
    """Enforces SecurityGuard profiles, taint/injection/exfiltration gates, MCP red-list, and Android HA locks."""

    name = "SecurityInspector"

    def __init__(self, deps: ToolDeps) -> None:
        self.deps = deps

    def inspect(self, ctx: Any, call: ToolCall) -> InspectionVerdict:
        meta = resolve_turn_meta(ctx, self.deps.privacy_state)
        tname = call.name

        if call.malformed_arguments:
            return InspectionVerdict("deny", self.name, "malformed_tool_arguments")

        # 1. MCP Hard-Deny, Guest Mode, and explicit deny checks (for call_mcp_tool and mcp__* names)
        mcp_sid, mcp_raw, mcp_meta = _extract_mcp_target(call, self.deps)
        if mcp_sid or mcp_raw:
            if is_hard_denied(mcp_sid or "", mcp_raw or ""):
                return InspectionVerdict("deny", self.name, f"mcp_hard_deny:{mcp_sid}:{mcp_raw}")
            if mcp_sid and (meta.guest_mode and _is_sensitive_server(mcp_sid) or is_guest_mode_blocked(mcp_sid, self.deps.privacy_state)):
                return InspectionVerdict("deny", self.name, f"mcp_guest_mode_blocked:{mcp_sid}")
            if self.deps.mcp_registry is not None and mcp_sid and mcp_raw:
                perm = self.deps.mcp_registry.get_tool_permission(mcp_sid, mcp_raw, tool_meta=mcp_meta)
                if perm in ("deny", "hard_deny"):
                    return InspectionVerdict("deny", self.name, f"mcp_permission_{perm}:{mcp_sid}:{mcp_raw}")

        # 2. SecurityGuard profile check for built-in / non-direct-MCP tools
        is_direct_mcp = bool(self.deps.mcp_registry is not None and self.deps.mcp_registry.has_tool(tname))
        if self.deps.guard is not None and not is_direct_mcp:
            if not self.deps.guard.is_allowed(tname):
                try:
                    self.deps.guard.check(tname, dict(call.arguments or {}))
                except Exception:
                    pass
                return InspectionVerdict("deny", self.name, f"security_profile_denied:{tname}")

        # 3. Proactive egress block after sensitive archive read
        if meta.channel == "proactive" and meta.sensitive_archive_read and tname in PROACTIVE_EGRESS_TOOLS:
            return InspectionVerdict("deny", self.name, "proactive_egress_blocked_after_sensitive_read")

        # 4. Android Smart Screen protected HA domains lock
        if meta.channel == "android_screen" and (meta.desk_mode or meta.screen_locked or meta.ingress_mode == "wan"):
            blocked_dom = find_android_protected_ha_domain(
                tname, call.arguments, self.deps.resolve(self.deps.smarthome_provider)
            )
            if blocked_dom:
                return InspectionVerdict("deny", self.name, f"android_protected_ha_domain:{blocked_dom}")

        # 5. Tainted & prompt-injection gate (preserving PASSIVE_CONTEXT_SAFE_TOOLS when injection_hits == 0)
        if meta.tainted or meta.injection_hits > 0:
            is_exfil = tname in EXFILTRATION_READ_TOOLS
            mcp_is_ro = bool(mcp_meta and mcp_meta.get("read_only")) or (
                bool(mcp_raw) and is_proactive_readonly_mcp_tool(mcp_raw or "", tool_meta=mcp_meta, server_id=mcp_sid)
            )
            is_mutating = tname in MUTATING_AND_HA_TOOLS or (tname == "call_mcp_tool" and not mcp_is_ro)
            if is_exfil or is_mutating:
                passive_only = (
                    (bool(meta.tainted_sources) and meta.tainted_sources.issubset(PASSIVE_AMBIENT_TAINT_SOURCES))
                    or meta.passive_context_hint
                ) and meta.injection_hits == 0 and not meta.injection_detected

                if meta.tainted_policy == "strict":
                    return InspectionVerdict("deny", self.name, f"tainted_strict_block:{tname}")

                if meta.tainted_policy == "balanced":
                    if passive_only and tname in PASSIVE_CONTEXT_SAFE_TOOLS and meta.channel in ("mas", "telegram", "dashboard", "proactive"):
                        return InspectionVerdict("allow", self.name, "passive_context_safe_tool")
                    if meta.injection_hits > 0 and not meta.hitl_approved:
                        return InspectionVerdict("deny", self.name, f"tainted_prompt_injection_block:{tname}")
                    if meta.channel in ("proactive", "idle", "recipe"):
                        return InspectionVerdict("deny", self.name, f"tainted_background_block:{tname}")
                    if is_exfil and not meta.hitl_approved:
                        return InspectionVerdict("deny", self.name, f"tainted_exfiltration_block:{tname}")
                    if is_mutating and not meta.hitl_approved:
                        return InspectionVerdict("ask", self.name, f"tainted_mutating_hitl_required:{tname}")
                else:  # relaxed
                    if meta.injection_hits > 0 and not meta.hitl_approved:
                        return InspectionVerdict("deny", self.name, f"tainted_injection_block:{tname}")

        return InspectionVerdict("allow", self.name, "ok")


def _is_sensitive_server(server_id: str) -> bool:
    from backend.mcp.security import is_sensitive_service
    return is_sensitive_service(server_id)


class ApprovalInspector(BaseInspector):
    """Non-blocking HITL (BC-3) inspector returning 'ask' for approval-gated tools and recording cards."""

    name = "ApprovalInspector"

    def __init__(self, deps: ToolDeps, specs: Optional[Dict[str, ToolSpec]] = None) -> None:
        self.deps = deps
        self._specs = specs or {}

    def inspect(self, ctx: Any, call: ToolCall) -> InspectionVerdict:
        meta = resolve_turn_meta(ctx, self.deps.privacy_state)
        if meta.hitl_approved:
            return InspectionVerdict("allow", self.name, "hitl_preapproved")

        tname = call.name
        args = call.arguments or {}
        spec = self._specs.get(tname)

        if spec is not None and spec.requires_hitl:
            return InspectionVerdict("ask", self.name, f"tool_requires_hitl:{tname}")

        if tname == "sandbox_run_python" and bool(args.get("allow_network", False)):
            return InspectionVerdict(
                "ask",
                self.name,
                "sandbox_network_requires_hitl",
                metadata={"server_id": "sandbox", "tool_name": tname},
            )

        mcp_sid, mcp_raw, mcp_meta = _extract_mcp_target(call, self.deps)
        if mcp_sid or mcp_raw:
            req_id = str(args.get("hitl_request_id") or "").strip()
            hitl_mgr = self.deps.get_hitl_manager()
            if req_id and hitl_mgr is not None and mcp_sid and mcp_raw:
                existing = hitl_mgr.get(req_id)
                if isinstance(existing, dict) and existing.get("status") == "approved":
                    return InspectionVerdict("allow", self.name, "hitl_request_approved")

            perm = ""
            if self.deps.mcp_registry is not None and mcp_sid and mcp_raw:
                perm = self.deps.mcp_registry.get_tool_permission(mcp_sid, mcp_raw, tool_meta=mcp_meta)
            low_raw = (mcp_raw or "").lower()
            if perm == "hitl" or low_raw in DEFAULT_HITL_TOOLS:
                return InspectionVerdict(
                    "ask",
                    self.name,
                    f"mcp_hitl_required:{mcp_sid}:{mcp_raw}",
                    metadata={"server_id": mcp_sid or "mcp", "tool_name": mcp_raw or tname},
                )

        return InspectionVerdict("allow", self.name, "ok")

    def record_pending_approval(
        self,
        ctx: Any,
        call: ToolCall,
        verdict: InspectionVerdict,
    ) -> Dict[str, Any]:
        """Register a non-blocking HITL card via existing HITLManager (/api/mcp/hitl)."""
        meta = resolve_turn_meta(ctx, self.deps.privacy_state)
        server_id = str(verdict.metadata.get("server_id") or "monika")
        tool_name = str(verdict.metadata.get("tool_name") or call.name)
        hitl_mgr = self.deps.get_hitl_manager()
        if hitl_mgr is not None and hasattr(hitl_mgr, "create_request"):
            return hitl_mgr.create_request(
                server_id,
                tool_name,
                dict(call.arguments or {}),
                channel=meta.channel,
            )
        return {
            "request_id": f"hitl_{uuid.uuid4().hex[:12]}",
            "server_id": server_id,
            "tool_name": tool_name,
            "channel": meta.channel,
            "summary_ru": f"Требуется подтверждение для инструмента '{tool_name}' ({verdict.reason})",
            "status": "pending",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }


class RepetitionInspector(BaseInspector):
    """Detects per-turn repeated tool calls, enforces MCP call caps, and deduplicates MAS/inline actions."""

    name = "RepetitionInspector"

    def __init__(
        self,
        *,
        max_identical_calls: int = 2,
        max_mcp_calls_per_turn: int = DEFAULT_MAX_MCP_CALLS_PER_TURN,
        max_tracked_turns: int = 128,
    ) -> None:
        self.max_identical_calls = max(1, int(max_identical_calls))
        self.max_mcp_calls_per_turn = max(1, int(max_mcp_calls_per_turn))
        self.max_tracked_turns = max(16, int(max_tracked_turns))
        self._turn_state: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()

    def _state(self, turn_id: str) -> Dict[str, Any]:
        st = self._turn_state.get(turn_id)
        if st is None:
            st = {"counts": {}, "seen_mas_actions": set(), "mcp_calls": 0}
            self._turn_state[turn_id] = st
            while len(self._turn_state) > self.max_tracked_turns:
                self._turn_state.popitem(last=False)
        else:
            self._turn_state.move_to_end(turn_id)
        return st

    @staticmethod
    def _fingerprint(call: ToolCall) -> str:
        try:
            args_blob = json.dumps(call.arguments or {}, sort_keys=True, ensure_ascii=False)
        except TypeError:
            args_blob = str(call.arguments)
        return f"{call.name}::{args_blob}"

    def seed_inline_actions(self, turn_id: str, raw_actions: Iterable[str]) -> List[str]:
        """Normalize, deduplicate, and register inline JSON actions against already-queued turn actions."""
        st = self._state(turn_id or "default")
        deduped: List[str] = []
        for raw in raw_actions or ():
            key = canonical_mas_action_key(raw)
            if not key or key in st["seen_mas_actions"]:
                continue
            st["seen_mas_actions"].add(key)
            deduped.append(key)
        return deduped

    def dedup_inline_actions(self, turn_id: str, raw_actions: Iterable[str]) -> List[str]:
        """Alias for seed_inline_actions() preserving cross-step and inline JSON action dedup."""
        return self.seed_inline_actions(turn_id, raw_actions)

    def record_mas_action(self, turn_id: str, raw_action: Any) -> Optional[str]:
        key = canonical_mas_action_key(raw_action)
        if key:
            self._state(turn_id or "default")["seen_mas_actions"].add(key)
        return key

    def record_execution(self, turn_id: str, call: ToolCall) -> None:
        st = self._state(turn_id or "default")
        fp = self._fingerprint(call)
        st["counts"][fp] = int(st["counts"].get(fp, 0)) + 1
        if call.name == "mas_action":
            self.record_mas_action(turn_id, (call.arguments or {}).get("action"))
        if call.name == "call_mcp_tool" or call.name.startswith(("mcp__", "mcp_")):
            st["mcp_calls"] = int(st.get("mcp_calls", 0)) + 1

    def reset_turn(self, turn_id: str) -> None:
        self._turn_state.pop(turn_id, None)

    def inspect(self, ctx: Any, call: ToolCall) -> InspectionVerdict:
        meta = resolve_turn_meta(ctx)
        st = self._state(meta.turn_id)

        if call.name == "mas_action":
            key = canonical_mas_action_key((call.arguments or {}).get("action"))
            if key is not None and key in st["seen_mas_actions"]:
                return InspectionVerdict(
                    "deny",
                    self.name,
                    f"duplicate_mas_action:{key}",
                    metadata={"deduplicated": True, "canonical_action": key},
                )

        if call.name == "call_mcp_tool" or call.name.startswith(("mcp__", "mcp_")):
            if int(st.get("mcp_calls", 0)) >= self.max_mcp_calls_per_turn:
                return InspectionVerdict("deny", self.name, f"mcp_loop_cap:{self.max_mcp_calls_per_turn}")

        fp = self._fingerprint(call)
        if int(st["counts"].get(fp, 0)) >= self.max_identical_calls:
            return InspectionVerdict("deny", self.name, f"repeated_tool_call:{call.name}")

        return InspectionVerdict("allow", self.name, "ok")


class DomainPolicyInspector(BaseInspector):
    """Enforces channel/mode rules (proactive/idle/capabilities/allow_memory_write) and ToolSpec.check_fn()."""

    name = "DomainPolicyInspector"

    def __init__(self, deps: ToolDeps, specs: Dict[str, ToolSpec]) -> None:
        self.deps = deps
        self._specs = specs

    def inspect(self, ctx: Any, call: ToolCall) -> InspectionVerdict:
        meta = resolve_turn_meta(ctx, self.deps.privacy_state)
        tname = call.name
        spec = self._specs.get(tname)
        is_direct_mcp = bool(self.deps.mcp_registry is not None and self.deps.mcp_registry.has_tool(tname))

        if spec is None and not is_direct_mcp:
            return InspectionVerdict("deny", self.name, f"unknown_tool:{tname}")

        if not meta.allow_memory_write and tname in MEMORY_WRITE_TOOLS:
            return InspectionVerdict("deny", self.name, f"memory_write_disallowed:{tname}")

        if tname == "mas_action" and not meta.supports_mas_actions:
            return InspectionVerdict("deny", self.name, "mas_actions_unsupported_on_channel")

        if meta.mode == "idle" or meta.channel == "idle":
            if meta.max_tool_calls == 0:
                return InspectionVerdict("deny", self.name, "idle_tools_disabled")
            if tname not in IDLE_TOOL_NAMES:
                return InspectionVerdict("deny", self.name, f"idle_tool_not_allowed:{tname}")

        if meta.mode == "proactive" or meta.channel == "proactive":
            if tname == "call_mcp_tool":
                mcp_sid, mcp_raw, mcp_meta = _extract_mcp_target(call, self.deps)
                if not mcp_raw:
                    return InspectionVerdict("deny", self.name, "proactive_empty_mcp_target")
                ok, reason = evaluate_proactive_tool_access(
                    mcp_raw,
                    tool_meta=mcp_meta,
                    server_id=mcp_sid,
                    guest_mode=meta.guest_mode,
                    privacy_shield=meta.privacy_shield,
                    tainted=meta.tainted,
                    injection_detected=meta.injection_detected,
                    sensitive_archive_read=meta.sensitive_archive_read,
                    smarthome_enabled=self.deps.is_smarthome_enabled(),
                )
                if not ok:
                    return InspectionVerdict("deny", self.name, reason)
            else:
                mcp_sid, _, mcp_meta = _extract_mcp_target(call, self.deps)
                ok, reason = evaluate_proactive_tool_access(
                    tname,
                    tool_meta=mcp_meta,
                    server_id=mcp_sid,
                    guest_mode=meta.guest_mode,
                    privacy_shield=meta.privacy_shield,
                    tainted=meta.tainted,
                    injection_detected=meta.injection_detected,
                    sensitive_archive_read=meta.sensitive_archive_read,
                    smarthome_enabled=self.deps.is_smarthome_enabled(),
                )
                if not ok:
                    return InspectionVerdict("deny", self.name, reason)

        if spec is not None and spec.check_fn is not None:
            available, reason = spec.check_fn(ctx, self.deps)
            if not available:
                return InspectionVerdict("deny", self.name, reason or f"tool_unavailable:{tname}")

        return InspectionVerdict("allow", self.name, "ok")


class ToolInspectionPipeline:
    """Runs all inspectors, enforces strict Deny > Ask > Allow, and logs Deny/Ask verdicts in TraceStore."""

    def __init__(
        self,
        inspectors: Sequence[BaseInspector],
        *,
        trace_store: Optional[Any] = None,
    ) -> None:
        self.inspectors: List[BaseInspector] = list(inspectors)
        self.trace_store = trace_store
        self.recorded_verdicts: List[Dict[str, Any]] = []
        self._pending_tasks: set[asyncio.Task[Any]] = set()

    def get_inspector(self, cls: type) -> Optional[Any]:
        for insp in self.inspectors:
            if isinstance(insp, cls):
                return insp
        return None

    def inspect(self, ctx: Any, call: Union[ToolCall, Dict[str, Any]]) -> InspectionVerdict:
        normalized = normalize_tool_call(call)
        best = InspectionVerdict("allow", "pipeline", "ok")
        findings: List[Dict[str, Any]] = []

        for inspector in self.inspectors:
            verdict = inspector.inspect(ctx, normalized)
            if verdict.decision != "allow":
                findings.append({
                    "inspector": verdict.inspector,
                    "decision": verdict.decision,
                    "reason": verdict.reason,
                })
            if DECISION_RANK.get(verdict.decision, 0) > DECISION_RANK.get(best.decision, 0):
                best = verdict

        if findings and best.decision != "allow":
            merged_meta = dict(best.metadata)
            merged_meta["all_findings"] = findings
            best = InspectionVerdict(best.decision, best.inspector, best.reason, merged_meta)
            self._record_verdict(ctx, normalized, best)

        return best

    def _record_verdict(self, ctx: Any, call: ToolCall, verdict: InspectionVerdict) -> None:
        meta = resolve_turn_meta(ctx)
        entry = {
            "trace_id": f"insp_{uuid.uuid4().hex[:14]}",
            "parent_trace_id": meta.turn_id if meta.turn_id != "default" else None,
            "kind": "tool_inspection",
            "channel": meta.channel,
            "status": "error" if verdict.decision == "deny" else "partial",
            "started_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "duration_ms": 0.0,
            "user_preview": f"{verdict.decision}:{call.name}",
            "response_preview": verdict.reason[:240],
            "tools_used": [call.name] if call.name else [],
            "spans": [
                {
                    "span_id": f"sp_{uuid.uuid4().hex[:12]}",
                    "parent_span_id": None,
                    "name": f"inspect:{call.name}",
                    "kind": "tool",
                    "status": "denied" if verdict.decision == "deny" else "skipped",
                    "start_offset_ms": 0.0,
                    "duration_ms": 0.0,
                    "attributes": {
                        "decision": verdict.decision,
                        "inspector": verdict.inspector,
                        "reason": verdict.reason,
                        "tool": call.name,
                    },
                    "error": verdict.reason if verdict.decision == "deny" else None,
                }
            ],
            "context_blocks": [],
            "metadata": {
                "turn_id": meta.turn_id,
                "tool": call.name,
                "decision": verdict.decision,
                "inspector": verdict.inspector,
                "reason": verdict.reason,
                "verdict_metadata": dict(verdict.metadata),
            },
        }
        self.recorded_verdicts.append(entry)
        if len(self.recorded_verdicts) > 256:
            del self.recorded_verdicts[:-256]

        tr = get_current_trace()
        if tr is not None:
            tr.metadata.setdefault("tool_inspections", []).append(entry["metadata"])

        try:
            log_action(
                "security",
                f"tool.inspect.{verdict.decision}",
                status="denied" if verdict.decision == "deny" else "warning",
                actor=verdict.inspector,
                details={"tool": call.name, "reason": verdict.reason, "channel": meta.channel},
            )
        except Exception:
            pass

        store = self.trace_store
        if store is None:
            return
        if hasattr(store, "record_verdict") and callable(store.record_verdict):
            store.record_verdict(entry)
            return
        if hasattr(store, "save_trace") and callable(store.save_trace):
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            task = loop.create_task(store.save_trace(entry))
            self._pending_tasks.add(task)
            task.add_done_callback(self._pending_tasks.discard)

    async def flush_traces(self) -> None:
        """Await any background TraceStore writes scheduled during synchronous inspect()."""
        if not self._pending_tasks:
            return
        pending = list(self._pending_tasks)
        await asyncio.gather(*pending, return_exceptions=True)
