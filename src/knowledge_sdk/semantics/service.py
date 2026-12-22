"""Unified EnterpriseKnowledgeService Facade exposing the 12 stable internal domain interfaces."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Optional, Sequence

from ..contracts.evidence import (
    CoreDocLiveVerifier,
    DualAuthorityEvidenceService,
    OpenBotLiveVerifier,
)
from ..contracts.models import Actor
from ..contracts.policy import AgentIdentity, PolicyAction, PolicyContext, Purpose
from ..ikc.adapters import AdapterSlotRegistry
from ..ikc.pipelines import IKCPipelineRunner, ProductionExecutionResult
from ..ikc.jobs import ProductionJobRecord
from ..ikc.publication import PublicationRecord
from ..storage.sidecar_protocol import ReconciliationReport
from ..storage.sidecar_sync import ReferenceReconciliation, SemanticRevocationHandler
from .domain_packs import DomainPackRegistry
from .evaluation import SemanticQualityEvaluator
from .gaps import KnowledgeGapRegistry
from .impact import SemanticImpactAnalyzer
from .metrics_rules import MetricRuleDefinition, MetricRuleRegistry
from .ontology import OntologyRegistry, SemanticObjectTypeRecord
from .relationships import KnowledgeGraphService
from .resources import EnterpriseKnowledgeResourceRegistry
from .terminology import SemanticMappingRecord, TerminologyEntry, TerminologyRegistry


def _purpose_to_core(purpose_str: str) -> Purpose:
    mapping = {
        'agent_rag': Purpose.GROUND_INTERNAL_LLM,
        'enterprise_search': Purpose.READ,
        'analytics': Purpose.READ,
        'audit_review': Purpose.READ,
        'model_training': Purpose.EVAL_AND_TRAIN,
    }
    return mapping.get(purpose_str, Purpose.READ)


class EnterpriseKnowledgeService:
    """Facade composing IKC + Semantics + Resource Registry + Graph + Dual-Authority Evidence + Core ACL."""

    def __init__(
        self,
        sidecar,
        *,
        core_client: Any = None,
        adapters: Optional[AdapterSlotRegistry] = None,
    ) -> None:
        self.sidecar = sidecar
        self.core_client = core_client
        self.ikc = IKCPipelineRunner(sidecar, adapters=adapters)
        self.ontology = OntologyRegistry(sidecar)
        self.terminology = TerminologyRegistry(sidecar)
        self.metrics = MetricRuleRegistry(sidecar)
        self.domain_packs = DomainPackRegistry(sidecar, self.ontology, self.terminology, self.metrics)

        core_acl_checker = self._make_core_acl_checker() if core_client is not None else None
        core_doc_verifier = self._make_core_doc_verifier() if core_client is not None else None

        self.resources = EnterpriseKnowledgeResourceRegistry(sidecar, core_acl_checker=core_acl_checker)
        self.graph = KnowledgeGraphService(sidecar, self.resources)
        self.evidence = DualAuthorityEvidenceService(sidecar, core_doc_verifier=core_doc_verifier)
        self.impact = SemanticImpactAnalyzer(sidecar)
        self.evaluator = SemanticQualityEvaluator(sidecar, self.resources)
        self.gaps = KnowledgeGapRegistry(sidecar)

    def _build_core_actor_and_agent(self, access_context: dict[str, Any]) -> tuple[Actor, Optional[AgentIdentity]]:
        tenant_id = str(access_context['tenant_id'])
        subject_id = str(access_context.get('subject_id') or '')
        roles = tuple(access_context.get('role_codes') or ())
        dept = access_context.get('department_id')
        depts = (str(dept),) if dept else ()
        actor = Actor(
            user_id=subject_id,
            org_id=tenant_id,
            roles=roles,
            department_ids=depts,
            policy_generation=str(access_context.get('policy_generation', 1)),
        )
        agent_id = access_context.get('agent_id')
        agent = (
            AgentIdentity(agent_id=str(agent_id), org_id=tenant_id)
            if agent_id
            else None
        )
        return actor, agent

    def _make_core_acl_checker(self):
        def _check(resource: dict[str, Any], access_context: dict[str, Any]) -> bool:
            doc_id = resource.get('core_doc_id')
            if not doc_id:
                return True
            actor, agent = self._build_core_actor_and_agent(access_context)
            purpose = _purpose_to_core(str(access_context.get('purpose') or 'agent_rag'))
            try:
                doc = self.core_client.store.get_document(doc_id)
                if doc is None or getattr(doc, 'archived', False):
                    return False
                decision = self.core_client.evaluate_policy(
                    actor,
                    doc_id=doc_id,
                    action=PolicyAction.READ_CONTENT,
                    purpose=purpose,
                    agent=agent,
                    policy_context=PolicyContext(),
                )
                return bool(decision.allowed)
            except Exception:
                return False

        return _check

    def _make_core_doc_verifier(self) -> CoreDocLiveVerifier:
        def _verify(envelope: dict[str, Any], access_context: dict[str, Any]) -> bool:
            doc_id = envelope.get('core_doc_id')
            if not doc_id:
                return True
            actor, agent = self._build_core_actor_and_agent(access_context)
            purpose = _purpose_to_core(str(access_context.get('purpose') or 'agent_rag'))
            try:
                doc = self.core_client.store.get_document(doc_id)
                if doc is None or getattr(doc, 'archived', False):
                    return False
                decision = self.core_client.evaluate_policy(
                    actor,
                    doc_id=doc_id,
                    action=PolicyAction.READ_CONTENT,
                    purpose=purpose,
                    agent=agent,
                    policy_context=PolicyContext(),
                )
                return bool(decision.allowed)
            except Exception:
                return False

        return _verify

    # --- Core Outbox & Self-Healing Sync ---

    def attach_core_outbox_handler(self, *, delegate: Any = None) -> SemanticRevocationHandler:
        """Creates an OutboxDispatcher-compatible SemanticRevocationHandler without altering Core locks."""
        return SemanticRevocationHandler(self.sidecar, delegate=delegate, client=self.core_client)

    def reconcile_core_references(self, tenant_id: str, *, batch_size: int = 500) -> ReconciliationReport:
        if self.core_client is None:
            raise RuntimeError('CORE_CLIENT_REQUIRED_FOR_RECONCILIATION')
        reconciler = ReferenceReconciliation(self.sidecar, self.core_client.store)
        return reconciler.reconcile_core_references(tenant_id, batch_size=batch_size)

    # --- 1. submit_intake / execute / Mode C Sink A / CogniWeave ---

    def submit_intake(self, **kwargs: Any) -> ProductionJobRecord:
        return self.ikc.submit_and_queue(**kwargs)

    def execute_production_job(self, **kwargs: Any) -> ProductionExecutionResult:
        return self.ikc.execute_job(**kwargs)

    def ingest_mode_c_sink_a_snapshot(self, **kwargs: Any) -> ProductionExecutionResult:
        return self.ikc.ingest_mode_c_sink_a_snapshot(**kwargs)

    def promote_cogniweave_memory(self, **kwargs: Any) -> ProductionExecutionResult:
        return self.ikc.promote_cogniweave_memory(**kwargs)

    # --- 2. get_production_status ---

    def get_production_status(self, tenant_id: str, job_id: str) -> ProductionJobRecord:
        return self.ikc.jobs.get_job(tenant_id, job_id)

    # --- 3. publish_asset ---

    def publish_asset(
        self,
        *,
        tenant_id: str,
        publication_id: str,
        reviewer_id: str,
        human_confirmed: bool = True,
        reason: str = '',
    ) -> PublicationRecord:
        existing = self.ikc.publications.get(tenant_id, publication_id)
        production_completed = False
        if existing is not None:
            job = self.ikc.jobs.get_job(tenant_id, existing.job_id)
            production_completed = job.production_status == 'completed'
        pub = self.ikc.publications.publish(
            tenant_id=tenant_id,
            publication_id=publication_id,
            approver_id=reviewer_id,
            production_completed=production_completed,
            human_confirmed=human_confirmed,
            reason=reason,
        )
        self.ikc.extracts.confirm_asset_extracts(tenant_id, pub.asset_id)
        return pub

    # --- 4. register_knowledge_resource ---

    def register_knowledge_resource(self, **kwargs: Any) -> dict[str, Any]:
        return self.resources.register_knowledge_resource(**kwargs)

    # --- 5. propagate_resource_revocation ---

    def propagate_resource_revocation(self, **kwargs: Any) -> dict[str, Any]:
        return self.resources.propagate_resource_revocation(**kwargs)

    # --- 6. resolve_business_semantics ---

    def resolve_business_semantics(
        self,
        tenant_id: str,
        query: str,
        *,
        include_candidates: bool = False,
        limit: int = 20,
    ) -> list[SemanticObjectTypeRecord]:
        return self.ontology.resolve_business_semantics(
            tenant_id, query, include_candidates=include_candidates, limit=limit,
        )

    # --- 7. lookup_terminology ---

    def lookup_terminology(
        self,
        tenant_id: str,
        query: str,
        *,
        domain: Optional[str] = None,
        include_unapproved: bool = False,
        purpose: Optional[str] = None,
        limit: int = 20,
    ) -> list[TerminologyEntry]:
        return self.terminology.lookup_terminology(
            tenant_id, query, domain=domain, include_unapproved=include_unapproved, purpose=purpose, limit=limit,
        )

    # --- 8. resolve_metrics_and_rules ---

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
        return self.metrics.resolve_metrics_and_rules(
            tenant_id,
            query,
            kind=kind,
            include_unapproved=include_unapproved,
            semantic_type_id=semantic_type_id,
            limit=limit,
        )

    # --- 9. query_knowledge_associations ---

    def register_relation(self, **kwargs: Any) -> dict[str, Any]:
        return self.graph.register_relation(**kwargs)

    def query_knowledge_associations(
        self,
        *,
        access_context: dict[str, Any],
        seed_resource_id: str,
        relation_types: Sequence[str] = (),
        max_hops: int = 2,
        include_stale: bool = False,
        allowed_trust_tiers: Sequence[str] = (),
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        return self.graph.query_knowledge_associations(
            access_context=access_context,
            seed_resource_id=seed_resource_id,
            relation_types=relation_types,
            max_hops=max_hops,
            include_stale=include_stale,
            allowed_trust_tiers=allowed_trust_tiers,
            now=now,
        )

    # --- 10. discover_knowledge_resources ---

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
        return self.resources.discover_knowledge_resources(
            access_context=access_context,
            query=query,
            semantic_type_ids=semantic_type_ids,
            resource_types=resource_types,
            include_stale=include_stale,
            limit=limit,
            now=now,
        )

    # --- 11 & 12. seal_joint_evidence & verify_joint_evidence ---

    def register_evidence(self, **kwargs: Any) -> dict[str, Any]:
        return self.evidence.register_evidence(**kwargs)

    def seal_joint_evidence(
        self,
        *,
        tenant_id: str,
        evidence_ids: Sequence[str],
        subject_summary: str,
        trace_id: Optional[str] = None,
        pack_id: Optional[str] = None,
    ) -> dict[str, Any]:
        return self.evidence.seal_joint_evidence(
            tenant_id=tenant_id,
            evidence_ids=evidence_ids,
            subject_summary=subject_summary,
            trace_id=trace_id,
            pack_id=pack_id,
        )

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
        return self.evidence.verify_joint_evidence(
            tenant_id=tenant_id,
            pack_id=pack_id,
            access_context=access_context,
            openbot_verifier=openbot_verifier,
            core_doc_verifier=core_doc_verifier,
            now=now,
        )

    # --- Governance, Packs, Training Isolation, Impact & Gaps ---

    def install_domain_pack(self, *, tenant_id: str, pack_key_or_manifest: str | dict[str, Any], installer_id: str) -> dict[str, Any]:
        if isinstance(pack_key_or_manifest, str):
            return self.domain_packs.install_builtin_pack(
                tenant_id=tenant_id, pack_key=pack_key_or_manifest, installer_id=installer_id,
            )
        return self.domain_packs.install_pack(
            tenant_id=tenant_id, manifest=pack_key_or_manifest, installer_id=installer_id,
        )

    def export_openbot_catalog_seed(self, tenant_id: str) -> dict[str, Any]:
        return self.ontology.export_openbot_catalog_seed(tenant_id)

    def export_training_eligible_resources(self, tenant_id: str) -> list[dict[str, Any]]:
        return self.resources.export_training_eligible_resources(tenant_id)

    def analyze_semantic_impact(self, *, tenant_id: str, target_kind: str, target_id: str) -> dict[str, Any]:
        return self.impact.analyze_impact(tenant_id=tenant_id, target_kind=target_kind, target_id=target_id)

    def evaluate_tenant_quality(self, tenant_id: str) -> dict[str, Any]:
        return self.evaluator.evaluate_tenant_quality(tenant_id)

    def record_knowledge_gap(self, **kwargs: Any) -> dict[str, Any]:
        return self.gaps.record_gap(**kwargs)

    def list_knowledge_gaps(self, *, access_context: dict[str, Any], status: Optional[str] = None, limit: int = 100) -> list[dict[str, Any]]:
        return self.gaps.list_gaps_for_governance(access_context=access_context, status=status, limit=limit)
