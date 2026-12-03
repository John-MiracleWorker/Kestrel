"""Reproducible Two-Task Governed Learning + Adaptive Flock + Rollback Flagship Demo."""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from ..config import FlockConfig, KestrelConfig, MemoryConfig, ModelSpec, SafetyConfig
from ..llm import ChatMessage, LLMProvider, LLMResponse, MockLLMProvider, make_tool_call_response
from ..memory import (
    EvidenceRef,
    LearningProposal,
    MemoryKind,
    MemoryLayer,
    PlaybookTrigger,
    ValidationEvidence,
)
from .agent import KestrelAgent


def run_flagship_demo() -> dict[str, Any]:
    """Run an end-to-end deterministic proof of Kestrel v2 with zero API keys required.

    Demonstrates:
    1. Adaptive Flock routing Planner / Local Executor / Independent Reviewer + rejecting ineligible model.
    2. Task 1: Cold-start bugfix in isolated git worktree -> initial failure -> CRLF diagnosis -> patch -> real pytest passes -> Independent Reviewer approves -> Playbook promoted.
    3. Task 2: Related bug in a second file -> ContextPacker deterministically triggers the Playbook -> fixes on FIRST attempt (fewer tool calls!) -> helpful_count increments.
    4. Rollback: Rolls back the Playbook -> verifies inactive on Task 3 while preserving audit history and leaving Policy tier untouched.
    """
    with tempfile.TemporaryDirectory(prefix="kestrel-demo-") as tmp:
        root = Path(tmp)
        repo = root / "sample_repo"
        _init_sample_repo(repo)

        models = (
            ModelSpec(
                id="planner-cloud",
                provider="mock",
                model="gpt-4.1",
                local=False,
                supports_tools=True,
                context_window=128_000,
                cost_per_1k_input=0.002,
                cost_per_1k_output=0.008,
                quality_prior=0.90,
                roles=("planner", "chat"),
                family="gpt",
            ),
            ModelSpec(
                id="coder-local",
                provider="mock",
                model="qwen2.5-coder:14b",
                local=True,
                supports_tools=True,
                context_window=32_000,
                cost_per_1k_input=0.0,
                cost_per_1k_output=0.0,
                quality_prior=0.86,
                roles=("executor", "chat"),
                family="qwen",
            ),
            ModelSpec(
                id="reviewer-claude",
                provider="mock",
                model="claude-sonnet-4",
                local=False,
                supports_tools=True,
                context_window=200_000,
                cost_per_1k_input=0.003,
                cost_per_1k_output=0.015,
                quality_prior=0.91,
                roles=("reviewer", "planner"),
                family="claude",
            ),
            ModelSpec(
                id="tiny-local",
                provider="mock",
                model="tiny-3b",
                local=True,
                supports_tools=False,
                context_window=4_096,
                quality_prior=0.40,
                roles=("executor", "chat"),
                family="llama",
            ),
        )
        cfg = KestrelConfig(
            home_dir=root / ".kestrel",
            workspace=repo,
            memory=MemoryConfig(db_path=root / ".kestrel" / "memory.db", embedder="hash"),
            state_db_path=root / ".kestrel" / "state.db",
            flock=FlockConfig(mode="adaptive", require_independent_reviewer=True, exploration_weight=0.0),
            safety=SafetyConfig(approval_mode="ask", use_git_worktree=True, allow_shell=True),
            default_model_id="coder-local",
            models=models,
        )

        # Deterministic role-aware mock script:
        # - Mission 1 (no Playbook yet): reads parser, makes wrong first guess, runs pytest (FAILS), patches CRLF handling -> PASSES (4 tool calls).
        # - Mission 2 (Playbook triggered!): spots Playbook in system prompt, patches CRLF handling immediately on first shot -> PASSES (2 tool calls!).
        task_phase = {"num": 1}

        def provider_factory(spec: ModelSpec) -> LLMProvider:
            def responder(messages: list[ChatMessage], _tools: list[dict[str, Any]] | None) -> LLMResponse:
                sys_prompt = "\n".join(m.content for m in messages if m.role == "system")
                if "MISSION PLANNER" in sys_prompt:
                    return LLMResponse(
                        content="1. Inspect parser module.\n2. Fix line-splitting defect in isolated worktree.\n3. Verify with pytest.",
                        model=spec.model,
                        provider="mock",
                    )
                if "INDEPENDENT REVIEWER" in sys_prompt:
                    return LLMResponse(
                        content="VERDICT: APPROVE\nMinimal CRLF normalization fix verified by passing pytest suite.",
                        model=spec.model,
                        provider="mock",
                    )

                tool_msgs = [m for m in messages if m.role == "tool"]
                if task_phase["num"] == 1:
                    if len(tool_msgs) == 0:
                        return make_tool_call_response("file.read", {"path": "src/kv_parser.py"}, call_id="m1_1", model=spec.model)
                    if len(tool_msgs) == 1:
                        # Cold-start first attempt misses \r\n stripping
                        return make_tool_call_response(
                            "file.patch",
                            {"path": "src/kv_parser.py", "old_text": "val = parts[1]", "new_text": "val = parts[1].strip(' ')"},
                            call_id="m1_2",
                            model=spec.model,
                        )
                    if len(tool_msgs) == 2:
                        return make_tool_call_response(
                            "shell.run",
                            {"command": f"{sys.executable} -m unittest tests/test_kv_parser.py"},
                            call_id="m1_3",
                            model=spec.model,
                        )
                    if len(tool_msgs) == 3:
                        # Diagnoses \r\n from test failure and fixes properly!
                        return make_tool_call_response(
                            "file.patch",
                            {"path": "src/kv_parser.py", "old_text": "val = parts[1].strip(' ')", "new_text": "val = parts[1].strip()"},
                            call_id="m1_4",
                            model=spec.model,
                        )
                    return LLMResponse(content="Fixed CRLF parsing defect in src/kv_parser.py.", model=spec.model, provider="mock")

                # Mission 2: Playbook IS triggered in system prompt -> solves immediately in 2 tool calls!
                has_playbook = "Triggered Verified Playbooks" in sys_prompt and "CRLF" in sys_prompt
                if len(tool_msgs) == 0:
                    return make_tool_call_response("file.read", {"path": "src/env_parser.py"}, call_id="m2_1", model=spec.model)
                if len(tool_msgs) == 1 and has_playbook:
                    return make_tool_call_response(
                        "file.patch",
                        {"path": "src/env_parser.py", "old_text": "value = raw_val", "new_text": "value = raw_val.strip()"},
                        call_id="m2_2",
                        model=spec.model,
                    )
                return LLMResponse(content="Applied CRLF playbook immediately to src/env_parser.py.", model=spec.model, provider="mock")

            return MockLLMProvider(model=spec.model, script=[responder] * 10)

        agent = KestrelAgent(cfg, provider_factory=provider_factory)
        try:
            test_runner = f"{sys.executable} -m unittest"
            pb_proposal = LearningProposal(
                title="Normalize CRLF line endings in text parsers",
                content="Always call .strip() or normalize \\r\\n -> \\n on parsed values in parser modules to prevent Windows CRLF failures.",
                kind=MemoryKind.PLAYBOOK,
                target_layer=MemoryLayer.PROCEDURAL,
                project_id=agent.project_id,
                evidence=ValidationEvidence(
                    tests_passed=True,
                    review_approved=True,
                    user_accepted=True,
                    refs=(EvidenceRef(source="unittest", locator="tests/test_kv_parser.py"),),
                ),
                trigger=PlaybookTrigger(
                    path_globs=("src/*parser*.py",),
                    query_patterns=("parser", "crlf", "line ending"),
                ),
            )

            m1 = agent.run_mission(
                "Fix failing parser test in src/kv_parser.py",
                test_command=f"{test_runner} tests/test_kv_parser.py",
                apply_on_approve=True,
                playbook_proposal=pb_proposal,
            )
            assert m1.promoted and m1.promoted[0].record_id is not None
            pb_id = m1.promoted[0].record_id

            # Mission 2: Related bug in a second parser file
            task_phase["num"] = 2
            m2 = agent.run_mission(
                "Fix failing parser test in src/env_parser.py",
                test_command=f"{test_runner} tests/test_env_parser.py",
                apply_on_approve=True,
            )
            pb_after_m2 = agent.memory.get(pb_id, include_inactive=True)

            # Rollback proof
            rolled_back = agent.learning.rollback_playbook(pb_id, reason="demo_rollback_verification")
            ctx_after_rollback = agent.packer.compile(
                objective="Fix parser bug in src/env_parser.py",
                project_id=agent.project_id,
                paths=("src/env_parser.py",),
            )
            policy_count = len(agent.memory.list_records(layer=MemoryLayer.POLICY, include_inactive=True))
            activations = agent.memory.list_activations(pb_id)

            return {
                "ok": (
                    m1.status == "completed"
                    and m2.status == "completed"
                    and m2.tool_calls_count < m1.tool_calls_count
                    and len(m2.context.matched_playbooks) == 1
                    and rolled_back
                    and len(ctx_after_rollback.matched_playbooks) == 0
                    and policy_count == 0
                ),
                "mission_1": {
                    "run_id": m1.run_id,
                    "status": m1.status,
                    "validation_passed": m1.validation_passed,
                    "review_verdict": m1.review_verdict,
                    "applied_to_repo": m1.applied_to_repo,
                    "tool_calls": m1.tool_calls_count,
                    "routes": m1.routes,
                    "promoted_playbook_id": pb_id,
                },
                "mission_2": {
                    "run_id": m2.run_id,
                    "status": m2.status,
                    "validation_passed": m2.validation_passed,
                    "review_verdict": m2.review_verdict,
                    "applied_to_repo": m2.applied_to_repo,
                    "tool_calls": m2.tool_calls_count,
                    "tool_call_reduction": m1.tool_calls_count - m2.tool_calls_count,
                    "triggered_playbooks": [
                        {"id": mp.record.id, "title": mp.record.title, "reasons": list(mp.reasons)}
                        for mp in m2.context.matched_playbooks
                    ],
                    "playbook_helpful_count": pb_after_m2.helpful_count if pb_after_m2 else 0,
                },
                "rollback_proof": {
                    "playbook_id": pb_id,
                    "rolled_back": rolled_back,
                    "triggered_after_rollback": len(ctx_after_rollback.matched_playbooks),
                    "audit_events_preserved": len(activations),
                    "policy_records_unchanged_zero": policy_count == 0,
                },
                "memory_stats": agent.memory.stats(),
            }
        finally:
            agent.close()


def _init_sample_repo(repo: Path) -> None:
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "src" / "kv_parser.py").write_text(
        "def parse_kv(raw: str) -> dict[str, str]:\n"
        "    out: dict[str, str] = {}\n"
        "    for line in raw.split('\\n'):\n"
        "        if '=' not in line:\n"
        "            continue\n"
        "        parts = line.split('=', 1)\n"
        "        val = parts[1]\n"
        "        out[parts[0].strip()] = val\n"
        "    return out\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_kv_parser.py").write_text(
        "import unittest\n"
        "from src.kv_parser import parse_kv\n\n"
        "class TestKvParser(unittest.TestCase):\n"
        "    def test_parse_kv_crlf(self) -> None:\n"
        "        self.assertEqual(parse_kv('host=localhost\\r\\nport=8420\\r\\n'), {'host': 'localhost', 'port': '8420'})\n",
        encoding="utf-8",
    )
    (repo / "src" / "env_parser.py").write_text(
        "def parse_env(raw: str) -> dict[str, str]:\n"
        "    res: dict[str, str] = {}\n"
        "    for line in raw.split('\\n'):\n"
        "        if '=' not in line:\n"
        "            continue\n"
        "        key, raw_val = line.split('=', 1)\n"
        "        value = raw_val\n"
        "        res[key.strip()] = value\n"
        "    return res\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_env_parser.py").write_text(
        "import unittest\n"
        "from src.env_parser import parse_env\n\n"
        "class TestEnvParser(unittest.TestCase):\n"
        "    def test_parse_env_crlf(self) -> None:\n"
        "        self.assertEqual(parse_env('MODE=prod\\r\\nDEBUG=false\\r\\n'), {'MODE': 'prod', 'DEBUG': 'false'})\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "demo@kestrel.local"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Kestrel Demo"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "initial seeded repo"], cwd=repo, check=True, capture_output=True)
