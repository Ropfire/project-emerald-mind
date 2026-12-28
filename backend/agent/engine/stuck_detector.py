"""5-pattern sliding-window StuckDetector for TurnEngine tool loops."""
from __future__ import annotations

import json
import re
from collections import deque
from dataclasses import dataclass
from typing import Any, Deque, Optional

_OVERFLOW_PATTERNS = (
    "context_length_exceeded",
    "maximum context length",
    "context window",
    "too many tokens",
    "prompt is too long",
    "token limit",
    "max_tokens exceeded",
)
_WHITESPACE_RE = re.compile(r"\s+")


def is_context_overflow_error(message: str) -> bool:
    """Return True when an LLM or tool error indicates context window overflow."""
    low = str(message or "").strip().lower()
    if not low:
        return False
    return any(marker in low for marker in _OVERFLOW_PATTERNS)


def _canonical_text(value: Any, limit: int = 512) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        raw = value
    else:
        try:
            raw = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
        except Exception:
            raw = str(value)
    return _WHITESPACE_RE.sub(" ", raw.strip())[:limit]


@dataclass(frozen=True)
class StuckDetectionResult:
    """Verdict returned by StuckDetector after recording a step."""

    is_stuck: bool
    pattern: Optional[str] = None
    abort_reason: Optional[str] = None
    detail: str = ""


@dataclass(frozen=True)
class _StepRecord:
    kind: str  # "tool" | "monologue" | "overflow"
    action_sig: str
    obs_sig: str
    is_error: bool = False


class StuckDetector:
    """
    Sliding-window detector catching 5 degenerate agent-loop patterns:
    1. repeated_action_error  -> stuck_repeated_tool_error
    2. repeated_action_obs    -> stuck_repeated_action_obs
    3. monologue_loop         -> stuck_monologue_loop
    4. alternating_cycle      -> stuck_alternating_cycle
    5. context_overflow_repeat -> stuck_context_overflow
    """

    def __init__(
        self,
        *,
        window_size: int = 12,
        repeat_threshold: int = 3,
        monologue_threshold: int = 3,
        cycle_repeats: int = 2,
        overflow_threshold: int = 2,
    ) -> None:
        self.window_size = max(4, int(window_size))
        self.repeat_threshold = max(2, int(repeat_threshold))
        self.monologue_threshold = max(2, int(monologue_threshold))
        self.cycle_repeats = max(2, int(cycle_repeats))
        self.overflow_threshold = max(2, int(overflow_threshold))
        self._history: Deque[_StepRecord] = deque(maxlen=self.window_size)

    def reset(self) -> None:
        self._history.clear()

    def record_tool_step(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        observation: Any,
        *,
        is_error: bool = False,
        error: Optional[str] = None,
    ) -> StuckDetectionResult:
        err_text = str(error or "")
        if is_error and is_context_overflow_error(err_text):
            return self.record_context_overflow(err_text)

        action_sig = f"{str(tool_name or '').strip()}|{_canonical_text(arguments)}"
        obs_payload = err_text if (is_error and err_text) else observation
        obs_sig = _canonical_text(obs_payload)
        self._history.append(
            _StepRecord(
                kind="tool",
                action_sig=action_sig,
                obs_sig=obs_sig,
                is_error=bool(is_error),
            )
        )
        return self.check()

    def record_monologue(self, content: str) -> StuckDetectionResult:
        norm = _canonical_text(content)
        self._history.append(
            _StepRecord(
                kind="monologue",
                action_sig="monologue",
                obs_sig=norm,
                is_error=False,
            )
        )
        return self.check()

    def record_context_overflow(self, error_message: str = "") -> StuckDetectionResult:
        self._history.append(
            _StepRecord(
                kind="overflow",
                action_sig="context_overflow",
                obs_sig=_canonical_text(error_message),
                is_error=True,
            )
        )
        return self.check()

    def check(self) -> StuckDetectionResult:
        if not self._history:
            return StuckDetectionResult(is_stuck=False)

        items = list(self._history)
        n = len(items)

        # Pattern 5: Repeated context overflow errors.
        if n >= self.overflow_threshold:
            tail = items[-self.overflow_threshold :]
            if all(r.kind == "overflow" for r in tail):
                return StuckDetectionResult(
                    is_stuck=True,
                    pattern="context_overflow_repeat",
                    abort_reason="stuck_context_overflow",
                    detail=f"Context overflow repeated {self.overflow_threshold} times",
                )

        # Pattern 1 & 2: Repeated identical tool call with error or identical observation.
        if n >= self.repeat_threshold:
            tail = items[-self.repeat_threshold :]
            if all(r.kind == "tool" for r in tail):
                first = tail[0]
                if all(r.action_sig == first.action_sig and r.is_error for r in tail):
                    return StuckDetectionResult(
                        is_stuck=True,
                        pattern="repeated_action_error",
                        abort_reason="stuck_repeated_tool_error",
                        detail=f"Failing tool call repeated {self.repeat_threshold} times: {first.action_sig[:120]}",
                    )
                if all(
                    r.action_sig == first.action_sig and r.obs_sig == first.obs_sig and not r.is_error
                    for r in tail
                ):
                    return StuckDetectionResult(
                        is_stuck=True,
                        pattern="repeated_action_obs",
                        abort_reason="stuck_repeated_action_obs",
                        detail=f"Identical tool call and observation repeated {self.repeat_threshold} times",
                    )

        # Pattern 3: Monologue loop (repeated non-progressing assistant outputs).
        if n >= self.monologue_threshold:
            tail = items[-self.monologue_threshold :]
            if all(r.kind == "monologue" for r in tail):
                first_obs = tail[0].obs_sig
                if all(r.obs_sig == first_obs for r in tail):
                    return StuckDetectionResult(
                        is_stuck=True,
                        pattern="monologue_loop",
                        abort_reason="stuck_monologue_loop",
                        detail=f"Assistant monologue repeated {self.monologue_threshold} times without progress",
                    )

        # Pattern 4: Alternating A -> B -> A -> B tool cycle.
        cycle_len = 2 * self.cycle_repeats
        if n >= cycle_len:
            tail = items[-cycle_len:]
            if all(r.kind == "tool" for r in tail):
                a, b = tail[0], tail[1]
                sig_a = (a.action_sig, a.obs_sig, a.is_error)
                sig_b = (b.action_sig, b.obs_sig, b.is_error)
                if sig_a != sig_b:
                    matches = True
                    for idx, rec in enumerate(tail):
                        expected = sig_a if idx % 2 == 0 else sig_b
                        if (rec.action_sig, rec.obs_sig, rec.is_error) != expected:
                            matches = False
                            break
                    if matches:
                        return StuckDetectionResult(
                            is_stuck=True,
                            pattern="alternating_cycle",
                            abort_reason="stuck_alternating_cycle",
                            detail=f"Alternating 2-step tool cycle repeated {self.cycle_repeats} times",
                        )

        return StuckDetectionResult(is_stuck=False)
