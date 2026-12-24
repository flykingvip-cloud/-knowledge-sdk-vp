"""Standardized External Collaboration & Meeting Connector Intake Service.

Bridges Feishu, WeCom, DingTalk, Tencent Meeting, Feishu Minutes, DingTalk Flash,
and OpenBot frontend bot payloads directly into Knowledge SDK's IKC collaboration
pipeline, enforcing:
- HMAC-SHA256 + timestamp skew + nonce anti-replay verification
- Recursive secret/credential payload guard (Fail-Closed)
- Deterministic server-side least-privilege ACL mapping
- Zero auto-publish (mandatory Human Publication Gate)
- Reverse revocation cascade (`tombstone=True`)
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

from ..exceptions import PermissionDeniedError, ValidationError
from ..server.auth import InMemoryReplayStore
from .contract import (
    CONNECTOR_CONTRACT_VERSION,
    EVENT_TYPES,
    PLATFORM_LABELS,
    REVOCATION_REASONS,
    SUPPORTED_PLATFORMS,
    CollaborationSegment,
    ConnectorReceipt,
    assert_safe_connector_payload,
    map_collaboration_acl,
    validate_source_deeplink,
    verify_connector_webhook_signature,
)


def _parse_segments(raw_segments: Any) -> list[CollaborationSegment]:
    if not isinstance(raw_segments, list) or not raw_segments:
        raise ValidationError("COLLABORATION_SEGMENTS_REQUIRED")
    if len(raw_segments) > 500:
        raise ValidationError("COLLABORATION_SEGMENTS_LIMIT_EXCEEDED")
    segments: list[CollaborationSegment] = []
    for idx, item in enumerate(raw_segments, start=1):
        if not isinstance(item, dict):
            raise ValidationError(f"INVALID_SEGMENT_OBJECT:{idx}")
        text = str(item.get("text") or "").strip()
        if not text:
            raise ValidationError(f"EMPTY_SEGMENT_TEXT:{idx}")
        speaker_id = str(item.get("speaker_id") or f"speaker_{idx}").strip()
        speaker_name = str(item.get("speaker_name") or speaker_id).strip()
        start_ms = item.get("start_ms")
        end_ms = item.get("end_ms")
        ts_label = str(item.get("timestamp_label") or "").strip()
        if not ts_label:
            if isinstance(start_ms, int) and start_ms >= 0:
                total_sec = start_ms // 1000
                hh, rem = divmod(total_sec, 3600)
                mm, ss = divmod(rem, 60)
                ts_label = f"{hh:02d}:{mm:02d}:{ss:02d}"
            else:
                ts_label = f"00:{idx:02d}:00"
        unit_kind = str(item.get("unit_kind") or "fact").strip()
        if unit_kind not in ("fact", "decision_candidate", "action_item"):
            unit_kind = "fact"
        segments.append(
            CollaborationSegment(
                speaker_id=speaker_id,
                speaker_name=speaker_name,
                text=text,
                timestamp_label=ts_label,
                start_ms=start_ms if isinstance(start_ms, int) else None,
                end_ms=end_ms if isinstance(end_ms, int) else None,
                unit_kind=unit_kind,
                message_id=str(item["message_id"]).strip() if item.get("message_id") else None,
            )
        )
    return segments


class CollaborationConnectorService:
    """Executes standardized external collaboration & meeting connector intake against EKF."""

    def __init__(self, ekf_service: Any) -> None:
        self.ekf = ekf_service

    def handle_webhook(
        self,
        *,
        raw_body: bytes,
        headers: Mapping[str, str],
        webhook_secret: str,
        replay_store: Optional[InMemoryReplayStore] = None,
        submitter_is_governance_admin: bool = False,
        now_ts: Optional[int] = None,
    ) -> ConnectorReceipt:
        """Authenticated HTTP Webhook entrypoint (HMAC + skew + nonce + payload guard)."""
        sig_meta = verify_connector_webhook_signature(
            headers,
            raw_body,
            webhook_secret,
            replay_store=replay_store,
            now_ts=now_ts,
        )
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValidationError("INVALID_CONNECTOR_JSON_PAYLOAD") from exc
        if not isinstance(payload, dict):
            raise ValidationError("CONNECTOR_PAYLOAD_MUST_BE_OBJECT")
        if payload.get("platform") and str(payload["platform"]).strip() != sig_meta["platform"]:
            raise ValidationError("CONNECTOR_PLATFORM_HEADER_BODY_MISMATCH")
        payload = {**payload, "platform": sig_meta["platform"]}

        event_type = str(payload.get("event_type") or "").strip()
        if event_type == "revocation":
            return self.handle_revocation_event(payload, signature_verified=True)
        return self.ingest_collaboration_event(
            payload,
            submitter_is_governance_admin=submitter_is_governance_admin,
            signature_verified=True,
        )

    def ingest_collaboration_event(
        self,
        event: dict[str, Any],
        *,
        submitter_is_governance_admin: bool = False,
        signature_verified: bool = False,
    ) -> ConnectorReceipt:
        """Validates, maps permissions, and feeds a collaboration/meeting payload into IKC."""
        if not isinstance(event, dict):
            raise ValidationError("CONNECTOR_PAYLOAD_MUST_BE_OBJECT")
        # 1. Fail-Closed credential/secret field guard
        assert_safe_connector_payload(event)

        platform = str(event.get("platform") or "").strip()
        if platform not in SUPPORTED_PLATFORMS:
            raise ValidationError(f"UNSUPPORTED_CONNECTOR_PLATFORM:{platform}")

        event_type = str(event.get("event_type") or "message_archive").strip()
        if event_type not in ("message_archive", "meeting_transcript"):
            raise ValidationError(f"UNSUPPORTED_INTAKE_EVENT_TYPE:{event_type}")

        # 2. Enforce zero auto-publish contract
        if bool(event.get("auto_publish_requested", False)):
            raise PermissionDeniedError("AUTO_PUBLISH_FORBIDDEN_FOR_COLLABORATION")

        tenant_id = str(event.get("tenant_id") or "").strip()
        idempotency_key = str(event.get("idempotency_key") or "").strip()
        external_id = str(event.get("external_id") or "").strip()
        owner_id = str(event.get("owner_id") or "").strip()
        title = str(event.get("title") or "").strip()
        if not tenant_id or not idempotency_key or not external_id or not owner_id:
            raise ValidationError("MISSING_REQUIRED_CONNECTOR_IDENTITY_FIELDS")
        if not title:
            zh_label, _ = PLATFORM_LABELS.get(platform, (platform, platform))
            title = f"{zh_label} · {external_id}"

        channel_scope = str(event.get("channel_scope") or "project_group").strip()
        policy_generation = int(event.get("policy_generation") or 1)
        if policy_generation < 1:
            raise ValidationError("INVALID_POLICY_GENERATION")

        usage_purposes = tuple(
            str(u).strip() for u in (event.get("usage_purposes") or ["agent_rag"]) if str(u).strip()
        )
        if "model_training" in usage_purposes and not str(event.get("training_approval_ref") or "").strip():
            raise PermissionDeniedError("MODEL_TRAINING_PURPOSE_REQUIRES_APPROVAL_REF")

        deeplink = validate_source_deeplink(event.get("source_deeplink"))

        # 3. Deterministic least-privilege permission mapping (server-enforced)
        mapped = map_collaboration_acl(
            platform=platform,
            channel_scope=channel_scope,
            owner_id=owner_id,
            participant_user_ids=event.get("participant_user_ids") or (),
            department_ids=event.get("department_ids") or (),
            role_codes=event.get("role_codes") or (),
            requested_visibility=event.get("requested_visibility"),
            explicit_public_approval_ref=event.get("explicit_public_approval_ref"),
            submitter_is_governance_admin=submitter_is_governance_admin,
        )

        # 4. Parse structured message/transcript segments with native timestamp anchors
        segments = _parse_segments(event.get("segments"))
        formatted_lines = [seg.to_ikc_line() for seg in segments]
        raw_bytes = ("\n".join(formatted_lines) + "\n").encode("utf-8")

        related_refs = tuple(
            str(r).strip() for r in (event.get("related_entity_refs") or ()) if str(r).strip()
        )
        source_system_id = str(event.get("source_system_id") or f"connector_{platform}").strip()
        account_binding_ref = str(event.get("account_binding_ref") or f"acct_bind_{platform}_{external_id}").strip()

        # 5. Execute real IKC collaboration pipeline (checkpointed, deduped, human-gated)
        job = self.ekf.submit_intake(
            tenant_id=tenant_id,
            idempotency_key=idempotency_key,
            pipeline_kind="collaboration",
            source_system_id=source_system_id,
            external_id=external_id,
            media_type="text/plain; charset=utf-8",
        )
        origin_kind = "meeting" if event_type == "meeting_transcript" else "chat"
        exec_res = self.ekf.execute_production_job(
            tenant_id=tenant_id,
            job_id=job.job_id,
            raw_bytes=raw_bytes,
            source_system_id=source_system_id,
            external_id=external_id,
            access_policy_ref=mapped.access_policy_ref,
            owner_id=owner_id,
            origin_kind=origin_kind,
            media_type="text/plain; charset=utf-8",
            metadata={
                "connector_contract": CONNECTOR_CONTRACT_VERSION,
                "platform": platform,
                "event_type": event_type,
                "channel_scope": channel_scope,
                "title": title,
                "channel_or_meeting_id": str(event.get("channel_or_meeting_id") or external_id),
                "source_deeplink": deeplink or "",
                "policy_generation": policy_generation,
                "account_binding_ref": account_binding_ref,
                "related_entity_refs": list(related_refs),
                "mapped_acl": mapped.to_dict(),
                "received_at": datetime.now(timezone.utc).isoformat(),
            },
            whole_document_atomic_publication=False,
            ownership_verified=bool(event.get("ownership_verified", True)),
            target_space_visibility=mapped.target_space_visibility,
            usage_purposes=usage_purposes,
        )

        # Persist connector envelope metadata alongside publication record for rich review UX & graph linking
        pub_record = self.ekf.sidecar.get_record("publications", tenant_id, exec_res.publication.publication_id)
        if pub_record is not None:
            pub_record["connector_meta"] = {
                "platform": platform,
                "event_type": event_type,
                "title": title,
                "channel_scope": channel_scope,
                "channel_or_meeting_id": str(event.get("channel_or_meeting_id") or external_id),
                "source_deeplink": deeplink or "",
                "account_binding_ref": account_binding_ref,
                "policy_generation": policy_generation,
                "related_entity_refs": list(related_refs),
                "mapped_acl": mapped.to_dict(),
            }
            self.ekf.sidecar.put_record("publications", tenant_id, exec_res.publication.publication_id, pub_record)

        return ConnectorReceipt(
            contract_version=CONNECTOR_CONTRACT_VERSION,
            event_type=event_type,
            platform=platform,
            tenant_id=tenant_id,
            idempotency_key=idempotency_key,
            status="accepted_pending_human_gate",
            job_id=exec_res.job.job_id,
            asset_id=exec_res.source_record.asset_id,
            publication_id=exec_res.publication.publication_id,
            publication_state=exec_res.publication.state,
            dedup_relation=exec_res.dedup.relation_kind,
            extract_count=len(exec_res.extracts),
            anchor_kind="meeting_timestamp",
            mapped_acl=mapped.to_dict(),
            related_entity_refs=related_refs,
            signature_verified=signature_verified,
        )

    def handle_revocation_event(
        self,
        event: dict[str, Any],
        *,
        signature_verified: bool = False,
    ) -> ConnectorReceipt:
        """Handles reverse revocation signals (recalled message, removed member, revoked meeting)."""
        if not isinstance(event, dict):
            raise ValidationError("CONNECTOR_PAYLOAD_MUST_BE_OBJECT")
        assert_safe_connector_payload(event)

        platform = str(event.get("platform") or "").strip()
        if platform not in SUPPORTED_PLATFORMS:
            raise ValidationError(f"UNSUPPORTED_CONNECTOR_PLATFORM:{platform}")

        tenant_id = str(event.get("tenant_id") or "").strip()
        idempotency_key = str(event.get("idempotency_key") or "").strip()
        reason = str(event.get("revocation_reason") or "message_recalled").strip()
        if not tenant_id or not idempotency_key:
            raise ValidationError("MISSING_REQUIRED_REVOCATION_FIELDS")
        if reason not in REVOCATION_REASONS:
            raise ValidationError(f"UNSUPPORTED_REVOCATION_REASON:{reason}")

        resource_id = str(event.get("resource_id") or "").strip() or None
        account_binding_ref = str(event.get("account_binding_ref") or "").strip() or None
        projection_id = str(event.get("projection_id") or "").strip() or None
        if not any((resource_id, account_binding_ref, projection_id)):
            raise ValidationError("REVOCATION_TARGET_REQUIRED")

        cascade = self.ekf.propagate_resource_revocation(
            tenant_id=tenant_id,
            resource_id=resource_id,
            account_binding_ref=account_binding_ref,
            projection_id=projection_id,
            reason=f"{platform.upper()}_{reason.upper()}",
            tombstone=True,
        )
        return ConnectorReceipt(
            contract_version=CONNECTOR_CONTRACT_VERSION,
            event_type="revocation",
            platform=platform,
            tenant_id=tenant_id,
            idempotency_key=idempotency_key,
            status="revoked_tombstoned",
            revocation_summary=cascade,
            signature_verified=signature_verified,
        )

    @staticmethod
    def preset_events(tenant_id: str = "demo-org") -> dict[str, dict[str, Any]]:
        """Deterministic synthetic connector presets for testing all 4 platforms + security guards."""
        stamp = datetime.now(timezone.utc).strftime("%H%M%S")
        return {
            "feishu_im": {
                "label_zh": "飞书群聊 · @OpenBot 归档",
                "label_en": "Feishu IM · @OpenBot Archive",
                "description_zh": "模拟飞书销售财务协同群多选消息沉淀，自动映射为角色权限并关联 ABC 客户图谱。",
                "description_en": "Simulates Feishu project group archival with role-scoped ACL and ABC Customer graph link.",
                "payload": {
                    "contract_version": CONNECTOR_CONTRACT_VERSION,
                    "event_type": "message_archive",
                    "platform": "feishu",
                    "tenant_id": tenant_id,
                    "idempotency_key": f"feishu:chat_oc_abc_sales:msg_{stamp}",
                    "source_system_id": "feishu_im",
                    "external_id": f"om_feishu_{stamp}",
                    "channel_or_meeting_id": "oc_c360_abc_sales_finance",
                    "channel_scope": "project_group",
                    "title": "飞书群聊沉淀 · ABC 客户 Q4 发货与信用额度沟通结论",
                    "owner_id": "marketer",
                    "ownership_verified": True,
                    "participant_user_ids": ["marketer", "admin", "eng-lead"],
                    "department_ids": ["marketing"],
                    "role_codes": ["sales", "finance"],
                    "policy_generation": 4,
                    "usage_purposes": ["agent_rag"],
                    "auto_publish_requested": False,
                    "related_entity_refs": ["c360_customer_abc"],
                    "account_binding_ref": "acct_bind_feishu_abc",
                    "source_deeplink": f"feishu://chat/oc_c360_abc_sales_finance/msg/om_{stamp}",
                    "segments": [
                        {
                            "speaker_id": "u_sales_lin",
                            "speaker_name": "林经理(销售)",
                            "timestamp_label": "14:20:05",
                            "unit_kind": "decision_candidate",
                            "text": "决策: ABC 制造同意维持 Net 45 账期，但 Q4 二期扩产首付款比例提升至 35%。",
                        },
                        {
                            "speaker_id": "u_fin_chen",
                            "speaker_name": "陈主管(财务)",
                            "timestamp_label": "14:22:40",
                            "unit_kind": "action_item",
                            "text": "行动项: 本周五前由财务更新 ABC 信用评级补充协议并同步 ERP 授信。",
                        },
                    ],
                },
            },
            "tencent_meeting": {
                "label_zh": "腾讯会议 · 会后录音转写自动回流",
                "label_en": "Tencent Meeting · Auto Transcript Intake",
                "description_zh": "模拟腾讯会议结束 Webhook 回流，保留毫秒级发言时间戳锚点，推送主持人人审确认。",
                "description_en": "Simulates post-meeting transcript webhook with speaker millisecond anchors awaiting host review.",
                "payload": {
                    "contract_version": CONNECTOR_CONTRACT_VERSION,
                    "event_type": "meeting_transcript",
                    "platform": "tencent_meeting",
                    "tenant_id": tenant_id,
                    "idempotency_key": f"tmeeting:mtg_abc_q3_review:{stamp}",
                    "source_system_id": "tencent_meeting",
                    "external_id": f"tm_rec_{stamp}",
                    "channel_or_meeting_id": "mtg_2026_q3_abc_delivery",
                    "channel_scope": "internal_meeting",
                    "title": "腾讯会议转写 · ABC 二期产线交付与回款风险评审会",
                    "owner_id": "admin",
                    "ownership_verified": True,
                    "participant_user_ids": ["admin", "eng-lead", "marketer"],
                    "department_ids": ["engineering"],
                    "role_codes": ["sales", "finance", "engineering"],
                    "policy_generation": 4,
                    "usage_purposes": ["agent_rag"],
                    "auto_publish_requested": False,
                    "related_entity_refs": ["c360_customer_abc"],
                    "account_binding_ref": "acct_bind_tmeeting_abc",
                    "source_deeplink": f"tmeeting://meeting/mtg_2026_q3_abc_delivery/rec_{stamp}",
                    "segments": [
                        {
                            "speaker_id": "u_cfo_abc",
                            "speaker_name": "张总监(客户财务)",
                            "start_ms": 845000,
                            "end_ms": 889000,
                            "unit_kind": "decision_candidate",
                            "text": "决策: 客户确认验收单签字后 15 个工作日内结清 Q3 第二批应收款项。",
                        },
                        {
                            "speaker_id": "u_eng_zhou",
                            "speaker_name": "周工(交付)",
                            "start_ms": 1120000,
                            "end_ms": 1164000,
                            "unit_kind": "action_item",
                            "text": "行动项: 工程团队需在下周二前提交 DWG-ABC-2026-009 压力联锁复核报告。",
                        },
                    ],
                },
            },
            "wecom": {
                "label_zh": "企业微信 · 客户服务群结论沉淀",
                "label_en": "WeCom · Customer Group Archive",
                "description_zh": "模拟企业微信客户交付群沉淀售后 SLA 约定，按部门与角色收敛最小权限。",
                "description_en": "Simulates WeCom customer support group archival with least-privilege scoping.",
                "payload": {
                    "contract_version": CONNECTOR_CONTRACT_VERSION,
                    "event_type": "message_archive",
                    "platform": "wecom",
                    "tenant_id": tenant_id,
                    "idempotency_key": f"wecom:room_wr_abc:{stamp}",
                    "source_system_id": "wecom_im",
                    "external_id": f"wc_msg_{stamp}",
                    "channel_or_meeting_id": "wr_abc_vip_support",
                    "channel_scope": "department_group",
                    "title": "企业微信沉淀 · ABC 客户 VIP 备件响应 SLA 确认",
                    "owner_id": "eng-lead",
                    "ownership_verified": True,
                    "participant_user_ids": ["eng-lead", "admin"],
                    "department_ids": ["engineering"],
                    "role_codes": ["engineering", "sales"],
                    "policy_generation": 4,
                    "usage_purposes": ["agent_rag"],
                    "auto_publish_requested": False,
                    "related_entity_refs": ["c360_customer_abc"],
                    "account_binding_ref": "acct_bind_wecom_abc",
                    "source_deeplink": f"wecom://room/wr_abc_vip_support/msg/wc_{stamp}",
                    "segments": [
                        {
                            "speaker_id": "u_cs_wang",
                            "speaker_name": "王经理(售后)",
                            "timestamp_label": "10:15:12",
                            "unit_kind": "decision_candidate",
                            "text": "决策: ABC 华东工厂关键阀门备件执行 4 小时到场响应 SLA。",
                        },
                    ],
                },
            },
            "dingtalk": {
                "label_zh": "钉钉 · 私密 1v1 备忘（自动收敛仅个人）",
                "label_en": "DingTalk · Private 1v1 (Auto Personal ACL)",
                "description_zh": "模拟钉钉私聊/个人闪记沉淀，验证服务端强制映射为仅个人可见且不扩权。",
                "description_en": "Simulates DingTalk DM intake proving server forces personal-only least privilege.",
                "payload": {
                    "contract_version": CONNECTOR_CONTRACT_VERSION,
                    "event_type": "message_archive",
                    "platform": "dingtalk",
                    "tenant_id": tenant_id,
                    "idempotency_key": f"dingtalk:dm_private:{stamp}",
                    "source_system_id": "dingtalk_im",
                    "external_id": f"dt_dm_{stamp}",
                    "channel_or_meeting_id": "cid_dm_private_01",
                    "channel_scope": "direct_message",
                    "title": "钉钉私聊备忘 · ABC 商务谈判底价个人笔记",
                    "owner_id": "admin",
                    "ownership_verified": True,
                    "participant_user_ids": ["admin"],
                    "policy_generation": 4,
                    "usage_purposes": ["agent_rag"],
                    "auto_publish_requested": False,
                    "account_binding_ref": "acct_bind_dingtalk_admin",
                    "source_deeplink": f"dingtalk://chat/cid_dm_private_01/msg/dt_{stamp}",
                    "segments": [
                        {
                            "speaker_id": "admin",
                            "speaker_name": "商务负责人",
                            "timestamp_label": "18:05:30",
                            "unit_kind": "fact",
                            "text": "个人谈判备忘：年度框架阶梯折扣底线不超过 6%，仅限个人复盘使用。",
                        },
                    ],
                },
            },
            "revocation": {
                "label_zh": "反向撤权 · 飞书/会议权限回收级联",
                "label_en": "Revocation · Upstream Tombstone Cascade",
                "description_zh": "模拟上游平台撤回消息或吊销会议访问权限，触发 SDK 级联置墓碑 Fail-Closed。",
                "description_en": "Simulates upstream recall or revoked meeting access cascading tombstones in SDK.",
                "payload": {
                    "contract_version": CONNECTOR_CONTRACT_VERSION,
                    "event_type": "revocation",
                    "platform": "feishu",
                    "tenant_id": tenant_id,
                    "idempotency_key": f"feishu:revoke:{stamp}",
                    "revocation_reason": "meeting_access_revoked",
                    "resource_id": "c360_meeting_abc",
                    "source_system_id": "feishu_meetings",
                },
            },
            "forbidden_guard": {
                "label_zh": "安全拦截测试 · 含非法凭据字段",
                "label_en": "Security Guard · Forbidden Secret Field",
                "description_zh": "故意注入违规 app_secret 字段，验证连接器守卫在入库前 100% Fail-Closed 拦截。",
                "description_en": "Injects forbidden app_secret field to verify Fail-Closed rejection before intake.",
                "payload": {
                    "contract_version": CONNECTOR_CONTRACT_VERSION,
                    "event_type": "message_archive",
                    "platform": "feishu",
                    "tenant_id": tenant_id,
                    "idempotency_key": f"feishu:bad_secret:{stamp}",
                    "source_system_id": "feishu_im",
                    "external_id": f"om_bad_{stamp}",
                    "channel_scope": "project_group",
                    "title": "违规测试载荷（包含敏感凭据）",
                    "owner_id": "admin",
                    "app_secret": "REDACTED_SIMULATED_FORBIDDEN_FIELD",
                    "segments": [
                        {
                            "speaker_id": "u_test",
                            "speaker_name": "测试员",
                            "text": "该载荷必须被 FORBIDDEN_CONNECTOR_FIELD 拒绝。",
                        }
                    ],
                },
            },
        }
