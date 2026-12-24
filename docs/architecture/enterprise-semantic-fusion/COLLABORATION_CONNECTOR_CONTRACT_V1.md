# Knowledge SDK 外部协作与会议连接器接入契约规范（v1）

**契约标识：** `collaboration-connector-contract/v1`  
**代码实现：** `src/knowledge_sdk/connectors/contract.py`、`src/knowledge_sdk/connectors/intake.py`  
**JSON Schema：** `contracts/collaboration-connector-contract/v1/schema.json`  
**HTTP 接入端点：** `POST /v1/connectors/collaboration/webhook`（生产网关） · `POST /ui/ekf/connectors/test`（工作台测试沙箱）  
**适配平台：** 飞书（`feishu` / `feishu_minutes`）、企业微信（`wecom`）、钉钉（`dingtalk` / `dingtalk_flash`）、腾讯会议（`tencent_meeting`）、OpenBot 前端对话归档（`openbot_chat`）

---

## 一、设计原则与零入侵架构边界

Knowledge SDK 核心保持 **零第三方依赖（`dependencies = []`）**，不在内核内置各家 IM/会议厂商的私有 SDK、OAuth Token 存储或大模型 ASR 服务；而是对外提供一套与厂商解耦的 **标准化 Webhook / Intake 接入契约**：

- **外置连接器层（OpenBot 或任意独立 Connector）**：负责对接飞书、企微、钉钉、腾讯会议的 OAuth、事件回调、录音拉流与 ASR 转写，以及企业通讯录/群成员到统一 `user_id / department_ids / role_codes` 的映射。
- **Knowledge SDK 内核层**：统一完成 **HMAC-SHA256 防重放验签 → 非法凭据字段守卫 → 服务端确定性最小权限映射 → IKC 协作流水线抽取（保留 `meeting_timestamp` 原生锚点） → 保留独立 ACL 去重 → 强制人工发布门禁（Zero Auto-Publish） → 人工确认后自动激活进统一资源目录与客户全景图谱 → 反向撤权级联墓碑**。

---

## 二、标准 Webhook 鉴权与防重放协议

任意平台连接器向 `POST /v1/connectors/collaboration/webhook` 投递 JSON 载荷时，必须携带以下 5 个标准请求头：

| HTTP Header | 必填 | 说明 |
|---|---|---|
| `X-KB-Connector-Contract` | 是 | 固定为 `collaboration-connector-contract/v1` |
| `X-KB-Connector-Platform` | 是 | 平台标识（必须与 JSON body 中 `platform` 完全一致） |
| `X-KB-Connector-Timestamp` | 是 | Unix 秒级时间戳；服务端强制校验时钟偏差 `±300s` |
| `X-KB-Connector-Nonce` | 是 | 单次随机串（长度 `8–128`），服务端 `ReplayStore` 严格防重放 |
| `X-KB-Connector-Signature` | 是 | 格式 `v1=<hex>`，使用服务端共享密钥 `KNOWLEDGE_CONNECTOR_WEBHOOK_SECRET` 计算 HMAC-SHA256 |

**规范签名原文计算方法：**
```text
body_sha256 = sha256_hex(raw_request_body_bytes)
canonical   = "v1:" + timestamp + ":" + nonce + ":" + body_sha256
signature   = "v1=" + hmac_sha256_hex(KNOWLEDGE_CONNECTOR_WEBHOOK_SECRET, canonical)
```

> **Fail-Closed 安全铁律**：
> 1. 签名校验采用恒定时间比较（`hmac.compare_digest`）；缺头、超窗、签名错误或重放 Nonce 一律返回 `403` 拒绝。
> 2. 载荷递归扫描 `FORBIDDEN_CONNECTOR_KEYS`（如 `app_secret`、`access_token`、`tenant_access_token`、`cookie`、`password`、`webhook_secret`、`connection_string`、`raw_sql` 等）及 `*_secret / *_token / *_password / *_cookie / *_api_key` 后缀字段，命中即 `400 FORBIDDEN_CONNECTOR_FIELD` 拦截。
> 3. `source_deeplink` 严格校验协议白名单（`feishu://`、`wecom://`、`dingtalk://`、`tmeeting://`、`openbot://`、`kb://`、`https://`），禁止 `javascript:`、`data:`、`file:`、`http://`。
> 4. `auto_publish_requested` 若为 `true`，直接返回 `403 AUTO_PUBLISH_FORBIDDEN_FOR_COLLABORATION`；`usage_purposes` 包含 `model_training` 但缺少 `training_approval_ref` 直接拒绝。

---

## 三、服务端确定性权限映射规则（`map_collaboration_acl`）

Knowledge SDK **绝不盲信外部传入的宽松可见范围**，统一由服务端根据外部协作场景 `channel_scope` 强制映射为四级原子 ACL 与最小权限空间：

| 外部来源场景 (`channel_scope`) | 典型平台映射 | 服务端映射结果 (`core_access_level` / `access_policy_ref`) | 目标空间可见性 | 安全降级与防扩权说明 |
|---|---|---|---|---|
| `direct_message` / `private_meeting` | 1v1 私聊、个人闪记、私密会议 | `personal_only` / `subject:<owner_id>` | `personal` | **恒定收敛至仅参与者个人可见**，即使请求 `org_public` 也直接拦截 |
| `department_group` | 部门群（飞书/企微/钉钉） | 若传入 `role_codes` → `role_clearance`（`role:<roles>`）；否则若传入 `department_ids` → `department`（`dept:<dept_id>`）；均缺省 → 降级 `personal_only` | `department`（缺省降级 `personal`） | 绝不向上扩权至全员 |
| `project_group` / `internal_meeting` | 项目协同群、腾讯会议/飞书妙记内部评审会 | 优先 `role_clearance`（`role:<roles>`）→ 其次 `department`（`dept:<dept_id>`）→ 均缺省降级 `personal_only` | `department`（缺省降级 `personal`） | 遵循“角色最窄优先，缺省回落参与者个人”原则 |
| `public_announcement` | 企业公告频道 | 仅当同时满足：① `channel_scope == "public_announcement"`；② 携带 `explicit_public_approval_ref`；③ 提交主体为治理管理员，才允许映射为 `org_public`（`policy:open`） | `enterprise_public` | 任一条件缺失直接抛出 `PUBLIC_ESCALATION_FORBIDDEN_FOR_COLLABORATION` |

---

## 四、四大平台标准字段适配映射表

| 平台 | 典型事件触发 | `platform` | `event_type` | `channel_scope` | 原生锚点 (`meeting_timestamp`) |
|---|---|---|---|---|---|
| **飞书 / 飞书妙记** | 群内多选沉淀、`@OpenBot 归档`、妙记会后回调 | `feishu` / `feishu_minutes` | `message_archive` / `meeting_transcript` | `project_group` / `internal_meeting` | `timestamp_label` 或 `start_ms` + `speaker` + `feishu://...` |
| **企业微信** | 客户服务群/部门群消息转存、会话归档 | `wecom` | `message_archive` | `department_group` / `project_group` | `timestamp_label` + `speaker` + `wecom://...` |
| **钉钉 / 钉钉闪记** | 项目群结论归档、私聊备忘、闪记会后回流 | `dingtalk` / `dingtalk_flash` | `message_archive` / `meeting_transcript` | `direct_message` / `project_group` | `timestamp_label` 或 `start_ms` + `speaker` + `dingtalk://...` |
| **腾讯会议** | 会议结束 Webhook 自动拉取云录制转写 | `tencent_meeting` | `meeting_transcript` | `internal_meeting` / `private_meeting` | `start_ms / end_ms` 自动格式化为 `HH:MM:SS` + `speaker` + `tmeeting://...` |

---

## 五、反向撤权事件协议（`event_type = "revocation"`）

当外部平台发生 `message_recalled`（消息撤回）、`member_removed`（移出群组）、`employee_offboarded`（员工离职）、`meeting_access_revoked`（会议权限回收）、`channel_archived` 或 `account_binding_revoked` 时，连接器向同一 Webhook 端点发送 `event_type = "revocation"` 载荷，SDK 自动调用 `propagate_resource_revocation(tombstone=True)`，将关联资源、衍生知识及联合证据链秒级置墓碑（Fail-Closed）。

---

## 六、工作台交互式联调测试入口（View `07 生产与审核`）

开发者与联调团队可直接打开独立工作台 **`/ui` → 视图 `07 生产与审核` → 「外部协作与会议连接器接入测试台」**：
1. 一键切换 6 套预设场景（飞书群聊、腾讯会议录音转写、企业微信客户群、钉钉私聊自动收敛、反向撤权级联、含非法凭据字段拦截测试）；
2. 切换签名验真模式（有效 HMAC-SHA256 签名 / 错误签名拦截 / Nonce 重放攻击拦截）；
3. 支持直接编辑 JSON 载荷并点击 **「通过标准 Webhook 契约投递测试」**，实时查看验签结论、服务端自动映射的四级 ACL、抽取的带时间戳锚点数量；
4. 投递成功后资产自动进入上方 **「人工发布审核门禁」**，点击 **「确认准确并发布至目录」** 后可一键跳转至 **视图 `06 资源与图谱`**，验证新沉淀的会议/聊天知识已实时激活并自动关联到 `ABC Manufacturing Ltd` 客户全景知识图谱！
