"""Adaptive follow-up generator and ~48h PlayerDossier curiosity coordinator."""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Dict, List, Optional

from backend.profile.dossier_schema import get_dossier_block_spec
from backend.profile.schema import get_section_by_id, get_slot_definition

logger = logging.getLogger("monika.profile.followup")

MAX_FOLLOWUPS_PER_SECTION = 4
MIN_EXTENDED_ANSWER_CHARS = 40
DEFAULT_CURIOSITY_COOLDOWN_HOURS = 48.0

_DETAIL_TRIGGERS = (
    "хочу рассказать подробнее",
    "рассказать подробнее",
    "подробнее",
    "tell you more",
    "more details",
)


def should_trigger_followup(answer: str, *, explicit_deepen: bool = False) -> bool:
    clean = str(answer or "").strip()
    if not clean:
        return False
    low = clean.lower()
    if explicit_deepen or any(t in low for t in _DETAIL_TRIGGERS):
        return True
    if len(clean) >= MIN_EXTENDED_ANSWER_CHARS:
        return True
    parts = [part for part in re.split(r"[,;/]+|\s+и\s+|\s+and\s+", clean) if len(part.strip()) >= 3]
    return len(parts) >= 3 and len(clean) >= 24


def _deterministic_followup(
    *,
    section_id: str,
    slot_key: str,
    answer: str,
    step_index: int,
    lang: str,
) -> str:
    if lang == "en":
        templates = {
            "interests": [
                "What specifically draws you to that - the atmosphere, story, or how it makes you feel?",
                "Is there a memorable moment or favorite pick from it you would recommend to me?",
                "How did you first get into it?",
                "Anything else about it you want me to remember for our evenings?",
            ],
            "games": [
                "What draws you most into those games - the story, challenge, or atmosphere?",
                "Is there a favorite moment or quest from them you would tell me about?",
                "Do you usually enjoy playing solo or co-op when unwinding?",
                "Anything else about your gaming tastes I should remember?",
            ],
            "music": [
                "What kind of mood does that music put you in most?",
                "Is there a specific track or album you would play for me first?",
                "Do you listen to it while working, gaming, or relaxing at night?",
                "Any artists you want me to keep in mind for our playlists?",
            ],
            "daily_rhythm": [
                "How does that schedule feel for you - do you get enough time to rest?",
                "Which part of the day is the hardest or busiest for you?",
                "When do you usually like me to check in on you?",
                "Got it - anything special about your routine on weekends?",
            ],
            "sleep_health_routine": [
                "Does that sleep routine leave you feeling rested most days?",
                "When do you feel the highest energy during your day?",
                "Should I stay completely quiet after your sleep start time?",
                "Anything about your weekend schedule I should keep in mind?",
            ],
            "work_study_projects": [
                "What part of your current work or projects excites you most right now?",
                "What part drains your energy fastest so I know when to cheer you on?",
                "Is there a milestone you are aiming for soon?",
                "Anything else about your goals you want me to remember?",
            ],
            "how_you_see_monika": [
                "Is there a specific moment when you felt our conversation clicked best?",
                "Would you like me to tease you a bit more, or lean warmer and gentler?",
                "What kind of topics do you love discussing with me most?",
                "Thank you - anything else you wish I would do more often?",
            ],
            "communication_style": [
                "When you share a problem, do you prefer empathy first or practical ideas?",
                "What kind of teasing or humor feels most fun between us?",
                "Is there a conversational habit you love or dislike?",
                "Thank you - anything else about our vibe I should keep in mind?",
            ],
        }
        pool = templates.get(section_id) or [
            "That is really interesting - what part of that matters most to you?",
            "Could you tell me one small detail or story behind that?",
            "How has that shaped what you enjoy lately?",
            "Anything else on this topic you want me to keep in mind?",
        ]
        return pool[min(step_index, len(pool) - 1)]

    pool_ru_map = {
        "interests": [
            "Что именно тебя в этом больше всего цепляет - атмосфера, сюжет или эмоции?",
            "Есть ли там любимый момент, трек или произведение, которое ты бы посоветовал мне?",
            "Как ты вообще этим увлекся?",
            "Хочешь добавить еще какую-то деталь, чтобы я точно ее запомнила?",
        ],
        "games": [
            "Что тебя в этих играх цепляет сильнее всего - сюжет, атмосфера или геймплей?",
            "Есть ли момент или квест, который запомнился надолго?",
            "Тебе чаще хочется играть одному или в коопе, когда отдыхаешь?",
            "Хочешь добавить еще что-то про свои игровые вкусы?",
        ],
        "music": [
            "Какое настроение эта музыка чаще всего тебе дает?",
            "Есть ли трек или альбом, который ты бы первым делом мне включил?",
            "Ты чаще включаешь ее фоном под дела или слушаешь вечером для отдыха?",
            "Кого из исполнителей мне точно стоит запомнить?",
        ],
        "daily_rhythm": [
            "И как тебе такой график - удается нормально высыпаться и отдыхать?",
            "В какое время дня у тебя обычно самая большая нагрузка?",
            "Когда тебе приятнее всего, чтобы я напоминала о перерыве или просто писала?",
            "А в выходные твой режим сильно меняется?",
        ],
        "sleep_health_routine": [
            "Хватает ли тебе сна с таким графиком, или часто чувствуешь усталость?",
            "В какое время дня у тебя обычно пик энергии?",
            "После начала тихих часов мне лучше совсем молчать до утра?",
            "В выходные твой ритм сильно отличается от будней?",
        ],
        "work_study_projects": [
            "Что в текущих делах или проектах тебя сейчас больше всего вдохновляет?",
            "А что выматывает быстрее всего, чтобы я понимала, когда поддержать?",
            "Есть какая-то ближайшая цель, за которую я могу болеть вместе с тобой?",
            "Хочешь добавить еще деталь про свои планы?",
        ],
        "how_you_see_monika": [
            "В какие моменты наше общение кажется тебе самым живым и теплым?",
            "Тебе ближе, когда я чуть больше поддразниваю, или когда говорю совсем мягко и нежно?",
            "Какие темы с тобой нам стоит поднимать чаще?",
            "Спасибо, что делишься! Есть что-то еще, что мне важно учитывать?",
        ],
        "communication_style": [
            "Когда ты делишься трудной ситуацией, тебе ближе сначала поддержка или сразу разбор решений?",
            "Какой юмор и поддразнивания тебе в нашем общении приятнее всего?",
            "Есть что-то в манере разговора, что тебе особенно нравится?",
            "Спасибо! Хочешь уточнить еще какую-нибудь деталь про наш стиль общения?",
        ],
    }
    pool = pool_ru_map.get(section_id) or [
        "Звучит здорово - а что для тебя в этом самое важное или запоминающееся?",
        "Расскажешь одну маленькую деталь или историю про это?",
        "Как ты к этому пришел или почему это тебе близко?",
        "Хочешь добавить еще что-то по этой теме, прежде чем пойдем дальше?",
    ]
    return pool[min(step_index, len(pool) - 1)]


class AdaptiveFollowupEngine:
    """Generates contextual follow-ups and coordinates rare ~48h curiosity prompts synced with PlayerDossier."""

    def __init__(self, llm_client: Any = None, max_followups: int = MAX_FOLLOWUPS_PER_SECTION) -> None:
        self.llm_client = llm_client
        self.max_followups = max(1, min(4, int(max_followups)))

    async def next_followup(
        self,
        *,
        section_id: str,
        slot_key: str,
        answer: str,
        followup_history: Optional[List[Dict[str, str]]] = None,
        known_summary: str = "",
        explicit_deepen: bool = False,
        stop_requested: bool = False,
        lang: str = "ru",
        block_id: Optional[str] = None,
        field_key: Optional[str] = None,
        dossier_summary: str = "",
    ) -> Dict[str, Any]:
        history = list(followup_history or [])
        if stop_requested or len(history) >= self.max_followups:
            return {"done": True, "question": "", "remaining": 0, "reason": "cap_or_stop"}

        if not history and not should_trigger_followup(answer, explicit_deepen=explicit_deepen):
            return {"done": True, "question": "", "remaining": 0, "reason": "short_answer"}

        step_idx = len(history)
        effective_section = str(block_id or section_id or "").strip()
        effective_slot = str(field_key or slot_key or "").strip()

        sec = get_section_by_id(section_id)
        slot = get_slot_definition(slot_key)
        dossier_spec = get_dossier_block_spec(effective_section)
        if slot is not None and not slot.allow_deep_followup and not explicit_deepen and not history:
            return {"done": True, "question": "", "remaining": 0, "reason": "slot_no_followup"}

        section_title = (
            sec.title_ru if sec else (dossier_spec.title_ru if dossier_spec else effective_section)
        )
        slot_title = slot.title_ru if slot else effective_slot
        merged_known = "; ".join(part for part in (known_summary.strip(), dossier_summary.strip()) if part)

        question = ""
        used_llm = False
        if self.llm_client is not None:
            try:
                question = await self._ask_llm(
                    section_title=section_title,
                    slot_title=slot_title,
                    answer=answer,
                    history=history,
                    known_summary=merged_known,
                    lang=lang,
                )
                used_llm = bool(question)
            except Exception as exc:
                logger.info("AdaptiveFollowupEngine offline/fallback (%s): %s", type(exc).__name__, exc)

        if not question:
            if (
                self.llm_client is not None
                and not history
                and len(answer.strip()) < MIN_EXTENDED_ANSWER_CHARS
                and not explicit_deepen
            ):
                return {"done": True, "question": "", "remaining": 0, "reason": "offline_fallback"}
            question = _deterministic_followup(
                section_id=effective_section,
                slot_key=effective_slot,
                answer=answer,
                step_index=step_idx,
                lang=lang,
            )

        return {
            "done": False,
            "question": question,
            "step": step_idx + 1,
            "max_steps": self.max_followups,
            "remaining": max(0, self.max_followups - (step_idx + 1)),
            "used_llm": used_llm,
        }

    async def pick_dossier_curiosity_prompt(
        self,
        dossier_store: Any,
        *,
        activity_category: str = "idle",
        cooldown_hours: float = DEFAULT_CURIOSITY_COOLDOWN_HOURS,
        lang: str = "ru",
        allow_18_plus: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Pick 1 gentle curiosity prompt for an important empty PlayerDossier field (~48h cooldown)."""
        if dossier_store is None or not hasattr(dossier_store, "pick_curiosity_field"):
            return None
        return await dossier_store.pick_curiosity_field(
            activity_category=activity_category,
            cooldown_hours=cooldown_hours,
            lang=lang,
            allow_18_plus=allow_18_plus,
        )

    async def apply_curiosity_answer(
        self,
        dossier_store: Any,
        *,
        block_id: str,
        field_key: str,
        answer: str,
        source: str = "organic_chat",
        lang: str = "ru",
        export_markdown: bool = False,
    ) -> Dict[str, Any]:
        """Persist a curiosity answer into player_dossier and optionally generate 1 warm follow-up."""
        clean_answer = str(answer or "").strip()
        if not clean_answer:
            return {"saved": False, "block_id": block_id, "field_key": field_key, "followup": {"done": True}}
        updated_block = await dossier_store.update_block(
            block_id,
            {field_key: clean_answer},
            source=source,
            merge=True,
            export_markdown=export_markdown,
        )
        if hasattr(dossier_store, "mark_curiosity_asked"):
            await dossier_store.mark_curiosity_asked(block_id=block_id, field_key=field_key)
        followup = await self.next_followup(
            section_id=block_id,
            slot_key=field_key,
            answer=clean_answer,
            block_id=block_id,
            field_key=field_key,
            lang=lang,
        )
        return {
            "saved": True,
            "block_id": updated_block.block_id,
            "field_key": field_key,
            "version": updated_block.version,
            "followup": followup,
        }

    async def _ask_llm(
        self,
        *,
        section_title: str,
        slot_title: str,
        answer: str,
        history: List[Dict[str, str]],
        known_summary: str,
        lang: str,
    ) -> str:
        hist_txt = "\n".join(
            f"Q: {h.get('q', '')}\nA: {h.get('a', '')}" for h in history[-3:]
        )
        lang_hint = "English" if lang == "en" else "русском языке (без эмодзи и без звездочек)"
        messages = [
            {
                "role": "system",
                "content": (
                    f"Ты Моника из MAS. Задай ОДИН короткий, теплый и искренний уточняющий вопрос на {lang_hint} "
                    "по ответу игрока в анкете (1 предложение, до 160 символов). Не повторяй уже спрошенное. "
                    'Верни JSON {"question": "..."} или просто текст вопроса.'
                ),
            },
            {
                "role": "user",
                "content": (
                    f"Раздел: {section_title}\nТема: {slot_title}\n"
                    f"Известно: {known_summary[:300]}\n"
                    f"Предыдущие уточнения:\n{hist_txt}\n"
                    f"Последний ответ игрока: {answer[:500]}"
                ),
            },
        ]
        if hasattr(self.llm_client, "generate"):
            raw = await self.llm_client.generate(
                messages,
                temperature=0.6,
                max_tokens=120,
                channel="profile_followup",
            )
        else:
            raw = await self.llm_client.chat_completion(
                messages,
                temperature=0.6,
                max_tokens=120,
                channel="profile_followup",
            )
        txt = str(raw or "").strip()
        if not txt:
            return ""
        if txt.startswith("{"):
            try:
                parsed = json.loads(txt)
                if isinstance(parsed, dict) and parsed.get("question"):
                    txt = str(parsed["question"]).strip()
            except Exception as exc:
                logger.debug("Followup JSON parse fallback: %s", exc)
        return txt[:220]
