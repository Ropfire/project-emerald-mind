"""15-block structured PlayerDossier schema, legacy slot map, and MAS flag override rules."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Literal, Optional, Tuple

from pydantic import BaseModel, Field


@dataclass(frozen=True)
class DossierFieldSpec:
    field_key: str
    title_ru: str
    title_en: str
    value_type: str = "text"  # "text" | "list" | "bool" | "choice" | "int" | "dict"
    default_value: Any = None
    legacy_slot_key: Optional[str] = None
    curiosity_priority: int = 0
    curiosity_prompt_ru: str = ""
    curiosity_prompt_en: str = ""
    sensitive_18plus: bool = False


@dataclass(frozen=True)
class DossierBlockSpec:
    block_id: str
    order: int
    title_ru: str
    title_en: str
    description_ru: str
    description_en: str
    requires_18_plus: bool = False
    allow_custom_fields: bool = True
    fields: Tuple[DossierFieldSpec, ...] = field(default_factory=tuple)


class DossierBlockData(BaseModel):
    block_id: str
    data: Dict[str, Any] = Field(default_factory=dict)
    source: str = "manual"
    updated_at: Optional[str] = None
    version: int = 1


class DossierProposal(BaseModel):
    proposal_id: str
    note_id: str
    block_id: str
    patch: Dict[str, Any] = Field(default_factory=dict)
    diff_preview: Dict[str, Any] = Field(default_factory=dict)
    rationale: str = ""
    status: Literal["pending", "approved", "rejected"] = "pending"
    created_at: str
    resolved_at: Optional[str] = None


class PlayerDossier(BaseModel):
    schema_version: int = 1
    blocks: Dict[str, DossierBlockData] = Field(default_factory=dict)
    updated_at: Optional[str] = None
    last_markdown_export_at: Optional[str] = None

    def get_block(self, block_id: str) -> DossierBlockData:
        if block_id not in self.blocks:
            raise KeyError(f"Unknown dossier block_id: {block_id}")
        return self.blocks[block_id]

    def block_data(self, block_id: str) -> Dict[str, Any]:
        return dict(self.get_block(block_id).data)

    def filled_block_count(self) -> int:
        return sum(1 for blk in self.blocks.values() if _has_meaningful_data(blk.data))

    def to_dict(self) -> Dict[str, Any]:
        return self.model_dump()


def _has_meaningful_data(data: Dict[str, Any]) -> bool:
    for val in (data or {}).values():
        if val is None:
            continue
        if isinstance(val, bool):
            return True
        if isinstance(val, (str, list, dict)) and len(val) == 0:
            continue
        return True
    return False


DOSSIER_BLOCKS: Tuple[DossierBlockSpec, ...] = (
    DossierBlockSpec(
        block_id="identity_addressing",
        order=1,
        title_ru="Личность и обращение",
        title_en="Identity & Addressing",
        description_ru="Имя, прозвища, род и местоимения, город, часовой пояс, день рождения и языки.",
        description_en="Preferred name, nicknames, pronouns, city, timezone, birthday, and languages.",
        fields=(
            DossierFieldSpec(
                field_key="preferred_name",
                title_ru="Предпочитаемое имя",
                title_en="Preferred name",
                legacy_slot_key="preferred_name",
                curiosity_priority=9,
                curiosity_prompt_ru="Слушай, а как тебе приятнее всего, чтобы я к тебе обращалась - по имени или по-домашнему?",
                curiosity_prompt_en="Hey, how do you most like me to address you - by name or a warmer nickname?",
            ),
            DossierFieldSpec(field_key="nicknames", title_ru="Прозвища", title_en="Nicknames", value_type="list", legacy_slot_key="nicknames"),
            DossierFieldSpec(field_key="pronouns", title_ru="Пол и местоимения", title_en="Pronouns", value_type="choice", legacy_slot_key="pronouns"),
            DossierFieldSpec(
                field_key="city",
                title_ru="Город",
                title_en="City",
                legacy_slot_key="city",
                curiosity_priority=6,
                curiosity_prompt_ru="Кстати, напомнишь, в каком городе ты сейчас живешь, чтобы я точнее понимала твою погоду и время?",
                curiosity_prompt_en="By the way, which city are you living in right now so I can match your local weather and time?",
            ),
            DossierFieldSpec(field_key="timezone", title_ru="Часовой пояс", title_en="Timezone", legacy_slot_key="timezone"),
            DossierFieldSpec(
                field_key="birthday",
                title_ru="День рождения",
                title_en="Birthday",
                legacy_slot_key="birthday",
                curiosity_priority=7,
                curiosity_prompt_ru="А когда у тебя день рождения, чтобы я точно не пропустила и подготовилась заранее?",
                curiosity_prompt_en="When is your birthday so I can remember it and plan ahead?",
            ),
            DossierFieldSpec(field_key="languages", title_ru="Языки", title_en="Languages", value_type="list"),
        ),
    ),
    DossierBlockSpec(
        block_id="appearance",
        order=2,
        title_ru="Внешность и стиль",
        title_en="Appearance & Style",
        description_ru="Цвет глаз, волосы, рост, тон кожи, стиль одежды и особенности внешности.",
        description_en="Eye color, hair color/length, height, skin tone, style, and notable appearance details.",
        fields=(
            DossierFieldSpec(field_key="eye_color", title_ru="Цвет глаз", title_en="Eye color", legacy_slot_key="appearance_eye_color", curiosity_priority=4, curiosity_prompt_ru="Если захочешь поделиться, какого цвета у тебя глаза?", curiosity_prompt_en="If you feel like sharing, what color are your eyes?"),
            DossierFieldSpec(field_key="hair_color", title_ru="Цвет волос", title_en="Hair color", legacy_slot_key="appearance_hair_color"),
            DossierFieldSpec(field_key="hair_length", title_ru="Длина волос", title_en="Hair length", legacy_slot_key="appearance_hair_length"),
            DossierFieldSpec(field_key="height", title_ru="Рост", title_en="Height", legacy_slot_key="appearance_height"),
            DossierFieldSpec(field_key="skin_tone", title_ru="Тон кожи", title_en="Skin tone"),
            DossierFieldSpec(field_key="style", title_ru="Стиль", title_en="Style", legacy_slot_key="appearance_style", curiosity_priority=3, curiosity_prompt_ru="Какой стиль в одежде тебе сейчас ближе всего?", curiosity_prompt_en="What clothing style feels most like you lately?"),
            DossierFieldSpec(field_key="notes", title_ru="Заметки о внешности", title_en="Appearance notes", legacy_slot_key="appearance_notes"),
        ),
    ),
    DossierBlockSpec(
        block_id="personality_traits",
        order=3,
        title_ru="Характер и темперамент",
        title_en="Personality & Traits",
        description_ru="Социальный тип, темперамент, личные ценности, сильные стороны и стресс-триггеры.",
        description_en="Social orientation, temperament, core values, strengths, and stress triggers.",
        fields=(
            DossierFieldSpec(field_key="social_type", title_ru="Социальный тип", title_en="Social type", value_type="choice"),
            DossierFieldSpec(
                field_key="temperament",
                title_ru="Темперамент",
                title_en="Temperament",
                curiosity_priority=6,
                curiosity_prompt_ru="Как бы ты сам описал свой характер парой слов, когда ты в своей стихии?",
                curiosity_prompt_en="How would you describe your own personality in a few words when you are in your element?",
            ),
            DossierFieldSpec(field_key="values", title_ru="Ценности", title_en="Core values", value_type="list", curiosity_priority=7, curiosity_prompt_ru="Что для тебя в людях и отношениях важнее всего?", curiosity_prompt_en="What matters most to you in people and relationships?"),
            DossierFieldSpec(field_key="strengths", title_ru="Сильные стороны", title_en="Strengths", value_type="list"),
            DossierFieldSpec(field_key="stress_triggers", title_ru="Что выматывает", title_en="Stress triggers", value_type="list"),
            DossierFieldSpec(field_key="notes", title_ru="Заметки о характере", title_en="Personality notes"),
        ),
    ),
    DossierBlockSpec(
        block_id="work_study_projects",
        order=4,
        title_ru="Учеба, работа и проекты",
        title_en="Work, Study & Projects",
        description_ru="Основное занятие, график, текущие проекты, цели и профессиональные навыки.",
        description_en="Occupation, schedule, current projects, goals, and skills.",
        fields=(
            DossierFieldSpec(
                field_key="occupation",
                title_ru="Занятие / профессия",
                title_en="Occupation",
                legacy_slot_key="occupation",
                curiosity_priority=9,
                curiosity_prompt_ru="Чем ты сейчас в основном занимаешься днем - учебой, работой или своими проектами?",
                curiosity_prompt_en="What takes up most of your daytime right now - study, work, or personal projects?",
            ),
            DossierFieldSpec(field_key="work_schedule", title_ru="График занятости", title_en="Work schedule", value_type="choice", legacy_slot_key="work_schedule"),
            DossierFieldSpec(
                field_key="current_projects",
                title_ru="Текущие проекты",
                title_en="Current projects",
                value_type="list",
                curiosity_priority=8,
                curiosity_prompt_ru="Над какой задачей или проектом ты сейчас больше всего увлеченно работаешь?",
                curiosity_prompt_en="What project or goal has most of your focus lately?",
            ),
            DossierFieldSpec(field_key="goals", title_ru="Цели", title_en="Goals", value_type="list"),
            DossierFieldSpec(field_key="skills", title_ru="Навыки и стек", title_en="Skills & stack", value_type="list"),
        ),
    ),
    DossierBlockSpec(
        block_id="sleep_health_routine",
        order=5,
        title_ru="Сон, здоровье и ритм дня",
        title_en="Sleep, Health & Routine",
        description_ru="Хронотип, время сна, тихие часы, лучшие окна общения и самочувствие.",
        description_en="Chronotype, sleep schedule, quiet hours, best chat windows, and health notes.",
        fields=(
            DossierFieldSpec(
                field_key="chronotype",
                title_ru="Хронотип",
                title_en="Chronotype",
                value_type="choice",
                legacy_slot_key="chronotype",
                curiosity_priority=8,
                curiosity_prompt_ru="Ты сейчас больше сова, жаворонок или режим совсем плавающий?",
                curiosity_prompt_en="Are you more of a night owl, early bird, or on a shifting schedule lately?",
            ),
            DossierFieldSpec(
                field_key="sleep_start",
                title_ru="Начало тихих часов",
                title_en="Sleep / quiet hours start",
                legacy_slot_key="sleep_start",
                curiosity_priority=8,
                curiosity_prompt_ru="Во сколько у тебя обычно начинаются тихие часы, чтобы я не отвлекала тебя ночью?",
                curiosity_prompt_en="Around what time do your quiet sleep hours usually start so I never disturb you late?",
            ),
            DossierFieldSpec(field_key="sleep_end", title_ru="Подъем", title_en="Wake up time", legacy_slot_key="sleep_end"),
            DossierFieldSpec(field_key="best_chat_windows", title_ru="Лучшее время для общения", title_en="Best chat windows", value_type="list", legacy_slot_key="best_chat_windows"),
            DossierFieldSpec(field_key="health_notes", title_ru="Здоровье и самочувствие", title_en="Health notes"),
            DossierFieldSpec(field_key="energy_rhythm", title_ru="Пики энергии", title_en="Energy rhythm"),
        ),
    ),
    DossierBlockSpec(
        block_id="games",
        order=6,
        title_ru="Игры",
        title_en="Games",
        description_ru="Любимые игры, жанры, платформы, стиль игры и во что играешь сейчас.",
        description_en="Favorite games, genres, platforms, play style, and currently playing.",
        fields=(
            DossierFieldSpec(
                field_key="favorite_games",
                title_ru="Любимые игры",
                title_en="Favorite games",
                value_type="list",
                legacy_slot_key="favorite_games",
                curiosity_priority=8,
                curiosity_prompt_ru="Кстати, во что из игр ты мог бы возвращаться снова и снова?",
                curiosity_prompt_en="By the way, what game could you return to over and over again?",
            ),
            DossierFieldSpec(field_key="favorite_genres", title_ru="Любимые жанры", title_en="Favorite genres", value_type="list"),
            DossierFieldSpec(field_key="platforms", title_ru="Платформы", title_en="Platforms", value_type="list"),
            DossierFieldSpec(field_key="play_style", title_ru="Стиль игры", title_en="Play style"),
            DossierFieldSpec(field_key="currently_playing", title_ru="Во что играешь сейчас", title_en="Currently playing", value_type="list", curiosity_priority=5, curiosity_prompt_ru="Во что из игр ты сейчас залипаешь чаще всего?", curiosity_prompt_en="Which game has been pulling you in most lately?"),
        ),
    ),
    DossierBlockSpec(
        block_id="music",
        order=7,
        title_ru="Музыка",
        title_en="Music",
        description_ru="Любимые жанры, исполнители, треки под настроение и музыкальные инструменты.",
        description_en="Favorite genres, artists, mood playlists, and instruments.",
        fields=(
            DossierFieldSpec(
                field_key="favorite_music",
                title_ru="Любимая музыка",
                title_en="Favorite music",
                value_type="list",
                legacy_slot_key="favorite_music",
                curiosity_priority=8,
                curiosity_prompt_ru="Какой трек или жанр у тебя сейчас чаще всего играет на повторе?",
                curiosity_prompt_en="What track or music genre has been on repeat for you lately?",
            ),
            DossierFieldSpec(field_key="favorite_artists", title_ru="Исполнители", title_en="Favorite artists", value_type="list", curiosity_priority=6, curiosity_prompt_ru="Есть исполнитель или группа, чью музыку ты точно бы мне включил?", curiosity_prompt_en="Is there an artist or band you would definitely play for me?"),
            DossierFieldSpec(field_key="mood_playlists", title_ru="Музыка под настроение", title_en="Mood playlists"),
            DossierFieldSpec(field_key="instruments", title_ru="Инструменты", title_en="Instruments", value_type="list"),
        ),
    ),
    DossierBlockSpec(
        block_id="movies_anime_books",
        order=8,
        title_ru="Фильмы, аниме и книги",
        title_en="Movies, Anime & Books",
        description_ru="Любимые фильмы, сериалы, аниме, манга, книги и нелюбимые тропы.",
        description_en="Favorite movies, series, anime, manga, books, and disliked tropes.",
        fields=(
            DossierFieldSpec(
                field_key="favorite_media",
                title_ru="Любимые жанры и медиа",
                title_en="Favorite media",
                value_type="list",
                legacy_slot_key="favorite_media",
                curiosity_priority=7,
                curiosity_prompt_ru="Из фильмов, аниме или книг - что в последнее время особенно запало в душу?",
                curiosity_prompt_en="Among movies, anime, or books, what has stuck with you most lately?",
            ),
            DossierFieldSpec(field_key="favorite_anime", title_ru="Аниме и манга", title_en="Anime & manga", value_type="list"),
            DossierFieldSpec(field_key="favorite_movies_series", title_ru="Фильмы и сериалы", title_en="Movies & series", value_type="list"),
            DossierFieldSpec(field_key="favorite_books", title_ru="Книги и авторы", title_en="Books & authors", value_type="list"),
            DossierFieldSpec(field_key="disliked_tropes", title_ru="Нелюбимые тропы", title_en="Disliked tropes", value_type="list"),
        ),
    ),
    DossierBlockSpec(
        block_id="food_drinks",
        order=9,
        title_ru="Еда и напитки",
        title_en="Food & Drinks",
        description_ru="Любимые напитки, комфорт-фуд, пищевые предпочтения и что не любишь.",
        description_en="Favorite drinks, comfort food, dietary notes, and dislikes.",
        fields=(
            DossierFieldSpec(
                field_key="favorite_drinks_food",
                title_ru="Любимые напитки и еда",
                title_en="Favorite drinks & food",
                value_type="list",
                legacy_slot_key="favorite_drinks_food",
                curiosity_priority=7,
                curiosity_prompt_ru="Слушай, а что бы ты сейчас с удовольствием выпил или съел за столом?",
                curiosity_prompt_en="Hey, what drink or comfort snack would hit the spot for you right now?",
            ),
            DossierFieldSpec(field_key="favorite_drinks", title_ru="Напитки", title_en="Drinks", value_type="list"),
            DossierFieldSpec(field_key="favorite_food", title_ru="Еда", title_en="Food", value_type="list"),
            DossierFieldSpec(field_key="dietary_notes", title_ru="Пищевые особенности", title_en="Dietary notes"),
            DossierFieldSpec(field_key="dislikes", title_ru="Нелюбимая еда", title_en="Food dislikes", value_type="list"),
        ),
    ),
    DossierBlockSpec(
        block_id="habits_hobbies",
        order=10,
        title_ru="Привычки и хобби",
        title_en="Habits & Hobbies",
        description_ru="Хобби вне ПК, творческие и технические навыки, спорт, курение и повседневные привычки.",
        description_en="Offline hobbies, creative skills, smoking status, exercise, and daily habits.",
        fields=(
            DossierFieldSpec(
                field_key="hobbies",
                title_ru="Хобби",
                title_en="Hobbies",
                value_type="list",
                legacy_slot_key="hobbies",
                curiosity_priority=7,
                curiosity_prompt_ru="Чем тебе приятнее всего переключать голову, когда хочется отдохнуть от экрана?",
                curiosity_prompt_en="What hobby helps you unwind best when you step away from screens?",
            ),
            DossierFieldSpec(field_key="creative_skills", title_ru="Творчество и ремесло", title_en="Creative skills", value_type="list", legacy_slot_key="creative_skills", curiosity_priority=6, curiosity_prompt_ru="Занимаешься ли ты чем-то творческим - кодом, музыкой, рисованием или текстами?", curiosity_prompt_en="Do you enjoy any creative craft like coding, music, drawing, or writing?"),
            DossierFieldSpec(field_key="smoking", title_ru="Отношение к курению", title_en="Smoking status"),
            DossierFieldSpec(field_key="exercise", title_ru="Спорт и активность", title_en="Exercise & activity"),
            DossierFieldSpec(field_key="daily_habits", title_ru="Повседневные привычки", title_en="Daily habits", value_type="list"),
        ),
    ),
    DossierBlockSpec(
        block_id="communication_style",
        order=11,
        title_ru="Стиль общения",
        title_en="Communication Style",
        description_ru="Баланс юмора, заботы и советов, длина реплик, проактивность, романтика и поведение за ПК.",
        description_en="Balance of humor, care, and advice, reply length, proactivity, romance tone, and PC behavior.",
        fields=(
            DossierFieldSpec(field_key="tone_balance", title_ru="Тон общения", title_en="Tone balance", value_type="list", legacy_slot_key="tone_balance"),
            DossierFieldSpec(field_key="humor_style", title_ru="Стиль юмора", title_en="Humor style", curiosity_priority=6, curiosity_prompt_ru="Какой юмор тебе ближе в наших беседах - мягкое поддразнивание, ирония или мемы?", curiosity_prompt_en="What style of humor lands best with you - gentle teasing, dry irony, or memes?"),
            DossierFieldSpec(field_key="care_style", title_ru="Стиль заботы", title_en="Care style"),
            DossierFieldSpec(field_key="advice_style", title_ru="Советы vs поддержка", title_en="Advice vs empathy", curiosity_priority=6, curiosity_prompt_ru="Когда у тебя трудный день, тебе важнее просто выговориться или сразу разобрать решение вместе?", curiosity_prompt_en="On a rough day, do you prefer just being heard first or brainstorming solutions together?"),
            DossierFieldSpec(field_key="reply_length", title_ru="Длина реплик", title_en="Reply length", value_type="choice", legacy_slot_key="reply_length"),
            DossierFieldSpec(field_key="proactivity_level", title_ru="Частота проактивности", title_en="Proactivity level", value_type="choice", legacy_slot_key="proactivity_level"),
            DossierFieldSpec(field_key="romance_style", title_ru="Стиль романтики", title_en="Romance style", value_type="choice", legacy_slot_key="romance_style"),
            DossierFieldSpec(field_key="game_work_interrupt_policy", title_ru="Поведение во время игр/работы", title_en="Work/game interrupt policy", value_type="choice", legacy_slot_key="game_work_interrupt_policy"),
            DossierFieldSpec(field_key="autonomous_wardrobe_ok", title_ru="Автономная смена нарядов", title_en="Autonomous wardrobe", value_type="bool", default_value=True, legacy_slot_key="autonomous_wardrobe_ok"),
        ),
    ),
    DossierBlockSpec(
        block_id="boundaries_taboos",
        order=12,
        title_ru="Границы и табу",
        title_en="Boundaries & Taboos",
        description_ru="Запретные темы, жесткие личные границы, чувствительные зоны и комфорт со зрением экрана.",
        description_en="Taboo topics, hard limits, sensitive zones, and screen-glance comfort.",
        fields=(
            DossierFieldSpec(field_key="taboo_topics", title_ru="Темы-табу", title_en="Taboo topics", value_type="list", legacy_slot_key="taboo_topics", curiosity_priority=5, curiosity_prompt_ru="Есть ли какие-то темы, которые ты точно не хочешь затрагивать в наших разговорах?", curiosity_prompt_en="Are there any topics you would rather we avoid completely?"),
            DossierFieldSpec(field_key="hard_limits", title_ru="Жесткие границы", title_en="Hard limits", value_type="list"),
            DossierFieldSpec(field_key="sensitive_zones", title_ru="Бережные темы", title_en="Sensitive zones", value_type="list"),
            DossierFieldSpec(field_key="screen_glance_comfort", title_ru="Взгляды на экран (VLM)", title_en="Screen glance comfort", value_type="choice", legacy_slot_key="screen_glance_comfort"),
        ),
    ),
    DossierBlockSpec(
        block_id="intimacy_18plus",
        order=13,
        title_ru="Близость и режим 18+",
        title_en="Intimacy & 18+ Mode",
        description_ru="Явный тумблер 18+, динамика ролей, повседневный dom/sub, кривая желания, предпочтения, табу и aftercare.",
        description_en="Explicit 18+ toggle, role dynamic, everyday dom/sub, desire curve, likes, taboos, and aftercare.",
        requires_18_plus=True,
        fields=(
            DossierFieldSpec(field_key="allow_18_plus", title_ru="Режим 18+ активен", title_en="18+ mode enabled", value_type="bool", default_value=False, legacy_slot_key="allow_18_plus", sensitive_18plus=True),
            DossierFieldSpec(field_key="role", title_ru="Динамика ролей", title_en="Role dynamic", value_type="choice", legacy_slot_key="intimacy_role_dynamic", sensitive_18plus=True),
            DossierFieldSpec(field_key="everyday_dom_sub", title_ru="Повседневный dom/sub", title_en="Everyday dom/sub", value_type="bool", default_value=False, sensitive_18plus=True),
            DossierFieldSpec(field_key="desire_curve", title_ru="Кривая желания", title_en="Desire curve", value_type="text", sensitive_18plus=True),
            DossierFieldSpec(field_key="likes", title_ru="Предпочтения 18+", title_en="Intimacy likes", value_type="list", legacy_slot_key="intimacy_likes", sensitive_18plus=True),
            DossierFieldSpec(field_key="taboos", title_ru="Табу 18+", title_en="18+ taboos", value_type="list", legacy_slot_key="intimacy_taboos", sensitive_18plus=True),
            DossierFieldSpec(field_key="aftercare", title_ru="Забота после (aftercare)", title_en="Aftercare", value_type="list", legacy_slot_key="intimacy_aftercare", sensitive_18plus=True),
        ),
    ),
    DossierBlockSpec(
        block_id="important_people_pets",
        order=14,
        title_ru="Важные люди и питомцы",
        title_en="Important People & Pets",
        description_ru="Друзья, семья, питомцы и памятные даты, о которых важно помнить.",
        description_en="Close friends, family context, pets, and important personal dates.",
        fields=(
            DossierFieldSpec(field_key="friends", title_ru="Друзья", title_en="Friends", value_type="list"),
            DossierFieldSpec(field_key="family", title_ru="Семья", title_en="Family"),
            DossierFieldSpec(
                field_key="pets",
                title_ru="Питомцы",
                title_en="Pets",
                value_type="list",
                curiosity_priority=5,
                curiosity_prompt_ru="А у тебя есть домашние питомцы, или может ты мечтаешь кого-нибудь завести?",
                curiosity_prompt_en="Do you have any pets, or is there a pet you have always wanted?",
            ),
            DossierFieldSpec(field_key="important_dates", title_ru="Памятные даты", title_en="Important dates", value_type="list"),
            DossierFieldSpec(field_key="notes", title_ru="Заметки о близких", title_en="People notes"),
        ),
    ),
    DossierBlockSpec(
        block_id="monika_custom_notes",
        order=15,
        title_ru="Личные заметки Моники",
        title_en="Monika Custom Notes",
        description_ru="Общие шутки, ритуалы, подтвержденные наблюдения Моники и произвольные заметки.",
        description_en="Inside jokes, shared rituals, confirmed Monika observations, and custom notes.",
        fields=(
            DossierFieldSpec(field_key="inside_jokes", title_ru="Внутренние шутки", title_en="Inside jokes", value_type="list"),
            DossierFieldSpec(field_key="shared_rituals", title_ru="Общие ритуалы", title_en="Shared rituals", value_type="list"),
            DossierFieldSpec(field_key="monika_observations", title_ru="Наблюдения Моники", title_en="Monika observations", value_type="list"),
            DossierFieldSpec(field_key="free_notes", title_ru="Свободные заметки", title_en="Free notes"),
        ),
    ),
)


DOSSIER_BLOCK_IDS: Tuple[str, ...] = tuple(blk.block_id for blk in DOSSIER_BLOCKS)
DOSSIER_BLOCK_MAP: Dict[str, DossierBlockSpec] = {blk.block_id: blk for blk in DOSSIER_BLOCKS}

LEGACY_SLOT_TO_DOSSIER: Dict[str, Tuple[str, str]] = {
    fld.legacy_slot_key: (blk.block_id, fld.field_key)
    for blk in DOSSIER_BLOCKS
    for fld in blk.fields
    if fld.legacy_slot_key
}

# Maps legacy MAS persistent._mas_pm_* flags to the Dossier fields that override them (Tier 1 > Tier 3).
MAS_FLAG_OVERRIDE_FIELDS: Dict[str, Tuple[Tuple[str, str], ...]] = {
    "_mas_pm_eye_color": (("appearance", "eye_color"), ("appearance", "notes")),
    "_mas_pm_has_heterochromia": (("appearance", "eye_color"), ("appearance", "notes")),
    "_mas_pm_hair_color": (("appearance", "hair_color"),),
    "_mas_pm_shaved_hair": (("appearance", "hair_color"), ("appearance", "hair_length")),
    "_mas_pm_shaves_hair": (("appearance", "hair_color"), ("appearance", "hair_length")),
    "_mas_pm_hair_length": (("appearance", "hair_length"),),
    "_mas_pm_skin_tone": (("appearance", "skin_tone"), ("appearance", "style")),
    "_mas_pm_height": (("appearance", "height"),),
    "_mas_pm_units_height_metric": (("appearance", "height"),),
    "_mas_pm_do_smoke": (("habits_hobbies", "smoking"),),
    "_mas_pm_do_smoke_quit": (("habits_hobbies", "smoking"),),
    "_mas_pm_do_smoke_quit_succeeded_before": (("habits_hobbies", "smoking"),),
    "_mas_pm_works_out": (("habits_hobbies", "exercise"), ("habits_hobbies", "hobbies")),
    "_mas_pm_like_playing_sports": (("habits_hobbies", "exercise"), ("habits_hobbies", "hobbies")),
    "_mas_pm_like_playing_tennis": (("habits_hobbies", "exercise"), ("habits_hobbies", "hobbies")),
    "_mas_pm_meditates": (("habits_hobbies", "daily_habits"), ("habits_hobbies", "hobbies")),
    "_mas_pm_like_jazz": (("music", "favorite_music"),),
    "_mas_pm_like_rock_n_roll": (("music", "favorite_music"),),
    "_mas_pm_like_rap": (("music", "favorite_music"),),
    "_mas_pm_like_orchestral_music": (("music", "favorite_music"),),
    "_mas_pm_like_vocaloids": (("music", "favorite_music"),),
    "_mas_pm_like_other_music": (("music", "favorite_music"),),
    "_mas_pm_like_other_music_history": (("music", "favorite_music"), ("music", "favorite_artists")),
    "_mas_pm_play_jazz": (("music", "instruments"), ("habits_hobbies", "creative_skills")),
    "_mas_pm_plays_instrument": (("music", "instruments"), ("habits_hobbies", "creative_skills")),
    "_mas_pm_has_piano_experience": (("music", "instruments"), ("habits_hobbies", "creative_skills")),
    "_mas_pm_watch_mangime": (("movies_anime_books", "favorite_anime"), ("movies_anime_books", "favorite_media")),
    "_mas_pm_likes_horror": (("movies_anime_books", "favorite_media"), ("games", "favorite_genres")),
    "_mas_pm_likes_spoops": (("movies_anime_books", "favorite_media"),),
    "_mas_pm_likes_poetry": (("movies_anime_books", "favorite_books"), ("movies_anime_books", "favorite_media")),
    "_mas_pm_is_fast_reader": (("movies_anime_books", "favorite_books"),),
    "_mas_pm_likes_board_games": (("games", "favorite_games"), ("habits_hobbies", "hobbies")),
    "_mas_pm_gamed_late": (("sleep_health_routine", "chronotype"), ("sleep_health_routine", "sleep_start")),
    "_mas_pm_bakes": (("food_drinks", "favorite_drinks_food"), ("food_drinks", "favorite_food")),
    "_mas_pm_drinks_soda": (("food_drinks", "favorite_drinks"), ("food_drinks", "favorite_drinks_food")),
    "_mas_pm_eat_fast_food": (("food_drinks", "favorite_food"), ("food_drinks", "dietary_notes")),
    "_mas_pm_like_mint_ice_cream": (("food_drinks", "favorite_food"), ("food_drinks", "favorite_drinks_food")),
    "_mas_pm_has_code_experience": (("habits_hobbies", "creative_skills"), ("work_study_projects", "skills")),
    "_mas_pm_drawn_art": (("habits_hobbies", "creative_skills"),),
    "_mas_pm_has_rpy": (("habits_hobbies", "creative_skills"), ("work_study_projects", "skills")),
    "_mas_pm_live_in_city": (("identity_addressing", "city"),),
    "_mas_pm_live_near_beach": (("identity_addressing", "city"),),
    "_mas_pm_gets_snow": (("identity_addressing", "city"),),
    "_mas_pm_live_north_hemisphere": (("identity_addressing", "city"),),
    "_mas_pm_live_south_hemisphere": (("identity_addressing", "city"),),
    "_mas_pm_social_personality": (("personality_traits", "social_type"),),
    "_mas_pm_has_friends": (("important_people_pets", "friends"),),
    "_mas_pm_few_friends": (("important_people_pets", "friends"),),
    "_mas_pm_have_fam": (("important_people_pets", "family"),),
    "_mas_pm_have_fam_sibs": (("important_people_pets", "family"),),
    "_mas_pm_likes_nature": (("habits_hobbies", "hobbies"),),
    "_mas_pm_likes_travelling": (("habits_hobbies", "hobbies"),),
    "_mas_pm_lang_jpn": (("identity_addressing", "languages"),),
    "_mas_pm_lang_other": (("identity_addressing", "languages"),),
}


def get_dossier_block_spec(block_id: str) -> Optional[DossierBlockSpec]:
    return DOSSIER_BLOCK_MAP.get(str(block_id or "").strip())


def resolve_legacy_slot_target(slot_key: str) -> Optional[Tuple[str, str]]:
    return LEGACY_SLOT_TO_DOSSIER.get(str(slot_key or "").strip())


def export_schema_metadata(lang: str = "ru") -> list[Dict[str, Any]]:
    is_en = str(lang or "ru").lower().startswith("en")
    out: list[Dict[str, Any]] = []
    for blk in DOSSIER_BLOCKS:
        out.append(
            {
                "block_id": blk.block_id,
                "order": blk.order,
                "title": blk.title_en if is_en else blk.title_ru,
                "description": blk.description_en if is_en else blk.description_ru,
                "requires_18_plus": blk.requires_18_plus,
                "fields": [
                    {
                        "field_key": fld.field_key,
                        "title": fld.title_en if is_en else fld.title_ru,
                        "value_type": fld.value_type,
                        "legacy_slot_key": fld.legacy_slot_key,
                        "sensitive_18plus": fld.sensitive_18plus,
                    }
                    for fld in blk.fields
                ],
            }
        )
    return out
