"""FastAPI routes for Wave 5.5 Gaming Core, Smart Observer, Resource Arbiter, MAS emptydesk & OpenAI Game Gateway."""
from __future__ import annotations

from collections.abc import Mapping
import logging
import os
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from backend.api.deps import api_credentials_valid
from backend.gaming.openai_gateway import GatewayBudgetExceededError
from backend.perception.transport import telemetry_credentials_valid

logger = logging.getLogger("monika.api.gaming")


def _dep(deps: Any, name: str, default: Any = None) -> Any:
    if deps is None:
        return default
    if isinstance(deps, Mapping):
        return deps.get(name, default)
    val = getattr(deps, name, default)
    if val is not None:
        return val
    getter = getattr(deps, "get", None)
    if callable(getter):
        return getter(name, default)
    return default


def _require_telemetry_or_api_token(
    authorization: Optional[str] = Header(default=None),
    monika_api_token: Optional[str] = Cookie(default=None),
) -> None:
    api_token = os.getenv("MONIKA_API_TOKEN", "").strip()
    tel_token = os.getenv("MONIKA_TELEMETRY_TOKEN", "").strip()
    if not api_token and len(tel_token) < 32:
        return
    if len(tel_token) >= 32 and telemetry_credentials_valid(authorization):
        return
    if api_token and api_credentials_valid(authorization, monika_api_token):
        return
    if not authorization and not monika_api_token:
        raise HTTPException(status_code=401, detail="Unauthorized")
    raise HTTPException(status_code=401, detail="Invalid gaming credentials")


def _require_api_auth(
    authorization: Optional[str] = Header(default=None),
    monika_api_token: Optional[str] = Cookie(default=None),
) -> None:
    if not api_credentials_valid(authorization, monika_api_token):
        raise HTTPException(status_code=401, detail="Unauthorized")


class GameSessionStartRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    game_id: str = Field(..., min_length=1, max_length=96)
    title: str = Field(default="", max_length=160)
    process_name: str = Field(default="", max_length=160)
    mode: Optional[str] = Field(default=None, max_length=24)
    style_mode: Optional[str] = Field(default=None, max_length=16)
    company_mode: Optional[bool] = None
    anti_cheat_blocked: bool = False
    anti_cheat_name: str = Field(default="", max_length=64)
    player_name: str = Field(default="Игрок", max_length=64)
    telemetry_source: str = Field(default="observer", max_length=48)


class GameSessionHeartbeatRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    session_id: Optional[str] = Field(default=None, max_length=64)
    anti_cheat_blocked: Optional[bool] = None
    anti_cheat_name: Optional[str] = Field(default=None, max_length=64)
    foreground_process: Optional[str] = Field(default=None, max_length=160)
    in_cutscene: Optional[bool] = None


class GameSessionEndRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    session_id: Optional[str] = Field(default=None, max_length=64)
    reason: str = Field(default="normal_exit", max_length=64)
    duration_seconds: Optional[float] = Field(default=None, ge=0.0)
    summary_hint: str = Field(default="", max_length=800)
    photo_b64: Optional[str] = None


class GameEventRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    session_id: Optional[str] = Field(default=None, max_length=64)
    game_id: str = Field(default="generic_steam", max_length=96)
    event_type: str = Field(default="combat", max_length=64)
    priority: str = Field(default="notable", max_length=24)
    text: str = Field(default="", max_length=1000)
    enemy_name: Optional[str] = Field(default=None, max_length=80)
    action_request: Optional[Dict[str, Any]] = None
    is_mod_18_plus: bool = False
    mod_tag: str = Field(default="", max_length=64)
    player_failures: int = Field(default=0, ge=0, le=100)


class ObserverFrameRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    session_id: str = Field(default="default_obs", max_length=64)
    game_id: str = Field(default="generic_steam", max_length=96)
    process_name: str = Field(default="", max_length=160)
    title: str = Field(default="", max_length=160)
    phash: str = Field(default="", max_length=64)
    ocr_text: str = Field(default="", max_length=1500)
    hotkey: Optional[str] = Field(default=None, max_length=24)
    image_b64: Optional[str] = None
    anti_cheat_blocked: bool = False


class ArbiterStateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    free_vram_gb: Optional[float] = None
    free_ram_gb: Optional[float] = None
    gpu_util_pct: Optional[float] = None
    game_id: Optional[str] = Field(default=None, max_length=96)
    offload_tts: bool = False
    offload_stt: bool = False
    unload_asr: bool = False
    unload_webcam: bool = False
    reason: Optional[str] = Field(default=None, max_length=160)


class GamingSettingsPatchRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    company_mode: Optional[bool] = None
    double_shield_18_plus: Optional[bool] = None
    allow_intimacy_18_plus: Optional[bool] = None
    style_mode: Optional[str] = Field(default=None, max_length=16)
    anti_spoiler: Optional[bool] = None
    force_gpu_offload: Optional[bool] = None
    force_ram_offload: Optional[bool] = None
    non_military_style: Optional[bool] = None


class CalloutLearnRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    enemy_name: str = Field(..., min_length=1, max_length=80)
    threat_level: str = Field(default="danger", max_length=32)
    game_id: Optional[str] = Field(default=None, max_length=96)
    custom_phrase: Optional[str] = Field(default=None, max_length=200)


class CalloutUpsertRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: Optional[str] = Field(default=None, max_length=64)
    category: str = Field(default="danger", max_length=32)
    text: str = Field(..., min_length=1, max_length=240)
    emotion: str = Field(default="surprised", max_length=32)
    game_id: Optional[str] = Field(default=None, max_length=96)


class PregenerateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    game_id: str = Field(..., min_length=1, max_length=96)
    raw_text: str = Field(..., min_length=1, max_length=16000)
    fmt: str = Field(default="txt", max_length=12)
    synthesize_audio: bool = False


class SimulateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    scenario: str = Field(default="combat_rocket", max_length=64)
    game_id: str = Field(default="mock_arena", max_length=96)


def gaming_router(deps_provider: Callable[[], Any]) -> APIRouter:
    router = APIRouter(tags=["gaming"])

    def _deps() -> Any:
        return deps_provider() if callable(deps_provider) else deps_provider

    def _gaming_bundle() -> Dict[str, Any]:
        deps = _deps()
        bundle = _dep(deps, "gaming_services")
        if not isinstance(bundle, dict):
            raise HTTPException(status_code=503, detail="Gaming services unavailable")
        return bundle

    def _session_mgr():
        sm = _gaming_bundle().get("session_manager")
        if sm is None:
            raise HTTPException(status_code=503, detail="GameSessionManager unavailable")
        return sm

    # --- Overview & Settings --------------------------------------------

    @router.get("/api/gaming/overview", dependencies=[Depends(_require_api_auth)])
    async def gaming_overview():
        bundle = _gaming_bundle()
        sm = bundle["session_manager"]
        adv = bundle.get("adventure_log")
        pool = bundle.get("callout_pool")
        snap = sm.overview_snapshot()
        snap["adventure_log"] = await adv.list_entries(limit=15) if adv else []
        snap["habits"] = await adv.list_habits(limit=15) if adv else []
        snap["photos"] = await adv.list_photos(limit=12) if adv else []
        snap["callouts"] = pool.list_callouts() if pool else []
        snap["enemy_lexicon"] = pool.list_enemy_lexicon() if pool else {}
        return {"status": "ok", **snap}

    @router.post("/api/gaming/settings", dependencies=[Depends(_require_api_auth)])
    async def update_gaming_settings(req: GamingSettingsPatchRequest):
        sm = _session_mgr()
        updated = sm.update_settings(req.model_dump(exclude_none=True))
        return {"status": "ok", "settings": updated}

    @router.get("/api/gaming/profiles", dependencies=[Depends(_require_api_auth)])
    async def list_game_profiles():
        obs = _gaming_bundle().get("observer_manager")
        if obs is None:
            return {"status": "ok", "profiles": []}
        return {"status": "ok", "profiles": obs.list_profiles()}

    # --- Session Lifecycle (+ /api/perception/gaming/* telemetry aliases) --

    async def _handle_session_start(req: GameSessionStartRequest):
        sm = _session_mgr()
        res = await sm.start_session(
            game_id=req.game_id,
            title=req.title,
            process_name=req.process_name,
            mode=req.mode,
            style_mode=req.style_mode,
            company_mode=req.company_mode,
            anti_cheat_blocked=req.anti_cheat_blocked,
            anti_cheat_name=req.anti_cheat_name,
            player_name=req.player_name,
            telemetry_source=req.telemetry_source,
        )
        return {"status": "ok", **res}

    @router.post("/api/gaming/session/start", dependencies=[Depends(_require_telemetry_or_api_token)])
    async def session_start(req: GameSessionStartRequest):
        return await _handle_session_start(req)

    @router.post("/api/perception/gaming/session/start", dependencies=[Depends(_require_telemetry_or_api_token)])
    async def perception_session_start(req: GameSessionStartRequest):
        return await _handle_session_start(req)

    async def _handle_heartbeat(req: GameSessionHeartbeatRequest):
        sm = _session_mgr()
        res = sm.heartbeat(
            session_id=req.session_id,
            anti_cheat_blocked=req.anti_cheat_blocked,
            anti_cheat_name=req.anti_cheat_name,
            foreground_process=req.foreground_process,
            in_cutscene=req.in_cutscene,
        )
        return {"status": "ok", **res}

    @router.post("/api/gaming/session/heartbeat", dependencies=[Depends(_require_telemetry_or_api_token)])
    async def session_heartbeat(req: GameSessionHeartbeatRequest):
        return await _handle_heartbeat(req)

    @router.post("/api/perception/gaming/session/heartbeat", dependencies=[Depends(_require_telemetry_or_api_token)])
    async def perception_session_heartbeat(req: GameSessionHeartbeatRequest):
        return await _handle_heartbeat(req)

    async def _handle_session_end(req: GameSessionEndRequest):
        sm = _session_mgr()
        res = await sm.end_session(
            session_id=req.session_id,
            reason=req.reason,
            duration_seconds=req.duration_seconds,
            summary_hint=req.summary_hint,
            photo_b64=req.photo_b64,
        )
        return {"status": "ok", **res}

    @router.post("/api/gaming/session/end", dependencies=[Depends(_require_telemetry_or_api_token)])
    async def session_end(req: GameSessionEndRequest):
        return await _handle_session_end(req)

    @router.post("/api/perception/gaming/session/end", dependencies=[Depends(_require_telemetry_or_api_token)])
    async def perception_session_end(req: GameSessionEndRequest):
        return await _handle_session_end(req)

    # --- Event Ingestion & Observer Frame --------------------------------

    async def _handle_event(req: GameEventRequest):
        sm = _session_mgr()
        res = sm.ingest_event(
            session_id=req.session_id,
            game_id=req.game_id,
            event_type=req.event_type,
            priority=req.priority,
            text=req.text,
            enemy_name=req.enemy_name,
            action_request=req.action_request,
            is_mod_18_plus=req.is_mod_18_plus,
            mod_tag=req.mod_tag,
            player_failures=req.player_failures,
        )
        return {"status": "ok", **res}

    @router.post("/api/gaming/event", dependencies=[Depends(_require_telemetry_or_api_token)])
    async def gaming_event(req: GameEventRequest):
        return await _handle_event(req)

    @router.post("/api/perception/gaming/event", dependencies=[Depends(_require_telemetry_or_api_token)])
    async def perception_gaming_event(req: GameEventRequest):
        return await _handle_event(req)

    async def _handle_observer_frame(req: ObserverFrameRequest):
        bundle = _gaming_bundle()
        obs = bundle.get("observer_manager")
        sm = bundle.get("session_manager")
        if obs is None:
            raise HTTPException(status_code=503, detail="ObserverModeManager unavailable")
        tilted = bool(sm.active_session.tilted) if (sm and sm.active_session) else False
        res = await obs.process_frame(
            session_id=req.session_id,
            game_id=req.game_id,
            process_name=req.process_name,
            title=req.title,
            phash=req.phash,
            ocr_text=req.ocr_text,
            hotkey=req.hotkey,
            image_b64=req.image_b64,
            anti_cheat_blocked=req.anti_cheat_blocked,
            tilted=tilted,
        )
        return {"status": "ok", **res}

    @router.post("/api/gaming/observer/frame", dependencies=[Depends(_require_telemetry_or_api_token)])
    async def observer_frame(req: ObserverFrameRequest):
        return await _handle_observer_frame(req)

    @router.post("/api/perception/gaming/observer/frame", dependencies=[Depends(_require_telemetry_or_api_token)])
    async def perception_observer_frame(req: ObserverFrameRequest):
        return await _handle_observer_frame(req)

    # --- Resource Arbiter Hook -------------------------------------------

    async def _handle_arbiter_state(req: ArbiterStateRequest):
        deps = _deps()
        sm = _session_mgr()
        vs = _dep(deps, "voice_service")
        arb_state = sm.update_arbiter_state(req.model_dump())
        voice_arb = None
        if vs is not None and hasattr(vs, "apply_arbiter_state"):
            voice_arb = vs.apply_arbiter_state(
                offload_tts=req.offload_tts,
                offload_stt=req.offload_stt,
                unload_asr=req.unload_asr,
                unload_webcam=req.unload_webcam,
                free_vram_gb=req.free_vram_gb,
                free_ram_gb=req.free_ram_gb,
                gpu_util_pct=req.gpu_util_pct,
                game_id=req.game_id,
                reason=req.reason,
            )
        elif vs is not None and hasattr(vs, "set_pc_tts_offload"):
            voice_arb = vs.set_pc_tts_offload(req.offload_tts, reason=req.reason)
        return {
            "ok": True,
            "state": arb_state,
            "voice": voice_arb,
            "tts_tier": (voice_arb or {}).get("tts_tier", "fallback" if req.offload_tts else "primary"),
            "stt_tier": (voice_arb or {}).get("stt_backend", "unknown"),
        }

    @router.post("/api/gaming/arbiter/state", dependencies=[Depends(_require_telemetry_or_api_token)])
    async def gaming_arbiter_state(req: ArbiterStateRequest):
        return await _handle_arbiter_state(req)

    @router.post("/api/perception/gaming/arbiter/state", dependencies=[Depends(_require_telemetry_or_api_token)])
    async def perception_arbiter_state(req: ArbiterStateRequest):
        return await _handle_arbiter_state(req)

    # --- MAS emptydesk Status & Recall ----------------------------------

    @router.get("/api/gaming/mas/status", dependencies=[Depends(_require_telemetry_or_api_token)])
    async def mas_emptydesk_status():
        sm = _session_mgr()
        return {"status": "ok", **sm.get_mas_status()}

    @router.get("/api/perception/gaming/mas/status", dependencies=[Depends(_require_telemetry_or_api_token)])
    async def perception_mas_emptydesk_status():
        sm = _session_mgr()
        return {"status": "ok", **sm.get_mas_status()}

    @router.post("/api/gaming/mas/recall", dependencies=[Depends(_require_telemetry_or_api_token)])
    async def mas_emptydesk_recall():
        sm = _session_mgr()
        res = await sm.recall_to_spaceroom_async()
        return {"status": "ok", **res}

    @router.post("/api/perception/gaming/mas/recall", dependencies=[Depends(_require_telemetry_or_api_token)])
    async def perception_mas_emptydesk_recall():
        sm = _session_mgr()
        res = await sm.recall_to_spaceroom_async()
        return {"status": "ok", **res}

    # --- Callout Pool & Pregenerator ------------------------------------

    @router.get("/api/gaming/callouts", dependencies=[Depends(_require_telemetry_or_api_token)])
    async def list_callouts():
        pool = _gaming_bundle().get("callout_pool")
        if pool is None:
            return {"status": "ok", "callouts": [], "enemy_lexicon": {}}
        return {
            "status": "ok",
            "callouts": pool.list_callouts(),
            "enemy_lexicon": pool.list_enemy_lexicon(),
            "prefetch_queue": pool.pending_prefetch_queue(),
        }

    @router.get("/api/perception/gaming/callouts", dependencies=[Depends(_require_telemetry_or_api_token)])
    async def perception_list_callouts():
        return await list_callouts()

    @router.post("/api/gaming/callouts/learn", dependencies=[Depends(_require_telemetry_or_api_token)])
    async def learn_enemy_callout(req: CalloutLearnRequest):
        pool = _gaming_bundle().get("callout_pool")
        if pool is None:
            raise HTTPException(status_code=503, detail="CalloutPool unavailable")
        res = pool.learn_enemy(
            req.enemy_name,
            threat_level=req.threat_level,
            game_id=req.game_id,
            custom_phrase=req.custom_phrase,
        )
        return {"status": "ok", **res}

    @router.post("/api/perception/gaming/callouts/learn", dependencies=[Depends(_require_telemetry_or_api_token)])
    async def perception_learn_enemy_callout(req: CalloutLearnRequest):
        return await learn_enemy_callout(req)

    @router.post("/api/gaming/callouts/item", dependencies=[Depends(_require_api_auth)])
    async def upsert_callout_item(req: CalloutUpsertRequest):
        pool = _gaming_bundle().get("callout_pool")
        if pool is None:
            raise HTTPException(status_code=503, detail="CalloutPool unavailable")
        entry = pool.upsert_callout(
            callout_id=req.id,
            category=req.category,
            text=req.text,
            emotion=req.emotion,
            game_id=req.game_id,
        )
        return {"status": "ok", "callout": entry.to_dict()}

    @router.delete("/api/gaming/callouts/item/{callout_id}", dependencies=[Depends(_require_api_auth)])
    async def delete_callout_item(callout_id: str):
        pool = _gaming_bundle().get("callout_pool")
        if pool is None:
            raise HTTPException(status_code=503, detail="CalloutPool unavailable")
        if not pool.delete_callout(callout_id):
            raise HTTPException(status_code=404, detail="Callout not found")
        return {"status": "ok", "deleted": callout_id}

    @router.get("/api/gaming/callouts/clip/{clip_id}", dependencies=[Depends(_require_telemetry_or_api_token)])
    async def get_callout_clip(clip_id: str):
        pool = _gaming_bundle().get("callout_pool")
        if pool is None:
            raise HTTPException(status_code=503, detail="CalloutPool unavailable")
        audio = pool.get_clip_audio(clip_id)
        if not audio:
            return Response(status_code=204)
        return Response(content=audio, media_type="audio/wav")

    @router.post("/api/gaming/pregenerate", dependencies=[Depends(_require_api_auth)])
    async def pregenerate_events(req: PregenerateRequest):
        preg = _gaming_bundle().get("event_pregenerator")
        if preg is None:
            raise HTTPException(status_code=503, detail="EventPregenerator unavailable")
        res = await preg.pregenerate_from_text(
            req.raw_text,
            game_id=req.game_id,
            fmt=req.fmt,
            synthesize_audio=req.synthesize_audio,
        )
        return {"status": "ok", **res}

    # --- Adventure Log, Photos & Simulator -------------------------------

    @router.get("/api/gaming/adventure-log", dependencies=[Depends(_require_api_auth)])
    async def get_adventure_log(limit: int = Query(default=25, ge=1, le=100)):
        adv = _gaming_bundle().get("adventure_log")
        if adv is None:
            return {"status": "ok", "entries": [], "habits": []}
        return {
            "status": "ok",
            "entries": await adv.list_entries(limit=limit),
            "habits": await adv.list_habits(limit=limit),
        }

    @router.get("/api/gaming/photos", dependencies=[Depends(_require_api_auth)])
    async def list_gaming_photos(limit: int = Query(default=24, ge=1, le=100)):
        adv = _gaming_bundle().get("adventure_log")
        if adv is None:
            return {"status": "ok", "photos": []}
        return {"status": "ok", "photos": await adv.list_photos(limit=limit)}

    @router.get("/api/gaming/photos/{photo_id}", dependencies=[Depends(_require_api_auth)])
    async def get_gaming_photo(photo_id: str):
        adv = _gaming_bundle().get("adventure_log")
        if adv is None:
            raise HTTPException(status_code=503, detail="AdventureLog unavailable")
        path = await adv.get_photo_file(photo_id)
        if path is None:
            raise HTTPException(status_code=404, detail="Photo not found")
        media = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
        return Response(content=path.read_bytes(), media_type=media)

    @router.post("/api/gaming/simulate", dependencies=[Depends(_require_api_auth)])
    async def run_simulator(req: SimulateRequest):
        sim = _gaming_bundle().get("simulator")
        if sim is None:
            raise HTTPException(status_code=503, detail="MockGameSimulator unavailable")
        res = await sim.run_scenario(req.scenario, game_id=req.game_id)
        return {"status": "ok", **res}

    # --- OpenAI-compatible Game Gateway (/v1/game/{game}/...) ------------

    async def _handle_openai_chat(game: str, request: Request, x_speaker_role: Optional[str]):
        gw = _gaming_bundle().get("openai_gateway")
        if gw is None:
            raise HTTPException(status_code=503, detail="GameOpenAIGateway unavailable")
        try:
            payload = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="JSON body must be an object")

        try:
            return await gw.chat_completions(
                game_id=game,
                payload=payload,
                header_role=x_speaker_role,
            )
        except GatewayBudgetExceededError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/v1/game/{game}/chat/completions", dependencies=[Depends(_require_telemetry_or_api_token)])
    async def openai_game_chat(game: str, request: Request, x_speaker_role: Optional[str] = Header(default=None)):
        return await _handle_openai_chat(game, request, x_speaker_role)

    @router.post("/api/gaming/v1/game/{game}/chat/completions", dependencies=[Depends(_require_telemetry_or_api_token)])
    async def api_openai_game_chat(game: str, request: Request, x_speaker_role: Optional[str] = Header(default=None)):
        return await _handle_openai_chat(game, request, x_speaker_role)

    @router.post("/api/perception/gaming/v1/game/{game}/chat/completions", dependencies=[Depends(_require_telemetry_or_api_token)])
    async def perception_openai_game_chat(game: str, request: Request, x_speaker_role: Optional[str] = Header(default=None)):
        return await _handle_openai_chat(game, request, x_speaker_role)

    async def _handle_openai_speech(game: str, request: Request):
        gw = _gaming_bundle().get("openai_gateway")
        if gw is None:
            raise HTTPException(status_code=503, detail="GameOpenAIGateway unavailable")
        try:
            payload = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="JSON body must be an object")

        try:
            audio, mime, meta = await gw.audio_speech(
                game_id=game,
                input_text=str(payload.get("input") or ""),
                voice=str(payload.get("voice") or "monika"),
                response_format=str(payload.get("response_format") or "wav"),
                force=bool(payload.get("force", False)),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

        if meta.get("skipped") or not audio:
            return Response(status_code=204, headers={"X-Voice-Skipped": str(meta.get("reason") or "silent_mode")})
        return Response(content=audio, media_type=mime)

    @router.post("/v1/game/{game}/audio/speech", dependencies=[Depends(_require_telemetry_or_api_token)])
    async def openai_game_speech(game: str, request: Request):
        return await _handle_openai_speech(game, request)

    @router.post("/api/gaming/v1/game/{game}/audio/speech", dependencies=[Depends(_require_telemetry_or_api_token)])
    async def api_openai_game_speech(game: str, request: Request):
        return await _handle_openai_speech(game, request)

    @router.post("/api/perception/gaming/v1/game/{game}/audio/speech", dependencies=[Depends(_require_telemetry_or_api_token)])
    async def perception_openai_game_speech(game: str, request: Request):
        return await _handle_openai_speech(game, request)

    async def _handle_openai_models(game: str):
        return {
            "object": "list",
            "game_id": game,
            "data": [
                {"id": "monika-companion", "object": "model", "owned_by": "monika-ai"},
                {"id": "npc-light", "object": "model", "owned_by": "monika-ai"},
            ],
        }

    @router.get("/v1/game/{game}/models", dependencies=[Depends(_require_telemetry_or_api_token)])
    async def openai_game_models(game: str):
        return await _handle_openai_models(game)

    @router.get("/api/gaming/v1/game/{game}/models", dependencies=[Depends(_require_telemetry_or_api_token)])
    async def api_openai_game_models(game: str):
        return await _handle_openai_models(game)

    @router.get("/api/perception/gaming/v1/game/{game}/models", dependencies=[Depends(_require_telemetry_or_api_token)])
    async def perception_openai_game_models(game: str):
        return await _handle_openai_models(game)

    return router
