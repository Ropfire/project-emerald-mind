"""FastAPI routes for LifeKit (Weather 168h, Timers, Countdowns, Shopping, Recipes, Food Log, Notes, Calc)."""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from backend.lifekit.utilities import convert_units, safe_ast_calc


class TimerCreateReq(BaseModel):
    label: str = "Таймер"
    duration_sec: int = Field(..., ge=1, le=86400)
    channel_origin: str = "dashboard"


class CountdownCreateReq(BaseModel):
    title: str
    target_date: str
    direction: str = "down"
    category: str = "general"
    quiet_mode: bool = False
    pinned_widget: bool = False
    annual_repeat: bool = False


class ShoppingAddReq(BaseModel):
    item: str


class ShoppingToggleReq(BaseModel):
    completed: bool = True


class RecipeCreateReq(BaseModel):
    title: str
    ingredients: List[str] = Field(default_factory=list)
    steps: List[str] = Field(default_factory=list)
    tags: List[str] = Field(default_factory=list)
    servings: int = 2
    notes: str = ""


class FoodLogCreateReq(BaseModel):
    description: str
    meal_slot: str = "lunch"
    category: str = "balanced"


class QuickNoteReq(BaseModel):
    label: str
    value: str


class CalcReq(BaseModel):
    expression: str


class ConvertUnitsReq(BaseModel):
    value: float
    from_unit: str
    to_unit: str
    ingredient: Optional[str] = None


def lifekit_router(
    *,
    weather_provider: Callable[[], Any],
    currency_provider: Callable[[], Any],
    countdown_provider: Callable[[], Any],
    timer_provider: Callable[[], Any],
    kitchen_provider: Callable[[], Any],
    shopping_provider: Callable[[], Any],
    quick_notes_provider: Callable[[], Any],
    reminder_provider: Optional[Callable[[], Any]] = None,
    memory_store_provider: Optional[Callable[[], Any]] = None,
) -> APIRouter:
    router = APIRouter(tags=["lifekit"])

    async def _resolve_city(raw_city: str) -> str:
        cleaned = (raw_city or "").strip()
        if cleaned:
            return cleaned
        ms = memory_store_provider() if callable(memory_store_provider) else None
        if ms is not None and hasattr(ms, "get_core_memory"):
            try:
                core = await ms.get_core_memory()
                geo = str((getattr(core, "active_player_preferences", None) or {}).get("geolocation") or "").strip()
                if geo:
                    return geo
            except Exception:
                pass
        return "Москва"

    @router.get("/api/lifekit/summary")
    async def lifekit_summary(city: str = "", cold_sensitivity: str = "normal", refresh: bool = False):
        resolved_city = await _resolve_city(city)
        timers = await timer_provider().list_timers(status="running") if timer_provider() else []
        countdowns = await countdown_provider().list_countdowns(status="active") if countdown_provider() else []
        reminders = await reminder_provider().list_reminders(status="pending", limit=5) if (reminder_provider and reminder_provider()) else []
        shopping = await shopping_provider().list_items() if shopping_provider() else {"source": "off", "items": []}
        recipes = await kitchen_provider().list_recipes() if kitchen_provider() else []
        food = await kitchen_provider().list_food_log(days=3, limit=15) if kitchen_provider() else []
        notes = await quick_notes_provider().search() if quick_notes_provider() else []
        weather = None
        ws = weather_provider()
        if ws is not None:
            try:
                if not refresh:
                    weather = await ws._cache_get(f"weather168:{resolved_city.strip().lower()}", allow_stale=True)
                if weather is None and hasattr(ws, "get_forecast_168h"):
                    weather = await ws.get_forecast_168h(resolved_city, cold_sensitivity=cold_sensitivity)
            except Exception:
                weather = None
        return {
            "status": "ok",
            "city": resolved_city,
            "weather": weather,
            "timers": timers,
            "countdowns": countdowns,
            "reminders": reminders,
            "shopping": shopping,
            "recipes": recipes[:30],
            "food_log": food,
            "quick_notes": notes,
        }

    @router.get("/api/lifekit/weather")
    async def lifekit_weather(city: str = "", cold_sensitivity: str = "normal"):
        ws = weather_provider()
        if ws is None:
            raise HTTPException(status_code=503, detail="WeatherService unavailable")
        resolved_city = await _resolve_city(city)
        return await ws.get_forecast_168h(resolved_city, cold_sensitivity=cold_sensitivity)

    @router.get("/api/lifekit/currencies")
    async def lifekit_currencies():
        cc = currency_provider()
        if cc is None:
            raise HTTPException(status_code=503, detail="CurrencyConverter unavailable")
        return await cc.get_rates_rub()

    @router.post("/api/lifekit/calc")
    async def lifekit_calc(req: CalcReq):
        try:
            return {"status": "ok", **safe_ast_calc(req.expression)}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/api/lifekit/convert-units")
    async def lifekit_convert_units(req: ConvertUnitsReq):
        try:
            return {"status": "ok", **convert_units(req.value, req.from_unit, req.to_unit, ingredient=req.ingredient)}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.get("/api/lifekit/timers")
    async def list_timers():
        ts = timer_provider()
        if ts is None:
            raise HTTPException(status_code=503, detail="TimerStore unavailable")
        return {"status": "ok", "timers": await ts.list_timers(status="running")}

    @router.post("/api/lifekit/timers")
    async def create_timer(req: TimerCreateReq):
        ts = timer_provider()
        if ts is None:
            raise HTTPException(status_code=503, detail="TimerStore unavailable")
        return {"status": "ok", "timer": await ts.start_timer(label=req.label, duration_sec=req.duration_sec, channel_origin=req.channel_origin)}

    @router.post("/api/lifekit/timers/{timer_id}/cancel")
    async def cancel_timer(timer_id: str):
        ts = timer_provider()
        if ts is None:
            raise HTTPException(status_code=503, detail="TimerStore unavailable")
        ok = await ts.cancel_timer(timer_id)
        return {"status": "ok", "cancelled": ok}

    @router.get("/api/lifekit/countdowns")
    async def list_countdowns(pinned_only: bool = False):
        cs = countdown_provider()
        if cs is None:
            raise HTTPException(status_code=503, detail="CountdownStore unavailable")
        return {"status": "ok", "countdowns": await cs.list_countdowns(pinned_only=pinned_only)}

    @router.post("/api/lifekit/countdowns")
    async def create_countdown(req: CountdownCreateReq):
        cs = countdown_provider()
        if cs is None:
            raise HTTPException(status_code=503, detail="CountdownStore unavailable")
        return {"status": "ok", "countdown": await cs.create(**req.model_dump())}

    @router.get("/api/lifekit/shopping")
    async def list_shopping():
        sh = shopping_provider()
        if sh is None:
            raise HTTPException(status_code=503, detail="ShoppingListStore unavailable")
        return {"status": "ok", **(await sh.list_items())}

    @router.post("/api/lifekit/shopping")
    async def add_shopping(req: ShoppingAddReq):
        sh = shopping_provider()
        if sh is None:
            raise HTTPException(status_code=503, detail="ShoppingListStore unavailable")
        return {"status": "ok", "entry": await sh.add_item(req.item)}

    @router.post("/api/lifekit/shopping/{item_id}/toggle")
    async def toggle_shopping(item_id: str, req: ShoppingToggleReq):
        sh = shopping_provider()
        if sh is None:
            raise HTTPException(status_code=503, detail="ShoppingListStore unavailable")
        ok = await sh.toggle_item(item_id, completed=req.completed)
        return {"status": "ok", "updated": ok}

    @router.post("/api/lifekit/shopping/clear-completed")
    async def clear_shopping():
        sh = shopping_provider()
        if sh is None:
            raise HTTPException(status_code=503, detail="ShoppingListStore unavailable")
        cnt = await sh.clear_completed()
        return {"status": "ok", "cleared": cnt}

    @router.get("/api/lifekit/recipes")
    async def list_recipes(q: str = "", tag: str = ""):
        ks = kitchen_provider()
        if ks is None:
            raise HTTPException(status_code=503, detail="KitchenStore unavailable")
        return {"status": "ok", "recipes": await ks.list_recipes(query=q, tag=tag)}

    @router.post("/api/lifekit/recipes")
    async def save_recipe(req: RecipeCreateReq):
        ks = kitchen_provider()
        if ks is None:
            raise HTTPException(status_code=503, detail="KitchenStore unavailable")
        rec = await ks.save_recipe(**req.model_dump())
        return {"status": "ok", "recipe": rec}

    @router.get("/api/lifekit/food")
    async def list_food():
        ks = kitchen_provider()
        if ks is None:
            raise HTTPException(status_code=503, detail="KitchenStore unavailable")
        return {"status": "ok", "items": await ks.list_food_log(days=3), "junk_alert": await ks.check_junk_food_alert()}

    @router.post("/api/lifekit/food")
    async def add_food(req: FoodLogCreateReq):
        ks = kitchen_provider()
        if ks is None:
            raise HTTPException(status_code=503, detail="KitchenStore unavailable")
        return {"status": "ok", "entry": await ks.log_food(**req.model_dump())}

    @router.get("/api/lifekit/notes")
    async def list_quick_notes(q: str = ""):
        qn = quick_notes_provider()
        if qn is None:
            raise HTTPException(status_code=503, detail="QuickNotesStore unavailable")
        return {"status": "ok", "notes": await qn.search(query=q)}

    @router.post("/api/lifekit/notes")
    async def add_quick_note(req: QuickNoteReq):
        qn = quick_notes_provider()
        if qn is None:
            raise HTTPException(status_code=503, detail="QuickNotesStore unavailable")
        return {"status": "ok", "note": await qn.upsert(req.label, req.value)}

    return router
