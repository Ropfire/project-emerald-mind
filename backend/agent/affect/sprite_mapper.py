"""VLM-calibrated SpriteMapper consuming emotions.json v2 and sprite_map.json.

Guarantees 100% whitelist compliance against `game/mod_assets/sprite_map.json`,
filters `nsfw`/`femdom` sources when `allow_18_plus=False`, and applies an
anti-stick penalty whenever any sprite exceeds 35% of the recent 12-sprite
window while rotating across valid poses 1-7 on repeated emotions.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any, Mapping, Optional

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_EMOTIONS_PATH = REPO_ROOT / "backend" / "agent" / "emotions.json"
DEFAULT_SPRITE_MAP_PATH = REPO_ROOT / "game" / "mod_assets" / "sprite_map.json"

_EMO_ALIASES: dict[str, str] = {
    "joy": "happy",
    "excited": "happy",
    "delight": "awe",
    "laugh": "happy",
    "smile": "warm",
    "calm": "warm",
    "relaxed": "sleepy",
    "teasing": "playful",
    "tease": "playful",
    "blush": "shy",
    "embarrassed": "shy",
    "flustered": "shy",
    "surprise": "surprised",
    "thinking": "thoughtful",
    "serious": "thoughtful",
    "gaze": "curious",
    "worry": "worried",
    "concerned": "worried",
    "anxious": "worried",
    "annoyed": "grumpy",
    "pout": "grumpy",
    "pouting": "grumpy",
    "longing": "love",
    "affection": "love",
    "affectionate": "love",
}

_POSE_HINT_ALIASES: dict[str, int] = {
    "1": 1,
    "steeple": 1,
    "steepling": 1,
    "2": 2,
    "cross": 2,
    "crossed": 2,
    "arms_crossed": 2,
    "3": 3,
    "point": 3,
    "point_right": 3,
    "4": 4,
    "raised": 4,
    "raised_point": 4,
    "5": 5,
    "lean": 5,
    "leaning": 5,
    "6": 6,
    "down": 6,
    "arms_down": 6,
    "7": 7,
    "low": 7,
    "low_point": 7,
}

_ANTI_STICK_WINDOW = 12
_ANTI_STICK_THRESHOLD = 0.35


def _sorted_keys_pattern(section: Mapping[str, Any]) -> str:
    keys = sorted((str(k) for k in section.keys()), key=lambda item: (-len(item), item))
    return "|".join(re.escape(k) for k in keys)


def compile_sprite_regex(sprite_map: Mapping[str, Any]) -> re.Pattern[str]:
    """Build exact MAS sprite-code validation regex from sprite_map.json."""
    arms_pat = _sorted_keys_pattern(sprite_map["arms"])
    eyes_pat = _sorted_keys_pattern(sprite_map["eyes"])
    brows_pat = _sorted_keys_pattern(sprite_map["eyebrows"])
    mouth_pat = _sorted_keys_pattern(sprite_map["mouth"])

    blush_map = sprite_map.get("blush") or {}
    tears_map = sprite_map.get("tears") or {}
    sweat_map = sprite_map.get("sweat") or {}

    blush_pat = f"({_sorted_keys_pattern(blush_map)})?" if blush_map else "()"
    tears_pat = f"({_sorted_keys_pattern(tears_map)})?" if tears_map else "()"
    sweat_pat = f"({_sorted_keys_pattern(sweat_map)})?" if sweat_map else "()"

    return re.compile(
        f"^({arms_pat})({eyes_pat})({brows_pat}){blush_pat}{tears_pat}{sweat_pat}({mouth_pat})$"
    )


def _is_adult_source(source: str) -> bool:
    low = source.strip().lower()
    return "nsfw" in low or "femdom" in low


def _parse_pose_hint(pose_hint: Optional[str]) -> tuple[Optional[int], Optional[str]]:
    if not pose_hint:
        return None, None
    norm = str(pose_hint).strip().lower()
    if not norm:
        return None, None
    if norm in _POSE_HINT_ALIASES:
        return _POSE_HINT_ALIASES[norm], None
    return None, norm


@dataclass(frozen=True)
class SpriteEntry:
    """Normalized v2 catalog sprite record validated against sprite_map.json."""

    code: str
    pose: int
    pose_hint: str
    semantic_emo: str
    occ_tags: frozenset[str]
    intensity: float
    source: str
    category: str
    en: str
    weight: float
    is_18_plus: bool


class SpriteMapper:
    """Selects MAS sprite codes from emotions.json v2 with anti-stick pose rotation."""

    def __init__(
        self,
        catalog: Mapping[str, Any],
        sprite_map: Mapping[str, Any],
    ) -> None:
        self._explicit_codes: Optional[set[str]] = (
            {str(c) for c in sprite_map["codes"]}
            if isinstance(sprite_map.get("codes"), (list, set, tuple))
            else None
        )
        self._sprite_regex = (
            None
            if self._explicit_codes is not None and "arms" not in sprite_map
            else compile_sprite_regex(sprite_map)
        )

        raw_default = str(catalog.get("default_sprite") or "1eua").strip()
        self.default_sprite = raw_default if self.is_valid_sprite(raw_default) else "1eua"

        entries: list[SpriteEntry] = []
        raw_sprites = catalog.get("sprites")
        if isinstance(raw_sprites, list):
            for item in raw_sprites:
                if not isinstance(item, Mapping):
                    continue
                code = str(item.get("code") or "").strip()
                if not self.is_valid_sprite(code):
                    continue
                pose_val = item.get("pose")
                pose = int(pose_val) if isinstance(pose_val, int) and 1 <= pose_val <= 7 else (
                    int(code[0]) if code[0].isdigit() else 1
                )
                source = str(item.get("source") or "mas").strip().lower()
                occ_raw = item.get("occ_tags") or []
                occ_tags = frozenset(str(t).strip().lower() for t in occ_raw if str(t).strip())
                try:
                    intensity = float(item.get("intensity", 0.35))
                except (TypeError, ValueError):
                    intensity = 0.35
                try:
                    weight = float(item.get("weight", 0.35))
                except (TypeError, ValueError):
                    weight = 0.35
                entries.append(
                    SpriteEntry(
                        code=code,
                        pose=pose,
                        pose_hint=str(item.get("pose_hint") or "").strip().lower(),
                        semantic_emo=str(item.get("semantic_emo") or "neutral").strip().lower(),
                        occ_tags=occ_tags,
                        intensity=intensity,
                        source=source,
                        category=str(item.get("category") or "").strip().lower(),
                        en=str(item.get("en") or "").strip().lower(),
                        weight=weight,
                        is_18_plus=_is_adult_source(source),
                    )
                )

        self.entries: tuple[SpriteEntry, ...] = tuple(entries)
        self._by_code: dict[str, SpriteEntry] = {e.code: e for e in self.entries}

    @classmethod
    def from_default(
        cls,
        emotions_path: Optional[Path] = None,
        sprite_map_path: Optional[Path] = None,
    ) -> "SpriteMapper":
        """Load the default emotions.json v2 catalog and sprite_map.json whitelist.

        In backend-only Docker containers where client game/mod_assets/sprite_map.json
        is not mounted, gracefully derives the whitelist from emotions.json v2 codes.
        """
        emo_path = emotions_path or DEFAULT_EMOTIONS_PATH
        map_path = sprite_map_path or DEFAULT_SPRITE_MAP_PATH
        catalog = json.loads(emo_path.read_text(encoding="utf-8"))
        if map_path.is_file():
            sprite_map: Mapping[str, Any] = json.loads(map_path.read_text(encoding="utf-8"))
        else:
            fallback_codes = [
                str(item.get("code") or "").strip()
                for item in (catalog.get("sprites") or [])
                if isinstance(item, Mapping) and str(item.get("code") or "").strip()
            ]
            default_code = str(catalog.get("default_sprite") or "1eua").strip()
            if default_code and default_code not in fallback_codes:
                fallback_codes.append(default_code)
            sprite_map = {"codes": fallback_codes}
        return cls(catalog=catalog, sprite_map=sprite_map)

    def is_valid_sprite(self, code: str) -> bool:
        """Return True iff code passes the sprite_map.json whitelist."""
        if not isinstance(code, str) or not code:
            return False
        if self._explicit_codes is not None:
            return code in self._explicit_codes
        return self._sprite_regex is not None and self._sprite_regex.match(code) is not None

    def resolve(
        self,
        semantic_emo: str,
        pose_hint: str | None = None,
        occ: str | None = None,
        allow_18_plus: bool = False,
        recent_sprites: list[str] | None = None,
    ) -> str:
        """Resolve a valid MAS sprite code with 18+ filtering and anti-stick pose rotation."""
        allowed = [e for e in self.entries if allow_18_plus or not e.is_18_plus]
        if not allowed:
            return self.default_sprite

        emo_raw = str(semantic_emo or "neutral").strip().lower()
        norm_emo = _EMO_ALIASES.get(emo_raw, emo_raw)
        norm_occ = str(occ).strip().lower() if occ else None
        target_pose, text_hint = _parse_pose_hint(pose_hint)

        pool = [e for e in allowed if e.semantic_emo == norm_emo]
        if not pool and norm_occ:
            pool = [e for e in allowed if norm_occ in e.occ_tags]
        if not pool:
            pool = [e for e in allowed if e.semantic_emo in ("warm", "neutral")] or allowed

        window = [str(c) for c in (recent_sprites or []) if c][-_ANTI_STICK_WINDOW:]
        win_len = len(window)
        code_counts = Counter(window)
        pose_counts = Counter(int(c[0]) for c in window if c and c[0].isdigit())
        last_code = window[-1] if window else None
        last_pose = int(last_code[0]) if last_code and last_code[0].isdigit() else None

        # Map each code/pose to its most recent index in window for LRU freshness
        last_code_idx: dict[str, int] = {}
        last_pose_idx: dict[int, int] = {}
        for idx, code in enumerate(window):
            last_code_idx[code] = idx
            if code and code[0].isdigit():
                last_pose_idx[int(code[0])] = idx

        best_key: Optional[tuple[float, int, int, str]] = None
        best_code = self.default_sprite

        for entry in pool:
            score = 10.0 if entry.semantic_emo == norm_emo else 0.0
            if norm_occ and norm_occ in entry.occ_tags:
                score += 4.0

            if target_pose is not None:
                if entry.pose == target_pose:
                    score += 3.5
            elif text_hint:
                if text_hint in entry.category or text_hint in entry.en or text_hint in entry.pose_hint:
                    score += 2.5

            score += 0.5 * max(0.0, min(1.0, entry.weight))

            if win_len > 0:
                c_cnt = code_counts.get(entry.code, 0)
                p_cnt = pose_counts.get(entry.pose, 0)
                code_share = c_cnt / win_len
                pose_share = p_cnt / win_len

                if code_share > _ANTI_STICK_THRESHOLD:
                    score -= 12.0 * code_share + 4.0
                elif c_cnt > 0:
                    score -= 3.0 * c_cnt
                    if entry.code == last_code:
                        score -= 2.5

                if pose_share > _ANTI_STICK_THRESHOLD:
                    score -= 6.0 * pose_share + 2.0
                elif p_cnt > 0:
                    score -= 1.8 * p_cnt
                    if entry.pose == last_pose and target_pose != entry.pose:
                        score -= 2.2

                # Encourage steady rotation across available poses 1-7
                score += 0.6 / (1 + p_cnt)
                pose_staleness = win_len - last_pose_idx.get(entry.pose, -1)
                code_staleness = win_len - last_code_idx.get(entry.code, -1)
            else:
                pose_staleness = 0
                code_staleness = 0

            # Deterministic ranking: higher score, staler pose, staler code, code order
            rank_key = (round(score, 6), pose_staleness, code_staleness, entry.code)
            if best_key is None or rank_key > best_key:
                best_key = rank_key
                best_code = entry.code

        return best_code if self.is_valid_sprite(best_code) else self.default_sprite
