"""MCP server (stdio + async Streamable HTTP) exposing the shared validated tool registry."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from backend.agent.tools import ToolDeps, ToolError, ToolRouter
from backend.config import config
from backend.diagnostics.redactor import SecretRedactor
from backend.security.action_log import get_action_logger, log_action
from backend.security.guard import default_guard

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "mcp-mas-embodiment", "version": "0.2.0"}


def build_registry() -> ToolRouter:
    notes = Path(config.memory.get_resolved_diary_dir()) / "notes"
    return ToolRouter.build_default(ToolDeps(guard=default_guard(), notes_dir=notes))


_DEBUG_SNAPSHOT_TOOL = {
    "name": "monika_debug_snapshot",
    "description": (
        "Read-only redacted diagnostics snapshot (recent actions.log errors, recipes, "
        "VoiceService state, inbound MCP & Circuit Breaker status) gated by MONIKA_MCP_DEBUG_TOKEN."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "errors_limit": {"type": "integer", "minimum": 1, "maximum": 50},
        },
    },
}


class McpServer:
    def __init__(
        self,
        registry: Optional[ToolRouter] = None,
        *,
        recipe_provider: Optional[Callable[[], Any]] = None,
        voice_provider: Optional[Callable[[], Any]] = None,
        mcp_registry_provider: Optional[Callable[[], Any]] = None,
        action_logger_provider: Optional[Callable[[], Any]] = None,
    ) -> None:
        self.registry = registry or build_registry()
        self.recipe_provider = recipe_provider
        self.voice_provider = voice_provider
        self.mcp_registry_provider = mcp_registry_provider
        self.action_logger_provider = action_logger_provider

    def _audit_rpc(self, request_id: Any, method: Optional[str], params: Any, *, debug_authorized: bool = False) -> None:
        try:
            log_action(
                "mcp",
                f"mcp.{method or 'unknown'}",
                actor="mcp_debug" if debug_authorized else "mcp",
                details={
                    "rpc_id": request_id,
                    "tool": params.get("name") if isinstance(params, dict) else None,
                    "debug_authorized": debug_authorized,
                },
            )
        except Exception:
            pass

    def handle(self, request: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Synchronous JSON-RPC entrypoint preserved for `stdio` `serve()`."""
        method = request.get("method")
        if method == "tools/call":
            return asyncio.run(self.handle_async(request, debug_authorized=False))
        return self._handle_sync_only(request, debug_authorized=False)

    def _handle_sync_only(
        self,
        request: Dict[str, Any],
        *,
        debug_authorized: bool = False,
    ) -> Optional[Dict[str, Any]]:
        request_id = request.get("id")
        method = request.get("method")
        params = request.get("params") or {}
        self._audit_rpc(request_id, method, params, debug_authorized=debug_authorized)

        if method == "initialize":
            return self._ok(request_id, {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
            })
        if method in ("notifications/initialized", "initialized"):
            return None
        if method == "ping":
            return self._ok(request_id, {})
        if method == "tools/list":
            return self._ok(request_id, {"tools": self._tools(debug_authorized=debug_authorized)})
        return self._error(request_id, -32601, "Method not found: %s" % method)

    async def handle_async(
        self,
        request: Dict[str, Any],
        *,
        debug_authorized: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Native async JSON-RPC handler for Streamable HTTP (`/mcp/monika`) and stdio."""
        request_id = request.get("id")
        method = request.get("method")
        params = request.get("params") or {}

        if method != "tools/call":
            return self._handle_sync_only(request, debug_authorized=debug_authorized)

        self._audit_rpc(request_id, method, params, debug_authorized=debug_authorized)
        return await self._call_async(request_id, params, debug_authorized=debug_authorized)

    def _tools(self, *, debug_authorized: bool = False) -> List[Dict[str, Any]]:
        specs = {spec["function"]["name"]: spec["function"] for spec in self.registry.specs()}
        tools = [
            {
                "name": name,
                "description": function.get("description", ""),
                "inputSchema": function.get("parameters", {"type": "object", "properties": {}}),
            }
            for name, function in specs.items()
        ]
        if debug_authorized:
            tools.append(dict(_DEBUG_SNAPSHOT_TOOL))
        return tools

    async def _collect_debug_snapshot(self, *, errors_limit: int = 20) -> Dict[str, Any]:
        limit = max(1, min(int(errors_limit), 50))
        al = self.action_logger_provider() if callable(self.action_logger_provider) else get_action_logger()
        recent_errors: List[Dict[str, Any]] = []
        if al is not None and hasattr(al, "read_recent"):
            try:
                recent_errors = al.read_recent(limit=limit, status="error")
            except Exception:
                recent_errors = []

        recipes_info: Dict[str, Any] = {"available": False, "recipes": [], "runs": []}
        reng = self.recipe_provider() if callable(self.recipe_provider) else getattr(self.registry, "recipe_provider", None)
        if callable(reng):
            reng = reng()
        if reng is not None:
            try:
                rlist = reng.list_recipes() if hasattr(reng, "list_recipes") else []
                runs = await reng.list_runs(limit=10) if hasattr(reng, "list_runs") else []
                recipes_info = {
                    "available": True,
                    "recipes": [r.get("id") for r in rlist if isinstance(r, dict)],
                    "runs": runs,
                }
            except Exception:
                recipes_info = {"available": False, "recipes": [], "runs": []}

        voice_info: Dict[str, Any] = {"available": False}
        vs = self.voice_provider() if callable(self.voice_provider) else None
        if vs is not None:
            try:
                if hasattr(vs, "status"):
                    voice_info = {"available": True, **dict(vs.status())}
                else:
                    voice_info = {
                        "available": True,
                        "silent_mode": bool(getattr(vs, "silent_mode", False)),
                        "reference_id": getattr(vs, "reference_id", None),
                    }
            except Exception:
                voice_info = {"available": False}

        mcp_info: Dict[str, Any] = {"enabled": False, "servers": [], "circuit_breakers": {}}
        mreg = self.mcp_registry_provider() if callable(self.mcp_registry_provider) else None
        if mreg is not None:
            try:
                mcp_info = {
                    "enabled": bool(mreg.is_enabled()),
                    "servers": mreg.describe_servers(),
                    "circuit_breakers": mreg.circuit_breaker.snapshot(),
                }
            except Exception:
                mcp_info = {"enabled": False, "servers": [], "circuit_breakers": {}}

        raw_snapshot = {
            "security_profile": getattr(getattr(self.registry, "guard", None), "profile", "SAFE"),
            "recent_errors": recent_errors,
            "recipes": recipes_info,
            "voice_service": voice_info,
            "inbound_mcp": mcp_info,
        }
        redactor = SecretRedactor()
        sanitized_json, redacted_count = redactor.sanitize_json_payload("monika_debug_snapshot.json", raw_snapshot)
        clean_obj = json.loads(sanitized_json)
        clean_obj["redacted_count"] = redacted_count
        return clean_obj

    async def _call_async(
        self,
        request_id: Any,
        params: Any,
        *,
        debug_authorized: bool = False,
    ) -> Dict[str, Any]:
        if not isinstance(params, dict):
            return self._error(request_id, -32602, "Params must be an object")
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(name, str) or not name:
            return self._error(request_id, -32602, "Tool name is required")
        if not isinstance(arguments, dict):
            return self._error(request_id, -32602, "Tool arguments must be an object")

        if name == "monika_debug_snapshot":
            if not debug_authorized:
                return self._ok(request_id, {
                    "content": [{"type": "text", "text": "Unauthorized: MONIKA_MCP_DEBUG_TOKEN required"}],
                    "isError": True,
                })
            try:
                raw_lim = arguments.get("errors_limit", 20)
                errors_limit = int(raw_lim) if raw_lim is not None else 20
            except (TypeError, ValueError):
                errors_limit = 20
            snap = await self._collect_debug_snapshot(errors_limit=errors_limit)
            return self._ok(request_id, {
                "content": [{"type": "text", "text": json.dumps(snap, ensure_ascii=False)}],
                "isError": False,
            })

        try:
            result = await self.registry.execute(name, arguments)
        except ToolError as exc:
            return self._ok(request_id, {
                "content": [{"type": "text", "text": str(exc)}],
                "isError": True,
            })
        except Exception as exc:  # pragma: no cover - defensive
            return self._ok(request_id, {
                "content": [{"type": "text", "text": "Tool failed: %s" % exc}],
                "isError": True,
            })
        return self._ok(request_id, {
            "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
            "isError": False,
        })

    @staticmethod
    def _ok(request_id: Any, result: Any) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    @staticmethod
    def _error(request_id: Any, code: int, message: str) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def serve(stdin=None, stdout=None) -> None:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    server = McpServer()
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except ValueError:
            response = {"jsonrpc": "2.0", "id": None,
                        "error": {"code": -32700, "message": "Parse error"}}
        else:
            if isinstance(request, dict):
                response = server.handle(request)
            else:
                response = {"jsonrpc": "2.0", "id": None,
                            "error": {"code": -32600, "message": "Invalid request"}}
        if response is not None:
            stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            stdout.flush()


if __name__ == "__main__":
    serve()
