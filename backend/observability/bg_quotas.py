"""Split daily background token quotas (5.0M/day) with untouchable night_dream reserve (BUG-04)."""
from __future__ import annotations

import json
import logging
import math
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Union

logger = logging.getLogger("monika.observability.bg_quotas")

DEFAULT_DAILY_TOTAL_TOKENS = 5_000_000
DEFAULT_MIN_NIGHT_DREAM_RESERVE = 50_000

PROTECTED_BUCKETS = frozenset({"night_dream"})

DEFAULT_BUCKET_SHARES: Dict[str, float] = {
    "consolidation": 0.35,
    "inner_thoughts": 0.15,
    "idle_loop": 0.10,
    "night_dream": 0.10,
    "condenser": 0.15,
    "proactive": 0.15,
}

BUCKET_ALIASES: Dict[str, str] = {
    "graphiti": "consolidation",
    "memory": "consolidation",
    "compaction": "condenser",
    "idle": "idle_loop",
    "recipes": "idle_loop",
    "recipe": "idle_loop",
    "dream": "night_dream",
    "dreams": "night_dream",
    "night_dreams": "night_dream",
}


class QuotaResult(str, Enum):
    """Outcome of a background token quota request (never raises on exhaustion)."""

    ALLOWED = "allowed"
    SKIPPED = "skipped"


@dataclass(frozen=True)
class QuotaDecision:
    """Detailed outcome returned by BackgroundQuotaManager.consume()."""

    allowed: bool
    result: QuotaResult
    bucket: str
    requested_tokens: int
    remaining_tokens: int
    reason: str = ""


def _default_now() -> datetime:
    try:
        from backend.time_utils import local_now

        return local_now()
    except Exception:
        return datetime.now(timezone.utc)


def _normalize_bucket(bucket: str) -> str:
    raw = str(bucket or "").strip().lower()
    return BUCKET_ALIASES.get(raw, raw)


class BackgroundQuotaManager:
    """
    Per-subsystem daily background token budget manager (default 5.0M tokens/day).

    Invariants:
    - Each subsystem gets its own configurable bucket share.
    - Exhaustion returns False / QuotaResult.SKIPPED and NEVER raises BackgroundBudgetExceeded.
    - The night_dream reserve is untouchable: no other bucket (even if shares sum > 1.0)
      can consume into night_dream's reserved capacity.
    """

    def __init__(
        self,
        daily_total: int = DEFAULT_DAILY_TOTAL_TOKENS,
        bucket_shares: Optional[Dict[str, float]] = None,
        *,
        state_path: Optional[Union[str, Path]] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
        min_night_dream_reserve: int = DEFAULT_MIN_NIGHT_DREAM_RESERVE,
        reset_hour_local: int = 0,
    ) -> None:
        self._lock = threading.RLock()
        self._now_fn = now_fn or _default_now
        self._state_path = Path(state_path).resolve() if state_path is not None else None
        self._min_night_dream_reserve = max(1, int(min_night_dream_reserve))
        hour = int(reset_hour_local)
        if hour < 0 or hour > 23:
            raise ValueError(f"reset_hour_local must be in 0..23, got {reset_hour_local!r}")
        self._reset_hour_local = hour

        self.daily_total: int = self._validate_daily_total(daily_total)
        raw_shares = dict(DEFAULT_BUCKET_SHARES) if bucket_shares is None else dict(bucket_shares)
        self.bucket_shares: Dict[str, float] = self._sanitize_shares(raw_shares)

        self._day: str = self._today_str()
        self._used: Dict[str, int] = {k: 0 for k in self.bucket_shares}
        self._skipped: Dict[str, int] = {k: 0 for k in self.bucket_shares}
        self._last_result: QuotaResult = QuotaResult.ALLOWED

        if self._state_path is not None and self._state_path.is_file():
            self._load_state_locked()

    @staticmethod
    def _validate_daily_total(value: int) -> int:
        val = int(value)
        if val < 1000:
            raise ValueError("daily_total must be at least 1000 tokens")
        return val

    def _min_dream_share(self) -> float:
        floor_tokens = min(self._min_night_dream_reserve, self.daily_total)
        return min(1.0, floor_tokens / max(1, self.daily_total))

    def _sanitize_shares(self, shares: Dict[str, float]) -> Dict[str, float]:
        cleaned: Dict[str, float] = {}
        for key, raw_val in shares.items():
            name = _normalize_bucket(key)
            if not name:
                continue
            val = float(raw_val)
            if not math.isfinite(val) or val < 0.0 or val > 1.0:
                raise ValueError(f"Invalid quota share for bucket {name!r}: {raw_val!r}")
            cleaned[name] = val

        min_dream = self._min_dream_share()
        if "night_dream" not in cleaned:
            cleaned["night_dream"] = max(DEFAULT_BUCKET_SHARES["night_dream"], min_dream)
        elif cleaned["night_dream"] < min_dream:
            cleaned["night_dream"] = min_dream
        return cleaned

    def _today_str(self) -> str:
        now = self._now_fn()
        if self._reset_hour_local > 0:
            now = now - timedelta(hours=self._reset_hour_local)
        return now.strftime("%Y-%m-%d")

    def _roll_day_if_needed_locked(self) -> None:
        today = self._today_str()
        if self._day != today:
            self._day = today
            self._used = {k: 0 for k in self.bucket_shares}
            self._skipped = {k: 0 for k in self.bucket_shares}
            self._last_result = QuotaResult.ALLOWED

    def _bucket_limit_locked(self, bucket: str) -> int:
        share = self.bucket_shares.get(bucket, 0.0)
        limit = int(round(self.daily_total * share))
        if bucket in PROTECTED_BUCKETS:
            floor_tokens = min(self._min_night_dream_reserve, self.daily_total)
            return max(limit, floor_tokens)
        return max(0, limit)

    def _protected_reserve_total_locked(self) -> int:
        return sum(self._bucket_limit_locked(b) for b in PROTECTED_BUCKETS if b in self.bucket_shares)

    def _non_protected_used_locked(self) -> int:
        return sum(v for k, v in self._used.items() if k not in PROTECTED_BUCKETS)

    def _available_for_bucket_locked(self, bucket: str) -> int:
        if bucket not in self.bucket_shares:
            return 0
        bucket_cap = self._bucket_limit_locked(bucket)
        bucket_used = self._used.get(bucket, 0)
        bucket_rem = max(0, bucket_cap - bucket_used)
        if bucket in PROTECTED_BUCKETS:
            total_used = sum(self._used.values())
            global_rem = max(0, self.daily_total - total_used)
            return min(bucket_rem, global_rem)

        # Non-protected buckets can NEVER encroach on the protected night_dream reserve.
        non_protected_pool = max(0, self.daily_total - self._protected_reserve_total_locked())
        pool_rem = max(0, non_protected_pool - self._non_protected_used_locked())
        return min(bucket_rem, pool_rem)

    def can_consume(self, bucket: str, tokens: int) -> bool:
        """Read-only check whether a bucket has enough unreserved quota for tokens."""
        req = int(tokens)
        if req < 0:
            raise ValueError("tokens must be non-negative")
        if req == 0:
            return True
        norm = _normalize_bucket(bucket)
        with self._lock:
            self._roll_day_if_needed_locked()
            return self._available_for_bucket_locked(norm) >= req

    def consume(self, bucket: str, tokens: int) -> QuotaDecision:
        """Attempt to consume tokens from bucket; returns QuotaDecision(SKIPPED) on exhaustion."""
        req = int(tokens)
        if req < 0:
            raise ValueError("tokens must be non-negative")
        norm = _normalize_bucket(bucket)

        with self._lock:
            self._roll_day_if_needed_locked()
            if norm not in self.bucket_shares:
                self._skipped[norm] = self._skipped.get(norm, 0) + 1
                self._last_result = QuotaResult.SKIPPED
                logger.info("Background quota skipped unknown bucket %r (%d tokens)", norm, req)
                return QuotaDecision(
                    allowed=False,
                    result=QuotaResult.SKIPPED,
                    bucket=norm,
                    requested_tokens=req,
                    remaining_tokens=0,
                    reason="unknown_bucket",
                )

            available = self._available_for_bucket_locked(norm)
            if req == 0:
                self._last_result = QuotaResult.ALLOWED
                return QuotaDecision(
                    allowed=True,
                    result=QuotaResult.ALLOWED,
                    bucket=norm,
                    requested_tokens=0,
                    remaining_tokens=available,
                )

            if req > available:
                self._skipped[norm] = self._skipped.get(norm, 0) + 1
                self._last_result = QuotaResult.SKIPPED
                reason = "bucket_quota_exhausted"
                if norm not in PROTECTED_BUCKETS:
                    bucket_rem = max(0, self._bucket_limit_locked(norm) - self._used.get(norm, 0))
                    if req <= bucket_rem:
                        reason = "night_dream_reserve_protected"
                logger.info(
                    "Background quota skipped bucket=%s requested=%d available=%d reason=%s",
                    norm,
                    req,
                    available,
                    reason,
                )
                return QuotaDecision(
                    allowed=False,
                    result=QuotaResult.SKIPPED,
                    bucket=norm,
                    requested_tokens=req,
                    remaining_tokens=available,
                    reason=reason,
                )

            self._used[norm] = self._used.get(norm, 0) + req
            self._last_result = QuotaResult.ALLOWED
            remaining = self._available_for_bucket_locked(norm)
            if self._state_path is not None:
                self._save_state_locked()
            return QuotaDecision(
                allowed=True,
                result=QuotaResult.ALLOWED,
                bucket=norm,
                requested_tokens=req,
                remaining_tokens=remaining,
            )

    def try_consume(self, bucket: str, tokens: int) -> bool:
        """Consume tokens if quota allows; returns False (skipped) instead of raising."""
        return self.consume(bucket, tokens).allowed

    def update_quotas(
        self,
        *,
        daily_total: Optional[int] = None,
        bucket_shares: Optional[Dict[str, float]] = None,
    ) -> Dict[str, Any]:
        """Update daily total and/or per-bucket shares while keeping night_dream reserve protected."""
        with self._lock:
            self._roll_day_if_needed_locked()
            if daily_total is not None:
                self.daily_total = self._validate_daily_total(daily_total)
            if bucket_shares is not None:
                merged = dict(self.bucket_shares)
                for k, v in bucket_shares.items():
                    norm = _normalize_bucket(k)
                    if norm:
                        merged[norm] = float(v)
                self.bucket_shares = self._sanitize_shares(merged)
            else:
                self.bucket_shares = self._sanitize_shares(self.bucket_shares)

            for name in self.bucket_shares:
                self._used.setdefault(name, 0)
                self._skipped.setdefault(name, 0)

            if self._state_path is not None:
                self._save_state_locked()
            return self.status()

    def reset_day(self) -> Dict[str, Any]:
        """Reset today's consumed and skipped counters."""
        with self._lock:
            self._day = self._today_str()
            self._used = {k: 0 for k in self.bucket_shares}
            self._skipped = {k: 0 for k in self.bucket_shares}
            self._last_result = QuotaResult.ALLOWED
            if self._state_path is not None:
                self._save_state_locked()
            return self.status()

    def status(self) -> Dict[str, Any]:
        """Return full per-bucket status snapshot for Dashboard CalibrationPage and telemetry."""
        with self._lock:
            self._roll_day_if_needed_locked()
            total_used = sum(self._used.values())
            dream_limit = self._bucket_limit_locked("night_dream")
            dream_used = self._used.get("night_dream", 0)
            buckets_info: Dict[str, Dict[str, Any]] = {}
            for name, share in self.bucket_shares.items():
                limit = self._bucket_limit_locked(name)
                used = self._used.get(name, 0)
                avail = self._available_for_bucket_locked(name)
                buckets_info[name] = {
                    "share": round(share, 4),
                    "limit": limit,
                    "used": used,
                    "remaining": avail,
                    "pct": round((used / max(1, limit)) * 100.0, 1),
                    "skipped_count": self._skipped.get(name, 0),
                    "protected": name in PROTECTED_BUCKETS,
                }
            return {
                "day": self._day,
                "reset_hour_local": self._reset_hour_local,
                "daily_total": self.daily_total,
                "total_used": total_used,
                "total_remaining": max(0, self.daily_total - total_used),
                "protected_reserve_bucket": "night_dream",
                "night_dream_reserve_tokens": dream_limit,
                "night_dream_remaining_tokens": max(0, dream_limit - dream_used),
                "last_result": self._last_result.value,
                "buckets": buckets_info,
            }

    def _save_state_locked(self) -> None:
        if self._state_path is None:
            return
        payload = {
            "day": self._day,
            "daily_total": self.daily_total,
            "bucket_shares": self.bucket_shares,
            "used": self._used,
            "skipped": self._skipped,
        }
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix(self._state_path.suffix + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._state_path)
        except Exception as exc:
            logger.warning("Failed to persist background quota state: %s", exc)

    def _load_state_locked(self) -> None:
        if self._state_path is None:
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            if "daily_total" in raw:
                self.daily_total = self._validate_daily_total(raw["daily_total"])
            if isinstance(raw.get("bucket_shares"), dict):
                self.bucket_shares = self._sanitize_shares(raw["bucket_shares"])
            if raw.get("day") == self._day:
                used = raw.get("used") if isinstance(raw.get("used"), dict) else {}
                skipped = raw.get("skipped") if isinstance(raw.get("skipped"), dict) else {}
                self._used = {k: max(0, int(used.get(k, 0) or 0)) for k in self.bucket_shares}
                self._skipped = {k: max(0, int(skipped.get(k, 0) or 0)) for k in self.bucket_shares}
        except Exception as exc:
            logger.warning("Failed to load background quota state: %s", exc)


__all__ = [
    "BUCKET_ALIASES",
    "BackgroundQuotaManager",
    "DEFAULT_BUCKET_SHARES",
    "DEFAULT_DAILY_TOTAL_TOKENS",
    "DEFAULT_MIN_NIGHT_DREAM_RESERVE",
    "PROTECTED_BUCKETS",
    "QuotaDecision",
    "QuotaResult",
]
