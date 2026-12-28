# -*- coding: utf-8 -*-
"""Pure Python 2.7.10 client library for EmeraldMind (Ren'Py 6.99 / 32-bit MAS).

Provides duck-typed RevertableDict/RevertableList normalization, whitelist-only
Ren'Py text escaping, chunk-safe SSE parsing and streaming, synchronous HTTP
fallback, and a bounded on-disk LRU media cache.
"""

import httplib
import json
import os
import re
import socket
import time
import urllib2
import urlparse


_WHITELIST_W_RE = re.compile(r"^\{w=(\d+(?:\.\d+)?)\}$")
_INVALID_WIN_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def normalize_renpy_value(obj, _visiting=None):
    """Recursively convert Ren'Py RevertableDict/List/Set objects to plain JSON types.

    Uses duck-typing (hasattr(x, "get")) rather than isinstance(x, dict) because
    inside Ren'Py init blocks ``dict`` is shadowed by RevertableDict.
    """
    if obj is None or isinstance(obj, (bool, int, long, float)):
        return obj
    if isinstance(obj, basestring):
        return obj

    if _visiting is None:
        _visiting = set()

    obj_id = id(obj)
    if obj_id in _visiting:
        return None

    if hasattr(obj, "get"):
        _visiting.add(obj_id)
        try:
            out = {}
            if hasattr(obj, "items"):
                pairs = obj.items()
            elif hasattr(obj, "keys"):
                pairs = [(k, obj.get(k)) for k in obj.keys()]
            else:
                pairs = []
            for k, v in pairs:
                if isinstance(k, basestring):
                    norm_key = k
                elif k is None or isinstance(k, (bool, int, long, float)):
                    norm_key = unicode(k)
                else:
                    norm_key = unicode(k)
                out[norm_key] = normalize_renpy_value(v, _visiting)
            return out
        finally:
            _visiting.discard(obj_id)

    if hasattr(obj, "__iter__"):
        _visiting.add(obj_id)
        try:
            return [normalize_renpy_value(item, _visiting) for item in obj]
        finally:
            _visiting.discard(obj_id)

    if hasattr(obj, "isoformat"):
        return obj.isoformat()
    if hasattr(obj, "total_seconds"):
        return obj.total_seconds()

    return unicode(obj)


def _to_unicode(text):
    if text is None:
        return u""
    if isinstance(text, unicode):
        return text
    if isinstance(text, str):
        return text.decode("utf-8", "replace")
    return unicode(text)


def em_prepare_for_renpy(text):
    """Escape '[', '{', '%' for Ren'Py 6.99 while keeping balanced whitelisted tags.

    Allowed tags:
    - Balanced ``{i}...{/i}`` and ``{b}...{/b}`` pairs
    - ``{w=<val>}`` where ``0.2 <= float(val) <= 0.8``

    All other braces (including ``{image=...}``, ``{font=...}``, ``{cps=...}``,
    out-of-range ``{w=...}``, and unbalanced/orphan ``{i}``/``{/b}``) are
    escaped as ``{{``.
    """
    src = _to_unicode(text)
    if not src:
        return u""

    src = src.replace(u"[", u"[[").replace(u"%", u"%%")

    # Tokenize into literal segments and candidate brace tags.
    tokens = []
    pos = 0
    n = len(src)
    while pos < n:
        idx = src.find(u"{", pos)
        if idx == -1:
            tokens.append(("lit", src[pos:], False))
            break
        if idx > pos:
            tokens.append(("lit", src[pos:idx], False))

        end = src.find(u"}", idx + 1)
        next_open = src.find(u"{", idx + 1)
        if end == -1 or (next_open != -1 and next_open < end):
            # Lone or nested '{' without closing '}' before next '{'
            tokens.append(("esc_brace", u"{{", False))
            pos = idx + 1
            continue

        candidate = src[idx : end + 1]
        if candidate in (u"{i}", u"{b}"):
            tokens.append(("open", candidate, candidate[1]))
            pos = end + 1
        elif candidate in (u"{/i}", u"{/b}"):
            tokens.append(("close", candidate, candidate[2]))
            pos = end + 1
        else:
            m = _WHITELIST_W_RE.match(candidate)
            if m is not None:
                try:
                    w_val = float(m.group(1))
                except (ValueError, TypeError):
                    w_val = -1.0
                if 0.2 <= w_val <= 0.8:
                    tokens.append(("lit", candidate, True))
                else:
                    tokens.append(("lit", u"{" + candidate, False))
            else:
                tokens.append(("lit", u"{" + candidate, False))
            pos = end + 1

    # Match balanced open/close tags using a stack.
    keep_flags = [False] * len(tokens)
    stack = []
    for i, tok in enumerate(tokens):
        kind, val, meta = tok
        if kind == "lit":
            keep_flags[i] = True
        elif kind == "esc_brace":
            keep_flags[i] = True
        elif kind == "open":
            stack.append((i, meta))
        elif kind == "close":
            # Look for matching open tag on stack; unwind any unclosed inner tags.
            match_pos = -1
            for s_idx in range(len(stack) - 1, -1, -1):
                if stack[s_idx][1] == meta:
                    match_pos = s_idx
                    break
            if match_pos != -1:
                open_tok_idx, _ = stack[match_pos]
                del stack[match_pos:]
                keep_flags[open_tok_idx] = True
                keep_flags[i] = True
            else:
                keep_flags[i] = False

    out_parts = []
    for i, tok in enumerate(tokens):
        kind, val, _ = tok
        if kind in ("open", "close"):
            if keep_flags[i]:
                out_parts.append(val)
            else:
                out_parts.append(u"{" + val)
        else:
            out_parts.append(val)

    return u"".join(out_parts)


def parse_sse_lines(line_iter):
    """Yield ``(event_name, parsed_dict)`` pairs from an iterable of SSE lines.

    Skips keepalive comments (starting with ``:``), empty blocks, and malformed
    JSON payloads without raising.
    """
    current_event = None
    data_lines = []

    for raw_line in line_iter:
        if raw_line is None:
            continue
        if isinstance(raw_line, str):
            line = raw_line.decode("utf-8", "replace")
        elif isinstance(raw_line, unicode):
            line = raw_line
        else:
            line = unicode(raw_line)

        line = line.rstrip(u"\r\n")

        if line == u"":
            if data_lines:
                payload_text = u"\n".join(data_lines)
                ev_name = current_event if current_event else u"message"
                current_event = None
                data_lines = []
                try:
                    parsed = json.loads(payload_text)
                except Exception:
                    continue
                if hasattr(parsed, "get"):
                    yield (ev_name, parsed)
            else:
                current_event = None
            continue

        if line.startswith(u":"):
            continue

        if u":" in line:
            field, value = line.split(u":", 1)
            if value.startswith(u" "):
                value = value[1:]
        else:
            field = line
            value = u""

        if field == u"event":
            current_event = value.strip()
        elif field == u"data":
            data_lines.append(value)


def _normalize_headers_for_http(headers, defaults):
    merged = {}
    for k, v in defaults.items():
        merged[str(k)] = str(v)

    if headers is not None:
        norm = normalize_renpy_value(headers)
        if hasattr(norm, "items"):
            for k, v in norm.items():
                if k is None or v is None:
                    continue
                k_str = k.encode("utf-8") if isinstance(k, unicode) else str(k)
                v_str = v.encode("utf-8") if isinstance(v, unicode) else str(v)
                merged[k_str] = v_str
    return merged


def _build_endpoint_path(parsed_url, suffix):
    base_path = parsed_url.path or ""
    if base_path.endswith("/"):
        base_path = base_path[:-1]
    return base_path + suffix


def _iter_http_response_lines(resp, cancel_check=None, deadline=None):
    buf = bytearray()
    while True:
        if cancel_check is not None and cancel_check():
            return
        if deadline is not None and time.time() >= deadline:
            raise socket.timeout("timed out")
        try:
            ch = resp.read(1)
        except socket.timeout:
            if cancel_check is not None and cancel_check():
                return
            if deadline is not None and time.time() >= deadline:
                raise
            continue
        if not ch:
            if buf:
                yield bytes(buf)
            return
        buf.extend(ch)
        if ch == "\n":
            yield bytes(buf)
            buf = bytearray()


def _set_response_read_timeout(conn, resp, timeout_read):
    if timeout_read is None:
        return
    sock = getattr(conn, "sock", None)
    if sock is None:
        fp = getattr(resp, "fp", None)
        sock = getattr(fp, "_sock", None) if fp is not None else None
    if sock is not None and hasattr(sock, "settimeout"):
        sock.settimeout(float(timeout_read))


def stream_chat_sse(
    base_url,
    payload,
    headers,
    on_event,
    timeout_connect=5.0,
    timeout_read=125.0,
    cancel_check=None,
):
    """Stream ``POST /api/chat/stream`` over HTTP/HTTPS using ``httplib``.

    Returns ``{"ok": True, "fallback_needed": False, "boxes_received": n, "done_payload": ...}``
    on clean completion, or ``{"ok": False, "fallback_needed": bool, "boxes_received": n, "error": ...}``
    where ``fallback_needed`` is True whenever failure occurs before any ``box_ready`` event.
    """
    if cancel_check is not None and cancel_check():
        return {
            "ok": False,
            "fallback_needed": False,
            "boxes_received": 0,
            "error": u"cancelled",
        }

    parsed = urlparse.urlparse(_to_unicode(base_url).encode("utf-8"))
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https") or not parsed.netloc:
        return {
            "ok": False,
            "fallback_needed": True,
            "boxes_received": 0,
            "error": u"invalid base_url",
        }

    clean_payload = normalize_renpy_value(payload if payload is not None else {})
    body = json.dumps(clean_payload)

    req_headers = _normalize_headers_for_http(
        headers,
        {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "Cache-Control": "no-cache",
            "Connection": "close",
        },
    )
    path = _build_endpoint_path(parsed, "/api/chat/stream")

    conn = None
    boxes_received = 0
    done_payload = None
    saw_done = False

    try:
        if scheme == "https":
            conn = httplib.HTTPSConnection(parsed.netloc, timeout=float(timeout_connect))
        else:
            conn = httplib.HTTPConnection(parsed.netloc, timeout=float(timeout_connect))

        conn.request("POST", path, body=body, headers=req_headers)
        resp = conn.getresponse()

        if resp.status != 200:
            try:
                resp.read(512)
            except Exception:
                pass
            return {
                "ok": False,
                "fallback_needed": True,
                "boxes_received": 0,
                "error": u"HTTP {}".format(resp.status),
            }

        poll_slice = 2.0
        if timeout_read is not None:
            eff_timeout = max(0.1, float(timeout_read))
            deadline = time.time() + eff_timeout
            _set_response_read_timeout(conn, resp, min(poll_slice, eff_timeout))
        else:
            deadline = None

        line_iter = _iter_http_response_lines(resp, cancel_check=cancel_check, deadline=deadline)
        for ev_name, data in parse_sse_lines(line_iter):
            if cancel_check is not None and cancel_check():
                return {
                    "ok": False,
                    "fallback_needed": False,
                    "boxes_received": boxes_received,
                    "error": u"cancelled",
                }

            if ev_name == u"box_ready":
                boxes_received += 1
            elif ev_name == u"done":
                saw_done = True
                done_payload = data

            if on_event is not None:
                on_event(ev_name, data)

            if ev_name == u"done":
                break

            if ev_name == u"error":
                err_msg = data.get("error") or data.get("detail") or u"stream error"
                return {
                    "ok": False,
                    "fallback_needed": (boxes_received == 0),
                    "boxes_received": boxes_received,
                    "error": _to_unicode(err_msg),
                }

        if cancel_check is not None and cancel_check():
            return {
                "ok": False,
                "fallback_needed": False,
                "boxes_received": boxes_received,
                "error": u"cancelled",
            }

        if not saw_done:
            return {
                "ok": False,
                "fallback_needed": (boxes_received == 0),
                "boxes_received": boxes_received,
                "error": u"stream closed before done",
            }

        return {
            "ok": True,
            "fallback_needed": False,
            "boxes_received": boxes_received,
            "done_payload": done_payload,
        }
    except Exception as exc:
        return {
            "ok": False,
            "fallback_needed": (boxes_received == 0),
            "boxes_received": boxes_received,
            "error": _to_unicode(exc),
        }
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


class _NoRedirectHandler(urllib2.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("Backend redirects are disabled (HTTP %s)" % code)


def post_chat_fallback(base_url, payload, headers, timeout=125.0):
    """Synchronous ``POST /api/chat`` fallback via ``urllib2`` with redirects disabled."""
    base_str = _to_unicode(base_url).encode("utf-8")
    if base_str.endswith("/"):
        base_str = base_str[:-1]
    url = base_str + "/api/chat"

    clean_payload = normalize_renpy_value(payload if payload is not None else {})
    body = json.dumps(clean_payload)
    req_headers = _normalize_headers_for_http(
        headers,
        {
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )

    req = urllib2.Request(url, data=body, headers=req_headers)
    opener = urllib2.build_opener(_NoRedirectHandler())
    resp = opener.open(req, timeout=float(timeout))
    try:
        raw_text = resp.read()
    finally:
        try:
            resp.close()
        except Exception:
            pass

    parsed = json.loads(raw_text)
    normalized = normalize_renpy_value(parsed)
    if not hasattr(normalized, "get"):
        raise ValueError("Expected JSON object from /api/chat")
    return normalized


class LruMediaCache(object):
    """Bounded on-disk media cache enforcing <= ``max_files`` by oldest mtime."""

    def __init__(self, cache_dir, max_files=20):
        self.cache_dir = cache_dir
        self.max_files = max(0, int(max_files))
        if not os.path.isdir(self.cache_dir):
            os.makedirs(self.cache_dir)

    def _sanitize_filename(self, filename):
        base = os.path.basename(_to_unicode(filename))
        safe = _INVALID_WIN_FILENAME_RE.sub(u"_", base).strip()
        if not safe or safe in (u".", u".."):
            safe = u"media_item.bin"
        if isinstance(self.cache_dir, str):
            return safe.encode("utf-8", "replace")
        return safe

    def _entries_sorted_oldest(self):
        if not os.path.isdir(self.cache_dir):
            return []
        entries = []
        for name in os.listdir(self.cache_dir):
            if name.startswith(".") or name.endswith(".tmp"):
                continue
            full_path = os.path.join(self.cache_dir, name)
            if not os.path.isfile(full_path):
                continue
            try:
                st = os.stat(full_path)
                mtime = st.st_mtime
            except OSError:
                continue
            entries.append((mtime, name, full_path))
        entries.sort(key=lambda item: (item[0], item[1]))
        return entries

    def list_files(self):
        """Return cached file paths ordered from oldest mtime to newest."""
        return [item[2] for item in self._entries_sorted_oldest()]

    def prune(self, protect_path=None):
        """Remove oldest files until at most ``max_files`` remain on disk."""
        entries = self._entries_sorted_oldest()
        excess = len(entries) - self.max_files
        if excess <= 0:
            return 0
        removed = 0
        for _, _, full_path in entries:
            if removed >= excess:
                break
            if protect_path is not None and full_path == protect_path:
                continue
            try:
                os.remove(full_path)
                removed += 1
            except OSError:
                pass
        return removed

    def put(self, filename, raw_bytes):
        """Write ``raw_bytes`` under ``filename`` and enforce the LRU file cap."""
        if not os.path.isdir(self.cache_dir):
            os.makedirs(self.cache_dir)
        safe_name = self._sanitize_filename(filename)
        target_path = os.path.join(self.cache_dir, safe_name)

        with open(target_path, "wb") as fh:
            fh.write(raw_bytes)
        try:
            os.utime(target_path, None)
        except OSError:
            pass

        self.prune(protect_path=target_path if self.max_files > 0 else None)
        return target_path
