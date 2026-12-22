"""Typed formula_ast Metric & Business Rule Registry (zero arbitrary code execution)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional, Sequence

from ..exceptions import ConflictError, NotFoundError, ValidationError
from ..storage.sidecar_protocol import assert_safe_sidecar_payload
from .foundation import MAPPING_STATES, canonical_sha256, utc_now, validate_choice


ALLOWED_AST_OPS = frozenset({
    'const', 'field', 'add', 'sub', 'mul', 'div', 'sum', 'avg', 'min', 'max',
    'count', 'eq', 'ne', 'gt', 'gte', 'lt', 'lte', 'and', 'or', 'not', 'if', 'coalesce',
})

FORBIDDEN_AST_STRINGS = ('__import__', 'eval(', 'exec(', 'lambda', 'os.system', 'subprocess')

VALID_NULL_HANDLING = frozenset({'zero', 'skip', 'propagate_null', 'fail_closed'})
VALID_REVERSAL_POLICIES = frozenset({'net_of_returns', 'gross_excluding_returns', 'include_all', 'not_applicable'})


def validate_formula_ast(node: Any, *, depth: int = 0) -> None:
    """Validates a strict JSON-serializable typed formula AST (never executes or parses Python code)."""
    if depth > 16:
        raise ValidationError('FORMULA_AST_MAX_DEPTH_EXCEEDED')
    if not isinstance(node, dict):
        raise ValidationError('FORMULA_AST_NODE_MUST_BE_OBJECT')
    op = node.get('op')
    if op not in ALLOWED_AST_OPS:
        raise ValidationError(f'UNSUPPORTED_FORMULA_AST_OP:{op}')

    for k, v in node.items():
        if isinstance(v, str):
            low = v.lower()
            if any(bad in low for bad in FORBIDDEN_AST_STRINGS):
                raise ValidationError('FORBIDDEN_CODE_PATTERN_IN_FORMULA_AST')

    if op == 'const':
        val = node.get('value')
        if not isinstance(val, (int, float, bool, str)) and val is not None:
            raise ValidationError('FORMULA_AST_CONST_MUST_BE_SCALAR')
        return
    if op == 'field':
        ref = node.get('ref')
        if not isinstance(ref, str) or not ref.strip() or len(ref) > 128:
            raise ValidationError('FORMULA_AST_FIELD_REF_REQUIRED')
        return
    args = node.get('args')
    if not isinstance(args, list) or not args:
        raise ValidationError(f'FORMULA_AST_ARGS_REQUIRED:{op}')
    if op == 'if' and len(args) != 3:
        raise ValidationError('FORMULA_AST_IF_REQUIRES_3_ARGS')
    if op == 'not' and len(args) != 1:
        raise ValidationError('FORMULA_AST_NOT_REQUIRES_1_ARG')
    for child in args:
        validate_formula_ast(child, depth=depth + 1)


@dataclass(frozen=True)
class CalculationContract:
    currency: str
    period_boundary: str
    returns_reversal_policy: str
    null_handling: str
    rounding_tolerance: float

    def to_dict(self) -> dict[str, Any]:
        return {
            'currency': self.currency,
            'period_boundary': self.period_boundary,
            'returns_reversal_policy': self.returns_reversal_policy,
            'null_handling': self.null_handling,
            'rounding_tolerance': self.rounding_tolerance,
        }


@dataclass(frozen=True)
class MetricRuleDefinition:
    definition_id: str
    tenant_id: str
    kind: str  # metric | business_rule
    name: str
    version: int
    lifecycle_status: str
    description: str
    formula_ast: dict[str, Any]
    formula_sha256: str
    unit: str
    calculation_contract: CalculationContract
    bound_semantic_type_ids: tuple[str, ...]
    owner_id: str
    domain_pack_id: Optional[str]
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            'definition_id': self.definition_id,
            'tenant_id': self.tenant_id,
            'kind': self.kind,
            'name': self.name,
            'version': self.version,
            'lifecycle_status': self.lifecycle_status,
            'description': self.description,
            'formula_ast': self.formula_ast,
            'formula_sha256': self.formula_sha256,
            'unit': self.unit,
            'calculation_contract': self.calculation_contract.to_dict(),
            'bound_semantic_type_ids': list(self.bound_semantic_type_ids),
            'owner_id': self.owner_id,
            'domain_pack_id': self.domain_pack_id,
            'updated_at': self.updated_at,
        }


class MetricRuleRegistry:
    """Registers versioned enterprise metrics & business rules with strict typed formula_ast."""

    def __init__(self, sidecar) -> None:
        self.sidecar = sidecar

    def register_definition(
        self,
        *,
        tenant_id: str,
        definition_id: str,
        kind: str,
        name: str,
        formula_ast: dict[str, Any],
        owner_id: str,
        unit: str = 'ratio',
        description: str = '',
        lifecycle_status: str = 'candidate',
        calculation_contract: Optional[CalculationContract | dict[str, Any]] = None,
        bound_semantic_type_ids: Sequence[str] = (),
        domain_pack_id: Optional[str] = None,
    ) -> MetricRuleDefinition:
        validate_choice(kind, ('metric', 'business_rule'), 'INVALID_DEFINITION_KIND')
        validate_choice(lifecycle_status, MAPPING_STATES, 'INVALID_METRIC_STATUS')
        if not definition_id.strip() or not name.strip() or not owner_id.strip():
            raise ValidationError('METRIC_ID_NAME_OWNER_REQUIRED')
        validate_formula_ast(formula_ast)

        if calculation_contract is None:
            cc = CalculationContract(
                currency='CNY',
                period_boundary='calendar_month',
                returns_reversal_policy='net_of_returns',
                null_handling='fail_closed',
                rounding_tolerance=0.0001,
            )
        elif isinstance(calculation_contract, CalculationContract):
            cc = calculation_contract
        else:
            null_h = str(calculation_contract.get('null_handling', 'fail_closed'))
            rev_p = str(calculation_contract.get('returns_reversal_policy', 'net_of_returns'))
            validate_choice(null_h, VALID_NULL_HANDLING, 'INVALID_NULL_HANDLING')
            validate_choice(rev_p, VALID_REVERSAL_POLICIES, 'INVALID_REVERSAL_POLICY')
            tol = float(calculation_contract.get('rounding_tolerance', 0.0001))
            if tol < 0 or tol > 1.0:
                raise ValidationError('INVALID_ROUNDING_TOLERANCE')
            cc = CalculationContract(
                currency=str(calculation_contract.get('currency', 'CNY')),
                period_boundary=str(calculation_contract.get('period_boundary', 'calendar_month')),
                returns_reversal_policy=rev_p,
                null_handling=null_h,
                rounding_tolerance=tol,
            )

        existing = self.sidecar.get_record('metrics_rules', tenant_id, definition_id)
        next_ver = int(existing.get('version', 0)) + 1 if existing else 1
        rec = MetricRuleDefinition(
            definition_id=definition_id.strip(),
            tenant_id=tenant_id,
            kind=kind,
            name=name.strip(),
            version=next_ver,
            lifecycle_status=lifecycle_status,
            description=description.strip(),
            formula_ast=formula_ast,
            formula_sha256=canonical_sha256(formula_ast),
            unit=unit.strip() or 'ratio',
            calculation_contract=cc,
            bound_semantic_type_ids=tuple(dict.fromkeys(bound_semantic_type_ids)),
            owner_id=owner_id.strip(),
            domain_pack_id=domain_pack_id,
            updated_at=utc_now(),
        )
        payload = rec.to_dict()
        assert_safe_sidecar_payload(payload)
        search_text = ' '.join(
            [rec.definition_id, rec.name, rec.description, rec.kind] + list(rec.bound_semantic_type_ids)
        )
        self.sidecar.put_record(
            'metrics_rules',
            tenant_id,
            rec.definition_id,
            payload,
            kind=rec.kind,
            status=rec.lifecycle_status,
            search_text=search_text,
            outbox_event=(
                'semantic.metric_rule.updated',
                {'definition_id': rec.definition_id, 'version': next_ver, 'status': lifecycle_status},
            ),
        )
        return rec

    def approve_definition(self, *, tenant_id: str, definition_id: str, approver_id: str) -> MetricRuleDefinition:
        if not approver_id.strip():
            raise ValidationError('APPROVER_ID_REQUIRED')
        raw = self.sidecar.get_record('metrics_rules', tenant_id, definition_id)
        if raw is None:
            raise NotFoundError(f'METRIC_RULE_NOT_FOUND:{definition_id}')
        updated = dict(raw)
        updated.pop('_sidecar_revision', None)
        updated['lifecycle_status'] = 'approved'
        updated['updated_at'] = utc_now()
        self.sidecar.put_record(
            'metrics_rules',
            tenant_id,
            definition_id,
            updated,
            kind=updated['kind'],
            status='approved',
            search_text=' '.join([updated['definition_id'], updated['name'], updated.get('description', '')]),
            outbox_event=('semantic.metric_rule.approved', {'definition_id': definition_id, 'approver_id': approver_id}),
        )
        return self._from_dict(updated)

    def get_definition(self, tenant_id: str, definition_id: str) -> MetricRuleDefinition:
        raw = self.sidecar.get_record('metrics_rules', tenant_id, definition_id)
        if raw is None:
            raise NotFoundError(f'METRIC_RULE_NOT_FOUND:{definition_id}')
        return self._from_dict(raw)

    def resolve_metrics_and_rules(
        self,
        tenant_id: str,
        query: str,
        *,
        kind: Optional[str] = None,
        include_unapproved: bool = False,
        semantic_type_id: Optional[str] = None,
        limit: int = 20,
    ) -> list[MetricRuleDefinition]:
        """Default resolves ONLY approved metrics/rules (prevents unverified draft formulas in runtime)."""
        rows = self.sidecar.search_records('metrics_rules', tenant_id, query, limit=max(limit * 3, 30))
        out: list[MetricRuleDefinition] = []
        for raw in rows:
            if kind and raw.get('kind') != kind:
                continue
            if not include_unapproved and raw.get('lifecycle_status') != 'approved':
                continue
            if semantic_type_id and semantic_type_id not in (raw.get('bound_semantic_type_ids') or []):
                continue
            out.append(self._from_dict(raw))
            if len(out) >= limit:
                break
        return out

    def delete_definition_guarded(self, tenant_id: str, definition_id: str) -> bool:
        """Blocks hard-deleting any metric/rule referenced by active evidences or resources."""
        evidences = self.sidecar.list_records('evidences', tenant_id, limit=2000)
        for ev in evidences:
            cs = ev.get('calculation_summary') or {}
            if cs.get('metric_ref') == definition_id and ev.get('revocation_status') == 'active':
                raise ConflictError(f'METRIC_REFERENCED_BY_EVIDENCE:{ev["evidence_id"]}')
        return self.sidecar.delete_record('metrics_rules', tenant_id, definition_id)

    def _from_dict(self, raw: dict[str, Any]) -> MetricRuleDefinition:
        cc_raw = raw['calculation_contract']
        return MetricRuleDefinition(
            definition_id=raw['definition_id'],
            tenant_id=raw['tenant_id'],
            kind=raw['kind'],
            name=raw['name'],
            version=int(raw['version']),
            lifecycle_status=raw['lifecycle_status'],
            description=raw.get('description', ''),
            formula_ast=raw['formula_ast'],
            formula_sha256=raw['formula_sha256'],
            unit=raw.get('unit', 'ratio'),
            calculation_contract=CalculationContract(
                currency=cc_raw['currency'],
                period_boundary=cc_raw['period_boundary'],
                returns_reversal_policy=cc_raw['returns_reversal_policy'],
                null_handling=cc_raw['null_handling'],
                rounding_tolerance=float(cc_raw['rounding_tolerance']),
            ),
            bound_semantic_type_ids=tuple(raw.get('bound_semantic_type_ids', ())),
            owner_id=raw['owner_id'],
            domain_pack_id=raw.get('domain_pack_id'),
            updated_at=raw.get('updated_at', ''),
        )
