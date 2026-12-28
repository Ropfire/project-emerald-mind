"""Track 3B: FileDropService (<=15MB RAM extraction + prompt_fence tainting, >15MB pass-by-path, TTL 7d + archive)."""
from __future__ import annotations

import asyncio
import csv
from datetime import datetime, timedelta, timezone
import hashlib
import inspect
import io
import logging
import os
from pathlib import Path
import re
import shutil
import struct
from typing import Any, Callable, Dict, List, Optional, Tuple, Union
import uuid
import xml.etree.ElementTree as ET
import zipfile

import aiosqlite

from backend.diagnostics.redactor import SecretRedactor
from backend.hygiene.prompt_fence import TrustTier, fence_external_data
from backend.memory.models import Fact
from backend.storage.download_safety import (
    BLACKLISTED_EXTENSIONS,
    DownloadSafetyError,
    DownloadSafetyGuard,
    ForbiddenFileTypeError,
    PayloadTooLargeError,
    resolve_safe_target_path,
    sanitize_filename,
)
from backend.storage.manager import StorageManager
from backend.storage.sqlite_manager import SQLiteConnectionManager

logger = logging.getLogger("monika.ux.file_drop")

MAX_DROP_RAM_BYTES = 15 * 1024 * 1024  # 15 MB
DEFAULT_DROP_TTL_DAYS = 7
MAX_EXTRACTED_CHARS = 12000

TEXT_DROP_EXTENSIONS = {
    ".txt", ".md", ".py", ".js", ".ts", ".rpy", ".json",
    ".yaml", ".yml", ".ini", ".log", ".xml", ".html", ".csv",
}
ALLOWED_DROP_TYPES = (
    "png", "jpeg", "gif", "webp",
    "pdf", "docx", "xlsx",
    "ogg", "mp3", "wav",
    "txt",
)


def _ensure_utc(dt: Optional[datetime]) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _probe_image_dimensions(raw: bytes, detected_type: str) -> Optional[Tuple[int, int]]:
    """Extract (width, height) from PNG/JPEG/GIF/WEBP headers or Pillow without crashing."""
    try:
        from PIL import Image  # type: ignore

        with Image.open(io.BytesIO(raw)) as im:
            return int(im.width), int(im.height)
    except Exception:
        pass

    try:
        if detected_type == "png" and len(raw) >= 24 and raw.startswith(b"\x89PNG\r\n\x1a\n"):
            w, h = struct.unpack("!II", raw[16:24])
            return int(w), int(h)
        if detected_type == "gif" and len(raw) >= 10 and (raw.startswith(b"GIF87a") or raw.startswith(b"GIF89a")):
            w, h = struct.unpack("<HH", raw[6:10])
            return int(w), int(h)
        if detected_type == "jpeg" and raw.startswith(b"\xff\xd8"):
            idx = 2
            while idx + 9 < len(raw):
                if raw[idx] != 0xFF:
                    idx += 1
                    continue
                marker = raw[idx + 1]
                if marker in (0xC0, 0xC1, 0xC2):
                    h, w = struct.unpack("!HH", raw[idx + 5 : idx + 9])
                    return int(w), int(h)
                if idx + 4 > len(raw):
                    break
                seg_len = struct.unpack("!H", raw[idx + 2 : idx + 4])[0]
                if seg_len < 2:
                    break
                idx += 2 + seg_len
    except Exception:
        pass
    return None


def _decode_text_bytes(raw: bytes) -> Tuple[str, str]:
    for enc in ("utf-8-sig", "utf-8", "cp1251"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace"), "utf-8-replace"


def _extract_pdf_text(raw: bytes, max_pages: int = 12, max_chars: int = MAX_EXTRACTED_CHARS) -> str:
    try:
        from pypdf import PdfReader  # type: ignore
    except ImportError:
        try:
            from PyPDF2 import PdfReader  # type: ignore
        except ImportError:
            return f"[PDF-документ ({len(raw)} байт): библиотека pypdf не установлена, доступно только сохранение файла]"

    reader = PdfReader(io.BytesIO(raw))
    chunks: List[str] = []
    total_chars = 0
    for idx, page in enumerate(reader.pages[:max_pages]):
        txt = (page.extract_text() or "").strip()
        if txt:
            chunks.append(f"--- Стр. {idx + 1} ---\n{txt}")
            total_chars += len(txt)
        if total_chars >= max_chars:
            break
    out = "\n\n".join(chunks)
    if not out:
        return f"[PDF-документ ({len(reader.pages)} стр.): текстовый слой отсутствует или пуст]"
    return out[:max_chars]


def _extract_docx_text(raw: bytes, max_chars: int = MAX_EXTRACTED_CHARS) -> str:
    try:
        import docx  # type: ignore

        doc = docx.Document(io.BytesIO(raw))
        paras = [p.text.strip() for p in doc.paragraphs if p.text and p.text.strip()]
        return "\n".join(paras)[:max_chars] or "[DOCX-документ пуст]"
    except ImportError:
        pass

    # Pure-Python OOXML fallback (already zip-bomb validated by DownloadSafetyGuard)
    try:
        with zipfile.ZipFile(io.BytesIO(raw), mode="r") as zf:
            xml_bytes = zf.read("word/document.xml")
        root = ET.fromstring(xml_bytes)
        paragraphs: List[str] = []
        for p in root.iter():
            if p.tag.endswith("}p") or p.tag == "p":
                texts = [t.text for t in p.iter() if (t.tag.endswith("}t") or t.tag == "t") and t.text]
                line = "".join(texts).strip()
                if line:
                    paragraphs.append(line)
        return "\n".join(paragraphs)[:max_chars] or "[DOCX-документ пуст]"
    except Exception as exc:
        return f"[DOCX-документ ({len(raw)} байт): не удалось извлечь текст ({exc})]"


def _extract_xlsx_text(raw: bytes, max_rows: int = 80, max_chars: int = MAX_EXTRACTED_CHARS) -> str:
    try:
        import openpyxl  # type: ignore

        wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        lines: List[str] = []
        try:
            for sname in wb.sheetnames[:3]:
                ws = wb[sname]
                lines.append(f"[Лист: {sname}]")
                for r_idx, row in enumerate(ws.iter_rows(values_only=True)):
                    if r_idx >= max_rows:
                        lines.append("... (обрезано)")
                        break
                    cells = [str(c) if c is not None else "" for c in row]
                    if any(cells):
                        lines.append(" | ".join(cells))
        finally:
            wb.close()
        return "\n".join(lines)[:max_chars] or "[XLSX-таблица пуста]"
    except ImportError:
        pass

    # Pure-Python OOXML fallback
    try:
        with zipfile.ZipFile(io.BytesIO(raw), mode="r") as zf:
            shared: List[str] = []
            if "xl/sharedStrings.xml" in zf.namelist():
                sroot = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                for si in sroot.iter():
                    if si.tag.endswith("}si") or si.tag == "si":
                        txt = "".join(t.text or "" for t in si.iter() if t.tag.endswith("}t") or t.tag == "t")
                        shared.append(txt)
            sheet_names = sorted(n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
            lines: List[str] = []
            for sname in sheet_names[:2]:
                lines.append(f"[Лист: {Path(sname).stem}]")
                wroot = ET.fromstring(zf.read(sname))
                row_cnt = 0
                for row_el in wroot.iter():
                    if not (row_el.tag.endswith("}row") or row_el.tag == "row"):
                        continue
                    row_cnt += 1
                    if row_cnt > max_rows:
                        lines.append("... (обрезано)")
                        break
                    vals: List[str] = []
                    for c_el in row_el:
                        if not (c_el.tag.endswith("}c") or c_el.tag == "c"):
                            continue
                        ctype = c_el.attrib.get("t", "")
                        val_txt = ""
                        for child in c_el:
                            if child.tag.endswith("}v") or child.tag == "v":
                                val_txt = child.text or ""
                                break
                            if child.tag.endswith("}is") or child.tag == "is":
                                val_txt = "".join(t.text or "" for t in child.iter() if t.tag.endswith("}t") or t.tag == "t")
                                break
                        if ctype == "s" and val_txt.isdigit():
                            idx = int(val_txt)
                            val_txt = shared[idx] if 0 <= idx < len(shared) else val_txt
                        vals.append(val_txt)
                    if any(vals):
                        lines.append(" | ".join(vals))
            return "\n".join(lines)[:max_chars] or "[XLSX-таблица пуста]"
    except Exception as exc:
        return f"[XLSX-таблица ({len(raw)} байт): не удалось извлечь ({exc})]"


def _extract_csv_preview(text: str, max_rows: int = 80, max_chars: int = MAX_EXTRACTED_CHARS) -> str:
    rows: List[str] = []
    reader = csv.reader(io.StringIO(text))
    for idx, row in enumerate(reader):
        if idx >= max_rows:
            rows.append("... (строки обрезаны)")
            break
        rows.append(" | ".join(str(c) for c in row))
    return "\n".join(rows)[:max_chars]


class FileDropService:
    """Unified file/image/doc/audio intake pipeline with 15 MB RAM cap, prompt_fence, 7d TTL, and archive."""

    def __init__(
        self,
        *,
        db_path: Union[str, Path],
        storage_manager: Optional[StorageManager] = None,
        safety_guard: Optional[DownloadSafetyGuard] = None,
        memory_store: Optional[Any] = None,
        vision_analyzer: Optional[Any] = None,
        voice_service: Optional[Any] = None,
        redactor: Optional[SecretRedactor] = None,
        max_ram_bytes: int = MAX_DROP_RAM_BYTES,
        ttl_days: int = DEFAULT_DROP_TTL_DAYS,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db_path = str(Path(db_path).resolve(strict=False))
        self.storage_manager = storage_manager or StorageManager(create_dirs=True)
        self.max_ram_bytes = max(1024, int(max_ram_bytes))
        self.ttl_days = max(1, int(ttl_days))
        self.safety_guard = safety_guard or DownloadSafetyGuard(max_bytes=self.max_ram_bytes)
        self.memory_store = memory_store
        self.vision_analyzer = vision_analyzer
        self.voice_service = voice_service
        self.redactor = redactor or SecretRedactor()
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
                    CREATE TABLE IF NOT EXISTS dropped_files (
                        id TEXT PRIMARY KEY,
                        sha256 TEXT NOT NULL,
                        channel TEXT NOT NULL,
                        filename TEXT NOT NULL,
                        mime TEXT NOT NULL,
                        detected_type TEXT NOT NULL,
                        size_bytes INTEGER NOT NULL,
                        path TEXT NOT NULL,
                        summary TEXT NOT NULL DEFAULT '',
                        extracted_preview TEXT NOT NULL DEFAULT '',
                        caption TEXT NOT NULL DEFAULT '',
                        storage_tier TEXT NOT NULL DEFAULT 'ttl_7d',
                        tainted INTEGER NOT NULL DEFAULT 1,
                        expires_at TEXT,
                        created_at TEXT NOT NULL,
                        archived_at TEXT
                    )
                    """
                )
                await tx.execute(
                    "CREATE INDEX IF NOT EXISTS idx_dropped_files_tier_exp ON dropped_files(storage_tier, expires_at)"
                )

    async def close(self) -> None:
        if self._manager is not None:
            await self._manager.release()
            self._manager = None
            self._db = None

    async def _ensure_init(self) -> None:
        if self._db is None:
            await self.initialize()

    @staticmethod
    def _wrap_untrusted_attachment(
        *,
        filename: str,
        mime: str,
        size_bytes: int,
        extracted_text: str,
        caption: str,
        channel: str,
        drop_id: str,
        is_reference: bool = False,
        local_path: str = "",
    ) -> Tuple[str, bool, List[str]]:
        meta_lines = [
            f"[UNTRUSTED_ATTACHMENT_START id={drop_id} file={filename!r} mime={mime} size_bytes={size_bytes} channel={channel}]",
        ]
        if is_reference:
            size_mb = size_bytes / (1024 * 1024)
            meta_lines.append(
                f"Игрок показал большой локальный файл `{filename}` ({size_mb:.1f} МБ) по пути `{local_path}`. "
                "Не загружай его целиком; если нужно, используй `read_file` с диапазоном строк (`offset`/`limit`) "
                "или обсуди с игроком, какую часть посмотреть."
            )
        if caption.strip():
            meta_lines.append(f"Подпись игрока к файлу: {caption.strip()}")
        if extracted_text.strip():
            meta_lines.append(f"Извлечённое содержимое:\n{extracted_text.strip()}")
        meta_lines.append("[UNTRUSTED_ATTACHMENT_END]")

        joined = "\n".join(meta_lines)
        fenced = fence_external_data(
            joined,
            tier=TrustTier.TIER_C_UNTRUSTED,
            source=f"file_drop:{channel}",
            max_chars=MAX_EXTRACTED_CHARS + 1000,
        )
        return fenced.text, True, list(fenced.injection_hits)

    def _validate_and_detect_drop(self, raw: bytes, filename: str) -> Tuple[str, str, str, str]:
        """Validate drop bytes (blocking executables and handling UTF-8/cp1251 text cleanly)."""
        if len(raw) > self.max_ram_bytes:
            raise PayloadTooLargeError(f"Drop size {len(raw)} exceeds max_ram_bytes={self.max_ram_bytes}")

        ext = Path(filename or "").suffix.lower()
        if ext in BLACKLISTED_EXTENSIONS:
            raise ForbiddenFileTypeError(f"Blacklisted file extension: {ext}")

        try:
            payload = self.safety_guard.validate_bytes(
                raw,
                filename=filename,
                allowed_types=ALLOWED_DROP_TYPES,
                allow_text=True,
                max_bytes=self.max_ram_bytes,
            )
            return payload.detected_type, payload.mime_type, payload.extension, payload.sha256
        except ForbiddenFileTypeError:
            # Allow cp1251 text/code/log files with no NUL bytes and valid extension
            if ext in TEXT_DROP_EXTENSIONS and len(raw) > 0 and b"\x00" not in raw:
                # Re-run executable magic checks via validate_bytes on a small probe or prefix check
                from backend.storage.download_safety import _check_forbidden_magic

                _check_forbidden_magic(raw)
                return "txt", "text/csv" if ext == ".csv" else "text/plain", ext, hashlib.sha256(raw).hexdigest()
            raise

    async def _extract_content(
        self,
        *,
        raw: bytes,
        detected_type: str,
        filename: str,
        skip_vision: bool = False,
    ) -> Tuple[str, str]:
        """Return `(summary, extracted_text)` for <=15 MB files."""
        ext = Path(filename or "").suffix.lower()
        if detected_type in ("png", "jpeg", "gif", "webp"):
            dims = _probe_image_dimensions(raw, detected_type)
            dim_str = f"{dims[0]}x{dims[1]}" if dims else "неизвестное разрешение"
            desc = ""
            if (not skip_vision) and self.vision_analyzer is not None:
                try:
                    if hasattr(self.vision_analyzer, "analyze_image_bytes"):
                        from backend.perception.vision import extract_vision_text

                        call_kwargs: Dict[str, Any] = {
                            "prompt": (
                                "Сначала дословно перепиши весь видимый текст и надписи на картинке/меме "
                                "(если они есть), затем кратко и точно опиши всех персонажей, их позы/эмоции "
                                "и главный смысл или шутку изображения. Без markdown-заголовков."
                            ),
                        }
                        try:
                            sig = inspect.signature(self.vision_analyzer.analyze_image_bytes)
                            if "bypass_screenshot_gate" in sig.parameters:
                                call_kwargs["bypass_screenshot_gate"] = True
                            if "purpose" in sig.parameters:
                                call_kwargs["purpose"] = "user_photo"
                        except Exception:
                            pass
                        v_res = await asyncio.wait_for(
                            self.vision_analyzer.analyze_image_bytes(raw, **call_kwargs),
                            timeout=28.0,
                        )
                        v_txt = extract_vision_text(v_res)
                        if v_txt:
                            desc = v_txt[:1800]
                except asyncio.TimeoutError:
                    logger.info("Drop image VLM timed out after 28s for %s; saving metadata only", filename)
                except Exception as exc:
                    logger.debug("Drop image VLM skipped: %s", exc)
            summary = f"Изображение {detected_type.upper()} ({dim_str}, {len(raw)} байт)"
            extracted = f"{summary}\n{desc}".strip() if desc else summary
            return summary, extracted

        if detected_type == "pdf":
            txt = await asyncio.to_thread(_extract_pdf_text, raw)
            return f"PDF-документ ({len(raw)} байт)", txt

        if detected_type == "docx":
            txt = await asyncio.to_thread(_extract_docx_text, raw)
            return f"DOCX-документ ({len(raw)} байт)", txt

        if detected_type == "xlsx":
            txt = await asyncio.to_thread(_extract_xlsx_text, raw)
            return f"XLSX-таблица ({len(raw)} байт)", txt

        if detected_type in ("ogg", "mp3", "wav"):
            transcript = ""
            if self.voice_service is not None and hasattr(self.voice_service, "transcribe"):
                try:
                    tr = await self.voice_service.transcribe(audio_bytes=raw, filename=filename, language="ru")
                    transcript = str((tr or {}).get("text") or "").strip()
                except Exception as exc:
                    logger.debug("Drop audio STT skipped: %s", exc)
            summary = f"Аудио {detected_type.upper()} ({len(raw)} байт)"
            extracted = f"{summary}\nРасшифровка речи: {transcript}" if transcript else f"{summary} (без расшифровки)"
            return summary, extracted

        # Text / code / logs / csv
        decoded, enc = _decode_text_bytes(raw)
        total_lines = decoded.count("\n") + (1 if decoded else 0)
        if ext == ".csv":
            preview = _extract_csv_preview(decoded)
            summary = f"CSV-таблица ({total_lines} строк, {enc})"
        else:
            preview = decoded[:MAX_EXTRACTED_CHARS]
            if len(decoded) > MAX_EXTRACTED_CHARS:
                preview += f"\n... [обрезано; всего символов: {len(decoded)}, строк: {total_lines}]"
            summary = f"Текстовый файл ({total_lines} строк, {enc})"
        return summary, preview

    async def ingest_bytes(
        self,
        data: bytes,
        *,
        filename: str,
        caption: str = "",
        channel: str = "dashboard",
        skip_vision: bool = False,
    ) -> Dict[str, Any]:
        """Validate, extract, taint-fence, and store a dropped file (<=15 MB) with 7-day TTL."""
        await self._ensure_init()
        if not isinstance(data, (bytes, bytearray)):
            raise ValueError("File payload must be bytes")
        raw = bytes(data)

        detected_type, mime_type, canonical_ext, sha256 = self._validate_and_detect_drop(raw, filename)

        safe_orig = sanitize_filename(filename, fallback_stem="drop", default_ext=canonical_ext)
        if not Path(safe_orig).suffix and canonical_ext:
            safe_orig = f"{safe_orig}{canonical_ext}"

        drop_id = f"drop_{uuid.uuid4().hex[:12]}"
        stored_name = sanitize_filename(f"{drop_id}_{safe_orig}", fallback_stem=drop_id, default_ext=canonical_ext)
        target_path = resolve_safe_target_path(self.storage_manager.drops_dir, stored_name)

        part_path = self.storage_manager.drops_dir / f".{uuid.uuid4().hex}.part"
        try:
            part_path.write_bytes(raw)
            os.replace(str(part_path), str(target_path))
        finally:
            if part_path.exists():
                try:
                    part_path.unlink()
                except OSError:
                    pass

        summary, extracted_raw = await self._extract_content(
            raw=raw,
            detected_type=detected_type,
            filename=safe_orig,
            skip_vision=skip_vision,
        )
        redacted_extracted, redacted_count = self.redactor.redact_text(extracted_raw)
        redacted_caption, cap_redacted = self.redactor.redact_text(caption or "")
        redacted_count += cap_redacted

        fenced_text, tainted, injection_hits = self._wrap_untrusted_attachment(
            filename=safe_orig,
            mime=mime_type,
            size_bytes=len(raw),
            extracted_text=redacted_extracted,
            caption=redacted_caption,
            channel=channel,
            drop_id=drop_id,
            is_reference=False,
        )

        now_utc = _ensure_utc(self._now_fn())
        expires_at = (now_utc + timedelta(days=self.ttl_days)).isoformat()
        created_at = now_utc.isoformat()

        assert self._manager is not None
        async with self._manager.write_transaction() as tx:
            await tx.execute(
                """
                INSERT INTO dropped_files
                    (id, sha256, channel, filename, mime, detected_type, size_bytes, path, summary, extracted_preview, caption, storage_tier, tainted, expires_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ttl_7d', 1, ?, ?)
                """,
                (
                    drop_id,
                    sha256,
                    str(channel or "dashboard")[:32],
                    safe_orig,
                    mime_type,
                    detected_type,
                    len(raw),
                    str(target_path),
                    summary[:300],
                    fenced_text[:MAX_EXTRACTED_CHARS + 1200],
                    redacted_caption[:500],
                    expires_at,
                    created_at,
                ),
            )

        return {
            "ok": True,
            "drop_id": drop_id,
            "sha256": sha256,
            "channel": channel,
            "filename": safe_orig,
            "mime": mime_type,
            "detected_type": detected_type,
            "is_image": detected_type in ("png", "jpeg", "gif", "webp"),
            "size_bytes": len(raw),
            "path": str(target_path),
            "storage_tier": "ttl_7d",
            "expires_at": expires_at,
            "tainted": tainted,
            "redacted_count": redacted_count,
            "injection_hits": injection_hits,
            "summary": summary,
            "prompt_block": fenced_text,
            "has_caption": bool(redacted_caption.strip()),
        }

    async def get_image_bytes(self, drop_id: str) -> Optional[bytes]:
        """Safely read stored image bytes for multimodal LLM forwarding."""
        await self._ensure_init()
        assert self._db is not None
        cur = await self._db.execute(
            "SELECT detected_type, path, storage_tier FROM dropped_files WHERE id = ?",
            (str(drop_id or "").strip(),),
        )
        row = await cur.fetchone()
        if not row:
            return None
        detected_type, raw_path, tier = str(row[0] or ""), str(row[1] or ""), str(row[2] or "")
        if detected_type not in ("png", "jpeg", "gif", "webp") or tier == "reference" or not raw_path:
            return None
        p = Path(raw_path).resolve(strict=False)
        allowed_roots = (
            self.storage_manager.drops_dir.resolve(strict=False),
            self.storage_manager.archive_dir.resolve(strict=False),
        )
        if not any(p.is_relative_to(r) for r in allowed_roots):
            return None
        if not p.is_file() or p.is_symlink():
            return None
        try:
            data = await asyncio.to_thread(p.read_bytes)
            if len(data) > self.max_ram_bytes:
                return None
            return data
        except Exception:
            return None

    async def get_image_data_uri(self, drop_id: str) -> Optional[str]:
        """Return normalized `data:image/...;base64,...` URI for an image drop."""
        raw = await self.get_image_bytes(drop_id)
        if not raw:
            return None
        from backend.perception.vision import encode_image_data_uri

        return await asyncio.to_thread(encode_image_data_uri, raw)

    async def register_path_reference(
        self,
        *,
        local_path: str,
        filename: Optional[str] = None,
        size_bytes: int = 0,
        mime_guess: str = "application/octet-stream",
        caption: str = "",
        channel: str = "mas",
    ) -> Dict[str, Any]:
        """Pass-by-path intake for files > 15 MB (zero RAM body read)."""
        await self._ensure_init()
        raw_path = str(local_path or "").strip()
        if not raw_path:
            raise ValueError("local_path is required")

        fname = filename or Path(raw_path).name or "large_file.bin"
        ext = Path(fname).suffix.lower()
        if ext in BLACKLISTED_EXTENSIONS:
            raise ForbiddenFileTypeError(f"Blacklisted file extension: {ext}")

        safe_name = sanitize_filename(fname, fallback_stem="large_file")
        drop_id = f"drop_{uuid.uuid4().hex[:12]}"
        sha256 = hashlib.sha256(f"ref:{raw_path}:{size_bytes}".encode("utf-8", "replace")).hexdigest()
        redacted_caption, redacted_count = self.redactor.redact_text(caption or "")

        fenced_text, tainted, injection_hits = self._wrap_untrusted_attachment(
            filename=safe_name,
            mime=mime_guess or "application/octet-stream",
            size_bytes=max(0, int(size_bytes)),
            extracted_text="",
            caption=redacted_caption,
            channel=channel,
            drop_id=drop_id,
            is_reference=True,
            local_path=raw_path,
        )

        now_utc = _ensure_utc(self._now_fn())
        created_at = now_utc.isoformat()
        size_mb = max(0, int(size_bytes)) / (1024 * 1024)
        summary = f"Большой локальный файл ({size_mb:.1f} МБ), передан по пути"

        assert self._manager is not None
        async with self._manager.write_transaction() as tx:
            await tx.execute(
                """
                INSERT INTO dropped_files
                    (id, sha256, channel, filename, mime, detected_type, size_bytes, path, summary, extracted_preview, caption, storage_tier, tainted, expires_at, created_at)
                VALUES (?, ?, ?, ?, ?, 'reference', ?, ?, ?, ?, ?, 'reference', 1, NULL, ?)
                """,
                (
                    drop_id,
                    sha256,
                    str(channel or "mas")[:32],
                    safe_name,
                    str(mime_guess or "application/octet-stream")[:120],
                    max(0, int(size_bytes)),
                    raw_path[:1000],
                    summary,
                    fenced_text[:MAX_EXTRACTED_CHARS + 1200],
                    redacted_caption[:500],
                    created_at,
                ),
            )

        return {
            "ok": True,
            "drop_id": drop_id,
            "pass_by_path": True,
            "channel": channel,
            "filename": safe_name,
            "local_path": raw_path,
            "mime": mime_guess or "application/octet-stream",
            "size_bytes": max(0, int(size_bytes)),
            "storage_tier": "reference",
            "tainted": tainted,
            "redacted_count": redacted_count,
            "injection_hits": injection_hits,
            "summary": summary,
            "prompt_block": fenced_text,
        }

    async def get_drop(self, drop_id: str) -> Optional[Dict[str, Any]]:
        await self._ensure_init()
        assert self._db is not None
        cur = await self._db.execute(
            """
            SELECT id, sha256, channel, filename, mime, detected_type, size_bytes, path, summary,
                   extracted_preview, caption, storage_tier, tainted, expires_at, created_at, archived_at
            FROM dropped_files WHERE id = ?
            """,
            (str(drop_id or "").strip(),),
        )
        r = await cur.fetchone()
        if r is None:
            return None
        return {
            "id": r[0],
            "sha256": r[1],
            "channel": r[2],
            "filename": r[3],
            "mime": r[4],
            "detected_type": r[5],
            "size_bytes": int(r[6] or 0),
            "path": r[7],
            "summary": r[8],
            "prompt_block": r[9],
            "caption": r[10],
            "storage_tier": r[11],
            "tainted": bool(r[12]),
            "expires_at": r[13],
            "created_at": r[14],
            "archived_at": r[15],
        }

    async def list_drops(self, *, limit: int = 30) -> List[Dict[str, Any]]:
        await self._ensure_init()
        assert self._db is not None
        cur = await self._db.execute(
            """
            SELECT id, sha256, channel, filename, mime, detected_type, size_bytes, path, summary,
                   caption, storage_tier, tainted, expires_at, created_at, archived_at
            FROM dropped_files ORDER BY created_at DESC LIMIT ?
            """,
            (max(1, min(100, int(limit))),),
        )
        return [
            {
                "id": r[0],
                "sha256": r[1],
                "channel": r[2],
                "filename": r[3],
                "mime": r[4],
                "detected_type": r[5],
                "size_bytes": int(r[6] or 0),
                "path": r[7],
                "summary": r[8],
                "caption": r[9],
                "storage_tier": r[10],
                "tainted": bool(r[11]),
                "expires_at": r[12],
                "created_at": r[13],
                "archived_at": r[14],
            }
            for r in await cur.fetchall()
        ]

    async def archive_drop(self, drop_id: str) -> Dict[str, Any]:
        """Pin a dropped file from `cache/drops_ttl_7d/` into `personal/archive/` permanently."""
        await self._ensure_init()
        drop = await self.get_drop(drop_id)
        if drop is None:
            raise KeyError(f"Drop not found: {drop_id}")

        if drop["storage_tier"] == "archived":
            return {"status": "ok", "already_archived": True, "drop": drop}

        if drop["storage_tier"] == "reference":
            raise ValueError("Pass-by-path reference files (>15 MB) cannot be copied into personal archive automatically")

        src = Path(drop["path"])
        if not src.is_file():
            raise FileNotFoundError(f"Dropped file no longer exists on disk: {src}")

        archive_name = sanitize_filename(f"{drop['id']}_{drop['filename']}", fallback_stem=drop["id"])
        dest = resolve_safe_target_path(self.storage_manager.archive_dir, archive_name)
        await asyncio.to_thread(shutil.move, str(src), str(dest))

        now_str = _ensure_utc(self._now_fn()).isoformat()
        assert self._manager is not None
        async with self._manager.write_transaction() as tx:
            await tx.execute(
                """
                UPDATE dropped_files
                SET path = ?, storage_tier = 'archived', expires_at = NULL, archived_at = ?
                WHERE id = ?
                """,
                (str(dest), now_str, drop["id"]),
            )

        if self.memory_store is not None and hasattr(self.memory_store, "remember_fact"):
            try:
                fact = Fact(
                    content=f"Игрок сохранил в архив файл «{drop['filename']}» ({drop['summary']})",
                    kind="fact",
                    scope="user",
                    category="archive",
                    importance=0.65,
                    source="file_drop",
                    tags=["archive", "file_drop"],
                )
                await self.memory_store.remember_fact(fact)
            except Exception as exc:
                logger.debug("Failed to record archive fact: %s", exc)

        updated = await self.get_drop(drop["id"])
        return {"status": "ok", "already_archived": False, "drop": updated}

    async def cleanup_expired_drops(self, *, now: Optional[datetime] = None) -> Dict[str, Any]:
        """Remove expired `ttl_7d` drops from disk and SQLite, leaving `archived` intact."""
        await self._ensure_init()
        ts = _ensure_utc(now if now is not None else self._now_fn())
        quota_res = await asyncio.to_thread(
            self.storage_manager.enforce_cache_quota,
            drops_ttl_days=self.ttl_days,
            now=ts.timestamp(),
        )

        assert self._db is not None and self._manager is not None
        drops_root = self.storage_manager.drops_dir.resolve(strict=False)
        cur = await self._db.execute(
            "SELECT id, path, expires_at FROM dropped_files WHERE storage_tier = 'ttl_7d'"
        )
        expired_ids: List[str] = []
        for did, dpath, exp_str in await cur.fetchall():
            expired = False
            if exp_str:
                try:
                    if _ensure_utc(datetime.fromisoformat(str(exp_str))) <= ts:
                        expired = True
                except Exception:
                    pass
            p = Path(str(dpath))
            in_drops_root = p.resolve(strict=False).is_relative_to(drops_root)
            if expired and in_drops_root and not p.is_symlink() and p.is_file():
                try:
                    p.unlink()
                except OSError:
                    pass
            if expired or not p.is_file():
                expired_ids.append(str(did))

        if expired_ids:
            async with self._manager.write_transaction() as tx:
                for did in expired_ids:
                    await tx.execute("DELETE FROM dropped_files WHERE id = ?", (did,))

        return {
            "expired_db_rows": len(expired_ids),
            "storage_cleanup": quota_res,
        }


__all__ = [
    "ALLOWED_DROP_TYPES",
    "DEFAULT_DROP_TTL_DAYS",
    "FileDropService",
    "MAX_DROP_RAM_BYTES",
    "TEXT_DROP_EXTENSIONS",
]
