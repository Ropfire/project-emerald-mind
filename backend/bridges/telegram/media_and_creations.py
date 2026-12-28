"""RAM-only media processing (<=10MB), hybrid 4x4 + lazy sticker VLM cache, and creations."""
from __future__ import annotations

import asyncio
import base64
import inspect
import io
import logging
import random
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

import aiosqlite

from backend.diagnostics.redactor import SecretRedactor
from backend.hygiene.prompt_fence import TrustTier, fence_external_data
from backend.storage.sqlite_manager import SQLiteConnectionManager

logger = logging.getLogger("monika.telegram.media")

MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024  # 10 MB RAM cap
MAX_PDF_PAGES = 10
MAX_PDF_TEXT_BYTES = 24 * 1024
PDF_TIMEOUT_SECONDS = 5.0
FFMPEG_MAX_SECONDS = 60
FFMPEG_TIMEOUT_SECONDS = 10.0
DEFAULT_MONIKA_STICKER_PACK = "Monika_nya"

_FFMPEG_SEMAPHORE = asyncio.Semaphore(1)


def _extract_pdf_sync(raw_bytes: bytes, max_pages: int = MAX_PDF_PAGES, max_bytes: int = MAX_PDF_TEXT_BYTES) -> str:
    try:
        from pypdf import PdfReader
    except ImportError:
        try:
            from PyPDF2 import PdfReader  # type: ignore
        except ImportError:
            return "[PDF: парсер pypdf не установлен]"

    reader = PdfReader(io.BytesIO(raw_bytes))
    chunks: List[str] = []
    total_len = 0
    for idx, page in enumerate(reader.pages[:max_pages]):
        txt = (page.extract_text() or "").strip()
        if txt:
            chunks.append(txt)
            total_len += len(txt.encode("utf-8", "ignore"))
        if total_len >= max_bytes:
            break
    joined = "\n\n".join(chunks)
    encoded = joined.encode("utf-8", "ignore")[:max_bytes]
    return encoded.decode("utf-8", "ignore")


async def extract_pdf_text_bounded(raw_bytes: bytes) -> str:
    if len(raw_bytes) > MAX_ATTACHMENT_BYTES:
        raise ValueError("PDF exceeds 10 MB limit")
    return await asyncio.wait_for(
        asyncio.to_thread(_extract_pdf_sync, raw_bytes, MAX_PDF_PAGES, MAX_PDF_TEXT_BYTES),
        timeout=PDF_TIMEOUT_SECONDS,
    )


async def extract_video_note_audio_and_frame(
    video_bytes: bytes,
    *,
    ffmpeg_bin: str = "ffmpeg",
) -> Tuple[Optional[bytes], Optional[bytes]]:
    """Extract <=60s OGG audio + 1 keyframe JPEG strictly in RAM via stdin/stdout pipes under Semaphore(1)."""
    if len(video_bytes) > MAX_ATTACHMENT_BYTES:
        raise ValueError("Video note exceeds 10 MB limit")

    async with _FFMPEG_SEMAPHORE:
        def _run_ffmpeg(args: List[str]) -> Optional[bytes]:
            try:
                proc = subprocess.run(
                    [ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-t", str(FFMPEG_MAX_SECONDS), *args],
                    input=video_bytes,
                    capture_output=True,
                    timeout=FFMPEG_TIMEOUT_SECONDS,
                )
                if proc.returncode == 0 and proc.stdout:
                    return proc.stdout
            except Exception as exc:
                logger.debug("ffmpeg pipe failed: %s", exc)
            return None

        audio_bytes = await asyncio.to_thread(
            _run_ffmpeg,
            ["-i", "pipe:0", "-vn", "-c:a", "libopus", "-f", "ogg", "pipe:1"],
        )
        frame_bytes = await asyncio.to_thread(
            _run_ffmpeg,
            ["-i", "pipe:0", "-frames:v", "1", "-f", "image2", "-vcodec", "mjpeg", "pipe:1"],
        )
        return audio_bytes, frame_bytes


def build_4x4_sticker_grid(images_bytes: List[bytes], *, tile_size: int = 160) -> Optional[bytes]:
    """Stitch up to 16 stickers into a numbered 4x4 PNG grid on CPU (Pillow or stdlib fallback)."""
    if not images_bytes:
        return None
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        from backend.bridges.telegram.formatting import _stdlib_png
        return _stdlib_png(tile_size * 4, tile_size * 4, (30, 32, 36))

    batch = images_bytes[:16]
    cols, rows = 4, 4
    canvas = Image.new("RGB", (cols * tile_size, rows * tile_size), (30, 32, 36))
    draw = ImageDraw.Draw(canvas)
    for idx, raw in enumerate(batch):
        r = idx // cols
        c = idx % cols
        x0, y0 = c * tile_size, r * tile_size
        try:
            im = Image.open(io.BytesIO(raw)).convert("RGBA")
            im.thumbnail((tile_size - 16, tile_size - 16))
            bg = Image.new("RGBA", im.size, (30, 32, 36, 255))
            bg.paste(im, (0, 0), im)
            canvas.paste(bg.convert("RGB"), (x0 + 8, y0 + 14))
        except Exception:
            pass
        draw.text((x0 + 6, y0 + 2), f"#{idx + 1}", fill=(167, 243, 208))

    out = io.BytesIO()
    canvas.save(out, format="PNG")
    return out.getvalue()


_STICKER_MOOD_TOKENS: Dict[str, Tuple[str, ...]] = {
    "warm": ("warm", "love", "тёпл", "тепл", "нежн", "обним", "сердц", "любов", "мил", "💕", "❤️", "💖", "🥰", "😊", "🤗", "😘", "💗", "💞", "☺️"),
    "love": ("love", "warm", "любов", "сердц", "поцел", "нежн", "💕", "❤️", "💖", "🥰", "😘", "💗", "💞", "😍"),
    "happy": ("happy", "joy", "радост", "улыб", "весел", "смех", "счаст", "😊", "😄", "😁", "😆", "😂", "🥳", "✨", "🌟", "😺"),
    "tease": ("tease", "smug", "playful", "игр", "подмиг", "хитр", "дразн", "шут", "😏", "😜", "🤪", "😉", "😈", "🤨", "😼", "🤭"),
    "support": ("support", "care", "comfort", "поддерж", "утеш", "обним", "забот", "жале", "🥺", "🤗", "💕", "❤️", "🫂", "🌸", "😊"),
    "shy": ("shy", "blush", "смущ", "красн", "стесн", "😳", "🙈", "😊", "🥰", "🥺"),
    "sad": ("sad", "cry", "груст", "печал", "плач", "тоск", "😢", "😭", "😔", "🥺", "💔", "😞"),
    "angry": ("angry", "mad", "pout", "зл", "обид", "серд", "дуется", "😤", "😡", "🤬", "😠", "💢"),
    "surprised": ("surprised", "shock", "удив", "шок", "😮", "😲", "😱", "😳", "👀", "👁"),
    "tired": ("tired", "sleep", "устал", "сон", "зева", "😴", "🥱", "🥴", "😪"),
}


class StickerCacheManager:
    """Hybrid VLM sticker index: 4x4 batch for Monika's own pack + lazy 1-by-1 cache by file_unique_id."""

    def __init__(
        self,
        db_path: Union[str, Path],
        *,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db_path = str(Path(db_path).resolve().absolute())
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._manager: Optional[SQLiteConnectionManager] = None
        self._db: Optional[aiosqlite.Connection] = None
        self._init_lock = asyncio.Lock()

    async def initialize(self) -> None:
        async with self._init_lock:
            if self._db is not None:
                return
            mgr = SQLiteConnectionManager.for_path(self.db_path)
            conn = await mgr.acquire()
            self._manager = mgr
            self._db = conn
            async with mgr.write_transaction() as tx:
                await tx.execute(
                    """
                    CREATE TABLE IF NOT EXISTS telegram_sticker_cache (
                        file_unique_id TEXT PRIMARY KEY,
                        file_id TEXT NOT NULL,
                        set_name TEXT,
                        emoji TEXT,
                        vlm_description TEXT NOT NULL,
                        emotion_tags TEXT,
                        is_monika_collection INTEGER NOT NULL DEFAULT 0,
                        seen_count INTEGER NOT NULL DEFAULT 1,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )

    async def close(self) -> None:
        if self._manager is not None:
            await self._manager.release()
            self._manager = None
            self._db = None

    async def _ensure_init(self) -> None:
        if self._db is None:
            await self.initialize()

    async def lookup(self, file_unique_id: str) -> Optional[Dict[str, Any]]:
        await self._ensure_init()
        assert self._db is not None and self._manager is not None
        cur = await self._db.execute(
            """
            SELECT file_unique_id, file_id, set_name, emoji, vlm_description, emotion_tags, is_monika_collection, seen_count
            FROM telegram_sticker_cache WHERE file_unique_id = ?
            """,
            (file_unique_id,),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        return {
            "file_unique_id": row[0],
            "file_id": row[1],
            "set_name": row[2],
            "emoji": row[3],
            "vlm_description": row[4],
            "emotion_tags": row[5],
            "is_monika_collection": bool(row[6]),
            "seen_count": int(row[7] or 1),
        }

    async def upsert(
        self,
        *,
        file_unique_id: str,
        file_id: str,
        vlm_description: str,
        set_name: Optional[str] = None,
        emoji: Optional[str] = None,
        emotion_tags: Optional[str] = None,
        is_monika_collection: bool = False,
    ) -> None:
        await self._ensure_init()
        assert self._manager is not None
        now_str = self._now_fn().isoformat()
        async with self._manager.write_transaction() as tx:
            await tx.execute(
                """
                INSERT INTO telegram_sticker_cache
                    (file_unique_id, file_id, set_name, emoji, vlm_description, emotion_tags, is_monika_collection, seen_count, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(file_unique_id) DO UPDATE SET
                    file_id = excluded.file_id,
                    vlm_description = excluded.vlm_description,
                    emotion_tags = COALESCE(excluded.emotion_tags, telegram_sticker_cache.emotion_tags),
                    is_monika_collection = MAX(telegram_sticker_cache.is_monika_collection, excluded.is_monika_collection),
                    seen_count = telegram_sticker_cache.seen_count + 1,
                    updated_at = excluded.updated_at
                """,
                (
                    file_unique_id,
                    file_id,
                    set_name,
                    emoji,
                    vlm_description[:300],
                    emotion_tags,
                    1 if is_monika_collection else 0,
                    now_str,
                    now_str,
                ),
            )

    async def get_or_analyze_sticker(
        self,
        *,
        file_unique_id: str,
        file_id: str,
        set_name: Optional[str] = None,
        emoji: Optional[str] = None,
        image_bytes_loader: Optional[Any] = None,
        vlm_analyzer: Any = None,
    ) -> Dict[str, Any]:
        cached = await self.lookup(file_unique_id)
        if cached is not None:
            return {**cached, "cache_hit": True}

        desc = f"Стикер {emoji or ''}".strip() or "Стикер"
        if vlm_analyzer is not None and image_bytes_loader is not None:
            try:
                raw = await image_bytes_loader()
                if raw and len(raw) <= MAX_ATTACHMENT_BYTES:
                    b64 = base64.b64encode(raw).decode("ascii")
                    if hasattr(vlm_analyzer, "analyze_image_bytes"):
                        from backend.perception.vision import extract_vision_text

                        call_kw: Dict[str, Any] = {
                            "prompt": "Коротко опиши эмоцию и сюжет стикера (1 фраза).",
                        }
                        try:
                            if "purpose" in inspect.signature(vlm_analyzer.analyze_image_bytes).parameters:
                                call_kw["purpose"] = "user_photo"
                        except Exception:
                            pass
                        vlm_res = await vlm_analyzer.analyze_image_bytes(raw, **call_kw)
                        vlm_txt = extract_vision_text(vlm_res)
                        if vlm_txt:
                            desc = vlm_txt[:240]
                    elif hasattr(vlm_analyzer, "analyze_screenshot"):
                        vlm_res = await vlm_analyzer.analyze_screenshot(image_base64=b64, reason="telegram_sticker")
                        if isinstance(vlm_res, dict) and vlm_res.get("summary"):
                            desc = str(vlm_res["summary"]).strip()[:240]
            except Exception as exc:
                logger.debug("Lazy sticker VLM failed: %s", exc)

        await self.upsert(
            file_unique_id=file_unique_id,
            file_id=file_id,
            set_name=set_name,
            emoji=emoji,
            vlm_description=desc,
            emotion_tags=emoji,
            is_monika_collection=False,
        )
        return {
            "file_unique_id": file_unique_id,
            "file_id": file_id,
            "vlm_description": desc,
            "cache_hit": False,
        }

    async def index_pack_4x4(
        self,
        stickers: List[Dict[str, Any]],
        *,
        set_name: str,
        image_bytes_fetcher: Any,
        vlm_analyzer: Any = None,
    ) -> Dict[str, int]:
        """Batch-index a sticker pack using 4x4 Pillow grids (16 stickers per VLM call)."""
        await self._ensure_init()
        if self._manager is not None and set_name:
            async with self._manager.write_transaction() as tx:
                await tx.execute(
                    "UPDATE telegram_sticker_cache SET is_monika_collection = 0 WHERE COALESCE(set_name, '') != ?",
                    (set_name,),
                )
        vlm_calls = 0
        indexed = 0
        for start in range(0, len(stickers), 16):
            chunk = stickers[start : start + 16]
            imgs: List[bytes] = []
            for st in chunk:
                try:
                    raw = await image_bytes_fetcher(st["file_id"])
                    imgs.append(raw or b"")
                except Exception:
                    imgs.append(b"")

            grid_png = build_4x4_sticker_grid([b for b in imgs if b])
            descriptions: Dict[int, str] = {}
            if grid_png and vlm_analyzer is not None:
                vlm_calls += 1
                try:
                    if hasattr(vlm_analyzer, "analyze_image_bytes"):
                        from backend.perception.vision import extract_vision_text

                        grid_kw: Dict[str, Any] = {
                            "prompt": "На сетке 4x4 пронумерованные стикеры #1..#16. Опиши каждый строкой '#N: эмоция и сюжет'.",
                        }
                        try:
                            if "purpose" in inspect.signature(vlm_analyzer.analyze_image_bytes).parameters:
                                grid_kw["purpose"] = "user_photo"
                        except Exception:
                            pass
                        raw_res = await vlm_analyzer.analyze_image_bytes(grid_png, **grid_kw)
                        raw_txt = extract_vision_text(raw_res)
                        for line in raw_txt.splitlines():
                            if line.strip().startswith("#"):
                                parts = line.strip()[1:].split(":", 1)
                                if len(parts) == 2 and parts[0].strip().isdigit():
                                    descriptions[int(parts[0].strip()) - 1] = parts[1].strip()
                except Exception as exc:
                    logger.warning("4x4 batch VLM failed: %s", exc)

            for idx, st in enumerate(chunk):
                emo = st.get("emoji") or ""
                desc = descriptions.get(idx) or f"Стикер Моники {emo}".strip()
                await self.upsert(
                    file_unique_id=st["file_unique_id"],
                    file_id=st["file_id"],
                    set_name=set_name,
                    emoji=emo,
                    vlm_description=desc,
                    emotion_tags=emo,
                    is_monika_collection=True,
                )
                indexed += 1

        return {"indexed": indexed, "vlm_calls": vlm_calls}

    async def count_pack_stickers(self, set_name: str = DEFAULT_MONIKA_STICKER_PACK) -> int:
        """Count indexed stickers belonging to a specific pack (default Monika_nya)."""
        await self._ensure_init()
        assert self._db is not None
        pack = (set_name or DEFAULT_MONIKA_STICKER_PACK).strip() or DEFAULT_MONIKA_STICKER_PACK
        cur = await self._db.execute(
            "SELECT COUNT(*) FROM telegram_sticker_cache WHERE set_name = ?",
            (pack,),
        )
        row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def pick_for_mood(
        self,
        mood: Optional[str] = None,
        *,
        allowed_pack: Optional[str] = DEFAULT_MONIKA_STICKER_PACK,
    ) -> Optional[Dict[str, Any]]:
        """
        Pick a sticker strictly from Monika's configured pack (default Monika_nya).
        Never selects foreign incoming user stickers (e.g. EdgyCatboy) for outgoing replies.
        """
        await self._ensure_init()
        assert self._db is not None
        pack = (allowed_pack or DEFAULT_MONIKA_STICKER_PACK).strip() or DEFAULT_MONIKA_STICKER_PACK
        cur = await self._db.execute(
            """
            SELECT file_id, vlm_description, emotion_tags, emoji, set_name
            FROM telegram_sticker_cache
            WHERE set_name = ?
               OR (is_monika_collection = 1 AND (set_name IS NULL OR set_name = '' OR set_name = ?))
            ORDER BY updated_at DESC
            LIMIT 60
            """,
            (pack, pack),
        )
        rows = await cur.fetchall()
        if not rows:
            return None
        last_fid = getattr(self, "_last_picked_file_id", None)
        needle = (mood or "").strip().lower()
        pool = rows
        if needle:
            tokens = list(_STICKER_MOOD_TOKENS.get(needle, (needle,)))
            if needle not in tokens:
                tokens.append(needle)
            scored: List[Tuple[int, Any]] = []
            for row in rows:
                fid, desc, tags, emo, _sn = row
                hay = f"{desc or ''} {tags or ''} {emo or ''}".lower()
                score = sum(1 for tok in tokens if tok in hay)
                if score > 0:
                    scored.append((score, row))
            if scored:
                best_score = max(s for s, _ in scored)
                pool = [r for s, r in scored if s == best_score]
        if len(pool) > 1 and last_fid:
            non_repeat = [r for r in pool if r[0] != last_fid]
            if non_repeat:
                pool = non_repeat
        picked = random.choice(pool)
        self._last_picked_file_id = picked[0]
        return {"file_id": picked[0], "description": picked[1], "set_name": picked[4]}


async def process_incoming_attachment(
    *,
    kind: str,
    raw_bytes: Optional[bytes] = None,
    text_content: Optional[str] = None,
    filename: str = "",
    source_label: str = "telegram_attachment",
    redactor: Optional[SecretRedactor] = None,
) -> Dict[str, Any]:
    """
    Process incoming Telegram attachments in RAM (<=10 MB), redacting secrets and wrapping
    external data (forward/URL/files) under Tier C prompt_fence (`tainted=True`).
    """
    sec_redactor = redactor or SecretRedactor()
    if raw_bytes is not None and len(raw_bytes) > MAX_ATTACHMENT_BYTES:
        return {"ok": False, "tainted": True, "text": "[Вложение превышает лимит 10 МБ]"}

    extracted = text_content or ""
    if kind == "document":
        if filename.lower().endswith(".pdf") and raw_bytes is not None:
            extracted = await extract_pdf_text_bounded(raw_bytes)
        elif raw_bytes is not None:
            extracted = raw_bytes[:MAX_PDF_TEXT_BYTES].decode("utf-8", "replace")

    redacted_txt, redacted_cnt = sec_redactor.redact_text(extracted)
    fenced = fence_external_data(
        redacted_txt,
        tier=TrustTier.TIER_C_UNTRUSTED,
        source=source_label or kind,
        max_chars=6000,
    )
    return {
        "ok": True,
        "tainted": True,
        "redacted_count": redacted_cnt,
        "text": fenced.text,
    }
