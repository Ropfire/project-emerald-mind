# -*- coding: utf-8 -*-
# Monika AI Agent - Windows Renderer (ANGLE/DirectX), Lockfile & Spacious Input/Clipboard/Undo Fix
# Compatible with Ren'Py 6.99.12.4 (Python 2.7.10), UTF-8 without BOM

python early:
    # 0. Bypass stale/zombie *-DDLC-.lock in system %TEMP% (e.g. inherited by orphaned WMIC.exe)
    #    before game/0utils.rpy runs singleton.SingleInstance() at init -1500.
    def _mas_ai_prepare_clean_lockdir():
        import os
        import sys
        import tempfile
        if not sys.platform.startswith("win"):
            return
        try:
            sys_tmp = tempfile.gettempdir()
            base_dir = getattr(config, "basedir", None) or os.getcwd()
            blocked = False
            for fname in os.listdir(sys_tmp):
                if fname.endswith("-DDLC-.lock"):
                    fpath = os.path.join(sys_tmp, fname)
                    try:
                        os.unlink(fpath)
                    except OSError:
                        blocked = True
                        break
            if blocked:
                alt_tmp = os.path.join(base_dir, "_tmp")
                if not os.path.isdir(alt_tmp):
                    os.makedirs(alt_tmp)
                tempfile.tempdir = alt_tmp
        except Exception:
            pass

    _mas_ai_prepare_clean_lockdir()


init -1499 python:
    # Mark MAS singleton lockfile handle non-inheritable so child processes spawned by
    # submods (cmd.exe / wmic.exe) can NEVER inherit and hold the lockfile open.
    def _mas_ai_uninherit_singleton_lock():
        import sys
        if not sys.platform.startswith("win"):
            return
        try:
            import ctypes
            import msvcrt
            inst = globals().get("me")
            fd = getattr(inst, "fd", None)
            if fd is not None:
                handle = msvcrt.get_osfhandle(fd)
                ctypes.windll.kernel32.SetHandleInformation(handle, 1, 0)
        except Exception:
            pass

    _mas_ai_uninherit_singleton_lock()


init -999 python:
    # 1. Switch default Windows renderer from legacy OpenGL ("gl") to DirectX ("angle")
    #    once to eliminate DWM flickering, tearing, and restore/resize artifacts on
    #    Windows 10/11 + NVIDIA high-refresh monitors. Respects any later manual Shift+G choice.
    #    NOTE: Never use `import renpy.*` inside default store — it shadows store.renpy (renpy.exports)!
    def _mas_ai_apply_angle_renderer():
        if not getattr(renpy, "windows", False):
            return
        try:
            if not getattr(persistent, "_mas_ai_angle_renderer_v1", False):
                __import__("renpy.angle.gldraw")
                cur_renderer = getattr(renpy.game.preferences, "renderer", "auto")
                if cur_renderer in ("auto", "gl", None):
                    renpy.game.preferences.renderer = "angle"
                persistent._mas_ai_angle_renderer_v1 = True
        except Exception:
            pass

    _mas_ai_apply_angle_renderer()

    try:
        config.key_repeat = (0.3, 0.035)
    except Exception:
        pass


init -10 python:
    import time as _mas_ai_fix_time
    import pygame_sdl2 as _mas_ai_pg

    _mas_ai_user32 = None
    _mas_ai_kernel32 = None
    if getattr(renpy, "windows", False):
        try:
            import ctypes as _mas_ai_ctypes
            _mas_ai_user32 = _mas_ai_ctypes.windll.user32
            _mas_ai_kernel32 = _mas_ai_ctypes.windll.kernel32
        except Exception:
            _mas_ai_user32 = None
            _mas_ai_kernel32 = None

    _MAS_AI_VK_CONTROL = 0x11
    _MAS_AI_VK_MENU = 0x12
    _MAS_AI_VK_LWIN = 0x5B
    _MAS_AI_VK_RWIN = 0x5C

    _MAS_AI_INPUT_SCREENS = (
        "mas_ai_voice_input",
        "em_input_screen",
    )

    # Persistent-across-widget-rebuilds editor state inside store
    if not hasattr(store, "_mas_ai_undo_stack"):
        store._mas_ai_undo_stack = []
    if not hasattr(store, "_mas_ai_undo_last_ts"):
        store._mas_ai_undo_last_ts = 0.0
    if not hasattr(store, "_mas_ai_undo_last_kind"):
        store._mas_ai_undo_last_kind = ""
    if not hasattr(store, "_mas_ai_select_all"):
        store._mas_ai_select_all = False
    if not hasattr(store, "_mas_ai_live_input_text"):
        store._mas_ai_live_input_text = u""
    if not hasattr(store, "_mas_ai_input_autoscroll_pending"):
        store._mas_ai_input_autoscroll_pending = False
    if not hasattr(store, "_mas_ai_session_draft"):
        store._mas_ai_session_draft = u""

    def _mas_ai_is_spacious_input_open():
        for sname in _MAS_AI_INPUT_SCREENS:
            try:
                if renpy.get_screen(sname):
                    return True
            except Exception:
                pass
        return False

    def _mas_ai_sanitize_clipboard_text(raw_text):
        if not raw_text:
            return u""
        if not isinstance(raw_text, unicode):
            try:
                raw_text = raw_text.decode("utf-8", "ignore")
            except Exception:
                try:
                    raw_text = unicode(raw_text)
                except Exception:
                    return u""
        raw_text = raw_text.replace(u"\x00", u"")
        raw_text = raw_text.replace(u"\r\n", u"\n").replace(u"\r", u"\n")
        return raw_text

    def _mas_ai_get_clipboard_unicode():
        """Reads Unicode text from Windows clipboard via CF_UNICODETEXT (Python 2.7 safe)."""
        if _mas_ai_user32 is None or _mas_ai_kernel32 is None:
            try:
                import pygame_sdl2.scrap as _scrap
                if _scrap.get_init():
                    raw = _scrap.get("text/plain;charset=utf-8") or _scrap.get("text/plain")
                    if raw:
                        return _mas_ai_sanitize_clipboard_text(raw)
            except Exception:
                pass
            return u""
        try:
            import ctypes
            CF_UNICODETEXT = 13
            _mas_ai_user32.OpenClipboard.argtypes = [ctypes.c_void_p]
            _mas_ai_user32.OpenClipboard.restype = ctypes.c_bool
            _mas_ai_user32.IsClipboardFormatAvailable.argtypes = [ctypes.c_uint]
            _mas_ai_user32.IsClipboardFormatAvailable.restype = ctypes.c_bool
            _mas_ai_user32.GetClipboardData.argtypes = [ctypes.c_uint]
            _mas_ai_user32.GetClipboardData.restype = ctypes.c_void_p
            _mas_ai_user32.CloseClipboard.argtypes = []
            _mas_ai_kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
            _mas_ai_kernel32.GlobalLock.restype = ctypes.c_void_p
            _mas_ai_kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]

            if not _mas_ai_user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
                return u""
            if not _mas_ai_user32.OpenClipboard(0):
                return u""
            try:
                handle = _mas_ai_user32.GetClipboardData(CF_UNICODETEXT)
                if not handle:
                    return u""
                ptr = _mas_ai_kernel32.GlobalLock(handle)
                if not ptr:
                    return u""
                try:
                    txt = ctypes.wstring_at(ptr)
                finally:
                    _mas_ai_kernel32.GlobalUnlock(handle)
                return _mas_ai_sanitize_clipboard_text(txt)
            finally:
                _mas_ai_user32.CloseClipboard()
        except Exception:
            return u""

    def _mas_ai_undo_push(stack, content, caret_pos, kind="typing", now=None, last_ts=0.0, last_kind="", max_items=64):
        """
        Records an Undo snapshot in `stack` (max `max_items`).
        Continuous typing within 0.6s is coalesced unless the edit kind changes or a boundary occurs.
        """
        if now is None:
            now = _mas_ai_fix_time.time()
        if not isinstance(content, unicode):
            content = _mas_ai_sanitize_clipboard_text(content)
        caret_pos = max(0, min(int(caret_pos or 0), len(content)))
        coalesce = (
            kind == "typing"
            and last_kind == "typing"
            and (now - float(last_ts or 0.0)) <= 0.6
            and len(stack) > 0
        )
        if not coalesce:
            if not stack or stack[-1][0] != content:
                stack.append((content, caret_pos))
                if len(stack) > max_items:
                    del stack[:-max_items]
        return now, kind

    def _mas_ai_undo_pop(stack):
        if not stack:
            return None
        return stack.pop()

    def _mas_ai_push_widget_undo(widget, kind="typing"):
        try:
            new_ts, new_kind = _mas_ai_undo_push(
                store._mas_ai_undo_stack,
                getattr(widget, "content", u"") or u"",
                getattr(widget, "caret_pos", 0),
                kind=kind,
                now=_mas_ai_fix_time.time(),
                last_ts=getattr(store, "_mas_ai_undo_last_ts", 0.0),
                last_kind=getattr(store, "_mas_ai_undo_last_kind", ""),
                max_items=64,
            )
            store._mas_ai_undo_last_ts = new_ts
            store._mas_ai_undo_last_kind = new_kind
        except Exception:
            pass

    def _mas_ai_filter_text_for_input(raw_text, allow=None, exclude=None):
        if not raw_text:
            return u""
        out = []
        for ch in raw_text:
            if allow and ch not in allow:
                continue
            if exclude and ch in exclude:
                continue
            out.append(ch)
        return u"".join(out)

    def _mas_ai_apply_paste(content, caret_pos, clip_text, max_len=2000, select_all=False, allow=None, exclude=None):
        """Inserts sanitized clipboard text into `content` respecting `max_len` and `select_all`."""
        content = _mas_ai_sanitize_clipboard_text(content)
        clean_clip = _mas_ai_filter_text_for_input(_mas_ai_sanitize_clipboard_text(clip_text), allow=allow, exclude=exclude)
        if select_all:
            base = u""
            pos = 0
        else:
            base = content
            pos = max(0, min(int(caret_pos or 0), len(base)))

        if max_len is not None and max_len > 0:
            remaining = max(0, int(max_len) - len(base))
            clean_clip = clean_clip[:remaining]

        new_content = base[:pos] + clean_clip + base[pos:]
        new_pos = pos + len(clean_clip)
        return new_content, new_pos

    def _mas_ai_move_caret_vertical(content, caret_pos, direction):
        """Moves caret up (-1) or down (+1) across logical '\\n' lines preserving column."""
        if not isinstance(content, unicode):
            content = _mas_ai_sanitize_clipboard_text(content)
        pos = max(0, min(int(caret_pos or 0), len(content)))
        lines = content.split(u"\n")
        if len(lines) <= 1:
            return 0 if direction < 0 else len(content)

        starts = []
        cursor = 0
        cur_line = 0
        for idx, line in enumerate(lines):
            starts.append(cursor)
            end = cursor + len(line)
            if cursor <= pos <= end:
                cur_line = idx
            cursor = end + 1

        col = pos - starts[cur_line]
        target_line = cur_line + (-1 if direction < 0 else 1)
        if target_line < 0:
            return 0
        if target_line >= len(lines):
            return len(content)
        target_col = min(col, len(lines[target_line]))
        return starts[target_line] + target_col

    _MAS_AI_WRAP_THRESHOLD = 36
    _MAS_AI_WRAP_CHUNK = 4

    def _mas_ai_has_long_run(text, threshold=_MAS_AI_WRAP_THRESHOLD):
        """Returns True if any whitespace-free run in text exceeds threshold."""
        if not text or len(text) <= threshold:
            return False
        run = 0
        for ch in text:
            if ch.isspace():
                run = 0
            else:
                run += 1
                if run > threshold:
                    return True
        return False

    def _mas_ai_wrap_display_chunks(left_text, right_text, threshold=_MAS_AI_WRAP_THRESHOLD, chunk=_MAS_AI_WRAP_CHUNK, sep=u"{space=0}"):
        """
        Escapes `{` to `{{` and inserts invisible zero-width `{space=0}` break tags
        inside whitespace-free tokens (> threshold chars) for Ren'Py display only.
        Never mutates Input.content or normal word wrapping.
        """
        full = left_text + right_text
        if not _mas_ai_has_long_run(full, threshold):
            return left_text.replace(u"{", u"{{"), right_text.replace(u"{", u"{{")

        split_idx = len(left_text)
        out_left = []
        out_right = []
        n = len(full)
        pos = 0
        while pos < n:
            if full[pos].isspace():
                end = pos + 1
                while end < n and full[end].isspace():
                    end += 1
                seg = full[pos:end]
                if end <= split_idx:
                    out_left.append(seg.replace(u"{", u"{{"))
                elif pos >= split_idx:
                    out_right.append(seg.replace(u"{", u"{{"))
                else:
                    cut = split_idx - pos
                    out_left.append(seg[:cut].replace(u"{", u"{{"))
                    out_right.append(seg[cut:].replace(u"{", u"{{"))
                pos = end
                continue

            end = pos + 1
            while end < n and not full[end].isspace():
                end += 1
            tok_len = end - pos
            if tok_len <= threshold:
                seg = full[pos:end]
                if end <= split_idx:
                    out_left.append(seg.replace(u"{", u"{{"))
                elif pos >= split_idx:
                    out_right.append(seg.replace(u"{", u"{{"))
                else:
                    cut = split_idx - pos
                    out_left.append(seg[:cut].replace(u"{", u"{{"))
                    out_right.append(seg[cut:].replace(u"{", u"{{"))
            else:
                i = 0
                while i < tok_len:
                    nxt = min(tok_len, i + chunk)
                    piece = full[pos + i:pos + nxt]
                    abs_start = pos + i
                    abs_end = pos + nxt
                    if abs_end <= split_idx:
                        out_left.append(piece.replace(u"{", u"{{"))
                        if nxt < tok_len and abs_end < split_idx:
                            out_left.append(sep)
                    elif abs_start >= split_idx:
                        out_right.append(piece.replace(u"{", u"{{"))
                        if nxt < tok_len:
                            out_right.append(sep)
                    else:
                        cut = split_idx - abs_start
                        out_left.append(piece[:cut].replace(u"{", u"{{"))
                        out_right.append(piece[cut:].replace(u"{", u"{{"))
                        if nxt < tok_len:
                            out_right.append(sep)
                    i = nxt
            pos = end
        return u"".join(out_left), u"".join(out_right)

    def _mas_ai_win_key_down(vk_code):
        if _mas_ai_user32 is None:
            return None
        try:
            return bool(_mas_ai_user32.GetAsyncKeyState(vk_code) & 0x8000)
        except Exception:
            return None

    def _mas_ai_sanitize_mods(raw_mod):
        """
        Detects SDL2 stuck KMOD_ALT / KMOD_META / KMOD_CTRL bits (commonly left behind
        on Windows when Alt+Shift, Win+Space, or Alt+Tab is intercepted by the OS).
        Returns (clean_mod, had_stuck_mod).
        """
        clean_mod = int(raw_mod or 0)
        had_stuck = False

        if _mas_ai_user32 is None:
            return clean_mod, False

        if clean_mod & _mas_ai_pg.KMOD_ALT:
            if _mas_ai_win_key_down(_MAS_AI_VK_MENU) is False:
                clean_mod &= ~_mas_ai_pg.KMOD_ALT
                had_stuck = True

        if clean_mod & _mas_ai_pg.KMOD_META:
            lwin = _mas_ai_win_key_down(_MAS_AI_VK_LWIN)
            rwin = _mas_ai_win_key_down(_MAS_AI_VK_RWIN)
            if lwin is False and rwin is False:
                clean_mod &= ~_mas_ai_pg.KMOD_META
                had_stuck = True

        if clean_mod & _mas_ai_pg.KMOD_CTRL:
            if _mas_ai_win_key_down(_MAS_AI_VK_CONTROL) is False:
                clean_mod &= ~_mas_ai_pg.KMOD_CTRL
                had_stuck = True

        if had_stuck:
            try:
                _mas_ai_pg.key.set_mods(clean_mod)
            except Exception:
                pass

        return clean_mod, had_stuck

    _mas_ai_last_mod_check = [0.0]

    def _mas_ai_periodic_mod_guard():
        """
        Zero-cost periodic guard: only queries WinAPI when SDL2 reports Alt/Meta held,
        preventing stuck modifiers after Alt+Shift / Win+Space / Alt+Tab across the whole UI.
        """
        if _mas_ai_user32 is None:
            return
        try:
            mods = _mas_ai_pg.key.get_mods()
            if not (mods & (_mas_ai_pg.KMOD_ALT | _mas_ai_pg.KMOD_META)):
                return
            now = _mas_ai_fix_time.time()
            if now - _mas_ai_last_mod_check[0] < 0.25:
                return
            _mas_ai_last_mod_check[0] = now
            _mas_ai_sanitize_mods(mods)
        except Exception:
            pass

    if _mas_ai_periodic_mod_guard not in config.periodic_callbacks:
        config.periodic_callbacks.append(_mas_ai_periodic_mod_guard)

    # 3. Render-phase autoscroll for our reply Viewport bound via store._mas_ai_input_yadj
    _mas_ai_vp_cls = renpy.display.viewport.Viewport
    if not getattr(_mas_ai_vp_cls, "_mas_ai_vp_autoscroll_installed", False):
        _mas_ai_orig_vp_update_offsets = _mas_ai_vp_cls.update_offsets

        def _mas_ai_patched_vp_update_offsets(self, cw, ch, st):
            target_yadj = getattr(store, "_mas_ai_input_yadj", None)
            is_our_vp = (
                (target_yadj is not None and getattr(self, "yadjustment", None) is target_yadj)
                or getattr(self, "id", None) == "mas_ai_input_viewport"
            )
            if is_our_vp and getattr(store, "_mas_ai_input_autoscroll_pending", False):
                orig_yoffset = self.yoffset
                self.yoffset = 1.0
                try:
                    return _mas_ai_orig_vp_update_offsets(self, cw, ch, st)
                finally:
                    self.yoffset = orig_yoffset
                    store._mas_ai_input_autoscroll_pending = False
            return _mas_ai_orig_vp_update_offsets(self, cw, ch, st)

        _mas_ai_vp_cls.update_offsets = _mas_ai_patched_vp_update_offsets
        _mas_ai_vp_cls._mas_ai_vp_autoscroll_installed = True

    # 4. Sync Input.update_text -> store._mas_ai_live_input_text and enforce {space=0} soft display breaks
    _mas_ai_input_cls = renpy.display.behavior.Input
    if not getattr(_mas_ai_input_cls, "_mas_ai_update_text_fix_installed", False):
        _mas_ai_orig_update_text = _mas_ai_input_cls.update_text

        def _mas_ai_is_reply_widget(widget):
            if _mas_ai_is_spacious_input_open():
                return True
            try:
                st_obj = getattr(widget, "style", None)
                if st_obj is not None and getattr(st_obj, "name", None) == "mas_ai_reply_input":
                    return True
            except Exception:
                pass
            return False

        def _mas_ai_patched_update_text(self, new_content, editable, check_size=False):
            is_spacious = _mas_ai_is_reply_widget(self)
            if is_spacious:
                cur_sig = (new_content, getattr(self, "caret_pos", 0), bool(editable))
                if getattr(self, "_mas_ai_last_update_sig", None) == cur_sig and getattr(self, "displayables", None) is not None and not getattr(self, "dirty", True):
                    return None
                needs_wrap = _mas_ai_has_long_run(new_content)
                skip_orig_set = needs_wrap and not (check_size and getattr(self, "pixel_width", None))
                if skip_orig_set:
                    self.__dict__["set_text"] = lambda *args, **kwargs: None
                    try:
                        rv = _mas_ai_orig_update_text(self, new_content, editable, check_size=check_size)
                    finally:
                        self.__dict__.pop("set_text", None)
                else:
                    rv = _mas_ai_orig_update_text(self, new_content, editable, check_size=check_size)
                try:
                    raw = getattr(self, "content", new_content)
                    if raw is None:
                        raw = u""
                    if not isinstance(raw, unicode):
                        raw = _mas_ai_sanitize_clipboard_text(raw)
                    if _mas_ai_has_long_run(raw):
                        caret = getattr(getattr(self, "style", None), "caret", None)
                        if caret is None:
                            caret = getattr(self, "caret", None)
                        edit_txt = getattr(self, "edit_text", u"") or u""
                        if editable:
                            cpos = int(getattr(self, "caret_pos", len(raw)))
                            if cpos < 0:
                                cpos = 0
                            elif cpos > len(raw):
                                cpos = len(raw)
                            d_left, d_right = _mas_ai_wrap_display_chunks(raw[:cpos], raw[cpos:])
                            renpy.text.text.Text.set_text(
                                self,
                                [getattr(self, "prefix", u""), d_left, edit_txt, caret, d_right, getattr(self, "suffix", u"")],
                            )
                        else:
                            d_all, _ = _mas_ai_wrap_display_chunks(raw, u"")
                            renpy.text.text.Text.set_text(
                                self,
                                [getattr(self, "prefix", u""), d_all, getattr(self, "suffix", u"")],
                            )
                except Exception:
                    pass
                try:
                    cur = getattr(self, "content", new_content)
                    if cur is None:
                        cur = u""
                    if not isinstance(cur, unicode):
                        cur = _mas_ai_sanitize_clipboard_text(cur)
                    self._mas_ai_last_update_sig = (cur, getattr(self, "caret_pos", 0), bool(editable))
                    if editable:
                        store._mas_ai_live_input_text = cur
                        if getattr(self, "length", None):
                            store._mas_ai_input_max_len = int(self.length)
                except Exception:
                    pass
                return rv
            return _mas_ai_orig_update_text(self, new_content, editable, check_size=check_size)

        _mas_ai_input_cls.update_text = _mas_ai_patched_update_text
        _mas_ai_input_cls._mas_ai_update_text_fix_installed = True

    # 5. Patch renpy.display.behavior.Input.event idempotently for Backspace, Ctrl+Z/A/V,
    #    Shift+Enter, Up/Down multiline navigation, Esc draft protection and layout reliability.
    if not getattr(_mas_ai_input_cls, "_mas_ai_input_fix_installed", False):
        _mas_ai_orig_input_event = _mas_ai_input_cls.event

        _MAS_AI_NAV_KEYS = (
            _mas_ai_pg.K_BACKSPACE,
            _mas_ai_pg.K_DELETE,
            _mas_ai_pg.K_LEFT,
            _mas_ai_pg.K_RIGHT,
            _mas_ai_pg.K_UP,
            _mas_ai_pg.K_DOWN,
            _mas_ai_pg.K_HOME,
            _mas_ai_pg.K_END,
            _mas_ai_pg.K_RETURN,
            _mas_ai_pg.K_KP_ENTER,
            _mas_ai_pg.K_ESCAPE,
            _mas_ai_pg.K_a,
            _mas_ai_pg.K_v,
            _mas_ai_pg.K_z,
        )

        def _mas_ai_patched_input_event(self, ev, x, y, st):
            if not self.editable:
                return _mas_ai_orig_input_event(self, ev, x, y, st)

            # Handle TEXTINPUT / printable typing when Ctrl+A select-all is active or record undo
            if ev.type == _mas_ai_pg.TEXTINPUT:
                if getattr(store, "_mas_ai_select_all", False):
                    _mas_ai_push_widget_undo(self, kind="typing")
                    store._mas_ai_select_all = False
                    self.content = u""
                    self.caret_pos = 0
                elif self.length and len(self.content) >= int(self.length):
                    # Full limit reached: ignore redundant undo/render churn
                    raise renpy.display.core.IgnoreEvent()
                else:
                    _mas_ai_push_widget_undo(self, kind="typing")
                if self.caret_pos >= len(self.content) - 1:
                    store._mas_ai_input_autoscroll_pending = True
                return _mas_ai_orig_input_event(self, ev, x, y, st)

            if ev.type == _mas_ai_pg.KEYDOWN:
                key = getattr(ev, "key", None)
                scancode = getattr(ev, "scancode", None)
                clean_mod, had_stuck = _mas_ai_sanitize_mods(getattr(ev, "mod", 0))
                ctrl_down = bool(clean_mod & _mas_ai_pg.KMOD_CTRL)
                alt_down = bool(clean_mod & _mas_ai_pg.KMOD_ALT)
                meta_down = bool(clean_mod & _mas_ai_pg.KMOD_META)
                shift_down = bool(clean_mod & _mas_ai_pg.KMOD_SHIFT)
                l = len(self.content)

                # Ctrl+A (key K_a or physical scancode 4)
                if ctrl_down and not alt_down and not meta_down and (key == _mas_ai_pg.K_a or scancode == 4):
                    store._mas_ai_select_all = True
                    self.caret_pos = l
                    self.update_text(self.content, self.editable)
                    renpy.display.render.redraw(self, 0)
                    raise renpy.display.core.IgnoreEvent()

                # Ctrl+Z (key K_z or physical scancode 29)
                if ctrl_down and not alt_down and not meta_down and (key == _mas_ai_pg.K_z or scancode == 29):
                    snap = _mas_ai_undo_pop(store._mas_ai_undo_stack)
                    if snap is not None:
                        prev_content, prev_pos = snap
                        store._mas_ai_select_all = False
                        self.caret_pos = max(0, min(int(prev_pos), len(prev_content)))
                        self.update_text(prev_content, self.editable)
                    renpy.display.render.redraw(self, 0)
                    raise renpy.display.core.IgnoreEvent()

                # Ctrl+V (key K_v or physical scancode 25)
                if ctrl_down and not alt_down and not meta_down and (key == _mas_ai_pg.K_v or scancode == 25):
                    clip = _mas_ai_get_clipboard_unicode()
                    if clip:
                        _mas_ai_push_widget_undo(self, kind="paste")
                        new_content, new_pos = _mas_ai_apply_paste(
                            self.content,
                            self.caret_pos,
                            clip,
                            max_len=self.length,
                            select_all=bool(getattr(store, "_mas_ai_select_all", False)),
                            allow=self.allow,
                            exclude=self.exclude,
                        )
                        store._mas_ai_select_all = False
                        self.caret_pos = new_pos
                        if new_pos >= len(new_content) - 1:
                            store._mas_ai_input_autoscroll_pending = True
                        self.update_text(new_content, self.editable)
                    renpy.display.render.redraw(self, 0)
                    raise renpy.display.core.IgnoreEvent()

                if key in _MAS_AI_NAV_KEYS:
                    self.old_caret_pos = self.caret_pos

                    # Esc inside our spacious input screens -> save draft and exit safely
                    if key == _mas_ai_pg.K_ESCAPE and _mas_ai_is_spacious_input_open():
                        store._mas_ai_select_all = False
                        cur_txt = self.content or u""
                        if cur_txt.strip():
                            store._mas_ai_session_draft = cur_txt
                        return "__MAS_AI_ESC_CANCEL__"

                    # Shift+Enter -> insert newline
                    if key in (_mas_ai_pg.K_RETURN, _mas_ai_pg.K_KP_ENTER) and shift_down and not ctrl_down and not alt_down and not meta_down:
                        if _mas_ai_is_spacious_input_open():
                            _mas_ai_push_widget_undo(self, kind="newline")
                            base = u"" if getattr(store, "_mas_ai_select_all", False) else self.content
                            pos = 0 if getattr(store, "_mas_ai_select_all", False) else self.caret_pos
                            if self.length is None or len(base) < int(self.length):
                                new_content = base[0:pos] + u"\n" + base[pos:]
                                self.caret_pos = pos + 1
                                store._mas_ai_select_all = False
                                if self.caret_pos >= len(new_content) - 1:
                                    store._mas_ai_input_autoscroll_pending = True
                                self.update_text(new_content, self.editable)
                            renpy.display.render.redraw(self, 0)
                            raise renpy.display.core.IgnoreEvent()

                    # Enter (without Shift) -> submit (empty/whitespace returns "")
                    if key in (_mas_ai_pg.K_RETURN, _mas_ai_pg.K_KP_ENTER) and not shift_down and not ctrl_down and not alt_down and not meta_down:
                        store._mas_ai_select_all = False
                        content = self.content
                        if self.edit_text:
                            content = content[0:self.caret_pos] + self.edit_text + self.content[self.caret_pos:]
                        if _mas_ai_is_spacious_input_open():
                            store._mas_ai_session_draft = u""
                            if not content.strip():
                                if self.value:
                                    self.value.set_text(u"")
                                    return self.value.enter()
                                return u""
                        if self.value:
                            return self.value.enter()
                        if not self.changed:
                            return content

                    # Backspace (single, hold, Ctrl+Backspace, or clear all when Ctrl+A active)
                    if key == _mas_ai_pg.K_BACKSPACE and not alt_down and not meta_down:
                        if getattr(store, "_mas_ai_select_all", False):
                            _mas_ai_push_widget_undo(self, kind="clear")
                            store._mas_ai_select_all = False
                            self.caret_pos = 0
                            self.update_text(u"", self.editable)
                        elif self.content and self.caret_pos > 0:
                            _mas_ai_push_widget_undo(self, kind="ctrl_backspace" if ctrl_down else "backspace")
                            if ctrl_down:
                                pos = self.caret_pos
                                while pos > 0 and self.content[pos - 1].isspace():
                                    pos -= 1
                                while pos > 0 and not self.content[pos - 1].isspace():
                                    pos -= 1
                                new_content = self.content[0:pos] + self.content[self.caret_pos:l]
                                self.caret_pos = pos
                            else:
                                new_content = self.content[0:self.caret_pos - 1] + self.content[self.caret_pos:l]
                                self.caret_pos -= 1
                            self.update_text(new_content, self.editable)
                        renpy.display.render.redraw(self, 0)
                        raise renpy.display.core.IgnoreEvent()

                    # Delete when Ctrl+A active or stuck mod
                    if key == _mas_ai_pg.K_DELETE and not alt_down and not meta_down:
                        if getattr(store, "_mas_ai_select_all", False):
                            _mas_ai_push_widget_undo(self, kind="clear")
                            store._mas_ai_select_all = False
                            self.caret_pos = 0
                            self.update_text(u"", self.editable)
                            renpy.display.render.redraw(self, 0)
                            raise renpy.display.core.IgnoreEvent()
                        if had_stuck and not ctrl_down:
                            if self.caret_pos < l:
                                _mas_ai_push_widget_undo(self, kind="delete")
                                new_content = self.content[0:self.caret_pos] + self.content[self.caret_pos + 1:l]
                                self.update_text(new_content, self.editable)
                            renpy.display.render.redraw(self, 0)
                            raise renpy.display.core.IgnoreEvent()

                    # Up/Down multiline navigation
                    if key in (_mas_ai_pg.K_UP, _mas_ai_pg.K_DOWN) and not ctrl_down and not alt_down and not meta_down:
                        if u"\n" in self.content or _mas_ai_is_spacious_input_open():
                            store._mas_ai_select_all = False
                            direction = -1 if key == _mas_ai_pg.K_UP else 1
                            self.caret_pos = _mas_ai_move_caret_vertical(self.content, self.caret_pos, direction)
                            self.update_text(self.content, self.editable)
                            renpy.display.render.redraw(self, 0)
                            raise renpy.display.core.IgnoreEvent()

                    if not ctrl_down and not alt_down and not meta_down and key in (_mas_ai_pg.K_LEFT, _mas_ai_pg.K_RIGHT, _mas_ai_pg.K_HOME, _mas_ai_pg.K_END):
                        store._mas_ai_select_all = False
                        if had_stuck:
                            if key == _mas_ai_pg.K_LEFT and self.caret_pos > 0:
                                self.caret_pos -= 1
                                self.update_text(self.content, self.editable)
                            elif key == _mas_ai_pg.K_RIGHT and self.caret_pos < l:
                                self.caret_pos += 1
                                self.update_text(self.content, self.editable)
                            elif key == _mas_ai_pg.K_HOME:
                                self.caret_pos = 0
                                self.update_text(self.content, self.editable)
                            elif key == _mas_ai_pg.K_END:
                                self.caret_pos = l
                                self.update_text(self.content, self.editable)
                            renpy.display.render.redraw(self, 0)
                            raise renpy.display.core.IgnoreEvent()

                # Regular printable KEYDOWN fallback (when SDL doesn't emit TEXTINPUT first)
                if getattr(ev, "unicode", None) and ord(ev.unicode[0]) >= 32 and not ctrl_down and not alt_down and not meta_down:
                    _mas_ai_push_widget_undo(self, kind="typing")
                    if getattr(store, "_mas_ai_select_all", False):
                        store._mas_ai_select_all = False
                        self.content = u""
                        self.caret_pos = 0
                    if self.caret_pos >= len(self.content) - 1:
                        store._mas_ai_input_autoscroll_pending = True

            return _mas_ai_orig_input_event(self, ev, x, y, st)

        _mas_ai_input_cls.event = _mas_ai_patched_input_event
        _mas_ai_input_cls._mas_ai_input_fix_installed = True
