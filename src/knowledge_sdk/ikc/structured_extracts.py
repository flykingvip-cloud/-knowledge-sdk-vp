"""Structured knowledge extracts (clauses, facts, decisions, action items) with native anchors."""
from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

from .adapters import ExtractedUnit


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class StructuredExtractRecord:
    extract_id: str
    tenant_id: str
    asset_id: str
    unit_kind: str
    text: str
    anchor_kind: str
    anchor_locator: dict[str, Any]
    excerpt_sha256: str
    trust_tier: str
    status: str  # candidate | confirmed | disputed | revoked
    created_at: str


class StructuredExtractStore:
    def __init__(self, sidecar) -> None:
        self.sidecar = sidecar

    def save_units(
        self,
        *,
        tenant_id: str,
        asset_id: str,
        units: list[ExtractedUnit],
        initial_status: str = 'candidate',
    ) -> list[StructuredExtractRecord]:
        now = _utc_now()
        records: list[StructuredExtractRecord] = []
        for u in units:
            rec = StructuredExtractRecord(
                extract_id=f'ext_{uuid.uuid4().hex[:16]}',
                tenant_id=tenant_id,
                asset_id=asset_id,
                unit_kind=u.unit_kind,
                text=u.text,
                anchor_kind=u.anchor.anchor_kind,
                anchor_locator=dict(u.anchor.locator),
                excerpt_sha256=u.anchor.excerpt_sha256,
                trust_tier=u.trust_tier,
                status=initial_status,
                created_at=now,
            )
            self.sidecar.put_record(
                'structured_extracts', tenant_id, rec.extract_id, asdict(rec),
                kind=u.unit_kind, status=initial_status, search_text=u.text,
            )
            records.append(rec)
        return records

    def list_for_asset(self, tenant_id: str, asset_id: str) -> list[dict[str, Any]]:
        return [
            r for r in self.sidecar.list_records('structured_extracts', tenant_id, limit=2000)
            if r.get('asset_id') == asset_id
        ]

    def confirm_asset_extracts(self, tenant_id: str, asset_id: str) -> int:
        updated_count = 0
        for rec in self.list_for_asset(tenant_id, asset_id):
            if rec.get('status') == 'candidate':
                updated = dict(rec)
                updated.pop('_sidecar_revision', None)
                updated['status'] = 'confirmed'
                self.sidecar.put_record(
                    'structured_extracts', tenant_id, updated['extract_id'], updated,
                    kind=updated.get('unit_kind', ''), status='confirmed', search_text=updated.get('text', ''),
                )
                updated_count += 1
        return updated_count

