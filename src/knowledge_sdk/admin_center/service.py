"""Enterprise Knowledge Management Center Service (M1 Unified MVP + M2 Continuous Governance + M3/M4 Bridge).

Pure Python stdlib (zero external dependencies), sharing the exact SQLiteSidecarStore
and LocalKnowledgeClient without touching Core SQLite schema v6 or frozen /v2/spaces routes.
"""
from __future__ import annotations

import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from ..exceptions import ConflictError, NotFoundError, PermissionDeniedError, ValidationError
from .bridge import EDEIBridgeAdapter
from .models import (
    ADMIN_CENTER_CONTRACT_VERSION,
    ASSET_KINDS,
    CLEARANCE_RANK,
    FRESHNESS_STATES,
    PUBLICATION_STATES,
    SPACE_TYPES,
    AdminPrincipalContext,
    assert_immutable_principal_id,
    assert_no_sensitive_fields,
    assert_valid_tenant_id,
    evaluate_orthogonal_freshness,
    normalize_usage_purposes,
    sha256_text,
    utc_now,
    validate_acl_update,
)


def _jaccard_similarity(text_a: str, text_b: str) -> float:
    tok_a = {w for w in text_a.lower().replace("\n", " ").split() if len(w) >= 2}
    tok_b = {w for w in text_b.lower().replace("\n", " ").split() if len(w) >= 2}
    if not tok_a or not tok_b:
        return 0.0
    return len(tok_a & tok_b) / len(tok_a | tok_b)


class EnterpriseAdminCenterService:
    """Thread-safe service powering /v2/admin/*, /v2/bridge:tombstone, and /v2/learning:feedback."""

    def __init__(
        self,
        sidecar: Any,
        *,
        core_client: Any = None,
        ekf_service: Any = None,
    ) -> None:
        self.sidecar = sidecar
        self.core_client = core_client
        self.ekf = ekf_service
        self.bridge = EDEIBridgeAdapter(sidecar, ekf_service=ekf_service)
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    # Internal Audit & Authorization Helpers
    # ------------------------------------------------------------------

    def _audit(
        self,
        tenant_id: str,
        principal_id: str,
        action: str,
        *,
        target_ref: str = "",
        detail: str = "",
        status: str = "allowed",
    ) -> str:
        audit_id = f"aud_{uuid.uuid4().hex[:14]}"
        self.sidecar.put_record(
            "admin_audit_logs",
            tenant_id,
            audit_id,
            {
                "audit_id": audit_id,
                "tenant_id": tenant_id,
                "action": action,
                "actor_principal_id": principal_id,
                "target_ref": target_ref,
                "detail": detail,
                "status": status,
                "recorded_at": utc_now(),
            },
            kind=action.split(".")[0],
            status=status,
        )
        return audit_id

    def _can_read_asset(self, principal: AdminPrincipalContext, asset: dict[str, Any], space: Optional[dict[str, Any]]) -> bool:
        if asset.get("tenant_id") != principal.tenant_id:
            return False
        if asset.get("tombstoned") or asset.get("logical_revocation_barrier"):
            return False
        if not principal.has_content_read:
            return False
        acl = (space or {}).get("acl") or {}
        override = asset.get("acl_override") or {}
        effective_level = override.get("access_level") or acl.get("access_level") or "department"
        req_clr = override.get("required_clearance") or acl.get("required_clearance") or "internal"
        if CLEARANCE_RANK.get(principal.clearance_level, 1) < CLEARANCE_RANK.get(req_clr, 2):
            return False
        if effective_level == "org_public":
            return True
        if effective_level == "personal_only":
            allowed_p = set(acl.get("allowed_principal_ids") or ()) | set(override.get("allowed_principal_ids") or ())
            allowed_p.add(str(asset.get("owner_principal_id") or ""))
            return principal.principal_id in allowed_p
        if effective_level == "department":
            allowed_d = set(acl.get("allowed_department_ids") or ()) | set(override.get("allowed_department_ids") or ())
            return not allowed_d or bool(set(principal.department_ids) & allowed_d)
        if effective_level == "role_clearance":
            allowed_r = set(acl.get("allowed_role_codes") or ()) | set(override.get("allowed_role_codes") or ())
            return not allowed_r or bool(set(principal.role_codes) & allowed_r)
        return False

    # ------------------------------------------------------------------
    # Deterministic Demo / Baseline Seeding
    # ------------------------------------------------------------------

    def seed_demo_if_empty(self, tenant_id: str = "demo-org") -> None:
        with self._lock:
            tid = assert_valid_tenant_id(tenant_id)
            if self.sidecar.list_records("admin_spaces", tid, limit=1):
                return
            now = datetime.now(timezone.utc)
            now_iso = now.isoformat()

            spaces = [
                {
                    "space_id": "spc_enterprise_sop",
                    "tenant_id": tid,
                    "name": "企业级制度与标准 SOP 空间",
                    "space_type": "enterprise",
                    "owner_department_id": None,
                    "steward_principal_ids": ["prn_admin_001"],
                    "quota_bytes": 50 * 1024 * 1024,
                    "acl": {
                        "access_level": "org_public",
                        "inherit_mode": "shrink_only",
                        "allowed_department_ids": [],
                        "allowed_role_codes": [],
                        "allowed_principal_ids": [],
                        "required_clearance": "public",
                        "usage_purposes": ["agent_rag", "human_search"],
                        "policy_generation": 2,
                        "elevation_approval_ref": None,
                    },
                    "created_at": now_iso,
                    "updated_at": now_iso,
                },
                {
                    "space_id": "spc_team_customer360",
                    "tenant_id": tid,
                    "name": "销售与财务 · 客户全景协同空间",
                    "space_type": "team",
                    "owner_department_id": "engineering",
                    "steward_principal_ids": ["prn_steward_eng_01", "prn_admin_001"],
                    "quota_bytes": 30 * 1024 * 1024,
                    "acl": {
                        "access_level": "role_clearance",
                        "inherit_mode": "shrink_only",
                        "allowed_department_ids": ["engineering", "marketing"],
                        "allowed_role_codes": ["sales", "finance", "engineering"],
                        "allowed_principal_ids": [],
                        "required_clearance": "internal",
                        "usage_purposes": ["agent_rag"],
                        "policy_generation": 4,
                        "elevation_approval_ref": None,
                    },
                    "created_at": now_iso,
                    "updated_at": now_iso,
                },
                {
                    "space_id": "spc_pharma_rd",
                    "tenant_id": tid,
                    "name": "灵犀药枢 · 高敏研发与分子指针空间",
                    "space_type": "team",
                    "owner_department_id": "engineering",
                    "steward_principal_ids": ["prn_steward_eng_01"],
                    "quota_bytes": 20 * 1024 * 1024,
                    "acl": {
                        "access_level": "role_clearance",
                        "inherit_mode": "shrink_only",
                        "allowed_department_ids": ["engineering"],
                        "allowed_role_codes": ["engineering", "finance"],
                        "allowed_principal_ids": [],
                        "required_clearance": "confidential",
                        "usage_purposes": ["agent_rag"],
                        "policy_generation": 5,
                        "elevation_approval_ref": None,
                    },
                    "created_at": now_iso,
                    "updated_at": now_iso,
                },
                {
                    "space_id": "spc_personal_lead",
                    "tenant_id": tid,
                    "name": "研发负责人个人知识空间",
                    "space_type": "personal",
                    "owner_department_id": "engineering",
                    "steward_principal_ids": ["prn_steward_eng_01"],
                    "quota_bytes": 10 * 1024 * 1024,
                    "acl": {
                        "access_level": "personal_only",
                        "inherit_mode": "shrink_only",
                        "allowed_department_ids": [],
                        "allowed_role_codes": [],
                        "allowed_principal_ids": ["prn_steward_eng_01"],
                        "required_clearance": "confidential",
                        "usage_purposes": ["agent_rag"],
                        "policy_generation": 1,
                        "elevation_approval_ref": None,
                    },
                    "created_at": now_iso,
                    "updated_at": now_iso,
                },
            ]
            for sp in spaces:
                self.sidecar.put_record("admin_spaces", tid, sp["space_id"], sp, kind=sp["space_type"], status="active")

            def _make_asset(
                asset_id: str,
                space_id: str,
                asset_kind: str,
                title: str,
                content: str,
                owner: str,
                *,
                pub_state: str = "published",
                review_cycle_days: Optional[int] = 90,
                due_delta_days: int = 45,
                hits_30d: int = 12,
                version: int = 1,
                policy_generation: int = 2,
                sink_mode: Optional[str] = None,
                source_system_id: str = "knowledge_sdk",
                pointer_ref: Optional[str] = None,
                projection_id: Optional[str] = None,
                account_binding_ref: Optional[str] = None,
                upstream_asset_ids: Optional[list[str]] = None,
                created_days_ago: int = 14,
            ) -> dict[str, Any]:
                due_iso = (now + timedelta(days=due_delta_days)).isoformat() if review_cycle_days else None
                fresh = evaluate_orthogonal_freshness(
                    review_cycle_days=review_cycle_days,
                    next_review_at=due_iso,
                    now=now,
                )
                body_sha = sha256_text(content) if content else None
                created_iso = (now - timedelta(days=created_days_ago)).isoformat()
                return {
                    "asset_id": asset_id,
                    "tenant_id": tid,
                    "space_id": space_id,
                    "core_doc_id": asset_id if asset_kind in ("uploaded_document", "sop") else None,
                    "asset_kind": asset_kind,
                    "title": title,
                    "version": version,
                    "versions": [
                        {"version": 1, "content": content, "sha256": body_sha, "updated_at": created_iso, "note": "Initial version"}
                    ]
                    if version == 1
                    else [
                        {"version": 1, "content": content + "\n[v1 baseline]", "sha256": sha256_text(content + "\n[v1 baseline]"), "updated_at": created_iso, "note": "v1 initial"},
                        {"version": 2, "content": content, "sha256": body_sha, "updated_at": now_iso, "note": "v2 policy update"},
                    ],
                    "content": content,
                    "owner_principal_id": owner,
                    "content_sha256": body_sha,
                    "size_bytes": len(content.encode("utf-8")) if content else 0,
                    "chunk_count": max(1, len(content) // 180) if content else 0,
                    "publication_state": pub_state,
                    "freshness_state": fresh,
                    "review_cycle_days": review_cycle_days,
                    "next_review_at": due_iso,
                    "usage_purposes": ["agent_rag", "human_search"] if asset_kind == "sop" else ["agent_rag"],
                    "acl_override": None,
                    "policy_generation": policy_generation,
                    "tombstoned": False,
                    "logical_revocation_barrier": False,
                    "cache_purged": False,
                    "sink_mode": sink_mode,
                    "source_system_id": source_system_id,
                    "pointer_ref": pointer_ref,
                    "projection_id": projection_id,
                    "account_binding_ref": account_binding_ref,
                    "upstream_asset_ids": upstream_asset_ids or [],
                    "hits_30d": hits_30d,
                    "created_at": created_iso,
                    "updated_at": now_iso,
                }

            assets = [
                _make_asset(
                    "ast_sop_credit_2026",
                    "spc_enterprise_sop",
                    "sop",
                    "企业客户授信与 Net 45 账期审批 SOP",
                    "标准授信审批流程：单笔合同超过 200 万需财务总监与风控双签，默认账期 Net 45 天，逾期 15 天触发应收预警。",
                    "prn_admin_001",
                    version=2,
                    review_cycle_days=90,
                    due_delta_days=35,
                    hits_30d=48,
                    created_days_ago=25,
                ),
                _make_asset(
                    "ast_sop_old_procurement",
                    "spc_enterprise_sop",
                    "sop",
                    "2024 供应商准入复核 SOP（超期未复审）",
                    "供应商准入需提交 ISO9001 证书与财务审计报告，年度复核周期 180 天，超期必须重新发起复审。",
                    "prn_admin_001",
                    review_cycle_days=180,
                    due_delta_days=-42,
                    hits_30d=6,
                    created_days_ago=65,
                ),
                _make_asset(
                    "ast_doc_abc_contract",
                    "spc_team_customer360",
                    "uploaded_document",
                    "ABC 制造 2026 年度框架供货与付款协议",
                    "ABC Manufacturing 框架协议条款：二期产线首付款比例 35%，验收后 15 个工作日结清尾款，质量保证期 24 个月。",
                    "prn_steward_eng_01",
                    review_cycle_days=180,
                    due_delta_days=120,
                    hits_30d=34,
                    created_days_ago=18,
                ),
                _make_asset(
                    "ast_doc_abc_contract_copy",
                    "spc_team_customer360",
                    "uploaded_document",
                    "ABC 制造 2026 年度框架供货协议（销售部整理版）",
                    "ABC Manufacturing 框架协议条款：二期产线首付款比例 35%，验收后 15 个工作日结清尾款，质量保证期 24 个月（含销售备注）。",
                    "prn_emp_mkt_01",
                    review_cycle_days=180,
                    due_delta_days=110,
                    hits_30d=4,
                    created_days_ago=10,
                ),
                _make_asset(
                    "ast_doc_legacy_archive",
                    "spc_team_customer360",
                    "uploaded_document",
                    "2023 历史展厅接待物料清单（零命中僵尸候选）",
                    "2023 年度春季行业展会展板尺寸、灯光清单与物流联系人备忘录。",
                    "prn_emp_mkt_01",
                    review_cycle_days=365,
                    due_delta_days=-5,
                    hits_30d=0,
                    created_days_ago=82,
                ),
                _make_asset(
                    "ast_edei_erp_abc_summary",
                    "spc_team_customer360",
                    "edei_projection_summary",
                    "EDEI 投影摘要 · ABC 制造 ERP 信用与应收画像（Sink A）",
                    "ERP SAP 受控脱敏投影摘要：当前授信额度 800 万，Q3 应收账款状态正常，政策代次 policy_generation=4。",
                    "prn_admin_001",
                    policy_generation=4,
                    sink_mode="sink_a_sdk_ikc",
                    source_system_id="erp_sap",
                    projection_id="proj_erp_abc_q3",
                    account_binding_ref="acct_bind_erp_abc",
                    hits_30d=29,
                    created_days_ago=12,
                ),
                _make_asset(
                    "ast_pharma_smiles_ptr_01",
                    "spc_pharma_rd",
                    "sensitive_pointer",
                    "灵犀药枢 · KRAS-G12D 分子库高敏指针（Mode C 落点 B · 不落原值）",
                    "",
                    "prn_steward_eng_01",
                    policy_generation=5,
                    sink_mode="sink_b_openbot_pointer",
                    source_system_id="lingxi_molecule_library",
                    pointer_ref="ptr://lingxi/molecule_library/mol_series_kras_01",
                    account_binding_ref="acct_bind_lingxi_kras",
                    hits_30d=21,
                    created_days_ago=8,
                ),
                _make_asset(
                    "ast_derived_kras_brief",
                    "spc_pharma_rd",
                    "edei_projection_summary",
                    "KRAS-G12D 临床前安全性综述（派生自灵犀分子指针）",
                    "基于灵犀分子库受控指针汇总的临床前活性评估摘要（无敏感分子式原值）。",
                    "prn_steward_eng_01",
                    policy_generation=5,
                    sink_mode="sink_a_sdk_ikc",
                    source_system_id="lingxi_molecule_library",
                    upstream_asset_ids=["ast_pharma_smiles_ptr_01"],
                    hits_30d=15,
                    created_days_ago=6,
                ),
                _make_asset(
                    "ast_agent_cand_meeting_01",
                    "spc_team_customer360",
                    "agent_candidate",
                    "Agent 候选沉淀 · ABC 二期扩产回款风险应对要点",
                    "OpenBot Agent 从项目复盘提取的候选知识：建议对 ABC 二期设备发运增加阶段验收里程碑签认（待人工审批，不可直发正式版）。",
                    "prn_emp_mkt_01",
                    pub_state="reviewing",
                    review_cycle_days=90,
                    due_delta_days=80,
                    hits_30d=0,
                    created_days_ago=2,
                ),
            ]
            for asset in assets:
                self.sidecar.put_record(
                    "admin_assets",
                    tid,
                    asset["asset_id"],
                    asset,
                    kind=asset["asset_kind"],
                    status=asset["publication_state"],
                    search_text=f"{asset['title']} {asset['content']}",
                )

            # Seed real OpenBot learning feedback records for 7d/30d/90d adoption metrics
            feedback_samples = [
                ("fb_seed_01", "ast_sop_credit_2026", "prn_emp_mkt_01", "adopted", 1),
                ("fb_seed_02", "ast_doc_abc_contract", "prn_steward_eng_01", "cited", 2),
                ("fb_seed_03", "ast_edei_erp_abc_summary", "prn_admin_001", "adopted", 4),
                ("fb_seed_04", "ast_sop_credit_2026", "prn_emp_eng_02", "helpful", 6),
                ("fb_seed_05", "ast_sop_old_procurement", "prn_emp_mkt_01", "stale_flagged", 9),
                ("fb_seed_06", "ast_doc_abc_contract", "prn_emp_mkt_01", "adopted", 15),
                ("fb_seed_07", "ast_derived_kras_brief", "prn_steward_eng_01", "adopted", 22),
                ("fb_seed_08", "ast_doc_abc_contract_copy", "prn_emp_eng_02", "dismissed", 24),
            ]
            for fid, aid, pid, outcome, days_ago in feedback_samples:
                ts = (now - timedelta(days=days_ago)).isoformat()
                self.sidecar.put_record(
                    "admin_feedback",
                    tid,
                    fid,
                    {
                        "feedback_id": fid,
                        "tenant_id": tid,
                        "asset_id": aid,
                        "principal_id": pid,
                        "agent_id": "agt_openbot_enterprise_01",
                        "outcome": outcome,
                        "recorded_at": ts,
                    },
                    kind=outcome,
                    status="recorded",
                )

            self._audit(tid, "prn_admin_001", "admin.seed.initialized", target_ref=tid, detail="Initialized Enterprise Admin Center v2.0 baseline")

    # ------------------------------------------------------------------
    # M1: Overview, Spaces, Shrink-Only ACL & Unified Assets
    # ------------------------------------------------------------------

    def get_overview(self, principal: AdminPrincipalContext) -> dict[str, Any]:
        with self._lock:
            tid = principal.tenant_id
            spaces = self.sidecar.list_records("admin_spaces", tid, limit=500)
            assets = self.sidecar.list_records("admin_assets", tid, limit=2000)
            tombstones = self.sidecar.list_records("admin_tombstones", tid, limit=500)
            purge_jobs = self.sidecar.list_records("admin_purge_queue", tid, limit=500)
            feedbacks = self.sidecar.list_records("admin_feedback", tid, limit=1000)
            batches = self.sidecar.list_records("admin_batches", tid, limit=200)

            by_kind: dict[str, int] = {}
            by_pub: dict[str, int] = {}
            by_fresh: dict[str, int] = {}
            tombstoned_count = 0
            pending_approvals = 0
            sensitive_pointers = 0
            total_bytes = 0
            total_chunks = 0

            for a in assets:
                k = a.get("asset_kind", "uploaded_document")
                by_kind[k] = by_kind.get(k, 0) + 1
                ps = a.get("publication_state", "draft")
                by_pub[ps] = by_pub.get(ps, 0) + 1
                fs = a.get("freshness_state", "fresh")
                by_fresh[fs] = by_fresh.get(fs, 0) + 1
                total_bytes += int(a.get("size_bytes", 0))
                total_chunks += int(a.get("chunk_count", 0))
                if a.get("tombstoned"):
                    tombstoned_count += 1
                if ps in ("draft", "reviewing") and not a.get("tombstoned"):
                    pending_approvals += 1
                if k == "sensitive_pointer":
                    sensitive_pointers += 1

            positive_fb = sum(1 for f in feedbacks if f.get("outcome") in ("adopted", "cited", "helpful"))
            adoption_rate = round((positive_fb / len(feedbacks)) * 100, 1) if feedbacks else 0.0
            queued_purges = sum(1 for p in purge_jobs if p.get("status") == "queued")

            return {
                "contract_version": ADMIN_CENTER_CONTRACT_VERSION,
                "tenant_id": tid,
                "principal": {
                    "principal_id": principal.principal_id,
                    "privileges": list(principal.privileges),
                    "embed_mode": principal.embed_mode,
                },
                "summary": {
                    "spaces_total": len(spaces),
                    "assets_total": len(assets),
                    "published_assets": by_pub.get("published", 0),
                    "pending_approvals": pending_approvals,
                    "stale_or_expired_assets": by_fresh.get("stale", 0) + by_fresh.get("expired", 0),
                    "tombstoned_assets": tombstoned_count,
                    "sensitive_pointers": sensitive_pointers,
                    "active_tombstone_events": len(tombstones),
                    "queued_purge_jobs": queued_purges,
                    "batch_jobs_total": len(batches),
                    "total_storage_bytes": total_bytes,
                    "total_chunks": total_chunks,
                    "adoption_rate_pct": adoption_rate,
                },
                "distributions": {
                    "by_asset_kind": by_kind,
                    "by_publication_state": by_pub,
                    "by_freshness_state": by_fresh,
                },
                "sla_targets": {
                    "metadata_visibility_sla_seconds": 5,
                    "acl_effective_sla_seconds": 10,
                    "capacity_aggregation_sla_seconds": 120,
                    "revocation_fault_injection_scenarios": 13,
                },
                "openbot_control_tower_card": {
                    "knowledge_sop_published": by_pub.get("published", 0),
                    "pending_human_review": pending_approvals,
                    "stale_sop_alerts": by_fresh.get("stale", 0) + by_fresh.get("expired", 0),
                    "adoption_rate_pct": adoption_rate,
                    "tombstone_barrier_healthy": not self.bridge._bridge_unavailable_simulated,
                    "embed_entry_path": "/ui?view=admin-center&embed=1",
                },
            }

    def list_spaces(self, principal: AdminPrincipalContext) -> list[dict[str, Any]]:
        with self._lock:
            spaces = self.sidecar.list_records("admin_spaces", principal.tenant_id, limit=500)
            assets = self.sidecar.list_records("admin_assets", principal.tenant_id, limit=2000)
            counts: dict[str, int] = {}
            usage: dict[str, int] = {}
            for a in assets:
                sid = a.get("space_id", "")
                counts[sid] = counts.get(sid, 0) + 1
                usage[sid] = usage.get(sid, 0) + int(a.get("size_bytes", 0))
            out = []
            for sp in spaces:
                sid = sp["space_id"]
                quota = max(1, int(sp.get("quota_bytes", 10 * 1024 * 1024)))
                used = usage.get(sid, 0)
                out.append({
                    **sp,
                    "asset_count": counts.get(sid, 0),
                    "used_bytes": used,
                    "quota_utilization_pct": round((used / quota) * 100, 2),
                })
            return out

    def create_space(
        self,
        principal: AdminPrincipalContext,
        *,
        name: str,
        space_type: str,
        steward_principal_ids: list[str],
        owner_department_id: Optional[str] = None,
        access_level: str = "department",
        usage_purposes: Optional[list[str]] = None,
        quota_bytes: int = 20 * 1024 * 1024,
    ) -> dict[str, Any]:
        with self._lock:
            principal.require_privilege("governance")
            if space_type not in SPACE_TYPES:
                raise ValidationError(f"INVALID_SPACE_TYPE:{space_type}")
            clean_name = str(name or "").strip()
            if not clean_name:
                raise ValidationError("SPACE_NAME_REQUIRED")
            stewards = [assert_immutable_principal_id(p) for p in (steward_principal_ids or [principal.principal_id])]
            purposes = list(normalize_usage_purposes(usage_purposes))
            if "model_training" in purposes:
                raise PermissionDeniedError("MODEL_TRAINING_DEFAULT_OFF_EXPLICIT_APPROVAL_REQUIRED")
            sid = f"spc_{space_type}_{uuid.uuid4().hex[:10]}"
            now_iso = utc_now()
            record = {
                "space_id": sid,
                "tenant_id": principal.tenant_id,
                "name": clean_name,
                "space_type": space_type,
                "owner_department_id": owner_department_id,
                "steward_principal_ids": sorted(set(stewards)),
                "quota_bytes": max(1024, int(quota_bytes)),
                "acl": {
                    "access_level": access_level if access_level in ("org_public", "department", "role_clearance", "personal_only") else "department",
                    "inherit_mode": "shrink_only",
                    "allowed_department_ids": [owner_department_id] if owner_department_id else [],
                    "allowed_role_codes": [],
                    "allowed_principal_ids": stewards if space_type == "personal" else [],
                    "required_clearance": "public" if access_level == "org_public" else "internal",
                    "usage_purposes": purposes,
                    "policy_generation": 1,
                    "elevation_approval_ref": None,
                },
                "created_at": now_iso,
                "updated_at": now_iso,
            }
            self.sidecar.put_record("admin_spaces", principal.tenant_id, sid, record, kind=space_type, status="active")
            self._audit(principal.tenant_id, principal.principal_id, "space.created", target_ref=sid, detail=clean_name)
            return record

    def update_space_acl(
        self,
        principal: AdminPrincipalContext,
        space_id: str,
        *,
        proposed_acl: dict[str, Any],
        elevation_approval_ref: Optional[str] = None,
        expected_policy_generation: Optional[int] = None,
    ) -> dict[str, Any]:
        with self._lock:
            space = self.sidecar.get_record("admin_spaces", principal.tenant_id, space_id)
            if space is None:
                raise NotFoundError("SPACE_NOT_FOUND")
            is_steward = principal.principal_id in (space.get("steward_principal_ids") or ())
            if not (principal.has_governance or is_steward):
                raise PermissionDeniedError("PRIVILEGE_SEPARATION_DENIED:governance_or_steward_required")

            cur_acl = space.get("acl") or {}
            cur_gen = int(cur_acl.get("policy_generation", 1))
            if expected_policy_generation is not None and int(expected_policy_generation) != cur_gen:
                raise ConflictError("CONCURRENT_MODIFICATION_CONFLICT")

            new_acl = validate_acl_update(
                cur_acl,
                proposed_acl,
                is_governance_admin=principal.has_governance,
                elevation_approval_ref=elevation_approval_ref,
            )
            updated = dict(space)
            updated.pop("_sidecar_revision", None)
            updated["acl"] = new_acl
            updated["updated_at"] = utc_now()
            self.sidecar.put_record("admin_spaces", principal.tenant_id, space_id, updated, kind=updated["space_type"], status="active")

            # Bump policy_generation on all assets in this space so ACL takes effect immediately (<= 10s SLA)
            assets = self.sidecar.list_records("admin_assets", principal.tenant_id, limit=2000)
            updated_assets = 0
            for a in assets:
                if a.get("space_id") != space_id:
                    continue
                ua = dict(a)
                ua.pop("_sidecar_revision", None)
                ua["policy_generation"] = max(int(ua.get("policy_generation", 1)) + 1, new_acl["policy_generation"])
                if not (ua.get("asset_kind") == "sensitive_pointer" and "model_training" in new_acl["usage_purposes"]):
                    ua["usage_purposes"] = list(new_acl["usage_purposes"])
                ua["updated_at"] = updated["updated_at"]
                self.sidecar.put_record(
                    "admin_assets",
                    principal.tenant_id,
                    ua["asset_id"],
                    ua,
                    kind=ua.get("asset_kind", ""),
                    status="tombstoned" if ua.get("tombstoned") else ua.get("publication_state", "draft"),
                    search_text="" if ua.get("tombstoned") else f"{ua.get('title', '')} {ua.get('content', '')}",
                )
                updated_assets += 1

            self._audit(
                principal.tenant_id,
                principal.principal_id,
                "space.acl.updated",
                target_ref=space_id,
                detail=f"inherit_mode={new_acl['inherit_mode']} gen={new_acl['policy_generation']} assets_synced={updated_assets}",
            )
            return {
                "space": updated,
                "assets_synced": updated_assets,
                "policy_generation": new_acl["policy_generation"],
            }

    def list_assets(
        self,
        principal: AdminPrincipalContext,
        *,
        space_id: Optional[str] = None,
        publication_state: Optional[str] = None,
        freshness_state: Optional[str] = None,
        include_tombstoned: bool = False,
    ) -> list[dict[str, Any]]:
        with self._lock:
            assets = self.sidecar.list_records("admin_assets", principal.tenant_id, limit=2000)
            spaces = {s["space_id"]: s for s in self.sidecar.list_records("admin_spaces", principal.tenant_id, limit=500)}
            results: list[dict[str, Any]] = []
            for a in assets:
                if space_id and a.get("space_id") != space_id:
                    continue
                if publication_state and a.get("publication_state") != publication_state:
                    continue
                if freshness_state and a.get("freshness_state") != freshness_state:
                    continue
                is_tomb = bool(a.get("tombstoned") or a.get("logical_revocation_barrier"))
                if is_tomb and not (include_tombstoned and (principal.has_governance or principal.has_audit)):
                    continue
                # Three-way separation: governance/audit see metadata; ONLY authorized content_read sees body preview.
                can_read_body = self._can_read_asset(principal, a, spaces.get(a.get("space_id", "")))
                if not can_read_body and not (principal.has_governance or principal.has_audit):
                    # Zero side-channel: content-only reader without access does not even see existence!
                    continue
                item = {
                    k: v
                    for k, v in a.items()
                    if k not in ("content", "versions", "_sidecar_revision")
                }
                item["content_access"] = "granted" if can_read_body else "withheld_three_way_separation"
                item["content_preview"] = (
                    str(a.get("content") or "")[:180]
                    if (can_read_body and a.get("asset_kind") != "sensitive_pointer")
                    else None
                )
                results.append(item)
            return results

    def get_asset_content(self, principal: AdminPrincipalContext, asset_id: str) -> dict[str, Any]:
        """Enforces three-way separation & logical tombstone barrier on body reads."""
        with self._lock:
            asset = self.sidecar.get_record("admin_assets", principal.tenant_id, asset_id)
            if asset is None:
                raise PermissionDeniedError("TENANT_ISOLATION_VIOLATION")
            if asset.get("tombstoned") or asset.get("logical_revocation_barrier"):
                raise PermissionDeniedError("BRIDGE_TOMBSTONE_BARRIER_ACTIVE")
            principal.require_privilege("content_read")
            space = self.sidecar.get_record("admin_spaces", principal.tenant_id, asset.get("space_id", ""))
            if not self._can_read_asset(principal, asset, space):
                raise PermissionDeniedError("ACL_ACCESS_DENIED")
            if asset.get("asset_kind") == "sensitive_pointer":
                return {
                    "asset_id": asset["asset_id"],
                    "asset_kind": "sensitive_pointer",
                    "sink_mode": "sink_b_openbot_pointer",
                    "pointer_ref": asset.get("pointer_ref"),
                    "content": None,
                    "notice": "Mode C Sink B pointer never persists raw confidential content in KnowledgeOS.",
                }
            return {
                "asset_id": asset["asset_id"],
                "title": asset["title"],
                "version": asset["version"],
                "publication_state": asset["publication_state"],
                "freshness_state": asset["freshness_state"],
                "content": asset.get("content", ""),
                "policy_generation": asset.get("policy_generation", 1),
            }

    def sync_employee_upload_to_asset(
        self,
        principal: AdminPrincipalContext,
        *,
        core_doc_id: str,
        space_id: str,
        title: str,
        content: str,
        version: int = 1,
        asset_kind: str = "uploaded_document",
    ) -> dict[str, Any]:
        """Shares the exact same unified asset_id & version between Employee Knowledge Universe and Admin Center."""
        with self._lock:
            clean_doc = str(core_doc_id or "").strip()
            asset_id = clean_doc if clean_doc.startswith("ast_") else f"ast_doc_{clean_doc}"
            existing = self.sidecar.get_record("admin_assets", principal.tenant_id, asset_id)
            now_iso = utc_now()
            body_sha = sha256_text(content)
            if existing:
                upd = dict(existing)
                upd.pop("_sidecar_revision", None)
                next_ver = max(int(upd.get("version", 1)) + 1, int(version))
                versions = list(upd.get("versions") or [])
                versions.append({"version": next_ver, "content": content, "sha256": body_sha, "updated_at": now_iso, "note": "Employee upload sync"})
                upd["version"] = next_ver
                upd["versions"] = versions
                upd["title"] = title
                upd["content"] = content
                upd["content_sha256"] = body_sha
                upd["size_bytes"] = len(content.encode("utf-8"))
                upd["chunk_count"] = max(1, len(content) // 180)
                upd["updated_at"] = now_iso
                record = upd
            else:
                record = {
                    "asset_id": asset_id,
                    "tenant_id": principal.tenant_id,
                    "space_id": space_id,
                    "core_doc_id": clean_doc,
                    "asset_kind": asset_kind if asset_kind in ASSET_KINDS else "uploaded_document",
                    "title": title,
                    "version": int(version),
                    "versions": [{"version": int(version), "content": content, "sha256": body_sha, "updated_at": now_iso, "note": "Initial employee upload"}],
                    "content": content,
                    "owner_principal_id": principal.principal_id,
                    "content_sha256": body_sha,
                    "size_bytes": len(content.encode("utf-8")),
                    "chunk_count": max(1, len(content) // 180),
                    "publication_state": "published" if asset_kind != "agent_candidate" else "reviewing",
                    "freshness_state": "fresh",
                    "review_cycle_days": 180,
                    "next_review_at": (datetime.now(timezone.utc) + timedelta(days=180)).isoformat(),
                    "usage_purposes": ["agent_rag"],
                    "acl_override": None,
                    "policy_generation": 1,
                    "tombstoned": False,
                    "logical_revocation_barrier": False,
                    "cache_purged": False,
                    "sink_mode": None,
                    "source_system_id": "employee_knowledge_universe",
                    "pointer_ref": None,
                    "projection_id": None,
                    "account_binding_ref": None,
                    "upstream_asset_ids": [],
                    "hits_30d": 1,
                    "created_at": now_iso,
                    "updated_at": now_iso,
                }
            self.sidecar.put_record(
                "admin_assets",
                principal.tenant_id,
                asset_id,
                record,
                kind=record["asset_kind"],
                status=record["publication_state"],
                search_text=f"{record['title']} {record['content']}",
            )
            return record

    # ------------------------------------------------------------------
    # M1: Batch Ingest (/v2/admin/ingest/batches) with Idempotency, Exact SHA-256 Dedup & File-Level Retry
    # ------------------------------------------------------------------

    def submit_batch_ingest(
        self,
        principal: AdminPrincipalContext,
        *,
        space_id: str,
        idempotency_key: str,
        files: list[dict[str, Any]],
        submitter_kind: str = "human",
        requested_publication_state: str = "draft",
    ) -> dict[str, Any]:
        with self._lock:
            space = self.sidecar.get_record("admin_spaces", principal.tenant_id, space_id)
            if space is None:
                raise NotFoundError("SPACE_NOT_FOUND")
            is_steward = principal.principal_id in (space.get("steward_principal_ids") or ())
            if not (principal.has_governance or is_steward or principal.has_content_read):
                raise PermissionDeniedError("PRIVILEGE_SEPARATION_DENIED:ingest_not_permitted")

            idem = str(idempotency_key or "").strip()
            if len(idem) < 4:
                raise ValidationError("IDEMPOTENCY_KEY_REQUIRED")
            if not isinstance(files, list) or not files:
                raise ValidationError("BATCH_FILES_REQUIRED")

            # Enforce Iron Rule 3: Agent submissions NEVER bypass review to published!
            if submitter_kind == "agent" and requested_publication_state == "published":
                raise PermissionDeniedError("LIFECYCLE_AGENT_DIRECT_PUBLISH_FORBIDDEN")

            # Idempotent replay lookup
            existing_batches = self.sidecar.list_records("admin_batches", principal.tenant_id, limit=500)
            for b in existing_batches:
                if b.get("idempotency_key") == idem:
                    return {**b, "idempotent_replay": True}

            # Existing exact SHA-256 index in this tenant
            all_assets = self.sidecar.list_records("admin_assets", principal.tenant_id, limit=2000)
            sha_index: dict[str, str] = {}
            for a in all_assets:
                if a.get("content_sha256") and not a.get("tombstoned"):
                    sha_index[a["content_sha256"]] = a["asset_id"]

            batch_id = f"bat_{uuid.uuid4().hex[:12]}"
            now_iso = utc_now()
            file_results: list[dict[str, Any]] = []
            succeeded = 0
            deduped = 0
            failed = 0

            for item in files:
                assert_no_sensitive_fields(item)
                fid = str(item.get("file_id") or uuid.uuid4().hex[:8])
                title = str(item.get("title") or item.get("filename") or fid).strip()
                content = str(item.get("content") or "")
                kind = str(item.get("asset_kind") or ("agent_candidate" if submitter_kind == "agent" else "uploaded_document"))
                if kind not in ASSET_KINDS:
                    kind = "uploaded_document"
                if item.get("simulate_failure") or not content.strip():
                    failed += 1
                    file_results.append({
                        "file_id": fid,
                        "title": title,
                        "status": "failed",
                        "error_code": "PARSE_FAILED_RETRYABLE",
                        "content": content,
                        "asset_kind": kind,
                        "asset_id": None,
                        "dedup_matched_asset_id": None,
                    })
                    continue

                digest = sha256_text(content)
                matched = sha_index.get(digest)
                if matched:
                    deduped += 1
                    file_results.append({
                        "file_id": fid,
                        "title": title,
                        "status": "dedup_exact_linked",
                        "error_code": None,
                        "asset_id": matched,
                        "dedup_matched_asset_id": matched,
                        "content_sha256": digest,
                    })
                    continue

                # Force candidate/reviewing state for agent_candidate or agent submitter
                pub_state = "reviewing" if (submitter_kind == "agent" or kind == "agent_candidate") else (
                    requested_publication_state if requested_publication_state in ("draft", "reviewing") else "draft"
                )
                aid = f"ast_{uuid.uuid4().hex[:12]}"
                asset_rec = {
                    "asset_id": aid,
                    "tenant_id": principal.tenant_id,
                    "space_id": space_id,
                    "core_doc_id": None,
                    "asset_kind": kind,
                    "title": title,
                    "version": 1,
                    "versions": [{"version": 1, "content": content, "sha256": digest, "updated_at": now_iso, "note": f"Batch {batch_id}"}],
                    "content": content,
                    "owner_principal_id": principal.principal_id,
                    "content_sha256": digest,
                    "size_bytes": len(content.encode("utf-8")),
                    "chunk_count": max(1, len(content) // 180),
                    "publication_state": pub_state,
                    "freshness_state": "fresh",
                    "review_cycle_days": 90,
                    "next_review_at": (datetime.now(timezone.utc) + timedelta(days=90)).isoformat(),
                    "usage_purposes": list((space.get("acl") or {}).get("usage_purposes") or ["agent_rag"]),
                    "acl_override": None,
                    "policy_generation": int((space.get("acl") or {}).get("policy_generation", 1)),
                    "tombstoned": False,
                    "logical_revocation_barrier": False,
                    "cache_purged": False,
                    "sink_mode": None,
                    "source_system_id": "openbot_agent" if submitter_kind == "agent" else "admin_batch_ingest",
                    "pointer_ref": None,
                    "projection_id": None,
                    "account_binding_ref": None,
                    "upstream_asset_ids": [],
                    "hits_30d": 0,
                    "created_at": now_iso,
                    "updated_at": now_iso,
                }
                self.sidecar.put_record(
                    "admin_assets",
                    principal.tenant_id,
                    aid,
                    asset_rec,
                    kind=kind,
                    status=pub_state,
                    search_text=f"{title} {content}",
                )
                sha_index[digest] = aid
                succeeded += 1
                file_results.append({
                    "file_id": fid,
                    "title": title,
                    "status": "ingested_candidate",
                    "error_code": None,
                    "asset_id": aid,
                    "publication_state": pub_state,
                    "content_sha256": digest,
                })

            batch_status = "completed" if failed == 0 else ("partial_failed" if (succeeded + deduped) > 0 else "failed")
            batch_rec = {
                "batch_id": batch_id,
                "tenant_id": principal.tenant_id,
                "space_id": space_id,
                "idempotency_key": idem,
                "submitter_principal_id": principal.principal_id,
                "submitter_kind": submitter_kind,
                "status": batch_status,
                "counts": {"total": len(files), "succeeded": succeeded, "deduped": deduped, "failed": failed},
                "files": file_results,
                "created_at": now_iso,
                "updated_at": now_iso,
            }
            self.sidecar.put_record("admin_batches", principal.tenant_id, batch_id, batch_rec, kind=submitter_kind, status=batch_status)
            self._audit(principal.tenant_id, principal.principal_id, "ingest.batch.submitted", target_ref=batch_id, detail=f"status={batch_status} total={len(files)}")
            return {**batch_rec, "idempotent_replay": False}

    def retry_batch_file(
        self,
        principal: AdminPrincipalContext,
        *,
        batch_id: str,
        file_id: str,
        patched_content: Optional[str] = None,
    ) -> dict[str, Any]:
        with self._lock:
            batch = self.sidecar.get_record("admin_batches", principal.tenant_id, batch_id)
            if batch is None:
                raise NotFoundError("BATCH_NOT_FOUND")
            files = list(batch.get("files") or [])
            target = next((f for f in files if f.get("file_id") == file_id), None)
            if target is None:
                raise NotFoundError("BATCH_FILE_NOT_FOUND")
            if target.get("status") != "failed":
                return {**batch, "retried_file_id": file_id, "already_resolved": True}

            content = str(patched_content if patched_content is not None else (target.get("content") or "Recovered document body after parser retry.")).strip()
            if not content:
                raise ValidationError("RETRY_CONTENT_REQUIRED")
            digest = sha256_text(content)
            now_iso = utc_now()
            aid = f"ast_{uuid.uuid4().hex[:12]}"
            kind = target.get("asset_kind") or "uploaded_document"
            pub_state = "reviewing" if batch.get("submitter_kind") == "agent" or kind == "agent_candidate" else "draft"
            asset_rec = {
                "asset_id": aid,
                "tenant_id": principal.tenant_id,
                "space_id": batch["space_id"],
                "core_doc_id": None,
                "asset_kind": kind,
                "title": target["title"],
                "version": 1,
                "versions": [{"version": 1, "content": content, "sha256": digest, "updated_at": now_iso, "note": f"Retry from {batch_id}"}],
                "content": content,
                "owner_principal_id": principal.principal_id,
                "content_sha256": digest,
                "size_bytes": len(content.encode("utf-8")),
                "chunk_count": max(1, len(content) // 180),
                "publication_state": pub_state,
                "freshness_state": "fresh",
                "review_cycle_days": 90,
                "next_review_at": (datetime.now(timezone.utc) + timedelta(days=90)).isoformat(),
                "usage_purposes": ["agent_rag"],
                "acl_override": None,
                "policy_generation": 1,
                "tombstoned": False,
                "logical_revocation_barrier": False,
                "cache_purged": False,
                "sink_mode": None,
                "source_system_id": "admin_batch_retry",
                "pointer_ref": None,
                "projection_id": None,
                "account_binding_ref": None,
                "upstream_asset_ids": [],
                "hits_30d": 0,
                "created_at": now_iso,
                "updated_at": now_iso,
            }
            self.sidecar.put_record("admin_assets", principal.tenant_id, aid, asset_rec, kind=kind, status=pub_state, search_text=f"{target['title']} {content}")
            target["status"] = "ingested_candidate"
            target["error_code"] = None
            target["asset_id"] = aid
            target["publication_state"] = pub_state
            target["content_sha256"] = digest
            target.pop("content", None)

            counts = dict(batch.get("counts") or {})
            counts["succeeded"] = int(counts.get("succeeded", 0)) + 1
            counts["failed"] = max(0, int(counts.get("failed", 1)) - 1)
            new_status = "completed" if counts["failed"] == 0 else "partial_failed"

            upd_batch = dict(batch)
            upd_batch.pop("_sidecar_revision", None)
            upd_batch["files"] = files
            upd_batch["counts"] = counts
            upd_batch["status"] = new_status
            upd_batch["updated_at"] = now_iso
            self.sidecar.put_record("admin_batches", principal.tenant_id, batch_id, upd_batch, kind=upd_batch.get("submitter_kind", "human"), status=new_status)
            self._audit(principal.tenant_id, principal.principal_id, "ingest.batch.file_retried", target_ref=f"{batch_id}:{file_id}", detail=f"created={aid}")
            return {**upd_batch, "retried_file_id": file_id, "created_asset_id": aid}

    # ------------------------------------------------------------------
    # M1/M2: Approval Queue, Version Diff & One-Click Rollback
    # ------------------------------------------------------------------

    def decide_asset_publication(
        self,
        principal: AdminPrincipalContext,
        *,
        asset_id: str,
        action: str,  # approve_publish | reject | archive | mark_reviewed
        reason: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            principal.require_privilege("governance")
            asset = self.sidecar.get_record("admin_assets", principal.tenant_id, asset_id)
            if asset is None:
                raise NotFoundError("ASSET_NOT_FOUND")
            if asset.get("tombstoned"):
                raise PermissionDeniedError("BRIDGE_TOMBSTONE_BARRIER_ACTIVE")
            if action not in ("approve_publish", "reject", "archive", "mark_reviewed"):
                raise ValidationError(f"INVALID_APPROVAL_ACTION:{action}")

            upd = dict(asset)
            upd.pop("_sidecar_revision", None)
            now_iso = utc_now()
            if action == "approve_publish":
                upd["publication_state"] = "published"
                if upd.get("asset_kind") == "agent_candidate":
                    upd["promoted_from_candidate"] = True
                upd["approved_by_principal_id"] = principal.principal_id
                upd["approved_at"] = now_iso
            elif action == "reject":
                upd["publication_state"] = "draft"
                upd["rejection_reason"] = reason or "Returned to draft by governance reviewer"
            elif action == "archive":
                upd["publication_state"] = "archived"
            elif action == "mark_reviewed":
                cycle = int(upd.get("review_cycle_days") or 90)
                upd["freshness_state"] = "fresh"
                upd["next_review_at"] = (datetime.now(timezone.utc) + timedelta(days=cycle)).isoformat()
            upd["updated_at"] = now_iso
            self.sidecar.put_record(
                "admin_assets",
                principal.tenant_id,
                asset_id,
                upd,
                kind=upd.get("asset_kind", ""),
                status=upd["publication_state"],
                search_text=f"{upd.get('title', '')} {upd.get('content', '')}",
            )
            self._audit(principal.tenant_id, principal.principal_id, f"asset.{action}", target_ref=asset_id, detail=reason or upd["publication_state"])
            return {k: v for k, v in upd.items() if k not in ("content", "versions")}

    def diff_and_rollback_asset(
        self,
        principal: AdminPrincipalContext,
        *,
        asset_id: str,
        target_version: Optional[int] = None,
        execute_rollback: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            principal.require_privilege("governance")
            asset = self.sidecar.get_record("admin_assets", principal.tenant_id, asset_id)
            if asset is None:
                raise NotFoundError("ASSET_NOT_FOUND")
            versions = list(asset.get("versions") or [])
            if not versions:
                raise NotFoundError("NO_VERSION_HISTORY")
            cur_ver = versions[-1]
            tgt = next((v for v in versions if v["version"] == (target_version or versions[0]["version"])), versions[0])
            diff_summary = {
                "asset_id": asset_id,
                "current_version": cur_ver["version"],
                "target_version": tgt["version"],
                "current_sha256": cur_ver.get("sha256"),
                "target_sha256": tgt.get("sha256"),
                "changed": cur_ver.get("sha256") != tgt.get("sha256"),
                "current_length": len(str(cur_ver.get("content") or "")),
                "target_length": len(str(tgt.get("content") or "")),
            }
            if not execute_rollback:
                return {"diff": diff_summary, "rolled_back": False}

            now_iso = utc_now()
            new_ver_num = int(asset.get("version", 1)) + 1
            restored_content = str(tgt.get("content") or "")
            versions.append({
                "version": new_ver_num,
                "content": restored_content,
                "sha256": tgt.get("sha256"),
                "updated_at": now_iso,
                "note": f"Rollback to v{tgt['version']}",
            })
            upd = dict(asset)
            upd.pop("_sidecar_revision", None)
            upd["version"] = new_ver_num
            upd["versions"] = versions
            upd["content"] = restored_content
            upd["content_sha256"] = tgt.get("sha256")
            upd["updated_at"] = now_iso
            self.sidecar.put_record("admin_assets", principal.tenant_id, asset_id, upd, kind=upd.get("asset_kind", ""), status=upd.get("publication_state", "published"), search_text=f"{upd['title']} {restored_content}")
            self._audit(principal.tenant_id, principal.principal_id, "asset.rollback", target_ref=asset_id, detail=f"v{cur_ver['version']}->v{tgt['version']} (new v{new_ver_num})")
            return {"diff": diff_summary, "rolled_back": True, "new_version": new_ver_num}

    # ------------------------------------------------------------------
    # M2: Capacity, Growth Metrics (7d/30d/90d), Learning Feedback & Governance Candidates
    # ------------------------------------------------------------------

    def get_capacity(self, principal: AdminPrincipalContext) -> dict[str, Any]:
        with self._lock:
            spaces = self.list_spaces(principal)
            assets = self.sidecar.list_records("admin_assets", principal.tenant_id, limit=2000)
            zombie_candidates = []
            total_bytes = 0
            total_chunks = 0
            total_quota = 0
            for sp in spaces:
                total_quota += int(sp.get("quota_bytes", 0))
            for a in assets:
                total_bytes += int(a.get("size_bytes", 0))
                total_chunks += int(a.get("chunk_count", 0))
                if (
                    not a.get("tombstoned")
                    and a.get("publication_state") == "published"
                    and int(a.get("hits_30d", 0)) == 0
                    and a.get("asset_kind") != "sensitive_pointer"
                ):
                    zombie_candidates.append({
                        "asset_id": a["asset_id"],
                        "title": a["title"],
                        "space_id": a["space_id"],
                        "hits_30d": 0,
                        "freshness_state": a.get("freshness_state", "fresh"),
                        "action_policy": "candidate_only_manual_review_required",
                    })
            return {
                "tenant_id": principal.tenant_id,
                "aggregation_mode": "real_sidecar_store_zero_mock",
                "total_documents": len(assets),
                "total_chunks": total_chunks,
                "total_storage_bytes": total_bytes,
                "total_quota_bytes": total_quota,
                "quota_utilization_pct": round((total_bytes / max(1, total_quota)) * 100, 3),
                "spaces": [
                    {
                        "space_id": s["space_id"],
                        "name": s["name"],
                        "space_type": s["space_type"],
                        "asset_count": s["asset_count"],
                        "used_bytes": s["used_bytes"],
                        "quota_bytes": s["quota_bytes"],
                        "quota_utilization_pct": s["quota_utilization_pct"],
                    }
                    for s in spaces
                ],
                "zombie_candidates": zombie_candidates,
                "auto_delete_enabled": False,
            }

    def record_learning_feedback(
        self,
        principal: AdminPrincipalContext,
        *,
        asset_id: str,
        outcome: str,
        task_id: Optional[str] = None,
    ) -> dict[str, Any]:
        with self._lock:
            if outcome not in ("adopted", "dismissed", "cited", "helpful", "stale_flagged"):
                raise ValidationError(f"INVALID_FEEDBACK_OUTCOME:{outcome}")
            asset = self.sidecar.get_record("admin_assets", principal.tenant_id, asset_id)
            if asset is None:
                raise NotFoundError("ASSET_NOT_FOUND")
            if asset.get("tombstoned"):
                raise PermissionDeniedError("BRIDGE_TOMBSTONE_BARRIER_ACTIVE")

            fid = f"fb_{uuid.uuid4().hex[:12]}"
            now_iso = utc_now()
            rec = {
                "feedback_id": fid,
                "tenant_id": principal.tenant_id,
                "asset_id": asset_id,
                "principal_id": principal.principal_id,
                "agent_id": principal.agent_id,
                "outcome": outcome,
                "task_id": task_id,
                "recorded_at": now_iso,
            }
            self.sidecar.put_record("admin_feedback", principal.tenant_id, fid, rec, kind=outcome, status="recorded")

            # Increment real hit counter on the asset
            upd = dict(asset)
            upd.pop("_sidecar_revision", None)
            upd["hits_30d"] = int(upd.get("hits_30d", 0)) + 1
            if outcome == "stale_flagged":
                upd["freshness_state"] = "stale"
            upd["updated_at"] = now_iso
            self.sidecar.put_record(
                "admin_assets",
                principal.tenant_id,
                asset_id,
                upd,
                kind=upd.get("asset_kind", ""),
                status=upd.get("publication_state", "published"),
                search_text=f"{upd.get('title', '')} {upd.get('content', '')}",
            )
            return rec

    def get_growth_metrics(self, principal: AdminPrincipalContext, *, window_days: int = 30) -> dict[str, Any]:
        with self._lock:
            days = window_days if window_days in (7, 30, 90) else 30
            now = datetime.now(timezone.utc)
            cutoff = now - timedelta(days=days)
            assets = self.sidecar.list_records("admin_assets", principal.tenant_id, limit=2000)
            feedbacks = self.sidecar.list_records("admin_feedback", principal.tenant_id, limit=2000)

            bucket_count = 7 if days == 7 else (6 if days == 30 else 6)
            step = max(1, days // bucket_count)
            series = []
            for idx in range(bucket_count):
                b_start = cutoff + timedelta(days=idx * step)
                b_end = now if idx == bucket_count - 1 else cutoff + timedelta(days=(idx + 1) * step)
                new_assets = 0
                for a in assets:
                    try:
                        ts = datetime.fromisoformat(str(a.get("created_at") or "").replace("Z", "+00:00"))
                    except ValueError:
                        continue
                    if b_start <= ts <= b_end:
                        new_assets += 1
                fb_in_bucket = []
                for f in feedbacks:
                    try:
                        ts = datetime.fromisoformat(str(f.get("recorded_at") or "").replace("Z", "+00:00"))
                    except ValueError:
                        continue
                    if b_start <= ts <= b_end:
                        fb_in_bucket.append(f)
                adopted = sum(1 for f in fb_in_bucket if f.get("outcome") in ("adopted", "cited", "helpful"))
                series.append({
                    "label": b_end.strftime("%m-%d"),
                    "new_assets": new_assets,
                    "feedback_events": len(fb_in_bucket),
                    "adopted_events": adopted,
                    "adoption_rate_pct": round((adopted / len(fb_in_bucket)) * 100, 1) if fb_in_bucket else 0.0,
                })

            total_hits = sum(int(a.get("hits_30d", 0)) for a in assets if not a.get("tombstoned"))
            total_fb = len(feedbacks)
            total_adopted = sum(1 for f in feedbacks if f.get("outcome") in ("adopted", "cited", "helpful"))
            return {
                "tenant_id": principal.tenant_id,
                "window_days": days,
                "dictionary_version": ADMIN_CENTER_CONTRACT_VERSION,
                "totals": {
                    "assets_total": len(assets),
                    "hits_30d": total_hits,
                    "feedback_total": total_fb,
                    "adopted_total": total_adopted,
                    "adoption_rate_pct": round((total_adopted / total_fb) * 100, 1) if total_fb else 0.0,
                },
                "series": series,
            }

    def detect_governance_candidates(self, principal: AdminPrincipalContext) -> dict[str, Any]:
        """Generates candidate-only lists for near-duplicates, overdue SOPs, conflicts, and zero-hit zombies."""
        with self._lock:
            assets = [
                a for a in self.sidecar.list_records("admin_assets", principal.tenant_id, limit=2000)
                if not a.get("tombstoned")
            ]
            near_dups: list[dict[str, Any]] = []
            for i in range(len(assets)):
                for j in range(i + 1, len(assets)):
                    a, b = assets[i], assets[j]
                    if a.get("content_sha256") and a.get("content_sha256") == b.get("content_sha256"):
                        continue
                    sim = _jaccard_similarity(str(a.get("content") or ""), str(b.get("content") or ""))
                    if sim >= 0.45:
                        near_dups.append({
                            "candidate_id": f"dup_{a['asset_id']}_{b['asset_id']}",
                            "asset_a": a["asset_id"],
                            "title_a": a["title"],
                            "asset_b": b["asset_id"],
                            "title_b": b["title"],
                            "similarity": round(sim, 3),
                            "auto_delete": False,
                        })
            overdue_sops = [
                {
                    "asset_id": a["asset_id"],
                    "title": a["title"],
                    "freshness_state": a["freshness_state"],
                    "next_review_at": a.get("next_review_at"),
                }
                for a in assets
                if a.get("freshness_state") in ("stale", "expired")
            ]
            agent_candidates = [
                {
                    "asset_id": a["asset_id"],
                    "title": a["title"],
                    "publication_state": a["publication_state"],
                    "owner_principal_id": a["owner_principal_id"],
                }
                for a in assets
                if a.get("publication_state") in ("draft", "reviewing")
            ]
            tickets = self.sidecar.list_records("admin_tickets", principal.tenant_id, limit=200)
            return {
                "tenant_id": principal.tenant_id,
                "near_duplicate_candidates": near_dups,
                "overdue_freshness_alerts": overdue_sops,
                "pending_agent_and_draft_candidates": agent_candidates,
                "governance_tickets": tickets,
                "auto_delete_forbidden": True,
            }

    def convert_gap_to_ticket(
        self,
        principal: AdminPrincipalContext,
        *,
        gap_id: str,
        summary: str,
        assignee_principal_id: str,
    ) -> dict[str, Any]:
        with self._lock:
            principal.require_privilege("governance")
            assignee = assert_immutable_principal_id(assignee_principal_id)
            tid = f"tkt_{uuid.uuid4().hex[:12]}"
            rec = {
                "ticket_id": tid,
                "tenant_id": principal.tenant_id,
                "source_gap_id": str(gap_id or "gap_manual"),
                "summary": str(summary or "Knowledge gap remediation").strip(),
                "assignee_principal_id": assignee,
                "created_by_principal_id": principal.principal_id,
                "status": "open",
                "created_at": utc_now(),
            }
            self.sidecar.put_record("admin_tickets", principal.tenant_id, tid, rec, kind="knowledge_gap", status="open")
            self._audit(principal.tenant_id, principal.principal_id, "governance.gap_ticket.created", target_ref=tid, detail=assignee)
            return rec

    def offboard_principal_handover(
        self,
        principal: AdminPrincipalContext,
        *,
        departing_principal_id: str,
        target_principal_id: str,
        revoke_access: bool = True,
    ) -> dict[str, Any]:
        with self._lock:
            principal.require_privilege("governance")
            dep = assert_immutable_principal_id(departing_principal_id)
            tgt = assert_immutable_principal_id(target_principal_id)
            if dep == tgt:
                raise ValidationError("HANDOVER_TARGET_MUST_DIFFER")
            now_iso = utc_now()
            handed_assets: list[str] = []
            assets = self.sidecar.list_records("admin_assets", principal.tenant_id, limit=2000)
            for a in assets:
                if a.get("owner_principal_id") == dep:
                    upd = dict(a)
                    upd.pop("_sidecar_revision", None)
                    upd["owner_principal_id"] = tgt
                    upd["policy_generation"] = int(upd.get("policy_generation", 1)) + 1
                    upd["updated_at"] = now_iso
                    self.sidecar.put_record("admin_assets", principal.tenant_id, a["asset_id"], upd, kind=upd.get("asset_kind", ""), status="tombstoned" if upd.get("tombstoned") else upd.get("publication_state", "published"), search_text=f"{upd.get('title', '')} {upd.get('content', '')}")
                    handed_assets.append(a["asset_id"])

            updated_spaces: list[str] = []
            spaces = self.sidecar.list_records("admin_spaces", principal.tenant_id, limit=500)
            for sp in spaces:
                stewards = list(sp.get("steward_principal_ids") or [])
                acl = dict(sp.get("acl") or {})
                allowed_p = list(acl.get("allowed_principal_ids") or [])
                changed = False
                if dep in stewards:
                    stewards = [tgt if s == dep else s for s in stewards]
                    changed = True
                if revoke_access and dep in allowed_p:
                    allowed_p = [p for p in allowed_p if p != dep]
                    if sp.get("space_type") == "personal" and tgt not in allowed_p:
                        allowed_p.append(tgt)
                    changed = True
                if changed:
                    acl["allowed_principal_ids"] = sorted(set(allowed_p))
                    acl["policy_generation"] = int(acl.get("policy_generation", 1)) + 1
                    upd_sp = dict(sp)
                    upd_sp.pop("_sidecar_revision", None)
                    upd_sp["steward_principal_ids"] = sorted(set(stewards))
                    upd_sp["acl"] = acl
                    upd_sp["updated_at"] = now_iso
                    self.sidecar.put_record("admin_spaces", principal.tenant_id, sp["space_id"], upd_sp, kind=upd_sp["space_type"], status="active")
                    updated_spaces.append(sp["space_id"])

            self._audit(principal.tenant_id, principal.principal_id, "governance.offboard.handover", target_ref=dep, detail=f"target={tgt} assets={len(handed_assets)} spaces={len(updated_spaces)} revoke={revoke_access}")
            return {
                "departing_principal_id": dep,
                "target_principal_id": tgt,
                "revoked_access": bool(revoke_access),
                "handed_over_asset_ids": handed_assets,
                "updated_space_ids": updated_spaces,
            }

    def preview_or_execute_space_migration(
        self,
        principal: AdminPrincipalContext,
        *,
        asset_id: str,
        target_space_id: str,
        execute: bool = False,
        elevation_approval_ref: Optional[str] = None,
    ) -> dict[str, Any]:
        with self._lock:
            principal.require_privilege("governance")
            asset = self.sidecar.get_record("admin_assets", principal.tenant_id, asset_id)
            if asset is None:
                raise NotFoundError("ASSET_NOT_FOUND")
            src_space = self.sidecar.get_record("admin_spaces", principal.tenant_id, asset["space_id"])
            dst_space = self.sidecar.get_record("admin_spaces", principal.tenant_id, target_space_id)
            if src_space is None or dst_space is None:
                raise NotFoundError("SPACE_NOT_FOUND")

            src_acl = src_space.get("acl") or {}
            dst_acl = dst_space.get("acl") or {}
            widens_access = False
            impact_notes: list[str] = []
            try:
                validate_acl_update(src_acl, dst_acl, is_governance_admin=True, elevation_approval_ref=None)
                impact_notes.append("权限收紧或保持一致（符合默认只紧不松原则）")
            except PermissionDeniedError as exc:
                widens_access = True
                impact_notes.append(f"目标空间权限更宽松，需显式审批：{exc}")

            preview = {
                "asset_id": asset_id,
                "from_space_id": src_space["space_id"],
                "to_space_id": dst_space["space_id"],
                "from_access_level": src_acl.get("access_level"),
                "to_access_level": dst_acl.get("access_level"),
                "widens_access": widens_access,
                "requires_explicit_approval": widens_access,
                "impact_notes": impact_notes,
            }
            if not execute:
                return {"preview": preview, "migrated": False}

            if widens_access and not (elevation_approval_ref and str(elevation_approval_ref).strip()):
                raise PermissionDeniedError("ACL_ELEVATION_UNAUTHORIZED:space_migration_requires_approval")

            upd = dict(asset)
            upd.pop("_sidecar_revision", None)
            upd["space_id"] = target_space_id
            upd["policy_generation"] = max(int(upd.get("policy_generation", 1)) + 1, int(dst_acl.get("policy_generation", 1)))
            upd["updated_at"] = utc_now()
            self.sidecar.put_record("admin_assets", principal.tenant_id, asset_id, upd, kind=upd.get("asset_kind", ""), status=upd.get("publication_state", "published"), search_text=f"{upd.get('title', '')} {upd.get('content', '')}")
            self._audit(principal.tenant_id, principal.principal_id, "space.migration.executed", target_ref=asset_id, detail=f"{src_space['space_id']}->{target_space_id}")
            return {"preview": preview, "migrated": True, "new_policy_generation": upd["policy_generation"]}

    def list_audit_logs(self, principal: AdminPrincipalContext, *, limit: int = 50) -> list[dict[str, Any]]:
        """Enforces Three-Way Separation: ONLY security auditors with `audit` privilege can read audit logs."""
        with self._lock:
            principal.require_privilege("audit")
            return self.sidecar.list_records("admin_audit_logs", principal.tenant_id, limit=limit)
