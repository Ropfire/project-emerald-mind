"""Isolated workspace manager (`monika_lab/`) backed by StorageManager and O_NOFOLLOW."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import stat
from typing import Any, Dict, List, Optional, Union

from backend.storage.manager import StorageManager

LAB_SUBDIRS: tuple[str, ...] = (
    "lessons",
    "drafts",
    "recipes_draft",
    "creations_draft",
    "outputs",
)

_O_NOFOLLOW: int = int(getattr(os, "O_NOFOLLOW", 0))


class WorkspaceError(Exception):
    """Raised on unsafe path, symlink/FIFO violation, or invalid workspace operation."""


class WorkspaceQuotaError(WorkspaceError):
    """Raised when a write exceeds the configured monika_lab disk quota."""


class MonikaLabWorkspace:
    """Manages `monika_lab/` with path-traversal protection, symlink/FIFO purge, and O_NOFOLLOW I/O."""

    def __init__(
        self,
        lab_root: Optional[Union[str, Path]] = None,
        *,
        storage_manager: Optional[StorageManager] = None,
        host_monika_lab_path: Optional[str] = None,
        max_mb: float = 100.0,
    ) -> None:
        if lab_root is not None:
            resolved_root = Path(lab_root).expanduser().resolve(strict=False)
        else:
            sm = storage_manager or StorageManager.from_config()
            resolved_root = (sm.personal_root / "monika_lab").resolve(strict=False)

        self.root: Path = resolved_root
        self.max_mb: float = max(0.0001, float(max_mb))
        self.max_bytes: int = int(self.max_mb * 1024 * 1024)

        explicit_host = (
            str(host_monika_lab_path or "").strip()
            or os.getenv("HOST_MONIKA_LAB_PATH", "").strip()
            or os.getenv("MONIKA_LAB_HOST_PATH", "").strip()
        )
        if not explicit_host:
            try:
                from backend.config import config as global_config

                explicit_host = str(getattr(getattr(global_config, "sandbox", None), "host_monika_lab_path", "") or "").strip()
            except Exception:
                explicit_host = ""

        self._host_monika_lab_path: str = explicit_host or str(self.root)
        self.ensure_directories()

    @property
    def host_monika_lab_path(self) -> str:
        """Explicit host path used for DooD `-v <HOST_MONIKA_LAB_PATH>:/workspace:rw`."""
        return self._host_monika_lab_path

    def ensure_directories(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        for sub in LAB_SUBDIRS:
            d = self.root / sub
            if d.is_symlink():
                d.unlink()
            d.mkdir(parents=True, exist_ok=True)

    def sanitize_special_files(self) -> List[str]:
        """Remove any symlinks, FIFOs, sockets, or device nodes inside `monika_lab/` without following links."""
        removed: List[str] = []
        if not self.root.exists():
            return removed
        if self.root.is_symlink():
            raise WorkspaceError("monika_lab root itself must not be a symlink")

        for dirpath, dirnames, filenames in os.walk(self.root, topdown=False, followlinks=False):
            base = Path(dirpath)
            for name in list(filenames) + list(dirnames):
                p = base / name
                try:
                    st = p.lstat()
                except OSError:
                    continue
                mode = st.st_mode
                is_special = (
                    stat.S_ISLNK(mode)
                    or stat.S_ISFIFO(mode)
                    or stat.S_ISSOCK(mode)
                    or stat.S_ISCHR(mode)
                    or stat.S_ISBLK(mode)
                )
                if is_special:
                    try:
                        p.unlink()
                        rel = p.relative_to(self.root).as_posix()
                        removed.append(rel)
                    except OSError as exc:
                        raise WorkspaceError(f"Failed to remove special file {p}: {exc}") from exc
        return removed

    def ensure_ownership(self, uid: int = 65534, gid: int = 65534) -> bool:
        """Attempt `chown 65534:65534` on POSIX hosts so UID 65534 in container can read/write safely."""
        if os.name != "posix" or not hasattr(os, "chown"):
            return False
        changed = False
        try:
            os.chown(self.root, uid, gid)
            changed = True
            for dirpath, dirnames, filenames in os.walk(self.root, topdown=True, followlinks=False):
                base = Path(dirpath)
                kept: List[str] = []
                for dname in dirnames:
                    dp = base / dname
                    if not dp.is_symlink():
                        os.chown(dp, uid, gid)
                        kept.append(dname)
                dirnames[:] = kept
                for fname in filenames:
                    fp = base / fname
                    if not fp.is_symlink():
                        os.chown(fp, uid, gid)
        except PermissionError:
            return changed
        except OSError:
            return changed
        return True

    def resolve_safe_path(self, rel_path: str) -> Path:
        raw = str(rel_path or "").strip()
        if not raw or "\x00" in raw:
            raise WorkspaceError("Путь файла не может быть пустым")
        norm = raw.replace("\\", "/")
        drive, _ = os.path.splitdrive(raw)
        if drive or norm.startswith("/"):
            raise WorkspaceError(f"Абсолютные пути запрещены в monika_lab: {rel_path!r}")
        parts = [p for p in norm.split("/") if p != ""]
        if not parts or any(part in (".", "..") for part in parts):
            raise WorkspaceError(f"Недопустимый относительный путь в monika_lab: {rel_path!r}")

        cur = self.root
        if cur.is_symlink():
            raise WorkspaceError("Корень monika_lab является симлинком")
        for part in parts:
            cur = cur / part
            if cur.is_symlink():
                raise WorkspaceError(f"Симлинки запрещены в monika_lab: {rel_path!r}")
            try:
                st = cur.lstat()
                if stat.S_ISFIFO(st.st_mode) or stat.S_ISSOCK(st.st_mode):
                    raise WorkspaceError(f"Специальные файлы (FIFO/socket) запрещены: {rel_path!r}")
            except FileNotFoundError:
                pass

        resolved_root = self.root.resolve(strict=False)
        resolved_target = cur.resolve(strict=False)
        if not resolved_target.is_relative_to(resolved_root) or resolved_target == resolved_root:
            raise WorkspaceError(f"Выход за пределы monika_lab запрещён: {rel_path!r}")
        return cur

    def _current_usage(self) -> tuple[int, int]:
        total_bytes = 0
        file_count = 0
        if not self.root.exists() or self.root.is_symlink():
            return 0, 0
        for dirpath, dirnames, filenames in os.walk(self.root, topdown=True, followlinks=False):
            base = Path(dirpath)
            dirnames[:] = [d for d in dirnames if not (base / d).is_symlink()]
            for fname in filenames:
                fp = base / fname
                try:
                    st = fp.lstat()
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode):
                    total_bytes += int(st.st_size)
                    file_count += 1
        return total_bytes, file_count

    def read_text(self, rel_path: str, *, max_bytes: int = 262144) -> str:
        self.sanitize_special_files()
        target = self.resolve_safe_path(rel_path)
        if not target.exists():
            raise WorkspaceError(f"Файл не найден в monika_lab: {rel_path}")
        flags = os.O_RDONLY | _O_NOFOLLOW
        try:
            fd = os.open(str(target), flags)
        except OSError as exc:
            raise WorkspaceError(f"Не удалось безопасно открыть {rel_path}: {exc}") from exc
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise WorkspaceError(f"Путь не является обычным файлом: {rel_path}")
            raw = os.read(fd, max(1, int(max_bytes)) + 1)
        finally:
            os.close(fd)
        if len(raw) > max_bytes:
            raise WorkspaceError(f"Файл {rel_path} превышает лимит чтения ({max_bytes} байт)")
        return raw.decode("utf-8", errors="replace")

    def write_text(self, rel_path: str, content: str) -> Dict[str, Any]:
        if not isinstance(content, str):
            raise WorkspaceError("Содержимое файла должно быть строкой")
        self.ensure_directories()
        self.sanitize_special_files()
        target = self.resolve_safe_path(rel_path)

        data = content.encode("utf-8")
        existing_size = 0
        if target.exists():
            st = target.lstat()
            if not stat.S_ISREG(st.st_mode):
                raise WorkspaceError(f"Целевой путь не является обычным файлом: {rel_path}")
            existing_size = int(st.st_size)

        used_bytes, _ = self._current_usage()
        projected = used_bytes - existing_size + len(data)
        if projected > self.max_bytes:
            raise WorkspaceQuotaError(
                f"Превышена квота monika_lab ({projected} > {self.max_bytes} байт / {self.max_mb:.1f} МБ)"
            )

        # Ensure intermediate directories exist without following symlinks
        cur = self.root
        for part in target.relative_to(self.root).parts[:-1]:
            cur = cur / part
            if cur.is_symlink():
                raise WorkspaceError(f"Симлинк в пути каталога: {cur}")
            cur.mkdir(exist_ok=True)

        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _O_NOFOLLOW
        try:
            fd = os.open(str(target), flags, 0o644)
        except OSError as exc:
            raise WorkspaceError(f"Не удалось безопасно записать {rel_path}: {exc}") from exc
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise WorkspaceError(f"Целевой дескриптор не является обычным файлом: {rel_path}")
            written = 0
            while written < len(data):
                written += os.write(fd, data[written:])
        finally:
            os.close(fd)

        rel_posix = target.relative_to(self.root).as_posix()
        return {
            "path": rel_posix,
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }

    def delete_file(self, rel_path: str) -> bool:
        self.sanitize_special_files()
        target = self.resolve_safe_path(rel_path)
        if not target.exists():
            return False
        st = target.lstat()
        if not stat.S_ISREG(st.st_mode):
            raise WorkspaceError(f"Удаление разрешено только для обычных файлов: {rel_path}")
        target.unlink()
        return True

    def list_files(self, subdir: Optional[str] = None) -> List[Dict[str, Any]]:
        self.sanitize_special_files()
        base = self.root
        if subdir:
            base = self.resolve_safe_path(subdir)
            if not base.exists() or not base.is_dir():
                return []

        items: List[Dict[str, Any]] = []
        for dirpath, dirnames, filenames in os.walk(base, topdown=True, followlinks=False):
            cur = Path(dirpath)
            dirnames[:] = sorted(d for d in dirnames if not (cur / d).is_symlink())
            for fname in sorted(filenames):
                fp = cur / fname
                try:
                    st = fp.lstat()
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                items.append(
                    {
                        "path": fp.relative_to(self.root).as_posix(),
                        "bytes": int(st.st_size),
                        "mtime": float(st.st_mtime),
                    }
                )
        return items

    def clear(self, subdir: Optional[str] = None) -> Dict[str, Any]:
        removed = 0
        freed_bytes = 0
        for item in self.list_files(subdir=subdir):
            rel = item["path"]
            if self.delete_file(rel):
                removed += 1
                freed_bytes += int(item["bytes"])
        self.ensure_directories()
        return {"removed_files": removed, "freed_bytes": freed_bytes}

    def stats(self) -> Dict[str, Any]:
        self.sanitize_special_files()
        total_bytes, file_count = self._current_usage()
        return {
            "root": str(self.root),
            "host_path": self.host_monika_lab_path,
            "bytes": total_bytes,
            "mb": round(total_bytes / (1024 * 1024), 4),
            "max_mb": self.max_mb,
            "file_count": file_count,
        }
