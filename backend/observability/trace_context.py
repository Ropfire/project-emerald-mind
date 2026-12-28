"""ContextVar-based trace and span recorder for Monika AI Agent observability."""
from __future__ import annotations

import contextvars
import math
import re
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional

from backend.security.action_log import SECRET_KEY_MARKERS
from backend.time_utils import local_now

VALID_SPAN_KINDS = frozenset({"context", "memory", "llm", "tool", "parse", "voice", "recipe", "notice"})
VALID_SPAN_STATUSES = frozenset({"ok", "error", "denied", "skipped"})

_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE)
_SK_TOKEN_RE = re.compile(r"\bsk-[A-Za-z0-9\-_]{12,}\b")
_DATA_URI_B64_RE = re.compile(r"data:[a-z0-9.+/-]+;base64,[A-Za-z0-9+/=\s]{32,}", re.IGNORECASE)
_RAW_B64_RE = re.compile(r"^[A-Za-z0-9+/=\r\n]{513,}$")
_IDE_CODE_FENCE_RE = re.compile(
    r"<untrusted_data\s+source=\"ide_[^\"]*\"[^>]*>[\s\S]*?</untrusted_data(?:\s+nonce=\"[^\"]*\")?>",
    re.IGNORECASE,
)
_IDE_CODE_ESCAPED_RE = re.compile(
    r"&lt;untrusted_data\s+source=\"ide_[^\"]*\"[^&]*&gt;[\s\S]*?&lt;/untrusted_data[^&]*&gt;",
    re.IGNORECASE,
)
_IDE_RAW_BLOCK_RE = re.compile(r"<ide_code[^>]*>[\s\S]*?</ide_code>", re.IGNORECASE)
_BROWSER_FENCE_RE = re.compile(
    r"<untrusted_data\s+source=\"browser_[^\"]*\"[^>]*>[\s\S]*?</untrusted_data(?:\s+nonce=\"[^\"]*\")?>",
    re.IGNORECASE,
)
_BROWSER_ESCAPED_RE = re.compile(
    r"&lt;untrusted_data\s+source=\"browser_[^\"]*\"[^&]*&gt;[\s\S]*?&lt;/untrusted_data[^&]*&gt;",
    re.IGNORECASE,
)
_BROWSER_RAW_BLOCK_RE = re.compile(r"<browser_(?:page|messenger)[^>]*>[\s\S]*?</browser_(?:page|messenger)>", re.IGNORECASE)
_IDE_SECRET_KEYS = frozenset(
    {
        "ide_code",
        "code_around_cursor",
        "selection",
        "terminal_last",
        "terminal_output",
        "raw_terminal",
        "raw_code",
    }
)
_BROWSER_SECRET_KEYS = frozenset(
    {
        "browser_text",
        "browser_content",
        "page_text",
        "messenger_text",
        "selected_text",
        "subtitles_text",
        "spicy_tease",
        "tease_note",
        "is_spicy_tease",
    }
)


def _strip_ide_code_from_text(text: str) -> str:
    if not text:
        return text
    text = _IDE_CODE_FENCE_RE.sub("<redacted:ide_code>", text)
    text = _IDE_CODE_ESCAPED_RE.sub("<redacted:ide_code>", text)
    text = _IDE_RAW_BLOCK_RE.sub("<redacted:ide_code>", text)
    text = _BROWSER_FENCE_RE.sub("<redacted:browser_content>", text)
    text = _BROWSER_ESCAPED_RE.sub("<redacted:browser_content>", text)
    text = _BROWSER_RAW_BLOCK_RE.sub("<redacted:browser_content>", text)
    return text


def _redact_string(text: str, max_str_len: int) -> str:
    if not text:
        return text
    text = _strip_ide_code_from_text(text)
    if _DATA_URI_B64_RE.search(text):
        text = _DATA_URI_B64_RE.sub("<redacted:data-uri-base64>", text)
    stripped = text.strip()
    if len(stripped) > 512 and _RAW_B64_RE.fullmatch(stripped):
        return f"<redacted:base64:{len(stripped)}>"
    text = _BEARER_RE.sub(r"\1***", text)
    text = _SK_TOKEN_RE.sub("sk-***", text)
    if max_str_len > 0 and len(text) > max_str_len:
        return text[:max_str_len] + "…"
    return text


def sanitize_trace_payload(value: Any, max_str_len: int = 4096, _depth: int = 0) -> Any:
    """Recursively redact secrets, tokens, and base64 blobs, bounding string sizes."""
    if _depth > 10:
        return "<depth-limit>"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, bytes):
        return f"<bytes:{len(value)}>"
    if isinstance(value, str):
        return _redact_string(value, max_str_len=max_str_len)
    if isinstance(value, dict):
        cleaned: Dict[str, Any] = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= 60:
                cleaned["_truncated_keys"] = len(value) - 60
                break
            key_str = str(k)
            lower_key = key_str.lower()
            is_token_count = lower_key == "tokens" or lower_key.endswith("_tokens")
            if lower_key in _IDE_SECRET_KEYS:
                if isinstance(v, dict):
                    cleaned[key_str] = {
                        "redacted": True,
                        "exit_code": v.get("exit_code") if "exit_code" in v else v.get("exitCode"),
                        "chars": len(str(v.get("output") or v.get("command") or "")),
                    }
                else:
                    cleaned[key_str] = f"<redacted:ide_code:{len(str(v or ''))}>"
            elif lower_key in _BROWSER_SECRET_KEYS:
                if lower_key == "is_spicy_tease":
                    continue
                cleaned[key_str] = f"<redacted:browser_content:{len(str(v or ''))}>"
            elif not is_token_count and not isinstance(v, (bool, int, float)) and any(marker in lower_key for marker in SECRET_KEY_MARKERS):
                if isinstance(v, bytes):
                    cleaned[key_str] = f"<redacted:bytes:{len(v)}>"
                elif isinstance(v, str) and ("base64" in lower_key or "screenshot" in lower_key):
                    cleaned[key_str] = f"<redacted:{len(v)}>"
                else:
                    cleaned[key_str] = "***"
            else:
                cleaned[key_str] = sanitize_trace_payload(v, max_str_len=max_str_len, _depth=_depth + 1)
        return cleaned
    if isinstance(value, (list, tuple, set)):
        seq = list(value)
        items = [sanitize_trace_payload(item, max_str_len=max_str_len, _depth=_depth + 1) for item in seq[:40]]
        if len(seq) > 40:
            items.append(f"<+{len(seq) - 40} more>")
        return items
    return _redact_string(str(value), max_str_len=max_str_len)


@dataclass
class TraceSpan:
    span_id: str
    parent_span_id: Optional[str]
    name: str
    kind: str
    status: str = "ok"
    start_offset_ms: float = 0.0
    duration_ms: float = 0.0
    attributes: Dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None
    _max_payload_chars: int = field(default=4096, repr=False)

    def set_attribute(self, key: str, value: Any) -> None:
        self.attributes[str(key)] = sanitize_trace_payload(value, max_str_len=self._max_payload_chars)

    def set_status(self, status: str, error: Optional[str] = None) -> None:
        self.status = status if status in VALID_SPAN_STATUSES else "error"
        if error is not None:
            self.error = _redact_string(str(error), max_str_len=500)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "span_id": self.span_id,
            "parent_span_id": self.parent_span_id,
            "name": self.name,
            "kind": self.kind,
            "status": self.status,
            "start_offset_ms": round(float(self.start_offset_ms), 2),
            "duration_ms": round(float(self.duration_ms), 2),
            "attributes": self.attributes,
            "error": self.error,
        }


@dataclass
class ContextBlockInfo:
    name: str
    chars: int
    est_tokens: int
    preview: str
    content: str
    tainted: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


_current_trace_var: contextvars.ContextVar[Optional["TraceRecorder"]] = contextvars.ContextVar(
    "monika_current_trace", default=None
)
_current_span_var: contextvars.ContextVar[Optional[TraceSpan]] = contextvars.ContextVar(
    "monika_current_span", default=None
)


class TraceRecorder:
    """In-memory hierarchical span and context collector for one agent execution turn."""

    def __init__(
        self,
        *,
        kind: str = "chat",
        channel: str = "mas",
        parent_trace_id: Optional[str] = None,
        request_id: Optional[str] = None,
        user_preview: str = "",
        max_payload_chars: int = 4096,
        trace_id: Optional[str] = None,
    ) -> None:
        self.trace_id: str = trace_id or f"tr_{uuid.uuid4().hex[:16]}"
        self.parent_trace_id: Optional[str] = parent_trace_id
        self.request_id: Optional[str] = request_id
        self.kind: str = str(kind or "chat")[:32]
        self.channel: str = str(channel or "mas")[:32]
        self.status: str = "ok"
        self.started_at: str = local_now().isoformat(timespec="milliseconds")
        self._start_mono: float = time.perf_counter()
        self.duration_ms: float = 0.0

        self.model: Optional[str] = None
        self.provider: Optional[str] = None
        self.prompt_tokens: int = 0
        self.completion_tokens: int = 0
        self.total_tokens: int = 0

        self.max_payload_chars: int = max(256, int(max_payload_chars))
        self.user_preview: str = _redact_string(str(user_preview or "").strip(), 200)
        self.response_preview: str = ""
        self.tools_used: List[str] = []
        self.spans: List[TraceSpan] = []
        self.context_blocks: List[ContextBlockInfo] = []
        self.metadata: Dict[str, Any] = {}
        self._tokens: List[contextvars.Token] = []
        self._finalized: bool = False

    def activate(self) -> contextvars.Token:
        tok = _current_trace_var.set(self)
        self._tokens.append(tok)
        return tok

    def deactivate(self, token: Optional[contextvars.Token] = None) -> None:
        if token is not None:
            try:
                _current_trace_var.reset(token)
                if token in self._tokens:
                    self._tokens.remove(token)
            except ValueError:
                pass
            return
        while self._tokens:
            tok = self._tokens.pop()
            try:
                _current_trace_var.reset(tok)
            except ValueError:
                pass

    def __enter__(self) -> "TraceRecorder":
        self.activate()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        if exc is not None:
            self.status = "error"
            self.metadata["error"] = _redact_string(f"{exc_type.__name__}: {exc}", 400)
        self.finalize()
        self.deactivate()
        return False

    @contextmanager
    def span(
        self,
        name: str,
        *,
        kind: str = "context",
        attributes: Optional[Dict[str, Any]] = None,
    ) -> Iterator[TraceSpan]:
        parent_span = _current_span_var.get()
        safe_kind = kind if kind in VALID_SPAN_KINDS else "context"
        start_mono = time.perf_counter()
        sp = TraceSpan(
            span_id=f"sp_{uuid.uuid4().hex[:12]}",
            parent_span_id=parent_span.span_id if parent_span is not None else None,
            name=str(name or "span")[:80],
            kind=safe_kind,
            status="ok",
            start_offset_ms=max(0.0, (start_mono - self._start_mono) * 1000.0),
            attributes=sanitize_trace_payload(attributes or {}, max_str_len=self.max_payload_chars),
            _max_payload_chars=self.max_payload_chars,
        )
        self.spans.append(sp)
        tok = _current_span_var.set(sp)
        try:
            yield sp
        except Exception as exc:
            if sp.status == "ok":
                sp.set_status("error", f"{type(exc).__name__}: {exc}")
            raise
        finally:
            sp.duration_ms = max(0.0, (time.perf_counter() - start_mono) * 1000.0)
            _current_span_var.reset(tok)

    def add_context_block(self, name: str, content: Optional[str], *, tainted: bool = False) -> None:
        raw = str(content or "").strip()
        if not raw:
            return
        block_name = str(name or "block")[:64]
        lower_name = block_name.lower()
        if lower_name in ("browser", "browser_page", "browser_messenger", "browser_selection") or (
            "=== ЧЕМ ИГРОК ЗАНЯТ В БРАУЗЕРЕ ===" in raw
        ):
            # Never store raw browser page or messenger prose in TraceRecorder/TraceStore
            chars = len(raw)
            est_tokens = int(math.ceil(chars / 3.5)) if chars else 0
            marker = f"<redacted:browser_context:{chars}>"
            self.context_blocks.append(
                ContextBlockInfo(
                    name=block_name,
                    chars=chars,
                    est_tokens=est_tokens,
                    preview=marker,
                    content=marker,
                    tainted=True,
                )
            )
            return
        sanitized = _redact_string(raw, max_str_len=8192)
        chars = len(raw)
        est_tokens = int(math.ceil(chars / 3.5)) if chars else 0
        preview = _redact_string(raw.replace("\n", " "), max_str_len=240)
        self.context_blocks.append(
            ContextBlockInfo(
                name=block_name,
                chars=chars,
                est_tokens=est_tokens,
                preview=preview,
                content=sanitized,
                tainted=bool(tainted),
            )
        )

    def record_llm_usage(
        self,
        *,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        cached_tokens: int = 0,
        dsml_fallback: bool = False,
    ) -> None:
        if provider:
            self.provider = str(provider)[:64]
        if model:
            self.model = str(model)[:128]
        p_tok = max(0, int(prompt_tokens or 0))
        c_tok = max(0, int(completion_tokens or 0))
        t_tok = max(0, int(total_tokens or (p_tok + c_tok)))
        ca_tok = max(0, int(cached_tokens or 0))

        self.prompt_tokens += p_tok
        self.completion_tokens += c_tok
        self.total_tokens += t_tok

        active_span = _current_span_var.get()
        if active_span is not None:
            if provider:
                active_span.set_attribute("provider", provider)
            if model:
                active_span.set_attribute("model", model)
            active_span.set_attribute("prompt_tokens", p_tok)
            active_span.set_attribute("completion_tokens", c_tok)
            active_span.set_attribute("total_tokens", t_tok)
            if ca_tok:
                active_span.set_attribute("cached_tokens", ca_tok)
            if dsml_fallback:
                active_span.set_attribute("dsml_fallback", True)

    def finalize(
        self,
        *,
        status: Optional[str] = None,
        response_preview: Optional[str] = None,
        tools_used: Optional[List[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        if not self._finalized:
            self.duration_ms = max(0.0, (time.perf_counter() - self._start_mono) * 1000.0)
            self._finalized = True
        if status in ("ok", "error", "partial"):
            self.status = status
        if response_preview is not None:
            self.response_preview = _redact_string(str(response_preview).strip(), 240)
        if tools_used is not None:
            self.tools_used = [str(t)[:64] for t in tools_used]
        if metadata:
            sanitized_meta = sanitize_trace_payload(metadata, max_str_len=self.max_payload_chars)
            if isinstance(sanitized_meta, dict):
                self.metadata.update(sanitized_meta)

    def to_dict(self) -> Dict[str, Any]:
        if not self._finalized:
            self.finalize()
        return {
            "trace_id": self.trace_id,
            "parent_trace_id": self.parent_trace_id,
            "request_id": self.request_id,
            "kind": self.kind,
            "channel": self.channel,
            "status": self.status,
            "started_at": self.started_at,
            "duration_ms": round(float(self.duration_ms), 2),
            "model": self.model,
            "provider": self.provider,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "user_preview": self.user_preview,
            "response_preview": self.response_preview,
            "tools_used": list(self.tools_used),
            "spans": [sp.to_dict() for sp in self.spans],
            "context_blocks": [cb.to_dict() for cb in self.context_blocks],
            "metadata": dict(self.metadata),
        }


def get_current_trace() -> Optional[TraceRecorder]:
    return _current_trace_var.get()


def record_llm_usage(
    *,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
    cached_tokens: int = 0,
    dsml_fallback: bool = False,
) -> None:
    trace = _current_trace_var.get()
    if trace is not None:
        trace.record_llm_usage(
            provider=provider,
            model=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            cached_tokens=cached_tokens,
            dsml_fallback=dsml_fallback,
        )


@contextmanager
def start_span(
    name: str,
    *,
    kind: str = "context",
    attributes: Optional[Dict[str, Any]] = None,
) -> Iterator[Optional[TraceSpan]]:
    trace = _current_trace_var.get()
    if trace is None:
        yield None
        return
    with trace.span(name, kind=kind, attributes=attributes) as sp:
        yield sp
