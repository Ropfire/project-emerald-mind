"""Web Dashboard v3 (Preact SPA): static shell at /dashboard and cookie session login.

The SPA bundle (built by `frontend/` into `backend/dashboard/static/`) contains no data
or secrets, so `/dashboard/*` is served without auth; every data call still goes through the
`MONIKA_API_TOKEN` middleware. `/api/auth/session` exchanges the token for the same
HttpOnly cookie used by the API, and the legacy `/ui/*` bookmarks redirect to `/dashboard/*`.
"""
from __future__ import annotations

import hmac
import os
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Deque, Dict

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

STATIC_DIR = Path(__file__).resolve().parent / "static"
SESSION_COOKIE = "monika_api_token"
SPA_PREFIX = "/dashboard"
LEGACY_UI_PREFIX = "/ui"
AUTH_SESSION_PATH = "/api/auth/session"

_MAX_FAILS = 10
_FAIL_WINDOW_S = 60.0
_fails: Dict[str, Deque[float]] = defaultdict(deque)


def is_spa_public_path(path: str) -> bool:
    """Public shell paths (no data/API endpoints) plus the login/logout endpoint."""
    return (
        path == SPA_PREFIX
        or path.startswith(SPA_PREFIX + "/")
        or path == LEGACY_UI_PREFIX
        or path.startswith(LEGACY_UI_PREFIX + "/")
        or path == AUTH_SESSION_PATH
    )


def is_ui_public_path(path: str) -> bool:
    """Backward-compatible alias for the old `/ui` naming."""
    return is_spa_public_path(path)


class SessionRequest(BaseModel):
    token: str = Field(..., min_length=1, max_length=512)


def _too_many_fails(client: str) -> bool:
    q = _fails[client]
    now = time.monotonic()
    while q and now - q[0] > _FAIL_WINDOW_S:
        q.popleft()
    return len(q) >= _MAX_FAILS


def _not_built() -> HTMLResponse:
    return HTMLResponse(
        "<h1>Dashboard v3 не собран</h1><p>Выполни <code>cd frontend; pnpm install; pnpm build</code> "
        "и перезапусти бэкенд.</p>",
        status_code=503,
    )


def _set_session_cookie(response, request: Request) -> None:
    expected = os.getenv("MONIKA_API_TOKEN", "").strip()
    response.set_cookie(
        key=SESSION_COOKIE,
        value=expected,
        httponly=True,
        samesite="lax",
        secure=(request.url.scheme == "https"),
        max_age=60 * 60 * 24 * 30,
        path="/",
    )


def _apply_query_token_cookie(request: Request, response) -> None:
    """Legacy convenience: `/dashboard?token=...` exchanges a valid token for the cookie."""
    token_q = (request.query_params.get("token") or "").strip()
    expected = os.getenv("MONIKA_API_TOKEN", "").strip()
    if token_q and expected and hmac.compare_digest(token_q.encode("utf-8"), expected.encode("utf-8")):
        _set_session_cookie(response, request)


def ui_router() -> APIRouter:
    router = APIRouter()

    @router.post(AUTH_SESSION_PATH)
    async def create_session(body: SessionRequest, request: Request):
        client = request.client.host if request.client else "unknown"
        if _too_many_fails(client):
            raise HTTPException(status_code=429, detail="Слишком много попыток")
        expected = os.getenv("MONIKA_API_TOKEN", "").strip()
        if not expected:
            # Dev-режим без токена: middleware и так пропускает всё.
            return {"status": "ok", "auth": "disabled"}
        if not hmac.compare_digest(body.token.strip().encode("utf-8"), expected.encode("utf-8")):
            _fails[client].append(time.monotonic())
            raise HTTPException(status_code=401, detail="Неверный токен")
        _fails.pop(client, None)
        resp = JSONResponse({"status": "ok"})
        _set_session_cookie(resp, request)
        return resp

    @router.delete(AUTH_SESSION_PATH)
    async def delete_session():
        resp = JSONResponse({"status": "ok"})
        resp.delete_cookie(SESSION_COOKIE, path="/")
        return resp

    def _serve_static(path: str):
        index = STATIC_DIR / "index.html"
        if not index.is_file():
            return None
        if not path:
            return None
        candidate = (STATIC_DIR / path).resolve()
        try:
            candidate.relative_to(STATIC_DIR.resolve())
        except ValueError:
            raise HTTPException(status_code=404)
        if candidate.is_file():
            headers = {"Cache-Control": "public, max-age=31536000, immutable"} if path.startswith("assets/") else None
            return FileResponse(candidate, headers=headers)
        if path.startswith("assets/"):
            raise HTTPException(status_code=404)
        return None

    @router.get(SPA_PREFIX, include_in_schema=False)
    @router.get(SPA_PREFIX + "/{path:path}", include_in_schema=False)
    async def serve_dashboard(request: Request, path: str = ""):
        index = STATIC_DIR / "index.html"
        if not index.is_file():
            resp = _not_built()
        else:
            static_resp = _serve_static(path)
            if static_resp is not None:
                resp = static_resp
            else:
                # SPA fallback: клиентский роутер сам разберёт /dashboard/debug/traces и т.п.
                resp = FileResponse(index, headers={"Cache-Control": "no-cache"})
        _apply_query_token_cookie(request, resp)
        return resp

    @router.get(LEGACY_UI_PREFIX, include_in_schema=False)
    @router.get(LEGACY_UI_PREFIX + "/{path:path}", include_in_schema=False)
    async def redirect_legacy_ui(request: Request, path: str = ""):
        target = SPA_PREFIX + (("/" + path) if path else "")
        if request.url.query:
            target += "?" + request.url.query
        return RedirectResponse(url=target, status_code=307)

    return router
