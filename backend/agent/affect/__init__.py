"""Wave 2/3 AffectEngine package (ALMA+WASABI 3D PAD, 24 OCC, desire curve, reality bridge, CoE, sprites, Inner Thoughts)."""

from backend.agent.affect.affect_engine import AffectEngine
from backend.agent.affect.appraisal_parser import (
    DialogueBox,
    ParsedTurnPayload,
    parse_single_pass_response,
)
from backend.agent.affect.desire_curve import DesireCurveEngine
from backend.agent.affect.inner_thoughts import (
    Disposition,
    InnerThoughtContext,
    InnerThoughtRecord,
    InnerThoughtsEngine,
    classify_motivation_disposition,
    score_motivation,
)
from backend.agent.affect.models import (
    FLIRT_NSFW_CUES,
    AffectSnapshot,
    DesireConfig,
    DesireStage,
    ExternalAffectEvent,
    OCEANAnchor,
    OCCState,
    PADVector,
    ParsedCoE,
    RealityBridgeSignal,
)
from backend.agent.affect.reality_barrier import classify_reality_bridge
from backend.agent.affect.routes import affect_router, mood_router
from backend.agent.affect.sprite_mapper import SpriteMapper

__all__ = [
    "AffectEngine",
    "AffectSnapshot",
    "DesireConfig",
    "DesireCurveEngine",
    "DesireStage",
    "DialogueBox",
    "Disposition",
    "ExternalAffectEvent",
    "FLIRT_NSFW_CUES",
    "InnerThoughtContext",
    "InnerThoughtRecord",
    "InnerThoughtsEngine",
    "OCEANAnchor",
    "OCCState",
    "PADVector",
    "ParsedCoE",
    "ParsedTurnPayload",
    "RealityBridgeSignal",
    "SpriteMapper",
    "affect_router",
    "classify_motivation_disposition",
    "classify_reality_bridge",
    "mood_router",
    "parse_single_pass_response",
    "score_motivation",
]
