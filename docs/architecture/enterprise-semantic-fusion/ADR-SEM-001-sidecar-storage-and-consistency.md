# ADR-SEM-001: Knowledge Semantic Sidecar Storage and Consistency

**ADR 编号：** `ADR-SEM-001`  
**状态：** Proposed（待架构委员会评审签字；签字通过前禁止阶段 B 建表开发）  
**日期：** 2026-12-22  
**涉及系统：** `knowledge-sdk`（Core Store + Semantic Sidecar Store）、`openbot-vp`（只读契约消费）  

---

## 1. 背景与约束

为落地 Enterprise Semantic Foundation、Business Ontology、Terminology & Mapping、Knowledge Association、Resource Registry、Metric/Rule Registry 与 Domain Knowledge Pack（KS-01 ～ KS-12），`knowledge-sdk` 需要引入新的语义持久化模型。

同时必须严格遵守以下既有冻结与工程约束：
1. Core 数据库 Schema v6 保持生产冻结；`migration_v7.py` 中 `SCHEMA_V7_PROD_MIGRATION_AUTHORIZED = False`，未获正式书面裁决前不得执行 Schema v7 不可逆生产 DDL。
2. `/v2/spaces` 既有 20 条路由与 `m1-freeze-manifest.json` / `contracts/v21-reuse-v1` 保持 100% 兼容。
3. 语义核心模型、校验逻辑与 SQLite 存储保持零强制第三方依赖（可通过 `python3 -S` 隔离测试）；PostgreSQL 适配沿用现有可选依赖 `[postgres]`（`psycopg[binary]>=3.1,<4`）。

仅简单“另建一个数据库文件或 Schema”不足以构成完整的架构隔离方案，必须同时解决**跨存储一致性、撤权传播、单边事务失败恢复、孤立引用收敛与 PostgreSQL RLS 租户上下文一致性**。

---

## 2. 架构决策

### 2.1 存储形态：独立语义权威侧库（`SemanticStore`）

- **SQLite 部署模式**：使用独立文件（默认路径由宿主显式配置，例如 `knowledge_semantic.db`），启用 `PRAGMA foreign_keys=ON`、`PRAGMA journal_mode=WAL`、`PRAGMA busy_timeout=5000` 与进程内 `threading.RLock()`。独立维护自身的 `PRAGMA user_version`（语义侧库独立版本序列，与 Core `user_version=6` 完全解耦）。
- **PostgreSQL 部署模式**：在同一 PostgreSQL 实例中建立独立逻辑 Schema `ks_semantic`，由独立迁移表 `ks_semantic.semantic_schema_migrations` 管理演进，绝不触碰 Core `public`（或既有 Core Schema）表结构。
- **逻辑统一、物理不强求一致**：SQLite 与 PostgreSQL 实现同一抽象仓储协议 `SemanticStoreProtocol`，但允许针对各自引擎特点优化索引与约束（如 SQLite FTS5 vs PostgreSQL `tsvector`/GIN、PostgreSQL 原生 RLS）。

### 2.2 六项强制一致性与安全机制

#### 机制 1：`CoreReference`（只引不拷，读时穿透 Core 实时 ACL）
- `SemanticStore` 仅存储对 Knowledge Core 资产的不可变逻辑指针：
  `(org_id, target_kind, kb_id, doc_id, version, anchor_id, source_uri, captured_source_generation)`。
- **严禁**在 `SemanticStore` 中复制文档正文、Chunk 文本或文档/KB ACL 规则。
- **读路径 Fail-Closed 不变式**：任何涉及 Core 知识资产的查询（如 `query_knowledge_associations`、`discover_knowledge_resources`）在返回结果前，**必须实时调用 Core 的 `evaluate_policy` / 授权过滤逻辑**；因此即使在跨库异步同步延迟窗口内，已撤权文档或已归档 KB 也绝不会被越权读出。

#### 机制 2：`SemanticRevision` 与 `SourceGeneration`
- 每个语义权威对象（`OntologyObjectType`、`SemanticMapping`、`BusinessMetricDefinition`、`KnowledgeAssociation`、`KnowledgeResource`、`DomainPack`）均维护单调递增的 `semantic_revision`（严格正整数）与不可变审计时间线。
- 引用 Core 资产或外部源的记录必须显式记录 `source_generation`（与 Core `policy_generation` / 文档版本号 / 外部源代次对齐），用于快速检测过期与触发重验。

#### 机制 3：Core → SemanticStore 撤权与变更同步（复用既有 `OutboxDispatcher`）
- **不采用跨库两阶段提交（2PC）**，避免 SQLite 跨库锁死与故障悬挂。
- Core 业务变更与 `outbox_events` 写入仍在 Core 单事务内原子提交。
- 新增幂等事件处理器 **`SemanticRevocationHandler`** 注册到 Core 既有 `src/knowledge_sdk/events/outbox.py` 的 `OutboxDispatcher`：
  - 按 `event_id` 在侧库 `semantic_processed_events` 表做幂等去重；
  - 响应事件矩阵：
    - `doc.archived` / `doc.revoked` → 将对应 `KnowledgeAssociation` 与 `KnowledgeResource` 标记为 `lifecycle_status = 'revoked' | 'archived'`，并触发 `SemanticImpactAnalyzer`；
    - `doc.revised` / `doc.published` → 标记指向旧版本的关联/资源为 `stale_version`，记录最新版本提示供治理重审；
    - `acl.updated` / `rights.updated` → 递增受影响资源的 `source_generation` 并失效任何派生摘要缓存；
    - `anchor.drifted` / `anchor.orphaned` → 将依赖该锚点的知识关联标记为 `disputed / needs_reanchor`。
  - 锁顺序约束：严格遵守 `OutboxDispatcher` 既有锁序（先 `client._lock` 后 `store.lock`，最后 `semantic_store.lock`），严禁反向获取锁以杜绝死锁。

#### 机制 4：`SemanticOutbox`（侧库向外事件发布）
- 侧库内置事务表 `semantic_outbox_events`，在语义对象写操作同一事务内写入变更事件：
  `semantic.ontology.changed`、`semantic.mapping.status_changed`、`semantic.metric.revised`、`semantic.rule.revised`、`semantic.pack.installed`、`semantic.pack.rolled_back`、`semantic.association.invalidated`。
- 供 `SemanticImpactAnalyzer` 与 OpenBot 同步消费，同样保证按 `event_id` 幂等与指数退避重试。

#### 机制 5：`ReferenceReconciliation`（周期性对账与自愈）
- 提供可重入、可分页、支持按 `org_id` 隔离运行的对账任务 `reconcile_core_references(org_id, batch_size)`：
  - 核对侧库中全部 `active` 状态的 `CoreReference` 与 Core 当前状态（文档是否存在、是否已归档、最新版本是否变化、锚点是否有效）；
  - 自动修复因极端宕机、人工运维或 Outbox 死信造成的孤立引用（标记 `orphaned`）与版本漂移（标记 `stale_version`），并输出结构化对账报告写入审计日志。

#### 机制 6：单边事务失败恢复与 PostgreSQL RLS 租户一致性
- **SQLite 单边失败恢复策略**：
  - 写方向 `Core → Semantic`：由 Core `OutboxDispatcher` 重试退避 + `ReferenceReconciliation` 兜底收敛；
  - 写方向 `Semantic → Core`（例如关联创建时引用 Core `doc_id@version`）：先在 Core 只读校验目标存在且当前 Actor 有权，再写入 SemanticStore；若期间 Core 并发归档/撤权，后续 `Outbox` 与读时实时 ACL 双重兜底确保安全；
  - 若 `SemanticStore` 不可用：Core 既有文档/检索/v2 Space 服务完全不受影响，语义接口按 Fail-Closed 返回明确服务不可用错误，绝不降级放行未授权数据。
- **PostgreSQL 事务身份与 RLS 一致性**：
  - `ks_semantic` 下全部表均包含 `org_id TEXT NOT NULL` 且强制启用 `ENABLE ROW LEVEL SECURITY` + `FORCE ROW LEVEL SECURITY`；
  - 借用连接池连接时，通过与 Core 完全一致的事务包装器在单个事务内执行 `SET LOCAL app.current_org_id = ...`，确保连接归还池后租户上下文自动清空，绝无跨租户泄漏；
  - 若同一请求同时读取 Core 与 `ks_semantic`，复用同一受管事务上下文或显式校验双连接 `org_id` 一致性。

---

## 3. 备选方案对比

| 方案 | 优点 | 缺陷与否决原因 |
|---|---|---|
| **方案 A（否决）：直接向 Core v6 表新增语义表** | 单库强事务 | 直接违反 Schema v6 冻结红线，破坏 `m1-freeze-manifest` 与既有 115 Golden 兼容性，耦合度过高。 |
| **方案 B（否决）：直接推进 Core Schema v7 并合入语义表** | 减少库数量 | `SCHEMA_V7_PROD_MIGRATION_AUTHORIZED = False`，会混淆 v7 Space/Favorites 与新语义体系的审批与回滚边界。 |
| **方案 C（采纳）：独立 `SemanticStore` + Outbox 撤权 + 读时实时 ACL + 周期对账** | 零破坏冻结 Core、双引擎可独立演进、读路径 Fail-Closed、单边失败可自动收敛 | 引入异步收敛窗口（已通过读时穿透 Core 实时 ACL 消除安全风险），需要配套对账与可观测性。 |

---

## 4. 验收测试要求（阶段 B 强制通过）

1. **零侵入验证**：启用 `SemanticStore` 前后，Core 数据库 `PRAGMA user_version`、`verify_frozen` / `validate_m1_manifest.py` 与 Core 全量单元测试零改动、100% 通过。
2. **撤权与故障注入验证**：模拟 `SemanticStore` 临时写入失败 → Core 完成文档撤权/归档 → 立即发起语义资源发现（验证读时实时 Fail-Closed）→ 恢复侧库并运行 `OutboxDispatcher` 重放与 `ReferenceReconciliation` → 验证侧库状态最终 100% 收敛。
3. **PostgreSQL RLS 隔离验证**：验证跨租户查询、连接池复用场景下 `ks_semantic` 零数据泄漏。
4. **零依赖隔离验证**：SQLite 模式下全量语义存储与一致性测试在 `python3 -S` 下全部通过。

---

## 5. 评审签字

| 角色 | 意见 | 结论 | 签字 / 日期 |
|---|---|---|---|
| Knowledge SDK 架构负责人 | | `[ ] Approved  [ ] Changes Requested` | |
| OpenBot 架构负责人 | | `[ ] Approved  [ ] Changes Requested` | |
| 安全与合规评审人 | | `[ ] Approved  [ ] Changes Requested` | |
