"""Independent PostgreSQL Sidecar Store in dedicated schema ks_semantic with FORCE RLS (ADR-SEM-001).

Never touches Core public schema or Core migrations. Lazily imports psycopg via pg_support
so python3 -S environments without [postgres] extra can import this module cleanly.
"""
from __future__ import annotations

import json
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Optional

from ..exceptions import ConflictError, ValidationError
from .sidecar_protocol import (
    SIDECAR_SCHEMA_VERSION,
    SemanticOutboxEvent,
    assert_safe_sidecar_payload,
)
from .sidecar_sqlite import ALLOWED_TABLES

POSTGRES_SIDECAR_SCHEMA_SQL = """
CREATE SCHEMA IF NOT EXISTS ks_semantic;

CREATE TABLE IF NOT EXISTS ks_semantic.semantic_schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS ks_semantic.sidecar_records (
    table_name TEXT NOT NULL,
    org_id TEXT NOT NULL,
    record_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    revision INTEGER NOT NULL DEFAULT 1,
    payload_json JSONB NOT NULL,
    search_text TEXT NOT NULL DEFAULT '',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (table_name, org_id, record_id)
);

CREATE INDEX IF NOT EXISTS idx_ks_semantic_records_lookup
    ON ks_semantic.sidecar_records (table_name, org_id, kind, status);

CREATE TABLE IF NOT EXISTS ks_semantic.semantic_processed_events (
    org_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    processed_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (org_id, event_id)
);

CREATE TABLE IF NOT EXISTS ks_semantic.semantic_outbox_events (
    event_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    payload_json JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    dispatched BOOLEAN NOT NULL DEFAULT FALSE
);

CREATE INDEX IF NOT EXISTS idx_ks_semantic_outbox_pending
    ON ks_semantic.semantic_outbox_events (org_id, dispatched, created_at);
"""

POSTGRES_SIDECAR_RLS_TABLES = (
    'ks_semantic.sidecar_records',
    'ks_semantic.semantic_processed_events',
    'ks_semantic.semantic_outbox_events',
)


def build_rls_statements() -> list[str]:
    stmts: list[str] = []
    for tbl in POSTGRES_SIDECAR_RLS_TABLES:
        policy_name = f"rls_{tbl.replace('.', '_')}"
        stmts.append(f'ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY')
        stmts.append(f'ALTER TABLE {tbl} FORCE ROW LEVEL SECURITY')
        stmts.append(f'DROP POLICY IF EXISTS {policy_name} ON {tbl}')
        stmts.append(
            f"CREATE POLICY {policy_name} ON {tbl} "
            "USING (org_id = current_setting('app.current_org_id', true)) "
            "WITH CHECK (org_id = current_setting('app.current_org_id', true))"
        )
    return stmts


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class PostgresSidecarStore:
    """PostgreSQL ks_semantic sidecar store enforcing transaction-local SET LOCAL app.current_org_id."""

    schema_version = SIDECAR_SCHEMA_VERSION

    def __init__(self, dsn: str, *, enable_rls: bool = True, org_id: Optional[str] = None, migrate: bool = True) -> None:
        from .pg_support import connect, driver
        self.lock = threading.RLock()
        self.org_id = org_id
        self.enable_rls = enable_rls
        self._pg = driver()
        self.db = connect(dsn)
        try:
            if migrate:
                self._apply_migrations()
        except BaseException:
            self.db.close()
            raise

    def _apply_migrations(self) -> None:
        with self.lock, self.db.transaction():
            with self.db.cursor() as cur:
                cur.execute(POSTGRES_SIDECAR_SCHEMA_SQL)
                if self.enable_rls:
                    for stmt in build_rls_statements():
                        cur.execute(stmt)
                cur.execute(
                    'INSERT INTO ks_semantic.semantic_schema_migrations (version) VALUES (%s) ON CONFLICT DO NOTHING',
                    (SIDECAR_SCHEMA_VERSION,),
                )

    @contextmanager
    def tenant_scope(self, org_id: str):
        if not isinstance(org_id, str) or not org_id.strip():
            raise ValidationError('TENANT_ORG_ID_REQUIRED')
        if self.org_id is not None and org_id != self.org_id:
            raise ConflictError('TENANT_MISMATCH')
        with self.lock, self.db.transaction():
            with self.db.cursor() as cur:
                cur.execute("SELECT set_config('app.current_org_id', %s, true)", (org_id,))
                yield cur

    def close(self) -> None:
        with self.lock:
            self.db.close()

    def _check_table(self, table: str) -> None:
        if table not in ALLOWED_TABLES:
            raise ValidationError(f'INVALID_SIDECAR_TABLE:{table}')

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
        assert_safe_sidecar_payload(payload)
        now = _utc_now()
        with self.tenant_scope(org_id) as cur:
            cur.execute(
                'SELECT revision FROM ks_semantic.sidecar_records WHERE table_name=%s AND org_id=%s AND record_id=%s',
                (table, org_id, record_id),
            )
            row = cur.fetchone()
            current_rev = int(row[0]) if row else 0
            if expected_revision is not None and current_rev != expected_revision:
                raise ConflictError('STALE_SIDECAR_REVISION')
            next_rev = revision if revision is not None else (current_rev + 1)
            encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False)
            cur.execute(
                """
                INSERT INTO ks_semantic.sidecar_records (
                    table_name, org_id, record_id, kind, status, revision, payload_json, search_text, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s)
                ON CONFLICT (table_name, org_id, record_id) DO UPDATE SET
                    kind=EXCLUDED.kind,
                    status=EXCLUDED.status,
                    revision=EXCLUDED.revision,
                    payload_json=EXCLUDED.payload_json,
                    search_text=EXCLUDED.search_text,
                    updated_at=EXCLUDED.updated_at
                """,
                (table, org_id, record_id, kind, status, next_rev, encoded, search_text, now),
            )
            if outbox_event is not None:
                ev_type, ev_payload = outbox_event
                assert_safe_sidecar_payload(ev_payload)
                cur.execute(
                    """
                    INSERT INTO ks_semantic.semantic_outbox_events (
                        event_id, org_id, event_type, entity_id, payload_json, created_at, dispatched
                    ) VALUES (%s, %s, %s, %s, %s::jsonb, %s, FALSE)
                    """,
                    (f'sev_{uuid.uuid4().hex}', org_id, ev_type, record_id,
                     json.dumps(ev_payload, sort_keys=True, ensure_ascii=False), now),
                )
            return next_rev

    def get_record(self, table: str, org_id: str, record_id: str) -> Optional[dict[str, Any]]:
        self._check_table(table)
        with self.tenant_scope(org_id) as cur:
            cur.execute(
                'SELECT revision, payload_json FROM ks_semantic.sidecar_records WHERE table_name=%s AND org_id=%s AND record_id=%s',
                (table, org_id, record_id),
            )
            row = cur.fetchone()
            if not row:
                return None
            data = row[1] if isinstance(row[1], dict) else json.loads(row[1])
            data['_sidecar_revision'] = int(row[0])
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
        clauses = ['table_name=%s', 'org_id=%s']
        args: list[Any] = [table, org_id]
        if kind is not None:
            clauses.append('kind=%s')
            args.append(kind)
        if status is not None:
            clauses.append('status=%s')
            args.append(status)
        args.append(max(1, int(limit)))
        with self.tenant_scope(org_id) as cur:
            cur.execute(
                f"SELECT revision, payload_json FROM ks_semantic.sidecar_records WHERE {' AND '.join(clauses)} "
                'ORDER BY updated_at DESC, record_id ASC LIMIT %s',
                tuple(args),
            )
            out = []
            for rev, body in cur.fetchall():
                item = body if isinstance(body, dict) else json.loads(body)
                item['_sidecar_revision'] = int(rev)
                out.append(item)
            return out

    def search_records(self, table: str, org_id: str, query: str, *, limit: int = 50) -> list[dict[str, Any]]:
        self._check_table(table)
        q = (query or '').strip()
        if not q:
            return self.list_records(table, org_id, limit=limit)
        with self.tenant_scope(org_id) as cur:
            cur.execute(
                """
                SELECT revision, payload_json FROM ks_semantic.sidecar_records
                WHERE table_name=%s AND org_id=%s AND search_text ILIKE %s
                ORDER BY updated_at DESC LIMIT %s
                """,
                (table, org_id, f'%{q}%', max(1, int(limit))),
            )
            out = []
            for rev, body in cur.fetchall():
                item = body if isinstance(body, dict) else json.loads(body)
                item['_sidecar_revision'] = int(rev)
                out.append(item)
            return out

    def delete_record(self, table: str, org_id: str, record_id: str) -> bool:
        self._check_table(table)
        with self.tenant_scope(org_id) as cur:
            cur.execute(
                'DELETE FROM ks_semantic.sidecar_records WHERE table_name=%s AND org_id=%s AND record_id=%s',
                (table, org_id, record_id),
            )
            return cur.rowcount > 0

    def mark_event_processed(self, org_id: str, event_id: str, processed_at: str) -> bool:
        with self.tenant_scope(org_id) as cur:
            cur.execute(
                'INSERT INTO ks_semantic.semantic_processed_events (org_id, event_id, processed_at) '
                'VALUES (%s, %s, %s) ON CONFLICT DO NOTHING',
                (org_id, event_id, processed_at),
            )
            return cur.rowcount > 0

    def is_event_processed(self, org_id: str, event_id: str) -> bool:
        with self.tenant_scope(org_id) as cur:
            cur.execute(
                'SELECT 1 FROM ks_semantic.semantic_processed_events WHERE org_id=%s AND event_id=%s',
                (org_id, event_id),
            )
            return cur.fetchone() is not None

    def list_outbox_events(self, org_id: str, *, pending_only: bool = True, limit: int = 100) -> list[SemanticOutboxEvent]:
        where = 'org_id=%s AND dispatched=FALSE' if pending_only else 'org_id=%s'
        with self.tenant_scope(org_id) as cur:
            cur.execute(
                f'SELECT event_id, org_id, event_type, entity_id, payload_json, created_at, dispatched '
                f'FROM ks_semantic.semantic_outbox_events WHERE {where} ORDER BY created_at ASC LIMIT %s',
                (org_id, max(1, int(limit))),
            )
            return [
                SemanticOutboxEvent(
                    event_id=r[0],
                    org_id=r[1],
                    event_type=r[2],
                    entity_id=r[3],
                    payload=r[4] if isinstance(r[4], dict) else json.loads(r[4]),
                    created_at=str(r[5]),
                    dispatched=bool(r[6]),
                )
                for r in cur.fetchall()
            ]

    def mark_outbox_dispatched(self, org_id: str, event_id: str) -> None:
        with self.tenant_scope(org_id) as cur:
            cur.execute(
                'UPDATE ks_semantic.semantic_outbox_events SET dispatched=TRUE WHERE org_id=%s AND event_id=%s',
                (org_id, event_id),
            )
