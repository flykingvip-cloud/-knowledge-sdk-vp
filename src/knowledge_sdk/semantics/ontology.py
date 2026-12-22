"""Enterprise Ontology Registry with version compatibility & read-only OpenBot catalog seed export."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional, Sequence

from ..exceptions import ConflictError, NotFoundError, ValidationError
from ..storage.sidecar_protocol import assert_safe_sidecar_payload
from .foundation import LIFECYCLE_STATUSES, utc_now, validate_choice


VALID_VALUE_TYPES = frozenset({
    'string', 'number', 'integer', 'boolean', 'date', 'datetime',
    'currency', 'enum', 'reference', 'array', 'object',
})

VALID_SENSITIVITY_LEVELS = frozenset({
    'public', 'internal', 'confidential', 'restricted', 'pii',
})


@dataclass(frozen=True)
class SemanticPropertyDef:
    key: str
    value_type: str
    required: bool = False
    sensitivity: str = 'internal'
    description: str = ''

    def to_dict(self) -> dict[str, Any]:
        return {
            'key': self.key,
            'value_type': self.value_type,
            'required': self.required,
            'sensitivity': self.sensitivity,
            'description': self.description,
        }


@dataclass(frozen=True)
class SemanticObjectTypeRecord:
    semantic_type_id: str
    tenant_id: str
    name: str
    version: int
    properties: tuple[SemanticPropertyDef, ...]
    allowed_relations: tuple[str, ...]
    lifecycle_status: str
    authority_owner: str
    display_name: str
    description: str
    domain_pack_id: Optional[str]
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            'semantic_type_id': self.semantic_type_id,
            'tenant_id': self.tenant_id,
            'name': self.name,
            'version': self.version,
            'properties': [p.to_dict() for p in self.properties],
            'allowed_relations': list(self.allowed_relations),
            'lifecycle_status': self.lifecycle_status,
            'authority_owner': self.authority_owner,
            'display_name': self.display_name,
            'description': self.description,
            'domain_pack_id': self.domain_pack_id,
            'updated_at': self.updated_at,
        }


class OntologyRegistry:
    """Manages enterprise SemanticObjectTypes (logical semantics only; zero physical schemas/SQL)."""

    def __init__(self, sidecar) -> None:
        self.sidecar = sidecar

    def register_object_type(
        self,
        *,
        tenant_id: str,
        semantic_type_id: str,
        name: str,
        properties: Sequence[dict[str, Any] | SemanticPropertyDef],
        allowed_relations: Sequence[str] = (),
        display_name: Optional[str] = None,
        description: str = '',
        lifecycle_status: str = 'approved',
        domain_pack_id: Optional[str] = None,
        allow_breaking_upgrade: bool = False,
    ) -> SemanticObjectTypeRecord:
        if not semantic_type_id.strip() or not name.strip():
            raise ValidationError('SEMANTIC_TYPE_ID_AND_NAME_REQUIRED')
        validate_choice(lifecycle_status, LIFECYCLE_STATUSES, 'INVALID_ONTOLOGY_STATUS')

        prop_defs: list[SemanticPropertyDef] = []
        seen_keys: set[str] = set()
        for raw in properties:
            p = raw if isinstance(raw, SemanticPropertyDef) else SemanticPropertyDef(
                key=str(raw['key']).strip(),
                value_type=str(raw.get('value_type', 'string')).strip(),
                required=bool(raw.get('required', False)),
                sensitivity=str(raw.get('sensitivity', 'internal')).strip(),
                description=str(raw.get('description', '')),
            )
            if not p.key or p.key in seen_keys:
                raise ValidationError(f'INVALID_OR_DUPLICATE_PROPERTY:{p.key}')
            if p.value_type not in VALID_VALUE_TYPES:
                raise ValidationError(f'INVALID_PROPERTY_VALUE_TYPE:{p.value_type}')
            if p.sensitivity not in VALID_SENSITIVITY_LEVELS:
                raise ValidationError(f'INVALID_PROPERTY_SENSITIVITY:{p.sensitivity}')
            seen_keys.add(p.key)
            prop_defs.append(p)

        existing = self.sidecar.get_record('ontology_types', tenant_id, semantic_type_id)
        next_version = 1
        if existing is not None:
            next_version = int(existing.get('version', 1)) + 1
            if not allow_breaking_upgrade:
                self._check_backward_compatibility(existing, prop_defs)

        now = utc_now()
        record = SemanticObjectTypeRecord(
            semantic_type_id=semantic_type_id,
            tenant_id=tenant_id,
            name=name.strip(),
            version=next_version,
            properties=tuple(prop_defs),
            allowed_relations=tuple(dict.fromkeys(str(r).strip() for r in allowed_relations if str(r).strip())),
            lifecycle_status=lifecycle_status,
            authority_owner='knowledge_sdk',
            display_name=(display_name or name).strip(),
            description=description.strip(),
            domain_pack_id=domain_pack_id,
            updated_at=now,
        )
        payload = record.to_dict()
        assert_safe_sidecar_payload(payload)
        search_text = ' '.join(
            [record.semantic_type_id, record.name, record.display_name, record.description]
            + [p.key for p in record.properties]
            + list(record.allowed_relations)
        )
        self.sidecar.put_record(
            'ontology_types',
            tenant_id,
            semantic_type_id,
            payload,
            kind=record.name,
            status=record.lifecycle_status,
            search_text=search_text,
            outbox_event=(
                'semantic.ontology.updated',
                {'semantic_type_id': semantic_type_id, 'version': next_version},
            ),
        )
        return record

    def _check_backward_compatibility(
        self,
        existing: dict[str, Any],
        new_props: Sequence[SemanticPropertyDef],
    ) -> None:
        old_map = {p['key']: p for p in existing.get('properties', [])}
        new_map = {p.key: p for p in new_props}
        for key, old_p in old_map.items():
            if key not in new_map:
                raise ConflictError(f'BREAKING_ONTOLOGY_CHANGE_REMOVED_PROPERTY:{key}')
            if new_map[key].value_type != old_p.get('value_type'):
                raise ConflictError(f'BREAKING_ONTOLOGY_CHANGE_TYPE_CHANGED:{key}')
        for key, new_p in new_map.items():
            if key not in old_map and new_p.required:
                raise ConflictError(f'BREAKING_ONTOLOGY_CHANGE_NEW_REQUIRED_PROPERTY:{key}')

    def get_object_type(self, tenant_id: str, semantic_type_id: str) -> SemanticObjectTypeRecord:
        raw = self.sidecar.get_record('ontology_types', tenant_id, semantic_type_id)
        if raw is None:
            raise NotFoundError(f'SEMANTIC_TYPE_NOT_FOUND:{semantic_type_id}')
        return self._from_dict(raw)

    def list_object_types(
        self,
        tenant_id: str,
        *,
        status: Optional[str] = None,
        limit: int = 500,
    ) -> list[SemanticObjectTypeRecord]:
        rows = self.sidecar.list_records('ontology_types', tenant_id, status=status, limit=limit)
        return [self._from_dict(r) for r in rows]

    def resolve_business_semantics(
        self,
        tenant_id: str,
        query: str,
        *,
        include_candidates: bool = False,
        limit: int = 20,
    ) -> list[SemanticObjectTypeRecord]:
        rows = self.sidecar.search_records('ontology_types', tenant_id, query, limit=max(limit * 2, 20))
        out: list[SemanticObjectTypeRecord] = []
        for r in rows:
            st = r.get('lifecycle_status', 'approved')
            if not include_candidates and st not in ('approved', 'active'):
                continue
            out.append(self._from_dict(r))
            if len(out) >= limit:
                break
        return out

    def export_openbot_catalog_seed(self, tenant_id: str) -> dict[str, Any]:
        """Read-only logical semantic catalog seed for OpenBot Data Capability binding.

        Strictly excludes physical tables, SQL, credentials, or connector configs.
        """
        approved_types = [
            rec for rec in self.list_object_types(tenant_id, limit=500)
            if rec.lifecycle_status in ('approved', 'active')
        ]
        seed = {
            'seed_schema_version': 'ekf-catalog-seed-v1',
            'tenant_id': tenant_id,
            'authority_owner': 'knowledge_sdk',
            'generated_at': utc_now(),
            'object_types': [
                {
                    'semantic_type_id': rec.semantic_type_id,
                    'name': rec.name,
                    'display_name': rec.display_name,
                    'version': rec.version,
                    'logical_properties': [
                        {
                            'key': p.key,
                            'value_type': p.value_type,
                            'required': p.required,
                            'sensitivity': p.sensitivity,
                        }
                        for p in rec.properties
                    ],
                    'allowed_relations': list(rec.allowed_relations),
                }
                for rec in sorted(approved_types, key=lambda x: x.semantic_type_id)
            ],
        }
        assert_safe_sidecar_payload(seed)
        return seed

    def delete_object_type_guarded(self, tenant_id: str, semantic_type_id: str) -> bool:
        """Prevents hard deletion of any SemanticObjectType still referenced by resources or metrics."""
        resources = self.sidecar.list_records('resources', tenant_id, limit=2000)
        for res in resources:
            if res.get('semantic_type_id') == semantic_type_id and res.get('lifecycle_status') != 'revoked':
                raise ConflictError(f'SEMANTIC_TYPE_REFERENCED_BY_RESOURCE:{res["resource_id"]}')
        metrics = self.sidecar.list_records('metrics_rules', tenant_id, limit=2000)
        for m in metrics:
            if semantic_type_id in (m.get('bound_semantic_type_ids') or []):
                raise ConflictError(f'SEMANTIC_TYPE_REFERENCED_BY_METRIC:{m["definition_id"]}')
        return self.sidecar.delete_record('ontology_types', tenant_id, semantic_type_id)

    def _from_dict(self, data: dict[str, Any]) -> SemanticObjectTypeRecord:
        props = tuple(
            SemanticPropertyDef(
                key=p['key'],
                value_type=p['value_type'],
                required=bool(p.get('required', False)),
                sensitivity=p.get('sensitivity', 'internal'),
                description=p.get('description', ''),
            )
            for p in data.get('properties', [])
        )
        return SemanticObjectTypeRecord(
            semantic_type_id=data['semantic_type_id'],
            tenant_id=data['tenant_id'],
            name=data['name'],
            version=int(data['version']),
            properties=props,
            allowed_relations=tuple(data.get('allowed_relations', ())),
            lifecycle_status=data.get('lifecycle_status', 'approved'),
            authority_owner=data.get('authority_owner', 'knowledge_sdk'),
            display_name=data.get('display_name', data['name']),
            description=data.get('description', ''),
            domain_pack_id=data.get('domain_pack_id'),
            updated_at=data.get('updated_at', ''),
        )
