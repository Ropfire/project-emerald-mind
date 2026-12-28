"""Single-Pass Chain-of-Emotions (CoE) appraisal parser for LLM turn outputs.

Extracts the compact leading `coe` block (`occ`, `spark`, `d_pad`), dialogue
boxes (`dialogues[]`), actions, optional proactive `topic`, and `await_input`
from raw LLM responses. Clamps `d_pad` safely, rejects NaN/Inf/non-numeric
values, and falls back gracefully on malformed or non-JSON outputs.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
import re
from typing import Any, Mapping, Optional

try:
    from backend.agent.affect.models import ParsedCoE  # type: ignore[import-not-found]
except (ImportError, AttributeError):

    @dataclass
    class ParsedCoE:
        """Parsed Single-Pass CoE header emitted before dialogues[]."""

        occ: str = "neutral"
        spark: str = ""
        d_pad: tuple[float, float, float] = (0.0, 0.0, 0.0)


@dataclass
class DialogueBox:
    """Single MAS dialogue window beat with emotion, pose hint, and sprite."""

    text: str
    emo: str = "neutral"
    pose: str | None = None
    keep: bool = False
    sprite: str | None = None


@dataclass
class ParsedTurnPayload:
    """Structured turn payload returned by Single-Pass CoE parsing."""

    coe: ParsedCoE
    dialogues: list[DialogueBox]
    actions: list[str]
    topic: str | None = None
    await_input: bool = True


_NORMAL_DELTA_CAP = 0.35
_HIGH_SALIENCE_DELTA_CAP = 0.65

_THINK_BLOCK_RE = re.compile(
    r"<(?:think|thinking|thought|reasoning)\b[^>]*>[\s\S]*?</(?:think|thinking|thought|reasoning)>",
    re.IGNORECASE,
)
_UNCLOSED_THINK_RE = re.compile(
    r"<(?:think|thinking|thought|reasoning)\b[^>]*>[\s\S]*$",
    re.IGNORECASE,
)
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_INLINE_TAG_RE = re.compile(r"\[(?:e|action|trigger|topic):[^\]]+\]", re.IGNORECASE)
_AWAIT_TAG_RE = re.compile(r"\[(?:ask_input|await_input|ask_player)\]", re.IGNORECASE)
_INLINE_ACTION_RE = re.compile(r"\[action:([a-zA-Z0-9_:-]+)\]", re.IGNORECASE)
_EXPLICIT_SPRITE_RE = re.compile(r"\[e:([^\]]+)\]")
_TOPIC_TAG_RE = re.compile(r"\[topic:([^\]]+)\]", re.IGNORECASE)


def _strip_thinking_and_dsml(raw_text: str) -> str:
    """Remove closed/unclosed reasoning blocks and DSML wrappers."""
    if not raw_text:
        return ""
    cleaned = _THINK_BLOCK_RE.sub("", raw_text)
    cleaned = _UNCLOSED_THINK_RE.sub("", cleaned)
    if "DSML" in cleaned:
        cleaned = re.sub(
            r"<[^\w>\n]{0,4}DSML[^\w>\n]{0,4}(?:function_)?calls>[\s\S]*?"
            r"(?:</[^\w>\n]{0,4}DSML[^\w>\n]{0,4}(?:function_)?calls>|$)",
            "",
            cleaned,
            flags=re.IGNORECASE,
        )
        cleaned = re.sub(r"</?[^\w>\n]{0,4}DSML[^\w>\n]{0,4}[^>]*>", "", cleaned, flags=re.IGNORECASE)
    return cleaned.strip()


def _safe_delta_float(value: Any, cap: float) -> float:
    """Parse a numeric delta, rejecting NaN/Inf/bool/non-numeric as 0.0, then clamp."""
    if isinstance(value, bool) or value is None:
        return 0.0
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0.0
    if math.isnan(num) or math.isinf(num):
        return 0.0
    if num > cap:
        return cap
    if num < -cap:
        return -cap
    return num


def _parse_d_pad(raw_d_pad: Any, high_salience: bool) -> tuple[float, float, float]:
    """Normalize raw d_pad sequence or dict into a clamped 3-tuple."""
    cap = _HIGH_SALIENCE_DELTA_CAP if high_salience else _NORMAL_DELTA_CAP
    if isinstance(raw_d_pad, Mapping):
        p = _safe_delta_float(raw_d_pad.get("p", raw_d_pad.get("pleasure", 0.0)), cap)
        a = _safe_delta_float(raw_d_pad.get("a", raw_d_pad.get("arousal", 0.0)), cap)
        d = _safe_delta_float(raw_d_pad.get("d", raw_d_pad.get("dominance", 0.0)), cap)
        return (p, a, d)
    if isinstance(raw_d_pad, (list, tuple)):
        vals = list(raw_d_pad[:3])
        while len(vals) < 3:
            vals.append(0.0)
        return (
            _safe_delta_float(vals[0], cap),
            _safe_delta_float(vals[1], cap),
            _safe_delta_float(vals[2], cap),
        )
    return (0.0, 0.0, 0.0)


def _parse_coe(raw_coe: Any, high_salience: bool) -> ParsedCoE:
    """Parse `coe` object safely, returning neutral defaults when missing/invalid."""
    if not isinstance(raw_coe, Mapping):
        return ParsedCoE(occ="neutral", spark="", d_pad=(0.0, 0.0, 0.0))
    occ_raw = raw_coe.get("occ")
    occ = str(occ_raw).strip().lower() if isinstance(occ_raw, str) and occ_raw.strip() else "neutral"
    spark_raw = raw_coe.get("spark")
    spark = str(spark_raw).strip() if isinstance(spark_raw, str) else ""
    d_pad = _parse_d_pad(raw_coe.get("d_pad"), high_salience=high_salience)
    kwargs: dict[str, Any] = {"occ": occ, "spark": spark, "d_pad": d_pad}
    model_fields = getattr(ParsedCoE, "model_fields", {})
    if "bright_event" in model_fields and "bright_event" in raw_coe:
        kwargs["bright_event"] = bool(raw_coe.get("bright_event"))
    return ParsedCoE(**kwargs)


def _salvage_json_dict(cand: str) -> Optional[dict[str, Any]]:
    """Attempt lightweight recovery of malformed JSON (trailing commas or raw_decode)."""
    if not cand or "{" not in cand:
        return None
    repaired = re.sub(r",\s*([\]\}])", r"\1", cand)
    try:
        parsed = json.loads(repaired)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass

    if '"text"' in cand and any(k in cand for k in ('"dialogues"', '"coe"', '"emo"', '"sprite"')):
        decoder = json.JSONDecoder()
        salvaged_boxes: list[dict[str, Any]] = []
        coe_obj: Optional[dict[str, Any]] = None
        idx = 0
        n = len(cand)
        while idx < n:
            brace = cand.find("{", idx)
            if brace == -1:
                break
            try:
                obj, end = decoder.raw_decode(cand, brace)
                if isinstance(obj, dict):
                    if isinstance(obj.get("dialogues"), list):
                        return obj
                    if "occ" in obj and "d_pad" in obj and coe_obj is None:
                        coe_obj = obj
                    elif isinstance(obj.get("text"), str) and obj["text"].strip():
                        salvaged_boxes.append(obj)
                    idx = end
                    continue
            except Exception:
                pass
            idx = brace + 1
        if salvaged_boxes or coe_obj is not None:
            result: dict[str, Any] = {"dialogues": salvaged_boxes}
            if coe_obj is not None:
                result["coe"] = coe_obj
            return result
    return None


def _extract_json_dict(cleaned: str) -> Optional[dict[str, Any]]:
    """Extract leading or fenced JSON object from cleaned model output."""
    if not cleaned:
        return None

    candidates: list[str] = []
    for match in _CODE_FENCE_RE.finditer(cleaned):
        inner = match.group(1).strip()
        if inner:
            candidates.append(inner)
    candidates.append(cleaned)

    first_brace = cleaned.find("{")
    last_brace = cleaned.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        candidates.append(cleaned[first_brace : last_brace + 1])

    decoder = json.JSONDecoder()
    for cand in candidates:
        try:
            obj = json.loads(cand)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
        # Handle leading JSON object followed by trailing non-JSON commentary
        brace = cand.find("{")
        if brace != -1:
            try:
                obj, _ = decoder.raw_decode(cand, brace)
                if isinstance(obj, dict):
                    return obj
            except Exception:
                pass

    for cand in candidates:
        salvaged = _salvage_json_dict(cand)
        if isinstance(salvaged, dict):
            return salvaged
    return None


def _normalize_actions(raw_actions: Any) -> list[str]:
    """Normalize optional `actions` list to unique lowercase strings."""
    actions: list[str] = []
    if not isinstance(raw_actions, list):
        return actions
    for item in raw_actions:
        if isinstance(item, str) and item.strip():
            norm = re.sub(r"^\[(?:action|trigger):|\]$", "", item.strip(), flags=re.IGNORECASE).strip().lower()
            if norm and norm not in actions:
                actions.append(norm)
    return actions


def _clean_dialogue_text(raw_line: str, actions: list[str]) -> str:
    """Extract inline action tags and normalize whitespace inside a dialogue box."""
    for inline_act in _INLINE_ACTION_RE.findall(raw_line):
        norm = inline_act.strip().lower()
        if norm and norm not in actions:
            actions.append(norm)
    text = _INLINE_TAG_RE.sub("", raw_line)
    text = _AWAIT_TAG_RE.sub("", text)
    return re.sub(r"[ \t]+", " ", text).strip()


def _parse_plain_text_fallback(cleaned: str) -> ParsedTurnPayload:
    """Gracefully convert non-JSON plain text or legacy `[e:code]` replies."""
    # Strip outer code fence if non-JSON text was wrapped
    fence_match = _CODE_FENCE_RE.search(cleaned)
    working = fence_match.group(1).strip() if fence_match and not fence_match.group(1).lstrip().startswith("{") else cleaned

    actions: list[str] = []
    for inline_act in _INLINE_ACTION_RE.findall(working):
        norm = inline_act.strip().lower()
        if norm and norm not in actions:
            actions.append(norm)

    topic: str | None = None
    topic_match = _TOPIC_TAG_RE.search(working)
    if topic_match:
        t_val = re.sub(r"\s+", " ", topic_match.group(1)).strip()
        if t_val:
            topic = t_val[:200]

    await_input = True
    sprite: str | None = None
    sprite_match = _EXPLICIT_SPRITE_RE.search(working)
    if sprite_match:
        cand = sprite_match.group(1).strip()
        if cand:
            sprite = cand

    clean_text = _clean_dialogue_text(working, actions)
    # Guard against leaking an unparseable raw JSON dump as spoken dialogue text
    if not clean_text or (clean_text.lstrip().startswith("{") and '"dialogues"' in clean_text):
        return ParsedTurnPayload(
            coe=ParsedCoE(occ="neutral", spark="", d_pad=(0.0, 0.0, 0.0)),
            dialogues=[],
            actions=actions,
            topic=topic,
            await_input=await_input,
        )

    return ParsedTurnPayload(
        coe=ParsedCoE(occ="neutral", spark="", d_pad=(0.0, 0.0, 0.0)),
        dialogues=[DialogueBox(text=clean_text, emo="neutral", pose=None, keep=False, sprite=sprite)],
        actions=actions,
        topic=topic,
        await_input=await_input,
    )


def parse_single_pass_response(raw: str, high_salience: bool = False) -> ParsedTurnPayload:
    """Parse Single-Pass CoE + structured dialogue JSON with safe fallback.

    Strips markdown code fences and reasoning tags, extracts the leading `coe`
    header and `dialogues[]` boxes (preserving multi-beat spark boxes in order),
    clamps `d_pad` to [-0.35, 0.35] (or [-0.65, 0.65] when `high_salience=True`),
    rejects NaN/Inf/non-numeric deltas to 0.0, and falls back gracefully if
    `coe` is missing or the payload is non-JSON text.
    """
    cleaned = _strip_thinking_and_dsml(raw or "")
    if not cleaned:
        return ParsedTurnPayload(
            coe=ParsedCoE(occ="neutral", spark="", d_pad=(0.0, 0.0, 0.0)),
            dialogues=[],
            actions=[],
            topic=None,
            await_input=True,
        )

    data = _extract_json_dict(cleaned)
    if not isinstance(data, Mapping):
        return _parse_plain_text_fallback(cleaned)

    coe = _parse_coe(data.get("coe"), high_salience=high_salience)
    actions = _normalize_actions(data.get("actions"))

    raw_topic = data.get("topic")
    topic: str | None = None
    if isinstance(raw_topic, str) and raw_topic.strip():
        topic = re.sub(r"\s+", " ", raw_topic).strip()[:200]

    raw_await = data.get("await_input")
    await_input = raw_await if isinstance(raw_await, bool) else True

    raw_dialogues = data.get("dialogues")
    if raw_dialogues is None:
        raw_dialogues = data.get("segments") or data.get("boxes")

    dialogues: list[DialogueBox] = []
    if isinstance(raw_dialogues, list):
        for item in raw_dialogues:
            if isinstance(item, str):
                clean_line = _clean_dialogue_text(item, actions)
                if clean_line:
                    dialogues.append(
                        DialogueBox(
                            text=clean_line,
                            emo="neutral",
                            pose=None,
                            keep=False,
                            sprite=None,
                        )
                    )
                continue
            if not isinstance(item, Mapping):
                continue
            raw_line = item.get("text")
            if not isinstance(raw_line, str) or not raw_line.strip():
                continue
            clean_line = _clean_dialogue_text(raw_line, actions)
            if not clean_line:
                continue

            raw_emo = item.get("emo") or item.get("emotion") or "neutral"
            emo = str(raw_emo).strip().lower() or "neutral"

            raw_pose = item.get("pose")
            pose = str(raw_pose).strip().lower() if isinstance(raw_pose, str) and raw_pose.strip() else None

            keep = bool(item.get("keep", False))

            raw_sprite = item.get("sprite")
            if raw_sprite is None:
                raw_sprite = item.get("expression")
            sprite: str | None = None
            if isinstance(raw_sprite, str) and raw_sprite.strip():
                s_val = raw_sprite.strip()
                m_tag = _EXPLICIT_SPRITE_RE.match(s_val)
                if m_tag:
                    s_val = m_tag.group(1).strip()
                if s_val.lower() not in ("null", "none", "keep", "same"):
                    sprite = s_val

            dialogues.append(
                DialogueBox(
                    text=clean_line,
                    emo=emo,
                    pose=pose,
                    keep=keep,
                    sprite=sprite,
                )
            )

    return ParsedTurnPayload(
        coe=coe,
        dialogues=dialogues,
        actions=actions,
        topic=topic,
        await_input=await_input,
    )
