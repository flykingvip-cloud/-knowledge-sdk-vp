"""Unified Enterprise Knowledge Resource Registry with 5-type freshness, revocation & zero-side-channel discovery."""
from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional, Sequence

from ..exceptions import NotFoundError, PermissionDeniedError, ValidationError
from ..storage.sidecar_protocol import assert_safe_sidecar_payload
from .foundation import (
    FRESHNESS_MODELS,
    FRESHNESS_STATUSES,
    LIFECYCLE_STATUSES,
    RESOURCE_ORIGINS,
    RESOURCE_TYPES,
    evaluate_declarative_policy,
    is_governance_auditor,
    parse_iso_utc,
    utc_now,
    validate_choice,
    validate_credential_handle,
    validate_usage_purposes,
)


CoreACLChecker = Callable[[dict[str, Any], dict[str, Any]], bool]


class EnterpriseKnowledgeResourceRegistry:
    """Unified registry for all 14 enterprise knowledge resource types (ADR-SEM-001 / ADR-EVID-003)."""

    def __init__(self, sidecar, *, core_acl_checker: Optional[CoreACLChecker] = None) -> None:
        self.sidecar = sidecar
        self.core_acl_checker = core_acl_checker

    def register_knowledge_resource(
        self,
        *,
        tenant_id: str,
        resource_id: str,
        resource_type: str,
        resource_origin: str,
        authority_owner: str,
        access_policy_ref: str,
        freshness_descriptor: dict[str, Any],
        title: str = '',
        lifecycle_status: str = 'active',
        usage_purposes: Sequence[str] = ('agent_rag',),
        training_approval_ref: Optional[str] = None,
        semantic_type_id: Optional[str] = None,
        source_system_id: Optional[str] = None,
        source_object_id: Optional[str] = None,
        source_record_id: Optional[str] = None,
        source_version: Optional[str] = None,
        projection_id: Optional[str] = None,
        projection_version: Optional[str] = None,
        materialization_sink: str = 'none',
        capability_ref: Optional[dict[str, Any]] = None,
        evidence_ref: Optional[str] = None,
        policy_generation: int = 1,
        tombstone: bool = False,
        space_id: Optional[str] = None,
        core_doc_id: Optional[str] = None,
        account_binding_ref: Optional[str] = None,
        seat_action_grant_ref: Optional[str] = None,
        upstream_resource_ids: Sequence[str] = (),
        tags: Sequence[str] = (),
        search_excerpt: str = '',
        human_confirmed: bool = False,
        ownership_verified: bool = True,
        target_space_visibility: str = 'department',
    ) -> dict[str, Any]:
        if not resource_id.strip():
            raise ValidationError('RESOURCE_ID_REQUIRED')
        validate_choice(resource_type, RESOURCE_TYPES, 'INVALID_RESOURCE_TYPE')
        validate_choice(resource_origin, RESOURCE_ORIGINS, 'INVALID_RESOURCE_ORIGIN')
        validate_choice(authority_owner, ('knowledge_sdk', 'openbot', 'shared_contract'), 'INVALID_AUTHORITY_OWNER')
        validate_choice(lifecycle_status, LIFECYCLE_STATUSES, 'INVALID_LIFECYCLE_STATUS')
        validate_choice(
            materialization_sink,
            ('none', 'sink_a_sdk_ikc', 'sink_b_openbot_pointer'),
            'INVALID_MATERIALIZATION_SINK',
        )
        if not access_policy_ref.strip():
            raise ValidationError('ACCESS_POLICY_REF_REQUIRED')
        if int(policy_generation) < 1:
            raise ValidationError('INVALID_POLICY_GENERATION')

        # Enforce Tier 3 / collaboration / CogniWeave human confirmation gate
        requires_human_gate = (
            resource_type in ('knowledge_derived_asset', 'collaboration_asset')
            or resource_origin in ('openbot_knowledge_derived', 'cogniweave_promoted')
        )
        effective_status = lifecycle_status
        if requires_human_gate and not human_confirmed and lifecycle_status in ('active', 'approved'):
            effective_status = 'pending_review'
        if not ownership_verified and target_space_visibility in ('public', 'org_public', 'company_public'):
            raise ValidationError('UNKNOWN_OWNERSHIP_BLOCKED_FROM_PUBLIC_SPACE')

        validated_purposes = validate_usage_purposes(
            usage_purposes, training_approval_ref=training_approval_ref,
        )

        # Validate freshness descriptor
        fd = dict(freshness_descriptor or {})
        validate_choice(fd.get('freshness_model', ''), FRESHNESS_MODELS, 'INVALID_FRESHNESS_MODEL')
        validate_choice(fd.get('freshness_status', 'fresh'), FRESHNESS_STATUSES, 'INVALID_FRESHNESS_STATUS')
        fd.setdefault('observed_at', utc_now())

        # Validate capability_ref (required for Mode A/B virtual & Mode C Sink B pointers; zero body copy)
        if capability_ref is not None:
            validate_choice(capability_ref.get('mode', ''), ('A', 'B', 'C'), 'INVALID_CAPABILITY_MODE')
            validate_credential_handle(capability_ref.get('credential_handle', ''))
            if not str(capability_ref.get('capability_id', '')).strip():
                raise ValidationError('CAPABILITY_ID_REQUIRED')
        elif materialization_sink == 'sink_b_openbot_pointer' or resource_type in (
            'enterprise_object_virtual', 'materialized_pointer',
        ):
            raise ValidationError('CAPABILITY_REF_REQUIRED_FOR_VIRTUAL_OR_SINK_B_RESOURCE')

        payload: dict[str, Any] = {
            'resource_id': resource_id.strip(),
            'tenant_id': tenant_id,
            'resource_type': resource_type,
            'resource_origin': resource_origin,
            'authority_owner': authority_owner,
            'title': title.strip(),
            'semantic_type_id': semantic_type_id,
            'source_system_id': source_system_id,
            'source_object_id': source_object_id,
            'source_record_id': source_record_id,
            'source_version': source_version,
            'projection_id': projection_id,
            'projection_version': projection_version,
            'materialization_sink': materialization_sink,
            'capability_ref': capability_ref,
            'freshness_descriptor': fd,
            'access_policy_ref': access_policy_ref.strip(),
            'evidence_ref': evidence_ref,
            'policy_generation': int(policy_generation),
            'tombstone': bool(tombstone),
            'lifecycle_status': 'revoked' if tombstone else effective_status,
            'usage_purposes': list(validated_purposes),
            'training_approval_ref': training_approval_ref,
            'space_id': space_id,
            'core_doc_id': core_doc_id,
            'account_binding_ref': account_binding_ref,
            'seat_action_grant_ref': seat_action_grant_ref,
            'upstream_resource_ids': list(dict.fromkeys(str(u).strip() for u in upstream_resource_ids if str(u).strip())),
            'tags': list(dict.fromkeys(tags)),
            'updated_at': utc_now(),
        }
        assert_safe_sidecar_payload(payload)

        # For Sink B pointer: NEVER index raw body text (only metadata/title/tags)
        if materialization_sink == 'sink_b_openbot_pointer':
            search_text = ' '.join(filter(None, [
                payload['resource_id'], payload['title'], semantic_type_id or '',
                source_system_id or '', ' '.join(payload['tags']),
            ]))
        else:
            search_text = ' '.join(filter(None, [
                payload['resource_id'], payload['title'], semantic_type_id or '',
                source_system_id or '', source_object_id or '', ' '.join(payload['tags']),
                search_excerpt,
            ]))

        if payload['tombstone'] or payload['lifecycle_status'] in ('revoked', 'archived'):
            search_text = ''

        self.sidecar.put_record(
            'resources',
            tenant_id,
            payload['resource_id'],
            payload,
            kind=resource_type,
            status=payload['lifecycle_status'],
            search_text=search_text,
            outbox_event=(
                'semantic.resource.registered',
                {'resource_id': payload['resource_id'], 'resource_type': resource_type, 'status': payload['lifecycle_status']},
            ),
        )
        return payload

    def get_resource(self, tenant_id: str, resource_id: str) -> dict[str, Any]:
        rec = self.sidecar.get_record('resources', tenant_id, resource_id)
        if rec is None:
            raise NotFoundError(f'RESOURCE_NOT_FOUND:{resource_id}')
        return rec

    def evaluate_freshness(
        self,
        resource: dict[str, Any],
        *,
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        """Evaluates all 5 freshness models deterministically without external calls."""
        now_dt = now or datetime.now(timezone.utc)
        fd = dict(resource.get('freshness_descriptor') or {})
        model = fd.get('freshness_model', 'versioned_effective')

        if resource.get('tombstone') or resource.get('lifecycle_status') in ('revoked', 'archived'):
            fd['freshness_status'] = 'revoked'
            return fd

        if model == 'realtime_required':
            fd['realtime_required'] = True
            fd['freshness_status'] = 'realtime_required'
            return fd

        if model == 'versioned_effective':
            valid_until = parse_iso_utc(fd.get('valid_until'))
            effective_from = parse_iso_utc(fd.get('effective_from'))
            if valid_until and now_dt > valid_until:
                fd['freshness_status'] = 'expired'
            elif effective_from and now_dt < effective_from:
                fd['freshness_status'] = 'stale'
            elif resource.get('lifecycle_status') == 'stale':
                fd['freshness_status'] = 'stale'
            else:
                fd['freshness_status'] = 'fresh'
            return fd

        if model == 'snapshot_ttl':
            observed = parse_iso_utc(fd.get('observed_at'))
            sla_min = fd.get('freshness_sla_minutes')
            if observed and sla_min is not None:
                if now_dt > observed + timedelta(minutes=int(sla_min)):
                    fd['freshness_status'] = 'expired'
                else:
                    fd['freshness_status'] = 'fresh'
            else:
                fd['freshness_status'] = fd.get('freshness_status', 'stale')
            return fd

        if model == 'period_metric':
            valid_until = parse_iso_utc(fd.get('valid_until'))
            if valid_until and now_dt > valid_until:
                fd['freshness_status'] = 'stale'
            elif not fd.get('period_key'):
                fd['freshness_status'] = 'stale'
            else:
                fd['freshness_status'] = 'fresh'
            return fd

        if model == 'collaborative_evolving':
            state = fd.get('confirmation_state') or resource.get('lifecycle_status')
            if state in ('confirmed', 'approved', 'active'):
                fd['freshness_status'] = 'fresh'
            else:
                fd['freshness_status'] = 'unconfirmed'
            return fd

        return fd

    def propagate_resource_revocation(
        self,
        *,
        tenant_id: str,
        reason: str,
        resource_id: Optional[str] = None,
        projection_id: Optional[str] = None,
        account_binding_ref: Optional[str] = None,
        seat_action_grant_ref: Optional[str] = None,
        tombstone: bool = True,
    ) -> dict[str, Any]:
        """Propagates Mode C Sink A/B, AccountBinding, or SeatActionGrant revocation Fail-Closed.

        Transitively invalidates downstream Tier 3 knowledge_derived_assets, connected KnowledgeGraph
        relations, and linked EvidenceEnvelopes (including dependent deterministic_calculation evidences).
        """
        if not any([resource_id, projection_id, account_binding_ref, seat_action_grant_ref]):
            raise ValidationError('REVOCATION_TARGET_REQUIRED')
        all_resources = self.sidecar.list_records('resources', tenant_id, limit=2000)
        res_by_id = {r['resource_id']: r for r in all_resources}

        seed_ids: set[str] = set()
        for res in all_resources:
            matches = (
                (resource_id and res.get('resource_id') == resource_id)
                or (projection_id and res.get('projection_id') == projection_id)
                or (account_binding_ref and res.get('account_binding_ref') == account_binding_ref)
                or (seat_action_grant_ref and res.get('seat_action_grant_ref') == seat_action_grant_ref)
            )
            if matches:
                seed_ids.add(res['resource_id'])

        # Transitive cascade to downstream derived assets referencing any revoked upstream resource
        revoked_set: set[str] = set(seed_ids)
        derived_ids: set[str] = set()
        changed = True
        while changed:
            changed = False
            for res in all_resources:
                rid = res['resource_id']
                if rid in revoked_set:
                    continue
                upstreams = set(res.get('upstream_resource_ids') or ())
                if upstreams & revoked_set:
                    revoked_set.add(rid)
                    derived_ids.add(rid)
                    changed = True

        revoked_ids: list[str] = []
        for rid in sorted(revoked_set):
            res = res_by_id[rid]
            updated = dict(res)
            updated.pop('_sidecar_revision', None)
            updated['tombstone'] = bool(tombstone)
            updated['lifecycle_status'] = 'revoked'
            updated['policy_generation'] = int(updated.get('policy_generation', 1)) + 1
            fd = dict(updated.get('freshness_descriptor') or {})
            fd['freshness_status'] = 'revoked'
            updated['freshness_descriptor'] = fd
            updated['updated_at'] = utc_now()
            self.sidecar.put_record(
                'resources',
                tenant_id,
                rid,
                updated,
                kind=updated.get('resource_type', ''),
                status='revoked',
                search_text='',
                outbox_event=(
                    'semantic.resource.revoked',
                    {
                        'resource_id': rid,
                        'reason': reason,
                        'tombstone': bool(tombstone),
                        'cascaded_derived': rid in derived_ids,
                    },
                ),
            )
            revoked_ids.append(rid)

        # Cascade invalidation to connected graph relations
        revoked_relations = 0
        if revoked_set:
            for rel in self.sidecar.list_records('relations', tenant_id, limit=2000):
                if rel.get('from_resource_id') in revoked_set or rel.get('to_resource_id') in revoked_set:
                    if rel.get('lifecycle_status') != 'revoked':
                        updated_rel = dict(rel)
                        updated_rel.pop('_sidecar_revision', None)
                        updated_rel['lifecycle_status'] = 'revoked'
                        self.sidecar.put_record(
                            'relations',
                            tenant_id,
                            rel['relation_id'],
                            updated_rel,
                            kind=updated_rel.get('relation_type', ''),
                            status='revoked',
                        )
                        revoked_relations += 1

        # Cascade invalidation to linked EvidenceEnvelopes & dependent deterministic calculations
        evidences = self.sidecar.list_records('evidences', tenant_id, limit=2000)
        revoked_evidence_ids: set[str] = set()
        for ev in evidences:
            src_ref = ev.get('source_record_ref')
            att_id = str(ev.get('attestation_id') or '')
            if (src_ref and src_ref in revoked_set) or (projection_id and projection_id in (src_ref or '', att_id)):
                revoked_evidence_ids.add(ev['evidence_id'])
        # Transitive cascade to calculation evidences whose inputs were revoked
        ev_changed = True
        while ev_changed:
            ev_changed = False
            for ev in evidences:
                eid = ev['evidence_id']
                if eid in revoked_evidence_ids:
                    continue
                cs = ev.get('calculation_summary') or {}
                inputs = set(cs.get('input_evidence_ids') or ())
                if inputs & revoked_evidence_ids:
                    revoked_evidence_ids.add(eid)
                    ev_changed = True

        for ev in evidences:
            if ev['evidence_id'] in revoked_evidence_ids and ev.get('revocation_status') not in ('revoked', 'tombstoned'):
                upd_ev = dict(ev)
                upd_ev.pop('_sidecar_revision', None)
                upd_ev['tombstone'] = bool(tombstone)
                upd_ev['revocation_status'] = 'tombstoned' if tombstone else 'revoked'
                self.sidecar.put_record(
                    'evidences',
                    tenant_id,
                    ev['evidence_id'],
                    upd_ev,
                    kind=upd_ev['evidence_type'],
                    status=upd_ev['revocation_status'],
                    outbox_event=('semantic.evidence.revoked', {'evidence_id': ev['evidence_id'], 'reason': reason}),
                )

        return {
            'tenant_id': tenant_id,
            'revoked_resource_ids': revoked_ids,
            'revoked_derived_ids': sorted(derived_ids),
            'revoked_relation_count': revoked_relations,
            'revoked_evidence_ids': sorted(revoked_evidence_ids),
            'tombstone': bool(tombstone),
            'reason': reason,
        }

    def export_training_eligible_resources(self, tenant_id: str) -> list[dict[str, Any]]:
        """Strictly exports ONLY active, non-tombstoned resources explicitly approved for model_training."""
        eligible: list[dict[str, Any]] = []
        for res in self.sidecar.list_records('resources', tenant_id, limit=2000):
            if res.get('tombstone') or res.get('lifecycle_status') not in ('active', 'approved'):
                continue
            purposes = res.get('usage_purposes') or []
            approval_ref = res.get('training_approval_ref')
            if 'model_training' in purposes and approval_ref:
                clean = dict(res)
                clean.pop('_sidecar_revision', None)
                eligible.append(clean)
        return eligible

    def is_resource_accessible(
        self,
        resource: dict[str, Any],
        access_context: dict[str, Any],
        *,
        include_stale: bool = False,
        now: Optional[datetime] = None,
    ) -> tuple[bool, str]:
        """Checks User ∩ Agent ∩ Tenant ∩ Space ∩ Core ACL ∩ SourcePolicy ∩ Purpose (Fail-Closed)."""
        if resource.get('tenant_id') != access_context.get('tenant_id'):
            return False, 'TENANT_MISMATCH'
        if resource.get('tombstone') or resource.get('lifecycle_status') in (
            'revoked', 'archived', 'candidate', 'pending_review', 'deprecated',
        ):
            return False, f"LIFECYCLE_BLOCKED:{resource.get('lifecycle_status')}"

        purpose = str(access_context.get('purpose') or 'agent_rag')
        allowed_purposes = resource.get('usage_purposes') or ['agent_rag']
        if purpose not in allowed_purposes:
            return False, f'PURPOSE_DENIED:{purpose}'
        if purpose == 'model_training' and not resource.get('training_approval_ref'):
            return False, 'TRAINING_APPROVAL_MISSING'

        # Space intersection check
        res_space = resource.get('space_id')
        ctx_spaces = access_context.get('allowed_space_ids')
        if res_space and ctx_spaces is not None:
            if res_space not in set(ctx_spaces):
                return False, 'SPACE_NOT_ALLOWED'

        # Freshness check (expired snapshots excluded unless realtime_required or include_stale)
        eval_fd = self.evaluate_freshness(resource, now=now)
        f_status = eval_fd.get('freshness_status', 'fresh')
        if f_status == 'revoked':
            return False, 'FRESHNESS_REVOKED'
        if f_status in ('expired', 'stale', 'unconfirmed') and not include_stale:
            return False, f'FRESHNESS_BLOCKED:{f_status}'

        # Sidecar declarative SourcePolicy intersection (Fail-Closed on opaque non-Core policies)
        has_core_verifier = bool(resource.get('core_doc_id') and self.core_acl_checker is not None)
        if not evaluate_declarative_policy(
            resource.get('access_policy_ref', ''),
            access_context,
            allow_external_acl=has_core_verifier,
        ):
            return False, 'SOURCE_POLICY_DENIED'

        # Live Core ACL check (Fail-Closed if core_doc_id exists and checker denies or errors)
        if resource.get('core_doc_id') and self.core_acl_checker is not None:
            try:
                allowed = bool(self.core_acl_checker(resource, access_context))
            except Exception:
                return False, 'CORE_ACL_CHECK_ERROR'
            if not allowed:
                return False, 'CORE_ACL_DENIED'

        return True, 'OK'

    def discover_knowledge_resources(
        self,
        *,
        access_context: dict[str, Any],
        query: str,
        semantic_type_ids: Sequence[str] = (),
        resource_types: Sequence[str] = (),
        include_stale: bool = False,
        limit: int = 20,
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        """Dual-view Zero-Side-Channel Knowledge Resource Discovery (ADR-EVID-003).

        - view_mode in ('agent', 'end_user'): ZERO existence side-channel! Returns ONLY
          {'items': [...], 'total_returned': N}. "No match" and "all unauthorized" are byte-identical.
        - view_mode in ('audit', 'governance'): requires governance/auditor role; includes
          audited exclusion summary without leaking unauthorized bodies.
        """
        tenant_id = str(access_context.get('tenant_id') or '').strip()
        if not tenant_id:
            raise ValidationError('ACCESS_CONTEXT_TENANT_REQUIRED')
        view_mode = str(access_context.get('view_mode') or 'agent')
        validate_choice(view_mode, ('agent', 'end_user', 'audit', 'governance'), 'INVALID_VIEW_MODE')

        if view_mode in ('audit', 'governance'):
            if not is_governance_auditor(access_context.get('role_codes') or ()):
                raise PermissionDeniedError('AUDIT_VIEW_REQUIRES_GOVERNANCE_ROLE')

        candidates = self.sidecar.search_records('resources', tenant_id, query, limit=max(limit * 5, 100))
        sem_filter = set(semantic_type_ids or ())
        type_filter = set(resource_types or ())

        items: list[dict[str, Any]] = []
        audit_excluded: list[dict[str, str]] = []

        for res in candidates:
            if sem_filter and res.get('semantic_type_id') not in sem_filter:
                continue
            if type_filter and res.get('resource_type') not in type_filter:
                continue
            ok, reason = self.is_resource_accessible(res, access_context, include_stale=include_stale, now=now)
            if not ok:
                if view_mode in ('audit', 'governance'):
                    audit_excluded.append({'resource_id': res['resource_id'], 'reason': reason})
                continue
            clean = dict(res)
            clean.pop('_sidecar_revision', None)
            clean['freshness_descriptor'] = self.evaluate_freshness(clean, now=now)
            items.append(clean)
            if len(items) >= limit:
                break

        if view_mode in ('agent', 'end_user'):
            return {
                'items': items,
                'total_returned': len(items),
            }
        # Mandatory audit event logging for governance/audit view (never logs unauthorized bodies)
        audit_id = f'aud_{uuid.uuid4().hex[:16]}'
        self.sidecar.put_record(
            'audit_events',
            tenant_id,
            audit_id,
            {
                'audit_id': audit_id,
                'tenant_id': tenant_id,
                'action': 'discover_knowledge_resources.audit_view',
                'actor_id': str(access_context.get('subject_id') or ''),
                'role_codes': list(access_context.get('role_codes') or ()),
                'view_mode': view_mode,
                'query_sha256': hashlib.sha256((query or '').encode('utf-8')).hexdigest(),
                'returned_count': len(items),
                'excluded_count': len(audit_excluded),
                'recorded_at': utc_now(),
            },
            kind='discovery_audit',
            status='recorded',
        )
        return {
            'items': items,
            'total_returned': len(items),
            'audit_view': {
                'audit_event_id': audit_id,
                'excluded_count': len(audit_excluded),
                'excluded_details': audit_excluded,
            },
        }
