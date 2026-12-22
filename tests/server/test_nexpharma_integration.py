"""NexPharma Live Proxy <-> knowledge-sdk /v2/* integration test suite.

Verifies:
- Exact NexPharma 6-line HMAC-SHA256 verification (including query string in PATH & replay protection)
- Core /v2/* endpoints: spaces, assets (GET/POST), retrieval:search, citations:verify, freeze/unfreeze, audit/events
- Idempotency-Key replay (zero duplicate assets & zero duplicate audit events)
- Compliance freeze HTTP 409 SPACE_COMPLIANCE_FROZEN dual-guard
- Dual-track audit fields (actor_type, agent_id, signature_meaning, trace_id, ks_v7_security_event) & hash chain validity
- Fail-closed CONFIDENTIAL_IP / PRIVATE_VPC_ONLY public Embedding/LLM routing guard
"""
from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import secrets
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

from knowledge_sdk import LocalKnowledgeClient
from knowledge_sdk.retrieval.adapters.openai_embedder import OpenAICompatibleEmbedder
from knowledge_sdk.storage.migration_v6 import upgrade_v6
from knowledge_sdk.storage.migration_v7 import schema_version, upgrade_v7
from knowledge_sdk.storage.sqlite_store import SQLiteStore

HTTP = (
    importlib.util.find_spec('fastapi') is not None
    and importlib.util.find_spec('uvicorn') is not None
)
if HTTP:
    from knowledge_sdk.server.v2 import seed_nexpharma_spaces
else:  # pragma: no cover - stdlib-only core CI job
    seed_nexpharma_spaces = None  # type: ignore[assignment]
SECRET = 'NEXPHARMA-TEST-ONLY-HMAC-SECRET-32CHARS-PLUS'
ISSUER = 'https://nexpharma.example.invalid'
TENANT = 'pharma-demo-tenant'


def build_nexpharma_headers(
    method: str,
    path: str,
    body: bytes,
    *,
    actor: str = '陈明远 博士',
    tenant_id: str = TENANT,
    secret: str = SECRET,
    timestamp: int | None = None,
    nonce: str | None = None,
    agent: str = 'nexpharma-workbench',
    purpose: str = 'pharma_rd_execution',
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    """Mirror NexPharma-ref/src/server/knowledgeGateway.ts buildSignedHeaders byte-for-byte."""
    ts = str(int(time.time()) if timestamp is None else timestamp)
    nc = nonce if nonce is not None else secrets.token_hex(12)  # 24 hex chars
    req_id = f'req_{secrets.token_hex(6)}'
    safe_actor = actor if all(0x20 <= ord(c) <= 0x7E for c in actor) else quote(actor, safe='')
    body_hash = hashlib.sha256(body).hexdigest()
    signing_payload = f'{method.upper()}\n{path}\n{ts}\n{nc}\n{safe_actor}\n{body_hash}'
    sig = hmac.new(secret.encode('utf-8'), signing_payload.encode('utf-8'), hashlib.sha256).hexdigest()
    headers = {
        'Content-Type': 'application/json',
        'X-KB-Actor': safe_actor,
        'X-KB-Timestamp': ts,
        'X-KB-Nonce': nc,
        'X-Tenant-Id': tenant_id,
        'X-Request-Id': req_id,
        'x-kb-agent': agent,
        'x-kb-purpose': purpose,
        'X-KB-Signature': sig,
    }
    if extra:
        headers.update(extra)
    return headers


class _RecordingPublicEmbedder(OpenAICompatibleEmbedder):
    def __init__(self, base_url: str = 'https://api.openai.com/v1'):
        super().__init__(base_url, 'text-embedding-3-small', api_key='sk-test-dummy')
        self.called = False

    def embed(self, texts):
        self.called = True
        raise AssertionError('Public embedder must never be called for CONFIDENTIAL_IP / PRIVATE_VPC_ONLY!')


class _RecordingPrivateVpcEmbedder(OpenAICompatibleEmbedder):
    def __init__(self, base_url: str = 'http://10.0.1.25:8000/v1'):
        super().__init__(base_url, 'bge-large-zh-vpc')
        self.calls = 0

    def embed(self, texts):
        self.calls += 1
        return [[0.1, 0.2, 0.3, 0.4] for _ in texts]


@unittest.skipUnless(HTTP, 'HTTP extras unavailable')
class NexPharmaIntegrationTests(unittest.TestCase):
    def setUp(self):
        from knowledge_sdk.server.app import create_app
        from tests.foundation.helpers import live

        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        temp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.store = SQLiteStore(Path(temp) / 'nexpharma.sqlite')
        self.stack.callback(self.store.close)
        self.client = LocalKnowledgeClient(self.store)
        upgrade_v6(self.store, owned_nonproduction=True)
        upgrade_v7(self.store, owned_nonproduction=True)
        self.assertEqual(schema_version(self.store), 7)
        seeded = seed_nexpharma_spaces(self.client, tenant_id=TENANT)
        self.assertEqual(set(seeded), {'SPC-KRAS-G12D', 'SPC-TYK2-JH2'})
        self.app = create_app(
            self.client,
            auth_secret=SECRET,
            enable_ui=False,
            enable_v2=True,
            v2_issuer=ISSUER,
            enable_mcp=False,
        )
        self.base = self.stack.enter_context(live(self.app))

    def call_nex(
        self,
        method: str,
        path: str,
        payload: dict | None = None,
        *,
        expected: int = 200,
        actor: str = '陈明远 博士',
        secret: str = SECRET,
        timestamp: int | None = None,
        nonce: str | None = None,
        agent: str = 'nexpharma-workbench',
        extra_headers: dict[str, str] | None = None,
    ):
        raw = (
            json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            if payload is not None
            else b''
        )
        headers = build_nexpharma_headers(
            method,
            path,
            raw,
            actor=actor,
            secret=secret,
            timestamp=timestamp,
            nonce=nonce,
            agent=agent,
            extra=extra_headers,
        )
        req = Request(
            self.base + path,
            data=raw if method in ('POST', 'PUT', 'PATCH') else None,
            method=method,
            headers=headers,
        )
        try:
            resp = urlopen(req, timeout=15)
        except HTTPError as exc:
            resp = exc
        with resp:
            status = resp.status
            body = json.loads(resp.read().decode('utf-8'))
        self.assertEqual(status, expected, f'{method} {path} returned {status}: {body}')
        return body

    def test_01_hmac_signature_and_replay_protection(self):
        # 1. Valid NexPharma HMAC request succeeds
        res = self.call_nex('GET', '/v2/spaces', expected=200)
        space_ids = {s['space_id'] for s in res['spaces']}
        self.assertEqual(space_ids, {'SPC-KRAS-G12D', 'SPC-TYK2-JH2'})

        # 2. Invalid secret -> 401
        self.call_nex(
            'GET',
            '/v2/spaces',
            secret='WRONG-SECRET-THAT-IS-AT-LEAST-32-CHARS-LONG',
            expected=401,
        )

        # 3. Expired timestamp -> 401
        self.call_nex('GET', '/v2/spaces', timestamp=int(time.time()) - 600, expected=401)

        # 4. Replayed nonce -> 401 REPLAY_DETECTED
        fixed_nonce = secrets.token_hex(12)
        self.call_nex('GET', '/v2/spaces', nonce=fixed_nonce, expected=200)
        replay_err = self.call_nex('GET', '/v2/spaces', nonce=fixed_nonce, expected=401)
        self.assertEqual(replay_err['error']['code'], 'REPLAY_DETECTED')

        # 5. Query string is part of signed PATH (GET /v2/assets?space_id=...)
        assets_res = self.call_nex('GET', '/v2/assets?space_id=SPC-KRAS-G12D', expected=200)
        self.assertEqual(assets_res['assets'], [])

    def test_02_assets_pipeline_isolation_retrieval_and_citation_verify(self):
        # Ingest into SPC-KRAS-G12D
        kras_res = self.call_nex(
            'POST',
            '/v2/assets',
            {
                'space_id': 'SPC-KRAS-G12D',
                'title': 'SOP-TOX-004 hERG 门控准则',
                'content': 'MF-108 进入 PCC 锁定前必须满足 CHO-hERG IC50 > 10 uM 且人肝微粒体 t1/2 > 45 min。',
                'metadata': {
                    'category': '内部 SOP',
                    'moleculeIds': ['MF-108', 'MF-097'],
                    'snapshotRef': 'SOP-TOX-004-V3',
                    'ip_classification': 'CONFIDENTIAL_IP',
                    'llm_channel_policy': 'PRIVATE_VPC_ONLY',
                    'actor_type': 'HUMAN',
                    'signature_meaning': '科学家确认毒理门控资产入库',
                    'trace_id': 'trc_kras_ingest_001',
                },
            },
            expected=201,
        )
        kras_asset = kras_res['asset']
        self.assertEqual(kras_asset['space_id'], 'SPC-KRAS-G12D')
        self.assertEqual(kras_asset['ip_classification'], 'CONFIDENTIAL_IP')
        self.assertEqual(kras_asset['llm_channel_policy'], 'PRIVATE_VPC_ONLY')
        self.assertTrue(kras_asset['sha256'])
        self.assertEqual(kras_res['space']['asset_count'], 1)

        # Ingest into SPC-TYK2-JH2
        self.call_nex(
            'POST',
            '/v2/assets',
            {
                'space_id': 'SPC-TYK2-JH2',
                'title': 'TYK2 JH2 变构抑制剂专利 FTO',
                'content': 'TY-201 三唑并吡啶母核对 JAK1/2/3 选择性 > 400x，避开 Deucravacitinib 权利要求。',
                'metadata': {
                    'category': '专利 FTO',
                    'moleculeIds': ['TY-201'],
                    'snapshotRef': 'FTO-TYK2-09',
                    'ip_classification': 'INTERNAL',
                    'llm_channel_policy': 'STANDARD',
                },
            },
            expected=201,
        )

        # GET /v2/assets?space_id=... isolates spaces
        kras_list = self.call_nex('GET', '/v2/assets?space_id=SPC-KRAS-G12D', expected=200)
        self.assertEqual(len(kras_list['assets']), 1)
        self.assertEqual(kras_list['assets'][0]['doc_id'], kras_asset['doc_id'])

        tyk2_list = self.call_nex('GET', '/v2/assets?space_id=SPC-TYK2-JH2', expected=200)
        self.assertEqual(len(tyk2_list['assets']), 1)
        self.assertEqual(tyk2_list['assets'][0]['space_id'], 'SPC-TYK2-JH2')

        # POST /v2/retrieval:search enforces strict pipeline isolation
        search_kras = self.call_nex(
            'POST',
            '/v2/retrieval:search',
            {'space_id': 'SPC-KRAS-G12D', 'query': 'hERG', 'molecule_id': 'MF-108'},
            expected=200,
        )
        self.assertEqual(search_kras['space_id'], 'SPC-KRAS-G12D')
        self.assertEqual(len(search_kras['hits']), 1)
        self.assertEqual(search_kras['hits'][0]['doc_id'], kras_asset['doc_id'])

        # Searching TY-201 inside SPC-KRAS-G12D must return 0 hits (no cross-pipeline leak)
        search_isolated = self.call_nex(
            'POST',
            '/v2/retrieval:search',
            {'space_id': 'SPC-KRAS-G12D', 'query': 'Deucravacitinib', 'molecule_id': 'TY-201'},
            expected=200,
        )
        self.assertEqual(search_isolated['hits'], [])

        # POST /v2/citations:verify (exact SHA-256 match)
        verify_ok = self.call_nex(
            'POST',
            '/v2/citations:verify',
            {
                'doc_id': kras_asset['doc_id'],
                'version': kras_asset['version'],
                'chunk_id': kras_asset['chunk_id'],
                'sha256': kras_asset['sha256'],
            },
            expected=200,
        )
        self.assertTrue(verify_ok['verified'])
        self.assertEqual(verify_ok['status'], 'verified')
        self.assertTrue(verify_ok['sha256_match'])
        self.assertTrue(verify_ok['audit_event_id'])

        # POST /v2/citations:verify (tampered SHA-256 -> mismatch)
        verify_bad = self.call_nex(
            'POST',
            '/v2/citations:verify',
            {
                'doc_id': kras_asset['doc_id'],
                'version': kras_asset['version'],
                'chunk_id': kras_asset['chunk_id'],
                'sha256': '0' * 64,
            },
            expected=200,
        )
        self.assertFalse(verify_bad['verified'])
        self.assertEqual(verify_bad['status'], 'mismatch')
        self.assertFalse(verify_bad['sha256_match'])

        # POST /v2/citations:verify (unknown doc -> not_found)
        verify_missing = self.call_nex(
            'POST',
            '/v2/citations:verify',
            {'doc_id': 'DOC-DOES-NOT-EXIST'},
            expected=200,
        )
        self.assertFalse(verify_missing['verified'])
        self.assertEqual(verify_missing['status'], 'not_found')

    def test_03_idempotency_replay_zero_duplicate_assets_and_audit_events(self):
        idem_key = 'idem-outbox-replay-001'
        payload = {
            'space_id': 'SPC-KRAS-G12D',
            'title': 'Outbox 断网重放 DMTA 决策快照',
            'content': 'MF-108 湿实验 IC50 = 1.8 nM，批准进入 PCC 候选锁定队列。',
            'metadata': {
                'category': 'DMTA 决策快照',
                'moleculeIds': ['MF-108'],
                'snapshotRef': 'SNAP-OUTBOX-01',
                'actor_type': 'SYSTEM',
                'trace_id': 'trc_outbox_replay_001',
            },
        }
        headers = {'Idempotency-Key': idem_key, 'X-Trace-Id': 'trc_outbox_replay_001'}

        first = self.call_nex('POST', '/v2/assets', payload, extra_headers=headers, expected=201)
        audit_count_after_first = len(self.store.list_audit_events(TENANT, limit=500))

        # Replay with the same Idempotency-Key (and a fresh HMAC nonce)
        second = self.call_nex('POST', '/v2/assets', payload, extra_headers=headers, expected=201)
        audit_count_after_second = len(self.store.list_audit_events(TENANT, limit=500))

        self.assertEqual(first['asset']['doc_id'], second['asset']['doc_id'])
        self.assertEqual(first['audit']['event_id'], second['audit']['event_id'])
        # Zero duplicate assets
        assets = self.call_nex('GET', '/v2/assets?space_id=SPC-KRAS-G12D', expected=200)['assets']
        self.assertEqual(len(assets), 1)
        # Zero duplicate audit events
        self.assertEqual(audit_count_after_first, audit_count_after_second)

        # Reusing same Idempotency-Key with mutated payload -> 409 IDEMPOTENCY_CONFLICT
        mutated = dict(payload, title='Different Title With Same Key')
        conflict = self.call_nex('POST', '/v2/assets', mutated, extra_headers=headers, expected=409)
        self.assertEqual(conflict['error']['code'], 'IDEMPOTENCY_CONFLICT')

    def test_04_compliance_freeze_409_unfreeze_and_dual_track_audit_chain(self):
        # Freeze SPC-KRAS-G12D with Idempotency-Key
        freeze_headers = {
            'Idempotency-Key': 'idem-freeze-kras-001',
            'X-Trace-Id': 'trc_freeze_001',
            'X-Actor-Type': 'HUMAN_CONFIRMED_AGENT',
            'X-Signature-Meaning': quote('IND 申报期 Legal Hold 只读冻结签章', safe=''),
        }
        freeze_res = self.call_nex(
            'POST',
            '/v2/spaces/SPC-KRAS-G12D:freeze',
            {'reason': 'IND 申报资料封板期只读冻结'},
            agent='openbot-qa-copilot',
            extra_headers=freeze_headers,
            expected=200,
        )
        self.assertTrue(freeze_res['ok'])
        self.assertTrue(freeze_res['compliance_freeze'])
        self.assertTrue(freeze_res['space']['frozen'])
        self.assertEqual(freeze_res['audit']['actor_type'], 'HUMAN_CONFIRMED_AGENT')
        self.assertEqual(freeze_res['audit']['agent_id'], 'openbot-qa-copilot')
        self.assertEqual(freeze_res['audit']['trace_id'], 'trc_freeze_001')
        self.assertEqual(freeze_res['audit']['signature_meaning'], 'IND 申报期 Legal Hold 只读冻结签章')

        # Replaying freeze with same Idempotency-Key creates zero duplicate audit events
        count_before_replay = len(self.store.list_audit_events(TENANT, limit=500))
        freeze_replay = self.call_nex(
            'POST',
            '/v2/spaces/SPC-KRAS-G12D:freeze',
            {'reason': 'IND 申报资料封板期只读冻结'},
            agent='openbot-qa-copilot',
            extra_headers=freeze_headers,
            expected=200,
        )
        self.assertEqual(freeze_replay['audit']['event_id'], freeze_res['audit']['event_id'])
        self.assertEqual(len(self.store.list_audit_events(TENANT, limit=500)), count_before_replay)

        # Writing to frozen SPC-KRAS-G12D MUST return HTTP 409 SPACE_COMPLIANCE_FROZEN
        blocked = self.call_nex(
            'POST',
            '/v2/assets',
            {
                'space_id': 'SPC-KRAS-G12D',
                'title': '冻结期间非法写入尝试',
                'content': 'This write must be blocked with HTTP 409.',
                'metadata': {
                    'actor_type': 'HUMAN_CONFIRMED_AGENT',
                    'trace_id': 'trc_blocked_409',
                },
            },
            expected=409,
        )
        self.assertEqual(blocked['error'], 'SPACE_COMPLIANCE_FROZEN')
        self.assertEqual(blocked['code'], 409)
        self.assertEqual(blocked['audit']['http_status'], 409)
        self.assertEqual(blocked['audit']['v21_trace']['policy_decision'], 'DENY_FROZEN_409')
        self.assertEqual(blocked['audit']['v21_trace']['security_event_schema'], 'ks_v7_security_event')
        self.assertEqual(blocked['audit']['v21_trace']['actor_type'], 'HUMAN_CONFIRMED_AGENT')
        self.assertEqual(blocked['audit']['v21_trace']['trace_id'], 'trc_blocked_409')

        # Unfrozen space SPC-TYK2-JH2 remains writable
        self.call_nex(
            'POST',
            '/v2/assets',
            {
                'space_id': 'SPC-TYK2-JH2',
                'title': 'TYK2 正常入库',
                'content': 'TYK2 space is not frozen and accepts writes.',
            },
            expected=201,
        )

        # Unfreeze SPC-KRAS-G12D
        unfreeze_res = self.call_nex(
            'POST',
            '/v2/spaces/SPC-KRAS-G12D:unfreeze',
            {'reason': 'QA 合规核验完成，解除冻结', 'role': 'QA 合规官'},
            expected=200,
        )
        self.assertFalse(unfreeze_res['compliance_freeze'])
        self.assertFalse(unfreeze_res['space']['frozen'])

        # Writes succeed again after unfreeze
        self.call_nex(
            'POST',
            '/v2/assets',
            {
                'space_id': 'SPC-KRAS-G12D',
                'title': '解冻后恢复入库',
                'content': 'Write succeeds cleanly after QA unfreeze.',
            },
            expected=201,
        )

        # GET /v2/audit/events?space_id=SPC-KRAS-G12D verifies hash chain & dual-track fields
        audit_res = self.call_nex('GET', '/v2/audit/events?space_id=SPC-KRAS-G12D', expected=200)
        self.assertTrue(audit_res['chain_valid'])
        self.assertGreaterEqual(audit_res['total_count'], 4)
        event_types = {e['event_type'] for e in audit_res['events']}
        self.assertIn('SPACE_FROZEN', event_types)
        self.assertIn('COMPLIANCE_WRITE_BLOCKED_409', event_types)
        self.assertIn('SPACE_UNFROZEN', event_types)
        self.assertIn('ASSET_INGESTED', event_types)
        for ev in audit_res['events']:
            self.assertEqual(ev['space_id'], 'SPC-KRAS-G12D')
            self.assertTrue(ev['prev_hash'])
            self.assertTrue(ev['entry_hash'])
            self.assertIn(ev['v21_trace']['actor_type'], {'HUMAN', 'HUMAN_CONFIRMED_AGENT', 'SYSTEM'})
            self.assertTrue(ev['v21_trace']['agent_id'])
            self.assertTrue(ev['v21_trace']['trace_id'])

    def test_05_confidential_ip_and_private_vpc_fail_closed_guard(self):
        # 1. Public remote embedder MUST fail closed (403 VPC_BOUNDARY_VIOLATION) for CONFIDENTIAL_IP
        public_embedder = _RecordingPublicEmbedder('https://api.openai.com/v1')
        self.client.embedder = public_embedder

        blocked_ip = self.call_nex(
            'POST',
            '/v2/assets',
            {
                'space_id': 'SPC-KRAS-G12D',
                'title': '绝密先导化合物 SAR 结构',
                'content': 'CONFIDENTIAL_IP structure must never touch public OpenAI embedding.',
                'metadata': {
                    'ip_classification': 'CONFIDENTIAL_IP',
                    'trace_id': 'trc_vpc_block_001',
                },
            },
            expected=403,
        )
        self.assertEqual(blocked_ip['error'], 'VPC_BOUNDARY_VIOLATION')
        self.assertEqual(blocked_ip['security_event_schema'], 'ks_v7_security_event')
        self.assertFalse(public_embedder.called)

        # Also fail closed when llm_channel_policy == PRIVATE_VPC_ONLY even if ip_classification is INTERNAL
        blocked_policy = self.call_nex(
            'POST',
            '/v2/assets',
            {
                'space_id': 'SPC-KRAS-G12D',
                'title': '私有 VPC 策略资产',
                'content': 'PRIVATE_VPC_ONLY policy must also fail closed on public embedder.',
                'metadata': {
                    'ip_classification': 'INTERNAL',
                    'llm_channel_policy': 'PRIVATE_VPC_ONLY',
                },
            },
            expected=403,
        )
        self.assertEqual(blocked_policy['error'], 'VPC_BOUNDARY_VIOLATION')
        self.assertFalse(public_embedder.called)

        # 2. Private VPC embedder (RFC1918 / .internal) IS allowed
        vpc_embedder = _RecordingPrivateVpcEmbedder('http://10.0.1.25:8000/v1')
        self.client.embedder = vpc_embedder
        allowed = self.call_nex(
            'POST',
            '/v2/assets',
            {
                'space_id': 'SPC-KRAS-G12D',
                'title': '私有 VPC 安全入库资产',
                'content': 'CONFIDENTIAL_IP asset safely ingested with private VPC embedder.',
                'metadata': {
                    'ip_classification': 'CONFIDENTIAL_IP',
                    'llm_channel_policy': 'PRIVATE_VPC_ONLY',
                },
            },
            expected=201,
        )
        self.assertEqual(allowed['asset']['ip_classification'], 'CONFIDENTIAL_IP')
        self.assertEqual(allowed['asset']['llm_channel_policy'], 'PRIVATE_VPC_ONLY')

        # 3. Switching back to public embedder blocks retrieval on space containing CONFIDENTIAL_IP assets
        self.client.embedder = public_embedder
        blocked_search = self.call_nex(
            'POST',
            '/v2/retrieval:search',
            {'space_id': 'SPC-KRAS-G12D', 'query': 'VPC'},
            expected=403,
        )
        self.assertEqual(blocked_search['error'], 'VPC_BOUNDARY_VIOLATION')
        self.assertFalse(public_embedder.called)


if __name__ == '__main__':
    unittest.main()
