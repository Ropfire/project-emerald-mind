"""FastAPI routes for storage usage reporting, cache clearing, and safe personal backup ZIP download."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Union

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from backend.api.deps import api_credentials_valid
from backend.security.action_log import log_action
from backend.storage.manager import StorageManager


class ClearCacheRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    categories: Optional[List[str]] = Field(
        default=None,
        description="Optional cache categories to clear (None or ['all'] clears all cache categories).",
    )


async def require_api_token(request: Request) -> None:
    """FastAPI dependency enforcing `MONIKA_API_TOKEN` via Bearer header or HttpOnly cookie."""
    auth = request.headers.get("authorization")
    cookie_tok = request.cookies.get("monika_api_token")
    if not api_credentials_valid(auth, cookie_tok, None):
        log_action(
            "auth",
            "storage.auth.denied",
            status="denied",
            actor="client",
            details={"method": request.method, "path": request.url.path},
        )
        raise HTTPException(status_code=401, detail="Unauthorized")


def _cleanup_temp_zip(path: Path) -> None:
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


def storage_router(
    manager_provider: Optional[Union[StorageManager, Callable[[], Optional[StorageManager]]]] = None,
) -> APIRouter:
    """Build the `/api/storage/*` router protected by `MONIKA_API_TOKEN`."""
    router = APIRouter(
        prefix="/api/storage",
        tags=["storage"],
        dependencies=[Depends(require_api_token)],
    )

    _fallback_manager: Optional[StorageManager] = None

    def _get_manager() -> StorageManager:
        nonlocal _fallback_manager
        if manager_provider is None:
            if _fallback_manager is None:
                _fallback_manager = StorageManager.from_config()
            return _fallback_manager
        mgr = manager_provider() if callable(manager_provider) else manager_provider
        if mgr is None:
            raise HTTPException(status_code=503, detail="StorageManager unavailable")
        return mgr

    @router.get("/status")
    async def get_storage_status() -> Dict[str, Any]:
        mgr = _get_manager()
        report = await asyncio.to_thread(mgr.get_usage_report)
        return {"status": "ok", **report}

    @router.post("/cache/clear")
    async def clear_storage_cache(req: Optional[ClearCacheRequest] = None) -> Dict[str, Any]:
        mgr = _get_manager()
        categories = req.categories if req is not None else None
        try:
            result = await asyncio.to_thread(mgr.clear_cache, categories)
        except ValueError as exc:
            log_action(
                "storage",
                "storage.cache.clear",
                status="error",
                actor="client",
                details={"categories": categories, "error": str(exc)},
            )
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        log_action(
            "storage",
            "storage.cache.clear",
            status="ok",
            actor="client",
            details={
                "cleared_categories": result.get("cleared_categories"),
                "removed_files": result.get("removed_files"),
                "freed_bytes": result.get("freed_bytes"),
            },
        )
        return result

    @router.post("/backup")
    async def download_personal_backup() -> Response:
        mgr = _get_manager()
        zip_path: Optional[Path] = None
        try:
            zip_path = await asyncio.to_thread(mgr.create_personal_backup_zip)
            zip_bytes = await asyncio.to_thread(zip_path.read_bytes)
        except Exception as exc:
            log_action(
                "storage",
                "storage.backup",
                status="error",
                actor="client",
                details={"error": f"{type(exc).__name__}: {exc}"},
            )
            raise HTTPException(status_code=500, detail="Failed to create personal backup") from exc
        finally:
            if zip_path is not None:
                _cleanup_temp_zip(zip_path)

        ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        download_name = f"monika-personal-backup-{ts}.zip"
        size_bytes = len(zip_bytes)
        log_action(
            "storage",
            "storage.backup",
            status="ok",
            actor="client",
            details={"filename": download_name, "size_bytes": size_bytes, "mode": mgr.mode},
        )
        return Response(
            content=zip_bytes,
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{download_name}"',
                "Content-Length": str(size_bytes),
            },
        )

    return router


__all__ = ["ClearCacheRequest", "require_api_token", "storage_router"]
