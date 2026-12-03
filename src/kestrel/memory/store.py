"""Unified SQLite-backed 6-tier memory store (FTS5 BM25 + sqlite-vec / NumPy hybrid search)."""

from __future__ import annotations

import json
import re
import sqlite3
import struct
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import RLock
from typing import Any

import numpy as np

from ..security import redact_text, redact_value
from .embeddings import Embedder, normalize_vector
from .models import (
    DEFAULT_LAYER_POLICIES,
    EvidenceRef,
    LayerPolicy,
    MemoryHit,
    MemoryKind,
    MemoryLayer,
    MemoryRecord,
    PlaybookStatus,
    PlaybookTrigger,
    RetrievalQuery,
)

SCHEMA_VERSION = 1

_TOKEN_RE = re.compile(r"[a-zA-Z0-9_]+")
_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "about",
        "also",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "can",
        "could",
        "did",
        "do",
        "does",
        "for",
        "from",
        "had",
        "has",
        "have",
        "in",
        "into",
        "is",
        "it",
        "its",
        "just",
        "of",
        "on",
        "or",
        "our",
        "should",
        "some",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "to",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "will",
        "with",
        "would",
        "you",
        "your",
    }
)
_PROCEDURAL_CUES: frozenset[str] = frozenset(
    {
        "how",
        "fix",
        "debug",
        "error",
        "fail",
        "failed",
        "failure",
        "workflow",
        "deploy",
        "step",
        "steps",
        "recipe",
        "playbook",
        "procedure",
        "recover",
        "rollback",
        "retry",
        "run",
        "setup",
        "install",
        "migrate",
        "troubleshoot",
    }
)
_SEMANTIC_CUES: frozenset[str] = frozenset(
    {
        "url",
        "endpoint",
        "limit",
        "limits",
        "rate",
        "config",
        "token",
        "tokens",
        "auth",
        "header",
        "schema",
        "version",
        "port",
        "api",
        "pagination",
        "webhook",
        "signature",
        "architecture",
        "format",
        "default",
        "current",
    }
)
_POLICY_CUES: frozenset[str] = frozenset(
    {"policy", "never", "must", "forbidden", "allowed", "safety", "approval", "constraint", "rule", "rules"}
)
_SELF_CUES: frozenset[str] = frozenset({"prefer", "preference", "preferences", "style", "tone", "user", "concise"})
_HISTORY_QUERY_CUES: frozenset[str] = frozenset(
    {"old", "legacy", "previous", "history", "retired", "deprecated", "removed", "obsolete", "before", "used"}
)
_OBSOLETE_DOC_PHRASES: tuple[str, ...] = (
    "is obsolete",
    "was retired",
    "no longer served",
    "no longer used",
    "has been removed",
    "is deprecated",
    "deprecated and removed",
)
_RRF_K = 60.0


class MemoryStore:
    """Single portable SQLite database holding all 6 nested memory tiers."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        embedder: Embedder | None = None,
        policies: dict[MemoryLayer, LayerPolicy] | None = None,
    ) -> None:
        self.db_path = Path(db_path) if str(db_path) != ":memory:" else Path(":memory:")
        self.embedder = embedder
        self.policies = policies or DEFAULT_LAYER_POLICIES
        self._lock = RLock()
        self._sqlite_vec_enabled = False
        self._vec_dim: int | None = None
        self._conn = self._open_connection()
        self._init_schema()

    def _open_connection(self) -> sqlite3.Connection:
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        self._try_load_sqlite_vec(conn)
        return conn

    def _try_load_sqlite_vec(self, conn: sqlite3.Connection) -> None:
        if not hasattr(conn, "enable_load_extension"):
            return
        try:
            import sqlite_vec

            conn.enable_load_extension(True)
            try:
                sqlite_vec.load(conn)
                self._sqlite_vec_enabled = True
            finally:
                conn.enable_load_extension(False)
        except Exception:
            self._sqlite_vec_enabled = False

    @property
    def sqlite_vec_enabled(self) -> bool:
        return self._sqlite_vec_enabled

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS memory_meta (
                    key   TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS memory_records (
                    seq                  INTEGER PRIMARY KEY AUTOINCREMENT,
                    id                   TEXT NOT NULL UNIQUE,
                    layer                TEXT NOT NULL CHECK (layer IN ('working','episodic','semantic','procedural','self','policy')),
                    kind                 TEXT NOT NULL,
                    project_id           TEXT,
                    title                TEXT NOT NULL,
                    content              TEXT NOT NULL,
                    content_hash         TEXT NOT NULL,
                    confidence           REAL NOT NULL,
                    importance           REAL NOT NULL,
                    active               INTEGER NOT NULL DEFAULT 1,
                    promotion_status     TEXT NOT NULL DEFAULT 'confirmed',
                    superseded_by        TEXT,
                    evidence_json        TEXT NOT NULL DEFAULT '[]',
                    tags_json            TEXT NOT NULL DEFAULT '{}',
                    tags_text            TEXT NOT NULL DEFAULT '',
                    metadata_json        TEXT NOT NULL DEFAULT '{}',
                    trigger_json         TEXT,
                    playbook_status      TEXT,
                    helpful_count        INTEGER NOT NULL DEFAULT 0,
                    harmful_count        INTEGER NOT NULL DEFAULT 0,
                    consecutive_failures INTEGER NOT NULL DEFAULT 0,
                    created_at           TEXT NOT NULL,
                    updated_at           TEXT NOT NULL,
                    expires_at           TEXT,
                    last_retrieved_at    TEXT,
                    retrieval_count      INTEGER NOT NULL DEFAULT 0
                );

                CREATE INDEX IF NOT EXISTS idx_mem_active_layer_proj
                    ON memory_records(active, layer, project_id);
                CREATE INDEX IF NOT EXISTS idx_mem_playbook
                    ON memory_records(active, layer, playbook_status)
                    WHERE playbook_status IS NOT NULL;
                CREATE INDEX IF NOT EXISTS idx_mem_expires
                    ON memory_records(expires_at)
                    WHERE active = 1 AND expires_at IS NOT NULL;
                CREATE INDEX IF NOT EXISTS idx_mem_hash
                    ON memory_records(layer, content_hash);

                CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
                    title,
                    content,
                    tags_text,
                    content='memory_records',
                    content_rowid='seq',
                    tokenize='porter unicode61'
                );

                CREATE TRIGGER IF NOT EXISTS memory_records_ai AFTER INSERT ON memory_records BEGIN
                    INSERT INTO memory_fts(rowid, title, content, tags_text)
                    VALUES (new.seq, new.title, new.content, new.tags_text);
                END;

                CREATE TRIGGER IF NOT EXISTS memory_records_ad AFTER DELETE ON memory_records BEGIN
                    INSERT INTO memory_fts(memory_fts, rowid, title, content, tags_text)
                    VALUES ('delete', old.seq, old.title, old.content, old.tags_text);
                END;

                CREATE TRIGGER IF NOT EXISTS memory_records_au AFTER UPDATE OF title, content, tags_text ON memory_records BEGIN
                    INSERT INTO memory_fts(memory_fts, rowid, title, content, tags_text)
                    VALUES ('delete', old.seq, old.title, old.content, old.tags_text);
                    INSERT INTO memory_fts(rowid, title, content, tags_text)
                    VALUES (new.seq, new.title, new.content, new.tags_text);
                END;

                CREATE TABLE IF NOT EXISTS memory_vectors (
                    record_id TEXT PRIMARY KEY REFERENCES memory_records(id) ON DELETE CASCADE,
                    model     TEXT NOT NULL,
                    dim       INTEGER NOT NULL,
                    vec       BLOB NOT NULL
                );

                CREATE TABLE IF NOT EXISTS memory_edges (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_id  TEXT NOT NULL,
                    target_id  TEXT NOT NULL,
                    relation   TEXT NOT NULL,
                    reason     TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    UNIQUE(source_id, target_id, relation)
                );

                CREATE INDEX IF NOT EXISTS idx_edges_source ON memory_edges(source_id);
                CREATE INDEX IF NOT EXISTS idx_edges_target ON memory_edges(target_id);

                CREATE TABLE IF NOT EXISTS memory_activations (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    record_id   TEXT NOT NULL,
                    run_id      TEXT,
                    reasons_json TEXT NOT NULL DEFAULT '[]',
                    outcome     TEXT,
                    notes       TEXT NOT NULL DEFAULT '',
                    created_at  TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_act_record ON memory_activations(record_id);
                """
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO memory_meta(key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
            row = self._conn.execute(
                "SELECT value FROM memory_meta WHERE key = 'vec_dim'"
            ).fetchone()
            if row is not None:
                self._vec_dim = int(row["value"])

    def _ensure_vec0_table(self, dim: int) -> None:
        if not self._sqlite_vec_enabled:
            return
        if self._vec_dim is not None and self._vec_dim != dim:
            self._conn.execute("DROP TABLE IF EXISTS memory_vec0")
        self._conn.execute(
            f"""
            CREATE VIRTUAL TABLE IF NOT EXISTS memory_vec0 USING vec0(
                record_id TEXT PRIMARY KEY,
                layer TEXT,
                active INTEGER,
                embedding float[{dim}] distance_metric=cosine
            )
            """
        )
        self._conn.execute(
            "INSERT OR REPLACE INTO memory_meta(key, value) VALUES ('vec_dim', ?)",
            (str(dim),),
        )
        self._vec_dim = dim

    def put(self, record: MemoryRecord, *, embed: bool = True) -> str:
        """Insert or update a memory record atomically (redacting any secrets first)."""
        clean_title = redact_text(record.title)
        clean_content = redact_text(record.content)
        clean_tags = {str(k): redact_text(str(v)) for k, v in record.tags.items()}
        clean_meta = redact_value(record.metadata)
        clean_evidence = [
            EvidenceRef(
                source=redact_text(e.source),
                locator=redact_text(e.locator),
                quote=redact_text(e.quote) if e.quote is not None else None,
            )
            for e in record.evidence
        ]
        policy = self.policies[record.layer]
        expires_at = record.expires_at
        if expires_at is None and record.layer in {MemoryLayer.WORKING, MemoryLayer.EPISODIC}:
            expires_at = record.created_at + timedelta(days=policy.retention_days)

        tags_text = " ".join(f"{k} {v}" for k, v in sorted(clean_tags.items()))
        vec: np.ndarray | None = None
        if embed and self.embedder is not None and record.layer != MemoryLayer.POLICY:
            vec = normalize_vector(self.embedder.embed(f"{clean_title}\n{clean_content}"))

        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT seq FROM memory_records WHERE id = ?", (record.id,)
            ).fetchone()
            params = (
                record.layer.value,
                record.kind.value,
                record.project_id,
                clean_title,
                clean_content,
                record.content_hash,
                record.confidence,
                record.importance,
                1 if record.active else 0,
                record.promotion_status,
                record.superseded_by,
                json.dumps([e.to_dict() for e in clean_evidence], sort_keys=True),
                json.dumps(clean_tags, sort_keys=True),
                tags_text,
                json.dumps(clean_meta, sort_keys=True),
                json.dumps(record.trigger.to_dict(), sort_keys=True) if record.trigger else None,
                record.playbook_status.value if record.playbook_status else None,
                record.helpful_count,
                record.harmful_count,
                record.consecutive_failures,
                record.created_at.isoformat(),
                record.updated_at.isoformat(),
                expires_at.isoformat() if expires_at else None,
                record.last_retrieved_at.isoformat() if record.last_retrieved_at else None,
                record.retrieval_count,
            )
            if existing is None:
                self._conn.execute(
                    """
                    INSERT INTO memory_records (
                        id, layer, kind, project_id, title, content, content_hash,
                        confidence, importance, active, promotion_status, superseded_by,
                        evidence_json, tags_json, tags_text, metadata_json,
                        trigger_json, playbook_status, helpful_count, harmful_count,
                        consecutive_failures, created_at, updated_at, expires_at,
                        last_retrieved_at, retrieval_count
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (record.id, *params),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE memory_records SET
                        layer = ?, kind = ?, project_id = ?, title = ?, content = ?,
                        content_hash = ?, confidence = ?, importance = ?, active = ?,
                        promotion_status = ?, superseded_by = ?, evidence_json = ?,
                        tags_json = ?, tags_text = ?, metadata_json = ?,
                        trigger_json = ?, playbook_status = ?, helpful_count = ?,
                        harmful_count = ?, consecutive_failures = ?, created_at = ?,
                        updated_at = ?, expires_at = ?, last_retrieved_at = ?,
                        retrieval_count = ?
                    WHERE id = ?
                    """,
                    (*params, record.id),
                )
            if vec is not None and self.embedder is not None:
                self._upsert_vector_unlocked(
                    record_id=record.id,
                    layer=record.layer,
                    active=record.active,
                    model=self.embedder.model_name,
                    vec=vec,
                )
        return record.id

    def _upsert_vector_unlocked(
        self,
        *,
        record_id: str,
        layer: MemoryLayer,
        active: bool,
        model: str,
        vec: np.ndarray,
    ) -> None:
        arr = np.asarray(vec, dtype=np.float32).reshape(-1)
        dim = int(arr.shape[0])
        blob = arr.tobytes()
        self._conn.execute(
            """
            INSERT INTO memory_vectors(record_id, model, dim, vec)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(record_id) DO UPDATE SET
                model = excluded.model,
                dim = excluded.dim,
                vec = excluded.vec
            """,
            (record_id, model, dim, blob),
        )
        if self._sqlite_vec_enabled:
            self._ensure_vec0_table(dim)
            self._conn.execute("DELETE FROM memory_vec0 WHERE record_id = ?", (record_id,))
            self._conn.execute(
                "INSERT INTO memory_vec0(record_id, layer, active, embedding) VALUES (?, ?, ?, ?)",
                (record_id, layer.value, 1 if active else 0, blob),
            )

    def get(self, record_id: str, *, include_inactive: bool = True) -> MemoryRecord | None:
        with self._lock:
            sql = "SELECT * FROM memory_records WHERE id = ?"
            if not include_inactive:
                sql += " AND active = 1"
            row = self._conn.execute(sql, (record_id,)).fetchone()
            return _row_to_record(row) if row is not None else None

    def list_records(
        self,
        *,
        layer: MemoryLayer | None = None,
        project_id: str | None = None,
        include_inactive: bool = False,
        playbook_status: PlaybookStatus | None = None,
        limit: int = 200,
    ) -> list[MemoryRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if not include_inactive:
            clauses.append("active = 1")
        if layer is not None:
            clauses.append("layer = ?")
            params.append(layer.value)
        if project_id is not None:
            clauses.append("(project_id IS NULL OR project_id = ?)")
            params.append(project_id)
        if playbook_status is not None:
            clauses.append("playbook_status = ?")
            params.append(playbook_status.value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM memory_records {where} ORDER BY seq DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            return [_row_to_record(r) for r in rows]

    def tombstone(
        self,
        record_id: str,
        *,
        reason: str,
        superseded_by: str | None = None,
        playbook_status: PlaybookStatus | None = None,
    ) -> bool:
        """Mark a record inactive without losing its audit history."""
        now = datetime.now(UTC).isoformat()
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT metadata_json, playbook_status FROM memory_records WHERE id = ?",
                (record_id,),
            ).fetchone()
            if row is None:
                return False
            meta = json.loads(row["metadata_json"])
            meta["tombstone_reason"] = reason
            meta["tombstoned_at"] = now
            new_pb_status = (
                playbook_status.value if playbook_status is not None else row["playbook_status"]
            )
            self._conn.execute(
                """
                UPDATE memory_records
                SET active = 0, superseded_by = ?, playbook_status = ?, metadata_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (superseded_by, new_pb_status, json.dumps(meta, sort_keys=True), now, record_id),
            )
            if self._sqlite_vec_enabled and self._vec_dim is not None:
                self._conn.execute("DELETE FROM memory_vec0 WHERE record_id = ?", (record_id,))
            if superseded_by:
                self._add_edge_unlocked(superseded_by, record_id, "supersedes", reason)
        return True

    def supersede(self, old_record_id: str, new_record: MemoryRecord, *, reason: str) -> str:
        """Atomically insert a corrected/updated record and tombstone the old record."""
        new_id = self.put(new_record)
        self.tombstone(old_record_id, reason=reason, superseded_by=new_id)
        return new_id

    def add_edge(self, source_id: str, target_id: str, relation: str, reason: str = "") -> None:
        with self._lock, self._conn:
            self._add_edge_unlocked(source_id, target_id, relation, reason)

    def _add_edge_unlocked(self, source_id: str, target_id: str, relation: str, reason: str) -> None:
        self._conn.execute(
            """
            INSERT OR IGNORE INTO memory_edges(source_id, target_id, relation, reason, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (source_id, target_id, relation, reason, datetime.now(UTC).isoformat()),
        )

    def get_edges(self, record_id: str, *, relation: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM memory_edges WHERE (source_id = ? OR target_id = ?)"
        params: list[Any] = [record_id, record_id]
        if relation is not None:
            sql += " AND relation = ?"
            params.append(relation)
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def log_activation(
        self,
        record_id: str,
        *,
        reasons: Iterable[str],
        run_id: str | None = None,
        outcome: str | None = None,
        notes: str = "",
    ) -> int:
        now = datetime.now(UTC).isoformat()
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO memory_activations(record_id, run_id, reasons_json, outcome, notes, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (record_id, run_id, json.dumps(list(reasons)), outcome, notes, now),
            )
            return int(cur.lastrowid or 0)

    def list_activations(self, record_id: str | None = None, *, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            if record_id:
                rows = self._conn.execute(
                    "SELECT * FROM memory_activations WHERE record_id = ? ORDER BY id DESC LIMIT ?",
                    (record_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM memory_activations ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                item = dict(r)
                item["reasons"] = json.loads(item.pop("reasons_json"))
                out.append(item)
            return out

    def search(self, query: RetrievalQuery, *, update_telemetry: bool = True) -> list[MemoryHit]:
        """Hybrid shared-corpus FTS5 BM25 + vector KNN search with tier & intent calibration."""
        if not query.query.strip() or query.k <= 0 or not query.layers:
            return []

        now_iso = datetime.now(UTC).isoformat()
        layer_values = tuple(layer.value for layer in query.layers)
        candidate_limit = max(query.k * 8, 48)

        with self._lock:
            lex_rows: list[tuple[MemoryRecord, int, float]] = []
            if query.mode in {"hybrid", "lex"}:
                lex_rows = self._fts_candidates_unlocked(
                    query.query,
                    layers=layer_values,
                    project_id=query.project_id,
                    include_inactive=query.include_inactive,
                    now_iso=now_iso,
                    limit=candidate_limit,
                )

            vec_rows: list[tuple[MemoryRecord, int, float]] = []
            if query.mode in {"hybrid", "vec"} and self.embedder is not None:
                vec_rows = self._vector_candidates_unlocked(
                    query.query,
                    layers=layer_values,
                    project_id=query.project_id,
                    include_inactive=query.include_inactive,
                    now_iso=now_iso,
                    limit=candidate_limit,
                )

            # Fallback if FTS5 query had zero matches (e.g. symbols stripped) and no vector hits
            if not lex_rows and not vec_rows and query.mode in {"hybrid", "lex"}:
                lex_rows = self._like_fallback_unlocked(
                    query.query,
                    layers=layer_values,
                    project_id=query.project_id,
                    include_inactive=query.include_inactive,
                    now_iso=now_iso,
                    limit=query.k,
                )

            hits = self._fuse_and_rank(query.query, lex_rows, vec_rows, k=query.k)

            if update_telemetry and hits:
                hit_ids = [h.record.id for h in hits]
                placeholders = ",".join("?" for _ in hit_ids)
                with self._conn:
                    self._conn.execute(
                        f"""
                        UPDATE memory_records
                        SET last_retrieved_at = ?, retrieval_count = retrieval_count + 1
                        WHERE id IN ({placeholders})
                        """,
                        (now_iso, *hit_ids),
                    )
            return hits

    def _fts_candidates_unlocked(
        self,
        query_text: str,
        *,
        layers: tuple[str, ...],
        project_id: str | None,
        include_inactive: bool,
        now_iso: str,
        limit: int,
    ) -> list[tuple[MemoryRecord, int, float]]:
        fts_expr = _build_fts5_query(query_text)
        if not fts_expr:
            return []
        placeholders = ",".join("?" for _ in layers)
        clauses = [f"r.layer IN ({placeholders})"]
        params: list[Any] = [fts_expr, *layers]
        if not include_inactive:
            clauses.append("r.active = 1")
            clauses.append("(r.expires_at IS NULL OR r.expires_at > ?)")
            params.append(now_iso)
        if project_id is not None:
            clauses.append("(r.project_id IS NULL OR r.project_id = ?)")
            params.append(project_id)
        else:
            clauses.append("r.project_id IS NULL")

        sql = f"""
            SELECT r.*, bm25(memory_fts, 2.0, 1.0, 0.5) AS bm25_score
            FROM memory_fts
            JOIN memory_records AS r ON r.seq = memory_fts.rowid
            WHERE memory_fts MATCH ? AND {' AND '.join(clauses)}
            ORDER BY bm25_score ASC, r.seq DESC
            LIMIT ?
        """
        params.append(limit)
        try:
            rows = self._conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError:
            return []
        return [(_row_to_record(row), int(row["seq"]), -float(row["bm25_score"])) for row in rows]

    def _vector_candidates_unlocked(
        self,
        query_text: str,
        *,
        layers: tuple[str, ...],
        project_id: str | None,
        include_inactive: bool,
        now_iso: str,
        limit: int,
    ) -> list[tuple[MemoryRecord, int, float]]:
        assert self.embedder is not None
        q_vec = normalize_vector(self.embedder.embed(query_text))
        if float(np.linalg.norm(q_vec)) < 1e-12:
            return []
        dim = int(q_vec.shape[0])

        # Fast path: sqlite-vec vec0 virtual table when enabled & populated
        if self._sqlite_vec_enabled and self._vec_dim == dim:
            q_blob = struct.pack(f"{dim}f", *q_vec.tolist())
            active_clause = "" if include_inactive else "AND active = 1"
            try:
                vrows = self._conn.execute(
                    f"""
                    SELECT record_id, distance
                    FROM memory_vec0
                    WHERE embedding MATCH ? AND k = ? {active_clause}
                    """,
                    (q_blob, limit * 2),
                ).fetchall()
            except sqlite3.OperationalError:
                vrows = []
            if not vrows:
                return []
            id_to_sim = {str(vr["record_id"]): max(0.0, 1.0 - float(vr["distance"])) for vr in vrows}
            ph = ",".join("?" for _ in id_to_sim)
            lph = ",".join("?" for _ in layers)
            r_clauses = [f"id IN ({ph})", f"layer IN ({lph})"]
            r_params: list[Any] = [*id_to_sim.keys(), *layers]
            if not include_inactive:
                r_clauses.append("active = 1")
                r_clauses.append("(expires_at IS NULL OR expires_at > ?)")
                r_params.append(now_iso)
            if project_id is not None:
                r_clauses.append("(project_id IS NULL OR project_id = ?)")
                r_params.append(project_id)
            else:
                r_clauses.append("project_id IS NULL")
            scored: list[tuple[MemoryRecord, int, float]] = []
            for row in self._conn.execute(
                f"SELECT * FROM memory_records WHERE {' AND '.join(r_clauses)}", r_params
            ).fetchall():
                rec = _row_to_record(row)
                scored.append((rec, int(row["seq"]), id_to_sim[rec.id]))
            scored.sort(key=lambda item: item[2], reverse=True)
            return scored[:limit]

        # Portable fallback: vectorized NumPy cosine similarity over memory_vectors BLOBs
        placeholders = ",".join("?" for _ in layers)
        clauses = [f"r.layer IN ({placeholders})", "v.dim = ?"]
        params: list[Any] = [*layers, dim]
        if not include_inactive:
            clauses.append("r.active = 1")
            clauses.append("(r.expires_at IS NULL OR r.expires_at > ?)")
            params.append(now_iso)
        if project_id is not None:
            clauses.append("(r.project_id IS NULL OR r.project_id = ?)")
            params.append(project_id)
        else:
            clauses.append("r.project_id IS NULL")

        rows = self._conn.execute(
            f"""
            SELECT r.*, v.vec
            FROM memory_vectors AS v
            JOIN memory_records AS r ON r.id = v.record_id
            WHERE {' AND '.join(clauses)}
            """,
            params,
        ).fetchall()
        if not rows:
            return []
        matrix = np.vstack([np.frombuffer(r["vec"], dtype=np.float32) for r in rows])
        sims = matrix @ q_vec
        top_count = min(limit, len(rows))
        top_idx = np.argpartition(sims, -top_count)[-top_count:]
        top_idx = top_idx[np.argsort(sims[top_idx])[::-1]]
        return [
            (_row_to_record(rows[i]), int(rows[i]["seq"]), float(sims[i]))
            for i in top_idx
            if sims[i] > 0.05
        ]

    def _like_fallback_unlocked(
        self,
        query_text: str,
        *,
        layers: tuple[str, ...],
        project_id: str | None,
        include_inactive: bool,
        now_iso: str,
        limit: int,
    ) -> list[tuple[MemoryRecord, int, float]]:
        tokens = _query_tokens(query_text)
        if not tokens:
            return []
        placeholders = ",".join("?" for _ in layers)
        like_clauses = " OR ".join("(LOWER(title) LIKE ? OR LOWER(content) LIKE ?)" for _ in tokens[:4])
        params: list[Any] = [*layers]
        for tok in tokens[:4]:
            pat = f"%{tok}%"
            params.extend([pat, pat])
        clauses = [f"layer IN ({placeholders})", f"({like_clauses})"]
        if not include_inactive:
            clauses.append("active = 1")
            clauses.append("(expires_at IS NULL OR expires_at > ?)")
            params.append(now_iso)
        if project_id is not None:
            clauses.append("(project_id IS NULL OR project_id = ?)")
            params.append(project_id)
        else:
            clauses.append("project_id IS NULL")
        params.append(limit)
        rows = self._conn.execute(
            f"SELECT * FROM memory_records WHERE {' AND '.join(clauses)} ORDER BY seq DESC LIMIT ?",
            params,
        ).fetchall()
        return [(_row_to_record(row), int(row["seq"]), 0.25) for row in rows]

    def _fuse_and_rank(
        self,
        query_text: str,
        lex_rows: list[tuple[MemoryRecord, int, float]],
        vec_rows: list[tuple[MemoryRecord, int, float]],
        *,
        k: int,
    ) -> list[MemoryHit]:
        records: dict[str, MemoryRecord] = {}
        seqs: dict[str, int] = {}
        lex_rank: dict[str, int] = {}
        lex_raw: dict[str, float] = {}
        vec_rank: dict[str, int] = {}
        vec_raw: dict[str, float] = {}

        max_lex = max((score for _, _, score in lex_rows), default=1.0) or 1.0
        for rank, (rec, seq, score) in enumerate(lex_rows, start=1):
            records[rec.id] = rec
            seqs[rec.id] = seq
            lex_rank[rec.id] = rank
            lex_raw[rec.id] = max(0.0, score / max_lex)

        for rank, (rec, seq, score) in enumerate(vec_rows, start=1):
            records[rec.id] = rec
            seqs[rec.id] = seq
            vec_rank[rec.id] = rank
            vec_raw[rec.id] = max(0.0, score)

        if not records:
            return []

        q_tokens = set(_query_tokens(query_text))
        intent_boosts = _query_intent_boosts(query_text)
        asks_history = bool(set(_TOKEN_RE.findall(query_text.lower())) & _HISTORY_QUERY_CUES)
        min_seq = min(seqs.values())
        max_seq = max(seqs.values())
        seq_span = max(max_seq - min_seq, 1)

        hits: list[MemoryHit] = []
        for rec_id, rec in records.items():
            # Reciprocal Rank Fusion + IDF-weighted BM25 + dense vector similarity
            rrf = 0.0
            if rec_id in lex_rank:
                rrf += 1.0 / (_RRF_K + lex_rank[rec_id])
            if rec_id in vec_rank:
                rrf += 1.0 / (_RRF_K + vec_rank[rec_id])

            l_norm = lex_raw.get(rec_id, 0.0)
            v_norm = vec_raw.get(rec_id, 0.0)
            haystack_tokens = set(_TOKEN_RE.findall(f"{rec.title} {rec.content}".lower()))
            coverage = (len(q_tokens & haystack_tokens) / len(q_tokens)) if q_tokens else 0.0

            base_relevance = (
                (rrf * 24.0)
                + (0.75 * l_norm)
                + (0.45 * v_norm)
                + (0.15 * coverage)
            )

            # Tier authority + query intent calibration
            tier_mult = self.policies[rec.layer].tier_boost + intent_boosts.get(rec.layer, 0.0)
            conf_mult = 0.88 + 0.12 * rec.confidence

            # Gentle recency tiebreaker so newer updates edge out older identical facts
            recency_pos = (seqs[rec_id] - min_seq) / seq_span
            recency_mult = 1.0 + (0.04 * recency_pos)

            # Attenuate self-declared obsolete/retired docs unless user asks for history
            obsolete_mult = 1.0
            if not asks_history:
                lowered = f"{rec.title} {rec.content}".lower()
                if any(phrase in lowered for phrase in _OBSOLETE_DOC_PHRASES):
                    obsolete_mult = 0.65

            final_score = base_relevance * tier_mult * conf_mult * recency_mult * obsolete_mult
            hits.append(
                MemoryHit(
                    record=rec,
                    score=round(final_score, 6),
                    lexical_score=round(l_norm, 4),
                    vector_score=round(v_norm, 4),
                    snippet=rec.content[:240],
                )
            )

        hits.sort(key=lambda h: (h.score, h.record.importance, seqs[h.record.id]), reverse=True)
        return hits[:k]

    def compact_expired(self, *, now: datetime | None = None) -> int:
        """Tombstone expired records in volatile tiers (working/episodic)."""
        cutoff = (now or datetime.now(UTC)).isoformat()
        with self._lock, self._conn:
            rows = self._conn.execute(
                """
                SELECT id FROM memory_records
                WHERE active = 1 AND expires_at IS NOT NULL AND expires_at <= ?
                """,
                (cutoff,),
            ).fetchall()
            ids = [str(r["id"]) for r in rows]
            if not ids:
                return 0
            ph = ",".join("?" for _ in ids)
            self._conn.execute(
                f"UPDATE memory_records SET active = 0, updated_at = ? WHERE id IN ({ph})",
                (cutoff, *ids),
            )
            if self._sqlite_vec_enabled and self._vec_dim is not None:
                self._conn.execute(f"DELETE FROM memory_vec0 WHERE record_id IN ({ph})", ids)
            return len(ids)

    def rebuild_vectors(self) -> int:
        """Re-embed all active non-policy records when switching embedding models."""
        if self.embedder is None:
            return 0
        records = [
            r
            for r in self.list_records(include_inactive=False, limit=100_000)
            if r.layer != MemoryLayer.POLICY
        ]
        if not records:
            return 0
        texts = [f"{r.title}\n{r.content}" for r in records]
        vectors = self.embedder.embed_batch(texts)
        with self._lock, self._conn:
            for rec, vec in zip(records, vectors, strict=True):
                self._upsert_vector_unlocked(
                    record_id=rec.id,
                    layer=rec.layer,
                    active=rec.active,
                    model=self.embedder.model_name,
                    vec=vec,
                )
        return len(records)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            by_layer: dict[str, dict[str, int]] = {}
            for layer in MemoryLayer:
                row = self._conn.execute(
                    """
                    SELECT
                        COUNT(*) AS total,
                        SUM(CASE WHEN active = 1 THEN 1 ELSE 0 END) AS active
                    FROM memory_records WHERE layer = ?
                    """,
                    (layer.value,),
                ).fetchone()
                by_layer[layer.value] = {
                    "total": int(row["total"] or 0),
                    "active": int(row["active"] or 0),
                }
            vec_count = int(self._conn.execute("SELECT COUNT(*) FROM memory_vectors").fetchone()[0])
            edge_count = int(self._conn.execute("SELECT COUNT(*) FROM memory_edges").fetchone()[0])
            size_bytes = self.db_path.stat().st_size if self.db_path.exists() else 0
            return {
                "db_path": str(self.db_path),
                "size_bytes": size_bytes,
                "sqlite_vec_enabled": self._sqlite_vec_enabled,
                "embedder": self.embedder.model_name if self.embedder else None,
                "vectors_indexed": vec_count,
                "edges": edge_count,
                "layers": by_layer,
            }

    def verify(self) -> bool:
        with self._lock:
            row = self._conn.execute("PRAGMA integrity_check").fetchone()
            return bool(row is not None and row[0] == "ok")

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def _query_tokens(query_text: str) -> list[str]:
    raw = [t.lower() for t in _TOKEN_RE.findall(query_text) if len(t) >= 2]
    filtered = [t for t in raw if t not in _STOPWORDS]
    return filtered or raw


def _build_fts5_query(query_text: str) -> str:
    tokens = list(dict.fromkeys(_query_tokens(query_text)))[:16]
    if not tokens:
        return ""
    return " OR ".join(f'"{tok}"' for tok in tokens)


def _query_intent_boosts(query_text: str) -> dict[MemoryLayer, float]:
    tokens = set(_TOKEN_RE.findall(query_text.lower()))
    boosts: dict[MemoryLayer, float] = {}
    if tokens & _PROCEDURAL_CUES:
        boosts[MemoryLayer.PROCEDURAL] = 0.14
        boosts[MemoryLayer.EPISODIC] = 0.04
    if tokens & _SEMANTIC_CUES:
        boosts[MemoryLayer.SEMANTIC] = 0.14
    if tokens & _POLICY_CUES:
        boosts[MemoryLayer.POLICY] = 0.15
    if tokens & _SELF_CUES:
        boosts[MemoryLayer.SELF] = 0.14
    return boosts


def _parse_dt(val: str | None) -> datetime | None:
    if not val:
        return None
    dt = datetime.fromisoformat(val)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _row_to_record(row: sqlite3.Row) -> MemoryRecord:
    raw_ev = json.loads(row["evidence_json"])
    raw_trig = json.loads(row["trigger_json"]) if row["trigger_json"] else None
    pb_status = PlaybookStatus(row["playbook_status"]) if row["playbook_status"] else None
    return MemoryRecord(
        id=str(row["id"]),
        layer=MemoryLayer(str(row["layer"])),
        kind=MemoryKind(str(row["kind"])),
        project_id=str(row["project_id"]) if row["project_id"] is not None else None,
        title=str(row["title"]),
        content=str(row["content"]),
        confidence=float(row["confidence"]),
        importance=float(row["importance"]),
        active=bool(row["active"]),
        promotion_status=str(row["promotion_status"]),
        superseded_by=str(row["superseded_by"]) if row["superseded_by"] is not None else None,
        evidence=[EvidenceRef.from_dict(e) for e in raw_ev],
        tags={str(k): str(v) for k, v in json.loads(row["tags_json"]).items()},
        metadata=json.loads(row["metadata_json"]),
        trigger=PlaybookTrigger.from_dict(raw_trig),
        playbook_status=pb_status,
        helpful_count=int(row["helpful_count"]),
        harmful_count=int(row["harmful_count"]),
        consecutive_failures=int(row["consecutive_failures"]),
        created_at=_parse_dt(row["created_at"]) or datetime.now(UTC),
        updated_at=_parse_dt(row["updated_at"]) or datetime.now(UTC),
        expires_at=_parse_dt(row["expires_at"]),
        last_retrieved_at=_parse_dt(row["last_retrieved_at"]),
        retrieval_count=int(row["retrieval_count"]),
    )
