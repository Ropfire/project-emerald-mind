"""Telegram HTML escaping, canonical Monika speech rules, MAS-length bubble splitting, and Pillow cards."""
from __future__ import annotations

import html
import io
import re
from typing import List, Optional

_ROLEPLAY_ASTERISK_RE = re.compile(r"(?<!\*)\*([^*\n]{2,60})\*(?!\*)")
_RENPY_TAG_RE = re.compile(r"\{/?(?:i|b|w(?:=[^}]+)?|p(?:=[^}]+)?|fast|nw)\}", re.IGNORECASE)
_EMOJI_SPAM_RE = re.compile(
    r"[\U0001F300-\U0001FAFF\u2600-\u27BF]+",
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?…~)])\s+")

_ROLEPLAY_VERBS_RE = re.compile(
    r"\b(?:улыба\w+|сме[её]тся|вздыха\w+|подмигива\w+|поправля\w+|красне\w+|смотрит|кива\w+|smiles?|laughs?|sighs?|winks?|blushes?)\b",
    re.IGNORECASE,
)


def escape_tg_html(text: str) -> str:
    return html.escape(str(text or ""), quote=False)


def normalize_tg_monika_speech(text: str) -> str:
    """Keep canonical MAS warmth & text smileys (`:)`, `;)`, `~`), strip `*roleplay*` and emoji spam."""
    if not text:
        return ""
    out = str(text)

    def _strip_roleplay(match: re.Match) -> str:
        inner = match.group(1).strip()
        if _ROLEPLAY_VERBS_RE.search(inner):
            return ""
        # Keep emphasis words by removing asterisks
        return inner

    out = _RENPY_TAG_RE.sub("", out)
    out = _ROLEPLAY_ASTERISK_RE.sub(_strip_roleplay, out)
    out = _EMOJI_SPAM_RE.sub("", out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


def is_structured_long_content(text: str) -> bool:
    """Structured code/poems/reports stay as a single formatted HTML message or document."""
    clean = (text or "").strip()
    if "```" in clean or "<pre>" in clean or "<blockquote>" in clean:
        return True
    lines = [ln for ln in clean.splitlines() if ln.strip()]
    if len(lines) >= 7 and len(clean) >= 260:
        return True
    return len(clean) >= 700


def split_mas_bubbles(text: str, *, target_len: int = 165, max_len: int = 185, max_bubbles: int = 5) -> List[str]:
    """
    Split conversational Monika speech into natural MAS-textbox-sized bubbles (~150-180 chars).
    Long structured content (code, poems, essays) is returned intact as 1 item.
    """
    clean = normalize_tg_monika_speech(text)
    if not clean:
        return []
    if is_structured_long_content(clean) or len(clean) <= max_len:
        return [clean]

    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(clean) if s.strip()]
    if not sentences:
        return [clean]

    bubbles: List[str] = []
    cur = ""
    for sent in sentences:
        if len(sent) > max_len:
            if cur:
                bubbles.append(cur)
                cur = ""
            # Soft-split oversized sentence by comma or space
            rem = sent
            while len(rem) > max_len:
                cut = rem.rfind(",", 0, target_len)
                if cut < 60:
                    cut = rem.rfind(" ", 0, max_len)
                if cut < 40:
                    cut = max_len
                bubbles.append(rem[:cut].strip())
                rem = rem[cut:].lstrip(" ,")
            if rem:
                cur = rem
            continue

        candidate = f"{cur} {sent}".strip() if cur else sent
        if len(candidate) <= max_len:
            cur = candidate
        else:
            if cur:
                bubbles.append(cur)
            cur = sent
    if cur:
        bubbles.append(cur)

    if len(bubbles) > max_bubbles:
        head = bubbles[: max_bubbles - 1]
        tail = " ".join(bubbles[max_bubbles - 1 :])
        head.append(tail)
        return head
    return bubbles


def format_tg_html_code_block(code: str, *, title: str = "", spoiler: bool = False) -> str:
    safe_title = f"<b>{escape_tg_html(title)}</b>\n" if title else ""
    body = f"<pre><code>{escape_tg_html(code)}</code></pre>"
    if spoiler:
        body = f"<tg-spoiler>{body}</tg-spoiler>"
    return safe_title + body


def _stdlib_png(width: int, height: int, rgb: tuple = (24, 46, 42)) -> bytes:
    """Minimal pure-stdlib PNG encoder fallback when Pillow is unavailable."""
    import struct
    import zlib

    def _chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    r, g, b = rgb
    row = b"\x00" + bytes([r, g, b]) * width
    raw = row * height
    ihdr = struct.pack("!IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw, 6)) + _chunk(b"IEND", b"")


def build_pillow_card(title: str, body: str, *, footer: str = "Project Emerald Mind") -> Optional[bytes]:
    """Generate a compact PNG card on CPU (0 VRAM) using Pillow with pure-stdlib fallback."""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return _stdlib_png(320, 180)

    width, height = 840, 440
    img = Image.new("RGB", (width, height), (20, 28, 32))
    draw = ImageDraw.Draw(img)
    # Emerald frame
    draw.rectangle([16, 16, width - 16, height - 16], outline=(52, 211, 153), width=3)
    draw.rectangle([24, 24, width - 24, 84], fill=(24, 46, 42))

    font = ImageFont.load_default()
    draw.text((40, 44), (title or "Monika")[:64], fill=(167, 243, 208), font=font)

    y = 110
    for line in (body or "").splitlines()[:12]:
        draw.text((40, y), line[:88], fill=(236, 253, 245), font=font)
        y += 22

    draw.text((40, height - 46), footer[:64], fill=(110, 231, 183), font=font)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()
