"""FastAPI routes for Track 3: FileDrop intake (/api/intake/*) and Memes (/api/memes/*)."""
from __future__ import annotations

import asyncio
import base64
from email.parser import BytesParser
from email.policy import default as email_default_policy
import json
import logging
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import unquote

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from backend.api.deps import api_credentials_valid
from backend.security.action_log import log_action
from backend.storage.download_safety import (
    DownloadSafetyError,
    ForbiddenFileTypeError,
    PayloadTooLargeError,
)
from backend.ux.file_drop import MAX_DROP_RAM_BYTES

logger = logging.getLogger("monika.api.intake")


class DropReferenceRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    local_path: str = Field(..., min_length=1, max_length=1000)
    filename: Optional[str] = Field(default=None, max_length=255)
    size_bytes: int = Field(default=0, ge=0)
    mime_guess: str = Field(default="application/octet-stream", max_length=120)
    caption: str = Field(default="", max_length=1000)
    channel: str = Field(default="mas", max_length=32)


class MemeSettingsUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    meme_mode: Optional[str] = Field(default=None, max_length=32)
    intimacy_18_plus: Optional[bool] = None


class MemeSuggestRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    query: str = Field(default="fun", max_length=200)
    mode: str = Field(default="auto", max_length=24)
    top_text: str = Field(default="", max_length=120)
    bottom_text: str = Field(default="", max_length=120)
    template_name: str = Field(default="monika_smug", max_length=64)
    channel: str = Field(default="dashboard", max_length=32)


class MemeFeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    reaction: Optional[str] = Field(default=None, max_length=24)
    rating: Optional[str] = Field(default=None, max_length=24)
    liked: Optional[bool] = None


async def require_api_token(request: Request) -> None:
    """FastAPI dependency enforcing `MONIKA_API_TOKEN` via Bearer header or HttpOnly cookie."""
    auth = request.headers.get("authorization")
    cookie_tok = request.cookies.get("monika_api_token")
    if not api_credentials_valid(auth, cookie_tok, None):
        log_action(
            "auth",
            "intake.auth.denied",
            status="denied",
            actor="client",
            details={"method": request.method, "path": request.url.path},
        )
        raise HTTPException(status_code=401, detail="Unauthorized")


def _parse_multipart_without_pkg(content_type: str, raw_body: bytes) -> Tuple[Dict[str, str], Optional[Tuple[str, bytes]]]:
    """Parse multipart/form-data purely with Python stdlib `email.parser` (no python-multipart)."""
    header_blob = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1", "replace")
    msg = BytesParser(policy=email_default_policy).parsebytes(header_blob + raw_body)
    if not msg.is_multipart():
        raise ValueError("Invalid multipart payload")

    fields: Dict[str, str] = {}
    file_tuple: Optional[Tuple[str, bytes]] = None
    for part in msg.iter_parts():
        disp = part.get("Content-Disposition", "")
        name = part.get_param("name", header="content-disposition")
        filename = part.get_filename()
        if filename is None:
            # Handle RFC 5987 filename* if present
            raw_fn_star = part.get_param("filename*", header="content-disposition")
            if isinstance(raw_fn_star, tuple) and len(raw_fn_star) == 3:
                filename = unquote(raw_fn_star[2])
            elif isinstance(raw_fn_star, str) and "''" in raw_fn_star:
                filename = unquote(raw_fn_star.split("''", 1)[1])

        payload = part.get_payload(decode=True) or b""
        if filename is not None or (name == "file" and "filename=" in disp):
            if file_tuple is None:
                file_tuple = (str(filename or "upload.bin"), payload)
        elif name:
            fields[str(name)] = payload.decode("utf-8", errors="replace")
    return fields, file_tuple


async def _read_upload_or_json(request: Request, *, max_bytes: int) -> Dict[str, Any]:
    ct = (request.headers.get("content-type") or "").lower()
    cl_raw = request.headers.get("content-length")
    if cl_raw:
        try:
            # Allow modest base64 / JSON overhead (~1.4x)
            if int(cl_raw) > int(max_bytes * 1.5) + 65536:
                raise HTTPException(status_code=413, detail="Payload exceeds size limit")
        except ValueError:
            pass

    raw_body = await request.body()
    if len(raw_body) > int(max_bytes * 1.5) + 65536:
        raise HTTPException(status_code=413, detail="Payload exceeds size limit")

    if "multipart/form-data" in ct:
        try:
            fields, file_tuple = _parse_multipart_without_pkg(
                request.headers.get("content-type", ""),
                raw_body,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid multipart payload: {exc}") from exc
        if file_tuple is None:
            raise HTTPException(status_code=400, detail="Missing 'file' part in multipart upload")
        return {
            "kind": "bytes",
            "filename": file_tuple[0],
            "data": file_tuple[1],
            "caption": fields.get("caption", ""),
            "channel": fields.get("channel", "dashboard"),
            "tags": fields.get("tags", ""),
            "is_spicy": fields.get("is_spicy", "").lower() in ("1", "true", "yes"),
            "ask_monika": fields.get("ask_monika", "").lower() in ("1", "true", "yes"),
        }

    try:
        body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Expected JSON or multipart/form-data") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")

    local_path = str(body.get("local_path") or "").strip()
    raw_size = body.get("size_bytes")
    if raw_size is None or raw_size == "":
        size_bytes = 0
    elif isinstance(raw_size, bool):
        raise HTTPException(status_code=400, detail="Invalid size_bytes")
    else:
        try:
            size_bytes = int(raw_size)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Invalid size_bytes")
    if size_bytes < 0:
        raise HTTPException(status_code=400, detail="Invalid size_bytes")
    b64 = body.get("content_base64") or body.get("data_base64")
    if local_path and (not b64 or size_bytes > max_bytes):
        return {
            "kind": "reference",
            "local_path": local_path,
            "filename": str(body.get("filename") or Path(local_path).name or "file.bin"),
            "size_bytes": size_bytes,
            "mime_guess": str(body.get("mime_guess") or "application/octet-stream"),
            "caption": str(body.get("caption") or ""),
            "channel": str(body.get("channel") or "mas"),
            "ask_monika": bool(body.get("ask_monika", False)),
        }

    if not b64:
        raise HTTPException(status_code=400, detail="Provide 'file' (multipart) or 'content_base64' / 'local_path'")
    try:
        raw_bytes = base64.b64decode(str(b64), validate=True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid base64 payload") from exc

    return {
        "kind": "bytes",
        "filename": str(body.get("filename") or "upload.bin"),
        "data": raw_bytes,
        "caption": str(body.get("caption") or ""),
        "channel": str(body.get("channel") or "dashboard"),
        "tags": str(body.get("tags") or ""),
        "is_spicy": bool(body.get("is_spicy", False)),
        "ask_monika": bool(body.get("ask_monika", False)),
    }


def intake_router(
    *,
    file_drop_provider: Optional[Callable[[], Any]] = None,
    meme_provider: Optional[Callable[[], Any]] = None,
    agent_loop_provider: Optional[Callable[[], Any]] = None,
    telegram_provider: Optional[Callable[[], Any]] = None,
) -> APIRouter:
    """Build `/api/intake/*` and `/api/memes/*` router protected by `MONIKA_API_TOKEN`."""
    router = APIRouter(tags=["ux-intake-memes"], dependencies=[Depends(require_api_token)])

    def _get_drop_svc() -> Any:
        svc = file_drop_provider() if callable(file_drop_provider) else file_drop_provider
        if svc is None:
            raise HTTPException(status_code=503, detail="FileDropService unavailable")
        return svc

    def _get_meme_svc() -> Any:
        svc = meme_provider() if callable(meme_provider) else meme_provider
        if svc is None:
            raise HTTPException(status_code=503, detail="MemeService unavailable")
        return svc

    async def _maybe_ask_monika_about_drop(
        drop_res: Dict[str, Any],
        caption: str,
        channel: str,
        image_data_uri: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        loop = agent_loop_provider() if callable(agent_loop_provider) else agent_loop_provider
        if loop is None or not hasattr(loop, "handle_message"):
            return None
        user_msg = caption.strip() if caption.strip() else f"Посмотри, пожалуйста, файл «{drop_res['filename']}»."
        full_prompt = f"{user_msg}\n\n{drop_res['prompt_block']}"
        loc = "telegram" if channel == "telegram" else "spaceroom"
        ctx: Dict[str, Any] = {"tainted": True, "file_drop_id": drop_res["drop_id"]}
        if image_data_uri:
            ctx["image_data_uris"] = [image_data_uri]
        return await loop.handle_message(
            message=full_prompt,
            location=loc,
            context=ctx,
        )

    @router.post("/api/intake/drop")
    async def intake_drop(request: Request) -> Dict[str, Any]:
        svc = _get_drop_svc()
        parsed = await _read_upload_or_json(request, max_bytes=getattr(svc, "max_ram_bytes", MAX_DROP_RAM_BYTES))
        loop = agent_loop_provider() if callable(agent_loop_provider) else agent_loop_provider
        skip_eager_vision = False
        if parsed["kind"] == "bytes" and loop is not None:
            try:
                from backend.perception.vision import model_supports_multimodal

                llm_obj = getattr(loop, "llm", None)
                active_m = llm_obj.active_model() if (llm_obj is not None and hasattr(llm_obj, "active_model")) else None
                if model_supports_multimodal(active_m):
                    skip_eager_vision = True
            except Exception:
                skip_eager_vision = False
        try:
            if parsed["kind"] == "reference":
                res = await svc.register_path_reference(
                    local_path=parsed["local_path"],
                    filename=parsed["filename"],
                    size_bytes=parsed["size_bytes"],
                    mime_guess=parsed["mime_guess"],
                    caption=parsed["caption"],
                    channel=parsed["channel"],
                )
            else:
                res = await svc.ingest_bytes(
                    parsed["data"],
                    filename=parsed["filename"],
                    caption=parsed["caption"],
                    channel=parsed["channel"],
                    skip_vision=skip_eager_vision,
                )
        except PayloadTooLargeError as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        except (ForbiddenFileTypeError, DownloadSafetyError, ValueError) as exc:
            log_action("security", "intake.drop.rejected", status="denied", actor="client", details={"error": str(exc)})
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        log_action(
            "intake",
            "intake.drop",
            status="ok",
            actor="client",
            details={"drop_id": res["drop_id"], "filename": res["filename"], "tier": res["storage_tier"]},
        )
        if parsed.get("ask_monika"):
            img_uri = None
            if res.get("is_image") and hasattr(svc, "get_image_data_uri"):
                try:
                    img_uri = await svc.get_image_data_uri(res["drop_id"])
                except Exception:
                    img_uri = None
            reply = await _maybe_ask_monika_about_drop(
                res,
                parsed.get("caption", ""),
                parsed.get("channel", "dashboard"),
                image_data_uri=img_uri,
            )
            if reply is not None:
                res["monika_reply"] = reply
        return res

    @router.post("/api/intake/drop-reference")
    async def intake_drop_reference(req: DropReferenceRequest) -> Dict[str, Any]:
        svc = _get_drop_svc()
        try:
            res = await svc.register_path_reference(
                local_path=req.local_path,
                filename=req.filename,
                size_bytes=req.size_bytes,
                mime_guess=req.mime_guess,
                caption=req.caption,
                channel=req.channel,
            )
        except (ForbiddenFileTypeError, DownloadSafetyError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        log_action(
            "intake",
            "intake.drop_reference",
            status="ok",
            actor="client",
            details={"drop_id": res["drop_id"], "filename": res["filename"], "size_bytes": req.size_bytes},
        )
        return res

    @router.get("/api/intake/drops")
    async def list_intake_drops(limit: int = Query(default=30, ge=1, le=100)) -> Dict[str, Any]:
        svc = _get_drop_svc()
        items = await svc.list_drops(limit=limit)
        return {"status": "ok", "count": len(items), "drops": items}

    async def _archive_impl(drop_id: str) -> Dict[str, Any]:
        svc = _get_drop_svc()
        try:
            res = await svc.archive_drop(drop_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, FileNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        log_action("intake", "intake.archive", status="ok", actor="client", details={"drop_id": drop_id})
        return res

    @router.post("/api/intake/drop/{drop_id}/archive")
    async def archive_intake_drop(drop_id: str) -> Dict[str, Any]:
        return await _archive_impl(drop_id)

    @router.post("/api/intake/archive/{drop_id}")
    async def archive_intake_drop_alias(drop_id: str) -> Dict[str, Any]:
        return await _archive_impl(drop_id)

    # --- Memes endpoints ---
    @router.get("/api/memes/settings")
    async def get_meme_settings() -> Dict[str, Any]:
        svc = _get_meme_svc()
        return {"status": "ok", **svc.get_settings()}

    @router.post("/api/memes/settings")
    async def update_meme_settings(req: MemeSettingsUpdateRequest) -> Dict[str, Any]:
        svc = _get_meme_svc()
        try:
            updated = svc.update_settings(meme_mode=req.meme_mode, intimacy_18_plus=req.intimacy_18_plus)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"status": "ok", **updated}

    @router.get("/api/memes/list")
    async def list_memes(limit: int = Query(default=40, ge=1, le=200)) -> Dict[str, Any]:
        svc = _get_meme_svc()
        items = await svc.list_memes(limit=limit)
        return {
            "status": "ok",
            "count": len(items),
            "memes": items,
            "templates": svc.captioner.list_templates(),
        }

    @router.get("/api/memes/file/{meme_id}")
    async def get_meme_file(meme_id: str) -> Response:
        svc = _get_meme_svc()
        meme = await svc.get_meme(meme_id)
        if meme is None:
            raise HTTPException(status_code=404, detail="Meme not found")
        if meme.get("is_spicy") and not svc.is_18_plus_allowed("dashboard"):
            raise HTTPException(status_code=403, detail="18+ memes are disabled")

        fpath = Path(meme["path"])
        if fpath.is_symlink() or not fpath.is_file():
            raise HTTPException(status_code=404, detail="Meme file missing")

        resolved = fpath.resolve(strict=False)
        allowed_roots = (
            svc.storage_manager.personal_root.resolve(strict=False),
            svc.storage_manager.cache_root.resolve(strict=False),
        )
        if not any(resolved.is_relative_to(r) for r in allowed_roots):
            raise HTTPException(status_code=403, detail="Meme path outside storage roots")

        raw = await asyncio.to_thread(resolved.read_bytes)
        return Response(
            content=raw,
            media_type=meme.get("mime_type") or "image/png",
            headers={
                "Content-Security-Policy": "default-src 'none'; img-src 'self'",
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, max-age=3600",
            },
        )

    @router.post("/api/memes/suggest")
    @router.post("/api/memes/send")
    async def suggest_or_send_meme(req: MemeSuggestRequest) -> Dict[str, Any]:
        svc = _get_meme_svc()
        tg = telegram_provider() if callable(telegram_provider) else telegram_provider
        res = await svc.deliver_meme(
            query=req.query,
            mode=req.mode,
            top_text=req.top_text,
            bottom_text=req.bottom_text,
            template_name=req.template_name,
            channel=req.channel,
            telegram_bridge=tg,
        )
        return res

    @router.post("/api/memes/upload")
    async def upload_meme(request: Request) -> Dict[str, Any]:
        svc = _get_meme_svc()
        parsed = await _read_upload_or_json(request, max_bytes=8 * 1024 * 1024)
        if parsed["kind"] != "bytes":
            raise HTTPException(status_code=400, detail="Upload requires binary meme payload")
        try:
            item = await svc.ingest_local_meme_bytes(
                parsed["data"],
                parsed["filename"],
                tags=parsed.get("tags", ""),
                caption=parsed.get("caption", ""),
                is_spicy=bool(parsed.get("is_spicy", False)),
            )
        except (DownloadSafetyError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"status": "ok", "meme": item}

    async def _feedback_impl(meme_id: str, req: MemeFeedbackRequest) -> Dict[str, Any]:
        svc = _get_meme_svc()
        raw_react = req.reaction or req.rating
        if raw_react is None and req.liked is not None:
            raw_react = "like" if req.liked else "dislike"
        if not raw_react:
            raise HTTPException(status_code=400, detail="Reaction ('like' or 'dislike') is required")
        try:
            res = await svc.record_feedback(meme_id, raw_react)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return res

    @router.post("/api/memes/{meme_id}/feedback")
    async def meme_feedback(meme_id: str, req: MemeFeedbackRequest) -> Dict[str, Any]:
        return await _feedback_impl(meme_id, req)

    @router.post("/api/memes/{meme_id}/rate")
    async def meme_rate_alias(meme_id: str, req: MemeFeedbackRequest) -> Dict[str, Any]:
        return await _feedback_impl(meme_id, req)

    return router


__all__ = [
    "DropReferenceRequest",
    "MemeFeedbackRequest",
    "MemeSettingsUpdateRequest",
    "MemeSuggestRequest",
    "intake_router",
    "require_api_token",
]
