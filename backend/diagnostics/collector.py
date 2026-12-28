"""In-memory diagnostic bundle collector (RAM io.BytesIO, <= 5 MB, strict allowlist)."""
from __future__ import annotations

import io
import json
import re
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import yaml

from backend.diagnostics.doctor import run_moni_doctor
from backend.diagnostics.redactor import SecretRedactor

EXCLUDED_DIAGNOSTIC_FILES = frozenset({"leak_samples.jsonl", "memory.db", "telemetry.db"})

_ERR_LINE_RE = re.compile(r"\b(ERROR|CRITICAL|FATAL|Traceback|Exception|Error:)\b", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"(20\d{2}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})")

CATEGORY_TEMPLATES: Dict[str, Tuple[str, str]] = {
    "mas-client": ("crash_report.yml", "bug,mas-client"),
    "translation": ("translation_bug.yml", "translation,mas-ru"),
    "voice": ("bug_report.yml", "bug,voice"),
    "llm": ("bug_report.yml", "bug,llm"),
    "telegram-ha": ("bug_report.yml", "bug,integrations"),
    "memory": ("bug_report.yml", "bug,memory"),
    "other": ("bug_report.yml", "bug"),
}


def slice_log_text(
    raw_text: str,
    *,
    tail_lines: int = 1000,
    error_window_hours: int = 72,
    max_chars: int = 450_000,
    now: Optional[datetime] = None,
) -> str:
    """Keep last `tail_lines` PLUS all ERROR/CRITICAL/Traceback lines within `error_window_hours`."""
    if not raw_text:
        return ""
    lines = raw_text.splitlines()
    if len(lines) <= tail_lines and len(raw_text) <= max_chars:
        return raw_text

    ref_now = now or datetime.now(timezone.utc)
    cutoff = ref_now - timedelta(hours=max(1, int(error_window_hours)))
    tail_start = max(0, len(lines) - max(1, int(tail_lines)))

    head_errors: List[str] = []
    in_tb = False
    for line in lines[:tail_start]:
        is_err = bool(_ERR_LINE_RE.search(line))
        if is_err or in_tb:
            m = _ISO_DATE_RE.search(line)
            if m:
                try:
                    dt = datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}+00:00")
                    if dt < cutoff:
                        in_tb = False
                        continue
                except ValueError:
                    pass
            head_errors.append(line)
            in_tb = ("Traceback" in line) or (in_tb and (line.startswith(" ") or line.startswith("\t")))
            if len(head_errors) >= 600:
                break

    tail_part = lines[tail_start:]
    parts: List[str] = []
    if head_errors:
        parts.append(f"=== EARLIER ERRORS ({error_window_hours}h window, {len(head_errors)} lines) ===")
        parts.extend(head_errors)
        parts.append("=== RECENT TAIL ===")
    parts.extend(tail_part)
    combined = "\n".join(parts)
    if len(combined) > max_chars:
        # Preserve head errors + newest tail within cap
        err_blob = "\n".join(head_errors)[: max_chars // 3] if head_errors else ""
        rem = max_chars - len(err_blob) - 64
        tail_blob = "\n".join(tail_part)[-max(1000, rem) :]
        combined = (err_blob + "\n\n=== RECENT TAIL (TRUNCATED) ===\n" + tail_blob).strip() if err_blob else tail_blob
    return combined


def _read_tail_file(path: Optional[Path], max_read_bytes: int = 8 * 1024 * 1024) -> str:
    if path is None or not path.is_file():
        return ""
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            if size > max_read_bytes:
                fh.seek(size - max_read_bytes)
                fh.readline()
            return fh.read().decode("utf-8", "replace")
    except OSError:
        return ""


def build_summary_markdown(
    doctor: Dict[str, Any],
    *,
    category: str = "other",
    user_description: str = "",
    redacted_count: int = 0,
    file_names: Optional[List[str]] = None,
) -> str:
    lines = [
        "### MoniDoctor Diagnostic Summary",
        "",
        "| Field | Value |",
        "| :--- | :--- |",
        f"| Status | `{doctor.get('status', 'unknown')}` ({doctor.get('duration_ms', 0)} ms) |",
        f"| Category | `{category}` |",
        f"| Git Commit | `{doctor.get('git_commit', 'unknown')}` |",
        f"| Platform | `{doctor.get('platform', 'unknown')}` |",
        f"| Python | `{doctor.get('python_version', 'unknown')}` |",
        f"| Recent Errors | `{doctor.get('recent_error_count', 0)}` |",
        f"| Error Signature | `{doctor.get('latest_error_signature') or 'none'}` |",
        f"| Redacted Secrets/PII | `{redacted_count}` |",
        "",
        "#### Subsystem Checks",
    ]
    for chk in doctor.get("checks") or []:
        icon = "✅" if chk.get("status") == "ok" else ("⚠️" if chk.get("status") == "warn" else "❌")
        lines.append(f"- {icon} **{chk.get('name', 'check')}**: {chk.get('detail', '')}")

    hyg = doctor.get("hygiene_24h") or {}
    if hyg:
        lines.extend([
            "",
            f"**Runtime Hygiene:** `p95_lag={hyg.get('p95_lag_ms', 0)}ms`, "
            f"`KV={hyg.get('kv_cache_pct', 0)}%`, "
            f"`degraded_tasks={hyg.get('degraded_tasks', 0)}`, "
            f"`bg_budget={hyg.get('bg_budget_pct', 0)}%`",
        ])
        if hyg.get("high_leak_models"):
            lines.append(f"- ⚠️ High leak rate models: {', '.join(hyg['high_leak_models'])}")

    if user_description.strip():
        lines.extend(["", "#### User Description", user_description.strip()[:600]])
    if file_names:
        lines.extend(["", f"**Bundle files ({len(file_names)}):** " + ", ".join(f"`{n}`" for n in file_names)])

    text = "\n".join(lines)
    return text[:3800]


def build_github_issue_url(
    github_repo: str,
    *,
    category: str = "other",
    title: str = "",
    summary_md: str = "",
) -> str:
    repo = (github_repo or "Ropfire/MAS-0.12.18-RU").strip().strip("/")
    template, labels = CATEGORY_TEMPLATES.get(category, ("bug_report.yml", "bug"))
    clean_title = (title or f"[{category}] Bug report").strip()[:120]
    clean_body = (summary_md or "")[:3600]
    return (
        f"https://github.com/{repo}/issues/new"
        f"?template={quote(template)}"
        f"&labels={quote(labels)}"
        f"&title={quote(clean_title)}"
        f"&body={quote(clean_body)}"
    )


async def collect_server_bundle(
    runtime: Any,
    *,
    category: str = "other",
    user_description: str = "",
    include_last_turn_meta: bool = True,
    max_bundle_bytes: int = 5 * 1024 * 1024,
) -> Dict[str, Any]:
    """Collect, sanitize, self-audit, and zip allowlisted server diagnostic files strictly in RAM."""
    cfg = runtime.get("config") if hasattr(runtime, "get") else getattr(runtime, "config", None)
    mem_store = runtime.get("memory_store") if hasattr(runtime, "get") else getattr(runtime, "memory_store", None)
    trace_store = runtime.get("trace_store") if hasattr(runtime, "get") else getattr(runtime, "trace_store", None)

    extra_pii: List[str] = []
    if mem_store is not None and hasattr(mem_store, "get_core_memory"):
        try:
            core = await mem_store.get_core_memory()
            if getattr(core, "player_name", None) and core.player_name not in ("Player", "Игрок"):
                extra_pii.append(str(core.player_name))
            prefs = getattr(core, "active_player_preferences", None) or {}
            for k in ("geolocation", "city", "telegram_username"):
                val = prefs.get(k)
                if val:
                    extra_pii.append(str(val))
        except Exception:
            pass

    redactor = SecretRedactor(extra_pii=extra_pii)
    doctor = await run_moni_doctor(runtime)
    chosen_cat = category if category and category != "auto" else (doctor.get("auto_category") or "other")

    total_redacted = 0
    files: Dict[str, str] = {}

    # 4.5. Privacy exclusion: strip any spicy 18+ or browser text markers from doctor & traces
    def _scrub_spicy_and_browser(obj: Any) -> Any:
        if isinstance(obj, dict):
            if obj.get("is_spicy_tease"):
                return None
            out: Dict[str, Any] = {}
            for k, v in obj.items():
                kl = str(k).lower()
                if kl in ("is_spicy_tease", "tease_note", "spicy_tease", "browser_text", "page_text", "messenger_text"):
                    continue
                cleaned_v = _scrub_spicy_and_browser(v)
                if cleaned_v is not None:
                    out[k] = cleaned_v
            return out
        if isinstance(obj, list):
            res = []
            for item in obj:
                cleaned_item = _scrub_spicy_and_browser(item)
                if cleaned_item is not None:
                    res.append(cleaned_item)
            return res
        return obj

    doctor = _scrub_spicy_and_browser(doctor) or {}
    # 1. MoniDoctor JSON
    doc_json, c = redactor.sanitize_json_payload("doctor.json", doctor)
    files["doctor.json"] = doc_json
    total_redacted += c

    # 2. Sanitized config.yaml
    cfg_data: Any = {}
    cfg_path = Path(__file__).resolve().parents[1] / "config.yaml"
    if cfg_path.is_file():
        try:
            cfg_data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        except Exception:
            cfg_data = {}
    elif cfg is not None and hasattr(cfg, "model_dump"):
        cfg_data = cfg.model_dump(mode="json")
    cfg_json, c = redactor.sanitize_json_payload("config_sanitized.json", cfg_data)
    files["config_sanitized.json"] = cfg_json
    total_redacted += c

    # 3. Allowlisted logs: actions.log & audit.log
    explicit_actions = runtime.get("actions_log_path") if hasattr(runtime, "get") else getattr(runtime, "actions_log_path", None)
    explicit_audit = runtime.get("audit_log_path") if hasattr(runtime, "get") else getattr(runtime, "audit_log_path", None)
    action_log_path = (
        Path(explicit_actions)
        if explicit_actions
        else (
            Path(cfg.security.get_resolved_action_log())
            if cfg is not None and hasattr(cfg, "security")
            else Path(__file__).resolve().parents[1] / "data" / "actions.log"
        )
    )
    audit_log_path = (
        Path(explicit_audit)
        if explicit_audit
        else (
            Path(cfg.security.get_resolved_audit_log())
            if cfg is not None and hasattr(cfg, "security")
            else Path(__file__).resolve().parents[1] / "data" / "audit.log"
        )
    )

    raw_actions = _read_tail_file(action_log_path)
    sliced_actions = slice_log_text(raw_actions, tail_lines=1000, error_window_hours=72)
    clean_actions, c = redactor.sanitize_file_text("actions_log.txt", sliced_actions)
    files["actions_log.txt"] = clean_actions
    total_redacted += c

    raw_audit = _read_tail_file(audit_log_path)
    sliced_audit = slice_log_text(raw_audit, tail_lines=1000, error_window_hours=72)
    clean_audit, c = redactor.sanitize_file_text("audit_log.txt", sliced_audit)
    files["audit_log.txt"] = clean_audit
    total_redacted += c

    # 4. Recent Trace metadata (5-10 turns, metadata only - zero conversation prose!)
    if include_last_turn_meta and trace_store is not None and hasattr(trace_store, "list_traces"):
        try:
            recent = await trace_store.list_traces(limit=8)
            safe_traces = []
            for t in (recent or []):
                cleaned_t = _scrub_spicy_and_browser(
                    {
                        "trace_id": t.get("trace_id"),
                        "kind": t.get("kind"),
                        "channel": t.get("channel"),
                        "status": t.get("status"),
                        "started_at": t.get("started_at"),
                        "duration_ms": t.get("duration_ms"),
                        "provider": t.get("provider"),
                        "model": t.get("model"),
                        "total_tokens": t.get("total_tokens"),
                        "tools_used": t.get("tools_used"),
                        "span_count": t.get("span_count"),
                    }
                )
                if cleaned_t is not None:
                    safe_traces.append(cleaned_t)
            tr_json, c = redactor.sanitize_json_payload("recent_traces.json", safe_traces)
            files["recent_traces.json"] = tr_json
            total_redacted += c
        except Exception:
            pass

    # 5. Summary Markdown
    clean_desc, c_desc = redactor.sanitize_file_text("summary.md", user_description or "")
    total_redacted += c_desc
    summary_md = build_summary_markdown(
        doctor,
        category=chosen_cat,
        user_description=clean_desc,
        redacted_count=total_redacted,
        file_names=sorted(list(files.keys()) + ["summary.md"]),
    )
    summary_md, c_sum = redactor.sanitize_file_text("summary.md", summary_md)
    total_redacted += c_sum
    files["summary.md"] = summary_md

    # Pack into RAM io.BytesIO zip, enforcing strict <= max_bundle_bytes
    def _pack(file_map: Dict[str, str]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for fname in sorted(file_map.keys()):
                zf.writestr(fname, file_map[fname].encode("utf-8"))
        return buf.getvalue()

    zip_bytes = _pack(files)
    if len(zip_bytes) > max_bundle_bytes:
        # Progressively trim largest log files if ever above 5 MB
        for key in ("actions_log.txt", "audit_log.txt"):
            if key in files and len(files[key]) > 80_000:
                files[key] = files[key][-80_000:]
        zip_bytes = _pack(files)

    github_repo = "Ropfire/MAS-0.12.18-RU"
    if cfg is not None and hasattr(cfg, "diagnostics"):
        github_repo = getattr(cfg.diagnostics, "github_repo", github_repo) or github_repo

    sig = doctor.get("latest_error_signature") or ""
    issue_title = f"[{chosen_cat}] {sig}" if sig else f"[{chosen_cat}] Bug report"
    gh_url = build_github_issue_url(
        github_repo,
        category=chosen_cat,
        title=issue_title,
        summary_md=summary_md,
    )

    return {
        "doctor": doctor,
        "category": chosen_cat,
        "redacted_count": total_redacted,
        "size_bytes": len(zip_bytes),
        "zip_bytes": zip_bytes,
        "summary_md": summary_md,
        "github_issue_url": gh_url,
        "files": {k: v for k, v in files.items()},
    }
