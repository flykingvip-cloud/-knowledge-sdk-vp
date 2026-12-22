"""AUTH-V22-A-PR6-DRAFT-ONLY: Multi-KB space visibility & redacted 503 logging."""
from __future__ import annotations

import importlib.util
import json
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from knowledge_sdk import Actor, LocalKnowledgeClient
from knowledge_sdk.contracts.identity import IdentityPrincipal
from knowledge_sdk.storage.migration_v6 import upgrade_v6
from knowledge_sdk.storage.migration_v7 import schema_version, upgrade_v7
from knowledge_sdk.storage.schema_v7 import SchemaV7
from knowledge_sdk.storage.sqlite_store import SQLiteStore

HTTP = (
    importlib.util.find_spec('fastapi') is not None
    and importlib.util.find_spec('uvicorn') is not None
)
SECRET = 'WAVE22-A3-TEST-ONLY-PSEUDO-SECRET-DO-NOT-USE'
ISSUER = 'https://gateway.example.invalid'


def _actor_context(user_id, tenant_id='syn_org_a', agent=None, org_roles=None, request_id='wave22-a3-test'):
    ctx = dict(
        request_id=request_id,
        tenant_id=tenant_id,
        actor=dict(
            issuer=ISSUER, subject_id=user_id, actor_type='human',
            roles=[], department_ids=[], ancestor_department_ids=[],
            org_roles=list(org_roles or []),
            clearance_level='internal', clearance_tags=[], policy_generation=1,
            session_id='wave22-a3-session',
        ),
        purpose='read',
    )
    if agent is not None:
        ctx['agent'] = dict(agent_id=agent, profile_generation=1, task_id='')
    return ctx


@unittest.skipUnless(HTTP, 'HTTP extras unavailable')
class WaveA3SpaceAuthAnd503LogCases(unittest.TestCase):
    def setUp(self):
        from knowledge_sdk.server.app import create_app
        from tests.foundation.helpers import live

        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        temp = self.stack.enter_context(__import__('tempfile').TemporaryDirectory())
        self.store = SQLiteStore(Path(temp) / 'wave22-a3.sqlite')
        self.stack.callback(self.store.close)
        self.client = LocalKnowledgeClient(self.store)
        admin = Actor('syn_admin', 'syn_org_a', org_roles=('admin',), clearance_level='internal', policy_generation='1')
        for user, roles in (('syn_admin', ('admin',)), ('syn_alice', ()), ('syn_bob', ())):
            self.store.upsert_principal(IdentityPrincipal('syn_org_a', user, org_roles=roles, clearance_level='internal'))
        self.client.register_agent_profile(admin, 'syn_beta_agent', max_clearance_level='internal')
        self.client.register_agent_profile(admin, 'syn_other_agent', max_clearance_level='internal')
        self.client.create_kb(admin, 'primary', 'private', kb_id='primary', space_type='personal', owner_user_id='syn_admin')
        upgrade_v6(self.store, owned_nonproduction=True)
        upgrade_v7(self.store, owned_nonproduction=True)
        self.assertEqual(schema_version(self.store), 7)

        self.engine = SchemaV7(self.store)
        self.engine.seed_standard()
        self.engine.create_space('syn_org_a', 'syn_multi_kb_space', 'team', 'syn_alice')
        self.engine.grant_all('syn_org_a', 'syn_multi_kb_space', 'syn_alice')
        self.engine.create_kb('syn_org_a', 'syn_kb_alpha', 'syn_multi_kb_space')
        self.engine.create_kb('syn_org_a', 'syn_kb_beta', 'syn_multi_kb_space')

        self.engine.upsert_agent(
            'syn_org_a', 'syn_beta_agent',
            allowed_space_ids=['syn_multi_kb_space'],
            allowed_kb_ids=['syn_kb_beta'],
            allowed_space_types=['team'],
            deny_personal_spaces=True,
        )
        self.engine.upsert_agent(
            'syn_org_a', 'syn_other_agent',
            allowed_space_ids=['syn_multi_kb_space'],
            allowed_kb_ids=['syn_kb_unrelated'],
            allowed_space_types=['team'],
            deny_personal_spaces=True,
        )
        self.app = create_app(
            self.client, auth_secret=SECRET, enable_ui=False,
            enable_v2=True, v2_issuer=ISSUER, enable_mcp=False,
        )
        self.base = self.stack.enter_context(live(self.app))

    def wire(self, method, path, payload=None, *, ctx=None, expected=200):
        from knowledge_sdk.server.v2_auth import signed_v2_headers

        ctx = _actor_context('syn_alice') if ctx is None else ctx
        raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode() if payload is not None else b''
        signed = signed_v2_headers(ctx, SECRET, method, path, raw)
        signed.update({'Content-Type': 'application/json'})
        data = raw if method in ('POST', 'PUT', 'PATCH') else None
        request = Request(self.base + path, data=data, method=method, headers=signed)
        try:
            response = urlopen(request, timeout=15)
        except HTTPError as exc:
            response = exc
        with response:
            status = response.status
            body = response.read()
        parsed = json.loads(body) if body else None
        self.assertEqual(status, expected, (path, status, parsed))
        return parsed

    def test_multi_kb_space_allows_when_any_kb_is_authorized_and_keeps_single_kb_layer4_ceiling(self):
        beta_ctx = _actor_context('syn_alice', agent='syn_beta_agent')
        space = self.wire('GET', '/v2/spaces/syn_multi_kb_space', ctx=beta_ctx)
        self.assertEqual(space['kb_id'], 'syn_multi_kb_space')

        members = self.wire('GET', '/v2/spaces/syn_multi_kb_space/members', ctx=beta_ctx)
        self.assertEqual(members['space_id'], 'syn_multi_kb_space')

        kbs = self.wire('GET', '/v2/spaces/syn_multi_kb_space/kbs', ctx=beta_ctx)
        self.assertEqual(kbs['space_id'], 'syn_multi_kb_space')

        alpha_decision = self.engine.authorize(
            'syn_org_a', 'syn_alice', 'syn_kb_alpha',
            action='read', agent_id='syn_beta_agent', require_synthetic=False,
        )
        self.assertFalse(alpha_decision.allowed)
        beta_decision = self.engine.authorize(
            'syn_org_a', 'syn_alice', 'syn_kb_beta',
            action='read', agent_id='syn_beta_agent', require_synthetic=False,
        )
        self.assertTrue(beta_decision.allowed)

        other_ctx = _actor_context('syn_alice', agent='syn_other_agent')
        self.wire('GET', '/v2/spaces/syn_multi_kb_space', ctx=other_ctx, expected=403)
        self.wire('GET', '/v2/spaces/syn_multi_kb_space/members', ctx=other_ctx, expected=403)
        self.wire('GET', '/v2/spaces/syn_multi_kb_space/kbs', ctx=other_ctx, expected=403)

    def test_multi_kb_space_preserves_explicit_space_deny(self):
        beta_ctx = _actor_context('syn_alice', agent='syn_beta_agent')
        self.engine.add_deny('syn_org_a', 'user', 'syn_alice', 'space', 'syn_multi_kb_space', 'read')
        self.wire('GET', '/v2/spaces/syn_multi_kb_space', ctx=beta_ctx, expected=403)
        self.wire('GET', '/v2/spaces/syn_multi_kb_space/members', ctx=beta_ctx, expected=403)
        self.wire('GET', '/v2/spaces/syn_multi_kb_space/kbs', ctx=beta_ctx, expected=403)

    def test_multi_kb_space_preserves_frozen_and_archived_gates(self):
        beta_ctx = _actor_context('syn_alice', agent='syn_beta_agent')
        human_ctx = _actor_context('syn_alice')
        for status in ('frozen', 'archived'):
            self.engine.sql(
                'UPDATE ks_v7_space SET status=? WHERE tenant_id=? AND space_id=?',
                (status, 'syn_org_a', 'syn_multi_kb_space'),
            )
            self.wire('GET', '/v2/spaces/syn_multi_kb_space', ctx=beta_ctx, expected=403)
            self.wire('GET', '/v2/spaces/syn_multi_kb_space', ctx=human_ctx, expected=403)

    def test_multi_kb_personal_space_preserves_owner_boundary(self):
        self.engine.create_space('syn_org_a', 'syn_personal_multi', 'personal', 'syn_bob')
        self.engine.grant_all('syn_org_a', 'syn_personal_multi', 'syn_bob')
        self.engine.create_kb('syn_org_a', 'syn_pkb_1', 'syn_personal_multi')
        self.engine.create_kb('syn_org_a', 'syn_pkb_2', 'syn_personal_multi')
        self.engine.grant_all('syn_org_a', 'syn_personal_multi', 'syn_admin')
        admin_ctx = _actor_context('syn_admin', org_roles=['admin'])
        self.wire('GET', '/v2/spaces/syn_personal_multi', ctx=admin_ctx, expected=403)
        self.wire('GET', '/v2/spaces/syn_personal_multi/members', ctx=admin_ctx, expected=403)
        self.wire('GET', '/v2/spaces/syn_personal_multi/kbs', ctx=admin_ctx, expected=403)

        bob_ctx = _actor_context('syn_bob')
        self.assertEqual(self.wire('GET', '/v2/spaces/syn_personal_multi', ctx=bob_ctx)['kb_id'], 'syn_personal_multi')

    def test_503_logs_redacted_exception_without_changing_json_body(self):
        req_id = 'wave22-a3-503-redact'
        ctx = _actor_context('syn_alice', request_id=req_id)
        secret_msg = 'postgresql://pilot_user:TOP_SECRET_PASS_999@db.internal:5432/pilot password=RAW_PW_888'
        with mock.patch.object(self.store, 'list_kbs', side_effect=RuntimeError(secret_msg)):
            with self.assertLogs('knowledge_sdk.server.v2', level='ERROR') as captured:
                res = self.wire('GET', '/v2/spaces', ctx=ctx, expected=503)

        self.assertEqual(
            res,
            {
                'error': {
                    'code': 'BACKEND_UNAVAILABLE',
                    'message': 'Request unavailable',
                    'retryable': True,
                    'request_id': req_id,
                    'details': {},
                }
            },
        )
        joined = '\n'.join(captured.output)
        self.assertIn(req_id, joined)
        self.assertIn('/v2/spaces', joined)
        self.assertIn('[redacted]', joined)
        self.assertNotIn('TOP_SECRET_PASS_999', joined)
        self.assertNotIn('RAW_PW_888', joined)

    def test_ingest_v2_asset_syncs_v7_asset_and_allows_favorite_add_and_list(self):
        alice_ctx = _actor_context('syn_alice')
        bob_ctx = _actor_context('syn_bob')
        space_id = 'syn_alice_ingest_space'
        space_payload = dict(
            kb_id=space_id,
            tenant_id='syn_org_a',
            name='alice ingest space',
            description='wave a4 ingest fav sync',
            space_type='personal',
            visibility='private',
            governance_tier='l1_agile',
            owner_user_id='syn_alice',
            owner_department_id='',
            tags=['wave22'],
            status='active',
            metadata={'origin': 'test'},
            created_at='2026-12-01T00:00:00Z',
            updated_at='2026-12-01T00:00:00Z',
        )
        created_space = self.wire('POST', '/v2/spaces', space_payload, ctx=alice_ctx)
        self.assertEqual(created_space['kb_id'], space_id)

        ingested = self.wire(
            'POST',
            '/v2/assets',
            dict(
                kb_id=space_id,
                content='Wave A4 pharma clinical trial note.',
                filename='wave_a4_note.md',
                asset_type='document',
                idempotency_key='',
            ),
            ctx=alice_ctx,
        )
        doc_id = ingested['doc_id']
        v7_rows = self.engine.sql(
            'SELECT kb_id, resource_kind FROM ks_v7_asset WHERE tenant_id=? AND asset_id=?',
            ('syn_org_a', doc_id),
        )
        self.assertEqual(v7_rows, [(space_id, 'knowledge_file')])

        fav = self.wire('PUT', f'/v2/favorites/{doc_id}', ctx=alice_ctx, expected=200)
        self.assertEqual(fav['target_id'], doc_id)
        self.assertEqual(fav['state'], 'available')

        listed = self.wire('GET', '/v2/favorites', ctx=alice_ctx, expected=200)
        self.assertIn(doc_id, [item['target_id'] for item in listed['items']])

        # Unauthorized user stays 403
        self.wire('PUT', f'/v2/favorites/{doc_id}', ctx=bob_ctx, expected=403)

        # Fallback path for pre-fix documents present in `documents` but missing in `ks_v7_asset`
        alice_actor = Actor('syn_alice', 'syn_org_a', org_roles=(), clearance_level='internal', policy_generation='1')
        legacy_ver = self.client.ingest(alice_actor, space_id, 'Legacy pre-fix doc.', 'legacy.md')
        legacy_doc_id = legacy_ver.doc_id
        self.assertEqual(
            self.engine.sql('SELECT kb_id FROM ks_v7_asset WHERE tenant_id=? AND asset_id=?', ('syn_org_a', legacy_doc_id)),
            [],
        )
        self.wire('PUT', f'/v2/favorites/{legacy_doc_id}', ctx=bob_ctx, expected=403)
        self.assertEqual(
            self.engine.sql('SELECT kb_id FROM ks_v7_asset WHERE tenant_id=? AND asset_id=?', ('syn_org_a', legacy_doc_id)),
            [],
        )
        legacy_fav = self.wire('PUT', f'/v2/favorites/{legacy_doc_id}', ctx=alice_ctx, expected=200)
        self.assertEqual(legacy_fav['state'], 'available')
        self.assertEqual(
            self.engine.sql('SELECT kb_id FROM ks_v7_asset WHERE tenant_id=? AND asset_id=?', ('syn_org_a', legacy_doc_id)),
            [(space_id,)],
        )

    def test_favorites_add_fallback_with_restricted_agent_when_v7_asset_missing(self):
        # Simulate pre-fix document present in `documents` + `ks_v7_kb` but missing in `ks_v7_asset`,
        # accessed by a restricted agent whose allowed_kb_ids includes `syn_kb_beta` (without fine asset_ids).
        admin_actor = Actor('syn_admin', 'syn_org_a', org_roles=('admin', 'manage_org'), department_ids=('syn_dept',), managed_department_ids=('syn_dept',), clearance_level='internal', policy_generation='1')
        alice_actor = Actor('syn_alice', 'syn_org_a', org_roles=(), department_ids=('syn_dept',), clearance_level='internal', policy_generation='1')
        self.store.upsert_principal(IdentityPrincipal('syn_org_a', 'syn_admin', org_roles=('admin', 'manage_org'), department_ids=('syn_dept',), clearance_level='internal'))
        self.store.upsert_principal(IdentityPrincipal('syn_org_a', 'syn_alice', org_roles=(), department_ids=('syn_dept',), clearance_level='internal'))
        self.client.create_kb(admin_actor, 'syn_kb_beta', 'team', kb_id='syn_kb_beta', space_type='department', owner_department_id='syn_dept', owner_user_id='syn_alice')
        legacy_ver = self.client.ingest(admin_actor, 'syn_kb_beta', 'Pre-fix doc in multi-kb team space.', 'beta_legacy.md')
        legacy_doc_id = legacy_ver.doc_id
        self.assertEqual(
            self.engine.sql('SELECT kb_id FROM ks_v7_asset WHERE tenant_id=? AND asset_id=?', ('syn_org_a', legacy_doc_id)),
            [],
        )
        beta_ctx = _actor_context('syn_alice', agent='syn_beta_agent')
        beta_ctx['actor']['department_ids'] = ['syn_dept']
        fav = self.wire('PUT', f'/v2/favorites/{legacy_doc_id}', ctx=beta_ctx, expected=200)
        self.assertEqual(fav['target_id'], legacy_doc_id)
        self.assertEqual(fav['state'], 'available')
        self.assertEqual(
            self.engine.sql('SELECT kb_id FROM ks_v7_asset WHERE tenant_id=? AND asset_id=?', ('syn_org_a', legacy_doc_id)),
            [('syn_kb_beta',)],
        )
