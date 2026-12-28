"""AgentRuntime: unified Wave 1 orchestrator wiring SessionArbiter, TurnEngine, ToolRouter, and Tasks."""
from __future__ import annotations

from collections import deque
from datetime import datetime
import inspect
import logging
import uuid
from typing import Any, Deque, Dict, List, Optional, Sequence

from backend.agent.affect import AffectEngine, ExternalAffectEvent, SpriteMapper, classify_reality_bridge
from backend.agent.anti_repeat import DialogueAntiRepeat, ProactiveAntiRepeat
from backend.agent.conversation_compact import ConversationCompact
from backend.agent.daily_life import SpaceroomDailyLife
from backend.agent.domains.core_pipeline import CorePipeline, resolve_time_of_day
from backend.agent.domains.plugins import PluginRegistry, build_default_plugins
from backend.agent.engine.session_arbiter import SessionArbiter
from backend.agent.engine.speech_arbiter import SpeechArbiter
from backend.agent.engine.turn_context import MonikaDeps
from backend.agent.engine.turn_engine import TurnEngine
from backend.agent.expression_parser import ExpressionParser
from backend.agent.pipeline.hooks import RunHooks
from backend.agent.pipeline.output_guardrails import OutputGuardrails
from backend.agent.pipeline.prompt_assembler import PromptAssembler, resolve_affection_tier_8
from backend.agent.pipeline.reasoning_router import ReasoningRouter
from backend.agent.runtime_adapters import (
    EngineToolAdapter,
    LLMGatewayAdapter,
    OutputGuardrailsAdapter,
    PromptBuilderAdapter,
    TurnLedger,
)
from backend.agent.tasks import InteractiveTask, ProactiveTask, result_to_legacy_dict
from backend.agent.tools.router import ToolRouter
from backend.config import config as app_config
from backend.hygiene.budget import turn_hygiene_scope
from backend.memory.models import Episode

logger = logging.getLogger("monika.agent.runtime")


class AgentRuntime:
    """
    Unified Wave 1 runtime replacing monolithic AgentLoop.
    Routes all interactive, proactive, and idle turns through SessionArbiter -> TurnEngine (<250 LOC).
    """

    def __init__(
        self,
        memory_store: Any,
        llm_client: Any,
        *,
        expression_parser: Optional[ExpressionParser] = None,
        sprite_mapper: Optional[SpriteMapper] = None,
        prompt_assembler: Optional[PromptAssembler] = None,
        reasoning_router: Optional[ReasoningRouter] = None,
        consolidator: Optional[Any] = None,
        tool_router: Optional[ToolRouter] = None,
        tool_registry: Optional[ToolRouter] = None,
        affect_engine: Optional[Any] = None,
        mood_engine: Optional[Any] = None,
        perception: Optional[Any] = None,
        session_manager: Optional[Any] = None,
        vision_analyzer: Optional[Any] = None,
        reminders_store: Optional[Any] = None,
        idle_scheduler: Optional[Any] = None,
        idle_loop: Optional[Any] = None,
        smarthome_service: Optional[Any] = None,
        voice_service: Optional[Any] = None,
        trace_store: Optional[Any] = None,
        notice_queue: Optional[Any] = None,
        recipe_engine: Optional[Any] = None,
        privacy_state: Optional[Any] = None,
        gift_store: Optional[Any] = None,
        mas_session_store: Optional[Any] = None,
        profile_store: Optional[Any] = None,
        dossier_store: Optional[Any] = None,
        proactive_router: Optional[Any] = None,
        milestone_engine: Optional[Any] = None,
        mcp_registry: Optional[Any] = None,
        mcp_discovery: Optional[Any] = None,
        speech_arbiter: Optional[SpeechArbiter] = None,
        dialogue_state_provider: Optional[Any] = None,
        prompt_audit: Optional[Any] = None,
        quota_manager: Optional[Any] = None,
        inner_thoughts: Optional[Any] = None,
        condenser: Optional[Any] = None,
        graphiti_service: Optional[Any] = None,
        embedding_service: Optional[Any] = None,
        hybrid_retriever: Optional[Any] = None,
        default_use_tools: bool = True,
        tg_debounce_seconds: float = 0.0,
    ) -> None:
        self.store = memory_store
        self.llm = llm_client
        self.llm_client = llm_client
        self.parser = expression_parser or ExpressionParser()
        self.consolidator = consolidator
        self.default_use_tools = bool(default_use_tools)

        self.tool_router: Optional[ToolRouter] = tool_router or tool_registry
        self.speech_arbiter = speech_arbiter or SpeechArbiter()
        if speech_arbiter is None:
            def _stop_room_music() -> None:
                from backend.music import get_room_music_service

                get_room_music_service().stop()

            self.speech_arbiter.bind_room_music(stop_fn=_stop_room_music)
        self.plugin_registry = PluginRegistry(build_default_plugins())
        self.sprite_mapper = sprite_mapper or SpriteMapper.from_default()
        self.prompt_assembler = prompt_assembler or PromptAssembler.from_default(
            plugin_registry=self.plugin_registry,
        )
        self.reasoning_router = reasoning_router or ReasoningRouter()
        self.compact = ConversationCompact()
        self.daily_life = SpaceroomDailyLife()
        self.dialogue_anti_repeat = DialogueAntiRepeat()
        self.proactive_anti_repeat = ProactiveAntiRepeat()
        self.anti_repeat = self.proactive_anti_repeat
        self._recent_chat_outputs: Deque[str] = deque(maxlen=8)
        self._recent_sprites: Deque[str] = deque(maxlen=12)
        self._recent_turns: Deque[Dict[str, Any]] = deque(maxlen=6)

        eff_affect = affect_engine if affect_engine is not None else mood_engine
        eff_idle = idle_scheduler or idle_loop
        self.core_pipeline = CorePipeline(
            memory_store=memory_store,
            affect_engine=eff_affect,
            perception=perception,
            session_manager=session_manager,
            vision_analyzer=vision_analyzer,
            reminders_store=reminders_store,
            smarthome_service=smarthome_service,
            notice_queue=notice_queue,
            privacy_state=privacy_state,
            gift_store=gift_store,
            mas_session_store=mas_session_store,
            profile_store=profile_store,
            dossier_store=dossier_store,
            idle_scheduler=eff_idle,
            mcp_discovery=mcp_discovery,
            speech_arbiter=self.speech_arbiter,
            plugin_registry=self.plugin_registry,
        )
        self.output_guardrails = OutputGuardrails(
            expression_parser=self.parser,
            sprite_mapper=self.sprite_mapper,
        )
        self.hooks = RunHooks(
            trace_store=trace_store,
            notice_queue=notice_queue,
            consolidator=consolidator,
            llm_client=llm_client,
        )

        self.ledger = TurnLedger()
        self._tool_adapter = EngineToolAdapter(self.tool_router, self.ledger)
        self._llm_gateway = LLMGatewayAdapter(llm_client, core_pipeline=self.core_pipeline, ledger=self.ledger)
        self._prompt_builder = PromptBuilderAdapter(
            memory_store=memory_store,
            core_pipeline=self.core_pipeline,
            ledger=self.ledger,
            compact=self.compact,
            condenser=condenser,
            hybrid_retriever=hybrid_retriever,
            daily_life=self.daily_life,
            llm_client=llm_client,
            prompt_assembler=self.prompt_assembler,
            reasoning_router=self.reasoning_router,
            tool_router_provider=lambda: self.tool_router,
            recent_turns_provider=lambda: list(self._recent_turns),
            emotion_hub_provider=lambda: self.emotion_hub,
            system_context_hook=lambda: self._system_context(),
            mcp_registry_provider=lambda: self.mcp_registry,
            file_drop_provider=lambda: self.file_drop_service,
            proactive_anti_repeat=self.proactive_anti_repeat,
            recent_outputs_provider=lambda: list(self._recent_chat_outputs),
            milestone_engine_provider=lambda: self.milestone_engine,
        )
        self._guard_adapter = OutputGuardrailsAdapter(
            guardrails=self.output_guardrails,
            core_pipeline=self.core_pipeline,
            ledger=self.ledger,
            tool_router=self.tool_router,
            llm_gateway=self._llm_gateway,
            recent_sprites_provider=lambda: list(self._recent_sprites),
            on_sprites_used=self._record_recent_sprites,
        )

        hitl_mgr = self.tool_router.deps.get_hitl_manager() if self.tool_router is not None else None
        self.deps = MonikaDeps(
            llm_gateway=self._llm_gateway,
            prompt_builder=self._prompt_builder,
            tool_router=self._tool_adapter,
            inspection_pipeline=self.tool_router.pipeline if self.tool_router is not None else None,
            output_guardrails=self._guard_adapter,
            hooks=self.hooks,
            hitl_manager=hitl_mgr,
            speech_arbiter=self.speech_arbiter,
        )
        self.engine = TurnEngine(self.deps)
        self.arbiter = SessionArbiter(self.engine, tg_debounce_seconds=tg_debounce_seconds)

        self.proactive_task = ProactiveTask(
            self.arbiter,
            memory_store=memory_store,
            perception=perception,
            session_manager=session_manager,
            smarthome_service=smarthome_service,
            voice_service=voice_service,
            notice_queue=notice_queue,
            privacy_state=privacy_state,
            mcp_registry=mcp_registry,
            proactive_router=proactive_router,
            profile_store=profile_store,
            idle_scheduler=eff_idle,
            mas_session_store=mas_session_store,
            prompt_audit=prompt_audit,
            llm_client=llm_client,
            dialogue_state_provider=dialogue_state_provider,
            anti_repeat=self.proactive_anti_repeat,
            budget_resolver=self._resolve_budget_profile,
            on_tool_abort_finalize=self._finalize_proactive_tool_abort,
            inner_thoughts=inner_thoughts,
            quota_manager=quota_manager,
        )
        self.interactive_task = InteractiveTask(
            self.arbiter,
            core_pipeline=self.core_pipeline,
            idle_scheduler=eff_idle,
            perception=perception,
            anti_repeat=self.proactive_anti_repeat,
            proactive_task=self.proactive_task,
            privacy_state=privacy_state,
            budget_resolver=self._resolve_budget_profile,
            max_steps=6,
            max_tool_calls=10,
        )

        # Runtime service pointers synced across pipeline/tasks/tools
        self.affect_engine = eff_affect
        self.mood_engine = eff_affect
        self.perception = perception
        self.session_manager = session_manager
        self.vision_analyzer = vision_analyzer
        self.reminders_store = reminders_store
        self.idle_loop = eff_idle
        self.smarthome_service = smarthome_service
        self.voice_service = voice_service
        self.trace_store = trace_store
        self.notice_queue = notice_queue
        self.recipe_engine = recipe_engine
        self.privacy_state = privacy_state
        self.gift_store = gift_store
        self.mas_session_store = mas_session_store
        self.profile_store = profile_store
        self.dossier_store = dossier_store
        self.proactive_router = proactive_router
        self.milestone_engine = milestone_engine
        self.mcp_registry = mcp_registry
        self.mcp_discovery = mcp_discovery
        self.dialogue_state_provider = dialogue_state_provider
        self.prompt_audit = prompt_audit
        self.quota_manager = quota_manager
        self.inner_thoughts = inner_thoughts
        self.condenser = condenser
        self.graphiti_service = graphiti_service
        self.embedding_service = embedding_service
        self.hybrid_retriever = hybrid_retriever
        self.emotion_hub: Any = None
        self.watch_together_service: Any = None
        self.speaker_manager: Any = None
        self.alice_dialog_manager: Any = None
        self.home_scenarios_engine: Any = None
        self.meme_service: Any = None
        self.browser_service: Any = None
        self.file_drop_service: Any = None
        self.ide_service: Any = None
        self.shutdown_timeout: float = 10.0
        self.proactive_llm_round_timeout_seconds: float = 60.0
        self.max_tool_steps: int = 6

    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        cp = self.__dict__.get("core_pipeline")
        hk = self.__dict__.get("hooks")
        it = self.__dict__.get("interactive_task")
        pt = self.__dict__.get("proactive_task")
        tr = self.__dict__.get("tool_router")

        if name == "llm" and "_llm_gateway" in self.__dict__:
            self._llm_gateway.llm = value
            self.llm_client = value
        if name == "shutdown_timeout" and hk is not None:
            hk.shutdown_timeout = float(value)

        if name in ("affect_engine", "mood_engine"):
            other = "mood_engine" if name == "affect_engine" else "affect_engine"
            super().__setattr__(other, value)
            if cp is not None:
                cp.affect_engine = value
        elif name in ("perception", "session_manager", "vision_analyzer", "reminders_store",
                      "smarthome_service", "notice_queue", "privacy_state", "gift_store", "mas_session_store",
                      "profile_store", "dossier_store", "mcp_discovery", "tainted_policy") and cp is not None:
            setattr(cp, name, value)
        if name in ("condenser", "hybrid_retriever") and "_prompt_builder" in self.__dict__:
            setattr(self._prompt_builder, name, value)
        if name in ("quota_manager", "inner_thoughts"):
            if pt is not None:
                setattr(pt, name, value)
            il = self.__dict__.get("idle_loop")
            if il is not None and hasattr(il, name):
                setattr(il, name, value)
            if name == "quota_manager":
                cd = self.__dict__.get("condenser")
                if cd is not None and hasattr(cd, "quota_manager"):
                    cd.quota_manager = value
        if name in ("idle_loop", "idle_scheduler"):
            if cp is not None:
                cp.idle_scheduler = value
            if it is not None:
                it.idle_scheduler = value
            if pt is not None:
                pt.idle_scheduler = value
            if value is not None:
                qm = self.__dict__.get("quota_manager")
                ith = self.__dict__.get("inner_thoughts")
                if qm is not None and getattr(value, "quota_manager", None) is None and hasattr(value, "quota_manager"):
                    value.quota_manager = qm
                if ith is not None and getattr(value, "inner_thoughts", None) is None and hasattr(value, "inner_thoughts"):
                    value.inner_thoughts = ith
        if name in ("trace_store", "notice_queue", "consolidator", "tainted_policy") and hk is not None:
            setattr(hk, name, value)
        if name in ("perception", "privacy_state") and it is not None:
            setattr(it, name, value)
        if name in ("perception", "session_manager", "smarthome_service", "voice_service", "notice_queue",
                    "privacy_state", "mcp_registry", "proactive_router", "profile_store",
                    "mas_session_store", "prompt_audit", "dialogue_state_provider") and pt is not None:
            setattr(pt, name, value)
        if name == "trace_store" and tr is not None:
            tr.trace_store = value
        if name == "mcp_registry" and tr is not None:
            tr.mcp_registry = value
            if value is not None and hasattr(value, "hitl"):
                tr.hitl_manager = value.hitl
                if "engine" in self.__dict__:
                    from dataclasses import replace as _dc_replace

                    self.deps = _dc_replace(self.deps, hitl_manager=value.hitl)
                    self.engine.deps = self.deps
        if name == "mcp_discovery" and tr is not None:
            tr.mcp_discovery = value

    @property
    def tool_registry(self) -> Optional[ToolRouter]:
        return self.tool_router

    @tool_registry.setter
    def tool_registry(self, value: Optional[ToolRouter]) -> None:
        self.tool_router = value
        if "_tool_adapter" in self.__dict__:
            self._tool_adapter.router = value
        if "_guard_adapter" in self.__dict__:
            self._guard_adapter.tool_router = value
        if "engine" in self.__dict__:
            from dataclasses import replace as _dc_replace

            self.deps = _dc_replace(
                self.deps,
                inspection_pipeline=value.pipeline if value is not None else None,
                hitl_manager=value.deps.get_hitl_manager() if value is not None else None,
            )
            self.engine.deps = self.deps

    @property
    def live_status(self) -> Dict[str, Any]:
        return self.hooks.get_live_status()

    @property
    def tainted_policy(self) -> str:
        return self.hooks.tainted_policy

    @tainted_policy.setter
    def tainted_policy(self, value: str) -> None:
        clean = str(value or "balanced").strip().lower()
        self.hooks.tainted_policy = clean
        self.core_pipeline.tainted_policy = clean

    @property
    def _background_tasks(self) -> set:
        return self.hooks._background_tasks

    @staticmethod
    def strip_non_sexting_rp_actions(text: str, *args: Any, **kwargs: Any) -> str:
        from backend.agent.pipeline.output_guardrails import strip_non_sexting_rp_actions as _strip

        return _strip(text, *args, **kwargs)

    @staticmethod
    def _filter_segments_non_sexting_rp(*args: Any, **kwargs: Any) -> Any:
        from backend.agent.pipeline.output_guardrails import filter_segments_non_sexting_rp as _filter

        return _filter(*args, **kwargs)

    @staticmethod
    def _is_sexting_turn(*args: Any, **kwargs: Any) -> bool:
        from backend.agent.domains.core_pipeline import is_sexting_turn as _is_sext

        return _is_sext(*args, **kwargs)

    async def _maybe_record_auto_agenda(self, user_message: str) -> None:
        await self.core_pipeline.maybe_record_auto_agenda(user_message)

    async def _build_system_context(self, **kwargs: Any) -> str:
        return await self.core_pipeline.build_system_context(**kwargs)

    def _select_proactive_mcp_spotlight(
        self,
        *,
        past_topics: Optional[List[Dict[str, Any]]] = None,
        include_sensitive: bool = True,
        now_ts: Optional[float] = None,
    ) -> Any:
        pt = self.__dict__.get("proactive_task")
        if pt is not None:
            return pt.select_proactive_mcp_spotlight(
                past_topics=past_topics,
                include_sensitive=include_sensitive,
                now_ts=now_ts,
            )
        from backend.agent.tasks.proactive_task import ProactiveTask as _PT

        temp = _PT(None, mcp_registry=self.__dict__.get("mcp_registry"))
        last_used = self.__dict__.get("_mcp_spotlight_last_used")
        if isinstance(last_used, dict):
            temp._mcp_spotlight_last_used = last_used
        return temp.select_proactive_mcp_spotlight(
            past_topics=past_topics,
            include_sensitive=include_sensitive,
            now_ts=now_ts,
        )

    async def _generate(
        self,
        messages: Sequence[Dict[str, Any]],
        temperature: float = 0.85,
        use_tools: bool = True,
        *,
        allowed_tools: Optional[Any] = None,
        max_steps: Optional[int] = None,
        tool_events_out: Optional[List[Dict[str, Any]]] = None,
        channel: str = "mas",
    ) -> tuple[str, List[str], List[str]]:
        """Direct multi-step tool loop delegating through TurnEngine + ToolInspectionPipeline."""
        import asyncio as _asyncio
        from datetime import datetime as _dt, timezone as _tz
        from backend.agent.engine.turn_context import (
            MonikaDeps as _Deps,
            StageCapabilities as _Caps,
            TurnContext as _Ctx,
            TurnInput as _Inp,
            TurnPolicy as _Policy,
            UsageLimits as _Limits,
        )
        from backend.agent.engine.turn_engine import TurnEngine as _Engine

        _ = allowed_tools
        turn_id = f"gen_{uuid.uuid4().hex[:10]}"
        norm_ch = "mas" if str(channel or "").strip().lower() == "spaceroom" else str(channel or "mas").strip().lower()
        mode = "proactive" if norm_ch == "proactive" else ("idle" if norm_ch == "idle" else "interactive")
        eff_steps = max(1, int(max_steps if max_steps is not None else self.max_tool_steps))
        entry = self.ledger.get_or_create(turn_id)
        entry.prompt_messages = list(messages)
        entry.temperature = float(temperature)
        entry.tools_enabled = bool(use_tools)
        entry.raw_context = {"use_tools": bool(use_tools), "channel": norm_ch}

        ctx = _Ctx(
            turn_id=turn_id,
            policy=_Policy(
                mode=mode,
                channel=norm_ch,
                priority="low" if mode in ("proactive", "idle") else "high",
                structured_dialogue=False,
                max_steps=eff_steps + 1,
                max_tool_calls=20 if use_tools else 0,
                allow_memory_write=(mode != "idle"),
            ),
            capabilities=_Caps.for_channel(norm_ch),
            created_at=_dt.now(_tz.utc),
        )

        class _StaticPrompt:
            def prepare(self, _c: Any, _i: Any) -> Dict[str, Any]:
                return {"messages": list(messages), "metadata": {}}

        class _EventHook:
            async def on_tool(self, _c: Any, call: Any, verdict: Any, res: Any) -> None:
                if tool_events_out is None:
                    return
                dec = str(getattr(verdict, "decision", "allow") or "allow").lower() if verdict is not None else "allow"
                status = "denied" if dec == "deny" else ("error" if getattr(res, "is_error", False) else "ok")
                tool_events_out.append({
                    "name": getattr(call, "name", ""),
                    "status": status,
                    "error": getattr(res, "error", None),
                })

        class _TimedLLM:
            def __init__(self, gw: Any, timeout_s: Optional[float]) -> None:
                self._gw = gw
                self._timeout_s = timeout_s

            async def complete(self, c: Any, msgs: List[Dict[str, Any]], tools: Optional[List[Dict[str, Any]]] = None) -> Any:
                coro = self._gw.complete(c, msgs, tools=tools)
                if self._timeout_s is not None and self._timeout_s > 0:
                    return await _asyncio.wait_for(coro, timeout=self._timeout_s)
                return await coro

        timeout_s = self.proactive_llm_round_timeout_seconds if norm_ch == "proactive" else None
        raw_gw = self._llm_gateway
        deps = _Deps(
            llm_gateway=_TimedLLM(raw_gw, timeout_s),
            prompt_builder=_StaticPrompt(),
            tool_router=self._tool_adapter if use_tools else None,
            inspection_pipeline=self.tool_router.pipeline if (use_tools and isinstance(self.tool_router, ToolRouter)) else None,
            hooks=_EventHook(),
            hitl_manager=self.tool_router.deps.get_hitl_manager() if isinstance(self.tool_router, ToolRouter) else None,
        )
        eng = _Engine(deps, default_limits=_Limits(max_steps=eff_steps + 1, max_tool_calls=20 if use_tools else 0))
        res = await eng.run(ctx, _Inp(text="", kind=mode, metadata={"use_tools": bool(use_tools)}))
        text = str(getattr(res, "text", "") or "")
        if getattr(res, "status", "ok") == "aborted" and not text and hasattr(self.llm, "generate"):
            try:
                raw_fb = await raw_gw._call_text(list(messages), temperature=float(temperature), max_tokens=None)
                text = raw_fb if isinstance(raw_fb, str) else str(getattr(raw_fb, "content", "") or "")
            except Exception:
                text = ""
        tools_used = list(entry.tools_used)
        tool_actions = list(entry.tool_actions)
        self.ledger.drop(turn_id)
        return text, tools_used, tool_actions

    def _system_context(self) -> str:
        """Extension hook point preserved for wave5 EmotionContextHub attachment."""
        return ""

    def _resolve_budget_profile(self, mode: str = "live") -> Any:
        provider = str(getattr(self.llm, "default_provider", "cliproxy") or "cliproxy")
        is_local: Optional[bool] = None
        fn = getattr(self.llm, "_is_local_target", None)
        if callable(fn) and not inspect.iscoroutinefunction(fn) and type(fn).__name__ != "AsyncMock":
            val = fn(provider)
            if inspect.iscoroutine(val):
                val.close()
            elif isinstance(val, bool):
                is_local = val
        return app_config.hygiene.resolve_budget_profile(mode=mode, provider=provider, is_local=is_local)

    def hygiene_snapshot(self) -> Dict[str, Any]:
        return self.hooks.hygiene_snapshot()

    def stats(self) -> Dict[str, Any]:
        return {
            "interactive_busy": self.arbiter.is_interactive_busy(),
            "followup_depth": self.arbiter.followup_depth,
            "tools_count": len(self.tool_router.names) if self.tool_router is not None else 0,
            "hygiene": self.hooks.hygiene_stats,
        }

    def _maybe_stop_room_music_for_actions(
        self,
        actions: List[str],
        tool_events: Optional[List[Dict[str, Any]]] = None,
        *,
        channel: str = "mas",
        hyg: Optional[Any] = None,
    ) -> bool:
        return self.core_pipeline.maybe_stop_room_music_for_actions(
            actions, tool_events=tool_events, channel=channel, hyg=hyg
        )

    async def _execute_rescued_calls(
        self,
        rescued_calls: Sequence[Dict[str, Any]],
        prompt_messages: Sequence[Dict[str, Any]],
        temperature: float,
        structured_dialogue: bool,
        tools_used: List[str],
        tool_actions: List[str],
        tool_events: List[Dict[str, Any]],
    ) -> Optional[str]:
        if self.tool_router is None:
            return None

        async def _exec(name: str, args: Dict[str, Any]) -> Any:
            return await self.tool_router.execute(name, args)

        async def _llm_gen(msgs: List[Dict[str, Any]], temperature: float = 0.85) -> str:
            r = await self._llm_gateway._call_text(msgs, temperature=temperature, max_tokens=None)
            return r if isinstance(r, str) else str(r.get("content") or "")

        return await self.output_guardrails.rescue_dsml_tool_calls(
            rescued_calls,
            tool_executor=_exec,
            prompt_messages=prompt_messages,
            llm_generate=_llm_gen,
            temperature=temperature,
            structured_dialogue=structured_dialogue,
            tools_used=tools_used,
            tool_actions=tool_actions,
            tool_events=tool_events,
        )

    def _record_recent_sprites(self, sprites: Sequence[str]) -> None:
        for sp in sprites or ():
            code = str(sp or "").strip()
            if code:
                self._recent_sprites.append(code)

    async def _record_episode_with_dialogues(self, episode: Episode, dialogues_json: Any = None) -> None:
        if self.store is None or not hasattr(self.store, "record_episode"):
            return
        if dialogues_json:
            episode.metadata.setdefault("dialogues_json", dialogues_json)
        sig = inspect.signature(self.store.record_episode)
        has_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if dialogues_json is not None and (has_kw or "dialogues_json" in sig.parameters):
            await self.store.record_episode(episode, dialogues_json=dialogues_json)
        else:
            await self.store.record_episode(episode)

    async def handle_message(
        self,
        message: str,
        *,
        player_name: Optional[str] = None,
        affection: Optional[float] = None,
        location: str = "spaceroom",
        context: Optional[Dict[str, Any]] = None,
        event_sink: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Process an interactive chat turn through SessionArbiter -> TurnEngine."""
        ctx_dict = dict(context or {}) if isinstance(context, dict) else {}
        temporary_chat = bool(ctx_dict.get("temporary_chat") or ctx_dict.get("no_memory_consolidation"))
        use_tools = bool(ctx_dict.get("use_tools", self.default_use_tools)) and self.tool_router is not None
        if not use_tools:
            ctx_dict["max_tool_calls"] = 0

        if not temporary_chat and self.store is not None and hasattr(self.store, "update_core_memory"):
            if player_name or affection is not None:
                try:
                    await self.store.update_core_memory(player_name=player_name, affection_level=affection)
                except Exception:
                    pass

        eff_player = player_name or "Милый"
        eff_affection: float = float(affection) if affection is not None else 0.0
        if self.store is not None and hasattr(self.store, "get_core_memory"):
            try:
                cm = await self.store.get_core_memory()
                if not player_name and getattr(cm, "player_name", None):
                    eff_player = str(cm.player_name)
                if affection is None and getattr(cm, "affection_level", None) is not None:
                    eff_affection = float(cm.affection_level)
            except Exception:
                pass

        if isinstance(self.affect_engine, AffectEngine):
            try:
                _, tier_name = resolve_affection_tier_8(eff_affection)
                rb_atts: List[Dict[str, Any]] = list(ctx_dict.get("attachments") or [])
                if ctx_dict.get("image_data_uris") or ctx_dict.get("file_drop_id"):
                    rb_atts.append({"type": "image"})
                if ctx_dict.get("is_voice_note"):
                    rb_atts.append({"type": "voice_note"})
                rb = classify_reality_bridge(
                    {"text": message, "kind": str(ctx_dict.get("event_kind") or "message"), "attachments": rb_atts},
                    vision_meta=ctx_dict.get("vision_meta") if isinstance(ctx_dict.get("vision_meta"), dict) else None,
                )
                if rb.active:
                    await self.affect_engine.apply_external_event_async(
                        ExternalAffectEvent(
                            kind=str(rb.kind or "photo"),
                            intensity=0.85,
                            mas_aff_tier=tier_name,
                            metadata={"text": message, "vision_meta": ctx_dict.get("vision_meta")},
                        )
                    )
                else:
                    self.affect_engine.update_from_interaction(message, affection=eff_affection)
                    await self.affect_engine.save_state_async()
                ctx_dict["_affect_applied"] = True
            except Exception:
                logger.debug("AffectEngine pre-turn update skipped", exc_info=True)
        elif self.mood_engine is not None and hasattr(self.mood_engine, "update_from_interaction"):
            try:
                self.mood_engine.update_from_interaction(message)
            except Exception:
                pass

        if not temporary_chat:
            await self.core_pipeline.record_gift_memories(ctx_dict, eff_player, time_of_day=resolve_time_of_day())
            await self.core_pipeline.maybe_record_auto_agenda(message)

        channel = "telegram" if location == "telegram" else ("mas" if location == "spaceroom" else location)
        with turn_hygiene_scope(
            channel=channel,
            tainted=bool(ctx_dict.get("tainted", False)),
            tainted_policy=self.tainted_policy,
            hitl_approved=bool(ctx_dict.get("hitl_approved", False)),
        ):
            res = await self.interactive_task.handle(
                message,
                player_name=eff_player,
                affection=affection,
                location=location,
                context=ctx_dict,
                event_sink=event_sink,
            )
            res = await self._maybe_finalize_after_tool_abort(res, ctx_dict, channel=channel)

        out = result_to_legacy_dict(res)
        if not out.get("message_id"):
            out["message_id"] = f"msg_{uuid.uuid4().hex[:12]}"
        tid = out.get("trace_id") or self.hooks.get_last_trace_id(getattr(res, "turn_id", ""))
        if tid:
            out["trace_id"] = tid
        if out.get("response"):
            self._recent_chat_outputs.append(out["response"])

        meta = getattr(res, "metadata", None) or {}
        if meta.get("prefix_sha256"):
            out["prefix_sha256"] = meta["prefix_sha256"]
        if "thinking_enabled" in meta:
            out["thinking_enabled"] = bool(meta["thinking_enabled"])
        if meta.get("coe") is not None:
            out["coe"] = meta["coe"]
        self._recent_turns.append({
            "user": message,
            "system2": bool(meta.get("thinking_enabled", False)),
        })

        notice_ids = list(meta.get("notice_ids") or [])
        delivery_ok = (
            getattr(res, "status", "ok") == "ok"
            and bool(out.get("response"))
            and "небольшие помехи в канале связи" not in str(out.get("response") or "")
        )
        if notice_ids and delivery_ok and self.notice_queue is not None:
            try:
                await self.notice_queue.mark_delivered(notice_ids, channel=channel)
            except Exception:
                pass

        await self._commit_milestone_awakening(
            getattr(res, "turn_id", ""),
            out,
            channel=location,
            ok=delivery_ok,
            is_proactive=False,
        )

        if delivery_ok and not ctx_dict.get("_skip_batch_prefetch"):
            out["segments"] = await self._maybe_prefetch_voice(
                out.get("segments") or [],
                ctx_dict,
                priority="normal",
            )

        if not temporary_chat and self.store is not None and hasattr(self.store, "record_episode") and out.get("response"):
            self.hooks.set_live_status(True, "записывает в дневник...")
            try:
                dlg_payload = meta.get("dialogues_json") or out.get("dialogues") or None
                ep = Episode(
                    id=out["message_id"],
                    summary=out["response"][:120],
                    user_input_raw=message,
                    agent_response_raw=out["response"],
                    emotion=str(out.get("emotion") or "neutral"),
                    mas_expression=out.get("expression"),
                    location=location,
                    metadata={
                        "location": location,
                        "expression": out.get("expression"),
                        "tools_used": out.get("tools_used", []),
                        "tainted": bool(meta.get("tainted", False)),
                        "trace_id": out.get("trace_id") or "",
                    },
                )
                await self._record_episode_with_dialogues(ep, dialogues_json=dlg_payload)
            except Exception:
                logger.debug("Failed to record chat episode", exc_info=True)
            finally:
                self.hooks.set_live_status(False, "")
            if self.consolidator is not None:
                self.hooks.schedule_consolidation(
                    user_message=message,
                    monika_reply=out["response"],
                    player_name=eff_player,
                    affection=eff_affection,
                    temporary_chat=temporary_chat,
                    vault_private=bool(ctx_dict.get("vault_private", False)),
                    reminder_store=self.reminders_store,
                    dossier_store=self.dossier_store,
                )

        self.ledger.drop(getattr(res, "turn_id", ""))
        return out

    async def generate_proactive_thought(
        self,
        *,
        player_name: Optional[str] = None,
        affection: Optional[float] = None,
        location: str = "spaceroom",
        context: Optional[Dict[str, Any]] = None,
        reason: str = "silence",
        event_sink: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Generate a LOW-priority proactive thought through SessionArbiter -> TurnEngine."""
        ctx_dict = dict(context or {}) if isinstance(context, dict) else {}
        use_tools = bool(ctx_dict.get("use_tools", self.default_use_tools)) and self.tool_router is not None
        if not use_tools:
            ctx_dict["max_tool_calls"] = 0

        with turn_hygiene_scope(
            channel="proactive",
            tainted=bool(ctx_dict.get("tainted", False)),
            tainted_policy=self.tainted_policy,
        ):
            res = await self.proactive_task.trigger(
                reason=reason,
                player_name=player_name,
                affection=affection,
                location=location,
                context=ctx_dict,
                event_sink=event_sink,
            )

        suppressed = getattr(res, "status", "") == "suppressed"
        aborted = getattr(res, "abort_reason", None) or getattr(res, "aborted_reason", None)
        preempted = aborted == "preempted_by_interactive" or bool((getattr(res, "metadata", None) or {}).get("preempted"))
        out = result_to_legacy_dict(res, suppressed=suppressed, preempted=preempted)
        if not out.get("message_id"):
            out["message_id"] = f"pro_{uuid.uuid4().hex[:12]}"
        tid = out.get("trace_id") or self.hooks.get_last_trace_id(getattr(res, "turn_id", ""))
        if tid:
            out["trace_id"] = tid

        res_meta = getattr(res, "metadata", None) or {}
        if res_meta.get("prefix_sha256"):
            out["prefix_sha256"] = res_meta["prefix_sha256"]
        proactive_ok = (
            not suppressed
            and not preempted
            and bool(out.get("response"))
            and "небольшие помехи в канале связи" not in str(out.get("response") or "")
        )
        await self._commit_milestone_awakening(
            getattr(res, "turn_id", ""),
            out,
            channel=location,
            ok=proactive_ok,
            is_proactive=True,
            proactive_seed_cat=str(res_meta.get("proactive_bucket") or res_meta.get("seed_category") or ""),
        )
        if proactive_ok:
            prefetch_ctx = dict(ctx_dict)
            is_manual_proactive = bool(
                prefetch_ctx.get("manual_trigger")
                or prefetch_ctx.get("force_window_tact_bypass")
                or str(reason or "").strip().lower() == "manual"
            )
            req_prefetch_mode = str(prefetch_ctx.get("tts_prefetch_mode") or "").strip().lower()
            if not is_manual_proactive and req_prefetch_mode in ("", "all_blocking"):
                prefetch_ctx["tts_prefetch_mode"] = "bg_all"
            out["segments"] = await self._maybe_prefetch_voice(
                out.get("segments") or [],
                prefetch_ctx,
                priority="low",
            )
        if not suppressed and not preempted and out.get("response") and self.store is not None and hasattr(self.store, "record_episode"):
            self.hooks.set_live_status(True, "записывает в дневник...")
            try:
                dlg_payload = res_meta.get("dialogues_json") or out.get("dialogues") or None
                ep = Episode(
                    id=out["message_id"],
                    summary=out["response"][:120],
                    user_input_raw="[Игрок молчит за столом]",
                    agent_response_raw=out["response"],
                    emotion=str(out.get("emotion") or "neutral"),
                    mas_expression=out.get("expression"),
                    location=location,
                    metadata={"proactive": True, "location": location},
                )
                await self._record_episode_with_dialogues(ep, dialogues_json=dlg_payload)
            except Exception:
                logger.debug("Failed to record proactive episode", exc_info=True)
            finally:
                self.hooks.set_live_status(False, "")

        self.ledger.drop(getattr(res, "turn_id", ""))
        return out

    async def _maybe_prefetch_voice(
        self,
        segments: List[Dict[str, Any]],
        context: Optional[Dict[str, Any]],
        *,
        priority: str = "normal",
    ) -> List[Dict[str, Any]]:
        """Запускает пакетную предгенерацию озвучки для MAS-клиента, если голос включён."""
        if not self.voice_service or not segments:
            return segments
        ctx = context or {}
        if not bool(ctx.get("structured_dialogue", False)):
            return segments
        if ctx.get("voice_enabled") is False:
            return segments
        if getattr(self.voice_service, "silent_mode", False) or getattr(self.voice_service, "_silent_mode", False):
            return segments

        mode = ctx.get("tts_prefetch_mode")
        self.hooks.set_live_status(True, "подбирает голос...")
        try:
            await self.voice_service.start_batch_prefetch(
                segments=segments,
                mode=mode,
                status_callback=lambda lbl: self.hooks.set_live_status(True, lbl),
                priority=priority,
            )
        except Exception as exc:
            logger.warning("Batch TTS prefetch skipped due to error: %s", exc)
        finally:
            self.hooks.set_live_status(False, "")
        return segments

    async def _commit_milestone_awakening(
        self,
        turn_id: str,
        out: Dict[str, Any],
        *,
        channel: str,
        ok: bool,
        is_proactive: bool = False,
        proactive_seed_cat: str = "",
    ) -> None:
        """Фиксирует завершение сцены пробуждения (commit_awakening) или вечерний проактив."""
        entry = self.ledger.get(turn_id)
        scene = getattr(entry, "active_milestone_scene", None) if entry is not None else None
        clean_text = str(out.get("response") or "")
        out.setdefault("milestone_affection_gain", 0)
        if not ok or not clean_text or self.milestone_engine is None:
            return
        if scene is not None and hasattr(self.milestone_engine, "commit_awakening"):
            try:
                m_res = await self.milestone_engine.commit_awakening(
                    scene["capability_id"],
                    quote=clean_text,
                    segments=out.get("segments") or [],
                    delivered_channel=channel,
                )
                if isinstance(m_res, dict):
                    out["segments"] = m_res.get("segments") or out.get("segments") or []
                    out["milestone_affection_gain"] = int(m_res.get("milestone_affection_gain") or 0)
            except Exception:
                logger.debug("Milestone commit_awakening failed", exc_info=True)
        elif is_proactive and hasattr(self.milestone_engine, "record_capability_success"):
            hour = datetime.now().hour
            if 17 <= hour <= 23:
                try:
                    await self.milestone_engine.record_capability_success(
                        "first_proactive_evening",
                        channel=channel,
                        context_meta={"hour": hour, "seed": proactive_seed_cat},
                    )
                except Exception:
                    logger.debug("Milestone first_proactive_evening record failed", exc_info=True)

    async def _finalize_proactive_tool_abort(
        self,
        res: Any,
        turn_ctx: Any,
        proactive_meta: Dict[str, Any],
    ) -> Any:
        return await self._maybe_finalize_after_tool_abort(
            res,
            proactive_meta,
            channel=turn_ctx.policy.channel,
            mode="proactive",
            turn_ctx_override=turn_ctx,
        )

    async def _maybe_finalize_after_tool_abort(
        self,
        res: Any,
        ctx_dict: Dict[str, Any],
        *,
        channel: str,
        mode: str = "interactive",
        turn_ctx_override: Optional[Any] = None,
    ) -> Any:
        """If TurnEngine stopped due to step/repeat cap after tools already ran, synthesize one clean no-tools reply."""
        if getattr(res, "status", "ok") != "aborted":
            return res
        aborted = getattr(res, "abort_reason", None) or getattr(res, "aborted_reason", None)
        if aborted not in (
            "usage_limit_steps",
            "usage_limit_tool_calls",
            "stuck_repeated_action_obs",
            "stuck_repeated_tool_error",
        ):
            return res
        entry = self.ledger.get(getattr(res, "turn_id", ""))
        allow_empty_tools = aborted in ("stuck_repeated_tool_error", "stuck_repeated_action_obs")
        if (
            entry is None
            or ((not allow_empty_tools) and (not entry.tools_used and not entry.tool_events))
            or not hasattr(self.llm, "generate")
        ):
            return res
        try:
            synth_msgs = list(self._llm_gateway._sanitize_messages(entry.prompt_messages))
            if mode == "proactive":
                synth_msgs.append({
                    "role": "user",
                    "content": "Инструменты больше не вызывай. Просто скажи одну короткую тёплую проактивную мысль своими словами.",
                })
            raw_final = await self._llm_gateway._call_text(
                synth_msgs,
                temperature=entry.temperature,
                max_tokens=entry.max_tokens,
            )
            final_text = raw_final if isinstance(raw_final, str) else str(getattr(raw_final, "content", "") or "")
            if not final_text.strip():
                return res
            turn_ctx = turn_ctx_override or self.interactive_task.build_context(
                location="spaceroom" if channel == "mas" else channel,
                context=ctx_dict,
                turn_id=entry.turn_id,
            )
            guarded = await self._guard_adapter.apply(
                turn_ctx,
                final_text,
                metadata={
                    "player_name": entry.player_name,
                    "allow_18_plus": entry.allow_18_plus,
                    "tools_enabled": entry.tools_enabled,
                    "user_message": entry.user_message,
                    "recent_outputs": list(entry.recent_outputs),
                    "tainted": entry.tainted,
                },
            )
            from backend.agent.engine.turn_context import TurnResult as _TR

            synthesized = _TR(
                turn_id=entry.turn_id,
                status="ok",
                text=guarded.text,
                dialogues=list(guarded.dialogues),
                actions=list(guarded.actions),
                steps_executed=int(getattr(res, "steps_executed", 0)),
                tool_calls_executed=int(getattr(res, "tool_calls_executed", 0)),
                metadata=dict(guarded.metadata),
            )
            await self.hooks.on_turn_end(turn_ctx, synthesized)
            return synthesized
        except Exception:
            logger.debug("Final synthesis after tool abort skipped", exc_info=True)
            return res

    async def shutdown(self, timeout: Optional[float] = None) -> None:
        """Close SessionArbiter and await pending RunHooks background consolidation/evaluators."""
        await self.arbiter.close()
        await self.hooks.shutdown(timeout=timeout)
