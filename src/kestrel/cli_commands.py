"""Subcommand handlers for Kestrel v2 CLI (`init`, `approvals`, `policy`, `memory`, `playbooks`, `flock`, `models`, `mcp`, `doctor`)."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.table import Table

from . import __version__
from .config import (
    KestrelConfig,
    ModelSpec,
    ProviderKind,
    default_mock_model,
    save_config_toml,
)
from .llm import discover_models
from .memory import MemoryLayer, RetrievalQuery
from .runtime import KestrelAgent
from .tools import is_git_repo

console = Console()

_LOCAL_PROBES: tuple[tuple[str, str], ...] = (
    ("ollama", "http://127.0.0.1:11434/v1"),
    ("lmstudio", "http://127.0.0.1:1234/v1"),
)


def cmd_init(cfg: KestrelConfig, args: argparse.Namespace) -> int:
    """Create `~/.kestrel/config.toml` from detected env keys and optional local Ollama/LM Studio probe."""
    target = cfg.home_dir / "config.toml"
    if target.exists() and not args.force:
        msg = f"Config already exists at {target} (pass --force to overwrite)."
        if args.json:
            print(json.dumps({"ok": False, "path": str(target), "message": msg}, indent=2))
        else:
            console.print(f"[yellow]{msg}[/yellow]")
        return 1

    models: list[ModelSpec] = [m for m in cfg.models if m.provider != "mock"]
    probed: list[dict[str, Any]] = []
    if not args.no_probe:
        for label, url in _LOCAL_PROBES:
            try:
                found = discover_models(url, timeout=0.8)
            except Exception:
                continue
            probed.append({"runtime": label, "base_url": url, "models": found})
            if found:
                mid = f"{label}-{found[0].split(':')[0].replace('/', '-')}"
                if not any(m.id == mid for m in models):
                    models.append(
                        ModelSpec(
                            id=mid,
                            provider="openai_compat",
                            model=found[0],
                            base_url=url,
                            local=True,
                            quality_prior=0.78,
                        )
                    )
    if not models:
        models.append(default_mock_model())

    new_cfg = replace(cfg, models=tuple(models), default_model_id=models[0].id)
    written = save_config_toml(new_cfg, target)
    payload = {
        "ok": True,
        "path": str(written),
        "default_model": new_cfg.default_model_id,
        "models": [m.id for m in new_cfg.models],
        "probed_local": probed,
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        console.print(f"[bold green]Initialized Kestrel v2 config:[/bold green] {written}")
        console.print(f"Default model: [bold]{new_cfg.default_model_id}[/bold] ({len(new_cfg.models)} model(s) configured)")
        console.print("Next: run [bold]kestrel doctor[/bold], [bold]kestrel demo[/bold], or [bold]kestrel chat[/bold].")
    return 0


def cmd_approvals(cfg: KestrelConfig, args: argparse.Namespace) -> int:
    agent = KestrelAgent(cfg)
    try:
        status = None if args.status == "all" else args.status
        items = agent.state.list_approvals(status=status)
        if args.json:
            print(json.dumps([a.__dict__ for a in items], indent=2))
            return 0
        if not items:
            console.print("No matching approvals.")
            return 0
        table = Table(title=f"Approvals ({args.status})")
        table.add_column("ID")
        table.add_column("Status")
        table.add_column("Tool")
        table.add_column("Risk")
        table.add_column("Args SHA256")
        for a in items:
            table.add_row(a.approval_id, a.status, a.tool_name, a.risk_level, a.args_sha256[:12])
        console.print(table)
        return 0
    finally:
        agent.close()


def cmd_decide_approval(cfg: KestrelConfig, args: argparse.Namespace, *, approved: bool) -> int:
    agent = KestrelAgent(cfg)
    try:
        res = agent.execute_approval(args.approval_id, approved=approved, reason=args.reason)
        if res is None:
            console.print(f"[red]Approval not found:[/red] {args.approval_id}")
            return 1
        updated = agent.state.get_approval(args.approval_id)
        out = {
            "approval_id": args.approval_id,
            "status": updated.status if updated else ("approved" if approved else "denied"),
            "tool_name": res.tool_name,
            "ok": res.ok,
            "output": res.output,
            "error": res.error,
        }
        if args.json:
            print(json.dumps(out, indent=2))
        else:
            console.print(
                f"Approval [bold]{args.approval_id}[/bold] -> {out['status']} · tool={res.tool_name} · ok={res.ok}"
            )
            if res.output:
                console.print(res.output[:800])
            if res.error:
                console.print(f"[yellow]error:[/yellow] {res.error}")
        return 0 if (res.ok or not approved) else 1
    finally:
        agent.close()


def cmd_policy(cfg: KestrelConfig, args: argparse.Namespace) -> int:
    agent = KestrelAgent(cfg)
    try:
        if args.policy_cmd == "list":
            rows = agent.memory.list_records(layer=MemoryLayer.POLICY, include_inactive=args.all, limit=100)
            if args.json:
                print(json.dumps([{"id": r.id, "title": r.title, "content": r.content, "active": r.active} for r in rows], indent=2))
                return 0
            for r in rows:
                state = "active" if r.active else "inactive"
                console.print(f"{r.id}  [{state}]  [bold]{r.title}[/bold]: {r.content}")
            if not rows:
                console.print("(no policy rules configured)")
            return 0

        if args.policy_cmd == "add":
            confirmed = bool(args.yes)
            if not confirmed:
                if sys.stdin.isatty():
                    try:
                        ans = input(f"Confirm adding Policy rule '{args.title}'? [y/N]: ").strip().lower()
                        confirmed = ans in {"y", "yes"}
                    except EOFError:
                        confirmed = False
            dec = agent.learning.add_policy_rule(
                title=args.title,
                rule=args.rule,
                approved_by_user=confirmed,
            )
            if args.json:
                print(json.dumps({"accepted": dec.accepted, "record_id": dec.record_id, "reason": dec.reason}, indent=2))
            else:
                style = "green" if dec.accepted else "red"
                console.print(f"[{style}]{dec.reason}[/{style}]" + (f" ({dec.record_id})" if dec.record_id else ""))
            return 0 if dec.accepted else 1
        return 1
    finally:
        agent.close()


def cmd_memory(cfg: KestrelConfig, args: argparse.Namespace) -> int:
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
        elif args.mem_cmd == "import-md":
            ids = agent.learning.import_markdown_dir(Path(args.directory), project_id=agent.project_id)
            console.print(f"Imported {len(ids)} Markdown note(s) as untrusted episodic records.")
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


def cmd_playbooks(cfg: KestrelConfig, args: argparse.Namespace) -> int:
    agent = KestrelAgent(cfg)
    try:
        if args.pb_cmd == "list":
            rows = agent.memory.list_records(
                layer=MemoryLayer.PROCEDURAL, include_inactive=args.all, limit=100
            )
            for r in rows:
                if r.playbook_status is None:
                    continue
                console.print(
                    f"{r.id}  [{r.playbook_status.value:11s}]  +{r.helpful_count}/-{r.harmful_count}  {r.title}"
                )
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


def cmd_flock(cfg: KestrelConfig, args: argparse.Namespace) -> int:
    agent = KestrelAgent(cfg)
    try:
        if args.flock_cmd == "preview":
            roles = agent.router.route_mission_roles(
                args.objective, local_only=True if args.local_only else None
            )
            for role, dec in roles.items():
                console.print(
                    f"[bold]{role.value:10s}[/bold] -> {dec.selected.id} ({dec.selected.resolved_family()}) · {dec.reason}"
                )
                for rej in dec.rejected:
                    console.print(f"   [dim]rejected {rej.model_id}: {', '.join(rej.reasons)}[/dim]")
        elif args.flock_cmd == "outcomes":
            print(json.dumps(agent.state.list_route_outcomes(limit=50), indent=2))
        return 0
    finally:
        agent.close()


def cmd_models(cfg: KestrelConfig, args: argparse.Namespace) -> int:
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
        for mid in discover_models(args.base_url):
            print(mid)
        return 0
    if args.models_cmd == "add":
        provider: ProviderKind = args.provider
        spec = ModelSpec(
            id=args.id,
            provider=provider,
            model=args.model,
            base_url=args.base_url,
            api_key_env=args.api_key_env,
            local=bool(args.local),
            family=args.family or "",
            quality_prior=float(args.quality_prior),
        )
        updated = [m for m in cfg.models if m.id != spec.id and m.provider != "mock"]
        updated.append(spec)
        default_id = spec.id if args.set_default or cfg.default_model_id == "mock-local" else cfg.default_model_id
        new_cfg = replace(cfg, models=tuple(updated), default_model_id=default_id)
        written = save_config_toml(new_cfg)
        console.print(f"Saved model [bold]{spec.id}[/bold] ({spec.provider}/{spec.model}) to {written}")
        return 0
    return 1


def cmd_mcp(cfg: KestrelConfig, args: argparse.Namespace) -> int:
    agent = KestrelAgent(cfg)
    try:
        tools = []
        for name in agent.tools.names():
            if name.startswith("mcp."):
                t = agent.tools.get(name)
                if t is not None:
                    tools.append({"name": t.spec.name, "description": t.spec.description, "risk": t.spec.risk.value})
        payload = {
            "servers": [
                {"name": s.name, "command": s.command, "args": list(s.args), "enabled": s.enabled, "read_only": s.read_only}
                for s in cfg.mcp_servers
            ],
            "tools": tools,
        }
        if args.json:
            print(json.dumps(payload, indent=2))
            return 0
        if not cfg.mcp_servers:
            console.print("No MCP servers configured. Add [[mcp_servers]] blocks to config.toml.")
            return 0
        table = Table(title="MCP Tools")
        table.add_column("Tool")
        table.add_column("Risk")
        table.add_column("Description")
        for item in tools:
            table.add_row(item["name"], item["risk"], item["description"][:80])
        console.print(table)
        return 0
    finally:
        agent.close()


def cmd_doctor(cfg: KestrelConfig) -> int:
    agent = KestrelAgent(cfg)
    try:
        mem_stats = agent.memory.stats()
        mcp_tools = [n for n in agent.tools.names() if n.startswith("mcp.")]
        info = {
            "version": __version__,
            "python": sys.version.split()[0],
            "sqlite_version": sqlite3.sqlite_version,
            "sqlite_vec_enabled": mem_stats["sqlite_vec_enabled"],
            "memory_db_ok": agent.memory.verify(),
            "memory_db_path": str(cfg.memory.db_path),
            "state_db_path": str(cfg.state_db_path),
            "config_path": str(cfg.home_dir / "config.toml"),
            "workspace_is_git": is_git_repo(cfg.workspace),
            "models_configured": [m.id for m in cfg.models],
            "mcp_tools": mcp_tools,
            "pending_approvals": len(agent.state.list_approvals(status="pending")),
            "flock_mode": cfg.flock.mode,
        }
        print(json.dumps(info, indent=2))
        return 0
    finally:
        agent.close()
