"""FastAPI router for Recipes, HITL approvals, and NoticeQueue."""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, Body, HTTPException, Query
from pydantic import BaseModel, Field

from backend.recipes.engine import (
    RecipeApprovalExpiredError,
    RecipeNotFoundError,
    RecipePolicyError,
    RecipeRateLimitError,
    RecipeStateError,
)


class RunRecipeRequest(BaseModel):
    args: Dict[str, Any] = Field(default_factory=dict)
    origin_channel: str = Field(default="dashboard", max_length=32)


class ApprovalDecisionRequest(BaseModel):
    actor: str = Field(default="dashboard", max_length=32)
    reason: Optional[str] = Field(default=None, max_length=300)


class AckNoticeRequest(BaseModel):
    lease_token: Optional[str] = Field(default=None, max_length=64)


class AckBatchRequest(BaseModel):
    notice_ids: List[str] = Field(default_factory=list)


class SnoozeNoticeRequest(BaseModel):
    minutes: int = Field(default=30, ge=1, le=1440)


def recipes_router(
    engine_provider: Callable[[], Any],
    notice_provider: Callable[[], Any],
) -> APIRouter:
    router = APIRouter(tags=["recipes"])

    def _require_engine() -> Any:
        eng = engine_provider() if callable(engine_provider) else engine_provider
        if eng is None:
            raise HTTPException(status_code=503, detail="Движок рецептов недоступен")
        return eng

    def _require_notices() -> Any:
        nq = notice_provider() if callable(notice_provider) else notice_provider
        if nq is None:
            raise HTTPException(status_code=503, detail="Очередь уведомлений недоступна")
        return nq

    @router.get("/api/recipes")
    async def list_recipes_endpoint(q: Optional[str] = None):
        eng = _require_engine()
        recipes = eng.list_recipes(query=q)
        return {"status": "ok", "count": len(recipes), "recipes": recipes}

    @router.post("/api/recipes/reload")
    async def reload_recipes_endpoint():
        eng = _require_engine()
        res = eng.reload_catalog()
        return {"status": "ok", **res}

    @router.get("/api/recipes/runs")
    async def list_runs_endpoint(
        status: Optional[str] = None,
        limit: int = Query(default=50, ge=1, le=200),
    ):
        eng = _require_engine()
        runs = await eng.list_runs(status=status, limit=limit)
        approvals = await eng.list_pending_approvals(limit=20)
        return {
            "status": "ok",
            "count": len(runs),
            "pending_approvals_count": len(approvals),
            "runs": runs,
        }

    @router.get("/api/recipes/runs/{run_id}")
    async def get_run_endpoint(run_id: str):
        eng = _require_engine()
        run = await eng.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Запуск рецепта не найден")
        return {"status": "ok", "run": run}

    @router.post("/api/recipes/{recipe_id}/run")
    async def run_recipe_endpoint(recipe_id: str, req: Optional[RunRecipeRequest] = None):
        eng = _require_engine()
        body = req or RunRecipeRequest()
        try:
            run = await eng.start_recipe(
                recipe_id,
                args=body.args,
                origin_channel=body.origin_channel,
            )
            return {"status": "ok", "run": run}
        except RecipeNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except RecipePolicyError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except RecipeRateLimitError as exc:
            raise HTTPException(status_code=429, detail=str(exc))

    @router.post("/api/recipes/runs/{run_id}/approve")
    async def approve_run_endpoint(run_id: str, req: Optional[ApprovalDecisionRequest] = None):
        eng = _require_engine()
        actor = (req.actor if req else "dashboard") or "dashboard"
        try:
            run = await eng.approve_run(run_id, actor=actor)
            return {"status": "ok", "run": run}
        except RecipeNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except RecipeApprovalExpiredError as exc:
            raise HTTPException(status_code=410, detail=str(exc))
        except RecipePolicyError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except RecipeStateError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @router.post("/api/recipes/runs/{run_id}/reject")
    async def reject_run_endpoint(run_id: str, req: Optional[ApprovalDecisionRequest] = None):
        eng = _require_engine()
        actor = (req.actor if req else "dashboard") or "dashboard"
        reason = req.reason if req else None
        try:
            run = await eng.reject_run(run_id, actor=actor, reason=reason)
            return {"status": "ok", "run": run}
        except RecipeNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except RecipeStateError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @router.post("/api/recipes/runs/{run_id}/cancel")
    async def cancel_run_endpoint(run_id: str, req: Optional[ApprovalDecisionRequest] = None):
        eng = _require_engine()
        actor = (req.actor if req else "dashboard") or "dashboard"
        try:
            run = await eng.cancel_run(run_id, actor=actor)
            return {"status": "ok", "run": run}
        except RecipeNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @router.get("/api/notices")
    async def list_notices_endpoint(
        status: Optional[str] = None,
        limit: int = Query(default=50, ge=1, le=200),
    ):
        nq = _require_notices()
        notices = await nq.list_notices(status=status, limit=limit)
        pending = await nq.pending_count()
        return {"status": "ok", "count": len(notices), "pending_count": pending, "notices": notices}

    @router.get("/api/notices/pending")
    async def get_pending_notices_endpoint(
        channel: str = Query(default="mas", pattern=r"^(mas|dashboard|telegram|monidoctor)$"),
        limit: int = Query(default=10, ge=1, le=50),
    ):
        nq = _require_notices()
        items = await nq.acquire_pending(channel=channel, limit=limit)
        return {
            "status": "ok",
            "channel": channel,
            "count": len(items),
            "notices": [i.to_dict() for i in items],
        }

    @router.post("/api/notices/ack-batch")
    async def ack_notices_batch_endpoint(req: AckBatchRequest):
        nq = _require_notices()
        count = await nq.ack_batch(req.notice_ids)
        return {"status": "ok", "acked_count": count}

    @router.post("/api/notices/{notice_id}/ack")
    async def ack_notice_endpoint(notice_id: str, req: Optional[AckNoticeRequest] = Body(default=None)):
        nq = _require_notices()
        ok = await nq.ack(notice_id, lease_token=req.lease_token if req else None)
        if not ok:
            raise HTTPException(status_code=404, detail="Уведомление не найдено")
        return {"status": "ok", "notice_id": notice_id, "acked": True}

    @router.post("/api/notices/{notice_id}/snooze")
    async def snooze_notice_endpoint(notice_id: str, req: Optional[SnoozeNoticeRequest] = Body(default=None)):
        nq = _require_notices()
        mins = req.minutes if req else 30
        until = await nq.snooze(notice_id, minutes=mins)
        if until is None:
            raise HTTPException(status_code=404, detail="Уведомление не найдено или уже подтверждено")
        return {"status": "ok", "notice_id": notice_id, "snooze_until": until}

    @router.post("/api/notices/{notice_id}/dismiss")
    async def dismiss_notice_endpoint(notice_id: str):
        nq = _require_notices()
        ok = await nq.dismiss(notice_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Уведомление не найдено")
        return {"status": "ok", "notice_id": notice_id, "dismissed": True}

    return router
