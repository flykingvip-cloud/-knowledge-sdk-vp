"""Declarative Domain Pack Registry (manifest-only, zero code execution, rollback & built-in packs)."""
from __future__ import annotations

from typing import Any, Optional

from ..exceptions import ConflictError, NotFoundError, ValidationError
from ..storage.sidecar_protocol import assert_safe_sidecar_payload
from .foundation import canonical_sha256, utc_now
from .impact import SemanticImpactAnalyzer
from .metrics_rules import MetricRuleRegistry
from .ontology import OntologyRegistry
from .terminology import TerminologyRegistry


FORBIDDEN_PACK_KEYS = frozenset({'python_code', 'script', 'exec', 'eval', 'shell', 'command', 'entrypoint'})


def _check_declarative_only(obj: Any) -> None:
    if isinstance(obj, dict):
        bad = set(obj.keys()) & FORBIDDEN_PACK_KEYS
        if bad:
            raise ValidationError(f'NON_DECLARATIVE_PACK_FIELD:{sorted(bad)[0]}')
        for v in obj.values():
            _check_declarative_only(v)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _check_declarative_only(item)


BUILTIN_CORE_SEMANTIC_PACK: dict[str, Any] = {
    'pack_id': 'pack.core.semantic.v1',
    'name': 'Core Semantic Pack',
    'version': '1.0.0',
    'requires': [],
    'description': 'Foundational enterprise semantic types and terminology shared across domains.',
    'object_types': [
        {
            'semantic_type_id': 'sem.enterprise.organization',
            'name': 'Organization',
            'display_name': 'Enterprise Organization',
            'description': 'Legal entity, subsidiary, or business unit.',
            'properties': [
                {'key': 'org_code', 'value_type': 'string', 'required': True, 'sensitivity': 'internal'},
                {'key': 'legal_name', 'value_type': 'string', 'required': True, 'sensitivity': 'internal'},
                {'key': 'credit_tier', 'value_type': 'enum', 'required': False, 'sensitivity': 'confidential'},
            ],
            'allowed_relations': ['OWNS', 'GOVERNED_BY', 'HAS_CONTRACT'],
        },
        {
            'semantic_type_id': 'sem.enterprise.policy',
            'name': 'Policy',
            'display_name': 'Enterprise Policy & SOP',
            'description': 'Governed enterprise rule, compliance policy, or standard operating procedure.',
            'properties': [
                {'key': 'policy_code', 'value_type': 'string', 'required': True, 'sensitivity': 'internal'},
                {'key': 'effective_from', 'value_type': 'date', 'required': False, 'sensitivity': 'internal'},
            ],
            'allowed_relations': ['GOVERNS', 'SUPERSEDES', 'REFERENCED_BY'],
        },
        {
            'semantic_type_id': 'sem.enterprise.meeting_decision',
            'name': 'MeetingDecision',
            'display_name': 'Confirmed Meeting Decision',
            'description': 'Human-confirmed decision distilled from collaboration or review meetings.',
            'properties': [
                {'key': 'decision_id', 'value_type': 'string', 'required': True, 'sensitivity': 'confidential'},
                {'key': 'decided_at', 'value_type': 'datetime', 'required': False, 'sensitivity': 'internal'},
            ],
            'allowed_relations': ['DISCUSSED_IN', 'AFFECTS', 'GOVERNED_BY'],
        },
    ],
    'terminology': [
        {
            'term_id': 'term.core.sla',
            'canonical_term': 'Freshness SLA',
            'domain': 'governance',
            'definition': 'Maximum allowed staleness window before a snapshot requires live refresh.',
            'synonyms': ['数据新鲜度SLA', '快照时效'],
        },
    ],
    'metrics_rules': [],
}


BUILTIN_CUSTOMER_360_PACK: dict[str, Any] = {
    'pack_id': 'pack.customer360.v1',
    'name': 'Customer 360 Pack',
    'version': '1.0.0',
    'requires': ['pack.core.semantic.v1'],
    'description': 'Cross-system Customer 360 ontology spanning Contracts, ERP SalesOrders, CRM Opportunities, Meetings & Collection Metrics.',
    'object_types': [
        {
            'semantic_type_id': 'sem.c360.customer',
            'name': 'Customer',
            'display_name': 'Enterprise Customer',
            'description': 'Unified logical customer spanning ERP, CRM, contracts, and collaboration.',
            'properties': [
                {'key': 'customer_code', 'value_type': 'string', 'required': True, 'sensitivity': 'internal'},
                {'key': 'customer_name', 'value_type': 'string', 'required': True, 'sensitivity': 'internal'},
                {'key': 'account_tier', 'value_type': 'enum', 'required': False, 'sensitivity': 'confidential'},
                {'key': 'credit_limit', 'value_type': 'currency', 'required': False, 'sensitivity': 'restricted'},
            ],
            'allowed_relations': ['HAS_CONTRACT', 'PLACED', 'HAS_OPPORTUNITY', 'DISCUSSED_IN'],
        },
        {
            'semantic_type_id': 'sem.c360.contract',
            'name': 'Contract',
            'display_name': 'Customer Contract',
            'description': 'Executed commercial contract including payment terms and credit clauses.',
            'properties': [
                {'key': 'contract_no', 'value_type': 'string', 'required': True, 'sensitivity': 'confidential'},
                {'key': 'payment_term_days', 'value_type': 'integer', 'required': False, 'sensitivity': 'confidential'},
            ],
            'allowed_relations': ['GOVERNED_BY', 'COVERS_ORDER', 'DISCUSSED_IN'],
        },
        {
            'semantic_type_id': 'sem.c360.sales_order',
            'name': 'SalesOrder',
            'display_name': 'ERP Sales Order',
            'description': 'Commercial order record synchronized or queried from ERP.',
            'properties': [
                {'key': 'order_no', 'value_type': 'string', 'required': True, 'sensitivity': 'confidential'},
                {'key': 'order_amount', 'value_type': 'currency', 'required': False, 'sensitivity': 'restricted'},
                {'key': 'ar_balance', 'value_type': 'currency', 'required': False, 'sensitivity': 'restricted'},
            ],
            'allowed_relations': ['GOVERNED_BY', 'BILLED_BY', 'DISCUSSED_IN'],
        },
        {
            'semantic_type_id': 'sem.c360.opportunity',
            'name': 'Opportunity',
            'display_name': 'CRM Sales Opportunity',
            'description': 'Active or historical CRM deal pipeline record.',
            'properties': [
                {'key': 'opportunity_id', 'value_type': 'string', 'required': True, 'sensitivity': 'confidential'},
                {'key': 'stage', 'value_type': 'enum', 'required': False, 'sensitivity': 'internal'},
            ],
            'allowed_relations': ['BELONGS_TO_CUSTOMER', 'DISCUSSED_IN'],
        },
    ],
    'terminology': [
        {
            'term_id': 'term.c360.collection_rate',
            'canonical_term': '回款率',
            'domain': 'finance',
            'definition': '指定账期内已核销回款净额占应收账款净额的比例（扣除退货冲红）。',
            'synonyms': ['Collection Rate', 'Receivables Collection Ratio', '账期回款率'],
            'semantic_type_id': 'sem.c360.customer',
        },
        {
            'term_id': 'term.c360.ar_overdue',
            'canonical_term': '逾期应收账款',
            'domain': 'finance',
            'definition': '超过合同约定付款账期仍未回款的应收金额。',
            'synonyms': ['Overdue AR', 'Past Due Receivables'],
            'semantic_type_id': 'sem.c360.sales_order',
        },
    ],
    'metrics_rules': [
        {
            'definition_id': 'metric.c360.collection_rate',
            'kind': 'metric',
            'name': 'Customer Collection Rate',
            'description': 'Net collected amount divided by net invoiced receivables within period.',
            'unit': 'ratio',
            'lifecycle_status': 'approved',
            'formula_ast': {
                'op': 'div',
                'args': [
                    {'op': 'field', 'ref': 'net_collected_amount'},
                    {'op': 'field', 'ref': 'net_invoiced_receivables'},
                ],
            },
            'calculation_contract': {
                'currency': 'CNY',
                'period_boundary': 'fiscal_quarter',
                'returns_reversal_policy': 'net_of_returns',
                'null_handling': 'fail_closed',
                'rounding_tolerance': 0.0001,
            },
            'bound_semantic_type_ids': ['sem.c360.customer', 'sem.c360.sales_order'],
        },
    ],
}


class DomainPackRegistry:
    """Declarative domain pack installer/upgrader/rollback engine with dependency locking."""

    def __init__(
        self,
        sidecar,
        ontology: OntologyRegistry,
        terminology: TerminologyRegistry,
        metrics: MetricRuleRegistry,
    ) -> None:
        self.sidecar = sidecar
        self.ontology = ontology
        self.terminology = terminology
        self.metrics = metrics

    def install_pack(
        self,
        *,
        tenant_id: str,
        manifest: dict[str, Any],
        installer_id: str,
        allow_breaking_upgrade: bool = False,
    ) -> dict[str, Any]:
        assert_safe_sidecar_payload(manifest)
        _check_declarative_only(manifest)
        pack_id = str(manifest.get('pack_id') or '').strip()
        version = str(manifest.get('version') or '').strip()
        if not pack_id or not version:
            raise ValidationError('PACK_ID_AND_VERSION_REQUIRED')

        # Dependency lock check
        for dep_id in manifest.get('requires') or []:
            dep = self.sidecar.get_record('domain_packs', tenant_id, dep_id)
            if dep is None or dep.get('status') != 'installed':
                raise ConflictError(f'MISSING_REQUIRED_DOMAIN_PACK:{dep_id}')

        existing = self.sidecar.get_record('domain_packs', tenant_id, pack_id)
        previous_manifest = existing.get('manifest') if existing else None

        # Mandatory pre-upgrade impact analysis (Stage 5 compliance gate)
        pre_upgrade_impact = None
        if existing is not None:
            analyzer = SemanticImpactAnalyzer(self.sidecar)
            pack_impact = analyzer.analyze_impact(tenant_id=tenant_id, target_kind='domain_pack', target_id=pack_id)
            type_impacts = [
                analyzer.analyze_impact(tenant_id=tenant_id, target_kind='semantic_type', target_id=st_id)
                for st_id in (existing.get('installed_types') or [])
            ]
            pre_upgrade_impact = {
                'previous_version': existing.get('version'),
                'target_version': version,
                'pack_impact': pack_impact,
                'impacted_object_types': len([ti for ti in type_impacts if ti['total_impacted_items'] > 0]),
                'total_downstream_items': pack_impact['total_impacted_items'] + sum(ti['total_impacted_items'] for ti in type_impacts),
            }

        # Materialize declarative definitions into registries
        installed_types: list[str] = []
        for ot in manifest.get('object_types') or []:
            rec = self.ontology.register_object_type(
                tenant_id=tenant_id,
                semantic_type_id=ot['semantic_type_id'],
                name=ot['name'],
                properties=ot.get('properties') or [],
                allowed_relations=ot.get('allowed_relations') or (),
                display_name=ot.get('display_name'),
                description=ot.get('description', ''),
                lifecycle_status=ot.get('lifecycle_status', 'approved'),
                domain_pack_id=pack_id,
                allow_breaking_upgrade=allow_breaking_upgrade,
            )
            installed_types.append(rec.semantic_type_id)

        installed_terms: list[str] = []
        for term in manifest.get('terminology') or []:
            entry = self.terminology.register_term(
                tenant_id=tenant_id,
                term_id=term['term_id'],
                canonical_term=term['canonical_term'],
                domain=term.get('domain', 'enterprise'),
                definition=term.get('definition', ''),
                synonyms=term.get('synonyms') or (),
                semantic_type_id=term.get('semantic_type_id'),
                lifecycle_status=term.get('lifecycle_status', 'approved'),
                license_metadata=term.get('license_metadata'),
            )
            installed_terms.append(entry.term_id)

        installed_metrics: list[str] = []
        for m in manifest.get('metrics_rules') or []:
            mrec = self.metrics.register_definition(
                tenant_id=tenant_id,
                definition_id=m['definition_id'],
                kind=m.get('kind', 'metric'),
                name=m['name'],
                formula_ast=m['formula_ast'],
                owner_id=installer_id,
                unit=m.get('unit', 'ratio'),
                description=m.get('description', ''),
                lifecycle_status=m.get('lifecycle_status', 'approved'),
                calculation_contract=m.get('calculation_contract'),
                bound_semantic_type_ids=m.get('bound_semantic_type_ids') or (),
                domain_pack_id=pack_id,
            )
            installed_metrics.append(mrec.definition_id)

        record = {
            'pack_id': pack_id,
            'tenant_id': tenant_id,
            'name': manifest.get('name', pack_id),
            'version': version,
            'requires': list(manifest.get('requires') or []),
            'manifest_sha256': canonical_sha256(manifest),
            'manifest': manifest,
            'previous_manifest': previous_manifest,
            'installed_types': installed_types,
            'installed_terms': installed_terms,
            'installed_metrics': installed_metrics,
            'pre_upgrade_impact': pre_upgrade_impact,
            'installer_id': installer_id,
            'status': 'installed',
            'installed_at': utc_now(),
        }
        self.sidecar.put_record(
            'domain_packs',
            tenant_id,
            pack_id,
            record,
            kind='domain_pack',
            status='installed',
            search_text=f"{pack_id} {record['name']} {version}",
            outbox_event=('semantic.domain_pack.installed', {'pack_id': pack_id, 'version': version}),
        )
        return record

    def install_builtin_pack(self, *, tenant_id: str, pack_key: str, installer_id: str) -> dict[str, Any]:
        if pack_key in ('core', 'pack.core.semantic.v1'):
            return self.install_pack(tenant_id=tenant_id, manifest=BUILTIN_CORE_SEMANTIC_PACK, installer_id=installer_id)
        if pack_key in ('customer360', 'pack.customer360.v1'):
            if self.sidecar.get_record('domain_packs', tenant_id, 'pack.core.semantic.v1') is None:
                self.install_pack(tenant_id=tenant_id, manifest=BUILTIN_CORE_SEMANTIC_PACK, installer_id=installer_id)
            return self.install_pack(tenant_id=tenant_id, manifest=BUILTIN_CUSTOMER_360_PACK, installer_id=installer_id)
        raise NotFoundError(f'BUILTIN_DOMAIN_PACK_NOT_FOUND:{pack_key}')

    def rollback_pack(self, *, tenant_id: str, pack_id: str, operator_id: str) -> dict[str, Any]:
        rec = self.sidecar.get_record('domain_packs', tenant_id, pack_id)
        if rec is None:
            raise NotFoundError(f'DOMAIN_PACK_NOT_FOUND:{pack_id}')
        prev = rec.get('previous_manifest')
        if not prev:
            raise ConflictError(f'NO_PREVIOUS_VERSION_TO_ROLLBACK:{pack_id}')
        return self.install_pack(
            tenant_id=tenant_id,
            manifest=prev,
            installer_id=operator_id,
            allow_breaking_upgrade=True,
        )

    def uninstall_pack_guarded(self, *, tenant_id: str, pack_id: str) -> bool:
        rec = self.sidecar.get_record('domain_packs', tenant_id, pack_id)
        if rec is None:
            raise NotFoundError(f'DOMAIN_PACK_NOT_FOUND:{pack_id}')
        # Block uninstall if another installed pack depends on it
        for other in self.sidecar.list_records('domain_packs', tenant_id, status='installed', limit=200):
            if other['pack_id'] != pack_id and pack_id in (other.get('requires') or []):
                raise ConflictError(f'DOMAIN_PACK_REQUIRED_BY:{other["pack_id"]}')
        # Reference-delete protection on types & metrics
        for st_id in rec.get('installed_types') or []:
            self.ontology.delete_object_type_guarded(tenant_id, st_id)
        for m_id in rec.get('installed_metrics') or []:
            self.metrics.delete_definition_guarded(tenant_id, m_id)
        return self.sidecar.delete_record('domain_packs', tenant_id, pack_id)
