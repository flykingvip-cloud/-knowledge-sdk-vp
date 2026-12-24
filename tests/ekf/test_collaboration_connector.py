"""Comprehensive unit & integration tests for Knowledge SDK Collaboration Connector Contract v1."""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest

from knowledge_sdk import Actor, LocalKnowledgeClient, SQLiteStore
from knowledge_sdk.connectors import (
    CONNECTOR_CONTRACT_VERSION,
    CollaborationConnectorService,
    assert_safe_connector_payload,
    map_collaboration_acl,
    sign_connector_webhook,
    validate_source_deeplink,
    verify_connector_webhook_signature,
)
from knowledge_sdk.exceptions import PermissionDeniedError, ValidationError
from knowledge_sdk.semantics import EnterpriseKnowledgeService
from knowledge_sdk.server.auth import InMemoryReplayStore
from knowledge_sdk.storage.sidecar_sqlite import SQLiteSidecarStore
from knowledge_sdk.ui.demo import seed_demo
from knowledge_sdk.ui.ekf_demo import EKFWorkbenchController

WEBHOOK_SECRET = "connector-test-hmac-secret-at-least-32-chars"


class CollaborationConnectorContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.sidecar = SQLiteSidecarStore(os.path.join(self._tmp.name, "sidecar.db"))
        self.ekf = EnterpriseKnowledgeService(self.sidecar)
        self.connector = CollaborationConnectorService(self.ekf)
        self.replay = InMemoryReplayStore()

    def tearDown(self) -> None:
        self.sidecar.close()
        self._tmp.cleanup()

    def test_hmac_webhook_signature_and_replay_protection(self) -> None:
        body = json.dumps({"event_type": "message_archive", "platform": "feishu"}).encode("utf-8")
        now = int(time.time())
        headers = sign_connector_webhook(body, WEBHOOK_SECRET, platform="feishu", timestamp=now, nonce="nonce_test_0001")
        verified = verify_connector_webhook_signature(
            headers, body, WEBHOOK_SECRET, replay_store=self.replay, now_ts=now
        )
        self.assertEqual(verified["platform"], "feishu")
        self.assertEqual(verified["contract_version"], CONNECTOR_CONTRACT_VERSION)

        # Replay with identical nonce must fail closed
        with self.assertRaises(PermissionDeniedError):
            verify_connector_webhook_signature(
                headers, body, WEBHOOK_SECRET, replay_store=self.replay, now_ts=now
            )

        # Tampered body fails closed
        with self.assertRaises(PermissionDeniedError):
            verify_connector_webhook_signature(
                headers, body + b" ", WEBHOOK_SECRET, now_ts=now
            )

        # Stale timestamp fails closed
        stale_headers = sign_connector_webhook(
            body, WEBHOOK_SECRET, platform="feishu", timestamp=now - 600, nonce="nonce_stale_0002"
        )
        with self.assertRaises(PermissionDeniedError):
            verify_connector_webhook_signature(stale_headers, body, WEBHOOK_SECRET, now_ts=now)

    def test_deterministic_acl_mapping_enforces_least_privilege(self) -> None:
        dm = map_collaboration_acl(
            platform="dingtalk",
            channel_scope="direct_message",
            owner_id="u_alice",
            participant_user_ids=["u_alice", "u_bob"],
            role_codes=["finance"],
        )
        self.assertEqual(dm.core_access_level, "personal_only")
        self.assertEqual(dm.access_policy_ref, "subject:u_alice")
        self.assertEqual(dm.target_space_visibility, "personal")

        grp = map_collaboration_acl(
            platform="feishu",
            channel_scope="project_group",
            owner_id="u_alice",
            department_ids=["marketing"],
            role_codes=["sales", "finance"],
        )
        self.assertEqual(grp.core_access_level, "role_clearance")
        self.assertEqual(grp.access_policy_ref, "role:sales,finance")
        self.assertEqual(grp.target_space_visibility, "department")

        dept_only = map_collaboration_acl(
            platform="wecom",
            channel_scope="department_group",
            owner_id="u_alice",
            department_ids=["engineering"],
        )
        self.assertEqual(dept_only.core_access_level, "department")
        self.assertEqual(dept_only.access_policy_ref, "dept:engineering")

        # Escalation to org_public without governance approval is forbidden
        with self.assertRaises(PermissionDeniedError):
            map_collaboration_acl(
                platform="feishu",
                channel_scope="project_group",
                owner_id="u_alice",
                requested_visibility="org_public",
            )

        # Explicitly approved public announcement by governance admin succeeds
        pub = map_collaboration_acl(
            platform="feishu",
            channel_scope="public_announcement",
            owner_id="admin",
            explicit_public_approval_ref="GOV-PUB-2026-01",
            submitter_is_governance_admin=True,
        )
        self.assertEqual(pub.core_access_level, "org_public")
        self.assertEqual(pub.access_policy_ref, "policy:open")

    def test_forbidden_fields_and_unsafe_deeplinks_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            assert_safe_connector_payload({"nested": {"app_secret": "leak"}})
        with self.assertRaises(ValidationError):
            assert_safe_connector_payload({"tenant_access_token": "leak"})
        with self.assertRaises(ValidationError):
            validate_source_deeplink("javascript:alert(1)")
        with self.assertRaises(ValidationError):
            validate_source_deeplink("http://insecure.example/x")
        self.assertEqual(validate_source_deeplink("feishu://chat/oc_123"), "feishu://chat/oc_123")

    def test_four_platforms_end_to_end_webhook_into_human_gate(self) -> None:
        presets = self.connector.preset_events("demo-org")
        for key in ("feishu_im", "tencent_meeting", "wecom", "dingtalk"):
            payload = presets[key]["payload"]
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers = sign_connector_webhook(raw, WEBHOOK_SECRET, platform=payload["platform"])
            receipt = self.connector.handle_webhook(
                raw_body=raw,
                headers=headers,
                webhook_secret=WEBHOOK_SECRET,
                replay_store=self.replay,
            )
            self.assertEqual(receipt.status, "accepted_pending_human_gate")
            self.assertEqual(receipt.publication_state, "pending_review")
            self.assertTrue(receipt.signature_verified)
            self.assertGreaterEqual(receipt.extract_count, 1)
            self.assertEqual(receipt.anchor_kind, "meeting_timestamp")

        # Auto-publish request is strictly forbidden
        bad_auto = {**presets["feishu_im"]["payload"], "idempotency_key": "auto_pub_test", "auto_publish_requested": True}
        with self.assertRaises(PermissionDeniedError):
            self.connector.ingest_collaboration_event(bad_auto)

        # Forbidden secret field preset is blocked fail-closed
        with self.assertRaises(ValidationError):
            self.connector.ingest_collaboration_event(presets["forbidden_guard"]["payload"])

    def test_workbench_connector_sandbox_publish_and_graph_link(self) -> None:
        core_store = SQLiteStore(os.path.join(self._tmp.name, "core.db"))
        core_client = LocalKnowledgeClient(core_store)
        seed_demo(core_client)
        ctrl = EKFWorkbenchController(core_client, os.path.join(self._tmp.name, "ekf.db"))
        try:
            admin_actor = {"org_id": "demo-org", "user_id": "admin", "org_roles": ["admin"]}
            presets_resp = ctrl.get_connector_presets(admin_actor)
            self.assertEqual(presets_resp["contract_version"], CONNECTOR_CONTRACT_VERSION)
            tm_payload = presets_resp["presets"]["tencent_meeting"]["payload"]

            # 1. Deliver via real signed webhook flow in workbench sandbox
            out = ctrl.test_connector_webhook(admin_actor, raw_event=tm_payload, signature_mode="valid")
            self.assertTrue(out["accepted"])
            pub_id = out["receipt"]["publication_id"]
            self.assertEqual(out["receipt"]["publication_state"], "pending_review")

            # 2. Invalid signature is blocked cleanly
            bad_sig = ctrl.test_connector_webhook(admin_actor, raw_event=tm_payload, signature_mode="invalid_signature")
            self.assertFalse(bad_sig["accepted"])
            self.assertIn("INVALID_CONNECTOR_HMAC_SIGNATURE", bad_sig["error_code"])

            # 3. Replay attack is blocked cleanly
            replay_res = ctrl.test_connector_webhook(admin_actor, raw_event=tm_payload, signature_mode="replay")
            self.assertFalse(replay_res["accepted"])
            self.assertIn("CONNECTOR_WEBHOOK_REPLAY_DETECTED", replay_res["error_code"])

            # 4. Human Gate confirms & publishes -> appears in View 06 Unified Resources & linked to Customer 360 graph!
            pub_out = ctrl.publish_gate_action(admin_actor, target_kind="publication", target_id=pub_id)
            res_id = pub_out["published_resource_id"]
            disc = ctrl.discover_and_graph(admin_actor, query="ABC", view_mode="agent")
            disc_ids = [item["resource_id"] for item in disc["discovery"]["items"]]
            graph_node_ids = [n["resource_id"] for n in disc["graph"]["nodes"]]
            self.assertIn(res_id, disc_ids)
            self.assertIn(res_id, graph_node_ids)

            # 5. Reverse revocation event tombstones resource immediately
            rev_payload = {
                "contract_version": CONNECTOR_CONTRACT_VERSION,
                "event_type": "revocation",
                "platform": "tencent_meeting",
                "tenant_id": "demo-org",
                "idempotency_key": "tmeeting:revoke_live_01",
                "revocation_reason": "meeting_access_revoked",
                "resource_id": res_id,
            }
            rev_out = ctrl.test_connector_webhook(admin_actor, raw_event=rev_payload, signature_mode="valid")
            self.assertTrue(rev_out["accepted"])
            self.assertEqual(rev_out["receipt"]["status"], "revoked_tombstoned")
            disc_after = ctrl.discover_and_graph(admin_actor, query="ABC", view_mode="agent")
            self.assertNotIn(res_id, [item["resource_id"] for item in disc_after["discovery"]["items"]])
        finally:
            ctrl.close()
            core_store.close()


if __name__ == "__main__":
    unittest.main()
