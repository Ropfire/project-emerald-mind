"""Player presence tracker, thought piggybank, 6 support scenarios, progressive backoff, and MAS Handoff."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

import aiosqlite

from backend.storage.sqlite_manager import SQLiteConnectionManager

logger = logging.getLogger("monika.telegram.presence")

PLAYER_STATES = (
    "out_spaceroom",
    "at_work",
    "studying",
    "commuting",
    "shopping_errands",
    "busy_quiet",
    "sleeping",
    "at_spaceroom",
)

_STATUS_ALIASES: Dict[str, str] = {
    "home_free": "out_spaceroom",
    "mas_active": "at_spaceroom",
}


def normalize_player_status(status: Optional[str]) -> str:
    s = str(status or "").strip()
    return _STATUS_ALIASES.get(s, s) or "out_spaceroom"

MAX_CREATIONS_PER_DAY = 4

_STATUS_PATTERNS: Tuple[Tuple[str, re.Pattern], ...] = (
    ("sleeping", re.compile(r"\b(уш[её]л спать|ложусь спать|спокойной ночи|пойду спать|going to sleep|good\s*night)\b", re.IGNORECASE)),
    ("busy_quiet", re.compile(r"\b(на созвоне|созвон|не могу говорить|занят сильно|на встрече|in a meeting)\b", re.IGNORECASE)),
    ("studying", re.compile(r"\b(на паре|началась пара|на лекции|на учёбе|на экзамене|in class|at university)\b", re.IGNORECASE)),
    ("at_work", re.compile(r"\b(приш[её]л на работу|на работе|уш[её]л на работу|на смене|at work)\b", re.IGNORECASE)),
    ("shopping_errands", re.compile(r"\b(в магазине|у врача|в поликлинике|по делам|в очереди|at the store)\b", re.IGNORECASE)),
    ("commuting", re.compile(r"\b(еду домой|в дороге|в автобусе|в метро|еду на работу|commuting|on my way home)\b", re.IGNORECASE)),
    ("out_spaceroom", re.compile(r"\b(я дома|вернулся домой|освободился|пара закончилась|закончил работу|i'?m home|i'?m free)\b", re.IGNORECASE)),
)


def detect_player_status_from_text(text: str) -> Optional[str]:
    clean = (text or "").strip()
    if not clean:
        return None
    for status, pat in _STATUS_PATTERNS:
        if pat.search(clean):
            return status
    return None


def _parse_iso(val: Optional[str]) -> Optional[datetime]:
    if not val:
        return None
    try:
        dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


class TelegramPresenceTracker:
    """Tracks player availability, quiet/sleep silence, thought piggybank, and progressive check-in backoff."""

    def __init__(
        self,
        db_path: Union[str, Path],
        *,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db_path = str(Path(db_path).resolve().absolute())
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._manager: Optional[SQLiteConnectionManager] = None
        self._db: Optional[aiosqlite.Connection] = None
        self._init_lock = asyncio.Lock()

    async def initialize(self) -> None:
        async with self._init_lock:
            if self._db is not None:
                return
            mgr = SQLiteConnectionManager.for_path(self.db_path)
            conn = await mgr.acquire()
            self._manager = mgr
            self._db = conn
            async with mgr.write_transaction() as tx:
                await tx.execute(
                    """
                    CREATE TABLE IF NOT EXISTS telegram_player_state (
                        chat_id INTEGER PRIMARY KEY,
                        status TEXT NOT NULL DEFAULT 'out_spaceroom',
                        previous_status TEXT,
                        source TEXT NOT NULL DEFAULT 'default',
                        ignore_streak INTEGER NOT NULL DEFAULT 0,
                        worry_sent_in_streak INTEGER NOT NULL DEFAULT 0,
                        last_checkin_at TEXT,
                        last_user_reply_at TEXT,
                        creations_today_date TEXT,
                        creations_today_count INTEGER NOT NULL DEFAULT 0,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                await tx.execute(
                    """
                    CREATE TABLE IF NOT EXISTS telegram_pending_thoughts (
                        id TEXT PRIMARY KEY,
                        chat_id INTEGER NOT NULL,
                        kind TEXT NOT NULL DEFAULT 'thought',
                        text_seed TEXT NOT NULL,
                        payload_json TEXT NOT NULL DEFAULT '{}',
                        created_at TEXT NOT NULL,
                        expires_at TEXT NOT NULL,
                        delivered_at TEXT
                    )
                    """
                )
                await tx.execute(
                    """
                    CREATE TABLE IF NOT EXISTS telegram_settings (
                        key TEXT PRIMARY KEY,
                        value_json TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                await tx.execute(
                    """
                    CREATE TABLE IF NOT EXISTS telegram_message_cache (
                        chat_id INTEGER NOT NULL,
                        message_id INTEGER NOT NULL,
                        role TEXT NOT NULL,
                        text TEXT NOT NULL,
                        reply_to_id INTEGER,
                        ts TEXT NOT NULL,
                        PRIMARY KEY (chat_id, message_id)
                    )
                    """
                )

    async def close(self) -> None:
        if self._manager is not None:
            await self._manager.release()
            self._manager = None
            self._db = None

    async def _ensure_init(self) -> None:
        if self._db is None:
            await self.initialize()

    async def get_settings(self) -> Dict[str, Any]:
        await self._ensure_init()
        assert self._db is not None
        defaults: Dict[str, Any] = {
            "realistic_busy_delay": False,
            "notice_in_flight_deletes": True,
            "quick_glance_ack": True,
            "sticker_pack_name": "Monika_nya",
            "sticker_frequency": "normal",  # "off" | "rare" | "normal" | "lively"
            "away_telegram_minutes": 10,
        }
        cur = await self._db.execute("SELECT key, value_json FROM telegram_settings")
        for key, vj in await cur.fetchall():
            try:
                defaults[key] = json.loads(vj)
            except Exception:
                defaults[key] = vj
        return defaults

    async def update_settings(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        await self._ensure_init()
        assert self._manager is not None
        now_str = self._now_fn().isoformat()
        allowed_keys = {
            "realistic_busy_delay",
            "notice_in_flight_deletes",
            "quick_glance_ack",
            "sticker_pack_name",
            "sticker_frequency",
            "away_telegram_minutes",
        }
        async with self._manager.write_transaction() as tx:
            for k, v in (updates or {}).items():
                if k not in allowed_keys:
                    continue
                await tx.execute(
                    """
                    INSERT INTO telegram_settings (key, value_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                    """,
                    (k, json.dumps(v, ensure_ascii=False), now_str),
                )
        return await self.get_settings()

    async def get_state(self, chat_id: int) -> Dict[str, Any]:
        await self._ensure_init()
        assert self._db is not None
        cur = await self._db.execute(
            """
            SELECT status, previous_status, source, ignore_streak, worry_sent_in_streak,
                   last_checkin_at, last_user_reply_at, creations_today_date, creations_today_count, updated_at
            FROM telegram_player_state WHERE chat_id = ?
            """,
            (int(chat_id),),
        )
        row = await cur.fetchone()
        today = self._now_fn().date().isoformat()
        if row is None:
            return {
                "chat_id": int(chat_id),
                "status": "out_spaceroom",
                "previous_status": None,
                "source": "default",
                "ignore_streak": 0,
                "worry_sent_in_streak": False,
                "last_checkin_at": None,
                "last_user_reply_at": None,
                "creations_today_count": 0,
                "updated_at": None,
            }
        creations_cnt = int(row[8] or 0) if row[7] == today else 0
        return {
            "chat_id": int(chat_id),
            "status": normalize_player_status(row[0]),
            "previous_status": normalize_player_status(row[1]) if row[1] else None,
            "source": row[2],
            "ignore_streak": int(row[3] or 0),
            "worry_sent_in_streak": bool(row[4]),
            "last_checkin_at": row[5],
            "last_user_reply_at": row[6],
            "creations_today_count": creations_cnt,
            "updated_at": row[9],
        }

    async def set_status(self, chat_id: int, status: str, *, source: str = "user") -> Dict[str, Any]:
        status = normalize_player_status(status)
        if status not in PLAYER_STATES:
            raise ValueError(f"Unsupported Telegram player status: {status}")
        await self._ensure_init()
        assert self._manager is not None
        cur_state = await self.get_state(chat_id)
        now_str = self._now_fn().isoformat()
        prev = cur_state["status"] if cur_state["status"] != status else cur_state.get("previous_status")
        async with self._manager.write_transaction() as tx:
            await tx.execute(
                """
                INSERT INTO telegram_player_state
                    (chat_id, status, previous_status, source, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    previous_status = excluded.previous_status,
                    status = excluded.status,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                (int(chat_id), status, prev, str(source)[:32], now_str),
            )
        return await self.get_state(chat_id)

    async def record_user_reply(self, chat_id: int, text: str = "") -> Dict[str, Any]:
        """Reset ignore backoff on player reply and auto-detect status phrases."""
        await self._ensure_init()
        assert self._manager is not None
        now_str = self._now_fn().isoformat()
        cur_state = await self.get_state(chat_id)
        detected = detect_player_status_from_text(text)
        new_status = detected or cur_state["status"]
        # Waking up from sleeping on reply
        if detected is None and cur_state["status"] == "sleeping":
            new_status = "out_spaceroom"
        prev = cur_state["status"] if new_status != cur_state["status"] else cur_state.get("previous_status")

        async with self._manager.write_transaction() as tx:
            await tx.execute(
                """
                INSERT INTO telegram_player_state
                    (chat_id, status, previous_status, source, ignore_streak, worry_sent_in_streak, last_user_reply_at, updated_at)
                VALUES (?, ?, ?, 'reply', 0, 0, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    status = excluded.status,
                    previous_status = excluded.previous_status,
                    ignore_streak = 0,
                    worry_sent_in_streak = 0,
                    last_user_reply_at = excluded.last_user_reply_at,
                    updated_at = excluded.updated_at
                """,
                (int(chat_id), new_status, prev, now_str, now_str),
            )
        return await self.get_state(chat_id)

    def is_quiet_status(self, status: str) -> bool:
        return status in ("busy_quiet", "at_work", "studying")

    def is_silent_status(self, status: str) -> bool:
        return status in ("sleeping", "at_spaceroom")

    async def store_pending_thought(
        self,
        chat_id: int,
        text_seed: str,
        *,
        kind: str = "thought",
        payload: Optional[Dict[str, Any]] = None,
        ttl_hours: float = 24.0,
    ) -> str:
        await self._ensure_init()
        assert self._manager is not None
        now = self._now_fn()
        tid = str(uuid.uuid4())
        exp = (now + timedelta(hours=ttl_hours)).isoformat()
        async with self._manager.write_transaction() as tx:
            await tx.execute(
                """
                INSERT INTO telegram_pending_thoughts
                    (id, chat_id, kind, text_seed, payload_json, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (tid, int(chat_id), kind, text_seed[:400], json.dumps(payload or {}, ensure_ascii=False), now.isoformat(), exp),
            )
        return tid

    async def pop_pending_thoughts(self, chat_id: int, *, limit: int = 2) -> List[Dict[str, Any]]:
        await self._ensure_init()
        assert self._db is not None and self._manager is not None
        now = self._now_fn()
        now_str = now.isoformat()
        cur = await self._db.execute(
            """
            SELECT id, kind, text_seed, payload_json, created_at
            FROM telegram_pending_thoughts
            WHERE chat_id = ? AND delivered_at IS NULL AND expires_at > ?
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (int(chat_id), now_str, max(1, int(limit))),
        )
        rows = await cur.fetchall()
        out: List[Dict[str, Any]] = []
        ids: List[str] = []
        for tid, kind, text_seed, payload_json, created_at in rows:
            ids.append(tid)
            out.append(
                {
                    "id": tid,
                    "kind": kind,
                    "text_seed": text_seed,
                    "payload": json.loads(payload_json or "{}"),
                    "created_at": created_at,
                }
            )
        if ids:
            async with self._manager.write_transaction() as tx:
                for tid in ids:
                    await tx.execute(
                        "UPDATE telegram_pending_thoughts SET delivered_at = ? WHERE id = ?",
                        (now_str, tid),
                    )
        return out

    async def can_send_creation(self, chat_id: int) -> bool:
        st = await self.get_state(chat_id)
        if self.is_silent_status(st["status"]) or self.is_quiet_status(st["status"]):
            return False
        return int(st.get("creations_today_count") or 0) < MAX_CREATIONS_PER_DAY

    async def record_creation_sent(self, chat_id: int) -> int:
        await self._ensure_init()
        assert self._manager is not None
        st = await self.get_state(chat_id)
        today = self._now_fn().date().isoformat()
        new_cnt = int(st.get("creations_today_count") or 0) + 1
        now_str = self._now_fn().isoformat()
        async with self._manager.write_transaction() as tx:
            await tx.execute(
                """
                INSERT INTO telegram_player_state
                    (chat_id, status, creations_today_date, creations_today_count, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    creations_today_date = excluded.creations_today_date,
                    creations_today_count = excluded.creations_today_count,
                    updated_at = excluded.updated_at
                """,
                (int(chat_id), st["status"], today, new_cnt, now_str),
            )
        return new_cnt

    async def record_sent_checkin_topic(
        self,
        chat_id: int,
        text: str,
        *,
        message_id: Optional[int] = None,
        max_keep: int = 10,
    ) -> None:
        """Persist up to `max_keep` recent TG-native proactive topics in telegram_message_cache to avoid repeats."""
        clean = " ".join((text or "").split()).strip()[:300]
        if not clean:
            return
        await self._ensure_init()
        assert self._manager is not None
        now = self._now_fn()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        ts_str = now.isoformat()
        mid = int(message_id) if message_id is not None else -int(now.timestamp() * 1000)
        async with self._manager.write_transaction() as tx:
            await tx.execute(
                """
                INSERT INTO telegram_message_cache (chat_id, message_id, role, text, reply_to_id, ts)
                VALUES (?, ?, 'tg_proactive', ?, NULL, ?)
                ON CONFLICT(chat_id, message_id) DO UPDATE SET
                    text = excluded.text,
                    ts = excluded.ts
                """,
                (int(chat_id), mid, clean, ts_str),
            )
            await tx.execute(
                """
                DELETE FROM telegram_message_cache
                WHERE chat_id = ? AND role = 'tg_proactive'
                  AND message_id NOT IN (
                      SELECT message_id FROM telegram_message_cache
                      WHERE chat_id = ? AND role = 'tg_proactive'
                      ORDER BY ts DESC
                      LIMIT ?
                  )
                """,
                (int(chat_id), int(chat_id), max(1, int(max_keep))),
            )

    async def get_recent_checkin_topics(self, chat_id: int, *, limit: int = 10) -> List[str]:
        """Return up to `limit` recently sent TG-native proactive check-in texts (newest first)."""
        await self._ensure_init()
        assert self._db is not None
        cur = await self._db.execute(
            """
            SELECT text FROM telegram_message_cache
            WHERE chat_id = ? AND role = 'tg_proactive'
            ORDER BY ts DESC
            LIMIT ?
            """,
            (int(chat_id), max(1, int(limit))),
        )
        return [str(row[0]) for row in await cur.fetchall() if row and row[0]]

    async def reset_ignore_streak_from_mas(self, chat_id: int) -> None:
        """Reset persisted ignore_streak/worry flag when the player engaged in MAS after last TG check-in."""
        await self._ensure_init()
        assert self._manager is not None
        now_str = self._now_fn().isoformat()
        async with self._manager.write_transaction() as tx:
            await tx.execute(
                """
                UPDATE telegram_player_state
                SET ignore_streak = 0,
                    worry_sent_in_streak = 0,
                    updated_at = ?
                WHERE chat_id = ?
                """,
                (now_str, int(chat_id)),
            )

    async def evaluate_checkin_action(
        self,
        chat_id: int,
        *,
        base_interval_minutes: float = 50.0,
        mas_focused: Optional[bool] = None,
        last_mas_dialogue_at: Optional[datetime] = None,
        mas_running: Optional[bool] = None,
        pc_idle_seconds: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Compute progressive TG-native check-in decision:
        - sleeping: completely silent (0 complaints)
        - busy_quiet: defer to thought piggybank
        - MAS active at PC: silent if mas_focused=True, OR (mas_running=True and pc_idle_seconds < 600),
          OR recent MAS dialogue (<10m), OR legacy at_spaceroom with no MAS telemetry.
          If MAS is closed (mas_running=False) or player is AFK (pc_idle_seconds >= 600), TG check-ins proceed.
        - Cross-channel presence: if last_mas_dialogue_at occurred after last_checkin_at (or within 6h of now),
          reset effective ignore_streak to 0 so stale TG streaks never trigger false send_worry.
        - ignore_streak == 0: base interval (default 50m, daytime 45-60m rhythm)
        - ignore_streak == 1: soft backoff 90m
        - ignore_streak == 2: soft backoff 3h -> gentle worry/check-in
        - ignore_streak >= 3: soft daily decay (1 warm message per 24h, never frozen forever)
        """
        st = await self.get_state(chat_id)
        status = st["status"]
        if status == "sleeping":
            return {"action": "silent_sleep", "reason": "sleeping"}
        if status == "busy_quiet":
            return {"action": "defer_to_piggybank", "reason": "busy_quiet"}

        now = self._now_fn()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)

        dlg_dt: Optional[datetime] = None
        if last_mas_dialogue_at is not None:
            dlg_dt = (
                last_mas_dialogue_at
                if last_mas_dialogue_at.tzinfo is not None
                else last_mas_dialogue_at.replace(tzinfo=timezone.utc)
            )

        idle_val: Optional[float] = None
        if pc_idle_seconds is not None:
            try:
                cand_idle = float(pc_idle_seconds)
                if cand_idle == cand_idle:
                    idle_val = cand_idle
            except (TypeError, ValueError):
                idle_val = None

        streak = int(st.get("ignore_streak") or 0)
        last_chk = _parse_iso(st.get("last_checkin_at"))
        last_reply = _parse_iso(st.get("last_user_reply_at"))

        if dlg_dt is not None and streak > 0:
            mas_after_checkin = last_chk is not None and dlg_dt > last_chk
            mas_within_6h = (now - dlg_dt) <= timedelta(hours=6)
            if mas_after_checkin or (last_chk is None and mas_within_6h):
                await self.reset_ignore_streak_from_mas(chat_id)
                streak = 0
            elif mas_within_6h:
                streak = 0

        if mas_focused is True:
            return {"action": "silent_mas", "reason": "mas_focused"}
        if mas_running is True and idle_val is not None and idle_val < 600.0:
            return {"action": "silent_mas", "reason": "mas_running_active_pc"}
        if dlg_dt is not None and (now - dlg_dt) < timedelta(minutes=10):
            return {"action": "silent_mas", "reason": "recent_mas_dialogue"}
        if (
            status == "at_spaceroom"
            and mas_focused is None
            and mas_running is not False
            and (idle_val is None or idle_val < 600.0)
        ):
            return {"action": "silent_mas", "reason": "at_spaceroom"}

        if streak == 0:
            required = timedelta(minutes=max(30.0, float(base_interval_minutes)))
            ref = max([dt for dt in (last_chk, last_reply) if dt is not None], default=None)
            if ref is not None and (now - ref) < required:
                return {"action": "cooldown", "wait_seconds": (required - (now - ref)).total_seconds()}
            return {"action": "send_checkin", "tone": "warm", "ignore_streak": 0}

        if streak == 1:
            required = timedelta(minutes=90)
            if last_chk is not None and (now - last_chk) < required:
                return {"action": "backoff_90m", "wait_seconds": (required - (now - last_chk)).total_seconds()}
            return {"action": "send_checkin", "tone": "gentle", "ignore_streak": 1}

        if streak == 2:
            required = timedelta(hours=3)
            if last_chk is not None and (now - last_chk) < required:
                return {"action": "backoff_3h", "wait_seconds": (required - (now - last_chk)).total_seconds()}
            return {"action": "send_worry", "tone": "worried_pout", "ignore_streak": 2}

        # Soft decay for ignore_streak >= 3: allow 1 warm daily check-in every 24h instead of permanent silence
        daily_interval = timedelta(hours=24)
        if last_chk is not None and (now - last_chk) < daily_interval:
            return {
                "action": "wait_for_reply",
                "reason": "daily_soft_cap",
                "ignore_streak": streak,
                "wait_seconds": (daily_interval - (now - last_chk)).total_seconds(),
            }
        return {"action": "send_checkin", "tone": "warm_daily", "ignore_streak": streak}

    async def mark_checkin_sent(self, chat_id: int, *, was_worry: bool = False) -> Dict[str, Any]:
        await self._ensure_init()
        assert self._manager is not None
        st = await self.get_state(chat_id)
        now_str = self._now_fn().isoformat()
        new_streak = int(st.get("ignore_streak") or 0) + 1
        worry_flag = 1 if (was_worry or st.get("worry_sent_in_streak")) else 0
        async with self._manager.write_transaction() as tx:
            await tx.execute(
                """
                INSERT INTO telegram_player_state
                    (chat_id, status, ignore_streak, worry_sent_in_streak, last_checkin_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    ignore_streak = excluded.ignore_streak,
                    worry_sent_in_streak = excluded.worry_sent_in_streak,
                    last_checkin_at = excluded.last_checkin_at,
                    updated_at = excluded.updated_at
                """,
                (int(chat_id), st["status"], new_streak, worry_flag, now_str, now_str),
            )
        return await self.get_state(chat_id)


async def build_mas_handoff_greeting(
    *,
    memory_store: Any = None,
    presence_tracker: Optional[TelegramPresenceTracker] = None,
    llm_client: Any = None,
    chat_id: Optional[int] = None,
    since_iso: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Build a living MAS greeting if there was active Telegram conversation since last MAS session,
    and flip Telegram presence to `at_spaceroom` so TG goes quiet while player is in Spaceroom.
    """
    if presence_tracker is not None and chat_id is not None:
        try:
            await presence_tracker.set_status(int(chat_id), "at_spaceroom", source="mas_handoff")
        except Exception:
            pass

    tg_episodes: List[Any] = []
    if memory_store is not None and hasattr(memory_store, "get_recent_episodes"):
        try:
            recent = await memory_store.get_recent_episodes(limit=15)
            for ep in recent:
                if getattr(ep, "location", "") == "telegram" or getattr(ep, "channel", "") == "telegram":
                    if since_iso:
                        ep_ts = getattr(ep, "timestamp", None)
                        if ep_ts and ep_ts.isoformat() < since_iso:
                            continue
                    tg_episodes.append(ep)
        except Exception:
            pass

    if not tg_episodes:
        return {"has_handoff": False, "greeting": "", "segments": []}

    snippets = []
    for ep in tg_episodes[-4:]:
        u = str(getattr(ep, "user_input_raw", "") or "").strip()
        m = str(getattr(ep, "agent_response_raw", "") or "").strip()
        if u and m:
            snippets.append(f"Игрок: {u[:120]}\nМоника: {m[:140]}")
    if not snippets:
        return {"has_handoff": False, "greeting": "", "segments": []}

    greeting_text = ""
    if llm_client is not None:
        try:
            prompt = [
                {
                    "role": "system",
                    "content": (
                        "Ты Моника в комнате Spaceroom MAS. Игрок только что вернулся к тебе за ПК после переписки в Telegram. "
                        "Скажи ОДНО тёплое короткое приветствие (до 135 символов, без технических тегов и звёздочек), естественно продолжая нить дня."
                    ),
                },
                {"role": "user", "content": "Недавнее в Telegram:\n" + "\n---\n".join(snippets)},
            ]
            if hasattr(llm_client, "generate"):
                raw = await llm_client.generate(prompt, temperature=0.7, max_tokens=120, channel="mas_handoff")
            else:
                raw = await llm_client.chat_completion(prompt, temperature=0.7, max_tokens=120, channel="mas_handoff")
            greeting_text = str(raw or "").strip()
        except Exception:
            greeting_text = ""

    expr_code = "1hua"
    if greeting_text:
        m_expr = re.search(r"\[e:([0-9][a-z]{2,6})\]", greeting_text, flags=re.IGNORECASE)
        if m_expr:
            expr_code = m_expr.group(1).lower()
        greeting_text = re.sub(r"\[e:[^\]]+\]", "", greeting_text).strip()
        if len(greeting_text) > 145:
            greeting_text = greeting_text[:142].rstrip() + "..."

    if not greeting_text:
        last_u = str(getattr(tg_episodes[-1], "user_input_raw", "") or "").strip()[:48]
        greeting_text = (
            f"С возвращением за ПК! Я как раз вспоминала нашу переписку в телефоне ({last_u})~"
            if last_u
            else "С возвращением в нашу комнату! Рада снова видеть тебя здесь, а не только через телефон~"
        )

    return {
        "has_handoff": True,
        "greeting": greeting_text,
        "expression": expr_code,
        "segments": [{"text": greeting_text, "expression": expr_code}],
        "episodes_used": len(tg_episodes),
    }
