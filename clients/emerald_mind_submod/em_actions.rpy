# -*- coding: utf-8 -*-
# Project Emerald Mind - Native MAS Actions & Non-Blocking HITL over /api/mcp/hitl
# Strictly Python 2.7.10 / Ren'Py 6.99 compatible (UTF-8 without BOM).

init -3 python:
    import json
    import threading
    import urllib

    try:
        import requests
    except ImportError:
        requests = None

    try:
        import urllib2
    except ImportError:
        urllib2 = None

    store._em_hitl_busy = False
    store._em_hitl_pending = []
    store._em_hitl_last_result = None

    def mas_ai_get_local_window_snapshot():
        try:
            import ctypes, ntpath, sys
            from ctypes import wintypes
            if not sys.platform.startswith("win"):
                return None
            import em_runtime as _em_act_rt
            winapi = _em_act_rt.get_winapi()
            if winapi is None or winapi.user32 is None or winapi.kernel32 is None:
                return None
            u32, k32 = winapi.user32, winapi.kernel32
            hwnd = u32.GetForegroundWindow()
            length = u32.GetWindowTextLengthW(ctypes.c_void_p(hwnd)) if hwnd else 0
            if length <= 0:
                return None
            buf = ctypes.create_unicode_buffer(min(max(length + 1, 2), 513))
            u32.GetWindowTextW(ctypes.c_void_p(hwnd), buf, len(buf))
            title = buf.value.strip()
            if not title:
                return None
            w_pid = ctypes.c_ulong()
            u32.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(w_pid))
            proc_name = None
            h_proc = k32.OpenProcess(0x1000, 0, w_pid.value)
            if h_proc:
                try:
                    img_buf = ctypes.create_unicode_buffer(32768)
                    cap = wintypes.DWORD(len(img_buf))
                    if k32.QueryFullProcessImageNameW(ctypes.c_void_p(h_proc), 0, img_buf, ctypes.byref(cap)):
                        proc_name = ntpath.basename(img_buf.value)
                finally:
                    k32.CloseHandle(ctypes.c_void_p(h_proc))
            return {"window": {"title": title, "pid": int(w_pid.value), "process": proc_name}, "system": {}}
        except Exception:
            return None

    def mas_ai_find_weather(weather_name):
        name = (weather_name or "").strip().lower()
        if name in ("clear", "def"):
            return store.mas_weather_def
        try:
            if hasattr(store, "mas_isMoniAff") and not store.mas_isMoniAff(higher=True):
                return None
            weather_map = store.mas_weather.WEATHER_MAP
        except Exception:
            return None
        for key, weather in weather_map.items():
            try:
                if not getattr(weather, "unlocked", True):
                    continue
                if em_to_unicode(key).lower() == name:
                    return weather
                if em_to_unicode(getattr(weather, "weather_id", "")).lower() == name:
                    return weather
            except Exception:
                continue
        return None

    def mas_ai_resolve_song(track_name):
        attributes = {
            "piano": "FP_PIANO_COVER",
            "monika": "FP_JUST_MONIKA",
            "your_reality": "FP_YOURE_REAL",
            "silence": "FP_THIRTY_MIN_OF_SILENCE",
            "stop": "FP_NO_SONG",
        }
        attr = attributes.get((track_name or "").strip().lower())
        if attr is None:
            return (False, None)
        try:
            songs = store.songs
        except Exception:
            return (False, None)
        if not hasattr(songs, attr):
            return (False, None)
        return (True, getattr(songs, attr))

    def em_execute_actions(actions):
        """Partition actions into wardrobe batch vs interactive MAS actions."""
        raw_actions = list(actions or [])
        wardrobe_batch = []
        pending = []
        for act in raw_actions:
            if isinstance(act, basestring) and ":" in act and act.split(":", 1)[0] in ("clothes", "hair", "acs", "unwear_acs"):
                wardrobe_batch.append(act)
            elif act in ("sexting_done", "nsfw_climax"):
                climax_fn = getattr(store, "mas_ai_record_nsfw_climax", None)
                if climax_fn is not None:
                    try:
                        climax_fn()
                    except Exception:
                        pass
            else:
                pending.append(act)
        if raw_actions:
            mas_ai_log_action("client.embodiment.run", details={"actions": raw_actions})
        return wardrobe_batch, pending

    def _em_hitl_http(method, path, payload=None, timeout=12.0):
        base_url = em_backend_url()
        url = base_url + path
        headers = em_api_headers(base_url)
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        if requests is not None:
            resp = None
            try:
                if method == "GET":
                    resp = requests.get(url, headers=headers, timeout=timeout, allow_redirects=False)
                else:
                    resp = requests.post(url, data=raw, headers=headers, timeout=timeout, allow_redirects=False)
                data = None
                try:
                    data = resp.json()
                except Exception:
                    data = None
                return int(resp.status_code), data
            except Exception as exc:
                return 0, {"error": em_to_unicode(exc)}
            finally:
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass
        elif urllib2 is not None:
            h = None
            try:
                req = urllib2.Request(url, data=raw, headers=headers)
                if method != "GET":
                    req.get_method = lambda: method
                h = mas_ai_urlopen_no_redirect(req, timeout=timeout)
                code = int(h.getcode() or 200)
                body = h.read().decode("utf-8", "ignore") or "{}"
                return code, json.loads(body)
            except Exception as exc:
                return 0, {"error": em_to_unicode(exc)}
            finally:
                if h is not None:
                    try:
                        h.close()
                    except Exception:
                        pass
        return 0, {"error": u"no http client"}

    def em_fetch_pending_hitl_async(channel="mas"):
        """Non-blocking background fetch of pending /api/mcp/hitl requests."""
        store._em_hitl_busy = True

        def _worker():
            try:
                q_chan = urllib.quote(str(channel or "mas"), safe="-_.")
                code, data = _em_hitl_http("GET", "/api/mcp/hitl?channel=" + q_chan, timeout=6.0)
                if 200 <= code < 300 and hasattr(data, "get"):
                    store._em_hitl_pending = list(data.get("pending") or [])
                else:
                    store._em_hitl_pending = []
            except Exception:
                store._em_hitl_pending = []
            finally:
                store._em_hitl_busy = False
                try:
                    renpy.restart_interaction()
                except Exception:
                    pass

        t = threading.Thread(target=_worker)
        t.daemon = True
        t.start()

    def em_decide_hitl_async(request_id, approve=True, actor="mas", reason=None):
        """Non-blocking background approve/reject over /api/mcp/hitl."""
        if not request_id:
            return
        store._em_hitl_busy = True

        def _worker():
            try:
                safe_id = urllib.quote(em_to_unicode(request_id).encode("utf-8"), safe="-_.")
                suffix = "/approve" if approve else "/reject"
                payload = {"actor": str(actor or "mas")}
                if (not approve) and reason:
                    payload["reason"] = em_to_unicode(reason)[:200]
                code, data = _em_hitl_http("POST", "/api/mcp/hitl/" + safe_id + suffix, payload=payload, timeout=12.0)
                ok = (200 <= code < 300)
                store._em_hitl_last_result = (ok, u"ok" if ok else u"HTTP {}".format(code), data)
            except Exception as exc:
                store._em_hitl_last_result = (False, em_to_unicode(exc), None)
            finally:
                store._em_hitl_busy = False
                try:
                    renpy.restart_interaction()
                except Exception:
                    pass

        t = threading.Thread(target=_worker)
        t.daemon = True
        t.start()

    def _em_decide_approval_worker(item_id, approve=True, is_mcp=False):
        if not item_id:
            return (False, u"empty id")
        safe_id = urllib.quote(em_to_unicode(item_id).encode("utf-8"), safe="-_.")
        suffix = "/approve" if approve else "/reject"
        path = ("/api/mcp/hitl/" + safe_id + suffix) if is_mcp else ("/api/recipes/runs/" + safe_id + suffix)
        code, _data = _em_hitl_http("POST", path, payload={"actor": "mas"}, timeout=12.0)
        if 200 <= code < 300:
            return (True, u"ok")
        return (False, u"HTTP {}".format(code))

    def mas_ai_decide_recipe_approval(run_id, approve=True, is_mcp=False):
        if not run_id:
            return (False, u"empty run_id")
        res = mas_ai_call_with_thinking(_em_decide_approval_worker, run_id, bool(approve), bool(is_mcp))
        if getattr(store, "_mas_ai_thinking_aborted", False):
            store._mas_ai_thinking_aborted = False
            if res is None:
                return (False, em_t(u"act.err_cancelled", u"отменено пользователем"))
        if res is not None and hasattr(res, "__iter__") and not isinstance(res, basestring) and not hasattr(res, "get"):
            pair = tuple(res)
            if len(pair) == 2:
                return pair
        return (False, em_t(u"act.err_backend", u"ошибка связи с бэкендом"))

label mas_ai_do_kiss:
    python:
        _mas_ai_action_performed = False
        _mas_ai_action_denied = False
        try:
            _has_first_kiss = bool(getattr(persistent, "_mas_first_kiss", None))
            _should_fn = getattr(store, "mas_shouldKiss", None)
            _mas_ai_kiss_allowed = _has_first_kiss and (bool(_should_fn()) if callable(_should_fn) else bool(mas_isMoniEnamored(higher=True)))
        except Exception:
            _mas_ai_kiss_allowed = False
        if not _mas_ai_kiss_allowed:
            _mas_ai_action_denied = True
    if _mas_ai_action_denied:
        $ renpy.show("monika 1ekc")
        $ renpy.say(m, em_t(u"act.kiss_denied", u"Ой... Не сейчас, милый. Давай сначала побудем чуть ближе друг к другу."))
        return
    call monika_kissing_motion_short (initial_exp="6hubsa", final_exp="6tkbfu", hide_ui=False)
    $ _mas_ai_action_performed = True
    $ renpy.show("monika 1ekbfa")
    return

label mas_ai_do_hug:
    python:
        _mas_ai_action_performed = False
        _mas_ai_action_denied = False
        _mas_ai_hug_started = None
        try:
            _mas_ai_hug_allowed = mas_isMoniAff(higher=True)
        except Exception:
            _mas_ai_hug_allowed = False
        if not _mas_ai_hug_allowed:
            _mas_ai_action_denied = True
    if _mas_ai_action_denied:
        $ renpy.show("monika 1ekc")
        $ renpy.say(m, em_t(u"act.hug_denied", u"Мне бы очень хотелось обнять тебя... но давай сначала немного укрепим нашу связь?"))
        return
    call monika_holdme_prep (lullaby=MAS_HOLDME_NO_LULLABY, stop_music=False)
    $ _mas_ai_hug_started = datetime.datetime.now()
    call monika_holdme_start
    call monika_holdme_end
    python:
        if _mas_ai_hug_started is not None:
            try:
                store.mas_history._pm_holdme_adj_times(datetime.datetime.now() - _mas_ai_hug_started)
            except Exception:
                pass
        if hasattr(store, "mas_RaiseShield_dlg"):
            try:
                store.mas_RaiseShield_dlg()
            except Exception:
                pass
        _mas_ai_action_performed = True
    $ renpy.show("monika 1lubfb")
    return

label mas_ai_do_weather(weather_name):
    python:
        _mas_ai_weather_obj = None
        try:
            _mas_ai_weather_obj = mas_ai_find_weather(weather_name)
        except Exception:
            _mas_ai_weather_obj = None
    if _mas_ai_weather_obj is None:
        $ renpy.show("monika 1eka")
        $ renpy.say(m, em_t(u"act.weather_unavailable", u"Кажется, сейчас я не могу изменить погоду за окном..."))
        return
    call mas_change_weather(_mas_ai_weather_obj, by_user=True, set_persistent=True)
    $ _mas_ai_action_performed = True
    return

label mas_ai_do_islands:
    python:
        _mas_ai_action_performed = False
        _can_isl_fn = getattr(store, "mas_canShowIslands", None)
        _isl_ok = bool(_can_isl_fn(False)) if callable(_can_isl_fn) else (getattr(persistent, "_mas_islands_start_lvl", None) is not None)
    if not _isl_ok:
        $ renpy.show("monika 1eka")
        $ renpy.say(m, em_t(u"act.islands_locked", u"Я бы очень хотела показать тебе летающие острова, но мы пока их не открыли..."))
        return
    call mas_islands (scene_change=True, drop_shields=False)
    $ _mas_ai_action_performed = True
    return

label mas_ai_do_minigame(game_name):
    python:
        _mas_ai_action_performed = False
        _unlock_fn = getattr(store, "mas_isUnlockedEVL", None)
        _game_ok = True
        if game_name == "pong":
            _game_ok = bool(_unlock_fn("mas_pong")) if callable(_unlock_fn) else True
        elif game_name == "chess":
            _ch_plat_fn = getattr(getattr(store, "mas_games", None), "is_platform_good_for_chess", None)
            _game_ok = (
                (bool(_unlock_fn("mas_chess")) if callable(_unlock_fn) else True)
                and (bool(_ch_plat_fn()) if callable(_ch_plat_fn) else True)
                and (not bool(getattr(persistent, "_mas_chess_timed_disable", False)))
            )
        elif game_name == "nou":
            _game_ok = bool(_unlock_fn("mas_nou_game_start")) if callable(_unlock_fn) else True
        elif game_name == "hangman":
            _game_ok = bool(_unlock_fn("mas_hangman")) if callable(_unlock_fn) else True
        else:
            _game_ok = False
    if not _game_ok:
        return
    if game_name == "pong":
        call mas_pong
    elif game_name == "chess":
        call mas_chess
    elif game_name == "nou":
        call mas_nou_game_start
    elif game_name == "hangman":
        call mas_hangman
    $ _mas_ai_action_performed = True
    return

label mas_ai_do_music(track_name):
    python:
        _mas_ai_action_performed = False
        _mas_ai_music_found, _mas_ai_song = mas_ai_resolve_song(track_name)
    if not _mas_ai_music_found:
        $ renpy.show("monika 1eka")
        $ renpy.say(m, em_t(u"act.music_unavailable", u"Кажется, эта мелодия сейчас недоступна..."))
        return
    $ store.mas_play_song(_mas_ai_song, fadein=1.0, set_per=True)
    $ _mas_ai_action_performed = True
    return

label mas_ai_do_clothes:
    $ _mas_ai_action_performed = False
    call em_trigger_change_clothes("mas_pick_a_clothes")
    $ _mas_ai_action_performed = True
    return

label mas_ai_do_hair:
    $ _mas_ai_action_performed = False
    call em_trigger_change_hair("mas_pick_a_clothes")
    $ _mas_ai_action_performed = True
    return

label mas_ai_run_actions(actions):
    python:
        _em_wardrobe_batch, _em_pending_actions = em_execute_actions(actions)
    if _em_wardrobe_batch and renpy.has_label("mas_ai_autonomous_wardrobe_change"):
        call mas_ai_autonomous_wardrobe_change(_em_wardrobe_batch)
    while _em_pending_actions:
        $ _em_act = _em_pending_actions.pop(0)
        if _em_act == "islands":
            $ _em_act_choice = renpy.display_menu([
                (em_t(u"act.menu_islands_q", u"Пойти вместе с Моникой посмотреть на летающие острова?"), "yes"),
                (em_t(u"act.menu_stay_room", u"Остаться в комнате"), "no"),
            ])
            if _em_act_choice == "yes":
                call mas_ai_do_islands
        elif _em_act == "clothes":
            $ _em_act_choice = renpy.display_menu([
                (em_t(u"act.menu_clothes_q", u"Подобрать Монике наряд?"), "yes"),
                (em_t(u"act.menu_not_now", u"Не сейчас"), "no"),
            ])
            if _em_act_choice == "yes":
                call mas_ai_do_clothes
        elif _em_act == "hair":
            $ _em_act_choice = renpy.display_menu([
                (em_t(u"act.menu_hair_q", u"Сменить Монике причёску?"), "yes"),
                (em_t(u"act.menu_not_now", u"Не сейчас"), "no"),
            ])
            if _em_act_choice == "yes":
                call mas_ai_do_hair
        elif _em_act == "kiss":
            call mas_ai_do_kiss
        elif _em_act in ("hug", "holdme"):
            call mas_ai_do_hug
        elif isinstance(_em_act, basestring) and _em_act.startswith("minigame:"):
            $ _em_game = _em_act.split(":", 1)[1]
            $ _em_act_choice = renpy.display_menu([
                (em_t(u"act.menu_minigame_q", u"Сыграть с Моникой в игру?"), "yes"),
                (em_t(u"act.menu_not_now", u"Не сейчас"), "no"),
            ])
            if _em_act_choice == "yes":
                call mas_ai_do_minigame(_em_game)
        elif isinstance(_em_act, basestring) and _em_act.startswith("weather:"):
            $ _em_weather_arg = _em_act.split(":", 1)[1]
            call mas_ai_do_weather(_em_weather_arg)
        elif isinstance(_em_act, basestring) and _em_act.startswith("music:"):
            $ _em_music_arg = _em_act.split(":", 1)[1]
            call mas_ai_do_music(_em_music_arg)
    return

label mas_ai_handle_recipe_approvals(approvals=None):
    $ renpy.dynamic("_rcp_queue", "_rcp_item", "_rcp_id", "_rcp_is_mcp", "_rcp_title", "_rcp_tools", "_rcp_raw_tools", "_rcp_tools_list", "_rcp_ok", "_rcp_err")
    $ _rcp_queue = list(approvals) if (approvals and hasattr(approvals, "__iter__") and not isinstance(approvals, basestring) and not hasattr(approvals, "get")) else []
    $ _rcp_item = None
    $ _rcp_id = None
    $ _rcp_is_mcp = False
    $ _rcp_title = u""
    $ _rcp_tools = u""
    $ _rcp_raw_tools = []
    $ _rcp_tools_list = []
    $ _rcp_ok = False
    $ _rcp_err = u""
    while _rcp_queue:
        $ _rcp_item = _rcp_queue.pop(0)
        if hasattr(_rcp_item, "get"):
            $ _rcp_is_mcp = bool(_rcp_item.get("request_id") and not _rcp_item.get("run_id"))
            $ _rcp_id = _rcp_item.get("request_id") or _rcp_item.get("run_id") or ""
            $ _rcp_title = mas_ai_prepare_for_renpy(_rcp_item.get("recipe_title") or _rcp_item.get("tool_name") or _rcp_item.get("recipe_id") or em_t(u"act.rcp_default_title", u"Фоновая задача"))
            $ _rcp_raw_tools = _rcp_item.get("mutating_tools") or []
            $ _rcp_tools_list = [em_to_unicode(t) for t in _rcp_raw_tools] if (hasattr(_rcp_raw_tools, "__iter__") and not isinstance(_rcp_raw_tools, basestring) and not hasattr(_rcp_raw_tools, "get")) else []
            $ _rcp_tools = mas_ai_prepare_for_renpy(u", ".join(_rcp_tools_list) or _rcp_item.get("server_id") or em_t(u"act.rcp_default_tools", u"запись/действие"))
            if _rcp_id:
                $ renpy.show("monika 1eua")
                $ renpy.say(m, em_t(u"act.rcp_confirm_prompt", u"Чтобы выполнить задачу «{title}», мне нужно твоё разрешение на: {tools}. Подтвердишь запуск?").format(title=_rcp_title, tools=_rcp_tools))
                $ _rcp_choice = renpy.display_menu([
                    (em_t(u"act.rcp_approve", u"Одобрить и запустить"), "approve"),
                    (em_t(u"act.rcp_decline", u"Отклонить"), "decline"),
                    (em_t(u"act.rcp_later", u"Решу позже (Dashboard / Telegram)"), "later"),
                ])
                if _rcp_choice == "approve":
                    $ _rcp_ok, _rcp_err = mas_ai_decide_recipe_approval(_rcp_id, True, is_mcp=_rcp_is_mcp)
                    if _rcp_ok:
                        $ renpy.show("monika 1hua")
                        $ renpy.say(m, em_t(u"act.rcp_approved", u"Спасибо! Я запустила задачу и расскажу о результате, как только всё будет готово."))
                    else:
                        $ _rcp_err = mas_ai_prepare_for_renpy(_rcp_err or em_t(u"act.rcp_err_network", u"ошибка сети"))
                        $ renpy.show("monika 1eka")
                        $ renpy.say(m, em_t(u"act.rcp_approve_failed", u"Не получилось подтвердить прямо сейчас ({err}). Можешь одобрить через Dashboard или Telegram.").format(err=_rcp_err))
                elif _rcp_choice == "decline":
                    $ _rcp_ok, _rcp_err = mas_ai_decide_recipe_approval(_rcp_id, False, is_mcp=_rcp_is_mcp)
                    $ renpy.show("monika 1eka")
                    $ renpy.say(m, em_t(u"act.rcp_declined", u"Хорошо, отменяю эту задачу."))
                else:
                    $ renpy.show("monika 1eua")
                    $ renpy.say(m, em_t(u"act.rcp_later_ack", u"Договорились, оставлю запрос ждать твоего решения."))
    return
