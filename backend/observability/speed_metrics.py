"""Shared helpers for LLM/TTS/STT generation speed metrics and voice_perf_daily storage."""
from __future__ import annotations

import json
import struct
from typing import Any, Dict, List, Optional, Sequence

import aiosqlite

# Additive columns added to llm_token_usage_daily for honest speed stats.
LLM_SPEED_COLUMNS: tuple[tuple[str, str], ...] = (
    ("ok_requests", "INTEGER NOT NULL DEFAULT 0"),
    ("ok_completion_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("ok_latency_ms_sum", "INTEGER NOT NULL DEFAULT 0"),
    ("tok_s_samples_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("ttft_ms_sum", "INTEGER NOT NULL DEFAULT 0"),
    ("ttft_count", "INTEGER NOT NULL DEFAULT 0"),
    ("ttft_samples_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("decode_ms_sum", "INTEGER NOT NULL DEFAULT 0"),
    ("decode_completion_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("decode_tok_s_samples_json", "TEXT NOT NULL DEFAULT '[]'"),
)

VOICE_PERF_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS voice_perf_daily (
    day TEXT NOT NULL,
    kind TEXT NOT NULL,
    backend TEXT NOT NULL,
    mode TEXT NOT NULL,
    requests INTEGER NOT NULL DEFAULT 0,
    error_requests INTEGER NOT NULL DEFAULT 0,
    cache_hits INTEGER NOT NULL DEFAULT 0,
    chars_sum INTEGER NOT NULL DEFAULT 0,
    audio_duration_ms_sum INTEGER NOT NULL DEFAULT 0,
    latency_ms_sum INTEGER NOT NULL DEFAULT 0,
    ttfa_ms_sum INTEGER NOT NULL DEFAULT 0,
    ttfa_count INTEGER NOT NULL DEFAULT 0,
    tts_tokens_sum INTEGER NOT NULL DEFAULT 0,
    tts_tokens_latency_ms_sum INTEGER NOT NULL DEFAULT 0,
    latency_samples_json TEXT NOT NULL DEFAULT '[]',
    rtf_samples_json TEXT NOT NULL DEFAULT '[]',
    tok_s_samples_json TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (day, kind, backend, mode)
)
"""

MAX_SAMPLES = 100


def percentile(sorted_vals: Sequence[float], q: float) -> float:
    """Return nearest-rank percentile from an already-sorted sequence."""
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    if q <= 0.0:
        return float(sorted_vals[0])
    if q >= 1.0:
        return float(sorted_vals[-1])
    idx = min(n - 1, max(0, int(n * q)))
    return float(sorted_vals[idx])


def parse_samples_json(raw_concat: Any, *, as_float: bool = False) -> List[float]:
    """Parse one or pipe-concatenated JSON arrays of numeric samples."""
    out: List[float] = []
    if not raw_concat:
        return out
    for chunk in str(raw_concat).split("|"):
        text = chunk.strip()
        if not text:
            continue
        try:
            loaded = json.loads(text)
        except Exception:
            continue
        if not isinstance(loaded, list):
            continue
        for x in loaded:
            if isinstance(x, (int, float)) and x == x:  # filter NaN
                out.append(float(x) if as_float else float(int(x)))
    return out


def compute_tok_s(completion_tokens: int, latency_ms: float) -> float:
    """Compute effective completion tokens per second."""
    c_tok = max(0, int(completion_tokens or 0))
    lat_ms = float(latency_ms or 0.0)
    if c_tok <= 0 or lat_ms <= 0.0:
        return 0.0
    return round(c_tok / (lat_ms / 1000.0), 2)


def compute_llm_speed_fields(
    *,
    ok_requests: int,
    ok_completion_tokens: int,
    ok_latency_ms_sum: int,
    fallback_requests: int,
    fallback_error_requests: int,
    fallback_completion_tokens: int,
    fallback_latency_ms_sum: int,
    tok_s_samples: Sequence[float],
    ttft_ms_sum: int = 0,
    ttft_count: int = 0,
    ttft_samples: Sequence[float] = (),
    decode_ms_sum: int = 0,
    decode_completion_tokens: int = 0,
    decode_tok_s_samples: Sequence[float] = (),
) -> Dict[str, float]:
    """Compute avg_latency_ms, weighted avg_tok_s, sample avg/p50/p95 tok_s, TTFT, and decode tok/s."""
    if ok_requests > 0:
        eff_req = ok_requests
        eff_c_tok = ok_completion_tokens
        eff_lat_sum = ok_latency_ms_sum
    else:
        eff_req = max(0, fallback_requests - fallback_error_requests)
        eff_c_tok = max(0, fallback_completion_tokens)
        eff_lat_sum = max(0, fallback_latency_ms_sum)

    avg_latency_ms = round(eff_lat_sum / eff_req, 1) if eff_req > 0 and eff_lat_sum > 0 else 0.0
    avg_tok_s = round(eff_c_tok / (eff_lat_sum / 1000.0), 1) if eff_c_tok > 0 and eff_lat_sum > 0 else 0.0

    vals = sorted(float(x) for x in tok_s_samples if x > 0)
    avg_sample_tok_s = round(sum(vals) / len(vals), 1) if vals else avg_tok_s
    p50_tok_s = round(percentile(vals, 0.50), 1) if vals else avg_tok_s
    p95_tok_s = round(percentile(vals, 0.95), 1) if vals else avg_tok_s

    ttft_vals = sorted(float(x) for x in ttft_samples if x > 0)
    avg_ttft_ms = round(ttft_ms_sum / ttft_count, 1) if ttft_count > 0 and ttft_ms_sum > 0 else 0.0
    p50_ttft_ms = round(percentile(ttft_vals, 0.50), 1) if ttft_vals else avg_ttft_ms
    p95_ttft_ms = round(percentile(ttft_vals, 0.95), 1) if ttft_vals else avg_ttft_ms

    dec_vals = sorted(float(x) for x in decode_tok_s_samples if x > 0)
    avg_decode_tok_s = (
        round(decode_completion_tokens / (decode_ms_sum / 1000.0), 1)
        if decode_completion_tokens > 0 and decode_ms_sum > 0
        else (round(sum(dec_vals) / len(dec_vals), 1) if dec_vals else 0.0)
    )
    p50_decode_tok_s = round(percentile(dec_vals, 0.50), 1) if dec_vals else avg_decode_tok_s
    p95_decode_tok_s = round(percentile(dec_vals, 0.95), 1) if dec_vals else avg_decode_tok_s

    return {
        "avg_latency_ms": avg_latency_ms,
        "avg_tok_s": avg_tok_s,
        "avg_sample_tok_s": avg_sample_tok_s,
        "p50_tok_s": p50_tok_s,
        "p95_tok_s": p95_tok_s,
        "ttft_sample_count": int(ttft_count),
        "avg_ttft_ms": avg_ttft_ms,
        "p50_ttft_ms": p50_ttft_ms,
        "p95_ttft_ms": p95_ttft_ms,
        "avg_decode_tok_s": avg_decode_tok_s,
        "p50_decode_tok_s": p50_decode_tok_s,
        "p95_decode_tok_s": p95_decode_tok_s,
    }


def parse_wav_duration_ms(audio_bytes: Optional[bytes]) -> int:
    """Safely parse RIFF/WAVE duration in ms without assuming a fixed 44-byte header."""
    if not audio_bytes or len(audio_bytes) < 44:
        return 0
    if audio_bytes[:4] != b"RIFF" or audio_bytes[8:12] != b"WAVE":
        return 0

    pos = 12
    total_len = len(audio_bytes)
    byte_rate = 0
    data_size = 0
    while pos + 8 <= total_len:
        chunk_id = audio_bytes[pos : pos + 4]
        chunk_size = struct.unpack_from("<I", audio_bytes, pos + 4)[0]
        chunk_data_start = pos + 8
        if chunk_id == b"fmt " and chunk_size >= 16 and chunk_data_start + 12 <= total_len:
            byte_rate = struct.unpack_from("<I", audio_bytes, chunk_data_start + 8)[0]
        elif chunk_id == b"data":
            # Streaming WAV headers often write 0xFFFFFFFF or 0; fall back to actual remaining bytes.
            if chunk_size in (0, 0xFFFFFFFF) or chunk_data_start + chunk_size > total_len:
                data_size = max(0, total_len - chunk_data_start)
            else:
                data_size = chunk_size
            break
        # RIFF chunks are word-aligned (padded to even byte boundary).
        step = chunk_size + (chunk_size & 1)
        pos = chunk_data_start + step
        if step == 0 and chunk_id != b"data":
            break

    if byte_rate <= 0 or data_size <= 0:
        return 0
    dur_ms = int(round((data_size / float(byte_rate)) * 1000.0))
    return max(0, dur_ms)


def extract_tts_header_metrics(headers: Any) -> Dict[str, Any]:
    """Read optional token/duration headers emitted by Qwen3-TTS or compatible servers."""
    out: Dict[str, Any] = {"tokens": 0, "tok_per_sec": 0.0, "audio_duration_ms": 0}
    if headers is None or not hasattr(headers, "get"):
        return out
    for key in ("x-tts-tokens", "x-audio-tokens"):
        raw = headers.get(key)
        if raw:
            try:
                out["tokens"] = max(0, int(float(str(raw).strip())))
                break
            except (TypeError, ValueError):
                pass
    raw_tps = headers.get("x-tts-tok-per-sec") or headers.get("x-tts-tps")
    if raw_tps:
        try:
            out["tok_per_sec"] = max(0.0, round(float(str(raw_tps).strip()), 2))
        except (TypeError, ValueError):
            pass
    raw_dur = headers.get("x-tts-audio-duration-ms") or headers.get("x-audio-duration-ms")
    if raw_dur:
        try:
            out["audio_duration_ms"] = max(0, int(round(float(str(raw_dur).strip()))))
        except (TypeError, ValueError):
            pass
    return out


async def ensure_speed_schema(conn: aiosqlite.Connection) -> None:
    """Idempotently add LLM speed columns and create voice_perf_daily table."""
    async with conn.execute("PRAGMA table_info(llm_token_usage_daily)") as cur:
        existing_cols = {str(r[1]) for r in await cur.fetchall()}
    for col_name, col_def in LLM_SPEED_COLUMNS:
        if col_name not in existing_cols:
            await conn.execute(f"ALTER TABLE llm_token_usage_daily ADD COLUMN {col_name} {col_def}")
    await conn.execute(VOICE_PERF_SCHEMA_SQL)


async def record_voice_perf_row(
    conn: aiosqlite.Connection,
    *,
    day: str,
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
    """Upsert a single TTS or STT measurement into voice_perf_daily."""
    k = "stt" if str(kind).lower() == "stt" else "tts"
    bk = (str(backend or "unknown").strip().lower() or "unknown")[:48]
    md = (str(mode or "batch").strip().lower() or "batch")[:24]
    lat = max(0, int(round(latency_ms or 0.0)))
    dur = max(0, int(audio_duration_ms or 0))
    ch = max(0, int(chars or 0))
    ttfa = max(0, int(round(ttfa_ms))) if ttfa_ms is not None and ttfa_ms > 0 else 0
    toks = max(0, int(tts_tokens or 0))
    eff_tok_s = float(tts_tok_s or 0.0)
    if eff_tok_s <= 0.0 and toks > 0 and lat > 0 and not error and not cache_hit:
        eff_tok_s = round(toks / (lat / 1000.0), 2)

    cur = await conn.execute(
        """
        SELECT latency_samples_json, rtf_samples_json, tok_s_samples_json
        FROM voice_perf_daily
        WHERE day = ? AND kind = ? AND backend = ? AND mode = ?
        """,
        (day, k, bk, md),
    )
    row = await cur.fetchone()
    lat_samples = parse_samples_json(row[0]) if row else []
    rtf_samples = parse_samples_json(row[1], as_float=True) if row else []
    tok_samples = parse_samples_json(row[2], as_float=True) if row else []

    if not error and not cache_hit:
        if lat > 0:
            lat_samples.append(lat)
            lat_samples = lat_samples[-MAX_SAMPLES:]
            if dur > 0:
                rtf_samples.append(round(lat / float(dur), 3))
                rtf_samples = rtf_samples[-MAX_SAMPLES:]
        if eff_tok_s > 0.0:
            tok_samples.append(round(eff_tok_s, 2))
            tok_samples = tok_samples[-MAX_SAMPLES:]

    ok_lat_add = lat if (not error and not cache_hit and lat > 0) else 0
    ok_dur_add = dur if (not error and not cache_hit and dur > 0) else 0
    ok_ch_add = ch if (not error and not cache_hit) else 0
    ttfa_add = ttfa if (not error and not cache_hit and ttfa > 0) else 0
    ttfa_cnt = 1 if ttfa_add > 0 else 0
    tok_add = toks if (not error and not cache_hit and toks > 0) else 0
    tok_lat_add = lat if (tok_add > 0 and lat > 0) else 0

    await conn.execute(
        """
        INSERT INTO voice_perf_daily (
            day, kind, backend, mode, requests, error_requests, cache_hits,
            chars_sum, audio_duration_ms_sum, latency_ms_sum,
            ttfa_ms_sum, ttfa_count, tts_tokens_sum, tts_tokens_latency_ms_sum,
            latency_samples_json, rtf_samples_json, tok_s_samples_json
        ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(day, kind, backend, mode) DO UPDATE SET
            requests = requests + 1,
            error_requests = error_requests + excluded.error_requests,
            cache_hits = cache_hits + excluded.cache_hits,
            chars_sum = chars_sum + excluded.chars_sum,
            audio_duration_ms_sum = audio_duration_ms_sum + excluded.audio_duration_ms_sum,
            latency_ms_sum = latency_ms_sum + excluded.latency_ms_sum,
            ttfa_ms_sum = ttfa_ms_sum + excluded.ttfa_ms_sum,
            ttfa_count = ttfa_count + excluded.ttfa_count,
            tts_tokens_sum = tts_tokens_sum + excluded.tts_tokens_sum,
            tts_tokens_latency_ms_sum = tts_tokens_latency_ms_sum + excluded.tts_tokens_latency_ms_sum,
            latency_samples_json = excluded.latency_samples_json,
            rtf_samples_json = excluded.rtf_samples_json,
            tok_s_samples_json = excluded.tok_s_samples_json
        """,
        (
            day,
            k,
            bk,
            md,
            1 if error else 0,
            1 if cache_hit else 0,
            ok_ch_add,
            ok_dur_add,
            ok_lat_add,
            ttfa_add,
            ttfa_cnt,
            tok_add,
            tok_lat_add,
            json.dumps([int(x) for x in lat_samples]),
            json.dumps(rtf_samples),
            json.dumps(tok_samples),
        ),
    )


async def query_voice_perf(conn: aiosqlite.Connection, *, min_day: str) -> Dict[str, Any]:
    """Aggregate TTS and STT speed metrics since `min_day` (inclusive YYYY-MM-DD)."""
    async with conn.execute(
        """
        SELECT kind, backend, mode,
               SUM(requests) AS requests,
               SUM(error_requests) AS error_requests,
               SUM(cache_hits) AS cache_hits,
               SUM(chars_sum) AS chars_sum,
               SUM(audio_duration_ms_sum) AS audio_duration_ms_sum,
               SUM(latency_ms_sum) AS latency_ms_sum,
               SUM(ttfa_ms_sum) AS ttfa_ms_sum,
               SUM(ttfa_count) AS ttfa_count,
               SUM(tts_tokens_sum) AS tts_tokens_sum,
               SUM(tts_tokens_latency_ms_sum) AS tts_tokens_latency_ms_sum,
               GROUP_CONCAT(latency_samples_json, '|') AS all_lat,
               GROUP_CONCAT(rtf_samples_json, '|') AS all_rtf,
               GROUP_CONCAT(tok_s_samples_json, '|') AS all_tok_s
        FROM voice_perf_daily
        WHERE day >= ?
        GROUP BY kind, backend, mode
        ORDER BY kind ASC, SUM(requests) DESC
        """,
        (min_day,),
    ) as cur:
        rows = list(await cur.fetchall())

    def _empty_bucket() -> Dict[str, Any]:
        return {
            "requests": 0,
            "error_requests": 0,
            "cache_hits": 0,
            "cache_hit_pct": 0.0,
            "chars_sum": 0,
            "audio_duration_ms_sum": 0,
            "latency_ms_sum": 0,
            "avg_latency_ms": 0.0,
            "p50_latency_ms": 0,
            "p95_latency_ms": 0,
            "avg_rtf": 0.0,
            "p95_rtf": 0.0,
            "avg_chars_per_sec": 0.0,
            "avg_ttfa_ms": 0.0,
            "avg_tok_s": 0.0,
            "p50_tok_s": 0.0,
            "tts_tokens_sum": 0,
            "_lat_samples": [],
            "_rtf_samples": [],
            "_tok_samples": [],
            "_ttfa_sum": 0,
            "_ttfa_cnt": 0,
            "_tok_lat_sum": 0,
        }

    buckets: Dict[str, Dict[str, Any]] = {"tts": _empty_bucket(), "stt": _empty_bucket()}
    breakdown: List[Dict[str, Any]] = []

    for r in rows:
        k = "stt" if str(r[0]) == "stt" else "tts"
        bk, md = str(r[1]), str(r[2])
        req = int(r[3] or 0)
        err = int(r[4] or 0)
        hits = int(r[5] or 0)
        chars = int(r[6] or 0)
        dur = int(r[7] or 0)
        lat_sum = int(r[8] or 0)
        ttfa_sum = int(r[9] or 0)
        ttfa_cnt = int(r[10] or 0)
        toks = int(r[11] or 0)
        tok_lat_sum = int(r[12] or 0)
        lat_s = sorted(parse_samples_json(r[13]))
        rtf_s = sorted(parse_samples_json(r[14], as_float=True))
        tok_s = sorted(parse_samples_json(r[15], as_float=True))

        non_cache_ok = max(0, req - err - hits)
        avg_lat = round(lat_sum / non_cache_ok, 1) if non_cache_ok > 0 and lat_sum > 0 else 0.0
        avg_rtf = round(lat_sum / float(dur), 3) if dur > 0 and lat_sum > 0 else 0.0
        avg_cps = round(chars / (lat_sum / 1000.0), 1) if chars > 0 and lat_sum > 0 else 0.0
        avg_ttfa = round(ttfa_sum / ttfa_cnt, 1) if ttfa_cnt > 0 else 0.0
        avg_tps = (
            round(toks / (tok_lat_sum / 1000.0), 1)
            if toks > 0 and tok_lat_sum > 0
            else (round(sum(tok_s) / len(tok_s), 1) if tok_s else 0.0)
        )

        breakdown.append({
            "kind": k,
            "backend": bk,
            "mode": md,
            "requests": req,
            "error_requests": err,
            "cache_hits": hits,
            "cache_hit_pct": round((hits / max(1, req)) * 100.0, 1) if req > 0 else 0.0,
            "chars_sum": chars,
            "audio_duration_ms_sum": dur,
            "avg_latency_ms": avg_lat,
            "p50_latency_ms": int(round(percentile(lat_s, 0.50))) if lat_s else 0,
            "p95_latency_ms": int(round(percentile(lat_s, 0.95))) if lat_s else 0,
            "avg_rtf": avg_rtf,
            "p95_rtf": round(percentile(rtf_s, 0.95), 3) if rtf_s else 0.0,
            "avg_chars_per_sec": avg_cps,
            "avg_ttfa_ms": avg_ttfa,
            "avg_tok_s": avg_tps,
            "p50_tok_s": round(percentile(tok_s, 0.50), 1) if tok_s else avg_tps,
            "tts_tokens_sum": toks,
        })

        b = buckets[k]
        b["requests"] += req
        b["error_requests"] += err
        b["cache_hits"] += hits
        b["chars_sum"] += chars
        b["audio_duration_ms_sum"] += dur
        b["latency_ms_sum"] += lat_sum
        b["tts_tokens_sum"] += toks
        b["_ttfa_sum"] += ttfa_sum
        b["_ttfa_cnt"] += ttfa_cnt
        b["_tok_lat_sum"] += tok_lat_sum
        b["_lat_samples"].extend(lat_s)
        b["_rtf_samples"].extend(rtf_s)
        b["_tok_samples"].extend(tok_s)

    def _finalize(b: Dict[str, Any]) -> Dict[str, Any]:
        lat_s = sorted(b.pop("_lat_samples"))
        rtf_s = sorted(b.pop("_rtf_samples"))
        tok_s = sorted(b.pop("_tok_samples"))
        ttfa_sum = b.pop("_ttfa_sum")
        ttfa_cnt = b.pop("_ttfa_cnt")
        tok_lat_sum = b.pop("_tok_lat_sum")
        req = b["requests"]
        non_cache_ok = max(0, req - b["error_requests"] - b["cache_hits"])
        dur = b["audio_duration_ms_sum"]
        lat_sum = b["latency_ms_sum"]
        toks = b["tts_tokens_sum"]
        b["cache_hit_pct"] = round((b["cache_hits"] / max(1, req)) * 100.0, 1) if req > 0 else 0.0
        b["avg_latency_ms"] = round(lat_sum / non_cache_ok, 1) if non_cache_ok > 0 and lat_sum > 0 else 0.0
        b["p50_latency_ms"] = int(round(percentile(lat_s, 0.50))) if lat_s else 0
        b["p95_latency_ms"] = int(round(percentile(lat_s, 0.95))) if lat_s else 0
        b["avg_rtf"] = round(lat_sum / float(dur), 3) if dur > 0 and lat_sum > 0 else 0.0
        b["p95_rtf"] = round(percentile(rtf_s, 0.95), 3) if rtf_s else 0.0
        b["avg_chars_per_sec"] = round(b["chars_sum"] / (lat_sum / 1000.0), 1) if b["chars_sum"] > 0 and lat_sum > 0 else 0.0
        b["avg_ttfa_ms"] = round(ttfa_sum / ttfa_cnt, 1) if ttfa_cnt > 0 else 0.0
        b["avg_tok_s"] = (
            round(toks / (tok_lat_sum / 1000.0), 1)
            if toks > 0 and tok_lat_sum > 0
            else (round(sum(tok_s) / len(tok_s), 1) if tok_s else 0.0)
        )
        b["p50_tok_s"] = round(percentile(tok_s, 0.50), 1) if tok_s else b["avg_tok_s"]
        return b

    return {
        "tts": _finalize(buckets["tts"]),
        "stt": _finalize(buckets["stt"]),
        "breakdown": breakdown,
    }
