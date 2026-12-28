"""Prompt-only, KV-cache-safe Anti-Slop history & outgoing reply filter (v2, inspired by N.E.K.O.).

Rewrites repeated AI clichés and verbal tics starting from the 2nd chronological occurrence in a
defensive copy of history turns without mutating SQLite or player-facing logs.
Also provides `deslop_outgoing_reply` for fresh responses (post-JSON parse, pre-TTS/UI) and
`deslop_text_list` for systemic recent-history blocks.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

SLOP_REPEAT_THRESHOLD = 2
RULESET_VERSION = "monika-slop-ru-v3.0"

_PROTECTED_SPAN_RE = re.compile(
    r"```[\s\S]*?```|`[^`\n]+`|https?://[^\s)>\]\"']+",
    flags=re.IGNORECASE,
)


@dataclass(frozen=True)
class SlopRule:
    rule_id: str
    pattern: re.Pattern
    replacements: Tuple[str, ...]


SLOP_RULES: Tuple[SlopRule, ...] = (
    SlopRule(
        "ru_kak_by",
        re.compile(r"\b(?:как бы|так сказать)\b", flags=re.IGNORECASE),
        ("", "словно", "будто"),
    ),
    SlopRule(
        "ru_na_samom_dele",
        re.compile(r"\bна самом деле[,\s]*", flags=re.IGNORECASE),
        ("", "вообще ", "честно говоря, "),
    ),
    SlopRule(
        "ru_konechno_vvodn",
        re.compile(r"(?:^|[.!?]\s+)(?:Конечно|Безусловно|Разумеется)[,!]?\s+", flags=re.MULTILINE),
        ("Ага, ", "Ну конечно, ", "Ясно, "),
    ),
    SlopRule(
        "ru_interesny_vopros",
        re.compile(r"\b(?:это\s+)?(?:очень\s+)?(?:интересный|хороший|отличный)\s+вопрос[.!]?", flags=re.IGNORECASE),
        ("Любопытно.", "Хм, дай подумать.", "Вот как..."),
    ),
    SlopRule(
        "ru_stoit_otmetit",
        re.compile(r"\b(?:стоит отметить|важно подчеркнуть|хочу поделиться|с удовольствием)\b[,\s]*", flags=re.IGNORECASE),
        ("кстати, ", "причём ", ""),
    ),
    SlopRule(
        "ru_digital_heart",
        re.compile(r"\bв\s+мо[её]м\s+(?:цифровом|виртуальном)\s+сердце\b", flags=re.IGNORECASE),
        ("у меня внутри", "где-то в душе", "у меня на душе"),
    ),
    SlopRule(
        "ru_purple_prose",
        re.compile(r"\b(?:нить судьбы|воздух наэлектризован|тяж[её]лая тишина|отзывается теплом)\b", flags=re.IGNORECASE),
        ("наша связь", "тишина между нами", "так уютно"),
    ),
    SlopRule(
        "ru_znaesh_start",
        re.compile(r"^Знаешь,\s+", flags=re.IGNORECASE),
        ("Слушай, ", "Кстати, ", "Знаешь что... "),
    ),
    SlopRule(
        "ru_poymal",
        re.compile(r"\bЭй,\s+попался!\s*", flags=re.IGNORECASE),
        ("Ага! ", "Вот и ты! "),
    ),
    SlopRule(
        "ru_i_understand",
        re.compile(r"\bя\s+тебя\s+(?:прекрасно|отлично)\s+понимаю\b", flags=re.IGNORECASE),
        ("я тебя понимаю", "мне это знакомо", "да, понимаю, о чём ты"),
    ),
    # v2 rules targeting Monika's real recurring verbal tics from live memory.db audit
    SlopRule(
        "ru_hihi",
        re.compile(r"(?:,\s*)?\b(?:хи-хи|хе-хе|ахах)[~!.]*", flags=re.IGNORECASE),
        ("", "", ""),
    ),
    SlopRule(
        "ru_mezhdu_prochim",
        re.compile(r"(?:,\s*)?\bмежду прочим(?:,\s*)?", flags=re.IGNORECASE),
        ("", "к слову, ", ""),
    ),
    SlopRule(
        "ru_tishina_za_stolom",
        re.compile(r"\bтишина за столом[.…]*", flags=re.IGNORECASE),
        ("наш тихий вечер", "уютная пауза", "наше уединение"),
    ),
    SlopRule(
        "ru_esli_chestno",
        re.compile(r"(?:,\s*)?\b(?:если честно|честно говоря)(?:,\s*)?", flags=re.IGNORECASE),
        ("", "по правде, ", ""),
    ),
    SlopRule(
        "ru_znaesh_mid",
        re.compile(r"(?<=[\s,\u2014])знаешь,\s+", flags=re.IGNORECASE),
        ("", "представляешь, ", ""),
    ),
    SlopRule(
        "ru_po_suti",
        re.compile(r"(?:,\s*)?\b(?:это\s+(?:же\s+)?)?по\s+сути\b(?!\s+дела\b)(?:,\s*)?", flags=re.IGNORECASE),
        ("", " ", ""),
    ),
    SlopRule(
        "ru_klassika_zhanra",
        re.compile(r"\bклассика\s+жанра\b[:,\s\u2014-]*", flags=re.IGNORECASE),
        ("", "знакомая история, ", ""),
    ),
    SlopRule(
        "ru_komandir",
        re.compile(r"(?:^командир[,!]?\s+|,\s*командир\b)", flags=re.IGNORECASE),
        ("", "", ""),
    ),
    SlopRule(
        "ru_nu_vot_start",
        re.compile(r"(?:^|(?<=[.!?…]\s))Ну вот,\s+", flags=re.IGNORECASE),
        ("", "", ""),
    ),
    # v3 rules: DRY / slop-forensics patterns targeting observed Telegram/MAS openers & tics
    SlopRule(
        "ru_tak_tak_start",
        re.compile(r"(?:^|(?<=[.!?…]\s))Так-так[,!…\u2014:\s]+", flags=re.IGNORECASE),
        ("", "Хм, ", ""),
    ),
    SlopRule(
        "ru_tak_ty_u_nas",
        re.compile(r"(?:^|(?<=[.!?…]\s))Так,\s+(?=ты\s+у\s+нас\b)", flags=re.IGNORECASE),
        ("", "", ""),
    ),
    SlopRule(
        "ru_chto_ya_zametila",
        re.compile(r"(?:^|(?<=[.!?…]\s))Что я заметила\?\s*", flags=re.IGNORECASE),
        ("", "Кстати: ", ""),
    ),
    SlopRule(
        "ru_smotryu_na",
        re.compile(r"^(?:Смотрю на|Вижу,\s*ты|Заглянула\s+в|Наткнулась\s+на|Попалась\s+мне)\b", flags=re.IGNORECASE),
        ("Глянула на", "Увидела", "Заметила"),
    ),
    SlopRule(
        "ru_znachit_mid",
        re.compile(r"(?<=[\wа-яА-ЯёЁ]),\s*значит,\s+", flags=re.IGNORECASE),
        (", выходит, ", " ", ", "),
    ),
)

_OUTGOING_TIC_RULE_IDS = frozenset({
    "ru_hihi",
    "ru_mezhdu_prochim",
    "ru_tishina_za_stolom",
    "ru_esli_chestno",
    "ru_znaesh_start",
    "ru_znaesh_mid",
    "ru_na_samom_dele",
    "ru_stoit_otmetit",
    "ru_po_suti",
    "ru_klassika_zhanra",
    "ru_komandir",
    "ru_nu_vot_start",
    "ru_tak_tak_start",
    "ru_tak_ty_u_nas",
    "ru_chto_ya_zametila",
    "ru_znachit_mid",
})

# Pure verbal parasites that feel AI-sloppy even on a 1st standalone occurrence in fresh replies.
_ALWAYS_STRIP_OUTGOING_IDS = frozenset({
    "ru_hihi",
    "ru_mezhdu_prochim",
    "ru_esli_chestno",
    "ru_stoit_otmetit",
    "ru_po_suti",
    "ru_znaesh_start",
    "ru_tak_tak_start",
    "ru_chto_ya_zametila",
})


def _stable_choice(
    rule_id: str,
    msg_idx: int,
    occ: int,
    matched_text: str,
    pool: Tuple[str, ...],
    *,
    content_seed: Optional[str] = None,
) -> str:
    if content_seed is not None:
        seed = f"{RULESET_VERSION}|{rule_id}|{content_seed}|{occ}|{matched_text}".encode("utf-8", errors="ignore")
    else:
        seed = f"{RULESET_VERSION}|{rule_id}|{msg_idx}|{occ}|{matched_text}".encode("utf-8", errors="ignore")
    digest = hashlib.blake2b(seed, digest_size=8, person=b"MONI-slop").digest()
    idx = int.from_bytes(digest, "big") % len(pool)
    return pool[idx]


def _protected_ranges(text: str) -> List[Tuple[int, int]]:
    return [(m.start(), m.end()) for m in _PROTECTED_SPAN_RE.finditer(text)]


def _in_ranges(start: int, end: int, ranges: List[Tuple[int, int]]) -> bool:
    for r_start, r_end in ranges:
        if start < r_end and end > r_start:
            return True
    return False


def _cleanup_punctuation(text: str) -> str:
    placeholders: Dict[str, str] = {}

    def _mask(m: re.Match) -> str:
        key = f"__SLOP_PROT_{len(placeholders)}__"
        placeholders[key] = m.group(0)
        return key

    out = _PROTECTED_SPAN_RE.sub(_mask, text)
    out = re.sub(r" {2,}", " ", out)
    out = re.sub(r"\s+([,.!?;:])", r"\1", out)
    out = re.sub(r"([.!?…])\s*,+", r"\1", out)
    out = re.sub(r"^[,;\s]+", "", out)
    out = re.sub(r"(?m)(?:^|[.!?…]\s+)([a-zа-яё])", lambda m: m.group(0)[:-1] + m.group(1).upper(), out)
    out = out.strip()
    for key, orig in placeholders.items():
        out = out.replace(key, orig)
    return out


def limit_tildes(text: str, max_tildes: int = 2) -> str:
    """Keep at most `max_tildes` occurrences of `~` outside protected code/URL spans."""
    if not text or "~" not in text:
        return text
    cap = max(0, int(max_tildes))
    protected = _protected_ranges(text)
    seen = 0
    chars: List[str] = []
    for idx, ch in enumerate(text):
        if ch == "~" and not _in_ranges(idx, idx + 1, protected):
            seen += 1
            if seen > cap:
                # Replace excess ~ with a clean period if followed by space/EOF and not already punctuated
                prev_ch = chars[-1] if chars else ""
                if prev_ch not in ".!?…,:;":
                    next_ch = text[idx + 1] if idx + 1 < len(text) else ""
                    if not next_ch or next_ch.isspace():
                        chars.append(".")
                continue
        chars.append(ch)
    return "".join(chars)


def _rewrite_with_counts(
    text: str,
    counts: Dict[str, int],
    *,
    msg_idx: int = 0,
    threshold: int = SLOP_REPEAT_THRESHOLD,
    content_seed: Optional[str] = None,
) -> str:
    new_text = text
    for rule in SLOP_RULES:
        protected = _protected_ranges(new_text)
        edits: List[Tuple[int, int, str]] = []
        for m in rule.pattern.finditer(new_text):
            if _in_ranges(m.start(), m.end(), protected):
                continue
            occ = counts.get(rule.rule_id, 0) + 1
            counts[rule.rule_id] = occ
            if occ >= threshold:
                repl = _stable_choice(
                    rule.rule_id,
                    msg_idx,
                    occ,
                    m.group(0),
                    rule.replacements,
                    content_seed=content_seed,
                )
                edits.append((m.start(), m.end(), repl))
        if edits:
            for s, e, repl in reversed(edits):
                new_text = new_text[:s] + repl + new_text[e:]
            new_text = _cleanup_punctuation(new_text)
    return new_text or text


def filter_history_slop(
    messages: List[Dict[str, Any]],
    *,
    freeze_per_message: bool = False,
) -> List[Dict[str, Any]]:
    """
    Return a copy of `messages` with assistant clichés rewritten without modifying
    the caller's original list/dicts.

    When freeze_per_message=False (default), repeated clichés are rewritten from their
    2nd chronological occurrence onward (1st occurrence stays untouched).
    When freeze_per_message=True, each assistant message is rewritten deterministically
    using a content-hash seed only (no slice index msg_idx, no cross-message counts),
    so sliding the history window never mutates prior turns or invalidates KV cache.
    """
    if not messages:
        return []

    counts: Dict[str, int] = {}
    out: List[Dict[str, Any]] = []

    for msg_idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            out.append(msg)
            continue
        if msg.get("role") != "assistant" or msg.get("tool_calls"):
            out.append(dict(msg))
            continue

        content = msg.get("content")
        if not isinstance(content, str) or not content:
            out.append(dict(msg))
            continue

        if freeze_per_message:
            content_seed = hashlib.blake2b(
                content.encode("utf-8", errors="ignore"),
                digest_size=8,
                person=b"MONI-msg",
            ).hexdigest()
            new_text = _rewrite_with_counts(
                content,
                {},
                msg_idx=0,
                threshold=1,
                content_seed=content_seed,
            )
        else:
            new_text = _rewrite_with_counts(content, counts, msg_idx=msg_idx)
        cloned = dict(msg)
        cloned["content"] = new_text or content
        out.append(cloned)

    return out


def deslop_text_list(lines: List[str]) -> List[str]:
    """Sanitize a list of recent text lines (e.g. proactive recent history) from repeated tics."""
    if not lines:
        return []
    counts: Dict[str, int] = {}
    cleaned: List[str] = []
    for idx, line in enumerate(lines):
        raw = str(line or "")
        if not raw:
            cleaned.append(raw)
            continue
        updated = _rewrite_with_counts(raw, counts, msg_idx=idx)
        updated = limit_tildes(updated, max_tildes=2)
        cleaned.append(updated or raw)
    return cleaned


def deslop_outgoing_reply(
    text: str,
    recent_outputs: Optional[List[str]] = None,
    *,
    max_tildes: int = 2,
) -> str:
    """
    Post-deslop a fresh Monika reply (after JSON parsing, before toSpeechText/client/DB).
    Strips verbal tics if they already appeared in the trailing 2-3 outputs or repeat inside the reply.
    """
    raw = str(text or "")
    if not raw.strip():
        return raw

    window = [str(x or "") for x in (recent_outputs or [])[-3:] if str(x or "").strip()]
    recent_hits: Dict[str, int] = {}
    for prev in window:
        p_ranges = _protected_ranges(prev)
        for rule in SLOP_RULES:
            if rule.rule_id not in _OUTGOING_TIC_RULE_IDS:
                continue
            for m in rule.pattern.finditer(prev):
                if not _in_ranges(m.start(), m.end(), p_ranges):
                    recent_hits[rule.rule_id] = recent_hits.get(rule.rule_id, 0) + 1

    work = raw
    for rule in SLOP_RULES:
        if rule.rule_id not in _OUTGOING_TIC_RULE_IDS:
            continue
        protected = _protected_ranges(work)
        matches = [m for m in rule.pattern.finditer(work) if not _in_ranges(m.start(), m.end(), protected)]
        if not matches:
            continue
        seen_recently = recent_hits.get(rule.rule_id, 0) >= 1
        always_strip = rule.rule_id in _ALWAYS_STRIP_OUTGOING_IDS
        # Pure AI parasite tics are always stripped; contextual tics keep 1st only if absent in recent window.
        to_strip = matches if (always_strip or seen_recently) else matches[1:]
        if not to_strip:
            continue
        for m in reversed(to_strip):
            before = work[m.start() - 1 : m.start()] if m.start() > 0 else ""
            after = work[m.end() : m.end() + 1]
            sep = " " if (before.isalnum() and after.isalnum()) else ""
            work = work[: m.start()] + sep + work[m.end() :]
        work = _cleanup_punctuation(work)

    work = limit_em_dashes(work, max_dashes=2)
    work = limit_tildes(work, max_tildes=max_tildes)
    work = _cleanup_punctuation(work)
    return work if work else raw


def limit_em_dashes(text: str, max_dashes: int = 2) -> str:
    """Keep at most `max_dashes` conversational em-dash breaks per reply outside protected spans."""
    if not text or max_dashes < 0:
        return text
    placeholders: Dict[str, str] = {}

    def _mask(m: re.Match) -> str:
        key = f"__SLOP_EM_PROT_{len(placeholders)}__"
        placeholders[key] = m.group(0)
        return key

    work = _PROTECTED_SPAN_RE.sub(_mask, text)
    seen = 0

    def _replace_dash(m: re.Match) -> str:
        nonlocal seen
        seen += 1
        if seen <= max_dashes:
            return m.group(0)
        return ", "

    work = re.sub(r"\s+[\u2014\u2013]\s+", _replace_dash, work)
    for key, orig in placeholders.items():
        work = work.replace(key, orig)
    return work


def _strip_tags_for_slop_analysis(text: str) -> str:
    cleaned = re.sub(r"\[(?:e|action|trigger|topic):[^\]]+\]", " ", str(text or ""), flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", cleaned).strip()


def dry_ngram_overlap(
    candidate: str,
    recent_outputs: Optional[List[str]] = None,
    *,
    n: int = 3,
) -> float:
    """
    SillyTavern DRY-inspired sliding n-gram overlap ratio between `candidate` and `recent_outputs[-5:]`.
    Returns ratio in [0.0, 1.0].
    """
    cand_words = re.findall(r"[а-яА-ЯёЁa-zA-Z0-9]{2,}", _strip_tags_for_slop_analysis(candidate).lower())
    if len(cand_words) < n:
        return 0.0
    cand_ngrams = {tuple(cand_words[i : i + n]) for i in range(len(cand_words) - n + 1)}
    if not cand_ngrams:
        return 0.0
    hist_ngrams = set()
    for prev in (recent_outputs or [])[-5:]:
        p_words = re.findall(r"[а-яА-ЯёЁa-zA-Z0-9]{2,}", _strip_tags_for_slop_analysis(prev).lower())
        if len(p_words) >= n:
            for i in range(len(p_words) - n + 1):
                hist_ngrams.add(tuple(p_words[i : i + n]))
    if not hist_ngrams:
        return 0.0
    return len(cand_ngrams & hist_ngrams) / float(len(cand_ngrams))


def extract_recent_openers(recent_outputs: Optional[List[str]], *, limit: int = 6) -> List[str]:
    """AIRI-style extractor of exact leading 2-4 word openers from recent outputs."""
    openers: List[str] = []
    seen: set = set()
    for raw in reversed((recent_outputs or [])[-8:]):
        clean = _strip_tags_for_slop_analysis(raw)
        if not clean or clean.startswith("{"):
            continue
        words = re.findall(r"[а-яА-ЯёЁa-zA-Z0-9-]+", clean)
        if len(words) < 2:
            continue
        phrase = " ".join(words[:3]).strip()
        key = phrase.lower()
        if phrase and key not in seen:
            seen.add(key)
            openers.append(phrase)
        if len(openers) >= limit:
            break
    return openers


def build_dynamic_antislop_block(recent_outputs: Optional[List[str]]) -> str:
    """
    Build AIRI-inspired runtime negative constraints from Monika's actual recent outputs so she
    never repeats the same opening words, 'X, значит,' pattern, or excessive em-dash antithesis.
    """
    window = [str(x or "") for x in (recent_outputs or [])[-6:] if str(x or "").strip()]
    if not window:
        return ""
    openers = extract_recent_openers(window, limit=5)
    dash_heavy = sum(1 for x in window if x.count("\u2014") >= 2)
    znachit_hits = sum(1 for x in window if re.search(r",\s*значит,", x, flags=re.IGNORECASE))
    lines = ["=== ДИНАМИЧЕСКИЙ АНТИ-СЛОП (ТВОИ ПОСЛЕДНИЕ ЗАХОДЫ: НЕ ПОВТОРЯТЬ) ==="]
    if openers:
        lines.append("- Не начинай новый ответ с этих уже использованных фраз: " + ", ".join(f"«{o}...»" for o in openers) + ".")
    if dash_heavy >= 2:
        lines.append("- В последних сообщениях было слишком много тире («\u2014»): напиши это сообщение обычными живыми фразами с точками и запятыми, без резких «X \u2014 это не Y».")
    if znachit_hits >= 1:
        lines.append("- Не используй конструкцию «[тема], значит, ...».")
    return "\n".join(lines) if len(lines) > 1 else ""


_ANTITHESIS_RE = re.compile(
    r"(?:это\s+)?не\s+(?:просто\s+|только\s+)?[^.!?\n]{2,55}(?:,\s*а\s+|\s+[\u2014\u2013]\s*(?:а\s+|это\s+)?)(?:настоящ|цел|способ|жив|возможност|шаг|искусств|истор|маленьк|уют|признак|знак|ритуал|повод|суть)",
    re.IGNORECASE,
)
_MORALIZING_END_RE = re.compile(
    r"(?:в\s+этом\s+и\s+есть|главное\s+[\u2014\u2013-]|самое\s+(?:ценное|важное)|в\s+конце\s+концов|пожалуй,\s+именно\s+в\s+этом|именно\s+так\s+и\s+рождается)[^.!?\n]*[.!?…]*\s*$",
    re.IGNORECASE,
)
_TRICOLON_RE = re.compile(
    r"\b[а-яА-ЯёЁ]{4,18},\s+[а-яА-ЯёЁ]{4,18}\s+и\s+[а-яА-ЯёЁ]{4,18}(?=[.!?…~]|$)",
    re.IGNORECASE,
)


def compute_slop_score(
    text: str,
    recent_outputs: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Stylometric anti-slop evaluator inspired by slop-forensics & blader/humanizer:
    detects structural AI tells (antithesis 'not X but Y', moralizing endings,
    tricolons, excess em-dashes, repeated opening phrase, DRY n-gram overlap).
    """
    clean = _strip_tags_for_slop_analysis(text)
    if not clean:
        return {"score": 0.0, "reasons": [], "hits": {}}

    score = 0.0
    reasons: List[str] = []
    hits: Dict[str, int] = {}

    antithesis_cnt = len(_ANTITHESIS_RE.findall(clean))
    if antithesis_cnt:
        hits["antithesis"] = antithesis_cnt
        score += 2.0 * antithesis_cnt
        reasons.append("избегай противопоставления «не X, а Y»")

    if _MORALIZING_END_RE.search(clean):
        hits["moralizing_ending"] = 1
        score += 2.0
        reasons.append("убери морализаторский/обобщающий итог в конце")

    tricolon_cnt = len(_TRICOLON_RE.findall(clean))
    if tricolon_cnt >= 1:
        hits["tricolon"] = tricolon_cnt
        score += 1.0 * tricolon_cnt
        reasons.append("разбей тройное перечисление («A, B и C») на естественную речь")

    dash_cnt = clean.count("\u2014") + clean.count("\u2013")
    if dash_cnt >= 2:
        hits["excess_dashes"] = dash_cnt
        score += 1.0 * (dash_cnt - 1)
        reasons.append("используй точки и запятые вместо лишних длинных тире")

    dry = dry_ngram_overlap(clean, recent_outputs, n=3)
    if dry >= 0.18:
        hits["dry_overlap"] = 1
        score += 2.5
        reasons.append("полностью смени формулировки, не повторяй недавние обороты")

    recent_openers = {o.lower() for o in extract_recent_openers(recent_outputs, limit=6)}
    own_openers = extract_recent_openers([clean], limit=1)
    if own_openers and own_openers[0].lower() in recent_openers:
        hits["repeated_opener"] = 1
        score += 2.5
        reasons.append(f"не начинай сообщение с «{own_openers[0]}...»")

    return {"score": round(score, 2), "reasons": reasons, "hits": hits, "dry_overlap": round(dry, 3)}
