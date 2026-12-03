"""Lean SQLite operational state store (state.db) for Kestrel v2."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from typing import Any
from uuid import uuid4

from ..security import redact_text, redact_value


@dataclass(frozen=True)
class ProjectProfile:
    id: str
    name: str
    root_path: str
    default_branch: str = "main"
    test_command: str = "pytest -q"
    lint_command: str = ""
    local_only: bool = False
    created_at: str = ""
    updated_at: str = ""


@dataclass(frozen=True)
class RunSummary:
    run_id: str
    project_id: str | None
    session_id: str
    objective: str
    mode: str
    status: str
    model_id: str
    worktree_path: str | None = None
    worktree_branch: str | None = None
    patch_diff: str = ""
    final_answer: str = ""
    total_cost_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    created_at: str = ""
    updated_at: str = ""


@dataclass(frozen=True)
class ApprovalRequest:
    approval_id: str
    run_id: str
    tool_name: str
    args: dict[str, Any]
    args_sha256: str
    risk_level: str
    status: str  # pending | approved | denied | executed
    reason: str = ""
    created_at: str = ""
    decided_at: str | None = None


def canonical_args_hash(tool_name: str, args: dict[str, Any]) -> str:
    payload = json.dumps({"tool": tool_name, "args": args}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class StateStore:
    """Disposable operational SQLite store: projects, runs, events, sessions, approvals, route_outcomes."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path) if str(db_path) != ":memory:" else Path(":memory:")
        self._lock = RLock()
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA synchronous = NORMAL")
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA busy_timeout = 5000")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS projects (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, root_path TEXT NOT NULL UNIQUE,
                    default_branch TEXT NOT NULL DEFAULT 'main', test_command TEXT NOT NULL DEFAULT 'pytest -q',
                    lint_command TEXT NOT NULL DEFAULT '', local_only INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY, project_id TEXT, session_id TEXT NOT NULL,
                    objective TEXT NOT NULL, mode TEXT NOT NULL DEFAULT 'chat',
                    status TEXT NOT NULL DEFAULT 'running', model_id TEXT NOT NULL DEFAULT '',
                    worktree_path TEXT, worktree_branch TEXT, patch_diff TEXT NOT NULL DEFAULT '',
                    final_answer TEXT NOT NULL DEFAULT '', total_cost_usd REAL NOT NULL DEFAULT 0.0,
                    input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_runs_status ON runs(status, created_at);
                CREATE TABLE IF NOT EXISTS run_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
                    kind TEXT NOT NULL, payload_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_run_events_run ON run_events(run_id, id);
                CREATE TABLE IF NOT EXISTS session_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL,
                    run_id TEXT, role TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_sess_msg ON session_messages(session_id, id);
                CREATE TABLE IF NOT EXISTS approvals (
                    approval_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, tool_name TEXT NOT NULL,
                    args_json TEXT NOT NULL, args_sha256 TEXT NOT NULL, risk_level TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending', reason TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL, decided_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_approvals_status ON approvals(status, run_id);
                CREATE TABLE IF NOT EXISTS route_outcomes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, project_id TEXT,
                    role TEXT NOT NULL, task_family TEXT NOT NULL, risk TEXT NOT NULL,
                    model_id TEXT NOT NULL, provider TEXT NOT NULL, family TEXT NOT NULL,
                    success INTEGER NOT NULL, validated INTEGER NOT NULL DEFAULT 0,
                    latency_ms REAL NOT NULL DEFAULT 0.0, cost_usd REAL NOT NULL DEFAULT 0.0,
                    input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_route_outcomes_lookup
                    ON route_outcomes(role, task_family, model_id, created_at);
                """
            )

    def upsert_project(
        self, root_path: Path | str, *, name: str | None = None, default_branch: str = "main",
        test_command: str = "pytest -q", lint_command: str = "", local_only: bool = False,
    ) -> ProjectProfile:
        resolved = str(Path(root_path).expanduser().resolve())
        now = datetime.now(UTC).isoformat()
        with self._lock, self._conn:
            row = self._conn.execute("SELECT * FROM projects WHERE root_path = ?", (resolved,)).fetchone()
            if row is None:
                proj_id = f"proj_{hashlib.sha256(resolved.encode('utf-8')).hexdigest()[:12]}"
                proj_name = name or Path(resolved).name
                self._conn.execute(
                    "INSERT INTO projects VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (proj_id, proj_name, resolved, default_branch, test_command, lint_command, int(local_only), now, now),
                )
            else:
                proj_id = str(row["id"])
                proj_name = name or str(row["name"])
                self._conn.execute(
                    "UPDATE projects SET name=?, default_branch=?, test_command=?, lint_command=?, local_only=?, updated_at=? WHERE id=?",
                    (proj_name, default_branch, test_command, lint_command, int(local_only), now, proj_id),
                )
            saved = self._conn.execute("SELECT * FROM projects WHERE id = ?", (proj_id,)).fetchone()
            assert saved is not None
            return _row_to_project(saved)

    def list_projects(self) -> list[ProjectProfile]:
        with self._lock:
            return [_row_to_project(r) for r in self._conn.execute("SELECT * FROM projects ORDER BY updated_at DESC").fetchall()]

    def create_run(
        self, *, objective: str, session_id: str, project_id: str | None = None,
        mode: str = "chat", model_id: str = "", run_id: str | None = None,
    ) -> RunSummary:
        rid = run_id or f"run_{uuid4().hex[:14]}"
        now = datetime.now(UTC).isoformat()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO runs(run_id, project_id, session_id, objective, mode, status, model_id, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'running', ?, ?, ?)",
                (rid, project_id, session_id, redact_text(objective), mode, model_id, now, now),
            )
            row = self._conn.execute("SELECT * FROM runs WHERE run_id = ?", (rid,)).fetchone()
            assert row is not None
            return _row_to_run(row)

    def update_run(
        self, run_id: str, *, status: str | None = None, model_id: str | None = None,
        worktree_path: str | None = None, worktree_branch: str | None = None,
        patch_diff: str | None = None, final_answer: str | None = None,
        add_cost_usd: float = 0.0, add_input_tokens: int = 0, add_output_tokens: int = 0,
    ) -> None:
        sets: list[str] = ["updated_at = ?"]
        params: list[Any] = [datetime.now(UTC).isoformat()]
        for col, val in (
            ("status", status), ("model_id", model_id),
            ("worktree_path", worktree_path), ("worktree_branch", worktree_branch),
            ("patch_diff", redact_text(patch_diff) if patch_diff is not None else None),
            ("final_answer", redact_text(final_answer) if final_answer is not None else None),
        ):
            if val is not None:
                sets.append(f"{col} = ?")
                params.append(val)
        for col, inc in (
            ("total_cost_usd", add_cost_usd), ("input_tokens", add_input_tokens), ("output_tokens", add_output_tokens)
        ):
            if inc:
                sets.append(f"{col} = {col} + ?")
                params.append(inc)
        params.append(run_id)
        with self._lock, self._conn:
            self._conn.execute(f"UPDATE runs SET {', '.join(sets)} WHERE run_id = ?", params)

    def get_run(self, run_id: str) -> RunSummary | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            return _row_to_run(row) if row is not None else None

    def list_runs(self, *, limit: int = 30) -> list[RunSummary]:
        with self._lock:
            return [_row_to_run(r) for r in self._conn.execute("SELECT * FROM runs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()]

    def append_event(self, run_id: str, kind: str, payload: dict[str, Any]) -> int:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO run_events(run_id, kind, payload_json, created_at) VALUES (?, ?, ?, ?)",
                (run_id, kind, json.dumps(redact_value(payload), sort_keys=True), datetime.now(UTC).isoformat()),
            )
            return int(cur.lastrowid or 0)

    def list_events(self, run_id: str, *, after_id: int = 0, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM run_events WHERE run_id = ? AND id > ? ORDER BY id ASC LIMIT ?",
                (run_id, after_id, limit),
            ).fetchall()
            return [
                {"id": int(r["id"]), "run_id": str(r["run_id"]), "kind": str(r["kind"]),
                 "payload": json.loads(r["payload_json"]), "created_at": str(r["created_at"])}
                for r in rows
            ]

    def append_session_message(self, session_id: str, role: str, content: str, *, run_id: str | None = None) -> int:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO session_messages(session_id, run_id, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
                (session_id, run_id, role, redact_text(content), datetime.now(UTC).isoformat()),
            )
            return int(cur.lastrowid or 0)

    def recent_session_messages(self, session_id: str, *, max_messages: int = 12, max_chars: int = 8_000) -> list[tuple[str, str]]:
        """Return bounded chronological (role, content) pairs for multi-turn conversation continuity."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT role, content FROM session_messages WHERE session_id = ? ORDER BY id DESC LIMIT ?",
                (session_id, max_messages),
            ).fetchall()
        out: list[tuple[str, str]] = []
        used = 0
        for row in rows:
            role, content = str(row["role"]), str(row["content"])
            if used + len(content) > max_chars and out:
                break
            out.append((role, content))
            used += len(content)
        out.reverse()
        return out

    def create_approval(
        self, *, run_id: str, tool_name: str, args: dict[str, Any], risk_level: str, reason: str = ""
    ) -> ApprovalRequest:
        aid = f"apr_{uuid4().hex[:14]}"
        digest = canonical_args_hash(tool_name, args)
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO approvals(approval_id, run_id, tool_name, args_json, args_sha256, risk_level, status, reason, created_at) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
                (aid, run_id, tool_name, json.dumps(redact_value(args), sort_keys=True), digest, risk_level, reason, datetime.now(UTC).isoformat()),
            )
            row = self._conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (aid,)).fetchone()
            assert row is not None
            return _row_to_approval(row)

    def get_approval(self, approval_id: str) -> ApprovalRequest | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
            return _row_to_approval(row) if row is not None else None

    def decide_approval(self, approval_id: str, *, approved: bool, reason: str = "") -> ApprovalRequest | None:
        now = datetime.now(UTC).isoformat()
        status = "approved" if approved else "denied"
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE approvals SET status=?, reason=COALESCE(NULLIF(?, ''), reason), decided_at=? WHERE approval_id=? AND status='pending'",
                (status, reason, now, approval_id),
            )
            row = self._conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
            return _row_to_approval(row) if row is not None else None

    def mark_approval_executed(self, approval_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("UPDATE approvals SET status='executed' WHERE approval_id = ?", (approval_id,))

    def list_approvals(self, *, status: str | None = None, run_id: str | None = None) -> list[ApprovalRequest]:
        clauses, params = [], []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if run_id is not None:
            clauses.append("run_id = ?")
            params.append(run_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            return [_row_to_approval(r) for r in self._conn.execute(f"SELECT * FROM approvals {where} ORDER BY created_at DESC LIMIT 100", params).fetchall()]

    def record_route_outcome(
        self, *, run_id: str, project_id: str | None, role: str, task_family: str, risk: str,
        model_id: str, provider: str, family: str, success: bool, validated: bool = False,
        latency_ms: float = 0.0, cost_usd: float = 0.0, input_tokens: int = 0, output_tokens: int = 0,
    ) -> int:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO route_outcomes VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (run_id, project_id, role, task_family, risk, model_id, provider, family,
                 int(success), int(validated), latency_ms, cost_usd, input_tokens, output_tokens, datetime.now(UTC).isoformat()),
            )
            return int(cur.lastrowid or 0)

    def list_route_outcomes(self, *, role: str | None = None, task_family: str | None = None, limit: int = 500) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if role is not None:
            clauses.append("role = ?")
            params.append(role)
        if task_family is not None:
            clauses.append("task_family = ?")
            params.append(task_family)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock:
            return [dict(r) for r in self._conn.execute(f"SELECT * FROM route_outcomes {where} ORDER BY id DESC LIMIT ?", params).fetchall()]

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def _row_to_project(r: sqlite3.Row) -> ProjectProfile:
    return ProjectProfile(
        id=str(r["id"]), name=str(r["name"]), root_path=str(r["root_path"]),
        default_branch=str(r["default_branch"]), test_command=str(r["test_command"]),
        lint_command=str(r["lint_command"]), local_only=bool(r["local_only"]),
        created_at=str(r["created_at"]), updated_at=str(r["updated_at"]),
    )


def _row_to_run(r: sqlite3.Row) -> RunSummary:
    return RunSummary(
        run_id=str(r["run_id"]), project_id=str(r["project_id"]) if r["project_id"] is not None else None,
        session_id=str(r["session_id"]), objective=str(r["objective"]), mode=str(r["mode"]),
        status=str(r["status"]), model_id=str(r["model_id"]),
        worktree_path=str(r["worktree_path"]) if r["worktree_path"] is not None else None,
        worktree_branch=str(r["worktree_branch"]) if r["worktree_branch"] is not None else None,
        patch_diff=str(r["patch_diff"]), final_answer=str(r["final_answer"]),
        total_cost_usd=float(r["total_cost_usd"]), input_tokens=int(r["input_tokens"]),
        output_tokens=int(r["output_tokens"]), created_at=str(r["created_at"]), updated_at=str(r["updated_at"]),
    )


def _row_to_approval(r: sqlite3.Row) -> ApprovalRequest:
    return ApprovalRequest(
        approval_id=str(r["approval_id"]), run_id=str(r["run_id"]), tool_name=str(r["tool_name"]),
        args=json.loads(r["args_json"]), args_sha256=str(r["args_sha256"]),
        risk_level=str(r["risk_level"]), status=str(r["status"]), reason=str(r["reason"]),
        created_at=str(r["created_at"]), decided_at=str(r["decided_at"]) if r["decided_at"] is not None else None,
    )
