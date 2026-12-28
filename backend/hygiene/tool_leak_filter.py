"""Batch Tool-Leak Filter (N.E.K.O. inspired) + hourly leak alert + redacted leak_samples.jsonl."""
from __future__ import annotations

import json
import logging
import re
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Deque, Dict, Iterable, List, Optional, Set, Tuple

from backend.diagnostics.redactor import SecretRedactor

logger = logging.getLogger("monika.hygiene.tool_leak")

_PROTECTED_CODE_RE = re.compile(r"```[\s\S]*?```", re.MULTILINE)

_DSML_FULL_RE = re.compile(
    r"<[^\w>\n]{0,4}DSML[^\w>\n]{0,4}(?:function_)?calls\b[^>]*>[\s\S]*?"
    r"(?:</[^\w>\n]{0,4}DSML[^\w>\n]{0,4}(?:function_)?calls\b[^>]*>|$)",
    re.IGNORECASE,
)
_DSML_ANY_TAG_RE = re.compile(r"</?[^\w>\n]{0,4}DSML[^\w>\n]{0,4}[^>]*>", re.IGNORECASE)
_XML_CALL_RE = re.compile(
    r"<(?:tool_call|invoke|function_calls?)\b[^>]*>[\s\S]*?(?:</(?:tool_call|invoke|function_calls?)>|$)",
    re.IGNORECASE,
)
_FUNC_EQ_RE = re.compile(r"<function\s*=\s*[^>]+>[\s\S]*?(?:</function>|$)", re.IGNORECASE)

_THINK_CLOSED_RE = re.compile(
    r"<(?:think|thinking|thought|reasoning)\b[^>]*>[\s\S]*?</(?:think|thinking|thought|reasoning)>",
    re.IGNORECASE,
)
_THINK_UNCLOSED_RE = re.compile(
    r"<(?:think|thinking|thought|reasoning)\b[^>]*>[\s\S]*$",
    re.IGNORECASE,
)
_THINK_ORPHAN_CLOSE_RE = re.compile(
    r"</?(?:think|thinking|thought|reasoning)\b[^>]*>",
    re.IGNORECASE,
)
_SPEAKER_PREFIX_RE = re.compile(
    r"(?im)^\s*(?:Моника|Monika)\s*:\s+",
)
_STRAY_CYRILLIC_PROTO_RE = re.compile(
    r"https?://(?=[а-яА-ЯёЁ])",
)

_JSON_CALL_OBJ_RE = re.compile(
    r'\{\s*"(?:name|tool|function)"\s*:\s*"[^"]+"\s*,\s*"(?:arguments|parameters|args)"\s*:[\s\S]*?\}',
    re.IGNORECASE,
)
_PSEUDO_FUNC_RE = re.compile(
    r"(?m)^\s*functions\.[a-zA-Z0-9_]+\s*\([^\n]*\)\s*;?\s*$"
)
_STRAY_JSON_KEYS_RE = re.compile(
    r'(?m)^\s*(?:[\[{]\s*)?"(?:segments|dialogues|keep_expression|await_input|actions)"\s*:\s*.*$'
)

_SERVICE_MARKERS_RE = re.compile(
    r"\[(?:SYSTEM|TOOL_RESULT|CONTEXT|UNTRUSTED_RECIPE_DATA|/UNTRUSTED_RECIPE_DATA)\]",
    re.IGNORECASE,
)
_SPRITE_TAG_RE = re.compile(r"\[e:([^\]]+)\]")

_THINK_ALOUD_RE = re.compile(
    r"(?im)(?:^|\n)\s*(?:"
    r"(?:Вызываю|Использую|Запускаю|Выполняю|Сейчас вызову)\s+(?:инструмент|функцию|тул|tool)\s+[`'\"]?[a-zA-Z0-9_.:-]+[`'\"]?[^\n]*|"
    r"(?:Согласно|По)\s+результат(?:у|ам)\s+(?:инструмента|функции|tool)\s+[`'\"]?[a-zA-Z0-9_.:-]+[`'\"]?[,:]?\s*|"
    r"(?:I(?:'ll| will)\s+(?:call|invoke|use)\s+(?:(?:the\s+)?(?:tool|function)\s+)?`[a-zA-Z0-9_.:-]+`[^\n]*)|"
    r"(?:I(?:'ll| will)\s+(?:call|invoke|use)\s+(?:the\s+)?(?:tool|function)\s+[a-zA-Z0-9_.:-]+[^\n]*)"
    r")",
)


@dataclass
class LeakCleanResult:
    text: str
    leaked: bool = False
    categories: List[str] = field(default_factory=list)
    removed_chars: int = 0
    extracted_tool_calls: List[Dict[str, Any]] = field(default_factory=list)
    is_empty: bool = False


def _extract_xml_or_dsml_calls(raw: str) -> List[Dict[str, Any]]:
    calls: List[Dict[str, Any]] = []
    if not raw:
        return calls
    if "DSML" in raw.upper():
        try:
            from backend.agent.llm_client import extract_dsml_tool_calls

            _, dsml_calls = extract_dsml_tool_calls(raw)
            calls.extend(dsml_calls)
        except Exception:
            pass
    for idx, m in enumerate(
        re.finditer(
            r"<tool_call>\s*(\{[\s\S]*?\})\s*</tool_call>",
            raw,
            flags=re.IGNORECASE,
        ),
        start=1,
    ):
        try:
            obj = json.loads(m.group(1))
            if isinstance(obj, dict) and obj.get("name"):
                args = obj.get("arguments") or obj.get("parameters") or {}
                calls.append({
                    "id": f"rescued_tc_{idx}",
                    "type": "function",
                    "function": {
                        "name": str(obj["name"]),
                        "arguments": json.dumps(args, ensure_ascii=False) if isinstance(args, dict) else str(args),
                    },
                })
        except Exception:
            continue
    return calls


def _should_unprotect_code_block(block: str) -> bool:
    up = block.upper()
    if "DSML|" in up or "<|DSML" in up:
        return True
    if '"segments":' in block or '"dialogues":' in block:
        return True
    return False


def clean_tool_leaks(
    text: str,
    *,
    valid_sprites: Optional[Iterable[str]] = None,
) -> LeakCleanResult:
    """
    Batch-clean LLM output AFTER JSON parsing (never stream-strip JSON).
    Protects user code fences ```...``` unless they contain DSML or broken segment dumps.
    """
    raw = str(text or "")
    if not raw.strip():
        return LeakCleanResult(text="", leaked=False, is_empty=True)

    extracted_calls = _extract_xml_or_dsml_calls(raw)

    # Protect fenced code blocks
    placeholders: Dict[str, str] = {}

    def _mask_code(m: re.Match) -> str:
        blk = m.group(0)
        if _should_unprotect_code_block(blk):
            return blk
        key = f"__MONIKA_CODE_BLK_{len(placeholders)}__"
        placeholders[key] = blk
        return key

    work = _PROTECTED_CODE_RE.sub(_mask_code, raw)
    categories: List[str] = []

    def _apply(cat: str, pattern: re.Pattern, repl: Any) -> None:
        nonlocal work
        new_work, count = pattern.subn(repl, work)
        if count > 0 and new_work != work:
            if cat not in categories:
                categories.append(cat)
            work = new_work

    # 1. DSML / XML tool calls
    _apply("dsml_xml", _DSML_FULL_RE, "")
    _apply("dsml_xml", _DSML_ANY_TAG_RE, "")
    _apply("dsml_xml", _XML_CALL_RE, "")
    _apply("dsml_xml", _FUNC_EQ_RE, "")

    # 2. Hidden reasoning (<think>, <thought>, <reasoning>, including unclosed/orphan)
    _apply("thinking_tags", _THINK_CLOSED_RE, "")
    _apply("thinking_tags", _THINK_UNCLOSED_RE, "")
    _apply("thinking_tags", _THINK_ORPHAN_CLOSE_RE, "")
    _apply("service_markers", _SPEAKER_PREFIX_RE, "")
    _apply("service_markers", _STRAY_CYRILLIC_PROTO_RE, "")

    # 3. JSON remnants & pseudocode
    _apply("json_remnants", _JSON_CALL_OBJ_RE, "")
    _apply("json_remnants", _PSEUDO_FUNC_RE, "")
    _apply("json_remnants", _STRAY_JSON_KEYS_RE, "")

    # 4. Service markers & invalid [e:...] sprites
    _apply("service_markers", _SERVICE_MARKERS_RE, "")
    if valid_sprites is not None:
        valid_set: Set[str] = {str(s).strip() for s in valid_sprites if str(s).strip()}

        def _check_sprite(m: re.Match) -> str:
            code = m.group(1).strip()
            if code in valid_set:
                return m.group(0)
            if "invalid_sprite" not in categories:
                categories.append("invalid_sprite")
            return ""

        work = _SPRITE_TAG_RE.sub(_check_sprite, work)

    # 5. Thinking aloud about tools
    _apply("tool_meta_chatter", _THINK_ALOUD_RE, "")

    # Remove empty fenced code blocks left after stripping DSML/JSON inside them
    work = re.sub(r"```[a-zA-Z0-9_-]*\s*```", "", work)

    # Restore protected code blocks
    for key, blk in placeholders.items():
        work = work.replace(key, blk)

    # 6. Whitespace normalization preserving markdown emphasis and paragraphs
    work = re.sub(r"[ \t]{2,}", " ", work)
    work = re.sub(r" *\n *", "\n", work)
    work = re.sub(r"\n{3,}", "\n\n", work).strip()

    removed = max(0, len(raw) - len(work))
    return LeakCleanResult(
        text=work,
        leaked=bool(categories),
        categories=categories,
        removed_chars=removed,
        extracted_tool_calls=extracted_calls,
        is_empty=not bool(work),
    )


class LeakTelemetryTracker:
    """Tracks per-model hourly leak rate, alerts at >30%, and keeps circular redacted samples."""

    def __init__(
        self,
        *,
        samples_path: Optional[Path] = None,
        max_samples: int = 50,
        alert_threshold: float = 0.30,
        min_window_samples: int = 5,
    ) -> None:
        self.samples_path = Path(samples_path) if samples_path else None
        self.max_samples = max(5, int(max_samples))
        self.alert_threshold = float(alert_threshold)
        self.min_window_samples = max(2, int(min_window_samples))
        self._history: Dict[str, Deque[Tuple[float, bool]]] = defaultdict(lambda: deque(maxlen=200))
        self._redactor = SecretRedactor()
        self._last_alert_mono: Dict[str, float] = {}
        self.total_leaks_24h: int = 0

    def record_turn(
        self,
        *,
        model: str,
        provider: str,
        raw_text: str,
        result: LeakCleanResult,
        now_mono: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        now = time.monotonic() if now_mono is None else float(now_mono)
        key = f"{provider or 'unknown'}/{model or 'unknown'}"
        dq = self._history[key]
        dq.append((now, bool(result.leaked)))
        # Keep 1h rolling window
        cutoff = now - 3600.0
        while dq and dq[0][0] < cutoff:
            dq.popleft()

        if result.leaked:
            self.total_leaks_24h += 1
            self._append_sample(
                model=model,
                provider=provider,
                raw_text=raw_text,
                result=result,
            )

        if len(dq) >= self.min_window_samples:
            leak_ratio = sum(1 for _, lk in dq if lk) / len(dq)
            if leak_ratio > self.alert_threshold:
                last_alert = self._last_alert_mono.get(key)
                if last_alert is None or (now - last_alert) >= 1800.0:
                    self._last_alert_mono[key] = now
                    return {
                        "dedup_key": f"hygiene_leak_rate:{key}",
                        "model": key,
                        "leak_ratio": round(leak_ratio, 3),
                        "sample_count": len(dq),
                    }
        return None

    def _append_sample(
        self,
        *,
        model: str,
        provider: str,
        raw_text: str,
        result: LeakCleanResult,
    ) -> None:
        if self.samples_path is None:
            return
        try:
            self.samples_path.parent.mkdir(parents=True, exist_ok=True)
            preview_clean, _ = self._redactor.redact_text((raw_text or "")[:300])
            entry = {
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "provider": str(provider or "unknown")[:48],
                "model": str(model or "unknown")[:96],
                "categories": list(result.categories),
                "removed_chars": result.removed_chars,
                "preview": preview_clean[:200],
            }
            existing: List[str] = []
            if self.samples_path.is_file():
                existing = [
                    ln for ln in self.samples_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()
                ]
            existing.append(json.dumps(entry, ensure_ascii=False))
            trimmed = existing[-self.max_samples :]
            self.samples_path.write_text("\n".join(trimmed) + "\n", encoding="utf-8")
        except Exception:
            logger.debug("Failed to write leak_samples.jsonl", exc_info=True)

    def read_recent_samples(self, limit: int = 20) -> List[Dict[str, Any]]:
        if self.samples_path is None or not self.samples_path.is_file():
            return []
        try:
            lines = [
                ln.strip()
                for ln in self.samples_path.read_text(encoding="utf-8", errors="replace").splitlines()
                if ln.strip()
            ]
            out: List[Dict[str, Any]] = []
            for ln in reversed(lines[-max(1, min(100, int(limit))) :]):
                try:
                    out.append(json.loads(ln))
                except Exception:
                    continue
            return out
        except Exception:
            return []

    def summary(self) -> Dict[str, Any]:
        rates: Dict[str, Dict[str, Any]] = {}
        now = time.monotonic()
        cutoff = now - 3600.0
        high_leak_models: List[str] = []
        for k, dq in self._history.items():
            recent = [lk for ts, lk in dq if ts >= cutoff]
            if not recent:
                continue
            ratio = sum(1 for lk in recent if lk) / len(recent)
            rates[k] = {"count": len(recent), "leaks": sum(1 for lk in recent if lk), "ratio": round(ratio, 3)}
            if len(recent) >= self.min_window_samples and ratio > self.alert_threshold:
                high_leak_models.append(k)
        return {
            "total_leaks_24h": self.total_leaks_24h,
            "hourly_rates": rates,
            "high_leak_models": high_leak_models,
            "alert_threshold": self.alert_threshold,
        }
