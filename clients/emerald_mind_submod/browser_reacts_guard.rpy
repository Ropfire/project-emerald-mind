# -*- coding: utf-8 -*-
# Project Emerald Mind - Non-Destructive Browser Window Reacts Guard (Apache License 2.0)
# Strictly Python 2.7.10 / Ren'Py 6.99 compatible (UTF-8 without BOM, no UI emoji).
# NEVER mutates Event.unlocked or persistent._mas_windowreacts_database!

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

    try:
        import em_runtime as _em_br_rt
    except ImportError:
        _em_br_rt = None

    EM_BROWSER_PROCESS_NAMES = set([
        u"chrome.exe", u"msedge.exe", u"firefox.exe", u"brave.exe",
        u"opera.exe", u"vivaldi.exe", u"yandex.exe", u"arc.exe",
        u"chromium.exe", u"waterfox.exe", u"zen.exe",
    ])

    _em_br_last_poll_ts = 0.0
    _em_br_poll_inflight = False
    _em_br_poll_interval = 20.0

    def _em_br_get_rt():
        global _em_br_rt
        if _em_br_rt is None:
            try:
                import em_runtime as _em_br_rt
            except ImportError:
                return None
        return _em_br_rt

    def em_is_browser_extension_online():
        rt = _em_br_get_rt()
        if rt is None:
            return False
        return bool(rt.get_handle("browser_ext_online", False))

    def em_set_browser_extension_online(online):
        flag = bool(online)
        rt = _em_br_get_rt()
        if rt is not None:
            rt.set_handle("browser_ext_online", flag)
        return flag

    def _em_br_fetch_online_status(base_url, api_auth):
        url = str(base_url).rstrip("/") + "/api/browser/overview"
        headers = {
            "Accept": "application/json",
            "User-Agent": "MAS-MonikaAI/1.0",
        }
        if api_auth:
            headers["Authorization"] = api_auth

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
        rt = _em_br_get_rt()
        if rt is None:
            return False
        lock = rt.get_lock("browser_reacts")
        with lock:
            if _em_br_poll_inflight:
                return False
            if (not force) and (now_ts - _em_br_last_poll_ts) < _em_br_poll_interval:
                return False
            _em_br_poll_inflight = True
            _em_br_last_poll_ts = now_ts

        base_fn = getattr(store, "mas_ai_backend_base_url", None)
        base_url = base_fn() if base_fn else getattr(persistent, "_mas_ai_backend_url", "http://127.0.0.1:23333")
        auth_fn = getattr(store, "mas_ai_api_authorization", None)
        api_auth = None
        if auth_fn is not None:
            try:
                api_auth = auth_fn(base_url)
            except Exception:
                api_auth = None

        def _worker():
            global _em_br_poll_inflight
            try:
                online = _em_br_fetch_online_status(base_url, api_auth)
                em_set_browser_extension_online(online)
            except Exception:
                em_set_browser_extension_online(False)
            finally:
                with lock:
                    _em_br_poll_inflight = False

        t = _em_br_th.Thread(target=_worker)
        t.daemon = True
        t.start()
        return True

    def _em_br_foreground_is_browser():
        snap_fn = getattr(store, "mas_ai_get_local_window_snapshot", None)
        if not callable(snap_fn):
            return False
        try:
            snap = snap_fn()
            if hasattr(snap, "get"):
                win = snap.get("window")
                if hasattr(win, "get"):
                    proc = (win.get("process") or u"").strip().lower()
                    if proc in EM_BROWSER_PROCESS_NAMES:
                        return True
        except Exception:
            pass
        return False

    _em_orig_mas_checkForWindowReacts = getattr(store, "mas_checkForWindowReacts", None)

    def em_guarded_mas_checkForWindowReacts():
        em_refresh_browser_extension_status_async(force=False)
        if em_is_browser_extension_online() and _em_br_foreground_is_browser():
            return None
        if _em_orig_mas_checkForWindowReacts is not None:
            return _em_orig_mas_checkForWindowReacts()
        return None

    if _em_orig_mas_checkForWindowReacts is not None and not getattr(store, "_em_browser_guard_installed", False):
        store.mas_checkForWindowReacts = em_guarded_mas_checkForWindowReacts
        store._em_browser_guard_installed = True

    @store.mas_submod_utils.functionplugin("ch30_loop", priority=-140)
    def _em_browser_guard_ch30_hook():
        em_refresh_browser_extension_status_async(force=False)
