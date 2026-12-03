"""Lean, live Adaptive Flock router: hard eligibility filters + decayed UCB outcome bandit."""

from __future__ import annotations

import math
from datetime import UTC, datetime

from ..config import FlockConfig, ModelSpec
from ..state import StateStore
from .models import (
    CandidateScore,
    FlockRole,
    RejectedCandidate,
    RouteDecision,
    TaskContract,
    TaskFamily,
    TaskRisk,
)


def classify_task(
    objective: str,
    *,
    role: FlockRole = FlockRole.EXECUTOR,
    local_only: bool = False,
    max_cost_usd: float = 1.0,
    exclude_families: tuple[str, ...] = (),
) -> TaskContract:
    """Classify an engineering objective into a typed TaskContract."""
    low = objective.lower()
    if any(w in low for w in ("fix", "bug", "broken", "fail", "crash", "error", "regression", "patch")):
        family = TaskFamily.BUGFIX
    elif any(w in low for w in ("refactor", "clean", "extract", "simplify", "rename")):
        family = TaskFamily.REFACTOR
    elif any(w in low for w in ("review", "audit", "inspect", "check")):
        family = TaskFamily.REVIEW
    elif any(w in low for w in ("test", "coverage", "benchmark")):
        family = TaskFamily.TEST
    elif any(w in low for w in ("add", "implement", "build", "create", "feature")):
        family = TaskFamily.FEATURE
    else:
        family = TaskFamily.QUESTION

    if any(w in low for w in ("security", "auth", "migration", "delete", "deploy", "production", "policy")):
        risk = TaskRisk.HIGH
    elif family in {TaskFamily.QUESTION, TaskFamily.REVIEW}:
        risk = TaskRisk.LOW
    else:
        risk = TaskRisk.MEDIUM

    return TaskContract(
        objective=objective,
        role=role,
        task_family=family,
        risk=risk,
        requires_tools=(role == FlockRole.EXECUTOR),
        min_context_tokens=16_000 if family in {TaskFamily.REFACTOR, TaskFamily.FEATURE} else 8_000,
        local_only=local_only,
        max_cost_usd=max_cost_usd,
        exclude_families=exclude_families,
    )


class AdaptiveFlockRouter:
    """Governed multi-model router: hard constraints first, empirical outcome bandit second."""

    def __init__(
        self,
        models: tuple[ModelSpec, ...],
        state: StateStore,
        config: FlockConfig,
        *,
        default_model_id: str | None = None,
    ) -> None:
        if not models:
            raise ValueError("AdaptiveFlockRouter requires at least one configured ModelSpec")
        self.models = models
        self.state = state
        self.config = config
        self.default_model_id = default_model_id or models[0].id

    def route(self, contract: TaskContract) -> RouteDecision:
        """Select a model target without ever relaxing hard eligibility constraints."""
        eligible, rejected = self._filter_eligible(contract)

        # If reviewer diversity excluded the only available family, relax ONLY the family exclusion
        # explicitly and record that transparency note instead of crashing single-model setups.
        relaxed_diversity = False
        if not eligible and contract.exclude_families:
            relaxed_contract = TaskContract(
                objective=contract.objective,
                role=contract.role,
                task_family=contract.task_family,
                risk=contract.risk,
                requires_tools=contract.requires_tools,
                requires_structured=contract.requires_structured,
                min_context_tokens=contract.min_context_tokens,
                local_only=contract.local_only,
                max_cost_usd=contract.max_cost_usd,
                exclude_families=(),
            )
            eligible, rejected = self._filter_eligible(relaxed_contract)
            relaxed_diversity = bool(eligible)

        if not eligible:
            raise RuntimeError(
                "No eligible model target satisfies task contract constraints: "
                + "; ".join(f"{r.model_id}: {','.join(r.reasons)}" for r in rejected)
            )

        static_pick = self._static_select(eligible, contract)

        if self.config.mode == "off":
            return RouteDecision(
                contract=contract,
                mode="off",
                selected=static_pick,
                static_pick=static_pick,
                learned_pick=None,
                rejected=tuple(rejected),
                reason="Adaptive Flock mode=off; using deterministic static pick.",
            )

        scores = self._score_candidates(eligible, contract)
        learned_by_id = {m.id: m for m in eligible}
        learned_pick = learned_by_id[scores[0].model_id]

        # High-risk tasks stay deterministic unless caller explicitly relies on eligible scores
        if self.config.mode == "shadow":
            selected = static_pick
            reason = f"Shadow mode: executing static={static_pick.id}, recorded counterfactual learned={learned_pick.id}."
        elif contract.risk == TaskRisk.HIGH:
            selected = static_pick
            reason = f"High-risk contract kept on deterministic pick={static_pick.id} (counterfactual={learned_pick.id})."
        else:
            selected = learned_pick
            div_note = " (single-family fallback)" if relaxed_diversity else ""
            reason = f"Adaptive pick={selected.id} (score={scores[0].score:.3f}, empirical={scores[0].empirical_success:.2f}){div_note}."

        return RouteDecision(
            contract=contract,
            mode=self.config.mode,
            selected=selected,
            static_pick=static_pick,
            learned_pick=learned_pick,
            scores=tuple(scores),
            rejected=tuple(rejected),
            reason=reason,
        )

    def route_mission_roles(
        self,
        objective: str,
        *,
        local_only: bool | None = None,
    ) -> dict[FlockRole, RouteDecision]:
        """Route Planner, Executor, and an Independent Reviewer in one governed pass."""
        eff_local = self.config.local_only if local_only is None else local_only
        planner_dec = self.route(
            classify_task(
                objective,
                role=FlockRole.PLANNER,
                local_only=eff_local,
                max_cost_usd=self.config.max_task_cost_usd,
            )
        )
        executor_dec = self.route(
            classify_task(
                objective,
                role=FlockRole.EXECUTOR,
                local_only=eff_local,
                max_cost_usd=self.config.max_task_cost_usd,
            )
        )
        excluded = (
            (executor_dec.selected.resolved_family(),)
            if self.config.require_independent_reviewer
            else ()
        )
        reviewer_dec = self.route(
            classify_task(
                objective,
                role=FlockRole.REVIEWER,
                local_only=eff_local,
                max_cost_usd=self.config.max_task_cost_usd,
                exclude_families=excluded,
            )
        )
        return {
            FlockRole.PLANNER: planner_dec,
            FlockRole.EXECUTOR: executor_dec,
            FlockRole.REVIEWER: reviewer_dec,
        }

    def _filter_eligible(
        self, contract: TaskContract
    ) -> tuple[list[ModelSpec], list[RejectedCandidate]]:
        eligible: list[ModelSpec] = []
        rejected: list[RejectedCandidate] = []
        excluded_fams = {f.lower() for f in contract.exclude_families}
        for model in self.models:
            reasons: list[str] = []
            if (contract.local_only or self.config.local_only) and not model.local:
                reasons.append("non_local_rejected")
            if contract.requires_tools and not model.supports_tools:
                reasons.append("tools_unsupported")
            if contract.requires_structured and not model.supports_structured:
                reasons.append("structured_output_unsupported")
            if model.context_window < contract.min_context_tokens:
                reasons.append(f"context_too_small:{model.context_window}<{contract.min_context_tokens}")
            if contract.role.value not in model.roles:
                reasons.append(f"role_excluded:{contract.role.value}")
            est_cost = model.estimated_cost(4_000, 1_500)
            if est_cost > contract.max_cost_usd:
                reasons.append(f"cost_exceeds_budget:{est_cost:.4f}>{contract.max_cost_usd:.4f}")
            if excluded_fams and model.resolved_family() in excluded_fams:
                reasons.append(f"reviewer_same_family:{model.resolved_family()}")

            if reasons:
                rejected.append(RejectedCandidate(model_id=model.id, reasons=tuple(reasons)))
            else:
                eligible.append(model)
        return eligible, rejected

    def _static_select(self, eligible: list[ModelSpec], contract: TaskContract) -> ModelSpec:
        if contract.role == FlockRole.CHAT:
            for m in eligible:
                if m.id == self.default_model_id:
                    return m
        # Deterministic quality-first tie-broken by lower cost
        return max(eligible, key=lambda m: (m.quality_prior, -m.estimated_cost(4_000, 1_500), m.id))

    def _score_candidates(
        self, eligible: list[ModelSpec], contract: TaskContract
    ) -> list[CandidateScore]:
        outcomes = self.state.list_route_outcomes(
            role=contract.role.value,
            task_family=contract.task_family.value,
            limit=400,
        )
        now = datetime.now(UTC)
        half_life = max(1.0, self.config.decay_half_life_days)
        lam = math.log(2.0) / half_life

        weighted_wins: dict[str, float] = {}
        weighted_total: dict[str, float] = {}
        for row in outcomes:
            mid = str(row["model_id"])
            age_days = max(0.0, (now - _parse_iso(str(row["created_at"]))).total_seconds() / 86400.0)
            decay = math.exp(-lam * age_days)
            reward = 1.0 if (row["success"] and row["validated"]) else (0.65 if row["success"] else 0.0)
            weighted_wins[mid] = weighted_wins.get(mid, 0.0) + decay * reward
            weighted_total[mid] = weighted_total.get(mid, 0.0) + decay

        total_n = sum(weighted_total.values()) + len(eligible)
        prior_strength = 2.0
        scored: list[CandidateScore] = []
        for model in eligible:
            n = weighted_total.get(model.id, 0.0)
            wins = weighted_wins.get(model.id, 0.0)
            # Empirical Bayes posterior: blends quality_prior with decayed real outcomes
            posterior = (prior_strength * model.quality_prior + wins) / (prior_strength + n)
            ucb = self.config.exploration_weight * math.sqrt(math.log(total_n + 1.0) / (n + 1.0))
            est_cost = model.estimated_cost(4_000, 1_500)
            cost_penalty = min(0.25, est_cost * 1.5)
            final = posterior + ucb - cost_penalty
            scored.append(
                CandidateScore(
                    model_id=model.id,
                    score=round(final, 4),
                    empirical_success=round(posterior, 4),
                    sample_weight=round(n, 3),
                    estimated_cost_usd=round(est_cost, 5),
                    exploration_bonus=round(ucb, 4),
                )
            )
        scored.sort(key=lambda s: (s.score, s.empirical_success, -s.estimated_cost_usd), reverse=True)
        return scored


def _parse_iso(val: str) -> datetime:
    dt = datetime.fromisoformat(val)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
