"""Tests for KnowledgeOS v2 3-layer self-learning loop (L1 capsules, L2 ImpactRadar, L3 calibration)."""
from __future__ import annotations

import os
import tempfile
import unittest

from knowledge_sdk.client.local import LocalKnowledgeClient
from knowledge_sdk.contracts.models import Actor
from knowledge_sdk.storage.sqlite_store import SQLiteStore
from knowledge_sdk.learning.feedback import (
    apply_learning_calibration,
    get_learning_stats,
    record_learning_feedback,
)


class V2LearningLoopTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "kb.sqlite")
        self.store = SQLiteStore(self.db_path)
        self.client = LocalKnowledgeClient(self.store)
        self.actor = Actor("dr_chen", "pharma-demo-tenant", roles=("admin",))
        self.kb = self.client.create_kb(self.actor, "KRAS-G12D", visibility="enterprise")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_l1_l2_l3_self_learning_loop(self) -> None:
        # L1: Record a rejected hypothesis capsule first
        rej = record_learning_feedback(
            self.client,
            actor=self.actor,
            space_id=self.kb.kb_id,
            decision="rejected",
            title="MF-108 甲基化替代路线（驳回）",
            content="MF-108 甲基化路线 hERG 抑制风险偏高，需驳回并改用氯代极性修饰。",
            proposal_id="PROP-2026-101",
            agent_id="bot_medchem_designer",
            actor_name="陈明远 博士",
            role="项目负责人",
            review_note="hERG IC50 仅 1.8 uM，存在心脏毒性风险，驳回。",
            trace_id="trc_learn_001",
            audit_event_id="AUD-LEARN-001",
            molecule_ids=["MF-108"],
        )
        self.assertTrue(rej["ok"])
        self.assertEqual(rej["decision"], "rejected")
        self.assertLess(rej["weight_delta"], 0.0)
        rej_doc_id = rej["capsule_doc_id"]

        # L1 + L2: Record an approved capsule for the same molecule MF-108 -> supersedes previous capsule
        app = record_learning_feedback(
            self.client,
            actor=self.actor,
            space_id=self.kb.kb_id,
            decision="approved",
            title="MF-108 氯代极性修饰方案（批准）",
            content="MF-108 氯代极性修饰可显著降低 hERG 结合并维持 KRAS-G12D 活性。",
            proposal_id="PROP-2026-102",
            agent_id="bot_medchem_designer",
            actor_name="陈明远 博士",
            role="项目负责人",
            review_note="批准并推进至 FTO 核查。",
            trace_id="trc_learn_002",
            audit_event_id="AUD-LEARN-002",
            molecule_ids=["MF-108"],
        )
        self.assertTrue(app["ok"])
        self.assertEqual(app["decision"], "approved")
        self.assertGreater(app["weight_delta"], 0.0)
        self.assertIn(rej_doc_id, app["superseded_doc_ids"])
        app_doc_id = app["capsule_doc_id"]

        # L3: Retrieval weight calibration boosts approved capsule above rejected capsule
        raw_hits = [
            {"doc_id": rej_doc_id, "title": "Rejected", "score": 0.65},
            {"doc_id": app_doc_id, "title": "Approved", "score": 0.55},
        ]
        calibrated = apply_learning_calibration(
            self.client.store, self.actor.org_id, self.kb.kb_id, raw_hits
        )
        self.assertEqual(calibrated[0]["doc_id"], app_doc_id)
        self.assertTrue(calibrated[0]["learning_boost_applied"])
        self.assertGreater(calibrated[0]["score"], calibrated[1]["score"])
        self.assertTrue(calibrated[1]["superseded_by_learning"])

        # Stats telemetry
        stats = get_learning_stats(self.client.store, self.actor.org_id, space_id=self.kb.kb_id)
        self.assertTrue(stats["ok"])
        self.assertEqual(stats["total_capsules"], 2)
        self.assertEqual(stats["approved_count"], 1)
        self.assertEqual(stats["rejected_count"], 1)
        self.assertEqual(stats["calibrated_doc_count"], 2)


if __name__ == "__main__":
    unittest.main()
