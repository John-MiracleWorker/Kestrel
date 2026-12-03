"""Data models for Kestrel v2 Adaptive Flock role routing."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

from ..config import FlockMode, ModelSpec


class FlockRole(StrEnum):
    CHAT = "chat"
    PLANNER = "planner"
    EXECUTOR = "executor"
    REVIEWER = "reviewer"


class TaskFamily(StrEnum):
    QUESTION = "question"
    BUGFIX = "bugfix"
    FEATURE = "feature"
    REFACTOR = "refactor"
    REVIEW = "review"
    TEST = "test"


class TaskRisk(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


@dataclass(frozen=True)
class TaskContract:
    objective: str
    role: FlockRole
    task_family: TaskFamily
    risk: TaskRisk = TaskRisk.MEDIUM
    requires_tools: bool = True
    requires_structured: bool = False
    min_context_tokens: int = 8_000
    local_only: bool = False
    max_cost_usd: float = 1.0
    exclude_families: tuple[str, ...] = ()


@dataclass(frozen=True)
class RejectedCandidate:
    model_id: str
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class CandidateScore:
    model_id: str
    score: float
    empirical_success: float
    sample_weight: float
    estimated_cost_usd: float
    exploration_bonus: float


@dataclass(frozen=True)
class RouteDecision:
    contract: TaskContract
    mode: FlockMode
    selected: ModelSpec
    static_pick: ModelSpec
    learned_pick: ModelSpec | None
    scores: tuple[CandidateScore, ...] = field(default_factory=tuple)
    rejected: tuple[RejectedCandidate, ...] = field(default_factory=tuple)
    reason: str = ""
