"""FastAPI router for `/api/mcp/*` Dashboard tab and fail-closed `POST /mcp/monika`."""
from __future__ import annotations

import hmac
import json
import os
import time
from typing import Any, Callable, Dict, Optional

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from backend.mcp.client import MCPClientError
from backend.mcp.registry import MCPRegistryError
from backend.mcp.security import (
    GuestModeBlockedError,
    HardDenyLockError,
    MCPSecurityError,
    SSRFValidationError,
    is_hard_denied,
)
from backend.mcp.server import McpServer


class AddServerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    server_id: str = Field(..., min_length=1, max_length=64)
    url: str = Field(..., min_length=4, max_length=512)
    name: Optional[str] = Field(default=None, max_length=80)
    token: Optional[str] = Field(default=None, max_length=512)
    auto_refresh: bool = True


class TestUrlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(..., min_length=4, max_length=512)
    token: Optional[str] = Field(default=None, max_length=512)


class ToggleServerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


class UpdatePermissionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    server_id: Optional[str] = Field(default=None, max_length=64)
    tool_name: Optional[str] = Field(default=None, max_length=128)
    mode: str = Field(..., min_length=1, max_length=24)


class TestToolRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    server_id: str = Field(..., min_length=1, max_length=64)
    tool_name: str = Field(..., min_length=1, max_length=128)
    arguments: Dict[str, Any] = Field(default_factory=dict)


class HITLDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    actor: str = Field(default="dashboard", max_length=32)
    reason: Optional[str] = Field(default=None, max_length=200)


class GroupPinRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    group: str = Field(..., min_length=1, max_length=64)
    pinned: Optional[bool] = None
    disabled: Optional[bool] = None


def _resolve_provider(provider: Any) -> Any:
    return provider() if callable(provider) else provider


def _extract_bearer(auth_header: Optional[str]) -> Optional[str]:
    if not auth_header:
        return None
    parts = auth_header.strip().split(" ", 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        val = parts[1].strip()
        return val or None
    return None


def mcp_router(
    mcp_registry_provider: Optional[Callable[[], Any]] = None,
    mcp_discovery_provider: Optional[Callable[[], Any]] = None,
    mcp_server_provider: Optional[Callable[[], Any]] = None,
    hitl_provider: Optional[Callable[[], Any]] = None,
) -> APIRouter:
    router = APIRouter(tags=["mcp"])
    fallback_server: Optional[McpServer] = None

    def _require_registry():
        reg = _resolve_provider(mcp_registry_provider)
        if reg is None:
            raise HTTPException(status_code=503, detail="MCPRegistry не инициализирован")
        return reg

    def _get_hitl():
        h = _resolve_provider(hitl_provider)
        if h is not None:
            return h
        reg = _resolve_provider(mcp_registry_provider)
        return getattr(reg, "hitl", None) if reg is not None else None

    def _get_server() -> McpServer:
        nonlocal fallback_server
        srv = _resolve_provider(mcp_server_provider)
        if srv is not None:
            return srv
        if fallback_server is None:
            fallback_server = McpServer(
                mcp_registry_provider=mcp_registry_provider,
            )
        return fallback_server

    @router.post("/mcp/monika")
    async def outbound_monika_mcp(request: Request):
        api_token = os.getenv("MONIKA_API_TOKEN", "").strip()
        if not api_token:
            return JSONResponse(
                status_code=503,
                content={"detail": "MONIKA_API_TOKEN is not configured; /mcp/monika is fail-closed"},
            )

        bearer = _extract_bearer(request.headers.get("authorization"))
        if not bearer:
            return JSONResponse(status_code=401, content={"detail": "Unauthorized"})

        debug_token = os.getenv("MONIKA_MCP_DEBUG_TOKEN", "").strip()
        x_debug = (request.headers.get("x-mcp-debug-token") or "").strip()

        is_api = hmac.compare_digest(bearer.encode("utf-8"), api_token.encode("utf-8"))
        is_debug_bearer = bool(debug_token) and hmac.compare_digest(
            bearer.encode("utf-8"), debug_token.encode("utf-8")
        )
        if not is_api and not is_debug_bearer:
            return JSONResponse(status_code=401, content={"detail": "Unauthorized"})

        debug_authorized = bool(
            is_debug_bearer
            or (is_api and debug_token and x_debug and hmac.compare_digest(x_debug.encode("utf-8"), debug_token.encode("utf-8")))
        )

        try:
            payload = await request.json()
        except Exception:
            return JSONResponse(
                status_code=400,
                content={"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
            )

        srv = _get_server()
        if isinstance(payload, list):
            results = []
            for item in payload:
                if not isinstance(item, dict):
                    results.append({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}})
                else:
                    res = await srv.handle_async(item, debug_authorized=debug_authorized)
                    if res is not None:
                        results.append(res)
            if not results:
                return Response(status_code=202)
            return JSONResponse(content=results)

        if not isinstance(payload, dict):
            return JSONResponse(
                status_code=400,
                content={"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}},
            )

        res = await srv.handle_async(payload, debug_authorized=debug_authorized)
        if res is None:
            return Response(status_code=202)
        return JSONResponse(content=res)

    @router.get("/api/mcp/status")
    async def mcp_status():
        reg = _resolve_provider(mcp_registry_provider)
        disc = _resolve_provider(mcp_discovery_provider)
        hitl = _get_hitl()
        if reg is None:
            return {
                "status": "unavailable",
                "enabled": False,
                "servers": [],
                "groups": {},
                "hitl_pending_count": 0,
            }
        ps = getattr(reg, "privacy_state", None)
        guest = bool(ps.guest_mode) if ps is not None and hasattr(ps, "guest_mode") else False
        return {
            "status": "ok",
            "enabled": bool(reg.is_enabled()),
            "guest_mode": guest,
            "servers": reg.describe_servers(),
            "groups": disc.groups_status() if disc is not None else {},
            "hitl_pending_count": len(hitl.list_pending()) if hitl is not None else 0,
            "cache": reg.cache.stats(),
        }

    @router.get("/api/mcp/servers")
    async def list_mcp_servers():
        reg = _require_registry()
        return {"status": "ok", "enabled": reg.is_enabled(), "servers": reg.describe_servers()}

    @router.post("/api/mcp/servers")
    async def add_mcp_server(req: AddServerRequest):
        reg = _require_registry()
        try:
            res = await reg.add_custom_server(
                req.server_id,
                req.url,
                name=req.name,
                token=req.token,
                auto_refresh=req.auto_refresh,
            )
            return {"status": "ok", **res}
        except HardDenyLockError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except SSRFValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except MCPSecurityError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except MCPRegistryError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.delete("/api/mcp/servers/{server_id}")
    async def delete_mcp_server(server_id: str):
        reg = _require_registry()
        if not reg.remove_server(server_id):
            raise HTTPException(status_code=404, detail="MCP-сервер не найден")
        return {"status": "ok", "removed": server_id}

    @router.post("/api/mcp/servers/{server_id}/toggle")
    async def toggle_mcp_server(server_id: str, req: ToggleServerRequest):
        reg = _require_registry()
        try:
            entry = reg.toggle_server(server_id, req.enabled)
            return {"status": "ok", "server_id": entry.server_id, "enabled": entry.enabled}
        except HardDenyLockError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except MCPRegistryError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @router.post("/api/mcp/servers/{server_id}/refresh")
    async def refresh_mcp_server(server_id: str):
        reg = _require_registry()
        try:
            tools = await reg.refresh_tools(server_id)
            return {"status": "ok", "server_id": server_id, "tools_count": len(tools)}
        except MCPRegistryError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except MCPClientError as exc:
            raise HTTPException(status_code=502, detail=str(exc))

    @router.post("/api/mcp/servers/test")
    async def test_mcp_url(req: TestUrlRequest):
        reg = _require_registry()
        try:
            res = await reg.test_url(req.url, token=req.token)
            return {"status": "ok", **res}
        except HardDenyLockError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except SSRFValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except MCPSecurityError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except MCPClientError as exc:
            raise HTTPException(status_code=502, detail=str(exc))

    @router.get("/api/mcp/tools")
    async def list_mcp_tools(server_id: Optional[str] = Query(default=None)):
        reg = _require_registry()
        tools = reg.list_tools_metadata(server_id=server_id)
        return {"status": "ok", "count": len(tools), "tools": tools}

    @router.post("/api/mcp/permissions")
    async def update_permission(req: UpdatePermissionRequest):
        reg = _require_registry()
        if not req.server_id or not req.tool_name:
            raise HTTPException(status_code=400, detail="server_id и tool_name обязательны")
        try:
            mode = reg.set_tool_permission(req.server_id, req.tool_name, req.mode)
            return {"status": "ok", "server_id": req.server_id, "tool_name": req.tool_name, "mode": mode}
        except HardDenyLockError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/api/mcp/servers/{server_id}/tools/{tool_name}/permission")
    async def update_permission_path(server_id: str, tool_name: str, req: UpdatePermissionRequest):
        reg = _require_registry()
        try:
            mode = reg.set_tool_permission(server_id, tool_name, req.mode)
            return {"status": "ok", "server_id": server_id, "tool_name": tool_name, "mode": mode}
        except HardDenyLockError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/api/mcp/tools/test")
    async def test_mcp_tool(req: TestToolRequest):
        reg = _require_registry()
        if is_hard_denied(req.server_id, req.tool_name):
            raise HTTPException(status_code=403, detail="Инструмент заблокирован политикой Hard-Deny")
        tools = reg.list_tools_metadata(server_id=req.server_id)
        meta = next((t for t in tools if t["tool_name"] == req.tool_name), None)
        if meta is not None and not meta.get("read_only"):
            raise HTTPException(
                status_code=403,
                detail="Кнопка теста из Dashboard разрешена только для read-only инструментов",
            )
        started = time.perf_counter()
        try:
            res = await reg.execute_tool(
                req.server_id,
                req.tool_name,
                req.arguments,
                channel="dashboard",
                skip_cache=True,
            )
        except GuestModeBlockedError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except HardDenyLockError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except MCPSecurityError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except MCPRegistryError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

        elapsed = round((time.perf_counter() - started) * 1000.0, 2)
        return {
            "status": "ok" if res.get("ok") else "error",
            "latency_ms": res.get("latency_ms", elapsed),
            "fenced_preview": res.get("fenced_text", ""),
            "tainted": bool(res.get("tainted")),
            "injection_hits": res.get("injection_hits", []),
            "raw_json": json.dumps(res.get("data", res), ensure_ascii=False, indent=2),
            "result": res,
        }

    @router.get("/api/mcp/hitl")
    async def list_hitl(channel: Optional[str] = Query(default=None)):
        hitl = _get_hitl()
        if hitl is None:
            return {"status": "ok", "pending": []}
        return {"status": "ok", "pending": hitl.list_pending(channel=channel)}

    @router.post("/api/mcp/hitl/{request_id}/approve")
    async def approve_hitl(request_id: str, req: Optional[HITLDecisionRequest] = None):
        hitl = _get_hitl()
        if hitl is None:
            raise HTTPException(status_code=503, detail="HITL менеджер недоступен")
        actor = req.actor if req else "dashboard"
        try:
            item = hitl.approve(request_id, actor=actor)
            return {"status": "ok", "request": item}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except TimeoutError as exc:
            raise HTTPException(status_code=410, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @router.post("/api/mcp/hitl/{request_id}/reject")
    async def reject_hitl(request_id: str, req: Optional[HITLDecisionRequest] = None):
        hitl = _get_hitl()
        if hitl is None:
            raise HTTPException(status_code=503, detail="HITL менеджер недоступен")
        actor = req.actor if req else "dashboard"
        reason = req.reason if req else None
        try:
            item = hitl.reject(request_id, actor=actor, reason=reason)
            return {"status": "ok", "request": item}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @router.get("/api/mcp/groups")
    async def list_groups():
        disc = _resolve_provider(mcp_discovery_provider)
        if disc is None:
            return {"status": "unavailable", "groups": {}}
        return {"status": "ok", **disc.groups_status()}

    @router.post("/api/mcp/groups/pin")
    async def pin_group(req: GroupPinRequest):
        disc = _resolve_provider(mcp_discovery_provider)
        if disc is None:
            raise HTTPException(status_code=503, detail="LazyToolDiscovery не инициализирован")
        if req.pinned is not None:
            disc.pin_group(req.group, req.pinned)
        if req.disabled is not None:
            disc.disable_group(req.group, req.disabled)
        return {"status": "ok", **disc.groups_status()}

    @router.get("/api/mcp/ide-config")
    async def ide_config(request: Request):
        reg = _require_registry()
        host = request.headers.get("host") or "127.0.0.1:23333"
        scheme = request.url.scheme or "http"
        monika_url = f"{scheme}://{host}/mcp/monika"
        return {"status": "ok", "config": reg.build_ide_mcp_config(monika_url=monika_url)}

    return router
