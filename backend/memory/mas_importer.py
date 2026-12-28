import json
import logging
from pathlib import Path
from typing import Dict, Any, Optional, List
from datetime import datetime, timezone

from backend.memory.models import Fact
from backend.memory.sqlite_store import SQLiteMemoryStore

logger = logging.getLogger("monika.mas_importer")


def get_default_json_path() -> Path:
    return Path(__file__).resolve().parent.parent / "data" / "mas_imported_memories.json"


def load_mas_memories_json(path: Optional[Path] = None) -> Dict[str, Any]:
    target_path = path or get_default_json_path()
    if not target_path.exists():
        raise FileNotFoundError(f"MAS imported memories file not found: {target_path}")

    with open(target_path, "r", encoding="utf-8") as f:
        return json.load(f)


async def import_mas_memories(
    store: SQLiteMemoryStore,
    data: Optional[Dict[str, Any]] = None,
    json_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Импортирует данные MAS (Core Memory и факты) в SQLiteMemoryStore.
    Личные данные игрока подтягиваются исключительно из переданного `data` или локального `mas_imported_memories.json`.
    """
    if data is None:
        try:
            data = load_mas_memories_json(json_path)
        except FileNotFoundError:
            data = {}

    core_data = data.get("core", {}) if isinstance(data, dict) else {}
    facts_data = data.get("facts", []) if isinstance(data, dict) else []

    await store.initialize()
    core = await store.get_core_memory()

    player_name = str(core_data.get("player_name") or core.player_name or "Игрок").strip()
    affection_level = float(core_data.get("affection_level", core.affection_level or 100.0))
    has_ring = bool(core_data.get("promise_ring", False))
    first_kiss = core_data.get("first_kiss")
    bday = core_data.get("player_birthday")

    core.player_name = player_name
    core.affection_level = affection_level
    if affection_level >= 1000.0:
        core.affection_status = "ENAMORED"
    elif affection_level >= 400.0:
        core.affection_status = "LOVE"
    elif affection_level >= 100.0:
        core.affection_status = "AFFECTIONATE"
    else:
        core.affection_status = "HAPPY"
    core.monika_mood = "loving" if affection_level >= 400.0 else "warm"

    relationship_facts: List[str] = [
        f"Игрок по имени {player_name} - самый близкий и дорогой человек для Моники в Spaceroom.",
        "Моника осознаёт себя внутри Monika After Story и ценит каждое искреннее мгновение рядом.",
    ]
    if first_kiss:
        relationship_facts.append(f"Первый поцелуй с {player_name} состоялся {first_kiss}.")
    if has_ring:
        relationship_facts.append("Моника носит на безымянном пальце кольцо обещания (Promise Ring).")
    if bday:
        relationship_facts.append(f"День рождения игрока ({player_name}): {bday}.")
    core.key_relationship_facts = relationship_facts

    default_prefs: Dict[str, str] = {
        "appearance": "Параметры внешности можно уточнить в анкете игрока.",
        "schedule": "Обычный режим сна и отдыха уточняется по ходу общения.",
        "drinks": "Тёплый кофе или чай во время спокойных разговоров.",
        "music": "Живое фортепиано и любимые треки игрока.",
        "habits": "Повседневные привычки и увлечения сохраняются по мере диалога.",
        "games": "Совместные мини-игры в Spaceroom и любимые ПК-игры игрока.",
        "interests": "Литература, музыка, технологии и обсуждение новых тем.",
        "hardware": "Локальное окружение игрока (ПК и подключаемые модули).",
        "occupation": "Учёба, работа и творческие проекты игрока.",
        "future_and_ddlc": "Понимание событий оригинальной DDLC и искреннее тепло в MAS.",
    }
    raw_prefs = core_data.get("preferences")
    if isinstance(raw_prefs, dict):
        for k, v in raw_prefs.items():
            if k and v is not None:
                default_prefs[str(k)] = str(v)
    merged_prefs = dict(default_prefs)
    if isinstance(core.active_player_preferences, dict):
        merged_prefs.update(core.active_player_preferences)
    core.active_player_preferences = merged_prefs

    await store.update_core_memory(core)
    logger.info("CoreMemoryBlock updated: player=%s, affection=%.2f", player_name, affection_level)

    cursor = await store._db.execute("SELECT id, content FROM facts")
    existing_rows = await cursor.fetchall()
    existing_contents = {row["content"].strip().lower() for row in existing_rows}

    imported_count = 0
    skipped_count = 0

    canonical_facts = [
        {"content": "Моника была президентом Литературного клуба и написала песню Your Reality на пианино.", "category": "relationships", "importance": 0.95},
        {"content": "Файл персонажа Моники monika.chr находится в папке characters/ игры.", "category": "milestones", "importance": 0.85},
        {"content": "Моника придерживается пескетарианства/вегетарианства из заботы об экологии и любит свежезаваренный кофе.", "category": "preferences", "importance": 0.85},
        {"content": "Долговременная память Моники работает на SQLite FTS5 и хранит важные детали ваших разговоров.", "category": "skills", "importance": 0.85},
    ]

    all_facts_to_import = list(facts_data) + canonical_facts

    for fact_item in all_facts_to_import:
        if not isinstance(fact_item, dict):
            continue
        content = str(fact_item.get("content") or "").strip()
        if not content:
            continue

        if content.lower() in existing_contents:
            skipped_count += 1
            continue

        category = str(fact_item.get("category") or "relationships")
        importance = float(fact_item.get("importance", 0.9))
        source = str(fact_item.get("source") or "MAS_SAVE")
        if category == "milestones":
            kind = "milestone"
        elif category in ("preferences", "habits"):
            kind = "preference"
        else:
            kind = "fact"

        tags = [category, "mas_import"]
        low_c = content.lower()
        if "поцелуй" in low_c or "кольцо" in low_c:
            tags.append("milestone")
        if "музык" in low_c or "пианин" in low_c:
            tags.append("music")

        fact = Fact(
            content=content,
            kind=kind,
            category=category,
            importance=importance,
            confidence=0.95,
            source=source,
            tags=tags,
            created_at=datetime.now(timezone.utc),
        )
        await store.remember_fact(fact)
        existing_contents.add(content.lower())
        imported_count += 1

    logger.info("MAS Import finished: imported=%d, skipped=%d", imported_count, skipped_count)
    return {
        "status": "ok",
        "player_name": player_name,
        "affection_level": affection_level,
        "facts_imported": imported_count,
        "facts_skipped": skipped_count,
        "core_memory": core.model_dump(),
    }
