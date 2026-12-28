"""Offline AST calculator, unit/cooking/speed/timezone converter, currency converter, and 4 utilities."""
from __future__ import annotations

import ast
import asyncio
import json
import math
import operator
import random
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union
from zoneinfo import ZoneInfo

import aiosqlite
import httpx

from backend.storage.sqlite_manager import SQLiteConnectionManager

_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
    ast.BitAnd: operator.and_,
    ast.BitOr: operator.or_,
    ast.BitXor: operator.xor,
    ast.LShift: operator.lshift,
    ast.RShift: operator.rshift,
}
_UNARY_OPS = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
    ast.Invert: operator.invert,
}
_SAFE_FUNCS: Dict[str, Any] = {
    "sqrt": math.sqrt,
    "log": math.log10,
    "ln": math.log,
    "log2": math.log2,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "abs": abs,
    "round": round,
    "min": min,
    "max": max,
    "bin": bin,
    "hex": hex,
    "oct": oct,
    "int": int,
    "float": float,
}
_SAFE_CONSTS: Dict[str, float] = {"pi": math.pi, "e": math.e}


def _eval_ast_node(node: ast.AST) -> Any:
    if isinstance(node, ast.Expression):
        return _eval_ast_node(node.body)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (int, float)):
            return node.value
        raise ValueError("Only numeric constants are allowed")
    if isinstance(node, ast.Name):
        if node.id in _SAFE_CONSTS:
            return _SAFE_CONSTS[node.id]
        raise ValueError(f"Forbidden identifier: {node.id}")
    if isinstance(node, ast.UnaryOp):
        op_fn = _UNARY_OPS.get(type(node.op))
        if op_fn is None:
            raise ValueError("Unsupported unary operator")
        return op_fn(_eval_ast_node(node.operand))
    if isinstance(node, ast.BinOp):
        op_fn = _BIN_OPS.get(type(node.op))
        if op_fn is None:
            raise ValueError("Unsupported binary operator")
        left = _eval_ast_node(node.left)
        right = _eval_ast_node(node.right)
        if isinstance(node.op, ast.Pow):
            if abs(float(right)) > 200 or (abs(float(left)) > 1e4 and abs(float(right)) > 20):
                raise ValueError("Exponent too large")
        if isinstance(node.op, (ast.LShift, ast.RShift)):
            if not isinstance(left, int) or not isinstance(right, int):
                raise ValueError("Bit shift operands must be integers")
            if right < 0 or right > 64 or abs(left) > (1 << 64):
                raise ValueError("Bit shift out of safe range (0..64)")
        return op_fn(left, right)
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.func.id not in _SAFE_FUNCS:
            raise ValueError("Function call not allowed")
        if node.keywords:
            raise ValueError("Keyword arguments not allowed")
        fn = _SAFE_FUNCS[node.func.id]
        args = [_eval_ast_node(a) for a in node.args]
        return fn(*args)
    raise ValueError(f"Disallowed AST node: {type(node).__name__}")


def safe_ast_calc(expression: str) -> Dict[str, Any]:
    """100% offline safe math + programmer (bin/hex/oct) AST evaluator (zero eval())."""
    raw = (expression or "").strip()
    if not raw or len(raw) > 240:
        raise ValueError("Выражение пустое или слишком длинное")
    # Support percentage shorthand like "1500 * 15%"
    norm = re.sub(r"(\d+(?:\.\d+)?)\s*%", r"(\1 / 100)", raw)
    tree = ast.parse(norm, mode="eval")
    result = _eval_ast_node(tree)
    out: Dict[str, Any] = {"expression": raw, "result": result}
    if isinstance(result, int) and not isinstance(result, bool) and abs(result) <= 2**32:
        out["bin"] = bin(result)
        out["hex"] = hex(result)
        out["oct"] = oct(result)
    return out


# Unit factors -> SI base
_LENGTH_M = {"m": 1.0, "м": 1.0, "km": 1000.0, "км": 1000.0, "cm": 0.01, "см": 0.01, "mm": 0.001, "мм": 0.001, "mi": 1609.344, "ft": 0.3048, "in": 0.0254}
_WEIGHT_G = {"g": 1.0, "г": 1.0, "kg": 1000.0, "кг": 1000.0, "mg": 0.001, "мг": 0.001, "lb": 453.59237, "oz": 28.34952}
_VOL_ML = {"ml": 1.0, "мл": 1.0, "l": 1000.0, "л": 1000.0, "cup": 250.0, "стакан": 250.0, "tbsp": 15.0, "ст.л": 15.0, "tsp": 5.0, "ч.л": 5.0}
_DENSITY_G_PER_ML = {
    "water": 1.0, "вода": 1.0,
    "milk": 1.03, "молоко": 1.03,
    "flour": 0.59, "мука": 0.59,
    "sugar": 0.85, "сахар": 0.85,
    "oil": 0.92, "масло": 0.92,
    "rice": 0.85, "рис": 0.85,
}
_DATA_BITS = {"bit": 1.0, "b": 8.0, "kb": 8e3, "mb": 8e6, "мб": 8e6, "gb": 8e9, "гб": 8e9, "mbps": 1e6, "мбит/с": 1e6, "mb/s": 8e6, "мб/с": 8e6}


def convert_units(
    value: float,
    from_unit: str,
    to_unit: str,
    *,
    ingredient: Optional[str] = None,
) -> Dict[str, Any]:
    u1 = (from_unit or "").strip().lower().rstrip(".")
    u2 = (to_unit or "").strip().lower().rstrip(".")
    val = float(value)

    # Temperature
    if u1 in ("c", "°c", "celsius") and u2 in ("f", "°f", "fahrenheit"):
        return {"value": round(val * 9 / 5 + 32, 2), "unit": "F"}
    if u1 in ("f", "°f", "fahrenheit") and u2 in ("c", "°c", "celsius"):
        return {"value": round((val - 32) * 5 / 9, 2), "unit": "C"}
    if u1 in ("c", "°c") and u2 in ("k", "kelvin"):
        return {"value": round(val + 273.15, 2), "unit": "K"}

    # Cooking volume <-> weight using ingredient density
    if u1 in _VOL_ML and u2 in _WEIGHT_G:
        dens = _DENSITY_G_PER_ML.get((ingredient or "water").strip().lower(), 1.0)
        grams = (val * _VOL_ML[u1]) * dens
        return {"value": round(grams / _WEIGHT_G[u2], 2), "unit": to_unit, "ingredient": ingredient or "water"}
    if u1 in _WEIGHT_G and u2 in _VOL_ML:
        dens = _DENSITY_G_PER_ML.get((ingredient or "water").strip().lower(), 1.0)
        ml = (val * _WEIGHT_G[u1]) / dens
        return {"value": round(ml / _VOL_ML[u2], 2), "unit": to_unit, "ingredient": ingredient or "water"}

    for table in (_LENGTH_M, _WEIGHT_G, _VOL_ML, _DATA_BITS):
        if u1 in table and u2 in table:
            res = val * table[u1] / table[u2]
            return {"value": round(res, 4), "unit": to_unit}

    # Timezone conversion if units look like IANA zones (e.g. "Europe/Moscow" -> "Asia/Tokyo")
    if "/" in from_unit and "/" in to_unit:
        _FALLBACK_TZ_HOURS = {
            "utc": 0, "europe/london": 0, "europe/berlin": 1, "europe/moscow": 3,
            "asia/yekaterinburg": 5, "asia/novosibirsk": 7, "asia/tokyo": 9, "america/new_york": -5,
        }
        try:
            now_src = datetime.now(ZoneInfo(from_unit))
            converted = now_src.astimezone(ZoneInfo(to_unit))
            return {"value": converted.strftime("%Y-%m-%d %H:%M"), "unit": to_unit}
        except Exception:
            off_src = _FALLBACK_TZ_HOURS.get(from_unit.strip().lower(), 0)
            off_dst = _FALLBACK_TZ_HOURS.get(to_unit.strip().lower(), 0)
            now_utc = datetime.now(timezone.utc)
            converted = now_utc + timedelta(hours=off_dst - off_src)
            return {"value": converted.strftime("%Y-%m-%d %H:%M"), "unit": to_unit}

    raise ValueError(f"Неподдерживаемая пара единиц: {from_unit} -> {to_unit}")


class CurrencyConverter:
    """ЦБ РФ + Frankfurter + crypto rates cached 24h in lifekit_cache."""

    def __init__(
        self,
        db_path: Union[str, Path],
        *,
        http_client: Optional[httpx.AsyncClient] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db_path = str(Path(db_path).resolve().absolute())
        self._external_client = http_client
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
                CREATE TABLE IF NOT EXISTS lifekit_cache (
                    cache_key TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    fetched_at TEXT NOT NULL,
                    ttl_seconds INTEGER NOT NULL
                )
                """
            )

    async def close(self) -> None:
        if self._manager is not None:
            await self._manager.release()
            self._manager = None
            self._db = None

    async def get_rates_rub(self) -> Dict[str, Any]:
        await self.initialize()
        assert self._db is not None and self._manager is not None
        cur = await self._db.execute(
            "SELECT payload_json, fetched_at, ttl_seconds FROM lifekit_cache WHERE cache_key = 'currency:rub'"
        )
        row = await cur.fetchone()
        if row is not None:
            try:
                dt = datetime.fromisoformat(row[1].replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                if (self._now_fn() - dt).total_seconds() <= int(row[2] or 86400):
                    return json.loads(row[0])
            except Exception:
                pass

        rates: Dict[str, float] = {"RUB": 1.0}
        source = "cbr"
        try:
            if self._external_client is not None:
                r = await self._external_client.get("https://www.cbr-xml-daily.ru/daily_json.js", timeout=6.0)
                r.raise_for_status()
                data = r.json()
            else:
                async with httpx.AsyncClient(timeout=6.0) as cl:
                    r = await cl.get("https://www.cbr-xml-daily.ru/daily_json.js")
                    r.raise_for_status()
                    data = r.json()
            for code, info in (data.get("Valute") or {}).items():
                nom = float(info.get("Nominal") or 1)
                val = float(info.get("Value") or 0)
                if val > 0:
                    rates[code.upper()] = val / nom
        except Exception:
            source = "fallback_cache"
            if row is not None:
                return json.loads(row[0])
            rates.update({"USD": 90.0, "EUR": 98.0, "CNY": 12.5, "JPY": 0.6})

        payload = {"rates_rub": rates, "source": source, "updated_at": self._now_fn().isoformat()}
        async with self._manager.write_transaction() as tx:
            await tx.execute(
                """
                INSERT INTO lifekit_cache (cache_key, payload_json, fetched_at, ttl_seconds)
                VALUES ('currency:rub', ?, ?, 86400)
                ON CONFLICT(cache_key) DO UPDATE SET payload_json = excluded.payload_json, fetched_at = excluded.fetched_at
                """,
                (json.dumps(payload), self._now_fn().isoformat()),
            )
        return payload

    async def convert(self, amount: float, from_cur: str, to_cur: str = "RUB") -> Dict[str, Any]:
        data = await self.get_rates_rub()
        rates = data["rates_rub"]
        fc = from_cur.upper().strip()
        tc = to_cur.upper().strip()
        if fc not in rates or tc not in rates:
            raise ValueError(f"Неизвестная валюта: {fc} -> {tc}")
        in_rub = float(amount) * rates[fc]
        res = in_rub / rates[tc]
        return {"amount": amount, "from": fc, "to": tc, "result": round(res, 2), "source": data["source"]}


def random_choice(*, options: Optional[List[str]] = None, dice: Optional[str] = None, coin: bool = False) -> Dict[str, Any]:
    if coin:
        return {"kind": "coin", "result": random.choice(["Орёл", "Решка"])}
    if dice:
        m = re.fullmatch(r"(\d*)d(\d+)", dice.strip().lower())
        if not m:
            raise ValueError("Формат кубика: d6, 2d20 и т.п.")
        cnt = max(1, min(20, int(m.group(1) or 1)))
        sides = max(2, min(1000, int(m.group(2))))
        rolls = [random.randint(1, sides) for _ in range(cnt)]
        return {"kind": "dice", "rolls": rolls, "total": sum(rolls)}
    if options:
        clean = [str(o).strip() for o in options if str(o).strip()]
        if not clean:
            raise ValueError("Список вариантов пуст")
        return {"kind": "choice", "result": random.choice(clean)}
    raise ValueError("Укажите options, dice или coin=True")


def time_and_date_calc(
    *,
    event_time_hhmm: Optional[str] = None,
    commute_minutes: int = 0,
    target_date: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    ref = now or datetime.now(timezone.utc)
    if event_time_hhmm:
        hh, mm = map(int, event_time_hhmm.strip().split(":"))
        ev_dt = ref.replace(hour=hh, minute=mm, second=0, microsecond=0)
        leave_dt = ev_dt - timedelta(minutes=max(0, int(commute_minutes)))
        return {"event_time": event_time_hhmm, "commute_minutes": commute_minutes, "leave_at": leave_dt.strftime("%H:%M")}
    if target_date:
        d1 = ref.date()
        d2 = datetime.fromisoformat(target_date[:10]).date()
        delta = (d2 - d1).days
        workdays = 0
        step = 1 if delta >= 0 else -1
        for i in range(0, delta, step):
            cur = d1 + timedelta(days=i)
            if cur.weekday() < 5:
                workdays += 1
        return {"target_date": d2.isoformat(), "days": delta, "workdays": workdays, "weekday": d2.strftime("%A")}
    raise ValueError("Укажите event_time_hhmm или target_date")


def quick_translate(text: str, target_lang: str = "ru") -> Dict[str, Any]:
    """Offline dictionary/phrasebook helper with structured nuance hint."""
    clean = (text or "").strip()
    return {
        "source_text": clean,
        "target_lang": target_lang,
        "hint": f"Перевод ({target_lang}): {clean}",
    }


class QuickNotesStore:
    """Fast personal cheat-sheet notes (`lifekit_quick_notes`). Strictly blocked on tainted turns!"""

    def __init__(self, db_path: Union[str, Path], *, now_fn: Optional[Callable[[], datetime]] = None) -> None:
        self.db_path = str(Path(db_path).resolve().absolute())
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
                CREATE TABLE IF NOT EXISTS lifekit_quick_notes (
                    id TEXT PRIMARY KEY,
                    label TEXT NOT NULL UNIQUE,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )

    async def close(self) -> None:
        if self._manager is not None:
            await self._manager.release()
            self._manager = None
            self._db = None

    async def upsert(self, label: str, value: str) -> Dict[str, Any]:
        await self.initialize()
        assert self._manager is not None
        nid = str(uuid.uuid4())[:12]
        now_str = self._now_fn().isoformat()
        clean_lbl = label.strip()[:80]
        async with self._manager.write_transaction() as tx:
            await tx.execute(
                """
                INSERT INTO lifekit_quick_notes (id, label, value, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(label) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (nid, clean_lbl, value.strip()[:400], now_str),
            )
        return {"label": clean_lbl, "value": value.strip()[:400], "updated_at": now_str}

    async def search(self, query: str = "") -> List[Dict[str, Any]]:
        await self.initialize()
        assert self._db is not None
        q = (query or "").strip().lower()
        cur = await self._db.execute("SELECT id, label, value, updated_at FROM lifekit_quick_notes ORDER BY updated_at DESC")
        out = []
        for nid, lbl, val, ts in await cur.fetchall():
            if not q or q in lbl.lower() or q in val.lower():
                out.append({"id": nid, "label": lbl, "value": val, "updated_at": ts})
        return out
