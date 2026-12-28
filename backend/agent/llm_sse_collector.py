"""OpenAI-compatible SSE stream collector for optional LLM TTFT and decode tok/s measurement.

Reassembles streamed chat completion deltas into a standard non-streaming JSON payload so
downstream tool-calling, reasoning_content, DSML fallback extraction, and fake-200 error
detection behave identically to regular POST responses.
"""
from __future__ import annotations

import json
import time
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple


class SSEStreamError(RuntimeError):
    """Raised when an SSE stream embeds an upstream error payload."""


def _delta_has_meaningful_token(delta: Dict[str, Any]) -> bool:
    """True only when a chunk carries actual text, reasoning, or tool-call payload (not role-only)."""
    if not isinstance(delta, dict):
        return False
    content = delta.get("content")
    if isinstance(content, str) and content:
        return True
    reasoning = delta.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning:
        return True
    tcs = delta.get("tool_calls")
    if isinstance(tcs, list) and len(tcs) > 0:
        for tc in tcs:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            if tc.get("id") or fn.get("name") or fn.get("arguments"):
                return True
    return False


async def collect_chat_completion_sse(
    lines: AsyncIterator[str],
    *,
    started_mono: float,
    default_model: str = "",
) -> Tuple[Dict[str, Any], float, float]:
    """Consume SSE lines and return (openai_json_dict, ttft_ms, decode_ms)."""
    resp_id: Optional[str] = None
    model_name: str = default_model
    role: str = "assistant"
    content_parts: List[str] = []
    reasoning_parts: List[str] = []
    tool_calls_by_idx: Dict[int, Dict[str, Any]] = {}
    finish_reason: Optional[str] = None
    usage: Optional[Dict[str, Any]] = None

    first_token_mono: Optional[float] = None
    last_token_mono: Optional[float] = None

    async for raw_line in lines:
        if raw_line is None:
            continue
        line = raw_line.strip()
        if not line or line.startswith(":"):
            continue
        if not line.startswith("data:"):
            continue
        data_str = line[5:].strip()
        if not data_str:
            continue
        if data_str == "[DONE]":
            break
        try:
            chunk = json.loads(data_str)
        except json.JSONDecodeError:
            continue
        if not isinstance(chunk, dict):
            continue

        if chunk.get("error") and not chunk.get("choices"):
            err_obj = chunk["error"]
            err_msg = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
            raise SSEStreamError(f"Upstream SSE error: {err_msg}")

        if chunk.get("id") and resp_id is None:
            resp_id = str(chunk["id"])
        if chunk.get("model"):
            model_name = str(chunk["model"])
        if isinstance(chunk.get("usage"), dict):
            usage = chunk["usage"]

        choices = chunk.get("choices")
        if not isinstance(choices, list) or not choices:
            continue
        first = choices[0] if isinstance(choices[0], dict) else {}
        if first.get("finish_reason") is not None:
            finish_reason = str(first["finish_reason"])

        delta = first.get("delta")
        if not isinstance(delta, dict):
            continue

        if delta.get("role"):
            role = str(delta["role"])

        if _delta_has_meaningful_token(delta):
            now_m = time.perf_counter()
            if first_token_mono is None:
                first_token_mono = now_m
            last_token_mono = now_m

        d_content = delta.get("content")
        if isinstance(d_content, str) and d_content:
            content_parts.append(d_content)

        d_reasoning = delta.get("reasoning_content")
        if isinstance(d_reasoning, str) and d_reasoning:
            reasoning_parts.append(d_reasoning)

        d_tool_calls = delta.get("tool_calls")
        if isinstance(d_tool_calls, list):
            for tc_delta in d_tool_calls:
                if not isinstance(tc_delta, dict):
                    continue
                idx = int(tc_delta.get("index", 0) or 0)
                slot = tool_calls_by_idx.setdefault(
                    idx,
                    {
                        "id": "",
                        "type": "function",
                        "function": {"name": "", "arguments": ""},
                    },
                )
                if tc_delta.get("id"):
                    raw_id = str(tc_delta["id"])
                    if not slot["id"]:
                        slot["id"] = raw_id
                    elif raw_id != slot["id"] and len(raw_id) < len(slot["id"]) and not slot["id"].endswith(raw_id):
                        slot["id"] += raw_id
                if tc_delta.get("type"):
                    slot["type"] = str(tc_delta["type"])
                fn_delta = tc_delta.get("function")
                if isinstance(fn_delta, dict):
                    if fn_delta.get("name"):
                        slot["function"]["name"] += str(fn_delta["name"])
                    if fn_delta.get("arguments"):
                        slot["function"]["arguments"] += str(fn_delta["arguments"])

    end_mono = last_token_mono if last_token_mono is not None else time.perf_counter()
    if first_token_mono is not None:
        ttft_ms = max(0.0, (first_token_mono - started_mono) * 1000.0)
        decode_ms = max(0.0, (end_mono - first_token_mono) * 1000.0)
    else:
        ttft_ms = 0.0
        decode_ms = 0.0

    message: Dict[str, Any] = {
        "role": role,
        "content": "".join(content_parts),
    }
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    if tool_calls_by_idx:
        message["tool_calls"] = [tool_calls_by_idx[i] for i in sorted(tool_calls_by_idx)]

    assembled: Dict[str, Any] = {
        "model": model_name or None,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish_reason,
            }
        ],
    }
    if resp_id is not None:
        assembled["id"] = resp_id
    if usage is not None:
        assembled["usage"] = usage
    return assembled, round(ttft_ms, 2), round(decode_ms, 2)
