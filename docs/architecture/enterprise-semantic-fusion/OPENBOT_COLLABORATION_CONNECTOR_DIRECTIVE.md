# OpenBot 执行团队专项实施指令：外部协作软件连接器与前端机器人自动化入库联调规范

**指令编号：** `OB-EKF-COLLAB-DIRECTIVE-V1.0`  
**发往团队：** OpenBot 研发与前端/连接器执行团队（`flykingvip-cloud/openbot-vp`）  
**协同基线：** 承接 `OB-EKF-IMPL-PLAN-V3.1`（特别是阶段 1–3 与 `OB-02 / OB-03 / OB-06`），对接 `knowledge-sdk`（`v1.2.0` + `enterprise-knowledge-formation-contract/v1`）  
**最终目标：** 让用户在飞书、企业微信、钉钉、腾讯会议、云文档、邮件/工单以及 OpenBot 前端机器人日常工作流中，**无需手动复制粘贴或跨系统搬运**，即可将高价值沟通结论、会议录音转写与工作成果，按严格权限边界与人审门禁**无缝自动化沉淀至 Knowledge SDK**，并完成双仓端到端联调验收。

---

## 一、核心原则与双端唯一边界（执行前必读）

1. **连接器一律外置在 OpenBot，绝不侵入 Knowledge SDK 内核**
   - **OpenBot 端主责**：飞书 / 企微 / 钉钉 / 腾讯会议 / 飞书妙记 / 钉钉闪记 / 邮箱 / 云文档 / 工单 / ERP 等第三方软件的 OAuth、Webhook 事件订阅、音视频拉流与 ASR 转写、组织通讯录与群成员身份映射、前端机器人快捷交互卡片、脱敏与 `FORBIDDEN_FIELDS` 守卫。
   - **Knowledge SDK 端主责**：接收 OpenBot 推送的标准化知识入库载荷，统一完成异步构建（IKC 4 类流水线 + 检查点 + 脱敏 DLQ）、四级原子 ACL 执行、保留独立权限去重、结构化锚点存储、**强制人工发布门禁（Human Gate）**、统一资源目录注册、跨源图谱成网、防篡改引用与撤权级联墓碑。
2. **禁止“全量盲抓”与“跳过人审自动发布”**
   - 不允许将企业所有闲聊群聊无过滤全量灌入正式知识库（极度污染检索信噪比并引发隐私泄露）。
   - 所有来自聊天记录、会议录音转写、AI 摘要、机器人成果的候选知识，**一律禁止自动进入企业公共库或自动激活对 Agent 可见**，必须经过归属权校验与人工确认门禁（可在 IM/OpenBot 卡片内一键确认，底层调用 SDK `publish_asset`）。
3. **安全与隐私红线（沿用 `OB-EKF-IMPL-PLAN-V3.1`）**
   - 任何发往 Knowledge SDK 的载荷必须先经过 `controlled-data-bridge-guard.ts`（`FORBIDDEN_FIELDS` 守卫），严禁携带 `token / appSecret / cookie / password / webhook_secret / connection_string / raw_sql` 等凭据或物理连接信息。
   - 严禁通过机器人身份（如已废除的 `canReadViaRobotBinding`）绕过真实用户 ACL 写入或读取私密空间；全程执行 `User ∩ Agent` 权限交集与稳定 `user_id`（`issuer + sub`）。

---

## 二、覆盖的全域软件连接场景与优先级排期

OpenBot 需通过统一的 **`OB-02 Connect Center` 连接器框架** 抽象多类外部软件接入，统一产出标准化入库事件，按以下 ROI 优先级分批交付：

| 优先级 | 软件类别 | 目标接入软件 | 触发与自动化采集方式 | 对应 SDK IKC 流水线 (`pipeline_kind`) |
|---|---|---|---|---|
| **P0（首期必做）** | **音视频与会议系统** | 腾讯会议、飞书妙记、钉钉闪记（预留 Zoom / Teams） | 会议结束 Webhook 自动触发 → 拉取转写文本（或调用 OpenBot 侧 ASR 转写录音）+ 参会人名单 + 发言人与时间戳 → 抽取决议/待办候选 → 向主持人推送确认卡片 | `collaboration` |
| **P1（首期必做）** | **IM 协作软件与前端机器人** | 飞书、企业微信、钉钉、OpenBot 前端对话窗口 | ① 聊天内多选消息点击 **「沉淀到知识库」**；② 群聊 `@OpenBot 归档本段结论`；③ OpenBot 前端对话生成的方案/调研报告点击 **「一键归档」** | `collaboration` / `document` |
| **P2（二期扩展）** | **云文档、邮件与工单** | 飞书云文档、钉钉文档、企微文档、企业邮箱、Jira / 禅道 / 客服工单 | 文档发布/更新事件、指定归档邮箱转发、工单结案回调自动增量同步，并同步文档协作者/项目组成员权限 | `document` / `collaboration` |
| **P2（按需开启）** | **定向业务群自动监听** | 明确开启授权的项目交付群 / 客户服务群 | 仅对管理员显式授权的白名单群监听关键消息流，按窗口聚合降噪 + 自动脱敏 + 群级 ACL 隔离，仍需人审发布 | `collaboration` |
| **已有协同（延续）** | **企业业务与工程软件** | ERP（用友 T+ 等）、CRM、PLM/CAD、MES | 严格延续既有架构：脱敏对象画像走 Mode C 落点 A（`structured_data`）；高敏实时明细走 Mode B/C 落点 B 虚指针（不落盘向量库）；CAD 工程图纸走 `multimodal_engineering` | `structured_data` / `multimodal_engineering` / 虚指针注册 |

---

## 三、OpenBot 前端与连接器端具体实现要求

### 3.1 前端机器人无缝交互（用户体验闭环）
1. **IM 内原生轻量卡片（飞书 / 企微 / 钉钉）**：
   - 用户触发「沉淀到知识库」或 `@OpenBot 归档` 后，机器人即时回复一张交互卡片，展示：
     - **提炼摘要与原话片段预览**（支持微调标题）；
     - **默认最小权限范围**（自动继承当前群组/参会人/部门 ACL，用户只能收窄或选择个人库，无管理员权限禁止选企业公共库）；
     - **异步构建进度回显**（调用 SDK `get_production_status`，展示 `queued → parsing → extracting → pending_review`，严禁提交即误报“已入库生效”）。
2. **会后主持人「一键审定发布」闭环**：
   - 会议录音转写并送入 SDK IKC 生成待审记录后，OpenBot 通过机器人私信向会议主持人发送确认卡片（列明抽取的会议决议、待办、参会人可见范围及录音时间戳回放链接）。
   - 主持人点击 **「确认准确并发布」** → OpenBot 携带主持人真实身份签名调用 SDK `publish_asset`，知识秒级进入统一资源目录与客户全景图谱；点击 **「退回/丢弃」** 则拒绝发布，零污染正式库。
3. **OpenBot 前端对话窗与工作台（`OB-03` / `OB-06`）**：
   - 在前端机器人对话结果下方提供 **「沉淀为知识」** 动作：强制校验 `ownership_verified`（归属权不明或含未核验外部推测内容禁止直入公共空间），统一走 SDK 人工审核门禁。
   - 在 `OB-06 Knowledge Operations` 聚合展示所有待审的聊天沉淀、会议纪要与 Tier 3 衍生资产，支持批量复核与查看死信队列（DLQ）脱敏错误码。

### 3.2 连接器层标准化适配（OpenBot 侧完成脏活累活）
1. **音视频转写（ASR）前置在 OpenBot / 独立服务侧**：
   - Knowledge SDK 核心保持零外部依赖，不内置大模型 ASR；OpenBot 连接器优先拉取平台原生转写（腾讯会议云录制转写 / 飞书妙记 / 钉钉闪记），无原生转写时由 OpenBot 调用可配置 ASR 适配器产出带**发言人 + 起止毫秒时间戳**的结构化分片再推送至 SDK。
2. **身份与权限自动翻译（极关键）**：
   - 借助 OpenBot 同步的企业通讯录与 SDK 的 **SCIM / OIDC** 身份体系，将各平台的 `open_id / union_id / chat_id / meeting_participants` 统一映射为 SDK 认可的稳定 `user_id`、`department_ids`、`ancestor_department_ids` 与四级 ACL（`org_public / department / role_clearance / personal_only`）。
   - **默认最小权限原则**：
     - 1v1 私聊 / 个人会议录音 → 默认映射为 `personal_only`（仅参与者可见）；
     - 部门群 / 项目群 / 内部评审会 → 默认映射为 `department` 或指定参与成员/角色集合（如 `role:sales,finance`）；
     - 严禁未经显式审批将群聊或会议内容默认设为 `org_public`。

---

## 四、与 Knowledge SDK 的标准化入库与撤权联调契约

OpenBot 通过扩展 `src/knowledge/adapter/client.ts`（HMAC-SHA256 签名 + 防重放 `X-KB-Timestamp` / `X-KB-Nonce` + 稳定 `IdentityContext` + 正整数 `policy_generation`）调用以下标准化接口完成闭环：

### 4.1 自动化提交入库（`submit_intake`）标准载荷规范
每次自动化导入必须提供幂等键与原生结构化锚点（保证重试不产生重复脏数据、引用可精确定位回原软件）：

```json
{
  "tenant_id": "demo-org",
  "idempotency_key": "feishu:chat_oc_9a2f:thread_om_71b8:v1",
  "pipeline_kind": "collaboration",
  "origin_kind": "collaboration_memory",
  "source_system_id": "feishu_im",
  "external_id": "om_71b8c9d0e1",
  "media_type": "application/json",
  "owner_id": "user:u_zhangsan",
  "ownership_verified": true,
  "target_space_visibility": "department",
  "access_policy_ref": "role:sales,finance",
  "policy_generation": 4,
  "usage_purposes": ["agent_rag"],
  "auto_publish_requested": false,
  "metadata": {
    "source_platform": "feishu | wecom | dingtalk | tencent_meeting",
    "channel_or_meeting_id": "mtg_2026_q3_abc_review",
    "title": "ABC 制造 Q3 应收账款评审会决议",
    "related_entity_refs": ["c360_customer_abc"],
    "freshness_model": "collaborative_evolving",
    "source_deeplink": "https://meeting.tencent.com/p/redacted-logical-ref"
  },
  "structured_segments": [
    {
      "speaker_id": "user:u_cfo_li",
      "unit_kind": "decision_candidate",
      "text": "客户方财务总监确认在验收签字后 15 日内支付 Q3 第二批货款。",
      "anchor": {
        "anchor_kind": "meeting_timestamp",
        "locator": {
          "meeting_id": "mtg_2026_q3_abc_review",
          "start_ms": 1425000,
          "end_ms": 1468000,
          "speaker_id": "user:u_cfo_li"
        }
      }
    }
  ]
}
```

> **载荷约束**：
> - 严禁携带任何原始音频二进制大文件直接塞进 Sidecar JSON（原始录音留存对象存储/原平台，只传结构化转写片段与逻辑锚点引用）；
> - `usage_purposes` 默认仅 `["agent_rag"]`，**严禁默认附带 `model_training`**；
> - `auto_publish_requested` 必须恒为 `false`，所有自动采集内容统一经 SDK 人审门禁确认后激活。

### 4.2 状态轮询与人工确认发布（`get_production_status` → `publish_asset`）
1. OpenBot 提交后获得 `job_id`，通过 `get_production_status` 跟踪阶段（`queued → parsing → extracting → deduplicating → associating → pending_review / dlq`），将真实阶段同步渲染到 IM 卡片和 `OB-03`。
2. 当用户在 IM 确认卡片或 `OB-06` 点击「确认发布」时，OpenBot 以**审批人真实身份**调用 `publish_asset(publication_id, reviewer_id, review_note)`：
   - SDK 自动激活对应 `EnterpriseKnowledgeResource`；
   - 若载荷中关联了 `related_entity_refs`（如 `c360_customer_abc`），自动建立跨源 `KnowledgeRelation` 图谱边，使前端机器人后续提问“ABC 客户回款风险”时即可融合合同、ERP 与本次会议决议。

### 4.3 反向权限同步与撤权级联（必须实现，不可遗漏）
当外部软件发生以下任一权限收缩事件时，OpenBot 连接器必须在秒级调用 SDK **`propagate_resource_revocation(tombstone=true)`** 并推进 `policy_generation`：
- 员工离职或调岗（通过通讯录事件同步至 SDK SCIM/身份层）；
- 成员被移出保密项目群或私密会议访问列表；
- 飞书/企微/钉钉原消息被撤回/删除、云文档取消共享或会议录制被删除/回收权限；
- OpenBot 侧对应连接器账号（`AccountBinding`）被吊销。

---

## 五、双仓联调测试与验收门禁（完成以下 6 项方可上线）

OpenBot 团队完成开发后，与 Knowledge SDK 团队按以下 6 个端到端场景开展联合验收（仅允许使用脱敏/合成测试数据）：

1. **会议自动回流闭环（P0）**：模拟腾讯会议 / 飞书妙记结束回调 → OpenBot 拉取转写并调用 `submit_intake` → 主持人收到确认卡片（此时普通 Agent 检索**不可见**）→ 主持人点击确认触发 `publish_asset` → 授权参会人提问可命中该决议并带 `meeting_timestamp` 精确锚点。
2. **IM 显式沉淀与保留权限去重（P1）**：在模拟飞书/企微群中多选消息点击沉淀 → 另一部门以不同 ACL 重复提交相同纪要片段 → 验证 SDK 建立去重关联且**双方独立 ACL 互不覆盖、互不越权可见**。
3. **零侧信道越权防线**：未参会/不在群内的低权限用户向前端机器人提问该会议/聊天结论 → 验证返回空结果且**不泄露“存在受限会议记录”或排除计数**。
4. **归属权与人工门禁防线**：机器人自动总结的未确认衍生内容 / 归属不明内容，验证 **0 条** 自动发布至公共库，全部停留在待审队列。
5. **反向撤权级联 Fail-Closed**：模拟撤回源消息 / 吊销会议权限 / 移出群成员 → OpenBot 推送 `propagate_resource_revocation(tombstone=true)` → 验证该知识在 SDK 检索、图谱与双权威联合证据包中立即失效拦截。
6. **守卫与异常容错**：注入含 `appSecret / token / cookie` 的测试载荷 → 验证 100% 在离开 OpenBot 前被 `FORBIDDEN_FIELDS` 拦截；注入畸形报文 → 验证进入 SDK 脱敏 DLQ 且 OpenBot 前端卡片清晰提示脱敏错误码、不死循环重试。
