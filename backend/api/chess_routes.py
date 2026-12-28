"""FastAPI routes for Chess AI Companion (/api/chess/*)."""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from backend.chess.analyzer import generate_chess_llm_comment, should_generate_llm_commentary


class ChessMoveRequest(BaseModel):
    game_id: str = Field(default="default", min_length=1, max_length=64)
    fen: str = Field(..., min_length=5, max_length=256)
    last_move_uci: str = Field(default="", max_length=12)
    eval_before_cp: Optional[int] = None
    eval_after_cp: Optional[int] = None
    legal_meta: Dict[str, Any] = Field(default_factory=dict)
    mode: str = "classic"
    undo_count: int = 0
    ply_number: int = 1
    mover: str = "player"
    moves_history: List[str] = Field(default_factory=list)
    difficulty: int = 3


class ChessDiscussRequest(BaseModel):
    game_id: str = "default"
    fen: str = ""
    mode: str = "classic"
    eval_after_cp: Optional[int] = None
    legal_meta: Dict[str, Any] = Field(default_factory=dict)
    ply_number: int = 1


class ChessFinishRequest(BaseModel):
    game_id: str = Field(default="default", min_length=1, max_length=64)
    result: str = "abort"
    winner: str = "aborted"
    mode: str = "classic"
    pgn_text: str = ""
    duration_seconds: Optional[float] = None
    ply_count: Optional[int] = None


def chess_router(
    *,
    analyzer_provider: Callable[[], Any],
    session_provider: Callable[[], Any],
    milestone_provider: Optional[Callable[[], Any]] = None,
    llm_client_provider: Optional[Callable[[], Any]] = None,
    llm_timeout_seconds: float = 3.0,
) -> APIRouter:
    r = APIRouter(prefix="/api/chess", tags=["chess"])

    def _get_llm() -> Any:
        if llm_client_provider is None:
            return None
        return llm_client_provider() if callable(llm_client_provider) else llm_client_provider

    @r.post("/move")
    async def analyze_move(req: ChessMoveRequest) -> Dict[str, Any]:
        az = analyzer_provider()
        sm = session_provider()
        if az is None or sm is None:
            raise HTTPException(503, "Chess subsystem unavailable")
        payload = req.model_dump()
        analysis = az.analyze(payload)
        sm.register_move_state(
            game_id=req.game_id,
            ply_number=req.ply_number,
            mode=req.mode,
            opening_eco=analysis.get("opening_eco"),
            opening_name=analysis.get("opening_name"),
            move_uci=req.last_move_uci,
            tags=analysis.get("tags"),
        )
        if sm.is_request_stale(game_id=req.game_id, req_ply=req.ply_number):
            analysis["stale"] = True
            analysis["canceled"] = True
            analysis["response_mode"] = "silent"
            analysis["comment"] = ""
            analysis["comment_source"] = "stale"
            return analysis

        analysis["stale"] = False
        analysis["canceled"] = False
        analysis["comment_source"] = "local" if analysis.get("comment") else "silent"

        llm_client = _get_llm()
        if llm_client is not None and should_generate_llm_commentary(analysis, is_discuss=False):
            llm_comment = await generate_chess_llm_comment(
                llm_client,
                payload,
                analysis,
                is_discuss=False,
                timeout_seconds=llm_timeout_seconds,
            )
            if sm.is_request_stale(game_id=req.game_id, req_ply=req.ply_number):
                analysis["stale"] = True
                analysis["canceled"] = True
                analysis["response_mode"] = "silent"
                analysis["comment"] = ""
                analysis["comment_source"] = "stale"
                return analysis
            if llm_comment:
                analysis["comment"] = llm_comment
                analysis["comment_source"] = "llm"
                if analysis.get("response_mode") == "silent":
                    analysis["response_mode"] = "bubble_comment"
        return analysis

    @r.post("/discuss")
    async def discuss_position(req: ChessDiscussRequest) -> Dict[str, Any]:
        az = analyzer_provider()
        if az is None:
            raise HTTPException(503, "ChessAnalyzer unavailable")
        payload = {**req.model_dump(), "last_move_uci": "", "undo_count": 0}
        analysis = az.analyze(payload)

        llm_client = _get_llm()
        llm_comment = await generate_chess_llm_comment(
            llm_client,
            payload,
            analysis,
            is_discuss=True,
            timeout_seconds=llm_timeout_seconds,
        )
        if llm_comment:
            analysis["comment"] = llm_comment
            analysis["comment_source"] = "llm"
            analysis["response_mode"] = "bubble_comment"
            analysis["expression"] = analysis.get("expression") or "1eub"
            return analysis

        if not analysis.get("comment"):
            eval_cp = req.eval_after_cp
            if isinstance(eval_cp, int) and abs(eval_cp) >= 150:
                analysis["comment"] = "Здесь уже есть ощутимый перевес, смотри внимательнее на связки и защиту короля!"
            else:
                analysis["comment"] = "Позиция живая и равная: ищи активный план для лёгких фигур и центр~"
            analysis["response_mode"] = "bubble_comment"
            analysis["expression"] = "1eub"
        analysis["comment_source"] = "local"
        return analysis

    @r.post("/finish")
    async def finish_game(req: ChessFinishRequest) -> Dict[str, Any]:
        sm = session_provider()
        if sm is None:
            raise HTTPException(503, "ChessSessionManager unavailable")
        res = await sm.finish_game(**req.model_dump())
        if res.get("persisted") and milestone_provider is not None:
            me = milestone_provider()
            if me is not None and hasattr(me, "record_capability_success"):
                try:
                    await me.record_capability_success("minor_first_chess_game", channel="chess", context_meta={"mode": req.mode, "opening": res.get("opening_name")})
                except Exception:
                    pass
        return res

    @r.get("/history")
    async def chess_history(limit: int = 25) -> Dict[str, Any]:
        sm = session_provider()
        if sm is None:
            return {"games": [], "stats": {}}
        return await sm.get_history(limit=max(1, min(100, limit)))

    @r.get("/pgn/{game_id}")
    async def download_pgn(game_id: str) -> PlainTextResponse:
        sm = session_provider()
        if sm is None:
            raise HTTPException(503, "ChessSessionManager unavailable")
        pgn = await sm.get_pgn(game_id)
        if pgn is None:
            raise HTTPException(404, "PGN not found")
        safe_id = "".join(c for c in str(game_id or "") if c.isalnum() or c in "-_")[:48] or "game"
        return PlainTextResponse(
            content=pgn,
            media_type="application/x-chess-pgn",
            headers={"Content-Disposition": f'attachment; filename="{safe_id}.pgn"'},
        )

    return r
