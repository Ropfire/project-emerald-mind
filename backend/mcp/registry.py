"""MCP server registry: tools/list cache, call/latency metrics, permissions, and safe execution."""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union

from backend.hygiene.prompt_fence import TrustTier
from backend.mcp.cache import MCPCache
from backend.mcp.circuit_breaker import CircuitBreaker
from backend.mcp.client import MCPClient, MCPClientError
from backend.mcp.hitl import HITLManager
from backend.mcp.security import (
    PERMISSION_MODES,
    GuestModeBlockedError,
    HardDenyLockError,
    MCPSecurityError,
    default_tool_permission,
    fence_mcp_payload,
    is_guest_mode_blocked,
    is_hard_denied,
    is_sensitive_service,
    mask_token,
    resolve_server_token,
    validate_token_contour,
)
from backend.security.action_log import log_action

_READ_ONLY_PREFIXES = ("get_", "list_", "search_", "read_", "check_", "status_", "ping", "find_", "lookup_")


class MCPRegistryError(Exception):
    """Raised on registry lookup or state errors."""


def make_openai_tool_name(server_id: str, tool_name: str) -> str:
    sid = re.sub(r"[^a-zA-Z0-9_-]+", "_", (server_id or "mcp").strip())
    tname = re.sub(r"[^a-zA-Z0-9_-]+", "_", (tool_name or "tool").strip())
    full = f"mcp__{sid}__{tname}"
    if len(full) <= 64:
        return full
    digest = hashlib.blake2b(full.encode("utf-8"), digest_size=4).hexdigest()
    return f"{full[:55]}_{digest}"


def _is_read_only_tool(tool_name: str, tool_meta: Optional[Dict[str, Any]] = None) -> bool:
    if isinstance(tool_meta, dict):
        ann = tool_meta.get("annotations")
        if isinstance(ann, dict) and "readOnlyHint" in ann:
            return bool(ann["readOnlyHint"])
    low = (tool_name or "").strip().lower()
    return any(low.startswith(p) or low == p for p in _READ_ONLY_PREFIXES)


def _extract_mcp_text_payload(result: Dict[str, Any]) -> Any:
    if not isinstance(result, dict):
        return result
    content = result.get("content")
    if isinstance(content, list):
        texts = [
            str(item.get("text") or "")
            for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        ]
        if texts:
            joined = "\n".join(texts).strip()
            try:
                return json.loads(joined)
            except ValueError:
                return joined
    return result


@dataclass
class MCPServerEntry:
    server_id: str
    name: str
    url: str
    enabled: bool = True
    token_tier: str = "media"
    explicit_token: Optional[str] = field(default=None, repr=False)
    group: str = ""
    description: str = ""
    custom: bool = False
    allow_loopback: Optional[bool] = None
    tools: List[Dict[str, Any]] = field(default_factory=list)
    calls_today: int = 0
    calls_date: str = field(default_factory=lambda: date.today().isoformat())
    total_calls: int = 0
    error_count: int = 0
    last_error: str = ""
    total_latency_ms: float = 0.0
    last_latency_ms: float = 0.0
    last_checked_at: Optional[str] = None
    last_status: str = "unknown"  # unknown | online | offline | degraded

    def _rollover_day(self) -> None:
        today = date.today().isoformat()
        if self.calls_date != today:
            self.calls_date = today
            self.calls_today = 0

    def record_call(self, latency_ms: float, *, ok: bool, error: str = "") -> None:
        self._rollover_day()
        self.calls_today += 1
        self.total_calls += 1
        self.last_latency_ms = round(float(latency_ms), 2)
        self.total_latency_ms += float(latency_ms)
        self.last_checked_at = datetime.now(timezone.utc).isoformat()
        if ok:
            self.last_status = "online"
            self.last_error = ""
        else:
            self.error_count += 1
            self.last_status = "offline"
            self.last_error = str(error or "")[:240]

    @property
    def avg_latency_ms(self) -> float:
        if self.total_calls <= 0:
            return 0.0
        return round(self.total_latency_ms / self.total_calls, 2)


class MCPRegistry:
    """Central registry for inbound MCP servers, tool permissions, and safe execution."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        client: Optional[MCPClient] = None,
        circuit_breaker: Optional[CircuitBreaker] = None,
        hitl: Optional[HITLManager] = None,
        cache: Optional[MCPCache] = None,
        privacy_state: Optional[Any] = None,
        state_file: Optional[Union[str, Path]] = None,
        allow_loopback_servers: bool = False,
    ) -> None:
        self._enabled = bool(enabled)
        self.client = client or MCPClient(allow_loopback=allow_loopback_servers)
        self.circuit_breaker = circuit_breaker or CircuitBreaker()
        self.hitl = hitl or HITLManager()
        self.cache = cache or MCPCache()
        self.privacy_state = privacy_state
        self.state_file = Path(state_file) if state_file else None
        self.allow_loopback_servers = bool(allow_loopback_servers)
        self._lock = threading.RLock()
        self._servers: Dict[str, MCPServerEntry] = {}
        self._permissions: Dict[str, Dict[str, str]] = {}  # server_id -> {tool_name: mode}
        self._fullname_map: Dict[str, Tuple[str, str]] = {}  # openai_name -> (server_id, tool_name)
        if self.state_file is not None:
            self._load_state()

    def is_enabled(self) -> bool:
        return bool(self._enabled)

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)

    def _load_state(self) -> None:
        if self.state_file is None or not self.state_file.is_file():
            return
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
            perms = data.get("permissions")
            if isinstance(perms, dict):
                for sid, mapping in perms.items():
                    if not isinstance(mapping, dict):
                        continue
                    self._permissions[sid] = {}
                    for tname, mode in mapping.items():
                        if is_hard_denied(sid, tname):
                            self._permissions[sid][tname] = "hard_deny"
                        elif mode in ("auto", "hitl", "deny"):
                            self._permissions[sid][tname] = mode
            customs = data.get("custom_servers")
            if isinstance(customs, list):
                for srv in customs:
                    if not isinstance(srv, dict) or not srv.get("server_id") or not srv.get("url"):
                        continue
                    try:
                        self.register_server(
                            str(srv["server_id"]),
                            str(srv["url"]),
                            name=srv.get("name"),
                            enabled=bool(srv.get("enabled", True)),
                            group=str(srv.get("group") or ""),
                            description=str(srv.get("description") or ""),
                            custom=True,
                        )
                    except MCPSecurityError:
                        pass
        except Exception:
            pass

    def _persist_state_locked(self) -> None:
        if self.state_file is None:
            return
        try:
            payload = {
                "permissions": self._permissions,
                "custom_servers": [
                    {
                        "server_id": s.server_id,
                        "name": s.name,
                        "url": s.url,
                        "enabled": s.enabled,
                        "group": s.group,
                        "description": s.description,
                    }
                    for s in self._servers.values()
                    if s.custom
                ],
            }
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.state_file)
        except Exception:
            pass

    def _rebuild_fullname_map_locked(self) -> None:
        mapping: Dict[str, Tuple[str, str]] = {}
        for sid, entry in self._servers.items():
            for tool in entry.tools:
                tname = str(tool.get("name") or "")
                if tname:
                    mapping[make_openai_tool_name(sid, tname)] = (sid, tname)
        self._fullname_map = mapping

    def register_server(
        self,
        server_id: str,
        url: str,
        *,
        name: Optional[str] = None,
        token: Optional[str] = None,
        token_tier: Optional[str] = None,
        enabled: bool = True,
        group: Optional[str] = None,
        description: str = "",
        custom: bool = False,
        allow_loopback: Optional[bool] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> MCPServerEntry:
        sid = re.sub(r"[^a-zA-Z0-9_-]+", "_", (server_id or "").strip().lower()).strip("_")
        if not sid:
            raise MCPRegistryError("Некорректный идентификатор MCP-сервера")
        if is_hard_denied(sid, "", url=url):
            raise HardDenyLockError(f"Сервис '{sid}' заблокирован Красным списком")

        eff_loop = self.allow_loopback_servers if allow_loopback is None else bool(allow_loopback)
        clean_url = self.client.validate_url(url, allow_loopback=eff_loop)
        tier = token_tier or ("sensitive" if is_sensitive_service(sid) else "media")
        if is_sensitive_service(sid):
            tier = "sensitive"

        entry = MCPServerEntry(
            server_id=sid,
            name=(name or sid).strip(),
            url=clean_url,
            enabled=bool(enabled),
            token_tier=tier,
            explicit_token=token.strip() if isinstance(token, str) and token.strip() else None,
            group=(group or sid).strip(),
            description=str(description or "").strip(),
            custom=bool(custom),
            allow_loopback=allow_loopback,
            tools=list(tools or []),
        )
        with self._lock:
            self._servers[sid] = entry
            self._rebuild_fullname_map_locked()
            if custom:
                self._persist_state_locked()
        return entry

    def remove_server(self, server_id: str) -> bool:
        with self._lock:
            removed = self._servers.pop(server_id, None)
            if removed is not None:
                self._rebuild_fullname_map_locked()
                self.cache.invalidate(server_id)
                self._persist_state_locked()
                return True
            return False

    def toggle_server(self, server_id: str, enabled: bool) -> MCPServerEntry:
        with self._lock:
            entry = self._servers.get(server_id)
            if entry is None:
                raise MCPRegistryError(f"MCP-сервер не найден: {server_id}")
            if enabled and is_hard_denied(server_id, "", url=entry.url):
                raise HardDenyLockError(f"Сервис '{server_id}' заблокирован Красным списком")
            entry.enabled = bool(enabled)
            if entry.custom:
                self._persist_state_locked()
            return entry

    def get_server(self, server_id: str) -> Optional[MCPServerEntry]:
        with self._lock:
            return self._servers.get(server_id)

    def _effective_token(self, entry: MCPServerEntry) -> str:
        tok, _ = resolve_server_token(
            entry.server_id,
            explicit_token=entry.explicit_token,
            token_tier=entry.token_tier,
        )
        return tok

    async def refresh_tools(self, server_id: str) -> List[Dict[str, Any]]:
        with self._lock:
            entry = self._servers.get(server_id)
            if entry is None:
                raise MCPRegistryError(f"MCP-сервер не найден: {server_id}")
            url = entry.url
            tok = self._effective_token(entry)
            allow_loop = entry.allow_loopback
        started = time.perf_counter()
        try:
            tools = await self.client.list_tools(url, token=tok, allow_loopback=allow_loop)
            latency_ms = (time.perf_counter() - started) * 1000.0
            with self._lock:
                entry.tools = tools
                entry.record_call(latency_ms, ok=True)
                self._rebuild_fullname_map_locked()
            self.circuit_breaker.record_success(server_id)
            return tools
        except Exception as exc:
            latency_ms = (time.perf_counter() - started) * 1000.0
            with self._lock:
                entry.record_call(latency_ms, ok=False, error=str(exc))
            self.circuit_breaker.record_failure(server_id, str(exc))
            raise

    async def test_url(
        self,
        url: str,
        *,
        token: Optional[str] = None,
        allow_loopback: Optional[bool] = None,
    ) -> Dict[str, Any]:
        eff_loop = self.allow_loopback_servers if allow_loopback is None else bool(allow_loopback)
        safe_url = self.client.validate_url(url, allow_loopback=eff_loop)
        started = time.perf_counter()
        init_res = await self.client.initialize(safe_url, token=token, allow_loopback=eff_loop)
        tools = await self.client.list_tools(safe_url, token=token, allow_loopback=eff_loop)
        latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
        return {
            "ok": True,
            "url": safe_url,
            "latency_ms": latency_ms,
            "server_info": init_res.get("serverInfo", {}),
            "tools": [
                {
                    "name": t.get("name"),
                    "description": t.get("description", ""),
                    "hard_deny": is_hard_denied("", str(t.get("name") or ""), url=safe_url),
                }
                for t in tools
            ],
            "token_masked": mask_token(token),
        }

    async def add_custom_server(
        self,
        server_id: str,
        url: str,
        *,
        name: Optional[str] = None,
        token: Optional[str] = None,
        auto_refresh: bool = True,
        allow_loopback: Optional[bool] = None,
    ) -> Dict[str, Any]:
        entry = self.register_server(
            server_id,
            url,
            name=name,
            token=token,
            custom=True,
            allow_loopback=allow_loopback,
        )
        tools: List[Dict[str, Any]] = []
        refresh_error: Optional[str] = None
        if auto_refresh:
            try:
                tools = await self.refresh_tools(entry.server_id)
            except Exception as exc:
                refresh_error = str(exc)
        return {
            "server": self._describe_entry(entry),
            "tools_count": len(tools),
            "refresh_error": refresh_error,
        }

    def get_tool_permission(self, server_id: str, tool_name: str, *, tool_meta: Optional[Dict[str, Any]] = None) -> str:
        entry = self._servers.get(server_id)
        url = entry.url if entry else ""
        if is_hard_denied(server_id, tool_name, url=url):
            return "hard_deny"
        with self._lock:
            explicit = self._permissions.get(server_id, {}).get(tool_name)
        if explicit in PERMISSION_MODES:
            return explicit
        ro = None
        if isinstance(tool_meta, dict) and isinstance(tool_meta.get("annotations"), dict):
            ro = tool_meta["annotations"].get("readOnlyHint")
        return default_tool_permission(server_id, tool_name, read_only_hint=ro)

    def set_tool_permission(self, server_id: str, tool_name: str, mode: str) -> str:
        clean_mode = (mode or "").strip().lower()
        if clean_mode not in PERMISSION_MODES:
            raise ValueError(f"Недопустимый режим прав: {mode}")
        entry = self._servers.get(server_id)
        url = entry.url if entry else ""
        if is_hard_denied(server_id, tool_name, url=url):
            raise HardDenyLockError(
                f"Инструмент '{tool_name}' защищён неизменяемым замком Hard-Deny"
            )
        if clean_mode == "hard_deny":
            raise HardDenyLockError("Режим hard_deny задаётся только политикой безопасности")
        with self._lock:
            self._permissions.setdefault(server_id, {})[tool_name] = clean_mode
            self._persist_state_locked()
        try:
            log_action(
                "security",
                "mcp.permission_changed",
                actor="dashboard",
                details={"server_id": server_id, "tool": tool_name, "mode": clean_mode},
            )
        except Exception:
            pass
        return clean_mode

    def is_tool_visible(self, server_id: str, tool_name: str) -> bool:
        entry = self._servers.get(server_id)
        if entry is None or not entry.enabled:
            return False
        if is_hard_denied(server_id, tool_name, url=entry.url):
            return False
        if is_guest_mode_blocked(server_id, self.privacy_state):
            return False
        perm = self.get_tool_permission(server_id, tool_name)
        return perm not in ("deny", "hard_deny")

    def has_tool(self, full_name: str) -> bool:
        with self._lock:
            return full_name in self._fullname_map

    def resolve_full_name(self, full_name: str) -> Optional[Tuple[str, str]]:
        with self._lock:
            return self._fullname_map.get(full_name)

    def get_openai_specs(
        self,
        *,
        server_ids: Optional[Iterable[str]] = None,
        tool_names: Optional[Iterable[str]] = None,
    ) -> List[Dict[str, Any]]:
        if not self._enabled:
            return []
        srv_filter = {s.lower() for s in server_ids} if server_ids is not None else None
        tool_filter = set(tool_names) if tool_names is not None else None
        specs: List[Dict[str, Any]] = []
        with self._lock:
            servers = list(self._servers.values())
        for entry in servers:
            if not entry.enabled:
                continue
            if srv_filter is not None and entry.server_id.lower() not in srv_filter and entry.group.lower() not in srv_filter:
                continue
            if is_guest_mode_blocked(entry.server_id, self.privacy_state):
                continue
            for t in entry.tools:
                tname = str(t.get("name") or "")
                if not tname or not self.is_tool_visible(entry.server_id, tname):
                    continue
                full = make_openai_tool_name(entry.server_id, tname)
                if tool_filter is not None and full not in tool_filter and tname not in tool_filter:
                    continue
                schema = t.get("inputSchema") or {"type": "object", "properties": {}}
                specs.append({
                    "type": "function",
                    "function": {
                        "name": full,
                        "description": str(t.get("description") or f"{entry.name}: {tname}")[:240],
                        "parameters": schema,
                    },
                })
        return specs

    def list_tools_metadata(self, server_id: Optional[str] = None) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        with self._lock:
            servers = list(self._servers.values())
        for entry in servers:
            if server_id and entry.server_id != server_id:
                continue
            guest_blocked = is_guest_mode_blocked(entry.server_id, self.privacy_state)
            for t in entry.tools:
                tname = str(t.get("name") or "")
                if not tname:
                    continue
                perm = self.get_tool_permission(entry.server_id, tname, tool_meta=t)
                locked = is_hard_denied(entry.server_id, tname, url=entry.url)
                items.append({
                    "server_id": entry.server_id,
                    "tool_name": tname,
                    "openai_name": make_openai_tool_name(entry.server_id, tname),
                    "description": str(t.get("description") or ""),
                    "permission": perm,
                    "hard_deny": locked,
                    "read_only": _is_read_only_tool(tname, t),
                    "guest_blocked": guest_blocked,
                })
        return items

    async def execute_tool_by_full_name(
        self,
        full_name: str,
        arguments: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        resolved = self.resolve_full_name(full_name)
        if resolved is None:
            raise MCPRegistryError(f"MCP-инструмент не найден: {full_name}")
        server_id, tool_name = resolved
        return await self.execute_tool(server_id, tool_name, arguments, **kwargs)

    async def execute_tool(
        self,
        server_id: str,
        tool_name: str,
        arguments: Optional[Dict[str, Any]] = None,
        *,
        channel: str = "mas",
        idempotency_key: Optional[str] = None,
        hitl_approved: bool = False,
        hitl_request_id: Optional[str] = None,
        skip_cache: bool = False,
        nonce: Optional[str] = None,
        caller_role: str = "monika",
    ) -> Dict[str, Any]:
        args = dict(arguments or {})
        entry = self.get_server(server_id)
        url = entry.url if entry else ""

        if is_hard_denied(server_id, tool_name, url=url):
            raise HardDenyLockError(f"Вызов '{tool_name}' заблокирован политикой Hard-Deny")
        if entry is None:
            raise MCPRegistryError(f"MCP-сервер не найден: {server_id}")
        if not entry.enabled:
            raise MCPRegistryError(f"MCP-сервер '{server_id}' отключён")
        if is_guest_mode_blocked(server_id, self.privacy_state):
            raise GuestModeBlockedError(
                f"Сервис '{server_id}' скрыт и заблокирован в Режиме гостей"
            )

        tok, contour = resolve_server_token(
            server_id,
            explicit_token=entry.explicit_token,
            token_tier=entry.token_tier,
        )
        # Enforce token contour strictly if env tokens are configured
        if is_sensitive_service(server_id):
            if caller_role != "monika":
                raise MCPSecurityError("Личные сервисы доступны только Монике")
            media_tok = (
                os.getenv("HOMELAB_MCP_MEDIA_TOKEN", "").strip()
                or os.getenv("MEDIA_TOKEN", "").strip()
            )
            sens_tok = (
                os.getenv("HOMELAB_MCP_SENSITIVE_TOKEN", "").strip()
                or os.getenv("SENSITIVE_TOKEN", "").strip()
            )
            if sens_tok or media_tok:
                if not validate_token_contour(server_id, tok, caller_role=caller_role):
                    raise MCPSecurityError(
                        f"Нарушение контура токенов: сервис '{server_id}' требует SENSITIVE_TOKEN"
                    )

        tool_meta = next((t for t in entry.tools if t.get("name") == tool_name), None)
        perm = self.get_tool_permission(server_id, tool_name, tool_meta=tool_meta)
        if perm == "hard_deny":
            raise HardDenyLockError(f"Инструмент '{tool_name}' защищён Hard-Deny")
        if perm == "deny":
            raise MCPSecurityError(f"Инструмент '{tool_name}' запрещён настройками доступа")

        if perm == "hitl":
            approved = bool(hitl_approved)
            if not approved and hitl_request_id:
                consumed_args = self.hitl.consume_approved(hitl_request_id, server_id, tool_name)
                if consumed_args is not None:
                    approved = True
            if not approved:
                card = self.hitl.create_request(server_id, tool_name, args, channel=channel)
                return {
                    "ok": False,
                    "status": "hitl_pending",
                    "hitl": card,
                    "message": card["summary_ru"],
                }

        read_only = _is_read_only_tool(tool_name, tool_meta)
        if read_only and not skip_cache:
            cached = self.cache.get(server_id, tool_name, args)
            if cached is not None:
                return {**cached, "cached": True}

        idem_key: Optional[str] = None
        if not read_only:
            raw_idem = idempotency_key or args.get("idempotency_key")
            if raw_idem:
                idem_key = self.cache.make_idempotency_key(server_id, tool_name, args, str(raw_idem))
                dedup = self.cache.check_idempotency(idem_key)
                if dedup is not None:
                    return dedup

        if not self.circuit_breaker.can_execute(server_id):
            msg = self.circuit_breaker.human_fallback_message(server_id)
            return {
                "ok": False,
                "degraded": True,
                "status": "circuit_open",
                "human_fallback": msg,
                "error": msg,
            }

        started = time.perf_counter()
        try:
            raw_res = await self.client.call_tool(
                entry.url,
                tool_name,
                args,
                token=tok,
                allow_loopback=entry.allow_loopback,
            )
            latency_ms = (time.perf_counter() - started) * 1000.0
            entry.record_call(latency_ms, ok=True)
            self.circuit_breaker.record_success(server_id)
        except Exception as exc:
            latency_ms = (time.perf_counter() - started) * 1000.0
            entry.record_call(latency_ms, ok=False, error=str(exc))
            self.circuit_breaker.record_failure(server_id, str(exc))
            msg = self.circuit_breaker.human_fallback_message(server_id)
            log_action(
                "mcp",
                "mcp.call_failed",
                status="error",
                actor="monika",
                duration_ms=latency_ms,
                details={"server_id": server_id, "tool": tool_name, "error": type(exc).__name__},
            )
            return {
                "ok": False,
                "degraded": True,
                "status": "error",
                "human_fallback": msg,
                "error": msg,
            }

        extracted = _extract_mcp_text_payload(raw_res)
        fenced = fence_mcp_payload(
            extracted,
            server_id=server_id,
            tool_name=tool_name,
            tier=TrustTier.TIER_B_SEMI_TRUSTED,
            nonce=nonce,
        )
        out: Dict[str, Any] = {
            "ok": True,
            "server_id": server_id,
            "tool_name": tool_name,
            "contour": contour,
            "fenced_text": fenced.text,
            "data": extracted,
            "tainted": fenced.tainted,
            "injection_hits": list(fenced.injection_hits),
            "_mcp_fenced": True,
            "latency_ms": round(latency_ms, 2),
        }
        if read_only and not fenced.injection_hits:
            self.cache.set(server_id, tool_name, args, out)
        elif not read_only and idem_key:
            self.cache.record_idempotency(idem_key, out)

        log_action(
            "mcp",
            "mcp.call_ok",
            actor="monika",
            duration_ms=latency_ms,
            details={"server_id": server_id, "tool": tool_name, "tainted": fenced.tainted},
        )
        return out

    def _describe_entry(self, entry: MCPServerEntry) -> Dict[str, Any]:
        entry._rollover_day()
        cb = self.circuit_breaker.status(entry.server_id)
        tok = self._effective_token(entry)
        return {
            "server_id": entry.server_id,
            "name": entry.name,
            "url": entry.url,
            "enabled": entry.enabled,
            "group": entry.group,
            "description": entry.description,
            "custom": entry.custom,
            "token_tier": entry.token_tier,
            "has_token": bool(tok),
            "token_masked": mask_token(tok),
            "guest_blocked": is_guest_mode_blocked(entry.server_id, self.privacy_state),
            "tools_count": len(entry.tools),
            "calls_today": entry.calls_today,
            "total_calls": entry.total_calls,
            "error_count": entry.error_count,
            "last_error": entry.last_error,
            "last_latency_ms": entry.last_latency_ms,
            "avg_latency_ms": entry.avg_latency_ms,
            "last_checked_at": entry.last_checked_at,
            "last_status": entry.last_status,
            "circuit_breaker": cb,
        }

    def describe_servers(self) -> List[Dict[str, Any]]:
        with self._lock:
            entries = list(self._servers.values())
        return [self._describe_entry(e) for e in entries]

    def build_ide_mcp_config(
        self,
        *,
        monika_url: str = "http://127.0.0.1:23333/mcp/monika",
    ) -> Dict[str, Any]:
        """Generate copy-ready `mcpServers` JSON for IDEs (strictly MEDIA_TOKEN only; zero SENSITIVE services)."""
        media_tok = (
            os.getenv("HOMELAB_MCP_MEDIA_TOKEN", "").strip()
            or os.getenv("MEDIA_TOKEN", "").strip()
            or "<MEDIA_TOKEN>"
        )
        monika_tok = os.getenv("MONIKA_API_TOKEN", "").strip() or "<MONIKA_API_TOKEN>"
        servers: Dict[str, Any] = {
            "monika-embodiment": {
                "url": monika_url,
                "headers": {"Authorization": f"Bearer {monika_tok}"},
            }
        }
        with self._lock:
            entries = list(self._servers.values())
        for entry in entries:
            if not entry.enabled or is_sensitive_service(entry.server_id) or entry.token_tier == "sensitive":
                continue
            servers[f"homelab-{entry.server_id}"] = {
                "url": entry.url,
                "headers": {"Authorization": f"Bearer {media_tok}"},
            }
        return {"mcpServers": servers}
