# -*- coding: utf-8 -*-
# Monika AI Agent - In-Game MoniDoctor & Fast Bugreport Client
# Compatible with Ren'Py 6.99 (Python 2.7.10)

default persistent._mas_ai_bugreport_icon_enabled = True

init -2 python:
    import os
    import sys
    import json
    import time
    import codecs
    import logging
    import tempfile
    import threading
    import subprocess
    import webbrowser

    def mas_ai_flush_all_logs():
        """Принудительно сбрасывает буферы всех логгеров MAS перед сбором багрепорта."""
        loggers = []
        try:
            loggers.append(logging.getLogger())
        except Exception:
            pass
        try:
            if hasattr(store, "mas_submod_utils") and hasattr(store.mas_submod_utils, "submod_log"):
                loggers.append(store.mas_submod_utils.submod_log)
        except Exception:
            pass
        try:
            mgr = getattr(logging.Logger, "manager", None)
            if mgr and hasattr(mgr, "loggerDict"):
                for item in mgr.loggerDict.values():
                    if isinstance(item, logging.Logger):
                        loggers.append(item)
        except Exception:
            pass

        seen = set()
        for lg in loggers:
            if lg is None or id(lg) in seen:
                continue
            seen.add(id(lg))
            for h in getattr(lg, "handlers", []) or []:
                try:
                    h.flush()
                except Exception:
                    pass

    def _mas_ai_get_game_root():
        try:
            base = getattr(config, "basedir", None)
            if base:
                return base
        except Exception:
            pass
        return os.getcwd()

    def _mas_ai_find_collector_script(root_dir):
        candidates = [
            os.path.join(root_dir, "tools", "collect_bugreport.py"),
            os.path.join(os.path.dirname(root_dir), "tools", "collect_bugreport.py"),
        ]
        for p in candidates:
            if os.path.isfile(p):
                return p
        return None

    def _mas_ai_find_python3_exe(root_dir):
        candidates = [
            os.path.join(root_dir, "backend", ".venv", "Scripts", "python.exe"),
        ]
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            for ver in ("Python312", "Python311", "Python313", "Python310"):
                candidates.append(os.path.join(local_app, "Programs", "Python", ver, "python.exe"))
        for c in candidates:
            if os.path.isfile(c):
                return [c]
        return ["python"]

    def _mas_ai_get_backend_base_url():
        fn = globals().get("mas_ai_backend_base_url") or getattr(store, "mas_ai_backend_base_url", None)
        if callable(fn):
            try:
                u = fn()
                if u:
                    return str(u).rstrip("/")
            except Exception:
                pass
        url = os.environ.get("MONIKA_BACKEND_URL") or getattr(persistent, "_mas_ai_backend_url", None) or "http://127.0.0.1:23333"
        return str(url).rstrip("/")

    def _mas_ai_get_api_auth_header(base_url):
        fn = globals().get("mas_ai_api_authorization") or getattr(store, "mas_ai_api_authorization", None)
        if callable(fn):
            try:
                val = fn(base_url)
                if val:
                    return str(val)
            except Exception:
                pass
        token = os.environ.get("MONIKA_API_TOKEN", "").strip()
        if token:
            return "Bearer " + token
        return None

    def _mas_ai_http_post_json(url, payload, base_url="", timeout_sec=12):
        body = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json; charset=utf-8"}
        auth_hdr = _mas_ai_get_api_auth_header(base_url or url)
        if auth_hdr:
            headers["Authorization"] = auth_hdr

        if "requests" in globals() and requests is not None:
            r = None
            try:
                r = requests.post(
                    url,
                    data=body,
                    headers=headers,
                    timeout=timeout_sec,
                    allow_redirects=False,
                )
                if r.status_code >= 400:
                    return None, u"HTTP %d" % r.status_code
                return r.json(), None
            finally:
                if r is not None:
                    try:
                        r.close()
                    except Exception:
                        pass

        import urllib2
        req = urllib2.Request(url, data=body, headers=headers)
        resp = None
        try:
            if hasattr(store, "mas_ai_urlopen_no_redirect"):
                resp = store.mas_ai_urlopen_no_redirect(req, timeout=timeout_sec)
            else:
                resp = urllib2.urlopen(req, timeout=timeout_sec)
            raw = resp.read()
            return json.loads(raw.decode("utf-8", "replace")), None
        finally:
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass

    def mas_ai_run_bugreport_collector(category="auto", description=u""):
        """Собирает багрепорт через автономный ПК-коллектор или через API бэкенда."""
        mas_ai_flush_all_logs()
        root_dir = _mas_ai_get_game_root()
        backend_url = _mas_ai_get_backend_base_url()
        script_path = _mas_ai_find_collector_script(root_dir)

        if not isinstance(description, unicode):
            try:
                description = description.decode("utf-8", "ignore")
            except Exception:
                description = u""

        # 1. Основной путь: автономный ПК-коллектор (собирает локальные логи + бэкенд)
        if script_path:
            try:
                py_cmd = _mas_ai_find_python3_exe(root_dir)
                cmd = py_cmd + [
                    script_path,
                    "--game-dir", root_dir,
                    "--backend-url", backend_url,
                    "--category", str(category or "auto"),
                    "--description", description.encode("utf-8"),
                    "--no-open",
                    "--json-out",
                ]
                child_env = dict(os.environ)
                child_env["PYTHONIOENCODING"] = "utf-8"
                auth_hdr = _mas_ai_get_api_auth_header(backend_url)
                if auth_hdr and auth_hdr.lower().startswith("bearer "):
                    child_env["MONIKA_API_TOKEN"] = auth_hdr[7:].strip()

                creation_flags = 0x08000000 if os.name == "nt" else 0
                devnull_fh = None
                proc = None
                try:
                    try:
                        devnull_fh = open(os.devnull, "wb")
                    except Exception:
                        devnull_fh = None
                    popen_kwargs = {
                        "stdout": subprocess.PIPE,
                        "env": child_env,
                        "creationflags": creation_flags,
                    }
                    if devnull_fh is not None:
                        popen_kwargs["stderr"] = devnull_fh
                    proc = subprocess.Popen(cmd, **popen_kwargs)
                    deadline = time.time() + 18.0
                    while proc.poll() is None and time.time() < deadline:
                        time.sleep(0.15)
                    if proc.poll() is None:
                        try:
                            proc.terminate()
                        except Exception:
                            pass
                    out_raw = ""
                    try:
                        out_raw = proc.stdout.read() if proc.stdout else ""
                    except Exception:
                        out_raw = ""
                finally:
                    if proc is not None and getattr(proc, "stdout", None) is not None:
                        try:
                            proc.stdout.close()
                        except Exception:
                            pass
                    if proc is not None and proc.poll() is None:
                        try:
                            proc.wait()
                        except Exception:
                            pass
                    if devnull_fh is not None:
                        try:
                            devnull_fh.close()
                        except Exception:
                            pass
                if out_raw:
                    txt = out_raw.decode("utf-8", "replace").strip()
                    idx = txt.find("{")
                    if idx >= 0:
                        data = json.loads(txt[idx:])
                        if hasattr(data, "get"):
                            data.setdefault("ok", True)
                            data.setdefault("overall_status", data.get("backend_status") or "ok")
                            data.setdefault("summary_markdown", data.get("summary_md") or u"")
                            return data
            except Exception:
                pass

        # 2. Фолбэк: прямой запрос к POST /api/diagnostics/bundle на бэкенде
        try:
            payload = {
                "category": str(category or "auto"),
                "user_description": description,
                "format": "json",
            }
            data, err = _mas_ai_http_post_json(
                backend_url + "/api/diagnostics/bundle",
                payload,
                base_url=backend_url,
                timeout_sec=12,
            )
            if data and hasattr(data, "get"):
                summary_md = data.get("summary_md") or data.get("summary_markdown") or u""
                bug_dir = os.path.join(root_dir, "bugreports")
                if not os.path.isdir(bug_dir):
                    try:
                        os.makedirs(bug_dir)
                    except Exception:
                        pass
                summary_path = os.path.join(bug_dir, "latest_summary.md")
                try:
                    with codecs.open(summary_path, "w", encoding="utf-8") as fh:
                        fh.write(summary_md)
                except Exception:
                    summary_path = ""
                if summary_md and hasattr(store, "mas_ai_copy_to_clipboard"):
                    mas_ai_copy_to_clipboard(summary_md)
                doctor = data.get("doctor")
                if not hasattr(doctor, "get"):
                    doctor = {}
                raw_files = data.get("files") or []
                if hasattr(raw_files, "keys"):
                    file_names = sorted(list(raw_files.keys()))
                elif hasattr(raw_files, "__iter__") and not isinstance(raw_files, basestring):
                    file_names = [f.get("name", "") for f in raw_files if hasattr(f, "get") and f.get("name")]
                else:
                    file_names = []
                return {
                    "ok": True,
                    "overall_status": doctor.get("status") or doctor.get("overall") or "ok",
                    "redacted_count": int(data.get("redacted_count") or 0),
                    "zip_path": "",
                    "summary_path": summary_path,
                    "summary_markdown": summary_md,
                    "github_issue_url": data.get("github_issue_url") or "",
                    "files": file_names,
                    "error": "",
                }
            return {
                "ok": False,
                "error": err or em_t(u"bug.err_backend_unreachable", u"Не удалось связаться с бэкендом"),
            }
        except Exception as exc:
            return {
                "ok": False,
                "error": unicode(str(exc), "utf-8", "replace"),
            }

    def mas_ai_open_url_safe(url):
        if not url:
            return False
        try:
            webbrowser.open(str(url))
            return True
        except Exception:
            return False

    def mas_ai_open_bugreports_folder(zip_path=""):
        try:
            if zip_path and os.path.isfile(zip_path) and os.name == "nt":
                subprocess.Popen(["explorer.exe", "/select," + os.path.normpath(zip_path)])
                return True
            folder = os.path.join(_mas_ai_get_game_root(), "bugreports")
            if not os.path.isdir(folder):
                os.makedirs(folder)
            if os.name == "nt":
                os.startfile(folder)
                return True
        except Exception:
            pass
        return False


    def _mas_ai_submod_asset(filename):
        rel_fn = getattr(store, "mas_ai_submod_rel_dir", None)
        if callable(rel_fn):
            try:
                base = rel_fn().rstrip("/")
                cand = base + "/assets/" + filename
                if renpy.loadable(cand):
                    return cand
            except Exception:
                pass
        for rel_dir in (
            "Submods/emerald_mind_submod/assets/",
            "Submods/Emerald_Mind/assets/",
            "Submods/EmeraldMind/assets/",
        ):
            candidate = rel_dir + filename
            try:
                if renpy.loadable(candidate):
                    return candidate
            except Exception:
                pass
        return "Submods/emerald_mind_submod/assets/" + filename


init 15 python:
    def mas_ai_prepare_bugreport_wizard():
        if not getattr(store.hkb_button, "talk_enabled", False):
            return
        if not mas_inEVL("mas_ai_bugreport_wizard"):
            MASEventList.push("mas_ai_bugreport_wizard")

    if "mas_ai_bugreport_overlay" not in config.overlay_screens:
        config.overlay_screens.append("mas_ai_bugreport_overlay")


screen mas_ai_bugreport_overlay():
    zorder 48
    if getattr(persistent, "_mas_ai_bugreport_icon_enabled", True) and renpy.get_screen("hkb_overlay"):
        if getattr(store.hkb_button, "talk_enabled", False):
            imagebutton:
                xalign 0.992
                ypos 46
                idle _mas_ai_submod_asset("bug_icon.png")
                hover _mas_ai_submod_asset("bug_icon_hover.png")
                action [Function(mas_ai_prepare_bugreport_wizard), Jump("ch30_loop")]


screen mas_ai_bugreport_menu():
    modal True
    zorder 120

    frame:
        xalign 0.5
        yalign 0.72
        xmaximum 660
        padding (18, 14)
        background Solid("#22122EE6")

        vbox:
            spacing 10
            text em_t(u"bug.menu_title", u"МониДоктор — выбери категорию проблемы"):
                xalign 0.5
                size 20
                color "#f5d0fe"

            grid 2 3:
                xalign 0.5
                spacing 8
                textbutton em_t(u"bug.cat_auto", u"Автоопределение"):
                    xsize 295
                    ysize 38
                    background Solid("#3b1d52")
                    hover_background Solid("#6d28d9")
                    text_size 17
                    text_color "#ffffff"
                    text_xalign 0.5
                    action Return("auto")
                textbutton em_t(u"bug.cat_llm", u"Чат / LLM / Прокси"):
                    xsize 295
                    ysize 38
                    background Solid("#3b1d52")
                    hover_background Solid("#6d28d9")
                    text_size 17
                    text_color "#ffffff"
                    text_xalign 0.5
                    action Return("llm")
                textbutton em_t(u"bug.cat_voice", u"Голос / TTS / STT"):
                    xsize 295
                    ysize 38
                    background Solid("#3b1d52")
                    hover_background Solid("#6d28d9")
                    text_size 17
                    text_color "#ffffff"
                    text_xalign 0.5
                    action Return("voice")
                textbutton em_t(u"bug.cat_crash", u"Краш / Вылет игры"):
                    xsize 295
                    ysize 38
                    background Solid("#3b1d52")
                    hover_background Solid("#6d28d9")
                    text_size 17
                    text_color "#ffffff"
                    text_xalign 0.5
                    action Return("mas-client")
                textbutton em_t(u"bug.cat_memory", u"Память / Опечатка"):
                    xsize 295
                    ysize 38
                    background Solid("#3b1d52")
                    hover_background Solid("#6d28d9")
                    text_size 17
                    text_color "#ffffff"
                    text_xalign 0.5
                    action Return("other")
                textbutton em_t(u"bug.toggle_hide", u"Скрыть жучка в углу"):
                    xsize 295
                    ysize 38
                    background Solid("#2d193d")
                    hover_background Solid("#581c87")
                    text_size 16
                    text_color "#e9d5ff"
                    text_xalign 0.5
                    action Return("toggle_icon")

            textbutton em_t(u"cancel", u"Отмена"):
                xalign 0.5
                xsize 180
                ysize 34
                background Solid("#1a0e24")
                hover_background Solid("#be185d")
                text_size 16
                text_color "#fbcfe8"
                text_xalign 0.5
                action Return("cancel")


label mas_ai_bugreport_wizard:
    $ renpy.dynamic("_br", "_br_msg")
    $ _br = {"cat": "auto", "desc": u"", "res": None}
    $ _br_msg = u""

    $ _br_msg = em_t(u"bug.intro", u"Что-то пошло не так, {player}? Выбери категорию — я запущу МониДоктор и соберу очищенный от секретов багрепорт.").format(player=mas_ai_prepare_for_renpy(getattr(persistent, "playername", u""))) + u"{nw}"
    $ renpy.show("monika 1eua")
    $ renpy.say(m, _br_msg)
    call screen mas_ai_bugreport_menu
    $ _br["cat"] = _return or "cancel"

    if _br["cat"] == "cancel":
        $ renpy.show("monika 1eka")
        return

    if _br["cat"] == "toggle_icon":
        $ persistent._mas_ai_bugreport_icon_enabled = not getattr(persistent, "_mas_ai_bugreport_icon_enabled", True)
        if persistent._mas_ai_bugreport_icon_enabled:
            $ renpy.show("monika 1hua")
            $ renpy.say(m, em_t(u"bug.icon_shown", u"Хорошо, значок жучка в углу снова включён!"))
        else:
            $ renpy.show("monika 1eka")
            $ renpy.say(m, em_t(u"bug.icon_hidden", u"Поняла, убрала жучка из угла. Багрепорт всё равно доступен при ошибке чата и в Web Dashboard."))
        return

    $ _br["desc"] = mas_ai_input(
        em_t(u"bug.input_prompt", u"Коротко опиши проблему (или нажми Enter чтобы пропустить):"),
        default=u"",
        length=240,
        screen="mas_ai_voice_input",
        screen_kwargs={"use_return_button": True, "return_button_prompt": em_t(u"bug.skip", u"Пропустить"), "return_button_value": ""}
    ).strip(' \t\n\r')

    $ renpy.show("monika 1eub")
    $ renpy.say(m, em_t(u"bug.collecting", u"Минутку, запускаю МониДоктор, сбрасываю логи и вырезаю все ключи и личные данные...") + u"{nw}")

    python:
        def _run_br_bg():
            try:
                return mas_ai_run_bugreport_collector(
                    category=_br.get("cat", "auto"),
                    description=_br.get("desc", u""),
                )
            except Exception as _exc:
                return {"ok": False, "error": unicode(str(_exc), "utf-8", "replace")}

        _br_res = mas_ai_call_with_thinking(_run_br_bg)
        if getattr(store, "_mas_ai_thinking_aborted", False):
            store._mas_ai_thinking_aborted = False
            if not hasattr(_br_res, "get"):
                _br_res = {"ok": False, "error": em_t(u"bug.err_aborted", u"сбор багрепорта прерван")}
        if not hasattr(_br_res, "get"):
            _br_res = {"ok": False, "error": em_t(u"bug.err_unknown", u"Неизвестная ошибка")}
        _br["res"] = _br_res

    if not _br["res"].get("ok"):
        $ _br_msg = mas_ai_prepare_for_renpy(_br["res"].get("error") or em_t(u"bug.err_build_failed", u"сбой сборки"))
        $ renpy.show("monika 1eksdla")
        $ renpy.say(m, em_t(u"bug.collect_failed", u"Не получилось автоматически собрать пакет ({msg}). Но ты можешь запустить файл collect_bugreport.cmd в папке игры — он работает даже без бэкенда!").format(msg=_br_msg))
        return

    $ _br_raw_status = _br["res"].get("overall_status") or u"ok"
    $ _br["status"] = (_br_raw_status if isinstance(_br_raw_status, unicode) else unicode(str(_br_raw_status), "utf-8", "replace")).upper()
    $ _br["redacted"] = int(_br["res"].get("redacted_count") or 0)
    $ _br["files"] = u", ".join(_br["res"].get("files") or []) or u"summary.md"
    $ _br["zip"] = _br["res"].get("zip_path") or ""
    $ _br["url"] = _br["res"].get("github_issue_url") or ""
    $ _br["md"] = _br["res"].get("summary_markdown") or u""
    $ _br_msg = mas_ai_prepare_for_renpy(em_t(u"bug.status_line", u"Статус МониДоктора: {status}. Вырезано секретов/PII: {redacted}.").format(status=_br["status"], redacted=_br["redacted"]))

    $ renpy.show("monika 1hua")
    $ renpy.say(m, em_t(u"bug.done", u"Готово! {msg}").format(msg=_br_msg))

    python:
        _br_action = renpy.display_menu([
            (em_t(u"bug.menu_github", u"Открыть GitHub Issue (архив в Ctrl+V)"), "github"),
            (em_t(u"bug.menu_folder", u"Открыть папку bugreports/"), "folder"),
            (em_t(u"bug.menu_copy_md", u"Скопировать summary.md"), "copy_md"),
            (em_t(u"bug.menu_done", u"Готово"), "done"),
        ])
    if _br_action == "github":
        $ mas_ai_open_url_safe(_br["url"])
        $ renpy.show("monika 1eua")
        $ renpy.say(m, em_t(u"bug.opened_github", u"Открыла форму багрепорта в браузере. Просто нажми Ctrl+V в поле описания, чтобы прикрепить архив!"))
    elif _br_action == "folder":
        $ mas_ai_open_bugreports_folder(_br["zip"])
        $ renpy.show("monika 1eua")
        $ renpy.say(m, em_t(u"bug.opened_folder", u"Открыла папку с собранным архивом!"))
    elif _br_action == "copy_md":
        if hasattr(store, "mas_ai_copy_to_clipboard"):
            $ mas_ai_copy_to_clipboard(_br["md"])
        $ renpy.show("monika 1eua")
        $ renpy.say(m, em_t(u"bug.copied_md", u"Сводка summary.md скопирована в буфер обмена."))
    else:
        $ renpy.show("monika 1eka")

    return
