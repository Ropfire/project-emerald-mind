"""Activity Session Manager: Heartbeat+Pulsetime stitching, AFK+audible, VLM/UIA/OCR accumulation & memory export."""
from __future__ import annotations

import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.memory.models import Fact
from backend.perception import attention_policy

logger = logging.getLogger("monika.sessions")


def _is_upstream_billing_error(text: str) -> bool:
    clean = (text or "").strip()
    if not clean or len(clean) > 500:
        return False
    from backend.agent.llm_client import _FAKE_200_BILLING_RE

    return bool(_FAKE_200_BILLING_RE.search(clean))


def _norm_text(value: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\wа-яА-ЯёЁ]+", " ", (value or "").lower())).strip()


def _truncate_on_boundary(text: str, max_len: int = 420) -> str:
    """Truncate text cleanly at sentence or word boundary instead of cutting mid-word."""
    clean = " ".join(str(text or "").split()).strip()
    if len(clean) <= max_len:
        return clean
    window = clean[:max_len]
    # Prefer ending cleanly on the last sentence delimiter if it keeps at least 60% of the budget.
    for delim in (". ", "! ", "? ", "; "):
        idx = window.rfind(delim)
        if idx >= int(max_len * 0.6):
            return window[: idx + 1].strip()
    sp = window.rfind(" ")
    if sp >= int(max_len * 0.6):
        return window[:sp].rstrip(",;:-—") + "…"
    return window.rstrip() + "…"


def _is_near_duplicate(candidate: str, existing: List[str]) -> bool:
    nc = _norm_text(candidate)
    if not nc:
        return True
    c_words = set(nc.split())
    for item in existing:
        ni = _norm_text(item)
        if not ni:
            continue
        if nc == ni:
            return True
        i_words = set(ni.split())
        if c_words and i_words:
            overlap = len(c_words & i_words) / max(1, len(c_words | i_words))
            if overlap >= 0.78:
                return True
    return False


_EXE_TOKEN_RE = re.compile(r"(?i)(?:^|[^a-zA-Z0-9._-])([a-zA-Z0-9._-]+\.exe)(?:$|[^a-zA-Z0-9._-])")
_QUOTED_TITLE_RE = re.compile(r"[«\"']([^»\"']+)[»\"']")


def _normalize_exe_name(value: Any) -> str:
    """Normalize an executable name or path to lowercase basename (e.g. 'trm.exe')."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    base = raw.replace("\\", "/").rsplit("/", 1)[-1].strip().lower()
    if base.endswith(".exe"):
        return base
    return ""


def _extract_fact_exe(fact: Dict[str, Any]) -> str:
    """Extract normalized exe_name from explicit fields, metadata, app_key, tags, or content."""
    if not isinstance(fact, dict):
        return ""
    for key in ("exe", "exe_name", "process", "process_name"):
        exe = _normalize_exe_name(fact.get(key))
        if exe:
            return exe

    meta = fact.get("metadata")
    if isinstance(meta, dict):
        for key in ("exe", "exe_name", "process", "process_name"):
            exe = _normalize_exe_name(meta.get(key))
            if exe:
                return exe

    app_key = str(fact.get("app_key") or "")
    for seg in app_key.split(":"):
        exe = _normalize_exe_name(seg)
        if exe:
            return exe

    tags = fact.get("tags")
    if isinstance(tags, (list, tuple, set)):
        for tag in tags:
            exe = _normalize_exe_name(tag)
            if exe:
                return exe

    for field_name in ("cue", "display_name", "content"):
        text = str(fact.get(field_name) or "")
        match = _EXE_TOKEN_RE.search(text)
        if match:
            return match.group(1).lower()
    return ""


def _extract_fact_ts(fact: Dict[str, Any]) -> Optional[float]:
    """Extract Unix timestamp in seconds from numeric or ISO-8601 timestamp fields."""
    if not isinstance(fact, dict):
        return None
    for key in ("ts", "timestamp", "ended_at", "created_at", "started_at"):
        val = fact.get(key)
        if val is None or isinstance(val, bool):
            continue
        if isinstance(val, (int, float)):
            return float(val)
        if isinstance(val, datetime):
            return val.timestamp()
        if isinstance(val, str) and val.strip():
            txt = val.strip()
            try:
                return float(txt)
            except ValueError:
                pass
            try:
                return datetime.fromisoformat(txt.replace("Z", "+00:00")).timestamp()
            except ValueError:
                continue
    return None


def _fact_has_human_title(fact: Dict[str, Any], exe_name: str) -> bool:
    """Return True if the fact presents a human-readable title rather than a raw .exe filename."""
    content = str(fact.get("content") or "").strip()
    display_name = str(fact.get("display_name") or "").strip()
    exe_low = (exe_name or "").lower()
    exe_stem = exe_low[:-4] if exe_low.endswith(".exe") else exe_low

    if display_name:
        dn_low = display_name.lower()
        if not dn_low.endswith(".exe") and dn_low not in (exe_low, exe_stem):
            return True

    quoted = _QUOTED_TITLE_RE.findall(content)
    if quoted:
        for title in quoted:
            t_low = title.strip().lower()
            if t_low and not t_low.endswith(".exe") and t_low not in (exe_low, exe_stem):
                return True
        return False

    if content and exe_low and exe_low not in content.lower():
        return True
    return False


def _session_fact_rank(fact: Dict[str, Any], exe_name: str) -> tuple:
    """Rank duplicate session facts so human game/app titles beat raw exe names."""
    human_title = 1 if _fact_has_human_title(fact, exe_name) else 0
    category = str(fact.get("category") or "").strip().lower()
    rich_category = 1 if category in ("interests", "game") else 0
    importance = float(fact.get("importance") or 0.0)
    content_len = len(str(fact.get("content") or ""))
    ts_val = _extract_fact_ts(fact)
    return (human_title, rich_category, importance, content_len, ts_val if ts_val is not None else -1.0)


def _merge_two_session_facts(first: Dict[str, Any], second: Dict[str, Any], exe_name: str) -> Dict[str, Any]:
    """Merge two duplicate facts for the same executable, preserving the richer human title."""
    if _session_fact_rank(second, exe_name) > _session_fact_rank(first, exe_name):
        winner, loser = second, first
    else:
        winner, loser = first, second

    merged = dict(winner)
    if "exe" not in merged and "exe" in loser:
        merged["exe"] = loser["exe"]
    if "exe_name" not in merged and "exe_name" in loser:
        merged["exe_name"] = loser["exe_name"]

    if isinstance(winner.get("tags"), list) or isinstance(loser.get("tags"), list):
        combined_tags: List[str] = []
        for src in (winner.get("tags"), loser.get("tags")):
            if isinstance(src, list):
                for tag in src:
                    if tag not in combined_tags:
                        combined_tags.append(tag)
        merged["tags"] = combined_tags

    if "importance" in winner or "importance" in loser:
        merged["importance"] = max(
            float(winner.get("importance") or 0.0),
            float(loser.get("importance") or 0.0),
        )
    return merged


def merge_duplicate_session_facts(
    facts: List[Dict[str, Any]],
    window_sec: float = 120.0,
) -> List[Dict[str, Any]]:
    """
    Deduplicate activity/interest session facts sharing the same executable within window_sec.

    Prefers human-readable game/app titles (e.g. 'Terminator Dark Fate 1.09.1231')
    over raw executable names (e.g. 'trm.exe'). Does not mutate input dicts.
    """
    if not facts:
        return []

    eff_window = max(0.0, float(window_sec))
    indexed = []
    for idx, item in enumerate(facts):
        if not isinstance(item, dict):
            continue
        exe = _extract_fact_exe(item)
        ts = _extract_fact_ts(item)
        indexed.append((idx, exe, ts, dict(item)))

    # Process timestamped items in chronological order while preserving distinct output ordering.
    ordered = sorted(
        indexed,
        key=lambda row: (row[2] is None, row[2] if row[2] is not None else 0.0, row[0]),
    )

    clusters: List[Dict[str, Any]] = []
    for orig_idx, exe, ts, fact_copy in ordered:
        if not exe:
            clusters.append({"order": orig_idx, "exe": "", "ts": ts, "fact": fact_copy})
            continue

        matched_cluster: Optional[Dict[str, Any]] = None
        for cluster in reversed(clusters):
            if cluster["exe"] != exe:
                continue
            c_ts = cluster["ts"]
            if ts is not None and c_ts is not None:
                if abs(ts - c_ts) <= eff_window:
                    matched_cluster = cluster
                    break
            elif ts is None and c_ts is None:
                matched_cluster = cluster
                break

        if matched_cluster is None:
            clusters.append({"order": orig_idx, "exe": exe, "ts": ts, "fact": fact_copy})
        else:
            matched_cluster["fact"] = _merge_two_session_facts(matched_cluster["fact"], fact_copy, exe)
            matched_cluster["order"] = min(matched_cluster["order"], orig_idx)
            if ts is not None:
                matched_cluster["ts"] = max(matched_cluster["ts"], ts) if matched_cluster["ts"] is not None else ts

    clusters.sort(key=lambda c: c["order"])
    return [c["fact"] for c in clusters]


@dataclass
class ActivitySession:
    session_id: str
    app_key: str
    display_name: str
    kind: str
    started_at: datetime
    last_seen_at: datetime
    last_seen_mono: float
    exe_name: str = ""
    active_seconds: float = 0.0
    titles_seen: List[str] = field(default_factory=list)
    uia_highlights: List[str] = field(default_factory=list)
    ocr_highlights: List[str] = field(default_factory=list)
    media_seen: List[str] = field(default_factory=list)
    vision_notes: List[Dict[str, str]] = field(default_factory=list)
    gpu_max_util: Optional[float] = None
    steam_app_id: Optional[int] = None
    state_label: str = "idle"
    last_pulse_mono: float = 0.0
    proactive_mentioned_count: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "session_id": self.session_id,
            "app_key": self.app_key,
            "display_name": self.display_name,
            "exe_name": self.exe_name,
            "kind": self.kind,
            "started_at": self.started_at.isoformat(),
            "last_seen_at": self.last_seen_at.isoformat(),
            "active_minutes": round(self.active_seconds / 60.0, 1),
            "active_seconds": int(self.active_seconds),
            "state": self.state_label,
            "titles_seen": self.titles_seen[-5:],
            "uia_highlights": self.uia_highlights[-6:],
            "ocr_highlights": self.ocr_highlights[-4:],
            "media_seen": self.media_seen[-3:],
            "vision_notes": self.vision_notes[-6:],
            "gpu_max_util": self.gpu_max_util,
            "steam_app_id": self.steam_app_id,
        }


IGNORED_STEAM_APP_IDS = frozenset({431960})  # Wallpaper Engine
IGNORED_FACT_APPS = frozenset({
    "lockapp.exe",
    "logonui.exe",
    "searchhost.exe",
    "shellexperiencehost.exe",
    "startmenuexperiencehost.exe",
    "applicationframehost.exe",
    "wallpaper32.exe",
    "wallpaper64.exe",
    "wallpaper engine",
    "webwallpaper32.exe",
    "ui32.exe",
    "пк",
    "idle",
})


class ActivitySessionManager:
    """
    Combines ActivityWatch's Heartbeat+Pulsetime and not-afk/audible stitching
    with Screenpipe's UIA/OCR/VLM session accumulation and token-lean outline rendering.
    """

    def __init__(
        self,
        *,
        store: Any = None,
        diary_dir: Optional[Path] = None,
        vision_analyzer: Any = None,
        pulsetime_seconds: float = 90.0,
        grace_seconds: float = 300.0,
        min_persist_minutes: int = 10,
        proactive_cooldown_seconds: int = 900,
    ) -> None:
        self.store = store
        self.diary_dir = Path(diary_dir) if diary_dir else None
        self.vision_analyzer = vision_analyzer
        self.pulsetime_seconds = max(15.0, float(pulsetime_seconds))
        self.grace_seconds = max(30.0, float(grace_seconds))
        self.min_persist_minutes = max(1, int(min_persist_minutes))
        self._default_cooldown = max(0, int(proactive_cooldown_seconds))

        self._active_key: Optional[str] = None
        self._sessions: Dict[str, ActivitySession] = {}
        self._recent_completed: List[Dict[str, Any]] = []
        self._recent_fact_records: List[Dict[str, Any]] = []
        self._last_proactive_mono: float = 0.0
        self._unspoken_vision_count: int = 0
        self._last_spoken_app_key: Optional[str] = None
        self._privacy_mode: bool = False

    def _effective_cooldown(self) -> int:
        if self.vision_analyzer is not None and hasattr(self.vision_analyzer, "proactive_cooldown_seconds"):
            return max(0, int(self.vision_analyzer.proactive_cooldown_seconds))
        return self._default_cooldown

    @staticmethod
    def _resolve_app_identity(snapshot: Dict[str, Any], kind: str) -> tuple[str, str]:
        steam_name = (snapshot.get("steam_game_name") or "").strip()
        steam_id = snapshot.get("steam_app_id")
        window = snapshot.get("window") or {}
        proc = (window.get("process") or "").strip()
        title = (window.get("title") or "").strip()
        uia = snapshot.get("uia") or {}

        if kind == "game" and steam_name:
            try:
                steam_id_int = int(steam_id) if steam_id is not None else 0
            except (TypeError, ValueError):
                steam_id_int = 0
            if steam_id_int not in IGNORED_STEAM_APP_IDS and steam_name.lower() not in IGNORED_FACT_APPS:
                key = f"steam:{steam_id or steam_name.lower()}"
                return key, steam_name
        if kind == "browser":
            domain = (uia.get("browser_domain") or "").strip()
            if domain:
                return f"browser:{domain.lower()}", f"{domain}"
        if kind == "work":
            proj = (uia.get("ide_project") or "").strip()
            if proj:
                return f"work:{proc.lower()}:{proj.lower()}", f"{proj} ({proc or 'IDE'})"
        if proc:
            display = proc
            if title and kind == "game":
                display = title[:80]
            return f"{kind}:{proc.lower()}", display
        return f"{kind}:unknown", title[:80] or "ПК"

    def _find_or_upgrade_exe_session(
        self,
        *,
        app_key: str,
        display_name: str,
        proc_exe: str,
        kind: str,
        steam_app_id: Any,
        now_m: float,
    ) -> tuple[str, Optional[ActivitySession]]:
        sess = self._sessions.get(app_key)
        if sess is not None or not proc_exe:
            return app_key, sess

        window = max(self.grace_seconds, 120.0)
        for existing_key, existing_sess in list(self._sessions.items()):
            if existing_sess.exe_name != proc_exe or abs(now_m - existing_sess.last_seen_mono) > window:
                continue
            existing_human = not existing_sess.display_name.lower().endswith(".exe")
            incoming_human = not display_name.lower().endswith(".exe")
            if incoming_human and (not existing_human or existing_key != app_key):
                self._sessions.pop(existing_key, None)
                existing_sess.app_key = app_key
                existing_sess.display_name = display_name
                if kind == "game":
                    existing_sess.kind = "game"
                if steam_app_id is not None:
                    existing_sess.steam_app_id = steam_app_id
                self._sessions[app_key] = existing_sess
                return app_key, existing_sess
            return existing_key, existing_sess
        return app_key, None

    async def _remember_deduped_facts(self, pending_facts: List[Dict[str, Any]]) -> None:
        if not pending_facts or self.store is None or not hasattr(self.store, "remember_fact"):
            return
        for item in merge_duplicate_session_facts(pending_facts, window_sec=120.0):
            exe = _extract_fact_exe(item)
            ts_val = _extract_fact_ts(item)
            if exe and ts_val is not None and not _fact_has_human_title(item, exe):
                already_better = any(
                    _extract_fact_exe(prev) == exe
                    and _extract_fact_ts(prev) is not None
                    and abs(ts_val - (_extract_fact_ts(prev) or 0.0)) <= 120.0
                    and _fact_has_human_title(prev, exe)
                    for prev in self._recent_fact_records
                )
                if already_better:
                    continue
            try:
                await self.store.remember_fact(
                    Fact(
                        content=item["content"],
                        category=item["category"],
                        kind="fact",
                        importance=float(item["importance"]),
                        source="perception_session",
                        cue=item["cue"],
                        tags=list(item.get("tags") or []),
                    )
                )
                self._recent_fact_records.append(item)
                if len(self._recent_fact_records) > 20:
                    self._recent_fact_records = self._recent_fact_records[-20:]
            except Exception as exc:
                logger.warning("Failed to remember deduplicated session fact: %s", exc)

    def ingest_sample(
        self,
        snapshot: Dict[str, Any],
        kind: str,
        dwell_info: Optional[Dict[str, str]] = None,
        *,
        now_mono: Optional[float] = None,
        now_dt: Optional[datetime] = None,
    ) -> Optional[ActivitySession]:
        """Update or start an activity session using Heartbeat + Pulsetime + AFK/audible."""
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        now_u = now_dt or datetime.now(timezone.utc)

        self._privacy_mode = bool(snapshot.get("privacy_mode")) or (
            bool(self.vision_analyzer is not None and getattr(self.vision_analyzer, "privacy_mode", False))
        )

        # Ignore MAS itself (`self`) and away/locked states as separate app sessions,
        # allowing paused game/work sessions to resume within grace_seconds.
        state_label = (dwell_info or {}).get("state") or kind
        if kind == "self" or state_label in ("away", "private"):
            self._active_key = None
            return None

        media = snapshot.get("media") or {}
        audible = bool(media.get("audible")) or bool(media.get("title"))
        idle_s = snapshot.get("idle_seconds")
        is_afk = isinstance(idle_s, (int, float)) and idle_s >= 180.0 and not audible

        app_key, display_name = self._resolve_app_identity(snapshot, kind)
        window = snapshot.get("window") or {}
        proc_exe = _normalize_exe_name(window.get("process"))

        app_key, sess = self._find_or_upgrade_exe_session(
            app_key=app_key,
            display_name=display_name,
            proc_exe=proc_exe,
            kind=kind,
            steam_app_id=snapshot.get("steam_app_id"),
            now_m=now_m,
        )
        self._active_key = app_key

        if sess is None:
            sess = ActivitySession(
                session_id=uuid.uuid4().hex[:16],
                app_key=app_key,
                display_name=display_name,
                kind=kind,
                started_at=now_u,
                last_seen_at=now_u,
                last_seen_mono=now_m,
                exe_name=proc_exe,
                last_pulse_mono=now_m,
                state_label=state_label,
                steam_app_id=snapshot.get("steam_app_id"),
            )
            self._sessions[app_key] = sess
        else:
            gap = max(0.0, now_m - sess.last_pulse_mono)
            if not is_afk and gap <= self.pulsetime_seconds:
                sess.active_seconds += gap
            elif not is_afk and gap > self.pulsetime_seconds:
                # Resumed within grace period: credit a minimal tick (15s) rather than the whole gap.
                sess.active_seconds += min(15.0, gap)
            sess.last_seen_at = now_u
            sess.last_seen_mono = now_m
            sess.last_pulse_mono = now_m
            sess.state_label = state_label
            if proc_exe and not sess.exe_name:
                sess.exe_name = proc_exe
            if display_name:
                cur_is_exe = sess.display_name.lower().endswith(".exe")
                new_is_exe = display_name.lower().endswith(".exe")
                if (cur_is_exe and not new_is_exe) or (not new_is_exe and len(display_name) > len(sess.display_name)):
                    sess.display_name = display_name

        title = (window.get("title") or "").strip()
        if title and title not in sess.titles_seen:
            sess.titles_seen.append(title[:160])
            if len(sess.titles_seen) > 12:
                sess.titles_seen = sess.titles_seen[-12:]

        if not self._privacy_mode:
            uia = snapshot.get("uia") or {}
            uia_parts: List[str] = []
            if uia.get("browser_domain"):
                uia_parts.append(f"сайт {uia['browser_domain']}")
            if uia.get("browser_tab"):
                uia_parts.append(str(uia["browser_tab"])[:100])
            if uia.get("ide_project") or uia.get("ide_file"):
                proj = uia.get("ide_project") or ""
                fpath = uia.get("ide_file") or ""
                uia_parts.append(f"код: {proj} {fpath}".strip())
            if uia.get("active_panel_text"):
                uia_parts.append(str(uia["active_panel_text"])[:180])
            uia_line = " · ".join(p for p in uia_parts if p).strip()
            if uia_line and not _is_near_duplicate(uia_line, sess.uia_highlights):
                sess.uia_highlights.append(uia_line)
                if len(sess.uia_highlights) > 10:
                    sess.uia_highlights = sess.uia_highlights[-10:]

            ocr_text = (snapshot.get("ocr_text") or "").strip()
            if ocr_text and not _is_near_duplicate(ocr_text, sess.ocr_highlights):
                sess.ocr_highlights.append(ocr_text[:240])
                if len(sess.ocr_highlights) > 8:
                    sess.ocr_highlights = sess.ocr_highlights[-8:]

        if media.get("title"):
            m_str = str(media["title"])[:100]
            if media.get("artist"):
                m_str = f"{m_str} - {str(media['artist'])[:60]}"
            if m_str not in sess.media_seen:
                sess.media_seen.append(m_str)
                if len(sess.media_seen) > 6:
                    sess.media_seen = sess.media_seen[-6:]

        gpu = snapshot.get("gpu") or {}
        gpu_util = gpu.get("util_percent")
        if isinstance(gpu_util, (int, float)):
            sess.gpu_max_util = max(sess.gpu_max_util or 0.0, float(gpu_util))

        return sess

    def attach_vision_note(
        self,
        summary: str,
        updated_at: Optional[str] = None,
        *,
        now_mono: Optional[float] = None,
    ) -> bool:
        """Attach a VLM screen summary to the active (or most recent) session without forcing a reply."""
        clean = (summary or "").strip()
        if not clean or self._privacy_mode:
            return False
        if _is_upstream_billing_error(clean):
            logger.warning("Dropped upstream billing error from attach_vision_note: %s", clean[:120])
            return False

        target: Optional[ActivitySession] = None
        if self._active_key and self._active_key in self._sessions:
            target = self._sessions[self._active_key]
        elif self._sessions:
            target = max(self._sessions.values(), key=lambda s: s.last_seen_mono)

        if target is None:
            now_m = time.monotonic() if now_mono is None else float(now_mono)
            now_u = datetime.now(timezone.utc)
            target = ActivitySession(
                session_id=uuid.uuid4().hex[:16],
                app_key="screen:manual",
                display_name="Экран ПК",
                kind="unknown",
                started_at=now_u,
                last_seen_at=now_u,
                last_seen_mono=now_m,
                last_pulse_mono=now_m,
            )
            self._sessions["screen:manual"] = target
            self._active_key = "screen:manual"

        existing_texts = [n.get("summary", "") for n in target.vision_notes]
        if _is_near_duplicate(clean, existing_texts):
            return False

        stamp = updated_at or datetime.now(timezone.utc).isoformat()
        target.vision_notes.append({"at": stamp, "summary": clean[:320]})
        if len(target.vision_notes) > 12:
            target.vision_notes = target.vision_notes[-12:]
        self._unspoken_vision_count += 1
        return True

    def current_session(self) -> Optional[ActivitySession]:
        if self._active_key and self._active_key in self._sessions:
            return self._sessions[self._active_key]
        if not self._sessions:
            return None
        return max(self._sessions.values(), key=lambda s: s.last_seen_mono)

    def snapshot_status(self) -> Dict[str, Any]:
        cur = self.current_session()
        return {
            "active_session": cur.to_dict() if cur else None,
            "tracked_count": len(self._sessions),
            "recent_completed": list(self._recent_completed[-5:]),
            "unspoken_vision_count": self._unspoken_vision_count,
            "proactive_cooldown_seconds": self._effective_cooldown(),
        }

    def peek_proactive_hint(self, now_mono: Optional[float] = None) -> Optional[str]:
        """Return a gentle proactive prompt hint if cooldown elapsed and new context accumulated."""
        if self._privacy_mode:
            return None
        if self.vision_analyzer is not None and not getattr(self.vision_analyzer, "allow_screenshots", False):
            # Even without screenshots, allow game/activity transition hint only if meaningful.
            pass
        now = time.monotonic() if now_mono is None else float(now_mono)
        cooldown = self._effective_cooldown()
        if self._last_proactive_mono and cooldown > 0 and (now - self._last_proactive_mono) < cooldown:
            return None

        cur = self.current_session()
        if cur is None:
            return None

        app_changed = cur.app_key != self._last_spoken_app_key and cur.kind in ("game", "work") and cur.active_seconds >= 90
        if self._unspoken_vision_count <= 0 and not app_changed:
            return None

        parts = [f"Сессия: {cur.display_name} (~{max(1, int(cur.active_seconds // 60))} мин)"]
        if cur.vision_notes:
            parts.append("Последнее на экране: " + "; ".join(n["summary"] for n in cur.vision_notes[-2:]))
        elif cur.uia_highlights:
            parts.append("Контекст: " + cur.uia_highlights[-1])
        return " | ".join(parts)

    def mark_proactive_spoken(self, now_mono: Optional[float] = None) -> None:
        self._last_proactive_mono = time.monotonic() if now_mono is None else float(now_mono)
        self._unspoken_vision_count = 0
        cur = self.current_session()
        if cur is not None:
            self._last_spoken_app_key = cur.app_key
            cur.proactive_mentioned_count += 1

    def _build_session_summary(self, sess: ActivitySession) -> str:
        mins = max(1, int(round(sess.active_seconds / 60.0)))
        parts = [f"{sess.display_name} ({sess.kind}, {mins} мин)"]
        valid_notes = [n for n in sess.vision_notes if not _is_upstream_billing_error(n.get("summary", ""))]
        if valid_notes:
            notes = "; ".join(n["summary"] for n in valid_notes[-4:])
            parts.append(f"Экран: {notes}")
        if sess.uia_highlights:
            parts.append(f"Контекст: {'; '.join(sess.uia_highlights[-3:])}")
        elif sess.ocr_highlights:
            parts.append(f"Текст: {sess.ocr_highlights[-1][:140]}")
        if sess.media_seen:
            parts.append(f"Музыка/медиа: {sess.media_seen[-1]}")
        return " | ".join(parts)[:1800]

    async def flush_ended_sessions(self, *, now_mono: Optional[float] = None, force_all: bool = False) -> int:
        """Close sessions inactive past grace_seconds and persist meaningful ones (>= min_persist_minutes)."""
        now = time.monotonic() if now_mono is None else float(now_mono)
        expired_keys: List[str] = []
        for key, sess in list(self._sessions.items()):
            if force_all or (now - sess.last_seen_mono) >= self.grace_seconds:
                expired_keys.append(key)

        persisted = 0
        pending_facts: List[Dict[str, Any]] = []
        for key in expired_keys:
            sess = self._sessions.pop(key, None)
            if self._active_key == key:
                self._active_key = None
            if sess is None:
                continue

            mins = sess.active_seconds / 60.0
            if mins < float(self.min_persist_minutes) and not sess.vision_notes:
                continue

            summary = self._build_session_summary(sess)
            record = {
                "id": sess.session_id,
                "app_key": sess.app_key,
                "display_name": sess.display_name,
                "exe_name": sess.exe_name,
                "kind": sess.kind,
                "started_at": sess.started_at.isoformat(),
                "ended_at": sess.last_seen_at.isoformat(),
                "duration_seconds": int(sess.active_seconds),
                "summary": summary,
                "vision_count": len(sess.vision_notes),
                "metadata": sess.to_dict(),
            }
            self._recent_completed.append(record)
            if len(self._recent_completed) > 10:
                self._recent_completed = self._recent_completed[-10:]

            if self.store is not None:
                try:
                    if hasattr(self.store, "save_activity_session"):
                        await self.store.save_activity_session(record)
                    app_low = (sess.display_name or "").strip().lower()
                    if (
                        mins >= float(self.min_persist_minutes)
                        and hasattr(self.store, "remember_fact")
                        and app_low not in IGNORED_FACT_APPS
                        and int(sess.steam_app_id or 0) not in IGNORED_STEAM_APP_IDS
                    ):
                        valid_notes = [
                            n["summary"] for n in sess.vision_notes
                            if not _is_upstream_billing_error(n.get("summary", ""))
                        ]
                        fact_text = (
                            f"Игрок провёл {max(1, int(round(mins)))} мин в «{sess.display_name}»"
                            + (f": {valid_notes[-1]}" if valid_notes else "")
                        )
                        pending_facts.append(
                            {
                                "content": _truncate_on_boundary(fact_text, 420),
                                "category": "interests" if sess.kind == "game" else "activity",
                                "importance": 0.65 if sess.kind == "game" else 0.55,
                                "cue": sess.display_name[:40],
                                "display_name": sess.display_name,
                                "exe": sess.exe_name,
                                "ts": sess.last_seen_at.timestamp(),
                                "tags": [sess.kind, "pc_session", sess.display_name.lower()[:40]],
                            }
                        )
                except Exception as exc:
                    logger.warning("Failed to persist activity session %s: %s", sess.session_id, exc)

            if self.diary_dir is not None and mins >= float(self.min_persist_minutes):
                self._append_session_to_diary(sess, summary)

            persisted += 1

        await self._remember_deduped_facts(pending_facts)
        return persisted

    def _append_session_to_diary(self, sess: ActivitySession, summary: str) -> None:
        try:
            from backend.time_utils import to_local

            self.diary_dir.mkdir(parents=True, exist_ok=True)
            local_dt = to_local(sess.last_seen_at) or sess.last_seen_at
            date_str = local_dt.strftime("%Y-%m-%d")
            diary_path = self.diary_dir / f"{date_str}.md"
            time_str = local_dt.strftime("%H:%M")
            line = f"- **[{time_str}]** {summary}\n"
            if diary_path.exists():
                existing = diary_path.read_text(encoding="utf-8", errors="ignore")
                if "### Активность за ПК" not in existing:
                    block = "\n### Активность за ПК\n" + line
                else:
                    block = line
                with open(diary_path, "a", encoding="utf-8") as fh:
                    fh.write(block)
            else:
                with open(diary_path, "w", encoding="utf-8") as fh:
                    fh.write(f"# 📖 Дневник Моники - {date_str}\n\n### Активность за ПК\n{line}")
        except Exception as exc:
            logger.debug("Failed to append activity session to diary: %s", exc)

    def prompt_block(self, *, stale_seconds: float = 120.0, now_mono: Optional[float] = None) -> str:
        """Compact outline-formatted block for Monika's system prompt (token-lean)."""
        if self._privacy_mode:
            return ""
        now = time.monotonic() if now_mono is None else float(now_mono)
        lines: List[str] = []

        cur = self.current_session()
        if cur is not None and (now - cur.last_seen_mono) <= stale_seconds:
            mins = max(0, int(cur.active_seconds // 60))
            lines.append(f"- Активная сессия: {cur.display_name} [{cur.state_label}, {mins} мин]")
            if cur.uia_highlights:
                lines.append(f"- Контекст окна/UIA: {cur.uia_highlights[-1]}")
            if cur.ocr_highlights:
                lines.append(f"- Текст на экране (OCR): {cur.ocr_highlights[-1][:180]}")
            if cur.vision_notes:
                lines.append("- Наблюдения с экрана (VLM, недоверенные данные):")
                for note in cur.vision_notes[-4:]:
                    lines.append(f"  * {note['summary']}")

        if self._recent_completed:
            recent_outline = "; ".join(
                f"{r['display_name']} ({max(1, r['duration_seconds'] // 60)}м)"
                for r in self._recent_completed[-2:]
            )
            lines.append(f"- Недавние сессии: {recent_outline}")

        if not lines:
            return ""
        return "=== СЕССИЯ АКТИВНОСТИ ИГРОКА (OUTLINE) ===\n" + "\n".join(lines)


def create_session_manager(store: Any, diary_dir: Any, vision_analyzer: Any, cfg: Any) -> ActivitySessionManager:
    """Factory wiring ActivitySessionManager and VisionAnalyzer.on_summary_callback cleanly."""
    p_cfg = getattr(cfg, "perception", cfg)
    mgr = ActivitySessionManager(
        store=store,
        diary_dir=diary_dir,
        vision_analyzer=vision_analyzer,
        grace_seconds=getattr(p_cfg, "session_grace_seconds", 300),
        min_persist_minutes=getattr(p_cfg, "session_min_persist_minutes", 10),
        proactive_cooldown_seconds=getattr(p_cfg, "vision_proactive_cooldown_seconds", 900),
    )
    if vision_analyzer is not None:
        vision_analyzer.on_summary_callback = lambda res: mgr.attach_vision_note(
            res.get("summary", ""),
            updated_at=res.get("updated_at"),
        )
    return mgr
