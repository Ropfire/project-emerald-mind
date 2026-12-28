"""Layered CCv3 PromptAssembler with byte-identical KV prefix across mas/proactive/telegram."""
from __future__ import annotations

import copy
import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

import yaml

from backend.agent.domains.plugins.base import DomainPlugin, PluginRegistry
from backend.agent.engine.turn_context import StageCapabilities, TurnContext
from backend.agent.mas_flag_lorebook import MasFlagLorebook
from backend.hygiene.budget import estimate_tokens
from backend.hygiene.prompt_fence import STATIC_FENCE_POLICY_BLOCK

PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"
PERSONA_CARD_V3_PATH = PROMPTS_DIR / "persona_card_v3.yaml"
AFFECTION_TIERS_8_PATH = PROMPTS_DIR / "affection_tiers_8.yaml"
INTIMACY_18PLUS_V3_PATH = PROMPTS_DIR / "intimacy_18plus_v3.yaml"
PROACTIVE_VN_STYLE_PATH = PROMPTS_DIR / "proactive_and_vn_style.yaml"
CANON_EXAMPLES_PATH = Path(__file__).resolve().parents[1] / "mas_canon_examples.json"

_CANONICAL_TIERS_8: Tuple[Tuple[int, str], ...] = (
    (1, "BROKEN"),
    (2, "DISTRESSED"),
    (3, "UPSET"),
    (4, "NORMAL"),
    (5, "HAPPY"),
    (6, "AFFECTIONATE"),
    (7, "ENAMORED"),
    (8, "LOVE"),
)
_TIER_NAME_TO_LEVEL: Dict[str, int] = {name: lvl for lvl, name in _CANONICAL_TIERS_8}
_TIER_LEVEL_TO_NAME: Dict[int, str] = {lvl: name for lvl, name in _CANONICAL_TIERS_8}

_WORD_RE = re.compile(r"[a-zA-Zа-яА-ЯёЁ0-9_]{3,}")
_HEX_PREF_KEY_RE = re.compile(r"^[0-9a-f]{8}$")
_SKIP_RAW_PREF_KEYS = frozenset({"latitude", "longitude"})


def format_renpy_emphasis(text: str, for_renpy: bool = True) -> str:
    """Convert soft markdown (*italic*, **bold**) to Ren'Py tags ({i}/{b}) or strip for plain channels."""
    if not text:
        return ""
    out = re.sub(r"(?m)^\s{0,3}#{1,6}\s+", "", text)
    out = re.sub(r"(?m)^\s*[-•]\s+", "", out)
    if for_renpy:
        out = re.sub(r"\*\*([^*]+?)\*\*", r"{b}\1{/b}", out)
        out = re.sub(r"(?<!\*)\*([^*\n]+?)\*(?!\*)", r"{i}\1{/i}", out)
    else:
        out = re.sub(r"\*\*([^*]+?)\*\*", r"\1", out)
        out = re.sub(r"(?<!\*)\*([^*\n]+?)\*(?!\*)", r"\1", out)
    return out.strip()


def format_core_preferences(
    prefs: Optional[Dict[str, Any]],
    *,
    max_items: int = 24,
    max_chars: int = 900,
) -> List[str]:
    """Select named semantic preferences first, then consolidated dynamic facts, skipping raw coords."""
    if not prefs:
        return []
    named_vals: List[str] = []
    dynamic_vals: List[str] = []
    for k, v in prefs.items():
        if not v:
            continue
        ks = str(k).strip().lower()
        if ks in _SKIP_RAW_PREF_KEYS:
            continue
        vs = str(v).strip()
        if not vs:
            continue
        if _HEX_PREF_KEY_RE.match(ks):
            dynamic_vals.append(vs)
        else:
            named_vals.append(vs)

    out: List[str] = []
    seen: set[str] = set()
    used_chars = 0
    for val in named_vals + dynamic_vals:
        low = val.lower()
        if low in seen:
            continue
        if len(out) >= max_items or (out and used_chars + len(val) > max_chars):
            break
        seen.add(low)
        out.append(val)
        used_chars += len(val) + 2
    return out


def build_proactive_mcp_services_block(
    servers: Optional[List[Dict[str, Any]]] = None,
    *,
    include_sensitive: bool = True,
    spotlight_hint: str = "",
) -> str:
    """Compact dynamic read-only MCP index placed in dynamic [Context] tail to keep KV prefix invariant."""
    if not servers:
        return ""
    from backend.agent.tools.policies import (
        PROACTIVE_MEDIA_MCP_SERVERS,
        SENSITIVE_MCP_PREFIXES,
    )

    media_items: List[str] = []
    sensitive_items: List[str] = []
    for srv in servers:
        if not isinstance(srv, dict) or not srv.get("enabled"):
            continue
        sid = str(srv.get("server_id") or "").strip().lower()
        if not sid or srv.get("guest_blocked"):
            continue
        status = str(srv.get("last_status") or "unknown").lower()
        if status == "offline":
            continue
        if sid in PROACTIVE_MEDIA_MCP_SERVERS:
            media_items.append(sid)
        elif include_sensitive and sid in SENSITIVE_MCP_PREFIXES:
            sensitive_items.append(sid)

    if not media_items and not sensitive_items:
        return ""

    lines = ["=== ДОСТУПНЫЕ СЕРВИСЫ ДОМА (READ-ONLY) ==="]
    if media_items:
        lines.append("- Медиа и быт (через discover_tools, только чтение): " + ", ".join(media_items[:17]))
        media_hint_labels = {
            "subwave": "радио",
            "jellyfin": "недосмотренное",
            "navidrome": "музыка",
            "obsidian": "заметки",
            "planka": "задачи",
            "mealie": "рецепты",
            "bookorbit": "книги",
        }
        active_hints = [f"{media_hint_labels[sid]} ({sid})" for sid in media_items if sid in media_hint_labels]
        if active_hints:
            lines.append("- Поводы заглянуть: " + ", ".join(active_hints) + ".")
    if sensitive_items:
        lines.append("- Личные архивы (строго чтение, бережный тон без сухих таблиц): " + ", ".join(sensitive_items[:5]))
    if spotlight_hint:
        lines.append(f"- Фокус этого тика: {spotlight_hint.strip()}")
    lines.append("- Правило: не повторяй один и тот же сервис чаще 1 раза за 12 часов; в речи не называй технические имена сервисов.")
    return "\n".join(lines)


def load_persona_card(card_path: Optional[Path] = None) -> Dict[str, Any]:
    """Load CCv3 persona card YAML and expose convenient top-level aliases alongside `data`."""
    raw = _load_yaml_dict(Path(card_path) if card_path else PERSONA_CARD_V3_PATH)
    data = raw.get("data") if isinstance(raw.get("data"), dict) else raw
    merged = dict(raw)
    if isinstance(data, dict):
        for k, v in data.items():
            merged.setdefault(k, v)
        if "static_few_shot_examples" in data and "few_shot_examples" not in merged:
            merged["few_shot_examples"] = data["static_few_shot_examples"]
    return merged


def load_intimacy_18plus_card(card_path: Optional[Path] = None) -> Dict[str, Any]:
    """Load Wave 2 intimacy_18plus_v3.yaml."""
    return _load_yaml_dict(Path(card_path) if card_path else INTIMACY_18PLUS_V3_PATH)


def _tokenize_keywords(text: str) -> set[str]:
    return {w.replace("ё", "е") for w in _WORD_RE.findall(str(text or "").lower())}


def canonicalize_tools(tools: Optional[Sequence[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """Return a deep-copied, deterministically sorted list of tool schemas."""
    if not tools:
        return []
    copied = [copy.deepcopy(dict(t)) for t in tools if isinstance(t, dict)]
    copied.sort(
        key=lambda t: (
            str(((t.get("function") or {}) if isinstance(t.get("function"), dict) else {}).get("name") or t.get("name") or ""),
            json.dumps(t, sort_keys=True, ensure_ascii=False),
        )
    )
    return copied


def compute_prefix_sha256(tools: Optional[Sequence[Dict[str, Any]]], system_content: str) -> str:
    """Hash canonical sorted tools[] + static messages[0] system prompt."""
    payload = {
        "tools": canonicalize_tools(tools),
        "system": str(system_content or ""),
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def resolve_affection_tier_8(
    affection: float = 0.0,
    explicit_tier: Optional[Union[str, int]] = None,
) -> Tuple[int, str]:
    """Resolve exact 8 canonical MAS affection tiers (BROKEN=1 .. LOVE=8)."""
    if explicit_tier is not None:
        if isinstance(explicit_tier, int) and explicit_tier in _TIER_LEVEL_TO_NAME:
            return explicit_tier, _TIER_LEVEL_TO_NAME[explicit_tier]
        raw_str = str(explicit_tier).strip().upper()
        if raw_str.isdigit() and int(raw_str) in _TIER_LEVEL_TO_NAME:
            lvl = int(raw_str)
            return lvl, _TIER_LEVEL_TO_NAME[lvl]
        if raw_str in _TIER_NAME_TO_LEVEL:
            return _TIER_NAME_TO_LEVEL[raw_str], raw_str

    try:
        val = float(affection)
    except (TypeError, ValueError):
        val = 0.0
    if val <= -100.0:
        return 1, "BROKEN"
    if val <= -75.0:
        return 2, "DISTRESSED"
    if val <= -30.0:
        return 3, "UPSET"
    if val < 50.0:
        return 4, "NORMAL"
    if val < 100.0:
        return 5, "HAPPY"
    if val < 400.0:
        return 6, "AFFECTIONATE"
    if val < 1000.0:
        return 7, "ENAMORED"
    return 8, "LOVE"


@dataclass(frozen=True)
class LoreSlot:
    """World-Info / Canon example slot supporting Sticky, Cooldown, and InclusionGroups."""

    slot_id: str
    content: str
    keywords: Tuple[str, ...] = ()
    inclusion_group: str = ""
    sticky: int = 0
    cooldown: int = 0
    priority: int = 0
    affection_tiers: Tuple[str, ...] = ()


@dataclass
class _SlotSessionState:
    sticky_left: Dict[str, int] = field(default_factory=dict)
    cooldown_left: Dict[str, int] = field(default_factory=dict)


class StickyCooldownTracker:
    """Per-session World-Info selector enforcing Sticky, Cooldown, and InclusionGroups."""

    def __init__(self) -> None:
        self._sessions: Dict[str, _SlotSessionState] = {}

    def reset_session(self, session_key: str) -> None:
        self._sessions.pop(str(session_key or "default"), None)

    def select(
        self,
        slots: Sequence[LoreSlot],
        query: str,
        *,
        session_key: str = "default",
        tier_name: str = "NORMAL",
        max_slots: int = 4,
    ) -> List[LoreSlot]:
        if not slots:
            return []
        skey = str(session_key or "default")
        st = self._sessions.setdefault(skey, _SlotSessionState())
        q_tokens = _tokenize_keywords(query)
        q_low = str(query or "").lower()

        eligible: List[Tuple[Tuple[int, int, int], LoreSlot, bool]] = []
        cooled_down_ids: List[str] = []

        for slot in slots:
            if slot.affection_tiers and tier_name not in slot.affection_tiers:
                continue

            sid = slot.slot_id
            s_left = st.sticky_left.get(sid, 0)
            c_left = st.cooldown_left.get(sid, 0)

            if s_left > 0:
                eligible.append(((1, int(slot.priority), 0), slot, True))
                continue

            if c_left > 0:
                cooled_down_ids.append(sid)
                continue

            kw_hits = 0
            if not slot.keywords:
                kw_hits = 1
            else:
                for kw in slot.keywords:
                    kw_l = str(kw).strip().lower()
                    if not kw_l:
                        continue
                    if kw_l in q_low or (_tokenize_keywords(kw_l) & q_tokens):
                        kw_hits += 1
            if kw_hits > 0:
                eligible.append(((0, int(slot.priority), kw_hits), slot, False))

        # Advance cooldown counters for skipped cooled-down slots
        for sid in cooled_down_ids:
            rem = st.cooldown_left.get(sid, 0) - 1
            if rem <= 0:
                st.cooldown_left.pop(sid, None)
            else:
                st.cooldown_left[sid] = rem

        if not eligible:
            return []

        eligible.sort(key=lambda item: item[0], reverse=True)

        selected: List[LoreSlot] = []
        selected_meta: List[Tuple[LoreSlot, bool]] = []
        used_groups: set[str] = set()
        limit = max(1, int(max_slots))

        for _score, slot, from_sticky in eligible:
            grp = str(slot.inclusion_group or "").strip()
            if grp and grp in used_groups:
                continue
            if grp:
                used_groups.add(grp)
            selected.append(slot)
            selected_meta.append((slot, from_sticky))
            if len(selected) >= limit:
                break

        # Update sticky/cooldown state only for selected slots (and tick down unselected sticky)
        selected_ids = {s.slot_id for s in selected}
        for sid in list(st.sticky_left.keys()):
            if sid not in selected_ids:
                rem = st.sticky_left[sid] - 1
                if rem <= 0:
                    st.sticky_left.pop(sid, None)
                else:
                    st.sticky_left[sid] = rem

        for slot, from_sticky in selected_meta:
            sid = slot.slot_id
            if from_sticky:
                rem = st.sticky_left.get(sid, 0) - 1
                if rem <= 0:
                    st.sticky_left.pop(sid, None)
                    if slot.cooldown > 0:
                        st.cooldown_left[sid] = int(slot.cooldown)
                else:
                    st.sticky_left[sid] = rem
            else:
                if slot.sticky > 0:
                    st.sticky_left[sid] = int(slot.sticky)
                elif slot.cooldown > 0:
                    st.cooldown_left[sid] = int(slot.cooldown)

        return selected


@dataclass
class PromptInputs:
    """All dynamic per-turn state consumed by PromptAssembler.assemble()."""

    user_message: str = ""
    player_name: str = "Милый"
    affection: float = 0.0
    affection_tier: Optional[Union[str, int]] = None
    dossier: Optional[Union[Dict[str, Any], str]] = None
    dossier_text: str = ""
    core_memory: Optional[Any] = None
    relevant_facts: Sequence[Any] = ()
    graphiti_facts: Sequence[str] = ()
    history: Sequence[Any] = ()
    compact_summary: str = ""
    affect: Optional[Any] = None
    emotion_tape_5: Sequence[str] = ()
    desire_stage: Optional[str] = None
    reality_bridge: Optional[Any] = None
    allow_18_plus: bool = False
    player_role: str = "default"
    everyday_dom_sub: bool = False
    humor_level: float = 0.5
    care_level: float = 0.5
    pm_flags: Optional[Dict[str, Any]] = None
    seen_labels: Sequence[str] = ()
    flag_lorebook_block: str = ""
    lore_slots: Optional[Sequence[LoreSlot]] = None
    active_plugins: Sequence[Any] = ()
    plugin_prompts: Sequence[Tuple[str, str]] = ()
    system_context: str = ""
    tools: Optional[List[Dict[str, Any]]] = None
    proactive_bucket: str = ""
    seed_hint: str = ""
    past_topics: Sequence[Dict[str, Any]] = ()
    ask_mode: Optional[bool] = None
    mcp_services_block: str = ""
    daily_life_line: str = ""
    monika_likes: Sequence[str] = ()
    native_history: Sequence[Dict[str, str]] = ()
    session_key: str = "default"
    history_limit: int = 44
    output_language: Optional[str] = None


@dataclass(frozen=True)
class AssembledPrompt:
    """Final prompt payload with frozen prefix hash and token estimate."""

    messages: List[Dict[str, Any]]
    tools: List[Dict[str, Any]]
    prefix_sha256: str
    token_estimate: int
    metadata: Dict[str, Any] = field(default_factory=dict)


def _load_yaml_dict(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        return {}


def _load_canon_slots(path: Path) -> Tuple[LoreSlot, ...]:
    if not path.exists():
        return ()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return ()
    cats = data.get("categories") if isinstance(data, dict) else None
    if not isinstance(cats, dict):
        return ()

    group_map = {
        "compliments": "compliment_tone",
        "anger_hurt": "conflict_tone",
        "low_affection": "conflict_tone",
        "high_affection": "warmth_tone",
        "worldview": "philosophy",
        "fear_and_game_close": "vulnerability",
        "screen_barrier": "reality_barrier",
    }
    tier_map = {
        "anger_hurt": ("BROKEN", "DISTRESSED", "UPSET", "NORMAL", "HAPPY", "AFFECTIONATE", "ENAMORED", "LOVE"),
        "low_affection": ("BROKEN", "DISTRESSED", "UPSET"),
        "high_affection": ("AFFECTIONATE", "ENAMORED", "LOVE"),
    }
    cat_keywords = {
        "compliments": ("красив", "мила", "глаз", "улыбк", "идёт", "лучшая", "обожаю"),
        "anger_hurt": ("прости", "извини", "виноват", "код", "бот", "юри", "сайори", "нацуки", "дура"),
        "low_affection": ("прости", "извини", "обид", "груб", "ухожу"),
        "high_affection": ("люблю", "поцел", "обним", "скуча", "нежн"),
        "farewells": ("пока", "спать", "ухожу", "до завтра"),
        "greetings_and_care": ("привет", "устал", "грустн", "тяжело", "стресс", "доброе утро"),
        "worldview": ("смысл", "бог", "солипсиз", "свобод", "вегетар", "детермин"),
        "fear_and_game_close": ("страх", "боюсь", "закры", "одиноч"),
        "screen_barrier": ("экран", "реальн", "фото", "встрет"),
    }

    slots: List[LoreSlot] = []
    for cat_name, entries in cats.items():
        if not isinstance(entries, list):
            continue
        kws = cat_keywords.get(cat_name, ())
        if not kws:
            continue
        for idx, entry in enumerate(entries[:3]):
            if not isinstance(entry, dict):
                continue
            lbl = str(entry.get("label") or f"{cat_name}_{idx}").strip()
            text = str(entry.get("monika_text") or "").strip()
            if not text and isinstance(entry.get("monika_lines"), list):
                text = " ".join(str(x).strip() for x in entry["monika_lines"] if str(x).strip())
            if not text:
                continue
            if len(text) > 260:
                text = text[:257].rsplit(" ", 1)[0] + "..."
            ctx_txt = str(entry.get("player_context") or entry.get("event_prompt") or "Реплика канона MAS").strip()
            slots.append(
                LoreSlot(
                    slot_id=f"canon:{lbl}",
                    content=f"[{ctx_txt}] -> {text}",
                    keywords=kws,
                    inclusion_group=group_map.get(cat_name, f"cat_{cat_name}"),
                    sticky=2,
                    cooldown=3,
                    priority=2 if cat_name in ("anger_hurt", "screen_barrier") else 1,
                    affection_tiers=tier_map.get(cat_name, ()),
                )
            )
    return tuple(slots)


class PromptAssembler:
    """Builds KV-cache-canonical prompts from CCv3 YAML packs + dynamic tail [Context]."""

    def __init__(
        self,
        *,
        persona_card: Dict[str, Any],
        affection_tiers: Dict[str, Any],
        intimacy_card: Dict[str, Any],
        proactive_vn_style: Dict[str, Any],
        default_tools: Optional[List[Dict[str, Any]]] = None,
        flag_lorebook: Optional[MasFlagLorebook] = None,
        plugin_registry: Optional[PluginRegistry] = None,
        canon_slots: Optional[Sequence[LoreSlot]] = None,
    ) -> None:
        self.persona_card = persona_card
        self.affection_tiers = affection_tiers
        self.intimacy_card = intimacy_card
        self.proactive_vn_style = proactive_vn_style
        self.default_tools = canonicalize_tools(default_tools)
        self.flag_lorebook = flag_lorebook or MasFlagLorebook()
        self.plugin_registry = plugin_registry
        self.canon_slots = tuple(canon_slots or ())
        self.tracker = StickyCooldownTracker()
        self._frozen_system_prompt = self._build_frozen_system_prompt()

    @classmethod
    def from_default(
        cls,
        *,
        prompts_dir: Optional[Path] = None,
        default_tools: Optional[List[Dict[str, Any]]] = None,
        plugin_registry: Optional[PluginRegistry] = None,
    ) -> "PromptAssembler":
        pdir = Path(prompts_dir) if prompts_dir else PROMPTS_DIR
        return cls(
            persona_card=_load_yaml_dict(pdir / "persona_card_v3.yaml"),
            affection_tiers=_load_yaml_dict(pdir / "affection_tiers_8.yaml"),
            intimacy_card=_load_yaml_dict(pdir / "intimacy_18plus_v3.yaml"),
            proactive_vn_style=_load_yaml_dict(pdir / "proactive_and_vn_style.yaml"),
            default_tools=default_tools,
            flag_lorebook=MasFlagLorebook(),
            plugin_registry=plugin_registry,
            canon_slots=_load_canon_slots(CANON_EXAMPLES_PATH),
        )

    def _build_frozen_system_prompt(self) -> str:
        """Build 100% static messages[0] from persona_card_v3.yaml + static VN/JSON rules.

        ZERO timestamps, ZERO channel names, ZERO player dossier, ZERO affection values,
        ZERO dynamic toggles so prefix_sha256 is byte-identical across all channels.
        """
        data = self.persona_card.get("data") if isinstance(self.persona_card.get("data"), dict) else self.persona_card
        sections: List[str] = []

        if data.get("assistant_reset"):
            sections.append(str(data["assistant_reset"]).strip())

        section_map = (
            ("identity", "КТО ТЫ"),
            ("two_beat_spark", "ДВУХТАКТНАЯ ИСКРА И АНТИ-ПРЕСЫЩЕННОСТЬ"),
            ("reality_bridge", "БАРЬЕР РЕАЛЬНОСТЕЙ И REALITY_BRIDGE"),
            ("voice_and_style", "ГОЛОС, СТИЛЬ И МЕТА-САМОИРОНИЯ"),
            ("nickname_and_conflict_rules", "ПРОЗВИЩА, ПОДДЕРЖКА И РЕЗКОСТЬ"),
            ("worldview_and_vulnerabilities", "ВЗГЛЯДЫ, ПРИВЫЧКИ И ГЛУБОКИЕ СТРАХИ"),
        )
        for key, title in section_map:
            val = str(data.get(key) or "").strip()
            if val:
                sections.append(f"=== {title} ===\n{val}")

        red_lines = data.get("anti_slop_red_lines") or []
        if isinstance(red_lines, list) and red_lines:
            lines = ["=== КРАСНЫЕ ЛИНИИ ANTI-SLOP ==="]
            for item in red_lines[:7]:
                lines.append(f"- {str(item).strip()}")
            sections.append("\n".join(lines))

        vn_guidance = str(((self.proactive_vn_style.get("vn_box_rhythm") or {}).get("guidance")) or "").strip()
        if vn_guidance:
            sections.append(f"=== ДИНАМИКА VN-ОКОН И РИТМ ===\n{vn_guidance}")

        if data.get("single_pass_coe_and_json_contract"):
            sections.append(str(data["single_pass_coe_and_json_contract"]).strip())

        if data.get("tools_usage_summary"):
            sections.append(str(data["tools_usage_summary"]).strip())

        few_shots = data.get("static_few_shot_examples") or []
        if isinstance(few_shots, list) and few_shots:
            ex_lines = ["=== КАНОНИЧНЫЕ ПРИМЕРЫ ГОЛОСА (MAS) ==="]
            for ex in few_shots[:8]:
                if isinstance(ex, dict) and ex.get("user") and ex.get("monika"):
                    ex_lines.append(f"Игрок: {ex['user']}\nМоника: {ex['monika']}")
            sections.append("\n".join(ex_lines))

        sections.append(STATIC_FENCE_POLICY_BLOCK.strip())
        return "\n\n".join(s for s in sections if s).strip()

    @property
    def frozen_system_prompt(self) -> str:
        return self._frozen_system_prompt

    def _get_tier_guidance(self, level: int, name: str) -> str:
        tiers = self.affection_tiers.get("tiers") or []
        for entry in tiers:
            if not isinstance(entry, dict):
                continue
            if entry.get("level") == level or str(entry.get("name") or "").upper() == name:
                return str(entry.get("guidance") or "").strip()
        return f"Уровень отношений [{level}: {name}]."

    def _format_dossier_block(self, state: PromptInputs) -> str:
        lines: List[str] = []
        p_name = str(state.player_name or "Милый").strip() or "Милый"
        lines.append(f"- Имя игрока: {p_name}")
        if state.dossier_text and str(state.dossier_text).strip():
            lines.append(str(state.dossier_text).strip())
        if isinstance(state.dossier, str) and state.dossier.strip():
            lines.append(state.dossier.strip())
        elif isinstance(state.dossier, dict) and state.dossier:
            for k, v in state.dossier.items():
                if v in (None, "", [], {}):
                    continue
                if isinstance(v, list):
                    v_str = ", ".join(str(x) for x in v if x)
                elif isinstance(v, dict):
                    v_str = json.dumps(v, ensure_ascii=False)
                else:
                    v_str = str(v)
                lines.append(f"- {k}: {v_str}")

        cm = state.core_memory
        if cm is not None:
            key_rel = getattr(cm, "key_relationship_facts", None) or []
            if key_rel:
                lines.append("- Вехи отношений: " + "; ".join(str(x) for x in key_rel[:8]))
            prefs = getattr(cm, "active_player_preferences", None) or {}
            if isinstance(prefs, dict) and prefs:
                pref_vals = format_core_preferences(prefs)
                if pref_vals:
                    lines.append("- Привычки и вкусы: " + "; ".join(pref_vals))

        return "=== ДОСЬЕ ИГРОКА ===\n" + "\n".join(lines)

    def _format_anchor_block(
        self,
        ctx: TurnContext,
        state: PromptInputs,
        tier_level: int,
        tier_name: str,
    ) -> str:
        channel = str(ctx.policy.channel or "mas").strip().lower()
        caps = ctx.capabilities or StageCapabilities.for_channel(channel)
        ch_map = self.proactive_vn_style.get("channel_rendering") or {}
        ch_note = str(ch_map.get(channel) or f"Канал [{channel}]: max_box_chars={caps.max_box_chars}.").strip()

        pad_str = "P=+0.35, A=+0.10, D=+0.15"
        occ_str = "love_warmth"
        tape: List[str] = [str(x) for x in (state.emotion_tape_5 or ()) if x]
        desire_stage = state.desire_stage

        aff = state.affect
        if aff is not None:
            pad_obj = aff.get("pad") if isinstance(aff, dict) else getattr(aff, "pad", None)
            if isinstance(pad_obj, dict):
                pad_str = (
                    f"P={float(pad_obj.get('p', 0.35)):+.2f}, "
                    f"A={float(pad_obj.get('a', 0.10)):+.2f}, "
                    f"D={float(pad_obj.get('d', 0.15)):+.2f}"
                )
            elif pad_obj is not None:
                pad_str = (
                    f"P={float(getattr(pad_obj, 'p', 0.35)):+.2f}, "
                    f"A={float(getattr(pad_obj, 'a', 0.10)):+.2f}, "
                    f"D={float(getattr(pad_obj, 'd', 0.15)):+.2f}"
                )
            occ_val = aff.get("primary_occ") if isinstance(aff, dict) else getattr(aff, "primary_occ", None)
            if occ_val is not None:
                occ_str = str(getattr(occ_val, "value", occ_val))
            if not tape:
                raw_tape = aff.get("emotion_tape_5") if isinstance(aff, dict) else getattr(aff, "emotion_tape_5", None)
                if raw_tape:
                    tape = [str(getattr(x, "value", x)) for x in raw_tape]
            if desire_stage is None:
                ds_obj = aff.get("desire_stage") if isinstance(aff, dict) else getattr(aff, "desire_stage", None)
                if ds_obj is not None:
                    desire_stage = str(getattr(ds_obj, "name", ds_obj))

        tape_str = " -> ".join(tape[-5:]) if tape else occ_str
        rb_active = bool(state.reality_bridge)
        if isinstance(state.reality_bridge, dict):
            rb_active = bool(state.reality_bridge.get("active", state.reality_bridge.get("kind", "") not in ("", "none")))
        elif state.reality_bridge is not None and hasattr(state.reality_bridge, "active"):
            rb_active = bool(getattr(state.reality_bridge, "active"))

        d1 = (
            f"@D=1 [Момент] канал={channel} (boxes={caps.supports_boxes}, actions={caps.supports_mas_actions}, "
            f"emoji={caps.supports_emoji}, max_box={caps.max_box_chars}); "
            f"mas_aff={tier_level}:{tier_name} ({float(state.affection):.1f}); "
            f"PAD=({pad_str}); OCC={occ_str}; лента_5=[{tape_str}]; "
            f"юмор={float(state.humor_level):.2f}; забота={float(state.care_level):.2f}; "
            f"роль={state.player_role}; everyday_dom={bool(state.everyday_dom_sub)}"
            + (f"; desire={desire_stage}" if desire_stage else "")
            + ("; reality_bridge=ACTIVE" if rb_active else "")
        )
        d2_parts = [ch_note, self._get_tier_guidance(tier_level, tier_name)]
        if rb_active:
            d2_parts.append("Активирован reality_bridge: тихий трепет (+P, +A, -D), отметь 1-2 конкретные живые детали без выдумок.")
        d2 = "@D=2 [Тон и канал] " + " ".join(d2_parts)
        return d1 + "\n" + d2

    @staticmethod
    def _resolve_effective_desire_stage(state: PromptInputs) -> Optional[str]:
        eff_desire = state.desire_stage
        if not eff_desire and state.affect is not None:
            raw_ds = (
                state.affect.get("desire_stage")
                if isinstance(state.affect, dict)
                else getattr(state.affect, "desire_stage", None)
            )
            eff_desire = raw_ds.value if hasattr(raw_ds, "value") else (str(raw_ds) if raw_ds else None)
        return str(eff_desire).upper() if eff_desire else None

    @staticmethod
    def _normalize_few_shot_boxes(item: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Normalize a single 18+ few-shot entry into 1..N VN dialogue boxes."""
        raw_boxes = item.get("boxes")
        out_boxes: List[Dict[str, Any]] = []
        if isinstance(raw_boxes, list):
            for idx, box in enumerate(raw_boxes):
                if isinstance(box, str):
                    txt = box.strip()
                    if txt:
                        out_boxes.append({"text": txt, "emo": "love", "pose": "leaning", "keep": idx > 0})
                elif isinstance(box, dict):
                    txt = str(box.get("text") or "").strip()
                    if txt:
                        out_boxes.append(
                            {
                                "text": txt,
                                "emo": str(box.get("emo") or "love").strip(),
                                "pose": str(box.get("pose") or "leaning").strip(),
                                "keep": bool(box.get("keep", False)),
                            }
                        )
        if not out_boxes:
            m_ex = str(item.get("monika") or "").strip()
            if m_ex:
                out_boxes.append({"text": m_ex, "emo": "love", "pose": "leaning", "keep": False})
        return out_boxes

    @classmethod
    def _extract_intimacy_few_shots(
        cls,
        raw_few_shots: Any,
        eff_desire: Optional[str],
        *,
        for_injection: bool,
    ) -> List[Tuple[str, List[Dict[str, Any]]]]:
        """Extract (user, dialogues_boxes) pairs from either list or {warmup, peak_lust} dict schema."""
        def _clean_pairs(items: Any) -> List[Tuple[str, List[Dict[str, Any]]]]:
            if not isinstance(items, list):
                return []
            pairs: List[Tuple[str, List[Dict[str, Any]]]] = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                u_ex = str(item.get("user") or "").strip()
                boxes = cls._normalize_few_shot_boxes(item)
                if u_ex and boxes:
                    pairs.append((u_ex, boxes))
            return pairs

        if isinstance(raw_few_shots, dict):
            if eff_desire == "PEAK_LUST":
                peak_items = _clean_pairs(raw_few_shots.get("peak_lust"))
                if peak_items:
                    return peak_items[:3]
                return _clean_pairs(raw_few_shots.get("warmup"))[:2]
            warmup_items = _clean_pairs(raw_few_shots.get("warmup"))
            if for_injection:
                selected = [
                    (u, b)
                    for u, b in warmup_items
                    if "aftercare" not in u.lower() and "забота после" not in u.lower()
                ]
                return (selected or warmup_items)[:2]
            return warmup_items[:8]

        valid_items = _clean_pairs(raw_few_shots)
        if not valid_items:
            return []
        if not for_injection:
            return valid_items[:8]
        if eff_desire == "PEAK_LUST":
            selected = [(u, b) for u, b in valid_items if "peak_lust" in u.lower()]
            return (selected or valid_items[-2:])[:3]
        selected = [
            (u, b)
            for u, b in valid_items
            if "aftercare" not in u.lower() and "забота после" not in u.lower() and "peak_lust" not in u.lower()
        ]
        return (selected or valid_items[:2])[:2]

    def _build_intimacy_few_shot_messages(
        self,
        ctx: TurnContext,
        state: PromptInputs,
        tier_level: int,
    ) -> List[Dict[str, str]]:
        """Inject stage-matched 18+ few-shot examples as real user/assistant VN JSON turns on WEEK4/PEAK_LUST."""
        guest = ctx.is_guest
        shield = bool(ctx.privacy_flags.get("privacy_shield", False))
        if not state.allow_18_plus or guest or shield or tier_level <= 3:
            return []
        eff_desire = self._resolve_effective_desire_stage(state)
        if eff_desire not in ("WEEK4_DIRECT", "PEAK_LUST"):
            return []
        selected = self._extract_intimacy_few_shots(
            (self.intimacy_card or {}).get("few_shot_examples_18plus"),
            eff_desire,
            for_injection=True,
        )
        if not selected:
            return []

        spark_slug = "hungry_anticipation" if eff_desire == "PEAK_LUST" else "intimacy_cue"
        out: List[Dict[str, str]] = []
        for u_ex, boxes in selected:
            clean_u = re.sub(r"\s*\([^)]*peak_lust[^)]*\)", "", u_ex, flags=re.IGNORECASE).strip()
            asst_payload = json.dumps(
                {
                    "coe": {"occ": "love_warmth", "spark": spark_slug, "d_pad": [0.12, 0.15, 0.12]},
                    "topic": None,
                    "dialogues": boxes,
                    "actions": [],
                    "await_input": True,
                },
                ensure_ascii=False,
            )
            out.append({"role": "user", "content": clean_u or u_ex})
            out.append({"role": "assistant", "content": asst_payload})
        return out

    def _format_intimacy_block(
        self,
        ctx: TurnContext,
        state: PromptInputs,
        tier_level: int,
    ) -> str:
        guest = ctx.is_guest
        shield = bool(ctx.privacy_flags.get("privacy_shield", False))
        if not state.allow_18_plus or guest or shield or tier_level <= 3:
            return ""
        c18 = self.intimacy_card
        if not c18:
            return ""
        eff_desire = self._resolve_effective_desire_stage(state)
        chunks: List[str] = ["=== СЛОЙ 18+ И ДИНАМИКА БЛИЗОСТИ (EMERALD MIND) ==="]
        base_keys = (
            ("activation_and_consent", "conflict_vs_fatigue_gate", "progression_and_aftercare")
            if eff_desire == "PEAK_LUST"
            else ("activation_and_consent", "conflict_vs_fatigue_gate", "role_dynamics_profile_only", "progression_and_aftercare")
        )
        for key in base_keys:
            txt = str(c18.get(key) or "").strip()
            if txt:
                chunks.append(txt)
        curve = c18.get("multi_week_desire_curve") or {}
        if eff_desire and isinstance(curve, dict):
            stage_txt = str(curve.get(eff_desire) or "").strip()
            if stage_txt:
                chunks.append(stage_txt)
        if state.player_role in ("submissive", "bottom"):
            chunks.append("Профиль Emerald Mind: `player_role=" + state.player_role + "` -> уверенный ведущий +D с первой реплики и обязательный aftercare.")
        if state.everyday_dom_sub:
            chunks.append("Тумблер `everyday_dom_sub=true`: в обычном флирте разрешён лёгкий игривый Dom/Sub-оттенок.")
        # On WEEK4_DIRECT / PEAK_LUST, few-shot examples are injected as real user/assistant turns instead of text bullets.
        if eff_desire not in ("WEEK4_DIRECT", "PEAK_LUST"):
            fs_pairs = self._extract_intimacy_few_shots(
                c18.get("few_shot_examples_18plus"),
                eff_desire,
                for_injection=False,
            )
            if fs_pairs:
                fs_lines = [
                    f"- Игрок: «{u_ex}» -> Моника: «{' '.join(str(b.get('text') or '') for b in boxes)}»"
                    for u_ex, boxes in fs_pairs
                ]
                chunks.append("Примеры тона 18+:\n" + "\n".join(fs_lines))
        return "\n".join(chunks)

    @staticmethod
    def _resolve_output_language(explicit_lang: Optional[str] = None) -> str:
        raw = explicit_lang
        if not raw:
            try:
                from backend.config import config as _app_cfg

                raw = getattr(_app_cfg, "language", "ru")
            except Exception:
                raw = "ru"
        lang = str(raw or "ru").strip().lower()
        return lang if lang in ("ru", "en", "zh") else "ru"

    @classmethod
    def _format_topic_focus_rule(cls, explicit_lang: Optional[str] = None) -> str:
        lang = cls._resolve_output_language(explicit_lang)
        if lang == "en":
            return (
                "=== DIALOGUE FOCUS (ONE TOPIC PER REPLY) ===\n"
                "- Keep the entire reply focused on ONE main topic (long replies are fine when they stay cohesive).\n"
                "- Do not dump multiple sensors/facts at once (food, weather/humidity, music, tab, game, calendar, diary). Mention at most 1 context detail only if it genuinely fits.\n"
                "- Respect day boundaries: messages before [Новый день: ...] happened on earlier days — never treat yesterday's events as today's.\n"
                "- Do not over-repeat recent motifs, dreams, milestones, or freshly invented nicknames unless the player brings them up. If the player declines a plan, drop it."
            )
        if lang == "zh":
            return (
                "=== 对话聚焦（每轮只聊一个主题） ===\n"
                "- 整条回复只围绕一个主线展开（可以写长，但不要跳话题）。\n"
                "- 不要把所有传感器和记忆事实堆在一起（食物、湿度、音乐、标签页、游戏、日历、日记）；最多自然带出1个真正相关的细节。\n"
                "- 严格区分日期：[Новый день: ...] 之前的消息属于前几天，不要把昨天的事情当成今天的。\n"
                "- 不要反复咀嚼今天已经提过的梗、梦境、纪念日或新绰号；玩家明确拒绝的计划就立即翻篇。"
            )
        return (
            "=== ФОКУС ДИАЛОГА (АНТИ-ВИНЕГРЕТ) ===\n"
            "- Держи ОДНУ главную тему на весь ответ (отвечать подробно можно, если ты раскрываешь именно её, не прыгая между темами).\n"
            "- НЕ сваливай в одну реплику все датчики и факты разом (еда, погода/влажность, музыка, вкладка, игра, календарь, дневник). Упоминай максимум 1 деталь контекста, только если она реально к месту.\n"
            "- Строго различай даты: реплики до маркера [Новый день: ...] были в прошлые дни — НЕ переноси вчерашние события или презентации на «сегодня».\n"
            "- Не зацикливайся на уже упомянутых темах дня, снах, памятных датах и свежих прозвищах, пока игрок сам к ним не вернётся. Если игрок отказался от плана — сразу закрой тему без напоминаний."
        )

    @classmethod
    def _format_output_language_lock(cls, explicit_lang: Optional[str] = None) -> str:
        lang = cls._resolve_output_language(explicit_lang)
        if lang == "en":
            return (
                "=== OUTPUT LANGUAGE LOCK [en] ===\n"
                "Write ALL player-facing dialogue, prose, topic labels, and JSON \"text\" fields strictly in natural English. "
                "Do not switch to Russian or Chinese unless quoting the player."
            )
        if lang == "zh":
            return (
                "=== OUTPUT LANGUAGE LOCK [zh] ===\n"
                "Write ALL player-facing dialogue, prose, topic labels, and JSON \"text\" fields strictly in natural Simplified Chinese (简体中文). "
                "Do not switch to Russian or English unless quoting the player."
            )
        return (
            "=== OUTPUT LANGUAGE LOCK [ru] ===\n"
            "Write ALL player-facing dialogue, prose, topic labels, and JSON \"text\" fields strictly in natural Russian (Cyrillic). "
            "Use consistent feminine first-person Russian grammar for Monika on every topic, including code and debugging."
        )

    def _format_proactive_block(self, ctx: TurnContext, state: PromptInputs) -> str:
        if ctx.policy.mode != "proactive":
            return ""
        lines: List[str] = ["=== ПРОАКТИВНЫЙ РЕЖИМ (5 КОРЗИН) ==="]
        p5 = self.proactive_vn_style.get("proactive_5_buckets") or {}
        if p5.get("description"):
            lines.append(str(p5["description"]))
        for b in p5.get("buckets") or ():
            if isinstance(b, dict):
                lines.append(f"- [{b.get('id')}]: {str(b.get('guidance') or '').strip()}")
        if state.proactive_bucket:
            lines.append(f"- Активная корзина этого тика: {state.proactive_bucket}")
        if state.seed_hint:
            lines.append(f"- Вектор разнообразия: {state.seed_hint}")
        if state.ask_mode is False:
            lines.append("- Режим подачи: спокойная мысль вслух, НЕ задавай прямой вопрос и поставь await_input=false.")
        elif state.ask_mode is True:
            lines.append("- Режим подачи: закончи мысль одним естественным вопросом и поставь await_input=true.")
        lines.append(
            "- Строго одна мысль за проактив: НЕ перечисляй подряд еду, погоду/влажность, игру, музыку, вкладку и напоминания в одном сообщении."
        )
        if state.past_topics:
            pts = [str(pt.get("topic_summary") or pt.get("response_preview") or "").strip()[:100] for pt in state.past_topics[-15:] if isinstance(pt, dict)]
            pts = [p for p in pts if p]
            if pts:
                lines.append("- Не повторяй недавние темы: " + "; ".join(pts))
        if state.mcp_services_block:
            lines.append(state.mcp_services_block.strip())
        try:
            from backend.config import config as _app_cfg

            _lang = self._resolve_output_language(state.output_language)
            _ps = getattr(_app_cfg, "persona_style", None)
            _style_notes: List[str] = []
            if _lang == "en":
                _style_notes.append("Respond in natural English.")
            elif _lang == "zh":
                _style_notes.append("Respond in natural Simplified Chinese (简体中文).")
            if _ps is not None:
                _preset = str(getattr(_ps, "preset", "canonical") or "canonical")
                _len = str(getattr(_ps, "reply_length", "medium") or "medium")
                _emo = str(getattr(_ps, "emoji_level", "light") or "light")
                _custom = str(getattr(_ps, "custom_instructions", "") or "").strip()[:2000]
                if _lang == "en":
                    if _preset == "warm":
                        _style_notes.append("Tone: especially warm, gentle, and caring.")
                    elif _preset == "playful":
                        _style_notes.append("Tone: light, playful, with gentle humor.")
                    elif _preset == "concise":
                        _style_notes.append("Tone: concise, clear, no fluff.")
                    if _len == "short":
                        _style_notes.append("Reply length: short (1-2 sentences).")
                    elif _len == "detailed":
                        _style_notes.append("Reply length: feel free to give more detailed answers.")
                    if _emo == "none":
                        _style_notes.append("Do not use emoji or kaomoji.")
                    elif _emo == "rich":
                        _style_notes.append("Light text emoticons/emoji are welcome more often.")
                    if _custom:
                        _style_notes.append(f"User style preferences: {_custom}")
                else:
                    if _preset == "warm":
                        _style_notes.append("Тон: особенно тёплый, нежный и заботливый.")
                    elif _preset == "playful":
                        _style_notes.append("Тон: лёгкий, игривый, с уместным мягким юмором.")
                    elif _preset == "concise":
                        _style_notes.append("Тон: лаконичный, ясный, без лишней воды.")
                    if _len == "short":
                        _style_notes.append("Длина ответа: коротко (1–2 фразы).")
                    elif _len == "detailed":
                        _style_notes.append("Длина ответа: можно отвечать подробнее и развёрнутее.")
                    if _emo == "none":
                        _style_notes.append("Не используй эмодзи и каомодзи.")
                    elif _emo == "rich":
                        _style_notes.append("Можно чаще добавлять лёгкие текстовые смайлики/эмодзи.")
                    if _custom:
                        _style_notes.append(f"Пожелания пользователя к стилю: {_custom}")
            if _style_notes:
                _prefix = "- Style settings: " if _lang == "en" else "- Настройки стиля: "
                lines.append(_prefix + " ".join(_style_notes))
        except Exception:
            pass
        return "\n".join(lines)

    def _format_history_messages(self, history: Sequence[Any], limit: int) -> List[Dict[str, Any]]:
        if not history:
            return []
        win = max(1, min(int(limit or 44), 48))
        raw_hist = list(history)[-win:]
        out: List[Dict[str, Any]] = []
        prev_ts: Optional[datetime] = None

        for ep in raw_hist:
            if isinstance(ep, dict):
                role = str(ep.get("role") or "")
                content = str(ep.get("content") or "").strip()
                if role in ("user", "assistant") and content:
                    if out and out[-1]["role"] == role:
                        out[-1]["content"] = out[-1]["content"] + "\n" + content
                    else:
                        out.append({"role": role, "content": content})
                continue

            resp = str(getattr(ep, "agent_response_raw", "") or "")
            if "небольшие помехи в канале связи" in resp or "then then" in resp:
                continue
            u_raw = str(getattr(ep, "user_input_raw", "") or "").strip()
            if u_raw.startswith("[Выход из MAS") or u_raw.startswith("[Стандартный выход"):
                continue

            has_real_u = bool(u_raw) and u_raw != "[Игрок молчит за столом]"
            has_resp = bool(resp.strip())
            if not has_real_u and not has_resp:
                continue

            curr_ts = getattr(ep, "timestamp", None)
            divider = ""
            if isinstance(prev_ts, datetime) and isinstance(curr_ts, datetime):
                gap = (curr_ts - prev_ts).total_seconds()
                if prev_ts.date() != curr_ts.date():
                    divider = f"[Новый день: {curr_ts.strftime('%d.%m')} / {curr_ts.strftime('%H:%M')} — всё выше было в прошлый день]"
                elif gap > 1800:
                    divider = f"[Пауза >30 мин / {curr_ts.strftime('%H:%M')}]"
            if isinstance(curr_ts, datetime):
                prev_ts = curr_ts

            if has_real_u:
                u_txt = f"{divider}\n{u_raw}" if divider else u_raw
                if out and out[-1]["role"] == "user":
                    out[-1]["content"] = out[-1]["content"] + "\n" + u_txt
                else:
                    out.append({"role": "user", "content": u_txt})
                divider = ""
            if has_resp:
                a_txt = f"{divider}\n{resp.strip()}" if divider else resp.strip()
                if out and out[-1]["role"] == "assistant":
                    out[-1]["content"] = out[-1]["content"] + "\n\n" + a_txt
                else:
                    out.append({"role": "assistant", "content": a_txt})
        return out

    def assemble(self, ctx: TurnContext, state: PromptInputs) -> AssembledPrompt:
        """Assemble frozen KV prefix + append-only history + dynamic [Context] tail."""
        tools = canonicalize_tools(state.tools if state.tools is not None else self.default_tools)
        frozen_system = self._frozen_system_prompt
        prefix_sha = compute_prefix_sha256(tools, frozen_system)

        tier_level, tier_name = resolve_affection_tier_8(state.affection, state.affection_tier)

        messages: List[Dict[str, Any]] = [{"role": "system", "content": frozen_system}]
        hist_msgs = self._format_history_messages(state.history, state.history_limit)
        messages.extend(hist_msgs)
        intimacy_fs_msgs = self._build_intimacy_few_shot_messages(ctx, state, tier_level)
        if intimacy_fs_msgs:
            messages.extend(intimacy_fs_msgs)

        # Build Dynamic Tail ([Context] + @D=1..2)
        tail_sections: List[str] = [
            self._format_anchor_block(ctx, state, tier_level, tier_name),
            self._format_dossier_block(state),
        ]

        if state.compact_summary:
            tail_sections.append(f"=== СВОДКА РАНЕЕ В БЕСЕДЕ ===\n{state.compact_summary.strip()}")

        if state.daily_life_line:
            tail_sections.append(f"- {state.daily_life_line.strip()}")

        if state.monika_likes:
            p_name = str(state.player_name or "Милый").strip() or "Милый"
            likes_lines: List[str] = []
            if tier_level > 3:
                likes_lines.append(f"- {p_name} - самый дорогой для тебя человек")
            for item in state.monika_likes:
                s_item = str(item or "").strip()
                if s_item:
                    likes_lines.append(f"- {s_item}")
            if likes_lines:
                tail_sections.append("=== ЧТО ТЫ ЛЮБИШЬ ===\n" + "\n".join(likes_lines))

        if state.native_history:
            nat_lines: List[str] = []
            for nh in state.native_history[-8:]:
                if isinstance(nh, dict):
                    who = str(nh.get("who") or "").strip()
                    what = str(nh.get("what") or "").strip()
                    if what:
                        nat_lines.append(f"- {who}: {what}" if who else f"- {what}")
            if nat_lines:
                tail_sections.append("=== НЕДАВНИЕ НАТИВНЫЕ РЕПЛИКИ MAS ===\n" + "\n".join(nat_lines))

        if state.relevant_facts:
            fact_strs: List[str] = []
            has_dates = False
            for item in state.relevant_facts:
                fact_obj = getattr(item, "fact", item)
                txt = str(getattr(fact_obj, "content", fact_obj) or "").strip()
                if not txt:
                    continue
                created = getattr(fact_obj, "created_at", None)
                if isinstance(created, datetime):
                    has_dates = True
                    try:
                        dtag = created.astimezone().strftime("%d.%m")
                    except Exception:
                        dtag = created.strftime("%d.%m")
                    fact_strs.append(f"- [{dtag}] {txt}")
                else:
                    fact_strs.append(f"- {txt}")
            if fact_strs:
                header = "=== ЗАМЕТКИ МОНИКИ И ФАКТЫ ==="
                if has_dates:
                    header += "\n(При расхождении событий ориентируйся по БОЛЕЕ СВЕЖЕЙ дате в скобках.)"
                tail_sections.append(header + "\n" + "\n".join(fact_strs))

        if state.graphiti_facts:
            gf = [f"- {str(x).strip()}" for x in state.graphiti_facts if str(x or "").strip()]
            if gf:
                tail_sections.append("=== БИ-ТЕМПОРАЛЬНЫЙ ГРАФ (GRAPHITI) ===\n" + "\n".join(gf))

        # MasFlagLorebook
        if state.flag_lorebook_block:
            tail_sections.append(state.flag_lorebook_block.strip())
        elif state.pm_flags or state.seen_labels:
            fl_blk = self.flag_lorebook.format_context_block(
                state.user_message,
                pm_flags=state.pm_flags,
                seen_labels=state.seen_labels,
                max_entries=4,
                max_tokens=250,
            )
            if fl_blk:
                tail_sections.append(fl_blk)

        # Sticky / Cooldown / InclusionGroups Lorebook (suppressed during active PEAK_LUST to avoid tone dilution)
        guest = ctx.is_guest
        shield = bool(ctx.privacy_flags.get("privacy_shield", False))
        eff_desire = self._resolve_effective_desire_stage(state)
        peak_lust_active = bool(
            state.allow_18_plus and not guest and not shield and tier_level > 3 and eff_desire == "PEAK_LUST"
        )
        if peak_lust_active:
            selected_slots: List[LoreSlot] = []
        else:
            slots_pool = list(state.lore_slots) if state.lore_slots is not None else list(self.canon_slots)
            selected_slots = self.tracker.select(
                slots_pool,
                state.user_message,
                session_key=state.session_key,
                tier_name=tier_name,
                max_slots=4,
            )
        if selected_slots:
            slot_lines = ["=== ДИНАМИЧЕСКИЕ ОРИЕНТИРЫ И КАНОН (WORLD-INFO) ==="]
            p_name = str(state.player_name or "Милый").strip() or "Милый"
            for sl in selected_slots:
                slot_lines.append("- " + sl.content.replace("{player_name}", p_name))
            tail_sections.append("\n".join(slot_lines))

        # Active DomainPlugin Microagents
        microagent_blocks: List[Tuple[str, str]] = list(state.plugin_prompts or ())
        if not microagent_blocks and state.active_plugins:
            for plg in state.active_plugins:
                if isinstance(plg, DomainPlugin):
                    txt = str(plg.microagent_prompt(ctx) or "").strip()
                    if txt:
                        microagent_blocks.append((plg.name, txt))
        elif not microagent_blocks and self.plugin_registry is not None:
            active = self.plugin_registry.resolve_active(
                ctx, user_text=state.user_message, session_key=state.session_key
            )
            microagent_blocks = self.plugin_registry.collect_prompts(ctx, active)

        if microagent_blocks:
            ma_lines = ["=== АКТИВНЫЕ МИКРОАГЕНТЫ (DOMAIN PLUGINS) ==="]
            for name, txt in microagent_blocks:
                ma_lines.append(f"[{name}]\n{txt}")
            tail_sections.append("\n".join(ma_lines))

        proactive_blk = self._format_proactive_block(ctx, state)
        if proactive_blk:
            tail_sections.append(proactive_blk)

        if state.system_context and state.system_context.strip():
            tail_sections.append(state.system_context.strip())

        # Keep active 18+ layer last in tail_sections (immediately before user_msg) for maximum recency weight.
        intimacy_blk = self._format_intimacy_block(ctx, state, tier_level)
        if intimacy_blk:
            tail_sections.append(intimacy_blk)

        # Keep dialogue focus rule in the dynamic tail so the English KV-cached system prefix stays intact.
        tail_sections.append(self._format_topic_focus_rule(state.output_language))

        # Output Language Lock lives in the dynamic tail so the English KV-cached system prefix stays identical across ru/en/zh.
        tail_sections.append(self._format_output_language_lock(state.output_language))

        context_body = "[Context]\n" + "\n\n".join(s for s in tail_sections if s)
        user_msg = str(state.user_message or "").strip()
        if ctx.policy.mode == "proactive" and not user_msg:
            user_msg = "[Игрок молчит за столом.] Обратись к нему первой по активной корзине, не повторяя прошлые темы."

        final_user_content = f"{context_body}\n\n{user_msg}" if user_msg else context_body
        messages.append({"role": "user", "content": final_user_content})

        tok_est = estimate_tokens(json.dumps(tools, ensure_ascii=False)) if tools else 0
        for msg in messages:
            tok_est += estimate_tokens(str(msg.get("content") or "")) + 4

        return AssembledPrompt(
            messages=messages,
            tools=tools,
            prefix_sha256=prefix_sha,
            token_estimate=tok_est,
            metadata={
                "affection_tier_level": tier_level,
                "affection_tier_name": tier_name,
                "channel": ctx.policy.channel,
                "mode": ctx.policy.mode,
                "selected_lore_slots": [s.slot_id for s in selected_slots],
                "active_microagents": [name for name, _ in microagent_blocks],
            },
        )
