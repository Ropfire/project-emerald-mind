"""Space-isolated multimodal embedding store and clients (embeddinggemma-2 + gemini-embedding-2)."""
from __future__ import annotations

from array import array
import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import struct
import time
from typing import Any, Dict, List, Optional, Protocol, Sequence, Tuple, Union

import httpx

from backend.storage.sqlite_manager import SQLiteConnectionManager
from backend.time_utils import local_now

logger = logging.getLogger("monika.memory.embeddings")

try:
    import sqlite_vec  # type: ignore[import-not-found]

    SQLITE_VEC_AVAILABLE = True
except ImportError:
    sqlite_vec = None  # type: ignore[assignment]
    SQLITE_VEC_AVAILABLE = False

LOCAL_EMBEDDING_SPACE_ID = "embeddinggemma-2:768"
CLOUD_EMBEDDING_SPACE_ID = "gemini-embedding-2:768"
MAX_IMAGE_BYTES = 10 * 1024 * 1024
ALLOWED_IMAGE_MIMES = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif"})


class PrivacyBoundaryError(ValueError):
    """Raised when private or temporary data attempts to cross into cloud embedding APIs."""


@dataclass(frozen=True)
class EmbeddingHit:
    """Single vector similarity match scoped strictly to one embedding_space_id."""

    fact_id: str
    score: float
    embedding_space_id: str
    modality: str = "text"
    content_preview: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class IndexResult:
    """Structured result for multimodal fact/image indexing."""

    fact_id: str
    indexed: bool
    embedding_space_id: str
    modality: str = "text"
    reason: Optional[str] = None
    fallback_available: bool = True


@dataclass
class EmbeddingSearchResult:
    """Search outcome indicating whether vector recall succeeded or degraded to FTS5/PPR."""

    hits: List[EmbeddingHit]
    embedding_space_id: str
    used_fallback: bool = False
    reason: Optional[str] = None


class EmbeddingClientProtocol(Protocol):
    """Unified interface for local embeddinggemma-2 and cloud gemini-embedding-2 clients."""

    space_id: str
    dimensions: int
    is_cloud: bool

    async def embed_text(
        self,
        text: str,
        *,
        task_type: str = "retrieval_document",
        vault_private: bool = False,
        temporary_chat: bool = False,
    ) -> List[float]: ...

    async def embed_image(
        self,
        image_bytes: bytes,
        *,
        caption: str = "",
        mime_type: str = "image/jpeg",
        vault_private: bool = False,
        temporary_chat: bool = False,
    ) -> List[float]: ...


def _validate_and_normalize_vector(vector: Sequence[float]) -> Tuple[List[float], bytes]:
    if not vector:
        raise ValueError("Embedding vector must not be empty")
    floats: List[float] = []
    sq_sum = 0.0
    for val in vector:
        fval = float(val)
        if not math.isfinite(fval):
            raise ValueError("Embedding vector contains NaN or Inf")
        floats.append(fval)
        sq_sum += fval * fval
    norm = math.sqrt(sq_sum)
    if norm > 0.0:
        floats = [v / norm for v in floats]
    blob = struct.pack(f"<{len(floats)}f", *floats)
    return floats, blob


def _validate_image_input(image_bytes: bytes, mime_type: str) -> None:
    if not image_bytes:
        raise ValueError("image_bytes must not be empty")
    if len(image_bytes) > MAX_IMAGE_BYTES:
        raise ValueError(f"image_bytes exceeds limit of {MAX_IMAGE_BYTES} bytes")
    if mime_type not in ALLOWED_IMAGE_MIMES:
        raise ValueError(f"Unsupported image mime_type: {mime_type}")


def _space_table_suffix(space_id: str) -> str:
    return hashlib.sha256(space_id.encode("utf-8")).hexdigest()[:16]


def _score_blob_rows(
    query_norm: Sequence[float],
    rows: Sequence[Tuple[str, str, str, int, bytes, str, str]],
    *,
    min_score: float,
    limit: int,
) -> List[EmbeddingHit]:
    q_dims = len(query_norm)
    q_arr = array("f", query_norm)
    hits: List[EmbeddingHit] = []
    for fact_id, space_id, modality, dims, blob, preview, meta_raw in rows:
        if dims != q_dims or len(blob) != q_dims * 4:
            continue
        vec = array("f")
        vec.frombytes(blob)
        dot = sum(a * b for a, b in zip(q_arr, vec))
        score = max(-1.0, min(1.0, float(dot)))
        if score < min_score:
            continue
        meta = json.loads(meta_raw or "{}")
        hits.append(
            EmbeddingHit(
                fact_id=fact_id,
                score=round(score, 6),
                embedding_space_id=space_id,
                modality=modality,
                content_preview=preview,
                metadata=meta if isinstance(meta, dict) else {},
            )
        )
    hits.sort(key=lambda h: (-h.score, h.fact_id))
    return hits[: max(1, int(limit))]


class EmbeddingGemma2Client:
    """Local multimodal google/embeddinggemma-2 client (unified 768-dim space)."""

    is_cloud = False

    def __init__(
        self,
        *,
        base_url: str = "http://127.0.0.1:8090/v1",
        model: str = "google/embeddinggemma-2",
        dimensions: int = 768,
        timeout_sec: float = 5.0,
        space_id: Optional[str] = None,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.dimensions = int(dimensions)
        self.space_id = (space_id or f"embeddinggemma-2:{self.dimensions}").strip()
        self.timeout_sec = float(timeout_sec)
        self._http_client = http_client

    def _embeddings_url(self) -> str:
        cleaned = self.base_url.rstrip("/")
        if cleaned.lower().endswith("/embeddings"):
            return cleaned
        return f"{cleaned}/embeddings"

    async def _post_embeddings(self, payload: Dict[str, Any]) -> List[float]:
        url = self._embeddings_url()
        if self._http_client is not None:
            resp = await self._http_client.post(url, json=payload, timeout=self.timeout_sec)
            resp.raise_for_status()
            return self._extract_vector(resp.json())
        timeout_cfg = httpx.Timeout(self.timeout_sec, connect=min(2.5, self.timeout_sec))
        async with httpx.AsyncClient(timeout=timeout_cfg) as client:
            resp = await client.post(url, json=payload)
            resp.raise_for_status()
            return self._extract_vector(resp.json())

    @staticmethod
    def _extract_vector(body: Dict[str, Any]) -> List[float]:
        data = body.get("data")
        if isinstance(data, list) and data:
            emb = data[0].get("embedding")
            if isinstance(emb, list) and emb:
                return [float(x) for x in emb]
        if isinstance(body.get("embeddings"), list) and body["embeddings"]:
            return [float(x) for x in body["embeddings"][0]]
        if isinstance(body.get("embedding"), list) and body["embedding"]:
            return [float(x) for x in body["embedding"]]
        raise ValueError("Embedding response did not contain a vector")

    async def embed_text(
        self,
        text: str,
        *,
        task_type: str = "retrieval_document",
        vault_private: bool = False,
        temporary_chat: bool = False,
    ) -> List[float]:
        if temporary_chat:
            raise PrivacyBoundaryError("Temporary Chat text must never be embedded")
        cleaned = (text or "").strip()
        if not cleaned:
            raise ValueError("Text to embed must not be empty")
        payload = {
            "model": self.model,
            "input": cleaned,
            "dimensions": self.dimensions,
            "task_type": task_type,
        }
        return await self._post_embeddings(payload)

    async def embed_image(
        self,
        image_bytes: bytes,
        *,
        caption: str = "",
        mime_type: str = "image/jpeg",
        vault_private: bool = False,
        temporary_chat: bool = False,
    ) -> List[float]:
        if temporary_chat:
            raise PrivacyBoundaryError("Temporary Chat image must never be embedded")
        _validate_image_input(image_bytes, mime_type)
        b64 = base64.b64encode(image_bytes).decode("ascii")
        parts: List[Dict[str, Any]] = [
            {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{b64}"}}
        ]
        if caption.strip():
            parts.insert(0, {"type": "text", "text": caption.strip()})
        payload = {
            "model": self.model,
            "input": parts,
            "dimensions": self.dimensions,
            "modality": "multimodal" if caption.strip() else "image",
        }
        return await self._post_embeddings(payload)


class GeminiEmbedding2Client:
    """Cloud gemini-embedding-2 client with strict vault_private & Temporary Chat guard."""

    is_cloud = True

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        base_url: str = "https://generativelanguage.googleapis.com/v1beta",
        model: str = "gemini-embedding-2-exp",
        dimensions: int = 768,
        timeout_sec: float = 8.0,
        space_id: Optional[str] = None,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.api_key = api_key if api_key is not None else os.getenv("GEMINI_API_KEY", "")
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.dimensions = int(dimensions)
        self.space_id = (space_id or f"gemini-embedding-2:{self.dimensions}").strip()
        self.timeout_sec = float(timeout_sec)
        self._http_client = http_client

    @staticmethod
    def _enforce_cloud_privacy(*, vault_private: bool, temporary_chat: bool) -> None:
        if temporary_chat:
            raise PrivacyBoundaryError("Temporary Chat content cannot be sent to cloud embeddings")
        if vault_private:
            raise PrivacyBoundaryError("vault_private content cannot be sent to cloud embeddings")

    async def _post_gemini(self, payload: Dict[str, Any]) -> List[float]:
        if not self.api_key:
            raise RuntimeError("GEMINI_API_KEY is not configured")
        url = f"{self.base_url}/models/{self.model}:embedContent"
        headers = {"x-goog-api-key": self.api_key, "Content-Type": "application/json"}
        if self._http_client is not None:
            resp = await self._http_client.post(
                url, json=payload, headers=headers, timeout=self.timeout_sec
            )
            resp.raise_for_status()
            return self._extract_values(resp.json())
        async with httpx.AsyncClient(timeout=self.timeout_sec) as client:
            resp = await client.post(url, json=payload, headers=headers)
            resp.raise_for_status()
            return self._extract_values(resp.json())

    @staticmethod
    def _extract_values(body: Dict[str, Any]) -> List[float]:
        emb = body.get("embedding") or {}
        values = emb.get("values")
        if isinstance(values, list) and values:
            return [float(x) for x in values]
        raise ValueError("Gemini embedding response missing embedding.values")

    async def embed_text(
        self,
        text: str,
        *,
        task_type: str = "RETRIEVAL_DOCUMENT",
        vault_private: bool = False,
        temporary_chat: bool = False,
    ) -> List[float]:
        self._enforce_cloud_privacy(vault_private=vault_private, temporary_chat=temporary_chat)
        cleaned = (text or "").strip()
        if not cleaned:
            raise ValueError("Text to embed must not be empty")
        payload = {
            "content": {"parts": [{"text": cleaned}]},
            "taskType": task_type.upper(),
            "outputDimensionality": self.dimensions,
        }
        return await self._post_gemini(payload)

    async def embed_image(
        self,
        image_bytes: bytes,
        *,
        caption: str = "",
        mime_type: str = "image/jpeg",
        vault_private: bool = False,
        temporary_chat: bool = False,
    ) -> List[float]:
        self._enforce_cloud_privacy(vault_private=vault_private, temporary_chat=temporary_chat)
        _validate_image_input(image_bytes, mime_type)
        b64 = base64.b64encode(image_bytes).decode("ascii")
        parts: List[Dict[str, Any]] = [
            {"inline_data": {"mime_type": mime_type, "data": b64}}
        ]
        if caption.strip():
            parts.insert(0, {"text": caption.strip()})
        payload = {
            "content": {"parts": parts},
            "outputDimensionality": self.dimensions,
        }
        return await self._post_gemini(payload)


class EmbeddingStore:
    """SQLite vector store strictly partitioned by embedding_space_id.

    Uses sqlite-vec when available and loadable, falling back cleanly to
    unit-normalized float32 SQLite BLOB cosine search offline.
    """

    def __init__(
        self,
        db_path: Union[str, Path],
        active_space_id: str = LOCAL_EMBEDDING_SPACE_ID,
    ) -> None:
        if not active_space_id or not active_space_id.strip():
            raise ValueError("active_space_id must be a non-empty string")
        self.db_path = Path(db_path)
        self.active_space_id = active_space_id.strip()
        self._db_mgr: Optional[SQLiteConnectionManager] = None
        self._initialized = False
        self.backend_mode = "sqlite_blob"
        self._sqlite_vec_loaded = False
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="emb-score")

    async def initialize(self) -> None:
        """Initialize fact_embeddings schema and probe optional sqlite-vec extension."""
        if self._initialized:
            return
        self._db_mgr = SQLiteConnectionManager.for_path(self.db_path)
        conn = await self._db_mgr.acquire()
        await self._try_load_sqlite_vec(conn)
        async with self._db_mgr.write_transaction() as tx:
            await tx.execute(
                """
                CREATE TABLE IF NOT EXISTS fact_embeddings (
                    fact_id TEXT NOT NULL,
                    embedding_space_id TEXT NOT NULL,
                    modality TEXT NOT NULL DEFAULT 'text',
                    dims INTEGER NOT NULL,
                    vector_blob BLOB NOT NULL,
                    content_preview TEXT NOT NULL DEFAULT '',
                    vault_private INTEGER NOT NULL DEFAULT 0,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (fact_id, embedding_space_id, modality)
                )
                """
            )
            await tx.execute(
                "CREATE INDEX IF NOT EXISTS idx_fact_embeddings_space "
                "ON fact_embeddings(embedding_space_id, vault_private)"
            )
        self._initialized = True

    async def _try_load_sqlite_vec(self, conn: Any) -> None:
        if not SQLITE_VEC_AVAILABLE or sqlite_vec is None:
            self.backend_mode = "sqlite_blob"
            return
        try:
            await conn.enable_load_extension(True)
            load_path = sqlite_vec.loadable_path()
            await conn.load_extension(load_path)
            await conn.enable_load_extension(False)
            self._sqlite_vec_loaded = True
            self.backend_mode = "sqlite_vec"
        except Exception as exc:
            logger.debug("sqlite-vec extension unavailable, using blob fallback: %s", exc)
            self._sqlite_vec_loaded = False
            self.backend_mode = "sqlite_blob"

    async def close(self) -> None:
        """Release shared SQLite connection and scoring executor."""
        self._executor.shutdown(wait=False)
        if self._db_mgr is not None:
            await self._db_mgr.release()
            self._db_mgr = None
        self._initialized = False

    def _ensure_ready(self) -> SQLiteConnectionManager:
        if not self._initialized or self._db_mgr is None:
            raise RuntimeError("EmbeddingStore.initialize() must be awaited before use")
        return self._db_mgr

    async def upsert(
        self,
        fact_id: str,
        vector: Sequence[float],
        *,
        space_id: Optional[str] = None,
        modality: str = "text",
        content_preview: str = "",
        vault_private: bool = False,
        temporary_chat: bool = False,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Insert or update a normalized vector under an explicit embedding_space_id."""
        mgr = self._ensure_ready()
        if temporary_chat:
            return False
        if not fact_id or not str(fact_id).strip():
            raise ValueError("fact_id must be non-empty")
        target_space = (space_id or self.active_space_id).strip()
        if not target_space:
            raise ValueError("embedding_space_id must be non-empty")

        norm_vec, blob = _validate_and_normalize_vector(vector)
        now_iso = local_now().isoformat()
        meta_json = json.dumps(metadata or {}, ensure_ascii=False)

        async with mgr.write_transaction() as tx:
            await tx.execute(
                """
                INSERT INTO fact_embeddings (
                    fact_id, embedding_space_id, modality, dims, vector_blob,
                    content_preview, vault_private, metadata_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(fact_id, embedding_space_id, modality) DO UPDATE SET
                    dims = excluded.dims,
                    vector_blob = excluded.vector_blob,
                    content_preview = excluded.content_preview,
                    vault_private = excluded.vault_private,
                    metadata_json = excluded.metadata_json,
                    updated_at = excluded.updated_at
                """,
                (
                    fact_id,
                    target_space,
                    modality,
                    len(norm_vec),
                    blob,
                    (content_preview or "")[:300],
                    1 if vault_private else 0,
                    meta_json,
                    now_iso,
                ),
            )
            if self._sqlite_vec_loaded:
                await self._sync_sqlite_vec_row(tx, target_space, fact_id, modality, len(norm_vec), blob)
        return True

    async def _sync_sqlite_vec_row(
        self,
        tx: Any,
        space_id: str,
        fact_id: str,
        modality: str,
        dims: int,
        blob: bytes,
    ) -> None:
        table_name = f"fact_vec_{_space_table_suffix(space_id)}_{dims}"
        key = f"{fact_id}::{modality}"
        try:
            await tx.execute(
                f"CREATE VIRTUAL TABLE IF NOT EXISTS {table_name} "
                f"USING vec0(item_key TEXT PRIMARY KEY, embedding float[{dims}])"
            )
            await tx.execute(f"DELETE FROM {table_name} WHERE item_key = ?", (key,))
            await tx.execute(
                f"INSERT INTO {table_name}(item_key, embedding) VALUES (?, ?)",
                (key, blob),
            )
        except Exception as exc:
            logger.debug("sqlite-vec sync skipped for %s: %s", space_id, exc)

    async def search(
        self,
        query_vector: Sequence[float],
        *,
        limit: int = 8,
        space_id: Optional[str] = None,
        modality: Optional[str] = None,
        min_score: float = -1.0,
        include_vault_private: bool = False,
    ) -> List[EmbeddingHit]:
        """Search strictly inside a single embedding_space_id (never cross-space)."""
        mgr = self._ensure_ready()
        target_space = (space_id or self.active_space_id).strip()
        norm_query, _ = _validate_and_normalize_vector(query_vector)

        conn = mgr.connection
        if conn is None:
            conn = await mgr.acquire()

        clauses = ["embedding_space_id = ?", "dims = ?"]
        params: List[Any] = [target_space, len(norm_query)]
        if not include_vault_private:
            clauses.append("vault_private = 0")
        if modality is not None:
            clauses.append("modality = ?")
            params.append(modality)

        sql = (
            "SELECT fact_id, embedding_space_id, modality, dims, vector_blob, "
            "content_preview, metadata_json FROM fact_embeddings WHERE "
            + " AND ".join(clauses)
        )
        cursor = await conn.execute(sql, tuple(params))
        raw_rows = await cursor.fetchall()
        if not raw_rows:
            return []

        tuples = [
            (
                str(r["fact_id"]),
                str(r["embedding_space_id"]),
                str(r["modality"]),
                int(r["dims"]),
                bytes(r["vector_blob"]),
                str(r["content_preview"]),
                str(r["metadata_json"]),
            )
            for r in raw_rows
        ]
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._executor,
            lambda: _score_blob_rows(
                norm_query, tuples, min_score=min_score, limit=limit
            ),
        )

    async def delete(
        self, fact_id: str, *, space_id: Optional[str] = None
    ) -> int:
        """Remove embeddings for a deleted or retracted fact."""
        mgr = self._ensure_ready()
        async with mgr.write_transaction() as tx:
            if space_id is None:
                cur = await tx.execute(
                    "DELETE FROM fact_embeddings WHERE fact_id = ?", (fact_id,)
                )
            else:
                cur = await tx.execute(
                    "DELETE FROM fact_embeddings WHERE fact_id = ? AND embedding_space_id = ?",
                    (fact_id, space_id),
                )
            return int(cur.rowcount or 0)

    async def set_vault_private(self, fact_id: str, vault_private: bool = True) -> int:
        """Update vault_private visibility flag across all spaces for fact_id."""
        mgr = self._ensure_ready()
        async with mgr.write_transaction() as tx:
            cur = await tx.execute(
                "UPDATE fact_embeddings SET vault_private = ? WHERE fact_id = ?",
                (1 if vault_private else 0, fact_id),
            )
            return int(cur.rowcount or 0)

    async def list_spaces(self) -> Dict[str, int]:
        """Return vector counts grouped by embedding_space_id."""
        mgr = self._ensure_ready()
        conn = mgr.connection
        if conn is None:
            conn = await mgr.acquire()
        cur = await conn.execute(
            "SELECT embedding_space_id, COUNT(*) AS cnt FROM fact_embeddings "
            "GROUP BY embedding_space_id"
        )
        rows = await cur.fetchall()
        return {str(r["embedding_space_id"]): int(r["cnt"]) for r in rows}

    async def switch_active_space(self, new_space_id: str) -> Dict[str, Any]:
        """Switch active embedding_space_id without mixing vectors from prior spaces."""
        cleaned = (new_space_id or "").strip()
        if not cleaned:
            raise ValueError("new_space_id must be non-empty")
        previous = self.active_space_id
        self.active_space_id = cleaned
        counts = await self.list_spaces()
        active_count = counts.get(cleaned, 0)
        other_count = sum(v for k, v in counts.items() if k != cleaned)
        return {
            "previous_space_id": previous,
            "active_space_id": cleaned,
            "active_vectors": active_count,
            "other_space_vectors": other_count,
            "needs_reindex": active_count == 0 and other_count > 0,
        }


class EmbeddingService:
    """High-level multimodal embedder orchestrating active client + space-isolated store."""

    def __init__(
        self,
        store: EmbeddingStore,
        *,
        client: Optional[EmbeddingClientProtocol] = None,
        error_cooldown_sec: float = 60.0,
    ) -> None:
        self.store = store
        self.client = client
        self.error_cooldown_sec = max(0.0, float(error_cooldown_sec))
        self._cooldown_until: float = 0.0
        self._last_error: Optional[str] = None

    def _in_cooldown(self) -> bool:
        return self._cooldown_until > 0.0 and time.monotonic() < self._cooldown_until

    def _record_transient_failure(self, exc: Exception) -> None:
        self._last_error = str(exc)
        if isinstance(exc, (httpx.ConnectError, httpx.TimeoutException, httpx.NetworkError, OSError)):
            if self.error_cooldown_sec > 0.0:
                self._cooldown_until = time.monotonic() + self.error_cooldown_sec

    def _clear_cooldown(self) -> None:
        self._cooldown_until = 0.0
        self._last_error = None

    def reset_cooldown(self) -> None:
        """Clear connection-error backoff immediately (for manual health checks or tests)."""
        self._clear_cooldown()

    @property
    def active_space_id(self) -> str:
        if self.client is not None:
            return self.client.space_id
        return self.store.active_space_id

    async def index_fact(
        self,
        fact_id: str,
        text: str = "",
        *,
        image_bytes: Optional[bytes] = None,
        mime_type: str = "image/jpeg",
        vault_private: bool = False,
        temporary_chat: bool = False,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> IndexResult:
        """Index text and/or image into the active isolated vector space."""
        space_id = self.active_space_id
        modality = "multimodal" if (image_bytes and text.strip()) else ("image" if image_bytes else "text")
        if temporary_chat:
            return IndexResult(
                fact_id=fact_id,
                indexed=False,
                embedding_space_id=space_id,
                modality=modality,
                reason="temporary_chat",
            )
        if self.client is None:
            return IndexResult(
                fact_id=fact_id,
                indexed=False,
                embedding_space_id=space_id,
                modality=modality,
                reason="embedder_unavailable",
            )
        if vault_private and getattr(self.client, "is_cloud", False):
            return IndexResult(
                fact_id=fact_id,
                indexed=False,
                embedding_space_id=space_id,
                modality=modality,
                reason="vault_private_cloud_blocked",
            )
        if self._in_cooldown():
            return IndexResult(
                fact_id=fact_id,
                indexed=False,
                embedding_space_id=space_id,
                modality=modality,
                reason="embedder_cooldown",
            )

        try:
            if image_bytes is not None:
                vec = await self.client.embed_image(
                    image_bytes,
                    caption=text,
                    mime_type=mime_type,
                    vault_private=vault_private,
                    temporary_chat=temporary_chat,
                )
            else:
                vec = await self.client.embed_text(
                    text,
                    task_type="retrieval_document",
                    vault_private=vault_private,
                    temporary_chat=temporary_chat,
                )
        except PrivacyBoundaryError:
            raise
        except Exception as exc:
            self._record_transient_failure(exc)
            logger.warning("Embedding client unavailable for %s: %s", fact_id, exc)
            return IndexResult(
                fact_id=fact_id,
                indexed=False,
                embedding_space_id=space_id,
                modality=modality,
                reason=f"embedder_unavailable: {exc}",
            )

        self._clear_cooldown()
        await self.store.upsert(
            fact_id,
            vec,
            space_id=space_id,
            modality=modality,
            content_preview=text[:240],
            vault_private=vault_private,
            temporary_chat=temporary_chat,
            metadata=metadata,
        )
        return IndexResult(
            fact_id=fact_id,
            indexed=True,
            embedding_space_id=space_id,
            modality=modality,
        )

    async def embed_query(
        self,
        query: str,
        *,
        image_bytes: Optional[bytes] = None,
        mime_type: str = "image/jpeg",
    ) -> Optional[List[float]]:
        """Encode a query into the active space, returning None on outage for FTS5/PPR fallback."""
        if self.client is None or self._in_cooldown():
            return None
        try:
            if image_bytes is not None:
                vec = await self.client.embed_image(
                    image_bytes, caption=query, mime_type=mime_type
                )
                self._clear_cooldown()
                return vec
            if not (query or "").strip():
                return None
            vec = await self.client.embed_text(query, task_type="retrieval_query")
            self._clear_cooldown()
            return vec
        except Exception as exc:
            self._record_transient_failure(exc)
            logger.warning("Query embedding degraded to FTS5/PPR fallback: %s", exc)
            return None

    async def search(
        self,
        query: str,
        *,
        image_bytes: Optional[bytes] = None,
        mime_type: str = "image/jpeg",
        limit: int = 8,
    ) -> EmbeddingSearchResult:
        """Search active vector space; signals used_fallback=True when unavailable or empty."""
        space_id = self.active_space_id
        q_vec = await self.embed_query(query, image_bytes=image_bytes, mime_type=mime_type)
        if q_vec is None:
            return EmbeddingSearchResult(
                hits=[],
                embedding_space_id=space_id,
                used_fallback=True,
                reason="embedder_unavailable",
            )
        hits = await self.store.search(q_vec, limit=limit, space_id=space_id)
        if not hits:
            return EmbeddingSearchResult(
                hits=[],
                embedding_space_id=space_id,
                used_fallback=True,
                reason="active_space_empty",
            )
        return EmbeddingSearchResult(
            hits=hits,
            embedding_space_id=space_id,
            used_fallback=False,
        )


__all__ = [
    "LOCAL_EMBEDDING_SPACE_ID",
    "CLOUD_EMBEDDING_SPACE_ID",
    "SQLITE_VEC_AVAILABLE",
    "PrivacyBoundaryError",
    "EmbeddingHit",
    "IndexResult",
    "EmbeddingSearchResult",
    "EmbeddingClientProtocol",
    "EmbeddingGemma2Client",
    "GeminiEmbedding2Client",
    "EmbeddingStore",
    "EmbeddingService",
]
