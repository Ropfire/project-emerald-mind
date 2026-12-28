"""TurnRetryBudget, per-turn hygiene context, and Cache-First PromptBudgetAssembler."""
from __future__ import annotations

import contextvars
import hashlib
import math
import re
import secrets
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Tuple


_CLOSING_FENCE_TAG_RE = re.compile(
    r"</\s*(?:untrusted_data|context_data)\b[^>]*>",
    re.IGNORECASE,
)


def truncate_preserving_fence(
    text: str,
    max_chars: int,
    suffix: str = "...[truncated]",
) -> str:
    """Truncates text to max_chars while preserving closing untrusted/context fence tags."""
    raw = str(text or "")
    limit = max(0, int(max_chars))
    if len(raw) <= limit:
        return raw

    matches = list(_CLOSING_FENCE_TAG_RE.finditer(raw))
    if not matches:
        if limit <= len(suffix):
            return raw[:limit]
        return raw[: limit - len(suffix)] + suffix

    # Preserve every closing fence tag that would otherwise be dropped by slicing.
    dropped_tags: List[str] = []
    head_budget = limit - len(suffix)
    for _ in range(len(matches) + 1):
        current_dropped = [m for m in matches if m.end() > max(0, head_budget)]
        if not current_dropped:
            dropped_tags = []
            break
        tail_str = "".join("\n" + m.group(0) for m in current_dropped)
        next_budget = limit - len(suffix) - len(tail_str)
        # Never slice through the middle of a fence tag already inside the head.
        for m in matches:
            if m.start() < next_budget < m.end():
                next_budget = m.start()
        next_tags = [m.group(0) for m in current_dropped]
        if next_budget == head_budget and next_tags == dropped_tags:
            break
        head_budget = next_budget
        dropped_tags = next_tags

    if not dropped_tags:
        if limit <= len(suffix):
            return raw[:limit]
        return raw[:head_budget] + suffix

    tail = "".join("\n" + tag for tag in dropped_tags)
    if head_budget <= 0:
        return tail.lstrip("\n")
    return raw[:head_budget].rstrip() + suffix + tail


def _is_context_message(msg: Dict[str, Any]) -> bool:
    if str(msg.get("role") or "") != "user":
        return False
    txt, _ = PromptBudgetAssembler._extract_content_for_budget(msg.get("content"))
    return txt.startswith("[Context]")


def _truncate_message_content(msg: Dict[str, Any], target_chars: int) -> Tuple[Dict[str, Any], bool]:
    raw_content = msg.get("content")
    if isinstance(raw_content, list):
        best_idx = -1
        best_len = -1
        for i, part in enumerate(raw_content):
            if isinstance(part, dict) and str(part.get("type") or "").lower() == "text":
                tlen = len(str(part.get("text") or ""))
                if tlen > best_len:
                    best_len = tlen
                    best_idx = i
        if best_idx < 0 or best_len <= target_chars:
            return msg, False
        new_parts = list(raw_content)
        part_copy = dict(new_parts[best_idx])
        part_copy["text"] = truncate_preserving_fence(str(part_copy.get("text") or ""), target_chars)
        new_parts[best_idx] = part_copy
        msg_copy = dict(msg)
        msg_copy["content"] = new_parts
        return msg_copy, True

    raw_text = str(raw_content or "")
    if len(raw_text) <= target_chars:
        return msg, False
    msg_copy = dict(msg)
    msg_copy["content"] = truncate_preserving_fence(raw_text, target_chars)
    return msg_copy, True


def retrim_messages_for_budget(
    messages: List[Dict[str, Any]],
    max_prompt_tokens: int,
) -> Tuple[List[Dict[str, Any]], bool]:
    """
    Lazily enforces max_prompt_tokens on an assembled message list.
    Returns (messages, False) with zero object/byte mutation when already within budget.
    When over budget (e.g. cloud->local fallback), drops oldest non-system history pairs
    and trims dynamic middle/trailing blocks using truncate_preserving_fence() while
    preserving messages[0], the last user message, and all closing fence tags.
    """
    if not messages:
        return messages, False

    limit = max(0, int(max_prompt_tokens))
    total = PromptBudgetAssembler.analyze_messages(messages)["total_est_tokens"]
    if total <= limit:
        return messages, False

    working: List[Dict[str, Any]] = list(messages)
    changed = False

    def _find_last_user_idx() -> Optional[int]:
        for idx in range(len(working) - 1, 0, -1):
            if str(working[idx].get("role") or "") == "user":
                return idx
        return None

    # Pass 1: drop oldest non-system, non-[Context] history pairs strictly before last user message.
    while total > limit:
        last_user_idx = _find_last_user_idx()
        upper_bound = last_user_idx if last_user_idx is not None else len(working)
        drop_indices: List[int] = []
        i = 1
        while i < upper_bound:
            if _is_context_message(working[i]):
                i += 1
                continue
            role = str(working[i].get("role") or "")
            if role == "assistant" and working[i].get("tool_calls"):
                group = [i]
                j = i + 1
                while j < upper_bound and str(working[j].get("role") or "") == "tool":
                    group.append(j)
                    j += 1
                drop_indices = group
                break
            if role == "user":
                group = [i]
                if i + 1 < upper_bound and not _is_context_message(working[i + 1]) and str(working[i + 1].get("role") or "") == "assistant":
                    group.append(i + 1)
                    j = i + 2
                    if working[i + 1].get("tool_calls"):
                        while j < upper_bound and str(working[j].get("role") or "") == "tool":
                            group.append(j)
                            j += 1
                drop_indices = group
                break
            drop_indices = [i]
            break

        if not drop_indices:
            break
        for idx in reversed(drop_indices):
            del working[idx]
        changed = True
        total = PromptBudgetAssembler.analyze_messages(working)["total_est_tokens"]

    # Pass 2: fence-safe truncation of remaining dynamic [Context] or trailing non-user blocks.
    if total > limit:
        last_user_idx = _find_last_user_idx()
        protected = {0}
        if last_user_idx is not None:
            protected.add(last_user_idx)
        candidates = [idx for idx in range(len(working)) if idx not in protected]
        for target_chars in (1600, 800, 400, 120, 0):
            if total <= limit:
                break
            # Trim largest dynamic candidate first.
            scored = []
            for idx in candidates:
                txt, _ = PromptBudgetAssembler._extract_content_for_budget(working[idx].get("content"))
                scored.append((len(txt), idx))
            scored.sort(reverse=True)
            step_changed = False
            for cur_len, idx in scored:
                if total <= limit:
                    break
                if cur_len <= target_chars:
                    continue
                new_msg, did_trunc = _truncate_message_content(working[idx], target_chars)
                if did_trunc:
                    working[idx] = new_msg
                    changed = True
                    step_changed = True
                    total = PromptBudgetAssembler.analyze_messages(working)["total_est_tokens"]
            if not step_changed and target_chars == 0:
                break

    if not changed:
        return messages, False
    return working, True


def estimate_tokens(text: Optional[str]) -> int:
    """Fast deterministic token estimate (~2.3 chars/token for Cyrillic, ~3.8 for ASCII/JSON)."""
    raw = str(text or "")
    if not raw:
        return 0
    cyr = sum(1 for ch in raw if "\u0400" <= ch <= "\u04ff")
    other = len(raw) - cyr
    est = (cyr / 2.3) + (other / 3.8)
    return max(1, int(math.ceil(est)))


class TurnRetryBudget:
    """Shared per-turn extra LLM call budget across all hygiene filters."""

    def __init__(self, max_extra_calls: int = 1) -> None:
        self.max_extra_calls = max(0, int(max_extra_calls))
        self.used = 0
        self.reasons: List[str] = []

    @property
    def remaining(self) -> int:
        return max(0, self.max_extra_calls - self.used)

    def can_retry(self) -> bool:
        return self.used < self.max_extra_calls

    def consume(self, reason: str) -> bool:
        if not self.can_retry():
            return False
        self.used += 1
        self.reasons.append(str(reason or "retry")[:64])
        return True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "max_extra_calls": self.max_extra_calls,
            "used": self.used,
            "remaining": self.remaining,
            "reasons": list(self.reasons),
        }


@dataclass
class TurnHygieneContext:
    """Per-turn security & hygiene state propagated via ContextVar."""

    channel: str = "mas"
    tainted: bool = False
    tainted_sources: List[str] = field(default_factory=list)
    injection_detected: bool = False
    tainted_policy: str = "balanced"
    hitl_approved: bool = False
    sensitive_archive_read: bool = False
    nonce: str = field(default_factory=lambda: secrets.token_hex(6))
    retry_budget: TurnRetryBudget = field(default_factory=lambda: TurnRetryBudget(1))

    def mark_tainted(self, source: str, *, injection: bool = False) -> None:
        self.tainted = True
        src = str(source or "external")[:64]
        if src not in self.tainted_sources:
            self.tainted_sources.append(src)
        if injection:
            self.injection_detected = True

    def mark_sensitive_archive_read(self) -> None:
        self.sensitive_archive_read = True

    def is_background_channel(self) -> bool:
        return self.channel in ("proactive", "idle", "recipe")


_TURN_HYGIENE_VAR: contextvars.ContextVar[Optional[TurnHygieneContext]] = contextvars.ContextVar(
    "monika_turn_hygiene_ctx",
    default=None,
)


def get_turn_hygiene_context() -> Optional[TurnHygieneContext]:
    return _TURN_HYGIENE_VAR.get()


@contextmanager
def turn_hygiene_scope(
    *,
    channel: str = "mas",
    tainted: bool = False,
    tainted_policy: str = "balanced",
    max_extra_retries: int = 1,
    hitl_approved: bool = False,
    nonce: Optional[str] = None,
) -> Iterator[TurnHygieneContext]:
    ctx = TurnHygieneContext(
        channel=str(channel or "mas").lower()[:32],
        tainted=bool(tainted),
        tainted_policy=str(tainted_policy or "balanced").lower(),
        hitl_approved=bool(hitl_approved),
        nonce=nonce or secrets.token_hex(6),
        retry_budget=TurnRetryBudget(max_extra_calls=max_extra_retries),
    )
    tok = _TURN_HYGIENE_VAR.set(ctx)
    try:
        yield ctx
    finally:
        _TURN_HYGIENE_VAR.reset(tok)


@contextmanager
def scoped_llm_channel(channel: str) -> Iterator[TurnHygieneContext]:
    """Temporarily sets the effective LLM audit channel without mutating outer turn state."""
    parent = _TURN_HYGIENE_VAR.get()
    eff = str(channel or "mas").lower()[:32]
    if parent is not None:
        ctx = TurnHygieneContext(
            channel=eff,
            tainted=parent.tainted,
            tainted_sources=list(parent.tainted_sources),
            injection_detected=parent.injection_detected,
            tainted_policy=parent.tainted_policy,
            hitl_approved=parent.hitl_approved,
            sensitive_archive_read=parent.sensitive_archive_read,
            nonce=parent.nonce,
            retry_budget=parent.retry_budget,
        )
    else:
        ctx = TurnHygieneContext(channel=eff)
    tok = _TURN_HYGIENE_VAR.set(ctx)
    try:
        yield ctx
    finally:
        _TURN_HYGIENE_VAR.reset(tok)


class PromptBudgetAssembler:
    """
    Cache-First prompt assembler across all channels (MAS, Telegram, Dashboard, Proactive).
    - Always enforces `kv_cache_context=True` so the system prefix stays byte-identical.
    - Tracks per-block token estimates and trims lowest-priority dynamic blocks when > budget.
    """

    DEFAULT_TRIM_ORDER: Tuple[str, ...] = (
        "relevant_facts",
        "wardrobe_and_gifts",
        "vision",
        "native_history",
        "compact_summary",
        "system_context",
        "tier0_digest",
        "history",
    )

    def __init__(self, max_prompt_tokens: int = 48000) -> None:
        self.max_prompt_tokens = max(2048, int(max_prompt_tokens))

    @staticmethod
    def _extract_content_for_budget(raw_content: Any) -> Tuple[str, int]:
        if isinstance(raw_content, list):
            txt_parts: List[str] = []
            img_count = 0
            for part in raw_content:
                if isinstance(part, dict):
                    ptype = str(part.get("type") or "").lower()
                    if ptype == "text":
                        txt_parts.append(str(part.get("text") or ""))
                    elif ptype in ("image_url", "input_image"):
                        img_count += 1
            return "\n".join(txt_parts), img_count * 300
        return str(raw_content or ""), 0

    @staticmethod
    def prefix_hash(messages: List[Dict[str, Any]]) -> str:
        if not messages:
            return ""
        first_txt, _ = PromptBudgetAssembler._extract_content_for_budget(messages[0].get("content"))
        return hashlib.blake2b(first_txt.encode("utf-8", errors="ignore"), digest_size=12).hexdigest()

    @staticmethod
    def analyze_messages(messages: List[Dict[str, Any]]) -> Dict[str, Any]:
        block_tokens: Dict[str, int] = {}
        total_tokens = 0
        for idx, msg in enumerate(messages or []):
            content, media_tok = PromptBudgetAssembler._extract_content_for_budget(msg.get("content"))
            role = str(msg.get("role") or "unknown")
            tok = estimate_tokens(content) + media_tok
            total_tokens += tok
            label = f"{idx}:{role}"
            if idx == 0 and role == "system":
                label = "system_prefix"
            elif role == "user" and content.startswith("[Context]"):
                label = "dynamic_context"
            block_tokens[label] = block_tokens.get(label, 0) + tok
        largest_block = max(block_tokens.items(), key=lambda kv: kv[1])[0] if block_tokens else "none"
        return {
            "total_est_tokens": total_tokens,
            "blocks": block_tokens,
            "largest_block": largest_block,
            "prefix_hash": PromptBudgetAssembler.prefix_hash(messages),
        }

    def assemble_chat(
        self,
        *,
        player_name: str,
        affection: float,
        core_memory: Any,
        relevant_facts: List[Any],
        history: List[Any],
        tier0_digest: str = "",
        system_context: str = "",
        tools_enabled: bool = False,
        structured_dialogue: bool = False,
        sprite_palette_block: str = "",
        native_history: Optional[List[Dict[str, str]]] = None,
        compact_summary: str = "",
        daily_life_line: str = "",
        monika_likes: Optional[List[str]] = None,
        user_message: str = "",
        allow_18_plus: bool = False,
    ) -> Tuple[List[Dict[str, str]], Dict[str, Any]]:
        from backend.agent.pipeline.prompt_compat import format_monika_prompt

        facts_copy = list(relevant_facts or [])
        hist_copy = list(history or [])
        nat_copy = list(native_history) if native_history else None
        sys_ctx = str(system_context or "")
        t0 = str(tier0_digest or "")
        comp = str(compact_summary or "")

        def _build() -> List[Dict[str, str]]:
            msgs = format_monika_prompt(
                player_name=player_name,
                affection=affection,
                core_memory=core_memory,
                relevant_facts=facts_copy,
                history=hist_copy,
                tier0_digest=t0,
                system_context=sys_ctx,
                tools_enabled=tools_enabled,
                structured_dialogue=structured_dialogue,
                sprite_palette_block=sprite_palette_block,
                native_history=nat_copy,
                compact_summary=comp,
                daily_life_line=daily_life_line,
                monika_likes=monika_likes,
                kv_cache_context=True,
                allow_18_plus=bool(allow_18_plus),
                user_message=user_message,
            )
            if user_message:
                msgs.append({"role": "user", "content": user_message})
            return msgs

        msgs = _build()
        audit = self.analyze_messages(msgs)
        trimmed: List[str] = []

        # Priority trimming of dynamic tail blocks without touching static system prefix
        if audit["total_est_tokens"] > self.max_prompt_tokens and facts_copy:
            facts_copy = facts_copy[:2]
            trimmed.append("relevant_facts")
            msgs = _build()
            audit = self.analyze_messages(msgs)

        if audit["total_est_tokens"] > self.max_prompt_tokens and nat_copy and len(nat_copy) > 3:
            nat_copy = nat_copy[-3:]
            trimmed.append("native_history")
            msgs = _build()
            audit = self.analyze_messages(msgs)

        if audit["total_est_tokens"] > self.max_prompt_tokens and len(sys_ctx) > 2400:
            sys_ctx = truncate_preserving_fence(
                sys_ctx,
                2400,
                suffix="\n...[контекст сокращён по бюджету токенов]",
            )
            trimmed.append("system_context")
            msgs = _build()
            audit = self.analyze_messages(msgs)

        if audit["total_est_tokens"] > self.max_prompt_tokens and len(t0) > 1200:
            t0 = t0[:1200] + "..."
            trimmed.append("tier0_digest")
            msgs = _build()
            audit = self.analyze_messages(msgs)

        if audit["total_est_tokens"] > self.max_prompt_tokens and len(hist_copy) > 3:
            hist_copy = hist_copy[-3:]
            trimmed.append("history")
            msgs = _build()
            audit = self.analyze_messages(msgs)

        audit["trimmed_blocks"] = trimmed
        audit["over_budget"] = audit["total_est_tokens"] > self.max_prompt_tokens
        audit["kv_cache_enforced"] = True
        return msgs, audit

    def assemble_proactive(
        self,
        *,
        player_name: str,
        affection: float,
        core_memory: Any,
        relevant_facts: List[Any],
        history: List[Any],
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
        allow_18_plus: bool = False,
    ) -> Tuple[List[Dict[str, str]], Dict[str, Any]]:
        from backend.agent.pipeline.prompt_compat import format_proactive_prompt

        facts_copy = list(relevant_facts or [])
        hist_copy = list(history or [])
        sys_ctx = str(system_context or "")
        topics_copy = list(past_topics) if past_topics else None

        def _build() -> List[Dict[str, str]]:
            return format_proactive_prompt(
                player_name=player_name,
                affection=affection,
                core_memory=core_memory,
                relevant_facts=facts_copy,
                history=hist_copy,
                time_of_day=time_of_day,
                diary_excerpt=diary_excerpt,
                tier0_digest=tier0_digest,
                system_context=sys_ctx,
                past_topics=topics_copy,
                seed_hint=seed_hint,
                ask_mode=ask_mode,
                tools_enabled=tools_enabled,
                structured_dialogue=structured_dialogue,
                sprite_palette_block=sprite_palette_block,
                daily_life_line=daily_life_line,
                monika_likes=monika_likes,
                kv_cache_context=True,
                allow_18_plus=bool(allow_18_plus),
            )

        msgs = _build()
        audit = self.analyze_messages(msgs)
        trimmed: List[str] = []

        if audit["total_est_tokens"] > self.max_prompt_tokens and topics_copy and len(topics_copy) > 15:
            topics_copy = topics_copy[-15:]
            trimmed.append("past_topics")
            msgs = _build()
            audit = self.analyze_messages(msgs)

        if audit["total_est_tokens"] > self.max_prompt_tokens and len(sys_ctx) > 2400:
            sys_ctx = truncate_preserving_fence(
                sys_ctx,
                2400,
                suffix="\n...[контекст сокращён по бюджету токенов]",
            )
            trimmed.append("system_context")
            msgs = _build()
            audit = self.analyze_messages(msgs)

        if audit["total_est_tokens"] > self.max_prompt_tokens and len(hist_copy) > 6:
            hist_copy = hist_copy[-6:]
            trimmed.append("history")
            msgs = _build()
            audit = self.analyze_messages(msgs)

        audit["trimmed_blocks"] = trimmed
        audit["over_budget"] = audit["total_est_tokens"] > self.max_prompt_tokens
        audit["kv_cache_enforced"] = True
        return msgs, audit
