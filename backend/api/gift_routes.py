"""FastAPI routes for MAS Gift Shelf summary and idempotent save/offline delta sync."""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field


class SyncMasGiftsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    historic_by_date: Dict[str, Dict[str, int]] = Field(default_factory=dict)
    gifted_sprites: List[Dict[str, Any]] = Field(default_factory=list)
    consumables_stock: Dict[str, Any] = Field(default_factory=dict)


def gift_router(gift_store_provider) -> APIRouter:
    router = APIRouter()

    def _get_store():
        st = gift_store_provider() if callable(gift_store_provider) else gift_store_provider
        if st is None:
            raise HTTPException(status_code=503, detail="GiftHistoryStore unavailable")
        return st

    @router.get("/api/gifts/summary")
    async def gifts_summary(query: Optional[str] = None, limit: int = 50):
        st = _get_store()
        return await st.get_shelf_summary(query=query, limit=limit)

    @router.post("/api/gifts/sync-mas")
    async def sync_mas_gifts(req: SyncMasGiftsRequest):
        st = _get_store()
        return await st.sync_mas_historic_delta(
            req.historic_by_date,
            gifted_sprites=req.gifted_sprites,
            consumables_stock=req.consumables_stock,
        )

    return router
