"""Core -> Sidecar Outbox revocation handler and periodic ReferenceReconciliation (ADR-SEM-001)."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from .sidecar_protocol import ReconciliationReport


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class SemanticRevocationHandler:
    """Idempotent Core Outbox handler synchronizing doc/ACL/anchor revocations to SidecarStore.

    Compatible with OutboxDispatcher's radar/handler interface: call `.process(event)`.
    Respects lock order: client._lock -> core_store.lock -> sidecar.lock (never acquires Core lock).
    """

    def __init__(self, sidecar, *, delegate=None, client=None) -> None:
        self.sidecar = sidecar
        self.delegate = delegate
        self.client = client

    def process(self, event: Any) -> dict[str, int]:
        if self.delegate is not None:
            self.delegate.process(event)
        org_id = getattr(event, 'org_id', None) or (event.get('org_id') if isinstance(event, dict) else None)
        event_id = getattr(event, 'event_id', None) or (event.get('event_id') if isinstance(event, dict) else None)
        event_type = getattr(event, 'event_type', None) or (event.get('event_type') if isinstance(event, dict) else '')
        payload = getattr(event, 'payload', None) or (event.get('payload') if isinstance(event, dict) else {}) or {}
        if not org_id or not event_id:
            return {'resources_updated': 0, 'relations_updated': 0}

        if not self.sidecar.mark_event_processed(org_id, event_id, _utc_now()):
            return {'resources_updated': 0, 'relations_updated': 0}

        doc_id = payload.get('doc_id') or getattr(event, 'doc_id', None)
        kb_id = payload.get('kb_id') or getattr(event, 'kb_id', None)
        anchor_id = payload.get('anchor_id')

        resources_updated = 0
        relations_updated = 0

        resources = self.sidecar.list_records('resources', org_id, limit=2000)
        affected_resource_ids: set[str] = set()

        for res in resources:
            matches = (
                (doc_id and res.get('core_doc_id') == doc_id)
                or (kb_id and res.get('space_id') == kb_id and event_type in ('kb.archived', 'kb.revoked'))
            )
            if not matches:
                continue
            affected_resource_ids.add(res['resource_id'])
            updated = dict(res)
            updated.pop('_sidecar_revision', None)
            if event_type in ('doc.archived', 'doc.revoked', 'document.archived', 'document.revoked', 'kb.archived'):
                new_status = 'revoked' if 'revoked' in event_type else 'archived'
                updated['lifecycle_status'] = new_status
                updated['tombstone'] = True
                freshness = dict(updated.get('freshness_descriptor') or {})
                freshness['freshness_status'] = 'revoked'
                updated['freshness_descriptor'] = freshness
                self.sidecar.put_record(
                    'resources', org_id, res['resource_id'], updated,
                    kind=updated.get('resource_type', ''), status=new_status,
                    search_text='',
                    outbox_event=('semantic.resource.invalidated', {'resource_id': res['resource_id'], 'reason': event_type}),
                )
                resources_updated += 1
            elif event_type in ('doc.revised', 'doc.published', 'document.revised', 'document.published'):
                updated['lifecycle_status'] = 'stale'
                freshness = dict(updated.get('freshness_descriptor') or {})
                freshness['freshness_status'] = 'stale'
                if payload.get('version') is not None:
                    freshness['source_version'] = str(payload['version'])
                updated['freshness_descriptor'] = freshness
                self.sidecar.put_record(
                    'resources', org_id, res['resource_id'], updated,
                    kind=updated.get('resource_type', ''), status='stale',
                    search_text=updated.get('title', ''),
                )
                resources_updated += 1
            elif event_type in ('acl.updated', 'rights.updated', 'document.acl_updated'):
                updated['policy_generation'] = int(updated.get('policy_generation', 1)) + 1
                self.sidecar.put_record(
                    'resources', org_id, res['resource_id'], updated,
                    kind=updated.get('resource_type', ''), status=updated.get('lifecycle_status', 'active'),
                    search_text=updated.get('title', ''),
                    outbox_event=('semantic.policy.generation_bumped', {
                        'resource_id': res['resource_id'],
                        'policy_generation': updated['policy_generation'],
                    }),
                )
                resources_updated += 1

        # Propagate invalidation or dispute to connected KnowledgeGraph relations
        if affected_resource_ids or (anchor_id and event_type in ('anchor.drifted', 'anchor.orphaned')):
            for rel in self.sidecar.list_records('relations', org_id, limit=2000):
                touches_res = (
                    rel.get('from_resource_id') in affected_resource_ids
                    or rel.get('to_resource_id') in affected_resource_ids
                )
                touches_anchor = bool(anchor_id and anchor_id in str(rel.get('evidence_ref', '')))
                if not (touches_res or touches_anchor):
                    continue
                updated_rel = dict(rel)
                updated_rel.pop('_sidecar_revision', None)
                if event_type in ('doc.archived', 'doc.revoked', 'document.archived', 'document.revoked'):
                    updated_rel['lifecycle_status'] = 'revoked'
                    self.sidecar.put_record(
                        'relations', org_id, rel['relation_id'], updated_rel,
                        kind=updated_rel.get('relation_type', ''), status='revoked',
                        outbox_event=('semantic.association.invalidated', {'relation_id': rel['relation_id']}),
                    )
                    relations_updated += 1
                elif event_type in ('anchor.drifted', 'anchor.orphaned') and touches_anchor:
                    updated_rel['lifecycle_status'] = 'disputed'
                    updated_rel['trust_tier'] = 'disputed_fact'
                    self.sidecar.put_record(
                        'relations', org_id, rel['relation_id'], updated_rel,
                        kind=updated_rel.get('relation_type', ''), status='disputed',
                    )
                    relations_updated += 1

        return {'resources_updated': resources_updated, 'relations_updated': relations_updated}


class ReferenceReconciliation:
    """Periodic re-entrant reconciler self-healing orphaned/archived/stale Core references."""

    def __init__(self, sidecar, core_store) -> None:
        self.sidecar = sidecar
        self.core_store = core_store

    def reconcile_core_references(self, org_id: str, *, batch_size: int = 500) -> ReconciliationReport:
        now = _utc_now()
        resources = self.sidecar.list_records('resources', org_id, limit=batch_size)
        checked_resources = 0
        orphaned = 0
        stale = 0
        revoked = 0
        invalid_resource_ids: set[str] = set()

        for res in resources:
            core_doc_id = res.get('core_doc_id')
            if not core_doc_id:
                continue
            checked_resources += 1
            doc = None
            try:
                doc = self.core_store.get_document(core_doc_id)
            except Exception:
                doc = None

            updated = dict(res)
            updated.pop('_sidecar_revision', None)
            if doc is None or getattr(doc, 'org_id', None) != org_id:
                if updated.get('lifecycle_status') != 'revoked':
                    updated['lifecycle_status'] = 'revoked'
                    updated['tombstone'] = True
                    self.sidecar.put_record(
                        'resources', org_id, res['resource_id'], updated,
                        kind=updated.get('resource_type', ''), status='revoked',
                    )
                    orphaned += 1
                invalid_resource_ids.add(res['resource_id'])
            elif getattr(doc, 'archived', False) or getattr(doc, 'lifecycle_state', '') == 'revoked':
                if updated.get('lifecycle_status') not in ('archived', 'revoked'):
                    new_st = 'revoked' if getattr(doc, 'lifecycle_state', '') == 'revoked' else 'archived'
                    updated['lifecycle_status'] = new_st
                    updated['tombstone'] = True
                    self.sidecar.put_record(
                        'resources', org_id, res['resource_id'], updated,
                        kind=updated.get('resource_type', ''), status=new_st,
                    )
                    revoked += 1
                invalid_resource_ids.add(res['resource_id'])
            else:
                latest_ver = getattr(doc, 'latest_version', None)
                recorded_ver = updated.get('source_version')
                if latest_ver is not None and recorded_ver and str(latest_ver) != str(recorded_ver):
                    if updated.get('lifecycle_status') == 'active':
                        updated['lifecycle_status'] = 'stale'
                        freshness = dict(updated.get('freshness_descriptor') or {})
                        freshness['freshness_status'] = 'stale'
                        updated['freshness_descriptor'] = freshness
                        self.sidecar.put_record(
                            'resources', org_id, res['resource_id'], updated,
                            kind=updated.get('resource_type', ''), status='stale',
                            search_text=updated.get('title', ''),
                        )
                        stale += 1

        relations = self.sidecar.list_records('relations', org_id, limit=batch_size)
        checked_relations = len(relations)
        for rel in relations:
            if (
                rel.get('from_resource_id') in invalid_resource_ids
                or rel.get('to_resource_id') in invalid_resource_ids
            ) and rel.get('lifecycle_status') != 'revoked':
                updated_rel = dict(rel)
                updated_rel.pop('_sidecar_revision', None)
                updated_rel['lifecycle_status'] = 'revoked'
                self.sidecar.put_record(
                    'relations', org_id, rel['relation_id'], updated_rel,
                    kind=updated_rel.get('relation_type', ''), status='revoked',
                )
                revoked += 1

        return ReconciliationReport(
            org_id=org_id,
            checked_resources=checked_resources,
            checked_relations=checked_relations,
            orphaned_marked=orphaned,
            stale_version_marked=stale,
            revoked_marked=revoked,
            reconciled_at=now,
        )
