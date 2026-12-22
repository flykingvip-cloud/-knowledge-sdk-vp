"""AUTH-V23-INDUSTRY-MODULE-PHARMA-KB-WAVE1: Team A metadata contract (Sync-V23-1) and Legal Hold compliance freeze."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from knowledge_sdk import Actor, LocalKnowledgeClient
from knowledge_sdk.contracts.identity import IdentityPrincipal
from knowledge_sdk.storage.migration_v6 import upgrade_v6
from knowledge_sdk.storage.migration_v7 import schema_version, upgrade_v7
from knowledge_sdk.storage.sqlite_store import SQLiteStore

HTTP = (
    importlib.util.find_spec('fastapi') is not None
    and importlib.util.find_spec('uvicorn') is not None
)
SECRET = 'WAVE23-TEST-ONLY-PSEUDO-SECRET-DO-NOT-USE-REAL'
ISSUER = 'https://gateway.example.invalid'
ROOT = Path(__file__).resolve().parents[2]


def _actor_context(user_id, tenant_id='syn_org_a', *, org_roles=(), roles=(), purpose='read'):
    return dict(
        request_id='wave23-test',
        tenant_id=tenant_id,
        actor=dict(
            issuer=ISSUER,
            subject_id=user_id,
            actor_type='human',
            roles=list(roles),
            department_ids=['dept_rd'],
            ancestor_department_ids=[],
            org_roles=list(org_roles),
            clearance_level='internal',
            clearance_tags=[],
            policy_generation=1,
            session_id='wave23-session',
        ),
        purpose=purpose,
    )


def _v21_headers(tenant_id='syn_org_a', user_id='syn_admin'):
    return {
        'X-V21-Tenant-Id': tenant_id,
        'X-V21-User-Id': user_id,
        'X-V21-Agent-Id': 'syn_agent',
        'X-V21-Trace-Id': 'syn_trace_v23',
        'X-V21-Run-Id': 'syn_run_v23',
        'X-V21-Plan-Id': 'syn_plan_v23',
        'X-V21-Policy-Generation': '1',
    }


def _space_payload(kb_id, *, tenant_id='syn_org_a', owner_user_id='syn_admin', metadata=None):
    return dict(
        kb_id=kb_id,
        tenant_id=tenant_id,
        name=f'Space {kb_id}',
        description='Pharma V23 test space',
        space_type='department',
        visibility='team',
        owner_department_id='dept_rd',
        owner_user_id=owner_user_id,
        governance_tier='l1_agile',
        status='active',
        tags=['pharma_rd'],
        metadata=metadata if metadata is not None else {},
        created_at='2026-12-03T00:00:00Z',
        updated_at='2026-12-03T00:00:00Z',
    )


@unittest.skipUnless(HTTP, 'HTTP extras unavailable')
class V23PharmaContractAndFreezeTests(unittest.TestCase):
    def setUp(self):
        from knowledge_sdk.server.app import create_app
        from tests.foundation.helpers import live

        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        temp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.store = SQLiteStore(Path(temp) / 'wave23.sqlite')
        self.stack.callback(self.store.close)
        self.client = LocalKnowledgeClient(self.store)
        for org in ('syn_org_a', 'syn_org_b'):
            for user, org_roles in (
                ('syn_admin', ('admin',)),
                ('syn_compliance', ('compliance_officer',)),
                ('syn_member', ()),
            ):
                self.store.upsert_principal(
                    IdentityPrincipal(
                        org,
                        user,
                        org_roles=org_roles,
                        department_ids=('dept_rd',),
                        clearance_level='internal',
                    )
                )
        upgrade_v6(self.store, owned_nonproduction=True)
        upgrade_v7(self.store, owned_nonproduction=True)
        self.assertEqual(schema_version(self.store), 7)
        self.app = create_app(
            self.client,
            auth_secret=SECRET,
            enable_ui=False,
            enable_v2=True,
            v2_issuer=ISSUER,
            enable_mcp=False,
        )
        self.base = self.stack.enter_context(live(self.app))

    def wire(self, method, path, payload=None, *, ctx, headers=None, expected=200):
        from knowledge_sdk.server.v2_auth import signed_v2_headers

        raw = (
            json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode()
            if payload is not None
            else b''
        )
        signed_headers = signed_v2_headers(ctx, SECRET, method, path, raw)
        signed_headers.update({'Content-Type': 'application/json'})
        signed_headers.update(headers or {})
        data = raw if method in ('POST', 'PUT', 'PATCH') else None
        req = Request(self.base + path, data=data, method=method, headers=signed_headers)
        try:
            resp = urlopen(req, timeout=15)
        except HTTPError as exc:
            resp = exc
        with resp:
            status = resp.status
            body = json.loads(resp.read().decode('utf-8'))
        self.assertEqual(status, expected, f'{method} {path} returned {status}: {body}')
        return body

    def test_a1_pharma_metadata_validation_and_non_pharma_compatibility(self):
        admin_ctx = _actor_context('syn_admin', 'syn_org_a', org_roles=('admin',))

        # 1. Valid pharma_rd space initializes compliance_freeze = False
        valid_meta = {
            'industry_module': 'pharma_rd',
            'pharma': {
                'pipeline_code': 'OBT-2026_A1',
                'indication': 'NSCLC EGFR-mutated solid tumors',
                'rd_stage': 'ind_nda',
                'confidentiality_tier': 'restricted_gxp',
            },
        }
        created = self.wire(
            'POST',
            '/v2/spaces',
            _space_payload('pharma_ind_01', metadata=valid_meta),
            ctx=admin_ctx,
            expected=200,
        )
        self.assertEqual(created['metadata']['pharma']['compliance_freeze'], False)

        # 2. Invalid cases must fail with HTTP 400 VALIDATION_ERROR
        bad_cases = [
            # bad pipeline_code (lowercase)
            {
                'industry_module': 'pharma_rd',
                'pharma': {
                    'pipeline_code': 'bad_lowercase',
                    'indication': 'Oncology',
                    'rd_stage': 'cmc',
                    'confidentiality_tier': 'internal',
                },
            },
            # empty indication
            {
                'industry_module': 'pharma_rd',
                'pharma': {
                    'pipeline_code': 'OBT-002',
                    'indication': '   ',
                    'rd_stage': 'cmc',
                    'confidentiality_tier': 'internal',
                },
            },
            # invalid rd_stage
            {
                'industry_module': 'pharma_rd',
                'pharma': {
                    'pipeline_code': 'OBT-003',
                    'indication': 'Oncology',
                    'rd_stage': 'marketing',
                    'confidentiality_tier': 'internal',
                },
            },
            # invalid confidentiality_tier
            {
                'industry_module': 'pharma_rd',
                'pharma': {
                    'pipeline_code': 'OBT-004',
                    'indication': 'Oncology',
                    'rd_stage': 'preclinical',
                    'confidentiality_tier': 'top_secret',
                },
            },
            # compliance_freeze=True forbidden on creation
            {
                'industry_module': 'pharma_rd',
                'pharma': {
                    'pipeline_code': 'OBT-005',
                    'indication': 'Oncology',
                    'rd_stage': 'qa_gxp',
                    'confidentiality_tier': 'confidential',
                    'compliance_freeze': True,
                },
            },
        ]
        for idx, meta in enumerate(bad_cases):
            err = self.wire(
                'POST',
                '/v2/spaces',
                _space_payload(f'pharma_bad_{idx}', metadata=meta),
                ctx=admin_ctx,
                expected=400,
            )
            self.assertEqual(err['error']['code'], 'VALIDATION_ERROR')

        # 3. Non-pharma space remains 100% backward compatible
        non_pharma = self.wire(
            'POST',
            '/v2/spaces',
            _space_payload('generic_space_01', metadata={'custom': 'value'}),
            ctx=admin_ctx,
            expected=200,
        )
        self.assertEqual(non_pharma['kb_id'], 'generic_space_01')

    def test_a2_compliance_freeze_enforcement_auth_audit_and_unfreeze(self):
        admin_ctx = _actor_context('syn_admin', 'syn_org_a', org_roles=('admin',))
        member_ctx = _actor_context('syn_member', 'syn_org_a', org_roles=())
        other_tenant_admin = _actor_context('syn_admin', 'syn_org_b', org_roles=('admin',))

        # Create pharma space & ingest an initial document (2 versions for rollback test)
        self.wire(
            'POST',
            '/v2/spaces',
            _space_payload(
                'pharma_cmc_01',
                metadata={
                    'industry_module': 'pharma_rd',
                    'pharma': {
                        'pipeline_code': 'OBT-CMC-01',
                        'indication': 'Autoimmune',
                        'rd_stage': 'cmc',
                        'confidentiality_tier': 'restricted_gxp',
                    },
                },
            ),
            ctx=admin_ctx,
            expected=200,
        )
        doc1 = self.wire(
            'POST',
            '/v2/assets',
            dict(
                kb_id='pharma_cmc_01',
                filename='sop_v1.md',
                content='CMC SOP version 1 manufacturing protocol',
                asset_type='document',
                idempotency_key='',
            ),
            ctx=admin_ctx,
            expected=200,
        )
        doc_id = doc1['doc_id']

        # Reason validation (<4 chars -> 400)
        self.wire(
            'POST',
            '/v2/spaces/pharma_cmc_01:freeze',
            {'reason': 'abc'},
            ctx=admin_ctx,
            expected=400,
        )

        # Cross-tenant admin freeze -> 403
        self.wire(
            'POST',
            '/v2/spaces/pharma_cmc_01:freeze',
            {'reason': 'Cross-tenant attempt must fail'},
            ctx=other_tenant_admin,
            expected=403,
        )

        # Unprivileged member freeze -> 403
        self.wire(
            'POST',
            '/v2/spaces/pharma_cmc_01:freeze',
            {'reason': 'Unprivileged member cannot freeze'},
            ctx=member_ctx,
            expected=403,
        )

        # Authorized admin freezes space -> 200 + audit event
        freeze_res = self.wire(
            'POST',
            '/v2/spaces/pharma_cmc_01:freeze',
            {'reason': 'IND submission package legal hold freeze'},
            ctx=admin_ctx,
            headers=_v21_headers(),
            expected=200,
        )
        self.assertTrue(freeze_res['ok'])
        self.assertTrue(freeze_res['compliance_freeze'])

        # Frozen space blocks POST /v2/assets with HTTP 409 + SPACE_COMPLIANCE_FROZEN
        blocked_ingest = self.wire(
            'POST',
            '/v2/assets',
            dict(
                kb_id='pharma_cmc_01',
                filename='sop_v2.md',
                content='Blocked update during IND freeze',
                asset_type='document',
                idempotency_key='',
            ),
            ctx=admin_ctx,
            headers=_v21_headers(),
            expected=409,
        )
        self.assertEqual(blocked_ingest['error']['code'], 'SPACE_COMPLIANCE_FROZEN')

        # Frozen space blocks POST /v2/assets/{doc_id}:rollback with HTTP 409 + SPACE_COMPLIANCE_FROZEN
        blocked_rb = self.wire(
            'POST',
            f'/v2/assets/{doc_id}:rollback',
            dict(target_version=1),
            ctx=admin_ctx,
            headers=_v21_headers(),
            expected=409,
        )
        self.assertEqual(blocked_rb['error']['code'], 'SPACE_COMPLIANCE_FROZEN')

        # Frozen space still allows read-only GET asset, retrieval:search, and audit/events
        got_asset = self.wire('GET', f'/v2/assets/{doc_id}', ctx=admin_ctx, expected=200)
        self.assertEqual(got_asset['doc_id'], doc_id)

        search_res = self.wire(
            'POST',
            '/v2/retrieval:search',
            dict(
                query='CMC SOP manufacturing',
                mode='keyword',
                limit=5,
                scope=dict(mode='all'),
                filters=dict(tags=[], asset_types=[], lifecycle_states=[]),
                rerank=dict(enabled=False, reranker_id='', top_k=5),
                calibration=dict(enabled=False, min_calibrated_score=0),
            ),
            ctx=admin_ctx,
            expected=200,
        )
        self.assertGreaterEqual(len(search_res['hits']), 1)

        audit_res = self.wire('GET', '/v2/audit/events', ctx=admin_ctx, expected=200)
        self.assertGreaterEqual(audit_res['count'], 1)
        audit_events = self.store.list_audit_events('syn_org_a', limit=50)
        actions = [e.action for e in audit_events]
        self.assertIn('space.compliance_freeze', actions)
        self.assertIn('asset.ingest', actions)
        self.assertIn('asset.rollback', actions)

        # Unfreeze restores write & rollback
        unfreeze_res = self.wire(
            'POST',
            '/v2/spaces/pharma_cmc_01:unfreeze',
            {'reason': 'IND review completed, releasing legal hold'},
            ctx=admin_ctx,
            headers=_v21_headers(),
            expected=200,
        )
        self.assertFalse(unfreeze_res['compliance_freeze'])

        restored_ingest = self.wire(
            'POST',
            '/v2/assets',
            dict(
                kb_id='pharma_cmc_01',
                filename='sop_v2_after_unfreeze.md',
                content='Allowed update after unfreeze',
                asset_type='document',
                idempotency_key='',
            ),
            ctx=admin_ctx,
            expected=200,
        )
        self.assertTrue(restored_ingest['doc_id'])

    def test_a3_frozen_baseline_files_zero_drift(self):
        pg_sha = hashlib.sha256(
            (ROOT / 'src/knowledge_sdk/storage/postgres_schema.sql').read_bytes()
        ).hexdigest()
        golden_sha = hashlib.sha256(
            (ROOT / 'sandbox/v21_reuse_v1/fixtures/w2_interop_golden.json').read_bytes()
        ).hexdigest()
        self.assertTrue(pg_sha.startswith('30a21873'), pg_sha)
        self.assertTrue(golden_sha.startswith('f8033a90'), golden_sha)


if __name__ == '__main__':
    unittest.main()
