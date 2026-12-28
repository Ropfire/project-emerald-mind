"""Fast (<5ms) 2-hop Personalized PageRank and HybridMemoryRetriever."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import re
import time
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

from backend.memory.embedding_service import EmbeddingService, EmbeddingStore
from backend.memory.graphiti_service import GraphitiService
from backend.storage.sqlite_manager import SQLiteConnectionManager

logger = logging.getLogger("monika.memory.ppr")

_TOKEN_RE = re.compile(r"[0-9A-Za-z\u0400-\u04FF][0-9A-Za-z\u0400-\u04FF_-]{1,}")
_FTS_SANITIZE_RE = re.compile(r"[^0-9A-Za-z\u0400-\u04FF\s]+")
_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "have", "about",
    "что", "это", "как", "для", "про", "при", "или", "если", "есть",
    "был", "была", "были", "очень", "меня", "тебя", "мне", "тебе",
})


def _tokenize(text: str) -> List[str]:
    out: List[str] = []
    seen: Set[str] = set()
    for tok in _TOKEN_RE.findall((text or "").lower()):
        if len(tok) < 2 or tok in _STOPWORDS or tok in seen:
            continue
        seen.add(tok)
        out.append(tok)
    return out


def _stem(token: str) -> str:
    if len(token) >= 7:
        return token[:6]
    if len(token) >= 5:
        return token[:4]
    return token


_CLOSED_EVENT_STATES = frozenset({"completed", "cancelled", "expired"})


def _is_expired_valid_to(valid_to: Any, *, now_utc: Optional[datetime] = None) -> bool:
    if valid_to is None:
        return False
    raw = str(valid_to).strip()
    if not raw:
        return False
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return True
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    ref = now_utc or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    return dt <= ref


def _is_fact_row_eligible(row_map: Dict[str, Any], *, now_utc: Optional[datetime] = None) -> bool:
    status = str(row_map.get("status") or "active").strip().lower()
    if status != "active":
        return False
    q_status = str(row_map.get("quarantine_status") or "active").strip().lower()
    if q_status != "active":
        return False
    if bool(row_map.get("vault_private") or 0):
        return False
    event_state = str(row_map.get("event_state") or "none").strip().lower()
    if event_state in _CLOSED_EVENT_STATES:
        return False
    if _is_expired_valid_to(row_map.get("valid_to"), now_utc=now_utc):
        return False
    return True


def _parse_json_list(raw: Any) -> List[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            loaded = json.loads(text)
            if isinstance(loaded, list):
                return [str(x).strip() for x in loaded if str(x).strip()]
        except ValueError:
            return [part.strip() for part in text.split(",") if part.strip()]
    return []


@dataclass(frozen=True)
class PPRHit:
    """Associative fact hit produced by 2-hop Personalized PageRank."""

    fact_id: str
    content: str
    score: float
    hops: int
    matched_entities: List[str] = field(default_factory=list)
    latency_ms: float = 0.0


@dataclass
class MemoryHit:
    """Unified hybrid memory retrieval hit returned to PromptAssembler / TurnEngine."""

    fact_id: str
    content: str
    score: float
    sources: List[str] = field(default_factory=list)
    source_scores: Dict[str, float] = field(default_factory=dict)
    valid_from: Optional[str] = None
    valid_to: Optional[str] = None
    embedding_space_id: Optional[str] = None
    hops: int = 0
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class _FactRecord:
    fact_id: str
    content: str
    keywords: List[str] = field(default_factory=list)
    entities: List[str] = field(default_factory=list)
    linked_ids: List[str] = field(default_factory=list)
    valid_from: Optional[str] = None
    valid_to: Optional[str] = None
    vault_private: bool = False
    active: bool = True
    metadata: Dict[str, Any] = field(default_factory=dict)


class PPRRetriever:
    """In-RAM cached 2-hop Personalized PageRank retriever (<5ms query latency)."""

    def __init__(
        self,
        *,
        damping: float = 0.85,
        max_hops: int = 2,
        iterations: int = 3,
    ) -> None:
        self.damping = float(damping)
        self.max_hops = max(1, min(3, int(max_hops)))
        self.iterations = max(2, min(6, int(iterations)))
        self._facts: Dict[str, _FactRecord] = {}
        self._adj: Dict[str, Dict[str, float]] = defaultdict(dict)
        self._entity_to_facts: Dict[str, Set[str]] = defaultdict(set)
        self._token_to_nodes: Dict[str, Set[str]] = defaultdict(set)
        self._last_loaded_at: float = 0.0

    def clear(self) -> None:
        """Reset all in-RAM graph caches."""
        self._facts.clear()
        self._adj.clear()
        self._entity_to_facts.clear()
        self._token_to_nodes.clear()
        self._last_loaded_at = 0.0

    def _index_node_tokens(self, node_id: str, text: str) -> None:
        for tok in _tokenize(text):
            self._token_to_nodes[tok].add(node_id)
            self._token_to_nodes[_stem(tok)].add(node_id)

    def add_entity(self, canonical_name: str, *, aliases: Sequence[str] = ()) -> str:
        """Register an entity node and its lexical aliases in RAM."""
        norm = canonical_name.strip().lower()
        if not norm:
            return ""
        node_id = f"ent:{norm}"
        self._index_node_tokens(node_id, norm)
        for alias in aliases:
            if alias and alias.strip():
                self._index_node_tokens(node_id, alias)
        return node_id

    def add_edge(
        self,
        source_entity: str,
        target_entity: str,
        *,
        weight: float = 1.0,
        fact_id: Optional[str] = None,
    ) -> None:
        """Insert an undirected weighted entity-entity edge (and optional entity-fact link)."""
        src = self.add_entity(source_entity)
        dst = self.add_entity(target_entity)
        if not src or not dst or src == dst:
            return
        w = max(0.05, float(weight))
        self._adj[src][dst] = max(self._adj[src].get(dst, 0.0), w)
        self._adj[dst][src] = max(self._adj[dst].get(src, 0.0), w)
        if fact_id:
            self._entity_to_facts[src].add(fact_id)
            self._entity_to_facts[dst].add(fact_id)

    def add_fact(
        self,
        fact_id: str,
        content: str,
        *,
        entities: Sequence[str] = (),
        keywords: Sequence[str] = (),
        linked_ids: Sequence[str] = (),
        valid_from: Optional[str] = None,
        valid_to: Optional[str] = None,
        vault_private: bool = False,
        active: bool = True,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Register a fact node, entity links, and Zettel neighbor links."""
        if not fact_id or not content:
            return
        rec = _FactRecord(
            fact_id=fact_id,
            content=content,
            keywords=[k.strip().lower() for k in keywords if k and k.strip()],
            entities=[e.strip().lower() for e in entities if e and e.strip()],
            linked_ids=[lid.strip() for lid in linked_ids if lid and lid.strip()],
            valid_from=valid_from,
            valid_to=valid_to,
            vault_private=vault_private,
            active=active,
            metadata=dict(metadata or {}),
        )
        self._facts[fact_id] = rec
        if not active or vault_private:
            return

        fact_node = f"fact:{fact_id}"
        for kw in rec.keywords:
            self._index_node_tokens(fact_node, kw)
        for ent in rec.entities:
            ent_node = self.add_entity(ent)
            if ent_node:
                self._entity_to_facts[ent_node].add(fact_id)
                self._adj[ent_node][fact_node] = max(self._adj[ent_node].get(fact_node, 0.0), 0.9)
                self._adj[fact_node][ent_node] = max(self._adj[fact_node].get(ent_node, 0.0), 0.9)
        for linked_id in rec.linked_ids:
            other_node = f"fact:{linked_id}"
            self._adj[fact_node][other_node] = max(self._adj[fact_node].get(other_node, 0.0), 0.8)
            self._adj[other_node][fact_node] = max(self._adj[other_node].get(fact_node, 0.0), 0.8)

    async def refresh_from_sqlite(self, db_path: Union[str, Path]) -> int:
        """Populate RAM graph cache from SQLite facts, entities, entity_edges, and graphiti_edges."""
        mgr = SQLiteConnectionManager.for_path(db_path)
        conn = await mgr.acquire()
        try:
            self.clear()
            cur = await conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            tables = {str(r["name"]) for r in await cur.fetchall()}

            if "facts" in tables:
                await self._load_facts_table(conn)
            if "entities" in tables:
                await self._load_entities_table(conn)
            if "entity_edges" in tables:
                await self._load_entity_edges_table(conn)
            if "graphiti_edges" in tables:
                await self._load_graphiti_edges_table(conn)

            self._last_loaded_at = time.monotonic()
            return len(self._facts)
        finally:
            await mgr.release()

    async def _load_facts_table(self, conn: Any) -> None:
        info = await (await conn.execute("PRAGMA table_info(facts)")).fetchall()
        cols = {str(r["name"]) for r in info}
        if "id" not in cols or "content" not in cols:
            return
        select_cols = [c for c in (
            "id", "content", "status", "quarantine_status", "vault_private",
            "event_state", "cue", "tags", "tags_json", "entities", "entities_json",
            "keywords_json", "linked_ids_json", "valid_from", "valid_to",
        ) if c in cols]
        now_utc = datetime.now(timezone.utc)
        rows = await (await conn.execute(f"SELECT {', '.join(select_cols)} FROM facts")).fetchall()
        for row in rows:
            row_map = dict(row)
            vault_private = bool(row_map.get("vault_private") or 0)
            active = _is_fact_row_eligible(row_map, now_utc=now_utc)
            entities = _parse_json_list(row_map.get("entities_json") or row_map.get("entities"))
            keywords = _parse_json_list(row_map.get("keywords_json"))
            keywords.extend(_parse_json_list(row_map.get("tags_json") or row_map.get("tags")))
            if row_map.get("cue"):
                keywords.append(str(row_map["cue"]))
            linked = _parse_json_list(row_map.get("linked_ids_json"))
            self.add_fact(
                str(row_map["id"]),
                str(row_map["content"]),
                entities=entities,
                keywords=keywords,
                linked_ids=linked,
                valid_from=row_map.get("valid_from"),
                valid_to=row_map.get("valid_to"),
                vault_private=vault_private,
                active=active,
            )

    async def _load_entities_table(self, conn: Any) -> None:
        info = await (await conn.execute("PRAGMA table_info(entities)")).fetchall()
        cols = {str(r["name"]) for r in info}
        if "canonical_name" not in cols:
            return
        alias_col = "aliases_json" if "aliases_json" in cols else ("aliases" if "aliases" in cols else None)
        display_col = "display_name" if "display_name" in cols else None
        fields = ["canonical_name"]
        if display_col:
            fields.append(display_col)
        if alias_col:
            fields.append(alias_col)
        rows = await (await conn.execute(f"SELECT {', '.join(fields)} FROM entities")).fetchall()
        for row in rows:
            row_map = dict(row)
            aliases = _parse_json_list(row_map.get(alias_col)) if alias_col else []
            if display_col and row_map.get(display_col):
                aliases.append(str(row_map[display_col]))
            self.add_entity(str(row_map["canonical_name"]), aliases=aliases)

    async def _load_entity_edges_table(self, conn: Any) -> None:
        info = await (await conn.execute("PRAGMA table_info(entity_edges)")).fetchall()
        cols = {str(r["name"]) for r in info}
        now_utc = datetime.now(timezone.utc)

        rows: List[Any] = []
        if {"source_entity", "target_entity"}.issubset(cols):
            fields = [c for c in ("source_entity", "target_entity", "fact_id", "weight", "valid_to") if c in cols]
            rows = await (await conn.execute(f"SELECT {', '.join(fields)} FROM entity_edges")).fetchall()
        elif {"source_entity_id", "target_entity_id"}.issubset(cols):
            ent_info = await (await conn.execute("PRAGMA table_info(entities)")).fetchall()
            ent_cols = {str(r["name"]) for r in ent_info}
            if "id" not in ent_cols or "canonical_name" not in ent_cols:
                return
            src_expr = (
                "COALESCE(NULLIF(se.canonical_name, ''), se.display_name)"
                if "display_name" in ent_cols
                else "se.canonical_name"
            )
            tgt_expr = (
                "COALESCE(NULLIF(te.canonical_name, ''), te.display_name)"
                if "display_name" in ent_cols
                else "te.canonical_name"
            )
            select_parts = [
                f"{src_expr} AS source_entity",
                f"{tgt_expr} AS target_entity",
            ]
            for opt_col in ("fact_id", "weight", "valid_to"):
                if opt_col in cols:
                    select_parts.append(f"e.{opt_col} AS {opt_col}")
            rows = await (
                await conn.execute(
                    f"""
                    SELECT {', '.join(select_parts)}
                    FROM entity_edges e
                    JOIN entities se ON se.id = e.source_entity_id
                    JOIN entities te ON te.id = e.target_entity_id
                    """
                )
            ).fetchall()
        else:
            return

        for row in rows:
            row_map = dict(row)
            if _is_expired_valid_to(row_map.get("valid_to"), now_utc=now_utc):
                continue
            src = str(row_map.get("source_entity") or "").strip()
            dst = str(row_map.get("target_entity") or "").strip()
            if not src or not dst:
                continue
            fid = str(row_map["fact_id"]).strip() if row_map.get("fact_id") else None
            if fid and fid in self._facts:
                rec = self._facts[fid]
                if not rec.active or rec.vault_private or _is_expired_valid_to(rec.valid_to, now_utc=now_utc):
                    continue
            self.add_edge(
                src,
                dst,
                weight=float(row_map.get("weight") or 1.0),
                fact_id=fid,
            )

    async def _load_graphiti_edges_table(self, conn: Any) -> None:
        now_utc = datetime.now(timezone.utc)
        rows = await (
            await conn.execute(
                """
                SELECT fact_id, source_entity, target_entity, fact_text, confidence, valid_from, valid_to
                FROM graphiti_edges
                WHERE invalidated_at IS NULL
                """
            )
        ).fetchall()
        for row in rows:
            if _is_expired_valid_to(row["valid_to"], now_utc=now_utc):
                continue
            fid = str(row["fact_id"] or "")
            if fid and fid in self._facts:
                rec = self._facts[fid]
                if not rec.active or rec.vault_private or _is_expired_valid_to(rec.valid_to, now_utc=now_utc):
                    continue
            elif fid:
                self.add_fact(
                    fid,
                    str(row["fact_text"]),
                    entities=[str(row["source_entity"]), str(row["target_entity"])],
                    valid_from=row["valid_from"],
                    valid_to=row["valid_to"],
                )
            self.add_edge(
                str(row["source_entity"]),
                str(row["target_entity"]),
                weight=float(row["confidence"] or 0.85),
                fact_id=fid or None,
            )

    def retrieve(self, query: str, *, limit: int = 8) -> List[PPRHit]:
        """Run bounded 2-hop Personalized PageRank in RAM (<5ms typical)."""
        t0 = time.perf_counter()
        q_tokens = _tokenize(query)
        if not q_tokens:
            return []

        seeds: Dict[str, float] = defaultdict(float)
        for tok in q_tokens:
            for node in self._token_to_nodes.get(tok, ()):
                seeds[node] += 1.0
            st = _stem(tok)
            if st != tok:
                for node in self._token_to_nodes.get(st, ()):
                    seeds[node] += 0.65
        if not seeds:
            return []

        total_seed = sum(seeds.values())
        personalization = {node: val / total_seed for node, val in seeds.items()}

        # Restrict propagation strictly to the 2-hop neighborhood around seed nodes.
        hop_distance: Dict[str, int] = {node: 0 for node in personalization}
        frontier: Set[str] = set(personalization.keys())
        for hop in range(1, self.max_hops + 1):
            next_frontier: Set[str] = set()
            for node in frontier:
                for nbr in self._adj.get(node, ()):
                    if nbr not in hop_distance:
                        hop_distance[nbr] = hop
                        next_frontier.add(nbr)
            frontier = next_frontier
            if not frontier:
                break

        scores: Dict[str, float] = dict(personalization)
        alpha = 1.0 - self.damping
        for _ in range(self.iterations):
            next_scores: Dict[str, float] = {
                node: alpha * weight for node, weight in personalization.items()
            }
            for node, mass in scores.items():
                if mass <= 1e-9:
                    continue
                neighbors = self._adj.get(node)
                if not neighbors:
                    continue
                valid_nbrs = [(n, w) for n, w in neighbors.items() if n in hop_distance]
                if not valid_nbrs:
                    continue
                w_sum = sum(w for _, w in valid_nbrs)
                if w_sum <= 0.0:
                    continue
                share = self.damping * mass / w_sum
                for nbr, weight in valid_nbrs:
                    next_scores[nbr] = next_scores.get(nbr, 0.0) + share * weight
            scores = next_scores

        fact_scores: Dict[str, float] = defaultdict(float)
        fact_hops: Dict[str, int] = {}
        fact_entities: Dict[str, List[str]] = defaultdict(list)
        now_utc = datetime.now(timezone.utc)

        for node, mass in scores.items():
            if node.startswith("fact:"):
                fid = node[5:]
                rec = self._facts.get(fid)
                if rec and rec.active and not rec.vault_private and not _is_expired_valid_to(rec.valid_to, now_utc=now_utc):
                    fact_scores[fid] += mass
                    fact_hops[fid] = min(fact_hops.get(fid, 99), hop_distance.get(node, 1))
            elif node.startswith("ent:"):
                ent_name = node[4:]
                hop = hop_distance.get(node, 1)
                for fid in self._entity_to_facts.get(node, ()):
                    rec = self._facts.get(fid)
                    if rec and rec.active and not rec.vault_private and not _is_expired_valid_to(rec.valid_to, now_utc=now_utc):
                        fact_scores[fid] += mass
                        fact_hops[fid] = min(fact_hops.get(fid, 99), hop)
                        if ent_name not in fact_entities[fid]:
                            fact_entities[fid].append(ent_name)

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        hits = [
            PPRHit(
                fact_id=fid,
                content=self._facts[fid].content,
                score=round(sc, 6),
                hops=fact_hops.get(fid, 1),
                matched_entities=fact_entities.get(fid, [])[:5],
                latency_ms=round(elapsed_ms, 3),
            )
            for fid, sc in fact_scores.items()
            if sc > 0.0
        ]
        hits.sort(key=lambda h: (-h.score, h.hops, h.fact_id))
        return hits[: max(1, int(limit))]


class HybridMemoryRetriever:
    """Combines Graphiti bitemporal + space-isolated vectors + FTS5/Zettel + 2-hop PPR."""

    def __init__(
        self,
        *,
        db_path: Optional[Union[str, Path]] = None,
        graphiti_service: Optional[GraphitiService] = None,
        embedding_service: Optional[EmbeddingService] = None,
        embedding_store: Optional[EmbeddingStore] = None,
        ppr_retriever: Optional[PPRRetriever] = None,
        rrf_k: int = 60,
    ) -> None:
        self.db_path = Path(db_path) if db_path is not None else None
        self.graphiti_service = graphiti_service
        self.embedding_service = embedding_service
        self.embedding_store = embedding_store or (
            embedding_service.store if embedding_service is not None else None
        )
        self.ppr_retriever = ppr_retriever or PPRRetriever()
        self.rrf_k = max(1, int(rrf_k))

    async def retrieve(
        self,
        query: str,
        image_bytes: Optional[bytes] = None,
        limit: int = 8,
    ) -> List[MemoryHit]:
        """Retrieve ranked MemoryHit items across Graphiti, vectors, FTS5, and 2-hop PPR."""
        cap = max(1, int(limit))
        per_source_limit = max(cap * 2, 12)

        graphiti_task = self._query_graphiti(query, per_source_limit)
        vector_task = self._query_vectors(query, image_bytes, per_source_limit)
        fts_task = self._query_fts5_and_zettel(query, per_source_limit)
        ppr_task = self._query_ppr(query, per_source_limit)

        graphiti_hits, vector_hits, fts_hits, ppr_hits = await asyncio.gather(
            graphiti_task, vector_task, fts_task, ppr_task
        )

        merged: Dict[str, MemoryHit] = {}
        weights = {
            "graphiti": 1.15,
            "vector": 1.10,
            "fts5": 1.00,
            "ppr": 0.95,
        }

        def _absorb(
            source_name: str,
            items: Sequence[Tuple[str, str, float, Dict[str, Any]]],
        ) -> None:
            w = weights[source_name]
            for rank, (fid, content, raw_score, extra) in enumerate(items, start=1):
                if not fid:
                    continue
                rrf_delta = w / float(self.rrf_k + rank)
                existing = merged.get(fid)
                if existing is None:
                    merged[fid] = MemoryHit(
                        fact_id=fid,
                        content=content,
                        score=rrf_delta,
                        sources=[source_name],
                        source_scores={source_name: round(raw_score, 6)},
                        valid_from=extra.get("valid_from"),
                        valid_to=extra.get("valid_to"),
                        embedding_space_id=extra.get("embedding_space_id"),
                        hops=int(extra.get("hops", 0)),
                        metadata=dict(extra.get("metadata") or {}),
                    )
                else:
                    existing.score += rrf_delta
                    if source_name not in existing.sources:
                        existing.sources.append(source_name)
                    existing.source_scores[source_name] = round(raw_score, 6)
                    if not existing.content and content:
                        existing.content = content
                    if existing.valid_from is None and extra.get("valid_from"):
                        existing.valid_from = extra["valid_from"]
                    if existing.embedding_space_id is None and extra.get("embedding_space_id"):
                        existing.embedding_space_id = extra["embedding_space_id"]
                    if extra.get("hops") and (existing.hops == 0 or extra["hops"] < existing.hops):
                        existing.hops = int(extra["hops"])

        _absorb("graphiti", graphiti_hits)
        _absorb("vector", vector_hits)
        _absorb("fts5", fts_hits)
        _absorb("ppr", ppr_hits)

        if self.db_path is not None and merged:
            await self._hydrate_and_filter_private(merged)

        ranked = sorted(merged.values(), key=lambda h: (-h.score, h.fact_id))
        for hit in ranked:
            hit.score = round(hit.score, 6)
        return ranked[:cap]

    async def _query_graphiti(
        self, query: str, limit: int
    ) -> List[Tuple[str, str, float, Dict[str, Any]]]:
        if self.graphiti_service is None or not (query or "").strip():
            return []
        try:
            edges = await self.graphiti_service.query_bitemporal(query, limit=limit)
        except Exception as exc:
            logger.warning("HybridMemoryRetriever Graphiti branch degraded: %s", exc)
            return []
        out: List[Tuple[str, str, float, Dict[str, Any]]] = []
        seen: Set[str] = set()
        for edge in edges:
            fid = edge.fact_id or edge.edge_id
            if fid in seen:
                continue
            seen.add(fid)
            out.append((
                fid,
                edge.fact_text,
                edge.score,
                {"valid_from": edge.valid_from, "valid_to": edge.valid_to},
            ))
        return out

    async def _query_vectors(
        self, query: str, image_bytes: Optional[bytes], limit: int
    ) -> List[Tuple[str, str, float, Dict[str, Any]]]:
        if self.embedding_service is None:
            return []
        try:
            res = await self.embedding_service.search(
                query, image_bytes=image_bytes, limit=limit
            )
        except Exception as exc:
            logger.warning("HybridMemoryRetriever vector branch degraded: %s", exc)
            return []
        return [
            (
                h.fact_id,
                h.content_preview,
                h.score,
                {"embedding_space_id": h.embedding_space_id, "metadata": h.metadata},
            )
            for h in res.hits
        ]

    async def _query_ppr(
        self, query: str, limit: int
    ) -> List[Tuple[str, str, float, Dict[str, Any]]]:
        if not (query or "").strip():
            return []
        if self.db_path is not None and self.ppr_retriever._last_loaded_at == 0.0:
            try:
                await self.ppr_retriever.refresh_from_sqlite(self.db_path)
            except Exception as exc:
                logger.warning("HybridMemoryRetriever PPR refresh degraded: %s", exc)
                return []
        hits = self.ppr_retriever.retrieve(query, limit=limit)
        return [
            (
                h.fact_id,
                h.content,
                h.score,
                {"hops": h.hops, "metadata": {"matched_entities": h.matched_entities}},
            )
            for h in hits
        ]

    async def _query_fts5_and_zettel(
        self, query: str, limit: int
    ) -> List[Tuple[str, str, float, Dict[str, Any]]]:
        if self.db_path is None or not (query or "").strip():
            return []
        tokens = _tokenize(query)
        if not tokens:
            return []
        mgr = SQLiteConnectionManager.for_path(self.db_path)
        conn = await mgr.acquire()
        try:
            cur = await conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            tables = {str(r["name"]) for r in await cur.fetchall()}
            if "facts" not in tables:
                return []

            info = await (await conn.execute("PRAGMA table_info(facts)")).fetchall()
            cols = {str(r["name"]) for r in info}
            now_utc = datetime.now(timezone.utc)
            active_where = ["1=1"]
            if "status" in cols:
                active_where.append("COALESCE(f.status, 'active') = 'active'")
            if "quarantine_status" in cols:
                active_where.append("COALESCE(f.quarantine_status, 'active') = 'active'")
            if "vault_private" in cols:
                active_where.append("COALESCE(f.vault_private, 0) = 0")
            if "event_state" in cols:
                active_where.append(
                    "LOWER(COALESCE(f.event_state, 'none')) NOT IN ('completed', 'cancelled', 'expired')"
                )
            where_sql = " AND ".join(active_where)

            fts_hits = await self._try_fts5_facts(conn, tables, cols, tokens, where_sql, limit, now_utc=now_utc)
            if fts_hits:
                return fts_hits

            select_cols = [
                c for c in (
                    "id", "content", "status", "quarantine_status", "vault_private",
                    "event_state", "cue", "keywords_json", "valid_from", "valid_to",
                ) if c in cols
            ]
            qualified_cols = ", ".join(f"f.{c}" for c in select_cols)
            rows = await (
                await conn.execute(f"SELECT {qualified_cols} FROM facts f WHERE {where_sql} LIMIT 400")
            ).fetchall()
            scored: List[Tuple[str, str, float, Dict[str, Any]]] = []
            for row in rows:
                rmap = dict(row)
                if not _is_fact_row_eligible(rmap, now_utc=now_utc):
                    continue
                blob = " ".join(str(rmap.get(k) or "") for k in ("content", "cue", "keywords_json")).lower()
                hits = sum(1.0 if t in blob else (0.65 if _stem(t) in blob else 0.0) for t in tokens)
                if hits > 0.0:
                    scored.append((
                        str(rmap["id"]),
                        str(rmap["content"]),
                        hits / float(len(tokens)),
                        {"valid_from": rmap.get("valid_from"), "valid_to": rmap.get("valid_to")},
                    ))
            scored.sort(key=lambda item: (-item[2], item[0]))
            return scored[:limit]
        finally:
            await mgr.release()

    @staticmethod
    async def _try_fts5_facts(
        conn: Any,
        tables: Set[str],
        fact_cols: Set[str],
        tokens: Sequence[str],
        where_sql: str,
        limit: int,
        *,
        now_utc: Optional[datetime] = None,
    ) -> List[Tuple[str, str, float, Dict[str, Any]]]:
        if "facts_fts" not in tables:
            return []
        safe_terms = [
            _FTS_SANITIZE_RE.sub("", t).strip()
            for t in tokens[:8]
        ]
        safe_terms = [f'"{t}"*' for t in safe_terms if len(t) >= 2]
        if not safe_terms:
            return []
        fts_query = " OR ".join(safe_terms)
        try:
            fts_info = await (await conn.execute("PRAGMA table_info(facts_fts)")).fetchall()
            fts_cols = {str(r["name"]) for r in fts_info}
            join_clause = (
                "JOIN facts f ON f.id = facts_fts.fact_id"
                if "fact_id" in fts_cols
                else "JOIN facts f ON f.rowid = facts_fts.rowid"
            )
            extra_fields = [
                f"f.{c}" for c in ("status", "quarantine_status", "vault_private", "event_state", "valid_from", "valid_to")
                if c in fact_cols
            ]
            select_list = ", ".join(["f.id", "f.content", *extra_fields, "bm25(facts_fts) AS rank_score"])
            fetch_cap = max(limit * 3, 24)
            rows = await (
                await conn.execute(
                    f"""
                    SELECT {select_list}
                    FROM facts_fts
                    {join_clause}
                    WHERE facts_fts MATCH ? AND {where_sql}
                    ORDER BY rank_score ASC
                    LIMIT ?
                    """,
                    (fts_query, fetch_cap),
                )
            ).fetchall()
        except Exception as exc:
            logger.debug("FTS5 facts_fts lookup fell back to lexical scan: %s", exc)
            return []
        ref_now = now_utc or datetime.now(timezone.utc)
        out: List[Tuple[str, str, float, Dict[str, Any]]] = []
        seen_ids: Set[str] = set()
        for row in rows:
            rmap = dict(row)
            fid = str(rmap["id"])
            if fid in seen_ids or not _is_fact_row_eligible(rmap, now_utc=ref_now):
                continue
            seen_ids.add(fid)
            out.append((
                fid,
                str(rmap["content"]),
                1.0 / float(len(out) + 1),
                {"valid_from": rmap.get("valid_from"), "valid_to": rmap.get("valid_to")},
            ))
            if len(out) >= limit:
                break
        return out

    async def _hydrate_and_filter_private(self, merged: Dict[str, MemoryHit]) -> None:
        assert self.db_path is not None
        mgr = SQLiteConnectionManager.for_path(self.db_path)
        conn = await mgr.acquire()
        try:
            now_utc = datetime.now(timezone.utc)
            cur = await conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='facts'"
            )
            if await cur.fetchone() is None:
                for fid in [k for k, v in merged.items() if _is_expired_valid_to(v.valid_to, now_utc=now_utc)]:
                    merged.pop(fid, None)
                return
            info = await (await conn.execute("PRAGMA table_info(facts)")).fetchall()
            cols = {str(r["name"]) for r in info}
            fact_ids = list(merged.keys())
            placeholders = ", ".join("?" for _ in fact_ids)
            select_cols = [
                c for c in (
                    "id", "content", "status", "quarantine_status",
                    "vault_private", "event_state", "valid_from", "valid_to",
                ) if c in cols
            ]
            rows = await (
                await conn.execute(
                    f"SELECT {', '.join(select_cols)} FROM facts WHERE id IN ({placeholders})",
                    tuple(fact_ids),
                )
            ).fetchall()
            for row in rows:
                rmap = dict(row)
                fid = str(rmap["id"])
                if not _is_fact_row_eligible(rmap, now_utc=now_utc):
                    merged.pop(fid, None)
                    continue
                hit = merged.get(fid)
                if hit is not None:
                    if not hit.content:
                        hit.content = str(rmap["content"])
                    if hit.valid_from is None and rmap.get("valid_from"):
                        hit.valid_from = str(rmap["valid_from"])
                    if hit.valid_to is None and rmap.get("valid_to"):
                        hit.valid_to = str(rmap["valid_to"])
            for fid in [k for k, v in merged.items() if _is_expired_valid_to(v.valid_to, now_utc=now_utc)]:
                merged.pop(fid, None)
        finally:
            await mgr.release()


__all__ = [
    "PPRHit",
    "MemoryHit",
    "PPRRetriever",
    "HybridMemoryRetriever",
]
