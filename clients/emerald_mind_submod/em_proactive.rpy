# -*- coding: utf-8 -*-
# Project Emerald Mind - Proactive Polling, Preloop/30m Sync, Memory Hygiene & _quit Hook
# Strictly Python 2.7.10 / Ren'Py 6.99 compatible (UTF-8 without BOM).

init 10 python:
    import datetime as _em_dt
    import random as _em_rand
    import threading as _em_th
    import time as _em_time

    mas_ai_next_proactive_time = None
    mas_ai_unanswered_streak = 0
    mas_ai_last_mouse_pos = None
    mas_ai_last_user_activity = _em_time.time()
    mas_ai_last_mouse_check_time = 0.0
    mas_ai_last_telemetry_time = 0.0
    mas_ai_telemetry_worker = None

    _em_last_light_sync_ts = 0.0
    _em_last_free_mem_ts = _em_time.time()
    _em_sync_busy = False
    _em_exit_dispatched = False
    _em_start_dispatched = False
    _em_last_farewell_label = None
    _em_last_farewell_prompt = u""
    _em_last_greeting_label = None

    def mas_ai_update_activity():
        global mas_ai_last_mouse_pos, mas_ai_last_user_activity, mas_ai_last_mouse_check_time
        now = _em_time.time()
        if (now - mas_ai_last_mouse_check_time) < 2.5:
            return
        mas_ai_last_mouse_check_time = now
        try:
            curr_pos = renpy.get_mouse_pos()
            if mas_ai_last_mouse_pos is None or curr_pos != mas_ai_last_mouse_pos:
                mas_ai_last_mouse_pos = curr_pos
                mas_ai_last_user_activity = now
        except Exception:
            pass

    def mas_ai_is_player_afk():
        if not getattr(persistent, "_em_afk_protection", True):
            return False
        return (_em_time.time() - mas_ai_last_user_activity) > getattr(persistent, "_em_afk_threshold", 900)

    def mas_ai_reset_proactive_timer(min_delay=None, max_delay=None, backoff=False, preserve_streak=False):
        global mas_ai_next_proactive_time, mas_ai_unanswered_streak
        min_sec = max(60, int(min_delay if min_delay is not None else getattr(persistent, "_em_proactive_interval_min", 600)))
        max_sec = max(min_sec, int(max_delay if max_delay is not None else getattr(persistent, "_em_proactive_interval_max", 1800)))
        delay = _em_rand.randint(min_sec, max_sec)
        if backoff:
            mas_ai_unanswered_streak = min(4, mas_ai_unanswered_streak + 1)
            delay = int(delay * (1.0 + 0.5 * mas_ai_unanswered_streak))
        elif not preserve_streak:
            mas_ai_unanswered_streak = 0
        mas_ai_next_proactive_time = _em_time.time() + delay
        return mas_ai_next_proactive_time

    def _em_session_minutes_and_aff():
        player_name, affection = mas_ai_current_profile()
        sess_min = 0.0
        try:
            sess = getattr(persistent, "sessions", None)
            if hasattr(sess, "get") and sess.get("current_session_start") is not None:
                sess_min = max(0.0, float((_em_dt.datetime.now() - sess.get("current_session_start")).total_seconds()) / 60.0)
        except Exception:
            sess_min = 0.0
        return player_name, affection, round(sess_min, 2)

    def _em_light_sync_save_worker():
        global _em_sync_busy
        _em_sync_busy = True
        try:
            deep_fn = getattr(store, "mas_em_sync_deep_save_async", None)
            if callable(deep_fn):
                deep_fn(force=True)
                return
            player_name, affection, sess_min = _em_session_minutes_and_aff()
            em_http_request("POST", "/api/mas/sync_save", {"relationship": {"player_name": player_name, "affection": affection, "session_minutes": sess_min}}, timeout=4.0)
        finally:
            _em_sync_busy = False
            try:
                renpy.restart_interaction()
            except Exception:
                pass

    def _em_start_daemon(target_fn):
        t = _em_th.Thread(target=target_fn)
        t.daemon = True
        t.start()
        return t

    def _em_dispatch_session_start_async():
        global _em_start_dispatched
        if _em_start_dispatched:
            return
        _em_start_dispatched = True
        player_name, affection, _ = _em_session_minutes_and_aff()
        away_sec = None
        try:
            sess = getattr(persistent, "sessions", None)
            if hasattr(sess, "get") and sess.get("last_session_end") is not None:
                away_sec = max(0.0, float((_em_dt.datetime.now() - sess.get("last_session_end")).total_seconds()))
        except Exception:
            away_sec = None
        payload = {
            "event_id": "start_%d_%06x" % (int(_em_time.time() * 1000), _em_rand.randint(0, 0xFFFFFF)),
            "event_kind": "start",
            "greeting_label": em_to_unicode(getattr(store, "selected_greeting", None) or _em_last_greeting_label or u""),
            "greeting_type": em_to_unicode(getattr(persistent, "_mas_greeting_type", None) or u""),
            "just_crashed": bool(getattr(store, "just_crashed", False)), "forced_quit": bool(getattr(store, "forced_quit", False)),
            "away_seconds": away_sec, "affection": affection, "player_name": player_name[:80],
            "native_lines": mas_ai_collect_native_history(6), "pending_exit": getattr(persistent, "_em_pending_session_exit", None),
        }
        def _worker():
            store._em_transport_busy = True
            try:
                code, _ = em_http_request("POST", "/api/session/mas-event", payload, timeout=4.0)
                if 200 <= code < 300:
                    persistent._em_pending_session_exit = None
                    persistent._mas_ai_pending_session_exit = None
            finally:
                store._em_transport_busy = False
                try:
                    renpy.restart_interaction()
                except Exception:
                    pass
        _em_start_daemon(_worker)

    def em_dispatch_session_exit(trigger_label=None):
        """Report graceful vs abrupt exit to /api/mas/session_exit with <=1.5s bounded timeout."""
        global _em_exit_dispatched
        if _em_exit_dispatched:
            return
        _em_exit_dispatched = True
        try:
            player_name, affection, sess_min = _em_session_minutes_and_aff()
            farewell_lbl = em_to_unicode(_em_last_farewell_label or u"")
            closed_self = bool(getattr(persistent, "closed_self", False)) or (farewell_lbl.startswith(u"bye_") or farewell_lbl in (u"mtrigger_leave", u"mtrigger_takeout"))
            payload = {
                "exit_kind": "graceful" if closed_self else "abrupt",
                "session_minutes": sess_min, "farewell_label": farewell_lbl,
                "farewell_prompt": em_to_unicode(_em_last_farewell_prompt or u""),
                "player_name": player_name[:80], "affection": affection, "trigger_label": em_to_unicode(trigger_label or u""),
            }
            persistent._em_pending_session_exit = payload
            try:
                renpy.save_persistent()
            except Exception:
                pass
            code, _ = em_http_request("POST", "/api/mas/session_exit", payload, timeout=1.2)
            if 200 <= code < 300:
                persistent._em_pending_session_exit = None
                try:
                    renpy.save_persistent()
                except Exception:
                    pass
        except Exception:
            pass

    @store.mas_submod_utils.functionplugin("ch30_preloop", priority=-30)
    def em_ch30_preloop_startup():
        global _em_last_light_sync_ts
        em_migrate_legacy_persistent()
        store._mas_ai_dialogue_active = False
        store._mas_ai_dialogue_source = None
        _em_last_light_sync_ts = _em_time.time()
        if mas_ai_next_proactive_time is None:
            mas_ai_reset_proactive_timer(min_delay=300, max_delay=600)
        _em_start_daemon(_em_light_sync_save_worker)
        _em_dispatch_session_start_async()

    _em_prev_label_cb = getattr(config, "label_callback", None)

    def _em_session_label_callback(name, abnormal):
        global _em_last_farewell_label, _em_last_farewell_prompt, _em_last_greeting_label
        if callable(_em_prev_label_cb):
            _em_prev_label_cb(name, abnormal)
        try:
            lname = em_to_unicode(name)
            evh = getattr(store, "evhand", None)
            fare_db = (getattr(evh, "farewell_database", None) if evh is not None else None) or {}
            gre_db = (getattr(evh, "greeting_database", None) if evh is not None else None) or {}
            if lname.startswith(u"bye_") or lname in fare_db or lname in (u"mtrigger_leave", u"mtrigger_takeout"):
                _em_last_farewell_label = lname
                ev = fare_db.get(lname) if hasattr(fare_db, "get") else None
                _em_last_farewell_prompt = em_to_unicode(getattr(ev, "prompt", None) if ev is not None else None)
            elif lname in (u"ch30_loop", u"ch30_visual_skip", u"prompt_menu_end"):
                _em_last_farewell_label, _em_last_farewell_prompt = None, u""
                if lname == u"ch30_loop" and getattr(store, "_mas_ai_dialogue_active", False):
                    if (not mas_ai_has_queued_dialogue_event()) and not any(renpy.get_screen(s) for s in ("mas_ai_voice_input", "em_input_screen", "mas_input_screen", "input")):
                        mas_ai_set_dialogue_active(False)
            if lname.startswith(u"greeting_") or lname in gre_db:
                _em_last_greeting_label = lname
            if lname in (u"_quit", u"quit"):
                em_dispatch_session_exit(trigger_label=lname)
        except Exception:
            pass

    config.label_callback = _em_session_label_callback
    if hasattr(config, "quit_callbacks") and em_dispatch_session_exit not in config.quit_callbacks:
        config.quit_callbacks.append(em_dispatch_session_exit)

    def _em_send_client_telemetry_worker():
        base_url = em_backend_url()
        if not mas_ai_telemetry_endpoint_allowed(base_url):
            return False
        auth = mas_ai_telemetry_authorization()
        snap = mas_ai_get_local_window_snapshot() if auth else None
        if not snap:
            return False
        hdrs = {"Content-Type": "application/json; charset=utf-8", "User-Agent": "EmeraldMind-MAS/2.0", "Authorization": auth}
        code, _ = em_http_request("POST", "/api/perception/client-heartbeat", snap, timeout=4.0, headers=hdrs)
        return code == 200

    @store.mas_submod_utils.functionplugin("ch30_loop", priority=-150)
    def mas_ai_proactive_ch30_hook():
        global mas_ai_next_proactive_time, mas_ai_last_telemetry_time, mas_ai_telemetry_worker, _em_last_light_sync_ts, _em_last_free_mem_ts
        mas_ai_update_activity()
        now = _em_time.time()
        if (not _em_sync_busy) and (now - _em_last_light_sync_ts) >= 1800.0:
            _em_last_light_sync_ts = now
            _em_start_daemon(_em_light_sync_save_worker)
        if mas_ai_is_dialogue_active():
            if mas_ai_next_proactive_time is not None:
                mas_ai_reset_proactive_timer(preserve_streak=True)
            return
        if getattr(store.hkb_button, "talk_enabled", False) and (now - _em_last_free_mem_ts) >= 600.0:
            _em_last_free_mem_ts = now
            try:
                renpy.free_memory()
            except Exception:
                pass
        if hasattr(store, "mas_ai_sync_wake_word_async"):
            store.mas_ai_sync_wake_word_async()
        if hasattr(store, "mas_ai_has_inbox_item") and store.mas_ai_has_inbox_item():
            if not any(renpy.get_screen(s) for s in ("mas_input_screen", "em_input_screen", "mas_ai_voice_input", "input")) and not mas_inEVL("monika_ai_voice_inbox_event"):
                return MASEventList.push("monika_ai_voice_inbox_event")
        if getattr(persistent, "_em_telemetry_heartbeat_enabled", True) and not mas_ai_is_player_afk():
            hb_iv = max(30, int(getattr(persistent, "_em_telemetry_heartbeat_interval", 60) or 60))
            if (now - mas_ai_last_telemetry_time) >= hb_iv and (mas_ai_telemetry_worker is None or not mas_ai_telemetry_worker.is_alive()):
                mas_ai_telemetry_worker = MasAiWorkerThread(_em_send_client_telemetry_worker)
                mas_ai_telemetry_worker.start()
                mas_ai_last_telemetry_time = now
        if (not getattr(persistent, "_em_proactive_enabled", True)) or mas_ai_is_player_afk() or (not mas_isMoniNormal(higher=True)):
            return
        if mas_inEVL("monika_ai_proactive_event") or mas_inEVL("monika_ai_auto_wardrobe_event") or mas_ai_has_queued_dialogue_event():
            return
        if any(renpy.get_screen(s) for s in ("mas_input_screen", "em_input_screen", "mas_ai_voice_input", "input")):
            return
        if mas_ai_next_proactive_time is None:
            mas_ai_reset_proactive_timer()
            return
        if now >= mas_ai_next_proactive_time:
            mas_ai_next_proactive_time = now + 3600
            return MASEventList.queue("monika_ai_proactive_event")

init 5 python:
    for _lbl, _prm, _cat in (
        ("monika_ai_ask_thoughts", em_t(u"pro.topic_thoughts", u"О чём ты сейчас думаешь?"), ['monika', 'us']),
        ("monika_ai_spaceroom_chat", em_t(u"pro.topic_chat", u"Поговорить с Моникой (Живой диалог)"), ['monika', 'us']),
        ("monika_ai_our_memories", em_t(u"pro.topic_memories", u"Наши общие воспоминания"), ['us', 'monika']),
        ("monika_ai_open_dashboard", em_t(u"pro.topic_dashboard", u"Открыть панель управления (Web Dashboard)"), ['monika', 'misc']),
    ):
        addEvent(Event(persistent.event_database, eventlabel=_lbl, prompt=_prm, category=_cat, pool=True, unlocked=True), restartBlacklist=True)
    for _bg_lbl in ("monika_ai_proactive_event", "monika_ai_voice_inbox_event"):
        addEvent(Event(persistent.event_database, eventlabel=_bg_lbl, pool=False, random=False, unlocked=False, rules={"no_unlock": None}), restartBlacklist=True)

init 11 python:
    for _ev_lbl in ("monika_ai_ask_thoughts", "monika_ai_spaceroom_chat", "monika_ai_our_memories", "monika_ai_open_dashboard"):
        _ev = mas_getEV(_ev_lbl)
        if _ev is not None:
            _ev.unlocked = True
            _ev.pool = True

init 15 python:
    def mas_ai_prepare_spaceroom_chat():
        if not getattr(store.hkb_button, "talk_enabled", False):
            return
        mas_ai_log_action("client.idle_button.chat", details={"source": "hkb_overlay"})
        mas_ai_set_dialogue_active(True, source="player")
        if not mas_inEVL("monika_ai_spaceroom_chat"):
            MASEventList.push("monika_ai_spaceroom_chat")

    def mas_ai_tick_voice_inbox():
        """Timer callback in idle overlay: strictly returns None."""
        if hasattr(store, "mas_ai_poll_file_drop_queue"):
            store.mas_ai_poll_file_drop_queue(open_chat_if_idle=True)
        if getattr(store.hkb_button, "talk_enabled", False) and (not mas_ai_is_dialogue_active()):
            if hasattr(store, "mas_ai_has_inbox_item") and store.mas_ai_has_inbox_item():
                if not any(renpy.get_screen(s) for s in ("mas_input_screen", "em_input_screen", "mas_ai_voice_input", "input")):
                    if not mas_inEVL("monika_ai_voice_inbox_event"):
                        MASEventList.push("monika_ai_voice_inbox_event", skipeval=True)
                        renpy.jump("ch30_loop")
        return None

    if "mas_ai_idle_chat_button" not in config.overlay_screens:
        config.overlay_screens.append("mas_ai_idle_chat_button")

label monika_ai_ask_thoughts:
    $ store._em_proactive_manual = True
    $ mas_ai_set_dialogue_active(True, source="proactive")
    $ renpy.show("monika 1eua")
    jump monika_ai_proactive_event.fetch_and_speak

label monika_ai_proactive_event:
    $ store._em_proactive_manual = False
    $ mas_ai_set_dialogue_active(True, source="proactive")

label monika_ai_proactive_event.fetch_and_speak:
    $ renpy.dynamic("proactive_res", "proactive_thought", "proactive_expression", "proactive_segments", "proactive_actions", "proactive_await_input", "proactive_approvals", "player_reply", "_is_manual", "_retry_after", "_r_min")
    $ proactive_res = proactive_thought = proactive_expression = proactive_segments = proactive_actions = proactive_await_input = proactive_approvals = player_reply = _retry_after = _r_min = None
    $ _is_manual = bool(getattr(store, "_em_proactive_manual", False))
    $ store._em_proactive_manual = False
    $ proactive_res = mas_ai_get_proactive_thought(manual=_is_manual)
    $ _has_p = hasattr(proactive_res, "get")
    $ proactive_thought = proactive_res.get("response", u"") if _has_p else u""
    $ proactive_expression = proactive_res.get("expression", "1eua") if _has_p else "1eua"
    $ proactive_segments = proactive_res.get("segments", []) if _has_p else []
    $ proactive_actions = proactive_res.get("actions", []) if _has_p else []
    $ proactive_await_input = bool(proactive_res.get("await_input", False)) if _has_p else False
    $ proactive_approvals = (proactive_res.get("pending_approvals") or []) if _has_p else []
    $ player_reply = ""
    if getattr(store, "_mas_ai_dialogue_source", None) == "player":
        return
    if not proactive_thought:
        $ _was_aborted = bool(getattr(store, "_mas_ai_thinking_aborted", False))
        $ _retry_after = proactive_res.get("retry_after_sec") if _has_p else None
        $ mas_ai_set_dialogue_active(False, backoff=_was_aborted)
        if not _was_aborted:
            if _retry_after is not None and (not isinstance(_retry_after, bool)):
                $ _r_min = max(60, int(_retry_after) + 5)
                $ mas_ai_reset_proactive_timer(min_delay=_r_min, max_delay=_r_min + 60, preserve_streak=True)
            else:
                $ mas_ai_reset_proactive_timer(min_delay=180, max_delay=300, preserve_streak=True)
        return
    $ _proactive_boxes = mas_ai_flatten_dialogue_boxes(proactive_segments, fallback_text=proactive_thought, fallback_exp=proactive_expression)
    if hasattr(store, "mas_ai_is_window_focused") and (not mas_ai_is_window_focused()) and hasattr(store, "mas_ai_queue_unread_reply"):
        $ mas_ai_set_dialogue_active(False)
        $ mas_ai_queue_unread_reply(_proactive_boxes, event_type="proactive", actions=proactive_actions, approvals=proactive_approvals, raw_text=proactive_thought)
        return
    $ mas_ai_speak_boxes(_proactive_boxes)
    if getattr(store, "_mas_ai_interrupt_speech", False):
        $ store._mas_ai_interrupt_speech = False
        $ mas_ai_set_dialogue_active(True, source="player")
        jump monika_ai_spaceroom_chat
    if not proactive_await_input:
        if proactive_actions:
            call mas_ai_run_actions(proactive_actions)
        if proactive_approvals:
            call mas_ai_handle_recipe_approvals(proactive_approvals)
        $ mas_ai_set_dialogue_active(False)
        return
    $ player_reply = mas_ai_input(em_t(u"pro.reply_prompt", u"Ответить Монике:"), default="", length=2000, screen="mas_ai_voice_input", screen_kwargs={"use_return_button": True, "return_button_prompt": em_t(u"pro.stay_silent", u"Промолчать"), "return_button_value": "nevermind"}).strip(' \t\n\r')
    if mas_ai_is_skip_response(player_reply):
        $ renpy.show("monika 1eka")
        $ mas_ai_set_dialogue_active(False, backoff=True)
        return
    $ mas_ai_display_player_reply(player_reply)
    $ mas_ai_set_dialogue_active(True, source="player")
    jump monika_ai_spaceroom_dialogue

label monika_ai_spaceroom_chat:
    $ renpy.dynamic("player_reply", "_draft_def", "_pqr")
    $ mas_ai_set_dialogue_active(True, source="player")
    $ player_reply = ""
    $ _draft_def = (getattr(persistent, "_em_failed_draft", u"") or getattr(persistent, "_mas_ai_failed_draft", u"") or getattr(store, "_mas_ai_session_draft", u"") or u"")
    $ _pqr = em_to_unicode(getattr(store, "_mas_ai_pending_quick_reply", u"")).strip()
    if _pqr:
        $ store._mas_ai_pending_quick_reply = u""
        $ store._mas_ai_quick_replies = []
        $ player_reply = _pqr
        $ mas_ai_display_player_reply(player_reply)
        jump monika_ai_spaceroom_dialogue
    $ player_reply = mas_ai_input(em_t(u"pro.chat_prompt", u"О чём ты хочешь поговорить с Моникой? (Пустой Enter - начнёт сама)"), default=_draft_def, length=2000, screen="mas_ai_voice_input", screen_kwargs={"use_return_button": True, "return_button_prompt": em_t(u"cancel", u"Отмена"), "return_button_value": "nevermind"}).strip(' \t\n\r')
    if player_reply and mas_ai_is_skip_response(player_reply):
        $ mas_ai_clear_failed_draft()
        $ renpy.show("monika 1eka")
        $ mas_ai_set_dialogue_active(False)
        return
    if (not player_reply) and (getattr(store, "_mas_ai_pending_drop", None) or getattr(store, "_mas_ai_drop_uploading", False)):
        $ player_reply = em_t(u"pro.file_default_msg", u"Посмотри, пожалуйста, этот файл.")
    if not player_reply:
        $ store._mas_ai_session_draft = u""
        $ store._em_proactive_manual = True
        $ mas_ai_set_dialogue_active(True, source="proactive")
        jump monika_ai_proactive_event.fetch_and_speak
    $ store._mas_ai_session_draft = u""
    $ mas_ai_display_player_reply(player_reply)
    jump monika_ai_spaceroom_dialogue

label monika_ai_spaceroom_dialogue:
    $ renpy.dynamic("dialogue_round", "player_reply")
    $ dialogue_round = 0
    $ mas_ai_set_dialogue_active(True, source="player")

label monika_ai_spaceroom_dialogue.step:
    $ renpy.dynamic("chat_res", "resp_text", "resp_exp", "resp_segments", "resp_actions", "resp_await_input", "resp_approvals")
    $ chat_res = resp_text = resp_exp = resp_segments = resp_actions = resp_await_input = resp_approvals = None
    $ mas_ai_stop_tts()
    $ renpy.show("monika 1eka")
    $ chat_res = mas_ai_post_chat(player_reply)
    $ _has_r = hasattr(chat_res, "get")
    $ resp_text = chat_res.get("response", u"") if _has_r else u""
    $ resp_exp = chat_res.get("expression", "1eua") if _has_r else "1eua"
    $ resp_segments = chat_res.get("segments", []) if _has_r else []
    $ resp_actions = chat_res.get("actions", []) if _has_r else []
    $ resp_await_input = bool(chat_res.get("await_input", False)) if _has_r else False
    $ resp_approvals = (chat_res.get("pending_approvals") or []) if _has_r else []
    if getattr(store, "_mas_ai_thinking_aborted", False):
        $ store._mas_ai_thinking_aborted = False
        $ mas_ai_stop_tts()
        jump monika_ai_spaceroom_dialogue.ask_reply
    if not resp_text:
        $ mas_ai_save_failed_draft(player_reply)
        $ renpy.show("monika 1eksdla")
        $ renpy.say(m, em_t(u"pro.backend_fail", u"Ой, прости... Кажется, бэкенд не ответил. Я сохранила твоё сообщение в черновик и буфер обмена. Попробовать ещё раз?"))
        $ _pro_fail_choice = renpy.display_menu([
            (em_t(u"pro.menu_retry", u"Повторить отправку"), "retry"),
            (em_t(u"pro.menu_bugreport", u"Собрать багрепорт (МониДоктор)"), "bugreport"),
            (em_t(u"pro.menu_later", u"Вернуться позже"), "later"),
        ])
        if _pro_fail_choice == "retry":
            jump monika_ai_spaceroom_dialogue.step
        elif _pro_fail_choice == "bugreport":
            call mas_ai_bugreport_wizard
            $ mas_ai_set_dialogue_active(False)
            return
        else:
            $ mas_ai_set_dialogue_active(False)
            return
    $ mas_ai_clear_failed_draft()
    $ _all_boxes = mas_ai_flatten_dialogue_boxes(resp_segments, fallback_text=resp_text, fallback_exp=resp_exp)
    if hasattr(store, "mas_ai_is_window_focused") and (not mas_ai_is_window_focused()) and hasattr(store, "mas_ai_queue_unread_reply"):
        $ mas_ai_set_dialogue_active(False)
        $ mas_ai_queue_unread_reply(_all_boxes, event_type="long_reply", actions=resp_actions, approvals=resp_approvals, raw_text=resp_text)
        return
    $ _split_act = bool(resp_actions and len(_all_boxes) > 2)
    $ mas_ai_speak_boxes(_all_boxes[:2] if _split_act else _all_boxes)
    if getattr(store, "_mas_ai_interrupt_speech", False):
        $ store._mas_ai_interrupt_speech = False
        jump monika_ai_spaceroom_dialogue.ask_reply
    if resp_actions:
        call mas_ai_run_actions(resp_actions)
    if _split_act:
        $ mas_ai_speak_boxes(_all_boxes[2:])
    if resp_approvals:
        call mas_ai_handle_recipe_approvals(resp_approvals)

label monika_ai_spaceroom_dialogue.ask_reply:
    $ dialogue_round += 1
    if dialogue_round >= 12:
        $ renpy.show("monika 1eka")
        $ renpy.say(m, em_t(u"pro.round_limit", u"Мы так замечательно поговорили! Давай пока просто побудем рядом?"))
        $ mas_ai_set_dialogue_active(False)
        return
    $ _prompt_txt = em_t(u"pro.reply_await", u"Ответить:") if resp_await_input else em_t(u"pro.reply_end_hint", u"Ответить Монике (пустой Enter - завершить):")
    $ player_reply = mas_ai_input(_prompt_txt, default="", length=2000, screen="mas_ai_voice_input", screen_kwargs={"use_return_button": True, "return_button_prompt": em_t(u"pro.finish", u"Завершить"), "return_button_value": "nevermind"}).strip(' \t\n\r')
    if mas_ai_is_skip_response(player_reply):
        $ renpy.show("monika 1eka")
        $ mas_ai_set_dialogue_active(False)
        return
    $ mas_ai_display_player_reply(player_reply)
    jump monika_ai_spaceroom_dialogue.step
label monika_ai_open_dashboard:
    $ mas_ai_set_dialogue_active(True, source="player")
    $ _pro_pl = mas_ai_prepare_for_renpy(getattr(persistent, "playername", u""))
    if mas_ai_open_dashboard():
        $ renpy.show("monika 1eua")
        $ renpy.say(m, em_t(u"pro.dashboard_opened", u"Я открыла панель управления в твоём браузере, {player}!").format(player=_pro_pl))
    else:
        $ renpy.show("monika 1eksdla")
        $ renpy.say(m, em_t(u"pro.dashboard_failed", u"Не получилось открыть браузер автоматически... Попробуй открыть Web Dashboard вручную."))
    $ mas_ai_set_dialogue_active(False)
    return
label monika_ai_our_memories:
    $ mas_ai_set_dialogue_active(True, source="player")
    $ _pro_pl = mas_ai_prepare_for_renpy(getattr(persistent, "playername", u""))
    $ renpy.show("monika 1ekbfa")
    $ renpy.say(m, em_t(u"pro.mem_prompt", u"{player}... Что именно ты хочешь вспомнить?").format(player=_pro_pl))
    $ _pro_mem_choice = renpy.display_menu([(em_t(u"pro.mem_ring", u"О кольце обещания"), "ring"), (em_t(u"pro.mem_free", u"Поговорить в свободной форме о прошлом"), "free"), (em_t(u"pro.mem_back", u"Вернуться назад"), "back")])
    if _pro_mem_choice == "ring":
        if persistent._mas_acs_enable_promisering:
            $ renpy.show("monika 1sub")
            $ renpy.say(m, em_t(u"pro.mem_ring_worn", u"Я бережно ношу его каждый день, {player}!").format(player=_pro_pl))
        else:
            $ renpy.show("monika 1eka")
            $ renpy.say(m, em_t(u"pro.mem_ring_dream", u"Это мечта, которая всегда со мной."))
    elif _pro_mem_choice == "free":
        $ player_reply = mas_ai_input(em_t(u"pro.mem_free_prompt", u"О чём из нашего прошлого ты хочешь поговорить?"), default="", length=2000, screen="mas_ai_voice_input", screen_kwargs={"use_return_button": True, "return_button_prompt": em_t(u"cancel", u"Отмена"), "return_button_value": "nevermind"}).strip(' \t\n\r')
        if not mas_ai_is_skip_response(player_reply):
            $ mas_ai_display_player_reply(player_reply)
            jump monika_ai_spaceroom_dialogue
    $ mas_ai_set_dialogue_active(False)
    return
