"""Rich conversational CLI for Kestrel v2 (`kestrel`)."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from . import __version__
from .config import KestrelConfig, load_config
from .llm import discover_models
from .memory import MemoryLayer, RetrievalQuery
from .runtime import KestrelAgent, run_flagship_demo
from .tools import RiskLevel, is_git_repo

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


def _cmd_chat(cfg: KestrelConfig, args: argparse.Namespace) -> int:
    agent = KestrelAgent(cfg)
    try:
        if args.message:
            out = agent.chat(
                args.message,
                session_id=args.session,
                model_id=args.model,
                approval_callback=_interactive_approval if sys.stdin.isatty() else None,
            )
            if args.json:
                print(json.dumps({"run_id": out.run_id, "answer": out.answer, "stop_reason": out.stop_reason, "model_id": out.model_id}, indent=2))
            else:
                console.print(out.answer)
            return 0

        console.print(
            Panel.fit(
                f"[bold green]Kestrel v{__version__}[/bold green] · workspace: {cfg.workspace}\n"
                f"Model: {cfg.get_model(args.model).id} · Flock: {cfg.flock.mode} · Memory: {cfg.memory.db_path}\n"
                "Commands: /memory <query>, /playbooks, /flock <objective>, /models, /exit",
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
                    console.print(f"  [{h.record.layer.value}] ({h.score:.3f}) [bold]{h.record.title}[/bold]: {h.record.content[:140]}")
                continue
            if line == "/playbooks":
                pbs = [r for r in agent.memory.list_records(layer=MemoryLayer.PROCEDURAL) if r.playbook_status]
                for p in pbs:
                    console.print(f"  {p.id} [{p.playbook_status}] (+{p.helpful_count}/-{p.harmful_count}) {p.title}")
                if not pbs:
                    console.print("  (no playbooks yet)")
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

            out = agent.chat(
                line,
                session_id=session_id,
                model_id=args.model,
                approval_callback=_interactive_approval,
            )
            session_id = out.session_id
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
            console.print(Panel.fit(f"Mission [bold]{out.run_id}[/bold] -> {out.status}\nValidation: {out.validation_passed} · Review: {out.review_verdict} · Applied: {out.applied_to_repo}"))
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

    m1 = report["mission_1"]
    m2 = report["mission_2"]
    rb = report["rollback_proof"]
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


def _cmd_memory(cfg: KestrelConfig, args: argparse.Namespace) -> int:
    agent = KestrelAgent(cfg)
    try:
        if args.mem_cmd == "stats":
            print(json.dumps(agent.memory.stats(), indent=2))
        elif args.mem_cmd == "verify":
            ok = agent.memory.verify()
            console.print(f"memory.db integrity_check: {'OK' if ok else 'FAILED'}")
            return 0 if ok else 1
        elif args.mem_cmd == "compact":
            removed = agent.memory.compact_expired()
            console.print(f"Compacted {removed} expired volatile memory record(s).")
        elif args.mem_cmd == "search":
            layers = (MemoryLayer(args.layer),) if args.layer else tuple(MemoryLayer)
            hits = agent.memory.search(
                RetrievalQuery(query=args.query, layers=layers, k=args.k, project_id=agent.project_id)
            )
            table = Table(title=f"Memory Search: {args.query}")
            table.add_column("Layer")
            table.add_column("Score", justify="right")
            table.add_column("Title")
            table.add_column("Snippet")
            for h in hits:
                table.add_row(h.record.layer.value, f"{h.score:.3f}", h.record.title, (h.snippet or "")[:90])
            console.print(table)
        return 0
    finally:
        agent.close()


def _cmd_playbooks(cfg: KestrelConfig, args: argparse.Namespace) -> int:
    agent = KestrelAgent(cfg)
    try:
        if args.pb_cmd == "list":
            rows = agent.memory.list_records(
                layer=MemoryLayer.PROCEDURAL, include_inactive=args.all, limit=100
            )
            for r in rows:
                if r.playbook_status is None:
                    continue
                console.print(f"{r.id}  [{r.playbook_status.value:11s}]  +{r.helpful_count}/-{r.harmful_count}  {r.title}")
        elif args.pb_cmd == "rollback":
            ok = agent.learning.rollback_playbook(args.record_id, reason=args.reason)
            console.print("Rolled back." if ok else "Record not found.")
            return 0 if ok else 1
        elif args.pb_cmd == "export-skill":
            md = agent.learning.export_playbook_skill_md(
                args.record_id, output_dir=Path(args.out_dir) if args.out_dir else None
            )
            print(md)
        elif args.pb_cmd == "import-skill":
            rec_id = agent.learning.import_skill_md(Path(args.path), project_id=agent.project_id)
            console.print(f"Imported SKILL.md as STAGED procedural playbook: {rec_id}")
        return 0
    finally:
        agent.close()


def _cmd_flock(cfg: KestrelConfig, args: argparse.Namespace) -> int:
    agent = KestrelAgent(cfg)
    try:
        if args.flock_cmd == "preview":
            roles = agent.router.route_mission_roles(args.objective, local_only=True if args.local_only else None)
            for role, dec in roles.items():
                console.print(f"[bold]{role.value:10s}[/bold] -> {dec.selected.id} ({dec.selected.resolved_family()}) · {dec.reason}")
                for rej in dec.rejected:
                    console.print(f"   [dim]rejected {rej.model_id}: {', '.join(rej.reasons)}[/dim]")
        elif args.flock_cmd == "outcomes":
            print(json.dumps(agent.state.list_route_outcomes(limit=50), indent=2))
        return 0
    finally:
        agent.close()


def _cmd_models(cfg: KestrelConfig, args: argparse.Namespace) -> int:
    if args.models_cmd == "list":
        table = Table(title="Configured Models")
        table.add_column("ID")
        table.add_column("Provider")
        table.add_column("Model")
        table.add_column("Local")
        table.add_column("Family")
        for m in cfg.models:
            table.add_row(m.id, m.provider, m.model, str(m.local), m.resolved_family())
        console.print(table)
        return 0
    if args.models_cmd == "discover":
        found = discover_models(args.base_url)
        for mid in found:
            print(mid)
        return 0
    return 1


def _cmd_doctor(cfg: KestrelConfig) -> int:
    agent = KestrelAgent(cfg)
    try:
        mem_stats = agent.memory.stats()
        info = {
            "version": __version__,
            "python": sys.version.split()[0],
            "sqlite_version": sqlite3.sqlite_version,
            "sqlite_vec_enabled": mem_stats["sqlite_vec_enabled"],
            "memory_db_ok": agent.memory.verify(),
            "memory_db_path": str(cfg.memory.db_path),
            "state_db_path": str(cfg.state_db_path),
            "workspace_is_git": is_git_repo(cfg.workspace),
            "models_configured": [m.id for m in cfg.models],
            "flock_mode": cfg.flock.mode,
        }
        print(json.dumps(info, indent=2))
        return 0
    finally:
        agent.close()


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

    p_chat = sub.add_parser("chat", help="Interactive or one-shot chat")
    p_chat.add_argument("--message", "-m", default=None)
    p_chat.add_argument("--session", default=None)
    p_chat.add_argument("--model", default=None)
    p_chat.add_argument("--json", action="store_true")

    p_miss = sub.add_parser("mission", help="Run governed Plan -> Worktree -> Test -> Independent Review mission")
    p_miss.add_argument("objective")
    p_miss.add_argument("--test-cmd", default=None)
    p_miss.add_argument("--apply", action="store_true", help="Apply patch to base repo if validated and approved")
    p_miss.add_argument("--local-only", action="store_true")
    p_miss.add_argument("--json", action="store_true")

    p_demo = sub.add_parser("demo", help="Run deterministic Two-Task Learning + Flock + Rollback proof")
    p_demo.add_argument("--json", action="store_true")

    p_mem = sub.add_parser("memory", help="Inspect and maintain 6-tier memory.db")
    mem_sub = p_mem.add_subparsers(dest="mem_cmd", required=True)
    mem_sub.add_parser("stats")
    mem_sub.add_parser("verify")
    mem_sub.add_parser("compact")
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

    p_mod = sub.add_parser("models", help="List or discover OpenAI-compatible/Ollama models")
    mod_sub = p_mod.add_subparsers(dest="models_cmd", required=True)
    mod_sub.add_parser("list")
    p_md = mod_sub.add_parser("discover")
    p_md.add_argument("base_url")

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
    if args.command == "chat":
        return _cmd_chat(cfg, args)
    if args.command == "mission":
        return _cmd_mission(cfg, args)
    if args.command == "memory":
        return _cmd_memory(cfg, args)
    if args.command == "playbooks":
        return _cmd_playbooks(cfg, args)
    if args.command == "flock":
        return _cmd_flock(cfg, args)
    if args.command == "models":
        return _cmd_models(cfg, args)
    if args.command == "ui":
        return _cmd_ui(cfg, args)
    if args.command == "doctor":
        return _cmd_doctor(cfg)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
