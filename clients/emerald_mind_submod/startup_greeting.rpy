# -*- coding: utf-8 -*-
# Project Emerald Mind - Smart Anti-Repeat Startup Greeting (Track 2)
# Strictly Python 2.7.10 / Ren'Py 6.99 compatible (UTF-8 without BOM).

default persistent._mas_ai_smart_greeting = True
default persistent._em_last_ai_greeting_ts = 0.0
default persistent._em_last_ai_greeting_slot = ""

init 5 python:
    _em_gre_cond = "persistent._mas_ai_smart_greeting and False"
    _em_gre_rules = dict()
    _em_gre_rules.update(MASGreetingRule.create_rule(skip_visual=False))
    _em_gre_rules.update(MASPriorityRule.create_rule(25))
    addEvent(
        Event(
            persistent.greeting_database,
            eventlabel="emerald_ai_greeting",
            unlocked=True,
            conditional=_em_gre_cond,
            aff_range=(mas_aff.NORMAL, None),
            rules=_em_gre_rules,
        ),
        code="GRE",
    )
    _em_gre_ev = evhand.greeting_database.get("emerald_ai_greeting")
    if _em_gre_ev is not None:
        _em_gre_ev.conditional = _em_gre_cond
        _em_gre_ev.rules.update(_em_gre_rules)
    del _em_gre_cond
    del _em_gre_rules
    del _em_gre_ev

init 1010 python:
    import datetime as _em_g_dt
    import json as _em_g_json
    import random as _em_g_rnd
    import time as _em_g_time

    try:
        import requests as _em_g_req
    except ImportError:
        _em_g_req = None

    try:
        import urllib2 as _em_g_u2
    except ImportError:
        _em_g_u2 = None

    _em_in_select_greeting = [False]
    store._em_pending_ai_greeting = None

    _EM_SKIP_GREETING_TYPES = (
        "o31",
        "trick_or_treat",
        "d25",
        "d25e",
        "nye",
        "fireworks",
        "generic_crash",
        "reload_dlg",
    )

    def _em_g_to_unicode(val):
        if val is None:
            return u""
        if isinstance(val, unicode):
            return val
        try:
            return str(val).decode("utf-8", "ignore")
        except Exception:
            try:
                return unicode(val)
            except Exception:
                return u""

    def _em_g_base_url():
        fn = getattr(store, "mas_ai_backend_base_url", None)
        if fn is not None:
            try:
                return fn().rstrip("/")
            except Exception:
                pass
        return getattr(persistent, "_mas_ai_backend_url", "http://127.0.0.1:23333").rstrip("/")

    def _em_g_auth_header(base_url):
        fn = getattr(store, "mas_ai_api_authorization", None)
        if fn is not None:
            try:
                tok = fn(base_url)
                if tok:
                    return tok
            except Exception:
                pass
        return None

    def _em_g_should_intercept(gre_type=None):
        if not bool(getattr(persistent, "_mas_ai_smart_greeting", True)):
            return False
        if getattr(persistent, "_mas_forcegreeting", None):
            return False
        if bool(getattr(store, "just_crashed", False)) or bool(getattr(store, "forced_quit", False)):
            return False
        if bool(getattr(persistent, "_mas_in_idle_mode", False)):
            return False
        if bool(getattr(persistent, "_mas_player_bday_in_player_bday_mode", False)):
            return False
        if bool(getattr(persistent, "_mas_bday_in_bday_mode", False)):
            return False

        # Protect player birthday, Monika birthday, and special MAS holidays
        for _fn_name in ("mas_isplayer_bday", "mas_isMonikaBirthday", "mas_isSpecialDay"):
            _fn = getattr(store, _fn_name, None)
            if callable(_fn):
                try:
                    if _fn():
                        return False
                except Exception:
                    return False

        if gre_type is not None:
            return False

        if bool(getattr(getattr(store, "mas_globals", None), "returned_home_this_sesh", False)):
            return False

        try:
            if hasattr(store, "mas_isMoniNormal") and not store.mas_isMoniNormal(higher=True):
                return False
        except Exception:
            return False

        evh = getattr(store, "evhand", None)
        gre_db = getattr(evh, "greeting_database", None) if evh is not None else None
        if not hasattr(gre_db, "get") or "emerald_ai_greeting" not in gre_db:
            return False

        # Умный микс с оригинальным MAS (только для обычных приветствий без спец-поводов gre_type):
        away_sec = None
        try:
            sess = getattr(persistent, "sessions", None) or {}
            last_end = sess.get("last_session_end")
            if last_end is not None:
                away_sec = max(0.0, float((_em_g_dt.datetime.now() - last_end).total_seconds()))
        except Exception:
            away_sec = None

        now_ts = float(_em_g_time.time())
        last_ai_ts = float(getattr(persistent, "_em_last_ai_greeting_ts", 0.0) or 0.0)
        hr = int(_em_g_dt.datetime.now().hour)
        cur_slot = "morning" if 5 <= hr < 12 else ("day" if 12 <= hr < 17 else ("evening" if 17 <= hr < 23 else "night"))
        cur_day_slot = "{0}_{1}".format(_em_g_dt.datetime.now().strftime("%Y-%m-%d"), cur_slot)
        last_day_slot = str(getattr(persistent, "_em_last_ai_greeting_slot", "") or "")

        if away_sec is not None and away_sec < 1200.0:
            return False
        if last_ai_ts > 0.0 and (now_ts - last_ai_ts) < 7200.0:
            return False
        if cur_day_slot == last_day_slot and _em_g_rnd.random() >= 0.5:
            return False

        return True

    def _em_g_build_payload(gre_type=None):
        profile_fn = getattr(store, "mas_ai_current_profile", None)
        if callable(profile_fn):
            try:
                player_name, affection = profile_fn()
            except Exception:
                player_name, affection = _em_g_to_unicode(getattr(persistent, "playername", em_t(u"gre.default_player", u"Игрок"))), None
        else:
            _def_pl = em_t(u"gre.default_player", u"Игрок")
            player_name = _em_g_to_unicode(getattr(persistent, "playername", _def_pl)) or _def_pl
            affection = None

        away_sec = None
        try:
            sess = getattr(persistent, "sessions", None) or {}
            last_end = sess.get("last_session_end")
            if last_end is not None:
                away_sec = max(0.0, float((_em_g_dt.datetime.now() - last_end).total_seconds()))
        except Exception:
            away_sec = None

        weather_str = None
        try:
            cw = getattr(store, "mas_current_weather", None)
            if cw is not None:
                weather_str = _em_g_to_unicode(getattr(cw, "prompt", None) or getattr(cw, "weather_id", None) or cw)[:120]
        except Exception:
            weather_str = None

        farewell_val = _em_g_to_unicode(gre_type) if gre_type is not None else None
        payload = {
            "channel": "mas",
            "player_name": _em_g_to_unicode(player_name)[:80],
            "affection": affection,
            "absence_seconds": away_sec,
            "farewell_reason": farewell_val,
            "greeting_type": farewell_val,
            "local_hour": int(_em_g_dt.datetime.now().hour),
            "just_crashed": bool(getattr(store, "just_crashed", False)),
            "forced_quit": bool(getattr(store, "forced_quit", False)),
            "use_precache": True,
        }
        if weather_str:
            payload["weather"] = weather_str
        return payload

    def em_fetch_startup_greeting(gre_type=None, timeout=3.5):
        base_url = _em_g_base_url()
        url = base_url + "/api/ux/greeting"
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "MAS-MonikaAI/1.0",
        }
        auth_tok = _em_g_auth_header(base_url)
        if auth_tok:
            headers["Authorization"] = auth_tok

        payload = _em_g_build_payload(gre_type=gre_type)
        try:
            raw_body = _em_g_json.dumps(payload, ensure_ascii=False).encode("utf-8")
        except Exception:
            raw_body = _em_g_json.dumps(payload).encode("utf-8")

        data = None
        if _em_g_req is not None:
            resp = None
            try:
                resp = _em_g_req.post(url, data=raw_body, headers=headers, timeout=float(timeout), allow_redirects=False)
                if int(getattr(resp, "status_code", 0) or 0) == 200:
                    data = resp.json()
            except Exception:
                data = None
            finally:
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass
        elif _em_g_u2 is not None:
            handler = None
            try:
                req = _em_g_u2.Request(url, data=raw_body, headers=headers)
                open_fn = getattr(store, "mas_ai_urlopen_no_redirect", None)
                handler = open_fn(req, timeout=float(timeout)) if open_fn is not None else _em_g_u2.urlopen(req, timeout=float(timeout))
                if int(getattr(handler, "getcode", lambda: 200)() or 200) == 200:
                    data = _em_g_json.loads(handler.read().decode("utf-8", "ignore") or "{}")
            except Exception:
                data = None
            finally:
                if handler is not None:
                    try:
                        handler.close()
                    except Exception:
                        pass

        if not hasattr(data, "get"):
            return None
        if bool(data.get("fallback", False)):
            return None
        if str(data.get("source") or "") in ("fast_antispam", "fallback_local"):
            return None
        txt = _em_g_to_unicode(data.get("text") or u"").strip()
        if not txt:
            return None
        try:
            persistent._em_last_ai_greeting_ts = float(_em_g_time.time())
            hr = int(_em_g_dt.datetime.now().hour)
            cur_slot = "morning" if 5 <= hr < 12 else ("day" if 12 <= hr < 17 else ("evening" if 17 <= hr < 23 else "night"))
            persistent._em_last_ai_greeting_slot = "{0}_{1}".format(_em_g_dt.datetime.now().strftime("%Y-%m-%d"), cur_slot)
        except Exception:
            pass
        return data

    def _em_install_greeting_hook():
        gre_ns = getattr(store, "mas_greetings", None)
        if gre_ns is None:
            return
        curr_fn = getattr(gre_ns, "selectGreeting", None)
        if curr_fn is None:
            return
        if getattr(gre_ns, "_em_orig_selectGreeting", None) is None:
            gre_ns._em_orig_selectGreeting = curr_fn

        orig_fn = gre_ns._em_orig_selectGreeting

        def _em_select_greeting_hook(gre_type=None, check_time=None):
            """Non-blocking greeting selector: never runs 3.5s sync HTTP during ch30_autoload."""
            if _em_in_select_greeting[0]:
                return orig_fn(gre_type=gre_type, check_time=check_time)
            _em_in_select_greeting[0] = True
            try:
                if _em_g_should_intercept(gre_type=gre_type):
                    ev = store.evhand.greeting_database.get("emerald_ai_greeting")
                    if ev is not None:
                        store._em_pending_ai_greeting = None
                        store._em_pending_gre_type = gre_type
                        return ev
            except Exception:
                store._em_pending_ai_greeting = None
            finally:
                _em_in_select_greeting[0] = False
            return orig_fn(gre_type=gre_type, check_time=check_time)

        gre_ns.selectGreeting = _em_select_greeting_hook

    def em_call_orig_select_greeting(gre_type=None, check_time=None):
        gre_ns = getattr(store, "mas_greetings", None)
        if gre_ns is None:
            return None
        orig_fn = getattr(gre_ns, "_em_orig_selectGreeting", None) or getattr(gre_ns, "selectGreeting", None)
        if orig_fn is None:
            return None
        _em_in_select_greeting[0] = True
        try:
            return orig_fn(gre_type=gre_type, check_time=check_time)
        finally:
            _em_in_select_greeting[0] = False

    _em_install_greeting_hook()

    def em_fetch_quick_replies(last_monika_message=u"", recent_turns=None, timeout=3.5):
        """Fetch 2-3 short player reply suggestions for MAS via /api/chat/quick-replies."""
        base_url = _em_g_base_url()
        url = base_url + "/api/chat/quick-replies"
        payload = {
            "channel": "mas",
            "session_id": "mas",
            "last_monika_message": _em_g_to_unicode(last_monika_message),
            "recent_turns": recent_turns or [],
        }
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "MAS-MonikaAI/1.0",
        }
        auth = _em_g_auth_header(base_url)
        if auth:
            headers["Authorization"] = str(auth)

        data = None
        try:
            body_bytes = _em_g_json.dumps(payload, ensure_ascii=False).encode("utf-8")
            if _em_g_req is not None:
                resp = _em_g_req.post(url, data=body_bytes, headers=headers, timeout=float(timeout), allow_redirects=False)
                try:
                    if resp.status_code == 200:
                        data = resp.json()
                finally:
                    resp.close()
            elif _em_g_u2 is not None:
                req = _em_g_u2.Request(url, data=body_bytes, headers=headers)
                opener = getattr(store, "mas_ai_urlopen_no_redirect", None)
                h = opener(req, timeout=float(timeout)) if callable(opener) else _em_g_u2.urlopen(req, timeout=float(timeout))
                try:
                    if h.getcode() == 200:
                        data = _em_g_json.loads(h.read().decode("utf-8", "ignore"))
                finally:
                    h.close()
        except Exception:
            data = None

        out = []
        if data is not None and hasattr(data, "get") and data.get("status") == "ok":
            for item in (data.get("replies") or []):
                if item is not None and hasattr(item, "get"):
                    txt = _em_g_to_unicode(item.get("text") or u"").strip()
                    if txt and txt not in out:
                        out.append(txt[:64])
                if len(out) >= 3:
                    break
        return out

    def em_fetch_quick_replies_async(last_monika_message=u"", timeout=4.0):
        import threading as _em_qr_thr

        def _worker():
            opts = []
            try:
                opts = em_fetch_quick_replies(last_monika_message=last_monika_message, timeout=timeout) or []
            except Exception:
                opts = []
            finally:
                try:
                    import em_runtime as _em_qr_rt
                    _em_qr_rt.enqueue_main("set_store", {
                        "_mas_ai_quick_replies": opts,
                        "_mas_ai_qr_dirty": True,
                        "_mas_ai_qr_busy": False,
                    })
                except Exception:
                    pass

        store._mas_ai_quick_replies = []
        store._mas_ai_qr_dirty = False
        store._mas_ai_qr_busy = True
        t = _em_qr_thr.Thread(target=_worker)
        t.daemon = True
        t.start()


label emerald_ai_greeting:
    python:
        _em_gre_data = getattr(store, "_em_pending_ai_greeting", None)
        _em_saved_gre_type = getattr(store, "_em_pending_gre_type", None)
        store._em_pending_ai_greeting = None
        store._em_pending_gre_type = None
        if not hasattr(_em_gre_data, "get"):
            if hasattr(store, "mas_ai_call_with_thinking"):
                _em_gre_data = mas_ai_call_with_thinking(em_fetch_startup_greeting, _em_saved_gre_type, 2.5, _show_delay=0.35)
            else:
                _em_gre_data = em_fetch_startup_greeting(gre_type=_em_saved_gre_type, timeout=2.5)

    if not hasattr(_em_gre_data, "get") or not _em_gre_data.get("text"):
        python:
            _em_fb_ev = em_call_orig_select_greeting(gre_type=_em_saved_gre_type)
            _em_fb_lbl = getattr(_em_fb_ev, "eventlabel", None) if _em_fb_ev is not None else None
        if _em_fb_lbl and _em_fb_lbl != "emerald_ai_greeting" and renpy.has_label(_em_fb_lbl):
            $ renpy.jump(_em_fb_lbl)
        $ _em_gre_pl = mas_ai_prepare_for_renpy(getattr(persistent, "playername", em_t(u"gre.default_player", u"Игрок"))) if hasattr(store, "mas_ai_prepare_for_renpy") else _em_g_to_unicode(getattr(persistent, "playername", em_t(u"gre.default_player", u"Игрок"))).replace(u"[", u"[[").replace(u"{", u"{{").replace(u"%", u"%%")
        $ renpy.show("monika 1eua")
        $ renpy.say(m, em_t(u"gre.fallback_welcome", u"С возвращением, {player}! Я так рада снова видеть тебя.").format(player=_em_gre_pl))
        return

    python:
        _em_segs = _em_gre_data.get("segments") or []
        _em_txt = _em_gre_data.get("text") or u""
        _em_exp = _em_gre_data.get("expression") or "1eua"
        _speak_segs_fn = getattr(store, "mas_ai_speak_segments", None)
        _flatten_fn = getattr(store, "mas_ai_flatten_dialogue_boxes", None)
        _speak_boxes_fn = getattr(store, "mas_ai_speak_boxes", None)
        _esc_fn = getattr(store, "mas_ai_prepare_for_renpy", None)

        if callable(_flatten_fn) and callable(_speak_boxes_fn):
            _boxes = _flatten_fn(_em_segs, fallback_text=_em_txt, fallback_exp=_em_exp)
            _speak_boxes_fn(_boxes)
        elif callable(_speak_segs_fn):
            _speak_segs_fn(_em_segs, fallback_text=_em_txt, fallback_exp=_em_exp)
        else:
            _show_exp = str(_em_exp)
            try:
                renpy.show("monika " + _show_exp)
            except Exception:
                renpy.show("monika 1eua")
            _safe_txt = _esc_fn(_em_txt) if callable(_esc_fn) else _em_g_to_unicode(_em_txt).replace(u"[", u"[[").replace(u"{", u"{{").replace(u"%", u"%%")
            renpy.say(m, _safe_txt)
    return
