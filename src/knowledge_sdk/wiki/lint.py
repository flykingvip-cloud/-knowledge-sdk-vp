"""Karpathy Space Wiki Lint Engine for KnowledgeOS SDK."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from .compiler import WikiLlmProvider, heuristic_extract_terms, heuristic_summary, parse_json_object
from .store import (
    SpaceWikiStore,
    WikiEntry,
    WikiLintIssue,
    WikiLintReport,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def _is_older_than_days(iso_ts: str, days: int) -> bool:
    try:
        dt = datetime.fromisoformat(iso_ts.replace('Z', '+00:00'))
        return datetime.now(timezone.utc) - dt > timedelta(days=days)
    except Exception:
        return False


class SpaceWikiLintEngine:
    """Health-checks a space for conflicts, stale docs, missing cross-refs, orphans & gaps."""

    def __init__(
        self,
        store: SpaceWikiStore,
        *,
        llm_provider: Optional[WikiLlmProvider] = None,
    ) -> None:
        self.store = store
        self.llm_provider = llm_provider

    def lint_space(
        self,
        *,
        org_id: str,
        space_id: str,
        docs: list[dict[str, Any]],
        llm_provider: Optional[WikiLlmProvider] = None,
        allowed_doc_ids: Optional[set[str]] = None,
        persist_report: bool = True,
    ) -> WikiLintReport:
        provider = llm_provider or self.llm_provider
        existing = {
            e.doc_id: e
            for e in self.store.list_entries(org_id, space_id, allowed_doc_ids=allowed_doc_ids)
        }

        # Ensure every authorized document in the space has a compiled entry
        for doc in docs:
            doc_id = str(doc.get('doc_id') or '').strip()
            if not doc_id:
                continue
            if allowed_doc_ids is not None and doc_id not in allowed_doc_ids:
                continue
            title = str(doc.get('title') or doc_id).strip()
            content = str(doc.get('content') or '')
            gov_status = str(doc.get('governance_status') or doc.get('freshness_state') or 'active')
            if doc_id not in existing:
                entry = WikiEntry(
                    space_id=space_id,
                    doc_id=doc_id,
                    title=title,
                    one_line_summary=heuristic_summary(title, content),
                    entities=heuristic_extract_terms(title, content),
                    governance_status=gov_status,
                )
                if persist_report:
                    self.store.upsert_entry(org_id, entry)
                existing[doc_id] = entry

        entries = list(existing.values())
        links = self.store.list_links(org_id, space_id, allowed_doc_ids=allowed_doc_ids)
        issues: list[WikiLintIssue] = []
        linked_doc_ids: set[str] = set()
        existing_pairs: set[tuple[str, str]] = set()

        for link in links:
            linked_doc_ids.add(link.source_doc_id)
            linked_doc_ids.add(link.target_doc_id)
            pair = tuple(sorted((link.source_doc_id, link.target_doc_id)))
            existing_pairs.add((pair[0], pair[1]))
            if link.relation == 'conflict':
                src_title = existing[link.source_doc_id].title if link.source_doc_id in existing else link.source_doc_id
                tgt_title = link.target_title or (
                    existing[link.target_doc_id].title if link.target_doc_id in existing else link.target_doc_id
                )
                issues.append(
                    WikiLintIssue(
                        id=f'lint-conflict-{link.source_doc_id}-{link.target_doc_id}',
                        kind='conflict',
                        severity='high',
                        title=f'潜在口径冲突：{src_title}',
                        detail=link.reason or '文档间存在冲突标注',
                        doc_ids=(link.source_doc_id, link.target_doc_id),
                        doc_titles=(src_title, tgt_title),
                        suggested_action='对比两份文档口径差异，确认以最新版为准',
                    )
                )

        # 1. Stale / pending review documents
        for entry in entries:
            if entry.governance_status in ('pending', 'stale', 'expired', 'draft', 'reviewing', 'candidate'):
                issues.append(
                    WikiLintIssue(
                        id=f'lint-stale-{entry.doc_id}',
                        kind='stale',
                        severity='medium',
                        title=f'待复审/超期文档：{entry.title}',
                        detail=f'文档当前状态为 {entry.governance_status}，建议尽快复审确认。',
                        doc_ids=(entry.doc_id,),
                        doc_titles=(entry.title,),
                        suggested_action='前往治理队列确认或更新版本',
                    )
                )
            elif _is_older_than_days(entry.updated_at, 90):
                issues.append(
                    WikiLintIssue(
                        id=f'lint-age-{entry.doc_id}',
                        kind='stale',
                        severity='low',
                        title=f'超 90 天未复审：{entry.title}',
                        detail='文档超过 90 天未更新，可能已被新资料替代。',
                        doc_ids=(entry.doc_id,),
                        doc_titles=(entry.title,),
                        suggested_action='复审时效性或标记替代版本',
                    )
                )

        # 2. Missing cross-references (shared >= 2 terms without explicit link)
        for i in range(len(entries)):
            for j in range(i + 1, len(entries)):
                a, b = entries[i], entries[j]
                pair = tuple(sorted((a.doc_id, b.doc_id)))
                if (pair[0], pair[1]) in existing_pairs:
                    continue
                a_terms = {t.lower() for t in (*a.entities, *a.concepts)}
                shared = sorted({t for t in (*b.entities, *b.concepts) if t.lower() in a_terms})
                if len(shared) >= 2:
                    issues.append(
                        WikiLintIssue(
                            id=f'lint-xref-{a.doc_id}-{b.doc_id}',
                            kind='missing_cross_ref',
                            severity='low',
                            title=f'发现缺失交叉关联：{a.title} ↔ {b.title}',
                            detail=f"共享核心概念「{'、'.join(shared[:3])}」，尚未建立血缘关联。",
                            doc_ids=(a.doc_id, b.doc_id),
                            doc_titles=(a.title, b.title),
                            suggested_action='确认建立交叉引用并纳入关系图谱',
                        )
                    )

        # 3. Orphan documents
        if len(entries) >= 2:
            for orphan in [e for e in entries if e.doc_id not in linked_doc_ids][:5]:
                issues.append(
                    WikiLintIssue(
                        id=f'lint-orphan-{orphan.doc_id}',
                        kind='orphan',
                        severity='low',
                        title=f'孤立文档：{orphan.title}',
                        detail='该文档在当前空间内暂无上游依据或下游关联。',
                        doc_ids=(orphan.doc_id,),
                        doc_titles=(orphan.title,),
                        suggested_action='补充关联来源或确认空间归属',
                    )
                )

        # 4. Optional LLM semantic conflict & knowledge-gap pass
        mode = 'heuristic'
        if provider is not None and len(entries) >= 2:
            catalog = '\n'.join(
                f'- [{e.doc_id}] {e.title}: {e.one_line_summary}' for e in entries[:25]
            )
            prompt = '\n'.join((
                '你是企业知识库巡检专家（Wiki Lint）。请扫描下方空间知识目录，识别【文档间的口径矛盾】和【缺少专门文档的知识空白】，输出严格 JSON：',
                '{"conflicts":[{"docIds":["id1","id2"],"title":"冲突简述","detail":"矛盾点说明"}],"gaps":[{"title":"缺失主题","detail":"原因"}]}',
                f'【空间目录】\n{catalog}',
            ))
            try:
                raw_out = provider.complete(prompt, max_tokens=520)
            except Exception:
                raw_out = None
            parsed = parse_json_object(raw_out or '') if raw_out else None
            if parsed is not None:
                mode = 'llm'
                for c in (parsed.get('conflicts') or ())[:4]:
                    if not isinstance(c, dict):
                        continue
                    valid_ids = tuple(str(i) for i in (c.get('docIds') or ()) if str(i) in existing)
                    c_title = str(c.get('title') or '').strip()
                    if len(valid_ids) >= 2 and c_title:
                        issues.insert(
                            0,
                            WikiLintIssue(
                                id=f"lint-llm-conflict-{'-'.join(valid_ids)}",
                                kind='conflict',
                                severity='high',
                                title=c_title,
                                detail=str(c.get('detail') or 'LLM 巡检发现文档间口径差异').strip(),
                                doc_ids=valid_ids,
                                doc_titles=tuple(existing[i].title for i in valid_ids),
                                suggested_action='核对原文并确认权威版本',
                            ),
                        )
                for idx, g in enumerate((parsed.get('gaps') or ())[:3]):
                    if not isinstance(g, dict):
                        continue
                    g_title = str(g.get('title') or '').strip()
                    if g_title:
                        issues.append(
                            WikiLintIssue(
                                id=f'lint-llm-gap-{idx}',
                                kind='knowledge_gap',
                                severity='medium',
                                title=f'知识空白：{g_title}',
                                detail=str(g.get('detail') or '空间内多次涉及该主题，建议补充文档').strip(),
                                doc_ids=(),
                                doc_titles=(),
                                suggested_action='新建或上传该主题的权威文档',
                            )
                        )

        counts = {
            'conflict': sum(1 for i in issues if i.kind == 'conflict'),
            'stale': sum(1 for i in issues if i.kind == 'stale'),
            'orphan': sum(1 for i in issues if i.kind == 'orphan'),
            'missing_cross_ref': sum(1 for i in issues if i.kind == 'missing_cross_ref'),
            'knowledge_gap': sum(1 for i in issues if i.kind == 'knowledge_gap'),
        }
        report = WikiLintReport(
            space_id=space_id,
            ran_at=_now_iso(),
            mode=mode,
            scanned_doc_count=len(entries),
            counts=counts,
            issues=tuple(issues[:20]),
            auto_delete_forbidden=True,
        )
        if persist_report:
            self.store.save_lint_report(org_id, report)
            self.store.append_log(
                org_id,
                space_id,
                'lint',
                f'空间巡检完成（{len(entries)} 篇文档）',
                f"冲突 {counts['conflict']} · 待复审 {counts['stale']} · 缺失关联 {counts['missing_cross_ref']} · 孤立 {counts['orphan']} · 空白 {counts['knowledge_gap']}",
            )
        return report
