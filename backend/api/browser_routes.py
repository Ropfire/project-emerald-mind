"""FastAPI routes for Browser Extension integration (PC Native Messaging + Firefox Android)."""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Callable, Dict, Literal, Optional

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from backend.api.deps import api_credentials_valid
from backend.diagnostics.redactor import SecretRedactor
from backend.hygiene.prompt_fence import TrustTier, fence_external_data
from backend.perception.browser_service import (
    VALID_SENTIMENTS,
    extract_domain,
    sanitize_browser_url,
)
from backend.perception.transport import telemetry_credentials_valid

logger = logging.getLogger("monika.api.browser")
_REDACTOR = SecretRedactor()

MAX_BROWSER_PAYLOAD_BYTES = 32768


class BrowserActionRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    action: Literal["discuss", "explain", "summarize", "watch_together", "watch_together_stop", "save"]
    snapshot: Optional[Dict[str, Any]] = None
    selected_text: Optional[str] = Field(default=None, max_length=6000)
    image_url: Optional[str] = Field(default=None, max_length=1024)
    category: Optional[Literal["recipe", "watchlist", "wishlist", "note"]] = None
    add_shopping_list: bool = False
    message: Optional[str] = Field(default=None, max_length=2000)


class BrowserSaveRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    snapshot: Optional[Dict[str, Any]] = None
    category: Optional[Literal["recipe", "watchlist", "wishlist", "note"]] = None
    add_shopping_list: bool = False
    selected_text: Optional[str] = Field(default=None, max_length=6000)
    note: Optional[str] = Field(default=None, max_length=1000)


class BrowserOpinionRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    domain: str = Field(..., min_length=1, max_length=200)
    sentiment: Literal["love", "like", "neutral", "dislike", "block"]
    note: Optional[str] = Field(default="", max_length=240)


class BrowserSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    list_mode: Optional[Literal["blacklist", "whitelist"]] = None
    blacklist_domains: Optional[list[str]] = None
    whitelist_domains: Optional[list[str]] = None
    add_blacklist: Optional[str] = Field(default=None, max_length=200)
    remove_blacklist: Optional[str] = Field(default=None, max_length=200)
    add_whitelist: Optional[str] = Field(default=None, max_length=200)
    remove_whitelist: Optional[str] = Field(default=None, max_length=200)
    mode: Optional[Literal["quiet", "soft", "active"]] = None
    reply_channel: Optional[Literal["mas", "telegram", "dashboard", "bubble"]] = None
    messengers_enabled: Optional[bool] = None
    allow_18_plus_tease: Optional[bool] = None
    wifi_only_mobile: Optional[bool] = None


def _extract_bearer(authorization: Optional[str]) -> Optional[str]:
    if authorization and authorization.startswith("Bearer "):
        return authorization[7:].strip()
    return None


def browser_router(
    *,
    browser_service_provider: Callable[[], Any],
    perception_provider: Optional[Callable[[], Any]] = None,
    milestone_provider: Optional[Callable[[], Any]] = None,
    agent_loop_provider: Optional[Callable[[], Any]] = None,
    privacy_provider: Optional[Callable[[], Any]] = None,
    watch_together_provider: Optional[Callable[[], Any]] = None,
    telegram_provider: Optional[Callable[[], Any]] = None,
) -> APIRouter:
    router = APIRouter(tags=["browser"])

    def _get_service():
        svc = browser_service_provider() if callable(browser_service_provider) else browser_service_provider
        if svc is None:
            raise HTTPException(status_code=503, detail="BrowserContextService unavailable")
        return svc

    def _require_ingest_auth(
        authorization: Optional[str] = Header(default=None),
        x_monika_mobile_token: Optional[str] = Header(default=None),
    ) -> None:
        svc = browser_service_provider() if callable(browser_service_provider) else browser_service_provider
        bearer = _extract_bearer(authorization)
        if svc is not None and hasattr(svc, "validate_mobile_token"):
            if svc.validate_mobile_token(x_monika_mobile_token) or svc.validate_mobile_token(bearer):
                return

        token = os.getenv("MONIKA_TELEMETRY_TOKEN", "")
        if len(token) >= 32:
            if telemetry_credentials_valid(authorization):
                return
            raise HTTPException(status_code=401, detail="Invalid telemetry credentials")

        raise HTTPException(status_code=503, detail="Client telemetry not paired")

    def _require_api_auth(
        authorization: Optional[str] = Header(default=None),
        monika_api_token: Optional[str] = Cookie(default=None),
    ) -> None:
        if not api_credentials_valid(authorization, monika_api_token):
            raise HTTPException(status_code=401, detail="Unauthorized")

    def _require_api_or_mobile_or_telemetry(
        authorization: Optional[str] = Header(default=None),
        monika_api_token: Optional[str] = Cookie(default=None),
        x_monika_mobile_token: Optional[str] = Header(default=None),
    ) -> None:
        if api_credentials_valid(authorization, monika_api_token):
            return
        if telemetry_credentials_valid(authorization):
            return
        svc = browser_service_provider() if callable(browser_service_provider) else browser_service_provider
        bearer = _extract_bearer(authorization)
        if svc is not None and hasattr(svc, "validate_mobile_token"):
            if svc.validate_mobile_token(x_monika_mobile_token) or svc.validate_mobile_token(bearer):
                return
        raise HTTPException(status_code=401, detail="Unauthorized")

    def _is_privacy_paused() -> bool:
        if privacy_provider is not None:
            priv = privacy_provider() if callable(privacy_provider) else privacy_provider
            if priv is not None:
                if hasattr(priv, "is_privacy_shield") and priv.is_privacy_shield():
                    return True
        if perception_provider is not None:
            perc = perception_provider() if callable(perception_provider) else perception_provider
            if perc is not None and hasattr(perc, "latest"):
                lat = perc.latest() or {}
                if lat.get("privacy_mode"):
                    return True
        return False

    @router.post("/api/perception/browser", dependencies=[Depends(_require_ingest_auth)])
    async def receive_browser_snapshot(request: Request):
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > MAX_BROWSER_PAYLOAD_BYTES:
                raise HTTPException(status_code=413, detail="Browser snapshot too large")

        try:
            payload = json.loads(bytes(raw).decode("utf-8"))
        except Exception:
            raise HTTPException(status_code=422, detail="Invalid JSON payload")
        if not isinstance(payload, dict):
            raise HTTPException(status_code=422, detail="Browser snapshot must be an object")

        if _is_privacy_paused():
            return {"accepted": False, "paused": True, "privacy_mode": True}

        svc = _get_service()
        result = await svc.accept_snapshot(payload)

        if result.get("accepted") and not result.get("blocked") and milestone_provider is not None:
            me = milestone_provider() if callable(milestone_provider) else milestone_provider
            if me is not None and hasattr(me, "record_capability_success"):
                try:
                    await me.record_capability_success(
                        "mcp_named_browser",
                        channel="browser",
                        context_meta={
                            "source": result.get("source"),
                            "domain": result.get("domain"),
                            "site_type": result.get("site_type"),
                        },
                    )
                except Exception:
                    logger.debug("mcp_named_browser milestone hook skipped", exc_info=True)

        return result

    async def _handle_save(req: BrowserSaveRequest) -> Dict[str, Any]:
        svc = _get_service()
        if _is_privacy_paused():
            return {"status": "paused", "saved": False, "paused": True}
        try:
            return await svc.save_from_browser(
                snapshot=req.snapshot,
                category=req.category,
                add_shopping_list=req.add_shopping_list,
                selected_text=req.selected_text or "",
                note=req.note or "",
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/api/perception/browser/save", dependencies=[Depends(_require_api_or_mobile_or_telemetry)])
    async def save_browser_item_perception(req: BrowserSaveRequest):
        return await _handle_save(req)

    @router.post("/api/browser/save", dependencies=[Depends(_require_api_or_mobile_or_telemetry)])
    async def save_browser_item_alias(req: BrowserSaveRequest):
        return await _handle_save(req)

    @router.post("/api/browser/action", dependencies=[Depends(_require_api_or_mobile_or_telemetry)])
    async def handle_browser_action(req: BrowserActionRequest):
        if _is_privacy_paused():
            return {
                "ok": True,
                "status": "ok",
                "paused": True,
                "reply": "Сейчас включён приватный режим наблюдения~",
            }

        svc = _get_service()
        act = req.action.strip().lower()

        if act == "save":
            return await svc.save_from_browser(
                snapshot=req.snapshot,
                category=req.category,
                add_shopping_list=req.add_shopping_list,
                selected_text=req.selected_text or "",
                note=req.message or "",
            )

        if act == "watch_together_stop":
            wt = (
                watch_together_provider()
                if callable(watch_together_provider)
                else (watch_together_provider or getattr(svc, "watch_together_service", None))
            )
            if wt is None:
                return {"ok": True, "status": "ok", "action": "watch_together_stop", "stopped": False}
            if getattr(wt, "active_session", None) is not None and hasattr(wt, "finish_session"):
                res = await wt.finish_session()
                return {"ok": True, "status": "ok", "action": "watch_together_stop", "stopped": True, "watch": res}
            return {"ok": True, "status": "ok", "action": "watch_together_stop", "stopped": False}

        snap_res: Dict[str, Any] = {}
        clean_snap: Dict[str, Any] = {}
        if isinstance(req.snapshot, dict):
            snap_res = await svc.accept_snapshot(req.snapshot)
            if snap_res.get("blocked") or snap_res.get("paused"):
                return {
                    "ok": False,
                    "status": "blocked" if snap_res.get("blocked") else "paused",
                    "blocked": bool(snap_res.get("blocked")),
                    "paused": bool(snap_res.get("paused")),
                    "reason": snap_res.get("reason", "privacy"),
                }
            clean_snap = svc.sanitize_snapshot(req.snapshot)

        if act == "watch_together":
            wt = (
                watch_together_provider()
                if callable(watch_together_provider)
                else (watch_together_provider or getattr(svc, "watch_together_service", None))
            )
            if wt is None or not hasattr(wt, "start_session"):
                raise HTTPException(status_code=503, detail="WatchTogetherService unavailable")
            from backend.watch_together.url_safety import sanitize_media_url

            vid = clean_snap.get("video") if isinstance(clean_snap.get("video"), dict) else {}
            site_type = str(clean_snap.get("site_type") or "generic")
            raw_stream = clean_snap.get("url") or None
            safe_stream = sanitize_media_url(raw_stream, raise_on_invalid=False)
            wt_res = await wt.start_session(
                title=clean_snap.get("title") or clean_snap.get("domain") or "Видео из браузера",
                media_key=safe_stream or (clean_snap.get("domain") or None),
                media_type="youtube" if site_type == "youtube" else "video",
                source="youtube" if site_type == "youtube" else "browser",
                duration_seconds=float(vid.get("duration_sec") or 0.0),
                position_seconds=float(vid.get("time_sec") or 0.0),
                subtitles_srt=None,
                is_18_plus=bool(clean_snap.get("is_18_plus_hint", False)),
                stream_url=safe_stream,
            )
            return {"ok": True, "status": "ok", "action": "watch_together", "watch": wt_res}

        # discuss / explain / summarize
        prompts = {
            "discuss": "Давай обсудим то, что сейчас открыто в браузере.",
            "explain": "Объясни этот фрагмент или страницу простыми словами.",
            "summarize": "Кратко перескажи суть этой страницы.",
        }
        user_msg = (req.message or prompts.get(act) or "Посмотри на страницу в браузере.").strip()
        raw_sel = str(req.selected_text or "").strip()
        if raw_sel:
            red_sel, _ = _REDACTOR.redact_text(raw_sel[:4000])
            red_sel, _ = _REDACTOR.self_audit_text(red_sel)
            fenced = fence_external_data(
                red_sel,
                tier=TrustTier.TIER_C_UNTRUSTED,
                source="browser_selection",
                max_chars=2400,
            )
            user_msg = f"{user_msg}\n\n{fenced.text}"
        if req.image_url:
            clean_img = sanitize_browser_url(req.image_url)
            if clean_img:
                user_msg = f"{user_msg}\n\n[Выбранное изображение: {clean_img}]"

        reply_channel = str(clean_snap.get("reply_channel") or svc.get_settings().get("reply_channel") or "mas")
        loop_loc = "telegram" if reply_channel == "telegram" else ("dashboard" if reply_channel == "dashboard" else "spaceroom")

        loop = agent_loop_provider() if callable(agent_loop_provider) else agent_loop_provider
        if loop is not None and hasattr(loop, "handle_message"):
            res = await loop.handle_message(
                user_msg,
                location=loop_loc,
                context={
                    "channel": reply_channel,
                    "tainted": True,
                    "no_memory_consolidation": True,
                    "browser_action": act,
                    "browser_domain": clean_snap.get("domain", ""),
                    "is_messenger": bool(clean_snap.get("is_messenger", False)),
                },
            )
            reply_text = res.get("response", "")
            bubble_payload = (
                {
                    "text": reply_text,
                    "expression": res.get("expression", "1eua"),
                    "emotion": res.get("emotion", "smile"),
                }
                if reply_channel == "bubble"
                else None
            )
            return {
                "ok": True,
                "status": "ok",
                "action": act,
                "reply_channel": reply_channel,
                "reply": reply_text,
                "expression": res.get("expression", "1eua"),
                "emotion": res.get("emotion", "smile"),
                "bubble_reply": bubble_payload,
            }

        return {
            "ok": True,
            "status": "ok",
            "action": act,
            "reply_channel": reply_channel,
            "reply": "Контекст браузера принят~",
            "expression": "1eua",
            "emotion": "smile",
        }

    @router.post("/api/perception/browser/action", dependencies=[Depends(_require_api_or_mobile_or_telemetry)])
    async def handle_browser_action_perception(req: BrowserActionRequest):
        return await handle_browser_action(req)

    @router.post("/api/browser/opinion", dependencies=[Depends(_require_api_or_mobile_or_telemetry)])
    async def set_browser_opinion(req: BrowserOpinionRequest):
        svc = _get_service()
        dom = extract_domain("", req.domain)
        if not dom:
            raise HTTPException(status_code=400, detail="Invalid domain")
        entry = await svc.set_site_opinion(dom, req.sentiment, req.note or "")
        return {"ok": True, "status": "ok", "opinion": entry}

    @router.post("/api/perception/browser/opinion", dependencies=[Depends(_require_api_or_mobile_or_telemetry)])
    async def set_browser_opinion_perception(req: BrowserOpinionRequest):
        return await set_browser_opinion(req)

    @router.delete("/api/browser/opinion/{domain}", dependencies=[Depends(_require_api_auth)])
    async def delete_browser_opinion(domain: str):
        svc = _get_service()
        deleted = await svc.delete_site_opinion(domain)
        return {"ok": True, "status": "ok", "deleted": deleted}

    @router.get("/api/browser/overview", dependencies=[Depends(_require_api_auth)])
    async def get_browser_overview():
        svc = _get_service()
        return {"status": "ok", **(await svc.overview_snapshot())}

    @router.get("/api/browser/qr-pairing", dependencies=[Depends(_require_api_auth)])
    async def get_browser_qr_pairing(request: Request):
        svc = _get_service()
        public_base = os.getenv("MONIKA_PUBLIC_URL", "").strip() or str(request.base_url).rstrip("/")
        return await svc.get_qr_pairing_info(base_url=public_base)

    @router.post("/api/browser/settings", dependencies=[Depends(_require_api_auth)])
    async def update_browser_settings(req: BrowserSettingsRequest):
        svc = _get_service()
        updates = req.model_dump(exclude_none=True)
        updated = await svc.update_settings(updates)
        return {"ok": True, "status": "ok", "settings": updated}

    @router.post("/api/browser/buffer/clear", dependencies=[Depends(_require_api_auth)])
    async def clear_browser_buffer():
        svc = _get_service()
        removed = await svc.clear_day_buffer()
        return {"ok": True, "status": "ok", "cleared": removed}

    return router


__all__ = [
    "BrowserActionRequest",
    "BrowserOpinionRequest",
    "BrowserSaveRequest",
    "BrowserSettingsRequest",
    "MAX_BROWSER_PAYLOAD_BYTES",
    "browser_router",
]
