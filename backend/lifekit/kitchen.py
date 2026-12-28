"""Cooking assistant, RecipeProvider (.md export), FoodLogStore, and HA todo.shopping_list proxy."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Union

import aiosqlite

from backend.bridges.telegram.formatting import escape_tg_html
from backend.hygiene.prompt_fence import TrustTier, fence_external_data
from backend.storage.sqlite_manager import SQLiteConnectionManager

logger = logging.getLogger("monika.lifekit.kitchen")

_AISLE_KEYWORDS: Dict[str, tuple[str, ...]] = {
    "Молочное": ("молок", "сыр", "творог", "йогурт", "масл", "сметан", "кефир"),
    "Овощи и фрукты": ("яблок", "банан", "томат", "помидор", "огур", "лук", "чеснок", "морков", "картоф", "зелен", "лимон"),
    "Рыба / Мясо": ("рыб", "лосос", "форел", "кревет", "куриц", "индейк", "мяс", "фарш"),
    "Бакалея": ("рис", "греч", "макарон", "мук", "сахар", "соль", "хлоп", "круп", "масло олив"),
    "Напитки": ("кофе", "чай", "сок", "вода", "какао"),
}


def classify_aisle(item_name: str) -> str:
    low = (item_name or "").lower()
    for aisle, words in _AISLE_KEYWORDS.items():
        if any(w in low for w in words):
            return aisle
    return "Прочее"


def _slugify(title: str) -> str:
    s = re.sub(r"[^a-zA-Zа-яА-Я0-9_-]+", "_", (title or "recipe").strip()).strip("_")
    return s[:64] or "recipe"


def extract_timer_seconds_from_step(step_text: str) -> Optional[int]:
    m = re.search(r"(\d{1,3})\s*(мин|минут|сек|секунд|ч|час)", (step_text or "").lower())
    if not m:
        return None
    val = int(m.group(1))
    unit = m.group(2)
    if unit.startswith("с"):
        return val
    if unit.startswith("ч"):
        return val * 3600
    return val * 60


class RecipeProvider(ABC):
    """Shared contract for local SQLite/.md Recipe Book and future Mealie MCP integration."""

    @abstractmethod
    async def save_recipe(
        self,
        *,
        title: str,
        ingredients: List[str],
        steps: List[str],
        tags: Optional[List[str]] = None,
        servings: int = 2,
        source_url: Optional[str] = None,
        notes: str = "",
        is_external: bool = False,
    ) -> Dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    async def list_recipes(self, query: str = "", tag: str = "") -> List[Dict[str, Any]]:
        raise NotImplementedError


class KitchenStore(RecipeProvider):
    """Stores recipes (+ Markdown export), step-by-step cooking session, and food_log."""

    def __init__(
        self,
        db_path: Union[str, Path],
        *,
        recipes_dir: Optional[Union[str, Path]] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db_path = str(Path(db_path).resolve().absolute())
        self.recipes_dir = (
            Path(recipes_dir).resolve().absolute()
            if recipes_dir is not None
            else (Path(self.db_path).parent.parent / "lifekit_notes" / "recipes")
        )
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._manager: Optional[SQLiteConnectionManager] = None
        self._db: Optional[aiosqlite.Connection] = None
        self._init_lock = asyncio.Lock()
        self._cooking_session: Optional[Dict[str, Any]] = None

    async def initialize(self) -> None:
        async with self._init_lock:
            if self._db is not None:
                return
            mgr = SQLiteConnectionManager.for_path(self.db_path)
            conn = await mgr.acquire()
            self._manager = mgr
            self._db = conn
            async with mgr.write_transaction() as tx:
                await tx.execute(
                    """
                    CREATE TABLE IF NOT EXISTS lifekit_recipes (
                        id TEXT PRIMARY KEY,
                        title TEXT NOT NULL,
                        tags_json TEXT NOT NULL DEFAULT '[]',
                        servings INTEGER NOT NULL DEFAULT 2,
                        ingredients_json TEXT NOT NULL DEFAULT '[]',
                        steps_json TEXT NOT NULL DEFAULT '[]',
                        source_url TEXT,
                        notes TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL
                    )
                    """
                )
                await tx.execute(
                    """
                    CREATE TABLE IF NOT EXISTS food_log (
                        id TEXT PRIMARY KEY,
                        eaten_at TEXT NOT NULL,
                        meal_slot TEXT NOT NULL DEFAULT 'lunch',
                        description TEXT NOT NULL,
                        category TEXT NOT NULL DEFAULT 'balanced',
                        source TEXT NOT NULL DEFAULT 'chat',
                        created_at TEXT NOT NULL
                    )
                    """
                )

    async def close(self) -> None:
        if self._manager is not None:
            await self._manager.release()
            self._manager = None
            self._db = None

    async def _ensure_init(self) -> None:
        if self._db is None:
            await self.initialize()

    async def save_recipe(
        self,
        *,
        title: str,
        ingredients: List[str],
        steps: List[str],
        tags: Optional[List[str]] = None,
        servings: int = 2,
        source_url: Optional[str] = None,
        notes: str = "",
        is_external: bool = False,
    ) -> Dict[str, Any]:
        await self._ensure_init()
        assert self._manager is not None
        rid = str(uuid.uuid4())[:12]
        now_str = self._now_fn().isoformat()

        clean_title = title.strip()[:160]
        clean_ing = [str(i).strip() for i in (ingredients or []) if str(i).strip()]
        clean_steps = [str(s).strip() for s in (steps or []) if str(s).strip()]
        if is_external:
            clean_steps = [
                fence_external_data(s, tier=TrustTier.TIER_C_UNTRUSTED, source=source_url or "external_recipe").text
                for s in clean_steps
            ]
        clean_tags = [str(t).strip().lower() for t in (tags or []) if str(t).strip()]

        async with self._manager.write_transaction() as tx:
            await tx.execute(
                """
                INSERT INTO lifekit_recipes
                    (id, title, tags_json, servings, ingredients_json, steps_json, source_url, notes, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rid,
                    clean_title,
                    json.dumps(clean_tags, ensure_ascii=False),
                    max(1, int(servings)),
                    json.dumps(clean_ing, ensure_ascii=False),
                    json.dumps(clean_steps, ensure_ascii=False),
                    source_url,
                    notes[:500],
                    now_str,
                ),
            )

        self._export_recipe_md(
            title=clean_title,
            servings=servings,
            tags=clean_tags,
            ingredients=clean_ing,
            steps=clean_steps,
            notes=notes,
        )
        return {
            "id": rid,
            "title": clean_title,
            "tags": clean_tags,
            "servings": servings,
            "ingredients": clean_ing,
            "steps": clean_steps,
            "source_url": source_url,
            "notes": notes,
            "created_at": now_str,
        }

    def _export_recipe_md(
        self,
        *,
        title: str,
        servings: int,
        tags: List[str],
        ingredients: List[str],
        steps: List[str],
        notes: str,
    ) -> None:
        try:
            self.recipes_dir.mkdir(parents=True, exist_ok=True)
            path = self.recipes_dir / f"{_slugify(title)}.md"
            lines = [f"# {title}", "", f"- Порций: {servings}"]
            if tags:
                lines.append(f"- Теги: {', '.join(tags)}")
            lines += ["", "## Ингредиенты"] + [f"- {ing}" for ing in ingredients]
            lines += ["", "## Шаги"] + [f"{idx}. {st}" for idx, st in enumerate(steps, 1)]
            if notes:
                lines += ["", "## Заметки", notes]
            path.write_text("\n".join(lines), encoding="utf-8")
        except Exception as exc:
            logger.warning("Recipe .md export skipped: %s", exc)

    async def list_recipes(self, query: str = "", tag: str = "") -> List[Dict[str, Any]]:
        await self._ensure_init()
        assert self._db is not None
        q = (query or "").strip().lower()
        t = (tag or "").strip().lower()
        cur = await self._db.execute("SELECT * FROM lifekit_recipes ORDER BY created_at DESC")
        out: List[Dict[str, Any]] = []
        for r in await cur.fetchall():
            tags = json.loads(r[2] or "[]")
            if t and t not in tags:
                continue
            if q and q not in r[1].lower() and not any(q in tg for tg in tags):
                continue
            out.append(
                {
                    "id": r[0],
                    "title": r[1],
                    "tags": tags,
                    "servings": int(r[3]),
                    "ingredients": json.loads(r[4] or "[]"),
                    "steps": json.loads(r[5] or "[]"),
                    "source_url": r[6],
                    "notes": r[7],
                    "created_at": r[8],
                }
            )
        return out

    async def start_cooking_session(self, recipe_id: str) -> Optional[Dict[str, Any]]:
        recipes = await self.list_recipes()
        rec = next((r for r in recipes if r["id"] == recipe_id), None)
        if rec is None:
            return None
        self._cooking_session = {"recipe": rec, "step_index": 0}
        return self.current_cooking_step()

    def current_cooking_step(self) -> Optional[Dict[str, Any]]:
        if not self._cooking_session:
            return None
        rec = self._cooking_session["recipe"]
        idx = self._cooking_session["step_index"]
        steps = rec.get("steps") or []
        if idx >= len(steps):
            return {"done": True, "title": rec["title"]}
        step_txt = steps[idx]
        return {
            "done": False,
            "title": rec["title"],
            "step_number": idx + 1,
            "total_steps": len(steps),
            "step_text": step_txt,
            "suggested_timer_sec": extract_timer_seconds_from_step(step_txt),
        }

    def advance_cooking_step(self) -> Optional[Dict[str, Any]]:
        if not self._cooking_session:
            return None
        self._cooking_session["step_index"] += 1
        return self.current_cooking_step()

    @staticmethod
    def format_telegram_card(recipe: Dict[str, Any]) -> str:
        ing_lines = "\n".join(f"• {escape_tg_html(i)}" for i in (recipe.get("ingredients") or []))
        step_lines = "\n".join(f"{idx}. {escape_tg_html(s)}" for idx, s in enumerate(recipe.get("steps") or [], 1))
        return (
            f"<b>🍽 {escape_tg_html(recipe.get('title', 'Рецепт'))}</b> (порций: {recipe.get('servings', 2)})\n\n"
            f"<b>Ингредиенты:</b>\n{ing_lines}\n\n"
            f"<b>Приготовление:</b>\n{step_lines}"
        )

    async def log_food(
        self,
        *,
        description: str,
        meal_slot: str = "lunch",
        category: str = "balanced",
        source: str = "chat",
    ) -> Dict[str, Any]:
        await self._ensure_init()
        assert self._manager is not None
        cat = category if category in ("healthy", "balanced", "fastfood_junk", "sweets", "skipped") else "balanced"
        fid = str(uuid.uuid4())[:12]
        now_str = self._now_fn().isoformat()
        async with self._manager.write_transaction() as tx:
            await tx.execute(
                """
                INSERT INTO food_log (id, eaten_at, meal_slot, description, category, source, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (fid, now_str, meal_slot[:24], description.strip()[:300], cat, source[:32], now_str),
            )
        return {"id": fid, "eaten_at": now_str, "meal_slot": meal_slot, "description": description.strip(), "category": cat}

    async def list_food_log(self, *, days: int = 3, limit: int = 30) -> List[Dict[str, Any]]:
        await self._ensure_init()
        assert self._db is not None
        cutoff = (self._now_fn() - timedelta(days=max(1, int(days)))).isoformat()
        cur = await self._db.execute(
            "SELECT id, eaten_at, meal_slot, description, category, source FROM food_log WHERE eaten_at >= ? ORDER BY eaten_at DESC LIMIT ?",
            (cutoff, limit),
        )
        return [
            {"id": r[0], "eaten_at": r[1], "meal_slot": r[2], "description": r[3], "category": r[4], "source": r[5]}
            for r in await cur.fetchall()
        ]

    async def check_junk_food_alert(self) -> Optional[str]:
        entries = await self.list_food_log(days=3, limit=20)
        junk_3d = sum(1 for e in entries if e["category"] == "fastfood_junk")
        consec_junk = len(entries) >= 2 and entries[0]["category"] == "fastfood_junk" and entries[1]["category"] == "fastfood_junk"
        if junk_3d >= 3 or consec_junk:
            return (
                "За последние дни игрок часто ел фастфуд. Мягко и с любовью поворчи на тему заботы о здоровье "
                "и предложи простую вкусную альтернативу (рыбный/овощной ужин за 15 минут)."
            )
        return None


class ShoppingListStore:
    """Read-through proxy over HA `todo.shopping_list` when HA enabled, with autonomous SQLite fallback."""

    def __init__(
        self,
        db_path: Union[str, Path],
        *,
        smarthome_provider: Optional[Callable[[], Any]] = None,
        entity_id: str = "todo.shopping_list",
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db_path = str(Path(db_path).resolve().absolute())
        self._smarthome_provider = smarthome_provider
        self.entity_id = entity_id
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._manager: Optional[SQLiteConnectionManager] = None
        self._db: Optional[aiosqlite.Connection] = None

    async def initialize(self) -> None:
        if self._db is not None:
            return
        mgr = SQLiteConnectionManager.for_path(self.db_path)
        conn = await mgr.acquire()
        self._manager = mgr
        self._db = conn
        async with mgr.write_transaction() as tx:
            await tx.execute(
                """
                CREATE TABLE IF NOT EXISTS lifekit_shopping (
                    id TEXT PRIMARY KEY,
                    ha_uid TEXT,
                    item TEXT NOT NULL,
                    aisle TEXT NOT NULL DEFAULT 'Прочее',
                    completed INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                )
                """
            )

    async def close(self) -> None:
        if self._manager is not None:
            await self._manager.release()
            self._manager = None
            self._db = None

    def _ha_client(self) -> Optional[Any]:
        sh = self._smarthome_provider() if callable(self._smarthome_provider) else None
        if sh is not None and getattr(sh, "enabled", False) and hasattr(sh, "get_todo_items"):
            return sh
        return None

    async def list_items(self) -> Dict[str, Any]:
        await self.initialize()
        sh = self._ha_client()
        if sh is not None:
            try:
                ha_items = await sh.get_todo_items(self.entity_id)
                out = []
                for it in ha_items:
                    name = str(it.get("summary") or it.get("item") or "").strip()
                    out.append(
                        {
                            "id": str(it.get("uid") or name),
                            "ha_uid": it.get("uid"),
                            "item": name,
                            "aisle": classify_aisle(name),
                            "completed": str(it.get("status") or "").lower() == "completed",
                        }
                    )
                return {"source": "home_assistant", "items": out}
            except Exception as exc:
                logger.info("HA todo proxy fallback to SQLite: %s", exc)

        assert self._db is not None
        cur = await self._db.execute(
            "SELECT id, ha_uid, item, aisle, completed FROM lifekit_shopping ORDER BY completed ASC, aisle ASC, item ASC"
        )
        items = [
            {"id": r[0], "ha_uid": r[1], "item": r[2], "aisle": r[3], "completed": bool(r[4])}
            for r in await cur.fetchall()
        ]
        return {"source": "sqlite_offline", "items": items}

    async def add_item(self, item_name: str) -> Dict[str, Any]:
        await self.initialize()
        clean = (item_name or "").strip()[:160]
        if not clean:
            raise ValueError("Название покупки не может быть пустым")
        aisle = classify_aisle(clean)
        sh = self._ha_client()
        if sh is not None:
            try:
                await sh.add_todo_item(self.entity_id, clean)
                return {"source": "home_assistant", "item": clean, "aisle": aisle, "completed": False}
            except Exception as exc:
                logger.info("HA add_todo_item fallback to SQLite: %s", exc)

        assert self._manager is not None
        iid = str(uuid.uuid4())[:12]
        async with self._manager.write_transaction() as tx:
            await tx.execute(
                "INSERT INTO lifekit_shopping (id, ha_uid, item, aisle, completed, updated_at) VALUES (?, NULL, ?, ?, 0, ?)",
                (iid, clean, aisle, self._now_fn().isoformat()),
            )
        return {"source": "sqlite_offline", "id": iid, "item": clean, "aisle": aisle, "completed": False}

    async def toggle_item(self, item_id: str, *, completed: bool = True) -> bool:
        await self.initialize()
        sh = self._ha_client()
        if sh is not None:
            try:
                await sh.update_todo_item(self.entity_id, item_id, status="completed" if completed else "needs_action")
                return True
            except Exception as exc:
                logger.info("HA update_todo_item fallback to SQLite: %s", exc)

        assert self._manager is not None
        async with self._manager.write_transaction() as tx:
            cur = await tx.execute(
                "UPDATE lifekit_shopping SET completed = ?, updated_at = ? WHERE id = ? OR item = ?",
                (1 if completed else 0, self._now_fn().isoformat(), item_id, item_id),
            )
            return (cur.rowcount or 0) > 0

    async def clear_completed(self) -> int:
        await self.initialize()
        sh = self._ha_client()
        if sh is not None and hasattr(sh, "remove_completed_todo_items"):
            try:
                await sh.remove_completed_todo_items(self.entity_id)
                return 1
            except Exception:
                pass
        assert self._manager is not None
        async with self._manager.write_transaction() as tx:
            cur = await tx.execute("DELETE FROM lifekit_shopping WHERE completed = 1")
            return int(cur.rowcount or 0)
