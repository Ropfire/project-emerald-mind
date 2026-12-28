"""Dual-Window BM25 Anti-Repeat + Unanswered Proactive Repeat Detector (from Project N.E.K.O.).

- BG window (100 recent outputs): provides stable IDF weights so filler words score ~0
  and rare topical words spike.
- FG window (trailing 5 outputs within 600s TTL): prevents idle deadlocks when drafts are dropped.
- Thresholds: score > 8.0 -> regen once with avoid_terms; > 16.0 -> drop delivery.
"""
from __future__ import annotations

import math
import re
import time
from collections import Counter, deque
from difflib import SequenceMatcher
from typing import Any, Deque, Dict, List, Optional, Tuple

STOP_WORDS = frozenset({
    "что", "как", "это", "все", "всё", "так", "вот", "уже", "еще", "ещё", "или", "если",
    "для", "про", "при", "над", "под", "без", "меня", "тебя", "мне", "тебе", "нас", "вас",
    "мой", "твой", "наш", "ваш", "тут", "там", "где", "когда", "очень", "просто", "кстати",
    "моника", "привет", "слушай", "знаешь", "кажется", "наверное", "давай", "сегодня",
})

BG_WINDOW = 100
FG_WINDOW = 12
FG_TTL_SECONDS = 48 * 3600.0
REGEN_THRESHOLD = 8.0
DROP_THRESHOLD = 16.0
DIALOGUE_DEFAULT_WINDOW = 4
DIALOGUE_MAX_WINDOW = 24

PROACTIVE_CLICHE_OPENERS: Tuple[str, ...] = (
    "наткнулась на",
    "читала утром заметку",
    "читала сегодня утром",
    "утром наткнулась",
    "как-то задумалась о",
    "попалась на глаза",
    "попалось на глаза",
    "попалась заметка",
)

_TIME_MISMATCH_PATTERNS: Dict[str, Tuple[str, ...]] = {
    "утро": ("спокойной ночи", "поздней ночью", "этим вечером", "добрый вечер"),
    "день": ("спокойной ночи", "поздней ночью", "доброе утро"),
    "вечер": ("доброе утро", "с добрым утром", "читала утром", "утром наткнулась"),
    "ночь": ("доброе утро", "с добрым утром", "добрый день", "читала утром", "утром наткнулась"),
}


def check_opener_and_time_consistency(draft: str, *, time_of_day: str = "") -> Dict[str, Any]:
    """Detects recurring cliché proactive openers and time-of-day contradictions."""
    low = " ".join(str(draft or "").lower().split())
    reasons: List[str] = []
    for opener in PROACTIVE_CLICHE_OPENERS:
        if low.startswith(opener) or f" {opener} " in low[:80]:
            reasons.append(f"cliche_opener:{opener}")
            break
    tod = str(time_of_day or "").strip().lower()
    if tod in _TIME_MISMATCH_PATTERNS:
        for bad_phrase in _TIME_MISMATCH_PATTERNS[tod]:
            if bad_phrase in low:
                reasons.append(f"time_mismatch:{bad_phrase}@{tod}")
                break
    return {"ok": not reasons, "reasons": reasons}


def _tokenize(text: str) -> List[str]:
    words = re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9]{3,}", (text or "").lower())
    return [w for w in words if w not in STOP_WORDS]


class ProactiveAntiRepeat:
    """Rolling dual-window BM25 scorer with TTL-gated foreground and preemption check."""

    def __init__(
        self,
        *,
        bg_window: int = BG_WINDOW,
        fg_window: int = FG_WINDOW,
        fg_ttl_seconds: float = FG_TTL_SECONDS,
        regen_threshold: float = REGEN_THRESHOLD,
        drop_threshold: float = DROP_THRESHOLD,
    ) -> None:
        self.fg_window = max(1, int(fg_window))
        self.fg_ttl_seconds = max(30.0, float(fg_ttl_seconds))
        self.regen_threshold = float(regen_threshold)
        self.drop_threshold = float(drop_threshold)
        self._corpus: Deque[Tuple[float, List[str], str]] = deque(maxlen=max(10, int(bg_window)))
        self.last_user_engagement_mono: float = 0.0

    def record_user_engagement(self, now_mono: Optional[float] = None) -> None:
        self.last_user_engagement_mono = time.monotonic() if now_mono is None else float(now_mono)

    def record_output(self, text: str, now_mono: Optional[float] = None) -> None:
        tokens = _tokenize(text)
        if len(tokens) < 4:
            return
        now = time.monotonic() if now_mono is None else float(now_mono)
        self._corpus.append((now, tokens, (text or "")[:320]))

    def seed_from_past_topics(self, past_topics: List[Dict[str, Any]], now_mono: Optional[float] = None) -> None:
        if self._corpus or not past_topics:
            return
        from datetime import datetime, timezone

        now = time.monotonic() if now_mono is None else float(now_mono)
        now_utc = datetime.now(timezone.utc)
        old_ts = now - self.fg_ttl_seconds - 60.0
        for item in past_topics[-BG_WINDOW:]:
            txt = str(item.get("response_preview") or item.get("topic_summary") or "")
            tokens = _tokenize(txt)
            if len(tokens) < 4:
                continue
            entry_ts = old_ts
            raw_ts = item.get("created_at") or item.get("timestamp")
            if raw_ts:
                try:
                    dt_val = raw_ts if isinstance(raw_ts, datetime) else datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
                    if dt_val.tzinfo is None:
                        dt_val = dt_val.replace(tzinfo=timezone.utc)
                    age_s = (now_utc - dt_val).total_seconds()
                    if 0.0 <= age_s <= self.fg_ttl_seconds:
                        entry_ts = now - age_s
                except Exception:
                    entry_ts = old_ts
            self._corpus.append((entry_ts, tokens, txt[:320]))

    def score_draft(self, draft: str, now_mono: Optional[float] = None) -> Dict[str, Any]:
        now = time.monotonic() if now_mono is None else float(now_mono)
        q_tokens = _tokenize(draft)
        if len(q_tokens) < 4 or not self._corpus:
            return {"score": 0.0, "action": "ok", "avoid_terms": []}

        fg_entries = [
            entry for entry in list(self._corpus)[-self.fg_window:]
            if (now - entry[0]) <= self.fg_ttl_seconds
        ]
        if not fg_entries:
            return {"score": 0.0, "action": "ok", "avoid_terms": []}

        bg_docs = [entry[1] for entry in self._corpus]
        n_docs = len(bg_docs)
        avg_dl = sum(len(d) for d in bg_docs) / max(1, n_docs)

        unique_q = list(dict.fromkeys(q_tokens))
        df: Dict[str, int] = {}
        for term in unique_q:
            df[term] = sum(1 for d in bg_docs if term in d)

        k1 = 1.5
        b = 0.75
        term_scores: Dict[str, float] = {}
        total_score = 0.0

        for term in unique_q:
            idf = math.log((n_docs - df[term] + 0.5) / (df[term] + 0.5) + 1.0)
            term_bm25 = 0.0
            for _, doc_tokens, _ in fg_entries:
                tf = Counter(doc_tokens).get(term, 0)
                if tf <= 0:
                    continue
                dl = len(doc_tokens)
                denom = tf + k1 * (1.0 - b + b * (dl / max(1.0, avg_dl)))
                term_bm25 += idf * ((tf * (k1 + 1.0)) / denom)
            term_scores[term] = term_bm25
            total_score += term_bm25

        ranked_terms = sorted(term_scores.items(), key=lambda kv: kv[1], reverse=True)
        avoid_terms = [t for t, sc in ranked_terms[:6] if sc > 0.5]

        action = "ok"
        if total_score >= self.drop_threshold:
            action = "drop"
        elif total_score >= self.regen_threshold:
            action = "regen"

        return {
            "score": round(total_score, 3),
            "action": action,
            "avoid_terms": avoid_terms,
        }

    @staticmethod
    def is_unanswered_repeat(
        draft: str,
        recent_proactive: List[Dict[str, Any]],
        *,
        threshold: float = 0.85,
        min_matches: int = 2,
    ) -> bool:
        """Detect recurring ignored proactive outputs over a 24h window."""
        clean = " ".join(_tokenize(draft))
        if len(clean) < 12 or not recent_proactive:
            return False
        matches = 0
        for item in recent_proactive[-64:]:
            if item.get("await_input"):
                prev = " ".join(_tokenize(str(item.get("response_preview") or item.get("topic_summary") or "")))
                if not prev:
                    continue
                ratio = SequenceMatcher(None, clean, prev).ratio()
                if ratio >= threshold:
                    matches += 1
                    if matches >= min_matches:
                        return True
        return False


class DialogueAntiRepeat:
    """
    Sliding-window anti-repeat for normal live chat (`process_message` / `handle_message`).
    Uses a higher threshold than ProactiveAntiRepeat so topic follow-ups aren't blocked,
    while catching near-verbatim question series (e.g. 18:19 -> 18:26).
    """

    DEFAULT_WINDOW_SIZE = DIALOGUE_DEFAULT_WINDOW
    MAX_WINDOW_SIZE = DIALOGUE_MAX_WINDOW

    def __init__(
        self,
        window_size: int = DIALOGUE_DEFAULT_WINDOW,
        similarity_threshold: float = 0.68,
        *,
        max_window_size: int = DIALOGUE_MAX_WINDOW,
    ) -> None:
        self.max_window_size = max(2, int(max_window_size))
        self.window_size = min(self.max_window_size, max(2, int(window_size)))
        self.similarity_threshold = float(similarity_threshold)

    @staticmethod
    def _extract_questions(text: str) -> List[str]:
        parts = re.split(r"(?<=[.!?…])\s+|\n+", text or "")
        return [p.strip() for p in parts if "?" in p and len(p.strip()) >= 10]

    @staticmethod
    def _extract_stem_bigrams(text: str) -> Dict[Tuple[str, str], str]:
        """Extract adjacent 5-char stem bigrams from content words to catch scene/motif loops."""
        words = [w for w in _tokenize(text) if len(w) >= 4]
        bigrams: Dict[Tuple[str, str], str] = {}
        for i in range(len(words) - 1):
            w1, w2 = words[i], words[i + 1]
            key = (w1[:5], w2[:5])
            if key[0] == key[1]:
                continue
            bigrams.setdefault(key, f"{w1} {w2}")
        return bigrams

    def check_reply(
        self,
        draft: str,
        recent_assistant_replies: List[str],
    ) -> Dict[str, Any]:
        clean_draft = " ".join(_tokenize(draft))
        if len(clean_draft) < 18 or not recent_assistant_replies:
            return {"repeated": False, "score": 0.0, "avoid_terms": [], "avoid_phrases": []}

        window = [str(r or "") for r in recent_assistant_replies[-self.window_size :] if str(r or "").strip()]
        draft_qs = self._extract_questions(draft)
        draft_bigrams = self._extract_stem_bigrams(draft)
        best_ratio = 0.0
        best_motif_overlap = 0
        repeated_q_hits = 0
        overlap_terms: Counter = Counter()
        motif_turn_counts: Counter = Counter()

        draft_tokens = set(_tokenize(draft))
        for prev in window:
            clean_prev = " ".join(_tokenize(prev))
            if not clean_prev:
                continue
            ratio = SequenceMatcher(None, clean_draft, clean_prev).ratio()
            if ratio > best_ratio:
                best_ratio = ratio
            prev_tokens = set(_tokenize(prev))
            for tok in (draft_tokens & prev_tokens):
                overlap_terms[tok] += 1

            prev_bigrams = self._extract_stem_bigrams(prev)
            shared_keys = set(draft_bigrams.keys()) & set(prev_bigrams.keys())
            if len(shared_keys) > best_motif_overlap:
                best_motif_overlap = len(shared_keys)
            for k in shared_keys:
                motif_turn_counts[k] += 1

            prev_qs = self._extract_questions(prev)
            for dq in draft_qs:
                dq_norm = " ".join(_tokenize(dq))
                if len(dq_norm) < 8:
                    continue
                for pq in prev_qs:
                    pq_norm = " ".join(_tokenize(pq))
                    if pq_norm and SequenceMatcher(None, dq_norm, pq_norm).ratio() >= 0.72:
                        repeated_q_hits += 1
                        break

        multi_turn_motifs = [k for k, cnt in motif_turn_counts.items() if cnt >= 2]
        motif_repeated = (len(draft_tokens) >= 12) and (
            best_motif_overlap >= 3 or len(multi_turn_motifs) >= 2
        )
        repeated = (
            best_ratio >= self.similarity_threshold
            or (len(draft_qs) >= 2 and repeated_q_hits >= 2)
            or motif_repeated
        )
        avoid_terms = [t for t, _ in overlap_terms.most_common(6)]
        avoid_phrases = [
            draft_bigrams[k]
            for k, _ in motif_turn_counts.most_common(6)
            if k in draft_bigrams
        ]
        return {
            "repeated": bool(repeated),
            "score": round(best_ratio, 3),
            "repeated_questions": repeated_q_hits,
            "motif_overlap": best_motif_overlap,
            "avoid_terms": avoid_terms,
            "avoid_phrases": avoid_phrases,
        }
