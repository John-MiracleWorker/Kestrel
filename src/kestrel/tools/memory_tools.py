"""Memory & Playbook inspection/learning tools bound to Kestrel's SQLite MemoryStore."""

from __future__ import annotations

from typing import Any

from ..memory import (
    EvidenceRef,
    LearningProposal,
    MemoryKind,
    MemoryLayer,
    MemoryRecord,
    MemoryStore,
    NestedLearningEngine,
    PlaybookStatus,
    RetrievalQuery,
    ValidationEvidence,
)
from .base import RiskLevel, Tool, ToolContext, ToolResult, ToolSpec


class MemorySearchTool(Tool):
    spec = ToolSpec(
        name="memory.search",
        description="Search Kestrel's 6-tier memory (hybrid FTS5 BM25 + vector search).",
        risk=RiskLevel.READ,
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "layer": {"type": "string"},
                "k": {"type": "integer"},
            },
            "required": ["query"],
        },
    )

    def __init__(self, store: MemoryStore) -> None:
        self.store = store

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        raw_layer = args.get("layer")
        layers = (MemoryLayer(str(raw_layer)),) if raw_layer else tuple(MemoryLayer)
        hits = self.store.search(
            RetrievalQuery(
                query=str(args["query"]),
                layers=layers,
                k=min(20, max(1, int(args.get("k", 6)))),
                project_id=ctx.project_id,
            )
        )
        if not hits:
            return ToolResult(self.spec.name, True, "No matching memories found.")
        lines = [
            f"- [{h.record.layer.value} | {h.record.id} | score={h.score:.3f}] {h.record.title}: {h.record.content[:220]}"
            for h in hits
        ]
        return ToolResult(self.spec.name, True, "\n".join(lines))


class MemoryWriteTool(Tool):
    spec = ToolSpec(
        name="memory.write",
        description="Write an observation to volatile working or episodic memory (stable tiers require validated promotion).",
        risk=RiskLevel.READ,
        parameters={
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "content": {"type": "string"},
                "layer": {"type": "string", "enum": ["working", "episodic"]},
            },
            "required": ["title", "content"],
        },
    )

    def __init__(self, store: MemoryStore) -> None:
        self.store = store

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        layer = MemoryLayer(str(args.get("layer", "working")))
        if layer not in {MemoryLayer.WORKING, MemoryLayer.EPISODIC}:
            return ToolResult(
                self.spec.name,
                False,
                "",
                error="Direct writes are limited to working/episodic; stable tiers require validated promotion.",
            )
        rec_id = self.store.put(
            MemoryRecord(
                title=str(args["title"]),
                content=str(args["content"]),
                layer=layer,
                kind=MemoryKind.OBSERVATION if layer == MemoryLayer.WORKING else MemoryKind.EVENT,
                project_id=ctx.project_id,
                confidence=0.6,
                evidence=[EvidenceRef(source="agent_tool", locator=ctx.run_id)],
            )
        )
        return ToolResult(self.spec.name, True, f"Saved {layer.value} memory {rec_id}")


class MemoryCorrectTool(Tool):
    spec = ToolSpec(
        name="memory.correct",
        description="Supersede an outdated or wrong memory record with a corrected version.",
        risk=RiskLevel.WRITE,
        parameters={
            "type": "object",
            "properties": {
                "old_record_id": {"type": "string"},
                "title": {"type": "string"},
                "content": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["old_record_id", "title", "content"],
        },
    )

    def __init__(self, store: MemoryStore, learning: NestedLearningEngine) -> None:
        self.store = store
        self.learning = learning

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        old_id = str(args["old_record_id"])
        existing = self.store.get(old_id, include_inactive=True)
        if existing is None:
            return ToolResult(self.spec.name, False, "", error=f"Record not found: {old_id}")
        if existing.layer == MemoryLayer.POLICY:
            return ToolResult(self.spec.name, False, "", error="Use policy approval path to change policy records.")
        dec = self.learning.promote(
            LearningProposal(
                title=str(args["title"]),
                content=str(args["content"]),
                kind=MemoryKind.CORRECTION,
                target_layer=existing.layer,
                project_id=existing.project_id or ctx.project_id,
                evidence=ValidationEvidence(
                    user_accepted=True,
                    refs=(EvidenceRef(source="correction", locator=old_id),),
                ),
                supersede_ids=(old_id,),
            )
        )
        if not dec.accepted:
            return ToolResult(self.spec.name, False, "", error=dec.reason)
        return ToolResult(self.spec.name, True, f"Superseded {old_id} -> {dec.record_id}")


class MemoryPlaybooksTool(Tool):
    spec = ToolSpec(
        name="memory.playbooks",
        description="List active or staged procedural Playbooks and their helpful/harmful outcome counts.",
        risk=RiskLevel.READ,
        parameters={"type": "object", "properties": {"include_inactive": {"type": "boolean"}}},
    )

    def __init__(self, store: MemoryStore) -> None:
        self.store = store

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        records = self.store.list_records(
            layer=MemoryLayer.PROCEDURAL,
            project_id=ctx.project_id,
            include_inactive=bool(args.get("include_inactive", False)),
            limit=50,
        )
        playbooks = [r for r in records if r.playbook_status is not None]
        if not playbooks:
            return ToolResult(self.spec.name, True, "No playbooks recorded yet.")
        lines = [
            f"- [{p.id} | {p.playbook_status.value if p.playbook_status else 'none'} | +{p.helpful_count}/-{p.harmful_count}] {p.title}"
            for p in playbooks
        ]
        return ToolResult(self.spec.name, True, "\n".join(lines))


class MemoryRollbackTool(Tool):
    spec = ToolSpec(
        name="memory.rollback",
        description="Roll back (disable) a Playbook while keeping its audit history.",
        risk=RiskLevel.POLICY,
        parameters={
            "type": "object",
            "properties": {"record_id": {"type": "string"}, "reason": {"type": "string"}},
            "required": ["record_id"],
        },
    )

    def __init__(self, learning: NestedLearningEngine) -> None:
        self.learning = learning

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        rec_id = str(args["record_id"])
        ok = self.learning.rollback_playbook(rec_id, reason=str(args.get("reason", "tool_rollback")))
        if not ok:
            return ToolResult(self.spec.name, False, "", error=f"Record not found: {rec_id}")
        return ToolResult(
            self.spec.name,
            True,
            f"Rolled back playbook {rec_id} ({PlaybookStatus.ROLLED_BACK.value}).",
        )
