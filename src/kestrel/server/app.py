"""Thin FastAPI server exposing Kestrel v2 streaming chat, missions, approvals, 6-tier memory, MCP, and Flock."""

from __future__ import annotations

import json
import queue
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel

from .. import __version__
from ..config import KestrelConfig, load_config
from ..memory import MemoryLayer, RetrievalQuery
from ..runtime import KestrelAgent, run_flagship_demo

_UI_HTML = Path(__file__).resolve().parents[1] / "ui" / "index.html"


class ChatBody(BaseModel):
    message: str
    session_id: str | None = None
    model_id: str | None = None


class MissionBody(BaseModel):
    objective: str
    test_command: str | None = None
    apply_on_approve: bool = False
    local_only: bool | None = None


class ApprovalDecisionBody(BaseModel):
    approved: bool
    reason: str = ""


class RollbackBody(BaseModel):
    reason: str = "ui_rollback"


class PolicyBody(BaseModel):
    title: str
    rule: str
    approved_by_user: bool = False


class ImportMdBody(BaseModel):
    directory: str


class FlockPreviewBody(BaseModel):
    objective: str
    local_only: bool | None = None


def _sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _serialize_chat(out: Any) -> dict[str, Any]:
    return {
        "run_id": out.run_id,
        "session_id": out.session_id,
        "answer": out.answer,
        "stop_reason": out.stop_reason,
        "model_id": out.model_id,
        "pending_approval_id": out.pending_approval_id,
        "cost_usd": out.cost_usd,
        "matched_playbooks": [
            {"id": mp.record.id, "title": mp.record.title, "reasons": list(mp.reasons)}
            for mp in (out.context.matched_playbooks if out.context else ())
        ],
        "memory_hits": len(out.context.hits) if out.context else 0,
    }


def create_app(config: KestrelConfig | None = None, *, agent: KestrelAgent | None = None) -> FastAPI:
    cfg = config or load_config()
    runtime = agent or KestrelAgent(cfg)
    app = FastAPI(title="Kestrel v2 Workbench", version=__version__)

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        if _UI_HTML.is_file():
            return HTMLResponse(_UI_HTML.read_text(encoding="utf-8"))
        return HTMLResponse("<h1>Kestrel v2 API Running</h1>")

    @app.get("/api/status")
    def status() -> dict[str, Any]:
        mcp_tools = [n for n in runtime.tools.names() if n.startswith("mcp.")]
        return {
            "version": __version__,
            "workspace": str(runtime.config.workspace),
            "project_id": runtime.project_id,
            "flock_mode": runtime.config.flock.mode,
            "pending_approvals": len(runtime.state.list_approvals(status="pending")),
            "mcp_tool_count": len(mcp_tools),
            "models": [
                {
                    "id": m.id,
                    "provider": m.provider,
                    "model": m.model,
                    "local": m.local,
                    "family": m.resolved_family(),
                    "quality_prior": m.quality_prior,
                }
                for m in runtime.config.models
            ],
            "memory": runtime.memory.stats(),
        }

    @app.post("/api/chat")
    def chat(body: ChatBody) -> dict[str, Any]:
        out = runtime.chat(body.message, session_id=body.session_id, model_id=body.model_id)
        return _serialize_chat(out)

    @app.post("/api/chat/stream")
    def chat_stream(body: ChatBody) -> StreamingResponse:
        events: queue.Queue[tuple[str, dict[str, Any]] | None] = queue.Queue()

        def worker() -> None:
            try:
                out = runtime.chat(
                    body.message,
                    session_id=body.session_id,
                    model_id=body.model_id,
                    on_token=lambda tok: events.put(("token", {"token": tok})),
                    on_event=lambda kind, payload: events.put(("runtime", {"kind": kind, "payload": payload})),
                )
                events.put(("done", _serialize_chat(out)))
            except Exception as exc:
                events.put(("error", {"error": f"{type(exc).__name__}: {exc}"}))
            finally:
                events.put(None)

        threading.Thread(target=worker, daemon=True).start()

        def gen() -> Iterator[str]:
            while True:
                item = events.get()
                if item is None:
                    break
                ev, data = item
                yield _sse(ev, data)

        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.post("/api/missions")
    def mission(body: MissionBody) -> dict[str, Any]:
        out = runtime.run_mission(
            body.objective,
            test_command=body.test_command,
            apply_on_approve=body.apply_on_approve,
            local_only=body.local_only,
        )
        return {
            "run_id": out.run_id,
            "objective": out.objective,
            "status": out.status,
            "plan": out.plan,
            "diff": out.diff,
            "validation_passed": out.validation_passed,
            "validation_output": out.validation_output,
            "review_verdict": out.review_verdict,
            "review_notes": out.review_notes,
            "applied_to_repo": out.applied_to_repo,
            "routes": out.routes,
            "tool_calls_count": out.tool_calls_count,
            "cost_usd": out.cost_usd,
            "promoted": [
                {
                    "accepted": p.accepted,
                    "layer": p.target_layer.value if p.target_layer else None,
                    "record_id": p.record_id,
                    "reason": p.reason,
                }
                for p in out.promoted
            ],
        }

    @app.get("/api/runs")
    def runs(limit: int = 25) -> list[dict[str, Any]]:
        return [r.__dict__ for r in runtime.state.list_runs(limit=limit)]

    @app.get("/api/runs/{run_id}/events")
    def run_events(run_id: str) -> list[dict[str, Any]]:
        return runtime.state.list_events(run_id)

    @app.get("/api/approvals")
    def approvals(status: str | None = "pending") -> list[dict[str, Any]]:
        return [a.__dict__ for a in runtime.state.list_approvals(status=status)]

    @app.post("/api/approvals/{approval_id}")
    def decide_approval(approval_id: str, body: ApprovalDecisionBody) -> dict[str, Any]:
        res = runtime.execute_approval(approval_id, approved=body.approved, reason=body.reason)
        if res is None:
            raise HTTPException(status_code=404, detail="Approval not found")
        updated = runtime.state.get_approval(approval_id)
        payload = updated.__dict__ if updated is not None else {"approval_id": approval_id}
        return {
            **payload,
            "tool_result": {
                "tool_name": res.tool_name,
                "ok": res.ok,
                "output": res.output,
                "error": res.error,
            },
        }

    @app.get("/api/memory")
    def list_memory(layer: str | None = None, include_inactive: bool = False, limit: int = 80) -> list[dict[str, Any]]:
        sel_layer = MemoryLayer(layer) if layer else None
        records = runtime.memory.list_records(
            layer=sel_layer,
            include_inactive=include_inactive,
            limit=limit,
        )
        return [_serialize_record(r) for r in records]

    @app.get("/api/memory/search")
    def search_memory(q: str, k: int = 8, layer: str | None = None) -> list[dict[str, Any]]:
        layers = (MemoryLayer(layer),) if layer else tuple(MemoryLayer)
        hits = runtime.memory.search(
            RetrievalQuery(query=q, layers=layers, k=k, project_id=runtime.project_id)
        )
        return [
            {
                "score": h.score,
                "lexical_score": h.lexical_score,
                "vector_score": h.vector_score,
                "record": _serialize_record(h.record),
            }
            for h in hits
        ]

    @app.get("/api/memory/activations")
    def memory_activations(record_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        return runtime.memory.list_activations(record_id, limit=limit)

    @app.post("/api/memory/policy")
    def create_policy(body: PolicyBody) -> dict[str, Any]:
        dec = runtime.learning.add_policy_rule(
            title=body.title,
            rule=body.rule,
            approved_by_user=body.approved_by_user,
        )
        if not dec.accepted:
            raise HTTPException(status_code=403, detail=dec.reason)
        return {
            "accepted": dec.accepted,
            "record_id": dec.record_id,
            "layer": dec.target_layer.value if dec.target_layer else None,
            "reason": dec.reason,
        }

    @app.post("/api/memory/import-md")
    def import_markdown(body: ImportMdBody) -> dict[str, Any]:
        try:
            ids = runtime.learning.import_markdown_dir(Path(body.directory), project_id=runtime.project_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"imported_count": len(ids), "record_ids": ids}

    @app.post("/api/memory/playbooks/{record_id}/rollback")
    def rollback_playbook(record_id: str, body: RollbackBody) -> dict[str, Any]:
        ok = runtime.learning.rollback_playbook(record_id, reason=body.reason)
        if not ok:
            raise HTTPException(status_code=404, detail="Record not found")
        return {"ok": True, "record_id": record_id, "status": "rolled_back"}

    @app.get("/api/memory/playbooks/{record_id}/skill")
    def export_skill(record_id: str) -> dict[str, Any]:
        try:
            md = runtime.learning.export_playbook_skill_md(record_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"record_id": record_id, "skill_md": md}

    @app.get("/api/mcp")
    def list_mcp() -> dict[str, Any]:
        tools = []
        for name in runtime.tools.names():
            if name.startswith("mcp."):
                t = runtime.tools.get(name)
                if t is not None:
                    tools.append(
                        {"name": t.spec.name, "description": t.spec.description, "risk": t.spec.risk.value}
                    )
        return {
            "servers": [
                {
                    "name": s.name,
                    "command": s.command,
                    "args": list(s.args),
                    "enabled": s.enabled,
                    "read_only": s.read_only,
                }
                for s in runtime.config.mcp_servers
            ],
            "tools": tools,
        }

    @app.post("/api/flock/preview")
    def flock_preview(body: FlockPreviewBody) -> dict[str, Any]:
        roles = runtime.router.route_mission_roles(body.objective, local_only=body.local_only)
        return {
            role.value: {
                "selected": dec.selected.id,
                "family": dec.selected.resolved_family(),
                "mode": dec.mode,
                "reason": dec.reason,
                "scores": [s.__dict__ for s in dec.scores],
                "rejected": [{"model_id": r.model_id, "reasons": list(r.reasons)} for r in dec.rejected],
            }
            for role, dec in roles.items()
        }

    @app.get("/api/flock/outcomes")
    def flock_outcomes(limit: int = 100) -> list[dict[str, Any]]:
        return runtime.state.list_route_outcomes(limit=limit)

    @app.post("/api/demo")
    def trigger_demo() -> dict[str, Any]:
        return run_flagship_demo()

    return app


def _serialize_record(r: Any) -> dict[str, Any]:
    return {
        "id": r.id,
        "layer": r.layer.value,
        "kind": r.kind.value,
        "title": r.title,
        "content": r.content,
        "confidence": r.confidence,
        "active": r.active,
        "promotion_status": r.promotion_status,
        "playbook_status": r.playbook_status.value if r.playbook_status else None,
        "helpful_count": r.helpful_count,
        "harmful_count": r.harmful_count,
        "retrieval_count": r.retrieval_count,
        "created_at": r.created_at.isoformat(),
    }
