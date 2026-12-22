"""Three-layer self-learning loop for KnowledgeOS v2.

L1: Immutable experience capsule ingestion (human approval/rejection outcomes).
L2: Conflict radar self-healing via ImpactRadar (flags superseded/rejected lineage).
L3: Bounded retrieval weight self-calibration applied on /v2/retrieval:search.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import uuid
from typing import Any, Dict, Iterable, List, Optional, Sequence

from ..contracts.events import OutboxEvent
from ..exceptions import ValidationError
from ..impact.radar import ImpactRadar

APPROVE_BOOST_STEP = 0.15
APPROVE_BOOST_MAX = 0.45
REJECT_PENALTY_STEP = -0.20
REJECT_PENALTY_MIN = -0.50

_VALID_DECISIONS = frozenset(("approved", "rejected"))


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ph(store: Any) -> str:
    return "%s" if hasattr(store, "_pg") else "?"


def _tx(store: Any, org_id: str):
    return store.tenant_scope(org_id) if hasattr(store, "_pg") else store.transaction()


def ensure_learning_tables(store: Any, org_id: str) -> None:
    with _tx(store, org_id):
        store._execute(
            """
            CREATE TABLE IF NOT EXISTS v2_learning_feedback (
                feedback_id TEXT PRIMARY KEY,
                org_id TEXT NOT NULL,
                space_id TEXT NOT NULL,
                decision TEXT NOT NULL,
                capsule_doc_id TEXT NOT NULL,
                capsule_version INTEGER NOT NULL,
                proposal_id TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                actor_id TEXT NOT NULL,
                trace_id TEXT NOT NULL,
                audit_event_id TEXT NOT NULL,
                title TEXT NOT NULL,
                review_note TEXT NOT NULL,
                molecule_ids_json TEXT NOT NULL,
                superseded_doc_ids_json TEXT NOT NULL,
                impact_alerts_created INTEGER NOT NULL,
                weight_delta REAL NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            (),
        )
        store._execute(
            """
            CREATE TABLE IF NOT EXISTS v2_calibration_weights (
                org_id TEXT NOT NULL,
                space_id TEXT NOT NULL,
                doc_id TEXT NOT NULL,
                weight_delta REAL NOT NULL,
                approved_count INTEGER NOT NULL,
                rejected_count INTEGER NOT NULL,
                superseded INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (org_id, space_id, doc_id)
            )
            """,
            (),
        )


def _upsert_calibration_weight(
    store: Any,
    *,
    org_id: str,
    space_id: str,
    doc_id: str,
    delta: float,
    approved_inc: int,
    rejected_inc: int,
    superseded: bool,
    now_iso: str,
) -> float:
    p = _ph(store)
    with _tx(store, org_id):
        rows = store._execute(
            f"SELECT weight_delta, approved_count, rejected_count, superseded "
            f"FROM v2_calibration_weights WHERE org_id={p} AND space_id={p} AND doc_id={p}",
            (org_id, space_id, doc_id),
        )
        if rows:
            cur_delta = float(rows[0][0])
            cur_app = int(rows[0][1])
            cur_rej = int(rows[0][2])
            cur_sup = int(rows[0][3])
            new_delta = max(REJECT_PENALTY_MIN, min(APPROVE_BOOST_MAX, round(cur_delta + delta, 4)))
            new_app = cur_app + approved_inc
            new_rej = cur_rej + rejected_inc
            new_sup = 1 if (cur_sup or superseded) else 0
            store._execute(
                f"UPDATE v2_calibration_weights SET weight_delta={p}, approved_count={p}, "
                f"rejected_count={p}, superseded={p}, updated_at={p} "
                f"WHERE org_id={p} AND space_id={p} AND doc_id={p}",
                (new_delta, new_app, new_rej, new_sup, now_iso, org_id, space_id, doc_id),
            )
            return new_delta
        new_delta = max(REJECT_PENALTY_MIN, min(APPROVE_BOOST_MAX, round(delta, 4)))
        store._execute(
            f"INSERT INTO v2_calibration_weights "
            f"(org_id, space_id, doc_id, weight_delta, approved_count, rejected_count, superseded, updated_at) "
            f"VALUES ({p},{p},{p},{p},{p},{p},{p},{p})",
            (
                org_id,
                space_id,
                doc_id,
                new_delta,
                approved_inc,
                rejected_inc,
                1 if superseded else 0,
                now_iso,
            ),
        )
        return new_delta


def _discover_conflicting_docs(
    client: Any,
    *,
    org_id: str,
    space_id: str,
    new_doc_id: str,
    molecule_ids: Sequence[str],
    explicit_supersedes: Sequence[str],
) -> List[str]:
    """Identify existing documents in the same space that are explicitly superseded or
    earlier capsules targeting the same molecule(s)."""
    found: List[str] = []
    seen = {new_doc_id}
    for doc_id in explicit_supersedes:
        clean = str(doc_id or "").strip()
        if clean and clean not in seen:
            try:
                doc = client.store.get_document(clean)
                if doc.org_id == org_id and doc.kb_id == space_id and not doc.archived:
                    found.append(clean)
                    seen.add(clean)
            except Exception:
                continue

    if molecule_ids:
        mol_set = {m.strip().upper() for m in molecule_ids if str(m).strip()}
        for doc in client.store.list_documents(org_id):
            if doc.doc_id in seen or doc.kb_id != space_id or doc.archived:
                continue
            meta = doc.metadata if isinstance(doc.metadata, dict) else {}
            if meta.get("asset_type") != "experience_capsule":
                continue
            existing_mols = meta.get("molecule_ids") or []
            if isinstance(existing_mols, (list, tuple)):
                overlap = {str(m).strip().upper() for m in existing_mols if str(m).strip()} & mol_set
                if overlap:
                    found.append(doc.doc_id)
                    seen.add(doc.doc_id)
    return found


def record_learning_feedback(
    client: Any,
    *,
    actor: Any,
    space_id: str,
    decision: str,
    title: str,
    content: str,
    proposal_id: str = "",
    agent_id: str = "",
    actor_name: str = "",
    role: str = "",
    review_note: str = "",
    trace_id: str = "",
    audit_event_id: str = "",
    molecule_ids: Sequence[str] = (),
    tags: Sequence[str] = (),
    supersedes_doc_ids: Sequence[str] = (),
    ip_classification: str = "INTERNAL",
    llm_channel_policy: str = "PRIVATE_VPC_ONLY",
    ctx: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Execute the 3-layer self-learning loop atomically for a human-gate review outcome."""
    norm_decision = str(decision or "").strip().lower()
    if norm_decision == "approve":
        norm_decision = "approved"
    elif norm_decision == "reject":
        norm_decision = "rejected"
    if norm_decision not in _VALID_DECISIONS:
        raise ValidationError("decision must be 'approved' or 'rejected'")
    if not space_id.strip() or not title.strip() or not content.strip():
        raise ValidationError("space_id, title, and content are required")

    ensure_learning_tables(client.store, actor.org_id)
    now_iso = _now_iso()
    clean_mols = [str(m).strip() for m in molecule_ids if str(m).strip()]
    clean_tags = sorted(
        {
            "experience_capsule",
            f"outcome:{norm_decision}",
            *(str(t).strip() for t in tags if str(t).strip()),
            *(f"mol:{m}" for m in clean_mols),
        }
    )

    # L1: Persist immutable experience capsule into KnowledgeOS space.
    # If the caller already supplies a structured Markdown business form (starting with "# "),
    # preserve its structure directly instead of wrapping it with a duplicate header.
    stripped_content = content.strip()
    stripped_title = title.strip()
    if stripped_content.startswith("# "):
        capsule_body = stripped_content
    else:
        capsule_body = (
            f"# 经验胶囊 [{norm_decision.upper()}] {stripped_title}\n\n"
            f"- 决策结论：{norm_decision}\n"
            f"- 复核人：{actor_name or actor.user_id} ({role or 'reviewer'})\n"
            f"- 来源数字人：{agent_id or 'unknown'}\n"
            f"- 关联提案：{proposal_id or 'N/A'}\n"
            f"- 关联分子：{', '.join(clean_mols) if clean_mols else 'N/A'}\n"
            f"- 追踪号 traceId：{trace_id or 'N/A'}\n"
            f"- 审计事件 auditEventId：{audit_event_id or 'N/A'}\n"
            f"- 人工复核批注：{review_note.strip() or '无'}\n\n"
            f"## 经验正文\n{stripped_content}\n"
        )
    final_title = (
        stripped_title
        if stripped_title.startswith("[")
        else f"[{norm_decision.upper()}] {stripped_title}"
    )
    capsule_meta = {
        "asset_type": "experience_capsule",
        "learning_decision": norm_decision,
        "proposal_id": proposal_id,
        "agent_id": agent_id or "nexpharma-workbench",
        "trace_id": trace_id,
        "audit_event_id": audit_event_id,
        "review_note": review_note.strip(),
        "molecule_ids": clean_mols,
        "tags": clean_tags,
        "ip_classification": ip_classification,
        "llm_channel_policy": llm_channel_policy,
        "author": f"{actor_name or actor.user_id} ({role or 'reviewer'})",
    }
    version_obj = client.ingest(
        actor,
        space_id,
        capsule_body,
        filename=f"capsule-{proposal_id or uuid.uuid4().hex[:8]}.md",
        title=final_title,
        metadata=capsule_meta,
        **(ctx or {}),
    )
    capsule_doc_id = version_obj.doc_id
    capsule_version = int(version_obj.version)

    # L2: Conflict Radar self-healing via ImpactRadar (never mutates historical evidence)
    superseded_doc_ids = _discover_conflicting_docs(
        client,
        org_id=actor.org_id,
        space_id=space_id,
        new_doc_id=capsule_doc_id,
        molecule_ids=clean_mols,
        explicit_supersedes=supersedes_doc_ids,
    )
    radar = ImpactRadar(client)
    before_alerts = len(client.store.list_impact_alerts(actor.org_id)) if hasattr(client.store, "list_impact_alerts") else 0
    for old_doc_id in superseded_doc_ids:
        try:
            old_doc = client.store.get_document(old_doc_id)
            prev_ver = max(1, int(getattr(old_doc, "latest_version", 1) or 1))
            evt = OutboxEvent(
                event_id=f"evt-learn-{uuid.uuid4().hex[:12]}",
                org_id=actor.org_id,
                aggregate_type="document",
                aggregate_id=old_doc_id,
                event_type="doc.revised",
                payload={
                    "doc_id": old_doc_id,
                    "kb_id": space_id,
                    "version": prev_ver + 1,
                    "previous_version": prev_ver,
                },
                status="pending",
                attempts=0,
                available_at=now_iso,
                created_at=now_iso,
            )
            radar.process(evt)
        except Exception:
            continue
    after_alerts = len(client.store.list_impact_alerts(actor.org_id)) if hasattr(client.store, "list_impact_alerts") else before_alerts
    impact_alerts_created = max(0, after_alerts - before_alerts)

    # L3: Retrieval weight self-calibration
    if norm_decision == "approved":
        capsule_delta = _upsert_calibration_weight(
            client.store,
            org_id=actor.org_id,
            space_id=space_id,
            doc_id=capsule_doc_id,
            delta=APPROVE_BOOST_STEP,
            approved_inc=1,
            rejected_inc=0,
            superseded=False,
            now_iso=now_iso,
        )
        # Demote superseded older capsules so the newly approved one ranks first.
        for old_doc_id in superseded_doc_ids:
            _upsert_calibration_weight(
                client.store,
                org_id=actor.org_id,
                space_id=space_id,
                doc_id=old_doc_id,
                delta=REJECT_PENALTY_STEP / 2.0,
                approved_inc=0,
                rejected_inc=0,
                superseded=True,
                now_iso=now_iso,
            )
    else:
        capsule_delta = _upsert_calibration_weight(
            client.store,
            org_id=actor.org_id,
            space_id=space_id,
            doc_id=capsule_doc_id,
            delta=REJECT_PENALTY_STEP,
            approved_inc=0,
            rejected_inc=1,
            superseded=False,
            now_iso=now_iso,
        )
        for old_doc_id in superseded_doc_ids:
            _upsert_calibration_weight(
                client.store,
                org_id=actor.org_id,
                space_id=space_id,
                doc_id=old_doc_id,
                delta=REJECT_PENALTY_STEP,
                approved_inc=0,
                rejected_inc=1,
                superseded=True,
                now_iso=now_iso,
            )

    feedback_id = f"lfb_{uuid.uuid4().hex[:12]}"
    p = _ph(client.store)
    with _tx(client.store, actor.org_id):
        client.store._execute(
            f"INSERT INTO v2_learning_feedback "
            f"(feedback_id, org_id, space_id, decision, capsule_doc_id, capsule_version, "
            f"proposal_id, agent_id, actor_id, trace_id, audit_event_id, title, review_note, "
            f"molecule_ids_json, superseded_doc_ids_json, impact_alerts_created, weight_delta, created_at) "
            f"VALUES ({','.join([p] * 18)})",
            (
                feedback_id,
                actor.org_id,
                space_id,
                norm_decision,
                capsule_doc_id,
                capsule_version,
                proposal_id,
                agent_id,
                actor.user_id,
                trace_id,
                audit_event_id,
                title.strip(),
                review_note.strip(),
                json.dumps(clean_mols, ensure_ascii=False),
                json.dumps(superseded_doc_ids, ensure_ascii=False),
                impact_alerts_created,
                capsule_delta,
                now_iso,
            ),
        )

    return {
        "ok": True,
        "feedback_id": feedback_id,
        "space_id": space_id,
        "decision": norm_decision,
        "capsule_doc_id": capsule_doc_id,
        "capsule_version": capsule_version,
        "proposal_id": proposal_id,
        "trace_id": trace_id,
        "audit_event_id": audit_event_id,
        "superseded_doc_ids": superseded_doc_ids,
        "impact_alerts_created": impact_alerts_created,
        "calibration_updated": True,
        "weight_delta": capsule_delta,
        "created_at": now_iso,
    }


def apply_learning_calibration(
    store: Any,
    org_id: str,
    space_id: str,
    hits: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Apply persisted L3 retrieval calibration weights to search hit DTOs and re-rank."""
    if not hits:
        return hits
    try:
        ensure_learning_tables(store, org_id)
        p = _ph(store)
        with _tx(store, org_id):
            if space_id:
                rows = store._execute(
                    f"SELECT doc_id, weight_delta, superseded FROM v2_calibration_weights "
                    f"WHERE org_id={p} AND space_id={p}",
                    (org_id, space_id),
                )
            else:
                rows = store._execute(
                    f"SELECT doc_id, weight_delta, superseded FROM v2_calibration_weights "
                    f"WHERE org_id={p}",
                    (org_id,),
                )
    except Exception:
        return hits

    weights: Dict[str, tuple[float, bool]] = {
        str(r[0]): (float(r[1]), bool(r[2])) for r in rows
    }
    if not weights:
        return hits

    calibrated: List[Dict[str, Any]] = []
    for hit in hits:
        item = dict(hit)
        doc_id = str(item.get("doc_id") or item.get("assetId") or item.get("id") or "")
        entry = weights.get(doc_id)
        if entry is not None:
            delta, is_superseded = entry
            base_score = float(item.get("score") or 0.5)
            new_score = round(max(0.01, min(1.0, base_score + delta)), 4)
            item["raw_score_before_learning"] = base_score
            item["score"] = new_score
            item["calibration_delta"] = delta
            item["learning_boost_applied"] = True
            item["superseded_by_learning"] = is_superseded
        else:
            item["calibration_delta"] = 0.0
            item["learning_boost_applied"] = False
            item["superseded_by_learning"] = False
        calibrated.append(item)

    calibrated.sort(key=lambda x: float(x.get("score") or 0.0), reverse=True)
    return calibrated


def get_learning_stats(
    store: Any,
    org_id: str,
    *,
    space_id: str = "",
    limit: int = 20,
) -> Dict[str, Any]:
    ensure_learning_tables(store, org_id)
    p = _ph(store)
    with _tx(store, org_id):
        if space_id:
            fb_rows = store._execute(
                f"SELECT feedback_id, space_id, decision, capsule_doc_id, capsule_version, "
                f"proposal_id, agent_id, trace_id, title, review_note, superseded_doc_ids_json, "
                f"impact_alerts_created, weight_delta, created_at "
                f"FROM v2_learning_feedback WHERE org_id={p} AND space_id={p} "
                f"ORDER BY created_at DESC LIMIT {int(max(1, min(limit, 100)))}",
                (org_id, space_id),
            )
            w_rows = store._execute(
                f"SELECT doc_id, space_id, weight_delta, approved_count, rejected_count, superseded, updated_at "
                f"FROM v2_calibration_weights WHERE org_id={p} AND space_id={p} "
                f"ORDER BY updated_at DESC",
                (org_id, space_id),
            )
        else:
            fb_rows = store._execute(
                f"SELECT feedback_id, space_id, decision, capsule_doc_id, capsule_version, "
                f"proposal_id, agent_id, trace_id, title, review_note, superseded_doc_ids_json, "
                f"impact_alerts_created, weight_delta, created_at "
                f"FROM v2_learning_feedback WHERE org_id={p} "
                f"ORDER BY created_at DESC LIMIT {int(max(1, min(limit, 100)))}",
                (org_id,),
            )
            w_rows = store._execute(
                f"SELECT doc_id, space_id, weight_delta, approved_count, rejected_count, superseded, updated_at "
                f"FROM v2_calibration_weights WHERE org_id={p} "
                f"ORDER BY updated_at DESC",
                (org_id,),
            )

    recent_feedback = [
        {
            "feedback_id": r[0],
            "space_id": r[1],
            "decision": r[2],
            "capsule_doc_id": r[3],
            "capsule_version": int(r[4]),
            "proposal_id": r[5],
            "agent_id": r[6],
            "trace_id": r[7],
            "title": r[8],
            "review_note": r[9],
            "superseded_doc_ids": json.loads(r[10] or "[]"),
            "impact_alerts_created": int(r[11]),
            "weight_delta": float(r[12]),
            "created_at": r[13],
        }
        for r in fb_rows
    ]
    calibrated_docs = [
        {
            "doc_id": r[0],
            "space_id": r[1],
            "weight_delta": float(r[2]),
            "approved_count": int(r[3]),
            "rejected_count": int(r[4]),
            "superseded": bool(r[5]),
            "updated_at": r[6],
        }
        for r in w_rows
    ]
    approved_count = sum(1 for item in recent_feedback if item["decision"] == "approved")
    rejected_count = sum(1 for item in recent_feedback if item["decision"] == "rejected")
    total_impact_alerts = sum(item["impact_alerts_created"] for item in recent_feedback)
    return {
        "ok": True,
        "tenant_id": org_id,
        "space_id": space_id or None,
        "total_capsules": len(recent_feedback),
        "approved_count": approved_count,
        "rejected_count": rejected_count,
        "impact_alerts_count": total_impact_alerts,
        "calibrated_doc_count": len(calibrated_docs),
        "calibrated_docs": calibrated_docs[:25],
        "recent_feedback": recent_feedback,
    }
