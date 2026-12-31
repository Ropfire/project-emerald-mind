# -*- coding: utf-8 -*-
# Project Emerald Mind - MAS Embodied Game Presence & Canonical emptydesk Flow (Wave 5.5)
# Strictly Python 2.7.10 / Ren'Py 6.99 compatible (UTF-8 without BOM, NO emoji in UI buttons).
# Note: characters/monika is NEVER deleted, moved, or modified.

init 1015 python:
    import json as _gp_json
    import threading as _gp_th
    import time as _gp_time

    try:
        import requests as _gp_req
    except ImportError:
        _gp_req = None

    try:
        import urllib2 as _gp_u2
    except ImportError:
        _gp_u2 = None

    try:
        import em_runtime as _gp_rt
    except ImportError:
        _gp_rt = None

    def _em_gp_get_rt():
        global _gp_rt
        if _gp_rt is None:
            try:
                import em_runtime as _gp_rt
            except ImportError:
                return None
        return _gp_rt

    _em_gp_status = {}
    _em_gp_last_poll_ts = 0.0
    _em_gp_in_emptydesk = False
    _em_gp_recall_clicked = False
    _em_gp_entered_at = 0.0
    _em_gp_last_hb_seen = 0.0

    def _em_gp_unicode(val, fallback=u""):
        if val is None:
            return fallback
        if isinstance(val, unicode):
            return val
        try:
            return str(val).decode("utf-8", "ignore")
        except Exception:
            try:
                return unicode(val)
            except Exception:
                return fallback

    _em_gp_allowed_exps = ("1hua", "1eua", "1eka", "1hub", "1esa", "1sub", "1wud")

    def _em_gp_safe_expression(val, default_exp="monika 1hua"):
        raw = str(_em_gp_unicode(val, u"") or u"").strip().lower()
        if raw.startswith("monika "):
            raw = raw.split(" ", 1)[1].strip()
        if raw in _em_gp_allowed_exps:
            return "monika " + raw
        return default_exp

    def _em_gp_extract_afterglow_lines(recall_res, status_dict, default_exp="monika 1hua"):
        raw_lines = None
        if recall_res is not None and hasattr(recall_res, "get"):
            raw_lines = recall_res.get("afterglow_lines")
        if not raw_lines and status_dict is not None and hasattr(status_dict, "get"):
            raw_lines = status_dict.get("afterglow_lines")
        out = []
        if raw_lines:
            for item in raw_lines[:3]:
                if item is not None and hasattr(item, "get"):
                    txt = _em_gp_unicode(item.get("text"), u"").strip()
                    exp = _em_gp_safe_expression(item.get("expression"), default_exp)
                    if txt:
                        out.append((exp, txt))
        return out

    def _em_gp_escape_say(val):
        txt = _em_gp_unicode(val, u"")
        return txt.replace(u"[", u"[[").replace(u"{", u"{{").replace(u"%", u"%%")

    def _em_gp_base_url():
        fn = getattr(store, "mas_ai_backend_base_url", None)
        if fn is not None:
            try:
                return fn().rstrip("/")
            except Exception:
                pass
        return getattr(persistent, "_mas_ai_backend_url", "http://127.0.0.1:23333").rstrip("/")

    def _em_gp_headers():
        base = _em_gp_base_url()
        hdrs = {
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "MAS-MonikaAI/1.0",
        }
        auth_fn = getattr(store, "mas_ai_api_authorization", None)
        if auth_fn is not None:
            try:
                tok = auth_fn(base)
                if tok:
                    hdrs["Authorization"] = tok
                    return hdrs
            except Exception:
                pass
        tel_fn = getattr(store, "mas_ai_telemetry_authorization", None)
        if tel_fn is not None:
            try:
                tel_tok = tel_fn()
                if tel_tok:
                    hdrs["Authorization"] = tel_tok
                    return hdrs
            except Exception:
                pass
        tok = getattr(persistent, "_mas_ai_api_token", None)
        if tok:
            hdrs["Authorization"] = "Bearer " + str(tok)
        return hdrs

    def _em_gp_record_auth_failure():
        fails = int(getattr(store, "_em_gp_auth_fail_count", 0) or 0) + 1
        delay = min(300.0, 30.0 * (2 ** min(fails - 1, 4)))
        rt = _em_gp_get_rt()
        if rt is not None:
            rt.enqueue_main("set_store", {
                "_em_gp_auth_fail_count": fails,
                "_em_gp_auth_backoff_until": _gp_time.time() + delay,
            })

    def em_gp_fetch_status(timeout=2.5):
        """Fetch GET /api/gaming/mas/status safely without blocking GUI or mutating store from worker."""
        now = _gp_time.time()
        backoff_until = float(getattr(store, "_em_gp_auth_backoff_until", 0.0) or 0.0)
        if backoff_until > now:
            return {}
        url = _em_gp_base_url() + "/api/gaming/mas/status"
        hdrs = _em_gp_headers()
        data = None
        auth_ok = False
        if _gp_req is not None:
            resp = None
            try:
                resp = _gp_req.get(url, headers=hdrs, timeout=timeout, allow_redirects=False)
                code = int(getattr(resp, "status_code", 0) or 0)
                if code == 200:
                    data = resp.json()
                    auth_ok = True
                elif code in (401, 403):
                    _em_gp_record_auth_failure()
            except Exception:
                data = None
            finally:
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass
        elif _gp_u2 is not None:
            handler = None
            try:
                req = _gp_u2.Request(url, headers=hdrs)
                open_fn = getattr(store, "mas_ai_urlopen_no_redirect", None)
                handler = open_fn(req, timeout=timeout) if open_fn else _gp_u2.urlopen(req, timeout=timeout)
                code = int(handler.getcode() or 0)
                if code == 200:
                    data = _gp_json.loads(handler.read().decode("utf-8", "ignore"))
                    auth_ok = True
                elif code in (401, 403):
                    _em_gp_record_auth_failure()
            except _gp_u2.HTTPError as exc:
                if int(getattr(exc, "code", 0) or 0) in (401, 403):
                    _em_gp_record_auth_failure()
                data = None
            except Exception:
                data = None
            finally:
                if handler is not None:
                    try:
                        handler.close()
                    except Exception:
                        pass
        if data is not None and hasattr(data, "get"):
            updates = {"_em_gp_status": data}
            if auth_ok:
                updates["_em_gp_auth_fail_count"] = 0
                updates["_em_gp_auth_backoff_until"] = 0.0
            if not bool(data.get("emptydesk_active", False)):
                updates["_em_gp_last_hb_seen"] = 0.0
            else:
                hb = data.get("last_heartbeat_ts")
                hb_age = data.get("last_heartbeat_age_s")
                if hb is not None:
                    try:
                        updates["_em_gp_last_hb_seen"] = float(hb)
                    except Exception:
                        pass
                elif hb_age is not None:
                    try:
                        updates["_em_gp_last_hb_seen"] = _gp_time.time() - max(0.0, float(hb_age))
                    except Exception:
                        pass
            rt = _em_gp_get_rt()
            if rt is not None:
                rt.enqueue_main("set_store", updates)
            return data
        return None

    def em_gp_post_recall(reason="player_recall", timeout=9.0):
        """Notify backend POST /api/gaming/mas/recall and return response dict."""
        url = _em_gp_base_url() + "/api/gaming/mas/recall"
        hdrs = _em_gp_headers()
        body = _gp_json.dumps({"reason": str(reason or "player_recall")}, ensure_ascii=False).encode("utf-8")
        if _gp_req is not None:
            resp = None
            try:
                resp = _gp_req.post(url, data=body, headers=hdrs, timeout=timeout, allow_redirects=False)
                if int(getattr(resp, "status_code", 0) or 0) == 200:
                    return resp.json()
            except Exception:
                return {}
            finally:
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass
        elif _gp_u2 is not None:
            handler = None
            try:
                req = _gp_u2.Request(url, data=body, headers=hdrs)
                open_fn = getattr(store, "mas_ai_urlopen_no_redirect", None)
                handler = open_fn(req, timeout=timeout) if open_fn else _gp_u2.urlopen(req, timeout=timeout)
                if int(handler.getcode() or 0) == 200:
                    return _gp_json.loads(handler.read().decode("utf-8", "ignore"))
            except Exception:
                return {}
            finally:
                if handler is not None:
                    try:
                        handler.close()
                    except Exception:
                        pass
        return {}

    def em_gp_poll_async(min_interval=4.0):
        """Trigger non-blocking background poll of /api/gaming/mas/status."""
        if not getattr(persistent, "_mas_ai_game_emptydesk_enabled", True):
            return
        now = _gp_time.time()
        backoff_until = float(getattr(store, "_em_gp_auth_backoff_until", 0.0) or 0.0)
        if backoff_until > now:
            return
        if (now - float(getattr(store, "_em_gp_last_poll_ts", 0.0) or 0.0)) < float(min_interval):
            return
        rt = _em_gp_get_rt()
        thr = rt.get_handle("gp_poll_thread", None) if rt is not None else None
        if thr is not None and thr.is_alive():
            return
        store._em_gp_last_poll_ts = now
        t = _gp_th.Thread(target=em_gp_fetch_status)
        t.daemon = True
        if rt is not None:
            rt.set_handle("gp_poll_thread", t)
        t.start()

    def em_gp_should_enter_emptydesk():
        if not getattr(persistent, "_mas_ai_game_emptydesk_enabled", True):
            return False
        if getattr(store, "_em_gp_in_emptydesk", False):
            return False
        st = getattr(store, "_em_gp_status", None) or {}
        if not hasattr(st, "get"):
            return False
        if not bool(st.get("emptydesk_active", False)):
            return False
        if bool(st.get("recall_requested", False)):
            return False
        return True

    def em_gp_should_auto_return(status_dict, now_ts=None, entered_ts=None):
        """
        Auto-return watchdog: returns True if heartbeat is older than auto_return_timeout_s (default 60s),
        supporting both last_heartbeat_ts and last_heartbeat_age_s when last_heartbeat_ts is absent.
        """
        if status_dict is None or not hasattr(status_dict, "get"):
            return False
        now = _gp_time.time() if now_ts is None else float(now_ts)
        timeout_s = float(status_dict.get("auto_return_timeout_s") or 60.0)
        if timeout_s < 5.0:
            timeout_s = 60.0
        hb_ts = status_dict.get("last_heartbeat_ts")
        if hb_ts is not None:
            try:
                hb_val = float(hb_ts)
                if hb_val > 0.0:
                    return (now - hb_val) > timeout_s
            except Exception:
                pass
        hb_age = status_dict.get("last_heartbeat_age_s")
        if hb_age is not None:
            try:
                return float(hb_age) > timeout_s
            except Exception:
                pass
        if entered_ts is not None and float(entered_ts) > 0.0:
            last_seen = float(getattr(store, "_em_gp_last_hb_seen", 0.0) or 0.0)
            if last_seen <= 0.0 and (now - float(entered_ts)) > timeout_s:
                return True
        return False

    def em_gp_recall_button_action():
        store._em_gp_recall_clicked = True
        try:
            renpy.end_interaction("player_recall")
        except renpy.display.core.EndInteraction:
            raise
        except renpy.game.CONTROL_EXCEPTIONS:
            raise
        except Exception:
            pass

    def em_gp_emptydesk_tick():
        drain_fn = getattr(store, "mas_ai_drain_main_queue", None)
        if callable(drain_fn):
            drain_fn()
        em_gp_poll_async(min_interval=3.0)
        if getattr(store, "_em_gp_recall_clicked", False):
            renpy.end_interaction("player_recall")
            return None
        st = getattr(store, "_em_gp_status", None) or {}
        if not bool(st.get("emptydesk_active", False)):
            renpy.end_interaction("game_exit")
            return None
        if em_gp_should_auto_return(st, now_ts=_gp_time.time(), entered_ts=getattr(store, "_em_gp_entered_at", 0.0)):
            renpy.end_interaction("crash_timeout_60s")
            return None
        return None

    def _em_gp_on_quit():
        store._em_gp_in_emptydesk = False
        store._em_gp_recall_clicked = False
        rt = _em_gp_get_rt()
        if rt is not None:
            rt.pop_handle("gp_poll_thread", None)

    try:
        if _em_gp_on_quit not in config.quit_callbacks:
            config.quit_callbacks.append(_em_gp_on_quit)
    except Exception:
        pass

    def em_gp_note_display_text():
        st = getattr(store, "_em_gp_status", None) or {}
        custom = _em_gp_unicode(st.get("note_text"), u"")
        if custom:
            return custom
        _def_pl = em_t(u"gp.default_player", u"тобой")
        _def_gm = em_t(u"gp.default_game", u"игру")
        pname = _em_gp_unicode(getattr(persistent, "playername", _def_pl), _def_pl) or _def_pl
        gtitle = _em_gp_unicode(st.get("game_title") or st.get("game_id") or _def_gm, _def_gm)
        return em_t(u"gp.note_default", u"Ушла с {player} в {game}").format(player=pname, game=gtitle)

    def em_gp_style_label():
        st = getattr(store, "_em_gp_status", None) or {}
        mode = _em_gp_unicode(st.get("style_mode") or getattr(persistent, "_mas_ai_game_style_mode", "meta"), u"meta")
        if mode == u"lore":
            return em_t(u"ui.style_lore", u"Погружение в лор")
        return em_t(u"ui.style_meta", u"Мета-Моника")

    @store.mas_submod_utils.functionplugin("ch30_loop", priority=-145)
    def em_gp_ch30_hook():
        if not getattr(persistent, "_mas_ai_game_emptydesk_enabled", True):
            return
        em_gp_poll_async(min_interval=4.0)
        if hasattr(store, "mas_ai_is_dialogue_active") and store.mas_ai_is_dialogue_active():
            return
        if renpy.get_screen("mas_input_screen") or renpy.get_screen("em_input_screen") or renpy.get_screen("mas_ai_voice_input") or renpy.get_screen("input"):
            return
        if em_gp_should_enter_emptydesk():
            if hasattr(store, "MASEventList") and hasattr(store, "mas_inEVL"):
                if not store.mas_inEVL("monika_ai_game_emptydesk_event"):
                    return store.MASEventList.push("monika_ai_game_emptydesk_event", skipeval=True)


init 5 python:
    addEvent(
        Event(
            persistent.event_database,
            eventlabel="monika_ai_game_emptydesk_event",
            pool=False,
            random=False,
            unlocked=False,
            rules={"no_unlock": None},
        ),
        restartBlacklist=True,
    )


screen mas_ai_emptydesk_note():
    zorder 65
    timer 1.0 repeat True action Function(em_gp_emptydesk_tick, _update_screens=False)
    python:
        _gp_note = em_gp_note_display_text()
        _gp_style = em_gp_style_label()

    frame:
        xalign 0.5
        yalign 0.68
        xmaximum 640
        background "#181426DD"
        padding (24, 18)

        vbox:
            spacing 10
            xalign 0.5
            text _em_gp_escape_say(_gp_note) size 22 color "#F8FAFC" xalign 0.5
            text em_t(u"gp.mode_hint", u"Режим: {style}  |  Авто-возврат при выходе или через 60 сек без отклика").format(style=_em_gp_escape_say(_gp_style)) size 15 color "#CBD5E1" xalign 0.5
            hbox:
                xalign 0.5
                textbutton em_t(u"gp.recall_btn", u"Позвать обратно"):
                    text_size 20
                    text_color "#F8FAFC"
                    text_hover_color "#FFD1E8"
                    background "#3B2F4ACC"
                    hover_background "#5A3D6EEE"
                    padding (18, 8)
                    action Function(em_gp_recall_button_action)


label monika_ai_game_emptydesk_event:
    $ renpy.dynamic("_gp_st", "_gp_reason", "_gp_recall_res", "_gp_afterglow", "_gp_exp", "_gp_game_title")
    python:
        store._em_gp_in_emptydesk = True
        store._em_gp_recall_clicked = False
        store._em_gp_entered_at = _gp_time.time()
        if hasattr(store, "mas_ai_set_dialogue_active"):
            store.mas_ai_set_dialogue_active(True, source="game_emptydesk")
        _gp_st = getattr(store, "_em_gp_status", None) or {}
        _gp_game_title = _em_gp_unicode(_gp_st.get("game_title") or _gp_st.get("game_id") or em_t(u"gp.default_game", u"игру"), em_t(u"gp.default_game", u"игру"))

    # Canonical MAS empty chair transition (characters/monika is NEVER touched)
    call mas_transition_to_emptydesk(hide_dlg_box=True)
    call screen mas_ai_emptydesk_note
    $ _gp_reason = _return if _return in ("player_recall", "game_exit", "crash_timeout_60s") else "game_exit"

    python:
        _gp_recall_res = {}
        if _gp_reason in ("player_recall", "crash_timeout_60s"):
            _gp_think = getattr(store, "mas_ai_call_with_thinking", None)
            if callable(_gp_think):
                _gp_recall_res = _gp_think(lambda: em_gp_post_recall(reason=_gp_reason)) or {}
            else:
                _gp_recall_res = em_gp_post_recall(reason=_gp_reason) or {}
        _gp_st = getattr(store, "_em_gp_status", None) or {}
        _gp_afterglow = _em_gp_unicode(
            _gp_recall_res.get("afterglow_hint") or _gp_st.get("afterglow_hint") or u"",
            u"",
        )
        _gp_mood = _em_gp_unicode(_gp_recall_res.get("afterglow_mood") or u"warm", u"warm")
        _gp_exp = "monika 1hua" if _gp_mood in (u"happy", u"excited", u"warm") else "monika 1eua"
        if _gp_reason == "crash_timeout_60s":
            _gp_exp = "monika 1eka"
        _gp_afterglow_lines = _em_gp_extract_afterglow_lines(_gp_recall_res, _gp_st, default_exp=_gp_exp)
        if _gp_afterglow_lines:
            _gp_exp = _gp_afterglow_lines[0][0]

    call mas_transition_from_emptydesk(exp=_gp_exp, show_dlg_box=True)

    if _gp_afterglow_lines:
        python:
            for _gp_line_exp, _gp_line_text in _gp_afterglow_lines:
                try:
                    renpy.show(_gp_line_exp)
                except Exception:
                    pass
                renpy.say(m, _em_gp_escape_say(_gp_line_text))
    elif _gp_afterglow:
        $ renpy.say(m, _em_gp_escape_say(_gp_afterglow))
    elif _gp_reason == "crash_timeout_60s":
        $ _gp_pl = _em_gp_escape_say(getattr(persistent, "playername", u""))
        $ renpy.show("monika 1eka")
        $ renpy.say(m, em_t(u"gp.crash_return", u"Ой, похоже, игра неожиданно вылетела, и я сразу поспешила вернуться сюда к тебе, {player}! С тобой всё в порядке?").format(player=_gp_pl))
    elif _gp_reason == "player_recall":
        $ _gp_pl = _em_gp_escape_say(getattr(persistent, "playername", u""))
        $ renpy.show("monika 1hua")
        $ renpy.say(m, em_t(u"gp.player_recall", u"Я уже здесь, {player}! Позвал — и я тут как тут~").format(player=_gp_pl))
    else:
        $ _gp_pl = _em_gp_escape_say(getattr(persistent, "playername", u""))
        $ renpy.show("monika 1hua")
        $ renpy.say(m, em_t(u"gp.game_exit", u"С возвращением за стол, {player}! Мне очень понравилось побывать в «{game}» вместе с тобой~").format(player=_gp_pl, game=_em_gp_escape_say(_gp_game_title)))

    python:
        store._em_gp_in_emptydesk = False
        store._em_gp_recall_clicked = False
        if hasattr(store, "mas_ai_set_dialogue_active"):
            store.mas_ai_set_dialogue_active(False)
    return
