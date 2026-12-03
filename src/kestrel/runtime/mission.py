"""Governed Engineering Mission Runner: Plan -> Worktree -> Execute -> Test -> Independent Review -> Apply -> Learn."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from ..flock import FlockRole
from ..llm import ChatMessage, LLMResponse
from ..memory import (
    CompiledContext,
    EvidenceRef,
    LearningProposal,
    MemoryKind,
    MemoryLayer,
    MemoryRecord,
    PlaybookTrigger,
    PromotionDecision,
    ValidationEvidence,
)
from ..repo import RepoMap
from ..security import redact_text, wrap_untrusted_evidence
from ..state import canonical_args_hash
from ..tools import ApprovalCallback, ToolContext, WorktreeSandbox, is_git_repo

if TYPE_CHECKING:
    from .agent import KestrelAgent

EventCallback = Callable[[str, dict[str, Any]], None]


@dataclass(frozen=True)
class MissionOutcome:
    run_id: str
    objective: str
    status: str  # completed | review_rejected | validation_failed | error
    plan: str
    diff: str
    validation_passed: bool
    validation_output: str
    review_verdict: str
    review_notes: str
    applied_to_repo: bool
    routes: dict[str, dict[str, Any]]
    tool_calls_count: int
    context: CompiledContext
    promoted: tuple[PromotionDecision, ...] = field(default_factory=tuple)
    cost_usd: float = 0.0


def run_governed_mission(
    agent: KestrelAgent,
    objective: str,
    *,
    test_command: str | None = None,
    apply_on_approve: bool = False,
    approval_callback: ApprovalCallback | None = None,
    local_only: bool | None = None,
    session_id: str | None = None,
    playbook_proposal: LearningProposal | None = None,
    on_event: EventCallback | None = None,
) -> MissionOutcome:
    """Execute a bounded engineering mission in an isolated git worktree with independent review."""
    clean_obj = redact_text(objective).strip()
    sid = session_id or f"mission_{uuid4().hex[:10]}"
    roles = agent.router.route_mission_roles(clean_obj, local_only=local_only)
    planner_dec, executor_dec, reviewer_dec = (
        roles[FlockRole.PLANNER],
        roles[FlockRole.EXECUTOR],
        roles[FlockRole.REVIEWER],
    )

    run = agent.state.create_run(
        objective=clean_obj,
        session_id=sid,
        project_id=agent.project_id,
        mode="mission",
        model_id=executor_dec.selected.id,
    )

    def emit(kind: str, payload: dict[str, Any]) -> None:
        agent.state.append_event(run.run_id, kind, payload)
        if on_event is not None:
            on_event(kind, payload)

    routes_summary = {
        role.value: {
            "selected": dec.selected.id,
            "family": dec.selected.resolved_family(),
            "mode": dec.mode,
            "reason": dec.reason,
            "rejected": [{"model_id": r.model_id, "reasons": list(r.reasons)} for r in dec.rejected],
        }
        for role, dec in roles.items()
    }
    emit("flock_routed", routes_summary)

    rmap = RepoMap(agent.config.workspace)
    repo_outline = rmap.render_prompt_map(max_chars=3_000)
    file_paths = tuple(fi.path for fi in rmap.scan(max_files=200))
    ctx = agent.packer.compile(
        objective=clean_obj,
        project_id=agent.project_id,
        paths=file_paths,
        task_family=executor_dec.contract.task_family.value,
        run_id=run.run_id,
    )
    emit(
        "context_compiled",
        {
            "hits": len(ctx.hits),
            "playbooks": [p.record.id for p in ctx.matched_playbooks],
            "estimated_tokens": ctx.estimated_tokens,
        },
    )

    total_cost = 0.0
    system_base = agent.assemble_system_prompt(ctx)

    # 1. Planner role
    planner = agent.build_provider(planner_dec.selected)
    plan_resp = planner.generate(
        [
            ChatMessage(role="system", content=system_base + "\n\nROLE: MISSION PLANNER. Produce a concise numbered plan."),
            ChatMessage(role="user", content=f"Objective: {clean_obj}\n\nRepository outline:\n{repo_outline}"),
        ]
    )
    plan_cost = planner_dec.selected.estimated_cost(plan_resp.usage.input_tokens, plan_resp.usage.output_tokens)
    total_cost += plan_cost
    emit("plan_created", {"model": planner_dec.selected.id, "plan": plan_resp.content})

    # 2. Isolate edits inside a clean git worktree
    sandbox: WorktreeSandbox | None = None
    exec_workspace = agent.config.workspace
    use_wt = agent.config.safety.use_git_worktree and is_git_repo(agent.config.workspace)
    if use_wt:
        sandbox = WorktreeSandbox(agent.config.workspace, run_id=run.run_id)
        exec_workspace = sandbox.create()
        agent.state.update_run(run.run_id, worktree_path=str(exec_workspace), worktree_branch=sandbox.branch)
        emit("worktree_created", {"branch": sandbox.branch, "path": str(exec_workspace)})

    tool_calls_count = 0
    validation_passed = False
    validation_output = ""
    review_verdict = "SKIPPED"
    review_notes = ""
    diff_text = ""
    applied = False
    promoted: list[PromotionDecision] = []
    status = "completed"
    patched_files: list[str] = []
    observed_failures: list[str] = []

    try:
        # 3. Executor role inside isolated worktree with changed-strategy retry guard
        executor = agent.build_provider(executor_dec.selected)
        exec_messages: list[ChatMessage] = [
            ChatMessage(
                role="system",
                content=system_base + "\n\nROLE: WORKTREE EXECUTOR. Inspect files, apply minimal patches, and verify tests.",
            ),
            ChatMessage(
                role="user",
                content=f"Objective: {clean_obj}\n\nPlan:\n{plan_resp.content}\n\nRepo map:\n{repo_outline}",
            ),
        ]
        exec_ctx = ToolContext(
            workspace=exec_workspace,
            run_id=run.run_id,
            project_id=agent.project_id,
            allow_writes_without_prompt=use_wt,
            allow_shell=agent.config.safety.allow_shell,
            use_container_sandbox=agent.config.safety.use_container_sandbox,
            container_image=agent.config.safety.container_image,
            command_timeout_seconds=agent.config.safety.command_timeout_seconds,
        )

        exec_cost = 0.0
        failed_call_hashes: dict[str, str] = {}
        for _ in range(agent.config.max_tool_rounds):
            resp: LLMResponse = executor.generate(exec_messages, tools=agent.tools.schemas())
            step_cost = executor_dec.selected.estimated_cost(resp.usage.input_tokens, resp.usage.output_tokens)
            exec_cost += step_cost
            total_cost += step_cost
            if not resp.tool_calls:
                break
            exec_messages.append(ChatMessage(role="assistant", content=resp.content, tool_calls=resp.tool_calls))
            for tc in resp.tool_calls:
                tool_calls_count += 1
                call_sig = canonical_args_hash(tc.name, tc.arguments)
                if call_sig in failed_call_hashes:
                    msg = (
                        f"BLOCKED (changed_strategy_required): Identical call {tc.name} already failed with: "
                        f"{failed_call_hashes[call_sig]}. Inspect primary files or change arguments before retrying."
                    )
                    emit("retry_guard_triggered", {"tool": tc.name})
                    exec_messages.append(ChatMessage(role="tool", content=msg, tool_call_id=tc.id, name=tc.name))
                    continue

                res = agent.tools.execute(
                    tc.name,
                    tc.arguments,
                    exec_ctx,
                    approval_callback=(lambda _n, _a, _r: True) if (use_wt and tc.name == "shell.run") else approval_callback,
                )
                emit("mission_tool", {"tool": tc.name, "ok": res.ok, "error": res.error})
                if res.ok and tc.name in {"file.patch", "file.write"} and tc.arguments.get("path"):
                    patched_files.append(str(tc.arguments["path"]))
                if not res.ok:
                    err_summary = f"{res.error or 'failed'}: {res.output[:220]}"
                    failed_call_hashes[call_sig] = err_summary
                    observed_failures.append(err_summary)
                body = wrap_untrusted_evidence(
                    "untrusted_tool_output",
                    res.output if res.ok else f"ERROR: {res.error}\n{res.output}",
                    attrs={"tool": tc.name},
                )
                exec_messages.append(ChatMessage(role="tool", content=body, tool_call_id=tc.id, name=tc.name))

        diff_text = sandbox.diff() if sandbox is not None else ""

        # 4. Objective Validation (run test_command inside isolated worktree)
        cmd = test_command or agent.project.test_command
        if cmd:
            val_res = agent.tools.execute(
                "shell.run", {"command": cmd}, exec_ctx, approval_callback=(lambda _n, _a, _r: True)
            )
            validation_passed = val_res.ok
            validation_output = val_res.output
            emit("validation_completed", {"command": cmd, "passed": validation_passed, "output": validation_output[:1000]})
        else:
            validation_passed = True

        # 5. Independent Reviewer role (different model family enforced by Adaptive Flock!)
        reviewer = agent.build_provider(reviewer_dec.selected)
        rev_resp = reviewer.generate(
            [
                ChatMessage(
                    role="system",
                    content="ROLE: INDEPENDENT REVIEWER. Inspect the objective, unified diff, and test output. Begin with 'VERDICT: APPROVE' or 'VERDICT: REQUEST_CHANGES'.",
                ),
                ChatMessage(
                    role="user",
                    content=(
                        f"Objective: {clean_obj}\nValidation passed: {validation_passed}\n"
                        f"Validation output:\n{validation_output[:2000]}\n\nDiff:\n{diff_text[:6000]}"
                    ),
                ),
            ]
        )
        rev_cost = reviewer_dec.selected.estimated_cost(rev_resp.usage.input_tokens, rev_resp.usage.output_tokens)
        total_cost += rev_cost
        review_notes = redact_text(rev_resp.content)
        review_verdict = (
            "APPROVE"
            if "VERDICT: APPROVE" in review_notes.upper() and validation_passed
            else "REQUEST_CHANGES"
        )
        emit("independent_review", {"model": reviewer_dec.selected.id, "verdict": review_verdict})

        if not validation_passed:
            status = "validation_failed"
        elif review_verdict != "APPROVE":
            status = "review_rejected"
        else:
            status = "completed"
            if sandbox is not None and diff_text.strip() and apply_on_approve:
                applied = sandbox.apply_patch_to_base()
                emit("patch_applied", {"applied": applied})

        # 6. Record Adaptive Flock empirical outcomes for every role
        for role_enum, dec, r_cost in (
            (FlockRole.PLANNER, planner_dec, plan_cost),
            (FlockRole.EXECUTOR, executor_dec, exec_cost),
            (FlockRole.REVIEWER, reviewer_dec, rev_cost),
        ):
            agent.state.record_route_outcome(
                run_id=run.run_id,
                project_id=agent.project_id,
                role=role_enum.value,
                task_family=dec.contract.task_family.value,
                risk=dec.contract.risk.value,
                model_id=dec.selected.id,
                provider=dec.selected.provider,
                family=dec.selected.resolved_family(),
                success=(status == "completed"),
                validated=validation_passed,
                cost_usd=r_cost,
            )

        # 7. Post-run Consolidation & Automatic Failure-to-Playbook Extraction
        for mp in ctx.matched_playbooks:
            agent.learning.record_playbook_outcome(
                mp.record.id,
                "helpful" if (status == "completed" and validation_passed) else "harmful",
                run_id=run.run_id,
                notes=f"mission status={status}",
            )

        ep_id = agent.memory.put(
            MemoryRecord(
                title=f"Mission ({status}): {clean_obj[:60]}",
                content=(
                    f"Objective: {clean_obj}\nValidation passed: {validation_passed}\n"
                    f"Review: {review_verdict}\nTool calls: {tool_calls_count}\nDiff:\n{diff_text[:400]}"
                ),
                layer=MemoryLayer.EPISODIC,
                kind=MemoryKind.EVENT if validation_passed else MemoryKind.FAILURE,
                project_id=agent.project_id,
                confidence=0.85 if validation_passed else 0.70,
                evidence=[EvidenceRef(source="mission", locator=run.run_id)],
            )
        )
        if agent.config.memory.auto_consolidate and status == "completed" and validation_passed:
            proposal = playbook_proposal or _auto_extract_proposal(
                objective=clean_obj,
                patched_files=patched_files,
                observed_failures=observed_failures,
                diff_text=diff_text,
                test_cmd=cmd or "tests",
                ep_id=ep_id,
                project_id=agent.project_id,
                review_approved=(review_verdict == "APPROVE"),
                user_accepted=applied,
            )
            if proposal is not None:
                dec_p = agent.learning.promote(proposal)
                promoted.append(dec_p)
                emit("memory_promoted", {"accepted": dec_p.accepted, "layer": dec_p.target_layer.value if dec_p.target_layer else None, "record_id": dec_p.record_id})

        agent.state.update_run(
            run.run_id, status=status, patch_diff=diff_text, final_answer=review_notes, add_cost_usd=total_cost
        )
    finally:
        if sandbox is not None:
            sandbox.cleanup(delete_branch=True)

    return MissionOutcome(
        run_id=run.run_id,
        objective=clean_obj,
        status=status,
        plan=plan_resp.content,
        diff=diff_text,
        validation_passed=validation_passed,
        validation_output=validation_output,
        review_verdict=review_verdict,
        review_notes=review_notes,
        applied_to_repo=applied,
        routes=routes_summary,
        tool_calls_count=tool_calls_count,
        context=ctx,
        promoted=tuple(promoted),
        cost_usd=round(total_cost, 6),
    )


def _auto_extract_proposal(
    *,
    objective: str,
    patched_files: list[str],
    observed_failures: list[str],
    diff_text: str,
    test_cmd: str,
    ep_id: str,
    project_id: str,
    review_approved: bool,
    user_accepted: bool,
) -> LearningProposal | None:
    """Automatically extract a triggered Procedural Playbook when a mission recovered from failure, or a Semantic fact otherwise."""
    if not diff_text.strip():
        return None
    ev = ValidationEvidence(
        tests_passed=True,
        review_approved=review_approved,
        user_accepted=user_accepted,
        refs=(EvidenceRef(source="episodic", locator=ep_id),),
    )
    if observed_failures and patched_files:
        unique_dirs = sorted({f"{Path(p).parent.as_posix()}/*" if Path(p).parent.as_posix() != "." else "*" for p in patched_files})
        keywords = tuple(dict.fromkeys(w.lower() for w in re.findall(r"[A-Za-z_]{4,}", objective)[:5]))
        return LearningProposal(
            title=f"Fix playbook: {objective[:65]}",
            content=(
                f"Recovered from earlier failure ({observed_failures[0][:140]}). "
                f"Patched {', '.join(dict.fromkeys(patched_files))} and verified via `{test_cmd}`."
            ),
            kind=MemoryKind.PLAYBOOK,
            target_layer=MemoryLayer.PROCEDURAL,
            project_id=project_id,
            evidence=ev,
            trigger=PlaybookTrigger(path_globs=tuple(unique_dirs[:3]), query_patterns=keywords),
        )
    return LearningProposal(
        title=f"Verified fix: {objective[:65]}",
        content=f"Validated fix for '{objective}' touching {', '.join(dict.fromkeys(patched_files)) or 'workspace'} via `{test_cmd}`.",
        kind=MemoryKind.FACT,
        target_layer=MemoryLayer.SEMANTIC,
        project_id=project_id,
        evidence=ev,
    )
