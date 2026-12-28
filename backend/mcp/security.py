"""MCP security: Hardcoded Red List, DNS-resolving SSRF validator, token contours, Guest Mode, Hard-Deny lock, and Prompt Fence Tier B."""
from __future__ import annotations

import hmac
import ipaddress
import json
import os
import re
import socket
from typing import Any, Callable, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from backend.hygiene.prompt_fence import FenceResult, TrustTier, fence_external_data
from backend.security.action_log import log_action

PERMISSION_MODES = ("auto", "hitl", "deny", "hard_deny")

# Hardcoded Red List — never connectable even via Dashboard UI or DEVELOPER profile.
RED_LIST_SERVICES = frozenset({
    "vaultwarden",
    "3x-ui",
    "x-ui",
    "pgweb",
    "crowdsec",
    "caddy",
    "watchtower",
    "docker_sock",
    "docker-sock",
    "docker.sock",
    "planka-db",
    "immich_postgres",
    "paperless-db",
    "nextcloud-db",
})

_RED_LIST_HOST_RE = re.compile(
    r"(?:^|[./_-])(?:vaultwarden|3x-ui|pgweb|crowdsec|caddy|watchtower|planka-db|immich_postgres|paperless-db|nextcloud-db)(?:$|[./_:-])",
    re.IGNORECASE,
)

# Destructive tools locked to Hard-Deny across every service.
DESTRUCTIVE_TOOL_PREFIXES = ("delete_", "drop_", "purge_")
DESTRUCTIVE_TOOL_SUFFIXES = ("_delete", "_drop", "_purge")
DESTRUCTIVE_TOOL_EXACT = frozenset({
    "remove_files",
    "remove_file",
    "docker_restart",
    "docker_exec",
    "docker_prune",
    "docker_rm",
    "caddy_write",
    "crowdsec_write",
})

# Sensitive personal services requiring SENSITIVE_TOKEN and blocked during Guest Mode.
SENSITIVE_SERVICES = frozenset({
    "zenmoney",
    "paperless",
    "paperless-ngx",
    "immich",
    "nextcloud",
    "dawarich",
})

# Tools that default to Ask HITL unless explicitly moved to deny/hard_deny.
DEFAULT_HITL_TOOLS = frozenset({
    "upsnap_wake",
    "adguard_pause_5m",
    "subwave_dj_announce",
    "subwave_dj_segment",
})

DEFAULT_ALLOWED_LAN_HOSTS = frozenset({
    "127.0.0.1",
    "127.0.0.1",
})

_BLOCKED_INFRA_PORTS = frozenset({22, 23, 25, 2375, 2376, 3306, 5432, 6379, 27017})


class MCPSecurityError(Exception):
    """Base MCP security policy rejection."""


class HardDenyLockError(MCPSecurityError):
    """Raised when attempting to bypass or modify an immutable Hard-Deny tool/service."""


class SSRFValidationError(MCPSecurityError):
    """Raised when a URL fails Red List or DNS-resolving SSRF validation."""


class GuestModeBlockedError(MCPSecurityError):
    """Raised when a sensitive service is accessed while PrivacyState.guest_mode is active."""


def _normalize_id(value: str) -> str:
    return re.sub(r"[^a-z0-9_.-]+", "", (value or "").strip().lower())


def is_red_listed_service(server_id: str, url: str = "") -> bool:
    sid = _normalize_id(server_id)
    if sid in RED_LIST_SERVICES:
        return True
    if sid and _RED_LIST_HOST_RE.search(sid):
        return True
    raw_url = (url or "").strip().lower()
    if raw_url:
        if "docker.sock" in raw_url or "/var/run/docker" in raw_url:
            return True
        parsed = urlsplit(raw_url)
        host = (parsed.hostname or "").lower()
        path = (parsed.path or "").lower()
        if host in RED_LIST_SERVICES or _RED_LIST_HOST_RE.search(host):
            return True
        for seg in path.split("/"):
            clean_seg = _normalize_id(seg)
            if clean_seg in RED_LIST_SERVICES or (clean_seg and _RED_LIST_HOST_RE.search(clean_seg)):
                return True
    return False


def is_destructive_tool(tool_name: str) -> bool:
    low = (tool_name or "").strip().lower()
    if not low:
        return False
    if low in DESTRUCTIVE_TOOL_EXACT:
        return True
    if any(low.startswith(p) for p in DESTRUCTIVE_TOOL_PREFIXES):
        return True
    if any(low.endswith(s) for s in DESTRUCTIVE_TOOL_SUFFIXES):
        return True
    if "docker.sock" in low or "docker_sock" in low:
        return True
    return False


def is_hard_denied(server_id: str, tool_name: str = "", url: str = "") -> bool:
    return is_red_listed_service(server_id, url=url) or is_destructive_tool(tool_name)


def is_sensitive_service(server_id: str) -> bool:
    sid = _normalize_id(server_id)
    if sid in SENSITIVE_SERVICES:
        return True
    return any(sid.startswith(f"{s}-") or sid.startswith(f"{s}_") for s in SENSITIVE_SERVICES)


def is_guest_mode_blocked(server_id: str, privacy_state: Any = None) -> bool:
    if privacy_state is None or not is_sensitive_service(server_id):
        return False
    guest = getattr(privacy_state, "guest_mode", False)
    if callable(guest):
        guest = guest()
    return bool(guest)


def _configured_lan_hosts(extra: Optional[Iterable[str]] = None) -> set[str]:
    hosts = set(DEFAULT_ALLOWED_LAN_HOSTS)
    env_raw = os.getenv("MONIKA_MCP_LAN_HOSTS", "")
    for item in env_raw.split(","):
        clean = item.strip().lower()
        if clean:
            hosts.add(clean)
    if extra:
        for item in extra:
            clean = str(item).strip().lower()
            if clean:
                hosts.add(clean)
    return hosts


def _classify_ip(ip_str: str) -> Tuple[bool, bool, bool]:
    """Return `(is_always_blocked, is_loopback, is_private)` for an IP literal."""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return True, False, False
    always_blocked = bool(
        addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )
    return always_blocked, bool(addr.is_loopback), bool(addr.is_private and not addr.is_loopback)


def validate_mcp_url(
    url: str,
    *,
    allow_lan: bool = True,
    allow_loopback: bool = False,
    allowed_lan_hosts: Optional[Iterable[str]] = None,
    resolver: Optional[Callable[[str, int], Sequence[Any]]] = None,
) -> str:
    """
    Validate an MCP server URL with Red List blocking and DNS-resolving SSRF protection.

    - Only http/https allowed; no user:pass@ credentials in URL.
    - Hardcoded Red List services & infra ports are always blocked.
    - Link-local / cloud metadata (169.254.169.254), unspecified (0.0.0.0), multicast are always blocked.
    - External hostnames resolving via DNS to loopback/private/metadata IPs (DNS rebinding) are blocked.
    - Private LAN hosts are allowed only when `allow_lan=True` and hostname is explicitly permitted.
    """
    clean = (url or "").strip()
    if not clean:
        raise SSRFValidationError("URL MCP-сервера не может быть пустым")

    parsed = urlsplit(clean)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise SSRFValidationError(f"Неподдерживаемая схема URL: {scheme!r}")
    if parsed.username or parsed.password:
        raise SSRFValidationError("Учётные данные в URL запрещены")

    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise SSRFValidationError("URL должен содержать имя хоста")

    if is_red_listed_service("", url=clean):
        raise HardDenyLockError("Сервис входит в жёсткий Красный список и не может быть подключён")

    if host in ("169.254.169.254", "metadata.google.internal", "metadata"):
        raise SSRFValidationError("Доступ к метаданным облака запрещён")

    port = parsed.port or (443 if scheme == "https" else 80)
    if port in _BLOCKED_INFRA_PORTS:
        raise SSRFValidationError(f"Подключение к инфраструктурному порту {port} запрещено")

    lan_allowlist = _configured_lan_hosts(allowed_lan_hosts)
    if allow_loopback:
        lan_allowlist.update({"127.0.0.1", "localhost", "::1"})

    # Check direct IP literal first
    is_ip_literal = False
    try:
        ipaddress.ip_address(host)
        is_ip_literal = True
    except ValueError:
        is_ip_literal = False

    if is_ip_literal:
        always_blocked, is_loop, is_priv = _classify_ip(host)
        if always_blocked:
            raise SSRFValidationError(f"Запрещённый IP-адрес: {host}")
        if is_loop:
            if not (allow_loopback or host in lan_allowlist or f"{host}:{port}" in lan_allowlist):
                raise SSRFValidationError("Доступ к loopback-адресу запрещён политикой SSRF")
        elif is_priv:
            if not allow_lan or (host not in lan_allowlist and f"{host}:{port}" not in lan_allowlist):
                raise SSRFValidationError(f"Приватный адрес {host} не входит в разрешённый LAN-контур")
        return clean

    # Non-IP hostname: resolve DNS and check every returned address against SSRF rules.
    is_explicit_lan_name = (
        host in lan_allowlist
        or f"{host}:{port}" in lan_allowlist
    )
    if host in ("localhost", "localhost.localdomain"):
        if not (allow_loopback or is_explicit_lan_name):
            raise SSRFValidationError("Доступ к localhost запрещён политикой SSRF")
    elif host.endswith((".local", ".internal")) and not is_explicit_lan_name:
        raise SSRFValidationError(f"Локальный домен {host} не разрешён")

    try:
        infos = resolver(host, port) if resolver is not None else socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise SSRFValidationError(f"Не удалось разрешить DNS для {host}: {exc}") from exc

    if not infos:
        raise SSRFValidationError(f"DNS для {host} не вернул ни одного IP-адреса")

    for info in infos:
        if isinstance(info, (tuple, list)) and len(info) >= 5 and info[4]:
            ip_str = str(info[4][0])
        else:
            ip_str = str(info)
        always_blocked, is_loop, is_priv = _classify_ip(ip_str)
        if always_blocked:
            raise SSRFValidationError(f"DNS {host} указывает на запрещённый адрес ({ip_str})")
        if is_loop and not (allow_loopback and is_explicit_lan_name):
            raise SSRFValidationError(f"DNS {host} указывает на loopback ({ip_str}) — возможен DNS rebinding")
        if is_priv and not (allow_lan and is_explicit_lan_name):
            raise SSRFValidationError(f"DNS {host} указывает на приватную сеть ({ip_str}) — возможен DNS rebinding")

    return clean


def resolve_server_token(
    server_id: str,
    explicit_token: Optional[str] = None,
    token_tier: Optional[str] = None,
) -> Tuple[str, str]:
    """Return `(bearer_token, contour)` keeping `MEDIA_TOKEN` and `SENSITIVE_TOKEN` strictly isolated."""
    contour = "sensitive" if (is_sensitive_service(server_id) or token_tier == "sensitive") else "media"
    if explicit_token and str(explicit_token).strip():
        return str(explicit_token).strip(), contour
    if contour == "sensitive":
        tok = (
            os.getenv("HOMELAB_MCP_SENSITIVE_TOKEN", "").strip()
            or os.getenv("SENSITIVE_TOKEN", "").strip()
        )
        return tok, "sensitive"
    tok = (
        os.getenv("HOMELAB_MCP_MEDIA_TOKEN", "").strip()
        or os.getenv("MEDIA_TOKEN", "").strip()
    )
    return tok, "media"


def validate_token_contour(
    server_id: str,
    presented_token: Optional[str],
    *,
    caller_role: str = "monika",
) -> bool:
    """Enforce MEDIA_TOKEN vs SENSITIVE_TOKEN isolation."""
    sensitive = is_sensitive_service(server_id)
    if sensitive and caller_role != "monika":
        return False
    media_tok = (
        os.getenv("HOMELAB_MCP_MEDIA_TOKEN", "").strip()
        or os.getenv("MEDIA_TOKEN", "").strip()
    )
    sens_tok = (
        os.getenv("HOMELAB_MCP_SENSITIVE_TOKEN", "").strip()
        or os.getenv("SENSITIVE_TOKEN", "").strip()
    )
    tok = (presented_token or "").strip()
    if sensitive:
        if not sens_tok or not tok:
            return False
        if media_tok and hmac.compare_digest(tok.encode("utf-8"), media_tok.encode("utf-8")):
            return False
        return hmac.compare_digest(tok.encode("utf-8"), sens_tok.encode("utf-8"))
    if media_tok:
        if not tok:
            return False
        return hmac.compare_digest(tok.encode("utf-8"), media_tok.encode("utf-8"))
    return True


def default_tool_permission(
    server_id: str,
    tool_name: str,
    *,
    read_only_hint: Optional[bool] = None,
) -> str:
    if is_hard_denied(server_id, tool_name):
        return "hard_deny"
    low = (tool_name or "").strip().lower()
    if low in DEFAULT_HITL_TOOLS or any(k in low for k in ("_wake", "adguard_pause", "dj_announce", "dj_segment")):
        return "hitl"
    if read_only_hint is True:
        return "auto"
    return "auto"


def fence_mcp_payload(
    payload: Any,
    *,
    server_id: str,
    tool_name: str,
    tier: TrustTier = TrustTier.TIER_B_SEMI_TRUSTED,
    nonce: Optional[str] = None,
    max_chars: int = 4000,
) -> FenceResult:
    """Wrap external MCP response in Prompt Fence (Tier B by default) and audit injection hits."""
    raw = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    src = f"mcp:{_normalize_id(server_id) or 'server'}:{_normalize_id(tool_name) or 'tool'}"
    fenced = fence_external_data(
        raw,
        tier=tier,
        source=src,
        nonce=nonce,
        max_chars=max_chars,
    )
    if fenced.injection_hits:
        try:
            log_action(
                "security",
                "mcp.prompt_injection_detected",
                status="warning",
                actor="mcp",
                details={
                    "server_id": server_id,
                    "tool": tool_name,
                    "hits": list(fenced.injection_hits),
                },
            )
        except Exception:
            pass
    return fenced


def mask_token(token: Optional[str]) -> str:
    raw = str(token or "").strip()
    if not raw:
        return ""
    if len(raw) <= 6:
        return "***"
    return f"{raw[:2]}***{raw[-2:]}"
