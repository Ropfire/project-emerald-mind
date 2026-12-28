"""Stdlib-only 3-layer SecretRedactor & Shannon-entropy SelfAuditScanner (fail-closed)."""
from __future__ import annotations

import ipaddress
import json
import math
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

STRUCTURAL_SENSITIVE_MARKERS = (
    "token",
    "key",
    "secret",
    "password",
    "passwd",
    "auth",
    "cookie",
    "credential",
    "webhook",
    "chat_id",
    "user_id",
    "city",
    "geolocation",
    "latitude",
    "longitude",
    "pm_flags",
    "mas_save_snapshot",
    "calibration_vector",
    "neutral_vector",
    "smile_vector",
    "baseline_vector",
    "neutral_offset",
    "smile_offset",
    "baseline_offset",
    "biometric",
    "face_embedding",
    "face_vector",
    "face_landmarks",
    "landmark_vector",
    "blendshapes",
    "webcam_frame",
    "raw_frame",
    "image_base64",
    "frame_base64",
    "photo_base64",
)
_MAS_PM_RAW_RE = re.compile(r"\b_mas_pm_[A-Za-z0-9_]+\b")
_SEGMENT_SENSITIVE_RE = re.compile(r"(?:^|[_\-.])(lat|lon|latitude|longitude|chat_id|user_id)(?:$|[_\-.]|\d)", re.IGNORECASE)
_BIOMETRIC_TEXT_RE = re.compile(
    r'((?:calibration_vector|neutral_vector|smile_vector|baseline_vector|neutral_offset|smile_offset|'
    r'baseline_offset|face_landmarks|landmark_vector|face_embedding|face_vector|blendshapes|biometric_[a-z0-9_]*)'
    r'"?\s*[:=]\s*)(\[[^\]]*\]|\{[^}]*\}|[^\s,;]+)',
    re.IGNORECASE,
)

_PEM_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.IGNORECASE,
)
_PEM_HEADER_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:\\n|\r?\n)?[A-Za-z0-9+/=\s\\]{16,}",
    re.IGNORECASE,
)
_ENV_SECRET_RE = re.compile(
    r"\b((?:MONIKA_API_TOKEN|MONIKA_TELEMETRY_TOKEN|CLIPROXY_API_KEY|KINETIC_API_KEY|"
    r"OPENROUTER_API_KEY|HA_TOKEN|MONIKA_HA_TOKEN|MONIKA_TELEGRAM_TOKEN|"
    r"SALUTE_SPEECH_AUTH_KEY|TAVILY_API_KEY|OPENAI_API_KEY|ANTHROPIC_API_KEY|"
    r"API_KEY|SECRET_KEY|ACCESS_TOKEN|REFRESH_TOKEN|"
    r"[A-Z0-9_]*?(?:PASSWORD|PASSWD|SECRET|API_KEY|ACCESS_TOKEN|AUTH_TOKEN|PRIVATE_KEY))"
    r"\s*[:=]\s*)(['\"]?)([^\s'\",;}{]+)\2",
    re.IGNORECASE,
)
_SK_KEY_RE = re.compile(r"\bsk-(?:proj-|or-v1-|ant-api\d+-)?[A-Za-z0-9_-]{16,}\b")
_PROVIDER_KEY_RE = re.compile(
    r"\b(?:AIza[0-9A-Za-z_-]{20,}|AKIA[0-9A-Z]{16}|xox[baprs]-[0-9A-Za-z-]{10,}|"
    r"sk_(?:live|test)_[0-9A-Za-z]{16,}|tvly-[0-9A-Za-z_-]{16,}|"
    r"hf_[A-Za-z0-9_-]{10,}|glpat-[A-Za-z0-9_-]{10,}|npm_[A-Za-z0-9_-]{10,})\b"
)
_BANK_CARD_RE = re.compile(r"(?<![\dA-Fa-f-])([23456]\d{3}(?:[ -]?\d{4}){2,3}(?:[ -]?\d{1,4})?)(?![\dA-Fa-f-])")
_GH_TOKEN_RE = re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{12,}\b")
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9\-._~+/=]{8,}", re.IGNORECASE)
_TG_BOT_TOKEN_RE = re.compile(r"\b\d{8,11}:[A-Za-z0-9_-]{30,}\b")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_HEADER_SECRET_RE = re.compile(r"(?im)\b((?:Authorization|Cookie|Set-Cookie|X-Api-Key)\s*:\s*)(.+)$")
_URL_CRED_RE = re.compile(
    r"((?:https?|socks5h?|ftp|rtsps?|wss?|postgresql|mysql|redis)://)([^/\s:@]+(?::[^/\s@]+)?)@",
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_WIN_USER_PATH_RE = re.compile(r"([A-Za-z]:\\+Users\\+)([^\\/\r\n\"'<>|]+)", re.IGNORECASE)
_WIN_USER_FWD_RE = re.compile(r"([A-Za-z]:/+Users/+)([^\\/\r\n\"'<>|]+)", re.IGNORECASE)
_LINUX_HOME_RE = re.compile(r"(/home/)([^/\r\n\"'<>|\s]+)")
_IPV4_RE = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
_IPV6_RE = re.compile(
    r"(?<![0-9A-Fa-f:])(?:"
    r"(?:[0-9A-Fa-f]{1,4}:){7}[0-9A-Fa-f]{1,4}"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,7}:"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,6}:[0-9A-Fa-f]{1,4}"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,5}(?::[0-9A-Fa-f]{1,4}){1,2}"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,4}(?::[0-9A-Fa-f]{1,4}){1,3}"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,3}(?::[0-9A-Fa-f]{1,4}){1,4}"
    r"|(?:[0-9A-Fa-f]{1,4}:){1,2}(?::[0-9A-Fa-f]{1,4}){1,5}"
    r"|[0-9A-Fa-f]{1,4}:(?:(?::[0-9A-Fa-f]{1,4}){1,6})"
    r"|:(?:(?::[0-9A-Fa-f]{1,4}){1,7}|:)"
    r")(?![0-9A-Fa-f:])"
)
_DATA_URI_RE = re.compile(r"data:[a-z0-9.+/-]+;base64,[A-Za-z0-9+/=\s]{24,}", re.IGNORECASE)

_TOKEN_CANDIDATE_RE = re.compile(r"[A-Za-z0-9_+/=-]{20,}")
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_ALREADY_REDACTED_RE = re.compile(r"^<?REDACTED(?:_STRICT)?>?$")


def _looks_like_bank_card(candidate: str) -> bool:
    digits = re.sub(r"[ -]", "", candidate)
    if not (13 <= len(digits) <= 19) or not digits.isdigit():
        return False
    # Formatted 4-digit card groups with explicit separator (e.g. 4111-2222-3333-4444)
    has_group_sep = bool(re.fullmatch(r"\d{4}(?:[ -]\d{4}){2,3}(?:[ -]\d{1,4})?", candidate))
    # Luhn check for contiguous or separated numbers
    total = 0
    alt = False
    for ch in reversed(digits):
        n = ord(ch) - 48
        if alt:
            n *= 2
            if n > 9:
                n -= 9
        total += n
        alt = not alt
    return (total % 10 == 0) or has_group_sep


def shannon_entropy(text: str) -> float:
    if not text:
        return 0.0
    length = float(len(text))
    counts: Dict[str, int] = {}
    for ch in text:
        counts[ch] = counts.get(ch, 0) + 1
    entropy = 0.0
    for cnt in counts.values():
        p = cnt / length
        entropy -= p * math.log2(p)
    return entropy


_LOCAL_NETS = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("127.0.0.0/8"),
    ipaddress.IPv4Network("169.254.0.0/16"),
    ipaddress.IPv4Network("0.0.0.0/8"),
)
_DOC_TEST_NETS = (
    ipaddress.IPv4Network("192.0.2.0/24"),
    ipaddress.IPv4Network("198.51.100.0/24"),
    ipaddress.IPv4Network("203.0.113.0/24"),
)


def _is_public_ipv4(ip_str: str) -> bool:
    try:
        ip = ipaddress.IPv4Address(ip_str)
    except ValueError:
        return False
    if ip.is_multicast or any(ip in net for net in _LOCAL_NETS):
        return False
    return bool(ip.is_global or any(ip in net for net in _DOC_TEST_NETS))


def _is_public_ipv6(ip_str: str) -> bool:
    if ":" not in ip_str:
        return False
    try:
        ip = ipaddress.IPv6Address(ip_str)
    except ValueError:
        return False
    if ip.is_multicast or ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_site_local:
        return False
    return bool(ip.is_global)


def _is_sensitive_key(key: str) -> bool:
    low = key.lower()
    if low == "tokens" or low.endswith("_tokens"):
        return False
    if _SEGMENT_SENSITIVE_RE.search(low):
        return True
    return any(marker in low for marker in STRUCTURAL_SENSITIVE_MARKERS)


class SecretRedactor:
    """
    3-level fail-closed redaction pipeline:
      1. Structural dictionary/JSON redaction
      2. Regex cascade (keys, tokens, JWT, paths, public IPs, emails, URL creds, dynamic PII)
      3. Shannon-entropy SelfAuditScanner -> [REDACTED_STRICT]
    """

    def __init__(
        self,
        *,
        extra_pii: Optional[Iterable[str]] = None,
        entropy_threshold: float = 4.65,
        min_entropy_len: int = 20,
    ) -> None:
        self.entropy_threshold = float(entropy_threshold)
        self.min_entropy_len = max(16, int(min_entropy_len))
        self.extra_pii: List[str] = []
        for item in extra_pii or []:
            clean = str(item or "").strip()
            if len(clean) >= 3 and clean not in self.extra_pii:
                self.extra_pii.append(clean)
        # Longer strings first so substrings do not partially shadow longer phrases
        self.extra_pii.sort(key=len, reverse=True)

    def redact_structure(self, value: Any, _depth: int = 0) -> Tuple[Any, int]:
        if _depth > 8:
            return "<depth-limit>", 0
        if value is None or isinstance(value, (bool, int, float)):
            return value, 0
        if isinstance(value, bytes):
            return f"<bytes:{len(value)}>", 1
        if isinstance(value, str):
            return self.redact_text(value)
        if isinstance(value, dict):
            out: Dict[str, Any] = {}
            total = 0
            for k, v in value.items():
                ks = str(k)
                if _is_sensitive_key(ks) and not isinstance(v, bool):
                    if v is not None and v != "" and v != [] and v != {}:
                        out[ks] = "<REDACTED>"
                        total += 1
                    else:
                        out[ks] = v
                else:
                    clean_v, cnt = self.redact_structure(v, _depth + 1)
                    out[ks] = clean_v
                    total += cnt
            return out, total
        if isinstance(value, (list, tuple)):
            items = []
            total = 0
            for it in value:
                clean_it, cnt = self.redact_structure(it, _depth + 1)
                items.append(clean_it)
                total += cnt
            return items, total
        return self.redact_text(str(value))

    def redact_text(self, text: str) -> Tuple[str, int]:
        if not text:
            return "", 0
        count = 0
        out = str(text)

        def _sub(pattern: re.Pattern, repl: Any) -> None:
            nonlocal out, count
            out, n = pattern.subn(repl, out)
            count += n

        _sub(_DATA_URI_RE, "<REDACTED_BASE64>")
        _sub(_PEM_KEY_RE, "<REDACTED_PEM_KEY>")
        _sub(_PEM_HEADER_RE, "<REDACTED_PEM_KEY>")
        _sub(_ENV_SECRET_RE, r"\1\2<REDACTED>\2")
        _sub(_JWT_RE, "<REDACTED_JWT>")
        _sub(_TG_BOT_TOKEN_RE, "<REDACTED_TG_TOKEN>")
        _sub(_SK_KEY_RE, "<REDACTED_API_KEY>")
        _sub(_PROVIDER_KEY_RE, "<REDACTED_API_KEY>")
        _sub(_GH_TOKEN_RE, "<REDACTED_GH_TOKEN>")
        _sub(_BEARER_RE, r"\1<REDACTED>")
        _sub(_HEADER_SECRET_RE, r"\1<REDACTED>")
        _sub(_URL_CRED_RE, r"\1<REDACTED>@")

        def _card_repl(match: re.Match) -> str:
            nonlocal count
            val = match.group(1)
            if _looks_like_bank_card(val):
                count += 1
                return "<REDACTED_CARD>"
            return val

        out = _BANK_CARD_RE.sub(_card_repl, out)
        _sub(_EMAIL_RE, "<EMAIL>")
        _sub(_WIN_USER_PATH_RE, r"\1<USER>")
        _sub(_WIN_USER_FWD_RE, r"\1<USER>")
        _sub(_LINUX_HOME_RE, r"\1<USER>")
        _sub(_MAS_PM_RAW_RE, "<REDACTED_MAS_PM>")
        _sub(_BIOMETRIC_TEXT_RE, r"\1<REDACTED_BIOMETRIC>")

        def _ip_repl(match: re.Match) -> str:
            nonlocal count
            ip_val = match.group(0)
            if _is_public_ipv4(ip_val):
                count += 1
                return "<PUBLIC_IP>"
            return ip_val

        out = _IPV4_RE.sub(_ip_repl, out)

        def _ipv6_repl(match: re.Match) -> str:
            nonlocal count
            ip_val = match.group(0)
            if _is_public_ipv6(ip_val):
                count += 1
                return "<PUBLIC_IP>"
            return ip_val

        out = _IPV6_RE.sub(_ipv6_repl, out)

        for pii in self.extra_pii:
            pat = re.compile(re.escape(pii), re.IGNORECASE)
            out, n = pat.subn("<PII>", out)
            count += n

        return out, count

    def self_audit_text(self, text: str, *, allow_sha256: bool = False) -> Tuple[str, int]:
        """Fail-closed Shannon entropy audit for unknown high-entropy secrets."""
        if not text:
            return "", 0
        strict_count = 0

        def _audit_token(match: re.Match) -> str:
            nonlocal strict_count
            tok = match.group(0)
            if len(tok) < self.min_entropy_len:
                return tok
            if _ALREADY_REDACTED_RE.match(tok) or _UUID_RE.match(tok):
                return tok
            if allow_sha256 and _HEX64_RE.match(tok):
                return tok
            # Ignore pure lowercase snake_case identifiers / Python module names
            if tok.islower() and ("_" in tok) and not any(ch.isdigit() for ch in tok):
                return tok
            # Must contain character class diversity (upper+lower or digits+letters) to look like a secret
            has_digit = any(ch.isdigit() for ch in tok)
            has_alpha = any(ch.isalpha() for ch in tok)
            if not (has_digit and has_alpha):
                return tok
            if shannon_entropy(tok) >= self.entropy_threshold:
                strict_count += 1
                return "[REDACTED_STRICT]"
            return tok

        audited = _TOKEN_CANDIDATE_RE.sub(_audit_token, text)
        return audited, strict_count

    def sanitize_file_text(self, filename: str, content: str) -> Tuple[str, int]:
        allow_sha = filename.endswith("submods_integrity.json") or filename.endswith("summary.md")
        step1, c1 = self.redact_text(content)
        step2, c2 = self.self_audit_text(step1, allow_sha256=allow_sha)
        return step2, c1 + c2

    def sanitize_json_payload(self, filename: str, payload: Any) -> Tuple[str, int]:
        clean_obj, c1 = self.redact_structure(payload)
        raw_json = json.dumps(clean_obj, ensure_ascii=False, indent=2)
        allow_sha = filename.endswith("submods_integrity.json")
        audited, c2 = self.self_audit_text(raw_json, allow_sha256=allow_sha)
        return audited, c1 + c2
