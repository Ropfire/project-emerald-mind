# -*- coding: utf-8 -*-
# Project Emerald Mind - MAS Client Notifications, Focus Check, Taskbar Flash & Unread Queue
# Strictly Python 2.7.10 / Ren'Py 6.99 compatible (UTF-8 without BOM)

default persistent._mas_ai_notif_toast = True
default persistent._mas_ai_notif_flash = True
default persistent._mas_ai_notif_sound = True
default persistent._mas_ai_notif_privacy = "smart"
default persistent._mas_ai_notif_sound_mode = "mas_default"
default persistent._mas_ai_notif_custom_sound = u""
default persistent._mas_ai_notif_volume = 0.8
default persistent._mas_ai_notif_dnd_system = True
default persistent._mas_ai_notif_dnd_fullscreen = True
default persistent._mas_ai_notif_dnd_calls = True
default persistent._mas_ai_notif_dnd_night = False
default persistent._mas_ai_notif_escalation = "smart_escalation"

init 12 python:
    import os as _mas_ntf_os
    import time as _mas_ntf_time
    import json as _mas_ntf_json
    import subprocess as _mas_ntf_subprocess
    import threading as _mas_ntf_threading

    try:
        import requests as _mas_ntf_requests
    except ImportError:
        _mas_ntf_requests = None

    try:
        import urllib2 as _mas_ntf_urllib2
    except ImportError:
        _mas_ntf_urllib2 = None

    # Register "AI Chat" in native MAS Alerts filter dict once
    try:
        _filters = getattr(persistent, "_mas_windowreacts_notif_filters", None)
        if hasattr(_filters, "get") and "AI Chat" not in _filters:
            _filters["AI Chat"] = True
    except Exception:
        pass

    store._mas_ai_unread_queue = []
    store._mas_ai_unread_delivery_queued = False
    store._mas_ai_notif_dnd_active = False
    store._mas_ai_notif_dnd_reasons = []
    store._mas_ai_notif_afk = False
    _mas_ai_notif_seen_ids = set()
    _mas_ai_notif_queue_lock = _mas_ntf_threading.Lock()
    _mas_ai_notif_poller_started = False

    def _mas_ai_find_own_hwnd():
        if not getattr(renpy, "windows", False):
            return None
        try:
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.windll.user32
            own_pid = _mas_ntf_os.getpid()

            # Fast check: foreground or active window belonging to our PID
            fg = user32.GetForegroundWindow()
            if fg:
                pid = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(fg, ctypes.byref(pid))
                if int(pid.value) == int(own_pid):
                    return int(fg)

            found = []
            WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

            def _cb(hwnd, _lp):
                pid = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if int(pid.value) == int(own_pid) and user32.IsWindowVisible(hwnd):
                    found.append(int(hwnd))
                    return False
                return True

            cb_ref = WNDENUMPROC(_cb)
            user32.EnumWindows(cb_ref, 0)
            return found[0] if found else None
        except Exception:
            return None

    def mas_ai_is_window_focused():
        """
        Reliable window focus check via WinAPI GetForegroundWindow + GetWindowThreadProcessId == os.getpid(),
        with fallback to renpy.display.interface.keyboard_focused. Never uses mas_isFocused().
        """
        if getattr(renpy, "windows", False):
            try:
                import ctypes
                from ctypes import wintypes
                user32 = ctypes.windll.user32
                hwnd = user32.GetForegroundWindow()
                if not hwnd:
                    return False
                pid = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                return int(pid.value) == int(_mas_ntf_os.getpid())
            except Exception:
                pass
        try:
            iface = getattr(renpy.display, "interface", None)
            if iface is not None and hasattr(iface, "keyboard_focused"):
                return bool(iface.keyboard_focused)
        except Exception:
            pass
        return True

    def mas_ai_flash_taskbar():
        """Flashes DDLC.exe taskbar icon until foregrounded (FLASHW_TRAY | FLASHW_TIMERNOFG)."""
        if not getattr(persistent, "_mas_ai_notif_flash", True):
            return False
        if getattr(store, "_mas_ai_notif_dnd_active", False):
            return False
        if not getattr(renpy, "windows", False):
            return False
        try:
            import ctypes
            from ctypes import wintypes

            class FLASHWINFO(ctypes.Structure):
                _fields_ = [
                    ("cbSize", wintypes.UINT),
                    ("hwnd", wintypes.HWND),
                    ("dwFlags", wintypes.DWORD),
                    ("uCount", wintypes.UINT),
                    ("dwTimeout", wintypes.DWORD),
                ]

            hwnd = _mas_ai_find_own_hwnd()
            if not hwnd:
                return False
            info = FLASHWINFO()
            info.cbSize = ctypes.sizeof(FLASHWINFO)
            info.hwnd = hwnd
            info.dwFlags = 0x00000002 | 0x0000000C  # FLASHW_TRAY | FLASHW_TIMERNOFG
            info.uCount = 0
            info.dwTimeout = 0
            ctypes.windll.user32.FlashWindowEx(ctypes.byref(info))
            return True
        except Exception:
            return False

    def mas_ai_play_notif_sound():
        """Plays native MAS notif.wav or user custom sound with configured volume."""
        if not getattr(persistent, "_mas_ai_notif_sound", True):
            return False
        if getattr(store, "_mas_ai_notif_dnd_active", False):
            return False
        try:
            vol = float(getattr(persistent, "_mas_ai_notif_volume", 0.8) or 0.8)
            vol = max(0.0, min(1.0, vol))
            sound_path = "mod_assets/sounds/effects/notif.wav"
            if getattr(persistent, "_mas_ai_notif_sound_mode", "mas_default") == "custom":
                custom = getattr(persistent, "_mas_ai_notif_custom_sound", u"") or u""
                if custom and renpy.loadable(custom):
                    sound_path = custom
            renpy.sound.play(sound_path, relative_volume=vol)
            return True
        except Exception:
            return False

    def _mas_ai_ntf_http(method, path, payload=None, timeout=4.0):
        try:
            base_url_fn = getattr(store, "mas_ai_backend_base_url", None)
            base_url = base_url_fn() if base_url_fn else getattr(persistent, "_mas_ai_backend_url", "http://127.0.0.1:23333")
            url = base_url.rstrip("/") + path
            headers = {"User-Agent": "MAS-MonikaAI/1.0"}
            auth_fn = getattr(store, "mas_ai_api_authorization", None)
            if auth_fn:
                tok = auth_fn(base_url)
                if tok:
                    headers["Authorization"] = tok
            data_bytes = None
            if payload is not None:
                headers["Content-Type"] = "application/json; charset=utf-8"
                data_bytes = _mas_ntf_json.dumps(payload).encode("utf-8")

            if _mas_ntf_requests is not None:
                if method == "POST":
                    r = _mas_ntf_requests.post(url, data=data_bytes, headers=headers, timeout=timeout, allow_redirects=False)
                else:
                    r = _mas_ntf_requests.get(url, headers=headers, timeout=timeout, allow_redirects=False)
                try:
                    if 200 <= r.status_code < 300:
                        return r.json()
                finally:
                    r.close()
                return None

            if _mas_ntf_urllib2 is not None:
                req = _mas_ntf_urllib2.Request(url, data=data_bytes, headers=headers)
                if method == "POST" and data_bytes is None:
                    req.get_method = lambda: "POST"
                open_fn = getattr(store, "mas_ai_urlopen_no_redirect", None)
                h = open_fn(req, timeout=timeout) if open_fn else _mas_ntf_urllib2.urlopen(req, timeout=timeout)
                try:
                    if h.getcode() == 200:
                        return _mas_ntf_json.loads(h.read().decode("utf-8", "ignore"))
                finally:
                    h.close()
        except Exception:
            pass
        return None

    def _mas_ai_compact_local_queue_locked():
        now = _mas_ntf_time.time()
        proactive_items = [it for it in store._mas_ai_unread_queue if it.get("event_type") == "proactive"]
        stale_proactive = [it for it in proactive_items if (now - float(it.get("created_at") or now)) > 3600.0]
        if len(proactive_items) >= 2 and stale_proactive:
            newest = max(proactive_items, key=lambda x: float(x.get("created_at") or 0.0))
            store._mas_ai_unread_queue = [
                it for it in store._mas_ai_unread_queue
                if (it.get("event_type") != "proactive") or (it is newest) or ((now - float(it.get("created_at") or now)) <= 3600.0)
            ]

    def _mas_ai_xml_escape(text):
        s = (text or u"")
        if not isinstance(s, unicode):
            try:
                s = s.decode("utf-8", "ignore")
            except Exception:
                s = unicode(s)
        cleaned = u"".join(ch if (ord(ch) >= 32 or ch in u"\n\t") else u" " for ch in s)
        cleaned = u" ".join(cleaned.split())
        if len(cleaned) > 140:
            cleaned = cleaned[:137].rstrip() + u"..."
        return (
            cleaned.replace(u"&", u"&amp;")
            .replace(u"<", u"&lt;")
            .replace(u">", u"&gt;")
            .replace(u'"', u"&quot;")
            .replace(u"'", u"&apos;")
        )

    def _mas_ai_fire_local_windows_toast(title, body_text):
        """Fallback native Windows 10/11 Toast when backend /api/notifications is unreachable."""
        if not getattr(renpy, "windows", False):
            return False
        try:
            try:
                import _winreg as _ntf_reg
                k = _ntf_reg.CreateKey(_ntf_reg.HKEY_CURRENT_USER, r"Software\Classes\AppUserModelId\ProjectEmeraldMind.MAS")
                try:
                    _ntf_reg.SetValueEx(k, "DisplayName", 0, _ntf_reg.REG_SZ, "Monika After Story")
                finally:
                    _ntf_reg.CloseKey(k)
            except Exception:
                pass

            safe_t = _mas_ai_xml_escape(title or em_t(u"ntf.monika_title", u"Моника"))
            safe_b = _mas_ai_xml_escape(body_text or em_t(u"ntf.default_body", u"У меня для тебя есть сообщение~"))
            xml_doc = (
                u'<toast><visual><binding template="ToastGeneric">'
                u"<text>%s</text><text>%s</text>"
                u"</binding></visual></toast>"
            ) % (safe_t, safe_b)
            hex_str = xml_doc.encode("utf-8").encode("hex")
            ps_script = (
                "$ErrorActionPreference='SilentlyContinue';"
                "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime] | Out-Null;"
                "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType=WindowsRuntime] | Out-Null;"
                "$bytes = for($i=0; $i -lt %d; $i+=2) { [Convert]::ToByte('%s'.Substring($i,2),16) };"
                "$xmlStr = [System.Text.Encoding]::UTF8.GetString($bytes);"
                "$doc = New-Object Windows.Data.Xml.Dom.XmlDocument;"
                "$doc.LoadXml($xmlStr);"
                "$toast = [Windows.UI.Notifications.ToastNotification]::new($doc);"
                "$toast.Tag = 'monika_mas_alert'; $toast.Group = 'monika_mas_alert';"
                "$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('ProjectEmeraldMind.MAS');"
                "$notifier.Show($toast);"
            ) % (len(hex_str), hex_str)
            _mas_ntf_subprocess.Popen(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps_script],
                creationflags=0x08000000,
            )
            return True
        except Exception:
            return False

    def mas_ai_queue_unread_reply(boxes, event_type="proactive", actions=None, approvals=None, is_private=False, raw_text=u"", alert_id=None):
        """Stores an unfocused AI reply in _mas_ai_unread_queue and fires allowed PC alerts."""
        item = {
            "alert_id": alert_id,
            "event_type": event_type,
            "boxes": list(boxes or []),
            "actions": list(actions or []),
            "approvals": list(approvals or []),
            "raw_text": raw_text or u"",
            "created_at": _mas_ntf_time.time(),
        }
        with _mas_ai_notif_queue_lock:
            store._mas_ai_unread_queue.append(item)
            _mas_ai_compact_local_queue_locked()
        _mas_ai_delay_native_randchat(60)

        if alert_id is None and raw_text:
            def _enqueue_worker():
                _flush_fn = getattr(store, "mas_ai_flush_dialogue_state_sync", None)
                if _flush_fn is not None:
                    _flush_fn(1.5)
                res = _mas_ai_ntf_http("POST", "/api/notifications/enqueue", {
                    "event_type": event_type,
                    "title": em_t(u"ntf.monika_title", u"Моника"),
                    "text": raw_text[:1500],
                    "is_private_or_18plus": bool(is_private),
                })
                if hasattr(res, "get") and res.get("alert_id"):
                    item["alert_id"] = res["alert_id"]
                    _mas_ai_notif_seen_ids.add(res["alert_id"])
                elif (
                    getattr(persistent, "_mas_ai_notif_toast", True)
                    and (not getattr(store, "_mas_ai_notif_dnd_active", False))
                    and (not getattr(store, "_mas_ai_notif_afk", False))
                    and (not mas_ai_is_window_focused())
                ):
                    priv = str(getattr(persistent, "_mas_ai_notif_privacy", "smart") or "smart")
                    toast_msg = em_t(u"ntf.default_body", u"У меня для тебя есть сообщение~") if (bool(is_private) or priv == "intrigue") else raw_text
                    _mas_ai_fire_local_windows_toast(em_t(u"ntf.monika_title", u"Моника"), toast_msg)
            t = _mas_ntf_threading.Thread(target=_enqueue_worker)
            t.daemon = True
            t.start()

        if not getattr(store, "_mas_ai_notif_afk", False) and not getattr(store, "_mas_ai_notif_dnd_active", False):
            mas_ai_flash_taskbar()
            mas_ai_play_notif_sound()

    def mas_ai_sync_notif_settings_async():
        def _worker():
            payload = {
                "toast_enabled": bool(getattr(persistent, "_mas_ai_notif_toast", True)),
                "flash_enabled": bool(getattr(persistent, "_mas_ai_notif_flash", True)),
                "sound_enabled": bool(getattr(persistent, "_mas_ai_notif_sound", True)),
                "privacy_mode": str(getattr(persistent, "_mas_ai_notif_privacy", "smart") or "smart"),
                "sound_mode": str(getattr(persistent, "_mas_ai_notif_sound_mode", "mas_default") or "mas_default"),
                "custom_sound_path": getattr(persistent, "_mas_ai_notif_custom_sound", u"") or u"",
                "sound_volume": float(getattr(persistent, "_mas_ai_notif_volume", 0.8) or 0.8),
                "dnd_system": bool(getattr(persistent, "_mas_ai_notif_dnd_system", True)),
                "dnd_fullscreen": bool(getattr(persistent, "_mas_ai_notif_dnd_fullscreen", True)),
                "dnd_calls": bool(getattr(persistent, "_mas_ai_notif_dnd_calls", True)),
                "dnd_night": bool(getattr(persistent, "_mas_ai_notif_dnd_night", False)),
                "escalation_mode": str(getattr(persistent, "_mas_ai_notif_escalation", "smart_escalation") or "smart_escalation"),
            }
            _mas_ai_ntf_http("POST", "/api/notifications/settings", payload)
        t = _mas_ntf_threading.Thread(target=_worker)
        t.daemon = True
        t.start()

    def mas_ai_set_manual_dnd_async(minutes):
        def _worker():
            res = _mas_ai_ntf_http("POST", "/api/notifications/settings", {"dnd_manual_minutes": float(minutes)})
            if hasattr(res, "get"):
                store._mas_ai_notif_dnd_active = bool(res.get("dnd_active", False))
                store._mas_ai_notif_dnd_reasons = list(res.get("active_dnd_reasons") or [])
        t = _mas_ntf_threading.Thread(target=_worker)
        t.daemon = True
        t.start()

    def _mas_ai_notif_poll_loop():
        _mas_ntf_time.sleep(5.0)
        while True:
            try:
                _dlg_active_fn = getattr(store, "mas_ai_is_dialogue_active", None)
                if _dlg_active_fn is not None and _dlg_active_fn():
                    _mas_ntf_time.sleep(2.5)
                    continue
                data = _mas_ai_ntf_http("GET", "/api/notifications/pending", timeout=4.0)
                if hasattr(data, "get"):
                    store._mas_ai_notif_dnd_active = bool(data.get("dnd_active", False))
                    store._mas_ai_notif_dnd_reasons = list(data.get("dnd_reasons") or [])
                    store._mas_ai_notif_afk = bool(data.get("afk", False))
                    items = data.get("items") or []
                    new_arrived = False
                    for entry in items:
                        if not hasattr(entry, "get"):
                            continue
                        aid = entry.get("id")
                        if not aid or aid in _mas_ai_notif_seen_ids:
                            continue
                        _mas_ai_notif_seen_ids.add(aid)
                        fp = entry.get("full_payload") or {}
                        reply_txt = fp.get("response") or entry.get("preview_text") or u""
                        if not reply_txt:
                            continue
                        segs = fp.get("segments") or []
                        exp = fp.get("expression") or "1eua"
                        flat_fn = getattr(store, "mas_ai_flatten_dialogue_boxes", None)
                        boxes = flat_fn(segs, fallback_text=reply_txt, fallback_exp=exp) if flat_fn else [{"expression": exp, "text": reply_txt, "keep_expression": False, "audio_id": None}]
                        with _mas_ai_notif_queue_lock:
                            store._mas_ai_unread_queue.append({
                                "alert_id": aid,
                                "event_type": entry.get("event_type") or "proactive",
                                "boxes": boxes,
                                "actions": list(fp.get("actions") or []),
                                "approvals": list(fp.get("pending_approvals") or []),
                                "raw_text": reply_txt,
                                "created_at": float(entry.get("created_at") or _mas_ntf_time.time()),
                            })
                            _mas_ai_compact_local_queue_locked()
                        new_arrived = True

                    if new_arrived:
                        _mas_ai_delay_native_randchat(60)
                    if new_arrived and (not mas_ai_is_window_focused()) and (not store._mas_ai_notif_afk) and (not store._mas_ai_notif_dnd_active):
                        mas_ai_flash_taskbar()
                        mas_ai_play_notif_sound()
            except Exception:
                pass
            _mas_ntf_time.sleep(8.0)

    def mas_ai_start_notif_poller():
        global _mas_ai_notif_poller_started
        if _mas_ai_notif_poller_started:
            return
        _mas_ai_notif_poller_started = True
        t = _mas_ntf_threading.Thread(target=_mas_ai_notif_poll_loop)
        t.daemon = True
        t.start()

    def _mas_ai_delay_native_randchat(min_seconds=60):
        """Отодвигает нативный mas_randchat, чтобы случайные темы/песни MAS не перебивали AI-уведомление."""
        rc = getattr(store, "mas_randchat", None)
        if rc is None:
            return
        try:
            cur = int(getattr(rc, "rand_chat_waittime_left", 0) or 0)
            if cur < int(min_seconds):
                rc.rand_chat_waittime_left = int(min_seconds)
        except Exception:
            pass

    def _mas_ai_install_randchat_guard():
        rc = getattr(store, "mas_randchat", None)
        if rc is None or getattr(rc, "_mas_ai_randchat_guarded", False):
            return
        orig_waited = getattr(rc, "waitedLongEnough", None)
        if orig_waited is None:
            return

        def _guarded_waited_long_enough():
            with _mas_ai_notif_queue_lock:
                has_unread = len(store._mas_ai_unread_queue) > 0
            _dlg_active_fn = getattr(store, "mas_ai_is_dialogue_active", None)
            _dlg_active = bool(_dlg_active_fn()) if _dlg_active_fn is not None else False
            if (
                _dlg_active
                or has_unread
                or getattr(store, "_mas_ai_unread_delivery_queued", False)
                or mas_inEVL("mas_ai_unread_delivery")
                or mas_inEVL("monika_ai_proactive_event")
                or (not mas_ai_is_window_focused())
            ):
                _mas_ai_delay_native_randchat(45)
                return False
            return orig_waited()

        rc._mas_ai_orig_waited = orig_waited
        rc.waitedLongEnough = _guarded_waited_long_enough
        rc._mas_ai_randchat_guarded = True

    def mas_ai_request_unread_delivery():
        if not getattr(store.hkb_button, "talk_enabled", False):
            return
        with _mas_ai_notif_queue_lock:
            has_items = len(store._mas_ai_unread_queue) > 0
        if not has_items:
            store._mas_ai_unread_delivery_queued = False
            return
        if getattr(store, "_mas_ai_unread_delivery_queued", False):
            return
        if mas_inEVL("mas_ai_unread_delivery"):
            return
        _mas_ai_delay_native_randchat(90)
        store._mas_ai_unread_delivery_queued = True
        MASEventList.push("mas_ai_unread_delivery", skipeval=True)

    def mas_ai_tick_unread_delivery():
        _dlg_active_fn = getattr(store, "mas_ai_is_dialogue_active", None)
        if _dlg_active_fn is not None and _dlg_active_fn():
            return
        with _mas_ai_notif_queue_lock:
            if not store._mas_ai_unread_queue:
                return
        _mas_ai_delay_native_randchat(60)
        if not getattr(store.hkb_button, "talk_enabled", False):
            return
        if renpy.get_screen("mas_input_screen") or renpy.get_screen("em_input_screen") or renpy.get_screen("mas_ai_voice_input") or renpy.get_screen("input"):
            return
        if mas_ai_is_window_focused():
            mas_ai_request_unread_delivery()
            renpy.jump("ch30_loop")

    @store.mas_submod_utils.functionplugin("ch30_loop", priority=-200)
    def mas_ai_unread_ch30_priority_hook():
        _dlg_active_fn = getattr(store, "mas_ai_is_dialogue_active", None)
        if _dlg_active_fn is not None and _dlg_active_fn():
            return
        with _mas_ai_notif_queue_lock:
            has_unread = len(store._mas_ai_unread_queue) > 0
        if not has_unread:
            return
        _mas_ai_delay_native_randchat(60)
        if mas_ai_is_window_focused() and getattr(store.hkb_button, "talk_enabled", False):
            mas_ai_request_unread_delivery()

    if "mas_ai_unread_badge" not in config.overlay_screens:
        config.overlay_screens.append("mas_ai_unread_badge")

    _mas_ai_install_randchat_guard()
    mas_ai_start_notif_poller()


# Невидимый watcher автодоставки при возврате фокуса (без визуального бейджа в самом окне MAS -
# все уведомления показываются снаружи: Windows Toast / мигание / звук / Telegram).
screen mas_ai_unread_badge():
    zorder 51
    if renpy.get_screen("hkb_overlay") and store._mas_ai_unread_queue:
        timer 0.5 repeat True action Function(mas_ai_tick_unread_delivery)


screen mas_ai_notifications_settings():
    modal True
    zorder 96
    python:
        _vol_pct = int(round(float(getattr(persistent, "_mas_ai_notif_volume", 0.8) or 0.8) * 100))

    frame:
        xalign 0.5
        yalign 0.5
        xsize 780
        padding (24, 20)

        vbox:
            spacing 8
            text em_t(u"ntf.screen_title", u"Настройки уведомлений MAS") size 24 xalign 0.5

            hbox:
                style_prefix "check"
                spacing 14
                textbutton em_t(u"ntf.win_toast", u"Всплывашка Windows: {0}").format(bool(getattr(persistent, "_mas_ai_notif_toast", True))):
                    selected bool(getattr(persistent, "_mas_ai_notif_toast", True))
                    action [ToggleField(persistent, "_mas_ai_notif_toast", True, False), Function(mas_ai_sync_notif_settings_async)]
                textbutton em_t(u"ntf.taskbar_flash", u"Мигание иконки: {0}").format(bool(getattr(persistent, "_mas_ai_notif_flash", True))):
                    selected bool(getattr(persistent, "_mas_ai_notif_flash", True))
                    action [ToggleField(persistent, "_mas_ai_notif_flash", True, False), Function(mas_ai_sync_notif_settings_async)]
                textbutton em_t(u"ntf.sound", u"Звук: {0}").format(bool(getattr(persistent, "_mas_ai_notif_sound", True))):
                    selected bool(getattr(persistent, "_mas_ai_notif_sound", True))
                    action [ToggleField(persistent, "_mas_ai_notif_sound", True, False), Function(mas_ai_sync_notif_settings_async)]

            hbox:
                style_prefix "check"
                spacing 10
                textbutton em_t(u"ntf.volume_dec", u"Громкость звука: {0}% (-10%)").format(_vol_pct):
                    action [SetField(persistent, "_mas_ai_notif_volume", max(0.0, round(float(getattr(persistent, "_mas_ai_notif_volume", 0.8)) - 0.1, 1))), Function(mas_ai_sync_notif_settings_async)]
                textbutton u"+10%":
                    action [SetField(persistent, "_mas_ai_notif_volume", min(1.0, round(float(getattr(persistent, "_mas_ai_notif_volume", 0.8)) + 0.1, 1))), Function(mas_ai_sync_notif_settings_async)]
                textbutton em_t(u"ntf.test_sound", u"Проверить звук"):
                    action Function(mas_ai_play_notif_sound)

            hbox:
                style_prefix "check"
                spacing 10
                textbutton em_t(u"ntf.dnd_win", u"DND Windows: {0}").format(bool(getattr(persistent, "_mas_ai_notif_dnd_system", True))):
                    selected bool(getattr(persistent, "_mas_ai_notif_dnd_system", True))
                    action [ToggleField(persistent, "_mas_ai_notif_dnd_system", True, False), Function(mas_ai_sync_notif_settings_async)]
                textbutton em_t(u"ntf.dnd_fullscreen", u"DND Игры/Фильмы: {0}").format(bool(getattr(persistent, "_mas_ai_notif_dnd_fullscreen", True))):
                    selected bool(getattr(persistent, "_mas_ai_notif_dnd_fullscreen", True))
                    action [ToggleField(persistent, "_mas_ai_notif_dnd_fullscreen", True, False), Function(mas_ai_sync_notif_settings_async)]
                textbutton em_t(u"ntf.dnd_calls", u"DND Созвоны: {0}").format(bool(getattr(persistent, "_mas_ai_notif_dnd_calls", True))):
                    selected bool(getattr(persistent, "_mas_ai_notif_dnd_calls", True))
                    action [ToggleField(persistent, "_mas_ai_notif_dnd_calls", True, False), Function(mas_ai_sync_notif_settings_async)]

            hbox:
                style_prefix "check"
                spacing 12
                textbutton em_t(u"ntf.dnd_1h", u"Не беспокоить на 1 час"):
                    action Function(mas_ai_set_manual_dnd_async, 60)
                textbutton em_t(u"ntf.dnd_reset", u"Сбросить DND"):
                    action Function(mas_ai_set_manual_dnd_async, 0)

            hbox:
                style_prefix "check"
                xalign 0.5
                textbutton em_t(u"close", u"Закрыть"):
                    action Hide("mas_ai_notifications_settings")


label mas_ai_unread_delivery:
    if hasattr(store, "mas_ai_set_dialogue_active"):
        $ store.mas_ai_set_dialogue_active(True, source="proactive")
    python:
        _ntf_items = []
        with _mas_ai_notif_queue_lock:
            _mas_ai_compact_local_queue_locked()
            _ntf_items = list(store._mas_ai_unread_queue)
            store._mas_ai_unread_queue = []
        store._mas_ai_unread_delivery_queued = False

        def _mas_ai_ack_single_async(aid):
            if not aid:
                return
            def _ack_one(target_id):
                _mas_ai_ntf_http("POST", "/api/notifications/{}/ack".format(target_id), {})
            _t_ack = _mas_ntf_threading.Thread(target=_ack_one, args=(aid,))
            _t_ack.daemon = True
            _t_ack.start()

    while _ntf_items:
        python:
            _cur_ntf = _ntf_items.pop(0)
            _cur_boxes = _cur_ntf.get("boxes") or []
            _cur_actions = _cur_ntf.get("actions") or []
            _cur_approvals = _cur_ntf.get("approvals") or []
            if _cur_boxes:
                mas_ai_speak_boxes(_cur_boxes)
            _mas_ai_ack_single_async(_cur_ntf.get("alert_id"))
        if getattr(store, "_mas_ai_interrupt_speech", False):
            python:
                if _ntf_items:
                    with _mas_ai_notif_queue_lock:
                        store._mas_ai_unread_queue = list(_ntf_items) + list(store._mas_ai_unread_queue)
            $ store._mas_ai_interrupt_speech = False
            if hasattr(store, "mas_ai_set_dialogue_active"):
                $ store.mas_ai_set_dialogue_active(True, source="player")
            jump monika_ai_spaceroom_chat
        if _cur_actions and renpy.has_label("mas_ai_run_actions"):
            call mas_ai_run_actions(_cur_actions)
        if _cur_approvals and renpy.has_label("mas_ai_handle_recipe_approvals"):
            call mas_ai_handle_recipe_approvals(_cur_approvals)

    python:
        _mas_ai_delay_native_randchat(90)
        if hasattr(store, "mas_ai_set_dialogue_active"):
            try:
                store.mas_ai_set_dialogue_active(False)
            except Exception:
                pass
        elif hasattr(store, "mas_ai_reset_proactive_timer"):
            try:
                store.mas_ai_reset_proactive_timer()
            except Exception:
                pass
    $ renpy.show("monika 1eua")
    return
