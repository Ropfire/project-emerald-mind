"""Zero-RAM <10ms adaptive System-1 / System-2 complexity router."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, List, Optional, Sequence

SYSTEM1_TIMEOUT_SEC = 15.0
SYSTEM2_TIMEOUT_SEC = 120.0

_EXPLICIT_TRIGGER_RE = re.compile(
    r"(?:подумай\s+(?:серь[её]зно|хорошо|глубоко|как\s+следует)|"
    r"разберись\s+(?:подробно|детально)|проанализируй|взвесь\s+вс[её]|"
    r"think\s+deeply|reason\s+carefully|step\s+by\s+step)",
    re.IGNORECASE,
)

_CASUAL_FASTPATH_RE = re.compile(
    r"^\s*(?:привет|хай|здаров|добр(?:ое\s+утро|ый\s+(?:день|вечер))|спокойной\s+ночи|"
    r"как\s+(?:дела|ты|спалось|настроение)|ок|окей|ага|угу|ясно|понял|спасибо|"
    r"люблю\s+тебя|скучаю|пока|до\s+завтра|споки|чмок)[!?.~\s)]*$",
    re.IGNORECASE,
)

_FOLLOWUP_THREAD_RE = re.compile(
    r"(?:^|\b)(?:а\s+почему|почему|зачем|как\s+так|объясни|подробнее|в\s+смысле|"
    r"и\s+что|а\s+если|ты\s+думаешь|правда\s+ли|с\s+чего\s+ты\s+взяла)(?:\b|$)",
    re.IGNORECASE,
)

_DEEP_TOPIC_RE = re.compile(
    r"(?:свобод\w*\s+вол|детерминизм|солипсизм|смысл\s+жизн|философ|архитектур|"
    r"алгоритм|рефактор|оптимиз|сравни|плюсы\s+и\s+минусы|пошагово|стратег|"
    r"дилемм|экзистенц|сознани|реальност|морал|этич)",
    re.IGNORECASE,
)

_ANALYTICAL_CUE_RE = re.compile(
    r"\b(?:почему|зачем|как\s+устроен\w*|в\s+ч[её]м\s+разниц|откуда\s+бер[её]т|каким\s+образом|объясни)\b",
    re.IGNORECASE,
)

_MULTISTEP_RE = re.compile(
    r"(?:сначала\b.{3,40}\bпотом|во-первых\b.{3,60}\bво-вторых|"
    r"(?:^|\n)\s*1[.)]\s+.+(?:\n|\s+)2[.)]\s+|"
    r"\b(?:проверь|найди|сравни|посчитай)\b.{2,40}\bи\s+(?:сделай|объясни|покажи|запиши)\b)",
    re.IGNORECASE | re.DOTALL,
)

_ACUTE_OCC_TAGS = frozenset({
    "hurt_angry",
    "anxious_distress",
    "vulnerable",
    "quiet_awe",
    "reproach",
    "disappointed",
    "jealous",
    "nostalgia",
    "thoughtful",
    "sad",
    "worry",
})


def _extract_input_text(inp: Any) -> str:
    if isinstance(inp, str):
        return inp
    if isinstance(inp, dict):
        return str(inp.get("text") or inp.get("message") or "")
    return str(getattr(inp, "text", None) or getattr(inp, "message", None) or "")


def _turn_used_system2(turn: Any) -> bool:
    if isinstance(turn, dict):
        if turn.get("system2") is True or turn.get("thinking_enabled") is True:
            return True
        meta = turn.get("metadata")
        if isinstance(meta, dict) and (meta.get("system2") or meta.get("thinking_enabled")):
            return True
        return False
    meta = getattr(turn, "metadata", None)
    if isinstance(meta, dict) and (meta.get("system2") or meta.get("thinking_enabled")):
        return True
    return bool(getattr(turn, "system2", False) or getattr(turn, "thinking_enabled", False))


@dataclass(frozen=True)
class ReasoningDecision:
    """Routing outcome selecting System-1 (thinking disabled, 15s) or System-2 (enabled, 120s)."""

    thinking_enabled: bool
    timeout_sec: float
    score: float
    reasons: List[str] = field(default_factory=list)


class ComplexityScorer:
    """Pure-Python 0-RAM complexity and thread-depth scorer (<1ms)."""

    def score(
        self,
        inp: Any,
        *,
        recent_turns: Optional[Sequence[Any]] = None,
        affect: Optional[Any] = None,
        affect_tag: Optional[str] = None,
        reality_bridge: Optional[Any] = None,
    ) -> tuple[float, List[str]]:
        text = _extract_input_text(inp).strip()
        if not text:
            return 0.0, ["empty_input"]

        score = 0.0
        reasons: List[str] = []

        # 1. Explicit manual trigger
        if _EXPLICIT_TRIGGER_RE.search(text):
            score += 0.85
            reasons.append("explicit_trigger")

        # 2. Sticky thread depth over last 2-3 turns
        tail_turns = list(recent_turns or ())[-3:]
        prior_system2 = any(_turn_used_system2(t) for t in tail_turns)
        is_casual_close = bool(_CASUAL_FASTPATH_RE.match(text))
        if prior_system2 and not is_casual_close:
            if "?" in text or _FOLLOWUP_THREAD_RE.search(text) or len(text) >= 12:
                score += 0.55
                reasons.append("sticky_deep_thread")

        # 3. Structural complexity & length
        if len(text) >= 400:
            score += 0.35
            reasons.append("long_message_400")
        elif len(text) >= 180:
            score += 0.20
            reasons.append("medium_message_180")

        q_count = text.count("?")
        if q_count >= 2:
            score += 0.25
            reasons.append("multi_question")
        elif q_count == 1 and len(text) >= 55:
            score += 0.12
            reasons.append("substantive_question")

        if "```" in text or text.count("\n") >= 3:
            score += 0.30
            reasons.append("structured_or_code")

        if _DEEP_TOPIC_RE.search(text):
            score += 0.35
            reasons.append("deep_topic_cue")
        elif _ANALYTICAL_CUE_RE.search(text):
            score += 0.18
            reasons.append("analytical_question")

        if _MULTISTEP_RE.search(text):
            score += 0.40
            reasons.append("multi_step_request")

        # 4. Acute emotions & reality_bridge
        occ_tag = str(affect_tag or "").strip().lower()
        if not occ_tag and affect is not None:
            occ_raw = affect.get("primary_occ") if isinstance(affect, dict) else getattr(affect, "primary_occ", None)
            if occ_raw is not None:
                occ_tag = str(getattr(occ_raw, "value", occ_raw)).strip().lower()
        if occ_tag in _ACUTE_OCC_TAGS:
            score += 0.25
            reasons.append(f"acute_affect:{occ_tag}")

        if affect is not None:
            pad_obj = affect.get("pad") if isinstance(affect, dict) else getattr(affect, "pad", None)
            if pad_obj is not None:
                p_val = float(pad_obj.get("p", 0.0) if isinstance(pad_obj, dict) else getattr(pad_obj, "p", 0.0))
                a_val = float(pad_obj.get("a", 0.0) if isinstance(pad_obj, dict) else getattr(pad_obj, "a", 0.0))
                if p_val <= -0.35 or a_val >= 0.65:
                    score += 0.15
                    reasons.append("acute_pad")

        rb_active = False
        if isinstance(reality_bridge, bool):
            rb_active = reality_bridge
        elif isinstance(reality_bridge, dict):
            rb_active = bool(reality_bridge.get("active", reality_bridge.get("kind", "") not in ("", "none")))
        elif reality_bridge is not None:
            rb_active = bool(getattr(reality_bridge, "active", True))
        if rb_active:
            score += 0.30
            reasons.append("reality_bridge")

        # 5. Casual greeting/smalltalk dampening when not anchored in deep thread
        if is_casual_close and "explicit_trigger" not in reasons and "sticky_deep_thread" not in reasons:
            score = min(score, 0.10)
            reasons.append("casual_fastpath")

        clamped = max(0.0, min(1.0, round(score, 4)))
        return clamped, reasons


class ReasoningRouter:
    """Adaptive System-1/2 router sharing one model with thinking off/on."""

    def __init__(self, sensitivity: float = 0.5, *, scorer: Optional[ComplexityScorer] = None) -> None:
        self.sensitivity = max(0.0, min(1.0, float(sensitivity)))
        self.scorer = scorer or ComplexityScorer()

    def decide(
        self,
        inp: Any,
        recent_turns: Optional[Sequence[Any]] = None,
        affect: Optional[Any] = None,
        affect_tag: Optional[str] = None,
        reality_bridge: Optional[Any] = None,
        sensitivity: Optional[float] = None,
    ) -> ReasoningDecision:
        eff_sens = self.sensitivity if sensitivity is None else max(0.0, min(1.0, float(sensitivity)))
        score, reasons = self.scorer.score(
            inp,
            recent_turns=recent_turns,
            affect=affect,
            affect_tag=affect_tag,
            reality_bridge=reality_bridge,
        )
        # At sensitivity=0.5 -> threshold=0.50; at 1.0 -> 0.25; at 0.0 -> 0.75.
        threshold = round(0.75 - 0.50 * eff_sens, 4)
        if "explicit_trigger" in reasons and eff_sens > 0.0:
            thinking = True
        else:
            thinking = score >= threshold
        timeout_sec = SYSTEM2_TIMEOUT_SEC if thinking else SYSTEM1_TIMEOUT_SEC
        return ReasoningDecision(
            thinking_enabled=thinking,
            timeout_sec=timeout_sec,
            score=score,
            reasons=reasons,
        )
