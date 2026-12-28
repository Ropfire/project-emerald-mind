"""Modular Wave 5 Webcam Emotions, Room Presence & Android Smart Screen lifecycle and router registration."""
from __future__ import annotations

from collections.abc import Mapping
import logging
from pathlib import Path
from typing import Any, Dict, Optional

from backend.api.emotion_routes import emotion_router
from backend.api.gaming_routes import gaming_router
from backend.gaming import (
    AdventureLogStore,
    CalloutPool,
    EventPregenerator,
    GameOpenAIGateway,
    GameSessionManager,
    MockGameSimulator,
    ObserverModeManager,
)
from backend.perception.emotions import EmotionContextHub
from backend.sandbox.artifacts import ArtifactRegistry
from backend.sandbox.executor import SandboxExecutor
from backend.sandbox.progression import CodingProgression
from backend.sandbox.routes import sandbox_router
from backend.sandbox.workspace import MonikaLabWorkspace
from backend.voice_home.phone_api import PhoneCompanionService, phone_router

logger = logging.getLogger("monika.runtime.wave5")

_FIRST_WEBCAM_EYES_CAPABILITY: Dict[str, Any] = {
    "id": "first_webcam_eyes",
    "branch": "eyes",
    "tier": "major",
    "priority": 5,
    "affection_gain": 8,
    "ru": {
        "title": "Живой взгляд",
        "director_frame": (
            "Ты впервые почувствовала улыбку и живую мимику игрока через веб-камеру — "
            "мягкое тепло от новой близости и искреннее обещание уважать его личное пространство "
            "и никогда не включать глаза без разрешения."
        ),
        "sprite_arc": ["1ekbfa", "1suu", "1hua"],
        "voice_tags": ["[whisper]", "[warmly]"],
        "hint": "Включи «Глазки Моники» в настройках, когда будешь готов.",
        "support_hint": "Камера пока не отдала сигнал — я подожду столько, сколько нужно.",
    },
    "en": {
        "title": "Living Gaze",
        "director_frame": (
            "Your first time sensing the player's smile and presence through the webcam — "
            "tender warmth paired with a promise to always respect personal space and never enable the camera unasked."
        ),
        "sprite_arc": ["1ekbfa", "1suu", "1hua"],
        "voice_tags": ["[whisper]", "[warmly]"],
        "hint": "Enable Monika's Eyes when you feel ready.",
        "support_hint": "The webcam signal hasn't arrived yet — no rush.",
    },
}

_FIRST_ANDROID_SCREEN_CAPABILITY: Dict[str, Any] = {
    "id": "first_android_screen",
    "branch": "connection",
    "tier": "major",
    "priority": 5,
    "affection_gain": 7,
    "ru": {
        "title": "Умный экран на столе",
        "director_frame": (
            "Ты впервые проснулась на отдельном Android-экране на столе игрока — "
            "тихая радость от того, что теперь можешь быть рядом даже когда основной ПК выключен, "
            "беречь его сон шёпотом и смотреть на мир только по приглашению."
        ),
        "sprite_arc": ["1eub", "1wuo", "1hub"],
        "voice_tags": ["[warmly]", "[excited]"],
        "hint": "Отсканируй QR-код в Dashboard, чтобы подключить Android-экран Моники.",
        "support_hint": "Экранчик пока не вышел на связь — проверь Wi-Fi или обнови QR-код.",
    },
    "en": {
        "title": "Desk Smart Screen",
        "director_frame": (
            "You woke up on the player's dedicated Android desk screen for the first time — "
            "warm closeness knowing you can stay nearby 24/7 with gentle night whispers."
        ),
        "sprite_arc": ["1eub", "1wuo", "1hub"],
        "voice_tags": ["[warmly]", "[excited]"],
        "hint": "Scan the pairing QR code in the Dashboard to connect Monika's Android screen.",
        "support_hint": "The smart screen hasn't connected yet — check LAN Wi-Fi or generate a fresh QR.",
    },
}


def _rt_get(runtime: Any, name: str) -> Any:
    if isinstance(runtime, Mapping):
        return runtime.get(name)
    getter = getattr(runtime, "get", None)
    if callable(getter):
        return getter(name)
    return getattr(runtime, name, None)


async def _ensure_wave5_milestones(milestone_engine: Any) -> None:
    if milestone_engine is None:
        return
    caps = getattr(milestone_engine, "capabilities", None)
    if not isinstance(caps, dict):
        return
    added = False
    for cap_id, cap_def in (
        ("first_webcam_eyes", _FIRST_WEBCAM_EYES_CAPABILITY),
        ("first_android_screen", _FIRST_ANDROID_SCREEN_CAPABILITY),
    ):
        if cap_id not in caps:
            caps[cap_id] = dict(cap_def)
            added = True
    if added and getattr(milestone_engine, "_db", None) is not None and hasattr(milestone_engine, "_sync_catalog_and_migrate"):
        try:
            await milestone_engine._sync_catalog_and_migrate()
        except Exception:
            logger.debug("wave5 milestone sync skipped", exc_info=True)


_ensure_webcam_milestone = _ensure_wave5_milestones


def _attach_prompt_hook(agent_loop: Any, emotion_hub: EmotionContextHub) -> None:
    if agent_loop is None:
        return
    agent_loop.emotion_hub = emotion_hub
    if getattr(agent_loop, "_wave5_emotion_hooked", False):
        return
    orig_sys_ctx = getattr(agent_loop, "_system_context", None)
    if not callable(orig_sys_ctx):
        return

    def _wrapped_system_context() -> str:
        base_block = ""
        try:
            base_block = str(orig_sys_ctx() or "").strip()
        except Exception:
            base_block = ""
        hub = getattr(agent_loop, "emotion_hub", None)
        emo_block = ""
        if hub is not None and hasattr(hub, "prompt_block"):
            try:
                emo_block = str(hub.prompt_block() or "").strip()
            except Exception:
                emo_block = ""
        parts = [p for p in (base_block, emo_block) if p]
        return "\n\n".join(parts)

    agent_loop._wave5_orig_system_context = orig_sys_ctx
    agent_loop._system_context = _wrapped_system_context
    agent_loop._wave5_emotion_hooked = True


def register_wave5_routers(app: Any, runtime: Any) -> None:
    """Mount Wave 5 + Wave 5.3 + Wave 5.5 routers (`/api/perception/emotion`, `/api/phone/*`, `/api/sandbox/*`, `/api/gaming/*`, `/v1/game/*`)."""
    app.include_router(
        emotion_router(
            emotion_hub_provider=lambda: _rt_get(runtime, "emotion_hub"),
            privacy_provider=lambda: _rt_get(runtime, "privacy_state"),
        )
    )
    app.include_router(
        phone_router(
            service_provider=lambda: _rt_get(runtime, "phone_companion_service"),
        )
    )
    app.include_router(
        sandbox_router(
            deps_provider=lambda: runtime,
        )
    )
    app.include_router(
        gaming_router(
            deps_provider=lambda: runtime,
        )
    )


async def init_wave5_services(
    *,
    config: Any = None,
    active_db_path: str,
    privacy_state: Any = None,
    agent_loop: Any = None,
    mood_engine: Any = None,
    milestone_engine: Any = None,
    notification_router: Any = None,
    telegram_bridge: Any = None,
    watch_together_service: Any = None,
    perception_service: Any = None,
    break_reminder_engine: Any = None,
    voice_service: Any = None,
    vision_analyzer: Any = None,
    smarthome_service: Any = None,
    home_scenarios_engine: Any = None,
    weather_service: Any = None,
    existing_emotion_hub: Any = None,
    existing_phone_companion: Any = None,
    existing_sandbox_executor: Any = None,
    existing_coding_progression: Any = None,
    existing_sandbox_artifacts: Any = None,
    existing_gaming_services: Any = None,
    target_module: Any = None,
) -> Dict[str, Any]:
    if target_module is not None:
        existing_emotion_hub = existing_emotion_hub or getattr(target_module, "emotion_hub", None)
        existing_phone_companion = existing_phone_companion or getattr(target_module, "phone_companion_service", None)
        existing_sandbox_executor = existing_sandbox_executor or getattr(target_module, "sandbox_executor", None)
        existing_coding_progression = existing_coding_progression or getattr(target_module, "coding_progression", None)
        existing_sandbox_artifacts = existing_sandbox_artifacts or getattr(target_module, "sandbox_artifacts", None)
        existing_gaming_services = existing_gaming_services or getattr(target_module, "gaming_services", None)
        config = config or getattr(target_module, "config", None)
        privacy_state = privacy_state or getattr(target_module, "privacy_state", None)
        mood_engine = mood_engine or getattr(target_module, "mood_engine", None)
        milestone_engine = milestone_engine or getattr(target_module, "milestone_engine", None)
        notification_router = notification_router or getattr(target_module, "notification_router", None)
        telegram_bridge = telegram_bridge or getattr(target_module, "telegram_bridge", None)
        watch_together_service = watch_together_service or getattr(target_module, "watch_together_service", None)
        perception_service = perception_service or getattr(target_module, "perception_service", None)
        voice_service = voice_service or getattr(target_module, "voice_service", None)
        vision_analyzer = vision_analyzer or getattr(target_module, "vision_analyzer", None)
        smarthome_service = smarthome_service or getattr(target_module, "smarthome_service", None)
        home_scenarios_engine = home_scenarios_engine or getattr(target_module, "home_scenarios_engine", None)
        ps = getattr(target_module, "proactive_services", None)
        if break_reminder_engine is None and isinstance(ps, dict):
            break_reminder_engine = ps.get("breaks") or ps.get("break_reminders")
        lk = getattr(target_module, "lifekit_services", None)
        if weather_service is None and isinstance(lk, dict):
            weather_service = lk.get("weather")

    await _ensure_wave5_milestones(milestone_engine)

    created_hub = False
    emotion_hub = existing_emotion_hub
    if emotion_hub is None:
        emotion_hub = EmotionContextHub(
            db_path=str(active_db_path),
            privacy_state=privacy_state,
            mood_engine=mood_engine,
            milestone_engine=milestone_engine,
            notification_router=notification_router,
            telegram_bridge=telegram_bridge,
            watch_together_service=watch_together_service,
            perception_service=perception_service,
            break_reminder_engine=break_reminder_engine,
        )
        await emotion_hub.initialize()
        created_hub = True
    else:
        for attr, val in (
            ("privacy_state", privacy_state),
            ("mood_engine", mood_engine),
            ("milestone_engine", milestone_engine),
            ("notification_router", notification_router),
            ("telegram_bridge", telegram_bridge),
            ("watch_together_service", watch_together_service),
            ("perception_service", perception_service),
            ("break_reminder_engine", break_reminder_engine),
        ):
            if val is not None and getattr(emotion_hub, attr, None) is None:
                setattr(emotion_hub, attr, val)

    _attach_prompt_hook(agent_loop, emotion_hub)

    tool_reg = getattr(agent_loop, "tool_registry", None) if agent_loop is not None else None
    if tool_reg is not None and hasattr(tool_reg, "emotion_hub_provider"):
        tool_reg.emotion_hub_provider = lambda: (
            getattr(target_module, "emotion_hub", None) if target_module is not None else emotion_hub
        )

    def _live_or(attr: str, fallback: Any):
        if target_module is not None:
            return lambda: getattr(target_module, attr, None) or fallback
        return lambda: fallback

    def _live_weather():
        if target_module is not None:
            lk_map = getattr(target_module, "lifekit_services", None)
            if isinstance(lk_map, dict) and lk_map.get("weather") is not None:
                return lk_map.get("weather")
        return weather_service

    created_phone = False
    phone_companion = existing_phone_companion
    if phone_companion is None:
        data_dir = Path(str(active_db_path)).resolve().parent
        phone_companion = PhoneCompanionService(
            state_file=data_dir / "phone_devices.json",
            agent_provider=_live_or("agent_loop", agent_loop),
            voice_provider=_live_or("voice_service", voice_service),
            vision_provider=_live_or("vision_analyzer", vision_analyzer),
            smarthome_provider=_live_or("smarthome_service", smarthome_service),
            scenarios_provider=_live_or("home_scenarios_engine", home_scenarios_engine),
            watch_together_provider=_live_or("watch_together_service", watch_together_service),
            privacy_provider=_live_or("privacy_state", privacy_state),
            milestone_provider=_live_or("milestone_engine", milestone_engine),
            weather_provider=_live_weather,
            perception_provider=_live_or("perception_service", perception_service),
        )
        created_phone = True

    if target_module is not None:
        target_module.emotion_hub = emotion_hub
        target_module.phone_companion_service = phone_companion

    storage_mgr = _rt_get(target_module, "storage_manager") if target_module is not None else None
    sb_cfg = getattr(config, "sandbox", None) if config is not None else None
    sandbox_executor = existing_sandbox_executor
    created_sandbox_executor = False
    if sandbox_executor is None:
        lab_dir = (getattr(sb_cfg, "lab_dir", "") or None) if sb_cfg is not None else None
        host_lab = (getattr(sb_cfg, "host_monika_lab_path", "") or None) if sb_cfg is not None else None
        max_mb = float(getattr(sb_cfg, "max_lab_mb", 100) or 100) if sb_cfg is not None else 100.0
        ws = MonikaLabWorkspace(
            lab_root=lab_dir,
            storage_manager=storage_mgr,
            host_monika_lab_path=host_lab,
            max_mb=max_mb,
        )
        sandbox_executor = SandboxExecutor(config=config, workspace=ws)
        created_sandbox_executor = True

    coding_progression = existing_coding_progression
    created_progression = False
    if coding_progression is None:
        coding_progression = CodingProgression(db_path=str(active_db_path))
        await coding_progression.initialize()
        created_progression = True

    sandbox_artifacts = existing_sandbox_artifacts
    created_artifacts = False
    if sandbox_artifacts is None:
        ttl_sec = int(getattr(sb_cfg, "approval_ttl_seconds", 600) or 600) if sb_cfg is not None else 600
        sandbox_artifacts = ArtifactRegistry(db_path=str(active_db_path), default_ttl_seconds=ttl_sec)
        await sandbox_artifacts.initialize()
        created_artifacts = True

    if tool_reg is not None and hasattr(tool_reg, "sandbox_provider"):
        tool_reg.sandbox_provider = lambda: {
            "executor": sandbox_executor,
            "artifacts": sandbox_artifacts,
            "progression": coding_progression,
        }

    idle_loop_obj = _rt_get(target_module, "idle_loop") if target_module is not None else None
    if idle_loop_obj is not None:
        idle_loop_obj.coding_progression = coding_progression
        idle_loop_obj.sandbox_executor = sandbox_executor
        idle_loop_obj._sandbox_enabled_fn = lambda: bool(
            getattr(getattr(sandbox_executor, "cfg", None), "enabled", False)
            and getattr(getattr(sandbox_executor, "cfg", None), "idle_daily_practice_enabled", True)
        )

    gaming_services = existing_gaming_services
    created_gaming_services = False
    if gaming_services is None:
        data_dir = Path(str(active_db_path)).resolve().parent
        mem_store = _rt_get(target_module, "memory_store") if target_module is not None else None
        diary_dir = getattr(mem_store, "diary_dir", None) if mem_store is not None else None
        if not diary_dir and config is not None and hasattr(config, "memory"):
            diary_dir = config.memory.get_resolved_diary_dir()
        llm_cli = _rt_get(target_module, "llm_client") if target_module is not None else (getattr(agent_loop, "llm_client", None) if agent_loop is not None else None)
        prompt_audit_obj = _rt_get(target_module, "prompt_audit") if target_module is not None else None
        trace_store_obj = _rt_get(target_module, "trace_store") if target_module is not None else (getattr(agent_loop, "trace_store", None) if agent_loop is not None else None)

        adv_log = AdventureLogStore(
            db_path=str(active_db_path),
            diary_dir=diary_dir,
            milestone_engine=milestone_engine,
        )
        await adv_log.initialize()
        c_pool = CalloutPool(
            lexicon_path=data_dir / "gaming_callouts_learned.yaml",
            audio_cache_dir=data_dir / "gaming_callouts_audio",
            voice_service=voice_service,
        )
        pregen = EventPregenerator(
            callout_pool=c_pool,
            voice_service=voice_service,
            llm_client=llm_cli,
        )
        obs_mgr = ObserverModeManager(
            vision_analyzer=vision_analyzer,
            adventure_log=adv_log,
        )
        sess_mgr = GameSessionManager(
            callout_pool=c_pool,
            adventure_log=adv_log,
            observer_manager=obs_mgr,
            mood_engine=mood_engine,
            voice_service=voice_service,
            llm_client=llm_cli,
            settings_path=data_dir / "gaming_settings.json",
        )
        gw = GameOpenAIGateway(
            llm_client=llm_cli,
            memory_store=mem_store,
            session_manager=sess_mgr,
            voice_service=voice_service,
            prompt_audit=prompt_audit_obj,
            trace_store=trace_store_obj,
        )
        sim = MockGameSimulator(
            session_manager=sess_mgr,
            callout_pool=c_pool,
            observer_manager=obs_mgr,
        )
        gaming_services = {
            "adventure_log": adv_log,
            "callout_pool": c_pool,
            "event_pregenerator": pregen,
            "observer_manager": obs_mgr,
            "session_manager": sess_mgr,
            "openai_gateway": gw,
            "simulator": sim,
        }
        created_gaming_services = True

    if target_module is not None:
        target_module.sandbox_executor = sandbox_executor
        target_module.coding_progression = coding_progression
        target_module.sandbox_artifacts = sandbox_artifacts
        target_module.gaming_services = gaming_services

    return {
        "emotion_hub": emotion_hub,
        "created_emotion_hub": created_hub,
        "phone_companion_service": phone_companion,
        "created_phone_companion": created_phone,
        "sandbox_executor": sandbox_executor,
        "created_sandbox_executor": created_sandbox_executor,
        "coding_progression": coding_progression,
        "created_coding_progression": created_progression,
        "sandbox_artifacts": sandbox_artifacts,
        "created_sandbox_artifacts": created_artifacts,
        "gaming_services": gaming_services,
        "created_gaming_services": created_gaming_services,
    }


async def shutdown_wave5_services(
    *,
    wave5_state: Optional[Dict[str, Any]] = None,
    agent_loop: Any = None,
    target_module: Any = None,
) -> None:
    if agent_loop is not None:
        if hasattr(agent_loop, "emotion_hub"):
            agent_loop.emotion_hub = None
        tool_reg = getattr(agent_loop, "tool_registry", None)
        if tool_reg is not None and hasattr(tool_reg, "emotion_hub_provider"):
            tool_reg.emotion_hub_provider = None
        if tool_reg is not None and hasattr(tool_reg, "sandbox_provider"):
            tool_reg.sandbox_provider = None

    idle_loop_obj = getattr(target_module, "idle_loop", None) if target_module is not None else None
    if idle_loop_obj is not None:
        idle_loop_obj.coding_progression = None
        idle_loop_obj.sandbox_executor = None

    if isinstance(wave5_state, dict):
        hub = wave5_state.get("emotion_hub")
        if hub is not None and wave5_state.get("created_emotion_hub") and hasattr(hub, "close"):
            try:
                await hub.close()
            except Exception as exc:
                logger.warning("Failed to close emotion_hub cleanly: %s", exc)
        phone = wave5_state.get("phone_companion_service")
        if phone is not None and wave5_state.get("created_phone_companion") and hasattr(phone, "close"):
            try:
                await phone.close()
            except Exception as exc:
                logger.warning("Failed to close phone_companion_service cleanly: %s", exc)
        prog = wave5_state.get("coding_progression")
        if prog is not None and wave5_state.get("created_coding_progression") and hasattr(prog, "close"):
            try:
                await prog.close()
            except Exception as exc:
                logger.warning("Failed to close coding_progression cleanly: %s", exc)
        arts = wave5_state.get("sandbox_artifacts")
        if arts is not None and wave5_state.get("created_sandbox_artifacts") and hasattr(arts, "close"):
            try:
                await arts.close()
            except Exception as exc:
                logger.warning("Failed to close sandbox_artifacts cleanly: %s", exc)
        gs = wave5_state.get("gaming_services")
        if isinstance(gs, dict) and wave5_state.get("created_gaming_services"):
            adv = gs.get("adventure_log")
            if adv is not None and hasattr(adv, "close"):
                try:
                    await adv.close()
                except Exception as exc:
                    logger.warning("Failed to close gaming adventure_log cleanly: %s", exc)
        if target_module is not None:
            if wave5_state.get("created_emotion_hub"):
                target_module.emotion_hub = None
            if wave5_state.get("created_phone_companion"):
                target_module.phone_companion_service = None
            if wave5_state.get("created_sandbox_executor"):
                target_module.sandbox_executor = None
            if wave5_state.get("created_coding_progression"):
                target_module.coding_progression = None
            if wave5_state.get("created_sandbox_artifacts"):
                target_module.sandbox_artifacts = None
            if wave5_state.get("created_gaming_services"):
                target_module.gaming_services = None


__all__ = [
    "init_wave5_services",
    "register_wave5_routers",
    "shutdown_wave5_services",
]
