"""Chess domain microagent plugin (active game state + chess keywords, sticky 3 turns)."""
from __future__ import annotations

import re
from typing import Any, Dict, Optional

from backend.agent.domains.plugins.base import DomainPlugin, InspectionVerdict, extract_ctx_signals

_CHESS_KEYWORD_RE = re.compile(
    r"(?:"
    r"\b(?:шахмат\w*|ферз\w*|ладь\w*|рокировк\w*|гамбит\w*|дебют\w*|эндшпил\w*|миттельшпил\w*|"
    r"пешк\w*|слон\w*\s+на\s+[a-h][1-8]|кон\w*\s+на\s+[a-h][1-8]|цугцванг\w*|вилка\s+на\s+доске|"
    r"шах\s+и\s+мат|поставил\w*\s+мат|мат\s+в\s+\d+|пат\s+на\s+доске|парти[яюией]\s+в\s+шахмат|"
    r"chess|checkmate|stalemate|stockfish|castling|en\s+passant|sicilian\s+defense)\b"
    r")",
    re.IGNORECASE,
)
_ALGEBRAIC_MOVE_RE = re.compile(
    r"(?:\b[a-h][1-8]\s*[-x:]\s*[a-h][1-8](?:=[qrbn])?[+#]?\b|"
    r"\b[KQRBN][a-h]?[1-8]?x?[a-h][1-8][+#]?\b|"
    r"\bO-O(?:-O)?\b)"
)
_ENGINE_DUMP_RE = re.compile(r"\b(?:cp\s*[+-]?\d+|pv:\s*[a-h][1-8][a-h][1-8][^\n]*)", re.IGNORECASE)


class ChessPlugin(DomainPlugin):
    """Microagent for live MAS/board chess sessions and tactical commentary."""

    name = "chess"
    sticky_turns = 3
    tool_prefixes = ("chess_",)

    def __init__(self, chess_service: Optional[Any] = None) -> None:
        self.chess_service = chess_service

    def _service_is_active(self) -> bool:
        svc = self.chess_service
        if svc is None:
            return False
        for attr in ("is_active", "has_active_game"):
            fn = getattr(svc, attr, None)
            if callable(fn):
                try:
                    if bool(fn()):
                        return True
                except Exception:
                    pass
        active_flag = getattr(svc, "active", None)
        return bool(active_flag) if isinstance(active_flag, bool) else False

    def should_activate(
        self,
        ctx: Any,
        user_text: str = "",
        state: Optional[Dict[str, Any]] = None,
    ) -> bool:
        text, merged = extract_ctx_signals(ctx, user_text=user_text, state=state)
        if bool(merged.get("chess_active")) or self._service_is_active():
            return True
        chess_state = merged.get("chess_state")
        if isinstance(chess_state, dict) and bool(chess_state.get("active", chess_state.get("fen"))):
            return True
        if str(merged.get("location") or "").lower() == "chess":
            return True
        if not text:
            return False
        return bool(_CHESS_KEYWORD_RE.search(text) or _ALGEBRAIC_MOVE_RE.search(text))

    def microagent_prompt(
        self,
        ctx: Any,
        state: Optional[Dict[str, Any]] = None,
    ) -> str:
        _, merged = extract_ctx_signals(ctx, state=state)
        chess_state = merged.get("chess_state") if isinstance(merged.get("chess_state"), dict) else {}
        if not chess_state and self.chess_service is not None and hasattr(self.chess_service, "snapshot"):
            try:
                snap = self.chess_service.snapshot()
                if isinstance(snap, dict):
                    chess_state = snap
            except Exception:
                chess_state = {}

        lines = [
            "=== РЕЖИМ ШАХМАТ (MICROAGENT) ===",
            "- Вы играете или обсуждаете шахматную партию. Говори живо, с легким азартом и игривой конкуренцией Моники.",
            "- Не сыпь сырыми оценками движка (cp/pv/depth) и не диктуй сухие списки вариантов; объясняй идеи человеческим языком.",
        ]
        fen = str(chess_state.get("fen") or "").strip()
        if fen:
            lines.append(f"- Текущая позиция (FEN): {fen[:120]}")
        last_move = str(chess_state.get("last_move") or "").strip()
        if last_move:
            lines.append(f"- Последний ход: {last_move}")
        side = str(chess_state.get("turn") or chess_state.get("side_to_move") or "").strip()
        if side:
            lines.append(f"- Чья очередь хода: {side}")
        return "\n".join(lines)

    def inspect_tool(
        self,
        ctx: Any,
        tool_name: str,
        arguments: Optional[Dict[str, Any]] = None,
        state: Optional[Dict[str, Any]] = None,
    ) -> Optional[InspectionVerdict]:
        _ = (arguments,)
        _, merged = extract_ctx_signals(ctx, state=state)
        if tool_name.startswith("chess_"):
            if str(merged.get("mode") or "").lower() == "idle":
                return InspectionVerdict(
                    decision="deny",
                    inspector="plugin:chess",
                    reason="chess tools are disabled in idle mode",
                )
            return InspectionVerdict(
                decision="allow",
                inspector="plugin:chess",
                reason="chess tool allowed during active chess context",
            )
        return None

    def filter_output(
        self,
        ctx: Any,
        output: Dict[str, Any],
        state: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        _ = (ctx, state)
        clean = str(output.get("clean_text") or "")
        if clean and _ENGINE_DUMP_RE.search(clean):
            updated = dict(output)
            updated["clean_text"] = _ENGINE_DUMP_RE.sub("", clean).strip()
            return updated
        return output
