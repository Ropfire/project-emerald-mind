"""Persistent SQLite gift history store with MAS save migration and offline delta sync."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union
import uuid

import aiofiles
import aiosqlite

from backend.memory.models import Fact
from backend.storage.sqlite_manager import SQLiteConnectionManager

logger = logging.getLogger("monika.gifts")

_MAS_LABEL_TO_KEY = {
    "mas_reaction_coffee": "coffee",
    "mas_reaction_gift_coffee": "coffee",
    "mas_reaction_hotchocolate": "hotchocolate",
    "mas_reaction_gift_hotchocolate": "hotchocolate",
    "mas_reaction_fudge": "fudge",
    "mas_reaction_roses": "roses",
    "mas_reaction_gift_roses": "roses",
    "mas_reaction_chocolates": "chocolates",
    "mas_reaction_gift_chocolates": "chocolates",
    "mas_reaction_christmascookies": "christmascookies",
    "mas_reaction_candycane": "candycane",
    "mas_reaction_promisering": "promisering",
    "mas_reaction_cupcake": "cupcake",
    "mas_reaction_noudeck": "noudeck",
    "mas_reaction_gift_noudeck": "noudeck",
    "mas_reaction_ribbon": "ribbon",
    "mas_reaction_quetzalplushie": "quetzalplushie",
    "mas_reaction_quetzal_plush": "quetzalplushie",
    "mas_reaction_thermometer": "thermometer",
    "mas_reaction_gift_thermos_mug": "justmonikathermos",
}

_RU_ALIAS_TO_KEY = {
    "кофе": "coffee",
    "горячий шоколад": "hotchocolate",
    "помадка": "fudge",
    "розы": "roses",
    "шоколадные конфеты": "chocolates",
    "кекс": "cupcake",
    "рождественское печенье": "christmascookies",
    "леденцовые палочки": "candycane",
    "кольцо обещания": "promisering",
    "плюшевый квезаль": "quetzalplushie",
    "плюшевый кетцаль": "quetzalplushie",
    "термокружка": "justmonikathermos",
}

_MILESTONE_COUNTS = frozenset({5, 10, 15, 20, 25, 50, 100})


def normalize_gift_key(raw_key: Optional[str], label: Optional[str] = None) -> str:
    """Normalizes gift identifiers across RU/EN display names and MAS reaction labels."""
    lbl = str(label or "").strip().lower()
    if lbl in _MAS_LABEL_TO_KEY:
        return _MAS_LABEL_TO_KEY[lbl]
    key = str(raw_key or "").strip().lower()
    if key.endswith(".gift"):
        key = key[:-5]
    if key in _MAS_LABEL_TO_KEY:
        return _MAS_LABEL_TO_KEY[key]
    if key in _RU_ALIAS_TO_KEY:
        return _RU_ALIAS_TO_KEY[key]
    if key.startswith("mas_reaction_gift_"):
        key = key[len("mas_reaction_gift_") :]
    elif key.startswith("mas_reaction_"):
        key = key[len("mas_reaction_") :]
    if key in _RU_ALIAS_TO_KEY:
        return _RU_ALIAS_TO_KEY[key]
    return key.strip() or (lbl or "gift")


def _parse_iso_dt(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


class GiftHistoryStore:
    """Stores every MAS gift event, counters, intervals, top traditions, and offline delta sync."""

    def __init__(
        self,
        db_path: Union[str, Path],
        *,
        diary_dir: Optional[Union[str, Path]] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db_path = str(Path(db_path).resolve().absolute())
        self.diary_dir = Path(diary_dir).resolve().absolute() if diary_dir else None
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._db: Optional[aiosqlite.Connection] = None
        self._manager: Optional[SQLiteConnectionManager] = None
        self._init_lock = asyncio.Lock()
        self._consumables_stock: Dict[str, Any] = {}

    async def initialize(self) -> None:
        async with self._init_lock:
            if self._db is not None:
                return
            mgr = SQLiteConnectionManager.for_path(self.db_path)
            conn = await mgr.acquire()
            self._manager = mgr
            self._db = conn
            try:
                async with mgr.write_transaction():
                    await conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS gift_history (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            event_key TEXT UNIQUE,
                            gift_key TEXT NOT NULL,
                            display_name TEXT NOT NULL,
                            kind TEXT NOT NULL,
                            sprite_id TEXT DEFAULT '',
                            category_group TEXT DEFAULT '',
                            status TEXT NOT NULL DEFAULT 'accepted',
                            quantity INTEGER NOT NULL DEFAULT 1,
                            affection_delta REAL NOT NULL DEFAULT 0.0,
                            occasion TEXT DEFAULT '',
                            time_of_day TEXT DEFAULT '',
                            given_at TEXT NOT NULL,
                            source TEXT NOT NULL DEFAULT 'mas_gift',
                            is_first_ever INTEGER NOT NULL DEFAULT 0
                        )
                        """
                    )
                    await conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_gift_history_key_date ON gift_history(gift_key, given_at DESC)"
                    )
                    await conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS gift_sync_state (
                            sync_key TEXT PRIMARY KEY,
                            synced_count INTEGER NOT NULL DEFAULT 0,
                            updated_at TEXT NOT NULL
                        )
                        """
                    )
            except BaseException:
                self._db = None
                self._manager = None
                await mgr.release()
                raise

    async def close(self) -> None:
        mgr = self._manager
        self._manager = None
        self._db = None
        if mgr is not None:
            await mgr.release()

    async def _ensure_db(self) -> aiosqlite.Connection:
        if self._db is None:
            await self.initialize()
        assert self._db is not None
        return self._db

    def update_consumables_stock(self, stock: Optional[Dict[str, Any]]) -> None:
        if isinstance(stock, dict):
            self._consumables_stock = dict(stock)

    def get_consumables_stock(self) -> Dict[str, Any]:
        return dict(self._consumables_stock)

    async def _top_tradition_keys(self, conn: aiosqlite.Connection, top_n: int = 3) -> List[str]:
        async with conn.execute(
            """
            SELECT gift_key, COALESCE(SUM(quantity), 0) AS total_qty
            FROM gift_history
            WHERE status IN ('accepted', 'repeat_wardrobe')
            GROUP BY gift_key
            ORDER BY total_qty DESC, gift_key ASC
            LIMIT ?
            """,
            (top_n,),
        ) as cur:
            rows = await cur.fetchall()
        return [str(r["gift_key"]) for r in rows if int(r["total_qty"] or 0) >= 2]

    async def get_item_stats(
        self,
        gift_key: str,
        *,
        category_group: str = "",
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        conn = await self._ensure_db()
        norm_key = normalize_gift_key(gift_key)
        ref_now = now or self._now_fn()
        today_prefix = ref_now.strftime("%Y-%m-%d")

        async with conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN status IN ('accepted', 'repeat_wardrobe') THEN quantity ELSE 0 END), 0) AS total_accepted,
                COALESCE(SUM(CASE WHEN status IN ('accepted', 'repeat_wardrobe') AND substr(given_at, 1, 10) = ? THEN quantity ELSE 0 END), 0) AS today_count,
                COALESCE(SUM(CASE WHEN status LIKE 'declined%' AND substr(given_at, 1, 10) = ? THEN quantity ELSE 0 END), 0) AS refused_today,
                MAX(CASE WHEN status IN ('accepted', 'repeat_wardrobe') THEN given_at ELSE NULL END) AS last_given_at
            FROM gift_history
            WHERE gift_key = ?
            """,
            (today_prefix, today_prefix, norm_key),
        ) as cur:
            row = await cur.fetchone()

        total_accepted = int((row["total_accepted"] if row else 0) or 0)
        today_count = int((row["today_count"] if row else 0) or 0)
        refused_today = int((row["refused_today"] if row else 0) or 0)
        last_given_at = row["last_given_at"] if row else None

        days_since_last: Optional[int] = None
        last_dt = _parse_iso_dt(last_given_at)
        if last_dt is not None:
            days_since_last = max(0, (ref_now.date() - last_dt.date()).days)

        top_keys = await self._top_tradition_keys(conn, top_n=3)
        is_top_tradition = norm_key in top_keys

        cat_unique = 0
        if category_group:
            async with conn.execute(
                """
                SELECT COUNT(DISTINCT gift_key) AS cnt
                FROM gift_history
                WHERE category_group = ? AND status IN ('accepted', 'repeat_wardrobe')
                """,
                (category_group,),
            ) as cur_cat:
                crow = await cur_cat.fetchone()
                cat_unique = int((crow["cnt"] if crow else 0) or 0)

        async with conn.execute("SELECT COUNT(*) AS cnt FROM gift_history") as cur_any:
            any_row = await cur_any.fetchone()
            is_first_ever_any = int((any_row["cnt"] if any_row else 0) or 0) == 0

        return {
            "gift_key": norm_key,
            "total_accepted": total_accepted,
            "today_count": today_count,
            "refused_today": refused_today,
            "last_given_at": last_given_at,
            "days_since_last": days_since_last,
            "is_top_tradition": is_top_tradition,
            "category_unique_count": cat_unique,
            "is_first_ever_any": is_first_ever_any,
        }

    async def record_gift_batch(
        self,
        gifts: List[Dict[str, Any]],
        *,
        occasion: str = "",
        time_of_day: str = "",
        now: Optional[datetime] = None,
        source: str = "mas_gift",
        memory_store: Optional[Any] = None,
        player_name: str = "Игрок",
        diary_dir: Optional[Union[str, Path]] = None,
    ) -> Dict[str, Any]:
        if not gifts:
            return {"recorded_count": 0, "should_log_diary": False, "items": []}

        conn = await self._ensure_db()
        assert self._manager is not None
        ref_now = now or self._now_fn()
        now_iso = ref_now.isoformat(timespec="seconds")

        # Group identical items within the same batch (e.g. 5x coffee.gift -> quantity=5)
        grouped: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        for g in gifts:
            if not isinstance(g, dict):
                continue
            sid = str(g.get("sprite_id") or "").strip().lower()
            raw_for_key = sid if (sid and str(g.get("kind") or "").lower() in ("clothes", "hair", "acs", "wardrobe")) else (g.get("id") or g.get("gift_name"))
            gkey = normalize_gift_key(raw_for_key, g.get("label"))
            status = str(g.get("status") or "accepted").strip() or "accepted"
            kind = str(g.get("kind") or "gift").strip().lower()
            qty = max(1, int(g.get("quantity") or 1))
            bucket_key = (gkey, status, kind)
            if bucket_key not in grouped:
                grouped[bucket_key] = {
                    "gift_key": gkey,
                    "display_name": str(g.get("display_name") or g.get("gift_name") or gkey).strip(),
                    "kind": kind,
                    "sprite_id": str(g.get("sprite_id") or "").strip(),
                    "category_group": str(g.get("category_group") or "").strip(),
                    "status": status,
                    "quantity": qty,
                    "affection_delta": float(g.get("affection_delta") or 0.0),
                    "event_key": g.get("event_key"),
                }
            else:
                grouped[bucket_key]["quantity"] += qty
                grouped[bucket_key]["affection_delta"] += float(g.get("affection_delta") or 0.0)

        results: List[Dict[str, Any]] = []
        diary_notes: List[str] = []

        async with conn.execute("SELECT COUNT(*) AS cnt FROM gift_history") as cur_any:
            first_ever_any = int(((await cur_any.fetchone())["cnt"]) or 0) == 0

        for item in grouped.values():
            pre_stats = await self.get_item_stats(
                item["gift_key"], category_group=item["category_group"], now=ref_now
            )
            is_accepted = item["status"] in ("accepted", "repeat_wardrobe")
            is_new_item = is_accepted and pre_stats["total_accepted"] == 0
            new_total = pre_stats["total_accepted"] + (item["quantity"] if is_accepted else 0)
            is_first_ever_flag = 1 if (first_ever_any and is_accepted) else 0
            if is_first_ever_flag:
                first_ever_any = False

            ev_key = item.get("event_key") or f"{source}:{item['gift_key']}:{uuid.uuid4().hex[:10]}"
            async with self._manager.write_transaction():
                await conn.execute(
                    """
                    INSERT OR IGNORE INTO gift_history (
                        event_key, gift_key, display_name, kind, sprite_id, category_group,
                        status, quantity, affection_delta, occasion, time_of_day, given_at, source, is_first_ever
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ev_key,
                        item["gift_key"],
                        item["display_name"],
                        item["kind"],
                        item["sprite_id"],
                        item["category_group"],
                        item["status"],
                        item["quantity"],
                        item["affection_delta"],
                        occasion,
                        time_of_day,
                        now_iso,
                        source,
                        is_first_ever_flag,
                    ),
                )

            # Upsert 1 concise summary fact in FTS5 instead of spam duplicates
            if memory_store is not None and is_accepted:
                try:
                    summary_txt = (
                        f"{player_name} подарил Монике «{item['display_name']}» "
                        f"(всего раз: {new_total}, последний раз: {ref_now.strftime('%d.%m.%Y')})"
                    )
                    existing = await memory_store.recall_facts(item["display_name"], limit=5, category="gift")
                    old_id = None
                    for ex in existing or []:
                        ex_fact = getattr(ex, "fact", ex)
                        ex_content = str(getattr(ex_fact, "content", "") or "")
                        ex_tags = [str(t).lower() for t in (getattr(ex_fact, "tags", None) or [])]
                        if (
                            item["gift_key"] in ex_tags
                            or item["display_name"].lower() in ex_content.lower()
                            or item["gift_key"] in ex_content.lower()
                        ):
                            old_id = getattr(ex_fact, "id", None)
                            break
                    new_fact = Fact(
                        content=summary_txt,
                        category="gift",
                        importance=0.85 if is_new_item else 0.72,
                        tags=["gift", item["gift_key"], item["kind"]],
                    )
                    if old_id and hasattr(memory_store, "supersede_fact"):
                        try:
                            await memory_store.supersede_fact(old_id, new_fact)
                        except Exception:
                            await memory_store.remember_fact(new_fact)
                    else:
                        await memory_store.remember_fact(new_fact)
                except Exception as exc:
                    logger.warning("Failed to update gift summary fact: %s", exc)

            crossed_milestone = any(
                pre_stats["total_accepted"] < m <= new_total for m in _MILESTONE_COUNTS
            )
            if is_accepted and (is_new_item or bool(occasion) or crossed_milestone):
                qty_note = f" ×{item['quantity']}" if item["quantity"] > 1 else ""
                occ_note = f" (повод: {occasion})" if occasion else ""
                diary_notes.append(f"«{item['display_name']}»{qty_note} — всего {new_total} раз{occ_note}")

            results.append(
                {
                    **item,
                    "total_accepted": new_total,
                    "is_new_item": is_new_item,
                    "is_milestone": crossed_milestone,
                }
            )

        target_diary = Path(diary_dir) if diary_dir else self.diary_dir
        if diary_notes and target_diary is not None:
            try:
                await self._append_gift_diary(target_diary, diary_notes, ref_now)
            except Exception as exc:
                logger.warning("Failed to append gift diary note: %s", exc)

        return {
            "recorded_count": len(results),
            "should_log_diary": bool(diary_notes),
            "diary_notes": diary_notes,
            "items": results,
        }

    async def _append_gift_diary(self, diary_dir: Path, notes: List[str], now: datetime) -> None:
        diary_dir.mkdir(parents=True, exist_ok=True)
        date_str = now.strftime("%Y-%m-%d")
        time_str = now.strftime("%H:%M")
        path = diary_dir / f"{date_str}.md"
        entry = f"### 🎁 Подарок [{time_str}]\n" + "\n".join(f"- {n}" for n in notes) + "\n"
        if not path.exists() or path.stat().st_size == 0:
            async with aiofiles.open(path, "w", encoding="utf-8") as fh:
                await fh.write(f"# 📖 Дневник Моники — {date_str}\n\n{entry}")
        else:
            async with aiofiles.open(path, "r", encoding="utf-8") as fh:
                existing = await fh.read()
            sep = "\n\n" if existing and not existing.endswith("\n\n") else ("\n" if existing.endswith("\n") and not existing.endswith("\n\n") else "")
            async with aiofiles.open(path, "a", encoding="utf-8") as fh:
                await fh.write(f"{sep}{entry}")

    async def sync_mas_historic_delta(
        self,
        historic_by_date: Optional[Dict[str, Dict[str, int]]],
        *,
        gifted_sprites: Optional[List[Dict[str, Any]]] = None,
        consumables_stock: Optional[Dict[str, Any]] = None,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        Idempotently imports MAS `persistent._mas_filereacts_historic` ({YYYY-MM-DD: {label: count}})
        and offline gift deltas without creating duplicate records.
        """
        conn = await self._ensure_db()
        assert self._manager is not None
        ref_now = now or self._now_fn()
        now_iso = ref_now.isoformat(timespec="seconds")

        if consumables_stock:
            self.update_consumables_stock(consumables_stock)

        imported_events = 0
        imported_qty = 0

        for date_str, label_map in sorted((historic_by_date or {}).items()):
            if not isinstance(label_map, dict):
                continue
            for raw_label, raw_count in sorted(label_map.items()):
                try:
                    total_count = int(raw_count or 0)
                except (ValueError, TypeError):
                    continue
                if total_count <= 0:
                    continue
                gkey = normalize_gift_key(raw_label, raw_label)
                sync_key = f"historic:{date_str}:{gkey}"

                async with conn.execute(
                    "SELECT synced_count FROM gift_sync_state WHERE sync_key = ?",
                    (sync_key,),
                ) as cur:
                    row = await cur.fetchone()
                prev_synced = int(row["synced_count"]) if row else 0
                delta = total_count - prev_synced
                if delta <= 0:
                    continue

                ev_key = f"mas_sync:{date_str}:{gkey}:{prev_synced}->{total_count}"
                given_at = f"{date_str}T12:00:00+00:00" if len(str(date_str)) == 10 else now_iso
                async with self._manager.write_transaction():
                    await conn.execute(
                        """
                        INSERT OR IGNORE INTO gift_history (
                            event_key, gift_key, display_name, kind, sprite_id, category_group,
                            status, quantity, affection_delta, occasion, time_of_day, given_at, source, is_first_ever
                        ) VALUES (?, ?, ?, ?, '', '', 'accepted', ?, 0.0, '', '', ?, 'mas_offline_sync', 0)
                        """,
                        (ev_key, gkey, gkey, "consumable" if gkey in ("coffee", "hotchocolate", "fudge", "christmascookies", "candycane") else "gift", delta, given_at),
                    )
                    await conn.execute(
                        """
                        INSERT INTO gift_sync_state (sync_key, synced_count, updated_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(sync_key) DO UPDATE SET synced_count = excluded.synced_count, updated_at = excluded.updated_at
                        """,
                        (sync_key, total_count, now_iso),
                    )
                imported_events += 1
                imported_qty += delta

        for sp in gifted_sprites or []:
            if not isinstance(sp, dict):
                continue
            sid = str(sp.get("sprite_id") or sp.get("id") or "").strip().lower()
            if not sid:
                continue
            sync_key = f"sprite:{sid}"
            async with conn.execute(
                "SELECT synced_count FROM gift_sync_state WHERE sync_key = ?",
                (sync_key,),
            ) as cur:
                row = await cur.fetchone()
            if row and int(row["synced_count"] or 0) >= 1:
                continue
            ev_key = f"mas_sprite_sync:{sid}"
            async with self._manager.write_transaction():
                await conn.execute(
                    """
                    INSERT OR IGNORE INTO gift_history (
                        event_key, gift_key, display_name, kind, sprite_id, category_group,
                        status, quantity, affection_delta, occasion, time_of_day, given_at, source, is_first_ever
                    ) VALUES (?, ?, ?, ?, ?, '', 'accepted', 1, 0.0, '', '', ?, 'mas_migration', 0)
                    """,
                    (
                        ev_key,
                        sid,
                        str(sp.get("display_name") or sid),
                        str(sp.get("kind") or "wardrobe"),
                        sid,
                        now_iso,
                    ),
                )
                await conn.execute(
                    """
                    INSERT INTO gift_sync_state (sync_key, synced_count, updated_at)
                    VALUES (?, 1, ?)
                    ON CONFLICT(sync_key) DO UPDATE SET synced_count = 1, updated_at = excluded.updated_at
                    """,
                    (sync_key, now_iso),
                )
            imported_events += 1
            imported_qty += 1

        return {"status": "ok", "imported_events": imported_events, "imported_quantity": imported_qty}

    async def get_shelf_summary(self, *, query: Optional[str] = None, limit: int = 50) -> Dict[str, Any]:
        conn = await self._ensure_db()
        safe_limit = max(1, min(100, int(limit)))
        q_low = query.strip().lower() if (query and query.strip()) else ""
        fetch_limit = 500 if q_low else safe_limit

        async with conn.execute(
            """
            SELECT
                gift_key,
                MAX(display_name) AS display_name,
                MAX(kind) AS kind,
                MAX(occasion) AS occasion,
                COALESCE(SUM(quantity), 0) AS total_count,
                MAX(given_at) AS last_given_at,
                MIN(given_at) AS first_given_at
            FROM gift_history
            WHERE status IN ('accepted', 'repeat_wardrobe')
            GROUP BY gift_key
            ORDER BY total_count DESC, last_given_at DESC
            LIMIT ?
            """,
            (fetch_limit,),
        ) as cur:
            raw_rows = [dict(r) for r in await cur.fetchall()]

        if q_low:
            item_rows = [
                r
                for r in raw_rows
                if q_low in str(r.get("gift_key") or "").lower()
                or q_low in str(r.get("display_name") or "").lower()
                or q_low in str(r.get("occasion") or "").lower()
            ][:safe_limit]
        else:
            item_rows = raw_rows[:safe_limit]

        async with conn.execute(
            """
            SELECT gift_key, display_name, kind, status, quantity, affection_delta, occasion, given_at, source, is_first_ever
            FROM gift_history
            ORDER BY given_at DESC, id DESC
            LIMIT 25
            """
        ) as cur_tl:
            timeline = [dict(r) for r in await cur_tl.fetchall()]

        async with conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN status IN ('accepted', 'repeat_wardrobe') THEN quantity ELSE 0 END), 0) AS total_accepted,
                COUNT(DISTINCT CASE WHEN status IN ('accepted', 'repeat_wardrobe') THEN gift_key END) AS unique_items
            FROM gift_history
            """
        ) as cur_tot:
            tot = await cur_tot.fetchone()

        return {
            "items": item_rows,
            "top_traditions": [r["gift_key"] for r in item_rows[:3] if int(r["total_count"] or 0) >= 2],
            "recent_timeline": timeline,
            "total_gifts_accepted": int((tot["total_accepted"] if tot else 0) or 0),
            "unique_items": int((tot["unique_items"] if tot else 0) or 0),
            "consumables_stock": self.get_consumables_stock(),
        }
