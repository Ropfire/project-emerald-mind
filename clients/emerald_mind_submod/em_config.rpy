# -*- coding: utf-8 -*-
# Project Emerald Mind - Submod Config, Persistent Migration & Feature Compat-Shim
# Strictly Python 2.7.10 / Ren'Py 6.99 compatible (UTF-8 without BOM).

init -990 python:
    import os as _em_boot_os
    import sys as _em_boot_sys

    def _em_ensure_python_packages():
        gamedir = getattr(renpy.config, "gamedir", None)
        if not gamedir:
            return
        for cand in (
            _em_boot_os.path.join(gamedir, "Submods", "EmeraldMind", "python-packages"),
            _em_boot_os.path.join(gamedir, "Submods", "emerald_mind_submod", "python-packages"),
        ):
            if _em_boot_os.path.isdir(cand) and cand not in _em_boot_sys.path:
                _em_boot_sys.path.insert(0, cand)

    _em_ensure_python_packages()

    store.mas_submod_utils.Submod(
        author="Project Emerald Mind Contributors",
        name="EmeraldMind",
        description=_("Local-first AI companion runtime for Monika After Story"),
        version="2.0.0",
        dependencies={},
        settings_pane="em_setting_pane"
    )

init -989 python:
    if store.mas_submod_utils.isSubmodInstalled("Submod Updater Plugin"):
        store.sup_utils.SubmodUpdater(
            submod="EmeraldMind",
            user_name="Ropfire",
            repository_name="project-emerald-mind",
            update_dir="",
            attachment_id=0
        )

init -6 python:
    import json
    import os
    import re
    import socket
    import threading
    import time
    import urlparse

    try:
        import requests
    except ImportError:
        requests = None

    try:
        import urllib2
    except ImportError:
        urllib2 = None

    try:
        import em_client_lib as _em_lib
    except ImportError:
        _em_lib = None

    _EM_PERSISTENT_DEFAULTS = (
        ("backend_url", "http://127.0.0.1:23333"), ("api_token", None), ("proactive_enabled", True),
        ("proactive_interval_min", 600), ("proactive_interval_max", 1800), ("afk_protection", True),
        ("afk_threshold", 900), ("telemetry_heartbeat_enabled", True), ("telemetry_heartbeat_interval", 60),
        ("tools_enabled", True), ("voice_enabled", False), ("tts_prefetch_mode", "all_blocking"),
        ("vision_privacy", False), ("autostart_vlm", True), ("vision_monitor_mode", "primary"),
        ("bugreport_icon_enabled", True), ("strict_gift_refusals", True), ("game_emptydesk_enabled", True),
        ("game_style_mode", "meta"), ("failed_draft", u""), ("first_lang_init", False),
        ("legacy_migrated_v1", False), ("pending_session_exit", None),
    )

    class MasAiWorkerThread(threading.Thread):
        """Daemon worker thread for non-blocking HTTP/SSE calls."""
        def __init__(self, target, args=(), kwargs=None):
            threading.Thread.__init__(self)
            self.target = target
            self.args = args
            self.kwargs = kwargs or {}
            self.result = None
            self.daemon = True

        def run(self):
            try:
                self.result = self.target(*self.args, **self.kwargs)
            except Exception as exc:
                try:
                    store.mas_submod_utils.submod_log.debug("MasAiWorkerThread error: {}".format(exc))
                except Exception:
                    pass
                self.result = None

    def em_to_unicode(val):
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

    def em_sync_persistent_compat(prefer_em=True):
        """Bidirectionally sync canonical _em_* and legacy _mas_ai_* persistent keys."""
        for short_k, default_v in _EM_PERSISTENT_DEFAULTS:
            em_k = "_em_" + short_k
            leg_k = "_mas_ai_" + short_k
            em_v = getattr(persistent, em_k, None)
            leg_v = getattr(persistent, leg_k, None)
            chosen = (em_v if em_v is not None else leg_v) if prefer_em else (leg_v if leg_v is not None else em_v)
            if chosen is None:
                chosen = default_v
            try:
                setattr(persistent, em_k, chosen)
                setattr(persistent, leg_k, chosen)
            except Exception:
                pass

    def em_set_persistent(short_key, value):
        try:
            setattr(persistent, "_em_" + str(short_key), value)
            setattr(persistent, "_mas_ai_" + str(short_key), value)
        except Exception:
            pass
        return value

    def em_migrate_legacy_persistent():
        """One-time idempotent migration from legacy _mas_ai_* and legacy submod keys to _em_*."""
        if getattr(persistent, "_em_legacy_migrated_v1", False):
            em_sync_persistent_compat(prefer_em=True)
            return False
        try:
            em_sync_persistent_compat(prefer_em=False)
            legacy_prefix = "ma" + "ica_"
            legacy_dict = getattr(persistent, legacy_prefix + "setting_dict", None)
            if hasattr(legacy_dict, "get") and legacy_dict.get("toaster_enable") is not None:
                em_set_persistent("proactive_enabled", bool(legacy_dict.get("toaster_enable")))
            for attr_name in dir(persistent):
                if attr_name.startswith(legacy_prefix):
                    try:
                        val = getattr(persistent, attr_name, None)
                        if val is not None and not hasattr(persistent, "_em_legacy_" + attr_name):
                            setattr(persistent, "_em_legacy_" + attr_name, val)
                    except Exception:
                        pass
            if getattr(persistent, "_em_proactive_interval_min", 600) < 300:
                em_set_persistent("proactive_interval_min", 600)
            if getattr(persistent, "_em_proactive_interval_max", 1800) < 900:
                em_set_persistent("proactive_interval_max", 1800)
            persistent._em_legacy_migrated_v1 = True
            try:
                renpy.save_persistent()
            except Exception:
                pass
            return True
        except Exception:
            return False

    em_sync_persistent_compat(prefer_em=True)

    def _em_get_submod_dir():
        gamedir = getattr(renpy.config, "gamedir", None)
        if not gamedir:
            return None
        for cand in (
            os.path.join(gamedir, "Submods", "EmeraldMind"),
            os.path.join(gamedir, "Submods", "emerald_mind_submod"),
        ):
            if os.path.isdir(cand):
                return cand
        return None

    def _em_load_submod_prefs():
        sdir = _em_get_submod_dir()
        if not sdir:
            return {}
        pfile = os.path.join(sdir, "submod_prefs.json")
        if not os.path.isfile(pfile):
            return {}
        try:
            with open(pfile, "rb") as handle:
                raw = handle.read(8192)
            if raw.startswith("\xef\xbb\xbf"):
                raw = raw[3:]
            data = json.loads(raw.decode("utf-8", "ignore") or "{}")
            return data if hasattr(data, "get") else {}
        except Exception:
            return {}

    def _em_hotkey_to_renpy(combo):
        raw = em_to_unicode(combo).strip().lower()
        if not raw:
            return None
        parts = [p.strip() for p in raw.split("+") if p.strip()]
        if not parts:
            return None
        mods = []
        key_part = parts[-1]
        for p in parts[:-1]:
            if p in (u"ctrl", u"control"):
                mods.append("ctrl")
            elif p == u"shift":
                mods.append("shift")
            elif p == u"alt":
                mods.append("alt")
        if not key_part or len(key_part) > 8:
            return None
        _special_keys = {
            u"esc": "K_ESCAPE", u"escape": "K_ESCAPE", u"space": "K_SPACE",
            u"enter": "K_RETURN", u"return": "K_RETURN", u"tab": "K_TAB",
            u"backspace": "K_BACKSPACE",
        }
        if key_part in _special_keys:
            sym = _special_keys[key_part]
        elif len(key_part) == 1 and key_part.isalnum():
            sym = "K_" + key_part
        elif key_part.startswith(u"f") and key_part[1:].isdigit():
            sym = "K_" + key_part.upper()
        else:
            sym = "K_" + key_part
        prefix = ("_".join(mods) + "_") if mods else ""
        return prefix + sym

    def em_backend_url():
        prefs = _em_load_submod_prefs()
        pref_port = prefs.get("backend_port") if hasattr(prefs, "get") else None
        pref_url = None
        if pref_port:
            try:
                pref_url = "http://127.0.0.1:{}".format(int(pref_port))
            except Exception:
                pref_url = None
        url = (
            os.environ.get("MONIKA_BACKEND_URL")
            or pref_url
            or getattr(persistent, "_em_backend_url", None)
            or getattr(persistent, "_mas_ai_backend_url", None)
            or "http://127.0.0.1:23333"
        )
        return str(url).strip().rstrip("/")

    def mas_ai_backend_base_url():
        return em_backend_url()

    def mas_ai_backend_url():
        return em_backend_url()

    def mas_ai_urlopen_no_redirect(request, timeout):
        class _NoRedirect(urllib2.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                raise ValueError("Backend redirects are disabled")
        return urllib2.build_opener(_NoRedirect()).open(request, timeout=timeout)

    def mas_ai_telemetry_endpoint_allowed(base_url):
        try:
            url = urlparse.urlsplit(base_url)
            if not url.hostname or url.username or url.password or url.query or url.fragment:
                return False
            if url.scheme == "https":
                return True
            if url.scheme != "http":
                return False
            if url.hostname in ("localhost", "127.0.0.1", "::1"):
                return True
            lan_flag = os.environ.get("MONIKA_TELEMETRY_ALLOW_LAN_HTTP")
            if lan_flag == "0":
                return False
            default_pairing = os.path.join(os.path.expanduser("~"), ".monika", "monika-pairing.txt")
            if lan_flag != "1" and not os.path.isfile(default_pairing):
                return False
            packed = socket.inet_aton(url.hostname)
            if socket.inet_ntoa(packed) != url.hostname:
                return False
            first, second = ord(packed[0]), ord(packed[1])
            return first == 10 or (first == 172 and 16 <= second <= 31) or (first == 192 and second == 168)
        except Exception:
            return False

    def _em_read_token_file(env_name, default_rel_path):
        sdir = _em_get_submod_dir()
        if sdir and env_name == "MONIKA_API_TOKEN":
            local_tok = os.path.join(sdir, "api_token.txt")
            if os.path.isfile(local_tok):
                try:
                    with open(local_tok, "rb") as handle:
                        raw = handle.read(4097)
                    if raw.startswith("\xef\xbb\xbf"):
                        raw = raw[3:]
                    if len(raw) <= 4096:
                        tok = raw.strip()
                        if tok and all(33 <= ord(ch) <= 126 for ch in tok):
                            return tok
                except Exception:
                    pass
        token = os.environ.get(env_name, "").strip()
        if not token:
            path = os.environ.get(env_name + "_FILE") or os.path.join(os.path.expanduser("~"), ".monika", default_rel_path)
            if os.path.isfile(path):
                try:
                    with open(path, "rb") as handle:
                        raw = handle.read(4097)
                    if len(raw) <= 4096:
                        token = raw.strip()
                except Exception:
                    return None
        if not token or len(token) > 4096 or any(ord(ch) < 33 or ord(ch) > 126 for ch in token):
            return None
        return token

    def mas_ai_telemetry_authorization():
        tok = _em_read_token_file("MONIKA_TELEMETRY_TOKEN", "monika-pairing.txt")
        return ("Bearer " + tok) if tok else None

    def mas_ai_api_authorization(base_url=None):
        target = base_url or em_backend_url()
        tok = _em_read_token_file("MONIKA_API_TOKEN", "api_token")
        if not tok:
            ptok = getattr(persistent, "_em_api_token", None) or getattr(persistent, "_mas_ai_api_token", None)
            if ptok:
                tok = str(ptok).strip()
        if not tok or len(tok) > 4096 or any(ord(ch) < 33 or ord(ch) > 126 for ch in tok):
            return None
        if not mas_ai_telemetry_endpoint_allowed(target):
            return None
        return "Bearer " + tok

    def em_api_headers(base_url=None, include_content_type=True):
        target = base_url or em_backend_url()
        headers = {"User-Agent": "EmeraldMind-MAS/2.0"}
        if include_content_type:
            headers["Content-Type"] = "application/json; charset=utf-8"
        auth = mas_ai_api_authorization(target)
        if auth:
            headers["Authorization"] = auth
        if mas_ai_telemetry_endpoint_allowed(target):
            tel_auth = mas_ai_telemetry_authorization()
            if tel_auth:
                headers["X-Telemetry-Authorization"] = tel_auth
        return headers

    def mas_ai_api_headers(base_url=None):
        return em_api_headers(base_url=base_url, include_content_type=True)

    def _em_same_origin(url_a, url_b):
        try:
            import urlparse as _up
            pa, pb = _up.urlparse(str(url_a or "")), _up.urlparse(str(url_b or ""))
            return (pa.scheme or "").lower() == (pb.scheme or "").lower() and (pa.netloc or "").lower() == (pb.netloc or "").lower()
        except Exception:
            return False

    def em_http_request(method, url_or_path, payload=None, timeout=10.0, headers=None, raw_bytes=False):
        """Shared no-redirect HTTP helper returning (status_code, decoded_body_or_bytes)."""
        base_url = em_backend_url()
        is_abs = str(url_or_path).startswith("http://") or str(url_or_path).startswith("https://")
        url = str(url_or_path) if is_abs else (base_url + str(url_or_path))
        if hasattr(headers, "get"):
            hdrs = dict(headers)
        elif (not is_abs) or _em_same_origin(url, base_url):
            hdrs = em_api_headers(base_url)
        else:
            hdrs = {"User-Agent": "EmeraldMind-MAS/2.0", "Content-Type": "application/json; charset=utf-8"}
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        if requests is not None:
            resp = None
            try:
                resp = requests.get(url, headers=hdrs, timeout=timeout, allow_redirects=False) if method == "GET" else requests.post(url, data=body, headers=hdrs, timeout=timeout, allow_redirects=False)
                code = int(getattr(resp, "status_code", 0) or 0)
                if raw_bytes:
                    return code, resp.content
                try:
                    return code, resp.json()
                except Exception:
                    return code, None
            except Exception as exc:
                return 0, (None if raw_bytes else {"error": em_to_unicode(exc)})
            finally:
                if resp is not None:
                    try: resp.close()
                    except Exception: pass
        if urllib2 is not None:
            h = None
            try:
                req = urllib2.Request(url, data=body, headers=hdrs)
                if method != "GET": req.get_method = lambda: method
                h = mas_ai_urlopen_no_redirect(req, timeout=timeout)
                code = int(getattr(h, "getcode", lambda: 200)() or 200)
                raw = h.read()
                return (code, raw) if raw_bytes else (code, json.loads(raw.decode("utf-8", "ignore") or "{}"))
            except Exception as exc:
                return 0, (None if raw_bytes else {"error": em_to_unicode(exc)})
            finally:
                if h is not None:
                    try: h.close()
                    except Exception: pass
        return 0, None

    def mas_ai_escape_text(text):
        return re.sub(ur"(?<!%)%(?!%)", u"%%", em_to_unicode(text)).replace(u"[", u"[[").replace(u"{", u"{{")

    def mas_ai_prepare_for_renpy(text):
        u_txt = em_to_unicode(text)
        if _em_lib is not None and hasattr(_em_lib, "em_prepare_for_renpy"):
            try:
                return _em_lib.em_prepare_for_renpy(u_txt)
            except Exception:
                pass
        return mas_ai_escape_text(u_txt)

    def em_prepare_for_renpy(text):
        return mas_ai_prepare_for_renpy(text)

    def mas_ai_submod_rel_dir():
        for cand in ("Submods/EmeraldMind", "Submods/emerald_mind_submod"):
            try:
                if renpy.loadable(cand + "/em_config.rpy") or renpy.loadable(cand + "/em_ui.rpy"):
                    return cand
            except Exception:
                pass
        gamedir = getattr(renpy.config, "gamedir", None)
        if gamedir:
            sub_root = os.path.join(gamedir, "Submods")
            if os.path.isdir(sub_root):
                for entry in sorted(os.listdir(sub_root)):
                    if os.path.isfile(os.path.join(sub_root, entry, "em_config.rpy")):
                        return "Submods/" + entry
        return "Submods/EmeraldMind"

    def mas_ai_current_profile():
        """Read current player name and MAS affection safely via store._mas_getAffection."""
        player_name = em_to_unicode(getattr(store, "player", None) or getattr(persistent, "playername", None)) or u"Player"
        affection = None
        try:
            fn = getattr(store, "_mas_getAffection", None)
            if callable(fn):
                affection = float(fn())
            else:
                aff_mod = getattr(store, "mas_affection", None)
                if aff_mod is not None and hasattr(aff_mod, "_get_aff"):
                    affection = float(aff_mod._get_aff())
        except Exception:
            affection = None
        return player_name, affection

    def mas_ai_is_skip_response(text):
        clean = em_to_unicode(text).strip().lower()
        return (not clean) or (clean in (u"nevermind", u"never mind", u"выход", u"отмена", u"cancel", u"стоп", u"stop", u"промолчать", u"завершить", u"хватит", u"нет", u"exit", u"quit", u"close", u"pass"))

    def mas_ai_copy_to_clipboard(text):
        u_txt = em_to_unicode(text)
        if not u_txt:
            return False
        try:
            import ctypes
            data = (u_txt + u"\x00").encode("utf-16-le")
            k32, u32 = ctypes.windll.kernel32, ctypes.windll.user32
            k32.GlobalAlloc.argtypes, k32.GlobalAlloc.restype = [ctypes.c_uint, ctypes.c_size_t], ctypes.c_void_p
            k32.GlobalLock.argtypes, k32.GlobalLock.restype = [ctypes.c_void_p], ctypes.c_void_p
            k32.GlobalUnlock.argtypes, k32.GlobalFree.argtypes = [ctypes.c_void_p], [ctypes.c_void_p]
            u32.OpenClipboard.argtypes = [ctypes.c_void_p]
            u32.SetClipboardData.argtypes, u32.SetClipboardData.restype = [ctypes.c_uint, ctypes.c_void_p], ctypes.c_void_p
            if not u32.OpenClipboard(0):
                return False
            try:
                u32.EmptyClipboard()
                h_mem = k32.GlobalAlloc(0x0002, len(data))
                locked = k32.GlobalLock(h_mem) if h_mem else None
                if not locked:
                    if h_mem:
                        k32.GlobalFree(h_mem)
                    return False
                try:
                    ctypes.memmove(locked, data, len(data))
                finally:
                    k32.GlobalUnlock(h_mem)
                if not u32.SetClipboardData(13, h_mem):
                    k32.GlobalFree(h_mem)
                    return False
                return True
            finally:
                u32.CloseClipboard()
        except Exception:
            return False

    def mas_ai_save_failed_draft(text):
        clean = em_to_unicode(text).strip()
        if not clean:
            return False
        em_set_persistent("failed_draft", clean)
        mas_ai_copy_to_clipboard(clean)
        return True

    def mas_ai_clear_failed_draft():
        if getattr(persistent, "_em_failed_draft", u"") or getattr(persistent, "_mas_ai_failed_draft", u""):
            em_set_persistent("failed_draft", u"")

init 999 python:
    def _em_ensure_default_language():
        if not getattr(persistent, "_em_first_lang_init", False):
            try:
                if getattr(renpy.game.preferences, "language", None) is None and "russian" in renpy.known_languages():
                    renpy.change_language("russian")
                persistent._em_first_lang_init = True
            except Exception:
                pass

    if _em_ensure_default_language not in config.start_callbacks:
        config.start_callbacks.append(_em_ensure_default_language)
    if _em_ensure_default_language not in config.after_load_callbacks:
        config.after_load_callbacks.append(_em_ensure_default_language)

    def _em_hotkey_open_chat():
        if renpy.get_screen("hkb_overlay") and not getattr(store, "_mas_ai_chat_active", False):
            try:
                if not mas_inEVL("monika_ai_spaceroom_chat"):
                    MASEventList.push("monika_ai_spaceroom_chat")
            except Exception:
                pass

    def _em_hotkey_quick_hide():
        try:
            if getattr(store, "_mas_ai_voice_playing", False):
                renpy.music.stop(channel="sound")
        except Exception:
            pass

    _em_hk_prefs = _em_load_submod_prefs()
    _em_hk_open = _em_hotkey_to_renpy(_em_hk_prefs.get("open_chat") if hasattr(_em_hk_prefs, "get") else None)
    _em_hk_hide = _em_hotkey_to_renpy(_em_hk_prefs.get("quick_hide") if hasattr(_em_hk_prefs, "get") else None)
    if "em_hotkeys_overlay" not in config.overlay_screens:
        config.overlay_screens.append("em_hotkeys_overlay")

screen em_hotkeys_overlay():
    if renpy.get_screen("hkb_overlay"):
        if _em_hk_open:
            key _em_hk_open action Function(_em_hotkey_open_chat)
        if _em_hk_hide:
            key _em_hk_hide action Function(_em_hotkey_quick_hide)
