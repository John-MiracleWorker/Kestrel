"""Kestrel 6-tier SQLite memory subsystem."""

from .embeddings import (
    DeterministicHashEmbedder,
    Embedder,
    FastEmbedder,
    OpenAICompatEmbedder,
    make_embedder,
)
from .learning import LearningProposal, NestedLearningEngine, PromotionDecision, ValidationEvidence
from .models import (
    DEFAULT_LAYER_POLICIES,
    STABLE_LAYERS,
    CompiledContext,
    EvidenceRef,
    LayerPolicy,
    MatchedPlaybook,
    MemoryHit,
    MemoryKind,
    MemoryLayer,
    MemoryRecord,
    PlaybookStatus,
    PlaybookTrigger,
    RetrievalQuery,
)
from .packer import ContextPacker, estimate_tokens
from .store import MemoryStore

__all__ = [
    "CompiledContext",
    "ContextPacker",
    "DEFAULT_LAYER_POLICIES",
    "DeterministicHashEmbedder",
    "Embedder",
    "EvidenceRef",
    "FastEmbedder",
    "LayerPolicy",
    "LearningProposal",
    "MatchedPlaybook",
    "MemoryHit",
    "MemoryKind",
    "MemoryLayer",
    "MemoryRecord",
    "MemoryStore",
    "NestedLearningEngine",
    "OpenAICompatEmbedder",
    "PlaybookStatus",
    "PlaybookTrigger",
    "PromotionDecision",
    "RetrievalQuery",
    "STABLE_LAYERS",
    "ValidationEvidence",
    "estimate_tokens",
    "make_embedder",
]
