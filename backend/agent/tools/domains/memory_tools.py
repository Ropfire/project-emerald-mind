"""Memory, diary, notes, reminders, and gift history domain toolset."""
from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Literal, Optional, Tuple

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
from backend.memory.models import Fact
from backend.tools import gift_history_tool, notes_manager


class WriteNoteArgs(ToolArgsBase):
    title: str
    body: str


class ReadNoteArgs(ToolArgsBase):
    title: str


class EmptyArgs(ToolArgsBase):
    pass


class SetReminderArgs(ToolArgsBase):
    text: str = Field(description="Текст напоминания или обещания")
    due_at: Optional[str] = Field(default=None, description="Опциональная дата/время в формате ISO-8601 (UTC)")


class ListRemindersArgs(ToolArgsBase):
    status: Optional[Literal["pending", "completed", "all"]] = "pending"
    limit: int = Field(default=20, ge=1, le=100)


class CompleteReminderArgs(ToolArgsBase):
    reminder_id: str = Field(description="Полный UUID или префикс (>=8 символов)")


class SearchMemoryArgs(ToolArgsBase):
    query: str
    scope: Optional[Literal["user", "agent", "session", "all"]] = None
    kind: Optional[Literal["fact", "preference", "rule", "milestone", "intent", "procedural"]] = None
    include_history: bool = Field(default=False, description="Включать устаревшие версии фактов (как было раньше)")
    limit: int = Field(default=6, ge=1, le=15)


class SearchEpisodesArgs(ToolArgsBase):
    query: str = Field(description="Поисковый запрос по прошлым диалогам")
    limit: int = Field(default=8, ge=1, le=20)


class RememberFactArgs(ToolArgsBase):
    content: str = Field(description="Краткая формулировка факта")
    kind: Literal["fact", "preference", "rule", "milestone", "intent", "procedural"] = "fact"
    scope: Literal["user", "agent", "session"] = "user"
    category: Optional[str] = None
    importance: float = Field(default=0.75, ge=0.1, le=1.0)


class ReadDiaryArgs(ToolArgsBase):
    filename: Optional[str] = Field(default=None, description="Имя файла (например 2026-11-26.md); без него вернёт список")
    limit: int = Field(default=8, ge=1, le=20)


class GiftHistoryArgs(ToolArgsBase):
    query: Optional[str] = Field(default=None, description="Опциональный фильтр по названию подарка (например кофе, розы, помадка)")
    limit: int = Field(default=10, ge=1, le=30)


def _check_gift_store(_ctx: Any, deps: ToolDeps) -> Tuple[bool, str]:
    if deps.resolve(deps.gift_store_provider) is None:
        return False, "gift_store_unavailable"
    return True, "ok"


def _read_diary_sync(deps: ToolDeps, filename: Optional[str], limit: int) -> Dict[str, Any]:
    from backend.dashboard.router import list_diary_files, resolve_safe_diary_path

    if not filename or not str(filename).strip():
        files = list_diary_files(deps.diary_dir)[: max(1, min(limit, 20))]
        return {"files": files, "count": len(files)}
    try:
        target, rel_name, kind = resolve_safe_diary_path(deps.diary_dir, str(filename).strip())
    except Exception as exc:
        raise ToolError(f"Некорректный путь дневника: {exc}") from exc
    if not target.is_file():
        raise ToolError("Файл дневника не найден")
    content = target.read_text(encoding="utf-8", errors="replace")
    return {"filename": rel_name, "kind": kind, "content": content[-4000:], "truncated": len(content) > 4000}


async def _handle_write_note(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    try:
        return await asyncio.to_thread(deps.notes.write_note, require_str(args, "title"), require_str(args, "body"))
    except notes_manager.NotesError as exc:
        raise ToolError(str(exc)) from exc


async def _handle_read_note(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    try:
        return await asyncio.to_thread(deps.notes.read_note, require_str(args, "title"))
    except notes_manager.NotesError as exc:
        raise ToolError(str(exc)) from exc


async def _handle_list_notes(_args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    try:
        return {"notes": await asyncio.to_thread(deps.notes.list_notes)}
    except notes_manager.NotesError as exc:
        raise ToolError(str(exc)) from exc


async def _handle_read_diary(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    return await asyncio.to_thread(_read_diary_sync, deps, args.get("filename"), parse_int(args, "limit", 8))


async def _handle_gift_history(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    g_store = deps.resolve(deps.gift_store_provider)
    q = str(args.get("query") or "").strip() or None
    text = await gift_history_tool.get_gift_history(g_store, query=q, limit=parse_int(args, "limit", 10))
    return {"summary": text}


async def _handle_set_reminder(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    if deps.reminder_store is None:
        raise ToolError("Хранилище напоминаний недоступно")
    text = require_str(args, "text")
    due_at = args.get("due_at")
    if due_at is not None and not isinstance(due_at, str):
        raise ToolError("Параметр 'due_at' должен быть строкой ISO-8601")
    try:
        reminder = await deps.reminder_store.add(
            text=text,
            due_at=due_at.strip() if isinstance(due_at, str) and due_at.strip() else None,
            source="chat",
            rrule=str(args.get("rrule")).strip() if args.get("rrule") else None,
            repeat_mode=str(args.get("repeat_mode") or "calendar"),
            importance=str(args.get("importance") or "normal"),
            group_tag=str(args.get("group_tag") or "general"),
            preferred_channel=str(args.get("preferred_channel") or "auto"),
        )
        return {"status": "created", "reminder": reminder}
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


async def _handle_list_reminders(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    if deps.reminder_store is None:
        raise ToolError("Хранилище напоминаний недоступно")
    status = str(args.get("status") or "pending").strip() or "pending"
    try:
        items = await deps.reminder_store.list_reminders(status=status, limit=parse_int(args, "limit", 20))
        return {"reminders": items, "count": len(items)}
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


async def _handle_complete_reminder(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    if deps.reminder_store is None:
        raise ToolError("Хранилище напоминаний недоступно")
    rid = require_str(args, "reminder_id")
    try:
        completed = await deps.reminder_store.complete(rid)
        return {"completed": bool(completed), "reminder_id": rid}
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


async def _handle_search_episodes(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    if deps.memory_store is None:
        raise ToolError("Хранилище памяти недоступно")
    query = require_str(args, "query")
    limit = max(1, min(parse_int(args, "limit", 8), 20))
    if hasattr(deps.memory_store, "search_episodes"):
        found_eps = await deps.memory_store.search_episodes(query=query, limit=limit)
    else:
        recent_eps = await deps.memory_store.get_recent_episodes(limit=max(limit * 2, 20))
        q_low = query.lower()
        found_eps = [
            ep for ep in recent_eps
            if q_low in (ep.summary or "").lower()
            or q_low in (ep.user_input_raw or "").lower()
            or q_low in (ep.agent_response_raw or "").lower()
        ][:limit]
    serialized = [
        {
            "id": ep.id,
            "ts": ep.timestamp.isoformat(),
            "summary": (ep.summary or "")[:200],
            "user": (ep.user_input_raw or "")[:240],
            "monika": (ep.agent_response_raw or "")[:240],
            "emotion": ep.emotion,
            "mas_expression": ep.mas_expression,
            "location": ep.location,
        }
        for ep in found_eps
    ]
    return {"episodes": serialized, "count": len(serialized)}


async def _handle_search_memory(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    if deps.memory_store is None:
        raise ToolError("Хранилище памяти недоступно")
    query = require_str(args, "query")
    limit = max(1, min(parse_int(args, "limit", 6), 15))
    scope_arg = str(args.get("scope") or "").strip().lower() or None
    kind_arg = str(args.get("kind") or "").strip().lower() or None
    include_history = bool(args.get("include_history", False))

    recall_kwargs: Dict[str, Any] = {"query": query, "limit": limit}
    if scope_arg and scope_arg != "all":
        recall_kwargs["scope"] = scope_arg
    if kind_arg:
        recall_kwargs["kinds"] = [kind_arg]
    try:
        facts = await deps.memory_store.recall_facts(**recall_kwargs)
    except TypeError:
        facts = await deps.memory_store.recall_facts(query=query, limit=limit)

    history_entries: List[Dict[str, Any]] = []
    if include_history and hasattr(deps.memory_store, "get_fact_history"):
        seen_ids = set()
        for item in facts[:3]:
            fid = getattr(item, "id", getattr(getattr(item, "fact", None), "id", ""))
            if not fid:
                continue
            try:
                chain = await deps.memory_store.get_fact_history(fid)
            except Exception:
                chain = []
            for hf in chain:
                if hf.id in seen_ids:
                    continue
                seen_ids.add(hf.id)
                if hf.status != "active":
                    history_entries.append({
                        "id": hf.id,
                        "status": hf.status,
                        "kind": hf.kind,
                        "content": hf.content,
                        "valid_from": hf.valid_from.isoformat() if hf.valid_from else None,
                        "valid_to": hf.valid_to.isoformat() if hf.valid_to else None,
                    })

    if hasattr(deps.memory_store, "search_episodes"):
        found_eps = await deps.memory_store.search_episodes(query=query, limit=4)
        matched_eps = [
            {"ts": ep.timestamp.isoformat(), "user": (ep.user_input_raw or "")[:140], "monika": (ep.agent_response_raw or "")[:140]}
            for ep in found_eps[:4]
        ]
    else:
        episodes = await deps.memory_store.get_recent_episodes(limit=10)
        q_low = query.lower()
        matched_eps = [
            {"ts": ep.timestamp.isoformat(), "user": (ep.user_input_raw or "")[:140], "monika": (ep.agent_response_raw or "")[:140]}
            for ep in episodes
            if q_low in (ep.user_input_raw or "").lower() or q_low in (ep.agent_response_raw or "").lower()
        ][:4]

    out_dict: Dict[str, Any] = {
        "facts": [
            {
                "id": getattr(f, "id", getattr(getattr(f, "fact", None), "id", "")),
                "kind": getattr(f, "kind", getattr(getattr(f, "fact", None), "kind", "fact")),
                "scope": getattr(f, "scope", getattr(getattr(f, "fact", None), "scope", "user")),
                "content": getattr(f, "content", getattr(getattr(f, "fact", None), "content", str(f))),
            }
            for f in facts
        ],
        "episodes": matched_eps,
    }
    if history_entries:
        out_dict["history"] = history_entries
    return out_dict


async def _handle_remember_fact(args: Dict[str, Any], _ctx: Any, deps: ToolDeps) -> Dict[str, Any]:
    if deps.memory_store is None:
        raise ToolError("Хранилище памяти недоступно")
    content = require_str(args, "content")
    kind = str(args.get("kind") or "fact").strip().lower()
    if kind not in ("fact", "preference", "rule", "milestone", "intent", "procedural"):
        kind = "fact"
    scope = str(args.get("scope") or "user").strip().lower()
    if scope not in ("user", "agent", "session"):
        scope = "user"
    category = str(args.get("category") or "general").strip()[:48] or "general"
    try:
        imp = max(0.1, min(1.0, float(args.get("importance", 0.75))))
    except (TypeError, ValueError):
        imp = 0.75
    fact = Fact(
        content=content[:300],
        category=category,
        kind=kind,
        scope=scope,
        importance=imp,
        confidence=0.95,
        source="monika_tool",
        cue=content[:40],
        tags=[category, kind, scope],
    )
    fact_id = await deps.memory_store.remember_fact(fact)
    return {"status": "remembered", "fact_id": fact_id, "kind": kind, "scope": scope, "content": fact.content}


class MemoryToolset(BaseToolset):
    domain = "memory"

    def build_specs(self) -> List[ToolSpec]:
        return [
            ToolSpec("write_note", self.domain, "Записать личную заметку Моники", _handle_write_note, WriteNoteArgs, read_only=False, mutating=True, group="notes"),
            ToolSpec("read_note", self.domain, "Прочитать личную заметку Моники", _handle_read_note, ReadNoteArgs, group="notes"),
            ToolSpec("list_notes", self.domain, "Перечислить личные заметки Моники", _handle_list_notes, EmptyArgs, group="notes"),
            ToolSpec("set_reminder", self.domain, "Создать напоминание или зафиксировать обещание игрока", _handle_set_reminder, SetReminderArgs, read_only=False, mutating=True, group="reminders"),
            ToolSpec("list_reminders", self.domain, "Показать список напоминаний и обещаний", _handle_list_reminders, ListRemindersArgs, group="reminders"),
            ToolSpec("complete_reminder", self.domain, "Отметить напоминание или обещание выполненным по ID", _handle_complete_reminder, CompleteReminderArgs, read_only=False, mutating=True, group="core"),
            ToolSpec("search_memory", self.domain, "Найти факты, цели, привычки, историю изменений или прошлые разговоры в долговременной памяти", _handle_search_memory, SearchMemoryArgs, group="memory"),
            ToolSpec("search_episodes", self.domain, "Найти прошлые диалоги и эпизоды разговоров в полной истории (FTS5)", _handle_search_episodes, SearchEpisodesArgs, group="memory"),
            ToolSpec("remember_fact", self.domain, "Явно запомнить важный факт, вкус, правило, цель (intent), привычку (procedural) или собственное обещание Моники (scope=agent)", _handle_remember_fact, RememberFactArgs, read_only=False, mutating=True, group="memory"),
            ToolSpec("read_diary", self.domain, "Посмотреть список записей личного дневника Моники или прочитать конкретный файл дневника", _handle_read_diary, ReadDiaryArgs, group="memory"),
            ToolSpec("get_gift_history", self.domain, "Узнать историю подарков Монике в MAS: сколько раз дарили предмет, когда в последний раз, любимые традиции и текущие запасы на столе", _handle_gift_history, GiftHistoryArgs, check_fn=_check_gift_store, group="memory"),
        ]
