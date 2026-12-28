"""Mock Game Simulator for automated testing, Dashboard '🧪 Тест события', and CLI smoke verification."""
from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List, Optional

from backend.gaming.adapter_api import EventPriority


class MockGameSimulator:
    """Drives synthetic game sessions, combat callouts, 18+ shield checks, tilt, and MAS emptydesk."""

    SCENARIOS = (
        "combat_rocket",
        "new_enemy",
        "tilt_loss",
        "company_mode_18plus",
        "embodied_transfer",
        "observer_static_phash",
        "anticheat_switch",
    )

    def __init__(
        self,
        *,
        session_manager: Any,
        callout_pool: Optional[Any] = None,
        observer_manager: Optional[Any] = None,
    ) -> None:
        self.session_manager = session_manager
        self.callout_pool = callout_pool
        self.observer_manager = observer_manager

    async def run_scenario(self, scenario: str = "combat_rocket", *, game_id: str = "mock_arena") -> Dict[str, Any]:
        sc = str(scenario or "combat_rocket").strip().lower()
        sm = self.session_manager

        if sc == "embodied_transfer":
            started = await sm.start_session(
                game_id="rimworld",
                title="RimWorld",
                process_name="rimworldwin64.exe",
                mode="embodied",
            )
            mas_status = sm.get_mas_status()
            return {"scenario": sc, "started": started, "mas_status": mas_status}

        if sc == "new_enemy" and self.callout_pool is not None:
            learned = self.callout_pool.learn_enemy("Синдикат-Дрон", threat_level="danger", game_id=game_id)
            picked = self.callout_pool.pick_instant_callout(enemy_name="Синдикат-Дрон")
            return {"scenario": sc, "learned": learned, "picked": picked}

        if sc == "tilt_loss":
            if sm.active_session is None:
                await sm.start_session(game_id=game_id, title="Mock Arena", mode="observer")
            res = sm.ingest_event(
                game_id=game_id,
                event_type="tilt_support",
                priority=EventPriority.CRITICAL.value,
                text="бесит, опять сдох, полный тильт!",
                player_failures=4,
            )
            return {"scenario": sc, "event": res}

        if sc == "company_mode_18plus":
            if sm.active_session is None:
                await sm.start_session(game_id="rimworld", title="RimWorld", mode="embodied", company_mode=True)
            res = sm.ingest_event(
                game_id="rimworld",
                event_type="mod_event",
                priority=EventPriority.NOTABLE.value,
                text="rjw scene triggered",
                mod_tag="rjw",
                is_mod_18_plus=True,
            )
            return {"scenario": sc, "event": res}

        if sc == "anticheat_switch":
            started = await sm.start_session(
                game_id="bf2042",
                title="Battlefield 2042",
                process_name="bf2042.exe",
                mode="embodied",
                anti_cheat_blocked=True,
                anti_cheat_name="EAAntiCheat",
            )
            return {"scenario": sc, "started": started}

        if sc == "observer_static_phash" and self.observer_manager is not None:
            f1 = await self.observer_manager.process_frame(
                session_id="sim_obs",
                game_id="unknown_indie",
                process_name="unknown_indie.exe",
                title="Unknown Indie Story",
                phash="0f0f0f0f0f0f0f0f",
                ocr_text="Глава 1: Начало",
            )
            f2 = await self.observer_manager.process_frame(
                session_id="sim_obs",
                game_id="unknown_indie",
                process_name="unknown_indie.exe",
                title="Unknown Indie Story",
                phash="0f0f0f0f0f0f0f0f",
                ocr_text="Глава 1: Начало",
            )
            return {"scenario": sc, "frame1": f1, "frame2": f2}

        # Default: combat_rocket
        if sm.active_session is None:
            await sm.start_session(game_id=game_id, title="Mock Combat", mode="embodied")
        res = sm.ingest_event(
            game_id=game_id,
            event_type="rocket",
            priority=EventPriority.CRITICAL.value,
            enemy_name="rocket",
            text="Фокс-2 ракета!",
        )
        return {"scenario": "combat_rocket", "event": res}


if __name__ == "__main__":
    import argparse
    from backend.gaming.callout_pool import CalloutPool
    from backend.gaming.observer_mode import ObserverModeManager
    from backend.gaming.session_manager import GameSessionManager

    parser = argparse.ArgumentParser(description="Monika Mock Game Simulator")
    parser.add_argument("--scenario", default="combat_rocket", choices=MockGameSimulator.SCENARIOS)
    args = parser.parse_args()

    pool = CalloutPool()
    obs = ObserverModeManager()
    sm = GameSessionManager(callout_pool=pool, observer_manager=obs)
    sim = MockGameSimulator(session_manager=sm, callout_pool=pool, observer_manager=obs)
    out = asyncio.run(sim.run_scenario(args.scenario))
    print(json.dumps(out, ensure_ascii=False, indent=2))
