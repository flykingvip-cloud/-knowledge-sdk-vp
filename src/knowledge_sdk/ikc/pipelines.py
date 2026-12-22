"""IKC 4-pipeline production engine covering documents, Mode C Sink A snapshots, collaboration, and CAD."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Optional

from ..exceptions import ConflictError, ValidationError
from ..storage.sidecar_protocol import assert_safe_sidecar_payload
from .adapters import AdapterSlotRegistry, ExtractedUnit, NativeStructuralAnchor
from .identity import DedupClassification, KnowledgeIdentityManager, SourceRecord
from .jobs import PersistentIKCJobQueue, PipelineVersion, ProductionJobRecord
from .publication import PublicationGate, PublicationRecord
from .structured_extracts import StructuredExtractRecord, StructuredExtractStore


DEFAULT_PIPELINE_VERSION = PipelineVersion(
    pipeline_id='ekf-ikc-stdlib',
    version='1.0.0',
    checksum='stdlib-v1-zero-deps',
)


@dataclass(frozen=True)
class ProductionExecutionResult:
    job: ProductionJobRecord
    source_record: SourceRecord
    dedup: DedupClassification
    extracts: list[StructuredExtractRecord]
    publication: PublicationRecord


class IKCPipelineRunner:
    """Runs persistent, checkpointed 4-pipeline knowledge production on top of SidecarStore."""

    def __init__(self, sidecar, *, adapters: Optional[AdapterSlotRegistry] = None) -> None:
        self.sidecar = sidecar
        self.adapters = adapters or AdapterSlotRegistry()
        self.jobs = PersistentIKCJobQueue(sidecar)
        self.identity = KnowledgeIdentityManager(sidecar)
        self.publications = PublicationGate(sidecar)
        self.extracts = StructuredExtractStore(sidecar)

    def submit_and_queue(
        self,
        *,
        tenant_id: str,
        idempotency_key: str,
        pipeline_kind: str,
        source_system_id: str,
        external_id: str,
        media_type: str = 'text/plain',
        max_attempts: int = 3,
    ) -> ProductionJobRecord:
        """Intake phase only: returns accepted/queued job without pretending production is finished."""
        return self.jobs.submit_intake(
            tenant_id=tenant_id,
            idempotency_key=idempotency_key,
            pipeline_kind=pipeline_kind,
            pipeline_version=DEFAULT_PIPELINE_VERSION,
            request_summary={
                'source_system_id': source_system_id,
                'external_id': external_id,
                'media_type': media_type,
            },
            max_attempts=max_attempts,
        )

    def execute_job(
        self,
        *,
        tenant_id: str,
        job_id: str,
        raw_bytes: bytes,
        source_system_id: str,
        external_id: str,
        access_policy_ref: str,
        owner_id: str,
        origin_kind: str = 'document',
        media_type: str = 'text/plain',
        metadata: Optional[dict[str, Any]] = None,
        whole_document_atomic_publication: bool = True,
        ownership_verified: bool = True,
        target_space_visibility: str = 'department',
        usage_purposes: tuple[str, ...] = ('agent_rag',),
        sar_verified_complete: bool = True,
        inject_failure_at: Optional[str] = None,
    ) -> ProductionExecutionResult:
        meta = dict(metadata or {})
        assert_safe_sidecar_payload(meta)
        job = self.jobs.get_job(tenant_id, job_id)
        if job.production_status == 'dlq':
            raise ConflictError('JOB_IN_DLQ_MANUAL_REPLAY_REQUIRED')
        if job.production_status == 'failed':
            job = self.jobs.retry_from_checkpoint(tenant_id=tenant_id, job_id=job_id)

        # Stage 1: parsing
        if job.checkpoint_stage in ('queued', 'parsing'):
            if inject_failure_at == 'parsing':
                self.jobs.record_failure(tenant_id=tenant_id, job_id=job_id, error_code='PARSE_FAILED')
                raise RuntimeError('INJECTED_PARSE_FAILURE')
            job = self.jobs.save_checkpoint(
                tenant_id=tenant_id, job_id=job_id, stage='parsing',
                checkpoint_data={'raw_sha256': hashlib.sha256(raw_bytes).hexdigest(), 'media_type': media_type},
            )

        # Stage 2: extracting
        units = self._extract_units(job.pipeline_kind, raw_bytes, media_type=media_type, metadata=meta)
        if inject_failure_at == 'extracting':
            self.jobs.record_failure(tenant_id=tenant_id, job_id=job_id, error_code='EXTRACT_FAILED')
            raise RuntimeError('INJECTED_EXTRACT_FAILURE')
        job = self.jobs.save_checkpoint(
            tenant_id=tenant_id, job_id=job_id, stage='extracting',
            checkpoint_data={'unit_count': len(units)},
        )

        # Stage 3: deduplicating + Knowledge Identity
        full_text = '\n'.join(u.text for u in units)
        structure_sig = '|'.join(f'{u.unit_kind}:{u.anchor.anchor_kind}' for u in units)
        trust_tier = 'source_fact' if origin_kind in ('document', 'mode_c_materialized_snapshot') else 'extracted_fact'
        source_rec, dedup = self.identity.register_and_classify(
            tenant_id=tenant_id,
            source_system_id=source_system_id,
            external_id=external_id,
            raw_bytes=raw_bytes,
            normalized_text=full_text,
            structure_signature=structure_sig,
            access_policy_ref=access_policy_ref,
            owner_id=owner_id,
            trust_tier=trust_tier,
        )
        job = self.jobs.save_checkpoint(
            tenant_id=tenant_id, job_id=job_id, stage='deduplicating',
            checkpoint_data={'dedup_kind': dedup.relation_kind, 'source_record_id': source_rec.source_record_id},
            asset_id=source_rec.asset_id,
        )

        # Stage 4: associating + persisting structured extracts
        initial_extract_status = 'confirmed' if origin_kind == 'document' and not whole_document_atomic_publication else 'candidate'
        saved_extracts = self.extracts.save_units(
            tenant_id=tenant_id, asset_id=source_rec.asset_id, units=units, initial_status=initial_extract_status,
        )
        job = self.jobs.save_checkpoint(
            tenant_id=tenant_id, job_id=job_id, stage='associating',
            checkpoint_data={'extract_ids': [e.extract_id for e in saved_extracts]},
            asset_id=source_rec.asset_id,
        )

        # Stage 5: governance_check -> PublicationGate
        pub = self.publications.create_initial_record(
            tenant_id=tenant_id,
            asset_id=source_rec.asset_id,
            job_id=job_id,
            origin_kind=origin_kind,
            whole_document_atomic_publication=whole_document_atomic_publication,
            ownership_verified=ownership_verified,
            target_space_visibility=target_space_visibility,
            auto_publish_requested=False,
            sar_verified_complete=sar_verified_complete,
            usage_purposes=usage_purposes,
        )
        job = self.jobs.save_checkpoint(
            tenant_id=tenant_id, job_id=job_id, stage='governance_check',
            checkpoint_data={'publication_state': pub.state},
            asset_id=source_rec.asset_id,
            publication_id=pub.publication_id,
        )

        # Stage 6: completed
        job = self.jobs.save_checkpoint(
            tenant_id=tenant_id, job_id=job_id, stage='completed',
            checkpoint_data={'completed': True},
            asset_id=source_rec.asset_id,
            publication_id=pub.publication_id,
        )
        return ProductionExecutionResult(
            job=job,
            source_record=source_rec,
            dedup=dedup,
            extracts=saved_extracts,
            publication=pub,
        )

    def ingest_mode_c_sink_a_snapshot(
        self,
        *,
        tenant_id: str,
        idempotency_key: str,
        manifest: dict[str, Any],
        masked_payload: dict[str, Any],
        owner_id: str,
        access_policy_ref: str,
    ) -> ProductionExecutionResult:
        """Accepts an OpenBot Mode C Sink A materialized snapshot into IKC with full SAR/masking checks."""
        assert_safe_sidecar_payload(manifest)
        assert_safe_sidecar_payload(masked_payload)
        if manifest.get('sink_mode') != 'sink_a_sdk_ikc':
            raise ValidationError('MODE_C_SINK_A_REQUIRED_FOR_IKC_INGEST')
        if manifest.get('tombstone'):
            raise ValidationError('TOMBSTONED_PROJECTION_REJECTED')
        if not manifest.get('masking_receipt'):
            raise ValidationError('MASKING_RECEIPT_REQUIRED')
        sar_ok = manifest.get('publication') == 'complete' and manifest.get('sar_verification') != 'unverified'
        raw_bytes = json.dumps(masked_payload, sort_keys=True, ensure_ascii=False).encode('utf-8')
        job = self.submit_and_queue(
            tenant_id=tenant_id,
            idempotency_key=idempotency_key,
            pipeline_kind='structured_data',
            source_system_id=manifest['source_system_id'],
            external_id=manifest['projection_id'],
            media_type='application/json',
        )
        return self.execute_job(
            tenant_id=tenant_id,
            job_id=job.job_id,
            raw_bytes=raw_bytes,
            source_system_id=manifest['source_system_id'],
            external_id=manifest['projection_id'],
            access_policy_ref=access_policy_ref,
            owner_id=owner_id,
            origin_kind='mode_c_materialized_snapshot',
            media_type='application/json',
            metadata={
                'projection_id': manifest['projection_id'],
                'masking_receipt': manifest['masking_receipt'],
                'policy_generation': manifest['policy_generation'],
                'account_binding_ref': manifest.get('account_binding_ref', ''),
            },
            whole_document_atomic_publication=True,
            ownership_verified=True,
            usage_purposes=tuple(manifest.get('usage_purposes') or ('agent_rag',)),
            sar_verified_complete=sar_ok,
        )

    def promote_cogniweave_memory(
        self,
        *,
        tenant_id: str,
        idempotency_key: str,
        memory_id: str,
        sanitized_text: str,
        owner_id: str,
        access_policy_ref: str,
        ownership_verified: bool,
        target_space_visibility: str = 'department',
    ) -> ProductionExecutionResult:
        """Controlled Memory-to-Knowledge Promotion: ALWAYS lands in candidate/pending_review gate."""
        job = self.submit_and_queue(
            tenant_id=tenant_id,
            idempotency_key=idempotency_key,
            pipeline_kind='collaboration',
            source_system_id='cogniweave',
            external_id=memory_id,
            media_type='text/plain',
        )
        return self.execute_job(
            tenant_id=tenant_id,
            job_id=job.job_id,
            raw_bytes=sanitized_text.encode('utf-8'),
            source_system_id='cogniweave',
            external_id=memory_id,
            access_policy_ref=access_policy_ref,
            owner_id=owner_id,
            origin_kind='cogniweave_memory',
            media_type='text/plain',
            whole_document_atomic_publication=True,
            ownership_verified=ownership_verified,
            target_space_visibility=target_space_visibility,
            usage_purposes=('agent_rag',),
        )

    def _extract_units(
        self,
        pipeline_kind: str,
        raw_bytes: bytes,
        *,
        media_type: str,
        metadata: dict[str, Any],
    ) -> list[ExtractedUnit]:
        if pipeline_kind == 'document':
            if media_type in ('text/csv', 'application/csv'):
                return self.adapters.table.parse_table(raw_bytes, media_type=media_type, metadata=metadata)
            return self.adapters.document.parse(raw_bytes, media_type=media_type, metadata=metadata)
        if pipeline_kind == 'collaboration':
            return self.adapters.collaboration.extract(raw_bytes, media_type=media_type, metadata=metadata)
        if pipeline_kind == 'multimodal_engineering':
            return self.adapters.engineering.parse_engineering(raw_bytes, media_type=media_type, metadata=metadata)
        if pipeline_kind == 'structured_data':
            text = raw_bytes.decode('utf-8', errors='replace')
            return [
                ExtractedUnit(
                    unit_id='u_snap_1',
                    unit_kind='snapshot_record',
                    text=text,
                    anchor=NativeStructuralAnchor(
                        anchor_kind='snapshot_field',
                        locator={
                            'projection_id': metadata.get('projection_id', ''),
                            'masking_receipt': metadata.get('masking_receipt', ''),
                        },
                        excerpt_sha256=hashlib.sha256(text.encode('utf-8')).hexdigest(),
                    ),
                    trust_tier='source_fact',
                    metadata=metadata,
                )
            ]
        raise ValidationError(f'UNSUPPORTED_PIPELINE_KIND:{pipeline_kind}')
