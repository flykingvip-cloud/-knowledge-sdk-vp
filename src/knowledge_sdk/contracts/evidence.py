"""8-Type EvidenceEnvelope & Dual-Authority Live Re-Verification Engine (ADR-EVID-003)."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional, Sequence

from ..exceptions import NotFoundError, ValidationError
from ..storage.sidecar_protocol import assert_safe_sidecar_payload
from ..semantics.foundation import (
    canonical_sha256,
    parse_iso_utc,
    utc_now,
    validate_choice,
)


EVIDENCE_TYPES = (
    'document_excerpt',
    'structured_data',
    'live_data_query',
    'materialized_snapshot',
    'deterministic_calculation',
    'semantic_inference',
    'meeting_decision',
    'external_reference',
)

PROVENANCE_KINDS = (
    'sdk_document_store',
    'sdk_ikc_extract',
    'sdk_metric_contract',
    'openbot_live_query',
    'openbot_mode_c_sink_a',
    'openbot_mode_c_sink_b',
    'openbot_external_attestation',
    'human_curated',
)

REVOCATION_STATUSES = ('active', 'stale', 'revoked', 'tombstoned', 'expired')

OPENBOT_AUTHORITATIVE_TYPES = frozenset({
    'live_data_query',
    'materialized_snapshot',
    'external_reference',
})

OpenBotLiveVerifier = Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]
CoreDocLiveVerifier = Callable[[dict[str, Any], dict[str, Any]], bool]


def _validate_calculation_summary(summary: dict[str, Any]) -> dict[str, Any]:
    """Enforces sensitive calculation value protection (never stores plaintext computed_value)."""
    assert_safe_sidecar_payload(summary)
    required_keys = (
        'result_ref',
        'masked_value_summary',
        'result_sha256',
        'unit',
        'classification',
        'metric_ref',
        'formula_version',
        'input_evidence_ids',
    )
    for k in required_keys:
        if k not in summary or summary[k] in (None, ''):
            raise ValidationError(f'CALCULATION_SUMMARY_MISSING_FIELD:{k}')
    if not isinstance(summary['input_evidence_ids'], (list, tuple)) or not summary['input_evidence_ids']:
        raise ValidationError('CALCULATION_SUMMARY_INPUT_EVIDENCES_REQUIRED')
    return {
        'result_ref': str(summary['result_ref']),
        'masked_value_summary': str(summary['masked_value_summary']),
        'result_sha256': str(summary['result_sha256']),
        'unit': str(summary['unit']),
        'classification': str(summary['classification']),
        'metric_ref': str(summary['metric_ref']),
        'formula_version': int(summary['formula_version']),
        'input_evidence_ids': [str(x) for x in summary['input_evidence_ids']],
    }


def _compute_envelope_integrity_hash(envelope: dict[str, Any]) -> str:
    canonical_fields = {
        'evidence_id': envelope['evidence_id'],
        'evidence_schema_version': envelope['evidence_schema_version'],
        'evidence_type': envelope['evidence_type'],
        'provenance_kind': envelope['provenance_kind'],
        'tenant_id': envelope['tenant_id'],
        'issuer': envelope['issuer'],
        'issued_at': envelope['issued_at'],
        'expires_at': envelope['expires_at'],
        'attestation_id': envelope['attestation_id'],
        'source_generation': envelope['source_generation'],
        'permission_context_ref': envelope['permission_context_ref'],
        'source_record_ref': envelope.get('source_record_ref'),
        'kb_uri': envelope.get('kb_uri'),
        'masking_receipt': envelope.get('masking_receipt'),
        'calculation_summary': envelope.get('calculation_summary'),
    }
    return canonical_sha256(canonical_fields)


class DualAuthorityEvidenceService:
    """Issues, seals, and performs Fail-Closed Dual-Authority Live Re-Verification of evidence packs."""

    def __init__(self, sidecar, *, core_doc_verifier: Optional[CoreDocLiveVerifier] = None) -> None:
        self.sidecar = sidecar
        self.core_doc_verifier = core_doc_verifier

    def register_evidence(
        self,
        *,
        tenant_id: str,
        evidence_type: str,
        provenance_kind: str,
        issuer: str,
        attestation_id: str,
        permission_context_ref: str,
        evidence_id: Optional[str] = None,
        source_generation: int = 1,
        ttl_minutes: int = 60,
        expires_at: Optional[str] = None,
        source_record_ref: Optional[str] = None,
        core_doc_id: Optional[str] = None,
        kb_uri: Optional[str] = None,
        verification_endpoint: Optional[str] = None,
        masking_receipt: Optional[str] = None,
        freshness_ts: Optional[str] = None,
        tombstone: bool = False,
        revocation_status: str = 'active',
        calculation_summary: Optional[dict[str, Any]] = None,
        trace_context: Optional[dict[str, str]] = None,
    ) -> dict[str, Any]:
        validate_choice(evidence_type, EVIDENCE_TYPES, 'INVALID_EVIDENCE_TYPE')
        validate_choice(provenance_kind, PROVENANCE_KINDS, 'INVALID_PROVENANCE_KIND')
        validate_choice(issuer, ('knowledge_sdk', 'openbot'), 'INVALID_EVIDENCE_ISSUER')
        validate_choice(revocation_status, REVOCATION_STATUSES, 'INVALID_REVOCATION_STATUS')
        if not attestation_id.strip() or not permission_context_ref.strip():
            raise ValidationError('ATTESTATION_AND_PERMISSION_CONTEXT_REQUIRED')
        if int(source_generation) < 1:
            raise ValidationError('INVALID_SOURCE_GENERATION')

        validated_calc = None
        if evidence_type == 'deterministic_calculation':
            if not calculation_summary:
                raise ValidationError('DETERMINISTIC_CALCULATION_REQUIRES_CALCULATION_SUMMARY')
            validated_calc = _validate_calculation_summary(calculation_summary)
        elif calculation_summary is not None:
            validated_calc = _validate_calculation_summary(calculation_summary)

        if issuer == 'openbot' or evidence_type in OPENBOT_AUTHORITATIVE_TYPES:
            if not verification_endpoint:
                raise ValidationError('OPENBOT_EVIDENCE_REQUIRES_VERIFICATION_ENDPOINT')
            if evidence_type in ('live_data_query', 'materialized_snapshot') and not masking_receipt:
                raise ValidationError('MASKING_RECEIPT_REQUIRED_FOR_DATA_EVIDENCE')

        now_dt = datetime.now(timezone.utc)
        issued_at = now_dt.isoformat()
        exp_iso = expires_at or (now_dt + timedelta(minutes=max(1, int(ttl_minutes)))).isoformat()
        ev_id = evidence_id or f'ev_{uuid.uuid4().hex[:16]}'

        envelope: dict[str, Any] = {
            'evidence_id': ev_id,
            'evidence_schema_version': 'ekf-evidence-v1',
            'evidence_type': evidence_type,
            'provenance_kind': provenance_kind,
            'tenant_id': tenant_id,
            'issuer': issuer,
            'issued_at': issued_at,
            'expires_at': exp_iso,
            'attestation_id': attestation_id.strip(),
            'source_generation': int(source_generation),
            'permission_context_ref': permission_context_ref.strip(),
            'revocation_status': 'tombstoned' if tombstone else revocation_status,
            'source_record_ref': source_record_ref,
            'core_doc_id': core_doc_id,
            'kb_uri': kb_uri,
            'verification_endpoint': verification_endpoint,
            'masking_receipt': masking_receipt,
            'freshness_ts': freshness_ts or issued_at,
            'tombstone': bool(tombstone),
            'calculation_summary': validated_calc,
            'trace_context': dict(trace_context or {}),
        }
        assert_safe_sidecar_payload(envelope)
        envelope['integrity_hash'] = _compute_envelope_integrity_hash(envelope)

        self.sidecar.put_record(
            'evidences',
            tenant_id,
            ev_id,
            envelope,
            kind=evidence_type,
            status=envelope['revocation_status'],
            search_text=f"{ev_id} {evidence_type} {attestation_id} {source_record_ref or ''}",
        )
        return envelope

    def revoke_evidence(
        self,
        *,
        tenant_id: str,
        evidence_id: str,
        tombstone: bool = True,
        reason: str = 'revoked',
    ) -> dict[str, Any]:
        raw = self.sidecar.get_record('evidences', tenant_id, evidence_id)
        if raw is None:
            raise NotFoundError(f'EVIDENCE_NOT_FOUND:{evidence_id}')
        updated = dict(raw)
        updated.pop('_sidecar_revision', None)
        updated['tombstone'] = bool(tombstone)
        updated['revocation_status'] = 'tombstoned' if tombstone else 'revoked'
        self.sidecar.put_record(
            'evidences',
            tenant_id,
            evidence_id,
            updated,
            kind=updated['evidence_type'],
            status=updated['revocation_status'],
            outbox_event=('semantic.evidence.revoked', {'evidence_id': evidence_id, 'reason': reason}),
        )
        return updated

    def seal_joint_evidence(
        self,
        *,
        tenant_id: str,
        evidence_ids: Sequence[str],
        subject_summary: str,
        trace_id: Optional[str] = None,
        pack_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Seals mixed SDK + OpenBot EvidenceEnvelopes into a tamper-evident JointEvidencePack."""
        if not evidence_ids:
            raise ValidationError('JOINT_EVIDENCE_PACK_REQUIRES_AT_LEAST_ONE_EVIDENCE')
        ordered_ids = list(dict.fromkeys(evidence_ids))
        envelopes: list[dict[str, Any]] = []
        authorities: set[str] = set()
        for ev_id in ordered_ids:
            ev = self.sidecar.get_record('evidences', tenant_id, ev_id)
            if ev is None:
                raise NotFoundError(f'EVIDENCE_NOT_FOUND:{ev_id}')
            clean = dict(ev)
            clean.pop('_sidecar_revision', None)
            envelopes.append(clean)
            authorities.add(clean['issuer'])

        pid = pack_id or f'jep_{uuid.uuid4().hex[:16]}'
        sealed_at = utc_now()
        pack_body = {
            'pack_id': pid,
            'tenant_id': tenant_id,
            'evidence_schema_version': 'ekf-evidence-v1',
            'subject_summary': subject_summary.strip(),
            'evidence_ids': ordered_ids,
            'envelope_hashes': [e['integrity_hash'] for e in envelopes],
            'authorities': sorted(authorities),
            'trace_id': trace_id or f'tr_{uuid.uuid4().hex[:12]}',
            'sealed_at': sealed_at,
        }
        assert_safe_sidecar_payload(pack_body)
        pack_body['pack_integrity_hash'] = canonical_sha256(pack_body)

        self.sidecar.put_record(
            'joint_packs',
            tenant_id,
            pid,
            pack_body,
            kind='joint_evidence_pack',
            status='sealed',
            search_text=f"{pid} {subject_summary}",
        )
        return pack_body

    def verify_joint_evidence(
        self,
        *,
        tenant_id: str,
        pack_id: str,
        access_context: dict[str, Any],
        openbot_verifier: Optional[OpenBotLiveVerifier] = None,
        core_doc_verifier: Optional[CoreDocLiveVerifier] = None,
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        """Fail-Closed Dual-Authority Live Re-Verification (ADR-EVID-003).

        - SDK verifies pack integrity, envelope integrity, Core doc ACL/policy_generation, and metric formula version.
        - OpenBot live verifier verifies external DataEvidenceAttestations (active, masking, freshness, tombstone).
        - Any missing verifier, timeout, exception, revocation, tombstone, or mismatch => valid=False (Fail-Closed).
        """
        pack = self.sidecar.get_record('joint_packs', tenant_id, pack_id)
        if pack is None:
            raise NotFoundError(f'JOINT_EVIDENCE_PACK_NOT_FOUND:{pack_id}')

        now_dt = now or datetime.now(timezone.utc)
        doc_verifier = core_doc_verifier or self.core_doc_verifier
        failures: list[dict[str, str]] = []
        verified_items: list[dict[str, Any]] = []

        # 1. Verify pack tamper-evident hash
        pack_check = {k: v for k, v in pack.items() if k not in ('pack_integrity_hash', '_sidecar_revision')}
        if canonical_sha256(pack_check) != pack.get('pack_integrity_hash'):
            failures.append({'target_id': pack_id, 'code': 'PACK_INTEGRITY_HASH_MISMATCH'})

        # 2. Verify each evidence envelope live under its authoritative domain
        for ev_id in pack.get('evidence_ids') or []:
            ev = self.sidecar.get_record('evidences', tenant_id, ev_id)
            if ev is None:
                failures.append({'target_id': ev_id, 'code': 'EVIDENCE_MISSING'})
                continue
            ev_failures = self._verify_single_envelope(
                tenant_id=tenant_id,
                envelope=ev,
                access_context=access_context,
                openbot_verifier=openbot_verifier,
                core_doc_verifier=doc_verifier,
                now_dt=now_dt,
            )
            if ev_failures:
                for code in ev_failures:
                    failures.append({'target_id': ev_id, 'code': code})
            else:
                verified_items.append({
                    'evidence_id': ev_id,
                    'evidence_type': ev['evidence_type'],
                    'issuer': ev['issuer'],
                    'status': 'verified',
                })

        return {
            'pack_id': pack_id,
            'tenant_id': tenant_id,
            'valid': len(failures) == 0,
            'verified_count': len(verified_items),
            'total_count': len(pack.get('evidence_ids') or []),
            'verified_items': verified_items,
            'failures': failures,
            'verified_at': now_dt.isoformat(),
        }

    def _verify_single_envelope(
        self,
        *,
        tenant_id: str,
        envelope: dict[str, Any],
        access_context: dict[str, Any],
        openbot_verifier: Optional[OpenBotLiveVerifier],
        core_doc_verifier: Optional[CoreDocLiveVerifier],
        now_dt: datetime,
    ) -> list[str]:
        errs: list[str] = []
        if envelope.get('tenant_id') != access_context.get('tenant_id'):
            errs.append('TENANT_MISMATCH')
        if envelope.get('tombstone') or envelope.get('revocation_status') != 'active':
            errs.append(f"EVIDENCE_NOT_ACTIVE:{envelope.get('revocation_status')}")
        if _compute_envelope_integrity_hash(envelope) != envelope.get('integrity_hash'):
            errs.append('ENVELOPE_INTEGRITY_HASH_MISMATCH')
        exp = parse_iso_utc(envelope.get('expires_at'))
        if exp and now_dt > exp:
            errs.append('EVIDENCE_EXPIRED')

        # Check linked resource tombstone/revocation & policy_generation staleness
        src_ref = envelope.get('source_record_ref')
        if src_ref:
            linked_res = self.sidecar.get_record('resources', tenant_id, src_ref)
            if linked_res is not None:
                if linked_res.get('tombstone') or linked_res.get('lifecycle_status') in ('revoked', 'archived'):
                    errs.append('LINKED_RESOURCE_REVOKED')
                if int(linked_res.get('policy_generation', 1)) > int(envelope.get('source_generation', 1)):
                    errs.append('LINKED_RESOURCE_POLICY_GENERATION_STALE')

        # Enforce policy_generation floor if specified on access_context
        min_gen = access_context.get('min_policy_generation')
        if min_gen is not None and int(envelope.get('source_generation', 0)) < int(min_gen):
            errs.append('POLICY_GENERATION_STALE')

        ev_type = envelope['evidence_type']
        issuer = envelope['issuer']

        # SDK Authority live checks
        if ev_type == 'document_excerpt' and (envelope.get('core_doc_id') or envelope.get('kb_uri')):
            if core_doc_verifier is not None:
                try:
                    if not bool(core_doc_verifier(envelope, access_context)):
                        errs.append('CORE_DOCUMENT_ACL_OR_STATUS_DENIED')
                except Exception:
                    errs.append('CORE_DOCUMENT_VERIFIER_ERROR')

        if ev_type == 'deterministic_calculation':
            cs = envelope.get('calculation_summary') or {}
            metric_ref = cs.get('metric_ref')
            metric = self.sidecar.get_record('metrics_rules', tenant_id, metric_ref) if metric_ref else None
            if metric is None or metric.get('lifecycle_status') != 'approved':
                errs.append('METRIC_DEFINITION_NOT_APPROVED')
            elif int(metric.get('version', 0)) != int(cs.get('formula_version', -1)):
                errs.append('METRIC_FORMULA_VERSION_MISMATCH')
            for inp_id in cs.get('input_evidence_ids') or []:
                inp = self.sidecar.get_record('evidences', tenant_id, inp_id)
                if inp is None or inp.get('tombstone') or inp.get('revocation_status') != 'active':
                    errs.append(f'CALCULATION_INPUT_EVIDENCE_INVALID:{inp_id}')

        # OpenBot Authority live callback (strictly Fail-Closed!)
        if issuer == 'openbot' or ev_type in OPENBOT_AUTHORITATIVE_TYPES:
            if openbot_verifier is None:
                errs.append('OPENBOT_VERIFIER_UNAVAILABLE')
            else:
                try:
                    res = openbot_verifier(envelope, access_context)
                except TimeoutError:
                    errs.append('OPENBOT_VERIFIER_TIMEOUT')
                    return errs
                except Exception:
                    errs.append('OPENBOT_VERIFIER_ERROR')
                    return errs
                if not isinstance(res, dict):
                    errs.append('OPENBOT_VERIFIER_INVALID_RESPONSE')
                    return errs
                if res.get('tombstone'):
                    errs.append('OPENBOT_TOMBSTONE_DETECTED')
                if res.get('revoked') or res.get('status') in ('revoked', 'tombstoned', 'expired'):
                    errs.append('OPENBOT_ATTESTATION_REVOKED')
                if res.get('signature_valid') is False:
                    errs.append('OPENBOT_SIGNATURE_INVALID')
                if res.get('sar_verification') == 'unverified':
                    errs.append('OPENBOT_SAR_UNVERIFIED')
                if res.get('masking_valid') is False:
                    errs.append('OPENBOT_MASKING_RECEIPT_INVALID')
                if res.get('freshness_valid') is False:
                    errs.append('OPENBOT_FRESHNESS_EXPIRED')
                if res.get('policy_generation') is not None:
                    if int(res['policy_generation']) != int(envelope.get('source_generation', 1)):
                        errs.append('OPENBOT_POLICY_GENERATION_MISMATCH')
                if not res.get('valid', False):
                    errs.append(str(res.get('reason_code') or 'OPENBOT_VERIFICATION_DENIED'))

        return errs
