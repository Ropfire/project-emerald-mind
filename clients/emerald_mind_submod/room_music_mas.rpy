# -*- coding: utf-8 -*-
# Monika AI Agent — Встроенный плеер Navidrome / SubWave в меню музыки MAS.
# Строго Python 2.7 (Ren'Py 6.99). Неблокирующие HTTP-запросы в фоновых потоках.

default _mas_ai_rm_status = u"stopped"
default _mas_ai_rm_source = u""
default _mas_ai_rm_title = u""
default _mas_ai_rm_artist = u""
default _mas_ai_rm_volume = 55
default _mas_ai_rm_query = u""
default _mas_ai_rm_results = []
default _mas_ai_rm_busy = False
default _mas_ai_rm_error = u""
default _mas_ai_rm_last_poll = 0.0

init 11 python:
    import json as _em_rm_json
    import threading as _em_rm_threading
    import time as _em_rm_time
    try:
        import urllib2 as _em_rm_urllib2
        import urllib as _em_rm_urllib
    except Exception:
        _em_rm_urllib2 = None
        _em_rm_urllib = None

    try:
        import em_runtime as _em_rm_rt
    except ImportError:
        _em_rm_rt = None

    def _em_rm_get_rt():
        global _em_rm_rt
        if _em_rm_rt is None:
            try:
                import em_runtime as _em_rm_rt
            except ImportError:
                return None
        return _em_rm_rt

    def _em_rm_enqueue_store(updates):
        rt = _em_rm_get_rt()
        if rt is not None and updates:
            rt.enqueue_main("set_store", updates)

    def _em_rm_to_unicode(val):
        if val is None:
            return u""
        if isinstance(val, unicode):
            return val
        try:
            return str(val).decode("utf-8", "replace")
        except Exception:
            return u""

    def _em_rm_safe_text(val):
        return _em_rm_to_unicode(val).replace(u"[", u"[[").replace(u"{", u"{{")

    def _em_rm_request(method, path, payload=None, timeout=6.0):
        wt_fn = getattr(store, "_em_wt_request_json", None)
        if callable(wt_fn):
            try:
                wt_res = wt_fn(method, path, payload=payload, timeout=timeout)
                if isinstance(wt_res, tuple) and len(wt_res) == 2:
                    return wt_res
                if hasattr(wt_res, "get"):
                    return 200, wt_res
                return 0, None
            except Exception:
                pass

        base = str(getattr(persistent, "_mas_ai_backend_url", None) or "http://127.0.0.1:23333").rstrip("/")
        base_fn = getattr(store, "mas_ai_backend_base_url", None)
        if callable(base_fn):
            try:
                base = base_fn() or base
            except Exception:
                pass
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "MAS-MonikaAI-Music/1.0",
        }
        auth_fn = getattr(store, "mas_ai_api_authorization", None)
        if callable(auth_fn):
            try:
                tok = auth_fn(base)
                if tok:
                    headers["Authorization"] = tok
            except Exception:
                pass
        if _em_rm_urllib2 is None:
            return 0, None
        url = base.rstrip("/") + "/" + str(path or "").lstrip("/")
        raw_body = _em_rm_json.dumps(payload) if payload is not None else None
        handler = None
        try:
            req = _em_rm_urllib2.Request(url, data=raw_body, headers=headers)
            req.get_method = lambda: method
            open_fn = getattr(store, "mas_ai_urlopen_no_redirect", None)
            if callable(open_fn):
                handler = open_fn(req, timeout=timeout)
            else:
                handler = _em_rm_urllib2.urlopen(req, timeout=timeout)
            code = int(handler.getcode() or 200)
            body = handler.read()
            if body:
                return code, _em_rm_json.loads(body.decode("utf-8", "replace"))
            return code, {}
        except Exception:
            return 0, None
        finally:
            if handler is not None:
                try:
                    handler.close()
                except Exception:
                    pass

    def _em_rm_build_state_updates(data):
        if not hasattr(data, "get"):
            return {}
        updates = {
            "_mas_ai_rm_status": _em_rm_to_unicode(data.get("status") or "stopped"),
            "_mas_ai_rm_source": _em_rm_to_unicode(data.get("source") or ""),
            "_mas_ai_rm_title": _em_rm_to_unicode(data.get("title") or ""),
            "_mas_ai_rm_artist": _em_rm_to_unicode(data.get("artist") or ""),
            "_mas_ai_rm_error": u"",
        }
        try:
            updates["_mas_ai_rm_volume"] = max(0, min(100, int(data.get("volume", 55))))
        except Exception:
            pass
        return updates

    def _em_rm_apply_state(data):
        for sk, sv in _em_rm_build_state_updates(data).items():
            setattr(store, sk, sv)

    def _em_rm_mute_mas_bgm():
        try:
            play_fn = getattr(store, "mas_play_song", None)
            if callable(play_fn):
                play_fn(None, fadeout=1.0, set_per=False)
            else:
                renpy.music.stop(channel="music", fadeout=1.0)
        except Exception:
            pass

    def _em_rm_spawn(fn):
        t = _em_rm_threading.Thread(target=fn)
        t.daemon = True
        t.start()

    def mas_ai_rm_tick():
        drain_fn = getattr(store, "mas_ai_drain_main_queue", None)
        if callable(drain_fn):
            drain_fn()
        mas_ai_rm_refresh_async(force=False)
        return None

    def mas_ai_rm_refresh_async(force=False):
        now = _em_rm_time.time()
        if not force and (now - float(getattr(store, "_mas_ai_rm_last_poll", 0.0))) < 1.8:
            return
        store._mas_ai_rm_last_poll = now

        def _worker():
            try:
                code, data = _em_rm_request("GET", "/api/music/status", timeout=4.0)
                if code == 200 and hasattr(data, "get"):
                    _em_rm_enqueue_store(_em_rm_build_state_updates(data))
            except Exception:
                pass

        _em_rm_spawn(_worker)

    def mas_ai_rm_play_subwave():
        store._mas_ai_rm_busy = True
        store._mas_ai_rm_error = u""
        _em_rm_mute_mas_bgm()
        err_msg = em_t(u"rm.err_subwave", u"Не удалось запустить SubWave")

        def _worker():
            updates = {"_mas_ai_rm_busy": False}
            try:
                code, data = _em_rm_request("POST", "/api/music/play", payload={"source": "subwave"}, timeout=8.0)
                if code == 200 and hasattr(data, "get"):
                    updates.update(_em_rm_build_state_updates(data))
                else:
                    updates["_mas_ai_rm_error"] = err_msg
            except Exception:
                updates["_mas_ai_rm_error"] = err_msg
            finally:
                updates["_mas_ai_rm_busy"] = False
                _em_rm_enqueue_store(updates)

        _em_rm_spawn(_worker)

    def mas_ai_rm_play_track(track):
        if not hasattr(track, "get"):
            return
        tid = _em_rm_to_unicode(track.get("id") or track.get("track_id") or "")
        title = _em_rm_to_unicode(track.get("title") or track.get("name") or tid)
        artist = _em_rm_to_unicode(track.get("artist") or "")
        if not tid:
            return
        store._mas_ai_rm_busy = True
        store._mas_ai_rm_error = u""
        _em_rm_mute_mas_bgm()
        err_msg = em_t(u"rm.err_track", u"Не удалось запустить трек")

        def _worker():
            updates = {"_mas_ai_rm_busy": False}
            try:
                code, data = _em_rm_request(
                    "POST",
                    "/api/music/play",
                    payload={
                        "source": "navidrome",
                        "track_id": tid,
                        "title": title,
                        "artist": artist,
                    },
                    timeout=8.0,
                )
                if code == 200 and hasattr(data, "get"):
                    updates.update(_em_rm_build_state_updates(data))
                else:
                    updates["_mas_ai_rm_error"] = err_msg
            except Exception:
                updates["_mas_ai_rm_error"] = err_msg
            finally:
                updates["_mas_ai_rm_busy"] = False
                _em_rm_enqueue_store(updates)

        _em_rm_spawn(_worker)

    def mas_ai_rm_toggle_pause():
        is_paused = (getattr(store, "_mas_ai_rm_status", u"") == u"paused")
        endpoint = "/api/music/resume" if is_paused else "/api/music/pause"

        def _worker():
            try:
                code, data = _em_rm_request("POST", endpoint, payload={}, timeout=5.0)
                if code == 200 and hasattr(data, "get"):
                    _em_rm_enqueue_store(_em_rm_build_state_updates(data))
            except Exception:
                pass

        _em_rm_spawn(_worker)

    def mas_ai_rm_stop(silent=False):
        def _worker():
            try:
                code, data = _em_rm_request("POST", "/api/music/stop", payload={}, timeout=5.0)
                if code == 200 and hasattr(data, "get"):
                    _em_rm_enqueue_store(_em_rm_build_state_updates(data))
            except Exception:
                pass

        _em_rm_spawn(_worker)

    def mas_ai_rm_change_volume(delta):
        cur = int(getattr(store, "_mas_ai_rm_volume", 55))
        nxt = max(0, min(100, cur + int(delta)))
        store._mas_ai_rm_volume = nxt

        def _worker():
            try:
                code, data = _em_rm_request("POST", "/api/music/volume", payload={"volume": nxt}, timeout=5.0)
                if code == 200 and hasattr(data, "get"):
                    _em_rm_enqueue_store(_em_rm_build_state_updates(data))
            except Exception:
                pass

        _em_rm_spawn(_worker)

    def mas_ai_rm_search(override_query=None):
        q = _em_rm_to_unicode(override_query if override_query is not None else getattr(store, "_mas_ai_rm_query", u"")).strip()
        if not q:
            store._mas_ai_rm_error = em_t(u"rm.err_empty_query", u"Введите запрос для поиска")
            return
        store._mas_ai_rm_query = q
        store._mas_ai_rm_busy = True
        store._mas_ai_rm_error = u""
        err_urllib = em_t(u"rm.err_urllib", u"urllib недоступен")
        err_not_found = em_t(u"rm.err_not_found", u"Ничего не найдено")
        err_search = em_t(u"rm.err_search", u"Ошибка поиска Navidrome")

        def _worker():
            updates = {"_mas_ai_rm_busy": False}
            try:
                if _em_rm_urllib is None:
                    updates["_mas_ai_rm_error"] = err_urllib
                    return
                qs = _em_rm_urllib.urlencode({"q": q.encode("utf-8"), "limit": 12})
                code, data = _em_rm_request("GET", "/api/music/search?" + qs, timeout=8.0)
                if code == 200 and hasattr(data, "get"):
                    tracks = data.get("tracks") or []
                    updates["_mas_ai_rm_results"] = list(tracks)
                    if not tracks:
                        updates["_mas_ai_rm_error"] = err_not_found
                else:
                    updates["_mas_ai_rm_error"] = err_search
            except Exception:
                updates["_mas_ai_rm_error"] = err_search
            finally:
                updates["_mas_ai_rm_busy"] = False
                _em_rm_enqueue_store(updates)

        _em_rm_spawn(_worker)

    # Авто-остановка внешнего плеера, если игрок включил встроенную мелодию MAS.
    if not getattr(store, "_mas_ai_rm_play_song_wrapped", False):
        _orig_mas_play_song = getattr(store, "mas_play_song", None)
        if callable(_orig_mas_play_song):
            def _mas_ai_rm_wrapped_play_song(song, *args, **kwargs):
                try:
                    silent_songs = set()
                    try:
                        import store.songs as _s
                        for _attr in ("NO_SONG", "FP_NO_SONG", "FP_THIRTY_MIN_OF_SILENCE"):
                            _val = getattr(_s, _attr, None)
                            if _val is not None:
                                silent_songs.add(_val)
                    except Exception:
                        pass
                    if song is not None and song not in silent_songs:
                        if getattr(store, "_mas_ai_rm_status", u"stopped") != u"stopped":
                            mas_ai_rm_stop(silent=True)
                except Exception:
                    pass
                return _orig_mas_play_song(song, *args, **kwargs)

            store.mas_play_song = _mas_ai_rm_wrapped_play_song
            store._mas_ai_rm_play_song_wrapped = True

    if "mas_ai_room_music_overlay" not in config.overlay_screens:
        config.overlay_screens.append("mas_ai_room_music_overlay")


style mas_ai_rm_frame is frame:
    background Frame(Solid("#22121aDD"), 0, 0)
    padding (20, 16)

style mas_ai_rm_title is text:
    size 24
    color "#FFD9E8"
    outlines [(2, "#5a1a38", 0, 0)]

style mas_ai_rm_text is text:
    size 18
    color "#FFFFFF"

style mas_ai_rm_muted is text:
    size 16
    color "#E0B8C8"

style mas_ai_rm_btn is button:
    background Solid("#6d2448")
    hover_background Solid("#a63a70")
    insensitive_background Solid("#3d2230")
    padding (12, 6)

style mas_ai_rm_btn_text is text:
    size 17
    color "#FFFFFF"
    hover_color "#FFE8F2"

style mas_ai_rm_track_btn is button:
    background Solid("#341b28CC")
    hover_background Solid("#7c2b54EE")
    xfill True
    padding (10, 6)

style mas_ai_rm_track_btn_text is text:
    size 16
    color "#FFF0F6"
    xalign 0.0


screen mas_ai_room_music_overlay():
    zorder 210

    if renpy.get_screen("music_menu"):
        timer 2.0 repeat True action Function(mas_ai_rm_tick, _update_screens=False)
        on "show" action Function(mas_ai_rm_refresh_async, True)

        frame:
            style "mas_ai_rm_frame"
            xpos 0.50
            yalign 0.50
            xsize 580
            ysize 580

            vbox:
                spacing 10
                xfill True

                text em_t(u"rm.title", u"Онлайн-музыка (Navidrome / SubWave)") style "mas_ai_rm_title"

                # Блок текущего состояния
                vbox:
                    spacing 4
                    if _mas_ai_rm_status == u"playing":
                        text em_t(u"rm.now_playing", u"Сейчас играет ({src}):").format(src=_em_rm_safe_text(_mas_ai_rm_source or u"stream")) style "mas_ai_rm_muted"
                        text _em_rm_safe_text(_mas_ai_rm_title or em_t(u"rm.untitled", u"Без названия")) style "mas_ai_rm_text"
                        if _mas_ai_rm_artist:
                            text _em_rm_safe_text(_mas_ai_rm_artist) style "mas_ai_rm_muted"
                    elif _mas_ai_rm_status == u"paused":
                        text em_t(u"rm.paused_lbl", u"На паузе ({src}):").format(src=_em_rm_safe_text(_mas_ai_rm_source or u"stream")) style "mas_ai_rm_muted"
                        text _em_rm_safe_text(_mas_ai_rm_title or em_t(u"rm.untitled", u"Без названия")) style "mas_ai_rm_text"
                    else:
                        text em_t(u"rm.stopped", u"Внешний плеер остановлен") style "mas_ai_rm_muted"

                # Кнопки управления
                hbox:
                    spacing 8
                    textbutton em_t(u"rm.btn_subwave", u"Радио SubWave"):
                        style "mas_ai_rm_btn"
                        text_style "mas_ai_rm_btn_text"
                        sensitive (not _mas_ai_rm_busy)
                        action Function(mas_ai_rm_play_subwave)
                    textbutton (em_t(u"rm.btn_resume", u"Продолжить") if _mas_ai_rm_status == u"paused" else em_t(u"rm.btn_pause", u"Пауза")):
                        style "mas_ai_rm_btn"
                        text_style "mas_ai_rm_btn_text"
                        sensitive (_mas_ai_rm_status in (u"playing", u"paused"))
                        action Function(mas_ai_rm_toggle_pause)
                    textbutton em_t(u"rm.btn_stop", u"Стоп"):
                        style "mas_ai_rm_btn"
                        text_style "mas_ai_rm_btn_text"
                        sensitive (_mas_ai_rm_status in (u"playing", u"paused"))
                        action Function(mas_ai_rm_stop)

                # Быстрые теги SubWave/Navidrome
                hbox:
                    spacing 6
                    for _tag_label, _tag_q in ((em_t(u"rm.tag_jazz", u"Джаз"), u"джаз"), (em_t(u"rm.tag_calm", u"Спокойное"), u"спокойное"), (u"Lo-Fi", u"lofi"), (em_t(u"rm.tag_rock", u"Рок"), u"рок")):
                        textbutton _tag_label:
                            style "mas_ai_rm_btn"
                            text_style "mas_ai_rm_btn_text"
                            sensitive (not _mas_ai_rm_busy)
                            action Function(mas_ai_rm_search, _tag_q)

                # Громкость
                hbox:
                    spacing 8
                    yalign 0.5
                    text em_t(u"rm.volume", u"Громкость: {vol}%").format(vol=int(_mas_ai_rm_volume)) style "mas_ai_rm_muted" yalign 0.5
                    textbutton u"-10":
                        style "mas_ai_rm_btn"
                        text_style "mas_ai_rm_btn_text"
                        action Function(mas_ai_rm_change_volume, -10)
                    textbutton u"+10":
                        style "mas_ai_rm_btn"
                        text_style "mas_ai_rm_btn_text"
                        action Function(mas_ai_rm_change_volume, 10)

                null height 4
                text em_t(u"rm.search_lbl", u"Поиск по библиотеке Navidrome:") style "mas_ai_rm_muted"

                hbox:
                    spacing 8
                    xfill True
                    frame:
                        background Solid("#14090fEE")
                        padding (8, 5)
                        xsize 410
                        input:
                            value VariableInputValue("_mas_ai_rm_query", default=False)
                            length 80
                            color "#FFFFFF"
                            size 17
                    textbutton em_t(u"rm.search_btn", u"Искать"):
                        style "mas_ai_rm_btn"
                        text_style "mas_ai_rm_btn_text"
                        sensitive (not _mas_ai_rm_busy)
                        action Function(mas_ai_rm_search)

                if _mas_ai_rm_busy:
                    text em_t(u"rm.loading", u"Загрузка...") style "mas_ai_rm_muted"
                elif _mas_ai_rm_error:
                    text _mas_ai_rm_error style "mas_ai_rm_text" color "#FF99AA"

                viewport:
                    scrollbars "vertical"
                    mousewheel True
                    draggable True
                    xfill True
                    ysize 230

                    vbox:
                        spacing 5
                        xfill True
                        for _t in _mas_ai_rm_results:
                            $ _t_title = _em_rm_to_unicode(_t.get("title") or _t.get("name") or _t.get("id"))
                            $ _t_artist = _em_rm_to_unicode(_t.get("artist") or "")
                            $ _t_label = _em_rm_safe_text((u"%s — %s" % (_t_artist, _t_title)) if _t_artist else _t_title)
                            textbutton _t_label:
                                style "mas_ai_rm_track_btn"
                                text_style "mas_ai_rm_track_btn_text"
                                action Function(mas_ai_rm_play_track, _t)
