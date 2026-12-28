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


if __name__ == '__main__':
    unittest.main()
