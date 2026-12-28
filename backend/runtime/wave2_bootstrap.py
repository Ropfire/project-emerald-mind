"""Modular Wave 2 router registration and store lifecycle helpers (keeps backend/main.py <300 lines)."""
from __future__ import annotations

import logging
import os
from typing import Any, Callable, Dict, List, Optional, Tuple

from backend.lifekit import (
    CountdownStore,
    CurrencyConverter,
    KitchenStore,
    QuickNotesStore,
    ShoppingListStore,
    TimerStore,
    WeatherService,
    lifekit_router,
)
from backend.profile import AdaptiveFollowupEngine, PlayerProfileStore, profile_router
from backend.proactive import (
    ActivityInviteEngine,
    BreakReminderEngine,
    CalendarStore,
    PresenceService,
    ProactiveRouter,
)
from backend.proactive.news_filters import NewsFilterPipeline
from backend.proactive.routes import proactive_router
from backend.proactive.sources import FeedPoller
from backend.agent.milestones import MilestoneEngine
from backend.api.milestones_routes import milestones_router
from backend.api.chess_routes import chess_router
from backend.api.profile_routes import profiles_router
from backend.chess import ChessAnalyzer, ChessSessionManager
from backend.profiles import ProfileManager
from backend.runtime.wave2_scheduler import Wave2Scheduler

logger = logging.getLogger("monika.runtime.wave2")


async def auto_import_mas_memories_if_needed(memory_store: Any) -> None:
    try:
        from backend.memory.mas_importer import get_default_json_path, import_mas_memories

        json_path = get_default_json_path()
        if json_path.exists():
            core = await memory_store.get_core_memory()
            if core.affection_level < 1000.0 or not core.key_relationship_facts:
                logger.info("Found mas_imported_memories.json with uninitialized CoreMemory. Auto-importing...")
                await import_mas_memories(memory_store, json_path=json_path)
    except Exception as exc:
        logger.warning("Auto-import of MAS memories failed/skipped: %s", exc)


def wave2_routers(runtime: Any) -> Tuple[Any, ...]:
    def _lk_part(key: str) -> Callable[[], Any]:
        def _get() -> Any:
            lk = runtime.lifekit_services
            return lk.get(key) if isinstance(lk, dict) else None
        return _get

    def _pr_part(key: str) -> Callable[[], Any]:
        def _get() -> Any:
            ps = runtime.proactive_services
            return ps.get(key) if isinstance(ps, dict) else None
        return _get

    return (
        profile_router(
            lambda: runtime.profile_store,
            followup_engine_provider=lambda: runtime.followup_engine,
            memory_store_provider=lambda: runtime.memory_store,
            dossier_store_provider=lambda: runtime.get("dossier_store"),
        ),
        lifekit_router(
            weather_provider=_lk_part("weather"),
            currency_provider=_lk_part("currency"),
            countdown_provider=_lk_part("countdowns"),
            timer_provider=_lk_part("timers"),
            kitchen_provider=_lk_part("kitchen"),
            shopping_provider=_lk_part("shopping"),
            quick_notes_provider=_lk_part("quick_notes"),
            reminder_provider=lambda: runtime.reminders_store,
            memory_store_provider=lambda: runtime.memory_store,
        ),
        proactive_router(
            router_provider=_pr_part("router"),
            calendar_provider=_pr_part("calendar"),
            breaks_provider=_pr_part("breaks"),
            feeds_provider=_pr_part("feeds"),
            invite_provider=lambda: runtime.get("invite_engine") or _pr_part("invites")(),
        ),
        milestones_router(lambda: runtime.milestone_engine),
        chess_router(
            analyzer_provider=lambda: (runtime.chess_services or {}).get("analyzer") if isinstance(runtime.chess_services, dict) else None,
            session_provider=lambda: (runtime.chess_services or {}).get("session") if isinstance(runtime.chess_services, dict) else None,
            milestone_provider=lambda: runtime.milestone_engine,
            llm_client_provider=lambda: runtime.llm_client,
        ),
        profiles_router(
            manager_provider=lambda: runtime.profile_manager,
            llm_client_provider=lambda: runtime.llm_client,
            voice_service_provider=lambda: runtime.voice_service,
        ),
    )


def register_app_routers(app: Any, runtime: Any) -> None:
    from backend.agent.affect import affect_router
    from backend.agent.tasks.idle_scheduler import idle_router
    from backend.api import chat_router, maica_router, memory_router
    from backend.api.gift_routes import gift_router
    from backend.api.notifications_routes import notifications_router
    from backend.api.session_routes import mas_session_router
    from backend.bridges import telegram_router
    from backend.dashboard import dashboard_router
    from backend.dashboard.spa import ui_router
    from backend.diagnostics import diagnostics_router
    from backend.memory.reminders import reminders_router
    from backend.observability import trace_router
    from backend.perception.transport import telemetry_router
    from backend.perception.vision import vision_router
    from backend.recipes import recipes_router
    from backend.runtime.bootstrap import hygiene_runtime_routers
    from backend.security.action_log import action_log_router
    from backend.security.privacy_state import privacy_router
    from backend.smarthome import smarthome_router
    from backend.voice import voice_router

    routers = (
        action_log_router(),
        privacy_router(lambda: runtime.get("privacy_state")),
        telemetry_router(
            lambda: runtime.perception_service,
            vision_provider=lambda: runtime.vision_analyzer,
            notification_router_provider=lambda: runtime.get("notification_router"),
        ),
        notifications_router(
            lambda: runtime.get("notification_router"),
            idle_loop_provider=lambda: runtime.idle_loop,
        ),
        gift_router(lambda: runtime.get("gift_store")),
        mas_session_router(lambda: runtime.mas_session_store),
        vision_router(lambda: runtime.vision_analyzer),
        voice_router(lambda: runtime.voice_service, include_legacy_alias=True, agent_provider=lambda: runtime.agent_loop),
        affect_router(lambda: getattr(runtime, "affect_engine", None) or runtime.mood_engine),
        reminders_router(lambda: runtime.reminders_store),
        idle_router(lambda: runtime.idle_loop),
        telegram_router(lambda: runtime.telegram_bridge),
        smarthome_router(lambda: runtime.smarthome_service),
        trace_router(lambda: runtime.trace_store),
        *hygiene_runtime_routers(runtime),
        recipes_router(lambda: runtime.recipe_engine, lambda: runtime.notice_queue),
        *wave2_routers(runtime),
        diagnostics_router(lambda: runtime),
        dashboard_router(lambda: runtime),
        ui_router(),
        chat_router(runtime),
        maica_router(runtime),
        memory_router(runtime),
    )
    for router in routers:
        app.include_router(router)


async def init_wave2_services(
    *,
    active_db_path: str,
    memory_store: Any,
    privacy_state: Any,
    llm_client: Any,
    agent_loop: Any,
    smarthome_provider: Optional[Callable[[], Any]] = None,
    reminders_store: Any = None,
    mood_engine: Any = None,
    trace_store: Any = None,
    diary_dir: Any = None,
    perception_provider: Optional[Callable[[], Any]] = None,
    mas_session_provider: Optional[Callable[[], Any]] = None,
    existing_profile_store: Any = None,
    existing_followup_engine: Any = None,
    existing_lifekit_services: Any = None,
    existing_proactive_services: Any = None,
    existing_milestone_engine: Any = None,
    existing_chess_services: Any = None,
    existing_profile_manager: Any = None,
    notification_router_provider: Optional[Callable[[], Any]] = None,
    telegram_provider: Optional[Callable[[], Any]] = None,
    start_scheduler: bool = True,
) -> Dict[str, Any]:
    created_profile = False
    profile_store = existing_profile_store
    if profile_store is None:
        profile_store = PlayerProfileStore(
            db_path=str(active_db_path),
            memory_store=memory_store,
            privacy_state=privacy_state,
        )
        await profile_store.initialize()
        created_profile = True

    followup_engine = existing_followup_engine
    if followup_engine is None:
        followup_engine = AdaptiveFollowupEngine(llm_client=llm_client)

    created_lifekit = False
    lifekit_services = existing_lifekit_services
    if lifekit_services is None:
        ws = WeatherService(active_db_path, smarthome_provider=smarthome_provider)
        cc = CurrencyConverter(active_db_path)
        cs = CountdownStore(active_db_path)
        ts = TimerStore(active_db_path)
        ks = KitchenStore(active_db_path)
        sh = ShoppingListStore(active_db_path, smarthome_provider=smarthome_provider)
        qn = QuickNotesStore(active_db_path)
        for svc in (ws, cc, cs, ts, ks, sh, qn):
            await svc.initialize()
        lifekit_services = {
            "weather": ws,
            "currency": cc,
            "countdowns": cs,
            "timers": ts,
            "kitchen": ks,
            "shopping": sh,
            "quick_notes": qn,
        }
        created_lifekit = True

    created_proactive = False
    proactive_services = existing_proactive_services
    if proactive_services is None:
        presence = PresenceService(
            perception_provider=perception_provider,
            mas_session_provider=mas_session_provider,
            privacy_provider=lambda: privacy_state,
        )
        cal_store = CalendarStore(active_db_path)
        nf = NewsFilterPipeline(active_db_path, privacy_state=privacy_state, mood_engine=mood_engine)
        lan_hosts = [h.strip() for h in os.getenv("MONIKA_FEED_LAN_HOSTS", "127.0.0.1").split(",") if h.strip()]
        fp = FeedPoller(active_db_path, news_filter=nf, weather_service=lifekit_services.get("weather"), allowed_lan_hosts=lan_hosts)
        pr_router = ProactiveRouter(active_db_path, presence_service=presence, memory_store=memory_store, trace_store=trace_store)
        brk = BreakReminderEngine(
            active_db_path,
            calendar_store=cal_store,
            kitchen_store=lifekit_services.get("kitchen"),
            smarthome_provider=smarthome_provider,
            mood_engine=mood_engine,
        )
        def _dialogue_state_for_invites() -> Any:
            if not callable(notification_router_provider):
                return None
            nr = notification_router_provider()
            if nr is not None and hasattr(nr, "get_dialogue_state"):
                return nr.get_dialogue_state()
            return None

        inv_engine = ActivityInviteEngine(
            active_db_path,
            presence_service=presence,
            privacy_state=privacy_state,
            dialogue_state_provider=_dialogue_state_for_invites,
            feeds_poller=fp,
            memory_store=memory_store,
        )
        for psvc in (cal_store, fp, pr_router, brk, inv_engine):
            await psvc.initialize()
        async def _discover_feed_ctx() -> List[str]:
            hints: List[str] = []
            if memory_store is not None and hasattr(memory_store, "get_core_memory"):
                try:
                    cm = await memory_store.get_core_memory()
                    prefs = getattr(cm, "active_player_preferences", None) or {}
                    hints.extend(str(v) for v in prefs.values() if v)
                    hints.extend(str(f) for f in (getattr(cm, "key_relationship_facts", None) or []) if f)
                except Exception:
                    pass
            if profile_store is not None and hasattr(profile_store, "get_all_slots"):
                try:
                    slots = await profile_store.get_all_slots()
                    for val in (slots or {}).values():
                        if isinstance(val, dict):
                            hints.append(str(val.get("value") or ""))
                        elif val:
                            hints.append(str(val))
                except Exception:
                    pass
            return hints
        fp.discover_context_provider = _discover_feed_ctx
        try:
            await fp.discover_recommended_feeds(include_defaults=True)
        except Exception as exc:
            logger.debug("Initial feed auto-discovery skipped: %s", exc)
        if reminders_store is not None and hasattr(reminders_store, "_is_workday_fn"):
            reminders_store._is_workday_fn = cal_store.is_workday_sync
        proactive_services = {
            "presence": presence,
            "calendar": cal_store,
            "router": pr_router,
            "breaks": brk,
            "feeds": fp,
            "news_filter": nf,
            "invites": inv_engine,
        }
        created_proactive = True

    created_milestones = False
    milestone_engine = existing_milestone_engine
    if milestone_engine is None:
        milestone_engine = MilestoneEngine(
            active_db_path,
            diary_dir=diary_dir,
            memory_store=memory_store,
            mood_engine=mood_engine,
        )
        await milestone_engine.initialize()
        created_milestones = True

    created_chess = False
    chess_services = existing_chess_services
    if chess_services is None:
        ca = ChessAnalyzer(trace_store=trace_store)
        cs_mgr = ChessSessionManager(active_db_path, diary_dir=diary_dir, mood_engine=mood_engine)
        await cs_mgr.initialize()
        chess_services = {"analyzer": ca, "session": cs_mgr}
        created_chess = True

    profile_manager = existing_profile_manager
    if profile_manager is None:
        from pathlib import Path as _P
        data_dir = _P(active_db_path).resolve().parent
        profile_manager = ProfileManager(data_dir=data_dir)
    from backend.profiles.manager import sync_runtime_profile_clients
    sync_runtime_profile_clients(
        profile_manager,
        llm_client=llm_client,
        voice_service=getattr(agent_loop, "voice_service", None) if agent_loop is not None else None,
        force_silent_toggle=False,
    )

    agent_loop.profile_store = profile_store
    agent_loop.proactive_router = proactive_services.get("router") if isinstance(proactive_services, dict) else None
    agent_loop.milestone_engine = milestone_engine
    if hasattr(agent_loop, "tool_registry") and agent_loop.tool_registry is not None:
        agent_loop.tool_registry.lifekit_provider = lambda: lifekit_services
        agent_loop.tool_registry.proactive_provider = lambda: proactive_services
        agent_loop.tool_registry.milestone_provider = lambda: milestone_engine

    wave2_scheduler = Wave2Scheduler(
        lifekit_services=lifekit_services if isinstance(lifekit_services, dict) else {},
        proactive_services=proactive_services if isinstance(proactive_services, dict) else {},
        reminders_store=reminders_store,
        perception_provider=perception_provider,
        notification_router_provider=notification_router_provider,
        telegram_provider=telegram_provider,
        meme_provider=(lambda: getattr(agent_loop, "meme_service", None)) if agent_loop is not None else None,
    )
    if start_scheduler:
        await wave2_scheduler.start()

    return {
        "profile_store": profile_store,
        "followup_engine": followup_engine,
        "lifekit_services": lifekit_services,
        "proactive_services": proactive_services,
        "milestone_engine": milestone_engine,
        "chess_services": chess_services,
        "profile_manager": profile_manager,
        "wave2_scheduler": wave2_scheduler,
        "created_profile": created_profile,
        "created_lifekit": created_lifekit,
        "created_proactive": created_proactive,
        "created_milestones": created_milestones,
        "created_chess": created_chess,
    }


def attach_milestones_to_services(
    milestone_engine: Any,
    *,
    voice_service: Any = None,
    vision_analyzer: Any = None,
    smarthome_service: Any = None,
    telegram_bridge: Any = None,
    idle_loop: Any = None,
    profile_manager: Any = None,
    proactive_services: Any = None,
) -> None:
    for svc in (voice_service, vision_analyzer, smarthome_service, telegram_bridge, idle_loop, profile_manager):
        if svc is not None:
            try:
                setattr(svc, "milestone_engine", milestone_engine)
            except Exception:
                pass
    if telegram_bridge is not None and isinstance(proactive_services, dict):
        pr_router = proactive_services.get("router")
        if pr_router is not None:
            try:
                telegram_bridge.proactive_router = pr_router
            except Exception:
                pass
        inv_engine = proactive_services.get("invites")
        if inv_engine is not None:
            try:
                telegram_bridge.invite_engine = inv_engine
            except Exception:
                pass


async def shutdown_wave2_services(
    *,
    agent_loop: Any,
    profile_store: Any = None,
    created_profile: bool = False,
    lifekit_services: Any = None,
    created_lifekit: bool = False,
    proactive_services: Any = None,
    created_proactive: bool = False,
    milestone_engine: Any = None,
    created_milestones: bool = False,
    chess_services: Any = None,
    created_chess: bool = False,
    wave2_scheduler: Any = None,
) -> None:
    if wave2_scheduler is not None and hasattr(wave2_scheduler, "stop"):
        try:
            await wave2_scheduler.stop()
        except Exception as exc:
            logger.warning("Failed to stop wave2_scheduler cleanly: %s", exc)
    if isinstance(chess_services, dict) and created_chess:
        sess = chess_services.get("session")
        if sess is not None and hasattr(sess, "close"):
            try:
                await sess.close()
            except Exception as exc:
                logger.warning("Failed to close chess session cleanly: %s", exc)
    if agent_loop is not None:
        agent_loop.profile_store = None
        agent_loop.proactive_router = None
        agent_loop.milestone_engine = None
        if hasattr(agent_loop, "tool_registry") and agent_loop.tool_registry is not None:
            agent_loop.tool_registry.lifekit_provider = None
            agent_loop.tool_registry.proactive_provider = None
            agent_loop.tool_registry.milestone_provider = None
    if milestone_engine is not None and created_milestones:
        try:
            await milestone_engine.close()
        except Exception as exc:
            logger.warning("Failed to close milestone_engine cleanly: %s", exc)
    if profile_store is not None and created_profile:
        try:
            await profile_store.close()
        except Exception as exc:
            logger.warning("Failed to close profile_store cleanly: %s", exc)
    if isinstance(lifekit_services, dict) and created_lifekit:
        for name, svc in lifekit_services.items():
            if hasattr(svc, "close"):
                try:
                    await svc.close()
                except Exception as exc:
                    logger.warning("Failed to close lifekit.%s cleanly: %s", name, exc)
    if isinstance(proactive_services, dict) and created_proactive:
        for name, svc in proactive_services.items():
            if hasattr(svc, "close"):
                try:
                    await svc.close()
                except Exception as exc:
                    logger.warning("Failed to close proactive.%s cleanly: %s", name, exc)
