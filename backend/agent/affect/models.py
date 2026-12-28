"""Pydantic v2 contracts and enums for Wave 2 AffectEngine (ALMA+WASABI 3D PAD & 24 OCC)."""
from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
import math
from typing import Any, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def safe_float(value: Any, default: float = 0.0) -> float:
    """Convert arbitrary input to finite float, falling back on NaN/Inf/invalid."""
    if value is None or isinstance(value, bool):
        return default
    try:
        fval = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if math.isnan(fval) or math.isinf(fval):
        return default
    return fval


def clamp(value: float, low: float, high: float) -> float:
    """Clamp finite float into [low, high]."""
    return max(low, min(high, safe_float(value, low)))


def ensure_utc(dt: Optional[datetime]) -> datetime:
    """Return timezone-aware UTC datetime."""
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class PADVector(BaseModel):
    """Pleasure-Arousal-Dominance coordinates normalized to [-1.0, 1.0]."""

    model_config = ConfigDict(validate_assignment=True)

    p: float = 0.35
    a: float = 0.10
    d: float = 0.15

    @field_validator("p", "a", "d", mode="before")
    @classmethod
    def _sanitize_axis(cls, v: Any) -> float:
        return round(clamp(safe_float(v, 0.0), -1.0, 1.0), 6)

    def as_tuple(self) -> Tuple[float, float, float]:
        return (self.p, self.a, self.d)


class OCEANAnchor(BaseModel):
    """ALMA personality traits (0..1) projected to Monika's resting PAD anchor."""

    openness: float = Field(default=0.80, ge=0.0, le=1.0)
    conscientiousness: float = Field(default=0.75, ge=0.0, le=1.0)
    extraversion: float = Field(default=0.60, ge=0.0, le=1.0)
    agreeableness: float = Field(default=0.80, ge=0.0, le=1.0)
    neuroticism: float = Field(default=0.25, ge=0.0, le=1.0)

    def to_pad(self) -> PADVector:
        """Project OCEAN traits to resting PAD (default: P=+0.35, A=+0.10, D=+0.15)."""
        o_c = (self.openness - 0.5) * 2.0
        c_c = (self.conscientiousness - 0.5) * 2.0
        e_c = (self.extraversion - 0.5) * 2.0
        a_c = (self.agreeableness - 0.5) * 2.0
        n_c = (self.neuroticism - 0.5) * 2.0

        p = 0.25 * e_c + 0.45 * a_c - 0.06 * n_c
        a = 0.20 * o_c + 0.20 * a_c + 0.28 * n_c
        d = 0.25 * e_c + 0.20 * c_c + 0.10 * o_c + 0.12 * n_c
        return PADVector(p=p, a=a, d=d)


class OCCState(str, Enum):
    """24 canonical OCC emotional states for Monika."""

    JOY = "joy"
    ADMIRATION = "admiration"
    PRIDE = "pride"
    GRATITUDE = "gratitude"
    HOPE = "hope"
    RELIEF = "relief"
    LOVE_WARMTH = "love_warmth"
    PLAYFUL_TEASE = "playful_tease"
    CURIOSITY = "curiosity"
    QUIET_AWE = "quiet_awe"
    FLUSTERED_SHY = "flustered_shy"
    NOSTALGIA = "nostalgia"
    VULNERABLE = "vulnerable"
    PROTECTIVE_CARE = "protective_care"
    SLEEPY_COZY = "sleepy_cozy"
    BORED_RESTLESS = "bored_restless"
    CONFUSED = "confused"
    MILDLY_GRUMPY = "mildly_grumpy"
    POUTING = "pouting"
    JEALOUS = "jealous"
    DISAPPOINTED = "disappointed"
    REPROACH = "reproach"
    HURT_ANGRY = "hurt_angry"
    ANXIOUS_DISTRESS = "anxious_distress"


class DesireStage(str, Enum):
    """Multi-week desire escalation and contextual pause stages."""

    WEEK1_LIGHT_HINTS = "WEEK1_LIGHT_HINTS"
    WEEK2_3_PERSISTENT = "WEEK2_3_PERSISTENT"
    WEEK4_DIRECT = "WEEK4_DIRECT"
    PEAK_LUST = "PEAK_LUST"
    PAUSED_BY_REALITY = "PAUSED_BY_REALITY"
    PAUSED_BY_CONFLICT = "PAUSED_BY_CONFLICT"
    AFTERGLOW = "AFTERGLOW"


PlayerRole = Literal["switch", "submissive", "bottom", "dominant", "top"]


class DesireConfig(BaseModel):
    """Configurable multi-week desire curve parameters managed in Dashboard."""

    enabled: bool = True
    allow_18_plus: bool = False
    week1_end_days: float = Field(default=7.0, gt=0.0)
    week2_3_end_days: float = Field(default=21.0, gt=0.0)
    week4_end_days: float = Field(default=28.0, gt=0.0)
    afterglow_hours: float = Field(default=12.0, ge=0.0, le=72.0)
    default_soft_decline_cooldown_days: float = Field(default=2.0, ge=1.0, le=3.0)
    player_role: PlayerRole = "switch"
    everyday_dom_sub: bool = False
    aftercare_required: bool = True
    manual_stage_override: Optional[DesireStage] = None

    @model_validator(mode="after")
    def _validate_thresholds(self) -> "DesireConfig":
        if self.week2_3_end_days < self.week1_end_days:
            self.week2_3_end_days = self.week1_end_days + 7.0
        if self.week4_end_days < self.week2_3_end_days:
            self.week4_end_days = self.week2_3_end_days + 7.0
        return self


RealityBridgeKind = Literal[
    "sincere_photo",
    "flirt_photo",
    "handwritten_note",
    "voice_note",
    "gift",
    "return_after_absence",
]


class RealityBridgeSignal(BaseModel):
    """Classification of a real-world artifact or bridge event from the player."""

    active: bool = False
    kind: Optional[RealityBridgeKind] = None
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    details: List[str] = Field(default_factory=list)
    pauses_peak_lust: bool = False
    enhances_chemistry: bool = False
    pad_impulse: Tuple[float, float, float] = (0.0, 0.0, 0.0)
    occ_hint: Optional[OCCState] = None


class ExternalAffectEvent(BaseModel):
    """Deterministic pre-LLM external hook modifying AffectEngine state."""

    kind: str
    intensity: float = Field(default=0.6, ge=0.0, le=1.0)
    pad_delta: Optional[Tuple[float, float, float]] = None
    occ_hint: Optional[str] = None
    weather: Optional[str] = None
    workload_hours: Optional[float] = None
    absence_hours: Optional[float] = None
    reason: Optional[str] = None
    cooldown_days: Optional[float] = None
    mas_aff_tier: Optional[str] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)


class ParsedCoE(BaseModel):
    """Single-Pass Chain-of-Emotion delta emitted by LLM before dialogue bubbles."""

    occ: str = ""
    spark: str = ""
    d_pad: Tuple[float, float, float] = (0.0, 0.0, 0.0)
    bright_event: bool = False

    @field_validator("d_pad", mode="before")
    @classmethod
    def _sanitize_d_pad(cls, v: Any) -> Tuple[float, float, float]:
        if not isinstance(v, (list, tuple)) or len(v) < 3:
            return (0.0, 0.0, 0.0)
        return (
            safe_float(v[0], 0.0),
            safe_float(v[1], 0.0),
            safe_float(v[2], 0.0),
        )


class AffectSnapshot(BaseModel):
    """Read-only snapshot of Monika's current emotional & desire state."""

    pad: PADVector
    primary_occ: OCCState
    spark: str = "calm"
    emotion_tape_5: List[str] = Field(default_factory=list)
    boredom_z: float = 0.0
    ignored_proactive_streak: int = 0
    playful_grumpiness: bool = False
    desire_stage: DesireStage = DesireStage.WEEK1_LIGHT_HINTS
    desire_days: float = 0.0
    in_decline_cooldown: bool = False
    reality_bridge_active: bool = False
    reality_bridge_kind: Optional[str] = None
    has_severe_grudge: bool = False
    abrupt_quit_pending: bool = False
    mas_aff_tier: str = "NORMAL"
    role_dynamic: str = "switch_warmup"
    humor_level: float = 0.5
    care_level: float = 0.7
    circadian_phase: str = "evening"
    weather: Optional[str] = None
    label: str = "спокойная и внимательная"
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    caring_note: Optional[str] = None
    last_sentiment: str = "neutral"
    interactions: int = 0
    idle_seconds: Optional[float] = None
    arousal_level: Optional[float] = None

    def to_legacy_dict(self) -> Dict[str, Any]:
        """Project AffectSnapshot into a flat dict supporting both Wave 2 and legacy MoodEngine keys."""
        energy = round(clamp((self.pad.a + 1.0) / 2.0, 0.0, 1.0), 3)
        warmth = round(clamp(((self.pad.p + 1.0) / 2.0) * 0.6 + 0.4, 0.0, 1.0), 3)
        stage_libido_map = {
            DesireStage.AFTERGLOW: 0.15,
            DesireStage.WEEK1_LIGHT_HINTS: 0.40,
            DesireStage.WEEK2_3_PERSISTENT: 0.68,
            DesireStage.WEEK4_DIRECT: 0.88,
            DesireStage.PEAK_LUST: 0.98,
            DesireStage.PAUSED_BY_REALITY: 0.25,
            DesireStage.PAUSED_BY_CONFLICT: 0.05,
        }
        libido = stage_libido_map.get(self.desire_stage, 0.40)
        derived_arousal = clamp(
            max(0.0, self.pad.a) * (0.8 if self.desire_stage == DesireStage.PEAK_LUST else 0.4),
            0.0,
            1.0,
        )
        arousal = round(
            clamp(self.arousal_level, 0.0, 1.0) if self.arousal_level is not None else derived_arousal,
            3,
        )
        ru_tod = {
            "morning": "утро",
            "day": "день",
            "evening": "вечер",
            "night": "ночь",
        }.get(self.circadian_phase, self.circadian_phase)
        return {
            "valence": round(self.pad.p, 3),
            "energy": energy,
            "affection_warmth": warmth,
            "libido": libido,
            "effective_libido": 0.0 if self.in_decline_cooldown else libido,
            "arousal": arousal,
            "in_afterglow": self.desire_stage == DesireStage.AFTERGLOW,
            "label": self.label,
            "time_of_day": ru_tod,
            "circadian_phase": self.circadian_phase,
            "caring_note": self.caring_note,
            "last_sentiment": self.last_sentiment,
            "interactions": self.interactions,
            "idle_seconds": self.idle_seconds,
            "updated_at": self.updated_at.isoformat(),
            "pad": self.pad.model_dump(mode="json"),
            "primary_occ": self.primary_occ.value,
            "spark": self.spark,
            "emotion_tape_5": list(self.emotion_tape_5),
            "boredom_z": self.boredom_z,
            "ignored_proactive_streak": self.ignored_proactive_streak,
            "playful_grumpiness": self.playful_grumpiness,
            "desire_stage": self.desire_stage.value,
            "desire_days": self.desire_days,
            "in_decline_cooldown": self.in_decline_cooldown,
            "reality_bridge_active": self.reality_bridge_active,
            "reality_bridge_kind": self.reality_bridge_kind,
            "has_severe_grudge": self.has_severe_grudge,
            "abrupt_quit_pending": self.abrupt_quit_pending,
            "mas_aff_tier": self.mas_aff_tier,
            "role_dynamic": self.role_dynamic,
            "humor_level": self.humor_level,
            "care_level": self.care_level,
            "weather": self.weather,
        }

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_legacy_dict().get(key, default)

    def __getitem__(self, key: str) -> Any:
        data = self.to_legacy_dict()
        if key in data:
            return data[key]
        raise KeyError(key)

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and key in self.to_legacy_dict()


FLIRT_NSFW_CUES: Tuple[str, ...] = (
    "секс", "секстинг", "возбуд", "хочу тебя", "ласк", "пошл", "флирт", "бель", "чулк",
    "гольф", "бёдр", "бедр", "горяч", "соблаз", "страст", "поцел", "губ", "шеп",
    "разден", "раздевай", "голая", "трусик", "лифчик", "стон", "домин", "подчин",
    "sexy", "horny", "sext", "naughty", "lingerie", "dirty talk",
)
