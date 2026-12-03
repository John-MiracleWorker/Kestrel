"""Phase 2 & 3 tests: Adaptive Flock router, RepoMap, WorktreeSandbox, and ToolRegistry approvals."""

from __future__ import annotations

import subprocess
from pathlib import Path

from kestrel.config import FlockConfig, ModelSpec
from kestrel.flock import AdaptiveFlockRouter, FlockRole, TaskContract, TaskFamily, TaskRisk
from kestrel.memory import MemoryStore, NestedLearningEngine
from kestrel.repo import RepoMap
from kestrel.state import StateStore, canonical_args_hash
from kestrel.tools import ToolContext, WorktreeSandbox, build_default_registry


def _sample_flock_models() -> tuple[ModelSpec, ...]:
    return (
        ModelSpec(
            id="planner-cloud",
            provider="openai",
            model="gpt-4.1",
            local=False,
            supports_tools=True,
            context_window=128_000,
            cost_per_1k_input=0.002,
            cost_per_1k_output=0.008,
            quality_prior=0.88,
            family="gpt",
        ),
        ModelSpec(
            id="coder-local",
            provider="openai_compat",
            model="qwen2.5-coder:14b",
            base_url="http://127.0.0.1:11434/v1",
            local=True,
            supports_tools=True,
            context_window=32_000,
            cost_per_1k_input=0.0,
            cost_per_1k_output=0.0,
            quality_prior=0.78,
            family="qwen",
        ),
        ModelSpec(
            id="reviewer-claude",
            provider="anthropic",
            model="claude-sonnet-4",
            local=False,
            supports_tools=True,
            context_window=200_000,
            cost_per_1k_input=0.003,
            cost_per_1k_output=0.015,
            quality_prior=0.90,
            family="claude",
        ),
        ModelSpec(
            id="tiny-no-tools",
            provider="openai_compat",
            model="tiny-llama:3b",
            local=True,
            supports_tools=False,
            context_window=4_096,
            quality_prior=0.40,
            family="llama",
        ),
    )


def test_adaptive_flock_hard_filters_reviewer_diversity_and_bandit_learning(tmp_path: Path) -> None:
    state = StateStore(tmp_path / "state.db")
    try:
        router = AdaptiveFlockRouter(
            _sample_flock_models(),
            state,
            FlockConfig(mode="adaptive", require_independent_reviewer=True, exploration_weight=0.0),
        )
        # 1. Hard filters reject tiny-no-tools for executor
        roles = router.route_mission_roles("Fix failing unit test in parser")
        exec_dec = roles[FlockRole.EXECUTOR]
        rev_dec = roles[FlockRole.REVIEWER]
        rejected_ids = {r.model_id: r.reasons for r in exec_dec.rejected}
        assert "tiny-no-tools" in rejected_ids
        assert "tools_unsupported" in rejected_ids["tiny-no-tools"]
        # 2. Reviewer MUST come from an independent model family!
        assert rev_dec.selected.resolved_family() != exec_dec.selected.resolved_family()

        # 3. Local-only privacy filter strictly rejects all cloud models
        local_dec = router.route(
            TaskContract(
                objective="Inspect private secrets repo",
                role=FlockRole.EXECUTOR,
                task_family=TaskFamily.BUGFIX,
                local_only=True,
                requires_tools=True,
            )
        )
        assert local_dec.selected.id == "coder-local"
        assert all(m.local for m in (local_dec.selected,))

        # 4. Bandit adapts from real validated outcomes: after coder-local wins repeatedly on bugfix
        # while reviewer-claude fails, coder-local takes over bugfix execution!
        for i in range(6):
            state.record_route_outcome(
                run_id=f"r_ok_{i}",
                project_id=None,
                role="executor",
                task_family="bugfix",
                risk="medium",
                model_id="coder-local",
                provider="openai_compat",
                family="qwen",
                success=True,
                validated=True,
                cost_usd=0.0,
            )
            state.record_route_outcome(
                run_id=f"r_bad_{i}",
                project_id=None,
                role="executor",
                task_family="bugfix",
                risk="medium",
                model_id="reviewer-claude",
                provider="anthropic",
                family="claude",
                success=False,
                validated=False,
                cost_usd=0.04,
            )
            state.record_route_outcome(
                run_id=f"r_bad_gpt_{i}",
                project_id=None,
                role="executor",
                task_family="bugfix",
                risk="medium",
                model_id="planner-cloud",
                provider="openai",
                family="gpt",
                success=False,
                validated=False,
                cost_usd=0.02,
            )
        adapted = router.route(
            TaskContract(
                objective="Fix another parser bug",
                role=FlockRole.EXECUTOR,
                task_family=TaskFamily.BUGFIX,
                risk=TaskRisk.MEDIUM,
                requires_tools=True,
            )
        )
        assert adapted.selected.id == "coder-local"
    finally:
        state.close()


def test_repo_map_ast_caching_and_test_discovery(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "math_ops.py").write_text(
        "class Calculator:\n    def add(self, a: int, b: int) -> int:\n        return a + b\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_math_ops.py").write_text(
        "from src.math_ops import Calculator\n\ndef test_add():\n    assert Calculator().add(1, 2) == 3\n",
        encoding="utf-8",
    )

    rmap = RepoMap(tmp_path, cache_db=tmp_path / "cache.db")
    try:
        syms = rmap.find_symbol("Calculator.add")
        assert len(syms) == 1
        assert syms[0].path == "src/math_ops.py"
        assert syms[0].line == 2
        assert rmap.tests_for("src/math_ops.py") == ["tests/test_math_ops.py"]
        refs = rmap.find_references("Calculator")
        assert len(refs) >= 2
        outline = rmap.render_prompt_map()
        assert "Calculator" in outline
    finally:
        rmap.close()


def test_worktree_sandbox_and_exact_call_approval_boundary(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@kestrel.local"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Kestrel Dev"], cwd=repo, check=True)
    (repo / "app.py").write_text("def greet() -> str:\n    return 'old'\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    mem = MemoryStore(tmp_path / "memory.db")
    state = StateStore(tmp_path / "state.db")
    reg = build_default_registry(memory=mem, learning=NestedLearningEngine(mem), state=state)
    wt = WorktreeSandbox(repo, run_id="run_test_wt")
    try:
        # 1. Without worktree / approval, direct file.write is blocked and creates exact-call approval
        base_ctx = ToolContext(workspace=repo, run_id="run_1", allow_writes_without_prompt=False)
        blocked = reg.execute("file.write", {"path": "app.py", "content": "hacked"}, base_ctx)
        assert not blocked.ok
        assert blocked.error == "approval_required"
        assert blocked.approval_id is not None

        # 2. Modifying args invalidates the exact-call approval hash!
        good_args = {"path": "app.py", "content": "def greet() -> str:\n    return 'approved'\n"}
        good_hash = canonical_args_hash("file.write", good_args)
        tampered = reg.execute(
            "file.write",
            {"path": "app.py", "content": "tampered"},
            base_ctx,
            approved_hashes=frozenset({good_hash}),
        )
        assert not tampered.ok and tampered.error == "approval_required"

        # 3. Inside isolated git worktree, edits don't touch base repo until explicitly applied!
        wt_path = wt.create()
        wt_ctx = ToolContext(workspace=wt_path, run_id="run_test_wt", allow_writes_without_prompt=True)
        patched = reg.execute(
            "file.patch",
            {"path": "app.py", "old_text": "return 'old'", "new_text": "return 'fixed'"},
            wt_ctx,
        )
        assert patched.ok
        assert "old" in (repo / "app.py").read_text(encoding="utf-8")  # base repo untouched!
        assert "return 'fixed'" in wt.diff()

        # Apply approved patch cleanly to base repo
        assert wt.apply_patch_to_base()
        assert "fixed" in (repo / "app.py").read_text(encoding="utf-8")

        # 4. Path traversal is strictly rejected
        escape = reg.execute("file.read", {"path": "../memory.db"}, wt_ctx)
        assert not escape.ok and "escapes workspace" in (escape.error or "")

        # 5. Policy risk always requires approval even in trust_all mode
        reg.approval_mode = "trust_all"
        pol_blocked = reg.execute("memory.rollback", {"record_id": "mem_x"}, wt_ctx)
        assert not pol_blocked.ok and pol_blocked.error == "approval_required"
    finally:
        wt.cleanup()
        mem.close()
        state.close()
