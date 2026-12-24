from __future__ import annotations

import json
import secrets
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from knowledge_sdk.admin_center import (
    AdminPrincipalContext,
    EnterpriseAdminCenterService,
    assert_immutable_principal_id,
    evaluate_orthogonal_freshness,
    sign_bridge_tombstone,
)
from knowledge_sdk.exceptions import ConflictError, PermissionDeniedError, ValidationError
from knowledge_sdk.server.auth import InMemoryReplayStore
from knowledge_sdk.storage.sidecar_sqlite import SQLiteSidecarStore
from knowledge_sdk.ui.ekf_demo import EKFWorkbenchController


REPO_ROOT = Path(__file__).resolve().parents[2]


class AdminCenterM0ToM4Test(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.sidecar = SQLiteSidecarStore(str(Path(self._tmp.name) / "sidecar.sqlite3"))
        self.svc = EnterpriseAdminCenterService(self.sidecar)
        self.tenant = "demo-org"
        self.svc.seed_demo_if_empty(self.tenant)
        self.secret = secrets.token_hex(32)
        self.replay = InMemoryReplayStore()

        self.super_admin = AdminPrincipalContext(
            tenant_id=self.tenant,
            principal_id="prn_admin_001",
            privileges=("governance", "audit", "content_read"),
            department_ids=("engineering",),
            role_codes=("admin", "sales", "finance", "engineering"),
            clearance_level="restricted",
        )
        self.gov_only = AdminPrincipalContext(
            tenant_id=self.tenant,
            principal_id="prn_gov_only_01",
            privileges=("governance",),
            department_ids=("engineering",),
            role_codes=("domain_governance_admin",),
            clearance_level="internal",
        )
        self.audit_only = AdminPrincipalContext(
            tenant_id=self.tenant,
            principal_id="prn_audit_only_01",
            privileges=("audit",),
            department_ids=(),
            role_codes=("security_auditor",),
            clearance_level="public",
        )
        self.reader_only = AdminPrincipalContext(
            tenant_id=self.tenant,
            principal_id="prn_emp_mkt_01",
            privileges=("content_read",),
            department_ids=("marketing",),
            role_codes=("sales",),
            clearance_level="internal",
        )
        self.other_tenant_admin = AdminPrincipalContext(
            tenant_id="other-tenant",
            principal_id="prn_other_001",
            privileges=("governance", "audit", "content_read"),
            department_ids=("engineering",),
            role_codes=("admin",),
            clearance_level="restricted",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # M0: 13 Joint Contracts & Immutable Principal ID
    # ------------------------------------------------------------------

    def test_m0_13_joint_contracts_validator_passes(self) -> None:
        validator = REPO_ROOT / "contracts" / "enterprise-admin-center-contract" / "v1" / "validate.py"
        proc = subprocess.run([sys.executable, str(validator)], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        parsed = json.loads(proc.stdout)
        self.assertEqual(parsed["contracts_count"], 13)
        self.assertEqual(parsed["failed"], 0)

    def test_m0_immutable_principal_id_rejects_email_and_blank(self) -> None:
        self.assertEqual(assert_immutable_principal_id("prn_emp_01"), "prn_emp_01")
        with self.assertRaises(ValidationError):
            assert_immutable_principal_id("alice@company.com")
        with self.assertRaises(ValidationError):
            assert_immutable_principal_id("emp_01")

    # ------------------------------------------------------------------
    # M1: Three-Way Separation, Shrink-Only ACL, Concurrency, Shared Asset & Batch Ingest
    # ------------------------------------------------------------------

    def test_m1_three_way_separation_of_duties(self) -> None:
        # Governance-only: CAN view metadata & mutate ACL, CANNOT read body or audit logs
        with self.assertRaises(PermissionDeniedError):
            self.svc.get_asset_content(self.gov_only, "ast_sop_credit_2026")
        with self.assertRaises(PermissionDeniedError):
            self.svc.list_audit_logs(self.gov_only)
        meta_list = self.svc.list_assets(self.gov_only)
        self.assertTrue(all(a["content_access"] == "withheld_three_way_separation" for a in meta_list))

        # Audit-only: CAN read audit logs, CANNOT mutate space ACL or read body
        logs = self.svc.list_audit_logs(self.audit_only)
        self.assertGreaterEqual(len(logs), 1)
        with self.assertRaises(PermissionDeniedError):
            self.svc.get_asset_content(self.audit_only, "ast_sop_credit_2026")
        with self.assertRaises(PermissionDeniedError):
            self.svc.update_space_acl(self.audit_only, "spc_team_customer360", proposed_acl={"required_clearance": "restricted"})

        # Content-reader-only: CAN read authorized body, CANNOT mutate space ACL or read audit logs
        body = self.svc.get_asset_content(self.reader_only, "ast_sop_credit_2026")
        self.assertIn("Net 45", body["content"])
        with self.assertRaises(PermissionDeniedError):
            self.svc.list_audit_logs(self.reader_only)
        with self.assertRaises(PermissionDeniedError):
            self.svc.update_space_acl(self.reader_only, "spc_team_customer360", proposed_acl={"required_clearance": "restricted"})

    def test_m1_shrink_only_acl_and_optimistic_concurrency(self) -> None:
        spaces = {s["space_id"]: s for s in self.svc.list_spaces(self.gov_only)}
        cur_acl = spaces["spc_team_customer360"]["acl"]

        # Tightening succeeds immediately without elevation approval
        tight = self.svc.update_space_acl(
            self.gov_only,
            "spc_team_customer360",
            proposed_acl={**cur_acl, "required_clearance": "confidential"},
            expected_policy_generation=cur_acl["policy_generation"],
        )
        self.assertEqual(tight["policy_generation"], cur_acl["policy_generation"] + 1)

        # Stale expected_policy_generation triggers concurrency conflict (M4)
        with self.assertRaises(ConflictError):
            self.svc.update_space_acl(
                self.gov_only,
                "spc_team_customer360",
                proposed_acl={**tight["space"]["acl"], "required_clearance": "restricted"},
                expected_policy_generation=cur_acl["policy_generation"],
            )

        # Widening without elevation_approval_ref is strictly blocked
        with self.assertRaises(PermissionDeniedError):
            self.svc.update_space_acl(
                self.gov_only,
                "spc_team_customer360",
                proposed_acl={**tight["space"]["acl"], "access_level": "org_public", "required_clearance": "public"},
            )

        # Model training default OFF without explicit approval
        with self.assertRaises(PermissionDeniedError):
            self.svc.update_space_acl(
                self.gov_only,
                "spc_team_customer360",
                proposed_acl={**tight["space"]["acl"], "usage_purposes": ["agent_rag", "model_training"]},
            )

        # Explicit elevation approval permits controlled widening
        widened = self.svc.update_space_acl(
            self.gov_only,
            "spc_team_customer360",
            proposed_acl={**tight["space"]["acl"], "required_clearance": "internal"},
            elevation_approval_ref="apr_sec_2026_01",
        )
        self.assertEqual(widened["space"]["acl"]["inherit_mode"], "explicit_elevation_authorized")

    def test_m1_batch_ingest_idempotency_exact_dedup_retry_and_agent_guard(self) -> None:
        # Iron Rule 3: Agent MUST NOT directly publish to published
        with self.assertRaises(PermissionDeniedError):
            self.svc.submit_batch_ingest(
                self.super_admin,
                space_id="spc_team_customer360",
                idempotency_key="idem_agent_block_01",
                submitter_kind="agent",
                requested_publication_state="published",
                files=[{"file_id": "a1", "title": "Agent note", "content": "Draft knowledge"}],
            )

        # Mixed batch: 1 new + 1 exact SHA-256 duplicate + 1 retryable failure
        batch = self.svc.submit_batch_ingest(
            self.super_admin,
            space_id="spc_team_customer360",
            idempotency_key="idem_batch_mixed_01",
            files=[
                {"file_id": "f_new", "title": "New SOP Draft", "content": "Unique SOP body 2026-Q4."},
                {
                    "file_id": "f_dup",
                    "title": "Exact Copy",
                    "content": "ABC Manufacturing 框架协议条款：二期产线首付款比例 35%，验收后 15 个工作日结清尾款，质量保证期 24 个月。",
                },
                {"file_id": "f_fail", "title": "Broken PDF", "content": "", "simulate_failure": True},
            ],
        )
        self.assertEqual(batch["status"], "partial_failed")
        self.assertEqual(batch["counts"], {"total": 3, "succeeded": 1, "deduped": 1, "failed": 1})
        self.assertFalse(batch["idempotent_replay"])

        # Idempotent replay returns exact same batch without creating duplicates
        replay = self.svc.submit_batch_ingest(
            self.super_admin,
            space_id="spc_team_customer360",
            idempotency_key="idem_batch_mixed_01",
            files=[{"file_id": "f_new", "title": "New SOP Draft", "content": "Unique SOP body 2026-Q4."}],
        )
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(replay["batch_id"], batch["batch_id"])

        # File-level retry resolves only the failed file -> batch becomes completed
        retried = self.svc.retry_batch_file(
            self.super_admin,
            batch_id=batch["batch_id"],
            file_id="f_fail",
            patched_content="Recovered PDF body content after OCR retry.",
        )
        self.assertEqual(retried["status"], "completed")
        self.assertEqual(retried["counts"]["failed"], 0)
        self.assertTrue(retried["created_asset_id"].startswith("ast_"))

    def test_m1_shared_asset_id_sync_between_employee_and_admin(self) -> None:
        synced_v1 = self.svc.sync_employee_upload_to_asset(
            self.reader_only,
            core_doc_id="doc_shared_99",
            space_id="spc_team_customer360",
            title="Employee Field Guide",
            content="v1 content from Employee Knowledge Universe",
            version=1,
        )
        self.assertEqual(synced_v1["asset_id"], "ast_doc_doc_shared_99")
        synced_v2 = self.svc.sync_employee_upload_to_asset(
            self.reader_only,
            core_doc_id="doc_shared_99",
            space_id="spc_team_customer360",
            title="Employee Field Guide",
            content="v2 updated content",
            version=2,
        )
        self.assertEqual(synced_v2["asset_id"], synced_v1["asset_id"])
        self.assertEqual(synced_v2["version"], 2)

    # ------------------------------------------------------------------
    # M2: Orthogonal Freshness, Candidates (No Auto-Delete), Rollback, Growth, Handover & Migration
    # ------------------------------------------------------------------

    def test_m2_orthogonal_freshness_rollback_capacity_growth_and_ops(self) -> None:
        now = datetime.now(timezone.utc)
        self.assertEqual(evaluate_orthogonal_freshness(review_cycle_days=90, next_review_at=(now + timedelta(days=30)).isoformat(), now=now), "fresh")
        self.assertEqual(evaluate_orthogonal_freshness(review_cycle_days=90, next_review_at=(now - timedelta(days=5)).isoformat(), now=now), "stale")
        self.assertEqual(evaluate_orthogonal_freshness(review_cycle_days=90, next_review_at=(now - timedelta(days=40)).isoformat(), now=now), "expired")

        # Capacity & zombie candidates: NEVER auto-delete
        cap = self.svc.get_capacity(self.super_admin)
        self.assertFalse(cap["auto_delete_enabled"])
        self.assertGreaterEqual(len(cap["zombie_candidates"]), 1)
        self.assertEqual(cap["aggregation_mode"], "real_sidecar_store_zero_mock")

        # Near-duplicate candidates: NEVER auto-delete
        cands = self.svc.detect_governance_candidates(self.super_admin)
        self.assertTrue(cands["auto_delete_forbidden"])
        self.assertGreaterEqual(len(cands["near_duplicate_candidates"]), 1)

        # Live OpenBot feedback updates real growth metrics (7d/30d/90d)
        before_growth = self.svc.get_growth_metrics(self.super_admin, window_days=30)
        self.svc.record_learning_feedback(self.reader_only, asset_id="ast_sop_credit_2026", outcome="adopted", task_id="tsk_1")
        after_growth = self.svc.get_growth_metrics(self.super_admin, window_days=30)
        self.assertEqual(after_growth["totals"]["feedback_total"], before_growth["totals"]["feedback_total"] + 1)
        self.assertEqual(self.svc.get_growth_metrics(self.super_admin, window_days=7)["window_days"], 7)
        self.assertEqual(self.svc.get_growth_metrics(self.super_admin, window_days=90)["window_days"], 90)

        # Version Diff & One-Click Rollback
        diff = self.svc.diff_and_rollback_asset(self.gov_only, asset_id="ast_sop_credit_2026", target_version=1, execute_rollback=False)
        self.assertTrue(diff["diff"]["changed"])
        rb = self.svc.diff_and_rollback_asset(self.gov_only, asset_id="ast_sop_credit_2026", target_version=1, execute_rollback=True)
        self.assertTrue(rb["rolled_back"])
        self.assertEqual(rb["new_version"], 3)

        # KnowledgeGap -> Governance Ticket
        tkt = self.svc.convert_gap_to_ticket(self.gov_only, gap_id="gap_01", summary="Missing export compliance SOP", assignee_principal_id="prn_steward_eng_01")
        self.assertEqual(tkt["status"], "open")

        # Offboarding Handover & One-Click Revoke
        handover = self.svc.offboard_principal_handover(self.gov_only, departing_principal_id="prn_emp_mkt_01", target_principal_id="prn_steward_eng_01", revoke_access=True)
        self.assertGreaterEqual(len(handover["handed_over_asset_ids"]), 1)

        # Space Migration Preflight & Explicit Approval Gate
        preflight = self.svc.preview_or_execute_space_migration(self.gov_only, asset_id="ast_doc_abc_contract", target_space_id="spc_enterprise_sop", execute=False)
        self.assertTrue(preflight["preview"]["widens_access"])
        with self.assertRaises(PermissionDeniedError):
            self.svc.preview_or_execute_space_migration(self.gov_only, asset_id="ast_doc_abc_contract", target_space_id="spc_enterprise_sop", execute=True)
        migrated = self.svc.preview_or_execute_space_migration(
            self.gov_only,
            asset_id="ast_doc_abc_contract",
            target_space_id="spc_enterprise_sop",
            execute=True,
            elevation_approval_ref="apr_mig_2026_01",
        )
        self.assertTrue(migrated["migrated"])

    # ------------------------------------------------------------------
    # M3 + M4: ALL 13 EDEI Bridge Revocation Fault-Injection & Security Tests
    # ------------------------------------------------------------------

    def _tombstone_payload(self, **overrides: object) -> dict[str, object]:
        base: dict[str, object] = {
            "contract_version": "v21-reuse-v1",
            "event_id": f"evt_tomb_{secrets.token_hex(5)}",
            "tenant_id": self.tenant,
            "source_system_id": "lingxi_molecule_library",
            "target_kind": "pointer_ref",
            "target_ref": "ptr://lingxi/molecule_library/mol_series_kras_01",
            "policy_generation": 8,
            "reason_code": "UPSTREAM_ACCOUNT_REVOKED",
            "emitted_at": datetime.now(timezone.utc).isoformat(),
            "sink_mode": "sink_b_openbot_pointer",
        }
        base.update(overrides)
        return base

    def test_m3_m4_all_13_revocation_fault_injection_scenarios(self) -> None:
        bridge = self.svc.bridge

        # Scenario 1 & 5 & 11: Valid tombstone activates logical barrier FIRST (cache NOT yet purged) + cascades to derived asset!
        p1 = self._tombstone_payload(event_id="evt_valid_01", policy_generation=8)
        raw1 = json.dumps(p1).encode("utf-8")
        h1 = sign_bridge_tombstone(raw1, self.secret, tenant_id=self.tenant)
        r1 = bridge.handle_tombstone_webhook(raw_body=raw1, headers=h1, bridge_secret=self.secret, replay_store=self.replay, auto_drain_purge=False)
        self.assertTrue(r1["logical_barrier_active"])
        self.assertIn("ast_pharma_smiles_ptr_01", r1["tombstoned_asset_ids"])
        # Scenario 11: Downstream derived asset cascaded automatically
        self.assertIn("ast_derived_kras_brief", r1["tombstoned_asset_ids"])
        self.assertIn("ast_derived_kras_brief", r1["derived_asset_ids"])
        # Scenario 5: Even BEFORE async cache purge runs, reads are 100% blocked by logical barrier!
        self.assertEqual(r1["purge_status"], "queued")
        self.assertTrue(str(r1["purge_job_id"]).startswith("prg_"))
        with self.assertRaises(PermissionDeniedError):
            self.svc.get_asset_content(self.super_admin, "ast_pharma_smiles_ptr_01")
        with self.assertRaises(PermissionDeniedError):
            self.svc.get_asset_content(self.super_admin, "ast_derived_kras_brief")

        # Scenario 2: Duplicate tombstone event_id is idempotently absorbed (no extra purge jobs)
        h1_dup = sign_bridge_tombstone(raw1, self.secret, tenant_id=self.tenant)
        r_dup = bridge.handle_tombstone_webhook(raw_body=raw1, headers=h1_dup, bridge_secret=self.secret, replay_store=self.replay, auto_drain_purge=False)
        self.assertTrue(r_dup["idempotent_duplicate"])

        # Scenario 3: Out-of-order / stale policy_generation rejected
        p_stale = self._tombstone_payload(event_id="evt_stale_02", policy_generation=4)
        raw_stale = json.dumps(p_stale).encode("utf-8")
        h_stale = sign_bridge_tombstone(raw_stale, self.secret, tenant_id=self.tenant)
        with self.assertRaises(PermissionDeniedError):
            bridge.handle_tombstone_webhook(raw_body=raw_stale, headers=h_stale, bridge_secret=self.secret, replay_store=self.replay)

        # Scenario 4: Bridge unavailable -> Fail-Closed
        bridge.set_simulated_unavailable(True)
        try:
            p_unavail = self._tombstone_payload(event_id="evt_unavail_03", policy_generation=9)
            raw_unavail = json.dumps(p_unavail).encode("utf-8")
            h_unavail = sign_bridge_tombstone(raw_unavail, self.secret, tenant_id=self.tenant)
            with self.assertRaises(PermissionDeniedError):
                bridge.handle_tombstone_webhook(raw_body=raw_unavail, headers=h_unavail, bridge_secret=self.secret, replay_store=self.replay)
        finally:
            bridge.set_simulated_unavailable(False)

        # Scenario 6: Cross-tenant forged header vs body rejected
        p_xtenant = self._tombstone_payload(event_id="evt_xtenant_04", policy_generation=9)
        raw_xtenant = json.dumps(p_xtenant).encode("utf-8")
        h_xtenant = sign_bridge_tombstone(raw_xtenant, self.secret, tenant_id="evil-tenant")
        with self.assertRaises(PermissionDeniedError):
            bridge.handle_tombstone_webhook(raw_body=raw_xtenant, headers=h_xtenant, bridge_secret=self.secret, replay_store=self.replay)

        # Scenario 7: Tampered HMAC signature rejected
        p_sig = self._tombstone_payload(event_id="evt_sig_05", policy_generation=9)
        raw_sig = json.dumps(p_sig).encode("utf-8")
        h_sig = sign_bridge_tombstone(raw_sig, self.secret, tenant_id=self.tenant)
        h_sig["X-Bridge-Signature"] = "v1=" + "0" * 64
        with self.assertRaises(PermissionDeniedError):
            bridge.handle_tombstone_webhook(raw_body=raw_sig, headers=h_sig, bridge_secret=self.secret, replay_store=self.replay)

        # Scenario 8: Nonce replay attack blocked
        p_rep = self._tombstone_payload(event_id="evt_rep_06", policy_generation=9)
        raw_rep = json.dumps(p_rep).encode("utf-8")
        h_rep = sign_bridge_tombstone(raw_rep, self.secret, tenant_id=self.tenant, nonce="fixed_nonce_abc123")
        bridge.handle_tombstone_webhook(raw_body=raw_rep, headers=h_rep, bridge_secret=self.secret, replay_store=self.replay)
        with self.assertRaises(PermissionDeniedError):
            bridge.handle_tombstone_webhook(raw_body=raw_rep, headers=h_rep, bridge_secret=self.secret, replay_store=self.replay)

        # Scenario 9: Timestamp skew exceeded (>300s) blocked
        p_skew = self._tombstone_payload(event_id="evt_skew_07", policy_generation=10)
        raw_skew = json.dumps(p_skew).encode("utf-8")
        h_skew = sign_bridge_tombstone(raw_skew, self.secret, tenant_id=self.tenant, timestamp=1000000000)
        with self.assertRaises(PermissionDeniedError):
            bridge.handle_tombstone_webhook(raw_body=raw_skew, headers=h_skew, bridge_secret=self.secret, replay_store=self.replay)

        # Scenario 10: High-sensitivity SMILES payload leak blocked & NEVER leaked into error or audit logs!
        secret_smiles = "CC1=CC=C(C=C1)NC(=O)C2=CC=CC=C2_TOPSECRET"
        p_smiles = self._tombstone_payload(event_id="evt_smiles_08", policy_generation=10, confidential_smiles=secret_smiles)
        raw_smiles = json.dumps(p_smiles).encode("utf-8")
        h_smiles = sign_bridge_tombstone(raw_smiles, self.secret, tenant_id=self.tenant)
        with self.assertRaises(ValidationError) as ctx:
            bridge.handle_tombstone_webhook(raw_body=raw_smiles, headers=h_smiles, bridge_secret=self.secret, replay_store=self.replay)
        self.assertNotIn(secret_smiles, str(ctx.exception))
        for log in self.svc.list_audit_logs(self.audit_only):
            self.assertNotIn(secret_smiles, json.dumps(log))

        # Scenario 12: Memory layer write-back leak guard returns sensitive_evidence_blocked
        guard_ptr = bridge.check_memory_writeback_allowed(self.tenant, "ast_pharma_smiles_ptr_01")
        self.assertFalse(guard_ptr["allowed"])
        self.assertEqual(guard_ptr["reason_code"], "sensitive_evidence_blocked")
        guard_derived = bridge.check_memory_writeback_allowed(self.tenant, "ast_derived_kras_brief")
        self.assertFalse(guard_derived["allowed"])
        self.assertEqual(guard_derived["reason_code"], "sensitive_evidence_blocked")

        # Drain async purge queue completes physical cleanup
        drained = bridge.drain_purge_queue(self.tenant)
        self.assertGreaterEqual(drained["purged_job_count"], 1)

        # Scenario 13: Cross-tenant zero-side-channel isolation
        self.assertEqual(self.svc.list_assets(self.other_tenant_admin), [])
        with self.assertRaises(PermissionDeniedError):
            self.svc.get_asset_content(self.other_tenant_admin, "ast_sop_credit_2026")

    def test_workbench_controller_admin_dashboard_and_fault_runner(self) -> None:
        ctrl = EKFWorkbenchController(None, str(Path(self._tmp.name) / "ctrl_sidecar.sqlite3"))
        dash = ctrl.get_admin_dashboard({"org_id": "demo-org", "user_id": "admin", "org_roles": ["admin"]}, window_days=30, embed_mode=True)
        self.assertEqual(dash["overview"]["contract_version"], "enterprise-admin-center-contract/v1")
        self.assertTrue(dash["overview"]["principal"]["embed_mode"])
        self.assertFalse(dash["audit_denied"])

        gov_dash = ctrl.get_admin_dashboard({"org_id": "demo-org", "user_id": "admin"}, privilege_override="governance_only")
        self.assertTrue(gov_dash["audit_denied"])

        res_valid = ctrl.run_bridge_fault_scenario({"org_id": "demo-org", "user_id": "admin"}, scenario="valid_tombstone_barrier")
        self.assertTrue(res_valid["accepted"])
        self.assertEqual(res_valid["memory_writeback_guard"]["reason_code"], "sensitive_evidence_blocked")

        res_smiles = ctrl.run_bridge_fault_scenario({"org_id": "demo-org", "user_id": "admin"}, scenario="sensitive_smiles_leak")
        self.assertFalse(res_smiles["accepted"])
        self.assertIn("BRIDGE_SENSITIVE_FIELD_LEAK_BLOCKED", res_smiles["error_code"])


if __name__ == "__main__":
    unittest.main()
