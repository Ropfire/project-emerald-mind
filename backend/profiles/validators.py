"""SSRF endpoint allowlist & RIFF/WAV reference validators for LLM/TTS profiles."""
from __future__ import annotations

import hashlib
import io
import ipaddress
import os
import re
import socket
import wave
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

DEFAULT_ALLOWED_LAN_ENDPOINTS: Tuple[str, ...] = (
    "127.0.0.1:8317",
    "127.0.0.1:7860",
    "127.0.0.1:7865",
    "127.0.0.1:8765",
    "127.0.0.1:1234",
    "127.0.0.1:11434",
    "localhost:8317",
    "localhost:7860",
    "localhost:7865",
    "localhost:8765",
    "localhost:1234",
    "localhost:11434",
)


def get_allowed_lan_endpoints(override: Optional[Sequence[str]] = None) -> set[str]:
    """Return effective LAN endpoint allowlist from explicit override or defaults + env var."""
    if override is not None:
        return {str(x).strip().lower() for x in override if str(x).strip()}
    items = {x.lower() for x in DEFAULT_ALLOWED_LAN_ENDPOINTS}
    env_raw = os.getenv("MONIKA_ALLOWED_LAN_ENDPOINTS", "")
    if env_raw:
        for part in env_raw.split(","):
            val = part.strip().lower()
            if val:
                items.add(val)
    return items

MAX_WAV_BYTES = 10 * 1024 * 1024  # 10 MB


def mask_secret(secret: Optional[str]) -> str:
    raw = str(secret or "").strip()
    if not raw:
        return ""
    if len(raw) <= 6:
        return "***"
    return f"{raw[:3]}***{raw[-4:]}"


def validate_endpoint_url(
    url: str,
    *,
    allowed_lan_endpoints: Optional[Sequence[str]] = None,
    resolver: Optional[Callable[[str, int], List[str]]] = None,
) -> str:
    """
    Validate an LLM/TTS endpoint URL against SSRF & DNS rebinding:
    - Always rejects file://, gopher://, ftp://, metadata 169.254.169.254.
    - External hosts MUST use https:// AND must not resolve to loopback/private/link-local/metadata IPs.
    - LAN / loopback hosts MUST exactly match `allowed_lan_endpoints` (host:port).
    """
    raw = (url or "").strip()
    if not raw:
        raise ValueError("Endpoint URL must not be empty")
    parsed = urlparse(raw)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {scheme!r}")
    if not parsed.hostname:
        raise ValueError("URL must include a hostname")

    host = parsed.hostname.lower()
    port = parsed.port or (443 if scheme == "https" else 80)
    host_port = f"{host}:{port}"
    allowlist = get_allowed_lan_endpoints(allowed_lan_endpoints)

    if host in ("169.254.169.254", "metadata.google.internal"):
        raise ValueError("Blocked cloud metadata endpoint")

    is_ip_literal = False
    is_private_or_loopback = False
    if host in ("localhost", "localhost.localdomain"):
        is_private_or_loopback = True
    else:
        try:
            ip_obj = ipaddress.ip_address(host)
            is_ip_literal = True
            if ip_obj.is_link_local or ip_obj.is_multicast or ip_obj.is_unspecified or ip_obj.is_reserved:
                raise ValueError(f"Blocked link-local/reserved IP: {host}")
            is_private_or_loopback = bool(ip_obj.is_private or ip_obj.is_loopback)
        except ValueError as exc:
            if "Blocked" in str(exc):
                raise

    if is_private_or_loopback:
        if host_port not in allowlist and host not in allowlist:
            raise ValueError(f"LAN endpoint '{host_port}' is not in allowed_lan_endpoints")
        return raw.rstrip("/")

    # Public external host -> HTTPS strictly required + DNS rebinding check
    if scheme != "https":
        raise ValueError("Public external endpoints must use HTTPS")

    if not is_ip_literal:
        explicit_lan_ok = host_port in allowlist or host in allowlist
        resolved_ips: List[str] = []
        if resolver is not None:
            raw_res = list(resolver(host, port))
            resolved_ips = [
                (item[4][0] if isinstance(item, (tuple, list)) and len(item) >= 5 and item[4] else str(item))
                for item in raw_res
            ]
        else:
            try:
                infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
                resolved_ips = [info[4][0] for info in infos if info and info[4]]
            except socket.gaierror:
                if "." not in host and not explicit_lan_ok:
                    raise ValueError(f"Blocked unresolvable internal hostname: {host}")
                resolved_ips = []
        for ip_str in resolved_ips:
            try:
                rip = ipaddress.ip_address(ip_str)
            except ValueError:
                continue
            if str(rip) == "169.254.169.254" or rip.is_link_local or rip.is_multicast or rip.is_unspecified:
                raise ValueError(f"Blocked metadata/link-local DNS resolution for {host} -> {ip_str}")
            if (rip.is_private or rip.is_loopback) and not explicit_lan_ok:
                raise ValueError(f"Blocked private/loopback DNS resolution for {host} -> {ip_str}")

    return raw.rstrip("/")


def sanitize_wav_filename(filename: str) -> str:
    raw_name = str(filename or "").replace("\\", "/")
    if ".." in raw_name or "/" in raw_name.lstrip("/"):
        # Only allow plain single filename or reject explicit traversal
        if ".." in raw_name:
            raise ValueError("Path traversal is forbidden in voice reference filename")
    base = Path(raw_name).name
    stem = re.sub(r"[^a-zA-Z0-9_-]+", "_", Path(base).stem).strip("_")
    if not stem:
        raise ValueError("Invalid voice reference filename")
    if Path(base).suffix.lower() != ".wav":
        raise ValueError("Voice reference must have .wav extension")
    return f"{stem[:48]}.wav"


def validate_wav_reference(filename: str, raw_bytes: bytes) -> Dict[str, Any]:
    clean_name = sanitize_wav_filename(filename)
    if not raw_bytes or len(raw_bytes) < 44:
        raise ValueError("WAV file is empty or truncated")
    if len(raw_bytes) > MAX_WAV_BYTES:
        raise ValueError(f"WAV file exceeds 10 MB limit ({len(raw_bytes)} bytes)")
    if raw_bytes[:4] != b"RIFF" or raw_bytes[8:12] != b"WAVE":
        raise ValueError("Invalid RIFF/WAVE magic header")

    try:
        with wave.open(io.BytesIO(raw_bytes), "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate() or 1
            channels = wf.getnchannels()
            duration_sec = round(frames / float(rate), 2)
    except Exception as exc:
        raise ValueError(f"Malformed WAV audio data: {exc}") from exc

    warning: Optional[str] = None
    if duration_sec < 3.0:
        warning = f"Короткий референс ({duration_sec}с; рекомендуется 6-15с)"
    elif duration_sec > 30.0:
        warning = f"Длинный референс ({duration_sec}с; рекомендуется 6-15с)"

    return {
        "filename": clean_name,
        "ref_id": Path(clean_name).stem,
        "size_bytes": len(raw_bytes),
        "duration_sec": duration_sec,
        "channels": channels,
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "warning": warning,
    }
