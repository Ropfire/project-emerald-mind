# -*- coding: utf-8 -*-
# Monika AI Agent - Native Win32 Drag-and-Drop (WM_DROPFILES) & GetOpenFileNameW File Drop (Python 2.7.10)

init 950 python:
    import atexit
    import base64
    import ctypes
    import json
    import os
    import threading
    import time

    _MAS_AI_DROP_MAX_RAM_BYTES = 15 * 1024 * 1024
    _MAS_AI_WM_DROPFILES = 0x0233
    _MAS_AI_WM_DESTROY = 0x0002
    _MAS_AI_WM_NCDESTROY = 0x0082
    _MAS_AI_GWL_WNDPROC = -4
    _MAS_AI_OFN_NOCHANGEDIR = 0x00000008
    _MAS_AI_OFN_PATHMUSTEXIST = 0x00000800
    _MAS_AI_OFN_FILEMUSTEXIST = 0x00001000
    _MAS_AI_OFN_EXPLORER = 0x00080000

    _MAS_AI_DROP_BLACKLIST_EXT = set([
        ".exe", ".dll", ".bat", ".cmd", ".ps1", ".vbs", ".vbe",
        ".js", ".jse", ".hta", ".msi", ".msp", ".scr", ".lnk",
        ".reg", ".sh", ".bash", ".com", ".pif", ".cpl", ".jar",
    ])

    _mas_ai_drop_queue = []
    _mas_ai_drop_lock = threading.Lock()
    _mas_ai_drop_hook_hwnd = None
    _mas_ai_drop_old_wndproc = None
    _mas_ai_drop_new_wndproc_ref = None
    _mas_ai_drop_hook_installed = False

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

    def _mas_ai_find_game_hwnd():
        if os.name != "nt":
            return None
        user32 = ctypes.windll.user32
        def _to_root(cand_hwnd):
            try:
                if hasattr(user32, "GetAncestor"):
                    user32.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
                    user32.GetAncestor.restype = ctypes.c_void_p
                    root = user32.GetAncestor(ctypes.c_void_p(cand_hwnd), 2)  # GA_ROOT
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
            target_pid = os.getpid()
            found = [None]
            EnumProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_long)

            def _cb(hwnd, lparam):
                if not user32.IsWindowVisible(hwnd):
                    return True
                # Пропускаем дочерние/служебные окна (берём корневое окно без owner)
                try:
                    if hasattr(user32, "GetWindow"):
                        if user32.GetWindow(hwnd, 4):  # GW_OWNER
                            return True
                except Exception:
                    pass
                rect = (ctypes.c_long * 4)()
                try:
                    user32.GetWindowRect(hwnd, ctypes.byref(rect))
                    if (rect[2] - rect[0]) < 200 or (rect[3] - rect[1]) < 150:
                        return True
                except Exception:
                    pass
                pid = ctypes.c_uint(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if int(pid.value) == int(target_pid):
                    found[0] = _to_root(int(hwnd) & 0xFFFFFFFF)
                    return False
                return True

            cb_ref = EnumProc(_cb)
            user32.EnumWindows(cb_ref, 0)
            if found[0]:
                return found[0]
            active = user32.GetActiveWindow()
            if active and user32.IsWindowVisible(ctypes.c_void_p(active)):
                return _to_root(int(active) & 0xFFFFFFFF)
        except Exception:
            pass
        return None

    def _mas_ai_allow_uipi_drop(hwnd):
        """Разрешает перетаскивание файлов из Explorer через Win10/11 UIPI."""
        try:
            user32 = ctypes.windll.user32
            if hasattr(user32, "ChangeWindowMessageFilterEx"):
                user32.ChangeWindowMessageFilterEx.argtypes = [
                    ctypes.c_void_p,
                    ctypes.c_uint,
                    ctypes.c_uint,
                    ctypes.c_void_p,
                ]
                user32.ChangeWindowMessageFilterEx.restype = ctypes.c_bool
                for msg_id in (0x0233, 0x0049, 0x004A):  # WM_DROPFILES, WM_COPYGLOBALDATA, WM_COPYDATA
                    user32.ChangeWindowMessageFilterEx(ctypes.c_void_p(hwnd), msg_id, 1, None)
            elif hasattr(user32, "ChangeWindowMessageFilter"):
                user32.ChangeWindowMessageFilter.argtypes = [ctypes.c_uint, ctypes.c_uint]
                user32.ChangeWindowMessageFilter.restype = ctypes.c_bool
                for msg_id in (0x0233, 0x0049, 0x004A):
                    user32.ChangeWindowMessageFilter(msg_id, 1)
        except Exception:
            pass

    def _mas_ai_set_exstyle_accept_files(hwnd):
        try:
            user32 = ctypes.windll.user32
            GWL_EXSTYLE = -20
            WS_EX_ACCEPTFILES = 0x00000010
            user32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
            user32.GetWindowLongW.restype = ctypes.c_long
            cur_ex = user32.GetWindowLongW(ctypes.c_void_p(hwnd), GWL_EXSTYLE)
            if not (cur_ex & WS_EX_ACCEPTFILES):
                user32.SetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_long]
                user32.SetWindowLongW.restype = ctypes.c_long
                user32.SetWindowLongW(ctypes.c_void_p(hwnd), GWL_EXSTYLE, ctypes.c_long(cur_ex | WS_EX_ACCEPTFILES))
        except Exception:
            pass

    def mas_ai_uninstall_file_drop_hook():
        global _mas_ai_drop_hook_hwnd, _mas_ai_drop_old_wndproc, _mas_ai_drop_new_wndproc_ref, _mas_ai_drop_hook_installed
        if os.name != "nt":
            return
        try:
            if _mas_ai_drop_hook_hwnd and _mas_ai_drop_old_wndproc:
                user32 = ctypes.windll.user32
                if user32.IsWindow(ctypes.c_void_p(_mas_ai_drop_hook_hwnd)):
                    user32.SetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_long]
                    user32.SetWindowLongW.restype = ctypes.c_long
                    user32.SetWindowLongW(
                        ctypes.c_void_p(_mas_ai_drop_hook_hwnd),
                        _MAS_AI_GWL_WNDPROC,
                        ctypes.c_long(_mas_ai_drop_old_wndproc),
                    )
        except Exception:
            pass
        _mas_ai_drop_hook_hwnd = None
        _mas_ai_drop_old_wndproc = None
        _mas_ai_drop_new_wndproc_ref = None
        _mas_ai_drop_hook_installed = False

    def mas_ai_install_file_drop_hook(force_recheck=False):
        global _mas_ai_drop_hook_hwnd, _mas_ai_drop_old_wndproc, _mas_ai_drop_new_wndproc_ref, _mas_ai_drop_hook_installed
        if os.name != "nt" or not getattr(renpy, "windows", False):
            return False
        try:
            hwnd = _mas_ai_find_game_hwnd()
            if not hwnd:
                return False
            user32 = ctypes.windll.user32
            shell32 = ctypes.windll.shell32

            if _mas_ai_drop_hook_installed and _mas_ai_drop_hook_hwnd == hwnd and _mas_ai_drop_new_wndproc_ref is not None:
                # Проверяем, не перезаписал ли SDL2/Ren'Py WndProc при создании/обновлении окна
                try:
                    user32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
                    user32.GetWindowLongW.restype = ctypes.c_long
                    cur_proc = int(user32.GetWindowLongW(ctypes.c_void_p(hwnd), _MAS_AI_GWL_WNDPROC)) & 0xFFFFFFFF
                    our_addr = int(ctypes.cast(_mas_ai_drop_new_wndproc_ref, ctypes.c_void_p).value or 0) & 0xFFFFFFFF
                    if cur_proc == our_addr:
                        return True
                    _mas_ai_drop_log(u"Win32 WNDPROC changed on HWND={0} ({1} != {2}), re-hooking".format(hwnd, cur_proc, our_addr))
                except Exception:
                    if not force_recheck:
                        return True

            if _mas_ai_drop_hook_installed:
                mas_ai_uninstall_file_drop_hook()

            shell32.DragAcceptFiles.argtypes = [ctypes.c_void_p, ctypes.c_bool]
            shell32.DragAcceptFiles.restype = None
            shell32.DragQueryFileW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_wchar_p, ctypes.c_uint]
            shell32.DragQueryFileW.restype = ctypes.c_uint
            shell32.DragFinish.argtypes = [ctypes.c_void_p]
            shell32.DragFinish.restype = None

            user32.CallWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_long]
            user32.CallWindowProcW.restype = ctypes.c_long
            user32.SetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
            user32.SetWindowLongW.restype = ctypes.c_long

            WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_long)

            def _wndproc_cb(h_wnd, msg, wparam, lparam):
                if msg == _MAS_AI_WM_DROPFILES:
                    h_drop = ctypes.c_void_p(wparam)
                    dropped_paths = []
                    try:
                        cnt = shell32.DragQueryFileW(h_drop, 0xFFFFFFFF, None, 0)
                        for idx in range(min(int(cnt), 5)):
                            req_len = shell32.DragQueryFileW(h_drop, idx, None, 0)
                            if req_len > 0:
                                buf = ctypes.create_unicode_buffer(req_len + 2)
                                got = shell32.DragQueryFileW(h_drop, idx, buf, req_len + 2)
                                if got > 0 and buf.value:
                                    dropped_paths.append(buf.value)
                    except Exception:
                        pass
                    finally:
                        try:
                            shell32.DragFinish(h_drop)
                        except Exception:
                            pass
                    if dropped_paths:
                        _mas_ai_drop_log(u"WM_DROPFILES received count={0}".format(len(dropped_paths)))
                        with _mas_ai_drop_lock:
                            for p in dropped_paths:
                                _mas_ai_drop_queue.append(p)
                    return 0

                if msg in (_MAS_AI_WM_DESTROY, _MAS_AI_WM_NCDESTROY):
                    old_ptr = _mas_ai_drop_old_wndproc
                    mas_ai_uninstall_file_drop_hook()
                    if old_ptr:
                        return user32.CallWindowProcW(ctypes.c_void_p(old_ptr & 0xFFFFFFFF), h_wnd, msg, wparam, lparam)
                    return 0

                old_ptr = _mas_ai_drop_old_wndproc
                if old_ptr:
                    return user32.CallWindowProcW(ctypes.c_void_p(old_ptr & 0xFFFFFFFF), h_wnd, msg, wparam, lparam)
                return 0

            cb_obj = WNDPROC(_wndproc_cb)
            cb_addr = int(ctypes.cast(cb_obj, ctypes.c_void_p).value or 0) & 0xFFFFFFFF
            user32.SetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
            user32.SetWindowLongW.restype = ctypes.c_long
            old_ptr = user32.SetWindowLongW(ctypes.c_void_p(hwnd), _MAS_AI_GWL_WNDPROC, ctypes.c_void_p(cb_addr))
            if not old_ptr:
                return False

            _mas_ai_allow_uipi_drop(hwnd)
            _mas_ai_set_exstyle_accept_files(hwnd)
            shell32.DragAcceptFiles(ctypes.c_void_p(hwnd), True)
            _mas_ai_drop_hook_hwnd = hwnd
            _mas_ai_drop_old_wndproc = int(old_ptr) & 0xFFFFFFFF
            _mas_ai_drop_new_wndproc_ref = cb_obj
            _mas_ai_drop_hook_installed = True
            _mas_ai_drop_log(u"Win32 WM_DROPFILES hook installed on HWND={0} (old={1})".format(hwnd, _mas_ai_drop_old_wndproc))
            return True
        except Exception as exc:
            _mas_ai_drop_log(u"Win32 drop hook skipped: {0}".format(exc), is_error=True)
            return False

    def mas_ai_open_file_dialog():
        """Open native Windows file picker via GetOpenFileNameW with OFN_NOCHANGEDIR."""
        if os.name != "nt":
            return None
        try:
            comdlg32 = ctypes.windll.comdlg32
            comdlg32.GetOpenFileNameW.argtypes = [ctypes.c_void_p]
            comdlg32.GetOpenFileNameW.restype = ctypes.c_bool

            buf = ctypes.create_unicode_buffer(4096)
            hwnd = _mas_ai_find_game_hwnd()
            flt = (
                em_t(u"drop.filter_supported", u"Все поддерживаемые") + u"\x00*.png;*.jpg;*.jpeg;*.webp;*.gif;*.txt;*.md;*.py;*.js;*.ts;*.rpy;*.json;*.yaml;*.yml;*.log;*.csv;*.pdf;*.docx;*.xlsx;*.ogg;*.mp3;*.wav\x00"
                + em_t(u"drop.filter_all", u"Все файлы (*.*)") + u"\x00*.*\x00\x00"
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

    def _mas_ai_post_json_intake(path_suffix, payload_dict):
        base_url = mas_ai_backend_base_url().rstrip("/")
        url = base_url + path_suffix
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "MAS-MonikaAI/1.0",
        }
        api_auth = mas_ai_api_authorization(base_url)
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

    def _mas_ai_upload_worker(file_path, auto_react=False):
        try:
            if not file_path or not os.path.isfile(file_path):
                store._mas_ai_drop_status = em_t(u"drop.err_not_found", u"Файл не найден")
                store._mas_ai_auto_react_drop = False
                return
            fname = os.path.basename(file_path)
            if not isinstance(fname, unicode):
                fname = fname.decode("utf-8", "replace")
            _, ext = os.path.splitext(fname.lower())
            if ext in _MAS_AI_DROP_BLACKLIST_EXT:
                store._mas_ai_drop_status = em_t(u"drop.err_ext", u"Запрещённый тип файла: {ext}").format(ext=ext)
                store._mas_ai_auto_react_drop = False
                return

            size_bytes = int(os.path.getsize(file_path))
            if size_bytes > _MAS_AI_DROP_MAX_RAM_BYTES:
                res = _mas_ai_post_json_intake(
                    "/api/intake/drop-reference",
                    {
                        "local_path": file_path,
                        "filename": fname,
                        "size_bytes": size_bytes,
                        "caption": em_t(u"drop.large_caption", u"Большой файл — передан путь"),
                        "channel": "mas",
                    },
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
                )

            if res is not None and hasattr(res, "get") and res.get("ok"):
                store._mas_ai_pending_drop = res
                if auto_react:
                    store._mas_ai_auto_react_drop = True
                size_mb = size_bytes / float(1024 * 1024)
                _mas_ai_drop_log(u"Upload OK: file={0} drop_id={1} size={2} auto_react={3}".format(fname, res.get("drop_id"), size_bytes, bool(auto_react)))
                if size_bytes > _MAS_AI_DROP_MAX_RAM_BYTES:
                    store._mas_ai_drop_status = em_t(u"drop.path_sent", u"Путь передан: {name} ({mb:.1f} МБ)").format(name=fname, mb=size_mb)
                else:
                    store._mas_ai_drop_status = em_t(u"drop.attached", u"Файл прикреплён: {name} ({mb:.1f} МБ)").format(name=fname, mb=size_mb)
            else:
                store._mas_ai_auto_react_drop = False
                err_txt = (res.get("error") if (res is not None and hasattr(res, "get")) else u"") or em_t(u"drop.err_default", u"ошибка загрузки")
                _mas_ai_drop_log(u"Upload rejected: file={0} res={1}".format(fname, repr(res)[:200]), is_error=True)
                store._mas_ai_drop_status = em_t(u"drop.err_upload", u"Не удалось загрузить файл: {err}").format(err=err_txt)
        except Exception as exc:
            store._mas_ai_auto_react_drop = False
            store._mas_ai_drop_status = em_t(u"drop.err_send", u"Ошибка отправки файла: {err}").format(err=exc)
            _mas_ai_drop_log(u"Upload failed: {0}".format(exc), is_error=True)
        finally:
            store._mas_ai_drop_uploading = False
            store._mas_ai_drop_dirty = True

    def mas_ai_enqueue_dropped_file(file_path, auto_react=False):
        if not file_path or not os.path.isfile(file_path):
            return False
        fname = os.path.basename(file_path)
        if not isinstance(fname, unicode):
            fname = fname.decode("utf-8", "replace")
        store._mas_ai_drop_uploading = True
        store._mas_ai_auto_react_drop = bool(auto_react)
        store._mas_ai_drop_status = em_t(u"drop.uploading", u"Загрузка файла: {name}...").format(name=fname)
        store._mas_ai_drop_dirty = True
        t = threading.Thread(target=_mas_ai_upload_worker, args=(file_path, bool(auto_react)))
        t.daemon = True
        t.start()
        return True

    def mas_ai_pick_and_upload_file():
        """Triggered by 'Файл' button inside input screen."""
        selected = mas_ai_open_file_dialog()
        if selected:
            _mas_ai_drop_log(u"File picker selected path len={0}".format(len(selected)))
            mas_ai_enqueue_dropped_file(selected, auto_react=False)
            try:
                renpy.restart_interaction()
            except Exception:
                pass

    def mas_ai_clear_pending_drop():
        store._mas_ai_pending_drop = None
        store._mas_ai_drop_status = u""
        store._mas_ai_auto_react_drop = False
        store._mas_ai_drop_dirty = True

    def mas_ai_wait_drop_ready(timeout_sec=12.0):
        """Wait briefly for in-flight file upload before sending chat turn."""
        deadline = time.time() + float(timeout_sec)
        while getattr(store, "_mas_ai_drop_uploading", False) and time.time() < deadline:
            time.sleep(0.05)
        return getattr(store, "_mas_ai_pending_drop", None)

    def mas_ai_poll_file_drop_queue(open_chat_if_idle=False):
        """Ensure hook on real SDL2 HWND and drain Win32 WM_DROPFILES paths inside Ren'Py loop."""
        mas_ai_install_file_drop_hook()
        picked = None
        with _mas_ai_drop_lock:
            if _mas_ai_drop_queue:
                picked = _mas_ai_drop_queue.pop(0)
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
            is_idle_room = bool(
                open_chat_if_idle
                and (not in_input)
                and (not (hasattr(store, "mas_ai_is_dialogue_active") and store.mas_ai_is_dialogue_active()))
            )
            mas_ai_enqueue_dropped_file(picked, auto_react=is_idle_room)
            try:
                fname = os.path.basename(picked)
                if not isinstance(fname, unicode):
                    fname = fname.decode("utf-8", "replace")
                renpy.notify(em_t(u"drop.notify_sent", u"Файл передан Монике: {name}").format(name=fname))
            except Exception:
                pass
            if not is_idle_room:
                try:
                    renpy.restart_interaction()
                except Exception:
                    pass
            return picked

        # Если файл сбросили в свободную комнату и загрузка завершилась — сразу открываем реакцию Моники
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
                if (not in_input) and (not (hasattr(store, "mas_ai_is_dialogue_active") and store.mas_ai_is_dialogue_active())):
                    store.mas_ai_prepare_spaceroom_chat()
                    renpy.jump("ch30_loop")
            except Exception:
                pass

        if getattr(store, "_mas_ai_drop_dirty", False):
            store._mas_ai_drop_dirty = False
            try:
                renpy.restart_interaction()
            except Exception:
                pass
        return None

    atexit.register(mas_ai_uninstall_file_drop_hook)
