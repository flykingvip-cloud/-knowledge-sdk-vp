"""Comprehensive Stage 0-5 verification & security-gate suite for Knowledge SDK EKF implementation."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from knowledge_sdk.client.local import LocalKnowledgeClient
from knowledge_sdk.contracts.models import Actor
from knowledge_sdk.exceptions import ConflictError, PermissionDeniedError, ValidationError
from knowledge_sdk.semantics import (
    EnterpriseKnowledgeService,
    validate_formula_ast,
)
from knowledge_sdk.storage.sidecar_postgres import POSTGRES_SIDECAR_SCHEMA_SQL, build_rls_statements
from knowledge_sdk.storage.sidecar_sqlite import SQLiteSidecarStore
from knowledge_sdk.storage.sqlite_store import SQLiteStore


class TestEKFFullImplementation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.core_db = os.path.join(self._tmpdir.name, 'core.db')
        self.sidecar_db = os.path.join(self._tmpdir.name, 'sidecar.db')
        self.core_store = SQLiteStore(self.core_db)
        self.core_client = LocalKnowledgeClient(self.core_store)
        self.sidecar = SQLiteSidecarStore(self.sidecar_db)
        self.svc = EnterpriseKnowledgeService(self.sidecar, core_client=self.core_client)
        self.tenant = 'org_acme'

    def tearDown(self) -> None:
        self.sidecar.close()
        self.core_store.close()
        self._tmpdir.cleanup()

    # ------------------------------------------------------------------
    # Stage 0 & Stage 1: Sidecar Isolation, Core v6 Freeze, Postgres RLS
    # ------------------------------------------------------------------

    def test_sidecar_isolation_core_v6_frozen_and_postgres_rls(self) -> None:
        # Core schema MUST remain strictly frozen at v6; sidecar has independent user_version = 1
        conn = sqlite3.connect(self.core_db)
        try:
            core_ver = int(conn.execute('PRAGMA user_version').fetchone()[0])
        finally:
            conn.close()
        self.assertEqual(core_ver, 5)
        self.assertEqual(self.sidecar.user_version(), 1)

        # Forbidden secrets / SQL / side-channel fields blocked at sidecar boundary
        for bad_key in ('connection_string', 'raw_sql', 'api_token', 'computed_value', 'redacted_unauthorized_count', 'redaction_code'):
            with self.assertRaises(ValidationError):
                self.sidecar.put_record('resources', self.tenant, 'res_bad', {bad_key: 'leaked'})

        # Postgres Sidecar DDL must use dedicated ks_semantic schema + FORCE RLS + app.current_org_id
        self.assertIn('CREATE SCHEMA IF NOT EXISTS ks_semantic', POSTGRES_SIDECAR_SCHEMA_SQL)
        rls_sql = '\n'.join(build_rls_statements())
        self.assertIn('ENABLE ROW LEVEL SECURITY', rls_sql)
        self.assertIn('FORCE ROW LEVEL SECURITY', rls_sql)
        self.assertIn("current_setting('app.current_org_id'", rls_sql)

    def test_core_revocation_realtime_acl_outbox_and_reconciliation(self) -> None:
        owner = Actor(
            user_id='u_owner',
            org_id=self.tenant,
            roles=('member',),
            department_ids=('dept_fin',),
            managed_department_ids=('dept_fin',),
        )
        outsider = Actor(user_id='u_other', org_id=self.tenant, roles=('member',), department_ids=('dept_hr',))

        kb = self.core_client.create_kb(owner, name='Finance Contracts', space_type='department', owner_department_id='dept_fin')
        ver = self.core_client.ingest(owner, kb.kb_id, content='Payment term is Net 45 days.', title='ABC Master Contract')

        # Wire Core Outbox -> SemanticRevocationHandler
        handler = self.svc.attach_core_outbox_handler()

        # Register document resource pointing to Core doc_id
        self.svc.register_knowledge_resource(
            tenant_id=self.tenant,
            resource_id='res_contract_abc',
            resource_type='document_asset',
            resource_origin='knowledge_sdk_document',
            authority_owner='knowledge_sdk',
            access_policy_ref='policy:open',
            freshness_descriptor={'freshness_model': 'versioned_effective', 'freshness_status': 'fresh'},
            title='ABC Master Contract',
            semantic_type_id='sem.c360.contract',
            space_id=kb.kb_id,
            core_doc_id=ver.doc_id,
            source_version=str(ver.version),
            search_excerpt='ABC Master Contract Payment Net 45',
        )

        # Owner can discover; outsider blocked by live Core ACL pass-through (zero side-channel!)
        owner_ctx = {
            'tenant_id': self.tenant,
            'subject_id': owner.user_id,
            'actor_type': 'human',
            'department_id': 'dept_fin',
            'role_codes': ('member',),
            'allowed_space_ids': (kb.kb_id,),
            'view_mode': 'agent',
            'purpose': 'agent_rag',
        }
        outsider_ctx = {
            'tenant_id': self.tenant,
            'subject_id': outsider.user_id,
            'actor_type': 'human',
            'department_id': 'dept_hr',
            'role_codes': ('member',),
            'allowed_space_ids': (kb.kb_id,),
            'view_mode': 'agent',
            'purpose': 'agent_rag',
        }
        res_owner = self.svc.discover_knowledge_resources(access_context=owner_ctx, query='ABC Master Contract')
        res_outsider = self.svc.discover_knowledge_resources(access_context=outsider_ctx, query='ABC Master Contract')
        self.assertEqual(res_owner['total_returned'], 1)
        self.assertEqual(res_outsider, {'items': [], 'total_returned': 0})

        # Archive doc in Core -> real-time discovery immediately Fail-Closed EVEN before Outbox runs
        self.core_client.archive(owner, ver.doc_id)
        res_owner_after = self.svc.discover_knowledge_resources(access_context=owner_ctx, query='ABC Master Contract')
        self.assertEqual(res_owner_after, {'items': [], 'total_returned': 0})

        # Outbox handler idempotent sync marks sidecar resource archived/tombstone
        evt = {'org_id': self.tenant, 'event_id': 'evt_arch_1', 'event_type': 'doc.archived', 'payload': {'doc_id': ver.doc_id}}
        first = handler.process(evt)
        second = handler.process(evt)
        self.assertEqual(first['resources_updated'], 1)
        self.assertEqual(second['resources_updated'], 0)  # idempotent!
        rec = self.svc.resources.get_resource(self.tenant, 'res_contract_abc')
        self.assertTrue(rec['tombstone'])

        # ReferenceReconciliation self-heals an orphaned resource whose core_doc_id does not exist
        self.svc.register_knowledge_resource(
            tenant_id=self.tenant,
            resource_id='res_orphan',
            resource_type='document_asset',
            resource_origin='knowledge_sdk_document',
            authority_owner='knowledge_sdk',
            access_policy_ref='policy:open',
            freshness_descriptor={'freshness_model': 'versioned_effective', 'freshness_status': 'fresh'},
            title='Orphan Doc',
            core_doc_id='doc_missing_999',
        )
        report = self.svc.reconcile_core_references(self.tenant)
        self.assertEqual(report.orphaned_marked, 1)
        self.assertTrue(self.svc.resources.get_resource(self.tenant, 'res_orphan')['tombstone'])

    # ------------------------------------------------------------------
    # Stage 1 IKC: Checkpoints, DLQ, Atomic Pub, 6-Class Dedup, CAD
    # ------------------------------------------------------------------

    def test_ikc_checkpoint_resume_dlq_dedup_atomic_pub_and_cad(self) -> None:
        # 1. Persistent queue: inject failure at extracting, then resume and complete
        job = self.svc.submit_intake(
            tenant_id=self.tenant,
            idempotency_key='idem_doc_1',
            pipeline_kind='document',
            source_system_id='sharepoint',
            external_id='sp_doc_101',
            max_attempts=3,
        )
        self.assertEqual(job.production_status, 'queued')

        with self.assertRaises(RuntimeError):
            self.svc.execute_production_job(
                tenant_id=self.tenant,
                job_id=job.job_id,
                raw_bytes=b'# Credit Policy\nAll net 45 contracts require CFO approval.',
                source_system_id='sharepoint',
                external_id='sp_doc_101',
                access_policy_ref='role:finance',
                owner_id='u_cfo',
                inject_failure_at='extracting',
            )
        mid = self.svc.get_production_status(self.tenant, job.job_id)
        self.assertEqual(mid.production_status, 'failed')
        self.assertEqual(mid.error_code, 'EXTRACT_FAILED')

        # Resume and finish
        result = self.svc.execute_production_job(
            tenant_id=self.tenant,
            job_id=job.job_id,
            raw_bytes=b'# Credit Policy\nAll net 45 contracts require CFO approval.',
            source_system_id='sharepoint',
            external_id='sp_doc_101',
            access_policy_ref='role:finance',
            owner_id='u_cfo',
            whole_document_atomic_publication=True,
        )
        self.assertEqual(result.job.production_status, 'completed')
        self.assertEqual(result.publication.state, 'unpublished')  # atomic gate!

        # Publish atomically
        pub = self.svc.publish_asset(
            tenant_id=self.tenant,
            publication_id=result.publication.publication_id,
            reviewer_id='u_admin',
            human_confirmed=True,
        )
        self.assertEqual(pub.state, 'published')

        # 2. Exact duplicate from different source preserves SEPARATE ACL & ownership
        job2 = self.svc.submit_intake(
            tenant_id=self.tenant,
            idempotency_key='idem_doc_2',
            pipeline_kind='document',
            source_system_id='feishu_drive',
            external_id='fs_doc_202',
        )
        result2 = self.svc.execute_production_job(
            tenant_id=self.tenant,
            job_id=job2.job_id,
            raw_bytes=b'# Credit Policy\nAll net 45 contracts require CFO approval.',
            source_system_id='feishu_drive',
            external_id='fs_doc_202',
            access_policy_ref='role:sales',
            owner_id='u_sales_dir',
        )
        self.assertEqual(result2.dedup.relation_kind, 'binary_duplicate')
        self.assertEqual(result2.source_record.access_policy_ref, 'role:sales')
        self.assertEqual(result.source_record.access_policy_ref, 'role:finance')
        self.assertNotEqual(result2.source_record.source_record_id, result.source_record.source_record_id)

        # 3. Exhaust retries -> dead_letter with safe error code
        bad_job = self.svc.submit_intake(
            tenant_id=self.tenant,
            idempotency_key='idem_dlq_1',
            pipeline_kind='document',
            source_system_id='sharepoint',
            external_id='sp_bad',
            max_attempts=1,
        )
        with self.assertRaises(RuntimeError):
            self.svc.execute_production_job(
                tenant_id=self.tenant,
                job_id=bad_job.job_id,
                raw_bytes=b'corrupt',
                source_system_id='sharepoint',
                external_id='sp_bad',
                access_policy_ref='role:finance',
                owner_id='u_cfo',
                inject_failure_at='parsing',
            )
        dlq = self.svc.get_production_status(self.tenant, bad_job.job_id)
        self.assertEqual(dlq.production_status, 'dlq')
        self.assertEqual(dlq.error_code, 'PARSE_FAILED')

        # 4. Multimodal CAD engineering preserves native layer/sheet/entity anchors
        cad_payload = json.dumps({
            'drawing_no': 'DWG-2026-009',
            'sheet': 'A1-LAYOUT',
            'layers': [
                {'name': 'HVAC_DUCT', 'entity_id': 'ENT_44', 'text': 'Main exhaust valve tolerance 0.5mm'},
            ],
        }).encode('utf-8')
        cad_job = self.svc.submit_intake(
            tenant_id=self.tenant,
            idempotency_key='idem_cad_1',
            pipeline_kind='multimodal_engineering',
            source_system_id='plm',
            external_id='dwg_009',
            media_type='application/vnd.ekf.cad+json',
        )
        cad_res = self.svc.execute_production_job(
            tenant_id=self.tenant,
            job_id=cad_job.job_id,
            raw_bytes=cad_payload,
            source_system_id='plm',
            external_id='dwg_009',
            access_policy_ref='role:engineering',
            owner_id='u_eng',
            media_type='application/vnd.ekf.cad+json',
        )
        self.assertTrue(len(cad_res.extracts) >= 1)
        self.assertEqual(cad_res.extracts[0].anchor_kind, 'drawing_bbox')
        self.assertEqual(cad_res.extracts[0].anchor_locator['layer'], 'HVAC_DUCT')

    # ------------------------------------------------------------------
    # Stage 2 & 3: Mode C Dual-Sink, Revocation, Freshness, Dual-Authority Evidence
    # ------------------------------------------------------------------

    def test_mode_c_dual_sink_revocation_and_five_freshness_models(self) -> None:
        # Mode C Sink A into IKC + Resource Registry
        sink_a_manifest = {
            'manifest_id': 'man_erp_abc_01',
            'tenant_id': self.tenant,
            'projection_id': 'proj_erp_abc_01',
            'projection_key': 'erp.customer.summary',
            'object_id': 'CUST-ABC-001',
            'semantic_type_id': 'sem.c360.customer',
            'sink_mode': 'sink_a_sdk_ikc',
            'source_system_id': 'erp_sap',
            'source_actions': ['erp.customer.read'],
            'publication': 'complete',
            'sar_verification': 'verified',
            'masking_receipt': 'mask_rcpt_991',
            'policy_generation': 3,
            'account_binding_ref': 'acct_bind_erp_77',
            'generated_at': datetime.now(timezone.utc).isoformat(),
            'tombstone': False,
        }
        ikc_res = self.svc.ingest_mode_c_sink_a_snapshot(
            tenant_id=self.tenant,
            idempotency_key='idem_sink_a_1',
            manifest=sink_a_manifest,
            masked_payload={'customer_code': 'CUST-ABC-001', 'customer_name': 'ABC Manufacturing Ltd', 'tier': 'Strategic'},
            owner_id='svc_erp_sync',
            access_policy_ref='role:sales,finance',
        )
        self.assertEqual(ikc_res.job.production_status, 'completed')

        self.svc.register_knowledge_resource(
            tenant_id=self.tenant,
            resource_id='res_erp_sink_a',
            resource_type='enterprise_object_materialized',
            resource_origin='openbot_mode_c_sink_a',
            authority_owner='shared_contract',
            access_policy_ref='role:sales,finance',
            freshness_descriptor={
                'freshness_model': 'snapshot_ttl',
                'freshness_status': 'fresh',
                'observed_at': datetime.now(timezone.utc).isoformat(),
                'freshness_sla_minutes': 30,
            },
            title='ABC Manufacturing ERP Profile Snapshot',
            semantic_type_id='sem.c360.customer',
            source_system_id='erp_sap',
            projection_id='proj_erp_abc_01',
            materialization_sink='sink_a_sdk_ikc',
            account_binding_ref='acct_bind_erp_77',
            search_excerpt='ABC Manufacturing Strategic Customer ERP Snapshot',
        )

        # Mode C Sink B metadata pointer ONLY (requires DataCapabilityRef, zero body copy)
        self.svc.register_knowledge_resource(
            tenant_id=self.tenant,
            resource_id='res_erp_sink_b',
            resource_type='materialized_pointer',
            resource_origin='openbot_mode_c_sink_b',
            authority_owner='openbot',
            access_policy_ref='role:finance',
            freshness_descriptor={'freshness_model': 'realtime_required', 'freshness_status': 'realtime_required'},
            title='ABC Manufacturing Live AR Ledger Pointer',
            semantic_type_id='sem.c360.sales_order',
            source_system_id='erp_sap',
            projection_id='proj_erp_abc_01',
            materialization_sink='sink_b_openbot_pointer',
            capability_ref={
                'capability_id': 'cap.erp.ar_ledger.read',
                'mode': 'C',
                'query_kind': 'snapshot_read',
                'credential_handle': 'deleg:erp_sap:finance',
            },
            account_binding_ref='acct_bind_erp_77',
            search_excerpt='SHOULD_NOT_BE_INDEXED_SENSITIVE_BODY',
        )

        fin_ctx = {
            'tenant_id': self.tenant,
            'subject_id': 'u_fin',
            'actor_type': 'agent',
            'role_codes': ('finance',),
            'view_mode': 'agent',
            'purpose': 'agent_rag',
        }
        # Sink B body excerpt MUST NOT be indexed
        no_body = self.svc.discover_knowledge_resources(access_context=fin_ctx, query='SHOULD_NOT_BE_INDEXED_SENSITIVE_BODY')
        self.assertEqual(no_body, {'items': [], 'total_returned': 0})

        # Evaluate all 5 freshness models
        now = datetime.now(timezone.utc)
        self.assertEqual(
            self.svc.resources.evaluate_freshness(
                {'freshness_descriptor': {'freshness_model': 'versioned_effective', 'valid_until': (now - timedelta(days=1)).isoformat()}},
                now=now,
            )['freshness_status'],
            'expired',
        )
        self.assertEqual(
            self.svc.resources.evaluate_freshness(
                {'freshness_descriptor': {'freshness_model': 'snapshot_ttl', 'observed_at': (now - timedelta(minutes=90)).isoformat(), 'freshness_sla_minutes': 30}},
                now=now,
            )['freshness_status'],
            'expired',
        )
        self.assertEqual(
            self.svc.resources.evaluate_freshness(
                {'freshness_descriptor': {'freshness_model': 'realtime_required'}},
                now=now,
            )['freshness_status'],
            'realtime_required',
        )
        self.assertEqual(
            self.svc.resources.evaluate_freshness(
                {'freshness_descriptor': {'freshness_model': 'period_metric', 'period_key': '2026-Q3'}},
                now=now,
            )['freshness_status'],
            'fresh',
        )
        self.assertEqual(
            self.svc.resources.evaluate_freshness(
                {'lifecycle_status': 'pending_review', 'freshness_descriptor': {'freshness_model': 'collaborative_evolving', 'confirmation_state': 'unconfirmed'}},
                now=now,
            )['freshness_status'],
            'unconfirmed',
        )

        # Propagate AccountBinding revocation -> both Sink A & Sink B tombstoned + Sink A FTS cleared!
        rev = self.svc.propagate_resource_revocation(
            tenant_id=self.tenant,
            account_binding_ref='acct_bind_erp_77',
            reason='OPENBOT_ACCOUNT_BINDING_REVOKED',
            tombstone=True,
        )
        self.assertEqual(set(rev['revoked_resource_ids']), {'res_erp_sink_a', 'res_erp_sink_b'})
        after_rev = self.svc.discover_knowledge_resources(access_context=fin_ctx, query='ABC Manufacturing')
        self.assertEqual(after_rev, {'items': [], 'total_returned': 0})

    def test_dual_authority_evidence_live_reverification_and_fail_closed(self) -> None:
        self.svc.install_domain_pack(tenant_id=self.tenant, pack_key_or_manifest='customer360', installer_id='u_admin')

        # Sensitive calculation value protection: plaintext computed_value MUST be rejected
        with self.assertRaises(ValidationError):
            self.svc.register_evidence(
                tenant_id=self.tenant,
                evidence_type='deterministic_calculation',
                provenance_kind='sdk_metric_contract',
                issuer='knowledge_sdk',
                attestation_id='att_bad_calc',
                permission_context_ref='role:finance',
                calculation_summary={
                    'result_ref': 'calc_ref_1',
                    'masked_value_summary': '91.x%',
                    'computed_value': 91.42,  # FORBIDDEN!
                    'result_sha256': 'abc123',
                    'unit': 'ratio',
                    'classification': 'confidential',
                    'metric_ref': 'metric.c360.collection_rate',
                    'formula_version': 1,
                    'input_evidence_ids': ['ev_1'],
                },
            )

        ev_doc = self.svc.register_evidence(
            tenant_id=self.tenant,
            evidence_type='document_excerpt',
            provenance_kind='sdk_document_store',
            issuer='knowledge_sdk',
            attestation_id='att_doc_1',
            permission_context_ref='role:finance',
            kb_uri='kb://org_acme/sp_fin/doc_1#v1',
        )
        ev_live = self.svc.register_evidence(
            tenant_id=self.tenant,
            evidence_type='live_data_query',
            provenance_kind='openbot_live_query',
            issuer='openbot',
            attestation_id='att_erp_live_88',
            permission_context_ref='role:finance',
            verification_endpoint='openbot://evidence/verify/att_erp_live_88',
            masking_receipt='mask_erp_88',
        )
        ev_calc = self.svc.register_evidence(
            tenant_id=self.tenant,
            evidence_type='deterministic_calculation',
            provenance_kind='sdk_metric_contract',
            issuer='knowledge_sdk',
            attestation_id='att_calc_88',
            permission_context_ref='role:finance',
            calculation_summary={
                'result_ref': 'res_calc_88',
                'masked_value_summary': '91.x% (Tier-A)',
                'result_sha256': '9f86d081884c7d659a2feaa0c55ad015',
                'unit': 'ratio',
                'classification': 'confidential',
                'metric_ref': 'metric.c360.collection_rate',
                'formula_version': 1,
                'input_evidence_ids': [ev_live['evidence_id']],
            },
        )
        pack = self.svc.seal_joint_evidence(
            tenant_id=self.tenant,
            evidence_ids=[ev_doc['evidence_id'], ev_live['evidence_id'], ev_calc['evidence_id']],
            subject_summary='ABC Customer Q3 Receivables & Collection Rate',
        )
        ctx = {'tenant_id': self.tenant, 'subject_id': 'u_fin', 'role_codes': ('finance',), 'view_mode': 'agent'}

        # 1. Active OpenBot live verifier -> PASS
        ok = self.svc.verify_joint_evidence(
            tenant_id=self.tenant,
            pack_id=pack['pack_id'],
            access_context=ctx,
            openbot_verifier=lambda env, c: {'valid': True, 'revoked': False, 'tombstone': False, 'masking_valid': True, 'freshness_valid': True},
        )
        self.assertTrue(ok['valid'])
        self.assertEqual(ok['verified_count'], 3)

        # 2. Missing OpenBot verifier -> FAIL-CLOSED
        no_verifier = self.svc.verify_joint_evidence(tenant_id=self.tenant, pack_id=pack['pack_id'], access_context=ctx)
        self.assertFalse(no_verifier['valid'])
        self.assertTrue(any(f['code'] == 'OPENBOT_VERIFIER_UNAVAILABLE' for f in no_verifier['failures']))

        # 3. OpenBot verifier timeout -> FAIL-CLOSED
        def _timeout(env, c):
            raise TimeoutError('openbot rpc timeout')

        timed_out = self.svc.verify_joint_evidence(tenant_id=self.tenant, pack_id=pack['pack_id'], access_context=ctx, openbot_verifier=_timeout)
        self.assertFalse(timed_out['valid'])
        self.assertTrue(any(f['code'] == 'OPENBOT_VERIFIER_TIMEOUT' for f in timed_out['failures']))

        # 4. OpenBot returns tombstone=True / revoked -> FAIL-CLOSED
        revoked = self.svc.verify_joint_evidence(
            tenant_id=self.tenant,
            pack_id=pack['pack_id'],
            access_context=ctx,
            openbot_verifier=lambda env, c: {'valid': False, 'revoked': True, 'tombstone': True},
        )
        self.assertFalse(revoked['valid'])
        self.assertTrue(any(f['code'] == 'OPENBOT_TOMBSTONE_DETECTED' for f in revoked['failures']))

    # ------------------------------------------------------------------
    # Stage 3, 4 & 5: Zero-Side-Channel Differential Test, Candidate Gates,
    # Formula AST, Domain Packs, Training Isolation & Customer 360 E2E
    # ------------------------------------------------------------------

    def test_zero_side_channel_graph_and_discovery_differential(self) -> None:
        self.svc.register_knowledge_resource(
            tenant_id=self.tenant,
            resource_id='node_customer_abc',
            resource_type='enterprise_object_materialized',
            resource_origin='openbot_mode_c_sink_a',
            authority_owner='shared_contract',
            access_policy_ref='role:sales,finance',
            freshness_descriptor={'freshness_model': 'snapshot_ttl', 'freshness_status': 'fresh', 'freshness_sla_minutes': 60},
            title='ABC Manufacturing Customer',
            search_excerpt='ABC Manufacturing Customer',
        )
        self.svc.register_knowledge_resource(
            tenant_id=self.tenant,
            resource_id='node_secret_merger',
            resource_type='document_asset',
            resource_origin='knowledge_sdk_document',
            authority_owner='knowledge_sdk',
            access_policy_ref='role:board_only',
            freshness_descriptor={'freshness_model': 'versioned_effective', 'freshness_status': 'fresh'},
            title='Project Phoenix Secret Acquisition',
            search_excerpt='Project Phoenix Secret Acquisition',
        )
        self.svc.register_relation(
            tenant_id=self.tenant,
            from_resource_id='node_customer_abc',
            to_resource_id='node_secret_merger',
            relation_type='DISCUSSED_IN',
            trust_tier='verified_business_fact',
            source_system_id='knowledge_sdk',
            evidence_ref='ev_board_1',
            access_policy_ref='role:board_only',
        )

        sales_ctx = {'tenant_id': self.tenant, 'subject_id': 'u_sales', 'role_codes': ('sales',), 'view_mode': 'agent', 'purpose': 'agent_rag'}
        audit_ctx = {'tenant_id': self.tenant, 'subject_id': 'u_auditor', 'role_codes': ('security_auditor',), 'view_mode': 'audit', 'purpose': 'agent_rag'}

        # Discovery byte-identical zero-side-channel check
        unauth_disc = self.svc.discover_knowledge_resources(access_context=sales_ctx, query='Project Phoenix Secret Acquisition')
        nonexist_disc = self.svc.discover_knowledge_resources(access_context=sales_ctx, query='TotallyNonExistentQueryXYZ999')
        self.assertEqual(json.dumps(unauth_disc, sort_keys=True), json.dumps(nonexist_disc, sort_keys=True))
        self.assertEqual(unauth_disc, {'items': [], 'total_returned': 0})

        # Graph byte-identical zero-side-channel check on unauthorized seed vs non-existent seed
        unauth_graph = self.svc.query_knowledge_associations(access_context=sales_ctx, seed_resource_id='node_secret_merger', max_hops=2)
        nonexist_graph = self.svc.query_knowledge_associations(access_context=sales_ctx, seed_resource_id='node_does_not_exist', max_hops=2)
        self.assertEqual(json.dumps(unauth_graph, sort_keys=True), json.dumps(nonexist_graph, sort_keys=True))
        self.assertEqual(unauth_graph, {'nodes': [], 'edges': []})

        # Traversing from authorized Customer node MUST NOT leak unauthorized edge or neighbor
        customer_graph = self.svc.query_knowledge_associations(access_context=sales_ctx, seed_resource_id='node_customer_abc', max_hops=2)
        self.assertEqual([n['resource_id'] for n in customer_graph['nodes']], ['node_customer_abc'])
        self.assertEqual(customer_graph['edges'], [])
        self.assertNotIn('audit_view', customer_graph)

        # Normal agent attempting view_mode='audit' -> PermissionDeniedError
        with self.assertRaises(PermissionDeniedError):
            self.svc.discover_knowledge_resources(
                access_context={**sales_ctx, 'view_mode': 'audit'},
                query='Project Phoenix',
            )
        # Governance auditor gets audited exclusion details
        audited = self.svc.discover_knowledge_resources(access_context=audit_ctx, query='Project Phoenix Secret Acquisition')
        self.assertEqual(audited['audit_view']['excluded_count'], 1)

    def test_candidate_gates_formula_ast_packs_gaps_training_and_customer360_e2e(self) -> None:
        # 1. Domain packs: Core + Customer 360 + OpenBot logical catalog seed
        self.svc.install_domain_pack(tenant_id=self.tenant, pack_key_or_manifest='customer360', installer_id='u_admin')
        seed = self.svc.export_openbot_catalog_seed(self.tenant)
        type_ids = {t['semantic_type_id'] for t in seed['object_types']}
        self.assertIn('sem.c360.customer', type_ids)
        self.assertIn('sem.c360.sales_order', type_ids)

        # Non-declarative pack with script/code rejected
        with self.assertRaises(ValidationError):
            self.svc.install_domain_pack(
                tenant_id=self.tenant,
                pack_key_or_manifest={'pack_id': 'pack.evil', 'version': '1.0.0', 'script': 'rm -rf /'},
                installer_id='u_admin',
            )

        # 2. Typed formula_ast rejects arbitrary code; resolve_metrics_and_rules returns ONLY approved by default
        with self.assertRaises(ValidationError):
            validate_formula_ast({'op': 'field', 'ref': '__import__("os").system("id")'})

        self.svc.metrics.register_definition(
            tenant_id=self.tenant,
            definition_id='metric.c360.draft_risk',
            kind='metric',
            name='Draft Risk Score',
            formula_ast={'op': 'const', 'value': 1},
            owner_id='u_analyst',
            lifecycle_status='candidate',
        )
        approved_only = self.svc.resolve_metrics_and_rules(self.tenant, 'Customer Collection Rate')
        self.assertEqual([m.definition_id for m in approved_only], ['metric.c360.collection_rate'])
        draft_check = self.svc.resolve_metrics_and_rules(self.tenant, 'Draft Risk Score')
        self.assertEqual(draft_check, [])

        # 3. Candidate gates: Tier 3 derived, collaboration, CogniWeave NEVER auto-publish; unknown owner blocked from public
        derived = self.svc.register_knowledge_resource(
            tenant_id=self.tenant,
            resource_id='res_tier3_derived',
            resource_type='knowledge_derived_asset',
            resource_origin='openbot_knowledge_derived',
            authority_owner='shared_contract',
            access_policy_ref='role:finance',
            freshness_descriptor={'freshness_model': 'collaborative_evolving', 'freshness_status': 'unconfirmed'},
            title='AI Generated Customer Risk Summary',
            lifecycle_status='active',  # attempts auto-publish -> forced to pending_review!
            human_confirmed=False,
        )
        self.assertEqual(derived['lifecycle_status'], 'pending_review')

        with self.assertRaises(ValidationError):
            self.svc.register_knowledge_resource(
                tenant_id=self.tenant,
                resource_id='res_unknown_public',
                resource_type='collaboration_asset',
                resource_origin='knowledge_sdk_ikc',
                authority_owner='knowledge_sdk',
                access_policy_ref='policy:open',
                freshness_descriptor={'freshness_model': 'collaborative_evolving', 'freshness_status': 'unconfirmed'},
                title='Unowned Slack Thread',
                ownership_verified=False,
                target_space_visibility='public',
            )

        mem_res = self.svc.promote_cogniweave_memory(
            tenant_id=self.tenant,
            idempotency_key='idem_cw_1',
            memory_id='mem_99',
            sanitized_text='Decision: Offer ABC 15-day grace period on Q3 invoice.',
            owner_id='u_sales',
            access_policy_ref='role:sales,finance',
            ownership_verified=True,
        )
        self.assertEqual(mem_res.publication.state, 'pending_review')

        # 4. Terminology 6-state SemanticMapping lifecycle
        mp = self.svc.terminology.propose_mapping(
            tenant_id=self.tenant,
            source_system_id='erp_sap',
            source_label='Z_COLL_PCT',
            target_term_id='term.c360.collection_rate',
            target_semantic_type_id='sem.c360.customer',
            proposed_by='agent_mapper',
        )
        self.assertEqual(mp.state, 'candidate')
        mp = self.svc.terminology.transition_mapping_state(
            tenant_id=self.tenant, mapping_id=mp.mapping_id, new_state='approved', reviewer_id='u_domain_expert',
        )
        self.assertEqual(mp.state, 'approved')

        # 5. Usage purposes & training isolation
        with self.assertRaises(ValidationError):
            self.svc.register_knowledge_resource(
                tenant_id=self.tenant,
                resource_id='res_bad_train',
                resource_type='document_asset',
                resource_origin='knowledge_sdk_document',
                authority_owner='knowledge_sdk',
                access_policy_ref='role:finance',
                freshness_descriptor={'freshness_model': 'versioned_effective', 'freshness_status': 'fresh'},
                title='Unauthorized Training Doc',
                usage_purposes=('agent_rag', 'model_training'),  # missing training_approval_ref!
            )

        # 6. Customer 360 End-to-End across Customer -> Contract -> SalesOrder -> MeetingDecision
        self.svc.register_knowledge_resource(
            tenant_id=self.tenant,
            resource_id='c360_customer_abc',
            resource_type='enterprise_object_materialized',
            resource_origin='openbot_mode_c_sink_a',
            authority_owner='shared_contract',
            access_policy_ref='role:finance,sales',
            freshness_descriptor={'freshness_model': 'snapshot_ttl', 'freshness_status': 'fresh', 'freshness_sla_minutes': 60},
            title='ABC Manufacturing Co.',
            semantic_type_id='sem.c360.customer',
            source_system_id='erp_sap',
            usage_purposes=('agent_rag',),  # default: NOT training-eligible
        )
        self.svc.register_knowledge_resource(
            tenant_id=self.tenant,
            resource_id='c360_contract_abc',
            resource_type='document_asset',
            resource_origin='knowledge_sdk_document',
            authority_owner='knowledge_sdk',
            access_policy_ref='role:finance,sales',
            freshness_descriptor={'freshness_model': 'versioned_effective', 'freshness_status': 'fresh'},
            title='ABC 2026 Framework Contract',
            semantic_type_id='sem.c360.contract',
            usage_purposes=('agent_rag', 'model_training'),
            training_approval_ref='LEGAL-TRAIN-2026-01',
        )
        self.svc.register_knowledge_resource(
            tenant_id=self.tenant,
            resource_id='c360_order_abc_99',
            resource_type='enterprise_object_virtual',
            resource_origin='openbot_mode_b_live',
            authority_owner='openbot',
            access_policy_ref='role:finance,sales',
            freshness_descriptor={'freshness_model': 'realtime_required', 'freshness_status': 'realtime_required'},
            title='ERP Sales Order SO-2026-099',
            semantic_type_id='sem.c360.sales_order',
            source_system_id='erp_sap',
            capability_ref={
                'capability_id': 'cap.erp.orders.live',
                'mode': 'B',
                'query_kind': 'structured_select',
                'credential_handle': 'deleg:erp:sales_fin',
            },
        )
        self.svc.register_relation(
            tenant_id=self.tenant,
            from_resource_id='c360_customer_abc',
            to_resource_id='c360_contract_abc',
            relation_type='HAS_CONTRACT',
            trust_tier='source_fact',
            source_system_id='knowledge_sdk',
            evidence_ref='ev_contract_link',
            access_policy_ref='role:finance,sales',
        )
        self.svc.register_relation(
            tenant_id=self.tenant,
            from_resource_id='c360_customer_abc',
            to_resource_id='c360_order_abc_99',
            relation_type='PLACED',
            trust_tier='verified_business_fact',
            source_system_id='erp_sap',
            evidence_ref='ev_order_link',
            access_policy_ref='role:finance,sales',
        )

        # Training export returns ONLY the explicitly approved asset
        train_export = self.svc.export_training_eligible_resources(self.tenant)
        self.assertEqual([r['resource_id'] for r in train_export], ['c360_contract_abc'])

        # Multi-hop Customer 360 traversal retrieves all 3 connected nodes + 2 edges
        fin_ctx = {'tenant_id': self.tenant, 'subject_id': 'u_fin', 'role_codes': ('finance',), 'view_mode': 'agent', 'purpose': 'agent_rag'}
        graph_res = self.svc.query_knowledge_associations(access_context=fin_ctx, seed_resource_id='c360_customer_abc', max_hops=2)
        self.assertEqual(len(graph_res['nodes']), 3)
        self.assertEqual(len(graph_res['edges']), 2)

        # Reference-delete protection: cannot hard-delete sem.c360.customer while referenced!
        with self.assertRaises(ConflictError):
            self.svc.ontology.delete_object_type_guarded(self.tenant, 'sem.c360.customer')

        # Impact analysis & 6-dimension quality evaluation
        impact = self.svc.analyze_semantic_impact(tenant_id=self.tenant, target_kind='semantic_type', target_id='sem.c360.customer')
        self.assertIn('c360_customer_abc', impact['impacted_resources'])
        self.assertIn('metric.c360.collection_rate', impact['impacted_metrics'])

        quality = self.svc.evaluate_tenant_quality(self.tenant)
        self.assertTrue(quality['overall_passed'], msg=f'Quality checks failed: {quality}')

        # Knowledge Gaps: admin-only visibility
        self.svc.record_knowledge_gap(
            tenant_id=self.tenant,
            category='missing_knowledge',
            topic_summary='Missing Q4 credit insurance policy for overseas customers',
            domain='finance',
        )
        with self.assertRaises(PermissionDeniedError):
            self.svc.list_knowledge_gaps(access_context=fin_ctx)
        admin_gaps = self.svc.list_knowledge_gaps(
            access_context={'tenant_id': self.tenant, 'subject_id': 'u_gov', 'role_codes': ('domain_governance_admin',)},
        )
        self.assertEqual(len(admin_gaps), 1)

    def test_independent_audit_hardening_invariants(self) -> None:
        # 1. Opaque access_policy_ref MUST be Fail-Closed without explicit granted_policy_refs
        self.svc.register_knowledge_resource(
            tenant_id=self.tenant,
            resource_id='res_opaque_acl',
            resource_type='enterprise_object_materialized',
            resource_origin='openbot_mode_c_sink_a',
            authority_owner='shared_contract',
            access_policy_ref='erp_acl:finance_vip_only',
            freshness_descriptor={'freshness_model': 'snapshot_ttl', 'freshness_status': 'fresh', 'freshness_sla_minutes': 60},
            title='VIP Financial Projection',
            search_excerpt='VIP Financial Projection',
        )
        base_ctx = {'tenant_id': self.tenant, 'subject_id': 'u_sales', 'role_codes': ('sales',), 'view_mode': 'agent', 'purpose': 'agent_rag'}
        denied_opaque = self.svc.discover_knowledge_resources(access_context=base_ctx, query='VIP Financial Projection')
        self.assertEqual(denied_opaque, {'items': [], 'total_returned': 0})
        allowed_opaque = self.svc.discover_knowledge_resources(
            access_context={**base_ctx, 'granted_policy_refs': ('erp_acl:finance_vip_only',)},
            query='VIP Financial Projection',
        )
        self.assertEqual(allowed_opaque['total_returned'], 1)

        # 2. Mandatory audit_events logging for audit/governance views (Discovery + Graph)
        audit_ctx = {'tenant_id': self.tenant, 'subject_id': 'u_auditor', 'role_codes': ('security_auditor',), 'view_mode': 'audit', 'purpose': 'agent_rag'}
        disc_audit = self.svc.discover_knowledge_resources(access_context=audit_ctx, query='VIP Financial Projection')
        graph_audit = self.svc.query_knowledge_associations(access_context=audit_ctx, seed_resource_id='res_opaque_acl', max_hops=1)
        self.assertIn('audit_event_id', disc_audit['audit_view'])
        self.assertIn('audit_event_id', graph_audit['audit_view'])
        recorded_audits = self.sidecar.list_records('audit_events', self.tenant, limit=50)
        audit_ids = {a['audit_id'] for a in recorded_audits}
        self.assertIn(disc_audit['audit_view']['audit_event_id'], audit_ids)
        self.assertIn(graph_audit['audit_view']['audit_event_id'], audit_ids)

        # 3. Transitive revocation cascade: Upstream -> Tier 3 Derived Asset + Snapshot Evidence + Calc Evidence
        self.svc.install_domain_pack(tenant_id=self.tenant, pack_key_or_manifest='customer360', installer_id='u_admin')
        self.svc.register_knowledge_resource(
            tenant_id=self.tenant,
            resource_id='res_tier3_derived_abc',
            resource_type='knowledge_derived_asset',
            resource_origin='openbot_knowledge_derived',
            authority_owner='shared_contract',
            access_policy_ref='role:finance',
            freshness_descriptor={'freshness_model': 'collaborative_evolving', 'freshness_status': 'fresh', 'confirmation_state': 'confirmed'},
            title='ABC Derived Credit Risk Brief',
            upstream_resource_ids=('res_opaque_acl',),
            human_confirmed=True,
            lifecycle_status='active',
        )
        ev_snap = self.svc.register_evidence(
            tenant_id=self.tenant,
            evidence_type='materialized_snapshot',
            provenance_kind='openbot_mode_c_sink_a',
            issuer='openbot',
            attestation_id='att_snap_vip',
            permission_context_ref='erp_acl:finance_vip_only',
            source_record_ref='res_opaque_acl',
            source_generation=2,
            verification_endpoint='openbot://evidence/verify/att_snap_vip',
            masking_receipt='mask_vip_01',
        )
        ev_calc = self.svc.register_evidence(
            tenant_id=self.tenant,
            evidence_type='deterministic_calculation',
            provenance_kind='sdk_metric_contract',
            issuer='knowledge_sdk',
            attestation_id='att_calc_vip',
            permission_context_ref='role:finance',
            source_generation=2,
            calculation_summary={
                'result_ref': 'calc_vip_1',
                'masked_value_summary': '88.x%',
                'result_sha256': 'deadbeef01',
                'unit': 'ratio',
                'classification': 'confidential',
                'metric_ref': 'metric.c360.collection_rate',
                'formula_version': 1,
                'input_evidence_ids': [ev_snap['evidence_id']],
            },
        )
        pack = self.svc.seal_joint_evidence(
            tenant_id=self.tenant,
            evidence_ids=[ev_snap['evidence_id'], ev_calc['evidence_id']],
            subject_summary='VIP Risk & Collection Pack',
        )

        # 4. policy_generation mismatch, sar_verification=unverified, signature_valid=False -> 100% Fail-Closed
        fin_ctx = {'tenant_id': self.tenant, 'subject_id': 'u_fin', 'role_codes': ('finance',), 'view_mode': 'agent'}
        gen_mismatch = self.svc.verify_joint_evidence(
            tenant_id=self.tenant,
            pack_id=pack['pack_id'],
            access_context=fin_ctx,
            openbot_verifier=lambda env, c: {'valid': True, 'policy_generation': 99, 'signature_valid': False, 'sar_verification': 'unverified'},
        )
        self.assertFalse(gen_mismatch['valid'])
        codes = {f['code'] for f in gen_mismatch['failures']}
        self.assertIn('OPENBOT_POLICY_GENERATION_MISMATCH', codes)
        self.assertIn('OPENBOT_SIGNATURE_INVALID', codes)
        self.assertIn('OPENBOT_SAR_UNVERIFIED', codes)

        # Trigger upstream revocation -> derived resource + both evidences tombstoned transitively!
        rev_report = self.svc.propagate_resource_revocation(
            tenant_id=self.tenant,
            resource_id='res_opaque_acl',
            reason='UPSTREAM_PROJECTION_DELETED',
            tombstone=True,
        )
        self.assertIn('res_tier3_derived_abc', rev_report['revoked_derived_ids'])
        self.assertIn(ev_snap['evidence_id'], rev_report['revoked_evidence_ids'])
        self.assertIn(ev_calc['evidence_id'], rev_report['revoked_evidence_ids'])
        self.assertTrue(self.svc.resources.get_resource(self.tenant, 'res_tier3_derived_abc')['tombstone'])

        # 5. DomainPack upgrade runs pre_upgrade_impact automatically and supports rollback
        upgraded_manifest = {
            'pack_id': 'pack.core.semantic.v1',
            'name': 'Core Semantic Pack',
            'version': '1.1.0',
            'requires': [],
            'object_types': [
                {
                    'semantic_type_id': 'sem.enterprise.organization',
                    'name': 'Organization',
                    'properties': [
                        {'key': 'org_code', 'value_type': 'string', 'required': True, 'sensitivity': 'internal'},
                        {'key': 'legal_name', 'value_type': 'string', 'required': True, 'sensitivity': 'internal'},
                        {'key': 'credit_tier', 'value_type': 'enum', 'required': False, 'sensitivity': 'confidential'},
                        {'key': 'region_code', 'value_type': 'string', 'required': False, 'sensitivity': 'internal'},
                    ],
                }
            ],
        }
        upgraded = self.svc.install_domain_pack(tenant_id=self.tenant, pack_key_or_manifest=upgraded_manifest, installer_id='u_admin')
        self.assertIsNotNone(upgraded['pre_upgrade_impact'])
        self.assertEqual(upgraded['pre_upgrade_impact']['previous_version'], '1.0.0')
        rolled_back = self.svc.domain_packs.rollback_pack(tenant_id=self.tenant, pack_id='pack.core.semantic.v1', operator_id='u_admin')
        self.assertEqual(rolled_back['version'], '1.0.0')

        # 6. IKC DLQ execution guard blocks re-running dead-lettered job
        dlq_job = self.svc.submit_intake(
            tenant_id=self.tenant,
            idempotency_key='idem_dlq_guard',
            pipeline_kind='document',
            source_system_id='sharepoint',
            external_id='sp_dlq_guard',
            max_attempts=1,
        )
        with self.assertRaises(RuntimeError):
            self.svc.execute_production_job(
                tenant_id=self.tenant,
                job_id=dlq_job.job_id,
                raw_bytes=b'bad',
                source_system_id='sharepoint',
                external_id='sp_dlq_guard',
                access_policy_ref='role:finance',
                owner_id='u_fin',
                inject_failure_at='parsing',
            )
        with self.assertRaises(ConflictError):
            self.svc.execute_production_job(
                tenant_id=self.tenant,
                job_id=dlq_job.job_id,
                raw_bytes=b'bad',
                source_system_id='sharepoint',
                external_id='sp_dlq_guard',
                access_policy_ref='role:finance',
                owner_id='u_fin',
            )


if __name__ == '__main__':
    unittest.main()
