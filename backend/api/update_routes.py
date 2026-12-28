"""API routes for safe manual-archive and optional GitHub Releases updates."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from backend.runtime.updater import MAX_UPDATE_ZIP_BYTES, UpdateManager, parse_sha256sums


class LocalPrepareRequest(BaseModel):
    zip_path: str
    sha256: Optional[str] = None
    allow_unverified: bool = False


class RollbackRequest(BaseModel):
    backup_id: Optional[str] = None


class CheckRequest(BaseModel):
    force: bool = False


def update_router(
    config_provider: Callable[[], Any],
    manager_provider: Optional[Callable[[], UpdateManager]] = None,
) -> APIRouter:
    router = APIRouter(prefix="/api/system/update", tags=["update"])
    _default_mgr = UpdateManager()

    def _mgr() -> UpdateManager:
        return manager_provider() if callable(manager_provider) else _default_mgr

    @router.get("/status")
    async def get_update_status():
        cfg = config_provider()
        return _mgr().get_status(getattr(cfg, "updates", None))

    @router.post("/check")
    async def check_updates(body: CheckRequest = CheckRequest()):
        cfg = config_provider()
        return await _mgr().check_github_releases(getattr(cfg, "updates", None), force=body.force)

    @router.post("/prepare-local")
    async def prepare_local_update(body: LocalPrepareRequest):
        raw_path = Path(body.zip_path.strip())
        if not raw_path.is_file():
            raise HTTPException(status_code=404, detail="Архив обновления не найден")
        if raw_path.suffix.lower() != ".zip":
            raise HTTPException(status_code=400, detail="Ожидается файл .zip")
        sha = (body.sha256 or "").strip() or None
        if not sha:
            sums_file = raw_path.parent / "SHA256SUMS.txt"
            if sums_file.is_file():
                parsed = parse_sha256sums(sums_file.read_text(encoding="utf-8", errors="ignore"))
                sha = parsed.get(raw_path.name)
        try:
            return _mgr().prepare_local_archive(
                raw_path,
                expected_sha256=sha,
                allow_unverified=bool(body.allow_unverified),
                source_label="local_path",
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/upload")
    async def upload_and_prepare_update(
        request: Request,
        filename: str = Query("update.zip", max_length=160),
        sha256: str = Query("", max_length=128),
        allow_unverified: bool = Query(False),
    ):
        """Stream raw zip bytes (no python-multipart dependency required for Lite)."""
        fname = Path(filename or "update.zip").name
        if not fname.lower().endswith(".zip"):
            raise HTTPException(status_code=400, detail="Ожидается файл .zip")
        fd, tmp_name = tempfile.mkstemp(prefix="em_upd_", suffix=".zip")
        total = 0
        try:
            with os.fdopen(fd, "wb") as out:
                async for chunk in request.stream():
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > MAX_UPDATE_ZIP_BYTES:
                        raise HTTPException(status_code=413, detail="Архив превышает 64 МБ")
                    out.write(chunk)
            return _mgr().prepare_local_archive(
                Path(tmp_name),
                expected_sha256=(sha256.strip() or None),
                allow_unverified=bool(allow_unverified),
                source_label=f"upload:{fname}",
            )
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        finally:
            try:
                Path(tmp_name).unlink(missing_ok=True)
            except Exception:
                pass

    @router.post("/rollback")
    async def queue_rollback(body: RollbackRequest = RollbackRequest()):
        res = _mgr().queue_rollback(backup_id=body.backup_id)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=res.get("message", "Rollback failed"))
        return res

    return router
