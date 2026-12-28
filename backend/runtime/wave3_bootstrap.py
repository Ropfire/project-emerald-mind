"""Modular Wave 3 UX & Storage service lifecycle and router registration."""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Optional

from backend.agent.affect.inner_thoughts import InnerThoughtsEngine
from backend.agent.pipeline.condenser import Condenser
from backend.api.intake_routes import intake_router
from backend.api.storage_routes import storage_router
from backend.api.ux_routes import ux_router
from backend.memory.embedding_service import (
    EmbeddingGemma2Client,
    EmbeddingService,
    EmbeddingStore,
    GeminiEmbedding2Client,
)
from backend.memory.graphiti_service import CLIProxyGraphitiAdapter, GraphitiService
from backend.memory.ppr_retriever import HybridMemoryRetriever, PPRRetriever
from backend.observability.bg_quotas import BackgroundQuotaManager
from backend.profile.dossier_store import DossierStore
from backend.security.guard import ALLOWED_ACTIONS
from backend.storage.download_safety import DownloadSafetyGuard
from backend.storage.manager import StorageManager
from backend.ux.file_drop import FileDropService, MAX_DROP_RAM_BYTES
from backend.ux.greetings import GreetingService, UxSettingsStore
from backend.ux.memes import MemeService
from backend.ux.quick_replies import QuickRepliesService

logger = logging.getLogger("monika.runtime.wave3")

_SEND_MEME_SPEC: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "send_meme",
        "description": (
            "Подобрать или сгенерировать мем/гифку и отправить его игроку "
            "(если диалог в комнате MAS - мем уйдёт в Telegram и Dashboard без показа поверх сцены MAS)"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Тема, ситуация или эмоция для мема"},
                "mode": {"type": "string", "enum": ["auto", "local", "web", "caption"]},
                "top_text": {"type": "string", "description": "Верхняя подпись (для mode='caption')"},
                "bottom_text": {"type": "string", "description": "Нижняя подпись (для mode='caption')"},
                "channel": {"type": "string", "enum": ["spaceroom", "telegram", "dashboard", "android"]},
            },
            "required": ["query"],
        },
    },
}


def _build_embedding_client(e_cfg: Any) -> Optional[Any]:
    """Build local or cloud embedding client from config.embedding (None when disabled/unconfigured)."""
    if e_cfg is None or not bool(getattr(e_cfg, "enabled", False)):
        return None
    provider = str(getattr(e_cfg, "provider", "disabled") or "disabled").strip().lower()
    if provider == "disabled":
        return None
    dimensions = int(getattr(e_cfg, "dimensions", 768) or 768)
    timeout_sec = float(getattr(e_cfg, "timeout_seconds", 15.0) or 15.0)
    if provider == "local":
        local_url = str(getattr(e_cfg, "local_url", "http://127.0.0.1:8090/v1/embeddings") or "").strip()
        if not local_url:
            return None
        model_name = str(getattr(e_cfg, "model_name", "google/embeddinggemma-2") or "google/embeddinggemma-2")
        space_id = (
            e_cfg.resolve_space_id("local")
            if hasattr(e_cfg, "resolve_space_id")
            else f"embeddinggemma-2:{dimensions}"
        )
        return EmbeddingGemma2Client(
            base_url=local_url,
            model=model_name,
            dimensions=dimensions,
            timeout_sec=timeout_sec,
            space_id=space_id,
        )
    if provider == "cloud":
        api_key = str(getattr(e_cfg, "cloud_api_key", "") or "").strip()
        if not api_key:
            return None
        cloud_model = str(getattr(e_cfg, "cloud_model", "gemini-embedding-2") or "gemini-embedding-2")
        space_id = (
            e_cfg.resolve_space_id("cloud")
            if hasattr(e_cfg, "resolve_space_id")
            else f"gemini-embedding-2:{dimensions}"
        )
        return GeminiEmbedding2Client(
            api_key=api_key,
            model=cloud_model,
            dimensions=dimensions,
            timeout_sec=timeout_sec,
            space_id=space_id,
        )
    return None


def attach_send_meme_tool(
    tool_registry: Any,
    meme_provider: Callable[[], Optional[MemeService]],
    telegram_provider: Optional[Callable[[], Any]] = None,
) -> None:
    """Attach `send_meme` providers to ToolRouter or legacy registry idempotently."""
    if tool_registry is None:
        return
    for prof_set in ALLOWED_ACTIONS.values():
        prof_set.add("send_meme")

    if hasattr(tool_registry, "export_frozen_schemas") and hasattr(tool_registry, "deps"):
        tool_registry.meme_provider = meme_provider
        tool_registry.telegram_provider = telegram_provider
        tool_registry._wave3_meme_attached = True
        return

    if getattr(tool_registry, "_wave3_meme_attached", False):
        tool_registry._wave3_meme_provider = meme_provider
        tool_registry._wave3_telegram_provider = telegram_provider
        return

    tool_registry._wave3_meme_provider = meme_provider
    tool_registry._wave3_telegram_provider = telegram_provider

    orig_specs = tool_registry.specs
    orig_execute = tool_registry.execute

    def _wrapped_specs(allowed_names: Optional[Iterable[str]] = None):
        base = list(orig_specs(allowed_names=allowed_names))
        if allowed_names is None or "send_meme" in set(allowed_names):
            if not any((s.get("function") or {}).get("name") == "send_meme" for s in base):
                base.append(_SEND_MEME_SPEC)
        return base

    async def _wrapped_execute(name: str, args: Optional[Dict[str, Any]] = None, **kwargs: Any):
        if name == "send_meme":
            args = args or {}
            if not tool_registry.guard.check("send_meme", args):
                raise RuntimeError("Действие запрещено профилем безопасности: send_meme")
            ms = tool_registry._wave3_meme_provider() if callable(tool_registry._wave3_meme_provider) else None
            if ms is None:
                return {"ok": False, "error": "MemeService недоступен"}
            tg = tool_registry._wave3_telegram_provider() if callable(tool_registry._wave3_telegram_provider) else None
            return await ms.deliver_meme(
                query=str(args.get("query") or "fun"),
                mode=str(args.get("mode") or "auto"),
                top_text=str(args.get("top_text") or ""),
                bottom_text=str(args.get("bottom_text") or ""),
                channel=str(args.get("channel") or kwargs.get("channel") or "spaceroom"),
                telegram_bridge=tg,
            )
        return await orig_execute(name, args, **kwargs)

    tool_registry.specs = _wrapped_specs
    tool_registry.execute = _wrapped_execute
    tool_registry._wave3_meme_attached = True


def register_wave3_routers(app: Any, runtime: Any) -> None:
    """Mount Track 1 (`storage_router`), Track 2 (`ux_router`), and Track 3 (`intake_router`)."""
    app.include_router(storage_router(lambda: runtime.get("storage_manager")))
    app.include_router(
        ux_router(
            greeting_service_provider=lambda: runtime.get("greeting_service"),
            quick_replies_provider=lambda: runtime.get("quick_replies_service"),
            settings_provider=lambda: runtime.get("ux_settings_store"),
        )
    )
    app.include_router(
        intake_router(
            file_drop_provider=lambda: runtime.get("file_drop_service"),
            meme_provider=lambda: runtime.get("meme_service"),
            agent_loop_provider=lambda: runtime.agent_loop,
            telegram_provider=lambda: runtime.telegram_bridge,
        )
    )


async def init_wave3_services(
    *,
    config: Any = None,
    active_db_path: str,
    active_diary_dir: Any = None,
    memory_store: Any = None,
    llm_client: Any = None,
    agent_loop: Any = None,
    mood_engine: Any = None,
    privacy_state: Any = None,
    profile_store: Any = None,
    mas_session_store: Any = None,
    idle_loop: Any = None,
    telegram_bridge: Any = None,
    vision_analyzer: Any = None,
    voice_service: Any = None,
    lifekit_services: Any = None,
    proactive_services: Any = None,
    existing_storage_manager: Any = None,
    existing_safety_guard: Any = None,
    existing_ux_settings: Any = None,
    existing_greeting_service: Any = None,
    existing_quick_replies: Any = None,
    existing_meme_service: Any = None,
    existing_file_drop_service: Any = None,
    existing_bg_quota_manager: Any = None,
    existing_dossier_store: Any = None,
    existing_inner_thoughts: Any = None,
    existing_condenser: Any = None,
    existing_graphiti_service: Any = None,
    existing_embedding_store: Any = None,
    existing_embedding_service: Any = None,
    existing_hybrid_retriever: Any = None,
    start_precache: bool = True,
    target_module: Any = None,
) -> Dict[str, Any]:
    if target_module is not None:
        existing_storage_manager = existing_storage_manager or getattr(target_module, "storage_manager", None)
        existing_safety_guard = existing_safety_guard or getattr(target_module, "download_safety_guard", None)
        existing_ux_settings = existing_ux_settings or getattr(target_module, "ux_settings_store", None)
        existing_greeting_service = existing_greeting_service or getattr(target_module, "greeting_service", None)
        existing_quick_replies = existing_quick_replies or getattr(target_module, "quick_replies_service", None)
        existing_meme_service = existing_meme_service or getattr(target_module, "meme_service", None)
        existing_file_drop_service = existing_file_drop_service or getattr(target_module, "file_drop_service", None)
        existing_bg_quota_manager = existing_bg_quota_manager or getattr(target_module, "bg_quota_manager", None)
        existing_dossier_store = existing_dossier_store or getattr(target_module, "dossier_store", None)
        existing_inner_thoughts = existing_inner_thoughts or getattr(target_module, "inner_thoughts_engine", None)
        existing_condenser = existing_condenser or getattr(target_module, "condenser", None)
        existing_graphiti_service = existing_graphiti_service or getattr(target_module, "graphiti_service", None)
        existing_embedding_store = existing_embedding_store or getattr(target_module, "embedding_store", None)
        existing_embedding_service = existing_embedding_service or getattr(target_module, "embedding_service", None)
        existing_hybrid_retriever = existing_hybrid_retriever or getattr(target_module, "hybrid_retriever", None)
    storage_manager = existing_storage_manager or StorageManager.from_config(config=config)
    safety_guard = existing_safety_guard or DownloadSafetyGuard()
    ux_settings_store = existing_ux_settings or UxSettingsStore(
        storage_manager.get_state_file("ux_settings.json")
    )

    weather_svc = lifekit_services.get("weather") if isinstance(lifekit_services, dict) else None
    calendar_svc = proactive_services.get("calendar") if isinstance(proactive_services, dict) else None

    created_greeting = False
    greeting_service = existing_greeting_service
    if greeting_service is None:
        greeting_service = GreetingService(
            db_path=str(active_db_path),
            llm_client=llm_client,
            memory_store=memory_store,
            mood_engine=mood_engine,
            idle_loop=idle_loop,
            mas_session_store=mas_session_store,
            weather_provider=(lambda: weather_svc) if weather_svc is not None else None,
            calendar_provider=(lambda: calendar_svc) if calendar_svc is not None else None,
            telegram_provider=lambda: telegram_bridge,
            settings_store=ux_settings_store,
            diary_dir=active_diary_dir,
        )
        await greeting_service.initialize()
        if start_precache:
            await greeting_service.start_precache_loop()
        created_greeting = True

    quick_replies_service = existing_quick_replies
    if quick_replies_service is None:
        quick_replies_service = QuickRepliesService(
            llm_client=llm_client,
            memory_store=memory_store,
            mood_engine=mood_engine,
            settings_store=ux_settings_store,
        )

    created_memes = False
    meme_service = existing_meme_service
    if meme_service is None:
        meme_service = MemeService(
            db_path=str(active_db_path),
            storage_manager=storage_manager,
            safety_guard=safety_guard,
            mood_engine=mood_engine,
            privacy_state=privacy_state,
            profile_store=profile_store,
            settings_store=ux_settings_store,
            vision_analyzer=vision_analyzer,
            llm_client=llm_client,
        )
        await meme_service.initialize()
        created_memes = True

    created_file_drop = False
    file_drop_service = existing_file_drop_service
    if file_drop_service is None:
        file_drop_service = FileDropService(
            db_path=str(active_db_path),
            storage_manager=storage_manager,
            safety_guard=DownloadSafetyGuard(max_bytes=MAX_DROP_RAM_BYTES),
            memory_store=memory_store,
            vision_analyzer=vision_analyzer,
            voice_service=voice_service,
        )
        await file_drop_service.initialize()
        created_file_drop = True

    try:
        await asyncio.to_thread(storage_manager.enforce_cache_quota)
    except Exception as exc:
        logger.debug("Initial cache quota enforcement skipped: %s", exc)

    # Wave 3 Core Rewrite services: 5M split quotas, 15-block Dossier, Inner Thoughts, Condenser, Graphiti+Embeddings+PPR
    db_path_obj = Path(str(active_db_path)).resolve()
    bq_cfg = getattr(config, "background_quotas", None)
    bg_quota_manager = existing_bg_quota_manager
    if bg_quota_manager is None:
        default_mem_db = (
            config.memory.get_resolved_db_path().resolve()
            if (config is not None and hasattr(getattr(config, "memory", None), "get_resolved_db_path"))
            else None
        )
        if bq_cfg is not None and default_mem_db is not None and db_path_obj == default_mem_db:
            quota_state_path = bq_cfg.get_resolved_state_file()
        else:
            quota_state_path = db_path_obj.parent / "bg_quotas_state.json"
        bg_quota_manager = BackgroundQuotaManager(
            daily_total=int(getattr(bq_cfg, "daily_total_tokens", 5_000_000) or 5_000_000),
            bucket_shares=dict(getattr(bq_cfg, "bucket_shares", None) or {}) or None,
            state_path=quota_state_path,
            min_night_dream_reserve=int(getattr(bq_cfg, "min_night_dream_reserve_tokens", 250_000) or 250_000),
            reset_hour_local=int(getattr(bq_cfg, "reset_hour_local", 4) if bq_cfg is not None else 4),
        )

    created_dossier = False
    dossier_store = existing_dossier_store
    if dossier_store is None:
        dossier_store = DossierStore(
            db_path=str(active_db_path),
            diary_dir=active_diary_dir or (db_path_obj.parent / "memory_diary"),
        )
        await dossier_store.initialize()
        created_dossier = True

    created_inner_thoughts = False
    inner_thoughts_engine = existing_inner_thoughts
    if inner_thoughts_engine is None:
        inner_thoughts_engine = InnerThoughtsEngine(
            db_path=str(active_db_path),
            quota_manager=bg_quota_manager,
        )
        await inner_thoughts_engine.initialize()
        created_inner_thoughts = True

    condenser = existing_condenser
    if condenser is None:
        condenser = Condenser(
            llm_client=llm_client,
            quota_manager=bg_quota_manager,
        )

    g_cfg = getattr(config, "graphiti", None)
    created_graphiti = False
    graphiti_service = existing_graphiti_service
    if graphiti_service is None:
        cliproxy_cfg = getattr(getattr(config, "llm", None), "cliproxy", None)
        adapter_kwargs: Dict[str, Any] = {
            "model": str(getattr(g_cfg, "llm_model", "deepseek-v4.1-flash") or "deepseek-v4.1-flash"),
        }
        cliproxy_base_url = str(getattr(cliproxy_cfg, "base_url", "") or "").strip()
        cliproxy_api_key = str(getattr(cliproxy_cfg, "api_key", "") or "").strip()
        if cliproxy_base_url:
            adapter_kwargs["base_url"] = cliproxy_base_url
        if cliproxy_api_key:
            adapter_kwargs["api_key"] = cliproxy_api_key
        default_mem_db = (
            config.memory.get_resolved_db_path().resolve()
            if (config is not None and hasattr(getattr(config, "memory", None), "get_resolved_db_path"))
            else None
        )
        if g_cfg is not None and default_mem_db is not None and db_path_obj == default_mem_db:
            retry_queue_path = g_cfg.get_resolved_retry_queue_path()
        else:
            retry_queue_path = db_path_obj.parent / "graphiti_retry_queue.jsonl"
        graphiti_service = GraphitiService(
            db_path=str(active_db_path),
            falkordb_host=str(getattr(g_cfg, "host", "127.0.0.1") or "127.0.0.1"),
            falkordb_port=int(getattr(g_cfg, "port", 6379) or 6379),
            falkordb_graph=str(getattr(g_cfg, "database", "emerald_mind") or "emerald_mind"),
            falkordb_password=(str(getattr(g_cfg, "password", "") or "") or None),
            enable_remote=bool(getattr(g_cfg, "enabled", False)),
            llm_adapter=CLIProxyGraphitiAdapter(**adapter_kwargs),
            quota_manager=bg_quota_manager,
            group_id=str(getattr(g_cfg, "group_id", "monika_main") or "monika_main"),
            query_timeout_ms=float(getattr(g_cfg, "query_timeout_ms", 200) or 200),
            retry_queue_path=retry_queue_path,
        )
        await graphiti_service.initialize()
        created_graphiti = True

    e_cfg = getattr(config, "embedding", None)
    active_space_id = (
        e_cfg.resolve_space_id()
        if (e_cfg is not None and hasattr(e_cfg, "resolve_space_id"))
        else "embeddinggemma-2:768"
    )
    created_embedding_store = False
    embedding_store = existing_embedding_store
    if embedding_store is None:
        embedding_store = EmbeddingStore(
            db_path=str(active_db_path),
            active_space_id=active_space_id,
        )
        await embedding_store.initialize()
        created_embedding_store = True

    embedding_service = existing_embedding_service
    if embedding_service is None:
        embedding_client = _build_embedding_client(e_cfg)
        embedding_service = EmbeddingService(embedding_store, client=embedding_client)

    hybrid_retriever = existing_hybrid_retriever
    if hybrid_retriever is None:
        hybrid_retriever = HybridMemoryRetriever(
            db_path=str(active_db_path),
            graphiti_service=graphiti_service,
            embedding_service=embedding_service,
            embedding_store=embedding_store,
            ppr_retriever=PPRRetriever(),
        )

    if agent_loop is not None:
        agent_loop.meme_service = meme_service
        agent_loop.file_drop_service = file_drop_service
        agent_loop.quota_manager = bg_quota_manager
        agent_loop.dossier_store = dossier_store
        agent_loop.inner_thoughts = inner_thoughts_engine
        agent_loop.condenser = condenser
        agent_loop.graphiti_service = graphiti_service
        agent_loop.embedding_service = embedding_service
        agent_loop.hybrid_retriever = hybrid_retriever
        attach_send_meme_tool(
            getattr(agent_loop, "tool_registry", None),
            meme_provider=lambda: meme_service,
            telegram_provider=lambda: telegram_bridge,
        )

    if telegram_bridge is not None:
        telegram_bridge.greeting_service = greeting_service
        telegram_bridge.quick_replies_service = quick_replies_service
        telegram_bridge.meme_service = meme_service
        telegram_bridge.file_drop_service = file_drop_service
        telegram_bridge.ux_settings_store = ux_settings_store

    if idle_loop is not None:
        idle_loop.greeting_service = greeting_service
        idle_loop.file_drop_service = file_drop_service
        idle_loop.quota_manager = bg_quota_manager
        idle_loop.inner_thoughts = inner_thoughts_engine

    state = {
        "storage_manager": storage_manager,
        "download_safety_guard": safety_guard,
        "ux_settings_store": ux_settings_store,
        "greeting_service": greeting_service,
        "quick_replies_service": quick_replies_service,
        "meme_service": meme_service,
        "file_drop_service": file_drop_service,
        "bg_quota_manager": bg_quota_manager,
        "dossier_store": dossier_store,
        "inner_thoughts_engine": inner_thoughts_engine,
        "condenser": condenser,
        "graphiti_service": graphiti_service,
        "embedding_store": embedding_store,
        "embedding_service": embedding_service,
        "hybrid_retriever": hybrid_retriever,
        "created_greeting": created_greeting,
        "created_memes": created_memes,
        "created_file_drop": created_file_drop,
        "created_dossier": created_dossier,
        "created_inner_thoughts": created_inner_thoughts,
        "created_graphiti": created_graphiti,
        "created_embedding_store": created_embedding_store,
    }
    if target_module is not None:
        for k in (
            "storage_manager",
            "download_safety_guard",
            "ux_settings_store",
            "greeting_service",
            "quick_replies_service",
            "meme_service",
            "file_drop_service",
            "bg_quota_manager",
            "dossier_store",
            "inner_thoughts_engine",
            "condenser",
            "graphiti_service",
            "embedding_store",
            "embedding_service",
            "hybrid_retriever",
        ):
            setattr(target_module, k, state[k])
    return state


async def shutdown_wave3_services(
    *,
    greeting_service: Any = None,
    created_greeting: bool = False,
    meme_service: Any = None,
    created_memes: bool = False,
    file_drop_service: Any = None,
    created_file_drop: bool = False,
    wave3_state: Optional[Dict[str, Any]] = None,
    target_module: Any = None,
) -> None:
    dossier_store = None
    created_dossier = False
    inner_thoughts_engine = None
    created_inner_thoughts = False
    graphiti_service = None
    created_graphiti = False
    embedding_store = None
    created_embedding_store = False
    if isinstance(wave3_state, dict):
        greeting_service = greeting_service or wave3_state.get("greeting_service")
        created_greeting = created_greeting or bool(wave3_state.get("created_greeting"))
        meme_service = meme_service or wave3_state.get("meme_service")
        created_memes = created_memes or bool(wave3_state.get("created_memes"))
        file_drop_service = file_drop_service or wave3_state.get("file_drop_service")
        created_file_drop = created_file_drop or bool(wave3_state.get("created_file_drop"))
        dossier_store = wave3_state.get("dossier_store")
        created_dossier = bool(wave3_state.get("created_dossier"))
        inner_thoughts_engine = wave3_state.get("inner_thoughts_engine")
        created_inner_thoughts = bool(wave3_state.get("created_inner_thoughts"))
        graphiti_service = wave3_state.get("graphiti_service")
        created_graphiti = bool(wave3_state.get("created_graphiti"))
        embedding_store = wave3_state.get("embedding_store")
        created_embedding_store = bool(wave3_state.get("created_embedding_store"))
    if greeting_service is not None and created_greeting:
        try:
            await greeting_service.stop_precache_loop()
            await greeting_service.close()
        except Exception as exc:
            logger.warning("Failed to close greeting_service cleanly: %s", exc)
        if target_module is not None:
            setattr(target_module, "greeting_service", None)
    if meme_service is not None and created_memes:
        try:
            await meme_service.close()
        except Exception as exc:
            logger.warning("Failed to close meme_service cleanly: %s", exc)
        if target_module is not None:
            setattr(target_module, "meme_service", None)
    if file_drop_service is not None and created_file_drop:
        try:
            await file_drop_service.close()
        except Exception as exc:
            logger.warning("Failed to close file_drop_service cleanly: %s", exc)
        if target_module is not None:
            setattr(target_module, "file_drop_service", None)
    for attr_name, svc, was_created in (
        ("dossier_store", dossier_store, created_dossier),
        ("inner_thoughts_engine", inner_thoughts_engine, created_inner_thoughts),
        ("graphiti_service", graphiti_service, created_graphiti),
        ("embedding_store", embedding_store, created_embedding_store),
    ):
        if svc is not None and was_created:
            try:
                await svc.close()
            except Exception as exc:
                logger.warning("Failed to close %s cleanly: %s", attr_name, exc)
            if target_module is not None:
                setattr(target_module, attr_name, None)
    if target_module is not None:
        for attr_name in ("bg_quota_manager", "condenser", "embedding_service", "hybrid_retriever"):
            if isinstance(wave3_state, dict) and attr_name in wave3_state:
                setattr(target_module, attr_name, None)


__all__ = [
    "attach_send_meme_tool",
    "init_wave3_services",
    "register_wave3_routers",
    "shutdown_wave3_services",
]
