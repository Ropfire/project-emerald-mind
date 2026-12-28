"""Lifecycle helpers to initialize and shut down TraceStore, NoticeQueue, and RecipeEngine."""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Callable, Optional, Tuple

from backend.observability import TraceStore
from backend.recipes import NoticeQueue, RecipeEngine

logger = logging.getLogger("monika.recipes.runtime")
_sweep_task: Optional[asyncio.Task] = None


async def _ttl_sweep_loop(
    notice_queue: Optional[Any],
    recipe_engine: Optional[Any],
    notification_router_provider: Optional[Callable[[], Any]] = None,
    interval_seconds: float = 60.0,
) -> None:
    while True:
        try:
            await asyncio.sleep(interval_seconds)
            if notice_queue is not None and hasattr(notice_queue, "expire_stale"):
                await notice_queue.expire_stale()
            if recipe_engine is not None and hasattr(recipe_engine, "expire_stale_approvals"):
                await recipe_engine.expire_stale_approvals()
            if notification_router_provider is not None:
                n_router = notification_router_provider() if callable(notification_router_provider) else notification_router_provider
                if n_router is not None and hasattr(n_router, "check_escalations"):
                    await n_router.check_escalations()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("Background TTL sweep iteration failed", exc_info=True)


async def init_observability_and_recipes(
    config: Any,
    active_db_path: Any,
    *,
    trace_store: Any,
    notice_queue: Any,
    recipe_engine: Any,
    agent_loop: Any,
    llm_client: Any,
    default_guard_fn: Callable[[], Any],
    perception_provider: Callable[[], Any],
    telegram_provider: Callable[[], Any],
    smarthome_provider: Callable[[], Any],
    notification_router_provider: Optional[Callable[[], Any]] = None,
) -> Tuple[Any, Any, Any, Tuple[bool, bool, bool]]:
    global _sweep_task
    created_ts = created_nq = created_re = False
    telemetry_db_path = str(Path(str(active_db_path)).resolve().parent / "telemetry.db")

    if getattr(getattr(config, "observability", None), "traces_enabled", True) and trace_store is None:
        obs = config.observability
        trace_store = TraceStore(
            db_path=telemetry_db_path,
            retention_days=obs.retention_days,
            max_traces=obs.max_traces,
        )
        await trace_store.initialize()
        created_ts = True

    if getattr(getattr(config, "recipes", None), "enabled", True):
        rcfg = config.recipes
        ncfg = getattr(config, "notices", None)
        if notice_queue is None:
            notice_queue = NoticeQueue(
                db_path=str(active_db_path),
                default_ttl_seconds=rcfg.notice_ttl_seconds,
                default_lease_seconds=int(getattr(ncfg, "lease_seconds", 60) or 60),
                default_max_attempts=int(getattr(ncfg, "max_attempts", 5) or 5),
                cleanup_days=int(getattr(ncfg, "cleanup_days", 7) or 7),
                monika_mentions_critical_tech=bool(getattr(ncfg, "monika_mentions_critical_tech", True)),
                delivery_manager_provider=lambda: getattr(getattr(smarthome_provider(), "event_router", None), "delivery", None),
                perception_provider=perception_provider,
                telegram_provider=telegram_provider,
                notification_router_provider=notification_router_provider,
            )
            await notice_queue.initialize()
            created_nq = True
        if recipe_engine is None:
            recipe_engine = RecipeEngine(
                db_path=str(active_db_path),
                catalog_dir=rcfg.get_resolved_catalog_dir(),
                tool_registry_provider=lambda: agent_loop.tool_registry,
                llm_client_provider=lambda: llm_client,
                guard_provider=lambda: getattr(agent_loop.tool_registry, "guard", default_guard_fn()),
                notice_queue=notice_queue,
                trace_store=trace_store,
                telegram_provider=telegram_provider,
                max_concurrent_runs=rcfg.max_concurrent_runs,
                default_approval_ttl_seconds=rcfg.default_approval_ttl_seconds,
            )
            await recipe_engine.initialize()
            created_re = True

    agent_loop.trace_store = trace_store
    agent_loop.notice_queue = notice_queue
    agent_loop.recipe_engine = recipe_engine
    if hasattr(getattr(agent_loop, "tool_registry", None), "recipe_provider"):
        agent_loop.tool_registry.recipe_provider = lambda: recipe_engine

    if (notice_queue is not None or recipe_engine is not None or notification_router_provider is not None) and (_sweep_task is None or _sweep_task.done()):
        _sweep_task = asyncio.create_task(_ttl_sweep_loop(notice_queue, recipe_engine, notification_router_provider))

    return trace_store, notice_queue, recipe_engine, (created_ts, created_nq, created_re)


async def shutdown_observability_and_recipes(
    trace_store: Any,
    notice_queue: Any,
    recipe_engine: Any,
    flags: Tuple[bool, bool, bool],
    *,
    agent_loop: Any,
    idle_loop: Any,
) -> Tuple[Any, Any, Any]:
    global _sweep_task
    if _sweep_task is not None:
        task, _sweep_task = _sweep_task, None
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    created_ts, created_nq, created_re = flags
    if recipe_engine is not None and created_re:
        await recipe_engine.shutdown()
        await recipe_engine.close()
        recipe_engine = None
        agent_loop.recipe_engine = None
    if notice_queue is not None and created_nq:
        await notice_queue.close()
        notice_queue = None
        agent_loop.notice_queue = None
    if trace_store is not None and created_ts:
        await trace_store.close()
        trace_store = None
        agent_loop.trace_store = None
        if idle_loop is not None:
            idle_loop.trace_store = None
    return trace_store, notice_queue, recipe_engine
