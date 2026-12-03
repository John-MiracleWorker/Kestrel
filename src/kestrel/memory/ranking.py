"""Shared-corpus FTS5 query tokenization, intent routing, and RRF hybrid ranking."""

from __future__ import annotations

import re

from .models import LayerPolicy, MemoryHit, MemoryLayer, MemoryRecord

_TOKEN_RE = re.compile(r"[a-zA-Z0-9_]+")
_RRF_K = 60.0

_STOPWORDS: frozenset[str] = frozenset(
    {
        "a", "about", "also", "an", "and", "are", "as", "at", "be", "by", "can", "could",
        "did", "do", "does", "for", "from", "had", "has", "have", "in", "into", "is", "it",
        "its", "just", "of", "on", "or", "our", "should", "some", "that", "the", "their",
        "them", "then", "there", "these", "they", "this", "to", "was", "we", "were", "what",
        "when", "where", "which", "who", "will", "with", "would", "you", "your",
    }
)
_PROCEDURAL_CUES: frozenset[str] = frozenset(
    {
        "how", "fix", "debug", "error", "fail", "failed", "failure", "workflow", "deploy",
        "step", "steps", "recipe", "playbook", "procedure", "recover", "rollback", "retry",
        "run", "setup", "install", "migrate", "troubleshoot",
    }
)
_SEMANTIC_CUES: frozenset[str] = frozenset(
    {
        "url", "endpoint", "limit", "limits", "rate", "config", "token", "tokens", "auth",
        "header", "schema", "version", "port", "api", "pagination", "webhook", "signature",
        "architecture", "format", "default", "current",
    }
)
_POLICY_CUES: frozenset[str] = frozenset(
    {"policy", "never", "must", "forbidden", "allowed", "safety", "approval", "constraint", "rule", "rules"}
)
_SELF_CUES: frozenset[str] = frozenset({"prefer", "preference", "preferences", "style", "tone", "user", "concise"})
_HISTORY_QUERY_CUES: frozenset[str] = frozenset(
    {"old", "legacy", "previous", "history", "retired", "deprecated", "removed", "obsolete", "before", "used"}
)
_OBSOLETE_DOC_PHRASES: tuple[str, ...] = (
    "is obsolete", "was retired", "no longer served", "no longer used",
    "has been removed", "is deprecated", "deprecated and removed",
)


def query_tokens(query_text: str) -> list[str]:
    raw = [t.lower() for t in _TOKEN_RE.findall(query_text) if len(t) >= 2]
    filtered = [t for t in raw if t not in _STOPWORDS]
    return filtered or raw


def build_fts5_query(query_text: str) -> str:
    tokens = list(dict.fromkeys(query_tokens(query_text)))[:16]
    return " OR ".join(f'"{tok}"' for tok in tokens)


def query_intent_boosts(query_text: str) -> dict[MemoryLayer, float]:
    tokens = set(_TOKEN_RE.findall(query_text.lower()))
    boosts: dict[MemoryLayer, float] = {}
    if tokens & _PROCEDURAL_CUES:
        boosts[MemoryLayer.PROCEDURAL] = 0.14
        boosts[MemoryLayer.EPISODIC] = 0.04
    if tokens & _SEMANTIC_CUES:
        boosts[MemoryLayer.SEMANTIC] = 0.14
    if tokens & _POLICY_CUES:
        boosts[MemoryLayer.POLICY] = 0.15
    if tokens & _SELF_CUES:
        boosts[MemoryLayer.SELF] = 0.14
    return boosts


def fuse_and_rank(
    query_text: str,
    lex_rows: list[tuple[MemoryRecord, int, float]],
    vec_rows: list[tuple[MemoryRecord, int, float]],
    *,
    policies: dict[MemoryLayer, LayerPolicy],
    k: int,
) -> list[MemoryHit]:
    """Fuse lexical BM25 + vector KNN hits via RRF with tier authority, intent, and recency."""
    records: dict[str, MemoryRecord] = {}
    seqs: dict[str, int] = {}
    lex_rank: dict[str, int] = {}
    lex_raw: dict[str, float] = {}
    vec_rank: dict[str, int] = {}
    vec_raw: dict[str, float] = {}

    max_lex = max((score for _, _, score in lex_rows), default=1.0) or 1.0
    for rank, (rec, seq, score) in enumerate(lex_rows, start=1):
        records[rec.id] = rec
        seqs[rec.id] = seq
        lex_rank[rec.id] = rank
        lex_raw[rec.id] = max(0.0, score / max_lex)

    for rank, (rec, seq, score) in enumerate(vec_rows, start=1):
        records[rec.id] = rec
        seqs[rec.id] = seq
        vec_rank[rec.id] = rank
        vec_raw[rec.id] = max(0.0, score)

    if not records:
        return []

    q_toks = set(query_tokens(query_text))
    intent = query_intent_boosts(query_text)
    asks_history = bool(set(_TOKEN_RE.findall(query_text.lower())) & _HISTORY_QUERY_CUES)
    min_seq, max_seq = min(seqs.values()), max(seqs.values())
    seq_span = max(max_seq - min_seq, 1)

    hits: list[MemoryHit] = []
    for rec_id, rec in records.items():
        rrf = (1.0 / (_RRF_K + lex_rank[rec_id]) if rec_id in lex_rank else 0.0) + (
            1.0 / (_RRF_K + vec_rank[rec_id]) if rec_id in vec_rank else 0.0
        )
        l_norm = lex_raw.get(rec_id, 0.0)
        v_norm = vec_raw.get(rec_id, 0.0)
        haystack = set(_TOKEN_RE.findall(f"{rec.title} {rec.content}".lower()))
        coverage = (len(q_toks & haystack) / len(q_toks)) if q_toks else 0.0

        base = (rrf * 24.0) + (0.75 * l_norm) + (0.45 * v_norm) + (0.15 * coverage)
        tier_mult = policies[rec.layer].tier_boost + intent.get(rec.layer, 0.0)
        conf_mult = 0.88 + 0.12 * rec.confidence
        recency_mult = 1.0 + 0.04 * ((seqs[rec_id] - min_seq) / seq_span)

        obsolete_mult = 1.0
        if not asks_history:
            lowered = f"{rec.title} {rec.content}".lower()
            if any(phrase in lowered for phrase in _OBSOLETE_DOC_PHRASES):
                obsolete_mult = 0.65

        final_score = base * tier_mult * conf_mult * recency_mult * obsolete_mult
        hits.append(
            MemoryHit(
                record=rec,
                score=round(final_score, 6),
                lexical_score=round(l_norm, 4),
                vector_score=round(v_norm, 4),
                snippet=rec.content[:240],
            )
        )

    hits.sort(key=lambda h: (h.score, h.record.importance, seqs[h.record.id]), reverse=True)
    return hits[:k]
