"""Terminology Registry & 6-state SemanticMapping lifecycle with structured license metadata."""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Optional, Sequence

from ..exceptions import ConflictError, NotFoundError, ValidationError
from ..storage.sidecar_protocol import assert_safe_sidecar_payload
from .foundation import MAPPING_STATES, USAGE_PURPOSES, utc_now, validate_choice


VALID_LICENSE_TYPES = frozenset({
    'proprietary_internal',
    'cc_by_4',
    'cc_by_sa_4',
    'mit',
    'apache_2',
    'restricted_vendor',
    'public_domain',
})

ALLOWED_MAPPING_TRANSITIONS: dict[str, set[str]] = {
    'candidate': {'under_review', 'approved', 'disputed', 'rejected'},
    'under_review': {'approved', 'disputed', 'rejected'},
    'approved': {'disputed', 'deprecated'},
    'disputed': {'under_review', 'approved', 'deprecated', 'rejected'},
    'deprecated': {'under_review'},
    'rejected': {'candidate'},
}


@dataclass(frozen=True)
class LicenseMetadata:
    license_type: str
    redistributable: bool
    commercial_use: bool
    attribution_required: bool
    allowed_purposes: tuple[str, ...] = ('agent_rag', 'enterprise_search')
    source_attribution: str = ''

    def to_dict(self) -> dict[str, Any]:
        return {
            'license_type': self.license_type,
            'redistributable': self.redistributable,
            'commercial_use': self.commercial_use,
            'attribution_required': self.attribution_required,
            'allowed_purposes': list(self.allowed_purposes),
            'source_attribution': self.source_attribution,
        }


@dataclass(frozen=True)
class TerminologyEntry:
    term_id: str
    tenant_id: str
    canonical_term: str
    synonyms: tuple[str, ...]
    domain: str
    definition: str
    semantic_type_id: Optional[str]
    lifecycle_status: str
    license_metadata: LicenseMetadata
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            'term_id': self.term_id,
            'tenant_id': self.tenant_id,
            'canonical_term': self.canonical_term,
            'synonyms': list(self.synonyms),
            'domain': self.domain,
            'definition': self.definition,
            'semantic_type_id': self.semantic_type_id,
            'lifecycle_status': self.lifecycle_status,
            'license_metadata': self.license_metadata.to_dict(),
            'updated_at': self.updated_at,
        }


@dataclass(frozen=True)
class SemanticMappingRecord:
    mapping_id: str
    tenant_id: str
    source_system_id: str
    source_label: str
    target_term_id: str
    target_semantic_type_id: Optional[str]
    state: str
    confidence: float
    proposed_by: str
    reviewed_by: Optional[str]
    review_note: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            'mapping_id': self.mapping_id,
            'tenant_id': self.tenant_id,
            'source_system_id': self.source_system_id,
            'source_label': self.source_label,
            'target_term_id': self.target_term_id,
            'target_semantic_type_id': self.target_semantic_type_id,
            'state': self.state,
            'confidence': self.confidence,
            'proposed_by': self.proposed_by,
            'reviewed_by': self.reviewed_by,
            'review_note': self.review_note,
            'updated_at': self.updated_at,
        }


class TerminologyRegistry:
    """Manages enterprise vocabulary, license governance, and 6-state semantic mappings."""

    def __init__(self, sidecar) -> None:
        self.sidecar = sidecar

    def register_term(
        self,
        *,
        tenant_id: str,
        term_id: str,
        canonical_term: str,
        domain: str,
        definition: str,
        synonyms: Sequence[str] = (),
        semantic_type_id: Optional[str] = None,
        lifecycle_status: str = 'approved',
        license_metadata: Optional[LicenseMetadata | dict[str, Any]] = None,
    ) -> TerminologyEntry:
        if not term_id.strip() or not canonical_term.strip():
            raise ValidationError('TERM_ID_AND_CANONICAL_TERM_REQUIRED')
        validate_choice(lifecycle_status, MAPPING_STATES, 'INVALID_TERM_STATUS')

        if license_metadata is None:
            lic = LicenseMetadata(
                license_type='proprietary_internal',
                redistributable=False,
                commercial_use=True,
                attribution_required=False,
            )
        elif isinstance(license_metadata, LicenseMetadata):
            lic = license_metadata
        else:
            lic_type = str(license_metadata.get('license_type', 'proprietary_internal'))
            validate_choice(lic_type, VALID_LICENSE_TYPES, 'INVALID_LICENSE_TYPE')
            purposes = tuple(license_metadata.get('allowed_purposes') or ('agent_rag', 'enterprise_search'))
            for p in purposes:
                validate_choice(p, USAGE_PURPOSES, 'INVALID_LICENSE_PURPOSE')
            lic = LicenseMetadata(
                license_type=lic_type,
                redistributable=bool(license_metadata.get('redistributable', False)),
                commercial_use=bool(license_metadata.get('commercial_use', True)),
                attribution_required=bool(license_metadata.get('attribution_required', False)),
                allowed_purposes=purposes,
                source_attribution=str(license_metadata.get('source_attribution', '')),
            )
        validate_choice(lic.license_type, VALID_LICENSE_TYPES, 'INVALID_LICENSE_TYPE')

        entry = TerminologyEntry(
            term_id=term_id.strip(),
            tenant_id=tenant_id,
            canonical_term=canonical_term.strip(),
            synonyms=tuple(dict.fromkeys(s.strip() for s in synonyms if s and s.strip())),
            domain=domain.strip() or 'enterprise',
            definition=definition.strip(),
            semantic_type_id=semantic_type_id,
            lifecycle_status=lifecycle_status,
            license_metadata=lic,
            updated_at=utc_now(),
        )
        payload = entry.to_dict()
        assert_safe_sidecar_payload(payload)
        search_text = ' '.join(
            [entry.canonical_term, entry.domain, entry.definition] + list(entry.synonyms)
        )
        self.sidecar.put_record(
            'terminology',
            tenant_id,
            entry.term_id,
            payload,
            kind=entry.domain,
            status=entry.lifecycle_status,
            search_text=search_text,
        )
        return entry

    def lookup_terminology(
        self,
        tenant_id: str,
        query: str,
        *,
        domain: Optional[str] = None,
        include_unapproved: bool = False,
        purpose: Optional[str] = None,
        limit: int = 20,
    ) -> list[TerminologyEntry]:
        rows = self.sidecar.search_records('terminology', tenant_id, query, limit=max(limit * 3, 30))
        out: list[TerminologyEntry] = []
        for raw in rows:
            if domain and raw.get('domain') != domain:
                continue
            if not include_unapproved and raw.get('lifecycle_status') != 'approved':
                continue
            if purpose:
                allowed_purposes = (raw.get('license_metadata') or {}).get('allowed_purposes') or []
                if purpose not in allowed_purposes:
                    continue
            out.append(self._term_from_dict(raw))
            if len(out) >= limit:
                break
        return out

    def propose_mapping(
        self,
        *,
        tenant_id: str,
        source_system_id: str,
        source_label: str,
        target_term_id: str,
        proposed_by: str,
        confidence: float = 0.75,
        target_semantic_type_id: Optional[str] = None,
        mapping_id: Optional[str] = None,
    ) -> SemanticMappingRecord:
        if self.sidecar.get_record('terminology', tenant_id, target_term_id) is None:
            raise NotFoundError(f'TERM_NOT_FOUND:{target_term_id}')
        if not (0.0 <= float(confidence) <= 1.0):
            raise ValidationError('INVALID_MAPPING_CONFIDENCE')
        mid = mapping_id or f'map_{uuid.uuid4().hex[:16]}'
        rec = SemanticMappingRecord(
            mapping_id=mid,
            tenant_id=tenant_id,
            source_system_id=source_system_id.strip(),
            source_label=source_label.strip(),
            target_term_id=target_term_id,
            target_semantic_type_id=target_semantic_type_id,
            state='candidate',
            confidence=float(confidence),
            proposed_by=proposed_by.strip(),
            reviewed_by=None,
            review_note='',
            updated_at=utc_now(),
        )
        payload = rec.to_dict()
        assert_safe_sidecar_payload(payload)
        self.sidecar.put_record(
            'semantic_mappings',
            tenant_id,
            mid,
            payload,
            kind=rec.source_system_id,
            status=rec.state,
            search_text=f'{rec.source_system_id} {rec.source_label} {rec.target_term_id}',
        )
        return rec

    def transition_mapping_state(
        self,
        *,
        tenant_id: str,
        mapping_id: str,
        new_state: str,
        reviewer_id: str,
        review_note: str = '',
    ) -> SemanticMappingRecord:
        validate_choice(new_state, MAPPING_STATES, 'INVALID_MAPPING_STATE')
        if not reviewer_id.strip():
            raise ValidationError('REVIEWER_ID_REQUIRED')
        raw = self.sidecar.get_record('semantic_mappings', tenant_id, mapping_id)
        if raw is None:
            raise NotFoundError(f'SEMANTIC_MAPPING_NOT_FOUND:{mapping_id}')
        current = raw['state']
        if new_state not in ALLOWED_MAPPING_TRANSITIONS.get(current, set()):
            raise ConflictError(f'INVALID_MAPPING_TRANSITION:{current}->{new_state}')
        updated = dict(raw)
        updated.pop('_sidecar_revision', None)
        updated['state'] = new_state
        updated['reviewed_by'] = reviewer_id.strip()
        updated['review_note'] = review_note.strip()
        updated['updated_at'] = utc_now()
        self.sidecar.put_record(
            'semantic_mappings',
            tenant_id,
            mapping_id,
            updated,
            kind=updated['source_system_id'],
            status=new_state,
            search_text=f"{updated['source_system_id']} {updated['source_label']} {updated['target_term_id']}",
            outbox_event=('semantic.mapping.transitioned', {'mapping_id': mapping_id, 'state': new_state}),
        )
        return self._mapping_from_dict(updated)

    def list_mappings(
        self,
        tenant_id: str,
        *,
        state: Optional[str] = None,
        source_system_id: Optional[str] = None,
        limit: int = 200,
    ) -> list[SemanticMappingRecord]:
        rows = self.sidecar.list_records(
            'semantic_mappings', tenant_id, kind=source_system_id, status=state, limit=limit,
        )
        return [self._mapping_from_dict(r) for r in rows]

    def _term_from_dict(self, raw: dict[str, Any]) -> TerminologyEntry:
        lic_raw = raw.get('license_metadata') or {}
        lic = LicenseMetadata(
            license_type=lic_raw.get('license_type', 'proprietary_internal'),
            redistributable=bool(lic_raw.get('redistributable', False)),
            commercial_use=bool(lic_raw.get('commercial_use', True)),
            attribution_required=bool(lic_raw.get('attribution_required', False)),
            allowed_purposes=tuple(lic_raw.get('allowed_purposes', ('agent_rag',))),
            source_attribution=lic_raw.get('source_attribution', ''),
        )
        return TerminologyEntry(
            term_id=raw['term_id'],
            tenant_id=raw['tenant_id'],
            canonical_term=raw['canonical_term'],
            synonyms=tuple(raw.get('synonyms', ())),
            domain=raw.get('domain', 'enterprise'),
            definition=raw.get('definition', ''),
            semantic_type_id=raw.get('semantic_type_id'),
            lifecycle_status=raw.get('lifecycle_status', 'approved'),
            license_metadata=lic,
            updated_at=raw.get('updated_at', ''),
        )

    def _mapping_from_dict(self, raw: dict[str, Any]) -> SemanticMappingRecord:
        return SemanticMappingRecord(
            mapping_id=raw['mapping_id'],
            tenant_id=raw['tenant_id'],
            source_system_id=raw['source_system_id'],
            source_label=raw['source_label'],
            target_term_id=raw['target_term_id'],
            target_semantic_type_id=raw.get('target_semantic_type_id'),
            state=raw['state'],
            confidence=float(raw.get('confidence', 0.0)),
            proposed_by=raw.get('proposed_by', ''),
            reviewed_by=raw.get('reviewed_by'),
            review_note=raw.get('review_note', ''),
            updated_at=raw.get('updated_at', ''),
        )
