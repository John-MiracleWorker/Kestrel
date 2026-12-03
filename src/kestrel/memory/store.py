"""Unified SQLite-backed 6-tier memory store (FTS5 BM25 + sqlite-vec / NumPy hybrid search)."""

from __future__ import annotations

import json
import sqlite3
import struct
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from typing import Any

import numpy as np

from .embeddings import Embedder, normalize_vector
from .models import (
    DEFAULT_LAYER_POLICIES,
    LayerPolicy,
    MemoryHit,
    MemoryLayer,
    MemoryRecord,
    PlaybookStatus,
    RetrievalQuery,
)
from .ranking import build_fts5_query, fuse_and_rank, query_tokens
from .schema import (
    INSERT_RECORD_SQL,
    MEMORY_SCHEMA_SQL,
    SCHEMA_VERSION,
    UPDATE_RECORD_SQL,
    row_to_record,
    serialize_record_params,
)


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
            self._conn.executescript(MEMORY_SCHEMA_SQL)
            self._conn.execute(
                "INSERT OR IGNORE INTO memory_meta(key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
            row = self._conn.execute("SELECT value FROM memory_meta WHERE key = 'vec_dim'").fetchone()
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
            "INSERT OR REPLACE INTO memory_meta(key, value) VALUES ('vec_dim', ?)", (str(dim),)
        )
        self._vec_dim = dim

    def put(self, record: MemoryRecord, *, embed: bool = True) -> str:
        """Insert or update a memory record atomically (redacting secrets first)."""
        clean_title, clean_content, params = serialize_record_params(record, self.policies[record.layer])
        vec: np.ndarray | None = None
        if embed and self.embedder is not None and record.layer != MemoryLayer.POLICY:
            vec = normalize_vector(self.embedder.embed(f"{clean_title}\n{clean_content}"))

        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT seq FROM memory_records WHERE id = ?", (record.id,)
            ).fetchone()
            if existing is None:
                self._conn.execute(INSERT_RECORD_SQL, (record.id, *params))
            else:
                self._conn.execute(UPDATE_RECORD_SQL, (*params, record.id))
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
        self, *, record_id: str, layer: MemoryLayer, active: bool, model: str, vec: np.ndarray
    ) -> None:
        arr = np.asarray(vec, dtype=np.float32).reshape(-1)
        dim = int(arr.shape[0])
        blob = arr.tobytes()
        self._conn.execute(
            """
            INSERT INTO memory_vectors(record_id, model, dim, vec) VALUES (?, ?, ?, ?)
            ON CONFLICT(record_id) DO UPDATE SET model=excluded.model, dim=excluded.dim, vec=excluded.vec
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
            sql = "SELECT * FROM memory_records WHERE id = ?" + ("" if include_inactive else " AND active = 1")
            row = self._conn.execute(sql, (record_id,)).fetchone()
            return row_to_record(row) if row is not None else None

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
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM memory_records {where} ORDER BY seq DESC LIMIT ?", params
            ).fetchall()
            return [row_to_record(r) for r in rows]

    def tombstone(
        self,
        record_id: str,
        *,
        reason: str,
        superseded_by: str | None = None,
        playbook_status: PlaybookStatus | None = None,
    ) -> bool:
        now = datetime.now(UTC).isoformat()
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT metadata_json, playbook_status FROM memory_records WHERE id = ?", (record_id,)
            ).fetchone()
            if row is None:
                return False
            meta = json.loads(row["metadata_json"])
            meta["tombstone_reason"] = reason
            meta["tombstoned_at"] = now
            pb = playbook_status.value if playbook_status is not None else row["playbook_status"]
            self._conn.execute(
                """
                UPDATE memory_records
                SET active = 0, superseded_by = ?, playbook_status = ?, metadata_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (superseded_by, pb, json.dumps(meta, sort_keys=True), now, record_id),
            )
            if self._sqlite_vec_enabled and self._vec_dim is not None:
                self._conn.execute("DELETE FROM memory_vec0 WHERE record_id = ?", (record_id,))
            if superseded_by:
                self._add_edge_unlocked(superseded_by, record_id, "supersedes", reason)
        return True

    def supersede(self, old_record_id: str, new_record: MemoryRecord, *, reason: str) -> str:
        new_id = self.put(new_record)
        self.tombstone(old_record_id, reason=reason, superseded_by=new_id)
        return new_id

    def add_edge(self, source_id: str, target_id: str, relation: str, reason: str = "") -> None:
        with self._lock, self._conn:
            self._add_edge_unlocked(source_id, target_id, relation, reason)

    def _add_edge_unlocked(self, source_id: str, target_id: str, relation: str, reason: str) -> None:
        self._conn.execute(
            "INSERT OR IGNORE INTO memory_edges(source_id, target_id, relation, reason, created_at) VALUES (?, ?, ?, ?, ?)",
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
        self, record_id: str, *, reasons: Iterable[str], run_id: str | None = None, outcome: str | None = None, notes: str = ""
    ) -> int:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO memory_activations(record_id, run_id, reasons_json, outcome, notes, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (record_id, run_id, json.dumps(list(reasons)), outcome, notes, datetime.now(UTC).isoformat()),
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
        if not query.query.strip() or query.k <= 0 or not query.layers:
            return []
        now_iso = datetime.now(UTC).isoformat()
        layer_values = tuple(layer.value for layer in query.layers)
        cand_limit = max(query.k * 8, 48)

        with self._lock:
            lex_rows = (
                self._fts_candidates_unlocked(
                    query.query, layers=layer_values, project_id=query.project_id,
                    include_inactive=query.include_inactive, now_iso=now_iso, limit=cand_limit,
                )
                if query.mode in {"hybrid", "lex"}
                else []
            )
            vec_rows = (
                self._vector_candidates_unlocked(
                    query.query, layers=layer_values, project_id=query.project_id,
                    include_inactive=query.include_inactive, now_iso=now_iso, limit=cand_limit,
                )
                if query.mode in {"hybrid", "vec"} and self.embedder is not None
                else []
            )
            if not lex_rows and not vec_rows and query.mode in {"hybrid", "lex"}:
                lex_rows = self._like_fallback_unlocked(
                    query.query, layers=layer_values, project_id=query.project_id,
                    include_inactive=query.include_inactive, now_iso=now_iso, limit=query.k,
                )

            hits = fuse_and_rank(query.query, lex_rows, vec_rows, policies=self.policies, k=query.k)
            if update_telemetry and hits:
                hit_ids = [h.record.id for h in hits]
                ph = ",".join("?" for _ in hit_ids)
                with self._conn:
                    self._conn.execute(
                        f"UPDATE memory_records SET last_retrieved_at = ?, retrieval_count = retrieval_count + 1 WHERE id IN ({ph})",
                        (now_iso, *hit_ids),
                    )
            return hits

    def _scope_clauses(
        self, alias: str, *, include_inactive: bool, project_id: str | None, now_iso: str
    ) -> tuple[list[str], list[Any]]:
        p = f"{alias}." if alias else ""
        clauses: list[str] = []
        params: list[Any] = []
        if not include_inactive:
            clauses.extend([f"{p}active = 1", f"({p}expires_at IS NULL OR {p}expires_at > ?)"])
            params.append(now_iso)
        if project_id is not None:
            clauses.append(f"({p}project_id IS NULL OR {p}project_id = ?)")
            params.append(project_id)
        else:
            clauses.append(f"{p}project_id IS NULL")
        return clauses, params

    def _fts_candidates_unlocked(
        self, query_text: str, *, layers: tuple[str, ...], project_id: str | None,
        include_inactive: bool, now_iso: str, limit: int,
    ) -> list[tuple[MemoryRecord, int, float]]:
        fts_expr = build_fts5_query(query_text)
        if not fts_expr:
            return []
        ph = ",".join("?" for _ in layers)
        scope_c, scope_p = self._scope_clauses("r", include_inactive=include_inactive, project_id=project_id, now_iso=now_iso)
        sql = f"""
            SELECT r.*, bm25(memory_fts, 2.0, 1.0, 0.5) AS bm25_score
            FROM memory_fts JOIN memory_records AS r ON r.seq = memory_fts.rowid
            WHERE memory_fts MATCH ? AND r.layer IN ({ph}) AND {' AND '.join(scope_c)}
            ORDER BY bm25_score ASC, r.seq DESC LIMIT ?
        """
        try:
            rows = self._conn.execute(sql, [fts_expr, *layers, *scope_p, limit]).fetchall()
        except sqlite3.OperationalError:
            return []
        return [(row_to_record(r), int(r["seq"]), -float(r["bm25_score"])) for r in rows]

    def _vector_candidates_unlocked(
        self, query_text: str, *, layers: tuple[str, ...], project_id: str | None,
        include_inactive: bool, now_iso: str, limit: int,
    ) -> list[tuple[MemoryRecord, int, float]]:
        assert self.embedder is not None
        q_vec = normalize_vector(self.embedder.embed(query_text))
        if float(np.linalg.norm(q_vec)) < 1e-12:
            return []
        dim = int(q_vec.shape[0])

        if self._sqlite_vec_enabled and self._vec_dim == dim:
            q_blob = struct.pack(f"{dim}f", *q_vec.tolist())
            act = "" if include_inactive else "AND active = 1"
            try:
                vrows = self._conn.execute(
                    f"SELECT record_id, distance FROM memory_vec0 WHERE embedding MATCH ? AND k = ? {act}",
                    (q_blob, limit * 2),
                ).fetchall()
            except sqlite3.OperationalError:
                vrows = []
            if not vrows:
                return []
            id_sim = {str(vr["record_id"]): max(0.0, 1.0 - float(vr["distance"])) for vr in vrows}
            ph, lph = ",".join("?" for _ in id_sim), ",".join("?" for _ in layers)
            scope_c, scope_p = self._scope_clauses("", include_inactive=include_inactive, project_id=project_id, now_iso=now_iso)
            rows = self._conn.execute(
                f"SELECT * FROM memory_records WHERE id IN ({ph}) AND layer IN ({lph}) AND {' AND '.join(scope_c)}",
                [*id_sim.keys(), *layers, *scope_p],
            ).fetchall()
            scored = [(row_to_record(r), int(r["seq"]), id_sim[str(r["id"])]) for r in rows]
            scored.sort(key=lambda item: item[2], reverse=True)
            return scored[:limit]

        ph = ",".join("?" for _ in layers)
        scope_c, scope_p = self._scope_clauses("r", include_inactive=include_inactive, project_id=project_id, now_iso=now_iso)
        rows = self._conn.execute(
            f"SELECT r.*, v.vec FROM memory_vectors AS v JOIN memory_records AS r ON r.id = v.record_id WHERE r.layer IN ({ph}) AND v.dim = ? AND {' AND '.join(scope_c)}",
            [*layers, dim, *scope_p],
        ).fetchall()
        if not rows:
            return []
        matrix = np.vstack([np.frombuffer(r["vec"], dtype=np.float32) for r in rows])
        sims = matrix @ q_vec
        top_n = min(limit, len(rows))
        top_idx = np.argpartition(sims, -top_n)[-top_n:]
        top_idx = top_idx[np.argsort(sims[top_idx])[::-1]]
        return [(row_to_record(rows[i]), int(rows[i]["seq"]), float(sims[i])) for i in top_idx if sims[i] > 0.05]

    def _like_fallback_unlocked(
        self, query_text: str, *, layers: tuple[str, ...], project_id: str | None,
        include_inactive: bool, now_iso: str, limit: int,
    ) -> list[tuple[MemoryRecord, int, float]]:
        tokens = query_tokens(query_text)[:4]
        if not tokens:
            return []
        ph = ",".join("?" for _ in layers)
        likes = " OR ".join("(LOWER(title) LIKE ? OR LOWER(content) LIKE ?)" for _ in tokens)
        like_params = [f"%{t}%" for t in tokens for _ in range(2)]
        scope_c, scope_p = self._scope_clauses("", include_inactive=include_inactive, project_id=project_id, now_iso=now_iso)
        rows = self._conn.execute(
            f"SELECT * FROM memory_records WHERE layer IN ({ph}) AND ({likes}) AND {' AND '.join(scope_c)} ORDER BY seq DESC LIMIT ?",
            [*layers, *like_params, *scope_p, limit],
        ).fetchall()
        return [(row_to_record(r), int(r["seq"]), 0.25) for r in rows]

    def compact_expired(self, *, now: datetime | None = None) -> int:
        cutoff = (now or datetime.now(UTC)).isoformat()
        with self._lock, self._conn:
            rows = self._conn.execute(
                "SELECT id FROM memory_records WHERE active = 1 AND expires_at IS NOT NULL AND expires_at <= ?",
                (cutoff,),
            ).fetchall()
            ids = [str(r["id"]) for r in rows]
            if not ids:
                return 0
            ph = ",".join("?" for _ in ids)
            self._conn.execute(f"UPDATE memory_records SET active = 0, updated_at = ? WHERE id IN ({ph})", (cutoff, *ids))
            if self._sqlite_vec_enabled and self._vec_dim is not None:
                self._conn.execute(f"DELETE FROM memory_vec0 WHERE record_id IN ({ph})", ids)
            return len(ids)

    def rebuild_vectors(self) -> int:
        if self.embedder is None:
            return 0
        records = [r for r in self.list_records(include_inactive=False, limit=100_000) if r.layer != MemoryLayer.POLICY]
        if not records:
            return 0
        vectors = self.embedder.embed_batch([f"{r.title}\n{r.content}" for r in records])
        with self._lock, self._conn:
            for rec, vec in zip(records, vectors, strict=True):
                self._upsert_vector_unlocked(
                    record_id=rec.id, layer=rec.layer, active=rec.active, model=self.embedder.model_name, vec=vec
                )
        return len(records)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            by_layer: dict[str, dict[str, int]] = {}
            for layer in MemoryLayer:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS total, SUM(CASE WHEN active=1 THEN 1 ELSE 0 END) AS active FROM memory_records WHERE layer=?",
                    (layer.value,),
                ).fetchone()
                by_layer[layer.value] = {"total": int(row["total"] or 0), "active": int(row["active"] or 0)}
            return {
                "db_path": str(self.db_path),
                "size_bytes": self.db_path.stat().st_size if self.db_path.exists() else 0,
                "sqlite_vec_enabled": self._sqlite_vec_enabled,
                "embedder": self.embedder.model_name if self.embedder else None,
                "vectors_indexed": int(self._conn.execute("SELECT COUNT(*) FROM memory_vectors").fetchone()[0]),
                "edges": int(self._conn.execute("SELECT COUNT(*) FROM memory_edges").fetchone()[0]),
                "layers": by_layer,
            }

    def verify(self) -> bool:
        with self._lock:
            row = self._conn.execute("PRAGMA integrity_check").fetchone()
            return bool(row is not None and row[0] == "ok")

    def close(self) -> None:
        with self._lock:
            self._conn.close()
