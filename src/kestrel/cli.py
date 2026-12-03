"""Rich conversational CLI entrypoint for Kestrel v2 (`kestrel`)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.panel import Panel

from . import __version__
from .cli_commands import (
    cmd_approvals,
    cmd_decide_approval,
    cmd_doctor,
    cmd_flock,
    cmd_init,
    cmd_mcp,
    cmd_memory,
    cmd_models,
    cmd_playbooks,
    cmd_policy,
)
from .config import KestrelConfig, load_config
from .memory import MemoryLayer, RetrievalQuery
from .runtime import KestrelAgent, run_flagship_demo
from .tools import RiskLevel

console = Console()


def _interactive_approval(tool_name: str, args: dict[str, Any], risk: RiskLevel) -> bool:
    console.print(
        Panel.fit(
            f"[bold yellow]Approval required[/bold yellow]\n"
            f"Tool: [bold]{tool_name}[/bold] (risk={risk.value})\n"
            f"Args: {json.dumps(args, indent=2)[:600]}",
            border_style="yellow",
        )
    )
    try:
        answer = input("Approve exact call? [y/N]: ").strip().lower()
    except EOFError:
        return False
    return answer in {"y", "yes"}


def _stream_printer() -> tuple[list[bool], Any]:
    streamed = [False]

    def on_token(tok: str) -> None:
        streamed[0] = True
        sys.stdout.write(tok)
        sys.stdout.flush()

    return streamed, on_token


def _cmd_chat(cfg: KestrelConfig, args: argparse.Namespace) -> int:
    agent = KestrelAgent(cfg)
    try:
        if args.message:
            streamed, on_token = _stream_printer()
            out = agent.chat(
                args.message,
                session_id=args.session,
                model_id=args.model,
                approval_callback=_interactive_approval if sys.stdin.isatty() else None,
                on_token=on_token if (args.stream and not args.json) else None,
            )
            if args.json:
                print(
                    json.dumps(
                        {
                            "run_id": out.run_id,
                            "session_id": out.session_id,
                            "answer": out.answer,
                            "stop_reason": out.stop_reason,
                            "model_id": out.model_id,
                            "pending_approval_id": out.pending_approval_id,
                        },
                        indent=2,
                    )
                )
            elif streamed[0]:
                print()
            else:
                console.print(out.answer)
            return 0

        console.print(
            Panel.fit(
                f"[bold green]Kestrel v{__version__}[/bold green] · workspace: {cfg.workspace}\n"
                f"Model: {cfg.get_model(args.model).id} · Flock: {cfg.flock.mode} · Memory: {cfg.memory.db_path}\n"
                "Commands: /memory <q>, /playbooks, /policy, /approvals, /approve <id>, /flock <obj>, /models, /exit",
                border_style="green",
            )
        )
        session_id = args.session
        while True:
            try:
                line = input("\nkestrel> ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if not line:
                continue
            if line in {"/exit", "/quit"}:
                break
            if line.startswith("/memory "):
                hits = agent.memory.search(
                    RetrievalQuery(query=line[8:].strip(), project_id=agent.project_id, k=6)
                )
                for h in hits:
                    console.print(
                        f"  [{h.record.layer.value}] ({h.score:.3f}) [bold]{h.record.title}[/bold]: {h.record.content[:140]}"
                    )
                continue
            if line == "/playbooks":
                pbs = [r for r in agent.memory.list_records(layer=MemoryLayer.PROCEDURAL) if r.playbook_status]
                for p in pbs:
                    console.print(f"  {p.id} [{p.playbook_status}] (+{p.helpful_count}/-{p.harmful_count}) {p.title}")
                if not pbs:
                    console.print("  (no playbooks yet)")
                continue
            if line == "/policy":
                pols = agent.memory.list_records(layer=MemoryLayer.POLICY)
                for p in pols:
                    console.print(f"  {p.id} [bold]{p.title}[/bold]: {p.content}")
                if not pols:
                    console.print("  (no policy rules yet)")
                continue
            if line == "/approvals":
                for a in agent.state.list_approvals(status="pending"):
                    console.print(f"  {a.approval_id}  {a.tool_name} ({a.risk_level})  sha={a.args_sha256[:12]}")
                continue
            if line.startswith("/approve "):
                aid = line.split(None, 1)[1].strip()
                res = agent.execute_approval(aid, approved=True, reason="repl_approved")
                console.print(f"  {res}" if res else f"  Approval not found: {aid}")
                continue
            if line.startswith("/flock "):
                roles = agent.router.route_mission_roles(line[7:].strip())
                for role, dec in roles.items():
                    console.print(f"  {role.value:10s} -> [bold]{dec.selected.id}[/bold] ({dec.reason})")
                continue
            if line == "/models":
                for m in cfg.models:
                    console.print(f"  {m.id:18s} {m.provider:14s} {m.model} (local={m.local})")
                continue

            streamed, on_token = _stream_printer()
            out = agent.chat(
                line,
                session_id=session_id,
                model_id=args.model,
                approval_callback=_interactive_approval,
                on_token=on_token if not args.no_stream else None,
            )
            session_id = out.session_id
            if streamed[0]:
                print(f"\n({out.model_id} · {out.stop_reason})")
            else:
                console.print(f"\n[dim]({out.model_id} · {out.stop_reason})[/dim]\n{out.answer}")
        return 0
    finally:
        agent.close()


def _cmd_mission(cfg: KestrelConfig, args: argparse.Namespace) -> int:
    agent = KestrelAgent(cfg)
    try:
        out = agent.run_mission(
            args.objective,
            test_command=args.test_cmd,
            apply_on_approve=args.apply,
            local_only=True if args.local_only else None,
            approval_callback=_interactive_approval if sys.stdin.isatty() else None,
        )
        if args.json:
            print(
                json.dumps(
                    {
                        "run_id": out.run_id,
                        "status": out.status,
                        "validation_passed": out.validation_passed,
                        "review_verdict": out.review_verdict,
                        "applied_to_repo": out.applied_to_repo,
                        "routes": out.routes,
                        "tool_calls": out.tool_calls_count,
                        "diff": out.diff,
                    },
                    indent=2,
                )
            )
        else:
            console.print(
                Panel.fit(
                    f"Mission [bold]{out.run_id}[/bold] -> {out.status}\n"
                    f"Validation: {out.validation_passed} · Review: {out.review_verdict} · Applied: {out.applied_to_repo}"
                )
            )
            if out.diff:
                console.print(out.diff)
        return 0 if out.status == "completed" else 1
    finally:
        agent.close()


def _cmd_demo(args: argparse.Namespace) -> int:
    report = run_flagship_demo()
    if args.json:
        print(json.dumps(report, indent=2))
        return 0 if report["ok"] else 1

    m1, m2, rb = report["mission_1"], report["mission_2"], report["rollback_proof"]
    console.print(
        Panel.fit(
            f"[bold green]Kestrel v{__version__} — Two-Task Learning + Adaptive Flock Proof[/bold green]\n\n"
            f"[bold]1. Adaptive Flock Routing (Mission 1):[/bold]\n"
            f"   Planner:  {m1['routes']['planner']['selected']} ({m1['routes']['planner']['family']})\n"
            f"   Executor: {m1['routes']['executor']['selected']} ({m1['routes']['executor']['family']})\n"
            f"   Reviewer: {m1['routes']['reviewer']['selected']} ({m1['routes']['reviewer']['family']}) [independent family]\n"
            f"   Rejected: {m1['routes']['executor']['rejected']}\n\n"
            f"[bold]2. Mission 1 (Cold Start):[/bold] {m1['status']} · pytest passed={m1['validation_passed']} · tool_calls={m1['tool_calls']} · promoted Playbook={m1['promoted_playbook_id']}\n"
            f"[bold]3. Mission 2 (Learned):[/bold]    {m2['status']} · pytest passed={m2['validation_passed']} · tool_calls={m2['tool_calls']} (saved {m2['tool_call_reduction']} calls!) · helpful={m2['playbook_helpful_count']}\n"
            f"[bold]4. Rollback Proof:[/bold]         rolled_back={rb['rolled_back']} · active_after={rb['triggered_after_rollback']} · audit_events={rb['audit_events_preserved']} · policy_untouched={rb['policy_records_unchanged_zero']}",
            border_style="green" if report["ok"] else "red",
        )
    )
    return 0 if report["ok"] else 1


def _cmd_ui(cfg: KestrelConfig, args: argparse.Namespace) -> int:
    import uvicorn

    from .server import create_app

    app = create_app(cfg)
    console.print(f"[bold green]Kestrel v{__version__} UI[/bold green] -> http://{args.host}:{args.port}")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="kestrel", description="Kestrel v2 local AI engineering agent")
    parser.add_argument("--workspace", type=Path, default=None)
    parser.add_argument("--home", type=Path, default=None)
    parser.add_argument("--version", action="version", version=f"kestrel {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize ~/.kestrel/config.toml from env keys and local model probe")
    p_init.add_argument("--force", action="store_true")
    p_init.add_argument("--no-probe", action="store_true")
    p_init.add_argument("--json", action="store_true")

    p_chat = sub.add_parser("chat", help="Interactive or one-shot chat")
    p_chat.add_argument("--message", "-m", default=None)
    p_chat.add_argument("--session", default=None)
    p_chat.add_argument("--model", default=None)
    p_chat.add_argument("--stream", action="store_true", help="Stream tokens in one-shot mode")
    p_chat.add_argument("--no-stream", action="store_true", help="Disable token streaming in interactive REPL")
    p_chat.add_argument("--json", action="store_true")

    p_miss = sub.add_parser("mission", help="Run governed Plan -> Worktree -> Test -> Independent Review mission")
    p_miss.add_argument("objective")
    p_miss.add_argument("--test-cmd", default=None)
    p_miss.add_argument("--apply", action="store_true", help="Apply patch to base repo if validated and approved")
    p_miss.add_argument("--local-only", action="store_true")
    p_miss.add_argument("--json", action="store_true")

    p_demo = sub.add_parser("demo", help="Run deterministic Two-Task Learning + Flock + Rollback proof")
    p_demo.add_argument("--json", action="store_true")

    p_aprs = sub.add_parser("approvals", help="List exact-call tool approvals")
    p_aprs.add_argument("--status", default="pending", choices=["pending", "approved", "denied", "executed", "all"])
    p_aprs.add_argument("--json", action="store_true")

    p_apr = sub.add_parser("approve", help="Approve and execute a pending exact-call tool approval")
    p_apr.add_argument("approval_id")
    p_apr.add_argument("--reason", default="cli_approved")
    p_apr.add_argument("--json", action="store_true")

    p_den = sub.add_parser("deny", help="Deny a pending exact-call tool approval")
    p_den.add_argument("approval_id")
    p_den.add_argument("--reason", default="cli_denied")
    p_den.add_argument("--json", action="store_true")

    p_pol = sub.add_parser("policy", help="Manage human-approved Policy-tier constraints")
    pol_sub = p_pol.add_subparsers(dest="policy_cmd", required=True)
    p_pl = pol_sub.add_parser("list")
    p_pl.add_argument("--all", action="store_true")
    p_pl.add_argument("--json", action="store_true")
    p_pa = pol_sub.add_parser("add")
    p_pa.add_argument("title")
    p_pa.add_argument("rule")
    p_pa.add_argument("--yes", action="store_true", help="Explicitly confirm writing a Policy rule")
    p_pa.add_argument("--json", action="store_true")

    p_mem = sub.add_parser("memory", help="Inspect and maintain 6-tier memory.db")
    mem_sub = p_mem.add_subparsers(dest="mem_cmd", required=True)
    mem_sub.add_parser("stats")
    mem_sub.add_parser("verify")
    mem_sub.add_parser("compact")
    p_mi = mem_sub.add_parser("import-md")
    p_mi.add_argument("directory")
    p_ms = mem_sub.add_parser("search")
    p_ms.add_argument("query")
    p_ms.add_argument("--layer", default=None)
    p_ms.add_argument("-k", type=int, default=8)

    p_pb = sub.add_parser("playbooks", help="Manage procedural Playbooks and SKILL.md export/import")
    pb_sub = p_pb.add_subparsers(dest="pb_cmd", required=True)
    p_pbl = pb_sub.add_parser("list")
    p_pbl.add_argument("--all", action="store_true")
    p_pbr = pb_sub.add_parser("rollback")
    p_pbr.add_argument("record_id")
    p_pbr.add_argument("--reason", default="cli_rollback")
    p_pbe = pb_sub.add_parser("export-skill")
    p_pbe.add_argument("record_id")
    p_pbe.add_argument("--out-dir", default=None)
    p_pbi = pb_sub.add_parser("import-skill")
    p_pbi.add_argument("path")

    p_fl = sub.add_parser("flock", help="Inspect Adaptive Flock routing")
    fl_sub = p_fl.add_subparsers(dest="flock_cmd", required=True)
    p_flp = fl_sub.add_parser("preview")
    p_flp.add_argument("objective")
    p_flp.add_argument("--local-only", action="store_true")
    fl_sub.add_parser("outcomes")

    p_mod = sub.add_parser("models", help="List, add, or discover LLM models")
    mod_sub = p_mod.add_subparsers(dest="models_cmd", required=True)
    mod_sub.add_parser("list")
    p_md = mod_sub.add_parser("discover")
    p_md.add_argument("base_url")
    p_ma = mod_sub.add_parser("add")
    p_ma.add_argument("id")
    p_ma.add_argument("--provider", required=True, choices=["openai", "anthropic", "gemini", "openai_compat", "mock"])
    p_ma.add_argument("--model", required=True)
    p_ma.add_argument("--base-url", default=None)
    p_ma.add_argument("--api-key-env", default=None)
    p_ma.add_argument("--local", action="store_true")
    p_ma.add_argument("--family", default="")
    p_ma.add_argument("--quality-prior", type=float, default=0.8)
    p_ma.add_argument("--set-default", action="store_true")

    p_mcp = sub.add_parser("mcp", help="Inspect connected stdio MCP servers and tools")
    mcp_sub = p_mcp.add_subparsers(dest="mcp_cmd", required=True)
    p_ml = mcp_sub.add_parser("list")
    p_ml.add_argument("--json", action="store_true")

    p_ui = sub.add_parser("ui", help="Launch local FastAPI workbench")
    p_ui.add_argument("--host", default="127.0.0.1")
    p_ui.add_argument("--port", type=int, default=8420)

    sub.add_parser("doctor", help="Check Kestrel v2 environment health")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "demo":
        return _cmd_demo(args)
    cfg = load_config(workspace=args.workspace, home_dir=args.home)
    dispatch = {
        "init": lambda: cmd_init(cfg, args),
        "chat": lambda: _cmd_chat(cfg, args),
        "mission": lambda: _cmd_mission(cfg, args),
        "approvals": lambda: cmd_approvals(cfg, args),
        "approve": lambda: cmd_decide_approval(cfg, args, approved=True),
        "deny": lambda: cmd_decide_approval(cfg, args, approved=False),
        "policy": lambda: cmd_policy(cfg, args),
        "memory": lambda: cmd_memory(cfg, args),
        "playbooks": lambda: cmd_playbooks(cfg, args),
        "flock": lambda: cmd_flock(cfg, args),
        "models": lambda: cmd_models(cfg, args),
        "mcp": lambda: cmd_mcp(cfg, args),
        "ui": lambda: _cmd_ui(cfg, args),
        "doctor": lambda: cmd_doctor(cfg),
    }
    handler = dispatch.get(args.command)
    return handler() if handler else 1


if __name__ == "__main__":
    raise SystemExit(main())
