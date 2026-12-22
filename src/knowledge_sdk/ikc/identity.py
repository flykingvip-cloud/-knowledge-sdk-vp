"""Knowledge Identity, SourceRecord tracking, and 6-class deduplication (ADR-IKC-002).

Deduplication NEVER merges different ACLs, ownership, or trust tiers across sources.
"""
from __future__ import annotations

import hashlib
import re
import uuid
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from typing import Any, Optional

from ..exceptions import ValidationError


DEDUP_RELATION_KINDS = frozenset({
    'binary_duplicate',
    'content_duplicate',
    'structural_duplicate',
    'near_duplicate',
    'version_relationship',
    'semantic_similarity',
})


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_text(text: str) -> str:
    return re.sub(r'\s+', ' ', (text or '').strip().lower())


def _shingles(text: str, k: int = 3) -> set[str]:
    norm = _normalize_text(text)
    if len(norm) < k:
        return {norm} if norm else set()
    return {norm[i:i + k] for i in range(len(norm) - k + 1)}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b)
    return inter / union if union else 0.0


@dataclass(frozen=True)
class SourceRecord:
    source_record_id: str
    tenant_id: str
    asset_id: str
    source_system_id: str
    external_id: str
    binary_sha256: str
    content_sha256: str
    structural_sha256: str
    access_policy_ref: str
    owner_id: str
    trust_tier: str
    recorded_at: str


@dataclass(frozen=True)
class DedupClassification:
    relation_kind: str  # one of DEDUP_RELATION_KINDS or 'unique'
    matched_asset_id: Optional[str]
    matched_source_record_id: Optional[str]
    similarity_score: float
    acl_preserved_separately: bool = True


class KnowledgeIdentityManager:
    """Assigns stable KnowledgeAsset identities and classifies 6 duplicate/evolution relations."""

    def __init__(self, sidecar) -> None:
        self.sidecar = sidecar

    def register_and_classify(
        self,
        *,
        tenant_id: str,
        source_system_id: str,
        external_id: str,
        raw_bytes: bytes,
        normalized_text: str,
        structure_signature: str,
        access_policy_ref: str,
        owner_id: str,
        trust_tier: str,
        explicit_parent_asset_id: Optional[str] = None,
    ) -> tuple[SourceRecord, DedupClassification]:
        if not tenant_id or not source_system_id or not external_id:
            raise ValidationError('SOURCE_IDENTITY_FIELDS_REQUIRED')
        bin_sha = hashlib.sha256(raw_bytes).hexdigest()
        norm = _normalize_text(normalized_text)
        content_sha = hashlib.sha256(norm.encode('utf-8')).hexdigest()
        struct_sha = hashlib.sha256((structure_signature or '').encode('utf-8')).hexdigest()
        new_shingles = _shingles(norm)

        existing = self.sidecar.list_records('source_records', tenant_id, limit=2000)
        matched_kind = 'unique'
        matched_asset: Optional[str] = None
        matched_src: Optional[str] = None
        best_sim = 0.0

        if explicit_parent_asset_id:
            matched_kind = 'version_relationship'
            matched_asset = explicit_parent_asset_id
            best_sim = 1.0
        else:
            for rec in existing:
                if rec.get('source_system_id') == source_system_id and rec.get('external_id') == external_id and rec.get('binary_sha256') != bin_sha:
                    matched_kind = 'version_relationship'
                    matched_asset = rec['asset_id']
                    matched_src = rec['source_record_id']
                    best_sim = 1.0
                    break
                if rec.get('binary_sha256') == bin_sha:
                    matched_kind = 'binary_duplicate'
                    matched_asset = rec['asset_id']
                    matched_src = rec['source_record_id']
                    best_sim = 1.0
                    break
                if rec.get('content_sha256') == content_sha:
                    matched_kind = 'content_duplicate'
                    matched_asset = rec['asset_id']
                    matched_src = rec['source_record_id']
                    best_sim = 1.0
                    break
                if structure_signature and rec.get('structural_sha256') == struct_sha:
                    matched_kind = 'structural_duplicate'
                    matched_asset = rec['asset_id']
                    matched_src = rec['source_record_id']
                    best_sim = 0.95
                    break
                prev_text = rec.get('sample_text', '')
                sim = _jaccard(new_shingles, _shingles(prev_text))
                if sim >= 0.85 and sim > best_sim:
                    matched_kind = 'near_duplicate'
                    matched_asset = rec['asset_id']
                    matched_src = rec['source_record_id']
                    best_sim = sim
                elif sim >= 0.55 and sim > best_sim and matched_kind == 'unique':
                    matched_kind = 'semantic_similarity'
                    matched_asset = rec['asset_id']
                    matched_src = rec['source_record_id']
                    best_sim = sim

        # Even when deduplicated onto an existing asset_id, every SourceRecord preserves
        # its own access_policy_ref, owner_id, and trust_tier independently.
        asset_id = matched_asset if matched_kind in ('binary_duplicate', 'content_duplicate', 'version_relationship') and matched_asset else f'ka_{uuid.uuid4().hex[:16]}'
        source_rec = SourceRecord(
            source_record_id=f'sr_{uuid.uuid4().hex[:16]}',
            tenant_id=tenant_id,
            asset_id=asset_id,
            source_system_id=source_system_id,
            external_id=external_id,
            binary_sha256=bin_sha,
            content_sha256=content_sha,
            structural_sha256=struct_sha,
            access_policy_ref=access_policy_ref,
            owner_id=owner_id,
            trust_tier=trust_tier,
            recorded_at=_utc_now(),
        )
        stored = asdict(source_rec)
        stored['sample_text'] = norm[:512]
        self.sidecar.put_record(
            'source_records', tenant_id, source_rec.source_record_id, stored,
            kind=source_system_id, status='active', search_text=f'{external_id} {norm[:200]}',
        )

        classification = DedupClassification(
            relation_kind=matched_kind,
            matched_asset_id=matched_asset,
            matched_source_record_id=matched_src,
            similarity_score=round(best_sim, 4),
            acl_preserved_separately=True,
        )
        if matched_kind in DEDUP_RELATION_KINDS and matched_asset:
            link_id = f'dl_{uuid.uuid4().hex[:16]}'
            self.sidecar.put_record(
                'dedup_links', tenant_id, link_id,
                {
                    'link_id': link_id,
                    'source_record_id': source_rec.source_record_id,
                    'asset_id': asset_id,
                    'matched_asset_id': matched_asset,
                    'matched_source_record_id': matched_src,
                    'relation_kind': matched_kind,
                    'similarity_score': classification.similarity_score,
                    'acl_preserved_separately': True,
                },
                kind=matched_kind, status='active',
            )
        return source_rec, classification
