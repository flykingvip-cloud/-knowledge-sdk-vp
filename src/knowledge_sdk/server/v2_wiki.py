"""HTTP v2 route handlers for KnowledgeOS SDK LLM Wiki Engine (/v2/wiki/*).

All routes operate strictly within the authenticated tenant & actor ACL boundary:
- Space and document visibility are enforced via `client._kb` / `client.evaluate_policy`
  and `check_space_fn` / `task_scope` when invoked from HTTP v2.
- Redaction obligations (`ALLOW_WITH_REDACTION`) are applied before compiling or
  rendering summaries, preventing raw text leakage into sidecar entries.
- Reads filter entries, cross-links, logs, index.md, and lint reports strictly by
  the caller's authorized active document IDs (zero side-channel guarantee).
- Archives verify every cited source document server-side, prevent privilege widening
  across ACL/visibility boundaries, and ingest through `client.ingest`.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Callable, Optional
import uuid
import weakref

from ..contracts.models import Actor, DocumentACL, KnowledgeScope
from ..contracts.policy import DecisionEffect, Purpose
from ..exceptions import NotFoundError, PermissionDeniedError, ValidationError
from ..ingestion.fingerprint import normalize_text
from ..retrieval.answers import DirectoryAwareLlmAnswerGenerator
from ..storage.sidecar_sqlite import SQLiteSidecarStore
from ..wiki import SpaceWikiCompiler, SpaceWikiLintEngine, SpaceWikiStore, WikiLlmProvider

_FILE_SIDECAR_CACHE: 'weakref.WeakValueDictionary[str, SQLiteSidecarStore]' = weakref.WeakValueDictionary()

_MAX_QUERY_LEN = 2000
_MAX_ANSWER_LEN = 32000
_MAX_TITLE_LEN = 200
_MAX_CITATIONS = 30
_VISIBILITY_RANK = {'private': 3, 'team': 2, 'enterprise': 1}


class _CallableLlmAdapter:
    """Adapt a client-provided LLM client (.generate or callable) to WikiLlmProvider."""

    def __init__(self, backend: Any) -> None:
        self._backend = backend

    def complete(self, prompt: str, *, max_tokens: int = 512) -> Optional[str]:
        if hasattr(self._backend, 'complete') and callable(self._backend.complete):
            return self._backend.complete(prompt, max_tokens=max_tokens)
        if hasattr(self._backend, 'generate') and callable(self._backend.generate):
            return self._backend.generate(prompt, max_tokens=max_tokens)
        if callable(self._backend):
            return self._backend(prompt)
        return None


def _resolve_llm_provider(
    client: Any,
    explicit_provider: Optional[WikiLlmProvider] = None,
) -> Optional[WikiLlmProvider]:
    candidate = (
        explicit_provider
        if explicit_provider is not None
        else (getattr(client, 'wiki_llm_provider', None) or getattr(client, 'llm_client', None))
    )
    if candidate is None:
        return None
    if hasattr(candidate, 'complete') and callable(candidate.complete):
        return candidate
    if hasattr(candidate, 'generate') or callable(candidate):
        return _CallableLlmAdapter(candidate)
    return None


def _resolve_wiki_sidecar(client: Any) -> Any:
    existing = getattr(client, 'sidecar', None)
    if existing is not None:
        return existing
    attached = getattr(client, '_wiki_sidecar', None)
    if attached is not None:
        return attached
    store = getattr(client, 'store', None)
    if hasattr(store, '_pg'):
        raise ValidationError('WIKI_SIDECAR_REQUIRED_FOR_POSTGRES')
    db_path = getattr(store, 'db_path', None)
    if db_path and str(db_path) != ':memory:':
        resolved = str(Path(str(db_path)).resolve().with_suffix('.wiki.sqlite'))
        cached = _FILE_SIDECAR_CACHE.get(resolved)
        if cached is None:
            cached = SQLiteSidecarStore(resolved)
            _FILE_SIDECAR_CACHE[resolved] = cached
        setattr(client, '_wiki_sidecar', cached)
        return cached
    sidecar = SQLiteSidecarStore(':memory:')
    setattr(client, '_wiki_sidecar', sidecar)
    return sidecar


def _doc_requires_private_vpc(metadata: Any) -> bool:
    if not isinstance(metadata, dict):
        return False
    ip_cls = str(metadata.get('ipClassification') or metadata.get('ip_classification') or '').strip().upper()
    policy = str(metadata.get('llmChannelPolicy') or metadata.get('llm_channel_policy') or '').strip().upper()
    return ip_cls == 'CONFIDENTIAL_IP' or policy == 'PRIVATE_VPC_ONLY'


_PRIVATE_HOST_SUFFIXES = ('.internal', '.local', '.vpc', '.corp', '.lan', '.svc', '.cluster.local')


def _is_private_vpc_endpoint(url: str) -> bool:
    import ipaddress
    from urllib.parse import urlsplit
    if not isinstance(url, str) or not url.strip():
        return False
    parsed = urlsplit(url.strip())
    host = (parsed.hostname or '').strip().lower().rstrip('.')
    if not host:
        return False
    if host in ('localhost', 'localhost.localdomain'):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return bool(ip.is_private or ip.is_loopback or ip.is_link_local)
    except ValueError:
        pass
    return any(host.endswith(suffix) for suffix in _PRIVATE_HOST_SUFFIXES)


def _is_public_remote_service(service: Any) -> bool:
    if service is None:
        return False
    if getattr(service, 'is_public', False) is True:
        return True
    endpoint = getattr(service, 'endpoint', None) or getattr(service, 'base_url', None)
    if endpoint is None:
        return False
    if getattr(service, 'vpc_private', False) is True and _is_private_vpc_endpoint(str(endpoint)):
        return False
    return not _is_private_vpc_endpoint(str(endpoint))


def _enforce_wiki_vpc_guard(
    client: Any,
    docs: list[dict[str, Any]],
    llm_provider: Optional[WikiLlmProvider],
    enforce_vpc_fn: Optional[Callable[[Any, str, str], None]],
) -> None:
    if llm_provider is None:
        return
    needs_vpc = any(_doc_requires_private_vpc(d.get('metadata')) for d in docs)
    if not needs_vpc:
        return
    if enforce_vpc_fn is not None:
        if getattr(client, 'llm_client', None) is None:
            proxy = type('_VpcProxy', (), {'embedder': getattr(client, 'embedder', None), 'llm_client': llm_provider})()
            enforce_vpc_fn(proxy, 'CONFIDENTIAL_IP', 'PRIVATE_VPC_ONLY')
        else:
            enforce_vpc_fn(client, 'CONFIDENTIAL_IP', 'PRIVATE_VPC_ONLY')
        return
    if _is_public_remote_service(llm_provider) or _is_public_remote_service(getattr(client, 'llm_client', None)):
        raise PermissionDeniedError('VPC_BOUNDARY_VIOLATION')


def _authorize_space(
    client: Any,
    actor: Actor,
    space_id: str,
    ctx: dict[str, Any],
    *,
    write: bool = False,
    admin: bool = False,
    check_space_fn: Optional[Callable[..., Any]] = None,
) -> Any:
    if check_space_fn is not None:
        kb = check_space_fn(space_id, write_access=write, manage=admin)
    else:
        kb = client._kb(actor, space_id, write=write, admin=admin, **ctx)
    if kb is None or kb.org_id != actor.org_id:
        raise PermissionDeniedError('PERMISSION_DENIED')
    return kb


def _redact_text(client: Any, text: str, profile: Any, purpose: Any, doc_id: str, version: int) -> str:
    redaction_registry = getattr(client, 'redaction_registry', None)
    if redaction_registry is None:
        return text
    masked, _ = redaction_registry.apply(text, profile, purpose, {'doc_id': doc_id, 'version': version})
    return masked


def _list_authorized_space_docs(
    client: Any,
    actor: Actor,
    space_id: str,
    ctx: dict[str, Any],
    *,
    kb: Any = None,
    task_scope: Optional[KnowledgeScope] = None,
) -> tuple[list[dict[str, Any]], set[str]]:
    """Return (authorized_active_docs, all_active_doc_ids_in_space) with redaction applied."""
    docs = [
        d for d in client.store.list_documents(actor.org_id)
        if getattr(d, 'kb_id', None) == space_id and not getattr(d, 'archived', False)
    ]
    all_active_ids = {d.doc_id for d in docs}
    purpose = ctx.get('purpose', Purpose.READ)
    out: list[dict[str, Any]] = []
    for doc in docs:
        if task_scope is not None and kb is not None and not task_scope.contains(doc, kb):
            continue
        decision = client.evaluate_policy(actor, doc.doc_id, **ctx)
        if not decision.allowed:
            continue
        chunks = client.store.get_chunks(doc.doc_id, doc.current_version)
        title = doc.title or doc.doc_id
        chunk_texts = [c.text for c in chunks[:4]]
        redacted = False
        if decision.effect == DecisionEffect.ALLOW_WITH_REDACTION:
            redacted = True
            title = _redact_text(client, title, decision.redaction_profile, purpose, doc.doc_id, doc.current_version)
            chunk_texts = [
                _redact_text(client, t, decision.redaction_profile, purpose, doc.doc_id, doc.current_version)
                for t in chunk_texts
            ]
        meta = dict(doc.metadata) if isinstance(doc.metadata, dict) else {}
        gov_status = str(
            meta.get('wiki_governance_status')
            or getattr(doc, 'lifecycle_state', None)
            or 'active'
        )
        out.append({
            'doc_id': doc.doc_id,
            'title': title,
            'content': '\n'.join(chunk_texts),
            'version_label': f'v{doc.current_version}',
            'governance_status': gov_status,
            'metadata': meta,
            'redacted': redacted,
        })
    return out, all_active_ids


def _is_restricted_acl(acl: Optional[DocumentACL]) -> bool:
    if acl is None:
        return False
    if acl.access_level and acl.access_level != 'org_public':
        return True
    return bool(
        acl.allow_users or acl.deny_users
        or acl.allow_roles or acl.deny_roles
        or acl.allow_departments or acl.deny_departments
        or acl.allowed_user_ids or acl.allowed_department_ids
        or acl.allowed_org_roles or acl.required_clearance
        or acl.allowed_clearance_tags
    )


def _intersect_acls(acls: list[DocumentACL]) -> Optional[DocumentACL]:
    restricted = [a for a in acls if _is_restricted_acl(a)]
    if not restricted:
        return None
    if len(restricted) == 1:
        return restricted[0]
    level_rank = {'': 0, 'org_public': 0, 'department': 1, 'role_clearance': 2, 'personal_only': 3}
    clearance_rank = {'': 0, 'public': 1, 'internal': 2, 'confidential': 3, 'restricted': 4}

    allow_users: Optional[set[str]] = None
    allow_roles: Optional[set[str]] = None
    allow_depts: Optional[set[str]] = None
    deny_users: set[str] = set()
    deny_roles: set[str] = set()
    deny_depts: set[str] = set()
    allowed_user_ids: Optional[set[str]] = None
    allowed_dept_ids: Optional[set[str]] = None
    allowed_org_roles: Optional[set[str]] = None
    allowed_clearance_tags: Optional[set[str]] = None
    include_sub_depts = True
    top_level = ''
    top_clearance = ''

    for acl in restricted:
        if acl.allow_users:
            allow_users = set(acl.allow_users) if allow_users is None else (allow_users & set(acl.allow_users))
        if acl.allow_roles:
            allow_roles = set(acl.allow_roles) if allow_roles is None else (allow_roles & set(acl.allow_roles))
        if acl.allow_departments:
            allow_depts = set(acl.allow_departments) if allow_depts is None else (allow_depts & set(acl.allow_departments))
        deny_users |= set(acl.deny_users)
        deny_roles |= set(acl.deny_roles)
        deny_depts |= set(acl.deny_departments)
        if acl.allowed_user_ids:
            allowed_user_ids = set(acl.allowed_user_ids) if allowed_user_ids is None else (allowed_user_ids & set(acl.allowed_user_ids))
        if acl.allowed_department_ids:
            allowed_dept_ids = set(acl.allowed_department_ids) if allowed_dept_ids is None else (allowed_dept_ids & set(acl.allowed_department_ids))
        if acl.allowed_org_roles:
            allowed_org_roles = set(acl.allowed_org_roles) if allowed_org_roles is None else (allowed_org_roles & set(acl.allowed_org_roles))
        if acl.allowed_clearance_tags:
            allowed_clearance_tags = set(acl.allowed_clearance_tags) if allowed_clearance_tags is None else (allowed_clearance_tags & set(acl.allowed_clearance_tags))
        include_sub_depts = include_sub_depts and bool(acl.include_sub_departments)
        if level_rank.get(acl.access_level, 0) > level_rank.get(top_level, 0):
            top_level = acl.access_level
        if clearance_rank.get(acl.required_clearance, 0) > clearance_rank.get(top_clearance, 0):
            top_clearance = acl.required_clearance

    return DocumentACL(
        allow_users=sorted(allow_users) if allow_users is not None else [],
        deny_users=sorted(deny_users),
        allow_roles=sorted(allow_roles) if allow_roles is not None else [],
        deny_roles=sorted(deny_roles),
        allow_departments=sorted(allow_depts) if allow_depts is not None else [],
        deny_departments=sorted(deny_depts),
        access_level=top_level,
        allowed_department_ids=sorted(allowed_dept_ids) if allowed_dept_ids is not None else [],
        include_sub_departments=include_sub_depts if top_level == 'department' else False,
        allowed_org_roles=sorted(allowed_org_roles) if allowed_org_roles is not None else [],
        required_clearance=top_clearance,
        allowed_clearance_tags=sorted(allowed_clearance_tags) if allowed_clearance_tags is not None else [],
        allowed_user_ids=sorted(allowed_user_ids) if allowed_user_ids is not None else [],
    )


def _verify_archive_citations(
    client: Any,
    actor: Actor,
    target_kb: Any,
    raw_citations: list[Any],
    ctx: dict[str, Any],
) -> tuple[list[dict[str, Any]], Optional[DocumentACL], bool]:
    """Verify every cited source exists, is readable by actor, matches excerpt, and does not widen scope."""
    if len(raw_citations) > _MAX_CITATIONS:
        raise ValidationError(f'citations exceed maximum of {_MAX_CITATIONS}')
    purpose = ctx.get('purpose', Purpose.READ)
    target_vis = getattr(target_kb, 'visibility', 'private')
    target_rank = _VISIBILITY_RANK.get(target_vis, 2)
    can_manage_target = bool(client.can_manage_kb(actor, target_kb.kb_id, **ctx))

    verified: list[dict[str, Any]] = []
    source_acls: list[DocumentACL] = []
    requires_private_vpc = False

    for raw in raw_citations:
        if not isinstance(raw, dict):
            raise ValidationError('citation item must be an object')
        cite_doc_id = str(raw.get('doc_id') or raw.get('docId') or '').strip()
        if not cite_doc_id:
            raise ValidationError('citation doc_id is required')
        try:
            src_doc = client.store.get_document(cite_doc_id)
        except NotFoundError:
            raise ValidationError('UNVERIFIED_CITATION_SOURCE') from None
        if src_doc.org_id != actor.org_id or getattr(src_doc, 'archived', False):
            raise PermissionDeniedError('CITATION_ACCESS_DENIED')
        decision = client.evaluate_policy(actor, cite_doc_id, **ctx)
        if not decision.allowed:
            raise PermissionDeniedError('CITATION_ACCESS_DENIED')

        # Verify excerpt / excerpt_hash if supplied by caller
        supplied_excerpt = raw.get('excerpt')
        supplied_hash = str(raw.get('excerpt_hash') or raw.get('excerptHash') or '').strip()
        chunks = client.store.get_chunks(src_doc.doc_id, src_doc.current_version)
        delivered_texts = [
            _redact_text(client, c.text, decision.redaction_profile, purpose, src_doc.doc_id, src_doc.current_version)
            if decision.effect == DecisionEffect.ALLOW_WITH_REDACTION
            else c.text
            for c in chunks
        ]
        if supplied_excerpt is not None:
            if not isinstance(supplied_excerpt, str) or not supplied_excerpt.strip():
                raise ValidationError('UNVERIFIED_CITATION_EXCERPT')
            norm_excerpt = normalize_text(supplied_excerpt)
            if supplied_hash:
                expected_hash = hashlib.sha256(norm_excerpt.encode('utf-8')).hexdigest()
                if supplied_hash != expected_hash:
                    raise ValidationError('UNVERIFIED_CITATION_EXCERPT_HASH')
            joined_norm = normalize_text('\n'.join(delivered_texts))
            if norm_excerpt not in joined_norm:
                raise ValidationError('UNVERIFIED_CITATION_EXCERPT')
        elif supplied_hash:
            valid_hashes = {hashlib.sha256(normalize_text(t).encode('utf-8')).hexdigest() for t in delivered_texts}
            if supplied_hash not in valid_hashes:
                raise ValidationError('UNVERIFIED_CITATION_EXCERPT_HASH')

        # Enforce shrink-only ACL / visibility boundary (prevent widening secret data into broader spaces)
        src_kb = client.store.get_kb(src_doc.kb_id)
        src_vis = getattr(src_doc, 'visibility', None) or getattr(src_kb, 'visibility', 'private')
        src_rank = _VISIBILITY_RANK.get(src_vis, 2)
        if src_rank > target_rank:
            raise PermissionDeniedError('ARCHIVE_SCOPE_WIDENING_DENIED')

        src_acl = client.store.get_acl(src_doc.doc_id)
        if _is_restricted_acl(src_acl) and target_vis != 'private':
            if not can_manage_target:
                raise PermissionDeniedError('ARCHIVE_SCOPE_WIDENING_DENIED')
            source_acls.append(src_acl)

        if _doc_requires_private_vpc(getattr(src_doc, 'metadata', None)):
            requires_private_vpc = True
            if target_vis != 'private' and not can_manage_target:
                raise PermissionDeniedError('ARCHIVE_SCOPE_WIDENING_DENIED')

        safe_title = src_doc.title or src_doc.doc_id
        if decision.effect == DecisionEffect.ALLOW_WITH_REDACTION:
            safe_title = _redact_text(
                client, safe_title, decision.redaction_profile, purpose, src_doc.doc_id, src_doc.current_version
            )
        verified.append({
            'index': raw.get('index', len(verified) + 1),
            'doc_id': src_doc.doc_id,
            'doc_title': safe_title,
            'version_label': f'v{src_doc.current_version}',
            'verified': True,
        })

    inherited_acl = _intersect_acls(source_acls) if (source_acls and target_vis != 'private') else None
    return verified, inherited_acl, requires_private_vpc


def _intersect_scope(requested: KnowledgeScope, task_scope: Optional[KnowledgeScope]) -> KnowledgeScope:
    if task_scope is None or task_scope.mode == 'all_authorized':
        return requested
    if task_scope.mode == 'none':
        return KnowledgeScope(mode='none')
    if requested.mode == 'all_authorized':
        return task_scope
    if requested.mode == 'spaces' and task_scope.mode == 'spaces':
        if requested.kb_ids and task_scope.kb_ids:
            common = tuple(k for k in requested.kb_ids if k in task_scope.kb_ids)
            return KnowledgeScope(mode='spaces', kb_ids=common) if common else KnowledgeScope(mode='none')
        return KnowledgeScope(
            mode='spaces',
            kb_ids=requested.kb_ids or task_scope.kb_ids,
            space_types=requested.space_types or task_scope.space_types,
        )
    return task_scope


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
    check_space_fn: Optional[Callable[..., Any]] = None,
    task_scope: Optional[KnowledgeScope] = None,
    enforce_vpc_fn: Optional[Callable[[Any, str, str], None]] = None,
) -> tuple[dict[str, Any], int]:
    sidecar = _resolve_wiki_sidecar(client)
    resolved_llm = _resolve_llm_provider(client, llm_provider)
    store = SpaceWikiStore(sidecar)
    compiler = SpaceWikiCompiler(store, llm_provider=resolved_llm)
    linter = SpaceWikiLintEngine(store, llm_provider=resolved_llm)

    if path == '/v2/spaces/{space_id}/wiki/index' and method == 'GET':
        space_id = str(params.get('space_id') or '').strip()
        if not space_id:
            raise ValidationError('space_id is required')
        kb = _authorize_space(client, actor, space_id, ctx, write=False, check_space_fn=check_space_fn)
        authorized_docs, all_active_ids = _list_authorized_space_docs(
            client, actor, space_id, ctx, kb=kb, task_scope=task_scope
        )
        allowed_ids = {d['doc_id'] for d in authorized_docs}
        is_full_view = (len(allowed_ids) == len(all_active_ids)) and (task_scope is None or task_scope.mode == 'all_authorized')
        return (
            {
                'space_id': space_id,
                'space_title': kb.name,
                'index_markdown': store.render_index_markdown(
                    actor.org_id, space_id, space_title=kb.name, allowed_doc_ids=allowed_ids
                ),
                'log_markdown': store.render_log_markdown(
                    actor.org_id, space_id, allowed_doc_ids=allowed_ids, include_space_logs=is_full_view
                ),
                'entries': [e.to_dict() for e in store.list_entries(actor.org_id, space_id, allowed_doc_ids=allowed_ids)],
                'cross_links': [l.to_dict() for l in store.list_links(actor.org_id, space_id, allowed_doc_ids=allowed_ids)],
                'log_tail': [
                    l.to_dict()
                    for l in store.list_logs(
                        actor.org_id, space_id, limit=15, allowed_doc_ids=allowed_ids, include_space_logs=is_full_view
                    )
                ],
                'last_lint_report': store.get_last_lint_report(
                    actor.org_id, space_id, allowed_doc_ids=allowed_ids, include_space_gaps=is_full_view
                ),
            },
            200,
        )

    if path == '/v2/spaces/{space_id}/wiki:compile' and method == 'POST':
        space_id = str(params.get('space_id') or '').strip()
        if not space_id:
            raise ValidationError('space_id is required')
        kb = _authorize_space(client, actor, space_id, ctx, write=True, check_space_fn=check_space_fn)
        docs, _ = _list_authorized_space_docs(client, actor, space_id, ctx, kb=kb, task_scope=task_scope)
        allowed_ids = {d['doc_id'] for d in docs}
        _enforce_wiki_vpc_guard(client, docs[:30], resolved_llm, enforce_vpc_fn)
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
                allowed_doc_ids=allowed_ids,
            )
            compiled_count += 1
            total_links += len(res.cross_links)
        return (
            {
                'space_id': space_id,
                'compiled_count': compiled_count,
                'total_links': total_links,
                'entries_count': len(store.list_entries(actor.org_id, space_id, allowed_doc_ids=allowed_ids)),
            },
            200,
        )

    if path == '/v2/wiki:ask' and method == 'POST':
        body = payload if isinstance(payload, dict) else {}
        question = str(body.get('query') or body.get('question') or '').strip()
        if not question or len(question) > _MAX_QUERY_LEN:
            raise ValidationError('query is required and must be <= 2000 characters')
        space_id = str(body.get('space_id') or body.get('kb_id') or body.get('kbId') or '').strip()
        requested_scope = KnowledgeScope(mode='spaces', kb_ids=(space_id,)) if space_id else KnowledgeScope()
        scope = _intersect_scope(requested_scope, task_scope)

        # Build directory_summary strictly from caller-authorized active docs (zero side-channel, no space oracle)
        directory_summary = ''
        authorized_docs_for_vpc: list[dict[str, Any]] = []
        if space_id and scope.mode != 'none':
            try:
                kb = _authorize_space(client, actor, space_id, ctx, write=False, check_space_fn=check_space_fn)
                authorized_docs_for_vpc, _ = _list_authorized_space_docs(
                    client, actor, space_id, ctx, kb=kb, task_scope=task_scope
                )
                allowed_ids = {d['doc_id'] for d in authorized_docs_for_vpc}
                if allowed_ids:
                    directory_summary = store.render_index_markdown(
                        actor.org_id, space_id, space_title=kb.name, allowed_doc_ids=allowed_ids
                    )
            except (PermissionDeniedError, NotFoundError):
                directory_summary = ''
                authorized_docs_for_vpc = []

        if resolved_llm is not None and authorized_docs_for_vpc:
            _enforce_wiki_vpc_guard(client, authorized_docs_for_vpc, resolved_llm, enforce_vpc_fn)

        generator = DirectoryAwareLlmAnswerGenerator(
            llm_provider=resolved_llm,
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
        if len(question) > _MAX_QUERY_LEN or len(answer_text) > _MAX_ANSWER_LEN:
            raise ValidationError('query or answer_text exceeds length limit')
        kb = _authorize_space(client, actor, space_id, ctx, write=True, check_space_fn=check_space_fn)
        title = str(body.get('title') or f'查证沉淀：{question[:42]}').strip()
        if not title or len(title) > _MAX_TITLE_LEN:
            raise ValidationError('title must be 1..200 characters')
        raw_citations = body.get('citations')
        if raw_citations is None:
            raw_citations = []
        elif not isinstance(raw_citations, list):
            raise ValidationError('citations must be a list')

        verified_citations, inherited_acl, requires_private_vpc = _verify_archive_citations(
            client, actor, kb, raw_citations, ctx
        )

        doc_id = f'kbdoc-wiki-{uuid.uuid4().hex[:12]}'
        md_lines = [f'# {title}', '', f'> 问题：{question}', '', '## 查证结论', '', answer_text, '']
        if verified_citations:
            md_lines.extend(['## 引用依据', ''])
            for c in verified_citations:
                md_lines.append(f"- [{c.get('index', '')}] **{c['doc_title']}** (`{c['doc_id']}`)")

        is_private = getattr(kb, 'visibility', '') == 'private'
        is_controlled = getattr(kb, 'governance_tier', '') == 'l2_controlled'
        can_manage = bool(client.can_manage_kb(actor, space_id, **ctx))

        # Core client.ingest requires admin=True whenever lifecycle_state is explicitly passed.
        # On l2_controlled spaces, omitting lifecycle_state automatically creates a draft.
        # On agile team/enterprise spaces, non-admin editors ingest with candidate metadata.
        if is_private:
            ingest_lifecycle: Optional[str] = 'published' if can_manage else None
            governance_status = 'published'
        elif is_controlled:
            ingest_lifecycle = None
            governance_status = 'draft'
        elif can_manage:
            ingest_lifecycle = 'draft'
            governance_status = 'draft'
        else:
            ingest_lifecycle = None
            governance_status = 'candidate'

        archive_metadata: dict[str, Any] = {
            'source_kind': 'wiki_archive',
            'wiki_governance_status': governance_status,
            'cited_doc_ids': [c['doc_id'] for c in verified_citations],
        }
        if requires_private_vpc:
            archive_metadata['ip_classification'] = 'CONFIDENTIAL_IP'
            archive_metadata['llm_channel_policy'] = 'PRIVATE_VPC_ONLY'

        ingest_kwargs: dict[str, Any] = dict(ctx)
        if ingest_lifecycle is not None:
            ingest_kwargs['lifecycle_state'] = ingest_lifecycle
        if inherited_acl is not None:
            ingest_kwargs['acl'] = inherited_acl

        doc = client.ingest(
            actor,
            space_id,
            '\n'.join(md_lines),
            filename=f'{doc_id}.md',
            title=title,
            doc_id=doc_id,
            metadata=archive_metadata,
            **ingest_kwargs,
        )
        ver_num = getattr(doc, 'version', getattr(doc, 'current_version', 1))
        authorized_docs, _ = _list_authorized_space_docs(client, actor, space_id, ctx, kb=kb, task_scope=task_scope)
        allowed_ids = {d['doc_id'] for d in authorized_docs} | {doc.doc_id}
        compiled = compiler.record_archived_answer(
            org_id=actor.org_id,
            space_id=space_id,
            space_title=kb.name,
            doc_id=doc.doc_id,
            title=title,
            query=question,
            answer_text=answer_text,
            citations=verified_citations,
            version_label=f'v{ver_num}',
            governance_status=governance_status,
            allowed_doc_ids=allowed_ids,
        )
        return (
            {
                'space_id': space_id,
                'doc_id': doc.doc_id,
                'title': title,
                'version_label': f'v{ver_num}',
                'governance_status': governance_status,
                'linked_source_count': len(compiled.cross_links),
            },
            201,
        )

    if path == '/v2/spaces/{space_id}/wiki:lint' and method == 'POST':
        space_id = str(params.get('space_id') or '').strip()
        if not space_id:
            raise ValidationError('space_id is required')
        kb = _authorize_space(client, actor, space_id, ctx, write=False, check_space_fn=check_space_fn)
        docs, all_active_ids = _list_authorized_space_docs(client, actor, space_id, ctx, kb=kb, task_scope=task_scope)
        allowed_ids = {d['doc_id'] for d in docs}
        is_full_view = (len(allowed_ids) == len(all_active_ids)) and (task_scope is None or task_scope.mode == 'all_authorized')
        _enforce_wiki_vpc_guard(client, docs, resolved_llm, enforce_vpc_fn)
        report = linter.lint_space(
            org_id=actor.org_id,
            space_id=space_id,
            docs=docs,
            allowed_doc_ids=allowed_ids,
            persist_report=is_full_view,
        )
        return report.to_dict(), 200

    raise ValidationError('unsupported wiki route')
