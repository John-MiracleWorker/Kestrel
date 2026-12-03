"""SQLite DDL schema and row deserialization for Kestrel's 6-tier memory.db."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

from ..security import redact_text, redact_value
from .models import (
    EvidenceRef,
    LayerPolicy,
    MemoryKind,
    MemoryLayer,
    MemoryRecord,
    PlaybookStatus,
    PlaybookTrigger,
)

SCHEMA_VERSION = 1

MEMORY_SCHEMA_SQL = """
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
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    record_id    TEXT NOT NULL,
    run_id       TEXT,
    reasons_json TEXT NOT NULL DEFAULT '[]',
    outcome      TEXT,
    notes        TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_act_record ON memory_activations(record_id);
"""


def parse_dt(val: str | None) -> datetime | None:
    if not val:
        return None
    dt = datetime.fromisoformat(val)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def row_to_record(row: sqlite3.Row) -> MemoryRecord:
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
        created_at=parse_dt(row["created_at"]) or datetime.now(UTC),
        updated_at=parse_dt(row["updated_at"]) or datetime.now(UTC),
        expires_at=parse_dt(row["expires_at"]),
        last_retrieved_at=parse_dt(row["last_retrieved_at"]),
        retrieval_count=int(row["retrieval_count"]),
    )


INSERT_RECORD_SQL = """
INSERT INTO memory_records (
    id, layer, kind, project_id, title, content, content_hash,
    confidence, importance, active, promotion_status, superseded_by,
    evidence_json, tags_json, tags_text, metadata_json,
    trigger_json, playbook_status, helpful_count, harmful_count,
    consecutive_failures, created_at, updated_at, expires_at,
    last_retrieved_at, retrieval_count
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

UPDATE_RECORD_SQL = """
UPDATE memory_records SET
    layer=?, kind=?, project_id=?, title=?, content=?, content_hash=?,
    confidence=?, importance=?, active=?, promotion_status=?, superseded_by=?,
    evidence_json=?, tags_json=?, tags_text=?, metadata_json=?, trigger_json=?,
    playbook_status=?, helpful_count=?, harmful_count=?, consecutive_failures=?,
    created_at=?, updated_at=?, expires_at=?, last_retrieved_at=?, retrieval_count=?
WHERE id = ?
"""


def serialize_record_params(record: MemoryRecord, policy: LayerPolicy) -> tuple[str, str, tuple[Any, ...]]:
    """Redact secrets and pack MemoryRecord columns for SQLite INSERT/UPDATE."""
    clean_title = redact_text(record.title)
    clean_content = redact_text(record.content)
    clean_tags = {str(k): redact_text(str(v)) for k, v in record.tags.items()}
    clean_meta = redact_value(record.metadata)
    clean_ev = [
        EvidenceRef(
            source=redact_text(e.source),
            locator=redact_text(e.locator),
            quote=redact_text(e.quote) if e.quote is not None else None,
        )
        for e in record.evidence
    ]
    expires_at = record.expires_at
    if expires_at is None and record.layer in {MemoryLayer.WORKING, MemoryLayer.EPISODIC}:
        expires_at = record.created_at + timedelta(days=policy.retention_days)
    tags_text = " ".join(f"{k} {v}" for k, v in sorted(clean_tags.items()))
    params: tuple[Any, ...] = (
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
        json.dumps([e.to_dict() for e in clean_ev], sort_keys=True),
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
    return clean_title, clean_content, params
