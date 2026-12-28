"""Static BC-5 MCP bridge (search_mcp_tools, call_mcp_tool), discover_tools, and SmartHome/HA domain toolset."""
from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional, Tuple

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
from backend.agent.tools.policies import (
    TOOL_GROUPS,
    evaluate_proactive_tool_access,
    find_android_protected_ha_domain,
    parse_mcp_tool_name,
    resolve_turn_meta,
)
from backend.security.action_log import log_action
from backend.security.guard import ALLOWED_ACTIONS

for _prof_actions in ALLOWED_ACTIONS.values():
    _prof_actions.add("search_mcp_tools")
    _prof_actions.add("call_mcp_tool")


class SearchMcpToolsArgs(ToolArgsBase):
    query: str = Field(default="", description="Ключевое слово, тема или название домашнего сервиса")
    server_id: Optional[str] = Field(default=None, description="Необязательный фильтр по серверу (jellyfin, obsidian, planka и т.д.)")
    limit: int = Field(default=15, ge=1, le=30)


class CallMcpToolArgs(ToolArgsBase):
    server_id: Optional[str] = Field(default=None, description="ID MCP-сервера (если не передан full_name)")
    tool_name: Optional[str] = Field(default=None, description="Имя инструмента на сервере или полное имя mcp__server__tool")
    full_name: Optional[str] = Field(default=None, description="Полное OpenAI-имя инструмента (mcp__server__tool)")
    arguments: Dict[str, Any] = Field(default_factory=dict, description="Аргументы вызова MCP-инструмента")
    idempotency_key: Optional[str] = None
    hitl_request_id: Optional[str] = None


class DiscoverToolsArgs(ToolArgsBase):
    query: Optional[str] = Field(default="", description="Ключевое слово или задача")
    group: Optional[str] = Field(default=None, description="Необязательная группа (core, memory, notes, reminders, web, files, screen, smarthome, recipes, mcp)")


class HaListDevicesArgs(ToolArgsBase):
    domain: Optional[str] = Field(default=None, description="Необязательный фильтр домена (light, switch, climate, media_player, sensor, person, scene)")
    area: Optional[str] = Field(default=None, description="Необязательный фильтр по названию комнаты или устройства")


class HaEntityArgs(ToolArgsBase):
    entity_id: str


class HaControlDeviceArgs(ToolArgsBase):
    entity_id: str
    action: Literal[
        "turn_on", "turn_off", "toggle", "set_temperature", "media_play_pause",
        "media_pause", "media_play", "media_next_track", "volume_set", "play_media", "tts_say",
    ]
    brightness_pct: Optional[int] = Field(default=None, ge=0, description="Яркость в процентах 0-100 (или 0-255, нормализуется в сервисе)")
    brightness: Optional[int] = Field(default=None, ge=0, le=255)
    rgb_color: Optional[List[int]] = Field(default=None, min_length=3, max_length=3)
    temperature: Optional[float] = None
    volume_level: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    media_content_id: Optional[str] = Field(default=None, description="Текст для озвучки Алисой или ID/URL медиа")
    media_content_type: Optional[str] = Field(default=None, description="Для озвучки на Яндекс Станции: text (сказать вслух), dialog или command")
    idempotency_key: Optional[str] = None


class HaCameraSnapshotArgs(ToolArgsBase):
    entity_id: str
    question: Optional[str] = None


class CapabilitySearchArgs(ToolArgsBase):
    query: Optional[str] = ""


class CapabilityCallArgs(ToolArgsBase):
    name: str
    args: Optional[Dict[str, Any]] = None
    idempotency_key: Optional[str] = None


def _check_smarthome(_ctx: Any, deps: ToolDeps) -> Tuple[bool, str]:
    if not deps.is_smarthome_enabled():
        return False, "smarthome_disabled"
    return True, "ok"


def _check_mcp_enabled(_ctx: Any, deps: ToolDeps) -> Tuple[bool, str]:
    reg = deps.mcp_registry
    if reg is None or not getattr(reg, "is_enabled", lambda: False)():
        return False, "mcp_disabled"
    return True, "ok"


def _get_mcp_schema(reg: Any, server_id: str, tool_name: str) -> Dict[str, Any]:
    entry = reg.get_server(server_id) if hasattr(reg, "get_server") else None
    raw = next((t for t in (getattr(entry, "tools", None) or []) if t.get("name") == tool_name), None)
    if isinstance(raw, dict) and isinstance(raw.get("inputSchema"), dict):
        return raw["inputSchema"]
    return {"type": "object", "properties": {}}


async def _handle_search_mcp_tools(args: Dict[str, Any], ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    from backend.mcp.lazy_discovery import _FRIENDLY_SERVICE_LABELS, _match_topic_groups_for_query, matches_discovery_query

    reg = deps.mcp_registry
    if reg is None or not getattr(reg, "is_enabled", lambda: False)():
        return {"count": 0, "servers": [], "tools": []}

    meta = resolve_turn_meta(ctx, deps.privacy_state)
    q = str(args.get("query") or "").strip().lower()
    sid_filter = str(args.get("server_id") or "").strip().lower() or None
    limit = max(1, min(30, parse_int(args, "limit", 15)))
    topic_groups = _match_topic_groups_for_query(q)
    is_proactive = meta.channel == "proactive" or meta.mode == "proactive"
    sh_on = deps.is_smarthome_enabled()

    matches: List[Dict[str, Any]] = []
    servers_seen: List[str] = []
    for item in reg.list_tools_metadata(server_id=sid_filter):
        sid = str(item.get("server_id") or "")
        tname = str(item.get("tool_name") or "")
        full_name = str(item.get("openai_name") or "")
        if not full_name or item.get("guest_blocked") or item.get("permission") in ("deny", "hard_deny"):
            continue
        if is_proactive:
            ok, _ = evaluate_proactive_tool_access(
                full_name,
                tool_meta=item,
                server_id=sid,
                permission=item.get("permission"),
                guest_mode=meta.guest_mode,
                privacy_shield=meta.privacy_shield,
                tainted=meta.tainted,
                injection_detected=meta.injection_detected,
                sensitive_archive_read=meta.sensitive_archive_read,
                smarthome_enabled=sh_on,
            )
            if not ok:
                continue
        friendly = _FRIENDLY_SERVICE_LABELS.get(sid.lower(), sid)
        hay = f"{sid} {tname} {full_name} {item.get('description', '')} {friendly}"
        if q and not matches_discovery_query(q, hay, group_id=sid, topic_groups=topic_groups):
            continue
        if sid not in servers_seen:
            servers_seen.append(sid)
        matches.append({
            "server_id": sid,
            "tool_name": tname,
            "openai_name": full_name,
            "description": str(item.get("description") or ""),
            "permission": item.get("permission", "auto"),
            "read_only": bool(item.get("read_only", False)),
            "parameters": _get_mcp_schema(reg, sid, tname),
        })
        if len(matches) >= limit:
            break
    return {"count": len(matches), "servers": sorted(servers_seen), "tools": matches}


async def _handle_call_mcp_tool(args: Dict[str, Any], ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    reg = deps.mcp_registry
    if reg is None or not getattr(reg, "is_enabled", lambda: False)():
        raise ToolError("Подсистема MCP сейчас выключена или недоступна")

    meta = resolve_turn_meta(ctx, deps.privacy_state)
    full_name = str(args.get("full_name") or "").strip()
    server_id = str(args.get("server_id") or "").strip()
    tool_name = str(args.get("tool_name") or "").strip()
    call_args = args.get("arguments")
    if call_args is not None and not isinstance(call_args, dict):
        raise ToolError("Параметр 'arguments' должен быть объектом")

    if full_name and (not server_id or not tool_name):
        resolved = reg.resolve_full_name(full_name) if hasattr(reg, "resolve_full_name") else None
        if resolved is not None:
            server_id, tool_name = resolved
        else:
            server_id, tool_name = parse_mcp_tool_name(full_name, server_id=server_id or None)
    elif tool_name and not server_id:
        resolved = reg.resolve_full_name(tool_name) if hasattr(reg, "resolve_full_name") else None
        if resolved is not None:
            server_id, tool_name = resolved
        else:
            server_id, tool_name = parse_mcp_tool_name(tool_name)

    if not server_id or not tool_name:
        raise ToolError("Необходимо указать server_id и tool_name (или full_name)")

    return await reg.execute_tool(
        server_id,
        tool_name,
        dict(call_args or {}),
        channel=meta.channel,
        idempotency_key=args.get("idempotency_key"),
        hitl_approved=meta.hitl_approved,
        hitl_request_id=args.get("hitl_request_id"),
        nonce=meta.nonce,
    )


async def _handle_discover_tools(args: Dict[str, Any], ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    from backend.mcp.lazy_discovery import _match_topic_groups_for_query, matches_discovery_query

    meta = resolve_turn_meta(ctx, deps.privacy_state)
    q = str(args.get("query") or "").strip().lower()
    grp = str(args.get("group") or "").strip().lower() or None
    topic_groups = _match_topic_groups_for_query(q)
    is_proactive = meta.channel == "proactive" or meta.mode == "proactive"
    sh_on = deps.is_smarthome_enabled()

    matches: List[Dict[str, Any]] = []
    seen: set[str] = set()
    fallback: List[Dict[str, Any]] = []

    for gname, members in TOOL_GROUPS.items():
        if grp and grp != gname.lower():
            continue
        for tname in members:
            if tname in seen:
                continue
            if is_proactive:
                ok, _ = evaluate_proactive_tool_access(
                    tname,
                    guest_mode=meta.guest_mode,
                    privacy_shield=meta.privacy_shield,
                    tainted=meta.tainted,
                    injection_detected=meta.injection_detected,
                    sensitive_archive_read=meta.sensitive_archive_read,
                    smarthome_enabled=sh_on,
                )
                if not ok:
                    continue
            allowed = bool(deps.guard.is_allowed(tname)) if deps.guard is not None else True
            entry = {"name": tname, "group": gname, "allowed": allowed}
            if grp and grp != "mcp":
                fallback.append(entry)
            if matches_discovery_query(q, f"{gname} {tname}", group_id=gname, topic_groups=topic_groups):
                seen.add(tname)
                matches.append(entry)

    if deps.mcp_registry is not None and getattr(deps.mcp_registry, "is_enabled", lambda: False)():
        mcp_res = await _handle_search_mcp_tools({"query": q, "server_id": None if grp in (None, "mcp") else grp, "limit": 30}, ctx, deps)
        for item in mcp_res.get("tools") or []:
            full = str(item.get("openai_name") or "")
            if full and full not in seen:
                seen.add(full)
                matches.append({"name": full, "group": item["server_id"], "source": "mcp", "description": item["description"], "allowed": True})

    if not matches and grp and grp != "mcp" and fallback:
        matches = fallback

    sh = deps.resolve(deps.smarthome_provider)
    if not is_proactive and sh is not None and getattr(sh, "enabled", False) and hasattr(sh, "gateway") and hasattr(sh.gateway, "search"):
        for cap in sh.gateway.search(q):
            matches.append({"name": cap.get("name"), "group": "mcp", "description": cap.get("description", ""), "allowed": True})

    return {"count": len(matches), "groups": sorted(TOOL_GROUPS.keys()), "tools": matches[:30]}


def _enforce_android_ha_guard(name: str, args: Dict[str, Any], ctx: Any, deps: ToolDeps, sh: Any) -> None:
    meta = resolve_turn_meta(ctx, deps.privacy_state)
    if meta.channel != "android_screen" or not (meta.desk_mode or meta.screen_locked or meta.ingress_mode == "wan"):
        return
    dom = find_android_protected_ha_domain(name, args, sh)
    if dom:
        log_action("phone", "phone.tool.ha_blocked", status="denied", actor="monika", details={"tool": name, "domain": dom})
        raise ToolError(f"Управление защищённым доменом '{dom}' запрещено в режиме Android Smart Screen.")


def _require_smarthome(deps: ToolDeps) -> Any:
    sh = deps.resolve(deps.smarthome_provider)
    if sh is None or not getattr(sh, "enabled", False):
        raise ToolError("Интеграция Home Assistant сейчас выключена или не настроена")
    return sh


async def _handle_ha_list(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    sh = _require_smarthome(deps)
    items = sh.list_devices(domain=args.get("domain"), area=args.get("area"))
    return {"devices": items[:60], "count": len(items)}


async def _handle_ha_state(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    sh = _require_smarthome(deps)
    return await sh.get_state(require_str(args, "entity_id"))


async def _handle_ha_control(args: Dict[str, Any], ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    sh = _require_smarthome(deps)
    _enforce_android_ha_guard("ha_control_device", args, ctx, deps, sh)
    return await sh.call_service(
        require_str(args, "entity_id"),
        require_str(args, "action"),
        params={k: args.get(k) for k in ("brightness_pct", "brightness", "rgb_color", "temperature", "volume_level", "media_content_id", "media_content_type")},
        idempotency_key=args.get("idempotency_key"),
    )


async def _handle_ha_scene(args: Dict[str, Any], ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    sh = _require_smarthome(deps)
    _enforce_android_ha_guard("ha_activate_scene", args, ctx, deps, sh)
    return await sh.call_service(require_str(args, "entity_id"), "turn_on")


async def _handle_ha_camera(args: Dict[str, Any], ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    sh = _require_smarthome(deps)
    _enforce_android_ha_guard("ha_camera_snapshot", args, ctx, deps, sh)
    return await sh.analyze_camera_snapshot(require_str(args, "entity_id"), question=args.get("question"))


async def _handle_cap_search(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    sh = _require_smarthome(deps)
    return {"capabilities": sh.gateway.search(str(args.get("query") or ""))}


async def _handle_cap_call(args: Dict[str, Any], ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    sh = _require_smarthome(deps)
    _enforce_android_ha_guard("capability_call", args, ctx, deps, sh)
    return await sh.gateway.call(require_str(args, "name"), args.get("args") or {}, idempotency_key=args.get("idempotency_key"))


class McpBridgeToolset(BaseToolset):
    domain = "mcp_bridge"

    def build_specs(self) -> List[ToolSpec]:
        d = self.domain
        return [
            ToolSpec("search_mcp_tools", d, "Найти подключённые MCP-инструменты домашней сети (медиа, заметки, задачи, архивы) по запросу и получить их схемы параметров", _handle_search_mcp_tools, SearchMcpToolsArgs, check_fn=_check_mcp_enabled, group="mcp"),
            ToolSpec("call_mcp_tool", d, "Вызвать подключённый MCP-инструмент, найденный через search_mcp_tools (передай server_id + tool_name или full_name и arguments)", _handle_call_mcp_tool, CallMcpToolArgs, check_fn=_check_mcp_enabled, read_only=False, external_tainted=True, group="mcp"),
            ToolSpec("discover_tools", d, "Найти доступные встроенные группы инструментов или возможности MCP/умного дома по ключевым словам", _handle_discover_tools, DiscoverToolsArgs, group="core"),
            ToolSpec("ha_list_devices", d, "Показать список доступных устройств умного дома Home Assistant (состояния и права)", _handle_ha_list, HaListDevicesArgs, group="smarthome"),
            ToolSpec("ha_get_state", d, "Узнать детальное состояние и атрибуты конкретного устройства или датчика Home Assistant", _handle_ha_state, HaEntityArgs, group="smarthome"),
            ToolSpec("ha_control_device", d, "Управлять устройством Home Assistant (свет, розетка, климат, медиаплеер или речь на Яндекс Станции/Алисе)", _handle_ha_control, HaControlDeviceArgs, read_only=False, mutating=True, group="smarthome"),
            ToolSpec("ha_activate_scene", d, "Активировать сцену или скрипт Home Assistant (scene.* или script.*)", _handle_ha_scene, HaEntityArgs, read_only=False, mutating=True, group="smarthome"),
            ToolSpec("ha_camera_snapshot", d, "Посмотреть текстовое описание кадра с разрешённой камеры Home Assistant через VisionAnalyzer", _handle_ha_camera, HaCameraSnapshotArgs, read_only=False, mutating=True, group="smarthome"),
            ToolSpec("capability_search", d, "Найти дополнительные возможности шлюза умного дома/MCP по запросу", _handle_cap_search, CapabilitySearchArgs, group="smarthome"),
            ToolSpec("capability_call", d, "Вызвать возможность, найденную через capability_search", _handle_cap_call, CapabilityCallArgs, read_only=False, mutating=True, external_tainted=True, group="smarthome"),
        ]
