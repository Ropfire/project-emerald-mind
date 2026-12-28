"""Strict SSRF, magic-bytes, zip-bomb, path-traversal, and SHA-256 dedup guard for downloads."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import io
import ipaddress
import logging
import os
from pathlib import Path
import re
import socket
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple, Union
from urllib.parse import urljoin, urlsplit
import uuid
import zipfile

import httpx

logger = logging.getLogger("monika.download_safety")

DEFAULT_MAX_BYTES = 8 * 1024 * 1024  # 8 MB
DEFAULT_MAX_REDIRECTS = 3
DEFAULT_TIMEOUT_SECONDS = 15.0
DEFAULT_MAX_ZIP_UNCOMPRESSED_BYTES = 50 * 1024 * 1024  # 50 MB
DEFAULT_MAX_ZIP_ENTRIES = 2000
DEFAULT_MAX_ZIP_RATIO = 100.0

_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")

BLACKLISTED_EXTENSIONS: Set[str] = {
    ".exe",
    ".dll",
    ".bat",
    ".cmd",
    ".ps1",
    ".vbs",
    ".vbe",
    ".js",
    ".jse",
    ".hta",
    ".msi",
    ".msp",
    ".scr",
    ".lnk",
    ".reg",
    ".sh",
    ".bash",
    ".zsh",
    ".com",
    ".pif",
    ".cpl",
    ".jar",
    ".sys",
    ".drv",
}

# Executable / script magic headers that must ALWAYS be rejected
_FORBIDDEN_MAGIC_PREFIXES: Tuple[Tuple[bytes, str], ...] = (
    (b"MZ", "Windows PE executable"),
    (b"\x7fELF", "ELF executable"),
    (b"\xfe\xed\xfa\xce", "Mach-O 32-bit executable"),
    (b"\xfe\xed\xfa\xcf", "Mach-O 64-bit executable"),
    (b"\xce\xfa\xed\xfe", "Mach-O 32-bit reverse-endian executable"),
    (b"\xcf\xfa\xed\xfe", "Mach-O 64-bit reverse-endian executable"),
    (b"\xca\xfe\xba\xbe", "Mach-O fat binary / Java class"),
    (b"\xbe\xba\xfe\xca", "Mach-O fat binary reverse-endian"),
    (b"#!/", "Shebang script"),
)

_FORMAT_METADATA: Dict[str, Tuple[str, str]] = {
    "png": ("image/png", ".png"),
    "jpeg": ("image/jpeg", ".jpg"),
    "gif": ("image/gif", ".gif"),
    "webp": ("image/webp", ".webp"),
    "pdf": ("application/pdf", ".pdf"),
    "ogg": ("audio/ogg", ".ogg"),
    "mp3": ("audio/mpeg", ".mp3"),
    "wav": ("audio/wav", ".wav"),
    "zip": ("application/zip", ".zip"),
    "docx": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", ".docx"),
    "xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", ".xlsx"),
    "txt": ("text/plain", ".txt"),
}

_SAFE_STEM_RE = re.compile(r"[^a-zA-Z0-9._-]+")


class DownloadSafetyError(Exception):
    """Base exception for all download and file-saving safety violations."""


class UnsafeURLError(DownloadSafetyError):
    """Raised when URL scheme, hostname, resolved IP, or redirect chain fails SSRF checks."""


class PayloadTooLargeError(DownloadSafetyError):
    """Raised when Content-Length or streamed byte count exceeds `max_bytes`."""


class ForbiddenFileTypeError(DownloadSafetyError):
    """Raised when extension, magic bytes, or archive structure violates policy."""


class UnsafePathError(DownloadSafetyError):
    """Raised on path traversal, invalid filename, or symlink escape attempts."""


@dataclass(frozen=True)
class ValidatedPayload:
    data: bytes
    sha256: str
    detected_type: str
    mime_type: str
    extension: str
    size_bytes: int


@dataclass(frozen=True)
class SafeSaveResult:
    path: Path
    sha256: str
    size_bytes: int
    detected_type: str
    mime_type: str
    deduplicated: bool
    source_url: Optional[str] = None


def _is_blocked_ip(ip_obj: Union[ipaddress.IPv4Address, ipaddress.IPv6Address]) -> bool:
    """Return True if IP address belongs to any local, private, reserved, or non-routable range."""
    candidates: List[Union[ipaddress.IPv4Address, ipaddress.IPv6Address]] = [ip_obj]
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        candidates.append(ip_obj.ipv4_mapped)

    for candidate in candidates:
        if (
            candidate.is_private
            or candidate.is_loopback
            or candidate.is_link_local
            or candidate.is_multicast
            or candidate.is_reserved
            or candidate.is_unspecified
        ):
            return True
        if isinstance(candidate, ipaddress.IPv4Address) and candidate in _CGNAT_NETWORK:
            return True
    return False


def _parse_ip_literal(host: str) -> Optional[Union[ipaddress.IPv4Address, ipaddress.IPv6Address]]:
    clean = host.strip()
    if clean.startswith("[") and clean.endswith("]"):
        clean = clean[1:-1]
    if "%" in clean:
        clean = clean.split("%", 1)[0]
    try:
        return ipaddress.ip_address(clean)
    except ValueError:
        return None


def _check_extension_blacklist(filename: Optional[str]) -> None:
    if not filename:
        return
    lowered = filename.strip().lower()
    if not lowered:
        return
    # Check final suffix and any trailing executable extension
    suffix = Path(lowered).suffix
    if suffix in BLACKLISTED_EXTENSIONS:
        raise ForbiddenFileTypeError(f"Blacklisted file extension: {suffix}")


def _check_forbidden_magic(data: bytes) -> None:
    for prefix, label in _FORBIDDEN_MAGIC_PREFIXES:
        if data.startswith(prefix):
            raise ForbiddenFileTypeError(f"Forbidden executable/script signature detected: {label}")


def _inspect_zip_container(
    data: bytes,
    *,
    max_uncompressed_bytes: int,
    max_entries: int,
    max_ratio: float,
) -> str:
    """Validate ZIP/OOXML container integrity and guard against zip-bombs and zip-slip."""
    try:
        with zipfile.ZipFile(io.BytesIO(data), mode="r") as zf:
            infos = zf.infolist()
            if len(infos) > max_entries:
                raise ForbiddenFileTypeError(
                    f"Archive exceeds maximum entry count ({len(infos)} > {max_entries})"
                )

            total_uncompressed = 0
            names: Set[str] = set()
            for info in infos:
                name = info.filename
                if (
                    name.startswith("/")
                    or name.startswith("\\")
                    or ":" in name
                    or ".." in Path(name).parts
                ):
                    raise ForbiddenFileTypeError(f"Unsafe archive member path: {name!r}")
                if info.file_size < 0:
                    raise ForbiddenFileTypeError("Invalid negative entry size in archive")
                total_uncompressed += info.file_size
                if total_uncompressed > max_uncompressed_bytes:
                    raise ForbiddenFileTypeError(
                        f"Archive uncompressed size exceeds limit ({total_uncompressed} > {max_uncompressed_bytes})"
                    )
                names.add(name)

            compressed_size = max(1, len(data))
            if total_uncompressed > 1024 * 1024 and (total_uncompressed / compressed_size) > max_ratio:
                raise ForbiddenFileTypeError("Suspicious archive compression ratio (potential zip-bomb)")

            if "word/document.xml" in names and "[Content_Types].xml" in names:
                return "docx"
            if "xl/workbook.xml" in names and "[Content_Types].xml" in names:
                return "xlsx"
            return "zip"
    except zipfile.BadZipFile as exc:
        raise ForbiddenFileTypeError(f"Corrupted ZIP archive: {exc}") from exc


def detect_magic_format(
    data: bytes,
    *,
    max_zip_uncompressed_bytes: int = DEFAULT_MAX_ZIP_UNCOMPRESSED_BYTES,
    max_zip_entries: int = DEFAULT_MAX_ZIP_ENTRIES,
    max_zip_ratio: float = DEFAULT_MAX_ZIP_RATIO,
    allow_text: bool = False,
) -> Tuple[str, str, str]:
    """Identify file format strictly by magic bytes (pure Python, no `libmagic`).

    Returns `(detected_type, mime_type, canonical_extension)`.
    Raises `ForbiddenFileTypeError` for executables, scripts, zip-bombs, or unknown binary data.
    """
    if not isinstance(data, (bytes, bytearray)) or len(data) == 0:
        raise ForbiddenFileTypeError("Empty payload")
    raw = bytes(data)

    _check_forbidden_magic(raw)

    detected: Optional[str] = None
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        detected = "png"
    elif raw.startswith(b"\xff\xd8\xff"):
        detected = "jpeg"
    elif raw.startswith(b"GIF87a") or raw.startswith(b"GIF89a"):
        detected = "gif"
    elif len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        detected = "webp"
    elif raw.startswith(b"%PDF-"):
        detected = "pdf"
    elif raw.startswith(b"OggS"):
        detected = "ogg"
    elif raw.startswith(b"ID3") or (
        len(raw) >= 2 and raw[0] == 0xFF and (raw[1] & 0xE0) == 0xE0 and (raw[1] & 0x06) != 0x00
    ):
        detected = "mp3"
    elif len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
        detected = "wav"
    elif raw.startswith(b"PK\x03\x04") or raw.startswith(b"PK\x05\x06"):
        detected = _inspect_zip_container(
            raw,
            max_uncompressed_bytes=max_zip_uncompressed_bytes,
            max_entries=max_zip_entries,
            max_ratio=max_zip_ratio,
        )
    elif allow_text and b"\x00" not in raw:
        try:
            raw.decode("utf-8")
            detected = "txt"
        except UnicodeDecodeError:
            pass

    if detected is None:
        raise ForbiddenFileTypeError("Unsupported or unrecognized file magic bytes")

    mime_type, ext = _FORMAT_METADATA[detected]
    return detected, mime_type, ext


def sanitize_filename(filename: Optional[str], *, fallback_stem: str = "file", default_ext: str = "") -> str:
    """Produce a safe single-segment filename without directory traversal characters."""
    raw = (filename or "").strip()
    if raw:
        # Strip any path components safely before sanitizing
        raw = raw.replace("\\", "/").split("/")[-1]
    raw = raw.lstrip(".")
    if not raw or raw in (".", ".."):
        stem = fallback_stem
        ext = default_ext
    else:
        p = Path(raw)
        stem = _SAFE_STEM_RE.sub("_", p.stem).strip("._-") or fallback_stem
        ext = _SAFE_STEM_RE.sub("", p.suffix.lower())
        if not ext and default_ext:
            ext = default_ext

    stem = stem[:80]
    if ext and not ext.startswith("."):
        ext = "." + ext
    return f"{stem}{ext}"


def resolve_safe_target_path(target_dir: Path, filename: str) -> Path:
    """Validate `filename` is a single safe file inside `target_dir` (no traversal, no symlinks).

    Patterned after `backend.dashboard.router.resolve_safe_diary_path`.
    """
    if not isinstance(filename, str) or not filename.strip():
        raise UnsafePathError("Empty target filename")
    if (
        "\\" in filename
        or "/" in filename
        or "\x00" in filename
        or ":" in filename
        or ".." in filename
        or any(ord(ch) < 32 for ch in filename)
    ):
        raise UnsafePathError(f"Unsafe path characters in filename: {filename!r}")
    if filename in (".", "..") or filename.startswith("."):
        raise UnsafePathError(f"Hidden or relative filename not allowed: {filename!r}")

    if target_dir.is_symlink():
        raise UnsafePathError("Target directory cannot be a symlink")
    target_dir.mkdir(parents=True, exist_ok=True)
    base_resolved = target_dir.resolve(strict=False)

    candidate = target_dir / filename
    if candidate.is_symlink():
        raise UnsafePathError("Target file cannot be a symlink")

    resolved = candidate.resolve(strict=False)
    if not resolved.is_relative_to(base_resolved) or resolved.parent != base_resolved:
        raise UnsafePathError("Resolved target escapes target directory")
    return resolved


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


class DownloadSafetyGuard:
    """Enforces SSRF protection, streaming size limits, magic-byte validation, and SHA-256 dedup."""

    def __init__(
        self,
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        allow_http: bool = False,
        allowed_domains: Optional[Sequence[str]] = None,
        max_zip_uncompressed_bytes: int = DEFAULT_MAX_ZIP_UNCOMPRESSED_BYTES,
        max_zip_entries: int = DEFAULT_MAX_ZIP_ENTRIES,
        max_zip_ratio: float = DEFAULT_MAX_ZIP_RATIO,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        client_factory: Optional[Callable[..., httpx.AsyncClient]] = None,
    ) -> None:
        self.max_bytes = max(1, int(max_bytes))
        self.max_redirects = max(0, int(max_redirects))
        self.timeout_seconds = max(0.5, float(timeout_seconds))
        self.allow_http = bool(allow_http)
        self.allowed_domains: Optional[Tuple[str, ...]] = (
            tuple(d.strip().lower().lstrip(".") for d in allowed_domains if d and d.strip())
            if allowed_domains
            else None
        )
        self.max_zip_uncompressed_bytes = max(1024, int(max_zip_uncompressed_bytes))
        self.max_zip_entries = max(1, int(max_zip_entries))
        self.max_zip_ratio = max(1.0, float(max_zip_ratio))
        self._transport = transport
        self._client_factory = client_factory

    def _allowed_schemes(self) -> Set[str]:
        return {"https", "http"} if self.allow_http else {"https"}

    def _validate_domain_allowlist(self, hostname: str) -> None:
        if not self.allowed_domains:
            return
        host = hostname.lower().rstrip(".")
        for allowed in self.allowed_domains:
            if host == allowed or host.endswith("." + allowed):
                return
        raise UnsafeURLError(f"Domain {hostname!r} is not in allowed_domains")

    def validate_url(self, url: str) -> Tuple[str, List[str]]:
        """Synchronously validate URL scheme, host, and every DNS-resolved IP against SSRF."""
        if not isinstance(url, str) or not url.strip():
            raise UnsafeURLError("URL must be a non-empty string")
        cleaned_url = url.strip()
        if any(ord(ch) < 32 for ch in cleaned_url):
            raise UnsafeURLError("URL contains control characters")

        parsed = urlsplit(cleaned_url)
        scheme = (parsed.scheme or "").lower()
        if scheme not in self._allowed_schemes():
            raise UnsafeURLError(f"URL scheme {scheme!r} is not allowed")

        if parsed.username or parsed.password:
            raise UnsafeURLError("Embedded URL credentials are not allowed")

        hostname = parsed.hostname
        if not hostname:
            raise UnsafeURLError("URL must include a hostname")

        self._validate_domain_allowlist(hostname)

        try:
            port = parsed.port or (443 if scheme == "https" else 80)
        except ValueError as exc:
            raise UnsafeURLError(f"Invalid port in URL: {exc}") from exc

        literal_ip = _parse_ip_literal(hostname)
        if literal_ip is not None:
            if _is_blocked_ip(literal_ip):
                raise UnsafeURLError(f"Blocked non-public IP literal: {literal_ip}")
            return cleaned_url, [str(literal_ip)]

        try:
            addr_infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise UnsafeURLError(f"DNS resolution failed for {hostname!r}: {exc}") from exc

        if not addr_infos:
            raise UnsafeURLError(f"DNS returned no addresses for {hostname!r}")

        resolved_ips: List[str] = []
        for info in addr_infos:
            sockaddr = info[4]
            if not sockaddr:
                continue
            raw_ip = str(sockaddr[0])
            ip_obj = _parse_ip_literal(raw_ip)
            if ip_obj is None:
                raise UnsafeURLError(f"Unparseable resolved IP {raw_ip!r} for {hostname!r}")
            if _is_blocked_ip(ip_obj):
                raise UnsafeURLError(f"SSRF blocked: {hostname!r} resolved to {ip_obj}")
            if str(ip_obj) not in resolved_ips:
                resolved_ips.append(str(ip_obj))

        if not resolved_ips:
            raise UnsafeURLError(f"No valid IP addresses resolved for {hostname!r}")

        return cleaned_url, resolved_ips

    async def validate_url_async(self, url: str) -> Tuple[str, List[str]]:
        return await asyncio.to_thread(self.validate_url, url)

    def validate_bytes(
        self,
        data: bytes,
        *,
        filename: Optional[str] = None,
        allowed_types: Optional[Sequence[str]] = None,
        allow_text: bool = False,
        max_bytes: Optional[int] = None,
    ) -> ValidatedPayload:
        """Validate raw bytes against size limits, blacklisted extensions/magic, and allowed types."""
        limit = self.max_bytes if max_bytes is None else max(1, int(max_bytes))
        _check_extension_blacklist(filename)

        if not isinstance(data, (bytes, bytearray)):
            raise ForbiddenFileTypeError("Payload must be bytes")
        raw = bytes(data)
        if len(raw) > limit:
            raise PayloadTooLargeError(f"Payload size {len(raw)} exceeds max_bytes={limit}")

        detected_type, mime_type, canonical_ext = detect_magic_format(
            raw,
            max_zip_uncompressed_bytes=self.max_zip_uncompressed_bytes,
            max_zip_entries=self.max_zip_entries,
            max_zip_ratio=self.max_zip_ratio,
            allow_text=allow_text,
        )

        if allowed_types is not None:
            allowed_set = {str(t).strip().lower() for t in allowed_types}
            if detected_type not in allowed_set:
                raise ForbiddenFileTypeError(
                    f"Detected type {detected_type!r} is not in allowed_types={sorted(allowed_set)}"
                )

        digest = hashlib.sha256(raw).hexdigest()
        return ValidatedPayload(
            data=raw,
            sha256=digest,
            detected_type=detected_type,
            mime_type=mime_type,
            extension=canonical_ext,
            size_bytes=len(raw),
        )

    def _find_duplicate_by_sha256(self, target_dir: Path, sha256: str, size_bytes: int) -> Optional[Path]:
        if not target_dir.is_dir() or target_dir.is_symlink():
            return None
        base_resolved = target_dir.resolve(strict=False)
        for item in target_dir.iterdir():
            if item.is_symlink() or item.name.endswith(".part") or item.name.startswith("."):
                continue
            try:
                resolved = item.resolve(strict=False)
                if not resolved.is_file() or resolved.parent != base_resolved:
                    continue
                if resolved.stat().st_size != size_bytes:
                    continue
                if _sha256_file(resolved) == sha256:
                    return resolved
            except OSError:
                continue
        return None

    def save_bytes_safely(
        self,
        data: bytes,
        target_dir: Union[str, Path],
        filename: str,
        *,
        allowed_types: Optional[Sequence[str]] = None,
        allow_text: bool = False,
        max_bytes: Optional[int] = None,
        source_url: Optional[str] = None,
        deduplicate: bool = True,
    ) -> SafeSaveResult:
        """Validate payload + target path, deduplicate by SHA-256, and write atomically via `*.part`."""
        dir_path = Path(target_dir)
        payload = self.validate_bytes(
            data,
            filename=filename,
            allowed_types=allowed_types,
            allow_text=allow_text,
            max_bytes=max_bytes,
        )

        # Enforce strict path-traversal / symlink validation on caller-supplied filename first
        candidate_path = resolve_safe_target_path(dir_path, filename)

        if deduplicate:
            existing = self._find_duplicate_by_sha256(dir_path, payload.sha256, payload.size_bytes)
            if existing is not None:
                try:
                    os.utime(existing, None)
                except OSError:
                    pass
                return SafeSaveResult(
                    path=existing,
                    sha256=payload.sha256,
                    size_bytes=payload.size_bytes,
                    detected_type=payload.detected_type,
                    mime_type=payload.mime_type,
                    deduplicated=True,
                    source_url=source_url,
                )

        # Avoid clobbering an existing file with different contents
        if candidate_path.exists():
            stem = candidate_path.stem[:64]
            ext = candidate_path.suffix or payload.extension
            alt_name = f"{stem}_{payload.sha256[:12]}{ext}"
            candidate_path = resolve_safe_target_path(dir_path, alt_name)

        part_path = dir_path / f".{uuid.uuid4().hex}.part"
        try:
            with open(part_path, "wb") as handle:
                handle.write(payload.data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(part_path, candidate_path)
        except BaseException:
            try:
                if part_path.exists():
                    part_path.unlink()
            except OSError:
                pass
            raise

        return SafeSaveResult(
            path=candidate_path,
            sha256=payload.sha256,
            size_bytes=payload.size_bytes,
            detected_type=payload.detected_type,
            mime_type=payload.mime_type,
            deduplicated=False,
            source_url=source_url,
        )

    def _build_client(self) -> httpx.AsyncClient:
        if self._client_factory is not None:
            return self._client_factory()
        kwargs: Dict[str, Any] = {
            "follow_redirects": False,
            "timeout": self.timeout_seconds,
            "trust_env": False,
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.AsyncClient(**kwargs)

    async def fetch_bytes(
        self,
        url: str,
        *,
        max_bytes: Optional[int] = None,
        allowed_types: Optional[Sequence[str]] = None,
        filename_hint: Optional[str] = None,
    ) -> ValidatedPayload:
        """Fetch URL safely with per-hop SSRF re-validation, manual redirects, and streaming byte cap."""
        limit = self.max_bytes if max_bytes is None else max(1, int(max_bytes))
        current_url = url
        hops = 0

        async with self._build_client() as client:
            while True:
                validated_url, _ = await self.validate_url_async(current_url)
                url_path_name = Path(urlsplit(validated_url).path).name
                _check_extension_blacklist(filename_hint or url_path_name)

                async with client.stream("GET", validated_url) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        location = resp.headers.get("location")
                        if not location:
                            raise UnsafeURLError(f"Redirect ({resp.status_code}) missing Location header")
                        hops += 1
                        if hops > self.max_redirects:
                            raise UnsafeURLError(f"Exceeded max_redirects={self.max_redirects}")
                        current_url = urljoin(validated_url, location)
                        continue

                    if resp.status_code >= 400:
                        raise DownloadSafetyError(f"Download failed with HTTP {resp.status_code}")

                    content_length_raw = resp.headers.get("content-length")
                    if content_length_raw is not None:
                        try:
                            declared_len = int(content_length_raw.strip())
                        except ValueError:
                            declared_len = -1
                        if declared_len > limit:
                            raise PayloadTooLargeError(
                                f"Declared Content-Length {declared_len} exceeds max_bytes={limit}"
                            )

                    buf = bytearray()
                    async for chunk in resp.aiter_bytes():
                        if not chunk:
                            continue
                        if len(buf) + len(chunk) > limit:
                            raise PayloadTooLargeError(
                                f"Streamed response exceeded max_bytes={limit}"
                            )
                        buf.extend(chunk)

                    effective_name = filename_hint or url_path_name or None
                    return self.validate_bytes(
                        bytes(buf),
                        filename=effective_name,
                        allowed_types=allowed_types,
                        allow_text=False,
                        max_bytes=limit,
                    )

    async def download_to_dir(
        self,
        url: str,
        target_dir: Union[str, Path],
        *,
        filename: Optional[str] = None,
        max_bytes: Optional[int] = None,
        allowed_types: Optional[Sequence[str]] = None,
        deduplicate: bool = True,
    ) -> SafeSaveResult:
        """Download URL through SSRF/stream/magic checks and atomically save into `target_dir`."""
        payload = await self.fetch_bytes(
            url,
            max_bytes=max_bytes,
            allowed_types=allowed_types,
            filename_hint=filename,
        )
        raw_url_name = Path(urlsplit(url).path).name
        if filename is not None:
            # Preserve exact caller-supplied filename so unsafe paths raise UnsafePathError
            target_name = filename
        else:
            target_name = sanitize_filename(
                raw_url_name,
                fallback_stem=payload.sha256[:16],
                default_ext=payload.extension,
            )

        return self.save_bytes_safely(
            payload.data,
            target_dir,
            target_name,
            allowed_types=allowed_types,
            max_bytes=max_bytes,
            source_url=url,
            deduplicate=deduplicate,
        )


__all__ = [
    "BLACKLISTED_EXTENSIONS",
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_REDIRECTS",
    "DownloadSafetyError",
    "DownloadSafetyGuard",
    "ForbiddenFileTypeError",
    "PayloadTooLargeError",
    "SafeSaveResult",
    "UnsafePathError",
    "UnsafeURLError",
    "ValidatedPayload",
    "detect_magic_format",
    "resolve_safe_target_path",
    "sanitize_filename",
]
