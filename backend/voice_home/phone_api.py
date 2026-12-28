"""Android Smart Screen companion backend API, QR pairing, trusted-proxy ingress, and WS voice stream."""
from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
import hashlib
import hmac
import inspect
import ipaddress
import json
import logging
import os
from pathlib import Path
import secrets
import time
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Optional, Set, Tuple
import uuid

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field
from starlette.websockets import WebSocketState

from backend.api.deps import api_credentials_valid
from backend.perception.vision import (
    VisionDisabledError,
    VisionError,
    VisionPayloadTooLargeError,
    VisionUnavailableError,
    VisionValidationError,
    decode_validated_image_base64,
)
from backend.security.action_log import log_action
from backend.time_utils import local_now
from backend.voice.service import resolve_emotion_tag, strip_mas_tags

logger = logging.getLogger("monika.voice_home.phone")

DEFAULT_LAN_URL = "http://127.0.0.1:23334"
PAIRING_TTL_SECONDS = 120
PROTECTED_HA_DOMAINS: FrozenSet[str] = frozenset({"lock", "alarm_control_panel", "siren"})
SAFE_TILE_DOMAINS: FrozenSet[str] = frozenset({"light", "switch", "climate", "fan", "media_player", "scene", "cover"})
DEFAULT_TRUSTED_PROXY_IPS: FrozenSet[str] = frozenset({"127.0.0.1", "::1", "127.0.0.1"})
DEFAULT_VAD_THRESHOLD = 0.02
TV_ACTIVE_VAD_THRESHOLD = 0.08


# ---------------------------------------------------------------------------
# Pure-Python QR Matrix Generator (Byte mode, ECC Level L, Versions 1..15)
# ---------------------------------------------------------------------------

_QR_EC_TABLE: Dict[int, Tuple[int, int, int, int, int]] = {
    # version: (total_data_cw, ec_cw_per_block, g1_blocks, g1_data_cw, g2_blocks)
    1: (19, 7, 1, 19, 0),
    2: (34, 10, 1, 34, 0),
    3: (55, 15, 1, 55, 0),
    4: (80, 20, 1, 80, 0),
    5: (108, 26, 1, 108, 0),
    6: (136, 18, 2, 68, 0),
    7: (156, 20, 2, 78, 0),
    8: (194, 24, 2, 97, 0),
    9: (232, 30, 2, 116, 0),
    10: (274, 18, 2, 68, 2),   # 2x68 + 2x69
    11: (324, 20, 4, 81, 0),
    12: (370, 24, 2, 92, 2),   # 2x92 + 2x93
    13: (428, 26, 4, 107, 0),
    14: (461, 30, 3, 115, 1),  # 3x115 + 1x116
    15: (523, 22, 5, 87, 1),   # 5x87 + 1x88
}

_QR_ALIGN_POSITIONS: Dict[int, Tuple[int, ...]] = {
    1: (),
    2: (6, 18),
    3: (6, 22),
    4: (6, 26),
    5: (6, 30),
    6: (6, 34),
    7: (6, 22, 38),
    8: (6, 24, 42),
    9: (6, 26, 46),
    10: (6, 28, 50),
    11: (6, 30, 54),
    12: (6, 32, 58),
    13: (6, 34, 62),
    14: (6, 26, 46, 66),
    15: (6, 26, 48, 70),
}


def _gf_init() -> Tuple[List[int], List[int]]:
    exp = [0] * 512
    log = [0] * 256
    x = 1
    for i in range(255):
        exp[i] = x
        log[x] = i
        x <<= 1
        if x & 0x100:
            x ^= 0x11D
    for i in range(255, 512):
        exp[i] = exp[i - 255]
    return exp, log


_GF_EXP, _GF_LOG = _gf_init()


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_encode(data: List[int], ec_len: int) -> List[int]:
    gen = [1]
    for i in range(ec_len):
        nxt = [0] * (len(gen) + 1)
        factor = _GF_EXP[i]
        for j, coef in enumerate(gen):
            nxt[j] ^= coef
            nxt[j + 1] ^= _gf_mul(coef, factor)
        gen = nxt
    rem = list(data) + [0] * ec_len
    for i in range(len(data)):
        coef = rem[i]
        if coef != 0:
            for j in range(1, len(gen)):
                rem[i + j] ^= _gf_mul(gen[j], coef)
    return rem[len(data):]


def _bch_format(data5: int) -> int:
    d = data5 << 10
    g = 0x537
    for i in range(4, -1, -1):
        if d & (1 << (i + 10)):
            d ^= g << i
    return ((data5 << 10) | d) ^ 0x5412


def _bch_version(ver: int) -> int:
    d = ver << 12
    g = 0x1F25
    for i in range(5, -1, -1):
        if d & (1 << (i + 12)):
            d ^= g << i
    return (ver << 12) | d


def generate_qr_matrix(text: str) -> List[List[int]]:
    """Generate a standard QR Code boolean/0-1 matrix (ECC Level L, byte mode)."""
    raw = text.encode("utf-8")
    n_bytes = len(raw)

    chosen_ver = 15
    for v in range(1, 16):
        total_data_cw = _QR_EC_TABLE[v][0]
        hdr_bits = 4 + (8 if v <= 9 else 16)
        cap_bytes = (total_data_cw * 8 - hdr_bits) // 8
        if n_bytes <= cap_bytes:
            chosen_ver = v
            break

    total_data_cw, ec_cw, g1_blocks, g1_cw, g2_blocks = _QR_EC_TABLE[chosen_ver]
    hdr_bits = 4 + (8 if chosen_ver <= 9 else 16)
    max_bytes = (total_data_cw * 8 - hdr_bits) // 8
    if n_bytes > max_bytes:
        raw = raw[:max_bytes]
        n_bytes = len(raw)

    bits: List[int] = []

    def _push(val: int, width: int) -> None:
        for shift in range(width - 1, -1, -1):
            bits.append((val >> shift) & 1)

    _push(0b0100, 4)
    _push(n_bytes, 8 if chosen_ver <= 9 else 16)
    for b in raw:
        _push(b, 8)
    term = min(4, total_data_cw * 8 - len(bits))
    _push(0, term)
    while len(bits) % 8 != 0:
        bits.append(0)
    pad_bytes = [0xEC, 0x11]
    pad_idx = 0
    while len(bits) < total_data_cw * 8:
        _push(pad_bytes[pad_idx % 2], 8)
        pad_idx += 1

    data_cw = [0] * total_data_cw
    for i in range(total_data_cw):
        val = 0
        for b_idx in range(8):
            val = (val << 1) | bits[i * 8 + b_idx]
        data_cw[i] = val

    blocks_data: List[List[int]] = []
    blocks_ec: List[List[int]] = []
    pos = 0
    for _ in range(g1_blocks):
        blk = data_cw[pos:pos + g1_cw]
        pos += g1_cw
        blocks_data.append(blk)
        blocks_ec.append(_rs_encode(blk, ec_cw))
    for _ in range(g2_blocks):
        blk = data_cw[pos:pos + g1_cw + 1]
        pos += g1_cw + 1
        blocks_data.append(blk)
        blocks_ec.append(_rs_encode(blk, ec_cw))

    codewords: List[int] = []
    max_d = max(len(b) for b in blocks_data)
    for i in range(max_d):
        for b in blocks_data:
            if i < len(b):
                codewords.append(b[i])
    for i in range(ec_cw):
        for b in blocks_ec:
            codewords.append(b[i])

    size = 17 + 4 * chosen_ver
    grid: List[List[Optional[int]]] = [[None] * size for _ in range(size)]
    reserved: List[List[bool]] = [[False] * size for _ in range(size)]

    def _set_func(r: int, c: int, val: int) -> None:
        if 0 <= r < size and 0 <= c < size:
            grid[r][c] = val
            reserved[r][c] = True

    def _place_finder(top: int, left: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if not (0 <= r < size and 0 <= c < size):
                    continue
                if dr in (-1, 7) or dc in (-1, 7):
                    _set_func(r, c, 0)
                elif dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4):
                    _set_func(r, c, 1)
                else:
                    _set_func(r, c, 0)

    _place_finder(0, 0)
    _place_finder(0, size - 7)
    _place_finder(size - 7, 0)

    align_coords = _QR_ALIGN_POSITIONS.get(chosen_ver, ())
    for ar in align_coords:
        for ac in align_coords:
            if (ar <= 8 and ac <= 8) or (ar <= 8 and ac >= size - 9) or (ar >= size - 9 and ac <= 8):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    val = 1 if (abs(dr) == 2 or abs(dc) == 2 or (dr == 0 and dc == 0)) else 0
                    _set_func(ar + dr, ac + dc, val)

    for i in range(8, size - 8):
        bit = 1 if i % 2 == 0 else 0
        if not reserved[6][i]:
            _set_func(6, i, bit)
        if not reserved[i][6]:
            _set_func(i, 6, bit)

    _set_func(size - 8, 8, 1)

    for i in range(9):
        if i != 6:
            reserved[8][i] = True
            reserved[i][8] = True
    for i in range(8):
        reserved[8][size - 1 - i] = True
        reserved[size - 1 - i][8] = True

    if chosen_ver >= 7:
        vbits = _bch_version(chosen_ver)
        for i in range(18):
            bit = (vbits >> i) & 1
            r = i // 3
            c = size - 11 + (i % 3)
            _set_func(r, c, bit)
            _set_func(c, r, bit)

    stream_bits: List[int] = []
    for cw in codewords:
        for s in range(7, -1, -1):
            stream_bits.append((cw >> s) & 1)

    bit_idx = 0
    upward = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for dc in (0, -1):
                cc = col + dc
                if not reserved[r][cc]:
                    b = stream_bits[bit_idx] if bit_idx < len(stream_bits) else 0
                    bit_idx += 1
                    grid[r][cc] = b
        upward = not upward
        col -= 2

    # Evaluate mask 0..7 and pick lowest penalty (simplified N1+N3 score)
    best_mask = 0
    best_score = 10**9
    best_mat: List[List[int]] = []
    for mask in range(8):
        cand = [[0] * size for _ in range(size)]
        for r in range(size):
            for c in range(size):
                v = grid[r][c] or 0
                if not reserved[r][c]:
                    invert = False
                    if mask == 0:
                        invert = (r + c) % 2 == 0
                    elif mask == 1:
                        invert = r % 2 == 0
                    elif mask == 2:
                        invert = c % 3 == 0
                    elif mask == 3:
                        invert = (r + c) % 3 == 0
                    elif mask == 4:
                        invert = (r // 2 + c // 3) % 2 == 0
                    elif mask == 5:
                        invert = ((r * c) % 2 + (r * c) % 3) == 0
                    elif mask == 6:
                        invert = (((r * c) % 2) + ((r * c) % 3)) % 2 == 0
                    else:
                        invert = (((r + c) % 2) + ((r * c) % 3)) % 2 == 0
                    if invert:
                        v ^= 1
                cand[r][c] = v

        # Apply format bits for ECC Level L (01) + mask
        fbits = _bch_format((0b01 << 3) | mask)
        coords1 = [(8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8), (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8)]
        coords2 = [(size - 1, 8), (size - 2, 8), (size - 3, 8), (size - 4, 8), (size - 5, 8), (size - 6, 8), (size - 7, 8), (8, size - 8), (8, size - 7), (8, size - 6), (8, size - 5), (8, size - 4), (8, size - 3), (8, size - 2), (8, size - 1)]
        for i in range(15):
            bit = (fbits >> (14 - i)) & 1
            r1, c1 = coords1[i]
            r2, c2 = coords2[i]
            cand[r1][c1] = bit
            cand[r2][c2] = bit

        dark = sum(sum(row) for row in cand)
        balance_pen = abs((dark * 100 // (size * size)) - 50) * 2
        run_pen = 0
        for r in range(size):
            run = 1
            for c in range(1, size):
                if cand[r][c] == cand[r][c - 1]:
                    run += 1
                else:
                    if run >= 5:
                        run_pen += run - 2
                    run = 1
            if run >= 5:
                run_pen += run - 2
        score = balance_pen + run_pen
        if score < best_score:
            best_score = score
            best_mask = mask
            best_mat = cand

    return best_mat


# ---------------------------------------------------------------------------
# Pydantic Schemas
# ---------------------------------------------------------------------------

class PairingQRRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    lan_url: Optional[str] = Field(default=None, max_length=256)
    wan_url: Optional[str] = Field(default=None, max_length=256)


class PairingClaimRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    pair_id: str = Field(..., min_length=4, max_length=64)
    token: str = Field(..., min_length=8, max_length=256)
    device_name: str = Field(default="Android Smart Screen", min_length=1, max_length=80)


class PhoneCameraFrameRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    image_base64: Optional[str] = Field(default=None)
    image_b64: Optional[str] = Field(default=None)
    hint: Optional[str] = Field(default=None, max_length=200)
    consent_epoch: Optional[int] = Field(default=None, ge=0)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _parse_proxy_networks(items: Optional[Iterable[str]]) -> Tuple[Set[str], List[ipaddress._BaseNetwork]]:
    exact_hosts: Set[str] = set()
    networks: List[ipaddress._BaseNetwork] = []
    for raw in items or ():
        s = str(raw or "").strip()
        if not s:
            continue
        if "/" in s:
            try:
                networks.append(ipaddress.ip_network(s, strict=False))
                continue
            except ValueError:
                pass
        try:
            ip_obj = ipaddress.ip_address(s)
            exact_hosts.add(str(ip_obj))
        except ValueError:
            exact_hosts.add(s.lower())
    return exact_hosts, networks


_LAN_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


def _is_private_or_loopback_ip(host: str) -> bool:
    clean = (host or "").strip()
    if not clean:
        return False
    if clean.lower() in ("localhost",):
        return True
    try:
        addr = ipaddress.ip_address(clean)
        if getattr(addr, "ipv4_mapped", None) is not None:
            addr = addr.ipv4_mapped
        return any(addr in net for net in _LAN_NETWORKS)
    except ValueError:
        return False


def _extract_forwarded_client_ip(headers: Dict[str, str]) -> Optional[str]:
    xff = (headers.get("x-forwarded-for") or "").strip()
    if xff:
        first = xff.split(",")[0].strip()
        if first:
            return first
    xri = (headers.get("x-real-ip") or "").strip()
    if xri:
        return xri
    return None


def _normalize_headers(headers: Any) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if headers is None:
        return out
    items = headers.items() if hasattr(headers, "items") else ()
    for k, v in items:
        lk = str(k).strip().lower()
        val = str(v).strip()
        if lk in out and out[lk]:
            out[lk] = f"{out[lk]}, {val}"
        else:
            out[lk] = val
    return out


# ---------------------------------------------------------------------------
# PhoneCompanionService
# ---------------------------------------------------------------------------

class PhoneCompanionService:
    """
    Backend orchestrator for the Flutter Android Smart Screen companion:
    - Single-use QR pairing (TTL=120s) + persistent paired device registry + 1-click revoke
    - Fail-closed trusted-proxy WAN detection (`X-Monika-Ingress: wan`, anti-spoofing)
    - Strict HA `protected_domains` (`lock`, `alarm_control_panel`, `siren`) blocking in desk/locked/WAN
    - WS `/api/voice/phone-stream` with text, audio_chunk VAD/echo-guard, barge-in cancellation, TTS whisper
    - 1-frame RAM-only camera proxy to `VisionAnalyzer` (0 disk writes)
    - `first_android_screen` milestone hook
    """

    def __init__(
        self,
        *,
        state_file: Optional[str | Path] = None,
        lan_url: Optional[str] = None,
        wan_url: Optional[str] = None,
        pairing_ttl_seconds: int = PAIRING_TTL_SECONDS,
        trusted_proxy_ips: Optional[Iterable[str]] = None,
        trusted_ingress_header: str = "X-Monika-Proxy-Secret",
        trusted_proxy_secret: Optional[str] = None,
        agent_provider: Optional[Callable[[], Any]] = None,
        voice_provider: Optional[Callable[[], Any]] = None,
        vision_provider: Optional[Callable[[], Any]] = None,
        smarthome_provider: Optional[Callable[[], Any]] = None,
        scenarios_provider: Optional[Callable[[], Any]] = None,
        watch_together_provider: Optional[Callable[[], Any]] = None,
        privacy_provider: Optional[Callable[[], Any]] = None,
        milestone_provider: Optional[Callable[[], Any]] = None,
        weather_provider: Optional[Callable[[], Any]] = None,
        perception_provider: Optional[Callable[[], Any]] = None,
        subwave_provider: Optional[Callable[[], Any]] = None,
        game_card_provider: Optional[Callable[[], Any]] = None,
        now_epoch_fn: Optional[Callable[[], float]] = None,
        now_dt_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self._state_file = Path(state_file) if state_file else None
        self.lan_url = (lan_url or os.getenv("MONIKA_PHONE_LAN_URL") or DEFAULT_LAN_URL).strip().rstrip("/")
        self.wan_url = (wan_url or os.getenv("MONIKA_PHONE_WAN_URL") or os.getenv("MONIKA_PUBLIC_BASE_URL") or "").strip().rstrip("/") or None
        self.pairing_ttl_seconds = max(15, min(600, int(pairing_ttl_seconds)))

        env_proxies = [x.strip() for x in os.getenv("MONIKA_TRUSTED_PROXY_IPS", "").split(",") if x.strip()]
        proxy_source = list(trusted_proxy_ips) if trusted_proxy_ips is not None else (env_proxies or list(DEFAULT_TRUSTED_PROXY_IPS))
        self._trusted_hosts, self._trusted_nets = _parse_proxy_networks(proxy_source)
        self.trusted_ingress_header = (trusted_ingress_header or "X-Monika-Proxy-Secret").strip().lower()
        self._trusted_proxy_secret = (
            trusted_proxy_secret
            if trusted_proxy_secret is not None
            else os.getenv("MONIKA_INGRESS_PROXY_SECRET", "")
        ).strip()

        self.agent_provider = agent_provider
        self.voice_provider = voice_provider
        self.vision_provider = vision_provider
        self.smarthome_provider = smarthome_provider
        self.scenarios_provider = scenarios_provider
        self.watch_together_provider = watch_together_provider
        self.privacy_provider = privacy_provider
        self.milestone_provider = milestone_provider
        self.weather_provider = weather_provider
        self.perception_provider = perception_provider
        self.subwave_provider = subwave_provider
        self.game_card_provider = game_card_provider

        self._now_epoch_fn = now_epoch_fn or time.time
        self._now_dt_fn = now_dt_fn or local_now

        self._pending_pairings: Dict[str, Dict[str, Any]] = {}
        self._devices: Dict[str, Dict[str, Any]] = {}
        self._active_ws: Dict[str, Set[WebSocket]] = {}
        self._active_ws_tasks: Set[asyncio.Task] = set()
        self._milestone_fired: bool = False

        if self._state_file is not None:
            self._load_state()

    # --- Persistence ---------------------------------------------------

    def _load_state(self) -> None:
        if self._state_file is None or not self._state_file.is_file():
            return
        try:
            raw = json.loads(self._state_file.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            devs = raw.get("devices")
            if isinstance(devs, dict):
                for did, rec in devs.items():
                    if isinstance(rec, dict) and rec.get("token_hash"):
                        self._devices[str(did)] = dict(rec)
            self._milestone_fired = bool(raw.get("milestone_fired", False))
        except Exception as exc:
            logger.warning("Failed to load phone companion state %s: %s", self._state_file, exc)

    def _save_state(self) -> None:
        if self._state_file is None:
            return
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "devices": self._devices,
                "milestone_fired": self._milestone_fired,
            }
            tmp = self._state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._state_file)
        except Exception as exc:
            logger.warning("Failed to save phone companion state %s: %s", self._state_file, exc)

    # --- Dependency resolution -----------------------------------------

    def _get(self, provider: Optional[Callable[[], Any]]) -> Any:
        if provider is None:
            return None
        return provider() if callable(provider) else provider

    # --- Milestone Hook (`first_android_screen`) -----------------------

    async def _maybe_record_milestone(self, trigger: str, *, device_id: str = "", extra: Optional[Dict[str, Any]] = None) -> Optional[str]:
        me = self._get(self.milestone_provider)
        if me is None or not hasattr(me, "record_capability_success"):
            return None
        try:
            meta = {"trigger": trigger, "device_id": device_id}
            if extra:
                meta.update(extra)
            res = await me.record_capability_success(
                "first_android_screen",
                channel="android_screen",
                context_meta=meta,
            )
            self._milestone_fired = True
            self._save_state()
            return str(res)
        except Exception as exc:
            logger.debug("first_android_screen milestone skipped: %s", exc)
            return None

    # --- QR Pairing & Devices ------------------------------------------

    def _prune_pairings(self) -> None:
        now = float(self._now_epoch_fn())
        expired = [pid for pid, rec in self._pending_pairings.items() if now > float(rec.get("expires_at_epoch") or 0.0)]
        for pid in expired:
            self._pending_pairings.pop(pid, None)

    def create_pairing_qr(
        self,
        *,
        lan_url: Optional[str] = None,
        wan_url: Optional[str] = None,
    ) -> Dict[str, Any]:
        self._prune_pairings()
        now_epoch = float(self._now_epoch_fn())
        expires_epoch = now_epoch + self.pairing_ttl_seconds
        expires_iso = datetime.fromtimestamp(expires_epoch, tz=timezone.utc).isoformat()

        pair_id = f"pair_{uuid.uuid4().hex[:12]}"
        token = secrets.token_urlsafe(24)
        eff_lan = (lan_url or self.lan_url).strip().rstrip("/")
        eff_wan = (wan_url.strip().rstrip("/") if isinstance(wan_url, str) and wan_url.strip() else self.wan_url)

        self._pending_pairings[pair_id] = {
            "pair_id": pair_id,
            "token_hash": _hash_token(token),
            "lan_url": eff_lan,
            "wan_url": eff_wan,
            "created_at_epoch": now_epoch,
            "expires_at_epoch": expires_epoch,
            "expires_at": expires_iso,
        }

        qr_payload: Dict[str, Any] = {
            "v": 1,
            "pair_id": pair_id,
            "token": token,
            "lan_url": eff_lan,
            "wan_url": eff_wan,
            "expires_at": expires_iso,
        }
        qr_matrix = generate_qr_matrix(json.dumps(qr_payload, ensure_ascii=False, separators=(",", ":")))

        log_action(
            "phone",
            "phone.pairing.qr_created",
            actor="player",
            details={"pair_id": pair_id, "ttl_seconds": self.pairing_ttl_seconds, "has_wan": bool(eff_wan)},
        )

        return {
            "pair_id": pair_id,
            "token": token,
            "lan_url": eff_lan,
            "wan_url": eff_wan,
            "expires_at": expires_iso,
            "expires_in_seconds": self.pairing_ttl_seconds,
            "qr_payload": qr_payload,
            "qr_matrix": qr_matrix,
        }

    async def claim_pairing(self, *, pair_id: str, token: str, device_name: str = "Android Smart Screen") -> Dict[str, Any]:
        pid = (pair_id or "").strip()
        tok = (token or "").strip()
        clean_name = (device_name or "Android Smart Screen").strip()[:80] or "Android Smart Screen"

        rec = self._pending_pairings.get(pid)
        if rec is None:
            log_action("phone", "phone.pairing.claim_denied", status="denied", actor="unknown", details={"pair_id": pid, "reason": "not_found"})
            raise HTTPException(status_code=401, detail="Pairing session not found or already used")

        now_epoch = float(self._now_epoch_fn())
        if now_epoch > float(rec.get("expires_at_epoch") or 0.0):
            self._pending_pairings.pop(pid, None)
            log_action("phone", "phone.pairing.claim_expired", status="denied", actor="unknown", details={"pair_id": pid})
            raise HTTPException(status_code=410, detail="Pairing QR code has expired (TTL 120s)")

        if not hmac.compare_digest(_hash_token(tok), str(rec["token_hash"])):
            log_action("phone", "phone.pairing.claim_denied", status="denied", actor="unknown", details={"pair_id": pid, "reason": "bad_token"})
            raise HTTPException(status_code=401, detail="Invalid pairing token")

        # Single-use: consume immediately
        self._pending_pairings.pop(pid, None)

        device_id = f"phone_{uuid.uuid4().hex[:12]}"
        device_token = secrets.token_urlsafe(32)
        created_at = datetime.fromtimestamp(now_epoch, tz=timezone.utc).isoformat()

        self._devices[device_id] = {
            "device_id": device_id,
            "device_name": clean_name,
            "token_hash": _hash_token(device_token),
            "created_at": created_at,
            "last_seen_at": created_at,
            "last_ingress": "unknown",
            "revoked": False,
        }
        self._save_state()

        log_action(
            "phone",
            "phone.pairing.claimed",
            actor="phone",
            details={"device_id": device_id, "device_name": clean_name},
        )
        await self._maybe_record_milestone("pairing_claim", device_id=device_id, extra={"device_name": clean_name})

        return {
            "device_id": device_id,
            "device_token": device_token,
            "device_name": clean_name,
            "created_at": created_at,
        }

    def list_devices(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for did, rec in self._devices.items():
            if rec.get("revoked"):
                continue
            out.append({
                "device_id": did,
                "device_name": rec.get("device_name", did),
                "created_at": rec.get("created_at"),
                "last_seen_at": rec.get("last_seen_at"),
                "last_ingress": rec.get("last_ingress", "unknown"),
                "active": True,
            })
        out.sort(key=lambda d: str(d.get("created_at") or ""), reverse=True)
        return out

    def is_device_active(self, device_id: str) -> bool:
        did = (device_id or "").strip()
        rec = self._devices.get(did)
        return rec is not None and not bool(rec.get("revoked"))

    def register_ws(self, device_id: str, ws: WebSocket) -> None:
        self._active_ws.setdefault(device_id, set()).add(ws)

    def unregister_ws(self, device_id: str, ws: WebSocket) -> None:
        conns = self._active_ws.get(device_id)
        if conns is not None:
            conns.discard(ws)
            if not conns:
                self._active_ws.pop(device_id, None)

    async def close_device_websockets(self, device_id: str, code: int = 1008) -> int:
        conns = list(self._active_ws.pop(device_id, set()))
        closed = 0
        for ws in conns:
            try:
                await ws.close(code=code)
                closed += 1
            except Exception:
                pass
        return closed

    def revoke_device(self, device_id: str) -> bool:
        did = (device_id or "").strip()
        rec = self._devices.get(did)
        if rec is None or rec.get("revoked"):
            return False
        rec["revoked"] = True
        rec["revoked_at"] = datetime.fromtimestamp(float(self._now_epoch_fn()), tz=timezone.utc).isoformat()
        self._save_state()
        log_action("phone", "phone.device.revoked", actor="player", details={"device_id": did})
        try:
            loop = asyncio.get_running_loop()
            if self._active_ws.get(did):
                loop.create_task(self.close_device_websockets(did, code=1008))
        except RuntimeError:
            pass
        return True

    def authenticate_device_token(self, token: Optional[str]) -> Optional[Dict[str, Any]]:
        clean = (token or "").strip()
        if not clean:
            return None
        cand_hash = _hash_token(clean)
        for did, rec in self._devices.items():
            if rec.get("revoked"):
                continue
            stored_hash = str(rec.get("token_hash") or "")
            if stored_hash and hmac.compare_digest(cand_hash, stored_hash):
                return {"device_id": did, "device_name": rec.get("device_name", did)}
        return None

    def extract_bearer_or_query_token(
        self,
        authorization: Optional[str],
        query_token: Optional[str] = None,
    ) -> Optional[str]:
        if authorization and authorization.strip().lower().startswith("bearer "):
            val = authorization.strip()[7:].strip()
            if val:
                return val
        if query_token and query_token.strip():
            return query_token.strip()
        return None

    def authorize_device_or_api(
        self,
        *,
        authorization: Optional[str],
        cookie_token: Optional[str] = None,
        query_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        tok = self.extract_bearer_or_query_token(authorization, query_token)
        if tok:
            dev = self.authenticate_device_token(tok)
            if dev is not None:
                return {"ok": True, "kind": "device", **dev}

        expected_api = os.getenv("MONIKA_API_TOKEN", "").strip()
        if expected_api:
            if api_credentials_valid(authorization, cookie_token, query_token):
                return {"ok": True, "kind": "api_token", "device_id": "dashboard"}
            raise HTTPException(status_code=401, detail="Invalid device_token or API token")

        # Even if MONIKA_API_TOKEN is unset (dev mode), reject explicitly supplied bad/revoked tokens.
        if tok is not None:
            raise HTTPException(status_code=401, detail="Invalid or revoked device_token")
        return {"ok": True, "kind": "local_open", "device_id": "local"}

    # --- Trusted Proxy WAN Detection (Anti-Spoofing) -------------------

    def is_trusted_proxy(self, client_host: Optional[str], headers: Any = None) -> bool:
        norm_headers = headers if isinstance(headers, dict) else _normalize_headers(headers)
        host = (client_host or "").strip()

        ip_trusted = False
        if host:
            low_host = host.lower()
            if low_host in self._trusted_hosts:
                ip_trusted = True
            else:
                try:
                    addr = ipaddress.ip_address(host)
                    if str(addr) in self._trusted_hosts or any(addr in net for net in self._trusted_nets):
                        ip_trusted = True
                except ValueError:
                    ip_trusted = False

        if self._trusted_proxy_secret:
            supplied_secret = norm_headers.get(self.trusted_ingress_header, "")
            secret_ok = bool(supplied_secret) and hmac.compare_digest(supplied_secret, self._trusted_proxy_secret)
            # If secret is configured, require secret AND (if host is an IP, must be trusted or testclient)
            if not secret_ok:
                return False
            if host and host.lower() != "testclient":
                return ip_trusted
            return True

        return ip_trusted

    def resolve_ingress(self, headers: Any, client_host: Optional[str]) -> Dict[str, Any]:
        """
        Determine `lan` vs `wan` strictly without trusting spoofed client headers.

        Rules:
        - `X-Monika-Ingress: wan` from a trusted proxy -> `wan` (trusted=True).
        - Untrusted caller sending `X-Monika-Ingress: lan` -> header ignored, fails closed to `wan`.
        - Untrusted caller sending `X-Monika-Ingress: wan` -> header ignored (`spoofed_header_ignored=True`),
          ingress falls back to actual network hop check.
        - Multi-value header containing `wan` (e.g. `wan, lan`) -> `wan` wins.
        - Any public `client_host` or public `X-Forwarded-For` / `X-Real-IP` -> `wan`.
        """
        norm = _normalize_headers(headers)
        raw_ingress = norm.get("x-monika-ingress", "").strip().lower()
        ingress_tokens = [part.strip() for part in raw_ingress.split(",") if part.strip()]
        trusted = self.is_trusted_proxy(client_host, norm)

        fwd_ip = _extract_forwarded_client_ip(norm)
        fwd_is_public = bool(fwd_ip and not _is_private_or_loopback_ip(fwd_ip))
        peer_is_private = _is_private_or_loopback_ip(client_host or "")
        peer_is_testclient = (client_host or "").strip().lower() == "testclient"

        if trusted:
            if "wan" in ingress_tokens:
                return {"ingress_mode": "wan", "trusted_proxy": True, "spoofed_header_ignored": False, "reason": "trusted_proxy_wan"}
            if fwd_is_public:
                return {"ingress_mode": "wan", "trusted_proxy": True, "spoofed_header_ignored": ("lan" in ingress_tokens), "reason": "trusted_proxy_public_xff"}
            if "lan" in ingress_tokens:
                return {"ingress_mode": "lan", "trusted_proxy": True, "spoofed_header_ignored": False, "reason": "trusted_proxy_lan"}
            return {
                "ingress_mode": "lan" if (peer_is_private or peer_is_testclient) else "wan",
                "trusted_proxy": True,
                "spoofed_header_ignored": False,
                "reason": "trusted_proxy_network",
            }

        # Untrusted caller: NEVER trust X-Monika-Ingress!
        if raw_ingress:
            log_action(
                "phone",
                "phone.ingress.spoofed_header_ignored",
                status="denied",
                actor="unknown",
                details={"client_host": client_host or "unknown", "header_val": raw_ingress[:64]},
            )
            if "lan" in ingress_tokens or fwd_is_public or not (peer_is_private or peer_is_testclient):
                return {
                    "ingress_mode": "wan",
                    "trusted_proxy": False,
                    "spoofed_header_ignored": True,
                    "reason": "untrusted_spoofed_ingress_fail_closed_wan",
                }
            # Untrusted LAN client sent `X-Monika-Ingress: wan` -> ignore spoofed header, use real peer hop
            return {
                "ingress_mode": "lan" if (peer_is_private or peer_is_testclient) else "wan",
                "trusted_proxy": False,
                "spoofed_header_ignored": True,
                "reason": "untrusted_header_ignored",
            }

        if fwd_is_public or (not peer_is_private and not peer_is_testclient):
            return {"ingress_mode": "wan", "trusted_proxy": False, "spoofed_header_ignored": False, "reason": "public_network_wan"}

        return {"ingress_mode": "lan", "trusted_proxy": False, "spoofed_header_ignored": False, "reason": "direct_lan"}

    # --- HA Protected Domains & Command Execution -----------------------

    def _protected_domains(self) -> Set[str]:
        domains = set(PROTECTED_HA_DOMAINS)
        sh = self._get(self.smarthome_provider)
        acl = getattr(sh, "acl", None) if sh is not None else None
        if acl is not None and getattr(acl, "protected_domains", None):
            domains.update(str(d).strip().lower() for d in acl.protected_domains if str(d).strip())
        return domains

    async def execute_ha_command(
        self,
        *,
        entity_id: str,
        action: str,
        params: Optional[Dict[str, Any]] = None,
        ingress_mode: str = "lan",
        desk_mode: bool = True,
        screen_locked: bool = False,
        device_id: str = "",
    ) -> Dict[str, Any]:
        eid = (entity_id or "").strip().lower()
        act = (action or "").strip().lower()
        domain = eid.split(".", 1)[0] if "." in eid else ""
        if not eid or not domain or not act:
            return {"ok": False, "blocked": False, "error": "entity_id and action are required"}

        protected = self._protected_domains()
        is_protected = domain in protected
        if is_protected and (desk_mode or screen_locked or ingress_mode == "wan"):
            reasons = []
            if desk_mode:
                reasons.append("desk_mode")
            if screen_locked:
                reasons.append("screen_locked")
            if ingress_mode == "wan":
                reasons.append("wan")
            reason_code = "protected_domain_blocked:" + "+".join(reasons)
            log_action(
                "phone",
                "phone.ha_command.blocked",
                status="denied",
                actor=device_id or "phone",
                details={"entity_id": eid, "domain": domain, "action": act, "reason": reason_code},
            )
            return {
                "ok": False,
                "blocked": True,
                "entity_id": eid,
                "domain": domain,
                "action": act,
                "reason": reason_code,
                "error": f"Команда к защищённому домену '{domain}' запрещена ({', '.join(reasons)}).",
            }

        sh = self._get(self.smarthome_provider)
        if sh is None or (hasattr(sh, "is_configured") and not sh.is_configured()):
            return {"ok": False, "blocked": False, "entity_id": eid, "error": "SmartHomeService is not configured"}

        try:
            res = await sh.call_service(eid, act, params=params or {})
            log_action(
                "phone",
                "phone.ha_command.ok",
                actor=device_id or "phone",
                details={"entity_id": eid, "action": act, "ingress_mode": ingress_mode},
            )
            return {"ok": True, "blocked": False, "entity_id": eid, "action": act, "result": res}
        except Exception as exc:
            return {"ok": False, "blocked": False, "entity_id": eid, "action": act, "error": str(exc)}

    # --- 1-Frame RAM-Only Camera Proxy ---------------------------------

    async def analyze_camera_frame(
        self,
        *,
        image_base64: str,
        hint: Optional[str] = None,
        consent_epoch: Optional[int] = None,
        device_id: str = "",
    ) -> Dict[str, Any]:
        va = self._get(self.vision_provider)
        if va is None:
            raise VisionUnavailableError("Vision analyzer is not initialized")

        # Validate in RAM before anything else
        raw_bytes, detected_mime = decode_validated_image_base64(
            image_base64,
            max_bytes=int(getattr(va, "max_bytes", 2_000_000)),
        )

        # Enforce 0 disk writes without mutating shared VisionAnalyzer.save_frames
        try:
            try:
                result = await va.analyze_bytes(
                    raw_bytes,
                    hint=hint,
                    consent_epoch=consent_epoch,
                    save_frame=False,
                )
            except TypeError:
                result = await va.analyze_bytes(
                    raw_bytes,
                    hint=hint,
                    consent_epoch=consent_epoch,
                )
        finally:
            del raw_bytes

        log_action(
            "phone",
            "phone.camera_frame.analyzed",
            actor=device_id or "phone",
            details={"mime_type": detected_mime, "model": result.get("model"), "ram_only": True},
        )
        return {
            "accepted": True,
            "ok": True,
            "summary": result["summary"],
            "updated_at": result["updated_at"],
            "mime_type": result["mime_type"],
            "provider": result["provider"],
            "model": result["model"],
            "fallback_used": result.get("fallback_used", False),
            "ram_only": True,
            "saved_frame": None,
        }

    # --- Quiet Hours, Status & Sub-Views -------------------------------

    def is_quiet_hours(self) -> bool:
        sc = self._get(self.scenarios_provider)
        if sc is not None and hasattr(sc, "is_quiet_hours"):
            try:
                return bool(sc.is_quiet_hours())
            except Exception:
                pass
        cur = self._now_dt_fn()
        return cur.hour >= 23 or cur.hour < 7

    def is_guest_mode(self) -> bool:
        priv = self._get(self.privacy_provider)
        if priv is not None and bool(getattr(priv, "guest_mode", False)):
            return True
        sc = self._get(self.scenarios_provider)
        if sc is not None and hasattr(sc, "is_guest_mode"):
            try:
                return bool(sc.is_guest_mode())
            except Exception:
                pass
        return False

    def _cinema_view_snapshot(self) -> Optional[Dict[str, Any]]:
        wt = self._get(self.watch_together_provider)
        if wt is None:
            return None
        try:
            st = wt.get_state() if hasattr(wt, "get_state") else {}
            if not isinstance(st, dict) or not st.get("active"):
                return None
            sess = st.get("session") or {}
            return {
                "active": True,
                "title": sess.get("title"),
                "media_type": sess.get("media_type"),
                "preset": st.get("preset"),
                "mood": st.get("mood"),
                "position_seconds": sess.get("position_seconds", 0.0),
                "duration_seconds": sess.get("duration_seconds", 0.0),
                "is_paused": bool(sess.get("is_paused", False)),
                "last_remark": st.get("last_remark"),
            }
        except Exception:
            return None

    def _game_card_snapshot(self) -> Optional[Dict[str, Any]]:
        gp = self._get(self.game_card_provider)
        if isinstance(gp, dict) and gp:
            return dict(gp)
        perc = self._get(self.perception_provider)
        if perc is not None and hasattr(perc, "latest"):
            try:
                latest = perc.latest() or {}
                if isinstance(latest, dict) and latest.get("kind") == "game":
                    return {
                        "active": True,
                        "game_title": latest.get("title") or latest.get("process") or "Game",
                        "process": latest.get("process"),
                        "hp": latest.get("hp"),
                        "moodlet": latest.get("moodlet"),
                        "stop_command": "!стой",
                    }
            except Exception:
                pass
        return None

    def _subwave_snapshot(self) -> Dict[str, Any]:
        sw = self._get(self.subwave_provider)
        if isinstance(sw, dict):
            return dict(sw)
        return {"available": False, "playing": False, "title": None, "station": "SubWave Radio"}

    async def _weather_snapshot(self) -> Dict[str, Any]:
        ws = self._get(self.weather_provider)
        if ws is None:
            return {"available": False, "temperature_c": None, "condition": None}
        try:
            if hasattr(ws, "get_cached_status") and callable(ws.get_cached_status):
                res = ws.get_cached_status()
                if inspect.isawaitable(res):
                    res = await res
                if isinstance(res, dict):
                    return {"available": True, **res}
            if hasattr(ws, "_cache_get") and callable(ws._cache_get):
                cached = await ws._cache_get("weather168:москва", allow_stale=True)
                if isinstance(cached, dict):
                    return {
                        "available": True,
                        "city": cached.get("city", "Москва"),
                        "temperature_c": cached.get("temperature_c"),
                        "feels_like_c": cached.get("feels_like_c"),
                        "condition": cached.get("condition"),
                    }
        except Exception:
            pass
        return {"available": False, "temperature_c": None, "condition": None}

    def _ha_tiles_snapshot(self, *, limit: int = 12) -> List[Dict[str, Any]]:
        sh = self._get(self.smarthome_provider)
        if sh is None or not hasattr(sh, "list_devices"):
            return []
        protected = self._protected_domains()
        try:
            devices = sh.list_devices(include_denied=False)
        except Exception:
            return []
        tiles: List[Dict[str, Any]] = []
        for dev in devices:
            eid = str(dev.get("entity_id") or "").lower()
            dom = str(dev.get("domain") or (eid.split(".", 1)[0] if "." in eid else "")).lower()
            if not eid or dom in protected or dom == "camera":
                continue
            if dom not in SAFE_TILE_DOMAINS:
                continue
            tiles.append({
                "entity_id": eid,
                "domain": dom,
                "name": dev.get("name") or eid,
                "state": dev.get("state"),
                "controllable": bool(dev.get("controllable", True)),
            })
            if len(tiles) >= limit:
                break
        return tiles

    async def get_status_snapshot(self, *, ingress_mode: str = "lan") -> Dict[str, Any]:
        now_dt = self._now_dt_fn()
        quiet = self.is_quiet_hours()
        guest = self.is_guest_mode()
        cinema = self._cinema_view_snapshot()
        game_card = self._game_card_snapshot()
        sc = self._get(self.scenarios_provider)
        good_night = bool(getattr(sc, "good_night_active", False)) if sc is not None else False
        oled_night_dim = bool(quiet or good_night)

        return {
            "clock": {
                "time": now_dt.strftime("%H:%M"),
                "date": now_dt.strftime("%Y-%m-%d"),
                "weekday": now_dt.strftime("%A"),
                "iso": now_dt.isoformat(),
            },
            "weather": await self._weather_snapshot(),
            "ha_tiles": self._ha_tiles_snapshot(),
            "subwave": self._subwave_snapshot(),
            "cinema_view": cinema,
            "game_card": game_card,
            "oled_night_dim": oled_night_dim,
            "guest_mode": guest,
            "quiet_hours": quiet,
            "ingress_mode": ingress_mode,
            "protected_domains_blocked": True,
        }

    # --- Reply & TTS helper for WS stream ------------------------------

    async def build_reply_payload(
        self,
        *,
        user_text: str,
        speech_id: str,
        tv_active: bool = False,
        tts_enabled: bool = True,
        device_id: str = "",
        ingress_mode: str = "lan",
        desk_mode: bool = True,
        screen_locked: bool = False,
    ) -> Dict[str, Any]:
        agent = self._get(self.agent_provider)
        vs = self._get(self.voice_provider)

        quiet = self.is_quiet_hours()
        tts_style = "whisper" if quiet else "normal"

        reply_text = ""
        emotion = "smile"
        expression = "1eua"

        if agent is not None and hasattr(agent, "handle_message"):
            res = await agent.handle_message(
                message=user_text,
                location="android_screen",
                context={
                    "channel": "android_screen",
                    "device_id": device_id,
                    "ingress_mode": ingress_mode,
                    "desk_mode": desk_mode,
                    "screen_locked": screen_locked,
                    "tv_active": tv_active,
                    "quiet_hours": quiet,
                },
            )
            if isinstance(res, dict):
                reply_text = str(res.get("response") or res.get("reply") or "").strip()
                expression = str(res.get("expression") or "1eua")
                raw_em = str(res.get("emotion") or "")
                sprite_map = getattr(vs, "sprite_emotion_map", None) if vs is not None else None
                norm_em, _ = resolve_emotion_tag(
                    emotion=raw_em or expression or "smile",
                    text=reply_text,
                    sprite_map=sprite_map,
                )
                emotion = norm_em
        else:
            reply_text = "Я на связи!"

        if quiet and emotion == "smile":
            emotion = "whisper"

        audio_b64: Optional[str] = None
        audio_mime: Optional[str] = None
        if tts_enabled and vs is not None and reply_text and not getattr(vs, "silent_mode", False):
            try:
                clean = strip_mas_tags(reply_text)
                if clean and hasattr(vs, "synthesize_with_meta"):
                    meta = await vs.synthesize_with_meta(
                        clean,
                        emotion="whisper" if quiet else emotion,
                        style="whisper" if quiet else None,
                    )
                    raw_audio = meta.get("audio")
                    if raw_audio:
                        audio_b64 = base64.b64encode(raw_audio).decode("ascii")
                        audio_mime = "audio/wav"
            except Exception as exc:
                logger.debug("Phone TTS synthesis skipped: %s", exc)

        payload: Dict[str, Any] = {
            "type": "reply",
            "speech_id": speech_id,
            "text": reply_text,
            "emotion": emotion,
            "expression": expression,
            "tts_style": tts_style,
            "audio_b64": audio_b64,
            "audio_mime": audio_mime,
            "cinema_view": self._cinema_view_snapshot(),
            "game_card": self._game_card_snapshot(),
        }
        return payload

    def summary_status(self) -> Dict[str, Any]:
        devices = self.list_devices()
        return {
            "available": True,
            "lan_url": self.lan_url,
            "wan_url": self.wan_url,
            "pairing_ttl_seconds": self.pairing_ttl_seconds,
            "devices_count": len(devices),
            "devices": devices,
            "quiet_hours": self.is_quiet_hours(),
            "guest_mode": self.is_guest_mode(),
        }

    async def close(self) -> None:
        tasks = list(self._active_ws_tasks)
        self._active_ws_tasks.clear()
        for t in tasks:
            if not t.done():
                t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for did in list(self._active_ws.keys()):
            await self.close_device_websockets(did, code=1001)


# ---------------------------------------------------------------------------
# WebSocket Session Handler
# ---------------------------------------------------------------------------

class _PhoneStreamSession:
    def __init__(self, ws: WebSocket, service: PhoneCompanionService, device: Dict[str, Any], ingress_info: Dict[str, Any]) -> None:
        self.ws = ws
        self.service = service
        self.device = device
        self.ingress_info = ingress_info
        self.ingress_mode: str = str(ingress_info.get("ingress_mode") or "wan")
        self.desk_mode: bool = True
        self.screen_locked: bool = False
        self.tv_active: bool = False
        self.active_speech_id: str = uuid.uuid4().hex[:12]
        self._turn_task: Optional[asyncio.Task] = None
        self._send_lock = asyncio.Lock()
        self._audio_buf = bytearray()
        self._audio_filename = "mic.wav"

    async def send_json(self, payload: Dict[str, Any]) -> None:
        async with self._send_lock:
            await self.ws.send_text(json.dumps(payload, ensure_ascii=False))

    def effective_vad_threshold(self) -> float:
        wt = self.service._get(self.service.watch_together_provider)
        wt_on = bool(getattr(wt, "active_session", None) is not None) if wt is not None else False
        return TV_ACTIVE_VAD_THRESHOLD if (self.tv_active or wt_on) else DEFAULT_VAD_THRESHOLD

    async def cancel_active_turn(self, reason: str = "barge_in") -> str:
        old_id = self.active_speech_id
        self.active_speech_id = uuid.uuid4().hex[:12]
        task = self._turn_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        self._turn_task = None
        await self.send_json({
            "type": "barge_in_ack",
            "cancelled": True,
            "reason": reason,
            "cancelled_speech_id": old_id,
            "speech_id": self.active_speech_id,
            "state": "LISTENING",
        })
        return self.active_speech_id

    def _start_turn(self, user_text: str, *, tts_enabled: bool = True) -> None:
        speech_id = self.active_speech_id

        async def _runner() -> None:
            try:
                reply = await self.service.build_reply_payload(
                    user_text=user_text,
                    speech_id=speech_id,
                    tv_active=self.tv_active,
                    tts_enabled=tts_enabled,
                    device_id=self.device["device_id"],
                    ingress_mode=self.ingress_mode,
                    desk_mode=self.desk_mode,
                    screen_locked=self.screen_locked,
                )
                if speech_id != self.active_speech_id:
                    return
                await self.send_json(reply)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Phone stream turn error: %s", exc)
                if speech_id == self.active_speech_id:
                    await self.send_json({"type": "error", "detail": str(exc), "speech_id": speech_id})

        task = asyncio.create_task(_runner())
        self._turn_task = task
        self.service._active_ws_tasks.add(task)
        task.add_done_callback(self.service._active_ws_tasks.discard)

    async def handle_frame(self, msg: Dict[str, Any]) -> None:
        mtype = str(msg.get("type") or "").strip().lower()

        if mtype == "ping":
            await self.send_json({"type": "pong", "ingress_mode": self.ingress_mode})
            return

        if mtype == "barge_in":
            await self.cancel_active_turn(reason=str(msg.get("reason") or "user_barge_in"))
            return

        if mtype == "tv_active":
            self.tv_active = bool(msg.get("active", True))
            await self.send_json({
                "type": "tv_active_ack",
                "tv_active": self.tv_active,
                "vad_threshold": self.effective_vad_threshold(),
            })
            return

        if mtype == "mode":
            if "desk_mode" in msg and msg["desk_mode"] is not None:
                self.desk_mode = bool(msg["desk_mode"])
            if "screen_locked" in msg and msg["screen_locked"] is not None:
                self.screen_locked = bool(msg["screen_locked"])
            await self.send_json({
                "type": "mode_ack",
                "desk_mode": self.desk_mode,
                "screen_locked": self.screen_locked,
                "ingress_mode": self.ingress_mode,
            })
            return

        if mtype == "text":
            user_text = str(msg.get("text") or "").strip()
            if not user_text:
                await self.send_json({"type": "error", "detail": "Empty text frame"})
                return
            if self._turn_task is not None and not self._turn_task.done():
                await self.cancel_active_turn(reason="new_text_turn")
            self._start_turn(user_text, tts_enabled=bool(msg.get("tts", True)))
            return

        if mtype == "audio_chunk":
            rms = msg.get("rms")
            threshold = self.effective_vad_threshold()
            if rms is not None:
                try:
                    if float(rms) < threshold and not msg.get("is_final"):
                        await self.send_json({
                            "type": "vad_suppressed",
                            "rms": float(rms),
                            "threshold": threshold,
                            "tv_active": self.tv_active,
                        })
                        return
                except (TypeError, ValueError):
                    pass

            if msg.get("is_speech") and self._turn_task is not None and not self._turn_task.done():
                await self.cancel_active_turn(reason="vad_barge_in")

            raw_b64 = msg.get("audio_b64") or msg.get("audio_base64") or ""
            if raw_b64:
                try:
                    chunk = base64.b64decode(str(raw_b64), validate=True)
                except Exception:
                    await self.send_json({"type": "error", "detail": "Invalid base64 audio_chunk"})
                    return
                if len(self._audio_buf) + len(chunk) > 10_000_000:
                    self._audio_buf.clear()
                    await self.send_json({"type": "error", "detail": "Audio buffer limit exceeded"})
                    return
                self._audio_buf.extend(chunk)
            if msg.get("filename"):
                self._audio_filename = str(msg["filename"])

            if not bool(msg.get("is_final", False)):
                await self.send_json({"type": "audio_ack", "buffered_bytes": len(self._audio_buf), "vad_threshold": threshold})
                return

            audio_bytes = bytes(self._audio_buf)
            self._audio_buf.clear()
            if not audio_bytes:
                await self.send_json({"type": "error", "detail": "Empty audio buffer on is_final"})
                return

            vs = self.service._get(self.service.voice_provider)
            if vs is None or not hasattr(vs, "transcribe"):
                await self.send_json({"type": "error", "detail": "VoiceService STT unavailable"})
                return
            try:
                stt_res = await vs.transcribe(audio_bytes, filename=self._audio_filename, language=str(msg.get("language") or "ru"))
            except Exception as exc:
                await self.send_json({"type": "error", "detail": f"STT failed: {exc}"})
                return

            transcript = str((stt_res or {}).get("text") or "").strip()
            await self.send_json({"type": "transcript", "text": transcript})
            if transcript:
                self._start_turn(transcript, tts_enabled=bool(msg.get("tts", True)))
            return

        if mtype == "ha_command":
            desk_val = self.desk_mode if msg.get("desk_mode") is None else bool(msg["desk_mode"])
            locked_val = self.screen_locked if msg.get("screen_locked") is None else bool(msg["screen_locked"])
            action_val = str(msg.get("action") or msg.get("service") or "").strip()
            raw_params = msg.get("params") if msg.get("params") is not None else msg.get("data")
            params_val = raw_params if isinstance(raw_params, dict) else None
            # Never allow client payload to downgrade server-verified WAN ingress
            res = await self.service.execute_ha_command(
                entity_id=str(msg.get("entity_id") or ""),
                action=action_val,
                params=params_val,
                ingress_mode=self.ingress_mode,
                desk_mode=desk_val,
                screen_locked=locked_val,
                device_id=self.device["device_id"],
            )
            await self.send_json({"type": "ha_result", **res})
            return

        if mtype == "camera_frame":
            b64 = str(msg.get("image_base64") or msg.get("image_b64") or "").strip()
            try:
                res = await self.service.analyze_camera_frame(
                    image_base64=b64,
                    hint=msg.get("hint"),
                    consent_epoch=msg.get("consent_epoch"),
                    device_id=self.device["device_id"],
                )
                await self.send_json({"type": "camera_result", **res})
            except VisionError as exc:
                await self.send_json({"type": "camera_result", "ok": False, "accepted": False, "error": str(exc)})
            return

        await self.send_json({"type": "error", "detail": f"Unsupported message type: {mtype}"})


# ---------------------------------------------------------------------------
# FastAPI Router
# ---------------------------------------------------------------------------

def _require_api_auth(request: Request) -> None:
    if not api_credentials_valid(
        request.headers.get("authorization"),
        request.cookies.get("monika_api_token"),
        None,
    ):
        raise HTTPException(status_code=401, detail="Unauthorized")


def phone_router(service_provider: Callable[[], Optional[PhoneCompanionService]]) -> APIRouter:
    """Create FastAPI router for Android Smart Screen pairing, device management, camera proxy, status & WS stream."""
    router = APIRouter(tags=["phone_companion"])

    def _req_service() -> PhoneCompanionService:
        svc = service_provider()
        if svc is None:
            raise HTTPException(status_code=503, detail="PhoneCompanionService is not initialized")
        return svc

    @router.post("/api/phone/pairing/qr", dependencies=[Depends(_require_api_auth)])
    async def create_phone_pairing_qr(req: Optional[PairingQRRequest] = None):
        svc = _req_service()
        return svc.create_pairing_qr(
            lan_url=req.lan_url if req else None,
            wan_url=req.wan_url if req else None,
        )

    @router.post("/api/phone/pairing/claim")
    async def claim_phone_pairing(req: PairingClaimRequest):
        svc = _req_service()
        return await svc.claim_pairing(
            pair_id=req.pair_id,
            token=req.token,
            device_name=req.device_name,
        )

    @router.get("/api/phone/devices", dependencies=[Depends(_require_api_auth)])
    async def list_phone_devices():
        svc = _req_service()
        devices = svc.list_devices()
        return {"status": "ok", "count": len(devices), "devices": devices}

    @router.delete("/api/phone/devices/{device_id}", dependencies=[Depends(_require_api_auth)])
    async def revoke_phone_device(device_id: str):
        svc = _req_service()
        revoked = svc.revoke_device(device_id)
        if not revoked:
            raise HTTPException(status_code=404, detail="Device not found")
        await svc.close_device_websockets(device_id, code=1008)
        return {"status": "ok", "revoked": True, "device_id": device_id}

    @router.post("/api/phone/camera-frame")
    async def phone_camera_frame(
        req: PhoneCameraFrameRequest,
        request: Request,
        authorization: Optional[str] = Header(default=None),
        monika_api_token: Optional[str] = Cookie(default=None),
    ):
        svc = _req_service()
        auth = svc.authorize_device_or_api(
            authorization=authorization,
            cookie_token=monika_api_token,
            query_token=request.query_params.get("token"),
        )
        b64 = (req.image_base64 or req.image_b64 or "").strip()
        try:
            return await svc.analyze_camera_frame(
                image_base64=b64,
                hint=req.hint,
                consent_epoch=req.consent_epoch,
                device_id=str(auth.get("device_id") or "phone"),
            )
        except VisionDisabledError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except VisionPayloadTooLargeError as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        except VisionValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except VisionUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @router.get("/api/phone/status")
    async def get_phone_status(
        request: Request,
        authorization: Optional[str] = Header(default=None),
        monika_api_token: Optional[str] = Cookie(default=None),
    ):
        svc = _req_service()
        svc.authorize_device_or_api(
            authorization=authorization,
            cookie_token=monika_api_token,
            query_token=request.query_params.get("token"),
        )
        client_host = request.client.host if request.client else None
        ingress = svc.resolve_ingress(request.headers, client_host)
        return await svc.get_status_snapshot(ingress_mode=ingress["ingress_mode"])

    @router.websocket("/api/voice/phone-stream")
    async def ws_phone_stream(ws: WebSocket):
        svc = service_provider()
        if svc is None:
            await ws.close(code=1013)
            return

        token = svc.extract_bearer_or_query_token(
            ws.headers.get("authorization"),
            ws.query_params.get("token"),
        )
        device = svc.authenticate_device_token(token)
        if device is None:
            log_action("phone", "phone.ws.auth_denied", status="denied", actor="unknown")
            await ws.close(code=1008)
            return

        client_host = ws.client.host if ws.client else None
        ingress_info = svc.resolve_ingress(ws.headers, client_host)
        dev_rec = svc._devices.get(device["device_id"])
        if dev_rec is not None:
            dev_rec["last_ingress"] = ingress_info["ingress_mode"]
            dev_rec["last_seen_at"] = datetime.fromtimestamp(float(svc._now_epoch_fn()), tz=timezone.utc).isoformat()
            svc._save_state()

        await ws.accept()
        svc.register_ws(device["device_id"], ws)
        await svc._maybe_record_milestone("ws_connect", device_id=device["device_id"], extra={"ingress_mode": ingress_info["ingress_mode"]})

        session = _PhoneStreamSession(ws, svc, device, ingress_info)
        await session.send_json({
            "type": "ready",
            "device_id": device["device_id"],
            "device_name": device["device_name"],
            "ingress_mode": ingress_info["ingress_mode"],
            "trusted_proxy": ingress_info["trusted_proxy"],
            "spoofed_header_ignored": ingress_info["spoofed_header_ignored"],
            "desk_mode": session.desk_mode,
            "quiet_hours": svc.is_quiet_hours(),
            "guest_mode": svc.is_guest_mode(),
            "tts_style": "whisper" if svc.is_quiet_hours() else "normal",
            "speech_id": session.active_speech_id,
        })

        try:
            while True:
                if not svc.is_device_active(device["device_id"]):
                    if getattr(ws, "application_state", None) == WebSocketState.CONNECTED:
                        try:
                            await ws.close(code=1008)
                        except Exception:
                            pass
                    break
                raw = await ws.receive_text()
                if not svc.is_device_active(device["device_id"]):
                    if getattr(ws, "application_state", None) == WebSocketState.CONNECTED:
                        try:
                            await ws.close(code=1008)
                        except Exception:
                            pass
                    break
                try:
                    msg = json.loads(raw)
                except ValueError:
                    await session.send_json({"type": "error", "detail": "Invalid JSON message"})
                    continue
                if not isinstance(msg, dict):
                    await session.send_json({"type": "error", "detail": "JSON payload must be an object"})
                    continue
                await session.handle_frame(msg)
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            svc.unregister_ws(device["device_id"], ws)
            if session._turn_task is not None and not session._turn_task.done():
                session._turn_task.cancel()

    return router


__all__ = [
    "DEFAULT_LAN_URL",
    "PAIRING_TTL_SECONDS",
    "PROTECTED_HA_DOMAINS",
    "PhoneCompanionService",
    "generate_qr_matrix",
    "phone_router",
]
