"""Scripted event pregenerator: parses .txt/.yaml events, rewrites in Monika's voice, pre-caches TTS."""
from __future__ import annotations

import logging
from pathlib import Path
import re
from typing import Any, Dict, List, Optional

import yaml

from backend.gaming.adapter_api import NonMilitaryStyleChecker
from backend.gaming.callout_pool import CalloutPool, enforce_combat_word_limit

logger = logging.getLogger("monika.gaming.pregenerator")

_TAGGED_LINE_RE = re.compile(r"^\[(?P<id>[a-zA-Z0-9_.-]+)(?:\|(?P<emotion>[a-zA-Z0-9_-]+))?\]\s*(?P<text>.+)$")
_SPEAKER_LINE_RE = re.compile(r"^(?P<speaker>[^:\n]{1,40}):\s*(?P<text>.+)$")


class EventPregenerator:
    """
    Parses scripted event files (.txt / .yaml), rewrites original military/NPC lines
    into Monika's warm non-military style, and pre-caches them into CalloutPool / VoiceService.
    """

    def __init__(
        self,
        *,
        callout_pool: Optional[CalloutPool] = None,
        voice_service: Optional[Any] = None,
        llm_client: Optional[Any] = None,
    ) -> None:
        self.callout_pool = callout_pool
        self.voice_service = voice_service
        self.llm_client = llm_client

    @staticmethod
    def rewrite_in_monika_voice(original_text: str) -> str:
        """Rewrite dry/original character lines into warm, human non-military Monika phrasing."""
        text = NonMilitaryStyleChecker.humanize(str(original_text or "").strip())
        # Replace dry command openings with Monika's warm voice if present
        replacements = (
            (re.compile(r"\bприказываю\b", re.I), "давай лучше"),
            (re.compile(r"\bвыполнять\b", re.I), "попробуем"),
            (re.compile(r"\bбойцы\b", re.I), "ребята"),
            (re.compile(r"\bпротивник\s+уничтожен\b", re.I), "всё, отбились!"),
            (re.compile(r"\bатакуем\b", re.I), "нападаем!"),
        )
        for pat, repl in replacements:
            text = pat.sub(repl, text)
        return enforce_combat_word_limit(text, max_words=15)

    def parse_script_text(self, raw_text: str, *, fmt: str = "txt") -> List[Dict[str, Any]]:
        content = str(raw_text or "").strip()
        if not content:
            return []

        if fmt.lower() in ("yaml", "yml"):
            parsed = yaml.safe_load(content) or {}
            items = parsed.get("events", parsed) if isinstance(parsed, dict) else parsed
            out: List[Dict[str, Any]] = []
            if isinstance(items, list):
                for idx, item in enumerate(items, start=1):
                    if isinstance(item, dict) and item.get("text"):
                        out.append({
                            "id": str(item.get("id") or f"evt_{idx}"),
                            "emotion": str(item.get("emotion") or "surprised"),
                            "category": str(item.get("category") or "scripted"),
                            "original_text": str(item["text"]).strip(),
                        })
            return out

        events: List[Dict[str, Any]] = []
        for idx, raw_line in enumerate(content.splitlines(), start=1):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            m = _TAGGED_LINE_RE.match(line)
            if m:
                events.append({
                    "id": m.group("id").strip(),
                    "emotion": (m.group("emotion") or "surprised").strip().lower(),
                    "category": "scripted",
                    "original_text": m.group("text").strip(),
                })
                continue
            sm = _SPEAKER_LINE_RE.match(line)
            if sm:
                speaker = sm.group("speaker").strip().lower().replace(" ", "_")
                events.append({
                    "id": f"evt_{idx}_{speaker[:16]}",
                    "emotion": "surprised",
                    "category": "scripted",
                    "original_text": sm.group("text").strip(),
                })
                continue
            events.append({
                "id": f"evt_{idx}",
                "emotion": "surprised",
                "category": "scripted",
                "original_text": line,
            })
        return events

    async def pregenerate_from_text(
        self,
        raw_text: str,
        *,
        game_id: str,
        fmt: str = "txt",
        synthesize_audio: bool = False,
    ) -> Dict[str, Any]:
        parsed = self.parse_script_text(raw_text, fmt=fmt)
        prepared: List[Dict[str, Any]] = []
        synthesized = 0

        for item in parsed:
            rewritten = self.rewrite_in_monika_voice(item["original_text"])
            cid = f"{game_id}_{item['id']}".lower()
            entry_info = {
                "id": cid,
                "original_text": item["original_text"],
                "monika_text": rewritten,
                "emotion": item["emotion"],
                "audio_cached": False,
            }
            if self.callout_pool is not None:
                entry = self.callout_pool.upsert_callout(
                    callout_id=cid,
                    category=item.get("category") or "scripted",
                    text=rewritten,
                    emotion=item["emotion"],
                    game_id=game_id,
                    learned=True,
                    queue_tts=synthesize_audio,
                )
                if synthesize_audio and self.voice_service is not None and not getattr(self.voice_service, "silent_mode", True):
                    try:
                        res = await self.voice_service.synthesize_with_meta(text=rewritten, emotion=item["emotion"])
                        if not res.get("skipped") and res.get("audio"):
                            self.callout_pool.store_clip_audio(entry.callout_id, res["audio"])
                            entry_info["audio_cached"] = True
                            synthesized += 1
                    except Exception:
                        pass
            prepared.append(entry_info)

        return {
            "game_id": game_id,
            "parsed_count": len(parsed),
            "synthesized_count": synthesized,
            "events": prepared,
        }

    async def pregenerate_from_file(self, path: Path, *, game_id: str, synthesize_audio: bool = False) -> Dict[str, Any]:
        fmt = "yaml" if path.suffix.lower() in (".yaml", ".yml") else "txt"
        raw = path.read_text(encoding="utf-8")
        return await self.pregenerate_from_text(raw, game_id=game_id, fmt=fmt, synthesize_audio=synthesize_audio)
