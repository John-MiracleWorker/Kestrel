"""Phase 4 end-to-end tests: KestrelAgent chat/missions, Flagship Demo, FastAPI UI, and CLI."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from kestrel.cli import main as cli_main
from kestrel.config import KestrelConfig, MemoryConfig, default_mock_model
from kestrel.llm import LLMResponse, MockLLMProvider, make_tool_call_response
from kestrel.runtime import KestrelAgent, run_flagship_demo
from kestrel.server import create_app
from kestrel.state import canonical_args_hash


def _test_config(tmp_path: Path) -> KestrelConfig:
    ws = tmp_path / "workspace"
    ws.mkdir(exist_ok=True)
    return KestrelConfig(
        home_dir=tmp_path / ".kestrel",
        workspace=ws,
        memory=MemoryConfig(db_path=tmp_path / ".kestrel" / "memory.db", embedder="hash"),
        state_db_path=tmp_path / ".kestrel" / "state.db",
        default_model_id="mock",
        models=(default_mock_model(),),
    )


def test_agent_chat_stops_on_unapproved_write_and_resumes_on_exact_hash(tmp_path: Path) -> None:
    cfg = _test_config(tmp_path)
    write_args = {"path": "hello.txt", "content": "hello kestrel v2"}

    def factory(_spec: object) -> MockLLMProvider:
        return MockLLMProvider(
            script=[
                make_tool_call_response("file.write", write_args, call_id="c1"),
                LLMResponse(content="Created hello.txt cleanly.", model="kestrel-mock", provider="mock"),
            ]
        )

    agent = KestrelAgent(cfg, provider_factory=factory)
    try:
        # 1. Without approval, agent stops cleanly with stop_reason='approval_required'
        blocked = agent.chat("Write hello.txt")
        assert blocked.stop_reason == "approval_required"
        assert blocked.pending_approval_id is not None
        assert not (cfg.workspace / "hello.txt").exists()

        # 2. Supplying exact-call approval hash allows the exact write to complete
        exact_hash = canonical_args_hash("file.write", write_args)
        ok = agent.chat("Write hello.txt", approved_hashes=frozenset({exact_hash}))
        assert ok.stop_reason == "completed"
        assert (cfg.workspace / "hello.txt").read_text(encoding="utf-8") == "hello kestrel v2"
    finally:
        agent.close()


def test_flagship_two_task_learning_flock_and_rollback_demo() -> None:
    report = run_flagship_demo()
    assert report["ok"] is True
    assert report["mission_1"]["validation_passed"] is True
    assert report["mission_1"]["review_verdict"] == "APPROVE"
    assert report["mission_1"]["applied_to_repo"] is True
    # Reviewer must come from a different family than Executor
    exec_fam = report["mission_1"]["routes"]["executor"]["family"]
    rev_fam = report["mission_1"]["routes"]["reviewer"]["family"]
    assert exec_fam != rev_fam
    # Mission 2 must trigger the Playbook and solve in strictly fewer tool calls!
    assert report["mission_2"]["tool_calls"] < report["mission_1"]["tool_calls"]
    assert len(report["mission_2"]["triggered_playbooks"]) == 1
    assert report["mission_2"]["playbook_helpful_count"] == 1
    # Rollback must deactivate Playbook while preserving audit trail & leaving Policy untouched
    assert report["rollback_proof"]["rolled_back"] is True
    assert report["rollback_proof"]["triggered_after_rollback"] == 0
    assert report["rollback_proof"]["audit_events_preserved"] >= 2
    assert report["rollback_proof"]["policy_records_unchanged_zero"] is True


def test_fastapi_server_and_workbench_endpoints(tmp_path: Path) -> None:
    cfg = _test_config(tmp_path)
    agent = KestrelAgent(cfg)
    app = create_app(cfg, agent=agent)
    client = TestClient(app)
    try:
        assert client.get("/").status_code == 200
        st = client.get("/api/status").json()
        assert st["version"] == "2.0.0a1"
        assert st["memory"]["layers"]["semantic"]["active"] == 0

        chat_res = client.post("/api/chat", json={"message": "Explain this repository"}).json()
        assert chat_res["stop_reason"] == "completed"

        mem_res = client.get("/api/memory").json()
        assert len(mem_res) >= 1

        flock_res = client.post("/api/flock/preview", json={"objective": "Fix a bug in parser"}).json()
        assert "planner" in flock_res and "executor" in flock_res and "reviewer" in flock_res
    finally:
        agent.close()


def test_cli_demo_doctor_chat_and_memory(tmp_path: Path, capsys: object) -> None:
    home = tmp_path / ".kestrel"
    ws = tmp_path / "ws"
    ws.mkdir()

    assert cli_main(["demo", "--json"]) == 0
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    demo_data = json.loads(captured.out)
    assert demo_data["ok"] is True

    assert cli_main(["--home", str(home), "--workspace", str(ws), "doctor"]) == 0
    doc_data = json.loads(capsys.readouterr().out)  # type: ignore[attr-defined]
    assert doc_data["memory_db_ok"] is True

    assert cli_main(["--home", str(home), "--workspace", str(ws), "chat", "-m", "Hello Kestrel", "--json"]) == 0
    chat_data = json.loads(capsys.readouterr().out)  # type: ignore[attr-defined]
    assert chat_data["stop_reason"] == "completed"

    assert cli_main(["--home", str(home), "--workspace", str(ws), "memory", "stats"]) == 0
    stats_data = json.loads(capsys.readouterr().out)  # type: ignore[attr-defined]
    assert stats_data["layers"]["episodic"]["active"] >= 1
