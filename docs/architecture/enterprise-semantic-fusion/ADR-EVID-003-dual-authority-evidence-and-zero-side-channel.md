# ADR-EVID-003: 双权威 EvidenceEnvelope、Mode C 双落点撤权、图谱零侧信道与用途隔离

**ADR 编号：** `ADR-EVID-003`（Rev 1.1）  
**状态：** Proposed（待架构评审签字）  
**日期：** 2026-12-22  
**关联文档：** `MASTER_IMPLEMENTATION_PLAN_V3.md`（V3.1）、`ADR-SEM-001`、`ADR-IKC-002`  

---

## 1. 背景与安全风险

在企业知识体系与实时业务数据融合场景下，系统面临三类极高危安全与合规风险：
1. **单方伪验真风险**：Knowledge SDK 持有 OpenBot 过去执行的查询摘要，却无法仅凭静态字段判断外部 ERP/CRM 数据源此刻是否已撤权或数据是否已变更。
2. **敏感计算值泄漏风险**：`deterministic_calculation` 证据若默认明文持久化 `computed_value`（如客户授信额度、财务应收金额、患者检验数值），将把受保护业务数据沉淀为越权风险点。
3. **存在性侧信道风险**：`sandbox/v21_reuse_v1/retrieval_plan.py` 原型在普通 Agent 视图返回了 `redacted_unauthorized_count` 与派生 `redaction_code`；同样，若 `KnowledgeGap` 直接向普通用户/Agent 暴露“缺资料 vs 无权限”的差异，攻击者或 Agent 可通过遍历客户/部门/合同过滤条件枚举隐藏资产。

---

## 2. 架构决策

### 2.1 统一 8 类 `EvidenceEnvelope` 与双权威消费重验

支持 8 类证据载荷：`document_excerpt`、`structured_data`、`live_data_query`、`materialized_snapshot`、`deterministic_calculation`、`semantic_inference`、`meeting_decision`、`external_reference`。

1. **强制信封字段**：
   `evidence_id`, `evidence_schema_version`, `evidence_type`, `provenance_kind`, `tenant_id`, `issuer`, `issued_at`, `expires_at`, `attestation_id`, `source_generation`, `integrity_hash`, `permission_context_ref`, `verification_endpoint`, `revocation_status`, `trace_context`。
2. **双权威验真铁律（Fail-Closed）**：
   - **Knowledge SDK 负责**：`kb://` URI/版本/`excerpt_hash` 完整性、文档/KB 实时 ACL 与 `policy_generation`、指标 `formula_ast` 版本审批态、`JointEvidencePack` Canonical SHA-256 完整性。
   - **OpenBot 负责**：`DataEvidenceAttestation` 签发与签名核验、实时数据查询真实性、Mode C 物化快照的 `masking_receipt / freshness_ts / sarVerification / tombstone` 核验、数据源/`AccountBinding`/`SeatActionGrant`/`DataCapability` 当前实时授权状态。
   - 消费任意联合 Evidence 时，**必须按证据类型分别向对应权威方实时重验**；任一权威方不可达、签名失效、撤权或 `tombstone=true`，一律 Fail-Closed 拒绝消费。
3. **Mode C 物化知识对象双落点安全与撤权联动**：
   - **落点 A（知识型摘要沉入 SDK IKC）**：入库必须绑定 `source_policy_binding`（`projectionId / sourceId / policy_generation / masking_receipt / account_binding_ref`）；当 OpenBot 发生 `deleteKnowledgeFeedItem`、`AccountBinding` 吊销、`SeatActionGrant` 撤销或源系统撤权时，必须立即向 SDK 推送 `tombstone=true` 并递增 `policy_generation`，使 SDK 检索索引与关联 Evidence 秒级失效。
   - **落点 B（高敏/超宽表快照留 OpenBot，指针入 SDK）**：SDK `Resource Registry` 仅存逻辑元数据指针与 `DataCapabilityRef(mode="C", query_kind="snapshot_read")`（严禁落盘原始行或连接串）；消费时经 OpenBot 实时评估 `VisibilityPolicy ∩ SeatActionGrant` 分页取数，并由 OpenBot 签发 `DataEvidenceAttestation`。
4. **敏感计算结果保护**：
   - `deterministic_calculation` 默认**禁止明文持久化敏感 `computed_value`**；
   - 默认仅存储 `result_ref`、`masked_value_summary`、`result_sha256`、`unit`、`classification`、`metric_ref`、`formula_version`、`input_evidence_ids`；读取原始值必须经实时双端授权校验。

### 2.2 零存在性侧信道双视图资源发现与知识图谱边级防护

- **废止**原型中的 `redacted_unauthorized_count` 与由未授权集合/计数派生的 `redaction_code`。
- **普通 `agent / end_user` 视图（含 Resource Discovery 与 Knowledge Graph 遍历）**：
  - 仅返回通过 `User ∩ Agent ∩ Tenant ∩ Space ∩ Asset ∩ SourceSystemPolicy ∩ Purpose` 与五类新鲜度过滤的授权资源；
  - **图谱节点 + 边双重鉴权**：跨来源 `KnowledgeGraph` 遍历必须在返回前同时过滤目标节点与关联边，**严禁通过未授权边计数、占位节点或关系摘要泄露受限合同/订单/事件的存在性**；
  - 对“无匹配资源”与“全部匹配资源无权访问”返回**字节级一致的空集合响应**；
  - 如需引导申请额外访问权，走独立的权限目录申请流程，绝不从发现接口泄露隐藏数量或原因。
- **独立 `audit / governance` 视图**：
  - 仅限具备独立审计权限的主体调用，返回完整过滤明细与拒绝原因；
  - 每次调用审计视图本身强制写入 `audit_events`。

### 2.3 Knowledge Gap Discovery 安全路由隔离

- 当 Agent 在检索、对象关联、指标求解或冲突检查中遇到异常或空结果时：
  - **对普通 Agent 的同步响应**：仍严格遵守 2.2 节零侧信道约束，绝不告知 Agent“某受限文档存在但你无权看”或泄露隐藏资源标题；
  - **服务端异步治理聚合**：在服务端结合脱敏任务上下文归类真正的知识缺口（如：有合同无订单关联、多版本制度冲突、会议决策未发布、有源表无指标定义、企业全库零匹配），生成 `KnowledgeGapEvent`；
  - **定向推送**：缺口工单仅在 OpenBot `Knowledge Operations` 中对持有对应业务域治理权限的知识管理员/数据管理员/领域专家可见。

### 2.4 消费用途与私有模型训练隔离（`usage_purposes`）

- 所有纳入统一目录的 `KnowledgeAsset` 与 `EnterpriseKnowledgeResource` 强制携带 `usage_purposes` 策略位：
  - 默认值仅含 `["agent_rag"]`；`model_training` 默认关闭（`deny_by_default`）；
  - **RAG 检索授权绝不等同于模型训练授权**：后续独立 `Enterprise AI Dataset Factory` 拉取训练语料时，必须经显式用途审批、二次脱敏与训练集血缘审计，未显式授权资产 100% 阻断。

---

## 3. 验收要求（硬门禁）

1. **零存在性侧信道测试（发现 + 图谱双覆）**：对同一组包含未授权/授权资源的查询条件反复切换 `Customer / Contract / Department / ResourceType / RelationType`，普通视图在资源发现与图谱多跳遍历下的响应结构与“无匹配资源”完全不可区分，泄漏计数 **= 0**。
2. **双端与 Mode C 撤权 Fail-Closed 测试**：分别模拟 ① Core 文档撤权、② OpenBot 数据源撤权、③ `AccountBinding` 吊销 / `SeatActionGrant` 撤销、④ `policy_generation` 递增、⑤ `tombstone=true`、⑥ OpenBot 验真端点不可用，验证 Mode C 落点 A/B 与联合 Evidence 消费阻断率 **= 100%**。
3. **敏感计算值落盘审计**：检查 `SidecarStore` 与封包存储介质，确认敏感等级为 `confidential / restricted` 的计算指标未以明文 `computed_value` 持久化。
4. **训练用途隔离测试**：模拟训练数据导出请求读取仅含 `agent_rag` 授权的合同/物化客户摘要/会议纪要，验证阻断率 **= 100%**。
