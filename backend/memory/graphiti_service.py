"""Batch Graphiti + FalkorDB service with CLIProxy adapter and offline SQLite fallback."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from pathlib import Path
import re
import time
from typing import Any, Dict, List, Optional, Protocol, Sequence, Tuple, Union

import httpx

from backend.storage.sqlite_manager import SQLiteConnectionManager
from backend.time_utils import local_now

logger = logging.getLogger("monika.memory.graphiti")

try:
    import graphiti_core  # type: ignore[import-not-found]

    GRAPHITI_AVAILABLE = True
except ImportError:
    graphiti_core = None  # type: ignore[assignment]
    GRAPHITI_AVAILABLE = False

try:
    import falkordb  # type: ignore[import-not-found]

    FALKORDB_AVAILABLE = True
except ImportError:
    falkordb = None  # type: ignore[assignment]
    FALKORDB_AVAILABLE = False

_TOKEN_RE = re.compile(r"[0-9A-Za-z\u0400-\u04FF][0-9A-Za-z\u0400-\u04FF_-]{2,}")
_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "have", "about", "what",
    "when", "where", "your", "into", "will", "been", "were", "they", "them",
    "что", "это", "как", "для", "про", "при", "или", "если", "есть", "был",
    "была", "были", "будет", "очень", "меня", "тебя", "мне", "тебе", "нас",
    "наш", "мой", "твой", "тут", "там", "уже", "еще", "ещё", "тоже", "просто",
})


def _now_iso(dt: Optional[datetime] = None) -> str:
    value = dt or local_now()
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def _coerce_iso(raw: Any, default_iso: Optional[str] = None) -> Optional[str]:
    if raw is None:
        return default_iso
    if isinstance(raw, datetime):
        return _now_iso(raw)
    text = str(raw).strip()
    return text or default_iso


def _parse_iso(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _normalize_entity(name: str) -> str:
    cleaned = re.sub(r"\s+", " ", (name or "").strip()).lower()
    return cleaned[:120]


def _extract_tokens(text: str) -> List[str]:
    seen: Dict[str, None] = {}
    for match in _TOKEN_RE.findall((text or "").lower()):
        if match in _STOPWORDS:
            continue
        seen[match] = None
    return list(seen.keys())


def _is_truthy_flag(item: Dict[str, Any], key: str) -> bool:
    if bool(item.get(key)):
        return True
    meta = item.get("metadata")
    if isinstance(meta, dict) and bool(meta.get(key)):
        return True
    return False


@dataclass(frozen=True)
class BitemporalEdge:
    """Bitemporal fact edge returned by GraphitiService queries."""

    edge_id: str
    fact_id: Optional[str]
    source_entity: str
    target_entity: str
    relation: str
    fact_text: str
    valid_from: str
    valid_to: Optional[str] = None
    created_at: str = ""
    invalidated_at: Optional[str] = None
    confidence: float = 0.85
    score: float = 0.0
    group_id: str = "monika_main"
    source_backend: str = "sqlite_fallback"
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class BatchIngestResult:
    """Outcome summary for an isolated background Graphiti batch ingest."""

    status: str = "ok"
    ingested_items: int = 0
    edges_written: int = 0
    remote_synced: int = 0
    skipped_temporary: int = 0
    skipped_private: int = 0
    skipped_quarantined: int = 0
    reason: Optional[str] = None
    latency_ms: float = 0.0


@dataclass
class InvalidationResult:
    """Bidirectional invalidation status surfaced to Dashboard MemoryPage."""

    fact_id: str
    local_invalidated: int
    remote_synced: bool
    queued_for_retry: bool
    sync_status: str
    error: Optional[str] = None


@dataclass
class RetryFlushResult:
    """Outcome of draining queued offline FalkorDB invalidations."""

    processed: int = 0
    succeeded: int = 0
    failed: int = 0
    remaining: int = 0


class GraphitiRemoteBackend(Protocol):
    """Protocol implemented by live FalkorDB/Graphiti drivers or test doubles."""

    async def upsert_edge(self, edge: BitemporalEdge) -> str: ...

    async def query_edges(
        self, query: str, *, group_id: str, limit: int
    ) -> List[BitemporalEdge]: ...

    async def invalidate_fact_edge(
        self, fact_id: str, *, group_id: str, invalidated_at: str, reason: str
    ) -> int: ...

    async def ping(self) -> bool: ...


class CLIProxyGraphitiAdapter:
    """OpenAI-compatible CLIProxy adapter enforcing thinking=disabled for Graphiti."""

    def __init__(
        self,
        *,
        base_url: str = "http://127.0.0.1:8317/v1",
        api_key: str = "",
        model: str = "deepseek-v4.1-flash",
        timeout_sec: float = 20.0,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout_sec = float(timeout_sec)
        self._http_client = http_client

    def build_request_payload(
        self,
        messages: Sequence[Dict[str, Any]],
        *,
        temperature: float = 0.1,
        max_tokens: int = 512,
        response_format: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Build CLIProxy chat completion body with thinking strictly disabled."""
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": list(messages),
            "temperature": temperature,
            "max_tokens": max_tokens,
            "thinking": {"type": "disabled"},
            "extra_body": {"thinking": {"type": "disabled"}},
        }
        if response_format is not None:
            payload["response_format"] = response_format
        return payload

    async def generate_response(
        self,
        messages: Sequence[Dict[str, Any]],
        *,
        temperature: float = 0.1,
        max_tokens: int = 512,
        response_format: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Send a non-thinking extraction request to CLIProxy."""
        payload = self.build_request_payload(
            messages,
            temperature=temperature,
            max_tokens=max_tokens,
            response_format=response_format,
        )
        headers: Dict[str, str] = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        url = f"{self.base_url}/chat/completions"

        if self._http_client is not None:
            resp = await self._http_client.post(
                url, json=payload, headers=headers, timeout=self.timeout_sec
            )
            resp.raise_for_status()
            return self._extract_content(resp.json())

        async with httpx.AsyncClient(timeout=self.timeout_sec) as client:
            resp = await client.post(url, json=payload, headers=headers)
            resp.raise_for_status()
            return self._extract_content(resp.json())

    @staticmethod
    def _extract_content(data: Dict[str, Any]) -> str:
        choices = data.get("choices") or []
        if not choices:
            return ""
        msg = choices[0].get("message") or {}
        return str(msg.get("content") or "").strip()


class FalkorDBGraphitiBackend:
    """Real FalkorDB Cypher backend activated only when falkordb package & server exist."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 6379,
        graph_name: str = "emerald_mind",
        password: Optional[str] = None,
        socket_timeout: float = 0.18,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.graph_name = graph_name
        self.password = password
        self.socket_timeout = float(socket_timeout)
        self._graph: Any = None

    def _get_graph(self) -> Any:
        if not FALKORDB_AVAILABLE or falkordb is None:
            raise RuntimeError("falkordb package is not installed")
        if self._graph is None:
            client = falkordb.FalkorDB(
                host=self.host,
                port=self.port,
                password=self.password,
                socket_timeout=self.socket_timeout,
            )
            self._graph = client.select_graph(self.graph_name)
        return self._graph

    async def ping(self) -> bool:
        def _ping_sync() -> bool:
            graph = self._get_graph()
            graph.query("RETURN 1")
            return True

        try:
            return await asyncio.to_thread(_ping_sync)
        except Exception as exc:
            logger.debug("FalkorDB ping failed: %s", exc)
            return False

    async def upsert_edge(self, edge: BitemporalEdge) -> str:
        cypher = (
            "MERGE (s:Entity {name: $src, group_id: $gid}) "
            "MERGE (t:Entity {name: $dst, group_id: $gid}) "
            "MERGE (s)-[r:FACT_EDGE {edge_id: $eid}]->(t) "
            "SET r.fact_id = $fid, r.relation = $rel, r.fact_text = $txt, "
            "r.valid_from = $vf, r.valid_to = $vt, r.created_at = $ca, "
            "r.invalidated_at = $inv, r.confidence = $conf, r.group_id = $gid "
            "RETURN r.edge_id"
        )
        params = {
            "src": edge.source_entity,
            "dst": edge.target_entity,
            "gid": edge.group_id,
            "eid": edge.edge_id,
            "fid": edge.fact_id or "",
            "rel": edge.relation,
            "txt": edge.fact_text,
            "vf": edge.valid_from,
            "vt": edge.valid_to or "",
            "ca": edge.created_at,
            "inv": edge.invalidated_at or "",
            "conf": float(edge.confidence),
        }

        def _exec() -> str:
            self._get_graph().query(cypher, params)
            return edge.edge_id

        return await asyncio.to_thread(_exec)

    async def query_edges(
        self, query: str, *, group_id: str, limit: int
    ) -> List[BitemporalEdge]:
        tokens = _extract_tokens(query)[:6]
        if not tokens:
            return []
        cypher = (
            "MATCH (s:Entity)-[r:FACT_EDGE]->(t:Entity) "
            "WHERE r.group_id = $gid AND (r.invalidated_at IS NULL OR r.invalidated_at = '') "
            "AND ANY(tok IN $tokens WHERE toLower(r.fact_text) CONTAINS tok "
            "OR toLower(s.name) CONTAINS tok OR toLower(t.name) CONTAINS tok) "
            "RETURN r.edge_id, r.fact_id, s.name, t.name, r.relation, r.fact_text, "
            "r.valid_from, r.valid_to, r.created_at, r.confidence "
            "LIMIT $lim"
        )
        params = {"gid": group_id, "tokens": tokens, "lim": max(1, int(limit))}

        def _exec() -> List[BitemporalEdge]:
            res = self._get_graph().query(cypher, params)
            edges: List[BitemporalEdge] = []
            for row in getattr(res, "result_set", []) or []:
                edges.append(
                    BitemporalEdge(
                        edge_id=str(row[0]),
                        fact_id=str(row[1]) or None,
                        source_entity=str(row[2]),
                        target_entity=str(row[3]),
                        relation=str(row[4]),
                        fact_text=str(row[5]),
                        valid_from=str(row[6]),
                        valid_to=str(row[7]) or None,
                        created_at=str(row[8]),
                        confidence=float(row[9] or 0.85),
                        score=1.0,
                        group_id=group_id,
                        source_backend="falkordb",
                    )
                )
            return edges

        return await asyncio.to_thread(_exec)

    async def invalidate_fact_edge(
        self, fact_id: str, *, group_id: str, invalidated_at: str, reason: str
    ) -> int:
        cypher = (
            "MATCH ()-[r:FACT_EDGE]->() "
            "WHERE r.group_id = $gid AND r.fact_id = $fid "
            "SET r.invalidated_at = $inv, r.valid_to = CASE WHEN r.valid_to = '' "
            "OR r.valid_to IS NULL THEN $inv ELSE r.valid_to END, "
            "r.invalidation_reason = $reason "
            "RETURN count(r)"
        )
        params = {
            "gid": group_id,
            "fid": fact_id,
            "inv": invalidated_at,
            "reason": reason,
        }

        def _exec() -> int:
            res = self._get_graph().query(cypher, params)
            rows = getattr(res, "result_set", []) or []
            return int(rows[0][0]) if rows and rows[0] else 0

        return await asyncio.to_thread(_exec)


def _extract_edges_offline(
    items: Sequence[Dict[str, Any]], *, group_id: str, now_iso: str
) -> List[BitemporalEdge]:
    """Deterministic zero-dependency entity/edge extractor run inside worker thread."""
    extracted: List[BitemporalEdge] = []
    for item in items:
        text = str(
            item.get("content")
            or item.get("summary")
            or item.get("text")
            or item.get("user_input_raw")
            or ""
        ).strip()
        if not text:
            continue
        fact_id = str(item.get("id") or item.get("fact_id") or "") or None
        valid_from = _coerce_iso(item.get("valid_from") or item.get("created_at"), now_iso) or now_iso
        valid_to_str = _coerce_iso(item.get("valid_to"), None)
        relation = str(item.get("relation") or item.get("category") or "related_to").strip()
        confidence = float(item.get("confidence", 0.85) or 0.85)

        raw_entities = item.get("entities") or []
        if isinstance(raw_entities, str):
            try:
                raw_entities = json.loads(raw_entities)
            except ValueError:
                raw_entities = [raw_entities]
        norm_entities = [
            _normalize_entity(str(ent)) for ent in raw_entities if str(ent).strip()
        ]
        if len(norm_entities) < 2:
            tokens = _extract_tokens(text)
            for tok in tokens:
                if tok not in norm_entities:
                    norm_entities.append(tok)
                if len(norm_entities) >= 3:
                    break
        if not norm_entities:
            continue

        pairs: List[Tuple[str, str]] = []
        if len(norm_entities) == 1:
            pairs.append(("player", norm_entities[0]))
        else:
            anchor = norm_entities[0]
            for target in norm_entities[1:4]:
                if target != anchor:
                    pairs.append((anchor, target))

        for src, dst in pairs:
            digest = hashlib.sha256(
                f"{group_id}|{fact_id or ''}|{src}|{relation}|{dst}|{text[:120]}".encode("utf-8")
            ).hexdigest()[:20]
            extracted.append(
                BitemporalEdge(
                    edge_id=f"ge_{digest}",
                    fact_id=fact_id,
                    source_entity=src,
                    target_entity=dst,
                    relation=relation,
                    fact_text=text,
                    valid_from=valid_from,
                    valid_to=valid_to_str,
                    created_at=now_iso,
                    confidence=max(0.0, min(1.0, confidence)),
                    group_id=group_id,
                    source_backend="sqlite_fallback",
                    metadata={"source": str(item.get("source") or "batch")},
                )
            )
    return extracted


class GraphitiService:
    """Bitemporal Graphiti+FalkorDB service with isolated worker and retry queue."""

    def __init__(
        self,
        db_path: Union[str, Path],
        *,
        falkordb_host: str = "127.0.0.1",
        falkordb_port: int = 6379,
        falkordb_graph: str = "emerald_mind",
        falkordb_password: Optional[str] = None,
        enable_remote: bool = False,
        llm_adapter: Optional[CLIProxyGraphitiAdapter] = None,
        remote_backend: Optional[GraphitiRemoteBackend] = None,
        quota_manager: Optional[Any] = None,
        group_id: str = "monika_main",
        query_timeout_ms: float = 180.0,
        retry_queue_path: Optional[Union[str, Path]] = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.retry_queue_path = Path(retry_queue_path) if retry_queue_path is not None else None
        self.group_id = group_id
        self.enable_remote = enable_remote
        self.query_timeout_ms = max(20.0, float(query_timeout_ms))
        self.llm_adapter = llm_adapter or CLIProxyGraphitiAdapter()
        self.quota_manager = quota_manager
        if remote_backend is not None:
            self._remote: Optional[GraphitiRemoteBackend] = remote_backend
        elif enable_remote and FALKORDB_AVAILABLE:
            self._remote = FalkorDBGraphitiBackend(
                host=falkordb_host,
                port=falkordb_port,
                graph_name=falkordb_graph,
                password=falkordb_password,
                socket_timeout=self.query_timeout_ms / 1000.0,
            )
        else:
            self._remote = None

        self._db_mgr: Optional[SQLiteConnectionManager] = None
        self._executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="graphiti-batch"
        )
        self._initialized = False
        self._last_sync_at: Optional[str] = None
        self._last_error: Optional[str] = None

    async def initialize(self) -> None:
        """Create local bitemporal mirror and durable offline retry queue tables."""
        if self._initialized:
            return
        self._db_mgr = SQLiteConnectionManager.for_path(self.db_path)
        await self._db_mgr.acquire()
        async with self._db_mgr.write_transaction() as conn:
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS graphiti_edges (
                    edge_id TEXT PRIMARY KEY,
                    fact_id TEXT,
                    group_id TEXT NOT NULL DEFAULT 'monika_main',
                    source_entity TEXT NOT NULL,
                    target_entity TEXT NOT NULL,
                    relation TEXT NOT NULL,
                    fact_text TEXT NOT NULL,
                    valid_from TEXT NOT NULL,
                    valid_to TEXT,
                    created_at TEXT NOT NULL,
                    invalidated_at TEXT,
                    invalidation_reason TEXT,
                    confidence REAL NOT NULL DEFAULT 0.85,
                    synced_to_remote INTEGER NOT NULL DEFAULT 0,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_graphiti_edges_fact "
                "ON graphiti_edges(fact_id, group_id)"
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_graphiti_edges_active "
                "ON graphiti_edges(group_id, invalidated_at)"
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS graphiti_retry_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    op TEXT NOT NULL,
                    fact_id TEXT NOT NULL,
                    group_id TEXT NOT NULL DEFAULT 'monika_main',
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 10,
                    last_error TEXT,
                    next_retry_at TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(op, fact_id, group_id)
                )
                """
            )
        self._initialized = True

    async def close(self) -> None:
        """Shut down isolated worker pool and release shared SQLite handle."""
        self._executor.shutdown(wait=False)
        if self._db_mgr is not None:
            await self._db_mgr.release()
            self._db_mgr = None
        self._initialized = False

    def _ensure_ready(self) -> SQLiteConnectionManager:
        if not self._initialized or self._db_mgr is None:
            raise RuntimeError("GraphitiService.initialize() must be awaited before use")
        return self._db_mgr

    @staticmethod
    def _item_to_dict(item: Any) -> Dict[str, Any]:
        if isinstance(item, dict):
            return dict(item)
        if hasattr(item, "model_dump"):
            return dict(item.model_dump())
        return {
            "id": getattr(item, "id", None),
            "content": getattr(item, "content", getattr(item, "summary", "")),
            "entities": getattr(item, "entities", []),
            "category": getattr(item, "category", "general"),
            "confidence": getattr(item, "confidence", 0.85),
            "valid_from": getattr(item, "valid_from", None),
            "valid_to": getattr(item, "valid_to", None),
            "status": getattr(item, "status", "active"),
            "quarantine_status": getattr(item, "quarantine_status", "active"),
            "vault_private": getattr(item, "vault_private", False),
            "metadata": getattr(item, "metadata", {}) or {},
        }

    def _filter_allowed_items(
        self, raw_items: Sequence[Any], *, temporary_chat: bool
    ) -> Tuple[List[Dict[str, Any]], BatchIngestResult]:
        res = BatchIngestResult()
        if temporary_chat:
            res.status = "skipped"
            res.skipped_temporary = len(raw_items)
            res.reason = "temporary_chat"
            return [], res

        allowed: List[Dict[str, Any]] = []
        for raw in raw_items:
            item = self._item_to_dict(raw)
            if _is_truthy_flag(item, "temporary_chat") or _is_truthy_flag(item, "is_temporary"):
                res.skipped_temporary += 1
                continue
            if _is_truthy_flag(item, "vault_private"):
                res.skipped_private += 1
                continue
            status = str(item.get("status") or "active").lower()
            q_status = str(item.get("quarantine_status") or "active").lower()
            if status in ("retracted", "superseded") or q_status in (
                "pending_confirm",
                "retracted",
                "superseded",
            ):
                res.skipped_quarantined += 1
                continue
            allowed.append(item)
        return allowed, res

    async def ingest_session_batch(
        self,
        items: Sequence[Any],
        *,
        temporary_chat: bool = False,
        group_id: Optional[str] = None,
        estimated_tokens_per_item: int = 250,
        quota_bucket: str = "consolidation",
    ) -> BatchIngestResult:
        """Ingest a batch of clean episodes/facts inside the isolated worker pool."""
        mgr = self._ensure_ready()
        t0 = time.perf_counter()
        target_group = group_id or self.group_id

        allowed, result = self._filter_allowed_items(items, temporary_chat=temporary_chat)
        if not allowed:
            if result.reason is None:
                result.status = "skipped"
                result.reason = "no_eligible_items"
            result.latency_ms = (time.perf_counter() - t0) * 1000.0
            return result

        if self.quota_manager is not None and hasattr(self.quota_manager, "try_consume"):
            needed = max(1, len(allowed) * int(estimated_tokens_per_item))
            if not bool(self.quota_manager.try_consume(quota_bucket, needed)):
                result.status = "skipped"
                result.reason = "quota_exhausted"
                result.latency_ms = (time.perf_counter() - t0) * 1000.0
                return result

        now_iso = _now_iso()
        loop = asyncio.get_running_loop()
        edges = await loop.run_in_executor(
            self._executor,
            lambda: _extract_edges_offline(allowed, group_id=target_group, now_iso=now_iso),
        )
        result.ingested_items = len(allowed)
        if not edges:
            result.latency_ms = (time.perf_counter() - t0) * 1000.0
            return result

        remote_synced_ids: set[str] = set()
        if self._remote is not None:
            for edge in edges:
                try:
                    await asyncio.wait_for(
                        self._remote.upsert_edge(edge),
                        timeout=max(1.0, self.query_timeout_ms / 1000.0 * 5.0),
                    )
                    remote_synced_ids.add(edge.edge_id)
                except Exception as exc:
                    self._last_error = f"remote_upsert_failed: {exc}"
                    logger.warning("Graphiti remote upsert deferred: %s", exc)
                    break

        async with mgr.write_transaction() as conn:
            for edge in edges:
                synced = 1 if edge.edge_id in remote_synced_ids else 0
                await conn.execute(
                    """
                    INSERT INTO graphiti_edges (
                        edge_id, fact_id, group_id, source_entity, target_entity,
                        relation, fact_text, valid_from, valid_to, created_at,
                        invalidated_at, confidence, synced_to_remote, metadata_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)
                    ON CONFLICT(edge_id) DO UPDATE SET
                        fact_text = excluded.fact_text,
                        valid_to = excluded.valid_to,
                        confidence = excluded.confidence,
                        synced_to_remote = MAX(graphiti_edges.synced_to_remote, excluded.synced_to_remote),
                        metadata_json = excluded.metadata_json
                    """,
                    (
                        edge.edge_id,
                        edge.fact_id,
                        edge.group_id,
                        edge.source_entity,
                        edge.target_entity,
                        edge.relation,
                        edge.fact_text,
                        edge.valid_from,
                        edge.valid_to,
                        edge.created_at,
                        edge.confidence,
                        synced,
                        json.dumps(edge.metadata, ensure_ascii=False),
                    ),
                )

        if remote_synced_ids:
            self._last_sync_at = now_iso
        result.edges_written = len(edges)
        result.remote_synced = len(remote_synced_ids)
        result.latency_ms = (time.perf_counter() - t0) * 1000.0
        return result

    async def query_bitemporal(
        self,
        query: str,
        *,
        as_of: Optional[datetime] = None,
        valid_at: Optional[datetime] = None,
        limit: int = 8,
        include_invalidated: bool = False,
        group_id: Optional[str] = None,
        timeout_ms: Optional[float] = None,
    ) -> List[BitemporalEdge]:
        """Query active or historical bitemporal edges under a strict <200ms budget."""
        mgr = self._ensure_ready()
        target_group = group_id or self.group_id
        budget_sec = max(0.02, float(timeout_ms or self.query_timeout_ms) / 1000.0)
        tokens = _extract_tokens(query)
        if not tokens:
            return []

        remote_edges: List[BitemporalEdge] = []
        if self._remote is not None and as_of is None and valid_at is None and not include_invalidated:
            try:
                remote_edges = await asyncio.wait_for(
                    self._remote.query_edges(query, group_id=target_group, limit=limit),
                    timeout=budget_sec,
                )
            except Exception as exc:
                self._last_error = f"remote_query_fallback: {exc}"
                logger.warning("Graphiti remote query fallback to local mirror: %s", exc)

        conn = mgr.connection
        if conn is None:
            conn = await mgr.acquire()
        cursor = await conn.execute(
            """
            SELECT edge_id, fact_id, group_id, source_entity, target_entity, relation,
                   fact_text, valid_from, valid_to, created_at, invalidated_at,
                   confidence, metadata_json
            FROM graphiti_edges
            WHERE group_id = ?
            ORDER BY created_at DESC
            LIMIT 500
            """,
            (target_group,),
        )
        rows = await cursor.fetchall()

        ref_valid = valid_at or local_now()
        if ref_valid.tzinfo is None:
            ref_valid = ref_valid.replace(tzinfo=timezone.utc)
        ref_as_of = as_of
        if ref_as_of is not None and ref_as_of.tzinfo is None:
            ref_as_of = ref_as_of.replace(tzinfo=timezone.utc)

        invalidated_fact_ids: set[str] = set()
        scored: Dict[str, BitemporalEdge] = {}
        for row in rows:
            inv_dt = _parse_iso(row["invalidated_at"])
            if inv_dt is not None and row["fact_id"]:
                if ref_as_of is None or inv_dt <= ref_as_of:
                    invalidated_fact_ids.add(str(row["fact_id"]))
            if not self._matches_bitemporal_window(
                row,
                ref_valid=ref_valid,
                ref_as_of=ref_as_of,
                include_invalidated=include_invalidated,
            ):
                continue
            score = self._score_row(row, tokens)
            if score <= 0.0:
                continue
            meta = json.loads(row["metadata_json"] or "{}")
            scored[str(row["edge_id"])] = BitemporalEdge(
                edge_id=str(row["edge_id"]),
                fact_id=row["fact_id"],
                source_entity=str(row["source_entity"]),
                target_entity=str(row["target_entity"]),
                relation=str(row["relation"]),
                fact_text=str(row["fact_text"]),
                valid_from=str(row["valid_from"]),
                valid_to=row["valid_to"],
                created_at=str(row["created_at"]),
                invalidated_at=row["invalidated_at"],
                confidence=float(row["confidence"]),
                score=score,
                group_id=str(row["group_id"]),
                source_backend="sqlite_fallback",
                metadata=meta if isinstance(meta, dict) else {},
            )

        for rem in remote_edges:
            if rem.fact_id and rem.fact_id in invalidated_fact_ids:
                continue
            rem_window = {
                "invalidated_at": rem.invalidated_at,
                "created_at": rem.created_at,
                "valid_from": rem.valid_from,
                "valid_to": rem.valid_to,
            }
            if not self._matches_bitemporal_window(
                rem_window,
                ref_valid=ref_valid,
                ref_as_of=ref_as_of,
                include_invalidated=include_invalidated,
            ):
                continue
            if rem.edge_id not in scored:
                scored[rem.edge_id] = rem

        ranked = sorted(scored.values(), key=lambda e: (-e.score, e.edge_id))
        return ranked[: max(1, int(limit))]

    @staticmethod
    def _matches_bitemporal_window(
        row: Any,
        *,
        ref_valid: datetime,
        ref_as_of: Optional[datetime],
        include_invalidated: bool,
    ) -> bool:
        inv_dt = _parse_iso(row["invalidated_at"])
        created_dt = _parse_iso(row["created_at"])
        vf_dt = _parse_iso(row["valid_from"])
        vt_dt = _parse_iso(row["valid_to"])

        if ref_as_of is not None:
            if created_dt is not None and created_dt > ref_as_of:
                return False
            if not include_invalidated and inv_dt is not None and inv_dt <= ref_as_of:
                return False
        elif not include_invalidated and inv_dt is not None:
            return False

        if vf_dt is not None and vf_dt > ref_valid:
            return False
        if vt_dt is not None and vt_dt <= ref_valid:
            return False
        return True

    @staticmethod
    def _score_row(row: Any, query_tokens: Sequence[str]) -> float:
        haystack = " ".join((
            str(row["source_entity"]),
            str(row["target_entity"]),
            str(row["relation"]),
            str(row["fact_text"]),
        )).lower()
        hits = 0.0
        for tok in query_tokens:
            stem = tok[:5] if len(tok) >= 6 else tok
            if tok in haystack:
                hits += 1.0
            elif stem in haystack:
                hits += 0.65
        if hits <= 0.0:
            return 0.0
        coverage = hits / float(len(query_tokens))
        return round(coverage * float(row["confidence"]), 6)

    async def invalidate_fact_edge(
        self,
        fact_id: str,
        *,
        reason: str = "deleted_or_vaulted",
        invalidated_at: Optional[datetime] = None,
        group_id: Optional[str] = None,
    ) -> InvalidationResult:
        """Synchronously invalidate a fact edge locally and in FalkorDB (or queue retry)."""
        mgr = self._ensure_ready()
        if not fact_id or not str(fact_id).strip():
            raise ValueError("fact_id must be a non-empty string")
        target_group = group_id or self.group_id
        inv_iso = _now_iso(invalidated_at)

        async with mgr.write_transaction() as conn:
            cur = await conn.execute(
                """
                UPDATE graphiti_edges
                SET invalidated_at = ?,
                    valid_to = COALESCE(valid_to, ?),
                    invalidation_reason = ?
                WHERE fact_id = ? AND group_id = ? AND invalidated_at IS NULL
                """,
                (inv_iso, inv_iso, reason, fact_id, target_group),
            )
            local_count = int(cur.rowcount or 0)

        remote_synced = False
        error_msg: Optional[str] = None
        if self._remote is not None:
            try:
                await asyncio.wait_for(
                    self._remote.invalidate_fact_edge(
                        fact_id,
                        group_id=target_group,
                        invalidated_at=inv_iso,
                        reason=reason,
                    ),
                    timeout=max(0.5, self.query_timeout_ms / 1000.0 * 3.0),
                )
                remote_synced = True
                self._last_sync_at = inv_iso
                async with mgr.write_transaction() as conn:
                    await conn.execute(
                        """
                        UPDATE graphiti_retry_queue
                        SET status = 'completed', updated_at = ?, last_error = NULL
                        WHERE op = 'invalidate_fact_edge' AND fact_id = ? AND group_id = ?
                        """,
                        (inv_iso, fact_id, target_group),
                    )
            except Exception as exc:
                error_msg = str(exc)
                self._last_error = f"invalidate_remote_failed: {exc}"
                logger.warning("FalkorDB invalidation offline for %s; queueing retry: %s", fact_id, exc)
        else:
            error_msg = "falkordb_offline"

        if not remote_synced:
            await self._enqueue_retry(
                op="invalidate_fact_edge",
                fact_id=fact_id,
                group_id=target_group,
                payload={"invalidated_at": inv_iso, "reason": reason},
                error_msg=error_msg,
            )
            return InvalidationResult(
                fact_id=fact_id,
                local_invalidated=local_count,
                remote_synced=False,
                queued_for_retry=True,
                sync_status="queued_retry",
                error=error_msg,
            )

        return InvalidationResult(
            fact_id=fact_id,
            local_invalidated=local_count,
            remote_synced=True,
            queued_for_retry=False,
            sync_status="synced",
            error=None,
        )

    async def _enqueue_retry(
        self,
        *,
        op: str,
        fact_id: str,
        group_id: str,
        payload: Dict[str, Any],
        error_msg: Optional[str],
    ) -> None:
        mgr = self._ensure_ready()
        now_dt = local_now()
        now_iso = _now_iso(now_dt)
        next_iso = _now_iso(now_dt + timedelta(seconds=30))
        payload_json = json.dumps(payload, ensure_ascii=False)
        async with mgr.write_transaction() as conn:
            await conn.execute(
                """
                INSERT INTO graphiti_retry_queue (
                    op, fact_id, group_id, payload_json, status, attempts,
                    last_error, next_retry_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'pending', 1, ?, ?, ?, ?)
                ON CONFLICT(op, fact_id, group_id) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    status = 'pending',
                    attempts = graphiti_retry_queue.attempts + 1,
                    last_error = excluded.last_error,
                    next_retry_at = excluded.next_retry_at,
                    updated_at = excluded.updated_at
                """,
                (op, fact_id, group_id, payload_json, error_msg, next_iso, now_iso, now_iso),
            )
        await self._sync_retry_queue_jsonl()

    async def _sync_retry_queue_jsonl(self) -> None:
        """Mirror pending SQLite retries into configured JSONL path when provided."""
        if self.retry_queue_path is None or self._db_mgr is None:
            return
        try:
            conn = self._db_mgr.connection
            if conn is None:
                conn = await self._db_mgr.acquire()
            cur = await conn.execute(
                """
                SELECT op, fact_id, group_id, payload_json, status, attempts,
                       last_error, next_retry_at, updated_at
                FROM graphiti_retry_queue
                WHERE status = 'pending'
                ORDER BY updated_at ASC
                """
            )
            rows = await cur.fetchall()
            lines = [
                json.dumps(
                    {
                        "op": str(r["op"]),
                        "fact_id": str(r["fact_id"]),
                        "group_id": str(r["group_id"]),
                        "payload": json.loads(r["payload_json"] or "{}"),
                        "status": str(r["status"]),
                        "attempts": int(r["attempts"]),
                        "last_error": r["last_error"],
                        "next_retry_at": r["next_retry_at"],
                        "updated_at": r["updated_at"],
                    },
                    ensure_ascii=False,
                )
                for r in rows
            ]
            target = self.retry_queue_path
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(target.suffix + ".tmp")
            content = ("\n".join(lines) + "\n") if lines else ""
            tmp.write_text(content, encoding="utf-8")
            tmp.replace(target)
        except Exception as exc:
            logger.debug("Graphiti JSONL retry mirror write skipped: %s", exc)

    async def flush_retry_queue(self, *, limit: int = 50) -> RetryFlushResult:
        """Replay queued invalidations once FalkorDB is reachable."""
        mgr = self._ensure_ready()
        conn = mgr.connection
        if conn is None:
            conn = await mgr.acquire()
        cursor = await conn.execute(
            """
            SELECT id, op, fact_id, group_id, payload_json, attempts, max_attempts
            FROM graphiti_retry_queue
            WHERE status = 'pending'
            ORDER BY updated_at ASC
            LIMIT ?
            """,
            (max(1, int(limit)),),
        )
        rows = await cursor.fetchall()
        out = RetryFlushResult()
        if self._remote is None:
            out.remaining = len(rows)
            return out

        for row in rows:
            out.processed += 1
            payload = json.loads(row["payload_json"] or "{}")
            now_iso = _now_iso()
            try:
                if row["op"] == "invalidate_fact_edge":
                    await self._remote.invalidate_fact_edge(
                        str(row["fact_id"]),
                        group_id=str(row["group_id"]),
                        invalidated_at=str(payload.get("invalidated_at") or now_iso),
                        reason=str(payload.get("reason") or "retry_sync"),
                    )
                async with mgr.write_transaction() as tx:
                    await tx.execute(
                        """
                        UPDATE graphiti_retry_queue
                        SET status = 'completed', updated_at = ?, last_error = NULL
                        WHERE id = ?
                        """,
                        (now_iso, int(row["id"])),
                    )
                out.succeeded += 1
                self._last_sync_at = now_iso
            except Exception as exc:
                out.failed += 1
                self._last_error = str(exc)
                next_attempts = int(row["attempts"]) + 1
                new_status = "failed" if next_attempts >= int(row["max_attempts"]) else "pending"
                backoff = min(3600, 30 * (2 ** min(next_attempts, 6)))
                next_retry = _now_iso(local_now() + timedelta(seconds=backoff))
                async with mgr.write_transaction() as tx:
                    await tx.execute(
                        """
                        UPDATE graphiti_retry_queue
                        SET status = ?, attempts = ?, last_error = ?,
                            next_retry_at = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (new_status, next_attempts, str(exc), next_retry, now_iso, int(row["id"])),
                    )

        rem_cur = await conn.execute(
            "SELECT COUNT(*) AS cnt FROM graphiti_retry_queue WHERE status = 'pending'"
        )
        rem_row = await rem_cur.fetchone()
        out.remaining = int(rem_row["cnt"]) if rem_row else 0
        await self._sync_retry_queue_jsonl()
        return out

    async def get_sync_status(self) -> Dict[str, Any]:
        """Return sync health and retry queue metrics for Dashboard MemoryPage."""
        mgr = self._ensure_ready()
        conn = mgr.connection
        if conn is None:
            conn = await mgr.acquire()
        active_cur = await conn.execute(
            "SELECT COUNT(*) AS cnt FROM graphiti_edges WHERE invalidated_at IS NULL"
        )
        active_row = await active_cur.fetchone()
        pending_cur = await conn.execute(
            "SELECT COUNT(*) AS cnt FROM graphiti_retry_queue WHERE status = 'pending'"
        )
        pending_row = await pending_cur.fetchone()
        failed_cur = await conn.execute(
            "SELECT COUNT(*) AS cnt FROM graphiti_retry_queue WHERE status = 'failed'"
        )
        failed_row = await failed_cur.fetchone()

        falkor_online = False
        if self._remote is not None:
            try:
                falkor_online = await asyncio.wait_for(self._remote.ping(), timeout=0.5)
            except Exception:
                falkor_online = False

        return {
            "backend_mode": "falkordb" if falkor_online else "sqlite_fallback",
            "graphiti_installed": GRAPHITI_AVAILABLE,
            "falkordb_installed": FALKORDB_AVAILABLE,
            "falkordb_online": falkor_online,
            "active_edges": int(active_row["cnt"]) if active_row else 0,
            "pending_retries": int(pending_row["cnt"]) if pending_row else 0,
            "failed_retries": int(failed_row["cnt"]) if failed_row else 0,
            "retry_queue_path": str(self.retry_queue_path) if self.retry_queue_path is not None else None,
            "last_sync_at": self._last_sync_at,
            "last_error": self._last_error,
        }


__all__ = [
    "BitemporalEdge",
    "BatchIngestResult",
    "InvalidationResult",
    "RetryFlushResult",
    "CLIProxyGraphitiAdapter",
    "FalkorDBGraphitiBackend",
    "GraphitiRemoteBackend",
    "GraphitiService",
    "GRAPHITI_AVAILABLE",
    "FALKORDB_AVAILABLE",
]
