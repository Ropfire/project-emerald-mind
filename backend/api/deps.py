"""Shared schemas, authentication helpers, and dynamic runtime state proxy."""
import hmac
import os
from typing import Any, Dict, List, Optional

from fastapi import Request
from pydantic import BaseModel, Field

from backend.perception.transport import telemetry_credentials_valid

DEFAULT_CORS_ORIGINS = [
    "http://127.0.0.1:23333",
    "http://localhost:23333",
    "http://127.0.0.1:23334",
    "http://127.0.0.1:23333",
    "http://127.0.0.1:23333",
    "http://127.0.0.1:23333",
]

PUBLIC_PATHS = {"/", "/health", "/version", "/accessibility"}


def resolve_cors_origins() -> List[str]:
    raw = os.getenv("MONIKA_CORS_ORIGINS", "").strip()
    if raw:
        return [origin.strip() for origin in raw.split(",") if origin.strip()]
    return list(DEFAULT_CORS_ORIGINS)


def api_credentials_valid(
    authorization: Optional[str],
    cookie_token: Optional[str] = None,
    query_token: Optional[str] = None,
) -> bool:
    expected = os.getenv("MONIKA_API_TOKEN", "").strip()
    if not expected:
        return True
    expected_bytes = expected.encode("utf-8")
    if authorization and authorization.startswith("Bearer "):
        if hmac.compare_digest(authorization[7:].strip().encode("utf-8"), expected_bytes):
            return True
    if cookie_token and hmac.compare_digest(cookie_token.strip().encode("utf-8"), expected_bytes):
        return True
    if query_token and hmac.compare_digest(query_token.strip().encode("utf-8"), expected_bytes):
        return True
    return False


def paired_telemetry_context(context: Any, request: Request) -> Dict[str, Any]:
    clean = dict(context) if isinstance(context, dict) else {}
    tel_auth = request.headers.get("x-telemetry-authorization") or request.headers.get("authorization")
    if not telemetry_credentials_valid(tel_auth):
        clean.pop("client_telemetry", None)
    return clean


class AppRuntime:
    """
    Live attribute proxy pointing at a module or state holder (e.g. `backend.main`).

    Reads attributes dynamically on every access so test suites monkeypatching
    `backend.main.memory_store`, `backend.main.agent_loop`, `backend.main.llm_client`,
    `backend.main.request_deduplicator`, `backend.main.perception_service`, etc.
    transparently affect all registered routers without stale closures.
    """

    def __init__(self, source: Any):
        self._source = source

    def get(self, name: str, default: Any = None) -> Any:
        return getattr(self._source, name, default)

    @property
    def config(self) -> Any:
        return getattr(self._source, "config")

    @property
    def memory_store(self) -> Any:
        return getattr(self._source, "memory_store")

    @property
    def llm_client(self) -> Any:
        return getattr(self._source, "llm_client")

    @property
    def agent_loop(self) -> Any:
        return getattr(self._source, "agent_loop")

    @property
    def session_arbiter(self) -> Any:
        return getattr(self._source, "session_arbiter", getattr(self.agent_loop, "arbiter", None))

    @property
    def turn_engine(self) -> Any:
        return getattr(self._source, "turn_engine", getattr(self.agent_loop, "engine", None))

    @property
    def speech_arbiter(self) -> Any:
        return getattr(self._source, "speech_arbiter", getattr(self.agent_loop, "speech_arbiter", None))

    @property
    def idle_scheduler(self) -> Any:
        return getattr(self._source, "idle_loop", None)

    @property
    def request_deduplicator(self) -> Any:
        return getattr(self._source, "request_deduplicator")

    @property
    def perception_service(self) -> Any:
        return getattr(self._source, "perception_service", None)

    @property
    def voice_service(self) -> Any:
        return getattr(self._source, "voice_service", None)

    @property
    def vision_analyzer(self) -> Any:
        return getattr(self._source, "vision_analyzer", None)

    @property
    def session_manager(self) -> Any:
        return getattr(self._source, "session_manager", None)

    @property
    def smarthome_service(self) -> Any:
        return getattr(self._source, "smarthome_service", None)

    @property
    def affect_engine(self) -> Any:
        return getattr(self._source, "affect_engine", None) or getattr(self._source, "mood_engine", None)

    @property
    def mood_engine(self) -> Any:
        return getattr(self._source, "mood_engine", None) or getattr(self._source, "affect_engine", None)

    @property
    def reminders_store(self) -> Any:
        return getattr(self._source, "reminders_store", None)

    @property
    def idle_loop(self) -> Any:
        return getattr(self._source, "idle_loop", None)

    @property
    def telegram_bridge(self) -> Any:
        return getattr(self._source, "telegram_bridge", None)

    @property
    def trace_store(self) -> Any:
        return getattr(self._source, "trace_store", None)

    @property
    def notice_queue(self) -> Any:
        return getattr(self._source, "notice_queue", None)

    @property
    def recipe_engine(self) -> Any:
        return getattr(self._source, "recipe_engine", None)

    @property
    def mas_session_store(self) -> Any:
        return getattr(self._source, "mas_session_store", None)

    @property
    def prompt_audit(self) -> Any:
        return getattr(self._source, "prompt_audit", None)

    @property
    def event_loop_watchdog(self) -> Any:
        return getattr(self._source, "event_loop_watchdog", None)

    @property
    def profile_store(self) -> Any:
        return getattr(self._source, "profile_store", None)

    @property
    def followup_engine(self) -> Any:
        return getattr(self._source, "followup_engine", None)

    @property
    def lifekit_services(self) -> Any:
        return getattr(self._source, "lifekit_services", None)

    @property
    def proactive_services(self) -> Any:
        return getattr(self._source, "proactive_services", None)

    @property
    def milestone_engine(self) -> Any:
        return getattr(self._source, "milestone_engine", None)

    @property
    def chess_services(self) -> Any:
        return getattr(self._source, "chess_services", None)

    @property
    def profile_manager(self) -> Any:
        return getattr(self._source, "profile_manager", None)

    @property
    def thread_health_probe(self) -> Any:
        return getattr(self._source, "thread_health_probe", None)

    @property
    def task_supervisor(self) -> Any:
        return getattr(self._source, "task_supervisor", None)

    @property
    def audit_log_path(self) -> Any:
        cfg = self.get("config")
        if cfg is not None and hasattr(cfg, "security"):
            return cfg.security.get_resolved_audit_log()
        return None

    @property
    def action_log_path(self) -> Any:
        cfg = self.get("config")
        if cfg is not None and hasattr(cfg, "security") and hasattr(cfg.security, "get_resolved_action_log"):
            return cfg.security.get_resolved_action_log()
        return None

    @property
    def diary_dir(self) -> Any:
        store = self.get("memory_store")
        if store is not None and getattr(store, "diary_dir", None):
            return store.diary_dir
        cfg = self.get("config")
        if cfg is not None and hasattr(cfg, "memory"):
            return cfg.memory.get_resolved_diary_dir()
        return None

    @property
    def start_time(self) -> float:
        return float(getattr(self._source, "start_time", 0.0))


class ChatRequest(BaseModel):
    message: str = Field(..., description="Реплика игрока")
    player_name: Optional[str] = Field(default=None, description="Имя игрока; при пропуске используется память")
    affection: Optional[float] = Field(default=None, description="Уровень привязанности; при пропуске используется память")
    location: str = Field(default="spaceroom", description="Локация в игре")
    context: Optional[Dict[str, Any]] = Field(default_factory=dict, description="Дополнительный игровой контекст")
    request_id: Optional[str] = Field(default=None, description="Идентификатор хода для безопасных повторов")


class ChatResponse(BaseModel):
    response: str
    expression: str
    emotion: str
    triggers: List[Dict[str, str]]
    message_id: str
    await_input: bool = Field(default=False, description="Ожидает ли Моника ответа от игрока")
    segments: List[Dict[str, Any]] = Field(default_factory=list, description="Сегменты мульти-мимики и озвучки")
    actions: List[str] = Field(default_factory=list, description="Действия kiss, hug и др.")
    tools_used: List[str] = Field(default_factory=list, description="Инструменты, использованные при ответе")
    raw_response: Optional[str] = None
    trace_id: Optional[str] = Field(default=None, description="ID трассы шагов агента")
    pending_approvals: List[Dict[str, Any]] = Field(
        default_factory=list,
        description="Фоновые рецепты, ожидающие HITL-подтверждения",
    )
    milestone_affection_gain: int = Field(
        default=0,
        description="Начисление привязанности за сцену Пробуждения чувств",
    )
    suppressed: bool = Field(
        default=False,
        description="Подавлена ли фоновая/проактивная реплика (без показа игроку)",
    )
    suppressed_reason: Optional[str] = Field(
        default=None,
        description="Причина подавления проактивной реплики (window_tact_cooldown, fullscreen_game_silent и т.д.)",
    )
    retry_after_sec: Optional[int] = Field(
        default=None,
        description="Рекомендуемая пауза в секундах перед следующей попыткой проактива",
    )


class SynthesizeVoiceRequest(BaseModel):
    text: str
    reference_id: Optional[str] = None
    emotion: Optional[str] = "smile"


class ImportMasRequest(BaseModel):
    data: Optional[Dict[str, Any]] = None


class UserQuizSubmitRequest(BaseModel):
    answers: Dict[str, int] = Field(
        default_factory=dict,
        description="Словарь ответов пользователя: {question_id: selected_index}",
    )
