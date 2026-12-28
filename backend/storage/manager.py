"""Unified storage manager for Monika AI Agent (legacy & MONIKA_DATA_DIR portable modes)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple, Union
import uuid
import zipfile

logger = logging.getLogger("monika.storage")

DEFAULT_CACHE_MAX_MB = 500.0
DEFAULT_DROPS_TTL_DAYS = 7

# Canonical cache category names -> relative paths under cache_root
CACHE_CATEGORY_RELPATHS: Dict[str, Path] = {
    "memes_web": Path("memes") / "web",
    "memes_generated": Path("memes") / "generated",
    "memes": Path("memes"),
    "drops_ttl_7d": Path("drops_ttl_7d"),
    "drops": Path("drops_ttl_7d"),
    "tts_disk": Path("tts_disk"),
    "tts": Path("tts_disk"),
    "vision_frames": Path("vision_frames"),
    "vision": Path("vision_frames"),
    "downloads_tmp": Path("downloads_tmp"),
    "downloads": Path("downloads_tmp"),
}

# Leaf cache directories to preserve when clearing or pruning
_CANONICAL_CACHE_LEAVES: Tuple[Path, ...] = (
    Path("memes") / "web",
    Path("memes") / "generated",
    Path("drops_ttl_7d"),
    Path("tts_disk"),
    Path("vision_frames"),
    Path("downloads_tmp"),
)

_SQLITE_SIDE_NAMES = {"memory.db", "memory.db-wal", "memory.db-shm", "memory.db-journal"}


@dataclass(frozen=True)
class _CacheFileEntry:
    path: Path
    rel_path: str
    size_bytes: int
    atime: float
    mtime: float

    @property
    def lru_ts(self) -> float:
        return max(self.atime, self.mtime)


def _is_symlink_or_inside_symlink(path: Path, root: Path) -> bool:
    """Return True if `path` or any component between `root` and `path` is a symlink."""
    try:
        if root.is_symlink() or path.is_symlink():
            return True
        root_abs = root.absolute()
        cur = path.absolute()
        while cur != root_abs:
            if cur.is_symlink():
                return True
            parent = cur.parent
            if parent == cur:
                break
            cur = parent
    except OSError:
        return True
    return False


def _safe_walk_files(root: Path) -> Iterable[Tuple[Path, os.stat_result]]:
    """Yield `(file_path, stat_result)` for non-symlink regular files strictly inside `root`."""
    if not root.exists() or root.is_symlink() or not root.is_dir():
        return
    base_resolved = root.resolve(strict=False)

    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current_dir = Path(dirpath)
        # Prune symlink subdirectories so we never traverse outside `root`
        kept_dirs: List[str] = []
        for dname in dirnames:
            sub = current_dir / dname
            if not sub.is_symlink():
                kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in filenames:
            fpath = current_dir / fname
            if fpath.is_symlink():
                continue
            try:
                resolved = fpath.resolve(strict=False)
                if not resolved.is_relative_to(base_resolved):
                    continue
                st = fpath.lstat()
            except OSError:
                continue
            if not os.path.stat.S_ISREG(st.st_mode):
                continue
            yield fpath, st


def _dir_stats(directory: Path, *, exclude_names: Optional[Set[str]] = None) -> Dict[str, Any]:
    total_bytes = 0
    file_count = 0
    for fpath, st in _safe_walk_files(directory):
        if exclude_names and fpath.name in exclude_names:
            continue
        total_bytes += int(st.st_size)
        file_count += 1
    return {
        "bytes": total_bytes,
        "mb": round(total_bytes / (1024 * 1024), 4),
        "file_count": file_count,
    }


def _sqlite_files_stats(db_path: Path) -> Dict[str, Any]:
    total_bytes = 0
    file_count = 0
    for suffix in ("", "-wal", "-shm", "-journal"):
        candidate = Path(f"{db_path}{suffix}")
        if candidate.is_symlink():
            continue
        try:
            if candidate.is_file():
                total_bytes += int(candidate.stat().st_size)
                file_count += 1
        except OSError:
            continue
    return {
        "bytes": total_bytes,
        "mb": round(total_bytes / (1024 * 1024), 4),
        "file_count": file_count,
    }


def _backup_sqlite_file(src_db: Path, dst_db: Path) -> None:
    """Create a consistent SQLite backup (WAL-safe) via `sqlite3.Connection.backup()`."""
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    src_conn: Optional[sqlite3.Connection] = None
    dst_conn: Optional[sqlite3.Connection] = None
    try:
        src_conn = sqlite3.connect(str(src_db), timeout=10.0)
        dst_conn = sqlite3.connect(str(dst_db))
        with dst_conn:
            src_conn.backup(dst_conn)
    finally:
        if dst_conn is not None:
            try:
                dst_conn.close()
            except Exception:
                pass
        if src_conn is not None:
            try:
                src_conn.close()
            except Exception:
                pass


class StorageManager:
    """Centralized path resolver, cache quota manager, and safe personal backup builder.

    Modes:
    - Legacy / Portable mode (when `MONIKA_DATA_DIR` and `config.storage.data_dir` are unset):
      preserves `backend/data/memory.db` and `memory_diary/` while placing new subfolders
      under `backend/data/personal/` and `backend/data/cache/`.
    - Custom data dir mode (when `MONIKA_DATA_DIR` or `data_dir` is set):
      organizes everything cleanly into `<data_dir>/personal/` and `<data_dir>/cache/`.
    """

    def __init__(
        self,
        data_dir: Optional[Union[str, Path]] = None,
        *,
        config: Optional[Any] = None,
        project_root: Optional[Union[str, Path]] = None,
        cache_max_mb: Optional[float] = None,
        drops_ttl_days: Optional[int] = None,
        create_dirs: bool = True,
    ) -> None:
        default_root = Path(__file__).resolve().parents[2]
        self.project_root = Path(project_root).resolve(strict=False) if project_root is not None else default_root
        self._config = config

        storage_cfg = getattr(config, "storage", None) if config is not None else None

        if data_dir is not None:
            raw_data_dir = str(data_dir).strip()
        else:
            env_dir = os.getenv("MONIKA_DATA_DIR", "").strip()
            cfg_dir = str(getattr(storage_cfg, "data_dir", "") or "").strip() if storage_cfg is not None else ""
            raw_data_dir = env_dir or cfg_dir

        if cache_max_mb is not None:
            resolved_cache_mb = float(cache_max_mb)
        else:
            env_cache_mb = os.getenv("MONIKA_CACHE_MAX_MB", "").strip()
            if env_cache_mb:
                resolved_cache_mb = float(env_cache_mb)
            elif storage_cfg is not None and getattr(storage_cfg, "cache_max_mb", None) is not None:
                resolved_cache_mb = float(storage_cfg.cache_max_mb)
            else:
                resolved_cache_mb = DEFAULT_CACHE_MAX_MB
        self.cache_max_mb: float = max(0.0, resolved_cache_mb)

        if drops_ttl_days is not None:
            resolved_ttl_days = int(drops_ttl_days)
        else:
            env_ttl = os.getenv("MONIKA_DROPS_TTL_DAYS", "").strip()
            if env_ttl:
                resolved_ttl_days = int(env_ttl)
            elif storage_cfg is not None and getattr(storage_cfg, "drops_ttl_days", None) is not None:
                resolved_ttl_days = int(storage_cfg.drops_ttl_days)
            else:
                resolved_ttl_days = DEFAULT_DROPS_TTL_DAYS
        self.drops_ttl_days: int = max(1, resolved_ttl_days)

        if raw_data_dir:
            self.mode = "custom"
            self.data_dir: Optional[Path] = Path(raw_data_dir).expanduser().resolve(strict=False)
            self.personal_root = self.data_dir / "personal"
            self.cache_root = self.data_dir / "cache"
            self.memory_db_path = self.personal_root / "memory.db"
            self.diary_dir = self.personal_root / "diary"
        else:
            self.mode = "legacy"
            self.data_dir = None
            self.personal_root = self.project_root / "backend" / "data" / "personal"
            self.cache_root = self.project_root / "backend" / "data" / "cache"

            mem_cfg = getattr(config, "memory", None) if config is not None else None
            if mem_cfg is not None and hasattr(mem_cfg, "get_resolved_db_path"):
                self.memory_db_path = Path(mem_cfg.get_resolved_db_path())
            elif project_root is None and os.getenv("MONIKA_MEMORY_DB", "").strip():
                p = Path(os.getenv("MONIKA_MEMORY_DB", "").strip())
                self.memory_db_path = p if p.is_absolute() else self.project_root / p
            else:
                self.memory_db_path = self.project_root / "backend" / "data" / "memory.db"

            if mem_cfg is not None and hasattr(mem_cfg, "get_resolved_diary_dir"):
                self.diary_dir = Path(mem_cfg.get_resolved_diary_dir())
            elif project_root is None and os.getenv("MONIKA_DIARY_DIR", "").strip():
                p = Path(os.getenv("MONIKA_DIARY_DIR", "").strip())
                self.diary_dir = p if p.is_absolute() else self.project_root / p
            else:
                self.diary_dir = self.project_root / "memory_diary"

        # Personal layer subdirectories
        self.notes_dir = self.personal_root / "notes"
        self.memes_favorites_dir = self.personal_root / "memes" / "favorites"
        self.archive_dir = self.personal_root / "archive"
        self.state_dir = self.personal_root / "state"

        # Cache layer subdirectories
        self.memes_web_dir = self.cache_root / "memes" / "web"
        self.memes_generated_dir = self.cache_root / "memes" / "generated"
        self.drops_dir = self.cache_root / "drops_ttl_7d"
        self.tts_disk_dir = self.cache_root / "tts_disk"
        self.vision_frames_dir = self.cache_root / "vision_frames"
        self.downloads_tmp_dir = self.cache_root / "downloads_tmp"

        if create_dirs:
            self.ensure_directories()

    @classmethod
    def from_config(cls, config: Optional[Any] = None, **kwargs: Any) -> "StorageManager":
        """Build a `StorageManager` from `backend.config.config` (or explicit config)."""
        if config is None:
            from backend.config import config as global_config

            config = global_config
        return cls(config=config, **kwargs)

    @property
    def is_legacy(self) -> bool:
        return self.mode == "legacy"

    def ensure_directories(self) -> None:
        """Create all personal/ and cache/ directories without touching existing files."""
        dirs = (
            self.personal_root,
            self.memory_db_path.parent,
            self.diary_dir,
            self.notes_dir,
            self.memes_favorites_dir,
            self.archive_dir,
            self.state_dir,
            self.cache_root,
            self.memes_web_dir,
            self.memes_generated_dir,
            self.drops_dir,
            self.tts_disk_dir,
            self.vision_frames_dir,
            self.downloads_tmp_dir,
        )
        for d in dirs:
            d.mkdir(parents=True, exist_ok=True)

    def get_state_file(self, filename: str) -> Path:
        """Resolve a state JSON filename inside `personal/state/` safely."""
        if not filename or "/" in filename or "\\" in filename or ".." in filename or "\x00" in filename:
            raise ValueError(f"Unsafe state filename: {filename!r}")
        if filename.startswith("."):
            raise ValueError(f"Hidden state filename not allowed: {filename!r}")
        return self.state_dir / filename

    def get_cache_category_dir(self, category: str) -> Path:
        """Return directory Path for a known cache category."""
        key = (category or "").strip().lower()
        rel = CACHE_CATEGORY_RELPATHS.get(key)
        if rel is None:
            valid = ", ".join(sorted(CACHE_CATEGORY_RELPATHS.keys()))
            raise ValueError(f"Unknown cache category {category!r}; expected one of: {valid}")
        return self.cache_root / rel

    def _collect_cache_entries(self) -> List[_CacheFileEntry]:
        entries: List[_CacheFileEntry] = []
        base_resolved = self.cache_root.resolve(strict=False)
        for fpath, st in _safe_walk_files(self.cache_root):
            try:
                rel = fpath.resolve(strict=False).relative_to(base_resolved).as_posix()
            except ValueError:
                continue
            entries.append(
                _CacheFileEntry(
                    path=fpath,
                    rel_path=rel,
                    size_bytes=int(st.st_size),
                    atime=float(st.st_atime),
                    mtime=float(st.st_mtime),
                )
            )
        return entries

    def _prune_non_canonical_empty_dirs(self) -> None:
        if not self.cache_root.exists() or self.cache_root.is_symlink():
            return
        keep_dirs: Set[Path] = {self.cache_root.resolve(strict=False)}
        for rel in _CANONICAL_CACHE_LEAVES:
            cur = (self.cache_root / rel).resolve(strict=False)
            while True:
                keep_dirs.add(cur)
                if cur == self.cache_root.resolve(strict=False) or cur.parent == cur:
                    break
                cur = cur.parent

        for dirpath, _, _ in os.walk(self.cache_root, topdown=False, followlinks=False):
            dpath = Path(dirpath)
            if dpath.is_symlink():
                continue
            resolved = dpath.resolve(strict=False)
            if resolved in keep_dirs:
                continue
            try:
                if not any(dpath.iterdir()):
                    dpath.rmdir()
            except OSError:
                pass

    def enforce_cache_quota(
        self,
        *,
        max_mb: Optional[float] = None,
        drops_ttl_days: Optional[int] = None,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Enforce 7-day TTL on `drops_ttl_7d/` and LRU size quota on `cache/` only.

        Never inspects or deletes files in `personal/`.
        """
        self.ensure_directories()
        effective_max_mb = self.cache_max_mb if max_mb is None else max(0.0, float(max_mb))
        quota_bytes = int(effective_max_mb * 1024 * 1024)
        ttl_days = self.drops_ttl_days if drops_ttl_days is None else max(1, int(drops_ttl_days))
        now_ts = time.time() if now is None else float(now)
        ttl_cutoff = now_ts - float(ttl_days * 86400)

        entries = self._collect_cache_entries()
        total_before = sum(item.size_bytes for item in entries)

        removed_expired_count = 0
        removed_expired_bytes = 0
        removed_lru_count = 0
        removed_lru_bytes = 0
        removed_files: List[str] = []

        # Step 1: TTL cleanup for drops_ttl_7d/
        remaining: List[_CacheFileEntry] = []
        drops_resolved = self.drops_dir.resolve(strict=False)
        for item in entries:
            is_drop = item.path.resolve(strict=False).is_relative_to(drops_resolved)
            if is_drop and item.mtime < ttl_cutoff:
                try:
                    item.path.unlink()
                    removed_expired_count += 1
                    removed_expired_bytes += item.size_bytes
                    removed_files.append(item.rel_path)
                    continue
                except OSError:
                    pass
            remaining.append(item)

        # Step 2: LRU eviction on cache/ if remaining bytes exceed quota
        current_total = sum(item.size_bytes for item in remaining)
        if current_total > quota_bytes:
            # Oldest access/modification first
            remaining.sort(key=lambda e: (e.lru_ts, e.mtime, e.rel_path))
            for item in remaining:
                if current_total <= quota_bytes:
                    break
                try:
                    item.path.unlink()
                    current_total -= item.size_bytes
                    removed_lru_count += 1
                    removed_lru_bytes += item.size_bytes
                    removed_files.append(item.rel_path)
                except OSError:
                    continue

        self._prune_non_canonical_empty_dirs()

        return {
            "mode": self.mode,
            "quota_bytes": quota_bytes,
            "quota_mb": round(effective_max_mb, 2),
            "drops_ttl_days": ttl_days,
            "total_bytes_before": total_before,
            "total_bytes_after": current_total,
            "removed_expired_count": removed_expired_count,
            "removed_expired_bytes": removed_expired_bytes,
            "removed_lru_count": removed_lru_count,
            "removed_lru_bytes": removed_lru_bytes,
            "removed_files": removed_files,
        }

    def clear_cache(self, categories: Optional[List[str]] = None) -> Dict[str, Any]:
        """Safely clear files in `cache/` (selected categories or all) without touching `personal/`."""
        self.ensure_directories()
        target_dirs: List[Tuple[str, Path]] = []

        if not categories or (len(categories) == 1 and str(categories[0]).strip().lower() == "all"):
            target_dirs = [("all", self.cache_root)]
            cleared_names = ["all"]
        else:
            cleared_names = []
            seen_dirs: Set[Path] = set()
            for raw_cat in categories:
                cat_key = str(raw_cat).strip().lower()
                cdir = self.get_cache_category_dir(cat_key)
                resolved = cdir.resolve(strict=False)
                if not resolved.is_relative_to(self.cache_root.resolve(strict=False)):
                    raise ValueError(f"Unsafe cache category path: {raw_cat!r}")
                if resolved not in seen_dirs:
                    seen_dirs.add(resolved)
                    target_dirs.append((cat_key, cdir))
                cleared_names.append(cat_key)

        removed_files = 0
        freed_bytes = 0
        for _, cdir in target_dirs:
            for fpath, st in list(_safe_walk_files(cdir)):
                try:
                    fpath.unlink()
                    removed_files += 1
                    freed_bytes += int(st.st_size)
                except OSError:
                    continue

        self._prune_non_canonical_empty_dirs()
        self.ensure_directories()

        return {
            "status": "ok",
            "cleared_categories": cleared_names,
            "removed_files": removed_files,
            "freed_bytes": freed_bytes,
            "freed_mb": round(freed_bytes / (1024 * 1024), 4),
            "usage": self.get_usage_report(),
        }

    def get_usage_report(self) -> Dict[str, Any]:
        """Return size breakdown for `personal/` vs `cache/`, cache quota %, and disk usage."""
        self.ensure_directories()

        # Personal breakdown (handle legacy non-overlapping paths cleanly)
        db_stats = _sqlite_files_stats(self.memory_db_path)

        diary_excludes = _SQLITE_SIDE_NAMES if self.diary_dir.resolve(strict=False) == self.memory_db_path.parent.resolve(strict=False) else None
        diary_stats = _dir_stats(self.diary_dir, exclude_names=diary_excludes)
        notes_stats = _dir_stats(self.notes_dir)
        memes_fav_stats = _dir_stats(self.memes_favorites_dir)
        archive_stats = _dir_stats(self.archive_dir)
        state_stats = _dir_stats(self.state_dir)

        personal_categories: Dict[str, Dict[str, Any]] = {
            "memory_db": db_stats,
            "diary": diary_stats,
            "notes": notes_stats,
            "memes_favorites": memes_fav_stats,
            "archive": archive_stats,
            "state": state_stats,
        }

        # Account for any other files sitting directly in personal_root outside known subdirs
        known_personal_roots = {
            self.diary_dir.resolve(strict=False),
            self.notes_dir.resolve(strict=False),
            self.memes_favorites_dir.resolve(strict=False),
            self.archive_dir.resolve(strict=False),
            self.state_dir.resolve(strict=False),
        }
        other_personal_bytes = 0
        other_personal_count = 0
        for fpath, st in _safe_walk_files(self.personal_root):
            resolved = fpath.resolve(strict=False)
            if fpath.name in _SQLITE_SIDE_NAMES and resolved.parent == self.memory_db_path.parent.resolve(strict=False):
                continue
            if any(resolved.is_relative_to(kr) for kr in known_personal_roots):
                continue
            other_personal_bytes += int(st.st_size)
            other_personal_count += 1
        if other_personal_count > 0:
            personal_categories["other"] = {
                "bytes": other_personal_bytes,
                "mb": round(other_personal_bytes / (1024 * 1024), 4),
                "file_count": other_personal_count,
            }

        personal_total_bytes = sum(c["bytes"] for c in personal_categories.values())
        personal_total_files = sum(c["file_count"] for c in personal_categories.values())

        # Cache breakdown
        cache_categories: Dict[str, Dict[str, Any]] = {
            "memes_web": _dir_stats(self.memes_web_dir),
            "memes_generated": _dir_stats(self.memes_generated_dir),
            "drops_ttl_7d": _dir_stats(self.drops_dir),
            "tts_disk": _dir_stats(self.tts_disk_dir),
            "vision_frames": _dir_stats(self.vision_frames_dir),
            "downloads_tmp": _dir_stats(self.downloads_tmp_dir),
        }
        known_cache_roots = {
            self.memes_web_dir.resolve(strict=False),
            self.memes_generated_dir.resolve(strict=False),
            self.drops_dir.resolve(strict=False),
            self.tts_disk_dir.resolve(strict=False),
            self.vision_frames_dir.resolve(strict=False),
            self.downloads_tmp_dir.resolve(strict=False),
        }
        other_cache_bytes = 0
        other_cache_count = 0
        for fpath, st in _safe_walk_files(self.cache_root):
            resolved = fpath.resolve(strict=False)
            if any(resolved.is_relative_to(kr) for kr in known_cache_roots):
                continue
            other_cache_bytes += int(st.st_size)
            other_cache_count += 1
        if other_cache_count > 0:
            cache_categories["other"] = {
                "bytes": other_cache_bytes,
                "mb": round(other_cache_bytes / (1024 * 1024), 4),
                "file_count": other_cache_count,
            }

        cache_total_bytes = sum(c["bytes"] for c in cache_categories.values())
        cache_total_files = sum(c["file_count"] for c in cache_categories.values())
        quota_bytes = int(self.cache_max_mb * 1024 * 1024)
        usage_percent = round((cache_total_bytes / quota_bytes) * 100.0, 2) if quota_bytes > 0 else 0.0

        disk_anchor = self.data_dir if self.data_dir is not None else self.cache_root
        while not disk_anchor.exists() and disk_anchor.parent != disk_anchor:
            disk_anchor = disk_anchor.parent
        try:
            du = shutil.disk_usage(disk_anchor)
            disk_info = {
                "total_bytes": int(du.total),
                "used_bytes": int(du.used),
                "free_bytes": int(du.free),
                "free_gb": round(du.free / (1024 * 1024 * 1024), 2),
            }
        except OSError:
            disk_info = {"total_bytes": 0, "used_bytes": 0, "free_bytes": 0, "free_gb": 0.0}

        return {
            "mode": self.mode,
            "data_dir": str(self.data_dir) if self.data_dir is not None else "",
            "drops_ttl_days": self.drops_ttl_days,
            "paths": {
                "personal_root": str(self.personal_root),
                "cache_root": str(self.cache_root),
                "memory_db": str(self.memory_db_path),
                "diary": str(self.diary_dir),
                "notes": str(self.notes_dir),
                "memes_favorites": str(self.memes_favorites_dir),
                "archive": str(self.archive_dir),
                "state": str(self.state_dir),
                "memes_web": str(self.memes_web_dir),
                "memes_generated": str(self.memes_generated_dir),
                "drops_ttl_7d": str(self.drops_dir),
                "tts_disk": str(self.tts_disk_dir),
                "vision_frames": str(self.vision_frames_dir),
                "downloads_tmp": str(self.downloads_tmp_dir),
            },
            "personal": {
                "total_bytes": personal_total_bytes,
                "total_mb": round(personal_total_bytes / (1024 * 1024), 4),
                "file_count": personal_total_files,
                "categories": personal_categories,
            },
            "cache": {
                "total_bytes": cache_total_bytes,
                "total_mb": round(cache_total_bytes / (1024 * 1024), 4),
                "file_count": cache_total_files,
                "quota_bytes": quota_bytes,
                "quota_mb": round(self.cache_max_mb, 2),
                "usage_percent": usage_percent,
                "categories": cache_categories,
            },
            "disk": disk_info,
        }

    def create_personal_backup_zip(
        self,
        dest_path: Optional[Union[str, Path]] = None,
    ) -> Path:
        """Create a consistent ZIP archive of `personal/` using `sqlite3.Connection.backup()`.

        Never performs a raw copy of an open SQLite WAL file.
        If `dest_path` is omitted, creates a temporary `.zip` file that the caller should unlink
        after streaming.
        """
        self.ensure_directories()

        if dest_path is not None:
            final_zip = Path(dest_path).resolve(strict=False)
            final_zip.parent.mkdir(parents=True, exist_ok=True)
            part_zip = final_zip.parent / f".{final_zip.name}.{uuid.uuid4().hex[:8]}.part"
        else:
            fd, tmp_name = tempfile.mkstemp(prefix="monika-personal-backup-", suffix=".zip")
            os.close(fd)
            final_zip = Path(tmp_name)
            part_zip = final_zip.parent / f".{final_zip.name}.{uuid.uuid4().hex[:8]}.part"

        archived_count = 0
        sqlite_backed_up = False
        seen_arcnames: Set[str] = set()

        try:
            with tempfile.TemporaryDirectory(prefix="monika-sqlite-bak-") as tmp_dir:
                tmp_dir_path = Path(tmp_dir)
                with zipfile.ZipFile(part_zip, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
                    # 1. Consistent SQLite backup via sqlite3.Connection.backup()
                    if self.memory_db_path.is_file() and not self.memory_db_path.is_symlink():
                        tmp_db = tmp_dir_path / "memory.db"
                        _backup_sqlite_file(self.memory_db_path, tmp_db)
                        zf.write(tmp_db, arcname="personal/memory.db")
                        seen_arcnames.add("personal/memory.db")
                        archived_count += 1
                        sqlite_backed_up = True

                    # 2. Diary files -> personal/diary/<rel>
                    diary_resolved = self.diary_dir.resolve(strict=False)
                    for fpath, _ in _safe_walk_files(self.diary_dir):
                        if fpath.name in _SQLITE_SIDE_NAMES:
                            continue
                        rel = fpath.resolve(strict=False).relative_to(diary_resolved).as_posix()
                        arcname = f"personal/diary/{rel}"
                        if arcname not in seen_arcnames:
                            zf.write(fpath, arcname=arcname)
                            seen_arcnames.add(arcname)
                            archived_count += 1

                    # 3. Remaining files in personal_root -> personal/<rel>
                    personal_resolved = self.personal_root.resolve(strict=False)
                    for fpath, _ in _safe_walk_files(self.personal_root):
                        resolved = fpath.resolve(strict=False)
                        if fpath.name in _SQLITE_SIDE_NAMES:
                            continue
                        if resolved.is_relative_to(diary_resolved):
                            continue
                        rel = resolved.relative_to(personal_resolved).as_posix()
                        arcname = f"personal/{rel}"
                        if arcname not in seen_arcnames:
                            zf.write(fpath, arcname=arcname)
                            seen_arcnames.add(arcname)
                            archived_count += 1

                    manifest = {
                        "created_at": datetime.now(timezone.utc).isoformat(),
                        "mode": self.mode,
                        "sqlite_backed_up": sqlite_backed_up,
                        "files_count": archived_count,
                    }
                    zf.writestr(
                        "personal/backup_manifest.json",
                        json.dumps(manifest, ensure_ascii=False, indent=2),
                    )

            os.replace(part_zip, final_zip)
            return final_zip
        except BaseException:
            try:
                if part_zip.exists():
                    part_zip.unlink()
            except OSError:
                pass
            if dest_path is None:
                try:
                    if final_zip.exists():
                        final_zip.unlink()
                except OSError:
                    pass
            raise


__all__ = [
    "CACHE_CATEGORY_RELPATHS",
    "DEFAULT_CACHE_MAX_MB",
    "DEFAULT_DROPS_TTL_DAYS",
    "StorageManager",
]
