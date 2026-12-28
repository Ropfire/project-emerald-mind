"""Read-only TTL cache (30-60s) and write-call idempotency deduplication for MCP."""
from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Dict, Optional, Tuple


class MCPCache:
    """Bounded read-only TTL cache + write idempotency store."""

    def __init__(
        self,
        *,
        default_ttl_seconds: float = 45.0,
        min_ttl_seconds: float = 30.0,
        max_ttl_seconds: float = 60.0,
        max_entries: int = 256,
        idempotency_ttl_seconds: float = 300.0,
        idempotency_capacity: int = 256,
        now_fn: Optional[Callable[[], float]] = None,
    ) -> None:
        self.min_ttl_seconds = max(1.0, float(min_ttl_seconds))
        self.max_ttl_seconds = max(self.min_ttl_seconds, float(max_ttl_seconds))
        self.default_ttl_seconds = min(self.max_ttl_seconds, max(self.min_ttl_seconds, float(default_ttl_seconds)))
        self.max_entries = max(16, int(max_entries))
        self.idempotency_ttl_seconds = max(10.0, float(idempotency_ttl_seconds))
        self.idempotency_capacity = max(16, int(idempotency_capacity))
        self._now_fn = now_fn or time.monotonic
        self._lock = threading.RLock()
        self._read_cache: "OrderedDict[str, Tuple[float, Any]]" = OrderedDict()
        self._idempotency: "OrderedDict[str, Tuple[float, Dict[str, Any]]]" = OrderedDict()
        self._hits = 0
        self._misses = 0

    @staticmethod
    def make_cache_key(server_id: str, tool_name: str, args: Optional[Dict[str, Any]] = None) -> str:
        payload = json.dumps(args or {}, ensure_ascii=False, sort_keys=True, default=str)
        digest = hashlib.blake2b(payload.encode("utf-8", errors="ignore"), digest_size=12).hexdigest()
        return f"{server_id}:{tool_name}:{digest}"

    @staticmethod
    def make_idempotency_key(
        server_id: str,
        tool_name: str,
        args: Optional[Dict[str, Any]] = None,
        explicit_key: Optional[str] = None,
    ) -> str:
        if explicit_key and str(explicit_key).strip():
            return f"{server_id}:{tool_name}:{str(explicit_key).strip()[:64]}"
        payload = json.dumps(args or {}, ensure_ascii=False, sort_keys=True, default=str)
        digest = hashlib.blake2b(payload.encode("utf-8", errors="ignore"), digest_size=10).hexdigest()
        return f"idem:{server_id}:{tool_name}:{digest}"

    def get(
        self,
        server_id: str,
        tool_name: str,
        args: Optional[Dict[str, Any]] = None,
    ) -> Optional[Any]:
        key = self.make_cache_key(server_id, tool_name, args)
        with self._lock:
            entry = self._read_cache.get(key)
            if entry is None:
                self._misses += 1
                return None
            expires_at, val = entry
            if self._now_fn() >= expires_at:
                self._read_cache.pop(key, None)
                self._misses += 1
                return None
            self._read_cache.move_to_end(key)
            self._hits += 1
            return val

    def set(
        self,
        server_id: str,
        tool_name: str,
        args: Optional[Dict[str, Any]],
        value: Any,
        *,
        ttl_seconds: Optional[float] = None,
    ) -> None:
        ttl = self.default_ttl_seconds if ttl_seconds is None else float(ttl_seconds)
        ttl = min(self.max_ttl_seconds, max(self.min_ttl_seconds, ttl))
        key = self.make_cache_key(server_id, tool_name, args)
        with self._lock:
            self._read_cache[key] = (self._now_fn() + ttl, value)
            self._read_cache.move_to_end(key)
            while len(self._read_cache) > self.max_entries:
                self._read_cache.popitem(last=False)

    def invalidate(self, server_id: Optional[str] = None) -> int:
        with self._lock:
            if not server_id:
                n = len(self._read_cache)
                self._read_cache.clear()
                return n
            prefix = f"{server_id}:"
            keys = [k for k in self._read_cache if k.startswith(prefix)]
            for k in keys:
                self._read_cache.pop(k, None)
            return len(keys)

    def check_idempotency(self, key: str) -> Optional[Dict[str, Any]]:
        if not key:
            return None
        with self._lock:
            entry = self._idempotency.get(key)
            if entry is None:
                return None
            created_at, result = entry
            if (self._now_fn() - created_at) > self.idempotency_ttl_seconds:
                self._idempotency.pop(key, None)
                return None
            self._idempotency.move_to_end(key)
            return {**result, "deduplicated": True}

    def record_idempotency(self, key: str, result: Dict[str, Any]) -> None:
        if not key:
            return
        with self._lock:
            self._idempotency[key] = (self._now_fn(), dict(result))
            self._idempotency.move_to_end(key)
            while len(self._idempotency) > self.idempotency_capacity:
                self._idempotency.popitem(last=False)

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "read_entries": len(self._read_cache),
                "idempotency_entries": len(self._idempotency),
                "hits": self._hits,
                "misses": self._misses,
                "default_ttl_seconds": self.default_ttl_seconds,
            }
