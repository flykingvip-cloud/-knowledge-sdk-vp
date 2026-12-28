"""Independent SQLite Sidecar Store (ADR-SEM-001) with zero external dependencies (python3 -S).

Strictly isolated from Core Schema v6: uses its own SQLite database file (or :memory:),
independent PRAGMA user_version, WAL mode, foreign_keys=ON, busy_timeout=5000, and RLock.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from ..exceptions import ConflictError, ValidationError
from .sidecar_protocol import (
    SIDECAR_SCHEMA_VERSION,
    SemanticOutboxEvent,
    assert_safe_sidecar_payload,
)

ALLOWED_TABLES = frozenset({
    'ikc_jobs',
    'publications',
    'source_records',
    'dedup_links',
    'structured_extracts',
    'ontology_types',
    'terminology',
    'semantic_mappings',
    'metrics_rules',
    'resources',
    'relations',
    'domain_packs',
    'evidences',
    'joint_packs',
    'knowledge_gaps',
    'audit_events',
    'admin_spaces',
    'admin_assets',
    'admin_batches',
    'admin_tickets',
    'admin_feedback',
    'admin_tombstones',
    'admin_purge_queue',
    'admin_audit_logs',
    'wiki_entries',
    'wiki_cross_links',
    'wiki_lint_reports',
    'wiki_logs',
})


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _tokenize_fts(query: str) -> str:
    parts = [p.strip() for p in query.replace('"', ' ').replace("'", ' ').split() if p.strip()]
    if not parts:
        return ''
    return ' OR '.join(f'"{p}"' for p in parts[:12])


class SQLiteSidecarStore:
    """Zero-dependency SQLite sidecar store for IKC, Semantics, Resource Registry, Graph & Evidence."""

    schema_version = SIDECAR_SCHEMA_VERSION

    def __init__(self, path: str = ':memory:') -> None:
        self.path = path
        self.lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self.lock:
            self._conn.execute('PRAGMA foreign_keys = ON')
            if self.path != ':memory:':
                self._conn.execute('PRAGMA journal_mode = WAL')
            self._conn.execute('PRAGMA busy_timeout = 5000')
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sidecar_records (
                    table_name TEXT NOT NULL,
                    org_id TEXT NOT NULL,
                    record_id TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    revision INTEGER NOT NULL DEFAULT 1,
                    payload_json TEXT NOT NULL,
                    search_text TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (table_name, org_id, record_id)
                );
                CREATE INDEX IF NOT EXISTS idx_sidecar_records_lookup
                    ON sidecar_records (table_name, org_id, kind, status);

                CREATE VIRTUAL TABLE IF NOT EXISTS sidecar_records_fts USING fts5(
                    table_name UNINDEXED,
                    org_id UNINDEXED,
                    record_id UNINDEXED,
                    search_text
                );

                CREATE TABLE IF NOT EXISTS semantic_processed_events (
                    org_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    processed_at TEXT NOT NULL,
                    PRIMARY KEY (org_id, event_id)
                );

                CREATE TABLE IF NOT EXISTS semantic_outbox_events (
                    event_id TEXT PRIMARY KEY,
                    org_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    dispatched INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_semantic_outbox_pending
                    ON semantic_outbox_events (org_id, dispatched, created_at);
                """
            )
            self._conn.execute(f'PRAGMA user_version = {SIDECAR_SCHEMA_VERSION}')
            self._conn.commit()

    def user_version(self) -> int:
        with self.lock:
            return int(self._conn.execute('PRAGMA user_version').fetchone()[0])

    def close(self) -> None:
        with self.lock:
            self._conn.close()

    def _check_table(self, table: str) -> None:
        if table not in ALLOWED_TABLES:
            raise ValidationError(f'INVALID_SIDECAR_TABLE:{table}')

    def _check_org(self, org_id: str) -> None:
        if not isinstance(org_id, str) or not org_id.strip():
            raise ValidationError('TENANT_ORG_ID_REQUIRED')

    def put_record(
        self,
        table: str,
        org_id: str,
        record_id: str,
        payload: dict[str, Any],
        *,
        kind: str = '',
        status: str = 'active',
        revision: Optional[int] = None,
        expected_revision: Optional[int] = None,
        search_text: str = '',
        outbox_event: Optional[tuple[str, dict[str, Any]]] = None,
    ) -> int:
        self._check_table(table)
        self._check_org(org_id)
        if not isinstance(record_id, str) or not record_id.strip():
            raise ValidationError('RECORD_ID_REQUIRED')
        assert_safe_sidecar_payload(payload)
        now = _utc_now()
        with self.lock:
            row = self._conn.execute(
                'SELECT revision FROM sidecar_records WHERE table_name=? AND org_id=? AND record_id=?',
                (table, org_id, record_id),
            ).fetchone()
            current_rev = int(row['revision']) if row is not None else 0
            if expected_revision is not None and current_rev != expected_revision:
                raise ConflictError('STALE_SIDECAR_REVISION')
            next_rev = revision if revision is not None else (current_rev + 1)
            encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False)
            self._conn.execute(
                """
                INSERT INTO sidecar_records (
                    table_name, org_id, record_id, kind, status, revision, payload_json, search_text, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(table_name, org_id, record_id) DO UPDATE SET
                    kind=excluded.kind,
                    status=excluded.status,
                    revision=excluded.revision,
                    payload_json=excluded.payload_json,
                    search_text=excluded.search_text,
                    updated_at=excluded.updated_at
                """,
                (table, org_id, record_id, kind, status, next_rev, encoded, search_text, now),
            )
            self._conn.execute(
                'DELETE FROM sidecar_records_fts WHERE table_name=? AND org_id=? AND record_id=?',
                (table, org_id, record_id),
            )
            if search_text.strip():
                self._conn.execute(
                    'INSERT INTO sidecar_records_fts (table_name, org_id, record_id, search_text) VALUES (?, ?, ?, ?)',
                    (table, org_id, record_id, search_text),
                )
            if outbox_event is not None:
                ev_type, ev_payload = outbox_event
                assert_safe_sidecar_payload(ev_payload)
                self._conn.execute(
                    """
                    INSERT INTO semantic_outbox_events (
                        event_id, org_id, event_type, entity_id, payload_json, created_at, dispatched
                    ) VALUES (?, ?, ?, ?, ?, ?, 0)
                    """,
                    (f'sev_{uuid.uuid4().hex}', org_id, ev_type, record_id,
                     json.dumps(ev_payload, sort_keys=True, ensure_ascii=False), now),
                )
            self._conn.commit()
            return next_rev

    def get_record(self, table: str, org_id: str, record_id: str) -> Optional[dict[str, Any]]:
        self._check_table(table)
        self._check_org(org_id)
        with self.lock:
            row = self._conn.execute(
                'SELECT revision, payload_json, status, kind, updated_at FROM sidecar_records WHERE table_name=? AND org_id=? AND record_id=?',
                (table, org_id, record_id),
            ).fetchone()
            if row is None:
                return None
            data = json.loads(row['payload_json'])
            data['_sidecar_revision'] = int(row['revision'])
            return data

    def list_records(
        self,
        table: str,
        org_id: str,
        *,
        kind: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        self._check_table(table)
        self._check_org(org_id)
        clauses = ['table_name=?', 'org_id=?']
        args: list[Any] = [table, org_id]
        if kind is not None:
            clauses.append('kind=?')
            args.append(kind)
        if status is not None:
            clauses.append('status=?')
            args.append(status)
        sql = (
            f"SELECT revision, payload_json FROM sidecar_records WHERE {' AND '.join(clauses)} "
            'ORDER BY updated_at DESC, record_id ASC LIMIT ?'
        )
        args.append(max(1, int(limit)))
        with self.lock:
            rows = self._conn.execute(sql, tuple(args)).fetchall()
            out = []
            for row in rows:
                item = json.loads(row['payload_json'])
                item['_sidecar_revision'] = int(row['revision'])
                out.append(item)
            return out

    def search_records(self, table: str, org_id: str, query: str, *, limit: int = 50) -> list[dict[str, Any]]:
        self._check_table(table)
        self._check_org(org_id)
        q = (query or '').strip()
        if not q:
            return self.list_records(table, org_id, limit=limit)
        fts_query = _tokenize_fts(q)
        with self.lock:
            rows = []
            if fts_query:
                try:
                    rows = self._conn.execute(
                        """
                        SELECT r.revision, r.payload_json
                        FROM sidecar_records_fts f
                        JOIN sidecar_records r
                          ON r.table_name = f.table_name AND r.org_id = f.org_id AND r.record_id = f.record_id
                        WHERE f.table_name=? AND f.org_id=? AND sidecar_records_fts MATCH ?
                        ORDER BY bm25(sidecar_records_fts)
                        LIMIT ?
                        """,
                        (table, org_id, fts_query, max(1, int(limit))),
                    ).fetchall()
                except sqlite3.OperationalError:
                    rows = []
            # Substring fallback for CJK phrases without whitespace tokenization
            if not rows:
                tokens = [t.lower() for t in q.split() if t.strip()]
                all_rows = self._conn.execute(
                    'SELECT revision, payload_json, search_text FROM sidecar_records WHERE table_name=? AND org_id=? ORDER BY updated_at DESC',
                    (table, org_id),
                ).fetchall()
                for row in all_rows:
                    hay = (row['search_text'] or '').lower()
                    if any(tok in hay for tok in tokens) or q.lower() in hay:
                        rows.append(row)
                        if len(rows) >= limit:
                            break
            out = []
            for row in rows:
                item = json.loads(row['payload_json'])
                item['_sidecar_revision'] = int(row['revision'])
                out.append(item)
            return out

    def delete_record(self, table: str, org_id: str, record_id: str) -> bool:
        self._check_table(table)
        self._check_org(org_id)
        with self.lock:
            cur = self._conn.execute(
                'DELETE FROM sidecar_records WHERE table_name=? AND org_id=? AND record_id=?',
                (table, org_id, record_id),
            )
            self._conn.execute(
                'DELETE FROM sidecar_records_fts WHERE table_name=? AND org_id=? AND record_id=?',
                (table, org_id, record_id),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def mark_event_processed(self, org_id: str, event_id: str, processed_at: str) -> bool:
        self._check_org(org_id)
        with self.lock:
            cur = self._conn.execute(
                'INSERT OR IGNORE INTO semantic_processed_events (org_id, event_id, processed_at) VALUES (?, ?, ?)',
                (org_id, event_id, processed_at),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def is_event_processed(self, org_id: str, event_id: str) -> bool:
        self._check_org(org_id)
        with self.lock:
            row = self._conn.execute(
                'SELECT 1 FROM semantic_processed_events WHERE org_id=? AND event_id=?',
                (org_id, event_id),
            ).fetchone()
            return row is not None

    def list_outbox_events(
        self,
        org_id: str,
        *,
        pending_only: bool = True,
        limit: int = 100,
    ) -> list[SemanticOutboxEvent]:
        self._check_org(org_id)
        where = 'org_id=? AND dispatched=0' if pending_only else 'org_id=?'
        with self.lock:
            rows = self._conn.execute(
                f'SELECT event_id, org_id, event_type, entity_id, payload_json, created_at, dispatched '
                f'FROM semantic_outbox_events WHERE {where} ORDER BY created_at ASC LIMIT ?',
                (org_id, max(1, int(limit))),
            ).fetchall()
            return [
                SemanticOutboxEvent(
                    event_id=r['event_id'],
                    org_id=r['org_id'],
                    event_type=r['event_type'],
                    entity_id=r['entity_id'],
                    payload=json.loads(r['payload_json']),
                    created_at=r['created_at'],
                    dispatched=bool(r['dispatched']),
                )
                for r in rows
            ]

    def mark_outbox_dispatched(self, org_id: str, event_id: str) -> None:
        self._check_org(org_id)
        with self.lock:
            self._conn.execute(
                'UPDATE semantic_outbox_events SET dispatched=1 WHERE org_id=? AND event_id=?',
                (org_id, event_id),
            )
            self._conn.commit()
