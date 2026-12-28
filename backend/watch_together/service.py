"""WatchTogetherService: orchestration, channel priority arbitration, presets, moods, and mute control."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
import re
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
import uuid

from backend.hygiene.prompt_fence import TrustTier, fence_external_data, strip_mas_tags
from backend.security.action_log import log_action
from backend.watch_together.jellyfin_client import JellyfinClient, JellyfinSession
from backend.watch_together.lookahead_stt import LookaheadSTT, SubtitleCue, parse_srt
from backend.watch_together.planner import (
    LookaheadPlanner,
    _default_gaze_target,
    _emotion_intensity,
    _emotion_to_mas_expression,
    _normalize_semantic_emotion,
    infer_watch_emotion,
    load_monika_tastes,
    pick_varied_mas_expression,
)
from backend.watch_together.shared_experiences import (
    SharedExperiencesStore,
    should_trigger_credits_discussion,
)
from backend.watch_together.url_safety import sanitize_media_url

logger = logging.getLogger("monika.watch_together.service")

CHANNEL_PRIORITY_ORDER = ("WatchTogether_TV", "VoiceCall", "MAS_Foreground", "Speaker")
WATCH_PRESETS = ("Кинотеатр", "Уютно", "Посиделки")
WATCH_MOODS = ("Уютно", "Кинокритик", "Пошутим над фильмом")
_MOOD_ALIASES = {"пошутим": "Пошутим над фильмом"}
MAS_FOREGROUND_WINDOW_SECONDS = 20.0
WATCH_HEARTBEAT_TTL_SECONDS = 120.0


class WatchConflictError(RuntimeError):
    """Raised when `conflict_policy='reject_if_active'` hits an already active session."""


class WatchTogetherWSManager:
    """Thread-safe/AsyncIO pub/sub registry for `/ws/watch` push events."""

    def __init__(self) -> None:
        self._connections: Set[Any] = set()

    @property
    def connection_count(self) -> int:
        return len(self._connections)

    def register(self, ws: Any) -> None:
        self._connections.add(ws)

    def unregister(self, ws: Any) -> None:
        self._connections.discard(ws)

    async def broadcast(self, event: str, payload: Dict[str, Any]) -> int:
        if not self._connections:
            return 0
        import json as _json

        msg = _json.dumps({"event": event, **payload}, ensure_ascii=False)
        dead: List[Any] = []
        sent = 0
        for ws in list(self._connections):
            try:
                await ws.send_text(msg)
                sent += 1
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._connections.discard(ws)
        return sent


@dataclass
class ActiveWatchSession:
    media_key: str
    title: str
    media_type: str = "video"  # movie | series | episode | anime | youtube | video | local
    source: str = "dashboard"  # jellyfin | youtube | mpv | browser | dashboard
    session_id: str = field(default_factory=lambda: uuid.uuid4().hex[:16])
    playback_owner_client: str = "unknown"  # mas | dashboard | extension | mpv | jellyfin
    audio_output_target: str = "mas"  # mas | dashboard | pc_observer | muted
    preset: str = "Уютно"
    mood: str = "Уютно"
    genre: str = ""
    audio_language: str = "ru"
    duration_seconds: float = 0.0
    position_seconds: float = 0.0
    is_paused: bool = False
    is_season_finale: bool = False
    is_18_plus: bool = False
    series_key: Optional[str] = None
    series_title: Optional[str] = None
    season_number: Optional[int] = None
    episode_number: Optional[int] = None
    poster_url: Optional[str] = None
    stream_url: Optional[str] = None
    jellyfin_session_id: Optional[str] = None
    jellyfin_item_id: Optional[str] = None
    output_channel: str = "WatchTogether_TV"
    subtitle_source: str = "none"
    requires_live_loopback: bool = False
    cues: List[SubtitleCue] = field(default_factory=list)
    reactions: List[str] = field(default_factory=list)
    attached_clients: Set[str] = field(default_factory=set)
    started_at_mono: float = field(default_factory=time.monotonic)
    last_activity_mono: float = field(default_factory=time.monotonic)
    stale_auto_paused: bool = False
    planning_pending: bool = False
    active_browser_tab_id: Optional[int] = None
    active_video_id: str = ""
    recent_dom_cues: List[Tuple[str, float]] = field(default_factory=list)


class WatchTogetherService:
    """Central Watch-Together coordinator connecting Jellyfin, LookaheadSTT, LookaheadPlanner, and SharedExperiences."""

    def __init__(
        self,
        *,
        db_path: str,
        diary_dir: Optional[Any] = None,
        storage_manager: Optional[Any] = None,
        memory_store: Optional[Any] = None,
        llm_client: Optional[Any] = None,
        voice_service: Optional[Any] = None,
        privacy_state: Optional[Any] = None,
        jellyfin_client: Optional[JellyfinClient] = None,
        lookahead_stt: Optional[LookaheadSTT] = None,
        planner: Optional[LookaheadPlanner] = None,
        shared_store: Optional[SharedExperiencesStore] = None,
        now_fn: Optional[Callable[[], float]] = None,
    ) -> None:
        self._now_fn = now_fn or time.monotonic
        self.privacy_state = privacy_state
        self.memory_store = memory_store
        self.llm_client = llm_client
        self.voice_service = voice_service
        self.storage_manager = storage_manager

        self.tastes = load_monika_tastes()
        self.jellyfin = jellyfin_client or JellyfinClient()
        self.stt = lookahead_stt or LookaheadSTT(
            storage_manager=storage_manager,
            jellyfin_client=self.jellyfin,
        )
        self.planner = planner or LookaheadPlanner(
            llm_client=llm_client,
            voice_service=voice_service,
            tastes=self.tastes,
        )
        self.shared_store = shared_store or SharedExperiencesStore(
            db_path=str(db_path),
            diary_dir=diary_dir,
            memory_store=memory_store,
            privacy_state=privacy_state,
        )

        self.active_session: Optional[ActiveWatchSession] = None
        self.preset: str = "Уютно"
        self.mood: str = "Уютно"
        self.auto_pause_on_dialogue: bool = True
        self.ambilight_enabled: bool = False
        self.look_away: bool = False
        self._muted_until_mono: float = 0.0
        self._voice_call_active: bool = False
        self._mas_last_active_mono: float = 0.0
        self._last_monika_remark: Optional[Dict[str, Any]] = None
        self._remark_seq: int = 0
        self._remark_history: List[Dict[str, Any]] = []
        self._last_visual_context: str = ""
        self._yt_subs_attempted: set[str] = set()
        self._yt_subs_tasks: set[asyncio.Task] = set()
        self._bg_plan_tasks: set[asyncio.Task] = set()
        self._pending_browser_command: Optional[str] = None
        self._pending_mpv_command: Optional[str] = None
        self._monika_speaking: bool = False
        self._monika_speech_client: Optional[str] = None
        self._remark_audio_cache: Dict[str, Tuple[float, bytes, bool]] = {}
        self._pending_remark_tts: set[str] = set()
        self.ws_hub = WatchTogetherWSManager()
        self.heartbeat_ttl_seconds: float = WATCH_HEARTBEAT_TTL_SECONDS
        self.browser_service: Optional[Any] = None
        self._initialized: bool = False

    def _allowed_url_bases(self) -> List[str]:
        base = getattr(self.jellyfin, "base_url", None)
        return [str(base)] if base else []

    def _sanitize_url(self, raw: Optional[str]) -> Optional[str]:
        return sanitize_media_url(raw, allowed_private_base_urls=self._allowed_url_bases(), raise_on_invalid=False)

    def _store_remark_audio(self, remark_id: str, audio_bytes: Optional[bytes], *, is_18_plus: bool = False) -> bool:
        if not remark_id or not audio_bytes:
            return False
        now_m = self._now_fn()
        expired = [k for k, (ts, _, _) in self._remark_audio_cache.items() if (now_m - ts) > 300.0]
        for k in expired:
            self._remark_audio_cache.pop(k, None)
        while len(self._remark_audio_cache) >= 32:
            oldest = min(self._remark_audio_cache, key=lambda k: self._remark_audio_cache[k][0])
            self._remark_audio_cache.pop(oldest, None)
        self._remark_audio_cache[remark_id] = (now_m, bytes(audio_bytes), bool(is_18_plus))
        return True

    def is_remark_tts_pending(self, remark_id: str) -> bool:
        return bool(remark_id) and (remark_id in self._pending_remark_tts)

    def get_remark_audio(self, remark_id: str) -> Optional[bytes]:
        entry = self._remark_audio_cache.get(remark_id)
        if entry is None:
            return None
        ts, wav, is_18 = entry
        if (self._now_fn() - ts) > 300.0:
            self._remark_audio_cache.pop(remark_id, None)
            return None
        if is_18 and self._is_guest_mode():
            return None
        return wav

    def pop_pending_mpv_command(self) -> Optional[str]:
        cmd, self._pending_mpv_command = self._pending_mpv_command, None
        return cmd

    def _schedule_ws_broadcast(self, event: str, payload: Dict[str, Any]) -> None:
        if self.ws_hub.connection_count <= 0:
            return
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self.ws_hub.broadcast(event, payload))
        except RuntimeError:
            pass

    async def initialize(self) -> None:
        if self._initialized:
            return
        await self.shared_store.initialize()
        self._initialized = True

    async def close(self) -> None:
        self.planner.reset_buffer(reason="service_shutdown")
        await self.shared_store.close()
        self._initialized = False

    # --- Channel Priority Arbitration ---------------------------------

    def update_channel_activity(
        self,
        *,
        voice_call_active: Optional[bool] = None,
        mas_foreground_active: Optional[bool] = None,
    ) -> None:
        if voice_call_active is not None:
            self._voice_call_active = bool(voice_call_active)
        if mas_foreground_active:
            self._mas_last_active_mono = self._now_fn()

    def arbitrate_voice_channel(
        self,
        *,
        watch_together_active: Optional[bool] = None,
        voice_call_active: Optional[bool] = None,
        mas_last_active_ago_s: Optional[float] = None,
        speaker_requested: bool = False,
    ) -> Dict[str, Any]:
        """
        Enforce unified priority table (`WatchTogether_TV > VoiceCall > MAS_Foreground < 20s > Speaker`).
        """
        now_m = self._now_fn()
        raw_wt_on = (self.active_session is not None) if watch_together_active is None else bool(watch_together_active)
        wt_on = bool(raw_wt_on and not self.is_muted())
        vc_on = self._voice_call_active if voice_call_active is None else bool(voice_call_active)

        if mas_last_active_ago_s is not None:
            mas_on = float(mas_last_active_ago_s) < MAS_FOREGROUND_WINDOW_SECONDS
        elif self._mas_last_active_mono > 0:
            mas_on = (now_m - self._mas_last_active_mono) < MAS_FOREGROUND_WINDOW_SECONDS
        else:
            mas_on = False

        if wt_on:
            winner = "WatchTogether_TV"
            reason = "active_watch_together"
        elif vc_on:
            winner = "VoiceCall"
            reason = "active_voice_call"
        elif mas_on:
            winner = "MAS_Foreground"
            reason = "mas_active_within_20s"
        elif speaker_requested:
            winner = "Speaker"
            reason = "speaker_proactive_idle"
        else:
            winner = "MAS_Foreground"
            reason = "default_idle"

        suppressed = [ch for ch in CHANNEL_PRIORITY_ORDER if ch != winner]
        return {
            "priority_order": list(CHANNEL_PRIORITY_ORDER),
            "winner": winner,
            "reason": reason,
            "suppressed": suppressed,
            "active": {
                "WatchTogether_TV": wt_on,
                "VoiceCall": vc_on,
                "MAS_Foreground": mas_on,
                "Speaker": speaker_requested,
            },
        }

    def can_channel_speak(
        self,
        channel: str,
        *,
        watch_together_active: Optional[bool] = None,
        voice_call_active: Optional[bool] = None,
        mas_last_active_ago_s: Optional[float] = None,
    ) -> Dict[str, Any]:
        arb = self.arbitrate_voice_channel(
            watch_together_active=watch_together_active,
            voice_call_active=voice_call_active,
            mas_last_active_ago_s=mas_last_active_ago_s,
            speaker_requested=(channel == "Speaker"),
        )
        allowed = (channel == arb["winner"])
        if channel == "WatchTogether_TV" and self.is_muted():
            allowed = False
            arb["reason"] = "quiet_mute_active"
        return {
            "channel": channel,
            "allowed": allowed,
            **arb,
        }

    def issue_browser_playback_command(self, command: str) -> Dict[str, Any]:
        """Queue `pause` or `play` for browser extension STRICTLY when Watch-Together is active."""
        cmd = str(command or "").strip().lower()
        if cmd not in ("pause", "play"):
            raise ValueError(f"Unsupported browser playback command: {command!r}")
        if self.active_session is None:
            self._pending_browser_command = None
            return {"accepted": False, "reason": "watch_together_not_active", "command": None}
        self._pending_browser_command = cmd
        self.active_session.is_paused = (cmd == "pause")
        return {"accepted": True, "command": cmd}

    def issue_mpv_playback_command(self, command: str) -> Dict[str, Any]:
        """Queue `pause` or `play` for mpv player STRICTLY when Watch-Together is active."""
        cmd = str(command or "").strip().lower()
        if cmd not in ("pause", "play"):
            raise ValueError(f"Unsupported mpv playback command: {command!r}")
        if self.active_session is None:
            self._pending_mpv_command = None
            return {"accepted": False, "reason": "watch_together_not_active", "command": None}
        self._pending_mpv_command = cmd
        self.active_session.is_paused = (cmd == "pause")
        self._schedule_ws_broadcast(
            "watch_together.playback_command",
            {"session_id": self.active_session.session_id, "target": "mpv", "command": cmd},
        )
        return {"accepted": True, "command": cmd}

    def acknowledge_remark(self, remark_id: str, *, client_id: str = "client", played: bool = True) -> Dict[str, Any]:
        rid = str(remark_id or "").strip()
        cid = str(client_id or "client").strip()[:32]
        if not rid:
            return {"accepted": False, "reason": "empty_remark_id"}
        matched = None
        for item in self._remark_history:
            if item.get("remark_id") == rid:
                acked = list(item.get("acked_by") or [])
                if cid and cid not in acked:
                    acked.append(cid)
                item["acked_by"] = acked
                item["played"] = bool(played)
                matched = item
                break
        if self._last_monika_remark and self._last_monika_remark.get("remark_id") == rid:
            acked = list(self._last_monika_remark.get("acked_by") or [])
            if cid and cid not in acked:
                acked.append(cid)
            self._last_monika_remark["acked_by"] = acked
            self._last_monika_remark["played"] = bool(played)
        return {"accepted": matched is not None, "remark_id": rid, "client_id": cid}

    def set_speech_state(self, speaking: bool, *, client_id: str = "mas") -> Dict[str, Any]:
        self._monika_speaking = bool(speaking)
        self._monika_speech_client = str(client_id or "mas")[:32] if speaking else None
        sid = self.active_session.session_id if self.active_session is not None else None
        self._schedule_ws_broadcast(
            "watch_together.speech_state",
            {"session_id": sid, "speaking": self._monika_speaking, "source_client": self._monika_speech_client},
        )
        return {"speaking": self._monika_speaking, "source_client": self._monika_speech_client, "session_id": sid}

    def detach_client(self, client_id: str = "mas", *, finish_session_flag: bool = False) -> Dict[str, Any]:
        cid = str(client_id or "mas").strip()[:32]
        sess = self.active_session
        if sess is None:
            return {"active": False, "detached": True, "client_id": cid}
        sess.attached_clients.discard(cid)
        if finish_session_flag:
            self.planner.reset_buffer(reason=f"detach_finish:{cid}")
            self._pending_browser_command = None
            self._pending_mpv_command = None
            self.active_session = None
            self.look_away = False
            self._muted_until_mono = 0.0
            self._monika_speaking = False
        self._schedule_ws_broadcast("watch_together.state", {"state": self.get_state()})
        return {"active": self.active_session is not None, "detached": True, "client_id": cid}

    @staticmethod
    def _clean_browser_title(raw_title: str) -> str:
        t = strip_mas_tags(str(raw_title or "")).strip()
        if not t:
            return ""
        t = re.sub(r"^\(\d+\)\s*", "", t)
        t = re.sub(r"\s*[-|]\s*YouTube\s*$", "", t, flags=re.IGNORECASE)
        return t.strip()[:200]

    @staticmethod
    def _youtube_video_id(url: str) -> str:
        if not url:
            return ""
        m = re.search(r"(?:[?&]v=|youtu\.be/|/shorts/|/live/)([A-Za-z0-9_-]{6,20})", url)
        return m.group(1) if m else ""

    async def ingest_browser_video_pulse(
        self,
        *,
        time_sec: float,
        duration_sec: float = 0.0,
        paused: bool = False,
        subtitles_text: str = "",
        title: str = "",
        url: str = "",
        domain: str = "",
        tab_id: Optional[int] = None,
        video_id: str = "",
    ) -> Dict[str, Any]:
        """Accept `<video>` time/DOM-subtitle pulse from browser extension only when Watch-Together is active."""
        del domain
        sess = self.active_session
        if sess is None:
            self._pending_browser_command = None
            return {"active": False, "accepted": False, "command": None}

        # Strict tab ownership: ignore stale paused background tab pulses when locked to another tab.
        if tab_id is not None:
            if sess.active_browser_tab_id is not None and tab_id != sess.active_browser_tab_id and bool(paused):
                return {"active": True, "accepted": False, "reason": "inactive_tab_paused", "command": None}
            sess.active_browser_tab_id = tab_id

        safe_url = self._sanitize_url(url)
        clean_title = self._clean_browser_title(title)
        prev_vid = sess.active_video_id or self._youtube_video_id(sess.stream_url or "")
        new_vid = (str(video_id or "").strip()[:32]) or self._youtube_video_id(safe_url or "")

        if new_vid and new_vid != prev_vid:
            # Switched to a different YouTube video (or upgraded from homepage URL): update URL and reset stale cues
            sess.stream_url = safe_url[:1000]
            sess.active_video_id = new_vid
            if prev_vid:
                sess.cues = []
                sess.recent_dom_cues = []
                sess.subtitle_source = "none"
                self.planner.reset_buffer(reason="video_changed")
            sess.title = clean_title or sess.title
            self._yt_subs_attempted.clear()
        else:
            if new_vid and not sess.active_video_id:
                sess.active_video_id = new_vid
            if safe_url and not sess.stream_url:
                sess.stream_url = safe_url[:1000]
            if clean_title and clean_title.lower() not in ("youtube", "видео", "новая вкладка"):
                if (not sess.title) or sess.title.lower() in ("видео в браузере", "видео", "киновечер") or (clean_title != sess.title and (not new_vid or new_vid == prev_vid)):
                    sess.title = clean_title

        is_yt_host = bool(safe_url and ("youtube.com/" in safe_url.lower() or "youtu.be/" in safe_url.lower()))
        if safe_url and ((not sess.cues) or sess.subtitle_source in ("none", "browser_dom")) and (not is_yt_host or bool(new_vid)):
            norm_url = safe_url.strip()
            if norm_url not in self._yt_subs_attempted and is_yt_host:
                self._yt_subs_attempted.add(norm_url)

                async def _bg_fetch_yt(target_sess: ActiveWatchSession, target_url: str, target_vid: str) -> None:
                    try:
                        res = await self.stt.resolve_subtitles(
                            media_id=target_url,
                            media_source=target_url,
                            title=target_sess.title,
                            audio_language=target_sess.audio_language,
                        )
                        cues_found = res.get("cues") or []
                        same_vid = (not target_vid) or (not target_sess.active_video_id) or (target_sess.active_video_id == target_vid)
                        if (
                            cues_found
                            and self.active_session is target_sess
                            and same_vid
                            and ((not target_sess.cues) or target_sess.subtitle_source in ("none", "browser_dom"))
                        ):
                            target_sess.cues = cues_found
                            target_sess.subtitle_source = str(res.get("source") or "youtube_subtitles")
                            self.planner.reset_buffer(reason="yt_subs_loaded")
                    except Exception as exc:
                        logger.debug("Background YouTube subs fetch skipped: %s", exc)

                t = asyncio.create_task(_bg_fetch_yt(sess, norm_url, new_vid))
                self._yt_subs_tasks.add(t)
                t.add_done_callback(self._yt_subs_tasks.discard)

        pos = max(0.0, float(time_sec or 0.0))
        if duration_sec and float(duration_sec) > 0.0:
            sess.duration_seconds = float(duration_sec)

        sub_clean = strip_mas_tags(str(subtitles_text or "")).strip()[:400]
        if sub_clean and ((not sess.cues) or sess.subtitle_source in ("none", "browser_dom")):
            norm_key = re.sub(r"\s+", " ", sub_clean).strip().lower()
            sess.recent_dom_cues = [(t_key, t_pos) for t_key, t_pos in sess.recent_dom_cues if abs(pos - t_pos) <= 15.0]
            already_seen = any(t_key == norm_key for t_key, _ in sess.recent_dom_cues)
            if not already_seen:
                sess.recent_dom_cues.append((norm_key, pos))
                sess.cues.append(
                    SubtitleCue(
                        index=len(sess.cues) + 1,
                        start_sec=max(0.0, pos - 2.0),
                        end_sec=pos + 8.0,
                        text=sub_clean,
                    )
                )
                sess.subtitle_source = "browser_dom"

        pos_res = await self.update_position(pos, is_paused=bool(paused))
        cmd, self._pending_browser_command = self._pending_browser_command, None
        return {
            "active": True,
            "accepted": True,
            "command": cmd,
            **pos_res,
        }

    # --- Settings, Mute & Privacy -------------------------------------

    def _remember_remark(self, remark: Dict[str, Any], *, is_18_plus: Optional[bool] = None) -> int:
        raw_audio_b64 = remark.get("audio_b64")
        rid = str(remark.get("remark_id") or "").strip() or uuid.uuid4().hex[:12]
        is_18 = bool(self.active_session.is_18_plus) if is_18_plus is None and self.active_session else bool(is_18_plus)
        if rid and isinstance(raw_audio_b64, str) and raw_audio_b64:
            try:
                import base64 as _b64

                self._store_remark_audio(rid, _b64.b64decode(raw_audio_b64), is_18_plus=is_18)
            except Exception:
                pass
        clean = {k: v for k, v in dict(remark or {}).items() if k != "audio_b64"}
        clean["remark_id"] = rid
        clean["is_18_plus"] = is_18
        if rid in self._remark_audio_cache:
            clean["tts_ready"] = True
            clean["audio_url"] = f"/api/watch/remarks/{rid}/audio.wav"
        self._remark_seq += 1
        clean["seq"] = self._remark_seq
        self._last_monika_remark = clean
        self._remark_history.append(clean)
        if len(self._remark_history) > 12:
            self._remark_history = self._remark_history[-12:]
        return self._remark_seq

    def is_muted(self) -> bool:
        return self._now_fn() < self._muted_until_mono

    def mute_remaining_seconds(self) -> float:
        return round(max(0.0, self._muted_until_mono - self._now_fn()), 1)

    def mute_for(self, minutes: float = 10.0) -> Dict[str, Any]:
        mins = max(0.0, float(minutes))
        if mins <= 0.0:
            self._muted_until_mono = 0.0
        else:
            self._muted_until_mono = self._now_fn() + mins * 60.0
            if self.active_session is not None:
                self.planner.reset_buffer(reason="quiet_mute")
        if self.active_session is not None:
            log_action("watch_together", "watch.quiet", actor="player", details={"minutes": mins})
        self._schedule_ws_broadcast("watch_together.state", {"state": self.get_state()})
        return {
            "muted": self.is_muted(),
            "remaining_seconds": self.mute_remaining_seconds(),
        }

    def set_look_away(self, enabled: bool) -> Dict[str, Any]:
        self.look_away = bool(enabled)
        if self.look_away:
            self.planner.reset_buffer(reason="look_away")
        log_action("watch_together", "watch.look_away", actor="player", details={"look_away": self.look_away})
        self._schedule_ws_broadcast("watch_together.state", {"state": self.get_state()})
        return {"look_away": self.look_away}

    def update_settings(
        self,
        *,
        preset: Optional[str] = None,
        mood: Optional[str] = None,
        auto_pause_on_dialogue: Optional[bool] = None,
        ambilight_enabled: Optional[bool] = None,
    ) -> Dict[str, Any]:
        if preset is not None:
            if preset not in WATCH_PRESETS:
                raise ValueError(f"Unsupported preset {preset!r}; expected one of {WATCH_PRESETS}")
            self.preset = preset
            if self.active_session is not None:
                self.active_session.preset = preset
        if mood is not None:
            normalized_mood = _MOOD_ALIASES.get(str(mood).strip().lower(), mood)
            if normalized_mood not in WATCH_MOODS:
                raise ValueError(f"Unsupported mood {mood!r}; expected one of {WATCH_MOODS}")
            self.mood = normalized_mood
            if self.active_session is not None:
                self.active_session.mood = normalized_mood
        if auto_pause_on_dialogue is not None:
            self.auto_pause_on_dialogue = bool(auto_pause_on_dialogue)
        if ambilight_enabled is not None:
            self.ambilight_enabled = bool(ambilight_enabled)
        return self.get_state()

    def _is_guest_mode(self) -> bool:
        ps = self.privacy_state
        if ps is None:
            return False
        return bool(ps.is_guest_mode() if hasattr(ps, "is_guest_mode") else getattr(ps, "guest_mode", False))

    # --- Session Lifecycle --------------------------------------------

    async def start_session(
        self,
        *,
        title: str,
        media_key: Optional[str] = None,
        media_type: str = "video",
        source: str = "dashboard",
        genre: str = "",
        preset: Optional[str] = None,
        mood: Optional[str] = None,
        duration_seconds: float = 0.0,
        position_seconds: float = 0.0,
        audio_language: str = "ru",
        subtitles_srt: Optional[str] = None,
        is_season_finale: bool = False,
        is_18_plus: bool = False,
        series_key: Optional[str] = None,
        series_title: Optional[str] = None,
        season_number: Optional[int] = None,
        episode_number: Optional[int] = None,
        poster_url: Optional[str] = None,
        stream_url: Optional[str] = None,
        jellyfin_session_id: Optional[str] = None,
        jellyfin_item_id: Optional[str] = None,
        playback_owner_client: Optional[str] = None,
        audio_output_target: str = "mas",
        conflict_policy: str = "replace",
        background_plan: bool = False,
    ) -> Dict[str, Any]:
        await self.initialize()
        if str(conflict_policy or "replace").strip().lower() == "reject_if_active" and self.active_session is not None:
            raise WatchConflictError(f"Watch session already active: {self.active_session.session_id}")
        if preset is not None:
            self.update_settings(preset=preset)
        if mood is not None:
            self.update_settings(mood=mood)

        # Reset transient privacy/mute flags from any previous session
        self.look_away = False
        self._muted_until_mono = 0.0
        self._monika_speaking = False
        self._pending_browser_command = None
        self._pending_mpv_command = None
        self._yt_subs_attempted.clear()

        safe_poster = self._sanitize_url(poster_url)
        safe_stream = self._sanitize_url(stream_url)
        clean_title = strip_mas_tags(str(title or "Видео")).strip() or "Видео"
        mkey = (media_key or f"{source}:{re.sub(r'\\s+', '_', clean_title.lower())[:48]}").strip()
        cues = parse_srt(subtitles_srt) if subtitles_srt else []
        sub_source = "inline_srt" if cues else "none"
        requires_live = False

        now_m = self._now_fn()
        owner_client = (playback_owner_client or source or "unknown").strip()[:32]
        self._remark_history.clear()
        self._last_monika_remark = None
        self._last_visual_context = ""
        self.active_session = ActiveWatchSession(
            media_key=mkey,
            title=clean_title,
            media_type=media_type,
            source=source,
            playback_owner_client=owner_client,
            audio_output_target=str(audio_output_target or "mas").strip()[:32],
            preset=self.preset,
            mood=self.mood,
            genre=genre,
            audio_language=audio_language,
            duration_seconds=float(duration_seconds or 0.0),
            position_seconds=float(position_seconds or 0.0),
            is_season_finale=bool(is_season_finale),
            is_18_plus=bool(is_18_plus),
            series_key=series_key,
            series_title=series_title,
            season_number=season_number,
            episode_number=episode_number,
            poster_url=safe_poster,
            stream_url=safe_stream,
            jellyfin_session_id=jellyfin_session_id,
            jellyfin_item_id=jellyfin_item_id,
            subtitle_source=sub_source,
            requires_live_loopback=requires_live,
            cues=cues,
            attached_clients={owner_client} if owner_client else set(),
            started_at_mono=now_m,
            last_activity_mono=now_m,
            planning_pending=bool(background_plan),
        )
        sess = self.active_session

        async def _resolve_and_plan() -> Dict[str, Any]:
            try:
                if not sess.cues:
                    resolved = await self.stt.resolve_subtitles(
                        media_id=jellyfin_item_id or safe_stream or mkey,
                        media_source=safe_stream,
                        title=clean_title,
                        audio_language=audio_language,
                        window_start_sec=position_seconds,
                        window_end_sec=position_seconds + self.planner.window_seconds,
                        item_type="Episode" if media_type in ("series", "episode", "anime") else "Movie",
                        season=season_number,
                        episode=episode_number,
                    )
                    sess.cues = resolved.get("cues") or []
                    sess.subtitle_source = str(resolved.get("source") or "none")
                    sess.requires_live_loopback = bool(resolved.get("requires_live_loopback", False))
                self.planner.on_position_update(mkey, position_seconds)
                p_res = await self.planner.plan_window(
                    media_key=mkey,
                    cues=sess.cues,
                    current_time_sec=position_seconds,
                    title=clean_title,
                    genre=genre,
                    preset=self.preset,
                    mood=self.mood,
                    is_18_plus=bool(is_18_plus),
                    guest_mode=self._is_guest_mode(),
                    visual_context=self._last_visual_context,
                    subtitle_source=sess.subtitle_source,
                    on_tts_ready=self._on_planned_tts_ready,
                )
                return p_res
            finally:
                sess.planning_pending = False
                self._schedule_ws_broadcast("watch_together.state", {"state": self.get_state()})

        if background_plan:
            task = asyncio.create_task(_resolve_and_plan())
            self._bg_plan_tasks.add(task)
            task.add_done_callback(self._bg_plan_tasks.discard)
            plan_res: Dict[str, Any] = {"planned": False, "reason": "background_pending", "remarks": []}
            log_action(
                "watch_together",
                "watch.start",
                actor="player",
                details={"source": source, "media_type": media_type, "preset": self.preset, "background": True},
            )
            self._schedule_ws_broadcast("watch_together.state", {"state": self.get_state()})
            return {"status": "ok", "state": self.get_state(), "plan": plan_res}

        plan_res = await _resolve_and_plan()
        # Never log spicy/18+ title in actions.log
        log_action(
            "watch_together",
            "watch.start",
            actor="player",
            details={"source": source, "media_type": media_type, "preset": self.preset, "subtitle_source": sess.subtitle_source},
        )
        return {
            "status": "ok",
            "state": self.get_state(),
            "plan": plan_res,
        }

    async def start_from_jellyfin_session(self, jf_session: Optional[JellyfinSession] = None) -> Dict[str, Any]:
        sess = jf_session or await self.jellyfin.poll_active_session()
        if sess is None:
            return {"status": "no_session", "state": self.get_state()}

        mtype = "episode" if sess.item_type.lower() == "episode" else "movie"
        s_key = None
        if sess.series_name:
            s_key = f"series:{re.sub(r'\\s+', '_', sess.series_name.strip().lower())[:48]}"

        resolved = await self.stt.resolve_subtitles(
            media_id=sess.item_id,
            title=sess.series_name or sess.title,
            audio_language=sess.audio_language,
            window_start_sec=sess.position_seconds,
            window_end_sec=sess.position_seconds + self.planner.window_seconds,
            session=sess,
            item_type=sess.item_type,
            season=sess.season_number,
            episode=sess.episode_number,
        )
        cues = resolved.get("cues") or []
        srt_text = resolved.get("srt_text") or None
        res = await self.start_session(
            title=sess.title,
            media_key=sess.media_key,
            media_type=mtype,
            source="jellyfin",
            genre=", ".join(sess.genres),
            duration_seconds=sess.runtime_seconds,
            position_seconds=sess.position_seconds,
            audio_language=sess.audio_language,
            subtitles_srt=srt_text,
            is_18_plus=sess.is_18_plus,
            series_key=s_key,
            series_title=sess.series_name,
            season_number=sess.season_number,
            episode_number=sess.episode_number,
            poster_url=sess.poster_url,
            stream_url=sess.stream_url,
            jellyfin_session_id=sess.session_id,
            jellyfin_item_id=sess.item_id,
        )
        if self.active_session is not None and not cues:
            self.active_session.subtitle_source = str(resolved.get("source") or "none")
            self.active_session.requires_live_loopback = bool(resolved.get("requires_live_loopback", False))
        return res

    def _on_planned_tts_ready(self, rem: Any) -> None:
        rid = str(getattr(rem, "remark_id", "") or "").strip()
        audio = getattr(rem, "audio_bytes", None)
        if not rid or not audio:
            return
        is_18 = bool(self.active_session.is_18_plus) if self.active_session else False
        if not self._store_remark_audio(rid, audio, is_18_plus=is_18):
            return
        audio_url = f"/api/watch/remarks/{rid}/audio.wav"
        for item in self._remark_history:
            if item.get("remark_id") == rid:
                item["tts_ready"] = True
                item["audio_url"] = audio_url
                item["delivery_mode"] = "voice_and_text"
                break
        if self._last_monika_remark and self._last_monika_remark.get("remark_id") == rid:
            self._last_monika_remark["tts_ready"] = True
            self._last_monika_remark["audio_url"] = audio_url
            self._last_monika_remark["delivery_mode"] = "voice_and_text"
        self._schedule_ws_broadcast(
            "watch_together.remark_audio",
            {"remark_id": rid, "audio_url": audio_url},
        )

    async def update_position(
        self,
        position_seconds: Optional[float] = None,
        *,
        is_paused: Optional[bool] = None,
        subtitles_srt: Optional[str] = None,
        cues: Optional[List[SubtitleCue]] = None,
        visual_context: Optional[str] = None,
    ) -> Dict[str, Any]:
        await self.initialize()
        sess = self.active_session
        if sess is None:
            return {"status": "idle", "due_remarks": []}

        sess.last_activity_mono = self._now_fn()
        sess.stale_auto_paused = False
        if is_paused is not None:
            sess.is_paused = bool(is_paused)
        if visual_context is not None:
            self._last_visual_context = strip_mas_tags(str(visual_context or "")).strip()[:1000]
        if cues is not None:
            sess.cues = list(cues)
        elif subtitles_srt:
            sess.cues = parse_srt(subtitles_srt)

        # Visual-only updates (position_seconds=None) must never roll back the timer or trigger seek_reset.
        if position_seconds is None:
            return {
                "status": "ok",
                "position_seconds": sess.position_seconds,
                "is_paused": sess.is_paused,
                "seek_event": {"event": "visual_update", "delta_sec": 0.0, "buffer_reset": False},
                "plan": {"planned": False, "reason": "visual_only"},
                "due_remarks": [],
                "muted": self.is_muted(),
            }

        pos = max(0.0, float(position_seconds))
        sess.position_seconds = pos

        seek_event = self.planner.on_position_update(sess.media_key, pos)
        plan_res = await self.planner.plan_window(
            media_key=sess.media_key,
            cues=sess.cues,
            current_time_sec=pos,
            title=sess.title,
            genre=sess.genre,
            preset=sess.preset,
            mood=sess.mood,
            is_18_plus=sess.is_18_plus,
            guest_mode=self._is_guest_mode(),
            visual_context=self._last_visual_context,
            subtitle_source=sess.subtitle_source,
            on_tts_ready=self._on_planned_tts_ready,
        )
        due = [] if self.look_away else self.planner.poll_due_remarks(
            pos,
            is_muted=self.is_muted(),
            is_paused=sess.is_paused,
            preset=sess.preset,
            include_audio=True,
        )
        for rem in due:
            self._remember_remark(rem, is_18_plus=sess.is_18_plus)
            sess.reactions.append(rem["text"])
            if not (sess.is_18_plus and self._is_guest_mode()):
                ws_rem = {k: v for k, v in rem.items() if k != "audio_b64"}
                if rem.get("remark_id") in self._remark_audio_cache:
                    ws_rem["audio_url"] = f"/api/watch/remarks/{rem['remark_id']}/audio.wav"
                ws_rem["seq"] = self._remark_seq
                self._schedule_ws_broadcast("watch_together.remark", {"session_id": sess.session_id, "remark": ws_rem})

        if pos >= 10.0:
            await self.shared_store.save_bookmark(
                media_key=sess.media_key,
                title=sess.title,
                position_seconds=pos,
                runtime_seconds=sess.duration_seconds,
                media_type=sess.media_type,
                series_key=sess.series_key,
                season_number=sess.season_number,
                episode_number=sess.episode_number,
                poster_url=sess.poster_url,
                source=sess.source,
            )

        return {
            "status": "ok",
            "position_seconds": pos,
            "is_paused": sess.is_paused,
            "seek_event": seek_event,
            "plan": plan_res,
            "due_remarks": due,
            "muted": self.is_muted(),
        }

    async def discuss_now(
        self,
        *,
        user_message: Optional[str] = None,
        current_time_sec: Optional[float] = None,
        visual_context: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Handle `⚡ Обсуди этот момент!` or player speaking mid-watch.
        Auto-pauses Jellyfin player if `auto_pause_on_dialogue=True` and player initiated dialogue.
        Strictly enforces anti-spoiler barrier `<= current_time_sec`.
        """
        await self.initialize()
        sess = self.active_session
        guest_on = self._is_guest_mode()
        cur_t = float(current_time_sec if current_time_sec is not None else (sess.position_seconds if sess else 0.0))
        if sess is not None:
            sess.last_activity_mono = self._now_fn()
        auto_paused = False

        if user_message and self.auto_pause_on_dialogue and sess is not None:
            if sess.jellyfin_session_id and not sess.is_paused:
                auto_paused = await self.jellyfin.pause(sess.jellyfin_session_id)
                if auto_paused:
                    sess.is_paused = True
            elif not sess.jellyfin_session_id and sess.source in ("browser", "youtube") and not sess.is_paused:
                self._pending_browser_command = "pause"
                sess.is_paused = True
                auto_paused = True
                self._schedule_ws_broadcast(
                    "watch_together.playback_command",
                    {"session_id": sess.session_id, "target": "browser", "command": "pause"},
                )
            elif not sess.jellyfin_session_id and sess.source == "mpv" and not sess.is_paused:
                self._pending_mpv_command = "pause"
                sess.is_paused = True
                auto_paused = True
                self._schedule_ws_broadcast(
                    "watch_together.playback_command",
                    {"session_id": sess.session_id, "target": "mpv", "command": "pause"},
                )

        utterance_info = None
        if user_message:
            utterance_info = await self.shared_store.process_watch_utterance(user_message)

        safe_ctx = self.planner.build_spoiler_safe_context(sess.cues if sess else [], cur_t)
        eff_visual = (visual_context if visual_context is not None else self._last_visual_context) or ""
        reply_text = ""
        if self.llm_client is not None and hasattr(self.llm_client, "generate"):
            hidden_18 = bool(sess and sess.is_18_plus and guest_on)
            safe_title = (
                "[Скрыто в гостевом режиме]"
                if hidden_18
                else fence_external_data(
                    strip_mas_tags(sess.title if sess else "видео"),
                    tier=TrustTier.TIER_C_UNTRUSTED,
                    source="watch_title",
                    max_chars=180,
                ).text
            )
            fenced_ctx = (
                "скрыто (гостевой режим)"
                if hidden_18
                else fence_external_data(
                    strip_mas_tags(safe_ctx),
                    tier=TrustTier.TIER_C_UNTRUSTED,
                    source="watch_subtitles",
                    max_chars=1200,
                ).text
            )
            fenced_vis = (
                fence_external_data(
                    strip_mas_tags(eff_visual),
                    tier=TrustTier.TIER_C_UNTRUSTED,
                    source="watch_visual",
                    max_chars=400,
                ).text
                if (eff_visual and not hidden_18)
                else ""
            )
            fenced_user = (
                fence_external_data(
                    strip_mas_tags(user_message),
                    tier=TrustTier.TIER_C_UNTRUSTED,
                    source="watch_user_message",
                    max_chars=600,
                ).text
                if user_message
                else ""
            )
            grounding_rule = (
                "Опирайся строго на название, субтитры и визуальную деталь выше; не придумывай факты, длительность или имена, которых там нет. "
                "Избегай пустых штампов вроде «Как уютно смотреть это вместе!» — откликнись по сути темы/момента."
            )
            prompt = (
                f"Ты Моника, вы смотрите:\n{safe_title}\n"
                f"(таймкод {cur_t:.0f}с, настроение: {self.mood}).\n"
                f"Отвечай СТРОГО опираясь на увиденное до {cur_t:.0f}с (без спойлеров!).\n"
                f"{grounding_rule}\n"
                f"{'Строго без 18+ намёков (гостевой режим!).' if guest_on else ''}\n"
                f"Контекст субтитров до момента:\n{fenced_ctx or 'нет субтитров'}\n"
                f"{f'Визуальная деталь:\n{fenced_vis}' if fenced_vis else ''}\n"
                f"{f'Игрок сказал:\n{fenced_user}' if fenced_user else 'Игрок нажал кнопку «Обсуди этот момент»!'}\n"
                f"Дай одну живую тёплую реплику (строго 1 короткое предложение, до 125 символов — чтобы озвучка не задерживалась).\n"
                'Верни ТОЛЬКО валидный JSON: {"text": "...", "emotion": "smile|happy|laugh|curious|thinking|surprise|worry|smug|blush|playful|gaze|serious"}'
            )
            raw_reply = ""
            try:
                raw_reply = str(
                    await self.llm_client.generate(
                        [{"role": "user", "content": prompt}],
                        max_tokens=160,
                        channel="watch_together",
                    )
                    or ""
                ).strip()
            except Exception as exc:
                logger.warning("Watch discuss LLM error: %s", exc)
            parsed_text, parsed_emotion = self.planner._parse_companion_reply(raw_reply)
            reply_text = parsed_text or raw_reply
        else:
            parsed_emotion = "smile"

        reply_text = strip_mas_tags(reply_text).strip()
        if len(reply_text) > 135:
            first_sent = re.split(r"(?<=[.!?…])\s+", reply_text, maxsplit=1)[0].strip()
            if len(first_sent) >= 25 and len(first_sent) <= 135:
                reply_text = first_sent
        if not reply_text:
            reply_text = (
                "Ого, какой момент! Мне нравится, как тут выстроена сцена~"
                if not user_message
                else "Хм, интересное замечание! Давай посмотрим, к чему это приведёт дальше."
            )

        sem_em = infer_watch_emotion(reply_text, default=parsed_emotion)
        last_expr = str((self._last_monika_remark or {}).get("expression") or "")
        expr_hint = pick_varied_mas_expression(sem_em, last_expr)
        rid = uuid.uuid4().hex[:12]
        tts_ready = False
        audio_url: Optional[str] = None
        if self.voice_service is not None and hasattr(self.voice_service, "synthesize_with_meta") and not self.is_muted() and not self.look_away:
            # Non-blocking TTS: return text immediately so `Обсудить` never stalls 16-28s waiting for GPU queue;
            # synthesize in background and store in `_remark_audio_cache` for client playback.
            is_18 = bool(sess.is_18_plus) if sess else False

            self._pending_remark_tts.add(rid)

            async def _bg_discuss_tts(target_rid: str, target_text: str, target_em: str, target_18: bool) -> None:
                try:
                    tts_res = await asyncio.wait_for(
                        self.voice_service.synthesize_with_meta(text=target_text, emotion=target_em, force=False),
                        timeout=40.0,
                    )
                    if isinstance(tts_res, dict) and not tts_res.get("skipped") and tts_res.get("audio"):
                        if self._store_remark_audio(target_rid, tts_res["audio"], is_18_plus=target_18):
                            for item in self._remark_history:
                                if item.get("remark_id") == target_rid:
                                    item["tts_ready"] = True
                                    item["audio_url"] = f"/api/watch/remarks/{target_rid}/audio.wav"
                                    item["delivery_mode"] = "voice_and_text"
                                    break
                            if self._last_monika_remark and self._last_monika_remark.get("remark_id") == target_rid:
                                self._last_monika_remark["tts_ready"] = True
                                self._last_monika_remark["audio_url"] = f"/api/watch/remarks/{target_rid}/audio.wav"
                                self._last_monika_remark["delivery_mode"] = "voice_and_text"
                            self._schedule_ws_broadcast(
                                "watch_together.remark_audio",
                                {"remark_id": target_rid, "audio_url": f"/api/watch/remarks/{target_rid}/audio.wav"},
                            )
                except Exception as exc:
                    logger.debug("discuss_now background TTS skipped: %s", exc)
                finally:
                    self._pending_remark_tts.discard(target_rid)

            try:
                t_tts = asyncio.create_task(_bg_discuss_tts(rid, reply_text, sem_em, is_18))
                self._bg_plan_tasks.add(t_tts)
                t_tts.add_done_callback(self._bg_plan_tasks.discard)
            except RuntimeError:
                self._pending_remark_tts.discard(rid)

        if sess is not None:
            sess.reactions.append(reply_text)
        remark_obj = {
            "remark_id": rid,
            "text": reply_text,
            "emotion": sem_em,
            "expression": expr_hint,
            "expression_hint": expr_hint,
            "semantic_emotion": sem_em,
            "intensity": _emotion_intensity(sem_em),
            "gaze_target": "player" if user_message else _default_gaze_target(sem_em),
            "speech_mode": "discuss",
            "target_time_sec": cur_t,
            "tts_ready": tts_ready,
            "audio_url": audio_url,
            "delivery_mode": "voice_and_text" if tts_ready else "text_only",
        }
        remark_seq = self._remember_remark(remark_obj, is_18_plus=bool(sess and sess.is_18_plus))
        self._schedule_ws_broadcast(
            "watch_together.remark",
            {"session_id": sess.session_id if sess else None, "remark": dict(self._last_monika_remark or {})},
        )

        return {
            "status": "ok",
            "remark_id": rid,
            "reply": reply_text,
            "emotion": sem_em,
            "expression": expr_hint,
            "expression_hint": expr_hint,
            "semantic_emotion": sem_em,
            "intensity": _emotion_intensity(sem_em),
            "gaze_target": remark_obj["gaze_target"],
            "speech_mode": "discuss",
            "tts_ready": tts_ready,
            "audio_url": audio_url,
            "auto_paused": auto_paused,
            "spoiler_barrier_sec": cur_t,
            "utterance_info": utterance_info,
            "remark_seq": remark_seq,
        }

    async def finish_session(
        self,
        *,
        user_rating: Optional[float] = None,
        monika_rating: Optional[float] = None,
        summary: str = "",
        theories: Optional[List[Dict[str, Any]]] = None,
        recommended_by: str = "player",
        tease_note: Optional[str] = None,
        explicit_remember: bool = False,
        watched_seconds: Optional[float] = None,
        duration_seconds: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Finish active session, run credits discussion rule, record `SharedExperience` + diary export."""
        await self.initialize()
        sess = self.active_session
        if sess is None:
            return {"status": "no_active_session"}

        dur = float(duration_seconds if duration_seconds is not None else sess.duration_seconds)
        watched = float(watched_seconds if watched_seconds is not None else sess.position_seconds)
        genres = [g.strip() for g in re.split(r"[,;]+", sess.genre or "") if g.strip()]

        credits_mode = should_trigger_credits_discussion(
            sess.media_type,
            max(dur, watched),
            is_season_finale=sess.is_season_finale,
        )
        record_res = await self.shared_store.record_experience(
            media_key=sess.media_key,
            title=sess.title,
            media_type=sess.media_type,
            source=sess.source,
            duration_seconds=dur,
            watched_seconds=watched,
            user_rating=user_rating,
            monika_rating=monika_rating,
            summary=summary,
            reactions=sess.reactions[-8:],
            theories=theories,
            recommended_by=recommended_by,
            poster_url=sess.poster_url,
            genres=genres,
            is_18_plus=sess.is_18_plus,
            tease_note=tease_note,
            is_season_finale=sess.is_season_finale,
            explicit_remember=explicit_remember,
            privacy_state=self.privacy_state,
        )

        self.planner.reset_buffer(reason="session_finished")
        self._pending_browser_command = None
        self._pending_mpv_command = None
        self.active_session = None
        self.look_away = False
        self._muted_until_mono = 0.0
        self._monika_speaking = False
        self._schedule_ws_broadcast("watch_together.state", {"state": self.get_state()})

        return {
            "status": "ok",
            "credits_discussion": credits_mode,
            "experience": record_res,
        }

    def get_state(self) -> Dict[str, Any]:
        """Return live state snapshot (aligned with WS `watch_together.state` contract)."""
        sess = self.active_session
        guest_on = self._is_guest_mode()
        if sess is not None and not sess.is_paused and (self._now_fn() - sess.last_activity_mono) > self.heartbeat_ttl_seconds:
            sess.is_paused = True
            sess.stale_auto_paused = True
        arb = self.arbitrate_voice_channel()

        def _redact_remark_if_guest(r: Dict[str, Any]) -> Dict[str, Any]:
            copy_r = dict(r)
            if guest_on and (copy_r.get("is_18_plus") or (sess is not None and sess.is_18_plus)):
                copy_r["text"] = "[Скрыто в гостевом режиме]"
                copy_r["audio_url"] = None
                copy_r["tts_ready"] = False
            return copy_r

        red_last = _redact_remark_if_guest(self._last_monika_remark) if self._last_monika_remark else None
        red_history = [_redact_remark_if_guest(r) for r in self._remark_history[-8:]]
        hide_18 = bool(sess and sess.is_18_plus and guest_on)
        return {
            "active": sess is not None,
            "session_id": sess.session_id if sess is not None else None,
            "preset": self.preset,
            "mood": self.mood,
            "muted": self.is_muted(),
            "mute_remaining_seconds": self.mute_remaining_seconds(),
            "look_away": self.look_away,
            "auto_pause_on_dialogue": self.auto_pause_on_dialogue,
            "ambilight_enabled": self.ambilight_enabled,
            "monika_speaking": self._monika_speaking,
            "guest_mode": guest_on,
            "channel_arbitration": arb,
            "last_remark": red_last,
            "remark_seq": self._remark_seq,
            "recent_remarks": red_history,
            "session": (
                {
                    "session_id": sess.session_id,
                    "playback_owner_client": sess.playback_owner_client,
                    "audio_output_target": sess.audio_output_target,
                    "media_key": "redacted:18plus" if hide_18 else sess.media_key,
                    "title": "[Скрыто в гостевом режиме]" if hide_18 else sess.title,
                    "media_type": "redacted" if hide_18 else sess.media_type,
                    "source": sess.source,
                    "active_video_id": sess.active_video_id or None,
                    "active_browser_tab_id": sess.active_browser_tab_id,
                    "genre": "" if hide_18 else sess.genre,
                    "position_seconds": round(sess.position_seconds, 2),
                    "duration_seconds": round(sess.duration_seconds, 2),
                    "is_paused": sess.is_paused,
                    "stale_auto_paused": sess.stale_auto_paused,
                    "planning_pending": sess.planning_pending,
                    "audio_language": sess.audio_language,
                    "subtitle_source": sess.subtitle_source,
                    "requires_live_loopback": sess.requires_live_loopback,
                    "cues_count": len(sess.cues),
                    "poster_url": None if hide_18 else sess.poster_url,
                    "stream_url": None if hide_18 else sess.stream_url,
                    "jellyfin_session_id": sess.jellyfin_session_id,
                    "is_18_plus": sess.is_18_plus,
                }
                if sess is not None
                else None
            ),
        }


__all__ = [
    "ActiveWatchSession",
    "CHANNEL_PRIORITY_ORDER",
    "MAS_FOREGROUND_WINDOW_SECONDS",
    "WATCH_MOODS",
    "WATCH_PRESETS",
    "WatchTogetherService",
]
