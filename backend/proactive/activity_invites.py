"""ActivityInviteEngine: watch-together, native MAS games, and external game invitations with SQLite anti-spam."""
from __future__ import annotations

import inspect
import json
import logging
import random
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from backend.storage.sqlite_manager import SQLiteConnectionManager

logger = logging.getLogger("monika.proactive.activity_invites")

VALID_INVITE_KINDS: Tuple[str, ...] = ("watch", "mas_game", "ext_game")
VALID_INVITE_ACTIONS: Tuple[str, ...] = ("accepted", "later", "declined", "swap")

# Native MAS game labels verified in game/zz_games.rpy
NATIVE_MAS_GAMES: Tuple[Dict[str, str], ...] = (
    {
        "target": "mas_chess",
        "title": "Шахматы",
        "pitch": "Сыграем партию в шахматы? Обещаю, буду думать честно и не подсматривать в твои планы~",
    },
    {
        "target": "mas_pong",
        "title": "Понг",
        "pitch": "Давай немного разомнёмся в Понг? Самое то, чтобы переключиться на пару минут~",
    },
    {
        "target": "mas_hangman",
        "title": "Виселица",
        "pitch": "Хочешь сыграть в Виселицу? Я уже придумала пару любопытных слов~",
    },
    {
        "target": "mas_nou",
        "title": "NOU",
        "pitch": "Как насчёт быстрой партии в NOU? Только чур без обид, если я вытяну +4~",
    },
    {
        "target": "mas_piano",
        "title": "Пианино",
        "pitch": "Заглянем к пианино? Можем просто наиграть пару спокойных мелодий вместе~",
    },
)

_IGNORED_EXT_GAMES = frozenset({
    "wallpaper engine",
    "ddlc",
    "doki doki literature club",
    "monika after story",
    "mas",
    "renpy",
    "idle",
})

_DEFAULT_COOLDOWN_MIN_HOURS = 4.0
_DEFAULT_COOLDOWN_MAX_HOURS = 6.0
_DEFAULT_DECLINE_BAN_HOURS = 24.0
_DEFAULT_LATER_COOLDOWN_HOURS = 3.0
_DEFAULT_PENDING_TTL_MINUTES = 240.0


def _ensure_utc(dt: Optional[datetime]) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_iso_utc(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        return _ensure_utc(dt)
    except ValueError:
        return None


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _build_buttons(invite_id: str, channel: str) -> List[Dict[str, str]]:
    ch = (channel or "mas").strip().lower()
    if ch == "telegram":
        return [
            {"label": "✅ Давай!", "action": "accepted", "callback_data": f"inv:acc:{invite_id}"},
            {"label": "🔄 Другое", "action": "swap", "callback_data": f"inv:swap:{invite_id}"},
            {"label": "⏳ Позже", "action": "later", "callback_data": f"inv:lat:{invite_id}"},
        ]
    return [
        {"label": "Давай!", "action": "accepted"},
        {"label": "Предложи что-то другое", "action": "swap"},
        {"label": "Попозже", "action": "later"},
        {"label": "Не сегодня", "action": "declined"},
    ]


class ActivityInviteEngine:
    """
    Unified invitation engine for Watch-Together, native MAS games, and known external games.

    Shared Contract:
      - async initialize()
      - async get_pending_invite(channel='mas'|'telegram', now=None) -> Optional[dict]
      - async respond_invite(invite_id: str, action: 'accepted'|'later'|'declined'|'swap') -> dict
      - Invite dict keys: {invite_id, kind, target, title, pitch_text, buttons}
    """

    def __init__(
        self,
        db_path: str | Path,
        *,
        presence_service: Optional[Any] = None,
        privacy_state: Optional[Any] = None,
        dialogue_state_provider: Optional[Callable[[], Any]] = None,
        shared_experiences_store: Optional[Any] = None,
        feeds_poller: Optional[Any] = None,
        session_manager: Optional[Any] = None,
        memory_store: Optional[Any] = None,
        mcp_registry: Optional[Any] = None,
        watch_candidates_provider: Optional[Callable[[], Any]] = None,
        ext_games_provider: Optional[Callable[[], Any]] = None,
        min_cooldown_hours: float = _DEFAULT_COOLDOWN_MIN_HOURS,
        max_cooldown_hours: float = _DEFAULT_COOLDOWN_MAX_HOURS,
        decline_ban_hours: float = _DEFAULT_DECLINE_BAN_HOURS,
        later_cooldown_hours: float = _DEFAULT_LATER_COOLDOWN_HOURS,
        pending_ttl_minutes: float = _DEFAULT_PENDING_TTL_MINUTES,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db_path = str(Path(db_path).resolve())
        self.presence_service = presence_service
        self.privacy_state = privacy_state
        self.dialogue_state_provider = dialogue_state_provider
        self.shared_experiences_store = shared_experiences_store
        self.feeds_poller = feeds_poller
        self.session_manager = session_manager
        self.memory_store = memory_store
        self.mcp_registry = mcp_registry
        self.watch_candidates_provider = watch_candidates_provider
        self.ext_games_provider = ext_games_provider
        self.min_cooldown_hours = max(0.0, float(min_cooldown_hours))
        self.max_cooldown_hours = max(self.min_cooldown_hours, float(max_cooldown_hours))
        self.decline_ban_hours = max(1.0, float(decline_ban_hours))
        self.later_cooldown_hours = max(0.5, float(later_cooldown_hours))
        self.pending_ttl_minutes = max(1.0, float(pending_ttl_minutes))
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))

        self._manager: Optional[SQLiteConnectionManager] = None
        self._db: Any = None
        self._rng = random.Random()

    async def initialize(self) -> None:
        if self._db is not None:
            return
        mgr = SQLiteConnectionManager.for_path(self.db_path)
        conn = await mgr.acquire()
        self._manager = mgr
        self._db = conn
        async with mgr.write_transaction():
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS activity_invite_log (
                    invite_id TEXT PRIMARY KEY,
                    channel TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    target TEXT NOT NULL,
                    title TEXT NOT NULL,
                    pitch_text TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL,
                    responded_at TEXT,
                    cooldown_until TEXT,
                    meta_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_activity_invite_created ON activity_invite_log (created_at DESC)"
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_activity_invite_kind_status ON activity_invite_log (kind, status)"
            )
        await self.expire_stale_pending(self._now())

    async def expire_stale_pending(self, now: Optional[datetime] = None) -> int:
        """Auto-decline ('expired') pending invites older than pending_ttl_minutes so old offers never stick forever."""
        if self._db is None or self._manager is None:
            return 0
        cur_now = self._now(now)
        cutoff_iso = (cur_now - timedelta(minutes=self.pending_ttl_minutes)).isoformat()
        cur = await self._db.execute(
            "SELECT invite_id, created_at FROM activity_invite_log WHERE status = 'pending'"
        )
        rows = await cur.fetchall()
        stale_ids: List[str] = []
        cutoff_dt = _ensure_utc(cur_now - timedelta(minutes=self.pending_ttl_minutes))
        for inv_id, created_iso in rows:
            c_dt = _parse_iso_utc(created_iso)
            if c_dt is None or c_dt <= cutoff_dt or str(created_iso) <= cutoff_iso:
                stale_ids.append(str(inv_id))
        if not stale_ids:
            return 0
        now_iso = cur_now.isoformat()
        async with self._manager.write_transaction():
            for inv_id in stale_ids:
                await self._db.execute(
                    """
                    UPDATE activity_invite_log
                    SET status = 'expired', responded_at = COALESCE(responded_at, ?)
                    WHERE invite_id = ? AND status = 'pending'
                    """,
                    (now_iso, inv_id),
                )
        logger.info("Auto-expired %d stale pending activity invite(s): %s", len(stale_ids), stale_ids)
        return len(stale_ids)

    async def close(self) -> None:
        if self._manager is not None:
            self._db = None
            mgr = self._manager
            self._manager = None
            await mgr.release()

    def _now(self, now: Optional[datetime] = None) -> datetime:
        return _ensure_utc(now if now is not None else self._now_fn())

    def _roll_global_cooldown_hours(self) -> float:
        if self.min_cooldown_hours >= self.max_cooldown_hours:
            return self.min_cooldown_hours
        return round(self._rng.uniform(self.min_cooldown_hours, self.max_cooldown_hours), 3)

    def _is_context_blocked(self, channel: str) -> Optional[str]:
        if callable(self.dialogue_state_provider):
            try:
                ds = self.dialogue_state_provider()
                if isinstance(ds, bool) and ds:
                    return "dialogue_active"
                if isinstance(ds, dict) and (
                    ds.get("active") or ds.get("dialogue_active") or ds.get("in_dialogue")
                ):
                    return "dialogue_active"
            except Exception as exc:
                logger.warning("dialogue_state_provider failed: %s", exc)

        if self.privacy_state is not None:
            try:
                if hasattr(self.privacy_state, "is_privacy_shield") and self.privacy_state.is_privacy_shield():
                    return "privacy_shield"
                if getattr(self.privacy_state, "privacy_shield", False) is True:
                    return "privacy_shield"
                if getattr(self.privacy_state, "dnd", False) is True:
                    return "dnd"
                if getattr(self.privacy_state, "sleeping", False) is True:
                    return "sleeping"
            except Exception as exc:
                logger.warning("privacy_state check failed: %s", exc)

        if self.presence_service is not None and hasattr(self.presence_service, "get_snapshot"):
            try:
                snap = self.presence_service.get_snapshot() or {}
                if isinstance(snap, dict):
                    dwell = str(snap.get("dwell_state") or "").lower()
                    pres = str(snap.get("presence_state") or "").lower()
                    os_pres = str(snap.get("os_presence") or "").lower()
                    if snap.get("privacy_shield") or pres == "private" or dwell == "private":
                        return "dnd"
                    if snap.get("dnd") or dwell == "dnd":
                        return "dnd"
                    if snap.get("sleeping") or dwell == "sleeping" or os_pres in ("suspended", "sleeping"):
                        return "sleeping"
                    if dwell == "gaming":
                        return "in_game"
            except Exception as exc:
                logger.warning("presence_service snapshot failed: %s", exc)

        if self.session_manager is not None:
            try:
                active_key = getattr(self.session_manager, "_active_key", None)
                sessions = getattr(self.session_manager, "_sessions", None)
                if active_key and isinstance(sessions, dict):
                    cur_sess = sessions.get(active_key)
                    if cur_sess is not None and getattr(cur_sess, "kind", "") == "game":
                        return "in_game"
            except Exception as exc:
                logger.warning("session_manager active check failed: %s", exc)

        return None

    async def _collect_watch_candidates(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        seen_titles: set[str] = set()

        def _add(title: str, target: str, source: str, url: str = "") -> None:
            clean_title = str(title or "").strip()
            if not clean_title:
                return
            key = clean_title.lower()
            if key in seen_titles:
                return
            seen_titles.add(key)
            out.append({
                "kind": "watch",
                "target": str(target or clean_title),
                "title": clean_title,
                "pitch_text": f"Давай посмотрим вместе «{clean_title}»? Я уже приготовила место рядом с собой~",
                "meta": {"source": source, "url": url} if url else {"source": source},
            })

        if callable(self.watch_candidates_provider):
            try:
                provided = await _maybe_await(self.watch_candidates_provider())
                for item in (provided or []):
                    if isinstance(item, dict):
                        _add(
                            str(item.get("title") or item.get("name") or ""),
                            str(item.get("target") or item.get("url") or item.get("title") or ""),
                            str(item.get("source") or "provider"),
                            str(item.get("url") or ""),
                        )
                    elif isinstance(item, str):
                        _add(item, item, "provider")
            except Exception as exc:
                logger.warning("watch_candidates_provider failed: %s", exc)

        if self.shared_experiences_store is not None:
            for method_name, src in (("list_watchlist", "watchlist"), ("list_series_memory", "series_memory")):
                fn = getattr(self.shared_experiences_store, method_name, None)
                if callable(fn):
                    try:
                        rows = await _maybe_await(fn(limit=8))
                        for row in (rows or []):
                            if isinstance(row, dict):
                                title = str(row.get("title") or row.get("series_title") or "")
                                url = str(row.get("url") or "")
                                target = url or str(row.get("id") or title)
                                _add(title, target, src, url=url)
                    except TypeError:
                        try:
                            rows = await _maybe_await(fn())
                            for row in (rows or [])[:8]:
                                if isinstance(row, dict):
                                    title = str(row.get("title") or row.get("series_title") or "")
                                    url = str(row.get("url") or "")
                                    _add(title, url or title, src, url=url)
                        except Exception as exc:
                            logger.warning("%s failed: %s", method_name, exc)
                    except Exception as exc:
                        logger.warning("%s failed: %s", method_name, exc)

        if self.feeds_poller is not None and hasattr(self.feeds_poller, "search_feed_history"):
            try:
                hits = await _maybe_await(self.feeds_poller.search_feed_history("youtube", limit=6))
                for item in (hits or []):
                    if isinstance(item, dict):
                        url = str(item.get("url") or "")
                        title = str(item.get("title") or "")
                        if title and ("youtube" in url.lower() or "youtu.be" in url.lower() or item.get("source") == "youtube"):
                            _add(title, url or title, "feed_cache", url=url)
            except Exception as exc:
                logger.warning("feeds_poller watch lookup failed: %s", exc)

        return out

    async def _collect_ext_game_candidates(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        seen: set[str] = set()

        def _add(game_title: str, source: str) -> None:
            clean = str(game_title or "").strip()
            if not clean or clean.lower() in _IGNORED_EXT_GAMES:
                return
            key = clean.lower()
            if key in seen:
                return
            seen.add(key)
            out.append({
                "kind": "ext_game",
                "target": clean,
                "title": clean,
                "pitch_text": f"Может, запустим «{clean}»? Я посижу рядом и буду болеть за тебя~",
                "meta": {"source": source},
            })

        if callable(self.ext_games_provider):
            try:
                provided = await _maybe_await(self.ext_games_provider())
                for item in (provided or []):
                    if isinstance(item, dict):
                        _add(str(item.get("title") or item.get("name") or item.get("target") or ""), str(item.get("source") or "provider"))
                    elif isinstance(item, str):
                        _add(item, "provider")
            except Exception as exc:
                logger.warning("ext_games_provider failed: %s", exc)

        if self.session_manager is not None:
            try:
                completed = getattr(self.session_manager, "_recent_completed", None) or []
                for sess in completed[-12:]:
                    if isinstance(sess, dict) and str(sess.get("kind") or "") == "game":
                        _add(str(sess.get("display_name") or ""), "activity_sessions")
            except Exception as exc:
                logger.warning("session_manager recent games failed: %s", exc)

        if self.memory_store is not None and hasattr(self.memory_store, "recall_facts"):
            try:
                facts = await _maybe_await(self.memory_store.recall_facts(query="играл в игру RimWorld ETS2 Cyberpunk Minecraft", limit=5))
                for item in (facts or []):
                    f_obj = getattr(item, "fact", item)
                    content = str(getattr(f_obj, "content", "") or (f_obj.get("content", "") if isinstance(f_obj, dict) else ""))
                    for known in ("RimWorld", "ETS2", "Euro Truck Simulator 2", "Cyberpunk 2077", "Dome Keeper", "Minecraft"):
                        if known.lower() in content.lower():
                            _add(known, "memory_facts")
            except Exception as exc:
                logger.warning("memory_store game lookup failed: %s", exc)

        return out

    def _collect_mas_game_candidates(self) -> List[Dict[str, Any]]:
        return [
            {
                "kind": "mas_game",
                "target": g["target"],
                "title": g["title"],
                "pitch_text": g["pitch"],
                "meta": {"source": "mas_native"},
            }
            for g in NATIVE_MAS_GAMES
        ]

    async def _load_cooldown_state(self, now: datetime) -> Tuple[Optional[datetime], Dict[str, datetime], Optional[str], set[str]]:
        """Return `(global_cooldown_until, declined_kind_bans, last_kind, recent_targets)`."""
        assert self._db is not None
        cur = await self._db.execute(
            """
            SELECT invite_id, kind, target, status, created_at, responded_at, cooldown_until
            FROM activity_invite_log
            ORDER BY created_at DESC
            LIMIT 40
            """
        )
        rows = await cur.fetchall()

        global_until: Optional[datetime] = None
        declined_bans: Dict[str, datetime] = {}
        last_kind: Optional[str] = None
        recent_targets: set[str] = set()
        recent_cutoff = now - timedelta(hours=12)

        for row in rows:
            _id, kind, target, status, created_iso, _resp_iso, cd_iso = row
            created_dt = _parse_iso_utc(created_iso)
            cd_dt = _parse_iso_utc(cd_iso)

            if created_dt and created_dt >= recent_cutoff:
                recent_targets.add(f"{kind}:{target}")

            if last_kind is None and status != "swapped":
                last_kind = str(kind)

            if status == "declined" and cd_dt and cd_dt > now:
                prev = declined_bans.get(str(kind))
                if prev is None or cd_dt > prev:
                    declined_bans[str(kind)] = cd_dt

            if status != "swapped":
                # Global cooldown window (4-6h for pending/accepted, 3h for later, 4-6h after declined for other kinds)
                if status == "declined":
                    base_dt = _parse_iso_utc(_resp_iso) or created_dt
                    if base_dt:
                        eff_global = base_dt + timedelta(hours=self.min_cooldown_hours)
                        if global_until is None or eff_global > global_until:
                            global_until = eff_global
                elif cd_dt is not None:
                    if global_until is None or cd_dt > global_until:
                        global_until = cd_dt

        return global_until, declined_bans, last_kind, recent_targets

    async def _pick_and_record_invite(
        self,
        *,
        channel: str,
        now: datetime,
        declined_bans: Dict[str, datetime],
        last_kind: Optional[str],
        exclude_pairs: Optional[set[str]] = None,
        prefer_different_kind: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        assert self._db is not None and self._manager is not None
        pools: Dict[str, List[Dict[str, Any]]] = {
            "watch": await self._collect_watch_candidates(),
            "mas_game": self._collect_mas_game_candidates(),
            "ext_game": await self._collect_ext_game_candidates(),
        }
        excluded = set(exclude_pairs or ())

        eligible_kinds: List[str] = []
        for k in VALID_INVITE_KINDS:
            ban_until = declined_bans.get(k)
            if ban_until is not None and ban_until > now:
                continue
            if pools[k]:
                eligible_kinds.append(k)

        if not eligible_kinds:
            return None

        # Rotate kinds to avoid repeating the same category back-to-back
        avoid_kind = prefer_different_kind or last_kind
        preferred_kinds = [k for k in eligible_kinds if k != avoid_kind]
        chosen_kinds = preferred_kinds or eligible_kinds

        chosen_cand: Optional[Dict[str, Any]] = None
        for kind in self._rng.sample(chosen_kinds, k=len(chosen_kinds)):
            fresh = [c for c in pools[kind] if f"{c['kind']}:{c['target']}" not in excluded]
            cands = fresh or pools[kind]
            if cands:
                chosen_cand = self._rng.choice(cands)
                break

        if chosen_cand is None:
            return None

        invite_id = f"inv_{uuid.uuid4().hex[:10]}"
        ch = (channel or "mas").strip().lower()
        cd_hours = self._roll_global_cooldown_hours()
        cooldown_until = now + timedelta(hours=cd_hours)
        buttons = _build_buttons(invite_id, ch)
        meta_json = json.dumps(chosen_cand.get("meta") or {}, ensure_ascii=False)

        async with self._manager.write_transaction():
            await self._db.execute(
                """
                INSERT INTO activity_invite_log (
                    invite_id, channel, kind, target, title, pitch_text,
                    status, created_at, responded_at, cooldown_until, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, NULL, ?, ?)
                """,
                (
                    invite_id,
                    ch,
                    chosen_cand["kind"],
                    chosen_cand["target"],
                    chosen_cand["title"],
                    chosen_cand["pitch_text"],
                    now.isoformat(),
                    cooldown_until.isoformat(),
                    meta_json,
                ),
            )

        return {
            "invite_id": invite_id,
            "kind": chosen_cand["kind"],
            "target": chosen_cand["target"],
            "title": chosen_cand["title"],
            "pitch_text": chosen_cand["pitch_text"],
            "buttons": buttons,
        }

    async def get_pending_invite(
        self,
        channel: str = "mas",
        now: Optional[datetime] = None,
    ) -> Optional[Dict[str, Any]]:
        if self._db is None:
            await self.initialize()
        cur_now = self._now(now)
        await self.expire_stale_pending(cur_now)
        blocked_reason = self._is_context_blocked(channel)
        if blocked_reason is not None:
            logger.debug("Activity invite suppressed (%s)", blocked_reason)
            return None

        global_until, declined_bans, last_kind, recent_targets = await self._load_cooldown_state(cur_now)
        if global_until is not None and global_until > cur_now:
            return None

        return await self._pick_and_record_invite(
            channel=channel,
            now=cur_now,
            declined_bans=declined_bans,
            last_kind=last_kind,
            exclude_pairs=recent_targets,
        )

    async def respond_invite(
        self,
        invite_id: str,
        action: str,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        if self._db is None:
            await self.initialize()
        assert self._db is not None and self._manager is not None

        clean_action = str(action or "").strip().lower()
        if clean_action not in VALID_INVITE_ACTIONS:
            return {"ok": False, "error": "invalid_action", "invite_id": invite_id}

        cur_now = self._now(now)
        await self.expire_stale_pending(cur_now)

        cur = await self._db.execute(
            """
            SELECT invite_id, channel, kind, target, title, status, meta_json
            FROM activity_invite_log
            WHERE invite_id = ?
            """,
            (str(invite_id),),
        )
        row = await cur.fetchone()
        if row is None:
            return {"ok": False, "error": "not_found", "invite_id": invite_id}

        inv_id, ch, kind, target, title, cur_status, meta_raw = row
        if cur_status == "expired":
            return {
                "ok": False,
                "expired": True,
                "error": "expired",
                "invite_id": inv_id,
                "action": clean_action,
                "status": "expired",
                "kind": kind,
                "target": target,
                "title": title,
            }
        if cur_status != "pending":
            return {
                "ok": True,
                "already_responded": True,
                "invite_id": inv_id,
                "action": clean_action,
                "status": cur_status,
                "kind": kind,
                "target": target,
                "title": title,
            }
        if clean_action == "accepted":
            new_status = "accepted"
            cd_until = cur_now + timedelta(hours=self._roll_global_cooldown_hours())
        elif clean_action == "later":
            new_status = "later"
            cd_until = cur_now + timedelta(hours=self.later_cooldown_hours)
        elif clean_action == "declined":
            new_status = "declined"
            cd_until = cur_now + timedelta(hours=self.decline_ban_hours)
        else:
            new_status = "swapped"
            cd_until = cur_now

        async with self._manager.write_transaction():
            await self._db.execute(
                """
                UPDATE activity_invite_log
                SET status = ?, responded_at = ?, cooldown_until = ?
                WHERE invite_id = ?
                """,
                (new_status, cur_now.isoformat(), cd_until.isoformat(), inv_id),
            )

        res: Dict[str, Any] = {
            "ok": True,
            "invite_id": inv_id,
            "action": clean_action,
            "status": new_status,
            "channel": ch,
            "kind": kind,
            "target": target,
            "title": title,
            "cooldown_until": cd_until.isoformat(),
        }

        if clean_action == "swap":
            _, declined_bans, _, recent_targets = await self._load_cooldown_state(cur_now)
            recent_targets.add(f"{kind}:{target}")
            next_inv = await self._pick_and_record_invite(
                channel=ch,
                now=cur_now,
                declined_bans=declined_bans,
                last_kind=kind,
                exclude_pairs=recent_targets,
                prefer_different_kind=kind,
            )
            res["next_invite"] = next_inv
        elif clean_action == "accepted":
            if kind == "mas_game":
                res["launch_hint"] = f"mas_label:{target}"
            elif kind == "watch":
                res["launch_hint"] = "watch_together"
            else:
                res["launch_hint"] = f"ext_game:{target}"

        return res
