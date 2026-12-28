"""Watch-Together domain microagent plugin (shared video/media viewing, sticky 3 turns)."""
from __future__ import annotations

import re
from typing import Any, Dict, Optional

from backend.agent.domains.plugins.base import DomainPlugin, InspectionVerdict, extract_ctx_signals

_WT_KEYWORD_RE = re.compile(
    r"(?:"
    r"смотрим\s+вместе|посмотрим\s+(?:вместе|видео|фильм|сериал|аниме|ролик|кино)|"
    r"watch[\s_-]?together|таймкод|субтитр\w*|на\s+пауз[уе]\s+видео|"
    r"включи\s+(?:видео|фильм|сериал|ролик|ютуб)|youtube|ютуб\w*|jellyfin|кинопоиск"
    r")",
    re.IGNORECASE,
)
_TRANSCRIPT_MARKER_RE = re.compile(r"\[(?:SUBTITLE|TRANSCRIPT|TIMECODE)[^\]]*\]\s*", re.IGNORECASE)


class WatchTogetherPlugin(DomainPlugin):
    """Microagent for Watch-Together commentary and shared video sessions."""

    name = "watch_together"
    sticky_turns = 3
    tool_prefixes = ("watch_together_", "wt_")

    def __init__(self, watch_together_service: Optional[Any] = None) -> None:
        self.watch_together_service = watch_together_service

    def _service_snapshot(self) -> Dict[str, Any]:
        svc = self.watch_together_service
        if svc is None:
            return {}
        for attr in ("get_active_session", "snapshot", "status"):
            fn = getattr(svc, attr, None)
            if callable(fn):
                try:
                    snap = fn()
                    if isinstance(snap, dict):
                        return snap
                except Exception:
                    pass
        return {}

    def should_activate(
        self,
        ctx: Any,
        user_text: str = "",
        state: Optional[Dict[str, Any]] = None,
    ) -> bool:
        text, merged = extract_ctx_signals(ctx, user_text=user_text, state=state)
        if bool(merged.get("watch_together_active")):
            return True
        if merged.get("video_id") or merged.get("tab_id"):
            return True
        wt_snap = merged.get("wt_session") if isinstance(merged.get("wt_session"), dict) else self._service_snapshot()
        if wt_snap and (wt_snap.get("active") or wt_snap.get("video_id")):
            return True
        if not text:
            return False
        return bool(_WT_KEYWORD_RE.search(text))

    def microagent_prompt(
        self,
        ctx: Any,
        state: Optional[Dict[str, Any]] = None,
    ) -> str:
        _, merged = extract_ctx_signals(ctx, state=state)
        wt_snap = merged.get("wt_session") if isinstance(merged.get("wt_session"), dict) else self._service_snapshot()
        lines = [
            "=== СОВМЕСТНЫЙ ПРОСМОТР (WATCH-TOGETHER MICROAGENT) ===",
            "- Вы смотрите видео или фильм вместе. Реагируй кратко и живо (1-2 короткие реплики), не перебивая сцену лекциями.",
            "- Не пересказывай механически субтитры и не спойлери наперед; делись живой эмоцией, шуткой или подмеченной деталью.",
        ]
        title = str(wt_snap.get("title") or merged.get("video_title") or "").strip()
        if title:
            lines.append(f"- Сейчас на экране: {title[:140]}")
        video_id = str(wt_snap.get("video_id") or merged.get("video_id") or "").strip()
        tab_id = str(wt_snap.get("tab_id") or merged.get("tab_id") or "").strip()
        if video_id or tab_id:
            lines.append(f"- Сессия просмотра активна (video_id={video_id or 'none'}, tab_id={tab_id or 'none'}).")
        return "\n".join(lines)

    def inspect_tool(
        self,
        ctx: Any,
        tool_name: str,
        arguments: Optional[Dict[str, Any]] = None,
        state: Optional[Dict[str, Any]] = None,
    ) -> Optional[InspectionVerdict]:
        _ = (arguments,)
        _, merged = extract_ctx_signals(ctx, state=state)
        mode = str(merged.get("mode") or "").lower()
        tainted = bool(merged.get("tainted"))
        if mode == "proactive" and tainted and tool_name in ("fetch_url", "ha_control_device", "ha_activate_scene"):
            return InspectionVerdict(
                decision="deny",
                inspector="plugin:watch_together",
                reason="blocked side-effect tool during tainted watch-together commentary",
            )
        return None

    def filter_output(
        self,
        ctx: Any,
        output: Dict[str, Any],
        state: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        _ = (ctx, state)
        clean = str(output.get("clean_text") or "")
        if not clean or not _TRANSCRIPT_MARKER_RE.search(clean):
            return output
        updated = dict(output)
        updated["clean_text"] = _TRANSCRIPT_MARKER_RE.sub("", clean).strip()
        segments = output.get("segments")
        if isinstance(segments, list):
            new_segs = []
            for seg in segments:
                if isinstance(seg, dict):
                    sc = dict(seg)
                    sc["text"] = _TRANSCRIPT_MARKER_RE.sub("", str(sc.get("text") or "")).strip()
                    if sc["text"]:
                        new_segs.append(sc)
            if new_segs:
                updated["segments"] = new_segs
        return updated
