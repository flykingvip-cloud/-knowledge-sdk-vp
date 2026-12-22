"""Core semantic primitives, constants, and canonical helpers (ADR-SEM-001 / V3.1)."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from ..exceptions import ValidationError


TRUST_TIERS = (
    'source_fact',
    'verified_business_fact',
    'extracted_fact',
    'curated_knowledge',
    'inferred_fact',
    'disputed_fact',
)

RESOURCE_TYPES = (
    'document_asset',
    'structured_extract',
    'table_asset',
    'engineering_asset',
    'collaboration_asset',
    'enterprise_object_virtual',
    'enterprise_object_materialized',
    'materialized_pointer',
    'knowledge_derived_asset',
    'metric_definition',
    'business_rule',
    'terminology_entry',
    'domain_pack',
    'memory_reference',
)

RESOURCE_ORIGINS = (
    'knowledge_sdk_document',
    'knowledge_sdk_ikc',
    'openbot_mode_a_virtual',
    'openbot_mode_b_live',
    'openbot_mode_c_sink_a',
    'openbot_mode_c_sink_b',
    'openbot_knowledge_derived',
    'cogniweave_promoted',
    'domain_pack_seed',
)

FRESHNESS_MODELS = (
    'versioned_effective',
    'snapshot_ttl',
    'realtime_required',
    'period_metric',
    'collaborative_evolving',
)

FRESHNESS_STATUSES = (
    'fresh',
    'stale',
    'expired',
    'realtime_required',
    'unconfirmed',
    'revoked',
)

USAGE_PURPOSES = (
    'agent_rag',
    'enterprise_search',
    'analytics',
    'audit_review',
    'model_training',
)

MAPPING_STATES = (
    'candidate',
    'under_review',
    'approved',
    'disputed',
    'deprecated',
    'rejected',
)

LIFECYCLE_STATUSES = (
    'candidate',
    'pending_review',
    'active',
    'approved',
    'stale',
    'disputed',
    'deprecated',
    'archived',
    'revoked',
)

GOVERNANCE_AUDIT_ROLES = frozenset({
    'domain_governance_admin',
    'knowledge_admin',
    'security_auditor',
    'tenant_admin',
})

CREDENTIAL_HANDLE_RE = re.compile(r'^(deleg|svc|slot):[A-Za-z0-9._:/-]{1,128}$')


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_iso_utc(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    text = value.strip()
    if text.endswith('Z'):
        text = text[:-1] + '+00:00'
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def canonical_json(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def canonical_sha256(data: Any) -> str:
    return hashlib.sha256(canonical_json(data).encode('utf-8')).hexdigest()


def validate_choice(value: str, allowed: Iterable[str], error_code: str) -> str:
    allowed_set = set(allowed)
    if value not in allowed_set:
        raise ValidationError(f'{error_code}:{value}')
    return value


def validate_credential_handle(handle: str) -> str:
    if not isinstance(handle, str) or not CREDENTIAL_HANDLE_RE.match(handle):
        raise ValidationError('INVALID_CREDENTIAL_HANDLE')
    return handle


def validate_usage_purposes(
    purposes: Iterable[str],
    *,
    training_approval_ref: Optional[str] = None,
) -> tuple[str, ...]:
    normalized: list[str] = []
    for p in purposes:
        validate_choice(p, USAGE_PURPOSES, 'INVALID_USAGE_PURPOSE')
        if p not in normalized:
            normalized.append(p)
    if not normalized:
        normalized = ['agent_rag']
    if 'model_training' in normalized and not (training_approval_ref and training_approval_ref.strip()):
        raise ValidationError('MODEL_TRAINING_REQUIRES_EXPLICIT_APPROVAL_REF')
    return tuple(normalized)


def is_governance_auditor(role_codes: Iterable[str]) -> bool:
    return bool(set(role_codes or ()) & GOVERNANCE_AUDIT_ROLES)


def normalize_policy_tokens(policy_ref: str) -> dict[str, set[str]]:
    """Parses lightweight declarative access_policy_ref tokens for sidecar-side policy intersection.

    Supported syntax examples:
    - 'tenant:org_1'
    - 'policy:open' / 'public'
    - 'space:sp_sales;role:sales,finance'
    - 'user:u_1;agent:agent_sales'
    - 'dept:d_fin;deny_agent:agent_guest'
    Unrecognized opaque policy IDs (e.g. 'acl:doc_123') require either Core ACL verification
    or matching role/space/policy allowlist on the access context.
    """
    tokens: dict[str, set[str]] = {
        'tenant': set(),
        'role': set(),
        'user': set(),
        'agent': set(),
        'dept': set(),
        'space': set(),
        'deny_user': set(),
        'deny_agent': set(),
        'deny_role': set(),
        'opaque': set(),
    }
    raw = (policy_ref or '').strip()
    if not raw or raw in ('public', 'policy:open', 'open'):
        return tokens
    for part in raw.split(';'):
        part = part.strip()
        if not part:
            continue
        if ':' not in part:
            tokens['opaque'].add(part)
            continue
        k, v = part.split(':', 1)
        k = k.strip().lower()
        vals = {item.strip() for item in v.split(',') if item.strip()}
        if k in tokens:
            tokens[k].update(vals)
        elif k == 'org':
            tokens['tenant'].update(vals)
        elif k == 'policy':
            if vals == {'deny_all'}:
                tokens['deny_role'].add('*')
            elif vals != {'open'}:
                tokens['opaque'].add(part)
        else:
            tokens['opaque'].add(part)
    return tokens


def evaluate_declarative_policy(
    policy_ref: str,
    access_context: dict[str, Any],
    *,
    allow_external_acl: bool = False,
) -> bool:
    """Evaluates sidecar-side declarative policy intersection (strictly Fail-Closed)."""
    parsed = normalize_policy_tokens(policy_ref)
    tenant_id = str(access_context.get('tenant_id') or '')
    subject_id = str(access_context.get('subject_id') or '')
    agent_id = str(access_context.get('agent_id') or '')
    dept_id = str(access_context.get('department_id') or '')
    roles = set(access_context.get('role_codes') or ())
    allowed_spaces = set(access_context.get('allowed_space_ids') or ())
    granted_policies = set(access_context.get('granted_policy_refs') or ())

    if '*' in parsed['deny_role']:
        return False
    if subject_id and subject_id in parsed['deny_user']:
        return False
    if agent_id and agent_id in parsed['deny_agent']:
        return False
    if roles & parsed['deny_role']:
        return False

    if parsed['tenant'] and tenant_id not in parsed['tenant']:
        return False
    if parsed['user'] and subject_id not in parsed['user']:
        return False
    if parsed['agent'] and agent_id not in parsed['agent']:
        return False
    if parsed['dept'] and dept_id not in parsed['dept']:
        return False
    if parsed['role'] and not (roles & parsed['role']):
        return False
    if parsed['space'] and not (allowed_spaces & parsed['space']):
        return False
    if parsed['opaque'] and not allow_external_acl:
        # Fail-Closed: opaque policy refs MUST be explicitly granted unless delegated to live Core ACL.
        if not (policy_ref in granted_policies or bool(parsed['opaque'] & granted_policies)):
            return False
    return True
