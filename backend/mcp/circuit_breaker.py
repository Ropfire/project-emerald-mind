"""Per-server Circuit Breaker (3 failures -> open 60s -> half-open + graceful human fallback)."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Dict, Optional

from backend.security.action_log import log_action


class CircuitState(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass
class _BreakerRecord:
    state: CircuitState = CircuitState.CLOSED
    consecutive_failures: int = 0
    opened_at_mono: Optional[float] = None
    last_error: str = ""
    total_trips: int = 0


_HUMAN_FALLBACK_GENERIC = (
    "Похоже, домашний сервис сейчас задумался или перезагружается, давай проверим чуть позже."
)

_HUMAN_FALLBACK_BY_SERVICE: Dict[str, str] = {
    "subwave": "Радио сейчас на секунду затихло и перезагружается, давай заглянем туда чуть позже.",
    "navidrome": "Музыкальная коллекция сейчас отдыхает и не откликается, попробуем чуть позже.",
    "jellyfin": "Домашний кинозал сейчас задумался, давай заглянем в медиатеку чуть позже.",
    "jellyseerr": "Каталог новинок сейчас не отвечает, попробуем проверить чуть позже.",
    "bookorbit": "Книжная полка сейчас недоступна, вернёмся к ней немного позже.",
    "mealie": "Кулинарная книга сейчас закрыта или обновляется, попробуем чуть позже.",
    "planka": "Доска с задачами сейчас не откликается, проверим её чуть позже.",
    "obsidian": "Хранилище заметок Obsidian сейчас недоступно, попробуем чуть позже.",
    "linkding": "Сервис закладок сейчас не отвечает, заглянем туда чуть позже.",
    "network": "Панель сети AdGuard сейчас не откликается, попробуем чуть позже.",
    "docker_ops": "Панель контейнеров Portainer сейчас недоступна, проверим чуть позже.",
    "qbittorrent": "Торрент-клиент сейчас не отвечает, проверим загрузки чуть позже.",
    "upsnap": "Сервис Wake-on-LAN сейчас не откликается, попробуем чуть позже.",
}


class CircuitBreaker:
    """Thread-safe per-server circuit breaker with deterministic clock support."""

    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        cooldown_seconds: float = 60.0,
        now_fn: Optional[Callable[[], float]] = None,
    ) -> None:
        self.failure_threshold = max(1, int(failure_threshold))
        self.cooldown_seconds = max(1.0, float(cooldown_seconds))
        self._now_fn = now_fn or time.monotonic
        self._lock = threading.RLock()
        self._records: Dict[str, _BreakerRecord] = {}

    def _get_locked(self, server_id: str) -> _BreakerRecord:
        rec = self._records.get(server_id)
        if rec is None:
            rec = _BreakerRecord()
            self._records[server_id] = rec
        return rec

    def _refresh_state_locked(self, rec: _BreakerRecord, now_m: float) -> None:
        if rec.state == CircuitState.OPEN and rec.opened_at_mono is not None:
            if (now_m - rec.opened_at_mono) >= self.cooldown_seconds:
                rec.state = CircuitState.HALF_OPEN

    def state(self, server_id: str) -> str:
        with self._lock:
            rec = self._get_locked(server_id)
            self._refresh_state_locked(rec, self._now_fn())
            return rec.state.value

    def can_execute(self, server_id: str) -> bool:
        with self._lock:
            rec = self._get_locked(server_id)
            self._refresh_state_locked(rec, self._now_fn())
            return rec.state != CircuitState.OPEN

    def record_success(self, server_id: str) -> str:
        with self._lock:
            rec = self._get_locked(server_id)
            was_degraded = rec.state != CircuitState.CLOSED
            rec.state = CircuitState.CLOSED
            rec.consecutive_failures = 0
            rec.opened_at_mono = None
            rec.last_error = ""
            if was_degraded:
                try:
                    log_action("mcp", "mcp.circuit_closed", actor="mcp", details={"server_id": server_id})
                except Exception:
                    pass
            return rec.state.value

    def record_failure(self, server_id: str, error: str = "") -> str:
        with self._lock:
            now_m = self._now_fn()
            rec = self._get_locked(server_id)
            self._refresh_state_locked(rec, now_m)
            rec.last_error = str(error or "")[:240]

            if rec.state == CircuitState.HALF_OPEN:
                rec.state = CircuitState.OPEN
                rec.opened_at_mono = now_m
                rec.consecutive_failures = self.failure_threshold
                rec.total_trips += 1
            else:
                rec.consecutive_failures += 1
                if rec.consecutive_failures >= self.failure_threshold:
                    rec.state = CircuitState.OPEN
                    rec.opened_at_mono = now_m
                    rec.total_trips += 1
                    try:
                        log_action(
                            "mcp",
                            "mcp.circuit_opened",
                            status="warning",
                            actor="mcp",
                            details={
                                "server_id": server_id,
                                "failures": rec.consecutive_failures,
                                "cooldown_seconds": self.cooldown_seconds,
                            },
                        )
                    except Exception:
                        pass
            return rec.state.value

    def reset(self, server_id: str) -> None:
        with self._lock:
            self._records[server_id] = _BreakerRecord()

    def human_fallback_message(self, server_id: str = "") -> str:
        sid = (server_id or "").strip().lower()
        return _HUMAN_FALLBACK_BY_SERVICE.get(sid, _HUMAN_FALLBACK_GENERIC)

    def status(self, server_id: str) -> Dict[str, Any]:
        with self._lock:
            now_m = self._now_fn()
            rec = self._get_locked(server_id)
            self._refresh_state_locked(rec, now_m)
            rem = 0.0
            if rec.state == CircuitState.OPEN and rec.opened_at_mono is not None:
                rem = max(0.0, self.cooldown_seconds - (now_m - rec.opened_at_mono))
            color = "green" if rec.state == CircuitState.CLOSED else ("yellow" if rec.state == CircuitState.HALF_OPEN else "red")
            return {
                "state": rec.state.value,
                "indicator": color,
                "consecutive_failures": rec.consecutive_failures,
                "cooldown_remaining_seconds": round(rem, 1),
                "total_trips": rec.total_trips,
                "last_error": rec.last_error,
            }

    def snapshot(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            keys = list(self._records.keys())
        return {k: self.status(k) for k in keys}
