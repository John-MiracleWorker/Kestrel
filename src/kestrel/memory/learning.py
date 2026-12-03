"""Nested Learning promotion engine, unified Playbooks, auto-rollback, and SKILL.md interop."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from typing import Literal

from .models import (
    DEFAULT_LAYER_POLICIES,
    EvidenceRef,
    LayerPolicy,
    MemoryKind,
    MemoryLayer,
    MemoryRecord,
    PlaybookStatus,
    PlaybookTrigger,
)
from .store import MemoryStore

OutcomeKind = Literal["helpful", "harmful", "neutral"]


@dataclass(frozen=True)
class ValidationEvidence:
    """Objective runtime evidence supporting memory promotion."""

    tests_passed: bool = False
    lint_passed: bool = False
    review_approved: bool = False
    user_accepted: bool = False
    human_explicit: bool = False
    approved_policy_write: bool = False
    repeat_count: int = 1
    refs: tuple[EvidenceRef, ...] = ()

    @property
    def score(self) -> float:
        """Applicable-evidence validation score (fixes v0.5's broken /4 denominator)."""
        if self.human_explicit:
            return 1.0
        base = 0.30
        if self.tests_passed:
            base = max(base, 0.72)
        if self.lint_passed and self.review_approved:
            base = max(base, 0.82)
        elif self.lint_passed or self.review_approved:
            base = max(base, 0.62)

        bonus = 0.0
        if self.tests_passed and self.lint_passed:
            bonus += 0.10
        if self.tests_passed and self.review_approved:
            bonus += 0.12
        if self.user_accepted and (self.tests_passed or self.lint_passed or self.review_approved):
            bonus += 0.13
        elif self.user_accepted:
            base = max(base, 0.76)
        if self.repeat_count >= 2 and base >= 0.60:
            bonus += min(0.08, 0.04 * (self.repeat_count - 1))
        return round(min(1.0, base + bonus), 4)


@dataclass(frozen=True)
class PromotionDecision:
    accepted: bool
    target_layer: MemoryLayer | None
    promotion_status: str
    score: float
    reason: str
    record_id: str | None = None
    conflicts: tuple[str, ...] = ()
    superseded: tuple[str, ...] = ()


@dataclass(frozen=True)
class LearningProposal:
    title: str
    content: str
    kind: MemoryKind
    target_layer: MemoryLayer
    evidence: ValidationEvidence
    project_id: str | None = None
    importance: float = 0.7
    tags: dict[str, str] = field(default_factory=dict)
    trigger: PlaybookTrigger | None = None
    supersede_ids: tuple[str, ...] = ()


class NestedLearningEngine:
    """Conservative, evidence-backed promotion and reversible Playbook governance."""

    def __init__(
        self,
        store: MemoryStore,
        *,
        policies: dict[MemoryLayer, LayerPolicy] | None = None,
        auto_demote_failures: int = 2,
    ) -> None:
        self.store = store
        self.policies = policies or DEFAULT_LAYER_POLICIES
        self.auto_demote_failures = max(1, auto_demote_failures)

    def promote(self, proposal: LearningProposal) -> PromotionDecision:
        """Evaluate evidence gates and persist into the appropriate memory tier."""
        target = proposal.target_layer
        policy = self.policies[target]
        score = proposal.evidence.score

        # Hard invariant: Policy memory NEVER writes from ordinary events or single runs.
        if target == MemoryLayer.POLICY:
            if not (proposal.evidence.human_explicit and proposal.evidence.approved_policy_write):
                return PromotionDecision(
                    accepted=False,
                    target_layer=None,
                    promotion_status="rejected",
                    score=score,
                    reason="Policy writes require explicit human instruction and interactive approval.",
                )

        if target in {MemoryLayer.SEMANTIC, MemoryLayer.PROCEDURAL, MemoryLayer.SELF}:
            if not proposal.evidence.refs and not proposal.evidence.human_explicit:
                return PromotionDecision(
                    accepted=False,
                    target_layer=None,
                    promotion_status="rejected",
                    score=score,
                    reason=f"{target.value} promotion requires primary evidence references or explicit user confirmation.",
                )

        provisional_floor = max(0.0, policy.promotion_threshold - 0.10)
        if score >= policy.promotion_threshold and proposal.evidence.repeat_count >= policy.min_repeats:
            status = "confirmed"
            confidence = max(policy.min_write_confidence, min(0.98, score))
            expires_at = None
        elif score >= provisional_floor and target in {MemoryLayer.SEMANTIC, MemoryLayer.PROCEDURAL}:
            status = "provisional"
            confidence = max(policy.min_write_confidence, score * 0.9)
            expires_at = datetime.now(UTC) + timedelta(days=max(policy.retention_days // 2, 14))
        else:
            return PromotionDecision(
                accepted=False,
                target_layer=None,
                promotion_status="rejected",
                score=score,
                reason=(
                    f"Validation score {score:.2f} below {target.value} gate "
                    f"({policy.promotion_threshold:.2f})."
                ),
            )

        playbook_status: PlaybookStatus | None = None
        if target in {MemoryLayer.PROCEDURAL, MemoryLayer.POLICY} or proposal.trigger is not None:
            playbook_status = PlaybookStatus.ACTIVE if status == "confirmed" else PlaybookStatus.STAGED

        record = MemoryRecord(
            title=proposal.title,
            content=proposal.content,
            layer=target,
            kind=proposal.kind,
            project_id=None if target in {MemoryLayer.SELF, MemoryLayer.POLICY} else proposal.project_id,
            confidence=confidence,
            importance=proposal.importance,
            promotion_status=status,
            evidence=list(proposal.evidence.refs),
            tags=dict(proposal.tags),
            metadata={
                "validation_score": score,
                "tests_passed": proposal.evidence.tests_passed,
                "lint_passed": proposal.evidence.lint_passed,
                "review_approved": proposal.evidence.review_approved,
                "user_accepted": proposal.evidence.user_accepted,
                "human_explicit": proposal.evidence.human_explicit,
                "repeat_count": proposal.evidence.repeat_count,
            },
            trigger=proposal.trigger,
            playbook_status=playbook_status,
            expires_at=expires_at,
        )

        # Detect conflicts or explicit supersession in stable layers
        superseded: list[str] = list(proposal.supersede_ids)
        conflicts: list[str] = []
        if target in {MemoryLayer.SEMANTIC, MemoryLayer.PROCEDURAL, MemoryLayer.SELF}:
            existing_rows = self.store.list_records(
                layer=target, project_id=record.project_id, include_inactive=False, limit=200
            )
            for existing in existing_rows:
                if existing.id in superseded:
                    continue
                if _is_same_topic(existing, record):
                    if proposal.evidence.human_explicit or proposal.kind == MemoryKind.CORRECTION:
                        superseded.append(existing.id)
                    elif _has_opposite_polarity(existing.content, record.content):
                        conflicts.append(existing.id)
                    elif _text_similarity(existing.content, record.content) >= 0.85:
                        # Upgrade provisional -> confirmed in place instead of duplicating
                        if existing.promotion_status == "provisional" and status == "confirmed":
                            superseded.append(existing.id)
                        else:
                            return PromotionDecision(
                                accepted=True,
                                target_layer=target,
                                promotion_status="deduplicated",
                                score=score,
                                reason="Equivalent validated record already exists.",
                                record_id=existing.id,
                            )

        record_id = self.store.put(record)
        for old_id in superseded:
            self.store.tombstone(old_id, reason="superseded_by_validated_update", superseded_by=record_id)
        for conflict_id in conflicts:
            self.store.add_edge(record_id, conflict_id, "conflicts_with", "opposite polarity on same topic")

        return PromotionDecision(
            accepted=True,
            target_layer=target,
            promotion_status=status,
            score=score,
            reason=f"Promoted to {target.value} ({status}, score={score:.2f}).",
            record_id=record_id,
            conflicts=tuple(conflicts),
            superseded=tuple(superseded),
        )

    def record_playbook_outcome(
        self,
        record_id: str,
        outcome: OutcomeKind,
        *,
        run_id: str | None = None,
        notes: str = "",
    ) -> PlaybookStatus | None:
        """Track whether an activated Playbook helped or hurt; auto-demote on regressions."""
        record = self.store.get(record_id, include_inactive=True)
        if record is None:
            return None
        self.store.log_activation(record_id, reasons=(), run_id=run_id, outcome=outcome, notes=notes)

        if outcome == "helpful":
            record.helpful_count += 1
            record.consecutive_failures = 0
            if record.playbook_status == PlaybookStatus.STAGED:
                record.playbook_status = PlaybookStatus.ACTIVE
        elif outcome == "harmful":
            record.harmful_count += 1
            record.consecutive_failures += 1
            if (
                record.consecutive_failures >= self.auto_demote_failures
                or record.harmful_count > record.helpful_count + 1
            ):
                record.playbook_status = PlaybookStatus.DEMOTED
                record.active = False

        record.updated_at = datetime.now(UTC)
        self.store.put(record, embed=False)
        return record.playbook_status

    def rollback_playbook(self, record_id: str, *, reason: str = "operator_rollback") -> bool:
        """Disable a Playbook immediately while keeping complete activation audit history."""
        self.store.log_activation(record_id, reasons=("rollback",), outcome="harmful", notes=reason)
        return self.store.tombstone(
            record_id,
            reason=reason,
            playbook_status=PlaybookStatus.ROLLED_BACK,
        )

    def export_playbook_skill_md(self, record_id: str, output_dir: Path | None = None) -> str:
        """Export a procedural Playbook to Hermes/Claude-compatible SKILL.md format."""
        record = self.store.get(record_id, include_inactive=True)
        if record is None:
            raise ValueError(f"Record not found: {record_id}")
        slug = re.sub(r"[^a-z0-9-]+", "-", record.title.lower()).strip("-") or record.id
        trigger_lines = []
        if record.trigger:
            if record.trigger.query_patterns:
                trigger_lines.append(f"  query_patterns: {list(record.trigger.query_patterns)}")
            if record.trigger.path_globs:
                trigger_lines.append(f"  path_globs: {list(record.trigger.path_globs)}")
            if record.trigger.error_patterns:
                trigger_lines.append(f"  error_patterns: {list(record.trigger.error_patterns)}")
            if record.trigger.tool_names:
                trigger_lines.append(f"  tool_names: {list(record.trigger.tool_names)}")
        triggers_yaml = "\ntriggers:\n" + "\n".join(trigger_lines) if trigger_lines else ""
        md = (
            f"---\n"
            f"name: {slug}\n"
            f"description: {record.title}\n"
            f"kestrel_record_id: {record.id}\n"
            f"layer: {record.layer.value}\n"
            f"status: {record.playbook_status.value if record.playbook_status else 'active'}\n"
            f"helpful_count: {record.helpful_count}\n"
            f"harmful_count: {record.harmful_count}"
            f"{triggers_yaml}\n"
            f"---\n\n"
            f"# {record.title}\n\n"
            f"{record.content}\n"
        )
        if output_dir is not None:
            skill_dir = output_dir / slug
            skill_dir.mkdir(parents=True, exist_ok=True)
            (skill_dir / "SKILL.md").write_text(md, encoding="utf-8")
        return md

    def import_skill_md(self, path: Path, *, project_id: str | None = None) -> str:
        """Safely import an external SKILL.md as a STAGED procedural draft (never policy)."""
        raw = path.read_text(encoding="utf-8")
        title = path.parent.name if path.name == "SKILL.md" else path.stem
        body = raw
        if raw.startswith("---\n"):
            parts = raw.split("---\n", 2)
            if len(parts) == 3:
                front, body = parts[1], parts[2].strip()
                for line in front.splitlines():
                    if line.lower().startswith("description:"):
                        title = line.split(":", 1)[1].strip() or title
        record = MemoryRecord(
            title=title,
            content=body.strip() or raw.strip(),
            layer=MemoryLayer.PROCEDURAL,
            kind=MemoryKind.PLAYBOOK,
            project_id=project_id,
            confidence=0.60,
            importance=0.65,
            active=True,
            promotion_status="provisional",
            playbook_status=PlaybookStatus.STAGED,
            evidence=[EvidenceRef(source="skill_import", locator=str(path))],
            tags={"imported": "skill_md"},
        )
        return self.store.put(record)

    def import_markdown_dir(self, directory: Path, *, project_id: str | None = None) -> list[str]:
        """Safely import Markdown notes (e.g. OpenClaw/Obsidian) as untrusted episodic records."""
        root = Path(directory).expanduser().resolve()
        if not root.is_dir():
            raise ValueError(f"Not a directory: {directory}")
        imported_ids: list[str] = []
        for md_file in sorted(root.rglob("*.md")):
            text = md_file.read_text(encoding="utf-8", errors="replace").strip()
            if not text:
                continue
            first_line = next((ln.lstrip("# ").strip() for ln in text.splitlines() if ln.strip()), md_file.stem)
            rec_id = self.store.put(
                MemoryRecord(
                    title=first_line[:120] or md_file.stem,
                    content=text[:12_000],
                    layer=MemoryLayer.EPISODIC,
                    kind=MemoryKind.EVENT,
                    project_id=project_id,
                    confidence=0.55,
                    importance=0.55,
                    promotion_status="imported_untrusted",
                    evidence=[EvidenceRef(source="markdown_import", locator=str(md_file.relative_to(root)))],
                    tags={"imported": "markdown"},
                )
            )
            imported_ids.append(rec_id)
        return imported_ids

    def add_policy_rule(self, *, title: str, rule: str, approved_by_user: bool) -> PromotionDecision:
        """Create a Policy-tier constraint strictly requiring explicit human approval."""
        return self.promote(
            LearningProposal(
                title=title,
                content=rule,
                kind=MemoryKind.POLICY,
                target_layer=MemoryLayer.POLICY,
                importance=0.95,
                evidence=ValidationEvidence(
                    human_explicit=True,
                    approved_policy_write=approved_by_user,
                    refs=(EvidenceRef(source="operator_policy", locator="cli_or_ui"),),
                ),
            )
        )


def _normalize_key(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9_]+", text.lower()))[:80]


def _is_same_topic(left: MemoryRecord, right: MemoryRecord) -> bool:
    if _normalize_key(left.title) == _normalize_key(right.title):
        return True
    l_toks = set(re.findall(r"[a-z0-9_]{3,}", left.title.lower()))
    r_toks = set(re.findall(r"[a-z0-9_]{3,}", right.title.lower()))
    if not l_toks or not r_toks:
        return False
    return (len(l_toks & r_toks) / min(len(l_toks), len(r_toks))) >= 0.75


def _has_opposite_polarity(left: str, right: str) -> bool:
    neg = (" not ", " never ", " avoid ", " do not ", " don't ", " disable ", " false ", " no longer ")
    l_neg = any(m in f" {left.lower()} " for m in neg)
    r_neg = any(m in f" {right.lower()} " for m in neg)
    return l_neg != r_neg


def _text_similarity(left: str, right: str) -> float:
    return SequenceMatcher(None, _normalize_key(left), _normalize_key(right)).ratio()
