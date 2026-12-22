"""Offline/CI 6-Dimension Semantic & Governance Quality Evaluator (Stage 5)."""
from __future__ import annotations

from typing import Any

from ..storage.sidecar_protocol import FORBIDDEN_SIDECAR_KEYS, walk_keys
from .foundation import utc_now
from .resources import EnterpriseKnowledgeResourceRegistry


class SemanticQualityEvaluator:
    """Runs 6 deterministic governance & quality checks across a tenant's knowledge formation state."""

    def __init__(self, sidecar, resource_registry: EnterpriseKnowledgeResourceRegistry) -> None:
        self.sidecar = sidecar
        self.resources = resource_registry

    def evaluate_tenant_quality(self, tenant_id: str) -> dict[str, Any]:
        resources = self.sidecar.list_records('resources', tenant_id, limit=2000)
        relations = self.sidecar.list_records('relations', tenant_id, limit=5000)
        ontology_types = self.sidecar.list_records('ontology_types', tenant_id, limit=500)
        metrics = self.sidecar.list_records('metrics_rules', tenant_id, limit=500)
        evidences = self.sidecar.list_records('evidences', tenant_id, limit=2000)
        source_records = self.sidecar.list_records('source_records', tenant_id, limit=2000)

        # 1. Zero forbidden secrets/SQL/side-channel keys across all stored records
        forbidden_hits = 0
        for bucket in (resources, relations, ontology_types, metrics, evidences, source_records):
            for rec in bucket:
                if set(walk_keys(rec)) & FORBIDDEN_SIDECAR_KEYS:
                    forbidden_hits += 1

        # 2. Freshness coverage (active non-revoked resources with fresh or realtime_required status)
        active_resources = [r for r in resources if not r.get('tombstone') and r.get('lifecycle_status') in ('active', 'approved')]
        fresh_ok = 0
        for r in active_resources:
            st = self.resources.evaluate_freshness(r).get('freshness_status')
            if st in ('fresh', 'realtime_required'):
                fresh_ok += 1
        freshness_ratio = (fresh_ok / len(active_resources)) if active_resources else 1.0

        # 3. Ontology alignment coverage (active resources bound to registered semantic_type_id)
        known_types = {ot['semantic_type_id'] for ot in ontology_types}
        typed_resources = [r for r in active_resources if r.get('semantic_type_id') in known_types]
        ontology_coverage = (len(typed_resources) / len(active_resources)) if active_resources else 1.0

        # 4. Graph evidence & ACL completeness
        active_relations = [rel for rel in relations if rel.get('lifecycle_status') in ('active', 'approved')]
        evidenced_relations = [
            rel for rel in active_relations
            if rel.get('evidence_ref') and rel.get('access_policy_ref')
        ]
        graph_evidence_ratio = (len(evidenced_relations) / len(active_relations)) if active_relations else 1.0

        # 5. Dedup ACL separation (every SourceRecord keeps its own access_policy_ref & owner_id)
        acl_preserved = [sr for sr in source_records if sr.get('access_policy_ref') and sr.get('owner_id')]
        dedup_acl_ratio = (len(acl_preserved) / len(source_records)) if source_records else 1.0

        # 6. Training isolation compliance (no resource has model_training without explicit training_approval_ref)
        training_violations = 0
        for r in resources:
            purposes = r.get('usage_purposes') or []
            if 'model_training' in purposes and not r.get('training_approval_ref'):
                training_violations += 1

        checks = {
            'zero_forbidden_fields': {'passed': forbidden_hits == 0, 'violations': forbidden_hits},
            'freshness_health': {'passed': freshness_ratio >= 0.8, 'ratio': round(freshness_ratio, 4)},
            'ontology_alignment': {'passed': ontology_coverage >= 0.5 or not active_resources, 'ratio': round(ontology_coverage, 4)},
            'graph_evidence_completeness': {'passed': graph_evidence_ratio == 1.0, 'ratio': round(graph_evidence_ratio, 4)},
            'dedup_acl_preservation': {'passed': dedup_acl_ratio == 1.0, 'ratio': round(dedup_acl_ratio, 4)},
            'training_isolation_compliance': {'passed': training_violations == 0, 'violations': training_violations},
        }
        overall_passed = all(c['passed'] for c in checks.values())
        return {
            'tenant_id': tenant_id,
            'overall_passed': overall_passed,
            'checks': checks,
            'summary': {
                'active_resources': len(active_resources),
                'active_relations': len(active_relations),
                'ontology_types': len(ontology_types),
                'metrics_rules': len(metrics),
            },
            'evaluated_at': utc_now(),
        }
