import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, List, Dict, Any, Literal
import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field

# Корневая папка проекта и бэкенда
BACKEND_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BACKEND_DIR.parent

# Загрузка .env из backend/.env или корня
load_dotenv(BACKEND_DIR / ".env")
load_dotenv(PROJECT_ROOT / ".env")


class ServerConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 23333
    debug: bool = True


class CLIProxyConfig(BaseModel):
    base_url: str = "http://127.0.0.1:8317/v1"
    api_key: str = ""
    primary_model: str = "deepseek-v4.1-flash-1214"
    vision_model: str = "deepseek-v4.1-flash-1214"
    vision_fallback_model: str = "glm-5.3-flash"
    reasoning_model: str = "deepseek-v4-pro"
    fallback_model: str = "glm-5.3-flash"
    adult_model: str = "glm-5.3-flash"
    timeout_seconds: int = 60


class KineticConfig(BaseModel):
    base_url: str = "https://api.kineticrouter.com/v1"
    api_key: str = ""
    primary_model: str = "deepseek-v4.1-flash-1017"
    fallback_model: str = "deepseek-v4.1-flash"
    reasoning_model: str = "deepseek-v4-pro"
    timeout_seconds: int = 60


class OpenRouterConfig(BaseModel):
    api_key: str = ""
    base_url: str = "https://openrouter.ai/api/v1"
    primary_model: str = "deepseek/deepseek-v4-flash"
    vision_model: str = "qwen/qwen3.8-flash"
    vision_fallback_model: str = "nvidia/nemotron-3.5-super-vl:free"
    reasoning_model: str = "google/gemini-3.7-flash"
    free_fallback_model: str = "nvidia/nemotron-3.5-lightning:free"
    timeout_seconds: int = 60


class OpenAICompatibleConfig(BaseModel):
    base_url: str = ""
    api_key: str = ""
    primary_model: str = ""
    timeout_seconds: int = 60


class LMStudioConfig(BaseModel):
    base_url: str = "http://127.0.0.1:1234/v1"
    api_key: str = "lm-studio"
    local_model: str = "Qwen/Qwen3.8-27B"
    timeout_seconds: int = 90


class LLMConfig(BaseModel):
    default_provider: str = "cliproxy"
    stream_ttft_metrics: bool = False
    cliproxy: CLIProxyConfig = Field(default_factory=CLIProxyConfig)
    kinetic: KineticConfig = Field(default_factory=KineticConfig)
    openrouter: OpenRouterConfig = Field(default_factory=OpenRouterConfig)
    openai_compatible: OpenAICompatibleConfig = Field(default_factory=OpenAICompatibleConfig)
    lmstudio: LMStudioConfig = Field(default_factory=LMStudioConfig)


class MemoryConfig(BaseModel):
    sqlite_db_path: str = "backend/data/memory.db"
    diary_export_dir: str = "memory_diary"
    vector_backend: str = "sqlite_fts5"
    core_memory_max_tokens: int = 500

    def get_resolved_db_path(self) -> Path:
        p = Path(self.sqlite_db_path)
        if p.is_absolute():
            return p
        return PROJECT_ROOT / p

    def get_resolved_diary_dir(self) -> Path:
        p = Path(self.diary_export_dir)
        if p.is_absolute():
            return p
        return PROJECT_ROOT / p


class VoiceConfig(BaseModel):
    fish_audio_url: str = "http://127.0.0.1:7865/v1/tts"
    fallback_tts_url: Optional[str] = "http://127.0.0.1:7865/v1/tts"
    reference_id: Optional[str] = "monika"
    silent_mode: bool = False
    prefetch_mode: str = "first_then_bg"  # first_then_bg | all_blocking | off
    max_cache_entries: int = 32
    stt_url: Optional[str] = None
    stt_api_key: Optional[str] = None
    stt_model: str = "whisper-1"
    salute_auth_key: Optional[str] = None
    salute_scope: str = "SALUTE_SPEECH_PERS"
    stt_pc_url: Optional[str] = "http://127.0.0.1:7870/v1/audio/transcriptions"
    stt_server_url: Optional[str] = "http://127.0.0.1:7870/v1/audio/transcriptions"
    stt_connect_timeout: float = 2.5
    stt_timeout_seconds: float = 20.0
    stt_providers_file: Optional[str] = "backend/data/stt_providers.json"
    wake_word_default: str = "моника"
    voiceprint_threshold: float = 0.65
    state_file: Optional[str] = "backend/data/voice_state.json"
    timeout_seconds: float = 60.0


class VisionPurposeConfig(BaseModel):
    provider: str = "cliproxy"
    model: str = "deepseek-v4.1-flash-1214"
    fallback_provider: str = ""
    fallback_model: str = ""
    max_dim: int = 1024
    timeout_seconds: float = 10.0
    thinking: Dict[str, str] = Field(default_factory=lambda: {"type": "disabled"})
    dhash_dedup: bool = True
    dhash_max_hamming: int = 6
    silent_on_error: bool = True
    max_fallback_retries: int = 0


class VisionRoutingConfig(BaseModel):
    cloud_only: bool = True
    thinking: Dict[str, str] = Field(default_factory=lambda: {"type": "disabled"})
    bg_screen: VisionPurposeConfig = Field(
        default_factory=lambda: VisionPurposeConfig(
            provider="cliproxy",
            model="deepseek-v4.1-flash-1214",
            fallback_provider="",
            fallback_model="",
            max_dim=1024,
            timeout_seconds=10.0,
            thinking={"type": "disabled"},
            dhash_dedup=True,
            dhash_max_hamming=6,
            silent_on_error=True,
            max_fallback_retries=0,
        )
    )
    user_photo: VisionPurposeConfig = Field(
        default_factory=lambda: VisionPurposeConfig(
            provider="cliproxy",
            model="deepseek-v4.1-flash-1214",
            fallback_provider="cliproxy",
            fallback_model="glm-5.3-flash",
            max_dim=1600,
            timeout_seconds=25.0,
            thinking={"type": "disabled"},
            dhash_dedup=False,
            dhash_max_hamming=6,
            silent_on_error=False,
            max_fallback_retries=1,
        )
    )


class PerceptionConfig(BaseModel):
    enabled: bool = True
    source_mode: str = "client"  # client = gaming PC; server only for explicit diagnostics
    stale_seconds: int = 540
    # Как часто опрашивать окно/нагрузку (без скриншотов).
    heartbeat_seconds: int = 20
    # Сколько дней хранить сэмплы телеметрии.
    keep_days: int = 7
    game_vision_interval_seconds: int = 90
    work_vision_interval_seconds: int = 120
    app_session_duration_minutes: int = 10
    session_grace_seconds: int = 300
    session_min_persist_minutes: int = 10
    vision_proactive_cooldown_seconds: int = 300
    vision_state_file: str = "backend/data/vision_state.json"
    vision_storage_dir: str = "backend/data/vision_frames"
    vision_save_frames: bool = False
    vision_storage_max_mb: int = 250
    privacy_mode_default: bool = False
    # Скриншоты и computer-use отключены по умолчанию (opt-in Vision: только при allow_screenshots=True).
    allow_computer_use: bool = False
    allow_screenshots: bool = False
    vision_max_bytes: int = 2_000_000
    vision_rotate_models: bool = False
    vision: VisionRoutingConfig = Field(default_factory=VisionRoutingConfig)


class AutonomyConfig(BaseModel):
    idle_enabled: bool = True
    idle_interval_seconds: float = 1800.0
    min_idle_seconds: float = 1800.0
    telegram_enabled: bool = True
    telegram_poll_timeout: int = 25
    reminder_check_interval_seconds: float = 60.0


class SecurityConfig(BaseModel):
    profile: str = "SAFE"
    audit_log_path: str = "backend/data/audit.log"
    action_log_path: str = "backend/data/actions.log"
    allowed_workspaces: List[str] = Field(default_factory=lambda: ["workspace", "memory_diary"])

    def get_resolved_audit_log(self) -> Path:
        p = Path(self.audit_log_path)
        if p.is_absolute():
            return p
        return PROJECT_ROOT / p

    def get_resolved_action_log(self) -> Path:
        p = Path(self.action_log_path)
        if p.is_absolute():
            return p
        return PROJECT_ROOT / p


class SmartHomeConfig(BaseModel):
    enabled: bool = False
    ha_url: str = "http://127.0.0.1:8123"
    ha_token: str = ""
    default_policy: str = "allow_all"  # allow_all | allowlist
    protected_domains: List[str] = Field(
        default_factory=lambda: ["lock", "alarm_control_panel", "siren"]
    )
    allow_cameras: bool = False
    ws_enabled: bool = True
    proactive_events_enabled: bool = True
    proactive_cooldown_seconds: int = 1800
    state_cache_ttl_seconds: int = 30
    timeout_seconds: float = 10.0
    state_file: str = "backend/data/smarthome_state.json"


class ObservabilityConfig(BaseModel):
    traces_enabled: bool = True
    retention_days: int = 7
    max_traces: int = 500
    max_payload_chars: int = 4096


class RecipesConfig(BaseModel):
    enabled: bool = True
    catalog_dir: str = "backend/recipes/catalog"
    max_concurrent_runs: int = 2
    default_approval_ttl_seconds: int = 600
    notice_ttl_seconds: int = 21600

    def get_resolved_catalog_dir(self) -> Path:
        p = Path(self.catalog_dir)
        if p.is_absolute():
            return p
        return PROJECT_ROOT / p


class DiagnosticsConfig(BaseModel):
    allow_remote_bundle: bool = True
    github_repo: str = "Ropfire/MAS-0.12.18-RU"
    max_bundle_mb: int = 5
    rate_limit_seconds: float = 10.0


_LOCAL_BUDGET_PROVIDERS = frozenset({"lmstudio", "ollama", "local"})
_VALID_BUDGET_MODES = frozenset({"live", "proactive", "recipe", "deep_research"})


@dataclass(frozen=True)
class EffectiveBudgetProfile:
    target: Literal["cloud", "local"]
    mode: Literal["live", "proactive", "recipe", "deep_research"]
    prompt_budget_tokens: int
    history_fetch_limit: int
    valid_eps_window: Optional[int]
    real_eps_limit: int
    native_history_limit: int
    past_topics_limit: int
    max_single_tool_chars: int
    max_total_tool_chars: int
    max_tool_steps: int
    timeout_seconds: float
    allow_cloud_fallback: bool
    require_preflight_retrim: bool


class HygieneConfig(BaseModel):
    enabled: bool = True
    tainted_policy: str = "balanced"  # relaxed | balanced | strict
    prompt_budget_tokens: int = 48000
    local_prompt_budget_tokens: int = 16000
    max_extra_retries_per_turn: int = 1
    background_daily_token_cap: int = 1200000
    background_burst_limit_10m: int = 30
    leak_alert_threshold: float = 0.30
    leak_samples_path: str = "backend/data/leak_samples.jsonl"
    leak_samples_max: int = 50
    model_tariffs_usd_per_1m: Dict[str, Dict[str, float]] = Field(default_factory=dict)

    def resolve_budget_profile(
        self,
        *,
        mode: str = "live",
        target: Optional[str] = None,
        provider: str = "",
        is_local: Optional[bool] = None,
        timeout_seconds: Optional[float] = None,
    ) -> EffectiveBudgetProfile:
        """Resolves an orthogonal 2x4 (target x mode) budget profile without model-name guessing."""
        mode_norm = str(mode or "live").strip().lower()
        if mode_norm not in _VALID_BUDGET_MODES:
            mode_norm = "live"
        eff_mode: Literal["live", "proactive", "recipe", "deep_research"] = mode_norm  # type: ignore[assignment]

        if is_local is not None:
            eff_target: Literal["cloud", "local"] = "local" if is_local else "cloud"
        elif target is not None and str(target).strip().lower() in ("cloud", "local"):
            eff_target = str(target).strip().lower()  # type: ignore[assignment]
        else:
            prov_exact = str(provider or "").strip().lower()
            eff_target = "local" if prov_exact in _LOCAL_BUDGET_PROVIDERS else "cloud"

        cloud_live = max(2048, int(self.prompt_budget_tokens))
        local_cap = max(2048, int(self.local_prompt_budget_tokens))

        if eff_target == "local":
            if eff_mode == "proactive":
                profile = EffectiveBudgetProfile(
                    target="local",
                    mode="proactive",
                    prompt_budget_tokens=min(12000, local_cap),
                    history_fetch_limit=10,
                    valid_eps_window=8,
                    real_eps_limit=6,
                    native_history_limit=4,
                    past_topics_limit=8,
                    max_single_tool_chars=2500,
                    max_total_tool_chars=7500,
                    max_tool_steps=2,
                    timeout_seconds=90.0,
                    allow_cloud_fallback=False,
                    require_preflight_retrim=True,
                )
            elif eff_mode == "recipe":
                profile = EffectiveBudgetProfile(
                    target="local",
                    mode="recipe",
                    prompt_budget_tokens=local_cap,
                    history_fetch_limit=12,
                    valid_eps_window=10,
                    real_eps_limit=6,
                    native_history_limit=4,
                    past_topics_limit=8,
                    max_single_tool_chars=3500,
                    max_total_tool_chars=10000,
                    max_tool_steps=4,
                    timeout_seconds=120.0,
                    allow_cloud_fallback=False,
                    require_preflight_retrim=True,
                )
            elif eff_mode == "deep_research":
                profile = EffectiveBudgetProfile(
                    target="local",
                    mode="deep_research",
                    prompt_budget_tokens=local_cap,
                    history_fetch_limit=16,
                    valid_eps_window=12,
                    real_eps_limit=8,
                    native_history_limit=6,
                    past_topics_limit=10,
                    max_single_tool_chars=4000,
                    max_total_tool_chars=12000,
                    max_tool_steps=6,
                    timeout_seconds=120.0,
                    allow_cloud_fallback=False,
                    require_preflight_retrim=True,
                )
            else:
                profile = EffectiveBudgetProfile(
                    target="local",
                    mode="live",
                    prompt_budget_tokens=local_cap,
                    history_fetch_limit=16,
                    valid_eps_window=12,
                    real_eps_limit=8,
                    native_history_limit=6,
                    past_topics_limit=10,
                    max_single_tool_chars=4000,
                    max_total_tool_chars=12000,
                    max_tool_steps=4,
                    timeout_seconds=90.0,
                    allow_cloud_fallback=False,
                    require_preflight_retrim=True,
                )
        else:
            if eff_mode == "proactive":
                profile = EffectiveBudgetProfile(
                    target="cloud",
                    mode="proactive",
                    prompt_budget_tokens=24000,
                    history_fetch_limit=24,
                    valid_eps_window=20,
                    real_eps_limit=12,
                    native_history_limit=8,
                    past_topics_limit=20,
                    max_single_tool_chars=6000,
                    max_total_tool_chars=18000,
                    max_tool_steps=4,
                    timeout_seconds=60.0,
                    allow_cloud_fallback=True,
                    require_preflight_retrim=False,
                )
            elif eff_mode == "recipe":
                profile = EffectiveBudgetProfile(
                    target="cloud",
                    mode="recipe",
                    prompt_budget_tokens=32000,
                    history_fetch_limit=32,
                    valid_eps_window=24,
                    real_eps_limit=16,
                    native_history_limit=10,
                    past_topics_limit=20,
                    max_single_tool_chars=10000,
                    max_total_tool_chars=28000,
                    max_tool_steps=8,
                    timeout_seconds=90.0,
                    allow_cloud_fallback=True,
                    require_preflight_retrim=False,
                )
            elif eff_mode == "deep_research":
                profile = EffectiveBudgetProfile(
                    target="cloud",
                    mode="deep_research",
                    prompt_budget_tokens=128000,
                    history_fetch_limit=80,
                    valid_eps_window=None,
                    real_eps_limit=40,
                    native_history_limit=24,
                    past_topics_limit=40,
                    max_single_tool_chars=24000,
                    max_total_tool_chars=96000,
                    max_tool_steps=16,
                    timeout_seconds=120.0,
                    allow_cloud_fallback=True,
                    require_preflight_retrim=False,
                )
            else:
                profile = EffectiveBudgetProfile(
                    target="cloud",
                    mode="live",
                    prompt_budget_tokens=cloud_live,
                    history_fetch_limit=48,
                    valid_eps_window=None,
                    real_eps_limit=24,
                    native_history_limit=16,
                    past_topics_limit=30,
                    max_single_tool_chars=12000,
                    max_total_tool_chars=36000,
                    max_tool_steps=8,
                    timeout_seconds=60.0,
                    allow_cloud_fallback=True,
                    require_preflight_retrim=False,
                )

        if timeout_seconds is not None:
            eff_timeout = max(1.0, float(timeout_seconds))
            profile = EffectiveBudgetProfile(
                target=profile.target,
                mode=profile.mode,
                prompt_budget_tokens=profile.prompt_budget_tokens,
                history_fetch_limit=profile.history_fetch_limit,
                valid_eps_window=profile.valid_eps_window,
                real_eps_limit=profile.real_eps_limit,
                native_history_limit=profile.native_history_limit,
                past_topics_limit=profile.past_topics_limit,
                max_single_tool_chars=profile.max_single_tool_chars,
                max_total_tool_chars=profile.max_total_tool_chars,
                max_tool_steps=profile.max_tool_steps,
                timeout_seconds=eff_timeout,
                allow_cloud_fallback=profile.allow_cloud_fallback,
                require_preflight_retrim=profile.require_preflight_retrim,
            )
        return profile

    def resolve_prompt_budget(
        self,
        provider_or_model: str = "",
        *,
        is_local: Optional[bool] = None,
        mode: str = "live",
    ) -> int:
        raw = str(provider_or_model or "").strip().lower()
        provider = raw.split(":", 1)[0].split("/", 1)[0].strip() if raw else ""
        return self.resolve_budget_profile(
            mode=mode,
            provider=provider,
            is_local=is_local,
        ).prompt_budget_tokens

    def get_resolved_leak_samples_path(self) -> Path:
        p = Path(self.leak_samples_path)
        if p.is_absolute():
            return p
        return PROJECT_ROOT / p


class WatchdogConfig(BaseModel):
    enabled: bool = True
    probe_interval_seconds: float = 1.5
    micro_freeze_ms: float = 1000.0
    warning_ms: float = 3500.0
    critical_ms: float = 15000.0
    deadlock_ms: float = 45000.0
    grace_period_seconds: float = 15.0
    on_deadlock: str = "health_503"  # health_503 | log_only | hard_exit
    health_probe_enabled: bool = True
    health_probe_port: int = 23338


class NoticesConfig(BaseModel):
    monika_mentions_critical_tech: bool = True
    lease_seconds: int = 60
    max_attempts: int = 5
    cleanup_days: int = 7


class SandboxConfig(BaseModel):
    enabled: bool = False
    image: str = "monika-sandbox-py:latest"
    socket_worker_url: str = "http://127.0.0.1:23340"
    socket_worker_token: str = ""
    host_monika_lab_path: str = ""
    lab_dir: str = ""
    max_lab_mb: int = 100
    max_concurrent: int = 1
    memory_mb: int = 512
    cpus: float = 1.0
    pids_limit: int = 64
    timeout_seconds: int = 30
    max_timeout_seconds: int = 60
    max_output_bytes: int = 32768
    min_available_ram_mb: int = 768
    max_swap_used_percent: float = 90.0
    allow_gpus: bool = False
    allow_network: bool = False
    egress_proxy_url: str = ""
    allow_local_subprocess_fallback: bool = False
    py27_executable: str = ""
    idle_daily_practice_enabled: bool = True
    manual_override_allowed: bool = True
    approval_ttl_seconds: int = 3600


class IntimacyConfig(BaseModel):
    allow_18_plus: bool = False


class GraphitiConfig(BaseModel):
    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = Field(default=6379, ge=1, le=65535)
    database: str = "emerald_mind"
    group_id: str = "monika_main"
    password: str = ""
    mem_limit_mb: int = Field(default=512, ge=128, le=4096)
    batch_mode: bool = True
    batch_interval_seconds: int = Field(default=1800, ge=60)
    max_batch_episodes: int = Field(default=20, ge=1, le=200)
    query_timeout_ms: int = Field(default=200, ge=20, le=5000)
    query_limit: int = Field(default=8, ge=1, le=50)
    llm_provider: str = "cliproxy"
    llm_model: str = "deepseek-v4.1-flash"
    thinking_disabled: bool = True
    exclude_vault_private: bool = True
    exclude_temporary_chat: bool = True
    backfill_default_days: int = Field(default=60, ge=1, le=365)
    retry_queue_path: str = "backend/data/graphiti_retry_queue.jsonl"

    def get_resolved_retry_queue_path(self) -> Path:
        p = Path(self.retry_queue_path)
        if p.is_absolute():
            return p
        return PROJECT_ROOT / p

    def get_falkordb_uri(self) -> str:
        return f"redis://{self.host}:{self.port}"


class EmbeddingConfig(BaseModel):
    enabled: bool = True
    provider: Literal["local", "cloud", "disabled"] = "local"
    active_space_id: str = Field(default="embeddinggemma-2:768", min_length=1)
    model_name: str = "google/embeddinggemma-2"
    dimensions: int = Field(default=768, ge=64, le=8192)
    local_url: str = "http://127.0.0.1:8090/v1/embeddings"
    local_device: Literal["cpu", "cuda", "auto"] = "cpu"
    quantization: Literal["q4_k_m", "q8_0", "bf16", "fp16"] = "q8_0"
    cloud_fallback: bool = False
    cloud_provider: str = "gemini"
    cloud_model: str = "gemini-embedding-2"
    cloud_space_id: str = Field(default="gemini-embedding-2:768", min_length=1)
    cloud_api_key: str = ""
    fts5_ppr_fallback: bool = True
    multimodal_images_enabled: bool = True
    timeout_seconds: float = Field(default=15.0, ge=1.0, le=120.0)
    batch_size: int = Field(default=16, ge=1, le=128)
    max_context_tokens: int = Field(default=8192, ge=256, le=32768)

    def resolve_space_id(self, provider: Optional[str] = None) -> str:
        target = (provider or self.provider or "local").strip().lower()
        if target == "cloud":
            return self.cloud_space_id.strip()
        return self.active_space_id.strip()

    @staticmethod
    def is_space_compatible(space_a: str, space_b: str) -> bool:
        norm_a = str(space_a or "").strip().lower()
        norm_b = str(space_b or "").strip().lower()
        return bool(norm_a and norm_b and norm_a == norm_b)


class BackgroundQuotasConfig(BaseModel):
    enabled: bool = True
    daily_total_tokens: int = Field(default=5_000_000, ge=10_000)
    on_exhausted: Literal["skipped", "log_only"] = "skipped"
    protected_buckets: List[str] = Field(default_factory=lambda: ["night_dream"])
    min_night_dream_reserve_tokens: int = Field(default=250_000, ge=0)
    bucket_shares: Dict[str, float] = Field(
        default_factory=lambda: {
            "consolidation": 0.35,
            "proactive": 0.15,
            "inner_thoughts": 0.15,
            "condenser": 0.15,
            "idle_loop": 0.10,
            "night_dream": 0.10,
        }
    )
    reset_hour_local: int = Field(default=4, ge=0, le=23)
    state_file: str = "backend/data/bg_quotas_state.json"

    def compute_bucket_limits(self) -> Dict[str, int]:
        """Computes per-bucket daily token limits while guaranteeing the night_dream reserve."""
        total = max(0, int(self.daily_total_tokens))
        cleaned: Dict[str, float] = {
            str(k).strip(): float(v)
            for k, v in self.bucket_shares.items()
            if str(k).strip() and float(v) > 0.0
        }
        if "night_dream" not in cleaned:
            cleaned["night_dream"] = 0.10

        share_sum = sum(cleaned.values()) or 1.0
        normalized = {k: v / share_sum for k, v in cleaned.items()}

        reserve_floor = min(total, max(0, int(self.min_night_dream_reserve_tokens)))
        raw_dream = int(total * normalized["night_dream"])
        dream_limit = max(raw_dream, reserve_floor)
        remaining = max(0, total - dream_limit)

        other_keys = [k for k in normalized if k != "night_dream"]
        other_sum = sum(normalized[k] for k in other_keys)
        limits: Dict[str, int] = {"night_dream": dream_limit}
        if other_keys and other_sum > 0.0:
            for key in other_keys:
                limits[key] = int(remaining * (normalized[key] / other_sum))
        return limits

    def get_resolved_state_file(self) -> Path:
        p = Path(self.state_file)
        if p.is_absolute():
            return p
        return PROJECT_ROOT / p


class PlayerBootstrapConfig(BaseModel):
    name: str = ""
    city: str = ""
    timezone: str = "auto"


class PersonaStyleConfig(BaseModel):
    preset: Literal["canonical", "warm", "playful", "concise"] = "canonical"
    reply_length: Literal["short", "medium", "detailed"] = "medium"
    emoji_level: Literal["none", "light", "rich"] = "light"
    custom_instructions: str = ""


class HotkeysConfig(BaseModel):
    open_chat: str = "Ctrl+Shift+M"
    quick_hide: str = "Ctrl+Shift+H"
    voice_ptt: str = ""


class UpdatesConfig(BaseModel):
    enabled: bool = False
    mode: Literal["manual", "notify", "off"] = "manual"
    github_repo: str = "Ropfire/project-emerald-mind"
    channel: Literal["stable", "prerelease"] = "prerelease"
    check_interval_hours: int = Field(default=24, ge=1, le=168)


class AppConfig(BaseModel):
    language: Literal["ru", "en", "zh"] = "ru"
    profile: Literal["lite", "standard", "full"] = "standard"
    setup_completed: bool = False
    player: PlayerBootstrapConfig = Field(default_factory=PlayerBootstrapConfig)
    persona_style: PersonaStyleConfig = Field(default_factory=PersonaStyleConfig)
    hotkeys: HotkeysConfig = Field(default_factory=HotkeysConfig)
    updates: UpdatesConfig = Field(default_factory=UpdatesConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    voice: VoiceConfig = Field(default_factory=VoiceConfig)
    perception: PerceptionConfig = Field(default_factory=PerceptionConfig)
    autonomy: AutonomyConfig = Field(default_factory=AutonomyConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    smarthome: SmartHomeConfig = Field(default_factory=SmartHomeConfig)
    observability: ObservabilityConfig = Field(default_factory=ObservabilityConfig)
    recipes: RecipesConfig = Field(default_factory=RecipesConfig)
    diagnostics: DiagnosticsConfig = Field(default_factory=DiagnosticsConfig)
    hygiene: HygieneConfig = Field(default_factory=HygieneConfig)
    watchdog: WatchdogConfig = Field(default_factory=WatchdogConfig)
    notices: NoticesConfig = Field(default_factory=NoticesConfig)
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)
    intimacy: IntimacyConfig = Field(default_factory=IntimacyConfig)
    graphiti: GraphitiConfig = Field(default_factory=GraphitiConfig)
    embedding: EmbeddingConfig = Field(default_factory=EmbeddingConfig)
    background_quotas: BackgroundQuotasConfig = Field(default_factory=BackgroundQuotasConfig)


    def has_configured_llm_key(self) -> bool:
        """True if any provider has a real non-placeholder API key or local endpoint model configured."""
        if (self.llm.openrouter.api_key or "").strip():
            return True
        if (self.llm.kinetic.api_key or "").strip():
            return True
        if (self.llm.openai_compatible.api_key or "").strip() and (self.llm.openai_compatible.base_url or "").strip():
            return True
        ck = (self.llm.cliproxy.api_key or "").strip()
        if ck and ck != "local-cliproxy":
            return True
        if (self.llm.default_provider or "").strip().lower() == "lmstudio" and (self.llm.lmstudio.local_model or "").strip():
            return True
        return False

    def needs_setup(self, config_path: Optional[Path] = None) -> bool:
        """True only for fresh installs that have neither completed setup nor configured an LLM key."""
        if self.setup_completed:
            return False
        target = config_path or Path(os.getenv("MONIKA_CONFIG_PATH") or (BACKEND_DIR / "config.yaml"))
        if target.exists() and self.has_configured_llm_key():
            return False
        return True


def load_config(config_path: Optional[str] = None) -> AppConfig:
    """Загружает конфигурацию из YAML файла с наложением переменных окружения."""
    env_cfg_path = os.getenv("MONIKA_CONFIG_PATH", "").strip()
    path = Path(config_path) if config_path else (Path(env_cfg_path) if env_cfg_path else BACKEND_DIR / "config.yaml")
    data: Dict[str, Any] = {}
    if path.exists():
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}

    config = AppConfig(**data)

    # Заполнение ключей CLIProxy, KineticRouter и OpenRouter из окружения
    env_cliproxy_key = os.getenv("CLIPROXY_API_KEY")
    if env_cliproxy_key:
        config.llm.cliproxy.api_key = env_cliproxy_key
    elif not config.llm.cliproxy.api_key:
        config.llm.cliproxy.api_key = "local-cliproxy"

    env_kinetic_key = os.getenv("KINETIC_API_KEY")
    if env_kinetic_key and not config.llm.kinetic.api_key:
        config.llm.kinetic.api_key = env_kinetic_key

    env_openrouter_key = os.getenv("OPENROUTER_API_KEY")
    if env_openrouter_key and not config.llm.openrouter.api_key:
        config.llm.openrouter.api_key = env_openrouter_key

    env_compat_key = os.getenv("OPENAI_COMPAT_API_KEY")
    if env_compat_key and not config.llm.openai_compatible.api_key:
        config.llm.openai_compatible.api_key = env_compat_key

    # Поддержка URL и параметров озвучки/STT из переменных окружения
    def _env_bool(name: str) -> Optional[bool]:
        val = os.getenv(name)
        if val is None or val.strip() == "":
            return None
        return val.strip().lower() in ("1", "true", "yes", "on")

    env_fish_audio = os.getenv("FISH_AUDIO_URL")
    if env_fish_audio:
        config.voice.fish_audio_url = env_fish_audio
    env_ref_id = os.getenv("FISH_AUDIO_REFERENCE_ID")
    if env_ref_id:
        config.voice.reference_id = env_ref_id
    if (env_silent := _env_bool("MONIKA_VOICE_SILENT_MODE")) is not None:
        config.voice.silent_mode = env_silent
    env_prefetch = os.getenv("MONIKA_TTS_PREFETCH_MODE")
    if env_prefetch and env_prefetch.strip().lower() in ("first_then_bg", "all_blocking", "off"):
        config.voice.prefetch_mode = env_prefetch.strip().lower()
    env_stt_url = os.getenv("MONIKA_STT_URL")
    if env_stt_url:
        config.voice.stt_url = env_stt_url
    env_stt_pc_url = os.getenv("MONIKA_STT_PC_URL")
    if env_stt_pc_url is not None and env_stt_pc_url.strip():
        config.voice.stt_pc_url = env_stt_pc_url.strip()
    env_stt_server_url = os.getenv("MONIKA_STT_SERVER_URL")
    if env_stt_server_url is not None and env_stt_server_url.strip():
        config.voice.stt_server_url = env_stt_server_url.strip()
    env_stt_key = os.getenv("MONIKA_STT_API_KEY")
    if env_stt_key:
        config.voice.stt_api_key = env_stt_key
    env_stt_model = os.getenv("MONIKA_STT_MODEL")
    if env_stt_model:
        config.voice.stt_model = env_stt_model
    env_salute_key = os.getenv("SALUTE_SPEECH_AUTH_KEY")
    if env_salute_key and env_salute_key.strip() and not config.voice.salute_auth_key:
        config.voice.salute_auth_key = env_salute_key.strip()
    env_salute_scope = os.getenv("SALUTE_SPEECH_SCOPE")
    if env_salute_scope and env_salute_scope.strip():
        config.voice.salute_scope = env_salute_scope.strip()

    # Opt-in Vision & Autonomy env overrides
    if (env_screenshots := _env_bool("MONIKA_ALLOW_SCREENSHOTS")) is not None:
        config.perception.allow_screenshots = env_screenshots
    env_vision_model = os.getenv("MONIKA_VISION_MODEL")
    if env_vision_model and env_vision_model.strip():
        v_model = env_vision_model.strip()
        config.llm.cliproxy.vision_model = v_model
        config.perception.vision.bg_screen.model = v_model
        config.perception.vision.user_photo.model = v_model
    env_vision_bg_model = os.getenv("MONIKA_VISION_BG_MODEL")
    if env_vision_bg_model and env_vision_bg_model.strip():
        config.perception.vision.bg_screen.model = env_vision_bg_model.strip()
    env_vision_photo_model = os.getenv("MONIKA_VISION_PHOTO_MODEL")
    if env_vision_photo_model and env_vision_photo_model.strip():
        config.perception.vision.user_photo.model = env_vision_photo_model.strip()
    env_vision_fallback = os.getenv("MONIKA_VISION_FALLBACK_MODEL")
    if env_vision_fallback and env_vision_fallback.strip():
        v_fb = env_vision_fallback.strip()
        config.llm.cliproxy.vision_fallback_model = v_fb
        config.perception.vision.user_photo.fallback_model = v_fb
    if (env_save_frames := _env_bool("MONIKA_VISION_SAVE_FRAMES")) is not None:
        config.perception.vision_save_frames = env_save_frames
    env_storage_mb = os.getenv("MONIKA_VISION_STORAGE_MAX_MB")
    if env_storage_mb and env_storage_mb.strip().isdigit():
        config.perception.vision_storage_max_mb = max(10, int(env_storage_mb.strip()))
    if (env_privacy := _env_bool("MONIKA_PRIVACY_MODE")) is not None:
        config.perception.privacy_mode_default = env_privacy
    if (env_idle := _env_bool("MONIKA_IDLE_ENABLED")) is not None:
        config.autonomy.idle_enabled = env_idle

    # Smart Home (Home Assistant) env overrides
    env_ha_url = os.getenv("MONIKA_HA_URL")
    if env_ha_url and env_ha_url.strip():
        config.smarthome.ha_url = env_ha_url.strip().rstrip("/")
    env_ha_token = os.getenv("MONIKA_HA_TOKEN")
    if env_ha_token and env_ha_token.strip():
        config.smarthome.ha_token = env_ha_token.strip()
        config.smarthome.enabled = True
    if (env_ha_enabled := _env_bool("MONIKA_HA_ENABLED")) is not None:
        config.smarthome.enabled = env_ha_enabled
    if (env_ha_cams := _env_bool("MONIKA_HA_ALLOW_CAMERAS")) is not None:
        config.smarthome.allow_cameras = env_ha_cams

    # Переопределение путей: нужно для контейнера и для проверок на временной БД,
    # чтобы тесты и smoke-запуски не трогали рабочую память.
    env_db_path = os.getenv("MONIKA_MEMORY_DB")
    if env_db_path:
        config.memory.sqlite_db_path = env_db_path
    env_diary_dir = os.getenv("MONIKA_DIARY_DIR")
    if env_diary_dir:
        config.memory.diary_export_dir = env_diary_dir
    env_profile = os.getenv("MONIKA_SECURITY_PROFILE")
    if env_profile:
        config.security.profile = env_profile
    env_action_log = os.getenv("MONIKA_ACTION_LOG_PATH")
    if env_action_log:
        config.security.action_log_path = env_action_log
    if (env_traces := _env_bool("MONIKA_TRACES_ENABLED")) is not None:
        config.observability.traces_enabled = env_traces
    if (env_recipes := _env_bool("MONIKA_RECIPES_ENABLED")) is not None:
        config.recipes.enabled = env_recipes

    # Isolated Sandbox env overrides (opt-in double lock)
    if (env_sandbox_enabled := _env_bool("MONIKA_SANDBOX_ENABLED")) is not None:
        config.sandbox.enabled = env_sandbox_enabled
    env_sandbox_image = os.getenv("MONIKA_SANDBOX_IMAGE")
    if env_sandbox_image and env_sandbox_image.strip():
        config.sandbox.image = env_sandbox_image.strip()
    env_worker_url = os.getenv("MONIKA_SANDBOX_SOCKET_WORKER_URL")
    if env_worker_url and env_worker_url.strip():
        config.sandbox.socket_worker_url = env_worker_url.strip().rstrip("/")
    env_worker_token = os.getenv("MONIKA_SANDBOX_SOCKET_WORKER_TOKEN")
    if env_worker_token and env_worker_token.strip():
        config.sandbox.socket_worker_token = env_worker_token.strip()
    env_host_lab = os.getenv("HOST_MONIKA_LAB_PATH") or os.getenv("MONIKA_LAB_HOST_PATH")
    if env_host_lab and env_host_lab.strip():
        config.sandbox.host_monika_lab_path = env_host_lab.strip()
    env_sandbox_mem = os.getenv("MONIKA_SANDBOX_MEMORY_MB")
    if env_sandbox_mem and env_sandbox_mem.strip().isdigit():
        config.sandbox.memory_mb = max(128, min(2048, int(env_sandbox_mem.strip())))
    env_sandbox_conc = os.getenv("MONIKA_SANDBOX_MAX_CONCURRENT")
    if env_sandbox_conc and env_sandbox_conc.strip().isdigit():
        config.sandbox.max_concurrent = max(1, min(4, int(env_sandbox_conc.strip())))
    if (env_sandbox_gpus := _env_bool("MONIKA_SANDBOX_ALLOW_GPUS")) is not None:
        config.sandbox.allow_gpus = env_sandbox_gpus
    if (env_sandbox_net := _env_bool("MONIKA_SANDBOX_ALLOW_NETWORK")) is not None:
        config.sandbox.allow_network = env_sandbox_net
    env_sandbox_egress = os.getenv("MONIKA_SANDBOX_EGRESS_PROXY_URL")
    if env_sandbox_egress and env_sandbox_egress.strip():
        config.sandbox.egress_proxy_url = env_sandbox_egress.strip()
    if (env_sandbox_local := _env_bool("MONIKA_SANDBOX_ALLOW_LOCAL_FALLBACK")) is not None:
        config.sandbox.allow_local_subprocess_fallback = env_sandbox_local
    env_py27 = os.getenv("MONIKA_PY27_EXECUTABLE")
    if env_py27 and env_py27.strip():
        config.sandbox.py27_executable = env_py27.strip()

    if (env_18_plus := _env_bool("MONIKA_ALLOW_18_PLUS")) is not None:
        config.intimacy.allow_18_plus = env_18_plus

    def _env_int(name: str, *, min_val: int, max_val: Optional[int] = None) -> Optional[int]:
        raw = os.getenv(name)
        if raw is None or not raw.strip():
            return None
        try:
            parsed = int(raw.strip())
        except ValueError:
            return None
        if parsed < min_val:
            return None
        if max_val is not None and parsed > max_val:
            return None
        return parsed

    # Wave 3 Graphiti + FalkorDB env overrides
    if (env_graphiti := _env_bool("MONIKA_GRAPHITI_ENABLED")) is not None:
        config.graphiti.enabled = env_graphiti
    env_falkor_host = os.getenv("MONIKA_FALKORDB_HOST") or os.getenv("FALKORDB_HOST")
    if env_falkor_host and env_falkor_host.strip():
        config.graphiti.host = env_falkor_host.strip()
    env_falkor_port = _env_int("MONIKA_FALKORDB_PORT", min_val=1, max_val=65535) or _env_int(
        "FALKORDB_PORT", min_val=1, max_val=65535
    )
    if env_falkor_port is not None:
        config.graphiti.port = env_falkor_port
    env_falkor_pass = os.getenv("MONIKA_FALKORDB_PASSWORD") or os.getenv("FALKORDB_PASSWORD")
    if env_falkor_pass and env_falkor_pass.strip():
        config.graphiti.password = env_falkor_pass.strip()
    env_graphiti_db = os.getenv("MONIKA_GRAPHITI_DATABASE")
    if env_graphiti_db and env_graphiti_db.strip():
        config.graphiti.database = env_graphiti_db.strip()
    env_graphiti_group = os.getenv("MONIKA_GRAPHITI_GROUP_ID")
    if env_graphiti_group and env_graphiti_group.strip():
        config.graphiti.group_id = env_graphiti_group.strip()

    # Wave 3 Multimodal Embedding env overrides (strict space_id isolation)
    if (env_emb_enabled := _env_bool("MONIKA_EMBEDDING_ENABLED")) is not None:
        config.embedding.enabled = env_emb_enabled
    env_emb_provider = os.getenv("MONIKA_EMBEDDING_PROVIDER")
    if env_emb_provider and env_emb_provider.strip().lower() in ("local", "cloud", "disabled"):
        config.embedding.provider = env_emb_provider.strip().lower()  # type: ignore[assignment]
    env_emb_space = os.getenv("MONIKA_EMBEDDING_SPACE_ID")
    if env_emb_space and env_emb_space.strip():
        config.embedding.active_space_id = env_emb_space.strip()
    env_emb_url = os.getenv("MONIKA_EMBEDDING_LOCAL_URL")
    if env_emb_url and env_emb_url.strip():
        config.embedding.local_url = env_emb_url.strip()
    if (env_emb_cloud_fb := _env_bool("MONIKA_EMBEDDING_CLOUD_FALLBACK")) is not None:
        config.embedding.cloud_fallback = env_emb_cloud_fb
    env_emb_key = os.getenv("MONIKA_EMBEDDING_CLOUD_API_KEY") or os.getenv("GEMINI_API_KEY")
    if env_emb_key and env_emb_key.strip() and not config.embedding.cloud_api_key:
        config.embedding.cloud_api_key = env_emb_key.strip()

    # Wave 3 Background Token Quotas env overrides (5.0M/day split + night_dream reserve)
    if (env_bg_enabled := _env_bool("MONIKA_BG_QUOTAS_ENABLED")) is not None:
        config.background_quotas.enabled = env_bg_enabled
    env_bg_total = _env_int("MONIKA_BG_QUOTAS_DAILY_TOTAL", min_val=10_000)
    if env_bg_total is not None:
        config.background_quotas.daily_total_tokens = env_bg_total
    env_bg_reserve = _env_int("MONIKA_BG_QUOTAS_NIGHT_DREAM_RESERVE", min_val=0)
    if env_bg_reserve is not None:
        config.background_quotas.min_night_dream_reserve_tokens = env_bg_reserve

    # Создание директорий базы данных и логов при необходимости
    db_file = config.memory.get_resolved_db_path()
    db_file.parent.mkdir(parents=True, exist_ok=True)

    diary_dir = config.memory.get_resolved_diary_dir()
    diary_dir.mkdir(parents=True, exist_ok=True)

    audit_file = config.security.get_resolved_audit_log()
    audit_file.parent.mkdir(parents=True, exist_ok=True)

    action_file = config.security.get_resolved_action_log()
    action_file.parent.mkdir(parents=True, exist_ok=True)

    return config


config = load_config()
