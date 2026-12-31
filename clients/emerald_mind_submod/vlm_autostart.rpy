# -*- coding: utf-8 -*-
# Monika AI Agent - Windows PC Observer (VLM) Auto-Start & Auto-Close
# Compatible with Ren'Py 6.99 (Python 2.7.10)

# -----------------------------------------------------------------------------
# Автозапуск и автозакрытие Windows PC Observer (VLM) вместе с игрой
# -----------------------------------------------------------------------------

default persistent._mas_ai_autostart_vlm = True

init 99 python:
    import atexit
    import json as _mas_vlm_json
    import os as _mas_vlm_os
    import subprocess as _mas_vlm_subprocess
    import sys as _mas_vlm_sys
    import tempfile as _mas_vlm_tempfile
    import time as _mas_vlm_time

    try:
        import em_runtime as _mas_vlm_rt
    except ImportError:
        _mas_vlm_rt = None

    def _mas_ai_vlm_get_rt():
        global _mas_vlm_rt
        if _mas_vlm_rt is None:
            try:
                import em_runtime as _mas_vlm_rt
            except ImportError:
                return None
        return _mas_vlm_rt

    _mas_ai_vlm_pid = None
    _mas_ai_vlm_owned_by_mas = False

    def _mas_ai_vlm_to_mbcs(value):
        if isinstance(value, str):
            return value
        try:
            return value.encode("mbcs")
        except Exception:
            try:
                return value.encode("utf-8", "ignore")
            except Exception:
                return str(value)

    def _mas_ai_win32_short_path(path_u):
        if _mas_vlm_os.name != "nt":
            return _mas_ai_vlm_to_mbcs(path_u)
        rt = _mas_ai_vlm_get_rt()
        if rt is not None:
            try:
                return rt.get_winapi().get_short_path(path_u, buf_len=512)
            except Exception:
                pass
        return _mas_ai_vlm_to_mbcs(path_u)

    def _mas_ai_is_pid_alive(pid):
        try:
            pid_int = int(pid)
        except Exception:
            return False
        if pid_int <= 0:
            return False
        if _mas_vlm_os.name == "nt":
            try:
                rt = _mas_ai_vlm_get_rt()
                k32 = rt.get_winapi().kernel32 if rt is not None else None
                if k32 is None:
                    return False
                SYNCHRONIZE = 0x00100000
                WAIT_TIMEOUT = 0x00000102
                h = k32.OpenProcess(SYNCHRONIZE, 0, pid_int)
                if not h:
                    return False
                try:
                    return k32.WaitForSingleObject(h, 0) == WAIT_TIMEOUT
                finally:
                    k32.CloseHandle(h)
            except Exception:
                return False
        try:
            _mas_vlm_os.kill(pid_int, 0)
            return True
        except Exception:
            return False

    def _mas_ai_vlm_temp_dir():
        try:
            t = _mas_vlm_tempfile.gettempdir()
            if isinstance(t, str):
                return t.decode("mbcs", "ignore")
            return t
        except Exception:
            return u"."

    def _mas_ai_vlm_pid_file():
        return _mas_vlm_os.path.join(_mas_ai_vlm_temp_dir(), u"monika_pc_observer.pid")

    def _mas_ai_vlm_stop_file():
        return _mas_vlm_os.path.join(_mas_ai_vlm_temp_dir(), u"monika_pc_observer.stop")

    def _mas_ai_vlm_log_file():
        return _mas_vlm_os.path.join(_mas_ai_vlm_temp_dir(), u"monika_pc_observer_autostart.log")

    def _mas_ai_read_vlm_lock():
        pid_path = _mas_ai_vlm_pid_file()
        if not _mas_vlm_os.path.isfile(pid_path):
            return None, None, False
        try:
            with open(pid_path, "rb") as f:
                raw = f.read().decode("utf-8", "ignore").strip()
            if not raw:
                return None, None, False
            if raw.startswith("{"):
                data = _mas_vlm_json.loads(raw)
                return data.get("pid"), data.get("parent_pid"), bool(data.get("owned_by_mas", False))
            return int(raw.splitlines()[0].strip()), None, False
        except Exception:
            return None, None, False

    def _mas_ai_find_vlm_runtime():
        local_app = _mas_vlm_os.environ.get("LOCALAPPDATA", "")
        if isinstance(local_app, str):
            local_app = local_app.decode("mbcs", "ignore")
        user_home = _mas_vlm_os.path.expanduser(u"~")
        if isinstance(user_home, str):
            user_home = user_home.decode("mbcs", "ignore")

        py_candidates = []
        for env_key in ("MONIKA_PYTHONW_EXE", "MONIKA_PYTHON_EXE"):
            val = _mas_vlm_os.environ.get(env_key)
            if val:
                if isinstance(val, str):
                    val = val.decode("mbcs", "ignore")
                py_candidates.append(val)
        if local_app:
            for ver in (u"Python312", u"Python311", u"Python313"):
                py_candidates.append(_mas_vlm_os.path.join(local_app, u"Programs", u"Python", ver, u"pythonw.exe"))
                py_candidates.append(_mas_vlm_os.path.join(local_app, u"Programs", u"Python", ver, u"python.exe"))

        repo_candidates = []
        env_repo = _mas_vlm_os.environ.get("MONIKA_REPO_ROOT")
        if env_repo:
            if isinstance(env_repo, str):
                env_repo = env_repo.decode("mbcs", "ignore")
            repo_candidates.append(env_repo)
        basedir = getattr(renpy.config, "basedir", None)
        if basedir:
            if isinstance(basedir, str):
                basedir = basedir.decode("utf-8", "ignore")
            repo_candidates.append(basedir)
        repo_candidates.append(_mas_vlm_os.path.join(user_home, u"project-emerald-mind"))
        repo_candidates.append(_mas_vlm_os.path.join(user_home, u"Projects", u"project-emerald-mind"))

        repo_root = None
        observer_script = None
        for cand_repo in repo_candidates:
            if not cand_repo:
                continue
            obs = _mas_vlm_os.path.join(cand_repo, u"tools", u"pc_observer.py")
            if _mas_vlm_os.path.isfile(obs):
                repo_root = cand_repo
                observer_script = obs
                break

        if repo_root:
            venv_pyw = _mas_vlm_os.path.join(repo_root, u"backend", u".venv", u"Scripts", u"pythonw.exe")
            venv_py = _mas_vlm_os.path.join(repo_root, u"backend", u".venv", u"Scripts", u"python.exe")
            # Prefer system pythonw.exe over .venv stub so Windows Shell_NotifyIconW succeeds (res=1, err=0)
            py_candidates = py_candidates + [venv_pyw, venv_py]

        python_exe = None
        for cand in py_candidates:
            if cand and _mas_vlm_os.path.isfile(cand):
                python_exe = cand
                break

        return python_exe, repo_root, observer_script

    def _mas_ai_start_vlm_observer():
        global _mas_ai_vlm_pid, _mas_ai_vlm_owned_by_mas
        if _mas_vlm_os.name != "nt":
            return False

        rt = _mas_ai_vlm_get_rt()
        vlm_proc = rt.get_handle("vlm_proc", None) if rt is not None else None
        if vlm_proc is not None:
            try:
                if vlm_proc.poll() is None:
                    return True
            except Exception:
                pass
        if _mas_ai_vlm_pid and _mas_ai_is_pid_alive(_mas_ai_vlm_pid):
            return True

        existing_pid, existing_parent, existing_owned = _mas_ai_read_vlm_lock()
        if existing_pid and _mas_ai_is_pid_alive(existing_pid):
            _mas_ai_vlm_pid = int(existing_pid)
            _mas_ai_vlm_owned_by_mas = bool(existing_owned)
            try:
                store.mas_submod_utils.submod_log.info(
                    u"VLM observer already running (pid=%s, parent_pid=%s, owned=%s)" % (existing_pid, existing_parent, existing_owned)
                )
            except Exception:
                pass
            return True

        python_exe, repo_root, observer_script = _mas_ai_find_vlm_runtime()
        if not python_exe or not observer_script:
            try:
                store.mas_submod_utils.submod_log.warning(
                    u"VLM autostart skipped: python_exe=%s observer=%s" % (python_exe, observer_script)
                )
            except Exception:
                pass
            return False

        stop_path = _mas_ai_vlm_stop_file()
        if _mas_vlm_os.path.isfile(stop_path):
            try:
                _mas_vlm_os.remove(stop_path)
            except Exception:
                pass

        pkg_dir = _mas_vlm_os.path.join(repo_root, u"tools", u".observer_pkgs")
        venv_site = _mas_vlm_os.path.join(repo_root, u"backend", u".venv", u"Lib", u"site-packages")
        pp_parts = [_mas_ai_win32_short_path(repo_root)]
        if _mas_vlm_os.path.isdir(pkg_dir):
            pp_parts.append(_mas_ai_win32_short_path(pkg_dir))
        if _mas_vlm_os.path.isdir(venv_site):
            pp_parts.append(_mas_ai_win32_short_path(venv_site))
        prev_pp = _mas_vlm_os.environ.get("PYTHONPATH")
        if prev_pp:
            pp_parts.append(_mas_ai_vlm_to_mbcs(prev_pp))

        _blocked_env = (
            "MONIKA_API_TOKEN",
            "MONIKA_TELEMETRY_TOKEN",
            "OPENAI_API_KEY",
            "DEEPSEEK_API_KEY",
            "OPENROUTER_API_KEY",
            "GEMINI_API_KEY",
        )
        env = {}
        for k, v in _mas_vlm_os.environ.items():
            try:
                ku = str(k).upper()
                if ku in _blocked_env or ku.endswith("_SECRET") or ku.endswith("_TOKEN"):
                    continue
                kb = _mas_ai_vlm_to_mbcs(k)
                vb = _mas_ai_vlm_to_mbcs(v)
                env[kb] = vb
            except Exception:
                pass
        env[b"PYTHONPATH"] = b";".join(pp_parts)
        env[b"PYTHONIOENCODING"] = b"utf-8"
        env[b"PYTHONUTF8"] = b"1"
        env[b"PYTHONUNBUFFERED"] = b"1"

        try:
            base_url = mas_ai_backend_base_url()
        except Exception:
            base_url = u"http://127.0.0.1:23333"

        # Bind observer lifecycle to DDLC.exe so observer and corner badge exit cleanly with the game
        cmd = [
            _mas_ai_win32_short_path(python_exe),
            _mas_ai_win32_short_path(observer_script),
            b"--overlay",
            b"--parent-pid",
            str(_mas_vlm_os.getpid()),
            b"--owned-by-mas",
            b"--url",
            _mas_ai_vlm_to_mbcs(base_url),
        ]

        CREATE_NO_WINDOW = 0x08000000
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        startupinfo = None
        try:
            startupinfo = _mas_vlm_subprocess.STARTUPINFO()
            startupinfo.dwFlags |= _mas_vlm_subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = 0
        except Exception:
            startupinfo = None

        try:
            popen_kwargs = {
                "cwd": _mas_ai_win32_short_path(repo_root),
                "env": env,
                "close_fds": True,
                "creationflags": CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP,
            }
            if startupinfo is not None:
                popen_kwargs["startupinfo"] = startupinfo
            proc = _mas_vlm_subprocess.Popen(cmd, **popen_kwargs)
            if rt is not None:
                rt.set_handle("vlm_proc", proc)
            _mas_ai_vlm_pid = proc.pid
            _mas_ai_vlm_owned_by_mas = True
            try:
                store.mas_submod_utils.submod_log.info(
                    str("VLM observer auto-started (pid=%s, parent_pid=%s)" % (proc.pid, _mas_vlm_os.getpid()))
                )
            except Exception:
                pass
            return True
        except Exception as e:
            try:
                store.mas_submod_utils.submod_log.warning(
                    str("VLM observer auto-start failed: %r" % (e,))
                )
            except Exception:
                pass
            return False

    def _mas_ai_stop_vlm_observer(force=False):
        global _mas_ai_vlm_pid, _mas_ai_vlm_owned_by_mas
        if _mas_vlm_os.name != "nt":
            return

        rt = _mas_ai_vlm_get_rt()
        vlm_proc = rt.get_handle("vlm_proc", None) if rt is not None else None
        own_pid = _mas_vlm_os.getpid()
        lock_pid, lock_parent, lock_owned = _mas_ai_read_vlm_lock()
        is_owned = bool(force or _mas_ai_vlm_owned_by_mas or (lock_owned and lock_parent and int(lock_parent) == int(own_pid)))
        if not is_owned:
            return

        target_pid = _mas_ai_vlm_pid
        if not target_pid and lock_pid and lock_parent and int(lock_parent) == int(own_pid):
            target_pid = int(lock_pid)

        # Only signal shutdown if this game instance started/owns the observer
        if not target_pid and vlm_proc is None:
            return

        try:
            stop_path = _mas_ai_vlm_stop_file()
            payload = [str(own_pid)]
            if target_pid:
                payload.append(str(target_pid))
            with open(stop_path, "wb") as f:
                f.write(("\n".join(payload) + "\n").encode("utf-8"))
        except Exception:
            pass

        # Bounded atexit wait (<= 0.3s) so game exit never hangs
        deadline = _mas_vlm_time.time() + 0.3
        while _mas_vlm_time.time() < deadline:
            if vlm_proc is not None:
                try:
                    if vlm_proc.poll() is not None:
                        break
                except Exception:
                    pass
            elif target_pid and not _mas_ai_is_pid_alive(target_pid):
                break
            _mas_vlm_time.sleep(0.05)

        if rt is not None:
            rt.pop_handle("vlm_proc", None)
        _mas_ai_vlm_pid = None

    def mas_ai_toggle_autostart_vlm():
        cur = bool(getattr(persistent, "_mas_ai_autostart_vlm", True))
        nxt = not cur
        persistent._mas_ai_autostart_vlm = nxt
        if nxt:
            _mas_ai_start_vlm_observer()
        else:
            _mas_ai_stop_vlm_observer(force=True)

    @store.mas_submod_utils.functionplugin("ch30_preloop", priority=-20)
    def _mas_ai_vlm_on_preloop():
        if "lint" not in getattr(_mas_vlm_sys, "argv", []):
            if bool(getattr(persistent, "_mas_ai_autostart_vlm", True)):
                _mas_ai_start_vlm_observer()

    if "lint" not in getattr(_mas_vlm_sys, "argv", []):
        atexit.register(_mas_ai_stop_vlm_observer)
