# ADR-IKC-002: IKC 异步知识生产、Mode C 物化接收、多模态槽位与发布闸门

**ADR 编号：** `ADR-IKC-002`（Rev 1.1）  
**状态：** Proposed（待架构评审签字）  
**日期：** 2026-12-22  
**关联文档：** `MASTER_IMPLEMENTATION_PLAN_V3.md`（V3.1）、`ADR-SEM-001`、`ADR-EVID-003`  

---

## 1. 背景与问题

战略蓝图将 `knowledge-sdk` 升级为 **Enterprise Knowledge Infrastructure**，需要持续承接文档、表格、图片/工程图（CAD）、聊天/会议/邮件以及结构化业务数据五大类异构信息。

现有仓库基线约束：
1. Core `ingest()` 是同步入库接口；虽然已有 `contracts/ingestion_jobs.py`（乐观锁进度状态机）与 `sandbox/v21_reuse_v1/ikc.py`（内存原型），但缺少持久化的异步生产编排、Checkpoint 与死信队列（DLQ）。
2. Core 必须维持零强制第三方依赖（`dependencies = []`，`python3 -S` 可运行），明确不内置重型 OCR 引擎、VLM、ASR 或 CAD 商业解析器。
3. 严禁将 OpenBot 的 Agent Session Queue 混用为企业知识生产任务队列。

---

## 2. 架构决策

### 2.1 三阶段强分离状态机（Intake ≠ Production ≠ Publication）

1. **Intake 阶段 (`IntakeJob`)**：
   - 负责幂等接收（复用 `contracts/idempotency.py` 请求指纹）、来源登记（`SourceRecord`）、租户/空间归属校验与原始内容落盘（复用 `local_blob` 或宿主对象存储引用）；
   - 状态流：`queued -> validating -> accepted | rejected | cancelled`；
   - 前端上传后仅展示“接收成功”，**严禁展示为知识生产完成**。
2. **Production 阶段 (`KnowledgeProductionJob`)**：
   - 持久化存于独立侧库（`SidecarStore`），绑定显式 `PipelineVersion(pipeline_id, version, checksum)`；
   - 按信息形态路由至 4 条专用管线（`document` / `collaboration` / `structured_data`（含 OpenBot **Mode C 落点 A** 已脱敏物化快照同步）/ `multimodal_engineering`）；
   - 内置持久化 **Checkpoint**（记录已完成阶段与产物指纹，重启断点续跑）、**指数退避 Retry**（安全枚举 `error_code`，绝不落盘原始异常堆栈、凭证或 PII）与 **DLQ（死信队列）**；
   - 状态流：`queued -> parsing -> extracting -> deduplicating -> associating -> governance_check -> completed | failed | dlq | cancelled`。
3. **Publication 阶段 (`PublicationRecord`)**：
   - 独立于生产状态：`unpublished | partial | pending_review | published | restricted | withdrawn`；
   - **高风险 / 强合规策略**：强制启用 `whole_document_atomic_publication = True`（复用 `sandbox/v21_reuse_v1/ikc.py` 不变式），在整篇/整批治理校验全部通过前对消费端完全不可见（`Visibility.HIDDEN`）；
   - **置信与来源分级闸门**：
     - 低风险、高置信、权威制度源及通过 OpenBot `decideKnowledgePublication()` 完整 SAR 校验的 Mode C 落点 A 物化摘要可按策略自动发布（强制绑定 `source_policy_binding` 与 `usage_purposes=["agent_rag"]`）；
     - 聊天/会议/邮件提取的决策候选、**Tier 3 `Knowledge-derived Asset`**（如履约摘要、客户风险分析报告）、AI 推断关系、归属不明的 Agent 成果强制落入 `pending_review / unpublished`，**代码级禁止未经人工确认升级为企业权威知识或自动进入公共空间**，且继承上游最严 ACL 与撤权联动。

### 2.2 多模态与重型解析执行面解耦（Adapter Slot 协议）

- 沿用 `contracts/v21-reuse-v1/model-adapter.schema.json` 的安全注入哲学，在 `src/knowledge_sdk/ikc/adapters.py` 定义纯 stdlib 的解析与提取协议：
  - `DocumentParserAdapter`（默认内置纯文本/Markdown/HTML/CSV/Office；PDF/OCR 走插拔槽位）；
  - `TableStructureAdapter`（保留表头、单位、合并单元格与行列锚点）；
  - `MultimodalEngineeringAdapter`（图片/图纸/CAD 优先提取原生图层、对象、标注与尺寸元数据，不扁平化为纯图片）；
  - `CollaborationExtractorAdapter`（发言人、时间戳、议题、决策候选、行动项提取）。
- 所有重型解析器（OCR、VLM、ASR、CAD 引擎）作为独立可选 Adapter 或外部 Worker 注册，通过受控凭证句柄（`slot: / deleg: / svc:`）接入，**绝不污染 Core `dependencies = []`**。

### 2.3 资产身份、6 类去重与原生结构锚点

- 明确区分 6 类重复与演进关系：`binary_duplicate`、`content_duplicate`、`structural_duplicate`、`near_duplicate`、`version_relationship`、`semantic_similarity`。
- 同一 `KnowledgeAsset` 可挂接多个 `SourceRecord`，但**去重绝不合并不同来源的 ACL、所有权与可信等级**。
- 扩展现有 `evidence_anchors` 选择器协议以覆盖页码/段落、表格行列区间、图片/图纸边界框与会议时间戳，保障每条结构化事实均可精准回溯原文。

---

## 3. 验收要求（阶段 1 & 阶段 3 强制门禁）

1. 故障注入验证：Worker 在 `extracting` 阶段被强制中断后，重启能从 Checkpoint 幂等恢复；超过最大重试次数进入 DLQ 且错误码不含敏感信息或凭证。
2. 发布安全验证：高风险文档生产中途不可被任何检索接口读出；未经确认的聊天/会议决策候选与归属不明的 Agent 成果 100% 被阻断进入权威公共知识。
3. 零依赖验证：未安装任何第三方 OCR/VLM 包时，IKC 状态机、内置管线、去重与 SQLite 侧库全部通过 `python3 -S` 测试。
