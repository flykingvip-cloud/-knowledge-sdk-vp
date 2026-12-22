"""Persistent IKC IntakeJob & KnowledgeProductionJob queue with Checkpoint, Retry, and DLQ."""
from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from ..exceptions import ConflictError, NotFoundError, ValidationError


SAFE_ERROR_CODES = frozenset({
    'PARSE_FAILED',
    'EXTRACT_FAILED',
    'DEDUP_FAILED',
    'ASSOCIATE_FAILED',
    'GOVERNANCE_CHECK_FAILED',
    'ADAPTER_UNAVAILABLE',
    'SOURCE_POLICY_INVALID',
    'CANCELLED_BY_OPERATOR',
})

PRODUCTION_STAGES = (
    'queued',
    'parsing',
    'extracting',
    'deduplicating',
    'associating',
    'governance_check',
    'completed',
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _fingerprint(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class PipelineVersion:
    pipeline_id: str
    version: str
    checksum: str


@dataclass(frozen=True)
class ProductionJobRecord:
    job_id: str
    tenant_id: str
    idempotency_key: str
    fingerprint: str
    pipeline_kind: str  # document | collaboration | structured_data | multimodal_engineering
    pipeline_version: dict[str, str]
    intake_status: str  # queued | validating | accepted | rejected | cancelled
    production_status: str  # queued | parsing | extracting | deduplicating | associating | governance_check | completed | failed | dlq | cancelled
    checkpoint_stage: str
    checkpoint_data: dict[str, Any]
    attempts: int
    max_attempts: int
    error_code: Optional[str]
    asset_id: Optional[str]
    publication_id: Optional[str]
    created_at: str
    updated_at: str


class PersistentIKCJobQueue:
    """Sidecar-backed persistent job queue with idempotency, checkpoint resume, retry & DLQ."""

    def __init__(self, sidecar) -> None:
        self.sidecar = sidecar

    def submit_intake(
        self,
        *,
        tenant_id: str,
        idempotency_key: str,
        pipeline_kind: str,
        pipeline_version: PipelineVersion,
        request_summary: dict[str, Any],
        max_attempts: int = 3,
    ) -> ProductionJobRecord:
        if not tenant_id or not idempotency_key:
            raise ValidationError('INVALID_INTAKE_SUBMISSION')
        if pipeline_kind not in ('document', 'collaboration', 'structured_data', 'multimodal_engineering'):
            raise ValidationError('INVALID_PIPELINE_KIND')
        if type(max_attempts) is not int or not 1 <= max_attempts <= 10:
            raise ValidationError('INVALID_MAX_ATTEMPTS')

        fp = _fingerprint({'pipeline_kind': pipeline_kind, 'request_summary': request_summary, 'max_attempts': max_attempts})
        for existing in self.sidecar.list_records('ikc_jobs', tenant_id, limit=2000):
            if existing.get('idempotency_key') == idempotency_key:
                if existing.get('fingerprint') != fp:
                    raise ConflictError('IDEMPOTENCY_CONFLICT')
                return _to_job(existing)

        now = _utc_now()
        rec = ProductionJobRecord(
            job_id=f'ikc_{uuid.uuid4().hex[:16]}',
            tenant_id=tenant_id,
            idempotency_key=idempotency_key,
            fingerprint=fp,
            pipeline_kind=pipeline_kind,
            pipeline_version=asdict(pipeline_version),
            intake_status='accepted',
            production_status='queued',
            checkpoint_stage='queued',
            checkpoint_data={},
            attempts=1,
            max_attempts=max_attempts,
            error_code=None,
            asset_id=None,
            publication_id=None,
            created_at=now,
            updated_at=now,
        )
        self.sidecar.put_record(
            'ikc_jobs', tenant_id, rec.job_id, asdict(rec),
            kind=pipeline_kind, status='queued',
            outbox_event=('ikc.job.accepted', {'job_id': rec.job_id, 'pipeline_kind': pipeline_kind}),
        )
        return rec

    def get_job(self, tenant_id: str, job_id: str) -> ProductionJobRecord:
        raw = self.sidecar.get_record('ikc_jobs', tenant_id, job_id)
        if raw is None:
            raise NotFoundError('IKC_JOB_NOT_FOUND')
        return _to_job(raw)

    def save_checkpoint(
        self,
        *,
        tenant_id: str,
        job_id: str,
        stage: str,
        checkpoint_data: dict[str, Any],
        asset_id: Optional[str] = None,
        publication_id: Optional[str] = None,
    ) -> ProductionJobRecord:
        if stage not in PRODUCTION_STAGES:
            raise ValidationError(f'INVALID_PRODUCTION_STAGE:{stage}')
        raw = self.sidecar.get_record('ikc_jobs', tenant_id, job_id)
        if raw is None:
            raise NotFoundError('IKC_JOB_NOT_FOUND')
        updated = dict(raw)
        updated.pop('_sidecar_revision', None)
        updated['production_status'] = stage
        updated['checkpoint_stage'] = stage
        merged_cp = dict(updated.get('checkpoint_data') or {})
        merged_cp.update(checkpoint_data)
        updated['checkpoint_data'] = merged_cp
        if asset_id:
            updated['asset_id'] = asset_id
        if publication_id:
            updated['publication_id'] = publication_id
        updated['error_code'] = None
        updated['updated_at'] = _utc_now()
        self.sidecar.put_record('ikc_jobs', tenant_id, job_id, updated, kind=updated['pipeline_kind'], status=stage)
        return _to_job(updated)

    def record_failure(self, *, tenant_id: str, job_id: str, error_code: str) -> ProductionJobRecord:
        # Never store raw exception stack traces, credentials, or PII.
        if error_code not in SAFE_ERROR_CODES:
            raise ValidationError('UNSAFE_OR_UNKNOWN_ERROR_CODE')
        raw = self.sidecar.get_record('ikc_jobs', tenant_id, job_id)
        if raw is None:
            raise NotFoundError('IKC_JOB_NOT_FOUND')
        updated = dict(raw)
        updated.pop('_sidecar_revision', None)
        attempts = int(updated['attempts'])
        max_attempts = int(updated['max_attempts'])
        next_status = 'dlq' if attempts >= max_attempts else 'failed'
        updated['production_status'] = next_status
        updated['error_code'] = error_code
        updated['updated_at'] = _utc_now()
        self.sidecar.put_record(
            'ikc_jobs', tenant_id, job_id, updated,
            kind=updated['pipeline_kind'], status=next_status,
            outbox_event=(f'ikc.job.{next_status}', {'job_id': job_id, 'error_code': error_code, 'attempts': attempts}),
        )
        return _to_job(updated)

    def retry_from_checkpoint(self, *, tenant_id: str, job_id: str) -> ProductionJobRecord:
        raw = self.sidecar.get_record('ikc_jobs', tenant_id, job_id)
        if raw is None:
            raise NotFoundError('IKC_JOB_NOT_FOUND')
        if raw['production_status'] != 'failed':
            raise ConflictError('JOB_RETRY_ONLY_ALLOWED_FROM_FAILED')
        if int(raw['attempts']) >= int(raw['max_attempts']):
            raise ConflictError('JOB_MAX_ATTEMPTS_EXCEEDED_USE_DLQ')
        updated = dict(raw)
        updated.pop('_sidecar_revision', None)
        updated['attempts'] = int(raw['attempts']) + 1
        updated['production_status'] = raw['checkpoint_stage']
        updated['error_code'] = None
        updated['updated_at'] = _utc_now()
        self.sidecar.put_record('ikc_jobs', tenant_id, job_id, updated, kind=updated['pipeline_kind'], status=updated['production_status'])
        return _to_job(updated)


def _to_job(raw: dict[str, Any]) -> ProductionJobRecord:
    return ProductionJobRecord(
        job_id=raw['job_id'],
        tenant_id=raw['tenant_id'],
        idempotency_key=raw['idempotency_key'],
        fingerprint=raw['fingerprint'],
        pipeline_kind=raw['pipeline_kind'],
        pipeline_version=dict(raw['pipeline_version']),
        intake_status=raw['intake_status'],
        production_status=raw['production_status'],
        checkpoint_stage=raw['checkpoint_stage'],
        checkpoint_data=dict(raw.get('checkpoint_data') or {}),
        attempts=int(raw['attempts']),
        max_attempts=int(raw['max_attempts']),
        error_code=raw.get('error_code'),
        asset_id=raw.get('asset_id'),
        publication_id=raw.get('publication_id'),
        created_at=raw['created_at'],
        updated_at=raw['updated_at'],
    )
