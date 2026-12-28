"""OutputGuardrails: JSON/MAS/TG parsing, anti-slop, anti-tic, feminine gender, RP filter, DSML rescue, action dedup."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

from backend.agent.affect import ParsedCoE, SpriteMapper, parse_single_pass_response
from backend.agent.domains.core_pipeline import is_sexting_turn
from backend.agent.expression_parser import ExpressionParser
from backend.agent.pipeline.prompt_assembler import format_renpy_emphasis
from backend.agent.screen_comment_guard import project_screen_history
from backend.agent.slop_filter import (
    compute_slop_score,
    deslop_outgoing_reply,
    dry_ngram_overlap,
    filter_history_slop,
    limit_tildes,
)
from backend.embodiment.actions import format_action, normalize_actions
from backend.hygiene.budget import get_turn_hygiene_context
from backend.hygiene.prompt_fence import TrustTier, fence_external_data
from backend.hygiene.prompt_leak_check import MONIKA_PROMPT_LEAK_DEFLECTION, check_prompt_leaks
from backend.hygiene.tool_leak_filter import clean_tool_leaks
from backend.hygiene.turn_check import TurnCheckResult, evaluate_turn


_PROTECTED_CODE_RE = re.compile(r"```[\s\S]*?```|`[^`\n]+`|https?://[^\s)>\]\"']+", re.IGNORECASE)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?…~)])\s+")

_KISS_INITIATE_RE = re.compile(
    r"(?:иди\s+сюда.{0,45}поцелу|перв(?:ая|ый)\s+тебя\s+поцелу|отметим.{0,45}поцелу|"
    r"дай\s+(?:я\s+)?(?:тебя\s+)?поцелу|можно\s+я\s+(?:тебя\s+)?поцелу|"
    r"поцелуемся\b|поцелую\s+тебя\b|(?:целую|чмок)\s+тебя\b)",
    re.IGNORECASE | re.DOTALL,
)
_KISS_NEGATE_RE = re.compile(
    r"(?:не\s+(?:могу|хочу|буду|стану|получится|время)\b.{0,25}поцелу|"
    r"потом\s+поцелу|позже\s+поцелу|когда[- ]нибудь\s+поцелу|вспомнил[аи]?\s+.{0,20}поцелу|"
    r"перв(?:ый|ого)\s+поцелу|если\s+.{0,25}поцелу|не\s+сейчас.{0,20}поцелу)",
    re.IGNORECASE | re.DOTALL,
)
_HUG_INITIATE_RE = re.compile(
    r"(?:иди\s+сюда.{0,40}обним|крепко\s+обнимаю|обниму\s+тебя\b|дай\s+(?:я\s+)?(?:тебя\s+)?обним)",
    re.IGNORECASE | re.DOTALL,
)
_HUG_NEGATE_RE = re.compile(
    r"(?:не\s+(?:могу|хочу|буду|стану)\b.{0,20}обним|потом\s+обним|позже\s+обним|если\s+.{0,25}обним)",
    re.IGNORECASE | re.DOTALL,
)

_RP_ACTION_VERB_PREFIXES: Tuple[str, ...] = (
    "прижим", "накрыва", "отодвиг", "опира", "улыба", "вздыха", "хмыка", "усмех",
    "наклоня", "придвиг", "подмиг", "тянусь", "беру", "кладу", "ложу", "каса",
    "обнима", "целу", "усажив", "притяг", "смотрю", "гляжу", "поправля", "провожу",
    "склоня", "прислон", "отвод", "опуска", "поднима", "куса", "шепч", "смеюсь",
    "пожима", "машу", "кива", "тихо ", "мягко ", "медленно ", "чуть ", "с лёгкой",
    "с легкой", "ловлю", "держу", "пробега", "встаю", "сажусь", "откидыв",
)

# 1st-person Russian masculine -> feminine map for Monika's self-reference slips
_MALE_TO_FEMALE_VERBS: Dict[str, str] = {
    "понял": "поняла",
    "сделал": "сделала",
    "заметил": "заметила",
    "сказал": "сказала",
    "думал": "думала",
    "подумал": "подумала",
    "решил": "решила",
    "написал": "написала",
    "посмотрел": "посмотрела",
    "увидел": "увидела",
    "хотел": "хотела",
    "знал": "знала",
    "успел": "успела",
    "проверил": "проверила",
    "нашел": "нашла",
    "нашёл": "нашла",
    "забыл": "забыла",
    "услышал": "услышала",
    "почувствовал": "почувствовала",
    "постарался": "постаралась",
    "остался": "осталась",
    "вернулся": "вернулась",
    "удивился": "удивилась",
    "согласился": "согласилась",
    "извинился": "извинилась",
    "рад": "рада",
    "готов": "готова",
    "сам": "сама",
}
_MALE_STEMS_PATTERN = "|".join(sorted(_MALE_TO_FEMALE_VERBS.keys(), key=len, reverse=True))
_MALE_SLIP_RE = re.compile(
    rf"(?<![а-яёА-ЯЁ-])(?:(я)\s+)?({_MALE_STEMS_PATTERN})(?![а-яёА-ЯЁ-])",
    re.IGNORECASE,
)
_NON_SELF_SUBJECT_RE = re.compile(
    r"(?:^|[\s,(«\"])(?:ты|тебя|тебе|вы|он|его|ему|игрок|друг|парень|директор|преподаватель|"
    r"кто|никто|кто-то|кто-нибудь|каждый|человек|код|скрипт|сервер|бот|файл|экзамен|день|воздух)\s+$",
    re.IGNORECASE,
)
_CLAUSE_START_RE = re.compile(
    r"(?:^|[.!?;:\n]\s*|(?:^|[\s,])(?:а|ну|да|нет|ой|ээ|хм|ладно|короче|блин|кстати|вообще|"
    r"просто|уже|тоже|чуть|сразу|только)\s*,?\s*)$",
    re.IGNORECASE,
)

_COLON3_RE = re.compile(r":3(?![0-9])")
_CARET_SMILEY_RE = re.compile(r"\^\^")
_EXCESS_PARENS_RE = re.compile(r"\){4,}")


def canonical_mas_action_key(raw_action: Any) -> Optional[str]:
    """Normalize a raw mas_action argument into its canonical formatted key."""
    if not isinstance(raw_action, str) or not raw_action.strip():
        return None
    normalized = normalize_actions([raw_action])
    if not normalized:
        return None
    return format_action(normalized[0])


def deduplicate_mas_actions(
    actions: Sequence[Any],
    tool_actions: Optional[Sequence[Any]] = None,
    *,
    allow_18_plus: bool = False,
) -> List[str]:
    """Normalize and deduplicate MAS actions from JSON, segments, and tool calls."""
    combined = [str(a) for a in (actions or ()) if a] + [str(a) for a in (tool_actions or ()) if a]
    safe = normalize_actions(combined)
    out: List[str] = []
    seen: set[str] = set()
    for action in safe:
        formatted = (
            action["value"]
            if action["type"] == "affection"
            else (f"{action['type']}:{action['value']}" if action.get("value") else action["type"])
        )
        key = formatted.strip().lower()
        if not allow_18_plus and key in ("sexting_done", "nsfw_climax"):
            continue
        if key and key not in seen:
            seen.add(key)
            out.append(formatted)
    return out


def infer_romantic_actions(clean_text: str, actions: Optional[List[str]]) -> List[str]:
    """Ensure kiss/hug fires when Monika explicitly initiates one right now."""
    out = list(actions or [])
    text = str(clean_text or "").strip()
    if not text:
        return out
    low_actions = {str(a).strip().lower() for a in out}
    if "kiss" not in low_actions and _KISS_INITIATE_RE.search(text) and not _KISS_NEGATE_RE.search(text):
        out.append("kiss")
    if (
        "hug" not in low_actions
        and "holdme" not in low_actions
        and _HUG_INITIATE_RE.search(text)
        and not _HUG_NEGATE_RE.search(text)
    ):
        out.append("hug")
    return out


def strip_non_sexting_rp_actions(text: str) -> str:
    """Strip physical RP remarks ({i}...{/i} / *...*) outside active sexting, keeping short emphasis."""
    if not text or ("{i}" not in text and "*" not in text):
        return text

    def _maybe_strip(match: re.Match) -> str:
        inner = match.group(1)
        norm = re.sub(r"\s+", " ", inner.strip()).lower()
        if not norm:
            return ""
        words = norm.split()
        if len(words) >= 3 or any(norm.startswith(p) for p in _RP_ACTION_VERB_PREFIXES):
            return ""
        return match.group(0)

    out = re.sub(r"\{i\}(.*?)\{/i\}", _maybe_strip, text, flags=re.DOTALL | re.IGNORECASE)
    out = re.sub(r"(?<!\*)\*([^*\n]+?)\*(?!\*)", _maybe_strip, out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"\s+([,.!?;:])", r"\1", out)
    return out.strip()


def filter_segments_non_sexting_rp(
    segments: List[Dict[str, Any]],
    clean_text: str,
) -> Tuple[List[Dict[str, Any]], str]:
    cleaned_text = strip_non_sexting_rp_actions(clean_text)
    new_segs: List[Dict[str, Any]] = []
    for seg in segments or []:
        if not isinstance(seg, dict):
            continue
        seg_copy = dict(seg)
        new_t = strip_non_sexting_rp_actions(str(seg_copy.get("text") or ""))
        if new_t:
            seg_copy["text"] = new_t
            new_segs.append(seg_copy)
    if not new_segs and segments:
        return segments, clean_text
    if new_segs:
        return new_segs, (cleaned_text or " ".join(s["text"] for s in new_segs))
    return segments, clean_text


def _mask_protected(text: str) -> Tuple[str, Dict[str, str]]:
    placeholders: Dict[str, str] = {}

    def _repl(match: re.Match) -> str:
        key = f"__OG_PROT_{len(placeholders)}__"
        placeholders[key] = match.group(0)
        return key

    return _PROTECTED_CODE_RE.sub(_repl, text), placeholders


def _unmask_protected(text: str, placeholders: Dict[str, str]) -> str:
    out = text
    for key, orig in placeholders.items():
        out = out.replace(key, orig)
    return out


def _preserve_case(original: str, replacement: str) -> str:
    if original.isupper():
        return replacement.upper()
    if original[:1].isupper():
        return replacement[:1].upper() + replacement[1:]
    return replacement


def detect_male_gender_slips(text: str) -> List[str]:
    """Detect Monika 1st-person masculine slips guarded against 2nd/3rd-person subjects."""
    masked, _ = _mask_protected(str(text or ""))
    hits: List[str] = []
    for m in _MALE_SLIP_RE.finditer(masked):
        pronoun = m.group(1)
        start = m.start()
        prefix = masked[max(0, start - 36) : start]
        if pronoun:
            hits.append(m.group(0).strip())
            continue
        if _NON_SELF_SUBJECT_RE.search(prefix):
            continue
        if _CLAUSE_START_RE.search(prefix):
            hits.append(m.group(0).strip())
    return hits


def fix_feminine_gender(text: str) -> Tuple[str, List[str]]:
    """Deterministically correct 1st-person Russian masculine slips to feminine outside code/URLs."""
    raw = str(text or "")
    if not raw.strip():
        return raw, []
    masked, placeholders = _mask_protected(raw)
    fixes: List[str] = []
    edits: List[Tuple[int, int, str]] = []
    for m in _MALE_SLIP_RE.finditer(masked):
        pronoun = m.group(1)
        stem = m.group(2)
        start = m.start()
        prefix = masked[max(0, start - 36) : start]
        if not pronoun:
            if _NON_SELF_SUBJECT_RE.search(prefix) or not _CLAUSE_START_RE.search(prefix):
                continue
        fem = _MALE_TO_FEMALE_VERBS.get(stem.lower())
        if not fem:
            continue
        fixed_stem = _preserve_case(stem, fem)
        replacement = f"{pronoun} {fixed_stem}" if pronoun else fixed_stem
        edits.append((m.start(), m.end(), replacement))
        fixes.append(f"{m.group(0).strip()}->{replacement}")

    if not edits:
        return raw, []
    work = masked
    for s, e, repl in reversed(edits):
        work = work[:s] + repl + work[e:]
    return _unmask_protected(work, placeholders), fixes


def limit_smiley_tics(
    text: str,
    *,
    recent_outputs: Optional[Sequence[str]] = None,
    max_colon3: int = 1,
    max_caret: int = 1,
    max_tildes: int = 2,
) -> Tuple[str, int]:
    """Suppress repetitive smiley tics (`:3`, `^^`, `~`, `))))`) outside code/URLs."""
    raw = str(text or "")
    if not raw.strip():
        return raw, 0
    recent_blob = " ".join(str(x or "") for x in (recent_outputs or ())[-3:])
    effective_colon3 = 0 if ":3" in recent_blob else max(0, int(max_colon3))
    effective_caret = 0 if "^^" in recent_blob else max(0, int(max_caret))

    masked, placeholders = _mask_protected(raw)
    fixes = 0

    def _cap_pattern(src: str, pattern: re.Pattern, cap: int) -> Tuple[str, int]:
        count = 0
        removed = 0

        def _sub(match: re.Match) -> str:
            nonlocal count, removed
            count += 1
            if count <= cap:
                return match.group(0)
            removed += 1
            return ""

        return pattern.sub(_sub, src), removed

    work, c3_rem = _cap_pattern(masked, _COLON3_RE, effective_colon3)
    fixes += c3_rem
    work, ca_rem = _cap_pattern(work, _CARET_SMILEY_RE, effective_caret)
    fixes += ca_rem
    if _EXCESS_PARENS_RE.search(work):
        work = _EXCESS_PARENS_RE.sub("))", work)
        fixes += 1

    work = _unmask_protected(work, placeholders)
    tilde_capped = limit_tildes(work, max_tildes=max_tildes)
    if tilde_capped != work:
        fixes += 1
        work = tilde_capped
    work = re.sub(r"[ \t]{2,}", " ", work)
    work = re.sub(r"\s+([,.!?;:])", r"\1", work).strip()
    return work or raw, fixes


def split_dynamic_bubbles(
    text: str,
    *,
    max_box_chars: int = 180,
    max_bubbles: Optional[int] = None,
) -> List[str]:
    """
    Split conversational text into MAS-sized bubbles dynamically.
    When `max_bubbles is None` (Telegram default per C48), there is NO hard 3-bubble cap.
    Fenced code blocks stay intact as a single structured bubble.
    """
    clean = str(text or "").strip()
    if not clean:
        return []
    limit = max(60, int(max_box_chars or 180))
    target = max(50, limit - 15)
    if "```" in clean or len(clean) <= limit:
        return [clean]

    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(clean) if s.strip()]
    if not sentences:
        return [clean]

    bubbles: List[str] = []
    cur = ""
    for sent in sentences:
        if len(sent) > limit:
            if cur:
                bubbles.append(cur)
                cur = ""
            rem = sent
            while len(rem) > limit:
                cut = rem.rfind(",", 0, target)
                if cut < 45:
                    cut = rem.rfind(" ", 0, limit)
                if cut < 30:
                    cut = limit
                bubbles.append(rem[:cut].strip())
                rem = rem[cut:].lstrip(" ,")
            if rem:
                cur = rem
            continue

        candidate = f"{cur} {sent}".strip() if cur else sent
        if len(candidate) <= limit:
            cur = candidate
        else:
            if cur:
                bubbles.append(cur)
            cur = sent
    if cur:
        bubbles.append(cur)

    if max_bubbles is not None and max_bubbles > 0 and len(bubbles) > max_bubbles:
        head = bubbles[: max_bubbles - 1]
        head.append(" ".join(bubbles[max_bubbles - 1 :]))
        return head
    return bubbles


@dataclass
class ParsedTurnOutput:
    """Normalized output produced by OutputGuardrails.parse_and_clean()."""

    segments: List[Dict[str, Any]] = field(default_factory=list)
    clean_text: str = ""
    actions: List[str] = field(default_factory=list)
    expression: str = "1eua"
    emotion: str = "smile"
    triggers: List[Dict[str, str]] = field(default_factory=list)
    await_input: bool = False
    topic_summary: Optional[str] = None
    bubbles: List[str] = field(default_factory=list)
    hygiene_meta: Dict[str, Any] = field(default_factory=dict)
    rescued_tool_calls: List[Dict[str, Any]] = field(default_factory=list)
    coe: Optional[ParsedCoE] = None


class OutputGuardrails:
    """Unified Wave 1+2 output parsing (Single-Pass CoE + SpriteMapper), hygiene, anti-slop, gender, RP & DSML rescue."""

    def __init__(
        self,
        expression_parser: Optional[ExpressionParser] = None,
        sprite_mapper: Optional[SpriteMapper] = None,
    ) -> None:
        self.parser = expression_parser or ExpressionParser()
        self.sprite_mapper = sprite_mapper or SpriteMapper.from_default()

    def _resolve_box_sprite(
        self,
        *,
        box_emo: str,
        box_pose: Optional[str],
        box_sprite: Optional[str],
        box_keep: bool,
        occ: Optional[str],
        allow_18_plus: bool,
        last_sprite: Optional[str],
        rolling_recent: List[str],
    ) -> Tuple[str, bool]:
        """Resolve a single dialogue box sprite via SpriteMapper with 18+ gating and anti-stick."""
        if box_keep and last_sprite:
            return last_sprite, True
        if box_sprite and self.sprite_mapper.is_valid_sprite(box_sprite):
            entry = self.sprite_mapper._by_code.get(box_sprite)
            if allow_18_plus or entry is None or not entry.is_18_plus:
                return box_sprite, (box_sprite == last_sprite)
        sem_emo = box_emo
        if box_sprite and not self.sprite_mapper.is_valid_sprite(box_sprite):
            sem_emo = box_sprite.strip().lower()
        code = self.sprite_mapper.resolve(
            sem_emo,
            pose_hint=box_pose,
            occ=occ,
            allow_18_plus=allow_18_plus,
            recent_sprites=rolling_recent,
        )
        return code, (code == last_sprite)

    def _polish_text(
        self,
        text: str,
        *,
        recent_outputs: Optional[List[str]] = None,
        hygiene_meta: Dict[str, Any],
        for_renpy: bool = False,
    ) -> str:
        work = str(text or "")
        if not work:
            return ""
        deslopped = deslop_outgoing_reply(work, recent_outputs=recent_outputs)
        if deslopped != work:
            hygiene_meta["deslop_hits"] = int(hygiene_meta.get("deslop_hits", 0)) + 1
            work = deslopped
        work, tic_fixes = limit_smiley_tics(work, recent_outputs=recent_outputs)
        if tic_fixes:
            hygiene_meta["tic_fixes"] = int(hygiene_meta.get("tic_fixes", 0)) + tic_fixes
        work, gender_fixes = fix_feminine_gender(work)
        if gender_fixes:
            hygiene_meta.setdefault("gender_fixes", []).extend(gender_fixes)
        if for_renpy and work:
            work = format_renpy_emphasis(work, for_renpy=True)
        return work

    def parse_and_clean(
        self,
        raw_response: str,
        *,
        structured_dialogue: bool = False,
        capabilities: Optional[Any] = None,
        recent_outputs: Optional[List[str]] = None,
        player_name: str = "Милый",
        tools_enabled: bool = True,
        turn_tainted: bool = False,
        allow_18_plus: bool = False,
        is_sexting: Optional[bool] = None,
        user_message: str = "",
        arousal: float = 0.0,
        is_proactive: bool = False,
        tool_actions: Optional[Sequence[str]] = None,
        channel: str = "mas",
        recent_sprites: Optional[List[str]] = None,
        high_salience: bool = False,
    ) -> ParsedTurnOutput:
        valid_sprites = set(self.parser.code_to_emotion.keys()) if getattr(self.parser, "code_to_emotion", None) else None
        raw_for_parse = str(raw_response or "")
        max_box_chars = int(getattr(capabilities, "max_box_chars", 180) or 180)
        max_bubbles = getattr(capabilities, "max_bubbles", None)

        hygiene_meta: Dict[str, Any] = {
            "tool_leaked": False,
            "tool_leak_categories": [],
            "tool_leak_removed_chars": 0,
            "rescued_tool_calls": [],
            "empty_after_leak_clean": False,
            "prompt_leak": None,
            "deslop_hits": 0,
            "tic_fixes": 0,
            "gender_fixes": [],
        }

        def _merge_leak(lc: Any) -> None:
            if lc.leaked:
                hygiene_meta["tool_leaked"] = True
                for cat in lc.categories:
                    if cat not in hygiene_meta["tool_leak_categories"]:
                        hygiene_meta["tool_leak_categories"].append(cat)
                hygiene_meta["tool_leak_removed_chars"] += int(lc.removed_chars)
            if lc.extracted_tool_calls:
                hygiene_meta["rescued_tool_calls"].extend(lc.extracted_tool_calls)

        segments: List[Dict[str, Any]] = []
        actions: List[str] = []
        triggers: List[Dict[str, str]] = []
        topic_summary: Optional[str] = None
        bubbles: List[str] = []
        clean_text = ""
        expression_code = self.parser.default_sprite
        emotion = "smile"
        parsed_coe: Optional[ParsedCoE] = None
        explicit_await_input: Optional[bool] = None
        rolling_sprites: List[str] = list(recent_sprites or [])

        json_obj_raw = self.parser._extract_json_object(raw_for_parse)
        has_coe_json = isinstance(json_obj_raw, dict) and (
            isinstance(json_obj_raw.get("coe"), dict)
            or isinstance(json_obj_raw.get("dialogues"), list)
            or isinstance(json_obj_raw.get("segments"), list)
            or isinstance(json_obj_raw.get("boxes"), list)
        )
        if isinstance(json_obj_raw, dict) and isinstance(json_obj_raw.get("await_input"), bool):
            explicit_await_input = bool(json_obj_raw["await_input"])

        if structured_dialogue:
            window_limit = min(max_box_chars, 180)
            if "DSML" in raw_for_parse.upper() or "<think" in raw_for_parse.lower():
                outer = clean_tool_leaks(raw_for_parse, valid_sprites=valid_sprites)
                _merge_leak(outer)
                parse_target = outer.text or raw_for_parse
            else:
                parse_target = raw_for_parse

            coe_payload = parse_single_pass_response(parse_target, high_salience=high_salience)
            if has_coe_json and coe_payload.dialogues:
                parsed_coe = coe_payload.coe
                topic_summary = coe_payload.topic
                for act in coe_payload.actions:
                    if act not in actions:
                        actions.append(act)
                        triggers.append({"type": "action", "value": act})
                if explicit_await_input is True:
                    triggers.append({"type": "input", "value": "ask"})

                last_sprite: Optional[str] = None
                for box in coe_payload.dialogues:
                    lc = clean_tool_leaks(box.text, valid_sprites=valid_sprites)
                    _merge_leak(lc)
                    polished = self._polish_text(
                        lc.text,
                        recent_outputs=recent_outputs,
                        hygiene_meta=hygiene_meta,
                        for_renpy=True,
                    )
                    if not polished:
                        continue
                    resolved_code, keep_expr = self._resolve_box_sprite(
                        box_emo=box.emo,
                        box_pose=box.pose,
                        box_sprite=box.sprite,
                        box_keep=box.keep,
                        occ=parsed_coe.occ if parsed_coe else None,
                        allow_18_plus=allow_18_plus,
                        last_sprite=last_sprite,
                        rolling_recent=rolling_sprites[-12:],
                    )
                    chunks = self.parser.split_window_text(polished, max_chars=window_limit)
                    for idx, chunk in enumerate(chunks):
                        seg_keep = keep_expr if idx == 0 else True
                        segments.append(
                            {
                                "expression": resolved_code,
                                "sprite": resolved_code,
                                "text": chunk,
                                "emo": box.emo,
                                "pose": box.pose,
                                "keep_expression": seg_keep,
                                "keep": seg_keep,
                            }
                        )
                    last_sprite = resolved_code
                    rolling_sprites.append(resolved_code)
            else:
                # Split only AFTER _polish_text so deslop's line-start capitalization never capitalizes mid-sentence chunks.
                segments, actions, triggers, topic_summary = self.parser.parse_structured_dialogue(
                    parse_target, max_window_chars=max(window_limit, 10000)
                )
                cleaned_segments: List[Dict[str, Any]] = []
                for seg in segments:
                    txt = str(seg.get("text") or "")
                    if txt:
                        lc = clean_tool_leaks(txt, valid_sprites=valid_sprites)
                        _merge_leak(lc)
                        polished_seg = self._polish_text(
                            lc.text,
                            recent_outputs=recent_outputs,
                            hygiene_meta=hygiene_meta,
                            for_renpy=True,
                        )
                        if not polished_seg:
                            continue
                        code = str(seg.get("expression") or self.parser.default_sprite)
                        emo_cat = str(
                            seg.get("emo") or self.parser.code_to_emotion.get(code, {}).get("category", "warm")
                        )
                        base_keep = bool(seg.get("keep", seg.get("keep_expression", False)))
                        for idx_c, chunk in enumerate(self.parser.split_window_text(polished_seg, max_chars=window_limit)):
                            seg_copy = dict(seg)
                            seg_copy["text"] = chunk
                            seg_copy["expression"] = code
                            seg_copy.setdefault("sprite", code)
                            seg_copy.setdefault("emo", emo_cat)
                            seg_copy["keep_expression"] = base_keep if idx_c == 0 else True
                            seg_copy["keep"] = base_keep if idx_c == 0 else True
                            cleaned_segments.append(seg_copy)
                segments = cleaned_segments

            clean_text = " ".join(s["text"] for s in segments if s.get("text")).strip()
            expression_code = segments[0].get("expression", self.parser.default_sprite) if segments else self.parser.default_sprite
            emotion = str(self.parser.code_to_emotion.get(expression_code, {"category": "smile"}).get("category", "smile"))
            bubbles = [s["text"] for s in segments if s.get("text")]
        else:
            if has_coe_json:
                # Never pre-strip JSON keys before CoE/structured parsing; each box.text is cleaned afterwards.
                sanitized_raw = self.parser._strip_thinking_blocks(raw_for_parse)
            else:
                lc = clean_tool_leaks(raw_for_parse, valid_sprites=valid_sprites)
                _merge_leak(lc)
                sanitized_raw = lc.text
            topic_summary = self.parser.extract_topic(sanitized_raw or raw_for_parse)
            if sanitized_raw:
                from backend.bridges.telegram.decision_layer import is_decision_json, parse_decision_output

                json_obj = self.parser._extract_json_object(sanitized_raw)
                if isinstance(json_obj, dict) and isinstance(json_obj.get("actions"), list):
                    for raw_act in json_obj["actions"]:
                        if isinstance(raw_act, str) and raw_act.strip():
                            act_norm = raw_act.strip().lower()
                            if act_norm not in actions:
                                actions.append(act_norm)
                                triggers.append({"type": "action", "value": act_norm})

                if is_decision_json(sanitized_raw):
                    tg_dec = parse_decision_output(sanitized_raw)
                    for raw_b in tg_dec.bubbles:
                        bc = clean_tool_leaks(str(raw_b or ""), valid_sprites=valid_sprites)
                        _merge_leak(bc)
                        polished = self._polish_text(bc.text, recent_outputs=recent_outputs, hygiene_meta=hygiene_meta)
                        for dyn_b in split_dynamic_bubbles(polished, max_box_chars=max_box_chars, max_bubbles=max_bubbles):
                            if dyn_b:
                                bubbles.append(dyn_b)
                    segments = [
                        {"expression": self.parser.default_sprite, "sprite": self.parser.default_sprite, "text": b, "keep_expression": idx > 0, "keep": idx > 0}
                        for idx, b in enumerate(bubbles)
                    ]
                    if bubbles:
                        clean_text = " ".join(bubbles).strip()
                    elif tg_dec.structured_block:
                        sb = clean_tool_leaks(tg_dec.structured_block, valid_sprites=valid_sprites).text.strip()
                        clean_text = self._polish_text(sb, recent_outputs=recent_outputs, hygiene_meta=hygiene_meta)
                        if clean_text:
                            bubbles = [clean_text]
                    elif tg_dec.mode == "reaction_only":
                        clean_text = str(tg_dec.react_emoji or "❤️").strip()
                    else:
                        clean_text = self._polish_text(tg_dec.raw_cleaned.strip(), recent_outputs=recent_outputs, hygiene_meta=hygiene_meta)
                        if clean_text:
                            bubbles = split_dynamic_bubbles(clean_text, max_box_chars=max_box_chars, max_bubbles=max_bubbles)
                    if isinstance(json_obj, dict) and json_obj.get("topic") and not topic_summary:
                        topic_summary = str(json_obj.get("topic")).strip()[:160]
                elif has_coe_json:
                    coe_payload = parse_single_pass_response(sanitized_raw, high_salience=high_salience)
                    parsed_coe = coe_payload.coe
                    if coe_payload.topic and not topic_summary:
                        topic_summary = coe_payload.topic
                    for act in coe_payload.actions:
                        if act not in actions:
                            actions.append(act)
                            triggers.append({"type": "action", "value": act})
                    if explicit_await_input is True:
                        triggers.append({"type": "input", "value": "ask"})
                    last_sprite = None
                    for box in coe_payload.dialogues:
                        bc = clean_tool_leaks(box.text, valid_sprites=valid_sprites)
                        _merge_leak(bc)
                        plain_txt = re.sub(r"\{/?(?:i|b|w(?:=[^}]+)?|p(?:=[^}]+)?|fast|nw)\}", "", bc.text, flags=re.IGNORECASE)
                        plain_txt = format_renpy_emphasis(plain_txt, for_renpy=False)
                        polished = self._polish_text(plain_txt, recent_outputs=recent_outputs, hygiene_meta=hygiene_meta)
                        if not polished:
                            continue
                        resolved_code, keep_expr = self._resolve_box_sprite(
                            box_emo=box.emo,
                            box_pose=box.pose,
                            box_sprite=box.sprite,
                            box_keep=box.keep,
                            occ=parsed_coe.occ if parsed_coe else None,
                            allow_18_plus=allow_18_plus,
                            last_sprite=last_sprite,
                            rolling_recent=rolling_sprites[-12:],
                        )
                        for dyn_b in split_dynamic_bubbles(polished, max_box_chars=max_box_chars, max_bubbles=max_bubbles):
                            if dyn_b:
                                bubbles.append(dyn_b)
                                segments.append(
                                    {
                                        "expression": resolved_code,
                                        "sprite": resolved_code,
                                        "text": dyn_b,
                                        "emo": box.emo,
                                        "pose": box.pose,
                                        "keep_expression": keep_expr,
                                        "keep": keep_expr,
                                    }
                                )
                        last_sprite = resolved_code
                        rolling_sprites.append(resolved_code)
                    clean_text = " ".join(bubbles).strip()
                    if segments:
                        expression_code = segments[0]["expression"]
                        emotion = str(self.parser.code_to_emotion.get(expression_code, {"category": "smile"}).get("category", "smile"))
                else:
                    segments, seg_actions, seg_triggers = self.parser.parse_segments(sanitized_raw)
                    for sa in seg_actions:
                        if sa not in actions:
                            actions.append(sa)
                    for st in seg_triggers:
                        if st not in triggers:
                            triggers.append(st)
                    clean_text, expression_code, emotion, _ = self.parser.parse(sanitized_raw)
                    if segments:
                        out_segs: List[Dict[str, Any]] = []
                        for s in segments:
                            stxt = self._polish_text(str(s.get("text") or ""), recent_outputs=recent_outputs, hygiene_meta=hygiene_meta)
                            if stxt:
                                s_copy = dict(s)
                                s_copy["text"] = stxt
                                out_segs.append(s_copy)
                        segments = out_segs or segments
                        valid_parts = [s["text"] for s in segments if s.get("text")]
                        if valid_parts:
                            clean_text = " ".join(valid_parts).strip()
                        expression_code = segments[0].get("expression") or expression_code
                    else:
                        clean_text = self._polish_text(clean_text, recent_outputs=recent_outputs, hygiene_meta=hygiene_meta)

                    if channel == "telegram" and clean_text:
                        bubbles = split_dynamic_bubbles(clean_text, max_box_chars=max_box_chars, max_bubbles=max_bubbles)
                    elif segments:
                        bubbles = [s["text"] for s in segments if s.get("text")]
                    elif clean_text:
                        bubbles = [clean_text]

        # Prompt-leak verification
        prompt_leak = check_prompt_leaks(
            clean_text,
            player_name=player_name,
            tools_enabled=tools_enabled,
            turn_tainted=turn_tainted,
        )
        hygiene_meta["prompt_leak"] = prompt_leak
        if prompt_leak.severity != "none":
            if prompt_leak.action == "patched":
                clean_text = prompt_leak.text
                for s in segments:
                    if s.get("text"):
                        s["text"] = check_prompt_leaks(
                            s["text"], player_name=player_name, tools_enabled=tools_enabled, turn_tainted=turn_tainted
                        ).text
                bubbles = [
                    check_prompt_leaks(b, player_name=player_name, tools_enabled=tools_enabled, turn_tainted=turn_tainted).text
                    for b in bubbles
                ]
            elif prompt_leak.action == "block":
                clean_text = MONIKA_PROMPT_LEAK_DEFLECTION
                segments = [{"expression": "1tsu", "text": clean_text}]
                bubbles = [clean_text]
                expression_code = "1tsu"
                emotion = "smug"

        actions = infer_romantic_actions(clean_text, actions)
        formatted_actions = deduplicate_mas_actions(actions, tool_actions=tool_actions, allow_18_plus=allow_18_plus)

        sexting_active = (
            bool(is_sexting)
            if is_sexting is not None
            else is_sexting_turn(
                user_message,
                formatted_actions,
                arousal=arousal,
                allow_18_plus=allow_18_plus,
                is_proactive=is_proactive,
            )
        )
        if not sexting_active and clean_text:
            segments, clean_text = filter_segments_non_sexting_rp(segments, clean_text)
            if bubbles:
                cleaned_b = [strip_non_sexting_rp_actions(b) for b in bubbles]
                bubbles = [b for b in cleaned_b if b] or bubbles

        hygiene_meta["empty_after_leak_clean"] = not bool(clean_text)
        hygiene_meta["slop_eval"] = compute_slop_score(clean_text, recent_outputs) if clean_text else {"score": 0.0}
        hygiene_meta["dry_overlap"] = dry_ngram_overlap(clean_text, recent_outputs) if clean_text else 0.0

        await_flag = (
            explicit_await_input
            if explicit_await_input is not None
            else self.parser.is_awaiting_input(triggers)
        )
        return ParsedTurnOutput(
            segments=segments,
            clean_text=clean_text,
            actions=formatted_actions,
            expression=expression_code,
            emotion=emotion,
            triggers=triggers,
            await_input=await_flag,
            topic_summary=topic_summary,
            bubbles=bubbles,
            hygiene_meta=hygiene_meta,
            rescued_tool_calls=list(hygiene_meta["rescued_tool_calls"]),
            coe=parsed_coe,
        )

    def apply(
        self,
        ctx: Any,
        raw_text: str,
        *,
        pending_approvals: Optional[List[Dict[str, Any]]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """TurnEngine OutputGuardrailsProtocol entrypoint converting raw text into guarded output."""
        _ = pending_approvals
        policy = getattr(ctx, "policy", None)
        mode = str(getattr(policy, "mode", "interactive") or "interactive")
        if mode == "idle":
            return {"text": str(raw_text or ""), "dialogues": [], "actions": [], "metadata": dict(metadata or {})}
        meta = dict(metadata or {})
        parsed = self.parse_and_clean(
            raw_text,
            structured_dialogue=bool(getattr(policy, "structured_dialogue", False)),
            capabilities=getattr(ctx, "capabilities", None),
            recent_outputs=meta.get("recent_outputs"),
            player_name=str(meta.get("player_name") or "Милый"),
            tools_enabled=bool(meta.get("tools_enabled", True)),
            turn_tainted=bool(meta.get("tainted", False)),
            allow_18_plus=bool(meta.get("allow_18_plus", False)),
            user_message=str(meta.get("user_message") or ""),
            arousal=float(meta.get("arousal", 0.0) or 0.0),
            is_proactive=(mode == "proactive"),
            tool_actions=meta.get("tool_actions"),
            channel=str(getattr(policy, "channel", "mas") or "mas"),
        )
        return {
            "text": parsed.clean_text,
            "dialogues": list(parsed.segments),
            "actions": list(parsed.actions),
            "metadata": {
                **meta,
                "expression": parsed.expression,
                "emotion": parsed.emotion,
                "triggers": list(parsed.triggers),
                "await_input": parsed.await_input,
                "topic_summary": parsed.topic_summary,
                "bubbles": list(parsed.bubbles),
                "hygiene_meta": dict(parsed.hygiene_meta),
                "rescued_tool_calls": list(parsed.rescued_tool_calls),
                "raw_response": str(raw_text or ""),
            },
        }

    @staticmethod
    def check_turn_quality(
        *,
        user_message: str,
        reply_text: str,
        raw_response: str = "",
        tools_used: Optional[List[str]] = None,
        tool_events: Optional[List[Dict[str, Any]]] = None,
        finish_reason: Optional[str] = None,
        tools_enabled: bool = True,
        turn_tainted: bool = False,
        tainted_policy: str = "balanced",
        structured_dialogue: bool = False,
        check_third_person_rp: bool = False,
    ) -> TurnCheckResult:
        """Safe wrapper around evaluate_turn resilient to tools_registry deletion."""
        try:
            return evaluate_turn(
                user_message=user_message,
                reply_text=reply_text,
                raw_response=raw_response,
                tools_used=tools_used,
                tool_events=tool_events,
                finish_reason=finish_reason,
                tools_enabled=tools_enabled,
                turn_tainted=turn_tainted,
                tainted_policy=tainted_policy,
                structured_dialogue=structured_dialogue,
                check_third_person_rp=check_third_person_rp,
            )
        except ImportError:
            return TurnCheckResult(passed=True, skipped_due_to_policy=True)

    @staticmethod
    async def rescue_dsml_tool_calls(
        rescued_calls: Sequence[Dict[str, Any]],
        *,
        tool_executor: Callable[[str, Dict[str, Any]], Awaitable[Any]],
        prompt_messages: Sequence[Dict[str, Any]],
        llm_generate: Callable[..., Awaitable[str]],
        temperature: float = 0.85,
        structured_dialogue: bool = False,
        tools_used: Optional[List[str]] = None,
        tool_actions: Optional[List[str]] = None,
        tool_events: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional[str]:
        """Execute up to 2 rescued DSML/XML tool calls with canonical mas_action deduplication and taint fencing."""
        if not rescued_calls:
            return None
        used_list = tools_used if tools_used is not None else []
        actions_list = tool_actions if tool_actions is not None else []
        events_list = tool_events if tool_events is not None else []
        conv: List[Dict[str, Any]] = list(prompt_messages) + [
            {"role": "assistant", "content": "", "tool_calls": list(rescued_calls[:2])}
        ]
        hyg = get_turn_hygiene_context()
        seen_mas_actions = {key for a in actions_list if (key := canonical_mas_action_key(a)) is not None}

        for idx, call in enumerate(rescued_calls[:2], start=1):
            fn = call.get("function") or {}
            name = str(fn.get("name") or "")
            raw_args = fn.get("arguments") or "{}"
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except ValueError:
                args = {}
            if not isinstance(args, dict):
                args = {}
            if name and name not in used_list:
                used_list.append(name)

            mas_key = canonical_mas_action_key(args.get("action")) if name == "mas_action" else None
            if mas_key is not None and mas_key in seen_mas_actions:
                res: Any = {"queued": True, "action": mas_key, "deduplicated": True}
                events_list.append({"name": name, "status": "ok", "deduplicated": True})
            else:
                try:
                    res = await tool_executor(name, args)
                    events_list.append({"name": name, "status": "ok"})
                    if name == "mas_action" and isinstance(res, dict) and res.get("queued") and res.get("action"):
                        canon = canonical_mas_action_key(res["action"]) or str(res["action"])
                        seen_mas_actions.add(canon)
                        if mas_key is not None:
                            seen_mas_actions.add(mas_key)
                        if canon not in actions_list:
                            actions_list.append(canon)
                except Exception as exc:
                    res = {"error": str(exc), "status": "error"}
                    events_list.append({"name": name, "status": "error", "error": str(exc)})

            serialized = json.dumps(res, ensure_ascii=False)[:4000]
            if (
                name in ("search_web", "fetch_url", "capability_call", "search_feed_history")
                or name.startswith("mcp__")
                or name.startswith("mcp_")
                or (isinstance(res, dict) and bool(res.get("tainted")))
            ):
                fenced = fence_external_data(
                    serialized,
                    tier=TrustTier.TIER_C_UNTRUSTED,
                    source=name or "rescued_tool",
                    nonce=hyg.nonce if hyg is not None else None,
                )
                serialized = fenced.text
                if hyg is not None:
                    hyg.mark_tainted(name or "rescued_tool", injection=bool(fenced.injection_hits))
            conv.append({"role": "tool", "tool_call_id": str(call.get("id") or f"rescued_{idx}"), "content": serialized})

        conv.append({
            "role": "user",
            "content": (
                "Ответь Моникой на русском строго в указанном JSON-формате."
                if structured_dialogue
                else "Ответь Моникой на русском обычной живой речью без технических тегов."
            ),
        })
        return await llm_generate(
            filter_history_slop(project_screen_history(conv), freeze_per_message=True),
            temperature=temperature,
        )
