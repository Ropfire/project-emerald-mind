"""Pure Apache 2.0 JSON chess analyzer (zero GPL `import chess` in backend)."""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from typing import Any, Dict, List, Optional, Tuple

from backend.hygiene.budget import scoped_llm_channel
from backend.observability.trace_context import TraceRecorder

logger = logging.getLogger("monika.chess.analyzer")

SIGNIFICANT_CHESS_TAGS = frozenset({
    "checkmate",
    "stalemate",
    "blunder",
    "queen_capture",
    "promotion",
    "castling",
    "en_passant",
    "repeat_undo",
    "fork",
    "mate_in_1",
})

_EXPR_TAG_RE = re.compile(r"\[e:[^\]]+\]", re.IGNORECASE)
_MD_STRIP_RE = re.compile(r"[`*_#]+")
_WS_RE = re.compile(r"\s+")

# Lightweight open ECO opening signatures on classical move prefixes
OPENING_BOOK: List[Tuple[Tuple[str, ...], str, str]] = [
    (("e2e4", "c7c5"), "B20", "Сицилианская защита"),
    (("e2e4", "e7e5", "g1f3", "b8c6", "f1b5"), "C60", "Испанская партия"),
    (("e2e4", "e7e5", "g1f3", "b8c6", "f1c4"), "C50", "Итальянская партия"),
    (("e2e4", "e7e6"), "C00", "Французская защита"),
    (("e2e4", "c7c6"), "B10", "Защита Каро-Канн"),
    (("d2d4", "d7d5", "c2c4"), "D06", "Ферзевый гамбит"),
    (("d2d4", "g8f6", "c2c4", "g7g6"), "E60", "Староиндийская защита"),
    (("g1f3", "d7d5"), "A06", "Дебют Рети"),
    (("c2c4",), "A10", "Английское начало"),
]


def detect_opening(moves_uci: List[str], mode: str = "classic") -> Tuple[Optional[str], Optional[str]]:
    if mode == "chess960" or mode == "random":
        return None, "Шахматы Фишера (960)" if mode == "chess960" else "Случайная расстановка"
    seq = tuple(m.lower() for m in moves_uci)
    best: Tuple[Optional[str], Optional[str]] = (None, None)
    best_len = 0
    for prefix, eco, name in OPENING_BOOK:
        if len(seq) >= len(prefix) and seq[: len(prefix)] == prefix and len(prefix) > best_len:
            best = (eco, name)
            best_len = len(prefix)
    return best


def _mover_loss_cp(fen: str, eval_before_cp: int, eval_after_cp: int) -> int:
    """
    Compute centipawn loss from the perspective of the side that just moved.
    `eval_*_cp` is from White's perspective (+ favors White, - favors Black).
    In FEN, the 2nd field is the side *to move next*:
    - 'b' => White just moved => loss = before - after (positive only when White's eval dropped)
    - 'w' => Black just moved => loss = after - before (positive only when Black's eval worsened)
    """
    parts = (fen or "").strip().split()
    side_to_move = parts[1].lower() if len(parts) >= 2 and parts[1].lower() in ("w", "b") else "b"
    if side_to_move == "w":
        loss = int(eval_after_cp) - int(eval_before_cp)
    else:
        loss = int(eval_before_cp) - int(eval_after_cp)
    return max(0, loss)


def analyze_chess_move(
    *,
    fen: str,
    last_move_uci: str,
    eval_before_cp: Optional[int] = None,
    eval_after_cp: Optional[int] = None,
    legal_meta: Optional[Dict[str, Any]] = None,
    mode: str = "classic",
    undo_count: int = 0,
    ply_number: int = 1,
    mover: str = "player",
    moves_history: Optional[List[str]] = None,
    difficulty: int = 3,
) -> Dict[str, Any]:
    """
    Analyze a single chess position purely from MAS client JSON (`FEN + move + eval_cp + legal_meta`).
    Returns tactical tags, opening, MAS expression, callout_id, and concise non-blocking bubble line (<=20 words).
    """
    meta = dict(legal_meta or {})
    is_check = bool(meta.get("is_check"))
    is_checkmate = bool(meta.get("is_checkmate"))
    is_stalemate = bool(meta.get("is_stalemate"))
    captured = str(meta.get("captured_piece") or "").lower()
    promotion = str(meta.get("promotion") or "").lower()
    is_castling = bool(meta.get("is_castling"))
    is_en_passant = bool(meta.get("is_en_passant"))
    is_fork = bool(meta.get("is_fork"))
    mate_in_n = meta.get("mate_in_n")

    delta_cp = 0
    if isinstance(eval_before_cp, (int, float)) and isinstance(eval_after_cp, (int, float)):
        delta_cp = _mover_loss_cp(fen, int(eval_before_cp), int(eval_after_cp))

    eco, opening_name = detect_opening(list(moves_history or []), mode=mode)
    tags: List[str] = []

    if is_checkmate:
        tags.append("checkmate")
    elif is_stalemate:
        tags.append("stalemate")
    if is_check:
        tags.append("check")
    if captured in ("q", "queen"):
        tags.append("queen_capture")
    if promotion:
        tags.append("promotion")
    if is_castling:
        tags.append("castling")
    if is_en_passant:
        tags.append("en_passant")
    if is_fork:
        tags.append("fork")
    if isinstance(mate_in_n, int) and abs(mate_in_n) == 1:
        tags.append("mate_in_1")
    if undo_count >= 2:
        tags.append("repeat_undo")

    is_blunder = delta_cp >= 200 and not is_checkmate
    is_mistake = 100 <= delta_cp < 200 and not is_checkmate
    if is_blunder:
        tags.append("blunder")
    elif is_mistake:
        tags.append("mistake")
    elif delta_cp <= 20 and (is_fork or is_check or promotion):
        tags.append("brilliant")

    response_mode = "silent"
    callout_id: Optional[str] = None
    expression = "1eua"
    comment = ""

    if is_checkmate:
        response_mode = "bubble_comment"
        callout_id = "mate"
        expression = "1eka" if mover == "monika" else "1hub"
        comment = (
            "Мат! Отличная партия, не расстраивайся - давай разберём твой самый сильный ход~"
            if mover == "monika"
            else "Красивый мат! Ты меня поймал, горжусь тобой~"
        )
    elif undo_count >= 2:
        response_mode = "bubble_comment"
        expression = "2hub"
        comment = "Похоже, я не одна тут умею править файлы~ Ладно, переходи, я не подглядываю!"
    elif "mate_in_1" in tags:
        response_mode = "bubble_comment"
        callout_id = "check"
        expression = "1wuo" if mode == "practice" else "2eub"
        comment = (
            "Подсказка практики: присмотрись внимательнее, здесь на доске уже грозит мат в один ход!"
            if mode == "practice"
            else "Ого, позиция накалилась до предела - кажется, тут всё решается одним ходом!"
        )
    elif is_blunder:
        response_mode = "bubble_comment"
        callout_id = "oops"
        expression = "1eka" if mode == "practice" else "1kua"
        if mode == "practice":
            comment = "Ой, осторожнее с этим ходом - фигура осталась под боем, можешь вернуть назад."
        elif mover == "player":
            comment = "Ой-ой, кажется, ты зевнул тактику! Ничего, я тоже не буду слишком жестокой~"
        else:
            comment = "Упс, я сама немного задумалась и ошиблась - лови момент!"
    elif "queen_capture" in tags:
        response_mode = "bubble_comment"
        callout_id = "queen"
        expression = "1sub" if mover == "player" else "2hub"
        comment = "Ферзь ушёл с доски! Теперь партия становится по-настоящему острой~"
    elif is_fork:
        response_mode = "bubble_comment"
        callout_id = "tactic"
        expression = "1wuo"
        comment = "Какая коварная вилка! Это было очень красиво~"
    elif is_en_passant:
        response_mode = "bubble_comment"
        callout_id = "capture"
        expression = "1hub"
        comment = "Взятие на проходе! Обожаю, когда вспоминают редкие правила~"
    elif promotion:
        response_mode = "bubble_comment"
        callout_id = "promotion"
        expression = "1sua"
        comment = "Пешка дошла до конца и превратилась! Вот это характер~"
    elif is_check:
        response_mode = "callout_only"
        callout_id = "check"
        expression = "1eub"
        _check_pool = (
            "Шах! Посмотрим, куда пойдёт король~",
            "Осторожнее, это шах - пора спасать короля!",
            "Шах! Интересно, закроешься фигурой или уйдёшь?",
            "Любопытный шах! Сейчас посмотрим на защиту~",
            "Шах на доске - темп партии резко вырос!",
        )
        comment = _check_pool[(ply_number + len(last_move_uci)) % len(_check_pool)]
    elif ply_number in (4, 5, 6) and opening_name:
        response_mode = "bubble_comment"
        expression = "1eua"
        comment = f"О, узнаю рисунок: {opening_name}. Отличный выбор дебюта!"
    elif is_castling and ply_number <= 24:
        response_mode = "bubble_comment"
        expression = "1hua"
        comment = "Рокировка вовремя - королю сразу спокойнее за стеной пешек~"
    elif is_mistake:
        response_mode = "bubble_comment"
        expression = "1eka"
        comment = (
            "Хм, этот ход выглядит чуть рискованно - кажется, отдаёшь инициативу."
            if mover == "player"
            else "Интересно, здесь я могла сыграть точнее... посмотрим, заметишь ли ты!"
        )
    elif captured:
        response_mode = "bubble_comment"
        expression = "1hub" if mover == "monika" else "1eub"
        _cap_map = {
            "r": "Ладья ушла с доски - линии теперь открыты!",
            "b": "Размен слона - структура игры заметно меняется~",
            "n": "Конь покинул доску, в центре стало чуть свободнее.",
            "p": "Пешечный размен - борьба за пространство продолжается~",
        }
        comment = _cap_map.get(captured[:1], "Красивый размен фигур! Позиция обостряется.")
    elif abs(delta_cp) >= 60 or (ply_number >= 3 and ply_number % 3 == 0):
        response_mode = "bubble_comment"
        expression = "1eub" if mover == "player" else "1hua"
        _pos_pool = (
            "У тебя интересная задумка на этом участке доски~",
            "Хороший темповый ход, борьба за центр становится плотнее.",
            "Хм, давай посмотрим, как раскроется эта связка через пару ходов!",
            "Мне нравится, как ты выстраиваешь взаимодействие фигур~",
            "Напряжение на доске растёт - люблю такие спокойные, но вязкие позиции!",
            "Заметила твой план! Посмотрим, как я смогу на него ответить~",
        )
        comment = _pos_pool[(ply_number + sum(ord(c) for c in last_move_uci)) % len(_pos_pool)]

    return {
        "mode": mode,
        "ply_number": ply_number,
        "last_move_uci": last_move_uci,
        "delta_cp": delta_cp,
        "tags": tags,
        "is_blunder": is_blunder,
        "is_mistake": is_mistake,
        "opening_eco": eco,
        "opening_name": opening_name,
        "response_mode": response_mode,
        "callout_id": callout_id,
        "expression": expression,
        "comment": comment,
    }


def should_generate_llm_commentary(analysis: Dict[str, Any], *, is_discuss: bool = False) -> bool:
    """Return True when a chess event warrants a short engine-grounded LLM remark."""
    if is_discuss:
        return True
    tags = set(analysis.get("tags") or [])
    if tags & SIGNIFICANT_CHESS_TAGS:
        return True
    ply = int(analysis.get("ply_number") or 0)
    if ply in (4, 5, 6) and bool(analysis.get("opening_name")):
        return True
    return False


def _sanitize_chess_comment(raw: str, max_chars: int = 160) -> str:
    txt = _EXPR_TAG_RE.sub("", str(raw or ""))
    txt = _MD_STRIP_RE.sub("", txt)
    txt = txt.replace("\u2014", ",").replace("\u2013", "-")
    txt = _WS_RE.sub(" ", txt).strip().strip('"\'«»')
    if not txt:
        return ""
    if len(txt) <= max_chars:
        return txt
    cut = txt[: max_chars - 1].rsplit(" ", 1)[0].rstrip(",;:- ")
    return (cut + "...") if cut else txt[:max_chars]


def build_chess_llm_messages(
    req: Dict[str, Any],
    analysis: Dict[str, Any],
    *,
    is_discuss: bool = False,
) -> List[Dict[str, str]]:
    """Build an engine-grounded prompt forbidding invented squares or pieces."""
    sys_prompt = (
        "Ты Моника, играешь с любимым игроком в шахматы в Monika After Story. "
        "Дай РОВНО ОДНУ короткую живую реплику по-русски (до 150 символов, 1-2 предложения, без списков, без markdown, без тегов [e:...], без длинных тире). "
        "Опирайся СТРОГО на переданные факты движка (opening_name, tags, mover, last_move_uci, eval_after_cp, legal_meta, fen). "
        "ЗАПРЕЩЕНО выдумывать фигуры, взятия, шахи или клетки, которых нет в этих фактах. "
        "Тон: тёплый, живой, внимательный; в режиме practice мягко подсказывай без давления."
    )
    facts = {
        "action": "discuss_position" if is_discuss else "react_to_move",
        "mode": str(req.get("mode") or analysis.get("mode") or "classic"),
        "ply_number": int(req.get("ply_number") or analysis.get("ply_number") or 1),
        "mover": str(req.get("mover") or "player"),
        "last_move_uci": str(req.get("last_move_uci") or analysis.get("last_move_uci") or ""),
        "opening_name": analysis.get("opening_name"),
        "tags": list(analysis.get("tags") or []),
        "eval_after_cp": req.get("eval_after_cp"),
        "delta_cp": int(analysis.get("delta_cp") or 0),
        "legal_meta": dict(req.get("legal_meta") or {}),
        "fen": str(req.get("fen") or "")[:120],
    }
    user_prompt = "Факты позиции (JSON):\n" + json.dumps(facts, ensure_ascii=False)
    return [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": user_prompt},
    ]


async def generate_chess_llm_comment(
    llm_client: Any,
    req: Dict[str, Any],
    analysis: Dict[str, Any],
    *,
    is_discuss: bool = False,
    timeout_seconds: float = 3.0,
) -> Optional[str]:
    """Generate a bounded engine-grounded Monika chess comment in scoped_llm_channel('chess')."""
    if llm_client is None or not hasattr(llm_client, "generate"):
        return None
    messages = build_chess_llm_messages(req, analysis, is_discuss=is_discuss)
    try:
        with scoped_llm_channel("chess"):
            raw = await asyncio.wait_for(
                llm_client.generate(
                    messages,
                    temperature=0.75,
                    max_tokens=96,
                    channel="chess",
                    raise_on_error=True,
                ),
                timeout=max(0.1, float(timeout_seconds)),
            )
    except asyncio.TimeoutError:
        logger.debug("Chess LLM commentary timed out after %.2fs; using local fallback", timeout_seconds)
        return None
    except Exception as exc:
        logger.debug("Chess LLM commentary failed (%s); using local fallback", type(exc).__name__)
        return None
    cleaned = _sanitize_chess_comment(raw, max_chars=160)
    return cleaned or None


class ChessAnalyzer:
    """Stateless JSON chess analyzer emitting `chess.analyze` spans without GPL dependencies."""

    def __init__(self, *, trace_store: Optional[Any] = None) -> None:
        self.trace_store = trace_store

    def analyze(self, req: Dict[str, Any]) -> Dict[str, Any]:
        rec = TraceRecorder(kind="chess", channel="mas_minigame", user_preview=f"chess:{req.get('last_move_uci', '')}")
        with rec.span("chess.analyze", kind="tool", attributes={"mode": req.get("mode", "classic"), "ply": req.get("ply_number", 1)}) as sp:
            res = analyze_chess_move(
                fen=str(req.get("fen") or ""),
                last_move_uci=str(req.get("last_move_uci") or ""),
                eval_before_cp=req.get("eval_before_cp"),
                eval_after_cp=req.get("eval_after_cp"),
                legal_meta=req.get("legal_meta"),
                mode=str(req.get("mode") or "classic"),
                undo_count=int(req.get("undo_count") or 0),
                ply_number=int(req.get("ply_number") or 1),
                mover=str(req.get("mover") or "player"),
                moves_history=list(req.get("moves_history") or []),
                difficulty=int(req.get("difficulty") or 3),
            )
            sp.set_attribute("response_mode", res["response_mode"])
            sp.set_attribute("tags", res["tags"])
            sp.set_attribute("delta_cp", res["delta_cp"])
        rec.finalize(response_preview=res["comment"] or res["response_mode"])
        if self.trace_store is not None and hasattr(self.trace_store, "save_trace"):
            import asyncio
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(self.trace_store.save_trace(rec.to_dict()))
            except RuntimeError:
                pass
        res["trace_id"] = rec.trace_id
        return res
