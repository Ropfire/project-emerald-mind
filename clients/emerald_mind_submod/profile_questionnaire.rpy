# -*- coding: utf-8 -*-
# Project Emerald Mind - Deep MAS Save Reader (Read-Only) & Adaptive 6-Section Questionnaire
# Strictly Python 2.7.10 / Ren'Py 6.99 compatible (UTF-8 without BOM).

init 1010 python:
    import datetime as _prof_dt
    import hashlib as _prof_hash
    import json as _prof_json
    import math as _prof_math
    import os as _prof_os
    import threading as _prof_th
    import time as _prof_time

    try:
        import requests as _prof_req
    except ImportError:
        _prof_req = None

    try:
        import urllib as _prof_urllib
    except ImportError:
        _prof_urllib = None

    try:
        import urllib2 as _prof_u2
    except ImportError:
        _prof_u2 = None

    try:
        import em_runtime as _prof_rt
    except ImportError:
        _prof_rt = None

    _em_last_save_sha256 = None
    _em_last_save_sync_ts = 0.0

    def _em_prof_get_sync_lock():
        global _prof_rt
        if _prof_rt is None:
            try:
                import em_runtime as _prof_rt
            except ImportError:
                return None
        return _prof_rt.get_lock("prof_save_sync")

    def _em_prof_to_u(raw_val):
        if raw_val is None:
            return u""
        return raw_val if isinstance(raw_val, unicode) else unicode(str(raw_val), "utf-8", "ignore")

    def _em_prof_http_nonblocking(method, path, payload=None, timeout=4.0):
        fn = getattr(store, "mas_ai_call_with_thinking", None)
        if callable(fn):
            try:
                return fn(lambda: _em_prof_http(method, path, payload=payload, timeout=timeout))
            except Exception:
                pass
        return _em_prof_http(method, path, payload=payload, timeout=timeout)

    def _em_prof_is_mapping(val):
        return val is not None and hasattr(val, "get") and hasattr(val, "items")

    def _em_prof_safe_int(val, default=0, key=None):
        if val is None or isinstance(val, bool):
            return default
        if _em_prof_is_mapping(val):
            if key is not None:
                try:
                    if key in val:
                        return _em_prof_safe_int(val.get(key, default), default)
                except Exception:
                    return default
            return default
        if isinstance(val, (int, long)):
            return int(val)
        if isinstance(val, float):
            if _prof_math.isnan(val) or _prof_math.isinf(val):
                return default
            try:
                return int(val)
            except (ValueError, OverflowError, TypeError):
                return default
        if isinstance(val, basestring):
            try:
                return int(val.strip())
            except (ValueError, TypeError):
                return default
        try:
            return int(val)
        except Exception:
            return default

    def _em_prof_safe_float(val, default=0.0):
        if val is None or isinstance(val, bool):
            return default
        if _em_prof_is_mapping(val):
            return default
        if isinstance(val, (int, long, float)):
            try:
                fval = float(val)
            except Exception:
                return default
            if _prof_math.isnan(fval) or _prof_math.isinf(fval):
                return default
            return fval
        if isinstance(val, basestring):
            try:
                fval = float(val.strip())
            except (ValueError, TypeError):
                return default
            if _prof_math.isnan(fval) or _prof_math.isinf(fval):
                return default
            return fval
        try:
            fval = float(val)
        except Exception:
            return default
        if _prof_math.isnan(fval) or _prof_math.isinf(fval):
            return default
        return fval

    def _em_prof_iso_or_none(val):
        if val is None or isinstance(val, bool):
            return None
        if isinstance(val, (_prof_dt.datetime, _prof_dt.date)):
            try:
                iso = val.isoformat()
                return iso if isinstance(iso, unicode) else unicode(str(iso), "utf-8", "ignore")
            except Exception:
                return None
        if isinstance(val, basestring):
            txt = val if isinstance(val, unicode) else val.decode("utf-8", "ignore")
            txt = txt.strip()
            return txt if txt else None
        return None

    def _em_prof_timedelta_to_seconds(val):
        if val is None or isinstance(val, bool):
            return 0.0
        if isinstance(val, _prof_dt.timedelta) or hasattr(val, "total_seconds"):
            try:
                sec = float(val.total_seconds())
                if _prof_math.isnan(sec) or _prof_math.isinf(sec) or sec < 0.0:
                    return 0.0
                return sec
            except Exception:
                return 0.0
        if _em_prof_is_mapping(val):
            try:
                if "total_seconds" in val:
                    sec = _em_prof_safe_float(val.get("total_seconds", 0.0), 0.0)
                    return sec if sec >= 0.0 else 0.0
                if "seconds" in val:
                    sec = _em_prof_safe_float(val.get("seconds", 0.0), 0.0)
                    return sec if sec >= 0.0 else 0.0
                if "hours" in val:
                    hrs = _em_prof_safe_float(val.get("hours", 0.0), 0.0)
                    return (hrs * 3600.0) if hrs >= 0.0 else 0.0
            except Exception:
                return 0.0
            return 0.0
        if isinstance(val, (int, long, float, basestring)):
            sec = _em_prof_safe_float(val, 0.0)
            return sec if sec >= 0.0 else 0.0
        return 0.0

    def _em_prof_aff_tier(aff):
        """Map numeric MAS affection to canonical 8-tier name (BROKEN..ENAMORED->LOVE)."""
        val = _em_prof_safe_float(aff, 0.0)
        if val <= -100.0:
            return u"BROKEN"
        if val <= -75.0:
            return u"DISTRESSED"
        if val <= -30.0:
            return u"UPSET"
        if val < 50.0:
            return u"NORMAL"
        if val < 100.0:
            return u"HAPPY"
        if val < 400.0:
            return u"AFFECTIONATE"
        if val < 1000.0:
            return u"ENAMORED"
        return u"LOVE"

    def _em_prof_collect_affection():
        """Read current MAS affection via store._mas_getAffection with fallback to store.mas_affection._get_aff."""
        candidates = []
        primary_fn = getattr(store, "_mas_getAffection", None)
        if primary_fn is not None and callable(primary_fn):
            candidates.append(primary_fn)
        aff_mod = getattr(store, "mas_affection", None)
        if aff_mod is not None:
            fallback_fn = getattr(aff_mod, "_get_aff", None)
            if fallback_fn is not None and callable(fallback_fn):
                candidates.append(fallback_fn)
        for fn in candidates:
            try:
                raw_aff = fn()
                if raw_aff is None or isinstance(raw_aff, bool):
                    continue
                cand_aff = float(raw_aff)
                if not (_prof_math.isnan(cand_aff) or _prof_math.isinf(cand_aff)):
                    return cand_aff
            except Exception:
                continue
        return 0.0

    def _em_prof_collect_playtime_hours():
        """Safely compute total MAS playtime in hours from persistent.sessions + current session length."""
        base_raw = None
        try:
            sess_obj = getattr(persistent, "sessions", None)
            if _em_prof_is_mapping(sess_obj):
                base_raw = sess_obj.get("total_playtime", None)
        except Exception:
            base_raw = None

        if base_raw is None:
            try:
                tp_fn = getattr(store, "mas_getTotalPlaytime", None)
                if tp_fn is not None and callable(tp_fn):
                    base_raw = tp_fn()
            except Exception:
                base_raw = None

        base_sec = _em_prof_timedelta_to_seconds(base_raw)

        cur_sec = 0.0
        try:
            slen_fn = getattr(store, "mas_getSessionLength", None)
            if slen_fn is not None and callable(slen_fn):
                cur_sec = _em_prof_timedelta_to_seconds(slen_fn())
        except Exception:
            cur_sec = 0.0

        total_hours = (base_sec + cur_sec) / 3600.0
        if _prof_math.isnan(total_hours) or _prof_math.isinf(total_hours) or total_hours < 0.0:
            return 0.0
        return round(total_hours, 4)

    def _em_prof_log(msg):
        try:
            u_msg = msg if isinstance(msg, unicode) else unicode(str(msg), "utf-8", "ignore")
            store.mas_submod_utils.submod_log.info(u"[EmeraldMind SaveSync] " + u_msg)
        except Exception:
            pass

    def _em_prof_to_jsonable(val, depth=0):
        if depth > 3:
            return None
        if val is None or isinstance(val, (bool, int, long, float)):
            return val
        if isinstance(val, unicode):
            return val
        if isinstance(val, str):
            try:
                return val.decode("utf-8", "ignore")
            except Exception:
                return repr(val)
        if isinstance(val, (_prof_dt.datetime, _prof_dt.date)):
            try:
                return val.isoformat()
            except Exception:
                return unicode(val)
        if _em_prof_is_mapping(val):
            out = {}
            for k, v in list(val.items())[:120]:
                ks = _em_prof_to_jsonable(k, depth + 1)
                vs = _em_prof_to_jsonable(v, depth + 1)
                if ks is not None and vs is not None:
                    out[unicode(ks)] = vs
            return out
        if isinstance(val, (list, tuple, set)) or (hasattr(val, "__iter__") and not isinstance(val, basestring)):
            out = []
            for item in list(val)[:80]:
                conv = _em_prof_to_jsonable(item, depth + 1)
                if conv is not None:
                    out.append(conv)
            return out
        return None

    def _em_prof_backend_base():
        base_fn = getattr(store, "mas_ai_backend_base_url", None)
        if base_fn is not None:
            try:
                return base_fn().rstrip("/")
            except Exception:
                pass
        return str(getattr(persistent, "_mas_ai_backend_url", "http://127.0.0.1:23333")).rstrip("/")

    def _em_prof_http(method, path, payload=None, timeout=4.0):
        base_url = _em_prof_backend_base()
        url = base_url + path
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "MAS-EmeraldMind/1.0",
        }
        auth_fn = getattr(store, "mas_ai_api_authorization", None)
        if auth_fn is not None:
            try:
                tok = auth_fn(base_url)
                if tok:
                    headers["Authorization"] = tok
            except Exception:
                pass

        body = None
        if payload is not None:
            body = _prof_json.dumps(payload, ensure_ascii=False).encode("utf-8")

        try:
            if _prof_req is not None:
                if method == "GET":
                    resp = _prof_req.get(url, headers=headers, timeout=timeout, allow_redirects=False)
                else:
                    resp = _prof_req.post(url, data=body, headers=headers, timeout=timeout, allow_redirects=False)
                code = int(getattr(resp, "status_code", 0) or 0)
                txt = getattr(resp, "text", u"")
                resp.close()
                if 200 <= code < 300 and txt:
                    return _prof_json.loads(txt)
                _em_prof_log("HTTP %s %s -> status=%s" % (method, path, code))
                return None
            if _prof_u2 is not None:
                req = _prof_u2.Request(url, data=body, headers=headers)
                open_fn = getattr(store, "mas_ai_urlopen_no_redirect", None)
                h = open_fn(req, timeout=timeout) if open_fn else _prof_u2.urlopen(req, timeout=timeout)
                raw = h.read()
                h.close()
                if raw:
                    return _prof_json.loads(raw.decode("utf-8", "ignore"))
        except Exception as exc:
            _em_prof_log("HTTP %s %s failed: %r" % (method, path, exc))
            return None
        return None

    def mas_em_collect_deep_save():
        """100% read-only collection of all 7 layers of MAS persistent save."""
        pm_flags = {}
        try:
            for attr in dir(persistent):
                if attr.startswith("_mas_pm_"):
                    raw_val = getattr(persistent, attr, None)
                    jval = _em_prof_to_jsonable(raw_val)
                    if jval is not None:
                        pm_flags[attr] = jval
        except Exception:
            pass

        aff = _em_prof_collect_affection()
        aff_tier = _em_prof_aff_tier(aff)
        playtime_hours = _em_prof_collect_playtime_hours()

        sessions_cnt = 0
        first_session_iso = None
        last_session_end_iso = None
        try:
            sess_obj = getattr(persistent, "sessions", None)
            if _em_prof_is_mapping(sess_obj):
                has_total = False
                try:
                    has_total = "total_sessions" in sess_obj
                except Exception:
                    has_total = False
                if has_total:
                    sessions_cnt = _em_prof_safe_int(sess_obj.get("total_sessions", 0), 0)
                else:
                    sessions_cnt = len(sess_obj)
                first_session_iso = _em_prof_iso_or_none(sess_obj.get("first_session", None))
                last_session_end_iso = _em_prof_iso_or_none(sess_obj.get("last_session_end", None))
            elif isinstance(sess_obj, (int, long)) and not isinstance(sess_obj, bool):
                sessions_cnt = _em_prof_safe_int(sess_obj, 0)
        except Exception:
            sessions_cnt = 0
            first_session_iso = None
            last_session_end_iso = None

        relationship = {
            "playername": _em_prof_to_jsonable(getattr(persistent, "playername", None)),
            "player_nicknames": _em_prof_to_jsonable(getattr(persistent, "_mas_player_nicknames", None)) or [],
            "gender": _em_prof_to_jsonable(getattr(persistent, "gender", None)),
            "player_bday": _em_prof_to_jsonable(getattr(persistent, "_mas_player_bday", None)),
            "monika_nickname": _em_prof_to_jsonable(getattr(persistent, "_mas_monika_nickname", None)),
            "first_load": _em_prof_to_jsonable(getattr(persistent, "first_load", None)),
            "first_session": first_session_iso,
            "last_session_end": last_session_end_iso,
            "sessions": sessions_cnt,
            "total_playtime_hours": playtime_hours,
            "affection": aff,
            "mas_aff_tier": aff_tier,
            "first_kiss": _em_prof_to_jsonable(getattr(persistent, "_mas_first_kiss", None)),
            "promisering": bool(getattr(persistent, "_mas_acs_enable_promisering", False)),
            "sensitive_mode": bool(getattr(persistent, "_mas_sensitive_mode", False)),
        }

        topics_list = []
        ev_db = getattr(store, "mas_all_ev_db", None) or {}
        if _em_prof_is_mapping(ev_db):
            for lbl, ev in list(ev_db.items()):
                try:
                    shown_cnt = _em_prof_safe_int(getattr(ev, "shown_count", 0), 0)
                    last_seen_raw = getattr(ev, "last_seen", None)
                    last_seen_iso = _em_prof_to_jsonable(last_seen_raw)
                    cat = getattr(ev, "category", None)
                    cat_s = unicode(cat[0]) if isinstance(cat, (list, tuple)) and cat else _em_prof_to_jsonable(cat) or u"mas"
                    topics_list.append({
                        "label": _em_prof_to_jsonable(lbl),
                        "prompt": _em_prof_to_jsonable(getattr(ev, "prompt", None)) or u"",
                        "category": cat_s,
                        "shown_count": shown_cnt,
                        "last_seen": last_seen_iso,
                        "unlocked": bool(getattr(ev, "unlocked", False)),
                        "random": bool(getattr(ev, "random", False)),
                    })
                except Exception:
                    continue

        unlocked_acs = []
        try:
            for attr in dir(persistent):
                if attr.startswith("_mas_acs_") and bool(getattr(persistent, attr, False)):
                    unlocked_acs.append(attr)
        except Exception:
            pass

        wardrobe = {
            "clothes": _em_prof_to_jsonable(getattr(persistent, "_mas_monika_clothes", None)),
            "hair": _em_prof_to_jsonable(getattr(persistent, "_mas_monika_hair", None)),
            "likes_hairdown": _em_prof_to_jsonable(getattr(persistent, "_mas_likes_hairdown", None)),
            "background": _em_prof_to_jsonable(getattr(persistent, "_mas_current_background", None)),
            "unlocked_acs": unlocked_acs[:120],
            "filereacts_historic": _em_prof_to_jsonable(getattr(persistent, "_mas_filereacts_historic", None)) or {},
            "consumables": _em_prof_to_jsonable(getattr(persistent, "_mas_consumable_map", None)) or {},
        }

        ever_won = getattr(persistent, "_mas_ever_won", None) or {}
        hangman_ev = ev_db.get("game_hangman") if _em_prof_is_mapping(ev_db) else None
        games = {
            "chess": _em_prof_to_jsonable(getattr(persistent, "_mas_chess_stats", None)) or {},
            "chess_difficulty": _em_prof_to_jsonable(getattr(persistent, "_mas_chess_difficulty", None)),
            "nou_wins": _em_prof_safe_int(getattr(persistent, "_mas_game_nou_wins", 0), 0, key="Player"),
            "nou_points": _em_prof_safe_int(getattr(persistent, "_mas_game_nou_points", 0), 0, key="Player"),
            "hangman_ever_won": bool(ever_won.get("hangman", False)) if _em_prof_is_mapping(ever_won) else False,
            "hangman_shown_count": _em_prof_safe_int(getattr(hangman_ev, "shown_count", 0), 0) if hangman_ev is not None else 0,
        }

        calendar_items = []
        try:
            cal_obj = getattr(store, "mas_calendar", None)
            cal_db = getattr(cal_obj, "calendar_database", None) if cal_obj is not None else None
            if cal_db is None:
                mcal_path = _prof_os.path.join(getattr(config, "savedir", ""), "db.mcal")
                if mcal_path and _prof_os.path.isfile(mcal_path):
                    with open(mcal_path, "rb") as mfh:
                        cal_db = _prof_json.loads(mfh.read().decode("utf-8", "ignore"))
            if _em_prof_is_mapping(cal_db):
                for ck, cv in list(cal_db.items())[:100]:
                    jck = _em_prof_to_jsonable(ck)
                    jcv = _em_prof_to_jsonable(cv)
                    if jck is not None:
                        calendar_items.append({"key": jck, "value": jcv})
        except Exception:
            pass

        submods = []
        try:
            sm_map = getattr(store.mas_submod_utils, "submod_map", None) or {}
            if _em_prof_is_mapping(sm_map):
                submods = [unicode(k) for k in list(sm_map.keys())[:80]]
        except Exception:
            pass

        payload = {
            "relationship": relationship,
            "pm_flags": pm_flags,
            "topics": topics_list,
            "wardrobe": wardrobe,
            "games": games,
            "calendar": calendar_items,
            "submods": submods,
        }
        canonical = _prof_json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        payload["snapshot_sha256"] = _prof_hash.sha256(canonical).hexdigest()
        return payload

    def mas_em_sync_deep_save_async(force=False):
        global _em_last_save_sync_ts
        now_ts = _prof_time.time()
        if not force and (now_ts - _em_last_save_sync_ts) < 600.0:
            return
        _em_last_save_sync_ts = now_ts
        try:
            snapshot = mas_em_collect_deep_save()
        except Exception as exc:
            _em_prof_log("collect_deep_save failed: %r" % (exc,))
            return

        def _worker():
            global _em_last_save_sha256
            try:
                _lk = _em_prof_get_sync_lock()
                if _lk is not None:
                    _lk.acquire()
                try:
                    sha = snapshot.get("snapshot_sha256")
                    if not force and sha and sha == _em_last_save_sha256:
                        return
                    res = _em_prof_http("POST", "/api/mas/sync_save", payload=snapshot, timeout=6.0)
                    if _em_prof_is_mapping(res) and res.get("status") in ("synced", "unchanged"):
                        _em_last_save_sha256 = sha
                        rel_snap = snapshot.get("relationship")
                        aff_log = _em_prof_safe_float(rel_snap.get("affection", 0.0), 0.0) if _em_prof_is_mapping(rel_snap) else 0.0
                        tier_log = rel_snap.get("mas_aff_tier", u"NORMAL") if _em_prof_is_mapping(rel_snap) else u"NORMAL"
                        pt_log = _em_prof_safe_float(rel_snap.get("total_playtime_hours", 0.0), 0.0) if _em_prof_is_mapping(rel_snap) else 0.0
                        _em_prof_log(
                            "sync_save ok: status=%s pm=%s topics=%s applied=%s aff=%.1f tier=%s playtime_h=%.2f" % (
                                res.get("status"),
                                res.get("pm_flags_count", 0),
                                res.get("topics_synced", 0),
                                res.get("slots_applied", 0),
                                aff_log,
                                tier_log,
                                pt_log,
                            )
                        )
                    else:
                        _em_prof_log("sync_save unexpected response: %r" % (res,))
                finally:
                    if _lk is not None:
                        _lk.release()
            except Exception as exc:
                _em_prof_log("sync_save worker failed: %r" % (exc,))

        t = _prof_th.Thread(target=_worker)
        t.daemon = True
        t.start()

    def _em_prof_escape_say(raw_val):
        if raw_val is None:
            return u""
        txt = raw_val if isinstance(raw_val, unicode) else unicode(str(raw_val), "utf-8", "ignore")
        return txt.replace(u"[", u"[[").replace(u"{", u"{{").replace(u"%", u"%%")

init 5 python:
    addEvent(
        Event(
            persistent.event_database,
            eventlabel="monika_ai_profile_questionnaire",
            prompt=em_t(u"prof.topic_prompt", u"Рассказать Монике о себе"),
            category=['us', 'monika'],
            pool=True,
            unlocked=True,
        ),
        restartBlacklist=True,
    )

init 1011 python:

    def _em_prof_clean_options(raw_opts):
        cleaned = []
        skip_low = (
            u"свой вариант",
            u"пропустить",
            u"custom",
            u"skip",
            u"other",
        )
        for o in (raw_opts or []):
            txt = o if isinstance(o, unicode) else unicode(str(o), "utf-8", "ignore")
            low = txt.strip().lower()
            if not low or low in skip_low:
                continue
            if txt not in cleaned:
                cleaned.append(txt)
        return cleaned

    def _em_prof_is_multi_slot(slot_dict):
        if slot_dict is None or not hasattr(slot_dict, "get"):
            return False
        opts = slot_dict.get("options") or []
        return len(opts) > 0

    def _em_prof_text_input(prompt_text, length=600):
        fn = getattr(store, "mas_ai_input", None)
        if fn is not None:
            try:
                res = fn(prompt=prompt_text, length=length)
                if res == "nevermind" or res is None:
                    return u""
                return res.strip()
            except Exception:
                pass
        res2 = mas_input(prompt=prompt_text, length=length)
        return (res2 or u"").strip()

    def _em_prof_toggle_choice(selected_list, item_text):
        if item_text in selected_list:
            selected_list.remove(item_text)
        else:
            selected_list.append(item_text)

screen em_profile_section_screen(sec_list):
    modal True
    zorder 90

    frame:
        xalign 0.5
        yalign 0.42
        xmaximum 700
        xminimum 520
        padding (20, 16)
        background Solid("#141016E8")

        vbox:
            spacing 10
            text em_t(u"prof.sec_title", u"Выбери раздел анкеты") size 22 color "#FFE6F2" xalign 0.5 substitute False

            viewport:
                ymaximum 340
                xminimum 480
                scrollbars "vertical"
                mousewheel True
                draggable True

                vbox:
                    spacing 6
                    xfill True
                    textbutton em_t(u"prof.sec_all", u"Пройти все разделы по порядку"):
                        xfill True
                        action Return(0)
                    for _i, _s in enumerate(sec_list):
                        $ _stitle = _s.get("title") or _s.get("section_id") or em_t(u"prof.sec_default", u"Раздел {num}").format(num=(_i + 1))
                        textbutton (unicode(_i + 1) + u". " + _em_prof_escape_say(_stitle)):
                            xfill True
                            action Return(_i)

            hbox:
                xalign 0.5
                textbutton em_t(u"prof.sec_exit", u"Выйти из анкеты"):
                    action Return(-1)

screen em_profile_choice_screen(title_text, options_list, is_multi=False, selected_list=None):
    modal True
    zorder 90
    default _sel = list(selected_list) if selected_list else []

    frame:
        xalign 0.5
        yalign 0.42
        xmaximum 740
        xminimum 560
        padding (20, 16)
        background Solid("#141016E8")

        vbox:
            spacing 10
            text _em_prof_to_u(title_text) size 20 color "#FFE6F2" xalign 0.5 text_align 0.5 substitute False
            if is_multi:
                text em_t(u"prof.multi_hint", u"Можно выбрать несколько вариантов (отметь нужные и нажми «Сохранить выбор»)") size 14 color "#C8B6C4" xalign 0.5 substitute False

            viewport:
                ymaximum 300
                xminimum 640
                xmaximum 740
                scrollbars "vertical"
                mousewheel True
                draggable True

                vbox:
                    spacing 6
                    xfill True
                    for opt_txt in options_list:
                        if is_multi:
                            button:
                                xfill True
                                background None
                                hover_background Solid("#FFFFFF18")
                                padding (8, 5)
                                action Function(_em_prof_toggle_choice, _sel, opt_txt)
                                hbox:
                                    spacing 10
                                    yalign 0.5
                                    if opt_txt in _sel:
                                        add "gui/button/check_selected_foreground.png" yalign 0.5
                                    else:
                                        add "gui/button/check_foreground.png" yalign 0.5
                                    text _em_prof_to_u(opt_txt) size 19 color ("#FFFFFF" if (opt_txt in _sel) else "#E6D5E0") yalign 0.5 xmaximum 620 substitute False
                        else:
                            button:
                                xfill True
                                background None
                                hover_background Solid("#FFFFFF18")
                                padding (8, 5)
                                action Return(("SINGLE", opt_txt))
                                text _em_prof_to_u(opt_txt) size 19 color "#E6D5E0" xmaximum 660 substitute False

            vbox:
                spacing 6
                xalign 0.5
                hbox:
                    spacing 18
                    xalign 0.5
                    if is_multi:
                        textbutton em_t(u"prof.save_choice", u"Сохранить выбор ({count})").format(count=len(_sel)):
                            text_size 18
                            action Return(("MULTI_DONE", list(_sel)))
                            sensitive (len(_sel) > 0)
                        textbutton em_t(u"prof.custom_add", u"+ Свой вариант"):
                            text_size 18
                            action Return(("CUSTOM_ADD", list(_sel)))
                    else:
                        textbutton em_t(u"prof.custom", u"Свой вариант"):
                            text_size 18
                            action Return(("CUSTOM", None))
                hbox:
                    spacing 24
                    xalign 0.5
                    textbutton em_t(u"prof.skip", u"Пропустить"):
                        text_size 17
                        action Return(("SKIP", None))
                    textbutton em_t(u"prof.stop_sec", u"Закончить раздел"):
                        text_size 17
                        action Return(("STOP_SEC", None))

label monika_ai_profile_questionnaire:
    $ renpy.dynamic("prof_data", "sec_list", "sec_idx", "cur_sec", "cur_slots", "sl_idx", "cur_slot", "ans_val", "fu_hist", "fu_res", "fu_ans", "sec_answers", "_stop_sec", "_skip_slot", "_is_multi", "_sel_items", "_pick_res", "_pick_kind", "_pick_payload", "_clean_opts", "_custom_txt", "_sum_res", "_save_res", "_confirm_choice", "_known_safe", "_intro_safe", "_q_safe", "_fq", "_sec_menu", "_picking")
    python:
        prof_data = None
        _sum_res = None
        _picking = False
        sec_list = []
        sec_idx = 0
        cur_sec = None
        cur_slots = []
        sl_idx = 0
        cur_slot = None
        ans_val = None
        fu_hist = []
        fu_res = None
        fu_ans = u""
        sec_answers = {}
        _stop_sec = False
        _skip_slot = False
        _is_multi = False
        _sel_items = []
        _pick_res = None
        _pick_kind = ""
        _pick_payload = None
        _clean_opts = []
        _custom_txt = u""
        _save_res = None
        _confirm_choice = None
        _known_safe = u""
        _intro_safe = u""
        _q_safe = u""
        _fq = u""
        _sec_menu = []
        if hasattr(store, "mas_ai_set_dialogue_active"):
            store.mas_ai_set_dialogue_active(True, source="profile_questionnaire")
        mas_em_sync_deep_save_async(force=True)
        _prof_lang_raw = str(em_get_language() or "ru")
        _prof_lang = _prof_urllib.quote(_prof_lang_raw, safe="") if _prof_urllib is not None else _prof_lang_raw
        prof_data = _em_prof_http_nonblocking("GET", "/api/profile?lang=" + _prof_lang, timeout=4.0)

    if not prof_data or not prof_data.get("sections"):
        $ renpy.show("monika 1ekc")
        $ renpy.say(m, em_t(u"prof.server_offline", u"Похоже, наш сервер памяти сейчас не отвечает... Попробуем открыть анкету чуть позже, ладно?"))
        if hasattr(store, "mas_ai_set_dialogue_active"):
            $ store.mas_ai_set_dialogue_active(False)
        return

    $ sec_list = prof_data.get("sections") or []
    $ renpy.show("monika 1eua")
    $ renpy.say(m, em_t(u"prof.intro", u"Я с радостью узнаю тебя ещё ближе! Можно пройтись по разделам по порядку или сразу выбрать конкретный раздел."))

    $ sec_idx = renpy.call_screen("em_profile_section_screen", sec_list=sec_list)
    if sec_idx is None or sec_idx < 0:
        $ renpy.show("monika 1eua")
        $ renpy.say(m, em_t(u"prof.cancelled", u"Хорошо, вернёмся к этому в любой момент!"))
        if hasattr(store, "mas_ai_set_dialogue_active"):
            $ store.mas_ai_set_dialogue_active(False)
        return

    while sec_idx < len(sec_list):
        $ cur_sec = sec_list[sec_idx]
        $ sec_answers = {}
        $ cur_slots = cur_sec.get("slots") or []
        $ sl_idx = 0
        $ _stop_sec = False

        $ _intro_safe = _em_prof_escape_say(cur_sec.get("intro") or u"")
        $ renpy.say(m, _intro_safe)

        while sl_idx < len(cur_slots) and not _stop_sec:
            $ cur_slot = cur_slots[sl_idx]
            $ _skip_slot = False
            if cur_slot.get("filled") and cur_slot.get("source") == "mas_save":
                $ _known_safe = _em_prof_escape_say(cur_slot.get("value"))
                $ renpy.say(m, em_t(u"prof.confirm_known", u"Я помню из наших прошлых разговоров в MAS: {val}. Всё так же?").format(val=_known_safe))
                $ _confirm_choice = renpy.display_menu([
                    (em_t(u"prof.confirm_keep", u"Да, всё верно"), "keep"),
                    (em_t(u"prof.confirm_update", u"Хочу обновить ответ"), "update"),
                    (em_t(u"prof.skip", u"Пропустить"), "skip"),
                ])
                if _confirm_choice in ("keep", "skip"):
                    $ _skip_slot = True

            if not _skip_slot:
                $ _q_safe = _em_prof_escape_say(cur_slot.get("question") or cur_slot.get("title") or u"")
                $ _clean_opts = _em_prof_clean_options(cur_slot.get("options") or [])
                $ _is_multi = _em_prof_is_multi_slot(cur_slot)
                $ _sel_items = []
                $ ans_val = None

                $ renpy.say(m, _q_safe, interact=False)

                $ _picking = True
                while _picking:
                    $ _pick_res = renpy.call_screen("em_profile_choice_screen", (cur_slot.get("question") or cur_slot.get("title") or u""), _clean_opts, _is_multi, _sel_items)
                    $ _pick_kind = _pick_res[0] if isinstance(_pick_res, tuple) else "SKIP"
                    $ _pick_payload = _pick_res[1] if isinstance(_pick_res, tuple) and len(_pick_res) > 1 else None

                    if _pick_kind == "STOP_SEC":
                        $ _stop_sec = True
                        $ _picking = False
                    elif _pick_kind == "SKIP":
                        $ _picking = False
                    elif _pick_kind == "SINGLE":
                        $ ans_val = _pick_payload
                        $ _picking = False
                    elif _pick_kind == "MULTI_DONE":
                        $ _sel_items = list(_pick_payload or [])
                        $ ans_val = u", ".join(_sel_items)
                        $ _picking = False
                    elif _pick_kind == "CUSTOM":
                        $ _custom_txt = _em_prof_text_input(em_t(u"prof.input_custom", u"Напиши свой ответ:"), length=600)
                        if _custom_txt:
                            $ ans_val = _custom_txt
                        $ _picking = False
                    elif _pick_kind == "CUSTOM_ADD":
                        $ _sel_items = list(_pick_payload or [])
                        $ _custom_txt = _em_prof_text_input(em_t(u"prof.input_add", u"Добавь свой вариант:"), length=400)
                        if _custom_txt:
                            if len(_custom_txt) > 32:
                                $ _sum_res = _em_prof_http_nonblocking("POST", "/api/profile/summarize-option", payload={"slot_key": cur_slot.get("slot_key") or "", "question": cur_slot.get("question") or "", "raw_text": _custom_txt}, timeout=6.0)
                                if hasattr(_sum_res, "get") and _sum_res.get("short_label"):
                                    $ _custom_txt = unicode(_sum_res.get("short_label"))
                            if _custom_txt not in _clean_opts:
                                $ _clean_opts.append(_custom_txt)
                            if _custom_txt not in _sel_items:
                                $ _sel_items.append(_custom_txt)
                    else:
                        $ _picking = False

                if ans_val:
                    if cur_slot.get("value_type") == "bool":
                        $ _av_low = ans_val.lower()
                        $ sec_answers[cur_slot["slot_key"]] = any(kw in _av_low for kw in (u"включить", u"да", u"enable", u"yes", u"true", u"启用", u"开启", u"是"))
                    else:
                        $ sec_answers[cur_slot["slot_key"]] = ans_val

                    if cur_slot.get("allow_deep_followup") and len(ans_val) >= 40:
                        $ fu_hist = []
                        $ fu_res = _em_prof_http_nonblocking("POST", "/api/profile/followup", payload={"section_id": cur_sec["section_id"], "slot_key": cur_slot["slot_key"], "answer": ans_val, "followup_history": fu_hist, "lang": str(em_get_language())}, timeout=6.0)
                        while fu_res and not fu_res.get("done") and fu_res.get("question"):
                            $ _fq = fu_res.get("question")
                            $ renpy.say(m, _em_prof_escape_say(_fq))
                            $ _fu_choice = renpy.display_menu([
                                (em_t(u"prof.fu_more", u"Ответить подробнее"), "more"),
                                (em_t(u"prof.fu_stop", u"Хватит, пойдём дальше"), "stop"),
                            ])
                            if _fu_choice == "more":
                                $ fu_ans = _em_prof_text_input(em_t(u"prof.fu_input", u"Твой ответ:"), length=600)
                                if not fu_ans:
                                    $ fu_res = {"done": True}
                                else:
                                    $ fu_hist.append({"q": _fq, "a": fu_ans})
                                    $ fu_res = _em_prof_http_nonblocking("POST", "/api/profile/followup", payload={"section_id": cur_sec["section_id"], "slot_key": cur_slot["slot_key"], "answer": fu_ans, "followup_history": fu_hist, "lang": str(em_get_language())}, timeout=6.0)
                            else:
                                $ fu_res = {"done": True}

            $ sl_idx += 1

        if sec_answers:
            $ _sec_id_q = _prof_urllib.quote(str(cur_sec["section_id"]), safe="") if _prof_urllib is not None else str(cur_sec["section_id"])
            $ _save_res = _em_prof_http_nonblocking("POST", "/api/profile/section/" + _sec_id_q, payload={"answers": sec_answers, "source": "questionnaire"}, timeout=5.0)
            if _save_res and _save_res.get("reaction"):
                $ renpy.say(m, _em_prof_escape_say(_save_res.get("reaction")))

        $ sec_idx += 1
        if sec_idx < len(sec_list):
            $ renpy.say(m, em_t(u"prof.next_sec_q", u"Перейдём к следующему разделу?"))
            $ _next_sec_choice = renpy.display_menu([
                (em_t(u"prof.next_sec_yes", u"Да, давай дальше"), "yes"),
                (em_t(u"prof.next_sec_no", u"На сегодня хватит"), "no"),
            ])
            if _next_sec_choice == "no":
                $ renpy.show("monika 1eua")
                $ renpy.say(m, em_t(u"prof.next_sec_bye", u"Спасибо за тёплый разговор! Остальное обсудим, когда захочешь."))
                if hasattr(store, "mas_ai_set_dialogue_active"):
                    $ store.mas_ai_set_dialogue_active(False)
                return

    $ renpy.show("monika 1ekbfa")
    $ renpy.say(m, em_t(u"prof.all_done", u"Спасибо, что рассказал о себе столько важного. Я всё бережно сохранила!"))
    if hasattr(store, "mas_ai_set_dialogue_active"):
        $ store.mas_ai_set_dialogue_active(False)
    return
