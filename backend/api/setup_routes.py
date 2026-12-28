"""First-run 10-step Setup Wizard API routes (`/api/setup/*`)."""
from __future__ import annotations

import ctypes
import json
import os
import platform
import re
import socket
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import httpx
import psutil
import yaml
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from backend.config import BACKEND_DIR, PROJECT_ROOT, load_config
from backend.runtime.updater import is_mas_running, read_current_version

_LAST_LLM_TEST_TS: Dict[str, float] = {}
_RESERVED_HOTKEYS = frozenset({"alt+f4", "ctrl+alt+del", "ctrl+alt+delete", "ctrl+c", "ctrl+v", "ctrl+x", "ctrl+a", "ctrl+z"})


def _detect_avx2() -> Optional[bool]:
    if sys.platform != "win32":
        return None
    try:
        # PF_AVX2_INSTRUCTIONS_AVAILABLE == 40 on Windows 10/11
        return bool(ctypes.windll.kernel32.IsProcessorFeaturePresent(40))
    except Exception:
        return None


def collect_hardware_summary() -> Dict[str, Any]:
    vm = psutil.virtual_memory()
    total_gb = round(vm.total / (1024 ** 3), 1)
    avail_gb = round(vm.available / (1024 ** 3), 1)
    avx2 = _detect_avx2()
    recommended = "lite" if (total_gb < 8.0 or avx2 is False) else "standard"
    return {
        "os": f"{platform.system()} {platform.release()}",
        "cpu_cores_logical": psutil.cpu_count(logical=True) or 1,
        "cpu_cores_physical": psutil.cpu_count(logical=False) or 1,
        "ram_total_gb": total_gb,
        "ram_available_gb": avail_gb,
        "avx2": avx2,
        "recommended_profile": recommended,
        "python_version": platform.python_version(),
    }


def _mask_secret(value: str) -> str:
    raw = (value or "").strip()
    if not raw or raw == "local-cliproxy":
        return ""
    if len(raw) <= 6:
        return "***"
    return f"...{raw[-4:]}"


def _read_install_meta() -> Dict[str, Any]:
    meta_path = PROJECT_ROOT / "install_meta.json"
    if not meta_path.is_file():
        return {}
    try:
        return json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _detect_mas_dir() -> str:
    meta = _read_install_meta()
    if meta.get("mas_dir") and Path(str(meta["mas_dir"])).is_dir():
        return str(meta["mas_dir"])
    return ""


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(str(tmp), str(path))


def _update_env_file(env_path: Path, updates: Dict[str, str]) -> None:
    existing_lines: List[str] = []
    if env_path.is_file():
        existing_lines = env_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    remaining = dict(updates)
    out_lines: List[str] = []
    for line in existing_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            out_lines.append(line)
            continue
        k = line.split("=", 1)[0].strip()
        if k in remaining:
            out_lines.append(f"{k}={remaining.pop(k)}")
        else:
            out_lines.append(line)
    for k, v in remaining.items():
        out_lines.append(f"{k}={v}")
    _atomic_write_text(env_path, "\n".join(out_lines) + "\n")


def _safe_validate_mas_submod(mas_dir: str) -> Path:
    raw = str(mas_dir or "").strip()
    if not raw:
        raise ValueError("Путь к папке DDLC/MAS пуст.")
    base = Path(raw).resolve()
    if not base.is_dir():
        raise ValueError("Папка не найдена.")
    submods_dir = base / "game" / "Submods"
    if not submods_dir.is_dir():
        raise ValueError("В указанной папке нет каталога game/Submods (выберите корень DDLC + MAS).")
    em_dir = (submods_dir / "EmeraldMind").resolve()
    em_dir.relative_to(submods_dir.resolve())
    return em_dir


def _extract_submod_version(em_dir: Path) -> str:
    cfg_rpy = em_dir / "em_config.rpy"
    if not cfg_rpy.is_file():
        return ""
    txt = cfg_rpy.read_text(encoding="utf-8", errors="ignore")
    m = re.search(r'version\s*=\s*"([^"]+)"', txt)
    return m.group(1) if m else ""


def _check_port_free(port: int) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.4)
            return s.connect_ex(("127.0.0.1", int(port))) != 0
    except Exception:
        return True


def _resolve_provider_env_key(provider: str) -> str:
    return {
        "openrouter": "OPENROUTER_API_KEY",
        "kinetic": "KINETIC_API_KEY",
        "cliproxy": "CLIPROXY_API_KEY",
        "openai_compatible": "OPENAI_COMPAT_API_KEY",
    }.get(provider, "")


class TestLLMRequest(BaseModel):
    provider: str = "openrouter"
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    proxy_url: str = ""


class TestMASRequest(BaseModel):
    mas_dir: str
    write_pairing: bool = False
    hotkeys: Optional[Dict[str, str]] = None
    backend_port: int = 23333


class SetupCompleteRequest(BaseModel):
    language: str = "ru"
    profile: str = "lite"
    server_port: int = Field(default=23333, ge=1024, le=65535)
    player_name: str = Field(default="", max_length=80)
    player_city: str = Field(default="", max_length=80)
    player_timezone: str = Field(default="auto", max_length=64)
    llm_provider: str = "openrouter"
    llm_base_url: str = Field(default="", max_length=300)
    llm_model: str = Field(default="", max_length=200)
    llm_api_key: str = Field(default="", max_length=512)
    proxy_url: str = Field(default="", max_length=300)
    style_preset: str = "canonical"
    reply_length: str = "medium"
    emoji_level: str = "light"
    custom_instructions: str = Field(default="", max_length=2000)
    hotkey_open_chat: str = Field(default="Ctrl+Shift+M", max_length=40)
    hotkey_quick_hide: str = Field(default="Ctrl+Shift+H", max_length=40)
    hotkey_voice_ptt: str = Field(default="", max_length=40)
    voice_silent_mode: bool = True
    tts_url: str = Field(default="", max_length=300)
    stt_url: str = Field(default="", max_length=300)
    idle_enabled: bool = False
    perception_enabled: bool = False
    mas_dir: str = Field(default="", max_length=400)
    allow_18_plus: bool = False
    allow_screenshots: bool = False
    updates_mode: str = "manual"
    updates_channel: str = "prerelease"
    github_repo: str = Field(default="Ropfire/project-emerald-mind", max_length=120)


def _friendly_llm_hint(status_code: int) -> str:
    if status_code == 401:
        return "Неверный API-ключ (401). Проверьте, что ключ скопирован без пробелов."
    if status_code == 402:
        return "Недостаточно баланса или квоты на аккаунте провайдера (402)."
    if status_code == 403:
        return "Доступ запрещён (403). Возможно, регион заблокирован — попробуйте указать прокси."
    if status_code == 404:
        return "Модель или адрес не найдены (404). Проверьте имя модели и base_url."
    if status_code == 429:
        return "Слишком много запросов (429). Подождите пару секунд или выберите другую модель."
    if status_code >= 500:
        return f"Сервер провайдера временно недоступен ({status_code})."
    return f"Ошибка ответа провайдера (HTTP {status_code})."


def setup_router(
    config_provider: Callable[[], Any],
    llm_client_provider: Optional[Callable[[], Any]] = None,
    memory_store_provider: Optional[Callable[[], Any]] = None,
) -> APIRouter:
    router = APIRouter(prefix="/api/setup", tags=["setup"])

    def _cfg_path() -> Path:
        env_p = os.getenv("MONIKA_CONFIG_PATH", "").strip()
        return Path(env_p) if env_p else (BACKEND_DIR / "config.yaml")

    def _env_path() -> Path:
        return BACKEND_DIR / ".env"

    @router.get("/status")
    async def get_setup_status():
        cfg = config_provider()
        cfg_file = _cfg_path()
        or_key = getattr(cfg.llm.openrouter, "api_key", "") or ""
        ki_key = getattr(cfg.llm.kinetic, "api_key", "") or ""
        oc_cfg = getattr(cfg.llm, "openai_compatible", None)
        oc_key = getattr(oc_cfg, "api_key", "") if oc_cfg else ""
        cp_key = getattr(cfg.llm.cliproxy, "api_key", "") or ""
        needs = cfg.needs_setup(cfg_file) if hasattr(cfg, "needs_setup") else False
        return {
            "setup_completed": bool(getattr(cfg, "setup_completed", False)),
            "needs_setup": bool(needs),
            "profile": str(getattr(cfg, "profile", "lite")),
            "version": read_current_version(PROJECT_ROOT),
            "hardware_summary": collect_hardware_summary(),
            "mas_detected_path": _detect_mas_dir(),
            "mas_running": is_mas_running(),
            "current_settings": {
                "language": getattr(cfg, "language", "ru"),
                "server_port": cfg.server.port,
                "player_name": getattr(getattr(cfg, "player", None), "name", ""),
                "player_city": getattr(getattr(cfg, "player", None), "city", ""),
                "player_timezone": getattr(getattr(cfg, "player", None), "timezone", "auto"),
                "llm_provider": cfg.llm.default_provider,
                "llm_openrouter_model": cfg.llm.openrouter.primary_model,
                "llm_kinetic_model": cfg.llm.kinetic.primary_model,
                "llm_compat_base_url": getattr(oc_cfg, "base_url", "") if oc_cfg else "",
                "llm_compat_model": getattr(oc_cfg, "primary_model", "") if oc_cfg else "",
                "llm_lmstudio_url": cfg.llm.lmstudio.base_url,
                "llm_lmstudio_model": cfg.llm.lmstudio.local_model,
                "has_api_key": {
                    "openrouter": bool(or_key.strip()),
                    "kinetic": bool(ki_key.strip()),
                    "openai_compatible": bool(oc_key.strip()),
                    "cliproxy": bool(cp_key.strip() and cp_key.strip() != "local-cliproxy"),
                },
                "masked_api_key": {
                    "openrouter": _mask_secret(or_key),
                    "kinetic": _mask_secret(ki_key),
                    "openai_compatible": _mask_secret(oc_key),
                    "cliproxy": _mask_secret(cp_key),
                },
                "proxy_url": os.getenv("HTTPS_PROXY", "") or os.getenv("HTTP_PROXY", ""),
                "style_preset": getattr(getattr(cfg, "persona_style", None), "preset", "canonical"),
                "reply_length": getattr(getattr(cfg, "persona_style", None), "reply_length", "medium"),
                "emoji_level": getattr(getattr(cfg, "persona_style", None), "emoji_level", "light"),
                "custom_instructions": getattr(getattr(cfg, "persona_style", None), "custom_instructions", ""),
                "hotkey_open_chat": getattr(getattr(cfg, "hotkeys", None), "open_chat", "Ctrl+Shift+M"),
                "hotkey_quick_hide": getattr(getattr(cfg, "hotkeys", None), "quick_hide", "Ctrl+Shift+H"),
                "hotkey_voice_ptt": getattr(getattr(cfg, "hotkeys", None), "voice_ptt", ""),
                "voice_silent_mode": bool(cfg.voice.silent_mode),
                "tts_url": cfg.voice.fish_audio_url,
                "stt_url": cfg.voice.stt_url or "",
                "idle_enabled": bool(cfg.autonomy.idle_enabled),
                "perception_enabled": bool(cfg.perception.enabled),
                "allow_18_plus": bool(cfg.intimacy.allow_18_plus),
                "allow_screenshots": bool(cfg.perception.allow_screenshots),
                "updates_mode": getattr(getattr(cfg, "updates", None), "mode", "manual"),
                "updates_channel": getattr(getattr(cfg, "updates", None), "channel", "prerelease"),
                "github_repo": getattr(getattr(cfg, "updates", None), "github_repo", "Ropfire/project-emerald-mind"),
            },
        }

    @router.get("/check-port")
    async def check_port(port: int = Query(..., ge=1024, le=65535)):
        cfg = config_provider()
        is_current = int(port) == int(cfg.server.port)
        return {"port": port, "free": True if is_current else _check_port_free(port), "is_current": is_current}

    @router.post("/test-llm")
    async def test_llm_connection(body: TestLLMRequest):
        now = time.monotonic()
        last = _LAST_LLM_TEST_TS.get("global", 0.0)
        if now - last < 3.0:
            raise HTTPException(status_code=429, detail="Подождите 3 секунды перед повторной проверкой.")
        _LAST_LLM_TEST_TS["global"] = now

        cfg = config_provider()
        prov = body.provider.strip().lower()
        api_key = body.api_key.strip()
        base_url = body.base_url.strip().rstrip("/")
        model = body.model.strip()

        if prov == "openrouter":
            base_url = base_url or cfg.llm.openrouter.base_url.rstrip("/")
            model = model or cfg.llm.openrouter.primary_model
            api_key = api_key or cfg.llm.openrouter.api_key
        elif prov == "kinetic":
            base_url = base_url or cfg.llm.kinetic.base_url.rstrip("/")
            model = model or cfg.llm.kinetic.primary_model
            api_key = api_key or cfg.llm.kinetic.api_key
        elif prov == "cliproxy":
            base_url = base_url or cfg.llm.cliproxy.base_url.rstrip("/")
            model = model or cfg.llm.cliproxy.primary_model
            api_key = api_key or cfg.llm.cliproxy.api_key
        elif prov == "openai_compatible":
            oc = getattr(cfg.llm, "openai_compatible", None)
            base_url = base_url or (oc.base_url.rstrip("/") if oc else "")
            model = model or (oc.primary_model if oc else "")
            api_key = api_key or (oc.api_key if oc else "")
        elif prov == "lmstudio":
            base_url = base_url or cfg.llm.lmstudio.base_url.rstrip("/")
            model = model or cfg.llm.lmstudio.local_model
            api_key = api_key or "lm-studio"
        else:
            raise HTTPException(status_code=400, detail=f"Неизвестный провайдер: {prov}")

        if not base_url or not model:
            return {"ok": False, "status": 0, "hint": "Заполните base_url и название модели."}
        if prov in ("openrouter", "kinetic") and not api_key:
            return {"ok": False, "status": 0, "hint": "Введите API-ключ для выбранного провайдера."}

        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": "Reply with one short word: ok"}],
            "max_tokens": 12,
            "temperature": 0.0,
        }
        proxy = body.proxy_url.strip() or os.getenv("HTTPS_PROXY") or os.getenv("HTTP_PROXY") or None
        client_kwargs: Dict[str, Any] = {"timeout": 15.0, "trust_env": True}
        if proxy:
            client_kwargs["proxy"] = proxy

        started = time.perf_counter()
        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                resp = await client.post(f"{base_url}/chat/completions", headers=headers, json=payload)
            latency_ms = round((time.perf_counter() - started) * 1000.0, 1)
            if resp.status_code >= 400:
                return {
                    "ok": False,
                    "status": resp.status_code,
                    "latency_ms": latency_ms,
                    "model": model,
                    "hint": _friendly_llm_hint(resp.status_code),
                }
            data = resp.json()
            reply = (((data.get("choices") or [{}])[0]).get("message") or {}).get("content", "")
            return {
                "ok": True,
                "status": resp.status_code,
                "latency_ms": latency_ms,
                "model": model,
                "reply_preview": str(reply).strip()[:60],
            }
        except httpx.TimeoutException:
            return {
                "ok": False,
                "status": 0,
                "latency_ms": round((time.perf_counter() - started) * 1000.0, 1),
                "model": model,
                "hint": "Таймаут (15с). Проверьте интернет, прокси или выберите более быструю модель.",
            }
        except Exception as exc:
            return {
                "ok": False,
                "status": 0,
                "latency_ms": round((time.perf_counter() - started) * 1000.0, 1),
                "model": model,
                "hint": f"Не удалось соединиться ({type(exc).__name__}). Проверьте адрес, интернет или прокси.",
            }

    @router.post("/test-mas")
    async def test_mas_connection(body: TestMASRequest):
        try:
            em_dir = _safe_validate_mas_submod(body.mas_dir)
        except ValueError as exc:
            return {"ok": False, "error": str(exc), "mas_running": is_mas_running()}

        installed = em_dir.is_dir() and (em_dir / "em_config.rpy").is_file()
        submod_ver = _extract_submod_version(em_dir) if installed else ""
        stale_rpyc = len(list(em_dir.rglob("*.rpyc"))) if em_dir.is_dir() else 0
        paired = False

        if body.write_pairing and installed:
            tok = os.getenv("MONIKA_API_TOKEN", "").strip()
            if tok:
                _atomic_write_text(em_dir / "api_token.txt", tok + "\n")
                paired = True
            if body.hotkeys is not None:
                prefs = {
                    "backend_port": int(body.backend_port or 23333),
                    "open_chat": str(body.hotkeys.get("open_chat") or ""),
                    "quick_hide": str(body.hotkeys.get("quick_hide") or ""),
                    "voice_ptt": str(body.hotkeys.get("voice_ptt") or ""),
                }
                _atomic_write_text(em_dir / "submod_prefs.json", json.dumps(prefs, ensure_ascii=False, indent=2))

        return {
            "ok": installed,
            "submod_installed": installed,
            "submod_path": str(em_dir),
            "submod_version": submod_ver,
            "stale_rpyc_count": stale_rpyc,
            "mas_running": is_mas_running(),
            "paired_token_written": paired,
            "token_file_exists": (em_dir / "api_token.txt").is_file(),
        }

    @router.post("/complete")
    async def complete_setup(body: SetupCompleteRequest):
        # Basic hotkey conflict check
        chosen_hks = [h.strip().lower() for h in (body.hotkey_open_chat, body.hotkey_quick_hide, body.hotkey_voice_ptt) if h.strip()]
        if len(chosen_hks) != len(set(chosen_hks)):
            raise HTTPException(status_code=400, detail="Горячие клавиши не должны совпадать между собой.")
        for hk in chosen_hks:
            if hk in _RESERVED_HOTKEYS:
                raise HTTPException(status_code=400, detail=f"Клавиша '{hk}' зарезервирована системой.")

        cfg_file = _cfg_path()
        raw_cfg: Dict[str, Any] = {}
        if cfg_file.is_file():
            raw_cfg = yaml.safe_load(cfg_file.read_text(encoding="utf-8")) or {}
        elif (BACKEND_DIR / "config.lite.yaml").is_file():
            raw_cfg = yaml.safe_load((BACKEND_DIR / "config.lite.yaml").read_text(encoding="utf-8")) or {}

        lang_clean = str(body.language or "ru").strip().lower()
        raw_cfg["language"] = lang_clean if lang_clean in ("ru", "en", "zh") else "ru"
        raw_cfg["profile"] = body.profile if body.profile in ("lite", "standard", "full") else "lite"
        raw_cfg["setup_completed"] = True
        raw_cfg.setdefault("server", {})["port"] = int(body.server_port)
        raw_cfg["player"] = {
            "name": body.player_name.strip(),
            "city": body.player_city.strip(),
            "timezone": body.player_timezone.strip() or "auto",
        }
        raw_cfg["persona_style"] = {
            "preset": body.style_preset if body.style_preset in ("canonical", "warm", "playful", "concise") else "canonical",
            "reply_length": body.reply_length if body.reply_length in ("short", "medium", "detailed") else "medium",
            "emoji_level": body.emoji_level if body.emoji_level in ("none", "light", "rich") else "light",
            "custom_instructions": body.custom_instructions.strip()[:2000],
        }
        raw_cfg["hotkeys"] = {
            "open_chat": body.hotkey_open_chat.strip(),
            "quick_hide": body.hotkey_quick_hide.strip(),
            "voice_ptt": body.hotkey_voice_ptt.strip(),
        }

        llm_sec = raw_cfg.setdefault("llm", {})
        prov = body.llm_provider.strip().lower()
        if prov not in ("openrouter", "kinetic", "cliproxy", "openai_compatible", "lmstudio"):
            raise HTTPException(status_code=400, detail=f"Неподдерживаемый провайдер: {prov}")
        llm_sec["default_provider"] = prov
        psec = llm_sec.setdefault(prov, {})
        if body.llm_base_url.strip():
            psec["base_url"] = body.llm_base_url.strip().rstrip("/")
        if body.llm_model.strip():
            model_key = "local_model" if prov == "lmstudio" else "primary_model"
            psec[model_key] = body.llm_model.strip()

        voice_sec = raw_cfg.setdefault("voice", {})
        voice_sec["silent_mode"] = bool(body.voice_silent_mode)
        if body.tts_url.strip():
            voice_sec["fish_audio_url"] = body.tts_url.strip()
        if body.stt_url.strip():
            voice_sec["stt_url"] = body.stt_url.strip()

        raw_cfg.setdefault("autonomy", {})["idle_enabled"] = bool(body.idle_enabled)
        raw_cfg.setdefault("perception", {})["enabled"] = bool(body.perception_enabled)
        raw_cfg.setdefault("perception", {})["allow_screenshots"] = bool(body.allow_screenshots)
        raw_cfg.setdefault("intimacy", {})["allow_18_plus"] = bool(body.allow_18_plus)

        upd_mode = body.updates_mode if body.updates_mode in ("manual", "notify", "off") else "manual"
        raw_cfg["updates"] = {
            "enabled": upd_mode == "notify",
            "mode": upd_mode,
            "channel": "stable" if body.updates_channel == "stable" else "prerelease",
            "github_repo": body.github_repo.strip() or "Ropfire/project-emerald-mind",
            "check_interval_hours": 24,
        }

        _atomic_write_text(cfg_file, yaml.safe_dump(raw_cfg, allow_unicode=True, sort_keys=False))

        # Update .env strictly for secrets/proxy (never store API keys inside config.yaml)
        env_updates: Dict[str, str] = {
            "MONIKA_VOICE_SILENT_MODE": "true" if body.voice_silent_mode else "false",
            "MONIKA_ALLOW_SCREENSHOTS": "true" if body.allow_screenshots else "false",
            "MONIKA_IDLE_ENABLED": "true" if body.idle_enabled else "false",
            "MONIKA_ALLOW_18_PLUS": "true" if body.allow_18_plus else "false",
        }
        env_key_name = _resolve_provider_env_key(prov)
        if env_key_name and body.llm_api_key.strip():
            env_updates[env_key_name] = body.llm_api_key.strip()
            os.environ[env_key_name] = body.llm_api_key.strip()
        proxy_clean = body.proxy_url.strip()
        env_updates["HTTPS_PROXY"] = proxy_clean
        env_updates["HTTP_PROXY"] = proxy_clean
        if proxy_clean:
            os.environ["HTTPS_PROXY"] = proxy_clean
            os.environ["HTTP_PROXY"] = proxy_clean
        else:
            os.environ.pop("HTTPS_PROXY", None)
            os.environ.pop("HTTP_PROXY", None)
        _update_env_file(_env_path(), env_updates)

        # Reload in-memory config & LLMClient immediately
        new_cfg = load_config(str(cfg_file))
        current_cfg = config_provider()
        for fld in ("language", "profile", "setup_completed", "player", "persona_style", "hotkeys", "updates", "server", "llm", "voice", "perception", "autonomy", "intimacy"):
            if hasattr(current_cfg, fld) and hasattr(new_cfg, fld):
                setattr(current_cfg, fld, getattr(new_cfg, fld))

        if callable(llm_client_provider):
            lc = llm_client_provider()
            if lc is not None and hasattr(lc, "reload_from_config"):
                await lc.reload_from_config(current_cfg)

        # Sync player name/city into memory_store if available
        if callable(memory_store_provider):
            ms = memory_store_provider()
            if ms is not None and hasattr(ms, "set_preference"):
                try:
                    if body.player_name.strip():
                        await ms.set_preference("player_name", body.player_name.strip())
                    if body.player_city.strip():
                        await ms.set_preference("player_city", body.player_city.strip())
                except Exception:
                    pass

        # Write MAS pairing preferences & token if valid folder provided
        mas_saved = False
        if body.mas_dir.strip():
            try:
                em_dir = _safe_validate_mas_submod(body.mas_dir)
                if em_dir.is_dir():
                    tok = os.getenv("MONIKA_API_TOKEN", "").strip()
                    if tok:
                        _atomic_write_text(em_dir / "api_token.txt", tok + "\n")
                    prefs = {
                        "backend_port": int(body.server_port),
                        "open_chat": body.hotkey_open_chat.strip(),
                        "quick_hide": body.hotkey_quick_hide.strip(),
                        "voice_ptt": body.hotkey_voice_ptt.strip(),
                    }
                    _atomic_write_text(em_dir / "submod_prefs.json", json.dumps(prefs, ensure_ascii=False, indent=2))
                    mas_saved = True
            except Exception:
                mas_saved = False

        return {
            "ok": True,
            "setup_completed": True,
            "profile": current_cfg.profile,
            "provider": current_cfg.llm.default_provider,
            "mas_prefs_saved": mas_saved,
        }

    return router


class LanguageUpdateRequest(BaseModel):
    language: str = Field(..., min_length=2, max_length=8)


def settings_language_router(config_provider: Callable[[], Any]) -> APIRouter:
    """Minimal GET/POST /api/settings/language router persisting runtime & YAML language."""
    r = APIRouter(prefix="/api/settings", tags=["settings"])
    supported = ("ru", "en", "zh")

    def _cfg_path() -> Path:
        env_p = os.getenv("MONIKA_CONFIG_PATH", "").strip()
        return Path(env_p) if env_p else (BACKEND_DIR / "config.yaml")

    @r.get("/language")
    async def get_language() -> Dict[str, Any]:
        cfg = config_provider()
        lang = str(getattr(cfg, "language", "ru") or "ru").strip().lower()
        if lang not in supported:
            lang = "ru"
        return {"language": lang, "supported": list(supported)}

    @r.post("/language")
    async def set_language(body: LanguageUpdateRequest) -> Dict[str, Any]:
        lang = str(body.language or "").strip().lower()
        if lang not in supported:
            raise HTTPException(status_code=400, detail=f"Unsupported language: {lang!r}. Allowed: ru, en, zh.")
        cfg = config_provider()
        if cfg is not None and hasattr(cfg, "language"):
            cfg.language = lang
        cfg_file = _cfg_path()
        raw_cfg: Dict[str, Any] = {}
        if cfg_file.is_file():
            try:
                loaded = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    raw_cfg = loaded
            except Exception:
                raw_cfg = {}
        raw_cfg["language"] = lang
        _atomic_write_text(cfg_file, yaml.safe_dump(raw_cfg, allow_unicode=True, sort_keys=False))
        return {"ok": True, "language": lang}

    return r
