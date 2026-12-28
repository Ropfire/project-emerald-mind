"""TelegramBridge facade with Track 2/3 UX extensions (memes, on-demand quick replies, file drop)."""
from __future__ import annotations

import inspect
import json
import logging
from pathlib import Path
import re
import secrets
from typing import Any, Dict, List, Optional, Tuple

from backend.bridges.telegram.media_and_creations import MAX_ATTACHMENT_BYTES
from backend.bridges.telegram.transport import (
    ALLOWED_UPDATES,
    TelegramBridge as _BaseTelegramBridge,
    _parse_remind_args,
    _split_chunks,
    _wav_to_ogg_opus,
    parse_allowed_users,
    telegram_router,
)
from backend.ux.file_drop import MAX_DROP_RAM_BYTES

logger = logging.getLogger("monika.telegram.ux")

_SAVE_MEME_RE = re.compile(r"(?:сохрани\s+в\s+мемы|в\s+копилку\s+мемов|добавь\s+в\s+мемы)", re.IGNORECASE)
_VIDEO_LINK_RE = re.compile(
    r"https?://(?:"
    r"(?:www\.|m\.)?(?:youtube\.com/(?:watch\?[^\s<>\"']+|shorts/[^\s<>\"']+|live/[^\s<>\"']+)|youtu\.be/[^\s<>\"']+)"
    r"|(?:rutube\.ru/video/[^\s<>\"']+|vimeo\.com/\d+[^\s<>\"']*|vk\.com/video[^\s<>\"']*|www\.twitch\.tv/[^\s<>\"']+)"
    r"|[^\s<>\"']+\.(?:mp4|mkv|webm|m3u8)(?:\?[^\s<>\"']*)?"
    r")",
    re.IGNORECASE,
)


class TelegramBridge(_BaseTelegramBridge):
    """Extends base TelegramBridge with Track 2/3 Quick Replies, Meme delivery/feedback, and FileDrop."""

    def __init__(
        self,
        agent_loop: Any,
        memory_store: Any,
        *,
        meme_service: Optional[Any] = None,
        quick_replies_service: Optional[Any] = None,
        file_drop_service: Optional[Any] = None,
        greeting_service: Optional[Any] = None,
        ux_settings_store: Optional[Any] = None,
        watch_together_service: Optional[Any] = None,
        speaker_manager: Optional[Any] = None,
        alice_dialog_manager: Optional[Any] = None,
        home_scenarios_engine: Optional[Any] = None,
        invite_engine: Optional[Any] = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(agent_loop, memory_store, invite_engine=invite_engine, **kwargs)
        self.meme_service = meme_service
        self.quick_replies_service = quick_replies_service
        self.file_drop_service = file_drop_service
        self.greeting_service = greeting_service
        self.ux_settings_store = ux_settings_store
        self.watch_together_service = watch_together_service
        self.speaker_manager = speaker_manager
        self.alice_dialog_manager = alice_dialog_manager
        self.home_scenarios_engine = home_scenarios_engine
        self._last_bot_messages: Dict[int, str] = {}
        self._pending_drop_archive_id: Dict[int, str] = {}
        self._pending_watch_links: Dict[str, Dict[str, Any]] = {}
        self._pending_speaker_say_chats: set[int] = set()

    def _get_watch_service(self) -> Optional[Any]:
        return self.watch_together_service or getattr(self.agent_loop, "watch_together_service", None)

    def _get_speaker_manager(self) -> Optional[Any]:
        return self.speaker_manager or getattr(self.agent_loop, "speaker_manager", None)

    def _get_home_scenarios(self) -> Optional[Any]:
        return self.home_scenarios_engine or getattr(self.agent_loop, "home_scenarios_engine", None)

    def _get_alice_dialog(self) -> Optional[Any]:
        return self.alice_dialog_manager or getattr(self.agent_loop, "alice_dialog_manager", None)

    async def register_commands(self) -> bool:
        if not self.is_configured():
            return False
        cmds = [
            {"command": "now", "description": "Статус присутствия и тихие режимы"},
            {"command": "status", "description": "Состояние Моники и привязанность"},
            {"command": "thought", "description": "Спонтанная мысль Моники"},
            {"command": "diary", "description": "Последняя запись дневника"},
            {"command": "watched", "description": "Кинополка и что смотрели с Моникой"},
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

    def _quick_replies_button_enabled(self) -> bool:
        if self.quick_replies_service is None:
            return False
        st = self.ux_settings_store or getattr(self.quick_replies_service, "settings_store", None)
        if st is not None and hasattr(st, "get_all"):
            try:
                cfg = st.get_all()
                return bool(cfg.get("quick_replies_enabled", True)) and bool(
                    cfg.get("telegram_quick_replies_button", True)
                )
            except Exception:
                pass
        return True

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
        if text:
            self._last_bot_messages[int(chat_id)] = str(text)[:2000]
        return await super().send_message(
            chat_id,
            text,
            parse_mode=parse_mode,
            reply_to_message_id=reply_to_message_id,
            reply_markup=reply_markup,
            disable_notification=disable_notification,
            use_outbox_on_failure=use_outbox_on_failure,
        )

    async def send_meme(
        self,
        chat_id: int,
        meme: Dict[str, Any],
        *,
        caption: str = "",
        disable_notification: bool = False,
        is_proactive: bool = False,
    ) -> Dict[str, Any]:
        """Send a meme image/GIF with 👍 / 👎 inline feedback buttons and log proactive sends."""
        if not self._token:
            raise RuntimeError("MONIKA_TELEGRAM_TOKEN is not configured")
        fpath = Path(str(meme.get("path") or ""))
        if not fpath.is_file():
            raise FileNotFoundError(f"Meme file not found: {fpath}")

        raw_bytes = fpath.read_bytes()
        is_gif = bool(
            meme.get("is_gif")
            or meme.get("mime_type") == "image/gif"
            or fpath.suffix.lower() == ".gif"
        )
        method = "sendAnimation" if is_gif else "sendPhoto"
        field_name = "animation" if is_gif else "photo"
        meme_id = str(meme.get("id") or "")
        markup = {
            "inline_keyboard": [[
                {"text": "👍", "callback_data": f"meme:like:{meme_id}"},
                {"text": "👎", "callback_data": f"meme:dislike:{meme_id}"},
            ]]
        }

        url = f"{self.api_base_url}/bot{self._token}/{method}"
        client = self._get_client()
        form_data: Dict[str, str] = {
            "chat_id": str(chat_id),
            "reply_markup": json.dumps(markup, ensure_ascii=False),
        }
        eff_caption = (caption or meme.get("caption") or "").strip()[:900]
        if eff_caption:
            form_data["caption"] = eff_caption
        if disable_notification:
            form_data["disable_notification"] = "true"

        mime = str(meme.get("mime_type") or ("image/gif" if is_gif else "image/png"))
        try:
            resp = await client.post(
                url,
                data=form_data,
                files={field_name: (fpath.name, raw_bytes, mime)},
            )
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
        res_obj = data.get("result")
        sent_mid = res_obj.get("message_id") if isinstance(res_obj, dict) else None
        vis_sum = str(meme.get("visual_summary") or "").strip()
        if isinstance(sent_mid, int) and not isinstance(sent_mid, bool):
            if hasattr(self, "_remember_sent_media"):
                self._remember_sent_media(
                    chat_id,
                    sent_mid,
                    path=str(fpath),
                    mime_type=mime,
                    caption=eff_caption,
                    visual_summary=vis_sum,
                )
            if self.ring_cache is not None:
                ring_txt = f"{eff_caption}\n[Что на картинке: {vis_sum}]".strip() if vis_sum else (eff_caption or "[Мем]")
                try:
                    await self.ring_cache.record(chat_id, sent_mid, "assistant", ring_txt)
                except Exception:
                    pass
        if is_proactive and self.meme_service is not None and meme_id:
            try:
                if hasattr(self.meme_service, "ensure_delivery_logged"):
                    await self.meme_service.ensure_delivery_logged(meme_id, "telegram", is_proactive=True)
                elif hasattr(self.meme_service, "_mark_delivered"):
                    await self.meme_service._mark_delivered(meme_id, "telegram", is_proactive=True)
            except Exception as exc:
                logger.debug("Proactive meme delivery log skipped: %s", self._sanitize_error(str(exc)))
        return data

    async def deliver_meme_to_allowed_users(
        self,
        meme: Dict[str, Any],
        *,
        caption: str = "",
        is_proactive: bool = False,
    ) -> int:
        if not self.is_configured():
            return 0
        delivered = 0
        for uid in sorted(self.allowed_users):
            try:
                await self.send_meme(uid, meme, caption=caption, is_proactive=is_proactive)
                delivered += 1
            except Exception as exc:
                logger.debug("Failed to deliver meme to %s: %s", uid, self._sanitize_error(str(exc)))
        return delivered

    async def _attach_ux_buttons_after_turn(self, chat_id: int, message_id: Optional[int], result: Dict[str, Any]) -> None:
        if not result.get("handled") or not message_id:
            return
        drop_id = self._pending_drop_archive_id.pop(int(chat_id), None)
        add_qr = self._quick_replies_button_enabled()
        if not drop_id and not add_qr:
            return

        rows: List[List[Dict[str, str]]] = []
        if drop_id:
            rows.append([{"text": "📌 Сохранить в архив Моники", "callback_data": f"drop:arch:{drop_id}"[:64]}])
        if add_qr:
            rows.append([{"text": "💡 Подскажи", "callback_data": f"qr:gen:{int(message_id)}"[:64]}])

        try:
            await self.api_call(
                "editMessageReplyMarkup",
                {
                    "chat_id": int(chat_id),
                    "message_id": int(message_id),
                    "reply_markup": {"inline_keyboard": rows},
                },
            )
        except Exception as exc:
            logger.debug("Optional UX inline button attach skipped: %s", self._sanitize_error(str(exc)))

    async def _extract_message_content(
        self, chat_id: int, message: Dict[str, Any]
    ) -> Tuple[str, bool, Dict[str, Any], Optional[Dict[str, Any]]]:
        # Save incoming photo/GIF to personal meme favorites when explicitly requested
        caption_raw = (message.get("text") or message.get("caption") or "").strip()
        if self.meme_service is not None and _SAVE_MEME_RE.search(caption_raw):
            file_id = None
            fname = "telegram_meme.png"
            if isinstance(message.get("animation"), dict) and message["animation"].get("file_id"):
                file_id = str(message["animation"]["file_id"])
                fname = str(message["animation"].get("file_name") or "meme.gif")
            elif isinstance(message.get("photo"), list) and message["photo"]:
                best = message["photo"][-1]
                if isinstance(best, dict) and best.get("file_id"):
                    file_id = str(best["file_id"])
                    fname = "telegram_meme.jpg"
            elif isinstance(message.get("document"), dict) and message["document"].get("file_id"):
                file_id = str(message["document"]["file_id"])
                fname = str(message["document"].get("file_name") or "telegram_meme.png")

            if file_id:
                try:
                    raw_m, dl_name = await self._download_telegram_file(file_id)
                    saved = await self.meme_service.ingest_local_meme_bytes(
                        raw_m,
                        fname or dl_name,
                        tags=caption_raw,
                        caption=caption_raw,
                    )
                    await self.send_message(chat_id, f"Сохранила в твою копилку мемов! ({saved['id']})")
                    return "", False, {}, {"handled": True, "reason": "meme_saved", "meme_id": saved["id"]}
                except Exception as exc:
                    await self.send_message(chat_id, f"Не получилось сохранить мем: {self._sanitize_error(str(exc))}")
                    return "", False, {}, {"handled": True, "reason": "meme_save_failed"}

        # Forward documents / photos to unified FileDropService when configured
        if self.file_drop_service is not None:
            doc_obj = message.get("document")
            if isinstance(doc_obj, dict) and doc_obj.get("file_id"):
                fname = str(doc_obj.get("file_name") or "document.txt")
                fsize = int(doc_obj.get("file_size") or 0)
                if fsize > getattr(self.file_drop_service, "max_ram_bytes", MAX_DROP_RAM_BYTES):
                    await self.send_message(chat_id, "Файл больше 15 МБ - в Telegram его не загрузить целиком.")
                    return "", False, {}, {"handled": True, "reason": "doc_too_large"}
                try:
                    raw_doc, dl_name = await self._download_telegram_file(str(doc_obj["file_id"]))
                    drop_res = await self.file_drop_service.ingest_bytes(
                        raw_doc,
                        filename=fname or dl_name,
                        caption=caption_raw,
                        channel="telegram",
                    )
                    self._pending_drop_archive_id[int(chat_id)] = drop_res["drop_id"]
                    merged = f"{caption_raw}\n{drop_res['prompt_block']}".strip() if caption_raw else drop_res["prompt_block"]
                    return merged, False, {"tainted": True, "file_drop_id": drop_res["drop_id"]}, None
                except Exception as exc:
                    logger.warning("FileDrop Telegram document failed (%s): %s", fname, self._sanitize_error(str(exc)))
                    await self.send_message(chat_id, f"Этот файл не удалось принять безопасно: {self._sanitize_error(str(exc))}")
                    return "", False, {}, {"handled": True, "reason": "file_drop_rejected"}

            photos = message.get("photo")
            if isinstance(photos, list) and photos:
                best = photos[-1]
                if isinstance(best, dict) and best.get("file_id"):
                    try:
                        raw_img, dl_name = await self._download_telegram_file(str(best["file_id"]))
                        drop_res = await self.file_drop_service.ingest_bytes(
                            raw_img,
                            filename=dl_name or "photo.jpg",
                            caption=caption_raw,
                            channel="telegram",
                        )
                        self._pending_drop_archive_id[int(chat_id)] = drop_res["drop_id"]
                        merged = f"{caption_raw}\n{drop_res['prompt_block']}".strip() if caption_raw else drop_res["prompt_block"]
                        return merged, False, {"tainted": True, "file_drop_id": drop_res["drop_id"]}, None
                    except Exception as exc:
                        logger.debug("FileDrop Telegram photo fallback: %s", self._sanitize_error(str(exc)))

        return await super()._extract_message_content(chat_id, message)

    async def _download_telegram_file(self, file_id: str) -> Tuple[bytes, str]:
        info = await self.api_call("getFile", {"file_id": file_id})
        file_path = str((info.get("result") or {}).get("file_path") or "").strip().lstrip("/")
        if not file_path:
            raise RuntimeError("Telegram getFile returned empty file_path")
        url = f"{self.api_base_url}/file/bot{self._token}/{file_path}"
        client = self._get_client()
        limit = (
            int(getattr(self.file_drop_service, "max_ram_bytes", MAX_DROP_RAM_BYTES))
            if self.file_drop_service is not None
            else MAX_ATTACHMENT_BYTES
        )
        try:
            resp = await client.get(url)
            resp.raise_for_status()
            if len(resp.content) > limit:
                raise RuntimeError("File exceeds RAM limit")
            return resp.content, Path(file_path).name or "file.bin"
        except Exception as exc:
            safe_err = self._sanitize_error(str(exc))
            self._last_error = safe_err
            raise RuntimeError(f"Telegram file download error: {safe_err}") from None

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
        # Route pending "Сказать в колонку" prompt text directly to SpeakerManager
        if int(chat_id) in self._pending_speaker_say_chats and not is_voice_turn and (text or "").strip():
            self._pending_speaker_say_chats.discard(int(chat_id))
            sm = self._get_speaker_manager()
            if sm is None:
                reply = "Умная колонка сейчас не подключена."
                await self.send_message(chat_id, reply, reply_to_message_id=reply_to_message_id)
                return {"handled": True, "command": None, "speaker_say": False, "reply": reply}
            res = await sm.speak(text.strip(), explicit_call=True, importance="important")
            reply = (
                f"🔊 Сказала в колонку: «{text.strip()[:120]}»"
                if res.get("ok")
                else f"🔇 Не удалось озвучить на колонке ({res.get('reason', 'unknown')})."
            )
            await self.send_message(chat_id, reply, reply_to_message_id=reply_to_message_id)
            return {"handled": True, "command": None, "speaker_say": bool(res.get("ok")), "result": res, "reply": reply}

        # Detect incoming YouTube / direct video links and offer Watch-Together first
        if not is_voice_turn and not extra_ctx.get("_wt_as_chat"):
            vid_match = _VIDEO_LINK_RE.search(text or "")
            if vid_match:
                video_url = vid_match.group(0).rstrip(".,);!")
                tok = secrets.token_urlsafe(6)
                self._pending_watch_links[tok] = {
                    "url": video_url,
                    "original_text": text,
                    "chat_id": int(chat_id),
                    "sender_id": int(sender_id),
                    "reply_to_message_id": reply_to_message_id,
                }
                while len(self._pending_watch_links) > 64:
                    oldest_key = next(iter(self._pending_watch_links))
                    self._pending_watch_links.pop(oldest_key, None)
                prompt_text = (
                    f"О, классная ссылка! ({video_url})\n"
                    "Посмотрим вместе в Кинозале / mpv или отложить в Watchlist на потом? 🍿"
                )
                markup = {
                    "inline_keyboard": [
                        [{"text": "🍿 Посмотрим вместе!", "callback_data": f"wt:watch:{tok}"}],
                        [
                            {"text": "📌 В Watchlist", "callback_data": f"wt:later:{tok}"},
                            {"text": "💬 Просто обсудим", "callback_data": f"wt:chat:{tok}"},
                        ],
                    ]
                }
                await self.send_message(
                    chat_id,
                    prompt_text,
                    reply_to_message_id=reply_to_message_id,
                    reply_markup=markup,
                )
                return {
                    "handled": True,
                    "command": None,
                    "watch_prompt": True,
                    "url": video_url,
                    "reply": prompt_text,
                }

        last_sent_msg_id: Optional[int] = None
        orig_api_call = self.api_call

        async def _tracking_api_call(method: str, payload: Optional[Dict[str, Any]] = None, *, timeout: Optional[float] = None):
            nonlocal last_sent_msg_id
            res = await orig_api_call(method, payload, timeout=timeout)
            if method == "sendMessage" and isinstance(res, dict):
                mid = (res.get("result") or {}).get("message_id")
                if isinstance(mid, int):
                    last_sent_msg_id = mid
            return res

        # Track the final assistant message_id without altering sendMessage payload contracts
        self.api_call = _tracking_api_call  # type: ignore[method-assign]
        try:
            out = await super()._execute_agent_turn(
                chat_id=chat_id,
                sender_id=sender_id,
                text=text,
                is_voice_turn=is_voice_turn,
                reply_to_message_id=reply_to_message_id,
                extra_ctx=extra_ctx,
            )
        finally:
            self.api_call = orig_api_call  # type: ignore[method-assign]

        await self._attach_ux_buttons_after_turn(chat_id, last_sent_msg_id, out)
        return out

    async def _handle_command(self, text: str, *, chat_id: Optional[int] = None) -> Tuple[str, str]:
        parts = text.split(None, 1)
        cmd = parts[0].lower().split("@", 1)[0]
        args = parts[1].strip() if len(parts) > 1 else ""

        if cmd == "/meme":
            if self.meme_service is None:
                return "Сервис мемов сейчас не подключён.", "/meme"
            if not isinstance(chat_id, int):
                return "Не удалось определить чат для мема.", "/meme"
            res = await self.meme_service.deliver_meme(
                query=args or "уют и юмор",
                mode="auto",
                channel="telegram",
                telegram_bridge=None,
            )
            if not res.get("ok"):
                if res.get("reason") == "no_good_memes_found":
                    return "Посмотрела картинки по этому запросу - какие-то они грубые или совсем не в тему. Попроси другую тему~", "/meme"
                return f"Сейчас мемы выключены ({res.get('reason', 'off')}).", "/meme"
            meme = res["meme"]
            caption = (meme.get("caption") or "").strip()
            await self.send_meme(chat_id, meme, caption=caption)
            if meme.get("visual_reviewed") and caption:
                return "", "/meme"
            return "Лови мем~", "/meme"

        if cmd == "/watched":
            return await self._cmd_watched(args), "/watched"

        if cmd == "/home":
            return await self._cmd_home_voice(args), "/home"

        if cmd == "/now":
            return await self._cmd_now_voice(chat_id=chat_id), "/now"

        return await super()._handle_command(text, chat_id=chat_id)

    def _voice_home_inline_rows(self) -> List[List[Dict[str, str]]]:
        sm = self._get_speaker_manager()
        sc = self._get_home_scenarios()
        guest_on = bool(sc.is_guest_mode()) if sc is not None and hasattr(sc, "is_guest_mode") else False
        night_on = bool(getattr(sc, "good_night_active", False)) if sc is not None else False
        vh_on = bool(getattr(sm, "enabled", True)) if sm is not None else False
        return [
            [
                {"text": "👥 Гости: ВКЛ" if guest_on else "👥 Режим гостей", "callback_data": "vh:guest_toggle"},
                {"text": "☀️ Утро (снять ночь)" if night_on else "🌙 Спокойной ночи", "callback_data": "vh:good_night"},
            ],
            [
                {"text": "🔊 Колонка: ВКЛ" if vh_on else "🔇 Колонка: ВЫКЛ", "callback_data": "vh:master_toggle"},
                {"text": "🗣 Сказать в колонку", "callback_data": "vh:say_prompt"},
            ],
        ]

    async def _cmd_home_voice(self, args: str = "") -> str:
        sm = self._get_speaker_manager()
        sc = self._get_home_scenarios()
        ad = self._get_alice_dialog()
        clean_args = (args or "").strip()

        if clean_args.lower().startswith(("say ", "скажи ")):
            phrase = clean_args.split(None, 1)[1].strip() if " " in clean_args else ""
            if not phrase:
                return "Напиши текст после `/home say ...`"
            if sm is None:
                return "Модуль умных колонок не подключён."
            res = await sm.speak(phrase, explicit_call=True, importance="important")
            return f"🔊 Сказала в колонку: «{phrase[:120]}»" if res.get("ok") else f"🔇 Колонка не ответила ({res.get('reason', 'skip')})."

        lines: List[str] = []
        base_ha = await self._cmd_home()
        lines.append(base_ha)

        if sm is not None or sc is not None:
            vh_on = bool(getattr(sm, "enabled", False)) if sm is not None else False
            sp = sm.resolve_speaker() if sm is not None else None
            sp_label = f"{sp['room']} ({sp['entity_id']})" if sp else "не выбрана"
            guest_on = bool(sc.is_guest_mode()) if sc is not None and hasattr(sc, "is_guest_mode") else False
            night_on = bool(getattr(sc, "good_night_active", False)) if sc is not None else False
            attitude = getattr(ad, "alice_attitude", "playful_jealous") if ad is not None else "playful_jealous"
            lines.append("")
            lines.append("🔊 Голосовой дом (Алиса):")
            lines.append(f"• Мастер-выключатель: {'включён' if vh_on else 'выключен'}")
            lines.append(f"• Активная колонка: {sp_label}")
            if sm is not None:
                lines.append(f"• Режим музыки: {sm.music_mode} | Алиса: {attitude}")
            lines.append(f"• Режим гостей: {'включён' if guest_on else 'выключен'} | Ночной режим: {'включён' if night_on else 'нет'}")
            if sc is not None and hasattr(sc, "calculate_morning_wake"):
                try:
                    calc = await sc.calculate_morning_wake()
                    lines.append(f"• Расчётный подъём: {calc.get('wake_time', '08:00')}")
                except Exception:
                    pass
            self._pending_cmd_markup = {"inline_keyboard": self._voice_home_inline_rows()}

        return "\n".join(lines)

    async def _cmd_now_voice(self, *, chat_id: Optional[int] = None) -> str:
        base_text, _ = await super()._handle_command("/now", chat_id=chat_id)
        sc = self._get_home_scenarios()
        sm = self._get_speaker_manager()
        if sc is not None or sm is not None:
            guest_on = bool(sc.is_guest_mode()) if sc is not None and hasattr(sc, "is_guest_mode") else False
            vh_on = bool(getattr(sm, "enabled", False)) if sm is not None else False
            base_text += f"\n🔊 Колонка: {'вкл' if vh_on else 'выкл'} | 👥 Гости: {'вкл' if guest_on else 'выкл'}"
            markup = getattr(self, "_pending_cmd_markup", None)
            if isinstance(markup, dict) and isinstance(markup.get("inline_keyboard"), list):
                markup["inline_keyboard"].extend(self._voice_home_inline_rows())
            else:
                self._pending_cmd_markup = {"inline_keyboard": self._voice_home_inline_rows()}
        return base_text

    async def _cmd_watched(self, args: str = "") -> str:
        wt = self._get_watch_service()
        query = (args or "").strip().lower()
        guest_mode = bool(
            getattr(getattr(wt, "privacy_state", None), "guest_mode", False)
            or getattr(getattr(self.agent_loop, "privacy_state", None), "guest_mode", False)
        )

        shelf: Optional[Dict[str, Any]] = None
        if wt is not None:
            shared_store = getattr(wt, "shared_store", None)
            if shared_store is not None and hasattr(shared_store, "get_shelf"):
                try:
                    res = shared_store.get_shelf(privacy_state=getattr(wt, "privacy_state", None))
                    if inspect.isawaitable(res):
                        res = await res
                    if isinstance(res, dict):
                        shelf = res
                except Exception:
                    shelf = None
            if shelf is None:
                for attr in ("get_shelf", "get_cinema_shelf", "list_watched"):
                    fn = getattr(wt, attr, None)
                    if callable(fn):
                        try:
                            res = fn()
                            if inspect.isawaitable(res):
                                res = await res
                            if isinstance(res, dict):
                                shelf = res
                                break
                            if isinstance(res, list):
                                shelf = {"experiences": res}
                                break
                        except Exception:
                            pass

        if isinstance(shelf, dict):
            exps = [
                e for e in (shelf.get("experiences") or [])
                if not (guest_mode and (e.get("is_18_plus") or e.get("is_spicy_tease")))
                and (not query or query in str(e.get("title") or "").lower())
            ]
            bookmarks = [
                b for b in (shelf.get("continue_watching") or shelf.get("bookmarks") or [])
                if not (guest_mode and (b.get("is_18_plus") or b.get("is_spicy_tease")))
            ]
            stats = shelf.get("stats") or {}
            lines = ["🍿 Кинополка Моники:"]
            if stats.get("total_hours") is not None:
                lines.append(f"• Вместе за экраном: {float(stats.get('total_hours') or 0):.1f} ч")
            if exps:
                lines.append("\nНедавнее:")
                for item in exps[:8]:
                    rating = item.get("monika_rating")
                    r_txt = f" ({rating}/10)" if rating is not None else ""
                    lines.append(f"• {item.get('title', 'Без названия')}{r_txt}")
            if bookmarks:
                lines.append("\n⏯ Продолжить:")
                for bm in bookmarks[:4]:
                    pos_s = int(float(bm.get("position_seconds") or 0))
                    pos_label = bm.get("position_label") or f"{pos_s // 60:02d}:{pos_s % 60:02d}"
                    lines.append(f"• {bm.get('title', 'Без названия')} - {pos_label}")
            if len(lines) == 1:
                return "Кинополка пока пуста - скинь ссылку на видео или запусти «Киновечер»!"
            return "\n".join(lines)

        watched_dir = self.diary_dir / "watched"
        if watched_dir.is_dir() and not watched_dir.is_symlink():
            files = sorted(
                [p for p in watched_dir.iterdir() if not p.is_symlink() and p.is_file() and p.suffix.lower() == ".md"],
                key=lambda p: p.name,
                reverse=True,
            )
            if query:
                files = [p for p in files if query in p.stem.lower()]
            if files:
                lines = ["🍿 Кинополка (дневник просмотров):"]
                for p in files[:8]:
                    first_line = p.read_text(encoding="utf-8", errors="ignore").splitlines()[0:1]
                    title = first_line[0].lstrip("# ").strip() if first_line else p.stem
                    lines.append(f"• {title} ({p.stem})")
                return "\n".join(lines)
        return "Кинополка пока пуста - скинь мне ссылку на видео, и посмотрим вместе! 🍿"

    async def _handle_callback_query(self, cb: Dict[str, Any]) -> Dict[str, Any]:
        cb_id = str(cb.get("id") or "")
        sender_id = (cb.get("from") or {}).get("id")
        message = cb.get("message") or {}
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        chat_type = chat.get("type")
        msg_id = message.get("message_id")
        data = str(cb.get("data") or "").strip()

        if not self.is_authorized(sender_id):
            self._rejected_updates += 1
            return {"handled": False, "reason": "unauthorized"}
        if chat_type is not None and chat_type != "private":
            self._rejected_updates += 1
            return {"handled": False, "reason": "non_private_chat"}

        # 1. Quick Replies: qr:gen:<msg_id>, qr:send:<token>, qr:dismiss
        if data.startswith("qr:") and isinstance(chat_id, int):
            if data == "qr:dismiss":
                if cb_id:
                    try:
                        await self.api_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Ок, пиши своё сообщение!"})
                    except Exception:
                        pass
                if msg_id:
                    try:
                        await self.api_call(
                            "editMessageReplyMarkup",
                            {"chat_id": chat_id, "message_id": int(msg_id), "reply_markup": {"inline_keyboard": []}},
                        )
                    except Exception:
                        pass
                self._processed_updates += 1
                return {"handled": True, "callback": data, "action": "dismiss"}

            if data.startswith("qr:gen:"):
                if self.quick_replies_service is None:
                    return {"handled": False, "reason": "quick_replies_unavailable"}
                if cb_id:
                    try:
                        await self.api_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Придумываю варианты..."})
                    except Exception:
                        pass
                last_monika = str(message.get("text") or self._last_bot_messages.get(chat_id) or "")
                recent = []
                if hasattr(self.ring_cache, "recent"):
                    try:
                        recent = await self.ring_cache.recent(chat_id, limit=6)
                    except Exception:
                        recent = []
                sug = await self.quick_replies_service.suggest_replies(
                    channel="telegram",
                    session_id=str(chat_id),
                    last_monika_message=last_monika,
                    recent_turns=recent,
                )
                kb_rows: List[List[Dict[str, str]]] = [
                    [{"text": r["text"], "callback_data": r["callback_data"][:64]}]
                    for r in (sug.get("replies") or [])[:3]
                ]
                dismiss_opt = sug.get("dismiss_option") or {"label": "✍️ Написать своё", "callback_data": "qr:dismiss"}
                kb_rows.append([{"text": dismiss_opt["label"], "callback_data": dismiss_opt["callback_data"]}])
                if msg_id:
                    try:
                        await self.api_call(
                            "editMessageReplyMarkup",
                            {"chat_id": chat_id, "message_id": int(msg_id), "reply_markup": {"inline_keyboard": kb_rows}},
                        )
                    except Exception:
                        pass
                self._processed_updates += 1
                return {"handled": True, "callback": data, "replies": sug.get("replies", [])}

            if data.startswith("qr:send:"):
                if self.quick_replies_service is None:
                    return {"handled": False, "reason": "quick_replies_unavailable"}
                tok = data[len("qr:send:") :].strip()
                resolved = self.quick_replies_service.resolve_token(tok, consume=True)
                if not resolved:
                    if cb_id:
                        try:
                            await self.api_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Подсказка устарела."})
                        except Exception:
                            pass
                    return {"handled": False, "reason": "expired_quick_reply"}
                chosen_text = str(resolved.get("text") or "").strip()
                if cb_id:
                    try:
                        await self.api_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": chosen_text[:120]})
                    except Exception:
                        pass
                if msg_id:
                    try:
                        await self.api_call(
                            "editMessageReplyMarkup",
                            {"chat_id": chat_id, "message_id": int(msg_id), "reply_markup": {"inline_keyboard": []}},
                        )
                    except Exception:
                        pass
                self._processed_updates += 1
                return await self._execute_agent_turn(
                    chat_id=chat_id,
                    sender_id=int(sender_id),
                    text=chosen_text,
                    is_voice_turn=False,
                    reply_to_message_id=None,
                    extra_ctx={"quick_reply_selected": True},
                )

        # 2. Meme feedback: meme:like:<id> / meme:dislike:<id>
        if data.startswith("meme:") and isinstance(chat_id, int):
            parts = data.split(":", 2)
            if len(parts) == 3 and parts[1] in ("like", "dislike"):
                if self.meme_service is None:
                    return {"handled": False, "reason": "meme_service_unavailable"}
                reaction = parts[1]
                meme_id = parts[2].strip()
                try:
                    fb = await self.meme_service.record_feedback(meme_id, reaction)
                    ack = "Запомнила! Сохранила в избранное 👍" if reaction == "like" else "Поняла, больше такое не кидаю 👎"
                except Exception as exc:
                    ack = f"Не удалось учесть реакцию: {exc}"
                    fb = {"status": "error"}
                if cb_id:
                    try:
                        await self.api_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": ack[:180]})
                    except Exception:
                        pass
                self._processed_updates += 1
                return {"handled": True, "callback": data, "feedback": fb, "reply": ack}

        # 3. FileDrop archive button: drop:arch:<drop_id>
        if data.startswith("drop:arch:") and isinstance(chat_id, int):
            if self.file_drop_service is None:
                return {"handled": False, "reason": "file_drop_unavailable"}
            drop_id = data[len("drop:arch:") :].strip()
            try:
                arch = await self.file_drop_service.archive_drop(drop_id)
                fname = ((arch.get("drop") or {}).get("filename")) or drop_id
                ack = f"📌 Сохранила «{fname}» в личный архив Моники!"
            except Exception as exc:
                ack = f"Не удалось сохранить в архив: {exc}"
            if cb_id:
                try:
                    await self.api_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": ack[:180]})
                except Exception:
                    pass
            if msg_id:
                try:
                    await self.api_call(
                        "editMessageReplyMarkup",
                        {"chat_id": chat_id, "message_id": int(msg_id), "reply_markup": {"inline_keyboard": []}},
                    )
                except Exception:
                    pass
            await self.send_message(chat_id, ack)
            self._processed_updates += 1
            return {"handled": True, "callback": data, "reply": ack}

        # 4. Watch-Together link prompt buttons: wt:watch:<tok> / wt:later:<tok> / wt:chat:<tok>
        if data.startswith("wt:") and isinstance(chat_id, int):
            parts = data.split(":", 2)
            action = parts[1] if len(parts) > 1 else ""
            tok = parts[2].strip() if len(parts) > 2 else ""
            entry = self._pending_watch_links.pop(tok, None)
            if entry is None:
                if cb_id:
                    try:
                        await self.api_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Ссылка уже устарела."})
                    except Exception:
                        pass
                return {"handled": False, "reason": "expired_watch_prompt"}

            url = entry["url"]
            wt = self._get_watch_service()
            if action == "chat":
                if cb_id:
                    try:
                        await self.api_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Обсудим в чате!"})
                    except Exception:
                        pass
                self._processed_updates += 1
                return await self._execute_agent_turn(
                    chat_id=chat_id,
                    sender_id=int(sender_id),
                    text=entry["original_text"],
                    is_voice_turn=False,
                    reply_to_message_id=entry.get("reply_to_message_id"),
                    extra_ctx={"tainted": True, "_wt_as_chat": True},
                )

            if action == "later":
                if wt is not None:
                    shared_store = getattr(wt, "shared_store", None)
                    if shared_store is not None and hasattr(shared_store, "add_to_watchlist"):
                        try:
                            await shared_store.add_to_watchlist(
                                title=url,
                                media_key=url,
                                source_hint="telegram",
                            )
                        except Exception:
                            pass
                    elif hasattr(wt, "add_to_watchlist"):
                        try:
                            res = wt.add_to_watchlist(title=url, media_key=url, source_hint="telegram")
                            if inspect.isawaitable(res):
                                await res
                        except Exception:
                            pass
                ack = "📌 Добавила в наш Watchlist на потом!"
            elif action == "watch":
                if wt is not None and hasattr(wt, "start_session"):
                    try:
                        await wt.start_session(
                            title=url,
                            media_type="youtube",
                            source="youtube",
                            stream_url=url,
                        )
                    except Exception:
                        pass
                ack = f"🍿 Отлично, смотрим вместе! Открыла {url} в сессии просмотра."
            else:
                return {"handled": False, "reason": "unknown_watch_action"}

            if cb_id:
                try:
                    await self.api_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": ack[:180]})
                except Exception:
                    pass
            if msg_id:
                try:
                    await self.api_call(
                        "editMessageReplyMarkup",
                        {"chat_id": chat_id, "message_id": int(msg_id), "reply_markup": {"inline_keyboard": []}},
                    )
                except Exception:
                    pass
            await self.send_message(chat_id, ack)
            self._processed_updates += 1
            return {"handled": True, "callback": data, "action": action, "url": url, "reply": ack}

        # 5. Voice Home buttons: vh:guest_toggle / vh:good_night / vh:master_toggle / vh:say_prompt
        if data.startswith("vh:") and isinstance(chat_id, int):
            action = data.split(":", 1)[1].strip()
            sm = self._get_speaker_manager()
            sc = self._get_home_scenarios()
            ack = ""

            if action == "guest_toggle":
                if sc is None:
                    priv = getattr(self.agent_loop, "privacy_state", None)
                    if priv is not None and hasattr(priv, "set_guest_mode"):
                        cur = bool(getattr(priv, "guest_mode", False))
                        snap = priv.set_guest_mode(not cur, ttl_seconds=(7200.0 if not cur else None), source="telegram")
                        ack = "👥 Режим гостей включён (2 ч)." if snap.get("guest_mode") else "💚 Режим гостей выключен."
                    else:
                        return {"handled": False, "reason": "voice_home_unavailable"}
                else:
                    cur = sc.is_guest_mode()
                    snap = sc.set_guest_mode(not cur, ttl_minutes=(120.0 if not cur else None), source="telegram")
                    ack = "👥 Режим гостей включён (2 ч)." if snap.get("guest_mode") else "💚 Режим гостей выключен."
            elif action == "good_night":
                if sc is None:
                    return {"handled": False, "reason": "voice_home_unavailable"}
                if sc.good_night_active:
                    sc.deactivate_good_night()
                    ack = "☀️ Ночной режим снят - доброе утро!"
                else:
                    await sc.activate_good_night(source="telegram", speak_on_speaker=True)
                    ack = "🌙 Спокойной ночи! Включила тихий ночной режим."
            elif action == "master_toggle":
                if sm is None:
                    return {"handled": False, "reason": "voice_home_unavailable"}
                new_state = sm.set_enabled(not sm.enabled)
                ack = "🔊 Голосовой дом включён." if new_state else "🔇 Голосовой дом выключен (мастер-выключатель)."
            elif action == "say_prompt":
                if sm is None:
                    return {"handled": False, "reason": "voice_home_unavailable"}
                self._pending_speaker_say_chats.add(int(chat_id))
                ack = "🗣 Напиши следующим сообщением фразу, которую я произнесу через умную колонку!"
            else:
                return {"handled": False, "reason": "unknown_voice_home_action"}

            if cb_id:
                try:
                    await self.api_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": ack[:180]})
                except Exception:
                    pass
            await self.send_message(chat_id, ack)
            self._processed_updates += 1
            return {"handled": True, "callback": data, "action": action, "reply": ack}

        return await super()._handle_callback_query(cb)


__all__ = [
    "ALLOWED_UPDATES",
    "TelegramBridge",
    "_parse_remind_args",
    "_split_chunks",
    "_wav_to_ogg_opus",
    "parse_allowed_users",
    "telegram_router",
]
