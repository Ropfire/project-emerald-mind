# -*- coding: utf-8 -*-
# Project Emerald Mind - Awakening Senses Client Mirror & Cozy Chronicle Menu (MAS 0.12.20)
# Zero popup banners in room; Python 2.7.10 / Ren'Py 6.99 strictly compatible.

default persistent._mas_ai_milestones = {}

init 1020 python:
    import json as _ms_json
    import threading as _ms_th

    try:
        import urllib2 as _ms_u2
    except ImportError:
        _ms_u2 = None

    try:
        import em_runtime as _ms_rt
    except ImportError:
        _ms_rt = None

    def _em_ms_get_rt():
        global _ms_rt
        if _ms_rt is None:
            try:
                import em_runtime as _ms_rt
            except ImportError:
                return None
        return _ms_rt

    def _em_ms_base():
        fn = getattr(store, "mas_ai_backend_base_url", None)
        if fn is not None:
            try:
                return fn().rstrip("/")
            except Exception:
                pass
        return getattr(persistent, "_mas_ai_backend_url", "http://127.0.0.1:23333").rstrip("/")

    def _em_ms_headers():
        base = _em_ms_base()
        hdrs = {"Content-Type": "application/json; charset=utf-8"}
        auth_fn = getattr(store, "mas_ai_api_authorization", None)
        if auth_fn is not None:
            try:
                tok = auth_fn(base)
                if tok:
                    hdrs["Authorization"] = tok
                    return hdrs
            except Exception:
                pass
        tok = getattr(persistent, "_mas_ai_api_token", None)
        if tok:
            hdrs["Authorization"] = "Bearer " + str(tok)
        return hdrs

    def _em_ms_escape_say(val):
        txt = val if isinstance(val, unicode) else unicode(str(val or ""), "utf-8", "ignore")
        return txt.replace(u"[", u"[[").replace(u"{", u"{{").replace(u"%", u"%%")

    def _em_fetch_milestones_raw():
        if _ms_u2 is None:
            return [], {}
        req = _ms_u2.Request(_em_ms_base() + "/api/milestones", headers=_em_ms_headers())
        resp = None
        try:
            open_fn = getattr(store, "mas_ai_urlopen_no_redirect", None)
            resp = open_fn(req, timeout=4) if callable(open_fn) else _ms_u2.urlopen(req, timeout=4)
            data = _ms_json.loads(resp.read().decode("utf-8", "ignore"))
            items = data.get("items") or []
            mirror = {}
            for it in items:
                cid = str(it.get("capability_id") or "")
                st = str(it.get("status") or "locked")
                if cid:
                    mirror[cid] = (st in ("awakened", "legacy_migrated"))
            return items, mirror
        except Exception:
            return [], {}
        finally:
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass

    def em_fetch_milestones(from_worker=False):
        items, mirror = _em_fetch_milestones_raw()
        if mirror or items:
            if from_worker:
                rt = _em_ms_get_rt()
                if rt is not None:
                    rt.enqueue_main("set_persistent", {"_mas_ai_milestones": mirror})
            else:
                persistent._mas_ai_milestones = mirror
        return items

    def em_sync_milestones_async():
        t = _ms_th.Thread(target=em_fetch_milestones, kwargs={"from_worker": True})
        t.daemon = True
        t.start()

init 5 python:
    try:
        addEvent(
            Event(
                persistent.event_database,
                eventlabel="em_milestones_chronicle",
                category=[u"Emerald Mind"],
                prompt=em_t(u"ms.topic_prompt", u"Чувства Моники (Хроника пробуждений)"),
                pool=True,
                unlocked=True
            )
        )
    except Exception:
        pass

label em_milestones_chronicle:
    python:
        _ms_think = getattr(store, "mas_ai_call_with_thinking", None)
        if callable(_ms_think):
            _ms_items, _ms_mirror = _ms_think(_em_fetch_milestones_raw) or ([], {})
            if _ms_mirror or _ms_items:
                persistent._mas_ai_milestones = _ms_mirror
        else:
            _ms_items = em_fetch_milestones(from_worker=False)
        _ms_open = [it for it in (_ms_items or []) if it.get("status") in ("awakened", "legacy_migrated")]
    if not _ms_open:
        $ renpy.show("monika 1eka")
        $ renpy.say(m, em_t(u"ms.empty", u"Наша хроника пробуждений только начинается~ Всё самое тёплое ещё впереди!"))
        return
    $ renpy.show("monika 1eua")
    $ renpy.say(m, em_t(u"ms.header", u"Вот чувства и моменты, которые мы уже открыли вместе:"))
    python:
        _menu_opts = []
        for it in _ms_open[:12]:
            _dt = str(it.get("awakened_at") or "")[:10]
            _lbl = u"{} ({})".format(_em_ms_escape_say(it.get("title") or it.get("capability_id")), _dt or u"—")
            _menu_opts.append((_lbl, it.get("capability_id")))
        _menu_opts.append((em_t(u"close", u"Закрыть"), None))
        _picked_cid = renpy.display_menu(_menu_opts)
        _picked_quote = u""
        if _picked_cid:
            for it in _ms_open:
                if it.get("capability_id") == _picked_cid:
                    _picked_quote = unicode(it.get("saved_quote") or u"")
                    break
    if _picked_cid and _picked_quote:
        $ renpy.show("monika 1ekbfa")
        $ renpy.say(m, _em_ms_escape_say(_picked_quote))
    return
