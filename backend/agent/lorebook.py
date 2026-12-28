"""Wardrobe & Gift Lorebook (SillyTavern-style World Info) and wardrobe action validation."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger("monika.lorebook")

DEFAULT_LOREBOOK_PATH = Path(__file__).resolve().parent / "wardrobe_lorebook.json"
DEFAULT_PROTECTED_ACS_KEYWORDS = ("promisering", "promise_ring", "ring")


class WardrobeLorebook:
    """
    Каталог предметов гардероба и подарков MAS по принципу World Info / Lorebook:
    - Хранит краткие описания, стиль/вайб, теги погоды/времени суток и ключевые слова.
    - Динамически инжектирует в промпт только релевантные разблокированные вещи и текущий образ,
      не раздувая контекст.
    - Поддерживает автоматический фолбэк для сторонних spritepack-предметов по их display_name.
    """

    def __init__(self, lorebook_path: Optional[Path] = None) -> None:
        self.path = Path(lorebook_path) if lorebook_path else DEFAULT_LOREBOOK_PATH
        self._entries_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._entries_by_id: Dict[str, Dict[str, Any]] = {}
        self.protected_acs_keywords: Tuple[str, ...] = DEFAULT_PROTECTED_ACS_KEYWORDS
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            logger.warning("Wardrobe lorebook file not found: %s", self.path)
            return
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            protected = data.get("protected_acs_keywords")
            if isinstance(protected, list) and protected:
                self.protected_acs_keywords = tuple(str(x).strip().lower() for x in protected if str(x).strip())
            for entry in data.get("entries", []):
                if not isinstance(entry, dict):
                    continue
                item_id = str(entry.get("id") or "").strip().lower()
                kind = str(entry.get("kind") or "").strip().lower()
                if not item_id:
                    continue
                self._entries_by_key[(kind, item_id)] = entry
                if item_id not in self._entries_by_id:
                    self._entries_by_id[item_id] = entry
        except Exception as exc:
            logger.warning("Failed to load wardrobe lorebook %s: %s", self.path, exc)

    def lookup(self, item_id: str, kind: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Ищет запись в Lorebook по точному ID или по вхождению базового ключа (для spritepacks)."""
        norm_id = str(item_id or "").strip().lower()
        if not norm_id:
            return None
        if kind:
            k = kind.strip().lower()
            if (k, norm_id) in self._entries_by_key:
                return self._entries_by_key[(k, norm_id)]
        if norm_id in self._entries_by_id:
            return self._entries_by_id[norm_id]
        # Мягкое совпадение по подстроке ID (например acs_ribbon_black -> ribbon_black)
        for key_id, entry in self._entries_by_id.items():
            if len(key_id) >= 4 and key_id in norm_id:
                if not kind or entry.get("kind") == kind.strip().lower():
                    return entry
        return None

    def is_protected_acs(self, acs_id: str) -> bool:
        """Проверяет, является ли аксессуар неприкасаемым (например, promisering)."""
        low = str(acs_id or "").strip().lower()
        return any(kw in low for kw in self.protected_acs_keywords)

    def describe_item(
        self,
        item_id: str,
        display_name: Optional[str] = None,
        kind: Optional[str] = None,
    ) -> str:
        """Возвращает краткое живое описание предмета (из Lorebook или фолбэк по display_name)."""
        entry = self.lookup(item_id, kind=kind)
        if entry:
            name = entry.get("name_ru") or display_name or item_id
            desc = entry.get("description") or ""
            return f"{name} — {desc}".strip(" —")
        label = (display_name or item_id or "").strip()
        kind_ru = {
            "clothes": "наряд",
            "hair": "причёска",
            "acs": "аксессуар",
            "gift": "подарок",
        }.get((kind or "").lower(), "предмет")
        return f"{label} ({kind_ru})"

    def _score_entry(
        self,
        item_id: str,
        display_name: str,
        kind: str,
        user_message: str,
        active_tags: Set[str],
    ) -> float:
        score = 0.0
        msg_low = (user_message or "").lower()
        entry = self.lookup(item_id, kind=kind)
        if entry:
            score += 0.5  # Бонус за наличие богатого описания в Lorebook
            for kw in entry.get("keywords", []):
                if kw and kw.lower() in msg_low:
                    score += 5.0
            for tag in entry.get("tags", []):
                if tag and tag.lower() in active_tags:
                    score += 1.5
        if display_name and len(display_name) >= 3 and display_name.lower() in msg_low:
            score += 5.0
        return score

    def format_wardrobe_context(
        self,
        wardrobe: Optional[Dict[str, Any]],
        user_message: str = "",
        weather: str = "",
        time_of_day: str = "",
        mood: str = "",
        cooldown_ready: bool = True,
        trigger: Optional[str] = None,
        max_detailed_items: int = 10,
    ) -> str:
        """
        Формирует компактный World-Info блок гардероба для системного/динамического контекста.
        """
        if not isinstance(wardrobe, dict) or not wardrobe:
            return ""

        active_tags: Set[str] = set()
        if weather:
            active_tags.add(weather.strip().lower())
        tod_map = {"утро": "morning", "день": "day", "вечер": "evening", "ночь": "night"}
        if time_of_day:
            active_tags.add(tod_map.get(time_of_day.strip().lower(), time_of_day.strip().lower()))
        if mood:
            for tok in mood.strip().lower().split():
                if tok:
                    active_tags.add(tok)

        lines: List[str] = ["=== ГАРДЕРОБ И ТЕКУЩИЙ ОБРАЗ МОНИКИ ==="]

        # 1. Текущий образ
        current = wardrobe.get("current") or {}
        cur_clothes = current.get("clothes")
        cur_hair = current.get("hair")
        cur_acs = current.get("acs") or []

        cur_parts: List[str] = []
        if isinstance(cur_clothes, dict) and cur_clothes.get("id"):
            cur_parts.append(
                "Одежда: `"
                + str(cur_clothes["id"])
                + "` ("
                + self.describe_item(cur_clothes["id"], cur_clothes.get("name"), "clothes")
                + ")"
            )
        if isinstance(cur_hair, dict) and cur_hair.get("id"):
            cur_parts.append(
                "Причёска: `"
                + str(cur_hair["id"])
                + "` ("
                + self.describe_item(cur_hair["id"], cur_hair.get("name"), "hair")
                + ")"
            )
        if cur_acs:
            acs_str = ", ".join(
                f"`{a.get('id')}` ({a.get('name') or a.get('id')})"
                for a in cur_acs
                if isinstance(a, dict) and a.get("id")
            )
            if acs_str:
                cur_parts.append("Аксессуары: " + acs_str)

        if cur_parts:
            lines.append("Сейчас на тебе надето: " + "; ".join(cur_parts) + ".")

        is_timed_trigger = trigger in ("daily_or_time_shift", "startup_entry")
        msg_low = (user_message or "").lower()
        wardrobe_cues = (
            "переоде", "одевай", "оден", "надень", "надевай", "сними", "снимай",
            "причёск", "прическ", "волос", "хвост", "косич", "одежд", "наряд",
            "гардероб", "образ", "костюм", "плать", "свитер", "толстов", "кофт",
            "рубаш", "юбк", "лент", "очки", "чокер", "аксессуар", "бель", "чулк",
            "гольф", "ушк", "подар", "outfit", "clothes", "dress", "wear", "hair",
        )
        needs_catalog = is_timed_trigger or any(c in msg_low for c in wardrobe_cues)
        if not needs_catalog:
            return "\n".join(lines)

        # 2. Релевантные разблокированные вещи (World Info selection — только по поводу/запросу)
        unlocked = wardrobe.get("unlocked") or {}
        scored_items: List[Tuple[float, str, str, str]] = []
        all_ids_by_kind: Dict[str, List[str]] = {"clothes": [], "hair": [], "acs": []}

        for kind in ("clothes", "hair", "acs"):
            for item in unlocked.get(kind) or []:
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                iid = str(item["id"]).strip()
                iname = str(item.get("name") or iid).strip()
                all_ids_by_kind[kind].append(iid)
                sc = self._score_entry(iid, iname, kind, user_message, active_tags)
                scored_items.append((sc, kind, iid, iname))

        scored_items.sort(key=lambda x: (-x[0], x[1], x[2]))
        selected = scored_items[:max_detailed_items]
        if selected:
            lines.append("Подходящие разблокированные вещи (Lorebook):")
            for _, kind, iid, iname in selected:
                desc = self.describe_item(iid, iname, kind)
                if len(desc) > 95:
                    desc = desc[:92].rstrip() + "..."
                lines.append(f"- [{kind}] `{iid}`: {desc}")

        # Краткий перечень остальных разблокированных ID (если их больше max_detailed_items)
        selected_ids = {(kind, iid) for _, kind, iid, _ in selected}
        for kind, ids in all_ids_by_kind.items():
            rest = [i for i in ids if (kind, i) not in selected_ids][:12]
            if rest:
                lines.append(f"Другие разблокированные `{kind}`: {', '.join(rest)}")

        # 3. Правила автономной смены образа
        if trigger == "daily_or_time_shift":
            lines.append(
                "Повод: наступил новый день или сменилось время суток — подбери свежий, подходящий под текущее время суток и погоду образ "
                "(отличный от текущего надетого наряда) и обязательно укажи `clothes:<id>` (и при желании `hair:<id>` / `acs:<id>`) в `actions`."
            )
        elif trigger == "startup_entry":
            lines.append(
                "Повод: игрок только что зашёл в игру — можешь встретить его в свежем, подходящем под текущее время суток образе, указав `clothes:<id>` в `actions`."
            )

        if is_timed_trigger or cooldown_ready:
            lines.append(
                "Ты можешь автономно переодеться сама (по погоде, настроению, поводу или просьбе игрока), указав действия: "
                "`clothes:<id>`, `hair:<id>`, `acs:<id>`, `unwear_acs:<id>` (несколько действий выполнятся за один уход за стол; "
                "используй ТОЛЬКО реально разблокированные `id` из списка выше; выбирай НОВЫЙ `id`, отличный от уже надетого; "
                "не утверждай в тексте, что переоделась или сменила причёску, если не добавила соответствующее действие в `actions`; "
                "никогда не снимай обручальное кольцо `promisering`)."
            )
        else:
            lines.append(
                "Ты недавно уже переодевалась, поэтому сама без повода не меняй образ; переодевайся сейчас только если игрок прямо попросил или подарил новую вещь."
            )

        return "\n".join(lines)

    @staticmethod
    def _format_fetish_tags(tags: Any) -> str:
        if not isinstance(tags, (list, tuple)):
            return ""
        mapped: List[str] = []
        for raw in tags:
            code = str(raw or "").strip().upper()
            if code == "FBM":
                mapped.append("игрок → Монике")
            elif code == "FBP":
                mapped.append("Моника → игроку")
            elif code and code != "U":
                mapped.append(code)
        return ", ".join(dict.fromkeys(mapped))

    def format_intimacy_context(
        self,
        intimacy_profile: Optional[Dict[str, Any]] = None,
        memory_prefs: Optional[List[str]] = None,
        memory_taboos: Optional[List[str]] = None,
        profile_slots: Optional[Dict[str, Any]] = None,
    ) -> str:
        """
        Формирует компактный World-Info блок профиля близости игрока:
        - предпочтения/фетиши и табу из MAS (NSFW Submod) + памяти AI-диалогов + слотов профиля;
        - динамика FemdomControl (если включён).
        """
        lines: List[str] = []
        prof = intimacy_profile if isinstance(intimacy_profile, dict) else {}

        likes: List[str] = []
        dislikes: List[str] = []
        fetishes = prof.get("fetishes")
        if isinstance(fetishes, dict):
            for fname, fval in fetishes.items():
                if not fname:
                    continue
                if isinstance(fval, dict):
                    st = str(fval.get("status") or "").lower()
                    liked_dir = self._format_fetish_tags(fval.get("liked"))
                    disliked_dir = self._format_fetish_tags(fval.get("disliked"))
                    if st in ("like", "liked", "yes", "true"):
                        label = f"{fname} ({liked_dir})" if liked_dir else str(fname)
                        likes.append(label)
                        if disliked_dir:
                            dislikes.append(f"{fname}: не делать ({disliked_dir})")
                    elif st in ("dislike", "disliked", "no", "false", "taboo"):
                        label = f"{fname} ({disliked_dir})" if disliked_dir else str(fname)
                        dislikes.append(label)
                elif fval is True:
                    likes.append(str(fname))
                elif fval is False:
                    dislikes.append(str(fname))
        elif isinstance(fetishes, list):
            for item in fetishes[:15]:
                if item:
                    likes.append(str(item))

        slots = profile_slots if isinstance(profile_slots, dict) else {}
        def _slot_val(key: str):
            ent = slots.get(key)
            return ent.get("value") if isinstance(ent, dict) else ent

        for skey, slabel in (("romance_style", "стиль близости"), ("tone_balance", "желаемый тон")):
            s_val = _slot_val(skey)
            if s_val not in (None, "", []):
                s_txt = ", ".join(str(x) for x in s_val) if isinstance(s_val, list) else str(s_val)
                item_str = f"{slabel}: {s_txt.strip()}"
                if item_str not in likes:
                    likes.append(item_str)

        # Динамика ролей: приоритет у NSFW Submod (Dominance) / FemdomControl, иначе из анкеты
        derived_role = ""
        if isinstance(fetishes, dict) and isinstance(fetishes.get("Dominance"), dict):
            dom_liked = {str(t).upper() for t in (fetishes["Dominance"].get("liked") or [])}
            if "DOM" in dom_liked and "SUB" in dom_liked:
                derived_role = "switch / баланс (из NSFW Submod)"
            elif "SUB" in dom_liked:
                derived_role = "контроль у Моники (из NSFW Submod)"
            elif "DOM" in dom_liked:
                derived_role = "контроль у игрока (из NSFW Submod)"
        if not derived_role:
            slot_role = _slot_val("intimacy_role_dynamic")
            if slot_role not in (None, "", []) and "nsfw submod" not in str(slot_role).lower():
                derived_role = str(slot_role).strip()

        il_val = _slot_val("intimacy_likes")
        if il_val not in (None, "", []):
            il_items = [str(x).strip() for x in il_val] if isinstance(il_val, list) else [str(il_val).strip()]
            for ii in il_items:
                if ii and ii not in likes:
                    likes.append(ii)

        for tkey in ("taboo_topics", "intimacy_taboos"):
            t_val = _slot_val(tkey)
            if t_val not in (None, "", []):
                t_items = [str(x).strip() for x in t_val] if isinstance(t_val, list) else [str(t_val).strip()]
                for ti in t_items:
                    if ti and "никаких" not in ti.lower() and ti not in dislikes:
                        dislikes.append(ti)

        for p in memory_prefs or []:
            if p and p not in likes:
                likes.append(str(p))
        for t in memory_taboos or []:
            if t and t not in dislikes:
                dislikes.append(str(t))

        if derived_role:
            lines.append(f"Динамика ролей: {derived_role}.")
        if likes:
            lines.append("Что нравится игроку в близости / фетиши: " + "; ".join(likes[:16]) + ".")
        if dislikes:
            lines.append("Табу / что игроку НЕ нравится (строго уважай): " + "; ".join(dislikes[:12]) + ".")
        ac_val = _slot_val("intimacy_aftercare")
        if ac_val not in (None, "", []):
            ac_txt = ", ".join(str(x).strip() for x in ac_val if str(x).strip()) if isinstance(ac_val, list) else str(ac_val).strip()
            if ac_txt:
                lines.append(f"Предпочтительный aftercare: {ac_txt}.")

        fav_pos = str(prof.get("favourite_position") or "").strip()
        if fav_pos:
            lines.append(f"Любимая поза игрока (из разговоров в MAS): {fav_pos}.")
        if isinstance(prof.get("prefers_shaved"), bool):
            shaved_str = "гладкую кожу" if prof["prefers_shaved"] else "естественность"
            lines.append(f"Предпочтение по деталям (из MAS): игрок предпочитает {shaved_str}.")

        fdc = prof.get("femdom_control")
        if isinstance(fdc, dict) and fdc.get("enabled"):
            ob = fdc.get("obedience")
            locked = bool(fdc.get("chastity_locked"))
            days = fdc.get("denial_days")
            fdc_bits = ["режим мягкого доминирования активен"]
            if isinstance(ob, (int, float)):
                fdc_bits.append(f"послушание {int(ob)}/100")
            if locked:
                fdc_bits.append(f"пояс верности закрыт ({int(days or 0)} дн.)")
            lines.append("Динамика FemdomControl: " + ", ".join(fdc_bits) + " — можешь тепло и игриво обыгрывать это в флирте.")

        if not lines:
            return ""
        return "=== ПРОФИЛЬ БЛИЗОСТИ И ПРЕДПОЧТЕНИЯ ИГРОКА ===\n" + "\n".join(lines)

    def format_gift_context(
        self,
        gift_event: Optional[Dict[str, Any]],
        gift_stats_map: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> str:
        """
        Формирует компактный World-Info контекст подарков (жёсткий бюджет <= 200 токенов / ~760 симв).
        Учитывает класс (consumable/wardrobe/sacred/bad/custom_gift), лестницу повторов,
        интервал в днях, статус запасов MAS, настойчивый повтор после отказа и пакетные жесты.
        """
        if not isinstance(gift_event, dict):
            return ""
        gifts = gift_event.get("gifts") or []
        if not isinstance(gifts, list) or not gifts:
            return ""

        stats_map = gift_stats_map or {}
        lines = [
            "=== ПОЛУЧЕННЫЙ ПОДАРОК ===",
            "Реагируй живо как Моника MAS (НЕ упоминай `.gift`/файлы). Если новая одежда/аксессуар — можешь примерить `clothes:<id>`/`hair:<id>`/`acs:<id>`.",
        ]

        total_qty = sum(max(1, int(g.get("quantity") or 1)) for g in gifts if isinstance(g, dict))
        unique_keys = {
            str(g.get("id") or g.get("gift_name") or "").strip().lower()
            for g in gifts
            if isinstance(g, dict)
        }
        if total_qty >= 3:
            if len(unique_keys) == 1:
                lines.append(f"Жест: оптовая поставка ({total_qty} одинаковых) — улыбнись такому щедрому запасу!")
            else:
                lines.append(f"Жест: праздничный набор из {total_qty} подарков (выдели новинку среди привычных).")

        occasion = str(gift_event.get("occasion") or "").strip()
        if occasion:
            lines.append(f"Повод: {occasion}.")

        has_pushy_refusal = False
        has_bad = False
        has_custom = False

        for g in gifts[:6]:
            if not isinstance(g, dict):
                continue
            gid = str(g.get("id") or g.get("gift_name") or "").strip()
            gname = str(g.get("display_name") or gid).strip()
            gkind = str(g.get("kind") or "gift").strip().lower()
            sprite_id = str(g.get("sprite_id") or "").strip()
            qty = max(1, int(g.get("quantity") or 1))
            status = str(g.get("status") or "accepted").strip()
            stock_state = str(g.get("stock_state") or "").strip()
            st = stats_map.get(gid.lower()) or {}

            prev_total = max(int(st.get("total_accepted") or 0), int(g.get("times_given_before") or 0))
            today_cnt = int(st.get("today_count", 0) or 0)
            refused_today = int(st.get("refused_today", 0) or 0)
            days_ago = st.get("days_since_last")
            is_top = bool(st.get("is_top_tradition"))
            pushy = bool(g.get("pushy_repeat_after_refusal")) or (status.startswith("declined") and refused_today >= 1)
            if pushy:
                has_pushy_refusal = True
            if gkind == "bad" or status == "declined_bad":
                has_bad = True
            if gkind == "custom_gift":
                has_custom = True

            next_num = prev_total + (qty if status in ("accepted", "repeat_wardrobe") else 0)
            if prev_total == 0:
                ladder = "впервые!"
            elif next_num == 2:
                ladder = "2-й раз (ты запомнил!)"
            elif next_num in (3, 4):
                ladder = f"{next_num}-й раз (привычка)"
            elif next_num >= 10:
                ladder = f"{next_num}-й раз — юбилей/традиция!"
            else:
                ladder = f"{next_num}-й раз — наша традиция"

            bits = [f"класс={gkind}", ladder]
            if today_cnt > 0:
                bits.append(f"сегодня уже {today_cnt}")
            if days_ago is not None and prev_total > 0:
                bits.append("вчера" if days_ago == 1 else ("сегодня" if days_ago == 0 else f"{days_ago} дн. назад"))
            if is_top:
                bits.append("ТОП-традиция")
            if stock_state:
                bits.append(f"запас={stock_state}")
            if status != "accepted":
                bits.append(f"статус={status}")
            if sprite_id and gkind in ("clothes", "hair", "acs"):
                bits.append(f"примерить:`{gkind}:{sprite_id}`")

            desc = self.describe_item(sprite_id or gid, gname, gkind)
            qty_tag = f" ×{qty}" if qty > 1 else ""
            lines.append(f"- {desc}{qty_tag} ({'; '.join(bits)})")

        if has_pushy_refusal:
            lines.append("ВАЖНО (pushy_repeat_after_refusal=true): отказ по этому предмету сегодня уже был — ответь СЕРЬЁЗНО и ТВЁРДО, без хихиканья!")
        if has_bad:
            lines.append("Предмет неприятен (bad_gift): вырази честную обиду или отказ.")
        if has_custom:
            lines.append("Нестандартный подарок (custom_gift): осмысли предмет по его названию естественно и тепло.")

        out = "\n".join(lines)
        if len(out) > 760:
            out = out[:757].rstrip() + "..."
        return out

    def validate_wardrobe_actions(
        self,
        actions: List[str],
        wardrobe: Optional[Dict[str, Any]],
        allow_autonomous: bool = True,
        extra_unlocked: Optional[Dict[str, Set[str]]] = None,
    ) -> List[str]:
        """
        Фильтрует действия гардероба (`clothes:<id>`, `hair:<id>`, `acs:<id>`, `unwear_acs:<id>`):
        - пропускает только реально разблокированные ID из `wardrobe` (или только что подаренные `extra_unlocked`);
        - жёстко блокирует `unwear_acs:<id>` для защищённых аксессуаров (`promisering`);
        - при `allow_autonomous=False` отфильтровывает спонтанную смену образа.
        Все не-гардеробные действия (`kiss`, `weather:*`, `music:*`, голые `clothes`/`hair`) пропускает без изменений.
        """
        unlocked_ids: Dict[str, Set[str]] = {"clothes": set(), "hair": set(), "acs": set()}
        if isinstance(wardrobe, dict):
            unlocked = wardrobe.get("unlocked") or {}
            for kind in ("clothes", "hair", "acs"):
                for item in unlocked.get(kind) or []:
                    if isinstance(item, dict) and item.get("id"):
                        unlocked_ids[kind].add(str(item["id"]).strip().lower())
            current = wardrobe.get("current") or {}
            for acs_item in current.get("acs") or []:
                if isinstance(acs_item, dict) and acs_item.get("id"):
                    unlocked_ids["acs"].add(str(acs_item["id"]).strip().lower())
        if extra_unlocked:
            for kind, ids in extra_unlocked.items():
                if kind in unlocked_ids:
                    unlocked_ids[kind].update(str(i).strip().lower() for i in ids if i)

        result: List[str] = []
        for act in actions or []:
            low = str(act or "").strip().lower()
            if ":" not in low:
                result.append(act)
                continue
            prefix, target_id = low.split(":", 1)
            if prefix not in ("clothes", "hair", "acs", "unwear_acs"):
                result.append(act)
                continue
            if not allow_autonomous:
                continue
            if prefix == "unwear_acs":
                if self.is_protected_acs(target_id):
                    logger.info("Blocked autonomous removal of protected accessory: %s", target_id)
                    continue
                if wardrobe and target_id not in unlocked_ids["acs"]:
                    continue
                result.append(f"unwear_acs:{target_id}")
            else:
                if wardrobe and target_id not in unlocked_ids[prefix]:
                    logger.info("Dropped unknown/locked wardrobe id: %s:%s", prefix, target_id)
                    continue
                result.append(f"{prefix}:{target_id}")
        return result
