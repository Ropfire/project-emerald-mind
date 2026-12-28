"""Static registry of built-in deterministic Python recipe handlers (no dynamic imports)."""
from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable, Dict, Iterable

HandlerFn = Callable[..., Awaitable[Dict[str, Any]]]


async def daily_briefing_collect(
    args: Dict[str, Any],
    *,
    tool_registry: Any,
    allowed_tools: Iterable[str],
) -> Dict[str, Any]:
    """Collect date, weather, pending reminders, and optional SmartHome state in parallel."""
    allowed = set(allowed_tools or [])
    tasks: Dict[str, Awaitable[Any]] = {}

    if "get_date_context" in allowed:
        tasks["date_context"] = tool_registry.execute("get_date_context", {})
    if "get_weather" in allowed:
        city = str((args or {}).get("city") or "").strip()
        w_args = {"city": city} if city else {}
        tasks["weather"] = tool_registry.execute("get_weather", w_args)
    if "list_reminders" in allowed:
        tasks["reminders"] = tool_registry.execute("list_reminders", {"status": "pending", "limit": 10})
    if "ha_list_devices" in allowed:
        sh_provider = getattr(tool_registry, "smarthome_provider", None)
        sh = sh_provider() if callable(sh_provider) else None
        if sh is not None and getattr(sh, "enabled", False):
            tasks["smarthome"] = tool_registry.execute("ha_list_devices", {})

    if not tasks:
        return {"collected": {}, "errors": {}}

    keys = list(tasks.keys())
    raw_results = await asyncio.gather(*(tasks[k] for k in keys), return_exceptions=True)

    collected: Dict[str, Any] = {}
    errors: Dict[str, str] = {}
    for k, res in zip(keys, raw_results):
        if isinstance(res, Exception):
            errors[k] = str(res)
        else:
            collected[k] = res
    return {"collected": collected, "errors": errors}


BUILTIN_HANDLERS: Dict[str, HandlerFn] = {
    "daily_briefing_collect": daily_briefing_collect,
}
