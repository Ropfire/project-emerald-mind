"""Read-only file access. Content is untrusted data, never instructions."""
import fnmatch
import os
from pathlib import Path
from typing import Dict, List, Optional

MAX_BYTES = 200_000
MAX_ENTRIES = 200
_BINARY_SNIFF = 4096

_DENY_FILENAMES = (
    ".env",
    ".env.*",
    "*_state.json",
    "*token*",
    "*secret*",
    "*pairing*",
    "*credential*",
    ".git-credentials",
    ".netrc",
    "_netrc",
    ".npmrc",
    ".pypirc",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "memory.db*",
    "telemetry.db*",
    "leak_samples.jsonl",
    "audit.log",
    "audit.log.*",
    "actions.log",
    "actions.log.*",
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
    "known_hosts",
    "authorized_keys",
)
_DENY_DIR_PARTS = frozenset({".ssh", ".gnupg", ".aws", ".monika"})


class FileAccessError(Exception):
    pass


def _has_windows_ads(raw_path: str) -> bool:
    """Detect Windows NTFS Alternate Data Streams (any ':' after drive prefix)."""
    text = str(raw_path or "").strip()
    if text.startswith("\\\\?\\") or text.startswith("\\\\.\\"):
        text = text[4:]
    if len(text) >= 2 and text[0].isalpha() and text[1] == ":":
        text = text[2:]
    return ":" in text


def _normalize_segment(part: str) -> str:
    return str(part or "").split(":", 1)[0].rstrip(" .").lower()


def _is_denied_path(resolved: Path) -> bool:
    raw_str = str(resolved)
    if os.name == "nt" and _has_windows_ads(raw_str):
        return True
    parts_norm = [_normalize_segment(part) for part in resolved.parts]
    if any(part in _DENY_DIR_PARTS for part in parts_norm):
        return True
    name_norm = _normalize_segment(resolved.name)
    if any(fnmatch.fnmatch(name_norm, pat) for pat in _DENY_FILENAMES):
        return True
    # Also catch paths containing sensitive folder segments in parent chain
    full_low = raw_str.replace("\\", "/").lower()
    for seg in _DENY_DIR_PARTS:
        if f"/{seg}/" in full_low or full_low.endswith(f"/{seg}"):
            return True
    return False


def _resolve(path: str) -> Path:
    if not path or not str(path).strip():
        raise FileAccessError("Путь не указан")
    expanded = os.path.expandvars(os.path.expanduser(str(path)))
    if os.name == "nt" and _has_windows_ads(expanded):
        raise FileAccessError("Доступ к чувствительному файлу или каталогу запрещён политикой безопасности")
    raw_candidate = Path(expanded)
    if _is_denied_path(raw_candidate):
        raise FileAccessError("Доступ к чувствительному файлу или каталогу запрещён политикой безопасности")
    resolved = raw_candidate.resolve()
    if _is_denied_path(resolved):
        raise FileAccessError("Доступ к чувствительному файлу или каталогу запрещён политикой безопасности")
    if not resolved.exists():
        raise FileAccessError("Файл или каталог не найден")
    return resolved


def read_text_file(path: str, offset: int = 0, limit: int = 400) -> Dict[str, object]:
    """Return a bounded slice of a UTF-8 text file."""
    target = _resolve(path)
    if not target.is_file():
        raise FileAccessError("Это не файл")

    with open(str(target), "rb") as handle:
        head = handle.read(_BINARY_SNIFF)
        if b"\x00" in head:
            raise FileAccessError("Похоже на бинарный файл; чтение не поддерживается")
        handle.seek(0)
        raw = handle.read(MAX_BYTES)

    try:
        text = raw.decode("utf-8", "replace")
    except Exception as exc:  # pragma: no cover - defensive
        raise FileAccessError("Не удалось декодировать файл: %s" % exc)

    lines = text.splitlines()
    start = max(0, int(offset))
    end = min(len(lines), start + max(1, min(int(limit), 2000)))
    return {
        "path": str(target),
        "lines_total": len(lines),
        "offset": start,
        "returned": end - start,
        "truncated": len(raw) >= MAX_BYTES,
        "content": "\n".join(lines[start:end]),
    }


def list_directory(path: str) -> Dict[str, object]:
    target = _resolve(path)
    if not target.is_dir():
        raise FileAccessError("Это не каталог")
    entries: List[Dict[str, object]] = []
    for child in sorted(target.iterdir(), key=lambda item: item.name.lower())[:MAX_ENTRIES]:
        try:
            if _is_denied_path(child.resolve()):
                continue
            is_dir = child.is_dir()
            size = child.stat().st_size
        except OSError:
            continue
        entries.append({"name": child.name, "type": "dir" if is_dir else "file", "size": size})
    return {"path": str(target), "entries": entries, "count": len(entries)}
