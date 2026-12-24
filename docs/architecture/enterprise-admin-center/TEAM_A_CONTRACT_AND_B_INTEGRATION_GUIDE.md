# KnowledgeOS SDK × OpenBot 企业知识库管理中心（v2.0）Team A 交付与 Team B 联调规范

**契约版本：** `enterprise-admin-center-contract/v1`（复用并兼容 `v21-reuse-v1`）  
**Schema 与校验器：** `contracts/enterprise-admin-center-contract/v1/{schema.json,vectors.json,validate.py}`  
**核心实现包：** `src/knowledge_sdk/admin_center/{models.py,service.py,bridge.py}`  
**HTTP 接入端点：** `/v2/admin/*`、`POST /v2/bridge:tombstone`、`POST /v2/learning:feedback`  
**前端嵌入入口：** `/ui?view=admin-center&embed=1`（独立模式为 `/ui` 侧栏 **09 管理中心**）

---

## 一、M0 13 项联合契约冻结总表

| 编号 | 契约主题 | 冻结要点 | 对应实现 |
| :--- | :--- | :--- | :--- |
| C01 | 统一 KnowledgeAsset | 全局唯一 `ast_*`，统一纳管上传文档、SOP、EDEI 投影摘要、高敏指针、Agent 候选 | `admin_center/models.py` |
| C02 | 不可变主体 + 三权分立 | 禁止邮箱/部门名作主键（强制 `prn_*`）；严格分离治理权/审计权/内容读取权 | `AdminPrincipalContext` |
| C03 | 空间与 Space Steward | `enterprise` / `team` / `personal` 三类空间，绑定不可变空间治理员与配额 | `EnterpriseAdminCenterService` |
| C04 | 空间 ACL 只紧不松 | 默认继承且仅允许收紧；放宽权限必须提供显式审批号 `elevation_approval_ref` 与治理权 | `validate_acl_update` |
| C05 | `usage_purposes` 默认安全 | 默认 `["agent_rag"]`；`model_training` 默认关闭，高敏指针禁止开启训练用途 | `SpaceACLPolicy` |
| C06 | 发布态 × 新鲜度正交 | `draft/reviewing/published/archived` 与 `fresh/stale/expired` 正交；Agent 候选 100% 不可直发 | `KnowledgeAsset` |
| C07 | 批量入库与精确去重 | `/v2/admin/ingest/batches` 幂等键、单文件重试、SHA-256 精确去重（保留独立 ACL） | `submit_batch_ingest` |
| C08 | EDEI Bridge Tombstone 屏障 | `POST /v2/bridge:tombstone` 校验 HMAC/防重放/`policy_generation`，先逻辑撤权屏障再异步清缓存 | `EDEIBridgeAdapter` |
| C09 | 分层错误码与零侧信道 | 跨租户与无权对象返回统一结构，不泄露数量、存在性或敏感字段 | `ErrorCodeTaxonomy` |
| C10 | 管理指标统一数据字典 | `/v2/admin/overview`、`/v2/admin/capacity`、`/v2/admin/metrics/growth`（7d/30d/90d 真数据） | `get_overview/capacity/growth` |
| C11 | 持续治理与运营闭环 | 近似重复/冲突/零命中仅生候选单（严禁自动删）；离职批量交接撤权；空间迁移权限影响预检 | `detect_governance_candidates` |
| C12 | 前端嵌入安全契约 | `?embed=1` 自动隐藏跨租户切换与独立侧栏；浏览器不保存密钥；通过 OBO 签名头透传 | `workbench.js` / `ekf_workbench.js` |
| C13 | 可测量 SLA 与 13 项故障门禁 | 元数据可见 ≤5s、ACL 生效 ≤10s、容量聚合分钟级；覆盖全部 13 类撤权故障注入用例 | `tests/ekf/test_admin_center_m0_m4.py` |

---

## 二、Team B（OpenBot）联调接口清单

### 1. Control Tower 与企业端消费入口（M1 / M2）
- `GET /v2/admin/overview`：返回空间数、资产分布、待审批候选、墓碑屏障状态、SLA 指标，供 OpenBot `enterprise-overview-surface.ts` 的「认知与合规总览」卡片直接消费。
- `GET /v2/admin/spaces` / `POST /v2/admin/spaces` / `PUT /v2/admin/spaces/{space_id}/acl`：统一空间与只紧不松 ACL 管理。
- `GET /v2/admin/assets` / `POST /v2/admin/ingest/batches` / `POST /v2/admin/ingest/batches/{batch_id}/retry`：与员工端「知识宇宙」共享同一 `asset_id` 与正式版本。
- `GET /v2/admin/capacity` & `GET /v2/admin/metrics/growth?days=30`：真实存储/文档/切片/配额水位、僵尸候选单与 7d/30d/90d 增量采纳曲线。
- `POST /v2/learning:feedback`：接收 OpenBot `task-outcome` 采纳反馈（`adopted` / `cited` / `dismissed` / `stale_flagged`），实时驱动采纳效能曲线。
- `POST /v2/admin/governance/handover`：对接 OpenBot 离职/调岗事件，完成资产批量交接与一键撤权（`policy_generation++`）。

### 2. EDEI 撤权推送与 Mode C 落点 B 闭环（M3 / M4）
- 端点：`POST /v2/bridge:tombstone`
- 必传请求头：
  - `X-Bridge-Timestamp`（Unix 秒，±300s 时间窗）
  - `X-Bridge-Nonce`（16–128 位唯一防重放随机数）
  - `X-Bridge-Signature`（`v1=HMAC_SHA256(KNOWLEDGE_BRIDGE_WEBHOOK_SECRET, "{timestamp}\n{nonce}\n" + raw_body)`）
  - `X-Tenant-Id`（须与载荷 `tenant_id` 严格一致，不一致按跨租户伪造直接拦截）
- 语义保证：
  1. 先执行逻辑撤权屏障（`tombstoned=true`、`policy_generation` 递增、派生资产级联失效、立即阻断检索与 Evidence 消费），再进入异步索引/缓存清理队列。
  2. 重复 `event_id` 幂等返回；乱序/旧 `policy_generation` 拒绝回退；任何包含 `confidential_smiles`、`api_key` 等敏感原值字段的载荷直接 Fail-Closed 拦截。
  3. 记忆防泄漏协同接口 `GET /v2/admin/bridge/memory-guard?asset_id=...` 返回 `allowed: false, reason_code: "sensitive_evidence_blocked"`，与 OpenBot `cogniweave-agent-adapter.ts` 形成跨服务双保险。

### 3. 前端嵌入（OpenBot 企业端）
- 嵌入 URL：`<KNOWLEDGE_OS_ORIGIN>/ui?view=admin-center&embed=1`
- 嵌入态自动收起独立导航与本地演示身份切换器，仅保留当前租户治理工作区，并通过宿主网关透传 OBO 签名头。
