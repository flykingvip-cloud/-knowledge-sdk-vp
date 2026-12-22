"""Cross-Source Enterprise Knowledge Graph with Node+Edge ACL & Zero-Side-Channel Multi-Hop Traversal."""
from __future__ import annotations

import uuid
from collections import deque
from datetime import datetime, timezone
from typing import Any, Optional, Sequence

from ..exceptions import PermissionDeniedError, ValidationError
from ..storage.sidecar_protocol import assert_safe_sidecar_payload
from .foundation import (
    LIFECYCLE_STATUSES,
    TRUST_TIERS,
    evaluate_declarative_policy,
    is_governance_auditor,
    parse_iso_utc,
    utc_now,
    validate_choice,
)
from .resources import EnterpriseKnowledgeResourceRegistry


class KnowledgeGraphService:
    """Manages cross-source KnowledgeRelations and strict dual-ACL zero-side-channel graph traversal."""

    def __init__(self, sidecar, resource_registry: EnterpriseKnowledgeResourceRegistry) -> None:
        self.sidecar = sidecar
        self.resources = resource_registry

    def register_relation(
        self,
        *,
        tenant_id: str,
        from_resource_id: str,
        to_resource_id: str,
        relation_type: str,
        trust_tier: str,
        source_system_id: str,
        evidence_ref: str,
        access_policy_ref: str,
        relation_id: Optional[str] = None,
        confidence: float = 1.0,
        valid_from: Optional[str] = None,
        valid_until: Optional[str] = None,
        lifecycle_status: str = 'active',
        human_confirmed: bool = False,
    ) -> dict[str, Any]:
        if not from_resource_id.strip() or not to_resource_id.strip():
            raise ValidationError('RELATION_ENDPOINTS_REQUIRED')
        if not relation_type.strip() or not evidence_ref.strip() or not access_policy_ref.strip():
            raise ValidationError('RELATION_TYPE_EVIDENCE_AND_POLICY_REQUIRED')
        validate_choice(trust_tier, TRUST_TIERS, 'INVALID_TRUST_TIER')
        validate_choice(lifecycle_status, LIFECYCLE_STATUSES, 'INVALID_RELATION_STATUS')
        if not (0.0 <= float(confidence) <= 1.0):
            raise ValidationError('INVALID_RELATION_CONFIDENCE')

        # AI-inferred relations cannot silently enter active state without human confirmation
        eff_status = lifecycle_status
        if trust_tier == 'inferred_fact' and not human_confirmed and lifecycle_status in ('active', 'approved'):
            eff_status = 'candidate'

        rid = relation_id or f'rel_{uuid.uuid4().hex[:16]}'
        payload: dict[str, Any] = {
            'relation_id': rid,
            'tenant_id': tenant_id,
            'from_resource_id': from_resource_id.strip(),
            'to_resource_id': to_resource_id.strip(),
            'relation_type': relation_type.strip(),
            'trust_tier': trust_tier,
            'source_system_id': source_system_id.strip(),
            'evidence_ref': evidence_ref.strip(),
            'access_policy_ref': access_policy_ref.strip(),
            'confidence': float(confidence),
            'valid_from': valid_from,
            'valid_until': valid_until,
            'lifecycle_status': eff_status,
            'updated_at': utc_now(),
        }
        assert_safe_sidecar_payload(payload)
        self.sidecar.put_record(
            'relations',
            tenant_id,
            rid,
            payload,
            kind=payload['relation_type'],
            status=eff_status,
            search_text=f"{payload['from_resource_id']} {payload['relation_type']} {payload['to_resource_id']}",
            outbox_event=(
                'semantic.association.registered',
                {'relation_id': rid, 'relation_type': payload['relation_type'], 'status': eff_status},
            ),
        )
        return payload

    def _is_edge_accessible(
        self,
        rel: dict[str, Any],
        access_context: dict[str, Any],
        *,
        allowed_trust_tiers: Optional[set[str]] = None,
        now: Optional[datetime] = None,
    ) -> tuple[bool, str]:
        if rel.get('tenant_id') != access_context.get('tenant_id'):
            return False, 'TENANT_MISMATCH'
        if rel.get('lifecycle_status') not in ('active', 'approved'):
            return False, f"EDGE_STATUS_BLOCKED:{rel.get('lifecycle_status')}"
        if allowed_trust_tiers and rel.get('trust_tier') not in allowed_trust_tiers:
            return False, 'TRUST_TIER_FILTERED'

        now_dt = now or datetime.now(timezone.utc)
        vf = parse_iso_utc(rel.get('valid_from'))
        vu = parse_iso_utc(rel.get('valid_until'))
        if vf and now_dt < vf:
            return False, 'EDGE_NOT_YET_VALID'
        if vu and now_dt > vu:
            return False, 'EDGE_EXPIRED'

        if not evaluate_declarative_policy(rel.get('access_policy_ref', ''), access_context):
            return False, 'EDGE_POLICY_DENIED'
        return True, 'OK'

    def query_knowledge_associations(
        self,
        *,
        access_context: dict[str, Any],
        seed_resource_id: str,
        relation_types: Sequence[str] = (),
        max_hops: int = 2,
        include_stale: bool = False,
        allowed_trust_tiers: Sequence[str] = (),
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        """Multi-hop traversal enforcing BOTH node ACL AND edge ACL with Zero-Side-Channel output.

        In agent/end_user views: unauthorized seed, unauthorized edge, unauthorized neighbor, or
        non-existent seed ALL return byte-identical {'nodes': [], 'edges': []} (or only the
        authorized subgraph without any count/reason hints about blocked nodes/edges).
        """
        tenant_id = str(access_context.get('tenant_id') or '').strip()
        if not tenant_id:
            raise ValidationError('ACCESS_CONTEXT_TENANT_REQUIRED')
        view_mode = str(access_context.get('view_mode') or 'agent')
        validate_choice(view_mode, ('agent', 'end_user', 'audit', 'governance'), 'INVALID_VIEW_MODE')
        if view_mode in ('audit', 'governance') and not is_governance_auditor(access_context.get('role_codes') or ()):
            raise PermissionDeniedError('AUDIT_VIEW_REQUIRES_GOVERNANCE_ROLE')

        hops_limit = max(1, min(int(max_hops), 5))
        rel_filter = set(relation_types or ())
        tier_filter = set(allowed_trust_tiers or ())

        audit_blocked: list[dict[str, str]] = []

        seed_node = self.sidecar.get_record('resources', tenant_id, seed_resource_id)
        if seed_node is None:
            return self._format_response([], [], view_mode, audit_blocked, access_context=access_context, seed_resource_id=seed_resource_id)
        seed_ok, seed_reason = self.resources.is_resource_accessible(
            seed_node, access_context, include_stale=include_stale, now=now,
        )
        if not seed_ok:
            if view_mode in ('audit', 'governance'):
                audit_blocked.append({'kind': 'node', 'id': seed_resource_id, 'reason': seed_reason})
            return self._format_response([], [], view_mode, audit_blocked, access_context=access_context, seed_resource_id=seed_resource_id)

        all_relations = self.sidecar.list_records('relations', tenant_id, limit=5000)
        adj: dict[str, list[tuple[dict[str, Any], str]]] = {}
        for rel in all_relations:
            if rel_filter and rel.get('relation_type') not in rel_filter:
                continue
            adj.setdefault(rel['from_resource_id'], []).append((rel, rel['to_resource_id']))
            adj.setdefault(rel['to_resource_id'], []).append((rel, rel['from_resource_id']))

        visited_nodes: dict[str, dict[str, Any]] = {}
        clean_seed = dict(seed_node)
        clean_seed.pop('_sidecar_revision', None)
        clean_seed['freshness_descriptor'] = self.resources.evaluate_freshness(clean_seed, now=now)
        visited_nodes[seed_resource_id] = clean_seed

        collected_edges: dict[str, dict[str, Any]] = {}
        queue: deque[tuple[str, int]] = deque([(seed_resource_id, 0)])

        while queue:
            curr_id, depth = queue.popleft()
            if depth >= hops_limit:
                continue
            for rel, neighbor_id in adj.get(curr_id, ()):
                edge_ok, edge_reason = self._is_edge_accessible(
                    rel, access_context, allowed_trust_tiers=tier_filter or None, now=now,
                )
                if not edge_ok:
                    if view_mode in ('audit', 'governance'):
                        audit_blocked.append({'kind': 'edge', 'id': rel['relation_id'], 'reason': edge_reason})
                    continue

                neighbor = self.sidecar.get_record('resources', tenant_id, neighbor_id)
                if neighbor is None:
                    continue
                node_ok, node_reason = self.resources.is_resource_accessible(
                    neighbor, access_context, include_stale=include_stale, now=now,
                )
                if not node_ok:
                    if view_mode in ('audit', 'governance'):
                        audit_blocked.append({'kind': 'node', 'id': neighbor_id, 'reason': node_reason})
                    continue

                clean_rel = dict(rel)
                clean_rel.pop('_sidecar_revision', None)
                collected_edges[rel['relation_id']] = clean_rel
                if neighbor_id not in visited_nodes:
                    clean_nb = dict(neighbor)
                    clean_nb.pop('_sidecar_revision', None)
                    clean_nb['freshness_descriptor'] = self.resources.evaluate_freshness(clean_nb, now=now)
                    visited_nodes[neighbor_id] = clean_nb
                    queue.append((neighbor_id, depth + 1))

        nodes_sorted = [visited_nodes[k] for k in sorted(visited_nodes.keys())]
        edges_sorted = [collected_edges[k] for k in sorted(collected_edges.keys())]
        return self._format_response(nodes_sorted, edges_sorted, view_mode, audit_blocked, access_context=access_context, seed_resource_id=seed_resource_id)

    def _format_response(
        self,
        nodes: list[dict[str, Any]],
        edges: list[dict[str, Any]],
        view_mode: str,
        audit_blocked: list[dict[str, str]],
        *,
        access_context: Optional[dict[str, Any]] = None,
        seed_resource_id: str = '',
    ) -> dict[str, Any]:
        if view_mode in ('agent', 'end_user'):
            return {'nodes': nodes, 'edges': edges}
        audit_id = f'aud_{uuid.uuid4().hex[:16]}'
        if access_context is not None:
            tenant_id = str(access_context.get('tenant_id') or '')
            self.sidecar.put_record(
                'audit_events',
                tenant_id,
                audit_id,
                {
                    'audit_id': audit_id,
                    'tenant_id': tenant_id,
                    'action': 'query_knowledge_associations.audit_view',
                    'actor_id': str(access_context.get('subject_id') or ''),
                    'role_codes': list(access_context.get('role_codes') or ()),
                    'view_mode': view_mode,
                    'seed_resource_id': seed_resource_id,
                    'returned_nodes': len(nodes),
                    'returned_edges': len(edges),
                    'blocked_count': len(audit_blocked),
                    'recorded_at': utc_now(),
                },
                kind='graph_audit',
                status='recorded',
            )
        return {
            'nodes': nodes,
            'edges': edges,
            'audit_view': {
                'audit_event_id': audit_id,
                'blocked_count': len(audit_blocked),
                'blocked_details': audit_blocked,
            },
        }
