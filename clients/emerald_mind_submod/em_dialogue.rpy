# -*- coding: utf-8 -*-
# Project Emerald Mind - Dialogue Boxes, SSE Playback, Silent Mode & Audio LRU Cache
# Strictly Python 2.7.10 / Ren'Py 6.99 compatible (UTF-8 without BOM).

init -4 python:
    import json
    import os
    import re
    import time

    try:
        import em_runtime as _em_dlg_rt
    except ImportError:
        _em_dlg_rt = None

    def _em_dlg_get_rt():
        global _em_dlg_rt
        if _em_dlg_rt is None:
            try:
                import em_runtime as _em_dlg_rt
            except ImportError:
                return None
        return _em_dlg_rt

    def mas_ai_log_action(action, details=None, status="ok"):
        record = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "category": "client", "action": action, "status": status, "details": details if hasattr(details, "get") else {}}
        try:
            raw_line = json.dumps(record, ensure_ascii=False).encode("utf-8")
            store.mas_submod_utils.submod_log.info("[MONIKA_ACTION] {}".format(raw_line))
        except Exception:
            return
        try:
            basedir = getattr(renpy.config, "basedir", None)
            if basedir:
                log_dir = os.path.join(basedir, "log")
                if not os.path.isdir(log_dir):
                    os.makedirs(log_dir)
                rt = _em_dlg_get_rt()
                if rt is not None:
                    with rt.get_lock("action_log"):
                        with open(os.path.join(log_dir, "monika_client_actions.log"), "ab") as fh:
                            fh.write(raw_line + "\n")
                else:
                    with open(os.path.join(log_dir, "monika_client_actions.log"), "ab") as fh:
                        fh.write(raw_line + "\n")
        except Exception:
            pass

    try:
        import em_client_lib as _em_lib
    except ImportError:
        _em_lib = None

    mas_ai_voice_seq = 0
    mas_ai_voice_slot = 0
    store._mas_ai_speaking_boxes_active = False
    store._mas_ai_interrupt_speech = False
    store._em_voice_busy = False
    _em_media_cache = None

    def _em_get_media_cache():
        global _em_media_cache
        if _em_media_cache is not None:
            return _em_media_cache
        gamedir = getattr(renpy.config, "gamedir", None)
        if gamedir:
            cache_dir = os.path.join(gamedir, mas_ai_submod_rel_dir().replace("/", os.sep), "tts_cache")
        else:
            cache_dir = getattr(renpy.config, "savedir", None) or os.getcwd()
        if not os.path.isdir(cache_dir):
            try:
                os.makedirs(cache_dir)
            except Exception:
                pass
        if _em_lib is not None and hasattr(_em_lib, "LruMediaCache"):
            _em_media_cache = _em_lib.LruMediaCache(cache_dir, max_files=20)
        return _em_media_cache

    def _em_escape_percent(text):
        return re.sub(ur"(?<!%)%(?!%)", u"%%", em_to_unicode(text)) if text else u""

    def _em_strip_renpy_tags(raw_text):
        txt = em_to_unicode(raw_text)
        return re.sub(r"\s+", u" ", re.sub(r"\{[^}]*\}", u"", txt)).strip() if txt else u""

    def mas_ai_split_message_chunks(text, max_len=180):
        u_txt = em_to_unicode(text)
        if not u_txt or len(u_txt) <= max_len:
            return [u_txt] if u_txt else []
        raw_sentences = [s.strip() for s in re.findall(ur'.+?(?:(?<=[.!?])(?=[\s\n]|$)|(?<=\n)|$)', u_txt, re.DOTALL) if s.strip()] or [u_txt]
        split_units = []
        for sent in raw_sentences:
            if len(sent) <= max_len:
                split_units.append(sent)
                continue
            clauses = [c.strip() for c in re.findall(ur'.+?(?:(?<=[,;:\u2014\u2013\-])(?=[\s]|$)|$)', sent) if c.strip()] or [sent]
            for cl in clauses:
                if len(cl) <= max_len:
                    split_units.append(cl)
                else:
                    w_sub = u""
                    for w in cl.split(u" "):
                        if not w:
                            continue
                        if w_sub and (len(w_sub) + 1 + len(w) > max_len):
                            split_units.append(w_sub)
                            w_sub = w
                        else:
                            w_sub = (w_sub + u" " + w) if w_sub else w
                    if w_sub:
                        split_units.append(w_sub)
        chunks, current = [], u""
        for unit in split_units:
            unit = unit.strip()
            if not unit:
                continue
            if current and (len(current) + 1 + len(unit) > max_len):
                chunks.append(current)
                current = unit
            else:
                current = (current + u" " + unit) if current else unit
        if current:
            chunks.append(current)
        return chunks or [u_txt]

    def mas_ai_flatten_dialogue_boxes(segments, fallback_text=None, fallback_exp="1eua"):
        if _em_lib is not None and hasattr(_em_lib, "em_split_and_prepare_boxes"):
            boxes = _em_lib.em_split_and_prepare_boxes(
                segments,
                fallback_text=fallback_text,
                fallback_exp=fallback_exp,
                max_len=180,
            )
            if boxes:
                try:
                    store.mas_submod_utils.submod_log.info(
                        "AI flatten ok: {} boxes -> {}".format(
                            len(boxes),
                            [(em_to_unicode(b.get("expression")).encode("ascii", "ignore"), bool(b.get("keep_expression"))) for b in boxes],
                        )
                    )
                except Exception:
                    pass
            return boxes
        boxes = []
        if segments and hasattr(segments, "__iter__") and not isinstance(segments, basestring):
            for seg in segments:
                if not hasattr(seg, "get"):
                    continue
                exp = seg.get("expression") or seg.get("sprite") or fallback_exp
                keep_exp = bool(seg.get("keep_expression", seg.get("keep", False)))
                audio_id, audio_url = seg.get("audio_id"), seg.get("audio_url")
                tts_silent = bool(seg.get("tts_silent", False))
                txt = seg.get("text", u"")
                if txt:
                    for idx, ch in enumerate(mas_ai_split_message_chunks(txt, max_len=180)):
                        safe_ch = mas_ai_prepare_for_renpy(ch)
                        if safe_ch:
                            boxes.append({
                                "expression": exp,
                                "text": safe_ch,
                                "keep_expression": keep_exp if idx == 0 else True,
                                "audio_id": audio_id if idx == 0 else None,
                                "audio_url": audio_url if idx == 0 else None,
                                "tts_silent": tts_silent,
                            })
            if boxes:
                return boxes
        if fallback_text:
            for idx, ch in enumerate(mas_ai_split_message_chunks(fallback_text, max_len=180)):
                safe_ch = mas_ai_prepare_for_renpy(ch)
                if safe_ch:
                    boxes.append({"expression": fallback_exp, "text": safe_ch, "keep_expression": idx > 0, "audio_id": None, "audio_url": None, "tts_silent": False})
        return boxes

    def _em_style_rp_actions(text):
        if not text or u"{i}" not in text:
            return text
        def _wrap(match):
            inner = match.group(1)
            stripped = inner.strip()
            if len(stripped) >= 18 or len(stripped.split()) >= 3:
                return u"{color=#c8d0f0}{i}" + inner + u"{/i}{/color}"
            return u"{i}" + inner + u"{/i}"
        try:
            return re.sub(ur"\{i\}(.*?)\{/i\}", _wrap, text, flags=re.DOTALL)
        except Exception:
            return text

    def mas_ai_drain_main_queue():
        """Main-thread pump: drains queued audio, store, persistent and UI commands. Always returns None."""
        rt = _em_dlg_get_rt()
        if rt is None:
            return None
        items = rt.drain_main(max_items=64)
        if not items:
            return None
        need_restart = False
        for kind, payload in items:
            try:
                if kind == "play_voice" and hasattr(payload, "get"):
                    seq_id = int(payload.get("seq_id") or 0)
                    force = bool(payload.get("force", False))
                    if seq_id == mas_ai_voice_seq and (force or bool(getattr(persistent, "_em_voice_enabled", False))):
                        play_path = payload.get("play_path")
                        abs_path = payload.get("abs_path")
                        last_spoken = getattr(store, "_mas_ai_last_spoken", None)
                        if hasattr(last_spoken, "get"):
                            last_spoken["local_play_path"] = play_path
                            last_spoken["local_abs_path"] = abs_path
                        if play_path:
                            renpy.music.play(play_path, channel="sound", loop=False)
                elif kind == "notif_sound" and hasattr(payload, "get"):
                    spath = payload.get("path")
                    vol = float(payload.get("volume", 0.8))
                    if spath:
                        renpy.sound.set_volume(vol, channel="sound")
                        renpy.sound.play(spath, channel="sound", loop=False)
                elif kind == "voice_status" and hasattr(payload, "get"):
                    if "recording" in payload:
                        store._mas_ai_voice_recording = bool(payload.get("recording"))
                    if "status" in payload:
                        store._mas_ai_voice_status = em_to_unicode(payload.get("status"))
                    need_restart = True
                elif kind == "set_store" and hasattr(payload, "get"):
                    for sk, sv in payload.items():
                        setattr(store, str(sk), sv)
                    need_restart = True
                elif kind == "set_persistent" and hasattr(payload, "get"):
                    for pk, pv in payload.items():
                        setattr(persistent, str(pk), pv)
                elif kind == "notify" and hasattr(payload, "get"):
                    msg = em_to_unicode(payload.get("text"))
                    if msg:
                        renpy.notify(mas_ai_prepare_for_renpy(msg))
                elif kind == "restart_interaction":
                    need_restart = True
            except Exception:
                pass
        if need_restart:
            try:
                renpy.restart_interaction()
            except Exception:
                pass
        return None

    def _em_synthesize_voice_worker(text, emotion, seq_id, slot, audio_id=None, force=False, audio_url=None, voice_enabled_snap=True):
        """Background TTS worker: never touches store/persistent or renpy.music directly."""
        rt = _em_dlg_get_rt()
        try:
            clean_text = em_to_unicode(text).strip()
            if not clean_text and not audio_id and not audio_url:
                return False
            audio_bytes = None
            if audio_url:
                code, data = em_http_request("GET", str(audio_url), timeout=120.0, raw_bytes=True)
                if code == 200 and data:
                    audio_bytes = data
            if not audio_bytes and audio_id:
                code, data = em_http_request("GET", "/api/voice/clip/" + str(audio_id) + "?timeout=180", timeout=185.0, raw_bytes=True)
                if code == 200 and data:
                    audio_bytes = data
            if not audio_bytes and clean_text:
                code, data = em_http_request("POST", "/api/voice/synthesize", {"text": clean_text, "emotion": emotion or "smile", "force": bool(force)}, timeout=65.0, raw_bytes=True)
                if code == 200 and data:
                    audio_bytes = data
            if (not force) and (not voice_enabled_snap):
                return False
            if not audio_bytes or len(audio_bytes) < 12 or audio_bytes[:4] != b"RIFF" or audio_bytes[8:12] != b"WAVE":
                return False

            cache = _em_get_media_cache()
            fname = "monika_tts_{}_{}.wav".format(int(seq_id), int(slot))
            abs_path = cache.put(fname, audio_bytes) if cache is not None else None
            if not abs_path:
                return False
            play_path = (mas_ai_submod_rel_dir().rstrip("/") + "/tts_cache/" + fname) if getattr(renpy.config, "gamedir", None) else abs_path.replace("\\", "/")
            if rt is not None:
                rt.enqueue_main("play_voice", {
                    "seq_id": int(seq_id),
                    "play_path": play_path,
                    "abs_path": abs_path,
                    "force": bool(force),
                }, priority=10)
            return True
        except Exception:
            return False
        finally:
            if rt is not None:
                rt.enqueue_main("set_store", {"_em_voice_busy": False})

    def mas_ai_try_play_voice(text, emotion="smile", audio_id=None, force=False, audio_url=None):
        global mas_ai_voice_seq, mas_ai_voice_slot
        voice_on = bool(getattr(persistent, "_em_voice_enabled", False))
        if (not force) and (not voice_on):
            return False
        if not text and not audio_id and not audio_url:
            return False
        try:
            mas_ai_voice_seq += 1
            mas_ai_voice_slot = (mas_ai_voice_slot + 1) % 20
            store._em_voice_busy = True
            MasAiWorkerThread(
                _em_synthesize_voice_worker,
                args=(text or u"", emotion or "smile", mas_ai_voice_seq, mas_ai_voice_slot, audio_id, bool(force), audio_url, voice_on),
            ).start()
            return True
        except Exception:
            store._em_voice_busy = False
            return False

    def mas_ai_speak_boxes(boxes):
        last_exp = None
        store._mas_ai_speaking_boxes_active = True
        store._mas_ai_interrupt_speech = False
        monika_z = getattr(store, "MAS_MONIKA_Z", 10)
        try:
            for box in (boxes or []):
                mas_ai_drain_main_queue()
                if getattr(store, "_mas_ai_interrupt_speech", False):
                    break
                if hasattr(box, "get"):
                    exp = box.get("expression") or box.get("sprite") or "1eua"
                    txt = box.get("text") or u""
                    keep_exp = bool(box.get("keep_expression", box.get("keep", False)))
                    audio_id, audio_url, tts_silent = box.get("audio_id"), box.get("audio_url"), bool(box.get("tts_silent", False))
                else:
                    exp, txt = box
                    keep_exp, audio_id, audio_url, tts_silent = False, None, None, False
                if not txt:
                    continue
                if exp and ((not keep_exp) and exp != last_exp or last_exp is None):
                    exp_str = em_to_unicode(exp).encode("ascii", "ignore").strip() or "1eua"
                    target_img = "monika " + exp_str
                    try:
                        if not renpy.has_image(target_img):
                            store.mas_submod_utils.submod_log.warning("AI box sprite missing: {} -> fallback 1eua".format(target_img))
                            exp_str = "1eua"
                            target_img = "monika 1eua"
                        renpy.show(target_img, zorder=monika_z)
                        last_exp = exp_str
                        store.mas_submod_utils.submod_log.info("AI box sprite shown: {} (keep={})".format(target_img, keep_exp))
                    except Exception as show_err:
                        try:
                            store.mas_submod_utils.submod_log.warning("AI box sprite failed: {} -> {}".format(target_img, show_err))
                            renpy.show("monika 1eua", zorder=monika_z)
                            last_exp = "1eua"
                        except Exception:
                            pass
                spoken_clean = txt.replace(u"%%", u"%")
                store._mas_ai_last_spoken = {"text": spoken_clean, "emotion": exp, "audio_id": audio_id, "audio_url": audio_url, "local_play_path": None}
                try:
                    own_list = getattr(store, "_mas_ai_own_texts", None)
                    if own_list is None:
                        own_list = []
                        store._mas_ai_own_texts = own_list
                    clean_own = _em_strip_renpy_tags(spoken_clean)
                    if clean_own:
                        store._mas_ai_last_monika_quote = clean_own
                        own_list.append(clean_own)
                        if len(own_list) > 40:
                            del own_list[:-40]
                except Exception:
                    pass
                if not tts_silent:
                    mas_ai_try_play_voice(spoken_clean, emotion=exp, audio_id=audio_id, audio_url=audio_url)
                mas_ai_drain_main_queue()
                renpy.say(m, _em_escape_percent(_em_style_rp_actions(txt)))
                mas_ai_drain_main_queue()
                if getattr(store, "_mas_ai_interrupt_speech", False):
                    break
        finally:
            store._mas_ai_speaking_boxes_active = False

    def mas_ai_speak_segments(segments, fallback_text=None, fallback_exp="1eua"):
        mas_ai_speak_boxes(mas_ai_flatten_dialogue_boxes(segments, fallback_text=fallback_text, fallback_exp=fallback_exp))

    def mas_ai_speak_multiline(text, max_len=180):
        mas_ai_speak_boxes(mas_ai_flatten_dialogue_boxes([], fallback_text=text, fallback_exp="1eua"))

    def mas_ai_display_player_reply(text):
        if not text:
            return
        sayer = getattr(store, "mc", None)
        renpy.say(sayer if sayer is not None else getattr(store, "player", "Player"), mas_ai_escape_text(text))

    def _mas_ai_quick_voice_cb():
        """Force-play TTS for active dialogue line (works in Silent Mode)."""
        active_text = u""
        try:
            hist = getattr(store, "_history_list", None)
            if hist:
                active_text = _em_strip_renpy_tags(getattr(hist[-1], "what", u""))
        except Exception:
            pass
        if not active_text:
            return False
        last_spoken = getattr(store, "_mas_ai_last_spoken", None)
        if hasattr(last_spoken, "get") and _em_strip_renpy_tags(last_spoken.get("text", u"")) == active_text:
            abs_p, play_p = last_spoken.get("local_abs_path"), last_spoken.get("local_play_path")
            if abs_p and play_p and os.path.isfile(abs_p):
                try:
                    renpy.music.play(play_p, channel="sound", loop=False)
                    return True
                except Exception:
                    pass
            return mas_ai_try_play_voice(active_text, emotion=last_spoken.get("emotion") or "smile", audio_id=last_spoken.get("audio_id"), force=True, audio_url=last_spoken.get("audio_url"))
        return mas_ai_try_play_voice(active_text, emotion="smile", force=True)

    def _mas_ai_quick_interrupt_cb():
        global mas_ai_voice_seq
        store._mas_ai_interrupt_speech = True
        mas_ai_voice_seq += 1
        stop_fn = getattr(store, "mas_ai_stop_tts", None)
        if callable(stop_fn):
            try:
                stop_fn()
            except Exception:
                pass
        renpy.end_interaction(True)

    def mas_ai_cycle_tts_prefetch_mode():
        cur = getattr(persistent, "_em_tts_prefetch_mode", "all_blocking")
        nxt = "first_then_bg" if cur == "all_blocking" else "all_blocking"
        em_set_persistent("tts_prefetch_mode", nxt)
        return nxt

    def _em_notify_silent_mode_worker(silent_enabled):
        rt = _em_dlg_get_rt()
        try:
            em_http_request("POST", "/api/voice/silent", {"enabled": bool(silent_enabled)}, timeout=5.0)
        finally:
            if rt is not None:
                rt.enqueue_main("set_store", {"_em_voice_busy": False})

    def mas_ai_toggle_silent_mode():
        global mas_ai_voice_seq
        new_voice = not bool(getattr(persistent, "_em_voice_enabled", False))
        em_set_persistent("voice_enabled", new_voice)
        silent = not new_voice
        mas_ai_log_action("client.voice.silent_toggle", details={"voice_enabled": new_voice, "silent_mode": silent})
        if silent:
            mas_ai_voice_seq += 1
            try:
                renpy.music.stop(channel="sound")
            except Exception:
                pass
        MasAiWorkerThread(_em_notify_silent_mode_worker, args=(silent,)).start()
        try:
            renpy.notify(em_t(u"dlg.voice_on", u"Emerald Mind: Озвучка включена") if new_voice else em_t(u"dlg.voice_off", u"Emerald Mind: Тихий режим включён (Silent Mode)"))
            renpy.restart_interaction()
        except Exception:
            pass
        return new_voice
