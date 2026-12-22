"""AUTH-V21-11A / DEFECT-P1-R2-A01: Schema v7 space read/write unified bridge."""
from __future__ import annotations

import importlib.util
import json
import unittest
from contextlib import ExitStack
from pathlib import Path

from knowledge_sdk import Actor, LocalKnowledgeClient
from knowledge_sdk.contracts.identity import IdentityPrincipal
from knowledge_sdk.contracts.v2_json import validate
from knowledge_sdk.exceptions import PermissionDeniedError, ValidationError
from knowledge_sdk.storage.migration_v6 import upgrade_v6
from knowledge_sdk.storage.migration_v7 import schema_version, upgrade_v7
from knowledge_sdk.storage.schema_v7 import OFFICIAL_ACTIONS, SchemaV7
from knowledge_sdk.storage.sqlite_store import SQLiteStore
from tests.wave7.test_core_v7_t01_t27_cases import _make_sqlite_v7

HTTP = (
    importlib.util.find_spec('fastapi') is not None
    and importlib.util.find_spec('uvicorn') is not None
)
SECRET = 'WAVE11-TEST-ONLY-PSEUDO-SECRET-DO-NOT-USE-REAL'
ISSUER = 'https://gateway.example.invalid'


def _v2_helpers():
    from knowledge_sdk.server.v2 import (
        enforce_v7_zero_kb_agent_ceiling,
        ensure_v7_tenant_and_principal,
        knowledge_base_from_v7_space,
        mirror_created_v2_space_into_v7,
    )
    return (
        knowledge_base_from_v7_space,
        enforce_v7_zero_kb_agent_ceiling,
        ensure_v7_tenant_and_principal,
        mirror_created_v2_space_into_v7,
    )


def _actor_context(user_id, tenant_id='syn_org_a', agent=None, org_roles=None):
    ctx = dict(
        request_id='wave11-test',
        tenant_id=tenant_id,
        actor=dict(
            issuer=ISSUER, subject_id=user_id, actor_type='human',
            roles=[], department_ids=[], ancestor_department_ids=[],
            org_roles=list(org_roles or []),
            clearance_level='internal', clearance_tags=[], policy_generation=1,
            session_id='wave11-session',
        ),
        purpose='read',
    )
    if agent is not None:
        ctx['agent'] = dict(agent_id=agent, profile_generation=1, task_id='')
    return ctx


@unittest.skipUnless(HTTP, 'HTTP extras unavailable')
class V7SpaceBridgeMappingCases(unittest.TestCase):
    def setUp(self):
        (self.knowledge_base_from_v7_space, _, _, _) = _v2_helpers()

    def test_knowledge_base_mapping_types_status_and_metadata(self):
        cases = (
            ('enterprise', 'enterprise_public', 'enterprise', 'active', 'active'),
            ('team', 'department', 'team', 'frozen', 'archived'),
            ('personal', 'personal', 'private', 'pending_purge', 'archived'),
            ('personal', 'personal', 'private', 'archived', 'archived'),
        )
        for v7_type, v2_type, visibility, v7_status, v2_status in cases:
            item = self.knowledge_base_from_v7_space(
                'p1a1_tenant', 'p1a1_space', v7_type, 'p1a1_user_a', v7_status, name='Shown',
            )
            validate('KnowledgeBase', item)
            self.assertEqual(item['kb_id'], 'p1a1_space')
            self.assertEqual(item['tenant_id'], 'p1a1_tenant')
            self.assertEqual(item['name'], 'Shown')
            self.assertEqual(item['space_type'], v2_type)
            self.assertEqual(item['visibility'], visibility)
            self.assertEqual(item['status'], v2_status)
            self.assertEqual(item['owner_user_id'], 'p1a1_user_a')
            self.assertEqual(item['metadata'], {
                'schema_v7_space': True,
                'v7_space_type': v7_type,
                'v7_status': v7_status,
            })

    def test_mapping_rejects_unknown_v7_space_type(self):
        with self.assertRaises(ValidationError):
            self.knowledge_base_from_v7_space('t', 's', 'unknown', 'u', 'active')


@unittest.skipUnless(HTTP, 'HTTP extras unavailable')
class V7SpaceBridgeStoreCases(unittest.TestCase):
    def setUp(self):
        (_, self.enforce, self.ensure, self.mirror) = _v2_helpers()
        self.store, self.engine = _make_sqlite_v7()
        self.addCleanup(self.store.close)
        self.assertEqual(schema_version(self.store), 7)

    def test_mirror_backfills_non_syn_tenant_and_is_immediately_bindable(self):
        payload = dict(
            kb_id='p1a1_kb_create_20261129T205614',
            tenant_id='p1a1_tenant',
            name='created',
            description='',
            space_type='department',
            visibility='team',
            governance_tier='l1_agile',
            owner_user_id='p1a1_user_a',
            owner_department_id='',
            tags=[],
            status='active',
            metadata={},
            created_at='2026-11-29T12:00:00Z',
            updated_at='2026-11-29T12:00:00Z',
        )
        self.mirror(self.engine, 'p1a1_tenant', payload, 'p1a1_user_a', 'p1a1_user_a')
        tenant = self.engine.sql('SELECT tenant_kind FROM ks_v7_tenant WHERE tenant_id=?', ('p1a1_tenant',))
        self.assertEqual(tenant, [('enterprise',)])
        principal = self.engine.sql(
            'SELECT issuer, subject_id, status FROM ks_v7_principal WHERE tenant_id=? AND user_id=?',
            ('p1a1_tenant', 'p1a1_user_a'),
        )
        self.assertEqual(principal, [('v2:p1a1_tenant', 'p1a1_user_a', 'active')])
        space = self.engine.sql(
            'SELECT space_type, owner_id, status FROM ks_v7_space WHERE tenant_id=? AND space_id=?',
            ('p1a1_tenant', payload['kb_id']),
        )
        self.assertEqual(space, [('team', 'p1a1_user_a', 'active')])
        member = self.engine.sql(
            'SELECT role FROM ks_v7_space_member WHERE tenant_id=? AND space_id=? AND user_id=?',
            ('p1a1_tenant', payload['kb_id'], 'p1a1_user_a'),
        )
        self.assertEqual(member, [('owner',)])
        grants = self.engine.sql(
            'SELECT action, allowed FROM ks_v7_grant WHERE tenant_id=? AND space_id=? AND subject_id=? ORDER BY action',
            ('p1a1_tenant', payload['kb_id'], 'p1a1_user_a'),
        )
        self.assertEqual({row[0] for row in grants}, set(OFFICIAL_ACTIONS))
        self.assertEqual(len(grants), 8)
        self.assertTrue(all(row[1] == 1 for row in grants))
        kb = self.engine.sql(
            'SELECT space_id, home_space_id, archived FROM ks_v7_kb WHERE tenant_id=? AND kb_id=?',
            ('p1a1_tenant', payload['kb_id']),
        )
        self.assertEqual(kb, [(payload['kb_id'], payload['kb_id'], 0)])
        self.mirror(self.engine, 'p1a1_tenant', payload, 'p1a1_user_a', 'p1a1_user_a')
        self.assertEqual(
            self.engine.sql('SELECT count(*) FROM ks_v7_space WHERE tenant_id=? AND space_id=?', ('p1a1_tenant', payload['kb_id'])),
            [(1,)],
        )
        self.engine.attach_kb('p1a1_tenant', payload['kb_id'], payload['kb_id'], require_synthetic=False)

    def test_ensure_principal_is_tenant_scoped_and_idempotent(self):
        self.ensure(self.engine, 'p1a1_tenant', 'p1a1_user_a')
        self.ensure(self.engine, 'p1a1_tenant', 'p1a1_user_a')
        self.ensure(self.engine, 'p1a1_other', 'p1a1_user_a')
        self.assertEqual(
            self.engine.sql('SELECT count(*) FROM ks_v7_principal WHERE user_id=?', ('p1a1_user_a',)),
            [(2,)],
        )

    def test_zero_kb_agent_ceiling_denies_missing_space_and_personal(self):
        self.engine.create_space('syn_org_a', 'syn_empty_team', 'team', 'syn_alice')
        self.engine.grant_all('syn_org_a', 'syn_empty_team', 'syn_alice')
        self.engine.create_space('syn_org_a', 'syn_empty_personal', 'personal', 'syn_alice')
        self.engine.grant_all('syn_org_a', 'syn_empty_personal', 'syn_alice')
        self.engine.upsert_agent(
            'syn_org_a', 'syn_ceiling_agent',
            allowed_space_ids=['syn_empty_personal'],
            allowed_space_types=['personal', 'team'],
            deny_personal_spaces=True,
        )
        with self.assertRaises(PermissionDeniedError):
            self.enforce(self.engine, 'syn_org_a', 'syn_empty_team', 'team', 'syn_ceiling_agent')
        with self.assertRaises(PermissionDeniedError):
            self.enforce(self.engine, 'syn_org_a', 'syn_empty_personal', 'personal', 'syn_ceiling_agent')
        with self.assertRaises(PermissionDeniedError):
            self.enforce(self.engine, 'syn_org_a', 'syn_empty_team', 'team', 'syn_missing_agent')
        self.enforce(self.engine, 'syn_org_a', 'syn_empty_team', 'team', None)
        self.engine.upsert_agent(
            'syn_org_a', 'syn_ok_agent',
            allowed_space_ids=['syn_empty_team'],
            allowed_space_types=['team'],
            deny_personal_spaces=False,
        )
        self.enforce(self.engine, 'syn_org_a', 'syn_empty_team', 'team', 'syn_ok_agent')


@unittest.skipUnless(HTTP, 'HTTP extras unavailable')
class V7SpaceBridgeHttpCases(unittest.TestCase):
    def setUp(self):
        from knowledge_sdk.server.app import create_app
        from tests.foundation.helpers import live
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        temp = self.stack.enter_context(__import__('tempfile').TemporaryDirectory())
        self.store = SQLiteStore(Path(temp) / 'wave11.sqlite')
        self.stack.callback(self.store.close)
        self.client = LocalKnowledgeClient(self.store)
        admin = Actor('syn_admin', 'syn_org_a', org_roles=('admin',), clearance_level='internal', policy_generation='1')
        for org in ('syn_org_a', 'syn_org_b'):
            for user, roles in (('syn_admin', ('admin',)), ('syn_alice', ()), ('syn_employee', ()), ('syn_bob', ())):
                self.store.upsert_principal(IdentityPrincipal(org, user, org_roles=roles, clearance_level='internal'))
        self.client.register_agent_profile(admin, 'syn_agent', allowed_kb_ids=('primary',), max_clearance_level='internal')
        self.client.register_agent_profile(admin, 'syn_ceiling_agent', max_clearance_level='internal')
        self.client.create_kb(admin, 'primary', 'private', kb_id='primary', space_type='personal', owner_user_id='syn_admin')
        upgrade_v6(self.store, owned_nonproduction=True)
        upgrade_v7(self.store, owned_nonproduction=True)
        self.assertEqual(schema_version(self.store), 7)
        self.engine = SchemaV7(self.store)
        self.engine.seed_standard()
        self.engine.create_space('syn_org_a', 'syn_empty_team', 'team', 'syn_alice')
        self.engine.grant_all('syn_org_a', 'syn_empty_team', 'syn_alice')
        self.engine.create_space('syn_org_b', 'syn_unique_b', 'team', 'syn_alice')
        self.engine.grant_all('syn_org_b', 'syn_unique_b', 'syn_alice')
        self.engine.upsert_agent(
            'syn_org_a', 'syn_ceiling_agent',
            allowed_space_ids=['syn_group_a'],
            allowed_space_types=['team'],
            deny_personal_spaces=True,
        )
        self.app = create_app(
            self.client, auth_secret=SECRET, enable_ui=False,
            enable_v2=True, v2_issuer=ISSUER, enable_mcp=False,
        )
        self.base = self.stack.enter_context(live(self.app))
        self.admin = admin

    def wire(self, method, path, payload=None, *, ctx=None, headers=None, expected=200, force_body=False):
        from urllib.error import HTTPError
        from urllib.request import Request, urlopen
        from knowledge_sdk.server.v2_auth import signed_v2_headers
        ctx = _actor_context('syn_alice') if ctx is None else ctx
        raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode() if payload is not None else b''
        signed = signed_v2_headers(ctx, SECRET, method, path, raw)
        signed.update({'Content-Type': 'application/json'})
        signed.update(headers or {})
        data = raw if method in ('POST', 'PUT', 'PATCH') or force_body else None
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

    def test_v7_spaces_are_visible_via_list_and_get(self):
        listed = self.wire('GET', '/v2/spaces')
        ids = {item['kb_id']: item for item in listed}
        self.assertIn('syn_group_a', ids)
        self.assertIn('syn_enterprise', ids)
        self.assertIn('syn_empty_team', ids)
        group = ids['syn_group_a']
        validate('KnowledgeBase', group)
        self.assertEqual(group['space_type'], 'department')
        self.assertEqual(group['visibility'], 'team')
        self.assertEqual(group['status'], 'active')
        self.assertEqual(group['metadata']['schema_v7_space'], True)
        self.assertEqual(group['metadata']['v7_space_type'], 'team')
        self.assertEqual(group['metadata']['v7_status'], 'active')
        fetched = self.wire('GET', '/v2/spaces/syn_group_a')
        self.assertEqual(fetched['kb_id'], 'syn_group_a')
        self.assertEqual(fetched['space_type'], 'department')
        self.assertEqual(fetched['metadata']['schema_v7_space'], True)
        empty = self.wire('GET', '/v2/spaces/syn_empty_team')
        self.assertEqual(empty['kb_id'], 'syn_empty_team')
        self.assertEqual(empty['metadata']['schema_v7_space'], True)

    def test_create_is_immediately_get_members_and_bindable(self):
        ctx = _actor_context('syn_admin', org_roles=['admin'])
        payload = dict(
            kb_id='p1a1_kb_create_wave11',
            tenant_id='syn_org_a',
            name='wave11 created',
            description='created by bridge',
            space_type='personal',
            visibility='private',
            governance_tier='l1_agile',
            owner_user_id='syn_admin',
            owner_department_id='',
            tags=['wave11'],
            status='active',
            metadata={'origin': 'test'},
            created_at='2026-11-29T12:00:00Z',
            updated_at='2026-11-29T12:00:00Z',
        )
        created = self.wire('POST', '/v2/spaces', payload, ctx=ctx)
        self.assertEqual(created['kb_id'], 'p1a1_kb_create_wave11')
        self.assertEqual(created['name'], 'wave11 created')
        fetched = self.wire('GET', '/v2/spaces/p1a1_kb_create_wave11', ctx=ctx)
        self.assertEqual(fetched['kb_id'], 'p1a1_kb_create_wave11')
        self.assertEqual(fetched['description'], 'created by bridge')
        listed = self.wire('GET', '/v2/spaces', ctx=ctx)
        self.assertTrue(any(item['kb_id'] == 'p1a1_kb_create_wave11' for item in listed))
        members = self.wire('GET', '/v2/spaces/p1a1_kb_create_wave11/members', ctx=ctx)
        self.assertEqual(members['space_id'], 'p1a1_kb_create_wave11')
        self.assertIn({'user_id': 'syn_admin', 'role': 'owner'}, members['items'])
        bound = self.wire(
            'POST', '/v2/spaces/p1a1_kb_create_wave11/kbs:bind',
            {'kb_id': 'p1a1_kb_create_wave11'}, ctx=ctx,
        )
        self.assertEqual(bound, {'ok': True, 'space_id': 'p1a1_kb_create_wave11', 'kb_id': 'p1a1_kb_create_wave11'})
        space = self.engine.sql(
            'SELECT space_type, owner_id FROM ks_v7_space WHERE tenant_id=? AND space_id=?',
            ('syn_org_a', 'p1a1_kb_create_wave11'),
        )
        self.assertEqual(space, [('personal', 'syn_admin')])

    def test_enterprise_admin_cannot_read_or_list_employee_personal_space(self):
        admin = _actor_context('syn_admin', org_roles=['admin'])
        listed = self.wire('GET', '/v2/spaces', ctx=admin)
        ids = {item['kb_id'] for item in listed}
        self.assertNotIn('syn_private', ids)
        denied = self.wire('GET', '/v2/spaces/syn_private', ctx=admin, expected=403)
        self.assertEqual(denied['error']['code'], 'PERMISSION_DENIED')
        self.assertNotIn('syn_employee', json.dumps(denied))
        owner = _actor_context('syn_employee')
        fetched = self.wire('GET', '/v2/spaces/syn_private', ctx=owner)
        self.assertEqual(fetched['kb_id'], 'syn_private')
        self.assertEqual(fetched['space_type'], 'personal')
        self.assertEqual(fetched['visibility'], 'private')
        owned_list = self.wire('GET', '/v2/spaces', ctx=owner)
        self.assertIn('syn_private', {item['kb_id'] for item in owned_list})

    def test_cross_tenant_space_is_isolated(self):
        alice_a = _actor_context('syn_alice', tenant_id='syn_org_a')
        listed = self.wire('GET', '/v2/spaces', ctx=alice_a)
        ids = {item['kb_id'] for item in listed}
        self.assertNotIn('syn_unique_b', ids)
        missing = self.wire('GET', '/v2/spaces/syn_unique_b', ctx=alice_a, expected=404)
        self.assertEqual(missing['error']['code'], 'RESOURCE_NOT_FOUND')
        alice_b = _actor_context('syn_alice', tenant_id='syn_org_b')
        fetched = self.wire('GET', '/v2/spaces/syn_unique_b', ctx=alice_b)
        self.assertEqual(fetched['kb_id'], 'syn_unique_b')
        self.assertEqual(fetched['tenant_id'], 'syn_org_b')

    def test_zero_kb_space_is_denied_by_agent_ceiling(self):
        owner = _actor_context('syn_alice')
        self.wire('GET', '/v2/spaces/syn_empty_team', ctx=owner)
        members = self.wire('GET', '/v2/spaces/syn_empty_team/members', ctx=owner)
        self.assertIn({'user_id': 'syn_alice', 'role': 'owner'}, members['items'])
        agent_ctx = _actor_context('syn_alice', agent='syn_ceiling_agent')
        denied = self.wire('GET', '/v2/spaces/syn_empty_team', ctx=agent_ctx, expected=403)
        self.assertEqual(denied['error']['code'], 'PERMISSION_DENIED')
        self.wire('GET', '/v2/spaces/syn_empty_team/members', ctx=agent_ctx, expected=403)
        listed = self.wire('GET', '/v2/spaces', ctx=agent_ctx)
        self.assertNotIn('syn_empty_team', {item['kb_id'] for item in listed})

    def test_bind_unauthorized_kb_returns_403_not_400(self):
        # DEFECT-P1-R2-A02: binding a KB whose home is another space must not
        # surface attach_kb ATTACH_HOME_MISMATCH as 400 VALIDATION_ERROR.
        denied = self.wire(
            'POST', '/v2/spaces/syn_group_a/kbs:bind',
            {'kb_id': 'syn_group_b_kb'}, expected=403,
        )
        self.assertEqual(denied['error']['code'], 'PERMISSION_DENIED')
        self.assertEqual(denied['error']['message'], 'Request unavailable')
        self.assertNotIn('ATTACH_HOME_MISMATCH', json.dumps(denied))
        self.assertNotIn('VALIDATION_ERROR', json.dumps(denied))
        # A personal-home KB is likewise 403, with no owner leak.
        personal = self.wire(
            'POST', '/v2/spaces/syn_group_a/kbs:bind',
            {'kb_id': 'syn_private_kb'}, expected=403,
        )
        self.assertEqual(personal['error']['code'], 'PERMISSION_DENIED')
        self.assertNotIn('syn_employee', json.dumps(personal))

    def test_restricted_agent_cannot_see_dual_written_space_outside_profile(self):
        # DEFECT-P1-R3-A01: v6 check_space must not bypass the v7 agent ceiling
        # on a dual-written newly created space that is absent from the profile.
        owner = _actor_context('syn_admin', org_roles=['admin'])
        space_id = 'syn_dual_denied_wave12'
        payload = dict(
            kb_id=space_id,
            tenant_id='syn_org_a',
            name='wave12 denied slot',
            description='dual-written space outside agent profile',
            space_type='personal',
            visibility='private',
            governance_tier='l1_agile',
            owner_user_id='syn_admin',
            owner_department_id='',
            tags=['wave12'],
            status='active',
            metadata={'origin': 'test'},
            created_at='2026-11-29T12:00:00Z',
            updated_at='2026-11-29T12:00:00Z',
        )
        created = self.wire('POST', '/v2/spaces', payload, ctx=owner)
        self.assertEqual(created['kb_id'], space_id)
        self.assertTrue(
            self.engine.sql(
                'SELECT space_id FROM ks_v7_space WHERE tenant_id=? AND space_id=?',
                ('syn_org_a', space_id),
            )
        )
        self.assertEqual(self.wire('GET', '/v2/spaces/' + space_id, ctx=owner)['kb_id'], space_id)
        restricted = _actor_context('syn_admin', org_roles=['admin'], agent='syn_ceiling_agent')
        listed = self.wire('GET', '/v2/spaces', ctx=restricted)
        self.assertNotIn(space_id, {item['kb_id'] for item in listed})
        denied_get = self.wire('GET', '/v2/spaces/' + space_id, ctx=restricted, expected=403)
        self.assertEqual(denied_get['error']['code'], 'PERMISSION_DENIED')
        denied_members = self.wire('GET', '/v2/spaces/' + space_id + '/members', ctx=restricted, expected=403)
        self.assertEqual(denied_members['error']['code'], 'PERMISSION_DENIED')

    def test_pre_registered_slot_is_visible_after_create(self):
        # Positive: an Agent with the slot ID already in allowed_space_ids and
        # allowed_kb_ids can list, get, and members.list it after creating it.
        slot_id = 'syn_slot_wave12'
        self.client.register_agent_profile(self.admin, 'syn_slot_agent', max_clearance_level='internal')
        self.engine.upsert_agent(
            'syn_org_a', 'syn_slot_agent',
            allowed_space_ids=[slot_id],
            allowed_kb_ids=[slot_id],
            allowed_space_types=['personal', 'team'],
            deny_personal_spaces=False,
        )
        agent_ctx = _actor_context('syn_admin', org_roles=['admin'], agent='syn_slot_agent')
        payload = dict(
            kb_id=slot_id,
            tenant_id='syn_org_a',
            name='wave12 pre-registered slot',
            description='slot id pre-registered on agent profile',
            space_type='personal',
            visibility='private',
            governance_tier='l1_agile',
            owner_user_id='syn_admin',
            owner_department_id='',
            tags=['wave12'],
            status='active',
            metadata={'origin': 'test'},
            created_at='2026-11-29T12:00:00Z',
            updated_at='2026-11-29T12:00:00Z',
        )
        created = self.wire('POST', '/v2/spaces', payload, ctx=agent_ctx)
        self.assertEqual(created['kb_id'], slot_id)
        listed = self.wire('GET', '/v2/spaces', ctx=agent_ctx)
        self.assertIn(slot_id, {item['kb_id'] for item in listed})
        fetched = self.wire('GET', '/v2/spaces/' + slot_id, ctx=agent_ctx)
        self.assertEqual(fetched['kb_id'], slot_id)
        members = self.wire('GET', '/v2/spaces/' + slot_id + '/members', ctx=agent_ctx)
        self.assertEqual(members['space_id'], slot_id)
        self.assertIn({'user_id': 'syn_admin', 'role': 'owner'}, members['items'])
