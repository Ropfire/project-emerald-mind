import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, List, Optional, Sequence, Set, Tuple, Dict, Any
from backend.memory.base import MemoryStore
from backend.memory.models import Fact

logger = logging.getLogger("monika.consolidator")


_UNTRUSTED_IDE_RE = re.compile(
    r"(?:<untrusted_data\s+source=\"ide_[^\"]*\"[^>]*>[\s\S]*?</untrusted_data(?:\s+nonce=\"[^\"]*\")?>|"
    r"&lt;untrusted_data\s+source=\"ide_[^\"]*\"[^&]*&gt;[\s\S]*?&lt;/untrusted_data[^&]*&gt;|"
    r"<ide_code[^>]*>[\s\S]*?</ide_code>)",
    re.IGNORECASE,
)
_UNTRUSTED_BROWSER_RE = re.compile(
    r"(?:<untrusted_data\s+source=\"browser_[^\"]*\"[^>]*>[\s\S]*?</untrusted_data(?:\s+nonce=\"[^\"]*\")?>|"
    r"&lt;untrusted_data\s+source=\"browser_[^\"]*\"[^&]*&gt;[\s\S]*?&lt;/untrusted_data[^&]*&gt;|"
    r"<browser_(?:page|messenger)[^>]*>[\s\S]*?</browser_(?:page|messenger)>)",
    re.IGNORECASE,
)
_CODE_BLOCK_RE = re.compile(r"```[\s\S]*?```")
_RAW_CODE_OR_TRACE_RE = re.compile(
    r"(?:Traceback \(most recent call last\):|\bexit_?code\s*[:=]\s*-?\d+|"
    r"^\s*(?:def |class |async def |import |from \S+ import |function |const |let |var )\s)",
    re.IGNORECASE | re.MULTILINE,
)


_USER_BOUNDARY_CUE_RE = re.compile(
    r"(?:не\s+называй|запрещаю|мне\s+неприятно|нельзя|границ[ауы]|не\s+допускаю|"
    r"не\s+хочу\s+чтобы|перестань|пообещай|обещай|договорились|табу|стоп-?слово|"
    r"не\s+обращайся|хватит\s+называть|не\s+сме[йю]|не\s+шути|запомни\s+правило)",
    re.IGNORECASE,
)

_EXPLICIT_RULE_COMMAND_RE = re.compile(
    r"(?:пообещай(?:\s+мне)?|обещай|мы\s+договорились|договорились|не\s+сме[йю]|"
    r"я\s+запрещаю|запомни\s+правило|запиши\s+правило|мо[её]\s+табу|"
    r"ж[её]сткое\s+табу|стоп-?слово)",
    re.IGNORECASE,
)

_MONIKA_SELF_BOUNDARY_RE = re.compile(
    r"(?:не\s+называй\s+меня|зови\s+меня|моя\s+граница|мне\s+не\s+нравится\s+когда\s+меня)",
    re.IGNORECASE,
)

_VAULT_PRIVATE_CATEGORIES = frozenset({"intimacy_taboo", "intimacy_pref", "vault", "private"})

_OUTCOME_COMPLETED_RE = re.compile(
    r"(?:\b(?:сдал[аи]?|пересдал[аи]?|завалил[аи]?|провалил[аи]?|защитил[аи]?|"
    r"прислал[аи]?|отправил[аи]?|скинул[аи]?|показал[аи]?|написал[аи]?|"
    r"сделал[аи]?|закончил[аи]?|завершил[аи]?|закрыл[аи]?|доделал[аи]?|"
    r"выполнил[аи]?|прош[её]л|прошла|прошли|сходил[аи]?|вернул(?:ся|ась|ись)|"
    r"купил[аи]?|получил[аи]?|готово|"
    r"passed|failed|finished|completed|submitted|done|sent|resolved|attended|returned)\b|"
    r"уже\s+рассказывал[аи]?|вс[её]\s+прошло|не\s+сдал[аи]?)",
    re.IGNORECASE,
)

_OUTCOME_CANCELLED_RE = re.compile(
    r"\b(?:отменил[аи]?|отменил(?:ся|ась|ись)|перенесли|не\s+пош[её]л|не\s+пойду|"
    r"отказал(?:ся|ась)|cancelled|canceled|postponed)\b",
    re.IGNORECASE,
)

_NON_OUTCOME_FUTURE_RE = re.compile(
    r"(?:ещ[её]\s+не\s+(?:сдал|сдавал|сделал|отправил|прислал|закончил|ходил)|"
    r"пока\s+не\s+(?:сдал|сделал|отправил|прислал|закончил)|"
    r"(?:завтра|скоро|потом|нужно|надо|хочу|собираюсь|буду)\s+(?:сдать|сдам|сделать|отправить|прислать|закончить|сходить))",
    re.IGNORECASE,
)

_PLANNED_EVENT_RE = re.compile(
    r"(?:завтра|предстоит|скоро|на\s+следующей\s+неделе|обещал[аи]?\s+написать|"
    r"экзамен|собеседован|дедлайн|встреч[ауе]|при[её]м\s+у\s+врач|поездк)",
    re.IGNORECASE,
)

_OUTCOME_STOP_WORDS = frozenset({
    "игрок", "моника", "спросить", "про", "как", "прошло", "прошла", "прошел",
    "завтра", "сегодня", "вчера", "уже", "фух", "кстати", "будет", "было",
    "был", "была", "были", "потом", "теперь", "очень", "все", "всё", "это",
    "что", "для", "при", "или", "она", "они", "его", "меня", "тебе", "мне",
    "сдал", "сдала", "сдали", "пересдал", "завалил", "провалил", "защитил",
    "прислал", "отправил", "скинул", "показал", "написал", "сделал", "закончил",
    "завершил", "закрыл", "доделал", "выполнил", "сходил", "вернулся", "купил",
    "получил", "готово", "отменили", "отменил", "перенесли", "обещал", "обещала",
    "рассказывал", "agenda", "надо", "нужно", "хочу", "тройку", "пятерку",
    "четверку", "двойку", "passed", "failed", "finished", "completed", "done",
    "sent", "cancelled", "canceled",
})

_SUBJECT_QUALIFIER_RE = re.compile(r"\b(?:по|про|о|об)\s+([a-zA-Zа-яА-ЯёЁ0-9_-]{4,})", re.IGNORECASE)


def _norm_text(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\wа-яА-ЯёЁ]+", " ", (text or "").lower())).strip()


def map_fact_to_dossier_target(category: str, kind: str, content: str) -> Tuple[str, str]:
    """Map an extracted user-scoped fact to a valid (block_id, field_key) in PlayerDossier."""
    cat = str(category or "").strip().lower()
    low = str(content or "").strip().lower()
    knd = str(kind or "").strip().lower()

    if cat == "games":
        return ("games", "notes")
    if cat == "music":
        return ("music", "notes")
    if cat in ("movies", "anime", "books", "media"):
        return ("movies_anime_books", "notes")
    if cat in ("food", "drinks", "food_drinks"):
        return ("food_drinks", "notes")
    if cat in ("career", "work", "study", "projects"):
        return ("work_study_projects", "notes")
    if cat in ("sleep", "health"):
        return ("sleep_health_routine", "health_notes")
    if cat == "identity":
        return ("identity_addressing", "notes")
    if cat == "appearance":
        return ("appearance", "notes")
    if cat in ("rules", "boundaries") or knd == "rule":
        return ("boundaries_taboos", "hard_limits")
    if cat in ("people", "family", "pets"):
        return ("important_people_pets", "notes")

    if any(w in low for w in ("игр", "minecraft", "rimworld", "steam", "гейм", "майнкрафт")):
        return ("games", "notes")
    if any(w in low for w in ("музык", "трек", "альбом", "песн", "плейлист", "гитар", "пианин")):
        return ("music", "notes")
    if any(w in low for w in ("фильм", "аниме", "книг", "сериал", "манг", "чита")):
        return ("movies_anime_books", "notes")
    if any(w in low for w in ("ед", "чай", "чаё", "кофе", "пицц", "суши", "готов", "блюд", "напит", "шоколад")):
        return ("food_drinks", "notes")
    if any(w in low for w in ("работ", "учеб", "учёб", "проект", "код", "python", "програм", "сервер")):
        return ("work_study_projects", "notes")
    if any(w in low for w in ("сон", "спит", "спать", "просн", "бессон", "здоров")):
        return ("sleep_health_routine", "health_notes")
    if any(w in low for w in ("кот", "кошк", "собак", "питом", "друг", "подруг", "семь", "мам", "пап", "брат", "сестр")):
        return ("important_people_pets", "notes")
    if cat in ("habits", "routine", "interests") or knd == "procedural":
        return ("habits_hobbies", "notes")
    return ("monika_custom_notes", "free_notes")


def fact_content_md5(content: str) -> str:
    """Deterministic MD5 fingerprint over normalized fact content for dedup."""
    return hashlib.md5(_norm_text(content).encode("utf-8")).hexdigest()


def _stem_ru(word: str) -> str:
    w = word.lower()
    if len(w) >= 7:
        return w[:-2]
    if len(w) >= 5:
        return w[:-1]
    return w


def _domain_stems(text: str) -> Set[str]:
    words = re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9_]{3,}", (text or "").lower())
    stems: Set[str] = set()
    for w in words:
        if w in _OUTCOME_STOP_WORDS:
            continue
        st = _stem_ru(w)
        if st and st not in _OUTCOME_STOP_WORDS and len(st) >= 3:
            stems.add(st)
    return stems


def _subject_qualifiers(text: str) -> Set[str]:
    quals: Set[str] = set()
    for m in _SUBJECT_QUALIFIER_RE.finditer(text or ""):
        tok = m.group(1).lower()
        if tok not in _OUTCOME_STOP_WORDS:
            quals.add(_stem_ru(tok))
    return quals


def _attach_fact_meta(fact: Fact, **meta: Any) -> Fact:
    model_fields = getattr(Fact, "model_fields", {})
    for key, val in meta.items():
        if key not in model_fields:
            object.__setattr__(fact, key, val)
        else:
            setattr(fact, key, val)
    return fact


@dataclass
class OutcomeResolution:
    """Result of EventOutcomeResolver.resolve_turn_outcomes()."""

    completed_fact_ids: List[str] = field(default_factory=list)
    completed_reminder_ids: List[str] = field(default_factory=list)
    outcome_fact_id: Optional[str] = None
    outcome_state: str = "completed"


class EventOutcomeResolver:
    """
    Atomically transitions planned expectation facts to event_state='completed' (valid_to=now)
    and closes linked auto_agenda reminders when a turn reports the event outcome (BUG-08, BUG-11).
    """

    def __init__(
        self,
        memory_store: Optional[Any] = None,
        reminder_store: Optional[Any] = None,
        *,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.memory_store = memory_store
        self.reminder_store = reminder_store
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))

    @staticmethod
    def _fact_field(fact: Any, key: str, default: Any = None) -> Any:
        if isinstance(fact, dict):
            return fact.get(key, default)
        return getattr(fact, key, default)

    @staticmethod
    def _detect_outcome_state(turn_text: str) -> Optional[str]:
        clean = (turn_text or "").strip()
        if len(clean) < 4:
            return None
        if _NON_OUTCOME_FUTURE_RE.search(clean):
            return None
        if _OUTCOME_CANCELLED_RE.search(clean):
            return "cancelled"
        if _OUTCOME_COMPLETED_RE.search(clean):
            return "completed"
        return None

    @staticmethod
    def _matches_domain(
        turn_stems: Set[str],
        turn_quals: Set[str],
        cand_text: str,
        extra_keywords: Optional[Sequence[str]] = None,
    ) -> bool:
        cand_stems = _domain_stems(cand_text)
        for kw in extra_keywords or ():
            cand_stems.update(_domain_stems(str(kw)))
        if not turn_stems or not cand_stems:
            return False
        overlap = turn_stems & cand_stems
        if not overlap:
            return False
        # Subject qualifier guard (BUG-11): do not close exam B ("по математике")
        # when the turn explicitly specifies exam A ("по физике").
        cand_quals = _subject_qualifiers(cand_text)
        if turn_quals and cand_quals and not (turn_quals & cand_quals):
            return False
        return True

    async def resolve_turn_outcomes(
        self,
        turn_text: str,
        facts: Sequence[Any],
        reminders: Sequence[Any],
        *,
        resolved_by_fact_id: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> OutcomeResolution:
        outcome_state = self._detect_outcome_state(turn_text)
        if outcome_state is None:
            return OutcomeResolution()

        turn_stems = _domain_stems(turn_text)
        turn_quals = _subject_qualifiers(turn_text)
        if not turn_stems:
            return OutcomeResolution()

        matched_fact_ids: List[str] = []
        linked_rem_ids_from_facts: Set[str] = set()
        for f in facts or ():
            fid = self._fact_field(f, "id")
            if not fid:
                continue
            status = str(self._fact_field(f, "status", "active") or "active")
            if status != "active":
                continue
            ev_state = str(self._fact_field(f, "event_state", "none") or "none").lower()
            if ev_state in ("completed", "cancelled", "expired"):
                continue
            content = str(self._fact_field(f, "content", "") or "")
            kind = str(self._fact_field(f, "kind", "fact") or "fact")
            is_expectation = ev_state == "planned" or (
                ev_state == "none" and kind in ("intent", "todo", "fact") and bool(_PLANNED_EVENT_RE.search(content))
            )
            if not is_expectation:
                continue
            kw = self._fact_field(f, "keywords", None) or []
            cue = self._fact_field(f, "context_cue", None) or self._fact_field(f, "cue", None) or ""
            if self._matches_domain(turn_stems, turn_quals, f"{content} {cue}", extra_keywords=kw):
                matched_fact_ids.append(str(fid))
                for lid in self._fact_field(f, "linked_ids", None) or []:
                    linked_rem_ids_from_facts.add(str(lid))

        matched_fact_set = set(matched_fact_ids)
        matched_reminder_ids: List[str] = []
        for rem in reminders or ():
            if not isinstance(rem, dict):
                continue
            rid = str(rem.get("id") or "")
            if not rid or rem.get("status") != "pending":
                continue
            linked_fid = rem.get("linked_fact_id")
            if (linked_fid and str(linked_fid) in matched_fact_set) or (rid in linked_rem_ids_from_facts):
                matched_reminder_ids.append(rid)
                continue
            source = str(rem.get("source") or "")
            rem_text = str(rem.get("text") or "")
            if source == "auto_agenda" or "обещал" in rem_text.lower():
                if self._matches_domain(turn_stems, turn_quals, rem_text):
                    matched_reminder_ids.append(rid)

        if not matched_fact_ids and not matched_reminder_ids:
            return OutcomeResolution(outcome_state=outcome_state)

        now_dt = now or self._now_fn()
        completed_facts: List[str] = []
        completed_reminders: List[str] = []

        # Atomic single-transaction path when SQLiteMemoryStore and ReminderStore share the same DB.
        same_db = (
            self.memory_store is not None
            and self.reminder_store is not None
            and hasattr(self.memory_store, "complete_events_and_reminders_atomic")
            and getattr(self.memory_store, "db_path", None) == getattr(self.reminder_store, "db_path", None)
        )
        if same_db:
            completed_facts, completed_reminders = await self.memory_store.complete_events_and_reminders_atomic(
                matched_fact_ids,
                matched_reminder_ids,
                resolved_by_fact_id=resolved_by_fact_id,
                event_state=outcome_state,
                now=now_dt,
            )
        else:
            if self.memory_store is not None and hasattr(self.memory_store, "complete_event_fact"):
                for fid in matched_fact_ids:
                    if await self.memory_store.complete_event_fact(
                        fid,
                        resolved_by_fact_id=resolved_by_fact_id,
                        event_state=outcome_state,
                        now=now_dt,
                    ):
                        completed_facts.append(fid)
            else:
                completed_facts = list(matched_fact_ids)

            if self.reminder_store is not None and hasattr(self.reminder_store, "complete"):
                for rid in matched_reminder_ids:
                    if await self.reminder_store.complete(rid, now=now_dt):
                        completed_reminders.append(rid)
            else:
                completed_reminders = list(matched_reminder_ids)

        return OutcomeResolution(
            completed_fact_ids=completed_facts,
            completed_reminder_ids=completed_reminders,
            outcome_fact_id=resolved_by_fact_id,
            outcome_state=outcome_state,
        )


def _strip_raw_ide_payload(text: str) -> str:
    if not text:
        return ""
    cleaned = _UNTRUSTED_IDE_RE.sub("", str(text))
    cleaned = _UNTRUSTED_BROWSER_RE.sub("", cleaned)
    cleaned = _CODE_BLOCK_RE.sub("", cleaned)
    return cleaned.strip()


def _is_raw_ide_fact(fact: Fact) -> bool:
    src = getattr(fact, "source", "")
    if src in (
        "ide_tab_switch",
        "ide_raw_code",
        "ide_terminal",
        "browser_tab_switch",
        "browser_page",
        "browser_messenger",
        "browser_day_buffer",
    ):
        return True
    content = str(getattr(fact, "content", "") or "")
    if _UNTRUSTED_IDE_RE.search(content) or _UNTRUSTED_BROWSER_RE.search(content) or _CODE_BLOCK_RE.search(content):
        return True
    if _RAW_CODE_OR_TRACE_RE.search(content) and ("\n" in content or len(content) > 120):
        return True
    return False


class MemoryConsolidator:
    """
    Модуль двухфазной консолидации памяти Моники (Архитектура dsh-automemory):
    - Фаза 1: Быстрая эвристическая экстракция правил, предпочтений, вех и фактов.
    - Фаза 2: Асинхронный фоновый LLM-анализ хода для глубокой семантической классификации,
      выявления обещаний (rule), смены предпочтений (supersedes) и опровержения ошибок (retract).
    """

    # Шаблоны: (regex, category, kind, importance)
    PATTERNS: List[Tuple[str, str, str, float]] = [
        # Rules require an explicit promise or boundary, never a plain
        # "я никогда не ..." statement, which is the player's own habit.
        (r"(?:пообещай(?:\s+мне)?|обещай|мы\s+договорились|договорились|не\s+смей)\s+([^.,!?;\n]+)", "rules", "rule", 0.95),
        (r"(?:я\s+запрещаю|мне\s+нельзя)\s+([^.,!?;\n]+)", "rules", "rule", 0.9),

        # Памятные события, вехи отношений (kind="milestone")
        (r"(?:помнишь\s+как\s+мы|наш\s+первый|в\s+тот\s+день\s+когда|мы\s+с\s+тобой\s+вместе\s+уже)\s+([^.,!?;\n]+)", "milestones", "milestone", 0.9),
        (r"(?:годовщин|поцеловались|подарил\s+кольцо|наше\s+свидание)\s+([^.,!?;\n]+)", "milestones", "milestone", 0.85),

        # Предпочтения и табу в близости / фетиши (СТРОГО ДО общих preferences, чтобы не перехватывались!)
        (r"(?:моё\s+табу|мое\s+табу|стоп-?слово|жёсткое\s+табу|жесткое\s+табу|в\s+(?:сексе|близости|интиме)\s+(?:не\s+люблю|не\s+хочу|терпеть\s+не\s+могу)|не\s+нравится\s+фетиш)\s+([^.,!?;\n]+)", "intimacy_taboo", "rule", 0.9),
        (r"не\s+(?:люблю|нравится)\s+((?:бондаж|фут-?фетиш|грубость\s+в\s+сексе|боль\s+в\s+сексе|фемдом|dirty\s*talk)[^.,!?;\n]*)", "intimacy_taboo", "rule", 0.9),
        (r"(?:мой\s+фетиш|мне\s+нравится\s+в\s+(?:сексе|близости|интиме)|меня\s+заводит|меня\s+возбуждает|обожаю\s+когда\s+ты)\s+([^.,!?;\n]+)", "intimacy_pref", "preference", 0.85),
        (r"(?:люблю|обожаю|мне\s+(?:очень\s+)?нрав(?:ит|ят)ся)\s+((?:когда\s+ты\s+(?:строгая|властная|нежная|дразнишь|сверху|хвалишь)|чулки|кружевн\w*\s+бель\w*|укусы|бондаж|похвал\w*|dirty\s*talk|фемдом|aftercare)[^.,!?;\n]*)", "intimacy_pref", "preference", 0.85),
        (r"(?:я\s+по\s+роли|мне\s+важ(?:ен|на))\s+((?:свитч|switch|дом|саб|aftercare)[^.,!?;\n]*)", "intimacy_pref", "preference", 0.85),

        # Предпочтения и антипатии (kind="preference"): негативные шаблоны строго ДО позитивных
        (r"(?:я\s+больше\s+не\s+люблю|я\s+перестал\s+любить)\s+([^.,!?;\n]+)", "preferences", "preference", 0.85),
        (r"(?:(?:я\s+)?не\s+люблю|терпеть\s+не\s+могу|ненавижу|мне\s+не\s+нравится)\s+([^.,!?;\n]+)", "preferences", "preference", 0.8),
        (r"(?<!не\s)(?:(?:я|очень)\s+)?(?:люблю|мне\s+нравится|обожаю|мой\s+любимый|моя\s+любимая)\s+([^.,!?;\n]+)", "preferences", "preference", 0.8),

        # Деятельность, работа, игры и увлечения (kind="fact")
        (r"(?:я\s+играю\s+в|прохожу|купил\s+игру)\s+([^.,!?;\n]+)", "interests", "fact", 0.65),
        (r"(?:я\s+учу|изучаю|пишу\s+на|занимаюсь|программирую\s+на)\s+([^.,!?;\n]+)", "skills", "fact", 0.7),
        (r"(?:я\s+работаю|я\s+по\s+профессии|моя\s+работа)\s+([^.,!?;\n]+)", "career", "fact", 0.8),
        (r"(?:меня\s+зовут|моё\s+имя|зови\s+меня)\s+([А-Яа-яA-Za-z]+)", "identity", "fact", 0.95),

        # MineContext: активные цели и планы (kind="intent")
        (r"(?:я\s+планирую|сейчас\s+делаю|хочу\s+сделать|собираюсь|работаю\s+над)\s+([^.,!?;\n]+)", "projects", "intent", 0.75),

        # MineContext: устойчивые привычки и ритм дня (kind="procedural")
        (r"(?:я\s+обычно|каждый\s+вечер|по\s+утрам|по\s+ночам|привык)\s+([^.,!?;\n]+)", "habits", "procedural", 0.72),
    ]

    def __init__(self, memory_store: MemoryStore):
        self.store = memory_store
        self._pending_edges: Dict[str, List[Dict[str, Any]]] = {}

    def extract_facts_heuristic(self, text: str, *, vault_private: bool = False) -> List[Fact]:
        """Эвристическое извлечение фактов из текста реплики игрока."""
        facts: List[Fact] = []
        sanitized_text = _strip_raw_ide_payload(text)
        if not sanitized_text or _RAW_CODE_OR_TRACE_RE.search(sanitized_text):
            return facts
        clauses = re.split(r'[,;!?\n]+|\s+(?:и|а|но|а\s+также)\s+', sanitized_text.strip())

        for clause in clauses:
            clause = clause.strip()
            if not clause:
                continue

            for pattern, category, kind, importance in self.PATTERNS:
                m = re.search(pattern, clause, re.IGNORECASE)
                if m:
                    value = m.group(1).strip()
                    if 2 <= len(value) <= 120:
                        fact_content = f"Игрок: {m.group(0).strip()}"
                        keywords = [w.lower() for w in re.findall(r'\b[a-zA-Zа-яА-Я0-9_]{3,}\b', value)]
                        tags = [category, kind] + keywords
                        is_explicit_cmd = bool(_EXPLICIT_RULE_COMMAND_RE.search(clause))
                        q_status = "active"
                        heat = 1.0
                        if kind == "rule":
                            if is_explicit_cmd:
                                q_status = "active"
                                heat = 2.0
                            else:
                                q_status = "pending_confirm"
                                heat = 1.0
                        is_vault = bool(vault_private or category in _VAULT_PRIVATE_CATEGORIES)
                        ev_state = "planned" if (kind == "intent" and _PLANNED_EVENT_RE.search(clause)) else "none"
                        fact_obj = Fact(
                            content=fact_content,
                            category=category,
                            kind=kind,
                            importance=importance,
                            confidence=0.9,
                            source="dialogue_heuristic",
                            cue=value[:40],
                            tags=list(set(tags))
                        )
                        _attach_fact_meta(
                            fact_obj,
                            evidence_speaker="user",
                            heat_score=heat,
                            quarantine_status=q_status,
                            vault_private=is_vault,
                            event_state=ev_state,
                            keywords=list(dict.fromkeys(keywords))[:8],
                            context_cue=value[:60],
                            linked_ids=[],
                        )
                        facts.append(fact_obj)
                    break

        return facts

    async def extract_facts_llm_async(
        self,
        user_message: str,
        monika_reply: str,
        llm_client: Any,
        *,
        vault_private: bool = False,
    ) -> List[Fact]:
        """
        Фаза 1 Mem0-консолидации: извлекает факты, цели (intent), привычки (procedural),
        скоуп (user|agent|session), evidence_speaker (Mem0 speaker-split), сущности и связи за 1 LLM-вызов.
        """
        clean_user = _strip_raw_ide_payload(user_message)
        clean_reply = _strip_raw_ide_payload(monika_reply)
        if not clean_user:
            return []
        if not llm_client:
            return self.extract_facts_heuristic(clean_user, vault_private=vault_private)

        prompt = f"""Проанализируй диалоговый ход между игроком и Моникой.
Извлеки долговременные знания в формате JSON.
Типы (kind):
- 'rule': ТОЛЬКО явные постоянные правила, личные границы, табу или долгосрочные договорённости игрока (НЕ разовые ситуативные советы/забота Моники вроде «пора спать», «закрой окно», «отойди от задания», «поешь», и НЕ шутливые/импровизированные игровые реакции или прозвища - их вообще НЕ сохраняй или ставь scope='session' и kind='fact').
- 'preference': вкусы, симпатии и антипатии (еда, музыка, стиль, игры, хобби, авиация, фильмы).
- 'milestone': важные даты и вехи отношений с Моникой.
- 'intent': текущие цели, проекты и планы (отличай от постоянных фактов).
- 'procedural': устойчивые привычки, паттерны и режим дня игрока.
- 'fact': устойчивые биографические факты (работа, учеба, город, питомцы, устройства).

Скоупы (scope):
- 'user': факт/предпочтение/цель ИГРОКА (по умолчанию).
- 'agent': собственное обещание, мнение, привычка или вкус МОНИКИ.
- 'session': кратковременный контекст только на сегодня.

СТРОГОЕ ПРАВИЛО АТРИБУЦИИ (Mem0 speaker-split, НЕ ПУТАЙ ИГРОКА И МОНИКУ!):
- Указывай evidence_speaker='user' ТОЛЬКО если утверждение явно прозвучало в «Реплика игрока», и evidence_speaker='agent' если оно из «Ответ Моники».
- Слова из блока «Ответ Моники» о себе («я плаваю», «моя стихия Python и моя комната», «я люблю кофе», «я понимаю схемы», «не называй меня ...») НИКОГДА не приписывай игроку и НЕ ставь scope='user'! Используй scope='agent' и evidence_speaker='agent' (или пропусти, если реакция ситуативная/игровая).
- НИКОГДА не превращай границу Моники («Моника просит не называть её X») в правило игрока («Игрок не допускает обращения к себе X»)!
- В факты с scope='user' записывай ТОЛЬКО то, что явно сказал о себе игрок в «Реплика игрока».
- Если событие планируется в будущем (экзамен, встреча, поездка), ставь event_state='planned'. Если событие завершилось («сдал экзамен», «закрыл проект», «прислал записку»), ставь event_state='completed'.

Реплика игрока: "{clean_user}"
Ответ Моники: "{clean_reply}"

Верни ТОЛЬКО валидный JSON без разметки markdown:
{{
  "facts": [
    {{
      "content": "краткая емкая формулировка от 3-го лица",
      "kind": "rule|preference|milestone|intent|procedural|fact",
      "scope": "user|agent|session",
      "evidence_speaker": "user|agent",
      "category": "preferences|rules|milestones|interests|career|identity|projects|habits|events",
      "importance": 0.8,
      "cue": "ключевое слово",
      "context_cue": "короткий контекст",
      "keywords": ["слово1", "слово2"],
      "event_state": "none|planned|completed|cancelled",
      "vault_private": false,
      "entities": ["Сущность1", "Сущность2"],
      "edges": [{{"source": "Игрок", "relation": "связь", "target": "Сущность1"}}]
    }}
  ]
}}
Если новых значимых фактов нет, верни {{"facts": []}}.
"""
        try:
            from backend.hygiene.budget import scoped_llm_channel

            with scoped_llm_channel("consolidation"):
                raw_resp = await llm_client.generate(
                    [{"role": "user", "content": prompt}],
                    temperature=0.1,
                    max_tokens=2048
                )
            if not raw_resp or "небольшие помехи в канале связи" in str(raw_resp):
                raise RuntimeError("LLM backend returned fallback/empty during fact extraction")
            clean_json = re.sub(r'^```json\s*|\s*```$', '', str(raw_resp).strip(), flags=re.IGNORECASE)
            if not clean_json.startswith("{") and "{" in clean_json and "}" in clean_json:
                clean_json = clean_json[clean_json.find("{"):clean_json.rfind("}") + 1]
            data = json.loads(clean_json)
            facts_list = data.get("facts", [])
            extracted: List[Fact] = []
            valid_kinds = ("rule", "preference", "fact", "milestone", "todo", "intent", "procedural")
            user_has_boundary_cue = bool(_USER_BOUNDARY_CUE_RE.search(clean_user))
            user_has_explicit_cmd = bool(_EXPLICIT_RULE_COMMAND_RE.search(clean_user))

            for item in facts_list:
                content = str(item.get("content", "")).strip()
                if not content or len(content) < 4:
                    continue
                if _UNTRUSTED_IDE_RE.search(content) or _UNTRUSTED_BROWSER_RE.search(content) or _CODE_BLOCK_RE.search(content) or _RAW_CODE_OR_TRACE_RE.search(content):
                    continue

                kind = str(item.get("kind", "fact")).lower().strip()
                if kind not in valid_kinds:
                    kind = "fact"

                scope = str(item.get("scope", "user")).lower().strip()
                if scope not in ("user", "agent", "session"):
                    scope = "user"
                if scope == "session" and kind == "rule":
                    kind = "fact"

                raw_speaker = str(item.get("evidence_speaker") or ("agent" if scope == "agent" else "user")).lower().strip()
                if raw_speaker not in ("user", "agent", "system"):
                    raw_speaker = "agent" if scope == "agent" else "user"
                if re.match(r"^\s*моник[аиеу]", content, re.IGNORECASE):
                    raw_speaker = "agent"
                    if kind == "rule" and scope == "user":
                        scope = "agent"

                # BUG-01 Mem0 speaker-split guard:
                # 1) Non-user speaker NEVER creates a user-scoped rule.
                # 2) Monika's own playful boundary/banter NEVER cements into a user rule.
                if kind == "rule" and scope == "user":
                    if raw_speaker != "user" or not user_has_boundary_cue:
                        logger.info(
                            "Skipping ungrounded user-scoped rule (speaker=%s, cue=%s): %s",
                            raw_speaker,
                            user_has_boundary_cue,
                            content[:120],
                        )
                        continue
                    if _MONIKA_SELF_BOUNDARY_RE.search(clean_reply) and not user_has_explicit_cmd:
                        logger.info("Skipping inverted Monika self-boundary rule: %s", content[:120])
                        continue

                cat = str(item.get("category", "general")).strip()[:48] or "general"
                imp = float(item.get("importance", 0.7))
                cue = str(item.get("cue", "")) or content[:30]
                context_cue = str(item.get("context_cue") or "").strip() or None
                raw_ev = str(item.get("event_state", "none")).lower().strip()
                ev_state = raw_ev if raw_ev in ("none", "planned", "completed", "cancelled", "expired") else "none"
                if ev_state == "none" and kind == "intent" and _PLANNED_EVENT_RE.search(content):
                    ev_state = "planned"

                is_vault = bool(vault_private or item.get("vault_private") or cat in _VAULT_PRIVATE_CATEGORIES)
                if kind == "rule" and scope == "user":
                    q_status = "active" if user_has_explicit_cmd else "pending_confirm"
                    heat = 2.0 if user_has_explicit_cmd else 1.0
                else:
                    q_status = "active"
                    heat = 1.0

                keywords = [
                    str(k).strip().lower()[:40]
                    for k in (item.get("keywords") or [])[:8]
                    if str(k).strip()
                ]
                entities = [
                    str(e).strip()[:60]
                    for e in (item.get("entities") or [])[:4]
                    if str(e).strip()
                ]
                edges = [
                    ed for ed in (item.get("edges") or [])[:4]
                    if isinstance(ed, dict) and ed.get("source") and ed.get("target")
                ]

                fact_obj = Fact(
                    content=content,
                    category=cat,
                    kind=kind,
                    scope=scope,
                    importance=max(0.1, min(1.0, imp)),
                    confidence=0.95,
                    source="llm_extraction",
                    cue=cue,
                    tags=[cat, kind, scope],
                    entities=entities,
                )
                _attach_fact_meta(
                    fact_obj,
                    evidence_speaker=raw_speaker,
                    heat_score=heat,
                    quarantine_status=q_status,
                    vault_private=is_vault,
                    event_state=ev_state,
                    keywords=keywords,
                    context_cue=context_cue,
                    linked_ids=[],
                )
                if edges:
                    self._pending_edges[self._normalize(content)] = edges
                extracted.append(fact_obj)

            # Если Фаза 1 осознанно вернула {"facts": []}, не тратим ещё вызов
            if isinstance(facts_list, list):
                return extracted
        except Exception as e:
            logger.warning(f"LLM fact extraction fallback to heuristic: {e}")

        return self.extract_facts_heuristic(clean_user, vault_private=vault_private)

    async def _top_similar_for_candidate(self, fact: Fact, active: List[Fact], limit: int = 5) -> List[Fact]:
        found: Dict[str, Fact] = {}
        try:
            items = await self.store.recall_facts(fact.content, limit=limit, include_graph_hops=False)
            for it in items or []:
                f = getattr(it, "fact", None)
                if f is not None and f.status == "active":
                    found[f.id] = f
        except Exception:
            pass
        if len(found) < limit:
            cand_terms = set(self._normalize(fact.content).split())
            scored: List[Tuple[float, Fact]] = []
            for item in active:
                if item.id in found:
                    continue
                old_terms = set(self._normalize(item.content).split())
                if not cand_terms or not old_terms:
                    continue
                jac = len(cand_terms & old_terms) / len(cand_terms | old_terms)
                if jac >= 0.2 or item.kind == fact.kind:
                    scored.append((jac + (0.1 if item.kind == fact.kind else 0.0), item))
            scored.sort(key=lambda x: x[0], reverse=True)
            for _, item in scored[: max(0, limit - len(found))]:
                found[item.id] = item
        return list(found.values())[:limit]

    async def _persist_fact_edges(self, fact: Fact) -> None:
        edges = self._pending_edges.pop(self._normalize(fact.content), None)
        if edges and hasattr(self.store, "link_entities_for_fact"):
            try:
                await self.store.link_entities_for_fact(fact, edges=edges)
            except Exception as exc:
                logger.debug("Entity edge linking failed: %s", exc)

    async def consolidate_candidates_llm(
        self,
        candidates: List[Fact],
        active: List[Fact],
        llm_client: Optional[Any] = None,
    ) -> List[str]:
        """
        Фаза 2 Mem0-консолидации: одним пакетным JSON-вызовом решает для каждого кандидата
        ADD | UPDATE | SUPERSEDE | RETRACT | NOOP относительно top-5 похожих активных фактов.
        """
        candidates = [c for c in (candidates or []) if not _is_raw_ide_fact(c)]
        if not candidates:
            return []

        saved_ids: List[str] = []
        active_list = list(active)
        decisions: Dict[int, Dict[str, Any]] = {}

        if llm_client is not None and active_list:
            cand_blocks: List[Dict[str, Any]] = []
            allowed_target_ids: set = set()
            for idx, cand in enumerate(candidates):
                similar = await self._top_similar_for_candidate(cand, active_list, limit=5)
                for s in similar:
                    allowed_target_ids.add(s.id)
                cand_blocks.append({
                    "idx": idx,
                    "content": cand.content,
                    "kind": cand.kind,
                    "scope": cand.scope,
                    "similar_active": [
                        {"id": s.id, "kind": s.kind, "scope": s.scope, "content": s.content}
                        for s in similar
                    ],
                })

            if allowed_target_ids:
                prompt = (
                    "Сравни новые факты с уже сохранёнными похожими и выбери ровно одно действие на каждый idx:\n"
                    "- ADD: принципиально новый факт;\n"
                    "- UPDATE: уточняет/дополняет старый факт без противоречия (нужны target_id и merged_content);\n"
                    "- SUPERSEDE: старый факт сменился/устарел (нужен target_id);\n"
                    "- RETRACT: игрок опроверг старый факт или назвал ошибкой (нужен target_id и reason);\n"
                    "- NOOP: смысл уже полностью сохранён в target_id.\n\n"
                    f"Входные данные: {json.dumps(cand_blocks, ensure_ascii=False)}\n\n"
                    'Верни ТОЛЬКО JSON: {"decisions": [{"idx": 0, "op": "ADD|UPDATE|SUPERSEDE|RETRACT|NOOP", '
                    '"target_id": null, "merged_content": null, "reason": null}]}'
                )
                try:
                    from backend.hygiene.budget import scoped_llm_channel

                    with scoped_llm_channel("consolidation"):
                        raw = await llm_client.generate(
                            [{"role": "user", "content": prompt}],
                            temperature=0.05,
                            max_tokens=1600,
                        )
                    if not raw or "небольшие помехи в канале связи" in str(raw):
                        raise RuntimeError("LLM backend returned fallback/empty during consolidation")
                    clean_json = re.sub(r'^```json\s*|\s*```$', '', str(raw).strip(), flags=re.IGNORECASE)
                    if not clean_json.startswith("{") and "{" in clean_json and "}" in clean_json:
                        clean_json = clean_json[clean_json.find("{"):clean_json.rfind("}") + 1]
                    parsed = json.loads(clean_json)
                    for dec in parsed.get("decisions", []):
                        idx_val = dec.get("idx")
                        if isinstance(idx_val, int) and 0 <= idx_val < len(candidates):
                            tid = dec.get("target_id")
                            if tid is not None and tid not in allowed_target_ids:
                                dec["target_id"] = None
                            decisions[idx_val] = dec
                except Exception as exc:
                    logger.debug("Phase 2 LLM consolidation fallback to deterministic: %s", exc)

        quarantined_by_md5: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        if hasattr(self.store, "list_quarantined_facts"):
            try:
                for qrow in await self.store.list_quarantined_facts(limit=200):
                    qkey = (str(qrow.get("kind") or "fact"), str(qrow.get("scope") or "user"), fact_content_md5(qrow.get("content") or ""))
                    quarantined_by_md5[qkey] = qrow
            except Exception:
                pass

        for idx, fact in enumerate(candidates):
            # Mem0 speaker-split safety belt before persistence.
            speaker = str(getattr(fact, "evidence_speaker", "user") or "user").lower()
            if fact.kind == "rule" and fact.scope == "user" and speaker != "user":
                continue

            dec = decisions.get(idx)
            op = str((dec or {}).get("op") or "").upper().strip()
            target_id = (dec or {}).get("target_id")

            # MD5 dedup against quarantined facts: 2nd mention promotes pending_confirm -> active.
            cand_md5 = fact_content_md5(fact.content)
            q_match = quarantined_by_md5.get((fact.kind, fact.scope, cand_md5))
            if q_match is not None and hasattr(self.store, "boost_fact_heat"):
                promoted = await self.store.boost_fact_heat(str(q_match["id"]), delta=1.0)
                if promoted is not None:
                    saved_ids.append(str(q_match["id"]))
                    continue

            # Deterministic MD5 dedup against active facts: boost heat and avoid duplicates.
            exact_dup = next(
                (item for item in active_list if item.kind == fact.kind and fact_content_md5(item.content) == cand_md5),
                None,
            )
            if exact_dup is not None:
                if hasattr(self.store, "boost_fact_heat"):
                    await self.store.boost_fact_heat(exact_dup.id, delta=0.5)
                saved_ids.append(exact_dup.id)
                continue

            if op == "NOOP" and target_id:
                saved_ids.append(target_id)
                continue

            if op == "UPDATE" and target_id and hasattr(self.store, "update_fact"):
                merged = str(dec.get("merged_content") or fact.content).strip()
                if await self.store.update_fact(
                    target_id,
                    merged,
                    importance=fact.importance,
                    tags=fact.tags,
                    entities=fact.entities,
                ):
                    await self._persist_fact_edges(fact.model_copy(update={"id": target_id}))
                    saved_ids.append(target_id)
                    continue

            if op == "SUPERSEDE" and target_id:
                try:
                    new_id = await self.store.supersede_fact(target_id, fact)
                    await self._persist_fact_edges(fact)
                    saved_ids.append(new_id)
                    active_list = [item for item in active_list if item.id != target_id]
                    active_list.insert(0, fact)
                    continue
                except ValueError:
                    pass

            if op == "RETRACT" and target_id:
                reason = str(dec.get("reason") or "Опровергнуто в диалоге")[:120]
                if await self.store.retract_fact(target_id, reason):
                    active_list = [item for item in active_list if item.id != target_id]
                    continue

            # Deterministic fallback (used when LLM skipped/absent or op == ADD)
            corrected = self._find_correction(fact, active_list)
            if corrected is not None:
                try:
                    new_id = await self.store.supersede_fact(corrected.id, fact)
                except ValueError:
                    new_id = await self.store.remember_fact(fact)
                await self._persist_fact_edges(fact)
                saved_ids.append(new_id)
                active_list = [item for item in active_list if item.id != corrected.id]
                active_list.insert(0, fact)
                continue

            new_id = await self.store.remember_fact(fact)
            await self._persist_fact_edges(fact)
            saved_ids.append(new_id)
            active_list.insert(0, fact)

        return saved_ids

    async def process_turn(
        self,
        user_message: str,
        monika_reply: str = "",
        player_name: Optional[str] = None,
        affection: Optional[float] = None,
        llm_client: Optional[Any] = None,
        no_memory_consolidation: bool = False,
        *,
        agent_response: Optional[str] = None,
        temporary_chat: bool = False,
        vault_private: bool = False,
        reminder_store: Optional[Any] = None,
        outcome_resolver: Optional[EventOutcomeResolver] = None,
        dossier_store: Optional[Any] = None,
    ) -> List[str]:
        """
        Mem0-style 2-фазная обработка завершённого хода (бюджет <= 2 LLM-вызова):
        0 вызовов и 0 записей при temporary_chat=True;
        0 вызовов на пустые/маркерные реплики или при no_memory_consolidation=True;
        1 вызов если новых фактов не найдено;
        2 вызова если есть кандидаты для сравнения с памятью.
        """
        if not monika_reply and agent_response:
            monika_reply = str(agent_response)
        hyg_skip = False
        hyg_temp = False
        try:
            from backend.hygiene.budget import get_turn_hygiene_context

            hyg = get_turn_hygiene_context()
            hyg_skip = bool(getattr(hyg, "no_memory_consolidation", False))
            hyg_temp = bool(getattr(hyg, "temporary_chat", False))
        except Exception:
            hyg_skip = False
            hyg_temp = False

        # C39 / BC-5 Temporary Chat bypass: zero writes to facts, core_memory, or reminders.
        if temporary_chat or hyg_temp:
            return []

        stripped = (user_message or "").strip()
        is_nonverbal_marker = stripped.startswith("[") and stripped.endswith("]")
        if no_memory_consolidation or hyg_skip or is_nonverbal_marker or len(stripped) < 3:
            extracted: List[Fact] = []
        elif llm_client is not None and len(stripped) >= 6:
            extracted = await self.extract_facts_llm_async(
                user_message,
                monika_reply,
                llm_client,
                vault_private=vault_private,
            )
        else:
            extracted = self.extract_facts_heuristic(user_message, vault_private=vault_private)

        if vault_private:
            for item in extracted:
                _attach_fact_meta(item, vault_private=True)

        saved_fact_ids: List[str] = []
        if extracted:
            has_vault_cand = bool(vault_private or any(getattr(c, "vault_private", False) for c in extracted))
            active = await self.store.list_active_facts(limit=200, include_vault_private=has_vault_cand)
            saved_fact_ids = await self.consolidate_candidates_llm(extracted, active, llm_client=llm_client)

        # Wire extracted user-scoped facts into PlayerDossier diff proposals (non-destructive).
        if (
            dossier_store is not None
            and saved_fact_ids
            and not vault_private
            and hasattr(dossier_store, "propose_update")
            and hasattr(dossier_store, "get_dossier")
        ):
            try:
                saved_id_set = set(saved_fact_ids)
                dossier = await dossier_store.get_dossier()
                for idx, cand in enumerate(extracted):
                    if getattr(cand, "scope", "user") != "user":
                        continue
                    if getattr(cand, "vault_private", False):
                        continue
                    if getattr(cand, "kind", "fact") == "todo":
                        continue
                    if getattr(cand, "event_state", "none") in ("completed", "cancelled", "expired"):
                        continue
                    cand_text = str(getattr(cand, "content", "") or "").strip()
                    if len(cand_text) < 4:
                        continue
                    bid, fkey = map_fact_to_dossier_target(
                        getattr(cand, "category", ""),
                        getattr(cand, "kind", "fact"),
                        cand_text,
                    )
                    if bid not in dossier.blocks:
                        bid, fkey = ("monika_custom_notes", "free_notes")
                    current_data = dossier.blocks[bid].data
                    cur_val = current_data.get(fkey)
                    if fkey == "hard_limits":
                        existing_list = list(cur_val) if isinstance(cur_val, list) else []
                        if cand_text in existing_list:
                            continue
                        patch = {fkey: existing_list + [cand_text]}
                    else:
                        existing_txt = str(cur_val or "").strip()
                        if cand_text.lower() in existing_txt.lower():
                            continue
                        new_txt = f"{existing_txt}\n{cand_text}".strip() if existing_txt else cand_text
                        patch = {fkey: new_txt}
                    nid = getattr(cand, "id", None) or (saved_fact_ids[idx] if idx < len(saved_fact_ids) else saved_fact_ids[0])
                    if str(nid) not in saved_id_set and saved_fact_ids:
                        nid = saved_fact_ids[0]
                    await dossier_store.propose_update(
                        str(nid),
                        bid,
                        patch,
                        rationale=f"Из диалога: {cand_text[:180]}",
                    )
            except Exception as exc:
                logger.warning("Dossier proposal wiring failed during process_turn: %s", exc)

        # BUG-08 / BUG-11: atomically resolve completed/cancelled expectations and linked auto_agenda reminders.
        if not is_nonverbal_marker and len(stripped) >= 4:
            resolver = outcome_resolver or EventOutcomeResolver(
                memory_store=self.store,
                reminder_store=reminder_store,
            )
            try:
                planned_facts = (
                    await self.store.list_facts(event_state="planned", limit=100)
                    if hasattr(self.store, "list_facts")
                    else await self.store.list_active_facts(limit=100)
                )
                active_reminders = (
                    await reminder_store.list_active(limit=100)
                    if reminder_store is not None and hasattr(reminder_store, "list_active")
                    else []
                )
                if planned_facts or active_reminders:
                    await resolver.resolve_turn_outcomes(
                        user_message,
                        planned_facts,
                        active_reminders,
                        resolved_by_fact_id=saved_fact_ids[0] if saved_fact_ids else None,
                    )
            except Exception as exc:
                logger.warning("EventOutcomeResolver failed during process_turn: %s", exc)

        core = await self.store.get_core_memory()
        updated = False

        if player_name and player_name != core.player_name:
            core.player_name = player_name
            updated = True

        if affection is not None and abs(affection - core.affection_level) > 0.01:
            core.affection_level = affection
            if affection >= 100:
                core.affection_status = "ENAMORED"
            elif affection >= 30:
                core.affection_status = "AFFECTIONATE"
            elif affection >= 0:
                core.affection_status = "NORMAL"
            else:
                core.affection_status = "DISTRESSED"
            updated = True

        memory_facts = await self.store.list_active_facts(
            kinds=["preference", "rule", "intent", "procedural"],
            limit=20,
            include_vault_private=False,
            include_quarantined=False,
        )
        preserved_named = {
            k: v
            for k, v in core.active_player_preferences.items()
            if not re.fullmatch(r"[0-9a-f]{8}", str(k))
        }
        dynamic_prefs = {
            fact.id[:8]: fact.content
            for fact in memory_facts
            if fact.source != "MAS_SAVE"
            and fact.scope != "session"
            and not getattr(fact, "vault_private", False)
            and getattr(fact, "quarantine_status", "active") == "active"
            and getattr(fact, "event_state", "none") not in ("completed", "cancelled", "expired")
        }
        rebuilt = {**preserved_named, **dynamic_prefs}
        if rebuilt != core.active_player_preferences:
            core.active_player_preferences = rebuilt
            updated = True

        if updated:
            await self.store.update_core_memory(core)

        return saved_fact_ids

    async def consolidate_activity_session(
        self,
        *,
        session_summary: str,
        app_name: str,
        kind: str = "work",
        duration_minutes: float = 0.0,
        llm_client: Optional[Any] = None,
    ) -> List[str]:
        """Превращает завершённую сессию активности ПК в procedural/intent/fact без плодения дублей."""
        clean_app = (app_name or "").strip()[:80]
        clean_sum = _strip_raw_ide_payload(session_summary or "")[:240]
        if not clean_app or duration_minutes < 10.0:
            return []

        fact_kind = "intent" if kind == "work" else ("procedural" if duration_minutes >= 45 else "fact")
        content = f"Игрок работает над проектом в {clean_app}: {clean_sum}" if fact_kind == "intent" else (
            f"Игрок проводит время за {clean_app} ({int(round(duration_minutes))} мин)"
        )
        cand = Fact(
            content=content,
            category="projects" if fact_kind == "intent" else "interests",
            kind=fact_kind,
            scope="user",
            importance=0.65,
            confidence=0.85,
            source="perception_session",
            cue=clean_app[:40],
            tags=[fact_kind, clean_app.lower()],
            entities=[clean_app],
        )
        active = await self.store.list_active_facts(limit=200)
        return await self.consolidate_candidates_llm([cand], active, llm_client=llm_client)

    async def deduplicate_active_facts(
        self,
        llm_client: Optional[Any] = None,
        *,
        dry_run: bool = True,
    ) -> Dict[str, Any]:
        """Находит и (при dry_run=False) склеивает похожие активные факты через supersede_fact/update_fact."""
        active = await self.store.list_active_facts(limit=300)
        stop = {"игрок", "моника", "очень", "всегда", "это", "что", "для"}
        clusters: List[List[Fact]] = []
        used = set()

        def _terms(txt: str) -> set:
            return {w[:max(4, len(w) - 2)] if len(w) >= 5 else w for w in self._normalize(txt).split() if len(w) >= 3} - stop

        for i, f1 in enumerate(active):
            if f1.id in used:
                continue
            t1 = _terms(f1.content)
            if not t1:
                continue
            group = [f1]
            for f2 in active[i + 1:]:
                if f2.id in used or f2.kind != f1.kind or f2.scope != f1.scope:
                    continue
                if self._negated(f1.content) != self._negated(f2.content):
                    continue
                t2 = _terms(f2.content)
                if not t2:
                    continue
                jac = len(t1 & t2) / len(t1 | t2)
                if jac >= 0.55:
                    group.append(f2)
            if len(group) > 1:
                for g in group:
                    used.add(g.id)
                clusters.append(group)

        merged_preview: List[Dict[str, Any]] = []
        applied = 0
        for group in clusters:
            group_sorted = sorted(group, key=lambda x: (x.importance, len(x.content), x.created_at), reverse=True)
            keeper = group_sorted[0]
            dups = group_sorted[1:]
            merged_preview.append({
                "keeper_id": keeper.id,
                "keeper_content": keeper.content,
                "kind": keeper.kind,
                "scope": keeper.scope,
                "duplicates": [{"id": d.id, "content": d.content} for d in dups],
            })
            if not dry_run:
                for d in dups:
                    if await self.store.retract_fact(d.id, f"Дубль объединён с {keeper.id[:8]}"):
                        applied += 1

        return {
            "dry_run": dry_run,
            "clusters_found": len(merged_preview),
            "duplicates_removed": applied,
            "clusters": merged_preview,
        }

    @staticmethod
    def _normalize(text: str) -> str:
        return re.sub(r'\s+', ' ', re.sub(r'[^\wа-яА-ЯёЁ]+', ' ', text.lower())).strip()

    @staticmethod
    def _negated(text: str) -> bool:
        lowered = text.lower()
        return any(marker in lowered for marker in
                   ("не люблю", "ненавижу", "не нравится", "перестал", "больше не", "терпеть не могу"))

    def _find_correction(self, fact: Fact, active: List[Fact]) -> Optional[Fact]:
        """Only an opposite statement about the same object corrects a fact."""
        if fact.kind != "preference":
            return None
        stop = {"игрок", "люблю", "нравится", "не", "больше", "перестал", "любить", "очень"}
        new_terms = set(self._normalize(fact.content).split()) - stop
        if not new_terms:
            return None
        for item in active:
            if item.kind != "preference":
                continue
            if self._negated(item.content) == self._negated(fact.content):
                continue
            old_terms = set(self._normalize(item.content).split()) - stop
            if old_terms and len(new_terms & old_terms) / len(new_terms | old_terms) >= 0.5:
                return item
        return None
