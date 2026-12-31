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
import sys
import time
import urllib2
import urlparse

try:
    import ssl
except ImportError:
    ssl = None


_WHITELIST_W_RE = re.compile(r"^\{w=(\d+(?:\.\d+)?)\}$")
_INVALID_WIN_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_MD_BOLD_ITALIC_RE = re.compile(r"\*\*\*(?!\s)(.+?)(?<!\s)\*\*\*", re.DOTALL)
_MD_BOLD_RE = re.compile(r"\*\*(?!\s)(.+?)(?<!\s)\*\*", re.DOTALL)
_MD_ITALIC_RE = re.compile(r"(?<!\*)\*(?!\s)([^\*]+?)(?<!\s)\*(?!\*)", re.DOTALL)
_SENTENCE_SPLIT_RE = re.compile(ur".+?(?:(?<=[.!?])(?=[\s\n]|$)|(?<=\n)|$)", re.DOTALL)
_CLAUSE_SPLIT_RE = re.compile(ur".+?(?:(?<=[,;:\u2014\u2013\-])(?=[\s]|$)|$)", re.DOTALL)
_WORD_SPAN_RE = re.compile(ur"\S+")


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


def _convert_markdown_emphasis(text):
    """Convert markdown ``***...***``, ``**...**``, ``*...*`` into Ren'Py tags."""
    src = _to_unicode(text)
    if u"*" not in src:
        return src
    src = _MD_BOLD_ITALIC_RE.sub(u"{b}{i}\\1{/i}{/b}", src)
    src = _MD_BOLD_RE.sub(u"{b}\\1{/b}", src)
    src = _MD_ITALIC_RE.sub(u"{i}\\1{/i}", src)
    return src


def _tokenize_prepared_renpy(prepared):
    """Split ``em_prepare_for_renpy`` output into indivisible tag and visible atoms."""
    atoms = []
    vis_chars = []
    pos = 0
    n = len(prepared)
    while pos < n:
        if prepared.startswith(u"{{", pos):
            atoms.append(("vis", u"{{"))
            vis_chars.append(u"{")
            pos += 2
            continue
        if prepared.startswith(u"[[", pos):
            atoms.append(("vis", u"[["))
            vis_chars.append(u"[")
            pos += 2
            continue
        if prepared.startswith(u"%%", pos):
            atoms.append(("vis", u"%%"))
            vis_chars.append(u"%")
            pos += 2
            continue
        if prepared.startswith(u"{i}", pos):
            atoms.append(("open", u"i"))
            pos += 3
            continue
        if prepared.startswith(u"{b}", pos):
            atoms.append(("open", u"b"))
            pos += 3
            continue
        if prepared.startswith(u"{/i}", pos):
            atoms.append(("close", u"i"))
            pos += 4
            continue
        if prepared.startswith(u"{/b}", pos):
            atoms.append(("close", u"b"))
            pos += 4
            continue
        if prepared[pos] == u"{":
            end = prepared.find(u"}", pos + 1)
            if end != -1:
                cand = prepared[pos : end + 1]
                if _WHITELIST_W_RE.match(cand) is not None:
                    atoms.append(("pause", cand))
                    pos = end + 1
                    continue
        ch = prepared[pos]
        atoms.append(("vis", ch))
        vis_chars.append(ch)
        pos += 1
    return atoms, u"".join(vis_chars)


def _trim_span(text, start, end):
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    return start, end


def _split_visible_ranges(vis_text, max_len):
    """Return non-empty trimmed ``(start, end)`` visible spans of length ``<= max_len``."""
    total_start, total_end = _trim_span(vis_text, 0, len(vis_text))
    if total_start >= total_end:
        return []
    if (total_end - total_start) <= max_len:
        return [(total_start, total_end)]

    units = []
    for m_sent in _SENTENCE_SPLIT_RE.finditer(vis_text, total_start, total_end):
        s, e = _trim_span(vis_text, m_sent.start(), m_sent.end())
        if s >= e:
            continue
        if (e - s) <= max_len:
            units.append((s, e))
            continue
        for m_cl in _CLAUSE_SPLIT_RE.finditer(vis_text, s, e):
            cs, ce = _trim_span(vis_text, m_cl.start(), m_cl.end())
            if cs >= ce:
                continue
            if (ce - cs) <= max_len:
                units.append((cs, ce))
                continue
            for m_w in _WORD_SPAN_RE.finditer(vis_text, cs, ce):
                ws, we = m_w.start(), m_w.end()
                if (we - ws) <= max_len:
                    units.append((ws, we))
                else:
                    cursor = ws
                    while cursor < we:
                        nxt = min(cursor + max_len, we)
                        units.append((cursor, nxt))
                        cursor = nxt

    if not units:
        return [(total_start, total_end)]

    ranges = []
    cur_s, cur_e = units[0]
    for u_s, u_e in units[1:]:
        if (u_e - cur_s) <= max_len:
            cur_e = u_e
        else:
            ranges.append((cur_s, cur_e))
            cur_s, cur_e = u_s, u_e
    ranges.append((cur_s, cur_e))
    return ranges


def _pop_tag_from_stack(stack, tag):
    for idx in range(len(stack) - 1, -1, -1):
        if stack[idx] == tag:
            del stack[idx:]
            return


def _split_prepared_balanced(prepared, max_len=180):
    """Split prepared Ren'Py text into chunks with strictly balanced ``{i}``/``{b}`` tags."""
    if not prepared:
        return []
    limit = max(1, int(max_len))
    atoms, vis_text = _tokenize_prepared_renpy(prepared)
    ranges = _split_visible_ranges(vis_text, limit)
    if not ranges:
        return []
    if len(ranges) == 1:
        stripped = prepared.strip()
        return [stripped] if stripped else []

    chunks = []
    open_stack = []
    atom_idx = 0
    atom_count = len(atoms)
    vis_pos = 0

    for vs, ve in ranges:
        # Advance through gap atoms strictly before vs, updating open_stack.
        while atom_idx < atom_count:
            kind, val = atoms[atom_idx]
            if kind == "vis":
                if vis_pos >= vs:
                    break
                vis_pos += 1
                atom_idx += 1
            elif kind == "open":
                open_stack.append(val)
                atom_idx += 1
            elif kind == "close":
                _pop_tag_from_stack(open_stack, val)
                atom_idx += 1
            else:
                # Skip stray pause tags located strictly inside inter-chunk whitespace.
                atom_idx += 1

        parts = [u"{%s}" % t for t in open_stack]

        # Emit atoms spanning visible offsets [vs, ve).
        while atom_idx < atom_count and vis_pos < ve:
            kind, val = atoms[atom_idx]
            if kind == "vis":
                parts.append(val)
                vis_pos += 1
            elif kind == "open":
                open_stack.append(val)
                parts.append(u"{%s}" % val)
            elif kind == "close":
                _pop_tag_from_stack(open_stack, val)
                parts.append(u"{/%s}" % val)
            elif kind == "pause":
                parts.append(val)
            atom_idx += 1

        # Consume trailing close/pause tags attached directly to the end of this chunk.
        while atom_idx < atom_count:
            kind, val = atoms[atom_idx]
            if kind == "close":
                _pop_tag_from_stack(open_stack, val)
                parts.append(u"{/%s}" % val)
                atom_idx += 1
            elif kind == "pause":
                parts.append(val)
                atom_idx += 1
            else:
                break

        # Close any tags still open across the chunk boundary (reopened on next chunk).
        for t in reversed(open_stack):
            parts.append(u"{/%s}" % t)

        chunk_str = u"".join(parts)
        if chunk_str:
            chunks.append(chunk_str)

    return chunks


def em_split_and_prepare_boxes(segments, fallback_text=None, fallback_exp="1eua", max_len=180):
    """Prepare and split dialogue segments into tag-balanced Ren'Py box dicts.

    Converts markdown ``**...**`` / ``*...*`` emphasis, escapes ``[``, ``{``, ``%``
    via ``em_prepare_for_renpy``, and chunks lines exceeding ``max_len`` visible
    characters while closing and reopening active ``{i}`` / ``{b}`` tags on every
    chunk boundary.
    """
    eff_exp = fallback_exp or "1eua"
    limit = max(1, int(max_len)) if max_len is not None else 180
    boxes = []

    if segments and hasattr(segments, "__iter__") and not isinstance(segments, basestring):
        for seg in segments:
            if not hasattr(seg, "get"):
                continue
            exp = seg.get("expression") or seg.get("sprite") or eff_exp
            keep_exp = bool(seg.get("keep_expression", seg.get("keep", False)))
            audio_id = seg.get("audio_id")
            audio_url = seg.get("audio_url")
            tts_silent = bool(seg.get("tts_silent", False))
            txt = seg.get("text", u"")
            if not txt:
                continue
            norm_txt = _to_unicode(txt).replace(u"\r\n", u"\n").replace(u"\r", u"\n")
            prepared = em_prepare_for_renpy(_convert_markdown_emphasis(norm_txt))
            for idx, ch in enumerate(_split_prepared_balanced(prepared, max_len=limit)):
                if ch:
                    boxes.append({
                        "expression": exp,
                        "text": ch,
                        "keep_expression": keep_exp if idx == 0 else True,
                        "audio_id": audio_id if idx == 0 else None,
                        "audio_url": audio_url if idx == 0 else None,
                        "tts_silent": tts_silent,
                    })
        if boxes:
            return boxes

    if fallback_text:
        norm_fb = _to_unicode(fallback_text).replace(u"\r\n", u"\n").replace(u"\r", u"\n")
        prepared_fb = em_prepare_for_renpy(_convert_markdown_emphasis(norm_fb))
        for idx, ch in enumerate(_split_prepared_balanced(prepared_fb, max_len=limit)):
            if ch:
                boxes.append({
                    "expression": eff_exp,
                    "text": ch,
                    "keep_expression": idx > 0,
                    "audio_id": None,
                    "audio_url": None,
                    "tts_silent": False,
                })
    return boxes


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


def _resolve_ca_bundle(ca_path=None):
    """Locate a PEM CA bundle, preferring explicit path, SSL_CERT_FILE, or MAS certifi."""
    candidates = []
    if ca_path:
        candidates.append(ca_path)

    env_ca = os.environ.get("SSL_CERT_FILE")
    if env_ca:
        candidates.append(env_ca)

    try:
        import certifi
        where_fn = getattr(certifi, "where", None)
        if callable(where_fn):
            candidates.append(where_fn())
    except Exception:
        pass

    renpy_mod = sys.modules.get("renpy")
    if renpy_mod is not None:
        gamedir = getattr(getattr(renpy_mod, "config", None), "gamedir", None)
        if gamedir:
            candidates.append(os.path.join(gamedir, "python-packages", "certifi", "cacert.pem"))

    try:
        cur = os.path.dirname(os.path.abspath(__file__))
        for _ in range(5):
            candidates.append(os.path.join(cur, "python-packages", "certifi", "cacert.pem"))
            candidates.append(os.path.join(cur, "game", "python-packages", "certifi", "cacert.pem"))
            parent = os.path.dirname(cur)
            if not parent or parent == cur:
                break
            cur = parent
    except Exception:
        pass

    for cand in candidates:
        if not cand:
            continue
        try:
            if os.path.isfile(cand):
                return cand
        except Exception:
            continue
    return None


def _build_ssl_context(ca_path=None):
    """Build a verified SSLContext using MAS bundled certifi/cacert.pem when available.

    Returns ``None`` gracefully on older Python 2.7 builds or when MAS's dummy
    ``ssl`` package shadows stdlib ``ssl``.
    """
    if ssl is None:
        return None

    resolved_ca = _resolve_ca_bundle(ca_path=ca_path)

    create_default = getattr(ssl, "create_default_context", None)
    if callable(create_default):
        if resolved_ca:
            try:
                return create_default(cafile=resolved_ca)
            except Exception:
                # Fallback for non-ASCII Windows paths where OpenSSL fopen may fail.
                try:
                    with open(resolved_ca, "rb") as fh:
                        pem_text = fh.read().decode("ascii", "ignore")
                    if pem_text:
                        return create_default(cadata=pem_text)
                except Exception:
                    pass
        try:
            return create_default()
        except Exception:
            return None

    ssl_context_cls = getattr(ssl, "SSLContext", None)
    if ssl_context_cls is not None:
        proto = getattr(ssl, "PROTOCOL_TLSv1_2", None) or getattr(ssl, "PROTOCOL_SSLv23", None)
        if proto is None:
            return None
        try:
            ctx = ssl_context_cls(proto)
            ctx.verify_mode = getattr(ssl, "CERT_REQUIRED", 2)
            try:
                ctx.check_hostname = True
            except Exception:
                pass
            if resolved_ca and hasattr(ctx, "load_verify_locations"):
                try:
                    ctx.load_verify_locations(cafile=resolved_ca)
                except Exception:
                    with open(resolved_ca, "rb") as fh:
                        pem_text = fh.read().decode("ascii", "ignore")
                    if pem_text:
                        ctx.load_verify_locations(cadata=pem_text)
            return ctx
        except Exception:
            return None

    return None


def _is_read_timeout_error(exc):
    if isinstance(exc, socket.timeout):
        return True
    if ssl is not None:
        ssl_err = getattr(ssl, "SSLError", None)
        if ssl_err is not None and isinstance(exc, ssl_err):
            if "timed out" in str(exc).lower():
                return True
    return False


def _drain_complete_lines(line_buf):
    lines = []
    while True:
        nl = line_buf.find("\n")
        if nl == -1:
            break
        lines.append(bytes(line_buf[: nl + 1]))
        del line_buf[: nl + 1]
    return lines


def _iter_socket_chunked_lines(resp, sock, chunk_size, cancel_check=None, deadline=None):
    raw_buf = bytearray()
    fp = getattr(resp, "fp", None)
    rbuf = getattr(fp, "_rbuf", None) if fp is not None else None
    if rbuf is not None:
        try:
            leftover = rbuf.read()
            if leftover:
                raw_buf.extend(leftover)
        except Exception:
            pass

    line_buf = bytearray()
    chunk_left = getattr(resp, "chunk_left", None)
    if chunk_left is not None and chunk_left < 0:
        raise httplib.IncompleteRead(bytes(line_buf))
    need_crlf = False

    while True:
        if cancel_check is not None and cancel_check():
            return
        if deadline is not None and time.time() >= deadline:
            raise socket.timeout("timed out")

        # Decode all currently buffered chunk framing before blocking on recv().
        done_chunked = False
        while True:
            if need_crlf:
                if len(raw_buf) < 2:
                    if len(raw_buf) == 1 and raw_buf[0] == ord("\n"):
                        del raw_buf[:1]
                        need_crlf = False
                        continue
                    break
                if raw_buf[:2] == "\r\n":
                    del raw_buf[:2]
                    need_crlf = False
                    continue
                if raw_buf[0] == ord("\n"):
                    del raw_buf[:1]
                    need_crlf = False
                    continue
                raise httplib.IncompleteRead(bytes(line_buf))

            if chunk_left is None:
                nl = raw_buf.find("\n")
                if nl == -1:
                    break
                size_line = bytes(raw_buf[:nl]).strip()
                del raw_buf[: nl + 1]
                semi = size_line.find(";")
                if semi != -1:
                    size_line = size_line[:semi].strip()
                if not size_line:
                    continue
                if size_line[0] in ("-", "+"):
                    raise httplib.IncompleteRead(bytes(line_buf))
                chunk_val = int(size_line, 16)
                if chunk_val < 0:
                    raise httplib.IncompleteRead(bytes(line_buf))
                if chunk_val == 0:
                    done_chunked = True
                    break
                chunk_left = chunk_val

            if chunk_left == 0:
                done_chunked = True
                break

            if chunk_left > 0:
                if not raw_buf:
                    break
                take = min(chunk_left, len(raw_buf))
                line_buf.extend(raw_buf[:take])
                del raw_buf[:take]
                chunk_left -= take
                if chunk_left == 0:
                    chunk_left = None
                    need_crlf = True
            else:
                break

        for line in _drain_complete_lines(line_buf):
            yield line
            if cancel_check is not None and cancel_check():
                return

        if done_chunked:
            if line_buf:
                yield bytes(line_buf)
            return

        try:
            data = sock.recv(chunk_size)
        except Exception as exc:
            if _is_read_timeout_error(exc):
                if cancel_check is not None and cancel_check():
                    return
                if deadline is not None and time.time() >= deadline:
                    raise socket.timeout("timed out")
                continue
            raise

        if not data:
            if line_buf:
                yield bytes(line_buf)
            return
        raw_buf.extend(data)


def _iter_socket_raw_lines(resp, sock, chunk_size, cancel_check=None, deadline=None):
    remaining = getattr(resp, "length", None)
    line_buf = bytearray()
    fp = getattr(resp, "fp", None)
    rbuf = getattr(fp, "_rbuf", None) if fp is not None else None
    if rbuf is not None:
        try:
            leftover = rbuf.read()
            if leftover:
                if remaining is not None and len(leftover) > remaining:
                    leftover = leftover[:remaining]
                if remaining is not None:
                    remaining -= len(leftover)
                line_buf.extend(leftover)
        except Exception:
            pass

    while True:
        for line in _drain_complete_lines(line_buf):
            yield line
            if cancel_check is not None and cancel_check():
                return

        if remaining is not None and remaining <= 0:
            if line_buf:
                yield bytes(line_buf)
            return

        if cancel_check is not None and cancel_check():
            return
        if deadline is not None and time.time() >= deadline:
            raise socket.timeout("timed out")

        to_read = min(chunk_size, remaining) if remaining is not None else chunk_size
        try:
            data = sock.recv(to_read)
        except Exception as exc:
            if _is_read_timeout_error(exc):
                if cancel_check is not None and cancel_check():
                    return
                if deadline is not None and time.time() >= deadline:
                    raise socket.timeout("timed out")
                continue
            raise

        if not data:
            if line_buf:
                yield bytes(line_buf)
            return
        if remaining is not None:
            remaining -= len(data)
        line_buf.extend(data)


def _iter_http_response_lines(resp, chunk_size=4096, cancel_check=None, deadline=None):
    """Yield newline-delimited raw byte lines from ``resp`` using buffered reads."""
    eff_chunk = max(1, int(chunk_size))

    # For real httplib.HTTPResponse, use buffered sock.recv(chunk_size) directly so
    # keep-alive/chunked SSE events yield immediately without blocking until 4096B
    # or dropping buffered bytes on poll timeouts.
    if isinstance(resp, httplib.HTTPResponse):
        fp = getattr(resp, "fp", None)
        sock = getattr(fp, "_sock", None) if fp is not None else None
        if sock is not None and hasattr(sock, "recv"):
            if getattr(resp, "chunked", False):
                for line in _iter_socket_chunked_lines(
                    resp, sock, eff_chunk, cancel_check=cancel_check, deadline=deadline
                ):
                    yield line
                return
            for line in _iter_socket_raw_lines(
                resp, sock, eff_chunk, cancel_check=cancel_check, deadline=deadline
            ):
                yield line
            return

    buf = bytearray()
    while True:
        if cancel_check is not None and cancel_check():
            return
        if deadline is not None and time.time() >= deadline:
            raise socket.timeout("timed out")
        try:
            chunk = resp.read(eff_chunk)
        except Exception as exc:
            if _is_read_timeout_error(exc):
                if cancel_check is not None and cancel_check():
                    return
                if deadline is not None and time.time() >= deadline:
                    raise socket.timeout("timed out")
                continue
            raise
        if not chunk:
            if buf:
                yield bytes(buf)
            return
        buf.extend(chunk)
        for line in _drain_complete_lines(buf):
            yield line
            if cancel_check is not None and cancel_check():
                return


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
            ssl_ctx = _build_ssl_context()
            if ssl_ctx is not None:
                try:
                    conn = httplib.HTTPSConnection(
                        parsed.netloc,
                        timeout=float(timeout_connect),
                        context=ssl_ctx,
                    )
                except TypeError:
                    conn = httplib.HTTPSConnection(parsed.netloc, timeout=float(timeout_connect))
            else:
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
    handlers = [_NoRedirectHandler()]
    if base_str.lower().startswith("https://"):
        ssl_ctx = _build_ssl_context()
        if ssl_ctx is not None:
            try:
                handlers.append(urllib2.HTTPSHandler(context=ssl_ctx))
            except TypeError:
                pass
    opener = urllib2.build_opener(*handlers)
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
