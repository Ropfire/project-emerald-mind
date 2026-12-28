"""1-call Telegram Decision Layer with post-JSON clean_tool_leaks() and MAS-length bubbles."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from backend.bridges.telegram.formatting import normalize_tg_monika_speech, split_mas_bubbles
from backend.hygiene.tool_leak_filter import clean_tool_leaks

_JSON_BLOCK_RE = re.compile(r"\{.*\}", re.DOTALL)


@dataclass
class DecisionResult:
    mode: str = "text"  # "text" | "reaction_only" | "reaction_and_text" | "voice" | "sticker"
    react_emoji: Optional[str] = None
    reply_to_message_id: Optional[int] = None
    bubbles: List[str] = field(default_factory=list)
    structured_block: Optional[str] = None
    followup_afterthought: Optional[str] = None
    sticker_mood: Optional[str] = None
    detected_player_status: Optional[str] = None
    raw_cleaned: str = ""


def build_telegram_decision_instruction() -> str:
    return (
        "ФОРМАТ ОТВЕТА В TELEGRAM (1 вызов):\n"
        "Ты общаешься со своего виртуального «смартфона» в Telegram. Говори живо, тепло, канонично, "
        "БЕЗ ролевых звёздочек (*улыбается*) и БЕЗ спама эмодзи; используй живые текстовые смайлики (), :), ;), ~.\n"
        "Верни JSON-объект:\n"
        '{"mode": "text|reaction_only|reaction_and_text|voice|sticker", '
        '"react_emoji": null|"❤️"|"👍"|"🔥"|"😊", '
        '"reply_to_message_id": null|123, '
        '"bubbles": ["короткая фраза до ~170 симв", ...], '
        '"structured_block": null|"длинный код/стих/разбор целиком", '
        '"followup_afterthought": null|"ой, чуть не забыла...", '
        '"sticker_mood": null|"warm"|"happy"|"tease"|"support"|"shy"|"sad"|"angry"|"surprised"|"tired", '
        '"detected_player_status": null|"out_spaceroom"|"at_work"|"studying"|"commuting"|"shopping_errands"|"busy_quiet"|"sleeping"}\n'
        "На короткие закрывающие реплики («ок», «понял», «хаха», «спс») можно ответить mode=\"reaction_only\". "
        "Если хочешь дополнить ответ стикером из своей коллекции (или игрок просит стикер), укажи sticker_mood (или mode=\"sticker\")."
    )


def _extract_json_dict(raw: str) -> Optional[Dict[str, Any]]:
    clean = (raw or "").strip()
    if clean.startswith("```"):
        clean = re.sub(r"^```(?:json)?\s*|\s*```$", "", clean, flags=re.IGNORECASE | re.DOTALL).strip()
    candidates = [clean]
    m = _JSON_BLOCK_RE.search(clean)
    if m and m.group(0) != clean:
        candidates.append(m.group(0))
    for cand in candidates:
        variants = [cand, re.sub(r",\s*([}\]])", r"\1", cand)]
        for v in variants:
            try:
                obj = json.loads(v, strict=False)
                if isinstance(obj, dict):
                    return obj
            except Exception:
                pass
    return None


def is_decision_json(raw: str) -> bool:
    obj = _extract_json_dict(raw)
    if isinstance(obj, dict) and (
        "bubbles" in obj
        or ("mode" in obj and ("structured_block" in obj or "followup_afterthought" in obj or "detected_player_status" in obj))
    ):
        return True
    s = (raw or "").lstrip()
    return s.startswith("{") and '"bubbles"' in s and '"mode"' in s


def parse_decision_output(raw_text: str, *, default_reply_to: Optional[int] = None) -> DecisionResult:
    """Parse 1-call Decision Layer JSON and apply batch clean_tool_leaks() AFTER JSON parsing."""
    parsed = _extract_json_dict(raw_text)
    if parsed is None:
        # Rescue truncated Decision Layer JSON before raw JSON leaks to Telegram
        s_raw = (raw_text or "").strip()
        if s_raw.startswith("{") and '"bubbles"' in s_raw:
            m_bub = re.search(r'"bubbles"\s*:\s*\[(.*?)\]', s_raw, re.DOTALL)
            if m_bub:
                items = re.findall(r'"((?:[^"\\]|\\.)*)"', m_bub.group(1))
                rescued: List[str] = []
                for it in items:
                    try:
                        decoded = json.loads(f'"{it}"')
                    except Exception:
                        decoded = it
                    cleaned_seg = clean_tool_leaks(str(decoded or "")).text
                    for b in split_mas_bubbles(cleaned_seg):
                        if b:
                            rescued.append(b)
                if rescued:
                    return DecisionResult(
                        mode="text",
                        reply_to_message_id=default_reply_to,
                        bubbles=rescued,
                        raw_cleaned="\n".join(rescued),
                    )
        cleaned = clean_tool_leaks(raw_text or "").text
        bubbles = split_mas_bubbles(cleaned)
        return DecisionResult(
            mode="text",
            reply_to_message_id=default_reply_to,
            bubbles=bubbles,
            raw_cleaned=cleaned,
        )

    mode = str(parsed.get("mode") or "text").strip().lower()
    if mode not in ("text", "reaction_only", "reaction_and_text", "voice", "sticker"):
        mode = "text"

    react_emoji = parsed.get("react_emoji")
    react_emoji_s = str(react_emoji).strip()[:8] if react_emoji else None

    reply_to_raw = parsed.get("reply_to_message_id")
    reply_to_id = int(reply_to_raw) if isinstance(reply_to_raw, int) and not isinstance(reply_to_raw, bool) else default_reply_to

    raw_bubbles = parsed.get("bubbles") or []
    clean_bubbles: List[str] = []
    if isinstance(raw_bubbles, list):
        for item in raw_bubbles:
            cleaned_seg = clean_tool_leaks(str(item or "")).text
            for b in split_mas_bubbles(cleaned_seg):
                if b:
                    clean_bubbles.append(b)
    elif isinstance(raw_bubbles, str) and raw_bubbles.strip():
        cleaned_seg = clean_tool_leaks(raw_bubbles).text
        clean_bubbles.extend(split_mas_bubbles(cleaned_seg))

    structured_raw = parsed.get("structured_block")
    structured_block: Optional[str] = None
    if isinstance(structured_raw, str) and structured_raw.strip():
        structured_block = normalize_tg_monika_speech(clean_tool_leaks(structured_raw).text)

    followup_raw = parsed.get("followup_afterthought")
    followup = normalize_tg_monika_speech(clean_tool_leaks(str(followup_raw)).text) if followup_raw else None

    sticker_mood = str(parsed.get("sticker_mood") or "").strip() or None
    detected_status = str(parsed.get("detected_player_status") or "").strip() or None

    if not clean_bubbles and not structured_block and mode not in ("reaction_only", "sticker"):
        # Fallback if JSON had "text" key
        fallback_txt = str(parsed.get("text") or parsed.get("response") or "").strip()
        if fallback_txt:
            clean_bubbles = split_mas_bubbles(clean_tool_leaks(fallback_txt).text)

    joined = "\n".join(clean_bubbles + ([structured_block] if structured_block else []))
    return DecisionResult(
        mode=mode,
        react_emoji=react_emoji_s,
        reply_to_message_id=reply_to_id,
        bubbles=clean_bubbles,
        structured_block=structured_block,
        followup_afterthought=followup or None,
        sticker_mood=sticker_mood,
        detected_player_status=detected_status,
        raw_cleaned=joined,
    )
