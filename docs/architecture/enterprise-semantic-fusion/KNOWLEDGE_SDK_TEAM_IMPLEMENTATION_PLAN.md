# Knowledge SDK 团队专项实施与跨仓联调方案（执行任务书）

**文档编号：** `KS-EKF-IMPL-PLAN-V3.1`  
**适用对象：** Knowledge SDK 研发与架构团队（`flykingvip-cloud/knowledge-sdk`）  
**协同主文档：** `EKB-EKF-MASTER-PLAN-V3.1`、`OPENBOT_TEAM_IMPLEMENTATION_PLAN.md`  
**配套 ADR：** `ADR-SEM-001`、`ADR-IKC-002`（Rev 1.1）、`ADR-EVID-003`（Rev 1.1）  
**双仓基线锁：** `knowledge-sdk@main (f8c41088afc0bcba7a31a302cd1ae7eb68a9526f)` ↔ `openbot-vp@main (e3974e0ba6f820b1a58f2591381cc8c6b614e09d)`  
**文档定位：** 本文档为 Knowledge SDK 端独立可执行任务书，明确冻结底线、独立侧库存储设计、10 大跨仓共享契约、6 大核心模块落地落点、分阶段交付与 OpenBot 联调验收门禁。

---

## 一、定位升级与不可逾越的工程红线

### 1.1 产品定位升级
Knowledge SDK 正式定位于 **Enterprise Knowledge Infrastructure（L3 · 统一企业知识、语义、跨来源图谱、资源目录与联合证据基础设施）**——既管理文档/会议/经验等非结构化知识，也通过统一语义层与资源目录纳入来自 OpenBot 的**虚拟业务资源（Tier 1）**与**受控物化知识对象（Tier 2 · Mode C）**，并主导**知识衍生资产（Tier 3）**的生产与发布治理。

### 1.2 四条绝对不可破坏的工程底线
1. **生产基线 100% 冻结保护**：
   - Core 数据库 Schema 冻结在 **v6**，`migration_v7.py` 中 `SCHEMA_V7_PROD_MIGRATION_AUTHORIZED = False`，**禁止任何未经书面授权的 Core DDL 变更**；
   - `server/v2.py` 冻结的 **20 条 `/v2/spaces` 路由**保持 100% 兼容，`/v3/*` 草案严禁挂载，阶段 0～4 不提前冻结外部 `/v2/semantic/*` 路由；
   - 既有冻结验证器 `contracts/v21-reuse-v1/validate.py`（51/51 向量）与 `docs/architecture/knowledge-sdk-alignment/validate_m1_manifest.py`（28 资产）每阶段必须保持全绿。
2. **零强制第三方依赖（Core 与 SQLite 侧库）**：
   - `pyproject.toml` 核心保持 `dependencies = []`，所有 Core、IKC 状态机、语义模型、契约校验与 SQLite 侧库测试必须通过 **`python3 -S` 隔离运行**；
   - PostgreSQL 适配继续沿用可选依赖 `[postgres]`（`psycopg`）；重型多模态解析（OCR/VLM/ASR/CAD）只能通过插拔 Adapter 槽位或外部 Worker 注入。
3. **独立侧库强制隔离（遵循 `ADR-SEM-001`）**：
   - 全部新增持久化表落入 **`KnowledgeSidecarStore`**（SQLite 独立侧库文件 + PostgreSQL 独立 Schema `ks_semantic` 强制 `ENABLE/FORCE ROW LEVEL SECURITY`）；
   - 通过 `CoreReference`（只引不拷）+ 读时实时穿透 Core `evaluate_policy` + 复用 Core `OutboxDispatcher` 消费撤权事件 + 周期 `ReferenceReconciliation` 保证零越权与最终一致。
4. **严禁越界（保持轻量化基础设施边界）**：
   - 不开发 ERP/CRM/DB 连接器、不存储企业业务库凭据或连接串、不直连企业业务库执行 SQL、不建设数据湖仓/ETL/CDC、不建设业务对象实例库、不建设 Agent/Workflow Runtime、不直接建设私有模型训练平台；
   - 不在缺乏 OpenBot/源系统权威校验的情况下单方面宣称外部实时数据或物化快照仍然有效。

---

## 二、复用基线与新增代码结构落点

### 2.1 必须复用的既有资产（严禁重造）
- **Core 与权限**：`client/base.py`、`storage/{sqlite_store,postgres_store}.py`、`permissions/{engine,policy,redaction}.py`、`retrieval/{hybrid,excerpt,answers}.py`；
- **事件、影响与审批**：`events/outbox.py`（`OutboxDispatcher`）、`impact/radar.py`（`ImpactRadar` 范式）、`governance/{workflow,issues}.py`（`review_decisions`、`evidence_issues`）；
- **作业与契约雏形**：`contracts/{ingestion_jobs,idempotency,anchors,uri,packs}.py`、`sandbox/v21_reuse_v1/{ikc,resources,retrieval_plan,semantic_reference}.py`（注意：**必须废止原型中的 `redacted_unauthorized_count` 侧信道缺陷**）、`connectors/cogniweave_precipitation.py`。

### 2.2 推荐新增模块目录结构（零侵入 Core）

```text
contracts/
└── enterprise-knowledge-formation-contract/v1/   # [Stage 0] 10 大跨仓冻结契约包
    ├── schemas/                                  # 10 份 JSON Schema + 错误码 + Trace
    ├── python_dto/                               # 纯 stdlib dataclass DTO
    ├── ts_dto/                                   # 供 openbot-vp 原样 pin 的 TypeScript DTO
    ├── golden_vectors/                           # 合成脱敏正/负向向量（syn_*，含侧信道与撤权向量）
    ├── validate.py                               # SHA-256 Manifest 与双仓一致性校验器
    └── manifest.json

src/knowledge_sdk/
├── storage/
│   ├── sidecar_protocol.py                       # [Stage 1] Sidecar 统一存储协议
│   ├── sidecar_sqlite.py                         # [Stage 1] 独立 SQLite 侧库（WAL/FK/RLock/python3 -S）
│   ├── sidecar_postgres.py                       # [Stage 1] 独立 PG Schema ks_semantic（强制 FORCE RLS）
│   └── sidecar_sync.py                           # [Stage 1] SemanticRevocationHandler + SemanticOutbox + ReferenceReconciliation
├── ikc/                                          # [Stage 1~3] 异步知识生产与发布闸门（ADR-IKC-002）
│   ├── jobs.py                                   # IntakeJob / KnowledgeProductionJob / Checkpoint / Retry / DLQ
│   ├── pipelines.py                              # document / collaboration / structured_data(Mode C 落点 A) / multimodal
│   ├── adapters.py                               # 可插拔 OCR / Table / Collaboration / CAD 槽位协议（零强依赖）
│   ├── identity.py                               # 6 类去重（不合并不同 ACL/所有权）+ SourceRecord
│   ├── publication.py                            # 独立发布状态机 + whole_document_atomic_publication + Tier 3 候选闸门
│   └── structured_extracts.py                    # 条款/事实/决策候选/行动项 + 原生结构锚点
├── semantics/                                    # [Stage 2~5] 统一企业语义层、资源目录、图谱与运营
│   ├── foundation.py                             # 通用跨行业语义基元
│   ├── ontology.py                               # ObjectType/Property/RelationshipType + 版本兼容 + export_openbot_catalog_seed()
│   ├── terminology.py                            # 标准术语 + 结构化许可 + 六态 SemanticMapping
│   ├── resources.py                              # Enterprise Knowledge Resource Registry + 五类新鲜度 + 零侧信道双视图 Discovery
│   ├── relationships.py                          # 跨来源 KnowledgeGraph（节点+边双重鉴权零侧信道 + 6 级可信度 + 有效时间窗）
│   ├── metrics_rules.py                          # 受限类型化 formula_ast + 完整口径契约（只存已审批定义，不执行）
│   ├── domain_packs.py                           # 声明式 manifest.json + 5 类 Pack + 依赖锁 + 引用防删保护
│   ├── impact.py                                 # SemanticImpactAnalyzer（复用 ImpactRadar 范式）
│   ├── evaluation.py                             # SemanticQualityEvaluator（6 套离线/CI 评测）
│   └── gaps.py                                   # KnowledgeGap 服务端安全聚合（仅对域治理管理员可见）
├── contracts/
│   └── evidence.py                               # [Stage 2] 8 类统一 EvidenceEnvelope + 双权威消费重验 + 敏感计算值保护
└── mcp/
    └── tools.py                                  # [Stage 4 评审后] 契约稳定后作为薄适配层扩展
```

---

## 三、六大核心能力详细规格（SDK 端权威实现）

### 3.1 跨仓 10 大共享契约（Stage 0 冻结，SDK 为源仓库）
在 `contracts/enterprise-knowledge-formation-contract/v1/` 冻结并维护：
1. `EnterpriseKnowledgeResource`（统一涵盖文档、Tier 1 虚拟资源、Tier 2 Mode C 落点 A/B 物化对象、Tier 3 衍生资产、L2 指标、CogniWeave 记忆引用；强制字段含 `resource_id / tenant_id / resource_type / resource_origin / authority_owner / semantic_type_id / source_system_id / source_object_id / source_record_id / source_version / projection_version / freshness_descriptor / access_policy_ref / evidence_ref / lifecycle_status / usage_purposes`）；
2. `EnterpriseObjectReference`、`KnowledgeProjectionManifest`、`SemanticObjectType`、`SemanticRuntimeBinding`、`KnowledgeRelation`、`KnowledgeFreshnessDescriptor`、`EvidenceEnvelope`、`ResourceAccessContext`、`KnowledgeResourceDiscoveryRequest`。
- **硬性校验规则**：
  - 全量继承并扩展 `FORBIDDEN_FIELDS`，拒绝含物理连接串、SQL、凭据的任何写入；
  - 严格保持 `KnowledgeResource ≠ DataCapabilityRef` 解耦；
  - `usage_purposes` 默认仅允许 `["agent_rag"]`，`model_training` 默认拒绝（`deny_by_default`）。

### 3.2 IKC 持久化异步生产与三态发布闸门（`ADR-IKC-002 Rev 1.1`）
- **三阶段强分离**：`IntakeJob`（接收即返回，幂等指纹）≠ `KnowledgeProductionJob`（独立持久化队列 + Checkpoint 断点续跑 + 安全枚举错误码重试 + DLQ）≠ `PublicationRecord`（独立发布态）。
- **四条生产管线**：
  1. `document`（文本/PDF/Office/表格，保留页码与表格行列锚点）；
  2. `structured_data`（承接 OpenBot **Mode C 落点 A** 已脱敏物化快照，强制绑定 `source_policy_binding`：`projectionId / sourceId / policy_generation / masking_receipt / account_binding_ref`，按 `projectionId` 原地版本演进并建全文/向量索引）；
  3. `collaboration`（会议/聊天/邮件提取议题、决策候选、行动项与时间戳锚点）；
  4. `multimodal_engineering`（图片/图纸/CAD 优先保留原生图层与标注元数据）。
- **发布安全闸门**：
  - 高风险资产强制 `whole_document_atomic_publication = True`；
  - **Tier 3 `Knowledge-derived Asset`**（合同+订单履约摘要、客户风险报告）、会议决策候选、AI 推断关系、CogniWeave 沉淀内容默认进入 `pending_review / unpublished`，**代码级禁止单步直达权威发布态**，且继承上游最严 ACL 与撤权联动。

### 3.3 统一企业语义层（`semantics/ontology.py`, `terminology.py`, `metrics_rules.py`）
- **Ontology 写主**：维护标准 `ObjectType / Property / RelationshipType`（`Customer / Contact / Contract / SalesOrder / Opportunity / Product / Meeting / BusinessEvent`）及版本演进兼容检查（破坏性变更须触发 `SemanticImpactAnalyzer`）；向 OpenBot 提供只读 **`export_openbot_catalog_seed()`** 供其绑定物理源。
- **Metric & Rule 注册中心**：定义受限类型化 `formula_ast`（禁止任意代码/eval）与完整业务口径契约（统计期间、币种/汇率、订单状态范围、退货/冲销、空值、舍入容差），默认仅返回 `approved` 状态定义供 OpenBot `OB-08` 或 L2 执行。

### 3.4 统一企业知识资源目录与零侧信道发现（`semantics/resources.py`）
- **五类差异化新鲜度引擎**：分别支持 ① 文档生效期/版本、② Mode C 物化 `generatedAt + freshnessSlaMinutes` + 变更/撤权事件、③ 实时事务强实时标志、④ 指标统计期间/计算版本、⑤ 会议/决策确认状态。
- **零存在性侧信道双视图（硬门禁）**：
  - **普通 `agent / end_user` 视图**：严格按 `User ∩ Agent ∩ Tenant ∩ Space ∩ Asset ∩ SourceSystemPolicy ∩ Purpose` 与新鲜度过滤；彻底移除 `redacted_unauthorized_count` 与派生 `redaction_code`；“无匹配”与“全无权”返回**字节级一致的空集合**；
  - **独立 `audit / governance` 视图**：需独立审计权限，返回过滤明细并强制记入 `audit_events`。
- **OpenBot 撤权响应**：实现 `propagate_resource_revocation(tombstone=true)`，当 OpenBot 上报 `deleteKnowledgeFeedItem`、`AccountBinding` 吊销或 `SeatActionGrant` 撤销时，秒级失效对应落点 A 快照/索引与落点 B 指针，并连带失效受影响的衍生资产与 Evidence。

### 3.5 跨来源统一知识图谱（`semantics/relationships.py`）
- 支持异构实体统一成网（`Customer(ERP/CRM) — HAS_CONTRACT — Contract(SDK PDF) — PLACED — SalesOrder(ERP) — GOVERNED_BY — Policy(SDK) — DISCUSSED_IN — Meeting(SDK)`）；
- 每条边必须携带来源系统、证据引用、有效时间窗、**6 级可信度阶梯**与权限策略；
- **节点 + 边双重鉴权零侧信道**：多跳查询返回前必须同时过滤节点与关联边，杜绝借边数或占位节点推断受限资产存在性。

### 3.6 双权威 `EvidenceEnvelope` 与消费重验（`contracts/evidence.py`，`ADR-EVID-003 Rev 1.1`）
- 支持 8 类统一证据载荷，提供 `seal_joint_evidence()`（生成 Canonical SHA-256 `JointEvidencePack`）与 `verify_joint_evidence()`；
- **双权威消费重验（Fail-Closed）**：
  - SDK 本地验真：`kb://` URI/版本/`excerpt_hash`、文档/KB 实时 ACL 与 `policy_generation`、`formula_ast` 审批态；
  - 外部数据回调验真：调用 OpenBot `verification_endpoint` 实时核验 `DataEvidenceAttestation` 签名、Mode A/B/C 授权状态、`masking_receipt / freshness_ts / sarVerification / tombstone`；任一权威不可达、超时或撤权一律 Fail-Closed；
- **敏感计算值保护**：`deterministic_calculation` 默认拒收/禁存明文敏感 `computed_value`，仅存储 `result_ref / masked_value_summary / result_sha256 / unit / classification / input_evidence_ids`。

---

## 四、Knowledge SDK 团队分阶段交付清单与验收门禁

### 4.1 阶段 0～4 面向 OpenBot 冻结的 12 个内部领域服务接口
优先通过 `LocalKnowledgeClient` 与受控非生产联调通道稳定以下 12 个接口，阶段 4 验收稳定后再冻结外部 HTTP 命名空间与薄 MCP 挂载：
- `submit_intake`、`get_production_status`、`publish_asset`
- `register_knowledge_resource`、`propagate_resource_revocation`
- `resolve_business_semantics`、`lookup_terminology`、`resolve_metrics_and_rules`
- `discover_knowledge_resources`、`query_knowledge_associations`
- `seal_joint_evidence`、`verify_joint_evidence`（加运营辅助 `record_knowledge_gap`、`analyze_semantic_impact`）

### 4.2 分阶段任务与硬门禁

| 阶段 | Knowledge SDK 侧核心交付物 | 跨仓联调配合点（与 OpenBot 团队） | 本阶段硬门禁 |
|---|---|---|---|
| **阶段 0：基线与 10 大契约冻结** | 1. 锁定 `f8c41088`；上线五维版本映射表与 CI 漂移校验；<br>2. 创建并冻结 `contracts/enterprise-knowledge-formation-contract/v1/`（10 大 Schema + Py/TS DTO + Golden Vectors + `validate.py`）；<br>3. 完成 3 份 ADR 评审定稿。 | 向 OpenBot 提供冻结版 TS DTO 与 Golden Vectors 供其 pin 并双仓交叉验证。 | 3 份 ADR 签字；`v21-reuse-v1`(51/51) 与 `validate_m1_manifest`(28 资产) 全绿；Core Schema v6 零改动；`SCHEMA_V7_PROD_MIGRATION_AUTHORIZED == False`。 |
| **阶段 1：Sidecar 底座与最小 IKC 闭环** | 1. 交付 `sidecar_protocol / sidecar_sqlite / sidecar_postgres(FORCE RLS) / sidecar_sync`（`SemanticRevocationHandler` + `SemanticOutbox` + `ReferenceReconciliation`）；<br>2. 交付 `ikc/{jobs,pipelines,adapters,identity,publication}`（文档+表格解析、6 类去重、原子发布闸门）；<br>3. 交付基础 `Resource Registry` 与文档 `kb://` Evidence。 | 启动真实 SQLite/PG loopback 服务与 OpenBot Builder/Intake/审核台联调。 | `python3 -S` 零强制依赖全绿；SQLite/PG(RLS) 双引擎一致性全绿；Core 文档撤权后读路径实时 Fail-Closed 且 Outbox/对账 100% 收敛；Worker 中断可从 Checkpoint 恢复。 |
| **阶段 2：统一资源目录、语义底座与 Mode C 融合（核心）** | 1. 交付 `semantics/{foundation,ontology,terminology}` 与只读 `export_openbot_catalog_seed()`；<br>2. 交付完整 **`Enterprise Knowledge Resource Registry`**（支持文档 + 虚拟资源 + Mode C 落点 A/B 物化对象 + 五类新鲜度 + `propagate_resource_revocation`）；<br>3. 交付 `ikc/pipelines.py` 的 Mode C 落点 A 物化接收与混合检索索引；<br>4. 交付 `contracts/evidence.py`（双权威重验 + 敏感计算值保护）与基础对象↔文档关联。 | 承接 OpenBot `SdkProjectionSyncAdapter` 推送的脱敏用友 T+/PG 物化快照与撤权事件；回调 OpenBot `verification_endpoint` 完成双权威重验。 | 落点 A 物化快照进入混合检索且与合同文档关联；落点 B 指针零正文拷贝；模拟 OpenBot `tombstone=true` / 验真端点不可达 / `FORBIDDEN_FIELDS` 违规，阻断率 **= 100%**。 |
| **阶段 3：跨来源知识图谱、多模态槽位与 Tier 3 发布流** | 1. 交付完整跨来源 **`KnowledgeGraph`**（多跳遍历、节点+边双重鉴权零侧信道、6 级可信度）；<br>2. 交付 `ikc/adapters.py` 聊天/会议/图片/CAD 槽位与 `structured_extracts.py`；<br>3. 交付 **Tier 3 `Knowledge-derived Asset`** 候选发布流与 `cogniweave_precipitation` 对接 IKC。 | 联调 OpenBot 协作源推送、Tier 3 人工审核确认与跨来源关系检索。 | 图谱节点+边侧信道泄漏 **= 0**；未经确认的 AI 衍生资产/会议决策自动发布 **= 0**；核心未装 OCR/VLM 时 `python3 -S` 仍全绿。 |
| **阶段 4：指标规则注册、完整零侧信道发现与 Customer 360 终验** | 1. 交付 `semantics/metrics_rules.py`（受限 `formula_ast` + 口径契约）与 `impact.py`（`SemanticImpactAnalyzer`）；<br>2. 交付完整零侧信道双视图 `discover_knowledge_resources`；<br>3. 配合完成 Customer 360 端到端验收并**参与评审冻结外部 HTTP/MCP 挂载方案**。 | 为 OpenBot `UnifiedBusinessContextPlanner` 与 `OB-08` 计算器提供语义发现、图谱与已审批指标定义；联合执行 L4/L5 验收。 | 越权 **= 0**、普通视图/图谱边侧信道 **= 0**、敏感计算值明文落盘 **= 0**、联合 Evidence 100% 可追溯验真。 |
| **阶段 5：Domain Pack、质量评测与用途治理** | 1. 交付 `semantics/domain_packs.py`（声明式 `manifest.json`、零任意代码执行、依赖锁、引用防删保护；先交付 `Core Semantic Pack` + `Customer 360 Pack`，再渐进交付医疗行业包）；<br>2. 交付 `evaluation.py`（6 套评测）与 `gaps.py`（安全路由至域管理员）；<br>3. 交付受 `usage_purposes` 门控的训练数据导出契约（面向独立 `Dataset Factory`）。 | 与 OpenBot Operations 看板联调 Gap 工单、过期治理与 Pack 升级/回滚。 | Pack 升级前 100% 跑影响分析且零代码执行；未授 `model_training` 用途资产拦截率 **= 100%**；普通 Agent 响应零 Gap 侧信道泄漏。 |

---

## 五、Knowledge SDK 强制测试与合规检查清单（每阶段必跑）

1. **零依赖与冻结基线守护**：
   - `python3 -S -W error::ResourceWarning -m unittest discover -s tests -t .`（Core + SQLite Sidecar 零外部依赖、零资源泄漏）；
   - `python3 contracts/v21-reuse-v1/validate.py`（51/51）与 `python3 docs/architecture/knowledge-sdk-alignment/validate_m1_manifest.py`（28 资产）必须全绿；
   - `python3 contracts/enterprise-knowledge-formation-contract/v1/validate.py`（新契约包全绿）。
2. **双引擎与安全故障注入（L3）**：
   - SQLite 侧库单边写失败 + Core 撤权并发 + `OutboxDispatcher` 重放 + `ReferenceReconciliation` 自愈；
   - PostgreSQL `ks_semantic` 连接池复用下的 `SET LOCAL app.current_org_id` + `FORCE RLS` 跨租户零泄漏测试；
   - 资源发现 + 知识图谱多跳遍历的字节级零侧信道差分测试（反复切换 `Customer / Contract / Department / RelationType`）；
   - OpenBot `tombstone=true`、验真端点超时/500、`policy_generation` 回退下的 100% Fail-Closed 测试；
   - `usage_purposes` 训练用途隔离测试（仅授 `agent_rag` 的资产 100% 拒绝对训练接口导出）。
