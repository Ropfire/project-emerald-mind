"""Modular Wave 4 MCP Ecosystem lifecycle and router registration (keeps backend/main.py <300 lines)."""
from __future__ import annotations

from collections.abc import Mapping
import logging
import os
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from backend.api.browser_routes import browser_router
from backend.api.ide_routes import ide_router
from backend.api.watch_together_routes import watch_together_router, watch_together_ws_router
from backend.mcp.lazy_discovery import LazyToolDiscovery
from backend.mcp.registry import MCPRegistry
from backend.mcp.router import mcp_router
from backend.mcp.security import MCPSecurityError
from backend.mcp.server import McpServer
from backend.perception.browser_service import BrowserContextService
from backend.perception.ide_service import IDEService
from backend.security.action_log import get_action_logger
from backend.storage.manager import StorageManager
from backend.voice_home.alice_dialog import AliceDialogManager
from backend.voice_home.router import voice_home_router
from backend.voice_home.scenarios import HomeScenariosEngine
from backend.voice_home.speaker_manager import SpeakerManager
from backend.watch_together.service import WatchTogetherService

logger = logging.getLogger("monika.runtime.wave4")

# Wave 1 ("Медиа и уют") services hosted by HomeLab MCP Suite
WAVE1_HOMELAB_SERVICES: Dict[str, Tuple[str, str, str, str]] = {
    "subwave": ("Домашнее радио SubWave", "subwave", "media", "Статус, поиск треков, очередь и Guest DJ SubWave"),
    "navidrome": ("Музыка Navidrome", "navidrome", "media", "Поиск треков, плейлисты и тексты LRCLIB"),
    "jellyfin": ("Кинозал Jellyfin", "jellyfin", "media", "Медиатека, недосмотренное и метаданные"),
    "jellyseerr": ("Каталог Jellyseerr", "jellyseerr", "media", "Поиск новинок и заявки на загрузку (без удаления)"),
    "bookorbit": ("Книжная полка BookOrbit", "bookorbit", "media", "Читаемые книги, вишлист и обсуждение без спойлеров"),
    "mealie": ("Кулинария Mealie", "mealie", "media", "Рецепты (RecipeProvider) и список покупок (без удаления)"),
}

# Wave 2 ("Продуктивность, сеть и хомлаб") media-tier services hosted by HomeLab MCP Suite
WAVE2_HOMELAB_SERVICES: Dict[str, Tuple[str, str, str, str]] = {
    "docker_ops": ("Контейнеры Docker (Portainer)", "docker_ops", "media", "Статус и логи контейнеров (без рестарта и удаления)"),
    "linkding": ("Закладки Linkding", "linkding", "media", "Поиск и сохранение закладок (без удаления)"),
    "network": ("Сеть AdGuard Home", "network", "media", "Статус, статистика и временная пауза AdGuard (HITL)"),
    "obsidian": ("Заметки Obsidian", "obsidian", "media", "Чтение, поиск и добавление заметок в хранилище Obsidian"),
    "planka": ("Доска задач Planka", "planka", "media", "Доски и карточки по allowlist (без удаления)"),
    "qbittorrent": ("Торренты qBittorrent", "qbittorrent", "media", "Статус загрузок и добавление торрентов (без удаления)"),
    "upsnap": ("Питание ПК (UpSnap WoL)", "upsnap", "media", "Список устройств и Wake-on-LAN (HITL)"),
}

SENSITIVE_HOMELAB_SERVICES: Dict[str, Tuple[str, str, str, str]] = {
    "zenmoney": ("Финансы ZenMoney", "zenmoney", "sensitive", "Read-only финансы (SENSITIVE_TOKEN, блок в Режиме гостей)"),
    "paperless": ("Документы Paperless-ngx", "paperless", "sensitive", "Read-only чеки и архив (SENSITIVE_TOKEN)"),
    "immich": ("Фотоархив Immich", "immich", "sensitive", "Read-only метаданные/даты (SENSITIVE_TOKEN)"),
    "nextcloud": ("Облако Nextcloud", "nextcloud", "sensitive", "CalDAV/WebDAV allowlist (SENSITIVE_TOKEN)"),
    "dawarich": ("Геоистория Dawarich", "dawarich", "sensitive", "Read-only поездки (SENSITIVE_TOKEN)"),
}


def _env_bool(name: str, default: Optional[bool] = None) -> Optional[bool]:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def resolve_mcp_enabled(config: Any = None) -> bool:
    env_flag = _env_bool("MONIKA_MCP_ENABLED")
    if env_flag is not None:
        return env_flag
    mcp_cfg = getattr(config, "mcp", None)
    if mcp_cfg is not None and hasattr(mcp_cfg, "enabled"):
        return bool(getattr(mcp_cfg, "enabled"))
    return bool(os.getenv("HOMELAB_MCP_URL", "").strip())


def register_default_homelab_servers(registry: MCPRegistry, *, config: Any = None) -> int:
    """Register configured HomeLab MCP Suite endpoints without blocking startup."""
    mcp_cfg = getattr(config, "mcp", None)
    base_url = (
        os.getenv("HOMELAB_MCP_URL", "").strip()
        or str(getattr(mcp_cfg, "homelab_url", "") or "").strip()
    ).rstrip("/")

    registered = 0
    all_defs = {**WAVE1_HOMELAB_SERVICES, **WAVE2_HOMELAB_SERVICES, **SENSITIVE_HOMELAB_SERVICES}
    for sid, (label, group, tier, desc) in all_defs.items():
        override_url = os.getenv(f"MONIKA_MCP_{sid.upper()}_URL", "").strip()
        if override_url:
            target_url = override_url
        elif base_url and (tier == "media" or _env_bool(f"MONIKA_MCP_{sid.upper()}_ENABLED", False)):
            target_url = f"{base_url}/mcp/{sid}"
        else:
            continue

        if registry.get_server(sid) is not None:
            continue
        try:
            registry.register_server(
                sid,
                target_url,
                name=label,
                token_tier=tier,
                enabled=True,
                group=group,
                description=desc,
                custom=False,
            )
            registered += 1
        except MCPSecurityError as exc:
            logger.warning("Skipped blocked MCP server '%s': %s", sid, exc)
        except Exception as exc:
            logger.warning("Failed to register MCP server '%s': %s", sid, exc)
    return registered


def _rt_get(runtime: Any, name: str) -> Any:
    if isinstance(runtime, Mapping):
        return runtime.get(name)
    getter = getattr(runtime, "get", None)
    if callable(getter):
        return getter(name)
    return getattr(runtime, name, None)


def register_wave4_routers(app: Any, runtime: Any) -> None:
    """Mount `/mcp/monika`, `/api/mcp/*`, `/api/watch/*`, `/api/voice-home/*`, `/api/voice/alice-webhook/*`, `/api/voice/speaker-clip/*`, and `/api/perception/ide` + `/api/ide/*` routes."""
    app.include_router(
        mcp_router(
            mcp_registry_provider=lambda: _rt_get(runtime, "mcp_registry"),
            mcp_discovery_provider=lambda: _rt_get(runtime, "mcp_discovery"),
            mcp_server_provider=lambda: _rt_get(runtime, "mcp_server"),
            hitl_provider=lambda: getattr(_rt_get(runtime, "mcp_registry"), "hitl", None),
        )
    )
    from backend.api.music_routes import room_music_router
    app.include_router(room_music_router())
    app.include_router(
        watch_together_router(
            service_provider=lambda: _rt_get(runtime, "watch_together_service"),
        )
    )
    app.include_router(
        watch_together_ws_router(
            service_provider=lambda: _rt_get(runtime, "watch_together_service"),
        )
    )
    app.include_router(
        voice_home_router(
            speaker_provider=lambda: _rt_get(runtime, "speaker_manager"),
            alice_provider=lambda: _rt_get(runtime, "alice_dialog_manager"),
            scenarios_provider=lambda: _rt_get(runtime, "home_scenarios_engine"),
        )
    )
    app.include_router(
        ide_router(
            ide_service_provider=lambda: _rt_get(runtime, "ide_service"),
            perception_provider=lambda: _rt_get(runtime, "perception_service"),
            milestone_provider=lambda: _rt_get(runtime, "milestone_engine"),
            agent_loop_provider=lambda: _rt_get(runtime, "agent_loop"),
            privacy_provider=lambda: _rt_get(runtime, "privacy_state"),
        )
    )
    app.include_router(
        browser_router(
            browser_service_provider=lambda: _rt_get(runtime, "browser_service"),
            perception_provider=lambda: _rt_get(runtime, "perception_service"),
            milestone_provider=lambda: _rt_get(runtime, "milestone_engine"),
            agent_loop_provider=lambda: _rt_get(runtime, "agent_loop"),
            privacy_provider=lambda: _rt_get(runtime, "privacy_state"),
            watch_together_provider=lambda: _rt_get(runtime, "watch_together_service"),
            telegram_provider=lambda: _rt_get(runtime, "telegram_bridge"),
        )
    )


async def init_wave4_services(
    *,
    config: Any = None,
    active_db_path: str,
    privacy_state: Any = None,
    agent_loop: Any = None,
    recipe_engine: Any = None,
    voice_service: Any = None,
    existing_mcp_registry: Any = None,
    existing_mcp_discovery: Any = None,
    existing_mcp_server: Any = None,
    existing_watch_together: Any = None,
    existing_speaker_manager: Any = None,
    existing_alice_dialog: Any = None,
    existing_home_scenarios: Any = None,
    existing_ide_service: Any = None,
    existing_browser_service: Any = None,
    memory_store: Any = None,
    llm_client: Any = None,
    storage_manager: Any = None,
    diary_dir: Any = None,
    telegram_bridge: Any = None,
    smarthome_service: Any = None,
    milestone_engine: Any = None,
    calendar_store: Any = None,
    weather_service: Any = None,
    reminders_store: Any = None,
    perception_service: Any = None,
    idle_loop: Any = None,
    notification_router: Any = None,
    target_module: Any = None,
) -> Dict[str, Any]:
    if target_module is not None:
        existing_mcp_registry = existing_mcp_registry or getattr(target_module, "mcp_registry", None)
        existing_mcp_discovery = existing_mcp_discovery or getattr(target_module, "mcp_discovery", None)
        existing_mcp_server = existing_mcp_server or getattr(target_module, "mcp_server", None)
        existing_watch_together = existing_watch_together or getattr(target_module, "watch_together_service", None)
        existing_speaker_manager = existing_speaker_manager or getattr(target_module, "speaker_manager", None)
        existing_alice_dialog = existing_alice_dialog or getattr(target_module, "alice_dialog_manager", None)
        existing_home_scenarios = existing_home_scenarios or getattr(target_module, "home_scenarios_engine", None)
        existing_ide_service = existing_ide_service or getattr(target_module, "ide_service", None)
        existing_browser_service = existing_browser_service or getattr(target_module, "browser_service", None)
        memory_store = memory_store or getattr(target_module, "memory_store", None)
        llm_client = llm_client or getattr(target_module, "llm_client", None)
        storage_manager = storage_manager or getattr(target_module, "storage_manager", None)
        telegram_bridge = telegram_bridge or getattr(target_module, "telegram_bridge", None)
        smarthome_service = smarthome_service or getattr(target_module, "smarthome_service", None)
        milestone_engine = milestone_engine or getattr(target_module, "milestone_engine", None)
        reminders_store = reminders_store or getattr(target_module, "reminders_store", None)
        perception_service = perception_service or getattr(target_module, "perception_service", None)
        idle_loop = idle_loop or getattr(target_module, "idle_loop", None)
        notification_router = notification_router or getattr(target_module, "notification_router", None)
        proactive_services = getattr(target_module, "proactive_services", None)
        if calendar_store is None and isinstance(proactive_services, dict):
            calendar_store = proactive_services.get("calendar")
        lifekit_services = getattr(target_module, "lifekit_services", None)
        if weather_service is None and isinstance(lifekit_services, dict):
            weather_service = lifekit_services.get("weather")
        if diary_dir is None and memory_store is not None:
            diary_dir = getattr(memory_store, "diary_dir", None)

    enabled = resolve_mcp_enabled(config)
    allow_loopback = bool(_env_bool("MONIKA_MCP_ALLOW_LOOPBACK", False))
    state_file = Path(str(active_db_path)).resolve().parent / "mcp_permissions.json"

    created_registry = False
    mcp_registry = existing_mcp_registry
    if mcp_registry is None:
        mcp_registry = MCPRegistry(
            enabled=enabled,
            privacy_state=privacy_state,
            state_file=state_file,
            allow_loopback_servers=allow_loopback,
        )
        register_default_homelab_servers(mcp_registry, config=config)
        created_registry = True
    elif privacy_state is not None and getattr(mcp_registry, "privacy_state", None) is None:
        mcp_registry.privacy_state = privacy_state

    tool_reg = getattr(agent_loop, "tool_registry", None) if agent_loop is not None else None

    created_discovery = False
    mcp_discovery = existing_mcp_discovery
    if mcp_discovery is None:
        mcp_discovery = LazyToolDiscovery(mcp_registry=mcp_registry, tool_registry=tool_reg)
        created_discovery = True

    created_server = False
    mcp_server = existing_mcp_server
    if mcp_server is None:
        mcp_server = McpServer(
            registry=tool_reg,
            recipe_provider=lambda: recipe_engine,
            voice_provider=lambda: voice_service,
            mcp_registry_provider=lambda: mcp_registry,
            action_logger_provider=get_action_logger,
        )
        created_server = True

    if agent_loop is not None:
        agent_loop.mcp_registry = mcp_registry
        agent_loop.mcp_discovery = mcp_discovery
        if llm_client is None:
            llm_client = getattr(agent_loop, "llm_client", None)
    if tool_reg is not None:
        tool_reg.mcp_registry = mcp_registry
        if privacy_state is not None:
            tool_reg.privacy_state = privacy_state

    created_watch_together = False
    watch_together_service = existing_watch_together
    if watch_together_service is None:
        if storage_manager is None:
            storage_manager = StorageManager.from_config(config=config)
        if diary_dir is None:
            diary_dir = getattr(storage_manager, "diary_dir", None)
        watch_together_service = WatchTogetherService(
            db_path=str(active_db_path),
            diary_dir=diary_dir,
            storage_manager=storage_manager,
            memory_store=memory_store,
            llm_client=llm_client,
            voice_service=voice_service,
            privacy_state=privacy_state,
        )
        await watch_together_service.initialize()
        created_watch_together = True

    if agent_loop is not None:
        agent_loop.watch_together_service = watch_together_service
    if telegram_bridge is not None:
        telegram_bridge.watch_together_service = watch_together_service

    data_dir = Path(str(active_db_path)).resolve().parent
    vh_cfg = getattr(config, "voice_home", None)

    created_speaker_manager = False
    speaker_manager = existing_speaker_manager
    if speaker_manager is None:
        speaker_manager = SpeakerManager(
            enabled=bool(getattr(vh_cfg, "enabled", True)) if vh_cfg is not None else True,
            smarthome_service=smarthome_service,
            voice_service=voice_service,
            privacy_state=privacy_state,
            watch_together_service=watch_together_service,
            telegram_bridge=telegram_bridge,
            notification_router=notification_router,
            perception_provider=(lambda: perception_service) if perception_service is not None else None,
            milestone_engine=milestone_engine,
            state_file=data_dir / "voice_home_state.json",
        )
        created_speaker_manager = True

    created_home_scenarios = False
    home_scenarios_engine = existing_home_scenarios
    if home_scenarios_engine is None:
        home_scenarios_engine = HomeScenariosEngine(
            speaker_manager=speaker_manager,
            calendar_store=calendar_store,
            privacy_state=privacy_state,
            smarthome_service=smarthome_service,
            telegram_bridge=telegram_bridge,
            reminder_store=reminders_store,
            weather_service=weather_service,
            mcp_registry=mcp_registry,
            state_file=data_dir / "voice_home_scenarios.json",
        )
        created_home_scenarios = True

    created_alice_dialog = False
    alice_dialog_manager = existing_alice_dialog
    if alice_dialog_manager is None:
        alice_dialog_manager = AliceDialogManager(
            speaker_manager=speaker_manager,
            scenarios_engine=home_scenarios_engine,
            agent_loop=agent_loop,
            memory_store=memory_store,
            privacy_state=privacy_state,
        )
        created_alice_dialog = True

    if agent_loop is not None:
        agent_loop.speaker_manager = speaker_manager
        agent_loop.alice_dialog_manager = alice_dialog_manager
        agent_loop.home_scenarios_engine = home_scenarios_engine
    if telegram_bridge is not None:
        telegram_bridge.speaker_manager = speaker_manager
        telegram_bridge.alice_dialog_manager = alice_dialog_manager
        telegram_bridge.home_scenarios_engine = home_scenarios_engine

    created_ide_service = False
    ide_service = existing_ide_service
    if ide_service is None:
        ide_service = IDEService(db_path=str(active_db_path), memory_store=memory_store)
        await ide_service.initialize()
        created_ide_service = True

    if perception_service is not None:
        perception_service.ide_service = ide_service
    if idle_loop is not None:
        idle_loop.ide_service = ide_service
    if agent_loop is not None:
        agent_loop.ide_service = ide_service

    created_browser_service = False
    browser_service = existing_browser_service
    if browser_service is None:
        lk = getattr(target_module, "lifekit_services", None) if target_module is not None else None
        ps = getattr(target_module, "proactive_services", None) if target_module is not None else None
        kitchen_st = lk.get("kitchen") if isinstance(lk, dict) else None
        shopping_st = lk.get("shopping") if isinstance(lk, dict) else None
        feed_pol = ps.get("feed_poller") if isinstance(ps, dict) else None
        browser_service = BrowserContextService(
            db_path=str(active_db_path),
            diary_dir=diary_dir,
            memory_store=memory_store,
            privacy_state=privacy_state,
            watch_together_service=watch_together_service,
            kitchen_store=kitchen_st,
            shopping_store=shopping_st,
            feed_poller=feed_pol,
        )
        await browser_service.initialize()
        created_browser_service = True

    if perception_service is not None:
        perception_service.browser_service = browser_service
    if agent_loop is not None:
        agent_loop.browser_service = browser_service
    if watch_together_service is not None:
        watch_together_service.browser_service = browser_service
    if target_module is not None:
        ps = getattr(target_module, "proactive_services", None)
        if isinstance(ps, dict):
            nf = ps.get("news_filter")
            if nf is not None:
                nf.browser_service = browser_service
            fp = ps.get("feed_poller") or ps.get("feeds")
            if fp is not None and getattr(fp, "news_filter", None) is not None:
                fp.news_filter.browser_service = browser_service
            inv = ps.get("invites")
            if inv is not None:
                inv.mcp_registry = mcp_registry
                shared_store = getattr(watch_together_service, "shared_store", None)
                if shared_store is not None:
                    inv.shared_experiences_store = shared_store

    state = {
        "mcp_registry": mcp_registry,
        "mcp_discovery": mcp_discovery,
        "mcp_server": mcp_server,
        "watch_together_service": watch_together_service,
        "speaker_manager": speaker_manager,
        "alice_dialog_manager": alice_dialog_manager,
        "home_scenarios_engine": home_scenarios_engine,
        "ide_service": ide_service,
        "browser_service": browser_service,
        "created_mcp_registry": created_registry,
        "created_mcp_discovery": created_discovery,
        "created_mcp_server": created_server,
        "created_watch_together": created_watch_together,
        "created_speaker_manager": created_speaker_manager,
        "created_alice_dialog": created_alice_dialog,
        "created_home_scenarios": created_home_scenarios,
        "created_ide_service": created_ide_service,
        "created_browser_service": created_browser_service,
    }
    if target_module is not None:
        for k in (
            "mcp_registry",
            "mcp_discovery",
            "mcp_server",
            "watch_together_service",
            "speaker_manager",
            "alice_dialog_manager",
            "home_scenarios_engine",
            "ide_service",
            "browser_service",
        ):
            setattr(target_module, k, state[k])
    return state


async def shutdown_wave4_services(
    *,
    wave4_state: Optional[Dict[str, Any]] = None,
    agent_loop: Any = None,
    telegram_bridge: Any = None,
    perception_service: Any = None,
    target_module: Any = None,
) -> None:
    if agent_loop is not None:
        agent_loop.mcp_registry = None
        agent_loop.mcp_discovery = None
        tool_reg = getattr(agent_loop, "tool_registry", None)
        if tool_reg is not None and hasattr(tool_reg, "mcp_registry"):
            tool_reg.mcp_registry = None
        for attr in ("watch_together_service", "speaker_manager", "alice_dialog_manager", "home_scenarios_engine", "ide_service", "browser_service"):
            if hasattr(agent_loop, attr):
                setattr(agent_loop, attr, None)
    perc = perception_service or (getattr(target_module, "perception_service", None) if target_module is not None else None)
    if perc is not None:
        for attr in ("ide_service", "browser_service"):
            if hasattr(perc, attr):
                setattr(perc, attr, None)
    tb = telegram_bridge or (getattr(target_module, "telegram_bridge", None) if target_module is not None else None)
    if tb is not None:
        for attr in ("watch_together_service", "speaker_manager", "alice_dialog_manager", "home_scenarios_engine"):
            if hasattr(tb, attr):
                setattr(tb, attr, None)
    if isinstance(wave4_state, dict):
        wt = wave4_state.get("watch_together_service")
        if wt is not None and wave4_state.get("created_watch_together"):
            try:
                await wt.close()
            except Exception as exc:
                logger.warning("Failed to close watch_together_service cleanly: %s", exc)
        ide_svc = wave4_state.get("ide_service")
        if ide_svc is not None and wave4_state.get("created_ide_service"):
            try:
                await ide_svc.close()
            except Exception as exc:
                logger.warning("Failed to close ide_service cleanly: %s", exc)
        br_svc = wave4_state.get("browser_service")
        if br_svc is not None and wave4_state.get("created_browser_service"):
            try:
                await br_svc.close()
            except Exception as exc:
                logger.warning("Failed to close browser_service cleanly: %s", exc)
        for key, flag in (("speaker_manager", "created_speaker_manager"), ("home_scenarios_engine", "created_home_scenarios")):
            svc = wave4_state.get(key)
            if svc is not None and wave4_state.get(flag) and hasattr(svc, "shutdown"):
                try:
                    await svc.shutdown()
                except Exception as exc:
                    logger.warning("Failed to shutdown %s cleanly: %s", key, exc)
        if target_module is not None:
            for key, flag in (
                ("mcp_registry", "created_mcp_registry"),
                ("mcp_discovery", "created_mcp_discovery"),
                ("mcp_server", "created_mcp_server"),
                ("watch_together_service", "created_watch_together"),
                ("speaker_manager", "created_speaker_manager"),
                ("alice_dialog_manager", "created_alice_dialog"),
                ("home_scenarios_engine", "created_home_scenarios"),
                ("ide_service", "created_ide_service"),
                ("browser_service", "created_browser_service"),
            ):
                if wave4_state.get(flag):
                    setattr(target_module, key, None)


__all__ = [
    "SENSITIVE_HOMELAB_SERVICES",
    "WAVE1_HOMELAB_SERVICES",
    "WAVE2_HOMELAB_SERVICES",
    "init_wave4_services",
    "register_default_homelab_servers",
    "register_wave4_routers",
    "resolve_mcp_enabled",
    "shutdown_wave4_services",
]
