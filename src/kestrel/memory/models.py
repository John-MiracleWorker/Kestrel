"""Core data models for Kestrel's 6-tier memory and unified Playbook system."""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from hashlib import sha256
from typing import Any
from uuid import uuid4


class MemoryLayer(StrEnum):
    """Six nested memory tiers ordered from volatile scratchpad to durable policy."""

    WORKING = "working"
    EPISODIC = "episodic"
    SEMANTIC = "semantic"
    PROCEDURAL = "procedural"
    SELF = "self"
    POLICY = "policy"


STABLE_LAYERS: frozenset[MemoryLayer] = frozenset(
    {MemoryLayer.SEMANTIC, MemoryLayer.PROCEDURAL, MemoryLayer.SELF, MemoryLayer.POLICY}
)


class MemoryKind(StrEnum):
    OBSERVATION = "observation"
    EVENT = "event"
    FACT = "fact"
    FAILURE = "failure"
    PROCEDURE = "procedure"
    PLAYBOOK = "playbook"
    POLICY = "policy"
    SUMMARY = "summary"
    CORRECTION = "correction"


class PlaybookStatus(StrEnum):
    STAGED = "staged"
    ACTIVE = "active"
    DEMOTED = "demoted"
    ROLLED_BACK = "rolled_back"


@dataclass(frozen=True)
class LayerPolicy:
    """Retention, promotion, and retrieval ranking rules for one memory tier."""

    layer: MemoryLayer
    description: str
    retention_days: int
    min_write_confidence: float
    promotion_threshold: float
    min_repeats: int
    tier_boost: float
    decay_half_life_days: float | None  # None = no time decay


DEFAULT_LAYER_POLICIES: dict[MemoryLayer, LayerPolicy] = {
    MemoryLayer.WORKING: LayerPolicy(
        layer=MemoryLayer.WORKING,
        description="Volatile task state, scratch observations, active errors.",
        retention_days=2,
        min_write_confidence=0.20,
        promotion_threshold=0.55,
        min_repeats=1,
        tier_boost=0.92,
        decay_half_life_days=1.0,
    ),
    MemoryLayer.EPISODIC: LayerPolicy(
        layer=MemoryLayer.EPISODIC,
        description="Completed runs, failures, fixes, and decisions with evidence.",
        retention_days=90,
        min_write_confidence=0.45,
        promotion_threshold=0.60,
        min_repeats=1,
        tier_boost=1.00,
        decay_half_life_days=30.0,
    ),
    MemoryLayer.SEMANTIC: LayerPolicy(
        layer=MemoryLayer.SEMANTIC,
        description="Validated facts about codebases, APIs, configs, and architecture.",
        retention_days=365,
        min_write_confidence=0.70,
        promotion_threshold=0.75,
        min_repeats=1,
        tier_boost=1.18,
        decay_half_life_days=None,
    ),
    MemoryLayer.PROCEDURAL: LayerPolicy(
        layer=MemoryLayer.PROCEDURAL,
        description="Reusable playbooks, debug recipes, and triggered behavior rules.",
        retention_days=365,
        min_write_confidence=0.75,
        promotion_threshold=0.78,
        min_repeats=1,
        tier_boost=1.20,
        decay_half_life_days=None,
    ),
    MemoryLayer.SELF: LayerPolicy(
        layer=MemoryLayer.SELF,
        description="User workflow preferences, style rules, and agent capability notes.",
        retention_days=365,
        min_write_confidence=0.75,
        promotion_threshold=0.75,
        min_repeats=1,
        tier_boost=1.14,
        decay_half_life_days=None,
    ),
    MemoryLayer.POLICY: LayerPolicy(
        layer=MemoryLayer.POLICY,
        description="Rare, human-approved hard constraints and safety rules.",
        retention_days=3650,
        min_write_confidence=0.95,
        promotion_threshold=0.95,
        min_repeats=1,
        tier_boost=1.30,
        decay_half_life_days=None,
    ),
}


@dataclass(frozen=True)
class EvidenceRef:
    """Pointer to primary evidence supporting a memory record."""

    source: str
    locator: str
    quote: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"source": self.source, "locator": self.locator, "quote": self.quote}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> EvidenceRef:
        return cls(
            source=str(raw["source"]),
            locator=str(raw["locator"]),
            quote=str(raw["quote"]) if raw.get("quote") is not None else None,
        )


@dataclass(frozen=True)
class PlaybookTrigger:
    """Deterministic activation predicates for procedural/policy Playbooks."""

    query_patterns: tuple[str, ...] = ()
    path_globs: tuple[str, ...] = ()
    tool_names: tuple[str, ...] = ()
    error_patterns: tuple[str, ...] = ()
    task_families: tuple[str, ...] = ()

    def is_empty(self) -> bool:
        return not (
            self.query_patterns
            or self.path_globs
            or self.tool_names
            or self.error_patterns
            or self.task_families
        )

    def match_reasons(
        self,
        *,
        query: str = "",
        paths: tuple[str, ...] = (),
        tools: tuple[str, ...] = (),
        error_text: str = "",
        task_family: str = "",
    ) -> tuple[str, ...]:
        """Return exact predicates that matched (never fabricates unmatched reasons)."""
        reasons: list[str] = []
        q_low = query.lower()
        for pat in self.query_patterns:
            if pat and (pat.lower() in q_low or _safe_regex_search(pat, query)):
                reasons.append(f"query:{pat}")
        for glob in self.path_globs:
            if any(fnmatch.fnmatch(p, glob) for p in paths):
                reasons.append(f"path:{glob}")
        tool_set = {t.lower() for t in tools}
        for tool in self.tool_names:
            if tool.lower() in tool_set:
                reasons.append(f"tool:{tool}")
        err_low = error_text.lower()
        for pat in self.error_patterns:
            if pat and (pat.lower() in err_low or _safe_regex_search(pat, error_text)):
                reasons.append(f"error:{pat}")
        if task_family and task_family.lower() in {f.lower() for f in self.task_families}:
            reasons.append(f"task_family:{task_family}")
        return tuple(reasons)

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_patterns": list(self.query_patterns),
            "path_globs": list(self.path_globs),
            "tool_names": list(self.tool_names),
            "error_patterns": list(self.error_patterns),
            "task_families": list(self.task_families),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> PlaybookTrigger | None:
        if not raw:
            return None
        trig = cls(
            query_patterns=tuple(str(x) for x in raw.get("query_patterns", ())),
            path_globs=tuple(str(x) for x in raw.get("path_globs", ())),
            tool_names=tuple(str(x) for x in raw.get("tool_names", ())),
            error_patterns=tuple(str(x) for x in raw.get("error_patterns", ())),
            task_families=tuple(str(x) for x in raw.get("task_families", ())),
        )
        return None if trig.is_empty() else trig


@dataclass
class MemoryRecord:
    """Canonical record stored in Kestrel's unified SQLite memory.db."""

    title: str
    content: str
    layer: MemoryLayer
    kind: MemoryKind = MemoryKind.OBSERVATION
    id: str = field(default_factory=lambda: f"mem_{uuid4().hex[:16]}")
    project_id: str | None = None
    confidence: float = 0.6
    importance: float = 0.5
    active: bool = True
    promotion_status: str = "confirmed"
    superseded_by: str | None = None
    evidence: list[EvidenceRef] = field(default_factory=list)
    tags: dict[str, str] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    trigger: PlaybookTrigger | None = None
    playbook_status: PlaybookStatus | None = None
    helpful_count: int = 0
    harmful_count: int = 0
    consecutive_failures: int = 0
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    expires_at: datetime | None = None
    last_retrieved_at: datetime | None = None
    retrieval_count: int = 0

    def __post_init__(self) -> None:
        if not self.title.strip():
            raise ValueError("MemoryRecord.title cannot be empty")
        if not self.content.strip():
            raise ValueError("MemoryRecord.content cannot be empty")
        if not 0.0 <= self.confidence <= 1.0:
            raise ValueError("confidence must be within [0.0, 1.0]")
        if not 0.0 <= self.importance <= 1.0:
            raise ValueError("importance must be within [0.0, 1.0]")

    @property
    def content_hash(self) -> str:
        payload = f"{self.layer.value}:{self.kind.value}:{self.title.strip()}:{self.content.strip()}"
        return sha256(payload.encode("utf-8")).hexdigest()

    @property
    def is_playbook(self) -> bool:
        return self.kind in {MemoryKind.PLAYBOOK, MemoryKind.PROCEDURE, MemoryKind.POLICY} and (
            self.trigger is not None or self.playbook_status is not None
        )


@dataclass(frozen=True)
class RetrievalQuery:
    query: str
    layers: tuple[MemoryLayer, ...] = tuple(MemoryLayer)
    k: int = 8
    project_id: str | None = None
    include_inactive: bool = False
    mode: str = "hybrid"  # "hybrid" | "lex" | "vec"


@dataclass(frozen=True)
class MemoryHit:
    record: MemoryRecord
    score: float
    lexical_score: float = 0.0
    vector_score: float = 0.0
    snippet: str | None = None


@dataclass(frozen=True)
class MatchedPlaybook:
    record: MemoryRecord
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class CompiledContext:
    objective: str
    policy_block: str
    playbooks_block: str
    evidence_block: str
    hits: tuple[MemoryHit, ...]
    matched_playbooks: tuple[MatchedPlaybook, ...]
    conflict_warnings: tuple[str, ...]
    estimated_tokens: int


def _safe_regex_search(pattern: str, text: str) -> bool:
    if not text:
        return False
    try:
        return re.search(pattern, text, re.IGNORECASE) is not None
    except re.error:
        return False
