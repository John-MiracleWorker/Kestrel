"""Lean 5-table SQLite operational state store (state.db) for Kestrel v2."""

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
    status: str  # pending | approved | denied
    reason: str = ""
    created_at: str = ""
    decided_at: str | None = None


def canonical_args_hash(tool_name: str, args: dict[str, Any]) -> str:
    payload = json.dumps({"tool": tool_name, "args": args}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class StateStore:
    """Disposable operational SQLite store: projects, runs, events, approvals, route_outcomes."""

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
                    id             TEXT PRIMARY KEY,
                    name           TEXT NOT NULL,
                    root_path      TEXT NOT NULL UNIQUE,
                    default_branch TEXT NOT NULL DEFAULT 'main',
                    test_command   TEXT NOT NULL DEFAULT 'pytest -q',
                    lint_command   TEXT NOT NULL DEFAULT '',
                    local_only     INTEGER NOT NULL DEFAULT 0,
                    created_at     TEXT NOT NULL,
                    updated_at     TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS runs (
                    run_id          TEXT PRIMARY KEY,
                    project_id      TEXT,
                    session_id      TEXT NOT NULL,
                    objective       TEXT NOT NULL,
                    mode            TEXT NOT NULL DEFAULT 'chat',
                    status          TEXT NOT NULL DEFAULT 'running',
                    model_id        TEXT NOT NULL DEFAULT '',
                    worktree_path   TEXT,
                    worktree_branch TEXT,
                    patch_diff      TEXT NOT NULL DEFAULT '',
                    final_answer    TEXT NOT NULL DEFAULT '',
                    total_cost_usd  REAL NOT NULL DEFAULT 0.0,
                    input_tokens    INTEGER NOT NULL DEFAULT 0,
                    output_tokens   INTEGER NOT NULL DEFAULT 0,
                    created_at      TEXT NOT NULL,
                    updated_at      TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_runs_status ON runs(status, created_at);

                CREATE TABLE IF NOT EXISTS run_events (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id       TEXT NOT NULL,
                    kind         TEXT NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    created_at   TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_run_events_run ON run_events(run_id, id);

                CREATE TABLE IF NOT EXISTS approvals (
                    approval_id TEXT PRIMARY KEY,
                    run_id      TEXT NOT NULL,
                    tool_name   TEXT NOT NULL,
                    args_json   TEXT NOT NULL,
                    args_sha256 TEXT NOT NULL,
                    risk_level  TEXT NOT NULL,
                    status      TEXT NOT NULL DEFAULT 'pending',
                    reason      TEXT NOT NULL DEFAULT '',
                    created_at  TEXT NOT NULL,
                    decided_at  TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_approvals_status ON approvals(status, run_id);

                CREATE TABLE IF NOT EXISTS route_outcomes (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id        TEXT NOT NULL,
                    project_id    TEXT,
                    role          TEXT NOT NULL,
                    task_family   TEXT NOT NULL,
                    risk          TEXT NOT NULL,
                    model_id      TEXT NOT NULL,
                    provider      TEXT NOT NULL,
                    family        TEXT NOT NULL,
                    success       INTEGER NOT NULL,
                    validated     INTEGER NOT NULL DEFAULT 0,
                    latency_ms    REAL NOT NULL DEFAULT 0.0,
                    cost_usd      REAL NOT NULL DEFAULT 0.0,
                    input_tokens  INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    created_at    TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_route_outcomes_lookup
                    ON route_outcomes(role, task_family, model_id, created_at);
                """
            )

    # --- Projects ---

    def upsert_project(
        self,
        root_path: Path | str,
        *,
        name: str | None = None,
        default_branch: str = "main",
        test_command: str = "pytest -q",
        lint_command: str = "",
        local_only: bool = False,
    ) -> ProjectProfile:
        resolved = str(Path(root_path).expanduser().resolve())
        now = datetime.now(UTC).isoformat()
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT * FROM projects WHERE root_path = ?", (resolved,)
            ).fetchone()
            if row is None:
                proj_id = f"proj_{hashlib.sha256(resolved.encode('utf-8')).hexdigest()[:12]}"
                proj_name = name or Path(resolved).name
                self._conn.execute(
                    """
                    INSERT INTO projects(id, name, root_path, default_branch, test_command, lint_command, local_only, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (proj_id, proj_name, resolved, default_branch, test_command, lint_command, 1 if local_only else 0, now, now),
                )
            else:
                proj_id = str(row["id"])
                proj_name = name or str(row["name"])
                self._conn.execute(
                    """
                    UPDATE projects
                    SET name = ?, default_branch = ?, test_command = ?, lint_command = ?, local_only = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (proj_name, default_branch, test_command, lint_command, 1 if local_only else 0, now, proj_id),
                )
            saved = self._conn.execute("SELECT * FROM projects WHERE id = ?", (proj_id,)).fetchone()
            assert saved is not None
            return _row_to_project(saved)

    def list_projects(self) -> list[ProjectProfile]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM projects ORDER BY updated_at DESC").fetchall()
            return [_row_to_project(r) for r in rows]

    # --- Runs & Events ---

    def create_run(
        self,
        *,
        objective: str,
        session_id: str,
        project_id: str | None = None,
        mode: str = "chat",
        model_id: str = "",
        run_id: str | None = None,
    ) -> RunSummary:
        rid = run_id or f"run_{uuid4().hex[:14]}"
        now = datetime.now(UTC).isoformat()
        clean_obj = redact_text(objective)
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO runs(run_id, project_id, session_id, objective, mode, status, model_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 'running', ?, ?, ?)
                """,
                (rid, project_id, session_id, clean_obj, mode, model_id, now, now),
            )
            row = self._conn.execute("SELECT * FROM runs WHERE run_id = ?", (rid,)).fetchone()
            assert row is not None
            return _row_to_run(row)

    def update_run(
        self,
        run_id: str,
        *,
        status: str | None = None,
        model_id: str | None = None,
        worktree_path: str | None = None,
        worktree_branch: str | None = None,
        patch_diff: str | None = None,
        final_answer: str | None = None,
        add_cost_usd: float = 0.0,
        add_input_tokens: int = 0,
        add_output_tokens: int = 0,
    ) -> None:
        now = datetime.now(UTC).isoformat()
        sets = ["updated_at = ?"]
        params: list[Any] = [now]
        if status is not None:
            sets.append("status = ?")
            params.append(status)
        if model_id is not None:
            sets.append("model_id = ?")
            params.append(model_id)
        if worktree_path is not None:
            sets.append("worktree_path = ?")
            params.append(worktree_path)
        if worktree_branch is not None:
            sets.append("worktree_branch = ?")
            params.append(worktree_branch)
        if patch_diff is not None:
            sets.append("patch_diff = ?")
            params.append(redact_text(patch_diff))
        if final_answer is not None:
            sets.append("final_answer = ?")
            params.append(redact_text(final_answer))
        if add_cost_usd:
            sets.append("total_cost_usd = total_cost_usd + ?")
            params.append(add_cost_usd)
        if add_input_tokens:
            sets.append("input_tokens = input_tokens + ?")
            params.append(add_input_tokens)
        if add_output_tokens:
            sets.append("output_tokens = output_tokens + ?")
            params.append(add_output_tokens)
        params.append(run_id)
        with self._lock, self._conn:
            self._conn.execute(f"UPDATE runs SET {', '.join(sets)} WHERE run_id = ?", params)

    def get_run(self, run_id: str) -> RunSummary | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            return _row_to_run(row) if row is not None else None

    def list_runs(self, *, limit: int = 30) -> list[RunSummary]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM runs ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [_row_to_run(r) for r in rows]

    def append_event(self, run_id: str, kind: str, payload: dict[str, Any]) -> int:
        now = datetime.now(UTC).isoformat()
        clean = redact_value(payload)
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO run_events(run_id, kind, payload_json, created_at) VALUES (?, ?, ?, ?)",
                (run_id, kind, json.dumps(clean, sort_keys=True), now),
            )
            return int(cur.lastrowid or 0)

    def list_events(self, run_id: str, *, after_id: int = 0, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM run_events WHERE run_id = ? AND id > ? ORDER BY id ASC LIMIT ?",
                (run_id, after_id, limit),
            ).fetchall()
            return [
                {
                    "id": int(r["id"]),
                    "run_id": str(r["run_id"]),
                    "kind": str(r["kind"]),
                    "payload": json.loads(r["payload_json"]),
                    "created_at": str(r["created_at"]),
                }
                for r in rows
            ]

    # --- Exact-Call Approvals ---

    def create_approval(
        self,
        *,
        run_id: str,
        tool_name: str,
        args: dict[str, Any],
        risk_level: str,
        reason: str = "",
    ) -> ApprovalRequest:
        aid = f"apr_{uuid4().hex[:14]}"
        digest = canonical_args_hash(tool_name, args)
        now = datetime.now(UTC).isoformat()
        clean_args = redact_value(args)
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO approvals(approval_id, run_id, tool_name, args_json, args_sha256, risk_level, status, reason, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (aid, run_id, tool_name, json.dumps(clean_args, sort_keys=True), digest, risk_level, reason, now),
            )
            row = self._conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (aid,)).fetchone()
            assert row is not None
            return _row_to_approval(row)

    def decide_approval(self, approval_id: str, *, approved: bool, reason: str = "") -> ApprovalRequest | None:
        now = datetime.now(UTC).isoformat()
        status = "approved" if approved else "denied"
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE approvals
                SET status = ?, reason = COALESCE(NULLIF(?, ''), reason), decided_at = ?
                WHERE approval_id = ? AND status = 'pending'
                """,
                (status, reason, now, approval_id),
            )
            row = self._conn.execute(
                "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
            ).fetchone()
            return _row_to_approval(row) if row is not None else None

    def list_approvals(self, *, status: str | None = None, run_id: str | None = None) -> list[ApprovalRequest]:
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if run_id is not None:
            clauses.append("run_id = ?")
            params.append(run_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM approvals {where} ORDER BY created_at DESC LIMIT 100", params
            ).fetchall()
            return [_row_to_approval(r) for r in rows]

    # --- Adaptive Flock Route Outcomes ---

    def record_route_outcome(
        self,
        *,
        run_id: str,
        project_id: str | None,
        role: str,
        task_family: str,
        risk: str,
        model_id: str,
        provider: str,
        family: str,
        success: bool,
        validated: bool = False,
        latency_ms: float = 0.0,
        cost_usd: float = 0.0,
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> int:
        now = datetime.now(UTC).isoformat()
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO route_outcomes (
                    run_id, project_id, role, task_family, risk, model_id, provider, family,
                    success, validated, latency_ms, cost_usd, input_tokens, output_tokens, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    project_id,
                    role,
                    task_family,
                    risk,
                    model_id,
                    provider,
                    family,
                    1 if success else 0,
                    1 if validated else 0,
                    latency_ms,
                    cost_usd,
                    input_tokens,
                    output_tokens,
                    now,
                ),
            )
            return int(cur.lastrowid or 0)

    def list_route_outcomes(
        self,
        *,
        role: str | None = None,
        task_family: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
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
            rows = self._conn.execute(
                f"SELECT * FROM route_outcomes {where} ORDER BY id DESC LIMIT ?", params
            ).fetchall()
            return [dict(r) for r in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def _row_to_project(row: sqlite3.Row) -> ProjectProfile:
    return ProjectProfile(
        id=str(row["id"]),
        name=str(row["name"]),
        root_path=str(row["root_path"]),
        default_branch=str(row["default_branch"]),
        test_command=str(row["test_command"]),
        lint_command=str(row["lint_command"]),
        local_only=bool(row["local_only"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _row_to_run(row: sqlite3.Row) -> RunSummary:
    return RunSummary(
        run_id=str(row["run_id"]),
        project_id=str(row["project_id"]) if row["project_id"] is not None else None,
        session_id=str(row["session_id"]),
        objective=str(row["objective"]),
        mode=str(row["mode"]),
        status=str(row["status"]),
        model_id=str(row["model_id"]),
        worktree_path=str(row["worktree_path"]) if row["worktree_path"] is not None else None,
        worktree_branch=str(row["worktree_branch"]) if row["worktree_branch"] is not None else None,
        patch_diff=str(row["patch_diff"]),
        final_answer=str(row["final_answer"]),
        total_cost_usd=float(row["total_cost_usd"]),
        input_tokens=int(row["input_tokens"]),
        output_tokens=int(row["output_tokens"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _row_to_approval(row: sqlite3.Row) -> ApprovalRequest:
    return ApprovalRequest(
        approval_id=str(row["approval_id"]),
        run_id=str(row["run_id"]),
        tool_name=str(row["tool_name"]),
        args=json.loads(row["args_json"]),
        args_sha256=str(row["args_sha256"]),
        risk_level=str(row["risk_level"]),
        status=str(row["status"]),
        reason=str(row["reason"]),
        created_at=str(row["created_at"]),
        decided_at=str(row["decided_at"]) if row["decided_at"] is not None else None,
    )
