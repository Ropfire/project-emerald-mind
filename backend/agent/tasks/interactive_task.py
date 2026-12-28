"""InteractiveTask: thin channel wrapper executing interactive chats via SessionArbiter -> TurnEngine."""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from backend.agent.domains.core_pipeline import CorePipeline, is_intimacy_allowed, resolve_privacy_flags
from backend.agent.tasks import (
    TurnContext,
    TurnPolicy,
    build_turn_input,
    get_stage_capabilities,
    result_to_legacy_dict,
)
from backend.perception.transport import ClientSample

logger = logging.getLogger("monika.tasks.interactive")


def resolve_interactive_channel(location: str = "spaceroom", context: Optional[Dict[str, Any]] = None) -> str:
    ctx = context if isinstance(context, dict) else {}
    if location == "telegram" or ctx.get("channel") == "telegram":
        return "telegram"
    if location == "android_screen" or ctx.get("channel") == "android_screen":
        return "android_screen"
    if location == "dashboard" or ctx.get("channel") == "dashboard":
        return "dashboard"
    return "mas"


class InteractiveTask:
    """
    Thin unified task wrapper for MAS, Telegram, Dashboard, and Android Screen chats.
    All turns execute through `SessionArbiter.submit(ctx, inp, event_sink=...)` -> `TurnEngine`.
    """

    def __init__(
        self,
        arbiter: Any,
        *,
        core_pipeline: Optional[CorePipeline] = None,
        idle_scheduler: Optional[Any] = None,
        perception: Optional[Any] = None,
        anti_repeat: Optional[Any] = None,
        proactive_task: Optional[Any] = None,
        privacy_state: Optional[Any] = None,
        budget_resolver: Optional[Callable[[str], Any]] = None,
        max_steps: int = 3,
        max_tool_calls: int = 5,
    ) -> None:
        self.arbiter = arbiter
        self.core_pipeline = core_pipeline
        self.idle_scheduler = idle_scheduler
        self.perception = perception or (core_pipeline.perception if core_pipeline is not None else None)
        self.anti_repeat = anti_repeat
        self.proactive_task = proactive_task
        self.privacy_state = privacy_state or (core_pipeline.privacy_state if core_pipeline is not None else None)
        self.budget_resolver = budget_resolver
        self.max_steps = max(1, int(max_steps))
        self.max_tool_calls = max(1, int(max_tool_calls))

    def _heal_cross_channel_streaks(self, channel: str) -> None:
        """Reset persisted ignore/worry streaks when player actively engages in MAS or chat."""
        if self.anti_repeat is not None and hasattr(self.anti_repeat, "record_user_engagement"):
            try:
                self.anti_repeat.record_user_engagement()
            except Exception:
                pass
        if self.proactive_task is not None and hasattr(self.proactive_task, "heal_ignore_streak"):
            try:
                self.proactive_task.heal_ignore_streak(reason=f"interactive:{channel}")
            except Exception:
                pass

    def build_context(
        self,
        *,
        location: str = "spaceroom",
        context: Optional[Dict[str, Any]] = None,
        turn_id: Optional[str] = None,
    ) -> TurnContext:
        ctx_dict = context if isinstance(context, dict) else {}
        channel = resolve_interactive_channel(location=location, context=ctx_dict)
        capabilities = get_stage_capabilities(channel)
        structured = bool(ctx_dict.get("structured_dialogue", False))
        temporary_chat = bool(ctx_dict.get("temporary_chat") or ctx_dict.get("no_memory_consolidation"))

        guest, shield = resolve_privacy_flags(self.privacy_state)
        allow_18 = is_intimacy_allowed(self.privacy_state) and not (guest or shield)
        privacy_flags: Dict[str, Any] = {
            "guest_mode": guest,
            "privacy_shield": shield,
            "intimacy_allowed": allow_18,
            "temporary_chat": temporary_chat,
            "tainted": bool(ctx_dict.get("tainted", False)),
            "hitl_approved": bool(ctx_dict.get("hitl_approved", False)),
        }
        if channel == "android_screen":
            privacy_flags["desk_mode"] = bool(ctx_dict.get("desk_mode", True))
            privacy_flags["screen_locked"] = bool(ctx_dict.get("screen_locked", False))
            privacy_flags["ingress_mode"] = str(ctx_dict.get("ingress_mode") or "wan").strip().lower()

        policy = TurnPolicy(
            mode="interactive",
            channel=channel,
            priority="high" if channel in ("mas", "telegram") else "normal",
            structured_dialogue=structured,
            max_steps=int(ctx_dict["max_steps"]) if ctx_dict.get("max_steps") is not None else self.max_steps,
            max_tool_calls=int(ctx_dict["max_tool_calls"]) if ctx_dict.get("max_tool_calls") is not None else self.max_tool_calls,
            allow_memory_write=not temporary_chat,
        )
        budget_profile = self.budget_resolver("live") if callable(self.budget_resolver) else None
        return TurnContext(
            turn_id=turn_id or f"chat_{uuid.uuid4().hex[:12]}",
            policy=policy,
            capabilities=capabilities,
            budget_profile=budget_profile,
            privacy_flags=privacy_flags,
            created_at=datetime.now(timezone.utc),
        )

    async def handle(
        self,
        message: str,
        *,
        player_name: Optional[str] = None,
        affection: Optional[float] = None,
        location: str = "spaceroom",
        context: Optional[Dict[str, Any]] = None,
        kind: str = "message",
        event_sink: Optional[Any] = None,
    ) -> Any:
        """Accept an interactive user message and submit it through SessionArbiter -> TurnEngine."""
        ctx_dict = dict(context or {}) if isinstance(context, dict) else {}
        channel = resolve_interactive_channel(location=location, context=ctx_dict)

        # Ingest optional client telemetry safely
        if ctx_dict.get("client_telemetry") and self.perception is not None:
            try:
                sample = ClientSample.model_validate(ctx_dict["client_telemetry"])
                await self.perception.accept_snapshot(sample.model_dump())
            except Exception:
                logger.warning("Client telemetry snapshot rejected")

        # Mark player engagement across anti-repeat, guess gate, idle scheduler, and ignore streaks
        self._heal_cross_channel_streaks(channel)
        if self.perception is not None and hasattr(self.perception, "guess_gate"):
            try:
                self.perception.guess_gate.reset_on_user_turn()
            except Exception:
                pass
        if self.idle_scheduler is not None and hasattr(self.idle_scheduler, "record_activity"):
            try:
                self.idle_scheduler.record_activity(channel=channel)
            except TypeError:
                try:
                    self.idle_scheduler.record_activity()
                except Exception:
                    logger.warning("Failed to record activity in IdleScheduler")
            except Exception:
                logger.warning("Failed to record activity in IdleScheduler")

        image_uris: List[str] = []
        raw_uris = ctx_dict.get("image_data_uris")
        if isinstance(raw_uris, (list, tuple)):
            image_uris = [str(u).strip() for u in raw_uris[:3] if str(u).strip().startswith("data:image/")]

        turn_ctx = self.build_context(location=location, context=ctx_dict)
        turn_input = build_turn_input(
            message,
            kind=kind,
            player_name=player_name,
            affection=affection,
            location=location,
            image_data_uris=image_uris,
            metadata=ctx_dict,
        )
        return await self.arbiter.submit(turn_ctx, turn_input, event_sink=event_sink)

    async def handle_legacy_dict(
        self,
        message: str,
        *,
        player_name: Optional[str] = None,
        affection: Optional[float] = None,
        location: str = "spaceroom",
        context: Optional[Dict[str, Any]] = None,
        event_sink: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Execute handle() and return the legacy chat response dictionary contract."""
        result = await self.handle(
            message,
            player_name=player_name,
            affection=affection,
            location=location,
            context=context,
            event_sink=event_sink,
        )
        return result_to_legacy_dict(result)

    def submit_followup(
        self,
        message: str,
        *,
        kind: str = "message",
        location: str = "spaceroom",
        context: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Queue a follow-up item (player message, photo, or gift) onto SessionArbiter (cap 5)."""
        if not hasattr(self.arbiter, "submit_followup"):
            return False
        from backend.agent.engine.session_arbiter import FollowUpItem

        turn_ctx = self.build_context(location=location, context=context)
        turn_input = build_turn_input(message, kind=kind, location=location, metadata=context or {})
        item = FollowUpItem(ctx=turn_ctx, user_input=turn_input)
        try:
            return bool(self.arbiter.submit_followup(item))
        except TypeError:
            return bool(self.arbiter.submit_followup(turn_input))
