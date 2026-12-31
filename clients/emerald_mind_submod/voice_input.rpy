# -*- coding: utf-8 -*-
# Monika AI Agent — Low-level WinMM Voice Input, Live Waveform, Wake-Word & MAS-Inbox (Strict Python 2.7!)

init -5 python:
    import array
    import base64
    import cStringIO
    import ctypes
    import json
    import math
    import os
    import struct
    import threading
    import time
    import zlib

    try:
        import requests
    except ImportError:
        requests = None

    try:
        import urllib2
    except ImportError:
        urllib2 = None

    try:
        import em_runtime as _em_vin_rt
    except ImportError:
        _em_vin_rt = None

    _mas_ai_voice_recording = False
    _mas_ai_voice_transcribing = False
    _mas_ai_voice_status = u""
    _mas_ai_wave_bars = [5, 7, 9, 11, 9, 7, 5, 7, 9, 11, 9, 7, 5]
    _mas_ai_inbox_thread_started = False
    _mas_ai_last_wake_word_sent = None

    def _em_vin_get_rt():
        global _em_vin_rt
        if _em_vin_rt is None:
            try:
                import em_runtime as _em_vin_rt
            except ImportError:
                return None
        return _em_vin_rt

    def _em_vin_inbox_queue():
        rt = _em_vin_get_rt()
        if rt is None:
            return []
        q = rt.get_handle("voice_inbox_queue", None)
        if q is None:
            q = []
            rt.set_handle("voice_inbox_queue", q)
        return q

    def _em_vin_expanded_tex_cache():
        rt = _em_vin_get_rt()
        if rt is None:
            return {}
        c = rt.get_handle("voice_expanded_tex_cache", None)
        if c is None:
            c = {}
            rt.set_handle("voice_expanded_tex_cache", c)
        return c

    if not hasattr(persistent, "_mas_ai_voice_auto_send"):
        persistent._mas_ai_voice_auto_send = False

    class _WAVEFORMATEX(ctypes.Structure):
        _fields_ = [
            ("wFormatTag", ctypes.c_ushort),
            ("nChannels", ctypes.c_ushort),
            ("nSamplesPerSec", ctypes.c_uint),
            ("nAvgBytesPerSec", ctypes.c_uint),
            ("nBlockAlign", ctypes.c_ushort),
            ("wBitsPerSample", ctypes.c_ushort),
            ("cbSize", ctypes.c_ushort),
        ]

    class _WAVEHDR(ctypes.Structure):
        _fields_ = [
            ("lpData", ctypes.c_void_p),
            ("dwBufferLength", ctypes.c_uint),
            ("dwBytesRecorded", ctypes.c_uint),
            ("dwUser", ctypes.c_void_p),
            ("dwFlags", ctypes.c_uint),
            ("dwLoops", ctypes.c_uint),
            ("lpNext", ctypes.c_void_p),
            ("reserved", ctypes.c_void_p),
        ]

    def mas_ai_stop_tts():
        """Stop currently playing Monika TTS audio (barge-in / cleanup)."""
        try:
            renpy.sound.stop(channel="sound")
        except Exception:
            pass
        try:
            renpy.music.stop(channel="sound")
        except Exception:
            pass

    def mas_ai_voice_is_supported():
        return os.name == "nt"

    def _mas_ai_update_wave_from_pcm(chunk_bytes):
        """Compute 13 smoothed bar heights [4..38 px] from raw int16 mono PCM chunk."""
        global _mas_ai_wave_bars
        try:
            n_samples = len(chunk_bytes) // 2
            if n_samples < 13:
                return
            pcm = array.array(str("h"))
            pcm.fromstring(chunk_bytes[: n_samples * 2]) if hasattr(pcm, "fromstring") else pcm.frombytes(chunk_bytes[: n_samples * 2])
            step = max(1, n_samples // 13)
            old_bars = list(_mas_ai_wave_bars)
            new_bars = []
            for idx in range(13):
                start = idx * step
                end = min(n_samples, start + step)
                total = 0.0
                cnt = max(1, end - start)
                for s in pcm[start:end]:
                    total += s * s
                rms = math.sqrt(total / cnt)
                norm = min(1.0, (rms / 1200.0) ** 0.55)
                idle = 5.0 + 2.5 * math.sin(time.time() * 7.0 + idx * 0.55)
                target = max(5.0, min(38.0, idle + norm * 33.0))
                prev = float(old_bars[idx]) if idx < len(old_bars) else 6.0
                new_bars.append(int(round(prev * 0.45 + target * 0.55)))
            _mas_ai_wave_bars = new_bars
        except Exception as exc:
            _mas_ai_voice_log("Waveform update failed: {0}".format(exc), is_error=True)

    def _mas_ai_waveform_dd(st, at):
        """Real-time Ren'Py DynamicDisplayable equalizer (updates at ~20 FPS without restart_interaction)."""
        rec = getattr(store, "_mas_ai_voice_recording", False)
        tr = getattr(store, "_mas_ai_voice_transcribing", False)
        if not rec and not tr:
            return Fixed(xsize=1, ysize=1), 0.25
        bars = list(getattr(store, "_mas_ai_wave_bars", [8] * 13))
        t_now = time.time()
        hb = HBox(spacing=6, xalign=0.5)
        for idx in range(13):
            if tr:
                val = int(round(14.0 + 10.0 * math.sin(t_now * 9.0 + idx * 0.6)))
            else:
                raw_v = float(bars[idx]) if idx < len(bars) else 8.0
                val = int(round(raw_v + 2.5 * math.sin(t_now * 7.5 + idx * 0.55)))
            bar_h = max(5, min(38, val))
            col = str("#ff8fab" if (idx % 2 == 0) else "#ffb6c1")
            cell = Fixed(xsize=6, ysize=40)
            cell.add(Solid(col, xysize=(6, bar_h), xalign=0.5, yalign=0.5))
            hb.add(cell)
        return hb, 0.05

    def _mas_ai_voice_log(msg, is_error=False):
        try:
            logger = store.mas_submod_utils.submod_log
            if is_error:
                logger.error("[MAS Voice] {0}".format(msg))
            else:
                logger.info("[MAS Voice] {0}".format(msg))
        except Exception:
            pass

    def _mas_ai_build_wav_from_chunks(chunks, sample_rate):
        if not chunks:
            return None
        pcm_all = b"".join(chunks)
        data_size = len(pcm_all)
        if data_size < 64:
            return None
        wav_hdr = struct.pack(
            str("<4sI4s4sIHHIIHH4sI"),
            b"RIFF",
            36 + data_size,
            b"WAVE",
            b"fmt ",
            16,
            1,
            1,
            sample_rate,
            sample_rate * 2,
            2,
            16,
            b"data",
            data_size,
        )
        return wav_hdr + pcm_all

    def _mas_ai_wavein_worker(stop_evt, wav_box):
        """Low-level WinMM waveInOpen double-buffered PCM recorder using isolated em_runtime.WinApiBridge."""
        rt = _em_vin_get_rt()
        winapi = rt.get_winapi() if rt is not None else None
        winmm = winapi.winmm if winapi is not None else None
        if winmm is None:
            if rt is not None:
                rt.enqueue_main("voice_status", {"recording": False, "status": u"WinMM недоступен"})
            return

        rec_lock = rt.get_lock("voice_rec")
        with rec_lock:
            hwi = ctypes.c_void_p()
            sample_rate = 16000
            rc = -1
            for rate in (16000, 44100, 48000):
                wfx = _WAVEFORMATEX(1, 1, rate, rate * 2, 2, 16, 0)
                rc = winmm.waveInOpen(ctypes.byref(hwi), 0xFFFFFFFF, ctypes.byref(wfx), None, None, 0)
                if rc == 0:
                    sample_rate = rate
                    break

            if rc != 0:
                rt.enqueue_main("voice_status", {
                    "recording": False,
                    "status": em_t(u"vin.err_wavein", u"Не удалось открыть микрофон (waveIn err={rc})").format(rc=rc),
                })
                _mas_ai_voice_log("waveInOpen failed rc={0}".format(rc), is_error=True)
                return

            _mas_ai_voice_log("waveInOpen OK sample_rate={0}".format(sample_rate))
            buf_bytes = int(sample_rate * 0.04) * 2
            raw_bufs = [ctypes.create_string_buffer(buf_bytes) for _ in range(4)]
            hdrs = []
            chunks = []
            try:
                for b in raw_bufs:
                    h = _WAVEHDR()
                    h.lpData = ctypes.addressof(b)
                    h.dwBufferLength = buf_bytes
                    if winmm.waveInPrepareHeader(hwi, ctypes.byref(h), ctypes.sizeof(_WAVEHDR)) != 0:
                        raise RuntimeError("waveInPrepareHeader failed")
                    if winmm.waveInAddBuffer(hwi, ctypes.byref(h), ctypes.sizeof(_WAVEHDR)) != 0:
                        raise RuntimeError("waveInAddBuffer failed")
                    hdrs.append(h)

                rc_start = winmm.waveInStart(hwi)
                if rc_start != 0:
                    raise RuntimeError("waveInStart err={0}".format(rc_start))

                while not stop_evt.is_set():
                    got_any = False
                    for idx, h in enumerate(hdrs):
                        if h.dwFlags & 0x00000001:
                            got_any = True
                            n = int(h.dwBytesRecorded)
                            if n > 0:
                                pcm_part = raw_bufs[idx].raw[:n]
                                chunks.append(pcm_part)
                                _mas_ai_update_wave_from_pcm(pcm_part)
                            h.dwFlags &= ~0x00000001
                            h.dwBytesRecorded = 0
                            winmm.waveInAddBuffer(hwi, ctypes.byref(h), ctypes.sizeof(_WAVEHDR))
                    if not got_any:
                        time.sleep(0.01)

                try:
                    winmm.waveInStop(hwi)
                except Exception:
                    pass
                try:
                    winmm.waveInReset(hwi)
                except Exception:
                    pass
                for idx, h in enumerate(hdrs):
                    if (h.dwFlags & 0x00000001) and int(h.dwBytesRecorded) > 0:
                        chunks.append(raw_bufs[idx].raw[: int(h.dwBytesRecorded)])

                wav_box[0] = _mas_ai_build_wav_from_chunks(chunks, sample_rate)
                _mas_ai_voice_log("Recorded chunks={0}, wav_bytes={1}".format(len(chunks), len(wav_box[0]) if wav_box[0] else 0))
            except Exception as exc:
                rt.enqueue_main("voice_status", {
                    "recording": False,
                    "status": em_t(u"vin.err_record", u"Ошибка записи: {err}").format(err=exc),
                })
                _mas_ai_voice_log("waveIn capture error: {0}".format(exc), is_error=True)
                if not wav_box[0] and chunks:
                    wav_box[0] = _mas_ai_build_wav_from_chunks(chunks, sample_rate)
            finally:
                for h in hdrs:
                    try:
                        winmm.waveInUnprepareHeader(hwi, ctypes.byref(h), ctypes.sizeof(_WAVEHDR))
                    except Exception:
                        pass
                try:
                    winmm.waveInClose(hwi)
                except Exception:
                    pass

    def mas_ai_voice_start_recording():
        global _mas_ai_voice_recording, _mas_ai_voice_transcribing, _mas_ai_voice_status
        if not mas_ai_voice_is_supported():
            _mas_ai_voice_status = em_t(u"vin.err_win_only", u"Запись поддерживается только в Windows")
            return False
        if _mas_ai_voice_recording or _mas_ai_voice_transcribing:
            return True

        rt = _em_vin_get_rt()
        if rt is None:
            return False
        mas_ai_stop_tts()
        wav_box = [None]
        stop_evt = threading.Event()
        rt.set_handle("voice_wav_box", wav_box)
        rt.set_handle("voice_stop_evt", stop_evt)
        _mas_ai_voice_recording = True
        _mas_ai_voice_status = em_t(u"vin.recording", u"Запись... говори и нажми «Стоп»")
        t = threading.Thread(
            target=_mas_ai_wavein_worker,
            args=(stop_evt, wav_box),
        )
        t.daemon = True
        rt.set_handle("voice_thread", t)
        t.start()
        return True

    _mas_ai_voice_last_error = u""

    def mas_ai_transcribe_wav_bytes(raw_bytes):
        """Send captured in-memory WAV bytes to /api/voice/transcribe and return recognized text."""
        global _mas_ai_voice_last_error
        _mas_ai_voice_last_error = u""
        if not raw_bytes or len(raw_bytes) < 64:
            _mas_ai_voice_last_error = em_t(u"vin.err_empty_audio", u"Микрофон не передал аудио (0 байт)")
            _mas_ai_voice_log("Empty WAV bytes before transcribe", is_error=True)
            return u""

        b64 = base64.b64encode(raw_bytes)
        if not isinstance(b64, unicode):
            b64_txt = b64.decode("ascii")
        else:
            b64_txt = b64
        payload = {
            "audio_base64": b64_txt,
            "filename": "mas_mic.wav",
            "language": "ru",
        }
        base_url = str(mas_ai_backend_base_url()).rstrip("/")
        url = base_url + "/api/voice/transcribe"
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "MAS-MonikaAI/1.0",
        }
        api_auth = mas_ai_api_authorization(base_url)
        if api_auth:
            headers["Authorization"] = str(api_auth)

        _mas_ai_voice_log("POST {0} bytes={1}".format(url, len(raw_bytes)))
        try:
            body_bytes = json.dumps(payload)
            if requests is not None:
                resp = requests.post(url, data=body_bytes, headers=headers, timeout=25.0, allow_redirects=False)
                try:
                    if resp.status_code == 200:
                        data = resp.json()
                        txt = data.get("text", u"")
                        if not isinstance(txt, unicode):
                            txt = txt.decode("utf-8", "ignore")
                        clean = txt.strip()
                        _mas_ai_voice_log("STT OK len={0}".format(len(clean)))
                        if not clean:
                            _mas_ai_voice_last_error = em_t(u"vin.err_silence_long", u"Распознана пустая тишина (скажите громче или дольше)")
                        return clean
                    _mas_ai_voice_last_error = u"STT HTTP {0}".format(resp.status_code)
                    _mas_ai_voice_log("STT HTTP error status={0} body={1}".format(resp.status_code, resp.text[:160]), is_error=True)
                finally:
                    resp.close()
            elif urllib2 is not None:
                req = urllib2.Request(url, data=body_bytes, headers=headers)
                h = mas_ai_urlopen_no_redirect(req, timeout=25.0)
                try:
                    if h.getcode() == 200:
                        data = json.loads(h.read().decode("utf-8", "ignore"))
                        txt = data.get("text", u"")
                        if not isinstance(txt, unicode):
                            txt = txt.decode("utf-8", "ignore")
                        clean = txt.strip()
                        if not clean:
                            _mas_ai_voice_last_error = em_t(u"vin.err_silence", u"Распознана пустая тишина")
                        return clean
                    _mas_ai_voice_last_error = u"STT HTTP {0}".format(h.getcode())
                finally:
                    h.close()
        except Exception as exc:
            _mas_ai_voice_last_error = em_t(u"vin.err_stt", u"Ошибка STT: {err}").format(err=exc)
            _mas_ai_voice_log("STT request failed: {0}".format(exc), is_error=True)
        return u""

    def _mas_ai_finish_stop_worker(rec_thread, wav_box, result_box, done_evt):
        try:
            if rec_thread is not None:
                rec_thread.join(4.0)
            wav_bytes = wav_box[0]
            result_box[0] = mas_ai_transcribe_wav_bytes(wav_bytes)
        finally:
            done_evt.set()

    def mas_ai_voice_stop_and_return():
        """Signal recorder stop and start non-blocking STT transcription while pulsing wave UI."""
        global _mas_ai_voice_recording, _mas_ai_voice_transcribing, _mas_ai_voice_status
        if not _mas_ai_voice_recording:
            return None
        rt = _em_vin_get_rt()
        _mas_ai_voice_recording = False
        _mas_ai_voice_transcribing = True
        _mas_ai_voice_status = em_t(u"vin.transcribing", u"Распознаю речь...")
        stop_evt = rt.get_handle("voice_stop_evt") if rt is not None else None
        if stop_evt is not None:
            stop_evt.set()

        result_box = [u""]
        done_evt = threading.Event()
        rec_thread = rt.get_handle("voice_thread") if rt is not None else None
        wav_box = rt.get_handle("voice_wav_box") if rt is not None else [None]
        if rt is not None:
            rt.set_handle("voice_result_box", result_box)
            rt.set_handle("voice_done_evt", done_evt)
        t = threading.Thread(
            target=_mas_ai_finish_stop_worker,
            args=(rec_thread, wav_box, result_box, done_evt),
        )
        t.daemon = True
        t.start()
        renpy.restart_interaction()
        return None

    def mas_ai_voice_cancel_if_recording():
        global _mas_ai_voice_recording, _mas_ai_voice_transcribing, _mas_ai_voice_status
        _mas_ai_voice_recording = False
        _mas_ai_voice_transcribing = False
        rt = _em_vin_get_rt()
        stop_evt = rt.get_handle("voice_stop_evt") if rt is not None else None
        if stop_evt is not None:
            stop_evt.set()
        _mas_ai_voice_status = u""
        return None

    def mas_ai_voice_tick():
        """Called by screen timer (_update_screens=False). Always returns None."""
        global _mas_ai_voice_recording, _mas_ai_voice_transcribing, _mas_ai_voice_status
        if hasattr(store, "mas_ai_drain_main_queue"):
            store.mas_ai_drain_main_queue()
        if hasattr(store, "mas_ai_poll_file_drop_queue"):
            mas_ai_poll_file_drop_queue(False)
        if getattr(store, "_mas_ai_qr_dirty", False):
            store._mas_ai_qr_dirty = False
            try:
                renpy.restart_interaction()
            except Exception:
                pass
        rt = _em_vin_get_rt()
        if _mas_ai_voice_transcribing:
            done_evt = rt.get_handle("voice_done_evt") if rt is not None else None
            result_box = rt.get_handle("voice_result_box") if rt is not None else [u""]
            if done_evt is not None and done_evt.is_set():
                _mas_ai_voice_transcribing = False
                recognized = (result_box[0] or u"").strip()
                if recognized:
                    if bool(getattr(persistent, "_mas_ai_voice_auto_send", False)):
                        store._mas_ai_voice_draft = u""
                        _mas_ai_voice_status = u""
                        renpy.end_interaction(recognized)
                        return None
                    store._mas_ai_voice_draft = recognized
                    _mas_ai_voice_status = em_t(u"vin.edit_hint", u"Отредактируйте текст и нажмите Enter")
                    renpy.end_interaction("__MAS_AI_VOICE_DRAFT__")
                    return None
                _mas_ai_voice_status = _mas_ai_voice_last_error or em_t(u"vin.err_recognize", u"Не удалось распознать речь (проверьте микрофон или STT)")
                renpy.restart_interaction()
                return None
        elif (not _mas_ai_voice_recording) and hasattr(store, "mas_ai_has_draft_inbox_item") and mas_ai_has_draft_inbox_item():
            draft_entry = mas_ai_pop_draft_inbox_item()
            if draft_entry and hasattr(draft_entry, "get"):
                draft_txt = (draft_entry.get("user_text") or u"").strip()
                if draft_txt:
                    if bool(getattr(persistent, "_mas_ai_voice_auto_send", False)):
                        store._mas_ai_voice_draft = u""
                        _mas_ai_voice_status = u""
                        renpy.end_interaction(draft_txt)
                        return None
                    store._mas_ai_voice_draft = draft_txt
                    _mas_ai_voice_status = em_t(u"vin.mic_hint", u"Текст из микрофона — отредактируйте и нажмите Enter")
                    renpy.end_interaction("__MAS_AI_VOICE_DRAFT__")
                    return None
        return None

    def mas_ai_toggle_voice_call_mode():
        """Переключает режим звонка в клиенте: авто-старт записи на ходе игрока и прямая отправка."""
        nxt = not bool(getattr(persistent, "_mas_ai_voice_auto_send", False))
        persistent._mas_ai_voice_auto_send = nxt
        if nxt:
            if not _mas_ai_voice_recording and not _mas_ai_voice_transcribing:
                mas_ai_voice_start_recording()
        else:
            mas_ai_voice_cancel_if_recording()
        renpy.restart_interaction()

    if not hasattr(store, "_mas_ai_live_input_text"):
        store._mas_ai_live_input_text = u""
    if not hasattr(store, "_mas_ai_input_expanded"):
        store._mas_ai_input_expanded = False
    if not hasattr(store, "_mas_ai_session_draft"):
        store._mas_ai_session_draft = u""
    if not hasattr(store, "_mas_ai_last_monika_quote"):
        store._mas_ai_last_monika_quote = u""
    if not hasattr(store, "_mas_ai_input_max_len"):
        store._mas_ai_input_max_len = 2000
    if not hasattr(store, "_mas_ai_pending_refresh_text"):
        store._mas_ai_pending_refresh_text = None
    if not hasattr(store, "_mas_ai_use_instant_win"):
        store._mas_ai_use_instant_win = False
    if not hasattr(store, "_mas_ai_morph_from_h"):
        store._mas_ai_morph_from_h = 146
    if not hasattr(store, "_mas_ai_morph_to_h"):
        store._mas_ai_morph_to_h = 146
    if not hasattr(store, "_mas_ai_morph_t0"):
        store._mas_ai_morph_t0 = 0.0
    if not hasattr(store, "_mas_ai_input_yadj"):
        store._mas_ai_input_yadj = ui.adjustment()

    def _mas_ai_png_rgba_rows(data):
        """Decodes an 8-bit non-interlaced RGB/RGBA PNG into (w, h, list_of_rgba_rows)."""
        if not data or data[:8] != b"\x89PNG\r\n\x1a\n":
            return 0, 0, None
        pos = 8
        w = h = color_type = 0
        idat_parts = []
        n = len(data)
        while pos + 8 <= n:
            length = struct.unpack("!I", data[pos:pos + 4])[0]
            ctype = data[pos + 4:pos + 8]
            chunk_data = data[pos + 8:pos + 8 + length]
            pos += 12 + length
            if ctype == "IHDR":
                w, h, bit_depth, color_type, _c, _f, interlace = struct.unpack("!IIBBBBB", chunk_data)
                if bit_depth != 8 or interlace != 0 or color_type not in (2, 6):
                    return 0, 0, None
            elif ctype == "IDAT":
                idat_parts.append(chunk_data)
            elif ctype == "IEND":
                break
        if w < 100 or h < 100 or not idat_parts:
            return 0, 0, None
        raw = zlib.decompress(b"".join(idat_parts))
        bpp = 4 if color_type == 6 else 3
        stride = w * bpp
        rows = []
        prev = bytearray(stride)
        idx = 0
        for _y in range(h):
            ftype = ord(raw[idx])
            idx += 1
            scan = bytearray(raw[idx:idx + stride])
            idx += stride
            if ftype == 1:
                for i in range(bpp, stride):
                    scan[i] = (scan[i] + scan[i - bpp]) & 0xff
            elif ftype == 2:
                for i in range(stride):
                    scan[i] = (scan[i] + prev[i]) & 0xff
            elif ftype == 3:
                for i in range(stride):
                    a = scan[i - bpp] if i >= bpp else 0
                    scan[i] = (scan[i] + ((a + prev[i]) >> 1)) & 0xff
            elif ftype == 4:
                for i in range(stride):
                    a = scan[i - bpp] if i >= bpp else 0
                    b = prev[i]
                    c = prev[i - bpp] if i >= bpp else 0
                    pa = abs(b - c)
                    pb = abs(a - c)
                    pc = abs(a + b - 2 * c)
                    pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                    scan[i] = (scan[i] + pr) & 0xff
            prev = scan
            if bpp == 4:
                rows.append(bytes(scan))
            else:
                out = bytearray(w * 4)
                out[0::4] = scan[0::3]
                out[1::4] = scan[1::3]
                out[2::4] = scan[2::3]
                out[3::4] = b"\xff" * w
                rows.append(bytes(out))
        return w, h, rows

    def _mas_ai_extend_textbox_png(data, extra_periods=6):
        """Extends MAS textbox PNG vertically by exact 47px polka-dot periods in memory."""
        w, h, rows = _mas_ai_png_rgba_rows(data)
        period = 47
        split = 32
        if not rows or split + period >= h:
            return None
        cx = (w // 2) * 4 + 3
        a_start = ord(rows[split - 1][cx])
        a_end = ord(rows[split + period][cx])

        out_rows = [rows[y] for y in range(split)]
        mid_total = (extra_periods + 1) * period
        for step_i in range(mid_total):
            r = bytearray(rows[split + (step_i % period)])
            ta = int(round(a_start + (a_end - a_start) * float(step_i + 1) / float(mid_total + 1)))
            if ta < 0:
                ta = 0
            elif ta > 255:
                ta = 255
            r[3 * 4 + 3:(w - 3) * 4 + 3:4] = chr(ta) * (w - 6)
            out_rows.append(bytes(r))
        for y in range(split + period, h):
            out_rows.append(rows[y])

        new_h = len(out_rows)
        scanlines = b"".join([b"\x00" + row for row in out_rows])
        idat = zlib.compress(scanlines, 1)

        def _chunk(tag, cdata):
            return struct.pack("!I", len(cdata)) + tag + cdata + struct.pack("!I", zlib.crc32(tag + cdata) & 0xffffffff)

        ihdr = struct.pack("!IIBBBBB", w, new_h, 8, 6, 0, 0, 0)
        return b"\x89PNG\r\n\x1a\n" + _chunk("IHDR", ihdr) + _chunk("IDAT", idat) + _chunk("IEND", b"")

    class _MasAiMemoryPngImage(renpy.display.im.ImageBase):
        """In-memory PNG displayable compatible with Ren'Py 6.99 (mirrors ZipFileImage)."""
        def __init__(self, png_bytes, filename, **properties):
            super(_MasAiMemoryPngImage, self).__init__(filename, len(png_bytes), **properties)
            self.png_bytes = png_bytes
            self.filename = filename

        def get_hash(self):
            return hash(self.identity)

        def load(self):
            return renpy.display.pgrender.load_image(cStringIO.StringIO(self.png_bytes), self.filename)

        def predict_files(self):
            return []

    def _mas_ai_get_expanded_textbox(is_dark):
        """Returns cached authentic 816x428 MAS textbox displayable built from local gui/textbox[_d].png."""
        key = bool(is_dark)
        cache = _em_vin_expanded_tex_cache()
        cached = cache.get(key)
        if cached is not None:
            return cached
        rel_path = "gui/textbox_d.png" if key else "gui/textbox.png"
        cache_name = "_mas_ai_textbox_exp_d.png" if key else "_mas_ai_textbox_exp.png"
        try:
            f = renpy.loader.load(rel_path)
            try:
                src_bytes = f.read()
            finally:
                f.close()
            out_bytes = _mas_ai_extend_textbox_png(src_bytes, extra_periods=6)
            if out_bytes:
                disp = _MasAiMemoryPngImage(out_bytes, cache_name)
                cache[key] = disp
                return disp
        except Exception:
            pass
        fallback = Solid("#381224e6" if key else "#ffb4d6e8")
        cache[key] = fallback
        return fallback

    _MAS_AI_MORPH_DURATION = 0.24

    def _mas_ai_morph_current_height(target_h, from_h, to_h, t0, now_ts, duration=_MAS_AI_MORPH_DURATION):
        """Returns (cur_h, is_animating) using cubic ease-out height interpolation."""
        if t0 > 0.0 and to_h == target_h and from_h != to_h and duration > 0.0:
            elapsed = now_ts - t0
            if elapsed < duration:
                p = elapsed / float(duration)
                if p < 0.0:
                    p = 0.0
                elif p > 1.0:
                    p = 1.0
                ease = 1.0 - ((1.0 - p) ** 3)
                cur_h = int(round(from_h + (to_h - from_h) * ease))
                if cur_h < 146:
                    cur_h = 146
                elif cur_h > 428:
                    cur_h = 428
                return cur_h, True
        return target_h, False

    class _MasAiMorphBox(renpy.display.layout.Container):
        """Smoothly morphs MAS reply frame height between 146px and 428px without stretching dots."""
        def __init__(self, child, target_h, compact_tex, exp_tex, **properties):
            super(_MasAiMorphBox, self).__init__(**properties)
            self.add(child)
            self.target_h = int(target_h)
            self.compact_tex = renpy.easy.displayable(compact_tex)
            self.exp_tex = renpy.easy.displayable(exp_tex) if exp_tex is not None else self.compact_tex

        def visit(self):
            return [self.child, self.compact_tex, self.exp_tex]

        def render(self, width, height, st, at):
            t0 = float(getattr(store, "_mas_ai_morph_t0", 0.0) or 0.0)
            from_h = int(getattr(store, "_mas_ai_morph_from_h", self.target_h) or self.target_h)
            to_h = int(getattr(store, "_mas_ai_morph_to_h", self.target_h) or self.target_h)
            cur_h, animating = _mas_ai_morph_current_height(
                self.target_h, from_h, to_h, t0, time.time(), _MAS_AI_MORPH_DURATION
            )

            cr = renpy.display.render.render(self.child, width, self.target_h, st, at)
            cw = int(cr.width) if cr.width > 0 else 816
            ch = int(cr.height) if cr.height > 0 else self.target_h
            self.offsets = [(0, 0)]

            if not animating or cr.width <= 0 or cr.height <= 0:
                bg_disp = self.exp_tex if self.target_h > 146 else self.compact_tex
                bg_r = renpy.display.render.render(bg_disp, cw, self.target_h, st, at)
                rv = renpy.display.render.Render(cw, ch)
                rv.blit(bg_r, (0, 0), focus=False, main=False)
                rv.blit(cr, (0, 0))
                return rv

            renpy.display.render.redraw(self, 0)
            rv = renpy.display.render.Render(cw, cur_h)

            bg_r = renpy.display.render.render(self.exp_tex, cw, 428, st, at)
            bw = int(bg_r.width) if bg_r.width > 0 else cw
            bh = int(bg_r.height) if bg_r.height > 0 else 428
            bot_bg_h = min(40, max(1, cur_h // 2), bh)
            top_bg_h = cur_h - bot_bg_h
            if top_bg_h > 0 and top_bg_h <= bh:
                rv.blit(bg_r.subsurface((0, 0, bw, top_bg_h)), (0, 0), focus=False, main=False)
            if bot_bg_h > 0 and bh >= bot_bg_h:
                rv.blit(bg_r.subsurface((0, bh - bot_bg_h, bw, bot_bg_h)), (0, cur_h - bot_bg_h), focus=False, main=False)

            btn_h = min(42, ch, cur_h)
            top_fg_h = min(max(0, ch - btn_h), max(0, cur_h - btn_h))
            if top_fg_h > 0 and top_fg_h <= cr.height:
                rv.blit(cr.subsurface((0, 0, int(cr.width), top_fg_h)), (0, 0))
            if btn_h > 0 and btn_h <= cr.height:
                rv.blit(cr.subsurface((0, int(cr.height) - btn_h, int(cr.width), btn_h)), (0, cur_h - btn_h))
            return rv

    class _MasAiMorphFactory(object):
        """SL2 `at` wrapper factory so height morph preserves Input focus and state."""
        def __init__(self, target_h, is_dark, compact_tex, exp_tex):
            self.target_h = int(target_h)
            self.is_dark = bool(is_dark)
            self.compact_tex = compact_tex
            self.exp_tex = exp_tex

        def __eq__(self, other):
            return (
                isinstance(other, _MasAiMorphFactory)
                and self.target_h == other.target_h
                and self.is_dark == other.is_dark
            )

        def __ne__(self, other):
            return not self.__eq__(other)

        def __call__(self, child):
            return _MasAiMorphBox(child, self.target_h, self.compact_tex, self.exp_tex)

    def _mas_ai_make_morph_tr(target_h, is_dark, compact_tex, exp_tex):
        if exp_tex is None:
            exp_tex = _mas_ai_get_expanded_textbox(is_dark)
        return _MasAiMorphFactory(target_h, is_dark, compact_tex, exp_tex)

    def mas_ai_is_dark_theme():
        mg = getattr(store, "mas_globals", None)
        if mg is not None and getattr(mg, "dark_mode", None) is not None:
            return bool(mg.dark_mode)
        return bool(getattr(persistent, "_mas_dark_mode_enabled", False))

    def mas_ai_reply_box_theme(expanded=False, has_quote=False, has_voice_bar=False):
        is_dark = mas_ai_is_dark_theme()
        # В компактном виде: нативный 816x146; в развёрнутом: бесшовный 816x428 в стиле MAS.
        box_h = 428 if expanded else 146
        vp_h = 376 if expanded else 94
        expanded_bg = _mas_ai_get_expanded_textbox(is_dark) if expanded else None
        if is_dark:
            return {
                "is_dark": True,
                "bg_tex": "gui/textbox_d.png",
                "hdr_tex": "gui/namebox_d.png",
                "border_tex": "mod_assets/frames/trans_pink2pxborder100_d.png",
                "expanded_bg": expanded_bg,
                "field_bg": "#14050d5c",
                "vbar_style": "vscrollbar_dark",
                "box_h": box_h,
                "vp_h": vp_h,
                "txt_col": "#ffffff",
                "prompt_col": "#ffd9e8",
                "quote_col": "#ffe6f0",
                "status_col": "#ffd9e8",
                "btn_text_style": "mas_ai_reply_btn_text_dark",
            }
        return {
            "is_dark": False,
            "bg_tex": "gui/textbox.png",
            "hdr_tex": "gui/namebox.png",
            "border_tex": "mod_assets/frames/trans_pink2pxborder100.png",
            "expanded_bg": expanded_bg,
            "field_bg": "#ffffff4a",
            "vbar_style": "vscrollbar",
            "box_h": box_h,
            "vp_h": vp_h,
            "txt_col": "#ffffff",
            "prompt_col": "#552222",
            "quote_col": "#552222",
            "status_col": "#6b1b42",
            "btn_text_style": "mas_ai_reply_btn_text",
        }

    def _mas_ai_input_counter_dd(st, at):
        txt = getattr(store, "_mas_ai_live_input_text", u"") or u""
        max_len = int(getattr(store, "_mas_ai_input_max_len", 2000) or 2000)
        cur_len = len(txt)
        is_dark = mas_ai_is_dark_theme()
        if cur_len >= int(max_len * 0.98):
            col = "#ff6b8b"
        elif cur_len > int(max_len * 0.85):
            col = "#ffd166"
        else:
            col = "#ffd9e8" if is_dark else "#fff0f5"
        label = u"{} / {}".format(cur_len, max_len)
        if getattr(store, "_mas_ai_select_all", False):
            label = em_t(u"vin.select_all", u"[выделено всё] ") + label
        return Text(
            label,
            font=gui.default_font,
            size=16,
            color=col,
            outlines=[(1, "#000000aa", 0, 0)],
            layout="nobreak",
            substitute=False,
        ), 0.25

    def mas_ai_input_action_submit():
        mas_ai_voice_cancel_if_recording()
        store._mas_ai_select_all = False
        store._mas_ai_session_draft = u""
        store._mas_ai_quick_replies = []
        txt = getattr(store, "_mas_ai_live_input_text", u"") or u""
        if not txt.strip():
            if getattr(store, "_mas_ai_pending_drop", None) or getattr(store, "_mas_ai_drop_uploading", False):
                renpy.end_interaction(em_t(u"pro.file_default_msg", u"Посмотри, пожалуйста, этот файл."))
                return
            renpy.end_interaction(u"")
            return
        renpy.end_interaction(txt)

    def mas_ai_input_action_quick_reply(reply_text):
        mas_ai_voice_cancel_if_recording()
        store._mas_ai_select_all = False
        store._mas_ai_session_draft = u""
        store._mas_ai_quick_replies = []
        renpy.end_interaction(reply_text)

    def mas_ai_input_action_cancel(return_val="nevermind"):
        mas_ai_voice_cancel_if_recording()
        persistent._mas_ai_voice_auto_send = False
        store._mas_ai_select_all = False
        store._mas_ai_session_draft = u""
        store._mas_ai_live_input_text = u""
        store._mas_ai_quick_replies = []
        store._mas_ai_pending_refresh_text = None
        if hasattr(store, "mas_ai_clear_pending_drop"):
            mas_ai_clear_pending_drop()
        renpy.end_interaction(return_val)

    def mas_ai_input_action_esc():
        mas_ai_voice_cancel_if_recording()
        store._mas_ai_select_all = False
        txt = getattr(store, "_mas_ai_live_input_text", u"") or u""
        if txt.strip():
            store._mas_ai_session_draft = txt
        renpy.end_interaction("__MAS_AI_ESC_CANCEL__")

    def mas_ai_input_action_paste():
        clip_fn = getattr(store, "_mas_ai_get_clipboard_unicode", None)
        apply_fn = getattr(store, "_mas_ai_apply_paste", None)
        clip = clip_fn() if clip_fn else u""
        if not clip:
            try:
                renpy.notify(em_t(u"vin.clipboard_empty", u"Буфер обмена пуст"))
            except Exception:
                pass
            return
        cur = getattr(store, "_mas_ai_live_input_text", u"") or u""
        max_len = int(getattr(store, "_mas_ai_input_max_len", 2000) or 2000)
        push_fn = getattr(store, "_mas_ai_undo_push", None)
        if push_fn and hasattr(store, "_mas_ai_undo_stack"):
            store._mas_ai_undo_last_ts, store._mas_ai_undo_last_kind = push_fn(
                store._mas_ai_undo_stack, cur, len(cur), kind="paste",
                last_ts=getattr(store, "_mas_ai_undo_last_ts", 0.0),
                last_kind=getattr(store, "_mas_ai_undo_last_kind", ""),
            )
        if apply_fn:
            new_txt, _ = apply_fn(
                cur, len(cur), clip, max_len=max_len,
                select_all=bool(getattr(store, "_mas_ai_select_all", False)),
            )
        else:
            new_txt = (cur + clip)[:max_len]
        store._mas_ai_select_all = False
        store._mas_ai_pending_refresh_text = new_txt
        store._mas_ai_input_autoscroll_pending = True
        renpy.end_interaction("__MAS_AI_REFRESH_INPUT__")

    def mas_ai_input_action_clear():
        cur = getattr(store, "_mas_ai_live_input_text", u"") or u""
        push_fn = getattr(store, "_mas_ai_undo_push", None)
        if cur and push_fn and hasattr(store, "_mas_ai_undo_stack"):
            store._mas_ai_undo_last_ts, store._mas_ai_undo_last_kind = push_fn(
                store._mas_ai_undo_stack, cur, len(cur), kind="clear",
                last_ts=getattr(store, "_mas_ai_undo_last_ts", 0.0),
                last_kind=getattr(store, "_mas_ai_undo_last_kind", ""),
            )
        store._mas_ai_select_all = False
        store._mas_ai_session_draft = u""
        store._mas_ai_pending_refresh_text = u""
        renpy.end_interaction("__MAS_AI_REFRESH_INPUT__")

    def mas_ai_input_action_toggle_expand():
        cur_exp = bool(getattr(store, "_mas_ai_input_expanded", False))
        from_h = 428 if cur_exp else 146
        to_h = 146 if cur_exp else 428
        store._mas_ai_morph_from_h = from_h
        store._mas_ai_morph_to_h = to_h
        store._mas_ai_morph_t0 = time.time()
        store._mas_ai_input_expanded = not cur_exp
        store._mas_ai_input_autoscroll_pending = True
        renpy.restart_interaction()

    def mas_ai_input_action_open_history():
        store._mas_ai_pending_refresh_text = getattr(store, "_mas_ai_live_input_text", u"") or u""
        renpy.end_interaction("__MAS_AI_OPEN_HISTORY__")

    def mas_ai_input(prompt, default="", allow=None, exclude="{}", length=None, with_none=None, pixel_width=None, screen="mas_ai_voice_input", screen_kwargs=None):
        """
        Обёртка над mas_input: поддерживает просторный редактор с Undo/вставкой/развёртыванием/историей,
        сохранение черновика по Esc и голосовой ввод с дописыванием к набранному тексту.
        """
        global _mas_ai_voice_status
        cur_default = default if default is not None else u""
        if not isinstance(cur_default, unicode):
            try:
                cur_default = cur_default.decode("utf-8", "ignore")
            except Exception:
                cur_default = unicode(cur_default)
        store._mas_ai_input_max_len = int(length) if length else 2000
        store._mas_ai_live_input_text = cur_default
        store._mas_ai_select_all = False
        store._mas_ai_pending_refresh_text = None
        store._mas_ai_use_instant_win = False
        store._mas_ai_morph_t0 = 0.0
        if hasattr(store, "_mas_ai_undo_stack"):
            store._mas_ai_undo_stack = []

        if bool(getattr(persistent, "_mas_ai_voice_auto_send", False)) and mas_ai_voice_is_supported():
            if (not _mas_ai_voice_recording) and (not _mas_ai_voice_transcribing) and (not cur_default):
                mas_ai_voice_start_recording()
        while True:
            kw = dict(screen_kwargs) if screen_kwargs else {}
            kw["em_default"] = cur_default
            kw["em_length"] = length
            kw["em_allow"] = allow
            kw["em_exclude"] = exclude
            kw["em_pixel_width"] = pixel_width
            store._mas_ai_live_input_text = cur_default
            store._mas_ai_input_autoscroll_pending = True
            inner_with_none = False if with_none is None else with_none
            rv = mas_input(
                prompt,
                default=cur_default,
                allow=allow,
                exclude=exclude,
                length=length,
                with_none=inner_with_none,
                pixel_width=pixel_width,
                screen=screen,
                screen_kwargs=kw,
            )
            if rv == "__MAS_AI_VOICE_DRAFT__":
                store._mas_ai_use_instant_win = True
                live_now = getattr(store, "_mas_ai_live_input_text", u"") or cur_default
                draft = getattr(store, "_mas_ai_voice_draft", u"") or u""
                store._mas_ai_voice_draft = u""
                if draft.strip():
                    if live_now and live_now.strip():
                        combined = live_now.rstrip() + u" " + draft.strip()
                    else:
                        combined = draft.strip()
                    if length:
                        combined = combined[:int(length)]
                    cur_default = combined
                else:
                    cur_default = live_now
                continue
            if rv == "__MAS_AI_REFRESH_INPUT__":
                store._mas_ai_use_instant_win = True
                pending = getattr(store, "_mas_ai_pending_refresh_text", None)
                store._mas_ai_pending_refresh_text = None
                if pending is not None:
                    cur_default = pending
                else:
                    cur_default = getattr(store, "_mas_ai_live_input_text", u"") or u""
                continue
            if rv == "__MAS_AI_OPEN_HISTORY__":
                store._mas_ai_use_instant_win = False
                pending = getattr(store, "_mas_ai_pending_refresh_text", None)
                store._mas_ai_pending_refresh_text = None
                if pending is not None:
                    cur_default = pending
                try:
                    _qm_cb = getattr(store, "_mas_quick_menu_cb", None)
                    if callable(_qm_cb):
                        _qm_cb("history")
                    else:
                        renpy.call_in_new_context("_game_menu", _game_menu_screen="history")
                except Exception:
                    pass
                continue
            store._mas_ai_use_instant_win = False
            store._mas_ai_morph_t0 = 0.0
            if with_none is None:
                try:
                    renpy.pause(0.17)
                except Exception:
                    pass
            if rv == "__MAS_AI_ESC_CANCEL__":
                _mas_ai_voice_status = u""
                store._mas_ai_select_all = False
                return "nevermind"
            _mas_ai_voice_status = u""
            store._mas_ai_select_all = False
            store._mas_ai_session_draft = u""
            return rv

    def mas_ai_voice_toggle_in_input():
        if _mas_ai_voice_transcribing:
            return
        if not _mas_ai_voice_recording:
            mas_ai_voice_start_recording()
            renpy.restart_interaction()
        else:
            mas_ai_voice_stop_and_return()

    def mas_ai_sync_wake_word_async():
        """Sync store.m_name (if set) as Wake-Word to backend in background."""
        def _worker():
            global _mas_ai_last_wake_word_sent
            try:
                m_name = getattr(store, "m_name", None)
                if not m_name:
                    return
                if not isinstance(m_name, unicode):
                    m_name = str(m_name).decode("utf-8", "ignore")
                clean_name = m_name.strip().lower()
                if not clean_name or clean_name == _mas_ai_last_wake_word_sent:
                    return

                base_url = mas_ai_backend_base_url()
                url = base_url.rstrip("/") + "/api/voice/wake-word"
                headers = {"Content-Type": "application/json; charset=utf-8"}
                api_auth = mas_ai_api_authorization(base_url)
                if api_auth:
                    headers["Authorization"] = api_auth
                body = json.dumps({"wake_word": clean_name})
                if requests is not None:
                    r = requests.post(url, data=body, headers=headers, timeout=5.0, allow_redirects=False)
                    try:
                        if r.status_code == 200:
                            _mas_ai_last_wake_word_sent = clean_name
                    finally:
                        r.close()
                elif urllib2 is not None:
                    req = urllib2.Request(url, data=body, headers=headers)
                    h = mas_ai_urlopen_no_redirect(req, timeout=5.0)
                    try:
                        if h.getcode() == 200:
                            _mas_ai_last_wake_word_sent = clean_name
                    finally:
                        h.close()
            except Exception:
                pass

        t = threading.Thread(target=_worker)
        t.daemon = True
        t.start()

    def _mas_ai_inbox_poll_loop():
        while True:
            try:
                voice_on = bool(
                    getattr(persistent, "_em_voice_enabled", False)
                    or getattr(persistent, "_mas_ai_voice_auto_send", False)
                )
                if not voice_on:
                    time.sleep(5.0)
                    continue
                base_url = mas_ai_backend_base_url()
                url = base_url.rstrip("/") + "/api/voice/mas-inbox"
                headers = {"User-Agent": "MAS-MonikaAI/1.0"}
                api_auth = mas_ai_api_authorization(base_url)
                if api_auth:
                    headers["Authorization"] = api_auth
                items = []
                if requests is not None:
                    r = requests.get(url, headers=headers, timeout=4.0, allow_redirects=False)
                    try:
                        if r.status_code == 200:
                            items = r.json().get("items", [])
                    finally:
                        r.close()
                elif urllib2 is not None:
                    req = urllib2.Request(url, headers=headers)
                    h = mas_ai_urlopen_no_redirect(req, timeout=4.0)
                    try:
                        if h.getcode() == 200:
                            items = json.loads(h.read().decode("utf-8", "ignore")).get("items", [])
                    finally:
                        h.close()
                if items:
                    rt = _em_vin_get_rt()
                    if rt is not None:
                        with rt.get_lock("voice_inbox"):
                            q = _em_vin_inbox_queue()
                            for entry in items:
                                if hasattr(entry, "get") and (entry.get("reply") or (entry.get("draft_only") and entry.get("user_text"))):
                                    q.append(entry)
            except Exception:
                pass
            time.sleep(1.5)

    def mas_ai_start_inbox_poller():
        global _mas_ai_inbox_thread_started
        if _mas_ai_inbox_thread_started:
            return
        _mas_ai_inbox_thread_started = True
        t = threading.Thread(target=_mas_ai_inbox_poll_loop)
        t.daemon = True
        t.start()

    def mas_ai_has_inbox_item():
        rt = _em_vin_get_rt()
        if rt is None:
            return False
        with rt.get_lock("voice_inbox"):
            return len(_em_vin_inbox_queue()) > 0

    def mas_ai_pop_inbox_item():
        rt = _em_vin_get_rt()
        if rt is None:
            return None
        with rt.get_lock("voice_inbox"):
            q = _em_vin_inbox_queue()
            if not q:
                return None
            return q.pop(0)

    def mas_ai_has_draft_inbox_item():
        rt = _em_vin_get_rt()
        if rt is None:
            return False
        with rt.get_lock("voice_inbox"):
            for item in _em_vin_inbox_queue():
                if hasattr(item, "get") and (item.get("draft_only") or not item.get("reply")) and item.get("user_text"):
                    return True
            return False

    def mas_ai_pop_draft_inbox_item():
        rt = _em_vin_get_rt()
        if rt is None:
            return None
        with rt.get_lock("voice_inbox"):
            q = _em_vin_inbox_queue()
            for idx, item in enumerate(q):
                if hasattr(item, "get") and (item.get("draft_only") or not item.get("reply")) and item.get("user_text"):
                    return q.pop(idx)
            return None

    def _em_vin_clear_active_input():
        rt = _em_vin_get_rt()
        if rt is not None:
            rt.pop_handle("active_reply_input", None)

    def _em_vin_get_or_create_input(em_default, em_length, em_allow, em_exclude, em_pixel_width, txt_col):
        rt = _em_vin_get_rt()
        is_editable = True
        try:
            is_editable = not renpy.in_fixed_rollback()
        except Exception:
            is_editable = True
        w = rt.get_handle("active_reply_input", None) if rt is not None else None
        if w is None:
            w = store.EmReplyInput(
                default=em_default,
                length=em_length,
                allow=em_allow,
                exclude=em_exclude,
                pixel_width=em_pixel_width,
                editable=is_editable,
                style="mas_ai_reply_input",
                color=txt_col,
            )
            if rt is not None:
                rt.set_handle("active_reply_input", w)
        else:
            try:
                prev_editable = getattr(w, "editable", None)
                prev_color = getattr(w.style, "color", None) if getattr(w, "style", None) is not None else None
                w.editable = is_editable
                if getattr(w, "style", None) is not None:
                    w.style.color = txt_col
                if (prev_editable != is_editable or prev_color != txt_col) and callable(getattr(w, "update_text", None)):
                    w.update_text(getattr(w, "content", u""), is_editable)
            except Exception:
                pass
        return w

init 999 python:
    mas_ai_start_inbox_poller()
    mas_ai_sync_wake_word_async()


label _mas_ai_show_history_ctx:
    call _enter_game_menu
    call screen history
    return


init -1 style mas_ai_reply_input is input:
    caret "input_caret"
    font gui.default_font
    size 22
    text_align 0.0
    xalign 0.0
    xcenter None
    outlines [(1, "#00000099", 0, 0)]

init -1 style mas_ai_reply_btn:
    padding (4, 2)
    hover_sound gui.hover_sound
    activate_sound gui.activate_sound

init -1 style mas_ai_reply_btn_text:
    font gui.default_font
    size 15
    idle_color "#552222"
    hover_color "#ffffff"
    selected_color "#991144"
    outlines []

init -1 style mas_ai_reply_btn_text_dark:
    font gui.default_font
    size 15
    idle_color "#ffccdf"
    hover_color "#ffffff"
    selected_color "#ff77b4"
    outlines [(1, "#000000bb", 0, 0)]

transform -1 mas_ai_reply_win_anim:
    on show:
        alpha 0.0
        yoffset 42
        easeout_cubic 0.26 alpha 1.0 yoffset 0
    on hide:
        easein_cubic 0.16 alpha 0.0 yoffset 36

transform -1 mas_ai_reply_win_instant:
    alpha 1.0
    yoffset 0
    on hide:
        easein_cubic 0.16 alpha 0.0 yoffset 36


screen mas_ai_voice_input(prompt, use_return_button=False, return_button_prompt=None, return_button_value="nevermind", em_default=u"", em_length=2000, em_allow=None, em_exclude="{}", em_pixel_width=None):
    on "hide" action Function(store._em_vin_clear_active_input)
    python:
        _expanded = bool(getattr(store, "_mas_ai_input_expanded", False))
        _raw_quote = getattr(store, "_mas_ai_last_monika_quote", u"") or u""
        if len(_raw_quote) > 130:
            _raw_quote = _raw_quote[:127].rstrip() + u"..."
        _has_quote = bool(_raw_quote.strip())
        _has_voice_bar = bool(
            getattr(store, "_mas_ai_voice_recording", False)
            or getattr(store, "_mas_ai_voice_transcribing", False)
            or getattr(store, "_mas_ai_voice_status", u"")
        )
        _th = store.mas_ai_reply_box_theme(expanded=_expanded, has_quote=_has_quote, has_voice_bar=_has_voice_bar)
        _bg_tex = _th["bg_tex"]
        _hdr_tex = _th["hdr_tex"]
        _vp_h = _th["vp_h"]
        _box_h = _th["box_h"]
        _is_dark = _th["is_dark"]
        _txt_col = _th["txt_col"]
        _prompt_col = _th["prompt_col"]
        _quote_col = _th["quote_col"]
        _status_col = _th["status_col"]
        _btn_text_style = _th["btn_text_style"]
        _vbar_style = _th["vbar_style"]
        _ret_label = return_button_prompt if (use_return_button and return_button_prompt is not None) else em_t(u"cancel", u"Отмена")
        _box_bg = _th["expanded_bg"] if (_expanded and _th.get("expanded_bg") is not None) else _bg_tex
        _win_tr = getattr(store, "mas_ai_reply_win_instant" if getattr(store, "_mas_ai_use_instant_win", False) else "mas_ai_reply_win_anim", None)
        _morph_tr = store._mas_ai_make_morph_tr(_box_h, _is_dark, _bg_tex, _th.get("expanded_bg"))

    timer 0.15 repeat True action Function(store.mas_ai_voice_tick, _update_screens=False)
    if hasattr(store, "mas_ai_poll_file_drop_queue"):
        timer 0.35 repeat True action Function(store.mas_ai_poll_file_drop_queue, False, _update_screens=False)
    key "K_ESCAPE" action Function(store.mas_ai_input_action_esc)

    vbox at _win_tr:
        xsize 816
        xalign 0.5
        yalign 0.99
        spacing 3

        # Зона 1: шапка над основным textbox в стиле namebox MAS + счётчик
        frame:
            background Frame(_hdr_tex, 5, 5, 5, 2)
            xsize 816
            xpadding 16
            ypadding 6

            vbox:
                xfill True
                spacing 2
                hbox:
                    xfill True
                    spacing 12
                    text prompt:
                        font gui.default_font
                        size 16
                        color _prompt_col
                        outlines []
                        xmaximum 650
                        xalign 0.0
                    add DynamicDisplayable(store._mas_ai_input_counter_dd):
                        xalign 1.0
                        yalign 0.0

                if _has_quote:
                    text em_t(u"vin.monika_quote", u"Моника: «{quote}»").format(quote=mas_ai_prepare_for_renpy(_raw_quote)):
                        font gui.default_font
                        size 14
                        italic True
                        color _quote_col
                        outlines []
                        xmaximum 780

                if getattr(store, "_mas_ai_voice_recording", False) or getattr(store, "_mas_ai_voice_transcribing", False):
                    frame:
                        xalign 0.5
                        background Solid("#1f0f1acc")
                        xpadding 14
                        ypadding 3
                        add DynamicDisplayable(store._mas_ai_waveform_dd):
                            xalign 0.5

                if getattr(store, "_mas_ai_voice_status", u""):
                    text store._mas_ai_voice_status:
                        font gui.default_font
                        size 14
                        color _status_col
                        outlines []
                        xalign 0.5

                if getattr(store, "_mas_ai_drop_status", u""):
                    hbox:
                        xalign 0.5
                        spacing 8
                        text store._mas_ai_drop_status:
                            font gui.default_font
                            size 14
                            color _status_col
                            outlines []
                        if getattr(store, "_mas_ai_pending_drop", None) and hasattr(store, "mas_ai_clear_pending_drop"):
                            textbutton em_t(u"vin.clear_file", u"Убрать файл"):
                                style "mas_ai_reply_btn"
                                text_style _btn_text_style
                                action Function(store.mas_ai_clear_pending_drop)

                if getattr(store, "_mas_ai_quick_replies", None):
                    hbox:
                        xalign 0.5
                        box_wrap True
                        spacing 6
                        for _qr_opt in store._mas_ai_quick_replies[:3]:
                            textbutton _qr_opt.replace(u"[", u"[[").replace(u"{", u"{{").replace(u"%", u"%%"):
                                style "mas_ai_reply_btn"
                                text_style _btn_text_style
                                action Function(store.mas_ai_input_action_quick_reply, _qr_opt)

        # Зона 2 и 3: аутентичный textbox MAS (816x146 <-> 816x428 с плавным морфом высоты)
        frame at _morph_tr:
            background None
            xsize 816
            ysize _box_h
            xpadding 20
            ypadding 10

            vbox:
                xfill True
                yfill True
                spacing 4

                # Прозрачное поле ввода на всю рабочую ширину (744 px = gui.text_width) + рабочий vbar
                hbox:
                    xfill True
                    ysize _vp_h
                    spacing 4

                    $ _em_input_widget = store._em_vin_get_or_create_input(em_default, em_length, em_allow, em_exclude, em_pixel_width, _txt_col)
                    $ _em_vp_widget = store.EmAutoScrollViewport(child=_em_input_widget, xsize=754, ysize=_vp_h, child_size=(744, None), yadjustment=store._mas_ai_input_yadj, mousewheel=True, draggable=True)
                    add _em_vp_widget

                    vbar adjustment store._mas_ai_input_yadj:
                        ysize _vp_h
                        style _vbar_style

                # Нижний ряд кнопок строго в 1 строку (не переносится за край 816x146)
                hbox:
                    xalign 0.5
                    spacing 4

                    textbutton em_t(u"ui.input_send", u"Отправить"):
                        style "mas_ai_reply_btn"
                        text_style _btn_text_style
                        action Function(store.mas_ai_input_action_submit)

                    textbutton _ret_label:
                        style "mas_ai_reply_btn"
                        text_style _btn_text_style
                        action Function(store.mas_ai_input_action_cancel, return_button_value)

                    textbutton em_t(u"ui.input_paste", u"Вставить"):
                        style "mas_ai_reply_btn"
                        text_style _btn_text_style
                        action Function(store.mas_ai_input_action_paste)

                    textbutton em_t(u"ui.input_clear", u"Очистить"):
                        style "mas_ai_reply_btn"
                        text_style _btn_text_style
                        action Function(store.mas_ai_input_action_clear)

                    if hasattr(store, "mas_ai_voice_toggle_in_input"):
                        textbutton (em_t(u"vin.btn_wait", u"Ждите...") if getattr(store, "_mas_ai_voice_transcribing", False) else (em_t(u"vin.btn_stop", u"Стоп") if getattr(store, "_mas_ai_voice_recording", False) else em_t(u"vin.btn_voice", u"Голос"))):
                            style "mas_ai_reply_btn"
                            text_style _btn_text_style
                            selected bool(getattr(store, "_mas_ai_voice_recording", False))
                            action Function(store.mas_ai_voice_toggle_in_input)

                    if hasattr(store, "mas_ai_toggle_voice_call_mode") and mas_ai_voice_is_supported():
                        textbutton (em_t(u"vin.btn_call_on", u"Звонок+") if getattr(persistent, "_mas_ai_voice_auto_send", False) else em_t(u"vin.btn_call", u"Звонок")):
                            style "mas_ai_reply_btn"
                            text_style _btn_text_style
                            selected bool(getattr(persistent, "_mas_ai_voice_auto_send", False))
                            action Function(store.mas_ai_toggle_voice_call_mode)

                    textbutton (em_t(u"ui.input_collapse", u"Свернуть") if _expanded else em_t(u"ui.input_expand", u"Развернуть")):
                        style "mas_ai_reply_btn"
                        text_style _btn_text_style
                        action Function(store.mas_ai_input_action_toggle_expand)

                    textbutton em_t(u"vin.btn_history", u"История"):
                        style "mas_ai_reply_btn"
                        text_style _btn_text_style
                        action Function(store.mas_ai_input_action_open_history)

                    if hasattr(store, "mas_ai_pick_and_upload_file"):
                        textbutton em_t(u"vin.btn_file", u"Файл"):
                            style "mas_ai_reply_btn"
                            text_style _btn_text_style
                            action Function(store.mas_ai_pick_and_upload_file)


label monika_ai_voice_inbox_event:
    python:
        _vin_entry = mas_ai_pop_inbox_item()
    if not _vin_entry:
        return
    if hasattr(store, "mas_ai_set_dialogue_active"):
        $ store.mas_ai_set_dialogue_active(True, source="player")
    python:
        _vin_user = _vin_entry.get("user_text", u"")
        _vin_reply = _vin_entry.get("reply", u"")
        _vin_draft = bool(_vin_entry.get("draft_only", False)) or (not _vin_reply)
        _vin_exp = _vin_entry.get("expression", "1eua")
        _vin_segs = _vin_entry.get("segments", [])
    if _vin_draft and _vin_user:
        $ persistent._mas_ai_failed_draft = _vin_user
        jump monika_ai_spaceroom_chat
    python:
        if _vin_user:
            mas_ai_display_player_reply(_vin_user)
        _vin_boxes = mas_ai_flatten_dialogue_boxes(_vin_segs, fallback_text=_vin_reply, fallback_exp=_vin_exp)
        mas_ai_speak_boxes(_vin_boxes)
    if getattr(store, "_mas_ai_interrupt_speech", False):
        $ store._mas_ai_interrupt_speech = False
        jump monika_ai_spaceroom_chat
    if hasattr(store, "mas_ai_set_dialogue_active"):
        $ store.mas_ai_set_dialogue_active(False)
    return
