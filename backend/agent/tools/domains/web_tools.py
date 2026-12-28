"""Web search, safe URL fetch, weather, date context, and proactive feed history domain toolset."""
from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional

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
from backend.tools import weather_and_date, web_fetch, web_search


class SearchWebArgs(ToolArgsBase):
    query: str
    limit: int = Field(default=5, ge=1, le=10)


class FetchUrlArgs(ToolArgsBase):
    url: str
    max_chars: int = Field(default=3000, ge=200, le=8000)


class GetWeatherArgs(ToolArgsBase):
    city: Optional[str] = Field(default=None, description="Название города (если не указано - берётся город игрока)")


class EmptyArgs(ToolArgsBase):
    pass


class SearchFeedHistoryArgs(ToolArgsBase):
    query: str = Field(description="Ключевое слово или тема")
    limit: int = Field(default=8, ge=1, le=20)


async def _handle_search_web(args: Dict[str, Any], _ctx: Any, _deps: ToolDeps) -> Dict[str, Any]:
    try:
        results = await asyncio.to_thread(
            web_search.search_web,
            require_str(args, "query"),
            parse_int(args, "limit", 5),
        )
        return {"results": results}
    except web_search.SearchError as exc:
        raise ToolError(str(exc)) from exc


async def _handle_fetch_url(args: Dict[str, Any], _ctx: Any, _deps: ToolDeps) -> Dict[str, Any]:
    try:
        return await asyncio.to_thread(
            web_fetch.fetch_url,
            require_str(args, "url"),
            max_chars=parse_int(args, "max_chars", 3000),
        )
    except web_fetch.FetchError as exc:
        raise ToolError(str(exc)) from exc


async def _handle_get_weather(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    city = args.get("city")
    default_city = None
    if (not city or not str(city).strip()) and deps.memory_store is not None:
        try:
            core = await deps.memory_store.get_core_memory()
            default_city = (core.active_player_preferences or {}).get("geolocation")
        except Exception:
            default_city = None
    try:
        return await asyncio.to_thread(
            weather_and_date.get_weather,
            str(city).strip() if city else None,
            default_city,
        )
    except weather_and_date.WeatherError as exc:
        raise ToolError(str(exc)) from exc


async def _handle_get_date_context(_args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    core = await deps.memory_store.get_core_memory() if deps.memory_store is not None else None
    return weather_and_date.get_date_context(core_memory=core)


async def _handle_search_feed_history(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    ps = deps.resolve(deps.proactive_provider)
    fp = ps.get("feeds") if isinstance(ps, dict) else None
    if fp is None:
        return {"results": [], "count": 0}
    hits = await fp.search_feed_history(require_str(args, "query"), limit=parse_int(args, "limit", 8))
    return {"results": hits, "count": len(hits)}


class WebToolset(BaseToolset):
    domain = "web"

    def build_specs(self) -> List[ToolSpec]:
        return [
            ToolSpec(
                "search_web",
                self.domain,
                "Найти актуальную информацию, факты, игры или новости в интернете",
                _handle_search_web,
                SearchWebArgs,
                external_tainted=True,
                group="web",
            ),
            ToolSpec(
                "fetch_url",
                self.domain,
                "Безопасно прочитать текст публичной веб-страницы или статьи по http/https ссылке",
                _handle_fetch_url,
                FetchUrlArgs,
                exfiltration_read=True,
                external_tainted=True,
                group="web",
            ),
            ToolSpec(
                "get_weather",
                self.domain,
                "Узнать текущую реальную погоду в городе игрока или любом указанном городе",
                _handle_get_weather,
                GetWeatherArgs,
                group="core",
            ),
            ToolSpec(
                "get_date_context",
                self.domain,
                "Узнать точное текущее время, день недели, длительность и памятные даты отношений",
                _handle_get_date_context,
                EmptyArgs,
                group="core",
            ),
            ToolSpec(
                "search_feed_history",
                self.domain,
                "Найти показанные ранее Моникой материалы из фидов/новостей/видео/игр за последние 90 дней",
                _handle_search_feed_history,
                SearchFeedHistoryArgs,
                external_tainted=True,
                group="proactive",
            ),
        ]
