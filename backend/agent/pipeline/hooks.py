"""RunHooks: TraceStore lifecycle, live_status subtitles, hygiene telemetry, and async post-turn evaluators."""
from __future__ import annotations

import asyncio
import inspect
import logging
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from backend.config import config as app_config
from backend.hygiene.tool_leak_filter import LeakTelemetryTracker, clean_tool_leaks
from backend.observability.trace_context import TraceRecorder, sanitize_trace_payload
from backend.security.action_log import get_request_id, log_action

logger = logging.getLogger("monika.pipeline.hooks")

TOOL_LIVE_LABELS: Dict[str, str] = {
    "search_web": "ищет что-то интересное в сети...",
    "fetch_url": "читает страницу по ссылке...",
    "get_weather": "смотрит погоду за окном...",
    "get_date_context": "сверяется с календарем...",
    "search_memory": "вспоминает прошлые разговоры...",
    "remember_fact": "запоминает важную деталь...",
    "get_gift_history": "листает полку подарков...",
    "read_diary": "листает свой дневник...",
    "write_note": "делает заметку для себя...",
    "read_note": "заглядывает в свои заметки...",
    "list_notes": "просматривает свои заметки...",
    "set_reminder": "записывает напоминание...",
    "list_reminders": "проверяет напоминания...",
    "complete_reminder": "отмечает выполненное дело...",
    "system_info": "смотрит, как там твой компьютер...",
    "request_screen_glance": "смотрит, что у тебя на экране...",
    "search_screen_memory": "вспоминает, что было на экране...",
    "ha_list_devices": "осматривает устройства в доме...",
    "ha_get_state": "проверяет датчик дома...",
    "ha_control_device": "переключает устройство дома...",
    "ha_activate_scene": "включает сценарий умного дома...",
    "ha_camera_snapshot": "заглядывает в камеру дома...",
    "capability_search": "ищет дополнительные возможности...",
    "capability_call": "выполняет действие шлюза...",
    "mas_action": "готовит кое-что в комнате...",
    "read_file": "просматривает файл...",
    "list_dir": "просматривает папку...",
    "recipe_list": "просматривает свои фоновые навыки...",
    "recipe_run": "запускает фоновую задачу...",
    "recipe_status": "проверяет ход фоновой задачи...",
    "discover_tools": "смотрит, что можно проверить дома...",
    "search_mcp_tools": "подбирает нужный домашний сервис...",
    "call_mcp_tool": "обращается к домашнему сервису...",
}


class RunHooks:
    """
    Observability, live status, hygiene telemetry, and post-turn async evaluator hooks
    matching TurnEngine callbacks (`on_turn_start`, `on_step`, `on_tool`, `on_turn_end`).
    """

    def __init__(
        self,
        *,
        trace_store: Optional[Any] = None,
        notice_queue: Optional[Any] = None,
        consolidator: Optional[Any] = None,
        llm_client: Optional[Any] = None,
        tainted_policy: Optional[str] = None,
        leak_tracker: Optional[LeakTelemetryTracker] = None,
        shutdown_timeout: float = 10.0,
    ) -> None:
        self.trace_store = trace_store
        self.notice_queue = notice_queue
        self.consolidator = consolidator
        self.llm = llm_client
        self.shutdown_timeout = float(shutdown_timeout)

        hyg_cfg = getattr(app_config, "hygiene", None)
        self.tainted_policy: str = str(
            tainted_policy or getattr(hyg_cfg, "tainted_policy", "balanced") or "balanced"
        ).strip().lower()

        if leak_tracker is not None:
            self.leak_tracker = leak_tracker
        else:
            samples_path = (
                hyg_cfg.get_resolved_leak_samples_path()
                if hyg_cfg is not None and hasattr(hyg_cfg, "get_resolved_leak_samples_path")
                else None
            )
            self.leak_tracker = LeakTelemetryTracker(
                samples_path=samples_path,
                max_samples=int(getattr(hyg_cfg, "leak_samples_max", 50) or 50),
                alert_threshold=float(getattr(hyg_cfg, "leak_alert_threshold", 0.30) or 0.30),
            )

        self.live_status: Dict[str, Any] = {"busy": False, "label": ""}
        self.hygiene_stats: Dict[str, int] = {
            "tool_leaks": 0,
            "prompt_leaks": 0,
            "prompt_blocks": 0,
            "turn_check_retries": 0,
            "tainted_turns": 0,
            "deslop_hits": 0,
            "anti_repeat_retries": 0,
            "gender_fixes": 0,
            "tic_fixes": 0,
            "system1_turns": 0,
            "system2_turns": 0,
            "coe_parsed_turns": 0,
        }
        self.last_prefix_sha256: str = ""
        self._active_traces: Dict[str, Tuple[TraceRecorder, Any, float]] = {}
        self._last_trace_ids: Dict[str, str] = {}
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._post_turn_evaluators: List[Callable[..., Any]] = []

    def get_last_trace_id(self, turn_id: str) -> str:
        return str(self._last_trace_ids.get(str(turn_id or ""), "") or "")

    def add_post_turn_evaluator(self, evaluator: Callable[..., Any]) -> None:
        self._post_turn_evaluators.append(evaluator)

    def set_live_status(self, busy: bool, label: str = "") -> None:
        self.live_status = {"busy": bool(busy), "label": str(label or "")}

    def get_live_status(self) -> Dict[str, Any]:
        return dict(self.live_status)

    def hygiene_snapshot(self) -> Dict[str, Any]:
        return {
            "tainted_policy": self.tainted_policy,
            "stats_24h": dict(self.hygiene_stats),
            "last_prefix_sha256": self.last_prefix_sha256,
            "leak_telemetry": self.leak_tracker.summary(),
            "recent_leak_samples": self.leak_tracker.read_recent_samples(limit=15),
        }

    def get_active_trace(self, turn_id: str) -> Optional[TraceRecorder]:
        entry = self._active_traces.get(turn_id)
        return entry[0] if entry else None

    async def on_turn_start(self, ctx: Any, user_input: Any) -> TraceRecorder:
        turn_id = str(getattr(ctx, "turn_id", "") or f"turn_{int(time.time() * 1000)}")
        policy = getattr(ctx, "policy", None)
        mode = str(getattr(policy, "mode", "interactive") or "interactive")
        channel = str(getattr(policy, "channel", "mas") or "mas")
        kind = "chat" if mode == "interactive" else mode
        preview = str(getattr(user_input, "text", None) or getattr(user_input, "message", None) or mode)[:200]

        if mode == "interactive":
            self.set_live_status(True, "вспоминает прошлые разговоры...")
        elif mode == "proactive":
            self.set_live_status(True, "задумалась...")

        trace = TraceRecorder(
            kind=kind,
            channel=channel,
            request_id=get_request_id(),
            user_preview=preview,
        )
        token = trace.activate()
        self._active_traces[turn_id] = (trace, token, time.perf_counter())

        log_action(
            "agent",
            f"agent.{kind}.start",
            actor="player" if mode == "interactive" else "monika",
            details={"turn_id": turn_id, "channel": channel, "preview_len": len(preview)},
        )
        return trace

    async def on_status(self, ctx: Any, label: str) -> None:
        _ = ctx
        self.set_live_status(True, label)

    async def on_step(self, ctx: Any, step_index: int, meta: Optional[Dict[str, Any]] = None) -> None:
        _ = meta
        policy = getattr(ctx, "policy", None)
        mode = str(getattr(policy, "mode", "interactive") or "interactive")
        if mode != "idle":
            self.set_live_status(True, "подбирает слова..." if step_index == 0 else "формулирует ответ...")

    async def on_tool(
        self,
        ctx: Any,
        tool_or_call: Any,
        arguments_or_verdict: Any = None,
        exec_result: Any = None,
        *,
        status: str = "started",
        result: Any = None,
        error: Optional[str] = None,
    ) -> None:
        if not isinstance(tool_or_call, str) and hasattr(tool_or_call, "name"):
            tool_name = str(getattr(tool_or_call, "name", "") or "")
            arguments = dict(getattr(tool_or_call, "arguments", None) or {})
            verdict = arguments_or_verdict
            res_obj = exec_result if exec_result is not None else result
            decision = str(getattr(verdict, "decision", "allow") or "allow").lower() if verdict is not None else "allow"
            if res_obj is None:
                eff_status = "started"
                eff_result = None
                eff_error = error
            else:
                is_err = bool(getattr(res_obj, "is_error", False))
                eff_status = "denied" if decision == "deny" else ("error" if is_err else "ok")
                eff_result = getattr(res_obj, "output", res_obj)
                eff_error = getattr(res_obj, "error", error)
        else:
            tool_name = str(tool_or_call or "")
            arguments = arguments_or_verdict if isinstance(arguments_or_verdict, dict) else {}
            eff_status = status
            eff_result = result
            eff_error = error

        turn_id = str(getattr(ctx, "turn_id", "") or "")
        policy = getattr(ctx, "policy", None)
        mode = str(getattr(policy, "mode", "interactive") or "interactive")
        if eff_status == "started" and mode != "idle":
            self.set_live_status(True, TOOL_LIVE_LABELS.get(tool_name, "проверяет детали..."))
            return
        if mode != "idle" and tool_name in TOOL_LIVE_LABELS:
            self.set_live_status(True, TOOL_LIVE_LABELS[tool_name])

        trace = self.get_active_trace(turn_id)
        if trace is not None:
            with trace.span(f"tool:{tool_name}", kind="tool", attributes={"args": arguments}) as sp:
                if eff_status in ("error", "denied"):
                    sp.set_status(eff_status, str(eff_error or eff_status))
                else:
                    sp.set_attribute("result", sanitize_trace_payload(eff_result))

        log_action(
            "agent",
            "agent.tool_step",
            status="ok" if eff_status == "ok" else ("denied" if eff_status == "denied" else "error"),
            actor="monika",
            details={"turn_id": turn_id, "tool": tool_name, "status": eff_status},
        )

    def apply_hygiene_stats(self, hygiene_meta: Optional[Dict[str, Any]], *, tainted: bool = False) -> None:
        if not hygiene_meta:
            if tainted:
                self.hygiene_stats["tainted_turns"] += 1
            return
        if hygiene_meta.get("tool_leaked"):
            self.hygiene_stats["tool_leaks"] += 1
        p_leak = hygiene_meta.get("prompt_leak")
        if p_leak is not None:
            action = getattr(p_leak, "action", "")
            if action == "block":
                self.hygiene_stats["prompt_leaks"] += 1
                self.hygiene_stats["prompt_blocks"] += 1
            elif action == "retry":
                self.hygiene_stats["prompt_leaks"] += 1
        self.hygiene_stats["deslop_hits"] += int(hygiene_meta.get("deslop_hits", 0))
        self.hygiene_stats["tic_fixes"] += int(hygiene_meta.get("tic_fixes", 0))
        self.hygiene_stats["gender_fixes"] += len(hygiene_meta.get("gender_fixes") or [])
        if tainted:
            self.hygiene_stats["tainted_turns"] += 1

    async def record_hygiene_telemetry(
        self,
        *,
        raw_response: str,
        hygiene_meta: Optional[Dict[str, Any]],
        llm_client: Optional[Any] = None,
    ) -> None:
        if not hygiene_meta:
            return
        client = llm_client or self.llm
        raw_model = client.active_model() if client is not None and callable(getattr(client, "active_model", None)) else "unknown"
        if inspect.iscoroutine(raw_model):
            raw_model.close()
            raw_model = "mock"
        model = str(raw_model or "unknown")
        provider = str(getattr(client, "default_provider", "unknown") or "unknown")

        fake_res = clean_tool_leaks("")
        fake_res.leaked = bool(hygiene_meta.get("tool_leaked"))
        fake_res.categories = list(hygiene_meta.get("tool_leak_categories") or [])
        fake_res.removed_chars = int(hygiene_meta.get("tool_leak_removed_chars") or 0)

        alert = await asyncio.to_thread(
            self.leak_tracker.record_turn,
            model=model,
            provider=provider,
            raw_text=raw_response,
            result=fake_res,
        )
        if fake_res.leaked:
            log_action(
                "hygiene",
                "hygiene.tool_leak",
                actor="monika",
                details={
                    "model": model,
                    "provider": provider,
                    "categories": fake_res.categories,
                    "removed_chars": fake_res.removed_chars,
                    "preview": (raw_response or "")[:200],
                },
            )
        if alert and self.notice_queue is not None:
            try:
                await self.notice_queue.enqueue(
                    "hygiene",
                    f"Высокая доля утечек LLM ({alert['model']})",
                    f"За последний час у {alert['model']} зафиксировано {int(alert['leak_ratio'] * 100)}% утечек технических тегов.",
                    priority=8,
                    origin_channel="dashboard",
                    allow_telegram_push=False,
                    dedup_key=alert["dedup_key"],
                    severity="critical",
                    route_scope="system",
                )
            except Exception:
                pass

    async def on_turn_end(
        self,
        ctx: Any,
        result: Any,
        *,
        hygiene_meta: Optional[Dict[str, Any]] = None,
        tainted: bool = False,
        raw_response: str = "",
    ) -> None:
        turn_id = str(getattr(ctx, "turn_id", "") or "")
        policy = getattr(ctx, "policy", None)
        mode = str(getattr(policy, "mode", "interactive") or "interactive")
        kind = "chat" if mode == "interactive" else mode

        res_meta = getattr(result, "metadata", None)
        meta_dict = res_meta if isinstance(res_meta, dict) else {}
        eff_hygiene = hygiene_meta if hygiene_meta is not None else meta_dict.get("hygiene_meta")
        eff_tainted = bool(tainted or meta_dict.get("tainted", False))
        eff_raw = raw_response or str(meta_dict.get("raw_response") or "")

        self.apply_hygiene_stats(eff_hygiene, tainted=eff_tainted)
        if eff_hygiene is not None:
            await self.record_hygiene_telemetry(raw_response=eff_raw, hygiene_meta=eff_hygiene)

        prefix_sha = str(meta_dict.get("prefix_sha256") or "")
        if prefix_sha:
            self.last_prefix_sha256 = prefix_sha
        if "thinking_enabled" in meta_dict:
            if meta_dict.get("thinking_enabled"):
                self.hygiene_stats["system2_turns"] += 1
            else:
                self.hygiene_stats["system1_turns"] += 1
        if meta_dict.get("coe"):
            self.hygiene_stats["coe_parsed_turns"] += 1

        status = str(getattr(result, "status", "ok") or "ok")
        abort_reason = str(
            getattr(result, "abort_reason", None)
            or getattr(result, "aborted_reason", None)
            or meta_dict.get("abort_reason")
            or ""
        )
        abort_detail = str(meta_dict.get("abort_detail") or "")
        response_text = ""
        for _attr in ("response", "text", "output", "output_text", "final_text", "clean_text", "content"):
            _val = getattr(result, _attr, None)
            if isinstance(_val, str) and _val:
                response_text = _val
                break
        tools_used = list(getattr(result, "tools_used", None) or meta_dict.get("tools_used") or [])

        entry = self._active_traces.pop(turn_id, None)
        duration_ms = 0.0
        if entry is not None:
            trace, token, started = entry
            duration_ms = (time.perf_counter() - started) * 1000.0
            self._last_trace_ids[turn_id] = trace.trace_id
            if len(self._last_trace_ids) > 128:
                self._last_trace_ids.pop(next(iter(self._last_trace_ids)))
            if isinstance(res_meta, dict):
                res_meta.setdefault("trace_id", trace.trace_id)
            trace_meta: Dict[str, Any] = {"turn_id": turn_id, "mode": mode}
            if prefix_sha:
                trace_meta["prefix_sha256"] = prefix_sha
            if "thinking_enabled" in meta_dict:
                trace_meta["thinking_enabled"] = bool(meta_dict.get("thinking_enabled"))
                trace_meta["reasoning_score"] = meta_dict.get("reasoning_score")
            if meta_dict.get("coe"):
                trace_meta["coe"] = meta_dict.get("coe")
            if abort_reason:
                trace_meta["abort_reason"] = abort_reason
            if abort_detail:
                trace_meta["abort_detail"] = abort_detail[:300]
            try:
                trace.finalize(
                    status=status,
                    response_preview=response_text,
                    tools_used=tools_used,
                    metadata=trace_meta,
                )
            finally:
                trace.deactivate(token)
            if self.trace_store is not None:
                try:
                    await self.trace_store.save_trace(trace.to_dict())
                except Exception:
                    logger.debug("Failed to persist trace", exc_info=True)

        done_details: Dict[str, Any] = {
            "turn_id": turn_id,
            "status": status,
            "tools_used": tools_used,
            "response_len": len(response_text),
            "thinking_enabled": bool(meta_dict.get("thinking_enabled", False)),
            "prefix_sha256": prefix_sha[:12] if prefix_sha else "",
        }
        if abort_reason:
            done_details["abort_reason"] = abort_reason
        if abort_detail:
            done_details["abort_detail"] = abort_detail[:200]
        log_action(
            "agent",
            f"agent.{kind}.done",
            actor="monika",
            duration_ms=duration_ms,
            details=done_details,
        )

        for evaluator in self._post_turn_evaluators:
            self._spawn_background(self._run_evaluator_safe(evaluator, ctx, result))

        if mode != "idle":
            self.set_live_status(False, "")

    def schedule_consolidation(self, **kwargs: Any) -> Optional[asyncio.Task[Any]]:
        if self.consolidator is None:
            return None
        return self._spawn_background(self._consolidate(**kwargs))

    def _spawn_background(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    async def _run_evaluator_safe(self, evaluator: Callable[..., Any], ctx: Any, result: Any) -> None:
        try:
            res = evaluator(ctx, result)
            if inspect.isawaitable(res):
                await res
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("Post-turn evaluator failed", exc_info=True)

    async def _consolidate(self, **kwargs: Any) -> None:
        started = time.perf_counter()
        try:
            fact_ids = await self.consolidator.process_turn(**kwargs)
            log_action(
                "memory",
                "memory.consolidation.done",
                actor="monika",
                duration_ms=(time.perf_counter() - started) * 1000.0,
                details={"facts_saved": len(fact_ids or [])},
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log_action(
                "memory",
                "memory.consolidation.error",
                status="error",
                actor="monika",
                duration_ms=(time.perf_counter() - started) * 1000.0,
                details={"error": type(exc).__name__},
            )
            logger.exception("Background memory consolidation failed")

    async def shutdown(self, timeout: Optional[float] = None) -> None:
        """Await pending background consolidation/evaluators briefly before cancelling."""
        if not self._background_tasks:
            return
        pending = list(self._background_tasks)
        eff_timeout = self.shutdown_timeout if timeout is None else float(timeout)
        try:
            await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=eff_timeout)
        except asyncio.TimeoutError:
            logger.warning("Background post-turn tasks did not finish before shutdown")
            for task in pending:
                task.cancel()
