"""HTTP v2 route handlers for KnowledgeOS SDK LLM Wiki Engine (/v2/wiki/*).

All routes operate strictly within the authenticated tenant & actor ACL boundary:
- Reads verify `PolicyAction.READ` via `client.store` / `client.evaluate_policy` / `client.ask`.
- Archives ingest through `client.ingest` so space ACLs and lifecycle governance apply uniformly.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Optional
import uuid

from ..contracts.models import Actor, KnowledgeScope
from ..exceptions import NotFoundError, PermissionDeniedError, ValidationError
from ..retrieval.answers import DirectoryAwareLlmAnswerGenerator
from ..storage.sidecar_sqlite import SQLiteSidecarStore
from ..wiki import SpaceWikiCompiler, SpaceWikiLintEngine, SpaceWikiStore, WikiLlmProvider

_SIDECAR_CACHE: dict[str, SQLiteSidecarStore] = {}


def _resolve_wiki_sidecar(client: Any) -> SQLiteSidecarStore:
    existing = getattr(client, 'sidecar', None)
    if existing is not None:
        return existing
    db_path = getattr(getattr(client, 'store', None), 'db_path', None)
    if db_path and str(db_path) != ':memory:':
        key = str(Path(str(db_path)).with_suffix('.wiki.sqlite'))
    else:
        key = f'memory:{id(client)}'
    cached = _SIDECAR_CACHE.get(key)
    if cached is not None:
        return cached
    sidecar = SQLiteSidecarStore(':memory:' if key.startswith('memory:') else key)
    _SIDECAR_CACHE[key] = sidecar
    return sidecar


def _list_authorized_space_docs(client: Any, actor: Actor, space_id: str, ctx: dict[str, Any]) -> list[dict[str, Any]]:
    docs = [d for d in client.store.list_documents(actor.org_id) if getattr(d, 'kb_id', None) == space_id]
    out: list[dict[str, Any]] = []
    for doc in docs:
        decision = client.evaluate_policy(actor, doc.doc_id, **ctx)
        if not decision.allowed:
            continue
        chunks = client.store.get_chunks(doc.doc_id, doc.current_version)
        content = '\n'.join(c.text for c in chunks[:4])
        out.append({
            'doc_id': doc.doc_id,
            'title': doc.title or doc.doc_id,
            'content': content,
            'version_label': f'v{doc.current_version}',
            'governance_status': getattr(doc, 'lifecycle_state', None) or 'active',
        })
    return out


def handle_v2_wiki_route(
    *,
    client: Any,
    actor: Actor,
    path: str,
    method: str,
    params: dict[str, Any],
    payload: Optional[dict[str, Any]],
    ctx: dict[str, Any],
    llm_provider: Optional[WikiLlmProvider] = None,
) -> tuple[dict[str, Any], int]:
    sidecar = _resolve_wiki_sidecar(client)
    store = SpaceWikiStore(sidecar)
    compiler = SpaceWikiCompiler(store, llm_provider=llm_provider)
    linter = SpaceWikiLintEngine(store, llm_provider=llm_provider)

    if path == '/v2/spaces/{space_id}/wiki/index' and method == 'GET':
        space_id = str(params.get('space_id') or '').strip()
        if not space_id:
            raise ValidationError('space_id is required')
        kb = client.store.get_kb(space_id)
        if kb is None or kb.org_id != actor.org_id:
            raise NotFoundError('space not found')
        return (
            {
                'space_id': space_id,
                'space_title': kb.name,
                'index_markdown': store.render_index_markdown(actor.org_id, space_id, space_title=kb.name),
                'log_markdown': store.render_log_markdown(actor.org_id, space_id),
                'entries': [e.to_dict() for e in store.list_entries(actor.org_id, space_id)],
                'cross_links': [l.to_dict() for l in store.list_links(actor.org_id, space_id)],
                'log_tail': [l.to_dict() for l in store.list_logs(actor.org_id, space_id, limit=15)],
                'last_lint_report': store.get_last_lint_report(actor.org_id, space_id),
            },
            200,
        )

    if path == '/v2/spaces/{space_id}/wiki:compile' and method == 'POST':
        space_id = str(params.get('space_id') or '').strip()
        if not space_id:
            raise ValidationError('space_id is required')
        kb = client.store.get_kb(space_id)
        if kb is None or kb.org_id != actor.org_id:
            raise NotFoundError('space not found')
        docs = _list_authorized_space_docs(client, actor, space_id, ctx)
        compiled_count = 0
        total_links = 0
        for doc in docs[:30]:
            res = compiler.compile_document(
                org_id=actor.org_id,
                space_id=space_id,
                space_title=kb.name,
                doc_id=doc['doc_id'],
                title=doc['title'],
                content=doc['content'],
                version_label=doc['version_label'],
                governance_status=doc['governance_status'],
            )
            compiled_count += 1
            total_links += len(res.cross_links)
        return (
            {
                'space_id': space_id,
                'compiled_count': compiled_count,
                'total_links': total_links,
                'entries_count': len(store.list_entries(actor.org_id, space_id)),
            },
            200,
        )

    if path == '/v2/wiki:ask' and method == 'POST':
        body = payload if isinstance(payload, dict) else {}
        question = str(body.get('query') or body.get('question') or '').strip()
        if not question:
            raise ValidationError('query is required')
        space_id = str(body.get('space_id') or body.get('kb_id') or body.get('kbId') or '').strip()
        scope = KnowledgeScope(mode='spaces', kb_ids=(space_id,)) if space_id else KnowledgeScope()
        directory_summary = (
            store.render_index_markdown(actor.org_id, space_id) if space_id else ''
        )
        generator = DirectoryAwareLlmAnswerGenerator(
            llm_provider=llm_provider,
            directory_summary=directory_summary,
        )
        answer = client.ask(
            actor,
            question,
            scope=scope,
            top_k=5,
            generator=generator,
            **ctx,
        )
        if answer.status != 'answered' or not answer.citations:
            return (
                {
                    'query': question,
                    'space_id': space_id or None,
                    'status': 'refused',
                    'mode': 'extractive',
                    'refusal_reason': answer.refusal_reason or 'no_authorized_evidence',
                    'answer_text': f'在当前已授权知识范围内，未找到可佐证「{question}」的原文依据，已明确拒答。',
                    'key_points': [],
                    'citations': [],
                },
                200,
            )
        hit_title_by_doc = {h.doc_id: h.title for h in answer.evidence_hits}
        citations = []
        key_points = []
        for idx, ref in enumerate(answer.citations, 1):
            doc_title = hit_title_by_doc.get(ref.doc_id) or ref.doc_id
            citations.append({
                'index': idx,
                'doc_id': ref.doc_id,
                'doc_title': doc_title,
                'version_label': f'v{ref.version}',
                'excerpt': ref.excerpt,
                'excerpt_hash': ref.excerpt_hash,
                'stale': False,
                'conflict': False,
            })
            if idx <= 3:
                key_points.append({
                    'text': ref.excerpt[:120],
                    'citation_index': idx,
                    'doc_id': ref.doc_id,
                    'doc_title': doc_title,
                })
        return (
            {
                'query': question,
                'space_id': space_id or None,
                'status': 'answered',
                'mode': 'llm' if answer.model_called else 'extractive',
                'answer_text': answer.answer,
                'key_points': key_points,
                'citations': citations,
            },
            200,
        )

    if path == '/v2/spaces/{space_id}/wiki:archive' and method == 'POST':
        space_id = str(params.get('space_id') or '').strip()
        body = payload if isinstance(payload, dict) else {}
        question = str(body.get('query') or '').strip()
        answer_text = str(body.get('answer_text') or body.get('answerText') or '').strip()
        if not space_id or not question or not answer_text:
            raise ValidationError('space_id, query, and answer_text are required')
        kb = client.store.get_kb(space_id)
        if kb is None or kb.org_id != actor.org_id:
            raise NotFoundError('space not found')
        title = str(body.get('title') or f'查证沉淀：{question[:42]}').strip()
        raw_citations = body.get('citations') if isinstance(body.get('citations'), list) else []
        doc_id = f'kbdoc-wiki-{uuid.uuid4().hex[:12]}'
        md_lines = [f'# {title}', '', f'> 问题：{question}', '', '## 查证结论', '', answer_text, '']
        if raw_citations:
            md_lines.extend(['## 引用依据', ''])
            for c in raw_citations:
                if isinstance(c, dict):
                    md_lines.append(
                        f"- [{c.get('index', '')}] **{c.get('doc_title') or c.get('docTitle') or c.get('doc_id') or c.get('docId')}**"
                    )
        lifecycle_state = 'published' if getattr(kb, 'visibility', '') == 'private' else 'draft'
        try:
            doc = client.ingest(
                actor,
                space_id,
                '\n'.join(md_lines),
                filename=f'{doc_id}.md',
                title=title,
                doc_id=doc_id,
                lifecycle_state=lifecycle_state,
                **ctx,
            )
        except PermissionDeniedError:
            raise
        ver_num = getattr(doc, 'version', getattr(doc, 'current_version', 1))
        compiled = compiler.record_archived_answer(
            org_id=actor.org_id,
            space_id=space_id,
            space_title=kb.name,
            doc_id=doc.doc_id,
            title=title,
            query=question,
            answer_text=answer_text,
            citations=[c for c in raw_citations if isinstance(c, dict)],
            version_label=f'v{ver_num}',
            governance_status=lifecycle_state,
        )
        return (
            {
                'space_id': space_id,
                'doc_id': doc.doc_id,
                'title': title,
                'version_label': f'v{ver_num}',
                'governance_status': lifecycle_state,
                'linked_source_count': len(compiled.cross_links),
            },
            201,
        )

    if path == '/v2/spaces/{space_id}/wiki:lint' and method == 'POST':
        space_id = str(params.get('space_id') or '').strip()
        if not space_id:
            raise ValidationError('space_id is required')
        kb = client.store.get_kb(space_id)
        if kb is None or kb.org_id != actor.org_id:
            raise NotFoundError('space not found')
        docs = _list_authorized_space_docs(client, actor, space_id, ctx)
        report = linter.lint_space(org_id=actor.org_id, space_id=space_id, docs=docs)
        return report.to_dict(), 200

    raise ValidationError('unsupported wiki route')
