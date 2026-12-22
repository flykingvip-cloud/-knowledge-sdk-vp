"""Pure-stdlib Python DTOs for enterprise-knowledge-formation-contract/v1."""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any, Optional, Tuple


FORBIDDEN_CONTRACT_KEYS = frozenset({
    'api_key', 'api_token', 'password', 'passwd', 'bearer_token', 'secret',
    'credential', 'access_token', 'private_key', 'dsn', 'connection_string',
    'jdbc_url', 'authorization', 'app_secret', 'appSecret', 'open_token',
    'openToken', 'cookie', 'cookies', 'raw_sql', 'sql_query', 'db_host',
    'computed_value', 'redacted_unauthorized_count', 'redaction_code',
})


def walk_dict_keys(payload: Any):
    if isinstance(payload, dict):
        for k, v in payload.items():
            yield k
            yield from walk_dict_keys(v)
    elif isinstance(payload, (list, tuple)):
        for item in payload:
            yield from walk_dict_keys(item)


def assert_no_forbidden_keys(payload: Any) -> None:
    found = set(walk_dict_keys(payload)) & FORBIDDEN_CONTRACT_KEYS
    if found:
        raise ValueError(f'FORBIDDEN_FIELD_DETECTED:{sorted(found)[0]}')


@dataclass(frozen=True)
class DataCapabilityRef:
    capability_id: str
    mode: str  # A | B | C
    query_kind: str  # structured_select | object_get | snapshot_read | metric_execute
    credential_handle: str  # deleg:* | svc:* | slot:*
    source_system_id: Optional[str] = None
    requires_live_approval: bool = False


@dataclass(frozen=True)
class KnowledgeFreshnessDescriptor:
    freshness_model: str
    freshness_status: str
    observed_at: str
    effective_from: Optional[str] = None
    valid_until: Optional[str] = None
    freshness_sla_minutes: Optional[int] = None
    source_version: Optional[str] = None
    period_key: Optional[str] = None
    calculation_version: Optional[str] = None
    confirmation_state: Optional[str] = None
    realtime_required: bool = False


@dataclass(frozen=True)
class EnterpriseKnowledgeResource:
    resource_id: str
    tenant_id: str
    resource_type: str
    resource_origin: str
    authority_owner: str
    freshness_descriptor: KnowledgeFreshnessDescriptor
    access_policy_ref: str
    lifecycle_status: str
    usage_purposes: Tuple[str, ...] = ('agent_rag',)
    title: Optional[str] = None
    semantic_type_id: Optional[str] = None
    source_system_id: Optional[str] = None
    source_object_id: Optional[str] = None
    source_record_id: Optional[str] = None
    source_version: Optional[str] = None
    projection_version: Optional[str] = None
    materialization_sink: str = 'none'
    capability_ref: Optional[DataCapabilityRef] = None
    evidence_ref: Optional[str] = None
    policy_generation: int = 1
    tombstone: bool = False
    space_id: Optional[str] = None
    core_doc_id: Optional[str] = None
    tags: Tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return _prune_none(asdict(self))


@dataclass(frozen=True)
class EnterpriseObjectReference:
    object_ref_id: str
    tenant_id: str
    semantic_type_id: str
    canonical_object_id: str
    source_system_id: str
    source_record_id: str
    authority_owner: str
    match_confidence: float
    display_label: Optional[str] = None
    source_version: Optional[str] = None
    access_policy_ref: Optional[str] = None
    tombstone: bool = False


@dataclass(frozen=True)
class KnowledgeProjectionManifest:
    manifest_id: str
    tenant_id: str
    projection_id: str
    projection_key: str
    object_id: str
    semantic_type_id: str
    sink_mode: str  # sink_a_sdk_ikc | sink_b_openbot_pointer
    source_system_id: str
    source_actions: Tuple[str, ...]
    publication: str  # complete | partial
    masking_receipt: str
    policy_generation: int
    generated_at: str
    tombstone: bool = False
    usage_purposes: Tuple[str, ...] = ('agent_rag',)
    title: Optional[str] = None
    sar_verification: str = 'not_applicable'
    account_binding_ref: Optional[str] = None
    masked_fields: Tuple[str, ...] = ()
    scope_applied: Optional[str] = None
    freshness_sla_minutes: Optional[int] = None
    trace_refs: Tuple[str, ...] = ()
    capability_ref: Optional[DataCapabilityRef] = None


@dataclass(frozen=True)
class SemanticPropertySpec:
    key: str
    value_type: str
    required: bool = False
    sensitivity: str = 'internal'


@dataclass(frozen=True)
class SemanticObjectType:
    semantic_type_id: str
    tenant_id: str
    name: str
    version: int
    properties: Tuple[SemanticPropertySpec, ...]
    lifecycle_status: str = 'approved'
    authority_owner: str = 'knowledge_sdk'
    display_name: Optional[str] = None
    description: str = ''
    allowed_relations: Tuple[str, ...] = ()


@dataclass(frozen=True)
class AttributeBindingSpec:
    semantic_property: str
    logical_field_ref: str
    authority_priority: int = 1
    masking_policy_ref: Optional[str] = None


@dataclass(frozen=True)
class SemanticRuntimeBinding:
    binding_id: str
    tenant_id: str
    semantic_type_id: str
    semantic_type_version: int
    source_system_id: str
    attribute_bindings: Tuple[AttributeBindingSpec, ...]
    lifecycle_status: str = 'active'
    authority_owner: str = 'openbot'
    capability_ref: Optional[DataCapabilityRef] = None


@dataclass(frozen=True)
class KnowledgeRelation:
    relation_id: str
    tenant_id: str
    from_resource_id: str
    to_resource_id: str
    relation_type: str
    trust_tier: str
    source_system_id: str
    evidence_ref: str
    access_policy_ref: str
    lifecycle_status: str = 'active'
    confidence: float = 1.0
    valid_from: Optional[str] = None
    valid_until: Optional[str] = None


@dataclass(frozen=True)
class CalculationSummary:
    result_ref: str
    masked_value_summary: str
    result_sha256: str
    unit: str
    classification: str
    metric_ref: str
    formula_version: int
    input_evidence_ids: Tuple[str, ...]


@dataclass(frozen=True)
class EvidenceEnvelope:
    evidence_id: str
    evidence_type: str
    provenance_kind: str
    tenant_id: str
    issuer: str
    issued_at: str
    expires_at: str
    attestation_id: str
    source_generation: int
    integrity_hash: str
    permission_context_ref: str
    revocation_status: str
    evidence_schema_version: str = 'ekf-evidence-v1'
    source_record_ref: Optional[str] = None
    kb_uri: Optional[str] = None
    verification_endpoint: Optional[str] = None
    masking_receipt: Optional[str] = None
    freshness_ts: Optional[str] = None
    tombstone: bool = False
    calculation_summary: Optional[CalculationSummary] = None
    trace_context: Optional[dict[str, str]] = None


@dataclass(frozen=True)
class ResourceAccessContext:
    tenant_id: str
    issuer: str
    subject_id: str
    actor_type: str  # human | agent | service
    policy_generation: int
    purpose: str = 'agent_rag'
    view_mode: str = 'agent'
    agent_id: Optional[str] = None
    department_id: Optional[str] = None
    role_codes: Tuple[str, ...] = ()
    allowed_space_ids: Tuple[str, ...] = ()


@dataclass(frozen=True)
class KnowledgeResourceDiscoveryRequest:
    request_id: str
    access_context: ResourceAccessContext
    query: str
    semantic_type_ids: Tuple[str, ...] = ()
    resource_types: Tuple[str, ...] = ()
    include_stale: bool = False
    limit: int = 20


def _prune_none(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _prune_none(v) for k, v in obj.items() if v is not None}
    if isinstance(obj, (list, tuple)):
        return [_prune_none(v) for v in obj]
    return obj
