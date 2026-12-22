"""Independent Publication state machine & hard candidate gates (ADR-IKC-002 Rev 1.1)."""
from __future__ import annotations

import uuid
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from typing import Any, Optional

from ..exceptions import ConflictError, PermissionDeniedError, ValidationError


PUBLICATION_STATES = frozenset({
    'unpublished',
    'partial',
    'pending_review',
    'published',
    'restricted',
    'withdrawn',
})

# Sources that are code-level FORBIDDEN from single-step auto-publishing to authoritative/public knowledge.
CANDIDATE_ONLY_ORIGINS = frozenset({
    'collaboration',
    'meeting',
    'chat',
    'email',
    'ai_inferred',
    'knowledge_derived_asset',
    'cogniweave_memory',
})


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class PublicationRecord:
    publication_id: str
    tenant_id: str
    asset_id: str
    job_id: str
    origin_kind: str
    state: str
    visibility: str  # hidden | visible | restricted
    whole_document_atomic_publication: bool
    ownership_verified: bool
    target_space_visibility: str  # private | department | public
    usage_purposes: tuple[str, ...]
    approved_by: Optional[str] = None
    decision_reason: Optional[str] = None
    updated_at: str = ''


class PublicationGate:
    """Enforces atomic publication, candidate-only gates, and ownership checks for public spaces."""

    def __init__(self, sidecar) -> None:
        self.sidecar = sidecar

    def create_initial_record(
        self,
        *,
        tenant_id: str,
        asset_id: str,
        job_id: str,
        origin_kind: str,
        whole_document_atomic_publication: bool = True,
        ownership_verified: bool = True,
        target_space_visibility: str = 'department',
        auto_publish_requested: bool = False,
        sar_verified_complete: bool = True,
        usage_purposes: tuple[str, ...] = ('agent_rag',),
    ) -> PublicationRecord:
        if not usage_purposes:
            usage_purposes = ('agent_rag',)
        # Unknown ownership can NEVER enter a public space.
        if not ownership_verified and target_space_visibility == 'public':
            raise PermissionDeniedError('OWNERSHIP_UNVERIFIED_PUBLIC_SPACE_FORBIDDEN')

        # Code-level gate: collaboration / AI-inferred / Tier 3 derived / CogniWeave memory
        # MUST land in pending_review or unpublished and can NEVER auto-publish.
        if origin_kind in CANDIDATE_ONLY_ORIGINS or not ownership_verified:
            state = 'pending_review' if ownership_verified else 'unpublished'
            visibility = 'hidden'
        elif not sar_verified_complete:
            # SAR incomplete output cannot auto-publish as authoritative visible knowledge
            state = 'pending_review'
            visibility = 'hidden'
        elif auto_publish_requested and not whole_document_atomic_publication:
            state = 'published'
            visibility = 'visible'
        else:
            state = 'unpublished'
            visibility = 'hidden'

        rec = PublicationRecord(
            publication_id=f'pub_{uuid.uuid4().hex[:16]}',
            tenant_id=tenant_id,
            asset_id=asset_id,
            job_id=job_id,
            origin_kind=origin_kind,
            state=state,
            visibility=visibility,
            whole_document_atomic_publication=whole_document_atomic_publication,
            ownership_verified=ownership_verified,
            target_space_visibility=target_space_visibility,
            usage_purposes=tuple(usage_purposes),
            updated_at=_utc_now(),
        )
        self.sidecar.put_record(
            'publications', tenant_id, rec.publication_id, asdict(rec),
            kind=origin_kind, status=state,
            outbox_event=('ikc.publication.created', {'publication_id': rec.publication_id, 'asset_id': asset_id, 'state': state}),
        )
        return rec

    def publish(
        self,
        *,
        tenant_id: str,
        publication_id: str,
        approver_id: str,
        production_completed: bool,
        human_confirmed: bool = False,
        reason: str = '',
    ) -> PublicationRecord:
        raw = self.sidecar.get_record('publications', tenant_id, publication_id)
        if raw is None:
            raise ValidationError('PUBLICATION_NOT_FOUND')
        if raw['state'] == 'withdrawn':
            raise ConflictError('PUBLICATION_ALREADY_WITHDRAWN')
        if raw['whole_document_atomic_publication'] and not production_completed:
            raise ConflictError('ATOMIC_PUBLICATION_REQUIRES_COMPLETED_PRODUCTION')
        if not raw['ownership_verified'] and raw['target_space_visibility'] == 'public':
            raise PermissionDeniedError('OWNERSHIP_UNVERIFIED_PUBLIC_SPACE_FORBIDDEN')
        if raw['origin_kind'] in CANDIDATE_ONLY_ORIGINS and not human_confirmed:
            raise PermissionDeniedError('HUMAN_CONFIRMATION_REQUIRED_FOR_CANDIDATE_ORIGIN')
        if not approver_id or not approver_id.strip():
            raise ValidationError('APPROVER_ID_REQUIRED')

        updated = dict(raw)
        updated.pop('_sidecar_revision', None)
        updated['state'] = 'published'
        updated['visibility'] = 'visible'
        updated['approved_by'] = approver_id
        updated['decision_reason'] = reason or 'approved'
        updated['updated_at'] = _utc_now()
        self.sidecar.put_record(
            'publications', tenant_id, publication_id, updated,
            kind=updated['origin_kind'], status='published',
            outbox_event=('ikc.publication.published', {'publication_id': publication_id, 'asset_id': updated['asset_id']}),
        )
        return _to_record(updated)

    def withdraw(self, *, tenant_id: str, publication_id: str, actor_id: str, reason: str = 'withdrawn') -> PublicationRecord:
        raw = self.sidecar.get_record('publications', tenant_id, publication_id)
        if raw is None:
            raise ValidationError('PUBLICATION_NOT_FOUND')
        updated = dict(raw)
        updated.pop('_sidecar_revision', None)
        updated['state'] = 'withdrawn'
        updated['visibility'] = 'hidden'
        updated['approved_by'] = actor_id
        updated['decision_reason'] = reason
        updated['updated_at'] = _utc_now()
        self.sidecar.put_record(
            'publications', tenant_id, publication_id, updated,
            kind=updated['origin_kind'], status='withdrawn',
            outbox_event=('ikc.publication.withdrawn', {'publication_id': publication_id, 'asset_id': updated['asset_id']}),
        )
        return _to_record(updated)

    def get(self, tenant_id: str, publication_id: str) -> Optional[PublicationRecord]:
        raw = self.sidecar.get_record('publications', tenant_id, publication_id)
        return _to_record(raw) if raw else None


def _to_record(raw: dict[str, Any]) -> PublicationRecord:
    return PublicationRecord(
        publication_id=raw['publication_id'],
        tenant_id=raw['tenant_id'],
        asset_id=raw['asset_id'],
        job_id=raw['job_id'],
        origin_kind=raw['origin_kind'],
        state=raw['state'],
        visibility=raw['visibility'],
        whole_document_atomic_publication=bool(raw['whole_document_atomic_publication']),
        ownership_verified=bool(raw['ownership_verified']),
        target_space_visibility=raw['target_space_visibility'],
        usage_purposes=tuple(raw.get('usage_purposes') or ('agent_rag',)),
        approved_by=raw.get('approved_by'),
        decision_reason=raw.get('decision_reason'),
        updated_at=raw.get('updated_at', ''),
    )
