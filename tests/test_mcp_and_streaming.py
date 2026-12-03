"""Production integration tests: stdio MCP, SSE streaming, multi-turn history, auto-Playbook extraction, config TOML, UI & CLI."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from kestrel.cli import main as cli_main
from kestrel.config import (
    KestrelConfig,
    MCPServerSpec,
    MemoryConfig,
    ModelSpec,
    default_mock_model,
    load_config,
    save_config_toml,
)
from kestrel.llm import (
    ChatMessage,
    LLMResponse,
    MockLLMProvider,
    OpenAICompatProvider,
    make_tool_call_response,
)
from kestrel.memory import MemoryLayer
from kestrel.runtime import KestrelAgent
from kestrel.server import create_app

_FAKE_MCP_SERVER_SCRIPT = """
import json, sys
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    rid = req.get("id")
    method = req.get("method")
    if rid is None:
        continue
    if method == "initialize":
        resp = {"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": "2024-11-05", "capabilities": {}}}
    elif method == "tools/list":
        resp = {
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "tools": [
                    {
                        "name": "echo_upper",
                        "description": "Echo text in uppercase over stdio MCP",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"text": {"type": "string"}},
                            "required": ["text"],
                        },
                    }
                ]
            },
        }
    elif method == "tools/call":
        args = req.get("params", {}).get("arguments", {})
        text = str(args.get("text", "")).upper()
        resp = {"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": f"MCP:{text}"}]}}
    else:
        resp = {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "unknown"}}
    sys.stdout.write(json.dumps(resp) + "\\n")
    sys.stdout.flush()
"""


def _cfg(tmp_path: Path, *, mcp_servers: tuple[MCPServerSpec, ...] = ()) -> KestrelConfig:
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    return KestrelConfig(
        home_dir=tmp_path / ".kestrel",
        workspace=ws,
        memory=MemoryConfig(db_path=tmp_path / ".kestrel" / "memory.db", embedder="hash"),
        state_db_path=tmp_path / ".kestrel" / "state.db",
        default_model_id="mock",
        models=(default_mock_model(),),
        mcp_servers=mcp_servers,
    )


def test_live_stdio_mcp_discovery_approval_gate_and_execution(tmp_path: Path) -> None:
    server_script = tmp_path / "fake_mcp.py"
    server_script.write_text(_FAKE_MCP_SERVER_SCRIPT, encoding="utf-8")

    # 1. Default MCP server (read_only=False) -> RiskLevel.EXEC -> approval required!
    cfg = _cfg(
        tmp_path,
        mcp_servers=(
            MCPServerSpec(name="fake", command=sys.executable, args=(str(server_script),), read_only=False),
        ),
    )
    agent = KestrelAgent(
        cfg,
        provider_factory=lambda _s: MockLLMProvider(
            script=[
                make_tool_call_response("mcp.fake.echo_upper", {"text": "kestrel"}, call_id="m1"),
                LLMResponse(content="Done", model="mock", provider="mock"),
            ]
        ),
    )
    try:
        assert "mcp.fake.echo_upper" in agent.tools.names()
        blocked = agent.chat("Run mcp echo")
        assert blocked.stop_reason == "approval_required"
        assert blocked.pending_approval_id is not None

        # Approve & execute exact MCP tool call over live stdio!
        res = agent.execute_approval(blocked.pending_approval_id, approved=True, reason="test_ok")
        assert res is not None
        assert res.ok is True
        assert res.output == "MCP:KESTREL"
    finally:
        agent.close()

    # 2. Read-only MCP server executes immediately without prompt
    cfg_ro = _cfg(
        tmp_path / "ro",
        mcp_servers=(
            MCPServerSpec(name="ro", command=sys.executable, args=(str(server_script),), read_only=True),
        ),
    )
    agent_ro = KestrelAgent(
        cfg_ro,
        provider_factory=lambda _s: MockLLMProvider(
            script=[
                make_tool_call_response("mcp.ro.echo_upper", {"text": "hello"}, call_id="m2"),
                LLMResponse(content="Saw MCP:HELLO", model="mock", provider="mock"),
            ]
        ),
    )
    try:
        out = agent_ro.chat("Use read-only mcp")
        assert out.stop_reason == "completed"
        assert out.tool_results[0].ok is True
        assert out.tool_results[0].output == "MCP:HELLO"
    finally:
        agent_ro.close()


def test_openai_compat_sse_streaming_tokens_and_tool_calls(monkeypatch: Any) -> None:
    sse_lines = [
        'data: {"model":"qwen-coder","choices":[{"delta":{"content":"Hello "}}]}',
        'data: {"model":"qwen-coder","choices":[{"delta":{"content":"world!"}}]}',
        'data: {"model":"qwen-coder","choices":[{"delta":{"tool_calls":[{"index":0,"id":"tc_1","function":{"name":"file__read","arguments":"{\\"path\\": "}}]}}]}',
        'data: {"model":"qwen-coder","choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\\"README.md\\"}"}}]}}]}',
        'data: {"model":"qwen-coder","choices":[],"usage":{"prompt_tokens":12,"completion_tokens":8}}',
        "data: [DONE]",
    ]

    class _FakeStreamResp:
        def raise_for_status(self) -> None:
            return None

        def iter_lines(self) -> Iterator[str]:
            yield from sse_lines

        def __enter__(self) -> _FakeStreamResp:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

    monkeypatch.setattr(httpx, "stream", lambda *_a, **_kw: _FakeStreamResp())
    spec = ModelSpec(
        id="local-qwen",
        provider="openai_compat",
        model="qwen-coder",
        base_url="http://127.0.0.1:11434/v1",
        local=True,
    )
    prov = OpenAICompatProvider(spec)
    tokens: list[str] = []
    resp = prov.generate_stream(
        [ChatMessage(role="user", content="hi")],
        on_token=tokens.append,
        tools=[{"name": "file.read", "description": "Read a file", "parameters": {"type": "object"}}],
    )
    assert tokens == ["Hello ", "world!"]
    assert resp.content == "Hello world!"
    assert len(resp.tool_calls) == 1
    assert resp.tool_calls[0].name == "file.read"
    assert resp.tool_calls[0].arguments == {"path": "README.md"}
    assert resp.usage.input_tokens == 12
    assert resp.usage.output_tokens == 8


def test_multi_turn_session_continuity_and_remember_promotion(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    seen_histories: list[list[tuple[str, str]]] = []

    class _RecordingProvider(MockLLMProvider):
        def generate(self, messages: list[ChatMessage], **kwargs: Any) -> LLMResponse:
            seen_histories.append([(m.role, m.content) for m in messages])
            return LLMResponse(content=f"Turn {len(seen_histories)} reply", model="mock", provider="mock")

    agent = KestrelAgent(cfg, provider_factory=lambda _s: _RecordingProvider())
    try:
        t1 = agent.chat("Remember: Always format dates as ISO-8601 UTC.", session_id="sess-multi")
        assert t1.stop_reason == "completed"
        # Semantic record must have been promoted directly
        sems = agent.memory.list_records(layer=MemoryLayer.SEMANTIC)
        assert any("ISO-8601 UTC" in r.content for r in sems)

        t2 = agent.chat("What date format should I use?", session_id="sess-multi")
        assert t2.stop_reason == "completed"
        # Turn 2 MUST include Turn 1's user + assistant messages in chronological history!
        assert len(seen_histories) == 2
        roles_turn2 = [r for r, _c in seen_histories[1]]
        assert roles_turn2 == ["system", "user", "assistant", "user"]
        assert "ISO-8601 UTC" in seen_histories[1][1][1]
        assert seen_histories[1][2][1] == "Turn 1 reply"
    finally:
        agent.close()


def test_auto_playbook_extraction_from_failure_recovery_without_manual_proposal(tmp_path: Path) -> None:
    repo = tmp_path / "auto_pb_repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@kestrel.local"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Kestrel"], cwd=repo, check=True)
    (repo / "calc.py").write_text("def mul(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    (repo / "test_calc.py").write_text("from calc import mul\n\ndef test_mul():\n    assert mul(3, 4) == 12\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

    cfg = KestrelConfig(
        home_dir=tmp_path / ".kestrel",
        workspace=repo,
        memory=MemoryConfig(db_path=tmp_path / ".kestrel" / "memory.db", embedder="hash"),
        state_db_path=tmp_path / ".kestrel" / "state.db",
        default_model_id="exec-a",
        models=(
            ModelSpec(id="exec-a", provider="mock", model="claude-mock", family="claude", local=True),
            ModelSpec(id="rev-b", provider="mock", model="gpt-mock", family="gpt", local=True),
        ),
    )

    exec_mock = MockLLMProvider(
        script=[
            LLMResponse(content="Plan: patch mul().", model="claude-mock", provider="mock"),
            # First tool call FAILS (wrong old_text)
            make_tool_call_response("file.patch", {"path": "calc.py", "old_text": "NONEXISTENT", "new_text": "x"}, call_id="f1"),
            # Recovery patch SUCCEEDS
            make_tool_call_response("file.patch", {"path": "calc.py", "old_text": "return a + b", "new_text": "return a * b"}, call_id="f2"),
            LLMResponse(content="Fixed mul().", model="claude-mock", provider="mock"),
        ]
    )
    rev_mock = MockLLMProvider(
        script=[LLMResponse(content="VERDICT: APPROVE\nClean fix.", model="gpt-mock", provider="mock")]
    )

    def factory(spec: ModelSpec) -> MockLLMProvider:
        return rev_mock if spec.id == "rev-b" else exec_mock

    agent = KestrelAgent(cfg, provider_factory=factory)
    try:
        # Note: NO playbook_proposal passed — mission must automatically extract a Playbook!
        out = agent.run_mission(
            "Fix multiplication bug in calc.py",
            test_command=f"{sys.executable} -m pytest -q",
            apply_on_approve=True,
        )
        assert out.validation_passed is True
        assert out.review_verdict == "APPROVE"
        assert out.applied_to_repo is True
        assert any(p.accepted and p.target_layer == MemoryLayer.PROCEDURAL for p in out.promoted)
        pbs = agent.memory.list_records(layer=MemoryLayer.PROCEDURAL)
        assert len(pbs) == 1
        assert "calc.py" in pbs[0].content
    finally:
        agent.close()


def test_fastapi_sse_stream_executable_approvals_policy_and_import_md(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    shared_mock = MockLLMProvider(
        script=[
            LLMResponse(content="Streamed answer ok", model="mock", provider="mock"),
            make_tool_call_response("file.write", {"path": "approved.txt", "content": "verified"}, call_id="w1"),
        ]
    )
    agent = KestrelAgent(cfg, provider_factory=lambda _s: shared_mock)
    app = create_app(cfg, agent=agent)
    client = TestClient(app)
    try:
        # 1. SSE chat stream emits token + done events
        stream_resp = client.post("/api/chat/stream", json={"message": "Hello stream"})
        assert stream_resp.status_code == 200
        assert "event: token" in stream_resp.text
        assert "event: done" in stream_resp.text
        assert "Streamed answer ok" in stream_resp.text

        # 2. Unapproved file.write pauses and can be executed via POST /api/approvals/{id}
        chat_blocked = client.post("/api/chat", json={"message": "Write approved.txt"}).json()
        assert chat_blocked["stop_reason"] == "approval_required"
        aid = chat_blocked["pending_approval_id"]
        assert aid is not None
        exec_res = client.post(f"/api/approvals/{aid}", json={"approved": True, "reason": "ui_ok"}).json()
        assert exec_res["status"] == "executed"
        assert exec_res["tool_result"]["ok"] is True
        assert (cfg.workspace / "approved.txt").read_text(encoding="utf-8") == "verified"

        # 3. Policy endpoint enforces approved_by_user=True
        denied_pol = client.post("/api/memory/policy", json={"title": "No force push", "rule": "Never force push.", "approved_by_user": False})
        assert denied_pol.status_code == 403
        ok_pol = client.post("/api/memory/policy", json={"title": "No force push", "rule": "Never force push.", "approved_by_user": True})
        assert ok_pol.status_code == 200
        assert ok_pol.json()["layer"] == "policy"

        # 4. Markdown import endpoint + MCP inspector endpoint
        md_dir = tmp_path / "vault"
        md_dir.mkdir()
        (md_dir / "note.md").write_text("# Architecture Note\nSQLite WAL is awesome.\n", encoding="utf-8")
        imp = client.post("/api/memory/import-md", json={"directory": str(md_dir)}).json()
        assert imp["imported_count"] == 1
        assert "servers" in client.get("/api/mcp").json()
    finally:
        agent.close()


def test_cli_init_models_policy_approvals_import_md_and_config_roundtrip(tmp_path: Path, capsys: Any) -> None:
    home = tmp_path / ".kestrel"
    ws = tmp_path / "ws"
    ws.mkdir()

    # 1. kestrel init writes config.toml without raw secrets
    assert cli_main(["--home", str(home), "--workspace", str(ws), "init", "--no-probe", "--json"]) == 0
    init_data = json.loads(capsys.readouterr().out)
    assert init_data["ok"] is True
    cfg_path = Path(init_data["path"])
    assert cfg_path.is_file()

    # 2. kestrel models add persists cleanly and reloads via load_config
    assert (
        cli_main(
            [
                "--home",
                str(home),
                "--workspace",
                str(ws),
                "models",
                "add",
                "local-coder",
                "--provider",
                "openai_compat",
                "--model",
                "qwen2.5-coder:14b",
                "--base-url",
                "http://127.0.0.1:11434/v1",
                "--api-key-env",
                "LOCAL_KEY_ENV",
                "--local",
                "--set-default",
            ]
        )
        == 0
    )
    capsys.readouterr()
    reloaded = load_config(workspace=ws, home_dir=home)
    assert reloaded.default_model_id == "local-coder"
    assert any(m.id == "local-coder" and m.local and m.api_key_env == "LOCAL_KEY_ENV" for m in reloaded.models)
    # Round-trip save_config_toml never writes secret values
    raw_toml = save_config_toml(reloaded).read_text(encoding="utf-8")
    assert 'api_key_env = "LOCAL_KEY_ENV"' in raw_toml

    # 3. kestrel policy add requires --yes in non-interactive mode
    assert cli_main(["--home", str(home), "--workspace", str(ws), "policy", "add", "Test Policy", "Always verify.", "--json"]) == 1
    capsys.readouterr()
    assert cli_main(["--home", str(home), "--workspace", str(ws), "policy", "add", "Test Policy", "Always verify.", "--yes", "--json"]) == 0
    pol_out = json.loads(capsys.readouterr().out)
    assert pol_out["accepted"] is True

    # 4. kestrel memory import-md & mcp list & approvals
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "a.md").write_text("# Tip\nRun ruff check.\n", encoding="utf-8")
    assert cli_main(["--home", str(home), "--workspace", str(ws), "memory", "import-md", str(notes)]) == 0
    assert cli_main(["--home", str(home), "--workspace", str(ws), "mcp", "list", "--json"]) == 0
    assert cli_main(["--home", str(home), "--workspace", str(ws), "approvals", "--json"]) == 0
    capsys.readouterr()
