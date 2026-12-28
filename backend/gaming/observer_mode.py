"""Smart Observer Mode: YAML game profiles, Steam auto-discovery, pHash deduplication, OCR & RAM-only Cloud VLM."""
from __future__ import annotations

import logging
from pathlib import Path
import re
from typing import Any, Dict, List, Optional
import yaml

from backend.gaming.adapter_api import (
    AntiSpoilerGuard,
    AntiTiltGuard,
    GameMode,
    GameProfile,
    StyleMode,
)

logger = logging.getLogger("monika.gaming.observer")

DEFAULT_PROFILES_DIR = Path(__file__).resolve().parent / "profiles"


def _phash_hamming_distance(h1: str, h2: str) -> int:
    s1 = str(h1 or "").strip().lower().lstrip("0x")
    s2 = str(h2 or "").strip().lower().lstrip("0x")
    if not s1 or not s2:
        return 64
    if s1 == s2:
        return 0
    try:
        v1 = int(s1, 16)
        v2 = int(s2, 16)
        return (v1 ^ v2).bit_count()
    except ValueError:
        return 0 if s1 == s2 else 64


def _slugify(name: str) -> str:
    clean = re.sub(r"\.exe$", "", str(name or "").strip(), flags=re.I)
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", clean).strip("_").lower()
    return slug or "unknown_game"


class ObserverModeManager:
    """
    Universal 'Smart Observer' for any Steam/PC game:
    - Loads YAML cards from `backend/gaming/profiles/*.yaml`.
    - Auto-discovers unknown Steam/PC executables with a gentle anti-spoiler profile.
    - Deduplicates static frames via pHash (0 VLM calls when frame unchanged).
    - Reads subtitles/HUD via PC OCR (0.05s) and uses RAM-only Cloud VLM on meaningful changes or hotkeys.
    """

    def __init__(
        self,
        *,
        profiles_dir: Optional[Path] = None,
        vision_analyzer: Optional[Any] = None,
        adventure_log: Optional[Any] = None,
        phash_threshold: int = 4,
        persist_auto_profiles: bool = False,
    ) -> None:
        self.profiles_dir = Path(profiles_dir or DEFAULT_PROFILES_DIR)
        self.vision_analyzer = vision_analyzer
        self.adventure_log = adventure_log
        self.phash_threshold = max(0, int(phash_threshold))
        self.persist_auto_profiles = bool(persist_auto_profiles)

        self.profiles: Dict[str, GameProfile] = {}
        self._process_index: Dict[str, str] = {}
        self._last_phash_by_session: Dict[str, str] = {}
        self.vlm_calls_count: int = 0
        self.vlm_skipped_phash_count: int = 0
        self.load_profiles()

    def load_profiles(self) -> None:
        self.profiles.clear()
        self._process_index.clear()
        if not self.profiles_dir.is_dir():
            return
        for ypath in sorted(self.profiles_dir.glob("*.yaml")):
            try:
                data = yaml.safe_load(ypath.read_text(encoding="utf-8")) or {}
                if not isinstance(data, dict) or not data.get("game_id"):
                    continue
                gid = str(data["game_id"]).strip().lower()
                procs = [str(p).strip().lower() for p in (data.get("process_names") or []) if str(p).strip()]
                prof = GameProfile(
                    game_id=gid,
                    display_name=str(data.get("display_name") or gid),
                    process_names=procs,
                    mode=str(data.get("mode") or GameMode.OBSERVER.value),
                    style_mode=str(data.get("style_mode") or StyleMode.META.value),
                    non_military_style=bool(data.get("non_military_style", True)),
                    anti_spoiler=bool(data.get("anti_spoiler", True)),
                    completed_by_player=bool(data.get("completed_by_player", False)),
                    company_mode_default=bool(data.get("company_mode_default", False)),
                    allow_18_plus_mod_shield=bool(data.get("allow_18_plus_mod_shield", True)),
                    vram_offload_required=bool(data.get("vram_offload_required", False)),
                    ram_offload_required=bool(data.get("ram_offload_required", False)),
                    callout_pack=str(data.get("callout_pack") or "default"),
                    auto_discovered=bool(data.get("auto_discovered", False)),
                    notes=str(data.get("notes") or ""),
                )
                self.profiles[gid] = prof
                for p in procs:
                    self._process_index[p] = gid
            except Exception as exc:
                logger.warning("Failed to load profile %s: %s", ypath, exc)

    def resolve_or_create_profile(
        self,
        *,
        game_id: Optional[str] = None,
        process_name: Optional[str] = None,
        title: Optional[str] = None,
    ) -> GameProfile:
        clean_proc = str(process_name or "").strip().lower()
        clean_gid = str(game_id or "").strip().lower()

        if clean_gid and clean_gid in self.profiles:
            return self.profiles[clean_gid]
        if clean_proc and clean_proc in self._process_index:
            return self.profiles[self._process_index[clean_proc]]

        # Auto-pick up any new Steam / desktop game executable with soft anti-spoiler defaults
        slug = clean_gid or _slugify(clean_proc or title or "steam_game")
        display = (title or clean_proc or slug).strip()
        if display.lower().endswith(".exe"):
            display = display[:-4]
        prof = GameProfile(
            game_id=slug,
            display_name=display,
            process_names=[clean_proc] if clean_proc else [],
            mode=GameMode.OBSERVER.value,
            style_mode=StyleMode.META.value,
            non_military_style=True,
            anti_spoiler=True,
            completed_by_player=False,
            company_mode_default=False,
            allow_18_plus_mod_shield=True,
            vram_offload_required=False,
            ram_offload_required=False,
            auto_discovered=True,
            notes="Автоматически подхваченный профиль Умного Наблюдателя (мягкий анти-спойлер).",
        )
        self.profiles[slug] = prof
        if clean_proc:
            self._process_index[clean_proc] = slug

        if self.persist_auto_profiles:
            try:
                self.profiles_dir.mkdir(parents=True, exist_ok=True)
                out_path = self.profiles_dir / f"auto_{slug}.yaml"
                out_path.write_text(
                    yaml.safe_dump(prof.to_dict(), allow_unicode=True, sort_keys=False),
                    encoding="utf-8",
                )
            except Exception:
                pass
        return prof

    def list_profiles(self) -> List[Dict[str, Any]]:
        return [p.to_dict() for p in self.profiles.values()]

    def reset_session(self, session_id: str) -> None:
        self._last_phash_by_session.pop(session_id, None)

    async def process_frame(
        self,
        *,
        session_id: str,
        game_id: str,
        process_name: str = "",
        title: str = "",
        phash: str = "",
        ocr_text: str = "",
        hotkey: Optional[str] = None,
        image_b64: Optional[str] = None,
        anti_cheat_blocked: bool = False,
        tilted: bool = False,
    ) -> Dict[str, Any]:
        if anti_cheat_blocked:
            return {
                "accepted": False,
                "status": "blocked_anticheat",
                "vlm_called": False,
                "reason": "anti_cheat_guard_active",
                "comment": None,
            }

        profile = self.resolve_or_create_profile(game_id=game_id, process_name=process_name, title=title)
        clean_hotkey = (hotkey or "").strip().lower() or None
        clean_phash = str(phash or "").strip().lower()
        clean_ocr = str(ocr_text or "").strip()[:1200]

        photo_saved: Optional[Dict[str, Any]] = None
        if clean_hotkey == "moment" and self.adventure_log is not None and image_b64:
            photo_saved = await self.adventure_log.save_photo_moment(
                game_id=profile.game_id,
                title=profile.display_name,
                caption=clean_ocr[:140] or f"Момент из {profile.display_name}",
                image_b64=image_b64,
            )

        prev_phash = self._last_phash_by_session.get(session_id, "")
        phash_changed = True
        if clean_phash and prev_phash:
            dist = _phash_hamming_distance(prev_phash, clean_phash)
            phash_changed = dist > self.phash_threshold
        if clean_phash:
            self._last_phash_by_session[session_id] = clean_phash

        # Static frame -> 0 VLM requests unless user pressed "rate" ("Зацени!") hotkey
        if not phash_changed and clean_hotkey != "rate":
            self.vlm_skipped_phash_count += 1
            return {
                "accepted": True,
                "status": "phash_unchanged",
                "profile": profile.to_dict(),
                "vlm_called": False,
                "ocr_text": clean_ocr,
                "photo_saved": photo_saved,
                "comment": None,
            }

        vlm_summary: Optional[str] = None
        vlm_called = False
        if image_b64 and self.vision_analyzer is not None:
            can_vlm = bool(getattr(self.vision_analyzer, "allow_screenshots", False)) and not bool(
                getattr(self.vision_analyzer, "privacy_mode", False)
            )
            has_real_vlm = hasattr(self.vision_analyzer, "analyze_base64")
            has_mock_vlm = hasattr(self.vision_analyzer, "analyze_image_b64")
            if can_vlm and (has_real_vlm or has_mock_vlm):
                prompt = (
                    f"Ты Моника, смотришь игру «{profile.display_name}» вместе с игроком. "
                    f"Коротко (1-2 тёплых предложения, без спойлеров) прокомментируй сцену."
                )
                if clean_ocr:
                    prompt += f" Текст/субтитры на экране: {clean_ocr[:300]}"
                vlm_called = True
                self.vlm_calls_count += 1
                try:
                    if has_real_vlm:
                        res = await self.vision_analyzer.analyze_base64(
                            image_b64,
                            hint=prompt,
                            save_frame=False,
                        )
                    else:
                        res = await self.vision_analyzer.analyze_image_b64(image_b64, prompt=prompt)
                    if isinstance(res, dict):
                        vlm_summary = str(
                            res.get("summary") or res.get("description") or res.get("text") or ""
                        ).strip()
                    elif isinstance(res, str):
                        vlm_summary = res.strip()
                except Exception as exc:
                    logger.debug("Observer VLM call failed: %s", exc)

        comment = vlm_summary
        if not comment and clean_hotkey == "rate":
            comment = f"Выглядит круто в {profile.display_name}! Расскажешь, что сейчас происходит?"
        elif not comment and clean_ocr:
            comment = f"Вижу на экране: «{clean_ocr[:90]}»"

        if comment:
            comment, _ = AntiSpoilerGuard.filter_reply(
                comment,
                anti_spoiler=profile.anti_spoiler,
                completed_by_player=profile.completed_by_player,
            )
            comment, _ = AntiTiltGuard.filter_reply(comment, tilted=tilted)

        return {
            "accepted": True,
            "status": "analyzed" if vlm_called else "ocr_only",
            "profile": profile.to_dict(),
            "vlm_called": vlm_called,
            "ocr_text": clean_ocr,
            "photo_saved": photo_saved,
            "comment": comment,
        }
