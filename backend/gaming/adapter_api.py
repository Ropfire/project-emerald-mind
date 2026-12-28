"""Shared contracts, typed Game Action Guard, 18+ Mod Safety Shield, Anti-Tilt, Anti-Spoiler & Non-Military style."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
import re
import time
from typing import Any, Dict, FrozenSet, List, Optional, Tuple
import yaml


class GameMode(str, Enum):
    EMBODIED = "embodied"
    OBSERVER = "observer"
    READONLY = "readonly"


class EventPriority(str, Enum):
    CRITICAL = "critical"
    NOTABLE = "notable"
    AMBIENT = "ambient"


class StyleMode(str, Enum):
    META = "meta"
    LORE = "lore"


ALLOWED_TYPED_GAME_ACTIONS: FrozenSet[str] = frozenset(
    {
        "move_to",
        "follow",
        "stop",
        "wait",
        "look_at",
        "say",
        "emote",
        "defend",
        "heal",
        "take_cover",
        "mark_target",
        "craft",
        "collect",
        "equip",
        "interact",
    }
)

_FORBIDDEN_CODE_PATTERNS = (
    re.compile(r"\b(?:eval|exec|compile|__import__|require|process|child_process|subprocess|os\.system)\s*\(", re.I),
    re.compile(r"=>|\bfunction\s*\(|\bimport\s+[a-zA-Z0-9_.*]+\s+from\b", re.I),
    re.compile(r"`[^`]*`|\$\([^)]*\)"),
)

_MILITARY_JARGON_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:фокс|fox)[-\s]*(?:1|2|3)\b", re.I), "Ракета пошла!"),
    (re.compile(r"\bазимут\s*\d{1,3}\b", re.I), "вон там"),
    (re.compile(r"\bazimuth\s*\d{1,3}\b", re.I), "right over there"),
    (re.compile(r"\b(?:tango|hostile)\s+down\b", re.I), "минус один!"),
    (re.compile(r"\broger\s+that\b|\bcopy\s+that\b", re.I), "поняла!"),
    (re.compile(r"\bконтакт\s+на\s+\d{1,2}\b", re.I), "там кто-то есть!"),
    (re.compile(r"\bтак\s+точно\b", re.I), "ага!"),
    (re.compile(r"\bприём[,!.]?\s*$", re.I), ""),
)

_TILT_MARKERS = (
    "тильт",
    "бесит",
    "задолбал",
    "слив",
    "слил",
    "ненавижу",
    "урод",
    "читер",
    "опять сдох",
    "снова проиграл",
    "tilt",
    "rage",
    "unfair",
    "bullshit",
    "wtf",
    "hate this",
)

_ROAST_MARKERS = (
    "ну ты даёшь",
    "сам виноват",
    "криворук",
    "слабо играешь",
    "хаха, проиграл",
    "лошара",
    "skill issue",
    "git gud",
    "lol you died",
)

_NSFW_18_MARKERS = (
    "rjw",
    "rimjobworld",
    "wickedwhims",
    "aaf",
    "sexlab",
    "ostim",
    "loverslab",
    "nsfw_explicit",
    "intimacy_18_plus",
    "erotic_scene",
    "explicit_sex",
)

_SPOILER_PATTERNS = (
    re.compile(r"\b(?:в\s+конце|концовк[аеу]|финальн(?:ый|ом)\s+босс|предатель(?:ство)?|умр[её]т|оказывается\s+он)\b", re.I),
    re.compile(r"\b(?:final\s+boss|ending\s+spoiler|plot\s+twist|dies\s+at\s+the\s+end|true\s+culprit)\b", re.I),
)


@dataclass
class GameProfile:
    game_id: str
    display_name: str
    process_names: List[str] = field(default_factory=list)
    mode: str = GameMode.OBSERVER.value
    style_mode: str = StyleMode.META.value
    non_military_style: bool = True
    anti_spoiler: bool = True
    completed_by_player: bool = False
    company_mode_default: bool = False
    allow_18_plus_mod_shield: bool = True
    vram_offload_required: bool = False
    ram_offload_required: bool = False
    callout_pack: str = "default"
    allowed_actions: List[str] = field(default_factory=lambda: sorted(ALLOWED_TYPED_GAME_ACTIONS))
    auto_discovered: bool = False
    notes: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "game_id": self.game_id,
            "display_name": self.display_name,
            "process_names": list(self.process_names),
            "mode": self.mode,
            "style_mode": self.style_mode,
            "non_military_style": self.non_military_style,
            "anti_spoiler": self.anti_spoiler,
            "completed_by_player": self.completed_by_player,
            "company_mode_default": self.company_mode_default,
            "allow_18_plus_mod_shield": self.allow_18_plus_mod_shield,
            "vram_offload_required": self.vram_offload_required,
            "ram_offload_required": self.ram_offload_required,
            "callout_pack": self.callout_pack,
            "allowed_actions": list(self.allowed_actions),
            "auto_discovered": self.auto_discovered,
            "notes": self.notes,
        }


@dataclass
class GameActionRequest:
    action: str
    params: Dict[str, Any] = field(default_factory=dict)
    issued_by: str = "monika"
    timeout_seconds: float = 20.0


@dataclass
class GameActionResult:
    accepted: bool
    action: str
    reason: str = "ok"
    sanitized_params: Dict[str, Any] = field(default_factory=dict)
    timeout_seconds: float = 20.0


class GameActionGuard:
    """Strict typed skill guard: 0 arbitrary eval/code execution, <=20s deadlock auto-exit & instant !stop."""

    def __init__(
        self,
        *,
        allowed_actions: Optional[FrozenSet[str]] = None,
        default_timeout_seconds: float = 20.0,
        allowed_commanders: Optional[List[str]] = None,
    ) -> None:
        self.allowed_actions = frozenset(allowed_actions or ALLOWED_TYPED_GAME_ACTIONS)
        self.default_timeout_seconds = max(1.0, min(20.0, float(default_timeout_seconds)))
        self.allowed_commanders = {c.strip().lower() for c in (allowed_commanders or ["player", "monika"]) if c.strip()}
        self.active_action: Optional[Dict[str, Any]] = None

    def validate(
        self,
        req: GameActionRequest,
        *,
        company_mode: bool = False,
        anti_cheat_blocked: bool = False,
    ) -> GameActionResult:
        if anti_cheat_blocked:
            return GameActionResult(accepted=False, action=req.action, reason="anti_cheat_blocked")

        action_name = str(req.action or "").strip().lower()
        if action_name not in self.allowed_actions:
            return GameActionResult(accepted=False, action=action_name, reason="action_not_whitelisted")

        if company_mode:
            issuer = str(req.issued_by or "").strip().lower()
            if issuer not in self.allowed_commanders:
                return GameActionResult(accepted=False, action=action_name, reason="company_mode_unauthorized_issuer")

        sanitized: Dict[str, Any] = {}
        for k, v in (req.params or {}).items():
            key_str = str(k).strip()[:48]
            if not key_str:
                continue
            if isinstance(v, str):
                if any(pat.search(v) for pat in _FORBIDDEN_CODE_PATTERNS):
                    return GameActionResult(accepted=False, action=action_name, reason="forbidden_code_payload")
                sanitized[key_str] = v[:240]
            elif isinstance(v, (bool, int, float)) or v is None:
                sanitized[key_str] = v
            elif isinstance(v, (list, tuple)) and len(v) <= 8:
                safe_items = []
                for item in v:
                    if isinstance(item, str) and any(pat.search(item) for pat in _FORBIDDEN_CODE_PATTERNS):
                        return GameActionResult(accepted=False, action=action_name, reason="forbidden_code_payload")
                    if isinstance(item, (str, int, float, bool)):
                        safe_items.append(item[:120] if isinstance(item, str) else item)
                sanitized[key_str] = safe_items
            else:
                return GameActionResult(accepted=False, action=action_name, reason="unsupported_param_type")

        timeout_s = max(1.0, min(20.0, float(req.timeout_seconds or self.default_timeout_seconds)))
        self.active_action = {
            "action": action_name,
            "params": sanitized,
            "started_mono": time.monotonic(),
            "timeout_seconds": timeout_s,
        }
        return GameActionResult(
            accepted=True,
            action=action_name,
            reason="ok",
            sanitized_params=sanitized,
            timeout_seconds=timeout_s,
        )

    def check_deadlock(self, now_mono: Optional[float] = None) -> Optional[Dict[str, Any]]:
        if not self.active_action:
            return None
        cur = time.monotonic() if now_mono is None else float(now_mono)
        elapsed = cur - float(self.active_action["started_mono"])
        if elapsed >= float(self.active_action["timeout_seconds"]):
            timed_out = dict(self.active_action)
            self.active_action = None
            return {
                "interrupted": True,
                "reason": "deadlock_timeout_20s",
                "action": timed_out["action"],
                "elapsed_seconds": round(elapsed, 2),
            }
        return None

    def interrupt(self, reason: str = "player_stop") -> Dict[str, Any]:
        prev = self.active_action
        self.active_action = None
        return {
            "interrupted": True,
            "reason": reason,
            "previous_action": prev["action"] if prev else None,
        }


class NonMilitaryStyleChecker:
    """Principle #1: Monika speaks like a warm human friend, never dry military radio jargon."""

    @staticmethod
    def contains_military_jargon(text: str) -> bool:
        raw = str(text or "")
        return any(pat.search(raw) for pat, _ in _MILITARY_JARGON_PATTERNS)

    @staticmethod
    def humanize(text: str) -> str:
        out = str(text or "").strip()
        for pat, repl in _MILITARY_JARGON_PATTERNS:
            out = pat.sub(repl, out)
        out = re.sub(r"\s{2,}", " ", out).strip(" ,")
        return out


class AntiTiltGuard:
    """Detects player tilt/frustration and keeps Monika supportive without salt on wounds."""

    @staticmethod
    def detect_tilt(text: str, recent_failures: int = 0) -> bool:
        lower = str(text or "").lower()
        if recent_failures >= 3:
            return True
        return any(marker in lower for marker in _TILT_MARKERS)

    @staticmethod
    def filter_reply(reply: str, *, tilted: bool) -> Tuple[str, bool]:
        if not tilted:
            return reply, False
        lower = str(reply or "").lower()
        if any(m in lower for m in _ROAST_MARKERS):
            return (
                "Эй, не кори себя так — это просто тяжёлый момент. Давай передохнём пару секунд и попробуем спокойно, я рядом.",
                True,
            )
        return reply, False


class AntiSpoilerGuard:
    """100% spoiler protection for uncompleted story games."""

    @staticmethod
    def filter_reply(reply: str, *, anti_spoiler: bool, completed_by_player: bool = False) -> Tuple[str, bool]:
        if not anti_spoiler or completed_by_player:
            return reply, False
        text = str(reply or "")
        if any(pat.search(text) for pat in _SPOILER_PATTERNS):
            return (
                "Тсс, я не буду ничего спойлерить по сюжету! Давай просто смотреть, что будет дальше~",
                True,
            )
        return text, False


class ModSafetyShield:
    """
    Double shield for 18+ mods (RJW / AAF / WickedWhims / SexLab):
    - By default excludes Monika herself from explicit/hardcore scenes while optionally
      providing safe comedic observer reaction tags via `mod_reactions_map.yaml`.
    - Manual override (`double_shield_enabled=False` or `allow_intimacy_18_plus=True`) allows explicit intimacy.
    - In `company_mode=True`, strictly masks 18+ content and personal secrets.
    """

    def __init__(self, reactions_map_path: Optional[Path] = None) -> None:
        self.double_shield_enabled: bool = True
        self.allow_intimacy_18_plus: bool = False
        self.reactions_map: Dict[str, Dict[str, Any]] = {
            "rjw": {"observer_shock_tag": "safe_comedic_shock", "safe_reaction": "Ой-ёй... Кажется, моим глазам пора срочно отвернуться!"},
            "aaf": {"observer_shock_tag": "safe_comedic_shock", "safe_reaction": "Эм, я просто посмотрю в другую сторону, ладно?.."},
            "wickedwhims": {"observer_shock_tag": "safe_comedic_shock", "safe_reaction": "О боже! У твоих симов вообще никаких тормозов нет!"},
        }
        if reactions_map_path is not None and Path(reactions_map_path).is_file():
            self.load_reactions_map(Path(reactions_map_path))

    def load_reactions_map(self, path: Path) -> None:
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            if isinstance(data, dict):
                mods = data.get("mods", data)
                if isinstance(mods, dict):
                    for k, v in mods.items():
                        if isinstance(v, dict):
                            self.reactions_map[str(k).strip().lower()] = dict(v)
        except Exception:
            pass

    @staticmethod
    def is_18_plus_context(text: str = "", mod_tag: str = "", is_mod_18_plus: bool = False) -> bool:
        if is_mod_18_plus:
            return True
        combined = f"{text} {mod_tag}".lower()
        return any(m in combined for m in _NSFW_18_MARKERS)

    def evaluate(
        self,
        *,
        text: str = "",
        mod_tag: str = "",
        speaker_role: str = "monika",
        targets_monika: bool = False,
        is_mod_18_plus: bool = False,
        company_mode: bool = False,
        intimacy_18_plus_flag: bool = False,
    ) -> Dict[str, Any]:
        flagged = self.is_18_plus_context(text=text, mod_tag=mod_tag, is_mod_18_plus=is_mod_18_plus)
        if company_mode and flagged:
            return {
                "allowed": False,
                "monika_excluded": True,
                "reason": "company_mode_redacted_18_plus",
                "observer_shock_tag": None,
                "safe_reaction": "В режиме компании эту тему лучше пропустить~",
            }

        if not flagged:
            return {
                "allowed": True,
                "monika_excluded": False,
                "reason": "clean",
                "observer_shock_tag": None,
                "safe_reaction": None,
            }

        manual_unlocked = (not self.double_shield_enabled) or (self.allow_intimacy_18_plus and intimacy_18_plus_flag)
        if manual_unlocked:
            return {
                "allowed": True,
                "monika_excluded": False,
                "reason": "manual_18_plus_unlocked",
                "observer_shock_tag": None,
                "safe_reaction": None,
            }

        # Double shield active: exclude Monika from participating; observer gets safe comedic shock tag
        tag_key = str(mod_tag or "").strip().lower()
        mapped = self.reactions_map.get(tag_key)
        if mapped is None:
            for k, v in self.reactions_map.items():
                if k in f"{text} {mod_tag}".lower():
                    mapped = v
                    break
        safe_react = (mapped or {}).get(
            "safe_reaction",
            "Ой... Я лучше скромно отвернусь и подожду, пока тут всё успокоится!",
        )
        shock_tag = (mapped or {}).get("observer_shock_tag", "safe_comedic_shock")
        return {
            "allowed": not targets_monika and speaker_role != "monika_participate",
            "monika_excluded": True,
            "reason": "double_shield_active",
            "observer_shock_tag": shock_tag,
            "safe_reaction": safe_react,
        }

    @staticmethod
    def sanitize_for_company_mode(text: str) -> str:
        out = str(text or "")
        for pat in (
            re.compile(r"\b(?:личный\s+секрет|парол[ья]|токен|18\+|nsfw|секстинг|интим)\b", re.I),
        ):
            out = pat.sub("[скрыто в режиме компании]", out)
        return out
