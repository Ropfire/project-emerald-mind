"""System telemetry, screen glance/memory, camera privacy, and read-only server file domain toolset."""
from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Literal, Optional

from pydantic import Field

from backend.agent.tools.base import (
    BaseToolset,
    ToolArgsBase,
    ToolDeps,
    ToolError,
    ToolSpec,
    parse_int,
    require_str,
)
from backend.security.guard import ALLOWED_ACTIONS
from backend.tools import camera_privacy_tool, file_reader, system_observer

for _prof_actions in ALLOWED_ACTIONS.values():
    _prof_actions.add("disable_camera_eyes")


class EmptyArgs(ToolArgsBase):
    pass


class ReadFileArgs(ToolArgsBase):
    path: str
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=400, ge=1, le=2000)


class ListDirArgs(ToolArgsBase):
    path: str


class RequestScreenGlanceArgs(ToolArgsBase):
    reason: Optional[str] = Field(default=None, description="Краткая причина, что именно хочешь посмотреть на экране")
    target: Optional[Literal["active_monitor", "non_mas", "primary", "all"]] = Field(
        default=None,
        description="Опционально; если не указывать - используется режим мониторов, выбранный игроком",
    )


class SearchScreenMemoryArgs(ToolArgsBase):
    query: str
    limit: int = Field(default=6, ge=1, le=15)


class DisableCameraEyesArgs(ToolArgsBase):
    reason: Optional[str] = Field(
        default=None,
        description="Краткая причина выключения (например, по просьбе игрока)",
    )


async def _handle_read_file(args: Dict[str, Any], _ctx: Any, _deps: ToolDeps) -> Dict[str, Any]:
    try:
        return await asyncio.to_thread(
            file_reader.read_text_file,
            require_str(args, "path"),
            offset=parse_int(args, "offset", 0),
            limit=parse_int(args, "limit", 400),
        )
    except file_reader.FileAccessError as exc:
        raise ToolError(str(exc)) from exc


async def _handle_list_dir(args: Dict[str, Any], _ctx: Any, _deps: ToolDeps) -> Dict[str, Any]:
    try:
        return await asyncio.to_thread(file_reader.list_directory, require_str(args, "path"))
    except file_reader.FileAccessError as exc:
        raise ToolError(str(exc)) from exc


async def _handle_system_info(_args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    snap = None
    svc = deps.resolve(deps.perception_provider)
    if svc is not None and hasattr(svc, "latest"):
        try:
            snap = svc.latest() or None
        except Exception:
            snap = None
    return await asyncio.to_thread(system_observer.get_system_info, perception_snapshot=snap)


async def _handle_screen_glance(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    va = deps.resolve(deps.vision_provider)
    if va is None:
        return {"available": False, "error": "Модуль зрения недоступен"}
    reason = str(args.get("reason") or "Взглянуть на экран")[:160]
    target = str(args.get("target") or "")[:32]
    started_mono = time.monotonic()
    try:
        req = va.request_glance(reason=reason, target=target, ttl_seconds=75.0)
    except Exception as exc:
        return {"available": False, "reason": str(exc)}
    res = await va.wait_for_glance_result(req["request_id"], timeout=32.0)
    if not (res and res.get("summary")) and getattr(va, "last_summary", None):
        updated_mono = float(getattr(va, "_last_updated_mono", 0.0) or 0.0)
        if updated_mono >= started_mono:
            res = {
                "summary": va.last_summary,
                "updated_at": va.last_updated,
                "model": getattr(va, "_last_model_used", None),
            }
    if res and res.get("summary"):
        return {
            "available": True,
            "summary": res.get("summary"),
            "updated_at": res.get("updated_at"),
            "model": res.get("model"),
        }
    return {
        "available": False,
        "queued": True,
        "note": "Запрос отправлен клиенту ПК, но свежий кадр пока не поступил",
    }


async def _handle_search_screen_memory(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    if deps.memory_store is None:
        raise ToolError("Хранилище памяти недоступно")
    query = require_str(args, "query")
    limit = max(1, min(parse_int(args, "limit", 6), 15))
    if hasattr(deps.memory_store, "search_screen_memory"):
        sessions = await deps.memory_store.search_screen_memory(query=query, limit=limit)
    else:
        sessions = []
    return {"sessions": sessions, "count": len(sessions)}


async def _handle_disable_camera_eyes(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    hub = deps.resolve(deps.emotion_hub_provider)
    reason = str(args.get("reason") or "player_request").strip()[:120] or "player_request"
    return await asyncio.to_thread(camera_privacy_tool.disable_camera_eyes, hub, reason=reason, actor="monika_tool")


class PerceptionToolset(BaseToolset):
    domain = "perception"

    def build_specs(self) -> List[ToolSpec]:
        d = self.domain
        return [
            ToolSpec(
                "read_file",
                d,
                "Прочитать фрагмент текстового файла проекта или дневника на сервере",
                _handle_read_file,
                ReadFileArgs,
                exfiltration_read=True,
                group="files",
            ),
            ToolSpec(
                "list_dir",
                d,
                "Показать содержимое каталога проекта или дневника на сервере",
                _handle_list_dir,
                ListDirArgs,
                exfiltration_read=True,
                group="files",
            ),
            ToolSpec(
                "system_info",
                d,
                "Узнать состояние ПК игрока (окно, CPU/RAM, батарея из телеметрии) и время сервера",
                _handle_system_info,
                EmptyArgs,
                group="core",
            ),
            ToolSpec(
                "request_screen_glance",
                d,
                "Попросить свежий взгляд на экран игрока (если включено зрение и выключен режим приватности), чтобы увидеть интерфейс или игру",
                _handle_screen_glance,
                RequestScreenGlanceArgs,
                group="screen",
            ),
            ToolSpec(
                "search_screen_memory",
                d,
                "Найти прошлые сессии активности за ПК и наблюдения с экрана по названию игры, сайта или теме",
                _handle_search_screen_memory,
                SearchScreenMemoryArgs,
                group="screen",
            ),
            ToolSpec(
                "disable_camera_eyes",
                d,
                "Мгновенно выключить веб-камеру и режим зрительного восприятия Моники ('Моника, закрой глазки / отвернись'). Только выключение - включить камеру через инструмент нельзя.",
                _handle_disable_camera_eyes,
                DisableCameraEyesArgs,
                group="camera",
            ),
        ]
