"""Semantic Impact Radar: deterministic downstream blast-radius analysis for semantic changes."""
from __future__ import annotations

from typing import Any

from .foundation import utc_now


class SemanticImpactAnalyzer:
    """Computes deterministic blast radius for ontology, metric, term, or resource changes."""

    def __init__(self, sidecar) -> None:
        self.sidecar = sidecar

    def analyze_impact(
        self,
        *,
        tenant_id: str,
        target_kind: str,  # semantic_type | resource | metric | term | domain_pack
        target_id: str,
    ) -> dict[str, Any]:
        impacted_resources: list[str] = []
        impacted_relations: list[str] = []
        impacted_metrics: list[str] = []
        impacted_evidences: list[str] = []
        impacted_packs: list[str] = []

        resources = self.sidecar.list_records('resources', tenant_id, limit=2000)
        relations = self.sidecar.list_records('relations', tenant_id, limit=5000)
        metrics = self.sidecar.list_records('metrics_rules', tenant_id, limit=2000)
        evidences = self.sidecar.list_records('evidences', tenant_id, limit=2000)
        packs = self.sidecar.list_records('domain_packs', tenant_id, limit=500)

        if target_kind == 'semantic_type':
            for res in resources:
                if res.get('semantic_type_id') == target_id:
                    impacted_resources.append(res['resource_id'])
            for m in metrics:
                if target_id in (m.get('bound_semantic_type_ids') or []):
                    impacted_metrics.append(m['definition_id'])
            res_set = set(impacted_resources)
            for rel in relations:
                if rel.get('from_resource_id') in res_set or rel.get('to_resource_id') in res_set:
                    impacted_relations.append(rel['relation_id'])

        elif target_kind == 'resource':
            impacted_resources.append(target_id)
            for rel in relations:
                if rel.get('from_resource_id') == target_id or rel.get('to_resource_id') == target_id:
                    impacted_relations.append(rel['relation_id'])
            for ev in evidences:
                if ev.get('source_record_ref') == target_id or target_id in str(ev.get('kb_uri') or ''):
                    impacted_evidences.append(ev['evidence_id'])

        elif target_kind == 'metric':
            impacted_metrics.append(target_id)
            for ev in evidences:
                cs = ev.get('calculation_summary') or {}
                if cs.get('metric_ref') == target_id:
                    impacted_evidences.append(ev['evidence_id'])

        elif target_kind == 'term':
            for mp in self.sidecar.list_records('semantic_mappings', tenant_id, limit=2000):
                if mp.get('target_term_id') == target_id and mp.get('target_semantic_type_id'):
                    st_id = mp['target_semantic_type_id']
                    for res in resources:
                        if res.get('semantic_type_id') == st_id:
                            impacted_resources.append(res['resource_id'])

        elif target_kind == 'domain_pack':
            for p in packs:
                if target_id in (p.get('requires') or []):
                    impacted_packs.append(p['pack_id'])

        impacted_resources = sorted(set(impacted_resources))
        impacted_relations = sorted(set(impacted_relations))
        impacted_metrics = sorted(set(impacted_metrics))
        impacted_evidences = sorted(set(impacted_evidences))
        impacted_packs = sorted(set(impacted_packs))

        total = (
            len(impacted_resources)
            + len(impacted_relations)
            + len(impacted_metrics)
            + len(impacted_evidences)
            + len(impacted_packs)
        )
        severity = 'low' if total == 0 else ('medium' if total <= 5 else 'high')
        return {
            'tenant_id': tenant_id,
            'target_kind': target_kind,
            'target_id': target_id,
            'severity': severity,
            'total_impacted_items': total,
            'impacted_resources': impacted_resources,
            'impacted_relations': impacted_relations,
            'impacted_metrics': impacted_metrics,
            'impacted_evidences': impacted_evidences,
            'impacted_packs': impacted_packs,
            'analyzed_at': utc_now(),
        }
