"""LifeKit everyday utilities, timers, countdowns, kitchen, quick notes, and shopping domain toolset."""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from pydantic import Field

from backend.agent.tools.base import (
    BaseToolset,
    ToolArgsBase,
    ToolDeps,
    ToolError,
    ToolSpec,
    parse_int,
    require_str,
)


class Weather168hArgs(ToolArgsBase):
    city: Optional[str] = None
    cold_sensitivity: Optional[str] = None


class CalcArgs(ToolArgsBase):
    expression: str


class ConvertUnitsArgs(ToolArgsBase):
    value: float
    from_unit: str
    to_unit: str
    ingredient: Optional[str] = None


class CurrencyArgs(ToolArgsBase):
    amount: float
    from_cur: str
    to_cur: Optional[str] = None


class RandomChoiceArgs(ToolArgsBase):
    options: Optional[List[str]] = None
    dice: Optional[str] = None
    coin: bool = False


class TimeCalcArgs(ToolArgsBase):
    event_time_hhmm: Optional[str] = None
    commute_minutes: int = 0
    target_date: Optional[str] = None


class TranslateArgs(ToolArgsBase):
    text: str
    target_lang: Optional[str] = None


class QuickNotesReadArgs(ToolArgsBase):
    query: Optional[str] = None


class QuickNotesSaveArgs(ToolArgsBase):
    label: str
    value: str


class TimerStartArgs(ToolArgsBase):
    label: Optional[str] = None
    duration_sec: int


class EmptyArgs(ToolArgsBase):
    pass


class CountdownCreateArgs(ToolArgsBase):
    title: str
    target_date: str
    direction: Optional[str] = None


class RecipeSaveArgs(ToolArgsBase):
    title: str
    ingredients: List[str]
    steps: List[str]


class RecipeListArgs(ToolArgsBase):
    query: Optional[str] = None
    tag: Optional[str] = None


class FoodLogArgs(ToolArgsBase):
    description: str = Field(description="Что съел или выпил игрок (или 'Приём пищи', если блюдо не уточнено)")
    meal_slot: Optional[str] = Field(default=None, description="breakfast | lunch | dinner | snack")
    category: Optional[str] = None


class ShoppingAddArgs(ToolArgsBase):
    item: str


class ShoppingToggleArgs(ToolArgsBase):
    item_id: str
    completed: bool = True


def _require_lifekit(deps: ToolDeps) -> Dict[str, Any]:
    lk = deps.resolve(deps.lifekit_provider)
    if not isinstance(lk, dict):
        raise ToolError("Подсистема LifeKit не инициализирована")
    return lk


def _check_lifekit_service(key: str):
    def _check(_ctx: Any, deps: ToolDeps) -> Tuple[bool, str]:
        lk = deps.resolve(deps.lifekit_provider)
        if not isinstance(lk, dict) or lk.get(key) is None:
            return False, f"lifekit_{key}_unavailable"
        return True, "ok"

    return _check


async def _handle_calc(args: Dict[str, Any], _ctx: Any, _deps: ToolDeps) -> Dict[str, Any]:
    from backend.lifekit.utilities import safe_ast_calc

    return safe_ast_calc(require_str(args, "expression"))


async def _handle_convert_units(args: Dict[str, Any], _ctx: Any, _deps: ToolDeps) -> Dict[str, Any]:
    from backend.lifekit.utilities import convert_units

    return convert_units(
        float(args.get("value") or 0.0),
        require_str(args, "from_unit"),
        require_str(args, "to_unit"),
        ingredient=args.get("ingredient"),
    )


async def _handle_random_choice(args: Dict[str, Any], _ctx: Any, _deps: ToolDeps) -> Dict[str, Any]:
    from backend.lifekit.utilities import random_choice

    return random_choice(options=args.get("options"), dice=args.get("dice"), coin=bool(args.get("coin", False)))


async def _handle_time_calc(args: Dict[str, Any], _ctx: Any, _deps: ToolDeps) -> Dict[str, Any]:
    from backend.lifekit.utilities import time_and_date_calc

    return time_and_date_calc(
        event_time_hhmm=args.get("event_time_hhmm"),
        commute_minutes=parse_int(args, "commute_minutes", 0),
        target_date=args.get("target_date"),
    )


async def _handle_translate(args: Dict[str, Any], _ctx: Any, _deps: ToolDeps) -> Dict[str, Any]:
    from backend.lifekit.utilities import quick_translate

    return quick_translate(require_str(args, "text"), target_lang=str(args.get("target_lang") or "ru"))


async def _handle_weather_168h(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    ws = _require_lifekit(deps).get("weather")
    if ws is None:
        raise ToolError("WeatherService недоступен")
    return await ws.get_forecast_168h(
        str(args.get("city") or "Москва"),
        cold_sensitivity=str(args.get("cold_sensitivity") or "normal"),
    )


async def _handle_currency(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    cc = _require_lifekit(deps).get("currency")
    if cc is None:
        raise ToolError("CurrencyConverter недоступен")
    return await cc.convert(float(args.get("amount") or 1), require_str(args, "from_cur"), str(args.get("to_cur") or "RUB"))


async def _handle_qn_read(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    qn = _require_lifekit(deps).get("quick_notes")
    return {"notes": await qn.search(str(args.get("query") or ""))}


async def _handle_qn_save(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    qn = _require_lifekit(deps).get("quick_notes")
    return await qn.upsert(require_str(args, "label"), require_str(args, "value"))


async def _handle_timer_start(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    ts = _require_lifekit(deps).get("timers")
    return await ts.start_timer(label=str(args.get("label") or "Таймер"), duration_sec=parse_int(args, "duration_sec", 60))


async def _handle_timer_list(_args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    ts = _require_lifekit(deps).get("timers")
    return {"timers": await ts.list_timers(status="running")}


async def _handle_countdown_create(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    cs = _require_lifekit(deps).get("countdowns")
    return await cs.create(
        title=require_str(args, "title"),
        target_date=require_str(args, "target_date"),
        direction=str(args.get("direction") or "down"),
    )


async def _handle_countdown_list(_args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    cs = _require_lifekit(deps).get("countdowns")
    return {"countdowns": await cs.list_countdowns()}


async def _handle_recipe_save(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    ks = _require_lifekit(deps).get("kitchen")
    return await ks.save_recipe(
        title=require_str(args, "title"),
        ingredients=list(args.get("ingredients") or []),
        steps=list(args.get("steps") or []),
        is_external=bool(args.get("is_external", False)),
    )


async def _handle_recipe_list(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    ks = _require_lifekit(deps).get("kitchen")
    return {"recipes": await ks.list_recipes(query=str(args.get("query") or ""), tag=str(args.get("tag") or ""))}


async def _handle_food_log(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    ks = _require_lifekit(deps).get("kitchen")
    return await ks.log_food(
        description=require_str(args, "description"),
        meal_slot=str(args.get("meal_slot") or "lunch"),
        category=str(args.get("category") or "balanced"),
    )


async def _handle_shopping_list(_args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    sh = _require_lifekit(deps).get("shopping")
    return await sh.list_items()


async def _handle_shopping_add(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    sh = _require_lifekit(deps).get("shopping")
    return await sh.add_item(require_str(args, "item"))


async def _handle_shopping_toggle(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    sh = _require_lifekit(deps).get("shopping")
    return {"updated": await sh.toggle_item(require_str(args, "item_id"), completed=bool(args.get("completed", True)))}


class LifeKitToolset(BaseToolset):
    domain = "lifekit"

    def build_specs(self) -> List[ToolSpec]:
        d = self.domain
        return [
            ToolSpec("lifekit_weather_168h", d, "Погода 168ч + AQI/UV + совет по одежде", _handle_weather_168h, Weather168hArgs, check_fn=_check_lifekit_service("weather"), group="lifekit"),
            ToolSpec("lifekit_calc", d, "Безопасный научный/программистский AST-калькулятор (bin/hex)", _handle_calc, CalcArgs, group="lifekit"),
            ToolSpec("lifekit_convert_units", d, "Конвертер единиц, кулинарных мер, скорости и часовых поясов", _handle_convert_units, ConvertUnitsArgs, group="lifekit"),
            ToolSpec("lifekit_currency", d, "Конвертер валют (ЦБ РФ + крипто)", _handle_currency, CurrencyArgs, check_fn=_check_lifekit_service("currency"), group="lifekit"),
            ToolSpec("lifekit_random_choice", d, "Монетка, кубики (d6/2d20) или выбор из списка", _handle_random_choice, RandomChoiceArgs, group="lifekit"),
            ToolSpec("lifekit_time_calc", d, "Расчёт времени выхода или рабочих дней до даты", _handle_time_calc, TimeCalcArgs, group="lifekit"),
            ToolSpec("lifekit_translate", d, "Быстрый перевод фраз с пояснением", _handle_translate, TranslateArgs, group="lifekit"),
            ToolSpec("lifekit_quick_notes_read", d, "Поиск в быстрых шпаргалках (домофон/трек)", _handle_qn_read, QuickNotesReadArgs, check_fn=_check_lifekit_service("quick_notes"), exfiltration_read=True, group="lifekit"),
            ToolSpec("lifekit_quick_notes_save", d, "Сохранить быструю шпаргалку", _handle_qn_save, QuickNotesSaveArgs, check_fn=_check_lifekit_service("quick_notes"), read_only=False, mutating=True, group="lifekit"),
            ToolSpec("lifekit_timer_start", d, "Запустить именованный таймер", _handle_timer_start, TimerStartArgs, check_fn=_check_lifekit_service("timers"), read_only=False, mutating=True, group="lifekit"),
            ToolSpec("lifekit_timer_list", d, "Показать активные таймеры", _handle_timer_list, EmptyArgs, check_fn=_check_lifekit_service("timers"), group="lifekit"),
            ToolSpec("lifekit_countdown_create", d, "Создать обратный или прямой отсчёт до даты", _handle_countdown_create, CountdownCreateArgs, check_fn=_check_lifekit_service("countdowns"), read_only=False, mutating=True, group="lifekit"),
            ToolSpec("lifekit_countdown_list", d, "Список активных отсчётов дат", _handle_countdown_list, EmptyArgs, check_fn=_check_lifekit_service("countdowns"), group="lifekit"),
            ToolSpec("lifekit_recipe_save", d, "Сохранить рецепт в Книгу рецептов (.md)", _handle_recipe_save, RecipeSaveArgs, check_fn=_check_lifekit_service("kitchen"), read_only=False, mutating=True, group="lifekit"),
            ToolSpec("lifekit_recipe_list", d, "Найти рецепты в Книге", _handle_recipe_list, RecipeListArgs, check_fn=_check_lifekit_service("kitchen"), group="lifekit"),
            ToolSpec("lifekit_food_log", d, "Записать приём пищи или напиток в дневник питания (вызывай каждый раз, когда игрок сообщает, что поел/покушал/съел/сьел что-то или выпил чай/кофе)", _handle_food_log, FoodLogArgs, check_fn=_check_lifekit_service("kitchen"), read_only=False, mutating=True, group="lifekit"),
            ToolSpec("lifekit_shopping_list", d, "Получить список покупок (HA или локальный)", _handle_shopping_list, EmptyArgs, check_fn=_check_lifekit_service("shopping"), group="lifekit"),
            ToolSpec("lifekit_shopping_add", d, "Добавить покупку в список", _handle_shopping_add, ShoppingAddArgs, check_fn=_check_lifekit_service("shopping"), read_only=False, mutating=True, group="lifekit"),
            ToolSpec("lifekit_shopping_toggle", d, "Отметить покупку выполненной", _handle_shopping_toggle, ShoppingToggleArgs, check_fn=_check_lifekit_service("shopping"), read_only=False, mutating=True, group="lifekit"),
        ]
