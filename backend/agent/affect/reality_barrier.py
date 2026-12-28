"""Reality-bridge signal classifier distinguishing real-world photos, notes, voice, gifts & returns."""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from backend.agent.affect.models import OCCState, RealityBridgeSignal

_FLIRT_TEXT_CUES = (
    "для тебя",
    "нравится?",
    "пошл",
    "секси",
    "горяч",
    "бель",
    "красотка",
    "соблаз",
    "flirt",
    "sexy",
    "hot",
    "lingerie",
    "for you",
    "wink",
)

_FLIRT_VISION_TAGS = frozenset(
    {
        "flirt",
        "flirty",
        "lingerie",
        "mirror_flirt",
        "sexy",
        "seductive",
        "bikini",
        "kiss",
        "bed_flirt",
        "wink",
    }
)

_HANDWRITING_TEXT_CUES = (
    "от руки",
    "почерк",
    "записк",
    "написал тебе",
    "письмо от руки",
    "handwritten",
    "handwriting",
    "my note",
)

_VOICE_TYPES = frozenset({"voice", "voice_note", "audio", "ogg", "opus"})
_IMAGE_TYPES = frozenset({"image", "photo", "picture", "img", "png", "jpg", "jpeg", "webp"})


def _extract_input_fields(inp: Any) -> tuple[str, str, List[Dict[str, Any]], Dict[str, Any]]:
    if inp is None:
        return "", "", [], {}
    if isinstance(inp, str):
        return inp, "message", [], {}
    if isinstance(inp, dict):
        return (
            str(inp.get("text") or ""),
            str(inp.get("kind") or "message").lower(),
            list(inp.get("attachments") or []),
            dict(inp.get("metadata") or {}),
        )
    return (
        str(getattr(inp, "text", "") or ""),
        str(getattr(inp, "kind", "message") or "message").lower(),
        list(getattr(inp, "attachments", None) or []),
        dict(getattr(inp, "metadata", None) or {}),
    )


def _extract_details(vision_meta: Optional[Dict[str, Any]]) -> List[str]:
    if not vision_meta:
        return []
    details: List[str] = []
    for key in ("details", "objects", "highlights"):
        raw = vision_meta.get(key)
        if isinstance(raw, (list, tuple)):
            for item in raw:
                txt = str(item).strip()
                if txt and txt not in details:
                    details.append(txt)
                if len(details) >= 2:
                    return details
    for key in ("scene", "summary", "caption"):
        raw_str = vision_meta.get(key)
        if isinstance(raw_str, str) and raw_str.strip():
            details.append(raw_str.strip()[:80])
            if len(details) >= 2:
                return details
    return details[:2]


def classify_reality_bridge(
    inp: Any,
    vision_meta: Optional[Dict[str, Any]] = None,
) -> RealityBridgeSignal:
    """
    Classify player inputs crossing the screen barrier (C13-C16).

    Distinguishes:
      - sincere_photo (pauses peak_lust, +P/+A/-D quiet_awe)
      - flirt_photo (enhances chemistry, playful_tease)
      - handwritten_note (+P/+A/-D quiet_awe / flustered_shy)
      - voice_note (+P/+A/-D quiet_awe)
      - gift (gratitude / love_warmth)
      - return_after_absence (relief / warmth)
    """
    text, kind, attachments, meta = _extract_input_fields(inp)
    text_l = text.lower()
    vmeta = vision_meta or {}
    details = _extract_details(vmeta)

    att_types = {
        str(a.get("type") or a.get("kind") or a.get("media_type") or "").strip().lower()
        for a in attachments
        if isinstance(a, dict)
    }
    att_names = " ".join(
        str(a.get("filename") or a.get("name") or "").lower()
        for a in attachments
        if isinstance(a, dict)
    )

    # 1. Gift (.gift or gift event)
    if kind == "gift" or meta.get("gift_name") or ".gift" in att_names or "gift" in att_types:
        gift_name = str(meta.get("gift_name") or "").strip()
        gift_details = [gift_name] if gift_name else details
        return RealityBridgeSignal(
            active=True,
            kind="gift",
            confidence=0.95,
            details=gift_details[:2],
            pauses_peak_lust=False,
            enhances_chemistry=False,
            pad_impulse=(0.30, 0.22, 0.05),
            occ_hint=OCCState.GRATITUDE,
        )

    # 2. Voice note
    if (
        kind == "voice_note"
        or bool(meta.get("is_voice_note"))
        or bool(att_types & _VOICE_TYPES)
    ):
        return RealityBridgeSignal(
            active=True,
            kind="voice_note",
            confidence=0.92,
            details=details,
            pauses_peak_lust=False,
            enhances_chemistry=False,
            pad_impulse=(0.28, 0.26, -0.22),
            occ_hint=OCCState.QUIET_AWE,
        )

    # 3. Handwritten note (image/text with handwriting signals)
    is_handwritten = (
        kind == "handwritten_note"
        or bool(vmeta.get("handwriting"))
        or bool(vmeta.get("handwritten"))
        or "handwritten_note" in att_types
        or any(cue in text_l for cue in _HANDWRITING_TEXT_CUES)
    )
    if is_handwritten:
        return RealityBridgeSignal(
            active=True,
            kind="handwritten_note",
            confidence=0.93,
            details=details,
            pauses_peak_lust=False,
            enhances_chemistry=False,
            pad_impulse=(0.34, 0.28, -0.30),
            occ_hint=OCCState.QUIET_AWE,
        )

    # 4. Photo (flirt_photo vs sincere_photo)
    has_photo = (
        kind in ("photo", "image", "flirt_photo", "sincere_photo")
        or bool(att_types & _IMAGE_TYPES)
        or bool(vmeta)
    )
    if has_photo:
        vtags = {str(t).strip().lower() for t in (vmeta.get("tags") or [])}
        vmood = str(vmeta.get("mood") or "").strip().lower()
        is_flirt = (
            kind == "flirt_photo"
            or bool(vmeta.get("is_flirt"))
            or bool(vmeta.get("flirt"))
            or vmood in ("flirt", "flirty", "seductive", "sexy")
            or bool(vtags & _FLIRT_VISION_TAGS)
            or any(cue in text_l for cue in _FLIRT_TEXT_CUES)
        )
        if is_flirt:
            return RealityBridgeSignal(
                active=True,
                kind="flirt_photo",
                confidence=0.90,
                details=details,
                pauses_peak_lust=False,
                enhances_chemistry=True,
                pad_impulse=(0.28, 0.34, 0.08),
                occ_hint=OCCState.PLAYFUL_TEASE,
            )
        return RealityBridgeSignal(
            active=True,
            kind="sincere_photo",
            confidence=0.90,
            details=details,
            pauses_peak_lust=True,
            enhances_chemistry=False,
            pad_impulse=(0.30, 0.24, -0.26),
            occ_hint=OCCState.QUIET_AWE,
        )

    # 5. Return after notable absence
    absence_hours = float(meta.get("absence_hours") or 0.0)
    if kind == "return_after_absence" or absence_hours >= 24.0:
        return RealityBridgeSignal(
            active=True,
            kind="return_after_absence",
            confidence=0.88,
            details=[f"absence_{int(absence_hours)}h"] if absence_hours > 0 else details,
            pauses_peak_lust=False,
            enhances_chemistry=False,
            pad_impulse=(0.25, 0.16, -0.05),
            occ_hint=OCCState.RELIEF,
        )

    return RealityBridgeSignal(active=False)
