"""FastAPI router for Trace UI endpoints."""
from __future__ import annotations

from typing import Any, Callable, Optional

from fastapi import APIRouter, HTTPException, Query

from backend.security.action_log import log_action


def trace_router(store_provider: Callable[[], Any]) -> APIRouter:
    router = APIRouter(tags=["observability"])

    def _require_store() -> Any:
        store = store_provider() if callable(store_provider) else store_provider
        if store is None:
            raise HTTPException(status_code=503, detail="Подсистема трассировки недоступна")
        return store

    @router.get("/api/traces")
    async def list_traces_endpoint(
        limit: int = Query(default=50, ge=1, le=200),
        kind: Optional[str] = None,
        status: Optional[str] = None,
        tool: Optional[str] = None,
        q: Optional[str] = None,
    ):
        store = _require_store()
        traces = await store.list_traces(limit=limit, kind=kind, status=status, tool=tool, q=q)
        return {"status": "ok", "count": len(traces), "traces": traces}

    @router.get("/api/traces/stats")
    async def trace_stats_endpoint(hours: int = Query(default=24, ge=1, le=720)):
        store = _require_store()
        summary = await store.stats(hours=hours)
        return {"status": "ok", **summary}

    @router.get("/api/traces/{trace_id}")
    async def get_trace_endpoint(trace_id: str):
        store = _require_store()
        trace = await store.get_trace(trace_id)
        if trace is None:
            raise HTTPException(status_code=404, detail="Трасса не найдена")
        return {"status": "ok", "trace": trace}

    @router.delete("/api/traces")
    async def delete_traces_endpoint(keep_latest: int = Query(default=0, ge=0, le=500)):
        store = _require_store()
        deleted = await store.clear_traces(keep_latest=keep_latest)
        log_action(
            "observability",
            "traces.cleared",
            actor="dashboard",
            details={"keep_latest": keep_latest, "deleted": deleted},
        )
        return {"status": "ok", "deleted": deleted, "keep_latest": keep_latest}

    return router
