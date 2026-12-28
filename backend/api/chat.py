"""Core HTTP endpoints: health, tools, chat, SSE streaming, proactive thoughts, topics."""
import asyncio
import inspect
import logging
import time
from typing import Any, Dict, Literal, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from backend.agent.affect.models import ExternalAffectEvent
from backend.agent.pipeline.sentence_streamer import SentenceBoxStreamer, format_sse_frame
from backend.api.deps import (
    AppRuntime,
    ChatRequest,
    ChatResponse,
    paired_telemetry_context,
)

logger = logging.getLogger("monika.server")


class ChatStreamRequest(ChatRequest):
    """Streaming chat request extending ChatRequest with optional per-turn silent_mode."""

    silent_mode: Optional[bool] = Field(default=None, description="Отключить TTS для этого хода")


class MasSessionExitRequest(BaseModel):
    """Session exit notification sent by MAS client on graceful quit or abrupt close."""

    exit_kind: Literal["graceful", "abrupt"]
    session_minutes: float = Field(default=0.0, ge=0.0)
    last_topic: Optional[str] = Field(default=None, max_length=256)


def _supports_event_sink(fn: Any) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return "event_sink" in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


def _turn_event_to_status_payload(ev: Any) -> Optional[Dict[str, Any]]:
    kind = getattr(ev, "kind", "")
    if kind == "status_changed":
        status = str(getattr(ev, "status", "thinking") or "thinking")
        detail = str(getattr(ev, "detail", "") or "")
        return {
            "status": status,
            "detail": detail,
            "label": detail or status,
            "step_index": int(getattr(ev, "step_index", 0) or 0),
            "turn_id": str(getattr(ev, "turn_id", "") or ""),
        }
    if kind == "tool_started":
        tool_name = str(getattr(ev, "tool_name", "") or "")
        return {
            "status": "calling_tools",
            "detail": tool_name,
            "tool": tool_name,
            "label": f"calling_tools: {tool_name}" if tool_name else "calling_tools",
            "step_index": int(getattr(ev, "step_index", 0) or 0),
            "turn_id": str(getattr(ev, "turn_id", "") or ""),
        }
    if kind == "tool_finished":
        tool_name = str(getattr(ev, "tool_name", "") or "")
        return {
            "status": "tool_finished",
            "detail": tool_name,
            "tool": tool_name,
            "label": f"tool_finished: {tool_name}" if tool_name else "tool_finished",
            "is_error": bool(getattr(ev, "is_error", False)),
            "step_index": int(getattr(ev, "step_index", 0) or 0),
            "turn_id": str(getattr(ev, "turn_id", "") or ""),
        }
    return None


def chat_router(deps: AppRuntime) -> APIRouter:
    router = APIRouter()

    @router.get("/")
    async def root():
        llm = deps.llm_client
        return {
            "name": "Monika AI Agent Backend",
            "version": "0.2.0",
            "status": "online",
            "provider": llm.default_provider,
            "primary_model": llm.active_model(),
        }

    @router.get("/health")
    async def health_check():
        """Проверка локальной живости сервиса (без внешнего пинга CLIProxy)."""
        try:
            wd = getattr(deps, "event_loop_watchdog", None)
            if wd is not None and hasattr(wd, "should_return_503") and wd.should_return_503():
                return JSONResponse(
                    status_code=503,
                    content={"status": "deadlocked", "watchdog": wd.snapshot()},
                )
            core = await deps.memory_store.get_core_memory()
            llm = deps.llm_client
            return {
                "status": "healthy",
                "uptime_seconds": round(time.time() - deps.start_time, 2),
                "llm": {
                    "provider": getattr(llm, "default_provider", "unknown"),
                    "primary_model": llm.active_model() if hasattr(llm, "active_model") else None,
                },
                "memory": {
                    "player_name": core.player_name,
                    "affection": core.affection_level,
                    "status": core.affection_status,
                    "db_path": str(deps.config.memory.get_resolved_db_path()),
                },
            }
        except Exception:
            logger.exception("Health check failed")
            return JSONResponse(
                status_code=503,
                content={"status": "degraded", "error": "Internal component failure"},
            )

    @router.get("/api/agent/status")
    async def agent_live_status():
        """Текущий краткий статус активности Моники (для плашки ожидания в MAS)."""
        status = getattr(deps.agent_loop, "live_status", None)
        if isinstance(status, dict):
            return {"busy": bool(status.get("busy", False)), "label": str(status.get("label") or "")}
        return {"busy": False, "label": ""}

    @router.get("/api/tools")
    async def list_agent_tools():
        """Список инструментов агента с описанием и профилем разрешений."""
        try:
            registry = deps.agent_loop.tool_registry
            return {
                "count": len(registry.names),
                "tools": registry.describe(),
            }
        except Exception:
            logger.exception("Tools listing failed")
            return JSONResponse(
                status_code=500,
                content={"status": "error", "error": "Tools registry unavailable"},
            )

    @router.post("/api/chat", response_model=ChatResponse)
    async def chat_endpoint(req: ChatRequest, request: Request):
        """
        Главный эндпоинт диалога: принимает реплику из Ren'Py,
        возвращает текст ответа, код спрайта мимики MAS и триггеры.
        """
        try:
            result = await deps.request_deduplicator.run(
                req.request_id,
                lambda: deps.agent_loop.handle_message(
                    message=req.message,
                    player_name=req.player_name,
                    affection=req.affection,
                    location=req.location,
                    context=paired_telemetry_context(req.context, request),
                ),
            )
            return ChatResponse(**result)
        except Exception:
            logger.exception("Agent loop processing error for message: %s", req.message[:50])
            raise HTTPException(
                status_code=500,
                detail="Внутренняя ошибка обработки реплики агентом.",
            )

    @router.post("/api/chat/stream")
    async def chat_stream_endpoint(req: ChatStreamRequest, request: Request):
        """
        Variant-B SSE эндпоинт диалога: стримит живые `status` события во время
        размышлений и вызовов инструментов, затем последовательно отдаёт `box_ready`
        с параллельной озвучкой (SpeechArbiter HIGH), `actions` и финальный `done`.
        """
        req_context = {
            **dict(paired_telemetry_context(req.context, request) or {}),
            "_skip_batch_prefetch": True,
        }

        async def _event_generator():
            event_queue: asyncio.Queue[Optional[Dict[str, Any]]] = asyncio.Queue()

            def _event_sink(ev: Any) -> None:
                payload = _turn_event_to_status_payload(ev)
                if payload is not None:
                    event_queue.put_nowait({"event": "status", "data": payload})

            async def _run_agent() -> Any:
                try:
                    call_kwargs: Dict[str, Any] = {
                        "message": req.message,
                        "player_name": req.player_name,
                        "affection": req.affection,
                        "location": req.location,
                        "context": req_context,
                    }
                    if _supports_event_sink(deps.agent_loop.handle_message):
                        call_kwargs["event_sink"] = _event_sink
                    return await deps.request_deduplicator.run(
                        req.request_id,
                        lambda: deps.agent_loop.handle_message(**call_kwargs),
                    )
                finally:
                    event_queue.put_nowait(None)

            yield format_sse_frame("status", {"status": "thinking", "detail": "", "step_index": 0})
            agent_task = asyncio.create_task(_run_agent())
            try:
                while True:
                    if await request.is_disconnected():
                        return
                    try:
                        item = await asyncio.wait_for(event_queue.get(), timeout=0.1)
                    except asyncio.TimeoutError:
                        if agent_task.done() and event_queue.empty():
                            break
                        continue
                    if item is None:
                        break
                    yield format_sse_frame(item["event"], item["data"])

                try:
                    result = await agent_task
                except Exception:
                    logger.exception("Streaming agent loop error for message: %s", req.message[:50])
                    yield format_sse_frame(
                        "error",
                        {"detail": "Внутренняя ошибка обработки реплики агентом."},
                    )
                    return

                voice_service = getattr(deps, "voice_service", None)
                if req.silent_mode is not None:
                    eff_silent = bool(req.silent_mode)
                elif isinstance(req.context, dict) and req.context.get("silent_mode") is not None:
                    eff_silent = bool(req.context.get("silent_mode"))
                else:
                    eff_silent = bool(
                        getattr(voice_service, "_silent_mode", None) is True
                        or getattr(voice_service, "silent_mode", None) is True
                    )

                streamer = SentenceBoxStreamer(
                    voice_service=voice_service,
                    speech_arbiter=getattr(deps, "speech_arbiter", None),
                )
                async for sse_ev in streamer.stream_turn(
                    result,
                    silent_mode=eff_silent,
                    turn_id=str(req.request_id or ""),
                    disconnect_check=request.is_disconnected,
                ):
                    yield format_sse_frame(sse_ev["event"], sse_ev["data"])
            finally:
                if not agent_task.done():
                    agent_task.cancel()
                    try:
                        await agent_task
                    except BaseException:
                        pass

        return StreamingResponse(
            _event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )

    @router.post("/api/mas/session_exit")
    async def mas_session_exit_endpoint(req: MasSessionExitRequest):
        """Фиксирует завершение сессии MAS (graceful vs abrupt) в AffectEngine (C05)."""
        affect_engine = (
            deps.affect_engine
            or getattr(deps.agent_loop, "affect_engine", None)
            or getattr(deps.agent_loop, "mood_engine", None)
        )
        affect_updated = False
        if affect_engine is not None:
            ext_kind = "explained_quit" if req.exit_kind == "graceful" else "abrupt_quit"
            event = ExternalAffectEvent(
                kind=ext_kind,
                metadata={
                    "exit_kind": req.exit_kind,
                    "session_minutes": float(req.session_minutes),
                    "last_topic": req.last_topic,
                },
            )
            if hasattr(affect_engine, "apply_external_event_async"):
                await affect_engine.apply_external_event_async(event)
                affect_updated = True
            elif hasattr(affect_engine, "apply_external_event"):
                res = affect_engine.apply_external_event(event)
                if inspect.isawaitable(res):
                    await res
                affect_updated = True

        return {
            "status": "ok",
            "exit_kind": req.exit_kind,
            "session_minutes": float(req.session_minutes),
            "last_topic": req.last_topic,
            "affect_updated": affect_updated,
        }

    @router.get("/api/proactive", response_model=ChatResponse)
    @router.post("/api/proactive", response_model=ChatResponse)
    async def proactive_endpoint(
        request: Request,
        player_name: Optional[str] = None,
        affection: Optional[float] = None,
        location: str = "spaceroom",
    ):
        """
        Эндпоинт генерации проактивной мысли Моники за столом Spaceroom.
        Поддерживает как GET с query-параметрами, так и POST с JSON телом.
        """
        req_context = {}
        req_reason = "silence"
        if request.method == "POST":
            try:
                body = await request.json()
                if isinstance(body, dict):
                    player_name = body.get("player_name") or player_name
                    if body.get("affection") is not None:
                        try:
                            affection = float(body["affection"])
                        except (ValueError, TypeError):
                            pass
                    location = body.get("location") or location
                    req_context = body.get("context") or {}
                    if isinstance(body.get("reason"), str) and body["reason"].strip():
                        req_reason = body["reason"].strip()
            except Exception:
                pass

        try:
            result = await deps.agent_loop.generate_proactive_thought(
                player_name=player_name,
                affection=affection,
                location=location,
                context=paired_telemetry_context(req_context, request),
                reason=req_reason,
            )
            return ChatResponse(**result)
        except Exception:
            logger.exception("Error generating proactive thought")
            raise HTTPException(
                status_code=500,
                detail="Внутренняя ошибка генерации проактивной мысли агентом.",
            )

    @router.get("/api/topics/suggest")
    async def suggest_topics_endpoint(limit: int = 5, category: Optional[str] = None):
        """
        Эндпоинт предложения тем для разговора из базы нативных тем MAS и сабмодов.
        """
        topics = await deps.memory_store.get_suggested_topics(limit=limit, category=category)
        return {
            "status": "ok",
            "count": len(topics),
            "topics": [t.model_dump() for t in topics],
        }

    return router
