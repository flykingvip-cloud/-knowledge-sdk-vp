"""AUTH-V21-10A / DEFECT-P1-A02: official /v2/favorites HTTP, 7-key persistence, CLI flags."""
from __future__ import annotations

import importlib.util
import json
import os
import unittest
from contextlib import ExitStack
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from knowledge_sdk import Actor, LocalKnowledgeClient
from knowledge_sdk.contracts.identity import IdentityPrincipal
from knowledge_sdk.storage.migration_v6 import upgrade_v6
from knowledge_sdk.storage.migration_v7 import schema_version, upgrade_v7
from knowledge_sdk.storage.schema_v7 import SchemaV7
from knowledge_sdk.storage.sqlite_store import SQLiteStore
from tests.wave7.test_core_v7_t01_t27_cases import _make_sqlite_v7

HTTP = (
    importlib.util.find_spec('fastapi') is not None
    and importlib.util.find_spec('uvicorn') is not None
)
SECRET = 'WAVE10-TEST-ONLY-PSEUDO-SECRET-DO-NOT-USE-REAL'
ISSUER = 'https://gateway.example.invalid'
V21_HEADERS = {
    'X-V21-Tenant-Id': 'syn_org_a',
    'X-V21-User-Id': 'syn_alice',
    'X-V21-Agent-Id': 'syn_agent',
    'X-V21-Trace-Id': 'syn_trace',
    'X-V21-Run-Id': 'syn_run',
    'X-V21-Plan-Id': 'syn_plan',
    'X-V21-Policy-Generation': '1',
}


def _alice_context(agent=None):
    ctx = dict(
        request_id='wave10-test',
        tenant_id='syn_org_a',
        actor=dict(
            issuer=ISSUER, subject_id='syn_alice', actor_type='human',
            roles=[], department_ids=[], ancestor_department_ids=[], org_roles=[],
            clearance_level='internal', clearance_tags=[], policy_generation=1,
            session_id='wave10-session',
        ),
        purpose='read',
    )
    if agent is not None:
        ctx['agent'] = dict(agent_id=agent, profile_generation=1, task_id='')
    return ctx



def _actor_context(user_id, tenant_id='syn_org_a'):
    return dict(
        request_id='wave10-test',
        tenant_id=tenant_id,
        actor=dict(
            issuer=ISSUER, subject_id=user_id, actor_type='human',
            roles=[], department_ids=[], ancestor_department_ids=[], org_roles=[],
            clearance_level='internal', clearance_tags=[], policy_generation=1,
            session_id='wave10-session',
        ),
        purpose='read',
    )


class SchemaV7FavoriteStoreCases(unittest.TestCase):
    def setUp(self):
        self.store, self.s = _make_sqlite_v7()
        self.addCleanup(self.store.close)

    def test_remove_list_and_unauthorized_filtering(self):
        listed = self.s.list_favorites('syn_org_a', 'syn_alice')
        states = {item['target_id']: item['state'] for item in listed}
        self.assertEqual(states.get('syn_group_a_asset'), 'available')
        self.assertEqual(states.get('syn_group_a_kb'), 'available')
        self.assertNotIn('syn_private_asset', states)
        hidden = self.s.list_favorites('syn_org_a', 'syn_alice', include_unavailable=True)
        self.assertTrue(any(item['target_id'] in ('syn_group_a_asset', 'syn_group_a_kb') and item['state'] == 'available' for item in hidden))
        self.s.add_favorite('syn_org_a', 'syn_alice', 'asset', 'syn_private_asset')
        filtered = self.s.list_favorites('syn_org_a', 'syn_alice')
        self.assertFalse(any(item['target_id'] == 'syn_private_asset' for item in filtered))
        shown = self.s.list_favorites('syn_org_a', 'syn_alice', include_unavailable=True)
        private = [item for item in shown if item['target_id'] == 'syn_private_asset']
        self.assertEqual(len(private), 1)
        self.assertEqual(set(private[0]), {'target_type', 'target_id', 'state'})
        self.assertEqual(private[0]['state'], 'unavailable')
        team = self.s.list_favorites('syn_org_a', 'syn_alice', space_id='syn_group_a')
        self.assertTrue(team)
        self.assertTrue(all(item['state'] == 'available' for item in team))
        self.s.remove_favorite('syn_org_a', 'syn_alice', 'asset', 'syn_group_a_asset')
        after = {item['target_id'] for item in self.s.list_favorites('syn_org_a', 'syn_alice')}
        self.assertNotIn('syn_group_a_asset', after)
        self.s.remove_favorite('syn_org_a', 'syn_alice', 'asset', 'syn_group_a_asset')

    def test_add_favorite_still_requires_synthetic_ids_by_default(self):
        from knowledge_sdk.storage.schema_v7 import SchemaV7Error
        with self.assertRaises(SchemaV7Error):
            self.s.add_favorite('enterprise-a', 'owner', 'asset', 'doc-1', require_synthetic=True)


@unittest.skipUnless(HTTP, 'HTTP extras unavailable')
class V2FavoritesHttpCases(unittest.TestCase):
    def setUp(self):
        from knowledge_sdk.server.app import create_app
        from tests.foundation.helpers import live
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        temp = self.stack.enter_context(__import__('tempfile').TemporaryDirectory())
        self.store = SQLiteStore(Path(temp) / 'wave10.sqlite')
        self.stack.callback(self.store.close)
        self.client = LocalKnowledgeClient(self.store)
        admin = Actor('syn_admin', 'syn_org_a', org_roles=('admin',), clearance_level='internal', policy_generation='1')
        alice = Actor('syn_alice', 'syn_org_a', clearance_level='internal', policy_generation='1')
        for user, roles in (('syn_admin', ('admin',)), ('syn_alice', ()), ('syn_employee', ())):
            self.store.upsert_principal(IdentityPrincipal('syn_org_a', user, org_roles=roles, clearance_level='internal'))
        self.client.register_agent_profile(admin, 'syn_agent', allowed_kb_ids=('primary',), max_clearance_level='internal')
        self.client.create_kb(admin, 'primary', 'private', kb_id='primary', space_type='personal', owner_user_id='syn_admin')
        upgrade_v6(self.store, owned_nonproduction=True)
        upgrade_v7(self.store, owned_nonproduction=True)
        self.assertEqual(schema_version(self.store), 7)
        self.engine = SchemaV7(self.store)
        self.engine.seed_standard()
        self.app = create_app(
            self.client, auth_secret=SECRET, enable_ui=False,
            enable_v2=True, v2_issuer=ISSUER, enable_mcp=False,
        )
        self.base = self.stack.enter_context(live(self.app))
        self.admin = admin
        self.alice = alice

    def wire(self, method, path, payload=None, *, ctx=None, headers=None, expected=200, force_body=False):
        from knowledge_sdk.server.v2_auth import signed_v2_headers
        ctx = _alice_context() if ctx is None else ctx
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
            self.assertEqual(response.headers.get('Cache-Control'), 'no-store')
        parsed = json.loads(body) if body else None
        self.assertEqual(status, expected, (path, status, parsed))
        return parsed

    def _events(self):
        return self.store._execute(
            "SELECT kind, detail FROM ks_v7_security_event WHERE kind='v21_trace' ORDER BY seq"
        )

    def test_favorites_add_list_acl_filter_and_remove(self):
        added = self.wire('PUT', '/v2/favorites/syn_group_a_asset')
        self.assertEqual(added['target_type'], 'asset')
        self.assertEqual(added['target_id'], 'syn_group_a_asset')
        self.assertEqual(added['state'], 'available')
        listed = self.wire('GET', '/v2/favorites')
        ids = {item['target_id'] for item in listed['items'] if item['state'] == 'available'}
        self.assertIn('syn_group_a_asset', ids)
        self.assertNotIn('syn_private_asset', ids)
        self.wire('PUT', '/v2/favorites/syn_private_asset', expected=403)
        self.wire('PUT', '/v2/favorites/syn_group_a_asset', payload={'body': 'secret'}, expected=400)
        # Idempotent add of an already-favorited authorized asset.
        self.wire('PUT', '/v2/favorites/syn_group_a_asset')
        # After revoke, list filters the item; delete still succeeds.
        self.engine.revoke('syn_org_a', 'syn_group_a', 'syn_alice')
        listed = self.wire('GET', '/v2/favorites')
        self.assertFalse(any(item['target_id'] == 'syn_group_a_asset' and item['state'] == 'available' for item in listed['items']))
        hidden = self.wire('GET', '/v2/favorites?include_unavailable=true')
        privateish = [item for item in hidden['items'] if item['target_id'] == 'syn_group_a_asset']
        self.assertEqual(len(privateish), 1)
        self.assertEqual(privateish[0]['state'], 'unavailable')
        self.assertEqual(set(privateish[0]), {'target_type', 'target_id', 'state'})
        removed = self.wire('DELETE', '/v2/favorites/syn_group_a_asset')
        self.assertEqual(removed['ok'], True)
        self.wire('DELETE', '/v2/favorites/syn_group_a_asset')

    def test_seven_key_headers_persist_on_spaces_and_favorites(self):
        before = len(self._events())
        self.wire('GET', '/v2/spaces', headers=V21_HEADERS)
        self.wire('GET', '/v2/favorites', headers=V21_HEADERS)
        self.wire('PUT', '/v2/favorites/syn_group_a_asset', headers=V21_HEADERS)
        rows = self._events()
        self.assertGreaterEqual(len(rows) - before, 3)
        details = [json.loads(detail) for kind, detail in rows[before:]]
        paths = {item['path'] for item in details}
        self.assertIn('/v2/spaces', paths)
        self.assertIn('/v2/favorites', paths)
        self.assertIn('/v2/favorites/{asset_id}', paths)
        for item in details:
            for key in ('tenant_id', 'user_id', 'agent_id', 'trace_id', 'run_id', 'plan_id', 'policy_generation'):
                self.assertEqual(item[key], {
                    'tenant_id': 'syn_org_a', 'user_id': 'syn_alice', 'agent_id': 'syn_agent',
                    'trace_id': 'syn_trace', 'run_id': 'syn_run', 'plan_id': 'syn_plan',
                    'policy_generation': '1',
                }[key])
        # Incomplete headers must not persist a partial record, and must not 400.
        mid = len(self._events())
        partial = dict(V21_HEADERS)
        partial.pop('X-V21-Trace-Id')
        self.wire('GET', '/v2/spaces', headers=partial)
        self.assertEqual(len(self._events()), mid)

    def test_v3_stays_unmounted(self):
        request = Request(self.base + '/v3/spaces', method='GET')
        try:
            urlopen(request, timeout=15)
            self.fail('/v3 must not be mounted')
        except HTTPError as exc:
            self.assertIn(exc.status, (404, 401, 403, 405))


@unittest.skipUnless(HTTP, 'HTTP extras unavailable')
class CliFlagCases(unittest.TestCase):
    def test_cli_flags_default_off_and_opt_in(self):
        from knowledge_sdk.server.cli import parse_args
        _, default = parse_args([])
        self.assertFalse(default.enable_v2)
        self.assertFalse(default.enable_mcp)
        self.assertFalse(default.no_migrate)
        self.assertTrue(default.pg_rls)
        _, opted = parse_args([
            '--enable-v2', '--v2-issuer', ISSUER,
            '--enable-mcp', '--no-migrate', '--no-pg-rls',
        ])
        self.assertTrue(opted.enable_v2)
        self.assertEqual(opted.v2_issuer, ISSUER)
        self.assertTrue(opted.enable_mcp)
        self.assertTrue(opted.no_migrate)
        self.assertFalse(opted.pg_rls)
        with self.assertRaises(SystemExit):
            import contextlib, io
            with contextlib.redirect_stderr(io.StringIO()):
                parse_args(['--enable-v2'])

    def test_create_app_honors_default_off_flags(self):
        from knowledge_sdk.server.app import create_app
        from knowledge_sdk.storage.schema_v7 import EXPERIMENTAL_V3_ENABLED_DEFAULT
        client = LocalKnowledgeClient()
        self.addCleanup(client.store.close)
        app = create_app(client, auth_secret=SECRET, enable_ui=False)
        paths = {getattr(route, 'path', '') for route in app.routes}
        self.assertFalse(any(path.startswith('/v2/') for path in paths))
        self.assertNotIn('/v1/mcp', paths)
        self.assertFalse(any(path.startswith('/v3/') for path in paths))
        self.assertFalse(EXPERIMENTAL_V3_ENABLED_DEFAULT)
        upgrade_v6(client.store, owned_nonproduction=True)
        v2 = create_app(client, auth_secret=SECRET, enable_ui=False, enable_v2=True, v2_issuer=ISSUER, enable_mcp=True)
        v2_paths = {getattr(route, 'path', '') for route in v2.routes}
        self.assertIn('/v2/favorites', v2_paths)
        self.assertIn('/v2/favorites/{asset_id}', v2_paths)
        self.assertIn('/v2/spaces', v2_paths)
        self.assertIn('/v1/mcp', v2_paths)
        self.assertFalse(any(path.startswith('/v3/') for path in v2_paths))


@unittest.skipUnless(HTTP, 'HTTP extras unavailable')
class V2SpaceMembersAndBindHttpCases(V2FavoritesHttpCases):
    """AUTH-V21-10A2: GET /v2/spaces/{space_id}/members and POST /v2/spaces/{space_id}/kbs:bind."""

    def setUp(self):
        super().setUp()
        for org in ('syn_org_a', 'syn_org_b'):
            for user, roles in (('syn_admin', ('admin',)), ('syn_alice', ()), ('syn_employee', ()), ('syn_bob', ())):
                self.store.upsert_principal(IdentityPrincipal(org, user, org_roles=roles, clearance_level='internal'))
        # A space_id that exists only in syn_org_a, for a true cross-tenant 403.
        self.engine.create_space('syn_org_a', 'syn_unique_a', 'team', 'syn_alice')
        self.engine.grant_all('syn_org_a', 'syn_unique_a', 'syn_alice')
        self.engine.create_kb('syn_org_a', 'syn_unique_a_kb', 'syn_unique_a')

    def test_list_members_happy_path(self):
        listed = self.wire('GET', '/v2/spaces/syn_group_a/members')
        self.assertEqual(listed['space_id'], 'syn_group_a')
        self.assertTrue(isinstance(listed['items'], list))
        by_user = {item['user_id']: item['role'] for item in listed['items']}
        self.assertEqual(by_user.get('syn_alice'), 'owner')
        enterprise = self.wire('GET', '/v2/spaces/syn_enterprise/members')
        ids = {item['user_id'] for item in enterprise['items']}
        self.assertGreaterEqual(ids, {'syn_admin', 'syn_alice', 'syn_bob', 'syn_employee'})

    def test_list_members_cross_tenant_and_unauthorized_403(self):
        # Personal-space anti-side-channel: alice is not the owner of syn_private.
        self.wire('GET', '/v2/spaces/syn_private/members', expected=403)
        # Bob is not a member of syn_group_a.
        self.wire('GET', '/v2/spaces/syn_group_a/members', ctx=_actor_context('syn_bob'), expected=403)
        # Cross-tenant: the unique space exists only in syn_org_a.
        self.wire(
            'GET', '/v2/spaces/syn_unique_a/members',
            ctx=_actor_context('syn_alice', 'syn_org_b'),
            expected=403,
        )
        # Owner of the personal space can still list members.
        personal = self.wire('GET', '/v2/spaces/syn_private/members', ctx=_actor_context('syn_employee'))
        by_user = {item['user_id']: item['role'] for item in personal['items']}
        self.assertEqual(by_user.get('syn_employee'), 'owner')

    def test_list_members_extra_field_400(self):
        self.wire('GET', '/v2/spaces/syn_group_a/members?foo=1', expected=400)
        self.wire('GET', '/v2/spaces/syn_group_a/members', payload={'extra': 1}, force_body=True, expected=400)

    def test_bind_kb_happy_path(self):
        detached = self.engine.detach_kb('syn_org_a', 'syn_group_a_kb')
        self.assertIsNone(detached['space_id'])
        bound = self.wire('POST', '/v2/spaces/syn_group_a/kbs:bind', {'kb_id': 'syn_group_a_kb'})
        self.assertEqual(bound, {'ok': True, 'space_id': 'syn_group_a', 'kb_id': 'syn_group_a_kb'})
        attached = self.engine.sql(
            'SELECT space_id FROM ks_v7_kb WHERE tenant_id=? AND kb_id=?',
            ('syn_org_a', 'syn_group_a_kb'),
        )
        self.assertEqual(attached[0][0], 'syn_group_a')
        # Idempotent re-bind of an already-attached home KB is non-destructive.
        again = self.wire('POST', '/v2/spaces/syn_group_a/kbs:bind', {'kb_id': 'syn_group_a_kb'})
        self.assertEqual(again['ok'], True)

    def test_bind_kb_cross_tenant_and_unauthorized_403(self):
        # Alice has only a read grant on the enterprise space, not manage.
        self.wire('POST', '/v2/spaces/syn_enterprise/kbs:bind', {'kb_id': 'syn_enterprise_kb'}, expected=403)
        self.wire(
            'POST', '/v2/spaces/syn_group_a/kbs:bind', {'kb_id': 'syn_group_a_kb'},
            ctx=_actor_context('syn_bob'), expected=403,
        )
        self.wire(
            'POST', '/v2/spaces/syn_unique_a/kbs:bind', {'kb_id': 'syn_unique_a_kb'},
            ctx=_actor_context('syn_alice', 'syn_org_b'), expected=403,
        )

    def test_bind_kb_extra_and_missing_field_400(self):
        self.wire(
            'POST', '/v2/spaces/syn_group_a/kbs:bind',
            {'kb_id': 'syn_group_a_kb', 'extra': 1}, expected=400,
        )
        self.wire('POST', '/v2/spaces/syn_group_a/kbs:bind', {}, expected=400)
        self.wire('POST', '/v2/spaces/syn_group_a/kbs:bind?foo=1', {'kb_id': 'syn_group_a_kb'}, expected=400)

    def test_seven_key_headers_persist_on_members_and_bind(self):
        before = len(self._events())
        self.wire('GET', '/v2/spaces/syn_group_a/members', headers=V21_HEADERS)
        self.engine.detach_kb('syn_org_a', 'syn_group_a_kb')
        self.wire('POST', '/v2/spaces/syn_group_a/kbs:bind', {'kb_id': 'syn_group_a_kb'}, headers=V21_HEADERS)
        rows = self._events()
        self.assertGreaterEqual(len(rows) - before, 2)
        details = [json.loads(detail) for kind, detail in rows[before:]]
        paths = {item['path'] for item in details}
        self.assertIn('/v2/spaces/{space_id}/members', paths)
        self.assertIn('/v2/spaces/{space_id}/kbs:bind', paths)
        expected = {
            'tenant_id': 'syn_org_a', 'user_id': 'syn_alice', 'agent_id': 'syn_agent',
            'trace_id': 'syn_trace', 'run_id': 'syn_run', 'plan_id': 'syn_plan',
            'policy_generation': '1',
        }
        for item in details:
            if item['path'] in ('/v2/spaces/{space_id}/members', '/v2/spaces/{space_id}/kbs:bind'):
                for key, value in expected.items():
                    self.assertEqual(item[key], value, (item['path'], key))
        mid = len(self._events())
        partial = dict(V21_HEADERS)
        partial.pop('X-V21-Plan-Id')
        self.wire('GET', '/v2/spaces/syn_group_a/members', headers=partial)
        self.assertEqual(len(self._events()), mid)

    def test_official_colon_bind_path_is_mounted(self):
        paths = {getattr(route, 'path', '') for route in self.app.routes}
        self.assertIn('/v2/spaces/{space_id}/members', paths)
        self.assertIn('/v2/spaces/{space_id}/kbs:bind', paths)
        self.assertFalse(any(path.startswith('/v3/') for path in paths))
