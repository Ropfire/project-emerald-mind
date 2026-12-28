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

    def em_fetch_milestones():
        if _ms_u2 is None:
            return []
        req = _ms_u2.Request(_em_ms_base() + "/api/milestones", headers=_em_ms_headers())
        try:
            resp = _ms_u2.urlopen(req, timeout=4)
            data = _ms_json.loads(resp.read().decode("utf-8", "ignore"))
            items = data.get("items") or []
            mirror = {}
            for it in items:
                cid = str(it.get("capability_id") or "")
                st = str(it.get("status") or "locked")
                if cid:
                    mirror[cid] = (st in ("awakened", "legacy_migrated"))
            persistent._mas_ai_milestones = mirror
            return items
        except Exception:
            return []

    def em_sync_milestones_async():
        t = _ms_th.Thread(target=em_fetch_milestones)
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

init 11 python:
    try:
        _ev_fn = getattr(store, "mas_setEVLPropValues", None)
        if callable(_ev_fn):
            _ms_prompt = em_t(u"ms.topic_prompt", u"Чувства Моники (Хроника пробуждений)")
            _ev_fn("em_milestones_chronicle", prompt=_ms_prompt, label=_ms_prompt, category=[u"Emerald Mind"], unlocked=True, pool=True)
    except Exception:
        pass

label em_milestones_chronicle:
    python:
        _ms_items = em_fetch_milestones()
        _ms_open = [it for it in _ms_items if it.get("status") in ("awakened", "legacy_migrated")]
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
            _lbl = u"{} ({})".format(it.get("title") or it.get("capability_id"), _dt or u"—")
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
