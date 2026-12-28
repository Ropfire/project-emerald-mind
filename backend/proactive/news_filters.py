"""Zero-LLM news/feed sanitizer, anti-spoiler shield, 3-step SQLite dedup, taste scorer, and Tier C prompt fence."""
from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html import unescape
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import yaml

from backend.hygiene.prompt_fence import (
    FenceResult,
    TrustTier,
    detect_prompt_injection,
    fence_external_data,
    strip_mas_tags,
)
from backend.security.action_log import log_action
from backend.storage.sqlite_manager import SQLiteConnectionManager

logger = logging.getLogger("monika.proactive.filters")

_DEFAULT_TASTES_PATH = Path(__file__).resolve().parent / "data" / "monika_tastes.yaml"

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MD_LINK_RE = re.compile(r"\[([^\]]{1,120})\]\((?:https?|javascript|data):[^)]+\)", re.IGNORECASE)
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff\x00-\x08\x0b\x0c\x0e-\x1f]")
_UTM_KEYS = {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "fbclid", "gclid", "yclid", "ref", "si"}

_EXTRA_INJECTION_RE = re.compile(
    r"(?:выполни\s+команду|role[- ]?play\s+override|system\s+prompt|jailbreak|act\s+as\s+(?:root|admin|system)|</?system>|<\|im_start\|>)",
    re.IGNORECASE,
)

_CLICKBAIT_RE = re.compile(
    r"(?:шок[! ]|срочно\s+всем|разбогатеть|криптоскам|airdrop|ставк[иа]\s+на\s+спорт|казино|букмекер|100%\s+прогноз|скандал\s+звезд|папарацци|без\s+смс|переходи\s+в\s+бот)",
    re.IGNORECASE,
)
_SPORT_NOISE_RE = re.compile(
    r"(?:\b(?:матч\s+тура|букмекер|коэффициент|рпл|нхл|лига\s+чемпионов)\b|тарифа\s+жкх|курс\s+биткоина\s+рухнул)",
    re.IGNORECASE,
)
_POLITICS_RE = re.compile(
    r"\b(?:выборы|санкции|парламент|госдума|министр|депутат|фронт|обстрел|теракт|криминал|убийство\s+в)\b",
    re.IGNORECASE,
)
_NSFW_RE = re.compile(
    r"\b(?:18\+|nsfw|porn|hentai|порно|эротик|onlyfans|онлифанс)\b",
    re.IGNORECASE,
)
_SPOILER_RE = re.compile(
    r"(?:\b(?:ending|finale|plot\s+twist|post[- ]?credit|death\s+of|final\s+boss)\b|(?:концовк|финал|разбор\s+сюжет|спойлер|погиб\s|умер\s|слитая\s+концовка|ep\.?\s*\d{1,4}\s*(?:spoiler|обсужд)))",
    re.IGNORECASE,
)
_CYRILLIC_RE = re.compile(r"[а-яА-ЯёЁ]")
_LATIN_RE = re.compile(r"[a-zA-Z]")


def canonicalize_url(url: Optional[str]) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    query_pairs = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=False) if k.lower() not in _UTM_KEYS]
    clean = parsed._replace(
        scheme=parsed.scheme.lower(),
        netloc=parsed.netloc.lower(),
        query=urlencode(query_pairs, doseq=True),
        fragment="",
    )
    return urlunparse(clean).rstrip("/")


def sanitize_feed_text(raw: str, *, max_len: int) -> str:
    text = unescape(str(raw or ""))
    text = _ZERO_WIDTH_RE.sub("", text)
    text = _MD_LINK_RE.sub(r"\1", text)
    text = _HTML_TAG_RE.sub(" ", text)
    text = strip_mas_tags(text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def _tokenize_title(title: str) -> Set[str]:
    words = re.findall(r"[a-zа-яё0-9]{3,}", (title or "").lower())
    return {w[:6] for w in words}


def jaccard_similarity(a: Set[str], b: Set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b)
    return inter / float(union) if union else 0.0


def extract_entity_key(title: str, explicit_entity: str = "") -> str:
    if explicit_entity:
        return re.sub(r"[^a-zа-яё0-9]+", "_", explicit_entity.lower()).strip("_")[:48]
    toks = sorted(_tokenize_title(title), key=len, reverse=True)
    return "_".join(toks[:2]) if toks else hashlib.sha1((title or "").encode("utf-8")).hexdigest()[:10]


@dataclass
class FilteredFeedResult:
    accepted: bool
    reason: str
    title: str
    snippet: str
    canonical_url: str
    cluster_id: str = ""
    cross_source_boost: float = 0.0
    player_match: float = 0.0
    monika_match: float = 0.0
    final_score: float = 0.0
    player_already_saw: bool = False
    taste_label: str = "general"  # player | monika | both | general
    quarantined: bool = False


class NewsFilterPipeline:
    """Zero-LLM feed sanitizer, filter, 3-step SQLite deduper, and MoodEngine taste scorer."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        privacy_state: Optional[Any] = None,
        mood_engine: Optional[Any] = None,
        browser_service: Optional[Any] = None,
        tastes_path: Optional[Path] = None,
        allowed_languages: Tuple[str, ...] = ("ru", "en"),
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db_path = str(Path(db_path).resolve())
        self.privacy_state = privacy_state
        self.mood_engine = mood_engine
        self.browser_service = browser_service
        self.tastes_path = Path(tastes_path or _DEFAULT_TASTES_PATH)
        self.allowed_languages = {lang.lower() for lang in allowed_languages}
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self.tastes = self._load_tastes()
        self._manager: Optional[SQLiteConnectionManager] = None
        self._db: Any = None
        self.banned_topics: Set[str] = set()

    def _load_tastes(self) -> Dict[str, Any]:
        if self.tastes_path.exists():
            return yaml.safe_load(self.tastes_path.read_text(encoding="utf-8")) or {}
        return {"music": {"genres": [], "artists": []}, "topics": [], "wishlist_defaults": []}

    async def initialize(self) -> None:
        if self._db is not None:
            return
        mgr = SQLiteConnectionManager.for_path(self.db_path)
        conn = await mgr.acquire()
        self._manager = mgr
        self._db = conn
        async with mgr.write_transaction():
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS feed_cache (
                    id TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    external_id TEXT NOT NULL,
                    canonical_url TEXT NOT NULL,
                    title TEXT NOT NULL,
                    snippet TEXT NOT NULL,
                    cluster_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    score REAL NOT NULL DEFAULT 0.0,
                    taste_label TEXT NOT NULL DEFAULT 'general',
                    created_at TEXT NOT NULL,
                    UNIQUE(source, external_id)
                )
                """
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS feed_clusters (
                    cluster_id TEXT PRIMARY KEY,
                    entity_key TEXT NOT NULL,
                    sources_json TEXT NOT NULL,
                    source_count INTEGER NOT NULL DEFAULT 1,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL
                )
                """
            )

    async def close(self) -> None:
        if self._manager is not None:
            self._db = None
            mgr = self._manager
            self._manager = None
            await mgr.release()

    def _detect_language(self, text: str) -> str:
        cyr = len(_CYRILLIC_RE.findall(text))
        lat = len(_LATIN_RE.findall(text))
        if cyr >= 3:
            return "ru"
        if lat >= 3:
            return "en"
        return "other"

    async def _lookup_site_opinion(self, domain: str) -> Optional[Dict[str, Any]]:
        dom = (domain or "").strip().lower()
        if dom.startswith("www."):
            dom = dom[4:]
        if not dom:
            return None
        if self.browser_service is not None:
            if hasattr(self.browser_service, "get_site_opinion_cached"):
                op = self.browser_service.get_site_opinion_cached(dom)
                if op is not None:
                    return op
            if hasattr(self.browser_service, "get_site_opinion"):
                try:
                    op = await self.browser_service.get_site_opinion(dom)
                    if op is not None:
                        return op
                except Exception:
                    pass
        if self._db is not None:
            try:
                cur = await self._db.execute(
                    "SELECT domain, sentiment, note FROM site_opinions WHERE domain = ?",
                    (dom,),
                )
                row = await cur.fetchone()
                if row is not None:
                    return {"domain": row[0], "sentiment": row[1], "note": row[2]}
                parts = dom.split(".")
                if len(parts) > 2:
                    parent_dom = ".".join(parts[-2:])
                    cur2 = await self._db.execute(
                        "SELECT domain, sentiment, note FROM site_opinions WHERE domain = ?",
                        (parent_dom,),
                    )
                    row2 = await cur2.fetchone()
                    if row2 is not None:
                        return {"domain": row2[0], "sentiment": row2[1], "note": row2[2]}
            except Exception:
                return None
        return None

    async def process_item(
        self,
        *,
        source: str,
        external_id: str,
        raw_title: str,
        raw_snippet: str = "",
        url: Optional[str] = None,
        entity_hint: str = "",
        topic_bucket: str = "news",
        player_interests: Iterable[str] = (),
        player_taboos: Iterable[str] = (),
        active_titles: Iterable[str] = (),
        recent_browser_titles: Iterable[str] = (),
        source_weight: float = 1.0,
        hours_at_pc: float = 1.0,
    ) -> FilteredFeedResult:
        now = self._now_fn()
        clean_title = sanitize_feed_text(raw_title, max_len=180)
        clean_snippet = sanitize_feed_text(raw_snippet, max_len=350)
        combined = f"{clean_title} {clean_snippet}".strip()
        canon_url = canonicalize_url(url)

        async def _store_decision(res: FilteredFeedResult) -> FilteredFeedResult:
            if self._manager is not None:
                item_id = hashlib.sha1(f"{source}:{external_id}:{canon_url}".encode("utf-8")).hexdigest()[:16]
                async with self._manager.write_transaction() as conn:
                    await conn.execute(
                        """
                        INSERT OR REPLACE INTO feed_cache
                        (id, source, external_id, canonical_url, title, snippet, cluster_id, status, reason, score, taste_label, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            item_id,
                            source,
                            external_id,
                            canon_url,
                            res.title,
                            res.snippet,
                            res.cluster_id,
                            "accepted" if res.accepted else ("quarantine" if res.quarantined else "rejected"),
                            res.reason,
                            res.final_score,
                            res.taste_label,
                            now.isoformat(),
                        ),
                    )
            return res

        if not clean_title:
            return await _store_decision(FilteredFeedResult(False, "empty_title", "", "", canon_url))

        # 1. Prompt-Injection Quarantine
        hits = detect_prompt_injection(f"{raw_title} {raw_snippet}")
        if _EXTRA_INJECTION_RE.search(f"{raw_title} {raw_snippet}"):
            hits.append("extra_injection")
        if hits:
            log_action("proactive.quarantine", "feed_injection", status="denied", actor="news_filters", details={"source": source, "hits": hits, "title": clean_title[:80]})
            return await _store_decision(
                FilteredFeedResult(False, f"prompt_injection:{','.join(hits)}", clean_title, clean_snippet, canon_url, quarantined=True)
            )

        # 2. Hard Deterministic Stop Filters + Language
        item_domain = ""
        if canon_url:
            try:
                item_domain = (urlparse(canon_url).hostname or "").strip().lower()
            except Exception:
                item_domain = ""
        opinion = await self._lookup_site_opinion(item_domain)
        if opinion and str(opinion.get("sentiment") or "").lower() == "block":
            return await _store_decision(FilteredFeedResult(False, "site_opinion_blocked", clean_title, clean_snippet, canon_url))

        lang = self._detect_language(combined)
        if lang not in self.allowed_languages and lang != "other":
            return await _store_decision(FilteredFeedResult(False, f"language_blocked:{lang}", clean_title, clean_snippet, canon_url))

        if _CLICKBAIT_RE.search(combined):
            return await _store_decision(FilteredFeedResult(False, "clickbait", clean_title, clean_snippet, canon_url))

        interests_l = [str(i).lower() for i in player_interests if str(i).strip()]
        if _SPORT_NOISE_RE.search(combined) and not any(tok in combined.lower() for tok in interests_l):
            return await _store_decision(FilteredFeedResult(False, "sport_or_utility_noise", clean_title, clean_snippet, canon_url))

        for btopic in self.banned_topics:
            if btopic and btopic.lower() in combined.lower():
                return await _store_decision(FilteredFeedResult(False, f"banned_topic:{btopic}", clean_title, clean_snippet, canon_url))

        # Taboo-dependent 18+ & politics
        taboos_l = {str(t).lower() for t in player_taboos if str(t).strip()}
        allow_18 = False
        if self.privacy_state is not None:
            try:
                allow_18 = bool(self.privacy_state.is_intimacy_allowed())
            except Exception:
                allow_18 = False
        if _NSFW_RE.search(combined) and (not allow_18 or "nsfw" in taboos_l or "18+" in taboos_l):
            return await _store_decision(FilteredFeedResult(False, "taboo_nsfw_18+", clean_title, clean_snippet, canon_url))
        if _POLITICS_RE.search(combined) and any(k in taboos_l for k in ("политика", "politics", "война", "war", "криминал")):
            return await _store_decision(FilteredFeedResult(False, "taboo_politics", clean_title, clean_snippet, canon_url))

        # 3. Anti-Spoiler Shield
        lower_comb = combined.lower()
        for active in active_titles:
            a_l = str(active or "").strip().lower()
            if len(a_l) >= 3 and a_l in lower_comb and _SPOILER_RE.search(combined):
                return await _store_decision(FilteredFeedResult(False, "anti_spoiler", clean_title, clean_snippet, canon_url))

        # 4. 3-step SQLite Deduplication (72h window)
        entity_key = extract_entity_key(clean_title, entity_hint)
        cluster_id = f"{entity_key}:{topic_bucket}"
        cross_boost = 0.0
        cutoff_72h = (now - timedelta(hours=72)).isoformat()

        if self._db is not None and self._manager is not None:
            # Step 1: exact canonical URL or (source, external_id)
            cur = await self._db.execute(
                "SELECT id FROM feed_cache WHERE ((canonical_url = ? AND canonical_url != '') OR (source = ? AND external_id = ?)) AND created_at >= ? AND status = 'accepted' LIMIT 1",
                (canon_url, source, external_id, cutoff_72h),
            )
            if await cur.fetchone() is not None:
                return await _store_decision(FilteredFeedResult(False, "dedup_url_or_id", clean_title, clean_snippet, canon_url, cluster_id=cluster_id))

            # Step 2: SimHash/Jaccard >= 0.68 vs accepted items in 72h
            tok_cur = _tokenize_title(clean_title)
            r_cur = await self._db.execute(
                "SELECT title, source FROM feed_cache WHERE created_at >= ? AND status = 'accepted' ORDER BY created_at DESC LIMIT 80",
                (cutoff_72h,),
            )
            for old_title, old_source in await r_cur.fetchall():
                if jaccard_similarity(tok_cur, _tokenize_title(old_title)) >= 0.68:
                    # Update cluster count if from a different independent source
                    if old_source != source:
                        cross_boost = 0.25
                        async with self._manager.write_transaction() as conn:
                            await conn.execute(
                                "UPDATE feed_clusters SET source_count = source_count + 1, last_seen_at = ? WHERE cluster_id = ?",
                                (now.isoformat(), cluster_id),
                            )
                    return await _store_decision(FilteredFeedResult(False, "dedup_simhash", clean_title, clean_snippet, canon_url, cluster_id=cluster_id))

            # Step 3: cluster cooldown (same entity + topic bucket within 72h)
            c_cur = await self._db.execute(
                "SELECT sources_json, source_count, last_seen_at FROM feed_clusters WHERE cluster_id = ?",
                (cluster_id,),
            )
            c_row = await c_cur.fetchone()
            if c_row is not None and str(c_row[2]) >= cutoff_72h:
                existing_sources = set(str(c_row[0]).split(","))
                if source not in existing_sources:
                    existing_sources.add(source)
                    cross_boost = 0.25
                    async with self._manager.write_transaction() as conn:
                        await conn.execute(
                            "UPDATE feed_clusters SET sources_json = ?, source_count = ?, last_seen_at = ? WHERE cluster_id = ?",
                            (",".join(sorted(existing_sources)), len(existing_sources), now.isoformat(), cluster_id),
                        )
                return await _store_decision(FilteredFeedResult(False, "dedup_cluster", clean_title, clean_snippet, canon_url, cluster_id=cluster_id, cross_source_boost=cross_boost))

            async with self._manager.write_transaction() as conn:
                await conn.execute(
                    """
                    INSERT OR REPLACE INTO feed_clusters (cluster_id, entity_key, sources_json, source_count, first_seen_at, last_seen_at)
                    VALUES (?, ?, ?, 1, ?, ?)
                    """,
                    (cluster_id, entity_key, source, now.isoformat(), now.isoformat()),
                )

        # Check whether player already opened a very similar browser title
        browser_titles = list(recent_browser_titles or [])
        if not browser_titles and self.browser_service is not None and hasattr(self.browser_service, "get_recent_titles"):
            try:
                browser_titles = list(self.browser_service.get_recent_titles() or [])
            except Exception:
                browser_titles = []
        tok_title = _tokenize_title(clean_title)
        already_saw = any(jaccard_similarity(tok_title, _tokenize_title(str(bt))) >= 0.6 for bt in browser_titles if bt)

        # 5. Dynamic Taste Scoring (MoodEngine + fatigue)
        monika_tokens = [
            *(self.tastes.get("music", {}).get("genres") or []),
            *(self.tastes.get("music", {}).get("artists") or []),
            *(self.tastes.get("topics") or []),
        ]
        m_hits = sum(1 for kw in monika_tokens if kw and str(kw).lower() in lower_comb)
        p_hits = sum(1 for kw in interests_l if kw and kw in lower_comb)
        monika_match = min(1.0, m_hits * 0.35)
        player_match = min(1.0, p_hits * 0.35)

        energy = 0.6
        valence = 0.6
        if self.mood_engine is not None and hasattr(self.mood_engine, "snapshot"):
            try:
                ms = self.mood_engine.snapshot()
                energy = float(ms.get("energy", 0.6))
                valence = float(ms.get("valence", 0.6))
            except Exception:
                pass

        if now.hour >= 22 or hours_at_pc >= 6.0 or energy < 0.4:
            p_w, m_w = 0.80, 0.20
        elif energy >= 0.6 and valence >= 0.55:
            p_w, m_w = 0.52, 0.48
        else:
            p_w, m_w = 0.65, 0.35

        opinion_mult = 1.0
        if opinion:
            sent = str(opinion.get("sentiment") or "").lower()
            if sent == "love":
                opinion_mult = 1.4
            elif sent == "like":
                opinion_mult = 1.2
            elif sent == "dislike":
                opinion_mult = 0.4

        intersection_mult = 1.25 if (player_match > 0.2 and monika_match > 0.2) else 1.0
        base = 0.25 if (player_match == 0 and monika_match == 0) else 0.40
        final_score = (base + player_match * p_w + monika_match * m_w + cross_boost) * intersection_mult * max(0.2, source_weight) * opinion_mult

        if player_match > 0.2 and monika_match > 0.2:
            t_label = "both"
        elif monika_match > player_match:
            t_label = "monika"
        elif player_match > 0:
            t_label = "player"
        else:
            t_label = "general"

        return await _store_decision(
            FilteredFeedResult(
                accepted=True,
                reason="accepted",
                title=clean_title,
                snippet=clean_snippet,
                canonical_url=canon_url,
                cluster_id=cluster_id,
                cross_source_boost=cross_boost,
                player_match=round(player_match, 3),
                monika_match=round(monika_match, 3),
                final_score=round(final_score, 4),
                player_already_saw=already_saw,
                taste_label=t_label,
            )
        )

    async def list_radar(self, *, limit: int = 40, max_per_source: int = 5) -> Dict[str, Any]:
        if self._db is None:
            return {"accepted": [], "filtered": []}
        fetch_limit = max(limit * 4, 120)
        cur = await self._db.execute(
            "SELECT id, source, canonical_url, title, snippet, status, reason, score, taste_label, created_at FROM feed_cache ORDER BY created_at DESC LIMIT ?",
            (fetch_limit,),
        )
        rows = await cur.fetchall()
        cols = [d[0] for d in cur.description]
        items = [dict(zip(cols, r)) for r in rows]

        raw_accepted = [it for it in items if it["status"] == "accepted"]
        raw_filtered = [it for it in items if it["status"] != "accepted"]

        # Fair per-source cap + round-robin interleaving so a single noisy feed (e.g. Steam News)
        # cannot flood every accepted slot in the radar view.
        by_src: Dict[str, List[Dict[str, Any]]] = {}
        for it in raw_accepted:
            src = str(it.get("source") or "feed")
            by_src.setdefault(src, []).append(it)
        cap = max(1, int(max_per_source))
        groups: List[List[Dict[str, Any]]] = []
        for grp in by_src.values():
            grp.sort(key=lambda x: (float(x.get("score") or 0.0), str(x.get("created_at") or "")), reverse=True)
            groups.append(grp[:cap])
        groups.sort(key=lambda g: float(g[0].get("score") or 0.0) if g else 0.0, reverse=True)

        accepted: List[Dict[str, Any]] = []
        for slot in range(cap):
            for grp in groups:
                if slot < len(grp):
                    accepted.append(grp[slot])
                    if len(accepted) >= limit:
                        break
            if len(accepted) >= limit:
                break

        return {
            "accepted": accepted,
            "filtered": raw_filtered[:limit],
        }


def fence_feed_winner(
    candidate_payload: Dict[str, Any],
    *,
    source: str,
    nonce: Optional[str] = None,
) -> FenceResult:
    """Wrap feed payload strictly with unified Tier C prompt_fence (never <untrusted_feed_item>)."""
    text = f"Заголовок: {candidate_payload.get('title', '')}\nОписание: {candidate_payload.get('snippet', '')}".strip()
    return fence_external_data(
        text,
        tier=TrustTier.TIER_C_UNTRUSTED,
        source=f"feed_{source}",
        nonce=nonce,
        max_chars=1200,
    )
