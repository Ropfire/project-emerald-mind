# -*- coding: utf-8 -*-
# Monika AI Agent - Autonomous Wardrobe & AI Gift Reactions
# Strictly Python 2.7.10 / Ren'Py 6.99 compatible (UTF-8 without BOM)

default persistent._mas_ai_gift_reactions_enabled = True
default persistent._mas_ai_strict_gift_refusals = True
default persistent._mas_ai_autonomous_wardrobe = True
default persistent._mas_ai_last_outfit_change_ts = 0.0
default persistent._mas_ai_last_daily_outfit_slot = ""

init 10 python:
    import time
    import datetime

    _MAS_AI_PROTECTED_ACS_KEYWORDS = ("promisering", "promise_ring", "ring")
    _MAS_AI_WARDROBE_COOLDOWN_SEC = 9000.0  # 2.5 часа

    def _mas_ai_safe_str(val, max_len=120):
        if val is None:
            return u""
        if not isinstance(val, unicode):
            try:
                val = val.decode("utf-8", "ignore")
            except Exception:
                try:
                    val = unicode(val)
                except Exception:
                    return u""
        return val.strip()[:max_len]

    def _mas_ai_is_protected_acs(acs_id):
        low = _mas_ai_safe_str(acs_id, 120).lower()
        for kw in _MAS_AI_PROTECTED_ACS_KEYWORDS:
            if kw in low:
                return True
        return False

    def mas_ai_wardrobe_cooldown_ready():
        """Возвращает True, если с последнего автономного переодевания прошло >= 2.5 часов."""
        try:
            last_ts = float(getattr(persistent, "_mas_ai_last_outfit_change_ts", 0.0) or 0.0)
            return (time.time() - last_ts) >= _MAS_AI_WARDROBE_COOLDOWN_SEC
        except Exception:
            return True

    import random

    _MAS_AI_SLOT_KEYWORDS = {
        "morning": ("pajama", "hoodie", "sweater", "shirt", "home", "comfy", "casual", "cardigan", "tshirt", "tank"),
        "day": ("dress", "sundress", "blouse", "shirt", "sweater", "uniform", "blazer", "skirt", "casual", "jacket", "polo"),
        "evening": ("dress", "sweater", "hoodie", "cardigan", "blazer", "coat", "cozy", "black", "red", "wine", "shirt"),
        "night": ("pajama", "nightgown", "hoodie", "sweater", "home", "comfy", "casual", "tshirt", "tank", "sleep"),
    }
    _MAS_AI_AUTO_SKIP_KEYWORDS = (
        "naked", "nude", "topless", "lingerie", "bikini", "swimsuit", "succubus", "underwear", "bra", "panties", "nsfw"
    )

    def mas_ai_get_current_outfit_slot():
        """Возвращает кортеж (slot_name, 'YYYY-MM-DD:slot_name') по локальному времени."""
        now = datetime.datetime.now()
        hour = now.hour
        if 5 <= hour < 12:
            slot = "morning"
        elif 12 <= hour < 18:
            slot = "day"
        elif 18 <= hour < 23:
            slot = "evening"
        else:
            slot = "night"
        key = "{}:{}".format(now.strftime("%Y-%m-%d"), slot)
        return slot, key

    def mas_ai_mark_daily_wardrobe_done(update_ts=True):
        """Фиксирует текущий слот времени суток (и время смены) после реального переодевания."""
        try:
            _, key = mas_ai_get_current_outfit_slot()
            persistent._mas_ai_last_daily_outfit_slot = key
            if update_ts:
                persistent._mas_ai_last_outfit_change_ts = time.time()
        except Exception:
            pass

    def mas_ai_check_daily_wardrobe_trigger():
        """
        Read-only проверка: сменился ли день или слот времени суток (morning/day/evening/night)
        с момента последнего реального авто-переодевания. Не сжигает слот заранее.
        """
        if not getattr(persistent, "_mas_ai_autonomous_wardrobe", True):
            return None
        try:
            _, key = mas_ai_get_current_outfit_slot()
            prev = getattr(persistent, "_mas_ai_last_daily_outfit_slot", "") or ""
            if key != prev:
                return "daily_or_time_shift"
        except Exception:
            pass
        return None

    def mas_ai_pick_outfit_for_slot(slot_name=None):
        """
        Подбирает разблокированный наряд (отличный от текущего) под заданный слот времени суток.
        Возвращает список действий вида ['clothes:<id>'] или [].
        """
        try:
            if not slot_name:
                slot_name, _ = mas_ai_get_current_outfit_slot()
            m_chr = getattr(store, "monika_chr", None)
            sp_mod = getattr(store, "mas_sprites", None)
            is_unlocked = getattr(store, "mas_SELisUnlocked", None)
            if m_chr is None or sp_mod is None:
                return []

            cur_c = getattr(m_chr, "clothes", None)
            cur_id = _mas_ai_safe_str(getattr(cur_c, "name", u""), 80).lower() if cur_c is not None else u""

            sp_map_root = getattr(sp_mod, "SP_MAP", None)
            if sp_map_root is not None and hasattr(sp_map_root, "get"):
                cloth_map = sp_map_root.get(getattr(sp_mod, "SP_CLOTHES", None))
            else:
                cloth_map = getattr(sp_mod, "CLOTH_MAP", None)
            if cloth_map is None or not hasattr(cloth_map, "iteritems"):
                return []

            keywords = _MAS_AI_SLOT_KEYWORDS.get(slot_name, ())
            preferred = []
            fallback = []
            for item_id, item_obj in cloth_map.iteritems():
                if item_obj is None:
                    continue
                try:
                    if is_unlocked is not None and not is_unlocked(item_obj):
                        continue
                except Exception:
                    continue
                sid = _mas_ai_safe_str(getattr(item_obj, "name", item_id), 80)
                if not sid or sid.lower() == cur_id:
                    continue
                sname = _mas_ai_safe_str(getattr(item_obj, "display_name", sid), 80)
                hay = (sid + u" " + sname).lower()
                if any(bad in hay for bad in _MAS_AI_AUTO_SKIP_KEYWORDS):
                    continue
                if any(kw in hay for kw in keywords):
                    preferred.append(sid)
                else:
                    fallback.append(sid)

            pool = preferred if preferred else fallback
            if not pool:
                return []
            chosen = random.choice(pool)
            return [u"clothes:{}".format(_mas_ai_safe_str(chosen, 80))]
        except Exception as e:
            try:
                store.mas_submod_utils.submod_log.info(
                    "mas_ai_pick_outfit_for_slot failed: {}".format(e)
                )
            except Exception:
                pass
            return []

    def mas_ai_collect_wardrobe_snapshot():
        """
        Собирает компактный снимок текущего образа и всех разблокированных вещей
        (clothes, hair, acs) из store.monika_chr и store.mas_sprites.
        """
        snapshot = {
            "current": {"clothes": None, "hair": None, "acs": []},
            "unlocked": {"clothes": [], "hair": [], "acs": []},
        }
        try:
            m_chr = getattr(store, "monika_chr", None)
            sp_mod = getattr(store, "mas_sprites", None)
            is_unlocked = getattr(store, "mas_SELisUnlocked", None)
            if m_chr is None or sp_mod is None:
                return snapshot

            # 1. Текущий образ
            cur_c = getattr(m_chr, "clothes", None)
            if cur_c is not None and getattr(cur_c, "name", None):
                snapshot["current"]["clothes"] = {
                    "id": _mas_ai_safe_str(cur_c.name, 80),
                    "name": _mas_ai_safe_str(getattr(cur_c, "display_name", cur_c.name), 80),
                }
            cur_h = getattr(m_chr, "hair", None)
            if cur_h is not None and getattr(cur_h, "name", None):
                snapshot["current"]["hair"] = {
                    "id": _mas_ai_safe_str(cur_h.name, 80),
                    "name": _mas_ai_safe_str(getattr(cur_h, "display_name", cur_h.name), 80),
                }
            get_acs_fn = getattr(m_chr, "get_acs", None)
            if callable(get_acs_fn):
                cur_acs_iter = get_acs_fn() or []
            else:
                cur_acs_raw = getattr(m_chr, "acs", None) or []
                cur_acs_iter = []
                if hasattr(cur_acs_raw, "get") and hasattr(cur_acs_raw, "values"):
                    for layer_items in cur_acs_raw.values():
                        if hasattr(layer_items, "__iter__") and not isinstance(layer_items, basestring):
                            cur_acs_iter.extend(layer_items)
                        elif layer_items is not None:
                            cur_acs_iter.append(layer_items)
                else:
                    cur_acs_iter = cur_acs_raw
            for a_obj in cur_acs_iter:
                if a_obj is not None and getattr(a_obj, "name", None):
                    aid = _mas_ai_safe_str(a_obj.name, 80)
                    snapshot["current"]["acs"].append({
                        "id": aid,
                        "name": _mas_ai_safe_str(getattr(a_obj, "display_name", aid), 80),
                        "protected": _mas_ai_is_protected_acs(aid),
                    })

            # 2. Разблокированные каталоги (в MAS одежда хранится в CLOTH_MAP / SP_MAP[SP_CLOTHES])
            sp_map_root = getattr(sp_mod, "SP_MAP", None)
            if sp_map_root is not None and hasattr(sp_map_root, "get"):
                maps = (
                    ("clothes", sp_map_root.get(getattr(sp_mod, "SP_CLOTHES", None))),
                    ("hair", sp_map_root.get(getattr(sp_mod, "SP_HAIR", None))),
                    ("acs", sp_map_root.get(getattr(sp_mod, "SP_ACS", None))),
                )
            else:
                maps = (
                    ("clothes", getattr(sp_mod, "CLOTH_MAP", None)),
                    ("hair", getattr(sp_mod, "HAIR_MAP", None)),
                    ("acs", getattr(sp_mod, "ACS_MAP", None)),
                )
            for kind, sp_map in maps:
                if sp_map is None or not hasattr(sp_map, "iteritems"):
                    continue
                count = 0
                for item_id, item_obj in sp_map.iteritems():
                    if count >= 80:
                        break
                    if item_obj is None:
                        continue
                    try:
                        if is_unlocked is not None and not is_unlocked(item_obj):
                            continue
                    except Exception:
                        continue
                    sid = _mas_ai_safe_str(getattr(item_obj, "name", item_id), 80)
                    sname = _mas_ai_safe_str(getattr(item_obj, "display_name", sid), 80)
                    if sid:
                        snapshot["unlocked"][kind].append({"id": sid, "name": sname})
                        count += 1
        except Exception as e:
            try:
                store.mas_submod_utils.submod_log.info(
                    "mas_ai_collect_wardrobe_snapshot failed: {}".format(e)
                )
            except Exception:
                pass
        return snapshot

    def mas_ai_collect_intimacy_profile():
        """
        Собирает профиль предпочтений/фетишей и состояния близости из persistent
        установленных NSFW-сабмодов (MAS-NSFW Submod + FemdomControl), если они есть.
        Строго Python 2.7, безопасно при отсутствии модов.
        """
        prof = {}
        try:
            raw_fetishes = getattr(persistent, "_nsfw_player_fetishes", None)
            if raw_fetishes is not None:
                fet_out = {}
                if hasattr(raw_fetishes, "iteritems"):
                    for fk, fv in raw_fetishes.iteritems():
                        k_str = _mas_ai_safe_str(fk, 60)
                        if not k_str:
                            continue
                        if isinstance(fv, bool):
                            fet_out[k_str] = fv
                        elif isinstance(fv, (list, tuple)) and len(fv) >= 2:
                            liked_raw = fv[0] if isinstance(fv[0], (list, tuple)) else []
                            disliked_raw = fv[1] if isinstance(fv[1], (list, tuple)) else []
                            liked_real = [t for t in (_mas_ai_safe_str(x, 16) for x in liked_raw) if t and t != "U"]
                            disliked_real = [t for t in (_mas_ai_safe_str(x, 16) for x in disliked_raw) if t and t != "U"]
                            if liked_real:
                                fet_out[k_str] = {
                                    "status": "like",
                                    "liked": liked_real,
                                    "disliked": disliked_real,
                                }
                            elif disliked_real or ("U" in liked_raw):
                                fet_out[k_str] = {
                                    "status": "dislike",
                                    "disliked": disliked_real,
                                }
                        elif hasattr(fv, "get"):
                            fet_out[k_str] = {"status": _mas_ai_safe_str(fv.get("status", ""), 20)}
                elif hasattr(raw_fetishes, "__iter__"):
                    fet_list = []
                    for item in raw_fetishes:
                        if isinstance(item, (list, tuple)) and len(item) >= 2:
                            # В NSFW Submod элементы списка: [fetish_name, whitelist_tags, blacklist_tags]
                            k_str = _mas_ai_safe_str(item[0], 60)
                            if not k_str:
                                continue
                            liked_raw = item[1] if isinstance(item[1], (list, tuple)) else []
                            disliked_raw = item[2] if len(item) >= 3 and isinstance(item[2], (list, tuple)) else []
                            liked_real = []
                            for x in liked_raw:
                                sx = _mas_ai_safe_str(x, 16)
                                if sx and sx != "U":
                                    liked_real.append(sx)
                            disliked_real = []
                            for x in disliked_raw:
                                sx = _mas_ai_safe_str(x, 16)
                                if sx and sx != "U":
                                    disliked_real.append(sx)
                            if liked_real:
                                fet_out[k_str] = {
                                    "status": "like",
                                    "liked": liked_real,
                                    "disliked": disliked_real,
                                }
                            elif disliked_real or ("U" in liked_raw):
                                fet_out[k_str] = {
                                    "status": "dislike",
                                    "disliked": disliked_real,
                                }
                        else:
                            s_item = _mas_ai_safe_str(item, 60)
                            if s_item:
                                fet_list.append(s_item)
                    if not fet_out and fet_list:
                        fet_out = fet_list
                if fet_out:
                    prof["fetishes"] = fet_out

            fav_pos = _mas_ai_safe_str(getattr(persistent, "_nsfw_player_favourite_position", u""), 60)
            if fav_pos:
                prof["favourite_position"] = fav_pos

            shaved = getattr(persistent, "_nsfw_player_prefers_shaved", None)
            if isinstance(shaved, bool):
                prof["prefers_shaved"] = shaved

            gen = _mas_ai_safe_str(getattr(persistent, "_nsfw_genitalia", u""), 16)
            if gen:
                prof["genitalia"] = gen

            hl = getattr(persistent, "_nsfw_horny_level", None)
            if isinstance(hl, (int, float)) and not isinstance(hl, bool):
                prof["horny_level"] = float(hl)

            sc = getattr(persistent, "_nsfw_sexting_count", None)
            if isinstance(sc, (int, float)) and not isinstance(sc, bool):
                prof["sexting_count"] = int(sc)

            if getattr(persistent, "_nsfw_has_unlocked_birthdaysuit", False):
                prof["birthdaysuit_unlocked"] = True

            # FemdomControl (если установлен)
            if getattr(persistent, "fdc_enabled", False):
                fdc_info = {"enabled": True}
                ob = getattr(persistent, "fdc_obedience", None)
                if isinstance(ob, (int, float)) and not isinstance(ob, bool):
                    fdc_info["obedience"] = int(ob)
                fdc_info["chastity_locked"] = bool(getattr(persistent, "fdc_chastity_locked", False))
                dd = getattr(persistent, "fdc_denial_days", None)
                if isinstance(dd, (int, float)) and not isinstance(dd, bool):
                    fdc_info["denial_days"] = int(dd)
                prof["femdom_control"] = fdc_info
        except Exception as e:
            try:
                store.mas_submod_utils.submod_log.debug(
                    "mas_ai_collect_intimacy_profile failed: {}".format(e)
                )
            except Exception:
                pass
        return prof

    def mas_ai_record_nsfw_climax():
        """Обновляет счётчики близости в NSFW Submod после завершённой интимной сцены в AI-чате."""
        try:
            if hasattr(persistent, "_nsfw_last_sexted"):
                persistent._nsfw_last_sexted = datetime.datetime.now()
            if hasattr(persistent, "_nsfw_sexting_last_sexted"):
                persistent._nsfw_sexting_last_sexted = datetime.datetime.now()
            if hasattr(persistent, "_nsfw_sexting_count"):
                cur = int(getattr(persistent, "_nsfw_sexting_count", 0) or 0)
                persistent._nsfw_sexting_count = cur + 1
            store.mas_submod_utils.submod_log.info("AI intimacy: recorded sexting_done / afterglow")
        except Exception:
            pass

    def mas_ai_apply_single_wardrobe_action(action_str):
        """
        Применяет одно параметризованное действие гардероба без меню подтверждения:
        clothes:<id> | hair:<id> | acs:<id> | unwear_acs:<id>.
        Возвращает True, если изменение реально применено.
        """
        if not action_str or ":" not in action_str:
            return False
        parts = action_str.strip().split(":", 1)
        prefix = parts[0].strip().lower()
        target_id = parts[1].strip()
        if not target_id:
            return False

        sp_mod = getattr(store, "mas_sprites", None)
        m_chr = getattr(store, "monika_chr", None)
        is_unlocked = getattr(store, "mas_SELisUnlocked", None)
        _log = getattr(getattr(store, "mas_submod_utils", None), "submod_log", None)
        if sp_mod is None or m_chr is None:
            return False

        try:
            if prefix == "clothes":
                obj = sp_mod.get_sprite(sp_mod.SP_CLOTHES, target_id)
                if obj is None:
                    if _log:
                        _log.info("AI wardrobe apply: clothes:{} -> NOT FOUND".format(target_id))
                    return False
                if is_unlocked is not None and not is_unlocked(obj):
                    if _log:
                        _log.info("AI wardrobe apply: clothes:{} -> LOCKED".format(target_id))
                    return False
                m_chr.change_clothes(obj, by_user=False, outfit_mode=True)
                if _log:
                    _log.info("AI wardrobe apply: clothes:{} -> OK".format(target_id))
                return True
            elif prefix == "hair":
                obj = sp_mod.get_sprite(sp_mod.SP_HAIR, target_id)
                if obj is None:
                    if _log:
                        _log.info("AI wardrobe apply: hair:{} -> NOT FOUND".format(target_id))
                    return False
                if is_unlocked is not None and not is_unlocked(obj):
                    if _log:
                        _log.info("AI wardrobe apply: hair:{} -> LOCKED".format(target_id))
                    return False
                m_chr.change_hair(obj, by_user=False)
                if _log:
                    _log.info("AI wardrobe apply: hair:{} -> OK".format(target_id))
                return True
            elif prefix == "acs":
                obj = sp_mod.get_sprite(sp_mod.SP_ACS, target_id)
                if obj is None:
                    if _log:
                        _log.info("AI wardrobe apply: acs:{} -> NOT FOUND".format(target_id))
                    return False
                if is_unlocked is not None and not is_unlocked(obj):
                    if _log:
                        _log.info("AI wardrobe apply: acs:{} -> LOCKED".format(target_id))
                    return False
                m_chr.wear_acs(obj)
                if _log:
                    _log.info("AI wardrobe apply: acs:{} -> OK".format(target_id))
                return True
            elif prefix == "unwear_acs":
                if _mas_ai_is_protected_acs(target_id):
                    if _log:
                        _log.info("AI wardrobe apply: unwear_acs:{} -> PROTECTED".format(target_id))
                    return False
                obj = sp_mod.get_sprite(sp_mod.SP_ACS, target_id)
                if obj is not None:
                    m_chr.remove_acs(obj)
                    if _log:
                        _log.info("AI wardrobe apply: unwear_acs:{} -> OK".format(target_id))
                    return True
                if _log:
                    _log.info("AI wardrobe apply: unwear_acs:{} -> NOT FOUND".format(target_id))
        except Exception as e:
            if _log:
                try:
                    _log.info(
                        "AI wardrobe apply ({}) FAILED: {}".format(action_str, e)
                    )
                except Exception:
                    pass
        return False

    # --- Перехват подарков (*.gift) для живой AI-реакции без шаблонных диалогов MAS ---
    store._mas_ai_pending_gift_payload = None

    def _mas_ai_classify_grd(grd):
        """Извлекает метаданные одного подарка из GiftReactDetails."""
        c_name = _mas_ai_safe_str(getattr(grd, "c_gift_name", u""), 80)
        label = _mas_ai_safe_str(getattr(grd, "label", u""), 80)
        sp_data = getattr(grd, "sp_data", None)
        kind = "gift"
        sprite_id = u""
        display_name = c_name or label

        if sp_data is not None:
            try:
                sp_obj = sp_data[0] if isinstance(sp_data, (list, tuple)) and len(sp_data) > 0 else sp_data
                if sp_obj is not None:
                    sprite_id = _mas_ai_safe_str(getattr(sp_obj, "name", u""), 80)
                    dn = _mas_ai_safe_str(getattr(sp_obj, "display_name", u""), 80)
                    if dn:
                        display_name = dn
                    sp_type = getattr(sp_obj, "gettype", lambda: None)()
                    sp_mod = getattr(store, "mas_sprites", None)
                    if sp_mod is not None:
                        if sp_type == getattr(sp_mod, "SP_CLOTHES", None):
                            kind = "clothes"
                        elif sp_type == getattr(sp_mod, "SP_HAIR", None):
                            kind = "hair"
                        elif sp_type == getattr(sp_mod, "SP_ACS", None):
                            kind = "acs"
            except Exception:
                pass

        times_before = 0
        try:
            hist = getattr(persistent, "_mas_filereacts_historic", None) or {}
            if hasattr(hist, "itervalues"):
                for _day_map in hist.itervalues():
                    if hasattr(_day_map, "get"):
                        if label and label in _day_map:
                            times_before += int(_day_map.get(label, 0) or 0)
                        elif c_name and c_name in _day_map:
                            times_before += int(_day_map.get(c_name, 0) or 0)
        except Exception:
            times_before = 0

        return {
            "id": c_name.lower(),
            "gift_name": c_name,
            "display_name": display_name,
            "kind": kind,
            "sprite_id": sprite_id,
            "label": label,
            "times_given_before": times_before,
        }

    def _mas_ai_collect_consumables_stock():
        stock = {}
        for _key, _attr in (
            ("coffee", "mas_consumable_coffee"),
            ("hotchocolate", "mas_consumable_hotchocolate"),
            ("christmascookies", "mas_consumable_christmascookies"),
            ("candycane", "mas_consumable_candycane"),
        ):
            obj = getattr(store, _attr, None)
            if obj is None:
                continue
            try:
                stock[_key] = {
                    "enabled": bool(obj.enabled()),
                    "has_serving": bool(obj.hasServing()),
                    "maxed": bool(obj.isMaxedStock()),
                }
            except Exception:
                pass
        return stock

    def _mas_ai_sum_historic(label, gift_key):
        total = 0
        try:
            hist = getattr(persistent, "_mas_filereacts_historic", None) or {}
            if hasattr(hist, "itervalues"):
                for _day_map in hist.itervalues():
                    if hasattr(_day_map, "get"):
                        if label and label in _day_map:
                            total += int(_day_map.get(label, 0) or 0)
                        elif gift_key and gift_key in _day_map:
                            total += int(_day_map.get(gift_key, 0) or 0)
        except Exception:
            pass
        return total

    def _mas_ai_valid_custom_gift_name(gname):
        if not gname:
            return False
        s = gname.strip()
        if len(s) < 2 or len(s) > 48:
            return False
        low = s.lower()
        if low in ("thumbs", "desktop", "config", "readme", "license", "error"):
            return False
        return any(ch.isalpha() for ch in s)

    def _mas_ai_detect_occasion():
        try:
            if hasattr(store, "mas_isMonikaBirthday") and store.mas_isMonikaBirthday():
                return "birthday_monika"
            if hasattr(store, "mas_isD25") and store.mas_isD25():
                return "christmas"
            if hasattr(store, "mas_isF14") and store.mas_isF14():
                return "valentines_day"
        except Exception:
            pass
        return ""

    _MAS_AI_REPEATABLE_GIFTS = set([
        u"coffee", u"hotchocolate", u"fudge", u"candycane", u"christmascookies",
        u"roses", u"chocolates", u"cupcake",
        u"кофе", u"горячий шоколад", u"помадка", u"леденцовые палочки",
        u"рождественское печенье", u"розы", u"шоколадные конфеты", u"кекс",
    ])

    _MAS_AI_RU_GIFT_ALIASES = {
        u"кофе": u"coffee",
        u"горячий шоколад": u"hotchocolate",
        u"помадка": u"fudge",
        u"розы": u"roses",
        u"шоколадные конфеты": u"chocolates",
        u"кекс": u"cupcake",
        u"рождественское печенье": u"christmascookies",
        u"леденцовые палочки": u"candycane",
        u"кольцо обещания": u"promisering",
        u"плюшевый квезаль": u"quetzalplushie",
        u"плюшевый кетцаль": u"quetzalplushie",
    }

    def _mas_ai_prune_reacted_map():
        """Разблокирует повторные подарки в тот же день и удаляет уже исчезнувшие с диска записи."""
        rmap = getattr(persistent, "_mas_filereacts_reacted_map", None)
        if not rmap or not hasattr(rmap, "keys"):
            return
        ds = getattr(store, "mas_docking_station", None)
        for _rk in list(rmap.keys()):
            _low = _mas_ai_safe_str(_rk, 80).lower()
            _pkg = rmap.get(_rk)
            if _low in _MAS_AI_REPEATABLE_GIFTS:
                rmap.pop(_rk, None)
            elif ds is not None and _pkg:
                try:
                    if not ds.checkForPackage(_pkg, False):
                        rmap.pop(_rk, None)
                except Exception:
                    pass

    def _mas_ai_snapshot_today_historic():
        out = {}
        try:
            hist = getattr(persistent, "_mas_filereacts_historic", None) or {}
            today_map = hist.get(datetime.date.today()) if hasattr(hist, "get") else None
            if hasattr(today_map, "iteritems"):
                for _lk, _lv in today_map.iteritems():
                    out[_lk] = int(_lv or 0)
        except Exception:
            pass
        return out

    _EM_AI_INTERCEPTABLE_GIFT_LABELS = set([
        "mas_reaction_gift_generic",
        "mas_reaction_gifts_generic",
        "mas_reaction_gift_coffee",
        "mas_reaction_hotchocolate",
        "mas_reaction_christmascookies",
        "mas_reaction_candycane",
        "mas_reaction_gift_fudge",
    ])

    def _em_is_interceptable_gift_label(lbl):
        s = _mas_ai_safe_str(lbl, 120)
        if not s:
            return False
        if s in _EM_AI_INTERCEPTABLE_GIFT_LABELS:
            return True
        if s.startswith("mas_reaction_sp_"):
            return True
        return False

    def _mas_ai_build_gift_payload(found_map, fallback_labels, pre_today_hist=None):
        """Собирает метаданные подарков и переводит очередь в mas_ai_gift_reaction_flow только для безопасных подарков."""
        fr = getattr(store, "mas_filereacts", None)
        if not fallback_labels or fr is None:
            return fallback_labels
        if not getattr(persistent, "_mas_ai_gift_reactions_enabled", True):
            return fallback_labels

        # Пропускаем в нативный MAS все сюжетные/прогрессионные подарки (noudeck, quetzalplushie,
        # roses, chocolates, thermosmug, candy, promisering) и все сторонние 3rd-party addReaction!
        for _fb_lbl in fallback_labels:
            if not _em_is_interceptable_gift_label(_fb_lbl):
                return fallback_labels

        gifts_meta = []
        post_today_hist = _mas_ai_snapshot_today_historic()
        pre_map = pre_today_hist or {}
        try:
            _merged_map = {}
            if found_map is not None and hasattr(found_map, "iteritems"):
                for _k, _v in found_map.iteritems():
                    _merged_map[_k] = _v
            _reacted = getattr(persistent, "_mas_filereacts_reacted_map", None)
            if not _merged_map and _reacted is not None and hasattr(_reacted, "iteritems"):
                for _k, _v in _reacted.iteritems():
                    _merged_map[_k] = _v

            # Сопоставляем giftname -> (sp_type, sp_name) для спрайтпак-подарков (одежда/волосы/acs)
            _sp_by_gift = {}
            _sp_reacted = getattr(persistent, "_mas_filereacts_sprite_reacted", None)
            if _sp_reacted is not None and hasattr(_sp_reacted, "iteritems"):
                for _sp_key, _sp_gname in _sp_reacted.iteritems():
                    try:
                        _gk = _mas_ai_safe_str(_sp_gname, 80).lower()
                        if _gk and isinstance(_sp_key, (tuple, list)) and len(_sp_key) >= 2:
                            _sp_by_gift[_gk] = (_sp_key[0], _sp_key[1])
                    except Exception:
                        pass

            # Карта известных файловых реакций MAS (fname -> eventlabel string)
            _known_fmap = {}
            try:
                _fmap = getattr(fr, "filereact_map", None) or getattr(fr, "_filereact_map", None)
                if hasattr(_fmap, "iteritems"):
                    for _fk, _fv in _fmap.iteritems():
                        _fv_lbl = getattr(_fv, "eventlabel", None) or _fv
                        _known_fmap[_mas_ai_safe_str(_fk, 80).lower()] = _mas_ai_safe_str(_fv_lbl, 80)
            except Exception:
                pass

            _has_generic_label = ("mas_reaction_gift_generic" in fallback_labels) or ("mas_reaction_gifts_generic" in fallback_labels)
            _bad_labels = set(getattr(fr, "bad_gifts", ()) or ())
            _strict_refusals = bool(getattr(persistent, "_mas_ai_strict_gift_refusals", True))
            _consumables_map = {
                "coffee": ("mas_consumable_coffee", "mas_reaction_gift_coffee", 0.5, 5.0),
                "hotchocolate": ("mas_consumable_hotchocolate", "mas_reaction_hotchocolate", 0.5, 5.0),
                "christmascookies": ("mas_consumable_christmascookies", "mas_reaction_christmascookies", 1.0, 3.0),
                "candycane": ("mas_consumable_candycane", "mas_reaction_candycane", 1.0, 3.0),
            }

            _sp_mod = getattr(store, "mas_sprites", None)
            _gifted_sp = getattr(persistent, "_mas_sprites_json_gifted_sprites", None) or {}

            for c_name, mas_gift in _merged_map.iteritems():
                gname = _mas_ai_safe_str(c_name, 80)
                if not gname:
                    continue
                raw_low = gname.lower()
                gkey = _MAS_AI_RU_GIFT_ALIASES.get(raw_low, raw_low)
                kind = "gift"
                sprite_id = u""
                display_name = gname
                lbl = _known_fmap.get(raw_low, u"") or _known_fmap.get(gkey, u"")
                times_before = _mas_ai_sum_historic(lbl, gkey)
                if lbl and post_today_hist.get(lbl, 0) > pre_map.get(lbl, 0):
                    times_before = max(0, times_before - (post_today_hist[lbl] - pre_map[lbl]))
                status = "accepted"
                stock_state = ""
                aff_suggest = 1.0
                has_sp_data = False
                already_registered = bool(lbl and post_today_hist.get(lbl, 0) > pre_map.get(lbl, 0))

                _sp_pair = _sp_by_gift.get(raw_low)
                if _sp_pair is not None and _sp_mod is not None:
                    has_sp_data = True
                    _sp_type, _sp_name = _sp_pair
                    sprite_id = _mas_ai_safe_str(_sp_name, 80)
                    if _sp_type == getattr(_sp_mod, "SP_CLOTHES", None):
                        kind = "clothes"
                    elif _sp_type == getattr(_sp_mod, "SP_HAIR", None):
                        kind = "hair"
                    elif _sp_type == getattr(_sp_mod, "SP_ACS", None):
                        kind = "acs"
                    try:
                        _sp_obj = _sp_mod.get_sprite(_sp_type, _sp_name)
                        if _sp_obj is not None:
                            _dn = _mas_ai_safe_str(getattr(_sp_obj, "display_name", u""), 80)
                            if _dn:
                                display_name = _dn
                    except Exception:
                        pass
                    try:
                        if _sp_pair in _gifted_sp:
                            times_before = max(1, times_before)
                            status = "repeat_wardrobe"
                            aff_suggest = 0.5
                        else:
                            aff_suggest = 3.0
                    except Exception:
                        pass
                elif gkey in _consumables_map:
                    kind = "consumable"
                    _c_attr, lbl, _rep_aff, _first_aff = _consumables_map[gkey]
                    times_before = _mas_ai_sum_historic(lbl, gkey)
                    if post_today_hist.get(lbl, 0) > pre_map.get(lbl, 0):
                        times_before = max(0, times_before - (post_today_hist[lbl] - pre_map[lbl]))
                        already_registered = True
                    _c_obj = getattr(store, _c_attr, None)
                    if _c_obj is not None:
                        try:
                            if _strict_refusals and _c_obj.isMaxedStock():
                                status = "declined_full_stock"
                                stock_state = "maxed_stock"
                                aff_suggest = 0.0
                            elif _c_obj.enabled() and _c_obj.hasServing():
                                stock_state = "has_stock"
                                aff_suggest = _rep_aff
                            else:
                                stock_state = "empty"
                                aff_suggest = _rep_aff if _c_obj.enabled() else _first_aff
                        except Exception:
                            aff_suggest = _rep_aff
                elif gkey == "fudge":
                    kind = "consumable"
                    lbl = "mas_reaction_fudge"
                    times_before = _mas_ai_sum_historic(lbl, gkey)
                    _f_today = int(pre_map.get(lbl, 0) or 0)
                    if post_today_hist.get(lbl, 0) > pre_map.get(lbl, 0):
                        times_before = max(0, times_before - (post_today_hist[lbl] - pre_map[lbl]))
                        already_registered = True
                    if _strict_refusals and _f_today >= 2:
                        status = "declined_limit"
                        aff_suggest = 0.0
                    elif _f_today == 1:
                        aff_suggest = 1.0
                    else:
                        aff_suggest = 2.0
                elif gkey in ("promisering", "quetzalplushie") or lbl == "mas_reaction_promisering":
                    kind = "sacred"
                    aff_suggest = 2.0
                elif lbl and lbl in _bad_labels:
                    kind = "bad"
                    status = "declined_bad"
                    aff_suggest = 0.0
                elif (not lbl) and _has_generic_label:
                    if not _mas_ai_valid_custom_gift_name(gname):
                        continue
                    kind = "custom_gift"
                    display_name = gname.replace("_", " ").replace("-", " ").strip()
                    aff_suggest = 1.0

                gifts_meta.append({
                    "id": gkey,
                    "raw_key": raw_low,
                    "gift_name": gname,
                    "display_name": display_name,
                    "kind": kind,
                    "sprite_id": sprite_id,
                    "label": lbl,
                    "has_sp_data": has_sp_data,
                    "already_registered": already_registered,
                    "status": status,
                    "stock_state": stock_state,
                    "affection_delta": aff_suggest,
                    "times_given_before": times_before,
                })
        except Exception as _ge:
            try:
                store.mas_submod_utils.submod_log.info(
                    "AI gift hook meta build error: {}".format(_ge)
                )
            except Exception:
                pass

        try:
            store.mas_submod_utils.submod_log.info(
                "AI gift hook: gifts_meta={} fallback_labels={}".format(gifts_meta, fallback_labels)
            )
        except Exception:
            pass

        if not gifts_meta:
            return fallback_labels

        payload_obj = {
            "gifts": gifts_meta,
            "occasion": _mas_ai_detect_occasion(),
            "consumables_stock": _mas_ai_collect_consumables_stock(),
            "fallback_labels": list(fallback_labels),
        }
        store._mas_ai_pending_gift_payload = payload_obj
        persistent._em_pending_gift_payload = payload_obj
        return ["mas_ai_gift_reaction_flow"]

    def _mas_ai_install_gift_hook():
        fr = getattr(store, "mas_filereacts", None)
        if fr is not None and not getattr(fr, "_mas_ai_wrapped", False):
            orig_react = getattr(fr, "react_to_gifts", None)
            if orig_react is not None:
                def _wrapped_react_to_gifts(found_map, connect=True):
                    _pre_hist = _mas_ai_snapshot_today_historic()
                    fallback_labels = orig_react(found_map, connect=connect)
                    return _mas_ai_build_gift_payload(found_map, fallback_labels, pre_today_hist=_pre_hist)

                fr._mas_ai_orig_react_to_gifts = orig_react
                fr.react_to_gifts = _wrapped_react_to_gifts
                fr._mas_ai_wrapped = True

        d25 = getattr(store, "mas_d25_utils", None)
        if d25 is not None and not getattr(d25, "_mas_ai_wrapped", False):
            orig_d25_react = getattr(d25, "react_to_gifts", None)
            if orig_d25_react is not None:
                def _wrapped_d25_react_to_gifts(found_map):
                    _pre_hist = _mas_ai_snapshot_today_historic()
                    fallback_labels = orig_d25_react(found_map)
                    return _mas_ai_build_gift_payload(found_map, fallback_labels, pre_today_hist=_pre_hist)

                d25._mas_ai_orig_react_to_gifts = orig_d25_react
                d25.react_to_gifts = _wrapped_d25_react_to_gifts
                d25._mas_ai_wrapped = True

    try:
        _mas_ai_install_gift_hook()
    except Exception:
        pass

    def mas_ai_sync_gifts_startup_async():
        """Отправляет дельту _mas_filereacts_historic и запасов MAS на /api/gifts/sync-mas при старте."""
        import json as _g_json
        import threading as _g_th
        try:
            import requests as _g_req
        except ImportError:
            _g_req = None
        try:
            import urllib2 as _g_u2
        except ImportError:
            _g_u2 = None

        def _worker():
            try:
                hist_out = {}
                hist_raw = getattr(persistent, "_mas_filereacts_historic", None) or {}
                if hasattr(hist_raw, "iteritems"):
                    for _dt_obj, _lbl_map in hist_raw.iteritems():
                        if not hasattr(_lbl_map, "iteritems"):
                            continue
                        _d_str = _dt_obj.isoformat() if hasattr(_dt_obj, "isoformat") else str(_dt_obj)
                        _clean_map = {}
                        for _lbl, _cnt in _lbl_map.iteritems():
                            try:
                                _c_int = int(_cnt or 0)
                                if _c_int > 0:
                                    _clean_map[_mas_ai_safe_str(_lbl, 80)] = _c_int
                            except Exception:
                                pass
                        if _clean_map:
                            hist_out[_d_str] = _clean_map

                sp_out = []
                _gifted_sp = getattr(persistent, "_mas_sprites_json_gifted_sprites", None) or {}
                if hasattr(_gifted_sp, "__iter__"):
                    for _pair in _gifted_sp:
                        if isinstance(_pair, (tuple, list)) and len(_pair) >= 2:
                            sp_out.append({"kind": str(_pair[0]), "sprite_id": str(_pair[1])})

                payload = {
                    "historic_by_date": hist_out,
                    "gifted_sprites": sp_out,
                    "consumables_stock": _mas_ai_collect_consumables_stock(),
                }
                base_fn = getattr(store, "mas_ai_backend_base_url", None)
                base_url = base_fn() if base_fn else getattr(persistent, "_mas_ai_backend_url", "http://127.0.0.1:23333")
                url = base_url.rstrip("/") + "/api/gifts/sync-mas"
                headers = {"Content-Type": "application/json; charset=utf-8", "User-Agent": "MAS-MonikaAI/1.0"}
                auth_fn = getattr(store, "mas_ai_api_authorization", None)
                if auth_fn:
                    tok = auth_fn(base_url)
                    if tok:
                        headers["Authorization"] = tok
                body = _g_json.dumps(payload).encode("utf-8")
                if _g_req is not None:
                    r = _g_req.post(url, data=body, headers=headers, timeout=6.0, allow_redirects=False)
                    r.close()
                elif _g_u2 is not None:
                    req = _g_u2.Request(url, data=body, headers=headers)
                    open_fn = getattr(store, "mas_ai_urlopen_no_redirect", None)
                    h = open_fn(req, timeout=6.0) if open_fn else _g_u2.urlopen(req, timeout=6.0)
                    h.close()
            except Exception:
                pass

        t = _g_th.Thread(target=_worker)
        t.daemon = True
        t.start()

    @store.mas_submod_utils.functionplugin("ch30_preloop", priority=-35)
    def _mas_ai_gifts_preloop_sync():
        try:
            mas_ai_sync_gifts_startup_async()
        except Exception:
            pass


label mas_ai_autonomous_wardrobe_change(wardrobe_actions):
    python:
        _valid_actions = [a for a in (wardrobe_actions or []) if isinstance(a, basestring) and ":" in a]
    if not _valid_actions:
        return

    call mas_transition_to_emptydesk
    python:
        renpy.pause(0.8, hard=True)
        _ring_obj = getattr(store, "mas_acs_promisering", None)
        _m_chr = getattr(store, "monika_chr", None)
        _had_ring = False
        try:
            if _m_chr is not None and _ring_obj is not None:
                _had_ring = bool(
                    _m_chr.is_wearing_acs(_ring_obj)
                    or getattr(persistent, "_mas_acs_enable_promisering", False)
                )
        except Exception:
            _had_ring = False

        _applied_any = False
        for _w_act in _valid_actions:
            if mas_ai_apply_single_wardrobe_action(_w_act):
                _applied_any = True

        # Защита кольца обещания: change_clothes(outfit_mode=True) в MAS может сбросить acs
        if _had_ring and _m_chr is not None and _ring_obj is not None:
            try:
                if not _m_chr.is_wearing_acs(_ring_obj):
                    _m_chr.wear_acs(_ring_obj)
            except Exception:
                pass

        if _applied_any:
            mas_ai_mark_daily_wardrobe_done(update_ts=True)
        renpy.pause(1.2, hard=True)
    call mas_transition_from_emptydesk("monika 1eua")
    return


label mas_ai_gift_reaction_flow:
    python:
        _gift_payload = getattr(store, "_mas_ai_pending_gift_payload", None) or getattr(persistent, "_em_pending_gift_payload", None)
        store._mas_ai_pending_gift_payload = None
        persistent._em_pending_gift_payload = None

    if not _gift_payload or not _gift_payload.get("gifts"):
        if renpy.has_label("mas_reaction_end"):
            call mas_reaction_end
        return

    if hasattr(store, "mas_ai_set_dialogue_active"):
        $ store.mas_ai_set_dialogue_active(True, source="player")

    python:
        _gifts_list = _gift_payload.get("gifts", [])
        _fallback_labels = _gift_payload.get("fallback_labels", [])
        _gift_names = u", ".join([g.get("display_name") or g.get("gift_name") or em_t(u"wg.default_gift", u"подарок") for g in _gifts_list])
        _gift_prompt = em_t(u"wg.gift_prompt", u"[Игрок подарил Монике: {names}]").format(names=_gift_names)
        _gift_ctx_override = {
            "gift_event": {
                "gifts": _gifts_list,
                "occasion": _gift_payload.get("occasion", ""),
                "consumables_stock": _gift_payload.get("consumables_stock", {}),
            }
        }

        _gift_result = mas_ai_call_with_thinking(
            _mas_ai_post_chat_worker,
            _gift_prompt,
            None,
            _gift_ctx_override,
        )

    if not _gift_result or not _gift_result.get("response"):
        # Безопасный fallback на нативные реакции MAS при недоступности бэкенда
        # Важно: вызывать метки через нативный `call expression`, а не `renpy.call()` в Python-цикле
        python:
            _fb_queue = [lbl for lbl in (_fallback_labels or []) if lbl and renpy.has_label(lbl)]
        while _fb_queue:
            $ _fb_lbl = _fb_queue.pop(0)
            call expression _fb_lbl
        if hasattr(store, "mas_ai_set_dialogue_active"):
            $ store.mas_ai_set_dialogue_active(False)
        return

    python:
        _g_boxes = mas_ai_flatten_dialogue_boxes(
            _gift_result.get("segments", []),
            fallback_text=_gift_result.get("response", u""),
            fallback_exp=_gift_result.get("expression", "1hub"),
        )
        _g_actions = _gift_result.get("actions", [])
        _g_wardrobe_actions = [
            a for a in _g_actions
            if isinstance(a, basestring) and a.split(":", 1)[0] in ("clothes", "hair", "acs", "unwear_acs")
        ]

    # 1. Сначала живая AI-реакция Моники на подарок
    $ mas_ai_speak_boxes(_g_boxes)

    # 2. Разблокируем все подаренные спрайтпак-вещи (clothes/hair/acs) ДО переодевания
    python:
        _unlocked_sprites = 0
        try:
            _sp_reacted_map = getattr(persistent, "_mas_filereacts_sprite_reacted", None)
            _guard = 0
            while _sp_reacted_map and len(_sp_reacted_map) > 0 and _guard < 32:
                _guard += 1
                _sp_data = store.mas_getSpriteObjInfo()
                if _sp_data and _sp_data[0] is not None:
                    store.mas_finishSpriteObjInfo(_sp_data, unlock_sel=True)
                    _unlocked_sprites += 1
                else:
                    break
        except Exception as _ue:
            try:
                store.mas_submod_utils.submod_log.info(
                    "AI gift sprite unlock error: {}".format(_ue)
                )
            except Exception:
                pass

    # 3. Если Моника решила примерить подаренную вещь — автономно переодеваемся
    if _g_wardrobe_actions:
        call mas_ai_autonomous_wardrobe_change(_g_wardrobe_actions)

    # 4. После ответа LLM: обновляем запасы расходников, регистрируем расходники,
    #    начисляем честную привязанность (кап 3 / 9), удаляем обработанные/отклонённые .gift
    python:
        try:
            _total_aff_req = 0.0
            for _g in _gifts_list:
                _st = _g.get("status", "accepted")
                _gk = (_g.get("id") or "").lower()
                _lbl = _g.get("label") or ""
                if _st == "accepted":
                    _total_aff_req += float(_g.get("affection_delta") or 1.0)
                    # Пополнение родных расходников MAS
                    _cons_attr = {
                        "coffee": "mas_consumable_coffee",
                        "hotchocolate": "mas_consumable_hotchocolate",
                        "christmascookies": "mas_consumable_christmascookies",
                        "candycane": "mas_consumable_candycane",
                    }.get(_gk)
                    if _cons_attr:
                        _c_obj = getattr(store, _cons_attr, None)
                        if _c_obj is not None:
                            try:
                                _is_o31 = bool(hasattr(store, "mas_isO31") and store.mas_isO31())
                                _cons_cls = getattr(store, "MASConsumable", None)
                                _cur_drink = _cons_cls._getCurrentDrink() if (_cons_cls is not None and hasattr(_cons_cls, "_getCurrentDrink")) else None
                                _season_ok = True
                                if _gk == "hotchocolate":
                                    _season_ok = bool(hasattr(store, "mas_isWinter") and store.mas_isWinter())
                                _time_ok = bool(_c_obj.isConsTime()) if hasattr(_c_obj, "isConsTime") else True
                                if (not _is_o31) and _season_ok and _time_ok and (_cur_drink is None) and hasattr(_c_obj, "prepare") and not _c_obj.enabled():
                                    _c_obj.prepare()
                                if hasattr(_c_obj, "enable"):
                                    _c_obj.enable()
                                if hasattr(_c_obj, "restock"):
                                    _c_obj.restock()
                            except Exception:
                                pass
                    # Регистрация в _mas_filereacts_historic строго для не-спрайтпак подарков и если orig_react ещё не учёл их
                    if (not _g.get("has_sp_data")) and (not _g.get("already_registered")) and _lbl and hasattr(store, "mas_receivedGift"):
                        try:
                            store.mas_receivedGift(_lbl)
                        except Exception:
                            pass
                elif _st == "repeat_wardrobe":
                    _total_aff_req += 0.5

            if _total_aff_req > 0.0:
                if hasattr(store, "mas_giftCapGainAff"):
                    store.mas_giftCapGainAff(_total_aff_req)
                elif hasattr(store, "mas_gainAffection"):
                    _cap = 9.0 if (hasattr(store, "mas_isSpecialDay") and store.mas_isSpecialDay()) else 3.0
                    _today = datetime.date.today()
                    if getattr(persistent, "_mas_filereacts_last_aff_gained_reset_date", None) != _today:
                        persistent._mas_filereacts_last_aff_gained_reset_date = _today
                        persistent._mas_filereacts_gift_aff_gained = 0.0
                    _already = float(getattr(persistent, "_mas_filereacts_gift_aff_gained", 0.0) or 0.0)
                    _gain = min(_total_aff_req, max(0.0, _cap - _already))
                    if _gain > 0.0:
                        store.mas_gainAffection(_gain, bypass=False)
                        persistent._mas_filereacts_gift_aff_gained = _already + _gain
        except Exception:
            pass

        # Удаляем ТОЛЬКО принятые .gift-файлы (отклонённые НЕ удаляем!)
        _deleted_gifts = []
        try:
            _fr = getattr(store, "mas_filereacts", None)
            _rmap = getattr(persistent, "_mas_filereacts_reacted_map", None)
            if _fr is not None:
                for _g in _gifts_list:
                    _st = _g.get("status", "accepted")
                    if _st not in ("accepted", "repeat_wardrobe"):
                        continue
                    _gn = _g.get("gift_name") or _g.get("raw_key") or _g.get("id")
                    if not _gn:
                        continue
                    try:
                        _fr.delete_file(_gn)
                    except Exception:
                        pass
                    try:
                        _fr.th_delete_file(_gn)
                    except Exception:
                        pass
                    if _rmap is not None and hasattr(_rmap, "pop"):
                        _rmap.pop(_g.get("raw_key") or "", None)
                        _rmap.pop(_g.get("gift_name") or "", None)
                        _rmap.pop((_g.get("gift_name") or "").lower(), None)
                    _deleted_gifts.append(_mas_ai_safe_str(_gn, 80))
        except Exception as _de:
            try:
                store.mas_submod_utils.submod_log.info(
                    u"AI gift delete error: {}".format(_de)
                )
            except Exception:
                pass

        try:
            store.mas_submod_utils.submod_log.info(
                u"AI gift flow finished: unlocked={} deleted={} wardrobe_actions={}".format(
                    _unlocked_sprites, _deleted_gifts, _g_wardrobe_actions
                )
            )
        except Exception:
            pass

    if renpy.has_label("mas_reaction_end"):
        call mas_reaction_end
    if hasattr(store, "mas_ai_set_dialogue_active"):
        $ store.mas_ai_set_dialogue_active(False)
    return


init 10 python:
    @store.mas_submod_utils.functionplugin("ch30_preloop", priority=-40)
    def mas_ai_startup_auto_wardrobe():
        """
        Автоматический подбор образа при входе в игру (до появления Моники в Spaceroom).
        Уважает persistent._mas_force_clothes, monika_chr.lock_clothes, праздники и привязанность.
        """
        if not getattr(persistent, "_mas_ai_autonomous_wardrobe", True):
            return
        try:
            if hasattr(store, "mas_isMoniNormal") and not store.mas_isMoniNormal(higher=True):
                return
            if bool(getattr(persistent, "_mas_force_clothes", False)):
                return
            _m_chr_check = getattr(store, "monika_chr", None)
            if _m_chr_check is not None and bool(getattr(_m_chr_check, "lock_clothes", False)):
                return
            for _hol_fn_name in ("mas_isSpecialDay", "mas_isO31", "mas_isD25", "mas_isF14", "mas_isMonikaBirthday", "mas_isplayer_bday"):
                _hol_fn = getattr(store, _hol_fn_name, None)
                if callable(_hol_fn) and _hol_fn():
                    return
            slot_name, slot_key = mas_ai_get_current_outfit_slot()
            prev_slot = getattr(persistent, "_mas_ai_last_daily_outfit_slot", "") or ""
            should_change = (slot_key != prev_slot) or mas_ai_wardrobe_cooldown_ready()
            if not should_change:
                return

            actions = mas_ai_pick_outfit_for_slot(slot_name)
            if not actions:
                mas_ai_mark_daily_wardrobe_done(update_ts=False)
                return

            _ring_obj = getattr(store, "mas_acs_promisering", None)
            _m_chr = getattr(store, "monika_chr", None)
            _had_ring = False
            try:
                if _m_chr is not None and _ring_obj is not None:
                    _had_ring = bool(
                        _m_chr.is_wearing_acs(_ring_obj)
                        or getattr(persistent, "_mas_acs_enable_promisering", False)
                    )
            except Exception:
                _had_ring = False

            applied = False
            for act in actions:
                if mas_ai_apply_single_wardrobe_action(act):
                    applied = True

            if _had_ring and _m_chr is not None and _ring_obj is not None:
                try:
                    if not _m_chr.is_wearing_acs(_ring_obj):
                        _m_chr.wear_acs(_ring_obj)
                except Exception:
                    pass

            if applied:
                mas_ai_mark_daily_wardrobe_done(update_ts=True)
                try:
                    store.mas_submod_utils.submod_log.info(
                        "AI startup auto-wardrobe: slot={} -> applied {}".format(slot_key, actions)
                    )
                except Exception:
                    pass
            else:
                mas_ai_mark_daily_wardrobe_done(update_ts=False)
        except Exception as e:
            try:
                store.mas_submod_utils.submod_log.info(
                    "AI startup auto-wardrobe failed: {}".format(e)
                )
            except Exception:
                pass


init 5 python:
    addEvent(
        Event(
            persistent.event_database,
            eventlabel="monika_ai_auto_wardrobe_event",
            pool=False,
            random=False,
            unlocked=False,
            rules={"no_unlock": None},
        ),
        restartBlacklist=True,
    )


label monika_ai_auto_wardrobe_event:
    if hasattr(store, "mas_ai_set_dialogue_active"):
        $ store.mas_ai_set_dialogue_active(True, source="proactive")
    python:
        _aw_slot_name, _aw_slot_key = mas_ai_get_current_outfit_slot()
        _aw_actions = []
        _aw_segments = []
        _aw_text = u""
        _aw_expr = "1eua"

        try:
            _proactive_fn = getattr(store, "mas_ai_get_proactive_thought", None)
            if _proactive_fn is not None:
                _aw_res = _proactive_fn()
                if _aw_res is not None and hasattr(_aw_res, "get") and (_aw_res.get("response") or _aw_res.get("text")):
                    _aw_segments = _aw_res.get("segments") or []
                    _aw_text = _aw_res.get("response") or _aw_res.get("text") or u""
                    _aw_expr = _aw_res.get("expression") or "1eua"
                    for _a in (_aw_res.get("actions") or []):
                        if isinstance(_a, basestring) and _a.split(":", 1)[0] in ("clothes", "hair", "acs", "unwear_acs"):
                            _aw_actions.append(_a)
        except Exception:
            pass

        if not _aw_actions:
            _aw_actions = mas_ai_pick_outfit_for_slot(_aw_slot_name)

        if not _aw_actions:
            # Нет других разблокированных нарядов — закрываем слот, чтобы не зацикливаться
            mas_ai_mark_daily_wardrobe_done(update_ts=False)

    if not _aw_actions:
        if hasattr(store, "mas_ai_set_dialogue_active"):
            $ store.mas_ai_set_dialogue_active(False)
        return

    if _aw_segments or _aw_text:
        python:
            _aw_boxes = []
            _flat_fn = getattr(store, "mas_ai_flatten_dialogue_boxes", None)
            _speak_fn = getattr(store, "mas_ai_speak_boxes", None)
            if _flat_fn is not None:
                try:
                    _aw_boxes = _flat_fn(
                        _aw_segments,
                        fallback_text=_aw_text,
                        fallback_exp=_aw_expr,
                    )
                except Exception:
                    _aw_boxes = []
        if _aw_boxes and _speak_fn is not None:
            $ _speak_fn(_aw_boxes)
        elif _aw_text:
            python:
                _prep_fn = getattr(store, "mas_ai_prepare_for_renpy", None)
                _aw_safe_text = _prep_fn(_aw_text) if _prep_fn is not None else _aw_text.replace(u"[", u"[[").replace(u"{", u"{{")
            $ renpy.show("monika {}".format(_aw_expr))
            $ renpy.say(m, _aw_safe_text)
    else:
        python:
            _aw_fallback_lines = {
                "morning": em_t(u"wg.aw_morning", u"Уже утро~ Пожалуй, переоденусь во что-нибудь свежее на начало дня, секундочку!"),
                "day": em_t(u"wg.aw_day", u"День в самом разгаре — хочу немного освежить образ, подожди минутку~"),
                "evening": em_t(u"wg.aw_evening", u"Уже вечер~ Переоденусь во что-нибудь более уютное, сейчас вернусь!"),
                "night": em_t(u"wg.aw_night", u"Уже поздно~ Переоденусь во что-нибудь домашнее и удобное на ночь, секундочку!"),
            }
            _aw_line = _aw_fallback_lines.get(_aw_slot_name, em_t(u"wg.aw_default", u"Хочу немного сменить образ под время суток, секундочку~"))
        m 1eua "[_aw_line]"

    call mas_ai_autonomous_wardrobe_change(_aw_actions)
    python:
        # Гарантируем закрытие слота, даже если конкретный спрайт не применился
        mas_ai_mark_daily_wardrobe_done(update_ts=False)
        if hasattr(store, "mas_ai_set_dialogue_active"):
            try:
                store.mas_ai_set_dialogue_active(False)
            except Exception:
                pass
    return
