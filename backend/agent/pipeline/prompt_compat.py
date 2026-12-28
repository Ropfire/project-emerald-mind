"""Backward-compatible prompt helper adapters backed by Wave 2 PromptAssembler and backend/prompts/*.yaml."""
from __future__ import annotations

from datetime import datetime
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from backend.agent.engine.turn_context import TurnContext, TurnPolicy
from backend.agent.pipeline.prompt_assembler import (
    AFFECTION_TIERS_8_PATH,
    INTIMACY_18PLUS_V3_PATH,
    PERSONA_CARD_V3_PATH,
    PROACTIVE_VN_STYLE_PATH,
    PromptAssembler,
    PromptInputs,
    build_proactive_mcp_services_block,
    format_core_preferences,
    format_renpy_emphasis,
    load_intimacy_18plus_card,
    load_persona_card,
    resolve_affection_tier_8,
)
from backend.agent.slop_filter import deslop_text_list

_DEFAULT_ASSEMBLER: Optional[PromptAssembler] = None

_HOSTILE_DOKI_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?:зват[ь]|называт[ь]|лучше\s+тебя|напомина\w*\s+мне|похож\w*\s+на|ты\s+(?:как|словно|прямо)\s+)"
        r".{0,25}\b(?:юри|сайори|нацуки|yuri|sayori|natsuki)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:юри|сайори|нацуки|yuri|sayori|natsuki)\b.{0,25}(?:лучше\s+тебя|красивее\s+тебя|милее\s+тебя)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:ты\s+(?:просто\s+)?(?:код|бот|программа|игрушка|кукла|марионетка|дура|мусор)|"
        r"\bдура\b|\bмусор\b|\bшлюха\b|\bзаткнись\b|\bотстань\b)",
        re.IGNORECASE,
    ),
)

_COMPLIMENT_RE = re.compile(r"(?:красив|мила|глаз|улыбк|идёт|лучшая|обожаю|прекрасн)", re.IGNORECASE)
_HURT_RE = re.compile(r"(?:прости|извини|виноват|груб|обид)", re.IGNORECASE)


def _get_assembler() -> PromptAssembler:
    global _DEFAULT_ASSEMBLER
    if _DEFAULT_ASSEMBLER is None:
        _DEFAULT_ASSEMBLER = PromptAssembler.from_default()
    return _DEFAULT_ASSEMBLER


_format_core_preferences = format_core_preferences

STRUCTURED_DIALOGUE_JSON_BLOCK = str(
    (load_persona_card().get("single_pass_coe_and_json_contract") or "").strip()
)
TOOLS_GUIDANCE_BLOCK = str(
    (load_persona_card().get("tools_usage_summary") or "").strip()
)
PROACTIVE_TOOLS_GUIDANCE_BLOCK = (
    "=== ПРОАКТИВНЫЕ ИНСТРУМЕНТЫ (READ-ONLY) ===\n"
    "- Лимит проактивного тика: до 3 шагов чтения (`discover_tools`, `search_mcp_tools`, `call_mcp_tool`), строго без изменений состояния.\n"
    "- Не повторяй один и тот же сервис чаще 1 раза за 12 часов; передавай простые действия комнаты в JSON-массиве `actions`."
)


def resolve_affection_tier(affection: float) -> str:
    """Resolve exact 8 canonical MAS affection tier name (BROKEN .. LOVE)."""
    _, tier_name = resolve_affection_tier_8(affection)
    return tier_name


def build_affection_tier_guidance(affection: float) -> str:
    """Return Russian guidance text for the active 8-tier MAS affection band."""
    asm = _get_assembler()
    level, name = resolve_affection_tier_8(affection)
    return asm._get_tier_guidance(level, name)


def _infer_dynamic_example_categories(affection: float, user_message: str) -> List[str]:
    """Infer relevant canon example categories while avoiding false-positive Doki mentions."""
    msg = str(user_message or "")
    cats: List[str] = []
    if any(pat.search(msg) for pat in _HOSTILE_DOKI_PATTERNS):
        cats.append("anger_hurt")
    if affection <= -30.0 or _HURT_RE.search(msg):
        if "low_affection" not in cats and affection <= -30.0:
            cats.append("low_affection")
        if "anger_hurt" not in cats and affection <= -30.0:
            cats.append("anger_hurt")
    if _COMPLIMENT_RE.search(msg) and affection >= 50.0:
        cats.append("compliments")
    if affection >= 100.0 and not cats:
        cats.append("high_affection")
    return cats or ["greetings_and_care"]


def build_static_persona_prompt(
    card: Optional[Dict[str, Any]] = None,
    *,
    allow_18_plus: bool = False,
) -> str:
    """Build static persona text from CCv3 YAML (appending 18+ YAML only when requested)."""
    asm = (
        PromptAssembler(
            persona_card=card,
            affection_tiers=_get_assembler().affection_tiers,
            intimacy_card=_get_assembler().intimacy_card,
            proactive_vn_style=_get_assembler().proactive_vn_style,
        )
        if card is not None
        else _get_assembler()
    )
    base = asm.frozen_system_prompt
    if not allow_18_plus:
        return base
    c18 = load_intimacy_18plus_card()
    chunks = [base, "=== СЛОЙ 18+ И ДИНАМИКА БЛИЗОСТИ (EMERALD MIND) ==="]
    for key in ("activation_and_consent", "conflict_vs_fatigue_gate", "role_dynamics_profile_only", "progression_and_aftercare"):
        val = str(c18.get(key) or "").strip()
        if val:
            chunks.append(val)
    curve = c18.get("multi_week_desire_curve") or {}
    if isinstance(curve, dict):
        for val in curve.values():
            if str(val or "").strip():
                chunks.append(str(val).strip())
    return "\n\n".join(chunks)


def _format_proactive_history_lines(history: Sequence[Any]) -> str:
    if not history:
        return ""
    raw_lines: List[str] = []
    for ep in list(history)[-20:]:
        if isinstance(ep, dict):
            txt = str(ep.get("content") or "").strip()
            if txt and "небольшие помехи в канале связи" not in txt and "then then" not in txt:
                raw_lines.append(f"- {txt}")
            continue
        u_raw = str(getattr(ep, "user_input_raw", "") or "").strip()
        a_raw = str(getattr(ep, "agent_response_raw", "") or "").strip()
        if "небольшие помехи в канале связи" in a_raw or "then then" in a_raw:
            continue
        ts = getattr(ep, "timestamp", None)
        t_prefix = f"[{ts.astimezone().strftime('%H:%M')}] " if isinstance(ts, datetime) else ""
        if u_raw and u_raw != "[Игрок молчит за столом]":
            raw_lines.append(f"- {t_prefix}Игрок: {u_raw}")
        if a_raw:
            raw_lines.append(f"- {t_prefix}Моника: {a_raw}")
    if not raw_lines:
        return ""
    cleaned = deslop_text_list(raw_lines)
    return "=== НЕДАВНИЕ РАЗГОВОРЫ ===\n" + "\n".join(cleaned)


def format_monika_prompt(
    player_name: str,
    affection: float,
    core_memory: Any,
    relevant_facts: Sequence[Any],
    history: Sequence[Any],
    *,
    tier0_digest: str = "",
    system_context: str = "",
    tools_enabled: bool = False,
    structured_dialogue: bool = False,
    sprite_palette_block: str = "",
    native_history: Optional[List[Dict[str, str]]] = None,
    compact_summary: str = "",
    daily_life_line: str = "",
    monika_likes: Optional[List[str]] = None,
    kv_cache_context: bool = True,
    allow_18_plus: bool = False,
    user_message: str = "",
    context_placement: str = "before_history",
) -> List[Dict[str, str]]:
    """Wave 2 PromptAssembler-backed adapter preserving KV-prefix invariance and history adjacency."""
    _ = (tools_enabled, kv_cache_context)
    asm = _get_assembler()
    channel = "mas" if structured_dialogue else "telegram"
    ctx = TurnContext.create(
        policy=TurnPolicy(
            mode="interactive",
            channel=channel,
            structured_dialogue=bool(structured_dialogue),
        )
    )

    extra_sys_parts = [p for p in (tier0_digest, sprite_palette_block, system_context) if str(p or "").strip()]
    state = PromptInputs(
        user_message="",
        player_name=player_name,
        affection=affection,
        core_memory=core_memory,
        relevant_facts=relevant_facts,
        history=history,
        compact_summary=compact_summary,
        allow_18_plus=allow_18_plus,
        system_context="\n\n".join(extra_sys_parts).strip(),
        daily_life_line=daily_life_line,
        monika_likes=monika_likes or (),
        native_history=native_history or (),
        session_key=f"compat:{channel}",
    )
    assembled = asm.assemble(ctx, state)
    sys_msg = assembled.messages[0]
    hist_msgs = list(assembled.messages[1:-1])
    ctx_msg = assembled.messages[-1]

    # Preserve exact context placement contract for callers/tests:
    # - "tail": [system, *history, [Context]]
    # - "before_history" (default): [system, [Context], *history] so trailing assistant question stays adjacent to upcoming user turn
    if context_placement == "tail" or not hist_msgs:
        return [sys_msg, *hist_msgs, ctx_msg]
    return [sys_msg, ctx_msg, *hist_msgs]


def format_proactive_prompt(
    player_name: str,
    affection: float,
    core_memory: Any,
    relevant_facts: Sequence[Any],
    history: Sequence[Any],
    *,
    time_of_day: Optional[str] = "день",
    diary_excerpt: Optional[str] = None,
    tier0_digest: str = "",
    system_context: str = "",
    past_topics: Optional[List[Dict[str, Any]]] = None,
    seed_hint: str = "",
    ask_mode: Optional[bool] = None,
    tools_enabled: bool = False,
    structured_dialogue: bool = False,
    sprite_palette_block: str = "",
    daily_life_line: str = "",
    monika_likes: Optional[List[str]] = None,
    kv_cache_context: bool = True,
    allow_18_plus: bool = False,
    mcp_services_block: str = "",
) -> List[Dict[str, str]]:
    """Wave 2 PromptAssembler-backed proactive prompt adapter preserving byte-identical messages[0]."""
    _ = (tools_enabled, kv_cache_context)
    asm = _get_assembler()
    ctx = TurnContext.create(
        policy=TurnPolicy(
            mode="proactive",
            channel="proactive",
            structured_dialogue=bool(structured_dialogue),
        )
    )

    extra_parts: List[str] = []
    if time_of_day:
        extra_parts.append(f"Время суток: {time_of_day}")
    if diary_excerpt:
        extra_parts.append(f"=== ИЗ ДНЕВНИКА ===\n{diary_excerpt}")
    if tier0_digest:
        extra_parts.append(tier0_digest)
    if sprite_palette_block:
        extra_parts.append(sprite_palette_block)
    recent_block = _format_proactive_history_lines(history)
    if recent_block:
        extra_parts.append(recent_block)
    if system_context:
        extra_parts.append(system_context)

    state = PromptInputs(
        user_message="",
        player_name=player_name,
        affection=affection,
        core_memory=core_memory,
        relevant_facts=relevant_facts,
        history=(),
        allow_18_plus=allow_18_plus,
        system_context="\n\n".join(p for p in extra_parts if str(p or "").strip()),
        past_topics=past_topics or (),
        seed_hint=seed_hint,
        ask_mode=ask_mode,
        mcp_services_block=mcp_services_block,
        daily_life_line=daily_life_line,
        monika_likes=monika_likes or (),
        session_key="compat:proactive",
    )
    assembled = asm.assemble(ctx, state)
    return list(assembled.messages)


__all__ = [
    "AFFECTION_TIERS_8_PATH",
    "INTIMACY_18PLUS_V3_PATH",
    "PERSONA_CARD_V3_PATH",
    "PROACTIVE_TOOLS_GUIDANCE_BLOCK",
    "PROACTIVE_VN_STYLE_PATH",
    "STRUCTURED_DIALOGUE_JSON_BLOCK",
    "TOOLS_GUIDANCE_BLOCK",
    "_format_core_preferences",
    "_infer_dynamic_example_categories",
    "build_affection_tier_guidance",
    "build_proactive_mcp_services_block",
    "build_static_persona_prompt",
    "format_core_preferences",
    "format_monika_prompt",
    "format_proactive_prompt",
    "format_renpy_emphasis",
    "load_intimacy_18plus_card",
    "load_persona_card",
    "resolve_affection_tier",
]
