"""ProfileManager & VoiceRefManager for hot-validated LLM/TTS profiles, channel bindings, and metrics."""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Sequence

import httpx

from backend.profiles.validators import (
    DEFAULT_ALLOWED_LAN_ENDPOINTS,
    mask_secret,
    sanitize_wav_filename,
    validate_endpoint_url,
    validate_wav_reference,
)
from backend.security.action_log import log_action

logger = logging.getLogger("monika.profiles")

LOCAL_PROVIDERS = {"lmstudio", "ollama", "local"}
CLOUD_PROVIDERS = {"cliproxy", "kinetic", "openrouter", "openai", "custom_cloud"}


def _default_llm_state() -> Dict[str, Any]:
    return {
        "active_profile_id": "openrouter_default",
        "allow_cloud_fallback": False,  # Strict invariant: never silently leak local -> cloud
        "auto_fallback_enabled": False,
        "fallback_profile_id": None,
        "channel_bindings": {
            "mas": "openrouter_default",
            "telegram": "openrouter_default",
            "background": "openrouter_default",
        },
        "profiles": {
            "openrouter_default": {
                "id": "openrouter_default",
                "name": "OpenRouter",
                "provider": "openrouter",
                "base_url": "https://openrouter.ai/api/v1",
                "model": "deepseek/deepseek-chat",
                "api_key": "",
                "is_local": False,
                "builtin": True,
            },
            "lmstudio_local": {
                "id": "lmstudio_local",
                "name": "LM Studio Local",
                "provider": "lmstudio",
                "base_url": "http://127.0.0.1:1234/v1",
                "model": "local-model",
                "api_key": "",
                "is_local": True,
                "builtin": True,
            },
        },
    }


def _default_tts_state() -> Dict[str, Any]:
    return {
        "active_profile_id": "fish_pc_default",
        "channel_bindings": {
            "mas": "fish_pc_default",
            "telegram": "fish_pc_default",
            "background": "fish_pc_default",
            "night_tts": "silent_profile",
            "game_offload_tts": "qwen_srv_06b",
        },
        "profiles": {
            "fish_pc_default": {
                "id": "fish_pc_default",
                "name": "Fish Audio / Qwen3-TTS (локально)",
                "engine": "fish_audio",
                "endpoint_url": "http://127.0.0.1:7865/v1/tts",
                "reference_id": "monika_default",
                "speed": 1.0,
                "volume": 1.0,
                "mas_prefetch_mode": "all_blocking",
                "builtin": True,
            },
            "qwen_srv_06b": {
                "id": "qwen_srv_06b",
                "name": "Qwen3-TTS 0.6B (резервный)",
                "engine": "qwen3_tts",
                "endpoint_url": "http://127.0.0.1:7865/v1/tts",
                "reference_id": "monika_default",
                "speed": 1.0,
                "volume": 0.9,
                "mas_prefetch_mode": "first_then_bg",
                "builtin": True,
            },
            "silent_profile": {
                "id": "silent_profile",
                "name": "Silent (Без голоса)",
                "engine": "silent",
                "endpoint_url": "",
                "reference_id": "",
                "speed": 1.0,
                "volume": 0.0,
                "mas_prefetch_mode": "first_then_bg",
                "builtin": True,
            },
        },
    }


class VoiceRefManager:
    """Manages validated .wav voice references, transcripts, and explicit node upload / inline delivery."""

    def __init__(
        self,
        refs_dir: str | Path = "personal/voice_refs",
        *,
        builtin_voices_dir: Optional[str | Path] = None,
        allowed_lan_endpoints: Optional[Sequence[str]] = None,
        http_post: Optional[Callable[..., Any]] = None,
    ) -> None:
        self.refs_dir = Path(refs_dir)
        self.refs_dir.mkdir(parents=True, exist_ok=True)
        self.meta_path = self.refs_dir / "refs_meta.json"
        self.builtin_voices_dir = Path(builtin_voices_dir) if builtin_voices_dir else None
        self.allowed_lan_endpoints = list(allowed_lan_endpoints) if allowed_lan_endpoints is not None else None
        self._http_post = http_post
        self._meta: Dict[str, Dict[str, Any]] = self._load_meta()

    def _load_meta(self) -> Dict[str, Dict[str, Any]]:
        if self.meta_path.exists():
            try:
                data = json.loads(self.meta_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
        return {}

    def _save_meta(self) -> None:
        self.meta_path.write_text(json.dumps(self._meta, ensure_ascii=False, indent=2), encoding="utf-8")

    def save_reference(self, *, filename: str, raw_bytes: bytes, transcript: str = "") -> Dict[str, Any]:
        info = validate_wav_reference(filename, raw_bytes)
        clean_name = info["filename"]
        target = (self.refs_dir / clean_name).resolve()
        if not target.is_relative_to(self.refs_dir.resolve()):
            raise ValueError("Invalid target path for voice reference")
        target.write_bytes(raw_bytes)
        ref_id = info["ref_id"]
        entry = {
            **info,
            "transcript": (transcript or "").strip()[:1000],
            "synced_nodes": {},
        }
        self._meta[ref_id] = entry
        self._save_meta()
        return dict(entry)

    def update_transcript(self, ref_id: str, transcript: str) -> Dict[str, Any]:
        if ref_id not in self._meta:
            raise KeyError(f"Voice reference not found: {ref_id}")
        self._meta[ref_id]["transcript"] = (transcript or "").strip()[:1000]
        self._save_meta()
        return dict(self._meta[ref_id])

    def list_references(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        seen = set()
        for rid, meta in self._meta.items():
            wav_p = self.refs_dir / meta.get("filename", f"{rid}.wav")
            if wav_p.is_file():
                seen.add(rid)
                out.append({**meta, "source": "personal"})
        for wav_p in sorted(self.refs_dir.glob("*.wav")):
            rid = wav_p.stem
            if rid not in seen:
                out.append({"ref_id": rid, "filename": wav_p.name, "transcript": "", "size_bytes": wav_p.stat().st_size, "source": "personal"})
        if self.builtin_voices_dir and self.builtin_voices_dir.is_dir():
            for wav_p in sorted(self.builtin_voices_dir.glob("*.wav")):
                out.append({"ref_id": wav_p.stem, "filename": wav_p.name, "transcript": "", "size_bytes": wav_p.stat().st_size, "source": "builtin"})
        return out

    def get_reference_bytes(self, ref_id: str) -> Optional[bytes]:
        clean = sanitize_wav_filename(f"{ref_id}.wav")
        target = (self.refs_dir / clean).resolve()
        if target.is_relative_to(self.refs_dir.resolve()) and target.is_file():
            return target.read_bytes()
        if self.builtin_voices_dir:
            bt = (self.builtin_voices_dir / clean).resolve()
            if bt.is_relative_to(self.builtin_voices_dir.resolve()) and bt.is_file():
                return bt.read_bytes()
        return None

    def delete_reference(self, ref_id: str) -> bool:
        meta = self._meta.pop(ref_id, None)
        self._save_meta()
        fname = meta.get("filename") if meta else f"{ref_id}.wav"
        try:
            clean = sanitize_wav_filename(fname)
        except ValueError:
            return False
        target = (self.refs_dir / clean).resolve()
        if target.is_relative_to(self.refs_dir.resolve()) and target.is_file():
            target.unlink()
            return True
        return bool(meta)

    def build_inline_ref_payload(self, ref_id: str) -> Optional[Dict[str, Any]]:
        raw = self.get_reference_bytes(ref_id)
        if raw is None:
            return None
        meta = self._meta.get(ref_id, {})
        return {
            "reference_id": ref_id,
            "reference_audio_b64": base64.b64encode(raw).decode("ascii"),
            "reference_text": str(meta.get("transcript") or ""),
            "sha256": meta.get("sha256") or "",
        }

    async def sync_ref_to_tts_node(self, ref_id: str, node_upload_url: str, *, auth_token: Optional[str] = None) -> Dict[str, Any]:
        validate_endpoint_url(node_upload_url, allowed_lan_endpoints=self.allowed_lan_endpoints)
        raw = self.get_reference_bytes(ref_id)
        if raw is None:
            raise FileNotFoundError(f"Reference WAV not found: {ref_id}")
        meta = self._meta.get(ref_id, {})
        payload = {
            "ref_id": ref_id,
            "filename": meta.get("filename") or f"{ref_id}.wav",
            "transcript": str(meta.get("transcript") or ""),
            "sha256": meta.get("sha256") or "",
            "wav_b64": base64.b64encode(raw).decode("ascii"),
        }
        headers = {"Authorization": f"Bearer {auth_token}"} if auth_token else {}
        if self._http_post is not None:
            resp = await self._http_post(node_upload_url, json=payload, headers=headers)
        else:
            async with httpx.AsyncClient(timeout=15.0, trust_env=False) as cli:
                resp = await cli.post(node_upload_url, json=payload, headers=headers)
        ok = getattr(resp, "status_code", 500) < 300
        if ok and ref_id in self._meta:
            self._meta[ref_id].setdefault("synced_nodes", {})[node_upload_url] = meta.get("sha256", "ok")
            self._save_meta()
        return {"ok": ok, "status_code": getattr(resp, "status_code", 0), "sha256": meta.get("sha256", "")}


class ProfileManager:
    """Manages LLM & TTS profiles with key masking, LAN SSRF allowlist, metrics, and atomic verify-before-apply."""

    def __init__(
        self,
        data_dir: str | Path = "backend/data",
        *,
        refs_dir: str | Path = "personal/voice_refs",
        allowed_lan_endpoints: Optional[Sequence[str]] = None,
        probe_llm: Optional[Callable[[Dict[str, Any]], Any]] = None,
        probe_tts: Optional[Callable[[Dict[str, Any]], Any]] = None,
        fetch_models: Optional[Callable[[Dict[str, Any]], Any]] = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.llm_path = self.data_dir / "llm_profiles.json"
        self.tts_path = self.data_dir / "tts_profiles.json"
        self.allowed_lan_endpoints = list(allowed_lan_endpoints) if allowed_lan_endpoints is not None else None
        self._probe_llm = probe_llm
        self._probe_tts = probe_tts
        self._fetch_models = fetch_models

        self.llm_state: Dict[str, Any] = self._load_or_init(self.llm_path, _default_llm_state)
        self.tts_state: Dict[str, Any] = self._load_or_init(self.tts_path, _default_tts_state)
        self.voice_refs = VoiceRefManager(refs_dir=refs_dir, allowed_lan_endpoints=self.allowed_lan_endpoints)

        # Rolling 20-call telemetry per profile_id
        self._metrics: Dict[str, Deque[tuple[float, bool]]] = {}
        self._failure_streaks: Dict[str, int] = {}

    def _load_or_init(self, path: Path, default_factory: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and "profiles" in data:
                    return data
            except Exception:
                pass
        state = default_factory()
        path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        return state

    def _save_llm(self) -> None:
        self.llm_path.write_text(json.dumps(self.llm_state, ensure_ascii=False, indent=2), encoding="utf-8")

    def _save_tts(self) -> None:
        self.tts_path.write_text(json.dumps(self.tts_state, ensure_ascii=False, indent=2), encoding="utf-8")

    def record_call_metric(self, profile_id: str, *, latency_ms: float, success: bool) -> Optional[str]:
        """Record call latency/status into 20-call rolling window and check explicit fallback threshold (2 errors)."""
        dq = self._metrics.setdefault(profile_id, deque(maxlen=20))
        dq.append((max(0.0, float(latency_ms)), bool(success)))
        if success:
            self._failure_streaks[profile_id] = 0
            return None

        self._failure_streaks[profile_id] = self._failure_streaks.get(profile_id, 0) + 1
        if (
            self._failure_streaks[profile_id] >= 2
            and self.llm_state.get("auto_fallback_enabled")
            and self.llm_state.get("active_profile_id") == profile_id
        ):
            fb_id = self.llm_state.get("fallback_profile_id")
            if fb_id and fb_id in self.llm_state["profiles"] and fb_id != profile_id:
                cur_prof = self.llm_state["profiles"].get(profile_id, {})
                fb_prof = self.llm_state["profiles"].get(fb_id, {})
                cur_local = bool(cur_prof.get("is_local") or str(cur_prof.get("provider", "")).lower() in LOCAL_PROVIDERS)
                fb_cloud = not bool(fb_prof.get("is_local") or str(fb_prof.get("provider", "")).lower() in LOCAL_PROVIDERS)
                if cur_local and fb_cloud and not bool(self.llm_state.get("allow_cloud_fallback", False)):
                    logger.warning("Blocked silent fallback from local profile %s to cloud %s", profile_id, fb_id)
                    return None
                self.llm_state["active_profile_id"] = fb_id
                self._save_llm()
                self._failure_streaks[profile_id] = 0
                return str(fb_id)
        return None

    def get_profile_metrics(self, profile_id: str) -> Dict[str, Any]:
        dq = self._metrics.get(profile_id)
        if not dq:
            return {"calls": 0, "avg_ms": 0.0, "error_rate": 0.0}
        calls = len(dq)
        avg_ms = sum(ms for ms, _ in dq) / float(calls)
        errs = sum(1 for _, ok in dq if not ok)
        return {"calls": calls, "avg_ms": round(avg_ms, 1), "error_rate": round(errs / float(calls), 3)}

    def _public_llm_profile(self, prof: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(prof)
        raw_key = out.pop("api_key", "")
        out["api_key_masked"] = mask_secret(raw_key)
        out["has_api_key"] = bool(raw_key)
        out["metrics"] = self.get_profile_metrics(str(out["id"]))
        return out

    def _public_tts_profile(self, prof: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(prof)
        out["metrics"] = self.get_profile_metrics(str(out["id"]))
        return out

    def summary(self) -> Dict[str, Any]:
        return {
            "llm": {
                "active_profile_id": self.llm_state["active_profile_id"],
                "allow_cloud_fallback": bool(self.llm_state.get("allow_cloud_fallback", False)),
                "auto_fallback_enabled": bool(self.llm_state.get("auto_fallback_enabled", False)),
                "fallback_profile_id": self.llm_state.get("fallback_profile_id"),
                "channel_bindings": dict(self.llm_state.get("channel_bindings") or {}),
                "profiles": [self._public_llm_profile(p) for p in self.llm_state["profiles"].values()],
            },
            "tts": {
                "active_profile_id": self.tts_state["active_profile_id"],
                "channel_bindings": dict(self.tts_state.get("channel_bindings") or {}),
                "profiles": [self._public_tts_profile(p) for p in self.tts_state["profiles"].values()],
            },
            "voice_refs": self.voice_refs.list_references(),
        }

    def upsert_llm_profile(self, data: Dict[str, Any]) -> Dict[str, Any]:
        url = validate_endpoint_url(str(data["base_url"]), allowed_lan_endpoints=self.allowed_lan_endpoints)
        pid = str(data.get("id") or f"llm_{uuid.uuid4().hex[:8]}").strip()
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", pid):
            raise ValueError(f"Invalid profile id: {pid!r}")
        existing = self.llm_state["profiles"].get(pid, {})
        api_key = data.get("api_key")
        if api_key is None or str(api_key).strip() == "" or "***" in str(api_key):
            api_key = existing.get("api_key", "")
        prov = str(data.get("provider") or "openrouter").strip().lower()
        is_local = bool(data.get("is_local")) if data.get("is_local") is not None else (prov in LOCAL_PROVIDERS)
        prof = {
            "id": pid,
            "name": str(data.get("name") or pid)[:80],
            "provider": prov,
            "base_url": url,
            "model": str(data.get("model") or "").strip()[:120],
            "api_key": str(api_key or "").strip(),
            "is_local": is_local,
            "builtin": bool(existing.get("builtin", False)),
        }
        self.llm_state["profiles"][pid] = prof
        self._save_llm()
        return self._public_llm_profile(prof)

    def delete_llm_profile(self, profile_id: str) -> bool:
        if profile_id == self.llm_state["active_profile_id"] or profile_id not in self.llm_state["profiles"]:
            return False
        del self.llm_state["profiles"][profile_id]
        bindings = self.llm_state.get("channel_bindings") or {}
        for ch, target in list(bindings.items()):
            if target == profile_id:
                bindings[ch] = self.llm_state["active_profile_id"]
        if self.llm_state.get("fallback_profile_id") == profile_id:
            self.llm_state["fallback_profile_id"] = None
        self._save_llm()
        return True

    async def probe_llm_config(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """SSRF-safe inline connection probe without persisting profile or exposing secrets."""
        started = time.perf_counter()
        url = validate_endpoint_url(str(data.get("base_url") or ""), allowed_lan_endpoints=self.allowed_lan_endpoints)
        pid = str(data.get("id") or "").strip()
        existing = self.llm_state["profiles"].get(pid, {}) if pid else {}
        prov = str(data.get("provider") or existing.get("provider") or "openrouter").strip().lower()
        raw_key = data.get("api_key")
        if raw_key is None or str(raw_key).strip() == "" or "***" in str(raw_key):
            eff_key = str(existing.get("api_key") or "").strip()
        else:
            eff_key = str(raw_key).strip()
        if not eff_key and prov in ("cliproxy", "kinetic"):
            eff_key = str(os.environ.get("CLIPROXY_API_KEY") or "").strip()
        prof = {
            "id": pid or "probe",
            "provider": prov,
            "base_url": url,
            "model": str(data.get("model") or existing.get("model") or "").strip(),
            "api_key": eff_key,
        }
        try:
            if self._probe_llm is not None:
                res = await self._probe_llm(dict(prof))
                ok = bool(res.get("ok", True)) if isinstance(res, dict) else bool(res)
                err = str(res.get("error") or "") if isinstance(res, dict) and not ok else ""
            else:
                headers = {"Authorization": f"Bearer {eff_key}"} if eff_key else {}
                async with httpx.AsyncClient(timeout=8.0, trust_env=False) as cli:
                    r = await cli.get(f"{url}/models", headers=headers)
                    ok = r.status_code < 400
                    err = "" if ok else f"HTTP {r.status_code}"
            ms = round((time.perf_counter() - started) * 1000.0, 1)
            if eff_key and err:
                err = err.replace(eff_key, "***")
            return {"ok": ok, "latency_ms": ms, "error": err or None}
        except Exception as exc:
            ms = round((time.perf_counter() - started) * 1000.0, 1)
            msg = str(exc)
            if eff_key:
                msg = msg.replace(eff_key, "***")
            return {"ok": False, "latency_ms": ms, "error": msg[:240]}

    async def list_llm_models(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """SSRF-safe fetch of GET {base_url}/models returning sorted unique IDs with key redaction."""
        url = validate_endpoint_url(str(data.get("base_url") or ""), allowed_lan_endpoints=self.allowed_lan_endpoints)
        pid = str(data.get("id") or "").strip()
        existing = self.llm_state["profiles"].get(pid, {}) if pid else {}
        prov = str(data.get("provider") or existing.get("provider") or "openrouter").strip().lower()
        raw_key = data.get("api_key")
        if raw_key is None or str(raw_key).strip() == "" or "***" in str(raw_key):
            eff_key = str(existing.get("api_key") or "").strip()
        else:
            eff_key = str(raw_key).strip()
        if not eff_key and prov in ("cliproxy", "kinetic"):
            eff_key = str(os.environ.get("CLIPROXY_API_KEY") or "").strip()
        req_ctx = {
            "id": pid or "models",
            "provider": prov,
            "base_url": url,
            "api_key": eff_key,
        }

        def _extract_ids(payload: Any) -> List[str]:
            items: List[Any] = []
            if isinstance(payload, dict):
                if isinstance(payload.get("data"), list):
                    items = payload["data"]
                elif isinstance(payload.get("models"), list):
                    items = payload["models"]
            elif isinstance(payload, list):
                items = payload
            ids = set()
            for item in items:
                if isinstance(item, dict):
                    mid = str(item.get("id") or item.get("name") or "").strip()
                else:
                    mid = str(item or "").strip()
                if mid:
                    ids.add(mid)
            return sorted(ids)

        try:
            if self._fetch_models is not None:
                res = await self._fetch_models(dict(req_ctx))
                if isinstance(res, dict):
                    if res.get("ok") is False:
                        err = str(res.get("error") or "failed")
                        if eff_key:
                            err = err.replace(eff_key, "***")
                        return {"ok": False, "models": [], "error": err[:240]}
                    models = _extract_ids(res if ("data" in res or "models" in res) else {"data": []})
                else:
                    models = _extract_ids(res)
                return {"ok": True, "models": models, "error": None}

            headers = {"Authorization": f"Bearer {eff_key}"} if eff_key else {}
            async with httpx.AsyncClient(timeout=10.0, trust_env=False) as cli:
                r = await cli.get(f"{url}/models", headers=headers)
                if r.status_code >= 400:
                    err = f"HTTP {r.status_code}"
                    if eff_key:
                        err = err.replace(eff_key, "***")
                    return {"ok": False, "models": [], "error": err}
                payload = r.json()
            return {"ok": True, "models": _extract_ids(payload), "error": None}
        except Exception as exc:
            msg = str(exc)
            if eff_key:
                msg = msg.replace(eff_key, "***")
            return {"ok": False, "models": [], "error": msg[:240]}

    def upsert_tts_profile(self, data: Dict[str, Any]) -> Dict[str, Any]:
        engine = str(data.get("engine") or "fish_audio").strip().lower()
        ep_url = str(data.get("endpoint_url") or "").strip()
        if engine != "silent" and ep_url:
            ep_url = validate_endpoint_url(ep_url, allowed_lan_endpoints=self.allowed_lan_endpoints)
        pid = str(data.get("id") or f"tts_{uuid.uuid4().hex[:8]}").strip()
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", pid):
            raise ValueError(f"Invalid profile id: {pid!r}")
        existing = self.tts_state["profiles"].get(pid, {})
        prof = {
            "id": pid,
            "name": str(data.get("name") or pid)[:80],
            "engine": engine,
            "endpoint_url": ep_url,
            "reference_id": str(data.get("reference_id") or "").strip()[:80],
            "speed": max(0.5, min(2.0, float(data.get("speed", 1.0)))),
            "volume": max(0.0, min(2.0, float(data.get("volume", 1.0)))),
            "mas_prefetch_mode": str(data.get("mas_prefetch_mode") or "all_blocking"),
            "builtin": bool(existing.get("builtin", False)),
        }
        self.tts_state["profiles"][pid] = prof
        self._save_tts()
        return self._public_tts_profile(prof)

    def delete_tts_profile(self, profile_id: str) -> bool:
        if profile_id == self.tts_state["active_profile_id"] or profile_id not in self.tts_state["profiles"]:
            return False
        del self.tts_state["profiles"][profile_id]
        self._save_tts()
        return True

    def update_bindings(self, *, llm_bindings: Optional[Dict[str, str]] = None, tts_bindings: Optional[Dict[str, str]] = None, allow_cloud_fallback: Optional[bool] = None, auto_fallback_enabled: Optional[bool] = None, fallback_profile_id: Optional[str] = None) -> Dict[str, Any]:
        if llm_bindings:
            for ch, pid in llm_bindings.items():
                if pid in self.llm_state["profiles"]:
                    self.llm_state["channel_bindings"][ch] = pid
        if tts_bindings:
            for ch, pid in tts_bindings.items():
                if pid in self.tts_state["profiles"]:
                    self.tts_state["channel_bindings"][ch] = pid
        if allow_cloud_fallback is not None:
            self.llm_state["allow_cloud_fallback"] = bool(allow_cloud_fallback)
        if auto_fallback_enabled is not None:
            self.llm_state["auto_fallback_enabled"] = bool(auto_fallback_enabled)
        if fallback_profile_id is not None:
            self.llm_state["fallback_profile_id"] = fallback_profile_id or None
            self._failure_streaks.clear()
        self._save_llm()
        self._save_tts()
        return self.summary()

    def get_for_channel(self, kind: str, channel: str = "mas") -> Optional[Dict[str, Any]]:
        if kind == "llm":
            pid = (self.llm_state.get("channel_bindings") or {}).get(channel) or self.llm_state["active_profile_id"]
            return self.llm_state["profiles"].get(pid) or self.llm_state["profiles"].get(self.llm_state["active_profile_id"])
        pid = (self.tts_state.get("channel_bindings") or {}).get(channel) or self.tts_state["active_profile_id"]
        return self.tts_state["profiles"].get(pid) or self.tts_state["profiles"].get(self.tts_state["active_profile_id"])

    async def test_profile(self, kind: str, profile_id: str) -> Dict[str, Any]:
        started = time.perf_counter()
        if kind == "llm":
            prof = self.llm_state["profiles"].get(profile_id)
            if not prof:
                raise KeyError(f"LLM profile not found: {profile_id}")
            try:
                validate_endpoint_url(prof["base_url"], allowed_lan_endpoints=self.allowed_lan_endpoints)
                if self._probe_llm is not None:
                    res = await self._probe_llm(dict(prof))
                    ok = bool(res.get("ok", True)) if isinstance(res, dict) else bool(res)
                else:
                    eff_key = str(prof.get("api_key") or "").strip()
                    if not eff_key and str(prof.get("provider") or "").strip().lower() in ("cliproxy", "kinetic"):
                        eff_key = str(os.environ.get("CLIPROXY_API_KEY") or "").strip()
                    headers = {"Authorization": f"Bearer {eff_key}"} if eff_key else {}
                    async with httpx.AsyncClient(timeout=8.0, trust_env=False) as cli:
                        r = await cli.get(f"{prof['base_url']}/models", headers=headers)
                        ok = r.status_code < 400
                ms = round((time.perf_counter() - started) * 1000.0, 1)
                self.record_call_metric(profile_id, latency_ms=ms, success=ok)
                return {"ok": ok, "ttft_ms": ms, "profile_id": profile_id}
            except Exception as exc:
                ms = round((time.perf_counter() - started) * 1000.0, 1)
                self.record_call_metric(profile_id, latency_ms=ms, success=False)
                return {"ok": False, "ttft_ms": ms, "profile_id": profile_id, "error": str(exc)}

        prof = self.tts_state["profiles"].get(profile_id)
        if not prof:
            raise KeyError(f"TTS profile not found: {profile_id}")
        if prof.get("engine") == "silent":
            return {"ok": True, "latency_ms": 0.0, "profile_id": profile_id, "silent": True}
        try:
            validate_endpoint_url(prof["endpoint_url"], allowed_lan_endpoints=self.allowed_lan_endpoints)
            if self._probe_tts is not None:
                res = await self._probe_tts(dict(prof))
                ok = bool(res.get("ok", True)) if isinstance(res, dict) else bool(res)
            else:
                async with httpx.AsyncClient(timeout=8.0, trust_env=False) as cli:
                    r = await cli.post(prof["endpoint_url"], json={"text": "Проверка голоса Моники", "format": "wav", "reference_id": prof.get("reference_id") or None})
                    ok = r.status_code < 400 and len(r.content) > 0
            ms = round((time.perf_counter() - started) * 1000.0, 1)
            self.record_call_metric(profile_id, latency_ms=ms, success=ok)
            return {"ok": ok, "latency_ms": ms, "profile_id": profile_id}
        except Exception as exc:
            ms = round((time.perf_counter() - started) * 1000.0, 1)
            self.record_call_metric(profile_id, latency_ms=ms, success=False)
            return {"ok": False, "latency_ms": ms, "profile_id": profile_id, "error": str(exc)}

    async def apply_and_verify(self, kind: str, profile_id: str, *, channel: Optional[str] = None) -> Dict[str, Any]:
        """Atomically verify connectivity BEFORE switching active profile; preserves previous profile on failure."""
        test_res = await self.test_profile(kind, profile_id)
        if not test_res.get("ok"):
            return {"applied": False, "reason": test_res.get("error") or "probe_failed", "test": test_res}

        if kind == "llm":
            self.llm_state["active_profile_id"] = profile_id
            if channel:
                self.llm_state["channel_bindings"][channel] = profile_id
            else:
                self.llm_state["channel_bindings"]["mas"] = profile_id
            self._save_llm()
        else:
            self.tts_state["active_profile_id"] = profile_id
            if channel:
                self.tts_state["channel_bindings"][channel] = profile_id
            else:
                self.tts_state["channel_bindings"]["mas"] = profile_id
            self._save_tts()

        log_action("profiles", f"profiles.apply_{kind}", actor="user", details={"profile_id": profile_id, "channel": channel or "default"})
        if kind == "llm":
            me = getattr(self, "milestone_engine", None)
            if me is not None and hasattr(me, "record_capability_success"):
                try:
                    await me.record_capability_success(
                        "dev_model_upgrade",
                        channel=channel or "dashboard",
                        context_meta={"profile_id": profile_id},
                    )
                except Exception:
                    pass
        return {"applied": True, "profile_id": profile_id, "test": test_res}

    def export_diagnostics(self) -> Dict[str, Any]:
        """Secret-free profile telemetry snapshot for МониДоктор."""
        return self.summary()


def sync_runtime_profile_clients(
    profile_manager: Any,
    *,
    llm_client: Any = None,
    voice_service: Any = None,
    force_silent_toggle: bool = False,
    channel: str = "mas",
) -> None:
    """Apply persisted or freshly activated LLM/TTS profiles to live runtime clients."""
    if profile_manager is None:
        return
    if llm_client is not None:
        llm_client.profile_manager = profile_manager
    if voice_service is not None:
        voice_service.profile_manager = profile_manager
        active_tts = profile_manager.get_for_channel("tts", channel)
        if isinstance(active_tts, dict):
            if hasattr(voice_service, "apply_tts_profile"):
                voice_service.apply_tts_profile(active_tts, toggle_silent=force_silent_toggle)
            else:
                voice_service.active_profile_id = str(active_tts.get("id") or "default")
                if active_tts.get("engine") == "silent" and hasattr(voice_service, "set_silent_mode"):
                    voice_service.set_silent_mode(True)
                elif force_silent_toggle and hasattr(voice_service, "set_silent_mode"):
                    voice_service.set_silent_mode(False)
                if active_tts.get("endpoint_url"):
                    voice_service.fish_audio_url = str(active_tts["endpoint_url"])
                if active_tts.get("reference_id"):
                    voice_service.default_reference_id = str(active_tts["reference_id"])
