"""0.05s CalloutPool: pre-cached combat reactions, 10-15 word limit, 12s freshness & dynamic enemy lexicon."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
import logging
from pathlib import Path
import re
import time
from typing import Any, Callable, Dict, List, Optional
import uuid
import yaml

from backend.gaming.adapter_api import NonMilitaryStyleChecker

logger = logging.getLogger("monika.gaming.callouts")

DEFAULT_CALLOUTS_YAML = Path(__file__).resolve().parent / "callouts_default.yaml"


@dataclass
class CalloutEntry:
    callout_id: str
    category: str
    text: str
    emotion: str = "surprised"
    audio_bytes: Optional[bytes] = None
    clip_id: Optional[str] = None
    last_used_mono: float = 0.0
    learned: bool = False
    game_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.callout_id,
            "category": self.category,
            "text": self.text,
            "emotion": self.emotion,
            "has_audio": bool(self.audio_bytes),
            "clip_id": self.clip_id,
            "learned": self.learned,
            "game_id": self.game_id,
            "word_count": len(self.text.split()),
        }


def enforce_combat_word_limit(text: str, max_words: int = 15) -> str:
    clean = NonMilitaryStyleChecker.humanize(text)
    words = clean.split()
    if len(words) <= max_words:
        return clean
    clipped = " ".join(words[:max_words]).rstrip(".,;:-")
    return f"{clipped}!"


class CalloutPool:
    """
    Instant (< 50 ms) combat/event callout pool backed by YAML + in-memory audio cache
    and background Qwen3-TTS pre-synthesis queue for newly learned enemies/threats.
    """

    def __init__(
        self,
        *,
        yaml_path: Optional[Path] = None,
        lexicon_path: Optional[Path] = None,
        audio_cache_dir: Optional[Path] = None,
        voice_service: Optional[Any] = None,
        freshness_seconds: float = 12.0,
        max_words: int = 15,
        now_mono_fn: Optional[Callable[[], float]] = None,
    ) -> None:
        self.yaml_path = Path(yaml_path or DEFAULT_CALLOUTS_YAML)
        self.lexicon_path = Path(lexicon_path) if lexicon_path else None
        if audio_cache_dir is not None:
            self.audio_cache_dir: Optional[Path] = Path(audio_cache_dir)
        elif self.lexicon_path is not None:
            self.audio_cache_dir = self.lexicon_path.parent / "gaming_callouts_audio"
        else:
            self.audio_cache_dir = None
        self.voice_service = voice_service
        self.freshness_seconds = max(1.0, float(freshness_seconds))
        self.max_words = max(5, min(15, int(max_words)))
        self._now_mono = now_mono_fn or time.monotonic

        self._entries: Dict[str, CalloutEntry] = {}
        self._enemy_lexicon: Dict[str, str] = {}
        self._mod_reactions_map: Dict[str, Dict[str, Any]] = {}
        self._prefetch_queue: List[Dict[str, Any]] = []
        self._bg_tasks: set = set()
        self._last_any_callout_mono: float = 0.0
        self._load_yaml()
        self._load_cached_audio()

    def _audio_file_path(self, callout_id: str) -> Optional[Path]:
        if self.audio_cache_dir is None:
            return None
        cid = str(callout_id or "").strip()
        if not cid:
            return None
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", cid).strip("_")[:48] or "clip"
        digest = hashlib.sha256(cid.encode("utf-8")).hexdigest()[:10]
        return self.audio_cache_dir / f"{slug}_{digest}.wav"

    def _load_cached_audio(self) -> int:
        if self.audio_cache_dir is None or not self.audio_cache_dir.is_dir():
            return 0
        loaded = 0
        for entry in self._entries.values():
            path = self._audio_file_path(entry.callout_id)
            if path is None or not path.is_file():
                continue
            try:
                data = path.read_bytes()
                if data:
                    entry.audio_bytes = data
                    entry.clip_id = entry.clip_id or entry.callout_id
                    loaded += 1
            except Exception as exc:
                logger.warning("Failed to load cached callout audio %s: %s", path.name, exc)
        if loaded:
            logger.info("Loaded %d cached callout WAV clips from %s", loaded, self.audio_cache_dir)
        return loaded

    def store_clip_audio(self, callout_id: str, audio_bytes: bytes) -> bool:
        """Persist synthesized WAV bytes in memory and on disk (atomic replace)."""
        if not audio_bytes:
            return False
        entry = self._entries.get(callout_id)
        if entry is None:
            return False
        entry.audio_bytes = audio_bytes
        entry.clip_id = entry.clip_id or entry.callout_id
        path = self._audio_file_path(entry.callout_id)
        if path is None:
            return True
        try:
            self.audio_cache_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = path.with_suffix(".wav.tmp")
            tmp_path.write_bytes(audio_bytes)
            tmp_path.replace(path)
            return True
        except Exception as exc:
            logger.warning("Failed to persist callout audio %s: %s", path.name, exc)
            return False

    def _remove_cached_audio(self, callout_id: str) -> None:
        path = self._audio_file_path(callout_id)
        if path is not None and path.is_file():
            try:
                path.unlink()
            except Exception as exc:
                logger.warning("Failed to remove cached callout audio %s: %s", path.name, exc)

    def _load_yaml(self) -> None:
        if self.yaml_path.is_file():
            data = yaml.safe_load(self.yaml_path.read_text(encoding="utf-8")) or {}
            for item in data.get("callouts") or []:
                if not isinstance(item, dict) or not item.get("id") or not item.get("text"):
                    continue
                cid = str(item["id"]).strip()
                txt = enforce_combat_word_limit(str(item["text"]), max_words=self.max_words)
                self._entries[cid] = CalloutEntry(
                    callout_id=cid,
                    category=str(item.get("category") or "danger").strip().lower(),
                    text=txt,
                    emotion=str(item.get("emotion") or "surprised").strip().lower(),
                )
            for k, v in (data.get("enemy_lexicon") or {}).items():
                key = str(k).strip().lower()
                if key and v:
                    self._enemy_lexicon[key] = enforce_combat_word_limit(str(v), max_words=self.max_words)
            if isinstance(data.get("mod_reactions_map"), dict):
                self._mod_reactions_map = dict(data["mod_reactions_map"])

        if self.lexicon_path and self.lexicon_path.is_file():
            try:
                extra = yaml.safe_load(self.lexicon_path.read_text(encoding="utf-8")) or {}
                for k, v in (extra.get("enemy_lexicon") or {}).items():
                    key = str(k).strip().lower()
                    if key and v:
                        self._enemy_lexicon[key] = enforce_combat_word_limit(str(v), max_words=self.max_words)
                for item in extra.get("callouts") or []:
                    if isinstance(item, dict) and item.get("id") and item.get("text"):
                        cid = str(item["id"]).strip()
                        self._entries[cid] = CalloutEntry(
                            callout_id=cid,
                            category=str(item.get("category") or "danger").strip().lower(),
                            text=enforce_combat_word_limit(str(item["text"]), max_words=self.max_words),
                            emotion=str(item.get("emotion") or "surprised").strip().lower(),
                            learned=bool(item.get("learned", True)),
                            game_id=item.get("game_id"),
                        )
            except Exception as exc:
                logger.warning("Failed to load learned callout lexicon: %s", exc)

    def _save_lexicon(self) -> None:
        if self.lexicon_path is None:
            return
        try:
            self.lexicon_path.parent.mkdir(parents=True, exist_ok=True)
            learned_callouts = [
                {
                    "id": e.callout_id,
                    "category": e.category,
                    "text": e.text,
                    "emotion": e.emotion,
                    "learned": e.learned,
                    "game_id": e.game_id,
                }
                for e in self._entries.values()
                if e.learned
            ]
            payload = {
                "enemy_lexicon": self._enemy_lexicon,
                "callouts": learned_callouts,
            }
            self.lexicon_path.write_text(
                yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.warning("Failed to save callout lexicon: %s", exc)

    def mod_reactions_map(self) -> Dict[str, Dict[str, Any]]:
        return dict(self._mod_reactions_map)

    def list_callouts(self) -> List[Dict[str, Any]]:
        return [e.to_dict() for e in self._entries.values()]

    def list_enemy_lexicon(self) -> Dict[str, str]:
        return dict(self._enemy_lexicon)

    def pending_prefetch_queue(self) -> List[Dict[str, Any]]:
        return list(self._prefetch_queue)

    def get_clip_audio(self, clip_id: str) -> Optional[bytes]:
        for e in self._entries.values():
            if e.clip_id == clip_id or e.callout_id == clip_id:
                if e.audio_bytes:
                    return e.audio_bytes
                path = self._audio_file_path(e.callout_id)
                if path is not None and path.is_file():
                    try:
                        data = path.read_bytes()
                        if data:
                            e.audio_bytes = data
                            return data
                    except Exception:
                        return None
                return None
        return None

    def pick_instant_callout(
        self,
        *,
        category: Optional[str] = None,
        enemy_name: Optional[str] = None,
        event_ts_mono: Optional[float] = None,
        allow_stale: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """
        Return a pre-built short callout in <50ms, enforcing:
        - 12s freshness (cancels stale events >12s old and avoids repeating same entry within 12s)
        - 10-15 word limit
        - Non-military style
        """
        started = time.perf_counter()
        now = float(self._now_mono())

        if not allow_stale and event_ts_mono is not None:
            if (now - float(event_ts_mono)) > self.freshness_seconds:
                return None

        if enemy_name:
            enemy_key = str(enemy_name).strip().lower()
            # Check learned callout entries first
            learned_id = f"enemy_{enemy_key}"
            if learned_id in self._entries:
                entry = self._entries[learned_id]
                if (now - entry.last_used_mono) >= self.freshness_seconds:
                    entry.last_used_mono = now
                    self._last_any_callout_mono = now
                    return {
                        "id": entry.callout_id,
                        "category": entry.category,
                        "text": entry.text,
                        "emotion": entry.emotion,
                        "clip_id": entry.clip_id or entry.callout_id,
                        "has_audio": bool(entry.audio_bytes),
                        "latency_ms": round((time.perf_counter() - started) * 1000.0, 3),
                    }
            # Fallback to enemy lexicon string
            for key, phrase in self._enemy_lexicon.items():
                if key in enemy_key or enemy_key in key:
                    return {
                        "id": f"lex_{key}",
                        "category": category or "danger",
                        "text": phrase,
                        "emotion": "surprised",
                        "clip_id": None,
                        "has_audio": False,
                        "latency_ms": round((time.perf_counter() - started) * 1000.0, 3),
                    }

        cat = str(category or "").strip().lower()
        candidates = [
            e for e in self._entries.values()
            if (not cat or e.category == cat)
            and (now - e.last_used_mono) >= self.freshness_seconds
        ]
        if not candidates and cat:
            candidates = [
                e for e in self._entries.values()
                if e.category in ("danger", "spotted", "cover")
                and (now - e.last_used_mono) >= self.freshness_seconds
            ]
        if not candidates:
            return None

        # Prefer entries with pre-synthesized audio, then least recently used
        candidates.sort(key=lambda e: (0 if e.audio_bytes else 1, e.last_used_mono))
        chosen = candidates[0]
        chosen.last_used_mono = now
        self._last_any_callout_mono = now
        return {
            "id": chosen.callout_id,
            "category": chosen.category,
            "text": chosen.text,
            "emotion": chosen.emotion,
            "clip_id": chosen.clip_id or chosen.callout_id,
            "has_audio": bool(chosen.audio_bytes),
            "latency_ms": round((time.perf_counter() - started) * 1000.0, 3),
        }

    def upsert_callout(
        self,
        *,
        callout_id: Optional[str] = None,
        category: str = "danger",
        text: str,
        emotion: str = "surprised",
        game_id: Optional[str] = None,
        learned: bool = True,
        queue_tts: bool = True,
    ) -> CalloutEntry:
        cid = (callout_id or f"custom_{uuid.uuid4().hex[:8]}").strip().lower()
        clean_text = enforce_combat_word_limit(text, max_words=self.max_words)
        clean_emotion = (emotion or "surprised").strip().lower()
        prev = self._entries.get(cid)
        entry = CalloutEntry(
            callout_id=cid,
            category=(category or "danger").strip().lower(),
            text=clean_text,
            emotion=clean_emotion,
            clip_id=cid,
            learned=learned,
            game_id=game_id,
        )
        if prev is not None and prev.text == clean_text and prev.emotion == clean_emotion and prev.audio_bytes:
            entry.audio_bytes = prev.audio_bytes
        elif prev is not None:
            self._remove_cached_audio(cid)
        self._entries[cid] = entry
        self._save_lexicon()
        if queue_tts:
            self._enqueue_tts(entry)
        return entry

    def delete_callout(self, callout_id: str) -> bool:
        removed = self._entries.pop(callout_id, None) is not None
        if removed:
            self._remove_cached_audio(callout_id)
            self._save_lexicon()
        return removed

    def learn_enemy(
        self,
        enemy_name: str,
        *,
        threat_level: str = "danger",
        game_id: Optional[str] = None,
        custom_phrase: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Dynamically add a new enemy/threat callout and queue background Qwen3-TTS pre-synthesis."""
        raw_name = str(enemy_name or "").strip()
        if not raw_name:
            raise ValueError("enemy_name is required")
        key = raw_name.lower()
        if custom_phrase:
            phrase = enforce_combat_word_limit(custom_phrase, max_words=self.max_words)
        else:
            phrase = enforce_combat_word_limit(
                f"Осторожно, {raw_name} рядом — берегись!",
                max_words=self.max_words,
            )

        self._enemy_lexicon[key] = phrase
        entry = self.upsert_callout(
            callout_id=f"enemy_{key}",
            category=threat_level or "danger",
            text=phrase,
            emotion="surprised" if threat_level == "danger" else "worried",
            game_id=game_id,
            learned=True,
            queue_tts=True,
        )
        return {
            "enemy_name": raw_name,
            "phrase": phrase,
            "callout": entry.to_dict(),
            "queued_for_tts": True,
            "queue_size": len(self._prefetch_queue),
        }

    def _enqueue_tts(self, entry: CalloutEntry) -> None:
        item = {
            "callout_id": entry.callout_id,
            "text": entry.text,
            "emotion": entry.emotion,
            "queued_at": time.time(),
            "status": "queued",
        }
        self._prefetch_queue.append(item)
        if len(self._prefetch_queue) > 100:
            self._prefetch_queue = self._prefetch_queue[-100:]

        # Schedule background synthesis only if an event loop is running and VoiceService is attached
        if self.voice_service is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._synthesize_entry_bg(entry, item))
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _synthesize_entry_bg(self, entry: CalloutEntry, queue_item: Dict[str, Any]) -> None:
        if self.voice_service is None:
            return
        try:
            res = await self.voice_service.synthesize_with_meta(
                text=entry.text,
                emotion=entry.emotion,
                force=False,
            )
            if not res.get("skipped") and res.get("audio"):
                self.store_clip_audio(entry.callout_id, res["audio"])
                queue_item["status"] = "ready"
            else:
                queue_item["status"] = res.get("reason") or "skipped"
        except Exception as exc:
            queue_item["status"] = f"error:{type(exc).__name__}"

    async def warm_pool_async(self, limit: int = 8) -> int:
        """Warm top callouts via VoiceService when TTS is available & not silent."""
        if self.voice_service is None or getattr(self.voice_service, "silent_mode", True):
            return 0
        warmed = 0
        for entry in list(self._entries.values())[: max(0, int(limit))]:
            if entry.audio_bytes is not None:
                continue
            try:
                res = await self.voice_service.synthesize_with_meta(text=entry.text, emotion=entry.emotion)
                if not res.get("skipped") and res.get("audio"):
                    self.store_clip_audio(entry.callout_id, res["audio"])
                    warmed += 1
            except Exception:
                break
        return warmed
