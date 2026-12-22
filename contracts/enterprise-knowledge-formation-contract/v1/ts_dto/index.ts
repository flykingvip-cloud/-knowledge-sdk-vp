/**
 * Frozen TypeScript DTOs for enterprise-knowledge-formation-contract/v1.
 * Intended to be pinned verbatim into openbot-vp/src/knowledge/contracts-pin/.
 */

export type UsagePurpose = 'agent_rag' | 'governance_audit' | 'model_training';

export type TrustTier =
  | 'source_fact'
  | 'extracted_fact'
  | 'inferred_fact'
  | 'validated_fact'
  | 'expert_confirmed_fact'
  | 'disputed_fact';

export type FreshnessModel =
  | 'document_effective_version'
  | 'materialized_sla_event'
  | 'realtime_transaction'
  | 'metric_period_version'
  | 'meeting_confirmation_state';

export type FreshnessStatus = 'fresh' | 'stale' | 'expired' | 'live_query' | 'revoked' | 'unknown';

export type MaterializationSink = 'none' | 'sink_a_sdk_ikc' | 'sink_b_openbot_pointer';

export interface DataCapabilityRef {
  capability_id: string;
  mode: 'A' | 'B' | 'C';
  query_kind: 'structured_select' | 'object_get' | 'snapshot_read' | 'metric_execute';
  credential_handle: `${'deleg' | 'svc' | 'slot'}:${string}`;
  source_system_id?: string;
  requires_live_approval?: boolean;
}

export interface KnowledgeFreshnessDescriptor {
  freshness_model: FreshnessModel;
  freshness_status: FreshnessStatus;
  observed_at: string;
  effective_from?: string;
  valid_until?: string;
  freshness_sla_minutes?: number;
  source_version?: string;
  period_key?: string;
  calculation_version?: string;
  confirmation_state?: 'unconfirmed' | 'confirmed' | 'superseded' | 'withdrawn';
  realtime_required?: boolean;
}

export interface EnterpriseKnowledgeResource {
  resource_id: string;
  tenant_id: string;
  resource_type:
    | 'document_asset'
    | 'virtual_resource'
    | 'materialized_snapshot'
    | 'knowledge_derived_asset'
    | 'business_metric'
    | 'business_rule'
    | 'meeting_record'
    | 'collaboration_thread'
    | 'engineering_drawing'
    | 'tabular_dataset'
    | 'domain_pack_artifact'
    | 'memory_reference'
    | 'semantic_object_view'
    | 'external_reference';
  resource_origin: 'knowledge_sdk' | 'openbot_enterprise_data' | 'enterprise_data_platform' | 'cogniweave';
  authority_owner: 'knowledge_sdk' | 'openbot' | 'enterprise_data_platform' | 'cogniweave';
  title?: string;
  semantic_type_id?: string;
  source_system_id?: string;
  source_object_id?: string;
  source_record_id?: string;
  source_version?: string;
  projection_version?: string;
  materialization_sink?: MaterializationSink;
  capability_ref?: DataCapabilityRef;
  freshness_descriptor: KnowledgeFreshnessDescriptor;
  access_policy_ref: string;
  evidence_ref?: string;
  lifecycle_status: 'draft' | 'candidate' | 'active' | 'stale' | 'restricted' | 'archived' | 'revoked';
  usage_purposes: UsagePurpose[];
  policy_generation?: number;
  tombstone?: boolean;
  space_id?: string;
  core_doc_id?: string;
  tags?: string[];
}

export interface EnterpriseObjectReference {
  object_ref_id: string;
  tenant_id: string;
  semantic_type_id: string;
  canonical_object_id: string;
  display_label?: string;
  source_system_id: string;
  source_record_id: string;
  source_version?: string;
  authority_owner: 'openbot' | 'enterprise_data_platform';
  match_confidence: number;
  access_policy_ref?: string;
  tombstone?: boolean;
}

export interface KnowledgeProjectionManifest {
  manifest_id: string;
  tenant_id: string;
  projection_id: string;
  projection_key: string;
  object_id: string;
  semantic_type_id: string;
  title?: string;
  sink_mode: 'sink_a_sdk_ikc' | 'sink_b_openbot_pointer';
  source_system_id: string;
  source_actions: string[];
  publication: 'complete' | 'partial';
  sar_verification?: 'passed' | 'unverified' | 'not_applicable';
  account_binding_ref?: string;
  masking_receipt: string;
  masked_fields?: string[];
  scope_applied?: string;
  policy_generation: number;
  freshness_sla_minutes?: number;
  generated_at: string;
  trace_refs?: string[];
  capability_ref?: DataCapabilityRef;
  tombstone: boolean;
  usage_purposes: UsagePurpose[];
}

export interface SemanticObjectType {
  semantic_type_id: string;
  tenant_id: string;
  name: string;
  display_name?: string;
  version: number;
  authority_owner: 'knowledge_sdk';
  description?: string;
  properties: Array<{
    key: string;
    value_type: 'string' | 'number' | 'integer' | 'boolean' | 'date' | 'timestamp' | 'enum' | 'reference';
    required: boolean;
    sensitivity?: 'public' | 'internal' | 'confidential' | 'restricted';
  }>;
  allowed_relations?: string[];
  lifecycle_status: 'draft' | 'approved' | 'deprecated';
}

export interface SemanticRuntimeBinding {
  binding_id: string;
  tenant_id: string;
  semantic_type_id: string;
  semantic_type_version: number;
  source_system_id: string;
  authority_owner: 'openbot';
  capability_ref?: DataCapabilityRef;
  attribute_bindings: Array<{
    semantic_property: string;
    logical_field_ref: string;
    authority_priority: number;
    masking_policy_ref?: string;
  }>;
  lifecycle_status: 'active' | 'deprecated' | 'revoked';
}

export interface KnowledgeRelation {
  relation_id: string;
  tenant_id: string;
  from_resource_id: string;
  to_resource_id: string;
  relation_type: string;
  trust_tier: TrustTier;
  confidence?: number;
  source_system_id: string;
  evidence_ref: string;
  access_policy_ref: string;
  valid_from?: string;
  valid_until?: string;
  lifecycle_status: 'candidate' | 'active' | 'disputed' | 'revoked';
}

export interface EvidenceEnvelope {
  evidence_id: string;
  evidence_schema_version: 'ekf-evidence-v1';
  evidence_type:
    | 'document_excerpt'
    | 'structured_data'
    | 'live_data_query'
    | 'materialized_snapshot'
    | 'deterministic_calculation'
    | 'semantic_inference'
    | 'meeting_decision'
    | 'external_reference';
  provenance_kind: 'document_authority' | 'openbot_data_authority' | 'joint_authority';
  tenant_id: string;
  issuer: 'knowledge_sdk' | 'openbot' | 'enterprise_data_platform';
  issued_at: string;
  expires_at: string;
  attestation_id: string;
  source_generation: number;
  source_record_ref?: string;
  kb_uri?: string;
  integrity_hash: string;
  permission_context_ref: string;
  verification_endpoint?: string;
  revocation_status: 'active' | 'revoked' | 'expired' | 'unverified';
  masking_receipt?: string;
  freshness_ts?: string;
  tombstone?: boolean;
  calculation_summary?: {
    result_ref: string;
    masked_value_summary: string;
    result_sha256: string;
    unit: string;
    classification: 'public' | 'internal' | 'confidential' | 'restricted';
    metric_ref: string;
    formula_version: number;
    input_evidence_ids: string[];
  };
  trace_context?: {
    trace_id: string;
    span_id?: string;
  };
}

export interface ResourceAccessContext {
  tenant_id: string;
  issuer: string;
  subject_id: string;
  actor_type: 'human' | 'agent' | 'service';
  agent_id?: string;
  department_id?: string;
  role_codes?: string[];
  allowed_space_ids?: string[];
  policy_generation: number;
  purpose: UsagePurpose;
  view_mode: 'agent' | 'end_user' | 'audit' | 'governance';
}

export interface KnowledgeResourceDiscoveryRequest {
  request_id: string;
  access_context: ResourceAccessContext;
  query: string;
  semantic_type_ids?: string[];
  resource_types?: string[];
  include_stale?: boolean;
  limit?: number;
}

export interface KnowledgeResourceDiscoveryResponse {
  request_id: string;
  view_mode: 'agent' | 'end_user' | 'audit' | 'governance';
  resources: EnterpriseKnowledgeResource[];
  audit_excluded?: Array<{ resource_id: string; reason_code: string }>;
}
