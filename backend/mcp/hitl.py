"""Unified HITL confirmation manager across MAS, Telegram, and Dashboard with 2-min auto-cancel."""
from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable, Dict, List, Optional

from backend.security.action_log import log_action


class HITLStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"


_HUMAN_ACTION_TEMPLATES: Dict[str, str] = {
    "upsnap_wake": "Моника хочет разбудить компьютер или устройство по сети",
    "adguard_pause_5m": "Моника хочет поставить фильтр AdGuard Home на паузу на 5 минут",
    "subwave_dj_announce": "Моника хочет выйти в эфир SubWave Radio с голосовой подводкой",
    "subwave_dj_segment": "Моника хочет поставить свой радио-сегмент в эфир SubWave",
}


@dataclass
class HITLRequest:
    request_id: str
    server_id: str
    tool_name: str
    arguments: Dict[str, Any]
    channel: str
    summary_ru: str
    created_at_mono: float
    expires_at_mono: float
    created_at_iso: str
    status: HITLStatus = HITLStatus.PENDING
    actor: Optional[str] = None
    reason: Optional[str] = None
    consumed: bool = False
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self, *, now_mono: Optional[float] = None) -> Dict[str, Any]:
        now = time.monotonic() if now_mono is None else float(now_mono)
        rem = max(0.0, self.expires_at_mono - now) if self.status == HITLStatus.PENDING else 0.0
        return {
            "request_id": self.request_id,
            "server_id": self.server_id,
            "tool_name": self.tool_name,
            "channel": self.channel,
            "summary_ru": self.summary_ru,
            "status": self.status.value,
            "created_at": self.created_at_iso,
            "ttl_remaining_seconds": round(rem, 1),
            "actor": self.actor,
            "reason": self.reason,
        }


class HITLManager:
    """Thread-safe unified HITL confirmation card store with 120s auto-cancellation."""

    def __init__(
        self,
        *,
        default_ttl_seconds: float = 120.0,
        max_entries: int = 128,
        now_fn: Optional[Callable[[], float]] = None,
    ) -> None:
        self.default_ttl_seconds = max(5.0, float(default_ttl_seconds))
        self.max_entries = max(16, int(max_entries))
        self._now_fn = now_fn or time.monotonic
        self._lock = threading.RLock()
        self._items: Dict[str, HITLRequest] = {}

    @staticmethod
    def format_human_summary(server_id: str, tool_name: str, arguments: Optional[Dict[str, Any]] = None) -> str:
        low = (tool_name or "").strip().lower()
        if low in _HUMAN_ACTION_TEMPLATES:
            base = _HUMAN_ACTION_TEMPLATES[low]
            if arguments and isinstance(arguments, dict):
                target = arguments.get("device") or arguments.get("name") or arguments.get("title")
                if target:
                    return f"{base} ({str(target)[:60]})"
            return base
        label = (server_id or "домашнем сервисе").strip()
        return f"Моника запрашивает подтверждение действия в сервисе «{label}»"

    def _expire_locked(self, now_m: float) -> int:
        expired_count = 0
        for item in self._items.values():
            if item.status == HITLStatus.PENDING and now_m >= item.expires_at_mono:
                item.status = HITLStatus.EXPIRED
                item.reason = "auto_cancelled_timeout_120s"
                expired_count += 1
                try:
                    log_action(
                        "mcp",
                        "mcp.hitl_expired",
                        status="warning",
                        actor="system",
                        details={
                            "request_id": item.request_id,
                            "server_id": item.server_id,
                            "tool": item.tool_name,
                        },
                    )
                except Exception:
                    pass
        return expired_count

    def expire_stale(self) -> int:
        with self._lock:
            return self._expire_locked(self._now_fn())

    def create_request(
        self,
        server_id: str,
        tool_name: str,
        arguments: Optional[Dict[str, Any]] = None,
        *,
        channel: str = "mas",
        summary_ru: Optional[str] = None,
        ttl_seconds: Optional[float] = None,
    ) -> Dict[str, Any]:
        ttl = self.default_ttl_seconds if ttl_seconds is None else max(1.0, float(ttl_seconds))
        req_id = f"hitl_{uuid.uuid4().hex[:12]}"
        summary = (summary_ru or "").strip() or self.format_human_summary(server_id, tool_name, arguments)
        with self._lock:
            now_m = self._now_fn()
            self._expire_locked(now_m)
            req = HITLRequest(
                request_id=req_id,
                server_id=server_id,
                tool_name=tool_name,
                arguments=dict(arguments or {}),
                channel=str(channel or "mas")[:32],
                summary_ru=summary,
                created_at_mono=now_m,
                expires_at_mono=now_m + ttl,
                created_at_iso=datetime.now(timezone.utc).isoformat(),
            )
            self._items[req_id] = req
            while len(self._items) > self.max_entries:
                oldest_id = next(iter(self._items))
                self._items.pop(oldest_id, None)
            out = req.to_dict(now_mono=now_m)
        try:
            log_action(
                "mcp",
                "mcp.hitl_created",
                actor="monika",
                details={"request_id": req_id, "server_id": server_id, "tool": tool_name, "channel": channel},
            )
        except Exception:
            pass
        return out

    def get(self, request_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            now_m = self._now_fn()
            self._expire_locked(now_m)
            item = self._items.get(request_id)
            return item.to_dict(now_mono=now_m) if item else None

    def list_pending(self, *, channel: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock:
            now_m = self._now_fn()
            self._expire_locked(now_m)
            ch_filter = (channel or "").strip().lower()
            out: List[Dict[str, Any]] = []
            for item in self._items.values():
                if item.status != HITLStatus.PENDING:
                    continue
                if ch_filter and item.channel.lower() != ch_filter:
                    continue
                out.append(item.to_dict(now_mono=now_m))
            return out

    def approve(self, request_id: str, *, actor: str = "user") -> Dict[str, Any]:
        with self._lock:
            now_m = self._now_fn()
            self._expire_locked(now_m)
            item = self._items.get(request_id)
            if item is None:
                raise KeyError(f"Запрос HITL не найден: {request_id}")
            if item.status == HITLStatus.EXPIRED:
                raise TimeoutError("Время подтверждения истекло (2 минуты)")
            if item.status != HITLStatus.PENDING:
                raise ValueError(f"Нельзя подтвердить запрос в статусе {item.status.value}")
            item.status = HITLStatus.APPROVED
            item.actor = str(actor or "user")[:32]
            out = item.to_dict(now_mono=now_m)
        try:
            log_action(
                "mcp",
                "mcp.hitl_approved",
                actor=actor,
                details={"request_id": request_id, "server_id": item.server_id, "tool": item.tool_name},
            )
        except Exception:
            pass
        return out

    def reject(self, request_id: str, *, actor: str = "user", reason: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            now_m = self._now_fn()
            self._expire_locked(now_m)
            item = self._items.get(request_id)
            if item is None:
                raise KeyError(f"Запрос HITL не найден: {request_id}")
            if item.status == HITLStatus.EXPIRED:
                return item.to_dict(now_mono=now_m)
            if item.status != HITLStatus.PENDING:
                raise ValueError(f"Нельзя отклонить запрос в статусе {item.status.value}")
            item.status = HITLStatus.REJECTED
            item.actor = str(actor or "user")[:32]
            item.reason = str(reason or "rejected_by_user")[:160]
            out = item.to_dict(now_mono=now_m)
        try:
            log_action(
                "mcp",
                "mcp.hitl_rejected",
                status="denied",
                actor=actor,
                details={"request_id": request_id, "server_id": item.server_id, "tool": item.tool_name},
            )
        except Exception:
            pass
        return out

    def consume_approved(self, request_id: str, server_id: str, tool_name: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            now_m = self._now_fn()
            self._expire_locked(now_m)
            item = self._items.get(request_id)
            if item is None:
                return None
            if (
                item.status == HITLStatus.APPROVED
                and not item.consumed
                and item.server_id == server_id
                and item.tool_name == tool_name
            ):
                item.consumed = True
                return dict(item.arguments)
            return None
