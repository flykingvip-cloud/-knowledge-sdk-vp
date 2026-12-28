"""Tests for KnowledgeOS SDK LLM Wiki Engine (Ingest Compile, Grounded Ask, Archive, Lint)."""
from __future__ import annotations

import json
import unittest

from knowledge_sdk import Actor, KnowledgeScope, LocalKnowledgeClient
from knowledge_sdk.retrieval.answers import DirectoryAwareLlmAnswerGenerator
from knowledge_sdk.storage.sidecar_sqlite import SQLiteSidecarStore
from knowledge_sdk.storage.sqlite_store import SQLiteStore
from knowledge_sdk.wiki import (
    SpaceWikiCompiler,
    SpaceWikiLintEngine,
    SpaceWikiStore,
    clean_evidence_text,
)


class _FakeLlm:
    def __init__(self, payload: dict) -> None:
        self.payload = payload
        self.prompts: list[str] = []

    def complete(self, prompt: str, *, max_tokens: int = 512) -> str:
        self.prompts.append(prompt)
        return json.dumps(self.payload, ensure_ascii=False)


class TestKnowledgeOsWikiEngine(unittest.TestCase):
    def test_clean_evidence_text_fixes_markdown_and_pdf_cjk_spacing(self) -> None:
        self.assertEqual(
            clean_evidence_text('## 3. 咨询的 核心资产：真正 跑起 来 Part 5'),
            '3. 咨询的核心资产：真正跑起来 Part 5',
        )

    def test_ingest_compile_index_md_log_md_and_tenant_isolation(self) -> None:
        sidecar = SQLiteSidecarStore(':memory:')
        store = SpaceWikiStore(sidecar)
        compiler = SpaceWikiCompiler(store)

        res1 = compiler.compile_document(
            org_id='org_a',
            space_id='sp_tyk2',
            space_title='医药研发 · PRJ-TYK2',
            doc_id='doc_1',
            title='TYK2 JH2 变构抑制剂立项报告',
            content='TYK2 JH2 变构抑制剂采用每日一次 6mg 口服给药方案。',
            version_label='v1',
        )
        self.assertEqual(res1.mode, 'heuristic')
        self.assertIn('TYK2', res1.entry.one_line_summary)

        llm = _FakeLlm({
            'oneLineSummary': '二期临床验证 6mg 给药方案耐受性良好。',
            'entities': ['TYK2', 'JH2', '二期临床'],
            'concepts': ['剂量方案'],
            'crossLinks': [
                {'targetDocId': 'doc_1', 'relation': 'source', 'reason': '延续立项报告给药方案'}
            ],
        })
        res2 = compiler.compile_document(
            org_id='org_a',
            space_id='sp_tyk2',
            space_title='医药研发 · PRJ-TYK2',
            doc_id='doc_2',
            title='TYK2 二期临床报告',
            content='二期临床显示 6mg 给药方案安全性优异。',
            version_label='v2',
            llm_provider=llm,
        )
        self.assertEqual(res2.mode, 'llm')
        self.assertEqual(len(res2.cross_links), 1)
        self.assertEqual(res2.cross_links[0].target_doc_id, 'doc_1')
        self.assertIn('source→TYK2 JH2 变构抑制剂立项报告', res2.index_markdown)
        self.assertEqual(len(store.list_logs('org_a', 'sp_tyk2')), 2)

        # Strict tenant isolation: org_b cannot see org_a wiki entries or logs
        self.assertEqual(store.list_entries('org_b', 'sp_tyk2'), [])
        self.assertEqual(store.list_logs('org_b', 'sp_tyk2'), [])

    def test_directory_aware_llm_ask_enforces_acl_zero_side_channel(self) -> None:
        client = LocalKnowledgeClient(SQLiteStore(':memory:'))
        alice = Actor(user_id='u_alice', org_id='org_a', roles=('member',))
        bob = Actor(user_id='u_bob', org_id='org_a', roles=('member',))
        kb = client.create_kb(alice, 'Alice Private Space', visibility='private')
        client.ingest(
            alice,
            kb.kb_id,
            'TYK2 JH2 推荐剂量为每日一次 6mg 口服给药。',
            title='TYK2 剂量规范',
            visibility='private',
        )

        llm = _FakeLlm({'answerText': '根据 [1]《TYK2 剂量规范》，推荐每日一次 6mg 口服给药。'})
        gen = DirectoryAwareLlmAnswerGenerator(llm, directory_summary='- TYK2 剂量规范：每日 6mg')

        # Authorized actor gets LLM grounded answer
        ans_alice = client.ask(
            alice, 'TYK2 剂量', scope=KnowledgeScope(mode='spaces', kb_ids=(kb.kb_id,)), generator=gen
        )
        self.assertEqual(ans_alice.status, 'answered')
        self.assertEqual(ans_alice.refusal_reason, '')
        self.assertTrue(ans_alice.model_called)
        self.assertIn('[1]', ans_alice.answer)
        self.assertEqual(len(llm.prompts), 1)

        # Unauthorized actor is refused BEFORE generator is ever called
        ans_bob = client.ask(
            bob, 'TYK2 剂量', scope=KnowledgeScope(mode='spaces', kb_ids=(kb.kb_id,)), generator=gen
        )
        self.assertEqual(ans_bob.refusal_reason, 'no_authorized_evidence_above_threshold')
        self.assertEqual(len(llm.prompts), 1)  # LLM never invoked for unauthorized actor!

    def test_v2_wiki_route_handlers_end_to_end(self) -> None:
        from knowledge_sdk.server.v2_wiki import handle_v2_wiki_route

        client = LocalKnowledgeClient(SQLiteStore(':memory:'))
        alice = Actor(user_id='u_alice', org_id='org_a', roles=('member',))
        kb = client.create_kb(alice, '研发知识空间', visibility='private')
        client.ingest(
            alice,
            kb.kb_id,
            'TYK2 JH2 变构抑制剂每日一次 6mg 口服给药。',
            title='TYK2 剂量方案',
            visibility='private',
        )

        # 1. Compile space
        comp_res, comp_status = handle_v2_wiki_route(
            client=client, actor=alice, path='/v2/spaces/{space_id}/wiki:compile',
            method='POST', params={'space_id': kb.kb_id}, payload={}, ctx={},
        )
        self.assertEqual(comp_status, 200)
        self.assertEqual(comp_res['compiled_count'], 1)

        # 2. Fetch index.md & log.md
        idx_res, idx_status = handle_v2_wiki_route(
            client=client, actor=alice, path='/v2/spaces/{space_id}/wiki/index',
            method='GET', params={'space_id': kb.kb_id}, payload=None, ctx={},
        )
        self.assertEqual(idx_status, 200)
        self.assertIn('TYK2 剂量方案', idx_res['index_markdown'])
        self.assertEqual(len(idx_res['entries']), 1)

        # 3. Grounded ask
        ask_res, ask_status = handle_v2_wiki_route(
            client=client, actor=alice, path='/v2/wiki:ask',
            method='POST', params={}, payload={'query': 'TYK2', 'space_id': kb.kb_id}, ctx={},
        )
        self.assertEqual(ask_status, 200)
        self.assertEqual(ask_res['status'], 'answered')
        self.assertEqual(len(ask_res['citations']), 1)

        # 4. Archive answer to wiki
        arch_res, arch_status = handle_v2_wiki_route(
            client=client, actor=alice, path='/v2/spaces/{space_id}/wiki:archive',
            method='POST', params={'space_id': kb.kb_id},
            payload={
                'query': 'TYK2 剂量',
                'answer_text': '推荐 6mg 每日一次。',
                'citations': ask_res['citations'],
            },
            ctx={},
        )
        self.assertEqual(arch_status, 201)
        self.assertEqual(arch_res['linked_source_count'], 1)

        # 5. Space lint
        lint_res, lint_status = handle_v2_wiki_route(
            client=client, actor=alice, path='/v2/spaces/{space_id}/wiki:lint',
            method='POST', params={'space_id': kb.kb_id}, payload={}, ctx={},
        )
        self.assertEqual(lint_status, 200)
        self.assertEqual(lint_res['scanned_doc_count'], 2)
        self.assertTrue(lint_res['auto_delete_forbidden'])

    def test_archive_compounding_and_space_lint_5_categories(self) -> None:
        sidecar = SQLiteSidecarStore(':memory:')
        store = SpaceWikiStore(sidecar)
        compiler = SpaceWikiCompiler(store)
        linter = SpaceWikiLintEngine(store)

        archived = compiler.record_archived_answer(
            org_id='org_a',
            space_id='sp_1',
            doc_id='doc_arch_1',
            title='查证沉淀：TYK2 剂量结论',
            query='TYK2 剂量是多少？',
            answer_text='推荐每日一次 6mg。',
            citations=[{'doc_id': 'doc_a', 'doc_title': 'TYK2 剂量方案 A'}],
            governance_status='draft',
        )
        self.assertEqual(len(archived.cross_links), 1)
        self.assertEqual(archived.cross_links[0].relation, 'source')
        self.assertEqual(archived.cross_links[0].trust_tier, 'verified_fact')

        llm_lint = _FakeLlm({
            'conflicts': [
                {
                    'docIds': ['doc_a', 'doc_b'],
                    'title': '给药剂量口径不一致',
                    'detail': '方案 A 为 6mg，方案 B 为 12mg',
                }
            ],
            'gaps': [
                {'title': '不良反应应急 SOP', 'detail': '缺少安全性应急处置文档'}
            ],
        })
        report = linter.lint_space(
            org_id='org_a',
            space_id='sp_1',
            docs=[
                {
                    'doc_id': 'doc_a',
                    'title': 'TYK2 JH2 剂量方案 A',
                    'content': 'TYK2 JH2 临床试验推荐 6mg 每日一次。',
                    'governance_status': 'pending',
                },
                {
                    'doc_id': 'doc_b',
                    'title': 'TYK2 JH2 剂量方案 B',
                    'content': 'TYK2 JH2 临床试验推荐 12mg 每日一次。',
                    'governance_status': 'active',
                },
            ],
            llm_provider=llm_lint,
        )
        self.assertTrue(report.auto_delete_forbidden)
        self.assertEqual(report.mode, 'llm')
        self.assertGreaterEqual(report.counts['conflict'], 1)
        self.assertGreaterEqual(report.counts['stale'], 2)  # doc_arch_1 (draft) + doc_a (pending)
        self.assertGreaterEqual(report.counts['missing_cross_ref'], 1)
        self.assertEqual(report.counts['knowledge_gap'], 1)

    def test_private_space_acl_blocks_cross_user_index_compile_lint_and_ask_oracle(self) -> None:
        from knowledge_sdk.exceptions import PermissionDeniedError
        from knowledge_sdk.server.v2_wiki import handle_v2_wiki_route

        client = LocalKnowledgeClient(SQLiteStore(':memory:'))
        alice = Actor(user_id='u_alice', org_id='org_a', roles=('member',))
        bob = Actor(user_id='u_bob', org_id='org_a', roles=('member',))
        priv_kb = client.create_kb(alice, 'Alice Private Space', visibility='private')
        client.ingest(alice, priv_kb.kb_id, '绝密化合物配方 KRAS-999 每日 6mg。', title='绝密配方文档', visibility='private')
        handle_v2_wiki_route(
            client=client, actor=alice, path='/v2/spaces/{space_id}/wiki:compile',
            method='POST', params={'space_id': priv_kb.kb_id}, payload={}, ctx={},
        )

        # Bob must be denied on index, compile, lint, and archive
        for path, method, payload in (
            ('/v2/spaces/{space_id}/wiki/index', 'GET', None),
            ('/v2/spaces/{space_id}/wiki:compile', 'POST', {}),
            ('/v2/spaces/{space_id}/wiki:lint', 'POST', {}),
            ('/v2/spaces/{space_id}/wiki:archive', 'POST', {'query': 'q', 'answer_text': 'a', 'citations': []}),
        ):
            with self.assertRaises(PermissionDeniedError):
                handle_v2_wiki_route(
                    client=client, actor=bob, path=path, method=method,
                    params={'space_id': priv_kb.kb_id}, payload=payload, ctx={},
                )

        # /v2/wiki:ask returns uniform refusal without leaking directory or invoking LLM
        llm = _FakeLlm({'answerText': 'should not be called'})
        ask_res, ask_st = handle_v2_wiki_route(
            client=client, actor=bob, path='/v2/wiki:ask', method='POST',
            params={}, payload={'query': 'KRAS', 'space_id': priv_kb.kb_id}, ctx={}, llm_provider=llm,
        )
        self.assertEqual(ask_st, 200)
        self.assertEqual(ask_res['status'], 'refused')
        self.assertEqual(llm.prompts, [])

    def test_shared_space_document_acl_zero_side_channel_in_index_ask_and_lint(self) -> None:
        from knowledge_sdk import DocumentACL
        from knowledge_sdk.server.v2_wiki import handle_v2_wiki_route

        client = LocalKnowledgeClient(SQLiteStore(':memory:'))
        admin = Actor(
            user_id='u_admin', org_id='org_a', roles=('admin',), org_roles=('admin',),
            department_ids=('dept_rd',), managed_department_ids=('dept_rd',), clearance_level='restricted',
        )
        bob = Actor(
            user_id='u_bob', org_id='org_a', roles=('member',),
            department_ids=('dept_rd',), clearance_level='internal',
        )
        team_kb = client.create_kb(
            admin, '研发协作空间', visibility='team', space_type='department', owner_department_id='dept_rd'
        )
        client.grant_kb_member(admin, team_kb.kb_id, 'u_bob', 'editor')
        pub_doc = client.ingest(admin, team_kb.kb_id, '公开周会时间：每周三下午三点召开项目周会。', title='公开周会安排')
        secret_doc = client.ingest(
            admin, team_kb.kb_id, '机密高管薪酬表：CEO年薪500万。', title='高管绝密薪酬方案',
            acl=DocumentACL(access_level='personal_only', allowed_user_ids=['u_admin']),
        )

        # Admin compiles and lints full space
        handle_v2_wiki_route(
            client=client, actor=admin, path='/v2/spaces/{space_id}/wiki:compile',
            method='POST', params={'space_id': team_kb.kb_id}, payload={}, ctx={},
        )
        admin_lint, _ = handle_v2_wiki_route(
            client=client, actor=admin, path='/v2/spaces/{space_id}/wiki:lint',
            method='POST', params={'space_id': team_kb.kb_id}, payload={}, ctx={},
        )
        self.assertEqual(admin_lint['scanned_doc_count'], 2)

        # Bob reads /wiki/index -> sees ONLY public doc, zero leakage of secret doc
        bob_idx, _ = handle_v2_wiki_route(
            client=client, actor=bob, path='/v2/spaces/{space_id}/wiki/index',
            method='GET', params={'space_id': team_kb.kb_id}, payload=None, ctx={},
        )
        self.assertEqual([e['doc_id'] for e in bob_idx['entries']], [pub_doc.doc_id])
        self.assertNotIn('高管绝密薪酬方案', bob_idx['index_markdown'])
        self.assertNotIn('高管绝密薪酬方案', bob_idx['log_markdown'])
        self.assertNotIn(secret_doc.doc_id, json.dumps(bob_idx, ensure_ascii=False))

        # Bob calls /v2/wiki:ask -> LLM prompt MUST NOT contain secret doc title or content
        llm = _FakeLlm({'answerText': '根据 [1]《公开周会安排》，每周三下午三点召开周会。'})
        ask_res, ask_st = handle_v2_wiki_route(
            client=client, actor=bob, path='/v2/wiki:ask', method='POST',
            params={}, payload={'query': '周会', 'space_id': team_kb.kb_id}, ctx={}, llm_provider=llm,
        )
        self.assertEqual(ask_st, 200)
        self.assertEqual(ask_res['status'], 'answered')
        self.assertEqual(len(llm.prompts), 1)
        self.assertIn('公开周会安排', llm.prompts[0])
        self.assertNotIn('高管绝密薪酬方案', llm.prompts[0])
        self.assertNotIn('CEO年薪', llm.prompts[0])

        # Bob calls /wiki:lint -> sees ONLY 1 doc and MUST NOT overwrite admin's persisted space lint report
        bob_lint, _ = handle_v2_wiki_route(
            client=client, actor=bob, path='/v2/spaces/{space_id}/wiki:lint',
            method='POST', params={'space_id': team_kb.kb_id}, payload={}, ctx={},
        )
        self.assertEqual(bob_lint['scanned_doc_count'], 1)
        self.assertNotIn('高管绝密薪酬方案', json.dumps(bob_lint, ensure_ascii=False))
        admin_idx_after, _ = handle_v2_wiki_route(
            client=client, actor=admin, path='/v2/spaces/{space_id}/wiki/index',
            method='GET', params={'space_id': team_kb.kb_id}, payload=None, ctx={},
        )
        self.assertEqual(admin_idx_after['last_lint_report']['scanned_doc_count'], 2)

    def test_archive_verifies_citations_allows_team_editor_and_blocks_scope_widening(self) -> None:
        from knowledge_sdk import DocumentACL
        from knowledge_sdk.exceptions import PermissionDeniedError, ValidationError
        from knowledge_sdk.server.v2_wiki import handle_v2_wiki_route

        client = LocalKnowledgeClient(SQLiteStore(':memory:'))
        admin = Actor(
            user_id='u_admin', org_id='org_a', roles=('admin',), org_roles=('admin',),
            department_ids=('dept_rd',), managed_department_ids=('dept_rd',), clearance_level='restricted',
        )
        bob = Actor(
            user_id='u_bob', org_id='org_a', roles=('member',),
            department_ids=('dept_rd',), clearance_level='internal',
        )
        priv_kb = client.create_kb(admin, 'Admin Private', visibility='private')
        priv_doc = client.ingest(admin, priv_kb.kb_id, '私有战略纪要：并购目标代号 Alpha。', title='私有战略纪要', visibility='private')

        # Team space with editor membership (bob can write, NOT admin)
        team_kb = client.create_kb(admin, '团队知识库', visibility='team')
        client.grant_kb_member(admin, team_kb.kb_id, 'u_bob', 'editor')
        pub_doc = client.ingest(admin, team_kb.kb_id, '团队规范：所有接口必须具备鉴权。', title='接口安全规范')
        restricted_doc = client.ingest(
            admin, team_kb.kb_id, '仅管理员可见的审计密钥轮换计划。', title='审计密钥轮换计划',
            acl=DocumentACL(access_level='personal_only', allowed_user_ids=['u_admin']),
        )

        # 1. Team editor (non-admin) can archive verified answer in team space -> enters candidate status
        ask_res, _ = handle_v2_wiki_route(
            client=client, actor=bob, path='/v2/wiki:ask', method='POST',
            params={}, payload={'query': '接口安全', 'space_id': team_kb.kb_id}, ctx={},
        )
        arch_res, arch_st = handle_v2_wiki_route(
            client=client, actor=bob, path='/v2/spaces/{space_id}/wiki:archive', method='POST',
            params={'space_id': team_kb.kb_id},
            payload={'query': '接口安全要求', 'answer_text': '所有接口必须具备鉴权。', 'citations': ask_res['citations']},
            ctx={},
        )
        self.assertEqual(arch_st, 201)
        self.assertEqual(arch_res['governance_status'], 'candidate')
        self.assertEqual(arch_res['linked_source_count'], 1)

        # 2. Forged non-existent citation is rejected
        with self.assertRaises(ValidationError):
            handle_v2_wiki_route(
                client=client, actor=bob, path='/v2/spaces/{space_id}/wiki:archive', method='POST',
                params={'space_id': team_kb.kb_id},
                payload={
                    'query': '伪造',
                    'answer_text': '测试',
                    'citations': [{'doc_id': 'non_existent_doc_999', 'doc_title': '伪造权威依据'}],
                },
                ctx={},
            )

        # 3. Tampered excerpt is rejected
        with self.assertRaises(ValidationError):
            handle_v2_wiki_route(
                client=client, actor=bob, path='/v2/spaces/{space_id}/wiki:archive', method='POST',
                params={'space_id': team_kb.kb_id},
                payload={
                    'query': '篡改摘要',
                    'answer_text': '测试',
                    'citations': [{'doc_id': pub_doc.doc_id, 'excerpt': '这段话在原文里根本不存在'}],
                },
                ctx={},
            )

        # 4. Unauthorized citation by Bob is rejected
        with self.assertRaises(PermissionDeniedError):
            handle_v2_wiki_route(
                client=client, actor=bob, path='/v2/spaces/{space_id}/wiki:archive', method='POST',
                params={'space_id': team_kb.kb_id},
                payload={
                    'query': '越权引用',
                    'answer_text': '测试',
                    'citations': [{'doc_id': restricted_doc.doc_id}],
                },
                ctx={},
            )

        # 5. Scope widening (citing private doc into broader team space) is blocked even for admin
        with self.assertRaises(PermissionDeniedError):
            handle_v2_wiki_route(
                client=client, actor=admin, path='/v2/spaces/{space_id}/wiki:archive', method='POST',
                params={'space_id': team_kb.kb_id},
                payload={
                    'query': '私有外泄',
                    'answer_text': '并购目标代号 Alpha',
                    'citations': [{'doc_id': priv_doc.doc_id}],
                },
                ctx={},
            )

        # 6. Admin archiving restricted-ACL doc inside team space inherits restricted ACL (Bob still denied)
        admin_arch, admin_arch_st = handle_v2_wiki_route(
            client=client, actor=admin, path='/v2/spaces/{space_id}/wiki:archive', method='POST',
            params={'space_id': team_kb.kb_id},
            payload={
                'query': '密钥轮换',
                'answer_text': '按季度轮换审计密钥。',
                'citations': [{'doc_id': restricted_doc.doc_id}],
            },
            ctx={},
        )
        self.assertEqual(admin_arch_st, 201)
        self.assertFalse(client.evaluate_policy(bob, admin_arch['doc_id']).allowed)

    def test_vpc_boundary_llm_client_wiring_archived_exclusion_and_postgres_sidecar_guard(self) -> None:
        from knowledge_sdk.exceptions import PermissionDeniedError, ValidationError
        from knowledge_sdk.server.v2_wiki import _resolve_wiki_sidecar, handle_v2_wiki_route

        class _RemotePublicLlm(_FakeLlm):
            endpoint = 'https://api.public-llm.example.com/v1/chat'

        class _PrivateVpcLlm(_FakeLlm):
            endpoint = 'http://10.20.30.40:8080/v1/chat'
            vpc_private = True

        client = LocalKnowledgeClient(SQLiteStore(':memory:'))
        alice = Actor(user_id='u_alice', org_id='org_a', roles=('member',))
        kb = client.create_kb(alice, '核心研发机密空间', visibility='private')
        conf_doc = client.ingest(
            alice, kb.kb_id, '分子骨架 KRAS-G12D 专利结构数据。', title='机密专利文档',
            visibility='private', metadata={'ip_classification': 'CONFIDENTIAL_IP'},
        )
        old_doc = client.ingest(alice, kb.kb_id, '旧版本已废止草案。', title='已归档旧文档', visibility='private')
        client.archive(alice, old_doc.doc_id)

        # Public LLM must be blocked by VPC boundary guard on CONFIDENTIAL_IP document
        client.llm_client = _RemotePublicLlm({'oneLineSummary': 'x', 'answerText': 'x'})
        with self.assertRaises(PermissionDeniedError):
            handle_v2_wiki_route(
                client=client, actor=alice, path='/v2/spaces/{space_id}/wiki:compile',
                method='POST', params={'space_id': kb.kb_id}, payload={}, ctx={},
            )

        # Private VPC LLM wired on client.llm_client succeeds automatically without explicit llm_provider arg
        vpc_llm = _PrivateVpcLlm({
            'oneLineSummary': 'KRAS-G12D 专利分子结构摘要',
            'entities': ['KRAS-G12D'],
            'concepts': ['分子骨架'],
            'crossLinks': [],
            'answerText': '根据 [1]《机密专利文档》，包含 KRAS-G12D 专利结构数据。',
        })
        client.llm_client = vpc_llm
        comp_res, _ = handle_v2_wiki_route(
            client=client, actor=alice, path='/v2/spaces/{space_id}/wiki:compile',
            method='POST', params={'space_id': kb.kb_id}, payload={}, ctx={},
        )
        # Archived doc excluded: only 1 active doc compiled
        self.assertEqual(comp_res['compiled_count'], 1)
        self.assertGreaterEqual(len(vpc_llm.prompts), 1)

        ask_res, _ = handle_v2_wiki_route(
            client=client, actor=alice, path='/v2/wiki:ask', method='POST',
            params={}, payload={'query': 'KRAS-G12D', 'space_id': kb.kb_id}, ctx={},
        )
        self.assertEqual(ask_res['mode'], 'llm')
        self.assertEqual(ask_res['citations'][0]['doc_id'], conf_doc.doc_id)

        # Fail-closed when Postgres store lacks explicit sidecar
        fake_pg_client = type('_FakePgClient', (), {'store': type('_FakePgStore', (), {'_pg': True})()})()
        with self.assertRaises(ValidationError):
            _resolve_wiki_sidecar(fake_pg_client)

    def test_redaction_policy_masks_content_before_wiki_compilation(self) -> None:
        from knowledge_sdk.contracts.policy import DecisionEffect, PolicyRule
        from knowledge_sdk.permissions.redaction import RedactionRegistry, RegexRedactionHook
        from knowledge_sdk.server.v2_wiki import handle_v2_wiki_route

        registry = RedactionRegistry()
        registry.register(
            'pii_basic',
            RegexRedactionHook([
                (r'[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}', '[EMAIL_REDACTED]'),
                (r'1[3-9]\d{9}', '[PHONE_REDACTED]'),
            ]),
        )
        rule = PolicyRule(
            rule_id='r_redact_pii',
            org_id='org_a',
            effect=DecisionEffect.ALLOW_WITH_REDACTION,
            priority=10,
            redaction_profile='pii_basic',
        )
        client = LocalKnowledgeClient(
            SQLiteStore(':memory:'),
            policy_rules=(rule,),
            redaction_registry=registry,
        )
        alice = Actor(user_id='u_alice', org_id='org_a', roles=('member',))
        kb = client.create_kb(alice, '客户联络空间', visibility='private')
        client.ingest(
            alice, kb.kb_id,
            '联系邮箱 alice.secret@example.com 电话 13800138000 用于紧急回访。',
            title='紧急联络方式', visibility='private',
        )
        handle_v2_wiki_route(
            client=client, actor=alice, path='/v2/spaces/{space_id}/wiki:compile',
            method='POST', params={'space_id': kb.kb_id}, payload={}, ctx={},
        )
        idx_res, _ = handle_v2_wiki_route(
            client=client, actor=alice, path='/v2/spaces/{space_id}/wiki/index',
            method='GET', params={'space_id': kb.kb_id}, payload=None, ctx={},
        )
        self.assertNotIn('alice.secret@example.com', idx_res['index_markdown'])
        self.assertNotIn('13800138000', idx_res['index_markdown'])
        self.assertIn('[EMAIL_REDACTED]', idx_res['index_markdown'])
        self.assertIn('[PHONE_REDACTED]', idx_res['index_markdown'])


if __name__ == '__main__':
    unittest.main()
