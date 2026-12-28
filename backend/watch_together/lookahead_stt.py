"""3-level subtitle & 5-minute lookahead ASR pipeline (SRT/Bazarr -> PC Qwen3-ASR / Server CPU gigaam-stt)."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import io
import logging
import math
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from typing import Any, Callable, Dict, List, Optional, Tuple
import wave

import httpx

logger = logging.getLogger("monika.watch_together.stt")

DEFAULT_PC_ASR_URL = "http://127.0.0.1:7871/v1/asr"
DEFAULT_SERVER_GIGAAM_URL = "http://127.0.0.1:7870/v1/audio/transcriptions"
DEFAULT_PC_ASR_MODEL = "Qwen/Qwen3-ASR-0.6B"
DEFAULT_PC_ALIGNER_MODEL = "Qwen/Qwen3-ForcedAligner-0.6B"
DEFAULT_SERVER_STT_MODEL = "gigaam-v4-rnnt"

_FORBIDDEN_SERVER_WHISPER_RE = re.compile(r"(whisper.*(gpu|cuda|large)|faster[-_]?whisper)", re.IGNORECASE)

_SRT_TIMECODE_RE = re.compile(
    r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})"
)


@dataclass
class SubtitleCue:
    index: int
    start_sec: float
    end_sec: float
    text: str


def _tc_to_seconds(hh: str, mm: str, ss: str, ms: str) -> float:
    ms_val = int(ms.ljust(3, "0")[:3])
    return int(hh) * 3600.0 + int(mm) * 60.0 + int(ss) + ms_val / 1000.0


def _seconds_to_tc(seconds: float) -> str:
    sec = max(0.0, float(seconds))
    total_ms = int(round(sec * 1000.0))
    hh, rem = divmod(total_ms, 3_600_000)
    mm, rem = divmod(rem, 60_000)
    ss, ms = divmod(rem, 1000)
    return f"{hh:02d}:{mm:02d}:{ss:02d},{ms:03d}"


def parse_srt(srt_text: str) -> List[SubtitleCue]:
    """Parse SRT subtitle text into sorted `SubtitleCue` objects."""
    if not srt_text or not srt_text.strip():
        return []
    blocks = re.split(r"\r?\n\s*\r?\n", srt_text.strip().lstrip("\ufeff"))
    cues: List[SubtitleCue] = []
    idx_counter = 1
    for block in blocks:
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if not lines:
            continue
        tc_line_idx = -1
        match = None
        for i, ln in enumerate(lines[:3]):
            m = _SRT_TIMECODE_RE.search(ln)
            if m:
                tc_line_idx = i
                match = m
                break
        if match is None:
            continue
        start_s = _tc_to_seconds(match.group(1), match.group(2), match.group(3), match.group(4))
        end_s = _tc_to_seconds(match.group(5), match.group(6), match.group(7), match.group(8))
        text_lines = lines[tc_line_idx + 1 :]
        clean_text = re.sub(r"<[^>]+>", "", " ".join(text_lines)).strip()
        if not clean_text:
            continue
        cues.append(SubtitleCue(index=idx_counter, start_sec=start_s, end_sec=max(start_s, end_s), text=clean_text))
        idx_counter += 1
    cues.sort(key=lambda c: (c.start_sec, c.end_sec))
    for i, c in enumerate(cues, start=1):
        c.index = i
    return cues


def format_srt(cues: List[SubtitleCue]) -> str:
    """Serialize `SubtitleCue` list back into canonical UTF-8 SRT text."""
    ordered = sorted(cues, key=lambda c: (c.start_sec, c.end_sec))
    parts: List[str] = []
    for i, cue in enumerate(ordered, start=1):
        txt = (cue.text or "").strip()
        if not txt:
            continue
        parts.append(f"{i}\n{_seconds_to_tc(cue.start_sec)} --> {_seconds_to_tc(cue.end_sec)}\n{txt}")
    return "\n\n".join(parts) + ("\n" if parts else "")


from backend.watch_together.url_safety import is_youtube_url


def _is_youtube_url(raw: Optional[str]) -> bool:
    return is_youtube_url(raw)


def _vtt_to_srt_text(vtt_text: str) -> str:
    """Convert WebVTT text to clean SRT if yt-dlp returns .vtt."""
    lines = (vtt_text or "").splitlines()
    out_blocks: List[str] = []
    cur_tc = ""
    cur_txt: List[str] = []
    idx = 0
    for raw in lines:
        ln = raw.strip()
        if not ln or ln.upper().startswith("WEBVTT") or ln.startswith(("Kind:", "Language:", "NOTE")):
            if cur_tc and cur_txt:
                idx += 1
                joined = re.sub(r"<[^>]+>", "", " ".join(cur_txt)).strip()
                if joined:
                    out_blocks.append(f"{idx}\n{cur_tc}\n{joined}")
                cur_tc = ""
                cur_txt = []
            continue
        if "-->" in ln:
            parts = ln.split("-->", 1)
            start_s = parts[0].strip().replace(".", ",")
            end_s = parts[1].strip().split()[0].replace(".", ",")
            if len(start_s.split(":")) == 2:
                start_s = "00:" + start_s
            if len(end_s.split(":")) == 2:
                end_s = "00:" + end_s
            cur_tc = f"{start_s} --> {end_s}"
            cur_txt = []
        elif cur_tc:
            if not ln.isdigit():
                cur_txt.append(ln)
    if cur_tc and cur_txt:
        idx += 1
        joined = re.sub(r"<[^>]+>", "", " ".join(cur_txt)).strip()
        if joined:
            out_blocks.append(f"{idx}\n{cur_tc}\n{joined}")
    return ("\n\n".join(out_blocks) + "\n") if out_blocks else ""


def _resolve_yt_dlp_cmd() -> Optional[List[str]]:
    exe = shutil.which("yt-dlp")
    if exe:
        return [exe]
    env_exe = os.environ.get("YT_DLP_PATH", "").strip()
    if env_exe and Path(env_exe).is_file():
        return [env_exe]
    try:
        import yt_dlp  # noqa: F401
        return [sys.executable, "-m", "yt_dlp"]
    except Exception:
        return None


def compute_media_hash(media_id: str, audio_language: str = "ru") -> str:
    raw = f"{(media_id or '').strip()}|{(audio_language or 'ru').strip().lower()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _merge_cues(existing: List[SubtitleCue], incoming: List[SubtitleCue]) -> List[SubtitleCue]:
    by_key: Dict[Tuple[int, int, str], SubtitleCue] = {}
    for c in existing + incoming:
        key = (int(round(c.start_sec * 10)), int(round(c.end_sec * 10)), c.text.strip())
        by_key[key] = c
    merged = sorted(by_key.values(), key=lambda c: (c.start_sec, c.end_sec))
    for i, c in enumerate(merged, start=1):
        c.index = i
    return merged


def split_wav_into_vad_chunks(
    audio_bytes: bytes,
    *,
    target_chunk_seconds: float = 22.0,
    min_chunk_seconds: float = 20.0,
    max_chunk_seconds: float = 25.0,
    vad_fn: Optional[Callable[[bytes, float], bool]] = None,
    rms_silence_threshold: float = 60.0,
) -> List[Tuple[float, float, bytes]]:
    """
    Split WAV audio into 20-25s chunks using VAD silence detection (or pass-through for non-WAV).
    Returns list of `(offset_sec, duration_sec, chunk_wav_bytes)`.
    """
    if not audio_bytes:
        return []
    chunk_s = max(float(min_chunk_seconds), min(float(max_chunk_seconds), float(target_chunk_seconds)))
    if not audio_bytes.startswith(b"RIFF"):
        return [(0.0, chunk_s, audio_bytes)]

    try:
        with wave.open(io.BytesIO(audio_bytes), "rb") as wf:
            nchannels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            framerate = wf.getframerate()
            nframes = wf.getnframes()
            pcm_data = wf.readframes(nframes)
    except Exception:
        return [(0.0, chunk_s, audio_bytes)]

    if framerate <= 0 or nframes <= 0:
        return []

    bytes_per_frame = nchannels * sampwidth
    total_sec = nframes / float(framerate)
    frames_per_chunk = max(1, int(round(chunk_s * framerate)))

    chunks: List[Tuple[float, float, bytes]] = []
    pos = 0
    while pos < nframes:
        end = min(nframes, pos + frames_per_chunk)
        seg_pcm = pcm_data[pos * bytes_per_frame : end * bytes_per_frame]
        offset_sec = pos / float(framerate)
        dur_sec = (end - pos) / float(framerate)

        buf = io.BytesIO()
        with wave.open(buf, "wb") as out_wf:
            out_wf.setnchannels(nchannels)
            out_wf.setsampwidth(sampwidth)
            out_wf.setframerate(framerate)
            out_wf.writeframes(seg_pcm)
        wav_chunk = buf.getvalue()

        has_speech = True
        if vad_fn is not None:
            try:
                has_speech = bool(vad_fn(wav_chunk, dur_sec))
            except Exception:
                has_speech = True
        elif sampwidth == 2 and len(seg_pcm) >= 2:
            # Lightweight RMS energy check on 16-bit PCM to skip dead silence
            sample_count = len(seg_pcm) // 2
            step = max(1, sample_count // 400)
            sq_sum = 0.0
            checked = 0
            for idx in range(0, sample_count, step):
                val = struct.unpack_from("<h", seg_pcm, idx * 2)[0]
                sq_sum += val * val
                checked += 1
            rms = math.sqrt(sq_sum / max(1, checked))
            if rms < rms_silence_threshold and total_sec > 1.0:
                has_speech = False

        if has_speech:
            chunks.append((round(offset_sec, 3), round(dur_sec, 3), wav_chunk))
        pos = end

    return chunks


class LookaheadSTT:
    """
    3-level Watch-Together subtitle & lookahead transcript resolver:
    Level 1: Existing `.srt` (Jellyfin / local sidecar / Bazarr)
    Level 2: 5-min Lookahead ASR -> PC RTX 3060 `Qwen3-ASR-0.6B` (via VRAM arbiter)
             or Server `127.0.0.1` CPU `gigaam-stt:7870` (NO GPU-Whisper on server!)
    Level 3: Live WASAPI Loopback + VLM marker for closed/DRM sites
    """

    def __init__(
        self,
        *,
        storage_manager: Optional[Any] = None,
        cache_dir: Optional[Path] = None,
        jellyfin_client: Optional[Any] = None,
        bazarr_url: Optional[str] = None,
        bazarr_api_key: Optional[str] = None,
        pc_asr_url: Optional[str] = None,
        server_stt_url: Optional[str] = None,
        server_stt_model: str = DEFAULT_SERVER_STT_MODEL,
        pc_vram_arbiter: Optional[Any] = None,
        vad_fn: Optional[Callable[[bytes, float], bool]] = None,
        audio_extractor_fn: Optional[Callable[[str, float, float], Any]] = None,
        bazarr_fetcher_fn: Optional[Callable[..., Any]] = None,
        http_client_factory: Optional[Callable[..., httpx.AsyncClient]] = None,
        timeout_seconds: float = 35.0,
    ) -> None:
        self.storage_manager = storage_manager
        if cache_dir is not None:
            self.cache_dir = Path(cache_dir)
        elif storage_manager is not None and getattr(storage_manager, "cache_root", None) is not None:
            self.cache_dir = Path(storage_manager.cache_root) / "watch_subs"
        else:
            self.cache_dir = Path("backend/data/cache/watch_subs")

        self.jellyfin_client = jellyfin_client
        self.bazarr_url = (bazarr_url if bazarr_url is not None else os.getenv("MONIKA_BAZARR_URL", "")).strip().rstrip("/")
        self.bazarr_api_key = (bazarr_api_key if bazarr_api_key is not None else os.getenv("MONIKA_BAZARR_API_KEY", "")).strip()
        self.pc_asr_url = (
            pc_asr_url if pc_asr_url is not None else (os.getenv("MONIKA_WATCH_PC_ASR_URL") or DEFAULT_PC_ASR_URL)
        ).strip()
        self.server_stt_url = (
            server_stt_url if server_stt_url is not None else (os.getenv("MONIKA_STT_SERVER_URL") or DEFAULT_SERVER_GIGAAM_URL)
        ).strip()

        if _FORBIDDEN_SERVER_WHISPER_RE.search(server_stt_model or ""):
            raise ValueError("GPU-Whisper is forbidden on server 127.0.0.1; use CPU gigaam-stt only.")
        self.server_stt_model = (server_stt_model or DEFAULT_SERVER_STT_MODEL).strip()
        self.pc_vram_arbiter = pc_vram_arbiter
        self.vad_fn = vad_fn
        self.audio_extractor_fn = audio_extractor_fn
        self.bazarr_fetcher_fn = bazarr_fetcher_fn
        self._http_client_factory = http_client_factory
        self.timeout_seconds = max(2.0, float(timeout_seconds))

    def _build_client(self, timeout: Optional[float] = None) -> httpx.AsyncClient:
        t = timeout if timeout is not None else self.timeout_seconds
        if self._http_client_factory is not None:
            return self._http_client_factory(timeout=t, trust_env=False)
        return httpx.AsyncClient(timeout=t, trust_env=False, follow_redirects=False)

    def _safe_cache_path(self, media_hash: str) -> Path:
        clean = re.sub(r"[^A-Za-z0-9_.-]", "_", (media_hash or "unknown").strip())[:64] or "unknown"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        base = self.cache_dir.resolve(strict=False)
        target = (self.cache_dir / f"{clean}.srt").resolve(strict=False)
        if not target.is_relative_to(base):
            raise ValueError(f"Unsafe subtitle cache path for {media_hash!r}")
        return target

    def get_cached_srt(self, media_hash: str) -> Optional[str]:
        path = self._safe_cache_path(media_hash)
        if not path.is_file() or path.is_symlink():
            return None
        try:
            text = path.read_text(encoding="utf-8")
            return text if text.strip() else None
        except OSError:
            return None

    def save_cached_srt(self, media_hash: str, srt_text: str) -> Path:
        path = self._safe_cache_path(media_hash)
        tmp = path.with_suffix(".srt.tmp")
        tmp.write_text(srt_text, encoding="utf-8")
        os.replace(tmp, path)
        return path

    async def fetch_bazarr_srt(
        self,
        title: str,
        *,
        item_type: str = "Episode",
        season: Optional[int] = None,
        episode: Optional[int] = None,
        language: str = "ru",
    ) -> Optional[str]:
        """Try fetching external subtitles from Bazarr if configured."""
        if self.bazarr_fetcher_fn is not None:
            res = self.bazarr_fetcher_fn(title, item_type=item_type, season=season, episode=episode, language=language)
            if asyncio.iscoroutine(res):
                res = await res
            return str(res) if res else None

        if not self.bazarr_url or not self.bazarr_api_key or not title:
            return None

        headers = {"X-API-KEY": self.bazarr_api_key, "Accept": "application/json"}
        try:
            async with self._build_client(timeout=8.0) as client:
                resp = await client.get(
                    f"{self.bazarr_url}/api/subtitles",
                    params={
                        "query": title,
                        "type": item_type.lower(),
                        "language": language,
                        "season": season,
                        "episode": episode,
                    },
                    headers=headers,
                )
                if resp.status_code != 200:
                    return None
                ctype = (resp.headers.get("content-type") or "").lower()
                if "json" in ctype:
                    data = resp.json()
                    if isinstance(data, dict):
                        srt = data.get("srt") or data.get("content")
                        if srt and str(srt).strip():
                            return str(srt)
                        dl_url = data.get("download_url")
                        if dl_url and str(dl_url).startswith("/"):
                            dl_resp = await client.get(f"{self.bazarr_url}{dl_url}", headers=headers)
                            if dl_resp.status_code == 200 and dl_resp.text.strip():
                                return dl_resp.text
                elif resp.text.strip():
                    return resp.text
        except Exception as exc:
            logger.debug("Bazarr lookup skipped/failed for %r: %s", title, exc)
        return None

    async def fetch_youtube_srt(
        self,
        video_url: str,
        *,
        language: str = "ru",
        timeout_sec: float = 25.0,
    ) -> Optional[str]:
        """Auto-fetch YouTube subtitles (manual or auto-generated) via yt-dlp without downloading video."""
        if not _is_youtube_url(video_url):
            return None
        yt_cmd = _resolve_yt_dlp_cmd()
        if not yt_cmd:
            return None
        lang = (language or "ru").strip().lower() or "ru"
        # Fetch target language only first (avoids redundant 2nd request triggering YT 429 / 10x retry hangs).
        langs_arg = lang

        def _run_sync() -> Optional[str]:
            with tempfile.TemporaryDirectory(prefix="monika_yt_subs_") as tmp_dir:
                out_tpl = str(Path(tmp_dir) / "%(id)s.%(ext)s")
                cmd = [
                    *yt_cmd,
                    "--skip-download",
                    "--no-playlist",
                    "--no-warnings",
                    "--ignore-errors",
                    "--retries",
                    "1",
                    "--socket-timeout",
                    "10",
                    "--write-subs",
                    "--write-auto-subs",
                    "--sub-langs",
                    langs_arg,
                    "--sub-format",
                    "srt/vtt/best",
                ]
                if shutil.which("ffmpeg"):
                    cmd.extend(["--convert-subs", "srt"])
                proxy_url = (
                    os.getenv("MONIKA_YTDLP_PROXY")
                    or os.getenv("MONIKA_SEARCH_PROXY")
                    or os.getenv("MONIKA_TELEGRAM_PROXY")
                    or os.getenv("HTTPS_PROXY")
                    or os.getenv("HTTP_PROXY")
                    or ""
                ).strip()
                if proxy_url:
                    cmd.extend(["--proxy", proxy_url])
                cmd.extend(["-o", out_tpl, "--", video_url])
                try:
                    subprocess.run(
                        cmd,
                        capture_output=True,
                        timeout=timeout_sec,
                        check=False,
                    )
                except subprocess.TimeoutExpired:
                    logger.debug("yt-dlp subtitle fetch timed out after %.1fs; checking partial output", timeout_sec)
                except Exception as exc:
                    logger.debug("yt-dlp subtitle fetch error: %s", exc)
                    return None
                sub_files = sorted(Path(tmp_dir).glob("*.srt")) + sorted(Path(tmp_dir).glob("*.vtt"))
                if not sub_files:
                    return None
                chosen = sub_files[0]
                for f in sub_files:
                    if f".{lang}." in f.name.lower() and f.suffix.lower() == ".srt":
                        chosen = f
                        break
                raw = chosen.read_text(encoding="utf-8", errors="replace")
                if chosen.suffix.lower() == ".vtt":
                    raw = _vtt_to_srt_text(raw)
                return raw if raw.strip() else None

        try:
            return await asyncio.to_thread(_run_sync)
        except Exception as exc:
            logger.debug("Async yt-dlp subtitle fetch failed: %s", exc)
            return None

    async def _acquire_pc_vram(self, purpose: str = "watch_qwen3_asr") -> Any:
        arb = self.pc_vram_arbiter
        if arb is None:
            return None
        if hasattr(arb, "acquire_vram"):
            token = arb.acquire_vram(purpose=purpose, vram_gb=2.0)
            return await token if asyncio.iscoroutine(token) else token
        if hasattr(arb, "set_pc_tts_offload"):
            res = arb.set_pc_tts_offload(True, reason=purpose)
            return await res if asyncio.iscoroutine(res) else res
        return None

    async def _release_pc_vram(self, token: Any = None, purpose: str = "watch_qwen3_asr") -> None:
        arb = self.pc_vram_arbiter
        if arb is None:
            return
        try:
            if hasattr(arb, "release_vram"):
                res = arb.release_vram(token=token, purpose=purpose, unload=True)
                if asyncio.iscoroutine(res):
                    await res
            elif hasattr(arb, "set_pc_tts_offload"):
                res = arb.set_pc_tts_offload(False, reason=f"{purpose}_done")
                if asyncio.iscoroutine(res):
                    await res
        except Exception as exc:
            logger.debug("PC VRAM arbiter release error: %s", exc)

    async def transcribe_chunk_pc_qwen3_asr(
        self,
        audio_bytes: bytes,
        *,
        language: str = "ru",
        offset_sec: float = 0.0,
    ) -> List[SubtitleCue]:
        """Run Qwen/Qwen3-ASR-0.6B + ForcedAligner on PC RTX 3060 under PC VRAM arbiter."""
        if not self.pc_asr_url or not audio_bytes:
            return []
        token = await self._acquire_pc_vram("watch_qwen3_asr")
        try:
            files = {"file": ("chunk.wav", audio_bytes, "audio/wav")}
            data = {
                "model": DEFAULT_PC_ASR_MODEL,
                "aligner": DEFAULT_PC_ALIGNER_MODEL,
                "language": language,
                "unload_after": "true",
            }
            async with self._build_client(timeout=self.timeout_seconds) as client:
                resp = await client.post(self.pc_asr_url, files=files, data=data)
                resp.raise_for_status()
                payload = resp.json()
        finally:
            await self._release_pc_vram(token, "watch_qwen3_asr")

        return self._payload_to_cues(payload, offset_sec=offset_sec, fallback_duration=22.0)

    async def transcribe_chunk_server_gigaam(
        self,
        audio_bytes: bytes,
        *,
        language: str = "ru",
        offset_sec: float = 0.0,
        chunk_seconds: float = 22.0,
    ) -> List[SubtitleCue]:
        """Run CPU-only gigaam-stt:7870 on server 127.0.0.1 in 20-25s VAD chunks (no GPU-Whisper!)."""
        if not self.server_stt_url or not audio_bytes:
            return []
        if _FORBIDDEN_SERVER_WHISPER_RE.search(self.server_stt_model):
            raise RuntimeError("GPU-Whisper is strictly forbidden on server 127.0.0.1.")

        chunks = split_wav_into_vad_chunks(
            audio_bytes,
            target_chunk_seconds=chunk_seconds,
            vad_fn=self.vad_fn,
        )
        all_cues: List[SubtitleCue] = []
        async with self._build_client(timeout=self.timeout_seconds) as client:
            for rel_off, dur, chunk_wav in chunks:
                files = {"file": ("chunk.wav", chunk_wav, "audio/wav")}
                data = {"model": self.server_stt_model, "language": language}
                resp = await client.post(self.server_stt_url, files=files, data=data)
                resp.raise_for_status()
                payload = resp.json() if "json" in (resp.headers.get("content-type") or "").lower() else {"text": resp.text}
                cues = self._payload_to_cues(payload, offset_sec=offset_sec + rel_off, fallback_duration=dur)
                all_cues.extend(cues)

        for i, c in enumerate(all_cues, start=1):
            c.index = i
        return all_cues

    @staticmethod
    def _payload_to_cues(payload: Any, *, offset_sec: float, fallback_duration: float) -> List[SubtitleCue]:
        cues: List[SubtitleCue] = []
        if isinstance(payload, dict) and isinstance(payload.get("segments"), list) and payload["segments"]:
            for idx, seg in enumerate(payload["segments"], start=1):
                if not isinstance(seg, dict):
                    continue
                txt = str(seg.get("text") or "").strip()
                if not txt:
                    continue
                s = offset_sec + float(seg.get("start", 0.0) or 0.0)
                e = offset_sec + float(seg.get("end", max(0.5, float(seg.get("start", 0.0) or 0.0) + 2.0)) or 2.0)
                cues.append(SubtitleCue(index=idx, start_sec=s, end_sec=max(s, e), text=txt))
            if cues:
                return cues
        txt = str((payload or {}).get("text") if isinstance(payload, dict) else payload or "").strip()
        if txt:
            cues.append(
                SubtitleCue(
                    index=1,
                    start_sec=offset_sec,
                    end_sec=offset_sec + max(1.0, float(fallback_duration)),
                    text=txt,
                )
            )
        return cues

    async def resolve_subtitles(
        self,
        *,
        media_id: str,
        title: str = "",
        audio_language: str = "ru",
        window_start_sec: float = 0.0,
        window_end_sec: float = 300.0,
        session: Optional[Any] = None,
        local_srt_path: Optional[Path] = None,
        media_source: Optional[str] = None,
        audio_bytes: Optional[bytes] = None,
        item_type: str = "Episode",
        season: Optional[int] = None,
        episode: Optional[int] = None,
        prefer_pc_asr: bool = True,
    ) -> Dict[str, Any]:
        """
        Resolve subtitles via 3-level fallback and cache `.srt` in `cache/watch_subs/`:
        0) Cached `.srt` in `StorageManager` `cache/watch_subs/`
        1) Local `.srt` / Jellyfin Stream.srt / Bazarr
        2) 5-min Lookahead ASR (PC Qwen3-ASR-0.6B -> Server CPU gigaam-stt:7870)
        3) Level 3 live fallback marker (`requires_live_loopback=True`)
        """
        lang = (audio_language or "ru").strip().lower() or "ru"
        m_hash = compute_media_hash(media_id or title, lang)

        # Level 0: cache/watch_subs/<hash>.srt
        cached_srt = self.get_cached_srt(m_hash)
        if cached_srt:
            cached_cues = parse_srt(cached_srt)
            if cached_cues:
                last_end = cached_cues[-1].end_sec
                covers_end = (
                    last_end >= window_start_sec
                    if window_end_sec <= window_start_sec
                    else last_end >= (window_end_sec - 15.0)
                )
                has_expansion_source = (
                    audio_bytes is not None
                    or self.audio_extractor_fn is not None
                    or local_srt_path is not None
                )
                has_overlap = any(window_start_sec <= c.start_sec <= window_end_sec for c in cached_cues)
                if covers_end or (not has_expansion_source and (last_end >= window_start_sec or has_overlap)):
                    return {
                        "cues": cached_cues,
                        "srt_text": cached_srt,
                        "source": "cache",
                        "cache_path": str(self._safe_cache_path(m_hash)),
                        "language": lang,
                        "requires_live_loopback": False,
                    }
        else:
            cached_cues = []

        # Level 1a: local sidecar .srt
        if local_srt_path is not None:
            p = Path(local_srt_path)
            if p.is_file():
                raw_srt = p.read_text(encoding="utf-8", errors="replace")
                cues = parse_srt(raw_srt)
                if cues:
                    cpath = self.save_cached_srt(m_hash, format_srt(cues))
                    return {
                        "cues": cues,
                        "srt_text": format_srt(cues),
                        "source": "local_srt",
                        "cache_path": str(cpath),
                        "language": lang,
                        "requires_live_loopback": False,
                    }

        # Level 1b: Jellyfin embedded/external subtitles
        if self.jellyfin_client is not None and (session is not None or media_id):
            jf_item_id = getattr(session, "item_id", None) or media_id
            jf_source_id = getattr(session, "media_source_id", None)
            srt_text = await self.jellyfin_client.fetch_subtitles_srt(
                jf_item_id,
                media_source_id=jf_source_id,
                language=lang,
                session=session,
            )
            if srt_text:
                cues = parse_srt(srt_text)
                if cues:
                    formatted = format_srt(cues)
                    cpath = self.save_cached_srt(m_hash, formatted)
                    return {
                        "cues": cues,
                        "srt_text": formatted,
                        "source": "jellyfin_srt",
                        "cache_path": str(cpath),
                        "language": lang,
                        "requires_live_loopback": False,
                    }

        # Level 1c: Bazarr external subtitle fetch
        bazarr_srt = await self.fetch_bazarr_srt(
            title or getattr(session, "series_name", "") or "",
            item_type=item_type,
            season=season,
            episode=episode,
            language=lang,
        )
        if bazarr_srt:
            cues = parse_srt(bazarr_srt)
            if cues:
                formatted = format_srt(cues)
                cpath = self.save_cached_srt(m_hash, formatted)
                return {
                    "cues": cues,
                    "srt_text": formatted,
                    "source": "bazarr",
                    "cache_path": str(cpath),
                    "language": lang,
                    "requires_live_loopback": False,
                }

        # Level 1d: YouTube auto/manual subtitles via yt-dlp
        yt_candidate = next(
            (u for u in (media_source, getattr(session, "stream_url", None), media_id) if _is_youtube_url(u)),
            None,
        )
        if yt_candidate:
            yt_srt = await self.fetch_youtube_srt(str(yt_candidate), language=lang)
            if yt_srt:
                cues = parse_srt(yt_srt)
                if cues:
                    formatted = format_srt(cues)
                    cpath = self.save_cached_srt(m_hash, formatted)
                    return {
                        "cues": cues,
                        "srt_text": formatted,
                        "source": "youtube_subtitles",
                        "cache_path": str(cpath),
                        "language": lang,
                        "requires_live_loopback": False,
                    }

        # Level 2: 5-min Lookahead ASR
        extracted_bytes = audio_bytes
        asr_offset_sec = window_start_sec
        if extracted_bytes is None and self.audio_extractor_fn is not None:
            if cached_cues and cached_cues[-1].end_sec > window_start_sec:
                asr_offset_sec = cached_cues[-1].end_sec
            src = media_source or getattr(session, "media_path", None) or getattr(session, "stream_url", None) or media_id
            res = self.audio_extractor_fn(str(src), asr_offset_sec, window_end_sec)
            extracted_bytes = await res if asyncio.iscoroutine(res) else res

        if extracted_bytes:
            asr_cues: List[SubtitleCue] = []
            asr_source = ""
            if prefer_pc_asr and self.pc_asr_url:
                try:
                    asr_cues = await self.transcribe_chunk_pc_qwen3_asr(
                        extracted_bytes, language=lang, offset_sec=asr_offset_sec
                    )
                    if asr_cues:
                        asr_source = "pc_qwen3_asr"
                except Exception as exc:
                    logger.info("PC Qwen3-ASR unavailable, falling back to server CPU gigaam-stt: %s", exc)

            if not asr_cues and self.server_stt_url:
                try:
                    asr_cues = await self.transcribe_chunk_server_gigaam(
                        extracted_bytes, language=lang, offset_sec=asr_offset_sec
                    )
                    if asr_cues:
                        asr_source = "server_gigaam_stt"
                except Exception as exc:
                    logger.warning("Server CPU gigaam-stt failed: %s", exc)

            if asr_cues:
                merged = _merge_cues(cached_cues, asr_cues)
                formatted = format_srt(merged)
                cpath = self.save_cached_srt(m_hash, formatted)
                return {
                    "cues": merged,
                    "srt_text": formatted,
                    "source": asr_source,
                    "cache_path": str(cpath),
                    "language": lang,
                    "requires_live_loopback": False,
                }

        # Level 3: Closed/DRM site fallback marker
        return {
            "cues": cached_cues,
            "srt_text": format_srt(cached_cues) if cached_cues else "",
            "source": "level3_live",
            "cache_path": None,
            "language": lang,
            "requires_live_loopback": True,
        }


__all__ = [
    "DEFAULT_PC_ALIGNER_MODEL",
    "DEFAULT_PC_ASR_MODEL",
    "DEFAULT_PC_ASR_URL",
    "DEFAULT_SERVER_GIGAAM_URL",
    "DEFAULT_SERVER_STT_MODEL",
    "LookaheadSTT",
    "SubtitleCue",
    "compute_media_hash",
    "format_srt",
    "parse_srt",
    "split_wav_into_vad_chunks",
]
