"""Safe check-and-offer / manual-archive updater for Project Emerald Mind (Lite & Desktop).

Guarantees:
- Never overwrites running Python files from inside the server process: stages verified
  updates and writes `backend/data/pending_update.json` for `EmeraldMindLauncher.exe`.
- Verifies SHA-256 checksums and rejects zip-slip / absolute / parent-traversal entries.
- Backs up `memory.db` via SQLite online `.backup()` API (WAL-safe) plus `config.yaml` and `.env`.
- Keeps at most 3 timestamped backups and supports explicit rollback queuing.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
import psutil

from backend.config import PROJECT_ROOT

MAX_UPDATE_ZIP_BYTES = 64 * 1024 * 1024
MIN_FREE_DISK_BYTES = 200 * 1024 * 1024
MAX_BACKUPS_KEEP = 3
_CHECK_CACHE_TTL_SECONDS = 3600.0
_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?$")


def read_current_version(project_root: Path = PROJECT_ROOT) -> str:
    vf = Path(project_root) / "VERSION"
    if vf.is_file():
        txt = vf.read_text(encoding="utf-8", errors="ignore").strip()
        if txt:
            return txt
    return "0.0.0"


def parse_semver(version: str) -> Tuple[int, int, int, int, str]:
    """Return sortable tuple where stable > prerelease for identical major.minor.patch."""
    m = _SEMVER_RE.match(str(version or "").strip())
    if not m:
        return (0, 0, 0, 0, str(version or ""))
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    pre = m.group(4) or ""
    is_stable = 1 if not pre else 0
    return (major, minor, patch, is_stable, pre)


def is_newer_version(candidate: str, current: str) -> bool:
    return parse_semver(candidate) > parse_semver(current)


def is_mas_running() -> bool:
    """Detect whether DDLC.exe is currently running (never swap submod files while active)."""
    try:
        for proc in psutil.process_iter(["name"]):
            name = str(proc.info.get("name") or "").lower()
            if name in ("ddlc.exe", "ddlc"):
                return True
    except Exception:
        pass
    return False


def compute_sha256(file_path: Path) -> str:
    h = hashlib.sha256()
    with open(file_path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def parse_sha256sums(text: str) -> Dict[str, str]:
    """Parse standard `<hex>  <filename>` checksum lines."""
    out: Dict[str, str] = {}
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest, fname = parts[0].strip().lower(), parts[1].strip().lstrip("*").replace("\\", "/")
        if re.fullmatch(r"[0-9a-f]{64}", digest):
            out[Path(fname).name] = digest
            out[fname] = digest
    return out


def validate_safe_zip(zip_path: Path) -> List[str]:
    """Reject zip-slip traversal, absolute paths, drive letters, and symlinks."""
    members: List[str] = []
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
                raise ValueError(f"Unsafe absolute path in update archive: {info.filename}")
            parts = [p for p in name.split("/") if p]
            if ".." in parts:
                raise ValueError(f"Zip-slip traversal entry rejected: {info.filename}")
            # Reject POSIX symlink entries if present (external_attr upper bits 0o120000)
            if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                raise ValueError(f"Symlink entry rejected in update archive: {info.filename}")
            members.append(name)
    return members


def safe_extract_zip(zip_path: Path, dest_dir: Path) -> List[str]:
    members = validate_safe_zip(zip_path)
    dest_resolved = dest_dir.resolve()
    dest_resolved.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            target = (dest_resolved / info.filename).resolve()
            target.relative_to(dest_resolved)
            zf.extract(info, path=dest_resolved)
    return members


def backup_sqlite_online(src_db: Path, dst_db: Path) -> None:
    """Create a WAL-consistent online SQLite backup without risking partial copies."""
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    src_conn = sqlite3.connect(str(src_db), timeout=10.0)
    try:
        dst_conn = sqlite3.connect(str(dst_db), timeout=10.0)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
    finally:
        src_conn.close()


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(str(tmp), str(path))


@dataclass
class BackupResult:
    backup_dir: Path
    files: List[str]


class UpdateManager:
    """Manages version checks, checksum-verified staging, SQLite online backups, and rollback queues."""

    def __init__(self, project_root: Optional[Path] = None, data_dir: Optional[Path] = None) -> None:
        self.project_root = Path(project_root or PROJECT_ROOT).resolve()
        self.data_dir = Path(data_dir or (self.project_root / "backend" / "data")).resolve()
        self.updates_dir = self.data_dir / "updates"
        self.staging_dir = self.updates_dir / "staging"
        self.backups_dir = self.data_dir / "backups"
        self.pending_path = self.data_dir / "pending_update.json"
        self.status_path = self.data_dir / "update_status.json"
        self._last_check_ts: float = 0.0
        self._cached_release: Optional[Dict[str, Any]] = None

    def _read_status_file(self) -> Dict[str, Any]:
        if not self.status_path.is_file():
            return {}
        try:
            return json.loads(self.status_path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def list_backups(self) -> List[Dict[str, Any]]:
        if not self.backups_dir.is_dir():
            return []
        items: List[Dict[str, Any]] = []
        for entry in sorted(self.backups_dir.iterdir(), reverse=True):
            if not entry.is_dir():
                continue
            meta_file = entry / "backup_meta.json"
            meta: Dict[str, Any] = {}
            if meta_file.is_file():
                try:
                    meta = json.loads(meta_file.read_text(encoding="utf-8"))
                except Exception:
                    meta = {}
            items.append({
                "id": entry.name,
                "version": meta.get("version", "unknown"),
                "created_at": meta.get("created_at", ""),
                "files": meta.get("files", []),
            })
        return items

    def get_status(self, updates_cfg: Any) -> Dict[str, Any]:
        current_version = read_current_version(self.project_root)
        status_file = self._read_status_file()
        pending: Optional[Dict[str, Any]] = None
        if self.pending_path.is_file():
            try:
                pending = json.loads(self.pending_path.read_text(encoding="utf-8"))
            except Exception:
                pending = None
        return {
            "current_version": current_version,
            "mode": str(getattr(updates_cfg, "mode", "manual") or "manual"),
            "enabled": bool(getattr(updates_cfg, "enabled", False)),
            "channel": str(getattr(updates_cfg, "channel", "prerelease") or "prerelease"),
            "github_repo": str(getattr(updates_cfg, "github_repo", "Ropfire/project-emerald-mind") or ""),
            "mas_running": is_mas_running(),
            "pending_update": pending,
            "latest_release": self._cached_release,
            "update_available": bool(
                self._cached_release
                and is_newer_version(str(self._cached_release.get("tag") or ""), current_version)
            ),
            "last_check_ts": self._last_check_ts or status_file.get("last_check_ts"),
            "last_error": status_file.get("last_error"),
            "last_apply_result": status_file.get("last_apply_result"),
            "backups": self.list_backups(),
        }

    def create_backup(self, current_version: Optional[str] = None) -> BackupResult:
        ver = current_version or read_current_version(self.project_root)
        ts = time.strftime("%Y%m%d-%H%M%S")
        bdir = self.backups_dir / f"{ver}-{ts}"
        bdir.mkdir(parents=True, exist_ok=True)
        saved: List[str] = []

        db_src = self.data_dir / "memory.db"
        if db_src.is_file():
            backup_sqlite_online(db_src, bdir / "memory.db")
            saved.append("memory.db")

        for rel_name in ("config.yaml", ".env"):
            src = self.project_root / "backend" / rel_name
            if src.is_file():
                shutil.copy2(str(src), str(bdir / rel_name))
                saved.append(rel_name)

        manifest_src = self.data_dir / "update_manifest.json"
        if manifest_src.is_file():
            shutil.copy2(str(manifest_src), str(bdir / "update_manifest.json"))
            saved.append("update_manifest.json")

        _atomic_write_json(
            bdir / "backup_meta.json",
            {"version": ver, "created_at": ts, "files": saved},
        )
        self._prune_backups()
        return BackupResult(backup_dir=bdir, files=saved)

    def _prune_backups(self) -> None:
        if not self.backups_dir.is_dir():
            return
        dirs = sorted([d for d in self.backups_dir.iterdir() if d.is_dir()], reverse=True)
        for old in dirs[MAX_BACKUPS_KEEP:]:
            shutil.rmtree(str(old), ignore_errors=True)

    async def check_github_releases(self, updates_cfg: Any, *, force: bool = False) -> Dict[str, Any]:
        mode = str(getattr(updates_cfg, "mode", "manual") or "manual")
        enabled = bool(getattr(updates_cfg, "enabled", False))
        if not enabled or mode != "notify":
            return {
                "ok": True,
                "status": "manual_mode",
                "message": "Автопроверка GitHub выключена (режим локальных архивов .zip).",
                "current_version": read_current_version(self.project_root),
                "update_available": False,
            }
        repo = str(getattr(updates_cfg, "github_repo", "") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            return {"ok": False, "status": "invalid_repo", "message": "Некорректный github_repo."}

        now = time.time()
        if not force and self._cached_release and (now - self._last_check_ts) < _CHECK_CACHE_TTL_SECONDS:
            cur = read_current_version(self.project_root)
            return {
                "ok": True,
                "status": "cached",
                "current_version": cur,
                "latest_release": self._cached_release,
                "update_available": is_newer_version(str(self._cached_release.get("tag") or ""), cur),
            }

        channel = str(getattr(updates_cfg, "channel", "prerelease") or "prerelease")
        url = f"https://api.github.com/repos/{repo}/releases"
        proxy = os.getenv("HTTPS_PROXY") or os.getenv("HTTP_PROXY") or None
        client_kwargs: Dict[str, Any] = {"timeout": 10.0, "trust_env": True}
        if proxy:
            client_kwargs["proxy"] = proxy

        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                resp = await client.get(url, headers={"Accept": "application/vnd.github+json"})
            if resp.status_code == 404:
                return {
                    "ok": False,
                    "status": "repo_private_or_no_releases",
                    "message": "Репозиторий недоступен (приватный или нет релизов). Используйте обновление из .zip.",
                }
            resp.raise_for_status()
            releases = resp.json() or []
        except Exception as exc:
            return {"ok": False, "status": "network_error", "message": f"Не удалось проверить релизы: {exc}"}

        chosen = None
        for rel in releases:
            if not isinstance(rel, dict) or rel.get("draft"):
                continue
            if channel == "stable" and rel.get("prerelease"):
                continue
            chosen = rel
            break
        if not chosen:
            self._last_check_ts = now
            return {"ok": True, "status": "up_to_date", "update_available": False, "current_version": read_current_version(self.project_root)}

        zip_asset = None
        sums_asset = None
        for asset in chosen.get("assets") or []:
            aname = str(asset.get("name") or "")
            if aname.startswith("emerald-mind-lite-") and aname.endswith(".zip"):
                zip_asset = asset
            elif aname == "SHA256SUMS.txt":
                sums_asset = asset

        info = {
            "tag": str(chosen.get("tag_name") or ""),
            "name": str(chosen.get("name") or chosen.get("tag_name") or ""),
            "published_at": str(chosen.get("published_at") or ""),
            "prerelease": bool(chosen.get("prerelease")),
            "changelog_md": str(chosen.get("body") or "")[:4000],
            "asset_name": str((zip_asset or {}).get("name") or ""),
            "asset_url": str((zip_asset or {}).get("browser_download_url") or ""),
            "size_bytes": int((zip_asset or {}).get("size") or 0),
            "sha256sums_url": str((sums_asset or {}).get("browser_download_url") or ""),
        }
        self._cached_release = info
        self._last_check_ts = now
        cur = read_current_version(self.project_root)
        st = self._read_status_file()
        st["last_check_ts"] = now
        st["last_error"] = None
        _atomic_write_json(self.status_path, st)
        return {
            "ok": True,
            "status": "ok",
            "current_version": cur,
            "latest_release": info,
            "update_available": is_newer_version(info["tag"], cur),
        }

    def prepare_local_archive(
        self,
        zip_path: Path,
        *,
        expected_sha256: Optional[str] = None,
        allow_unverified: bool = False,
        source_label: str = "local_zip",
    ) -> Dict[str, Any]:
        zip_path = Path(zip_path).resolve()
        if not zip_path.is_file():
            raise FileNotFoundError(f"Update archive not found: {zip_path}")
        size = zip_path.stat().st_size
        if size <= 0 or size > MAX_UPDATE_ZIP_BYTES:
            raise ValueError(f"Update archive size out of bounds: {size} bytes")

        self.updates_dir.mkdir(parents=True, exist_ok=True)
        free_bytes = shutil.disk_usage(str(self.updates_dir)).free
        if free_bytes < MIN_FREE_DISK_BYTES:
            raise RuntimeError(f"Недостаточно свободного места на диске ({free_bytes // (1024*1024)} МБ < 200 МБ)")

        actual_sha = compute_sha256(zip_path)
        exp = (expected_sha256 or "").strip().lower()
        if exp:
            if actual_sha != exp:
                raise ValueError(f"SHA-256 mismatch: expected {exp}, got {actual_sha}")
        elif not allow_unverified:
            raise ValueError("SHA-256 checksum is required unless allow_unverified=true")

        # Validate zip entries before creating backup or extracting
        validate_safe_zip(zip_path)

        if self.staging_dir.exists():
            shutil.rmtree(str(self.staging_dir), ignore_errors=True)
        self.staging_dir.mkdir(parents=True, exist_ok=True)
        safe_extract_zip(zip_path, self.staging_dir)

        staged_root = self._detect_staged_root(self.staging_dir)
        new_version = read_current_version(staged_root)
        old_version = read_current_version(self.project_root)

        backup = self.create_backup(old_version)
        mas_running = is_mas_running()

        pending = {
            "action": "apply",
            "source": source_label,
            "from_version": old_version,
            "to_version": new_version,
            "staged_root": str(staged_root),
            "backup_dir": str(backup.backup_dir),
            "sha256": actual_sha,
            "sha256_verified": bool(exp),
            "mas_running_at_prepare": mas_running,
            "submod_pending": mas_running,
            "prepared_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        _atomic_write_json(self.pending_path, pending)
        return {
            "ok": True,
            "ready": True,
            "requires_restart": True,
            "mas_running": mas_running,
            "from_version": old_version,
            "to_version": new_version,
            "sha256": actual_sha,
            "backup_id": backup.backup_dir.name,
        }

    def _detect_staged_root(self, staging: Path) -> Path:
        if (staging / "backend").is_dir():
            return staging
        subdirs = [d for d in staging.iterdir() if d.is_dir()]
        if len(subdirs) == 1 and (subdirs[0] / "backend").is_dir():
            return subdirs[0]
        raise ValueError("Invalid update archive: missing backend/ directory")

    def queue_rollback(self, backup_id: Optional[str] = None) -> Dict[str, Any]:
        backups = self.list_backups()
        if not backups:
            return {"ok": False, "message": "Нет доступных резервных копий для отката."}
        target = None
        if backup_id:
            target = next((b for b in backups if b["id"] == backup_id), None)
            if target is None:
                return {"ok": False, "message": f"Бэкап не найден: {backup_id}"}
        else:
            target = backups[0]
        pending = {
            "action": "rollback",
            "backup_id": target["id"],
            "backup_dir": str(self.backups_dir / target["id"]),
            "to_version": target.get("version", "unknown"),
            "prepared_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        _atomic_write_json(self.pending_path, pending)
        return {
            "ok": True,
            "ready": True,
            "requires_restart": True,
            "backup_id": target["id"],
            "to_version": target.get("version", "unknown"),
        }
