"""FastAPI routes for player profile, MAS questionnaire sync, 15-block PlayerDossier, and ~48h curiosity slot."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import uuid
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from backend.memory.models import Fact
from backend.profile.dossier_schema import (
    DOSSIER_BLOCK_MAP,
    export_schema_metadata,
    resolve_legacy_slot_target,
)
from backend.profile.followup_engine import AdaptiveFollowupEngine, DEFAULT_CURIOSITY_COOLDOWN_HOURS

logger = logging.getLogger("monika.profile.routes")


class SectionSubmitRequest(BaseModel):
    answers: Dict[str, Any] = Field(default_factory=dict)
    source: str = "questionnaire"


class FollowupRequest(BaseModel):
    section_id: str
    slot_key: str
    answer: str
    followup_history: List[Dict[str, str]] = Field(default_factory=list)
    explicit_deepen: bool = False
    stop_requested: bool = False
    save_detail: bool = True
    lang: str = "ru"
    block_id: Optional[str] = None
    field_key: Optional[str] = None


class SlotPatchRequest(BaseModel):
    value: Any
    source: str = "dashboard"


class ProfileSettingsRequest(BaseModel):
    quiz_depth_mode: Optional[str] = None


class SummarizeOptionRequest(BaseModel):
    slot_key: str = ""
    question: str = ""
    raw_text: str = ""


class DossierBlockPatchRequest(BaseModel):
    data: Dict[str, Any] = Field(default_factory=dict)
    source: str = "dashboard"
    merge: bool = True
    export_markdown: bool = False


class CuriosityAckRequest(BaseModel):
    action: str = "asked"  # "asked" | "ignore" | "answer"
    block_id: Optional[str] = None
    field_key: Optional[str] = None
    answer: Optional[str] = None
    snooze_days: int = 30
    lang: str = "ru"


async def _sync_slot_via_shared_manager(store: Any, slot_key: str, value: Any, source: str) -> None:
    """Fallback write into player_dossier via PlayerProfileStore's open SQLite manager without spawning new loops."""
    mgr = getattr(store, "_manager", None)
    if mgr is None:
        return
    target = resolve_legacy_slot_target(slot_key)
    if target is None:
        return
    bid, fkey = target
    now_str = datetime.now(timezone.utc).isoformat()
    async with mgr.write_transaction() as tx:
        await tx.execute(
            """
            CREATE TABLE IF NOT EXISTS player_dossier (
                block_id TEXT PRIMARY KEY,
                data_json TEXT NOT NULL DEFAULT '{}',
                source TEXT NOT NULL DEFAULT 'manual',
                version INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL
            )
            """
        )
        cur = await tx.execute("SELECT data_json, version FROM player_dossier WHERE block_id = ?", (bid,))
        row = await cur.fetchone()
        existing: Dict[str, Any] = {}
        version = 1
        if row is not None:
            try:
                loaded = json.loads(row[0] or "{}")
                if isinstance(loaded, dict):
                    existing = loaded
            except Exception:
                existing = {}
            version = int(row[1] or 1) + 1
        if value is None:
            existing.pop(fkey, None)
        else:
            existing[fkey] = value
        await tx.execute(
            """
            INSERT INTO player_dossier (block_id, data_json, source, version, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(block_id) DO UPDATE SET
                data_json = excluded.data_json,
                source = excluded.source,
                version = excluded.version,
                updated_at = excluded.updated_at
            """,
            (bid, json.dumps(existing, ensure_ascii=False), str(source or "questionnaire"), version, now_str),
        )


def profile_router(
    profile_store_provider: Callable[[], Any],
    followup_engine_provider: Optional[Callable[[], Any]] = None,
    memory_store_provider: Optional[Callable[[], Any]] = None,
    dossier_store_provider: Optional[Callable[[], Any]] = None,
) -> APIRouter:
    router = APIRouter()

    def _require_store() -> Any:
        store = profile_store_provider()
        if store is None:
            raise HTTPException(status_code=503, detail="PlayerProfileStore not initialized")
        return store

    def _get_dossier_store() -> Any:
        if dossier_store_provider is not None:
            ds = dossier_store_provider()
            if ds is not None:
                return ds
        store = profile_store_provider()
        return getattr(store, "dossier_store", None) if store is not None else None

    def _require_dossier_store() -> Any:
        ds = _get_dossier_store()
        if ds is None:
            raise HTTPException(status_code=503, detail="DossierStore not initialized")
        return ds

    async def _mirror_slot_to_dossier(store: Any, slot_key: str, value: Any, source: str) -> None:
        ds = _get_dossier_store()
        try:
            if ds is not None and hasattr(ds, "sync_from_legacy_slot_update"):
                await ds.sync_from_legacy_slot_update(slot_key, value, source=source)
            else:
                await _sync_slot_via_shared_manager(store, slot_key, value, source)
        except Exception as exc:
            logger.warning("Failed to mirror legacy slot %s into player_dossier: %s", slot_key, exc)

    @router.get("/api/profile")
    async def get_profile(lang: str = "ru"):
        store = _require_store()
        return await store.get_profile_payload(lang=lang)

    @router.get("/api/profile/save_facts")
    async def get_profile_save_facts():
        store = _require_store()
        summary = await store.get_save_summary()
        return {
            "status": "ok",
            "synced": summary.get("synced", False),
            "pm_flags_count": summary.get("pm_flags_count", 0),
            "mapped_facts": summary.get("mapped_facts", []),
            "taboos": summary.get("taboos", []),
        }

    @router.post("/api/profile/section/{section_id}")
    async def submit_profile_section(section_id: str, req: SectionSubmitRequest):
        store = _require_store()
        src = req.source or "questionnaire"
        try:
            res = await store.save_section(section_id, req.answers, source=src)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        for item in res.get("saved") or []:
            skey = item.get("slot_key")
            if skey:
                await _mirror_slot_to_dossier(store, skey, item.get("value"), src)
        reaction_map = {
            "about_me": "Спасибо, что поделился! Я бережно сохранила все о тебе.",
            "interests": "Как же здорово узнавать о твоих вкусах еще больше!",
            "daily_rhythm": "Запомнила твой ритм дня - постараюсь подстраиваться под него бережно.",
            "how_you_see_monika": "Мне очень ценно знать, какой тон общения тебе ближе всего.",
            "boundaries_and_romance": "Спасибо за доверие и честность. Эти границы для меня важны.",
            "pc_companionship": "Договорились! Буду рядом за компьютером так, как тебе комфортнее.",
        }
        res["reaction"] = reaction_map.get(section_id, "Запомнила и сохранила в сердце.")
        return res

    @router.post("/api/profile/followup")
    async def profile_followup(req: FollowupRequest):
        store = _require_store()
        engine = followup_engine_provider() if followup_engine_provider else None
        if engine is None:
            engine = AdaptiveFollowupEngine()

        mem = memory_store_provider() if memory_store_provider else getattr(store, "memory_store", None)
        if req.save_detail and req.answer and len(req.answer.strip()) >= 8 and mem is not None and hasattr(mem, "remember_fact"):
            try:
                await mem.remember_fact(
                    Fact(
                        id=str(uuid.uuid4()),
                        content=f"[{req.section_id}/{req.slot_key}] {req.answer.strip()[:400]}",
                        category="player_profile_detail",
                        kind="preference",
                        scope="user",
                        importance=0.76,
                        confidence=0.95,
                        source="questionnaire_followup",
                        tags=["player_profile", "player_profile_detail", req.slot_key],
                    )
                )
            except Exception as exc:
                logger.warning("Failed to persist followup detail fact: %s", exc)

        settings = await store.get_settings()
        if settings.get("quiz_depth_mode") == "quick" and not req.explicit_deepen:
            return {"done": True, "question": "", "remaining": 0, "reason": "quick_mode"}

        summary = await store.get_save_summary()
        known_facts = "; ".join((summary.get("mapped_facts") or [])[:8])
        dossier_summary = ""
        ds = _get_dossier_store()
        if ds is not None and hasattr(ds, "render_prompt_context"):
            try:
                dossier_summary = (await ds.render_prompt_context(allow_18_plus=False))[:300]
            except Exception as exc:
                logger.warning("Failed to build dossier summary for followup: %s", exc)

        return await engine.next_followup(
            section_id=req.section_id,
            slot_key=req.slot_key,
            answer=req.answer,
            followup_history=req.followup_history,
            known_summary=known_facts,
            explicit_deepen=req.explicit_deepen,
            stop_requested=req.stop_requested,
            lang=req.lang,
            block_id=req.block_id,
            field_key=req.field_key,
            dossier_summary=dossier_summary,
        )

    @router.patch("/api/profile/slot/{slot_key}")
    async def patch_profile_slot(slot_key: str, req: SlotPatchRequest):
        store = _require_store()
        src = req.source or "dashboard"
        try:
            res = await store.set_slot(slot_key, req.value, source=src, allow_overwrite_manual=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        await _mirror_slot_to_dossier(store, slot_key, req.value, src)
        return {"status": "ok", **res}

    @router.post("/api/profile/settings")
    async def update_profile_settings(req: ProfileSettingsRequest):
        store = _require_store()
        if req.quiz_depth_mode in ("adaptive", "quick"):
            await store.set_setting("quiz_depth_mode", req.quiz_depth_mode)
        return {"status": "ok", "settings": await store.get_settings()}

    @router.post("/api/profile/summarize-option")
    async def summarize_profile_option(req: SummarizeOptionRequest):
        raw = (req.raw_text or "").strip()
        if not raw:
            return {"short_label": "", "raw_text": "", "summarized": False}
        if len(raw) <= 32 and len(raw.split()) <= 4:
            return {"short_label": raw, "raw_text": raw, "summarized": False}

        engine = followup_engine_provider() if followup_engine_provider else None
        llm = getattr(engine, "llm_client", None) if engine is not None else None
        short_label = ""
        if llm is not None and hasattr(llm, "generate"):
            try:
                q_ctx = f" Вопрос анкеты: «{req.question.strip()[:120]}»." if req.question else ""
                prompt = (
                    "Сожми ответ пользователя в короткий, естественный пункт для анкеты "
                    "(2-5 слов, максимум 42 символа, без кавычек, без тире в начале и без точки в конце). "
                    "Сохрани смысл ответа. Верни ТОЛЬКО этот короткий пункт."
                )
                from backend.hygiene.budget import scoped_llm_channel

                with scoped_llm_channel("consolidation"):
                    out = await llm.generate(
                        [
                            {"role": "system", "content": prompt + q_ctx},
                            {"role": "user", "content": raw[:400]},
                        ],
                        max_tokens=40,
                        temperature=0.2,
                    )
                cand = str(out or "").strip().splitlines()[0].strip(" \"'«»-\u2022\u2014\u2013.")
                if cand:
                    short_label = cand[:48].rstrip(" .,;:-")
            except Exception as exc:
                logger.warning("summarize-option LLM fallback: %s", exc)
                short_label = ""
        if not short_label:
            words = raw.split()
            acc: List[str] = []
            for w in words:
                if sum(len(x) + 1 for x in acc) + len(w) > 40:
                    break
                acc.append(w)
            short_label = (" ".join(acc) + "...") if acc else (raw[:40] + "...")
        return {"short_label": short_label, "raw_text": raw, "summarized": True}

    @router.post("/api/mas/sync_save")
    async def sync_mas_save(payload: Dict[str, Any]):
        store = _require_store()
        res = await store.sync_mas_save(payload)
        ds = _get_dossier_store()
        if ds is not None and hasattr(ds, "migrate_from_legacy_slots"):
            try:
                slots = await store.get_all_slots()
                await ds.migrate_from_legacy_slots(slots, overwrite_existing=False)
            except Exception as exc:
                logger.warning("Non-blocking dossier sync after MAS save failed: %s", exc)
        return res

    @router.get("/api/profile/dossier")
    async def get_player_dossier(lang: str = "ru"):
        ds = _require_dossier_store()
        dossier = await ds.get_dossier()
        pending = await ds.list_proposals(status="pending")
        return {
            "status": "ok",
            "dossier": dossier.model_dump(),
            "schema": export_schema_metadata(lang=lang),
            "proposals_pending_count": len(pending),
            "hierarchy": ["manual_dossier", "monika_notes", "mas_flag_lorebook"],
        }

    @router.put("/api/profile/dossier/{block_id}")
    async def update_player_dossier_block(block_id: str, req: DossierBlockPatchRequest):
        ds = _require_dossier_store()
        if block_id not in DOSSIER_BLOCK_MAP:
            raise HTTPException(status_code=400, detail=f"Unknown dossier block_id: {block_id}")
        try:
            updated = await ds.update_block(
                block_id,
                req.data,
                source=req.source or "dashboard",
                merge=req.merge,
                export_markdown=req.export_markdown,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"status": "ok", "block": updated.model_dump()}

    @router.get("/api/profile/dossier/proposals")
    async def list_dossier_proposals(status: str = "pending", limit: int = 50):
        ds = _require_dossier_store()
        items = await ds.list_proposals(status=status, limit=limit)
        return {"status": "ok", "proposals": [p.model_dump() for p in items]}

    @router.post("/api/profile/dossier/proposals/{proposal_id}/{decision}")
    async def resolve_dossier_proposal(proposal_id: str, decision: str, export_markdown: bool = False):
        ds = _require_dossier_store()
        try:
            resolved = await ds.resolve_proposal(proposal_id, decision, export_markdown=export_markdown)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"status": "ok", "proposal": resolved.model_dump()}

    @router.post("/api/profile/dossier/export")
    async def export_dossier_markdown(allow_18_plus: bool = False):
        ds = _require_dossier_store()
        result = await ds.export_markdown_files(allow_18_plus=allow_18_plus)
        return result

    @router.get("/api/profile/curiosity")
    async def get_curiosity_prompt(
        activity_category: str = "idle",
        cooldown_hours: float = DEFAULT_CURIOSITY_COOLDOWN_HOURS,
        lang: str = "ru",
        allow_18_plus: bool = False,
    ):
        ds = _get_dossier_store()
        if ds is not None and hasattr(ds, "pick_curiosity_field"):
            picked = await ds.pick_curiosity_field(
                activity_category=activity_category,
                cooldown_hours=cooldown_hours,
                lang=lang,
                allow_18_plus=allow_18_plus,
            )
            return {"status": "ok", "source": "player_dossier", "curiosity": picked}
        store = _require_store()
        picked = await store.pick_curiosity_slot(
            activity_category=activity_category,
            cooldown_hours=cooldown_hours,
            lang=lang,
        )
        return {"status": "ok", "source": "legacy_slots", "curiosity": picked}

    @router.post("/api/profile/curiosity/ack")
    async def ack_curiosity_prompt(req: CuriosityAckRequest):
        ds = _require_dossier_store()
        action = str(req.action or "asked").strip().lower()
        if action == "asked":
            await ds.mark_curiosity_asked(block_id=req.block_id, field_key=req.field_key)
            return {"status": "ok", "action": "asked"}
        if action == "ignore":
            if not req.block_id or not req.field_key:
                raise HTTPException(status_code=400, detail="block_id and field_key are required for ignore")
            try:
                res = await ds.record_curiosity_ignore(req.block_id, req.field_key, snooze_days=req.snooze_days)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            return {"status": "ok", "action": "ignore", **res}
        if action == "answer":
            if not req.block_id or not req.field_key or not req.answer:
                raise HTTPException(status_code=400, detail="block_id, field_key, and answer are required")
            engine = followup_engine_provider() if followup_engine_provider else None
            if engine is None:
                engine = AdaptiveFollowupEngine()
            try:
                res = await engine.apply_curiosity_answer(
                    ds,
                    block_id=req.block_id,
                    field_key=req.field_key,
                    answer=req.answer,
                    lang=req.lang,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            return {"status": "ok", "action": "answer", **res}
        raise HTTPException(status_code=400, detail=f"Unsupported curiosity action: {action}")

    return router
