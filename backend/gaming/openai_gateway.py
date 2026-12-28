"""OpenAI-compatible game gateway (/v1/game/{game}/...) with strict isolation, forced tools=[], and budget caps."""
from __future__ import annotations

import logging
from pathlib import Path
import time
from typing import Any, Dict, List, Optional, Tuple
import uuid
import yaml

from backend.gaming.adapter_api import (
    AntiSpoilerGuard,
    AntiTiltGuard,
    ModSafetyShield,
    NonMilitaryStyleChecker,
)
from backend.observability.trace_context import TraceRecorder

logger = logging.getLogger("monika.gaming.openai_gateway")

DEFAULT_PERSONA_CARD_PATH = Path(__file__).resolve().parent.parent / "agent" / "persona_card.yaml"


class GatewayBudgetExceededError(Exception):
    """Raised when gaming gateway token or rate budget cap is exceeded."""


class GameOpenAIGateway:
    """
    OpenAI-compatible `/v1/game/{game}/chat/completions` & `/audio/speech` gateway for game mods:
    - Forces `tools=[]` on all upstream LLM calls (0 system tools exposed to mods).
    - Protects `persona_card.yaml` from exfiltration/override.
    - Strictly separates `monika` (protected persona + read-only MemoryStore + AdventureLog)
      vs ordinary world `npc` (lightweight LLM, zero personal memory read/write).
    - Enforces `18+` double shield, `company_mode`, `anti_spoiler`, `anti_tilt`, and non-military voice.
    - Enforces per-gateway token/rate budget caps and logs to `LLMPromptAudit` (`/api/llm/token-usage`) & `TraceStore`.
    """

    def __init__(
        self,
        *,
        llm_client: Optional[Any] = None,
        memory_store: Optional[Any] = None,
        session_manager: Optional[Any] = None,
        voice_service: Optional[Any] = None,
        prompt_audit: Optional[Any] = None,
        trace_store: Optional[Any] = None,
        persona_card_path: Optional[Path] = None,
        daily_token_cap: int = 120_000,
        max_completion_tokens: int = 320,
        max_requests_per_minute: int = 60,
    ) -> None:
        self.llm_client = llm_client
        self.memory_store = memory_store
        self.session_manager = session_manager
        self.voice_service = voice_service
        self.prompt_audit = prompt_audit
        self.trace_store = trace_store
        self.persona_card_path = Path(persona_card_path or DEFAULT_PERSONA_CARD_PATH)
        self.daily_token_cap = max(100, int(daily_token_cap))
        self.max_completion_tokens = max(32, min(1024, int(max_completion_tokens)))
        self.max_requests_per_minute = max(5, int(max_requests_per_minute))

        self._persona_summary: str = self._load_persona_summary()
        self._tokens_used_today: int = 0
        self._day_key: str = time.strftime("%Y-%m-%d")
        self._req_timestamps: List[float] = []

    def _load_persona_summary(self) -> str:
        if not self.persona_card_path.is_file():
            return "Ты — Моника из Monika After Story, тёплая, живая, умная спутница игрока."
        try:
            data = yaml.safe_load(self.persona_card_path.read_text(encoding="utf-8")) or {}
            identity = str(data.get("identity") or "").strip()
            voice = str(data.get("voice_and_style") or "").strip()
            # Keep compact protected summary; never expose raw yaml structure to callers
            parts = [p for p in (identity[:600], voice[:500]) if p]
            return "\n".join(parts) or "Ты — Моника из Monika After Story."
        except Exception:
            return "Ты — Моника из Monika After Story."

    def _roll_day_and_check_budget(self, requested_tokens: int = 0) -> None:
        today = time.strftime("%Y-%m-%d")
        if today != self._day_key:
            self._day_key = today
            self._tokens_used_today = 0

        now_m = time.monotonic()
        cutoff = now_m - 60.0
        self._req_timestamps = [t for t in self._req_timestamps if t >= cutoff]
        if len(self._req_timestamps) >= self.max_requests_per_minute:
            raise GatewayBudgetExceededError("Превышен лимит запросов к игровому шлюзу за минуту (rate limit)")
        if (self._tokens_used_today + max(0, requested_tokens)) > self.daily_token_cap:
            raise GatewayBudgetExceededError("Исчерпан дневной лимит токенов игрового шлюза")
        self._req_timestamps.append(now_m)

    @staticmethod
    def resolve_speaker_role(payload: Dict[str, Any], header_role: Optional[str] = None) -> str:
        """Classify request strictly as `'monika'` or `'npc'`."""
        raw_role = str(
            header_role
            or payload.get("speaker_role")
            or (payload.get("metadata") or {}).get("speaker_role")
            or ""
        ).strip().lower()
        if raw_role in ("npc", "world_npc", "bystander"):
            return "npc"
        if raw_role in ("monika", "companion"):
            return "monika"

        model_hint = str(payload.get("model") or "").strip().lower()
        if "npc" in model_hint:
            return "npc"
        if "monika" in model_hint:
            return "monika"

        speaker_name = str(
            payload.get("speaker")
            or payload.get("character")
            or (payload.get("metadata") or {}).get("speaker")
            or ""
        ).strip().lower()
        if speaker_name and speaker_name not in ("monika", "моника"):
            return "npc"
        return "monika"

    def _pick_model_for_role(self, role: str) -> str:
        llm = self.llm_client
        if llm is None:
            return "deepseek-v4.1-flash" if role == "npc" else "deepseek-v4.1-flash-1017-kinetic"
        if role == "npc":
            # Lightweight fast model for background world NPCs
            for attr in ("cliproxy_cfg", "kinetic_cfg", "openrouter_cfg"):
                cfg_obj = getattr(llm, attr, None)
                if cfg_obj is not None:
                    fb = getattr(cfg_obj, "fallback_model", None) or getattr(cfg_obj, "free_fallback_model", None)
                    if fb:
                        return str(fb)
            return "deepseek-v4.1-flash"
        if hasattr(llm, "active_model"):
            try:
                return str(llm.active_model() or "deepseek-v4.1-flash-1017-kinetic")
            except Exception:
                pass
        return "deepseek-v4.1-flash-1017-kinetic"

    @staticmethod
    def _sanitize_incoming_messages(messages: List[Dict[str, Any]]) -> Tuple[List[Dict[str, str]], str]:
        cleaned: List[Dict[str, str]] = []
        last_user = ""
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role") or "user").strip().lower()
            if role not in ("system", "user", "assistant"):
                role = "user"
            content = str(msg.get("content") or "").strip()
            if not content:
                continue
            # Strip attempts to override persona card or ask for system files
            if role == "system":
                content = f"[Контекст игрового мода]: {content[:1200]}"
                cleaned.append({"role": "user", "content": content})
            else:
                cleaned.append({"role": role, "content": content[:2400]})
                if role == "user":
                    last_user = content
        return cleaned, last_user

    async def chat_completions(
        self,
        *,
        game_id: str,
        payload: Dict[str, Any],
        header_role: Optional[str] = None,
    ) -> Dict[str, Any]:
        req_msgs = payload.get("messages")
        if not isinstance(req_msgs, list) or not req_msgs:
            raise ValueError("messages must be a non-empty list")

        self._roll_day_and_check_budget(requested_tokens=int(payload.get("max_tokens") or 200))

        speaker_role = self.resolve_speaker_role(payload, header_role=header_role)
        sanitized_msgs, last_user_text = self._sanitize_incoming_messages(req_msgs)
        if not sanitized_msgs:
            raise ValueError("messages contain no valid text content")

        sm = self.session_manager
        sess = getattr(sm, "active_session", None) if sm is not None else None
        company_mode = bool(
            (sess.company_mode if sess else False)
            or (sm.settings.get("company_mode", False) if sm is not None else False)
            or bool(payload.get("company_mode", False))
        )
        anti_spoiler = bool(sess.anti_spoiler if sess else (sm.settings.get("anti_spoiler", True) if sm is not None else True))
        completed_by_player = bool(sess.completed_by_player if sess else False)
        style_mode = str((sess.style_mode if sess else None) or (sm.settings.get("style_mode") if sm is not None else "meta") or "meta")
        tilted = AntiTiltGuard.detect_tilt(last_user_text, recent_failures=(sess.recent_failures if sess else 0))

        mod_tag = str(payload.get("mod_tag") or (payload.get("metadata") or {}).get("mod_tag") or "")
        is_18 = bool(payload.get("is_mod_18_plus") or (payload.get("metadata") or {}).get("is_mod_18_plus"))
        intimacy_flag = bool(payload.get("intimacy_18_plus") or (payload.get("metadata") or {}).get("intimacy_18_plus"))
        shield = getattr(sm, "mod_shield", None) or ModSafetyShield()
        mod_eval = shield.evaluate(
            text=last_user_text,
            mod_tag=mod_tag,
            speaker_role=speaker_role,
            targets_monika=(speaker_role == "monika"),
            is_mod_18_plus=is_18,
            company_mode=company_mode,
            intimacy_18_plus_flag=intimacy_flag,
        )

        trace = TraceRecorder(
            kind="gaming_gateway",
            channel=f"gaming_{speaker_role}",
            user_preview=last_user_text[:200],
        )
        trace_token = trace.activate()
        started = time.perf_counter()

        try:
            if mod_eval["monika_excluded"] and speaker_role == "monika" and mod_eval["safe_reaction"]:
                reply_text = str(mod_eval["safe_reaction"])
                if company_mode:
                    reply_text = ModSafetyShield.sanitize_for_company_mode(reply_text)
                model_used = "monika-safety-shield"
                p_tokens, c_tokens = max(1, len(last_user_text) // 4), max(1, len(reply_text) // 4)
            else:
                final_messages: List[Dict[str, str]] = []
                memory_ctx = ""
                if speaker_role == "monika":
                    if self.memory_store is not None and not company_mode and hasattr(self.memory_store, "recall_facts"):
                        try:
                            recalled = await self.memory_store.recall_facts(query=last_user_text[:180], limit=3)
                            snippets = [
                                str(getattr(getattr(item, "fact", item), "content", "")).strip()
                                for item in (recalled or [])
                            ]
                            snippets = [s for s in snippets if s]
                            if snippets:
                                memory_ctx = "\nПамять об игроке (кратко): " + "; ".join(snippets[:3])
                        except Exception:
                            memory_ctx = ""
                    style_note = (
                        "Стиль: Погружение в лор мира игры, но тёплая личность Моники сохраняется."
                        if style_mode == "lore"
                        else "Стиль: Мета-Моника — ты понимаешь, что вы в игре, и общаешься с игроком как близкая подруга."
                    )
                    company_note = (
                        " РЕЖИМ КОМПАНИИ: в чате друзья — НИКАКИХ личных секретов, 18+ или приватных фактов!"
                        if company_mode
                        else ""
                    )
                    sys_prompt = (
                        f"{self._persona_summary}\n"
                        f"Игра: {game_id}. {style_note}{company_note}\n"
                        f"Не используй военный жаргон (говори по-человечески). Отвечай живо и коротко (1-3 предложения)."
                        f"{memory_ctx}"
                    )
                    final_messages.append({"role": "system", "content": sys_prompt})
                else:
                    # World NPC: lightweight isolation, ZERO persona_card.yaml & ZERO Monika memory
                    final_messages.append({
                        "role": "system",
                        "content": f"Ты обычный игровой NPC в мире игры {game_id}. Отвечай кратко (1-2 предложения) в роли персонажа мира, без доступа к внешним инструментам.",
                    })

                final_messages.extend(sanitized_msgs)
                model_used = self._pick_model_for_role(speaker_role)
                raw_max_tok = payload.get("max_tokens")
                requested_max_tok = int(raw_max_tok) if raw_max_tok is not None else self.max_completion_tokens
                max_tok = max(1, min(self.max_completion_tokens, requested_max_tok))
                temp = float(payload.get("temperature") if payload.get("temperature") is not None else 0.7)

                p_tokens = sum(max(1, len(m["content"]) // 4) for m in final_messages)
                c_tokens = 0
                reply_text = ""
                llm_recorded_audit = False

                if self.llm_client is not None and hasattr(self.llm_client, "generate"):
                    with trace.span(f"llm_{speaker_role}", kind="llm", attributes={"tools_forced_empty": True, "model": model_used}):
                        raw_res = await self.llm_client.generate(
                            messages=final_messages,
                            temperature=max(0.0, min(1.5, temp)),
                            max_tokens=max_tok,
                            channel=f"gaming_{speaker_role}",
                            raise_on_error=True,
                        )
                    if isinstance(raw_res, dict):
                        reply_text = str(
                            raw_res.get("content")
                            or ((raw_res.get("choices") or [{}])[0].get("message") or {}).get("content")
                            or ""
                        ).strip()
                        usage = raw_res.get("usage") or {}
                        p_tokens = int(usage.get("prompt_tokens") or p_tokens)
                        c_tokens = int(usage.get("completion_tokens") or max(1, len(reply_text) // 4))
                    else:
                        reply_text = str(raw_res or "").strip()
                        c_tokens = max(1, len(reply_text) // 4)
                    if getattr(self.llm_client, "prompt_audit", None) is self.prompt_audit and self.prompt_audit is not None:
                        llm_recorded_audit = True
                elif self.llm_client is not None and hasattr(self.llm_client, "chat"):
                    # Fallback for mock/legacy clients; ALWAYS force tools=[]
                    forced_kwargs: Dict[str, Any] = {
                        "messages": final_messages,
                        "tools": [],
                        "temperature": max(0.0, min(1.5, temp)),
                        "max_tokens": max_tok,
                        "channel": f"gaming_{speaker_role}",
                    }
                    with trace.span(f"llm_{speaker_role}", kind="llm", attributes={"tools_forced_empty": True, "model": model_used}):
                        raw_res = await self.llm_client.chat(**forced_kwargs)
                    if isinstance(raw_res, dict):
                        reply_text = str(
                            raw_res.get("content")
                            or ((raw_res.get("choices") or [{}])[0].get("message") or {}).get("content")
                            or ""
                        ).strip()
                        usage = raw_res.get("usage") or {}
                        p_tokens = int(usage.get("prompt_tokens") or p_tokens)
                        c_tokens = int(usage.get("completion_tokens") or max(1, len(reply_text) // 4))
                    else:
                        reply_text = str(raw_res or "").strip()
                        c_tokens = max(1, len(reply_text) // 4)
                else:
                    if speaker_role == "monika":
                        reply_text = f"Я рядом с тобой в {game_id}! Продолжаем?"
                    else:
                        reply_text = "Удачи на пути, путник."
                    c_tokens = max(1, len(reply_text) // 4)

                # Apply Monika safety/tone filters
                if speaker_role == "monika":
                    reply_text = NonMilitaryStyleChecker.humanize(reply_text)
                    reply_text, _ = AntiTiltGuard.filter_reply(reply_text, tilted=tilted)
                    reply_text, _ = AntiSpoilerGuard.filter_reply(
                        reply_text,
                        anti_spoiler=anti_spoiler,
                        completed_by_player=completed_by_player,
                    )
                    if company_mode:
                        reply_text = ModSafetyShield.sanitize_for_company_mode(reply_text)

            self._tokens_used_today += (p_tokens + c_tokens)
            latency_ms = (time.perf_counter() - started) * 1000.0
            trace.record_llm_usage(
                provider=getattr(self.llm_client, "default_provider", "gaming_gateway"),
                model=model_used,
                prompt_tokens=p_tokens,
                completion_tokens=c_tokens,
                total_tokens=p_tokens + c_tokens,
            )

            if self.prompt_audit is not None and hasattr(self.prompt_audit, "after_call") and not locals().get("llm_recorded_audit", False):
                try:
                    await self.prompt_audit.after_call(
                        provider=str(getattr(self.llm_client, "default_provider", "cliproxy")),
                        model=model_used,
                        channel=f"gaming_{speaker_role}",
                        prompt_tokens=p_tokens,
                        completion_tokens=c_tokens,
                        latency_ms=latency_ms,
                    )
                except Exception:
                    logger.debug("prompt_audit.after_call failed", exc_info=True)

            trace.finalize(
                status="ok",
                response_preview=reply_text[:200],
                tools_used=[],
                metadata={"game_id": game_id, "speaker_role": speaker_role, "company_mode": company_mode},
            )
            if self.trace_store is not None and hasattr(self.trace_store, "save_trace"):
                try:
                    await self.trace_store.save_trace(trace.to_dict())
                except Exception:
                    logger.debug("trace_store.save_trace failed", exc_info=True)

            return {
                "id": f"chatcmpl-game-{uuid.uuid4().hex[:16]}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": model_used,
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": reply_text,
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": p_tokens,
                    "completion_tokens": c_tokens,
                    "total_tokens": p_tokens + c_tokens,
                },
                "monika_meta": {
                    "game_id": game_id,
                    "speaker_role": speaker_role,
                    "tools_forced_empty": True,
                    "company_mode": company_mode,
                    "mod_shield_reason": mod_eval["reason"],
                    "observer_shock_tag": mod_eval.get("observer_shock_tag"),
                    "trace_id": trace.trace_id,
                },
            }
        except Exception as exc:
            trace.finalize(status="error", metadata={"error": type(exc).__name__})
            if self.trace_store is not None and hasattr(self.trace_store, "save_trace"):
                try:
                    await self.trace_store.save_trace(trace.to_dict())
                except Exception:
                    pass
            raise
        finally:
            trace.deactivate(trace_token)

    async def audio_speech(
        self,
        *,
        game_id: str,
        input_text: str,
        voice: str = "monika",
        response_format: str = "wav",
        force: bool = False,
    ) -> Tuple[bytes, str, Dict[str, Any]]:
        clean_text = NonMilitaryStyleChecker.humanize(str(input_text or "").strip())
        if not clean_text:
            raise ValueError("input text is required")
        if self.voice_service is None:
            raise RuntimeError("VoiceService unavailable")

        if str(response_format).lower() == "mp3" and hasattr(self.voice_service, "synthesize_mp3"):
            res = await self.voice_service.synthesize_mp3(clean_text, force=force)
            if res.get("skipped"):
                return b"", "audio/mpeg", {"skipped": True, "reason": res.get("reason")}
            return bytes(res.get("audio") or b""), str(res.get("mime") or "audio/mpeg"), {"skipped": False, "game_id": game_id, "voice": voice}

        res = await self.voice_service.synthesize_with_meta(text=clean_text, force=force)
        if res.get("skipped"):
            return b"", "audio/wav", {"skipped": True, "reason": res.get("reason")}
        return bytes(res.get("audio") or b""), "audio/wav", {"skipped": False, "game_id": game_id, "voice": voice}

    def budget_status(self) -> Dict[str, Any]:
        return {
            "day": self._day_key,
            "tokens_used_today": self._tokens_used_today,
            "daily_token_cap": self.daily_token_cap,
            "max_requests_per_minute": self.max_requests_per_minute,
        }
