"""LLM Prompt Audit, KV-cache prefix stability detector, background budget guardrails & /api/llm/token-usage."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Union

import aiosqlite
from fastapi import APIRouter, Body, HTTPException, Query
from pydantic import BaseModel, Field

from backend.hygiene.budget import PromptBudgetAssembler
from backend.observability.speed_metrics import (
    MAX_SAMPLES,
    compute_llm_speed_fields,
    compute_tok_s,
    ensure_speed_schema,
    parse_samples_json,
    percentile,
    query_voice_perf,
    record_voice_perf_row,
)
from backend.security.action_log import log_action
from backend.storage.sqlite_manager import SQLiteConnectionManager
from backend.time_utils import local_now

logger = logging.getLogger("monika.observability.llm_audit")

BACKGROUND_CHANNELS = frozenset({"idle", "proactive", "recipes", "recipe", "consolidation", "compaction", "chess", "greeting"})
KV_PREFIX_EXEMPT_CHANNELS = frozenset({"consolidation", "compaction", "idle", "chess", "greeting"})

DEFAULT_PROMPT_BUDGET_TOKENS = 48000
DEFAULT_LOCAL_PROMPT_BUDGET_TOKENS = 16000
DEFAULT_DEEP_RESEARCH_PROMPT_BUDGET_TOKENS = 128000
DEFAULT_DEEP_RESEARCH_DAILY_SUBQUOTA_RATIO = 0.20
DEFAULT_BACKGROUND_DAILY_TOKEN_CAP = 1200000
DEFAULT_CACHE_WEIGHT = 0.25

# Known default cached_input/input ratios for models without an explicit tariff.
KNOWN_MODEL_CACHE_WEIGHTS = (
    ("deepseek-v4.1-flash", 0.02),
    ("deepseek-flash", 0.02),
)


class BackgroundBudgetExceeded(RuntimeError):
    """Raised ONLY for background channels when soft daily cap or burst limit is reached."""


class HygieneSettingsPatch(BaseModel):
    tainted_policy: Optional[str] = Field(default=None, pattern=r"^(relaxed|balanced|strict)$")
    on_deadlock: Optional[str] = Field(default=None, pattern=r"^(health_503|log_only|hard_exit)$")
    monika_mentions_critical_tech: Optional[bool] = None
    background_daily_token_cap: Optional[int] = Field(default=None, ge=1000, le=50000000)
    background_burst_limit_10m: Optional[int] = Field(default=None, ge=1, le=1000)
    prompt_budget_tokens: Optional[int] = Field(default=None, ge=1000, le=200000)
    local_prompt_budget_tokens: Optional[int] = Field(default=None, ge=2048, le=65536)
    deep_research_prompt_budget_tokens: Optional[int] = Field(default=None, ge=4096, le=524288)
    deep_research_daily_subquota_ratio: Optional[float] = Field(default=None, ge=0.05, le=0.40)


class LLMPromptAudit:
    """
    Intercepts LLMClient calls (`before_call` / `after_call`):
      - Tracks prompt size (>48k warning + largest block) and KV-cache prefix stability (`kv_prefix_broken`).
      - Enforces background burst limit (<=30 / 10m) & soft daily token cap (80% step-down, 100% pause).
      - Persists daily rollup in `telemetry.db` (`llm_token_usage_daily`, 180d retention).
    """

    def __init__(
        self,
        db_path: Union[str, Path],
        *,
        prompt_budget_tokens: int = DEFAULT_PROMPT_BUDGET_TOKENS,
        local_prompt_budget_tokens: int = DEFAULT_LOCAL_PROMPT_BUDGET_TOKENS,
        deep_research_prompt_budget_tokens: int = DEFAULT_DEEP_RESEARCH_PROMPT_BUDGET_TOKENS,
        deep_research_daily_subquota_ratio: float = DEFAULT_DEEP_RESEARCH_DAILY_SUBQUOTA_RATIO,
        background_daily_token_cap: int = DEFAULT_BACKGROUND_DAILY_TOKEN_CAP,
        background_burst_limit_10m: int = 30,
        tariffs: Optional[Dict[str, Dict[str, float]]] = None,
        default_cache_weight: float = DEFAULT_CACHE_WEIGHT,
        notice_queue_provider: Optional[Callable[[], Any]] = None,
        on_budget_80_cb: Optional[Callable[[], Any]] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db_path = str(Path(db_path).resolve().absolute())
        self.settings_path = Path(self.db_path).parent / "hygiene_settings.json"
        self.prompt_budget_tokens = max(1000, int(prompt_budget_tokens))
        self.local_prompt_budget_tokens = max(2048, min(65536, int(local_prompt_budget_tokens)))
        self.deep_research_prompt_budget_tokens = max(4096, min(524288, int(deep_research_prompt_budget_tokens)))
        self.deep_research_daily_subquota_ratio = max(0.05, min(0.40, float(deep_research_daily_subquota_ratio)))
        self.background_daily_token_cap = max(1000, int(background_daily_token_cap))
        self.background_burst_limit_10m = max(1, int(background_burst_limit_10m))
        self.tariffs = dict(tariffs or {})
        self.default_cache_weight = max(0.0, min(1.0, float(default_cache_weight)))
        self.notice_queue_provider = notice_queue_provider
        self.on_budget_80_cb = on_budget_80_cb
        self._now_fn = now_fn or local_now

        self._db: Optional[aiosqlite.Connection] = None
        self._manager: Optional[SQLiteConnectionManager] = None
        self._init_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()

        # In-memory session state
        self._session_prefix_hashes: Dict[str, str] = {}
        self.kv_prefix_broken_count: int = 0
        self.over_budget_count: int = 0
        self.last_prompt_audit: Dict[str, Any] = {}
        self.session_tokens: Dict[str, int] = {
            "requests": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cached_tokens": 0,
        }

        # Background guardrails state (keyed by local YYYY-MM-DD)
        self._bg_day: str = ""
        self._bg_tokens_today: int = 0
        self._bg_offset_tokens: int = 0
        self._bg_warned_80: bool = False
        self._bg_paused_100: bool = False
        self._bg_timestamps: Deque[float] = deque(maxlen=100)

    def _today_str(self) -> str:
        return self._now_fn().strftime("%Y-%m-%d")

    def _roll_day_if_needed(self) -> None:
        today = self._today_str()
        if self._bg_day != today:
            self._bg_day = today
            self._bg_tokens_today = 0
            self._bg_offset_tokens = 0
            self._bg_warned_80 = False
            self._bg_paused_100 = False

    def load_persisted_settings(self) -> Dict[str, Any]:
        """Load persisted hygiene and budget overrides from hygiene_settings.json if present."""
        if not self.settings_path.is_file():
            return {}
        try:
            data = json.loads(self.settings_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        if not isinstance(data, dict):
            return {}
        self.update_budget_limits(
            background_daily_token_cap=data.get("background_daily_token_cap"),
            background_burst_limit_10m=data.get("background_burst_limit_10m"),
            prompt_budget_tokens=data.get("prompt_budget_tokens"),
            local_prompt_budget_tokens=data.get("local_prompt_budget_tokens"),
            deep_research_prompt_budget_tokens=data.get("deep_research_prompt_budget_tokens"),
            deep_research_daily_subquota_ratio=data.get("deep_research_daily_subquota_ratio"),
        )
        return data

    def save_persisted_settings(self, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Persist hygiene and token budget limits atomically next to telemetry.db."""
        current = {}
        if self.settings_path.is_file():
            try:
                loaded = json.loads(self.settings_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    current = loaded
            except Exception:
                current = {}
        if extra:
            for k, v in extra.items():
                if v is not None:
                    current[k] = v
        current["background_daily_token_cap"] = self.background_daily_token_cap
        current["background_burst_limit_10m"] = self.background_burst_limit_10m
        current["prompt_budget_tokens"] = self.prompt_budget_tokens
        current["local_prompt_budget_tokens"] = self.local_prompt_budget_tokens
        current["deep_research_prompt_budget_tokens"] = self.deep_research_prompt_budget_tokens
        current["deep_research_daily_subquota_ratio"] = self.deep_research_daily_subquota_ratio
        try:
            self.settings_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.settings_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.settings_path)
        except Exception as exc:
            logger.warning("Failed to persist hygiene_settings.json: %s", exc)
        return current

    def update_budget_limits(
        self,
        *,
        background_daily_token_cap: Optional[int] = None,
        background_burst_limit_10m: Optional[int] = None,
        prompt_budget_tokens: Optional[int] = None,
        local_prompt_budget_tokens: Optional[int] = None,
        deep_research_prompt_budget_tokens: Optional[int] = None,
        deep_research_daily_subquota_ratio: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Apply manual token cap / burst / prompt budget limits and recalculate guard flags."""
        if background_daily_token_cap is not None:
            self.background_daily_token_cap = max(1000, int(background_daily_token_cap))
        if background_burst_limit_10m is not None:
            self.background_burst_limit_10m = max(1, int(background_burst_limit_10m))
        if prompt_budget_tokens is not None:
            self.prompt_budget_tokens = max(1000, int(prompt_budget_tokens))
        if local_prompt_budget_tokens is not None:
            self.local_prompt_budget_tokens = max(2048, min(65536, int(local_prompt_budget_tokens)))
        if deep_research_prompt_budget_tokens is not None:
            self.deep_research_prompt_budget_tokens = max(4096, min(524288, int(deep_research_prompt_budget_tokens)))
        if deep_research_daily_subquota_ratio is not None:
            self.deep_research_daily_subquota_ratio = max(0.05, min(0.40, float(deep_research_daily_subquota_ratio)))

        self._roll_day_if_needed()
        used = self._effective_bg_tokens_today()
        cap = max(1, self.background_daily_token_cap)
        self._bg_warned_80 = used >= int(cap * 0.8)
        self._bg_paused_100 = used >= cap
        return self.budget_status()

    async def initialize(self) -> None:
        self.load_persisted_settings()
        async with self._init_lock:
            if self._db is not None:
                return
            mgr = SQLiteConnectionManager.for_path(self.db_path)
            conn = await mgr.acquire()
            self._manager = mgr
            self._write_lock = mgr.write_lock
            self._db = conn
            try:
                async with mgr.write_transaction():
                    await conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS llm_token_usage_daily (
                            day TEXT NOT NULL,
                            provider TEXT NOT NULL,
                            model TEXT NOT NULL,
                            channel TEXT NOT NULL,
                            requests INTEGER NOT NULL DEFAULT 0,
                            error_requests INTEGER NOT NULL DEFAULT 0,
                            retry_requests INTEGER NOT NULL DEFAULT 0,
                            dsml_fallbacks INTEGER NOT NULL DEFAULT 0,
                            prompt_tokens INTEGER NOT NULL DEFAULT 0,
                            completion_tokens INTEGER NOT NULL DEFAULT 0,
                            cached_tokens INTEGER NOT NULL DEFAULT 0,
                            latency_ms_sum INTEGER NOT NULL DEFAULT 0,
                            latency_samples_json TEXT NOT NULL DEFAULT '[]',
                            estimated_cost_usd REAL NOT NULL DEFAULT 0.0,
                            ok_requests INTEGER NOT NULL DEFAULT 0,
                            ok_completion_tokens INTEGER NOT NULL DEFAULT 0,
                            ok_latency_ms_sum INTEGER NOT NULL DEFAULT 0,
                            tok_s_samples_json TEXT NOT NULL DEFAULT '[]',
                            ttft_ms_sum INTEGER NOT NULL DEFAULT 0,
                            ttft_count INTEGER NOT NULL DEFAULT 0,
                            ttft_samples_json TEXT NOT NULL DEFAULT '[]',
                            decode_ms_sum INTEGER NOT NULL DEFAULT 0,
                            decode_completion_tokens INTEGER NOT NULL DEFAULT 0,
                            decode_tok_s_samples_json TEXT NOT NULL DEFAULT '[]',
                            PRIMARY KEY (day, provider, model, channel)
                        )
                        """
                    )
                    await ensure_speed_schema(conn)
                # Load today's background tokens from DB using the same _bg_weight() helper as after_call()
                today = self._today_str()
                self._bg_day = today
                placeholders = ",".join("?" for _ in BACKGROUND_CHANNELS)
                async with conn.execute(
                    f"""
                    SELECT model,
                           COALESCE(SUM(prompt_tokens), 0),
                           COALESCE(SUM(completion_tokens), 0),
                           COALESCE(SUM(cached_tokens), 0)
                    FROM llm_token_usage_daily
                    WHERE day = ? AND channel IN ({placeholders})
                    GROUP BY model
                    """,
                    (today, *sorted(BACKGROUND_CHANNELS)),
                ) as cur:
                    rows = await cur.fetchall()
                    self._bg_tokens_today = sum(
                        self._bg_weight(
                            int(r[1] or 0),
                            int(r[2] or 0),
                            int(r[3] or 0),
                            model=str(r[0] or ""),
                        )
                        for r in rows
                    )
            except BaseException:
                self._db = None
                self._manager = None
                await mgr.release()
                raise

    async def close(self) -> None:
        mgr = self._manager
        self._manager = None
        if mgr is not None:
            self._db = None
            await mgr.release()
        elif self._db is not None:
            await self._db.close()
            self._db = None

    def _effective_bg_tokens_today(self) -> int:
        self._roll_day_if_needed()
        return max(0, self._bg_tokens_today - self._bg_offset_tokens)

    def _emit_notice_async(self, *, dedup_key: str, title: str, summary: str, severity: str = "info") -> None:
        nq = self.notice_queue_provider() if callable(self.notice_queue_provider) else self.notice_queue_provider
        if nq is None or not hasattr(nq, "enqueue"):
            return
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(
                nq.enqueue(
                    "hygiene",
                    title,
                    summary,
                    priority=7 if severity == "critical" else 5,
                    origin_channel="dashboard",
                    allow_telegram_push=False,
                    dedup_key=dedup_key,
                    route_scope="system",
                    severity=severity,
                )
            )
        except Exception:
            pass

    def before_call(
        self,
        *,
        provider: str,
        model: str,
        channel: str,
        messages: List[Dict[str, Any]],
        now_mono: Optional[float] = None,
    ) -> Dict[str, Any]:
        self._roll_day_if_needed()
        ch = str(channel or "mas").strip().lower() or "mas"
        analysis = PromptBudgetAssembler.analyze_messages(messages)
        est_tokens = int(analysis.get("total_est_tokens") or 0)
        largest_block = str(analysis.get("largest_block") or "none")
        p_hash = str(analysis.get("prefix_hash") or "")

        if est_tokens > self.prompt_budget_tokens:
            self.over_budget_count += 1
            log_action(
                "observability",
                "llm.prompt_over_budget",
                status="warning",
                actor="audit",
                details={
                    "channel": ch,
                    "est_tokens": est_tokens,
                    "budget": self.prompt_budget_tokens,
                    "largest_block": largest_block,
                },
            )

        has_system_prefix = bool(messages and isinstance(messages[0], dict) and messages[0].get("role") == "system")
        if has_system_prefix and ch not in KV_PREFIX_EXEMPT_CHANNELS:
            prev_hash = self._session_prefix_hashes.get(ch)
            if prev_hash and p_hash and prev_hash != p_hash:
                self.kv_prefix_broken_count += 1
                log_action(
                    "observability",
                    "llm.kv_prefix_broken",
                    status="warning",
                    actor="audit",
                    details={"channel": ch, "provider": provider, "model": model},
                )
            if p_hash:
                self._session_prefix_hashes[ch] = p_hash

        # Background budget guardrails (live chat is NEVER blocked)
        if ch in BACKGROUND_CHANNELS:
            now_m = time.monotonic() if now_mono is None else float(now_mono)
            cutoff = now_m - 600.0
            while self._bg_timestamps and self._bg_timestamps[0] < cutoff:
                self._bg_timestamps.popleft()
            if len(self._bg_timestamps) >= self.background_burst_limit_10m:
                log_action(
                    "observability",
                    "llm.background_burst_blocked",
                    status="denied",
                    actor="audit",
                    details={"channel": ch, "count_10m": len(self._bg_timestamps)},
                )
                raise BackgroundBudgetExceeded(
                    f"Анти-шторм: превышен лимит {self.background_burst_limit_10m} фоновых вызовов за 10 мин"
                )

            used_bg = self._effective_bg_tokens_today()
            if used_bg >= self.background_daily_token_cap:
                self._bg_paused_100 = True
                self._emit_notice_async(
                    dedup_key=f"bg_budget_100:{self._bg_day}",
                    title="Дневной лимит фоновых токенов исчерпан (100%)",
                    summary=f"Фоновые задачи на паузе до полуночи ({used_bg}/{self.background_daily_token_cap} токенов). Живой чат работает без ограничений.",
                    severity="critical",
                )
                raise BackgroundBudgetExceeded(
                    f"Достигнут дневной лимит фоновых токенов ({used_bg}/{self.background_daily_token_cap})"
                )

            if used_bg >= int(self.background_daily_token_cap * 0.80) and not self._bg_warned_80:
                self._bg_warned_80 = True
                if callable(self.on_budget_80_cb):
                    try:
                        self.on_budget_80_cb()
                    except Exception:
                        pass
                self._emit_notice_async(
                    dedup_key=f"bg_budget_80:{self._bg_day}",
                    title="Фоновый бюджет токенов >= 80%",
                    summary=f"Израсходовано {used_bg}/{self.background_daily_token_cap} фоновых токенов; проактивность переведена на шаг тише.",
                    severity="info",
                )

            self._bg_timestamps.append(now_m)

        self.last_prompt_audit = {
            "channel": ch,
            "est_tokens": est_tokens,
            "largest_block": largest_block,
            "prefix_hash": p_hash,
            "over_budget": est_tokens > self.prompt_budget_tokens,
        }
        return self.last_prompt_audit

    def _lookup_tariff(self, model: Optional[str]) -> Optional[Dict[str, float]]:
        mod = str(model or "").strip()
        if not mod:
            return None
        tariff = self.tariffs.get(mod)
        if isinstance(tariff, dict):
            return tariff
        mod_low = mod.lower()
        for k, v in self.tariffs.items():
            if str(k).strip().lower() == mod_low and isinstance(v, dict):
                return v
        return None

    def resolve_cache_weight(self, model: Optional[str] = None) -> float:
        """Resolve cached_input/input billing weight: explicit tariff, known model default, then conservative fallback."""
        tariff = self._lookup_tariff(model)
        if tariff is not None:
            raw_in = tariff.get("input")
            raw_cached = tariff.get("cached_input")
            if raw_in is not None and raw_cached is not None:
                in_rate = float(raw_in)
                if in_rate > 0.0:
                    return max(0.0, min(1.0, float(raw_cached) / in_rate))
        mod_low = str(model or "").strip().lower()
        for pattern, weight in KNOWN_MODEL_CACHE_WEIGHTS:
            if pattern in mod_low:
                return weight
        return self.default_cache_weight

    def _bg_weight(
        self,
        prompt_tokens: int,
        completion_tokens: int,
        cached_tokens: int,
        *,
        model: Optional[str] = None,
    ) -> int:
        """Compute cache-weighted background tokens shared by after_call() and initialize()."""
        p_tok = max(0, int(prompt_tokens or 0))
        c_tok = max(0, int(completion_tokens or 0))
        ca_tok = max(0, min(p_tok, int(cached_tokens or 0)))
        uncached = p_tok - ca_tok
        weight = self.resolve_cache_weight(model)
        return int(uncached + round(ca_tok * weight) + c_tok)

    def _estimate_cost(self, model: str, prompt_tokens: int, completion_tokens: int, cached_tokens: int) -> float:
        tariff = self._lookup_tariff(model)
        if tariff is None:
            return 0.0
        p_tok = max(0, int(prompt_tokens or 0))
        c_tok = max(0, int(completion_tokens or 0))
        ca_tok = max(0, min(p_tok, int(cached_tokens or 0)))
        in_rate = float(tariff.get("input", 0.0) or 0.0)
        out_rate = float(tariff.get("output", 0.0) or 0.0)
        raw_cached = tariff.get("cached_input")
        if raw_cached is not None:
            cached_rate = float(raw_cached)
        else:
            cached_rate = in_rate * self.resolve_cache_weight(model)
        uncached_in = p_tok - ca_tok
        cost = (uncached_in * in_rate + ca_tok * cached_rate + c_tok * out_rate) / 1_000_000.0
        return round(cost, 6)

    async def after_call(
        self,
        *,
        provider: str,
        model: str,
        channel: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cached_tokens: int = 0,
        latency_ms: float = 0.0,
        ttft_ms: Optional[float] = None,
        decode_ms: Optional[float] = None,
        error: bool = False,
        is_retry: bool = False,
        dsml_fallback: bool = False,
    ) -> None:
        self._roll_day_if_needed()
        ch = str(channel or "mas").strip().lower() or "mas"
        prov = str(provider or "unknown")[:48]
        mod = str(model or "unknown")[:96]
        p_tok = max(0, int(prompt_tokens or 0))
        c_tok = max(0, int(completion_tokens or 0))
        ca_tok = max(0, min(p_tok, int(cached_tokens or 0)))
        lat = max(0, int(round(latency_ms)))

        self.session_tokens["requests"] += 1
        self.session_tokens["prompt_tokens"] += p_tok
        self.session_tokens["completion_tokens"] += c_tok
        self.session_tokens["cached_tokens"] += ca_tok

        if ch in BACKGROUND_CHANNELS:
            self._bg_tokens_today += self._bg_weight(p_tok, c_tok, ca_tok, model=mod)
            if self._effective_bg_tokens_today() >= int(self.background_daily_token_cap * 0.80) and not self._bg_warned_80:
                self._bg_warned_80 = True
                if callable(self.on_budget_80_cb):
                    try:
                        self.on_budget_80_cb()
                    except Exception:
                        pass
                self._emit_notice_async(
                    dedup_key=f"bg_budget_80:{self._bg_day}",
                    title="Фоновый бюджет токенов >= 80%",
                    summary=f"Израсходовано {self._effective_bg_tokens_today()}/{self.background_daily_token_cap} фоновых токенов; проактивность переведена на шаг тише.",
                    severity="info",
                )
            if self._effective_bg_tokens_today() >= self.background_daily_token_cap:
                self._bg_paused_100 = True

        if self._db is None:
            return

        day = self._bg_day
        cost = self._estimate_cost(mod, p_tok, c_tok, ca_tok)

        async with self._write_lock:
            cur = await self._db.execute(
                """
                SELECT latency_samples_json, tok_s_samples_json, ttft_samples_json, decode_tok_s_samples_json
                FROM llm_token_usage_daily
                WHERE day = ? AND provider = ? AND model = ? AND channel = ?
                """,
                (day, prov, mod, ch),
            )
            row = await cur.fetchone()
            samples: List[int] = [int(x) for x in parse_samples_json(row[0])] if row else []
            tok_s_samples: List[float] = parse_samples_json(row[1], as_float=True) if row else []
            ttft_samples: List[int] = [int(x) for x in parse_samples_json(row[2])] if row else []
            dec_tok_s_samples: List[float] = parse_samples_json(row[3], as_float=True) if row else []
            is_ok_sample = (not error) and (lat > 0)
            ttft_val = max(0, int(round(ttft_ms))) if (not error and ttft_ms is not None and ttft_ms > 0) else 0
            dec_val = max(0, int(round(decode_ms))) if (not error and decode_ms is not None and decode_ms > 0) else 0
            if is_ok_sample:
                samples.append(lat)
                samples = samples[-MAX_SAMPLES:]
                tok_s_val = compute_tok_s(c_tok, lat)
                if tok_s_val > 0.0:
                    tok_s_samples.append(tok_s_val)
                    tok_s_samples = tok_s_samples[-MAX_SAMPLES:]
            if ttft_val > 0:
                ttft_samples.append(ttft_val)
                ttft_samples = ttft_samples[-MAX_SAMPLES:]
            dec_c_add = 0
            if dec_val > 0 and c_tok > 0:
                dec_c_add = c_tok
                dec_tps = compute_tok_s(c_tok, dec_val)
                if dec_tps > 0.0:
                    dec_tok_s_samples.append(dec_tps)
                    dec_tok_s_samples = dec_tok_s_samples[-MAX_SAMPLES:]

            samples_json = json.dumps(samples)
            tok_s_samples_json = json.dumps(tok_s_samples)
            ttft_samples_json = json.dumps(ttft_samples)
            dec_tok_s_samples_json = json.dumps(dec_tok_s_samples)

            ok_req_add = 1 if is_ok_sample else 0
            ok_c_add = c_tok if is_ok_sample else 0
            ok_lat_add = lat if is_ok_sample else 0
            ttft_cnt_add = 1 if ttft_val > 0 else 0
            dec_lat_add = dec_val if dec_c_add > 0 else 0

            await self._db.execute(
                """
                INSERT INTO llm_token_usage_daily (
                    day, provider, model, channel, requests, error_requests, retry_requests,
                    dsml_fallbacks, prompt_tokens, completion_tokens, cached_tokens,
                    latency_ms_sum, latency_samples_json, estimated_cost_usd,
                    ok_requests, ok_completion_tokens, ok_latency_ms_sum, tok_s_samples_json,
                    ttft_ms_sum, ttft_count, ttft_samples_json,
                    decode_ms_sum, decode_completion_tokens, decode_tok_s_samples_json
                ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(day, provider, model, channel) DO UPDATE SET
                    requests = requests + 1,
                    error_requests = error_requests + excluded.error_requests,
                    retry_requests = retry_requests + excluded.retry_requests,
                    dsml_fallbacks = dsml_fallbacks + excluded.dsml_fallbacks,
                    prompt_tokens = prompt_tokens + excluded.prompt_tokens,
                    completion_tokens = completion_tokens + excluded.completion_tokens,
                    cached_tokens = cached_tokens + excluded.cached_tokens,
                    latency_ms_sum = latency_ms_sum + excluded.latency_ms_sum,
                    latency_samples_json = excluded.latency_samples_json,
                    estimated_cost_usd = estimated_cost_usd + excluded.estimated_cost_usd,
                    ok_requests = ok_requests + excluded.ok_requests,
                    ok_completion_tokens = ok_completion_tokens + excluded.ok_completion_tokens,
                    ok_latency_ms_sum = ok_latency_ms_sum + excluded.ok_latency_ms_sum,
                    tok_s_samples_json = excluded.tok_s_samples_json,
                    ttft_ms_sum = ttft_ms_sum + excluded.ttft_ms_sum,
                    ttft_count = ttft_count + excluded.ttft_count,
                    ttft_samples_json = excluded.ttft_samples_json,
                    decode_ms_sum = decode_ms_sum + excluded.decode_ms_sum,
                    decode_completion_tokens = decode_completion_tokens + excluded.decode_completion_tokens,
                    decode_tok_s_samples_json = excluded.decode_tok_s_samples_json
                """,
                (
                    day,
                    prov,
                    mod,
                    ch,
                    1 if error else 0,
                    1 if is_retry else 0,
                    1 if dsml_fallback else 0,
                    p_tok,
                    c_tok,
                    ca_tok,
                    lat,
                    samples_json,
                    cost,
                    ok_req_add,
                    ok_c_add,
                    ok_lat_add,
                    tok_s_samples_json,
                    ttft_val,
                    ttft_cnt_add,
                    ttft_samples_json,
                    dec_lat_add,
                    dec_c_add,
                    dec_tok_s_samples_json,
                ),
            )
            await self._db.commit()

    async def record_voice_perf(
        self,
        *,
        kind: str,
        backend: str,
        mode: str,
        latency_ms: float = 0.0,
        audio_duration_ms: int = 0,
        chars: int = 0,
        ttfa_ms: Optional[float] = None,
        tts_tokens: int = 0,
        tts_tok_s: float = 0.0,
        cache_hit: bool = False,
        error: bool = False,
    ) -> None:
        """Persist a TTS or STT performance sample into telemetry.db."""
        if self._db is None:
            return
        self._roll_day_if_needed()
        async with self._write_lock:
            await record_voice_perf_row(
                self._db,
                day=self._bg_day,
                kind=kind,
                backend=backend,
                mode=mode,
                latency_ms=latency_ms,
                audio_duration_ms=audio_duration_ms,
                chars=chars,
                ttfa_ms=ttfa_ms,
                tts_tokens=tts_tokens,
                tts_tok_s=tts_tok_s,
                cache_hit=cache_hit,
                error=error,
            )
            await self._db.commit()

    def reset_today_budget(self) -> Dict[str, Any]:
        self._roll_day_if_needed()
        self._bg_offset_tokens = self._bg_tokens_today
        self._bg_warned_80 = False
        self._bg_paused_100 = False
        self._bg_timestamps.clear()
        return self.budget_status()

    def budget_status(self) -> Dict[str, Any]:
        used = self._effective_bg_tokens_today()
        cap = self.background_daily_token_cap
        pct = round((used / max(1, cap)) * 100.0, 1)
        now_m = time.monotonic()
        recent_burst = sum(1 for ts in self._bg_timestamps if ts >= (now_m - 600.0))
        return {
            "day": self._bg_day or self._today_str(),
            "used_tokens": used,
            "cap_tokens": cap,
            "pct": pct,
            "warned_80": self._bg_warned_80,
            "paused_100": self._bg_paused_100,
            "burst_10m_count": recent_burst,
            "burst_10m_limit": self.background_burst_limit_10m,
            "kv_prefix_broken_count": self.kv_prefix_broken_count,
            "over_budget_count": self.over_budget_count,
        }

    async def get_token_usage(self, *, window: str = "1d") -> Dict[str, Any]:
        self._roll_day_if_needed()
        win = str(window or "1d").strip().lower()
        now_dt = self._now_fn()
        if win == "1d":
            min_day = now_dt.strftime("%Y-%m-%d")
        elif win == "7d":
            min_day = (now_dt - timedelta(days=6)).strftime("%Y-%m-%d")
        elif win == "30d":
            min_day = (now_dt - timedelta(days=29)).strftime("%Y-%m-%d")
        else:
            win = "all"
            min_day = "0000-01-01"

        rows: List[Any] = []
        voice_perf: Dict[str, Any] = {
            "tts": {"requests": 0, "error_requests": 0, "cache_hits": 0, "cache_hit_pct": 0.0, "chars_sum": 0, "audio_duration_ms_sum": 0, "latency_ms_sum": 0, "avg_latency_ms": 0.0, "p50_latency_ms": 0, "p95_latency_ms": 0, "avg_rtf": 0.0, "p95_rtf": 0.0, "avg_chars_per_sec": 0.0, "avg_ttfa_ms": 0.0, "avg_tok_s": 0.0, "p50_tok_s": 0.0, "tts_tokens_sum": 0},
            "stt": {"requests": 0, "error_requests": 0, "cache_hits": 0, "cache_hit_pct": 0.0, "chars_sum": 0, "audio_duration_ms_sum": 0, "latency_ms_sum": 0, "avg_latency_ms": 0.0, "p50_latency_ms": 0, "p95_latency_ms": 0, "avg_rtf": 0.0, "p95_rtf": 0.0, "avg_chars_per_sec": 0.0, "avg_ttfa_ms": 0.0, "avg_tok_s": 0.0, "p50_tok_s": 0.0, "tts_tokens_sum": 0},
            "breakdown": [],
        }
        if self._db is not None:
            async with self._db.execute(
                """
                SELECT provider, model, channel,
                       SUM(requests) AS requests,
                       SUM(error_requests) AS error_requests,
                       SUM(retry_requests) AS retry_requests,
                       SUM(dsml_fallbacks) AS dsml_fallbacks,
                       SUM(prompt_tokens) AS prompt_tokens,
                       SUM(completion_tokens) AS completion_tokens,
                       SUM(cached_tokens) AS cached_tokens,
                       SUM(latency_ms_sum) AS latency_ms_sum,
                       GROUP_CONCAT(latency_samples_json, '|') AS all_samples,
                       SUM(estimated_cost_usd) AS estimated_cost_usd,
                       SUM(ok_requests) AS ok_requests,
                       SUM(ok_completion_tokens) AS ok_completion_tokens,
                       SUM(ok_latency_ms_sum) AS ok_latency_ms_sum,
                       GROUP_CONCAT(tok_s_samples_json, '|') AS all_tok_s_samples,
                       SUM(ttft_ms_sum) AS ttft_ms_sum,
                       SUM(ttft_count) AS ttft_count,
                       GROUP_CONCAT(ttft_samples_json, '|') AS all_ttft_samples,
                       SUM(decode_ms_sum) AS decode_ms_sum,
                       SUM(decode_completion_tokens) AS decode_completion_tokens,
                       GROUP_CONCAT(decode_tok_s_samples_json, '|') AS all_decode_tok_s_samples
                FROM llm_token_usage_daily
                WHERE day >= ?
                GROUP BY provider, model, channel
                ORDER BY (SUM(prompt_tokens) + SUM(completion_tokens)) DESC
                """,
                (min_day,),
            ) as cur:
                rows = list(await cur.fetchall())
            voice_perf = await query_voice_perf(self._db, min_day=min_day)

        breakdown: List[Dict[str, Any]] = []
        provider_acc: Dict[str, Dict[str, Any]] = {}
        tot_req = tot_err = tot_retry = tot_dsml = tot_p = tot_c = tot_ca = 0
        tot_lat_sum = tot_ok_req = tot_ok_c = tot_ok_lat_sum = 0
        tot_ttft_sum = tot_ttft_cnt = tot_dec_ms = tot_dec_c = 0
        tot_cost = 0.0
        all_latencies: List[int] = []
        all_tok_s: List[float] = []
        all_ttft: List[int] = []
        all_dec_tok_s: List[float] = []

        for r in rows:
            prov_name = str(r["provider"])
            p = int(r["prompt_tokens"] or 0)
            c = int(r["completion_tokens"] or 0)
            ca = int(r["cached_tokens"] or 0)
            req = int(r["requests"] or 0)
            err = int(r["error_requests"] or 0)
            ret = int(r["retry_requests"] or 0)
            dsml = int(r["dsml_fallbacks"] or 0)
            lat_sum = int(r["latency_ms_sum"] or 0)
            ok_req = int(r["ok_requests"] or 0)
            ok_c = int(r["ok_completion_tokens"] or 0)
            ok_lat = int(r["ok_latency_ms_sum"] or 0)
            ttft_sum = int(r["ttft_ms_sum"] or 0)
            ttft_cnt = int(r["ttft_count"] or 0)
            dec_ms = int(r["decode_ms_sum"] or 0)
            dec_c = int(r["decode_completion_tokens"] or 0)
            cost = float(r["estimated_cost_usd"] or 0.0)

            lat_list: List[int] = sorted(int(x) for x in parse_samples_json(r["all_samples"]))
            tok_s_list: List[float] = sorted(parse_samples_json(r["all_tok_s_samples"], as_float=True))
            ttft_list: List[int] = sorted(int(x) for x in parse_samples_json(r["all_ttft_samples"]))
            dec_tps_list: List[float] = sorted(parse_samples_json(r["all_decode_tok_s_samples"], as_float=True))
            all_latencies.extend(lat_list)
            all_tok_s.extend(tok_s_list)
            all_ttft.extend(ttft_list)
            all_dec_tok_s.extend(dec_tps_list)
            p50 = int(round(percentile(lat_list, 0.50))) if lat_list else 0
            p95 = int(round(percentile(lat_list, 0.95))) if lat_list else 0
            kv_pct = round((ca / max(1, p)) * 100.0, 1) if p > 0 else 0.0
            spd = compute_llm_speed_fields(
                ok_requests=ok_req,
                ok_completion_tokens=ok_c,
                ok_latency_ms_sum=ok_lat,
                fallback_requests=req,
                fallback_error_requests=err,
                fallback_completion_tokens=c,
                fallback_latency_ms_sum=lat_sum,
                tok_s_samples=tok_s_list,
                ttft_ms_sum=ttft_sum,
                ttft_count=ttft_cnt,
                ttft_samples=ttft_list,
                decode_ms_sum=dec_ms,
                decode_completion_tokens=dec_c,
                decode_tok_s_samples=dec_tps_list,
            )

            breakdown.append({
                "provider": prov_name,
                "model": r["model"],
                "channel": r["channel"],
                "requests": req,
                "error_requests": err,
                "retry_requests": ret,
                "dsml_fallbacks": dsml,
                "prompt_tokens": p,
                "completion_tokens": c,
                "cached_tokens": ca,
                "total_tokens": p + c,
                "kv_cache_pct": kv_pct,
                "avg_latency_ms": spd["avg_latency_ms"],
                "p50_latency_ms": p50,
                "p95_latency_ms": p95,
                "avg_tok_s": spd["avg_tok_s"],
                "avg_sample_tok_s": spd["avg_sample_tok_s"],
                "p50_tok_s": spd["p50_tok_s"],
                "p95_tok_s": spd["p95_tok_s"],
                "ttft_sample_count": spd["ttft_sample_count"],
                "avg_ttft_ms": spd["avg_ttft_ms"],
                "p50_ttft_ms": spd["p50_ttft_ms"],
                "p95_ttft_ms": spd["p95_ttft_ms"],
                "avg_decode_tok_s": spd["avg_decode_tok_s"],
                "p50_decode_tok_s": spd["p50_decode_tok_s"],
                "p95_decode_tok_s": spd["p95_decode_tok_s"],
                "estimated_cost_usd": round(cost, 6),
            })

            pa = provider_acc.setdefault(prov_name, {
                "provider": prov_name,
                "requests": 0, "error_requests": 0, "retry_requests": 0, "dsml_fallbacks": 0,
                "prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0,
                "latency_ms_sum": 0, "ok_requests": 0, "ok_completion_tokens": 0, "ok_latency_ms_sum": 0,
                "ttft_ms_sum": 0, "ttft_count": 0, "decode_ms_sum": 0, "decode_completion_tokens": 0,
                "estimated_cost_usd": 0.0, "lat_samples": [], "tok_s_samples": [],
                "ttft_samples": [], "dec_tok_s_samples": [],
            })
            pa["requests"] += req
            pa["error_requests"] += err
            pa["retry_requests"] += ret
            pa["dsml_fallbacks"] += dsml
            pa["prompt_tokens"] += p
            pa["completion_tokens"] += c
            pa["cached_tokens"] += ca
            pa["latency_ms_sum"] += lat_sum
            pa["ok_requests"] += ok_req
            pa["ok_completion_tokens"] += ok_c
            pa["ok_latency_ms_sum"] += ok_lat
            pa["ttft_ms_sum"] += ttft_sum
            pa["ttft_count"] += ttft_cnt
            pa["decode_ms_sum"] += dec_ms
            pa["decode_completion_tokens"] += dec_c
            pa["estimated_cost_usd"] += cost
            pa["lat_samples"].extend(lat_list)
            pa["tok_s_samples"].extend(tok_s_list)
            pa["ttft_samples"].extend(ttft_list)
            pa["dec_tok_s_samples"].extend(dec_tps_list)

            tot_req += req
            tot_err += err
            tot_retry += ret
            tot_dsml += dsml
            tot_p += p
            tot_c += c
            tot_ca += ca
            tot_lat_sum += lat_sum
            tot_ok_req += ok_req
            tot_ok_c += ok_c
            tot_ok_lat_sum += ok_lat
            tot_ttft_sum += ttft_sum
            tot_ttft_cnt += ttft_cnt
            tot_dec_ms += dec_ms
            tot_dec_c += dec_c
            tot_cost += cost

        by_provider: List[Dict[str, Any]] = []
        for pa in provider_acc.values():
            ls = sorted(pa.pop("lat_samples"))
            ts = sorted(pa.pop("tok_s_samples"))
            tf_s = sorted(pa.pop("ttft_samples"))
            dc_s = sorted(pa.pop("dec_tok_s_samples"))
            p_spd = compute_llm_speed_fields(
                ok_requests=pa["ok_requests"],
                ok_completion_tokens=pa["ok_completion_tokens"],
                ok_latency_ms_sum=pa["ok_latency_ms_sum"],
                fallback_requests=pa["requests"],
                fallback_error_requests=pa["error_requests"],
                fallback_completion_tokens=pa["completion_tokens"],
                fallback_latency_ms_sum=pa["latency_ms_sum"],
                tok_s_samples=ts,
                ttft_ms_sum=pa["ttft_ms_sum"],
                ttft_count=pa["ttft_count"],
                ttft_samples=tf_s,
                decode_ms_sum=pa["decode_ms_sum"],
                decode_completion_tokens=pa["decode_completion_tokens"],
                decode_tok_s_samples=dc_s,
            )
            p_req = pa["requests"]
            p_in = pa["prompt_tokens"]
            by_provider.append({
                "provider": pa["provider"],
                "requests": p_req,
                "error_requests": pa["error_requests"],
                "error_rate_pct": round((pa["error_requests"] / max(1, p_req)) * 100.0, 1) if p_req > 0 else 0.0,
                "retry_requests": pa["retry_requests"],
                "dsml_fallbacks": pa["dsml_fallbacks"],
                "prompt_tokens": p_in,
                "completion_tokens": pa["completion_tokens"],
                "cached_tokens": pa["cached_tokens"],
                "total_tokens": p_in + pa["completion_tokens"],
                "kv_cache_pct": round((pa["cached_tokens"] / max(1, p_in)) * 100.0, 1) if p_in > 0 else 0.0,
                "avg_latency_ms": p_spd["avg_latency_ms"],
                "p50_latency_ms": int(round(percentile(ls, 0.50))) if ls else 0,
                "p95_latency_ms": int(round(percentile(ls, 0.95))) if ls else 0,
                "avg_tok_s": p_spd["avg_tok_s"],
                "avg_sample_tok_s": p_spd["avg_sample_tok_s"],
                "p50_tok_s": p_spd["p50_tok_s"],
                "p95_tok_s": p_spd["p95_tok_s"],
                "ttft_sample_count": p_spd["ttft_sample_count"],
                "avg_ttft_ms": p_spd["avg_ttft_ms"],
                "p50_ttft_ms": p_spd["p50_ttft_ms"],
                "p95_ttft_ms": p_spd["p95_ttft_ms"],
                "avg_decode_tok_s": p_spd["avg_decode_tok_s"],
                "p50_decode_tok_s": p_spd["p50_decode_tok_s"],
                "p95_decode_tok_s": p_spd["p95_decode_tok_s"],
                "estimated_cost_usd": round(pa["estimated_cost_usd"], 6),
            })
        by_provider.sort(key=lambda item: (item["requests"], item["total_tokens"]), reverse=True)

        all_latencies.sort()
        all_tok_s.sort()
        all_ttft.sort()
        all_dec_tok_s.sort()
        tot_spd = compute_llm_speed_fields(
            ok_requests=tot_ok_req,
            ok_completion_tokens=tot_ok_c,
            ok_latency_ms_sum=tot_ok_lat_sum,
            fallback_requests=tot_req,
            fallback_error_requests=tot_err,
            fallback_completion_tokens=tot_c,
            fallback_latency_ms_sum=tot_lat_sum,
            tok_s_samples=all_tok_s,
            ttft_ms_sum=tot_ttft_sum,
            ttft_count=tot_ttft_cnt,
            ttft_samples=all_ttft,
            decode_ms_sum=tot_dec_ms,
            decode_completion_tokens=tot_dec_c,
            decode_tok_s_samples=all_dec_tok_s,
        )
        return {
            "status": "ok",
            "window": win,
            "totals": {
                "requests": tot_req,
                "error_requests": tot_err,
                "retry_requests": tot_retry,
                "dsml_fallbacks": tot_dsml,
                "prompt_tokens": tot_p,
                "completion_tokens": tot_c,
                "cached_tokens": tot_ca,
                "total_tokens": tot_p + tot_c,
                "kv_cache_pct": round((tot_ca / max(1, tot_p)) * 100.0, 1) if tot_p > 0 else 0.0,
                "avg_latency_ms": tot_spd["avg_latency_ms"],
                "p50_latency_ms": int(round(percentile(all_latencies, 0.50))) if all_latencies else 0,
                "p95_latency_ms": int(round(percentile(all_latencies, 0.95))) if all_latencies else 0,
                "avg_tok_s": tot_spd["avg_tok_s"],
                "avg_sample_tok_s": tot_spd["avg_sample_tok_s"],
                "p50_tok_s": tot_spd["p50_tok_s"],
                "p95_tok_s": tot_spd["p95_tok_s"],
                "ttft_sample_count": tot_spd["ttft_sample_count"],
                "avg_ttft_ms": tot_spd["avg_ttft_ms"],
                "p50_ttft_ms": tot_spd["p50_ttft_ms"],
                "p95_ttft_ms": tot_spd["p95_ttft_ms"],
                "avg_decode_tok_s": tot_spd["avg_decode_tok_s"],
                "p50_decode_tok_s": tot_spd["p50_decode_tok_s"],
                "p95_decode_tok_s": tot_spd["p95_decode_tok_s"],
                "estimated_cost_usd": round(tot_cost, 6),
            },
            "by_provider": by_provider,
            "breakdown": breakdown,
            "voice_perf": voice_perf,
            "session": dict(self.session_tokens),
            "background_budget": self.budget_status(),
            "last_prompt_audit": dict(self.last_prompt_audit),
        }

    async def get_generation_speed(self, *, window: str = "1d") -> Dict[str, Any]:
        """Return compact LLM/provider/TTS/STT generation speed summary for dashboards."""
        usage = await self.get_token_usage(window=window)
        return {
            "status": "ok",
            "window": usage["window"],
            "llm": {
                "totals": usage["totals"],
                "by_provider": usage["by_provider"],
                "breakdown": usage["breakdown"],
            },
            "voice": usage["voice_perf"],
        }


def llm_audit_router(
    audit_provider: Callable[[], Optional[LLMPromptAudit]],
    *,
    loop_provider: Optional[Callable[[], Any]] = None,
    watchdog_provider: Optional[Callable[[], Any]] = None,
    supervisor_provider: Optional[Callable[[], Any]] = None,
    notice_provider: Optional[Callable[[], Any]] = None,
    config_provider: Optional[Callable[[], Any]] = None,
) -> APIRouter:
    router = APIRouter(tags=["llm_audit", "hygiene"])

    def _audit() -> LLMPromptAudit:
        obj = audit_provider() if callable(audit_provider) else audit_provider
        if obj is None:
            raise HTTPException(status_code=503, detail="Модуль аудита LLM недоступен")
        return obj

    @router.get("/api/llm/token-usage")
    async def get_llm_token_usage(window: str = Query(default="1d", pattern=r"^(1d|7d|30d|all)$")):
        audit = _audit()
        return await audit.get_token_usage(window=window)

    @router.get("/api/observability/generation-speed")
    async def get_generation_speed(window: str = Query(default="1d", pattern=r"^(1d|7d|30d|all)$")):
        audit = _audit()
        return await audit.get_generation_speed(window=window)

    @router.post("/api/llm/budget/reset-today")
    async def reset_llm_today_budget():
        audit = _audit()
        return {"status": "ok", "background_budget": audit.reset_today_budget()}

    def _settings_snapshot(
        audit: Optional[LLMPromptAudit],
        loop: Any,
        wd: Any,
        nq: Any,
        cfg: Any,
    ) -> Dict[str, Any]:
        hyg_cfg = getattr(cfg, "hygiene", None)
        return {
            "tainted_policy": getattr(loop, "tainted_policy", getattr(hyg_cfg, "tainted_policy", "balanced")),
            "on_deadlock": getattr(wd, "on_deadlock", getattr(getattr(cfg, "watchdog", None), "on_deadlock", "health_503")),
            "monika_mentions_critical_tech": getattr(
                nq,
                "monika_mentions_critical_tech",
                getattr(getattr(cfg, "notices", None), "monika_mentions_critical_tech", True),
            ),
            "background_daily_token_cap": getattr(
                audit,
                "background_daily_token_cap",
                getattr(hyg_cfg, "background_daily_token_cap", DEFAULT_BACKGROUND_DAILY_TOKEN_CAP),
            ),
            "background_burst_limit_10m": getattr(
                audit,
                "background_burst_limit_10m",
                getattr(hyg_cfg, "background_burst_limit_10m", 30),
            ),
            "prompt_budget_tokens": getattr(
                audit,
                "prompt_budget_tokens",
                getattr(hyg_cfg, "prompt_budget_tokens", DEFAULT_PROMPT_BUDGET_TOKENS),
            ),
            "local_prompt_budget_tokens": getattr(
                audit,
                "local_prompt_budget_tokens",
                getattr(hyg_cfg, "local_prompt_budget_tokens", DEFAULT_LOCAL_PROMPT_BUDGET_TOKENS),
            ),
            "deep_research_prompt_budget_tokens": getattr(
                audit,
                "deep_research_prompt_budget_tokens",
                getattr(hyg_cfg, "deep_research_prompt_budget_tokens", DEFAULT_DEEP_RESEARCH_PROMPT_BUDGET_TOKENS),
            ),
            "deep_research_daily_subquota_ratio": getattr(
                audit,
                "deep_research_daily_subquota_ratio",
                getattr(hyg_cfg, "deep_research_daily_subquota_ratio", DEFAULT_DEEP_RESEARCH_DAILY_SUBQUOTA_RATIO),
            ),
        }

    @router.get("/api/hygiene/status")
    async def get_hygiene_status():
        audit = audit_provider() if callable(audit_provider) else audit_provider
        loop = loop_provider() if callable(loop_provider) else loop_provider
        wd = watchdog_provider() if callable(watchdog_provider) else watchdog_provider
        sup = supervisor_provider() if callable(supervisor_provider) else supervisor_provider
        nq = notice_provider() if callable(notice_provider) else notice_provider
        cfg = config_provider() if callable(config_provider) else config_provider

        usage = await audit.get_token_usage(window="1d") if audit is not None else {}
        hyg = loop.hygiene_snapshot() if (loop is not None and hasattr(loop, "hygiene_snapshot")) else {}
        wd_snap = wd.snapshot() if wd is not None else {"enabled": False}
        sup_snap = sup.snapshot() if sup is not None else {"count": 0, "degraded_count": 0, "tasks": []}

        badge = "ok"
        if (
            wd_snap.get("deadlocked")
            or sup_snap.get("degraded_count", 0) > 0
            or bool((hyg.get("leak_telemetry") or {}).get("high_leak_models"))
        ):
            badge = "critical"
        elif (
            wd_snap.get("warnings", 0) > 0
            or (usage.get("background_budget") or {}).get("warned_80")
            or (usage.get("background_budget") or {}).get("kv_prefix_broken_count", 0) > 0
        ):
            badge = "warn"

        return {
            "status": "ok",
            "badge": badge,
            "watchdog": wd_snap,
            "supervisor": sup_snap,
            "hygiene": hyg,
            "token_usage_1d": usage,
            "settings": _settings_snapshot(audit, loop, wd, nq, cfg),
        }

    @router.post("/api/hygiene/settings")
    async def update_hygiene_settings(patch: HygieneSettingsPatch = Body(...)):
        audit = audit_provider() if callable(audit_provider) else audit_provider
        loop = loop_provider() if callable(loop_provider) else loop_provider
        wd = watchdog_provider() if callable(watchdog_provider) else watchdog_provider
        nq = notice_provider() if callable(notice_provider) else notice_provider
        cfg = config_provider() if callable(config_provider) else config_provider

        if patch.tainted_policy is not None:
            if loop is not None:
                loop.tainted_policy = patch.tainted_policy
            if cfg is not None and hasattr(cfg, "hygiene"):
                cfg.hygiene.tainted_policy = patch.tainted_policy
        if patch.on_deadlock is not None:
            if wd is not None:
                wd.on_deadlock = patch.on_deadlock
            if cfg is not None and hasattr(cfg, "watchdog"):
                cfg.watchdog.on_deadlock = patch.on_deadlock
        if patch.monika_mentions_critical_tech is not None:
            if nq is not None:
                nq.monika_mentions_critical_tech = bool(patch.monika_mentions_critical_tech)
            if cfg is not None and hasattr(cfg, "notices"):
                cfg.notices.monika_mentions_critical_tech = bool(patch.monika_mentions_critical_tech)
        if any(
            v is not None
            for v in (
                patch.background_daily_token_cap,
                patch.background_burst_limit_10m,
                patch.prompt_budget_tokens,
                patch.local_prompt_budget_tokens,
                patch.deep_research_prompt_budget_tokens,
                patch.deep_research_daily_subquota_ratio,
            )
        ):
            if audit is not None:
                audit.update_budget_limits(
                    background_daily_token_cap=patch.background_daily_token_cap,
                    background_burst_limit_10m=patch.background_burst_limit_10m,
                    prompt_budget_tokens=patch.prompt_budget_tokens,
                    local_prompt_budget_tokens=patch.local_prompt_budget_tokens,
                    deep_research_prompt_budget_tokens=patch.deep_research_prompt_budget_tokens,
                    deep_research_daily_subquota_ratio=patch.deep_research_daily_subquota_ratio,
                )
            if patch.prompt_budget_tokens is not None and loop is not None and hasattr(loop, "prompt_assembler"):
                try:
                    loop.prompt_assembler.max_prompt_tokens = max(2048, int(patch.prompt_budget_tokens))
                except Exception:
                    pass
            if cfg is not None and hasattr(cfg, "hygiene"):
                if patch.background_daily_token_cap is not None:
                    cfg.hygiene.background_daily_token_cap = int(patch.background_daily_token_cap)
                if patch.background_burst_limit_10m is not None:
                    cfg.hygiene.background_burst_limit_10m = int(patch.background_burst_limit_10m)
                if patch.prompt_budget_tokens is not None:
                    cfg.hygiene.prompt_budget_tokens = int(patch.prompt_budget_tokens)
                if patch.local_prompt_budget_tokens is not None and hasattr(cfg.hygiene, "local_prompt_budget_tokens"):
                    cfg.hygiene.local_prompt_budget_tokens = int(patch.local_prompt_budget_tokens)
                if patch.deep_research_prompt_budget_tokens is not None and hasattr(cfg.hygiene, "deep_research_prompt_budget_tokens"):
                    cfg.hygiene.deep_research_prompt_budget_tokens = int(patch.deep_research_prompt_budget_tokens)
                if patch.deep_research_daily_subquota_ratio is not None and hasattr(cfg.hygiene, "deep_research_daily_subquota_ratio"):
                    cfg.hygiene.deep_research_daily_subquota_ratio = float(patch.deep_research_daily_subquota_ratio)

        saved_settings = _settings_snapshot(audit, loop, wd, nq, cfg)
        if audit is not None and hasattr(audit, "save_persisted_settings"):
            audit.save_persisted_settings(saved_settings)

        return {
            "status": "ok",
            "settings": saved_settings,
            "background_budget": audit.budget_status() if audit is not None else {},
        }

    return router
