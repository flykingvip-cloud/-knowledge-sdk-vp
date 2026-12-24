"""Enterprise IKC async production package (ADR-IKC-002 Rev 1.1)."""
from __future__ import annotations

from .adapters import AdapterSlotRegistry, ExtractedUnit, NativeStructuralAnchor, validate_adapter_slot_handle
from .identity import DEDUP_RELATION_KINDS, DedupClassification, KnowledgeIdentityManager, SourceRecord
from .jobs import PersistentIKCJobQueue, PipelineVersion, ProductionJobRecord, SAFE_ERROR_CODES
from .pipelines import DEFAULT_PIPELINE_VERSION, IKCPipelineRunner, ProductionExecutionResult
from .publication import CANDIDATE_ONLY_ORIGINS, PublicationGate, PublicationRecord
from .structured_extracts import StructuredExtractRecord, StructuredExtractStore

__all__ = [
    'AdapterSlotRegistry',
    'CANDIDATE_ONLY_ORIGINS',
    'DEDUP_RELATION_KINDS',
    'DEFAULT_PIPELINE_VERSION',
    'DedupClassification',
    'ExtractedUnit',
    'IKCPipelineRunner',
    'KnowledgeIdentityManager',
    'NativeStructuralAnchor',
    'PersistentIKCJobQueue',
    'PipelineVersion',
    'ProductionExecutionResult',
    'ProductionJobRecord',
    'PublicationGate',
    'PublicationRecord',
    'SAFE_ERROR_CODES',
    'SourceRecord',
    'StructuredExtractRecord',
    'StructuredExtractStore',
    'validate_adapter_slot_handle',
]
