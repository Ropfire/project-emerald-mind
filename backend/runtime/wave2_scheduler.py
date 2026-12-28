"""Lightweight single-task background scheduler for Wave 2 autonomous services."""
from __future__ import annotations

import asyncio
import logging
import random
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger("monika.runtime.wave2_scheduler")


class Wave2Scheduler:
    """
    Runs periodic ticks for Wave 2 subsystems in a single cancellable asyncio task:
    - TimerStore.poll_due_timers() every 10s
    - BreakReminderEngine.tick(latest_sample) every 60s
    - FeedPoller.poll_all() + CalendarStore.evaluate_calendar_candidates() every 15m
    - CountdownStore.tick_day() every 60m
    """

    def __init__(
        self,
        *,
        lifekit_services: Optional[Dict[str, Any]] = None,
        proactive_services: Optional[Dict[str, Any]] = None,
        reminders_store: Any = None,
        perception_provider: Optional[Callable[[], Any]] = None,
        notification_router_provider: Optional[Callable[[], Any]] = None,
        telegram_provider: Optional[Callable[[], Any]] = None,
        meme_provider: Optional[Callable[[], Any]] = None,
        heartbeat_seconds: float = 5.0,
        timer_interval_s: float = 10.0,
        break_interval_s: float = 60.0,
        feed_calendar_interval_s: float = 900.0,
        countdown_interval_s: float = 3600.0,
        meme_interval_s: float = 2400.0,
    ) -> None:
        self.lifekit_services = lifekit_services or {}
        self.proactive_services = proactive_services or {}
        self.reminders_store = reminders_store
        self.perception_provider = perception_provider
        self.notification_router_provider = notification_router_provider
        self.telegram_provider = telegram_provider
        self.meme_provider = meme_provider

        self.heartbeat_seconds = max(0.2, float(heartbeat_seconds))
        self.timer_interval_s = max(1.0, float(timer_interval_s))
        self.break_interval_s = max(5.0, float(break_interval_s))
        self.feed_calendar_interval_s = max(30.0, float(feed_calendar_interval_s))
        self.countdown_interval_s = max(60.0, float(countdown_interval_s))
        self.meme_interval_s = max(300.0, float(meme_interval_s))

        self._task: Optional[asyncio.Task] = None
        self._last_timers = 0.0
        self._last_breaks = 0.0
        self._last_feeds = 0.0
        self._last_ics_sync = 0.0
        self._last_feed_discover = 0.0
        self._last_countdowns = 0.0
        self._last_memes = 0.0
        self.stats: Dict[str, int] = {
            "timers_fired": 0,
            "breaks_routed": 0,
            "feeds_routed": 0,
            "calendar_routed": 0,
            "countdown_events": 0,
            "memes_delivered": 0,
        }

    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def reset_schedule_clock(self) -> None:
        now = time.monotonic()
        # Offset heavy network/daily ticks so startup never blocks or fires instantly during tests
        self._last_timers = now
        self._last_breaks = now
        self._last_feeds = now
        self._last_countdowns = now
        self._last_memes = now

    async def start(self) -> bool:
        if self.is_running():
            return True
        self.reset_schedule_clock()
        self._task = asyncio.create_task(self._loop(), name="wave2_scheduler")
        logger.info("Wave2Scheduler started")
        return True

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(self.heartbeat_seconds)
                now = time.monotonic()
                if (now - self._last_timers) >= self.timer_interval_s:
                    self._last_timers = now
                    await self.tick_timers()
                if (now - self._last_breaks) >= self.break_interval_s:
                    self._last_breaks = now
                    await self.tick_breaks()
                if (now - self._last_feeds) >= self.feed_calendar_interval_s:
                    self._last_feeds = now
                    await self.tick_feeds_and_calendar()
                if (now - self._last_countdowns) >= self.countdown_interval_s:
                    self._last_countdowns = now
                    await self.tick_countdowns()
                if (now - self._last_memes) >= self.meme_interval_s:
                    self._last_memes = now
                    await self.tick_memes()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Wave2Scheduler tick warning: %s", exc)

    async def _deliver_text(self, *, title: str, body: str, channel: str = "both", urgency: str = "normal") -> None:
        tg = self.telegram_provider() if callable(self.telegram_provider) else None
        tg_ready = tg is not None and getattr(tg, "is_configured", lambda: False)() and hasattr(tg, "send_proactive_message")
        nr = self.notification_router_provider() if callable(self.notification_router_provider) else None
        is_urgent = urgency in ("high", "critical")

        send_mas = channel in ("mas", "mas_queue", "both") and nr is not None
        direct_tg = channel in ("telegram", "both") and tg_ready

        # Prevent proactive double-sending across MAS and Telegram:
        # route non-urgent "both" candidates strictly to ONE channel (MAS when focused, else TG-native).
        if not is_urgent and channel == "both":
            tel = getattr(nr, "_telemetry", None) or {} if nr is not None else {}
            mas_focused = bool(tel.get("mas_running", False)) and bool(tel.get("mas_focused", False))
            if mas_focused or not tg_ready:
                send_mas = nr is not None
                direct_tg = False
            else:
                send_mas = False
                direct_tg = True

        if send_mas and nr is not None:
            try:
                if callable(getattr(nr, "enqueue_alert", None)):
                    await nr.enqueue_alert(
                        event_type="reminder" if is_urgent else "proactive",
                        title=title,
                        text=body,
                        full_payload={"urgency": urgency, "skip_telegram_escalation": direct_tg or (not is_urgent)},
                    )
                elif hasattr(nr, "enqueue_mas_notification"):
                    nr.enqueue_mas_notification(title=title, body=body, urgency=urgency)
                elif hasattr(nr, "push"):
                    nr.push(title=title, body=body, urgency=urgency)
            except Exception as exc:
                logger.debug("MAS notification enqueue skipped: %s", exc)

        if direct_tg and tg is not None:
            try:
                clean_body = str(body or "").strip()
                clean_title = str(title or "").strip()
                if not is_urgent:
                    if clean_body.startswith("💚 Моника:"):
                        clean_body = clean_body[len("💚 Моника:") :].strip()
                    tg_text = f"{clean_title}: {clean_body}" if (clean_title and clean_title not in clean_body) else (clean_body or clean_title)
                else:
                    tg_text = f"{clean_title}\n{clean_body}" if clean_title else clean_body
                if tg_text:
                    await tg.send_proactive_message(tg_text)
            except Exception as exc:
                logger.debug("Telegram proactive delivery skipped: %s", exc)

    async def _route_candidate(self, candidate: Any) -> Optional[Any]:
        pr_router = self.proactive_services.get("router")
        if pr_router is None or not hasattr(pr_router, "route"):
            return None
        tg = self.telegram_provider() if callable(self.telegram_provider) else None
        if tg is not None and hasattr(tg, "is_configured"):
            try:
                pr_router.telegram_enabled = bool(tg.is_configured())
            except Exception:
                pass
        dec = await pr_router.route(candidate)
        if dec.action in ("deliver_telegram", "deliver_both"):
            payload = candidate.payload or {}
            title = str(payload.get("title") or payload.get("label") or "").strip()
            body = str(payload.get("message") or payload.get("snippet") or payload.get("text") or "").strip()[:400]
            if not body:
                if candidate.source == "night_sleep":
                    body = "Уже глубокая ночь, а ты всё ещё за компьютером~ Может, пора немного отдохнуть и лечь спать?"
                elif title:
                    body = title
                    title = ""
                else:
                    return dec
            await self._deliver_text(
                title=title,
                body=body,
                channel="both" if dec.action == "deliver_both" else "telegram",
                urgency=candidate.priority,
            )
        elif dec.action in ("deliver_mas", "queue_mas"):
            # Enqueue into deferred queue for next MAS proactive/dialogue pickup if not already delivered
            if hasattr(pr_router, "_enqueue_deferred"):
                pr_router._enqueue_deferred(candidate)
        if getattr(candidate, "category", "") == "feed" and dec.action in (
            "deliver_telegram",
            "deliver_both",
            "deliver_mas",
            "queue_mas",
        ):
            fp = self.proactive_services.get("feeds")
            if fp is not None and hasattr(fp, "record_feed_shown"):
                try:
                    await fp.record_feed_shown(candidate)
                except Exception:
                    pass
        return dec

    async def tick_memes(self) -> Dict[str, Any]:
        """Deliver an autonomous mood/interest-matched meme when meme_mode allows it."""
        meme_svc = self.meme_provider() if callable(self.meme_provider) else getattr(self, "meme_service", None)
        if meme_svc is None or not hasattr(meme_svc, "deliver_meme"):
            return {"ok": False, "reason": "meme_service_unavailable"}
        tg = self.telegram_provider() if callable(self.telegram_provider) else None
        if tg is None or not getattr(tg, "is_configured", lambda: False)():
            return {"ok": False, "reason": "telegram_unconfigured"}

        local_now = datetime.now().astimezone()
        local_hm = local_now.hour * 60 + local_now.minute
        if local_hm >= 23 * 60 or local_hm < 8 * 60 + 30:
            return {"ok": False, "reason": "night_hours"}

        nr = self.notification_router_provider() if callable(self.notification_router_provider) else None
        if nr is not None:
            tel = getattr(nr, "_telemetry", {}) or {}
            if tel.get("dialogue_active") or (tel.get("mas_running") and tel.get("mas_focused")):
                return {"ok": False, "reason": "mas_active"}

        if getattr(tg, "presence", None) is not None and hasattr(tg, "allowed_users") and tg.allowed_users:
            try:
                uid = sorted(tg.allowed_users)[0]
                st = await tg.presence.get_state(uid)
                if tg.presence.is_silent_status(str(st.get("status") or "")) or tg.presence.is_quiet_status(str(st.get("status") or "")):
                    return {"ok": False, "reason": f"presence:{st.get('status')}"}
            except Exception:
                pass

        if hasattr(meme_svc, "replenish_web_pool"):
            try:
                await meme_svc.replenish_web_pool(min_fresh=15)
            except Exception as exc:
                logger.debug("Meme web pool replenish skipped: %s", exc)

        queries = (
            "программирование кот мем",
            "уютный чай кофе мем",
            "игры геймер мем",
            "cute cat programming meme",
            "monika ddlc meme",
        )
        res = await meme_svc.deliver_meme(
            query=random.choice(queries),
            mode="auto",
            channel="telegram",
            telegram_bridge=tg,
            explicit_request=False,
        )
        if res.get("ok"):
            self.stats["memes_delivered"] += 1
        return res

    async def tick_timers(self) -> List[Dict[str, Any]]:
        timer_store = self.lifekit_services.get("timers")
        if timer_store is None or not hasattr(timer_store, "poll_due_timers"):
            return []
        fired = await timer_store.poll_due_timers()
        for t in fired:
            self.stats["timers_fired"] += 1
            lbl = str(t.get("label") or "Таймер")
            await self._deliver_text(
                title="⏰ Таймер завершён",
                body=f"Таймер «{lbl}» только что сработал!",
                channel="both",
                urgency="high",
            )
        return fired

    async def tick_breaks(self, sample_override: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        brk = self.proactive_services.get("breaks")
        if brk is None or not hasattr(brk, "tick"):
            return []
        sample = sample_override
        if sample is None and callable(self.perception_provider):
            try:
                perc = self.perception_provider()
                if perc is not None:
                    if callable(getattr(perc, "latest", None)):
                        sample = perc.latest() or None
                    else:
                        sample = getattr(perc, "latest_sample", None) or (
                            perc.get_latest_sample() if hasattr(perc, "get_latest_sample") else None
                        )
            except Exception:
                sample = None
        now_fn = getattr(brk, "_now_fn", None)
        raw_now = now_fn() if callable(now_fn) else datetime.now().astimezone()
        local_now = raw_now.astimezone() if getattr(raw_now, "tzinfo", None) is not None else raw_now
        cands = await brk.tick(sample, local_now=local_now)
        decisions: List[Dict[str, Any]] = []
        for cand in cands:
            self.stats["breaks_routed"] += 1
            dec = await self._route_candidate(cand)
            if dec is not None:
                decisions.append(dec.to_dict())
        return decisions

    async def tick_feeds_and_calendar(self) -> Dict[str, Any]:
        feeds_routed = 0
        cal_routed = 0
        fp = self.proactive_services.get("feeds")
        now_m = time.monotonic()
        if fp is not None and hasattr(fp, "discover_recommended_feeds") and (self._last_feed_discover == 0.0 or (now_m - self._last_feed_discover) >= 86400.0):
            self._last_feed_discover = now_m
            try:
                await fp.discover_recommended_feeds(include_defaults=True, max_add=4)
            except Exception as exc:
                logger.debug("Auto feed discovery skipped: %s", exc)
        if fp is not None and hasattr(fp, "poll_all"):
            try:
                cands = await fp.poll_all()
                for cand in cands:
                    feeds_routed += 1
                    self.stats["feeds_routed"] += 1
                    await self._route_candidate(cand)
            except Exception as exc:
                logger.debug("FeedPoller tick skipped: %s", exc)

        cal = self.proactive_services.get("calendar")
        if cal is not None and hasattr(cal, "sync_all_ics_feeds") and (self._last_ics_sync == 0.0 or (now_m - self._last_ics_sync) >= 3600.0):
            self._last_ics_sync = now_m
            try:
                await cal.sync_all_ics_feeds()
            except Exception as exc:
                logger.debug("Periodic ICS sync skipped: %s", exc)
        if cal is not None and hasattr(cal, "evaluate_calendar_candidates"):
            try:
                c_cands = await cal.evaluate_calendar_candidates(reminder_store=self.reminders_store)
                for cand in c_cands:
                    cal_routed += 1
                    self.stats["calendar_routed"] += 1
                    await self._route_candidate(cand)
            except Exception as exc:
                logger.debug("CalendarStore tick skipped: %s", exc)
        return {"feeds_routed": feeds_routed, "calendar_routed": cal_routed}

    async def tick_countdowns(self) -> Dict[str, Any]:
        cs = self.lifekit_services.get("countdowns")
        if cs is None or not hasattr(cs, "tick_day"):
            return {"milestones_triggered": [], "evening_questions": []}
        res = await cs.tick_day()
        hits = res.get("milestones_triggered") or []
        questions = res.get("evening_questions") or []
        self.stats["countdown_events"] += len(hits) + len(questions)
        for m in hits:
            await self._deliver_text(
                title="📅 Отсчёт событий",
                body=f"До «{m.get('title')}» осталось дней: {m.get('days')}",
                channel="mas_queue",
                urgency="normal",
            )
        return res
