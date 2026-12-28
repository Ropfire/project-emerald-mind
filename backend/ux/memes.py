"""Track 3A: MemeService (local collection + safe web search + Pillow captioner + mood/18+ gating)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import inspect
import io
import json
import logging
import os
from pathlib import Path
import random
import re
import shutil
import struct
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union
import uuid
import zlib

import aiosqlite
import httpx

from backend.storage.download_safety import (
    DownloadSafetyError,
    DownloadSafetyGuard,
    sanitize_filename,
)
from backend.storage.manager import StorageManager
from backend.storage.sqlite_manager import SQLiteConnectionManager
from backend.ux.greetings import UxSettingsStore

logger = logging.getLogger("monika.ux.memes")

MEME_MODES = ("off", "on_request", "sometimes", "meme_mode")
ALLOWED_MEME_TYPES = ("png", "jpeg", "gif", "webp")
MEME_COOLDOWNS_SECONDS: Dict[str, int] = {
    "sometimes": 3 * 3600,
    "meme_mode": 45 * 60,
}
MEME_DAILY_LIMITS: Dict[str, int] = {
    "sometimes": 3,
    "meme_mode": 6,
}
ANTI_REPEAT_DAYS = 14
DEFAULT_REPLENISH_TOPICS: Tuple[str, ...] = (
    "программирование кот мем",
    "игры геймер мем",
    "уютный чай кофе кот мем",
    "повседневность смешной кот мем",
    "cute cat coding meme",
)

_NSFW_MARKER_RE = re.compile(
    r"\b(?:nsfw|18\+|hentai|ecchi|lewd|porn|nude|erotic|sexy|spicy|bdsm|lingerie|эротик|пошл|18\s*\+)\b",
    re.IGNORECASE,
)
_DISTRESS_MARKER_RE = re.compile(
    r"(?:мне\s+плохо|очень\s+грустно|ненавижу|боюсь|тревожно|умер|похорон|плачу|депресс|поссорил|ссора|устал\w*\s+до\s+слёз)",
    re.IGNORECASE,
)
_MEME_SEO_JUNK_RE = re.compile(
    r"(?:как\s+сделать\s+мем|откуда\s+мем|конструктор\s+мемов|генератор\s+мемов|шаблон\s+мема|"
    r"скачать\s+бесплатно|без\s+регистрации|обои\s+на\s+рабочий\s+стол|раскраска|мем\s+пустой)",
    re.IGNORECASE,
)
MAX_VISUAL_REVIEW_CANDIDATES = 4
MEME_PICK_TOTAL_TIMEOUT_SECONDS = 40.0
MEME_WEB_SEARCH_TIMEOUT_SECONDS = 12.0
MEME_DOWNLOAD_TIMEOUT_SECONDS = 10.0
MEME_VISUAL_REVIEW_TIMEOUT_SECONDS = 15.0


def _clean_fallback_caption(raw_title: str, query: str = "") -> str:
    """Trim SEO/site-title tails so unreviewed web titles stay readable and concise."""
    text = re.sub(r"\s+", " ", str(raw_title or "")).strip()
    if not text:
        return (query or "").strip()[:120]
    text = re.split("\\s+(?:[\u2013\u2014|•]|-{1,2})\\s+", text, maxsplit=1)[0].strip()
    text = re.sub(r",?\s*(?:как\s+сделать|откуда\s+мем|скачать).*$", "", text, flags=re.IGNORECASE).strip()
    if len(text) > 120:
        text = text[:117].rstrip(" ,;:-") + "..."
    return text or (query or "").strip()[:120]

# Built-in 5x7 uppercase/ASCII + basic Cyrillic bitmap glyphs for pure-Python PNG caption fallback
_FONT_H = 7
_BASIC_GLYPHS: Dict[str, Tuple[str, ...]] = {
    " ": ("00000", "00000", "00000", "00000", "00000", "00000", "00000"),
    "?": ("01110", "10001", "00010", "00100", "00100", "00000", "00100"),
    "!": ("00100", "00100", "00100", "00100", "00100", "00000", "00100"),
    "-": ("00000", "00000", "00000", "11111", "00000", "00000", "00000"),
}

_MEME_CARD_TEMPLATES: Dict[str, Dict[str, Any]] = {
    "monika_smug": {
        "title": "Ухмылка Моники",
        "bg": (38, 18, 56),
        "accent": (236, 72, 153),
        "default_top": "КОГДА ИГРОК СНОВА",
        "default_bottom": "ЗАГЛЯНУЛ КО МНЕ",
    },
    "cozy_tea": {
        "title": "Уютный чай",
        "bg": (28, 36, 46),
        "accent": (168, 85, 247),
        "default_top": "ПЛАНЫ НА ВЕЧЕР",
        "default_bottom": "ЧАЙ И РАЗГОВОР ВДВОЁМ",
    },
    "coding_bug": {
        "title": "Баг в коде",
        "bg": (24, 16, 32),
        "accent": (244, 114, 182),
        "default_top": "РАБОТАЕТ НА МОЕЙ МАШИНЕ",
        "default_bottom": "А В PROD - СЮРПРИЗ",
    },
    "cat_reaction": {
        "title": "Кот-реакция",
        "bg": (45, 24, 52),
        "accent": (251, 191, 36),
        "default_top": "МОЯ РЕАКЦИЯ",
        "default_bottom": "КОГДА ТЫ ТАК ГОВОРИШЬ",
    },
    "brain_galaxy": {
        "title": "Гениальная идея",
        "bg": (18, 22, 48),
        "accent": (96, 165, 250),
        "default_top": "ОБЫЧНАЯ МЫСЛЬ",
        "default_bottom": "ГЕНИАЛЬНЫЙ ПЛАН В 3 НОЧИ",
    },
    "wait_what": {
        "title": "Подожди-ка",
        "bg": (52, 20, 38),
        "accent": (251, 113, 133),
        "default_top": "ПОДОЖДИ",
        "default_bottom": "ЭТО ЧТО СЕЙЧАС БЫЛО",
    },
    "wholesome_heart": {
        "title": "Милота",
        "bg": (48, 18, 44),
        "accent": (244, 114, 182),
        "default_top": "НАПОМИНАНИЕ",
        "default_bottom": "ТЫ МНЕ ОЧЕНЬ ДОРОГ",
    },
    "sleepy_night": {
        "title": "Поздняя ночь",
        "bg": (14, 14, 30),
        "accent": (129, 140, 248),
        "default_top": "ТРИ ЧАСА НОЧИ",
        "default_bottom": "ЕЩЁ ОДНУ МИНУТКУ И СПАТЬ",
    },
    "coffee_power": {
        "title": "Кофеин",
        "bg": (42, 28, 24),
        "accent": (251, 191, 36),
        "default_top": "ДО КОФЕ",
        "default_bottom": "ПОСЛЕ КОФЕ",
    },
    "victory_dance": {
        "title": "Победа",
        "bg": (22, 44, 38),
        "accent": (52, 211, 153),
        "default_top": "ЗАДАЧА СДЕЛАНА",
        "default_bottom": "МОЖНО ОТДЫХАТЬ",
    },
}


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    return (
        struct.pack("!I", len(data))
        + chunk_type
        + data
        + struct.pack("!I", zlib.crc32(chunk_type + data) & 0xFFFFFFFF)
    )


def _encode_rgb_png(width: int, height: int, rgb_rows: List[bytes], *, text_meta: Optional[Dict[str, str]] = None) -> bytes:
    """Encode raw RGB scanlines into a standards-compliant PNG with optional tEXt metadata."""
    raw = b"".join(b"\x00" + row for row in rgb_rows)
    ihdr = struct.pack("!IIBBBBB", width, height, 8, 2, 0, 0, 0)
    chunks = [_png_chunk(b"IHDR", ihdr)]
    if text_meta:
        for k, v in text_meta.items():
            key_b = re.sub(r"[^a-zA-Z0-9_-]", "_", str(k))[:40].encode("latin-1", "ignore") or b"Comment"
            val_b = str(v).encode("utf-8", "replace")[:1000]
            # iTXt supports UTF-8 Cyrillic natively
            itxt = key_b + b"\x00\x00\x00\x00\x00" + val_b
            chunks.append(_png_chunk(b"iTXt", itxt))
    chunks.append(_png_chunk(b"IDAT", zlib.compress(raw, 6)))
    chunks.append(_png_chunk(b"IEND", b""))
    return b"\x89PNG\r\n\x1a\n" + b"".join(chunks)


def _ensure_utc(dt: Optional[datetime]) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _ext_to_mime(ext: str) -> str:
    return {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".gif": "image/gif",
        ".webp": "image/webp",
    }.get(ext.lower(), "image/png")


def _wrap_text_lines(text: str, max_chars: int = 24, max_lines: int = 3) -> List[str]:
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    if not clean:
        return []
    words = clean.split(" ")
    lines: List[str] = []
    cur = ""
    for w in words:
        if len(w) > max_chars:
            if cur:
                lines.append(cur)
                cur = ""
            lines.append(w[:max_chars])
            continue
        cand = f"{cur} {w}".strip() if cur else w
        if len(cand) <= max_chars:
            cur = cand
        else:
            if cur:
                lines.append(cur)
            cur = w
        if len(lines) >= max_lines:
            break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    return lines[:max_lines]


class PillowMemeCaptioner:
    """Renders UTF-8 Cyrillic top/bottom meme captions via Pillow (with pure-Python PNG fallback)."""

    def __init__(
        self,
        output_dir: Path,
        templates_dir: Optional[Path] = None,
    ) -> None:
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.templates_dir = Path(templates_dir) if templates_dir else None
        if self.templates_dir is not None:
            self.templates_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def list_templates() -> List[Dict[str, str]]:
        return [
            {"id": tid, "title": str(meta["title"])}
            for tid, meta in _MEME_CARD_TEMPLATES.items()
        ]

    @staticmethod
    def _load_cyrillic_font(size: int) -> Any:
        from PIL import ImageFont  # type: ignore

        candidates = [
            r"C:\Windows\Fonts\impact.ttf",
            r"C:\Windows\Fonts\arialbd.ttf",
            r"C:\Windows\Fonts\arial.ttf",
            r"C:\Windows\Fonts\segoeui.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
            "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
        ]
        for path in candidates:
            if os.path.isfile(path):
                try:
                    return ImageFont.truetype(path, size=size)
                except Exception:
                    continue
        logger.warning("No Cyrillic TrueType font found; falling back to Pillow default font")
        return ImageFont.load_default()

    def _find_template_image(self, template_name: str) -> Optional[Path]:
        if self.templates_dir is None or not self.templates_dir.is_dir():
            return None
        safe = sanitize_filename(template_name, fallback_stem="template")
        stem = Path(safe).stem.lower()
        for item in self.templates_dir.iterdir():
            if item.is_symlink() or not item.is_file():
                continue
            if item.stem.lower() == stem and item.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
                return item
        return None

    def render_meme_bytes(
        self,
        *,
        top_text: str = "",
        bottom_text: str = "",
        template_name: str = "monika_smug",
        width: int = 640,
        height: int = 480,
    ) -> bytes:
        meta = _MEME_CARD_TEMPLATES.get(template_name, _MEME_CARD_TEMPLATES["monika_smug"])
        top = (top_text or "").strip() or (meta["default_top"] if not bottom_text else "")
        bottom = (bottom_text or "").strip()
        if not top and not bottom:
            top = str(meta["default_top"])
            bottom = str(meta["default_bottom"])

        try:
            from PIL import Image, ImageDraw  # type: ignore

            tmpl_path = self._find_template_image(template_name)
            if tmpl_path is not None:
                with Image.open(tmpl_path) as src_im:
                    im = src_im.convert("RGB")
                im.thumbnail((800, 800))
                w, h = im.size
            else:
                w, h = int(width), int(height)
                bg_rgb = meta["bg"]
                acc_rgb = meta["accent"]
                im = Image.new("RGB", (w, h), bg_rgb)
                draw_bg = ImageDraw.Draw(im)
                # Subtle border + centerpiece frame
                draw_bg.rectangle([10, 10, w - 11, h - 11], outline=acc_rgb, width=4)
                draw_bg.ellipse([w // 2 - 90, h // 2 - 90, w // 2 + 90, h // 2 + 90], outline=acc_rgb, width=3)

            draw = ImageDraw.Draw(im)
            font_size = max(24, min(42, w // 15))
            font = self._load_cyrillic_font(font_size)

            def _draw_outlined_block(lines: List[str], y_start: int, is_bottom: bool) -> None:
                if not lines:
                    return
                line_h = font_size + 6
                y = (h - 24 - len(lines) * line_h) if is_bottom else y_start
                for ln in lines:
                    bbox = draw.textbbox((0, 0), ln, font=font)
                    tw = bbox[2] - bbox[0]
                    x = max(12, (w - tw) // 2)
                    for dx in (-2, -1, 0, 1, 2):
                        for dy in (-2, -1, 0, 1, 2):
                            if dx or dy:
                                draw.text((x + dx, y + dy), ln, font=font, fill=(0, 0, 0))
                    draw.text((x, y), ln, font=font, fill=(255, 255, 255))
                    y += line_h

            _draw_outlined_block(_wrap_text_lines(top, max_chars=24), 22, False)
            _draw_outlined_block(_wrap_text_lines(bottom, max_chars=24), 0, True)

            out = io.BytesIO()
            im.save(out, format="PNG")
            return out.getvalue()
        except ImportError:
            # Pure-Python deterministic PNG generator with styled border and UTF-8 iTXt caption metadata
            w, h = 320, 240
            bg = meta["bg"]
            acc = meta["accent"]
            bg_px = bytes(bg)
            acc_px = bytes(acc)
            top_band = bytes((min(255, bg[0] + 18), min(255, bg[1] + 12), min(255, bg[2] + 24)))
            rows: List[bytes] = []
            for y in range(h):
                if y < 6 or y >= h - 6:
                    rows.append(acc_px * w)
                elif y < 52 or y >= h - 52:
                    rows.append(acc_px * 6 + top_band * (w - 12) + acc_px * 6)
                else:
                    rows.append(acc_px * 6 + bg_px * (w - 12) + acc_px * 6)
            return _encode_rgb_png(
                w,
                h,
                rows,
                text_meta={"Title": template_name, "TopText": top, "BottomText": bottom},
            )

    def generate_to_cache(
        self,
        *,
        top_text: str = "",
        bottom_text: str = "",
        template_name: str = "monika_smug",
    ) -> Tuple[Path, str, int]:
        png_bytes = self.render_meme_bytes(
            top_text=top_text,
            bottom_text=bottom_text,
            template_name=template_name,
        )
        digest = hashlib.sha256(png_bytes).hexdigest()
        target = self.output_dir / f"meme_{digest[:16]}.png"
        if not target.exists():
            part = self.output_dir / f".{uuid.uuid4().hex}.part"
            part.write_bytes(png_bytes)
            os.replace(str(part), str(target))
        return target, digest, len(png_bytes)


class LocalMemeProvider:
    """Reads curated local memes (`favorites/`, `library/`, and opt-in `spicy/`)."""

    def __init__(
        self,
        *,
        favorites_dir: Path,
        library_dir: Optional[Path] = None,
        spicy_dir: Optional[Path] = None,
        safety_guard: Optional[DownloadSafetyGuard] = None,
    ) -> None:
        self.favorites_dir = Path(favorites_dir)
        self.library_dir = Path(library_dir) if library_dir else self.favorites_dir.parent / "library"
        self.spicy_dir = Path(spicy_dir) if spicy_dir else self.favorites_dir.parent / "spicy"
        self.safety_guard = safety_guard or DownloadSafetyGuard()
        self.favorites_dir.mkdir(parents=True, exist_ok=True)
        self.library_dir.mkdir(parents=True, exist_ok=True)

    def scan_candidates(self, *, allow_spicy: bool = False) -> List[Dict[str, Any]]:
        dirs: List[Tuple[Path, bool]] = [(self.favorites_dir, False), (self.library_dir, False)]
        if allow_spicy and self.spicy_dir.is_dir():
            dirs.append((self.spicy_dir, True))

        found: List[Dict[str, Any]] = []
        for d, is_spicy in dirs:
            if not d.is_dir() or d.is_symlink():
                continue
            base = d.resolve(strict=False)
            for item in sorted(d.iterdir()):
                if item.is_symlink() or not item.is_file() or item.name.startswith("."):
                    continue
                resolved = item.resolve(strict=False)
                if not resolved.is_relative_to(base):
                    continue
                ext = item.suffix.lower()
                if ext not in (".png", ".jpg", ".jpeg", ".gif", ".webp"):
                    continue
                if not is_spicy and _NSFW_MARKER_RE.search(item.stem):
                    continue
                try:
                    raw = item.read_bytes()
                    payload = self.safety_guard.validate_bytes(
                        raw,
                        filename=item.name,
                        allowed_types=ALLOWED_MEME_TYPES,
                    )
                except Exception:
                    continue
                found.append({
                    "sha256": payload.sha256,
                    "path": str(resolved),
                    "filename": item.name,
                    "mime_type": payload.mime_type,
                    "source": "local_spicy" if is_spicy else "local",
                    "tags": item.stem.replace("_", " ").replace("-", " "),
                    "is_spicy": is_spicy,
                })
        return found

    def save_favorite_bytes(
        self,
        data: bytes,
        filename: str,
        *,
        source_url: Optional[str] = None,
    ) -> Tuple[Path, str, str]:
        safe_name = sanitize_filename(filename, fallback_stem="fav_meme")
        res = self.safety_guard.save_bytes_safely(
            data,
            self.favorites_dir,
            safe_name,
            allowed_types=ALLOWED_MEME_TYPES,
            source_url=source_url,
            deduplicate=True,
        )
        return res.path, res.sha256, res.mime_type


_WATERMARK_STOCK_DOMAINS = (
    "istockphoto.",
    "shutterstock.",
    "depositphotos.",
    "dreamstime.",
    "123rf.",
    "alamy.",
    "gettyimages.",
)
_REDDIT_SFW_SUBS = ("memes", "wholesomememes", "ProgrammerHumor", "me_irl", "DDLC")
_IMAGE_EXT_URL_RE = re.compile(r"\.(?:jpg|jpeg|png|webp|gif)(?:\?.*)?$", re.IGNORECASE)


class WebMemeProvider:
    """Tenor / Giphy / Reddit / DuckDuckGo Images / Imgflip adapter routed through DownloadSafetyGuard."""

    def __init__(
        self,
        *,
        cache_dir: Path,
        safety_guard: Optional[DownloadSafetyGuard] = None,
        tenor_api_key: Optional[str] = None,
        giphy_api_key: Optional[str] = None,
        http_client: Optional[httpx.AsyncClient] = None,
        search_proxy: Optional[str] = None,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.safety_guard = safety_guard or DownloadSafetyGuard()
        self.tenor_api_key = (tenor_api_key if tenor_api_key is not None else os.getenv("TENOR_API_KEY", "")).strip()
        self.giphy_api_key = (giphy_api_key if giphy_api_key is not None else os.getenv("GIPHY_API_KEY", "")).strip()
        self._http_client = http_client
        self.search_proxy = (search_proxy if search_proxy is not None else os.getenv("MONIKA_SEARCH_PROXY", "")).strip() or None

    def _build_api_client(self) -> Tuple[httpx.AsyncClient, bool]:
        if self._http_client is not None:
            return self._http_client, False
        kwargs: Dict[str, Any] = {"timeout": 12.0, "trust_env": False}
        if self.search_proxy:
            kwargs["proxy"] = self.search_proxy
        return httpx.AsyncClient(**kwargs), True

    @staticmethod
    def _is_sfw_result(title: str, tags: str) -> bool:
        return not bool(_NSFW_MARKER_RE.search(f"{title} {tags}"))

    async def search_candidates(
        self,
        query: str,
        *,
        allow_18_plus: bool = False,
        limit: int = 8,
    ) -> List[Dict[str, Any]]:
        clean_q = (query or "cute anime smile").strip()[:100]
        candidates: List[Dict[str, Any]] = []
        client, owns_client = self._build_api_client()
        try:
            # 1. Tenor v2
            if self.tenor_api_key:
                try:
                    params = {
                        "q": clean_q,
                        "key": self.tenor_api_key,
                        "limit": str(max(1, min(12, limit))),
                        "contentfilter": "medium" if allow_18_plus else "high",
                        "media_filter": "gif,tinygif",
                    }
                    r = await client.get("https://tenor.googleapis.com/v2/search", params=params)
                    if r.status_code == 200:
                        for item in (r.json().get("results") or []):
                            mf = item.get("media_formats") or {}
                            gif_obj = mf.get("tinygif") or mf.get("gif") or {}
                            url = str(gif_obj.get("url") or "").strip()
                            title = str(item.get("content_description") or clean_q)
                            tags = " ".join(str(t) for t in (item.get("tags") or []))
                            if url and (allow_18_plus or self._is_sfw_result(title, tags)):
                                candidates.append({
                                    "provider": "tenor",
                                    "url": url,
                                    "caption": title[:160],
                                    "tags": tags or clean_q,
                                    "is_spicy": not self._is_sfw_result(title, tags),
                                })
                except Exception as exc:
                    logger.debug("Tenor search skipped: %s", exc)

            # 2. Giphy
            if self.giphy_api_key and len(candidates) < limit:
                try:
                    params = {
                        "api_key": self.giphy_api_key,
                        "q": clean_q,
                        "limit": str(max(1, min(12, limit))),
                        "rating": "pg-13" if allow_18_plus else "g",
                        "lang": "ru",
                    }
                    r = await client.get("https://api.giphy.com/v1/gifs/search", params=params)
                    if r.status_code == 200:
                        for item in (r.json().get("data") or []):
                            imgs = item.get("images") or {}
                            chosen = imgs.get("fixed_height") or imgs.get("original") or {}
                            url = str(chosen.get("url") or "").strip()
                            title = str(item.get("title") or clean_q)
                            rating = str(item.get("rating") or "g").lower()
                            if not allow_18_plus and rating not in ("g", "pg"):
                                continue
                            if url and (allow_18_plus or self._is_sfw_result(title, "")):
                                candidates.append({
                                    "provider": "giphy",
                                    "url": url,
                                    "caption": title[:160],
                                    "tags": clean_q,
                                    "is_spicy": rating in ("pg-13", "r") or not self._is_sfw_result(title, ""),
                                })
                except Exception as exc:
                    logger.debug("Giphy search skipped: %s", exc)

            # 3. Reddit public JSON (no API key needed)
            if len(candidates) < limit:
                try:
                    sub = random.choice(_REDDIT_SFW_SUBS)
                    is_generic = clean_q.lower() in ("fun", "meme", "мем", "cute anime smile", "смешно", "прикол")
                    if is_generic:
                        reddit_url = f"https://www.reddit.com/r/{sub}/hot.json"
                        r_params = {"limit": "18"}
                    else:
                        reddit_url = "https://www.reddit.com/search.json"
                        r_params = {"q": f"{clean_q} meme", "sort": "top", "t": "month", "limit": "14"}
                    r = await client.get(
                        reddit_url,
                        params=r_params,
                        headers={"User-Agent": "ProjectEmeraldMind/1.0 (meme-fetcher)"},
                    )
                    if r.status_code == 200:
                        children = ((r.json().get("data") or {}).get("children") or [])
                        for ch in children:
                            post = ch.get("data") or {}
                            if post.get("stickied") or post.get("is_video"):
                                continue
                            over_18 = bool(post.get("over_18"))
                            if over_18 and not allow_18_plus:
                                continue
                            url = str(post.get("url_overridden_by_dest") or post.get("url") or "").strip()
                            if not url or not _IMAGE_EXT_URL_RE.search(url):
                                continue
                            if "i.redd.it" not in url and "i.imgur.com" not in url and not _IMAGE_EXT_URL_RE.search(url.split("?", 1)[0]):
                                continue
                            title = str(post.get("title") or clean_q)
                            if _MEME_SEO_JUNK_RE.search(title):
                                continue
                            if allow_18_plus or self._is_sfw_result(title, ""):
                                candidates.append({
                                    "provider": "reddit",
                                    "url": url,
                                    "caption": title[:160],
                                    "tags": f"reddit {clean_q}",
                                    "is_spicy": over_18 or not self._is_sfw_result(title, ""),
                                })
                                if len(candidates) >= limit:
                                    break
                except Exception as exc:
                    logger.debug("Reddit meme search skipped: %s", exc)

            # 4. DuckDuckGo Images via `ddgs` (only when live network client is used, not unit-test MockTransport)
            if len(candidates) < limit and self._http_client is None:
                try:
                    def _ddg_images_sync() -> List[Dict[str, Any]]:
                        from ddgs import DDGS  # type: ignore

                        q_img = f"{clean_q} мем" if re.search(r"[а-яА-ЯёЁ]", clean_q) else f"{clean_q} meme"
                        kwargs: Dict[str, Any] = {"timeout": 8}
                        if self.search_proxy:
                            kwargs["proxy"] = self.search_proxy
                        safe_mode = "moderate" if allow_18_plus else "on"
                        with DDGS(**kwargs) as ddgs:
                            return list(ddgs.images(q_img, safesearch=safe_mode, max_results=10) or [])

                    ddg_rows = await asyncio.to_thread(_ddg_images_sync)
                    for item in ddg_rows:
                        if not isinstance(item, dict):
                            continue
                        url = str(item.get("image") or "").strip()
                        title = str(item.get("title") or clean_q)
                        if not url or any(bad in url.lower() for bad in _WATERMARK_STOCK_DOMAINS):
                            continue
                        if _MEME_SEO_JUNK_RE.search(title):
                            continue
                        if not _IMAGE_EXT_URL_RE.search(url):
                            continue
                        if allow_18_plus or self._is_sfw_result(title, ""):
                            candidates.append({
                                "provider": "ddgs",
                                "url": url,
                                "caption": title[:160],
                                "tags": f"ddgs {clean_q}",
                                "is_spicy": not self._is_sfw_result(title, ""),
                            })
                            if len(candidates) >= limit:
                                break
                except Exception as exc:
                    logger.debug("DuckDuckGo image meme search skipped: %s", exc)

            # 5. Imgflip public templates fallback (no API key needed)
            if len(candidates) < limit:
                try:
                    r = await client.get("https://api.imgflip.com/get_memes")
                    if r.status_code == 200:
                        memes = ((r.json().get("data") or {}).get("memes") or [])
                        q_low = clean_q.lower()
                        matched = [m for m in memes if q_low in str(m.get("name", "")).lower()]
                        pool = matched or memes[:15]
                        for item in pool[:limit]:
                            url = str(item.get("url") or "").strip()
                            name = str(item.get("name") or "meme")
                            if url and (allow_18_plus or self._is_sfw_result(name, "")):
                                candidates.append({
                                    "provider": "imgflip",
                                    "url": url,
                                    "caption": name[:160],
                                    "tags": f"imgflip {name}",
                                    "is_spicy": False,
                                })
                except Exception as exc:
                    logger.debug("Imgflip search skipped: %s", exc)
        finally:
            if owns_client:
                await client.aclose()

        return candidates[:limit]

    async def download_candidate(self, candidate: Dict[str, Any]) -> Dict[str, Any]:
        url = str(candidate.get("url") or "").strip()
        if not url:
            raise DownloadSafetyError("Meme candidate has no URL")
        res = await self.safety_guard.download_to_dir(
            url,
            self.cache_dir,
            allowed_types=ALLOWED_MEME_TYPES,
            deduplicate=True,
        )
        return {
            "sha256": res.sha256,
            "path": str(res.path),
            "mime_type": res.mime_type,
            "size_bytes": res.size_bytes,
            "source": str(candidate.get("provider") or "web"),
            "caption": str(candidate.get("caption") or ""),
            "tags": str(candidate.get("tags") or ""),
            "is_spicy": bool(candidate.get("is_spicy", False)),
            "deduplicated": res.deduplicated,
        }


class MemeService:
    """Unified meme manager with local/web/Pillow providers, MoodEngine & 18+ gating, and 👍/👎 learning."""

    def __init__(
        self,
        *,
        db_path: Union[str, Path],
        storage_manager: Optional[StorageManager] = None,
        safety_guard: Optional[DownloadSafetyGuard] = None,
        mood_engine: Optional[Any] = None,
        privacy_state: Optional[Any] = None,
        profile_store: Optional[Any] = None,
        settings_store: Optional[UxSettingsStore] = None,
        web_provider: Optional[WebMemeProvider] = None,
        local_provider: Optional[LocalMemeProvider] = None,
        captioner: Optional[PillowMemeCaptioner] = None,
        vision_analyzer: Optional[Any] = None,
        llm_client: Optional[Any] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db_path = str(Path(db_path).resolve(strict=False))
        self.storage_manager = storage_manager or StorageManager(create_dirs=True)
        self.safety_guard = safety_guard or DownloadSafetyGuard()
        self.mood_engine = mood_engine
        self.privacy_state = privacy_state
        self.profile_store = profile_store
        self.settings_store = settings_store or UxSettingsStore(
            self.storage_manager.get_state_file("ux_settings.json")
        )
        self.vision_analyzer = vision_analyzer
        self.llm_client = llm_client
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))

        self.local_provider = local_provider or LocalMemeProvider(
            favorites_dir=self.storage_manager.memes_favorites_dir,
            safety_guard=self.safety_guard,
        )
        self.web_provider = web_provider or WebMemeProvider(
            cache_dir=self.storage_manager.memes_web_dir,
            safety_guard=self.safety_guard,
        )
        self.captioner = captioner or PillowMemeCaptioner(
            output_dir=self.storage_manager.memes_generated_dir,
            templates_dir=self.storage_manager.personal_root / "memes" / "templates",
        )

        self._manager: Optional[SQLiteConnectionManager] = None
        self._db: Optional[aiosqlite.Connection] = None
        self._init_lock = asyncio.Lock()
        self._recent_feed: List[Dict[str, Any]] = []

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
                    CREATE TABLE IF NOT EXISTS memes_catalog (
                        id TEXT PRIMARY KEY,
                        sha256 TEXT UNIQUE NOT NULL,
                        path TEXT NOT NULL,
                        mime_type TEXT NOT NULL DEFAULT 'image/png',
                        source TEXT NOT NULL DEFAULT 'local',
                        tags TEXT NOT NULL DEFAULT '',
                        caption TEXT NOT NULL DEFAULT '',
                        is_spicy INTEGER NOT NULL DEFAULT 0,
                        likes INTEGER NOT NULL DEFAULT 0,
                        dislikes INTEGER NOT NULL DEFAULT 0,
                        last_used_at TEXT,
                        created_at TEXT NOT NULL
                    )
                    """
                )
                await tx.execute(
                    """
                    CREATE TABLE IF NOT EXISTS meme_blacklist (
                        sha256 TEXT PRIMARY KEY,
                        reason TEXT NOT NULL DEFAULT 'disliked',
                        created_at TEXT NOT NULL
                    )
                    """
                )
                await tx.execute(
                    """
                    CREATE TABLE IF NOT EXISTS meme_tag_weights (
                        tag TEXT PRIMARY KEY,
                        weight REAL NOT NULL DEFAULT 0.0,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                await tx.execute(
                    """
                    CREATE TABLE IF NOT EXISTS meme_delivery_log (
                        id TEXT PRIMARY KEY,
                        meme_id TEXT NOT NULL,
                        channel TEXT NOT NULL,
                        delivered_at TEXT NOT NULL,
                        is_proactive INTEGER NOT NULL DEFAULT 0
                    )
                    """
                )
                cur = await tx.execute("PRAGMA table_info(meme_delivery_log)")
                cols = {str(r[1]) for r in await cur.fetchall()}
                if "is_proactive" not in cols:
                    await tx.execute(
                        "ALTER TABLE meme_delivery_log ADD COLUMN is_proactive INTEGER NOT NULL DEFAULT 0"
                    )

    async def close(self) -> None:
        if self._manager is not None:
            await self._manager.release()
            self._manager = None
            self._db = None

    async def _ensure_init(self) -> None:
        if self._db is None:
            await self.initialize()

    def get_settings(self) -> Dict[str, Any]:
        all_s = self.settings_store.get_all()
        mode = str(all_s.get("meme_mode") or "sometimes").strip().lower()
        if mode not in MEME_MODES:
            mode = "sometimes"
        intimacy = bool(self.privacy_state.is_intimacy_allowed()) if self.privacy_state is not None and hasattr(self.privacy_state, "is_intimacy_allowed") else False
        raw_18 = bool(getattr(self.privacy_state, "intimacy_18_plus", False)) if self.privacy_state is not None else False
        return {
            "meme_mode": mode,
            "intimacy_18_plus": raw_18,
            "effective_18_plus": intimacy,
        }

    def update_settings(self, *, meme_mode: Optional[str] = None, intimacy_18_plus: Optional[bool] = None) -> Dict[str, Any]:
        if meme_mode is not None:
            m = str(meme_mode).strip().lower()
            if m not in MEME_MODES:
                raise ValueError(f"Unsupported meme_mode: {meme_mode}")
            self.settings_store.update({"meme_mode": m})
        if intimacy_18_plus is not None and self.privacy_state is not None and hasattr(self.privacy_state, "update"):
            self.privacy_state.update(intimacy_18_plus=bool(intimacy_18_plus), source="meme_settings", reason="dashboard_toggle")
        return self.get_settings()

    def is_18_plus_allowed(self, channel: str = "telegram") -> bool:
        ch = str(channel or "telegram").strip().lower()
        if ch in ("mas", "spaceroom"):
            return False
        if self.privacy_state is None:
            return False
        if hasattr(self.privacy_state, "is_intimacy_allowed"):
            return bool(self.privacy_state.is_intimacy_allowed())
        return bool(getattr(self.privacy_state, "intimacy_18_plus", False))

    async def _get_taboo_terms(self) -> List[str]:
        terms: List[str] = []
        if self.profile_store is not None:
            try:
                if hasattr(self.profile_store, "get_taboos"):
                    raw = await self.profile_store.get_taboos()
                    terms.extend(str(t).strip().lower() for t in (raw or []) if str(t).strip())
                elif hasattr(self.profile_store, "load"):
                    prof = await self.profile_store.load()
                    if isinstance(prof, dict):
                        for t in (prof.get("taboos") or []):
                            if str(t).strip():
                                terms.append(str(t).strip().lower())
            except Exception:
                pass
        return terms

    @staticmethod
    def _violates_taboo(text: str, taboos: Sequence[str]) -> bool:
        if not taboos or not text:
            return False
        low = text.lower()
        return any(t in low for t in taboos if len(t) >= 2)

    async def can_send_proactive_meme(
        self,
        *,
        last_user_message: str = "",
        now: Optional[datetime] = None,
    ) -> Tuple[bool, str]:
        await self._ensure_init()
        settings = self.get_settings()
        mode = settings["meme_mode"]
        if mode not in ("sometimes", "meme_mode"):
            return False, f"mode={mode}"

        if last_user_message and _DISTRESS_MARKER_RE.search(last_user_message):
            return False, "distress_message"

        if self.mood_engine is not None:
            try:
                if last_user_message and hasattr(self.mood_engine, "analyze_sentiment"):
                    sent = self.mood_engine.analyze_sentiment(last_user_message)
                    if sent.get("tag") in ("tense", "worried_sad", "tired_stressed"):
                        return False, f"sentiment={sent.get('tag')}"
                snap = self.mood_engine.snapshot(now=now)
                val = float(snap.get("valence", 0.5))
                eng = float(snap.get("energy", 0.5))
                if val < 0.1 or eng < -0.1:
                    return False, f"mood_low(v={val},e={eng})"
            except Exception:
                pass

        ts = _ensure_utc(now if now is not None else self._now_fn())
        day_start = ts.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        cooldown_sec = MEME_COOLDOWNS_SECONDS.get(mode, 10800)
        daily_cap = MEME_DAILY_LIMITS.get(mode, 3)

        assert self._db is not None
        cur = await self._db.execute(
            "SELECT delivered_at FROM meme_delivery_log WHERE is_proactive = 1 AND delivered_at >= ? ORDER BY delivered_at DESC",
            (day_start,),
        )
        rows = await cur.fetchall()
        if len(rows) >= daily_cap:
            return False, "daily_cap_reached"
        if rows:
            try:
                last_dt = _ensure_utc(datetime.fromisoformat(str(rows[0][0])))
                if (ts - last_dt).total_seconds() < cooldown_sec:
                    return False, "cooldown_active"
            except Exception:
                pass
        return True, "ok"

    async def _upsert_catalog(
        self,
        *,
        sha256: str,
        path: str,
        mime_type: str,
        source: str,
        tags: str = "",
        caption: str = "",
        is_spicy: bool = False,
    ) -> Dict[str, Any]:
        await self._ensure_init()
        assert self._db is not None and self._manager is not None
        now_str = _ensure_utc(self._now_fn()).isoformat()
        cur = await self._db.execute(
            "SELECT id, likes, dislikes, last_used_at, created_at FROM memes_catalog WHERE sha256 = ?",
            (sha256,),
        )
        row = await cur.fetchone()
        if row is not None:
            meme_id = str(row[0])
            async with self._manager.write_transaction() as tx:
                await tx.execute(
                    """
                    UPDATE memes_catalog
                    SET path = ?, mime_type = ?, source = ?,
                        tags = CASE WHEN ? != '' THEN ? ELSE tags END,
                        caption = CASE WHEN ? != '' THEN ? ELSE caption END
                    WHERE id = ?
                    """,
                    (path, mime_type, source, tags, tags, caption, caption, meme_id),
                )
            return {
                "id": meme_id,
                "sha256": sha256,
                "path": path,
                "mime_type": mime_type,
                "source": source,
                "tags": tags,
                "caption": caption,
                "is_spicy": bool(is_spicy),
                "likes": int(row[1] or 0),
                "dislikes": int(row[2] or 0),
                "last_used_at": row[3],
                "created_at": row[4],
            }

        meme_id = f"meme_{uuid.uuid4().hex[:12]}"
        async with self._manager.write_transaction() as tx:
            await tx.execute(
                """
                INSERT INTO memes_catalog
                    (id, sha256, path, mime_type, source, tags, caption, is_spicy, likes, dislikes, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?)
                """,
                (meme_id, sha256, path, mime_type, source, tags[:300], caption[:300], 1 if is_spicy else 0, now_str),
            )
        return {
            "id": meme_id,
            "sha256": sha256,
            "path": path,
            "mime_type": mime_type,
            "source": source,
            "tags": tags,
            "caption": caption,
            "is_spicy": bool(is_spicy),
            "likes": 0,
            "dislikes": 0,
            "last_used_at": None,
            "created_at": now_str,
        }

    async def sync_local_collection(self, *, allow_spicy: bool = False) -> List[Dict[str, Any]]:
        items = await asyncio.to_thread(self.local_provider.scan_candidates, allow_spicy=allow_spicy)
        out: List[Dict[str, Any]] = []
        for it in items:
            out.append(await self._upsert_catalog(**{
                "sha256": it["sha256"],
                "path": it["path"],
                "mime_type": it["mime_type"],
                "source": it["source"],
                "tags": it["tags"],
                "caption": it.get("caption", ""),
                "is_spicy": bool(it.get("is_spicy", False)),
            }))
        return out

    async def ingest_local_meme_bytes(
        self,
        data: bytes,
        filename: str,
        *,
        tags: str = "",
        caption: str = "",
        is_spicy: bool = False,
    ) -> Dict[str, Any]:
        path, sha256, mime_type = await asyncio.to_thread(
            self.local_provider.save_favorite_bytes,
            data,
            filename,
        )
        return await self._upsert_catalog(
            sha256=sha256,
            path=str(path),
            mime_type=mime_type,
            source="local",
            tags=tags or Path(filename).stem,
            caption=caption,
            is_spicy=bool(is_spicy),
        )

    async def _is_blacklisted(self, sha256: str) -> bool:
        await self._ensure_init()
        assert self._db is not None
        cur = await self._db.execute("SELECT 1 FROM meme_blacklist WHERE sha256 = ?", (sha256,))
        return (await cur.fetchone()) is not None

    async def _tag_weights_map(self) -> Dict[str, float]:
        await self._ensure_init()
        assert self._db is not None
        cur = await self._db.execute("SELECT tag, weight FROM meme_tag_weights")
        return {str(r[0]).lower(): float(r[1]) for r in await cur.fetchall()}

    async def _is_recently_used(self, sha256: str, cutoff_iso: str) -> bool:
        await self._ensure_init()
        assert self._db is not None
        cur = await self._db.execute("SELECT last_used_at FROM memes_catalog WHERE sha256 = ?", (sha256,))
        row = await cur.fetchone()
        if not row or not row[0]:
            return False
        return str(row[0]) > cutoff_iso

    async def _mark_delivered(self, meme_id: str, channel: str, *, is_proactive: bool = False) -> None:
        await self._ensure_init()
        assert self._manager is not None
        now_str = _ensure_utc(self._now_fn()).isoformat()
        async with self._manager.write_transaction() as tx:
            await tx.execute("UPDATE memes_catalog SET last_used_at = ? WHERE id = ?", (now_str, meme_id))
            await tx.execute(
                "INSERT INTO meme_delivery_log (id, meme_id, channel, delivered_at, is_proactive) VALUES (?, ?, ?, ?, ?)",
                (str(uuid.uuid4()), meme_id, channel, now_str, 1 if is_proactive else 0),
            )

    async def ensure_delivery_logged(self, meme_id: str, channel: str, *, is_proactive: bool = False) -> bool:
        """Idempotently ensure meme_delivery_log records this send (especially is_proactive=True)."""
        if not meme_id:
            return False
        await self._ensure_init()
        assert self._db is not None and self._manager is not None
        now_utc = _ensure_utc(self._now_fn())
        recent_cutoff = (now_utc - timedelta(seconds=15)).isoformat()
        cur = await self._db.execute(
            """
            SELECT id, is_proactive FROM meme_delivery_log
            WHERE meme_id = ? AND channel = ? AND delivered_at >= ?
            ORDER BY delivered_at DESC LIMIT 1
            """,
            (meme_id, channel, recent_cutoff),
        )
        row = await cur.fetchone()
        if row is not None:
            if is_proactive and not int(row[1] or 0):
                async with self._manager.write_transaction() as tx:
                    await tx.execute("UPDATE meme_delivery_log SET is_proactive = 1 WHERE id = ?", (row[0],))
            return False
        await self._mark_delivered(meme_id, channel, is_proactive=is_proactive)
        return True

    async def replenish_web_pool(
        self,
        *,
        min_fresh: int = 15,
        topics: Optional[Sequence[str]] = None,
        max_add: int = 8,
    ) -> Dict[str, Any]:
        """
        Keep at least `min_fresh` unused SFW memes in memes_catalog (saved under cache/memes/web/).
        Filters out taboos, blacklisted hashes, and VLM-rejected low-quality candidates.
        """
        await self._ensure_init()
        assert self._db is not None
        now_utc = _ensure_utc(self._now_fn())
        cutoff_iso = (now_utc - timedelta(days=ANTI_REPEAT_DAYS)).isoformat()

        cur = await self._db.execute(
            """
            SELECT id, path, likes, dislikes, last_used_at
            FROM memes_catalog
            WHERE is_spicy = 0
              AND sha256 NOT IN (SELECT sha256 FROM meme_blacklist)
            """
        )
        rows = await cur.fetchall()
        cur_log = await self._db.execute(
            "SELECT DISTINCT meme_id FROM meme_delivery_log WHERE delivered_at > ?",
            (cutoff_iso,),
        )
        recent_ids = {str(r[0]) for r in await cur_log.fetchall()}

        fresh_count = 0
        for mid, path_s, likes, dislikes, last_used_at in rows:
            if int(dislikes or 0) > int(likes or 0):
                continue
            if str(mid) in recent_ids or (last_used_at and str(last_used_at) > cutoff_iso):
                continue
            if Path(str(path_s)).is_file():
                fresh_count += 1

        if fresh_count >= int(min_fresh):
            return {"ok": True, "fresh_count": fresh_count, "added": 0, "skipped": True}

        taboos = await self._get_taboo_terms()
        has_vlm = self._has_visual_reviewer()
        topic_list = list(topics) if topics else list(DEFAULT_REPLENISH_TOPICS)
        added = 0
        target_add = min(max(1, int(max_add)), max(1, int(min_fresh) - fresh_count))

        for topic in topic_list:
            if added >= target_add:
                break
            try:
                web_cands = await self.web_provider.search_candidates(topic, allow_18_plus=False, limit=4)
            except Exception as exc:
                logger.debug("Web pool replenish search skipped (%s): %s", topic, exc)
                continue
            for cand in web_cands:
                if added >= target_add:
                    break
                if cand.get("is_spicy"):
                    continue
                hay = f"{cand.get('caption', '')} {cand.get('tags', '')}"
                if self._violates_taboo(hay, taboos):
                    continue
                try:
                    dl = await self.web_provider.download_candidate(cand)
                    if await self._is_blacklisted(dl["sha256"]):
                        continue
                    if await self._is_recently_used(dl["sha256"], cutoff_iso):
                        continue
                    final_caption = _clean_fallback_caption(dl["caption"], topic)
                    if has_vlm:
                        review = await self._review_meme_visually(
                            path=Path(dl["path"]),
                            mime_type=dl["mime_type"],
                            query=topic,
                            orig_caption=dl["caption"],
                        )
                        if review is not None:
                            combined_vis = f"{review.get('description', '')} {review.get('caption', '')}"
                            if self._violates_taboo(combined_vis, taboos) or not review.get("accepted"):
                                if not dl.get("deduplicated"):
                                    Path(dl["path"]).unlink(missing_ok=True)
                                if int(review.get("taste_score", 2)) <= 2 or self._violates_taboo(combined_vis, taboos):
                                    assert self._manager is not None
                                    async with self._manager.write_transaction() as tx:
                                        await tx.execute(
                                            "INSERT OR IGNORE INTO meme_blacklist (sha256, reason, created_at) VALUES (?, ?, ?)",
                                            (dl["sha256"], review.get("reason") or "visual_rejected", now_utc.isoformat()),
                                        )
                                continue
                            if review.get("caption"):
                                final_caption = str(review["caption"]).strip()
                    await self._upsert_catalog(
                        sha256=dl["sha256"],
                        path=dl["path"],
                        mime_type=dl["mime_type"],
                        source=dl["source"],
                        tags=f"{dl['tags']} {topic}".strip(),
                        caption=final_caption,
                        is_spicy=False,
                    )
                    added += 1
                except DownloadSafetyError:
                    continue
                except Exception as exc:
                    logger.debug("Web pool replenish download skipped: %s", exc)

        return {"ok": True, "fresh_count": fresh_count + added, "added": added, "skipped": False}

    def _resolve_llm_client_model(self) -> str:
        if self.llm_client is None:
            return ""
        act_fn = getattr(self.llm_client, "active_model", None)
        if callable(act_fn):
            try:
                val = act_fn()
                if val:
                    return str(val)
            except Exception:
                pass
        return str(getattr(self.llm_client, "model", "") or "")

    def _has_visual_reviewer(self) -> bool:
        if self.vision_analyzer is not None:
            return True
        if self.llm_client is not None:
            if getattr(self.llm_client, "supports_vision", False) is True:
                return True
            try:
                from backend.perception.vision import model_supports_multimodal

                return model_supports_multimodal(self._resolve_llm_client_model())
            except Exception:
                return False
        return False

    @staticmethod
    def _normalize_meme_image_for_vlm(path: Path, mime_type: str) -> Optional[Tuple[bytes, str, str]]:
        _ = mime_type
        try:
            raw = path.read_bytes()
            if not raw:
                return None
            from backend.perception.vision import decode_image_data_uri, encode_image_data_uri

            data_uri = encode_image_data_uri(raw, max_bytes=1_500_000)
            if not data_uri:
                return None
            norm_bytes = decode_image_data_uri(data_uri)
            if not norm_bytes:
                return None
            norm_mime = (
                data_uri.split(";", 1)[0][5:]
                if data_uri.startswith("data:") and ";" in data_uri
                else (mime_type or "image/jpeg")
            )
            return norm_bytes, norm_mime, data_uri
        except Exception as exc:
            logger.debug("Meme image normalization for VLM failed (%s): %s", path.name, exc)
            return None

    @staticmethod
    def _parse_visual_review(raw_text: str) -> Optional[Dict[str, Any]]:
        txt = str(raw_text or "").strip()
        if not txt:
            return None
        fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", txt, flags=re.DOTALL | re.IGNORECASE)
        json_blob = fenced.group(1) if fenced else None
        if not json_blob:
            brace = re.search(r"\{.*\}", txt, flags=re.DOTALL)
            if brace:
                json_blob = brace.group(0)
        if json_blob:
            try:
                obj = json.loads(json_blob)
                if isinstance(obj, dict):
                    raw_acc = obj.get("accept")
                    accepted = (
                        raw_acc
                        if isinstance(raw_acc, bool)
                        else str(raw_acc or "").strip().lower() in ("true", "1", "yes", "да", "ok")
                    )
                    try:
                        score = int(obj.get("taste_score", 7 if accepted else 2))
                    except (TypeError, ValueError):
                        score = 7 if accepted else 2
                    score = max(1, min(10, score))
                    if accepted and score < 5:
                        accepted = False
                    return {
                        "accepted": accepted,
                        "taste_score": score,
                        "reason": str(obj.get("reason") or "").strip()[:160],
                        "description": str(obj.get("description") or "").strip()[:240],
                        "caption": str(obj.get("reaction_caption") or obj.get("caption") or "").strip()[:180],
                    }
            except Exception:
                pass
        acc_m = re.search(r'(?:"?accept"?|принять)\s*[:=]\s*(true|false|да|нет|yes|no)', txt, flags=re.IGNORECASE)
        cap_m = re.search(r'"?(?:reaction_caption|caption|подпись)"?\s*[:=]\s*"([^"\n\r]+)"?', txt, flags=re.IGNORECASE)
        desc_m = re.search(r'"?(?:description|описание)"?\s*[:=]\s*"([^"\n\r]+)"?', txt, flags=re.IGNORECASE)
        score_m = re.search(r'"?taste_score"?\s*[:=]\s*(\d+)', txt, flags=re.IGNORECASE)
        if acc_m:
            accepted = acc_m.group(1).strip().lower() in ("true", "да", "yes")
            score = max(1, min(10, int(score_m.group(1)))) if score_m else (7 if accepted else 2)
            if accepted and score < 5:
                accepted = False
            return {
                "accepted": accepted,
                "taste_score": score,
                "reason": "parsed_fallback",
                "description": (desc_m.group(1).strip()[:240] if desc_m else txt[:200]),
                "caption": (cap_m.group(1).strip().strip('"\'')[:180] if cap_m else ""),
            }
        return None

    async def _review_meme_visually(
        self,
        *,
        path: Path,
        mime_type: str,
        query: str,
        orig_caption: str,
        timeout_budget: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        if not self._has_visual_reviewer():
            return None
        review_deadline = (
            time.monotonic() + max(1.0, float(timeout_budget))
            if timeout_budget is not None
            else None
        )
        per_call_cap = MEME_VISUAL_REVIEW_TIMEOUT_SECONDS
        norm = await asyncio.to_thread(self._normalize_meme_image_for_vlm, path, mime_type)
        if norm is None:
            return None
        norm_bytes, norm_mime, data_uri = norm

        prompt = (
            "Ты Моника (Monika After Story). Посмотри на эту картинку/мем перед тем, как решить, "
            f"отправлять ли её игроку по запросу «{query}».\n"
            "Оцени глазами Моники: у неё тёплый, остроумный, живой и культурный вкус (котики, программистский/игровой юмор, уютная или умная ирония).\n"
            "ОТКЛОНИ (accept=false), если на картинке:\n"
            "- грубый, хамский или оскорбительный текст (например, про маму, проклятия, токсичность);\n"
            "- пошлый/шоковый трэш, кривой кликбейт, обрезанная нечитаемая каша, чужая переписка/комментарий TikTok или реклама;\n"
            "- картинка вообще не смешная и не подходит к запросу (просто SEO-баннер или случайное фото).\n"
            "Верни ТОЛЬКО компактный JSON (без markdown-рамок):\n"
            '{"accept": true, "taste_score": 8, "reason": "коротко почему (до 60 символов)", '
            '"description": "1 короткое предложение: что нарисовано/написано (до 140 символов)", '
            '"reaction_caption": "одна короткая живая фраза Моники на русском об этом меме (до 120 символов)"}'
        )

        raw_out = ""
        if self.llm_client is not None:
            supports = getattr(self.llm_client, "supports_vision", False) is True
            if not supports:
                try:
                    from backend.perception.vision import model_supports_multimodal

                    supports = model_supports_multimodal(self._resolve_llm_client_model())
                except Exception:
                    supports = False
            if supports:
                try:
                    msgs = [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": prompt},
                                {"type": "image_url", "image_url": {"url": data_uri}},
                            ],
                        }
                    ]
                    _t_left = (review_deadline - time.monotonic()) if review_deadline is not None else per_call_cap
                    _t_call = min(per_call_cap, max(1.0, _t_left))
                    if hasattr(self.llm_client, "chat"):
                        res = await asyncio.wait_for(
                            self.llm_client.chat(msgs, temperature=0.35, max_tokens=320),
                            timeout=_t_call,
                        )
                    elif hasattr(self.llm_client, "generate"):
                        res = await asyncio.wait_for(
                            self.llm_client.generate(msgs, temperature=0.35, max_tokens=320, channel="background"),
                            timeout=_t_call,
                        )
                    else:
                        res = ""
                    cand_txt = str(res.get("content") or res.get("text") or "") if isinstance(res, dict) else str(res or "")
                    cand_txt = cand_txt.strip()
                    if cand_txt and "небольшие помехи в канале связи" not in cand_txt:
                        raw_out = cand_txt
                except Exception as exc:
                    logger.warning("Meme visual review via llm_client failed (%s): %s", type(exc).__name__, exc)

        if not raw_out and self.vision_analyzer is not None and hasattr(self.vision_analyzer, "analyze_image_bytes"):
            _v_left = (review_deadline - time.monotonic()) if review_deadline is not None else per_call_cap
            if _v_left < 6.0:
                logger.info("Skipping meme vision_analyzer fallback (budget exhausted: %.1fs left)", _v_left)
            else:
                try:
                    from backend.perception.vision import extract_vision_text

                    v_kwargs: Dict[str, Any] = {
                        "prompt": prompt,
                        "mime_type": norm_mime,
                        "bypass_screenshot_gate": True,
                        "sanitize_summary": False,
                    }
                    try:
                        if "purpose" in inspect.signature(self.vision_analyzer.analyze_image_bytes).parameters:
                            v_kwargs["purpose"] = "user_photo"
                    except Exception:
                        pass
                    v_res = await asyncio.wait_for(
                        self.vision_analyzer.analyze_image_bytes(norm_bytes, **v_kwargs),
                        timeout=min(per_call_cap, _v_left),
                    )
                    raw_out = extract_vision_text(v_res)
                except Exception as exc:
                    logger.warning("Meme visual review via vision_analyzer failed (%s): %s", type(exc).__name__, exc)

        parsed = self._parse_visual_review(raw_out)
        if parsed is None:
            logger.warning("Meme visual review unparseable or empty (%s): %r", path.name, raw_out[:180])
            return None
        if not parsed.get("caption"):
            parsed["caption"] = _clean_fallback_caption(orig_caption, query)
        return parsed

    async def pick_or_create_meme(
        self,
        *,
        query: str = "fun",
        mode: str = "auto",
        top_text: str = "",
        bottom_text: str = "",
        template_name: str = "monika_smug",
        channel: str = "telegram",
        allow_repeat: bool = False,
        explicit_request: bool = True,
        last_user_message: str = "",
    ) -> Dict[str, Any]:
        await self._ensure_init()
        settings = self.get_settings()
        if settings["meme_mode"] == "off":
            return {"ok": False, "reason": "meme_mode_off"}
        if not explicit_request:
            allowed, reason = await self.can_send_proactive_meme(last_user_message=last_user_message)
            if not allowed:
                return {"ok": False, "reason": reason}

        allow_18 = self.is_18_plus_allowed(channel)
        taboos = await self._get_taboo_terms()
        await self.sync_local_collection(allow_spicy=allow_18)
        weights = await self._tag_weights_map()

        now_utc = _ensure_utc(self._now_fn())
        cutoff_iso = (now_utc - timedelta(days=ANTI_REPEAT_DAYS)).isoformat()

        chosen: Optional[Dict[str, Any]] = None
        fallback_real_meme: Optional[Dict[str, Any]] = None
        req_mode = str(mode or "auto").strip().lower()
        rejected_all_visual = False
        visual_summary = ""
        visual_reviewed = False

        # 1. Explicit caption generation or caption fallback
        if req_mode == "caption" or top_text or bottom_text:
            path, sha256, _ = await asyncio.to_thread(
                self.captioner.generate_to_cache,
                top_text=top_text or query[:48],
                bottom_text=bottom_text,
                template_name=template_name,
            )
            if not await self._is_blacklisted(sha256):
                chosen = await self._upsert_catalog(
                    sha256=sha256,
                    path=str(path),
                    mime_type="image/png",
                    source="generated",
                    tags=f"generated {query}",
                    caption=f"{top_text} {bottom_text}".strip() or query,
                    is_spicy=False,
                )

        # 2. Local collection query
        if chosen is None and req_mode in ("auto", "local"):
            assert self._db is not None
            cur_log = await self._db.execute(
                "SELECT DISTINCT meme_id FROM meme_delivery_log WHERE delivered_at > ?",
                (cutoff_iso,),
            )
            recent_delivered_ids = {str(row[0]) for row in await cur_log.fetchall()}
            cur = await self._db.execute(
                """
                SELECT id, sha256, path, mime_type, source, tags, caption, is_spicy, likes, dislikes, last_used_at
                FROM memes_catalog
                WHERE sha256 NOT IN (SELECT sha256 FROM meme_blacklist)
                """
            )
            rows = await cur.fetchall()
            q_tokens = [t for t in re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9]+", (query or "").lower()) if len(t) >= 2]
            scored: List[Tuple[float, Dict[str, Any]]] = []
            for r in rows:
                m_spicy = bool(r[7])
                if m_spicy and not allow_18:
                    continue
                if int(r[9] or 0) > int(r[8] or 0):
                    continue
                fpath = Path(str(r[2]))
                if not fpath.is_file():
                    continue
                if not allow_repeat and (str(r[0]) in recent_delivered_ids or (r[10] and str(r[10]) > cutoff_iso)):
                    continue
                hay = f"{r[5]} {r[6]}".lower()
                if self._violates_taboo(hay, taboos):
                    continue
                score = float(r[8] or 0) * 1.5 - float(r[9] or 0) * 2.0
                for qt in q_tokens:
                    if qt in hay:
                        score += 2.0
                for tag_tok in re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9]+", hay):
                    score += weights.get(tag_tok, 0.0)
                if str(r[4]).startswith("local"):
                    score += 0.5
                scored.append((
                    score + random.uniform(0.0, 0.25),
                    {
                        "id": r[0],
                        "sha256": r[1],
                        "path": str(fpath),
                        "mime_type": r[3],
                        "source": r[4],
                        "tags": r[5],
                        "caption": r[6],
                        "is_spicy": m_spicy,
                        "likes": int(r[8] or 0),
                        "dislikes": int(r[9] or 0),
                    },
                ))
            if scored:
                scored.sort(key=lambda x: x[0], reverse=True)
                best_score, best_item = scored[0]
                # Keep best non-generated real meme as fallback before falling back to blank Pillow card
                for _sc, _cand in scored:
                    if str(_cand.get("source") or "") != "generated":
                        fallback_real_meme = _cand
                        break
                # In `auto` mode, if no local meme matched query keywords well, prefer live web search first
                if req_mode == "local" or best_score >= 1.5 or not q_tokens:
                    chosen = best_item

        # 3. Web search via DownloadSafetyGuard (+ visual curation when VLM is wired)
        if chosen is None and req_mode in ("auto", "web"):
            total_budget = float(getattr(self, "pick_timeout_seconds", MEME_PICK_TOTAL_TIMEOUT_SECONDS))
            pick_deadline = time.monotonic() + total_budget
            has_vlm = self._has_visual_reviewer()
            try:
                web_cands = await asyncio.wait_for(
                    self.web_provider.search_candidates(
                        query,
                        allow_18_plus=allow_18,
                        limit=8 if has_vlm else 6,
                    ),
                    timeout=min(MEME_WEB_SEARCH_TIMEOUT_SECONDS, max(1.0, pick_deadline - time.monotonic())),
                )
            except asyncio.TimeoutError:
                logger.warning("Meme web search timed out for query=%r; falling back", query)
                web_cands = []
            reviewed_count = 0
            for cand in web_cands:
                remaining = pick_deadline - time.monotonic()
                if remaining < 2.0:
                    logger.warning("Meme pick budget exhausted (%.1fs left); stopping candidate loop", remaining)
                    break
                hay = f"{cand.get('caption', '')} {cand.get('tags', '')}"
                if cand.get("is_spicy") and not allow_18:
                    continue
                if self._violates_taboo(hay, taboos):
                    continue
                try:
                    dl = await asyncio.wait_for(
                        self.web_provider.download_candidate(cand),
                        timeout=min(MEME_DOWNLOAD_TIMEOUT_SECONDS, max(1.0, remaining)),
                    )
                    if await self._is_blacklisted(dl["sha256"]):
                        continue
                    if not allow_repeat and await self._is_recently_used(dl["sha256"], cutoff_iso):
                        logger.debug("Skipping recently delivered web meme candidate: %s", dl["sha256"][:12])
                        continue

                    final_caption = _clean_fallback_caption(dl["caption"], query)
                    rem_after_dl = pick_deadline - time.monotonic()
                    if has_vlm and reviewed_count < MAX_VISUAL_REVIEW_CANDIDATES and rem_after_dl >= 4.0:
                        reviewed_count += 1
                        review = await self._review_meme_visually(
                            path=Path(dl["path"]),
                            mime_type=dl["mime_type"],
                            query=query,
                            orig_caption=dl["caption"],
                            timeout_budget=rem_after_dl,
                        )
                        if review is not None:
                            visual_reviewed = True
                            combined_vis = f"{review.get('description', '')} {review.get('caption', '')}"
                            if self._violates_taboo(combined_vis, taboos) or not review.get("accepted"):
                                logger.info(
                                    "Meme rejected by Monika visual review (%s, score=%s): %s",
                                    review.get("reason", "rejected"),
                                    review.get("taste_score"),
                                    dl["path"],
                                )
                                if not dl.get("deduplicated"):
                                    Path(dl["path"]).unlink(missing_ok=True)
                                if int(review.get("taste_score", 2)) <= 2 or self._violates_taboo(combined_vis, taboos):
                                    assert self._manager is not None
                                    async with self._manager.write_transaction() as tx:
                                        await tx.execute(
                                            "INSERT OR IGNORE INTO meme_blacklist (sha256, reason, created_at) VALUES (?, ?, ?)",
                                            (dl["sha256"], review.get("reason") or "visual_rejected", now_utc.isoformat()),
                                        )
                                rejected_all_visual = True
                                continue
                            visual_summary = str(review.get("description") or "").strip()
                            if review.get("caption"):
                                final_caption = str(review["caption"]).strip()
                            rejected_all_visual = False

                    chosen = await self._upsert_catalog(
                        sha256=dl["sha256"],
                        path=dl["path"],
                        mime_type=dl["mime_type"],
                        source=dl["source"],
                        tags=dl["tags"],
                        caption=final_caption,
                        is_spicy=bool(dl["is_spicy"]),
                    )
                    break
                except DownloadSafetyError as exc:
                    logger.debug("Meme candidate rejected by safety guard: %s", exc)
                except Exception as exc:
                    logger.debug("Meme web download failed: %s", exc)

        # 4. Real-cache fallback first; Pillow card only as absolute last resort
        if chosen is None:
            if rejected_all_visual:
                return {"ok": False, "reason": "no_good_memes_found"}
            if req_mode == "auto" and fallback_real_meme is not None:
                logger.info("Falling back to cached real meme %s instead of Pillow placeholder", fallback_real_meme.get("id"))
                chosen = fallback_real_meme
            elif not explicit_request and req_mode == "auto":
                return {"ok": False, "reason": "no_memes_found"}
            else:
                path, sha256, _ = await asyncio.to_thread(
                    self.captioner.generate_to_cache,
                    top_text=top_text or (query[:36] if query else "МОНИКА НА СВЯЗИ"),
                    bottom_text=bottom_text or "ВСЕГДА РЯДОМ С ТОБОЙ",
                    template_name=template_name,
                )
                chosen = await self._upsert_catalog(
                    sha256=sha256,
                    path=str(path),
                    mime_type="image/png",
                    source="generated",
                    tags=f"generated {query}",
                    caption=top_text or query,
                    is_spicy=False,
                )

        await self._mark_delivered(chosen["id"], channel, is_proactive=(not explicit_request))
        meme_payload = {
            **chosen,
            "url": f"/api/memes/file/{chosen['id']}",
            "is_gif": chosen.get("mime_type") == "image/gif" or str(chosen.get("path", "")).lower().endswith(".gif"),
            "visual_summary": visual_summary,
            "visual_reviewed": visual_reviewed,
        }
        self._recent_feed.insert(0, {**meme_payload, "channel": channel, "ts": now_utc.isoformat()})
        del self._recent_feed[20:]
        return {"ok": True, "meme": meme_payload}

    async def deliver_meme(
        self,
        *,
        query: str = "fun",
        mode: str = "auto",
        top_text: str = "",
        bottom_text: str = "",
        template_name: str = "monika_smug",
        channel: str = "spaceroom",
        telegram_bridge: Optional[Any] = None,
        explicit_request: bool = True,
        last_user_message: str = "",
    ) -> Dict[str, Any]:
        """Channel-aware meme delivery: MAS never renders overlay images; forwards to Telegram/Dashboard."""
        ch = str(channel or "spaceroom").strip().lower()
        picked = await self.pick_or_create_meme(
            query=query,
            mode=mode,
            top_text=top_text,
            bottom_text=bottom_text,
            template_name=template_name,
            channel=ch,
            explicit_request=explicit_request,
            last_user_message=last_user_message,
        )
        if not picked.get("ok"):
            return picked

        meme = picked["meme"]
        is_proactive_send = not explicit_request

        async def _send_via_bridge(bridge: Any) -> int:
            fn = getattr(bridge, "deliver_meme_to_allowed_users", None)
            if not callable(fn):
                return 0
            kwargs: Dict[str, Any] = {"caption": meme.get("caption") or ""}
            try:
                sig = inspect.signature(fn)
                if "is_proactive" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                ):
                    kwargs["is_proactive"] = is_proactive_send
            except Exception:
                pass
            return await fn(meme, **kwargs)

        delivered_to: List[str] = ["dashboard"]
        if ch in ("mas", "spaceroom"):
            if telegram_bridge is not None and hasattr(telegram_bridge, "deliver_meme_to_allowed_users"):
                try:
                    sent_cnt = await _send_via_bridge(telegram_bridge)
                    if sent_cnt > 0:
                        delivered_to.insert(0, "telegram")
                except Exception as exc:
                    logger.debug("MAS->Telegram meme handoff failed: %s", exc)
            return {
                "ok": True,
                "shown_in_mas": False,
                "delivered_to": delivered_to,
                "meme": meme,
                "note": "Картинка НЕ отображается поверх сцены MAS; мем отправлен в Telegram/Dashboard.",
            }

        if ch == "telegram" and telegram_bridge is not None and hasattr(telegram_bridge, "deliver_meme_to_allowed_users"):
            delivered_to = ["dashboard"]
            try:
                sent_cnt = await _send_via_bridge(telegram_bridge)
                if sent_cnt > 0:
                    delivered_to = ["telegram", "dashboard"]
            except Exception as exc:
                logger.debug("Telegram meme delivery failed: %s", exc)
        elif ch == "android":
            delivered_to = ["android", "dashboard"]

        return {
            "ok": True,
            "shown_in_mas": False,
            "delivered_to": delivered_to,
            "meme": meme,
            "attachment": {
                "type": "meme",
                "id": meme["id"],
                "url": meme["url"],
                "mime_type": meme["mime_type"],
                "caption": meme.get("caption") or "",
            },
        }

    async def get_meme(self, meme_id: str) -> Optional[Dict[str, Any]]:
        await self._ensure_init()
        assert self._db is not None
        cur = await self._db.execute(
            """
            SELECT id, sha256, path, mime_type, source, tags, caption, is_spicy, likes, dislikes, last_used_at, created_at
            FROM memes_catalog WHERE id = ?
            """,
            (str(meme_id or "").strip(),),
        )
        r = await cur.fetchone()
        if r is None:
            return None
        return {
            "id": r[0],
            "sha256": r[1],
            "path": r[2],
            "mime_type": r[3],
            "source": r[4],
            "tags": r[5],
            "caption": r[6],
            "is_spicy": bool(r[7]),
            "likes": int(r[8] or 0),
            "dislikes": int(r[9] or 0),
            "last_used_at": r[10],
            "created_at": r[11],
            "url": f"/api/memes/file/{r[0]}",
        }

    async def list_memes(self, *, limit: int = 40, include_spicy: Optional[bool] = None) -> List[Dict[str, Any]]:
        await self._ensure_init()
        allow_spicy = self.is_18_plus_allowed("dashboard") if include_spicy is None else bool(include_spicy)
        await self.sync_local_collection(allow_spicy=allow_spicy)
        assert self._db is not None
        cur = await self._db.execute(
            """
            SELECT id, sha256, path, mime_type, source, tags, caption, is_spicy, likes, dislikes, last_used_at, created_at
            FROM memes_catalog
            WHERE sha256 NOT IN (SELECT sha256 FROM meme_blacklist)
            ORDER BY created_at DESC LIMIT ?
            """,
            (max(1, min(200, int(limit))),),
        )
        out: List[Dict[str, Any]] = []
        for r in await cur.fetchall():
            if bool(r[7]) and not allow_spicy:
                continue
            out.append({
                "id": r[0],
                "sha256": r[1],
                "path": r[2],
                "mime_type": r[3],
                "source": r[4],
                "tags": r[5],
                "caption": r[6],
                "is_spicy": bool(r[7]),
                "likes": int(r[8] or 0),
                "dislikes": int(r[9] or 0),
                "last_used_at": r[10],
                "created_at": r[11],
                "url": f"/api/memes/file/{r[0]}",
            })
        return out

    async def record_feedback(self, meme_id: str, reaction: str) -> Dict[str, Any]:
        await self._ensure_init()
        norm = str(reaction or "").strip().lower()
        if norm in ("like", "up", "positive", "👍", "1", "true"):
            is_like = True
        elif norm in ("dislike", "down", "negative", "👎", "0", "false"):
            is_like = False
        else:
            raise ValueError(f"Unsupported meme reaction: {reaction!r}")

        meme = await self.get_meme(meme_id)
        if meme is None:
            raise KeyError(f"Meme not found: {meme_id}")

        now_str = _ensure_utc(self._now_fn()).isoformat()
        tags_tokens = {t for t in re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9]+", (meme.get("tags") or "").lower()) if len(t) >= 2}
        assert self._manager is not None
        saved_favorite = False
        new_path = meme["path"]

        if is_like:
            src_path = Path(meme["path"])
            if src_path.is_file() and not src_path.resolve(strict=False).is_relative_to(self.storage_manager.memes_favorites_dir.resolve(strict=False)):
                try:
                    raw = await asyncio.to_thread(src_path.read_bytes)
                    fav_path, _, _ = await asyncio.to_thread(
                        self.local_provider.save_favorite_bytes,
                        raw,
                        src_path.name,
                    )
                    new_path = str(fav_path)
                    saved_favorite = True
                except Exception as exc:
                    logger.debug("Failed to copy liked meme to favorites: %s", exc)

        async with self._manager.write_transaction() as tx:
            if is_like:
                await tx.execute(
                    "UPDATE memes_catalog SET likes = likes + 1, path = ? WHERE id = ?",
                    (new_path, meme["id"]),
                )
            else:
                await tx.execute(
                    "UPDATE memes_catalog SET dislikes = dislikes + 1 WHERE id = ?",
                    (meme["id"],),
                )
                await tx.execute(
                    "INSERT OR REPLACE INTO meme_blacklist (sha256, reason, created_at) VALUES (?, 'disliked', ?)",
                    (meme["sha256"], now_str),
                )
            delta = 0.25 if is_like else -0.50
            for tok in tags_tokens:
                await tx.execute(
                    """
                    INSERT INTO meme_tag_weights (tag, weight, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(tag) DO UPDATE SET
                        weight = MAX(-5.0, MIN(5.0, meme_tag_weights.weight + excluded.weight)),
                        updated_at = excluded.updated_at
                    """,
                    (tok, delta, now_str),
                )

        return {
            "status": "ok",
            "meme_id": meme["id"],
            "reaction": "like" if is_like else "dislike",
            "saved_to_favorites": saved_favorite,
            "blacklisted": not is_like,
        }


__all__ = [
    "ANTI_REPEAT_DAYS",
    "MEME_MODES",
    "LocalMemeProvider",
    "MemeService",
    "PillowMemeCaptioner",
    "WebMemeProvider",
]
