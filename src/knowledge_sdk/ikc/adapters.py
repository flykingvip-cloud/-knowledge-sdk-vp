"""Pluggable zero-dependency multimodal & structured parser adapter slots (ADR-IKC-002)."""
from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import dataclass
from typing import Any, Optional, Protocol

from ..exceptions import ValidationError


SLOT_HANDLE_RE = re.compile(r'^(slot|deleg|svc):[A-Za-z0-9_.:-]+$')


def validate_adapter_slot_handle(handle: str) -> str:
    if not isinstance(handle, str) or not SLOT_HANDLE_RE.match(handle):
        raise ValidationError('INVALID_ADAPTER_SLOT_HANDLE')
    return handle


@dataclass(frozen=True)
class NativeStructuralAnchor:
    anchor_kind: str  # page_paragraph | table_range | drawing_bbox | meeting_timestamp | snapshot_field
    locator: dict[str, Any]
    excerpt_sha256: str


@dataclass(frozen=True)
class ExtractedUnit:
    unit_id: str
    unit_kind: str  # clause | fact | table | decision_candidate | action_item | drawing_layer | snapshot_record
    text: str
    anchor: NativeStructuralAnchor
    trust_tier: str
    metadata: dict[str, Any]


class DocumentParserAdapter(Protocol):
    slot_handle: str
    def parse(self, raw_bytes: bytes, *, media_type: str, metadata: dict[str, Any]) -> list[ExtractedUnit]: ...


class TableStructureAdapter(Protocol):
    slot_handle: str
    def parse_table(self, raw_bytes: bytes, *, media_type: str, metadata: dict[str, Any]) -> list[ExtractedUnit]: ...


class MultimodalEngineeringAdapter(Protocol):
    slot_handle: str
    def parse_engineering(self, raw_bytes: bytes, *, media_type: str, metadata: dict[str, Any]) -> list[ExtractedUnit]: ...


class CollaborationExtractorAdapter(Protocol):
    slot_handle: str
    def extract(self, raw_bytes: bytes, *, media_type: str, metadata: dict[str, Any]) -> list[ExtractedUnit]: ...


def _sha(text: str) -> str:
    import hashlib
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


class BuiltinDocumentAdapter:
    slot_handle = 'slot:builtin_document_v1'

    def parse(self, raw_bytes: bytes, *, media_type: str, metadata: dict[str, Any]) -> list[ExtractedUnit]:
        text = raw_bytes.decode('utf-8', errors='replace')
        paragraphs = [p.strip() for p in re.split(r'\n\s*\n', text) if p.strip()]
        if not paragraphs and text.strip():
            paragraphs = [text.strip()]
        units: list[ExtractedUnit] = []
        for idx, para in enumerate(paragraphs, start=1):
            units.append(
                ExtractedUnit(
                    unit_id=f'u_doc_{idx}',
                    unit_kind='clause' if ('条款' in para or 'shall' in para.lower() or '必须' in para) else 'fact',
                    text=para,
                    anchor=NativeStructuralAnchor(
                        anchor_kind='page_paragraph',
                        locator={'page': metadata.get('page', 1), 'paragraph': idx},
                        excerpt_sha256=_sha(para),
                    ),
                    trust_tier='source_fact',
                    metadata={'media_type': media_type},
                )
            )
        return units


class BuiltinTableAdapter:
    slot_handle = 'slot:builtin_csv_table_v1'

    def parse_table(self, raw_bytes: bytes, *, media_type: str, metadata: dict[str, Any]) -> list[ExtractedUnit]:
        text = raw_bytes.decode('utf-8', errors='replace')
        reader = list(csv.reader(io.StringIO(text)))
        if not reader:
            return []
        headers = [h.strip() for h in reader[0]]
        units: list[ExtractedUnit] = []
        for row_idx, row in enumerate(reader[1:], start=2):
            pairs = {headers[i] if i < len(headers) else f'col_{i}': val.strip() for i, val in enumerate(row)}
            rendered = json.dumps(pairs, sort_keys=True, ensure_ascii=False)
            units.append(
                ExtractedUnit(
                    unit_id=f'u_tbl_{row_idx}',
                    unit_kind='table',
                    text=rendered,
                    anchor=NativeStructuralAnchor(
                        anchor_kind='table_range',
                        locator={'sheet': metadata.get('sheet', 'default'), 'row_start': row_idx, 'row_end': row_idx,
                                 'headers': headers, 'unit': metadata.get('unit', '')},
                        excerpt_sha256=_sha(rendered),
                    ),
                    trust_tier='source_fact',
                    metadata={'headers': headers, 'row_index': row_idx},
                )
            )
        return units


class BuiltinEngineeringAdapter:
    """Preserves native CAD layer/entity/dimension metadata instead of flattening to raw image."""

    slot_handle = 'slot:builtin_cad_metadata_v1'

    def parse_engineering(self, raw_bytes: bytes, *, media_type: str, metadata: dict[str, Any]) -> list[ExtractedUnit]:
        text = raw_bytes.decode('utf-8', errors='replace').strip()
        try:
            doc = json.loads(text) if text.startswith('{') else {'layers': [{'name': 'default', 'annotation': text}]}
        except json.JSONDecodeError:
            doc = {'layers': [{'name': 'default', 'annotation': text}]}
        layers = doc.get('layers') or []
        units: list[ExtractedUnit] = []
        for idx, layer in enumerate(layers, start=1):
            summary = json.dumps(layer, sort_keys=True, ensure_ascii=False)
            units.append(
                ExtractedUnit(
                    unit_id=f'u_cad_{idx}',
                    unit_kind='drawing_layer',
                    text=summary,
                    anchor=NativeStructuralAnchor(
                        anchor_kind='drawing_bbox',
                        locator={
                            'layer': layer.get('name', f'layer_{idx}'),
                            'bbox': layer.get('bbox', [0, 0, 100, 100]),
                            'dimensions': layer.get('dimensions', []),
                        },
                        excerpt_sha256=_sha(summary),
                    ),
                    trust_tier='extracted_fact',
                    metadata={'media_type': media_type, 'native_layer': layer.get('name', '')},
                )
            )
        return units


class BuiltinCollaborationAdapter:
    """Extracts meeting topics, decision candidates & action items with speaker/timestamp anchors."""

    slot_handle = 'slot:builtin_collaboration_v1'

    def extract(self, raw_bytes: bytes, *, media_type: str, metadata: dict[str, Any]) -> list[ExtractedUnit]:
        text = raw_bytes.decode('utf-8', errors='replace')
        units: list[ExtractedUnit] = []
        for idx, raw_line in enumerate(text.splitlines(), start=1):
            line = raw_line.strip()
            if not line:
                continue
            lower = line.lower()
            if 'decision:' in lower or '决策' in line or '同意' in line:
                kind = 'decision_candidate'
            elif 'action:' in lower or '行动项' in line or '跟进' in line or 'todo' in lower:
                kind = 'action_item'
            else:
                kind = 'fact'
            speaker = metadata.get('speaker', 'unknown')
            ts = f'00:{idx:02d}:00'
            m = re.match(r'^\[([^\]]+)\]\s*([^:：]+)[:：]\s*(.+)$', line)
            if m:
                ts, speaker, content = m.group(1), m.group(2).strip(), m.group(3).strip()
            else:
                content = line
            units.append(
                ExtractedUnit(
                    unit_id=f'u_collab_{idx}',
                    unit_kind=kind,
                    text=content,
                    anchor=NativeStructuralAnchor(
                        anchor_kind='meeting_timestamp',
                        locator={'timestamp': ts, 'speaker': speaker, 'line': idx},
                        excerpt_sha256=_sha(content),
                    ),
                    trust_tier='extracted_fact',
                    metadata={'speaker': speaker, 'timestamp': ts, 'requires_confirmation': True},
                )
            )
        return units


class AdapterSlotRegistry:
    """Registry holding zero-dep defaults and optional pluggable OCR/VLM/CAD external slots."""

    def __init__(self) -> None:
        self.document: DocumentParserAdapter = BuiltinDocumentAdapter()
        self.table: TableStructureAdapter = BuiltinTableAdapter()
        self.engineering: MultimodalEngineeringAdapter = BuiltinEngineeringAdapter()
        self.collaboration: CollaborationExtractorAdapter = BuiltinCollaborationAdapter()

    def register(self, slot_kind: str, adapter: Any) -> None:
        validate_adapter_slot_handle(getattr(adapter, 'slot_handle', ''))
        if slot_kind == 'document':
            self.document = adapter
        elif slot_kind == 'table':
            self.table = adapter
        elif slot_kind == 'engineering':
            self.engineering = adapter
        elif slot_kind == 'collaboration':
            self.collaboration = adapter
        else:
            raise ValidationError(f'UNKNOWN_ADAPTER_SLOT:{slot_kind}')
