"""Server-side Knowledge Gap Registry (strictly restricted to governance/audit admins)."""
from __future__ import annotations

import uuid
from typing import Any, Optional

from ..exceptions import PermissionDeniedError, ValidationError
from ..storage.sidecar_protocol import assert_safe_sidecar_payload
from .foundation import is_governance_auditor, utc_now, validate_choice


GAP_CATEGORIES = (
    'missing_knowledge',
    'stale_snapshot',
    'missing_ontology_type',
    'ambiguous_terminology',
    'unapproved_metric',
    'missing_evidence_link',
)


class KnowledgeGapRegistry:
    """Records enterprise knowledge gaps for governance curation without leaking into agent views."""

    def __init__(self, sidecar) -> None:
        self.sidecar = sidecar

    def record_gap(
        self,
        *,
        tenant_id: str,
        category: str,
        topic_summary: str,
        domain: str = 'enterprise',
        related_semantic_type_id: Optional[str] = None,
        request_trace_id: Optional[str] = None,
    ) -> dict[str, Any]:
        validate_choice(category, GAP_CATEGORIES, 'INVALID_KNOWLEDGE_GAP_CATEGORY')
        if not topic_summary.strip():
            raise ValidationError('GAP_TOPIC_SUMMARY_REQUIRED')
        gap_id = f'gap_{uuid.uuid4().hex[:16]}'
        payload = {
            'gap_id': gap_id,
            'tenant_id': tenant_id,
            'category': category,
            'domain': domain.strip() or 'enterprise',
            'topic_summary': topic_summary.strip(),
            'related_semantic_type_id': related_semantic_type_id,
            'request_trace_id': request_trace_id,
            'status': 'open',
            'recorded_at': utc_now(),
        }
        assert_safe_sidecar_payload(payload)
        self.sidecar.put_record(
            'knowledge_gaps',
            tenant_id,
            gap_id,
            payload,
            kind=category,
            status='open',
            search_text=f"{category} {payload['domain']} {payload['topic_summary']}",
        )
        return payload

    def list_gaps_for_governance(
        self,
        *,
        access_context: dict[str, Any],
        status: Optional[str] = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Strictly restricted to domain governance admins; NEVER callable by normal agent/end_user."""
        if not is_governance_auditor(access_context.get('role_codes') or ()):
            raise PermissionDeniedError('KNOWLEDGE_GAPS_RESTRICTED_TO_GOVERNANCE_ADMINS')
        tenant_id = str(access_context.get('tenant_id') or '').strip()
        if not tenant_id:
            raise ValidationError('ACCESS_CONTEXT_TENANT_REQUIRED')
        rows = self.sidecar.list_records('knowledge_gaps', tenant_id, status=status, limit=limit)
        out = []
        for r in rows:
            clean = dict(r)
            clean.pop('_sidecar_revision', None)
            out.append(clean)
        return out
