"""FastAPI routes for flexible LLM/TTS profiles and voice references (/api/profiles/*)."""
from __future__ import annotations

import base64
from typing import Any, Callable, Dict, Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field


class LlmProfileUpsertRequest(BaseModel):
    id: Optional[str] = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    name: str = Field(..., min_length=1, max_length=80)
    provider: str = "openrouter"
    base_url: str = Field(..., min_length=8, max_length=512)
    model: str = Field(..., min_length=1, max_length=120)
    api_key: Optional[str] = None
    is_local: Optional[bool] = None


class LlmProfileProbeRequest(BaseModel):
    id: Optional[str] = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    provider: str = "openrouter"
    base_url: str = Field(..., min_length=8, max_length=512)
    model: str = ""
    api_key: Optional[str] = None


class LlmModelsFetchRequest(BaseModel):
    id: Optional[str] = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    provider: str = "openrouter"
    base_url: str = Field(..., min_length=8, max_length=512)
    api_key: Optional[str] = None


class TtsProfileUpsertRequest(BaseModel):
    id: Optional[str] = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    name: str = Field(..., min_length=1, max_length=80)
    engine: str = "fish_audio"
    endpoint_url: str = ""
    reference_id: str = ""
    speed: float = 1.0
    volume: float = 1.0
    mas_prefetch_mode: str = "all_blocking"


class BindingsUpdateRequest(BaseModel):
    llm_bindings: Optional[Dict[str, str]] = None
    tts_bindings: Optional[Dict[str, str]] = None
    allow_cloud_fallback: Optional[bool] = None
    auto_fallback_enabled: Optional[bool] = None
    fallback_profile_id: Optional[str] = None


class ApplyProfileRequest(BaseModel):
    channel: Optional[str] = None


class VoiceRefUploadRequest(BaseModel):
    filename: str = Field(..., min_length=5, max_length=64)
    wav_b64: str = Field(..., min_length=12)
    transcript: str = ""


class VoiceRefSyncRequest(BaseModel):
    node_upload_url: str = Field(..., min_length=8, max_length=512)


def profiles_router(
    *,
    manager_provider: Callable[[], Any],
    llm_client_provider: Optional[Callable[[], Any]] = None,
    voice_service_provider: Optional[Callable[[], Any]] = None,
) -> APIRouter:
    r = APIRouter(prefix="/api/profiles", tags=["profiles"])

    def _sync_runtime_clients(mgr: Any) -> None:
        from backend.profiles.manager import sync_runtime_profile_clients

        lc = llm_client_provider() if llm_client_provider is not None else None
        vs = voice_service_provider() if voice_service_provider is not None else None
        sync_runtime_profile_clients(mgr, llm_client=lc, voice_service=vs, force_silent_toggle=True)

    @r.get("/summary")
    async def get_summary() -> Dict[str, Any]:
        mgr = manager_provider()
        if mgr is None:
            return {"llm": {"profiles": []}, "tts": {"profiles": []}, "voice_refs": []}
        return mgr.summary()

    @r.post("/llm/probe")
    async def probe_llm(req: LlmProfileProbeRequest) -> Dict[str, Any]:
        mgr = manager_provider()
        if mgr is None:
            raise HTTPException(503, "ProfileManager unavailable")
        try:
            return await mgr.probe_llm_config(req.model_dump())
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @r.post("/llm/models")
    async def fetch_llm_models(req: LlmModelsFetchRequest) -> Dict[str, Any]:
        mgr = manager_provider()
        if mgr is None:
            raise HTTPException(503, "ProfileManager unavailable")
        try:
            return await mgr.list_llm_models(req.model_dump())
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @r.post("/llm")
    async def upsert_llm(req: LlmProfileUpsertRequest) -> Dict[str, Any]:
        mgr = manager_provider()
        if mgr is None:
            raise HTTPException(503, "ProfileManager unavailable")
        try:
            return mgr.upsert_llm_profile(req.model_dump())
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @r.delete("/llm/{profile_id}")
    async def delete_llm(profile_id: str) -> Dict[str, Any]:
        mgr = manager_provider()
        if mgr is None:
            raise HTTPException(503, "ProfileManager unavailable")
        return {"deleted": mgr.delete_llm_profile(profile_id)}

    @r.post("/tts")
    async def upsert_tts(req: TtsProfileUpsertRequest) -> Dict[str, Any]:
        mgr = manager_provider()
        if mgr is None:
            raise HTTPException(503, "ProfileManager unavailable")
        try:
            return mgr.upsert_tts_profile(req.model_dump())
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @r.delete("/tts/{profile_id}")
    async def delete_tts(profile_id: str) -> Dict[str, Any]:
        mgr = manager_provider()
        if mgr is None:
            raise HTTPException(503, "ProfileManager unavailable")
        return {"deleted": mgr.delete_tts_profile(profile_id)}

    @r.post("/bindings")
    async def update_bindings(req: BindingsUpdateRequest) -> Dict[str, Any]:
        mgr = manager_provider()
        if mgr is None:
            raise HTTPException(503, "ProfileManager unavailable")
        res = mgr.update_bindings(**req.model_dump())
        _sync_runtime_clients(mgr)
        return res

    @r.post("/{kind}/{profile_id}/test")
    async def test_profile(kind: str, profile_id: str) -> Dict[str, Any]:
        if kind not in ("llm", "tts"):
            raise HTTPException(400, "Invalid profile kind")
        mgr = manager_provider()
        if mgr is None:
            raise HTTPException(503, "ProfileManager unavailable")
        try:
            return await mgr.test_profile(kind, profile_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc

    @r.post("/{kind}/{profile_id}/apply")
    async def apply_profile(kind: str, profile_id: str, req: Optional[ApplyProfileRequest] = None) -> Dict[str, Any]:
        if kind not in ("llm", "tts"):
            raise HTTPException(400, "Invalid profile kind")
        mgr = manager_provider()
        if mgr is None:
            raise HTTPException(503, "ProfileManager unavailable")
        try:
            res = await mgr.apply_and_verify(kind, profile_id, channel=req.channel if req else None)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        if not res.get("applied"):
            raise HTTPException(502, res.get("reason") or "Profile probe failed")
        _sync_runtime_clients(mgr)
        return res

    @r.get("/voice-refs")
    async def list_voice_refs() -> Dict[str, Any]:
        mgr = manager_provider()
        if mgr is None:
            return {"refs": []}
        return {"refs": mgr.voice_refs.list_references()}

    @r.post("/voice-refs")
    async def upload_voice_ref(req: VoiceRefUploadRequest) -> Dict[str, Any]:
        mgr = manager_provider()
        if mgr is None:
            raise HTTPException(503, "ProfileManager unavailable")
        try:
            raw = base64.b64decode(req.wav_b64, validate=True)
            return mgr.voice_refs.save_reference(filename=req.filename, raw_bytes=raw, transcript=req.transcript)
        except Exception as exc:
            raise HTTPException(400, str(exc)) from exc

    @r.get("/voice-refs/{ref_id}/audio")
    async def get_voice_ref_audio(ref_id: str) -> Response:
        mgr = manager_provider()
        if mgr is None:
            raise HTTPException(503, "ProfileManager unavailable")
        try:
            raw = mgr.voice_refs.get_reference_bytes(ref_id)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if raw is None:
            raise HTTPException(404, "Voice reference not found")
        return Response(content=raw, media_type="audio/wav")

    @r.delete("/voice-refs/{ref_id}")
    async def delete_voice_ref(ref_id: str) -> Dict[str, Any]:
        mgr = manager_provider()
        if mgr is None:
            raise HTTPException(503, "ProfileManager unavailable")
        return {"deleted": mgr.voice_refs.delete_reference(ref_id)}

    @r.post("/voice-refs/{ref_id}/sync-node")
    async def sync_voice_ref_to_node(ref_id: str, req: VoiceRefSyncRequest) -> Dict[str, Any]:
        mgr = manager_provider()
        if mgr is None:
            raise HTTPException(503, "ProfileManager unavailable")
        try:
            return await mgr.voice_refs.sync_ref_to_tts_node(ref_id, req.node_upload_url)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc

    return r
