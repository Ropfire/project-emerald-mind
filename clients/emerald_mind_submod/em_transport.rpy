# -*- coding: utf-8 -*-
# Project Emerald Mind - HTTP/SSE Transport, Live Thinking & Dialogue State Sync
# Strictly Python 2.7.10 / Ren'Py 6.99 compatible (UTF-8 without BOM).

init -4 python:
    import random
    import threading
    import time

    try:
        import em_client_lib as _em_lib
    except ImportError:
        _em_lib = None

    try:
        import em_runtime as _em_tr_rt
    except ImportError:
        _em_tr_rt = None

    def _em_tr_get_rt():
        global _em_tr_rt
        if _em_tr_rt is None:
            try:
                import em_runtime as _em_tr_rt
            except ImportError:
                return None
        return _em_tr_rt

    def _em_tr_dlg_cond():
        rt = _em_tr_get_rt()
        if rt is None:
            return None
        cond = rt.get_handle("dlg_sync_cond", None)
        if cond is None:
            cond = threading.Condition(rt.get_lock("dlg_sync"))
            rt.set_handle("dlg_sync_cond", cond)
        return cond

    store._mas_ai_dialogue_active = False
    store._mas_ai_dialogue_source = None
    store._mas_ai_thinking_detail = u""
    store._mas_ai_thinking_aborted = False
    store._em_transport_busy = False

    _em_thinking_box = [u""]
    _em_thinking_tick_seen = [u""]

    _EM_DIALOGUE_EVENT_LABELS = (
        "monika_ai_spaceroom_chat", "monika_ai_spaceroom_dialogue", "monika_ai_proactive_event",
        "monika_ai_ask_thoughts", "mas_ai_unread_delivery", "monika_ai_show_screen",
        "monika_ai_voice_inbox_event", "monika_ai_our_memories", "monika_ai_open_dashboard",
        "monika_ai_auto_wardrobe_event",
    )

    _EM_DIALOGUE_SCREENS = ("mas_ai_voice_input", "em_input_screen", "mas_input_screen", "input")

    def mas_ai_has_queued_dialogue_event():
        in_evl = getattr(store, "mas_inEVL", None)
        if in_evl is None:
            return False
        for lbl in _EM_DIALOGUE_EVENT_LABELS:
            try:
                if in_evl(lbl):
                    return True
            except Exception:
                pass
        return False

    def mas_ai_is_dialogue_active():
        if bool(getattr(store, "_mas_ai_dialogue_active", False)):
            return True
        for scr in _EM_DIALOGUE_SCREENS:
            try:
                if renpy.get_screen(scr):
                    return True
            except Exception:
                pass
        return mas_ai_has_queued_dialogue_event()

    def mas_ai_purge_background_events(source=None):
        rm_evl = getattr(store, "mas_rmallEVL", None)
        if rm_evl is None:
            return
        to_purge = ["monika_ai_auto_wardrobe_event"]
        if source == "player":
            to_purge.extend(["monika_ai_proactive_event", "monika_ai_ask_thoughts", "mas_ai_unread_delivery"])
        for lbl in to_purge:
            try:
                rm_evl(lbl)
            except Exception:
                pass
        if source == "player":
            store._mas_ai_unread_delivery_queued = False

    _em_dlg_desired = [None]
    _em_dlg_seq = [int(time.time() * 1000)]
    _em_dlg_flushed_seq = [_em_dlg_seq[0]]
    _em_dlg_worker_started = [False]

    def _em_dlg_sync_loop():
        cond = _em_tr_dlg_cond()
        if cond is None:
            return
        while True:
            with cond:
                while _em_dlg_desired[0] is None:
                    cond.wait()
                item = _em_dlg_desired[0]
                _em_dlg_desired[0] = None
            em_http_request("POST", "/api/notifications/dialogue-state", {"active": bool(item[0]), "source": item[1], "seq": int(item[2])}, timeout=3.0)
            with cond:
                if item[2] > _em_dlg_flushed_seq[0]:
                    _em_dlg_flushed_seq[0] = item[2]
                cond.notifyAll()

    def mas_ai_notify_dialogue_state_async(active, source=None):
        try:
            cond = _em_tr_dlg_cond()
            if cond is None:
                return
            with cond:
                _em_dlg_seq[0] += 1
                _em_dlg_desired[0] = (bool(active), source, _em_dlg_seq[0])
                if not _em_dlg_worker_started[0]:
                    _em_dlg_worker_started[0] = True
                    t = threading.Thread(target=_em_dlg_sync_loop)
                    t.daemon = True
                    t.start()
                cond.notifyAll()
        except Exception:
            pass

    def mas_ai_flush_dialogue_state_sync(timeout=1.5):
        try:
            cond = _em_tr_dlg_cond()
            if cond is None:
                return True
            deadline = time.time() + max(0.05, float(timeout))
            with cond:
                target_seq = _em_dlg_seq[0]
                while _em_dlg_flushed_seq[0] < target_seq:
                    rem = deadline - time.time()
                    if rem <= 0:
                        return False
                    cond.wait(rem)
            return True
        except Exception:
            return False

    def mas_ai_set_dialogue_active(active, source=None, backoff=False):
        prev_active = bool(getattr(store, "_mas_ai_dialogue_active", False))
        prev_source = getattr(store, "_mas_ai_dialogue_source", None)
        reset_fn = getattr(store, "mas_ai_reset_proactive_timer", None)
        if active:
            new_source = source or prev_source or "player"
            store._mas_ai_dialogue_active = True
            store._mas_ai_dialogue_source = new_source
            if callable(reset_fn):
                reset_fn(preserve_streak=(new_source == "proactive"))
            mas_ai_purge_background_events(source=new_source)
            if (not prev_active) or (prev_source != new_source):
                mas_ai_notify_dialogue_state_async(True, new_source)
        else:
            store._mas_ai_dialogue_active = False
            store._mas_ai_dialogue_source = None
            if callable(reset_fn):
                reset_fn(backoff=backoff)
            if prev_active:
                mas_ai_notify_dialogue_state_async(False, None)
        return store._mas_ai_dialogue_active

    def mas_ai_collect_native_history(limit=8):
        entries = []
        try:
            hist = getattr(store, "_history_list", None) or []
            own_set = set(getattr(store, "_mas_ai_own_texts", None) or [])
            player_name = em_to_unicode(getattr(persistent, "playername", u"")).strip().lower()
            for item in hist[-30:]:
                what = em_to_unicode(getattr(item, "what", u"")).strip()
                if not what or what in own_set:
                    continue
                who = em_to_unicode(getattr(item, "who", None) or em_t(u"tr.default_who", u"Моника")).strip()
                if player_name and who.lower() == player_name:
                    continue
                entries.append({"who": who[:40] or em_t(u"tr.default_who", u"Моника"), "what": what[:220]})
            if len(entries) > limit:
                entries = entries[-limit:]
        except Exception:
            pass
        return entries

    def _em_normalize_payload(obj):
        if _em_lib is not None and hasattr(_em_lib, "normalize_renpy_value"):
            try:
                return _em_lib.normalize_renpy_value(obj)
            except Exception:
                pass
        if hasattr(obj, "get") and hasattr(obj, "items"):
            return dict((em_to_unicode(k), _em_normalize_payload(v)) for k, v in obj.items())
        if hasattr(obj, "__iter__") and not isinstance(obj, basestring):
            return [_em_normalize_payload(v) for v in obj]
        return obj

    def em_build_chat_payload(message=None, request_id=None, extra_context=None, stream=True):
        player_name, affection = mas_ai_current_profile()
        base_url = em_backend_url()
        tel_ok = bool(mas_ai_api_authorization(base_url) or (mas_ai_telemetry_authorization() if mas_ai_telemetry_endpoint_allowed(base_url) else None))
        win_snap = mas_ai_get_local_window_snapshot() if tel_ok else None

        payload = {
            "location": "spaceroom",
            "player_name": player_name,
            "request_id": request_id or u"{}-{}".format(int(time.time() * 1000), random.randint(1000, 9999)),
        }
        if message is not None:
            payload["message"] = em_to_unicode(message)
        if affection is not None:
            payload["affection"] = affection

        ctx = {}
        if win_snap:
            ctx["client_telemetry"] = win_snap
        geo = getattr(persistent, "_em_geolocation", None) or getattr(persistent, "mas_geolocation", None)
        if geo and em_to_unicode(geo).strip():
            ctx["geolocation"] = em_to_unicode(geo).strip()[:80]
        ctx["use_tools"] = bool(getattr(persistent, "_em_tools_enabled", True))
        ctx["structured_dialogue"] = True
        voice_on = bool(getattr(persistent, "_em_voice_enabled", False))
        ctx["voice_enabled"] = voice_on
        ctx["silent_mode"] = (not voice_on)
        ctx["tts_prefetch_mode"] = "stream_box" if stream else getattr(persistent, "_em_tts_prefetch_mode", "all_blocking")

        dlg_now = mas_ai_is_dialogue_active()
        w_snap_fn = getattr(store, "mas_ai_collect_wardrobe_snapshot", None)
        if w_snap_fn is not None:
            try:
                ctx["wardrobe"] = w_snap_fn()
                ctx["wardrobe_cooldown_ready"] = bool(getattr(store, "mas_ai_wardrobe_cooldown_ready", lambda: True)())
                ctx["autonomous_wardrobe"] = False if dlg_now else bool(getattr(persistent, "_mas_ai_autonomous_wardrobe", True))
                ip_fn = getattr(store, "mas_ai_collect_intimacy_profile", None)
                if ip_fn is not None:
                    ip_val = ip_fn()
                    if ip_val:
                        ctx["intimacy_profile"] = ip_val
            except Exception:
                pass
        if not dlg_now:
            daily_w_fn = getattr(store, "mas_ai_check_daily_wardrobe_trigger", None)
            if daily_w_fn is not None:
                try:
                    w_trig = daily_w_fn()
                    if w_trig:
                        ctx["wardrobe_trigger"] = w_trig
                except Exception:
                    pass
        nat_hist = mas_ai_collect_native_history(6)
        if nat_hist:
            ctx["native_history"] = nat_hist
        if hasattr(extra_context, "get"):
            for ek, ev in extra_context.items():
                ctx[ek] = ev
        payload["context"] = ctx
        return _em_normalize_payload(payload)

    def _em_format_chat_response(data, streamed=False):
        if not hasattr(data, "get"):
            return None
        text = data.get("response", u"")
        if not text:
            return None
        return {
            "response": text,
            "expression": data.get("expression", "1eua"),
            "segments": data.get("segments", []),
            "actions": data.get("actions", []),
            "await_input": bool(data.get("await_input", False)),
            "trace_id": data.get("trace_id"),
            "pending_approvals": data.get("pending_approvals") or [],
            "milestone_affection_gain": data.get("milestone_affection_gain", 0),
            "streamed": streamed,
        }

    _EM_STATUS_LABEL_KEYS = {
        u"thinking": u"tr.status_thinking", u"planning": u"tr.status_planning",
        u"retrieving": u"tr.status_retrieving", u"memory": u"tr.status_retrieving",
        u"tools": u"tr.status_tools", u"tool_call": u"tr.status_tools",
        u"guarding": u"tr.status_guarding", u"streaming": u"tr.status_speaking", u"speaking": u"tr.status_speaking",
    }

    def _em_format_status_label(raw_lbl):
        lbl = em_to_unicode(raw_lbl).strip()
        if not lbl:
            return u""
        key = _EM_STATUS_LABEL_KEYS.get(lbl.lower())
        return em_t(key, lbl) if key else lbl

    def em_send_chat_stream(message, on_box=None, on_status=None, request_id=None, extra_context=None):
        """Stream POST /api/chat/stream via em_client_lib with transparent POST /api/chat fallback."""
        base_url = em_backend_url()
        headers = em_api_headers(base_url)
        payload = em_build_chat_payload(message, request_id=request_id, extra_context=extra_context, stream=True)
        collected = {"boxes": [], "actions": [], "pending_approvals": [], "done": None}

        def _on_event(evt_name, evt_data):
            if not hasattr(evt_data, "get"):
                return
            if evt_name == "status":
                raw_lbl = evt_data.get("label") or evt_data.get("detail") or evt_data.get("tool") or evt_data.get("status") or u""
                lbl = _em_format_status_label(raw_lbl)
                if lbl:
                    _em_thinking_box[0] = lbl
                    if callable(on_status):
                        on_status(lbl)
            elif evt_name == "box_ready":
                collected["boxes"].append(evt_data)
                if callable(on_box):
                    on_box(evt_data)
            elif evt_name == "actions":
                collected["actions"] = evt_data.get("actions") or []
                collected["pending_approvals"] = evt_data.get("pending_approvals") or []
            elif evt_name == "done":
                collected["done"] = evt_data

        def _cancelled():
            return bool(getattr(store, "_mas_ai_thinking_aborted", False))

        allow_fallback = True
        if _em_lib is not None and hasattr(_em_lib, "stream_chat_sse"):
            try:
                res = _em_lib.stream_chat_sse(base_url, payload, headers, _on_event, timeout_connect=5.0, timeout_read=690.0, cancel_check=_cancelled)
                if hasattr(res, "get") and not res.get("fallback_needed", False) and (collected["boxes"] or collected["done"]):
                    done_data = collected["done"] if hasattr(collected["done"], "get") else {}
                    is_partial = bool(collected["boxes"] and not collected["done"])
                    if is_partial:
                        try:
                            store.mas_submod_utils.submod_log.warning("SSE stream ended after {} box(es) without done frame".format(len(collected["boxes"])))
                        except Exception:
                            pass
                    segs = collected["boxes"] or done_data.get("segments") or []
                    resp_txt = done_data.get("response") or u" ".join(em_to_unicode(b.get("text")) for b in segs if hasattr(b, "get"))
                    first_expr = "1eua"
                    if segs and hasattr(segs[0], "get"):
                        first_expr = segs[0].get("expression") or segs[0].get("sprite") or "1eua"
                    if resp_txt:
                        return {
                            "response": resp_txt,
                            "expression": done_data.get("expression") or first_expr,
                            "segments": segs,
                            "actions": collected["actions"] or done_data.get("actions", []),
                            "await_input": bool(done_data.get("await_input", False)),
                            "trace_id": done_data.get("trace_id"),
                            "pending_approvals": collected["pending_approvals"] or done_data.get("pending_approvals") or [],
                            "milestone_affection_gain": done_data.get("milestone_affection_gain", 0),
                            "streamed": True,
                            "partial": is_partial,
                        }
                if hasattr(res, "get") and not res.get("fallback_needed", True):
                    allow_fallback = False
                if hasattr(res, "get") and u"timed out" in em_to_unicode(res.get("error", u"")).lower():
                    allow_fallback = False
            except Exception:
                pass

        if _cancelled() or not allow_fallback:
            return None
        fb_payload = em_build_chat_payload(message, request_id=request_id, extra_context=extra_context, stream=False)
        if _em_lib is not None and hasattr(_em_lib, "post_chat_fallback"):
            try:
                res = _em_lib.post_chat_fallback(base_url, fb_payload, headers, timeout=690.0)
                return _em_format_chat_response(res, streamed=False)
            except Exception:
                return None
        code, data = em_http_request("POST", "/api/chat", fb_payload, timeout=690.0)
        return _em_format_chat_response(data, streamed=False) if (200 <= code < 300) else None

    def _mas_ai_post_chat_worker(message, request_id=None, extra_context=None):
        return em_send_chat_stream(message, request_id=request_id, extra_context=extra_context)

    def _mas_ai_get_proactive_thought_worker(manual=False):
        p_min = max(60, int(getattr(persistent, "_em_proactive_interval_min", 600) or 600))
        p_max = max(p_min, int(getattr(persistent, "_em_proactive_interval_max", 1800) or 1800))
        extra = {"proactive_interval_min_sec": p_min, "proactive_interval_max_sec": p_max}
        if manual:
            extra["force_window_tact_bypass"], extra["manual_trigger"] = True, True
        payload = em_build_chat_payload(message=None, extra_context=extra, stream=False)
        payload.pop("message", None)
        if manual:
            payload["reason"] = "manual"
        code, data = em_http_request("POST", "/api/proactive", payload, timeout=690.0)
        if not (200 <= code < 300):
            return None
        if getattr(store, "_mas_ai_thinking_aborted", False) or getattr(store, "_mas_ai_dialogue_source", None) == "player":
            return None
        fmt = _em_format_chat_response(data, streamed=False)
        if fmt is not None:
            return fmt
        if hasattr(data, "get") and data.get("suppressed"):
            return {"response": u"", "suppressed": True, "suppressed_reason": em_to_unicode(data.get("suppressed_reason") or u""), "retry_after_sec": data.get("retry_after_sec")}
        return None

    def _mas_ai_thinking_status_dd(st, at):
        cur = em_to_unicode(_em_thinking_box[0] or getattr(store, "_mas_ai_thinking_detail", u"") or em_t(u"tr.status_thinking", u"подбирает слова..."))
        box = Fixed(xsize=450, ysize=28)
        box.add(Text(mas_ai_prepare_for_renpy(cur), slow=False, xalign=0.5, yalign=0.5, size=14, color=str("#d8b4c8"), outlines=[(1, str("#33001a"), 0, 0)]))
        return box, 0.12

    def _mas_ai_thinking_tick():
        """Screen timer callback: MUST return None while waiting; end_interaction raises EndInteraction."""
        if hasattr(store, "mas_ai_drain_main_queue"):
            store.mas_ai_drain_main_queue()
        if getattr(store, "_mas_ai_thinking_aborted", False):
            renpy.end_interaction(False)
            return None
        rt = _em_tr_get_rt()
        w = rt.get_handle("active_thinking_worker") if rt is not None else None
        if w is not None and not w.is_alive():
            renpy.end_interaction(True)
            return None
        cur = _em_thinking_box[0] or getattr(store, "_mas_ai_thinking_detail", u"") or em_t(u"tr.status_thinking", u"подбирает слова...")
        if cur != _em_thinking_tick_seen[0]:
            _em_thinking_tick_seen[0] = store._mas_ai_thinking_detail = cur
            try: renpy.restart_interaction()
            except Exception: pass
        return None

    def mas_ai_abort_thinking():
        store._mas_ai_thinking_aborted = True
        stop_fn = getattr(store, "mas_ai_stop_tts", None)
        if callable(stop_fn):
            try: stop_fn()
            except Exception: pass
        renpy.end_interaction(False)

    def mas_ai_call_with_thinking(target_func, *args, **kwargs):
        show_delay = float(kwargs.pop("_show_delay", 0.0) or 0.0)
        store._mas_ai_thinking_aborted = False
        store._em_transport_busy = True
        rt = _em_tr_get_rt()
        worker = MasAiWorkerThread(target_func, args=args, kwargs=kwargs)
        try:
            _em_thinking_box[0] = store._mas_ai_thinking_detail = _em_thinking_tick_seen[0] = em_t(u"tr.status_thinking", u"подбирает слова...")
            if rt is not None:
                rt.set_handle("active_thinking_worker", worker)
            worker.start()
            if show_delay > 0.0:
                worker.join(show_delay)
            while worker.is_alive() and not getattr(store, "_mas_ai_thinking_aborted", False):
                try:
                    renpy.call_screen("mas_ai_thinking")
                except renpy.game.CONTROL_EXCEPTIONS:
                    raise
                except Exception:
                    try: renpy.show_screen("mas_ai_thinking")
                    except Exception: pass
                    renpy.pause(0.15, hard=True)
            return None if getattr(store, "_mas_ai_thinking_aborted", False) else worker.result
        finally:
            if rt is not None:
                rt.pop_handle("active_thinking_worker", None)
            store._em_transport_busy = False
            _em_thinking_box[0] = store._mas_ai_thinking_detail = _em_thinking_tick_seen[0] = u""
            try:
                renpy.hide_screen("mas_ai_thinking")
                renpy.restart_interaction()
            except Exception: pass

    def mas_ai_post_chat(message):
        extra_ctx, final_msg = None, em_to_unicode(message)
        if getattr(store, "_mas_ai_drop_uploading", False) and hasattr(store, "mas_ai_wait_drop_ready"):
            store.mas_ai_wait_drop_ready(12.0)
        pending_drop = getattr(store, "_mas_ai_pending_drop", None)
        if pending_drop is not None and hasattr(pending_drop, "get") and pending_drop.get("prompt_block"):
            store._mas_ai_pending_drop, store._mas_ai_drop_status, store._mas_ai_auto_react_drop = None, u"", False
            final_msg = final_msg + u"\n\n" + em_to_unicode(pending_drop.get("prompt_block"))
            extra_ctx = {"tainted": True, "file_drop_id": pending_drop.get("drop_id")}
        mas_ai_log_action("client.chat.send", details={"msg_len": len(final_msg or u"")})
        res = mas_ai_call_with_thinking(_mas_ai_post_chat_worker, final_msg, None, extra_ctx)
        mas_ai_log_action("client.chat.response", details={"ok": bool(res), "actions": (res.get("actions", []) if hasattr(res, "get") else [])}, status="ok" if res else "error")
        return res

    def mas_ai_get_proactive_thought(manual=False):
        mas_ai_log_action("client.proactive.request", details={"manual": bool(manual)})
        res = mas_ai_call_with_thinking(_mas_ai_get_proactive_thought_worker, bool(manual), _show_delay=(0.0 if manual else 0.25))
        was_aborted = bool(getattr(store, "_mas_ai_thinking_aborted", False))
        has_txt = bool(res.get("response")) if hasattr(res, "get") else False
        sup_r = res.get("suppressed_reason", u"") if hasattr(res, "get") else u""
        mas_ai_log_action("client.proactive.response", details={"ok": has_txt, "aborted": was_aborted, "suppressed_reason": sup_r}, status="ok" if has_txt else ("cancelled" if was_aborted else ("suppressed" if sup_r else "error")))
        return res

screen mas_ai_thinking(detail=u""):
    zorder 90
    timer 0.12 repeat True action Function(store._mas_ai_thinking_tick, _update_screens=False)
    key "dismiss" action NullAction()
    key "game_menu" action NullAction()
    frame:
        xalign 0.5
        yalign 0.72
        xminimum 500
        background Solid("#1a101add")
        xpadding 25
        ypadding 12
        has vbox:
            spacing 4
            xalign 0.5
        text em_t(u"tr.thinking_title", u"Моника думает..."):
            style "main_menu_version"
            xalign 0.5
            size 20
            color "#ffb6c1"
            outlines [(1, "#660033", 0, 0)]
        add DynamicDisplayable(store._mas_ai_thinking_status_dd):
            xalign 0.5
        textbutton em_t(u"tr.interrupt", u"Перебить"):
            style "quick_button"
            xalign 0.5
            text_size 15
            text_color "#f5c2d1"
            text_hover_color "#ffffff"
            text_outlines [(1, "#33001a", 0, 0)]
            action Function(store.mas_ai_abort_thinking)
