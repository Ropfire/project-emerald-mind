"""Pydantic models for declarative lazy recipes and background execution runs."""
from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, model_validator


class RecipeSpec(BaseModel):
    id: str = Field(..., pattern=r"^[a-z0-9_]{2,48}$")
    title: str = Field(..., min_length=1, max_length=120)
    description: str = Field(..., min_length=1, max_length=200)
    keywords: List[str] = Field(default_factory=list)
    mode: Literal["llm", "hybrid", "handler"] = "llm"
    handler: Optional[str] = None
    allowed_tools: List[str] = Field(default_factory=list)
    max_steps: int = Field(default=4, ge=1, le=5)
    timeout_seconds: float = Field(default=60.0, ge=5.0, le=120.0)
    approval_ttl_seconds: int = Field(default=600, ge=30, le=3600)
    allow_telegram_push: bool = True
    priority: int = Field(default=7, ge=1, le=10)
    parameters_schema: Dict[str, Any] = Field(default_factory=dict)
    prompt_template: str = Field(default="")

    @model_validator(mode="after")
    def _validate_mode_requirements(self) -> "RecipeSpec":
        if self.mode in ("handler", "hybrid") and not (self.handler or "").strip():
            raise ValueError(f"Recipe {self.id!r} with mode={self.mode!r} must specify 'handler'")
        if self.mode in ("llm", "hybrid") and not (self.prompt_template or "").strip():
            raise ValueError(f"Recipe {self.id!r} with mode={self.mode!r} must specify 'prompt_template'")
        return self


class PolicyDecision(BaseModel):
    allowed: bool
    requires_approval: bool
    effective_tools: List[str] = Field(default_factory=list)
    mutating_tools: List[str] = Field(default_factory=list)
    denied_tools: List[str] = Field(default_factory=list)
    reason: str = ""
