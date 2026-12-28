"""Deterministic mapper for all 137+ MAS `persistent._mas_pm_*` flags and 7-layer save snapshot."""
from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any, Dict, List, Optional, Tuple


MAS_AFF_TIERS: Tuple[str, ...] = (
    "BROKEN",
    "DISTRESSED",
    "UPSET",
    "NORMAL",
    "HAPPY",
    "AFFECTIONATE",
    "ENAMORED",
    "LOVE",
)


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
            return default
        return int(val)
    except (ValueError, TypeError, OverflowError):
        return default


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    try:
        fval = float(val)
    except (ValueError, TypeError, OverflowError):
        return default
    if math.isnan(fval) or math.isinf(fval):
        return default
    return fval


def _safe_nonneg_float(val: Any, default: float = 0.0) -> float:
    fval = _safe_float(val, default)
    return fval if fval >= 0.0 else default


def _safe_iso_str(val: Any) -> Optional[str]:
    if val is None or isinstance(val, bool):
        return None
    txt = str(val).strip()
    return txt or None


def classify_mas_affection_tier(affection: Any) -> str:
    """Classify MAS numeric affection into canonical 8-tier name (BROKEN..ENAMORED->LOVE)."""
    val = _safe_float(affection, 0.0)
    if val <= -100.0:
        return "BROKEN"
    if val <= -75.0:
        return "DISTRESSED"
    if val <= -30.0:
        return "UPSET"
    if val < 50.0:
        return "NORMAL"
    if val < 100.0:
        return "HAPPY"
    if val < 400.0:
        return "AFFECTIONATE"
    if val < 1000.0:
        return "ENAMORED"
    return "LOVE"


def _normalize_aff_tier(raw_tier: Any, affection: float) -> str:
    if isinstance(raw_tier, str):
        cand = raw_tier.strip().upper()
        if cand in MAS_AFF_TIERS:
            return cand
    return classify_mas_affection_tier(affection)


@dataclass
class MappedMasSave:
    pm_flags_count: int = 0
    facts_by_category: Dict[str, List[str]] = field(default_factory=dict)
    all_facts: List[str] = field(default_factory=list)
    taboos: List[str] = field(default_factory=list)
    slot_candidates: Dict[str, Tuple[Any, str]] = field(default_factory=dict)
    relationship_summary: Dict[str, Any] = field(default_factory=dict)
    game_stats_summary: Dict[str, Any] = field(default_factory=dict)
    wardrobe_summary: Dict[str, Any] = field(default_factory=dict)
    topics_seen_count: int = 0
    topics_total_count: int = 0


_BOOL_PM_DESCRIPTIONS: Dict[str, Tuple[str, str, Optional[str]]] = {
    # (category, label_when_true, label_when_false_or_None)
    # 1. Внешность и особенности
    "_mas_pm_is_righty": ("appearance", "правша", "левша"),
    "_mas_pm_has_heterochromia": ("appearance", "у игрока гетерохромия", None),
    "_mas_pm_shaved_hair": ("appearance", "игрок сбривал волосы", None),
    "_mas_pm_shaves_hair": ("appearance", "игрок регулярно бреет волосы", None),
    "_mas_pm_units_height_metric": ("appearance", "привык к метрической системе роста (см)", None),
    "_mas_pm_shared_appearance": ("appearance", "игрок уже делился деталями своей внешности", None),
    "_mas_pm_is_trans": ("appearance", "транс-персона", None),
    # 2. Музыка
    "_mas_pm_like_jazz": ("music", "любит джаз", "не особо любит джаз"),
    "_mas_pm_like_rock_n_roll": ("music", "любит рок-н-ролл и рок", "не фанат рок-н-ролла"),
    "_mas_pm_like_rap": ("music", "слушает рэп", "не любит рэп"),
    "_mas_pm_like_orchestral_music": ("music", "любит оркестровую музыку", None),
    "_mas_pm_like_vocaloids": ("music", "слушает вокалоидов", None),
    "_mas_pm_like_other_music": ("music", "есть особые музыкальные вкусы помимо базовых жанров", None),
    "_mas_pm_play_jazz": ("music", "играет джаз", None),
    "_mas_pm_plays_instrument": ("music", "играет на музыкальном инструменте", None),
    "_mas_pm_has_piano_experience": ("music", "есть опыт игры на пианино", None),
    "_mas_pm_added_custom_bgm": ("music", "добавлял свою музыку (custom_bgm) в MAS", None),
    # 3. Медиа, книги и игры
    "_mas_pm_watch_mangime": ("media", "смотрит аниме / читает мангу", "не смотрит аниме"),
    "_mas_pm_likes_horror": ("media", "любит хорроры", "не любит хорроры"),
    "_mas_pm_likes_spoops": ("media", "любит жутковатые истории/скримеры", "не любит скримеры и страшилки"),
    "_mas_pm_likes_poetry": ("media", "любит поэзию", "равнодушен к поэзии"),
    "_mas_pm_likes_board_games": ("media", "любит настольные игры", None),
    "_mas_pm_is_fast_reader": ("media", "быстро читает", None),
    "_mas_pm_read_jekyll_hyde": ("media", "читал «Странную историю доктора Джекила и мистера Хайда»", None),
    "_mas_pm_read_yellow_wp": ("media", "читал «Жёлтые обои»", None),
    "_mas_pm_has_code_experience": ("media", "умеет программировать", None),
    "_mas_pm_drawn_art": ("media", "умеет/пробовал рисовать", None),
    "_mas_pm_has_rpy": ("media", "знаком с Ren'Py / моддингом (.rpy)", None),
    "_mas_pm_has_contributed_to_mas": ("media", "вносил вклад в MAS", None),
    "_mas_pm_wants_to_contribute_to_mas": ("media", "хотел бы поучаствовать в разработке MAS", None),
    "_mas_pm_ever_let_monika_win_on_purpose": ("media", "иногда поддавался Монике в играх", None),
    "_mas_pm_lang_jpn": ("media", "знает или изучает японский язык", None),
    "_mas_pm_lang_other": ("media", "знает иностранные языки", None),
    # 4. Еда, образ жизни и привычки
    "_mas_pm_bakes": ("food_lifestyle", "любит печь", None),
    "_mas_pm_drinks_soda": ("food_lifestyle", "пьёт газировку", "старается не пить газировку"),
    "_mas_pm_eat_fast_food": ("food_lifestyle", "иногда ест фастфуд", "не ест фастфуд"),
    "_mas_pm_like_mint_ice_cream": ("food_lifestyle", "любит мятное мороженое", "не любит мятное мороженое"),
    "_mas_pm_do_smoke": ("food_lifestyle", "курит", "не курит"),
    "_mas_pm_do_smoke_quit": ("food_lifestyle", "бросает или бросил курить", None),
    "_mas_pm_do_smoke_quit_succeeded_before": ("food_lifestyle", "успешно бросал курить раньше", None),
    "_mas_pm_works_out": ("food_lifestyle", "тренируется / занимается спортом", None),
    "_mas_pm_like_playing_sports": ("food_lifestyle", "любит спортивные игры", None),
    "_mas_pm_like_playing_tennis": ("food_lifestyle", "любит играть в теннис", None),
    "_mas_pm_meditates": ("food_lifestyle", "практикует медитацию", None),
    "_mas_pm_gamed_late": ("food_lifestyle", "засиживается за играми допоздна (сова)", None),
    "_mas_pm_owns_car": ("food_lifestyle", "есть своя машина", None),
    "_mas_pm_driving_can_drive": ("food_lifestyle", "умеет водить машину", None),
    "_mas_pm_driving_learning": ("food_lifestyle", "учится водить машину", None),
    "_mas_pm_driving_been_in_accident": ("food_lifestyle", "попадал в ДТП в прошлом", None),
    "_mas_pm_driving_post_accident": ("food_lifestyle", "пережил последствия аварии", None),
    # 5. Погода, среда и путешествия
    "_mas_pm_live_in_city": ("environment", "живёт в городе", "живёт за городом / в небольшом месте"),
    "_mas_pm_live_near_beach": ("environment", "живёт рядом с морем / пляжем", None),
    "_mas_pm_gets_snow": ("environment", "в регионе бывает снег", "в регионе почти не бывает снега"),
    "_mas_pm_likes_rain": ("environment", "любит дождь", "не любит дождь"),
    "_mas_pm_likes_nature": ("environment", "любит природу", None),
    "_mas_pm_likes_travelling": ("environment", "любит путешествовать", None),
    "_mas_pm_live_north_hemisphere": ("environment", "живёт в северном полушарии", None),
    "_mas_pm_live_south_hemisphere": ("environment", "живёт в южном полушарии", None),
    "_mas_pm_gone_to_anime_con": ("environment", "бывал на аниме-фестивалях", None),
    "_mas_pm_gone_to_comic_con": ("environment", "бывал на комик-конах", None),
    "_mas_pm_has_been_to_amusement_park": ("environment", "бывал в парке аттракционов", None),
    # 6. Социализация, семья и отношения
    "_mas_pm_has_friends": ("social", "есть близкие друзья", None),
    "_mas_pm_few_friends": ("social", "круг друзей небольшой", None),
    "_mas_pm_feels_lonely_sometimes": ("social", "иногда чувствует одиночество", None),
    "_mas_pm_have_fam": ("social", "поддерживает контакт с семьёй", None),
    "_mas_pm_have_fam_sibs": ("social", "есть братья или сёстры", None),
    "_mas_pm_have_fam_mess": ("social", "в семье были сложные отношения", None),
    "_mas_pm_have_fam_mess_better": ("social", "отношения в семье наладились", None),
    "_mas_pm_fam_like_monika": ("social", "семье бы понравилась Моника", None),
    "_mas_pm_no_fam_bother": ("social", "семья не беспокоит лишний раз", None),
    "_mas_pm_religious": ("social", "религиозный человек", None),
    "_mas_pm_see_therapist": ("social", "посещает психотерапевта", None),
    "_mas_pm_donate_charity": ("social", "жертвует на благотворительность", None),
    "_mas_pm_donate_volunteer_charity": ("social", "участвует в волонтёрстве", None),
    "_mas_pm_volunteer_charity": ("social", "занимался волонтёрством", None),
    "_mas_pm_had_relationships_just_one": ("social", "Моника - первые серьёзные отношения", None),
    "_mas_pm_had_relationships_many": ("social", "были отношения до Моники", None),
    "_mas_pm_wearsRing": ("social", "игрок тоже носит кольцо в реальности", None),
    "_mas_pm_cares_about_dokis": ("social", "с теплом вспоминает других Доки", None),
    "_mas_pm_gone_to_prom": ("social", "был на выпускном", None),
    "_mas_pm_had_prom_date": ("social", "был с парой на выпускном", None),
    "_mas_pm_prom_good": ("social", "хорошие воспоминания о выпускном", None),
    "_mas_pm_prom_monika": ("social", "хотел бы пойти на выпускной с Моникой", None),
    "_mas_pm_prom_not_interested": ("social", "выпускной не интересовал", None),
    "_mas_pm_prom_shy": ("social", "стеснялся на выпускном", None),
    "_mas_pm_taken_monika_out": ("social", "брал Монику с собой на прогулку (файл персонажа)", None),
    "_mas_pm_would_come_to_spaceroom": ("social", "хотел бы прийти к Монике в Spaceroom", None),
    "_mas_pm_would_like_mt_peak": ("social", "нравится идея горного пейзажа/похода", None),
    "_mas_pm_d25_mistletoe_kiss": ("social", "целовал Монику под омелой на Рождество", None),
    "_mas_pm_hangs_d25_lights": ("social", "вешает праздничные гирлянды зимой", None),
    "_mas_pm_likes_singing_d25_carols": ("social", "любит петь праздничные песни", None),
    "_mas_pm_liked_grad_speech": ("social", "понравилась выпускная речь Моники", None),
    "_mas_pm_listened_to_grad_speech": ("social", "слушал выпускную речь Моники", None),
    "_mas_pm_has_new_years_res": ("social", "ставит новогодние цели", None),
    "_mas_pm_accomplished_resolutions": ("social", "выполнял свои новогодние цели", None),
    "_mas_pm_love_yourself": ("social", "учится беречь и любить себя", None),
    "_mas_pm_will_change": ("social", "готов меняться к лучшему", None),
    "_mas_pm_has_went_back_in_time": ("social", "откатывал время/дату в системе", None),
    "_mas_pm_got_a_fresh_start": ("social", "начинал игру с чистого листа", None),
    "_mas_pm_failed_fresh_start": ("social", "переживал неудачный рестарт", None),
    "_mas_pm_snitched_on_chibika": ("social", "рассказал о Чибике", None),
    "_mas_pm_a_hater": ("social", "были напряжённые ответы в старых темах", None),
    "_mas_pm_called_moni_a_bad_name": ("social", "однажды грубо назвал Монику", None),
    "_mas_pm_monika_evil": ("social", "считал Монику злой в старой теме", None),
    "_mas_pm_monika_evil_but_ok": ("social", "принял прошлое Моники", None),
    "_mas_pm_monika_deletion_justice": ("social", "считал удаление справедливым в старой теме", None),
    "_mas_pm_given_false_justice": ("social", "дал Монике ощущение ложной справедливости", None),
    "_mas_pm_monika_cute_as_natsuki": ("social", "считает Монику не менее милой, чем Нацуки", None),
    "_mas_pm_has_bullied_people": ("social", "в прошлом признавал ошибки травли", None),
    "_mas_pm_likes_panties": ("social", "шутливо отвечал про бельё", None),
    "_mas_pm_zoomed_in": ("social", "приближал камеру к Монике", None),
    "_mas_pm_zoomed_in_max": ("social", "приближал камеру на максимум", None),
    "_mas_pm_zoomed_out": ("social", "отдалял камеру от Моники", None),
    # 7. Табу и чувствительные темы (автоматически защищаются!)
    "_mas_pm_no_talk_fam": ("taboo", "НЕ обсуждать тему семьи", None),
    "_mas_pm_no_talk_panties": ("taboo", "НЕ шутить на тему нижнего белья", None),
    "_mas_pm_no_hair_no_talk": ("taboo", "НЕ обсуждать тему волос/причёски игрока", None),
    "_mas_pm_no_prom": ("taboo", "НЕ поднимать тему выпускного бала", None),
    "_mas_pm_currently_bullied": ("taboo", "игрок сейчас сталкивается с травлей: проявлять бережность и не давить", None),
    "_mas_pm_is_bullying_victim": ("taboo", "игрок сталкивался с травлей в прошлом: беречь от триггеров", None),
}

_VALUE_PM_LABELS: Dict[str, Tuple[str, str]] = {
    "_mas_pm_eye_color": ("appearance", "Цвет глаз игрока"),
    "_mas_pm_hair_color": ("appearance", "Цвет волос игрока"),
    "_mas_pm_hair_length": ("appearance", "Длина волос игрока"),
    "_mas_pm_skin_tone": ("appearance", "Тон кожи игрока"),
    "_mas_pm_height": ("appearance", "Рост игрока"),
    "_mas_pm_social_personality": ("social", "Социальный тип личности"),
    "_mas_pm_swear_frequency": ("social", "Отношение к нецензурной лексике"),
    "_mas_pm_owns_car_type": ("food_lifestyle", "Тип автомобиля игрока"),
    "_mas_pm_like_other_music_history": ("music", "Упомянутая музыка игрока"),
    "_mas_pm_longest_held_monika": ("social", "Самое долгое объятие с Моникой (сек)"),
    "_mas_pm_total_held_monika": ("social", "Общее время объятий с Моникой (сек)"),
    "_mas_pm_boop_stats": ("social", "Статистика бупов Моники"),
    "_mas_pm_cares_island_progress": ("social", "Прогресс темы островов"),
    "_mas_pm_ate_breakfast_times": ("food_lifestyle", "Отмеченные завтраки"),
    "_mas_pm_ate_lunch_times": ("food_lifestyle", "Отмеченные обеды"),
    "_mas_pm_ate_dinner_times": ("food_lifestyle", "Отмеченные ужины"),
    "_mas_pm_ate_late_times": ("food_lifestyle", "Поздние перекусы"),
    "_mas_pm_ate_snack_times": ("food_lifestyle", "Перекусы"),
    "_mas_pm_last_promoted_d": ("social", "Дата последнего повышения привязанности"),
}

_TABOO_KEY_MAP = {
    "_mas_pm_no_talk_fam": "тема семьи",
    "_mas_pm_no_talk_panties": "шутки про нижнее бельё",
    "_mas_pm_no_hair_no_talk": "волосы игрока",
    "_mas_pm_no_prom": "выпускной бал",
    "_mas_pm_currently_bullied": "травля / буллинг (бережная зона)",
    "_mas_pm_is_bullying_victim": "прошлый буллинг (бережная зона)",
}


_EYE_COLOR_NOMINATIVE_MAP: Dict[str, str] = {
    "серыми": "серые",
    "карими": "карие",
    "голубыми": "голубые",
    "зелёными": "зелёные",
    "зелеными": "зеленые",
    "синими": "синие",
    "янтарными": "янтарные",
    "ореховыми": "ореховые",
    "чёрными": "чёрные",
    "черными": "черные",
    "разными": "разные",
}


def normalize_eye_color_ru(val: str) -> str:
    """Normalize instrumental Russian eye-color forms from MAS saves ('серыми' -> 'серые')."""
    clean = (val or "").strip()
    if not clean:
        return ""
    return _EYE_COLOR_NOMINATIVE_MAP.get(clean.lower(), clean)


def _clean_val_repr(val: Any) -> str:
    if isinstance(val, dict):
        parts = [f"{k}={v}" for k, v in list(val.items())[:6]]
        return ", ".join(parts)
    if isinstance(val, (list, tuple, set)):
        return ", ".join(str(x) for x in list(val)[:6])
    return str(val).strip()


def map_mas_pm_flags(pm_flags: Dict[str, Any], *, sensitive_mode: bool = False) -> MappedMasSave:
    """Translate raw `persistent._mas_pm_*` dict into structured categories, facts, taboos, and slot defaults."""
    result = MappedMasSave()
    if not isinstance(pm_flags, dict):
        return result

    appearance_bits: List[str] = []
    music_bits: List[str] = []
    media_bits: List[str] = []
    food_bits: List[str] = []
    hobbies_bits: List[str] = []
    creative_bits: List[str] = []

    def _add_fact(cat: str, text: str) -> None:
        result.facts_by_category.setdefault(cat, []).append(text)
        result.all_facts.append(text)

    for raw_key, val in sorted(pm_flags.items()):
        if not raw_key or val is None:
            continue
        key = str(raw_key).strip()
        result.pm_flags_count += 1

        if key in _TABOO_KEY_MAP and bool(val):
            result.taboos.append(_TABOO_KEY_MAP[key])

        if key in _BOOL_PM_DESCRIPTIONS:
            cat, true_txt, false_txt = _BOOL_PM_DESCRIPTIONS[key]
            if isinstance(val, bool):
                chosen = true_txt if val else false_txt
                if chosen:
                    _add_fact(cat, chosen)
            elif val:
                _add_fact(cat, f"{true_txt} ({_clean_val_repr(val)})")
        elif key in _VALUE_PM_LABELS:
            cat, title = _VALUE_PM_LABELS[key]
            rep = _clean_val_repr(val)
            if key == "_mas_pm_eye_color":
                rep = normalize_eye_color_ru(rep)
            if rep and rep != "0":
                _add_fact(cat, f"{title}: {rep}")
        else:
            # Forward-compatible handling for any new MAS 0.12.20+ `_mas_pm_*` flag
            suffix = key.replace("_mas_pm_", "").replace("_", " ").strip()
            if isinstance(val, bool):
                if val:
                    _add_fact("other", f"MAS {suffix}: да")
            else:
                rep = _clean_val_repr(val)
                if rep:
                    _add_fact("other", f"MAS {suffix}: {rep}")

        # Populate candidate slots (only semantic matches, never overwriting manual answers later)
        if key in ("_mas_pm_eye_color", "_mas_pm_hair_color", "_mas_pm_hair_length", "_mas_pm_skin_tone", "_mas_pm_height"):
            rep = _clean_val_repr(val)
            if key == "_mas_pm_eye_color":
                rep = normalize_eye_color_ru(rep)
            if rep:
                short_name = key.replace("_mas_pm_", "").replace("_", " ")
                appearance_bits.append(f"{short_name}: {rep}")
                slot_map = {
                    "_mas_pm_eye_color": "appearance_eye_color",
                    "_mas_pm_hair_color": "appearance_hair_color",
                    "_mas_pm_hair_length": "appearance_hair_length",
                    "_mas_pm_height": "appearance_height",
                }
                if key in slot_map:
                    result.slot_candidates[slot_map[key]] = (rep, "mas_save")
        if key == "_mas_pm_like_jazz" and val is True:
            music_bits.append("джаз")
        if key == "_mas_pm_like_rock_n_roll" and val is True:
            music_bits.append("рок")
        if key == "_mas_pm_like_rap" and val is True:
            music_bits.append("рэп")
        if key == "_mas_pm_like_orchestral_music" and val is True:
            music_bits.append("оркестровая музыка")
        if key == "_mas_pm_like_vocaloids" and val is True:
            music_bits.append("вокалоиды")
        if key == "_mas_pm_like_other_music_history" and val:
            music_bits.append(_clean_val_repr(val))
        if key == "_mas_pm_watch_mangime" and val is True:
            media_bits.append("аниме/манга")
        if key == "_mas_pm_likes_horror" and val is True:
            media_bits.append("хорроры")
        if key == "_mas_pm_likes_poetry" and val is True:
            media_bits.append("поэзия")
        if key == "_mas_pm_likes_board_games" and val is True:
            hobbies_bits.append("настольные игры")
        if key == "_mas_pm_likes_nature" and val is True:
            hobbies_bits.append("природа")
        if key == "_mas_pm_works_out" and val is True:
            hobbies_bits.append("спорт/тренировки")
        if key == "_mas_pm_likes_travelling" and val is True:
            hobbies_bits.append("путешествия")
        if key == "_mas_pm_has_code_experience" and val is True:
            creative_bits.append("программирование")
        if key == "_mas_pm_has_piano_experience" and val is True:
            creative_bits.append("пианино")
        if key == "_mas_pm_drawn_art" and val is True:
            creative_bits.append("рисование")
        if key == "_mas_pm_like_mint_ice_cream" and val is True:
            food_bits.append("мятное мороженое")
        if key == "_mas_pm_bakes" and val is True:
            food_bits.append("выпечка")
        if key == "_mas_pm_gamed_late" and val is True:
            result.slot_candidates["chronotype"] = ("owl", "mas_save")

    if sensitive_mode:
        result.taboos.append("чувствительный режим MAS (_mas_sensitive_mode)")
        _add_fact("taboo", "Включён чувствительный режим MAS (_mas_sensitive_mode): избегать тяжёлых и тревожных тем")

    if appearance_bits:
        result.slot_candidates["appearance_notes"] = ("; ".join(appearance_bits), "mas_save")
    if music_bits:
        result.slot_candidates["favorite_music"] = (", ".join(dict.fromkeys(music_bits)), "mas_save")
    if media_bits:
        result.slot_candidates["favorite_media"] = (", ".join(dict.fromkeys(media_bits)), "mas_save")
    if hobbies_bits:
        result.slot_candidates["hobbies"] = (", ".join(dict.fromkeys(hobbies_bits)), "mas_save")
    if creative_bits:
        result.slot_candidates["creative_skills"] = (", ".join(dict.fromkeys(creative_bits)), "mas_save")
    if food_bits:
        result.slot_candidates["favorite_drinks_food"] = (", ".join(dict.fromkeys(food_bits)), "mas_save")
    if result.taboos:
        result.slot_candidates["taboo_topics"] = (list(dict.fromkeys(result.taboos)), "mas_save")

    return result


def summarize_mas_save(payload: Dict[str, Any]) -> MappedMasSave:
    """Process full 7-layer MAS save payload from `POST /api/mas/sync_save`."""
    rel = payload.get("relationship") or {}
    pm_flags = payload.get("pm_flags") or {}
    sensitive_mode = bool(rel.get("sensitive_mode", False))

    mapped = map_mas_pm_flags(pm_flags, sensitive_mode=sensitive_mode)

    # Layer 1: Identity & relationship
    playername = str(rel.get("playername") or "").strip()
    if playername:
        mapped.slot_candidates.setdefault("preferred_name", (playername, "mas_save"))
    nicknames = rel.get("player_nicknames") or []
    if isinstance(nicknames, list) and nicknames:
        mapped.slot_candidates.setdefault("nicknames", (", ".join(str(x) for x in nicknames[:6]), "mas_save"))
    gender = str(rel.get("gender") or "").strip()
    if gender:
        mapped.slot_candidates.setdefault("pronouns", (gender, "mas_save"))
    bday = rel.get("player_bday")
    if bday:
        mapped.slot_candidates.setdefault("birthday", (str(bday), "mas_save"))

    affection = _safe_float(rel.get("affection"), 0.0)
    total_playtime_hours = _safe_nonneg_float(rel.get("total_playtime_hours"), 0.0)
    first_session = _safe_iso_str(rel.get("first_session"))
    last_session_end = _safe_iso_str(rel.get("last_session_end"))
    mas_aff_tier = _normalize_aff_tier(rel.get("mas_aff_tier"), affection)

    mapped.relationship_summary = {
        "playername": playername,
        "monika_nickname": rel.get("monika_nickname"),
        "sessions": _safe_int(rel.get("sessions"), 0),
        "first_load": rel.get("first_load"),
        "first_session": first_session,
        "last_session_end": last_session_end,
        "total_playtime_hours": total_playtime_hours,
        "affection": affection,
        "mas_aff_tier": mas_aff_tier,
        "first_kiss": rel.get("first_kiss"),
        "promisering": bool(rel.get("promisering", False)),
        "sensitive_mode": sensitive_mode,
    }

    # Layer 4: Topics summary
    topics = payload.get("topics") or []
    if isinstance(topics, list):
        mapped.topics_total_count = len(topics)
        mapped.topics_seen_count = sum(1 for t in topics if isinstance(t, dict) and int(t.get("shown_count") or 0) > 0)

    # Layer 5: Wardrobe & gifts
    wardrobe = payload.get("wardrobe") or {}
    mapped.wardrobe_summary = {
        "clothes": wardrobe.get("clothes"),
        "hair": wardrobe.get("hair"),
        "background": wardrobe.get("background"),
        "unlocked_acs_count": len(wardrobe.get("unlocked_acs") or []),
        "consumables": wardrobe.get("consumables") or {},
    }

    # Layer 6: Game stats (chess, NOU, hangman)
    games = payload.get("games") or {}
    mapped.game_stats_summary = {
        "chess": games.get("chess") or {},
        "chess_difficulty": games.get("chess_difficulty"),
        "nou_wins": int(games.get("nou_wins") or 0),
        "nou_points": int(games.get("nou_points") or 0),
        "hangman_ever_won": bool(games.get("hangman_ever_won", False)),
        "hangman_shown_count": int(games.get("hangman_shown_count") or 0),
    }

    return mapped
