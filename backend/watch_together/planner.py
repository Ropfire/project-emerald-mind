"""5-minute LookaheadPlanner: 1 LLM call per 5-min window, strict anti-spoiler barrier, quiet-pause TTS pregen, and seek reset."""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import json
import logging
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Set, Tuple
import uuid

import yaml

from backend.hygiene.prompt_fence import TrustTier, fence_external_data, strip_mas_tags
from backend.watch_together.lookahead_stt import SubtitleCue

logger = logging.getLogger("monika.watch_together.planner")

DEFAULT_TASTES_PATH = Path(__file__).resolve().parent / "monika_tastes_seed.yaml"

_PRESET_LIMITS: Dict[str, Dict[str, Any]] = {
    "Кинотеатр": {"max_remarks": 1, "min_pause_sec": 3.5, "speak_during_playback": False},
    "Уютно": {"max_remarks": 2, "min_pause_sec": 2.2, "speak_during_playback": True},
    "Посиделки": {"max_remarks": 3, "min_pause_sec": 1.5, "speak_during_playback": True},
}

_STOPWORDS_RU_EN = frozenset({
    "очень", "просто", "здесь", "когда", "чтобы", "потому", "будет", "может", "такой", "какой",
    "теперь", "потом", "вообще", "конечно", "думаю", "кажется", "смотри", "прямо", "значит",
    "about", "there", "their", "would", "could", "should", "which", "where", "think", "really",
})

# Used only while a session has no subtitles at all: keeps Monika present without inventing plot.
_NO_CUE_COMPANION_LINES = (
    "Я рядом и смотрю вместе с тобой~ Как тебе пока?",
    "Мне нравится просто сидеть так рядом с тобой.",
    "Если захочешь что-то обсудить — просто скажи мне, хорошо?",
    "Интересно, что тебя больше всего зацепит в этом видео...",
    "Я устроилась поудобнее. Смотри, я не отвлекаю?",
)


def load_monika_tastes(path: Optional[Path] = None) -> Dict[str, Any]:
    target = Path(path) if path else DEFAULT_TASTES_PATH
    if not target.is_file():
        return {"genres": {}, "presets": _PRESET_LIMITS, "moods": {}, "etiquette": {"rules": []}}
    try:
        data = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        logger.warning("Failed to load monika_tastes_seed.yaml: %s", exc)
        return {"genres": {}, "presets": _PRESET_LIMITS, "moods": {}, "etiquette": {"rules": []}}


def _extract_distinctive_tokens(text: str) -> Set[str]:
    words = re.findall(r"[A-Za-zА-Яа-яЁё0-9_-]{5,}", (text or "").lower())
    return {w for w in words if w not in _STOPWORDS_RU_EN and not w.isdigit()}


_EMOTION_EXPRESSION_MAP = {
    "smile": "1eua",
    "happy": "1hub",
    "laugh": "1hub",
    "curious": "1euc",
    "thinking": "1rtc",
    "surprise": "1wud",
    "surprised": "1wud",
    "worry": "1ekc",
    "smug": "1tku",
    "blush": "1ekbfa",
    "playful": "1eub",
    "gaze": "1eka",
    "serious": "1esc",
}

_EMOTION_ALT_SPRITES = {
    "smile": ("1eua", "1hua", "1eub"),
    "happy": ("1hub", "1hua", "1eub"),
    "laugh": ("1hub", "1hua"),
    "curious": ("1euc", "1eub", "1rtc"),
    "thinking": ("1rtc", "1euc", "1esc"),
    "surprise": ("1wud", "1wuo", "1sub"),
    "worry": ("1ekc", "1eksdla"),
    "smug": ("1tku", "1eub"),
    "blush": ("1ekbfa", "1eka"),
    "playful": ("1eub", "1hub", "1tku"),
    "gaze": ("1eka", "1eua"),
    "serious": ("1esc", "1rtc"),
}


def infer_watch_emotion(text: str, default: str = "smile") -> str:
    """Infer a lively MAS semantic emotion from remark text when LLM omits or repeats a generic tag."""
    low = (text or "").strip().lower()
    base = _normalize_semantic_emotion(default)
    if not low:
        return base
    if any(k in low for k in ("хаха", "ахах", "смешн", "угар", "ржу", "забавн", "шутк", "иронич")):
        return "laugh"
    if any(k in low for k in ("ого", "вау", "ничего себе", "неожидан", "вот это", "поворот", "невероятн", "офигеть", "ух ты")):
        return "surprise"
    if any(k in low for k in ("тревож", "страшн", "жутко", "пережива", "жаль", "груст", "печаль", "опасн", "напряж")):
        return "worry"
    if any(k in low for k in ("красн", "смущ", "обожа", "люблю", "сладк", "романт", "уютно рядом", "милый", "мило")):
        return "blush"
    if any(k in low for k in ("поддраз", "проказ", "хитр", "лукав", "пафос", "самоуверен", "ох уж", "классика", "прощай?")):
        return "smug"
    if any(k in low for k in ("почему", "зачем", "интересно", "как это", "любопытн", "узнать", "проверим", "эксперимент")):
        return "curious"
    if any(k in low for k in ("хм", "задума", "похоже", "кажется", "наверное", "логичн", "заметн", "идея")):
        return "thinking"
    if any(k in low for k in ("классн", "круто", "отлично", "здорово", "рада", "обожаю", "супер", "прекрасн")):
        return "happy"
    if any(k in low for k in ("серьёз", "важн", "напряжё", "спокойно", "тишин")):
        return "serious"
    if "!" in low and base == "smile":
        return "happy"
    if "?" in low and base == "smile":
        return "curious"
    return base


def pick_varied_mas_expression(emotion: str, last_expression: str = "") -> str:
    """Return a validated MAS expression for `emotion`, avoiding repeating `last_expression` consecutively."""
    sem = _normalize_semantic_emotion(emotion)
    candidates = _EMOTION_ALT_SPRITES.get(sem) or (_emotion_to_mas_expression(sem),)
    if last_expression and len(candidates) > 1:
        for cand in candidates:
            if cand != last_expression:
                return cand
    return candidates[0]


def _normalize_semantic_emotion(emotion: str) -> str:
    low = (emotion or "smile").strip().lower()
    if low == "surprised":
        return "surprise"
    return low if low in _EMOTION_EXPRESSION_MAP else "smile"


def _emotion_to_mas_expression(emotion: str) -> str:
    return _EMOTION_EXPRESSION_MAP.get(_normalize_semantic_emotion(emotion), "1eua")


def _emotion_intensity(emotion: str) -> float:
    sem = _normalize_semantic_emotion(emotion)
    if sem in ("surprise", "laugh", "blush"):
        return 0.85
    if sem in ("playful", "smug", "worry", "happy"):
        return 0.7
    if sem in ("curious", "thinking", "serious"):
        return 0.55
    return 0.45


def _default_gaze_target(emotion: str) -> str:
    sem = _normalize_semantic_emotion(emotion)
    if sem in ("blush", "gaze", "smug", "playful"):
        return "player"
    return "screen"


@dataclass
class PlannedRemark:
    remark_id: str
    window_index: int
    target_time_sec: float
    spoiler_horizon_sec: float
    text: str
    emotion: str = "smile"
    expression: str = "1eua"
    semantic_emotion: str = "smile"
    intensity: float = 0.45
    gaze_target: str = "screen"
    speech_mode: str = "reaction"
    delivered: bool = False
    tts_ready: bool = False
    tts_error: Optional[str] = None
    audio_bytes: Optional[bytes] = None
    tts_task: Optional[asyncio.Task] = field(default=None, repr=False)

    def to_dict(self, *, include_audio: bool = False) -> Dict[str, Any]:
        sem = _normalize_semantic_emotion(self.semantic_emotion or self.emotion)
        out: Dict[str, Any] = {
            "remark_id": self.remark_id,
            "window_index": self.window_index,
            "target_time_sec": round(self.target_time_sec, 2),
            "spoiler_horizon_sec": round(self.spoiler_horizon_sec, 2),
            "text": self.text,
            "emotion": self.emotion,
            "expression": self.expression,
            "expression_hint": self.expression,
            "semantic_emotion": sem,
            "intensity": round(float(self.intensity), 2),
            "gaze_target": self.gaze_target or _default_gaze_target(sem),
            "speech_mode": self.speech_mode or "reaction",
            "delivered": self.delivered,
            "tts_ready": self.tts_ready and self.audio_bytes is not None,
            "delivery_mode": "voice_and_text" if (self.tts_ready and self.audio_bytes is not None) else "text_only",
        }
        if include_audio and self.audio_bytes is not None:
            out["audio_b64"] = base64.b64encode(self.audio_bytes).decode("ascii")
        return out


class LookaheadPlanner:
    """
    Plans 1-2 short in-character remarks per 5-minute window with:
    - Single LLM call per 5-min window
    - Strict anti-spoiler barrier (`<= current_time`)
    - Quiet-pause placement & background Qwen3-TTS pregeneration
    - Freshness rule (text-only if TTS is not ready when timestamp hits)
    - Instant buffer reset on seek `> 10s`, warm smile without repeat on `-10..-45s` rewind
    """

    def __init__(
        self,
        *,
        llm_client: Optional[Any] = None,
        voice_service: Optional[Any] = None,
        tastes: Optional[Dict[str, Any]] = None,
        window_seconds: float = 300.0,
        seek_reset_threshold: float = 10.0,
        short_rewind_min: float = 10.0,
        short_rewind_max: float = 45.0,
    ) -> None:
        self.llm_client = llm_client
        self.voice_service = voice_service
        self.tastes = tastes if isinstance(tastes, dict) else load_monika_tastes()
        self.window_seconds = max(30.0, float(window_seconds))
        self.seek_reset_threshold = max(2.0, float(seek_reset_threshold))
        self.short_rewind_min = max(2.0, float(short_rewind_min))
        self.short_rewind_max = max(self.short_rewind_min + 1.0, float(short_rewind_max))

        self._media_key: Optional[str] = None
        self._expected_pos_sec: float = 0.0
        self._planned_windows: Set[int] = set()
        self._window_cue_counts: Dict[int, int] = {}
        self._window_last_plan_ts: Dict[int, float] = {}
        self._companion_buckets: Set[int] = set()
        self._planned_remarks: List[PlannedRemark] = []
        self._delivered_windows_ts: List[float] = []
        self._tts_semaphore: Optional[asyncio.Semaphore] = None
        self.llm_calls_count: int = 0
        self.buffer_resets_count: int = 0

    @staticmethod
    def filter_cues_up_to(cues: List[SubtitleCue], max_time_sec: float) -> List[SubtitleCue]:
        """Strict anti-spoiler barrier: return only cues starting at or before `max_time_sec`."""
        limit = float(max_time_sec)
        return [c for c in (cues or []) if c.start_sec <= limit]

    @staticmethod
    def find_quiet_pauses(
        cues: List[SubtitleCue],
        window_start: float,
        window_end: float,
        min_gap_seconds: float = 2.2,
    ) -> List[Tuple[float, float, float]]:
        """Find silent gaps inside `[window_start, window_end]` as `(gap_start, gap_end, midpoint)`."""
        in_win = sorted(
            [c for c in (cues or []) if c.end_sec >= window_start and c.start_sec <= window_end],
            key=lambda c: (c.start_sec, c.end_sec),
        )
        pauses: List[Tuple[float, float, float]] = []
        cursor = float(window_start)
        for c in in_win:
            gap = c.start_sec - cursor
            if gap >= min_gap_seconds:
                # Place remark slightly after silence begins (leaving 0.4s breathing room)
                target = min(c.start_sec - 0.3, cursor + min(1.5, gap * 0.45))
                pauses.append((round(cursor, 2), round(c.start_sec, 2), round(max(cursor, target), 2)))
            cursor = max(cursor, c.end_sec)

        tail_gap = float(window_end) - cursor
        if tail_gap >= min_gap_seconds:
            target = min(float(window_end) - 0.5, cursor + 1.2)
            pauses.append((round(cursor, 2), round(window_end, 2), round(max(cursor, target), 2)))

        if not pauses and in_win:
            # Fallback: pick natural end of first half / second half cues if speech is dense
            mid_cue = in_win[len(in_win) // 2]
            t = round(min(float(window_end), mid_cue.end_sec + 0.3), 2)
            pauses.append((round(mid_cue.end_sec, 2), round(t + 1.0, 2), t))

        pauses.sort(key=lambda item: -(item[1] - item[0]))
        return pauses

    def build_spoiler_safe_context(
        self,
        cues: List[SubtitleCue],
        current_time_sec: float,
        *,
        tail_cues: int = 12,
    ) -> str:
        """Build transcript snippet strictly `<= current_time_sec` (never reveals future subtitles)."""
        safe = self.filter_cues_up_to(cues, current_time_sec)
        recent = safe[-max(1, int(tail_cues)) :] if safe else []
        return "\n".join(f"[{int(c.start_sec // 60):02d}:{int(c.start_sec % 60):02d}] {c.text}" for c in recent)

    def _taste_hint_for_genre(self, genre: str) -> str:
        genres = (self.tastes or {}).get("genres") or {}
        low = (genre or "").strip().lower()
        for k, meta in genres.items():
            if k in low or low in k:
                return str((meta or {}).get("style_hint") or "")
        if "хоррор" in low or "ужас" in low:
            return str((genres.get("horror") or {}).get("style_hint") or "")
        if "роман" in low:
            return str((genres.get("romance") or {}).get("style_hint") or "")
        if "аниме" in low:
            return str((genres.get("anime") or {}).get("style_hint") or "")
        if "фантаст" in low or "sci" in low:
            return str((genres.get("scifi") or {}).get("style_hint") or "")
        return ""

    @staticmethod
    def _is_music_only(genre: str) -> bool:
        low = (genre or "").strip().lower()
        return any(tok in low for tok in ("music", "клип", "концерт", "mv", "music_video"))

    @staticmethod
    def _parse_companion_reply(raw_text: str) -> Tuple[str, str]:
        clean = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw_text or "").strip(), flags=re.IGNORECASE)
        if not clean.startswith("{") and "{" in clean and "}" in clean:
            clean = clean[clean.find("{"): clean.rfind("}") + 1]
        text = ""
        emotion = "smile"
        try:
            obj = json.loads(clean)
        except Exception:
            obj = None
        if isinstance(obj, dict):
            items = obj.get("remarks")
            if isinstance(items, list) and items and isinstance(items[0], dict):
                text = str(items[0].get("text") or "").strip()
                emotion = str(items[0].get("emotion") or emotion).strip().lower()
            if not text:
                text = str(obj.get("text") or obj.get("remark") or "").strip()
                emotion = str(obj.get("emotion") or emotion).strip().lower()
        if not text and obj is None:
            text = clean
        if text:
            text = re.split(r"(?<=[.!?…])\s+", text)[0].strip()[:220]
        return text, (emotion or "smile")

    async def _plan_companion_fallback(
        self,
        *,
        window_idx: int,
        window_start: float,
        window_end: float,
        current_time_sec: float,
        title: str,
        preset: str,
        mood: str,
        is_18_plus: bool,
        guest_mode: bool,
        pregen_tts: bool,
        visual_context: str = "",
        on_tts_ready: Optional[Callable[[PlannedRemark], None]] = None,
    ) -> Dict[str, Any]:
        target_ts = min(float(window_end) - 1.0, max(float(current_time_sec) + 25.0, float(window_start) + 25.0))
        target_ts = max(float(current_time_sec), target_ts)
        spice_rule = (
            "Можно слегка и игриво поддразнить игрока (режим 18+ активен, гостей нет)."
            if (is_18_plus and not guest_mode)
            else "Строго без 18+ намёков (обычный/гостевой безопасный режим)."
        )
        safe_title = fence_external_data(
            strip_mas_tags(title or "видео"),
            tier=TrustTier.TIER_C_UNTRUSTED,
            source="watch_title",
            max_chars=180,
        ).text
        safe_visual = (
            fence_external_data(
                strip_mas_tags(visual_context),
                tier=TrustTier.TIER_C_UNTRUSTED,
                source="watch_visual",
                max_chars=320,
            ).text
            if visual_context
            else ""
        )
        vis_line = (
            f"Что сейчас видно на экране (опора без выдумывания):\n{safe_visual}\n"
            if safe_visual
            else "Субтитров и текста сцен сейчас нет, поэтому ты НЕ знаешь сюжет. Не придумывай события, имена и детали и не делай спойлеры.\n"
        )
        prompt = (
            f"Ты Моника, вы вместе с игроком смотрите:\n{safe_title}\n(режим: {preset}, настроение: {mood}).\n"
            f"{vis_line}"
            f"{spice_rule}\n"
            "Дай одну короткую тёплую реплику-реакцию или поддерживающую фразу (одно предложение, до 120 символов), "
            "чтобы игроку было приятно смотреть вместе с тобой.\n"
            'Верни ТОЛЬКО валидный JSON: {"text": "...", "emotion": "smile|happy|laugh|curious|thinking|surprise|worry|smug|blush|playful|gaze|serious"}'
        )
        raw_resp: Any = ""
        if self.llm_client is not None and hasattr(self.llm_client, "generate"):
            self.llm_calls_count += 1
            try:
                from backend.hygiene.budget import scoped_llm_channel
                with scoped_llm_channel("watch_together"):
                    raw_resp = await self.llm_client.generate(
                        [{"role": "user", "content": prompt}],
                        temperature=0.7,
                        max_tokens=160,
                        channel="watch_together",
                    )
            except Exception:
                try:
                    raw_resp = await self.llm_client.generate(
                        [{"role": "user", "content": prompt}],
                        temperature=0.7,
                        max_tokens=160,
                    )
                except Exception:
                    raw_resp = ""
        text, emotion = self._parse_companion_reply(str(raw_resp or ""))
        if not text:
            idx = int(window_idx) % len(_NO_CUE_COMPANION_LINES)
            text = _NO_CUE_COMPANION_LINES[idx]
            emotion = ("smile", "curious", "playful")[idx % 3]
        text = strip_mas_tags(text).strip() or _NO_CUE_COMPANION_LINES[0]
        sem_emotion = infer_watch_emotion(text, default=emotion)
        last_expr = self._planned_remarks[-1].expression if self._planned_remarks else ""
        rem = PlannedRemark(
            remark_id=uuid.uuid4().hex[:12],
            window_index=window_idx,
            target_time_sec=round(target_ts, 2),
            spoiler_horizon_sec=round(target_ts, 2),
            text=text,
            emotion=sem_emotion,
            expression=pick_varied_mas_expression(sem_emotion, last_expr),
            semantic_emotion=sem_emotion,
            intensity=_emotion_intensity(sem_emotion),
            gaze_target=_default_gaze_target(sem_emotion),
            speech_mode="companion",
        )
        self._planned_remarks.append(rem)
        if pregen_tts:
            self._schedule_tts_pregen(rem, on_ready=on_tts_ready)
        return {
            "planned": True,
            "reason": "no_cues_companion",
            "window_index": window_idx,
            "window_start": window_start,
            "window_end": window_end,
            "remarks": [rem.to_dict()],
        }

    def reset_buffer(self, *, reason: str = "reset") -> None:
        """Cancel all pending background TTS tasks and clear planned remarks immediately."""
        for rem in self._planned_remarks:
            if rem.tts_task is not None and not rem.tts_task.done():
                rem.tts_task.cancel()
        self._planned_remarks.clear()
        self._planned_windows.clear()
        self._window_cue_counts.clear()
        self._window_last_plan_ts.clear()
        self._companion_buckets.clear()
        self.buffer_resets_count += 1
        logger.debug("LookaheadPlanner buffer reset (%s)", reason)

    def on_position_update(self, media_key: str, new_pos_sec: float) -> Dict[str, Any]:
        """
        Track playback position and react to forward/backward seeks:
        - `|delta| > 10s` (except short rewind `-10..-45s`) -> instant buffer reset.
        - `-45s <= delta <= -10s` -> warm smile without repeating old remarks.
        """
        new_pos = max(0.0, float(new_pos_sec))
        if self._media_key != media_key:
            self._media_key = media_key
            self._expected_pos_sec = new_pos
            self._delivered_windows_ts.clear()
            self.reset_buffer(reason="media_changed")
            return {"event": "media_init", "delta_sec": 0.0, "buffer_reset": True}

        delta = new_pos - self._expected_pos_sec
        self._expected_pos_sec = new_pos

        if -self.short_rewind_max <= delta <= -self.short_rewind_min:
            # Short rewind (-10..-45s): do not repeat already-delivered remarks; show warm smile.
            return {
                "event": "short_rewind",
                "delta_sec": round(delta, 2),
                "buffer_reset": False,
                "reaction": "warm_smile",
                "expression": "1hub",
                "emotion": "smile",
            }

        if abs(delta) > self.seek_reset_threshold:
            self.reset_buffer(reason=f"seek_{delta:+.1f}s")
            return {
                "event": "seek_reset",
                "delta_sec": round(delta, 2),
                "buffer_reset": True,
            }

        return {"event": "tick", "delta_sec": round(delta, 2), "buffer_reset": False}

    def _schedule_tts_pregen(
        self,
        remark: PlannedRemark,
        *,
        force: bool = False,
        on_ready: Optional[Callable[[PlannedRemark], None]] = None,
    ) -> None:
        vs = self.voice_service
        if vs is None or not hasattr(vs, "synthesize_with_meta"):
            return
        # Limit queued background TTS tasks so RTX 3060 stays responsive for live `discuss_now()`
        pending = sum(
            1 for r in self._planned_remarks
            if r.tts_task is not None and not r.tts_task.done()
        )
        if pending >= 2:
            return

        async def _pregen() -> None:
            if self._tts_semaphore is None:
                self._tts_semaphore = asyncio.Semaphore(1)
            try:
                async with self._tts_semaphore:
                    res = await asyncio.wait_for(
                        vs.synthesize_with_meta(
                            text=remark.text,
                            emotion=remark.emotion,
                            force=force,
                        ),
                        timeout=35.0,
                    )
                if isinstance(res, dict) and not res.get("skipped") and res.get("audio"):
                    remark.audio_bytes = res["audio"]
                    remark.tts_ready = True
                    if on_ready is not None:
                        try:
                            on_ready(remark)
                        except Exception:
                            pass
                elif isinstance(res, dict) and res.get("skipped"):
                    remark.tts_error = str(res.get("reason") or "skipped")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                remark.tts_error = str(exc)
                logger.debug("Background TTS pregen skipped for %s: %s", remark.remark_id, exc)

        try:
            loop = asyncio.get_running_loop()
            remark.tts_task = loop.create_task(_pregen())
        except RuntimeError:
            pass

    @staticmethod
    def _contains_future_spoiler(
        remark_text: str,
        target_ts: float,
        window_cues: List[SubtitleCue],
        past_context_text: str,
    ) -> bool:
        """
        Strict anti-spoiler check: reject remark if it uses distinctive tokens that ONLY
        exist in cues strictly AFTER `target_ts`.
        """
        past_tokens = _extract_distinctive_tokens(past_context_text)
        for c in window_cues:
            if c.start_sec <= target_ts:
                past_tokens |= _extract_distinctive_tokens(c.text)

        future_tokens: Set[str] = set()
        for c in window_cues:
            if c.start_sec > target_ts:
                future_tokens |= _extract_distinctive_tokens(c.text)

        future_only = future_tokens - past_tokens
        if not future_only:
            return False
        remark_tokens = _extract_distinctive_tokens(remark_text)
        overlap = remark_tokens & future_only
        return len(overlap) > 0

    def _parse_llm_remarks(
        self,
        raw_text: str,
        *,
        window_idx: int,
        pauses: List[Tuple[float, float, float]],
        window_cues: List[SubtitleCue],
        past_context_text: str,
        max_remarks: int,
        window_start: float,
        window_end: float,
    ) -> List[PlannedRemark]:
        clean = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw_text or "").strip(), flags=re.IGNORECASE)
        if not clean.startswith("{") and "{" in clean and "}" in clean:
            clean = clean[clean.find("{") : clean.rfind("}") + 1]

        parsed_items: List[Dict[str, Any]] = []
        try:
            obj = json.loads(clean)
            if isinstance(obj, dict) and isinstance(obj.get("remarks"), list):
                parsed_items = [x for x in obj["remarks"] if isinstance(x, dict)]
            elif isinstance(obj, list):
                parsed_items = [x for x in obj if isinstance(x, dict)]
        except Exception:
            if clean and len(clean) <= 220 and pauses:
                parsed_items = [{"ts": pauses[0][2], "text": clean, "emotion": "smile"}]

        remarks: List[PlannedRemark] = []
        pause_targets = sorted([p[2] for p in pauses])
        for i, item in enumerate(parsed_items):
            if len(remarks) >= max_remarks:
                break
            text = strip_mas_tags(str(item.get("text") or "")).strip()
            if not text:
                continue
            # Keep 1 crisp sentence during playback
            text = re.split(r"(?<=[.!?…])\s+", text)[0].strip()[:220]
            try:
                raw_ts = float(item.get("ts"))
            except (TypeError, ValueError):
                raw_ts = pause_targets[min(i, len(pause_targets) - 1)] if pause_targets else window_start + 30.0

            ts = max(window_start, min(window_end, raw_ts))
            # Snap to nearest quiet pause if available and far from speech
            if pause_targets:
                nearest = min(pause_targets, key=lambda p: abs(p - ts))
                if abs(nearest - ts) <= 20.0:
                    ts = nearest

            # Enforce strict anti-spoiler barrier: never allow remark whose content leaks future cues > ts
            if self._contains_future_spoiler(text, ts, window_cues, past_context_text):
                logger.warning("Blocked spoiler remark at ts=%.1fs: %r", ts, text)
                continue

            # Skip if already spoken near this timestamp (anti-repeat across short rewinds)
            if any(abs(prev_ts - ts) <= 6.0 for prev_ts in self._delivered_windows_ts):
                continue

            raw_em = str(item.get("emotion") or "smile")
            emotion = infer_watch_emotion(text, default=raw_em)
            prev_expr = remarks[-1].expression if remarks else (self._planned_remarks[-1].expression if self._planned_remarks else "")
            rem = PlannedRemark(
                remark_id=uuid.uuid4().hex[:12],
                window_index=window_idx,
                target_time_sec=round(ts, 2),
                spoiler_horizon_sec=round(ts, 2),
                text=text,
                emotion=emotion,
                expression=pick_varied_mas_expression(emotion, prev_expr),
                semantic_emotion=emotion,
                intensity=_emotion_intensity(emotion),
                gaze_target=_default_gaze_target(emotion),
                speech_mode="reaction",
            )
            remarks.append(rem)
        return remarks

    async def plan_window(
        self,
        *,
        media_key: str,
        cues: List[SubtitleCue],
        current_time_sec: float,
        title: str = "",
        genre: str = "",
        preset: str = "Уютно",
        mood: str = "Уютно",
        history_summary: str = "",
        is_18_plus: bool = False,
        guest_mode: bool = False,
        pregen_tts: bool = True,
        visual_context: str = "",
        subtitle_source: str = "none",
        on_tts_ready: Optional[Callable[[PlannedRemark], None]] = None,
    ) -> Dict[str, Any]:
        """
        Plan 1-2 remarks for the 5-minute window containing `current_time_sec`.
        Makes at most 1 LLM call per `(media_key, window_index)` when cues exist,
        or every 60s (`45-75s` companion cadence) when cues are absent.
        """
        cur = max(0.0, float(current_time_sec))
        if self._media_key != media_key:
            self.on_position_update(media_key, cur)

        if not cues:
            comp_bucket_sec = 60.0
            comp_idx = int(cur // comp_bucket_sec)
            comp_start = comp_idx * comp_bucket_sec
            comp_end = (comp_idx + 1) * comp_bucket_sec
            if comp_idx in self._companion_buckets:
                return {
                    "planned": False,
                    "reason": "window_already_planned",
                    "window_index": comp_idx,
                    "window_start": comp_start,
                    "window_end": comp_end,
                    "remarks": [r.to_dict() for r in self._planned_remarks if r.window_index == comp_idx],
                }
            self._companion_buckets.add(comp_idx)
            if self._is_music_only(genre):
                return {
                    "planned": True,
                    "reason": "music_quiet_mode",
                    "window_index": comp_idx,
                    "window_start": comp_start,
                    "window_end": comp_end,
                    "remarks": [],
                }
            return await self._plan_companion_fallback(
                window_idx=comp_idx,
                window_start=comp_start,
                window_end=comp_end,
                current_time_sec=cur,
                title=title,
                preset=preset,
                mood=mood,
                is_18_plus=is_18_plus,
                guest_mode=guest_mode,
                pregen_tts=pregen_tts,
                visual_context=visual_context,
                on_tts_ready=on_tts_ready,
            )

        w_idx = int(cur // self.window_seconds)
        w_start = w_idx * self.window_seconds
        w_end = (w_idx + 1) * self.window_seconds

        window_cues = [c for c in (cues or []) if c.end_sec >= w_start and c.start_sec <= w_end]
        if w_idx in self._planned_windows:
            allow_replan = False
            if subtitle_source == "browser_dom":
                prev_cnt = self._window_cue_counts.get(w_idx, 0)
                prev_ts = self._window_last_plan_ts.get(w_idx, -9999.0)
                # Incremental DOM captions: do not freeze the 5-min window on the first line alone.
                if (len(window_cues) - prev_cnt) >= 3 and (cur - prev_ts) >= 45.0:
                    allow_replan = True
            if not allow_replan:
                return {
                    "planned": False,
                    "reason": "window_already_planned",
                    "window_index": w_idx,
                    "window_start": w_start,
                    "window_end": w_end,
                    "remarks": [r.to_dict() for r in self._planned_remarks if r.window_index == w_idx],
                }

        self._planned_windows.add(w_idx)
        self._window_cue_counts[w_idx] = len(window_cues)
        self._window_last_plan_ts[w_idx] = cur
        if self._is_music_only(genre):
            return {
                "planned": True,
                "reason": "music_quiet_mode",
                "window_index": w_idx,
                "window_start": w_start,
                "window_end": w_end,
                "remarks": [],
            }

        preset_cfg = _PRESET_LIMITS.get(preset, _PRESET_LIMITS["Уютно"])
        max_remarks = int(preset_cfg["max_remarks"])
        min_pause = float(preset_cfg["min_pause_sec"])

        pauses = self.find_quiet_pauses(cues, max(cur, w_start), w_end, min_gap_seconds=min_pause)
        if not pauses and not window_cues:
            return {
                "planned": True,
                "reason": "no_cues_in_window",
                "window_index": w_idx,
                "window_start": w_start,
                "window_end": w_end,
                "remarks": [],
            }

        past_cues = self.filter_cues_up_to(cues, w_start)
        past_ctx = "\n".join(c.text for c in past_cues[-12:])
        if history_summary:
            past_ctx = f"{history_summary}\n{past_ctx}".strip()

        cues_lines = "\n".join(
            f"[{c.start_sec:.1f}s -> {c.end_sec:.1f}s] {c.text}" for c in window_cues[:45]
        )
        pauses_lines = ", ".join(f"{p[2]:.1f}s (пауза {p[1]-p[0]:.1f}s)" for p in pauses[:4])
        taste_hint = self._taste_hint_for_genre(genre)
        mood_hint = str(((self.tastes or {}).get("moods") or {}).get(mood) or mood)
        spice_rule = (
            "Можно слегка и игриво поддразнить игрока (режим 18+ активен, гостей нет)."
            if (is_18_plus and not guest_mode)
            else "Строго без 18+ намёков (обычный/гостевой безопасный режим)."
        )

        safe_title = fence_external_data(
            strip_mas_tags(title or media_key),
            tier=TrustTier.TIER_C_UNTRUSTED,
            source="watch_title",
            max_chars=180,
        ).text
        safe_past_ctx = fence_external_data(
            strip_mas_tags(past_ctx),
            tier=TrustTier.TIER_C_UNTRUSTED,
            source="watch_past_subtitles",
            max_chars=950,
        ).text
        safe_cues_lines = fence_external_data(
            strip_mas_tags(cues_lines),
            tier=TrustTier.TIER_C_UNTRUSTED,
            source="watch_window_subtitles",
            max_chars=2900,
        ).text
        safe_visual = (
            fence_external_data(
                strip_mas_tags(visual_context),
                tier=TrustTier.TIER_C_UNTRUSTED,
                source="watch_visual",
                max_chars=360,
            ).text
            if visual_context
            else ""
        )
        vis_block = f"Визуальная деталь экрана:\n{safe_visual}\n\n" if safe_visual else ""

        prompt = (
            f"Ты Моника, вы с игроком вместе смотрите:\n{safe_title}\n(жанр: {genre or 'общее'}).\n"
            f"Режим: {preset}. Настроение: {mood} ({mood_hint}). {taste_hint}\n"
            f"{spice_rule}\n"
            f"КРИТИЧЕСКИЙ ЗАПРЕТ НА СПОЙЛЕРЫ (слепой первый просмотр): для каждой реплики на таймкод `ts` "
            f"опирайся СТРОГО на события ДО или В момент `<= ts`. ЗАПРЕЩЕНО намекать на реплики и события после `ts`!\n"
            f"Контекст до окна:\n{safe_past_ctx}\n\n"
            f"{vis_block}"
            f"Субтитры окна [{w_start:.0f}s..{w_end:.0f}s]:\n{safe_cues_lines}\n\n"
            f"Лучшие тихие паузы: {pauses_lines}\n\n"
            f"Верни ТОЛЬКО валидный JSON с 1–{max_remarks} короткими живыми репликами (строго 1 предложение):\n"
            '{"remarks": [{"ts": 125.5, "text": "...", "emotion": "smile|happy|laugh|curious|thinking|surprise|worry|smug|blush|playful|gaze|serious"}]}'
        )

        remarks: List[PlannedRemark] = []
        if self.llm_client is not None and hasattr(self.llm_client, "generate"):
            self.llm_calls_count += 1
            try:
                from backend.hygiene.budget import scoped_llm_channel

                with scoped_llm_channel("watch_together"):
                    raw_resp = await self.llm_client.generate(
                        [{"role": "user", "content": prompt}],
                        temperature=0.65,
                        max_tokens=512,
                        channel="watch_together",
                    )
            except Exception:
                raw_resp = await self.llm_client.generate(
                    [{"role": "user", "content": prompt}],
                    temperature=0.65,
                    max_tokens=512,
                )
            remarks = self._parse_llm_remarks(
                str(raw_resp or ""),
                window_idx=w_idx,
                pauses=pauses,
                window_cues=window_cues,
                past_context_text=past_ctx,
                max_remarks=max_remarks,
                window_start=max(cur, w_start),
                window_end=w_end,
            )

        for rem in remarks:
            self._planned_remarks.append(rem)
            if pregen_tts:
                self._schedule_tts_pregen(rem, on_ready=on_tts_ready)

        return {
            "planned": True,
            "reason": "ok",
            "window_index": w_idx,
            "window_start": w_start,
            "window_end": w_end,
            "remarks": [r.to_dict() for r in remarks],
        }

    def poll_due_remarks(
        self,
        current_time_sec: float,
        *,
        is_muted: bool = False,
        is_paused: bool = False,
        preset: str = "Уютно",
        include_audio: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        Return remarks due at `<= current_time_sec` obeying anti-spoiler barrier and Freshness Rule.
        For `Кинотеатр` (`speak_during_playback=False`), buffer up to 2 recent `pause_ready` remarks
        over the last 180s and release them when `is_paused=True`.
        """
        cur = float(current_time_sec)
        preset_cfg = _PRESET_LIMITS.get(preset, _PRESET_LIMITS["Уютно"])
        speak_live = bool(preset_cfg["speak_during_playback"])
        max_stale_sec = 45.0 if speak_live else 180.0

        due: List[Dict[str, Any]] = []
        pause_candidates: List[PlannedRemark] = []
        for rem in self._planned_remarks:
            if rem.delivered:
                continue
            if rem.target_time_sec > cur or rem.spoiler_horizon_sec > cur:
                continue
            if (cur - rem.target_time_sec) > max_stale_sec:
                rem.delivered = True
                continue

            if not speak_live and not is_paused:
                rem.speech_mode = "pause_ready"
                pause_candidates.append(rem)
                continue

            if not speak_live and is_paused:
                rem.speech_mode = "pause_ready"
                pause_candidates.append(rem)
                continue

            rem.delivered = True
            self._delivered_windows_ts.append(rem.target_time_sec)
            if is_muted:
                continue

            # Freshness rule: deliver text_only right away without blocking,
            # and let an in-flight TTS task finish so the client can poll audio.wav by remark_id.
            if rem.tts_task is not None and not rem.tts_task.done():
                rem.tts_ready = False
                rem.audio_bytes = None
            due.append(rem.to_dict(include_audio=include_audio))

        if not speak_live:
            # Keep at most 2 newest pause_ready remarks buffered for 180s
            if len(pause_candidates) > 2:
                for stale_rem in pause_candidates[:-2]:
                    stale_rem.delivered = True
                pause_candidates = pause_candidates[-2:]
            if not is_paused:
                return []
            for rem in pause_candidates:
                rem.delivered = True
                self._delivered_windows_ts.append(rem.target_time_sec)
                if is_muted:
                    continue
                if rem.tts_task is not None and not rem.tts_task.done():
                    rem.tts_ready = False
                    rem.audio_bytes = None
                due.append(rem.to_dict(include_audio=include_audio))
        return due


__all__ = [
    "DEFAULT_TASTES_PATH",
    "LookaheadPlanner",
    "PlannedRemark",
    "load_monika_tastes",
]
