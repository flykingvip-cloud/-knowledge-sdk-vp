"""Deterministic offline Customer 360 Enterprise Knowledge Infrastructure demo controller.

Powers the standalone Knowledge SDK Workbench EKF views (/ui/ekf/*) using the real
SQLiteSidecarStore and EnterpriseKnowledgeService without modifying Core v6 schema,
frozen /v2/spaces routes, or OpenBot enterprise.html integration.
"""
from __future__ import annotations

import dataclasses
import json
import os
import secrets
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional


def _as_plain(obj: Any) -> Any:
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return obj.to_dict()
    if dataclasses.is_dataclass(obj):
        return dataclasses.asdict(obj)
    return obj

from ..admin_center import (
    AdminPrincipalContext,
    EnterpriseAdminCenterService,
    make_stable_principal_id,
    sign_bridge_tombstone,
)
from ..connectors import (
    CONNECTOR_CONTRACT_VERSION,
    PLATFORM_LABELS,
    CollaborationConnectorService,
    sign_connector_webhook,
)
from ..contracts.models import Actor
from ..exceptions import KnowledgeSDKError, PermissionDeniedError, ValidationError
from ..semantics import EnterpriseKnowledgeService
from ..server.auth import InMemoryReplayStore
from ..storage.sidecar_sqlite import SQLiteSidecarStore

DEMO_TENANT = "demo-org"
DEFAULT_SEED_PACK_ID = "pack_c360_abc_q3"
DEFAULT_SEED_NODE_ID = "c360_customer_abc"


def actor_to_access_context(
    actor_payload: dict[str, Any] | None,
    *,
    view_mode: str = "agent",
    purpose: str = "agent_rag",
) -> dict[str, Any]:
    """Maps a Workbench demo Actor into an EKF access_context while preserving RBAC boundaries."""
    raw = actor_payload or {}
    tenant_id = str(raw.get("org_id") or DEMO_TENANT).strip() or DEMO_TENANT
    user_id = str(raw.get("user_id") or "admin").strip() or "admin"
    org_roles = [str(r).strip() for r in (raw.get("org_roles") or []) if str(r).strip()]
    roles = [str(r).strip() for r in (raw.get("roles") or []) if str(r).strip()]
    dept_ids = [str(d).strip() for d in (raw.get("department_ids") or []) if str(d).strip()]
    clearance = str(raw.get("clearance_level") or "public").strip()

    effective_roles: set[str] = set(org_roles) | set(roles)
    # Map standard workbench demo personas onto realistic enterprise domain roles
    # while intentionally excluding `board_only` so zero-side-channel differential is always testable.
    if user_id == "admin" or "admin" in effective_roles:
        effective_roles.update({"finance", "sales", "engineering", "domain_governance_admin", "security_auditor"})
    elif user_id == "eng-lead" or ("engineering" in dept_ids and clearance == "confidential"):
        effective_roles.update({"finance", "sales", "engineering"})
    elif user_id == "engineer" or any(d.startswith("engineering") for d in dept_ids):
        effective_roles.update({"engineering"})
    elif user_id == "marketer" or "marketing" in dept_ids:
        effective_roles.update({"sales"})

    safe_view = "audit" if view_mode == "audit" else "agent"
    return {
        "tenant_id": tenant_id,
        "subject_id": user_id,
        "actor_type": "human",
        "department_id": dept_ids[0] if dept_ids else None,
        "role_codes": tuple(sorted(effective_roles)),
        "clearance_level": clearance,
        "view_mode": safe_view,
        "purpose": purpose,
    }


def _build_openbot_simulator(mode: str):
    """Builds a live OpenBot verifier callback demonstrating Fail-Closed dual-authority checks."""
    if mode == "unavailable":
        return None
    if mode == "timeout":
        def _timeout(envelope: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
            raise TimeoutError("OpenBot attestation verification RPC timed out")
        return _timeout
    if mode == "tombstone":
        return lambda env, ctx: {
            "valid": False,
            "revoked": True,
            "tombstone": True,
            "status": "tombstoned",
            "reason_code": "UPSTREAM_ACCOUNT_BINDING_REVOKED",
        }
    if mode == "policy_gen_rollback":
        return lambda env, ctx: {
            "valid": True,
            "revoked": False,
            "tombstone": False,
            "policy_generation": int(env.get("source_generation", 1)) + 4,
            "masking_valid": True,
            "freshness_valid": True,
        }
    if mode == "sar_unverified":
        return lambda env, ctx: {
            "valid": True,
            "revoked": False,
            "tombstone": False,
            "sar_verification": "unverified",
            "signature_valid": False,
            "masking_valid": True,
            "freshness_valid": True,
        }
    # Default: active & valid
    return lambda env, ctx: {
        "valid": True,
        "revoked": False,
        "tombstone": False,
        "policy_generation": int(env.get("source_generation", 1)),
        "sar_verification": "verified",
        "signature_valid": True,
        "masking_valid": True,
        "freshness_valid": True,
    }


class EKFWorkbenchController:
    """Thread-safe controller backing standalone Workbench /ui/ekf/* demo endpoints."""

    def __init__(self, core_client: Any, sidecar_db_path: str) -> None:
        self.core_client = core_client
        self.sidecar_db_path = sidecar_db_path
        self._lock = threading.RLock()
        self.sidecar = SQLiteSidecarStore(sidecar_db_path)
        self.svc = EnterpriseKnowledgeService(self.sidecar, core_client=core_client)
        self.connectors = CollaborationConnectorService(self.svc)
        self.admin_center = EnterpriseAdminCenterService(self.sidecar, core_client=core_client, ekf_service=self.svc)
        self._connector_replay = InMemoryReplayStore()
        self._connector_demo_secret = secrets.token_hex(32)
        self._bridge_demo_secret = secrets.token_hex(32)
        self._seed_if_empty()

    def close(self) -> None:
        with self._lock:
            self.sidecar.close()

    def reset_demo(self) -> dict[str, Any]:
        with self._lock:
            self.sidecar.close()
            for suffix in ("", "-wal", "-shm"):
                p = Path(f"{self.sidecar_db_path}{suffix}")
                if p.exists():
                    try:
                        p.unlink()
                    except OSError:
                        pass
            self.sidecar = SQLiteSidecarStore(self.sidecar_db_path)
            self.svc = EnterpriseKnowledgeService(self.sidecar, core_client=self.core_client)
            self.connectors = CollaborationConnectorService(self.svc)
            self.admin_center = EnterpriseAdminCenterService(self.sidecar, core_client=self.core_client, ekf_service=self.svc)
            self._connector_replay = InMemoryReplayStore()
            self._connector_demo_secret = secrets.token_hex(32)
            self._bridge_demo_secret = secrets.token_hex(32)
            self._seed_if_empty()
            return {"reset": True, "tenant_id": DEMO_TENANT}

    def _seed_if_empty(self) -> None:
        self.admin_center.seed_demo_if_empty(DEMO_TENANT)
        if self.sidecar.list_records("resources", DEMO_TENANT, limit=1):
            return
        tenant = DEMO_TENANT
        now = datetime.now(timezone.utc)

        # 1. Install Built-in Core Semantic Pack + Customer 360 Domain Pack
        self.svc.install_domain_pack(tenant_id=tenant, pack_key_or_manifest="customer360", installer_id="admin")

        # 2. Terminology mappings (one approved, one candidate awaiting review)
        approved_map = self.svc.terminology.propose_mapping(
            tenant_id=tenant,
            source_system_id="erp_sap",
            source_label="ERP.KUNNR_CUST_NAME",
            target_term_id="term.c360.collection_rate",
            target_semantic_type_id="sem.c360.customer",
            proposed_by="admin",
            confidence=0.96,
        )
        self.svc.terminology.transition_mapping_state(
            tenant_id=tenant,
            mapping_id=approved_map.mapping_id,
            new_state="approved",
            reviewer_id="admin",
        )
        self.svc.terminology.propose_mapping(
            tenant_id=tenant,
            source_system_id="erp_sap",
            source_label="ERP.Z_AR_OVERDUE_RATIO",
            target_term_id="term.c360.ar_overdue",
            target_semantic_type_id="sem.c360.sales_order",
            proposed_by="ikc_semantic_extractor",
            confidence=0.84,
        )

        # Add a draft candidate metric to prove Agent resolution ignores unapproved candidates
        self.svc.metrics.register_definition(
            tenant_id=tenant,
            definition_id="metric.c360.draft_overdue_risk",
            kind="metric",
            name="Draft Overdue Risk Index (Candidate)",
            formula_ast={
                "op": "div",
                "args": [
                    {"op": "field", "ref": "sem.c360.sales_order.overdue_amount"},
                    {"op": "field", "ref": "sem.c360.sales_order.order_amount"},
                ],
            },
            owner_id="analyst",
            bound_semantic_type_ids=("sem.c360.customer", "sem.c360.sales_order"),
            lifecycle_status="candidate",
            description="Candidate risk ratio awaiting finance governance sign-off.",
        )

        # 3. IKC Production Jobs: Completed Doc + Binary Dedup (separate ACLs) + CAD + DLQ + Pending CogniWeave
        policy_bytes = b"# ABC Customer Credit Policy\nStandard payment term: Net 45 days. Overdue > 30 days triggers credit hold.\n"
        j_doc = self.svc.submit_intake(
            tenant_id=tenant,
            idempotency_key="demo_ikc_doc_1",
            pipeline_kind="document",
            source_system_id="sharepoint",
            external_id="sp_abc_credit_policy_2026",
        )
        res_doc = self.svc.execute_production_job(
            tenant_id=tenant,
            job_id=j_doc.job_id,
            raw_bytes=policy_bytes,
            source_system_id="sharepoint",
            external_id="sp_abc_credit_policy_2026",
            access_policy_ref="role:finance",
            owner_id="admin",
            whole_document_atomic_publication=True,
        )
        self.svc.publish_asset(
            tenant_id=tenant,
            publication_id=res_doc.publication.publication_id,
            reviewer_id="admin",
            human_confirmed=True,
            reason="Verified finance policy baseline",
        )

        # Exact binary duplicate from Feishu Drive preserving distinct ACL (role:sales)
        j_dup = self.svc.submit_intake(
            tenant_id=tenant,
            idempotency_key="demo_ikc_doc_dup_2",
            pipeline_kind="document",
            source_system_id="feishu_drive",
            external_id="fs_abc_credit_policy_copy",
        )
        self.svc.execute_production_job(
            tenant_id=tenant,
            job_id=j_dup.job_id,
            raw_bytes=policy_bytes,
            source_system_id="feishu_drive",
            external_id="fs_abc_credit_policy_copy",
            access_policy_ref="role:sales",
            owner_id="marketer",
        )

        # Multimodal CAD Engineering Drawing preserving native layer/sheet/entity anchors
        cad_payload = json.dumps({
            "drawing_no": "DWG-ABC-2026-009",
            "sheet": "A1-PRODUCTION-LINE",
            "layers": [
                {"name": "HVAC_DUCT", "entity_id": "ENT_44", "text": "Main exhaust valve tolerance 0.5mm"},
                {"name": "SAFETY_SPEC", "entity_id": "ENT_91", "text": "ISO-9001 pressure interlock certification"},
            ],
        }).encode("utf-8")
        j_cad = self.svc.submit_intake(
            tenant_id=tenant,
            idempotency_key="demo_ikc_cad_1",
            pipeline_kind="multimodal_engineering",
            source_system_id="plm_windchill",
            external_id="dwg_abc_009",
            media_type="application/vnd.ekf.cad+json",
        )
        self.svc.execute_production_job(
            tenant_id=tenant,
            job_id=j_cad.job_id,
            raw_bytes=cad_payload,
            source_system_id="plm_windchill",
            external_id="dwg_abc_009",
            access_policy_ref="role:engineering",
            owner_id="eng-lead",
            media_type="application/vnd.ekf.cad+json",
        )

        # Mode C Sink A Snapshot ingestion
        self.svc.ingest_mode_c_sink_a_snapshot(
            tenant_id=tenant,
            idempotency_key="demo_sink_a_abc_01",
            manifest={
                "manifest_id": "man_erp_abc_2026q3",
                "tenant_id": tenant,
                "projection_id": "proj_erp_abc_01",
                "projection_key": "erp.customer.summary",
                "object_id": "CUST-ABC-001",
                "semantic_type_id": "sem.c360.customer",
                "sink_mode": "sink_a_sdk_ikc",
                "source_system_id": "erp_sap",
                "source_actions": ["erp.customer.read"],
                "publication": "complete",
                "sar_verification": "verified",
                "masking_receipt": "mask_rcpt_erp_abc_991",
                "policy_generation": 3,
                "account_binding_ref": "acct_bind_erp_abc",
                "generated_at": now.isoformat(),
                "tombstone": False,
            },
            masked_payload={
                "customer_code": "CUST-ABC-001",
                "customer_name": "ABC Manufacturing Ltd",
                "tier": "Strategic-A",
                "credit_term": "Net 45",
            },
            owner_id="svc_erp_sync",
            access_policy_ref="role:sales,finance",
        )

        # Pending CogniWeave Memory Promotion (NEVER auto-publishes without human confirmation!)
        self.svc.promote_cogniweave_memory(
            tenant_id=tenant,
            idempotency_key="demo_cw_mem_abc_01",
            memory_id="cw_mem_abc_grace_15d",
            sanitized_text="Customer CFO verbally agreed to clear Q3 invoice batch #2 within 15 days after acceptance sign-off.",
            owner_id="marketer",
            access_policy_ref="role:sales,finance",
            ownership_verified=True,
        )

        # Dead-Letter Queue job (corrupt archive) demonstrating safe error code
        j_dlq = self.svc.submit_intake(
            tenant_id=tenant,
            idempotency_key="demo_ikc_dlq_1",
            pipeline_kind="document",
            source_system_id="legacy_dms",
            external_id="legacy_scan_corrupt_404.pdf",
            max_attempts=1,
        )
        try:
            self.svc.execute_production_job(
                tenant_id=tenant,
                job_id=j_dlq.job_id,
                raw_bytes=b"corrupted-binary-stream",
                source_system_id="legacy_dms",
                external_id="legacy_scan_corrupt_404.pdf",
                access_policy_ref="role:finance",
                owner_id="admin",
                inject_failure_at="parsing",
            )
        except RuntimeError:
            pass

        # 4. Unified 14-Type Resource Registry (Customer 360: ABC Manufacturing Ltd)
        # Try linking c360_contract_abc to an existing Core document if available
        core_doc_id = None
        try:
            admin_actor = Actor(
                "admin",
                tenant,
                org_roles=("admin", "analyst"),
                department_ids=("engineering",),
                managed_department_ids=("engineering",),
                clearance_level="restricted",
            )
            core_docs = self.core_client.list_documents(admin_actor)
            public_doc = next((d for d in core_docs if d.title == "Welcome handbook"), None)
            if public_doc is not None:
                core_doc_id = public_doc.doc_id
            elif core_docs:
                core_doc_id = core_docs[-1].doc_id
        except Exception:
            core_doc_id = None

        self.svc.register_knowledge_resource(
            tenant_id=tenant,
            resource_id="c360_customer_abc",
            resource_type="enterprise_object_materialized",
            resource_origin="openbot_mode_c_sink_a",
            authority_owner="shared_contract",
            access_policy_ref="role:sales,finance",
            freshness_descriptor={
                "freshness_model": "snapshot_ttl",
                "freshness_status": "fresh",
                "observed_at": (now - timedelta(minutes=8)).isoformat(),
                "freshness_sla_minutes": 60,
            },
            title="ABC Manufacturing Ltd · ERP Customer Profile (Sink A)",
            semantic_type_id="sem.c360.customer",
            source_system_id="erp_sap",
            projection_id="proj_erp_abc_01",
            materialization_sink="sink_a_sdk_ikc",
            account_binding_ref="acct_bind_erp_abc",
            policy_generation=3,
            usage_purposes=("agent_rag", "enterprise_search"),
            search_excerpt="ABC Manufacturing Ltd CUST-ABC-001 Strategic Tier-A Customer Net 45 credit terms",
        )

        self.svc.register_knowledge_resource(
            tenant_id=tenant,
            resource_id="c360_contract_abc",
            resource_type="document_asset",
            resource_origin="knowledge_sdk_document",
            authority_owner="knowledge_sdk",
            access_policy_ref="role:sales,finance",
            freshness_descriptor={
                "freshness_model": "versioned_effective",
                "freshness_status": "fresh",
                "valid_from": (now - timedelta(days=90)).isoformat(),
                "valid_until": (now + timedelta(days=275)).isoformat(),
            },
            title="ABC 2026 Framework Supply & Payment Contract",
            semantic_type_id="sem.c360.contract",
            source_system_id="knowledge_sdk",
            core_doc_id=core_doc_id,
            source_version="1",
            usage_purposes=("agent_rag", "enterprise_search", "model_training"),
            training_approval_ref="LEGAL-TRAIN-2026-01",
            search_excerpt="ABC Manufacturing framework contract Net 45 payment milestone late penalty clause",
        )

        self.svc.register_knowledge_resource(
            tenant_id=tenant,
            resource_id="c360_ar_ledger_abc",
            resource_type="materialized_pointer",
            resource_origin="openbot_mode_c_sink_b",
            authority_owner="openbot",
            access_policy_ref="role:finance",
            freshness_descriptor={
                "freshness_model": "realtime_required",
                "freshness_status": "realtime_required",
            },
            title="ERP Live AR & Overdue Invoices Pointer (Mode C Sink B)",
            semantic_type_id="sem.c360.sales_order",
            source_system_id="erp_sap",
            projection_id="proj_erp_abc_01",
            materialization_sink="sink_b_openbot_pointer",
            account_binding_ref="acct_bind_erp_abc",
            policy_generation=3,
            capability_ref={
                "capability_id": "cap.erp.ar_ledger.read",
                "mode": "C",
                "query_kind": "snapshot_read",
                "credential_handle": "deleg:erp_sap:finance_readonly",
            },
            search_excerpt="SHOULD_NOT_BE_INDEXED_RAW_FINANCE_LEDGER",
        )

        self.svc.register_knowledge_resource(
            tenant_id=tenant,
            resource_id="c360_crm_opp_abc",
            resource_type="enterprise_object_virtual",
            resource_origin="openbot_mode_b_live",
            authority_owner="openbot",
            access_policy_ref="role:sales,finance",
            freshness_descriptor={
                "freshness_model": "realtime_required",
                "freshness_status": "realtime_required",
            },
            title="CRM Phase-2 Plant Expansion Opportunity (OPP-2026-88)",
            semantic_type_id="sem.c360.opportunity",
            source_system_id="crm_salesforce",
            capability_ref={
                "capability_id": "cap.crm.opportunity.live",
                "mode": "B",
                "query_kind": "structured_select",
                "credential_handle": "deleg:crm:sales_team",
            },
            search_excerpt="ABC Manufacturing CRM Opportunity Phase-2 Expansion Q4 Pipeline",
        )

        self.svc.register_knowledge_resource(
            tenant_id=tenant,
            resource_id="c360_meeting_abc",
            resource_type="collaboration_asset",
            resource_origin="knowledge_sdk_ikc",
            authority_owner="knowledge_sdk",
            access_policy_ref="role:sales,finance",
            freshness_descriptor={
                "freshness_model": "collaborative_evolving",
                "freshness_status": "fresh",
                "confirmation_state": "confirmed",
            },
            title="Q3 Receivables Review Meeting Decision (Confirmed)",
            semantic_type_id="sem.enterprise.meeting_decision",
            source_system_id="feishu_meetings",
            human_confirmed=True,
            lifecycle_status="active",
            search_excerpt="ABC customer commitment milestone Q3 receivables collection schedule confirmed",
        )

        self.svc.register_knowledge_resource(
            tenant_id=tenant,
            resource_id="c360_tier3_risk_abc",
            resource_type="knowledge_derived_asset",
            resource_origin="openbot_knowledge_derived",
            authority_owner="shared_contract",
            access_policy_ref="role:finance",
            freshness_descriptor={
                "freshness_model": "period_metric",
                "freshness_status": "fresh",
                "period_key": "2026-Q3",
            },
            title="ABC Collection Risk Assessment Brief (Tier 3 Derived)",
            semantic_type_id="sem.c360.customer",
            source_system_id="openbot_agent",
            upstream_resource_ids=("c360_customer_abc", "c360_ar_ledger_abc"),
            human_confirmed=True,
            lifecycle_status="active",
            search_excerpt="ABC Manufacturing Q3 collection risk brief medium watch tier derived",
        )

        # Pending Tier 3 derived asset waiting for Human Publication Gate
        self.svc.register_knowledge_resource(
            tenant_id=tenant,
            resource_id="c360_tier3_pending_renewal",
            resource_type="knowledge_derived_asset",
            resource_origin="openbot_knowledge_derived",
            authority_owner="shared_contract",
            access_policy_ref="role:sales,finance",
            freshness_descriptor={
                "freshness_model": "collaborative_evolving",
                "freshness_status": "unconfirmed",
                "confirmation_state": "unconfirmed",
            },
            title="AI Draft: 2027 Renewal Pricing & Credit Limit Proposal",
            semantic_type_id="sem.c360.contract",
            source_system_id="openbot_agent",
            upstream_resource_ids=("c360_customer_abc", "c360_contract_abc"),
            human_confirmed=False,
            lifecycle_status="active",  # SDK forces this to pending_review!
            search_excerpt="ABC Manufacturing 2027 renewal pricing draft pending human confirmation",
        )

        # Strictly unauthorized resource for Zero-Side-Channel Agent vs Audit differential demo
        self.svc.register_knowledge_resource(
            tenant_id=tenant,
            resource_id="c360_board_ma_secret",
            resource_type="document_asset",
            resource_origin="knowledge_sdk_document",
            authority_owner="knowledge_sdk",
            access_policy_ref="role:board_only",
            freshness_descriptor={
                "freshness_model": "versioned_effective",
                "freshness_status": "fresh",
            },
            title="Board Restricted: Project Phoenix Acquisition Valuation (ABC)",
            semantic_type_id="sem.c360.contract",
            source_system_id="knowledge_sdk",
            search_excerpt="Project Phoenix ABC Acquisition Valuation Confidential Board Only",
        )

        # Public engineering guideline so even Visitor sees a clean baseline resource
        self.svc.register_knowledge_resource(
            tenant_id=tenant,
            resource_id="c360_public_onboarding",
            resource_type="document_asset",
            resource_origin="knowledge_sdk_document",
            authority_owner="knowledge_sdk",
            access_policy_ref="policy:open",
            freshness_descriptor={
                "freshness_model": "versioned_effective",
                "freshness_status": "fresh",
            },
            title="Enterprise Customer Governance & Compliance Playbook",
            semantic_type_id="sem.c360.contract",
            source_system_id="knowledge_sdk",
            search_excerpt="Enterprise Customer Governance Compliance Playbook ABC public guideline",
        )

        # 5. Cross-Source Knowledge Graph Relations (dual node + edge ACL)
        relations = [
            ("c360_customer_abc", "c360_contract_abc", "HAS_CONTRACT", "source_fact", "knowledge_sdk", "ev_c360_contract", "role:sales,finance"),
            ("c360_customer_abc", "c360_ar_ledger_abc", "PLACED", "verified_business_fact", "erp_sap", "ev_c360_erp_live", "role:finance"),
            ("c360_customer_abc", "c360_crm_opp_abc", "HAS_OPPORTUNITY", "verified_business_fact", "crm_salesforce", "ev_c360_erp_snap", "role:sales,finance"),
            ("c360_customer_abc", "c360_meeting_abc", "DISCUSSED_IN", "source_fact", "feishu_meetings", "ev_c360_meeting", "role:sales,finance"),
            ("c360_customer_abc", "c360_tier3_risk_abc", "DERIVED_FROM", "inferred_fact", "openbot_agent", "ev_c360_calc_rate", "role:finance"),
            ("c360_customer_abc", "c360_board_ma_secret", "ASSOCIATED_WITH", "verified_business_fact", "knowledge_sdk", "ev_board_restricted", "role:board_only"),
        ]
        for src, dst, rtype, tier, sys_id, ev_ref, acl_ref in relations:
            self.svc.register_relation(
                tenant_id=tenant,
                from_resource_id=src,
                to_resource_id=dst,
                relation_type=rtype,
                trust_tier=tier,
                source_system_id=sys_id,
                evidence_ref=ev_ref,
                access_policy_ref=acl_ref,
            )

        # 6. Dual-Authority 8-Type EvidenceEnvelopes & Sealed JointEvidencePack
        ev_doc = self.svc.register_evidence(
            tenant_id=tenant,
            evidence_id="ev_c360_contract",
            evidence_type="document_excerpt",
            provenance_kind="sdk_document_store",
            issuer="knowledge_sdk",
            attestation_id="att_sdk_contract_abc_v1",
            permission_context_ref="role:sales,finance",
            source_record_ref="c360_contract_abc",
            core_doc_id=core_doc_id,
            kb_uri=f"kb://{tenant}/sp_public/{core_doc_id or 'doc_abc_contract'}#v1",
            source_generation=1,
            ttl_minutes=24 * 60,
        )
        ev_snap = self.svc.register_evidence(
            tenant_id=tenant,
            evidence_id="ev_c360_erp_snap",
            evidence_type="materialized_snapshot",
            provenance_kind="openbot_mode_c_sink_a",
            issuer="openbot",
            attestation_id="att_ob_sink_a_abc_991",
            permission_context_ref="role:sales,finance",
            source_record_ref="c360_customer_abc",
            source_generation=3,
            verification_endpoint="openbot://evidence/verify/att_ob_sink_a_abc_991",
            masking_receipt="mask_rcpt_erp_abc_991",
            ttl_minutes=24 * 60,
        )
        ev_live = self.svc.register_evidence(
            tenant_id=tenant,
            evidence_id="ev_c360_erp_live",
            evidence_type="live_data_query",
            provenance_kind="openbot_live_query",
            issuer="openbot",
            attestation_id="att_ob_live_ar_abc_2026q3",
            permission_context_ref="role:finance",
            source_record_ref="c360_ar_ledger_abc",
            source_generation=3,
            verification_endpoint="openbot://evidence/verify/att_ob_live_ar_abc_2026q3",
            masking_receipt="mask_rcpt_erp_ar_live_088",
            ttl_minutes=24 * 60,
        )
        ev_calc = self.svc.register_evidence(
            tenant_id=tenant,
            evidence_id="ev_c360_calc_rate",
            evidence_type="deterministic_calculation",
            provenance_kind="sdk_metric_contract",
            issuer="knowledge_sdk",
            attestation_id="att_sdk_calc_c360_q3",
            permission_context_ref="role:finance",
            source_generation=3,
            ttl_minutes=24 * 60,
            calculation_summary={
                "result_ref": "calc_res_abc_q3_collection",
                "masked_value_summary": "91.x% (Tier-A Band)",
                "result_sha256": "6b86b273ff34fce19d6b804eff5a3f5747ada4eaa22f1d49c01e52ddb7875b4b",
                "unit": "ratio",
                "classification": "confidential",
                "metric_ref": "metric.c360.collection_rate",
                "formula_version": 1,
                "input_evidence_ids": [ev_live["evidence_id"], ev_snap["evidence_id"]],
            },
        )
        ev_meet = self.svc.register_evidence(
            tenant_id=tenant,
            evidence_id="ev_c360_meeting",
            evidence_type="meeting_decision",
            provenance_kind="human_curated",
            issuer="knowledge_sdk",
            attestation_id="att_sdk_meeting_abc_q3",
            permission_context_ref="role:sales,finance",
            source_record_ref="c360_meeting_abc",
            source_generation=1,
            ttl_minutes=24 * 60,
        )

        self.svc.seal_joint_evidence(
            tenant_id=tenant,
            pack_id=DEFAULT_SEED_PACK_ID,
            evidence_ids=[
                ev_doc["evidence_id"],
                ev_snap["evidence_id"],
                ev_live["evidence_id"],
                ev_calc["evidence_id"],
                ev_meet["evidence_id"],
            ],
            subject_summary="ABC Manufacturing Ltd · 2026 Q3 Collection & Receivables Joint Evidence Pack",
            trace_id="tr_c360_abc_q3_001",
        )

        # 7. Governance-only Knowledge Gaps
        self.svc.record_knowledge_gap(
            tenant_id=tenant,
            category="missing_knowledge",
            topic_summary="Missing 2026 Q4 overseas export credit insurance guidelines for Tier-A manufacturing accounts.",
            domain="finance",
            related_semantic_type_id="sem.c360.contract",
            request_trace_id="tr_gap_c360_001",
        )
        self.svc.record_knowledge_gap(
            tenant_id=tenant,
            category="ambiguous_terminology",
            topic_summary="Legacy ERP customer grading matrix (v2024) conflicts with updated Customer 360 credit_tier enum.",
            domain="customer360",
            related_semantic_type_id="sem.c360.customer",
            request_trace_id="tr_gap_c360_002",
        )

    # ------------------------------------------------------------------
    # Overview: Live Cross-Module Product Summary (View 01 Value Strip)
    # ------------------------------------------------------------------

    def get_overview_summary(self, actor_payload: dict[str, Any] | None) -> dict[str, Any]:
        with self._lock:
            ctx = actor_to_access_context(actor_payload, view_mode="agent")
            tenant = ctx["tenant_id"]
            packs = self.sidecar.list_records("domain_packs", tenant, limit=50)
            types = self.sidecar.list_records("ontology_types", tenant, limit=100)
            metrics = self.sidecar.list_records("metrics_rules", tenant, limit=100)
            disc = self.svc.discover_knowledge_resources(
                access_context=ctx,
                query="",
                include_stale=True,
                limit=50,
            )
            graph = self.svc.query_knowledge_associations(
                access_context=ctx,
                seed_resource_id=DEFAULT_SEED_NODE_ID,
                max_hops=2,
                include_stale=True,
            )
            pubs = self.sidecar.list_records("publications", tenant, limit=50)
            all_res = self.sidecar.list_records("resources", tenant, limit=100)
            pending_pubs = [p for p in pubs if p.get("state") in ("pending_review", "unpublished")]
            pending_res = [r for r in all_res if r.get("lifecycle_status") == "pending_review" and not r.get("tombstone")]
            quality = self.svc.evaluate_tenant_quality(tenant)
            joint_packs = self.sidecar.list_records("joint_packs", tenant, limit=10)
            ev_count = len((joint_packs[0].get("evidence_ids") or [])) if joint_packs else 0
            return {
                "tenant_id": tenant,
                "subject_id": ctx["subject_id"],
                "role_codes": list(ctx["role_codes"]),
                "domain_packs_count": len(packs),
                "object_types_count": len(types),
                "metrics_count": len(metrics),
                "authorized_resources_count": len(disc.get("items") or []),
                "graph_nodes_count": len(graph.get("nodes") or []),
                "graph_edges_count": len(graph.get("edges") or []),
                "pending_gate_count": len(pending_pubs) + len(pending_res),
                "joint_pack_evidence_count": ev_count,
                "quality_overall_passed": bool(quality.get("overall_passed")),
            }

    def sync_core_document(
        self,
        actor_payload: dict[str, Any] | None,
        *,
        doc_id: str,
        title: str,
        access_level: str = "org_public",
        version: int = 1,
        excerpt: str = "",
    ) -> dict[str, Any]:
        """Connects Core document ingestion (View 02) live into IKC (07) and Unified Resources (06)."""
        with self._lock:
            ctx = actor_to_access_context(actor_payload)
            tenant = ctx["tenant_id"]
            clean_doc_id = str(doc_id or "").strip()
            clean_title = str(title or "").strip() or f"Document {clean_doc_id[:8]}"
            if not clean_doc_id:
                raise ValidationError("CORE_DOC_ID_REQUIRED")

            acl_map = {
                "org_public": "policy:open",
                "department": "role:engineering",
                "role_clearance": "role:finance",
                "personal_only": f"owner:{ctx['subject_id']}",
            }
            policy_ref = acl_map.get(str(access_level or "org_public"), "policy:open")
            res_id = f"core_doc_{clean_doc_id[:16]}"
            now = datetime.now(timezone.utc)

            # Register into IKC pipeline as a verified document production job
            body_text = (excerpt or clean_title).encode("utf-8")
            idem = f"core_sync_{clean_doc_id[:12]}_v{version}"
            job = self.svc.submit_intake(
                tenant_id=tenant,
                idempotency_key=idem,
                pipeline_kind="document",
                source_system_id="knowledge_sdk",
                external_id=clean_doc_id,
            )
            prod = self.svc.execute_production_job(
                tenant_id=tenant,
                job_id=job.job_id,
                raw_bytes=body_text,
                source_system_id="knowledge_sdk",
                external_id=clean_doc_id,
                access_policy_ref=policy_ref,
                owner_id=ctx["subject_id"],
                whole_document_atomic_publication=True,
            )
            self.svc.publish_asset(
                tenant_id=tenant,
                publication_id=prod.publication.publication_id,
                reviewer_id=ctx["subject_id"],
                human_confirmed=True,
                reason="Auto-synced from Core Knowledge SDK document upload",
            )

            resource = self.svc.register_knowledge_resource(
                tenant_id=tenant,
                resource_id=res_id,
                resource_type="document_asset",
                resource_origin="knowledge_sdk_document",
                authority_owner="knowledge_sdk",
                access_policy_ref=policy_ref,
                freshness_descriptor={
                    "freshness_model": "versioned_effective",
                    "freshness_status": "fresh",
                    "valid_from": now.isoformat(),
                },
                title=clean_title,
                semantic_type_id="sem.c360.contract" if "abc" in f"{clean_title} {excerpt}".lower() else "sem.enterprise.policy",
                source_system_id="knowledge_sdk",
                core_doc_id=clean_doc_id,
                source_version=str(version),
                usage_purposes=("agent_rag", "enterprise_search"),
                search_excerpt=f"{clean_title} {excerpt[:240]}".strip(),
            )
            # Also sync into M1 Enterprise Admin Center unified KnowledgeAsset table (shared asset_id & version)
            admin_prn = self.actor_to_admin_principal(actor_payload)
            target_admin_space = "spc_enterprise_sop" if access_level == "org_public" else "spc_team_customer360"
            self.admin_center.sync_employee_upload_to_asset(
                admin_prn,
                core_doc_id=clean_doc_id,
                space_id=target_admin_space,
                title=clean_title,
                content=excerpt or clean_title,
                version=int(version),
            )
            if "abc" in f"{clean_title} {excerpt}".lower():
                try:
                    self.svc.register_relation(
                        tenant_id=tenant,
                        from_resource_id=DEFAULT_SEED_NODE_ID,
                        to_resource_id=res_id,
                        relation_type="HAS_CONTRACT",
                        trust_tier="source_fact",
                        source_system_id="knowledge_sdk",
                        evidence_ref="ev_c360_contract",
                        access_policy_ref=policy_ref,
                    )
                except KnowledgeSDKError:
                    pass
            return {
                "synced": True,
                "resource_id": res_id,
                "core_doc_id": clean_doc_id,
                "job_id": job.job_id,
                "resource": resource,
            }

    # ------------------------------------------------------------------
    # View 05: Enterprise Semantic Layer & Domain Packs
    # ------------------------------------------------------------------

    def get_semantics_view(self, actor_payload: dict[str, Any] | None) -> dict[str, Any]:
        with self._lock:
            ctx = actor_to_access_context(actor_payload)
            tenant = ctx["tenant_id"]
            types = self.sidecar.list_records("ontology_types", tenant, limit=100)
            terms = self.sidecar.list_records("terminology", tenant, limit=100)
            mappings = self.sidecar.list_records("semantic_mappings", tenant, limit=100)
            metrics = self.sidecar.list_records("metrics_rules", tenant, limit=100)
            packs = self.sidecar.list_records("domain_packs", tenant, limit=50)
            catalog_seed = self.svc.export_openbot_catalog_seed(tenant)
            return {
                "tenant_id": tenant,
                "object_types": types,
                "terminology": terms,
                "mappings": mappings,
                "metrics_rules": metrics,
                "domain_packs": packs,
                "openbot_catalog_seed": catalog_seed,
            }

    def transition_mapping(self, actor_payload: dict[str, Any] | None, mapping_id: str, new_state: str) -> dict[str, Any]:
        with self._lock:
            ctx = actor_to_access_context(actor_payload)
            if "domain_governance_admin" not in ctx["role_codes"] and "admin" not in ctx["role_codes"]:
                raise PermissionDeniedError("GOVERNANCE_ADMIN_REQUIRED_FOR_MAPPING_APPROVAL")
            updated = self.svc.terminology.transition_mapping_state(
                tenant_id=ctx["tenant_id"],
                mapping_id=mapping_id,
                new_state=new_state,
                reviewer_id=ctx["subject_id"],
            )
            return _as_plain(updated)

    def domain_pack_action(self, actor_payload: dict[str, Any] | None, action: str, pack_id: str) -> dict[str, Any]:
        with self._lock:
            ctx = actor_to_access_context(actor_payload)
            if "domain_governance_admin" not in ctx["role_codes"] and "admin" not in ctx["role_codes"]:
                raise PermissionDeniedError("GOVERNANCE_ADMIN_REQUIRED_FOR_PACK_MUTATION")
            tenant = ctx["tenant_id"]
            if action == "upgrade_core":
                upgraded_manifest = {
                    "pack_id": "pack.core.semantic.v1",
                    "name": "Core Semantic Pack",
                    "version": "1.1.0",
                    "requires": [],
                    "object_types": [
                        {
                            "semantic_type_id": "sem.enterprise.organization",
                            "name": "Organization",
                            "properties": [
                                {"key": "org_code", "value_type": "string", "required": True, "sensitivity": "internal"},
                                {"key": "legal_name", "value_type": "string", "required": True, "sensitivity": "internal"},
                                {"key": "credit_tier", "value_type": "enum", "required": False, "sensitivity": "confidential"},
                                {"key": "region_code", "value_type": "string", "required": False, "sensitivity": "internal"},
                            ],
                        }
                    ],
                }
                return self.svc.install_domain_pack(
                    tenant_id=tenant,
                    pack_key_or_manifest=upgraded_manifest,
                    installer_id=ctx["subject_id"],
                )
            if action == "rollback":
                return self.svc.domain_packs.rollback_pack(
                    tenant_id=tenant,
                    pack_id=pack_id,
                    operator_id=ctx["subject_id"],
                )
            if action == "impact":
                return self.svc.analyze_semantic_impact(
                    tenant_id=tenant,
                    target_kind="semantic_type",
                    target_id=pack_id,
                )
            raise ValidationError(f"UNSUPPORTED_PACK_ACTION:{action}")

    # ------------------------------------------------------------------
    # View 06: Unified Resource Registry, Graph & Revocation Cascade
    # ------------------------------------------------------------------

    def discover_and_graph(
        self,
        actor_payload: dict[str, Any] | None,
        *,
        query: str = "ABC",
        view_mode: str = "agent",
        seed_resource_id: str = DEFAULT_SEED_NODE_ID,
        max_hops: int = 2,
    ) -> dict[str, Any]:
        with self._lock:
            ctx = actor_to_access_context(actor_payload, view_mode=view_mode)
            disc = self.svc.discover_knowledge_resources(
                access_context=ctx,
                query=query.strip() or "ABC",
                include_stale=True,
                limit=30,
            )
            graph = self.svc.query_knowledge_associations(
                access_context=ctx,
                seed_resource_id=seed_resource_id or DEFAULT_SEED_NODE_ID,
                max_hops=max(1, min(3, int(max_hops))),
                include_stale=True,
            )
            return {
                "view_mode": ctx["view_mode"],
                "subject_id": ctx["subject_id"],
                "role_codes": list(ctx["role_codes"]),
                "discovery": disc,
                "graph": graph,
            }

    def trigger_revocation_cascade(
        self,
        actor_payload: dict[str, Any] | None,
        *,
        account_binding_ref: str = "acct_bind_erp_abc",
        reason: str = "OPENBOT_ACCOUNT_BINDING_REVOKED",
    ) -> dict[str, Any]:
        with self._lock:
            ctx = actor_to_access_context(actor_payload)
            if "domain_governance_admin" not in ctx["role_codes"] and "admin" not in ctx["role_codes"]:
                raise PermissionDeniedError("GOVERNANCE_ADMIN_REQUIRED_FOR_REVOCATION")
            return self.svc.propagate_resource_revocation(
                tenant_id=ctx["tenant_id"],
                account_binding_ref=account_binding_ref,
                reason=reason,
                tombstone=True,
            )

    # ------------------------------------------------------------------
    # View 07: IKC Production Pipeline & Human Publication Gate
    # ------------------------------------------------------------------

    def get_ikc_view(self, actor_payload: dict[str, Any] | None) -> dict[str, Any]:
        with self._lock:
            ctx = actor_to_access_context(actor_payload)
            tenant = ctx["tenant_id"]
            jobs = self.sidecar.list_records("ikc_jobs", tenant, limit=50)
            pubs = self.sidecar.list_records("publications", tenant, limit=50)
            dedups = self.sidecar.list_records("dedup_links", tenant, limit=50)
            extracts = self.sidecar.list_records("structured_extracts", tenant, limit=50)
            sources = self.sidecar.list_records("source_records", tenant, limit=100)
            all_res = self.sidecar.list_records("resources", tenant, limit=100)
            pending_resources = [
                r for r in all_res
                if r.get("lifecycle_status") == "pending_review" and not r.get("tombstone")
            ]

            jobs_by_id = {j.get("job_id"): j for j in jobs}
            extracts_by_asset: dict[str, list[dict[str, Any]]] = {}
            for ex in extracts:
                aid = ex.get("asset_id")
                if aid:
                    extracts_by_asset.setdefault(aid, []).append(ex)
            sources_by_job = {s.get("job_id"): s for s in sources if s.get("job_id")}
            sources_by_asset = {s.get("asset_id"): s for s in sources if s.get("asset_id")}

            enriched_pubs: list[dict[str, Any]] = []
            for pub in pubs:
                job = jobs_by_id.get(pub.get("job_id") or "") or {}
                src = sources_by_job.get(pub.get("job_id") or "") or sources_by_asset.get(pub.get("asset_id") or "") or {}
                asset_extracts = extracts_by_asset.get(pub.get("asset_id") or "", [])
                first_text = str(asset_extracts[0].get("text") or "") if asset_extracts else ""
                pipeline_kind = str(job.get("pipeline_kind") or "document")
                idem_key = str(job.get("idempotency_key") or pub.get("asset_id") or "")
                source_sys = str(src.get("source_system_id") or "")
                ext_id = str(src.get("external_id") or idem_key)
                acl_ref = str(src.get("access_policy_ref") or "role:sales,finance")

                connector_meta = pub.get("connector_meta") if isinstance(pub.get("connector_meta"), dict) else None
                if connector_meta and connector_meta.get("title"):
                    plat_key = str(connector_meta.get("platform") or "")
                    plat_zh, plat_en = PLATFORM_LABELS.get(plat_key, (plat_key, plat_key))
                    title_cn = str(connector_meta["title"])
                    title_en = f"{plat_en} · {ext_id}"
                elif "cw_mem" in idem_key or "collab" in idem_key or pipeline_kind == "collaboration":
                    title_cn = "协作记忆晋升 · 客户评审口头承诺"
                    title_en = "Collaboration Memory Promotion · Customer Review Commitment"
                elif "cad" in idem_key or pipeline_kind == "multimodal_engineering":
                    title_cn = f"工程图纸多模态抽取 · {ext_id}"
                    title_en = f"Engineering CAD Extraction · {ext_id}"
                elif "sink_a" in idem_key or pipeline_kind == "structured_data":
                    title_cn = "ERP 客户画像脱敏快照（Mode C Sink A）"
                    title_en = "ERP Customer Masked Snapshot (Mode C Sink A)"
                elif "dup" in idem_key:
                    title_cn = "飞书云盘重复信用制度（保留独立销售 ACL）"
                    title_en = "Feishu Drive Duplicate Credit Policy (Separate Sales ACL)"
                else:
                    title_cn = f"文档知识资产 · {ext_id}"
                    title_en = f"Document Knowledge Asset · {ext_id}"

                enriched_pubs.append({
                    **pub,
                    "pipeline_kind": pipeline_kind,
                    "idempotency_key": idem_key,
                    "source_system_id": source_sys or pipeline_kind,
                    "external_id": ext_id,
                    "access_policy_ref": acl_ref,
                    "display_title_cn": title_cn,
                    "display_title_en": title_en,
                    "excerpt_preview": first_text[:140],
                    "connector_meta": connector_meta,
                })

            return {
                "tenant_id": tenant,
                "jobs": jobs,
                "publications": enriched_pubs,
                "dedup_links": dedups,
                "extracts": extracts,
                "pending_resources": pending_resources,
            }

    def publish_gate_action(
        self,
        actor_payload: dict[str, Any] | None,
        *,
        target_kind: str,
        target_id: str,
        reason: str = "Human reviewer confirmed accuracy and ACL scope",
    ) -> dict[str, Any]:
        with self._lock:
            ctx = actor_to_access_context(actor_payload)
            if "domain_governance_admin" not in ctx["role_codes"] and "admin" not in ctx["role_codes"]:
                raise PermissionDeniedError("GOVERNANCE_ADMIN_REQUIRED_FOR_PUBLICATION")
            tenant = ctx["tenant_id"]
            if target_kind == "publication":
                pub = self.svc.publish_asset(
                    tenant_id=tenant,
                    publication_id=target_id,
                    reviewer_id=ctx["subject_id"],
                    human_confirmed=True,
                    reason=reason,
                )
                plain_pub = _as_plain(pub)
                # Connect View 07 -> View 06: activate the human-approved publication into the Unified Resource Directory!
                ikc_snapshot = self.get_ikc_view(actor_payload)
                meta = next((p for p in ikc_snapshot["publications"] if p.get("publication_id") == target_id), {})
                pipeline_kind = str(meta.get("pipeline_kind") or "document")
                rtype_map = {
                    "collaboration": ("collaboration_asset", "collaborative_evolving", "sem.enterprise.meeting_decision"),
                    "multimodal_engineering": ("engineering_asset", "versioned_effective", "sem.enterprise.policy"),
                    "structured_data": ("enterprise_object_materialized", "snapshot_ttl", "sem.c360.customer"),
                    "document": ("document_asset", "versioned_effective", "sem.c360.contract"),
                }
                res_type, fresh_model, sem_type = rtype_map.get(pipeline_kind, ("document_asset", "versioned_effective", "sem.enterprise.policy"))
                published_res_id = f"pub_res_{plain_pub['asset_id'][:14]}"
                title = meta.get("display_title_cn") or f"Published Asset · {plain_pub['asset_id']}"
                excerpt = meta.get("excerpt_preview") or title
                acl_ref = meta.get("access_policy_ref") or "role:sales,finance"
                connector_meta = meta.get("connector_meta") if isinstance(meta.get("connector_meta"), dict) else {}
                self.svc.register_knowledge_resource(
                    tenant_id=tenant,
                    resource_id=published_res_id,
                    resource_type=res_type,
                    resource_origin="knowledge_sdk_ikc",
                    authority_owner="knowledge_sdk",
                    access_policy_ref=acl_ref,
                    freshness_descriptor={
                        "freshness_model": fresh_model,
                        "freshness_status": "fresh",
                        "observed_at": datetime.now(timezone.utc).isoformat(),
                    },
                    title=title,
                    semantic_type_id=sem_type,
                    source_system_id=str(meta.get("source_system_id") or "knowledge_sdk_ikc"),
                    account_binding_ref=connector_meta.get("account_binding_ref"),
                    policy_generation=int(connector_meta.get("policy_generation") or 1),
                    human_confirmed=True,
                    lifecycle_status="active",
                    search_excerpt=f"ABC {title} {excerpt}",
                )
                # Auto-link connector-ingested collaboration asset into Customer 360 Knowledge Graph
                for target_entity_id in (connector_meta.get("related_entity_refs") or ()):
                    if self.svc.resources.get_resource(tenant, str(target_entity_id)) is not None:
                        self.svc.register_relation(
                            tenant_id=tenant,
                            from_resource_id=str(target_entity_id),
                            to_resource_id=published_res_id,
                            relation_type="DISCUSSED_IN",
                            trust_tier="source_fact",
                            source_system_id=str(meta.get("source_system_id") or "knowledge_sdk_ikc"),
                            evidence_ref=f"ev_pub_{plain_pub['publication_id']}",
                            access_policy_ref=acl_ref,
                        )
                return {
                    "target_kind": "publication",
                    "result": plain_pub,
                    "published_resource_id": published_res_id,
                }
            if target_kind == "resource":
                rec = self.svc.resources.get_resource(tenant, target_id)
                if rec is None:
                    raise ValidationError(f"RESOURCE_NOT_FOUND:{target_id}")
                updated = self.svc.register_knowledge_resource(
                    tenant_id=tenant,
                    resource_id=rec["resource_id"],
                    resource_type=rec["resource_type"],
                    resource_origin=rec["resource_origin"],
                    authority_owner=rec["authority_owner"],
                    access_policy_ref=rec["access_policy_ref"],
                    freshness_descriptor={
                        "freshness_model": "collaborative_evolving",
                        "freshness_status": "fresh",
                        "confirmation_state": "confirmed",
                    },
                    title=rec["title"],
                    semantic_type_id=rec.get("semantic_type_id"),
                    source_system_id=rec.get("source_system_id"),
                    upstream_resource_ids=tuple(rec.get("upstream_resource_ids") or ()),
                    human_confirmed=True,
                    lifecycle_status="active",
                    search_excerpt=rec.get("search_excerpt", ""),
                )
                return {
                    "target_kind": "resource",
                    "result": updated,
                    "published_resource_id": rec["resource_id"],
                }
            raise ValidationError(f"UNSUPPORTED_PUBLISH_TARGET:{target_kind}")

    def submit_sample_ikc_job(self, actor_payload: dict[str, Any] | None, sample_kind: str = "collaboration") -> dict[str, Any]:
        with self._lock:
            ctx = actor_to_access_context(actor_payload)
            tenant = ctx["tenant_id"]
            stamp = datetime.now(timezone.utc).strftime("%H%M%S")
            if sample_kind == "cad":
                cad_bytes = json.dumps({
                    "drawing_no": f"DWG-LIVE-{stamp}",
                    "sheet": "B2-ASSEMBLY",
                    "layers": [
                        {"name": "ELECTRICAL_BUS", "entity_id": f"ENT_{stamp}", "text": "24V control bus isolation clearance 12mm"},
                    ],
                }).encode("utf-8")
                job = self.svc.submit_intake(
                    tenant_id=tenant,
                    idempotency_key=f"live_cad_{stamp}",
                    pipeline_kind="multimodal_engineering",
                    source_system_id="plm_windchill",
                    external_id=f"dwg_live_{stamp}",
                    media_type="application/vnd.ekf.cad+json",
                )
                res = self.svc.execute_production_job(
                    tenant_id=tenant,
                    job_id=job.job_id,
                    raw_bytes=cad_bytes,
                    source_system_id="plm_windchill",
                    external_id=f"dwg_live_{stamp}",
                    access_policy_ref="role:engineering",
                    owner_id=ctx["subject_id"],
                    media_type="application/vnd.ekf.cad+json",
                )
                return {"job": _as_plain(res.job), "publication": _as_plain(res.publication), "extracts": len(res.extracts)}
            # Default: collaboration meeting decision -> enters pending_review
            res = self.svc.promote_cogniweave_memory(
                tenant_id=tenant,
                idempotency_key=f"live_collab_{stamp}",
                memory_id=f"cw_mem_live_{stamp}",
                sanitized_text=f"[{stamp}] Sales & Finance agreed to review ABC credit limit after Q3 invoice settlement.",
                owner_id=ctx["subject_id"],
                access_policy_ref="role:sales,finance",
                ownership_verified=True,
            )
            return {"job": _as_plain(res.job), "publication": _as_plain(res.publication), "extracts": len(res.extracts)}

    def get_connector_presets(self, actor_payload: dict[str, Any] | None) -> dict[str, Any]:
        with self._lock:
            ctx = actor_to_access_context(actor_payload)
            return {
                "contract_version": CONNECTOR_CONTRACT_VERSION,
                "webhook_endpoint": "/v1/connectors/collaboration/webhook",
                "signature_header": "X-KB-Connector-Signature",
                "presets": self.connectors.preset_events(ctx["tenant_id"]),
            }

    def test_connector_webhook(
        self,
        actor_payload: dict[str, Any] | None,
        *,
        raw_event: dict[str, Any] | str,
        signature_mode: str = "valid",
    ) -> dict[str, Any]:
        """Executes a real signed webhook round-trip in the Workbench Connector Testing Sandbox."""
        with self._lock:
            ctx = actor_to_access_context(actor_payload)
            is_gov_admin = "domain_governance_admin" in ctx["role_codes"] or "admin" in ctx["role_codes"]
            if isinstance(raw_event, str):
                try:
                    event_obj = json.loads(raw_event)
                except json.JSONDecodeError as exc:
                    return {
                        "accepted": False,
                        "status_code": 400,
                        "error_type": "ValidationError",
                        "error_code": f"INVALID_JSON_PAYLOAD:{exc.msg}",
                        "signature_mode": signature_mode,
                    }
            else:
                event_obj = raw_event

            if not isinstance(event_obj, dict):
                return {
                    "accepted": False,
                    "status_code": 400,
                    "error_type": "ValidationError",
                    "error_code": "CONNECTOR_PAYLOAD_MUST_BE_OBJECT",
                    "signature_mode": signature_mode,
                }

            event_obj = {**event_obj, "tenant_id": str(event_obj.get("tenant_id") or ctx["tenant_id"])}
            platform = str(event_obj.get("platform") or "feishu").strip()
            raw_bytes = json.dumps(event_obj, ensure_ascii=False).encode("utf-8")

            try:
                headers = sign_connector_webhook(
                    raw_bytes,
                    self._connector_demo_secret,
                    platform=platform if platform in PLATFORM_LABELS else "feishu",
                )
            except KnowledgeSDKError as exc:
                return {
                    "accepted": False,
                    "status_code": 400,
                    "error_type": type(exc).__name__,
                    "error_code": str(exc),
                    "signature_mode": signature_mode,
                }

            if signature_mode == "invalid_signature":
                headers["X-KB-Connector-Signature"] = "v1=0000000000000000000000000000000000000000000000000000000000000000"
            elif signature_mode == "replay":
                # Pre-consume the nonce in replay store to prove Fail-Closed replay interception
                nonce = headers["X-KB-Connector-Nonce"]
                self._connector_replay.check_and_record(f"connector:{headers['X-KB-Connector-Platform']}:{nonce}", 300)

            try:
                receipt = self.connectors.handle_webhook(
                    raw_body=raw_bytes,
                    headers=headers,
                    webhook_secret=self._connector_demo_secret,
                    replay_store=self._connector_replay,
                    submitter_is_governance_admin=is_gov_admin,
                )
                return {
                    "accepted": True,
                    "status_code": 200,
                    "signature_mode": signature_mode,
                    "signed_headers_preview": {
                        "X-KB-Connector-Contract": headers["X-KB-Connector-Contract"],
                        "X-KB-Connector-Platform": headers["X-KB-Connector-Platform"],
                        "X-KB-Connector-Timestamp": headers["X-KB-Connector-Timestamp"],
                        "X-KB-Connector-Nonce": headers["X-KB-Connector-Nonce"],
                        "X-KB-Connector-Signature": headers["X-KB-Connector-Signature"][:24] + "…",
                    },
                    "receipt": receipt.to_dict(),
                }
            except KnowledgeSDKError as exc:
                return {
                    "accepted": False,
                    "status_code": 403 if isinstance(exc, PermissionDeniedError) else 400,
                    "error_type": type(exc).__name__,
                    "error_code": str(exc),
                    "signature_mode": signature_mode,
                }

    # ------------------------------------------------------------------
    # View 08: Dual-Authority Evidence, Quality, Training Isolation & Gaps
    # ------------------------------------------------------------------

    def get_governance_view(self, actor_payload: dict[str, Any] | None) -> dict[str, Any]:
        with self._lock:
            ctx = actor_to_access_context(actor_payload)
            tenant = ctx["tenant_id"]
            evidences = self.sidecar.list_records("evidences", tenant, limit=50)
            packs = self.sidecar.list_records("joint_packs", tenant, limit=20)
            quality = self.svc.evaluate_tenant_quality(tenant)
            training_eligible = self.svc.export_training_eligible_resources(tenant)
            audit_events = self.sidecar.list_records("audit_events", tenant, limit=20)
            gaps_denied = False
            gaps: list[dict[str, Any]] = []
            try:
                gaps = self.svc.list_knowledge_gaps(access_context=ctx, limit=50)
            except PermissionDeniedError:
                gaps_denied = True
            return {
                "tenant_id": tenant,
                "evidences": evidences,
                "joint_packs": packs,
                "quality": quality,
                "training_eligible": training_eligible,
                "audit_events": audit_events,
                "knowledge_gaps": gaps,
                "gaps_denied": gaps_denied,
                "contracts_summary": {
                    "ekf_contract_version": "enterprise-knowledge-formation-contract/v1",
                    "ekf_schemas_count": 10,
                    "core_schema_frozen_version": "v6",
                    "sidecar_user_version": self.sidecar.user_version(),
                    "v2_spaces_routes_frozen": 20,
                },
            }

    def verify_joint_pack_live(
        self,
        actor_payload: dict[str, Any] | None,
        *,
        pack_id: str = DEFAULT_SEED_PACK_ID,
        openbot_mode: str = "active",
    ) -> dict[str, Any]:
        with self._lock:
            ctx = actor_to_access_context(actor_payload)
            verifier = _build_openbot_simulator(openbot_mode)
            result = self.svc.verify_joint_evidence(
                tenant_id=ctx["tenant_id"],
                pack_id=pack_id or DEFAULT_SEED_PACK_ID,
                access_context=ctx,
                openbot_verifier=verifier,
            )
            result["simulated_openbot_mode"] = openbot_mode
            return result

    # ------------------------------------------------------------------
    # View 09: Enterprise Knowledge Management Center (v2.0 / M0-M4)
    # ------------------------------------------------------------------

    def actor_to_admin_principal(
        self,
        actor_payload: dict[str, Any] | None,
        *,
        privilege_override: str | None = None,
        embed_mode: bool = False,
    ) -> AdminPrincipalContext:
        ctx = actor_to_access_context(actor_payload)
        raw = actor_payload or {}
        user_id = str(raw.get("user_id") or "admin").strip()
        pid = make_stable_principal_id(user_id)
        roles = tuple(ctx["role_codes"])
        depts = tuple(str(d).strip() for d in (raw.get("department_ids") or []) if str(d).strip())
        clr = ctx["clearance_level"]
        if clr not in ("public", "internal", "confidential", "restricted"):
            clr = "internal"

        # Support live three-way separation testing (governance-only vs audit-only vs reader-only)
        if privilege_override == "governance_only":
            privileges = ("governance",)
        elif privilege_override == "audit_only":
            privileges = ("audit",)
        elif privilege_override == "content_reader_only":
            privileges = ("content_read",)
        elif user_id == "admin" or "admin" in roles:
            privileges = ("governance", "audit", "content_read")
        elif user_id == "auditor" or "security_auditor" in roles:
            privileges = ("audit",)
        elif user_id == "gov-admin" or "domain_governance_admin" in roles:
            privileges = ("governance",)
        elif user_id == "visitor":
            privileges = ("content_read",)
        else:
            privileges = ("content_read",)

        return AdminPrincipalContext(
            tenant_id=ctx["tenant_id"],
            principal_id=pid,
            privileges=privileges,
            department_ids=depts,
            role_codes=roles,
            clearance_level=clr,
            agent_id="agt_openbot_enterprise_01" if embed_mode else None,
            embed_mode=embed_mode,
        )

    def get_admin_dashboard(
        self,
        actor_payload: dict[str, Any] | None,
        *,
        window_days: int = 30,
        privilege_override: str | None = None,
        embed_mode: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            prn = self.actor_to_admin_principal(
                actor_payload,
                privilege_override=privilege_override,
                embed_mode=embed_mode,
            )
            audit_denied = False
            audit_logs: list[dict[str, Any]] = []
            try:
                audit_logs = self.admin_center.list_audit_logs(prn, limit=25)
            except PermissionDeniedError:
                audit_denied = True
            tombstones = self.sidecar.list_records("admin_tombstones", prn.tenant_id, limit=30)
            purge_queue = self.sidecar.list_records("admin_purge_queue", prn.tenant_id, limit=30)
            batches = self.sidecar.list_records("admin_batches", prn.tenant_id, limit=20)
            return {
                "overview": self.admin_center.get_overview(prn),
                "spaces": self.admin_center.list_spaces(prn),
                "assets": self.admin_center.list_assets(prn, include_tombstoned=True),
                "capacity": self.admin_center.get_capacity(prn),
                "growth": self.admin_center.get_growth_metrics(prn, window_days=window_days),
                "candidates": self.admin_center.detect_governance_candidates(prn),
                "batches": batches,
                "tombstones": tombstones,
                "purge_queue": purge_queue,
                "audit_logs": audit_logs,
                "audit_denied": audit_denied,
                "bridge_unavailable_simulated": self.admin_center.bridge._bridge_unavailable_simulated,
            }

    def run_bridge_fault_scenario(
        self,
        actor_payload: dict[str, Any] | None,
        *,
        scenario: str = "valid_tombstone_barrier",
    ) -> dict[str, Any]:
        """Executes live EDEI Bridge Tombstone & Fault-Injection verification scenarios (M3/M4)."""
        with self._lock:
            prn = self.actor_to_admin_principal(actor_payload)
            tid = prn.tenant_id
            now_iso = datetime.now(timezone.utc).isoformat()
            base_payload: dict[str, Any] = {
                "contract_version": "v21-reuse-v1",
                "event_id": f"evt_tomb_{scenario}_{secrets.token_hex(4)}",
                "tenant_id": tid,
                "source_system_id": "lingxi_molecule_library",
                "target_kind": "pointer_ref",
                "target_ref": "ptr://lingxi/molecule_library/mol_series_kras_01",
                "policy_generation": 8,
                "reason_code": "UPSTREAM_ACCOUNT_REVOKED",
                "emitted_at": now_iso,
                "sink_mode": "sink_b_openbot_pointer",
            }
            if scenario == "drain_purge_queue":
                return {"scenario": scenario, "accepted": True, "result": self.admin_center.bridge.drain_purge_queue(tid)}
            if scenario == "memory_guard_check":
                return {
                    "scenario": scenario,
                    "accepted": True,
                    "result": self.admin_center.bridge.check_memory_writeback_allowed(tid, "ast_pharma_smiles_ptr_01"),
                }

            header_tenant = tid
            if scenario == "duplicate_idempotent":
                base_payload["event_id"] = "evt_tomb_idempotent_fixed_01"
                raw = json.dumps(base_payload, ensure_ascii=False).encode("utf-8")
                h1 = sign_bridge_tombstone(raw, self._bridge_demo_secret, tenant_id=tid)
                first = self.admin_center.bridge.handle_tombstone_webhook(
                    raw_body=raw, headers=h1, bridge_secret=self._bridge_demo_secret, replay_store=self._connector_replay,
                )
                h2 = sign_bridge_tombstone(raw, self._bridge_demo_secret, tenant_id=tid)
                second = self.admin_center.bridge.handle_tombstone_webhook(
                    raw_body=raw, headers=h2, bridge_secret=self._bridge_demo_secret, replay_store=self._connector_replay,
                )
                return {"scenario": scenario, "accepted": True, "first": first, "second": second}

            if scenario == "stale_policy_generation":
                base_payload["policy_generation"] = 2
            elif scenario == "cross_tenant_forged":
                header_tenant = "other-tenant-evil"
            elif scenario == "sensitive_smiles_leak":
                base_payload["confidential_smiles"] = "CC1=CC=C(C=C1)NC(=O)C2=CC=CC=C2"

            raw = json.dumps(base_payload, ensure_ascii=False).encode("utf-8")
            headers = sign_bridge_tombstone(raw, self._bridge_demo_secret, tenant_id=header_tenant)
            if scenario == "tampered_signature":
                headers["X-Bridge-Signature"] = "v1=0000000000000000000000000000000000000000000000000000000000000000"
            elif scenario == "bridge_unavailable":
                self.admin_center.bridge.set_simulated_unavailable(True)

            try:
                res = self.admin_center.bridge.handle_tombstone_webhook(
                    raw_body=raw,
                    headers=headers,
                    bridge_secret=self._bridge_demo_secret,
                    replay_store=self._connector_replay,
                    auto_drain_purge=False,
                )
                mem_guard = self.admin_center.bridge.check_memory_writeback_allowed(tid, "ast_pharma_smiles_ptr_01")
                return {
                    "scenario": scenario,
                    "accepted": True,
                    "result": res,
                    "memory_writeback_guard": mem_guard,
                }
            except KnowledgeSDKError as exc:
                return {
                    "scenario": scenario,
                    "accepted": False,
                    "error_type": type(exc).__name__,
                    "error_code": str(exc),
                }
            finally:
                if scenario == "bridge_unavailable":
                    self.admin_center.bridge.set_simulated_unavailable(False)

