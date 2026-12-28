"""Linear CorePipeline: Affect, Memory, MAS Wardrobe/Gifts, Intimacy, and DomainPlugins."""
from __future__ import annotations

import asyncio
import datetime as _dt
import inspect
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from backend.agent.affect import (
    AffectEngine,
    ExternalAffectEvent,
    FLIRT_NSFW_CUES as _DEFAULT_FLIRT_NSFW_CUES,
    classify_reality_bridge,
)
from backend.agent.domains.plugins.base import DomainPlugin, PluginRegistry
from backend.agent.lorebook import WardrobeLorebook
from backend.agent.mas_flag_lorebook import MasFlagLorebook
from backend.embodiment.actions import stop_room_music_for_actions
from backend.hygiene.budget import get_turn_hygiene_context
from backend.hygiene.prompt_fence import TrustTier, fence_external_data
from backend.memory.models import Fact

logger = logging.getLogger("monika.core_pipeline")

PASSIVE_CONTEXT_SAFE_TOOLS = frozenset({
    "mas_action",
    "room_music_play",
    "room_music_pause",
    "room_music_stop",
    "room_music_volume",
    "remember_fact",
    "set_reminder",
    "complete_reminder",
    "lifekit_food_log",
    "lifekit_timer_start",
    "lifekit_countdown_create",
    "fetch_url",
})
PASSIVE_AMBIENT_TAINT_SOURCES = frozenset({"browser_page", "ide_code"})

HARD_SEXTING_CUES: Tuple[str, ...] = (
    "секс", "секстинг", "возбуд", "хочу тебя", "разден", "раздевай",
    "бельё", "белье", "трусик", "лифчик", "голая", "голое", "голой",
    "ласк", "стон", "стони", "фетиш", "домин", "подчин", "пошал", "шалить",
    "грязн", "конч", "оргазм", "член", "киск", "попк", "соск", "минет", "трах", "выеб",
    "дроч", "мокр", "теку", "течё", "на колени", "раздвин", "шлеп", "шлёп",
    "sexy", "horny", "sext", "naughty", "lingerie", "dirty talk", "cum", "climax", "blowjob", "fuck",
)

INTIMATE_PREF_CUES: Tuple[str, ...] = (
    "секс", "интим", "близост", "флирт", "возбуж", "ласк", "поцел", "обним",
    "прикоснов", "груб", "нежн", "домин", "подчин", "бдсм", "bdsm", "фетиш",
    "fetish", "kink", "связ", "наруч", "поз", "бель", "чулк", "гольф", "чокер",
    "ушк", "ободок", "наряд", "раздет", "гол", "груд", "бёдр", "бедр", "поп",
    "похвал", "мальчик", "хозя", "раб", "госпож", "ролев", "фантаз", "табу",
    "границ", "инициатив", "пошл", "мат", "грязн", "конч", "оргазм", "секстинг",
    "ошейн", "шлеп", "привяз", "орал", "минет", "куни", "анал", "страпон",
    "praise", "dom", "sub", "spank", "collar", "choke", "horny",
)
TABOO_PREF_CUES: Tuple[str, ...] = (
    "табу", "не нравится", "не любит", "запрещ", "нельзя", "ненавид", "против",
)

_EXPLICIT_WARDROBE_KEYWORDS: Tuple[str, ...] = (
    "переоде", "одевай", "оден", "надень", "надевай", "сними", "снимай",
    "причёск", "прическ", "волос", "хвост", "косич",
    "одежд", "наряд", "гардероб", "образ", "костюм", "плать",
    "свитер", "толстов", "кофт", "рубаш", "юбк", "лент", "очки", "чокер", "аксессуар",
    "outfit", "clothes", "dress", "wear",
)


def resolve_time_of_day(hour: Optional[int] = None) -> str:
    """Map an hour (0..23) to a Russian time-of-day label."""
    if hour is None:
        try:
            hour = _dt.datetime.now().hour
        except Exception:
            return ""
    if 5 <= hour < 12:
        return "утро"
    if 12 <= hour < 17:
        return "день"
    if 17 <= hour < 23:
        return "вечер"
    return "ночь"


def resolve_privacy_flags(privacy_state: Optional[Any]) -> Tuple[bool, bool]:
    """Return `(guest_mode, privacy_shield)` safely from privacy_state."""
    if privacy_state is None:
        return False, False
    raw_g = getattr(privacy_state, "guest_mode", False)
    guest = bool(raw_g() if callable(raw_g) else raw_g)
    if hasattr(privacy_state, "is_privacy_shield") and callable(privacy_state.is_privacy_shield):
        shield = bool(privacy_state.is_privacy_shield())
    else:
        raw_s = getattr(privacy_state, "privacy_shield", False)
        shield = bool(raw_s() if callable(raw_s) else raw_s)
    return guest, shield


def is_intimacy_allowed(privacy_state: Optional[Any]) -> bool:
    if privacy_state is None:
        return False
    fn = getattr(privacy_state, "is_intimacy_allowed", None)
    if callable(fn):
        try:
            return bool(fn())
        except Exception:
            return False
    return False


def is_sexting_turn(
    user_message: str,
    actions: Optional[List[str]] = None,
    *,
    arousal: float = 0.0,
    allow_18_plus: bool = False,
    is_proactive: bool = False,
) -> bool:
    """Determine whether the current turn is inside an active 18+ sexting/ERP scene."""
    if not allow_18_plus:
        return False
    if actions and any(a in ("sexting_done", "nsfw_climax") for a in actions):
        return True
    if is_proactive:
        return float(arousal or 0.0) >= 0.55
    if float(arousal or 0.0) >= 0.45:
        return True
    low = str(user_message or "").lower()
    return any(cue in low for cue in HARD_SEXTING_CUES)


@dataclass
class CorePreparedTurn:
    """Result of CorePipeline.prepare_turn() consumed by TurnEngine / PromptAssembler."""

    system_context: str = ""
    base_system_context: str = ""
    wardrobe_and_gift_context: str = ""
    active_plugins: List[DomainPlugin] = field(default_factory=list)
    plugin_prompts: List[Tuple[str, str]] = field(default_factory=list)
    intimacy_allowed: bool = False
    guest_mode: bool = False
    privacy_shield: bool = False
    notice_ids: List[str] = field(default_factory=list)
    time_of_day: str = ""
    intimacy_prefs: List[str] = field(default_factory=list)
    intimacy_taboos: List[str] = field(default_factory=list)
    profile_slots: Dict[str, Any] = field(default_factory=dict)
    affect_snapshot: Optional[Any] = None
    reality_bridge: Optional[Any] = None


class CorePipeline:
    """
    Linear core domain pipeline extracted from AgentLoop:
    - Affect / Mood synchronization
    - MAS Wardrobe & Gift lorebook context + action validation + gift memory persistence
    - Intimacy profile cache + memory preferences/taboos + 18+ live flirt hints
    - Fenced System Context assembly (time, perception, session, vision, profile, reminders, HA, notices)
    - Multimodal image preparation with VLM fallback
    - DomainPlugin microagent activation & output filtering
    """

    def __init__(
        self,
        *,
        memory_store: Optional[Any] = None,
        affect_engine: Optional[Any] = None,
        mood_engine: Optional[Any] = None,
        perception: Optional[Any] = None,
        session_manager: Optional[Any] = None,
        vision_analyzer: Optional[Any] = None,
        reminders_store: Optional[Any] = None,
        smarthome_service: Optional[Any] = None,
        notice_queue: Optional[Any] = None,
        privacy_state: Optional[Any] = None,
        gift_store: Optional[Any] = None,
        mas_session_store: Optional[Any] = None,
        profile_store: Optional[Any] = None,
        dossier_store: Optional[Any] = None,
        idle_scheduler: Optional[Any] = None,
        mcp_discovery: Optional[Any] = None,
        speech_arbiter: Optional[Any] = None,
        lorebook: Optional[WardrobeLorebook] = None,
        flag_lorebook: Optional[MasFlagLorebook] = None,
        plugin_registry: Optional[PluginRegistry] = None,
        tainted_policy: str = "balanced",
        intimacy_cache_path: Optional[Path] = None,
    ) -> None:
        self.store = memory_store
        eff_affect = affect_engine if affect_engine is not None else mood_engine
        self.affect_engine = eff_affect
        self.perception = perception
        self.session_manager = session_manager
        self.vision_analyzer = vision_analyzer
        self.reminders_store = reminders_store
        self.smarthome_service = smarthome_service
        self.notice_queue = notice_queue
        self.privacy_state = privacy_state
        self.gift_store = gift_store
        self.mas_session_store = mas_session_store
        self.profile_store = profile_store
        self.dossier_store = dossier_store
        self.idle_scheduler = idle_scheduler
        self.mcp_discovery = mcp_discovery
        self.speech_arbiter = speech_arbiter
        self.lorebook = lorebook or WardrobeLorebook()
        self.flag_lorebook = flag_lorebook or MasFlagLorebook()
        self.plugin_registry = plugin_registry or PluginRegistry()
        self.tainted_policy = str(tainted_policy or "balanced").strip().lower()

        self._cached_mas_intimacy_profile: Optional[Dict[str, Any]] = None
        self._intimacy_cache_path: Optional[Path] = intimacy_cache_path
        if self._intimacy_cache_path is None and memory_store is not None:
            raw_db_path = getattr(memory_store, "db_path", None)
            if isinstance(raw_db_path, (str, Path)) and str(raw_db_path).strip():
                db_parent = Path(raw_db_path).parent
                if db_parent.exists():
                    self._intimacy_cache_path = db_parent / "mas_intimacy_profile_cache.json"
        if self._intimacy_cache_path is not None and self._intimacy_cache_path.exists():
            try:
                loaded = json.loads(self._intimacy_cache_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and loaded:
                    self._cached_mas_intimacy_profile = loaded
            except Exception:
                pass

    @property
    def mood_engine(self) -> Optional[Any]:
        return self.affect_engine

    @mood_engine.setter
    def mood_engine(self, value: Optional[Any]) -> None:
        self.affect_engine = value

    def update_mas_intimacy_cache(self, profile: Any) -> Optional[Dict[str, Any]]:
        if isinstance(profile, dict) and profile:
            self._cached_mas_intimacy_profile = dict(profile)
            if self._intimacy_cache_path is not None:
                try:
                    self._intimacy_cache_path.parent.mkdir(parents=True, exist_ok=True)
                    self._intimacy_cache_path.write_text(
                        json.dumps(self._cached_mas_intimacy_profile, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                except Exception:
                    pass
            return self._cached_mas_intimacy_profile
        return self._cached_mas_intimacy_profile

    async def collect_intimacy_memory_and_slots(self) -> Tuple[List[str], List[str], Dict[str, Any]]:
        prefs: List[str] = []
        taboos: List[str] = []
        profile_slots: Dict[str, Any] = {}
        if self.store is not None and hasattr(self.store, "list_facts"):
            try:
                for fact in await self.store.list_facts(category="intimacy_pref", limit=15):
                    txt = str(getattr(fact, "content", "") or "").strip()
                    if txt and txt not in prefs:
                        prefs.append(txt)
                for fact in await self.store.list_facts(category="intimacy_taboo", limit=15):
                    txt = str(getattr(fact, "content", "") or "").strip()
                    if txt and txt not in taboos:
                        taboos.append(txt)
                for fact in await self.store.list_facts(category="preferences", limit=80):
                    txt = str(getattr(fact, "content", "") or "").strip()
                    if not txt:
                        continue
                    low = txt.lower()
                    if not any(cue in low for cue in INTIMATE_PREF_CUES):
                        continue
                    if any(tc in low for tc in TABOO_PREF_CUES):
                        if txt not in taboos:
                            taboos.append(txt)
                    elif txt not in prefs:
                        prefs.append(txt)
            except Exception:
                pass
        if self.profile_store is not None and hasattr(self.profile_store, "get_all_slots"):
            try:
                all_slots = await self.profile_store.get_all_slots()
                if isinstance(all_slots, dict):
                    for skey in (
                        "romance_style",
                        "tone_balance",
                        "taboo_topics",
                        "intimacy_role_dynamic",
                        "intimacy_likes",
                        "intimacy_taboos",
                        "intimacy_aftercare",
                    ):
                        if skey in all_slots:
                            profile_slots[skey] = all_slots[skey]
            except Exception:
                pass
        return prefs, taboos, profile_slots

    async def enrich_gift_context(self, ctx_dict: Dict[str, Any]) -> None:
        gift_event = ctx_dict.get("gift_event")
        if not isinstance(gift_event, dict) or not gift_event.get("gifts") or self.gift_store is None:
            return
        from backend.memory.gifts import normalize_gift_key

        stats_map: Dict[str, Dict[str, Any]] = {}
        for g in gift_event.get("gifts") or []:
            if not isinstance(g, dict):
                continue
            raw_id = str(g.get("id") or g.get("gift_name") or "").strip()
            sprite_id = str(g.get("sprite_id") or "").strip()
            kind = str(g.get("kind") or "").lower()
            lookup_key = sprite_id if (sprite_id and kind in ("clothes", "hair", "acs", "wardrobe")) else raw_id
            gkey = normalize_gift_key(lookup_key, g.get("label"))
            st = await self.gift_store.get_item_stats(
                gkey, category_group=str(g.get("category_group") or "")
            )
            stats_map[raw_id.lower()] = st
            if sprite_id:
                stats_map[sprite_id.lower()] = st
            stats_map[gkey] = st
            if st.get("refused_today", 0) >= 1 and str(g.get("status") or "").startswith("declined"):
                g["pushy_repeat_after_refusal"] = True
        ctx_dict["_gift_stats_map"] = stats_map

    def build_wardrobe_and_gift_context(
        self,
        context: Optional[Dict[str, Any]],
        user_message: str = "",
        time_of_day: str = "",
        memory_prefs: Optional[List[str]] = None,
        memory_taboos: Optional[List[str]] = None,
        profile_slots: Optional[Dict[str, Any]] = None,
        allow_18_plus: bool = False,
    ) -> str:
        """Assemble World-Info blocks for MAS wardrobe, gifts, intimacy profile, and live flirt pulse."""
        ctx = context if isinstance(context, dict) else {}
        parts: List[str] = []
        mood_hint = ""
        ms: Dict[str, Any] = {}
        if self.mood_engine is not None and hasattr(self.mood_engine, "snapshot"):
            try:
                ms = self.mood_engine.snapshot() or {}
                if ms.get("arousal", 0.0) >= 0.45 or ms.get("effective_libido", 0.0) >= 0.65:
                    mood_hint = "intimate flirt romantic"
            except Exception:
                ms = {}

        wardrobe = ctx.get("wardrobe")
        if isinstance(wardrobe, dict) and wardrobe:
            w_block = self.lorebook.format_wardrobe_context(
                wardrobe=wardrobe,
                user_message=user_message,
                weather=str(ctx.get("weather") or ""),
                time_of_day=time_of_day,
                mood=mood_hint,
                cooldown_ready=bool(ctx.get("wardrobe_cooldown_ready", True)),
                trigger=ctx.get("wardrobe_trigger"),
            )
            if w_block:
                parts.append(w_block)

        raw_intimacy = ctx.get("intimacy_profile")
        effective_intimacy = (
            raw_intimacy
            if isinstance(raw_intimacy, dict) and raw_intimacy
            else self._cached_mas_intimacy_profile
        )
        if allow_18_plus:
            intimacy_block = self.lorebook.format_intimacy_context(
                intimacy_profile=effective_intimacy,
                memory_prefs=memory_prefs,
                memory_taboos=memory_taboos,
                profile_slots=profile_slots,
            )
            if intimacy_block:
                parts.append(intimacy_block)

        msg_low = str(user_message or "").lower()
        flirt_cues = (
            "красив", "мила", "секс", "горяч", "очароват", "наряд", "плать", "гольф", "чулк",
            "бель", "поцел", "обним", "прижм", "губ", "шеп", "хочу тебя", "нравиш", "взгляд",
            "соблаз", "дразн", "ближе", "ласк", "флирт", "нежн",
        ) + tuple(_DEFAULT_FLIRT_NSFW_CUES)
        has_flirt_cue = any(c in msg_low for c in flirt_cues)
        arousal_val = float(ms.get("arousal", 0.0) or 0.0)
        libido_val = float(ms.get("effective_libido", 0.0) or 0.0)
        afterglow = bool(ms.get("in_afterglow", ms.get("afterglow", False)))

        if has_flirt_cue or arousal_val >= 0.4 or libido_val >= 0.6 or afterglow:
            flirt_notes: List[str] = []
            if isinstance(wardrobe, dict) and wardrobe.get("clothes"):
                acs_part = f" и аксессуары `{wardrobe.get('acs')}`" if wardrobe.get("acs") else ""
                flirt_notes.append(f"сейчас на тебе: `{wardrobe.get('clothes')}`{acs_part}")
            if any(k in msg_low for k in ("поцел", "kiss", "обним", "hug", "прижм")):
                flirt_notes.append("игрок тянется к близости - используй `[action:kiss]` или `[action:hug]` / `[action:holdme]`, если момент подходит")
            if allow_18_plus:
                if afterglow:
                    flirt_notes.append("теплое расслабленное состояние `afterglow` - будь ласковой и близкой")
                elif arousal_val >= 0.72 or (libido_val >= 0.95 and arousal_val >= 0.30):
                    flirt_notes.append(
                        f"пиковое возбуждение (arousal={arousal_val:.2f}, libido={libido_val:.2f}) - бери смелую инициативу, "
                        "уважай табу и двигай сцену вперед без повторов; `sexting_done` ставь только при кульминации"
                    )
                elif arousal_val >= 0.45 or has_flirt_cue:
                    flirt_notes.append(
                        f"режим 18+ активен (arousal={arousal_val:.2f}, libido={libido_val:.2f}) - поддерживай эскалацию без повторов и с уважением к табу"
                    )
                elif libido_val >= 0.85:
                    flirt_notes.append(
                        f"накопилось сильное желание (libido={libido_val:.2f}) - сделай смелый чувственный намек, разогревая атмосферу"
                    )
                elif libido_val >= 0.65:
                    flirt_notes.append(
                        f"легкое влечение (libido={libido_val:.2f}) - можно мягко поддразнить и дать романтичный намек"
                    )
                if not is_sexting_turn(user_message, arousal=arousal_val, allow_18_plus=allow_18_plus):
                    flirt_notes.append("вне активного секстинга флиртуй словами и спрайтом без RP-ремарок `*...*` или `{i}...{/i}`")
            else:
                flirt_notes.append("режим 18+ выключен: держи яркий романтичный SFW-флирт без откровенной эротики")
            if flirt_notes:
                parts.append("=== ЖИВОЙ ИМПУЛЬС ФЛИРТА В МОМЕНТЕ ===\n- " + "\n- ".join(flirt_notes))

        gift_event = ctx.get("gift_event")
        if isinstance(gift_event, dict) and gift_event.get("gifts"):
            g_block = self.lorebook.format_gift_context(gift_event, gift_stats_map=ctx.get("_gift_stats_map"))
            if g_block:
                parts.append(g_block)

        return "\n\n".join(parts)

    def filter_wardrobe_actions(
        self,
        actions: List[str],
        context: Optional[Dict[str, Any]],
        user_message: str = "",
    ) -> List[str]:
        """Validate wardrobe actions against unlocked IDs, cooldown, explicit request, gift bypass, and promisering lock."""
        ctx = context or {}
        wardrobe = ctx.get("wardrobe") if isinstance(ctx.get("wardrobe"), dict) else None
        gift_event = ctx.get("gift_event") if isinstance(ctx.get("gift_event"), dict) else None

        msg_low = (user_message or "").lower()
        explicit_request = any(kw in msg_low for kw in _EXPLICIT_WARDROBE_KEYWORDS)
        has_gift = bool(gift_event and gift_event.get("gifts"))
        has_trigger = ctx.get("wardrobe_trigger") in ("daily_or_time_shift", "startup_entry")
        cooldown_ready = bool(ctx.get("wardrobe_cooldown_ready", True))
        autonomous_enabled = bool(ctx.get("autonomous_wardrobe", True))
        allow_autonomous = (autonomous_enabled and (cooldown_ready or has_trigger)) or explicit_request or has_gift

        extra_unlocked: Dict[str, set] = {"clothes": set(), "hair": set(), "acs": set()}
        if has_gift:
            for g in gift_event.get("gifts") or []:
                if isinstance(g, dict):
                    gk = str(g.get("kind") or "").lower()
                    sid = str(g.get("sprite_id") or "").strip().lower()
                    if gk in extra_unlocked and sid:
                        extra_unlocked[gk].add(sid)

        filtered = self.lorebook.validate_wardrobe_actions(
            actions=actions,
            wardrobe=wardrobe,
            allow_autonomous=allow_autonomous,
            extra_unlocked=extra_unlocked,
        )
        if actions and len(filtered) < len(actions):
            logger.info(
                "Wardrobe actions filtered: raw=%s -> kept=%s (allow_autonomous=%s, explicit=%s, has_gift=%s)",
                actions, filtered, allow_autonomous, explicit_request, has_gift,
            )
        return filtered

    def maybe_stop_room_music_for_actions(
        self,
        actions: List[str],
        tool_events: Optional[List[Dict[str, Any]]] = None,
        *,
        channel: str = "mas",
        hyg: Optional[Any] = None,
    ) -> bool:
        """Mirror MAS music side-effect safely while respecting KNOWN_LANDMINES #11 (music:stop NEVER stops room_music)."""
        if any(
            isinstance(ev, dict) and ev.get("name") == "room_music_play" and ev.get("status") == "ok"
            for ev in (tool_events or [])
        ):
            return False

        # Never let music:stop kill independent room_music (KNOWN_LANDMINES #11)
        effective_actions = [a for a in (actions or []) if str(a).strip().lower() != "music:stop"]
        if not effective_actions:
            return False

        if hyg is not None and getattr(hyg, "tainted", False):
            approved = bool(getattr(hyg, "hitl_approved", False))
            inj = bool(getattr(hyg, "injection_detected", False))
            if self.tainted_policy == "strict":
                return False
            if self.tainted_policy == "balanced":
                ch = str(channel or "mas").strip().lower()
                if ch == "spaceroom":
                    ch = "mas"
                t_sources = set(getattr(hyg, "tainted_sources", None) or ())
                passive_only = bool(t_sources) and t_sources.issubset(PASSIVE_AMBIENT_TAINT_SOURCES) and not inj
                if not (passive_only and "mas_action" in PASSIVE_CONTEXT_SAFE_TOOLS and ch in ("mas", "telegram", "dashboard", "proactive")):
                    if ch in ("proactive", "idle", "recipe") or not approved:
                        return False
            elif inj and not approved:
                return False

        stopped = stop_room_music_for_actions(effective_actions)
        arbiter_handled = False
        if self.speech_arbiter is not None and hasattr(self.speech_arbiter, "handle_mas_music_action"):
            for act in effective_actions:
                low_act = str(act).strip().lower()
                if low_act.startswith("music:") and low_act not in ("music:stop", "music:silence", "music:", "music:none"):
                    self.speech_arbiter.handle_mas_music_action(str(act))
                    arbiter_handled = True
            if stopped:
                self.speech_arbiter.handle_mas_music_action("room_music:stop")
        return bool(stopped or arbiter_handled)

    async def record_gift_memories(
        self,
        context: Optional[Dict[str, Any]],
        player_name: str,
        time_of_day: str = "",
    ) -> None:
        """Persist gifted items into GiftHistoryStore + fallback Fact and update MoodEngine."""
        if not isinstance(context, dict):
            return
        gift_event = context.get("gift_event")
        if not isinstance(gift_event, dict):
            return
        gifts = gift_event.get("gifts") or []
        if not isinstance(gifts, list) or not gifts:
            return

        if self.gift_store is not None:
            try:
                if isinstance(gift_event.get("consumables_stock"), dict):
                    self.gift_store.update_consumables_stock(gift_event.get("consumables_stock"))
                rec = await self.gift_store.record_gift_batch(
                    gifts,
                    occasion=str(gift_event.get("occasion") or ""),
                    time_of_day=time_of_day,
                    memory_store=self.store,
                    player_name=player_name,
                    diary_dir=getattr(self.store, "diary_dir", None),
                )
                if self.affect_engine is not None:
                    for item in rec.get("items") or []:
                        if isinstance(self.affect_engine, AffectEngine):
                            if item.get("status") == "declined_bad" or item.get("kind") == "bad":
                                ev = ExternalAffectEvent(
                                    kind="user_message",
                                    intensity=0.8,
                                    pad_delta=(-0.35, 0.15, 0.0),
                                    occ_hint="disappointed",
                                )
                            else:
                                ev = ExternalAffectEvent(
                                    kind="gift",
                                    intensity=0.9 if (item.get("is_new_item") or item.get("kind") == "sacred") else 0.7,
                                    metadata={"gift_name": str(item.get("display_name") or item.get("id") or "")},
                                )
                            await self.affect_engine.apply_external_event_async(ev)
                        elif hasattr(self.affect_engine, "update_from_interaction"):
                            if item.get("status") == "declined_bad" or item.get("kind") == "bad":
                                self.affect_engine.update_from_interaction("обидный плохой подарок")
                            elif item.get("is_new_item") or item.get("kind") == "sacred":
                                self.affect_engine.update_from_interaction("потрясающий новый подарок люблю тебя")
                            elif item.get("status") == "accepted":
                                self.affect_engine.update_from_interaction("теплый милый подарок спасибо")
                return
            except Exception as exc:
                logger.warning("GiftHistoryStore record_gift_batch failed, using fallback: %s", exc)

        if self.store is None:
            return
        for g in gifts:
            if not isinstance(g, dict):
                continue
            gname = str(g.get("display_name") or g.get("gift_name") or g.get("id") or "").strip()
            if not gname:
                continue
            try:
                await self.store.remember_fact(
                    Fact(content=f"{player_name} подарил Монике: {gname}", category="gift", importance=0.8)
                )
            except Exception as exc:
                logger.warning("Failed to persist gift fact '%s': %s", gname, exc)

    async def maybe_record_auto_agenda(self, user_message: str) -> None:
        if self.reminders_store is None or not user_message:
            return
        low = user_message.lower()
        time_markers = ("завтра", "послезавтра", "в пятниц", "в понедельник", "на следующей неделе", "через пару дней")
        event_markers = ("экзамен", "защит", "собеседован", "поездк", "дедлайн", "встреч", "врач", "соревнован", "выступлен")
        if not (any(tm in low for tm in time_markers) and any(em in low for em in event_markers)):
            return
        try:
            due_at = (_dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(hours=24)).isoformat()
            title = f"[Agenda] Спросить, как прошло: {user_message.strip()[:120]}"
            if hasattr(self.reminders_store, "list_reminders"):
                existing = await self.reminders_store.list_reminders(status="pending", limit=25)
                norm_title = title.lower().strip()
                if any(str(r.get("text") or "").lower().strip() == norm_title for r in existing):
                    return
            if hasattr(self.reminders_store, "add_auto_agenda"):
                await self.reminders_store.add_auto_agenda(title, due_at=due_at)
            elif hasattr(self.reminders_store, "add"):
                await self.reminders_store.add(text=title, due_at=due_at, source="auto_agenda")
        except Exception as exc:
            logger.debug("Auto-agenda capture skipped: %s", exc)

    async def build_system_context(
        self,
        *,
        consume_welcome_back: bool = False,
        peek_welcome_back: bool = False,
        trace: Optional[Any] = None,
        notice_ids_out: Optional[List[str]] = None,
        include_notices: bool = True,
        allow_18_plus: bool = False,
        flag_query: str = "",
    ) -> str:
        """Assemble fenced dynamic system context blocks."""
        blocks: List[str] = []
        try:
            from backend.tools.weather_and_date import get_date_context

            dc = get_date_context()
            time_block = (
                "=== ТЕКУЩЕЕ ЛОКАЛЬНОЕ ВРЕМЯ ===\n"
                f"Сейчас {dc['date']} ({dc['weekday']}), {dc['time']} ({dc['time_of_day']}). Ориентируйся строго на это локальное время."
            )
            blocks.append(time_block)
            if trace is not None:
                trace.add_context_block("local_time", time_block)
        except Exception:
            pass

        if self.perception is not None and hasattr(self.perception, "build_fenced_prompt_parts"):
            try:
                pc_perc_text, extra_perc_blocks = self.perception.build_fenced_prompt_parts()
                if pc_perc_text:
                    fenced = fence_external_data(pc_perc_text, tier=TrustTier.TIER_B_SEMI_TRUSTED, source="perception", max_chars=1200)
                    blocks.append(fenced.text)
                    if trace is not None:
                        trace.add_context_block("perception", pc_perc_text, tainted=fenced.tainted)
                for src_name, extra_txt, extra_tainted in extra_perc_blocks:
                    if extra_txt:
                        blocks.append(extra_txt)
                        if trace is not None:
                            trace.add_context_block(src_name, extra_txt, tainted=extra_tainted)
            except Exception:
                logger.warning("Perception prompt parts unavailable")
        elif self.perception is not None and hasattr(self.perception, "prompt_block"):
            try:
                perc_txt = self.perception.prompt_block()
                if perc_txt:
                    fenced = fence_external_data(perc_txt, tier=TrustTier.TIER_B_SEMI_TRUSTED, source="perception", max_chars=2400)
                    blocks.append(fenced.text)
                    if trace is not None:
                        trace.add_context_block("perception", perc_txt, tainted=fenced.tainted)
            except Exception:
                pass

        session_block = ""
        if self.session_manager is not None and hasattr(self.session_manager, "prompt_block"):
            try:
                session_block = self.session_manager.prompt_block() or ""
                if session_block:
                    fenced_s = fence_external_data(session_block, tier=TrustTier.TIER_B_SEMI_TRUSTED, source="activity_session", max_chars=900)
                    blocks.append(fenced_s.text)
                    if trace is not None:
                        trace.add_context_block("activity_session", session_block, tainted=fenced_s.tainted)
            except Exception:
                pass

        guest, shield = resolve_privacy_flags(self.privacy_state)
        suppress_capture = bool(
            self.privacy_state is not None
            and hasattr(self.privacy_state, "should_suppress_screen_capture")
            and self.privacy_state.should_suppress_screen_capture()
        )
        if guest or shield:
            priv_block = (
                "=== РЕЖИМ ПРИВАТНОСТИ ===\n"
                "Сейчас рядом могут быть посторонние или включен щит приватности: "
                "общайся естественно, но избегай 18+/интимных тем и не озвучивай личные секреты."
            )
            blocks.append(priv_block)
            if trace is not None:
                trace.add_context_block("privacy_state", priv_block)

        if not suppress_capture and self.vision_analyzer is not None and "Наблюдения с экрана" not in session_block:
            try:
                vis_txt = self.vision_analyzer.prompt_block()
                if vis_txt:
                    fenced_v = fence_external_data(vis_txt, tier=TrustTier.TIER_B_SEMI_TRUSTED, source="vision", max_chars=2400)
                    blocks.append(fenced_v.text)
                    if trace is not None:
                        trace.add_context_block("vision", vis_txt, tainted=fenced_v.tainted)
            except Exception:
                pass

        dossier_rendered = False
        fl_state: Optional[Dict[str, Any]] = None
        if self.profile_store is not None and hasattr(self.profile_store, "get_flag_lorebook_state"):
            try:
                raw_fl = await self.profile_store.get_flag_lorebook_state()
                if isinstance(raw_fl, dict):
                    fl_state = raw_fl
            except Exception:
                fl_state = None

        if self.dossier_store is not None and hasattr(self.dossier_store, "render_prompt_context"):
            try:
                doss_block = await self.dossier_store.render_prompt_context(
                    mas_flags=fl_state.get("pm_flags") if isinstance(fl_state, dict) else None,
                    allow_18_plus=allow_18_plus,
                )
                if doss_block and str(doss_block).strip():
                    blocks.append(str(doss_block).strip())
                    dossier_rendered = True
                    if trace is not None:
                        trace.add_context_block("player_dossier", str(doss_block).strip())
            except Exception:
                logger.debug("DossierStore prompt context skipped", exc_info=True)

        if self.profile_store is not None:
            try:
                if not dossier_rendered:
                    prof_block = await self.profile_store.format_prompt_block()
                    if prof_block:
                        full_prof = f"=== ПРОФИЛЬ И ГРАНИЦЫ ===\n{prof_block}"
                        blocks.append(full_prof)
                        if trace is not None:
                            trace.add_context_block("player_profile", full_prof)
                if flag_query and isinstance(fl_state, dict):
                    fl_block = self.flag_lorebook.format_context_block(
                        flag_query,
                        pm_flags=fl_state.get("pm_flags"),
                        seen_labels=fl_state.get("seen_labels"),
                        max_entries=4,
                        max_tokens=250,
                    )
                    if fl_block:
                        blocks.append(fl_block)
                        if trace is not None:
                            trace.add_context_block("mas_flag_lorebook", fl_block)
            except Exception:
                pass

        if self.mood_engine is not None and hasattr(self.mood_engine, "prompt_block"):
            try:
                try:
                    mood_block = self.mood_engine.prompt_block(allow_18_plus=allow_18_plus)
                except TypeError:
                    mood_block = self.mood_engine.prompt_block()
                if mood_block:
                    blocks.append(mood_block)
                    if trace is not None:
                        trace.add_context_block("mood", mood_block)
            except Exception:
                pass

        if self.reminders_store is not None and hasattr(self.reminders_store, "format_due_prompt_block"):
            try:
                rem_block = await self.reminders_store.format_due_prompt_block()
                if rem_block:
                    blocks.append(rem_block)
                    if trace is not None:
                        trace.add_context_block("reminders", rem_block)
            except Exception:
                pass

        if self.smarthome_service is not None and hasattr(self.smarthome_service, "prompt_block"):
            try:
                sh_block = self.smarthome_service.prompt_block()
                if sh_block:
                    fenced_sh = fence_external_data(sh_block, tier=TrustTier.TIER_B_SEMI_TRUSTED, source="smarthome", max_chars=2400)
                    blocks.append(fenced_sh.text)
                    if trace is not None:
                        trace.add_context_block("smarthome", sh_block, tainted=fenced_sh.tainted)
            except Exception:
                pass

        if include_notices and self.notice_queue is not None:
            try:
                notices = await self.notice_queue.peek_pending(limit=3)
                if notices:
                    notices_block = self.notice_queue.format_prompt_block(notices)
                    if notices_block:
                        is_tainted = any(
                            bool(n.get("tainted") if isinstance(n, dict) else getattr(n, "tainted", False))
                            for n in notices
                        )
                        if is_tainted:
                            hyg = get_turn_hygiene_context()
                            fenced_n = fence_external_data(
                                notices_block,
                                tier=TrustTier.TIER_C_UNTRUSTED,
                                source="pending_notices",
                                nonce=hyg.nonce if hyg is not None else None,
                                max_chars=3000,
                            )
                            blocks.append(fenced_n.text)
                            if hyg is not None:
                                hyg.mark_tainted("pending_notices", injection=bool(fenced_n.injection_hits))
                        else:
                            blocks.append(notices_block)
                        if notice_ids_out is not None:
                            notice_ids_out.extend(
                                str(n.get("notice_id", "")) if isinstance(n, dict) else str(getattr(n, "notice_id", ""))
                                for n in notices
                            )
                        if trace is not None:
                            trace.add_context_block("pending_notices", notices_block, tainted=is_tainted)
            except Exception:
                pass

        if (consume_welcome_back or peek_welcome_back) and self.idle_scheduler is not None:
            try:
                wb = (
                    self.idle_scheduler.consume_welcome_back()
                    if consume_welcome_back
                    else getattr(self.idle_scheduler, "welcome_back_note", None)
                )
                if wb:
                    wb_block = f"=== ТВОЯ НЕДАВНЯЯ МЫСЛЬ ПРИ ВОЗВРАЩЕНИИ ИГРОКА ===\n{wb}"
                    blocks.append(wb_block)
                    if trace is not None:
                        trace.add_context_block("welcome_back", wb_block)
            except Exception:
                pass

        if self.mas_session_store is not None and hasattr(self.mas_session_store, "prompt_block"):
            try:
                sess_block = self.mas_session_store.prompt_block(consume_turn=consume_welcome_back)
                if sess_block:
                    blocks.append(sess_block)
                    if trace is not None:
                        trace.add_context_block("mas_session_lifecycle", sess_block)
            except Exception:
                pass

        if self.mcp_discovery is not None and getattr(self.mcp_discovery, "is_enabled", lambda: False)():
            try:
                catalog_line = self.mcp_discovery.compact_catalog_line(max_tokens=120)
                if catalog_line:
                    blocks.append(catalog_line)
                    if trace is not None:
                        trace.add_context_block("mcp_catalog", catalog_line)
            except Exception:
                pass

        return "\n\n".join(blocks)

    async def prepare_turn(
        self,
        ctx: Any,
        *,
        user_message: str = "",
        extra_context: Optional[Dict[str, Any]] = None,
        consume_welcome_back: bool = True,
        peek_welcome_back: bool = False,
        include_notices: bool = True,
        trace: Optional[Any] = None,
        session_key: str = "default",
    ) -> CorePreparedTurn:
        """Run linear core domain preparation + activate matching DomainPlugin microagents."""
        raw_ctx = dict(extra_context or {})
        guest, shield = resolve_privacy_flags(self.privacy_state)
        allow_18 = is_intimacy_allowed(self.privacy_state) and not (guest or shield)
        tod = resolve_time_of_day()

        if isinstance(raw_ctx.get("intimacy_profile"), dict) and raw_ctx.get("intimacy_profile"):
            self.update_mas_intimacy_cache(raw_ctx["intimacy_profile"])

        prefs: List[str] = []
        taboos: List[str] = []
        slots: Dict[str, Any] = {}
        if allow_18:
            prefs, taboos, slots = await self.collect_intimacy_memory_and_slots()

        await self.enrich_gift_context(raw_ctx)

        # Classify Reality-Bridge signal from user message + attachments/images/gifts/voice
        rb_attachments: List[Dict[str, Any]] = list(raw_ctx.get("attachments") or [])
        if raw_ctx.get("image_data_uris") or raw_ctx.get("file_drop_id"):
            rb_attachments.append({"type": "image"})
        if raw_ctx.get("is_voice_note"):
            rb_attachments.append({"type": "voice_note"})
        rb_meta: Dict[str, Any] = {}
        if isinstance(raw_ctx.get("gift_event"), dict) and (raw_ctx["gift_event"].get("gifts") or []):
            first_gift = raw_ctx["gift_event"]["gifts"][0]
            if isinstance(first_gift, dict):
                rb_meta["gift_name"] = str(first_gift.get("display_name") or first_gift.get("id") or "gift")
        if raw_ctx.get("absence_hours") is not None:
            rb_meta["absence_hours"] = raw_ctx.get("absence_hours")
        rb_signal = classify_reality_bridge(
            {"text": user_message, "kind": str(raw_ctx.get("event_kind") or "message"), "attachments": rb_attachments, "metadata": rb_meta},
            vision_meta=raw_ctx.get("vision_meta") if isinstance(raw_ctx.get("vision_meta"), dict) else None,
        )

        affect_snapshot: Optional[Any] = None
        if self.affect_engine is not None:
            try:
                if isinstance(self.affect_engine, AffectEngine) and rb_signal.active and not raw_ctx.get("_affect_applied"):
                    affect_snapshot = await self.affect_engine.apply_external_event_async(
                        ExternalAffectEvent(
                            kind=str(rb_signal.kind or "photo"),
                            intensity=0.85,
                            metadata={"text": user_message, "vision_meta": raw_ctx.get("vision_meta")},
                        )
                    )
                elif hasattr(self.affect_engine, "snapshot"):
                    affect_snapshot = self.affect_engine.snapshot()
            except Exception:
                logger.debug("AffectEngine snapshot/event failed in prepare_turn", exc_info=True)

        notice_ids: List[str] = []
        sys_ctx = await self.build_system_context(
            consume_welcome_back=consume_welcome_back,
            peek_welcome_back=peek_welcome_back,
            trace=trace,
            notice_ids_out=notice_ids,
            include_notices=include_notices,
            allow_18_plus=allow_18,
            flag_query=user_message,
        )

        wg_ctx = self.build_wardrobe_and_gift_context(
            raw_ctx,
            user_message=user_message,
            time_of_day=tod,
            memory_prefs=prefs,
            memory_taboos=taboos,
            profile_slots=slots,
            allow_18_plus=allow_18,
        )

        plugin_state = {**raw_ctx, "guest_mode": guest, "privacy_shield": shield}
        active_plugins = self.plugin_registry.resolve_active(
            ctx, user_text=user_message, state=plugin_state, session_key=session_key
        )
        plugin_prompts = self.plugin_registry.collect_prompts(ctx, active_plugins, state=plugin_state)

        base_parts = [p for p in (sys_ctx, wg_ctx) if p]
        all_parts = list(base_parts)
        for pname, pblock in plugin_prompts:
            all_parts.append(pblock)
            if trace is not None:
                trace.add_context_block(f"plugin:{pname}", pblock)

        return CorePreparedTurn(
            system_context="\n\n".join(all_parts).strip(),
            base_system_context="\n\n".join(base_parts).strip(),
            wardrobe_and_gift_context=wg_ctx,
            active_plugins=active_plugins,
            plugin_prompts=plugin_prompts,
            intimacy_allowed=allow_18,
            guest_mode=guest,
            privacy_shield=shield,
            notice_ids=notice_ids,
            time_of_day=tod,
            intimacy_prefs=prefs,
            intimacy_taboos=taboos,
            profile_slots=slots,
            affect_snapshot=affect_snapshot,
            reality_bridge=rb_signal if rb_signal.active else None,
        )

    @staticmethod
    def extract_user_text_from_content(raw_content: Any) -> str:
        if isinstance(raw_content, list):
            return "\n".join(
                str(p.get("text") or "")
                for p in raw_content
                if isinstance(p, dict) and str(p.get("type") or "").lower() == "text"
            ).strip()
        return str(raw_content or "")

    @classmethod
    def attach_images_to_messages(
        cls,
        messages: List[Dict[str, Any]],
        image_data_uris: Sequence[str],
    ) -> Tuple[List[Dict[str, Any]], bool]:
        uris = [str(u).strip() for u in (image_data_uris or []) if str(u).strip().startswith("data:image/")]
        if not uris:
            return list(messages), False
        cloned = [dict(m) if isinstance(m, dict) else m for m in (messages or [])]
        for idx in range(len(cloned) - 1, -1, -1):
            m = cloned[idx]
            if isinstance(m, dict) and m.get("role") == "user":
                base_txt = cls.extract_user_text_from_content(m.get("content"))
                parts: List[Dict[str, Any]] = [{"type": "text", "text": base_txt or "Посмотри, пожалуйста, на изображение."}]
                for u in uris[:3]:
                    parts.append({"type": "image_url", "image_url": {"url": u}})
                m["content"] = parts
                return cloned, True
        return cloned, False

    @classmethod
    def append_image_descriptions_to_messages(
        cls,
        messages: List[Dict[str, Any]],
        descriptions: Sequence[str],
    ) -> List[Dict[str, Any]]:
        descs = [str(d).strip() for d in (descriptions or []) if str(d).strip()]
        if not descs:
            return list(messages)
        cloned = [dict(m) if isinstance(m, dict) else m for m in (messages or [])]
        addon = "\n\n" + "\n".join(f"[Описание изображения (VLM): {d}]" for d in descs)
        for idx in range(len(cloned) - 1, -1, -1):
            m = cloned[idx]
            if isinstance(m, dict) and m.get("role") == "user":
                base_txt = cls.extract_user_text_from_content(m.get("content"))
                m["content"] = (base_txt + addon).strip()
                break
        return cloned

    async def describe_images_via_vlm(self, image_data_uris: Sequence[str]) -> List[str]:
        if self.vision_analyzer is None or not hasattr(self.vision_analyzer, "analyze_image_bytes"):
            return []
        from backend.perception.vision import decode_image_data_uri, extract_vision_text

        out: List[str] = []
        for uri in list(image_data_uris or [])[:3]:
            raw = decode_image_data_uri(str(uri))
            if not raw:
                continue
            try:
                sig = inspect.signature(self.vision_analyzer.analyze_image_bytes)
                kwargs: Dict[str, Any] = {"prompt": "Опиши подробно картинку/фото и весь видимый на ней текст для Моники."}
                if "bypass_screenshot_gate" in sig.parameters:
                    kwargs["bypass_screenshot_gate"] = True
                if "purpose" in sig.parameters:
                    kwargs["purpose"] = "user_photo"
                desc = await asyncio.wait_for(
                    self.vision_analyzer.analyze_image_bytes(raw, **kwargs),
                    timeout=30.0,
                )
                desc_txt = extract_vision_text(desc)
                if desc_txt:
                    out.append(desc_txt[:1200])
            except Exception as exc:
                logger.warning("VLM fallback image description failed: %s", exc)
        return out
