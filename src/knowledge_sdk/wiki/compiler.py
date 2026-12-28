"""Karpathy Ingest Compile & Query Compounding Archive for KnowledgeOS SDK."""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any, Optional, Protocol

from .store import SpaceWikiStore, WikiCrossLink, WikiEntry

_STOP_WORDS = frozenset({
    'the', 'and', 'for', 'with', 'that', 'this', 'from', 'into', 'are', 'was',
    'were', 'have', 'has', 'not', '我们', '他们', '以及', '可以', '需要', '进行',
    '通过', '一个', '这个', '当前', '方案', '文档', '内容', '系统',
})


class WikiLlmProvider(Protocol):
    """Host-injected LLM adapter. KnowledgeOS SDK makes zero owned network calls."""

    def complete(self, prompt: str, *, max_tokens: int = 512) -> Optional[str]: ...


@dataclass(frozen=True)
class WikiCompileResult:
    entry: WikiEntry
    cross_links: tuple[WikiCrossLink, ...]
    mode: str  # llm | heuristic
    index_markdown: str


def clean_evidence_text(raw: str) -> str:
    """Normalize Markdown headings and PDF/PPT CJK extraction spacing artifacts."""
    text = re.sub(r'\r\n?', '\n', raw or '')
    text = re.sub(r'^\s*#{1,6}\s+', '', text, flags=re.MULTILINE)
    text = re.sub(r'\*\*([^*]+)\*\*', r'\1', text)
    text = re.sub(r'__([^_]+)__', r'\1', text)
    text = re.sub(r'`([^`]+)`', r'\1', text)
    text = re.sub(r'\s+', ' ', text).strip()

    prev = ''
    while prev != text:
        prev = text
        text = re.sub(r'([\u4e00-\u9fff])\s+([\u4e00-\u9fff])', r'\1\2', text)
        text = re.sub(r'([\u4e00-\u9fff])\s+([，。、；：！？）】》])', r'\1\2', text)
        text = re.sub(r'([（【《])\s+([\u4e00-\u9fff])', r'\1\2', text)
    return text.strip()


def heuristic_summary(title: str, content: str) -> str:
    cleaned = clean_evidence_text(content)
    if not cleaned:
        return title.strip()
    m = re.search(r'[。！？.!?]', cleaned[:140])
    if m and m.start() >= 18:
        return cleaned[: m.start() + 1]
    return cleaned[:116].rstrip() + '…' if len(cleaned) > 120 else cleaned


def heuristic_extract_terms(title: str, content: str) -> tuple[str, ...]:
    sample = f'{title} {content[:1600]}'
    counts: dict[str, int] = {}
    for m in re.finditer(r'\b[A-Za-z][A-Za-z0-9_-]{2,24}\b', sample):
        tok = m.group(0)
        if tok.lower() in _STOP_WORDS:
            continue
        counts[tok] = counts.get(tok, 0) + (3 if tok in title else 1)
    for m in re.finditer(r'[\u4e00-\u9fff]{2,6}', sample):
        tok = m.group(0)
        if tok in _STOP_WORDS:
            continue
        counts[tok] = counts.get(tok, 0) + (3 if tok in title else 1)
    ranked = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)
    return tuple(term for term, _ in ranked[:8])


def parse_json_object(raw: str) -> Optional[dict[str, Any]]:
    trimmed = (raw or '').strip()
    fenced = re.search(r'```(?:json)?\s*([\s\S]*?)```', trimmed, flags=re.IGNORECASE)
    candidate = fenced.group(1).strip() if fenced else trimmed
    start = candidate.find('{')
    end = candidate.rfind('}')
    if start == -1 or end <= start:
        return None
    try:
        parsed = json.loads(candidate[start : end + 1])
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _normalize_relation(raw: Any) -> str:
    val = str(raw or '').strip().lower()
    return val if val in ('source', 'similar', 'conflict', 'version') else 'similar'


class SpaceWikiCompiler:
    """Compiles documents into space index.md + cross-links + log.md."""

    def __init__(
        self,
        store: SpaceWikiStore,
        *,
        llm_provider: Optional[WikiLlmProvider] = None,
    ) -> None:
        self.store = store
        self.llm_provider = llm_provider

    def compile_document(
        self,
        *,
        org_id: str,
        space_id: str,
        doc_id: str,
        title: str,
        content: str,
        space_title: Optional[str] = None,
        version_label: str = '',
        source_kind: str = 'document',
        governance_status: str = 'active',
        llm_provider: Optional[WikiLlmProvider] = None,
        allowed_doc_ids: Optional[set[str]] = None,
    ) -> WikiCompileResult:
        provider = llm_provider or self.llm_provider
        existing = [
            e for e in self.store.list_entries(org_id, space_id, allowed_doc_ids=allowed_doc_ids)
            if e.doc_id != doc_id
        ]

        mode = 'heuristic'
        summary = heuristic_summary(title, content)
        entities = heuristic_extract_terms(title, content)
        concepts: tuple[str, ...] = ()
        links: list[WikiCrossLink] = []

        if provider is not None:
            catalog = '\n'.join(
                f'- [{e.doc_id}] {e.title}: {e.one_line_summary}' for e in existing[:20]
            )
            prompt = '\n'.join(
                part
                for part in (
                    '你是企业知识库编译助手。请阅读以下新入库文档，结合同空间已有文档目录，输出严格 JSON：',
                    '{"oneLineSummary":"一句话摘要(<=90字)","entities":["实体"],"concepts":["概念"],"crossLinks":[{"targetDocId":"已有文档ID","relation":"source|similar|conflict|version","reason":"关联原因"}]}',
                    f'【新文档标题】{title}',
                    f'【新文档正文】\n{clean_evidence_text(content)[:2400]}',
                    f'【同空间已有目录】\n{catalog}' if catalog else '',
                )
                if part
            )
            try:
                raw_out = provider.complete(prompt, max_tokens=480)
            except Exception:
                raw_out = None
            parsed = parse_json_object(raw_out or '') if raw_out else None
            if parsed is not None:
                mode = 'llm'
                if isinstance(parsed.get('oneLineSummary'), str) and parsed['oneLineSummary'].strip():
                    summary = parsed['oneLineSummary'].strip()[:140]
                if isinstance(parsed.get('entities'), list) and parsed['entities']:
                    entities = tuple(str(x).strip() for x in parsed['entities'] if str(x).strip())[:6]
                if isinstance(parsed.get('concepts'), list):
                    concepts = tuple(str(x).strip() for x in parsed['concepts'] if str(x).strip())[:5]
                by_id = {e.doc_id: e for e in existing}
                for raw_link in parsed.get('crossLinks') or ():
                    if not isinstance(raw_link, dict):
                        continue
                    target_id = str(raw_link.get('targetDocId') or '').strip()
                    target = by_id.get(target_id)
                    if target is None:
                        continue
                    links.append(
                        WikiCrossLink(
                            space_id=space_id,
                            source_doc_id=doc_id,
                            target_doc_id=target_id,
                            target_title=target.title,
                            relation=_normalize_relation(raw_link.get('relation')),
                            reason=str(raw_link.get('reason') or '语义相关').strip()[:80],
                            trust_tier='inferred',
                        )
                    )

        if not links:
            source_terms = {t.lower() for t in (*entities, *concepts)}
            if source_terms:
                for other in existing:
                    shared = sorted({
                        t for t in (*other.entities, *other.concepts) if t.lower() in source_terms
                    })
                    if len(shared) >= 2:
                        links.append(
                            WikiCrossLink(
                                space_id=space_id,
                                source_doc_id=doc_id,
                                target_doc_id=other.doc_id,
                                target_title=other.title,
                                relation='similar',
                                reason=f"共享核心概念：{'、'.join(shared[:3])}",
                                trust_tier='inferred',
                            )
                        )
                links = links[:5]

        entry = WikiEntry(
            space_id=space_id,
            doc_id=doc_id,
            title=title.strip(),
            one_line_summary=summary,
            entities=entities,
            concepts=concepts,
            version_label=version_label,
            source_kind=source_kind,
            governance_status=governance_status,
        )
        self.store.upsert_entry(org_id, entry)
        self.store.replace_outgoing_links(org_id, space_id, doc_id, links)
        self.store.append_log(
            org_id,
            space_id,
            'ingest',
            entry.title,
            f"编译完成（{'LLM' if mode == 'llm' else '规则'}），提取 {len(entities)} 个实体，建立 {len(links)} 条跨文档关联",
            doc_id=doc_id,
        )
        render_allowed = (set(allowed_doc_ids) | {doc_id}) if allowed_doc_ids is not None else None
        index_md = self.store.render_index_markdown(
            org_id,
            space_id,
            space_title=space_title,
            allowed_doc_ids=render_allowed,
        )
        return WikiCompileResult(
            entry=entry,
            cross_links=tuple(links),
            mode=mode,
            index_markdown=index_md,
        )

    def record_archived_answer(
        self,
        *,
        org_id: str,
        space_id: str,
        doc_id: str,
        title: str,
        query: str,
        answer_text: str,
        citations: list[dict[str, Any]],
        version_label: str = 'V1',
        governance_status: str = 'draft',
        space_title: Optional[str] = None,
        allowed_doc_ids: Optional[set[str]] = None,
    ) -> WikiCompileResult:
        """Register an archived Q&A page in index.md with verified_fact source links."""
        links: list[WikiCrossLink] = []
        seen_targets: set[str] = set()
        for cite in citations:
            target_id = str(cite.get('doc_id') or cite.get('docId') or '').strip()
            if not target_id or target_id == doc_id or target_id in seen_targets:
                continue
            seen_targets.add(target_id)
            target_title = str(cite.get('doc_title') or cite.get('docTitle') or target_id).strip()
            trust_tier = 'verified_fact' if cite.get('verified', True) else 'inferred'
            links.append(
                WikiCrossLink(
                    space_id=space_id,
                    source_doc_id=doc_id,
                    target_doc_id=target_id,
                    target_title=target_title,
                    relation='source',
                    reason=f'查证问题「{query[:30]}」引用来源',
                    trust_tier=trust_tier,
                )
            )
        entry = WikiEntry(
            space_id=space_id,
            doc_id=doc_id,
            title=title.strip(),
            one_line_summary=clean_evidence_text(answer_text)[:120],
            entities=(),
            concepts=('查证沉淀',),
            version_label=version_label,
            source_kind='wiki_archive',
            governance_status=governance_status,
        )
        self.store.upsert_entry(org_id, entry)
        self.store.replace_outgoing_links(org_id, space_id, doc_id, links)
        self.store.append_log(
            org_id,
            space_id,
            'query_archive',
            entry.title,
            f'由问题「{query[:40]}」归档为知识页，关联 {len(links)} 份依据来源',
            doc_id=doc_id,
        )
        render_allowed = (set(allowed_doc_ids) | {doc_id}) if allowed_doc_ids is not None else None
        index_md = self.store.render_index_markdown(
            org_id,
            space_id,
            space_title=space_title,
            allowed_doc_ids=render_allowed,
        )
        return WikiCompileResult(
            entry=entry,
            cross_links=tuple(links),
            mode='heuristic',
            index_markdown=index_md,
        )
