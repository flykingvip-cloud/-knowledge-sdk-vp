# OpenBot 团队专项实施与跨仓联调方案（执行交接版）

**文档编号：** `OB-EKF-IMPL-PLAN-V3.1`  
**适用对象：** OpenBot 研发与架构团队（`flykingvip-cloud/openbot-vp`）  
**协同主文档：** `EKB-EKF-MASTER-PLAN-V3.1`、`KNOWLEDGE_SDK_TEAM_IMPLEMENTATION_PLAN.md`  
**双仓基线锁：** `openbot-vp@main (e3974e0ba6f820b1a58f2591381cc8c6b614e09d)` ↔ `knowledge-sdk@main (f8c41088afc0bcba7a31a302cd1ae7eb68a9526f)`  
**文档定位：** 本文档为 OpenBot 端独立可执行任务书与跨仓联调规范，已自包含双端统一架构、精确代码落点、共享契约、分阶段交付清单与联调门禁，可直接用于团队排期与联合验收。

---

## 一、统一战略目标与双端硬边界（双团队共识）

### 1.1 总体目标：Enterprise Knowledge & Data Intelligence Infrastructure
双方联合将平台升级为**企业知识与数据智能基础设施**，打破“文档归 Knowledge SDK、企业系统数据归 OpenBot”的孤岛割裂，以**统一企业语义层（Enterprise Semantic Layer）**与**统一企业知识资源目录（Enterprise Knowledge Resource Registry）**为枢纽，让 Agent 通过单一入口同时消费合同/制度文档、ERP/CRM/OA 业务对象、物化知识快照、会议协作与确定性指标，并输出可追溯、可验真的双权威 Evidence。

### 1.2 OpenBot 与 Knowledge SDK 的唯一职责划分（严禁越界）

| 维度 | **OpenBot（本团队主责 · L4）** | **Knowledge SDK（协同团队主责 · L3）** | **企业数据中台（L2 · 可插拔可选）** |
|---|---|---|---|
| **核心定位** | **Enterprise AI & Data Execution Platform**（Agent 交互、系统连接、数据治理执行、物化生产、对象实例运行时与工作台 UI） | **Enterprise Knowledge Infrastructure**（文档/知识资产核心、IKC 异步生产、统一语义层、跨来源知识图谱、统一资源目录与联合 Evidence） | **Enterprise Data Engineering**（大型企业已有湖仓/ETL/CDC/MDM/离线数仓时按需对接；无 L2 时由 OpenBot 直连 L1 → L3） |
| **唯一写主资产** | 连接器与加密凭据库、OAuth/SAR 会话、Data Gateway、**三模式物化引擎（`ProjectionSpec`）**、`SemanticObjectRuntimeBinding`（物理字段映射）、`ObjectIdentity`（跨系统身份解析）、受控数据执行与指标计算、`DataEvidenceAttestation` 签发、工作台与运营 UI | Knowledge Core（文档/版本/ACL/混合检索）、IKC 异步队列与发布状态机、`Ontology` 标准类型/关系、`Terminology`、`BusinessMetricDefinition`（口径与受限 `formula_ast`）、跨来源 `KnowledgeGraph`、统一 `Resource Registry`、`Domain Pack`、`EvidencePack` | 数据仓库/湖仓、主数据 MDM、独立私有模型训练数据集工厂（阶段 5+） |
| **红线禁止** | ① 不保留与 SDK 平行的第二套知识发现器、硬编码检索词表（退场 `enterprise-data-query.ts`）或独立本体写主；② **废除** `canReadViaRobotBinding` 绕过用户 ACL 读私密库的越权路径；③ 严禁把未脱敏原始行、数据库连接串、Token/Cookie 推给 SDK | 不建 ERP/CRM/DB 连接器、不存业务库凭证、不直连业务库 SQL、不建业务对象实例库、不建 Agent/Workflow Runtime、不在缺乏源权威时单方宣称外部数据有效 | 不替代 L3 语义与知识证据治理；未授 `model_training` 用途资产禁入训练 |

---

## 二、OpenBot 现有资产精准盘点与改造策略（基于 `e3974e0b` 实码）

OpenBot 现有企业数据能力中心（`src/gateway/enterprise-data/` 共 **102 个非测试 TS 文件、23,629 行源码、64 套测试**；`src/gateway/server-methods/enterprise-data*.ts` 共 **12 个文件、116 个 RPC**）已具备生产级底座。本次改造遵循 **“4 保留、4 改造、2 退场、2 新增”**，绝不推倒重来：

### 2.1 【坚定保留 · 100% 留在 OpenBot，不迁移至 SDK】
1. **生产级连接器与凭据保险库**：`connector-catalog.ts`、`connector-{yonyou-tplus,postgres,mysql,http-rest,notion}-package.ts`、`yonyou-tplus-sync.ts`、`connector-credential-vault.ts`、`connector-oauth.ts`、`source-connection-probe.ts`、`mcp-discovery.ts` → 直接产品化为 **Enterprise Knowledge Connect Center（`OB-02`）**。
2. **受控数据网关与安全治理**：`data-gateway.ts`、`scope-policy-store.ts`、`field-classification-store.ts`、`masking-engine.ts`、`approval-workflow.ts`、`governance-approval-store.ts`、`sar-governance-bridge.ts`、`audit-runtime.ts`、`indexed-store.ts`。
3. **三模式物化引擎与数据事件总线**：`projection-spec-store.ts`、`projection-materializer.ts`、`{scheduled,event-driven,on-demand}-projection-materializer.ts`、`projection-template-engine.ts`、`knowledge-publication.ts`、`knowledge-feed-item-store.ts`、`knowledge-lineage-store.ts`、`enterprise-data-event-bus.ts`、`data-asset-linkage.ts`。
4. **现行安全基石（EDGSC §5.4 / §12 红线 5）**：`capability-agent-invoke-runtime.ts` 默认坚持 **Agent 消费受控知识对象、不直调原始 ConnectorAction**；仅在阶段 4 经独立安全评审后，针对显式审批的只读高时效 `DataCapability` 开放受控 Mode A/B 实时虚拟查询。

### 2.2 【必须改造的 4 项核心代码模块】

| 编号 | 现有模块路径 | 现网问题 | 具体改造要求 |
|---|---|---|---|
| **R1** | `src/gateway/enterprise-data/semantic-object-store.ts`<br>`src/gateway/enterprise-data/semantic-object-types.ts` | 同时承担了“标准语义对象定义”与“物理字段/源绑定”，与 Knowledge SDK 存在写主冲突 | **拆分写主**：剥离标准 `OntologyObjectType / Property / RelationshipType` 定义权交由 SDK 维护；OpenBot 只读消费 SDK 导出的 `CatalogSeed`（扩展 `src/knowledge/v21-wave0/semantic-object-catalog-read-adapter.ts`），本地聚焦维护 **`SemanticObjectRuntimeBinding`（物理表/API/用友字段映射、脱敏分类、属性级源权威）** 与 **`ObjectIdentity`（跨系统实体身份解析，如 ERP 往来单位 ↔ CRM Account）**。 |
| **R2** | `src/gateway/enterprise-data/projection-materializer.ts`<br>`src/gateway/enterprise-data/knowledge-publication.ts`<br>`src/gateway/enterprise-data/knowledge-feed-item-store.ts` | `runProjectionMaterialization()` 写入本地 `knowledgeFeedItems` 后即止步，导致物化对象游离于统一知识检索、图谱与 Evidence 之外 | **接通物化出口（Mode C 双落点同步）**：保留 `decideKnowledgePublication()` 与 SAR 完整性闸门，在发布成功后通过新增的 **`SdkProjectionSyncAdapter`** 同步至 Knowledge SDK（见第三章 3.2 节双落点协议）；同时挂钩 `deleteKnowledgeFeedItem`、`AccountBinding` 吊销、`SeatActionGrant` 撤销与数据源归档，秒级向 SDK 推送 `tombstone=true` 失效事件。 |
| **R3** | `src/gateway/enterprise-data/agent-data-planner.ts`<br>`src/gateway/enterprise-data/agent-data-plan-types.ts` | 依赖静态 `OBJECT_KIND_TO_PROJECTION_CATEGORY` 本地规划，无法统一发现文档、跨系统图谱与指标 | **升级为 `UnifiedBusinessContextPlanner`**：接入 Knowledge SDK `discover_knowledge_resources`、`resolve_business_semantics`、`query_knowledge_associations` 与 `resolve_metrics_and_rules`，按统一资源清单编排消费（文档走 SDK、落点 B 快照走 OpenBot 分页读取、审批放行实时查走 Data Gateway Mode A/B、指标走 `OB-08` 计算器）。 |
| **R4** | `src/gateway/knowledge/knowledge-base-permissions.ts`<br>`src/gateway/knowledge/knowledge-base-members.ts` | ① `canReadViaRobotBinding` 允许仅凭 `robotIds` 绕过用户 ACL 读私密库（高危安全冲突）；② 成员以 `email` 而非稳定 `user_id` 匹配 | **安全收敛（阶段 1 硬门禁）**：① 废除 `canReadViaRobotBinding` 提权旁路，全面改为 `User ∩ Agent` 权限交集（公共机器人改用显式 `actor_type=service` 与公共空间授权）；② 成员授权主键迁移至稳定 `user_id`（`issuer + sub`），邮箱仅保留为邀请展示字段；③ 同步对接 `src/knowledge/adapter/client.ts` 的新共享契约。 |

### 2.3 【明确退场 / 降级的 2 项历史债务】
1. **淘汰 `src/gateway/knowledge/enterprise-data-query.ts`**：阶段 2 切换灰度、阶段 4 彻底下线 15 个用友关键词硬编码匹配逻辑，由 Knowledge SDK 统一语义解析 + 混合检索 + Resource Discovery 全面接管。
2. **降级 `src/gateway/knowledge/feed/enterprise-feed-adapter.ts`**：停止将 3200 字符截断载荷直接硬塞进独立 Knowledge Universe；收敛为两项清晰职责：① 面向 SDK 同步时的格式化与脱敏校验适配；② 落点 B 高敏/大宽表快照的受控分页读取器（`pageEnterpriseFeedPayload`，实时校验 `VisibilityPolicy ∩ SeatActionGrant`）。

### 2.4 【OpenBot 端必须新增的 4 项关键能力】
1. **`SdkProjectionSyncAdapter`（Mode C 双落点同步器 + 撤权推送器）**：位于 `src/knowledge/sync/` 或 `src/gateway/enterprise-data/`，负责把 `ProjectionSpec + FeedItem + Lineage` 按落点 A/B 推送并注册到 Knowledge SDK，且具备幂等重试与 `tombstone` 撤权推送。
2. **`DataEvidenceAttestation` 签发与在线验真端点**：所有经 OpenBot 执行的 Mode A/B 实时查询、Mode C 落点 B 快照读取和指标计算，必须签发标准 `DataEvidenceAttestation` 并暴露内部安全验真端点（`verification_endpoint`）供 Knowledge SDK `verify_joint_evidence` 实时回调核验。
3. **`OB-08` 受限 `formula_ast` 确定性指标计算执行器**：消费 SDK 已审批的 `BusinessMetricDefinition`（含币种、期间、退货/冲销、空值、舍入口径），对接 OpenBot Data Gateway（或企业 L2 数据中台）完成确定性计算，严禁 LLM 心算；默认不将高敏明文计算结果持久化至 SDK，仅回传 `result_ref / masked_value_summary / result_sha256` + `DataEvidenceAttestation`。
4. **产品工作台整合（`OB-01 / OB-02 / OB-03 / OB-06 / OB-07`）**：整合为 **Builder 初始化向导、Connect Center、Knowledge Intake（异步阶段进度展示，严禁上传即显示完成）、Knowledge Operations（发布审核、Tier 3 衍生资产确认、过期/冲突/Knowledge Gap 域管理员待办工单）、Agent Knowledge Profile**。

---

## 三、跨仓核心协议与联调契约（与 Knowledge SDK 团队双向对齐）

### 3.1 阶段 0 共同冻结的 10 大共享契约包
契约源码权威位于 `knowledge-sdk/contracts/enterprise-knowledge-formation-contract/v1/`，**OpenBot 侧必须按 SHA-256 Manifest 原样 pin 至 `src/knowledge/contracts-pin/`**（沿用 `src/knowledge/v21-wave0/contracts-pin/` 机制），双仓 CI 校验 100% 一致后方可进入编码：

1. `EnterpriseKnowledgeResource`（统一资源目录实体，强制含 `usage_purposes`，默认仅 `["agent_rag"]`，`model_training` 默认关闭）
2. `EnterpriseObjectReference`（OpenBot 传给 SDK 的脱敏对象实例引用，不含物理连接信息）
3. `KnowledgeProjectionManifest`（承载 OpenBot `ProjectionSpec + Lineage + SAR + MaskingReceipt + FreshnessSla`）
4. `SemanticObjectType`（SDK 只读下发的标准本体 `CatalogSeed`）
5. `SemanticRuntimeBinding`（OpenBot 持有的物理字段映射与属性权威声明的逻辑摘要）
6. `KnowledgeRelation`（跨来源图谱边，含来源、证据、有效时间窗与 6 级可信度）
7. `KnowledgeFreshnessDescriptor`（五类差异化新鲜度：文档生效期 / 物化 SLA / 实时事务 / 指标期间 / 会议确认态）
8. `EvidenceEnvelope`（统一 8 类证据信封 + OpenBot `DataEvidenceAttestation` 载荷）
9. `ResourceAccessContext`（`User ∩ Agent ∩ Tenant ∩ Space ∩ Purpose` 统一权限上下文与 `policy_generation`）
10. `KnowledgeResourceDiscoveryRequest`（统一资源发现请求与零侧信道响应契约）

> **强制安全校验铁律**：
> - OpenBot 发往 SDK 的任何契约载荷必须先过本地 **`FORBIDDEN_FIELDS` 守卫**（继续复用并扩展 `src/knowledge/v21-wave0/controlled-data-bridge-guard.ts`），严禁出现 `host / connection_string / jdbc / sql / password / token / cookie / secret / appSecret / openToken` 等物理连接与凭据字段；
> - `KnowledgeResource` 与 `DataCapabilityRef`（`mode: A|B|C`，`credential_handle: deleg:|svc:`）严格分离。

### 3.2 Mode C 物化产物接入 Knowledge SDK 的“双落点协议”

在 `projection-materializer.ts` 成功产出 `feedItem + lineage` 后，由 `SdkProjectionSyncAdapter` 按以下策略分流同步：

| 落点模式 | 适用物化对象 | OpenBot 动作 | 撤权与失效联动（硬门禁） |
|---|---|---|---|
| **落点 A：知识型物化快照（内容入 SDK IKC）** | 租户共享或部门/角色可见、相对平稳、需参与全文/向量检索与合同文档成网的摘要（如客户画像、往来单位、产品/存货主数据摘要、已审批单据摘要、合规网站快照） | 确认通过 `decideKnowledgePublication()` 与 `masking-engine` 后，调用 SDK `submit_intake(asset_type="materialized_snapshot")` 推送脱敏载荷、`KnowledgeProjectionManifest` 与 `source_policy_binding`（`projectionId / sourceId / policy_generation / masking_receipt / account_binding_ref`） | `deleteKnowledgeFeedItem`、`AccountBinding` 吊销、`SeatActionGrant` 撤销或源系统撤权时，立即调用 SDK `propagate_resource_revocation(tombstone=true)` |
| **落点 B：高敏 / 超宽表快照（内容留 OpenBot，指针入 SDK）** | 上万条销货单/库存流水明细、含高敏财务/毛利字段、或需强动态行级/席位过滤的物化快照 | 快照正文留在 OpenBot `indexed-store.ts`；仅调用 SDK `register_knowledge_resource` 注册逻辑元数据指针（`resource_type="materialized_snapshot"` + `DataCapabilityRef(mode="C", query_kind="snapshot_read")` + `freshness_descriptor`） | Agent 经 SDK 发现后回调 OpenBot `pageEnterpriseFeedPayload` / Data Gateway 实时校验 `VisibilityPolicy ∩ SeatActionGrant`；过期或撤权直接 Fail-Closed |

### 3.3 OpenBot 必须实现的 `DataEvidenceAttestation` 签发与验真契约
OpenBot 对所有外部数据查询（Mode A/B）、落点 B 快照读取（Mode C）及指标计算结果签发以下最小必填字段，并向 SDK 暴露可校验端点：
- `issuer`、`attestation_id`、`evidence_schema_version`、`issued_at`、`expires_at`
- `tenant_id`、`source_system_id`（逻辑 ID）、`source_generation`、`source_record_ref`（逻辑引用）
- `access_mode`（`A | B | C`）、`masking_receipt`、`freshness_ts`、`sar_verification`（网站会话必填）
- `verification_endpoint`、`revocation_status`、`integrity_hash`、`trace_context`（沿用 `ai-execution-trace-header-propagator.ts`）

### 3.4 联调调用面（阶段 0～4 契约先行）
在阶段 0～4，OpenBot 通过扩展现有 `src/knowledge/adapter/client.ts`（HMAC 签名 + `IdentityContext` + 正整数 `policy_generation`）调用双方冻结的 **12 个逻辑服务接口**（先通过受控非生产联调通道验证，**禁止假定 `/v2/spaces` 会变更或 `/v3/*` 会提前挂载**；外部稳定 HTTP 命名空间与薄 MCP 挂载在阶段 4 架构评审后正式冻结）：
- **IKC 生产**：`submit_intake`、`get_production_status`、`publish_asset`
- **资源注册**：`register_knowledge_resource`、`propagate_resource_revocation`
- **语义与指标**：`resolve_business_semantics`（含 `CatalogSeed`）、`lookup_terminology`、`resolve_metrics_and_rules`
- **发现与图谱**：`discover_knowledge_resources`、`query_knowledge_associations`
- **联合取证与运营**：`seal_joint_evidence`、`verify_joint_evidence`、`record_knowledge_gap`、`analyze_semantic_impact`

---

## 四、OpenBot 团队分阶段交付清单与跨仓联调门禁

| 阶段 | OpenBot 侧核心交付物 | 跨仓联调对接点（与 SDK 团队） | 本阶段硬门禁（未达标禁入下一阶段） |
|---|---|---|---|
| **阶段 0：基线锁死与契约冻结** | 1. 联合签发 `stage0-baseline-pin.json` 锁定 `e3974e0b`；<br>2. 在 `src/knowledge/contracts-pin/` pin 10 大共享契约与 Golden Vectors；<br>3. 冻结 `semantic-object-store.ts` 拆分设计、`SdkProjectionSyncAdapter` 方案与 `OB-08` 指标计算器立项；<br>4. 完成 `canReadViaRobotBinding` 清理方案与 EDGSC 红线 5 下 Mode A/B 审批例外预审。 | 双方 CI 交叉运行契约校验脚本，确保 JSON Schema、TS/Py DTO 与 SHA-256 Manifest 100% 一致。 | 3 份 ADR 与主方案签字通过；双仓契约校验全绿；`v21-reuse-v1` 既有守卫零回退。 |
| **阶段 1：最小知识闭环与权限收敛** | 1. 交付 `OB-01` Builder 向导初版、`OB-03` Intake Workspace（展示异步阶段状态，非上传即完成）、`OB-06` 基础发布审核台；<br>2. **完成 R4 安全修复**：废除 `canReadViaRobotBinding`，成员主键切至稳定 `user_id`；<br>3. 对接 SDK `submit_intake / get_production_status / publish_asset` 与 `kb://` 文档检索。 | Loopback 联调真实 `knowledge-sdk` 进程，跑通文档上传 → 异步生产 → 人工确认发布 → 授权检索 + `kb://` 引用闭环。 | 越权/绕权读私密库 **= 0**；文档在 SDK 撤权后 OpenBot 消费立即 Fail-Closed。 |
| **阶段 2：企业数据能力中心接入与物化双落点（核心）** | 1. 复用现有 102 文件企业数据中心包装为 `OB-02` Connect Center 与 `OB-04` 同步调度；<br>2. 交付 **`SdkProjectionSyncAdapter`**（Mode C 落点 A 推送 IKC + 落点 B 注册指针 + `tombstone` 撤权推送）；<br>3. 拆分 `semantic-object-store.ts`（只读消费 SDK `CatalogSeed`，本地维护 `RuntimeBinding` + `ObjectIdentity`）；<br>4. 交付 **`DataEvidenceAttestation` 签发与在线验真端点**；开始灰度替代 `enterprise-data-query.ts`。 | 联调真实脱敏 **用友 T+ / PostgreSQL** `ProjectionSpec`（落点 A 与落点 B 各 ≥ 1 条）贯通 SDK `Resource Registry` 与双权威 `verify_joint_evidence`。 | 脱敏物化对象可被 SDK 统一检索并与合同文档关联；模拟 `AccountBinding` 吊销 / `SeatActionGrant` 撤销 / `tombstone=true` / 验真端点超时，双端 **100% Fail-Closed**；`FORBIDDEN_FIELDS` 100% 拦截。 |
| **阶段 3：协作知识接入与 Tier 3 衍生资产审核** | 1. 交付协作源连接器（企微/钉钉/飞书/邮件/会议转写）推送至 SDK IKC；<br>2. 交付 Agent 成果归档入口（强制归属权校验，归属不明禁入公共空间）；<br>3. 在 `OB-06` 上线会议决策/行动项与 **Tier 3 `Knowledge-derived Asset`** 人工确认审核流。 | 联调 SDK 跨来源 `KnowledgeGraph` 查询与 Tier 3 候选发布流、CogniWeave 沉淀通道。 | 未经责任人确认的会议/聊天/AI 衍生资产 **0 条**自动发布；归属不明成果 **0 条**进入公共空间。 |
| **阶段 4：统一语义规划、确定性指标与 Customer 360 终验** | 1. `agent-data-planner.ts` 全面升级为 **`UnifiedBusinessContextPlanner`**（彻底下线 `enterprise-data-query.ts`，收敛 `enterprise-feed-adapter.ts`）；<br>2. 交付 **`OB-08` 受限 `formula_ast` 确定性指标计算执行器**；<br>3. 交付 `OB-07` Agent Knowledge Profile + 全链路 Trace；<br>4. 针对安全评审放行的只读高时效能力开放受控 **Mode A/B 实时虚拟查询**。 | 双方以脱敏/合成 Customer 360 Golden 集（12 对象 + 10 关系 + 7 类问答）完成 L4/L5 联合验收；联合评审冻结外部 HTTP/MCP 挂载方案。 | 权限越权 **= 0**、普通视图/图谱边侧信道泄漏 **= 0**、确定性指标 100% 落在书面口径容差内、敏感计算值无明文落盘 SDK、关键结论 100% 双权威可验真。 |
| **阶段 5：全域运营、Domain Pack 消费与 L2 对接** | 1. 交付完整 `OB-06` Knowledge Operations（五类新鲜度过期治理、映射冲突、Knowledge Gap 域管理员待办工单）；<br>2. 对接 SDK `Domain Pack` 的 `SkillDescriptor` 与 AOR 优化闭环；<br>3. 按需提供面向大型企业既有 **L2 数据中台/数仓** 的只读连接器与指标执行适配。 | 联调 SDK `KnowledgeGap` 定向工单（确保普通 Agent 响应零侧信道）与 Pack 安装/升级/回滚。 | Gap 工单仅对域治理管理员可见；行业包升级零改动 OpenBot 核心模型；未授 `model_training` 用途资产 100% 拦截。 |

---

## 五、联调故障注入与测试分工（OpenBot 必跑清单）

OpenBot 团队在每阶段合入与跨仓联调前，除单元测试外必须执行以下专项验证：
1. **契约与守卫测试（L2）**：跑通 pin 入本仓的 10 大契约 Golden Vectors；验证任何含物理连接串、SQL、Token、Cookie 的同步载荷均在离开 OpenBot 前被 `FORBIDDEN_FIELDS` 拦截。
2. **撤权与故障注入测试（L3）**：
   - 模拟 `AccountBinding` 被吊销、`SeatActionGrant` 被撤销、`deleteKnowledgeFeedItem` 触发 → 验证 `tombstone` 推送至 SDK 且落点 A/B 消费立即 Fail-Closed；
   - 模拟 OpenBot `verification_endpoint` 延迟/不可达 → 验证 SDK 联合 Evidence 消费 100% Fail-Closed，绝不降级放行；
   - 模拟高敏财务指标计算 → 验证发送给 SDK 封包的仅为 `result_ref / masked_value_summary / result_sha256`，无明文敏感值。
3. **测试数据合规红线（L5）**：所有联调与 Customer 360 验收仅允许使用**脱敏、合成或经正式书面授权的测试数据集**，严禁在研发/联调环境直连未脱敏的生产业务数据库。
