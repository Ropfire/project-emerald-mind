# -*- coding: utf-8 -*-
# Monika AI Agent - Safe File Drop (SDL2 DROPFILE) & GetOpenFileNameW Picker (Python 2.7.10)

init 950 python:
    import base64
    import ctypes
    import json
    import os
    import threading
    import time

    try:
        import em_runtime as _em_drop_rt
    except ImportError:
        _em_drop_rt = None

    _MAS_AI_DROP_MAX_RAM_BYTES = 15 * 1024 * 1024
    _MAS_AI_OFN_NOCHANGEDIR = 0x00000008
    _MAS_AI_OFN_PATHMUSTEXIST = 0x00000800
    _MAS_AI_OFN_FILEMUSTEXIST = 0x00001000
    _MAS_AI_OFN_EXPLORER = 0x00080000

    _MAS_AI_DROP_BLACKLIST_EXT = set([
        ".exe", ".dll", ".bat", ".cmd", ".ps1", ".vbs", ".vbe",
        ".js", ".jse", ".hta", ".msi", ".msp", ".scr", ".lnk",
        ".reg", ".sh", ".bash", ".com", ".pif", ".cpl", ".jar",
    ])

    if not hasattr(store, "_mas_ai_pending_drop"):
        store._mas_ai_pending_drop = None
    if not hasattr(store, "_mas_ai_drop_status"):
        store._mas_ai_drop_status = u""
    if not hasattr(store, "_mas_ai_drop_uploading"):
        store._mas_ai_drop_uploading = False
    if not hasattr(store, "_mas_ai_auto_react_drop"):
        store._mas_ai_auto_react_drop = False
    if not hasattr(store, "_mas_ai_drop_dirty"):
        store._mas_ai_drop_dirty = False

    class _OPENFILENAMEW(ctypes.Structure):
        _fields_ = [
            ("lStructSize", ctypes.c_uint),
            ("hwndOwner", ctypes.c_void_p),
            ("hInstance", ctypes.c_void_p),
            ("lpstrFilter", ctypes.c_wchar_p),
            ("lpstrCustomFilter", ctypes.c_void_p),
            ("nMaxCustFilter", ctypes.c_uint),
            ("nFilterIndex", ctypes.c_uint),
            ("lpstrFile", ctypes.c_void_p),
            ("nMaxFile", ctypes.c_uint),
            ("lpstrFileTitle", ctypes.c_void_p),
            ("nMaxFileTitle", ctypes.c_uint),
            ("lpstrInitialDir", ctypes.c_wchar_p),
            ("lpstrTitle", ctypes.c_wchar_p),
            ("Flags", ctypes.c_uint),
            ("nFileOffset", ctypes.c_ushort),
            ("nFileExtension", ctypes.c_ushort),
            ("lpstrDefExt", ctypes.c_wchar_p),
            ("lCustData", ctypes.c_void_p),
            ("lpfnHook", ctypes.c_void_p),
            ("lpTemplateName", ctypes.c_wchar_p),
            ("pvReserved", ctypes.c_void_p),
            ("dwReserved", ctypes.c_uint),
            ("FlagsEx", ctypes.c_uint),
        ]

    def _mas_ai_drop_log(msg, is_error=False):
        try:
            logger = store.mas_submod_utils.submod_log
            if is_error:
                logger.error(u"[MAS FileDrop] {0}".format(msg))
            else:
                logger.info(u"[MAS FileDrop] {0}".format(msg))
        except Exception:
            pass

    def _mas_ai_drop_queue_list():
        if _em_drop_rt is None:
            return []
        q = _em_drop_rt.get_handle("file_drop_queue", None)
        if q is None:
            q = []
            _em_drop_rt.set_handle("file_drop_queue", q)
        return q

    def _mas_ai_drop_results_list():
        if _em_drop_rt is None:
            return []
        q = _em_drop_rt.get_handle("file_drop_results", None)
        if q is None:
            q = []
            _em_drop_rt.set_handle("file_drop_results", q)
        return q

    def mas_ai_push_dropped_path(file_path):
        """Thread-safe / SDL2 DROPFILE entry point to enqueue a dropped file path."""
        if not file_path:
            return False
        if not isinstance(file_path, unicode):
            try:
                file_path = file_path.decode("utf-8", "replace")
            except Exception:
                try:
                    file_path = unicode(file_path)
                except Exception:
                    return False
        if _em_drop_rt is not None:
            lock = _em_drop_rt.get_lock("file_drop")
            with lock:
                q = _mas_ai_drop_queue_list()
                if len(q) < 16:
                    q.append(file_path)
        return True

    def _mas_ai_find_game_hwnd():
        if os.name != "nt" or _em_drop_rt is None:
            return None
        winapi = _em_drop_rt.get_winapi()
        if winapi is None or winapi.user32 is None:
            return None
        user32 = winapi.user32

        def _to_root(cand_hwnd):
            try:
                root = user32.GetAncestor(ctypes.c_void_p(cand_hwnd), 2)
                if root:
                    return int(root) & 0xFFFFFFFF
            except Exception:
                pass
            return int(cand_hwnd) & 0xFFFFFFFF

        try:
            import pygame_sdl2
            wm = pygame_sdl2.display.get_wm_info()
            if wm is not None and hasattr(wm, "get") and wm.get("window"):
                cand = _to_root(int(wm["window"]) & 0xFFFFFFFF)
                if cand and user32.IsWindow(ctypes.c_void_p(cand)) and user32.IsWindowVisible(ctypes.c_void_p(cand)):
                    return cand
        except Exception:
            pass
        try:
            active = user32.GetActiveWindow()
            if active and user32.IsWindowVisible(ctypes.c_void_p(active)):
                return _to_root(int(active) & 0xFFFFFFFF)
        except Exception:
            pass
        return None

    def mas_ai_open_file_dialog():
        """Open native Windows file picker via isolated comdlg32.GetOpenFileNameW with OFN_NOCHANGEDIR."""
        if os.name != "nt" or _em_drop_rt is None:
            return None
        try:
            winapi = _em_drop_rt.get_winapi()
            if winapi is None or winapi.comdlg32 is None:
                return None
            comdlg32 = winapi.comdlg32

            buf = ctypes.create_unicode_buffer(4096)
            hwnd = _mas_ai_find_game_hwnd()
            flt = (
                em_t(u"drop.filter_supported", u"Все поддерживаемые")
                + u"\x00*.png;*.jpg;*.jpeg;*.webp;*.gif;*.txt;*.md;*.py;*.js;*.ts;*.rpy;*.json;*.yaml;*.yml;*.log;*.csv;*.pdf;*.docx;*.xlsx;*.ogg;*.mp3;*.wav\x00"
                + em_t(u"drop.filter_all", u"Все файлы (*.*)")
                + u"\x00*.*\x00\x00"
            )
            ofn = _OPENFILENAMEW()
            ofn.lStructSize = ctypes.sizeof(_OPENFILENAMEW)
            ofn.hwndOwner = ctypes.c_void_p(hwnd) if hwnd else None
            ofn.lpstrFilter = flt
            ofn.nFilterIndex = 1
            ofn.lpstrFile = ctypes.addressof(buf)
            ofn.nMaxFile = 4096
            ofn.lpstrTitle = em_t(u"drop.dialog_title", u"Выбрать файл для Моники")
            ofn.Flags = (
                _MAS_AI_OFN_NOCHANGEDIR
                | _MAS_AI_OFN_PATHMUSTEXIST
                | _MAS_AI_OFN_FILEMUSTEXIST
                | _MAS_AI_OFN_EXPLORER
            )
            if comdlg32.GetOpenFileNameW(ctypes.byref(ofn)):
                selected = buf.value
                if selected:
                    return selected
        except Exception as exc:
            _mas_ai_drop_log(u"GetOpenFileNameW failed: {0}".format(exc), is_error=True)
        return None

    def _mas_ai_post_json_intake(path_suffix, payload_dict, base_url, api_auth):
        url = base_url + path_suffix
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "MAS-MonikaAI/1.0",
        }
        if api_auth:
            headers["Authorization"] = str(api_auth)
        body_bytes = json.dumps(payload_dict, ensure_ascii=False).encode("utf-8")

        req_mod = globals().get("requests", None)
        if req_mod is None:
            try:
                import requests as req_mod
            except Exception:
                req_mod = None
        if req_mod is not None:
            r = req_mod.post(url, data=body_bytes, headers=headers, timeout=45.0, allow_redirects=False)
            try:
                if r.status_code == 200:
                    return r.json()
                return {"ok": False, "error": u"HTTP {0}".format(r.status_code)}
            finally:
                r.close()
        import urllib2
        req = urllib2.Request(url, data=body_bytes, headers=headers)
        h = mas_ai_urlopen_no_redirect(req, timeout=45.0)
        try:
            if h.getcode() == 200:
                return json.loads(h.read().decode("utf-8", "ignore"))
            return {"ok": False, "error": u"HTTP {0}".format(h.getcode())}
        finally:
            h.close()

    def _mas_ai_publish_drop_result(result_dict):
        if _em_drop_rt is not None:
            lock = _em_drop_rt.get_lock("file_drop")
            with lock:
                _mas_ai_drop_results_list().append(result_dict)

    def _mas_ai_upload_worker(file_path, auto_react, base_url, api_auth, labels):
        """Background uploader: pure Python only, never mutates store.* or persistent.* directly."""
        try:
            if not file_path or not os.path.isfile(file_path):
                _mas_ai_publish_drop_result({
                    "ok": False,
                    "status": labels["err_not_found"],
                    "auto_react": False,
                    "pending_drop": None,
                })
                return
            fname = os.path.basename(file_path)
            if not isinstance(fname, unicode):
                fname = fname.decode("utf-8", "replace")
            _, ext = os.path.splitext(fname.lower())
            if ext in _MAS_AI_DROP_BLACKLIST_EXT:
                _mas_ai_publish_drop_result({
                    "ok": False,
                    "status": labels["err_ext"].format(ext=ext),
                    "auto_react": False,
                    "pending_drop": None,
                })
                return

            size_bytes = int(os.path.getsize(file_path))
            if size_bytes > _MAS_AI_DROP_MAX_RAM_BYTES:
                res = _mas_ai_post_json_intake(
                    "/api/intake/drop-reference",
                    {
                        "local_path": file_path,
                        "filename": fname,
                        "size_bytes": size_bytes,
                        "caption": labels["large_caption"],
                        "channel": "mas",
                    },
                    base_url,
                    api_auth,
                )
            else:
                with open(file_path, "rb") as fh:
                    raw_bytes = fh.read()
                b64 = base64.b64encode(raw_bytes)
                if not isinstance(b64, unicode):
                    b64 = b64.decode("ascii")
                res = _mas_ai_post_json_intake(
                    "/api/intake/drop",
                    {
                        "filename": fname,
                        "content_base64": b64,
                        "caption": u"",
                        "channel": "mas",
                    },
                    base_url,
                    api_auth,
                )

            if res is not None and hasattr(res, "get") and res.get("ok"):
                size_mb = size_bytes / float(1024 * 1024)
                _mas_ai_drop_log(u"Upload OK: file={0} drop_id={1} size={2} auto_react={3}".format(fname, res.get("drop_id"), size_bytes, bool(auto_react)))
                if size_bytes > _MAS_AI_DROP_MAX_RAM_BYTES:
                    status_txt = labels["path_sent"].format(name=fname, mb=size_mb)
                else:
                    status_txt = labels["attached"].format(name=fname, mb=size_mb)
                _mas_ai_publish_drop_result({
                    "ok": True,
                    "status": status_txt,
                    "auto_react": bool(auto_react),
                    "pending_drop": dict(res),
                })
            else:
                err_txt = (res.get("error") if (res is not None and hasattr(res, "get")) else u"") or labels["err_default"]
                _mas_ai_drop_log(u"Upload rejected: file={0} res={1}".format(fname, repr(res)[:200]), is_error=True)
                _mas_ai_publish_drop_result({
                    "ok": False,
                    "status": labels["err_upload"].format(err=err_txt),
                    "auto_react": False,
                    "pending_drop": None,
                })
        except Exception as exc:
            _mas_ai_drop_log(u"Upload failed: {0}".format(exc), is_error=True)
            _mas_ai_publish_drop_result({
                "ok": False,
                "status": labels["err_send"].format(err=exc),
                "auto_react": False,
                "pending_drop": None,
            })

    def _mas_ai_drain_drop_results_main():
        """Apply completed upload results on the Ren'Py main thread."""
        if _em_drop_rt is None:
            return False
        drained = []
        lock = _em_drop_rt.get_lock("file_drop")
        with lock:
            res_q = _mas_ai_drop_results_list()
            if res_q:
                drained = list(res_q)
                del res_q[:]
        if not drained:
            return False
        for item in drained:
            if item.get("ok"):
                store._mas_ai_pending_drop = item.get("pending_drop")
                store._mas_ai_auto_react_drop = bool(item.get("auto_react", False))
            else:
                store._mas_ai_auto_react_drop = False
            store._mas_ai_drop_status = item.get("status") or u""
            store._mas_ai_drop_uploading = False
            store._mas_ai_drop_dirty = True
        return True

    def mas_ai_enqueue_dropped_file(file_path, auto_react=False):
        if not file_path or not os.path.isfile(file_path):
            return False
        fname = os.path.basename(file_path)
        if not isinstance(fname, unicode):
            fname = fname.decode("utf-8", "replace")
        base_url = mas_ai_backend_base_url().rstrip("/")
        api_auth = mas_ai_api_authorization(base_url)
        labels = {
            "err_not_found": em_t(u"drop.err_not_found", u"Файл не найден"),
            "err_ext": em_t(u"drop.err_ext", u"Запрещённый тип файла: {ext}"),
            "large_caption": em_t(u"drop.large_caption", u"Большой файл — передан путь"),
            "path_sent": em_t(u"drop.path_sent", u"Путь передан: {name} ({mb:.1f} МБ)"),
            "attached": em_t(u"drop.attached", u"Файл прикреплён: {name} ({mb:.1f} МБ)"),
            "err_default": em_t(u"drop.err_default", u"ошибка загрузки"),
            "err_upload": em_t(u"drop.err_upload", u"Не удалось загрузить файл: {err}"),
            "err_send": em_t(u"drop.err_send", u"Ошибка отправки файла: {err}"),
        }
        store._mas_ai_drop_uploading = True
        store._mas_ai_auto_react_drop = bool(auto_react)
        store._mas_ai_drop_status = em_t(u"drop.uploading", u"Загрузка файла: {name}...").format(name=fname)
        store._mas_ai_drop_dirty = True
        t = threading.Thread(target=_mas_ai_upload_worker, args=(file_path, bool(auto_react), base_url, api_auth, labels))
        t.daemon = True
        t.start()
        return True

    def mas_ai_pick_and_upload_file():
        """Triggered by 'Файл' button inside input screen. Strictly returns None."""
        selected = mas_ai_open_file_dialog()
        if selected:
            _mas_ai_drop_log(u"File picker selected path len={0}".format(len(selected)))
            mas_ai_enqueue_dropped_file(selected, auto_react=False)
            try:
                renpy.restart_interaction()
            except Exception:
                pass
        return None

    def mas_ai_clear_pending_drop():
        store._mas_ai_pending_drop = None
        store._mas_ai_drop_status = u""
        store._mas_ai_auto_react_drop = False
        store._mas_ai_drop_dirty = True
        return None

    def mas_ai_wait_drop_ready(timeout_sec=12.0):
        """Wait briefly on main thread for in-flight file upload before sending chat turn."""
        deadline = time.time() + float(timeout_sec)
        while getattr(store, "_mas_ai_drop_uploading", False) and time.time() < deadline:
            _mas_ai_drain_drop_results_main()
            if not getattr(store, "_mas_ai_drop_uploading", False):
                break
            time.sleep(0.05)
        _mas_ai_drain_drop_results_main()
        return getattr(store, "_mas_ai_pending_drop", None)

    def mas_ai_poll_file_drop_queue(open_chat_if_idle=False):
        """Drain SDL2 DROPFILE paths and upload results on main thread. ALWAYS returns None."""
        _mas_ai_drain_drop_results_main()
        picked = None
        if _em_drop_rt is not None:
            lock = _em_drop_rt.get_lock("file_drop")
            with lock:
                q = _mas_ai_drop_queue_list()
                if q:
                    picked = q.pop(0)

        if picked:
            in_input = False
            try:
                in_input = bool(
                    renpy.get_screen("mas_ai_voice_input")
                    or renpy.get_screen("em_input_screen")
                    or renpy.get_screen("mas_input_screen")
                )
            except Exception:
                in_input = False
            in_idle_mode = bool(getattr(getattr(store, "mas_globals", None), "in_idle_mode", False))
            is_idle_room = bool(
                open_chat_if_idle
                and (not in_input)
                and (not in_idle_mode)
                and (not (hasattr(store, "mas_ai_is_dialogue_active") and store.mas_ai_is_dialogue_active()))
            )
            mas_ai_enqueue_dropped_file(picked, auto_react=is_idle_room)
            try:
                fname = os.path.basename(picked)
                if not isinstance(fname, unicode):
                    fname = fname.decode("utf-8", "replace")
                safe_fname = mas_ai_prepare_for_renpy(fname) if hasattr(store, "mas_ai_prepare_for_renpy") else fname
                renpy.notify(em_t(u"drop.notify_sent", u"Файл передан Монике: {name}").format(name=safe_fname))
            except Exception:
                pass
            if not is_idle_room:
                try:
                    renpy.restart_interaction()
                except Exception:
                    pass
            return None

        # Queue chat via MASEventList.push only (never jump to ch30_loop from timer)
        if (
            open_chat_if_idle
            and getattr(store, "_mas_ai_auto_react_drop", False)
            and (not getattr(store, "_mas_ai_drop_uploading", False))
            and getattr(store, "_mas_ai_pending_drop", None)
            and hasattr(store, "mas_ai_prepare_spaceroom_chat")
        ):
            try:
                in_input = bool(
                    renpy.get_screen("mas_ai_voice_input")
                    or renpy.get_screen("em_input_screen")
                    or renpy.get_screen("mas_input_screen")
                )
                in_idle_mode = bool(getattr(getattr(store, "mas_globals", None), "in_idle_mode", False))
                if (
                    (not in_input)
                    and (not in_idle_mode)
                    and (not (hasattr(store, "mas_ai_is_dialogue_active") and store.mas_ai_is_dialogue_active()))
                ):
                    store._mas_ai_auto_react_drop = False
                    store.mas_ai_prepare_spaceroom_chat()
            except Exception:
                pass

        if getattr(store, "_mas_ai_drop_dirty", False):
            store._mas_ai_drop_dirty = False
            try:
                renpy.restart_interaction()
            except Exception:
                pass
        return None
