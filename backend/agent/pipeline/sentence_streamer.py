"""Variant-B per-box SSE streamer and Ren'Py tag sanitizer for TTS."""
from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
import inspect
import json
import logging
import re
import uuid
from typing import Any, AsyncIterator, Callable, Dict, List, Optional

from backend.agent.engine.speech_arbiter import SpeechArbiter, SpeechPreemptedError, SpeechPriority

logger = logging.getLogger("monika.pipeline.sentence_streamer")

_RENPY_BRACE_RE = re.compile(r"\{[^{}]*\}")
_RENPY_BRACKET_RE = re.compile(r"\[[^\[\]]*\]")
_WHITESPACE_RE = re.compile(r"\s+")


def strip_renpy_tags_for_tts(text: str) -> str:
    """Strip Ren'Py formatting/interpolation tags ({i}, {w=...}, [...]) before TTS synthesis."""
    cleaned = str(text or "")
    if not cleaned:
        return ""
    for _ in range(3):
        next_val = _RENPY_BRACE_RE.sub("", cleaned)
        next_val = _RENPY_BRACKET_RE.sub("", next_val)
        if next_val == cleaned:
            break
        cleaned = next_val
    cleaned = cleaned.replace("{", "").replace("}", "").replace("[", "").replace("]", "")
    return _WHITESPACE_RE.sub(" ", cleaned).strip()


def format_sse_frame(event_name: str, data: Dict[str, Any]) -> str:
    """Format a single Server-Sent Events frame."""
    return f"event: {event_name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _extract_turn_payload(result: Any, turn_id: str) -> Dict[str, Any]:
    """Normalize TurnResult or legacy response dict into a uniform box/actions/done structure."""
    if isinstance(result, dict):
        raw_boxes = result.get("segments") or result.get("dialogues") or []
        fallback_text = str(result.get("response") or result.get("text") or "").strip()
        default_sprite = str(result.get("expression") or "1eua")
        default_emo = str(result.get("emotion") or "smile")
        actions = list(result.get("actions") or [])
        eff_turn_id = str(result.get("turn_id") or turn_id or result.get("trace_id") or result.get("message_id") or "")
        done_meta = {
            "turn_id": eff_turn_id,
            "message_id": str(result.get("message_id") or ""),
            "trace_id": str(result.get("trace_id") or ""),
            "expression": default_sprite,
            "emotion": default_emo,
            "triggers": list(result.get("triggers") or []),
            "await_input": bool(result.get("await_input", False)),
            "tools_used": list(result.get("tools_used") or []),
            "pending_approvals": list(result.get("pending_approvals") or []),
            "milestone_affection_gain": int(result.get("milestone_affection_gain", 0) or 0),
        }
    else:
        meta = getattr(result, "metadata", None) or {}
        raw_boxes = (
            getattr(result, "dialogues", None)
            or getattr(result, "segments", None)
            or meta.get("segments")
            or []
        )
        fallback_text = str(getattr(result, "text", None) or getattr(result, "response", None) or "").strip()
        default_sprite = str(getattr(result, "expression", None) or meta.get("expression") or "1eua")
        default_emo = str(getattr(result, "emotion", None) or meta.get("emotion") or "smile")
        actions = list(getattr(result, "actions", None) or meta.get("actions") or [])
        eff_turn_id = str(getattr(result, "turn_id", None) or turn_id or "")
        done_meta = {
            "turn_id": eff_turn_id,
            "message_id": str(getattr(result, "message_id", None) or meta.get("message_id") or ""),
            "trace_id": str(getattr(result, "trace_id", None) or meta.get("trace_id") or ""),
            "expression": default_sprite,
            "emotion": default_emo,
            "triggers": list(getattr(result, "triggers", None) or meta.get("triggers") or []),
            "await_input": bool(getattr(result, "await_input", False) or meta.get("await_input", False)),
            "tools_used": list(getattr(result, "tools_used", None) or meta.get("tools_used") or []),
            "pending_approvals": list(getattr(result, "pending_approvals", None) or meta.get("pending_approvals") or []),
            "milestone_affection_gain": int(meta.get("milestone_affection_gain", 0) or 0),
        }

    boxes: List[Dict[str, Any]] = []
    for seg in raw_boxes:
        if not isinstance(seg, dict):
            continue
        txt = str(seg.get("text") or "")
        if not txt.strip():
            continue
        boxes.append(
            {
                "text": txt,
                "sprite": str(seg.get("sprite") or seg.get("expression") or default_sprite),
                "pose": seg.get("pose"),
                "keep": bool(seg.get("keep", seg.get("keep_expression", False))),
                "emo": str(seg.get("emo") or seg.get("emotion") or default_emo),
                "tts_silent": bool(seg.get("tts_silent", False)),
            }
        )

    if not boxes and fallback_text:
        boxes.append(
            {
                "text": fallback_text,
                "sprite": default_sprite,
                "pose": None,
                "keep": False,
                "emo": default_emo,
                "tts_silent": False,
            }
        )

    done_meta["boxes_count"] = len(boxes)
    return {
        "turn_id": eff_turn_id or f"turn_{uuid.uuid4().hex[:12]}",
        "boxes": boxes,
        "actions": actions,
        "done": done_meta,
    }


def _supports_kwarg(fn: Any, kwarg_name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return kwarg_name in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


def _register_voice_clip(voice_service: Any, text: str, emotion: str, audio_bytes: bytes) -> str:
    """Store synthesized WAV bytes into VoiceService batch clip cache and return clip URL."""
    clip_id = uuid.uuid4().hex[:16]
    batch_clips = getattr(voice_service, "_batch_clips", None)
    if isinstance(batch_clips, dict):
        try:
            from backend.voice.service import _BatchClip

            if hasattr(voice_service, "_prune_batch_clips"):
                voice_service._prune_batch_clips()
            clip = _BatchClip(clip_id=clip_id, text=text, emotion=emotion, priority="high")
            clip.audio = audio_bytes
            clip.done_event.set()
            batch_clips[clip_id] = clip
        except Exception as exc:
            logger.debug("Failed to cache batch clip %s: %s", clip_id, exc)
    return f"/api/voice/clip/{clip_id}"


class SentenceBoxStreamer:
    """Streams ordered dialogue boxes with bounded parallel HIGH-priority TTS synthesis."""

    def __init__(
        self,
        voice_service: Optional[Any] = None,
        speech_arbiter: Optional[SpeechArbiter] = None,
        *,
        max_concurrency: int = 3,
    ) -> None:
        self.voice_service = voice_service
        self.speech_arbiter = speech_arbiter
        self.max_concurrency = max(1, int(max_concurrency))

    async def _is_disconnected(self, disconnect_check: Optional[Callable[[], Any]]) -> bool:
        if disconnect_check is None:
            return False
        try:
            res = disconnect_check()
            if inspect.isawaitable(res):
                res = await res
            return bool(res)
        except Exception:
            return False

    async def _synthesize_box(self, clean_text: str, emotion: str) -> Optional[str]:
        vs = self.voice_service
        if vs is None or not clean_text:
            return None

        synth_fn = getattr(vs, "synthesize_with_meta", None) or getattr(vs, "synthesize", None)
        if synth_fn is None:
            return None

        kwargs: Dict[str, Any] = {"text": clean_text, "emotion": emotion}
        if _supports_kwarg(synth_fn, "priority"):
            kwargs["priority"] = "high"

        res = synth_fn(**kwargs)
        if inspect.isawaitable(res):
            res = await res

        if isinstance(res, str):
            return res.strip() or None
        if isinstance(res, dict):
            if res.get("skipped"):
                return None
            if res.get("audio_url"):
                return str(res["audio_url"])
            audio = res.get("audio")
            if isinstance(audio, (bytes, bytearray)) and len(audio) > 0:
                return _register_voice_clip(vs, clean_text, emotion, bytes(audio))
            return None
        if isinstance(res, (bytes, bytearray)) and len(res) > 0:
            return _register_voice_clip(vs, clean_text, emotion, bytes(res))
        return None

    async def stream_turn(
        self,
        result: Any,
        *,
        silent_mode: bool = False,
        turn_id: str = "",
        disconnect_check: Optional[Callable[[], Any]] = None,
    ) -> AsyncIterator[Dict[str, Any]]:
        """Yield ordered box_ready, optional actions, and done SSE event payloads."""
        parsed = _extract_turn_payload(result, turn_id)
        boxes: List[Dict[str, Any]] = parsed["boxes"]
        actions: List[str] = parsed["actions"]
        eff_turn_id: str = parsed["turn_id"]

        vs = self.voice_service
        vs_silent = (getattr(vs, "_silent_mode", None) is True) or (getattr(vs, "silent_mode", None) is True)
        tts_enabled = (not silent_mode) and (vs is not None) and (not vs_silent) and bool(boxes)

        if not tts_enabled:
            for idx, box in enumerate(boxes):
                if await self._is_disconnected(disconnect_check):
                    return
                yield {
                    "event": "box_ready",
                    "data": {
                        "index": idx,
                        "text": box["text"],
                        "sprite": box["sprite"],
                        "pose": box["pose"],
                        "keep": box["keep"],
                        "audio_url": None,
                    },
                }
        else:
            sem = asyncio.Semaphore(self.max_concurrency)

            async def _synth_worker(box: Dict[str, Any]) -> Optional[str]:
                if box.get("tts_silent"):
                    return None
                clean_text = strip_renpy_tags_for_tts(box["text"])
                if not clean_text:
                    return None
                try:
                    async with sem:
                        return await self._synthesize_box(clean_text, emotion=box["emo"])
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.debug("Box TTS synthesis failed, degrading to text-only: %s", exc)
                    return None

            async with AsyncExitStack() as stack:
                preempted = False
                if self.speech_arbiter is not None:
                    try:
                        await stack.enter_async_context(
                            self.speech_arbiter.acquire_speech(SpeechPriority.HIGH, eff_turn_id)
                        )
                    except SpeechPreemptedError:
                        preempted = True

                if preempted:
                    for idx, box in enumerate(boxes):
                        if await self._is_disconnected(disconnect_check):
                            return
                        yield {
                            "event": "box_ready",
                            "data": {
                                "index": idx,
                                "text": box["text"],
                                "sprite": box["sprite"],
                                "pose": box["pose"],
                                "keep": box["keep"],
                                "audio_url": None,
                            },
                        }
                else:
                    tasks = [asyncio.create_task(_synth_worker(box)) for box in boxes]
                    try:
                        for idx, (box, task) in enumerate(zip(boxes, tasks)):
                            while not task.done():
                                if await self._is_disconnected(disconnect_check):
                                    for pending in tasks:
                                        if not pending.done():
                                            pending.cancel()
                                    await asyncio.gather(*tasks, return_exceptions=True)
                                    return
                                done, _ = await asyncio.wait({task}, timeout=0.05)
                                if done:
                                    break

                            try:
                                audio_url = await task
                            except asyncio.CancelledError:
                                raise
                            except Exception as exc:
                                logger.debug("Box %d TTS task error: %s", idx, exc)
                                audio_url = None

                            yield {
                                "event": "box_ready",
                                "data": {
                                    "index": idx,
                                    "text": box["text"],
                                    "sprite": box["sprite"],
                                    "pose": box["pose"],
                                    "keep": box["keep"],
                                    "audio_url": audio_url,
                                },
                            }
                    finally:
                        for pending in tasks:
                            if not pending.done():
                                pending.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)

        if await self._is_disconnected(disconnect_check):
            return

        if actions:
            yield {"event": "actions", "data": {"actions": list(actions)}}

        yield {"event": "done", "data": parsed["done"]}
