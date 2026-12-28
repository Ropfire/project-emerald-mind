"""Async Streamable HTTP / SSE MCP client via httpx with strict SSRF & no-redirect policy."""
from __future__ import annotations

import json
import uuid
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Union

import httpx

from backend.mcp.security import validate_mcp_url

PROTOCOL_VERSION = "2025-03-26"


class MCPClientError(Exception):
    """Base MCP transport or protocol error."""


class MCPTimeoutError(MCPClientError):
    """Raised when an MCP request exceeds the 8-10s timeout."""


class MCPRedirectError(MCPClientError):
    """Raised when an MCP server returns an HTTP redirect (blocked by follow_redirects=False)."""


class MCPAuthError(MCPClientError):
    """Raised on HTTP 401/403 from an MCP server."""


def parse_sse_jsonrpc(raw_text: str) -> Dict[str, Any]:
    """Parse Streamable HTTP SSE stream (`text/event-stream`) and extract the JSON-RPC message."""
    data_lines: List[str] = []
    candidates: List[Dict[str, Any]] = []

    def _flush() -> None:
        if not data_lines:
            return
        payload = "\n".join(data_lines).strip()
        data_lines.clear()
        if not payload or payload == "[DONE]":
            return
        try:
            obj = json.loads(payload)
            if isinstance(obj, dict):
                candidates.append(obj)
        except ValueError:
            pass

    for line in (raw_text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            _flush()
            continue
        if stripped.startswith(":"):
            continue
        if stripped.startswith("data:"):
            data_lines.append(stripped[5:].lstrip())
    _flush()

    if not candidates:
        raise MCPClientError("Пустой или некорректный SSE-ответ от MCP-сервера")
    for item in reversed(candidates):
        if "result" in item or "error" in item:
            return item
    return candidates[-1]


class MCPClient:
    """Async MCP Streamable HTTP / SSE client (`follow_redirects=False`, 8-10s timeout)."""

    def __init__(
        self,
        *,
        timeout_seconds: float = 9.0,
        transport_factory: Optional[Callable[[str], httpx.AsyncBaseTransport]] = None,
        allow_lan: bool = True,
        allow_loopback: bool = False,
        allowed_lan_hosts: Optional[Iterable[str]] = None,
        resolver: Optional[Callable[[str, int], Sequence[Any]]] = None,
    ) -> None:
        self.timeout_seconds = max(1.0, min(15.0, float(timeout_seconds)))
        self._transport_factory = transport_factory
        self.allow_lan = bool(allow_lan)
        self.allow_loopback = bool(allow_loopback)
        self.allowed_lan_hosts = list(allowed_lan_hosts) if allowed_lan_hosts is not None else None
        self._resolver = resolver
        self._sessions: Dict[str, str] = {}

    def validate_url(self, url: str, *, allow_loopback: Optional[bool] = None) -> str:
        eff_loopback = self.allow_loopback if allow_loopback is None else bool(allow_loopback)
        return validate_mcp_url(
            url,
            allow_lan=self.allow_lan,
            allow_loopback=eff_loopback,
            allowed_lan_hosts=self.allowed_lan_hosts,
            resolver=self._resolver,
        )

    async def rpc_call(
        self,
        url: str,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        token: Optional[str] = None,
        request_id: Optional[Union[str, int]] = None,
        allow_loopback: Optional[bool] = None,
    ) -> Dict[str, Any]:
        safe_url = self.validate_url(url, allow_loopback=allow_loopback)
        rpc_id = request_id if request_id is not None else uuid.uuid4().hex[:12]
        body: Dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "method": method,
        }
        if params is not None:
            body["params"] = params

        headers: Dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "MonikaAIAgent-MCP/1.0",
        }
        if token and str(token).strip():
            headers["Authorization"] = f"Bearer {str(token).strip()}"
        session_id = self._sessions.get(safe_url)
        if session_id:
            headers["Mcp-Session-Id"] = session_id

        transport = self._transport_factory(safe_url) if self._transport_factory is not None else None
        client_kwargs: Dict[str, Any] = {
            "timeout": httpx.Timeout(self.timeout_seconds),
            "follow_redirects": False,
        }
        if transport is not None:
            client_kwargs["transport"] = transport

        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                resp = await client.post(safe_url, json=body, headers=headers)
        except httpx.TimeoutException as exc:
            raise MCPTimeoutError(f"Таймаут MCP-запроса ({self.timeout_seconds:.1f}s)") from exc
        except httpx.HTTPError as exc:
            raise MCPClientError(f"Ошибка сети MCP: {type(exc).__name__}") from exc

        if resp.status_code in (301, 302, 303, 307, 308):
            raise MCPRedirectError(f"Редирект отклонён политикой безопасности (HTTP {resp.status_code})")
        if resp.status_code in (401, 403):
            raise MCPAuthError(f"Доступ отклонён MCP-сервером (HTTP {resp.status_code})")
        if resp.status_code >= 400:
            raise MCPClientError(f"MCP-сервер вернул HTTP {resp.status_code}")

        new_sid = resp.headers.get("mcp-session-id")
        if new_sid:
            self._sessions[safe_url] = new_sid.strip()

        ctype = (resp.headers.get("content-type") or "").lower()
        if "text/event-stream" in ctype or resp.text.lstrip().startswith("data:") or resp.text.lstrip().startswith("event:"):
            parsed = parse_sse_jsonrpc(resp.text)
        else:
            try:
                parsed = resp.json()
            except ValueError as exc:
                raise MCPClientError("Некорректный JSON-ответ от MCP-сервера") from exc

        if not isinstance(parsed, dict):
            raise MCPClientError("Ответ MCP должен быть JSON-объектом")
        if "error" in parsed and parsed["error"] is not None:
            err = parsed["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise MCPClientError(f"Ошибка MCP: {msg}")
        return parsed.get("result") if isinstance(parsed.get("result"), dict) else {"value": parsed.get("result")}

    async def initialize(
        self,
        url: str,
        *,
        token: Optional[str] = None,
        allow_loopback: Optional[bool] = None,
    ) -> Dict[str, Any]:
        return await self.rpc_call(
            url,
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "monika-ai-agent", "version": "1.0.0"},
            },
            token=token,
            allow_loopback=allow_loopback,
        )

    async def list_tools(
        self,
        url: str,
        *,
        token: Optional[str] = None,
        allow_loopback: Optional[bool] = None,
    ) -> List[Dict[str, Any]]:
        res = await self.rpc_call(
            url,
            "tools/list",
            {},
            token=token,
            allow_loopback=allow_loopback,
        )
        tools = res.get("tools") if isinstance(res, dict) else None
        if not isinstance(tools, list):
            return []
        return [t for t in tools if isinstance(t, dict) and t.get("name")]

    async def call_tool(
        self,
        url: str,
        tool_name: str,
        arguments: Optional[Dict[str, Any]] = None,
        *,
        token: Optional[str] = None,
        allow_loopback: Optional[bool] = None,
    ) -> Dict[str, Any]:
        return await self.rpc_call(
            url,
            "tools/call",
            {"name": tool_name, "arguments": arguments or {}},
            token=token,
            allow_loopback=allow_loopback,
        )

    async def ping(
        self,
        url: str,
        *,
        token: Optional[str] = None,
        allow_loopback: Optional[bool] = None,
    ) -> bool:
        await self.rpc_call(url, "ping", {}, token=token, allow_loopback=allow_loopback)
        return True
