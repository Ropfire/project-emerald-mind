"""Lazy Tool Discovery: <=120-token 1-line catalog, topic auto-activation, unified discover_tools, zero-regression when disabled."""
from __future__ import annotations

import re
import threading
from typing import Any, Dict, Iterable, List, Optional, Tuple

from backend.hygiene.budget import estimate_tokens
from backend.mcp.registry import MCPRegistry
from backend.mcp.security import is_guest_mode_blocked

# Canonical built-in domain groups exposed via unified `discover_tools`.
BUILTIN_DOMAIN_GROUPS: Dict[str, Tuple[str, ...]] = {
    "LifeKit": (
        "lifekit_weather_168h",
        "lifekit_calc",
        "lifekit_convert_units",
        "lifekit_currency",
        "lifekit_random_choice",
        "lifekit_time_calc",
        "lifekit_translate",
        "lifekit_quick_notes_read",
        "lifekit_quick_notes_save",
        "lifekit_timer_start",
        "lifekit_timer_list",
        "lifekit_countdown_create",
        "lifekit_countdown_list",
        "lifekit_recipe_save",
        "lifekit_recipe_list",
        "lifekit_food_log",
        "lifekit_shopping_list",
        "lifekit_shopping_add",
        "lifekit_shopping_toggle",
    ),
    "Proactive": (
        "search_feed_history",
        "list_reminders",
        "set_reminder",
        "complete_reminder",
        "get_date_context",
    ),
    "Games": (
        "mas_action",
    ),
    "SmartHome": (
        "ha_list_devices",
        "ha_get_state",
        "ha_control_device",
        "ha_activate_scene",
        "ha_camera_snapshot",
        "capability_search",
        "capability_call",
    ),
}

_TOPIC_KEYWORDS: Tuple[Tuple[Tuple[str, ...], Tuple[str, ...]], ...] = (
    (
        ("рецепт", "приготов", "готов", "ужин", "обед", "завтрак", "ингредиент", "блюдо", "покупки"),
        ("LifeKit", "mealie"),
    ),
    (
        ("фильм", "сериал", "серия", "кино", "посмотреть", "скачать", "торрент", "раздач"),
        ("jellyfin", "jellyseerr", "metube", "qbittorrent", "arr"),
    ),
    (
        ("музык", "песн", "трек", "альбом", "радио", "subwave", "текст песни", "послуш"),
        ("subwave", "navidrome"),
    ),
    (
        ("книг", "чита", "почита", "автор", "роман", "литератур"),
        ("bookorbit",),
    ),
    (
        ("задач", "доск", "карточк", "планк", "закладк", "где лежит", "вещь", "заметк", "obsidian", "обсидиан"),
        ("planka", "obsidian", "memos", "linkding", "homebox"),
    ),
    (
        ("свет", "ламп", "розетк", "кондиционер", "алиса", "яндекс станц", "умный дом"),
        ("SmartHome",),
    ),
    (
        ("шахмат", "игр", "парти", "понг", "виселиц", "steam", "ачивк"),
        ("Games", "steam"),
    ),
    (
        ("новост", "фид", "календар", "напоминан", "обещан"),
        ("Proactive",),
    ),
    (
        ("сервер", "аптайм", "uptime", "adguard", "сеть", "логи", "разбуди", "wol"),
        ("monitoring", "docker_ops", "network", "upsnap"),
    ),
    (
        ("деньг", "бюджет", "трат", "расход", "чек", "документ", "фото", "где я был", "архив"),
        ("zenmoney", "paperless", "immich", "nextcloud", "dawarich"),
    ),
)

_FRIENDLY_SERVICE_LABELS: Dict[str, str] = {
    "subwave": "домашнее радио",
    "navidrome": "музыкальная коллекция",
    "jellyfin": "домашний кинозал",
    "jellyseerr": "каталог фильмов и сериалов",
    "bookorbit": "книжная полка",
    "mealie": "кулинарная книга",
    "planka": "доска дел",
    "obsidian": "заметки Obsidian",
    "memos": "быстрые заметки",
    "linkding": "закладки",
    "homebox": "домашний инвентарь",
    "docker_ops": "контейнеры сервера",
    "network": "сеть и AdGuard",
    "qbittorrent": "загрузки qBittorrent",
    "upsnap": "пробуждение ПК (WoL)",
    "zenmoney": "личные финансы",
    "paperless": "архив документов",
    "immich": "фотоархив",
    "nextcloud": "облако и календарь",
    "dawarich": "история поездок",
}


_DISCOVERY_STOPWORDS = frozenset({
    "что", "как", "для", "или", "можно", "это", "про", "мне", "там", "где",
    "тут", "все", "всё", "ещё", "еще", "без", "при", "под", "над", "мой",
    "моя", "мои", "твой", "твои", "наш", "наши", "the", "and", "for", "with",
})
_DISCOVERY_TOKEN_RE = re.compile(r"[a-zа-яё0-9]+", re.IGNORECASE)


def _match_topic_groups_for_query(q: str) -> set[str]:
    low = (q or "").lower()
    if not low:
        return set()
    hits: set[str] = set()
    for kw_tuple, targets in _TOPIC_KEYWORDS:
        if any(kw in low for kw in kw_tuple):
            for t in targets:
                hits.add(t.lower())
    return hits


def matches_discovery_query(
    q: str,
    haystack: str,
    *,
    group_id: str = "",
    topic_groups: Optional[set[str]] = None,
) -> bool:
    """Match a natural-language (RU/EN) discovery query against tool metadata."""
    clean_q = (q or "").strip().lower()
    if not clean_q or clean_q == "mcp":
        return True
    hay = (haystack or "").lower()
    if clean_q in hay:
        return True
    if group_id and topic_groups and group_id.lower() in topic_groups:
        return True
    tokens = [
        tok for tok in _DISCOVERY_TOKEN_RE.findall(clean_q)
        if len(tok) >= 3 and tok not in _DISCOVERY_STOPWORDS
    ]
    if not tokens:
        return False
    return any(tok in hay for tok in tokens)


class LazyToolDiscovery:
    """Token-frugal lazy loader uniting built-in domain groups and MCP servers."""

    def __init__(
        self,
        *,
        mcp_registry: Optional[MCPRegistry] = None,
        tool_registry: Optional[Any] = None,
        pinned_groups: Optional[Iterable[str]] = None,
        disabled_groups: Optional[Iterable[str]] = None,
    ) -> None:
        self.mcp_registry = mcp_registry
        self.tool_registry = tool_registry
        self._lock = threading.RLock()
        self._pinned: set[str] = {str(g).strip() for g in (pinned_groups or []) if str(g).strip()}
        self._disabled: set[str] = {str(g).strip().lower() for g in (disabled_groups or []) if str(g).strip()}

    def is_enabled(self) -> bool:
        return bool(self.mcp_registry is not None and self.mcp_registry.is_enabled())

    def pin_group(self, group: str, pinned: bool) -> None:
        clean = (group or "").strip()
        if not clean:
            return
        with self._lock:
            if pinned:
                self._pinned.add(clean)
            else:
                self._pinned.discard(clean)

    def disable_group(self, group: str, disabled: bool) -> None:
        clean = (group or "").strip().lower()
        if not clean:
            return
        with self._lock:
            if disabled:
                self._disabled.add(clean)
            else:
                self._disabled.discard(clean)

    def groups_status(self) -> Dict[str, Any]:
        with self._lock:
            pinned = sorted(self._pinned)
            disabled = sorted(self._disabled)
        return {
            "enabled": self.is_enabled(),
            "builtin_groups": list(BUILTIN_DOMAIN_GROUPS.keys()),
            "pinned": pinned,
            "disabled": disabled,
        }

    def _visible_server_ids(self) -> List[str]:
        if not self.is_enabled() or self.mcp_registry is None:
            return []
        out: List[str] = []
        with self._lock:
            disabled = set(self._disabled)
        for srv in self.mcp_registry.describe_servers():
            sid = str(srv.get("server_id") or "")
            if not sid or not srv.get("enabled"):
                continue
            if srv.get("guest_blocked"):
                continue
            if sid.lower() in disabled:
                continue
            out.append(sid)
        return out

    def compact_catalog_line(self, *, max_tokens: int = 120) -> str:
        """
        Return a compact 1-line catalog (<= 120 tokens) without tech jargon.
        Strictly returns "" when MCP is disabled so base prompt stays byte-identical (0-token regression).
        """
        if not self.is_enabled():
            return ""
        with self._lock:
            disabled = set(self._disabled)
        groups = [g for g in BUILTIN_DOMAIN_GROUPS if g.lower() not in disabled]
        groups.extend(self._visible_server_ids())

        prefix = "Доступные сферы (загрузи нужную через discover_tools; в речи говори как живой человек, без техножаргона): "
        if not groups:
            return ""

        included: List[str] = []
        for idx, g in enumerate(groups):
            candidate = prefix + ", ".join(included + [g])
            if estimate_tokens(candidate) <= max_tokens:
                included.append(g)
            else:
                rem = len(groups) - idx
                suffix = f", +{rem}"
                if estimate_tokens(prefix + ", ".join(included) + suffix) <= max_tokens:
                    return prefix + ", ".join(included) + suffix
                break
        return prefix + ", ".join(included)

    def match_topics(self, user_message: str) -> List[str]:
        text = (user_message or "").strip().lower()
        if not text:
            return []
        matched: List[str] = []
        with self._lock:
            disabled = set(self._disabled)
        for keywords, targets in _TOPIC_KEYWORDS:
            if any(kw in text for kw in keywords):
                for tgt in targets:
                    if tgt.lower() in disabled:
                        continue
                    if tgt not in matched:
                        matched.append(tgt)
        return matched

    def _collect_builtin_specs(self, group_name: str) -> List[Dict[str, Any]]:
        if self.tool_registry is None:
            return []
        low = group_name.lower()
        canonical_map = {k.lower(): k for k in BUILTIN_DOMAIN_GROUPS}
        canon = canonical_map.get(low)
        target_names: set[str] = set()
        if canon:
            target_names.update(BUILTIN_DOMAIN_GROUPS[canon])
        try:
            from backend.agent.tools.policies import TOOL_GROUPS

            if low in TOOL_GROUPS:
                target_names.update(TOOL_GROUPS[low])
        except Exception:
            pass
        if not target_names:
            return []
        try:
            return list(self.tool_registry.specs(allowed_names=target_names))
        except Exception:
            return []

    def auto_activate_specs(
        self,
        user_message: str,
        *,
        max_tools: int = 24,
    ) -> List[Dict[str, Any]]:
        """Auto-activate specs from pinned groups + topic keyword matches (0 specs when disabled)."""
        if not self.is_enabled():
            return []
        with self._lock:
            targets = list(self._pinned)
            disabled = set(self._disabled)
        for t in self.match_topics(user_message):
            if t not in targets:
                targets.append(t)

        seen: set[str] = set()
        out: List[Dict[str, Any]] = []
        for tgt in targets:
            if tgt.lower() in disabled:
                continue
            for spec in self._collect_builtin_specs(tgt):
                fn = (spec.get("function") or {}).get("name")
                if fn and fn not in seen:
                    seen.add(fn)
                    out.append(spec)
            if self.mcp_registry is not None and not is_guest_mode_blocked(tgt, self.mcp_registry.privacy_state):
                for spec in self.mcp_registry.get_openai_specs(server_ids=[tgt]):
                    fn = (spec.get("function") or {}).get("name")
                    if fn and fn not in seen:
                        seen.add(fn)
                        out.append(spec)
            if len(out) >= max_tools:
                break
        return out[:max_tools]

    def discover(
        self,
        query: str = "",
        group: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Unified discovery across built-in groups (`LifeKit`/`Proactive`/`Games`/`SmartHome`) and MCP servers."""
        q = (query or "").strip().lower()
        grp = (group or "").strip().lower() or None
        topic_groups = _match_topic_groups_for_query(q)

        with self._lock:
            disabled = set(self._disabled)

        tools_out: List[Dict[str, Any]] = []
        specs_out: List[Dict[str, Any]] = []
        seen_names: set[str] = set()
        group_fallback_tools: List[Dict[str, Any]] = []
        group_fallback_specs: List[Dict[str, Any]] = []
        group_fallback_seen: set[str] = set()

        # 1. Built-in domain groups & ToolRouter
        all_builtin_groups: Dict[str, Tuple[str, ...]] = dict(BUILTIN_DOMAIN_GROUPS)
        try:
            from backend.agent.tools.policies import TOOL_GROUPS

            for gk, gv in TOOL_GROUPS.items():
                if gk.lower() not in {k.lower() for k in all_builtin_groups}:
                    all_builtin_groups[gk] = gv
        except Exception:
            pass

        if self.tool_registry is not None:
            pool: List[Dict[str, Any]] = []
            try:
                pool.extend(self.tool_registry.specs())
            except Exception:
                pass
            for helper in ("_lifekit_specs", "_proactive_specs"):
                if hasattr(self.tool_registry, helper):
                    try:
                        pool.extend(getattr(self.tool_registry, helper)())
                    except Exception:
                        pass
            spec_by_name = {
                str((s.get("function") or {}).get("name") or ""): s
                for s in pool
                if isinstance(s, dict) and (s.get("function") or {}).get("name")
            }

            for gname, members in all_builtin_groups.items():
                if gname.lower() in disabled:
                    continue
                if grp and grp != gname.lower():
                    continue
                for m in members:
                    spec = spec_by_name.get(m)
                    if spec is None:
                        continue
                    desc = str((spec.get("function") or {}).get("description") or "")
                    allowed = True
                    if hasattr(self.tool_registry, "guard"):
                        try:
                            allowed = bool(self.tool_registry.guard.is_allowed(m))
                        except Exception:
                            allowed = True
                    entry = {
                        "name": m,
                        "group": gname,
                        "source": "builtin",
                        "description": desc,
                        "allowed": allowed,
                    }
                    if grp and grp != "mcp" and m not in group_fallback_seen:
                        group_fallback_seen.add(m)
                        group_fallback_tools.append(entry)
                        group_fallback_specs.append(spec)
                    hay = f"{gname} {m} {desc}"
                    if not matches_discovery_query(q, hay, group_id=gname, topic_groups=topic_groups):
                        continue
                    if m not in seen_names:
                        seen_names.add(m)
                        tools_out.append(entry)
                        specs_out.append(spec)

        # 2. Inbound MCP servers (only when enabled, respecting Guest Mode & permissions)
        if self.is_enabled() and self.mcp_registry is not None:
            for meta in self.mcp_registry.list_tools_metadata():
                sid = meta["server_id"]
                if sid.lower() in disabled:
                    continue
                if meta["guest_blocked"] or meta["permission"] in ("deny", "hard_deny"):
                    continue
                if grp and grp != sid.lower() and grp != "mcp":
                    continue
                tname = meta["tool_name"]
                full_name = meta["openai_name"]
                desc = meta["description"]
                friendly = _FRIENDLY_SERVICE_LABELS.get(sid.lower(), sid)
                entry_mcp = {
                    "name": full_name,
                    "server_id": sid,
                    "tool_name": tname,
                    "group": sid,
                    "source": "mcp",
                    "description": desc,
                    "permission": meta["permission"],
                    "allowed": True,
                }
                if grp and grp != "mcp" and full_name not in group_fallback_seen:
                    group_fallback_seen.add(full_name)
                    group_fallback_tools.append(entry_mcp)
                    group_fallback_specs.extend(self.mcp_registry.get_openai_specs(tool_names=[full_name]))
                hay = f"{sid} {tname} {full_name} {desc} {friendly}"
                if not matches_discovery_query(q, hay, group_id=sid, topic_groups=topic_groups):
                    continue
                if full_name not in seen_names:
                    seen_names.add(full_name)
                    tools_out.append(entry_mcp)
                    specs_out.extend(self.mcp_registry.get_openai_specs(tool_names=[full_name]))

        # When caller explicitly names a group (e.g. group='jellyseerr') with a free-form Russian query
        # that doesn't match English tool descriptions, return that group's tools instead of count=0.
        if not tools_out and grp and grp != "mcp" and group_fallback_tools:
            tools_out = group_fallback_tools
            specs_out = group_fallback_specs

        all_groups = list(BUILTIN_DOMAIN_GROUPS.keys()) + self._visible_server_ids()
        return {
            "count": len(tools_out),
            "groups": all_groups,
            "tools": tools_out[:30],
            "specs": specs_out[:30],
            "no_jargon_reminder": (
                "Отвечай естественно и по-человечески; никогда не произноси технические слова вроде MCP, JSON-RPC или эндпоинт."
            ),
        }
