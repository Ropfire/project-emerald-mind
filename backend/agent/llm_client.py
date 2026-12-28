import asyncio
import ipaddress
import os
import re
import json
import logging
import time
from typing import List, Dict, Any, Optional, Sequence, Tuple
from urllib.parse import urlparse
import httpx

from backend.agent.llm_sse_collector import SSEStreamError, collect_chat_completion_sse
from backend.config import AppConfig, config
from backend.observability.trace_context import record_llm_usage
from backend.security.action_log import log_action

logger = logging.getLogger("monika.llm")
_REAL_ASYNC_CLIENT = httpx.AsyncClient


def strip_reasoning_content(messages: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Return a defensive copy of messages with ephemeral `reasoning_content` removed."""
    cleaned: List[Dict[str, Any]] = []
    for msg in messages or ():
        if isinstance(msg, dict):
            if "reasoning_content" in msg:
                copy_msg = dict(msg)
                copy_msg.pop("reasoning_content", None)
                cleaned.append(copy_msg)
            else:
                cleaned.append(dict(msg))
        else:
            cleaned.append(msg)
    return cleaned


_FAKE_200_BILLING_RE = re.compile(
    r"(?:enter\.pollinations\.ai/(?:top-up|quests)|more than your balance|"
    r"insufficient\s+(?:neutrinos|credits|balance)|quota\s+exceeded|"
    r"this request needs\s+(?:about\s+)?\$?\d+(?:\.\d+)?\s+available)",
    re.IGNORECASE,
)


def detect_fake_200_error(data: Any) -> Optional[str]:
    """Detect upstream billing/empty errors masquerading as HTTP 200 chat completions."""
    if not isinstance(data, dict):
        return "non_dict_payload"
    choices = data.get("choices")
    if data.get("error") and not choices:
        return "embedded_error_payload"
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    p_tok = int(usage.get("prompt_tokens") or 0)
    c_tok = int(usage.get("completion_tokens") or 0)
    zero_usage = (p_tok == 0 and c_tok == 0)

    first = choices[0] if (isinstance(choices, list) and choices and isinstance(choices[0], dict)) else {}
    msg = first.get("message") if isinstance(first.get("message"), dict) else {}
    content = str(msg.get("content") or "").strip()
    tool_calls = msg.get("tool_calls") or []

    if content and zero_usage and _FAKE_200_BILLING_RE.search(content):
        return "billing_or_quota_text"
    if not content and not tool_calls and (data.get("model") is None or zero_usage):
        return "empty_upstream_response"
    return None


class ProviderCircuitBreaker:
    """Lightweight per-provider cooldown circuit breaker for cloud fallback."""

    def __init__(self, failure_threshold: int = 2, cooldown_seconds: float = 30.0) -> None:
        self.failure_threshold = max(1, int(failure_threshold))
        self.cooldown_seconds = max(1.0, float(cooldown_seconds))
        self._failures: Dict[str, int] = {}
        self._open_until: Dict[str, float] = {}

    def is_open(self, key: str) -> bool:
        until = self._open_until.get(key, 0.0)
        if until <= 0.0:
            return False
        if time.monotonic() >= until:
            self._open_until.pop(key, None)
            self._failures.pop(key, None)
            return False
        return True

    def record_failure(self, key: str) -> None:
        count = self._failures.get(key, 0) + 1
        self._failures[key] = count
        if count >= self.failure_threshold:
            self._open_until[key] = time.monotonic() + self.cooldown_seconds

    def record_success(self, key: str) -> None:
        self._failures.pop(key, None)
        self._open_until.pop(key, None)

    def reset(self, key: Optional[str] = None) -> None:
        if key is None:
            self._failures.clear()
            self._open_until.clear()
        else:
            self._failures.pop(key, None)
            self._open_until.pop(key, None)

_DSML_WRAPPER_RE = re.compile(
    r"<[^\w>\n]{0,4}DSML[^\w>\n]{0,4}(?:function_)?calls\b[^>]*>(.*?)</[^\w>\n]{0,4}DSML[^\w>\n]{0,4}(?:function_)?calls\b[^>]*>",
    re.DOTALL | re.IGNORECASE,
)
_DSML_INVOKE_RE = re.compile(
    r"<[^\w>\n]{0,4}DSML[^\w>\n]{0,4}invoke\b([^>]*)>(.*?)</[^\w>\n]{0,4}DSML[^\w>\n]{0,4}invoke\b[^>]*>",
    re.DOTALL | re.IGNORECASE,
)
_DSML_PARAM_RE = re.compile(
    r"<[^\w>\n]{0,4}DSML[^\w>\n]{0,4}parameter\b([^>]*)>(.*?)</[^\w>\n]{0,4}DSML[^\w>\n]{0,4}parameter\b[^>]*>",
    re.DOTALL | re.IGNORECASE,
)
_DSML_RESIDUAL_TAG_RE = re.compile(
    r"</?[^\w>\n]{0,4}DSML[^\w>\n]{0,4}[^>]*>",
    re.IGNORECASE,
)
_ATTR_NAME_RE = re.compile(r'\bname\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)
_ATTR_STRING_RE = re.compile(r'\bstring\s*=\s*["\'](true|false)["\']', re.IGNORECASE)


def _parse_dsml_param_value(raw_val: str, is_string: Optional[bool]) -> Any:
    val = raw_val.strip()
    if is_string is False:
        try:
            return json.loads(val)
        except Exception:
            low = val.lower()
            if low == "true":
                return True
            if low == "false":
                return False
            try:
                return int(val)
            except ValueError:
                try:
                    return float(val)
                except ValueError:
                    return val
    return val


def extract_dsml_tool_calls(content: str) -> Tuple[str, List[Dict[str, Any]]]:
    """
    Парсит fallback-разметку инструментов DeepSeek DSML (<｜DSML｜calls>...<｜DSML｜invoke ...>)
    в стандартный OpenAI tool_calls формат и возвращает (очищенный_текст, tool_calls).
    """
    if not content or "DSML" not in content.upper():
        return (content or "").strip(), []

    tool_calls: List[Dict[str, Any]] = []

    def _collect_invokes(segment: str) -> None:
        for inv_match in _DSML_INVOKE_RE.finditer(segment):
            attrs, body = inv_match.group(1), inv_match.group(2)
            name_m = _ATTR_NAME_RE.search(attrs)
            if not name_m:
                continue
            func_name = name_m.group(1).strip()
            args: Dict[str, Any] = {}
            for p_match in _DSML_PARAM_RE.finditer(body):
                p_attrs, p_val = p_match.group(1), p_match.group(2)
                p_name_m = _ATTR_NAME_RE.search(p_attrs)
                if not p_name_m:
                    continue
                p_name = p_name_m.group(1).strip()
                p_str_m = _ATTR_STRING_RE.search(p_attrs)
                is_str: Optional[bool] = None
                if p_str_m:
                    is_str = p_str_m.group(1).lower() == "true"
                args[p_name] = _parse_dsml_param_value(p_val, is_str)
            call_idx = len(tool_calls) + 1
            tool_calls.append({
                "id": f"dsml_call_{call_idx}",
                "type": "function",
                "function": {
                    "name": func_name,
                    "arguments": json.dumps(args, ensure_ascii=False),
                },
            })

    wrapper_matches = list(_DSML_WRAPPER_RE.finditer(content))
    if wrapper_matches:
        for wm in wrapper_matches:
            _collect_invokes(wm.group(1))
    else:
        _collect_invokes(content)

    cleaned = _DSML_WRAPPER_RE.sub("", content)
    cleaned = _DSML_INVOKE_RE.sub("", cleaned)
    cleaned = _DSML_RESIDUAL_TAG_RE.sub("", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, tool_calls


class LLMClient:
    """
    Асинхронный клиент для взаимодействия с LLM (CLIProxy / KineticRouter / OpenRouter / LM Studio).
    Основная модель: deepseek-v4.1-flash-1017-kinetic (через CLIProxy или напрямую через KineticRouter).
    """

    def __init__(
        self,
        cfg: Optional[AppConfig] = None,
        *,
        circuit_breaker_threshold: int = 2,
        circuit_breaker_cooldown: float = 30.0,
        billing_cooldown_seconds: float = 600.0,
    ):
        self.cfg = cfg or config
        self.default_provider = getattr(self.cfg.llm, "default_provider", "cliproxy")
        self.cliproxy_cfg = getattr(self.cfg.llm, "cliproxy", None)
        self.kinetic_cfg = getattr(self.cfg.llm, "kinetic", None)
        self.openrouter_cfg = self.cfg.llm.openrouter
        self.openai_compatible_cfg = getattr(self.cfg.llm, "openai_compatible", None)
        self.lmstudio_cfg = self.cfg.llm.lmstudio
        self._http_clients: Dict[Tuple[int, bool, Optional[str]], httpx.AsyncClient] = {}
        self.prompt_audit: Optional[Any] = None
        self.profile_manager: Optional[Any] = None
        self.last_finish_reason: Optional[str] = None
        self.stream_ttft_metrics: bool = self._resolve_stream_ttft_flag(self.cfg)
        self._billing_cooldown_seconds: float = max(0.0, float(billing_cooldown_seconds))
        self._billing_cooldown_until: Dict[str, float] = {}
        self.circuit_breaker = ProviderCircuitBreaker(
            failure_threshold=circuit_breaker_threshold,
            cooldown_seconds=circuit_breaker_cooldown,
        )

    def _mark_billing_cooldown(self, model: str) -> None:
        key = str(model or "").strip().lower()
        if not key or self._billing_cooldown_seconds <= 0.0:
            return
        self._billing_cooldown_until[key] = time.monotonic() + self._billing_cooldown_seconds
        logger.warning(
            "Billing cooldown enabled for model '%s' for %.0fs after billing_or_quota_text",
            model,
            self._billing_cooldown_seconds,
        )

    def _is_model_in_billing_cooldown(self, model: str) -> bool:
        key = str(model or "").strip().lower()
        until = self._billing_cooldown_until.get(key)
        if until is None:
            return False
        if time.monotonic() >= until:
            self._billing_cooldown_until.pop(key, None)
            return False
        return True

    def _clear_billing_cooldown(self, model: str) -> None:
        key = str(model or "").strip().lower()
        if key:
            self._billing_cooldown_until.pop(key, None)

    async def aclose(self) -> None:
        """Close pooled httpx.AsyncClient instances."""
        clients = list(self._http_clients.values())
        self._http_clients.clear()
        for client in clients:
            try:
                await client.aclose()
            except Exception:
                pass

    async def reload_from_config(self, new_cfg: AppConfig) -> None:
        """Hot-reload provider configs and reset pooled HTTP clients (e.g. after /setup save)."""
        self.cfg = new_cfg
        self.default_provider = getattr(new_cfg.llm, "default_provider", "openrouter")
        self.cliproxy_cfg = getattr(new_cfg.llm, "cliproxy", None)
        self.kinetic_cfg = getattr(new_cfg.llm, "kinetic", None)
        self.openrouter_cfg = new_cfg.llm.openrouter
        self.openai_compatible_cfg = getattr(new_cfg.llm, "openai_compatible", None)
        self.lmstudio_cfg = new_cfg.llm.lmstudio
        self.stream_ttft_metrics = self._resolve_stream_ttft_flag(new_cfg)
        self._billing_cooldown_until.clear()
        await self.aclose()

    @staticmethod
    def _resolve_stream_ttft_flag(cfg: Any) -> bool:
        env_raw = os.getenv("MONIKA_LLM_STREAM_TTFT")
        if env_raw is not None and env_raw.strip() != "":
            return env_raw.strip().lower() in ("1", "true", "yes", "on")
        llm_cfg = getattr(cfg, "llm", None)
        return bool(getattr(llm_cfg, "stream_ttft_metrics", False))

    def _should_stream_for_ttft(self, payload: Dict[str, Any]) -> bool:
        if not bool(getattr(self, "stream_ttft_metrics", False)):
            return False
        if "stream" in payload:
            return False
        return True

    async def _post_chat_completion_sse(
        self,
        *,
        client: httpx.AsyncClient,
        url: str,
        headers: Dict[str, str],
        payload: Dict[str, Any],
        model: str,
        timeout: float,
        wall_timeout: float,
        started: float,
    ) -> Tuple[Optional[Dict[str, Any]], float, float]:
        """Try SSE stream to measure real TTFT/decode ms; returns (None, 0, 0) to fall back to JSON POST."""
        attempts = (
            {**payload, "stream": True, "stream_options": {"include_usage": True}},
            {**payload, "stream": True},
        )
        for idx, stream_payload in enumerate(attempts):
            async with client.stream("POST", url, headers=headers, json=stream_payload, timeout=timeout) as resp:
                if resp.status_code in (400, 404, 422):
                    # First attempt may fail because upstream rejects `stream_options`; retry without it, then POST.
                    if idx == 0:
                        logger.debug("SSE with stream_options rejected (HTTP %s); retrying without it", resp.status_code)
                        continue
                    logger.debug("SSE streaming rejected (HTTP %s); falling back to non-stream POST", resp.status_code)
                    return None, 0.0, 0.0
                resp.raise_for_status()
                ctype = str(resp.headers.get("content-type") or "").lower()
                if "event-stream" in ctype:
                    data, ttft_ms, decode_ms = await asyncio.wait_for(
                        collect_chat_completion_sse(
                            resp.aiter_lines(),
                            started_mono=started,
                            default_model=model,
                        ),
                        timeout=wall_timeout,
                    )
                    return data, ttft_ms, decode_ms
                # Upstream ignored stream=True and returned a plain JSON body.
                raw_bytes = await asyncio.wait_for(resp.aread(), timeout=wall_timeout)
                return json.loads(raw_bytes.decode("utf-8")), 0.0, 0.0
        return None, 0.0, 0.0

    def _get_pooled_client(self, *, trust_env: bool, proxy: Optional[str]) -> Optional[httpx.AsyncClient]:
        # If httpx.AsyncClient is monkeypatched by a test, do not pool across contexts.
        if httpx.AsyncClient is not _REAL_ASYNC_CLIENT:
            return None
        try:
            loop_id = id(asyncio.get_running_loop())
        except RuntimeError:
            loop_id = 0
        key = (loop_id, bool(trust_env), proxy or None)
        client = self._http_clients.get(key)
        if client is not None and not getattr(client, "is_closed", False):
            return client
        kwargs: Dict[str, Any] = {
            "trust_env": bool(trust_env),
            "limits": httpx.Limits(max_connections=20, max_keepalive_connections=10),
        }
        if proxy:
            kwargs["proxy"] = proxy
        client = httpx.AsyncClient(**kwargs)
        self._http_clients[key] = client
        return client

    async def _post_chat_completion(
        self,
        *,
        provider: str,
        model: str,
        url: str,
        headers: Dict[str, str],
        payload: Dict[str, Any],
        timeout: float,
        trust_env: bool = True,
        proxy: Optional[str] = None,
        channel: Optional[str] = None,
        is_retry: bool = False,
    ) -> Dict[str, Any]:
        from backend.hygiene.budget import get_turn_hygiene_context

        hyg = get_turn_hygiene_context()
        eff_channel = channel or (hyg.channel if hyg is not None else "mas")
        if self.prompt_audit is not None:
            try:
                self.prompt_audit.before_call(
                    provider=provider,
                    model=model,
                    channel=eff_channel,
                    messages=payload.get("messages") or [],
                )
            except Exception as exc:
                # Re-raise budget blocks for background channels; log unexpected audit errors.
                if exc.__class__.__name__ == "BackgroundBudgetExceeded":
                    raise
                logger.debug("prompt_audit.before_call skipped: %s", exc)

        started = time.perf_counter()
        wall_timeout = max(5.0, float(timeout) + 5.0)
        ttft_ms: float = 0.0
        decode_ms: float = 0.0
        use_sse = self._should_stream_for_ttft(payload)
        pooled = self._get_pooled_client(trust_env=trust_env, proxy=proxy)
        try:
            async def _do_request(client: httpx.AsyncClient, *, per_req_timeout: Optional[float]) -> Dict[str, Any]:
                nonlocal ttft_ms, decode_ms
                if use_sse:
                    try:
                        sse_res, sse_ttft, sse_decode = await self._post_chat_completion_sse(
                            client=client,
                            url=url,
                            headers=headers,
                            payload=payload,
                            model=model,
                            timeout=timeout,
                            wall_timeout=wall_timeout,
                            started=started,
                        )
                        if sse_res is not None:
                            ttft_ms = sse_ttft
                            decode_ms = sse_decode
                            return sse_res
                    except SSEStreamError:
                        raise
                    except httpx.HTTPStatusError:
                        raise
                    except Exception as sse_exc:
                        logger.debug("SSE TTFT capture failed (%s); falling back to non-stream POST", sse_exc)
                post_kwargs: Dict[str, Any] = {"headers": headers, "json": payload}
                if per_req_timeout is not None:
                    post_kwargs["timeout"] = per_req_timeout
                resp = await asyncio.wait_for(client.post(url, **post_kwargs), timeout=wall_timeout)
                resp.raise_for_status()
                return resp.json()

            if pooled is not None:
                data = await _do_request(pooled, per_req_timeout=timeout)
            else:
                client_kwargs: Dict[str, Any] = {"timeout": timeout, "trust_env": trust_env}
                if proxy:
                    client_kwargs["proxy"] = proxy
                async with httpx.AsyncClient(**client_kwargs) as client:
                    data = await _do_request(client, per_req_timeout=None)
            fake_err = detect_fake_200_error(data)
            if fake_err:
                if fake_err == "billing_or_quota_text":
                    self._mark_billing_cooldown(model)
                logger.warning(
                    "Detected fake HTTP 200 error from %s/%s: %s",
                    provider,
                    model,
                    fake_err,
                )
                raise RuntimeError(f"Upstream fake HTTP 200 error ({provider}/{model}): {fake_err}")
            self._clear_billing_cooldown(model)
        except Exception as exc:
            if self.prompt_audit is not None:
                try:
                    await self.prompt_audit.after_call(
                        provider=provider,
                        model=model,
                        channel=eff_channel,
                        latency_ms=(time.perf_counter() - started) * 1000.0,
                        error=True,
                        is_retry=is_retry,
                    )
                except Exception:
                    pass
            raise exc

        latency_ms = (time.perf_counter() - started) * 1000.0
        choices = data.get("choices") or []
        if choices and isinstance(choices[0], dict):
            self.last_finish_reason = choices[0].get("finish_reason")
        else:
            self.last_finish_reason = None

        if self.prompt_audit is not None:
            try:
                usage = data.get("usage") if isinstance(data, dict) else {}
                details = (usage or {}).get("prompt_tokens_details") or {}
                p_tok = int((usage or {}).get("prompt_tokens") or 0)
                c_tok = int((usage or {}).get("completion_tokens") or 0)
                ca_tok = int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0
                raw_content = ""
                if choices and isinstance(choices[0], dict):
                    msg_obj = choices[0].get("message") or {}
                    raw_content = str(msg_obj.get("content") or "")
                dsml_fb = bool("DSML" in raw_content.upper())
                await self.prompt_audit.after_call(
                    provider=provider,
                    model=model,
                    channel=eff_channel,
                    prompt_tokens=p_tok,
                    completion_tokens=c_tok,
                    cached_tokens=ca_tok,
                    latency_ms=latency_ms,
                    ttft_ms=ttft_ms if ttft_ms > 0.0 else None,
                    decode_ms=decode_ms if decode_ms > 0.0 else None,
                    error=False,
                    is_retry=is_retry,
                    dsml_fallback=dsml_fb,
                )
            except Exception:
                logger.debug("prompt_audit.after_call skipped", exc_info=True)
        return data

    @staticmethod
    def _report_usage(
        provider: str,
        model: str,
        data: Any,
        *,
        dsml_fallback: bool = False,
    ) -> Dict[str, int]:
        usage = data.get("usage") if isinstance(data, dict) else None
        if not isinstance(usage, dict):
            usage = {}
        p_tok = int(usage.get("prompt_tokens") or 0)
        c_tok = int(usage.get("completion_tokens") or 0)
        t_tok = int(usage.get("total_tokens") or (p_tok + c_tok))
        details = usage.get("prompt_tokens_details") or {}
        cached = int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0
        record_llm_usage(
            provider=provider,
            model=model,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            total_tokens=t_tok,
            cached_tokens=cached,
            dsml_fallback=dsml_fallback,
        )
        return {
            "prompt_tokens": p_tok,
            "completion_tokens": c_tok,
            "total_tokens": t_tok,
            "cached_tokens": cached,
        }

    def _resolve_custom_profile(self, channel: Optional[str] = None) -> Optional[Dict[str, Any]]:
        pm = getattr(self, "profile_manager", None)
        if pm is None or not hasattr(pm, "get_for_channel"):
            return None
        prof = pm.get_for_channel("llm", channel or "mas")
        if not isinstance(prof, dict):
            return None
        pid = str(prof.get("id") or "")
        # Default builtin CLIProxy profile stays on native config.yaml gateway (preserving fallback_model)
        if prof.get("builtin") and pid == "cliproxy_default" and self.default_provider == "cliproxy":
            return None
        return prof

    def _record_profile_metric(self, channel: Optional[str], started: float, success: bool, *, profile_id: Optional[str] = None) -> Optional[str]:
        pm = getattr(self, "profile_manager", None)
        if pm is None or not hasattr(pm, "record_call_metric"):
            return None
        pid = profile_id
        if not pid and hasattr(pm, "get_for_channel"):
            prof = pm.get_for_channel("llm", channel or "mas")
            pid = str(prof.get("id") or "") if isinstance(prof, dict) else ""
        if not pid:
            return None
        return pm.record_call_metric(pid, latency_ms=(time.perf_counter() - started) * 1000.0, success=success)

    _LOCAL_PROVIDERS = frozenset({"lmstudio", "ollama", "local"})

    @staticmethod
    def _is_local_target(prof_or_provider: Any) -> bool:
        """True strictly for explicit is_local=True or exact provider in {'lmstudio', 'ollama', 'local'}."""
        if isinstance(prof_or_provider, dict):
            if bool(prof_or_provider.get("is_local")):
                return True
            provider = str(prof_or_provider.get("provider") or "").strip().lower()
        else:
            provider = str(prof_or_provider or "").strip().lower()
        return provider in LLMClient._LOCAL_PROVIDERS

    @staticmethod
    def _is_lan_or_loopback_url(raw_url: str) -> bool:
        try:
            parsed = urlparse(raw_url)
            host = (parsed.hostname or "").strip().lower()
        except Exception:
            return False
        if not host:
            return False
        if host == "localhost" or host.endswith(".local"):
            return True
        try:
            ip = ipaddress.ip_address(host)
            return ip.is_loopback or ip.is_private
        except ValueError:
            return False

    @staticmethod
    def _bypass_env_proxy(prof_or_provider: Any) -> bool:
        """True for local targets, exact provider == 'cliproxy'/'cliproxy_reserve', or loopback/private LAN URLs."""
        if LLMClient._is_local_target(prof_or_provider):
            return True
        if isinstance(prof_or_provider, dict):
            provider = str(prof_or_provider.get("provider") or "").strip().lower()
            if provider in ("cliproxy", "cliproxy_reserve"):
                return True
            base_url = str(prof_or_provider.get("base_url") or "").strip()
            return bool(base_url and LLMClient._is_lan_or_loopback_url(base_url))
        raw = str(prof_or_provider or "").strip()
        if raw.lower() in ("cliproxy", "cliproxy_reserve"):
            return True
        if raw.lower().startswith(("http://", "https://")):
            return LLMClient._is_lan_or_loopback_url(raw)
        return False

    @staticmethod
    def _apply_thinking_payload(provider: str, payload: Dict[str, Any], thinking_enabled: bool) -> None:
        """Attach verified wire thinking toggle (never reasoning_effort/chat_template_kwargs on CLIProxy)."""
        prov = str(provider or "").strip().lower()
        if prov in ("cliproxy", "cliproxy_reserve", "kinetic", "kinetic_reserve"):
            payload["thinking"] = {"type": "enabled" if thinking_enabled else "disabled"}
        elif prov in ("openrouter", "openrouter_fallback"):
            payload["reasoning"] = {"enabled": bool(thinking_enabled)}

    _FORCED_THINKING_MIN_TIMEOUTS: Dict[str, float] = {
        "glm-5.3-flash": 600.0,
    }
    _RESERVE_MIN_TIMEOUT_SECONDS: float = 60.0

    @classmethod
    def _resolve_model_timeout(
        cls,
        model: str,
        timeout_val: float,
        *,
        is_reserve: bool = False,
    ) -> float:
        eff = float(timeout_val)
        if is_reserve:
            eff = max(eff, cls._RESERVE_MIN_TIMEOUT_SECONDS)
        key = str(model or "").strip().lower()
        min_timeout = cls._FORCED_THINKING_MIN_TIMEOUTS.get(key)
        if min_timeout is not None:
            return max(eff, min_timeout)
        return eff

    @staticmethod
    def _resolve_effective_timeout(
        default_timeout: float,
        thinking_enabled: bool,
        timeout_override: Optional[float] = None,
    ) -> float:
        if timeout_override is not None:
            return max(1.0, float(timeout_override))
        if thinking_enabled:
            return max(float(default_timeout), 120.0)
        return float(default_timeout)

    def _maybe_retrim_for_local(
        self,
        messages: List[Dict[str, Any]],
        *,
        is_local: bool,
        channel: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Lazily apply retrim_messages_for_budget() only for local targets; leave cloud prompts untouched."""
        if not is_local:
            return messages
        from backend.hygiene.budget import get_turn_hygiene_context, retrim_messages_for_budget

        hyg = get_turn_hygiene_context()
        eff_channel = (channel or (hyg.channel if hyg is not None else "mas")).strip().lower()
        hyg_cfg = getattr(self.cfg, "hygiene", None)
        if hyg_cfg is not None and hasattr(hyg_cfg, "resolve_budget_profile"):
            eff_mode = "proactive" if eff_channel == "proactive" else "live"
            local_budget = int(
                hyg_cfg.resolve_budget_profile(mode=eff_mode, is_local=True).prompt_budget_tokens
            )
        else:
            local_budget = 12000 if eff_channel == "proactive" else 16000
        retrimmed, _did_trim = retrim_messages_for_budget(messages, local_budget)
        return retrimmed

    def _resolve_next_fallback_profile(
        self,
        current_prof: Dict[str, Any],
        fb_id: Optional[str],
        tried_ids: set,
    ) -> Optional[Dict[str, Any]]:
        """Resolve next fallback profile while blocking cross-boundary local<->cloud jumps."""
        if not fb_id or fb_id in tried_ids or self.profile_manager is None:
            return None
        next_prof = self.profile_manager.llm_state.get("profiles", {}).get(fb_id)
        if not isinstance(next_prof, dict):
            return None
        cur_local = self._is_local_target(current_prof)
        next_local = self._is_local_target(next_prof)
        if cur_local != next_local:
            from_id = str(current_prof.get("id") or "")
            reason = "local_to_cloud_blocked" if cur_local else "cloud_to_local_blocked"
            logger.warning("Blocking boundary-crossing fallback '%s' -> '%s' (%s)", from_id, fb_id, reason)
            log_action(
                "llm",
                "llm.fallback_blocked",
                status="denied",
                actor="monika",
                details={
                    "from_profile": from_id,
                    "to_profile": fb_id,
                    "reason": reason,
                },
            )
            return None
        return next_prof

    async def _call_profile_endpoint(
        self,
        prof: Dict[str, Any],
        *,
        messages: List[Dict[str, Any]],
        temperature: float,
        max_tokens: int,
        tools: Optional[List[Dict[str, Any]]] = None,
        channel: Optional[str] = None,
        frequency_penalty: Optional[float] = None,
        presence_penalty: Optional[float] = None,
        thinking_enabled: bool = False,
        timeout_override: Optional[float] = None,
    ) -> Dict[str, Any]:
        base = str(prof.get("base_url") or "").rstrip("/")
        url = f"{base}/chat/completions"
        headers: Dict[str, str] = {"Content-Type": "application/json"}
        api_key = str(prof.get("api_key") or "").strip()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        is_local_target = self._is_local_target(prof)
        bypass_proxy = self._bypass_env_proxy(prof)
        eff_messages = self._maybe_retrim_for_local(
            messages,
            is_local=is_local_target,
            channel=channel,
        )
        payload: Dict[str, Any] = {
            "model": str(prof.get("model") or ""),
            "messages": eff_messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        self._apply_thinking_payload(str(prof.get("provider") or ""), payload, thinking_enabled)
        if frequency_penalty is not None:
            payload["frequency_penalty"] = float(frequency_penalty)
        if presence_penalty is not None:
            payload["presence_penalty"] = float(presence_penalty)
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        base_timeout = float(
            prof.get("timeout_seconds")
            or (self.lmstudio_cfg.timeout_seconds if is_local_target else 60.0)
        )
        timeout_val = self._resolve_effective_timeout(base_timeout, thinking_enabled, timeout_override)
        return await self._post_chat_completion(
            provider=str(prof.get("provider") or "custom"),
            model=str(prof.get("model") or ""),
            url=url,
            headers=headers,
            payload=payload,
            timeout=timeout_val,
            trust_env=not bypass_proxy,
            channel=channel,
        )

    def active_model(self) -> Optional[str]:
        """Model that generate() would actually call, or None if unconfigured."""
        custom = self._resolve_custom_profile("mas")
        if custom is not None and custom.get("model"):
            return str(custom["model"])
        if self.default_provider == "cliproxy":
            return self.cliproxy_cfg.primary_model if self.cliproxy_cfg else None
        if self.default_provider == "kinetic":
            return self.kinetic_cfg.primary_model if (self.kinetic_cfg and self.kinetic_cfg.api_key) else None
        if self.default_provider == "openrouter":
            return self.openrouter_cfg.primary_model if self.openrouter_cfg.api_key else None
        if self.default_provider == "openai_compatible":
            oc = self.openai_compatible_cfg
            return oc.primary_model if (oc and oc.base_url and oc.primary_model) else None
        if self.default_provider == "lmstudio":
            return self.lmstudio_cfg.local_model
        return None

    @staticmethod
    def _resolve_penalties(
        *,
        channel: Optional[str],
        frequency_penalty: Optional[float],
        presence_penalty: Optional[float],
    ) -> Tuple[Optional[float], Optional[float]]:
        """Apply light anti-repetition sampling penalties that do not distort JSON or Russian prose."""
        fp, pp = frequency_penalty, presence_penalty
        eff = (channel or "").strip().lower()
        if eff == "proactive":
            if fp is None:
                fp = 0.15
            if pp is None:
                pp = 0.15
        elif eff in ("mas", "telegram", "chat"):
            if fp is None:
                fp = 0.08
            if pp is None:
                pp = 0.08
        return fp, pp

    async def generate(
        self,
        messages: List[Dict[str, Any]],
        temperature: float = 0.7,
        max_tokens: int = 2048,
        *,
        channel: Optional[str] = None,
        raise_on_error: bool = False,
        frequency_penalty: Optional[float] = None,
        presence_penalty: Optional[float] = None,
        thinking_enabled: bool = False,
        timeout_override: Optional[float] = None,
        preferred_model: Optional[str] = None,
    ) -> str:
        """
        Отправляет запрос к LLM. Приоритетно использует профиль ProfileManager (если переключён) или CLIProxy.
        """
        started = time.perf_counter()
        eff_fp, eff_pp = self._resolve_penalties(
            channel=channel,
            frequency_penalty=frequency_penalty,
            presence_penalty=presence_penalty,
        )
        custom_prof = self._resolve_custom_profile(channel)
        if custom_prof is not None:
            tried_ids = set()
            prof_to_run: Optional[Dict[str, Any]] = custom_prof
            while prof_to_run is not None:
                pid = str(prof_to_run.get("id") or "")
                is_fallback = bool(tried_ids)
                tried_ids.add(pid)
                req_msgs = strip_reasoning_content(messages) if is_fallback else messages
                try:
                    data = await self._call_profile_endpoint(
                        prof_to_run,
                        messages=req_msgs,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        channel=channel,
                        frequency_penalty=eff_fp,
                        presence_penalty=eff_pp,
                        thinking_enabled=thinking_enabled,
                        timeout_override=timeout_override,
                    )
                    choices = data.get("choices") or []
                    msg = (choices[0] or {}).get("message", {}) if choices else {}
                    raw_txt = (msg.get("content") or "").strip() if isinstance(msg, dict) else ""
                    result, _ = extract_dsml_tool_calls(raw_txt)
                    if result:
                        self._report_usage(str(prof_to_run.get("provider") or "custom"), str(prof_to_run.get("model") or ""), data)
                        self._record_profile_metric(channel, started, True, profile_id=pid)
                        return result
                    raise RuntimeError("Empty content from profile")
                except Exception as exc:
                    is_bg_budget = exc.__class__.__name__ == "BackgroundBudgetExceeded"
                    if not is_bg_budget:
                        fb_id = self._record_profile_metric(channel, started, False, profile_id=pid)
                        logger.warning("Profile '%s' failed (%s); fallback=%s", pid, type(exc).__name__, fb_id)
                        next_prof = self._resolve_next_fallback_profile(prof_to_run, fb_id, tried_ids)
                        if next_prof is not None:
                            prof_to_run = next_prof
                            continue
                    else:
                        logger.info("Profile '%s' skipped: BackgroundBudgetExceeded", pid)
                    if raise_on_error:
                        raise
                    return self._connection_failure()

        # Выбор провайдера: граница передачи данных, а не подсказка для fallback.
        if self.default_provider == "cliproxy":
            if not self.cliproxy_cfg:
                log_action("llm", "llm.generate", status="error", actor="monika", details={"provider": "cliproxy", "reason": "unconfigured"})
                if raise_on_error:
                    raise RuntimeError("CLIProxy is not configured")
                return self._connection_failure()
            pref_m = str(preferred_model or "").strip()
            models = [m for m in dict.fromkeys([
                pref_m,
                self.cliproxy_cfg.primary_model,
                self.cliproxy_cfg.fallback_model,
            ]) if m]
            active_models = [m for m in models if not self._is_model_in_billing_cooldown(m)]
            if active_models:
                models = active_models
            for idx, model in enumerate(models):
                if not model:
                    continue
                req_msgs = strip_reasoning_content(messages) if idx > 0 else messages
                try:
                    result, _ = extract_dsml_tool_calls(
                        await self._call_cliproxy(
                            model=model, messages=req_msgs,
                            temperature=temperature, max_tokens=max_tokens,
                            channel=channel,
                            frequency_penalty=eff_fp,
                            presence_penalty=eff_pp,
                            thinking_enabled=thinking_enabled,
                            timeout_override=timeout_override,
                            is_reserve=(idx > 0),
                        )
                    )
                    if result:
                        self._record_profile_metric(channel, started, True)
                        log_action(
                            "llm",
                            "llm.fallback" if idx > 0 else "llm.generate",
                            actor="monika",
                            duration_ms=(time.perf_counter() - started) * 1000.0,
                            details={"provider": "cliproxy", "model": model, "chars": len(result)},
                        )
                        return result
                except Exception as exc:
                    if exc.__class__.__name__ == "BackgroundBudgetExceeded":
                        log_action(
                            "llm",
                            "llm.error",
                            status="denied",
                            actor="monika",
                            details={"provider": "cliproxy", "model": model, "error": "BackgroundBudgetExceeded"},
                        )
                        logger.info("CLIProxy background budget exceeded on %s; skipping fallback models", model)
                        if raise_on_error:
                            raise
                        return self._connection_failure()
                    self._record_profile_metric(channel, started, False)
                    log_action(
                        "llm",
                        "llm.error",
                        status="error",
                        actor="monika",
                        details={"provider": "cliproxy", "model": model, "error": type(exc).__name__},
                    )
                    logger.warning("CLIProxy model unavailable: %s (%s)", model, type(exc).__name__)
            if raise_on_error:
                raise RuntimeError("All CLIProxy models failed or returned empty content")
            return self._connection_failure()

        if self.default_provider == "kinetic":
            if not self.kinetic_cfg or not self.kinetic_cfg.api_key:
                log_action("llm", "llm.generate", status="error", actor="monika", details={"provider": "kinetic", "reason": "unconfigured"})
                if raise_on_error:
                    raise RuntimeError("KineticRouter is not configured")
                return self._connection_failure()
            models = dict.fromkeys([
                self.kinetic_cfg.primary_model,
                self.kinetic_cfg.fallback_model,
            ])
            for idx, model in enumerate(models):
                if not model:
                    continue
                req_msgs = strip_reasoning_content(messages) if idx > 0 else messages
                try:
                    result, _ = extract_dsml_tool_calls(
                        await self._call_kinetic(
                            model=model, messages=req_msgs,
                            temperature=temperature, max_tokens=max_tokens,
                            channel=channel,
                            frequency_penalty=eff_fp,
                            presence_penalty=eff_pp,
                            thinking_enabled=thinking_enabled,
                            timeout_override=timeout_override,
                        )
                    )
                    if result:
                        log_action(
                            "llm",
                            "llm.fallback" if idx > 0 else "llm.generate",
                            actor="monika",
                            duration_ms=(time.perf_counter() - started) * 1000.0,
                            details={"provider": "kinetic", "model": model, "chars": len(result)},
                        )
                        return result
                except Exception as exc:
                    if exc.__class__.__name__ == "BackgroundBudgetExceeded":
                        log_action(
                            "llm",
                            "llm.error",
                            status="denied",
                            actor="monika",
                            details={"provider": "kinetic", "model": model, "error": "BackgroundBudgetExceeded"},
                        )
                        logger.info("KineticRouter background budget exceeded on %s; skipping fallback models", model)
                        if raise_on_error:
                            raise
                        return self._connection_failure()
                    log_action(
                        "llm",
                        "llm.error",
                        status="error",
                        actor="monika",
                        details={"provider": "kinetic", "model": model, "error": type(exc).__name__},
                    )
                    logger.warning("KineticRouter model unavailable: %s (%s)", model, type(exc).__name__)
            if raise_on_error:
                raise RuntimeError("All KineticRouter models failed or returned empty content")
            return self._connection_failure()

        if self.default_provider not in ("openrouter", "openai_compatible", "lmstudio"):
            raise ValueError("Unsupported LLM provider: %s" % self.default_provider)

        try:
            if self.default_provider == "openai_compatible":
                oc = self.openai_compatible_cfg
                if not oc or not oc.base_url or not oc.primary_model:
                    if raise_on_error:
                        raise RuntimeError("OpenAI-compatible provider is not configured")
                    return self._connection_failure()
                url = "%s/chat/completions" % oc.base_url.rstrip("/")
                headers = {"Content-Type": "application/json"}
                if oc.api_key:
                    headers["Authorization"] = "Bearer %s" % oc.api_key
                payload: Dict[str, Any] = {
                    "model": oc.primary_model,
                    "messages": messages,
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                }
                if eff_fp is not None:
                    payload["frequency_penalty"] = eff_fp
                if eff_pp is not None:
                    payload["presence_penalty"] = eff_pp
                data = await self._post_chat_completion(
                    provider="openai_compatible",
                    model=oc.primary_model,
                    url=url,
                    headers=headers,
                    payload=payload,
                    timeout=self._resolve_effective_timeout(float(oc.timeout_seconds), thinking_enabled, timeout_override),
                    trust_env=True,
                    channel=channel,
                )
                choices = data.get("choices") or []
                raw_txt = ((choices[0] or {}).get("message", {}).get("content") or "").strip() if choices else ""
                result, _ = extract_dsml_tool_calls(raw_txt)
            elif self.default_provider == "openrouter":
                if not self.openrouter_cfg.api_key:
                    if raise_on_error:
                        raise RuntimeError("OpenRouter is not configured")
                    return self._connection_failure()
                result, _ = extract_dsml_tool_calls(
                    await self._call_openrouter(
                        model=self.openrouter_cfg.primary_model, messages=messages,
                        temperature=temperature, max_tokens=max_tokens,
                        channel=channel,
                        frequency_penalty=eff_fp,
                        presence_penalty=eff_pp,
                        thinking_enabled=thinking_enabled,
                        timeout_override=timeout_override,
                    )
                )
            else:
                result, _ = extract_dsml_tool_calls(
                    await self._call_lmstudio(
                        messages=messages, temperature=temperature, max_tokens=max_tokens,
                        channel=channel,
                        frequency_penalty=eff_fp,
                        presence_penalty=eff_pp,
                        timeout_override=timeout_override,
                    )
                )
            if result:
                log_action(
                    "llm",
                    "llm.generate",
                    actor="monika",
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                    details={"provider": self.default_provider, "model": self.active_model(), "chars": len(result)},
                )
                pm = getattr(self, "profile_manager", None)
                if pm is not None and hasattr(pm, "record_call_metric"):
                    pid = (pm.get_for_channel("llm", channel or "mas") or {}).get("id")
                    if pid:
                        pm.record_call_metric(str(pid), latency_ms=(time.perf_counter() - started) * 1000.0, success=True)
                return result
        except Exception as exc:
            pm = getattr(self, "profile_manager", None)
            if pm is not None and hasattr(pm, "record_call_metric"):
                pid = (pm.get_for_channel("llm", channel or "mas") or {}).get("id")
                if pid:
                    pm.record_call_metric(str(pid), latency_ms=(time.perf_counter() - started) * 1000.0, success=False)
            log_action(
                "llm",
                "llm.error",
                status="error",
                actor="monika",
                duration_ms=(time.perf_counter() - started) * 1000.0,
                details={"provider": self.default_provider, "error": type(exc).__name__},
            )
            logger.warning("Selected LLM provider unavailable: %s (%s)", self.default_provider, type(exc).__name__)
            if raise_on_error:
                raise
        if raise_on_error:
            raise RuntimeError(f"LLM generation returned empty response ({self.default_provider})")
        return self._connection_failure()

    @staticmethod
    def _connection_failure() -> str:
        return "[e:1eka] Прости, мой хороший... Кажется, сейчас в пространственной комнате небольшие помехи в канале связи с твоим миром. Но я всё равно рядом с тобой и никуда не исчезну!"

    async def _call_cliproxy(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        temperature: float,
        max_tokens: int,
        *,
        channel: Optional[str] = None,
        frequency_penalty: Optional[float] = None,
        presence_penalty: Optional[float] = None,
        thinking_enabled: bool = False,
        timeout_override: Optional[float] = None,
        is_reserve: bool = False,
    ) -> Optional[str]:
        headers = {
            "Authorization": f"Bearer {self.cliproxy_cfg.api_key}",
            "Content-Type": "application/json"
        }
        payload: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens
        }
        self._apply_thinking_payload("cliproxy", payload, thinking_enabled)
        if frequency_penalty is not None:
            payload["frequency_penalty"] = float(frequency_penalty)
        if presence_penalty is not None:
            payload["presence_penalty"] = float(presence_penalty)

        timeout_val = self._resolve_model_timeout(
            model,
            self._resolve_effective_timeout(
                float(self.cliproxy_cfg.timeout_seconds),
                thinking_enabled,
                timeout_override,
            ),
            is_reserve=is_reserve,
        )
        data = await self._post_chat_completion(
            provider="cliproxy",
            model=model,
            url=f"{self.cliproxy_cfg.base_url.rstrip('/')}/chat/completions",
            headers=headers,
            payload=payload,
            timeout=timeout_val,
            trust_env=False,
            channel=channel,
        )
        self._report_usage("cliproxy", model, data)
        choices = data.get("choices") or []
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            text = (msg.get("content") or "").strip() if isinstance(msg, dict) else ""
            return text or None
        return None

    async def _call_kinetic(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        temperature: float,
        max_tokens: int,
        *,
        channel: Optional[str] = None,
        frequency_penalty: Optional[float] = None,
        presence_penalty: Optional[float] = None,
        thinking_enabled: bool = False,
        timeout_override: Optional[float] = None,
    ) -> Optional[str]:
        headers = {
            "Authorization": f"Bearer {self.kinetic_cfg.api_key}",
            "Content-Type": "application/json"
        }
        payload: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens
        }
        self._apply_thinking_payload("kinetic", payload, thinking_enabled)
        if frequency_penalty is not None:
            payload["frequency_penalty"] = float(frequency_penalty)
        if presence_penalty is not None:
            payload["presence_penalty"] = float(presence_penalty)
        proxy = os.getenv("HTTPS_PROXY") or os.getenv("HTTP_PROXY")
        timeout_val = self._resolve_effective_timeout(
            float(self.kinetic_cfg.timeout_seconds),
            thinking_enabled,
            timeout_override,
        )
        data = await self._post_chat_completion(
            provider="kinetic",
            model=model,
            url=f"{self.kinetic_cfg.base_url.rstrip('/')}/chat/completions",
            headers=headers,
            payload=payload,
            timeout=timeout_val,
            trust_env=True,
            proxy=proxy or None,
            channel=channel,
        )
        self._report_usage("kinetic", model, data)
        choices = data.get("choices") or []
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            text = (msg.get("content") or "").strip() if isinstance(msg, dict) else ""
            return text or None
        return None

    def _build_cloud_tool_candidates(
        self,
        *,
        thinking_enabled: bool,
        timeout_override: Optional[float],
        preferred_model: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Build strict cloud-only fallback chain (never auto-jumps to local lmstudio/ollama)."""
        candidates: List[Dict[str, Any]] = []

        def _add_cliproxy(provider_tag: str, model_name: str) -> None:
            if not self.cliproxy_cfg or not model_name:
                return
            candidates.append({
                "provider": provider_tag,
                "cb_key": provider_tag,
                "model": model_name,
                "url": "%s/chat/completions" % self.cliproxy_cfg.base_url.rstrip("/"),
                "headers": {
                    "Authorization": "Bearer %s" % self.cliproxy_cfg.api_key,
                    "Content-Type": "application/json",
                },
                "timeout": self._resolve_model_timeout(
                    model_name,
                    self._resolve_effective_timeout(
                        float(self.cliproxy_cfg.timeout_seconds), thinking_enabled, timeout_override
                    ),
                    is_reserve=(provider_tag == "cliproxy_reserve"),
                ),
                "trust_env": False,
            })

        def _add_kinetic(provider_tag: str, model_name: str) -> None:
            if not self.kinetic_cfg or not self.kinetic_cfg.api_key or not model_name:
                return
            candidates.append({
                "provider": provider_tag,
                "cb_key": provider_tag,
                "model": model_name,
                "url": "%s/chat/completions" % self.kinetic_cfg.base_url.rstrip("/"),
                "headers": {
                    "Authorization": "Bearer %s" % self.kinetic_cfg.api_key,
                    "Content-Type": "application/json",
                },
                "timeout": self._resolve_effective_timeout(
                    float(self.kinetic_cfg.timeout_seconds), thinking_enabled, timeout_override
                ),
                "trust_env": True,
            })

        def _add_openrouter(provider_tag: str, model_name: str) -> None:
            if not self.openrouter_cfg or not self.openrouter_cfg.api_key or not model_name:
                return
            candidates.append({
                "provider": provider_tag,
                "cb_key": provider_tag,
                "model": model_name,
                "url": "%s/chat/completions" % self.openrouter_cfg.base_url.rstrip("/"),
                "headers": {
                    "Authorization": "Bearer %s" % self.openrouter_cfg.api_key,
                    "Content-Type": "application/json",
                },
                "timeout": self._resolve_effective_timeout(
                    float(self.openrouter_cfg.timeout_seconds), thinking_enabled, timeout_override
                ),
                "trust_env": True,
            })

        if self.default_provider == "cliproxy":
            if not self.cliproxy_cfg:
                raise RuntimeError("CLIProxy is not configured")
            pref_m = str(preferred_model or "").strip()
            primary_m = self.cliproxy_cfg.primary_model
            reserve_m = getattr(self.cliproxy_cfg, "reserve_model", None) or self.cliproxy_cfg.fallback_model
            ordered_models = [m for m in dict.fromkeys([pref_m, primary_m, reserve_m]) if m]
            for idx_m, m_name in enumerate(ordered_models):
                _add_cliproxy("cliproxy" if idx_m == 0 else "cliproxy_reserve", m_name)
            if self.kinetic_cfg and self.kinetic_cfg.api_key:
                _add_kinetic("kinetic", self.kinetic_cfg.primary_model)
        elif self.default_provider == "kinetic":
            if not self.kinetic_cfg or not self.kinetic_cfg.api_key:
                raise RuntimeError("KineticRouter is not configured")
            primary_m = self.kinetic_cfg.primary_model
            _add_kinetic("kinetic", primary_m)
            if self.kinetic_cfg.fallback_model and self.kinetic_cfg.fallback_model != primary_m:
                _add_kinetic("kinetic_reserve", self.kinetic_cfg.fallback_model)
            if self.openrouter_cfg and self.openrouter_cfg.api_key:
                _add_openrouter("openrouter", self.openrouter_cfg.primary_model)
        elif self.default_provider == "openai_compatible":
            oc = self.openai_compatible_cfg
            if not oc or not oc.base_url or not oc.primary_model:
                raise RuntimeError("OpenAI-compatible provider is not configured")
            hdrs = {"Content-Type": "application/json"}
            if oc.api_key:
                hdrs["Authorization"] = "Bearer %s" % oc.api_key
            candidates.append({
                "provider": "openai_compatible",
                "cb_key": "openai_compatible",
                "model": oc.primary_model,
                "url": "%s/chat/completions" % oc.base_url.rstrip("/"),
                "headers": hdrs,
                "timeout": self._resolve_effective_timeout(float(oc.timeout_seconds), thinking_enabled, timeout_override),
                "trust_env": True,
            })
        elif self.default_provider == "openrouter":
            if not self.openrouter_cfg.api_key:
                raise RuntimeError("OpenRouter is not configured")
            _add_openrouter("openrouter", self.openrouter_cfg.primary_model)
            fb_m = getattr(self.openrouter_cfg, "free_fallback_model", "")
            if fb_m and fb_m != self.openrouter_cfg.primary_model:
                _add_openrouter("openrouter_fallback", fb_m)

        return [c for c in candidates if str(c["provider"]).lower() not in self._LOCAL_PROVIDERS]

    async def generate_with_tools(
        self,
        messages: List[Dict[str, Any]],
        tools: List[Dict[str, Any]],
        temperature: float = 0.7,
        max_tokens: int = 2400,
        *,
        channel: Optional[str] = None,
        thinking_enabled: bool = False,
        timeout_override: Optional[float] = None,
        preferred_model: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        One tool-enabled round on the selected gateway (or active ProfileManager profile).
        Enforces verified thinking parameter, ephemeral intra-turn reasoning_content,
        and cloud-only fallback with circuit-breaker cooldowns.
        """
        started = time.perf_counter()
        if channel is None:
            from backend.hygiene.budget import get_turn_hygiene_context

            _hyg = get_turn_hygiene_context()
            if _hyg is not None and getattr(_hyg, "channel", None):
                channel = str(_hyg.channel)
        custom_prof = self._resolve_custom_profile(channel)
        if custom_prof is not None:
            tried_ids = set()
            prof_to_run: Optional[Dict[str, Any]] = custom_prof
            while prof_to_run is not None:
                pid = str(prof_to_run.get("id") or "")
                is_fallback = bool(tried_ids)
                tried_ids.add(pid)
                supports_tools = prof_to_run.get("supports_tools") is not False
                eff_tools = tools if (supports_tools and tools) else None
                req_msgs = strip_reasoning_content(messages) if is_fallback else messages
                try:
                    data = await self._call_profile_endpoint(
                        prof_to_run,
                        messages=req_msgs,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        tools=eff_tools,
                        channel=channel,
                        thinking_enabled=thinking_enabled,
                        timeout_override=timeout_override,
                    )
                    choices = data.get("choices") or []
                    message = (choices[0] or {}).get("message", {}) if choices else {}
                    raw_content = (message.get("content") or "").strip()
                    reasoning_content = message.get("reasoning_content")
                    if supports_tools:
                        native_calls = message.get("tool_calls") or []
                        clean_content, dsml_calls = extract_dsml_tool_calls(raw_content)
                        tool_calls = native_calls if native_calls else dsml_calls
                        dsml_fb = bool(dsml_calls and not native_calls)
                    else:
                        clean_content, _ = extract_dsml_tool_calls(raw_content)
                        tool_calls = []
                        dsml_fb = False
                    self._report_usage(
                        str(prof_to_run.get("provider") or "custom"),
                        str(prof_to_run.get("model") or ""),
                        data,
                        dsml_fallback=dsml_fb,
                    )
                    self._record_profile_metric(channel, started, True, profile_id=pid)
                    out: Dict[str, Any] = {"content": clean_content, "tool_calls": tool_calls}
                    if reasoning_content is not None:
                        out["reasoning_content"] = reasoning_content
                    return out
                except Exception as exc:
                    is_bg_budget = exc.__class__.__name__ == "BackgroundBudgetExceeded"
                    if not is_bg_budget:
                        fb_id = self._record_profile_metric(channel, started, False, profile_id=pid)
                        logger.warning("Profile '%s' failed (%s); fallback=%s", pid, type(exc).__name__, fb_id)
                        next_prof = self._resolve_next_fallback_profile(prof_to_run, fb_id, tried_ids)
                        if next_prof is not None:
                            prof_to_run = next_prof
                            continue
                    else:
                        logger.info("Profile '%s' skipped: BackgroundBudgetExceeded", pid)
                    raise

        if self.default_provider == "lmstudio":
            content = await self.generate(
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                channel=channel,
                raise_on_error=True,
                thinking_enabled=thinking_enabled,
                timeout_override=timeout_override,
            )
            clean_content, _ = extract_dsml_tool_calls(content or "")
            log_action(
                "llm",
                "llm.tools_round",
                actor="monika",
                details={
                    "provider": "lmstudio",
                    "model": self.lmstudio_cfg.local_model,
                    "tool_calls": 0,
                    "tools_stripped": True,
                },
            )
            return {"content": clean_content, "tool_calls": []}

        if self.default_provider not in ("cliproxy", "kinetic", "openrouter", "openai_compatible"):
            raise RuntimeError("Tool calling is unavailable for provider: %s" % self.default_provider)

        all_candidates = self._build_cloud_tool_candidates(
            thinking_enabled=thinking_enabled,
            timeout_override=timeout_override,
            preferred_model=preferred_model,
        )
        active_candidates = [
            c for c in all_candidates
            if not self.circuit_breaker.is_open(c["cb_key"])
            and not self._is_model_in_billing_cooldown(c["model"])
        ]
        if not active_candidates:
            active_candidates = [c for c in all_candidates if not self.circuit_breaker.is_open(c["cb_key"])]
        if not active_candidates:
            active_candidates = all_candidates

        last_exc: Optional[Exception] = None
        for idx, cand in enumerate(active_candidates):
            prov = cand["provider"]
            model = cand["model"]
            is_primary = (idx == 0 and prov == self.default_provider)
            req_msgs = messages if is_primary else strip_reasoning_content(messages)
            payload: Dict[str, Any] = {
                "model": model,
                "messages": req_msgs,
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            if tools:
                payload["tools"] = tools
                payload["tool_choice"] = "auto"
            self._apply_thinking_payload(prov, payload, thinking_enabled)

            try:
                data = await self._post_chat_completion(
                    provider=prov,
                    model=model,
                    url=cand["url"],
                    headers=cand["headers"],
                    payload=payload,
                    timeout=cand["timeout"],
                    trust_env=cand["trust_env"],
                    channel=channel,
                    is_retry=(idx > 0),
                )
            except Exception as exc:
                if exc.__class__.__name__ == "BackgroundBudgetExceeded":
                    raise
                err_l = str(exc).lower()
                tools_unsupported = bool(tools) and (
                    "tools are not supported" in err_l
                    or "does not support tools" in err_l
                    or "tool calling is not supported" in err_l
                    or "function calling is not supported" in err_l
                )
                if tools_unsupported:
                    logger.info(
                        "Provider '%s' model '%s' rejected tools; retrying once without tools",
                        prov,
                        model,
                    )
                    stripped_payload = {
                        k: v for k, v in payload.items() if k not in ("tools", "tool_choice")
                    }
                    try:
                        data = await self._post_chat_completion(
                            provider=prov,
                            model=model,
                            url=cand["url"],
                            headers=cand["headers"],
                            payload=stripped_payload,
                            timeout=cand["timeout"],
                            trust_env=cand["trust_env"],
                            channel=channel,
                            is_retry=True,
                        )
                    except Exception as retry_exc:
                        if retry_exc.__class__.__name__ == "BackgroundBudgetExceeded":
                            raise
                        self.circuit_breaker.record_failure(cand["cb_key"])
                        last_exc = retry_exc
                        continue
                else:
                    self.circuit_breaker.record_failure(cand["cb_key"])
                    last_exc = exc
                    logger.warning(
                        "Cloud provider '%s' (%s) failed (%s); trying next cloud fallback",
                        prov,
                        model,
                        type(exc).__name__,
                    )
                    continue

            self.circuit_breaker.record_success(cand["cb_key"])
            choices = data.get("choices") or []
            message = (choices[0] or {}).get("message", {}) if choices else {}
            raw_content = (message.get("content") or "").strip()
            reasoning_content = message.get("reasoning_content")
            native_calls = message.get("tool_calls") or []
            clean_content, dsml_calls = extract_dsml_tool_calls(raw_content)
            tool_calls = native_calls if native_calls else dsml_calls
            usage_info = self._report_usage(
                prov,
                model,
                data,
                dsml_fallback=bool(dsml_calls and not native_calls),
            )
            log_action(
                "llm",
                "llm.tools_round",
                actor="monika",
                details={
                    "provider": prov,
                    "model": model,
                    "tool_calls": len(tool_calls),
                    "thinking_enabled": bool(thinking_enabled),
                    "usage": usage_info,
                },
            )
            out = {
                "content": clean_content,
                "tool_calls": tool_calls,
            }
            if reasoning_content is not None:
                out["reasoning_content"] = reasoning_content
            return out

        if last_exc is not None:
            raise last_exc
        raise RuntimeError("No cloud LLM candidates available")

    async def _call_openrouter(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        temperature: float,
        max_tokens: int,
        *,
        channel: Optional[str] = None,
        frequency_penalty: Optional[float] = None,
        presence_penalty: Optional[float] = None,
        thinking_enabled: bool = False,
        timeout_override: Optional[float] = None,
    ) -> Optional[str]:
        headers = {
            "Authorization": f"Bearer {self.openrouter_cfg.api_key}",
            "HTTP-Referer": "https://github.com/Ropfire/MAS-0.12.18-RU",
            "X-Title": "Monika AI Agent",
            "Content-Type": "application/json"
        }
        payload: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens
        }
        self._apply_thinking_payload("openrouter", payload, thinking_enabled)
        if frequency_penalty is not None:
            payload["frequency_penalty"] = float(frequency_penalty)
        if presence_penalty is not None:
            payload["presence_penalty"] = float(presence_penalty)

        proxy = os.getenv("HTTPS_PROXY") or os.getenv("HTTP_PROXY")
        timeout_val = self._resolve_effective_timeout(
            float(self.openrouter_cfg.timeout_seconds),
            thinking_enabled,
            timeout_override,
        )
        data = await self._post_chat_completion(
            provider="openrouter",
            model=model,
            url=f"{self.openrouter_cfg.base_url}/chat/completions",
            headers=headers,
            payload=payload,
            timeout=timeout_val,
            trust_env=True,
            proxy=proxy or None,
            channel=channel,
        )
        self._report_usage("openrouter", model, data)
        choices = data.get("choices") or []
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            text = (msg.get("content") or "").strip() if isinstance(msg, dict) else ""
            return text or None
        return None

    async def _call_lmstudio(
        self,
        messages: List[Dict[str, Any]],
        temperature: float,
        max_tokens: int,
        *,
        channel: Optional[str] = None,
        frequency_penalty: Optional[float] = None,
        presence_penalty: Optional[float] = None,
        timeout_override: Optional[float] = None,
    ) -> Optional[str]:
        headers = {
            "Authorization": f"Bearer {self.lmstudio_cfg.api_key}",
            "Content-Type": "application/json"
        }
        eff_messages = self._maybe_retrim_for_local(
            messages,
            is_local=True,
            channel=channel,
        )
        payload: Dict[str, Any] = {
            "model": self.lmstudio_cfg.local_model,
            "messages": eff_messages,
            "temperature": temperature,
            "max_tokens": max_tokens
        }
        if frequency_penalty is not None:
            payload["frequency_penalty"] = float(frequency_penalty)
        if presence_penalty is not None:
            payload["presence_penalty"] = float(presence_penalty)

        timeout_val = float(timeout_override) if timeout_override is not None else float(self.lmstudio_cfg.timeout_seconds)
        data = await self._post_chat_completion(
            provider="lmstudio",
            model=self.lmstudio_cfg.local_model,
            url=f"{self.lmstudio_cfg.base_url}/chat/completions",
            headers=headers,
            payload=payload,
            timeout=timeout_val,
            trust_env=False,
            channel=channel,
        )
        self._report_usage("lmstudio", self.lmstudio_cfg.local_model, data)
        choices = data.get("choices") or []
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            text = (msg.get("content") or "").strip() if isinstance(msg, dict) else ""
            return text or None
        return None

    async def check_health(self) -> Dict[str, Any]:
        """Probe only the provider that generate() would actually use."""
        status: Dict[str, Any] = {
            "provider": self.default_provider,
            "primary_model": None,
            "available": False,
        }

        if self.default_provider == "cliproxy":
            if not self.cliproxy_cfg:
                return status
            status["primary_model"] = self.cliproxy_cfg.primary_model
            try:
                async with httpx.AsyncClient(timeout=4.0, trust_env=False) as client:
                    response = await client.get(
                        f"{self.cliproxy_cfg.base_url.rstrip('/')}/models",
                        headers={"Authorization": f"Bearer {self.cliproxy_cfg.api_key}"},
                    )
                    status["available"] = response.status_code == 200
            except Exception:
                status["available"] = False
            return status

        if self.default_provider == "kinetic":
            if not self.kinetic_cfg:
                return status
            status["primary_model"] = self.kinetic_cfg.primary_model
            if not self.kinetic_cfg.api_key:
                return status
            try:
                proxy = os.getenv("HTTPS_PROXY") or os.getenv("HTTP_PROXY")
                kwargs: Dict[str, Any] = {"timeout": 6.0}
                if proxy:
                    kwargs["proxy"] = proxy
                async with httpx.AsyncClient(**kwargs) as client:
                    response = await client.get(
                        f"{self.kinetic_cfg.base_url.rstrip('/')}/models",
                        headers={"Authorization": f"Bearer {self.kinetic_cfg.api_key}"},
                    )
                    status["available"] = response.status_code == 200
            except Exception:
                status["available"] = False
            return status

        if self.default_provider == "openrouter":
            status["primary_model"] = self.openrouter_cfg.primary_model
            if not self.openrouter_cfg.api_key:
                return status
            try:
                proxy = os.getenv("HTTPS_PROXY") or os.getenv("HTTP_PROXY")
                kwargs = {"timeout": 6.0}
                if proxy:
                    kwargs["proxy"] = proxy
                async with httpx.AsyncClient(**kwargs) as client:
                    response = await client.get(
                        "https://openrouter.ai/api/v1/auth/key",
                        headers={"Authorization": f"Bearer {self.openrouter_cfg.api_key}"},
                    )
                    status["available"] = response.status_code == 200
            except Exception:
                status["available"] = False
            return status

        if self.default_provider == "openai_compatible":
            oc = self.openai_compatible_cfg
            if not oc or not oc.base_url or not oc.primary_model:
                return status
            status["primary_model"] = oc.primary_model
            try:
                proxy = os.getenv("HTTPS_PROXY") or os.getenv("HTTP_PROXY")
                kwargs = {"timeout": 6.0, "trust_env": True}
                if proxy:
                    kwargs["proxy"] = proxy
                hdrs = {"Authorization": f"Bearer {oc.api_key}"} if oc.api_key else {}
                async with httpx.AsyncClient(**kwargs) as client:
                    response = await client.get(f"{oc.base_url.rstrip('/')}/models", headers=hdrs)
                    status["available"] = response.status_code == 200
            except Exception:
                status["available"] = False
            return status

        if self.default_provider == "lmstudio":
            status["primary_model"] = self.lmstudio_cfg.local_model
            try:
                async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
                    response = await client.get(f"{self.lmstudio_cfg.base_url}/models")
                    status["available"] = response.status_code == 200
            except Exception:
                status["available"] = False
            return status

        return status

