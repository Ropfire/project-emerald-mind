"""Strict URL & YouTube domain validation helpers for Watch Together."""
from __future__ import annotations

import ipaddress
import os
from typing import Iterable, Optional, Tuple
from urllib.parse import urlsplit

YOUTUBE_ALLOWED_HOSTS = frozenset({
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
    "www.youtu.be",
    "youtube-nocookie.com",
    "www.youtube-nocookie.com",
})

_BLOCKED_HOST_SUFFIXES = (".local", ".localhost", ".internal", ".home.arpa")
_BLOCKED_EXACT_HOSTS = frozenset({"localhost", "metadata.google.internal", "metadata"})


def _extract_origin(raw_url: str) -> Optional[Tuple[str, str, int]]:
    try:
        parsed = urlsplit((raw_url or "").strip())
    except ValueError:
        return None
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").rstrip(".").lower()
    if scheme not in ("http", "https") or not host:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, host, port


def is_youtube_url(raw: Optional[str]) -> bool:
    """Return True strictly when `raw` is an http(s) URL whose parsed hostname is YouTube."""
    origin = _extract_origin(str(raw or ""))
    if origin is None:
        return False
    _, host, _ = origin
    return host in YOUTUBE_ALLOWED_HOSTS


def _default_allowed_origins() -> Tuple[Tuple[str, str, int], ...]:
    origins = []
    for env_name in ("MONIKA_JELLYFIN_URL", "MONIKA_WATCH_ALLOWED_ORIGINS"):
        raw = os.environ.get(env_name, "")
        for part in raw.split(","):
            orig = _extract_origin(part.strip())
            if orig is not None:
                origins.append(orig)
    return tuple(origins)


def is_safe_media_url(
    raw: Optional[str],
    *,
    allowed_private_base_urls: Iterable[str] = (),
) -> bool:
    """
    Validate external media/poster URLs against dangerous schemes and SSRF targets.
    Permits:
    - Public `http://` or `https://` URLs without embedded credentials
    - Explicit allowlisted private origins (e.g. configured `MONIKA_JELLYFIN_URL`)
    """
    text = str(raw or "").strip()
    if not text or any(ord(ch) < 32 for ch in text):
        return False
    if text.startswith("-"):
        return False
    try:
        parsed = urlsplit(text)
    except ValueError:
        return False
    if parsed.username or parsed.password:
        return False
    origin = _extract_origin(text)
    if origin is None:
        return False

    allowed_origins = set(_default_allowed_origins())
    for base in allowed_private_base_urls:
        orig = _extract_origin(str(base or ""))
        if orig is not None:
            allowed_origins.add(orig)
    if origin in allowed_origins:
        return True

    _, host, _ = origin
    if host in _BLOCKED_EXACT_HOSTS or host.endswith(_BLOCKED_HOST_SUFFIXES):
        return False

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # Regular DNS hostname (requires at least one dot to avoid single-label LAN hostnames)
        return "." in host

    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return False
    return True


def sanitize_media_url(
    raw: Optional[str],
    *,
    allowed_private_base_urls: Iterable[str] = (),
    raise_on_invalid: bool = False,
) -> Optional[str]:
    """Return stripped URL if valid, `None` when empty, or raise ValueError if rejected."""
    text = str(raw or "").strip()
    if not text:
        return None
    if is_safe_media_url(text, allowed_private_base_urls=allowed_private_base_urls):
        return text
    if raise_on_invalid:
        raise ValueError(f"Unsafe or unsupported media URL: {text!r}")
    return None


__all__ = [
    "YOUTUBE_ALLOWED_HOSTS",
    "is_safe_media_url",
    "is_youtube_url",
    "sanitize_media_url",
]
