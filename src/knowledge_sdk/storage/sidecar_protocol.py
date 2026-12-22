"""Protocol and immutable reference primitives for KnowledgeSidecarStore (ADR-SEM-001)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional, Protocol, Sequence


SIDECAR_SCHEMA_VERSION = 1

FORBIDDEN_SIDECAR_KEYS = frozenset({
    'api_key', 'api_token', 'password', 'passwd', 'bearer_token', 'secret',
    'credential', 'access_token', 'private_key', 'dsn', 'connection_string',
    'jdbc_url', 'authorization', 'app_secret', 'appSecret', 'open_token',
    'openToken', 'cookie', 'cookies', 'raw_sql', 'sql_query', 'db_host',
    'computed_value', 'redacted_unauthorized_count', 'redaction_code',
})


def walk_keys(value: Any):
    if isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from walk_keys(v)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from walk_keys(item)


def assert_safe_sidecar_payload(payload: Any) -> None:
    found = set(walk_keys(payload)) & FORBIDDEN_SIDECAR_KEYS
    if found:
        from ..exceptions import ValidationError
        raise ValidationError(f'FORBIDDEN_FIELD_DETECTED:{sorted(found)[0]}')


@dataclass(frozen=True)
class CoreReference:
    org_id: str
    target_kind: str  # document | kb | anchor
    kb_id: Optional[str] = None
    doc_id: Optional[str] = None
    version: Optional[int] = None
    anchor_id: Optional[str] = None
    source_uri: Optional[str] = None
    captured_source_generation: int = 1


@dataclass(frozen=True)
class SemanticOutboxEvent:
    event_id: str
    org_id: str
    event_type: str
    entity_id: str
    payload: dict[str, Any]
    created_at: str
    dispatched: bool = False


@dataclass(frozen=True)
class ReconciliationReport:
    org_id: str
    checked_resources: int
    checked_relations: int
    orphaned_marked: int
    stale_version_marked: int
    revoked_marked: int
    reconciled_at: str


class SidecarStoreProtocol(Protocol):
    schema_version: int

    def close(self) -> None: ...
    def put_record(self, table: str, org_id: str, record_id: str, payload: dict[str, Any], *,
                   kind: str = '', status: str = 'active', revision: int = 1,
                   search_text: str = '', outbox_event: Optional[tuple[str, dict[str, Any]]] = None) -> int: ...
    def get_record(self, table: str, org_id: str, record_id: str) -> Optional[dict[str, Any]]: ...
    def list_records(self, table: str, org_id: str, *, kind: Optional[str] = None,
                     status: Optional[str] = None, limit: int = 500) -> list[dict[str, Any]]: ...
    def search_records(self, table: str, org_id: str, query: str, *, limit: int = 50) -> list[dict[str, Any]]: ...
    def delete_record(self, table: str, org_id: str, record_id: str) -> bool: ...
    def mark_event_processed(self, org_id: str, event_id: str, processed_at: str) -> bool: ...
    def is_event_processed(self, org_id: str, event_id: str) -> bool: ...
    def list_outbox_events(self, org_id: str, *, pending_only: bool = True, limit: int = 100) -> list[SemanticOutboxEvent]: ...
    def mark_outbox_dispatched(self, org_id: str, event_id: str) -> None: ...
