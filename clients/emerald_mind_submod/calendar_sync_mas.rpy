# -*- coding: utf-8 -*-
# Project Emerald Mind - 2-Way Native MAS db.mcal Calendar Sync (MAS 0.12.18/0.12.20)
# Strictly Python 2.7.10 / Ren'Py 6.99 compatible (UTF-8 without BOM).

default persistent._em_write_mas_mcal = False
default persistent._em_cal_day_details = {}

init 1015 python:
    import datetime as _emcal_dt
    import json as _emcal_json
    import os as _emcal_os
    import shutil as _emcal_shutil
    import threading as _emcal_th

    try:
        import em_runtime as _emcal_rt
    except ImportError:
        _emcal_rt = None

    def _em_cal_get_rt():
        global _emcal_rt
        if _emcal_rt is None:
            try:
                import em_runtime as _emcal_rt
            except ImportError:
                return None
        return _emcal_rt

    def _em_cal_collect_calendar_snapshot():
        """Read-only collector for persistent._mas_player_bday, first_session, mas_calendar, _mas_evl_last_seen."""
        seen_today = []
        today = _emcal_dt.date.today()
        evl_map = getattr(persistent, "_mas_evl_last_seen", None)
        if hasattr(evl_map, "get"):
            for ev_id, dt_val in list(evl_map.items())[:80]:
                try:
                    d_only = dt_val.date() if hasattr(dt_val, "date") else dt_val
                    if d_only == today:
                        seen_today.append(em_to_unicode(ev_id))
                except Exception:
                    pass

        player_bday = None
        pb = getattr(persistent, "_mas_player_bday", None)
        if pb is not None:
            try:
                player_bday = pb.isoformat()
            except Exception:
                player_bday = em_to_unicode(pb)

        cal_entries = []
        cal_obj = getattr(store, "mas_calendar", None)
        db_map = getattr(cal_obj, "calendar_database", None) if cal_obj is not None else None
        if hasattr(db_map, "get"):
            for m_key, days_map in list(db_map.items()):
                if not hasattr(days_map, "get"):
                    continue
                for d_key, evs in list(days_map.items()):
                    if hasattr(evs, "get"):
                        for k, _v in list(evs.items()):
                            if not em_to_unicode(k).startswith(u"em_cal_"):
                                cal_entries.append({
                                    "month": m_key,
                                    "day": d_key,
                                    "key": em_to_unicode(k),
                                })

        sessions_map = getattr(persistent, "sessions", None)
        first_sess = em_to_unicode(sessions_map.get("first_session", "") or "") if hasattr(sessions_map, "get") else None
        return {
            "mas_native_event_seen": bool(seen_today),
            "seen_events_today": seen_today[:20],
            "player_bday": player_bday,
            "first_session": first_sess,
            "calendar_entries": cal_entries[:40],
        }

    def em_cal_send_heartbeat(focused=True):
        """Send MAS -> Backend calendar snapshot via /api/proactive/mas-heartbeat."""
        try:
            snap = _em_cal_collect_calendar_snapshot()
            code, data = em_http_request(
                "POST",
                "/api/proactive/mas-heartbeat",
                {"running": True, "focused": bool(focused), "calendar_snapshot": snap},
                timeout=4.0,
            )
            return data if 200 <= code < 300 else None
        except Exception:
            return None

    def _em_cal_plural_events(cnt):
        n = abs(int(cnt))
        if 11 <= (n % 100) <= 14:
            word = em_t(u"cal.ev_many", u"событий")
        elif n % 10 == 1:
            word = em_t(u"cal.ev_one", u"событие")
        elif n % 10 in (2, 3, 4):
            word = em_t(u"cal.ev_few", u"события")
        else:
            word = em_t(u"cal.ev_many", u"событий")
        if em_get_language() == u"zh":
            return u"{0}{1}".format(n, word)
        return u"{0} {1}".format(n, word)

    def _em_cal_make_detail_line(item):
        label = em_to_unicode(item.get("label") or em_t(u"cal.default_event", u"Событие")).replace(u"[", u"(").replace(u"]", u")")
        t_rng = em_to_unicode(item.get("time_range") or u"").strip()
        if t_rng:
            return u"{0}  {1}".format(t_rng, label)
        return label

    def _em_cal_atomic_save_db(cal_obj):
        """Atomically write db.mcal via db.mcal.tmp + flush/fsync + backup + replace on main thread."""
        savedir = getattr(config, "savedir", None)
        encoder = getattr(store, "CustomEncoder", None)
        if not savedir or encoder is None:
            return False
        mcal_path = _emcal_os.path.join(savedir, "db.mcal")
        tmp_path = _emcal_os.path.join(savedir, "db.mcal.tmp")
        bak_path = mcal_path + ".bak"
        try:
            if _emcal_os.path.isfile(mcal_path):
                _emcal_shutil.copy2(mcal_path, bak_path)
            raw = _emcal_json.dumps(cal_obj.calendar_database, cls=encoder)
            if isinstance(raw, unicode):
                raw = raw.encode("utf-8")
            with open(tmp_path, "wb") as fh:
                fh.write(raw)
                fh.flush()
                try:
                    _emcal_os.fsync(fh.fileno())
                except Exception:
                    pass
            try:
                if _emcal_os.path.isfile(mcal_path):
                    _emcal_os.remove(mcal_path)
                _emcal_os.rename(tmp_path, mcal_path)
            except Exception:
                _emcal_shutil.copy2(tmp_path, mcal_path)
                try:
                    _emcal_os.remove(tmp_path)
                except Exception:
                    pass
            return True
        except Exception as save_err:
            try:
                store.mas_submod_utils.submod_log.warning("em_cal atomic db.mcal save failed: {0}".format(save_err))
            except Exception:
                pass
            return False

    def em_cal_fetch_calendar_sync():
        """Worker-safe HTTP fetch of calendar sync payload (no store/persistent/db.mcal mutations)."""
        code, data = em_http_request("GET", "/api/proactive/calendar/mas-sync", timeout=4.0)
        if not (200 <= code < 300) or not hasattr(data, "get") or not data.get("enabled"):
            return None
        return data

    def _em_cal_apply_fetched_data_main(data):
        """Main-thread-only application of fetched calendar sync data to mas_calendar and db.mcal."""
        try:
            _em_cal_install_calendar_popup_hook()
        except Exception:
            pass
        if not bool(getattr(persistent, "_em_write_mas_mcal", False)):
            return {"status": "opt_in_disabled"}
        if not hasattr(data, "get") or not data.get("enabled"):
            return {"status": "backend_disabled"}

        cal_obj = getattr(store, "mas_calendar", None)
        if cal_obj is None or not hasattr(getattr(cal_obj, "calendar_database", None), "get"):
            return {"status": "no_mas_calendar"}

        # Mandatory db.mcal.bak backup before mutating native calendar database
        try:
            savedir = getattr(config, "savedir", None)
            if savedir:
                mcal_path = _emcal_os.path.join(savedir, "db.mcal")
                if _emcal_os.path.isfile(mcal_path):
                    _emcal_shutil.copy2(mcal_path, mcal_path + ".bak")
        except Exception:
            return {"status": "backup_failed"}

        db_map = cal_obj.calendar_database
        removed = 0
        for m_key in list(db_map.keys()):
            days_map = db_map.get(m_key)
            if not hasattr(days_map, "get"):
                continue
            for d_key in list(days_map.keys()):
                evs = days_map.get(d_key)
                if not hasattr(evs, "get"):
                    continue
                for k in list(evs.keys()):
                    if em_to_unicode(k).startswith(u"em_cal_"):
                        del evs[k]
                        removed += 1

        grouped = {}
        details_store = {}
        for item in (data.get("events") or []):
            if not hasattr(item, "get"):
                continue
            try:
                m = int(item["month"])
                d = int(item["day"])
                raw_y = item.get("year_param")
                if raw_y is None:
                    y_list = []
                elif hasattr(raw_y, "__iter__") and not isinstance(raw_y, basestring) and not hasattr(raw_y, "get"):
                    y_list = [int(v) for v in list(raw_y)]
                else:
                    y_list = [int(raw_y)]
                g_key = (tuple(y_list), m, d)
                if g_key not in grouped:
                    grouped[g_key] = {"y_list": y_list, "items": []}
                grouped[g_key]["items"].append(item)
            except Exception as ev_err:
                try:
                    store.mas_submod_utils.submod_log.warning("em_cal_apply_calendar_sync parse failed: {0}".format(ev_err))
                except Exception:
                    pass

        added = 0
        add_fn = getattr(cal_obj, "addRepeatable", None) or getattr(cal_obj, "_addRepeatable_md", None)
        if add_fn is None:
            return {"status": "no_add_repeatable"}

        for g_key, g_val in grouped.items():
            try:
                _ytup, m, d = g_key
                y_list = g_val["y_list"]
                items = g_val["items"]
                items.sort(key=lambda it: (0 if em_to_unicode(it.get("time_range") or u"").strip() else 1, em_to_unicode(it.get("time_range") or u"")))
                summary_lbl = _em_cal_plural_events(len(items))
                if y_list:
                    d_key_str = "{0:04d}-{1:02d}-{2:02d}".format(y_list[0], m, d)
                    sum_id = "em_cal_sum_{0:04d}_{1:02d}_{2:02d}".format(y_list[0], m, d)
                else:
                    d_key_str = "*-{0:02d}-{1:02d}".format(m, d)
                    sum_id = "em_cal_sum_all_{0:02d}_{1:02d}".format(m, d)
                details_store[d_key_str] = [_em_cal_make_detail_line(it) for it in items]
                add_fn(sum_id, summary_lbl, m, d, y_list)
                added += 1
            except Exception as grp_err:
                try:
                    store.mas_submod_utils.submod_log.warning("em_cal_apply_calendar_sync group failed: {0}".format(grp_err))
                except Exception:
                    pass

        persistent._em_cal_day_details = details_store
        try:
            renpy.save_persistent()
        except Exception:
            pass

        if removed or added:
            _em_cal_atomic_save_db(cal_obj)
        return {"status": "synced", "removed": removed, "added": added, "detail_days": len(details_store)}

    def em_cal_apply_calendar_sync():
        """Main-thread opt-in Backend -> MAS db.mcal sync."""
        if not bool(getattr(persistent, "_em_write_mas_mcal", False)):
            return {"status": "opt_in_disabled"}
        data = em_cal_fetch_calendar_sync()
        if data is None:
            return {"status": "backend_disabled"}
        return _em_cal_apply_fetched_data_main(data)

    @store.mas_submod_utils.functionplugin("ch30_loop", priority=-140)
    def _em_cal_drain_pending_main():
        rt = _em_cal_get_rt()
        if rt is None:
            return
        pending = rt.pop_handle("cal_pending_sync_data", None)
        if pending is not None:
            try:
                _em_cal_apply_fetched_data_main(pending)
            except Exception:
                pass

    def _em_cal_lookup_day_details(year, month, day):
        dmap = getattr(persistent, "_em_cal_day_details", None)
        if not hasattr(dmap, "get"):
            return []
        lines = []
        exact_k = "{0:04d}-{1:02d}-{2:02d}".format(int(year), int(month), int(day))
        wild_k = "*-{0:02d}-{1:02d}".format(int(month), int(day))
        for k in (exact_k, wild_k):
            vals = dmap.get(k)
            if hasattr(vals, "__iter__") and not isinstance(vals, basestring) and not hasattr(vals, "get"):
                for ln in list(vals):
                    lines.append(em_to_unicode(ln))
        return lines

    def _em_cal_install_calendar_popup_hook():
        cal_cls = getattr(store, "MASCalendar", None)
        if cal_cls is None or getattr(cal_cls, "_em_cal_hooked", False):
            return
        orig_setup = getattr(cal_cls, "_setupDayButtons", None)
        if not callable(orig_setup):
            return

        def _em_cal_setup_day_buttons(self):
            orig_setup(self)
            try:
                if getattr(self, "can_select_date", False):
                    return
                cal_mod = getattr(store, "mas_calendar", None)
                min_y = int(getattr(cal_mod, "MIN_GLITCH_YEAR", 1900))
                max_y = int(getattr(cal_mod, "MAX_GLITCH_YEAR", 3000))
                sel_year = int(getattr(self, "selected_year", 0) or 0)
                if not (min_y < sel_year < max_y):
                    return
                dates_list = getattr(self, "dates", None) or []
                btns_list = getattr(self, "day_buttons", None) or []
                events_month = self.database.get(self.selected_month) if hasattr(getattr(self, "database", None), "get") else None
                for idx in range(min(len(dates_list), len(btns_list))):
                    c_date = dates_list[idx]
                    if c_date is None or getattr(c_date, "month", None) != self.selected_month:
                        continue
                    extra_lines = _em_cal_lookup_day_details(sel_year, c_date.month, c_date.day)
                    if not extra_lines:
                        continue
                    combined = []
                    if hasattr(events_month, "get"):
                        day_evs = events_month.get(c_date.day)
                        if hasattr(day_evs, "get"):
                            for ek, ev in list(day_evs.items()):
                                if em_to_unicode(ek).startswith(u"em_cal_"):
                                    continue
                                if ev and len(ev) >= 1:
                                    if ev[0] == store.mas_calendar.CAL_TYPE_EV:
                                        try:
                                            ev_obj = store.mas_getEV(ek)
                                            if self._isEvInYear(ev_obj, self.selected_year):
                                                combined.append(em_to_unicode(store.mas_getEVCL(ek)))
                                        except Exception:
                                            pass
                                    elif ev[0] == store.mas_calendar.CAL_TYPE_REP and len(ev) >= 3:
                                        if ev[2] is not None and (not ev[2] or self.selected_year in ev[2]):
                                            combined.append(em_to_unicode(ev[1]))
                    for ln in extra_lines:
                        combined.append(ln)
                    if combined:
                        btn = btns_list[idx]
                        btn.return_value = combined
                        if callable(getattr(btn, "enable", None)):
                            btn.enable()
                        else:
                            btn.disabled = False
            except Exception as hk_err:
                try:
                    store.mas_submod_utils.submod_log.warning("em_cal calendar popup hook failed: {0}".format(hk_err))
                except Exception:
                    pass

        cal_cls._setupDayButtons = _em_cal_setup_day_buttons
        cal_cls._em_cal_hooked = True

    try:
        _em_cal_install_calendar_popup_hook()
    except Exception:
        pass

    _em_cal_sync_busy = False

    def em_cal_toggle_mas_calendar_sync():
        global _em_cal_sync_busy
        new_val = not bool(getattr(persistent, "_em_write_mas_mcal", False))
        persistent._em_write_mas_mcal = new_val
        try:
            renpy.save_persistent()
        except Exception:
            pass
        if _em_cal_sync_busy:
            return
        _em_cal_sync_busy = True

        def _sync_worker():
            rt = _em_cal_get_rt()
            try:
                em_http_request(
                    "POST",
                    "/api/proactive/calendar/mas-sync-settings",
                    {"enabled": new_val},
                    timeout=4.0,
                )
                if new_val:
                    fetched = em_cal_fetch_calendar_sync()
                    if fetched is not None and rt is not None:
                        rt.set_handle("cal_pending_sync_data", fetched)
            except Exception:
                pass
            finally:
                if rt is not None:
                    rt.enqueue_main("set_store", {"_em_cal_sync_busy": False})

        t = _emcal_th.Thread(target=_sync_worker)
        t.daemon = True
        t.start()

    def _em_cal_on_ch30_preloop():
        global _em_cal_sync_busy
        if _em_cal_sync_busy:
            return
        _em_cal_sync_busy = True
        write_enabled = bool(getattr(persistent, "_em_write_mas_mcal", False))
        snap = _em_cal_collect_calendar_snapshot()

        def _boot_worker():
            rt = _em_cal_get_rt()
            try:
                em_http_request(
                    "POST",
                    "/api/proactive/mas-heartbeat",
                    {"running": True, "focused": True, "calendar_snapshot": snap},
                    timeout=4.0,
                )
                if write_enabled:
                    fetched = em_cal_fetch_calendar_sync()
                    if fetched is not None and rt is not None:
                        rt.set_handle("cal_pending_sync_data", fetched)
            except Exception:
                pass
            finally:
                if rt is not None:
                    rt.enqueue_main("set_store", {"_em_cal_sync_busy": False})

        t = _emcal_th.Thread(target=_boot_worker)
        t.daemon = True
        t.start()

    try:
        store.mas_submod_utils.registerFunction("ch30_preloop", _em_cal_on_ch30_preloop)
    except Exception:
        pass

init 5 python:
    try:
        addEvent(
            Event(
                persistent.event_database,
                eventlabel="em_calendar_sync_menu",
                category=[u"Emerald Mind"],
                prompt=em_t(u"cal.topic_prompt", u"Синхронизация календаря (MAS ↔ Emerald Mind)"),
                pool=True,
                unlocked=True
            ),
            restartBlacklist=True
        )
    except Exception:
        pass

label em_calendar_sync_menu:
    $ _em_cal_cur = bool(getattr(persistent, "_em_write_mas_mcal", False))
    $ renpy.show("monika 1eua")
    if _em_cal_cur:
        $ renpy.say(m, em_t(u"cal.status_on", u"Сейчас синхронизация календаря Emerald Mind с календарём MAS включена."))
    else:
        $ renpy.say(m, em_t(u"cal.status_off", u"Сейчас синхронизация календаря Emerald Mind с календарём MAS выключена."))
    python:
        _em_cal_choice = renpy.display_menu([
            (em_t(u"cal.menu_toggle", u"Переключить синхронизацию (сейчас вкл/выкл)"), "toggle"),
            (em_t(u"cal.menu_sync_now", u"Обновить события из Emerald Mind сейчас"), "sync"),
            (em_t(u"cal.menu_back", u"Назад"), "back"),
        ])
    if _em_cal_choice == "toggle":
        $ em_cal_toggle_mas_calendar_sync()
        if persistent._em_write_mas_mcal:
            $ renpy.show("monika 1eub")
            $ renpy.say(m, em_t(u"cal.toggled_on", u"Включила синхронизацию календаря в MAS! Создаю бэкап db.mcal.bak и добавляю события~"))
        else:
            $ renpy.show("monika 1eua")
            $ renpy.say(m, em_t(u"cal.toggled_off", u"Хорошо, остановила синхронизацию календаря в MAS."))
    elif _em_cal_choice == "sync":
        python:
            _cal_write_flag = bool(getattr(persistent, "_em_write_mas_mcal", False))
            _cal_snap = _em_cal_collect_calendar_snapshot()
            def _manual_cal_sync():
                rt = _em_cal_get_rt()
                try:
                    em_http_request(
                        "POST",
                        "/api/proactive/mas-heartbeat",
                        {"running": True, "focused": True, "calendar_snapshot": _cal_snap},
                        timeout=4.0,
                    )
                    if _cal_write_flag:
                        fetched = em_cal_fetch_calendar_sync()
                        if fetched is not None and rt is not None:
                            rt.set_handle("cal_pending_sync_data", fetched)
                except Exception:
                    pass
            _mt = _emcal_th.Thread(target=_manual_cal_sync)
            _mt.daemon = True
            _mt.start()
        $ renpy.show("monika 1eub")
        $ renpy.say(m, em_t(u"cal.syncing_bg", u"Хорошо, синхронизирую календарь в фоне~"))
    return
