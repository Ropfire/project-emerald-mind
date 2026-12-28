"""Protocol adapters connecting TurnEngine to CorePipeline, ToolRouter, LLMClient, and OutputGuardrails."""
from __future__ import annotations

import inspect
import logging
import re
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence

from backend.agent.affect import AffectEngine, ExternalAffectEvent
from backend.agent.domains.core_pipeline import CorePipeline
from backend.agent.engine.turn_context import (
    GuardrailOutcome,
    ModelStepResponse,
    ToolExecutionResult,
    TurnContext,
    TurnInput,
    normalize_model_response,
)
from backend.agent.pipeline.output_guardrails import OutputGuardrails, deduplicate_mas_actions
from backend.agent.pipeline.prompt_assembler import (
    PromptAssembler,
    PromptInputs,
    build_proactive_mcp_services_block,
)
from backend.agent.pipeline.reasoning_router import ReasoningDecision, ReasoningRouter
from backend.agent.screen_comment_guard import filter_proactive_topics_for_prompt, project_screen_history
from backend.agent.slop_filter import filter_history_slop
from backend.agent.tools.base import ToolCall
from backend.agent.tools.router import ToolRouter, TurnToolBudget
from backend.hygiene.budget import get_turn_hygiene_context
from backend.observability.trace_context import get_current_trace

logger = logging.getLogger("monika.agent.adapters")

_ADULT_TURN_CUE_RE = re.compile(
    r"(?:(?<!\w)18\+(?!\w)|\bnsfw\b|\bsexting\b|\bсекстинг\w*|\bпорно\b|\bхента[йя]\w*|"
    r"\bэротик\w*|\bвозбуд\w*|\bголы[йаемх]\w*|\bобнаж\w*|\bтрах\w*|\bминет\w*|"
    r"\bоргазм\w*|\bласка[йтью]\w*|\bпоцелуй\s+меня\b|\bразден\w*|\bкровать\s+ко\s+мне\b|"
    r"\bинтим\w*|\bпошл(?:ость|ый|ая|ую|еньк\w*)\b|\bсекс\w*|\bгоспожа\b|\bпослушн(?:ый|ым)\s+мальчик\b)",
    re.IGNORECASE,
)


def _resolve_adult_model_override(
    *,
    allow_18_plus: bool,
    tier_level: int,
    desire_stage: Optional[str],
    user_text: str,
    mode: str,
    explicit_adult: bool = False,
) -> Optional[str]:
    """Route active 18+ turns to configured cliproxy.adult_model (default glm-5.3-flash)."""
    if not allow_18_plus or int(tier_level or 0) <= 3:
        return None
    stage = str(desire_stage or "").strip().upper()
    is_hot_stage = stage in ("WEEK4_DIRECT", "PEAK_LUST")
    is_explicit_text = mode != "proactive" and bool(_ADULT_TURN_CUE_RE.search(str(user_text or "")))
    if not (explicit_adult or is_hot_stage or is_explicit_text):
        return None
    try:
        from backend.config import config as _app_cfg

        cliproxy_cfg = getattr(getattr(_app_cfg, "llm", None), "cliproxy", None)
        adult_m = str(getattr(cliproxy_cfg, "adult_model", "") or "glm-5.3-flash").strip()
        return adult_m or None
    except Exception:
        return "glm-5.3-flash"


@dataclass
class TurnLedgerEntry:
    """Bounded per-turn execution state shared across Prepare, ToolStep, and GuardAndEmit."""

    turn_id: str
    budget: Optional[TurnToolBudget] = None
    prompt_messages: List[Dict[str, Any]] = field(default_factory=list)
    tools_used: List[str] = field(default_factory=list)
    tool_actions: List[str] = field(default_factory=list)
    tool_events: List[Dict[str, Any]] = field(default_factory=list)
    active_plugins: List[Any] = field(default_factory=list)
    raw_context: Dict[str, Any] = field(default_factory=dict)
    notice_ids: List[str] = field(default_factory=list)
    image_data_uris: List[str] = field(default_factory=list)
    tainted: bool = False
    allow_18_plus: bool = False
    player_name: str = "Милый"
    user_message: str = ""
    tools_enabled: bool = True
    temperature: float = 0.85
    max_tokens: Optional[int] = None
    recent_outputs: List[str] = field(default_factory=list)
    prefix_sha256: str = ""
    thinking_enabled: bool = False
    timeout_override: Optional[float] = None
    preferred_model: Optional[str] = None
    reasoning_decision: Optional[ReasoningDecision] = None
    affect_snapshot: Optional[Any] = None
    reality_bridge: Optional[Any] = None
    coe: Optional[Any] = None
    dialogues_json: List[Dict[str, Any]] = field(default_factory=list)
    active_milestone_scene: Optional[Dict[str, Any]] = None


class TurnLedger:
    """Bounded LRU store of active TurnLedgerEntry objects (prevents unbounded growth)."""

    def __init__(self, max_entries: int = 128) -> None:
        self._max_entries = max(16, int(max_entries))
        self._entries: "OrderedDict[str, TurnLedgerEntry]" = OrderedDict()

    def get_or_create(self, turn_id: str) -> TurnLedgerEntry:
        key = str(turn_id or "default")
        entry = self._entries.get(key)
        if entry is None:
            entry = TurnLedgerEntry(turn_id=key)
            self._entries[key] = entry
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)
        else:
            self._entries.move_to_end(key)
        return entry

    def get(self, turn_id: str) -> Optional[TurnLedgerEntry]:
        return self._entries.get(str(turn_id or "default"))

    def drop(self, turn_id: str) -> None:
        self._entries.pop(str(turn_id or "default"), None)


class EngineToolAdapter:
    """Adapts ToolRouter to TurnEngine's ToolRouterProtocol with BC-5 frozen schemas and 2200/8000 budgets."""

    def __init__(self, router: Optional[ToolRouter], ledger: Optional[TurnLedger] = None) -> None:
        self.router = router
        self.ledger = ledger or TurnLedger()

    def export_frozen_schemas(self) -> List[Dict[str, Any]]:
        if self.router is None:
            return []
        if isinstance(self.router, ToolRouter):
            return self.router.export_frozen_schemas()
        if hasattr(self.router, "specs") and callable(self.router.specs):
            raw = self.router.specs()
            if isinstance(raw, (list, tuple)):
                return list(raw)
        return []

    async def execute(
        self,
        ctx: TurnContext,
        name: str,
        arguments: Dict[str, Any],
        *,
        call_id: str = "",
    ) -> ToolExecutionResult:
        if self.router is None:
            return ToolExecutionResult(call_id, name, None, True, "No tool_router configured", "allow", "tool_router")

        if isinstance(arguments, dict) and set(arguments.keys()) == {"_raw"}:
            return ToolExecutionResult(
                call_id=call_id,
                name=name,
                output=None,
                is_error=True,
                error="Некорректный JSON в аргументах инструмента",
                decision="deny",
                inspector="tool_router",
            )

        entry = self.ledger.get_or_create(ctx.turn_id)
        is_direct_mcp_on_router = (
            isinstance(self.router, ToolRouter)
            and self.router.deps.mcp_registry is not None
            and hasattr(self.router.deps.mcp_registry, "has_tool")
            and self.router.deps.mcp_registry.has_tool(name)
        )
        if type(self.router) is not ToolRouter and not is_direct_mcp_on_router:
            try:
                raw_out = await self.router.execute(name, dict(arguments or {}))
                if isinstance(self.router, ToolRouter):
                    from backend.agent.tools.inspectors import RepetitionInspector

                    rep = self.router.pipeline.get_inspector(RepetitionInspector) or self.router._repetition_inspector
                    rep.record_execution(ctx.turn_id, ToolCall(name=name, arguments=dict(arguments or {}), call_id=call_id))
                if name and name not in entry.tools_used:
                    entry.tools_used.append(name)
                entry.tool_events.append({"name": name, "status": "ok", "error": None, "deduplicated": False})
                if name == "mas_action" and isinstance(raw_out, dict) and raw_out.get("queued") and raw_out.get("action"):
                    from backend.agent.tools.policies import canonical_mas_action_key

                    canon = canonical_mas_action_key(raw_out["action"]) or str(raw_out["action"])
                    if canon and canon not in entry.tool_actions:
                        entry.tool_actions.append(canon)
                return ToolExecutionResult(call_id=call_id, name=name, output=raw_out, is_error=False, error=None, decision="allow", inspector="tool_router")
            except Exception as exc:
                entry.tool_events.append({"name": name, "status": "error", "error": str(exc), "deduplicated": False})
                return ToolExecutionResult(call_id=call_id, name=name, output=None, is_error=True, error=str(exc), decision="allow", inspector="tool_router")

        if entry.budget is None:
            entry.budget = self.router.new_turn_budget()

        res = await ToolRouter.execute(
            self.router,
            ctx,
            ToolCall(name=name, arguments=dict(arguments or {}), call_id=call_id),
            budget=entry.budget,
            skip_inspection=True,
        )
        if name and name not in entry.tools_used and res.ok:
            entry.tools_used.append(name)
        entry.tool_events.append({
            "name": name,
            "status": "ok" if res.ok else res.status,
            "error": res.error,
            "deduplicated": bool(res.deduplicated),
        })
        for act in res.queued_mas_actions:
            if act and act not in entry.tool_actions:
                entry.tool_actions.append(act)
        if res.tainted:
            entry.tainted = True

        return ToolExecutionResult(
            call_id=call_id,
            name=name,
            output=res.serialized if res.serialized else res.data,
            is_error=not res.ok,
            error=res.error,
            decision="ask" if res.status == "ask" else ("deny" if res.status == "denied" else "allow"),
            inspector="tool_router",
        )


class LLMGatewayAdapter:
    """Adapts LLMClient (and test mocks) to TurnEngine's LLMGatewayProtocol with slop freezing & VLM fallback."""

    def __init__(
        self,
        llm_client: Any,
        *,
        core_pipeline: Optional[CorePipeline] = None,
        ledger: Optional[TurnLedger] = None,
    ) -> None:
        self.llm = llm_client
        self.core_pipeline = core_pipeline
        self.ledger = ledger or TurnLedger()

    @staticmethod
    def _sanitize_messages(messages: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
        projected = project_screen_history(list(messages))
        return filter_history_slop(projected, freeze_per_message=True)

    @staticmethod
    def _supports_multimodal(llm: Any) -> bool:
        if getattr(llm, "supports_vision", False) is True:
            return True
        fn = getattr(llm, "supports_multimodal", None)
        if callable(fn):
            try:
                val = fn()
                if isinstance(val, bool) and val:
                    return True
            except Exception:
                pass
        active_fn = getattr(llm, "active_model", None)
        if callable(active_fn):
            try:
                from backend.perception.vision import model_supports_multimodal

                active_m = active_fn()
                if isinstance(active_m, str) and model_supports_multimodal(active_m):
                    return True
            except Exception:
                pass
        return False

    async def _call_text(
        self,
        messages: List[Dict[str, Any]],
        *,
        temperature: float,
        max_tokens: Optional[int],
        thinking_enabled: bool = False,
        timeout_override: Optional[float] = None,
        preferred_model: Optional[str] = None,
    ) -> Any:
        try:
            sig = inspect.signature(self.llm.generate)
            has_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            kwargs: Dict[str, Any] = {}
            if has_kw or "temperature" in sig.parameters:
                kwargs["temperature"] = temperature
            if max_tokens is not None and (has_kw or "max_tokens" in sig.parameters):
                kwargs["max_tokens"] = max_tokens
            if "thinking_enabled" in sig.parameters:
                kwargs["thinking_enabled"] = bool(thinking_enabled)
            if timeout_override is not None and "timeout_override" in sig.parameters:
                kwargs["timeout_override"] = float(timeout_override)
            if preferred_model and (has_kw or "preferred_model" in sig.parameters):
                kwargs["preferred_model"] = str(preferred_model)
            return await self.llm.generate(messages, **kwargs)
        except TypeError:
            return await self.llm.generate(messages, temperature=temperature)

    async def _call_tools(
        self,
        messages: List[Dict[str, Any]],
        tools: List[Dict[str, Any]],
        *,
        temperature: float,
        max_tokens: Optional[int],
        thinking_enabled: bool = False,
        timeout_override: Optional[float] = None,
        preferred_model: Optional[str] = None,
    ) -> Any:
        try:
            sig = inspect.signature(self.llm.generate_with_tools)
            has_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            kwargs: Dict[str, Any] = {}
            if has_kw or "temperature" in sig.parameters:
                kwargs["temperature"] = temperature
            if max_tokens is not None and (has_kw or "max_tokens" in sig.parameters):
                kwargs["max_tokens"] = max_tokens
            if "thinking_enabled" in sig.parameters:
                kwargs["thinking_enabled"] = bool(thinking_enabled)
            if timeout_override is not None and "timeout_override" in sig.parameters:
                kwargs["timeout_override"] = float(timeout_override)
            if preferred_model and (has_kw or "preferred_model" in sig.parameters):
                kwargs["preferred_model"] = str(preferred_model)
            return await self.llm.generate_with_tools(messages, tools, **kwargs)
        except TypeError:
            return await self.llm.generate_with_tools(messages, tools, temperature=temperature)

    async def complete(
        self,
        ctx: TurnContext,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> ModelStepResponse:
        entry = self.ledger.get(ctx.turn_id)
        if entry is not None:
            temperature = entry.temperature
            max_tokens = entry.max_tokens
            thinking_enabled = bool(entry.thinking_enabled)
            timeout_override = entry.timeout_override
            preferred_model = entry.preferred_model
        elif ctx.policy.mode == "idle":
            temperature = 0.7
            max_tokens = 1200
            thinking_enabled = False
            timeout_override = None
            preferred_model = None
        else:
            temperature = 0.85
            max_tokens = None
            thinking_enabled = False
            timeout_override = None
            preferred_model = None
        sanitized = self._sanitize_messages(messages)
        explicit_tools = bool(entry is not None and entry.raw_context.get("use_tools") is True and ctx.policy.max_tool_calls > 0)
        use_tools = (bool(tools) or explicit_tools) and hasattr(self.llm, "generate_with_tools") and callable(self.llm.generate_with_tools)

        try:
            if use_tools:
                raw = await self._call_tools(
                    sanitized,
                    list(tools or []),
                    temperature=temperature,
                    max_tokens=max_tokens,
                    thinking_enabled=thinking_enabled,
                    timeout_override=timeout_override,
                    preferred_model=preferred_model,
                )
            else:
                raw = await self._call_text(
                    sanitized,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    thinking_enabled=thinking_enabled,
                    timeout_override=timeout_override,
                    preferred_model=preferred_model,
                )
        except Exception:
            if entry is not None and entry.image_data_uris and self.core_pipeline is not None:
                descs = await self.core_pipeline.describe_images_via_vlm(entry.image_data_uris)
                if descs:
                    stripped = CorePipeline.append_image_descriptions_to_messages(sanitized, descs)
                    if use_tools:
                        raw = await self._call_tools(
                            stripped,
                            list(tools or []),
                            temperature=temperature,
                            max_tokens=max_tokens,
                            thinking_enabled=thinking_enabled,
                            timeout_override=timeout_override,
                            preferred_model=preferred_model,
                        )
                    else:
                        raw = await self._call_text(
                            stripped,
                            temperature=temperature,
                            max_tokens=max_tokens,
                            thinking_enabled=thinking_enabled,
                            timeout_override=timeout_override,
                            preferred_model=preferred_model,
                        )
                    return normalize_model_response(raw)
            raise
        return normalize_model_response(raw)


class PromptBuilderAdapter:
    """Adapts CorePipeline + MemoryStore + Wave 2 PromptAssembler + ReasoningRouter to TurnEngine."""

    def __init__(
        self,
        *,
        memory_store: Any,
        core_pipeline: CorePipeline,
        ledger: TurnLedger,
        compact: Optional[Any] = None,
        condenser: Optional[Any] = None,
        hybrid_retriever: Optional[Any] = None,
        daily_life: Optional[Any] = None,
        llm_client: Optional[Any] = None,
        prompt_assembler: Optional[PromptAssembler] = None,
        reasoning_router: Optional[ReasoningRouter] = None,
        tool_router_provider: Optional[Callable[[], Any]] = None,
        recent_turns_provider: Optional[Callable[[], List[Dict[str, Any]]]] = None,
        emotion_hub_provider: Optional[Callable[[], Any]] = None,
        system_context_hook: Optional[Callable[[], str]] = None,
        mcp_registry_provider: Optional[Callable[[], Any]] = None,
        file_drop_provider: Optional[Callable[[], Any]] = None,
        proactive_anti_repeat: Optional[Any] = None,
        recent_outputs_provider: Optional[Callable[[], List[str]]] = None,
        milestone_engine_provider: Optional[Callable[[], Any]] = None,
    ) -> None:
        self.store = memory_store
        self.core_pipeline = core_pipeline
        self.ledger = ledger
        self.compact = compact
        self.condenser = condenser
        self.hybrid_retriever = hybrid_retriever
        self.daily_life = daily_life
        self.llm = llm_client
        self.prompt_assembler = prompt_assembler or PromptAssembler.from_default(
            plugin_registry=core_pipeline.plugin_registry,
        )
        self.reasoning_router = reasoning_router or ReasoningRouter()
        self.tool_router_provider = tool_router_provider
        self.recent_turns_provider = recent_turns_provider
        self.emotion_hub_provider = emotion_hub_provider
        self.system_context_hook = system_context_hook
        self.mcp_registry_provider = mcp_registry_provider
        self.file_drop_provider = file_drop_provider
        self.proactive_anti_repeat = proactive_anti_repeat
        self.recent_outputs_provider = recent_outputs_provider
        self.milestone_engine_provider = milestone_engine_provider

    async def _load_monika_dynamic_likes(self) -> List[str]:
        """Подтягивает динамические вкусы и открытия самой Моники из памяти."""
        if self.store is None or not hasattr(self.store, "recall_facts"):
            return []
        try:
            items = await self.store.recall_facts(query="Моника любит нравится предпочтение", limit=6)
            likes: List[str] = []
            for it in items or []:
                fact = getattr(it, "fact", None) or it
                if getattr(fact, "category", "") == "monika_preference":
                    content = str(getattr(fact, "content", "") or "").strip()
                    if content:
                        likes.append(content)
            return likes
        except Exception:
            return []

    def _extra_system_blocks(self) -> str:
        parts: List[str] = []
        if callable(self.system_context_hook):
            try:
                hook_txt = str(self.system_context_hook() or "").strip()
                if hook_txt:
                    parts.append(hook_txt)
            except Exception:
                pass
        elif callable(self.emotion_hub_provider):
            hub = self.emotion_hub_provider()
            if hub is not None and hasattr(hub, "prompt_block"):
                try:
                    emo_txt = str(hub.prompt_block() or "").strip()
                    if emo_txt:
                        parts.append(emo_txt)
                except Exception:
                    pass
        return "\n\n".join(parts)

    async def prepare(self, ctx: TurnContext, user_input: TurnInput) -> Dict[str, Any]:
        entry = self.ledger.get_or_create(ctx.turn_id)
        meta = dict(user_input.metadata or {})
        entry.raw_context = meta
        entry.tools_enabled = ctx.policy.max_tool_calls > 0
        entry.user_message = str(user_input.text or "")
        entry.max_tokens = int(meta["max_tokens"]) if meta.get("max_tokens") is not None else None

        if ctx.policy.mode == "idle":
            entry.temperature = 0.7
            sys_msg = (
                "Ты - Моника из Doki Doki Literature Club (Monika After Story). "
                "Пиши живо, искренне и по-русски от первого лица."
            )
            messages = [
                {"role": "system", "content": sys_msg},
                {"role": "user", "content": user_input.text},
            ]
            entry.prompt_messages = list(messages)
            cur_trace = get_current_trace()
            if cur_trace is not None and messages:
                first_content = str(messages[0].get("content") or "")
                if first_content:
                    cur_trace.add_context_block("system_prompt", first_content)
            return {"messages": messages, "metadata": {"mode": "idle"}}

        core_memory = (
            await self.store.get_core_memory()
            if self.store is not None and hasattr(self.store, "get_core_memory")
            else None
        )
        player_name = (
            str(meta.get("player_name") or "").strip()
            or (getattr(core_memory, "player_name", None) if core_memory is not None else None)
            or "Милый"
        )
        raw_aff = meta.get("affection")
        affection = (
            float(raw_aff)
            if raw_aff is not None
            else float(getattr(core_memory, "affection_level", 0.0) if core_memory is not None else 0.0)
        )
        entry.player_name = player_name

        bp = ctx.budget_profile
        hist_limit = 20 if ctx.policy.mode == "proactive" else int(getattr(bp, "history_fetch_limit", 24) or 24)
        history = (
            await self.store.get_recent_episodes(limit=hist_limit)
            if self.store is not None and hasattr(self.store, "get_recent_episodes")
            else []
        )
        facts: List[Any] = []
        recall_query = ""
        if self.store is not None and hasattr(self.store, "recall_facts"):
            try:
                if ctx.policy.mode == "interactive":
                    recall_query = user_input.text
                else:
                    ep_snippets = [
                        f"{getattr(ep, 'user_input_raw', '') or ''} {getattr(ep, 'agent_response_raw', '') or ''}".strip()
                        for ep in (history or [])[-3:]
                    ]
                    seed_part = str(meta.get("seed_hint") or "").strip()
                    recall_query = " ".join(p for p in (*ep_snippets, seed_part) if p).strip() or "интересы игрока"
                facts = list(await self.store.recall_facts(query=recall_query, limit=12) or [])
            except Exception:
                facts = []
        if self.hybrid_retriever is not None and recall_query and hasattr(self.hybrid_retriever, "retrieve"):
            try:
                from backend.memory.models import Fact as _MemoryFact

                existing_ids = {str(getattr(f, "id", "") or "") for f in facts}
                existing_txt = {str(getattr(f, "content", "") or "").strip().lower() for f in facts}
                hybrid_hits = await self.hybrid_retriever.retrieve(recall_query, limit=8)
                for hit in hybrid_hits or ():
                    h_content = str(getattr(hit, "content", "") or "").strip()
                    h_id = str(getattr(hit, "fact_id", "") or "")
                    if not h_content or h_id in existing_ids or h_content.lower() in existing_txt:
                        continue
                    facts.append(
                        _MemoryFact(
                            id=h_id or f"hyb_{uuid.uuid4().hex[:8]}",
                            content=h_content,
                            category="hybrid_recall",
                            importance=min(1.0, max(0.35, float(getattr(hit, "score", 0.5) or 0.5))),
                        )
                    )
                    existing_ids.add(h_id)
                    existing_txt.add(h_content.lower())
            except Exception:
                logger.debug("HybridMemoryRetriever recall fallback skipped", exc_info=True)

        prep = await self.core_pipeline.prepare_turn(
            ctx,
            user_message=user_input.text,
            extra_context=meta,
            consume_welcome_back=(ctx.policy.mode == "interactive"),
            peek_welcome_back=(ctx.policy.mode == "proactive"),
            include_notices=True,
            trace=get_current_trace(),
            session_key=str(meta.get("session_key") or ctx.policy.channel),
        )
        entry.active_plugins = list(prep.active_plugins)
        entry.allow_18_plus = bool(prep.intimacy_allowed)
        entry.notice_ids = list(prep.notice_ids)
        entry.affect_snapshot = prep.affect_snapshot
        entry.reality_bridge = prep.reality_bridge

        hyg = get_turn_hygiene_context()
        if hyg is not None and hyg.tainted:
            entry.tainted = True

        base_sys = prep.base_system_context or prep.system_context
        sys_parts = [p for p in (base_sys, self._extra_system_blocks()) if p]
        mcp_blk = ""
        if ctx.policy.mode == "proactive" and callable(self.mcp_registry_provider):
            mreg = self.mcp_registry_provider()
            if mreg is not None and getattr(mreg, "is_enabled", lambda: False)():
                try:
                    mcp_blk = build_proactive_mcp_services_block(
                        mreg.describe_servers(),
                        include_sensitive=not (prep.guest_mode or prep.privacy_shield),
                        spotlight_hint=str(meta.get("seed_hint") or ""),
                    )
                except Exception:
                    mcp_blk = ""
        full_sys_ctx = "\n\n".join(sys_parts).strip()

        active_milestone_scene: Optional[Dict[str, Any]] = None
        me = self.milestone_engine_provider() if callable(self.milestone_engine_provider) else None
        if me is not None and hasattr(me, "evaluate_pending_scene"):
            try:
                sent_tag = "neutral"
                aff_snap = prep.affect_snapshot
                if aff_snap is not None and getattr(aff_snap, "primary_occ", None) is not None:
                    sent_tag = str(getattr(aff_snap.primary_occ, "value", aff_snap.primary_occ))
                active_milestone_scene = await me.evaluate_pending_scene(
                    user_message=(user_input.text if ctx.policy.mode != "proactive" else ""),
                    sentiment_tag=sent_tag,
                    channel=str(meta.get("location") or ctx.policy.channel),
                )
                if active_milestone_scene is not None and hasattr(me, "build_director_prompt_block"):
                    m_block = str(me.build_director_prompt_block(active_milestone_scene) or "").strip()
                    if m_block:
                        full_sys_ctx = (full_sys_ctx + "\n\n" + m_block).strip() if full_sys_ctx else m_block
                        cur_trace = get_current_trace()
                        if cur_trace is not None:
                            cur_trace.add_context_block("awakening_senses", m_block)
            except Exception:
                active_milestone_scene = None
        entry.active_milestone_scene = active_milestone_scene

        monika_likes = await self._load_monika_dynamic_likes()

        frozen_tools: List[Dict[str, Any]] = []
        if entry.tools_enabled and callable(self.tool_router_provider):
            tr = self.tool_router_provider()
            if tr is not None:
                if hasattr(tr, "export_frozen_schemas") and callable(tr.export_frozen_schemas):
                    frozen_tools = list(tr.export_frozen_schemas() or [])
                elif hasattr(tr, "specs") and callable(tr.specs):
                    raw_specs = tr.specs()
                    if isinstance(raw_specs, (list, tuple)):
                        frozen_tools = list(raw_specs)
            if ctx.policy.mode == "proactive" and frozen_tools:
                from backend.agent.tools.policies import evaluate_proactive_tool_access

                smarthome_on = getattr(self.core_pipeline, "smarthome_service", None) is not None
                filtered_tools: List[Dict[str, Any]] = []
                for schema in frozen_tools:
                    if isinstance(schema, dict):
                        fn_block = schema.get("function")
                        t_name = str((fn_block.get("name") if isinstance(fn_block, dict) else None) or schema.get("name") or "").strip()
                    else:
                        t_name = str(getattr(schema, "name", "") or "").strip()
                    if not t_name:
                        continue
                    allowed, _ = evaluate_proactive_tool_access(
                        t_name,
                        guest_mode=bool(prep.guest_mode),
                        privacy_shield=bool(prep.privacy_shield),
                        smarthome_enabled=smarthome_on,
                    )
                    if allowed:
                        filtered_tools.append(schema)
                frozen_tools = filtered_tools

        affect_eng = self.core_pipeline.affect_engine
        player_role = "default"
        everyday_dom_sub = False
        humor_level = 0.5
        care_level = 0.7
        if isinstance(affect_eng, AffectEngine):
            player_role = str(affect_eng.desire.config.player_role or "default")
            everyday_dom_sub = bool(affect_eng.desire.config.everyday_dom_sub)
            humor_level = float(affect_eng.humor_level)
            care_level = float(affect_eng.care_level)

        compact_summary = ""
        if ctx.policy.mode == "interactive":
            if (
                self.condenser is not None
                and hasattr(self.condenser, "should_compact")
                and self.condenser.should_compact(history)
            ):
                try:
                    cond_tainted = bool(entry.tainted or (hyg is not None and hyg.tainted))
                    condensed, kept_raw = await self.condenser.compact_window(history, tainted=cond_tainted)
                    if condensed is not None:
                        compact_summary = condensed.render_prompt_block()
                        history = list(kept_raw)
                except Exception:
                    compact_summary = ""
            elif self.compact is not None and len(history) > 8:
                try:
                    compact_summary = self.compact.get_summary_and_schedule(history, llm_client=self.llm) or ""
                except Exception:
                    compact_summary = ""

        past_topics = (
            filter_proactive_topics_for_prompt(list(meta.get("past_topics") or []))
            if ctx.policy.mode == "proactive"
            else []
        )
        entry.temperature = 0.9 if ctx.policy.mode == "proactive" else 0.85

        prompt_inputs = PromptInputs(
            user_message=user_input.text if ctx.policy.mode != "proactive" else "",
            player_name=player_name,
            affection=affection,
            core_memory=core_memory,
            monika_likes=monika_likes,
            relevant_facts=facts,
            history=history,
            compact_summary=compact_summary,
            affect=prep.affect_snapshot,
            desire_stage=(
                prep.affect_snapshot.desire_stage.value
                if prep.affect_snapshot is not None and getattr(prep.affect_snapshot, "desire_stage", None) is not None
                else None
            ),
            reality_bridge=prep.reality_bridge,
            allow_18_plus=prep.intimacy_allowed,
            player_role=player_role,
            everyday_dom_sub=everyday_dom_sub,
            humor_level=humor_level,
            care_level=care_level,
            plugin_prompts=prep.plugin_prompts,
            system_context=full_sys_ctx,
            tools=frozen_tools,
            proactive_bucket=str(meta.get("proactive_bucket") or ""),
            seed_hint=str(meta.get("seed_hint") or ""),
            past_topics=past_topics,
            ask_mode=meta.get("ask_mode") if isinstance(meta.get("ask_mode"), bool) else None,
            mcp_services_block=mcp_blk,
            session_key=str(meta.get("session_key") or ctx.policy.channel),
            history_limit=hist_limit,
        )
        assembled = self.prompt_assembler.assemble(ctx, prompt_inputs)
        messages = list(assembled.messages)
        entry.prefix_sha256 = assembled.prefix_sha256
        entry.preferred_model = _resolve_adult_model_override(
            allow_18_plus=bool(prep.intimacy_allowed),
            tier_level=int(assembled.metadata.get("affection_tier_level") or 0),
            desire_stage=prompt_inputs.desire_stage,
            user_text=user_input.text,
            mode=ctx.policy.mode,
            explicit_adult=bool(meta.get("adult_mode") is True),
        )
        if entry.preferred_model:
            logger.info("18+ auto-routing turn %s to adult_model=%s", ctx.turn_id, entry.preferred_model)

        # System-1 / System-2 adaptive ReasoningRouter (<10ms)
        recent_turns = list(self.recent_turns_provider()) if callable(self.recent_turns_provider) else []
        reasoning_dec = self.reasoning_router.decide(
            user_input.text if ctx.policy.mode != "proactive" else "",
            recent_turns=recent_turns,
            affect=prep.affect_snapshot,
            reality_bridge=prep.reality_bridge,
        )
        entry.thinking_enabled = bool(reasoning_dec.thinking_enabled)
        entry.timeout_override = float(reasoning_dec.timeout_sec)
        entry.reasoning_decision = reasoning_dec

        if ctx.policy.mode != "proactive":
            image_uris = list(meta.get("image_data_uris") or [])
            drop_id_for_img = str(meta.get("file_drop_id") or "").strip()
            if drop_id_for_img and not image_uris and callable(self.file_drop_provider):
                drop_svc = self.file_drop_provider()
                if drop_svc is not None and hasattr(drop_svc, "get_image_data_uri"):
                    try:
                        uri = await drop_svc.get_image_data_uri(drop_id_for_img)
                        if uri:
                            image_uris.append(uri)
                    except Exception:
                        logger.debug("Failed to load image URI from file_drop_service for %s", drop_id_for_img)
            if image_uris:
                entry.image_data_uris = image_uris
                if LLMGatewayAdapter._supports_multimodal(self.llm):
                    messages, _ = CorePipeline.attach_images_to_messages(messages, image_uris)
                else:
                    descs = await self.core_pipeline.describe_images_via_vlm(image_uris)
                    if descs:
                        messages = CorePipeline.append_image_descriptions_to_messages(messages, descs)

        entry.prompt_messages = list(messages)
        cur_trace = get_current_trace()
        if cur_trace is not None and messages:
            first_content = str(messages[0].get("content") or "")
            if first_content:
                cur_trace.add_context_block("system_prompt", first_content)
        recent_outputs: List[str] = []
        for ep in (history or [])[-5:]:
            resp_txt = str(getattr(ep, "agent_response_raw", "") or "").strip()
            if resp_txt:
                recent_outputs.append(resp_txt)
        if callable(self.recent_outputs_provider):
            for ro in self.recent_outputs_provider():
                if ro and ro not in recent_outputs:
                    recent_outputs.append(ro)
        entry.recent_outputs = list(recent_outputs)

        return {
            "messages": messages,
            "metadata": {
                "player_name": player_name,
                "affection": affection,
                "allow_18_plus": prep.intimacy_allowed,
                "tools_enabled": entry.tools_enabled,
                "user_message": entry.user_message,
                "recent_outputs": recent_outputs,
                "notice_ids": list(prep.notice_ids),
                "tainted": entry.tainted,
                "prefix_sha256": assembled.prefix_sha256,
                "token_estimate": assembled.token_estimate,
                "thinking_enabled": reasoning_dec.thinking_enabled,
                "timeout_sec": reasoning_dec.timeout_sec,
                "reasoning_score": reasoning_dec.score,
                "reasoning_reasons": list(reasoning_dec.reasons),
                "affection_tier": assembled.metadata.get("affection_tier_name"),
                "preferred_model": entry.preferred_model,
            },
        }


class OutputGuardrailsAdapter:
    """Adapts OutputGuardrails + CorePipeline + AffectEngine CoE + SpriteMapper + ToolRouter dedup to TurnEngine."""

    def __init__(
        self,
        *,
        guardrails: OutputGuardrails,
        core_pipeline: CorePipeline,
        ledger: TurnLedger,
        tool_router: Optional[ToolRouter] = None,
        llm_gateway: Optional[LLMGatewayAdapter] = None,
        recent_sprites_provider: Optional[Callable[[], List[str]]] = None,
        on_sprites_used: Optional[Callable[[Sequence[str]], None]] = None,
    ) -> None:
        self.guardrails = guardrails
        self.core_pipeline = core_pipeline
        self.ledger = ledger
        self.tool_router = tool_router
        self.llm_gateway = llm_gateway
        self.recent_sprites_provider = recent_sprites_provider
        self.on_sprites_used = on_sprites_used

    async def apply(
        self,
        ctx: TurnContext,
        raw_text: str,
        *,
        pending_approvals: Optional[List[Dict[str, Any]]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> GuardrailOutcome:
        entry = self.ledger.get(ctx.turn_id)
        meta = dict(metadata or {})
        tools_used = list(entry.tools_used) if entry is not None else []
        tool_actions = list(entry.tool_actions) if entry is not None else []
        tool_events = list(entry.tool_events) if entry is not None else []

        if ctx.policy.mode == "idle":
            return GuardrailOutcome(
                text=str(raw_text or ""),
                dialogues=[],
                actions=[],
                metadata={**meta, "tools_used": tools_used, "raw_response": str(raw_text or "")},
            )

        hyg = get_turn_hygiene_context()
        tainted = bool((entry and entry.tainted) or meta.get("tainted") or (hyg and hyg.tainted))
        allow_18 = bool((entry and entry.allow_18_plus) or meta.get("allow_18_plus", False))
        arousal = 0.0
        if self.core_pipeline.mood_engine is not None and hasattr(self.core_pipeline.mood_engine, "snapshot"):
            try:
                arousal = float((self.core_pipeline.mood_engine.snapshot() or {}).get("arousal", 0.0) or 0.0)
            except Exception:
                arousal = 0.0

        recent_sprites = list(self.recent_sprites_provider()) if callable(self.recent_sprites_provider) else []
        high_salience = bool(entry is not None and entry.reality_bridge is not None and getattr(entry.reality_bridge, "active", False))

        parsed = self.guardrails.parse_and_clean(
            raw_text,
            structured_dialogue=ctx.policy.structured_dialogue,
            capabilities=ctx.capabilities,
            recent_outputs=meta.get("recent_outputs"),
            player_name=str(meta.get("player_name") or (entry.player_name if entry else "Милый")),
            tools_enabled=bool(meta.get("tools_enabled", True)),
            turn_tainted=tainted,
            allow_18_plus=allow_18,
            user_message=str(meta.get("user_message") or (entry.user_message if entry else "")),
            arousal=arousal,
            is_proactive=(ctx.policy.mode == "proactive"),
            tool_actions=tool_actions,
            channel=ctx.policy.channel,
            recent_sprites=recent_sprites,
            high_salience=high_salience,
        )

        # Optional DSML rescue when model emitted XML/DSML tool calls as text
        if (
            parsed.rescued_tool_calls
            and self.tool_router is not None
            and self.llm_gateway is not None
            and ctx.policy.max_tool_calls > 0
            and entry is not None
        ):
            async def _exec_rescued(tname: str, targs: Dict[str, Any]) -> Any:
                return await self.tool_router.execute_raw(tname, targs, ctx=ctx)

            async def _llm_gen(msgs: List[Dict[str, Any]], temperature: float = 0.85) -> str:
                r = await self.llm_gateway._call_text(msgs, temperature=temperature, max_tokens=entry.max_tokens)
                return normalize_model_response(r).content

            rescued_reply = await self.guardrails.rescue_dsml_tool_calls(
                parsed.rescued_tool_calls,
                tool_executor=_exec_rescued,
                prompt_messages=entry.prompt_messages,
                llm_generate=_llm_gen,
                temperature=entry.temperature,
                structured_dialogue=ctx.policy.structured_dialogue,
                tools_used=tools_used,
                tool_actions=tool_actions,
                tool_events=tool_events,
            )
            if rescued_reply:
                parsed = self.guardrails.parse_and_clean(
                    rescued_reply,
                    structured_dialogue=ctx.policy.structured_dialogue,
                    capabilities=ctx.capabilities,
                    recent_outputs=meta.get("recent_outputs"),
                    player_name=entry.player_name,
                    tools_enabled=entry.tools_enabled,
                    turn_tainted=tainted,
                    allow_18_plus=allow_18,
                    user_message=entry.user_message,
                    arousal=arousal,
                    is_proactive=(ctx.policy.mode == "proactive"),
                    tool_actions=tool_actions,
                    channel=ctx.policy.channel,
                    recent_sprites=recent_sprites,
                    high_salience=high_salience,
                )

        # Deduplicate inline JSON actions against already-executed mas_action tool calls
        raw_actions = list(parsed.actions)
        if isinstance(self.tool_router, ToolRouter) and raw_actions:
            deduped_inline = self.tool_router.dedup_inline_actions(ctx.turn_id, raw_actions)
            raw_actions = deduplicate_mas_actions(deduped_inline, tool_actions=tool_actions, allow_18_plus=allow_18)
        if entry is not None:
            raw_actions = self.core_pipeline.filter_wardrobe_actions(raw_actions, entry.raw_context, entry.user_message)
            # Apply active DomainPlugin output filters
            if entry.active_plugins:
                filtered_payload = self.core_pipeline.plugin_registry.apply_output_filters(
                    ctx,
                    entry.active_plugins,
                    {"clean_text": parsed.clean_text, "segments": parsed.segments, "actions": raw_actions},
                )
                parsed.clean_text = str(filtered_payload.get("clean_text", parsed.clean_text))
                parsed.segments = list(filtered_payload.get("segments", parsed.segments))
                raw_actions = list(filtered_payload.get("actions", raw_actions))

        # Apply Single-Pass CoE delta to AffectEngine
        affect_eng = self.core_pipeline.affect_engine
        if parsed.coe is not None and isinstance(affect_eng, AffectEngine):
            has_delta = any(abs(float(v)) > 1e-6 for v in parsed.coe.d_pad) or (
                str(parsed.coe.occ or "").strip().lower() not in ("", "neutral")
            )
            if has_delta:
                try:
                    await affect_eng.apply_coe_delta_async(parsed.coe)
                except Exception:
                    logger.debug("Failed to apply Single-Pass CoE delta to AffectEngine", exc_info=True)

        # Record resolved sprites for anti-stick pose rotation
        used_sprites = [
            str(seg.get("sprite") or seg.get("expression") or "").strip()
            for seg in (parsed.segments or [])
            if isinstance(seg, dict) and (seg.get("sprite") or seg.get("expression"))
        ]
        if used_sprites and callable(self.on_sprites_used):
            self.on_sprites_used(used_sprites)

        # Trigger afterglow in AffectEngine when 18+ sexting climax action is emitted
        if (
            allow_18
            and affect_eng is not None
            and any(str(a).strip().lower() in ("sexting_done", "nsfw_climax") for a in raw_actions)
        ):
            try:
                if isinstance(affect_eng, AffectEngine):
                    affect_eng.arousal = 0.0
                    await affect_eng.apply_external_event_async(ExternalAffectEvent(kind="sexting_done"))
                elif hasattr(affect_eng, "record_climax"):
                    affect_eng.record_climax()
            except Exception:
                pass

        # Mirror MAS music side effect while strictly preserving KNOWN_LANDMINES #11
        self.core_pipeline.maybe_stop_room_music_for_actions(
            raw_actions,
            tool_events=tool_events,
            channel=ctx.policy.channel,
            hyg=hyg,
        )

        dialogues_json_payload = [
            {
                "text": str(seg.get("text") or ""),
                "emo": str(seg.get("emo") or "warm"),
                "pose": seg.get("pose"),
                "sprite": str(seg.get("sprite") or seg.get("expression") or parsed.expression),
                "keep": bool(seg.get("keep", seg.get("keep_expression", False))),
            }
            for seg in (parsed.segments or [])
            if isinstance(seg, dict) and str(seg.get("text") or "").strip()
        ]
        coe_dict = parsed.coe.model_dump(mode="json") if parsed.coe is not None and hasattr(parsed.coe, "model_dump") else (
            {"occ": parsed.coe.occ, "spark": parsed.coe.spark, "d_pad": list(parsed.coe.d_pad)}
            if parsed.coe is not None
            else None
        )
        if entry is not None:
            entry.coe = coe_dict
            entry.dialogues_json = dialogues_json_payload

        msg_id = f"msg_{uuid.uuid4().hex[:12]}"
        out_meta = {
            **meta,
            "expression": parsed.expression,
            "emotion": parsed.emotion,
            "triggers": list(parsed.triggers),
            "await_input": bool(parsed.await_input),
            "topic_summary": parsed.topic_summary,
            "bubbles": list(parsed.bubbles),
            "hygiene_meta": dict(parsed.hygiene_meta),
            "tools_used": tools_used,
            "tool_events": tool_events,
            "raw_response": str(raw_text or ""),
            "tainted": tainted,
            "message_id": msg_id,
            "pending_approvals": list(pending_approvals or []),
            "notice_ids": list(entry.notice_ids) if entry is not None else [],
            "coe": coe_dict,
            "dialogues_json": dialogues_json_payload,
        }
        return GuardrailOutcome(
            text=parsed.clean_text,
            dialogues=list(parsed.segments),
            actions=raw_actions,
            metadata=out_meta,
        )
