"""FastAPI routes for Proactive v2 (/api/proactive/*)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field


class PresetUpdateRequest(BaseModel):
    preset: str = Field(..., min_length=1, max_length=24)
    custom_config: Optional[Dict[str, Any]] = None
    away_telegram_minutes: Optional[float] = Field(default=None, ge=1.0, le=120.0)


class MasHeartbeatRequest(BaseModel):
    running: bool = True
    focused: Optional[bool] = None
    calendar_snapshot: Optional[Dict[str, Any]] = None


class ProactiveFeedbackRequest(BaseModel):
    source: str
    category: str
    outcome: str = Field(..., pattern="^(positive|ignore|dismiss)$")
    topic_hint: str = ""


class PersonalDateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=120)
    month: int = Field(..., ge=1, le=12)
    day: int = Field(..., ge=1, le=31)
    year_opt: Optional[int] = None
    kind: str = "personal"
    rrule: str = "FREQ=YEARLY"
    importance: str = "major"
    notes: str = ""


class IcsUrlRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    url: str = Field(..., min_length=8, max_length=1024)


class IcsTextRequest(BaseModel):
    name: str = Field(default="Импорт .ics", min_length=1, max_length=80)
    raw_ics: str = Field(..., min_length=10, max_length=524288)


class MasDatesOptRequest(BaseModel):
    enabled: bool = False


class BreakSettingsRequest(BaseModel):
    care_style: Optional[str] = None
    focus_mode: Optional[bool] = None
    enabled_types: Optional[Dict[str, bool]] = None
    night_hour_local: Optional[int] = Field(default=None, ge=0, le=5)
    night_nudge_light_entity: Optional[str] = None


class BreakReactionRequest(BaseModel):
    break_type: str = "water"
    reaction: str = Field(..., pattern="^(done|snooze_20|ritual_5|rest_today|stop)$")


class FeedSubRequest(BaseModel):
    source_type: str = "rss"
    name: str = Field(..., min_length=1, max_length=80)
    url: str = Field(..., min_length=8, max_length=1024)


class WishlistRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=120)
    app_id: int = 0
    genre: str = ""
    note: str = ""
    dev_connector_idea: bool = False


class ImportTextRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=524288)


class TopicActionRequest(BaseModel):
    topic: str = Field(..., min_length=1, max_length=120)


class InviteRespondRequest(BaseModel):
    action: str = Field(..., pattern="^(accepted|later|declined|swap)$")


def proactive_router(
    *,
    router_provider: Callable[[], Any],
    calendar_provider: Callable[[], Any],
    breaks_provider: Callable[[], Any],
    feeds_provider: Callable[[], Any],
    invite_provider: Optional[Callable[[], Any]] = None,
) -> APIRouter:
    r = APIRouter(prefix="/api/proactive", tags=["proactive"])

    @r.get("/status")
    async def get_status() -> Dict[str, Any]:
        pr = router_provider()
        cal = calendar_provider()
        brk = breaks_provider()
        fp = feeds_provider()
        return {
            "router": pr.status_snapshot() if pr else None,
            "weights": await pr.list_weights() if pr else [],
            "breaks": brk.status_snapshot() if brk else None,
            "streaks": await brk.get_streaks() if brk else [],
            "wishlist": await fp.list_wishlist() if fp else [],
            "enabled_groups": dict(fp.enabled_groups) if fp else {},
            "mas_calendar_write_opt_in": bool(cal.write_mas_mcal) if cal else False,
            "mas_dates_sync_enabled": bool(cal.sync_mas_dates) if cal else False,
        }

    @r.post("/preset")
    async def set_preset(req: PresetUpdateRequest) -> Dict[str, Any]:
        pr = router_provider()
        if pr is None:
            raise HTTPException(503, "ProactiveRouter unavailable")
        if req.away_telegram_minutes is not None:
            pr.presence_service.away_telegram_minutes = float(req.away_telegram_minutes)
        cfg = pr.set_preset(req.preset, custom_config=req.custom_config)
        return {"preset": pr.preset, "config": cfg, "away_telegram_minutes": pr.presence_service.away_telegram_minutes}

    @r.post("/mas-heartbeat")
    async def mas_heartbeat(req: MasHeartbeatRequest) -> Dict[str, Any]:
        pr = router_provider()
        cal = calendar_provider()
        if pr is not None:
            pr.presence_service.update_mas_state(running=req.running, focused=req.focused)
        cal_state = None
        if cal is not None and req.calendar_snapshot is not None:
            cal_state = cal.ingest_mas_calendar_snapshot(req.calendar_snapshot)
            if cal.sync_mas_dates:
                await cal.sync_mas_dates_to_personal()
        return {"presence": pr.presence_service.get_snapshot() if pr else None, "mas_calendar": cal_state}

    @r.post("/feedback")
    async def submit_feedback(req: ProactiveFeedbackRequest) -> Dict[str, Any]:
        pr = router_provider()
        if pr is None:
            raise HTTPException(503, "ProactiveRouter unavailable")
        return await pr.record_feedback(
            source=req.source, category=req.category, outcome=req.outcome, topic_hint=req.topic_hint
        )

    @r.get("/calendar/window")
    async def get_calendar_window(days: int = 30) -> Dict[str, Any]:
        cal = calendar_provider()
        if cal is None:
            return {"items": [], "is_workday_today": True}
        now = datetime.now(timezone.utc)
        items = await cal.query_window(now, now + timedelta(days=max(1, min(90, days))))
        return {"items": items, "is_workday_today": await cal.is_workday(now)}

    @r.get("/calendar/personal-dates")
    async def list_personal_dates() -> Dict[str, Any]:
        cal = calendar_provider()
        if cal is None:
            return {"dates": []}
        return {"dates": await cal.list_personal_dates()}

    @r.post("/calendar/personal-dates")
    async def add_personal_date(req: PersonalDateRequest) -> Dict[str, Any]:
        cal = calendar_provider()
        if cal is None:
            raise HTTPException(503, "CalendarStore unavailable")
        return await cal.add_personal_date(**req.model_dump())

    @r.delete("/calendar/personal-dates/{date_id}")
    async def delete_personal_date(date_id: str) -> Dict[str, Any]:
        cal = calendar_provider()
        if cal is None:
            raise HTTPException(503, "CalendarStore unavailable")
        return {"deleted": await cal.delete_personal_date(date_id)}

    @r.get("/calendar/ics/feeds")
    async def list_ics_feeds() -> Dict[str, Any]:
        cal = calendar_provider()
        if cal is None:
            return {"feeds": []}
        return {"feeds": await cal.list_ics_feeds()}

    @r.delete("/calendar/ics/feeds/{feed_id}")
    async def delete_ics_feed(feed_id: str) -> Dict[str, Any]:
        cal = calendar_provider()
        if cal is None:
            raise HTTPException(503, "CalendarStore unavailable")
        return {"deleted": await cal.delete_ics_feed(feed_id)}

    @r.post("/calendar/ics/sync")
    async def sync_all_ics() -> Dict[str, Any]:
        cal = calendar_provider()
        if cal is None:
            raise HTTPException(503, "CalendarStore unavailable")
        results = await cal.sync_all_ics_feeds()
        return {"synced": len(results), "results": results}

    @r.post("/calendar/ics/feed")
    async def add_ics_feed(req: IcsUrlRequest) -> Dict[str, Any]:
        cal = calendar_provider()
        if cal is None:
            raise HTTPException(503, "CalendarStore unavailable")
        try:
            feed = await cal.add_ics_feed(name=req.name, url=req.url)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        sync_res = await cal.sync_ics_feed(feed["id"])
        return {"feed": feed, "sync": sync_res}

    @r.post("/calendar/ics/import")
    async def import_ics_text(req: IcsTextRequest) -> Dict[str, Any]:
        cal = calendar_provider()
        if cal is None:
            raise HTTPException(503, "CalendarStore unavailable")
        return await cal.import_ics_text(name=req.name, raw_ics=req.raw_ics)

    @r.get("/calendar/mas-sync")
    async def get_mas_calendar_sync() -> Dict[str, Any]:
        cal = calendar_provider()
        if cal is None:
            return {"enabled": False, "backup_required": True, "events": []}
        return await cal.build_mas_sync_payload()

    @r.post("/calendar/mas-sync-settings")
    async def set_mas_calendar_sync_settings(payload: Dict[str, Any]) -> Dict[str, Any]:
        cal = calendar_provider()
        if cal is None:
            raise HTTPException(503, "CalendarStore unavailable")
        enabled = bool(payload.get("enabled", False))
        return await cal.set_write_mas_mcal(enabled)

    @r.post("/calendar/mas-dates-opt")
    async def set_mas_dates_opt(req: MasDatesOptRequest) -> Dict[str, Any]:
        cal = calendar_provider()
        if cal is None:
            raise HTTPException(503, "CalendarStore unavailable")
        return await cal.set_sync_mas_dates(req.enabled)

    @r.post("/breaks/settings")
    async def update_break_settings(req: BreakSettingsRequest) -> Dict[str, Any]:
        brk = breaks_provider()
        if brk is None:
            raise HTTPException(503, "BreakReminderEngine unavailable")
        snap = brk.set_settings(**req.model_dump(exclude_none=True))
        if hasattr(brk, "save_settings"):
            await brk.save_settings()
        return snap

    @r.post("/breaks/rest-today")
    async def rest_today() -> Dict[str, Any]:
        brk = breaks_provider()
        if brk is None:
            raise HTTPException(503, "BreakReminderEngine unavailable")
        return brk.rest_today()

    @r.post("/breaks/react")
    async def react_break(req: BreakReactionRequest) -> Dict[str, Any]:
        brk = breaks_provider()
        if brk is None:
            raise HTTPException(503, "BreakReminderEngine unavailable")
        return await brk.record_reaction(break_type=req.break_type, reaction=req.reaction)

    @r.post("/breaks/restore-light")
    async def restore_night_light() -> Dict[str, Any]:
        brk = breaks_provider()
        if brk is None:
            raise HTTPException(503, "BreakReminderEngine unavailable")
        return await brk.restore_night_light()

    @r.get("/feeds/radar")
    async def get_feed_radar(limit: int = 40) -> Dict[str, Any]:
        fp = feeds_provider()
        if fp is None:
            return {"accepted": [], "filtered": []}
        return await fp.news_filter.list_radar(limit=max(1, min(100, limit)))

    @r.get("/feeds/subscriptions")
    async def get_feed_subscriptions() -> Dict[str, Any]:
        fp = feeds_provider()
        if fp is None:
            return {"subscriptions": []}
        return {"subscriptions": await fp.list_subscriptions()}

    @r.post("/feeds/subscriptions")
    async def add_feed_subscription(req: FeedSubRequest) -> Dict[str, Any]:
        fp = feeds_provider()
        if fp is None:
            raise HTTPException(503, "FeedPoller unavailable")
        try:
            return await fp.add_subscription(source_type=req.source_type, name=req.name, url=req.url)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @r.delete("/feeds/subscriptions/{sub_id}")
    async def delete_feed_subscription(sub_id: str) -> Dict[str, Any]:
        fp = feeds_provider()
        if fp is None:
            raise HTTPException(503, "FeedPoller unavailable")
        return {"deleted": await fp.delete_subscription(sub_id)}

    @r.post("/feeds/poll")
    async def poll_feeds_now() -> Dict[str, Any]:
        fp = feeds_provider()
        if fp is None:
            raise HTTPException(503, "FeedPoller unavailable")
        subs = await fp.list_subscriptions()
        candidates = await fp.poll_all(force=True)
        for cand in candidates[:5]:
            try:
                await fp.record_feed_shown(cand)
            except Exception:
                pass
        return {
            "polled": len([s for s in subs if s.get("enabled")]),
            "candidates": len(candidates),
            "items": [c.payload for c in candidates[:15]],
        }

    @r.post("/feeds/discover")
    async def discover_feeds_now() -> Dict[str, Any]:
        fp = feeds_provider()
        if fp is None:
            raise HTTPException(503, "FeedPoller unavailable")
        res = await fp.discover_recommended_feeds(include_defaults=True)
        return {
            **res,
            "subscriptions": await fp.list_subscriptions(),
        }

    @r.post("/feeds/import-csv")
    async def import_yt_csv(req: ImportTextRequest) -> Dict[str, Any]:
        fp = feeds_provider()
        if fp is None:
            raise HTTPException(503, "FeedPoller unavailable")
        return {"imported": await fp.import_youtube_csv(req.content)}

    @r.post("/feeds/import-opml")
    async def import_opml(req: ImportTextRequest) -> Dict[str, Any]:
        fp = feeds_provider()
        if fp is None:
            raise HTTPException(503, "FeedPoller unavailable")
        return {"imported": await fp.import_opml_text(req.content)}

    @r.post("/feeds/ban-topic")
    async def ban_feed_topic(req: TopicActionRequest) -> Dict[str, Any]:
        fp = feeds_provider()
        if fp is None:
            raise HTTPException(503, "FeedPoller unavailable")
        fp.news_filter.banned_topics.add(req.topic.strip().lower())
        return {"banned": sorted(fp.news_filter.banned_topics)}

    @r.get("/feeds/history")
    async def search_history(q: str = "", limit: int = 8) -> Dict[str, Any]:
        fp = feeds_provider()
        if fp is None:
            return {"results": []}
        return {"results": await fp.search_feed_history(q, limit=max(1, min(30, limit)))}

    @r.post("/wishlist")
    async def add_wishlist(req: WishlistRequest) -> Dict[str, Any]:
        fp = feeds_provider()
        if fp is None:
            raise HTTPException(503, "FeedPoller unavailable")
        return await fp.add_wishlist_item(**req.model_dump())

    @r.delete("/wishlist/{item_id}")
    async def delete_wishlist(item_id: str) -> Dict[str, Any]:
        fp = feeds_provider()
        if fp is None:
            raise HTTPException(503, "FeedPoller unavailable")
        return {"deleted": await fp.remove_wishlist_item(item_id)}

    @r.get("/pending-invite")
    async def get_pending_invite(channel: str = "mas") -> Dict[str, Any]:
        eng = invite_provider() if callable(invite_provider) else invite_provider
        if eng is None:
            return {"invite": None}
        inv = await eng.get_pending_invite(channel=channel)
        return {"invite": inv}

    @r.post("/invites/{invite_id}/respond")
    async def respond_invite(invite_id: str, req: InviteRespondRequest) -> Dict[str, Any]:
        eng = invite_provider() if callable(invite_provider) else invite_provider
        if eng is None:
            raise HTTPException(503, "ActivityInviteEngine unavailable")
        res = await eng.respond_invite(invite_id, req.action)
        if not res.get("ok") and res.get("error") == "not_found":
            raise HTTPException(404, "Invite not found")
        return res

    return r
