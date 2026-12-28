"""FastAPI-сервер Monika AI Agent (`python backend/main.py` или `python -m backend.main`)."""
import logging, os, sys, time
from contextlib import asynccontextmanager

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from backend.agent.affect import AffectEngine
from backend.agent.expression_parser import ExpressionParser
from backend.agent.idempotency import RequestDeduplicator
from backend.agent.llm_client import LLMClient
from backend.agent.runtime import AgentRuntime
from backend.agent.tasks.idle_scheduler import IdleScheduler
from backend.agent.tools import ToolRouter
from backend.api import (
    AppRuntime, ChatRequest, ChatResponse, ImportMasRequest, OFFLINE_CITIES_COORDINATES,
    PUBLIC_PATHS, SynthesizeVoiceRequest, UserQuizSubmitRequest, api_credentials_valid,
    geocode_location, paired_telemetry_context, resolve_cors_origins,
)
from backend.api.setup_routes import settings_language_router, setup_router
from backend.api.update_routes import update_router
from backend.bridges import TelegramBridge
from backend.config import config
from backend.memory.consolidator import MemoryConsolidator
from backend.memory.gifts import GiftHistoryStore
from backend.memory.mas_sessions import MasSessionLifecycleStore
from backend.memory.reminders import ReminderStore
from backend.memory.sqlite_store import SQLiteMemoryStore
from backend.notifications import MASNotificationRouter
from backend.perception.service import PerceptionService
from backend.perception.sessions import create_session_manager
from backend.perception.vision import VisionAnalyzer
from backend.recipes.runtime import init_observability_and_recipes, shutdown_observability_and_recipes
from backend.runtime.bootstrap import (
    init_runtime_hygiene, register_runtime_background_tasks, shutdown_runtime_hygiene,
)
from backend.runtime.wave2_bootstrap import (
    auto_import_mas_memories_if_needed, init_wave2_services, attach_milestones_to_services,
    register_app_routers, shutdown_wave2_services,
)
from backend.runtime.wave3_bootstrap import init_wave3_services, register_wave3_routers, shutdown_wave3_services
from backend.runtime.wave4_bootstrap import init_wave4_services, register_wave4_routers, shutdown_wave4_services
from backend.runtime.wave5_bootstrap import init_wave5_services, register_wave5_routers, shutdown_wave5_services
from backend.security.action_log import log_action, run_api_token_and_action_middleware
from backend.security.guard import default_guard
from backend.security.privacy_state import create_privacy_state
from backend.smarthome import create_smarthome_service
from backend.storage.telemetry_store import TelemetryStore
from backend.voice import VoiceService

logger = logging.getLogger("monika.server")
start_time = time.time()

memory_store = SQLiteMemoryStore(db_path=str(config.memory.get_resolved_db_path()), diary_dir=str(config.memory.get_resolved_diary_dir()))
llm_client = LLMClient(config)
expression_parser = ExpressionParser()
consolidator = MemoryConsolidator(memory_store)
voice_service = VoiceService.from_config(config)
vision_analyzer = VisionAnalyzer.from_config(config)
_data_dir = config.memory.get_resolved_db_path().parent
affect_engine = AffectEngine(db_path=str(config.memory.get_resolved_db_path()))
mood_engine = affect_engine
privacy_state = create_privacy_state(str(_data_dir / "privacy_state.json"), vision_analyzer=vision_analyzer, intimacy_18_plus=bool(getattr(getattr(config, "intimacy", None), "allow_18_plus", False)))

perception_service = session_manager = reminders_store = idle_loop = telegram_bridge = smarthome_service = None
trace_store = notice_queue = recipe_engine = telemetry_store = notification_router = gift_store = mas_session_store = None
prompt_audit = event_loop_watchdog = thread_health_probe = task_supervisor = None
profile_store = followup_engine = lifekit_services = proactive_services = milestone_engine = chess_services = profile_manager = invite_engine = None
storage_manager = download_safety_guard = ux_settings_store = greeting_service = quick_replies_service = meme_service = file_drop_service = None
dossier_store = bg_quota_manager = inner_thoughts_engine = condenser = graphiti_service = embedding_store = embedding_service = hybrid_retriever = None
mcp_registry = mcp_discovery = mcp_server = emotion_hub = None

agent_loop = AgentRuntime(
    memory_store=memory_store, llm_client=llm_client, expression_parser=expression_parser, consolidator=consolidator,
    tool_router=ToolRouter.from_providers(default_guard(), config.memory.get_resolved_diary_dir() / "notes", memory_store=memory_store, perception_provider=lambda: perception_service, diary_dir=config.memory.get_resolved_diary_dir(), vision_provider=lambda: vision_analyzer, smarthome_provider=lambda: smarthome_service),
    affect_engine=affect_engine, vision_analyzer=vision_analyzer, voice_service=voice_service, default_use_tools=True,
)
session_arbiter, turn_engine, speech_arbiter = agent_loop.arbiter, agent_loop.engine, agent_loop.speech_arbiter
request_deduplicator = RequestDeduplicator()
runtime = AppRuntime(sys.modules[__name__])


@asynccontextmanager
async def lifespan(app: FastAPI):
    global perception_service, session_manager, reminders_store, idle_loop, telegram_bridge, smarthome_service
    global trace_store, notice_queue, recipe_engine, telemetry_store, notification_router, gift_store, mas_session_store
    global prompt_audit, event_loop_watchdog, thread_health_probe, task_supervisor, profile_store, followup_engine, lifekit_services, proactive_services, milestone_engine, chess_services, profile_manager, invite_engine
    created_reminders = created_idle = created_telegram = created_smarthome = created_telemetry = created_gifts = created_audit = False
    wave2_state: dict = {}; wave3_state: dict = {}; wave4_state: dict = {}; wave5_state: dict = {}; obs_flags = (False, False, False)

    await memory_store.initialize()
    await affect_engine.initialize()
    await auto_import_mas_memories_if_needed(memory_store)

    active_db_path = getattr(memory_store, "db_path", None) or str(config.memory.get_resolved_db_path())
    active_diary_dir = getattr(memory_store, "diary_dir", None) or config.memory.get_resolved_diary_dir()
    if telemetry_store is None:
        telemetry_store = TelemetryStore.for_memory_db(active_db_path)
        await telemetry_store.initialize()
        created_telemetry = True

    if reminders_store is None:
        reminders_store = ReminderStore(db_path=str(active_db_path)); await reminders_store.initialize(); created_reminders = True
    if notification_router is None:
        notification_router = MASNotificationRouter(privacy_state=privacy_state, telegram_provider=lambda: telegram_bridge, settings_path="backend/data/notifications_settings.json")
    if gift_store is None:
        gift_store = GiftHistoryStore(db_path=str(active_db_path), diary_dir=active_diary_dir); await gift_store.initialize(); created_gifts = True
    if mas_session_store is None:
        mas_session_store = MasSessionLifecycleStore(state_path="backend/data/mas_session_state.json", memory_store=memory_store, diary_dir=active_diary_dir, mood_engine=mood_engine, notification_router=notification_router)

    trace_store, notice_queue, recipe_engine, obs_flags = await init_observability_and_recipes(
        config, active_db_path, trace_store=trace_store, notice_queue=notice_queue, recipe_engine=recipe_engine,
        agent_loop=agent_loop, llm_client=llm_client, default_guard_fn=default_guard,
        perception_provider=lambda: perception_service, telegram_provider=lambda: telegram_bridge,
        smarthome_provider=lambda: smarthome_service, notification_router_provider=lambda: notification_router,
    )
    prompt_audit, event_loop_watchdog, thread_health_probe, task_supervisor, created_audit = await init_runtime_hygiene(
        config, active_db_path, llm_client=llm_client, voice_service=voice_service, notice_queue_provider=lambda: notice_queue,
        prompt_audit=prompt_audit, event_loop_watchdog=event_loop_watchdog, thread_health_probe=thread_health_probe, task_supervisor=task_supervisor)
    _lite_or_setup = (str(getattr(config, "profile", "standard")).lower() == "lite") or (
        bool(config.needs_setup()) if hasattr(config, "needs_setup") else False
    )
    wave2_state = await init_wave2_services(
        active_db_path=active_db_path, memory_store=memory_store, privacy_state=privacy_state, llm_client=llm_client,
        agent_loop=agent_loop, smarthome_provider=lambda: smarthome_service, reminders_store=reminders_store,
        mood_engine=mood_engine, trace_store=trace_store, diary_dir=active_diary_dir, perception_provider=lambda: perception_service,
        mas_session_provider=lambda: mas_session_store, existing_profile_store=profile_store,
        existing_followup_engine=followup_engine, existing_lifekit_services=lifekit_services,
        existing_proactive_services=proactive_services, existing_milestone_engine=milestone_engine,
        existing_chess_services=chess_services, existing_profile_manager=profile_manager,
        notification_router_provider=lambda: notification_router, telegram_provider=lambda: telegram_bridge,
        start_scheduler=False,
    )
    profile_store, followup_engine, lifekit_services, proactive_services, milestone_engine, chess_services, profile_manager = (
        wave2_state["profile_store"], wave2_state["followup_engine"], wave2_state["lifekit_services"],
        wave2_state["proactive_services"], wave2_state["milestone_engine"], wave2_state["chess_services"], wave2_state["profile_manager"],
    )
    invite_engine = proactive_services.get("invites") if isinstance(proactive_services, dict) else None

    for _fld, _val in (("mood_engine", mood_engine), ("vision_analyzer", vision_analyzer), ("voice_service", voice_service), ("reminders_store", reminders_store), ("privacy_state", privacy_state), ("gift_store", gift_store), ("mas_session_store", mas_session_store)):
        setattr(agent_loop, _fld, _val)
    if isinstance(getattr(agent_loop, "tool_registry", None), ToolRouter):
        agent_loop.tool_registry.reminder_store = reminders_store
        agent_loop.tool_registry.vision_provider = lambda: vision_analyzer
        agent_loop.tool_registry.smarthome_provider = lambda: smarthome_service
        agent_loop.tool_registry.gift_store_provider = lambda: gift_store
        agent_loop.tool_registry.privacy_state = privacy_state

    if session_manager is None:
        session_manager = create_session_manager(memory_store, active_diary_dir, vision_analyzer, config)
    agent_loop.session_manager = session_manager
    if invite_engine is not None:
        invite_engine.session_manager = session_manager
    if config.perception.enabled:
        perception_service = PerceptionService(
            store=memory_store, heartbeat_seconds=config.perception.heartbeat_seconds,
            keep_days=config.perception.keep_days, source_mode=config.perception.source_mode,
            stale_seconds=config.perception.stale_seconds, session_manager=session_manager, telemetry_store=telemetry_store,
        )
        agent_loop.perception = perception_service; await perception_service.start()
    if idle_loop is None:
        idle_loop = IdleScheduler(
            arbiter=agent_loop.arbiter,
            memory_store=memory_store,
            diary_dir=active_diary_dir,
            llm_client=llm_client,
            tool_router=agent_loop.tool_registry,
            enabled=config.autonomy.idle_enabled,
            idle_interval_seconds=config.autonomy.idle_interval_seconds,
            min_idle_seconds=config.autonomy.min_idle_seconds,
            mood_engine=mood_engine,
            trace_store=trace_store,
            mas_session_store=mas_session_store,
        ); created_idle = True
    _start_idle = bool(created_idle and config.autonomy.idle_enabled)
    agent_loop.idle_loop = idle_loop; agent_loop.dialogue_state_provider = lambda: notification_router.get_dialogue_state()
    if mas_session_store is not None: mas_session_store.idle_loop = idle_loop
    if telegram_bridge is None:
        telegram_bridge = TelegramBridge(
            agent_loop=agent_loop, memory_store=memory_store, mood_engine=mood_engine, reminder_store=reminders_store,
            voice_service=voice_service, llm_client=llm_client, smarthome_service=smarthome_service, recipe_engine=recipe_engine,
            notification_router=notification_router, mas_session_store=mas_session_store, diary_dir=active_diary_dir,
            poll_timeout=config.autonomy.telegram_poll_timeout, reminder_check_interval=config.autonomy.reminder_check_interval_seconds,
            invite_engine=invite_engine,
        ); created_telegram = True
    _start_telegram = bool(created_telegram and config.autonomy.telegram_enabled)
    if smarthome_service is None:
        smarthome_service = create_smarthome_service(
            config, vision_analyzer=vision_analyzer, voice_service=voice_service,
            perception_provider=lambda: perception_service, telegram_provider=lambda: telegram_bridge, agent_provider=lambda: agent_loop,
        ); created_smarthome = True; await smarthome_service.start()
    agent_loop.smarthome_service = smarthome_service
    if telegram_bridge is not None:
        telegram_bridge.smarthome_service = smarthome_service; telegram_bridge.recipe_engine = recipe_engine
    attach_milestones_to_services(milestone_engine, voice_service=voice_service, vision_analyzer=vision_analyzer, smarthome_service=smarthome_service, telegram_bridge=telegram_bridge, idle_loop=idle_loop, profile_manager=profile_manager, proactive_services=proactive_services)
    register_runtime_background_tasks(
        task_supervisor,
        idle_loop=idle_loop,
        telegram_bridge=telegram_bridge,
        wave2_scheduler=wave2_state.get("wave2_scheduler"),
        start_idle=_start_idle,
        start_telegram=_start_telegram,
        start_wave2=(not _lite_or_setup),
    )
    wave3_state = await init_wave3_services(
        config=config, active_db_path=str(active_db_path), active_diary_dir=active_diary_dir, memory_store=memory_store, llm_client=llm_client,
        agent_loop=agent_loop, mood_engine=mood_engine, privacy_state=privacy_state, profile_store=profile_store, mas_session_store=mas_session_store,
        idle_loop=idle_loop, telegram_bridge=telegram_bridge, vision_analyzer=vision_analyzer, voice_service=voice_service,
        lifekit_services=lifekit_services, proactive_services=proactive_services, start_precache=(not _lite_or_setup), target_module=sys.modules[__name__],
    )
    wave4_state = await init_wave4_services(
        config=config, active_db_path=str(active_db_path), privacy_state=privacy_state, agent_loop=agent_loop,
        recipe_engine=recipe_engine, voice_service=voice_service, target_module=sys.modules[__name__],
    )
    wave5_state = await init_wave5_services(config=config, active_db_path=str(active_db_path), privacy_state=privacy_state, agent_loop=agent_loop, mood_engine=mood_engine, target_module=sys.modules[__name__])

    log_action("lifecycle", "server.startup", actor="system", details={
        "provider": llm_client.default_provider, "model": llm_client.active_model(),
        "perception_enabled": config.perception.enabled, "idle_enabled": config.autonomy.idle_enabled,
        "telegram_enabled": config.autonomy.telegram_enabled, "allow_screenshots": config.perception.allow_screenshots,
    })

    yield

    log_action("lifecycle", "server.shutdown", actor="system")
    try:
        if telegram_bridge is not None and created_telegram:
            await telegram_bridge.stop(); telegram_bridge = None
        if idle_loop is not None and created_idle:
            await idle_loop.stop(); idle_loop = agent_loop.idle_loop = None
        if perception_service is not None:
            await perception_service.stop(); perception_service = agent_loop.perception = None
        if session_manager is not None:
            await session_manager.flush_ended_sessions(force_all=True); session_manager = agent_loop.session_manager = None
        if smarthome_service is not None and created_smarthome:
            await smarthome_service.stop(); smarthome_service = agent_loop.smarthome_service = None
        await agent_loop.shutdown()
    finally:
        await shutdown_runtime_hygiene(
            llm_client=llm_client, prompt_audit=prompt_audit, created_audit=created_audit,
            event_loop_watchdog=event_loop_watchdog, thread_health_probe=thread_health_probe, task_supervisor=task_supervisor)
        prompt_audit = event_loop_watchdog = thread_health_probe = task_supervisor = None
        trace_store, notice_queue, recipe_engine = await shutdown_observability_and_recipes(
            trace_store, notice_queue, recipe_engine, obs_flags, agent_loop=agent_loop, idle_loop=idle_loop,
        )
        await shutdown_wave2_services(
            agent_loop=agent_loop, profile_store=profile_store, created_profile=bool(wave2_state.get("created_profile")),
            lifekit_services=lifekit_services, created_lifekit=bool(wave2_state.get("created_lifekit")),
            proactive_services=proactive_services, created_proactive=bool(wave2_state.get("created_proactive")),
            milestone_engine=milestone_engine, created_milestones=bool(wave2_state.get("created_milestones")),
            chess_services=chess_services, created_chess=bool(wave2_state.get("created_chess")),
            wave2_scheduler=wave2_state.get("wave2_scheduler"),
        )
        await shutdown_wave3_services(wave3_state=wave3_state, target_module=sys.modules[__name__])
        await shutdown_wave4_services(wave4_state=wave4_state, agent_loop=agent_loop, target_module=sys.modules[__name__])
        await shutdown_wave5_services(wave5_state=wave5_state, agent_loop=agent_loop, target_module=sys.modules[__name__])
        for _k, _fk in (("profile_store", "created_profile"), ("lifekit_services", "created_lifekit"), ("proactive_services", "created_proactive"), ("milestone_engine", "created_milestones"), ("chess_services", "created_chess")):
            if wave2_state.get(_fk): globals()[_k] = None
        if wave2_state.get("created_proactive"):
            invite_engine = None
        for _store_name, _flag in (("reminders_store", created_reminders), ("gift_store", created_gifts), ("telemetry_store", created_telemetry)):
            _st = globals().get(_store_name)
            if _st is not None and _flag:
                try: await _st.close()
                except Exception as exc: logger.warning("Failed to close %s cleanly: %s", _store_name, exc)
                globals()[_store_name] = None
        if isinstance(getattr(agent_loop, "tool_registry", None), ToolRouter):
            agent_loop.tool_registry.reminder_store = agent_loop.tool_registry.gift_store_provider = None
        agent_loop.reminders_store = agent_loop.gift_store = None
        try: await affect_engine.close()
        except Exception as exc: logger.warning("Failed to close affect_engine cleanly: %s", exc)
        try: await memory_store.close()
        except Exception as exc: logger.warning("Failed to close memory_store cleanly: %s", exc)


app = FastAPI(title="Monika AI Agent Backend", description="High-performance backend for Monika After Story (MAS)", version="0.2.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=resolve_cors_origins(),
    allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)

_PUBLIC_PATHS = PUBLIC_PATHS | {"/mcp/monika", "/workload", "/get_workload"}


@app.middleware("http")
async def api_token_guard(request: Request, call_next):
    return await run_api_token_and_action_middleware(request, call_next, public_paths=_PUBLIC_PATHS, credentials_validator=api_credentials_valid)


# Регистрация модульных роутеров
register_app_routers(app, runtime); register_wave3_routers(app, runtime); register_wave4_routers(app, runtime); register_wave5_routers(app, runtime)
app.include_router(setup_router(lambda: config, llm_client_provider=lambda: llm_client, memory_store_provider=lambda: memory_store))
app.include_router(settings_language_router(lambda: config))
app.include_router(update_router(lambda: config))


def run_server() -> None:
    """Запуск uvicorn с параметрами из config.yaml."""
    import uvicorn
    uvicorn.run("backend.main:app", host=config.server.host, port=config.server.port, log_level="debug" if config.server.debug else "info")

if __name__ == "__main__": run_server()
