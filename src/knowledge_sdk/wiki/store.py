"""Tenant- and space-isolated Wiki Store backed by SidecarStoreProtocol.

Stores compiled wiki entries (`index.md`), cross-document links, lint reports,
and append-only chronological logs (`log.md`) without introducing any parallel
database engine. Works identically on SQLiteSidecarStore and PostgresSidecarStore.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional
import uuid

from ..storage.sidecar_protocol import SidecarStoreProtocol, assert_safe_sidecar_payload

WIKI_ENTRIES_TABLE = 'wiki_entries'
WIKI_LINKS_TABLE = 'wiki_cross_links'
WIKI_LINT_TABLE = 'wiki_lint_reports'
WIKI_LOGS_TABLE = 'wiki_logs'


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


@dataclass(frozen=True)
class WikiEntry:
    space_id: str
    doc_id: str
    title: str
    one_line_summary: str
    entities: tuple[str, ...] = ()
    concepts: tuple[str, ...] = ()
    version_label: str = ''
    source_kind: str = 'document'
    governance_status: str = 'active'
    updated_at: str = field(default_factory=_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            'space_id': self.space_id,
            'doc_id': self.doc_id,
            'title': self.title,
            'one_line_summary': self.one_line_summary,
            'entities': list(self.entities),
            'concepts': list(self.concepts),
            'version_label': self.version_label,
            'source_kind': self.source_kind,
            'governance_status': self.governance_status,
            'updated_at': self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> 'WikiEntry':
        return cls(
            space_id=str(data.get('space_id') or ''),
            doc_id=str(data.get('doc_id') or ''),
            title=str(data.get('title') or ''),
            one_line_summary=str(data.get('one_line_summary') or ''),
            entities=tuple(str(x) for x in (data.get('entities') or ())),
            concepts=tuple(str(x) for x in (data.get('concepts') or ())),
            version_label=str(data.get('version_label') or ''),
            source_kind=str(data.get('source_kind') or 'document'),
            governance_status=str(data.get('governance_status') or 'active'),
            updated_at=str(data.get('updated_at') or _now_iso()),
        )


@dataclass(frozen=True)
class WikiCrossLink:
    space_id: str
    source_doc_id: str
    target_doc_id: str
    target_title: str
    relation: str  # source | similar | conflict | version
    reason: str
    trust_tier: str = 'inferred'  # verified_fact | inferred
    updated_at: str = field(default_factory=_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> 'WikiCrossLink':
        return cls(
            space_id=str(data.get('space_id') or ''),
            source_doc_id=str(data.get('source_doc_id') or ''),
            target_doc_id=str(data.get('target_doc_id') or ''),
            target_title=str(data.get('target_title') or ''),
            relation=str(data.get('relation') or 'similar'),
            reason=str(data.get('reason') or ''),
            trust_tier=str(data.get('trust_tier') or 'inferred'),
            updated_at=str(data.get('updated_at') or _now_iso()),
        )


@dataclass(frozen=True)
class WikiLintIssue:
    id: str
    kind: str  # conflict | stale | orphan | missing_cross_ref | knowledge_gap
    severity: str  # high | medium | low
    title: str
    detail: str
    doc_ids: tuple[str, ...]
    doc_titles: tuple[str, ...]
    suggested_action: str

    def to_dict(self) -> dict[str, Any]:
        return {
            'id': self.id,
            'kind': self.kind,
            'severity': self.severity,
            'title': self.title,
            'detail': self.detail,
            'doc_ids': list(self.doc_ids),
            'doc_titles': list(self.doc_titles),
            'suggested_action': self.suggested_action,
        }


@dataclass(frozen=True)
class WikiLintReport:
    space_id: str
    ran_at: str
    mode: str  # llm | heuristic
    scanned_doc_count: int
    counts: dict[str, int]
    issues: tuple[WikiLintIssue, ...]
    auto_delete_forbidden: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            'space_id': self.space_id,
            'ran_at': self.ran_at,
            'mode': self.mode,
            'scanned_doc_count': self.scanned_doc_count,
            'counts': dict(self.counts),
            'issues': [i.to_dict() for i in self.issues],
            'auto_delete_forbidden': self.auto_delete_forbidden,
        }


@dataclass(frozen=True)
class WikiLogEntry:
    log_id: str
    space_id: str
    timestamp: str
    operation: str  # ingest | query_archive | lint | compile
    title: str
    detail: str = ''
    doc_id: str = ''

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def filter_lint_report(
    report: Optional[dict[str, Any]],
    allowed_doc_ids: Optional[set[str]] = None,
    *,
    include_space_gaps: bool = True,
) -> Optional[dict[str, Any]]:
    """Return an ACL-filtered copy of a persisted lint report (zero side-channel)."""
    if report is None:
        return None
    if allowed_doc_ids is None:
        return report
    raw_issues = report.get('issues') if isinstance(report.get('issues'), list) else []
    safe_issues: list[dict[str, Any]] = []
    for item in raw_issues:
        if not isinstance(item, dict):
            continue
        doc_ids = [str(d) for d in (item.get('doc_ids') or ()) if str(d)]
        if doc_ids:
            if not all(d in allowed_doc_ids for d in doc_ids):
                continue
            safe_issues.append(item)
        elif include_space_gaps:
            safe_issues.append(item)
    counts = {
        'conflict': sum(1 for i in safe_issues if i.get('kind') == 'conflict'),
        'stale': sum(1 for i in safe_issues if i.get('kind') == 'stale'),
        'orphan': sum(1 for i in safe_issues if i.get('kind') == 'orphan'),
        'missing_cross_ref': sum(1 for i in safe_issues if i.get('kind') == 'missing_cross_ref'),
        'knowledge_gap': sum(1 for i in safe_issues if i.get('kind') == 'knowledge_gap'),
    }
    filtered = dict(report)
    filtered['scanned_doc_count'] = len(allowed_doc_ids) if not include_space_gaps else int(report.get('scanned_doc_count') or len(allowed_doc_ids))
    filtered['counts'] = counts
    filtered['issues'] = safe_issues
    return filtered


class SpaceWikiStore:
    """Persistent wiki catalog, cross-links, lint reports, and log timeline."""

    def __init__(self, sidecar: SidecarStoreProtocol) -> None:
        self.sidecar = sidecar

    @staticmethod
    def _entry_id(space_id: str, doc_id: str) -> str:
        return f'we:{space_id}:{doc_id}'

    @staticmethod
    def _link_id(space_id: str, source_doc_id: str, target_doc_id: str, relation: str) -> str:
        return f'wl:{space_id}:{source_doc_id}:{target_doc_id}:{relation}'

    @staticmethod
    def _lint_id(space_id: str) -> str:
        return f'wlint:{space_id}'

    def upsert_entry(self, org_id: str, entry: WikiEntry) -> None:
        payload = entry.to_dict()
        assert_safe_sidecar_payload(payload)
        search_text = ' '.join(
            [entry.title, entry.one_line_summary, *entry.entities, *entry.concepts]
        )
        self.sidecar.put_record(
            WIKI_ENTRIES_TABLE,
            org_id,
            self._entry_id(entry.space_id, entry.doc_id),
            payload,
            kind=entry.space_id,
            status='active',
            search_text=search_text,
        )

    def delete_entry(self, org_id: str, space_id: str, doc_id: str) -> bool:
        return self.sidecar.delete_record(WIKI_ENTRIES_TABLE, org_id, self._entry_id(space_id, doc_id))

    def list_entries(
        self,
        org_id: str,
        space_id: str,
        *,
        limit: int = 500,
        allowed_doc_ids: Optional[set[str]] = None,
    ) -> list[WikiEntry]:
        rows = self.sidecar.list_records(WIKI_ENTRIES_TABLE, org_id, kind=space_id, limit=limit)
        entries = [WikiEntry.from_dict(r) for r in rows]
        if allowed_doc_ids is not None:
            entries = [e for e in entries if e.doc_id in allowed_doc_ids]
        entries.sort(key=lambda e: e.updated_at, reverse=True)
        return entries

    def replace_outgoing_links(
        self,
        org_id: str,
        space_id: str,
        source_doc_id: str,
        links: list[WikiCrossLink],
    ) -> None:
        existing = self.sidecar.list_records(WIKI_LINKS_TABLE, org_id, kind=space_id, limit=1000)
        for row in existing:
            if row.get('source_doc_id') == source_doc_id:
                rec_id = self._link_id(
                    space_id,
                    source_doc_id,
                    str(row.get('target_doc_id') or ''),
                    str(row.get('relation') or 'similar'),
                )
                self.sidecar.delete_record(WIKI_LINKS_TABLE, org_id, rec_id)
        for link in links:
            if link.source_doc_id == link.target_doc_id:
                continue
            payload = link.to_dict()
            assert_safe_sidecar_payload(payload)
            self.sidecar.put_record(
                WIKI_LINKS_TABLE,
                org_id,
                self._link_id(space_id, link.source_doc_id, link.target_doc_id, link.relation),
                payload,
                kind=space_id,
                status='active',
                search_text=f'{link.relation} {link.target_title} {link.reason}',
            )

    def list_links(
        self,
        org_id: str,
        space_id: str,
        *,
        limit: int = 1000,
        allowed_doc_ids: Optional[set[str]] = None,
    ) -> list[WikiCrossLink]:
        rows = self.sidecar.list_records(WIKI_LINKS_TABLE, org_id, kind=space_id, limit=limit)
        links = [WikiCrossLink.from_dict(r) for r in rows]
        if allowed_doc_ids is not None:
            links = [
                l for l in links
                if l.source_doc_id in allowed_doc_ids and l.target_doc_id in allowed_doc_ids
            ]
        return links

    def save_lint_report(self, org_id: str, report: WikiLintReport) -> None:
        payload = report.to_dict()
        assert_safe_sidecar_payload(payload)
        self.sidecar.put_record(
            WIKI_LINT_TABLE,
            org_id,
            self._lint_id(report.space_id),
            payload,
            kind=report.space_id,
            status='active',
        )

    def get_last_lint_report(
        self,
        org_id: str,
        space_id: str,
        *,
        allowed_doc_ids: Optional[set[str]] = None,
        include_space_gaps: bool = True,
    ) -> Optional[dict[str, Any]]:
        report = self.sidecar.get_record(WIKI_LINT_TABLE, org_id, self._lint_id(space_id))
        return filter_lint_report(report, allowed_doc_ids=allowed_doc_ids, include_space_gaps=include_space_gaps)

    def append_log(
        self,
        org_id: str,
        space_id: str,
        operation: str,
        title: str,
        detail: str = '',
        *,
        doc_id: str = '',
    ) -> WikiLogEntry:
        ts = _now_iso()
        log_id = f'wlog:{space_id}:{ts}:{uuid.uuid4().hex[:8]}'
        entry = WikiLogEntry(
            log_id=log_id,
            space_id=space_id,
            timestamp=ts[:16].replace('T', ' '),
            operation=operation,
            title=title.strip(),
            detail=detail.strip(),
            doc_id=doc_id.strip(),
        )
        payload = entry.to_dict()
        assert_safe_sidecar_payload(payload)
        self.sidecar.put_record(
            WIKI_LOGS_TABLE,
            org_id,
            log_id,
            payload,
            kind=space_id,
            status='active',
        )
        return entry

    def list_logs(
        self,
        org_id: str,
        space_id: str,
        *,
        limit: int = 20,
        allowed_doc_ids: Optional[set[str]] = None,
        include_space_logs: bool = True,
    ) -> list[WikiLogEntry]:
        rows = self.sidecar.list_records(WIKI_LOGS_TABLE, org_id, kind=space_id, limit=500)
        entries = [
            WikiLogEntry(
                log_id=str(r.get('log_id') or ''),
                space_id=str(r.get('space_id') or space_id),
                timestamp=str(r.get('timestamp') or ''),
                operation=str(r.get('operation') or 'ingest'),
                title=str(r.get('title') or ''),
                detail=str(r.get('detail') or ''),
                doc_id=str(r.get('doc_id') or ''),
            )
            for r in rows
        ]
        if allowed_doc_ids is not None:
            entries = [
                e for e in entries
                if (e.doc_id and e.doc_id in allowed_doc_ids)
                or (not e.doc_id and include_space_logs)
            ]
        entries.sort(key=lambda e: e.log_id, reverse=True)
        return entries[:limit]

    def render_index_markdown(
        self,
        org_id: str,
        space_id: str,
        *,
        space_title: Optional[str] = None,
        allowed_doc_ids: Optional[set[str]] = None,
    ) -> str:
        entries = self.list_entries(org_id, space_id, allowed_doc_ids=allowed_doc_ids)
        links = self.list_links(org_id, space_id, allowed_doc_ids=allowed_doc_ids)
        lines = [
            f'# {space_title or space_id} — 空间知识目录 (index.md)',
            '',
            f'> 共收录 {len(entries)} 份已编译文档 · {len(links)} 条跨文档关联',
            '',
        ]
        if not entries:
            lines.append('_暂无已编译文档。_')
            return '\n'.join(lines) + '\n'
        lines.append('## 文档目录')
        lines.append('')
        for entry in entries:
            ver = f' ({entry.version_label})' if entry.version_label else ''
            tags = f" · 标签: {' / '.join(entry.entities[:5])}" if entry.entities else ''
            lines.append(f'- **{entry.title}**{ver} `[{entry.doc_id}]`{tags}')
            lines.append(f'  - 摘要：{entry.one_line_summary}')
            out = [l for l in links if l.source_doc_id == entry.doc_id][:4]
            if out:
                summary = '；'.join(f'{l.relation}→{l.target_title or l.target_doc_id}' for l in out)
                lines.append(f'  - 关联：{summary}')
        return '\n'.join(lines) + '\n'

    def render_log_markdown(
        self,
        org_id: str,
        space_id: str,
        *,
        limit: int = 30,
        allowed_doc_ids: Optional[set[str]] = None,
        include_space_logs: bool = True,
    ) -> str:
        logs = self.list_logs(
            org_id,
            space_id,
            limit=limit,
            allowed_doc_ids=allowed_doc_ids,
            include_space_logs=include_space_logs,
        )
        lines: list[str] = []
        for item in logs:
            lines.append(f'## [{item.timestamp}] {item.operation} | {item.title}')
            if item.detail:
                lines.append(f'- {item.detail}')
            lines.append('')
        return '\n'.join(lines)
