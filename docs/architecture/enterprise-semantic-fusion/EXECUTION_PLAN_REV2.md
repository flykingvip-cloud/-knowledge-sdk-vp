# OpenBot × Knowledge SDK 企业业务理解与数据知识融合优化实施方案（Revision 2 · 评审归档版）

**文档编号：** `KS-OB-FUSION-PLAN-REV2`  
**文档状态：** 待第三方专业评审团队最终验收签字（未进入阶段 B 建表与生产 API 挂载）  
**适用范围：** `knowledge-sdk`（主责落地）与 `openbot-vp`（协同联调）  
**修订依据：** 结合双仓源码对账、原始整改方案及专业评审意见全部 7 项必改项 + 3 项新增能力修订定稿  
**归档日期：** 2026-12-22  

---

## 目录

1. [评审核检与代码基线证据（可复现）](#一评审核检与代码基线证据可复现)
2. [总体目标定位与三层架构分工](#二总体目标定位与三层架构分工)
3. [三层单一写主矩阵与权威边界](#三三层单一写主矩阵与权威边界)
4. [七项核心架构整改详设](#四七项核心架构整改详设)
5. [新增三项企业级必备能力（KS-10 ～ KS-12）](#五新增三项企业级必备能力ks-10--ks-12)
6. [契约先行与延迟定型的接口演进策略](#六契约先行与延迟定型的接口演进策略)
7. [六阶段门禁式实施路线（阶段 A ～ F）](#七六阶段门禁式实施路线阶段-a--f)
8. [Customer 360 端到端协同蓝图与重新定义的验收标准](#八customer-360-端到端协同蓝图与重新定义的验收标准)
9. [架构红线、冻结约束与风险控制](#九架构红线冻结约束与风险控制)
10. [第三方专业评审验收签字清单](#十第三方专业评审验收签字清单)

---

## 一、评审核检与代码基线证据（可复现）

为避免“文档声称已核查”与“实际仓库状态”脱节，本方案所有现状陈述均绑定**具体文件、代码符号与可复现命令输出**。

### 1.1 仓库基线锁定

| 仓库 | 参考基线 | 说明 |
|---|---|---|
| `flykingvip-cloud/knowledge-sdk` | `main` (`f8c41088afc0bcba7a31a302cd1ae7eb68a9526f`) | 当前工作区已完整拉取对应版本源码与测试 |
| `flykingvip-cloud/openbot-vp` | `default` 分支（阶段 A 联签清单中双仓互锁最终 commit SHA） | 已完成源码结构核查（重点检查 `src/gateway/enterprise-data/`、`src/knowledge/adapter/`、`src/knowledge/v21-wave0/`） |

### 1.2 评审提出之 5 项代码对账项核检回执

| 核检项 | 仓库实测事实 | 可复现核验命令 | Revision 2 修正口径 |
|---|---|---|---|
| **版本口径分裂** | `pyproject.toml` 与 `src/knowledge_sdk/__init__.py` 为 `1.2.0`；`README.md` 标示 `v1.0.0`；`src/knowledge_sdk/ui/static/index.html` 标示 `v1.1`；契约含 `v1`、`v2`、`v21-reuse-v1`。 | `grep -n "version" pyproject.toml src/knowledge_sdk/__init__.py README.md` | **不机械统一为同一数字**，建立五维版本映射矩阵（包发布版本 / 协议契约版本 / Schema 版本 / UI 版本 / 文档基线版本）并纳入 CI 漂移校验。 |
| **Schema v6 / v7 实际状态** | `src/knowledge_sdk/storage/migration_v6.py` 中 `require_v6()` 允许 schema version 为 `6` 或 `7`；`src/knowledge_sdk/storage/migration_v7.py` 已存在非生产 v6→v7 迁移代码且硬编码 `SCHEMA_V7_PROD_MIGRATION_AUTHORIZED = False`。 | `PYTHONPATH=src python3 -c "from knowledge_sdk.storage import migration_v7; print(migration_v7.SCHEMA_V7_PROD_MIGRATION_AUTHORIZED)"` | 精确表述为**“仓库已有非生产 v7 迁移代码，但生产迁移未获授权”**；新语义侧库与既有 v7 Space/Favorites 模型严格正交，绝不借道绕过生产迁移红线。 |
| **v2 生产路由清单** | `src/knowledge_sdk/server/v2.py` 的 `ROUTES` 精确声明 **20 条 `(method, path)` 路由**（初版按 path 字符串去重误计为 17）。 | `python3 -c "import ast; ..."`（解析 `v2.py` `ROUTES`） | 不再在方案正文中硬编码路由总数，一律引用指定 commit 的机审路由与契约清单。 |
| **沙箱原型成熟度** | `sandbox/v21_reuse_v1/{resources,retrieval_plan,semantic_reference}.py` 均为纯内存边界原型；`resources.py` 仅含 4 类资源类型；`retrieval_plan.py` 包含 `redacted_unauthorized_count`。 | 查阅 `sandbox/v21_reuse_v1/README.md` 及上述三个文件 | 仅复用其边界隔离原则与负向测试思路，**废止**普通视图未授权计数行为，生产模块按契约重制。 |
| **核心零依赖边界** | `pyproject.toml` 中核心 `dependencies = []`，而 `postgres = ["psycopg[binary]>=3.1,<4"]` 为可选依赖。 | `cat pyproject.toml` & `PYTHONPATH=src python3 -S -m unittest ...` | 明确界定：语义模型、契约校验、业务逻辑与 SQLite 侧库保持零强制第三方依赖（通过 `python3 -S`）；PostgreSQL 侧库适配器使用既有可选 `[postgres]` 驱动。 |

### 1.3 当前冻结契约基线实测结果（2026-12-22 实跑记录）

1. **`contracts/v21-reuse-v1/validate.py` 校验通过**：
   - `status`: `FROZEN_V21_REUSE_V1_VALIDATED_NOT_FORMAL_ACCEPTANCE`
   - `vectors`: `51`（`positive: 18`, `negative: 33`, `failed: 0`）
   - `manifest_file_count`: `18`
   - `manifest_sha256`: `212537fd41bd4cc4d9d7343cacafaea225ee98b6586df716bf036a397cb2a382`
2. **`docs/architecture/knowledge-sdk-alignment/validate_m1_manifest.py` 校验通过**：
   - `status`: `WELL_FORMED_PENDING`
   - `contract_assets_verified`: `28`
   - `freeze_authorized`: `false`
3. **`server/v2.py` 当前已冻结 `ROUTES` 清单（`f8c41088`）**：
   - Space & Bind：`POST /v2/spaces`, `GET /v2/spaces`, `GET /v2/spaces/{kb_id}`, `POST /v2/spaces/{space_id}:freeze`, `POST /v2/spaces/{space_id}:unfreeze`, `GET /v2/spaces/{space_id}/members`, `GET /v2/spaces/{space_id}/kbs`, `POST /v2/spaces/{space_id}/kbs:bind`
   - Asset & Retrieval：`GET /v2/assets`, `POST /v2/assets`, `GET /v2/assets/{doc_id}`, `POST /v2/assets/{doc_id}:rollback`, `POST /v2/retrieval:search`, `POST /v2/citations:verify`
   - Learning / Audit / Favorites：`POST /v2/learning:feedback`, `GET /v2/learning:stats`, `GET /v2/audit/events`, `PUT /v2/favorites/{asset_id}`, `DELETE /v2/favorites/{asset_id}`, `GET /v2/favorites`
   - **以上全部现有路由与语义在本次整改期间保持 100% 冻结兼容。**

---

## 二、总体目标定位与三层架构分工

本次整改**不推倒重建**两个系统任何已有核心，而是建立清晰的三层架构协同：

1. **第一层：Enterprise Systems & Knowledge Sources（企业权威源系统）**
   - CRM、ERP、MES、OA、HR、财务、订单、合同系统、数仓及企业文档源保持数据权威地位，不强制迁移全量业务数据进入 Knowledge SDK。
2. **第二层：Knowledge SDK（Enterprise Knowledge & Semantic Infrastructure）**
   - 负责：Knowledge Core（文档/版本/ACL/混合检索/回执）、Enterprise Semantic Foundation、Enterprise Business Ontology、Terminology & Semantic Mapping、Business Metric & Rule Semantic Registry、Knowledge Association & Provenance、Knowledge Resource Registry & Freshness、Joint Evidence Assembly/Sealing、Semantic Impact Analysis、Semantic Quality Evaluation、Declarative Domain Knowledge Pack Registry。
   - **严禁承担**：企业数据库连接器、连接凭证管理、企业数据库 SQL 执行、业务对象实例存储、通用 Agent/Workflow/Skill 运行时。
3. **第三层：OpenBot（Enterprise Agent & Business Execution Platform）**
   - 负责：Enterprise Data Connector、Credential/OAuth、Data Gateway、Data Capability & Approval、Semantic Object Runtime Binding（物理字段映射）、Object Identity & Cross-System Resolution、Business Context Engine / Agent Data Planner、Agent Data Execution Bridge、Deterministic Metric Calculator、Skill/Workflow/Tool Runtime。
   - **严禁承担**：建设第二套文档知识资产权威存储，或直接修改 Knowledge SDK 内部数据库文件。

---

## 三、三层单一写主矩阵与权威边界

针对评审指出的语义写主冲突风险，正式将“业务对象”拆分为 **语义定义层、运行时绑定与实例层、取证审计层** 三个生命周期完全独立的维度，严禁双仓同时写入同一权威对象：

| 层级 | 权威对象 | 唯一权威写主 | 消费与同步方向 | 禁止事项 |
|---|---|---|---|---|
| **L1 语义定义层** | `OntologyObjectType` / `OntologyProperty` / `OntologyRelationshipType` | **Knowledge SDK** | SDK 向 OpenBot 提供只读 `CatalogSeed` 导出与版本事件 | 禁止 OpenBot 反向写入或覆盖标准本体定义 |
| **L1 语义定义层** | `TerminologySystem` / `TermEntry` / `SemanticMapping` | **Knowledge SDK** | SDK 向 OpenBot 提供术语归一化、别名解析与映射查询 | 禁止 AI 候选映射未经人工审核直达 `approved` |
| **L1 语义定义层** | `BusinessMetricDefinition` / `BusinessRuleDefinition` | **Knowledge SDK** | SDK 向 OpenBot 提供已审批 `formula_ast` 与输入契约 | 禁止在指标公式中嵌入任意 SQL 或可执行脚本 |
| **L1 语义定义层** | `KnowledgeAssociation` / `KnowledgeResource`（元数据） | **Knowledge SDK** | SDK 向 OpenBot 提供授权后的知识关联与资源发现结果 | 禁止在资源元数据中混入 `DataCapability` 凭证或物理连接串 |
| **L2 运行时与数据层** | `SemanticObjectRuntimeBinding` / `PhysicalFieldMapping` / `SourceAuthority` | **OpenBot** | OpenBot 将物理源（如 `CRM.Customer.customer_id`）绑定至 SDK 的 `OntologyObjectType` 只读标识 | 禁止把物理绑定回写进 SDK 语义定义表 |
| **L2 运行时与数据层** | `ObjectIdentity` / `ObjectSourceIdentity` / `ObjectInstance` | **OpenBot** | OpenBot 执行跨系统身份解析（`CRM-001 / ERP-1001`），仅向 SDK 传递脱敏逻辑引用 | 禁止在 SDK 内复制全量业务对象实例表 |
| **L2 运行时与数据层** | `DataSource` / `ConnectorAction` / `Credential` / `DataCapability` / `DataExecution` | **OpenBot** | OpenBot 经 `Data Gateway` 执行授权查询与脱敏 | 禁止 SDK 直接连接或查询企业业务数据库 |
| **L2 运行时与数据层** | `MetricExecutionResult` / `SkillRuntime` / `WorkflowApproval` | **OpenBot** | OpenBot 使用确定性计算引擎算得指标并产出计算凭证 | 禁止将 Skill Runtime 迁入 SDK |
| **L3 取证与审计层** | `DocumentEvidence` & `JointEvidencePack`（封包与哈希） | **Knowledge SDK** | SDK 签发与校验 `kb://` 文档证据、封装联合封包 | 禁止 SDK 单方面背书外部数据源当前仍有效 |
| **L3 取证与审计层** | `DataEvidenceAttestation` & 源系统撤权状态 | **OpenBot** | OpenBot 签发实时数据查询凭证，并在消费重验时响应权威校验 | 禁止使用历史缓存或 Evidence 替代实时权限校验 |

---

## 四、七项核心架构整改详设

### 4.1 独立 `SemanticStore` 与跨存储一致性（`ADR-SEM-001`）

> 详细架构决策已单独归档至同目录 [`ADR-SEM-001-sidecar-storage-and-consistency.md`](./ADR-SEM-001-sidecar-storage-and-consistency.md)。**未经该 ADR 正式评审通过，不得启动阶段 B 任何建表开发。**

核心设计要点：
1. **物理与逻辑隔离**：SQLite 使用独立侧库文件（`knowledge_semantic.db`，`WAL + RLock`）；PostgreSQL 使用独立 Schema（`ks_semantic`，与 Core 共享事务级 `SET LOCAL` 租户 RLS 上下文）。绝不修改 Core `user_version=6` 的 20 张核心表。
2. **`CoreReference` 只引不拷**：侧库仅保存 Core 资产的不可变逻辑引用（`org_id`, `kb_id`, `doc_id`, `version`, `anchor_id`, `source_uri`），**不复制文档正文与 ACL**。
3. **`SemanticRevision` 与 `SourceGeneration`**：语义定义、映射与关联均记录修订版本号与依赖的 Core 权限/版本代次。
4. **复用 Core `OutboxDispatcher` 的 `SemanticRevocationHandler`**：
   - 将侧库撤权处理器注册为 Core 既有 `src/knowledge_sdk/events/outbox.py` 的幂等消费者（按 `event_id` 幂等）；
   - 订阅 `doc.revised`, `doc.published`, `doc.archived`, `doc.revoked`, `acl.updated`, `rights.updated`, `anchor.drifted`, `anchor.orphaned`；
   - 避免跨库 2PC 脆弱事务：Core 单库原子提交业务状态 + outbox，侧库经重试退避收敛；收敛窗口内读路径仍实时穿透 Core `evaluate_policy`，确保 **Fail-Closed 零越权**。
5. **`SemanticOutbox` + `ReferenceReconciliation`**：侧库事务型发布语义变更事件供下游消费；周期性对账器检测并标记孤立/归档/过时引用。
6. **依赖边界**：语义模型、契约校验与 SQLite 侧库保持零强制第三方依赖（通过 `python3 -S`）；PostgreSQL 适配器依赖既有可选 `[postgres]` extra（`psycopg[binary]>=3.1,<4`）。

### 4.2 Enterprise Semantic Foundation & Business Ontology（KS-01 & KS-02）

- **通用语义基元 (`semantics/foundation.py`)**：定义不可变（`frozen=True`）跨行业抽象模型：`SemanticConcept`、`SemanticAttributeSpec`、`MeasurementSpec`（含 `unit`、`currency`、`scale`，严格对齐 OpenBot `Money` 类型）、`ValidityWindow(valid_from, valid_to)`、`GovernanceLifecycle(draft | reviewed | approved | deprecated | superseded)`、`ConfidenceRecord(score, method, reviewer, evidence_refs)`。严禁在基础元模型中硬编码任何特定行业实体（如 `Customer`、`ClinicalTrial`）。
- **业务本体治理 (`semantics/ontology.py`)**：
  - 管理 `OntologyObjectType`、`OntologyProperty`、`OntologyRelationshipType` 的版本化生命周期；
  - 内置**版本兼容性检查器**：新增可选属性为向后兼容（次版本）；删除必填属性、更改主键定义语义、收窄枚举值为破坏性变更（必须升主版本并强制先触发 `SemanticImpactAnalyzer`）；
  - 提供只读 `export_openbot_catalog_seed(tenant_id, object_keys)`，供 OpenBot `OB-01` 初始化与对齐规范对象定义。

### 4.3 Terminology & Semantic Mapping（KS-04）

- **标准术语系统 (`semantics/terminology.py`)**：
  - `TerminologySystem` 结构化记录外部标准来源、版本号与完整许可条款（`license_id`, `source_authority`, `usage_rights`, `derivative_works_policy`, `redistribution_restrictions`, `attribution_required`, `license_expiry`）；
  - `TermEntry` 支持多语言标签（`zh-CN / en-US`）、同义词、缩写、父子概念层级及 FTS5 归一化检索。
- **六态语义映射状态机**：
  - 状态枚举：`suggested | reviewed | approved | rejected | deprecated | disputed`；
  - **强治理守卫**：所有 AI 候选映射强制以 `suggested` 入库，**代码级禁止单步跃迁至 `approved`**，必须同时满足：① 关联 `SemanticQualityEvaluator` 评测记录；② 绑定持久化 `review_decision_id`（复用现有仅追加审计表 `review_decisions`）。

### 4.4 双权威 `EvidenceEnvelope` 与敏感计算值保护（KS-08 & INT-05）

重构统一证据契约（`contracts/evidence.py`），支持 5 类证据载荷：`document_excerpt`、`live_data_query`、`materialized_snapshot`、`deterministic_calculation`、`semantic_inference`。

1. **统一信封必填字段**：
   ```text
   EvidenceEnvelope:
     evidence_id              # 全局唯一证据ID
     evidence_schema_version  # 契约版本（如 "1.0"）
     evidence_type            # document_excerpt | live_data_query | materialized_snapshot | deterministic_calculation | semantic_inference
     provenance_kind          # source_data | materialized_data | knowledge_asset | deterministic_calculation | semantic_inference | expert_validated
     tenant_id                # 严格租户隔离标识
     issuer                   # 签发权威方（如 "knowledge_sdk" 或 "openbot.data_gateway"）
     issued_at                # UTC ISO-8601 签发时间
     expires_at               # UTC ISO-8601 有效期上限
     attestation_id           # 权威签发凭证号（数据类由 OpenBot 签发）
     source_generation        # 依赖源或权限策略代次（严格正整数）
     permission_context_ref   # 权限上下文摘要引用（不含明文凭证）
     verification_endpoint    # 消费期实时验真回调/端点标识
     revocation_status        # active | revoked | expired | unverifiable
     trace_context            # { trace_id, run_id, plan_id }（对齐 ai-execution-trace.schema.json）
   ```
2. **双权威验真责任划分（缺一不可，任一失败即 Fail-Closed）**：

   | 验证项 | 唯一权威验证方 | 失败处置 |
   |---|---|---|
   | 文档 `kb://` URI、版本、`excerpt_hash` 完整性 | **Knowledge SDK** | 标记 `tampered / unavailable` 并拒绝消费 |
   | 文档/KB 当前实时 ACL 与 `policy_generation` | **Knowledge SDK** | 标记 `denied` 并阻断消费 |
   | 指标公式 AST 版本与审批状态 | **Knowledge SDK** | 标记 `deprecated / unapproved` |
   | 联合封包 `JointEvidencePack` Canonical SHA-256 | **Knowledge SDK** | 标记 `digest_invalid` |
   | 实时数据查询是否真实经 `Data Gateway` 执行 | **OpenBot** | 拒绝伪造数据凭证 |
   | `masking_receipt`、`freshness_ts`、`tombstone` 与有效期 | **OpenBot** | 标记 `stale / revoked` 并阻断 |
   | 数据源当前授权、Capability Grant 及行/字段权限 | **OpenBot** | 标记 `denied` 并阻断（SDK 绝不越权代判） |

3. **敏感计算结果防泄漏策略**：
   - `deterministic_calculation` 载荷**禁止默认明文持久化敏感 `computed_value`**（财务金额、授信额度、临床检验指标等）；
   - 默认仅持久化：`result_ref`、`masked_value_summary`、`result_sha256`、`unit`、`classification`、`metric_ref`、`formula_version`、`input_evidence_ids`；原始未脱敏值读取须实时经双端授权校验。

### 4.5 零存在性侧信道的资源发现与知识关联（KS-05、KS-07、KS-09）

1. **知识关联模型 (`semantics/relationships.py`)**：
   - 建立 `KnowledgeAssociation` 连接文档/片段/概念与 `semobj:<objectKey>` 或 `metric:/rule:`，支持双向索引；
   - 显式记录关系来源状态：`extracted | inferred | validated | expert_confirmed | disputed`，以及有效时间窗与原始 Evidence 引用；**推断关系严禁伪装成权威事实**。
2. **资源注册表与能力强隔离 (`semantics/resources.py`)**：
   - 支持全量 13 类资源描述（`knowledge_base`, `knowledge_asset`, `asset_collection`, `domain_pack`, `ontology`, `terminology`, `business_object_type`, `business_object_collection`, `entity_collection`, `external_reference`, `data_capability_ref`, `agent_deliverable_collection`, `cognitive_memory_projection`）；
   - 继承并强化 `reject_collapsed_payload` 与 `FORBIDDEN_FIELDS` 校验：SDK 仅登记 `DataCapabilityRef` 的语义描述与 `slot:/deleg:/svc:` 句柄，绝不接收或存储数据库连接串与凭证。
3. **零存在性侧信道双视图响应（修正沙箱缺陷）**：
   - **普通 `agent / end_user` 视图**：
     - 仅返回通过 `User ∩ Agent ∩ Tenant ∩ Resource ACL ∩ Purpose` 实时过滤且符合新鲜度策略的授权资源；
     - **彻底删除** `redacted_unauthorized_count`、未授权资源 ID/标题、拒绝原因，以及任何由未授权计数/集合派生哈希构成的 `redaction_code`；
     - 无匹配与全被过滤返回完全一致的空集合响应结构；
     - 如需引导用户申请访问额外资源，由独立权限申请目录流程承担，绝不在发现接口泄露隐藏资源数量。
   - **独立 `audit / governance` 视图**：
     - 仅限具备独立审计权限的身份访问，返回完整过滤明细与拒绝原因；
     - 每一次调用审计视图本身均强制写入 `audit_events`。

### 4.6 类型化指标公式 AST 与确定性计算契约（KS-06）

- **`BusinessMetricDefinition` 完整规范**：
  ```text
  metric_key | metric_version | display_name | description
  formula_ast            # 受限类型化 AST（仅允许算术/白名单聚合/条件/时间窗口；严禁SQL或任意表达式字符串）
  input_contracts        # 所需 object_type、property_ref、数据类型、单位、可空性
  unit                   # 标准输出单位
  currency_policy        # 基准币种、汇率来源与估值时点策略
  period_semantics       # 自然期/财务期间、时区与闭开区间定义
  aggregation_semantics  # 聚合粒度（客户/订单/发票）与去重规则
  null_semantics         # 空值、除零、退款/冲销处理策略
  dimension_constraints  # 允许下钻/分组维度约束
  source_authority       # 各输入指标的推荐权威来源类型
  effective_period       # 口径生效起止时间
  rounding_policy        # 精度小数位与舍入模式（如 HALF_UP）
  allow_snapshot         # 是否允许消费物化快照及最大允许陈旧时间
  approval_status        # draft | reviewed | approved | deprecated
  evidence_refs          # 制度/财务口径文档 kb:// 依据
  ```
- **定义与执行解耦**：
  - Knowledge SDK 负责指标/规则定义、AST 静态类型校验、版本管理、审批流与影响分析；
  - OpenBot `OB-08` 负责在阶段 E 前确认/补齐**受限 AST 确定性计算执行器**（非仅做薄 Adapter），拉取授权数据执行计算，并生成计算证据关联回 SDK 的 `metric_version`。

### 4.7 声明式高安全 Domain Knowledge Pack（KS-03）

- **声明式配置包原则**：
  - 首版采用**严格 `manifest.json`**（不使用自制 YAML 解析器），支持 Canonical JSON Schema 校验与 SHA-256 完整性签名；
  - 安装、升级、卸载全程**禁止执行任意 Python、SQL、Shell 代码**；
  - `skill-descriptors/` 仅提供技能契约元数据（`skill_id`, `version_range`, `input_schema`, `output_schema`, `required_semantics`），实际执行由 OpenBot Skill Runtime 负责。
- **五层可组合 Pack 体系**：
  1. `Core Semantic Pack`（通用企业语义基元）
  2. `Industry Pack`（行业本体、术语、规则与指标，如 Healthcare / Life Sciences / Hospital）
  3. `Organization Extension Pack`（企业私有扩展）
  4. `Integration Mapping Pack`（特定源系统到标准语义的映射声明）
  5. `Skill Descriptor Pack`（纯技能契约）
- **升级与卸载防破坏保护**：
  - 升级前强制执行依赖锁校验与 `SemanticImpactAnalyzer` 影响评估；
  - 卸载保护：凡被活跃对象、已审批指标或已封签 `EvidencePack` 引用的语义定义，**禁止物理硬删**，须先走 `deprecate` 与引用迁移。

---

## 五、新增三项企业级必备能力（KS-10 ～ KS-12）

| 编号 | 模块 | 核心能力设计 | 复用与落地位置 |
|---|---|---|---|
| **KS-10** | **`SemanticImpactAnalyzer`** | 语义变更影响半径分析器：当对象主键/属性、关系类型、术语状态、指标口径或 Pack 版本变更时，确定性计算并输出受影响的 `OntologyObjectType`、`Metric/Rule`、`KnowledgeAssociation`、需重审的 `SemanticMapping`、需重算的指标及需标记过期的 `EvidencePack`。 | 复用 `src/knowledge_sdk/impact/radar.py` 确定性影响范式，落地于 `src/knowledge_sdk/semantics/impact.py` |
| **KS-11** | **`SemanticQualityEvaluator`** | 语义质量离线与 CI 评测框架：提供 6 套评测器（`Object Resolution`、`Terminology Mapping`、`Relationship Extraction`、`Semantic Association`、`Metric Definition Validation`、`Domain Pack Compatibility`），防止低质量 AI 候选与错误映射随时间累积污染知识底座。 | 扩展 `src/knowledge_sdk/retrieval/eval.py` 评测范式，落地于 `src/knowledge_sdk/semantics/evaluation.py` |
| **KS-12** | **`KnowledgeResourceFreshness`** | 资源新鲜度与权威优选机制：在 Resource Registry 强制引入 `authority_level`、`freshness_policy`、`last_verified_at`、`valid_from`、`valid_until`、`source_generation`、`lifecycle_status` 七项字段；发现阶段自动过滤或降权已过期快照、被替代文档版本、已升级标准与已撤权外部引用。 | 内嵌于 `src/knowledge_sdk/semantics/resources.py` 与 KRDR 排序过滤链路 |

---

## 六、契约先行与延迟定型的接口演进策略

严守冻结边界：**不提前在生产环境挂载 `/v2/semantic/*`，并严守 `contracts/v21-reuse-v1` 不在生产 HTTP App 挂载 `/v3/*` 草案的规定。**

### 6.1 三步走暴露路线
1. **Step 1（阶段 A）：契约包先行** —— 建立 `contracts/enterprise-business-semantic-contract/`，一次性冻结 JSON Schema、Python DTO、TypeScript DTO、错误码表、权限上下文、版本兼容规则、Golden Vectors 与 `validate.py` SHA-256 Manifest。
2. **Step 2（阶段 B～D）：内部领域服务与非生产联调** —— 在 `LocalKnowledgeClient` 与 `semantics/` 领域层暴露 7 个稳定逻辑接口，通过非生产 loopback/SDK 通道完成与 `openbot-vp` 联调：
   - `resolve_business_semantics`（解析业务对象类型、属性与关系语义）
   - `lookup_terminology`（标准术语、别名与映射查询）
   - `resolve_metrics_and_rules`（获取已审批指标 AST 与规则定义）
   - `query_knowledge_associations`（查询与业务对象关联的文档/知识资产）
   - `discover_knowledge_resources`（零侧信道授权资源发现与新鲜度优选）
   - `seal_joint_evidence`（组装并封签多类型联合证据）
   - `verify_joint_evidence`（编排 SDK 文档/公式验真 + OpenBot 数据权威验真）
3. **Step 3（阶段 E 评审后）：正式 HTTP 版本裁决与薄 MCP 适配** —— 待 7 个逻辑接口经 Customer 360 验证稳定后，再通过独立架构评审确定正式 HTTP 命名空间与挂载策略；`src/knowledge_sdk/mcp/tools.py` 仅作为上述稳定领域服务的薄适配层，不承载独立业务逻辑。

### 6.2 五维版本映射管理策略（替代单一版本号）

| 版本维度 | 当前值（`f8c41088`） | 治理规则 |
|---|---|---|
| Python 包发布版本（`pyproject.toml` / `__version__`） | `1.2.0` | 遵循 SemVer，由发布流程统一递增 |
| 核心 HTTP 协议版本（`/v1/*`, `/v2/*`） | `v1` / `v2`（v2 冻结 20 路由） | 路径版本化，兼容演进 |
| 跨仓共享契约包版本 | `v21-reuse-v1`（将新增 `enterprise-business-semantic-contract v1`） | 独立目录 + SHA-256 Manifest 双仓互锁 |
| Core 存储 Schema 版本 | `v6` 生产冻结（`v7` 非生产未授权） | 语义能力独立维护 `SemanticStore` 自身 `semantic_schema_version` |
| Workbench UI & 文档基线版本 | UI `v1.1` / README 滞后 `v1.0.0` | 在 `README.md` 顶部增加标准版本兼容映射表，CI 校对包版本与文档表格一致性 |

---

## 七、六阶段门禁式实施路线（阶段 A ～ F）

采用**按阶段独立签收的门禁制**（不承诺跨 6 阶段的一揽子大版本工期），上一阶段 Exit Gate 未全绿，不得进入下一阶段开发：

| 阶段 | 范围与交付物 | 强制进入/退出门禁（Entry / Exit Gate） |
|---|---|---|
| **阶段 A：基线核查与契约冻结（必须先行）** | 1. 锁定 `knowledge-sdk` 与 `openbot-vp` 实际 commit SHA 与能力现状盘点表；<br>2. 评审签字 **`ADR-SEM-001`**（侧库一致性）、**三层写主 ADR**、**双权威 Evidence ADR**；<br>3. 建立并冻结 `contracts/enterprise-business-semantic-contract/`（Schema + Py/TS DTO + Golden Vectors + `validate.py`）；<br>4. 发布五维版本映射表与 CI 校验脚本。 | **Exit Gate**：<br>• `ADR-SEM-001` 等三份 ADR 正式签字通过；<br>• `contracts/v21-reuse-v1/validate.py` 与 `validate_m1_manifest.py` 保持全绿；<br>• 新契约包在双仓独立运行 SHA-256 Manifest 完全一致；<br>• Core `user_version` 冻结不变，`SCHEMA_V7_PROD_MIGRATION_AUTHORIZED == False`。 |
| **阶段 B：Semantic Foundation、Ontology 与 Terminology** | 1. 落地 `semantics/{foundation,ontology,terminology,impact,evaluation}.py`（一期）；<br>2. 落地 `storage/{semantic_sqlite,semantic_postgres}.py`（含 `SemanticOutbox` 与 PG RLS）；<br>3. `export_openbot_catalog_seed` 只读适配接口。 | **Entry Gate**：阶段 A 全绿。<br>**Exit Gate**：<br>• 核心与 SQLite 侧库 `python3 -S` 零强制依赖测试全绿；<br>• SQLite 与 PostgreSQL（含 RLS）双引擎一致性测试通过；<br>• AI 候选映射直转 `approved` 被阻断、`FORBIDDEN_FIELDS` 100% 生效；<br>• 本体破坏性变更触发 `SemanticImpactAnalyzer` 告警。 |
| **阶段 C：Knowledge Association 与零侧信道 Resource Discovery** | 1. 落地 `semantics/{relationships,resources}.py` 与 **KS-12 新鲜度治理**；<br>2. 接入 Core `OutboxDispatcher` 的 `SemanticRevocationHandler` + `ReferenceReconciliation` 对账器；<br>3. 完成零存在性侧信道双视图响应实现。 | **Entry Gate**：阶段 B 全绿。<br>**Exit Gate**：<br>• **未授权资源存在性/计数侧信道泄漏 = 0**；<br>• Core 文档撤权/归档/升版后，发现与读路径实时 Fail-Closed 且 Outbox/对账器收敛一致；<br>• 过期快照/替代版本按新鲜度策略正确排除或降权。 |
| **阶段 D：双权威 Joint Evidence 与 Trace / 撤权传播** | 1. 落地 `contracts/evidence.py`（5 类载荷、双权威字段、敏感计算值保护）；<br>2. 扩展 `packs/service.py` 实现 `seal_joint_evidence` / `verify_joint_evidence`；<br>3. 接入 `AIExecutionTrace` 全链路审计关联与撤权传播联调。 | **Entry Gate**：阶段 C 全绿。<br>**Exit Gate**：<br>• 文档撤权、数据源撤权、`policy_generation` 过期、`tombstone=true` 任一条件触发时，联合 Evidence 重验 100% Fail-Closed；<br>• 敏感 `computed_value` 默认不以明文落盘；<br>• OpenBot 与 SDK 审计记录按 `trace_id` 100% 串联。 |
| **阶段 E：Metric/Rule AST 注册表与 Customer 360 端到端验收** | 1. 落地 `semantics/metrics_rules.py`（受限 `formula_ast` + 币种/期间/空值/舍入契约）；<br>2. 协同 OpenBot `OB-08` 确定性计算引擎完成联调；<br>3. 完成 Customer 360 样板（华兴科技）端到端验收；<br>4. 评审裁决正式 HTTP API 版本挂载方案与薄 MCP 适配层。 | **Entry Gate**：阶段 D 全绿 + OpenBot `OB-08` 确定性计算执行器就绪。<br>**Exit Gate**：满足第八章全部 **Customer 360 量化与安全硬门禁**。 |
| **阶段 F：Declarative Domain Knowledge Pack 与行业包演进** | 1. 落地 `semantics/domain_packs.py`（`manifest.json`、五类 Pack、依赖锁、安装/升级/回滚、引用保护、结构化许可）；<br>2. 先通过 `Core Semantic Pack` + `Customer 360 Pack` 全生命周期验证；<br>3. 渐进交付 `Healthcare Foundation`、`Life Sciences & Drug R&D`、`Hospital & Clinical Care`。 | **Entry Gate**：阶段 E 全绿。<br>**Exit Gate**：<br>• 安装/升级/回滚全程零任意代码执行；<br>• 升级强制执行影响分析；被引用定义禁止物理硬删；<br>• 行业包增删不改动 OpenBot 核心模型、不新建 Skill Runtime。 |

---

## 八、Customer 360 端到端协同蓝图与重新定义的验收标准

### 8.1 华兴科技经营分析协同序列（简要契约流）

1. **身份与 Trace 锁定（OpenBot）**：服务端可信会话签发 `IdentityContext` + 全局 `trace_id / run_id / plan_id`。
2. **业务语义与口径解析（OpenBot → SDK）**：调用 `resolve_business_semantics`、`lookup_terminology`、`resolve_metrics_and_rules`，获取 `Customer / SalesOrder / Contract / Invoice / Payment / Receivable / Product` 规范定义、已审批指标 `formula_ast`（含财季、币种汇率、冲销、空值与舍入策略）及信用风险规则。
3. **身份解析与数据计划（OpenBot）**：`OB-02/03/04/05` 解析“华兴科技”跨系统 ID（`CRM-001 / ERP-1001 / ORD-9001`）、遍历业务关系并生成 `BusinessContextPlan`。
4. **知识资源发现与文档取证（OpenBot → SDK）**：调用 `discover_knowledge_resources` 与 `query_knowledge_associations`，在 `User ∩ Agent ∩ Tenant ∩ ACL` 与新鲜度策略内召回有效《框架销售合同》条款与《信用管理制度》片段（零侧信道），输出带 `kb://` 与 `excerpt_hash` 的文档 Evidence。
5. **受控实时查询与确定性计算（OpenBot）**：经 `OB-06`（`Data Gateway → Connector Action`）查询授权业务数据并签发 `DataEvidenceAttestation`；经 `OB-08` 受限 AST 计算引擎算出指标值与规则命中结果（严禁 LLM 心算）。
6. **双权威联合封包与可信输出（OpenBot ↔ SDK）**：调用 `seal_joint_evidence` 封包；消费/复核时双端分别校验文档 ACL 与数据源状态；涉及冻结授信等写操作交由 OpenBot Approval / Workflow 审批执行并绑定同一 `trace_id`。

### 8.2 重新定义的量化验收矩阵（替代无边界“100% 准确”）

| 验收维度 | 可执行验收指标与判定规则 | 门禁级别 |
|---|---|---|
| **权限安全** | 跨租户、越权字段、越权行、文档撤权、数据源撤权全场景下，**未授权访问成功次数 = 0** | **硬门禁（一票否决）** |
| **侧信道安全** | 普通 Agent / End User 视图下，**未授权资源存在性/计数泄漏次数 = 0** | **硬门禁（一票否决）** |
| **对象身份解析** | 在固定合成/脱敏标注集上统计 Precision、Recall，且**高风险实体自动误合并率 = 0**（AI 候选必须人工确认） | 阶段 E 签收项 |
| **属性来源映射** | 覆盖全部 Customer 360 声明属性与冲突用例，验证属性级权威源命中率与冲突显式上报率 | 阶段 E 签收项 |
| **文档关联与资源发现** | 基于人工标注 Golden 集验证关联 Precision / Recall、授权资源召回率、过期/归档资源剔除率 | 阶段 C/E 签收项 |
| **指标计算正确性** | 对**固定 Golden Dataset + 书面签字的指标口径（含汇率/期间/冲销/空值/舍入容差）**逐项比对，由确定性计算器产出且落在规定舍入容差内 | 阶段 E 签收项 |
| **联合 Evidence 完整性** | 报告中每条关键业务结论均完整追溯至 OpenBot `DataEvidenceAttestation`、SDK `kb://` 文档片段与已审批 `metric_version` | 阶段 D/E 签收项 |
| **撤权与运行稳定性** | 撤权后新请求与派生缓存立即 Fail-Closed；验证超时、重试、侧库不可用、单边失败与恢复表现 | 阶段 D/E 签收项 |

### 8.3 五层分级测试体系（兼顾工程效率与数据合规）

1. **L1 单元测试（允许 Mock）**：模型校验、六态状态机、`formula_ast` 校验、侧信道检查、`FORBIDDEN_FIELDS` 拦截；核心与 SQLite 模块强制通过 `python3 -S`。
2. **L2 跨仓契约测试（Golden Vectors）**：双仓共享脱敏合成向量，校验 Schema、签名、错误码与 DTO 字节级一致。
3. **L3 安全与故障注入测试**：模拟侧库故障、Outbox 重放、文档撤权、数据源撤权、`policy_generation` 回退、并发竞争与超时 Fail-Closed。
4. **L4 真实服务集成测试**：启动真实 `knowledge-sdk`（SQLite + PostgreSQL 双后端）与真实 `openbot-vp` 进程进行 loopback 联调。
5. **L5 端到端业务验收**：通过真实 Connector 与 Data Gateway 接入**脱敏、合成或经正式书面授权的测试数据集**验收 Customer 360，**严禁在研发/测试环境直接接入未脱敏的生产敏感数据**。

---

## 九、架构红线、冻结约束与风险控制

1. **Core Schema v6 与 `/v2/spaces` 冻结红线**：未获正式书面裁决，禁止执行 Schema v7 不可逆生产 DDL、禁止改动 `/v2/spaces` 既有 20 条路由语义、禁止生产挂载 `/v3/*` 草案。
2. **边界红线**：SDK 不建企业连接器、不存数据库凭证、不执行企业库 SQL、不建第二套 Agent/Skill/Workflow Runtime；OpenBot 不建第二套文档知识权威存储。
3. **安全红线**：对象可发现 ≠ 数据可访问；推断关系/AI 映射 ≠ 权威事实；Evidence ≠ 永久授权凭证；发现响应零存在性侧信道；敏感计算值默认不以明文落盘。
4. **质量防退化红线**：所有变更均需通过 `SemanticImpactAnalyzer` 评估与 `SemanticQualityEvaluator` 基线校验；`contracts/v21-reuse-v1` 与 `m1-freeze-manifest.json` 校验脚本纳入必过 CI 门禁。

---

## 十、第三方专业评审验收签字清单

| 序号 | 评审核验项 | 对应章节 / 归档文件 | 验收结论（Pass / Hold） | 评审人 / 日期 |
|---|---|---|---|---|
| 1 | 仓库现状对账与可复现证据（版本矩阵、v6/v7 授权状态、v2 路由清单、沙箱边界） | 第一章 | `[ ] Pass  [ ] Hold` | |
| 2 | `ADR-SEM-001`：独立 `SemanticStore` 一致性、Outbox 撤权、对账与 PG RLS 设计 | 第 4.1 节 & `ADR-SEM-001` | `[ ] Pass  [ ] Hold` | |
| 3 | 三层单一写主矩阵（Ontology vs Runtime Binding vs Object Identity） | 第三章 | `[ ] Pass  [ ] Hold` | |
| 4 | 双权威 `EvidenceEnvelope` 验真分工与敏感计算值保护策略 | 第 4.4 节 | `[ ] Pass  [ ] Hold` | |
| 5 | 零存在性侧信道资源发现策略（废止普通视图未授权计数与派生码） | 第 4.5 节 | `[ ] Pass  [ ] Hold` | |
| 6 | 类型化指标 `formula_ast`、完整口径契约与 `OB-08` 计算器前置确认 | 第 4.6 节 | `[ ] Pass  [ ] Hold` | |
| 7 | 声明式 `manifest.json` Domain Pack 安全边界与引用防删除保护 | 第 4.7 节 | `[ ] Pass  [ ] Hold` | |
| 8 | 新增三项能力（`SemanticImpactAnalyzer` / `SemanticQualityEvaluator` / `ResourceFreshness`） | 第五章 | `[ ] Pass  [ ] Hold` | |
| 9 | 契约先行、延迟挂载 HTTP 路径及阶段 A→F 门禁式路线 | 第六、七章 | `[ ] Pass  [ ] Hold` | |
| 10 | Customer 360 重新定义的量化验收标准与五层分级测试体系 | 第八章 | `[ ] Pass  [ ] Hold` | |
