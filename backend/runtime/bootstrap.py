"""Lifespan helpers for runtime stability (Watchdog, ThreadHealthProbe, TaskSupervisor, LLMPromptAudit)."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any, Callable, Optional, Tuple

from backend.observability import LLMPromptAudit, llm_audit_router
from backend.runtime.event_loop_watchdog import EventLoopWatchdog, TaskSupervisor, ThreadHealthProbe, runtime_router


def hygiene_runtime_routers(runtime: Any) -> Tuple[Any, Any]:
    return (
        runtime_router(lambda: runtime.event_loop_watchdog, lambda: runtime.task_supervisor),
        llm_audit_router(
            lambda: runtime.prompt_audit,
            loop_provider=lambda: runtime.agent_loop,
            watchdog_provider=lambda: runtime.event_loop_watchdog,
            supervisor_provider=lambda: runtime.task_supervisor,
            notice_provider=lambda: runtime.notice_queue,
            config_provider=lambda: runtime.config,
        ),
    )


async def init_runtime_hygiene(
    config: Any,
    active_db_path: Any,
    *,
    llm_client: Any,
    voice_service: Optional[Any] = None,
    notice_queue_provider: Callable[[], Any],
    prompt_audit: Optional[LLMPromptAudit] = None,
    event_loop_watchdog: Optional[EventLoopWatchdog] = None,
    thread_health_probe: Optional[ThreadHealthProbe] = None,
    task_supervisor: Optional[TaskSupervisor] = None,
) -> Tuple[LLMPromptAudit, EventLoopWatchdog, Optional[ThreadHealthProbe], TaskSupervisor, bool]:
    tel_db_path = str(Path(str(active_db_path)).resolve().parent / "telemetry.db")
    created_audit = False
    if prompt_audit is None:
        hcfg = getattr(config, "hygiene", None)
        prompt_audit = LLMPromptAudit(
            db_path=tel_db_path,
            prompt_budget_tokens=int(getattr(hcfg, "prompt_budget_tokens", 16000) or 16000),
            background_daily_token_cap=int(getattr(hcfg, "background_daily_token_cap", 400000) or 400000),
            background_burst_limit_10m=int(getattr(hcfg, "background_burst_limit_10m", 30) or 30),
            tariffs=getattr(hcfg, "model_tariffs_usd_per_1m", None),
            notice_queue_provider=notice_queue_provider,
        )
        await prompt_audit.initialize()
        saved_hyg = prompt_audit.load_persisted_settings()
        if saved_hyg and config is not None:
            if hasattr(config, "hygiene"):
                if isinstance(saved_hyg.get("tainted_policy"), str):
                    config.hygiene.tainted_policy = saved_hyg["tainted_policy"]
                if saved_hyg.get("background_daily_token_cap") is not None:
                    config.hygiene.background_daily_token_cap = int(saved_hyg["background_daily_token_cap"])
                if saved_hyg.get("background_burst_limit_10m") is not None:
                    config.hygiene.background_burst_limit_10m = int(saved_hyg["background_burst_limit_10m"])
                if saved_hyg.get("prompt_budget_tokens") is not None:
                    config.hygiene.prompt_budget_tokens = int(saved_hyg["prompt_budget_tokens"])
            if hasattr(config, "watchdog") and isinstance(saved_hyg.get("on_deadlock"), str):
                config.watchdog.on_deadlock = saved_hyg["on_deadlock"]
            if hasattr(config, "notices") and saved_hyg.get("monika_mentions_critical_tech") is not None:
                config.notices.monika_mentions_critical_tech = bool(saved_hyg["monika_mentions_critical_tech"])
        created_audit = True
    llm_client.prompt_audit = prompt_audit
    if voice_service is not None:
        voice_service.prompt_audit = prompt_audit

    if task_supervisor is None:
        async def _on_sup_fail(tname: str, err_txt: str) -> None:
            nq = notice_queue_provider()
            if nq is not None:
                await nq.enqueue(
                    "runtime",
                    f"Сбой фоновой задачи ({tname})",
                    f"Задача {tname} перезапускается после ошибки: {err_txt[:200]}",
                    priority=8,
                    origin_channel="dashboard",
                    allow_telegram_push=False,
                    dedup_key=f"task_crash:{tname}",
                    route_scope="system",
                    severity="critical",
                )

        task_supervisor = TaskSupervisor(on_failure_cb=_on_sup_fail)

    if event_loop_watchdog is None:
        wcfg = getattr(config, "watchdog", None)
        running_loop = asyncio.get_running_loop()

        def _on_wd_crit(info: dict) -> None:
            nq = notice_queue_provider()
            if nq is not None and not running_loop.is_closed():
                try:
                    running_loop.call_soon_threadsafe(
                        lambda: running_loop.create_task(
                            nq.enqueue(
                                "runtime",
                                f"Critical freeze event loop ({info.get('lag_ms', 0)} ms)",
                                f"Обнаружен длительный фриз event loop (stack={info.get('stack_hash', '')}).",
                                priority=9,
                                origin_channel="dashboard",
                                allow_telegram_push=False,
                                dedup_key=f"wd_crit:{info.get('stack_hash', 'lag')}",
                                route_scope="system",
                                severity="critical",
                            )
                        )
                    )
                except Exception:
                    pass

        event_loop_watchdog = EventLoopWatchdog(
            enabled=bool(getattr(wcfg, "enabled", True)),
            probe_interval_seconds=float(getattr(wcfg, "probe_interval_seconds", 1.5) or 1.5),
            micro_freeze_ms=float(getattr(wcfg, "micro_freeze_ms", 1000.0) or 1000.0),
            warning_ms=float(getattr(wcfg, "warning_ms", 3500.0) or 3500.0),
            critical_ms=float(getattr(wcfg, "critical_ms", 15000.0) or 15000.0),
            deadlock_ms=float(getattr(wcfg, "deadlock_ms", 45000.0) or 45000.0),
            grace_period_seconds=float(getattr(wcfg, "grace_period_seconds", 15.0) or 15.0),
            on_deadlock=str(getattr(wcfg, "on_deadlock", "health_503") or "health_503"),
            on_critical_cb=_on_wd_crit,
        )
        event_loop_watchdog.start(running_loop)

        if bool(getattr(wcfg, "health_probe_enabled", True)) and os.getenv("MONIKA_DISABLE_HEALTH_PROBE") != "1":
            thread_health_probe = ThreadHealthProbe(
                event_loop_watchdog,
                port=int(getattr(wcfg, "health_probe_port", 23338) or 23338),
            )
            thread_health_probe.start()

    return prompt_audit, event_loop_watchdog, thread_health_probe, task_supervisor, created_audit


def register_runtime_background_tasks(
    task_supervisor: Optional[TaskSupervisor],
    *,
    idle_loop: Optional[Any] = None,
    telegram_bridge: Optional[Any] = None,
    wave2_scheduler: Optional[Any] = None,
    start_idle: bool = False,
    start_telegram: bool = False,
    start_wave2: bool = False,
) -> list[str]:
    """Register real background service loops with TaskSupervisor (no double starts)."""
    if task_supervisor is None:
        return []
    registered: list[str] = []

    if idle_loop is not None and callable(getattr(idle_loop, "_loop", None)):
        task_supervisor.register(
            "idle_loop",
            idle_loop._loop,
            auto_start=bool(start_idle),
            on_start=lambda t, svc=idle_loop: setattr(svc, "_task", t),
        )
        registered.append("idle_loop")

    if telegram_bridge is not None and callable(getattr(telegram_bridge, "_poll_loop", None)):
        async def _run_telegram_supervised() -> None:
            if callable(getattr(telegram_bridge, "is_configured", None)) and not telegram_bridge.is_configured():
                return
            if callable(getattr(telegram_bridge, "_ensure_subsystems", None)):
                await telegram_bridge._ensure_subsystems()
            if callable(getattr(telegram_bridge, "register_commands", None)):
                await telegram_bridge.register_commands()
            sticker_cache = getattr(telegram_bridge, "sticker_cache", None)
            if (
                sticker_cache is not None
                and callable(getattr(telegram_bridge, "ensure_sticker_pack_indexed", None))
                and callable(getattr(telegram_bridge, "is_configured", None))
                and telegram_bridge.is_configured()
            ):
                init_task = asyncio.create_task(telegram_bridge.ensure_sticker_pack_indexed())
                bg_tasks = getattr(telegram_bridge, "_bg_tasks", None)
                if isinstance(bg_tasks, set):
                    bg_tasks.add(init_task)
                    init_task.add_done_callback(bg_tasks.discard)
            await telegram_bridge._poll_loop()

        tg_configured = (
            bool(telegram_bridge.is_configured())
            if callable(getattr(telegram_bridge, "is_configured", None))
            else False
        )
        task_supervisor.register(
            "telegram_bridge",
            _run_telegram_supervised,
            auto_start=bool(start_telegram and tg_configured),
            on_start=lambda t, svc=telegram_bridge: setattr(svc, "_task", t),
        )
        registered.append("telegram_bridge")

    if wave2_scheduler is not None and callable(getattr(wave2_scheduler, "_loop", None)):
        async def _run_wave2_supervised() -> None:
            if callable(getattr(wave2_scheduler, "reset_schedule_clock", None)):
                wave2_scheduler.reset_schedule_clock()
            await wave2_scheduler._loop()

        task_supervisor.register(
            "wave2_scheduler",
            _run_wave2_supervised,
            auto_start=bool(start_wave2),
            on_start=lambda t, svc=wave2_scheduler: setattr(svc, "_task", t),
        )
        registered.append("wave2_scheduler")

    return registered


async def shutdown_runtime_hygiene(
    *,
    llm_client: Any,
    prompt_audit: Optional[LLMPromptAudit],
    created_audit: bool,
    event_loop_watchdog: Optional[EventLoopWatchdog],
    thread_health_probe: Optional[ThreadHealthProbe],
    task_supervisor: Optional[TaskSupervisor],
) -> None:
    if thread_health_probe is not None:
        thread_health_probe.stop()
    if event_loop_watchdog is not None:
        event_loop_watchdog.stop()
    if task_supervisor is not None:
        await task_supervisor.stop_all()
    if hasattr(llm_client, "aclose"):
        await llm_client.aclose()
    if prompt_audit is not None and created_audit:
        llm_client.prompt_audit = None
        await prompt_audit.close()
