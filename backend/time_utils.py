"""Shared timezone helpers defaulting to Yekaterinburg (Asia/Yekaterinburg, UTC+5)."""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Optional

_FALLBACK_OFFSET = timezone(timedelta(hours=5))


def _resolve_local_tz():
    tz_name = (os.getenv("TZ") or "Asia/Yekaterinburg").strip() or "Asia/Yekaterinburg"
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(tz_name)
    except Exception:
        return _FALLBACK_OFFSET


LOCAL_TZ = _resolve_local_tz()


def local_now() -> datetime:
    """Return timezone-aware current datetime in Yekaterinburg (UTC+5) local time."""
    return datetime.now(LOCAL_TZ)


def to_local(dt: Optional[datetime]) -> Optional[datetime]:
    """Convert a datetime (naive assumed UTC or aware) into Yekaterinburg local time."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(LOCAL_TZ)
