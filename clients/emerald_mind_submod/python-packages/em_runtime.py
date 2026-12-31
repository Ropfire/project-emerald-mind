# -*- coding: utf-8 -*-
"""Pure Python 2.7.10 runtime isolation layer for EmeraldMind (Ren'Py 6.99 / 32-bit MAS).

Keeps all non-picklable runtime primitives (threads, locks, events, Popen handles,
bounded main-thread command queue, isolated ctypes.WinDLL instances, and mtime-cached
JSON preferences) strictly outside Ren'Py's StoreDict so cPickle autosaves and
rollback snapshots never encounter unpicklable objects.
"""

import collections
import copy
import json
import os
import sys
import threading

try:
    import ctypes
except ImportError:
    ctypes = None


DEFAULT_MAX_QUEUE_SIZE = 512


class MainThreadQueue(object):
    """Thread-safe bounded FIFO queue for background-worker -> main-thread dispatch.

    When full (default cap 512 items), evicts the oldest lowest-priority item so
    high-priority events survive and memory remains strictly bounded.
    """

    def __init__(self, max_size=DEFAULT_MAX_QUEUE_SIZE):
        self.max_size = max(1, int(max_size))
        self._lock = threading.Lock()
        self._items = collections.deque()
        self._dropped = 0

    def enqueue(self, kind, payload, priority=0):
        prio = int(priority)
        with self._lock:
            if len(self._items) >= self.max_size:
                min_prio = None
                drop_idx = -1
                for idx, entry in enumerate(self._items):
                    if min_prio is None or entry[0] < min_prio:
                        min_prio = entry[0]
                        drop_idx = idx
                if min_prio is not None and min_prio <= prio:
                    if drop_idx == 0:
                        self._items.popleft()
                    else:
                        del self._items[drop_idx]
                    self._dropped += 1
                else:
                    self._dropped += 1
                    return False
            self._items.append((prio, kind, payload))
            return True

    def drain(self, max_items=64):
        if max_items is not None:
            limit = int(max_items)
            if limit <= 0:
                return []
        else:
            limit = None

        out = []
        with self._lock:
            while self._items and (limit is None or len(out) < limit):
                _, kind, payload = self._items.popleft()
                out.append((kind, payload))
        return out

    def qsize(self):
        with self._lock:
            return len(self._items)

    def clear(self):
        with self._lock:
            self._items.clear()

    @property
    def dropped_count(self):
        with self._lock:
            return self._dropped


class RuntimeRegistry(object):
    """Thread-safe storage for non-picklable handles and named threading.Lock objects."""

    def __init__(self):
        self._lock = threading.Lock()
        self._handles = {}
        self._locks = {}

    def set_handle(self, name, obj):
        with self._lock:
            self._handles[name] = obj
            return obj

    def get_handle(self, name, default=None):
        with self._lock:
            return self._handles.get(name, default)

    def pop_handle(self, name, default=None):
        with self._lock:
            return self._handles.pop(name, default)

    def get_lock(self, name):
        with self._lock:
            lock = self._locks.get(name)
            if lock is None:
                lock = threading.Lock()
                self._locks[name] = lock
            return lock


def _to_fs_unicode(path):
    """Normalize filesystem paths to ``unicode`` across UTF-8 and Windows MBCS ``str``."""
    if path is None:
        return u""
    if isinstance(path, unicode):
        return path
    if isinstance(path, str):
        utf8_u = None
        try:
            utf8_u = path.decode("utf-8")
        except UnicodeDecodeError:
            utf8_u = None

        fs_enc = sys.getfilesystemencoding() or ("mbcs" if os.name == "nt" else "utf-8")
        fs_u = None
        if fs_enc and fs_enc.lower().replace("_", "-") != "utf-8":
            try:
                fs_u = path.decode(fs_enc)
            except Exception:
                fs_u = None

        if utf8_u is not None and fs_u is not None and utf8_u != fs_u:
            try:
                if os.path.exists(utf8_u):
                    return utf8_u
                if os.path.exists(fs_u):
                    return fs_u
            except Exception:
                pass
            return utf8_u

        if utf8_u is not None:
            return utf8_u
        if fs_u is not None:
            return fs_u
        return path.decode("utf-8", "replace")
    return unicode(path)


class PrefsCache(object):
    """mtime + size cached JSON loader that avoids redundant disk opens per UI frame."""

    def __init__(self):
        self._lock = threading.Lock()
        self._entries = {}

    def _normalize_key(self, path):
        u_path = _to_fs_unicode(path)
        if not u_path:
            return u""
        abs_path = os.path.abspath(u_path)
        return os.path.normcase(abs_path)

    def load(self, path):
        if not path:
            return {}
        u_path = _to_fs_unicode(path)
        if not u_path:
            return {}
        key = self._normalize_key(u_path)
        try:
            st = os.stat(u_path)
        except OSError:
            with self._lock:
                self._entries.pop(key, None)
            return {}

        sig = (st.st_mtime, st.st_size)
        with self._lock:
            cached = self._entries.get(key)
            if cached is not None and cached[0] == sig:
                return copy.deepcopy(cached[1])

        try:
            with open(u_path, "rb") as fh:
                raw_bytes = fh.read()
        except (OSError, IOError):
            with self._lock:
                self._entries.pop(key, None)
            return {}

        if raw_bytes.startswith("\xef\xbb\xbf"):
            raw_bytes = raw_bytes[3:]
        try:
            raw_text = raw_bytes.decode("utf-8", "replace")
            parsed = json.loads(raw_text)
        except (ValueError, TypeError):
            with self._lock:
                self._entries.pop(key, None)
            return {}

        if not hasattr(parsed, "get"):
            parsed = {}

        with self._lock:
            self._entries[key] = (sig, parsed)
            return copy.deepcopy(parsed)

    def invalidate(self, path=None):
        with self._lock:
            if path is None:
                self._entries.clear()
            else:
                self._entries.pop(self._normalize_key(path), None)


def _configure_fn(dll, fn_name, argtypes, restype):
    try:
        fn = getattr(dll, fn_name, None)
    except Exception:
        fn = None
    if fn is not None:
        fn.argtypes = argtypes
        fn.restype = restype


class WinApiBridge(object):
    """Lazily loaded, isolated ctypes.WinDLL handles with fixed argtypes/restype.

    Never reads or mutates the global ctypes windll loader. Returns ``None`` cleanly
    for all DLL handles on non-Windows platforms.
    """

    def __init__(self, is_windows=None):
        if is_windows is None:
            self.is_windows = (os.name == "nt") and (ctypes is not None)
        else:
            self.is_windows = bool(is_windows) and (ctypes is not None)
        self._lock = threading.Lock()
        self._dlls = {}

    def _load_dll(self, dll_name, configurator):
        if not self.is_windows or ctypes is None:
            return None
        with self._lock:
            cached = self._dlls.get(dll_name)
            if cached is not None:
                return cached
            try:
                dll = ctypes.WinDLL(dll_name)
            except Exception:
                return None
            if configurator is not None:
                configurator(dll)
            self._dlls[dll_name] = dll
            return dll

    @staticmethod
    def _configure_user32(dll):
        c_vp = ctypes.c_void_p
        c_u = ctypes.c_uint
        c_i = ctypes.c_int
        c_l = ctypes.c_long
        c_bool32 = ctypes.c_int
        c_s = ctypes.c_short
        c_wp = ctypes.c_wchar_p
        _configure_fn(dll, "GetForegroundWindow", [], c_vp)
        _configure_fn(dll, "GetActiveWindow", [], c_vp)
        _configure_fn(dll, "GetDesktopWindow", [], c_vp)
        _configure_fn(dll, "GetWindow", [c_vp, c_u], c_vp)
        _configure_fn(dll, "GetWindowThreadProcessId", [c_vp, c_vp], c_u)
        _configure_fn(dll, "GetWindowTextLengthW", [c_vp], c_i)
        _configure_fn(dll, "GetWindowTextW", [c_vp, c_wp, c_i], c_i)
        _configure_fn(dll, "EnumWindows", [c_vp, c_l], c_bool32)
        _configure_fn(dll, "IsWindow", [c_vp], c_bool32)
        _configure_fn(dll, "IsWindowVisible", [c_vp], c_bool32)
        _configure_fn(dll, "GetWindowRect", [c_vp, c_vp], c_bool32)
        _configure_fn(dll, "GetAncestor", [c_vp, c_u], c_vp)
        _configure_fn(dll, "FlashWindowEx", [c_vp], c_bool32)
        _configure_fn(dll, "OpenClipboard", [c_vp], c_bool32)
        _configure_fn(dll, "CloseClipboard", [], c_bool32)
        _configure_fn(dll, "EmptyClipboard", [], c_bool32)
        _configure_fn(dll, "IsClipboardFormatAvailable", [c_u], c_bool32)
        _configure_fn(dll, "GetClipboardData", [c_u], c_vp)
        _configure_fn(dll, "SetClipboardData", [c_u, c_vp], c_vp)
        _configure_fn(dll, "GetSystemMetrics", [c_i], c_i)
        _configure_fn(dll, "GetDC", [c_vp], c_vp)
        _configure_fn(dll, "ReleaseDC", [c_vp, c_vp], c_i)
        _configure_fn(dll, "ShowWindow", [c_vp, c_i], c_bool32)
        _configure_fn(dll, "GetMonitorInfoW", [c_vp, c_vp], c_bool32)
        _configure_fn(dll, "SystemParametersInfoW", [c_u, c_u, c_vp, c_u], c_bool32)
        _configure_fn(dll, "GetKeyState", [c_i], c_s)
        _configure_fn(dll, "GetAsyncKeyState", [c_i], c_s)

    @staticmethod
    def _configure_kernel32(dll):
        c_vp = ctypes.c_void_p
        c_u = ctypes.c_uint
        c_bool32 = ctypes.c_int
        c_sz = ctypes.c_size_t
        c_wp = ctypes.c_wchar_p
        _configure_fn(dll, "GetShortPathNameW", [c_wp, c_wp, c_u], c_u)
        _configure_fn(dll, "SetHandleInformation", [c_vp, c_u, c_u], c_bool32)
        _configure_fn(dll, "GlobalAlloc", [c_u, c_sz], c_vp)
        _configure_fn(dll, "GlobalLock", [c_vp], c_vp)
        _configure_fn(dll, "GlobalUnlock", [c_vp], c_bool32)
        _configure_fn(dll, "GlobalFree", [c_vp], c_vp)
        _configure_fn(dll, "OpenProcess", [c_u, c_bool32, c_u], c_vp)
        _configure_fn(dll, "CloseHandle", [c_vp], c_bool32)
        _configure_fn(dll, "WaitForSingleObject", [c_vp, c_u], c_u)
        _configure_fn(dll, "QueryFullProcessImageNameW", [c_vp, c_u, c_wp, c_vp], c_bool32)
        _configure_fn(dll, "GetCurrentProcessId", [], c_u)

    @staticmethod
    def _configure_gdi32(dll):
        c_vp = ctypes.c_void_p
        c_i = ctypes.c_int
        c_u = ctypes.c_uint
        c_bool32 = ctypes.c_int
        _configure_fn(dll, "CreateCompatibleDC", [c_vp], c_vp)
        _configure_fn(dll, "CreateCompatibleBitmap", [c_vp, c_i, c_i], c_vp)
        _configure_fn(dll, "SelectObject", [c_vp, c_vp], c_vp)
        _configure_fn(dll, "BitBlt", [c_vp, c_i, c_i, c_i, c_i, c_vp, c_i, c_i, c_u], c_bool32)
        _configure_fn(dll, "GetDIBits", [c_vp, c_vp, c_u, c_u, c_vp, c_vp, c_u], c_i)
        _configure_fn(dll, "DeleteObject", [c_vp], c_bool32)
        _configure_fn(dll, "DeleteDC", [c_vp], c_bool32)

    @staticmethod
    def _configure_winmm(dll):
        c_vp = ctypes.c_void_p
        c_u = ctypes.c_uint
        _configure_fn(dll, "waveInOpen", [c_vp, c_u, c_vp, c_vp, c_vp, c_u], c_u)
        _configure_fn(dll, "waveInPrepareHeader", [c_vp, c_vp, c_u], c_u)
        _configure_fn(dll, "waveInUnprepareHeader", [c_vp, c_vp, c_u], c_u)
        _configure_fn(dll, "waveInAddBuffer", [c_vp, c_vp, c_u], c_u)
        _configure_fn(dll, "waveInStart", [c_vp], c_u)
        _configure_fn(dll, "waveInStop", [c_vp], c_u)
        _configure_fn(dll, "waveInReset", [c_vp], c_u)
        _configure_fn(dll, "waveInClose", [c_vp], c_u)

    @staticmethod
    def _configure_comdlg32(dll):
        _configure_fn(dll, "GetOpenFileNameW", [ctypes.c_void_p], ctypes.c_int)

    @property
    def user32(self):
        return self._load_dll("user32", self._configure_user32)

    @property
    def kernel32(self):
        return self._load_dll("kernel32", self._configure_kernel32)

    @property
    def gdi32(self):
        return self._load_dll("gdi32", self._configure_gdi32)

    @property
    def winmm(self):
        return self._load_dll("winmm", self._configure_winmm)

    @property
    def comdlg32(self):
        return self._load_dll("comdlg32", self._configure_comdlg32)

    def _encode_fallback(self, u_path):
        if self.is_windows:
            try:
                return u_path.encode("mbcs")
            except Exception:
                pass
        return u_path.encode("utf-8", "replace")

    def get_short_path(self, path_u, buf_len=512):
        """Resolve Windows 8.3 short path with strict ``0 < res < buf_len`` guard."""
        u_path = _to_fs_unicode(path_u)
        if not u_path:
            return ""
        k32 = self.kernel32
        if k32 is None or ctypes is None:
            return self._encode_fallback(u_path)
        max_chars = max(1, int(buf_len))
        try:
            buf = ctypes.create_unicode_buffer(max_chars)
            res = k32.GetShortPathNameW(u_path, buf, max_chars)
            if 0 < res < max_chars:
                short_u = buf.value
                if short_u:
                    try:
                        return short_u.encode("ascii")
                    except UnicodeEncodeError:
                        return self._encode_fallback(short_u)
        except Exception:
            pass
        return self._encode_fallback(u_path)


# Module-level singletons (live strictly in sys.modules['em_runtime'], never in store).
_main_queue = MainThreadQueue(max_size=DEFAULT_MAX_QUEUE_SIZE)
_registry = RuntimeRegistry()
_prefs_cache = PrefsCache()
_winapi_bridge = None
_winapi_lock = threading.Lock()


def enqueue_main(kind, payload, priority=0):
    return _main_queue.enqueue(kind, payload, priority=priority)


def drain_main(max_items=64):
    return _main_queue.drain(max_items=max_items)


def clear_main():
    _main_queue.clear()


def main_queue_size():
    return _main_queue.qsize()


def set_handle(name, obj):
    return _registry.set_handle(name, obj)


def get_handle(name, default=None):
    return _registry.get_handle(name, default)


def pop_handle(name, default=None):
    return _registry.pop_handle(name, default)


def get_lock(name):
    return _registry.get_lock(name)


def get_winapi():
    global _winapi_bridge
    if _winapi_bridge is None:
        with _winapi_lock:
            if _winapi_bridge is None:
                _winapi_bridge = WinApiBridge()
    return _winapi_bridge


def load_json_cached(path):
    return _prefs_cache.load(path)


def invalidate_json_cache(path=None):
    _prefs_cache.invalidate(path)
