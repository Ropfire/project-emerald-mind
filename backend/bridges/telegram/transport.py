"""Pure async httpx Telegram Bot API v2 transport, refactored TelegramBridge, and FastAPI router."""
from __future__ import annotations

import asyncio
import inspect
import logging
import os
import random
import re
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Optional, Tuple, Union

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from backend.bridges.telegram.debounce import (
    BufferedMessage,
    CallbackGuard,
    IncomingBurst,
    MessageRingCache,
    SlidingDebouncer,
    evaluate_edit_diff,
)
from backend.bridges.telegram.decision_layer import DecisionResult, build_telegram_decision_instruction, is_decision_json, parse_decision_output
from backend.bridges.telegram.formatting import escape_tg_html, normalize_tg_monika_speech, split_mas_bubbles
from backend.bridges.telegram.media_and_creations import (
    DEFAULT_MONIKA_STICKER_PACK,
    MAX_ATTACHMENT_BYTES,
    StickerCacheManager,
    extract_video_note_audio_and_frame,
    process_incoming_attachment,
)
from backend.bridges.telegram.outbox import TelegramOutbox
from backend.bridges.telegram.presence_and_rhythm import (
    PLAYER_STATES,
    TelegramPresenceTracker,
    build_mas_handoff_greeting,
)
from backend.hygiene.tool_leak_filter import clean_tool_leaks

logger = logging.getLogger("monika.telegram")

ALLOWED_UPDATES = ["message", "edited_message", "message_reaction", "callback_query"]
_MAX_TELEGRAM_MESSAGE = 4000
_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_RELATIVE_TIME_RE = re.compile(
    r"^через\s+(\d{1,4})\s*(м|мин|минут[уы]?|ч|час(?:а|ов)?|д|дн(?:я|ей)|день)\s+(.+)$",
    re.IGNORECASE,
)
_ISO_PREFIX_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})?)\s+(.+)$"
)


def parse_allowed_users(raw: Optional[Union[str, Iterable[Any]]]) -> FrozenSet[int]:
    """Strictly parses allowed Telegram integer user IDs (fail-closed)."""
    if raw is None:
        return frozenset()
    items: Iterable[Any]
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",") if part.strip()]
    else:
        items = raw

    allowed: set[int] = set()
    for item in items:
        if isinstance(item, bool):
            continue
        if isinstance(item, int):
            if item > 0:
                allowed.add(item)
            continue
        if isinstance(item, str):
            token = item.strip()
            if token and re.fullmatch(r"\d+", token):
                uid = int(token)
                if uid > 0:
                    allowed.add(uid)
    return frozenset(allowed)


def _split_chunks(text: str, max_len: int = _MAX_TELEGRAM_MESSAGE) -> List[str]:
    clean = (text or "").strip()
    if not clean:
        return []
    if len(clean) <= max_len:
        return [clean]
    chunks: List[str] = []
    remaining = clean
    while remaining:
        if len(remaining) <= max_len:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n", 0, max_len)
        if split_at < max_len // 3:
            split_at = remaining.rfind(" ", 0, max_len)
        if split_at < max_len // 3:
            split_at = max_len
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip()
    return chunks


def _parse_remind_args(args: str, now: Optional[datetime] = None) -> Tuple[str, Optional[datetime]]:
    clean = (args or "").strip()
    if not clean:
        return "", None
    ref = now.astimezone(timezone.utc) if (now and now.tzinfo) else (
        now.replace(tzinfo=timezone.utc) if now else datetime.now(timezone.utc)
    )
    rel_match = _RELATIVE_TIME_RE.match(clean)
    if rel_match:
        amount = int(rel_match.group(1))
        unit = rel_match.group(2).lower()
        body = rel_match.group(3).strip()
        if unit.startswith("м"):
            return body, ref + timedelta(minutes=amount)
        if unit.startswith("ч"):
            return body, ref + timedelta(hours=amount)
        return body, ref + timedelta(days=amount)

    iso_match = _ISO_PREFIX_RE.match(clean)
    if iso_match:
        raw_dt = iso_match.group(1).replace(" ", "T")
        if raw_dt.endswith("Z"):
            raw_dt = raw_dt[:-1] + "+00:00"
        body = iso_match.group(2).strip()
        try:
            dt = datetime.fromisoformat(raw_dt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return body, dt.astimezone(timezone.utc)
        except ValueError:
            pass
    return clean, None


async def _wav_to_ogg_opus(wav_bytes: bytes) -> Optional[bytes]:
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin or not wav_bytes:
        return None
    try:
        proc = await asyncio.create_subprocess_exec(
            ffmpeg_bin,
            "-y",
            "-loglevel",
            "error",
            "-i",
            "pipe:0",
            "-c:a",
            "libopus",
            "-b:a",
            "32k",
            "-ar",
            "24000",
            "-f",
            "ogg",
            "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(input=wav_bytes), timeout=20.0)
        if proc.returncode == 0 and stdout:
            return stdout
    except Exception as exc:
        logger.debug("ffmpeg WAV->OGG conversion skipped: %s", exc)
    return None


class TelegramBridge:
    """
    Pure-httpx Telegram Smartphone Bridge for Monika AI Agent.
    Maintains fail-closed allowlist, private-chat isolation, Outbox, pre-AgentLoop debouncing,
    1-call Decision Layer, presence/check-in backoff, and hybrid sticker VLM caching.
    """

    def __init__(
        self,
        agent_loop: Any,
        memory_store: Any,
        *,
        token: Optional[str] = None,
        allowed_users: Optional[Union[str, Iterable[Any]]] = None,
        mood_engine: Optional[Any] = None,
        reminder_store: Optional[Any] = None,
        voice_service: Optional[Any] = None,
        llm_client: Optional[Any] = None,
        smarthome_service: Optional[Any] = None,
        recipe_engine: Optional[Any] = None,
        notification_router: Optional[Any] = None,
        mas_session_store: Optional[Any] = None,
        vision_analyzer: Optional[Any] = None,
        proactive_router: Optional[Any] = None,
        invite_engine: Optional[Any] = None,
        diary_dir: Optional[Union[str, Path]] = None,
        poll_timeout: int = 25,
        poll_interval: float = 1.0,
        reminder_check_interval: float = 60.0,
        api_base_url: str = "https://api.telegram.org",
        http_client: Optional[httpx.AsyncClient] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
        debounce_enabled: bool = False,
        debounce_short_seconds: float = 3.5,
        debounce_long_seconds: float = 1.5,
    ):
        self.agent_loop = agent_loop
        self.store = memory_store
        self.mood_engine = mood_engine
        self.reminder_store = reminder_store
        self.voice_service = voice_service
        self.llm_client = llm_client or getattr(agent_loop, "llm", None)
        self.smarthome_service = smarthome_service
        self.recipe_engine = recipe_engine
        self.notification_router = notification_router
        self.mas_session_store = mas_session_store
        self.vision_analyzer = vision_analyzer or getattr(agent_loop, "vision_analyzer", None)
        self.proactive_router = proactive_router
        self.invite_engine = invite_engine
        self.proactive_meme_chance: float = 0.20
        self._last_evening_invite_date: Dict[int, str] = {}
        self._dialog_turns_since_sticker: Dict[int, int] = {}

        raw_diary = diary_dir if isinstance(diary_dir, (str, Path)) else getattr(memory_store, "diary_dir", None)
        resolved_diary = raw_diary if isinstance(raw_diary, (str, Path)) else Path("memory_diary")
        self.diary_dir = Path(resolved_diary).resolve().absolute()

        raw_token = os.getenv("MONIKA_TELEGRAM_TOKEN", "") if token is None else token
        self._token: str = (raw_token or "").strip()

        raw_allowed = os.getenv("MONIKA_TELEGRAM_ALLOWED_USERS", "") if allowed_users is None else allowed_users
        self.allowed_users: FrozenSet[int] = parse_allowed_users(raw_allowed)

        self.poll_timeout: int = max(0, int(poll_timeout))
        self.poll_interval: float = max(0.05, float(poll_interval))
        self.reminder_check_interval: float = max(1.0, float(reminder_check_interval))
        self.api_base_url: str = api_base_url.rstrip("/")
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))

        self._external_client: Optional[httpx.AsyncClient] = http_client
        self._owned_client: Optional[httpx.AsyncClient] = None
        self._task: Optional[asyncio.Task] = None
        self._offset: int = 0
        self._processed_updates: int = 0
        self._rejected_updates: int = 0
        self._reactions_count: int = 0
        self._last_poll_at: Optional[datetime] = None
        self._last_reminder_check_monotonic: float = 0.0
        self._last_checkin_eval_monotonic: float = 0.0
        self._last_error: Optional[str] = None
        self._in_flight_deleted_notice_ts: Optional[datetime] = None
        self._bg_tasks: set[asyncio.Task] = set()

        raw_db_path = getattr(memory_store, "db_path", None)
        db_path = raw_db_path if isinstance(raw_db_path, (str, Path)) else None
        self.outbox: Optional[TelegramOutbox] = TelegramOutbox(db_path, now_fn=self._now_fn) if db_path else None
        self.presence: Optional[TelegramPresenceTracker] = TelegramPresenceTracker(db_path, now_fn=self._now_fn) if db_path else None
        self.sticker_cache: Optional[StickerCacheManager] = StickerCacheManager(db_path, now_fn=self._now_fn) if db_path else None
        self.ring_cache = MessageRingCache(db_path=db_path, maxlen=30)
        self.callback_guard = CallbackGuard(now_fn=self._now_fn)
        self._tts_replay_texts: Dict[str, str] = {}
        self._sent_media_cache: Dict[Tuple[int, int], Dict[str, str]] = {}
        self.debounce_enabled = bool(debounce_enabled)
        self.debouncer = SlidingDebouncer(
            self._process_debounced_burst,
            short_delay_s=debounce_short_seconds,
            long_delay_s=debounce_long_seconds,
        )

    def _sanitize_error(self, message: str) -> str:
        if self._token and self._token in message:
            return message.replace(self._token, "<redacted>")
        return message

    def is_configured(self) -> bool:
        return bool(self._token) and bool(self.allowed_users)

    def is_authorized(self, user_id: Any) -> bool:
        if not self.allowed_users:
            return False
        if isinstance(user_id, bool) or not isinstance(user_id, int):
            return False
        return user_id in self.allowed_users

    def _get_client(self) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        if self._owned_client is None or self._owned_client.is_closed:
            proxy_url = (os.getenv("MONIKA_TELEGRAM_PROXY") or "").strip() or None
            kwargs: Dict[str, Any] = {"timeout": httpx.Timeout(self.poll_timeout + 15.0, connect=10.0)}
            if proxy_url:
                kwargs["proxy"] = proxy_url
            self._owned_client = httpx.AsyncClient(**kwargs)
        return self._owned_client

    async def _ensure_subsystems(self) -> None:
        if self.outbox is not None:
            await self.outbox.initialize()
        if self.presence is not None:
            await self.presence.initialize()
        if self.sticker_cache is not None:
            await self.sticker_cache.initialize()
        await self.ring_cache.initialize()

    async def api_call(
        self,
        method: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        if not self._token:
            raise RuntimeError("MONIKA_TELEGRAM_TOKEN is not configured")
        url = f"{self.api_base_url}/bot{self._token}/{method}"
        client = self._get_client()
        kwargs: Dict[str, Any] = {"json": payload or {}}
        if timeout is not None:
            kwargs["timeout"] = timeout
        try:
            response = await client.post(url, **kwargs)
            response.raise_for_status()
            data = response.json()
        except Exception as exc:
            err_text = str(exc).strip() or type(exc).__name__
            safe_err = self._sanitize_error(err_text)
            self._last_error = safe_err
            raise RuntimeError(f"Telegram API error ({method}): {safe_err}") from None
        if not isinstance(data, dict) or not data.get("ok"):
            desc = self._sanitize_error(str(data.get("description") if isinstance(data, dict) else data))
            self._last_error = desc
            raise RuntimeError(f"Telegram API rejected {method}: {desc}")
        return data

    async def send_chat_action(self, chat_id: int, action: str = "typing") -> None:
        try:
            await self.api_call("sendChatAction", {"chat_id": chat_id, "action": action})
        except Exception:
            pass

    async def set_message_reaction(self, chat_id: int, message_id: int, emoji: str, *, is_big: bool = False) -> bool:
        try:
            await self.api_call(
                "setMessageReaction",
                {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "reaction": [{"type": "emoji", "emoji": emoji}],
                    "is_big": bool(is_big),
                },
            )
            self._reactions_count += 1
            return True
        except Exception as exc:
            if "not found" in str(exc).lower():
                await self.on_message_deleted(chat_id, message_id)
            return False

    async def on_message_deleted(self, chat_id: int, message_id: int) -> None:
        """Hook ready for in-flight or future Bot API message deletion events."""
        logger.debug("Observed deleted message in flight: chat=%s msg=%s", chat_id, message_id)

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        parse_mode: Optional[str] = None,
        reply_to_message_id: Optional[int] = None,
        reply_markup: Optional[Dict[str, Any]] = None,
        disable_notification: bool = False,
        use_outbox_on_failure: bool = True,
    ) -> List[Dict[str, Any]]:
        cleaned_text = clean_tool_leaks(str(text or "")).text
        chunks = _split_chunks(cleaned_text)
        if not chunks:
            return []
        results: List[Dict[str, Any]] = []
        for idx, chunk in enumerate(chunks):
            payload: Dict[str, Any] = {"chat_id": chat_id, "text": chunk}
            if parse_mode:
                payload["parse_mode"] = parse_mode
            if reply_to_message_id and idx == 0:
                payload["reply_to_message_id"] = reply_to_message_id
            if reply_markup and idx == len(chunks) - 1:
                payload["reply_markup"] = reply_markup
            if disable_notification:
                payload["disable_notification"] = True
            try:
                res = await self.api_call("sendMessage", payload)
                results.append(res)
                msg_res = res.get("result") if isinstance(res, dict) else None
                if isinstance(msg_res, dict) and msg_res.get("message_id"):
                    await self.ring_cache.record(chat_id, int(msg_res["message_id"]), "assistant", chunk)
            except Exception as exc:
                low = str(exc).lower()
                if "message to be replied" in low or "message to reply not found" in low:
                    await self.on_message_deleted(chat_id, int(reply_to_message_id or 0))
                    payload.pop("reply_to_message_id", None)
                    res = await self.api_call("sendMessage", payload)
                    results.append(res)
                    continue
                if parse_mode and ("can't parse entities" in low or "parse" in low):
                    payload.pop("parse_mode", None)
                    res = await self.api_call("sendMessage", payload)
                    results.append(res)
                    continue
                if use_outbox_on_failure and self.outbox is not None:
                    await self.outbox.enqueue(chat_id, payload, kind="sendMessage")
                    return results
                raise
        if results:
            me = getattr(self, "milestone_engine", None)
            if me is not None and hasattr(me, "record_capability_success"):
                try:
                    await me.record_capability_success("first_telegram", channel="telegram", context_meta={"chat_id": chat_id})
                except Exception:
                    pass
        return results

    async def flush_outbox(self) -> Dict[str, int]:
        if self.outbox is None:
            return {"sent": 0, "retried": 0, "expired": 0, "failed": 0}

        async def _deliver(chat_id: int, kind: str, payload: Dict[str, Any]) -> Any:
            method = "sendMessage" if kind == "sendMessage" else kind
            return await self.api_call(method, {"chat_id": chat_id, **payload})

        return await self.outbox.flush(_deliver)

    async def register_commands(self) -> bool:
        if not self.is_configured():
            return False
        cmds = [
            {"command": "now", "description": "Статус присутствия и тихие режимы"},
            {"command": "status", "description": "Состояние Моники и привязанность"},
            {"command": "thought", "description": "Спонтанная мысль Моники"},
            {"command": "diary", "description": "Последняя запись дневника"},
            {"command": "watched", "description": "Что мы недавно смотрели вместе"},
            {"command": "remind", "description": "Создать напоминание"},
            {"command": "reminders", "description": "Активные напоминания"},
            {"command": "home", "description": "Умный дом (Home Assistant)"},
            {"command": "weather", "description": "Погода 168ч и одежда"},
            {"command": "shop", "description": "Список покупок"},
            {"command": "timers", "description": "Активные таймеры"},
            {"command": "countdown", "description": "Отсчёты важных дат"},
            {"command": "silent", "description": "Тихий режим голоса"},
        ]
        try:
            await self.api_call("setMyCommands", {"commands": cmds})
            return True
        except Exception:
            return False

    async def _download_telegram_file(self, file_id: str) -> Tuple[bytes, str]:
        info = await self.api_call("getFile", {"file_id": file_id})
        file_path = str((info.get("result") or {}).get("file_path") or "").strip().lstrip("/")
        if not file_path:
            raise RuntimeError("Telegram getFile returned empty file_path")
        url = f"{self.api_base_url}/file/bot{self._token}/{file_path}"
        client = self._get_client()
        try:
            resp = await client.get(url)
            resp.raise_for_status()
            if len(resp.content) > MAX_ATTACHMENT_BYTES:
                raise RuntimeError("File exceeds 10 MB RAM limit")
            return resp.content, Path(file_path).name or "file.bin"
        except Exception as exc:
            safe_err = self._sanitize_error(str(exc))
            self._last_error = safe_err
            raise RuntimeError(f"Telegram file download error: {safe_err}") from None

    async def _post_multipart(
        self,
        method: str,
        *,
        data_fields: Dict[str, str],
        files_fields: Dict[str, Tuple[str, bytes, str]],
    ) -> Dict[str, Any]:
        if not self._token:
            raise RuntimeError("MONIKA_TELEGRAM_TOKEN is not configured")
        url = f"{self.api_base_url}/bot{self._token}/{method}"
        client = self._get_client()
        try:
            resp = await client.post(url, data=data_fields, files=files_fields)
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            safe_err = self._sanitize_error(str(exc).strip() or type(exc).__name__)
            self._last_error = safe_err
            raise RuntimeError(f"Telegram API error ({method}): {safe_err}") from None
        if not isinstance(data, dict) or not data.get("ok"):
            desc = self._sanitize_error(str(data.get("description") if isinstance(data, dict) else data))
            self._last_error = desc
            raise RuntimeError(f"Telegram API rejected {method}: {desc}")
        return data

    async def send_voice(self, chat_id: int, ogg_bytes: bytes, *, filename: str = "reply.ogg") -> Dict[str, Any]:
        return await self._post_multipart(
            "sendVoice",
            data_fields={"chat_id": str(chat_id)},
            files_fields={"voice": (filename, ogg_bytes, "audio/ogg")},
        )

    async def send_document(self, chat_id: int, raw_bytes: bytes, *, filename: str = "output.txt", caption: str = "") -> Dict[str, Any]:
        return await self._post_multipart(
            "sendDocument",
            data_fields={"chat_id": str(chat_id), "caption": caption[:900]},
            files_fields={"document": (filename, raw_bytes, "application/octet-stream")},
        )

    async def send_sticker(self, chat_id: int, file_id: str, *, disable_notification: bool = False) -> Dict[str, Any]:
        return await self.api_call(
            "sendSticker",
            {"chat_id": chat_id, "sticker": file_id, "disable_notification": bool(disable_notification)},
        )

    async def start(self) -> bool:
        if self._task is not None and not self._task.done():
            return True
        if not self._token or not self.allowed_users:
            return False
        await self._ensure_subsystems()
        await self.register_commands()
        if self.sticker_cache is not None and self.is_configured():
            init_task = asyncio.create_task(self.ensure_sticker_pack_indexed())
            self._bg_tasks.add(init_task)
            init_task.add_done_callback(self._bg_tasks.discard)
        self._task = asyncio.create_task(self._poll_loop())
        logger.info("Telegram bridge started (allowed_users=%d)", len(self.allowed_users))
        return True

    async def stop(self) -> None:
        await self.debouncer.shutdown()
        for bg in list(self._bg_tasks):
            if not bg.done():
                bg.cancel()
        if self._bg_tasks:
            await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
            self._bg_tasks.clear()
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        if self._owned_client is not None and not self._owned_client.is_closed:
            await self._owned_client.aclose()
            self._owned_client = None
        for comp in (self.outbox, self.presence, self.sticker_cache, self.ring_cache):
            if comp is not None:
                try:
                    await comp.close()
                except Exception:
                    pass

    async def _poll_loop(self) -> None:
        while True:
            try:
                await self.poll_once()
                if self.outbox is not None and await self.outbox.pending_count() > 0:
                    await self.flush_outbox()
                now_mono = asyncio.get_running_loop().time()
                if self.reminder_store is not None and (now_mono - self._last_reminder_check_monotonic) >= self.reminder_check_interval:
                    self._last_reminder_check_monotonic = now_mono
                    await self.send_reminder_notifications()
                    if self.presence is not None:
                        for _uid in sorted(self.allowed_users):
                            try:
                                await self._sync_mas_active_exit(_uid)
                            except Exception:
                                pass
                    if self.notification_router is not None and hasattr(self.notification_router, "check_escalations"):
                        await self.notification_router.check_escalations()
                if self.presence is not None and (now_mono - self._last_checkin_eval_monotonic) >= max(300.0, self.reminder_check_interval):
                    self._last_checkin_eval_monotonic = now_mono
                    await self.check_presence_checkins()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_error = self._sanitize_error(str(exc))
                logger.warning("Telegram poll cycle error: %s", self._last_error)
            await asyncio.sleep(self.poll_interval)

    async def poll_once(self) -> List[Dict[str, Any]]:
        if not self.allowed_users:
            return []
        data = await self.api_call(
            "getUpdates",
            {
                "offset": self._offset,
                "timeout": self.poll_timeout,
                "allowed_updates": ALLOWED_UPDATES,
            },
            timeout=self.poll_timeout + 10.0,
        )
        self._last_poll_at = self._now_fn()
        self._last_error = None

        updates = data.get("result") or []
        outcomes: List[Dict[str, Any]] = []
        for update in updates:
            update_id = update.get("update_id")
            if isinstance(update_id, int):
                self._offset = max(self._offset, update_id + 1)
            outcomes.append(await self.handle_update(update))
        return outcomes

    async def handle_update(self, update: Dict[str, Any]) -> Dict[str, Any]:
        if not self.allowed_users:
            self._rejected_updates += 1
            return {"handled": False, "reason": "empty_allowlist"}
        if not isinstance(update, dict):
            return {"handled": False, "reason": "invalid_update"}

        if isinstance(update.get("callback_query"), dict):
            return await self._handle_callback_query(update["callback_query"])

        if isinstance(update.get("message_reaction"), dict):
            return await self._handle_message_reaction(update["message_reaction"])

        if isinstance(update.get("edited_message"), dict):
            return await self._handle_edited_message(update["edited_message"])

        message = update.get("message")
        if not isinstance(message, dict):
            return {"handled": False, "reason": "no_message"}

        sender = message.get("from") or {}
        chat = message.get("chat") or {}
        sender_id = sender.get("id")
        chat_id = chat.get("id")
        chat_type = chat.get("type")

        if not self.is_authorized(sender_id):
            self._rejected_updates += 1
            return {"handled": False, "reason": "unauthorized"}
        if chat_type is not None and chat_type != "private":
            self._rejected_updates += 1
            return {"handled": False, "reason": "non_private_chat"}
        if isinstance(chat_id, bool) or not isinstance(chat_id, int):
            return {"handled": False, "reason": "invalid_chat_id"}

        await self._ensure_subsystems()
        msg_id = int(message.get("message_id") or 0)
        text, is_voice_turn, extra_ctx, early_ret = await self._extract_message_content(chat_id, message)
        if early_ret is not None:
            return early_ret
        if not text:
            return {"handled": False, "reason": "no_text"}

        self._processed_updates += 1
        if self.notification_router is not None and hasattr(self.notification_router, "record_telegram_activity"):
            self.notification_router.record_telegram_activity()

        if msg_id:
            reply_to = (message.get("reply_to_message") or {}).get("message_id")
            await self.ring_cache.record(chat_id, msg_id, "user", text, reply_to_id=reply_to)

        if self.presence is not None:
            await self.presence.record_user_reply(chat_id, text=text)

        if text.startswith("/"):
            reply_text, command = await self._handle_command(text, chat_id=chat_id)
            markup = getattr(self, "_pending_cmd_markup", None)
            self._pending_cmd_markup = None
            if (reply_text or "").strip():
                await self.send_message(chat_id, reply_text, reply_markup=markup)
            return {"handled": True, "command": command, "reply": reply_text}

        reply_quote = ""
        rep = message.get("reply_to_message") or {}
        if isinstance(rep, dict):
            cached = self.ring_cache.lookup(chat_id, int(rep.get("message_id") or 0))
            reply_quote = (cached or {}).get("text") or str(rep.get("text") or rep.get("caption") or "")[:200]

        if self.debounce_enabled:
            await self.debouncer.push(
                BufferedMessage(
                    message_id=msg_id,
                    chat_id=chat_id,
                    user_id=int(sender_id),
                    text=text,
                    reply_to_message_id=msg_id,
                    reply_quote=reply_quote,
                    attachments=[extra_ctx] if extra_ctx else [],
                )
            )
            return {"handled": True, "debounced": True, "message_id": msg_id}

        eff_text = f"[В ответ на: {reply_quote}]\n{text}" if reply_quote else text
        return await self._execute_agent_turn(
            chat_id=chat_id,
            sender_id=int(sender_id),
            text=eff_text,
            is_voice_turn=is_voice_turn,
            reply_to_message_id=msg_id or None,
            extra_ctx=extra_ctx,
        )

    async def _extract_message_content(
        self, chat_id: int, message: Dict[str, Any]
    ) -> Tuple[str, bool, Dict[str, Any], Optional[Dict[str, Any]]]:
        text = (message.get("text") or message.get("caption") or "").strip()
        is_voice_turn = False
        extra_ctx: Dict[str, Any] = {}

        # 1. Voice / Audio
        voice_obj = message.get("voice") or message.get("audio")
        if not text and isinstance(voice_obj, dict) and voice_obj.get("file_id"):
            if self.voice_service is None:
                await self.send_message(chat_id, "Голосовая подсистема сейчас недоступна.")
                return "", False, {}, {"handled": True, "reason": "voice_unavailable"}
            file_size = int(voice_obj.get("file_size") or 0)
            max_stt_bytes = int(getattr(self.voice_service, "max_stt_bytes", MAX_ATTACHMENT_BYTES))
            if file_size > max_stt_bytes:
                await self.send_message(chat_id, "Голосовое сообщение слишком большое для распознавания.")
                return "", False, {}, {"handled": True, "reason": "voice_too_large"}
            try:
                audio_bytes, fname = await self._download_telegram_file(str(voice_obj["file_id"]))
                tr = await self.voice_service.transcribe(audio_bytes=audio_bytes, filename=fname, language="ru")
                text = str((tr or {}).get("text") or "").strip()
                is_voice_turn = True
            except Exception as exc:
                await self.send_message(chat_id, "Не получилось разобрать голосовое сообщение - попробуй, пожалуйста, ещё раз.")
                return "", False, {}, {"handled": True, "reason": "voice_transcribe_failed", "error": self._sanitize_error(str(exc))}
            if not text:
                await self.send_message(chat_id, "Кажется, в голосовом сообщении была тишина.")
                return "", False, {}, {"handled": True, "reason": "empty_voice_transcript"}

        # 2. Sticker
        sticker_obj = message.get("sticker")
        if isinstance(sticker_obj, dict) and sticker_obj.get("file_unique_id"):
            fuid = str(sticker_obj["file_unique_id"])
            fid = str(sticker_obj.get("file_id") or "")
            if self.sticker_cache is not None:
                async def _load_st() -> Optional[bytes]:
                    if not fid or not self._token:
                        return None
                    data, _ = await self._download_telegram_file(fid)
                    return data
                st_res = await self.sticker_cache.get_or_analyze_sticker(
                    file_unique_id=fuid,
                    file_id=fid,
                    set_name=sticker_obj.get("set_name"),
                    emoji=sticker_obj.get("emoji"),
                    image_bytes_loader=_load_st,
                    vlm_analyzer=self.vision_analyzer,
                )
                st_desc = f"[Игрок прислал стикер: {st_res.get('vlm_description', '')}]"
                text = f"{text}\n{st_desc}".strip() if text else st_desc
                extra_ctx["sticker_cache_hit"] = bool(st_res.get("cache_hit"))

        # 3. Document (.pdf / code / logs / uncompressed image) -> RAM + SecretRedactor + Tier C prompt_fence (tainted=True)
        doc_obj = message.get("document")
        if isinstance(doc_obj, dict) and doc_obj.get("file_id"):
            fname = str(doc_obj.get("file_name") or "document.txt")
            fsize = int(doc_obj.get("file_size") or 0)
            if fsize > MAX_ATTACHMENT_BYTES:
                await self.send_message(chat_id, "Файл больше 10 МБ - я не буду перегружать память.")
                return "", False, {}, {"handled": True, "reason": "doc_too_large"}
            try:
                raw_doc, _ = await self._download_telegram_file(str(doc_obj["file_id"]))
                if fname.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
                    from backend.perception.vision import encode_image_data_uri

                    img_uri = encode_image_data_uri(raw_doc)
                    if img_uri:
                        extra_ctx.setdefault("image_data_uris", []).append(img_uri)
                        text = f"{text}\n[Игрок прислал изображение: {fname}]".strip() if text else f"[Игрок прислал изображение: {fname}]"
                    else:
                        text = f"{text}\n[Игрок прислал изображение {fname}]".strip()
                else:
                    att = await process_incoming_attachment(
                        kind="document",
                        raw_bytes=raw_doc,
                        filename=fname,
                        source_label=f"telegram_doc:{fname}",
                    )
                    extra_ctx["tainted"] = True
                    text = f"{text}\n{att['text']}".strip() if text else att["text"]
            except Exception as exc:
                logger.warning("Telegram document processing failed (%s): %s", fname, self._sanitize_error(str(exc)))
                text = f"{text}\n[Не удалось скачать или прочитать файл {fname}]".strip()

        # 4. Forwarded post -> Tier C prompt_fence (tainted=True)
        if message.get("forward_origin") or message.get("forward_from") or message.get("forward_from_chat"):
            att = await process_incoming_attachment(
                kind="forward",
                text_content=text,
                source_label="telegram_forward",
            )
            extra_ctx["tainted"] = True
            text = att["text"]

        # 5. Photo -> Direct multimodal data-URI (with VLM fallback in AgentLoop if model is text-only)
        photos = message.get("photo")
        if isinstance(photos, list) and photos:
            best = photos[-1]
            if isinstance(best, dict) and best.get("file_id"):
                try:
                    raw_img, _ = await self._download_telegram_file(str(best["file_id"]))
                    from backend.perception.vision import encode_image_data_uri, extract_vision_text

                    img_uri = encode_image_data_uri(raw_img)
                    if img_uri:
                        extra_ctx.setdefault("image_data_uris", []).append(img_uri)
                    elif self.vision_analyzer is not None and hasattr(self.vision_analyzer, "analyze_image_bytes"):
                        photo_kw: Dict[str, Any] = {"prompt": "Опиши фото от игрока для Моники."}
                        try:
                            if "purpose" in inspect.signature(self.vision_analyzer.analyze_image_bytes).parameters:
                                photo_kw["purpose"] = "user_photo"
                        except Exception:
                            pass
                        vdesc = extract_vision_text(
                            await self.vision_analyzer.analyze_image_bytes(raw_img, **photo_kw)
                        )
                        if vdesc:
                            text = f"{text}\n[Фото от игрока: {vdesc}]".strip()
                except Exception:
                    pass
            if not text:
                text = "[Игрок прислал фото]"

        # 6. Video note
        vnote = message.get("video_note")
        if isinstance(vnote, dict) and vnote.get("file_id"):
            try:
                raw_vid, _ = await self._download_telegram_file(str(vnote["file_id"]))
                aud, _ = await extract_video_note_audio_and_frame(raw_vid)
                if aud and self.voice_service is not None:
                    tr = await self.voice_service.transcribe(audio_bytes=aud, filename="vnote.ogg", language="ru")
                    tr_txt = str((tr or {}).get("text") or "").strip()
                    if tr_txt:
                        text = f"{text}\n[Видеокружок: {tr_txt}]".strip()
            except Exception:
                pass
            if not text:
                text = "[Игрок прислал видеокружок]"

        # 7. If user replies to a photo/meme message without sending a new image, forward that image too
        text = await self._attach_reply_media_if_any(chat_id, message, text, extra_ctx)

        # URL marker -> tainted
        if _URL_RE.search(text):
            extra_ctx["tainted"] = True

        return text, is_voice_turn, extra_ctx, None

    def _remember_sent_media(
        self,
        chat_id: int,
        message_id: Optional[int],
        *,
        path: str,
        mime_type: str = "",
        caption: str = "",
        visual_summary: str = "",
    ) -> None:
        if not isinstance(message_id, int) or isinstance(message_id, bool) or message_id <= 0:
            return
        self._sent_media_cache[(int(chat_id), int(message_id))] = {
            "path": str(path or ""),
            "mime_type": str(mime_type or ""),
            "caption": str(caption or ""),
            "visual_summary": str(visual_summary or ""),
        }
        while len(self._sent_media_cache) > 128:
            oldest_key = next(iter(self._sent_media_cache))
            self._sent_media_cache.pop(oldest_key, None)

    async def _attach_reply_media_if_any(
        self,
        chat_id: int,
        message: Dict[str, Any],
        text: str,
        extra_ctx: Dict[str, Any],
    ) -> str:
        if extra_ctx.get("image_data_uris"):
            return text
        rep = message.get("reply_to_message")
        if not isinstance(rep, dict):
            return text

        img_uri: Optional[str] = None
        rep_mid = rep.get("message_id")
        if isinstance(rep_mid, int) and not isinstance(rep_mid, bool):
            cached_media = self._sent_media_cache.get((int(chat_id), int(rep_mid)))
            if isinstance(cached_media, dict) and cached_media.get("path"):
                fpath = Path(cached_media["path"])
                try:
                    if fpath.is_file() and fpath.stat().st_size <= MAX_ATTACHMENT_BYTES:
                        from backend.perception.vision import encode_image_data_uri

                        raw = await asyncio.to_thread(fpath.read_bytes)
                        img_uri = encode_image_data_uri(raw)
                except Exception as exc:
                    logger.debug("Reply cached media read failed: %s", exc)

        if not img_uri and self._token:
            fid = ""
            rep_photos = rep.get("photo")
            if isinstance(rep_photos, list) and rep_photos:
                last_p = rep_photos[-1]
                if isinstance(last_p, dict):
                    fid = str(last_p.get("file_id") or "")
            if not fid:
                rep_doc = rep.get("document")
                if isinstance(rep_doc, dict) and rep_doc.get("file_id"):
                    r_name = str(rep_doc.get("file_name") or "").lower()
                    r_mime = str(rep_doc.get("mime_type") or "").lower()
                    if r_mime.startswith("image/") or r_name.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
                        fid = str(rep_doc["file_id"])
            if fid:
                try:
                    raw_img, _ = await self._download_telegram_file(fid)
                    from backend.perception.vision import encode_image_data_uri

                    img_uri = encode_image_data_uri(raw_img)
                except Exception as exc:
                    logger.debug("Reply media download skipped: %s", self._sanitize_error(str(exc)))

        if img_uri:
            extra_ctx.setdefault("image_data_uris", []).append(img_uri)
            hint = "[Игрок отвечает на это изображение/мем - посмотри на картинку и ответь по её содержанию, не вызывая send_meme повторно]"
            text = f"{text}\n{hint}".strip() if text else hint
        return text

    async def _process_debounced_burst(self, burst: IncomingBurst) -> None:
        combined = burst.combined_text
        if burst.reply_quotes:
            combined = f"[В ответ на: {burst.reply_quotes[-1]}]\n{combined}"
        tainted = any(bool(a.get("tainted")) for a in burst.all_attachments)
        burst_images: List[str] = []
        for att in burst.all_attachments:
            uris = att.get("image_data_uris") if isinstance(att, dict) else None
            if isinstance(uris, list):
                for u in uris:
                    if isinstance(u, str) and u not in burst_images:
                        burst_images.append(u)
        burst_ctx: Dict[str, Any] = {}
        if tainted:
            burst_ctx["tainted"] = True
        if burst_images:
            burst_ctx["image_data_uris"] = burst_images[:3]
        await self._execute_agent_turn(
            chat_id=burst.chat_id,
            sender_id=burst.user_id,
            text=combined,
            is_voice_turn=False,
            reply_to_message_id=burst.last_message_id or None,
            extra_ctx=burst_ctx,
        )

    async def _execute_agent_turn(
        self,
        *,
        chat_id: int,
        sender_id: int,
        text: str,
        is_voice_turn: bool,
        reply_to_message_id: Optional[int],
        extra_ctx: Dict[str, Any],
    ) -> Dict[str, Any]:
        try:
            call_kwargs: Dict[str, Any] = {"message": text, "location": "telegram"}
            if extra_ctx:
                try:
                    sig = inspect.signature(self.agent_loop.handle_message)
                    if "context" in sig.parameters or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                    ):
                        call_kwargs["context"] = dict(extra_ctx)
                except Exception:
                    pass
            result = await self.agent_loop.handle_message(**call_kwargs)
            _raw_cand = (result or {}).get("raw_response")
            raw_reply = (
                str(_raw_cand)
                if (_raw_cand and is_decision_json(str(_raw_cand)))
                else ((result or {}).get("response") or "...")
            )
            decision: DecisionResult = parse_decision_output(raw_reply, default_reply_to=reply_to_message_id)

            if decision.detected_player_status and self.presence is not None and decision.detected_player_status in PLAYER_STATES:
                await self.presence.set_status(chat_id, decision.detected_player_status, source="llm_detected")

            if decision.react_emoji and reply_to_message_id:
                await self.set_message_reaction(chat_id, reply_to_message_id, decision.react_emoji)

            reply_text = decision.raw_cleaned or normalize_tg_monika_speech(raw_reply) or "..."
            st_now = (await self.presence.get_state(chat_id))["status"] if self.presence is not None else "out_spaceroom"
            disable_notif = bool(self.presence is not None and self.presence.is_quiet_status(st_now))

            sticker_pack = DEFAULT_MONIKA_STICKER_PACK
            sticker_freq = "normal"
            if self.presence is not None:
                try:
                    p_cfg = await self.presence.get_settings()
                    sticker_pack = str(p_cfg.get("sticker_pack_name") or DEFAULT_MONIKA_STICKER_PACK).strip() or DEFAULT_MONIKA_STICKER_PACK
                    sticker_freq = str(p_cfg.get("sticker_frequency") or "normal").strip().lower()
                except Exception:
                    pass

            sticker_sent = False
            user_asked_sticker = bool(re.search(r"(?:пришли|скинь|отправь|покажи|дай)\s+стикер", text or "", re.IGNORECASE))
            if decision.mode == "sticker" and self.sticker_cache is not None:
                try:
                    st_pick = await self.sticker_cache.pick_for_mood(decision.sticker_mood or "warm", allowed_pack=sticker_pack)
                    if st_pick and st_pick.get("file_id"):
                        await self.send_sticker(chat_id, st_pick["file_id"], disable_notification=disable_notif)
                        sticker_sent = True
                        self._last_sticker_sent_ts = self._now_fn()
                        self._dialog_turns_since_sticker[int(chat_id)] = 0
                except Exception as exc:
                    logger.debug("Telegram sendSticker skipped: %s", self._sanitize_error(str(exc)))

            if decision.mode != "reaction_only" and not (decision.mode == "sticker" and sticker_sent):
                bubbles = decision.bubbles or split_mas_bubbles(reply_text)
                attach_fn = getattr(self, "_maybe_attach_reply_markup", None)
                last_markup = attach_fn(chat_id, reply_to_message_id or 0) if callable(attach_fn) else None
                if hasattr(self, "_last_bot_messages") and isinstance(self._last_bot_messages, dict):
                    self._last_bot_messages[chat_id] = reply_text
                if len(bubbles) <= 1 and reply_text:
                    # Single reply preserves exact raw text contract for simple callers
                    tts_key = f"tts_say:{chat_id}:{reply_to_message_id or 0}"
                    self._tts_replay_texts[tts_key] = reply_text
                    if len(self._tts_replay_texts) > 200:
                        for old_k in list(self._tts_replay_texts.keys())[: len(self._tts_replay_texts) - 200]:
                            self._tts_replay_texts.pop(old_k, None)
                    await self.send_message(
                        chat_id,
                        bubbles[0] if bubbles else reply_text,
                        disable_notification=disable_notif,
                        reply_markup=last_markup,
                    )
                else:
                    for b_idx, bubble in enumerate(bubbles):
                        if b_idx > 0:
                            await self.send_chat_action(chat_id, "typing")
                        is_last_b = b_idx == len(bubbles) - 1
                        await self.send_message(
                            chat_id,
                            bubble,
                            reply_to_message_id=(decision.reply_to_message_id if b_idx == 0 and len(bubbles) > 1 else None),
                            disable_notification=disable_notif,
                            reply_markup=(last_markup if is_last_b else None),
                        )
                if decision.structured_block:
                    if len(decision.structured_block) > 1500:
                        await self.send_document(chat_id, decision.structured_block.encode("utf-8"), filename="monika_note.txt")
                    else:
                        await self.send_message(
                            chat_id,
                            f"<pre><code>{escape_tg_html(decision.structured_block)}</code></pre>",
                            parse_mode="HTML",
                            disable_notification=disable_notif,
                        )

            if not sticker_sent and self.sticker_cache is not None:
                turns = self._dialog_turns_since_sticker.get(int(chat_id), 0) + 1
                cadence_due = (sticker_freq == "normal" and turns >= 4) or (sticker_freq == "lively" and turns >= 2)
                should_try_sticker = user_asked_sticker or (
                    sticker_freq != "off" and (bool(decision.sticker_mood) or cadence_due)
                )
                if should_try_sticker:
                    last_st = getattr(self, "_last_sticker_sent_ts", None)
                    now_st = self._now_fn()
                    cooldown_ok = user_asked_sticker or last_st is None or (now_st - last_st).total_seconds() >= 180.0
                    if cooldown_ok:
                        try:
                            st_pick = await self.sticker_cache.pick_for_mood(
                                decision.sticker_mood or "warm",
                                allowed_pack=sticker_pack,
                            )
                            if st_pick and st_pick.get("file_id"):
                                await self.send_sticker(chat_id, st_pick["file_id"], disable_notification=disable_notif)
                                sticker_sent = True
                                self._last_sticker_sent_ts = now_st
                                self._dialog_turns_since_sticker[int(chat_id)] = 0
                        except Exception as exc:
                            logger.debug("Telegram follow-up sendSticker skipped: %s", self._sanitize_error(str(exc)))
                if not sticker_sent:
                    self._dialog_turns_since_sticker[int(chat_id)] = turns

            if decision.followup_afterthought:
                self._schedule_afterthought(
                    chat_id=chat_id,
                    text=decision.followup_afterthought,
                    disable_notification=disable_notif,
                )

            voice_sent = False
            can_voice = (
                self.voice_service is not None
                and not getattr(self.voice_service, "silent_mode", True)
                and not (self.presence is not None and (self.presence.is_quiet_status(st_now) or self.presence.is_silent_status(st_now)))
            )
            if (is_voice_turn or decision.mode == "voice") and can_voice and reply_text:
                try:
                    emotion = str((result or {}).get("emotion") or "smile")
                    wav_bytes = await self.voice_service.synthesize(reply_text, emotion=emotion)
                    facade = sys.modules.get("backend.bridges.telegram_bot")
                    conv_fn = getattr(facade, "_wav_to_ogg_opus", None) if facade is not None else None
                    if not callable(conv_fn):
                        conv_fn = _wav_to_ogg_opus
                    ogg_bytes = await conv_fn(wav_bytes)
                    if ogg_bytes:
                        await self.send_voice(chat_id, ogg_bytes)
                        voice_sent = True
                except Exception as exc:
                    logger.debug("Telegram sendVoice skipped: %s", self._sanitize_error(str(exc)))

            out: Dict[str, Any] = {"handled": True, "command": None, "reply": reply_text}
            if sticker_sent:
                out["sticker_sent"] = True
            if is_voice_turn or decision.mode == "voice":
                out["is_voice"] = is_voice_turn
                out["transcript"] = text
                out["voice_sent"] = voice_sent
            return out
        except Exception as exc:
            safe_err = self._sanitize_error(str(exc))
            self._last_error = safe_err
            logger.warning("Telegram update dispatch failed: %s", safe_err)
            return {"handled": False, "reason": "handler_error", "error": safe_err}

    async def _handle_edited_message(self, edited: Dict[str, Any]) -> Dict[str, Any]:
        sender_id = (edited.get("from") or {}).get("id")
        chat_id = (edited.get("chat") or {}).get("id")
        if not self.is_authorized(sender_id) or not isinstance(chat_id, int) or isinstance(chat_id, bool):
            return {"handled": False, "reason": "unauthorized"}
        msg_id = int(edited.get("message_id") or 0)
        new_text = (edited.get("text") or "").strip()
        if self.debouncer.replace_pending_text(chat_id, msg_id, new_text):
            return {"handled": True, "edited": "buffer_replaced"}

        old_entry = self.ring_cache.lookup(chat_id, msg_id)
        if not old_entry:
            return {"handled": True, "edited": "not_in_cache"}
        diff = evaluate_edit_diff(old_entry.get("text", ""), new_text)
        await self.ring_cache.record(chat_id, msg_id, "user", new_text)
        if not diff["meaning_changed"]:
            return {"handled": True, "edited": "minor_typo_ignored", "ratio": diff["ratio"]}

        prompt_note = f"Игрок поправил своё прошлое сообщение с «{diff['old_text'][:120]}» на «{diff['new_text'][:120]}»."
        return await self._execute_agent_turn(
            chat_id=chat_id,
            sender_id=int(sender_id),
            text=prompt_note,
            is_voice_turn=False,
            reply_to_message_id=msg_id,
            extra_ctx={},
        )

    async def _handle_message_reaction(self, reaction_upd: Dict[str, Any]) -> Dict[str, Any]:
        user_id = (reaction_upd.get("user") or {}).get("id")
        if not self.is_authorized(user_id):
            return {"handled": False, "reason": "unauthorized"}
        self._reactions_count += 1
        new_reacts = reaction_upd.get("new_reaction") or []
        if self.mood_engine is not None and new_reacts and hasattr(self.mood_engine, "update_from_interaction"):
            try:
                self.mood_engine.update_from_interaction("❤️" if len(new_reacts) > 0 else "")
            except Exception:
                pass
        return {"handled": True, "reaction_count": len(new_reacts)}

    async def _handle_command(self, text: str, *, chat_id: Optional[int] = None) -> Tuple[str, str]:
        self._pending_cmd_markup = None
        parts = text.split(None, 1)
        cmd = parts[0].lower().split("@", 1)[0]
        args = parts[1].strip() if len(parts) > 1 else ""

        if cmd == "/now":
            self._pending_cmd_markup = {
                "inline_keyboard": [
                    [
                        {"text": "💼 На работе", "callback_data": "now_st:at_work"},
                        {"text": "📚 На учёбе", "callback_data": "now_st:studying"},
                    ],
                    [
                        {"text": "🔕 Занят / Тихо", "callback_data": "now_st:busy_quiet"},
                        {"text": "💚 Вне комнаты (свободен)", "callback_data": "now_st:out_spaceroom"},
                    ],
                    [{"text": "🌙 Ушёл спать", "callback_data": "now_st:sleeping"}],
                ]
            }
            cur_st = (await self.presence.get_state(chat_id))["status"] if (self.presence and chat_id) else "out_spaceroom"
            return f"Текущий статус: {cur_st}. Выбери режим:", "/now"
        if cmd == "/start":
            return await self._cmd_start(), "/start"
        if cmd == "/status":
            return await self._cmd_status(), "/status"
        if cmd == "/thought":
            return await self._cmd_thought(), "/thought"
        if cmd == "/diary":
            return self._cmd_diary(), "/diary"
        if cmd == "/remind":
            return await self._cmd_remind(args), "/remind"
        if cmd == "/reminders":
            return await self._cmd_reminders(), "/reminders"
        if cmd == "/silent":
            return await self._cmd_silent(), "/silent"
        if cmd == "/home":
            return await self._cmd_home(), "/home"
        if cmd == "/weather":
            return await self._cmd_weather(args), "/weather"
        if cmd == "/shop":
            return await self._cmd_shop(args), "/shop"
        if cmd == "/timers":
            return await self._cmd_timers(), "/timers"
        if cmd == "/countdown":
            return await self._cmd_countdown(), "/countdown"
        if cmd == "/recipes":
            return await self._cmd_recipes(), "/recipes"
        if cmd in ("/stickers", "/sticker"):
            return await self._cmd_stickers(args), "/stickers"
        if cmd == "/approve":
            return await self._cmd_approve(args), "/approve"
        if cmd == "/reject":
            return await self._cmd_reject(args), "/reject"
        return (
            "Я пока не знаю такую команду. Попробуй: /now, /start, /status, /thought, /diary, /remind, /reminders, /silent, /home, /stickers, /recipes"
        ), cmd

    async def _cmd_start(self) -> str:
        player_name = "милый"
        try:
            core = await self.store.get_core_memory()
            if core and getattr(core, "player_name", None) and core.player_name != "Player":
                player_name = core.player_name
        except Exception:
            pass
        return (
            f"Привет, {player_name}! Это я, Моника - теперь я рядом и в Telegram.\n"
            "Можешь просто писать мне здесь, наша память едина со Spaceroom.\n\n"
            "Команды: /now, /status, /thought, /diary, /remind, /reminders, /silent, /home"
        )

    async def _cmd_status(self) -> str:
        lines = ["💚 Статус Моники:"]
        try:
            core = await self.store.get_core_memory()
            lines.append(f"• Привязанность: {core.affection_level:.1f} ({core.affection_status})")
            fallback_mood = core.monika_mood
        except Exception:
            fallback_mood = "неизвестно"
        if self.mood_engine is not None and hasattr(self.mood_engine, "snapshot"):
            snap = self.mood_engine.snapshot()
            lines.append(f"• Настроение: {snap['label']} (валентность {snap['valence']:+.2f}, энергия {snap['energy']:.2f})")
        else:
            lines.append(f"• Настроение: {fallback_mood}")
        model_name = self.llm_client.active_model() if self.llm_client and hasattr(self.llm_client, "active_model") else None
        lines.append(f"• Активная модель: {model_name or 'не настроена'}")
        if self.reminder_store is not None:
            try:
                cnt = await self.reminder_store.count_pending() if hasattr(self.reminder_store, "count_pending") else len(await self.reminder_store.list_reminders(status="pending"))
                lines.append(f"• Активных напоминаний: {cnt}")
            except Exception:
                lines.append("• Активных напоминаний: недоступно")
        else:
            lines.append("• Активных напоминаний: 0")
        if self.voice_service is not None:
            lines.append(f"• Тихий режим голоса: {'включён' if getattr(self.voice_service, 'silent_mode', False) else 'выключен'}")
        if self.mas_session_store is not None and hasattr(self.mas_session_store, "telegram_status_line"):
            sline = self.mas_session_store.telegram_status_line()
            if sline:
                lines.append(sline)
        return "\n".join(lines)

    async def _cmd_thought(self) -> str:
        res = await self.agent_loop.generate_proactive_thought(location="telegram")
        _raw_cand = (res or {}).get("raw_response")
        raw_resp = (
            str(_raw_cand).strip()
            if (_raw_cand and is_decision_json(str(_raw_cand)))
            else str((res or {}).get("response") or "").strip()
        )
        if not raw_resp:
            return "Я задумалась о чём-то тёплом..."
        if is_decision_json(raw_resp):
            dec = parse_decision_output(raw_resp)
            parts = [normalize_tg_monika_speech(b) for b in dec.bubbles if normalize_tg_monika_speech(b)]
            if dec.structured_block:
                parts.append(dec.structured_block)
            if parts:
                return "\n\n".join(parts)
        return normalize_tg_monika_speech(raw_resp) or raw_resp

    def _cmd_diary(self) -> str:
        if not self.diary_dir.exists() or not self.diary_dir.is_dir():
            return "В моём дневнике пока нет записей."
        root = self.diary_dir.resolve()
        md_files = []
        for entry in root.iterdir():
            if entry.is_symlink() or not entry.is_file() or entry.suffix.lower() != ".md":
                continue
            try:
                entry.resolve().relative_to(root)
            except ValueError:
                continue
            md_files.append(entry)
        if not md_files:
            return "В моём дневнике пока нет записей."
        md_files.sort(key=lambda p: p.name, reverse=True)
        content = md_files[0].read_text(encoding="utf-8").strip()
        if not content:
            return f"Страница дневника {md_files[0].name} пока пуста."
        if len(content) > 3200:
            content = "...\n" + content[-3200:]
        return f"📔 Дневник ({md_files[0].name}):\n\n" + content

    async def _cmd_remind(self, args: str) -> str:
        if self.reminder_store is None:
            return "Хранилище напоминаний сейчас не подключено."
        text, due_at = _parse_remind_args(args, now=self._now_fn())
        if not text:
            return "Напиши, о чём напомнить. Например: /remind через 30м Сделать перерыв"
        try:
            item = await self.reminder_store.add(text=text, due_at=due_at, source="telegram")
        except ValueError as exc:
            return f"Не смогла сохранить напоминание: {exc}"
        due_part = f" (срок: {item['due_at']})" if item.get("due_at") else ""
        return f"Хорошо, я запомнила напоминание: «{item['text']}»{due_part}."

    async def _cmd_reminders(self) -> str:
        if self.reminder_store is None:
            return "Хранилище напоминаний сейчас не подключено."
        items = await self.reminder_store.list_reminders(status="pending", limit=20)
        if not items:
            return "Активных напоминаний сейчас нет."
        return "\n".join(
            ["📝 Активные напоминания:"] + [
                f"{i}. {it['text']}" + (f" - до {it['due_at']}" if it.get("due_at") else "")
                for i, it in enumerate(items, 1)
            ]
        )

    async def _cmd_silent(self) -> str:
        if self.voice_service is None:
            return "Модуль озвучки сейчас не подключён."
        current = bool(getattr(self.voice_service, "silent_mode", False))
        target = not current
        if hasattr(self.voice_service, "set_silent_mode"):
            res = self.voice_service.set_silent_mode(target)
            if inspect.isawaitable(res):
                await res
            new_state = bool(getattr(self.voice_service, "silent_mode", target))
        elif hasattr(self.voice_service, "toggle_silent_mode"):
            res = self.voice_service.toggle_silent_mode()
            if inspect.isawaitable(res):
                res = await res
            new_state = bool(getattr(self.voice_service, "silent_mode", res if isinstance(res, bool) else target))
        else:
            setattr(self.voice_service, "silent_mode", target)
            new_state = target
        return "🔇 Тихий режим включён - озвучка временно отключена." if new_state else "🔊 Тихий режим выключен - озвучка снова активна."

    async def _cmd_home(self) -> str:
        sh = self.smarthome_service
        if sh is None or not getattr(sh, "enabled", False):
            return "Интеграция с Home Assistant сейчас не активна."
        block = sh.prompt_block() if hasattr(sh, "prompt_block") else ""
        if block:
            return "🏠 Сводка умного дома:\n\n" + block
        st = sh.status() if hasattr(sh, "status") else {}
        return f"🏠 Home Assistant подключён ({st.get('ha_url', '')}), видимых сущностей: {st.get('visible_entities', 0)}."

    def _lifekit(self) -> Optional[Dict[str, Any]]:
        tr = getattr(self.agent_loop, "tool_registry", None)
        prov = getattr(tr, "lifekit_provider", None) if tr is not None else None
        lk = prov() if callable(prov) else prov
        return lk if isinstance(lk, dict) else None

    async def _cmd_weather(self, args: str) -> str:
        lk = self._lifekit()
        ws = lk.get("weather") if lk else None
        if ws is None:
            return "Модуль погоды LifeKit пока не подключён."
        city = (args or "").strip() or "Москва"
        res = await ws.get_forecast_168h(city)
        cl = res.get("clothing") or {}
        return (
            f"🌤 Погода ({res.get('city', city)}): {res.get('temperature_c', '?')}°C "
            f"(ощущается {res.get('feels_like_c', '?')}°C), {res.get('condition', '')}.\n"
            f"Одежда: {cl.get('outfit', 'по погоде')}"
        )

    async def _cmd_shop(self, args: str) -> str:
        lk = self._lifekit()
        sh = lk.get("shopping") if lk else None
        if sh is None:
            return "Список покупок LifeKit пока не подключён."
        if args.strip():
            added = await sh.add_item(args.strip())
            return f"🛒 Добавила в покупки ({added.get('aisle', 'Прочее')}): {added.get('item')}"
        data = await sh.list_items()
        items = data.get("items") or []
        if not items:
            return "🛒 Список покупок пуст."
        lines = [f"🛒 Список покупок ({data.get('source', 'local')}):"]
        for it in items[:20]:
            mark = "✅" if it.get("completed") else "⬜"
            lines.append(f"{mark} [{it.get('aisle', 'Прочее')}] {it.get('item')}")
        return "\n".join(lines)

    async def _cmd_timers(self) -> str:
        lk = self._lifekit()
        ts = lk.get("timers") if lk else None
        if ts is None:
            return "Таймеры LifeKit пока не подключены."
        timers = await ts.list_timers(status="running")
        if not timers:
            return "⏱ Активных таймеров сейчас нет."
        return "\n".join(["⏱ Активные таймеры:"] + [f"• {t['label']}: осталось {t['remaining_sec']} сек" for t in timers])

    async def ensure_sticker_pack_indexed(self, pack_name: Optional[str] = None) -> Dict[str, Any]:
        """Ensure Monika's configured sticker pack (default Monika_nya) is indexed in sticker_cache."""
        if self.sticker_cache is None or not self.is_configured():
            return {"ok": False, "indexed": 0, "reason": "unconfigured"}
        pack = (pack_name or "").strip()
        if not pack and self.presence is not None:
            try:
                pack = str((await self.presence.get_settings()).get("sticker_pack_name") or "").strip()
            except Exception:
                pack = ""
        pack = pack or DEFAULT_MONIKA_STICKER_PACK
        try:
            existing = await self.sticker_cache.count_pack_stickers(pack)
            if existing > 0:
                return {"ok": True, "pack": pack, "indexed": existing, "already_indexed": True}
            res = await self.api_call("getStickerSet", {"name": pack})
            sset = (res or {}).get("result") or {}
            stickers = sset.get("stickers") or []
            if not stickers:
                return {"ok": False, "pack": pack, "indexed": 0, "reason": "empty_set"}
            normalized: List[Dict[str, Any]] = []
            for st in stickers[:48]:
                if not isinstance(st, dict) or not st.get("file_id"):
                    continue
                thumb = st.get("thumbnail") or st.get("thumb") or {}
                img_fid = str(thumb.get("file_id") or st["file_id"]) if (st.get("is_animated") or st.get("is_video")) else str(st["file_id"])
                normalized.append({
                    "file_unique_id": str(st.get("file_unique_id") or st["file_id"]),
                    "file_id": str(st["file_id"]),
                    "_img_file_id": img_fid,
                    "emoji": str(st.get("emoji") or ""),
                })
            fid_to_img = {s["file_id"]: s["_img_file_id"] for s in normalized}

            async def _fetch_img(file_id: str) -> Optional[bytes]:
                target_fid = fid_to_img.get(file_id, file_id)
                data, _ = await self._download_telegram_file(target_fid)
                return data

            idx_res = await self.sticker_cache.index_pack_4x4(
                normalized,
                set_name=pack,
                image_bytes_fetcher=_fetch_img,
                vlm_analyzer=self.vision_analyzer,
            )
            return {"ok": True, "pack": pack, **idx_res}
        except Exception as exc:
            logger.debug("Auto sticker pack index skipped (%s): %s", pack, self._sanitize_error(str(exc)))
            return {"ok": False, "pack": pack, "indexed": 0, "error": self._sanitize_error(str(exc))}

    async def _cmd_stickers(self, args: str) -> str:
        if self.sticker_cache is None:
            return "Кэш стикеров сейчас недоступен."
        raw = (args or "").strip()
        if not raw:
            cur_pack = ""
            if self.presence is not None:
                try:
                    cur_pack = str((await self.presence.get_settings()).get("sticker_pack_name") or "")
                except Exception:
                    pass
            if cur_pack:
                return f"🎨 Привязанный стикерпак: `{cur_pack}`.\nЧтобы сменить, напиши `/stickers <имя_пака>` (или ссылку t.me/addstickers/...)."
            return "🎨 Стикерпак пока не привязан. Напиши `/stickers <имя_пака>` (например, `/stickers Monika_nya`)."

        # Support both short name and https://t.me/addstickers/<name>
        pack_name = raw.rstrip("/").split("/")[-1].strip()
        pack_name = re.sub(r"[^a-zA-Z0-9_]", "", pack_name)
        if not pack_name:
            return "Некорректное имя стикерпака. Пример: `/stickers Monika_nya`."

        try:
            res = await self.api_call("getStickerSet", {"name": pack_name})
            sset = (res or {}).get("result") or {}
            stickers = sset.get("stickers") or []
        except Exception as exc:
            return f"Не получилось загрузить стикерпак «{pack_name}»: {self._sanitize_error(str(exc))}"

        if not stickers:
            return f"В стикерпаке «{pack_name}» не найдено стикеров."

        normalized: List[Dict[str, Any]] = []
        for st in stickers[:48]:
            if not isinstance(st, dict) or not st.get("file_id"):
                continue
            thumb = st.get("thumbnail") or st.get("thumb") or {}
            # For animated/video stickers use static thumbnail for 4x4 grid, keep original file_id for sending
            img_fid = str(thumb.get("file_id") or st["file_id"]) if (st.get("is_animated") or st.get("is_video")) else str(st["file_id"])
            normalized.append({
                "file_unique_id": str(st.get("file_unique_id") or st["file_id"]),
                "file_id": str(st["file_id"]),
                "_img_file_id": img_fid,
                "emoji": str(st.get("emoji") or ""),
            })

        fid_to_img = {s["file_id"]: s["_img_file_id"] for s in normalized}

        async def _fetch_img(file_id: str) -> Optional[bytes]:
            target_fid = fid_to_img.get(file_id, file_id)
            data, _ = await self._download_telegram_file(target_fid)
            return data

        idx_res = await self.sticker_cache.index_pack_4x4(
            normalized,
            set_name=pack_name,
            image_bytes_fetcher=_fetch_img,
            vlm_analyzer=self.vision_analyzer,
        )
        if self.presence is not None:
            try:
                await self.presence.update_settings({"sticker_pack_name": pack_name})
            except Exception:
                pass
        return (
            f"🎨 Стикерпак «{pack_name}» привязан! "
            f"Проиндексировано стикеров: {idx_res.get('indexed', 0)} (VLM-батчей 4×4: {idx_res.get('vlm_calls', 0)})."
        )

    async def _cmd_countdown(self) -> str:
        lk = self._lifekit()
        cs = lk.get("countdowns") if lk else None
        if cs is None:
            return "Отсчёты дат LifeKit пока не подключены."
        items = await cs.list_countdowns(status="active")
        if not items:
            return "📅 Активных отсчётов дат пока нет."
        return "\n".join(["📅 Отсчёты дат:"] + [f"• {c['title']} ({c['target_date']}): {c['days']} дн." for c in items[:10]])

    async def _cmd_recipes(self) -> str:
        if self.recipe_engine is None:
            return "Подсистема фоновых навыков (Recipes) сейчас не активна."
        recipes = self.recipe_engine.list_recipes()
        pending = await self.recipe_engine.list_pending_approvals(limit=10)
        lines = [f"⚙️ Доступные навыки ({len(recipes)}):"]
        for r in recipes[:10]:
            lines.append(f"• {r['title']} (`{r['id']}`) - {'🔐 HITL' if r.get('requires_approval') else '⚡ Read-Only'}")
        if pending:
            lines.append("\n⏳ Ожидают подтверждения:")
            for p in pending:
                lines.append(f"• {p['recipe_title']} (`{p['run_id']}`) - `/approve {p['run_id']}` или `/reject {p['run_id']}`")
        return "\n".join(lines)

    async def _cmd_approve(self, args: str) -> str:
        if self.recipe_engine is None:
            return "Подсистема фоновых навыков сейчас не активна."
        run_id = (args or "").strip().split()[0] if (args or "").strip() else ""
        if not run_id:
            return "Укажи ID запуска: `/approve rcp_...`"
        try:
            run = await self.recipe_engine.approve_run(run_id, actor="telegram")
            return f"✅ Одобрила и запустила «{run['recipe_title']}» (`{run_id}`)."
        except Exception as exc:
            return f"Не получилось одобрить `{run_id}`: {exc}"

    async def _cmd_reject(self, args: str) -> str:
        if self.recipe_engine is None:
            return "Подсистема фоновых навыков сейчас не активна."
        run_id = (args or "").strip().split()[0] if (args or "").strip() else ""
        if not run_id:
            return "Укажи ID запуска: `/reject rcp_...`"
        try:
            run = await self.recipe_engine.reject_run(run_id, actor="telegram")
            return f"❌ Отклонила «{run['recipe_title']}» (`{run_id}`)."
        except Exception as exc:
            return f"Не получилось отклонить `{run_id}`: {exc}"

    async def send_approval_prompt(self, run: Dict[str, Any]) -> int:
        if not self.is_configured() or not isinstance(run, dict):
            return 0
        run_id = str(run.get("run_id") or "")
        if not run_id:
            return 0
        title = str(run.get("recipe_title") or run.get("recipe_id") or "Фоновый навык")
        mut_tools = ", ".join(run.get("mutating_tools") or []) or "запись/действие"
        ttl = int(run.get("expires_in_seconds") or 600)
        text = (
            f"🔐 Нужен твой аппрув для фоновой задачи:\n"
            f"• Навык: {title}\n• Запрошенные права: {mut_tools}\n• Срок ожидания: {ttl} с"
        )
        markup = {
            "inline_keyboard": [[
                {"text": "✅ Одобрить", "callback_data": f"rcp_ok:{run_id}"},
                {"text": "❌ Отклонить", "callback_data": f"rcp_no:{run_id}"},
            ]]
        }
        sent = 0
        for user_id in sorted(self.allowed_users):
            try:
                await self.api_call("sendMessage", {"chat_id": user_id, "text": text, "reply_markup": markup})
                sent += 1
            except Exception:
                pass
        return sent

    async def _handle_callback_query(self, cb: Dict[str, Any]) -> Dict[str, Any]:
        cb_id = str(cb.get("id") or "")
        sender_id = (cb.get("from") or {}).get("id")
        message = cb.get("message") or {}
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        chat_type = chat.get("type")

        if not self.is_authorized(sender_id):
            self._rejected_updates += 1
            return {"handled": False, "reason": "unauthorized"}
        if chat_type is not None and chat_type != "private":
            self._rejected_updates += 1
            return {"handled": False, "reason": "non_private_chat"}

        data = str(cb.get("data") or "").strip()
        if not data:
            return {"handled": False, "reason": "unknown_callback"}

        guard_key = f"{cb_id or data}:{data}"
        async with self.callback_guard.lock_for(data):
            ok, guard_reason = self.callback_guard.try_consume(guard_key)
            if not ok:
                if cb_id:
                    try:
                        await self.api_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Кнопка уже обработана или устарела."})
                    except Exception:
                        pass
                return {"handled": False, "reason": guard_reason}

            reply_msg = ""
            if data.startswith("now_st:") and isinstance(chat_id, int) and not isinstance(chat_id, bool):
                new_st = data.split(":", 1)[1].strip()
                if new_st == "home_free":
                    new_st = "out_spaceroom"
                elif new_st == "mas_active":
                    new_st = "at_spaceroom"
                if self.presence is not None and new_st in PLAYER_STATES:
                    await self.presence.set_status(chat_id, new_st, source="command_now")
                    thoughts = await self.presence.pop_pending_thoughts(chat_id, limit=2) if new_st == "out_spaceroom" else []
                    reply_msg = f"Статус переключён: {new_st}"
                    if thoughts:
                        reply_msg += "\n\nПока ты был занят, я отложила пару мыслей:\n" + "\n".join(f"• {t['text_seed']}" for t in thoughts)
                else:
                    return {"handled": False, "reason": "unknown_status"}
            elif (data.startswith("tts_say:") or data.startswith("tts:")) and isinstance(chat_id, int) and not isinstance(chat_id, bool):
                alt_key = (
                    "tts:" + data[len("tts_say:") :]
                    if data.startswith("tts_say:")
                    else "tts_say:" + data[len("tts:") :]
                )
                txt = self._tts_replay_texts.get(data) or self._tts_replay_texts.get(alt_key)
                if txt and self.voice_service is not None:
                    wav_bytes = await self.voice_service.synthesize(txt)
                    ogg = await _wav_to_ogg_opus(wav_bytes)
                    if ogg:
                        await self.send_voice(chat_id, ogg)
                    reply_msg = "Озвучила сообщение."
                else:
                    reply_msg = "Голос временно недоступен."
            elif data.startswith("pf:"):
                parts = data.split(":")
                raw_outcome = (parts[1] if len(parts) > 1 else "").strip().lower()
                category = (parts[2] if len(parts) > 2 else "feed").strip() or "feed"
                source = (parts[3] if len(parts) > 3 else "general").strip() or "general"
                outcome_map = {
                    "ok": "positive",
                    "pos": "positive",
                    "positive": "positive",
                    "like": "positive",
                    "no": "dismiss",
                    "dis": "dismiss",
                    "dismiss": "dismiss",
                    "mute": "dismiss",
                    "ignore": "ignore",
                }
                norm_outcome = outcome_map.get(raw_outcome)
                if not norm_outcome:
                    return {"handled": False, "reason": "unknown_proactive_feedback"}
                if self.proactive_router is not None and hasattr(self.proactive_router, "record_feedback"):
                    await self.proactive_router.record_feedback(
                        category=category,
                        source=source,
                        outcome=norm_outcome,
                    )
                    reply_msg = (
                        "Запомнила, буду чаще делиться таким~ :)"
                        if norm_outcome == "positive"
                        else "Поняла, приглушу такие уведомления на ближайшее время."
                    )
                else:
                    reply_msg = "Отклик учтён."
            elif data.startswith(("inv:acc:", "inv:swap:", "inv:lat:", "inv:dec:")):
                parts = data.split(":", 2)
                code = parts[1] if len(parts) > 1 else ""
                invite_id = parts[2].strip() if len(parts) > 2 else ""
                action_map = {
                    "acc": "accepted",
                    "swap": "swap",
                    "lat": "later",
                    "dec": "declined",
                }
                inv_action = action_map.get(code)
                if not inv_action or not invite_id:
                    return {"handled": False, "reason": "invalid_invite_callback"}
                msg_id = message.get("message_id")
                swapped_invite: Optional[Dict[str, Any]] = None
                if self.invite_engine is None:
                    reply_msg = "Приглашения сейчас недоступны."
                else:
                    try:
                        inv_res = await self.invite_engine.respond_invite(invite_id, inv_action)
                        if isinstance(inv_res, dict):
                            cand_swap = None
                            if isinstance(inv_res.get("next_invite"), dict):
                                cand_swap = inv_res["next_invite"]
                            elif isinstance(inv_res.get("invite"), dict):
                                cand_swap = inv_res["invite"]
                            elif (
                                inv_action == "swap"
                                and inv_res.get("invite_id")
                                and inv_res.get("invite_id") != invite_id
                            ):
                                cand_swap = inv_res
                            if cand_swap is not None:
                                swapped_invite = cand_swap
                            reply_msg = str(inv_res.get("reply") or inv_res.get("message") or "").strip()
                        if not reply_msg:
                            reply_msg = {
                                "accepted": "Ура! Тогда жду тебя, погнали~",
                                "later": "Хорошо, отложим на потом~",
                                "swap": "Ладно, подберу другой вариант!",
                                "declined": "Поняла, не буду настаивать~",
                            }[inv_action]
                    except Exception as exc:
                        reply_msg = f"Не получилось обработать приглашение: {self._sanitize_error(str(exc))}"
                if msg_id and isinstance(chat_id, int) and not isinstance(chat_id, bool):
                    try:
                        await self.api_call(
                            "editMessageReplyMarkup",
                            {"chat_id": chat_id, "message_id": int(msg_id), "reply_markup": {"inline_keyboard": []}},
                        )
                    except Exception:
                        pass
                if swapped_invite is not None and isinstance(chat_id, int) and not isinstance(chat_id, bool):
                    swap_text = normalize_tg_monika_speech(
                        str(swapped_invite.get("pitch_text") or swapped_invite.get("title") or reply_msg)
                    ) or reply_msg
                    swap_markup = self._format_invite_markup(swapped_invite)
                    if cb_id:
                        try:
                            await self.api_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Подобрала другой вариант!"})
                        except Exception:
                            pass
                    try:
                        await self.send_message(chat_id, swap_text, reply_markup=swap_markup)
                    except Exception:
                        pass
                    self._processed_updates += 1
                    if self.notification_router is not None and hasattr(self.notification_router, "record_telegram_activity"):
                        self.notification_router.record_telegram_activity()
                    return {"handled": True, "callback": data, "action": inv_action, "invite_id": invite_id, "swapped_invite": swapped_invite, "reply": swap_text}
            elif data.startswith("rcp_ok:") or data.startswith("rcp_no:"):
                approve = data.startswith("rcp_ok:")
                run_id = data.split(":", 1)[1].strip()
                if self.recipe_engine is None:
                    reply_msg = "Движок рецептов недоступен."
                else:
                    try:
                        if approve:
                            run = await self.recipe_engine.approve_run(run_id, actor="telegram")
                            reply_msg = f"✅ Одобрено и запущено: {run['recipe_title']}"
                        else:
                            run = await self.recipe_engine.reject_run(run_id, actor="telegram")
                            reply_msg = f"❌ Отклонено: {run['recipe_title']}"
                    except Exception as exc:
                        reply_msg = f"⚠️ {exc}"
            else:
                return {"handled": False, "reason": "unknown_callback"}

        if cb_id:
            try:
                await self.api_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": reply_msg[:180]})
            except Exception:
                pass
        if isinstance(chat_id, int) and not isinstance(chat_id, bool) and reply_msg:
            try:
                await self.send_message(chat_id, reply_msg)
            except Exception:
                pass
        self._processed_updates += 1
        if self.notification_router is not None and hasattr(self.notification_router, "record_telegram_activity"):
            self.notification_router.record_telegram_activity()
        return {"handled": True, "callback": data, "reply": reply_msg}

    def _schedule_afterthought(self, *, chat_id: int, text: str, delay_s: float = 2.0, disable_notification: bool = False) -> None:
        clean = (text or "").strip()
        if not clean:
            return

        async def _deliver() -> None:
            try:
                await asyncio.sleep(max(0.05, float(delay_s)))
                await self.send_chat_action(chat_id, "typing")
                await self.send_message(chat_id, clean, disable_notification=disable_notification)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Afterthought delivery skipped: %s", self._sanitize_error(str(exc)))

        task = asyncio.create_task(_deliver())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def _read_notification_router_telemetry(self) -> Dict[str, Any]:
        """Extract MAS running/focus, PC idle seconds, and dialogue timestamp from notification_router."""
        out: Dict[str, Any] = {
            "mas_running": None,
            "mas_focused": None,
            "pc_idle_seconds": None,
            "last_mas_dialogue_at": None,
        }
        if self.notification_router is None:
            return out
        tel = getattr(self.notification_router, "_telemetry", None)
        if not isinstance(tel, dict) or not tel:
            return out
        has_live_tel = (
            ("updated_at" not in tel)
            or float(tel.get("updated_at") or 0.0) > 0.0
            or bool(tel.get("mas_running", False))
            or bool(tel.get("mas_focused", False))
            or bool(tel.get("dialogue_active", False))
            or float(tel.get("last_dialogue_at") or 0.0) > 0.0
        )
        if not has_live_tel:
            return out
        mas_running = bool(tel.get("mas_running", False))
        out["mas_running"] = mas_running
        out["mas_focused"] = bool(mas_running and bool(tel.get("mas_focused", False)))
        raw_idle = tel.get("pc_idle_seconds")
        if raw_idle is None:
            raw_idle = tel.get("idle_seconds")
        if raw_idle is not None:
            try:
                out["pc_idle_seconds"] = max(0.0, float(raw_idle))
            except (TypeError, ValueError):
                pass
        if bool(tel.get("dialogue_active", False)):
            now_dt = self._now_fn()
            out["last_mas_dialogue_at"] = now_dt if now_dt.tzinfo is not None else now_dt.replace(tzinfo=timezone.utc)
        else:
            last_dlg_ts = float(tel.get("last_dialogue_at") or 0.0)
            if last_dlg_ts > 0.0:
                out["last_mas_dialogue_at"] = datetime.fromtimestamp(last_dlg_ts, tz=timezone.utc)
        return out

    def _read_perception_mas_state(self) -> Dict[str, Any]:
        """Inspect fresh PC perception sample for MAS window presence and PC idle seconds."""
        out: Dict[str, Any] = {"mas_running": None, "mas_focused": None, "pc_idle_seconds": None}
        if self.agent_loop is None:
            return out
        perc = getattr(self.agent_loop, "perception_service", None) or getattr(self.agent_loop, "perception", None)
        if perc is None or not hasattr(perc, "latest"):
            return out
        try:
            sample = perc.latest() or {}
            if not isinstance(sample, dict) or not sample:
                return out
            now = self._now_fn()
            if now.tzinfo is None:
                now = now.replace(tzinfo=timezone.utc)
            raw_ts = sample.get("timestamp") or sample.get("ts")
            if raw_ts:
                ts_dt = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
                if ts_dt.tzinfo is None:
                    ts_dt = ts_dt.replace(tzinfo=timezone.utc)
                if (now - ts_dt).total_seconds() > 180.0:
                    return out
            os_pres = str(sample.get("os_presence") or "active").lower()
            raw_idle = sample.get("idle_seconds")
            idle_val = max(0.0, float(raw_idle)) if raw_idle is not None else 0.0
            if os_pres == "locked" and idle_val < 600.0:
                idle_val = 600.0
            out["pc_idle_seconds"] = idle_val
            proc = str(sample.get("process") or "").lower()
            title = str(sample.get("title") or "").lower()
            if proc == "ddlc.exe" or "monika after story" in title:
                out["mas_running"] = True
                out["mas_focused"] = (os_pres != "locked")
                return out
            for win in (sample.get("visible_windows") or []):
                if not isinstance(win, dict):
                    continue
                wp = str(win.get("process") or "").lower()
                wt = str(win.get("title") or "").lower()
                if wp == "ddlc.exe" or "monika after story" in wt:
                    out["mas_running"] = True
                    out["mas_focused"] = False
                    return out
        except Exception as exc:
            logger.debug("Perception MAS telemetry read failed: %s", exc)
        return out

    def _detect_mas_presence_telemetry(self) -> Dict[str, Any]:
        """Merge live MAS/PC telemetry from notification_router, proactive_router, and perception."""
        state = self._read_notification_router_telemetry()
        if state["mas_running"] is not True and self.proactive_router is not None:
            ps = getattr(self.proactive_router, "presence_service", None)
            if ps is not None and hasattr(ps, "get_snapshot"):
                try:
                    snap = ps.get_snapshot() or {}
                    if isinstance(snap, dict):
                        if bool(snap.get("mas_running", False)):
                            state["mas_running"] = True
                        if state["mas_focused"] is None and "mas_focused" in snap:
                            state["mas_focused"] = bool(state["mas_running"] and snap.get("mas_focused"))
                        if state["pc_idle_seconds"] is None:
                            raw_idle = snap.get("pc_idle_seconds")
                            if raw_idle is None:
                                raw_idle = snap.get("idle_seconds")
                            if raw_idle is not None:
                                state["pc_idle_seconds"] = max(0.0, float(raw_idle))
                except Exception as exc:
                    logger.debug("proactive_router presence snapshot failed: %s", exc)
        if state["mas_running"] is not True or state["pc_idle_seconds"] is None:
            perc_state = self._read_perception_mas_state()
            if perc_state["mas_running"] is True:
                state["mas_running"] = True
                if state["mas_focused"] is None:
                    state["mas_focused"] = perc_state["mas_focused"]
            if state["pc_idle_seconds"] is None and perc_state["pc_idle_seconds"] is not None:
                state["pc_idle_seconds"] = perc_state["pc_idle_seconds"]
        return state

    def _detect_mas_running_active(self) -> bool:
        """Detect whether MAS is currently running and player is active at PC."""
        state = self._detect_mas_presence_telemetry()
        idle_s = state["pc_idle_seconds"]
        active_at_pc = (state["mas_running"] is True) and (idle_s is None or idle_s < 600.0)
        if active_at_pc and self.proactive_router is not None:
            ps = getattr(self.proactive_router, "presence_service", None)
            if ps is not None and hasattr(ps, "update_mas_state"):
                try:
                    ps.update_mas_state(running=True)
                except Exception as exc:
                    logger.debug("presence_service.update_mas_state failed: %s", exc)
        return active_at_pc

    async def _sync_mas_active_exit(self, chat_id: int) -> None:
        """Bidirectional sync: auto-enter `at_spaceroom` when MAS is running at PC, auto-exit after MAS closes."""
        if self.presence is None:
            return
        st = await self.presence.get_state(chat_id)
        cur_status = str(st.get("status") or "out_spaceroom")
        mas_running = self._detect_mas_running_active()

        if mas_running:
            if cur_status != "at_spaceroom" and cur_status != "sleeping":
                await self.presence.set_status(chat_id, "at_spaceroom", source="mas_auto")
            return

        if cur_status != "at_spaceroom":
            return

        # Require either explicit MAS exit after handoff or away_telegram_minutes grace period
        settings = await self.presence.get_settings()
        grace_min = float(settings.get("away_telegram_minutes") or 10.0)
        now = self._now_fn()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        upd_raw = st.get("updated_at")
        past_grace = False
        if upd_raw:
            try:
                upd_dt = datetime.fromisoformat(str(upd_raw).replace("Z", "+00:00"))
                if upd_dt.tzinfo is None:
                    upd_dt = upd_dt.replace(tzinfo=timezone.utc)
                past_grace = (now - upd_dt) >= timedelta(minutes=max(1.0, grace_min))
            except Exception:
                past_grace = True
        else:
            past_grace = True

        target_status = "out_spaceroom"
        explicit_exit = False
        if self.mas_session_store is not None and hasattr(self.mas_session_store, "snapshot"):
            try:
                snap = self.mas_session_store.snapshot() or {}
                last_exit = snap.get("last_exit") if isinstance(snap.get("last_exit"), dict) else {}
                if last_exit:
                    cat = str(last_exit.get("category") or "").lower()
                    if cat == "sleep":
                        target_status = "sleeping"
                    elif cat == "work":
                        target_status = "at_work"
                    elif cat in ("school", "study"):
                        target_status = "studying"
                    exit_ts = last_exit.get("recorded_at") or last_exit.get("exited_at")
                    if exit_ts and upd_raw and str(exit_ts) >= str(upd_raw):
                        explicit_exit = True
            except Exception:
                pass

        if past_grace or explicit_exit:
            await self.presence.set_status(chat_id, target_status, source="mas_exit_auto")

    @staticmethod
    def _is_skip_gatekeeper(raw_text: str) -> bool:
        clean = (raw_text or "").strip()
        if not clean:
            return True
        upper = clean.strip("`\"' .!").upper()
        if upper in ("SKIP", "HEARTBEAT_OK", "NO_MESSAGE", "NONE"):
            return True
        if clean.startswith("{"):
            try:
                import json as _json
                obj = _json.loads(clean)
                if isinstance(obj, dict) and (
                    obj.get("skip") is True
                    or str(obj.get("mode") or "").strip().lower() in ("skip", "heartbeat_ok")
                ):
                    return True
            except Exception:
                pass
        return False

    @staticmethod
    def _format_invite_markup(invite: Dict[str, Any]) -> Dict[str, Any]:
        inv_id = str(invite.get("invite_id") or "").strip()
        raw_buttons = invite.get("buttons")
        if isinstance(raw_buttons, list) and raw_buttons:
            # Accept either pre-built Telegram rows [[{text, callback_data}]] or flat button descriptors
            if isinstance(raw_buttons[0], list):
                return {"inline_keyboard": raw_buttons}
            row: List[Dict[str, str]] = []
            for idx, btn in enumerate(raw_buttons[:3]):
                if isinstance(btn, dict):
                    label = str(btn.get("text") or btn.get("label") or "").strip()
                    cb_data = str(btn.get("callback_data") or "").strip()
                    if not cb_data:
                        act = str(btn.get("action") or "").strip().lower()
                        prefix = {"accepted": "inv:acc:", "swap": "inv:swap:", "later": "inv:lat:", "declined": "inv:dec:"}.get(
                            act, ("inv:acc:", "inv:swap:", "inv:lat:")[min(idx, 2)]
                        )
                        cb_data = f"{prefix}{inv_id}"
                    if label and cb_data:
                        row.append({"text": label, "callback_data": cb_data[:64]})
            if row:
                return {"inline_keyboard": [row]}
        return {
            "inline_keyboard": [[
                {"text": "Давай!", "callback_data": f"inv:acc:{inv_id}"[:64]},
                {"text": "Другое", "callback_data": f"inv:swap:{inv_id}"[:64]},
                {"text": "Попозже", "callback_data": f"inv:lat:{inv_id}"[:64]},
            ]]
        }

    @staticmethod
    def _is_telegram_episode(ep: Any) -> bool:
        loc = str(getattr(ep, "location", "") or "").strip().lower()
        if loc == "telegram" or loc.startswith("telegram"):
            return True
        chan = str(getattr(ep, "channel", "") or "").strip().lower()
        if chan == "telegram" or chan.startswith("telegram"):
            return True
        meta = getattr(ep, "metadata", None)
        if isinstance(meta, dict):
            for key in ("channel", "source", "location"):
                val = str(meta.get(key) or "").strip().lower()
                if val == "telegram" or val.startswith("telegram"):
                    return True
        return False

    def _detect_mas_focus_and_dialogue(self) -> Tuple[Optional[bool], Optional[datetime]]:
        """Inspect notification_router telemetry for MAS focus and recent active dialogue."""
        state = self._detect_mas_presence_telemetry()
        return state["mas_focused"], state["last_mas_dialogue_at"]

    async def _get_latest_mas_episode_timestamp(self) -> Optional[datetime]:
        """Look up latest non-telegram user episode timestamp from memory_store (restart-proof fallback)."""
        _mstore = getattr(self, "store", None) or getattr(self, "memory_store", None)
        if _mstore is None or not hasattr(_mstore, "get_recent_episodes"):
            return None
        try:
            episodes = await _mstore.get_recent_episodes(limit=25)
        except Exception as exc:
            logger.debug("memory_store recent episodes lookup failed: %s", exc)
            return None
        latest_dt: Optional[datetime] = None
        for ep in episodes or []:
            if self._is_telegram_episode(ep):
                continue
            if not str(getattr(ep, "user_input_raw", "") or "").strip():
                continue
            ep_ts = getattr(ep, "timestamp", None)
            if isinstance(ep_ts, str):
                try:
                    ep_ts = datetime.fromisoformat(ep_ts.replace("Z", "+00:00"))
                except ValueError:
                    continue
            if not isinstance(ep_ts, datetime):
                continue
            if ep_ts.tzinfo is None:
                ep_ts = ep_ts.replace(tzinfo=timezone.utc)
            if latest_dt is None or ep_ts > latest_dt:
                latest_dt = ep_ts
        return latest_dt

    async def _detect_mas_presence_and_dialogue(self) -> Dict[str, Any]:
        """Combine live MAS telemetry with restart-proof memory_store episode fallback."""
        state = self._detect_mas_presence_telemetry()
        tel_dlg: Optional[datetime] = state.get("last_mas_dialogue_at")
        db_dlg = await self._get_latest_mas_episode_timestamp()
        if db_dlg is not None and (tel_dlg is None or db_dlg > tel_dlg):
            state["last_mas_dialogue_at"] = db_dlg
        return state

    async def _get_last_real_user_message(self, chat_id: int) -> str:
        """Return the latest message actually sent by the player (never Monika's own outgoing text)."""
        if self.ring_cache is not None:
            dq = getattr(self.ring_cache, "_cache", {}).get(int(chat_id))
            if dq:
                for entry in reversed(dq):
                    if str(entry.get("role") or "").lower() == "user":
                        txt = str(entry.get("text") or "").strip()
                        if txt:
                            return txt
        _mstore = getattr(self, "store", None) or getattr(self, "memory_store", None)
        if _mstore is not None and hasattr(_mstore, "get_recent_episodes"):
            try:
                eps = await _mstore.get_recent_episodes(limit=10)
                for ep in reversed(eps or []):
                    raw_u = str(getattr(ep, "user_input_raw", "") or "").strip()
                    if raw_u:
                        return raw_u
            except Exception:
                pass
        return ""

    async def _maybe_send_evening_invite(
        self,
        uid: int,
        local_now: datetime,
        *,
        mas_focused: Optional[bool],
        mas_running: Optional[bool] = None,
        pc_idle_seconds: Optional[float] = None,
        last_mas_dialogue_at: Optional[datetime] = None,
    ) -> Optional[Dict[str, Any]]:
        """Dispatch at most 1 evening activity invite per evening (19:00-22:30 local) when invite_engine is wired."""
        if self.invite_engine is None:
            return None
        local_hm = local_now.hour * 60 + local_now.minute
        if local_hm < 19 * 60 or local_hm > 22 * 60 + 30:
            return None
        day_key = local_now.date().isoformat()
        if self._last_evening_invite_date.get(int(uid)) == day_key:
            return None
        if mas_focused is True:
            return None
        if mas_running is True and pc_idle_seconds is not None and float(pc_idle_seconds) < 600.0:
            return None
        if last_mas_dialogue_at is not None:
            now_utc = self._now_fn()
            if now_utc.tzinfo is None:
                now_utc = now_utc.replace(tzinfo=timezone.utc)
            dlg_dt = (
                last_mas_dialogue_at
                if last_mas_dialogue_at.tzinfo is not None
                else last_mas_dialogue_at.replace(tzinfo=timezone.utc)
            )
            if (now_utc - dlg_dt) < timedelta(minutes=10):
                return None
        if self.presence is not None:
            try:
                st = await self.presence.get_state(uid)
                status = str(st.get("status") or "")
                if status in ("sleeping", "busy_quiet"):
                    return None
                if (
                    status == "at_spaceroom"
                    and mas_focused is None
                    and mas_running is not False
                    and (pc_idle_seconds is None or float(pc_idle_seconds) < 600.0)
                ):
                    return None
            except Exception as exc:
                logger.debug("Evening invite presence state read failed: %s", exc)
        try:
            invite = await self.invite_engine.get_pending_invite(channel="telegram", now=self._now_fn())
        except Exception as exc:
            logger.debug("Evening invite_engine fetch skipped: %s", self._sanitize_error(str(exc)))
            return None
        if not isinstance(invite, dict) or not invite.get("invite_id"):
            return None
        pitch = normalize_tg_monika_speech(
            str(invite.get("pitch_text") or invite.get("title") or "")
        )
        if not pitch:
            return None
        markup = self._format_invite_markup(invite)
        await self.send_message(uid, pitch, reply_markup=markup)
        self._last_evening_invite_date[int(uid)] = day_key
        if self.presence is not None and hasattr(self.presence, "record_sent_checkin_topic"):
            try:
                await self.presence.record_sent_checkin_topic(uid, pitch)
            except Exception:
                pass
        return {"chat_id": uid, "action": "evening_invite", "invite_id": str(invite["invite_id"])}

    async def check_presence_checkins(self) -> List[Dict[str, Any]]:
        """Evaluate TG-native daytime check-in rhythm (45-60m) with SKIP gatekeeper and evening invites."""
        if not self.is_configured() or self.presence is None:
            return []
        actions_taken: List[Dict[str, Any]] = []
        now_dt = self._now_fn()
        local_now = now_dt.astimezone() if now_dt.tzinfo is not None else now_dt
        local_hm = local_now.hour * 60 + local_now.minute
        mas_state = await self._detect_mas_presence_and_dialogue()
        mas_running = mas_state["mas_running"]
        mas_focused = mas_state["mas_focused"]
        pc_idle_seconds = mas_state["pc_idle_seconds"]
        last_mas_dialogue_at = mas_state["last_mas_dialogue_at"]

        for uid in sorted(self.allowed_users):
            try:
                await self._sync_mas_active_exit(uid)

                # Rare evening invite (19:00-22:30, max 1 per evening) when ActivityInviteEngine is wired
                inv_action = await self._maybe_send_evening_invite(
                    uid,
                    local_now,
                    mas_focused=mas_focused,
                    mas_running=mas_running,
                    pc_idle_seconds=pc_idle_seconds,
                    last_mas_dialogue_at=last_mas_dialogue_at,
                )
                if inv_action is not None:
                    actions_taken.append(inv_action)
                    continue

                ev = await self.presence.evaluate_checkin_action(
                    uid,
                    mas_focused=mas_focused,
                    last_mas_dialogue_at=last_mas_dialogue_at,
                    mas_running=mas_running,
                    pc_idle_seconds=pc_idle_seconds,
                )
                act = str(ev.get("action") or "")
                if act not in ("send_checkin", "send_worry"):
                    continue
                player_hint = ""
                _mstore = getattr(self, "store", None) or getattr(self, "memory_store", None)
                if _mstore is not None and hasattr(_mstore, "get_core_memory"):
                    try:
                        core = await _mstore.get_core_memory()
                        pname = str(getattr(core, "player_name", "") or "").strip()
                        pron = str((getattr(core, "active_player_preferences", None) or {}).get("pronouns") or "").strip()
                        if pname:
                            player_hint = f" Игрока зовут {pname}" + (f" (местоимения: {pron})" if pron else " (обращайся в мужском роде)") + "."
                    except Exception:
                        pass
                proactive_bubbles: List[str] = []
                msg = ""
                if act == "send_worry":
                    if self.llm_client is not None and hasattr(self.llm_client, "generate"):
                        try:
                            from backend.hygiene.budget import scoped_llm_channel

                            with scoped_llm_channel("telegram"):
                                raw_w = await self.llm_client.generate(
                                    [
                                        {"role": "system", "content": f"Ты Моника.{player_hint} Напиши 1-2 коротких тёплых сообщения в Telegram (без *действий* и тегов [e:...]): ты заметила, что игрок давно не отвечал, слегка переживаешь и мягко спрашиваешь, всё ли у него хорошо."},
                                        {"role": "user", "content": "Напиши короткое живое сообщение игроку."},
                                    ],
                                    max_tokens=120,
                                    temperature=0.85,
                                )
                            if isinstance(raw_w, str):
                                msg = normalize_tg_monika_speech(raw_w)
                        except Exception:
                            msg = ""
                    if not msg:
                        continue
                    proactive_bubbles = [msg]
                else:
                    if local_hm >= 23 * 60 or local_hm < 9 * 60:
                        continue
                    recent_topics: List[str] = []
                    if hasattr(self.presence, "get_recent_checkin_topics"):
                        try:
                            raw_topics = await self.presence.get_recent_checkin_topics(uid, limit=10)
                            if isinstance(raw_topics, list):
                                recent_topics = [str(t) for t in raw_topics if t]
                        except Exception:
                            pass
                    last_user_msg = await self._get_last_real_user_message(uid)
                    tod = "утро" if local_now.hour < 12 else ("день" if local_now.hour < 18 else "вечер")
                    topics_hint = (
                        "\nНедавние отправленные TG-темы (НЕ повторяй их): " + " | ".join(t[:80] for t in recent_topics[:10])
                        if recent_topics
                        else ""
                    )
                    last_u_hint = f"\nПоследняя реплика игрока: {last_user_msg[:180]}" if last_user_msg else ""

                    got_str_from_llm = False
                    if self.llm_client is not None and hasattr(self.llm_client, "generate"):
                        try:
                            from backend.hygiene.budget import scoped_llm_channel

                            with scoped_llm_channel("telegram"):
                                raw_c = await self.llm_client.generate(
                                    [
                                        {
                                            "role": "system",
                                            "content": (
                                                f"Ты Моника, пишешь игроку со своего смартфона в Telegram.{player_hint} "
                                                f"Сейчас {tod} ({local_now.strftime('%H:%M')}). "
                                                "Формат мессенджера: 1-2 коротких живых пузыря (без *звёздочек*, без тегов [e:...], без длинных монологов из Spaceroom). "
                                                "Опирайся на время суток, живое настроение, свежие интересы или недавний контекст. "
                                                "ГЕЙТКИПЕР: если сейчас нет живого повода и ты можешь выдать только банальное 'привет, как дела?' - верни ровно слово SKIP."
                                                f"{topics_hint}{last_u_hint}"
                                            ),
                                        },
                                        {"role": "user", "content": "Если есть живой повод написать в Telegram, напиши 1-2 короткие реплики; иначе верни SKIP."},
                                    ],
                                    max_tokens=150,
                                    temperature=0.85,
                                )
                            if isinstance(raw_c, str):
                                got_str_from_llm = True
                                if self._is_skip_gatekeeper(raw_c):
                                    continue
                                if "небольшие помехи в канале связи" not in raw_c:
                                    if is_decision_json(raw_c):
                                        dec = parse_decision_output(raw_c)
                                        proactive_bubbles = [
                                            normalize_tg_monika_speech(b)
                                            for b in dec.bubbles
                                            if normalize_tg_monika_speech(b)
                                        ]
                                        if dec.structured_block:
                                            proactive_bubbles.append(dec.structured_block)
                                        msg = "\n".join(proactive_bubbles)
                                    else:
                                        cand = normalize_tg_monika_speech(raw_c)
                                        if cand:
                                            msg = cand
                                            proactive_bubbles = [cand]
                        except Exception as exc:
                            logger.debug("Check-in TG-native LLM failed: %s", exc)

                    # Compatibility fallback when llm_client is absent or unconfigured (never runs after explicit SKIP)
                    if not got_str_from_llm and not proactive_bubbles and self.agent_loop is not None and hasattr(self.agent_loop, "generate_proactive_thought"):
                        try:
                            res = await self.agent_loop.generate_proactive_thought(location="telegram")
                            _raw_p = (res or {}).get("raw_response")
                            raw_cand = (
                                str(_raw_p)
                                if (_raw_p and is_decision_json(str(_raw_p)))
                                else str((res or {}).get("response") or "")
                            )
                            if raw_cand and "небольшие помехи в канале связи" not in raw_cand:
                                if is_decision_json(raw_cand):
                                    dec = parse_decision_output(raw_cand)
                                    proactive_bubbles = [
                                        normalize_tg_monika_speech(b)
                                        for b in dec.bubbles
                                        if normalize_tg_monika_speech(b)
                                    ]
                                    if dec.structured_block:
                                        proactive_bubbles.append(dec.structured_block)
                                    msg = "\n".join(proactive_bubbles)
                                else:
                                    cand = normalize_tg_monika_speech(raw_cand)
                                    if cand:
                                        msg = cand
                                        proactive_bubbles = [cand]
                        except Exception as exc:
                            logger.debug("Check-in proactive_thought fallback failed: %s", exc)

                    if not proactive_bubbles:
                        continue
                for b_idx, bubble in enumerate(proactive_bubbles):
                    if b_idx > 0:
                        await self.send_chat_action(uid, "typing")
                    await self.send_message(uid, bubble)
                if hasattr(self.presence, "record_sent_checkin_topic") and msg:
                    try:
                        await self.presence.record_sent_checkin_topic(uid, msg)
                    except Exception:
                        pass
                if act == "send_checkin":
                    meme_svc = getattr(self, "meme_service", None)
                    send_meme_fn = getattr(self, "send_meme", None)
                    if meme_svc is not None and callable(send_meme_fn) and random.random() < self.proactive_meme_chance:
                        try:
                            real_user_msg = await self._get_last_real_user_message(uid)
                            can_m, _ = await meme_svc.can_send_proactive_meme(last_user_message=real_user_msg)
                            if can_m:
                                m_res = await meme_svc.pick_or_create_meme(
                                    query="fun wholesome meme",
                                    mode="auto",
                                    channel="telegram",
                                    explicit_request=False,
                                    last_user_message=real_user_msg,
                                )
                                if m_res.get("ok") and isinstance(m_res.get("meme"), dict):
                                    send_kwargs: Dict[str, Any] = {"caption": m_res["meme"].get("caption") or ""}
                                    try:
                                        sig = inspect.signature(send_meme_fn)
                                        if "is_proactive" in sig.parameters or any(
                                            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                                        ):
                                            send_kwargs["is_proactive"] = True
                                    except Exception:
                                        pass
                                    await send_meme_fn(uid, m_res["meme"], **send_kwargs)
                        except Exception as exc:
                            logger.debug("Proactive check-in meme skipped: %s", exc)
                await self.presence.mark_checkin_sent(uid, was_worry=(act == "send_worry"))
                actions_taken.append({"chat_id": uid, "action": act})
            except Exception as exc:
                logger.debug("Presence check-in skipped for %s: %s", uid, self._sanitize_error(str(exc)))
        return actions_taken

    async def send_proactive_message(self, text: str) -> int:
        if not self.is_configured() or not (text or "").strip():
            return 0
        out_bubbles: List[str]
        if is_decision_json(text):
            dec = parse_decision_output(text)
            out_bubbles = [normalize_tg_monika_speech(b) for b in dec.bubbles if normalize_tg_monika_speech(b)]
            if dec.structured_block:
                out_bubbles.append(dec.structured_block)
            if not out_bubbles:
                return 0
        else:
            cleaned_proactive = normalize_tg_monika_speech(clean_tool_leaks(text).text)
            if not cleaned_proactive:
                return 0
            out_bubbles = [cleaned_proactive]
        delivered = 0
        for user_id in sorted(self.allowed_users):
            try:
                for b_idx, bubble in enumerate(out_bubbles):
                    if b_idx > 0:
                        await self.send_chat_action(user_id, "typing")
                    await self.send_message(user_id, bubble)
                delivered += 1
            except Exception:
                pass
        return delivered

    async def send_reminder_notifications(self, now: Optional[datetime] = None) -> int:
        if not self.is_configured() or self.reminder_store is None:
            return 0
        due_items = await self.reminder_store.due_reminders(now=now, unnotified_only=True)
        notified_count = 0
        for item in due_items:
            if self.notification_router is not None and hasattr(self.notification_router, "enqueue_alert"):
                tel = getattr(self.notification_router, "_telemetry", {}) or {}
                idle_sec = float(tel.get("pc_idle_seconds") or 0.0)
                mas_running = bool(tel.get("mas_running", False))
                mas_focused = bool(tel.get("mas_focused", False))
                afk_limit = float(getattr(getattr(self.notification_router, "settings", None), "afk_threshold_seconds", 600))
                if mas_running and not mas_focused and idle_sec <= afk_limit:
                    await self.notification_router.enqueue_alert(
                        event_type="reminder",
                        title="Напоминание от Моники",
                        text=item["text"],
                        full_payload={"response": f"Напоминание: {item['text']}", "expression": "1eua"},
                    )
                    if hasattr(self.reminder_store, "mark_notified"):
                        await self.reminder_store.mark_notified(item["id"], now=now)
                    notified_count += 1
                    continue
            text = f"⏰ Напоминание от Моники: {item['text']}"
            delivered = False
            for user_id in sorted(self.allowed_users):
                try:
                    await self.send_message(user_id, text)
                    delivered = True
                except Exception:
                    pass
            if delivered:
                if hasattr(self.reminder_store, "mark_notified"):
                    await self.reminder_store.mark_notified(item["id"], now=now)
                notified_count += 1
        return notified_count

    def status(self) -> Dict[str, Any]:
        return {
            "configured": self.is_configured(),
            "token_configured": bool(self._token),
            "allowlist_configured": bool(self.allowed_users),
            "allowed_users_count": len(self.allowed_users),
            "running": bool(self._task is not None and not self._task.done()),
            "fail_closed": True,
            "processed_updates": self._processed_updates,
            "rejected_updates": self._rejected_updates,
            "reactions_count": self._reactions_count,
            "proxy_configured": bool((os.getenv("MONIKA_TELEGRAM_PROXY") or "").strip()),
            "last_poll_at": self._last_poll_at.isoformat() if self._last_poll_at else None,
            "last_error": self._last_error,
        }


class TelegramPlayerStatusRequest(BaseModel):
    status: str
    chat_id: Optional[int] = None


class TelegramSettingsRequest(BaseModel):
    updates: Dict[str, Any] = Field(default_factory=dict)


class TelegramHandoffRequest(BaseModel):
    chat_id: Optional[int] = None
    since_iso: Optional[str] = None


def telegram_router(bridge_provider: Callable[[], Optional[TelegramBridge]]) -> APIRouter:
    router = APIRouter(tags=["bridges"])

    @router.get("/api/bridges/telegram/status")
    async def telegram_status_endpoint():
        bridge = bridge_provider()
        if bridge is None:
            return {
                "status": "disabled",
                "configured": False,
                "token_configured": False,
                "allowlist_configured": False,
                "allowed_users_count": 0,
                "running": False,
                "fail_closed": True,
                "processed_updates": 0,
                "rejected_updates": 0,
                "outbox_pending": 0,
                "player_status": "out_spaceroom",
                "settings": {},
                "last_poll_at": None,
                "last_error": None,
            }
        st = bridge.status()
        outbox_cnt = await bridge.outbox.pending_count() if bridge.outbox is not None else 0
        primary_uid = sorted(bridge.allowed_users)[0] if bridge.allowed_users else 0
        pstate = await bridge.presence.get_state(primary_uid) if (bridge.presence and primary_uid) else {"status": "out_spaceroom"}
        settings = await bridge.presence.get_settings() if bridge.presence else {}
        return {
            "status": "ok",
            **st,
            "outbox_pending": outbox_cnt,
            "player_status": pstate.get("status", "out_spaceroom"),
            "settings": settings,
        }

    @router.post("/api/bridges/telegram/player-status")
    async def set_telegram_player_status(req: TelegramPlayerStatusRequest):
        bridge = bridge_provider()
        if bridge is None or bridge.presence is None:
            raise HTTPException(status_code=503, detail="Telegram presence tracker unavailable")
        uid = req.chat_id or (sorted(bridge.allowed_users)[0] if bridge.allowed_users else 0)
        try:
            st = await bridge.presence.set_status(uid, req.status, source="dashboard")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"status": "ok", "player_state": st}

    @router.post("/api/bridges/telegram/settings")
    async def update_telegram_settings(req: TelegramSettingsRequest):
        bridge = bridge_provider()
        if bridge is None or bridge.presence is None:
            raise HTTPException(status_code=503, detail="Telegram presence tracker unavailable")
        updated = await bridge.presence.update_settings(req.updates)
        return {"status": "ok", "settings": updated}

    @router.post("/api/bridges/telegram/mas-handoff-greeting")
    async def mas_handoff_greeting_endpoint(req: Optional[TelegramHandoffRequest] = None):
        bridge = bridge_provider()
        if bridge is None:
            return {"has_handoff": False, "greeting": "", "segments": []}
        cid = req.chat_id if (req and req.chat_id is not None) else (sorted(bridge.allowed_users)[0] if bridge.allowed_users else None)
        return await build_mas_handoff_greeting(
            memory_store=bridge.store,
            presence_tracker=bridge.presence,
            llm_client=bridge.llm_client,
            chat_id=cid,
            since_iso=req.since_iso if req else None,
        )

    @router.post("/api/bridges/telegram/outbox/flush")
    async def flush_telegram_outbox():
        bridge = bridge_provider()
        if bridge is None:
            raise HTTPException(status_code=503, detail="Telegram bridge unavailable")
        return {"status": "ok", **(await bridge.flush_outbox())}

    return router
