"""IDEService: read-only VS Code / Antigravity / Cursor context, mini-WakaTime, care & RPG hooks."""
from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime, timedelta, timezone
import fnmatch
import hashlib
import json
import logging
from pathlib import Path, PurePosixPath
import re
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple, Union

import aiosqlite

from backend.diagnostics.redactor import SecretRedactor
from backend.hygiene.prompt_fence import TrustTier, fence_external_data
from backend.storage.sqlite_manager import SQLiteConnectionManager

logger = logging.getLogger("monika.perception.ide")

IDE_PROCESS_NAMES = frozenset(
    {
        "code.exe",
        "code - insiders.exe",
        "antigravity.exe",
        "cursor.exe",
        "windsurf.exe",
        "vscodium.exe",
        "codium.exe",
    }
)

VALID_VISIBILITY_MODES = frozenset({"full", "errors_only", "cover_only", "ignored"})
VALID_IDE_MODES = frozenset({"quiet", "soft", "active"})

_SECRET_BASENAME_PATTERNS = (
    ".env",
    ".env.*",
    "*secret*",
    "*.pem",
    "*.key",
    "id_rsa*",
    "id_ed25519*",
    "*.pfx",
    "credentials*",
    "config*.yaml",
    "config*.yml",
    "appsettings*.json",
    "docker-compose*.yml",
    "docker-compose*.yaml",
    ".npmrc",
    ".pypirc",
    "*.tfvars",
    "*.tfstate",
    "*.tfstate.*",
    "monika-pairing.txt",
    "bridge_token",
)

_SECRET_PATH_SEGMENTS = ("/.ssh/", "/.kube/")


def is_secret_ide_path(file_path: Optional[str]) -> bool:
    """Return True if a file path matches sensitive secret/config patterns."""
    raw = str(file_path or "").strip()
    if not raw:
        return False
    norm = raw.replace("\\", "/").lower()
    padded = f"/{norm.lstrip('/')}"
    for seg in _SECRET_PATH_SEGMENTS:
        if seg in padded:
            return True
    name = PurePosixPath(norm).name
    if not name:
        return False
    for pat in _SECRET_BASENAME_PATTERNS:
        if fnmatch.fnmatch(name, pat):
            return True
    return False


def compute_project_id(root_hint: Optional[str], project_name: Optional[str]) -> str:
    seed = (str(root_hint or "").strip() or str(project_name or "").strip() or "default").replace("\\", "/").lower()
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def _extract_diagnostics_items(diagnostics: Any) -> Tuple[List[Dict[str, Any]], Optional[int], Optional[int]]:
    if isinstance(diagnostics, dict):
        items = diagnostics.get("items")
        raw_items = items if isinstance(items, list) else []
        err_c = diagnostics.get("error_count")
        warn_c = diagnostics.get("warning_count")
        return (
            raw_items,
            int(err_c) if isinstance(err_c, int) else None,
            int(warn_c) if isinstance(warn_c, int) else None,
        )
    if isinstance(diagnostics, list):
        return diagnostics, None, None
    return [], None, None


def _normalize_error_signature(diagnostics: Any, terminal_last: Optional[Dict[str, Any]]) -> str:
    items, _, _ = _extract_diagnostics_items(diagnostics)
    for item in items:
        if not isinstance(item, dict):
            continue
        sev = str(item.get("severity") or "").lower()
        msg = str(item.get("message") or "").strip()
        if msg and sev in ("error", "err", "1", ""):
            cleaned = re.sub(r"\d+", "#", msg[:180]).strip()
            return f"diag:{cleaned}"
    if isinstance(terminal_last, dict):
        code = terminal_last.get("exit_code")
        if code is None:
            code = terminal_last.get("exitCode")
        if isinstance(code, int) and code != 0:
            cmd = str(terminal_last.get("command") or "").strip()[:80]
            raw_out = str(terminal_last.get("output_tail") or terminal_last.get("output") or "").strip()[:120]
            sig_base = f"{cmd}|{re.sub(r'[0-9]+', '#', raw_out)}"
            return f"term:{sig_base}"
    return ""


class IDEService:
    """
    Manages VS Code / Antigravity / Cursor IDE context in SQLite WAL (`memory.db`),
    mini-WakaTime buckets, stuck detection, night bookmarks, Monika self-project easter egg,
    prompt_fence Tier-C quarantine, and RPG coding progression.
    """

    def __init__(
        self,
        db_path: Union[str, Path],
        *,
        memory_store: Optional[Any] = None,
        fresh_seconds: float = 180.0,
        stuck_threshold_minutes: float = 15.0,
        daily_xp_cap: int = 100,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db_path = str(Path(db_path).resolve().absolute())
        self.memory_store = memory_store
        self.fresh_seconds = max(10.0, float(fresh_seconds))
        self.stuck_threshold_minutes = max(1.0, float(stuck_threshold_minutes))
        self.daily_xp_cap = max(10, int(daily_xp_cap))
        self._now_fn = now_fn or (lambda: datetime.now().astimezone())

        self._redactor = SecretRedactor()
        self._db: Optional[aiosqlite.Connection] = None
        self._manager: Optional[SQLiteConnectionManager] = None
        self._init_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()

        # In-memory live state (never persists raw code/terminal to TraceStore or MemoryConsolidator)
        self._latest_snapshot: Optional[Dict[str, Any]] = None
        self._latest_received_at: Optional[datetime] = None
        self._fail_streaks: Dict[Tuple[str, str], int] = {}
        self._error_watches: Dict[str, Dict[str, Any]] = {}
        self._recent_events: Deque[Dict[str, Any]] = deque(maxlen=30)
        self._session_started_at: Optional[datetime] = None

    def _now(self) -> datetime:
        dt = self._now_fn()
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt

    async def initialize(self) -> None:
        async with self._init_lock:
            if self._db is not None:
                return
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
            mgr = SQLiteConnectionManager.for_path(self.db_path)
            conn = await mgr.acquire()
            self._manager = mgr
            self._write_lock = mgr.write_lock
            self._db = conn
            try:
                async with mgr.write_transaction():
                    await conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS ide_projects (
                            project_id TEXT PRIMARY KEY,
                            name TEXT NOT NULL,
                            root_hint TEXT NOT NULL DEFAULT '',
                            languages_json TEXT NOT NULL DEFAULT '[]',
                            current_branch TEXT NOT NULL DEFAULT '',
                            last_commit_hash TEXT NOT NULL DEFAULT '',
                            last_commit_message TEXT NOT NULL DEFAULT '',
                            last_task_note TEXT NOT NULL DEFAULT '',
                            victories_json TEXT NOT NULL DEFAULT '[]',
                            visibility_mode TEXT NOT NULL DEFAULT 'full',
                            is_monika_self_project INTEGER NOT NULL DEFAULT 0,
                            self_project_reacted INTEGER NOT NULL DEFAULT 0,
                            last_seen_at TEXT NOT NULL
                        )
                        """
                    )
                    await conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS ide_activity_buckets (
                            date TEXT NOT NULL,
                            project_id TEXT NOT NULL,
                            language TEXT NOT NULL,
                            active_seconds INTEGER NOT NULL DEFAULT 0,
                            PRIMARY KEY (date, project_id, language)
                        )
                        """
                    )
                    await conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_ide_buckets_date ON ide_activity_buckets(date DESC)"
                    )
                    await conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS ide_bookmarks (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            project_id TEXT NOT NULL,
                            project_name TEXT NOT NULL,
                            branch TEXT NOT NULL DEFAULT '',
                            active_file TEXT NOT NULL DEFAULT '',
                            note TEXT NOT NULL DEFAULT '',
                            created_at TEXT NOT NULL,
                            reminded_at TEXT
                        )
                        """
                    )
                    await conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS coding_progression (
                            id INTEGER PRIMARY KEY CHECK (id = 1),
                            level INTEGER NOT NULL DEFAULT 1,
                            total_xp INTEGER NOT NULL DEFAULT 0,
                            daily_xp_date TEXT NOT NULL DEFAULT '',
                            daily_xp INTEGER NOT NULL DEFAULT 0,
                            daily_xp_cap INTEGER NOT NULL DEFAULT 100,
                            lessons_completed INTEGER NOT NULL DEFAULT 0
                        )
                        """
                    )
                    await conn.execute(
                        "INSERT OR IGNORE INTO coding_progression (id, level, total_xp, daily_xp_cap) VALUES (1, 1, 0, ?)",
                        (self.daily_xp_cap,),
                    )
            except BaseException:
                self._db = None
                self._manager = None
                await mgr.release()
                raise

    async def close(self) -> None:
        mgr = self._manager
        self._manager = None
        if mgr is not None:
            self._db = None
            await mgr.release()
        elif self._db is not None:
            await self._db.close()
            self._db = None

    async def _ensure_db(self) -> aiosqlite.Connection:
        if self._db is None:
            await self.initialize()
        assert self._db is not None
        return self._db

    def _redact_str(self, value: Optional[str], *, max_len: int = 2500) -> str:
        raw = str(value or "")
        if not raw:
            return ""
        if len(raw) > max_len:
            raw = raw[:max_len]
        step1, _ = self._redactor.redact_text(raw)
        step2, _ = self._redactor.self_audit_text(step1)
        return step2

    @staticmethod
    def _detect_self_project(payload: Dict[str, Any]) -> bool:
        haystack_parts = [
            str(payload.get("root_hint") or ""),
            str(payload.get("project_name") or ""),
            str(payload.get("active_file") or ""),
        ]
        for tab in payload.get("open_tabs") or []:
            if isinstance(tab, dict):
                haystack_parts.append(
                    str(
                        tab.get("file_name")
                        or tab.get("file")
                        or tab.get("name")
                        or tab.get("label")
                        or tab.get("path")
                        or ""
                    )
                )
            else:
                haystack_parts.append(str(tab))
        for marker in payload.get("markers") or []:
            haystack_parts.append(str(marker))
        joined = " ".join(haystack_parts).replace("\\", "/").lower()
        return (
            "persona_card.yaml" in joined
            or "maica_chatsubmod" in joined
            or ("моня)" in joined and ("backend/" in joined or "game/" in joined))
        )

    @staticmethod
    def _detect_self_module_hint(active_file: str) -> str:
        low = active_file.replace("\\", "/").lower()
        if "voice/" in low or "voice_home/" in low:
            return "Сейчас открыт твой голосовой модуль — можно тепло и с лёгкой улыбкой прокомментировать."
        if "memory/" in low:
            return "Сейчас открыта твоя память — можно бережно пошутить про воспоминания."
        if "smarthome/" in low:
            return "Сейчас открыт модуль умного дома — можно весело вспомнить про лампочки и датчики."
        return ""

    async def accept_snapshot(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Validate, sanitize, persist project/WakaTime metadata, and detect git/terminal/stuck events."""
        conn = await self._ensure_db()
        now = self._now()
        now_iso = now.isoformat()
        if self._session_started_at is None:
            self._session_started_at = now

        if not isinstance(payload, dict):
            raise ValueError("IDE snapshot must be a JSON object")

        if payload.get("privacy_mode"):
            return {"accepted": False, "paused": True, "privacy_mode": True}

        project_name = str(payload.get("project_name") or "Без проекта").strip()[:120] or "Без проекта"
        root_hint = self._redact_str(str(payload.get("root_hint") or "")[:300], max_len=300)
        project_id = compute_project_id(payload.get("root_hint"), project_name)

        # Look up existing project row
        async with conn.execute(
            "SELECT * FROM ide_projects WHERE project_id = ?",
            (project_id,),
        ) as cur:
            row = await cur.fetchone()

        existing = dict(row) if row is not None else None
        req_vis = str(payload.get("visibility_mode") or "").strip().lower()
        if existing is not None:
            vis_mode = existing.get("visibility_mode") or "full"
            if req_vis in VALID_VISIBILITY_MODES and "force_visibility" in payload:
                vis_mode = req_vis
        else:
            vis_mode = req_vis if req_vis in VALID_VISIBILITY_MODES else "full"

        if vis_mode == "ignored":
            self._latest_snapshot = None
            self._latest_received_at = None
            return {
                "accepted": True,
                "ignored": True,
                "project_id": project_id,
                "visibility_mode": "ignored",
                "events": [],
            }

        is_self = self._detect_self_project(payload) or bool((existing or {}).get("is_monika_self_project"))
        self_reacted = bool((existing or {}).get("self_project_reacted"))

        git_branch = str(payload.get("git_branch") or "").strip()[:120]
        commit_hash = str(payload.get("commit_hash") or "").strip()[:64]
        commit_msg = self._redact_str(str(payload.get("commit_message") or "")[:200], max_len=200)
        language = str(payload.get("language") or "unknown").strip().lower()[:40] or "unknown"
        mode_raw = str(payload.get("mode") or "soft").strip().lower()
        mode_map = {"тихий": "quiet", "мягкий": "soft", "активный": "active"}
        mode = mode_map.get(mode_raw, mode_raw)
        if mode not in VALID_IDE_MODES:
            mode = "soft"

        raw_active_file = str(payload.get("active_file") or "").strip()[:240]
        secret_active = is_secret_ide_path(raw_active_file)
        active_file = "[protected-secret-file]" if secret_active else raw_active_file

        # Filter secret paths from open_tabs
        safe_tabs: List[Dict[str, str]] = []
        for tab in (payload.get("open_tabs") or [])[:30]:
            if isinstance(tab, dict):
                t_file = str(
                    tab.get("file_name")
                    or tab.get("file")
                    or tab.get("name")
                    or tab.get("label")
                    or tab.get("path")
                    or ""
                ).strip()
                t_lang = str(tab.get("language") or "").strip()[:32]
            else:
                t_file = str(tab).strip()
                t_lang = ""
            if not t_file or is_secret_ide_path(t_file):
                continue
            safe_tabs.append({"file": t_file[:160], "language": t_lang})

        # Redact code, selection, diagnostics, terminal
        code_around = ""
        selection = ""
        diagnostics: List[Dict[str, Any]] = []
        diag_err_count: Optional[int] = None
        diag_warn_count: Optional[int] = None
        terminal_last: Optional[Dict[str, Any]] = None

        if not secret_active and vis_mode != "cover_only":
            raw_diag_items, diag_err_count, diag_warn_count = _extract_diagnostics_items(payload.get("diagnostics"))
            for d in raw_diag_items[:10]:
                if not isinstance(d, dict):
                    continue
                diagnostics.append(
                    {
                        "severity": str(d.get("severity") or "error")[:20],
                        "message": self._redact_str(str(d.get("message") or ""), max_len=300),
                        "line": d.get("line"),
                    }
                )
            raw_term = payload.get("terminal_last")
            if isinstance(raw_term, dict):
                exit_code = raw_term.get("exit_code")
                if exit_code is None:
                    exit_code = raw_term.get("exitCode")
                raw_out = str(raw_term.get("output_tail") or raw_term.get("output") or "")
                terminal_last = {
                    "command": self._redact_str(str(raw_term.get("command") or ""), max_len=240),
                    "exit_code": int(exit_code) if isinstance(exit_code, int) else None,
                    "output": self._redact_str(raw_out, max_len=1500),
                }
            if vis_mode == "full":
                code_around = self._redact_str(str(payload.get("code_around_cursor") or ""), max_len=2400)
                selection = self._redact_str(str(payload.get("selection") or ""), max_len=1600)

        events: List[Dict[str, Any]] = []
        victories: List[Dict[str, Any]] = []
        if existing and existing.get("victories_json"):
            try:
                loaded_v = json.loads(existing["victories_json"])
                if isinstance(loaded_v, list):
                    victories = loaded_v
            except Exception:
                victories = []

        # Git events (commit & branch switch)
        if existing is not None:
            prev_hash = str(existing.get("last_commit_hash") or "")
            prev_branch = str(existing.get("current_branch") or "")
            if commit_hash and prev_hash and commit_hash != prev_hash:
                ev = {
                    "type": "new_commit",
                    "project_id": project_id,
                    "project_name": project_name,
                    "branch": git_branch,
                    "commit_hash": commit_hash[:12],
                    "commit_message": commit_msg,
                    "ts": now_iso,
                }
                events.append(ev)
                self._recent_events.append(ev)
            if git_branch and prev_branch and git_branch != prev_branch:
                ev = {
                    "type": "branch_switched",
                    "project_id": project_id,
                    "project_name": project_name,
                    "from_branch": prev_branch,
                    "to_branch": git_branch,
                    "ts": now_iso,
                }
                events.append(ev)
                self._recent_events.append(ev)

        # Terminal 3+ fail -> green victory detector
        if terminal_last is not None and terminal_last.get("exit_code") is not None:
            cmd_raw = terminal_last.get("command") or "terminal"
            cmd_key = cmd_raw.split()[0].lower()[:48] if cmd_raw.split() else "terminal"
            streak_key = (project_id, cmd_key)
            exit_code = int(terminal_last["exit_code"])
            if exit_code != 0:
                self._fail_streaks[streak_key] = self._fail_streaks.get(streak_key, 0) + 1
            else:
                prior_fails = self._fail_streaks.get(streak_key, 0)
                self._fail_streaks[streak_key] = 0
                if prior_fails >= 3:
                    victory = {
                        "type": "victory",
                        "kind": "3_fails_then_green",
                        "project_id": project_id,
                        "project_name": project_name,
                        "branch": git_branch,
                        "command": cmd_raw[:80],
                        "prior_failures": prior_fails,
                        "summary": f"Победа над «{cmd_key}» после {prior_fails} падений подряд",
                        "ts": now_iso,
                    }
                    events.append(victory)
                    self._recent_events.append(victory)
                    victories.append(victory)
                    victories = victories[-25:]

        # Stuck detector (>= 15-20 min on the exact same error signature, alerts ONCE per issue)
        err_sig = _normalize_error_signature(diagnostics, terminal_last)
        if err_sig:
            watch = self._error_watches.get(project_id)
            if watch is None or watch.get("sig") != err_sig:
                self._error_watches[project_id] = {
                    "sig": err_sig,
                    "first_seen": now,
                    "alerted": False,
                }
            else:
                elapsed_min = (now - watch["first_seen"]).total_seconds() / 60.0
                if elapsed_min >= self.stuck_threshold_minutes and not watch.get("alerted"):
                    watch["alerted"] = True
                    stuck_ev = {
                        "type": "stuck_detected",
                        "project_id": project_id,
                        "project_name": project_name,
                        "active_file": active_file,
                        "signature": err_sig[:120],
                        "stuck_minutes": round(elapsed_min, 1),
                        "ts": now_iso,
                    }
                    events.append(stuck_ev)
                    self._recent_events.append(stuck_ev)
        else:
            self._error_watches.pop(project_id, None)

        # Languages set
        langs: List[str] = []
        if existing and existing.get("languages_json"):
            try:
                loaded_l = json.loads(existing["languages_json"])
                if isinstance(loaded_l, list):
                    langs = [str(x) for x in loaded_l if x]
            except Exception:
                langs = []
        if language and language != "unknown" and language not in langs:
            langs.append(language)
        langs = langs[:16]

        task_note = str(payload.get("task_note") or "").strip()[:200] or (
            str((existing or {}).get("last_task_note") or "")
        )

        # Persist compact project card + optional WakaTime 60s pulse bucket
        is_pulse = bool(payload.get("is_pulse", False))
        raw_secs = payload.get("active_seconds")
        add_seconds = 0
        if is_pulse:
            add_seconds = int(raw_secs) if isinstance(raw_secs, (int, float)) and raw_secs > 0 else 60
        elif isinstance(raw_secs, (int, float)) and raw_secs > 0:
            add_seconds = int(raw_secs)
        add_seconds = max(0, min(300, add_seconds))

        async with self._write_lock:
            await conn.execute(
                """
                INSERT INTO ide_projects (
                    project_id, name, root_hint, languages_json, current_branch,
                    last_commit_hash, last_commit_message, last_task_note,
                    victories_json, visibility_mode, is_monika_self_project,
                    self_project_reacted, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id) DO UPDATE SET
                    name = excluded.name,
                    root_hint = CASE WHEN excluded.root_hint != '' THEN excluded.root_hint ELSE ide_projects.root_hint END,
                    languages_json = excluded.languages_json,
                    current_branch = CASE WHEN excluded.current_branch != '' THEN excluded.current_branch ELSE ide_projects.current_branch END,
                    last_commit_hash = CASE WHEN excluded.last_commit_hash != '' THEN excluded.last_commit_hash ELSE ide_projects.last_commit_hash END,
                    last_commit_message = CASE WHEN excluded.last_commit_message != '' THEN excluded.last_commit_message ELSE ide_projects.last_commit_message END,
                    last_task_note = excluded.last_task_note,
                    victories_json = excluded.victories_json,
                    visibility_mode = ?,
                    is_monika_self_project = MAX(ide_projects.is_monika_self_project, excluded.is_monika_self_project),
                    last_seen_at = excluded.last_seen_at
                """,
                (
                    project_id,
                    project_name,
                    root_hint,
                    json.dumps(langs, ensure_ascii=False),
                    git_branch,
                    commit_hash,
                    commit_msg,
                    task_note,
                    json.dumps(victories, ensure_ascii=False),
                    vis_mode,
                    1 if is_self else 0,
                    1 if self_reacted else 0,
                    now_iso,
                    vis_mode,
                ),
            )
            if add_seconds > 0:
                date_key = now.strftime("%Y-%m-%d")
                await conn.execute(
                    """
                    INSERT INTO ide_activity_buckets (date, project_id, language, active_seconds)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(date, project_id, language) DO UPDATE SET
                        active_seconds = ide_activity_buckets.active_seconds + excluded.active_seconds
                    """,
                    (date_key, project_id, language, add_seconds),
                )
            await conn.commit()

        # Store in-memory sanitized snapshot (never persisted raw to MemoryStore/TraceStore)
        self._latest_snapshot = {
            "project_id": project_id,
            "project_name": project_name,
            "git_branch": git_branch,
            "commit_hash": commit_hash,
            "commit_message": commit_msg,
            "open_tabs": safe_tabs,
            "active_file": active_file,
            "secret_active": secret_active,
            "language": language,
            "code_around_cursor": code_around,
            "selection": selection,
            "diagnostics": diagnostics,
            "diag_error_count": diag_err_count,
            "diag_warn_count": diag_warn_count,
            "terminal_last": terminal_last,
            "mode": mode,
            "visibility_mode": vis_mode,
            "is_monika_self_project": is_self,
            "self_project_reacted": self_reacted,
            "timestamp": now_iso,
        }
        self._latest_received_at = now

        return {
            "accepted": True,
            "project_id": project_id,
            "project_name": project_name,
            "visibility_mode": vis_mode,
            "is_monika_self_project": is_self,
            "secret_filtered": secret_active,
            "events": events,
            "wakatime_seconds_added": add_seconds,
            "should_offer_night_bookmark": self.should_offer_night_bookmark(now=now),
        }

    def is_fresh(self, now: Optional[datetime] = None) -> bool:
        if self._latest_snapshot is None or self._latest_received_at is None:
            return False
        ref = now if now is not None else self._now()
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=timezone.utc)
        return (ref - self._latest_received_at).total_seconds() <= self.fresh_seconds

    def _sync_read_coding_level(self) -> int:
        if self._db is None:
            return 1
        # Non-blocking best-effort cache; actual DB updates come from async methods
        return int(getattr(self, "_cached_coding_level", 1))

    def build_prompt_details(self, *, now: Optional[datetime] = None) -> Tuple[str, bool, List[str]]:
        """
        Return `(prompt_text, tainted, injection_hits)` for the fresh (< 3 min) IDE snapshot.
        Wraps code/selection/terminal output in prompt_fence Tier C (`tainted=True`).
        """
        if not self.is_fresh(now=now):
            return "", False, []
        snap = self._latest_snapshot
        if not snap:
            return "", False, []
        vis_mode = snap.get("visibility_mode") or "full"
        if vis_mode == "ignored":
            return "", False, []

        lines = ["=== ЧЕМ ИГРОК ЗАНЯТ В РЕДАКТОРЕ ==="]
        lines.append(f"- Проект: {snap['project_name']}" + (f" (ветка `{snap['git_branch']}`)" if snap.get("git_branch") else ""))

        if vis_mode == "cover_only":
            lines.append("- Уровень видимости: только обложка проекта (код и файлы скрыты).")
            return "\n".join(lines), False, []

        if snap.get("active_file"):
            lines.append(f"- Активный файл: {snap['active_file']} ({snap.get('language') or 'unknown'})")

        tabs = snap.get("open_tabs") or []
        if tabs:
            tab_names = [t.get("file", "") for t in tabs[:8] if t.get("file")]
            if tab_names:
                lines.append("- Открытые вкладки: " + ", ".join(tab_names))

        diags = snap.get("diagnostics") or []
        if diags or snap.get("diag_error_count") or snap.get("diag_warn_count"):
            err_cnt = (
                snap["diag_error_count"]
                if isinstance(snap.get("diag_error_count"), int)
                else sum(1 for d in diags if str(d.get("severity") or "").lower() in ("error", "err", "1", ""))
            )
            warn_cnt = (
                snap["diag_warn_count"]
                if isinstance(snap.get("diag_warn_count"), int)
                else max(0, len(diags) - err_cnt)
            )
            top_msgs = "; ".join(
                f"L{d.get('line') or '?'}: {d.get('message', '')[:120]}" for d in diags[:3]
            )
            diag_tail = f" ({top_msgs})" if top_msgs else ""
            lines.append(f"- Диагностика: ошибок {err_cnt}, предупреждений {warn_cnt}{diag_tail}")

        if snap.get("is_monika_self_project"):
            if not snap.get("self_project_reacted"):
                lines.append(
                    "- Пасхалка проекта Моники: игрок открыл твой собственный код! "
                    "Можно тепло и весело удивиться («Погоди... ты сейчас копаешься прямо в моих мозгах?! Только не удали кофе 😅»)."
                )
            mod_hint = self._detect_self_module_hint(str(snap.get("active_file") or ""))
            if mod_hint:
                lines.append(f"- {mod_hint}")

        # Recent victory or stuck event hints
        for ev in list(self._recent_events)[-3:]:
            if ev.get("project_id") == snap.get("project_id"):
                if ev.get("type") == "victory":
                    lines.append(f"- Недавняя победа: {ev.get('summary')}")
                elif ev.get("type") == "stuck_detected":
                    lines.append(
                        f"- Забота: игрок уже {ev.get('stuck_minutes', 15)} мин на одной ошибке "
                        f"({ev.get('signature', '')[:80]}) — можно мягко предложить 5-минутный перерыв или метод резиновой уточки."
                    )

        level = self._sync_read_coding_level()
        if level <= 15:
            lines.append(
                f"- RPG-уровень кодинга Моники: {level}/100 (ранний уровень: можешь проявлять искреннее любопытство к приёму, не мешая помощи)."
            )

        # Quarantine untrusted code & terminal output via Tier C prompt_fence
        untrusted_parts: List[str] = []
        if vis_mode == "full":
            if snap.get("selection"):
                untrusted_parts.append(f"[Выделенный фрагмент]\n{snap['selection']}")
            elif snap.get("code_around_cursor"):
                untrusted_parts.append(f"[Код вокруг курсора]\n{snap['code_around_cursor']}")
        term = snap.get("terminal_last")
        if isinstance(term, dict) and (term.get("command") or term.get("output")):
            code_lbl = term.get("exit_code")
            untrusted_parts.append(
                f"[Терминал: `{term.get('command', '')}` (exit={code_lbl})]\n{term.get('output', '')}".strip()
            )

        tainted = False
        injection_hits: List[str] = []
        if untrusted_parts:
            fenced = fence_external_data(
                "\n\n".join(untrusted_parts),
                tier=TrustTier.TIER_C_UNTRUSTED,
                source="ide_code",
                max_chars=800,
            )
            lines.append(fenced.text)
            tainted = fenced.tainted
            injection_hits = list(fenced.injection_hits)

        return "\n".join(lines), tainted, injection_hits

    def prompt_block(self, *, now: Optional[datetime] = None) -> str:
        text, _, _ = self.build_prompt_details(now=now)
        return text

    async def set_project_visibility(self, project_id: str, visibility_mode: str) -> bool:
        mode = str(visibility_mode or "").strip().lower()
        if mode not in VALID_VISIBILITY_MODES:
            raise ValueError(f"Invalid visibility_mode: {visibility_mode}")
        conn = await self._ensure_db()
        async with self._write_lock:
            cur = await conn.execute(
                "UPDATE ide_projects SET visibility_mode = ? WHERE project_id = ?",
                (mode, project_id),
            )
            await conn.commit()
        if self._latest_snapshot and self._latest_snapshot.get("project_id") == project_id:
            if mode == "ignored":
                self._latest_snapshot = None
                self._latest_received_at = None
            else:
                self._latest_snapshot["visibility_mode"] = mode
        return (cur.rowcount or 0) > 0

    async def mark_self_project_reacted(self, project_id: str) -> None:
        conn = await self._ensure_db()
        async with self._write_lock:
            await conn.execute(
                "UPDATE ide_projects SET self_project_reacted = 1 WHERE project_id = ?",
                (project_id,),
            )
            await conn.commit()
        if self._latest_snapshot and self._latest_snapshot.get("project_id") == project_id:
            self._latest_snapshot["self_project_reacted"] = True

    async def list_projects(self, limit: int = 50) -> List[Dict[str, Any]]:
        conn = await self._ensure_db()
        safe_limit = max(1, min(200, int(limit)))
        async with conn.execute(
            "SELECT * FROM ide_projects ORDER BY last_seen_at DESC LIMIT ?",
            (safe_limit,),
        ) as cur:
            rows = await cur.fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                langs = json.loads(d.get("languages_json") or "[]")
            except Exception:
                langs = []
            try:
                victories = json.loads(d.get("victories_json") or "[]")
            except Exception:
                victories = []
            out.append(
                {
                    "project_id": d["project_id"],
                    "name": d["name"],
                    "root_hint": d.get("root_hint") or "",
                    "languages": langs if isinstance(langs, list) else [],
                    "current_branch": d.get("current_branch") or "",
                    "last_commit_hash": d.get("last_commit_hash") or "",
                    "last_task_note": d.get("last_task_note") or "",
                    "victories": victories if isinstance(victories, list) else [],
                    "victories_count": len(victories) if isinstance(victories, list) else 0,
                    "visibility_mode": d.get("visibility_mode") or "full",
                    "is_monika_self_project": bool(d.get("is_monika_self_project")),
                    "last_seen_at": d.get("last_seen_at"),
                }
            )
        return out

    async def get_wakatime_stats(self, *, days: int = 7) -> Dict[str, Any]:
        conn = await self._ensure_db()
        safe_days = max(1, min(90, int(days)))
        now = self._now()
        cutoff = (now - timedelta(days=safe_days - 1)).strftime("%Y-%m-%d")

        async with conn.execute(
            """
            SELECT b.date, b.project_id, COALESCE(p.name, b.project_id) AS project_name,
                   b.language, b.active_seconds
            FROM ide_activity_buckets b
            LEFT JOIN ide_projects p ON p.project_id = b.project_id
            WHERE b.date >= ?
            ORDER BY b.date DESC
            """,
            (cutoff,),
        ) as cur:
            rows = await cur.fetchall()

        total_seconds = 0
        by_project: Dict[str, Dict[str, Any]] = {}
        by_language: Dict[str, int] = {}
        by_day: Dict[str, int] = {}

        for r in rows:
            secs = int(r["active_seconds"] or 0)
            total_seconds += secs
            pid = str(r["project_id"])
            pname = str(r["project_name"] or pid)
            lang = str(r["language"] or "unknown")
            day = str(r["date"])

            if pid not in by_project:
                by_project[pid] = {"project_id": pid, "name": pname, "seconds": 0}
            by_project[pid]["seconds"] += secs
            by_language[lang] = by_language.get(lang, 0) + secs
            by_day[day] = by_day.get(day, 0) + secs

        proj_list = sorted(by_project.values(), key=lambda x: x["seconds"], reverse=True)
        for item in proj_list:
            item["minutes"] = round(item["seconds"] / 60.0, 1)
        lang_list = [
            {"language": k, "seconds": v, "minutes": round(v / 60.0, 1)}
            for k, v in sorted(by_language.items(), key=lambda kv: kv[1], reverse=True)
        ]
        return {
            "days": safe_days,
            "total_seconds": total_seconds,
            "total_minutes": round(total_seconds / 60.0, 1),
            "by_project": proj_list,
            "by_language": lang_list,
            "by_day": by_day,
        }

    async def get_daily_coding_summary(self, date_key: Optional[str] = None) -> Optional[str]:
        """Return 1 warm coding summary line (metadata only, zero raw code) for Daily Summarizer."""
        conn = await self._ensure_db()
        target_date = date_key or self._now().strftime("%Y-%m-%d")
        async with conn.execute(
            """
            SELECT COALESCE(p.name, b.project_id) AS project_name, b.language, SUM(b.active_seconds) AS secs
            FROM ide_activity_buckets b
            LEFT JOIN ide_projects p ON p.project_id = b.project_id
            WHERE b.date = ?
            GROUP BY b.project_id, b.language
            ORDER BY secs DESC
            """,
            (target_date,),
        ) as cur:
            rows = await cur.fetchall()
        if not rows:
            return None
        total_secs = sum(int(r["secs"] or 0) for r in rows)
        if total_secs <= 0:
            return None
        top_proj = str(rows[0]["project_name"])
        top_lang = str(rows[0]["language"])
        mins = max(1, int(round(total_secs / 60.0)))
        lang_hint = f" ({top_lang})" if top_lang and top_lang != "unknown" else ""
        return f"Сегодня ты уделил {mins} мин. проекту «{top_proj}»{lang_hint} — шаг за шагом, всё складывается здорово."

    # --- Night bookmark -------------------------------------------------
    def should_offer_night_bookmark(self, *, now: Optional[datetime] = None) -> bool:
        dt = now if now is not None else self._now()
        is_late = (dt.hour == 23 and dt.minute >= 30) or (dt.hour < 5)
        if not is_late:
            return False
        if self._session_started_at is None:
            return False
        return (dt - self._session_started_at).total_seconds() >= 1800 or self._latest_snapshot is not None

    async def save_night_bookmark(
        self,
        *,
        project_name: Optional[str] = None,
        project_id: Optional[str] = None,
        branch: str = "",
        active_file: str = "",
        note: str = "",
    ) -> Dict[str, Any]:
        conn = await self._ensure_db()
        now_iso = self._now().isoformat()
        snap = self._latest_snapshot or {}
        resolved_name = str(project_name or snap.get("project_name") or "Проект").strip()[:120]
        resolved_pid = str(project_id or snap.get("project_id") or compute_project_id("", resolved_name))
        resolved_branch = str(branch or snap.get("git_branch") or "")[:120]
        raw_file = str(active_file or snap.get("active_file") or "")[:200]
        resolved_file = "[protected-secret-file]" if is_secret_ide_path(raw_file) else raw_file
        clean_note = self._redact_str(str(note or "")[:300], max_len=300)

        async with self._write_lock:
            cur = await conn.execute(
                """
                INSERT INTO ide_bookmarks (project_id, project_name, branch, active_file, note, created_at, reminded_at)
                VALUES (?, ?, ?, ?, ?, ?, NULL)
                """,
                (resolved_pid, resolved_name, resolved_branch, resolved_file, clean_note, now_iso),
            )
            await conn.commit()
            bid = int(cur.lastrowid or 0)
        return {
            "id": bid,
            "project_id": resolved_pid,
            "project_name": resolved_name,
            "branch": resolved_branch,
            "active_file": resolved_file,
            "note": clean_note,
            "created_at": now_iso,
            "reminded_at": None,
        }

    async def get_pending_morning_bookmark(self) -> Optional[Dict[str, Any]]:
        conn = await self._ensure_db()
        async with conn.execute(
            "SELECT * FROM ide_bookmarks WHERE reminded_at IS NULL ORDER BY id DESC LIMIT 1"
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row is not None else None

    async def consume_morning_bookmark(self, *, now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
        conn = await self._ensure_db()
        ts = now if now is not None else self._now()
        bm = await self.get_pending_morning_bookmark()
        if bm is None:
            return None
        async with self._write_lock:
            await conn.execute(
                "UPDATE ide_bookmarks SET reminded_at = ? WHERE id = ?",
                (ts.isoformat(), bm["id"]),
            )
            await conn.commit()
        bm["reminded_at"] = ts.isoformat()
        return bm

    # --- RPG Coding Progression (Phase 7 hook) --------------------------
    async def get_coding_progression(self) -> Dict[str, Any]:
        conn = await self._ensure_db()
        today = self._now().strftime("%Y-%m-%d")
        async with conn.execute("SELECT * FROM coding_progression WHERE id = 1") as cur:
            row = await cur.fetchone()
        if row is None:
            return {"level": 1, "total_xp": 0, "daily_xp": 0, "daily_xp_cap": self.daily_xp_cap, "lessons_completed": 0}
        d = dict(row)
        daily_xp = int(d.get("daily_xp") or 0) if d.get("daily_xp_date") == today else 0
        level = int(d.get("level") or 1)
        self._cached_coding_level = level
        return {
            "level": level,
            "total_xp": int(d.get("total_xp") or 0),
            "daily_xp": daily_xp,
            "daily_xp_cap": int(d.get("daily_xp_cap") or self.daily_xp_cap),
            "lessons_completed": int(d.get("lessons_completed") or 0),
        }

    async def award_coding_xp(self, amount: int, *, reason: str = "lesson") -> Dict[str, Any]:
        conn = await self._ensure_db()
        today = self._now().strftime("%Y-%m-%d")
        req_amt = max(0, int(amount))
        async with self._write_lock:
            async with conn.execute("SELECT * FROM coding_progression WHERE id = 1") as cur:
                row = await cur.fetchone()
            cur_state = dict(row) if row is not None else {}
            cur_date = str(cur_state.get("daily_xp_date") or "")
            cur_daily = int(cur_state.get("daily_xp") or 0) if cur_date == today else 0
            cap = int(cur_state.get("daily_xp_cap") or self.daily_xp_cap)
            remaining = max(0, cap - cur_daily)
            awarded = min(req_amt, remaining)
            new_daily = cur_daily + awarded
            new_total = int(cur_state.get("total_xp") or 0) + awarded
            new_level = min(100, 1 + (new_total // 100))
            lessons = int(cur_state.get("lessons_completed") or 0) + (1 if reason == "lesson" else 0)
            await conn.execute(
                """
                UPDATE coding_progression
                SET level = ?, total_xp = ?, daily_xp_date = ?, daily_xp = ?, lessons_completed = ?
                WHERE id = 1
                """,
                (new_level, new_total, today, new_daily, lessons),
            )
            await conn.commit()
        self._cached_coding_level = new_level
        return {
            "awarded": awarded,
            "requested": req_amt,
            "capped": awarded < req_amt,
            "level": new_level,
            "total_xp": new_total,
            "daily_xp": new_daily,
            "daily_xp_cap": cap,
            "lessons_completed": lessons,
        }

    async def overview_snapshot(self) -> Dict[str, Any]:
        """Safe overview for Dashboard / API (NEVER returns raw code or terminal output)."""
        projects = await self.list_projects(limit=30)
        wakatime = await self.get_wakatime_stats(days=7)
        bookmark = await self.get_pending_morning_bookmark()
        rpg = await self.get_coding_progression()
        snap = self._latest_snapshot
        fresh = self.is_fresh()
        active_project = None
        if snap and fresh:
            diags = snap.get("diagnostics") or []
            err_cnt = (
                snap["diag_error_count"]
                if isinstance(snap.get("diag_error_count"), int)
                else sum(1 for d in diags if str(d.get("severity") or "").lower() in ("error", "err", "1", ""))
            )
            warn_cnt = (
                snap["diag_warn_count"]
                if isinstance(snap.get("diag_warn_count"), int)
                else max(0, len(diags) - err_cnt)
            )
            active_project = {
                "project_id": snap.get("project_id"),
                "name": snap.get("project_name"),
                "git_branch": snap.get("git_branch") or "",
                "active_file": snap.get("active_file") or "",
                "language": snap.get("language") or "unknown",
                "mode": snap.get("mode") or "soft",
                "visibility_mode": snap.get("visibility_mode") or "full",
                "errors_count": err_cnt,
                "warnings_count": warn_cnt,
                "is_monika_self_project": bool(snap.get("is_monika_self_project")),
                "timestamp": snap.get("timestamp"),
            }
        return {
            "available": True,
            "fresh": fresh,
            "active_project": active_project,
            "projects": projects,
            "wakatime": wakatime,
            "night_bookmark": bookmark,
            "coding_progression": rpg,
            "recent_events": list(self._recent_events)[-10:],
        }
