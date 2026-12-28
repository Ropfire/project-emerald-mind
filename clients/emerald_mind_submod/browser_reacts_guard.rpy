# -*- coding: utf-8 -*-
# Project Emerald Mind - Smart Browser Window Reacts Guard (Apache License 2.0)
# Strictly Python 2.7.10 / Ren'Py 6.99 compatible (UTF-8 without BOM, no UI emoji).

init 999 python:
    import json as _em_br_json
    import threading as _em_br_th
    import time as _em_br_time

    try:
        import requests as _em_br_req
    except ImportError:
        _em_br_req = None

    try:
        import urllib2 as _em_br_u2
    except ImportError:
        _em_br_u2 = None

    EM_BROWSER_WINDOWREACT_LABELS = set([
        "mas_wrs_youtube",
        "mas_wrs_wikipedia",
        "mas_wrs_reddit",
        "mas_wrs_twitch",
        "mas_wrs_twitter",
        "mas_wrs_monikatwitter",
        "mas_wrs_netflix",
        "mas_wrs_crunchyroll",
        "mas_wrs_mal",
        "mas_wrs_pixiv",
        "mas_wrs_deviantart",
        "mas_wrs_pinterest",
        "mas_wrs_duolingo",
        "mas_wrs_4chan",
        "mas_wrs_r34m",
        "mas_wrs_steam",
        "mas_wrs_moniwiki",
        "mas_wrs_google",
    ])

    _em_br_online = False
    _em_br_last_poll_ts = 0.0
    _em_br_poll_inflight = False
    _em_br_poll_interval = 20.0
    _em_br_paused_labels = set()
    _em_br_lock = _em_br_th.Lock()

    def em_is_browser_extension_online():
        with _em_br_lock:
            return bool(_em_br_online)

    def _em_br_apply_guard_state(online):
        """Pause native MAS browser Window Reacts while extension is online, restore when offline."""
        wr_mod = getattr(store, "mas_windowreacts", None)
        if wr_mod is None:
            return
        db = getattr(wr_mod, "windowreact_db", None)
        if not hasattr(db, "get"):
            return

        no_unlock = set(getattr(persistent, "_mas_windowreacts_no_unlock_list", None) or [])

        if online:
            for ev_label in EM_BROWSER_WINDOWREACT_LABELS:
                ev = db.get(ev_label)
                if ev is None:
                    continue
                if getattr(ev, "unlocked", False):
                    _em_br_paused_labels.add(ev_label)
                    ev.unlocked = False
        else:
            if _em_br_paused_labels:
                for ev_label in list(_em_br_paused_labels):
                    ev = db.get(ev_label)
                    if ev is not None and ev_label not in no_unlock:
                        ev.unlocked = True
                    _em_br_paused_labels.discard(ev_label)

    def em_set_browser_extension_online(online):
        global _em_br_online
        flag = bool(online)
        with _em_br_lock:
            _em_br_online = flag
            store.browser_extension_online = flag
            _em_br_apply_guard_state(flag)
        return flag

    def _em_br_fetch_online_status():
        base_fn = getattr(store, "mas_ai_backend_base_url", None)
        base_url = base_fn() if base_fn else getattr(persistent, "_mas_ai_backend_url", "http://127.0.0.1:23333")
        url = str(base_url).rstrip("/") + "/api/browser/overview"
        headers = {
            "Accept": "application/json",
            "User-Agent": "MAS-MonikaAI/1.0",
        }
        auth_fn = getattr(store, "mas_ai_api_authorization", None)
        if auth_fn is not None:
            try:
                tok = auth_fn(base_url)
                if tok:
                    headers["Authorization"] = tok
            except Exception:
                pass

        try:
            if _em_br_req is not None:
                resp = _em_br_req.get(url, headers=headers, timeout=2.5, allow_redirects=False)
                code = int(getattr(resp, "status_code", 0) or 0)
                if 200 <= code < 300:
                    data = resp.json()
                    resp.close()
                    return bool(hasattr(data, "get") and data.get("online", False))
                resp.close()
                return False
            if _em_br_u2 is not None:
                req = _em_br_u2.Request(url, headers=headers)
                open_fn = getattr(store, "mas_ai_urlopen_no_redirect", None)
                h = open_fn(req, timeout=2.5) if open_fn else _em_br_u2.urlopen(req, timeout=2.5)
                code = int(getattr(h, "getcode", lambda: 200)() or 200)
                raw = h.read()
                h.close()
                if 200 <= code < 300 and raw:
                    data = _em_br_json.loads(raw.decode("utf-8", "ignore"))
                    return bool(hasattr(data, "get") and data.get("online", False))
                return False
        except Exception:
            return False
        return False

    def em_refresh_browser_extension_status_async(force=False):
        global _em_br_last_poll_ts, _em_br_poll_inflight
        now_ts = _em_br_time.time()
        with _em_br_lock:
            if _em_br_poll_inflight:
                return False
            if (not force) and (now_ts - _em_br_last_poll_ts) < _em_br_poll_interval:
                return False
            _em_br_poll_inflight = True
            _em_br_last_poll_ts = now_ts

        def _worker():
            global _em_br_poll_inflight
            try:
                online = _em_br_fetch_online_status()
                em_set_browser_extension_online(online)
            except Exception:
                em_set_browser_extension_online(False)
            finally:
                with _em_br_lock:
                    _em_br_poll_inflight = False

        t = _em_br_th.Thread(target=_worker)
        t.daemon = True
        t.start()
        return True

    store.browser_extension_online = False

    _em_orig_mas_checkForWindowReacts = getattr(store, "mas_checkForWindowReacts", None)

    def em_guarded_mas_checkForWindowReacts():
        em_refresh_browser_extension_status_async(force=False)
        with _em_br_lock:
            _em_br_apply_guard_state(bool(_em_br_online))
        if _em_orig_mas_checkForWindowReacts is not None:
            return _em_orig_mas_checkForWindowReacts()
        return None

    if _em_orig_mas_checkForWindowReacts is not None and not getattr(store, "_em_browser_guard_installed", False):
        store.mas_checkForWindowReacts = em_guarded_mas_checkForWindowReacts
        store._em_browser_guard_installed = True

    @store.mas_submod_utils.functionplugin("ch30_loop", priority=-140)
    def _em_browser_guard_ch30_hook():
        em_refresh_browser_extension_status_async(force=False)
