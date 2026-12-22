# Enterprise Knowledge Builder & Enterprise Knowledge Formation
## OpenBot × Knowledge SDK 统一落地实施方案（Master Plan V3.1 · 战略级修订定稿版）

**文档编号：** `EKB-EKF-MASTER-PLAN-V3.1`  
**文档状态：** 战略蓝图 × 双仓源码实审（`knowledge-sdk@f8c41088` / `openbot-vp@e3974e0b`）× 专家团队二次评审融合定稿（可直接作为 Stage 0 启动与第三方终审依据）  
**适用团队：** OpenBot 团队（`openbot-vp`）、Knowledge SDK 团队（`knowledge-sdk`）、AOR / CogniWeave 及企业数据平台协同团队  
**基线版本：** `knowledge-sdk@main (f8c41088)`、`openbot-vp@main (e3974e0b)`  
**授权声明：** 本方案为总体技术实施蓝图与阶段门禁执行书，**不构成** Schema v7/v8/v9 生产 DDL、`/v2/spaces` 语义修改、生产数据迁移或生产切流授权。  
**配套 ADR：**
- [`ADR-SEM-001-sidecar-storage-and-consistency.md`](./ADR-SEM-001-sidecar-storage-and-consistency.md)（独立语义/生产侧库与跨存储一致性）
- [`ADR-IKC-002-async-production-and-multimodal-slots.md`](./ADR-IKC-002-async-production-and-multimodal-slots.md)（IKC 异步知识生产、多模态槽位、Mode C 落点 A 与发布闸门）
- [`ADR-EVID-003-dual-authority-evidence-and-zero-side-channel.md`](./ADR-EVID-003-dual-authority-evidence-and-zero-side-channel.md)（双权威 Evidence、Mode C 双落点撤权、图谱边级零侧信道与用途隔离）

---

## 一、战略定位、四层总体架构与核心决策

### 1.1 产品目标升级与四层定位（三端协同 + 可插拔 L2，零重复建设）

产品总目标由传统知识库正式升级为 **Enterprise Knowledge & Data Intelligence Infrastructure（企业知识与数据智能基础设施）**：打破“文档知识归 SDK、业务系统数据归 OpenBot”的粗粒度割裂，**以统一企业语义层（Enterprise Semantic Layer）作为知识与数据的统一组织核心**，但绝不将物理存储、数据工程或系统连接器混为一谈。

```text
L1 · Enterprise Information Systems（企业信息产生层）
     ERP（用友 T+/SAP）· CRM · OA · MES · PLM · HRM · 财务 · 数据库 · 文件 · 邮件 · 会议 · 网站会话
        ↓
L2 · Enterprise Data Platform（可插拔可选层：企业数据整合、治理与计算层）
     Data Integration · Lakehouse/Warehouse · CDC · ETL/ELT · MDM · Data Quality · 批量指标计算
     [无独立 L2 时，由 OpenBot 企业数据能力中心直连 L1 → L3；有 L2 时，通过标准只读连接器无缝接入]
        ↓
L3 · Enterprise Knowledge Infrastructure（Knowledge SDK · 核心统一知识与语义基础设施）
     Enterprise Semantic Layer · Knowledge Asset · Knowledge Graph · Unified Resource Registry
     Dual-Authority Evidence · Multi-Model Freshness · Knowledge Governance & Evolution
        ↓
L4 · Enterprise AI & Data Execution Platform（OpenBot · AI 交互、数据执行与运营工作台）
     Enterprise Agent · Workflow · Builder/Connect/Operations UI · Connectors & Credential Vault
     Data Gateway · 3-Mode Projection Engine · Object Identity & Runtime Binding · Deterministic Metric Executor
     [协同层：AOR 评测优化闭环 + CogniWeave 认知记忆受控沉淀；独立后置链路：AI Dataset Factory]

贯穿全层：Identity（User ∩ Agent ∩ Tenant ∩ Space ∩ SourcePolicy）、Security、Governance、Observability、Audit
```

| 平台/层次 | 产品定位 | 唯一职责范围 | 严禁越界 |
|---|---|---|---|
| **Knowledge SDK（L3）** | **Enterprise Knowledge Infrastructure** | Knowledge Core（文档/版本/ACL/混合检索/回执）、IKC 异步知识生产与发布状态机、多模态结构化理解协议、Knowledge Identity & Deduplication、**Enterprise Semantic Layer**（Ontology/Terminology/Mapping/Metric & Rule AST）、Declarative Domain Pack、**跨来源 Knowledge Graph**、**统一 Enterprise Knowledge Resource Registry & Discovery**（含多维新鲜度与零侧信道）、Evidence 封包与治理演进（Impact/Quality/Gap） | 不建 ERP/CRM/DB 连接器、不存业务库凭证、不直连企业库 SQL、不建数据湖仓/ETL/CDC、不建业务对象实例库、不建 Agent/Workflow Runtime、不直接作为模型训练平台 |
| **OpenBot（L4）** | **Enterprise AI & Data Execution Platform** | 企业知识建设向导（Builder）、统一接入中心（Connect Center）、工作台与运营中心、企业系统连接器与加密凭据保险库（OAuth/SAR 会话）、Data Gateway（Scope/Masking/Approval/Audit）、**三模式数据物化生产引擎（定时/事件/按需 Projection）**、`SemanticObjectRuntimeBinding` & `ObjectIdentity` 跨系统身份解析、受控数据执行（Mode A/B/C）与确定性指标计算、`DataEvidenceAttestation` 签发、Agent/Skill/Workflow Runtime | 不保留与 SDK 平行的第二套知识发现器、硬编码检索词表、独立本体写主或平行 Evidence 权威存储 |
| **Enterprise Data Platform（L2 · 可插拔）** | **Enterprise Data Engineering & Intelligence** | 大规模数据采集（CDC/ETL）、湖仓存储、主数据（MDM）、海量明细统计与指标计算、独立私有模型训练数据准备（`Dataset Factory`） | 不替代 L3 业务语义组织、跨文档图谱关联与 Agent 级知识证据治理 |
| **AOR + CogniWeave** | **Agent Optimization & Cognitive Memory** | AOR 负责跨系统评测、Trace 分析与优化反馈；CogniWeave 保持 Agent 认知记忆写主，经受控 `Memory-to-Knowledge Promotion` 沉淀为企业候选知识 | 不绕过 SDK 发布闸门直写企业公共知识空间 |

### 1.2 五项正式确立的战略决策

| 战略问题 | 正式裁决 | 核心工程约束 |
|---|---|---|
| 1. 是否把企业系统物化知识纳入统一知识体系？ | **是，必须纳入** | OpenBot `EnterpriseKnowledgeProjectionSpec` 升格为统一三态模型（Virtual → Materialized → Derived）的核心组成部分，彻底消除双知识库脑裂 |
| 2. 是否将 OpenBot 企业数据能力全部迁移到 SDK？ | **否，统一契约、不搬迁执行** | OpenBot 2.3 万行连接器/凭据库/网关/物化引擎 100% 留在 OpenBot，仅在物化出口与发现/取证边界通过共享契约无缝对接 SDK |
| 3. 是否建设统一 Enterprise Semantic Layer？ | **是，作为全体系核心** | 严格区分 `Ontology Type`（SDK）、`Runtime Binding`（OpenBot）与 `Object Identity/Instance`（OpenBot 运行时写主，SDK 只读消费） |
| 4. 是否建设统一 Resource Registry、Graph、Discovery、Evidence？ | **是，由 SDK 承担知识侧权威** | 统一资源身份与零侧信道发现，同时保留 OpenBot 与源系统的实时访问权与撤权权威（双权威验真） |
| 5. 是否将企业数据中台/私有模型训练与知识基础设施合并？ | **否，分层协作、严格隔离用途** | L2 数据中台设为可插拔层；契约内置 `usage_purposes`（默认 `agent_rag`，`model_training` 默认拒绝），训练数据集工厂独立规划 |

### 1.3 从“组件堆叠”升级为“知识形成闭环（Formation Loop）”

整个实施工程以打通并持续强化以下**单一端到端闭环**为主线，而非横向孤立开发模块：

```text
Enterprise Knowledge Builder (初始化业务域 & 角色)
        ↓
Connect Center / Intake Workspace (接 1 个系统 + 传文档 + 接协作)
        ↓
Knowledge SDK IKC (独立异步队列 → 解析/多模态提取 → 去重定身 → 候选知识)
        ↓
Publication & Semantic Fusion (治理确认发布 → 业务对象/关系/术语/指标成网)
        ↓
Resource Registry & Zero-Side-Channel Discovery (权限 ∩ 新鲜度 ∩ 相关性路由)
        ↓
OpenBot Agent & Data Gateway (实时数据查询 + 确定性指标计算 + 文档取证)
        ↓
Dual-Authority Joint Evidence & Trace (双端验真 + 敏感计算值保护 + 全链路审计)
        ↓
Knowledge Operations & Gap Discovery (缺口工单 / 过期治理 / 质量评测 → 持续演进)
```

---

## 二、双仓代码现状盘点与可复用资产地图

所有设计直接锚定两个仓库**当前真实存在的代码模块**，严禁另起炉灶或隐性重构。

### 2.1 `knowledge-sdk`（`f8c41088`）复用与缺口矩阵

| 领域 | 仓库现有代码资产（已实测核查） | 当前成熟度 | V3 落地改造策略 |
|---|---|---|---|
| **Knowledge Core & ACL** | `client/base.py`, `storage/sqlite_store.py`, `storage/postgres_store.py`, `permissions/{engine,policy,redaction}.py`, `retrieval/{hybrid,excerpt,answers}.py` | **生产可用**（Schema v6 冻结，`python3 -S` 零依赖） | **完全冻结保护**，只通过公开契约与 `OutboxDispatcher` 联动，零 Core DDL 改动 |
| **v2 生产接口与认证** | `server/v2.py`（冻结 20 条 `ROUTES`）、`server/v2_auth.py`（HMAC `IdentityContext` + `policy_generation` 正整数校验） | **生产可用**（冻结） | **零变更**；新能力契约先行，不提前挂载 `/v2/semantic/*`，严守不挂载 `/v3/*` 草案 |
| **异步作业与幂等底座** | `contracts/ingestion_jobs.py`（乐观锁 `expected_revision`、安全枚举 `error_code`）、`contracts/idempotency.py`、`sandbox/v21_reuse_v1/ikc.py`（`IntakeJob / KnowledgeProductionJob / PipelineVersion / whole_document_atomic_publication`） | **契约 + 内存原型** | 在独立侧库中产品化为持久化 **IKC 异步生产引擎**（`Checkpoint / Retry / DLQ / Outbox / PublicationRecord`） |
| **事件、影响与审核底座** | `events/outbox.py`（幂等 `OutboxDispatcher`）、`impact/radar.py`（确定性 `ImpactRadar`）、`governance/{workflow,issues}.py`（仅追加 `review_decisions`、`evidence_issues`） | **生产可用** | 复用 `OutboxDispatcher` 实现 Core→侧库撤权同步；复用 `ImpactRadar` 范式建 `SemanticImpactAnalyzer`；复用 `review_decisions` 承接候选知识与映射审批；扩展 `evidence_issues` 为全域 `KnowledgeGap` 闭环 |
| **多模态与解析扩展** | `ingestion/parsers/{builtin,office,layout}.py`、`contracts/anchors.py`、`contracts/v21-reuse-v1/model-adapter.schema.json`（`slot:/deleg:/svc:` 注入模式） | **文本/Office 可用；OCR/VLM/CAD 为 Hook** | 定义统一多模态 `Adapter` 协议与原生结构锚点（页码/表格行列/图框坐标/会议时间戳），重型算子通过注入槽位或独立 Worker 执行，**保持 Core 零强依赖** |
| **资源发现与语义引用** | `sandbox/v21_reuse_v1/{resources,retrieval_plan,semantic_reference}.py`、`contracts/v21-reuse-v1/`（51 个向量 0 失败） | **沙箱原型**（存在 `redacted_unauthorized_count` 侧信道缺陷） | 复用 `KnowledgeResource ≠ DataCapabilityRef` 与 `FORBIDDEN_FIELDS` 安全不变式；**废止**普通视图未授权计数；补齐 14 类资源、新鲜度 7 字段与完整 `semantics/` 体系 |
| **Evidence 与 Pack** | `contracts/uri.py`（`kb://`）、`contracts/packs.py`（`EvidencePack` Canonical SHA-256）、`packs/service.py` | **仅支持文档级 `kb://`** | 新增 `contracts/evidence.py` 支持 8 类统一 `EvidenceEnvelope` 与**双权威消费重验** + 敏感计算值保护 |
| **CogniWeave 沉淀通道** | `connectors/cogniweave_precipitation.py`（Outbox 轮询沉淀原型） | **原型可用** | 接入 IKC 候选发布流，实现受控 `Memory-to-Knowledge Promotion`（去敏、归属校验、防自动进公共库） |

### 2.2 `openbot-vp`（`e3974e0b`）复用、改造与退场矩阵

经对 `openbot-vp@e3974e0b` 源码全量实审，OpenBot 企业数据能力中心已建成高度成熟的生产子系统：**`src/gateway/enterprise-data/` 共 102 个非测试 TS 文件（23,629 行源码）+ 64 个测试文件；`src/gateway/server-methods/enterprise-data*.ts` 共 12 个文件（5,239 行源码，暴露 116 个 `enterprise-data.*` RPC）；底层 `indexed-store.ts` 已落地 `node:sqlite` 权威行存**。改造必须以“保资产、拆边界、退硬编码”为原则：

| 领域 | 仓库现有代码资产（实码核查） | 当前成熟度与关键事实 | V3.1 落地改造策略（保留/改造/退场/新增） |
|---|---|---|---|
| **连接器与凭据保险库** | `connector-catalog.ts`、`connector-{yonyou-tplus,postgres,mysql,http-rest,notion}-package.ts`、`yonyou-tplus-sync.ts`(1030行)、`connector-credential-vault.ts`、`connector-oauth.ts`(577行)、`source-connection-probe.ts`、`mcp-discovery.ts`(620行) | **生产可用**：6 类生产连接器（用友 T+/PG/MySQL/HTTP REST/Notion/`site-session`）+ 2 类 Demo（Salesforce/SAP），含 OAuth 续期与加密保险库 | **【保留并强化】** 100% 留在 OpenBot，包装升级为 Connect Center（`OB-02`），严禁迁入 SDK |
| **受控数据网关与治理** | `data-gateway.ts`(724行)、`scope-policy-store.ts`、`field-classification-store.ts`、`masking-engine.ts`、`approval-workflow.ts`、`sar-governance-bridge.ts`(500行)、`audit-runtime.ts`、`capability-agent-invoke-runtime.ts`(517行) | **生产可用 + 硬安全红线**：`capability-agent-invoke-runtime.ts` 明文执行 **EDGSC §5.4 / §12 红线 5**（Agent 只消费 Knowledge Objects，禁直调 ConnectorAction） | **【保留 + 受控扩展】** 尊重红线 5 以受控物化为主干；对独立审批放行的只读 `DataCapability` 经 `controlled-data-bridge-guard` 开放 Mode A/B 实时虚拟查，并**新增 `DataEvidenceAttestation` 签发与验真端点** |
| **三模式物化引擎与事件总线** | `projection-spec-store.ts`、`projection-materializer.ts`(393行)、`{scheduled,event-driven,on-demand}-projection-materializer.ts`、`projection-template-engine.ts`(5模板)、`knowledge-publication.ts`(318行)、`knowledge-feed-item-store.ts`、`knowledge-lineage-store.ts`、`enterprise-data-event-bus.ts`(370行)、`data-asset-linkage.ts`(602行) | **生产可用**：已具备定时（5m→6h 退避）/事件/按需三模式物化、SAR 完整性发布闸门、血缘与新鲜度 SLA | **【保留引擎 + 改造出口】** 引擎留在 OpenBot；在 `runProjectionMaterialization()` 成功出口**新增 `SdkProjectionSyncAdapter`**，按 Mode C 双落点接入 SDK IKC 与 Resource Registry，并同步撤权/删除事件 |
| **现网物化消费层（技术债）** | `src/gateway/knowledge/enterprise-data-query.ts`(79行)、`src/gateway/knowledge/feed/enterprise-feed-adapter.ts`(735行)、`src/gateway/knowledge/knowledge-base-permissions.ts` | **现网痛点**：① `enterprise-data-query.ts` 硬编码 15 个用友关键词做子串匹配；② `enterprise-feed-adapter.ts` 以 3200 字符截断直塞数字人，无向量检索与图谱关联；③ `canReadViaRobotBinding` 存在绕过用户 ACL 越权缺陷 | **【退场与修复】** ① **淘汰** `enterprise-data-query.ts` 硬编码词表；② **降级** `enterprise-feed-adapter.ts` 为 SDK 同步适配与落点 B 分页读取器；③ **立即废除** `canReadViaRobotBinding`，对齐 `User ∩ Agent` 交集铁律 |
| **语义对象与规划器** | `semantic-object-store.ts`(383行)、`semantic-object-types.ts`、`agent-data-planner.ts`(533行) | **写主混杂 + 静态映射**：语义定义与物理映射同表；Planner 依赖静态 `OBJECT_KIND_TO_PROJECTION_CATEGORY` | **【拆分与升级】** 剥离标准 Ontology 归 SDK，OpenBot 聚焦 `SemanticObjectRuntimeBinding` 与 `ObjectIdentity` 跨系统身份解析；`agent-data-planner.ts` 升级为消费 SDK 统一发现与语义的 `UnifiedBusinessContextPlanner` |
| **SDK 互通与追踪底座** | `src/knowledge/adapter/client.ts`、`src/knowledge/v21-wave0/{ai-execution-trace-header-propagator,controlled-data-bridge-guard,revocation-purge-receipt,semantic-object-catalog-read-adapter}.ts` | **契约与守卫完备** | **【扩展】** 升级 pin `contracts/enterprise-knowledge-formation-contract/v1`，打通 IKC、Resource Registry、Graph、Dual-Authority Evidence 与 Gap 工单 |
| **确定性指标计算执行器** | 实审未在 `enterprise-data/` 发现通用受限 `formula_ast` 计算引擎 | **明确缺口** | **【新增】** 阶段 0 立项、阶段 4 交付 `OB-08` 受限 AST 确定性指标计算执行器（可对接 Data Gateway 或可插拔 L2 数据中台），严禁 LLM 心算 |

---

## 三、Enterprise Semantic Layer & Unified Knowledge Resource Architecture（核心专章）

本专章固化**企业统一语义层与知识资源统一架构**，作为 OpenBot、Knowledge SDK 与可选 L2 数据中台之间不可逾越的契约中枢。

### 3.1 统一企业语义层（三层解耦，消除写主冲突）

统一语义层覆盖 `Customer`、`Contact`、`Contract`、`SalesOrder`、`Opportunity`、`Product`、`Meeting`、`BusinessEvent` 等跨行业基元，但**严禁将不同系统的物理数据强行合并成一张宽表**，必须严格解耦为三层：

1. **Ontology Object Type / Property / RelationshipType（权威写主：Knowledge SDK）**：定义“什么是 `Customer`、有哪些标准属性、与 `Contract / SalesOrder / Meeting` 存在何种业务关系”，通过只读 `CatalogSeed` 下发 OpenBot；
2. **Semantic Runtime Binding / Physical Source Binding（权威写主：OpenBot）**：定义 `Customer` 在用友 T+（往来单位）、CRM（Account）、PostgreSQL 中的具体数据源、字段映射、脱敏分类、属性级源权威与冲突策略；
3. **Business Object Identity / Instance（运行时权威写主：OpenBot，SDK 只读消费引用）**：负责跨系统实体身份解析（如 ERP `partner_id` ↔ CRM `account_id` 的匹配置信度、源系统 ID、原始版本与绑定血缘），仅向 SDK 传递脱敏 `EnterpriseObjectReference`。

### 3.2 统一物化知识对象架构（三态模型 + Mode C 双落点）

将 OpenBot 现有 `EnterpriseKnowledgeProjectionSpec` 与 `knowledge-object-only` 正式升级为 **Enterprise Knowledge Object Projection Architecture**，明确区分三种资源演进形态（`Virtual → Materialized → Knowledge-derived`，按需流转、非强制全量物化）：

| 形态 | 定位与典型实例 | 存储与执行归属 | 权限与治理策略 |
|---|---|---|---|
| **Tier 1：Virtual Knowledge Resource** | ERP 实时订单/实时库存、CRM 商机、MES 实时工单 | SDK 仅存语义描述、关系与策略引用；实时查询由 OpenBot Data Gateway（Mode A/B）或 L2 按需执行 | 实时穿透源系统权限 + 行级谓词；执行后签发 `DataEvidenceAttestation` |
| **Tier 2：Materialized Knowledge Object（Mode C）** | 标准化客户档案、产品/存货主数据摘要、供应商综合档案、跨系统项目快照、网站会话采集快照 | **OpenBot 负责三模式物化生产（定时/事件/按需）与脱敏**；物化出口按 ACL 粒度分 **双落点** 接入 SDK（见下） | 严禁因物化绕过源系统权限；全量原始明细与高敏字段默认不复制进 SDK |
| **Tier 3：Knowledge-derived Asset** | 合同+订单生成的履约摘要、会议+CRM 生成的客户风险分析报告、生产质量复盘知识 | **Knowledge SDK IKC 生产并管理版本、原文/数据证据与发布状态机** | 默认落入 `candidate / pending_review`，严禁 AI 衍生内容直达权威发布态；继承上游最严 ACL 与撤权联动 |

#### Mode C 物化产物接入 Knowledge SDK 的“双落点协议”

在 `openbot-vp/src/gateway/enterprise-data/projection-materializer.ts` 通过 `decideKnowledgePublication()` 闸门后，经 `SdkProjectionSyncAdapter` 按以下两条受控通道接入（共享 `masking_receipt`、`policy_generation`、`freshness_ts`、`freshnessSlaMinutes`、`sarVerification`、`tombstone` 契约）：

1. **落点 A — 知识型物化快照（内容沉入 Knowledge SDK IKC）**：
   - **适用**：租户共享或部门/角色级可见、相对稳定、需参与全文/向量混合检索与文档图谱关联的结构化摘要（客户档案、往来单位、产品主数据、已审批单据摘要、合规网站快照）。
   - **机制**：OpenBot 推送脱敏载荷 + `KnowledgeProjectionManifest` + `source_policy_binding` 至 SDK IKC，生成受治理的 `KnowledgeAsset(asset_type="materialized_snapshot")`；当 OpenBot 触发 `deleteKnowledgeFeedItem`、`AccountBinding` 吊销或 `SeatActionGrant` 撤销时，立即推送 `tombstone=true` 使 SDK 侧快照与索引秒级失效。
2. **落点 B — 高敏/超宽表/强动态行隔离快照（内容留 OpenBot，指针入 SDK）**：
   - **适用**：超大交易明细（如万级销货单/库存流水）、含敏感财务/毛利明细或依赖强动态席位/行级过滤的物化结果。
   - **机制**：快照正文保留在 OpenBot `indexed-store.ts`，仅向 SDK `Enterprise Knowledge Resource Registry` 注册只读元数据指针（`resource_type="materialized_snapshot"` + `DataCapabilityRef(mode="C", query_kind="snapshot_read")` + 新鲜度/血缘）；Agent 经 SDK 统一发现后，通过 OpenBot `pageEnterpriseFeedPayload` / Data Gateway 实时校验 `SeatActionGrant` 与 `VisibilityPolicy` 分页取数，并签发 `DataEvidenceAttestation`。

### 3.3 统一企业知识资源目录（10 大冻结契约 + 多维新鲜度 + 用途隔离）

`Enterprise Knowledge Resource Registry` 成为文档（`Knowledge Asset`）、虚拟业务资源（`Virtual Resource`）、物化知识对象（`Materialized Object`）、知识衍生资产（`Knowledge-derived Asset`）、数据中台指标与 CogniWeave 记忆引用的**唯一统一发现目录**（**登记不等于复制正文，也不代表 SDK 拥有原始数据写权**）：

1. **10 大跨仓核心契约（Stage 0 冻结于 `contracts/enterprise-knowledge-formation-contract/v1/`）**：
   `EnterpriseKnowledgeResource`、`EnterpriseObjectReference`、`KnowledgeProjectionManifest`、`SemanticObjectType`、`SemanticRuntimeBinding`、`KnowledgeRelation`、`KnowledgeFreshnessDescriptor`、`EvidenceEnvelope`、`ResourceAccessContext`、`KnowledgeResourceDiscoveryRequest`。
2. **核心资源身份与安全不变式**：
   - 统一资源标识包含：`resource_id`、`tenant_id`、`resource_type`、`resource_origin`、`authority_owner`、`semantic_type_id`、`source_system_id`（逻辑 ID）、`source_object_id`、`source_record_id`、`source_version`、`projection_version`、`freshness_descriptor`、`access_policy_ref`（不透明句柄）、`evidence_ref`、`lifecycle_status`、`usage_purposes`；
   - **硬安全约束**：沿用 `FORBIDDEN_FIELDS` 拦截物理连接串/SQL/凭据；保持 `KnowledgeResource ≠ DataCapabilityRef` 解耦；`usage_purposes` 默认仅允许 `["agent_rag"]`，`model_training` 默认拒绝（`deny_by_default`），确保 RAG 授权绝不自动等同于私有模型训练授权。
3. **五类差异化新鲜度模型（拒绝单一 `updated_at`）**：
   - 制度/合同文档 → 生效期 + 版本号 + 废止状态；
   - 物化对象（Mode C）→ `generatedAt` + `freshnessSlaMinutes` + 源系统变更/撤权事件；
   - 实时事务对象（Mode A/B）→ 业务状态 + 实时查询强制标志；
   - 企业指标 → 统计期间 + 口径/计算版本；
   - 会议/协作决策 → 责任人确认与发布状态。

### 3.4 跨来源统一知识图谱与统一 Agent 访问入口

* **跨来源关系模型**：支持 `Customer(ERP/CRM) — HAS_CONTRACT — Contract(SDK PDF)`、`Customer — PLACED — SalesOrder(ERP)`、`SalesOrder — GOVERNED_BY — Policy(SDK)`、`Meeting(SDK) — GENERATED — Decision — AFFECTS — SalesOrder`。每条边必须携带 `source_system`、`evidence_ref`、`valid_window`、`trust_tier`（6 级可信度）与权限策略。
* **节点 + 边双重鉴权与零侧信道**：图谱遍历与资源发现必须同时对节点与边执行 `User ∩ Agent ∩ Tenant ∩ Space ∩ Asset ∩ SourceSystemPolicy` 过滤，严禁通过未授权边数量或节点占位符泄露隐藏资产的存在性。
* **统一访问入口（`Enterprise Knowledge Access & Intelligence Interface`）**：Agent 只需提交业务意图（如“分析 ABC 客户今年合作情况及回款风险”），统一语义发现与查询规划自动路由至不同底层引擎（文档走混合检索、图谱走关系遍历、落点 B/实时数据走 OpenBot 受控查询、指标走确定性计算），最终收敛为同一套双权威 `Joint Evidence` 输出。

---

## 四、核心架构决策与硬性工程边界（汇总）

### 4.1 四大战略张力的工程级裁决

1. **“AI 自动建蓝图/提取知识” vs “企业零幻觉权威治理”**
   - 严格实行 **三阶段独立状态机**（`Intake` ≠ `Production` ≠ `Publication`）+ **六级事实可信度阶梯**（`Source Fact` / `Extracted Fact` / `Inferred Fact` / `Validated Fact` / `Expert Confirmed Fact` / `Disputed Fact`）。
   - 会议/聊天/邮件/多模态/AI 提取与推断产物默认进入 `candidate / pending_review`，**代码级禁止单步直达权威生效态**；高风险或强合规资产遵循 `whole_document_atomic_publication`（整体原子发布，禁止半成品对外可见）。
2. **“Knowledge Gap 发现运营闭环” vs “零存在性侧信道安全红线”**
   - 普通 `agent / end_user` 视图**彻底删除** `redacted_unauthorized_count` 与派生 `redaction_code`，对“无匹配”与“全无权限”返回字节级一致的空响应；
   - `KnowledgeGapEvent` 仅在服务端基于可信治理上下文异步归类，**仅路由给具备对应域治理权限的管理员/专家**，绝不在普通 Agent 响应中泄露“真缺失 vs 无权限”的差异。
3. **“重型多模态异步生产（OCR/CAD/音视频）” vs “SDK Core 零依赖轻量化”**
   - 严格区分 **控制面/状态机（SDK Core + 侧库，零强制第三方依赖）** 与 **重型解析执行面（Pluggable Multimodal Adapters / 独立 Worker，通过 `slot:/deleg:/svc:` 契约注入）**；
   - 严禁将 OpenBot 的 Agent Session Queue 混作知识生产队列，SDK 侧库提供独立的持久化 Job Queue（`Idempotency + Checkpoint + Retry + DLQ + Outbox`）。
4. **“Schema v6 / `/v2/spaces` 生产冻结” vs “六层知识结构演进”**
   - 全部新建表（语义、IKC 持久化作业、资源注册、知识关联、Domain Pack、Gap 事件）全部落入独立 **`KnowledgeSidecarStore`（SQLite 独立侧库 / PostgreSQL 独立 Schema `ks_semantic`）**，通过 `CoreReference` + Core `OutboxDispatcher` 撤权消费 + 读时实时穿透 Core ACL + 周期 `ReferenceReconciliation` 保证强安全与最终一致（详见 `ADR-SEM-001`）。

### 4.2 权威写主矩阵（终版冻结）

| 领域 | 唯一权威写主 | 对端访问与协作模式 |
|---|---|---|
| `KnowledgeCore`（Space/KB/Document/Version/Chunk/Core ACL） | **Knowledge SDK** | OpenBot 只读/签发 API 调用 |
| `IKC Jobs / KnowledgeAsset / AssetVersion / SourceRecord / Dedup` | **Knowledge SDK** | OpenBot 提交文档/Mode C 落点 A Intake、订阅状态事件 |
| `StructuredKnowledge` / `Knowledge-derived Asset`（Tier 3 摘要/决策/报告） | **Knowledge SDK** | OpenBot 在 Operations UI 展示并提交人工审核决策，严禁自动转权威态 |
| `Ontology`（ObjectType/Property/RelationshipType）/`Terminology`/`StandardMapping` | **Knowledge SDK** | OpenBot 通过只读 `CatalogSeed` 消费，企业数据平台协作提供数据标准 |
| `BusinessMetricDefinition`（受限 `formula_ast`）/`BusinessRuleDefinition` | **Knowledge SDK** | OpenBot 或 L2 数据中台获取 `approved` 定义并执行计算 |
| `Declarative Domain Knowledge Pack`（`manifest.json` + 5 类 Pack） | **Knowledge SDK** | OpenBot 读取 `SkillDescriptor` 并在自身 Skill Runtime 执行 |
| `Enterprise Knowledge Resource Registry` / `KnowledgeGraph` / `Freshness Model` | **Knowledge SDK** | OpenBot 注册虚拟/物化资源并消费统一零侧信道发现；L2 可协作登记指标目录 |
| `EnterpriseDataConnector` / `CredentialVault` / `OAuth` / `SAR Bridge` / `DataGateway` | **OpenBot** | SDK 仅登记脱敏 `DataCapabilityRef(mode A/B/C)`，拒收物理凭证与连接串 |
| `EnterpriseDataMaterialization`（`ProjectionSpec` / 3 模式调度 / 脱敏 / `SupplyFreshness`） | **OpenBot** | 发布通过后经 `SdkProjectionSyncAdapter` 按 Mode C 双落点同步至 SDK，撤权推送 `tombstone` |
| `SemanticObjectRuntimeBinding`（物理表/用友字段映射/属性级源权威） | **OpenBot** | 关联 SDK 只读 `OntologyObjectType`，不持有标准本体写权 |
| `ObjectIdentity` / `ObjectSourceIdentity` / `ObjectInstance` / 跨系统身份解析 | **OpenBot**（有 L2 时与 MDM 协作） | 仅向 SDK 传递脱敏 `EnterpriseObjectReference` |
| `DataExecution` / `DeterministicMetricCalculation` / `Approval & Workflow` | **OpenBot**（或可插拔 L2） | 向 SDK 回传签名 `DataEvidenceAttestation` 与受控计算引用 |
| `Joint Evidence Verification` | **双权威共治** | 文档/版本/公式由 SDK 验真；实时数据/物化撤权/脱敏由 OpenBot 验真 |
| `Agent Cognitive Memory` | **CogniWeave** | 经受控 `Memory-to-Knowledge Promotion` 进入 SDK IKC 候选池 |
| `Enterprise AI Dataset Factory`（私有模型训练数据集准备与用途治理） | **独立数据治理链路（阶段 5+）** | 仅可拉取显式标记 `usage_purposes` 含 `model_training` 的已脱敏资产，默认全拒绝 |

### 4.3 五维版本映射治理策略

废除“把所有文件版本号机械改成同一个数字”的做法，统一在 `README.md` 与 CI 漂移检查脚本中维护五维映射表：
1. **Python 包发布版本**（`pyproject.toml` / `__version__`）：当前 `1.2.0`（SemVer）；
2. **核心 HTTP 协议版本**：`v1` / `v2`（`v2` 冻结 20 路由，契约稳定前不新增 `/v2/semantic/*`，不挂载 `/v3/*`）；
3. **跨仓共享契约包版本**：`contracts/v21-reuse-v1`（历史冻结）+ 新增 `contracts/enterprise-knowledge-formation-contract/v1`（SHA-256 Manifest 双仓互锁）；
4. **存储 Schema 版本**：Core `v6` 冻结（`v7` 非生产未授权 `SCHEMA_V7_PROD_MIGRATION_AUTHORIZED=False`）；Sidecar 独立维护 `sidecar_schema_version`；
5. **UI / 文档基线版本**：Workbench `v1.1`、文档顶部显式引用兼容矩阵，由 CI 自动校验同步。

---

## 五、Knowledge SDK 目标模块结构与逻辑服务契约

### 5.1 推荐代码落点（不侵入 Core，不破坏 `verify_frozen`）

```text
contracts/
└── enterprise-knowledge-formation-contract/     # [新增] 双仓共享冻结契约包 (v1)
    ├── schemas/                                 # Intake/IKC, Semantic, Resource, Evidence, Gap, Trace
    ├── python_dto/                              # 标准库 dataclass DTO
    ├── ts_dto/                                  # 供 openbot-vp pin 的 TypeScript DTO
    ├── golden_vectors/                          # 脱敏合成正/负向向量（syn_*）
    ├── validate.py                              # SHA-256 Manifest + 双仓一致性校验
    └── manifest.json

src/knowledge_sdk/
├── ikc/                                         # [新增] 异步知识生产与发布（KS-01/02/03）
│   ├── jobs.py                                  # IntakeJob / KnowledgeProductionJob / Checkpoint / Retry / DLQ
│   ├── pipelines.py                             # 文档 / 协作 / 结构化 / 多模态 4 类路由编排
│   ├── adapters.py                              # 可插拔 Multimodal/OCR/CAD/ASR 槽位协议（零强依赖）
│   ├── identity.py                              # 6 类去重（Binary/Content/Structural/Near/Version/Semantic）+ SourceRecord
│   ├── publication.py                           # 独立发布状态机（unpublished/partial/pending_review/published/restricted/withdrawn）
│   └── structured_extracts.py                   # 条款/事实/决策候选/行动项 + 原生结构锚点
├── semantics/                                   # [新增] 企业语义、资源发现与治理演进（KS-04～10）
│   ├── foundation.py                            # 通用跨行业语义基元（不硬编码行业对象）
│   ├── ontology.py                              # ObjectType / Property / RelationshipType + 兼容检查 + CatalogSeed 只读导出
│   ├── terminology.py                           # 标准术语 + 结构化许可 + 六态 SemanticMapping
│   ├── metrics_rules.py                         # 受限类型化 formula_ast + 币种/期间/空值/舍入契约
│   ├── relationships.py                         # KnowledgeGraph & Association（6 级可信度 + 有效时间窗）
│   ├── resources.py                             # 14 类 Resource Registry + 新鲜度 7 字段 + 零侧信道双视图 Discovery
│   ├── domain_packs.py                          # 声明式 manifest.json + 5 类 Pack + 依赖锁 + 引用防删保护
│   ├── impact.py                                # SemanticImpactAnalyzer（复用 ImpactRadar 范式）
│   ├── evaluation.py                            # SemanticQualityEvaluator（6 套离线/CI 质量评测）
│   └── gaps.py                                  # KnowledgeGap Discovery 与治理工单聚合（严防侧信道）
├── contracts/
│   └── evidence.py                              # [新增] 8 类统一 EvidenceEnvelope + 双权威验真 + 敏感计算值保护
├── storage/
│   ├── sidecar_protocol.py                      # [新增] 统一侧库抽象协议
│   ├── sidecar_sqlite.py                        # [新增] 独立 SQLite 侧库（python3 -S 零依赖）
│   ├── sidecar_postgres.py                      # [新增] 独立 Postgres ks_semantic Schema（强制 RLS）
│   └── sidecar_sync.py                          # [新增] Core Outbox 撤权处理器 + SemanticOutbox + ReferenceReconciliation
└── mcp/
    └── tools.py                                 # [后期增强] 仅在领域契约稳定后作为薄适配层挂载
```

### 5.2 契约先行：内部领域服务稳定接口（先于 HTTP 路径定型）

在阶段 0～4，所有跨仓协作优先基于以下 **12 个稳定领域服务接口**（通过 `LocalKnowledgeClient` 与受控非生产联调通道验证），待 Customer 360 验证成熟后再经架构评审正式决定 HTTP 命名空间与挂载策略：

| 分组 | 逻辑服务接口 | 核心契约约束 |
|---|---|---|
| **IKC 生产** | `submit_intake` / `get_production_status` / `publish_asset` | 强幂等、异步持久化队列；支持文档与 Mode C 落点 A 物化快照；Tier 3 衍生资产默认 `pending_review` |
| **资源注册** | `register_knowledge_resource` / `propagate_resource_revocation` | 统一登记虚拟/物化/文档/指标资源；强制校验 `FORBIDDEN_FIELDS` 与 `usage_purposes`；`tombstone=true` 秒级失效 |
| **语义与术语** | `resolve_business_semantics` / `lookup_terminology` | 只读解析标准对象/关系/术语，导出只读 `CatalogSeed` 供 OpenBot 绑定物理源 |
| **指标与规则** | `resolve_metrics_and_rules` | 默认仅返回 `approved` 状态的受限 `formula_ast` 与完整口径契约（执行归 OpenBot / L2） |
| **关联与发现** | `query_knowledge_associations` / `discover_knowledge_resources` | 节点 + 边双重穿透 `User ∩ Agent ∩ Tenant ∩ Space ∩ SourcePolicy` 与五类新鲜度；普通视图**零存在性侧信道** |
| **联合取证** | `seal_joint_evidence` / `verify_joint_evidence` | 双权威协同验真（SDK 验文档/公式 + OpenBot 验实时数据与物化撤权），敏感计算值默认脱敏引用 |
| **运营与治理** | `record_knowledge_gap` / `analyze_semantic_impact` | 缺口仅向域治理管理员可见；语义变更强制输出下游影响清单 |

---

## 六、六阶段门禁式实施路线（阶段 0 ～ 阶段 5）

采用**按阶段独立评审、独立签收的门禁制**（不承诺跨 6 阶段的一揽子大版本工期），每一阶段以“可演示的垂直闭环增量 + 强制安全/兼容性门禁”为交付单位。

### 阶段 0：架构基线、ADR 审批与 10 大共享契约冻结（必须先行）
- **OpenBot 侧**：锁定 `openbot-vp@e3974e0b`；冻结 `semantic-object-store.ts`（Ontology vs RuntimeBinding）拆分方案；正式立项 `OB-08` 受限 AST 确定性指标计算执行器；书面确认废除 `canReadViaRobotBinding` 绕权路径并明确 `capability-agent-invoke-runtime.ts`（EDGSC 红线 5）的 Mode A/B 审批例外路径。
- **Knowledge SDK 侧**：锁定 `knowledge-sdk@f8c41088`；发布五维版本映射策略与 CI 漂移校验；完成三份核心 ADR 终审签字（`ADR-SEM-001`、`ADR-IKC-002`、`ADR-EVID-003`）。
- **双方联合（INT-01～05）**：建设并冻结 `contracts/enterprise-knowledge-formation-contract/v1`——覆盖第三章定义的 **10 大统一资源与语义契约**（含 `usage_purposes` 训练隔离位、`FORBIDDEN_FIELDS` 校验、JSON Schema、Py/TS DTO、Golden Vectors 与 `validate.py`）。
- **Exit Gate（强制通过方可进入阶段 1）**：
  1. 三份 ADR 与《Master Plan V3.1》经架构与安全评审正式签字；
  2. `contracts/v21-reuse-v1/validate.py`（51/51）与 `validate_m1_manifest.py`（28 资产）保持全绿；
  3. 新契约包在双仓独立校验 SHA-256 Manifest 100% 一致；
  4. Core Schema 冻结于 v6，`SCHEMA_V7_PROD_MIGRATION_AUTHORIZED == False`。

### 阶段 1：最小企业知识建设闭环（Thin Vertical Slice）
- **OpenBot 侧**：交付 `OB-01`（Enterprise Knowledge Builder 初始化向导初版）、`OB-03`（Knowledge Intake Workspace 上传/批量导入与异步状态展示）、`OB-06`（基础生产进度与发布审核界面），完成 `canReadViaRobotBinding` 安全清理。
- **Knowledge SDK 侧**：交付 `sidecar_sqlite.py` + `sidecar_postgres.py` + `sidecar_sync.py`（落地 `ADR-SEM-001`）、`KS-01`（IKC 持久异步队列/Checkpoint/Retry/DLQ/Publication 状态机）、`KS-02`（文档+表格解析与原生锚点 Adapter 槽位）、`KS-03`（6 类去重与 `SourceRecord`）、`KS-08`（基础 `Enterprise Knowledge Resource Registry`）、`KS-09`（文档 Evidence）。
- **Exit Gate（闭环验收）**：
  1. 企业初始化空间 → 上传脱敏制度/合同/表格文档 → 实时查看异步生产阶段（非上传即完成）→ 人工确认发布 → Agent 在授权范围内检索消费并输出带页码锚点的 `kb://` Evidence；
  2. `python3 -S` 零强制依赖与 SQLite/PostgreSQL（含 RLS）双引擎一致性测试全绿；
  3. Core 文档撤权/归档后，读路径实时 Fail-Closed 且 Outbox/对账器 100% 收敛。

### 阶段 2：企业数据能力中心接入、物化双落点与统一资源目录（核心融合阶段）
- **OpenBot 侧**：
  - 复用现有 102 文件企业数据能力中心作为 Connect Center（`OB-02`）与三模式物化引擎（`OB-04`），**严禁重建连接器**；
  - 交付 **`SdkProjectionSyncAdapter`**：在 `projection-materializer.ts` 通过 `decideKnowledgePublication()` 后，按 **Mode C 双落点协议** 同步物化对象至 SDK（落点 A 推送脱敏摘要入 IKC，落点 B 注册只读指针入 Resource Registry），并在 `deleteKnowledgeFeedItem` / `AccountBinding` 吊销 / `SeatActionGrant` 撤销时秒级推送 `tombstone`；
  - 交付 `OB-05`（拆分 `semantic-object-store.ts`，OpenBot 专注 `SemanticObjectRuntimeBinding` 与 `ObjectIdentity` 跨系统身份解析）；
  - 交付 **`DataEvidenceAttestation` 签发与在线验真端点**，并开始退场 `src/gateway/knowledge/enterprise-data-query.ts` 的 15 词硬编码匹配。
- **Knowledge SDK 侧**：
  - 交付 `KS-04`（Semantic Foundation + Ontology 版本兼容 + `export_openbot_catalog_seed` 只读导出）、`KS-06`（Terminology + 结构化许可 + 六态 `SemanticMapping`）；
  - 交付完整 **`Enterprise Knowledge Resource Registry`**（统一登记文档、虚拟资源、Mode C 落点 A/B 物化对象及五类差异化新鲜度模型）；
  - 交付 `KS-07`（基础业务对象 ↔ 文档 `KnowledgeAssociation`）、`KS-09`（`EvidenceEnvelope` 双权威封包与重验 + 敏感值保护）。
- **Exit Gate**：
  1. 复用 OpenBot 现有 **用友 T+ / PostgreSQL（脱敏/合成测试源）** 跑通至少 1 条真实 `ProjectionSpec`（Mode C 落点 A 与落点 B 各 ≥ 1 条）贯通 SDK 统一资源目录与混合检索，彻底替代硬编码词表；
  2. 成功建立 `Customer / Contract / SalesOrder` 与合同/制度文档的双向关联；
  3. 模拟数据源撤权、`AccountBinding` 吊销、`SeatActionGrant` 撤销、`policy_generation` 过期、`tombstone=true` 时，SDK 发现与双权威 Evidence 消费 **100% Fail-Closed**；`FORBIDDEN_FIELDS` 100% 拦截物理连接串。

### 阶段 3：跨来源统一知识图谱、协作知识与 Tier 3 衍生资产治理
- **OpenBot 侧**：交付协作系统连接器（企业微信/钉钉/飞书/邮件/会议转写）与 Agent 成果归档入口（强制归属权校验，归属不明禁入公共空间）、`OB-06` 决策/行动项与 Tier 3 `Knowledge-derived Asset` 人工审核确认流。
- **Knowledge SDK 侧**：
  - 交付完整跨来源 **`KnowledgeGraph`**（支持 `Customer — HAS_CONTRACT — Contract — SalesOrder — Meeting — Decision` 多跳关联，强制**节点 + 边双重鉴权零侧信道**与 6 级可信度）；
  - 交付 `KS-02` 聊天/会议/图片/工程图（CAD 原生图层元数据优先）多模态 Adapter 槽位；
  - 交付 **Tier 3 `Knowledge-derived Asset` 候选发布流**与 CogniWeave 受控 `Memory-to-Knowledge Promotion`（继承上游最严 ACL 与撤权联动）。
- **Exit Gate**：
  1. `Customer — Contract(PDF) — SalesOrder(ERP) — Meeting` 跨来源关系可统一查询并携带源系统/文档双证据；
  2. 未经责任人确认的聊天/会议/AI 衍生报告与推断关系，**0 条**自动发布为权威知识或覆盖源系统事实；
  3. 图谱边级权限与零侧信道注入测试 **0 泄漏**；个人 Agent 成果归属不明时严格阻断进入公共空间。

### 阶段 4：统一语义查询规划、确定性指标与 Customer 360 端到端验收
- **OpenBot 侧**：
  - `agent-data-planner.ts` 全面升级为 **`UnifiedBusinessContextPlanner`**（直接消费 SDK 统一语义解析、资源发现与知识图谱，彻底下线 `enterprise-data-query.ts` 并将 `enterprise-feed-adapter.ts` 收敛为纯同步/分页组件）；
  - 交付 `OB-07`（Agent Knowledge Profile + 全链路 Trace）、`OB-08`（受限 `formula_ast` 确定性指标计算执行器）；
  - 在通过独立安全评审后，针对显式审批放行的只读高时效 `DataCapability` 开放受控 **Mode A/B 实时虚拟查询桥接**（严守 `controlled-data-bridge-guard`）。
- **Knowledge SDK 侧**：交付 `KS-06/07` 完整 `metrics_rules.py`（受限 `formula_ast` 与完整口径契约）、`KS-08` 完整零侧信道双视图 `Resource Discovery`、`KS-10`（`SemanticImpactAnalyzer`）。
- **架构评审决策点**：在本阶段验证 12 个内部领域服务稳定后，**评审并正式裁决外部 HTTP API 命名空间与薄 MCP 工具适配层挂载方案**。
- **Exit Gate**：全面通过第七章 Customer 360 端到端量化与安全硬门禁验收。

### 阶段 5：全域知识运营、Domain Pack、可插拔 L2 协作与训练用途治理
- **OpenBot 侧**：交付完整 `OB-06` Enterprise Knowledge Operations（质量看板、五类新鲜度过期治理、映射冲突、Knowledge Gap 责任人待办工单）、AOR 执行优化反馈闭环、行业 Skill Descriptor 调度适配，以及面向大型企业既有 **L2 数据中台/数仓** 的标准只读连接器与指标执行适配。
- **Knowledge SDK 侧**：交付 `KS-05` 声明式 `Domain Knowledge Pack Registry`（`manifest.json`、5 类 Pack、依赖锁、安装/升级/回滚、引用防删保护；优先交付 `Core Semantic Pack` + `Customer 360 Pack`，再渐进交付 `Healthcare Foundation` / `Life Sciences` / `Hospital Clinical`）、`KS-10` 完整 `SemanticQualityEvaluator`（6 套评测）与 `KnowledgeGap` 闭环聚合；向独立后置的 `Enterprise AI Dataset Factory` 提供严格受 `usage_purposes` 门控的知识数据导出契约。
- **Exit Gate**：
  1. Pack 全生命周期零任意代码执行，被引用语义定义禁止硬删，升级前强制通过影响分析；
  2. 平台持续发现过期知识、版本冲突、指标缺失与资源缺口并生成域授权治理任务（普通 Agent 响应零侧信道泄漏）；
  3. 未显式授予 `model_training` 用途权限的知识资产在训练导出接口拦截率 **= 100%**。

---

## 七、Customer 360 综合验收标准与五层分级测试体系

### 7.1 Customer 360 场景覆盖（12 对象 + 10 关系 + 7 类问答）
- **信息源**：CRM（客户/联系人/商机）、ERP/用友 T+（往来单位/订单/销货单/发票/回款）、OA（合同审批）、文档库（合同/报价/方案/制度）、会议记录（需求/决策）、数据中台/确定性计算指标、Agent 历史分析报告。
- **验证任务**：客户合作状态、未履约订单、未回款发票、合同关键限制条款、近期会议未解决事项、需客户经理跟进风险项、以及**每项结论的精确来源系统/文档版本/物化血缘/指标口径追溯**。

### 7.2 量化验收矩阵（可执行、有边界、双硬门禁）

| 验收维度 | 可执行判定标准 | 级别 |
|---|---|---|
| **权限安全** | 跨租户、越权字段/行、文档撤权、数据源/`AccountBinding`/`SeatActionGrant` 撤权、物化绕权、归属不明成果入公共库等场景，**未授权访问或越权写入成功数 = 0** | **硬门禁（一票否决）** |
| **侧信道安全** | 普通 Agent / End User 视图下（含资源发现、**知识图谱节点与边遍历**、Knowledge Gap 触发场景），**未授权资源存在性/数量泄漏次数 = 0** | **硬门禁（一票否决）** |
| **可信度与用途边界** | ① 聊天/会议/AI 衍生资产/候选映射未经确认自动转 `approved / published` **= 0**；② 未授 `model_training` 用途资产流出至训练通道 **= 0** | **硬门禁（一票否决）** |
| **对象身份解析** | 固定合成/脱敏标注集上达标 Precision、Recall，且**高风险实体自动误合并率 = 0** | 阶段 4 签收标准 |
| **属性与源权威映射** | 覆盖全部声明属性与多源冲突用例，验证属性级权威源选择准确率与冲突显式上报率 | 阶段 4 签收标准 |
| **知识关联与资源发现** | 人工标注 Golden 集验证关联 Precision / Recall、授权资源召回率（覆盖文档 + Mode C 物化 + 虚拟资源）及五类过期/归档资源剔除率 | 阶段 4 签收标准 |
| **指标计算正确性** | 对**固定 Golden Dataset + 双方书面签字指标口径（币种/汇率/期间/冲销/空值/舍入容差）**逐项比对，由确定性计算器产出且落在规定容差内 | 阶段 4 签收标准 |
| **联合 Evidence 完整性** | 关键结论 100% 追溯至 OpenBot `DataEvidenceAttestation`、SDK `kb://` 原文锚点与已审批 `metric_version`；敏感计算值无未授权明文落盘 | 阶段 4 签收标准 |
| **撤权与运行稳定性** | 撤权后新请求、物化快照与派生缓存立即 Fail-Closed；验证超时、重试、DLQ、侧库宕机、单边失败与对账恢复能力 | 阶段 1～4 持续签收 |

### 7.3 五层分级测试体系（兼顾工程效率与数据合规）
1. **L1 单元测试（允许 Mock）**：状态机、去重、受限 `formula_ast`、`FORBIDDEN_FIELDS`、零侧信道（含图谱边级）、用途授权位校验；SDK 核心与 SQLite 侧库强制通过 `python3 -S`。
2. **L2 跨仓契约测试（Golden Vectors）**：双仓共用脱敏合成向量校验 10 大契约 Schema、HMAC 签名、错误码与 DTO 字节级一致。
3. **L3 安全与故障注入测试**：模拟双库单边失败、Outbox 重放、DLQ、撤权竞争、`AccountBinding` 吊销、`tombstone=true`、`policy_generation` 回退、并发与超时 Fail-Closed。
4. **L4 真实服务集成测试**：启动真实 `knowledge-sdk`（SQLite + PostgreSQL 双后端）与真实 `openbot-vp` 进程进行 loopback 联调（含真实 `ProjectionSpec` 同步与撤权）。
5. **L5 端到端业务验收**：通过真实 Connector 与 Data Gateway 接入**脱敏、合成或经正式书面授权的测试数据集**验收 Customer 360，**严禁在研发/测试环境直接接入未脱敏的生产敏感数据**。

---

## 八、阶段 0 立即启动清单（Day-1 可执行动作）

待第三方评审团队对本《Master Plan V3.1》及三份配套 ADR（`ADR-SEM-001`、`ADR-IKC-002`、`ADR-EVID-003`）签字确认后，双团队按以下清单并行启动阶段 0：

1. **双仓基线锁死**：共同签发 `stage0-baseline-pin.json`，正式锁定 `knowledge-sdk@f8c41088` 与 `openbot-vp@e3974e0b` 及现有冻结路由/契约校验快照。
2. **10 大共享契约建库**：在 `knowledge-sdk/contracts/enterprise-knowledge-formation-contract/v1/` 生成首批冻结契约（`EnterpriseKnowledgeResource`、`EnterpriseObjectReference`、`KnowledgeProjectionManifest`、`SemanticObjectType`、`SemanticRuntimeBinding`、`KnowledgeRelation`、`KnowledgeFreshnessDescriptor`、`EvidenceEnvelope`、`ResourceAccessContext`、`KnowledgeResourceDiscoveryRequest`）与 Golden Vectors，并同步 pin 至 `openbot-vp`。
3. **OpenBot 专项启动**：启动 `semantic-object-store.ts` 写主拆分设计、`SdkProjectionSyncAdapter` 接口评审、`canReadViaRobotBinding` 安全清理、`OB-08` 受限 AST 计算执行器立项，以及 EDGSC 红线 5 下受控 Mode A/B 审批例外预审。
4. **版本治理脚本上线**：在 `knowledge-sdk` 补齐五维版本兼容映射表与 CI 校验守卫，确保全周期零破坏 Core v6 冻结基线与 `v21-reuse-v1`（51/51）。
