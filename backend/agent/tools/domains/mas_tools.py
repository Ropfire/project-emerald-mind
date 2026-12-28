"""MAS Spaceroom actions, background recipes, and meme delivery domain toolset."""
from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional, Tuple

from pydantic import Field

from backend.agent.tools.base import (
    BaseToolset,
    ToolArgsBase,
    ToolDeps,
    ToolError,
    ToolSpec,
    require_str,
)
from backend.agent.tools.policies import resolve_turn_meta
from backend.embodiment.actions import format_action, normalize_actions, should_stop_room_music
from backend.observability.trace_context import get_current_trace
from backend.security.guard import ALLOWED_ACTIONS

for _prof_actions in ALLOWED_ACTIONS.values():
    _prof_actions.add("send_meme")


class MasActionArgs(ToolArgsBase):
    action: str = Field(
        description=(
            "Одно из: weather:clear|rain|snow|thunder|overcast, "
            "music:piano|monika|your_reality|silence|stop, islands, "
            "minigame:pong|chess|nou|hangman, clothes, hair, kiss, hug"
        )
    )


class SendMemeArgs(ToolArgsBase):
    query: str = Field(description="Тема, ситуация или эмоция для мема")
    mode: Literal["auto", "local", "web", "caption"] = "auto"
    top_text: Optional[str] = Field(default=None, description="Верхняя подпись (для mode='caption')")
    bottom_text: Optional[str] = Field(default=None, description="Нижняя подпись (для mode='caption')")
    channel: Optional[Literal["spaceroom", "telegram", "dashboard", "android"]] = None


class RecipeListArgs(ToolArgsBase):
    query: Optional[str] = Field(default=None, description="Необязательный фильтр по теме")


class RecipeRunArgs(ToolArgsBase):
    recipe_id: str = Field(description="ID навыка из recipe_list")
    args: Optional[Dict[str, Any]] = Field(default=None, description="Параметры навыка")


class RecipeStatusArgs(ToolArgsBase):
    run_id: Optional[str] = Field(default=None, description="Необязательный ID запуска (rcp_...)")


def _check_recipes(_ctx: Any, deps: ToolDeps) -> Tuple[bool, str]:
    if deps.recipe_provider is None:
        return False, "recipes_unavailable"
    return True, "ok"


def _check_memes(_ctx: Any, deps: ToolDeps) -> Tuple[bool, str]:
    if deps.resolve(deps.meme_provider) is None:
        return False, "meme_service_unavailable"
    return True, "ok"


async def _handle_mas_action(args: Dict[str, Any], _ctx: Any, _deps: ToolDeps) -> Dict[str, Any]:
    raw = require_str(args, "action")
    normalized = normalize_actions([raw])
    if not normalized:
        raise ToolError(f"Недопустимое игровое действие MAS: {raw}")
    act = normalized[0]
    formatted = format_action(act)
    # KNOWN_LANDMINES #11: music:stop / music:silence must NEVER stop room_music.
    if should_stop_room_music(act):
        try:
            from backend.music import get_room_music_service

            get_room_music_service().stop()
        except Exception:
            pass
    return {"queued": True, "action": formatted}


async def _handle_send_meme(args: Dict[str, Any], ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    ms = deps.resolve(deps.meme_provider)
    if ms is None:
        return {"ok": False, "error": "MemeService недоступен"}
    tg = deps.resolve(deps.telegram_provider)
    meta = resolve_turn_meta(ctx, deps.privacy_state)
    ch = str(args.get("channel") or ("spaceroom" if meta.channel == "mas" else meta.channel) or "spaceroom")
    return await ms.deliver_meme(
        query=str(args.get("query") or "fun"),
        mode=str(args.get("mode") or "auto"),
        top_text=str(args.get("top_text") or ""),
        bottom_text=str(args.get("bottom_text") or ""),
        channel=ch,
        telegram_bridge=tg,
    )


async def _handle_recipe_list(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    eng = deps.resolve(deps.recipe_provider)
    if eng is None:
        return {"available": False, "error": "Подсистема фоновых рецептов не активна"}
    query = str(args.get("query") or "").strip() or None
    items = eng.list_recipes(query=query)
    return {"count": len(items), "recipes": items}


async def _handle_recipe_run(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    eng = deps.resolve(deps.recipe_provider)
    if eng is None:
        return {"available": False, "error": "Подсистема фоновых рецептов не активна"}
    recipe_id = require_str(args, "recipe_id")
    raw_args = args.get("args")
    if raw_args is not None and not isinstance(raw_args, dict):
        raise ToolError("Параметр 'args' должен быть объектом")
    tr = get_current_trace()
    parent_trace_id = tr.trace_id if tr is not None else None
    origin_channel = tr.channel if tr is not None else "mas"
    try:
        return await eng.start_recipe(
            recipe_id,
            args=raw_args or {},
            origin_channel=origin_channel,
            parent_trace_id=parent_trace_id,
        )
    except Exception as exc:
        raise ToolError(str(exc)) from exc


async def _handle_recipe_status(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    eng = deps.resolve(deps.recipe_provider)
    if eng is None:
        return {"available": False, "error": "Подсистема фоновых рецептов не активна"}
    run_id = str(args.get("run_id") or "").strip()
    if run_id:
        run = await eng.get_run(run_id)
        if run is None:
            return {"found": False, "run_id": run_id}
        return {"found": True, "run": run}
    runs = await eng.list_runs(limit=10)
    return {"count": len(runs), "runs": runs}


class MasToolset(BaseToolset):
    domain = "mas"

    def build_specs(self) -> List[ToolSpec]:
        return [
            ToolSpec(
                "mas_action",
                self.domain,
                "Выполнить игровое действие в комнате Spaceroom MAS (погода, встроенная музыка, острова, мини-игра, смена образа, объятие/поцелуй)",
                _handle_mas_action,
                MasActionArgs,
                read_only=False,
                mutating=True,
                group="core",
            ),
            ToolSpec(
                "send_meme",
                self.domain,
                "Подобрать или сгенерировать мем/гифку и отправить его игроку (если диалог в комнате MAS - мем уйдёт в Telegram и Dashboard без показа поверх сцены MAS)",
                _handle_send_meme,
                SendMemeArgs,
                check_fn=_check_memes,
                read_only=False,
                mutating=False,
                group="memes",
            ),
            ToolSpec(
                "recipe_list",
                self.domain,
                "Найти доступные фоновые навыки (Recipes) по теме или ключевым словам",
                _handle_recipe_list,
                RecipeListArgs,
                check_fn=_check_recipes,
                group="recipes",
            ),
            ToolSpec(
                "recipe_run",
                self.domain,
                "Запустить фоновый навык (Recipe) без паузы в разговоре; результат придёт через Notice",
                _handle_recipe_run,
                RecipeRunArgs,
                check_fn=_check_recipes,
                read_only=False,
                mutating=True,
                group="recipes",
            ),
            ToolSpec(
                "recipe_status",
                self.domain,
                "Проверить статус запущенного фонового навыка или список активных задач",
                _handle_recipe_status,
                RecipeStatusArgs,
                check_fn=_check_recipes,
                group="recipes",
            ),
        ]
