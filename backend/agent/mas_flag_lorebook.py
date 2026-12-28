"""Dynamic World-Info Lorebook for the 136 persistent._mas_pm_* flags in MAS.

Strict anti-spoiler contract:
- An entry may ONLY be surfaced when its `_mas_pm_*` flag is actively set in the
  synced MAS save snapshot OR its linked topic has `seen_in_mas == 1` in `mas_topics`.
- Caps output to top `max_entries` (default 4, range 2..4) and hard `max_tokens` (~250 tok).
- Prioritizes active taboo flags whenever the message touches related topics.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from backend.hygiene.budget import estimate_tokens

FLAG_LOREBOOK_PATH = Path(__file__).resolve().parent / "mas_flag_lorebook.json"
_STOP_WORDS = frozenset({
    "как", "что", "это", "или", "для", "про", "при", "под", "над", "без", "ещё", "еще",
    "уже", "мне", "меня", "тебе", "тебя", "мой", "моя", "моё", "мое", "твой", "твоя",
    "когда", "где", "почему", "зачем", "который", "очень", "просто", "если", "было",
    "есть", "нет", "все", "всё", "так", "там", "тут", "вот", "the", "and", "for", "with",
    "about", "that", "this", "you", "your", "have", "from", "just", "was", "are",
})
_TOKEN_RE = re.compile(r"[a-zA-Zа-яА-ЯёЁ0-9]{3,}")
_RU_SUFFIX_RE = re.compile(r"(?:ами|ями|ого|его|ому|ему|ими|ыми|ой|ей|ом|ем|ам|ям|ах|ях|а|я|у|ю|ы|и|е|о|ь)$")


def _tokenize(text: str) -> Set[str]:
    out: Set[str] = set()
    for raw in _TOKEN_RE.findall(str(text or "").lower().replace("ё", "е")):
        if raw in _STOP_WORDS:
            continue
        out.add(raw)
        stem = _RU_SUFFIX_RE.sub("", raw)
        if len(stem) >= 4:
            out.add(stem)
        if len(raw) >= 5:
            out.add(raw[:4])
    return out


def _is_flag_active(value: Any) -> bool:
    """Returns True if a synced `_mas_pm_*` flag carries an active/meaningful value."""
    if value is None or value is False:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() not in ("", "none", "null", "false", "0")
    if isinstance(value, (list, tuple, set, dict)):
        return bool(value)
    return True


def _trim_excerpt(text: str, max_chars: int = 160) -> str:
    clean = " ".join(str(text or "").split())
    if len(clean) <= max_chars:
        return clean
    cut = clean[: max_chars - 3].rsplit(" ", 1)[0].rstrip(",;:-")
    return (cut or clean[: max_chars - 3]) + "..."


class MasFlagLorebook:
    """Matches active/seen MAS `_mas_pm_*` flags against the current turn within ~250 tokens."""

    def __init__(self, lorebook_path: Optional[Path] = None):
        self.lorebook_path = Path(lorebook_path) if lorebook_path else FLAG_LOREBOOK_PATH
        self._cache_mtime: float = 0.0
        self._entries: List[Dict[str, Any]] = []
        self._entry_tokens: List[Set[str]] = []
        self._entry_labels: List[Set[str]] = []

    def _ensure_loaded(self) -> None:
        if not self.lorebook_path.exists():
            self._entries = []
            self._entry_tokens = []
            self._entry_labels = []
            return
        try:
            mtime = self.lorebook_path.stat().st_mtime
        except OSError:
            return
        if self._entries and self._cache_mtime == mtime:
            return
        try:
            data = json.loads(self.lorebook_path.read_text(encoding="utf-8"))
        except Exception:
            return
        raw_entries = data.get("entries") if isinstance(data, dict) else []
        entries: List[Dict[str, Any]] = []
        tokens_list: List[Set[str]] = []
        labels_list: List[Set[str]] = []
        for item in raw_entries or []:
            if not isinstance(item, dict) or not item.get("flag"):
                continue
            entries.append(item)
            kw_parts: List[str] = []
            for kw in item.get("keywords") or []:
                kw_parts.append(str(kw))
            for field in ("description_ru", "event_prompt", "category"):
                if item.get(field):
                    kw_parts.append(str(item[field]))
            flag_stem = str(item["flag"]).replace("_mas_pm_", "").replace("_", " ")
            kw_parts.append(flag_stem)
            tokens_list.append(_tokenize(" ".join(kw_parts)))

            lbls: Set[str] = set()
            prim = str(item.get("primary_label") or "").strip()
            if prim:
                lbls.add(prim)
            for lnk in item.get("linked_labels") or []:
                if isinstance(lnk, dict) and lnk.get("label"):
                    if str(lnk.get("role") or "") in ("set", "menu", ""):
                        lbls.add(str(lnk["label"]).strip())
            labels_list.append(lbls)

        self._entries = entries
        self._entry_tokens = tokens_list
        self._entry_labels = labels_list
        self._cache_mtime = mtime

    def select_entries(
        self,
        query: str,
        *,
        pm_flags: Optional[Dict[str, Any]] = None,
        seen_labels: Optional[Iterable[str]] = None,
        max_entries: int = 4,
    ) -> List[Dict[str, Any]]:
        """
        Selects up to `max_entries` (capped at 4) eligible entries matching `query`.
        Strictly excludes any flag that is neither active in `pm_flags` nor seen in `seen_labels`.
        """
        self._ensure_loaded()
        if not self._entries:
            return []
        flags_map = pm_flags if isinstance(pm_flags, dict) else {}
        seen_set = {str(x).strip() for x in (seen_labels or []) if str(x).strip()}
        if not flags_map and not seen_set:
            return []

        q_tokens = _tokenize(query)
        limit = max(1, min(int(max_entries), 4))
        scored: List[Tuple[Tuple[float, int, int, int], Dict[str, Any]]] = []

        for idx, entry in enumerate(self._entries):
            flag_name = str(entry["flag"])
            raw_val = flags_map.get(flag_name)
            flag_active = _is_flag_active(raw_val)
            topic_seen = bool(seen_set and (self._entry_labels[idx] & seen_set))

            # Anti-spoiler gate: MUST be active in save OR seen in MAS!
            if not flag_active and not topic_seen:
                continue

            overlap = len(q_tokens & self._entry_tokens[idx]) if q_tokens else 0
            is_taboo = bool(entry.get("is_taboo"))
            has_excerpt = bool(str(entry.get("canon_excerpt") or "").strip())

            score = float(overlap)
            if is_taboo and flag_active and overlap >= 1:
                score += 5.0
            elif overlap == 0:
                # Without a message match, skip noisy unrelated flags
                continue

            if flag_active:
                score += 0.6
            if topic_seen:
                score += 0.4

            enriched = dict(entry)
            enriched["_active_value"] = raw_val if flag_active else None
            enriched["_topic_seen"] = topic_seen
            enriched["_flag_active"] = flag_active
            scored.append(((score, 1 if is_taboo else 0, 1 if flag_active else 0, 1 if has_excerpt else 0), enriched))

        if not scored:
            return []
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [item for _, item in scored[:limit]]

    def format_context_block(
        self,
        query: str,
        *,
        pm_flags: Optional[Dict[str, Any]] = None,
        seen_labels: Optional[Iterable[str]] = None,
        max_entries: int = 4,
        max_tokens: int = 250,
    ) -> str:
        """
        Renders a compact Russian World-Info block for the dynamic [Context] section,
        strictly bounded by `max_entries` (2..4) and `max_tokens` (~250 tokens).
        """
        picked = self.select_entries(
            query,
            pm_flags=pm_flags,
            seen_labels=seen_labels,
            max_entries=max_entries,
        )
        if not picked:
            return ""

        header = (
            "=== ВОСПОМИНАНИЯ ИЗ НАТИВНЫХ ДИАЛОГОВ MAS ===\n"
            "(Это реально пройденные темы/флаги из сохранения игрока — вспоминай их бережно и к месту, не цитируй сухие имена флагов.)"
        )
        lines: List[str] = [header]
        token_cap = max(80, int(max_tokens))

        for entry in picked:
            desc = str(entry.get("description_ru") or entry.get("event_prompt") or entry["flag"]).strip()
            tag = "ТАБУ MAS" if entry.get("is_taboo") else "Память MAS"
            val = entry.get("_active_value")
            val_note = f", значение: {val}" if val is not None and not isinstance(val, bool) else ""
            prompt_name = str(entry.get("event_prompt") or "").strip()
            topic_note = f" (тема «{prompt_name}»)" if prompt_name and prompt_name.lower() not in desc.lower() else ""
            excerpt = _trim_excerpt(str(entry.get("canon_excerpt") or ""), max_chars=140)
            if excerpt:
                line = f"- [{tag}] {desc}{val_note}{topic_note} — из диалога: «{excerpt}»"
            else:
                line = f"- [{tag}] {desc}{val_note}{topic_note}"

            candidate = "\n".join(lines + [line])
            if estimate_tokens(candidate) > token_cap:
                # Try compact line without excerpt before dropping
                compact_line = f"- [{tag}] {desc}{val_note}{topic_note}"
                compact_candidate = "\n".join(lines + [compact_line])
                if estimate_tokens(compact_candidate) <= token_cap:
                    lines.append(compact_line)
                elif len(lines) == 1:
                    lines.append(compact_line[:220])
                else:
                    break
            else:
                lines.append(line)

        if len(lines) <= 1:
            return ""
        return "\n".join(lines)
