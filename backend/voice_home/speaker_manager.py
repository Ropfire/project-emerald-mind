"""SpeakerManager: multi-room Yandex Station control, MP3 clip signing, volume/music safety, and channel arbitration."""
from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from datetime import datetime, timezone
import hashlib
import hmac
import inspect
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple
import uuid

from backend.security.action_log import log_action
from backend.voice.service import strip_mas_tags

logger = logging.getLogger("monika.voice_home.speaker")

CHANNEL_PRIORITY_ORDER: Tuple[str, ...] = ("WatchTogether_TV", "VoiceCall", "MAS_Foreground", "Speaker")
MAS_FOREGROUND_WINDOW_SECONDS = 20.0
MUSIC_MODES: Tuple[str, ...] = ("pause_and_resume", "wait_silence", "urgent_only")
DEFAULT_CLIP_TTL_SECONDS = 90
_CLIP_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{4,64}$")


class SpeakerClipAuthError(RuntimeError):
    """Raised when speaker clip signing secret is missing or verification fails."""


def _clamp_vol(val: Any, default: float = 0.5) -> float:
    try:
        v = float(val)
    except (TypeError, ValueError):
        return default
    return max(0.0, min(1.0, round(v, 2)))


class SpeakerManager:
    """
    Coordinates smart-speaker voice output for Monika:
    - Master switch (`voice_home.enabled`)
    - Multi-room speakers & scenario bindings
    - Pre-generated & live Qwen3-TTS MP3 clips with HMAC-SHA256 TTL=90s URLs (fail-closed)
    - Delay compensation (pre-gen 1-2m ahead -> fast RTX 3060 -> Alice <=2.8s / bridge+async -> MAS/TG)
    - Smart volume restore in `finally` & music handling (`pause_and_resume` | `wait_silence` | `urgent_only`)
    - One-voice arbitration (`WatchTogether_TV > VoiceCall > MAS_Foreground < 20s > Speaker`)
    """

    def __init__(
        self,
        *,
        enabled: bool = True,
        smarthome_service: Optional[Any] = None,
        voice_service: Optional[Any] = None,
        privacy_state: Optional[Any] = None,
        watch_together_service: Optional[Any] = None,
        telegram_bridge: Optional[Any] = None,
        notification_router: Optional[Any] = None,
        perception_provider: Optional[Callable[[], Any]] = None,
        mas_last_active_provider: Optional[Callable[[], Optional[float]]] = None,
        voice_call_active_provider: Optional[Callable[[], bool]] = None,
        milestone_engine: Optional[Any] = None,
        public_base_url: Optional[str] = None,
        clip_signing_secret: Optional[str] = None,
        clip_ttl_seconds: int = DEFAULT_CLIP_TTL_SECONDS,
        music_mode: str = "pause_and_resume",
        whisper_enabled: bool = True,
        room_audio_on_speaker: bool = False,
        follow_active_room: bool = True,
        state_file: Optional[str | Path] = None,
        now_mono_fn: Optional[Callable[[], float]] = None,
        now_epoch_fn: Optional[Callable[[], float]] = None,
        max_clips: int = 64,
    ) -> None:
        self.smarthome_service = smarthome_service
        self.voice_service = voice_service
        self.privacy_state = privacy_state
        self.watch_together_service = watch_together_service
        self.telegram_bridge = telegram_bridge
        self.notification_router = notification_router
        self.perception_provider = perception_provider
        self.mas_last_active_provider = mas_last_active_provider
        self.voice_call_active_provider = voice_call_active_provider
        self.milestone_engine = milestone_engine

        self._public_base_url = (public_base_url or os.getenv("MONIKA_PUBLIC_BASE_URL", "")).strip().rstrip("/")
        self._clip_signing_secret = (clip_signing_secret or "").strip()
        self.clip_ttl_seconds = max(5, min(300, int(clip_ttl_seconds)))
        self._now_mono_fn = now_mono_fn or time.monotonic
        self._now_epoch_fn = now_epoch_fn or time.time
        self._max_clips = max(8, int(max_clips))

        self.enabled: bool = bool(enabled)
        self.music_mode: str = music_mode if music_mode in MUSIC_MODES else "pause_and_resume"
        self.whisper_enabled: bool = bool(whisper_enabled)
        self.room_audio_on_speaker: bool = bool(room_audio_on_speaker)
        self.follow_active_room: bool = bool(follow_active_room)
        self.day_volume: float = 0.55
        self.night_volume: float = 0.25

        self.speakers: Dict[str, Dict[str, Any]] = {}
        self.active_speaker_id: Optional[str] = None
        self.scenario_speaker_map: Dict[str, str] = {}

        self._clips: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self._pregen_clips: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self._logs: Deque[Dict[str, Any]] = deque(maxlen=100)
        self._bg_tasks: set[asyncio.Task] = set()
        self._voice_call_active: bool = False
        self._mas_last_active_mono: float = 0.0

        self._state_file = Path(state_file) if state_file else None
        if self._state_file is not None:
            self._load_state()

    # --- Persistence ---------------------------------------------------

    def _load_state(self) -> None:
        if self._state_file is None or not self._state_file.is_file():
            return
        try:
            data = json.loads(self._state_file.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
            if isinstance(data.get("enabled"), bool):
                self.enabled = data["enabled"]
            if data.get("music_mode") in MUSIC_MODES:
                self.music_mode = str(data["music_mode"])
            if isinstance(data.get("whisper_enabled"), bool):
                self.whisper_enabled = data["whisper_enabled"]
            if isinstance(data.get("room_audio_on_speaker"), bool):
                self.room_audio_on_speaker = data["room_audio_on_speaker"]
            if isinstance(data.get("follow_active_room"), bool):
                self.follow_active_room = data["follow_active_room"]
            if data.get("day_volume") is not None:
                self.day_volume = _clamp_vol(data.get("day_volume"), 0.55)
            if data.get("night_volume") is not None:
                self.night_volume = _clamp_vol(data.get("night_volume"), 0.25)
            if isinstance(data.get("active_speaker_id"), str):
                self.active_speaker_id = data["active_speaker_id"].strip().lower() or None
            if isinstance(data.get("scenario_speaker_map"), dict):
                self.scenario_speaker_map = {
                    str(k): str(v).strip().lower()
                    for k, v in data["scenario_speaker_map"].items()
                    if str(v).strip()
                }
            if isinstance(data.get("speakers"), dict):
                for eid, info in data["speakers"].items():
                    if isinstance(info, dict):
                        norm_eid = str(eid).strip().lower()
                        if norm_eid:
                            self.speakers[norm_eid] = {
                                "entity_id": norm_eid,
                                "name": str(info.get("name") or norm_eid),
                                "room": str(info.get("room") or "Комната"),
                                "volume": _clamp_vol(info.get("volume"), self.day_volume),
                                "night_volume": _clamp_vol(info.get("night_volume"), self.night_volume),
                                "supports_local_mp3": bool(info.get("supports_local_mp3", True)),
                                "enabled": bool(info.get("enabled", True)),
                                "last_active_at": float(info.get("last_active_at") or 0.0),
                            }
        except Exception as exc:
            logger.warning("Failed to load voice_home state %s: %s", self._state_file, exc)

    def _save_state(self) -> None:
        if self._state_file is None:
            return
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "enabled": self.enabled,
                "music_mode": self.music_mode,
                "whisper_enabled": self.whisper_enabled,
                "room_audio_on_speaker": self.room_audio_on_speaker,
                "follow_active_room": self.follow_active_room,
                "day_volume": self.day_volume,
                "night_volume": self.night_volume,
                "active_speaker_id": self.active_speaker_id,
                "scenario_speaker_map": self.scenario_speaker_map,
                "speakers": self.speakers,
            }
            tmp = self._state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._state_file)
        except Exception as exc:
            logger.warning("Failed to save voice_home state %s: %s", self._state_file, exc)

    # --- Logs & Settings -----------------------------------------------

    def _record_log(self, event: str, *, status: str = "ok", details: Optional[Dict[str, Any]] = None) -> None:
        entry = {
            "ts": datetime.fromtimestamp(self._now_epoch_fn(), tz=timezone.utc).isoformat(),
            "event": event,
            "status": status,
            "details": dict(details or {}),
        }
        self._logs.append(entry)
        try:
            log_action("voice_home", f"voice_home.{event}", status=status, actor="monika", details=entry["details"])
        except Exception:
            pass

    def get_logs(self, limit: int = 30) -> List[Dict[str, Any]]:
        safe_limit = max(1, min(100, int(limit)))
        return list(reversed(list(self._logs)[-safe_limit:]))

    def set_enabled(self, enabled: bool) -> bool:
        self.enabled = bool(enabled)
        self._save_state()
        self._record_log("master_switch", details={"enabled": self.enabled})
        return self.enabled

    def update_settings(
        self,
        *,
        enabled: Optional[bool] = None,
        music_mode: Optional[str] = None,
        whisper_enabled: Optional[bool] = None,
        room_audio_on_speaker: Optional[bool] = None,
        follow_active_room: Optional[bool] = None,
        day_volume: Optional[float] = None,
        night_volume: Optional[float] = None,
    ) -> Dict[str, Any]:
        if enabled is not None:
            self.enabled = bool(enabled)
        if music_mode is not None:
            mm = str(music_mode).strip().lower()
            if mm not in MUSIC_MODES:
                raise ValueError(f"Unsupported music_mode: {music_mode}")
            self.music_mode = mm
        if whisper_enabled is not None:
            self.whisper_enabled = bool(whisper_enabled)
        if room_audio_on_speaker is not None:
            self.room_audio_on_speaker = bool(room_audio_on_speaker)
        if follow_active_room is not None:
            self.follow_active_room = bool(follow_active_room)
        if day_volume is not None:
            self.day_volume = _clamp_vol(day_volume, self.day_volume)
        if night_volume is not None:
            self.night_volume = _clamp_vol(night_volume, self.night_volume)
        self._save_state()
        return self.status()

    # --- Multi-room Speakers -------------------------------------------

    def register_speaker(
        self,
        entity_id: str,
        *,
        name: Optional[str] = None,
        room: str = "Комната",
        volume: Optional[float] = None,
        night_volume: Optional[float] = None,
        supports_local_mp3: bool = True,
        enabled: bool = True,
        make_active: bool = False,
    ) -> Dict[str, Any]:
        eid = (entity_id or "").strip().lower()
        if not eid or "." not in eid:
            raise ValueError("entity_id должен быть вида media_player.yandex_station_...")
        prev = self.speakers.get(eid, {})
        entry = {
            "entity_id": eid,
            "name": (name or prev.get("name") or eid).strip()[:80],
            "room": (room or prev.get("room") or "Комната").strip()[:60],
            "volume": _clamp_vol(volume if volume is not None else prev.get("volume"), self.day_volume),
            "night_volume": _clamp_vol(night_volume if night_volume is not None else prev.get("night_volume"), self.night_volume),
            "supports_local_mp3": bool(supports_local_mp3),
            "enabled": bool(enabled),
            "last_active_at": float(prev.get("last_active_at") or 0.0),
        }
        self.speakers[eid] = entry
        if make_active or self.active_speaker_id is None:
            self.active_speaker_id = eid
        self._save_state()
        return dict(entry)

    def remove_speaker(self, entity_id: str) -> bool:
        eid = (entity_id or "").strip().lower()
        removed = self.speakers.pop(eid, None) is not None
        if self.active_speaker_id == eid:
            self.active_speaker_id = next(iter(self.speakers), None)
        for scen, mapped in list(self.scenario_speaker_map.items()):
            if mapped == eid:
                self.scenario_speaker_map.pop(scen, None)
        if removed:
            self._save_state()
        return removed

    def set_active_speaker(self, entity_id: str) -> Dict[str, Any]:
        eid = (entity_id or "").strip().lower()
        if eid not in self.speakers:
            raise KeyError(f"Speaker '{eid}' is not registered")
        self.active_speaker_id = eid
        self._save_state()
        return dict(self.speakers[eid])

    def set_scenario_speaker(self, scenario: str, entity_id: Optional[str]) -> Dict[str, str]:
        scen = (scenario or "").strip().lower()
        if not scen:
            raise ValueError("scenario is required")
        if entity_id is None or not str(entity_id).strip():
            self.scenario_speaker_map.pop(scen, None)
        else:
            eid = str(entity_id).strip().lower()
            self.scenario_speaker_map[scen] = eid
        self._save_state()
        return dict(self.scenario_speaker_map)

    def record_speaker_activity(self, entity_id: str) -> None:
        eid = (entity_id or "").strip().lower()
        if eid in self.speakers:
            self.speakers[eid]["last_active_at"] = float(self._now_epoch_fn())
            self._save_state()

    def discover_ha_speakers(self) -> List[Dict[str, Any]]:
        """Discover media_player.* speakers from SmartHomeService state cache without mutating."""
        sh = self.smarthome_service
        if sh is None or not hasattr(sh, "list_devices"):
            return []
        try:
            devices = sh.list_devices(domain="media_player")
        except Exception:
            return []
        found: List[Dict[str, Any]] = []
        for dev in devices:
            eid = str(dev.get("entity_id") or "").lower()
            name = str(dev.get("name") or eid)
            if any(hint in eid or hint in name.lower() for hint in ("yandex", "station", "станц", "алис", "alice", "speaker", "колонк")):
                found.append(dev)
        return found

    def resolve_speaker(
        self,
        *,
        scenario: Optional[str] = None,
        speaker_id: Optional[str] = None,
        follow_active: Optional[bool] = None,
    ) -> Optional[Dict[str, Any]]:
        if speaker_id:
            sid = speaker_id.strip().lower()
            sp = self.speakers.get(sid)
            if sp and sp.get("enabled", True):
                return dict(sp)
            # Allow explicit HA entity_id even before manual registration
            if sid.startswith("media_player."):
                return {
                    "entity_id": sid,
                    "name": sid,
                    "room": "Комната",
                    "volume": self.day_volume,
                    "night_volume": self.night_volume,
                    "supports_local_mp3": True,
                    "enabled": True,
                    "last_active_at": 0.0,
                }

        scen = (scenario or "").strip().lower()
        if scen and scen in self.scenario_speaker_map:
            mapped_id = self.scenario_speaker_map[scen]
            sp = self.speakers.get(mapped_id)
            if sp and sp.get("enabled", True):
                return dict(sp)

        use_follow = self.follow_active_room if follow_active is None else bool(follow_active)
        enabled_list = [sp for sp in self.speakers.values() if sp.get("enabled", True)]
        if use_follow and enabled_list:
            freshest = max(enabled_list, key=lambda s: float(s.get("last_active_at") or 0.0))
            if float(freshest.get("last_active_at") or 0.0) > 0.0:
                return dict(freshest)

        if self.active_speaker_id and self.active_speaker_id in self.speakers:
            sp = self.speakers[self.active_speaker_id]
            if sp.get("enabled", True):
                return dict(sp)

        if enabled_list:
            return dict(enabled_list[0])

        discovered = self.discover_ha_speakers()
        if discovered:
            d0 = discovered[0]
            return {
                "entity_id": str(d0["entity_id"]).lower(),
                "name": str(d0.get("name") or d0["entity_id"]),
                "room": "Комната",
                "volume": self.day_volume,
                "night_volume": self.night_volume,
                "supports_local_mp3": True,
                "enabled": True,
                "last_active_at": 0.0,
            }
        return None

    # --- Signed MP3 Clips (HMAC-SHA256 + TTL 90s, Fail-Closed) ----------

    def _effective_signing_secret(self) -> str:
        if self._clip_signing_secret:
            return self._clip_signing_secret
        return os.getenv("MONIKA_SPEAKER_CLIP_SECRET", "").strip()

    def _prune_clips(self) -> None:
        now = self._now_epoch_fn()
        expired = [cid for cid, rec in self._clips.items() if now > float(rec.get("exp") or 0)]
        for cid in expired:
            self._clips.pop(cid, None)
        while len(self._clips) > self._max_clips:
            self._clips.popitem(last=False)

        expired_pre = [k for k, rec in self._pregen_clips.items() if now > float(rec.get("expires_at") or 0)]
        for k in expired_pre:
            self._pregen_clips.pop(k, None)
        while len(self._pregen_clips) > self._max_clips:
            self._pregen_clips.popitem(last=False)

    def sign_clip_token(self, clip_id: str, exp: int) -> str:
        secret = self._effective_signing_secret()
        if not secret:
            raise SpeakerClipAuthError("MONIKA_SPEAKER_CLIP_SECRET is not configured (fail-closed)")
        msg = f"{clip_id}:{int(exp)}".encode("utf-8")
        return hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()

    def verify_clip_signature(self, clip_id: str, exp: Any, sig: Optional[str]) -> Tuple[bool, str]:
        secret = self._effective_signing_secret()
        if not secret:
            return False, "signing_secret_missing"
        if not isinstance(clip_id, str) or not _CLIP_ID_RE.match(clip_id):
            return False, "invalid_clip_id"
        if not isinstance(sig, str) or not sig.strip():
            return False, "missing_signature"
        try:
            exp_int = int(exp)
        except (TypeError, ValueError):
            return False, "invalid_exp"

        now = self._now_epoch_fn()
        if now > exp_int:
            return False, "expired"

        expected = hmac.new(
            secret.encode("utf-8"),
            f"{clip_id}:{exp_int}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(sig.strip().lower(), expected.lower()):
            return False, "invalid_signature"
        return True, "ok"

    def register_clip_and_sign_url(
        self,
        audio_bytes: bytes,
        *,
        mime: str = "audio/mpeg",
        ttl_seconds: Optional[int] = None,
    ) -> Dict[str, Any]:
        if not audio_bytes:
            raise ValueError("Clip audio bytes cannot be empty")
        ttl = self.clip_ttl_seconds if ttl_seconds is None else max(5, min(300, int(ttl_seconds)))
        exp = int(self._now_epoch_fn()) + ttl
        clip_id = uuid.uuid4().hex[:16]
        sig = self.sign_clip_token(clip_id, exp)
        self._prune_clips()
        self._clips[clip_id] = {
            "audio": bytes(audio_bytes),
            "mime": mime or "audio/mpeg",
            "exp": exp,
            "created_at": self._now_epoch_fn(),
        }
        rel_path = f"/api/voice/speaker-clip/{clip_id}.mp3?exp={exp}&sig={sig}"
        url = f"{self._public_base_url}{rel_path}" if self._public_base_url else rel_path
        return {"clip_id": clip_id, "exp": exp, "sig": sig, "url": url, "mime": mime}

    def get_signed_clip(self, clip_id: str, exp: Any, sig: Optional[str]) -> Tuple[Optional[bytes], str, int]:
        ok, reason = self.verify_clip_signature(clip_id, exp, sig)
        if not ok:
            return None, reason, 403
        self._prune_clips()
        rec = self._clips.get(clip_id)
        if rec is None:
            return None, "clip_not_found", 404
        return rec["audio"], str(rec.get("mime") or "audio/mpeg"), 200

    # --- Pre-generation & TTS Speed Helpers ----------------------------

    def is_pc_tts_fast(self) -> bool:
        vs = self.voice_service
        if vs is None:
            return False
        if bool(getattr(vs, "_pc_tts_offloaded", False)):
            return False
        if hasattr(vs, "is_primary_circuit_open") and vs.is_primary_circuit_open():
            return False
        return True

    async def pregenerate_clip(
        self,
        trigger_key: str,
        text: str,
        *,
        emotion: str = "smile",
        style: Optional[str] = None,
        ttl_seconds: float = 600.0,
    ) -> Dict[str, Any]:
        if not self.enabled:
            return {"ok": False, "skipped": True, "reason": "voice_home_disabled"}
        clean = strip_mas_tags(text)
        if not clean:
            return {"ok": False, "skipped": True, "reason": "empty_text"}
        if self.voice_service is None or not hasattr(self.voice_service, "synthesize_mp3"):
            return {"ok": False, "skipped": True, "reason": "voice_service_unavailable"}

        res = await self.voice_service.synthesize_mp3(
            clean,
            emotion=emotion,
            style=style,
            force=True,
        )
        audio = res.get("audio")
        if not audio:
            return {"ok": False, "skipped": True, "reason": "empty_audio"}

        now = self._now_epoch_fn()
        self._prune_clips()
        self._pregen_clips[trigger_key] = {
            "audio": audio,
            "mime": res.get("mime") or "audio/mpeg",
            "format": res.get("format") or "mp3",
            "style": style,
            "emotion": emotion,
            "text": clean,
            "created_at": now,
            "expires_at": now + max(30.0, float(ttl_seconds)),
        }
        self._record_log("pregen", details={"trigger_key": trigger_key, "bytes": len(audio), "style": style})
        return {"ok": True, "trigger_key": trigger_key, "bytes": len(audio), "format": res.get("format")}

    def get_pregenerated(self, trigger_key: str) -> Optional[Dict[str, Any]]:
        self._prune_clips()
        rec = self._pregen_clips.get(trigger_key)
        if rec is None:
            return None
        if self._now_epoch_fn() > float(rec.get("expires_at") or 0):
            self._pregen_clips.pop(trigger_key, None)
            return None
        return rec

    # --- One Voice at a Time Arbitration --------------------------------

    def update_channel_activity(
        self,
        *,
        voice_call_active: Optional[bool] = None,
        mas_foreground_active: Optional[bool] = None,
    ) -> None:
        if voice_call_active is not None:
            self._voice_call_active = bool(voice_call_active)
        if mas_foreground_active:
            self._mas_last_active_mono = self._now_mono_fn()
        wt = self.watch_together_service
        if wt is not None and hasattr(wt, "update_channel_activity"):
            wt.update_channel_activity(
                voice_call_active=voice_call_active,
                mas_foreground_active=mas_foreground_active,
            )

    def _detect_mas_last_active_ago(self) -> Optional[float]:
        if callable(self.mas_last_active_provider):
            val = self.mas_last_active_provider()
            if val is not None:
                return max(0.0, float(val))

        wt = self.watch_together_service
        if wt is not None:
            wt_mas = getattr(wt, "_mas_last_active_mono", 0.0)
            if isinstance(wt_mas, (int, float)) and wt_mas > 0:
                return max(0.0, self._now_mono_fn() - float(wt_mas))

        if self._mas_last_active_mono > 0:
            return max(0.0, self._now_mono_fn() - self._mas_last_active_mono)

        if callable(self.perception_provider):
            perc = self.perception_provider()
            if perc is not None and hasattr(perc, "latest"):
                latest = perc.latest() or {}
                proc = str(latest.get("process") or "").lower()
                idle_s = latest.get("idle_seconds")
                if "ddlc" in proc and (idle_s is None or float(idle_s) < MAS_FOREGROUND_WINDOW_SECONDS):
                    return float(idle_s or 0.0)
        return None

    def arbitrate_channel(
        self,
        *,
        explicit_speaker_call: bool = False,
        watch_together_active: Optional[bool] = None,
        voice_call_active: Optional[bool] = None,
        mas_last_active_ago_s: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Enforce `WatchTogether_TV > VoiceCall > MAS_Foreground < 20s > Speaker`.
        """
        wt = self.watch_together_service
        wt_on = (
            (getattr(wt, "active_session", None) is not None)
            if watch_together_active is None
            else bool(watch_together_active)
        )
        vc_on = (
            (self.voice_call_active_provider() if callable(self.voice_call_active_provider) else False)
            or self._voice_call_active
            or bool(getattr(wt, "_voice_call_active", False))
            if voice_call_active is None
            else bool(voice_call_active)
        )
        ago = self._detect_mas_last_active_ago() if mas_last_active_ago_s is None else float(mas_last_active_ago_s)
        mas_on = ago is not None and ago < MAS_FOREGROUND_WINDOW_SECONDS

        if wt is not None and hasattr(wt, "arbitrate_voice_channel") and watch_together_active is None and voice_call_active is None and mas_last_active_ago_s is None:
            arb = wt.arbitrate_voice_channel(
                watch_together_active=wt_on,
                voice_call_active=vc_on,
                mas_last_active_ago_s=ago,
                speaker_requested=True,
            )
            winner = str(arb["winner"])
            reason = str(arb["reason"])
        else:
            if wt_on:
                winner, reason = "WatchTogether_TV", "active_watch_together"
            elif vc_on:
                winner, reason = "VoiceCall", "active_voice_call"
            elif mas_on:
                winner, reason = "MAS_Foreground", "mas_active_within_20s"
            else:
                winner, reason = "Speaker", "speaker_proactive_idle"

        allowed = winner == "Speaker"
        if not allowed and winner == "MAS_Foreground" and (explicit_speaker_call or self.room_audio_on_speaker):
            allowed = True
            reason = "explicit_or_room_audio_override"

        return {
            "priority_order": list(CHANNEL_PRIORITY_ORDER),
            "winner": winner,
            "allowed": allowed,
            "reason": reason,
            "suppressed": [ch for ch in CHANNEL_PRIORITY_ORDER if ch != winner],
        }

    # --- Fallback Delivery when Speaker Unavailable --------------------

    async def _deliver_unavailable_fallback(
        self,
        text: str,
        *,
        importance: str,
        reason: str,
    ) -> Dict[str, Any]:
        imp = (importance or "normal").strip().lower()
        if imp not in ("important", "high", "urgent", "critical"):
            self._record_log("speaker_skipped", status="skipped", details={"reason": reason, "importance": imp})
            return {"ok": False, "skipped": True, "reason": "speaker_unavailable_minor_skipped"}

        delivered_to: List[str] = []
        if self.voice_service is not None and hasattr(self.voice_service, "enqueue_mas_inbox"):
            try:
                self.voice_service.enqueue_mas_inbox({"reply": text, "emotion": "smile"})
                delivered_to.append("mas")
            except Exception:
                pass
        if self.smarthome_service is not None and hasattr(self.smarthome_service, "delivery"):
            try:
                self.smarthome_service.delivery.enqueue(text, channel="voice_home", priority=8)
                if "mas" not in delivered_to:
                    delivered_to.append("mas")
            except Exception:
                pass
        tb = self.telegram_bridge
        if tb is not None and hasattr(tb, "send_proactive_message"):
            try:
                res = tb.send_proactive_message(text)
                if inspect.isawaitable(res):
                    res = await res
                if res:
                    delivered_to.append("telegram")
            except Exception:
                pass
        elif tb is not None and hasattr(tb, "send_message") and getattr(tb, "allowed_users", None):
            try:
                uid = next(iter(tb.allowed_users))
                await tb.send_message(int(uid), text)
                delivered_to.append("telegram")
            except Exception:
                pass

        self._record_log(
            "speaker_fallback",
            status="fallback",
            details={"reason": reason, "importance": imp, "delivered_to": delivered_to},
        )
        return {
            "ok": False,
            "fallback": "mas_and_telegram",
            "delivered_to": delivered_to,
            "reason": reason,
        }

    # --- Main Speak API ------------------------------------------------

    def _resolve_target_volume(self, speaker: Dict[str, Any], *, style: Optional[str]) -> float:
        if style == "whisper" and self.whisper_enabled:
            return _clamp_vol(speaker.get("night_volume"), self.night_volume)
        return _clamp_vol(speaker.get("volume"), self.day_volume)

    async def _maybe_record_milestone(self, entity_id: str, delivery_mode: str) -> None:
        me = self.milestone_engine
        if me is not None and hasattr(me, "record_capability_success"):
            try:
                await me.record_capability_success(
                    "first_smart_speaker",
                    channel="speaker",
                    context_meta={"entity_id": entity_id, "delivery_mode": delivery_mode},
                )
            except Exception:
                pass

    async def speak(
        self,
        text: str,
        *,
        scenario: Optional[str] = None,
        speaker_id: Optional[str] = None,
        emotion: str = "smile",
        style: Optional[str] = None,
        pregen_key: Optional[str] = None,
        urgent: bool = False,
        importance: str = "normal",
        explicit_call: bool = False,
        live_dialog: bool = False,
        tts_budget_seconds: float = 2.8,
        allow_alice_fallback: bool = True,
        allow_bridge_async: bool = False,
        wait_silence_timeout: float = 0.0,
        sensitivity: str = "personal",
    ) -> Dict[str, Any]:
        if not self.enabled:
            return {"ok": False, "skipped": True, "reason": "voice_home_disabled"}

        clean_text = strip_mas_tags(text)
        if not clean_text:
            return {"ok": False, "skipped": True, "reason": "empty_text"}

        # Respect PrivacyState.guest_mode for personal proactive phrases
        if (
            self.privacy_state is not None
            and getattr(self.privacy_state, "guest_mode", False)
            and sensitivity != "public"
            and not explicit_call
            and not urgent
        ):
            self._record_log("guest_suppressed", status="skipped", details={"scenario": scenario})
            return {"ok": False, "skipped": True, "reason": "guest_mode_active"}

        arb = self.arbitrate_channel(explicit_speaker_call=explicit_call)
        if not arb["allowed"]:
            self._record_log("arbitration_suppressed", status="skipped", details=arb)
            return {"ok": False, "skipped": True, "reason": f"channel_suppressed:{arb['winner']}", "arbitration": arb}

        speaker = self.resolve_speaker(scenario=scenario, speaker_id=speaker_id)
        sh = self.smarthome_service
        if speaker is None or sh is None or not sh.is_configured():
            return await self._deliver_unavailable_fallback(clean_text, importance=importance, reason="speaker_not_configured")

        entity_id = speaker["entity_id"]
        try:
            st = await sh.get_state(entity_id)
        except Exception as exc:
            return await self._deliver_unavailable_fallback(clean_text, importance=importance, reason=f"speaker_state_error:{exc}")

        orig_state = str((st or {}).get("state") or "idle").lower()
        if orig_state in ("unavailable", "unknown"):
            return await self._deliver_unavailable_fallback(clean_text, importance=importance, reason=f"speaker_{orig_state}")

        attrs = (st or {}).get("attributes") or {}
        orig_volume = attrs.get("volume_level")

        # Handle music mode when speaker is currently playing
        if orig_state == "playing":
            if self.music_mode == "wait_silence":
                if wait_silence_timeout > 0:
                    deadline = self._now_mono_fn() + float(wait_silence_timeout)
                    while self._now_mono_fn() < deadline:
                        await asyncio.sleep(min(0.25, max(0.05, deadline - self._now_mono_fn())))
                        st = await sh.get_state(entity_id)
                        orig_state = str((st or {}).get("state") or "idle").lower()
                        if orig_state != "playing":
                            break
                if orig_state == "playing":
                    self._record_log("music_wait_silence", status="deferred", details={"entity_id": entity_id})
                    return {"ok": False, "deferred": True, "reason": "music_playing_wait_silence"}
            elif self.music_mode == "urgent_only" and not urgent:
                self._record_log("music_urgent_only_skip", status="skipped", details={"entity_id": entity_id})
                return {"ok": False, "skipped": True, "reason": "music_playing_urgent_only"}

        # Resolve audio delivery mode: Pre-gen -> Fast MP3 -> Alice TTS fallback (<= 2.8s)
        delivery_mode = "monika_mp3"
        media_content_id: Optional[str] = None
        media_content_type = "music"
        pregen_hit = False
        async_followup_text: Optional[str] = None

        pregen_rec = self.get_pregenerated(pregen_key) if pregen_key else None
        if pregen_rec is not None:
            try:
                clip_info = self.register_clip_and_sign_url(
                    pregen_rec["audio"],
                    mime=str(pregen_rec.get("mime") or "audio/mpeg"),
                )
                media_content_id = clip_info["url"]
                pregen_hit = True
            except SpeakerClipAuthError:
                media_content_id = None

        if media_content_id is None and speaker.get("supports_local_mp3", True) and self.voice_service is not None:
            use_fast_alice = live_dialog and not self.is_pc_tts_fast() and allow_alice_fallback
            if use_fast_alice:
                delivery_mode = "alice_tts_bridge" if allow_bridge_async else "alice_tts"
                media_content_type = "text"
                if allow_bridge_async:
                    media_content_id = "Секундочку, сейчас отвечу."
                    async_followup_text = clean_text
                else:
                    media_content_id = clean_text
            else:
                try:
                    synth_coro = self.voice_service.synthesize_mp3(
                        clean_text,
                        emotion=emotion,
                        style=style if self.whisper_enabled else None,
                        force=True,
                    )
                    timeout_s = max(0.2, float(tts_budget_seconds)) if live_dialog else max(5.0, float(getattr(self.voice_service, "timeout_seconds", 30.0)))
                    res = await asyncio.wait_for(synth_coro, timeout=timeout_s)
                    audio_bytes = res.get("audio")
                    if audio_bytes:
                        clip_info = self.register_clip_and_sign_url(
                            audio_bytes,
                            mime=str(res.get("mime") or "audio/mpeg"),
                        )
                        media_content_id = clip_info["url"]
                except (asyncio.TimeoutError, SpeakerClipAuthError, Exception) as exc:
                    logger.debug("MP3 synthesis/signing fallback triggered: %s", exc)
                    media_content_id = None

        if media_content_id is None:
            if allow_alice_fallback:
                delivery_mode = "alice_tts"
                media_content_id = clean_text
                media_content_type = "text"
            else:
                return await self._deliver_unavailable_fallback(clean_text, importance=importance, reason="tts_or_signing_unavailable")

        # Execute on speaker with guaranteed volume & music restoration in finally
        paused_music = False
        volume_changed = False
        target_vol = self._resolve_target_volume(speaker, style=style)

        try:
            if orig_state == "playing" and self.music_mode == "pause_and_resume":
                await sh.call_service(entity_id, "media_pause")
                paused_music = True

            if orig_volume is None or abs(float(orig_volume) - target_vol) > 0.01:
                await sh.call_service(entity_id, "volume_set", params={"volume_level": target_vol})
                volume_changed = True

            await sh.call_service(
                entity_id,
                "play_media",
                params={
                    "media_content_id": media_content_id,
                    "media_content_type": media_content_type,
                },
            )
            self.record_speaker_activity(entity_id)
            await self._maybe_record_milestone(entity_id, delivery_mode)
            self._record_log(
                "speak",
                details={
                    "entity_id": entity_id,
                    "delivery_mode": delivery_mode,
                    "pregen_hit": pregen_hit,
                    "style": style,
                    "target_volume": target_vol,
                    "orig_volume": orig_volume,
                },
            )
        finally:
            if volume_changed and orig_volume is not None:
                try:
                    await sh.call_service(entity_id, "volume_set", params={"volume_level": float(orig_volume)})
                except Exception as exc:
                    logger.warning("Failed to restore volume on %s: %s", entity_id, exc)
            if paused_music:
                try:
                    await sh.call_service(entity_id, "media_play")
                except Exception as exc:
                    logger.warning("Failed to resume music on %s: %s", entity_id, exc)

        if async_followup_text:
            async def _push_async_mp3() -> None:
                try:
                    await self.speak(
                        async_followup_text,
                        scenario=scenario,
                        speaker_id=entity_id,
                        emotion=emotion,
                        style=style,
                        urgent=urgent,
                        importance=importance,
                        explicit_call=True,
                        live_dialog=False,
                    )
                except Exception as exc:
                    logger.debug("Async MP3 follow-up skipped: %s", exc)

            task = asyncio.create_task(_push_async_mp3())
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)

        return {
            "ok": True,
            "entity_id": entity_id,
            "delivery_mode": delivery_mode,
            "pregen_hit": pregen_hit,
            "media_content_id": media_content_id,
            "media_content_type": media_content_type,
            "target_volume": target_vol,
            "restored_volume": orig_volume,
            "resumed_music": paused_music,
            "style": style,
        }

    async def shutdown(self) -> None:
        for t in list(self._bg_tasks):
            if not t.done():
                t.cancel()
        self._bg_tasks.clear()

    def status(self) -> Dict[str, Any]:
        self._prune_clips()
        return {
            "enabled": self.enabled,
            "music_mode": self.music_mode,
            "whisper_enabled": self.whisper_enabled,
            "room_audio_on_speaker": self.room_audio_on_speaker,
            "follow_active_room": self.follow_active_room,
            "day_volume": self.day_volume,
            "night_volume": self.night_volume,
            "active_speaker_id": self.active_speaker_id,
            "speakers": list(self.speakers.values()),
            "scenario_speaker_map": dict(self.scenario_speaker_map),
            "cached_clips": len(self._clips),
            "pregenerated_clips": list(self._pregen_clips.keys()),
            "pc_tts_fast": self.is_pc_tts_fast(),
            "signing_configured": bool(self._effective_signing_secret()),
            "arbitration": self.arbitrate_channel(),
        }
