"""FastAPI router for MoniDoctor, RAM diagnostic bundles, and GitHub similar issues."""
from __future__ import annotations

import ipaddress
import logging
import os
import time
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import quote

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from backend.diagnostics.collector import collect_server_bundle
from backend.diagnostics.doctor import run_moni_doctor
from backend.diagnostics.redactor import SecretRedactor
from backend.security.action_log import log_action

logger = logging.getLogger("monika.diagnostics")


class BundleRequest(BaseModel):
    category: str = Field(default="auto", max_length=32)
    user_description: str = Field(default="", max_length=1500)
    format: str = Field(default="json", pattern=r"^(json|zip)$")
    include_last_turn_meta: bool = True


def _is_loopback_request(request: Request) -> bool:
    if request.headers.get("x-forwarded-for") or request.headers.get("x-real-ip") or request.headers.get("forwarded"):
        return False
    client = request.client
    if client is None or not client.host:
        return False
    if client.host == "testclient":
        return True
    try:
        ip = ipaddress.ip_address(client.host)
        return ip.is_loopback or (ip.is_private and not ip.is_unspecified)
    except ValueError:
        return False


def diagnostics_router(runtime_provider: Callable[[], Any]) -> APIRouter:
    router = APIRouter(tags=["diagnostics"])
    last_bundle_mono = [0.0]

    def _runtime() -> Any:
        return runtime_provider() if callable(runtime_provider) else runtime_provider

    @router.get("/api/diagnostics/doctor")
    async def get_moni_doctor():
        rt = _runtime()
        report = await run_moni_doctor(rt)
        return {"status": "ok", "doctor": report}

    @router.post("/api/diagnostics/bundle")
    async def create_diagnostic_bundle(request: Request, req: Optional[BundleRequest] = None):
        rt = _runtime()
        cfg = rt.get("config") if hasattr(rt, "get") else getattr(rt, "config", None)
        diag_cfg = getattr(cfg, "diagnostics", None) if cfg is not None else None
        if diag_cfg is not None and not getattr(diag_cfg, "allow_remote_bundle", True):
            log_action("diagnostics", "diagnostics.bundle", status="denied", actor="api", details={"reason": "disabled"})
            raise HTTPException(status_code=403, detail="Удалённая сборка багрепорта отключена в config.yaml")

        api_token = (os.getenv("MONIKA_API_TOKEN") or "").strip()
        if not api_token and not _is_loopback_request(request):
            log_action("diagnostics", "diagnostics.bundle", status="denied", actor="api", details={"reason": "loopback_only_without_token"})
            raise HTTPException(status_code=403, detail="Без MONIKA_API_TOKEN сборка багрепорта разрешена строго с localhost")

        now_mono = time.monotonic()
        rate_s = float(getattr(diag_cfg, "rate_limit_seconds", 10.0) if diag_cfg is not None else 10.0)
        if rate_s > 0 and last_bundle_mono[0] > 0 and (now_mono - last_bundle_mono[0]) < rate_s:
            raise HTTPException(status_code=429, detail=f"Слишком частые запросы багрепорта (лимит 1/{int(rate_s)}с)")
        last_bundle_mono[0] = now_mono

        body = req or BundleRequest()
        max_mb = int(getattr(diag_cfg, "max_bundle_mb", 5) if diag_cfg is not None else 5)
        bundle = await collect_server_bundle(
            rt,
            category=body.category,
            user_description=body.user_description,
            include_last_turn_meta=body.include_last_turn_meta,
            max_bundle_bytes=max(1, max_mb) * 1024 * 1024,
        )

        # Audit trail
        try:
            agent_loop = rt.get("agent_loop") if hasattr(rt, "get") else getattr(rt, "agent_loop", None)
            guard = getattr(getattr(agent_loop, "tool_registry", None), "guard", None)
            if guard is not None and hasattr(guard, "audit"):
                guard.audit(
                    "diagnostics.bundle",
                    {"category": bundle["category"], "format": body.format, "redacted": bundle["redacted_count"]},
                    True,
                )
        except Exception:
            pass
        log_action(
            "diagnostics",
            "diagnostics.bundle",
            actor="dashboard",
            details={
                "category": bundle["category"],
                "format": body.format,
                "size_bytes": bundle["size_bytes"],
                "redacted_count": bundle["redacted_count"],
            },
        )

        if body.format == "zip":
            ts = time.strftime("%Y%m%d_%H%M%S")
            return Response(
                content=bundle["zip_bytes"],
                media_type="application/zip",
                headers={
                    "Content-Disposition": f'attachment; filename="emerald_mind_server_bundle_{ts}.zip"',
                    "X-Redacted-Count": str(bundle["redacted_count"]),
                },
            )

        return {
            "status": "ok",
            "category": bundle["category"],
            "redacted_count": bundle["redacted_count"],
            "size_bytes": bundle["size_bytes"],
            "summary_md": bundle["summary_md"],
            "github_issue_url": bundle["github_issue_url"],
            "doctor": bundle["doctor"],
            "files": [
                {"name": name, "size": len(content.encode("utf-8")), "content": content}
                for name, content in sorted(bundle["files"].items())
            ],
        }

    @router.get("/api/diagnostics/similar-issues")
    async def search_similar_issues(signature: str = Query(default="", max_length=160)):
        sig = (signature or "").strip()
        if not sig:
            return {"status": "ok", "issues": []}
        rt = _runtime()
        cfg = rt.get("config") if hasattr(rt, "get") else getattr(rt, "config", None)
        redactor = SecretRedactor()
        clean_sig, _ = redactor.sanitize_file_text("signature.txt", sig)
        clean_sig = clean_sig.strip()
        if not clean_sig:
            return {"status": "ok", "issues": []}
        repo = getattr(getattr(cfg, "diagnostics", None), "github_repo", "Ropfire/MAS-0.12.18-RU")
        q = quote(f"repo:{repo} is:issue is:open {clean_sig}")
        url = f"https://api.github.com/search/issues?q={q}&per_page=3"
        issues: List[Dict[str, Any]] = []
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                resp = await client.get(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "EmeraldMind-MoniDoctor/1.0"})
                if resp.status_code == 200:
                    data = resp.json()
                    for item in (data.get("items") or [])[:3]:
                        issues.append({
                            "number": item.get("number"),
                            "title": item.get("title"),
                            "html_url": item.get("html_url"),
                            "state": item.get("state"),
                        })
        except Exception as exc:
            logger.debug("GitHub similar-issues lookup skipped: %s", exc)
        return {"status": "ok", "issues": issues}

    return router
