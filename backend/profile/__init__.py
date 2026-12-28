"""Adaptive player profile, 15-block PlayerDossier, Spaceroom questionnaire, and Deep MAS Save Reader."""
from __future__ import annotations

from backend.profile.dossier_schema import (
    DOSSIER_BLOCKS,
    DOSSIER_BLOCK_IDS,
    DOSSIER_BLOCK_MAP,
    LEGACY_SLOT_TO_DOSSIER,
    MAS_FLAG_OVERRIDE_FIELDS,
    DossierBlockData,
    DossierBlockSpec,
    DossierFieldSpec,
    DossierProposal,
    PlayerDossier,
    export_schema_metadata,
    get_dossier_block_spec,
    resolve_legacy_slot_target,
)
from backend.profile.dossier_store import DossierStore
from backend.profile.followup_engine import AdaptiveFollowupEngine
from backend.profile.mas_pm_mapper import map_mas_pm_flags, summarize_mas_save
from backend.profile.routes import profile_router
from backend.profile.schema import PROFILE_SECTIONS, SLOT_DEFINITIONS, get_section_by_id, get_slot_definition
from backend.profile.store import PlayerProfileStore

__all__ = [
    "AdaptiveFollowupEngine",
    "DOSSIER_BLOCKS",
    "DOSSIER_BLOCK_IDS",
    "DOSSIER_BLOCK_MAP",
    "DossierBlockData",
    "DossierBlockSpec",
    "DossierFieldSpec",
    "DossierProposal",
    "DossierStore",
    "LEGACY_SLOT_TO_DOSSIER",
    "MAS_FLAG_OVERRIDE_FIELDS",
    "PROFILE_SECTIONS",
    "PlayerDossier",
    "PlayerProfileStore",
    "SLOT_DEFINITIONS",
    "export_schema_metadata",
    "get_dossier_block_spec",
    "get_section_by_id",
    "get_slot_definition",
    "map_mas_pm_flags",
    "profile_router",
    "resolve_legacy_slot_target",
    "summarize_mas_save",
]
