"""Unit tests for the standalone Knowledge SDK EKF Workbench demo controller."""
from __future__ import annotations

import os
import tempfile
import unittest

from knowledge_sdk.client.local import LocalKnowledgeClient
from knowledge_sdk.exceptions import PermissionDeniedError
from knowledge_sdk.storage.sqlite_store import SQLiteStore
from knowledge_sdk.ui.demo import seed_demo
from knowledge_sdk.ui.ekf_demo import EKFWorkbenchController, actor_to_access_context


ADMIN = {"org_id": "demo-org", "user_id": "admin", "org_roles": ["admin", "analyst"], "department_ids": ["engineering"], "clearance_level": "restricted"}
VISITOR = {"org_id": "demo-org", "user_id": "visitor", "org_roles": ["viewer"], "clearance_level": "public"}


class TestEKFWorkbenchDemo(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.core_store = SQLiteStore(os.path.join(self._tmp.name, "core.db"))
        self.addCleanup(self.core_store.close)
        self.core_client = LocalKnowledgeClient(self.core_store)
        seed_demo(self.core_client)
        self.ctrl = EKFWorkbenchController(
            self.core_client,
            os.path.join(self._tmp.name, "sidecar.db"),
        )
        self.addCleanup(self.ctrl.close)

    def test_semantics_packs_upgrade_rollback_and_mapping_transition(self) -> None:
        sem = self.ctrl.get_semantics_view(ADMIN)
        self.assertGreaterEqual(len(sem["domain_packs"]), 2)
        self.assertGreaterEqual(len(sem["object_types"]), 5)
        self.assertIn("object_types", sem["openbot_catalog_seed"])

        # Candidate mapping approval
        candidates = [m for m in sem["mappings"] if m["state"] == "candidate"]
        self.assertTrue(candidates)
        with self.assertRaises(PermissionDeniedError):
            self.ctrl.transition_mapping(VISITOR, candidates[0]["mapping_id"], "approved")
        approved = self.ctrl.transition_mapping(ADMIN, candidates[0]["mapping_id"], "approved")
        self.assertEqual(approved["state"], "approved")

        # Domain pack upgrade with automatic pre_upgrade_impact + rollback
        upgraded = self.ctrl.domain_pack_action(ADMIN, "upgrade_core", "pack.core.semantic.v1")
        self.assertEqual(upgraded["version"], "1.1.0")
        self.assertIsNotNone(upgraded.get("pre_upgrade_impact"))
        rolled = self.ctrl.domain_pack_action(ADMIN, "rollback", "pack.core.semantic.v1")
        self.assertEqual(rolled["version"], "1.0.0")

    def test_zero_side_channel_differential_and_revocation_cascade(self) -> None:
        # Agent view never leaks audit_view or board_only secret
        agent_res = self.ctrl.discover_and_graph(ADMIN, query="Project Phoenix", view_mode="agent")
        self.assertEqual(agent_res["discovery"], {"items": [], "total_returned": 0})
        self.assertNotIn("audit_view", agent_res["graph"])

        # Audit view for admin shows excluded count + persisted audit_event_id
        audit_res = self.ctrl.discover_and_graph(ADMIN, query="Project Phoenix", view_mode="audit")
        self.assertGreaterEqual(audit_res["discovery"]["audit_view"]["excluded_count"], 1)
        self.assertIn("audit_event_id", audit_res["discovery"]["audit_view"])

        # Visitor cannot use audit view
        with self.assertRaises(PermissionDeniedError):
            self.ctrl.discover_and_graph(VISITOR, query="ABC", view_mode="audit")

        # Trigger ERP revocation cascade -> Sink A + Sink B + Tier 3 derived + evidence tombstoned
        rev = self.ctrl.trigger_revocation_cascade(ADMIN)
        self.assertIn("c360_customer_abc", rev["revoked_resource_ids"])
        self.assertIn("c360_ar_ledger_abc", rev["revoked_resource_ids"])
        self.assertIn("c360_tier3_risk_abc", rev["revoked_derived_ids"])
        self.assertTrue(len(rev["revoked_evidence_ids"]) >= 2)

        # Reset restores baseline cleanly
        self.ctrl.reset_demo()
        restored = self.ctrl.discover_and_graph(ADMIN, query="ABC", view_mode="agent")
        self.assertGreaterEqual(len(restored["graph"]["nodes"]), 5)

    def test_ikc_human_publication_gate_and_sample_jobs(self) -> None:
        ikc = self.ctrl.get_ikc_view(ADMIN)
        self.assertTrue(any(j["production_status"] == "dlq" for j in ikc["jobs"]))
        self.assertTrue(ikc["dedup_links"])
        self.assertTrue(ikc["pending_resources"])

        pending_pub = [p for p in ikc["publications"] if p["state"] == "pending_review"]
        self.assertTrue(pending_pub)
        pub_out = self.ctrl.publish_gate_action(ADMIN, target_kind="publication", target_id=pending_pub[0]["publication_id"])
        self.assertEqual(pub_out["result"]["state"], "published")

        sample = self.ctrl.submit_sample_ikc_job(ADMIN, sample_kind="cad")
        self.assertEqual(sample["job"]["pipeline_kind"], "multimodal_engineering")
        self.assertGreaterEqual(sample["extracts"], 1)

    def test_dual_authority_fail_closed_and_admin_only_gaps(self) -> None:
        ok = self.ctrl.verify_joint_pack_live(ADMIN, openbot_mode="active")
        self.assertTrue(ok["valid"])
        self.assertEqual(ok["verified_count"], 5)

        for mode, expected_code in (
            ("timeout", "OPENBOT_VERIFIER_TIMEOUT"),
            ("tombstone", "OPENBOT_TOMBSTONE_DETECTED"),
            ("policy_gen_rollback", "OPENBOT_POLICY_GENERATION_MISMATCH"),
            ("sar_unverified", "OPENBOT_SAR_UNVERIFIED"),
            ("unavailable", "OPENBOT_VERIFIER_UNAVAILABLE"),
        ):
            failed = self.ctrl.verify_joint_pack_live(ADMIN, openbot_mode=mode)
            self.assertFalse(failed["valid"], mode)
            codes = {f["code"] for f in failed["failures"]}
            self.assertIn(expected_code, codes, (mode, codes))

        admin_gov = self.ctrl.get_governance_view(ADMIN)
        self.assertFalse(admin_gov["gaps_denied"])
        self.assertGreaterEqual(len(admin_gov["knowledge_gaps"]), 2)
        self.assertTrue(admin_gov["quality"]["overall_passed"])
        self.assertEqual([r["resource_id"] for r in admin_gov["training_eligible"]], ["c360_contract_abc"])

        visitor_gov = self.ctrl.get_governance_view(VISITOR)
        self.assertTrue(visitor_gov["gaps_denied"])
        self.assertEqual(visitor_gov["knowledge_gaps"], [])

        # Confirm board_only is never implicitly assigned
        self.assertNotIn("board_only", actor_to_access_context(ADMIN)["role_codes"])

    def test_end_to_end_core_ikc_resource_data_links(self) -> None:
        # 1. Overview summary reflects live RBAC counts
        admin_ov = self.ctrl.get_overview_summary(ADMIN)
        visitor_ov = self.ctrl.get_overview_summary(VISITOR)
        self.assertGreater(admin_ov["authorized_resources_count"], visitor_ov["authorized_resources_count"])
        self.assertGreaterEqual(admin_ov["pending_gate_count"], 2)
        self.assertEqual(admin_ov["joint_pack_evidence_count"], 5)

        # 2. Core upload (02) -> syncs into IKC (07) + Unified Resources (06) with live Core ACL check
        from knowledge_sdk.contracts.models import Actor, DocumentACL
        admin_actor = Actor("admin", "demo-org", org_roles=("admin", "analyst"), department_ids=("engineering",), managed_department_ids=("engineering",), clearance_level="restricted")
        public_kb = next(k for k in self.core_client.list_kbs(admin_actor) if k.space_type == "enterprise_public")
        real_doc = self.core_client.ingest(
            admin_actor,
            public_kb.kb_id,
            "ABC Manufacturing quarterly credit review addendum.",
            title="ABC 2026 Q4 Credit Control Addendum",
            filename="addendum.md",
            acl=DocumentACL(access_level="org_public"),
        )
        synced = self.ctrl.sync_core_document(
            ADMIN,
            doc_id=real_doc.doc_id,
            title="ABC 2026 Q4 Credit Control Addendum",
            access_level="org_public",
            version=real_doc.version,
            excerpt="ABC Manufacturing quarterly credit review addendum",
        )
        self.assertTrue(synced["synced"])
        disc = self.ctrl.discover_and_graph(ADMIN, query="Addendum", view_mode="agent")
        ids = {item["resource_id"] for item in disc["discovery"]["items"]}
        self.assertIn(synced["resource_id"], ids)

        # 3. IKC publication approval (07) -> activates live in Unified Resources (06)
        ikc = self.ctrl.get_ikc_view(ADMIN)
        pending_pub = next(p for p in ikc["publications"] if p["state"] in ("pending_review", "unpublished"))
        self.assertTrue(pending_pub.get("display_title_cn"))
        pub_out = self.ctrl.publish_gate_action(ADMIN, target_kind="publication", target_id=pending_pub["publication_id"])
        self.assertTrue(pub_out.get("published_resource_id"))
        after_disc = self.ctrl.discover_and_graph(ADMIN, query="ABC", view_mode="agent")
        after_ids = {item["resource_id"] for item in after_disc["discovery"]["items"]}
        self.assertIn(pub_out["published_resource_id"], after_ids)


if __name__ == "__main__":
    unittest.main()
