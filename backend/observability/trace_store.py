"""SQLite WAL-backed storage for agent execution traces and spans."""
from __future__ import annotations

import asyncio
import json
import logging
import math
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Union

import aiosqlite

from backend.observability.trace_context import sanitize_trace_payload
from backend.storage.sqlite_manager import SQLiteConnectionManager

logger = logging.getLogger("monika.observability")


def _safe_json_loads(raw: Optional[str], default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


class TraceStore:
    """
    Async SQLite store for agent execution traces (`agent_traces` table).
    Shares `memory.db` safely via WAL mode and `busy_timeout=5000`.
    """

    def __init__(
        self,
        db_path: Union[str, Path],
        *,
        retention_days: int = 7,
        max_traces: int = 500,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db_path = str(Path(db_path).resolve().absolute())
        self.retention_days = max(1, int(retention_days))
        self.max_traces = max(1, int(max_traces))
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._db: Optional[aiosqlite.Connection] = None
        self._manager: Optional[SQLiteConnectionManager] = None
        self._initialize_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._write_counter = 0

    async def initialize(self) -> None:
        async with self._initialize_lock:
            if self._db is not None:
                return
            mgr = SQLiteConnectionManager.for_path(self.db_path)
            conn = await mgr.acquire()
            self._manager = mgr
            self._write_lock = mgr.write_lock
            self._db = conn
            try:
                async with mgr.write_transaction():
                    await conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS agent_traces (
                            trace_id TEXT PRIMARY KEY,
                            parent_trace_id TEXT,
                            request_id TEXT,
                            kind TEXT NOT NULL,
                            channel TEXT NOT NULL,
                            status TEXT NOT NULL,
                            started_at TEXT NOT NULL,
                            duration_ms REAL NOT NULL DEFAULT 0.0,
                            model TEXT,
                            provider TEXT,
                            prompt_tokens INTEGER NOT NULL DEFAULT 0,
                            completion_tokens INTEGER NOT NULL DEFAULT 0,
                            total_tokens INTEGER NOT NULL DEFAULT 0,
                            user_preview TEXT,
                            response_preview TEXT,
                            tools_used_json TEXT NOT NULL DEFAULT '[]',
                            spans_json TEXT NOT NULL DEFAULT '[]',
                            context_blocks_json TEXT NOT NULL DEFAULT '[]',
                            metadata_json TEXT NOT NULL DEFAULT '{}'
                        )
                        """
                    )
                    await conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_traces_started ON agent_traces(started_at DESC)"
                    )
                    await conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_traces_kind ON agent_traces(kind, started_at DESC)"
                    )
                    await conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_traces_parent ON agent_traces(parent_trace_id)"
                    )
            except BaseException:
                self._db = None
                self._manager = None
                await mgr.release()
                raise
            await self.prune()

    async def close(self) -> None:
        mgr = self._manager
        self._manager = None
        if mgr is not None:
            self._db = None
            await mgr.release()
        elif self._db is not None:
            await self._db.close()
            self._db = None

    async def _ensure_db(self) -> aiosqlite.Connection:
        if self._db is None:
            await self.initialize()
        assert self._db is not None
        return self._db

    async def save_trace(self, trace_dict: Dict[str, Any]) -> str:
        conn = await self._ensure_db()
        if not isinstance(trace_dict, dict):
            raise ValueError("trace_dict must be a mapping")
        clean = sanitize_trace_payload(trace_dict, max_str_len=8192)
        if not isinstance(clean, dict):
            raise ValueError("trace_dict must be a mapping")

        trace_id = str(trace_dict.get("trace_id") or "")
        if not trace_id:
            raise ValueError("trace_id is required")

        tools_used = clean.get("tools_used") or []
        spans = clean.get("spans") or []
        context_blocks = clean.get("context_blocks") or []
        metadata = clean.get("metadata") or {}

        async with self._write_lock:
            await conn.execute(
                """
                INSERT OR REPLACE INTO agent_traces (
                    trace_id, parent_trace_id, request_id, kind, channel, status,
                    started_at, duration_ms, model, provider,
                    prompt_tokens, completion_tokens, total_tokens,
                    user_preview, response_preview,
                    tools_used_json, spans_json, context_blocks_json, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    trace_id,
                    clean.get("parent_trace_id"),
                    clean.get("request_id"),
                    str(clean.get("kind") or "chat"),
                    str(clean.get("channel") or "mas"),
                    str(clean.get("status") or "ok"),
                    str(clean.get("started_at") or self._now_fn().isoformat(timespec="milliseconds")),
                    float(trace_dict.get("duration_ms") or 0.0),
                    clean.get("model"),
                    clean.get("provider"),
                    int(trace_dict.get("prompt_tokens") or 0),
                    int(trace_dict.get("completion_tokens") or 0),
                    int(trace_dict.get("total_tokens") or 0),
                    str(clean.get("user_preview") or "")[:200],
                    str(clean.get("response_preview") or "")[:240],
                    json.dumps(tools_used, ensure_ascii=False),
                    json.dumps(spans, ensure_ascii=False),
                    json.dumps(context_blocks, ensure_ascii=False),
                    json.dumps(metadata, ensure_ascii=False),
                ),
            )
            await conn.commit()
            self._write_counter += 1
            should_prune = (self._write_counter % 25) == 0

        if should_prune:
            await self.prune()
        return trace_id

    async def prune(
        self,
        *,
        retention_days: Optional[int] = None,
        max_traces: Optional[int] = None,
    ) -> int:
        conn = await self._ensure_db()
        days = max(1, int(retention_days if retention_days is not None else self.retention_days))
        cap = max(1, int(max_traces if max_traces is not None else self.max_traces))
        cutoff = (self._now_fn() - timedelta(days=days)).isoformat(timespec="milliseconds")

        async with self._write_lock:
            cur1 = await conn.execute("DELETE FROM agent_traces WHERE started_at < ?", (cutoff,))
            deleted_old = cur1.rowcount or 0
            cur2 = await conn.execute(
                """
                DELETE FROM agent_traces
                WHERE trace_id NOT IN (
                    SELECT trace_id FROM agent_traces
                    ORDER BY started_at DESC
                    LIMIT ?
                )
                """,
                (cap,),
            )
            deleted_cap = cur2.rowcount or 0
            await conn.commit()
        return int(deleted_old + deleted_cap)

    async def clear_traces(self, *, keep_latest: int = 0) -> int:
        conn = await self._ensure_db()
        keep = max(0, int(keep_latest))
        async with self._write_lock:
            if keep == 0:
                cur = await conn.execute("DELETE FROM agent_traces")
            else:
                cur = await conn.execute(
                    """
                    DELETE FROM agent_traces
                    WHERE trace_id NOT IN (
                        SELECT trace_id FROM agent_traces
                        ORDER BY started_at DESC
                        LIMIT ?
                    )
                    """,
                    (keep,),
                )
            deleted = cur.rowcount or 0
            await conn.commit()
        return int(deleted)

    def _row_to_summary(self, row: aiosqlite.Row) -> Dict[str, Any]:
        tools = _safe_json_loads(row["tools_used_json"], [])
        spans = _safe_json_loads(row["spans_json"], [])
        ctx_blocks = _safe_json_loads(row["context_blocks_json"], [])
        return {
            "trace_id": row["trace_id"],
            "parent_trace_id": row["parent_trace_id"],
            "request_id": row["request_id"],
            "kind": row["kind"],
            "channel": row["channel"],
            "status": row["status"],
            "started_at": row["started_at"],
            "duration_ms": round(float(row["duration_ms"] or 0.0), 2),
            "model": row["model"],
            "provider": row["provider"],
            "tokens": {
                "prompt": int(row["prompt_tokens"] or 0),
                "completion": int(row["completion_tokens"] or 0),
                "total": int(row["total_tokens"] or 0),
            },
            "prompt_tokens": int(row["prompt_tokens"] or 0),
            "completion_tokens": int(row["completion_tokens"] or 0),
            "total_tokens": int(row["total_tokens"] or 0),
            "user_preview": row["user_preview"] or "",
            "response_preview": row["response_preview"] or "",
            "tools_used": tools if isinstance(tools, list) else [],
            "span_count": len(spans) if isinstance(spans, list) else 0,
            "context_block_count": len(ctx_blocks) if isinstance(ctx_blocks, list) else 0,
        }

    def _row_to_detail(self, row: aiosqlite.Row) -> Dict[str, Any]:
        summary = self._row_to_summary(row)
        summary["spans"] = _safe_json_loads(row["spans_json"], [])
        summary["context_blocks"] = _safe_json_loads(row["context_blocks_json"], [])
        summary["metadata"] = _safe_json_loads(row["metadata_json"], {})
        return summary

    async def list_traces(
        self,
        *,
        limit: int = 50,
        kind: Optional[str] = None,
        status: Optional[str] = None,
        tool: Optional[str] = None,
        q: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        conn = await self._ensure_db()
        safe_limit = max(1, min(200, int(limit)))

        clauses: List[str] = []
        params: List[Any] = []
        if kind and kind.strip() and kind.strip().lower() != "all":
            clauses.append("kind = ?")
            params.append(kind.strip())
        if status and status.strip() and status.strip().lower() != "all":
            clauses.append("status = ?")
            params.append(status.strip())
        if tool and tool.strip():
            clauses.append("tools_used_json LIKE ?")
            params.append(f'%"{tool.strip()}"%')

        query_filter = (q or "").strip().lower()
        fetch_limit = min(500, safe_limit * 4) if query_filter else safe_limit
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""

        async with conn.execute(
            f"""
            SELECT trace_id, parent_trace_id, request_id, kind, channel, status,
                   started_at, duration_ms, model, provider,
                   prompt_tokens, completion_tokens, total_tokens,
                   user_preview, response_preview,
                   tools_used_json, spans_json, context_blocks_json
            FROM agent_traces
            {where_sql}
            ORDER BY started_at DESC
            LIMIT ?
            """,
            (*params, fetch_limit),
        ) as cursor:
            rows = await cursor.fetchall()

        items: List[Dict[str, Any]] = []
        for row in rows:
            item = self._row_to_summary(row)
            if query_filter:
                haystack = " ".join(
                    [
                        item["trace_id"],
                        item["kind"],
                        item["channel"],
                        item["user_preview"],
                        item["response_preview"],
                        str(item.get("model") or ""),
                        " ".join(item["tools_used"]),
                    ]
                ).lower()
                if query_filter not in haystack:
                    continue
            items.append(item)
            if len(items) >= safe_limit:
                break
        return items

    async def get_trace(self, trace_id: str) -> Optional[Dict[str, Any]]:
        conn = await self._ensure_db()
        async with conn.execute(
            "SELECT * FROM agent_traces WHERE trace_id = ?",
            (trace_id,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        detail = self._row_to_detail(row)

        async with conn.execute(
            """
            SELECT trace_id, parent_trace_id, request_id, kind, channel, status,
                   started_at, duration_ms, model, provider,
                   prompt_tokens, completion_tokens, total_tokens,
                   user_preview, response_preview,
                   tools_used_json, spans_json, context_blocks_json
            FROM agent_traces
            WHERE parent_trace_id = ?
            ORDER BY started_at ASC
            """,
            (trace_id,),
        ) as child_cur:
            child_rows = await child_cur.fetchall()
        detail["child_traces"] = [self._row_to_summary(cr) for cr in child_rows]
        return detail

    async def stats(self, *, hours: int = 24) -> Dict[str, Any]:
        conn = await self._ensure_db()
        safe_hours = max(1, min(720, int(hours)))
        cutoff = (self._now_fn() - timedelta(hours=safe_hours)).isoformat(timespec="milliseconds")

        async with conn.execute(
            """
            SELECT kind, status, duration_ms, prompt_tokens, completion_tokens, total_tokens, tools_used_json
            FROM agent_traces
            WHERE started_at >= ?
            ORDER BY started_at DESC
            """,
            (cutoff,),
        ) as cursor:
            rows = await cursor.fetchall()

        total_count = len(rows)
        durations: List[float] = []
        prompt_sum = 0
        completion_sum = 0
        total_sum = 0
        error_count = 0
        by_kind: Counter[str] = Counter()
        tool_counts: Counter[str] = Counter()

        for r in rows:
            durations.append(float(r["duration_ms"] or 0.0))
            prompt_sum += int(r["prompt_tokens"] or 0)
            completion_sum += int(r["completion_tokens"] or 0)
            total_sum += int(r["total_tokens"] or 0)
            if r["status"] == "error":
                error_count += 1
            by_kind[str(r["kind"])] += 1
            tools = _safe_json_loads(r["tools_used_json"], [])
            if isinstance(tools, list):
                for t in tools:
                    if t:
                        tool_counts[str(t)] += 1

        avg_ms = (sum(durations) / total_count) if total_count else 0.0
        p95_ms = 0.0
        if durations:
            sorted_d = sorted(durations)
            idx = min(len(sorted_d) - 1, max(0, int(math.ceil(0.95 * len(sorted_d))) - 1))
            p95_ms = sorted_d[idx]

        return {
            "hours": safe_hours,
            "count": total_count,
            "error_count": error_count,
            "avg_duration_ms": round(avg_ms, 2),
            "p95_duration_ms": round(p95_ms, 2),
            "prompt_tokens": prompt_sum,
            "completion_tokens": completion_sum,
            "total_tokens": total_sum,
            "by_kind": dict(by_kind),
            "top_tools": [{"tool": name, "count": cnt} for name, cnt in tool_counts.most_common(10)],
        }
