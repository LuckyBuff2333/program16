# ADP 调用逻辑

## 主流程

```mermaid
flowchart TD
    A[Jira 号] --> B[查附件]
    B -->|无| X1[跳过]
    B -->|有| C[拼消息]
    C --> D[ADP 分析<br/>按通道分派]
    D --> E{有报告?}
    E -->|否| F[续接 2 轮]
    F -->|有| G
    F -->|仍无| W[分析失败]
    E -->|是| G[提取字段]
    G --> H[下载 HTML]
    H --> I[上传附件]
    I --> J[本地保存]
    J --> K[写飞书]
    K --> L[返回前端]
    X1 --> L
```

## 失败分支

```mermaid
flowchart LR
    A[无附件] --> Z[无法分析]
    B[无日志] --> Z
    C[无返回] --> Y[连接异常]
    D[无报告] --> W2[分析失败]
    E[步骤异常] --> V[失败快照]
```

| 分支 | fail_type |
|---|---|
| 无附件 / 无日志 | 输入质量问题 |
| 无返回 | ADP连接超时或网络异常 |
| 无报告 | 报告未产出 |
| 460502 输出内容安全拦截 | 同会话发脱敏继续指令，最多 2 次；仍失败才标分析失败 |
| 步骤异常 | `处理异常: xxx` |
| 写表失败 | 飞书写入失败 |

## 接口总览（本项目封装的 HTTP 接口）

| 端点 | 用途 |
|---|---|
| `POST /api/test/adp_single` | 单条 |
| `POST /api/test/adp_batch` | 批量 |
| `POST /api/test/adp_lookup` | 查表（接 `/api/jobs`） |
| `POST /api/test/adp_enrich` | 补全描述/时间 |
| `POST /api/test/adp_lookup/stop` | 停止 |
| `GET /api/test/adp_report` | 看完整报告 |

## ADP 调用通道（SSE 流式）

ADP 调用统一走 SSE 流式通道：应用密钥 `AppKey`（放 body 内）+ `POST /adp/v2/chat`，支持流式增量进度（`text.delta`）、30s 心跳保活与同会话续接（复用 `ConversationId`）。

> 历史背景：曾一度切到 MCP 网关通道（`app_id` + 企业级 API Key），原因是新应用 `app_id=2132302754952427009` 的 `AppKey` 一直报 `4505004 应用密钥无效`。事后定位到真实原因是 **配置里的 AppKey 末位字符转录错了**（配置写 `…ABUrtA`，控制台实际是 `…ABUrtB`，仅差 1 个字符）。修正后 SSE 通道实测可用，MCP 通道已于 2026-12-18 移除（相关代码与配置项一并删除；MCP 专用技能 `tools/skills/log-review-pan-scan` 保留不动）。

> 2026-12-17 应用切换：ADP 应用已更换为 `app_id=2133391435256404929` 并重新下发 AppKey，SSE 通道实测鉴权通过且完整往返正常（`response.completed` status=success）。平台此次为「新增密钥」而非「吊销旧密钥」：旧 AppKey 与旧 `app_id` 实测均仍可用。

排查踩坑结论（避免重复走弯路）：

- AppKey 是 **128 字符长串**，从控制台「应用调用 → 复制」取出后，人工转录极易在末位写错；平台鉴权第一步就判无效并直接终止请求，**后续 body 字段根本不会被读取**，所以加 `AppId` / `ApiKey` / `SpaceId` 等任何参数组合都无效。
- AppKey 与 `ConversationId` **无需配套**：随机生成的会话 ID 与应用真实会话 ID 配同一把 AppKey 均能通过鉴权。
- AppKey 与企业级 API Key **互不通用**：AppKey 只能放 SSE 的 `body.AppKey`，API Key 只能做 `Authorization: Bearer`，互换分别得 `4505004` 和 HTTP 401 `invalid api-key`。API Key 现仅供 traceid 取证技能的只读查询使用，配置项为 `adp.api_key`。
- 官方工具 `describe_app_id_by_app_key` 可反查 AppKey 归属的 `app_id`，是判断密钥真伪的可靠手段。

## 迟到报告检测（首轮无报告时的补报告策略）

适用场景：**首轮**（首次调用，非续接轮）SSE 流转正常结束，但正文超过 500 字且没有可下载的 HTML 报告。此时平台往往已把结论说完，只是没把报告文件传上来，需要再戳一下。

### 触发条件（同时满足）

| 条件 | 说明 |
|---|---|
| 首轮调用 | 传入了 `conversation_id` 的续接轮不触发（续接决策统一由外层 `run_adp_single` Step 3.3 负责） |
| 流耗时 > 300s | 短流说明连接异常中断，不是“报告迟到” |
| 正文 > 500 字 | 排除空跑 |
| 无可下载报告 | 正文无 `agent.adp-cos.com`、`file_urls` 里无 `.html` |
| 非致命错误 | `FATAL_ERROR_CODES` 直接终止 |
| 非 460502 | 内容安全拦截交外层发脱敏续接话术（见下） |

### 两轮策略

| 轮次 | 等待 | 发送内容 | 目的 |
|---|---|---|---|
| 第 1 轮 | `adp.late_report_wait`（默认 120s） | 续接话术 `LATE_REPORT_CONTINUE_PROMPT`（同会话） | 让平台基于已有上下文直接补报告，**不重拉附件、不重复整轮推理** |
| 第 2 轮 | `adp.late_report_wait2`（默认 300s） | 全量重发原始消息 | 兜底：第 1 轮话术没产出时，保证报告最终能落地 |

轮数由 `adp.late_report_max_rounds`（默认 2）控制。第 1 轮拿到报告即结束；第 1 轮无新内容也会继续第 2 轮兜底。

### 460502 不在本层处理

输出内容安全拦截（460502）**由外层 `run_adp_single` 发脱敏续接话术**（`CONTENT_SAFETY_CONTINUE_PROMPT`）处理。本层若参与，会把被拦截的原文再送一遍，大概率再次触发拦截，还白白重跑一整轮推理。

### 历史案例：VCU-526902 单条耗时 50.7 分钟

改造前内层用 `payload2 = dict(payload)` **全量重发原始消息**，导致平台重新拉附件、重复整轮推理（339 万 input token）：

| 阶段 | 耗时 | 说明 |
|---|---|---|
| 首轮 SSE 流 | 1431.8s（23.9 分钟） | 平台推理，与 `total_token_latency` 完全一致 |
| 空等 | 300s | 固定 `wait_sec = 300` |
| 内层全量重发 | 1311s（21.9 分钟） | 同一份日志被完整分析了两遍 |
| **合计** | **3044s（50.7 分钟）** | 报告还因中途拦截降级成 `report_degraded` |

改造后走“续接话术”快路径，预期从 50.7 分钟降到 27~30 分钟（省下重复推理 + 180s 空等）；续接话术没产出时回退全量重发兜底，行为不比改造前差。

## ADP 平台原生接口（v2，SSE 旧方案）

调用的是腾讯混元大模型知识引擎（LKE）的 ADP 平台接口，**不是本项目封装的接口**。

> 本节描述的是 SSE 流式链路，即当前唯一链路。

### 协议与端点

| 项 | 值 |
|---|---|
| 协议 | **HTTPS**（HTTP/1.1 长连接，承载 SSE 流） |
| 方法 | **POST** |
| 端点 | `https://wss.lke.cloud.tencent.com/adp/v2/chat` |
| 链接类型 | **长链接**（SSE 流式响应，单次分析 5~45 分钟不等） |
| Content-Type | `application/json` |
| 认证方式 | **Body 内携带 `AppKey`**（不是 Header Bearer Token）；取值 `config/config.yaml` 的 `adp.app_key` |
| 总超时 | 3600s（`adp.timeout` 配置） |
| 连接超时 | 30s |
| 单段读超时 | 180s（`adp.sse_read_timeout` 可覆盖；任意相邻两个 SSE 事件间隔不得超过该值，否则 `httpx.ReadTimeout`） |

> 注意：域名是 `wss.lke.cloud.tencent.com`，但协议是 **HTTPS**，不是 WebSocket（命名带 `wss` 只是历史原因）。

### 入参（Request Body，JSON）

| 字段 | 类型 | 必填 | 值 / 说明 |
|---|---|---|---|
| `RequestId` | string | ✅ | 32 位小写 hex（`uuid4().hex[:32]`），本次请求唯一 ID |
| `ConversationId` | string | ✅ | 32 位小写 hex（`uuid4().hex[:32]`），会话 ID（Agent 沙箱绑定） |
| **`AppKey`** | string | ✅ | **从 `config.yaml` 的 `adp.app_key` 读取**（平台分发的密钥，128 字符；末位字符须与控制台复制值完全一致） |
| `VisitorId` | string | ❌ | 用户标识，默认 `jira_analysis_user` |
| `Contents` | array | ✅ | 消息列表，固定传 1 条：`[{"Type": "text", "Text": "<拼好的 prompt>"}]` |
| `Incremental` | bool | ❌ | 固定 `true`（增量推送文本片段） |
| `Stream` | string | ❌ | 固定 `"enable"`（开启 SSE 流） |
| `StreamingThrottle` | int | ❌ | 固定 `5`（节流系数） |

### 请求示例

```json
POST https://wss.lke.cloud.tencent.com/adp/v2/chat
Content-Type: application/json

{
  "RequestId": "9f3e2a1b7c4d8e6f9a0b1c2d3e4f5a6b",
  "ConversationId": "1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d",
  "AppKey": "<128 字符应用密钥，取自 config.yaml 的 adp.app_key>",
  "VisitorId": "jira_analysis_user",
  "Contents": [
    {"Type": "text", "Text": "JIRA号 VCU-554052，描述: 音效模式 STR 后未能记忆..."}
  ],
  "Incremental": true,
  "Stream": "enable",
  "StreamingThrottle": 5
}
```

### 响应（SSE 流）

- 格式：标准 SSE，每行 `data: {json}\n\n`
- 终止符：`data: [DONE]\n\n`（收到后正常关闭连接）
- 每个事件 JSON 通用字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `Type` | string | 事件类型（见下表） |
| `Timestamp` | int | 毫秒时间戳（用于计算 `start_ts` / `end_ts`） |

#### 已知事件类型

| Type | 关键字段 | 用途 |
|---|---|---|
| `response.created` | `TraceId` / `trace_id` / `ConversationId` | 响应开始，提取 `trace_id` + `start_ts` |
| `text.delta` | `Text` | 增量文本片段（latin-1 → UTF-8 修复后拼接） |
| `text.replace` | `Text` | 替换整段（一般是最终的 closeout JSON） |
| `content.added` | `Content.Type=file` + `Content.File.{FileName,FileUrl}` | 文件产物（HTML 报告、附件） |
| `heartbeat` | - | 保活心跳（平台侧发出） |
| `message.processing` / `message.done` / `message.added` | `Message` | Agent 工具调用过程（仅记录，不解析） |

### 报告链接的两种域名

| 域名 | 格式 | 认证 | 备注 |
|---|---|---|---|
| `agent.adp-cos.com/.../<file>?q-signature=...` | COS CDN 直签 URL | **无需**（签名在 query 里） | 100% 可直接 GET |
| `lke.cloud.tencent.com/s/<short_id>` | LKE 分享短链 | **无需**（302 → COS 签名 URL） | 有 TTL，分析完 30 分钟内仍可访问 |
| `sandbox.adp.cloud.tencent.com/files?path=...` | 沙箱内文件 | **需要 directory token**（app_key 不行） | 本代码不用 |

### 关联的辅助端点

| 端点 | 协议 | 用途 | 认证 |
|---|---|---|---|
| `https://dpportal.apps.saic-gm.com/api/logAnalysis/attachments` | HTTPS POST | 查 Jira 附件列表（Body：`{"jiraKey": "<Jira号>"}`） | Header `X-API-Key: {attach_api_key}` |
| `https://sandbox.adp.cloud.tencent.com/files?path=...` | HTTPS GET | 沙箱内文件访问 | 需 directory token（本项目不用） |

## 接口入参说明（本项目封装的 HTTP 接口）

### 1. `POST /api/test/adp_single` —— 单条分析（SSE）

**Body（JSON）：**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `bugid` | string | ✅ | Jira 号，如 `VCU-554052` |

**示例：**
```json
{ "bugid": "VCU-554052" }
```

**行为：**
- 自动查 Jira 补全 `description` + `trigger_time`（`description` 为空时用 `summary` 兜底）
- 调用 ADP v2 SSE 分析 → 提取字段 → 下载 HTML → 上传飞书附件 → 写回多维表格
- **响应类型：`text/event-stream`**，事件格式 `{type, step, status, ...}`
- 事件类型：`step`（实时步骤：`jira_info`/`attachments`/`adp_analysis`/`extract`/`download_report`/`write_feishu`）、`keepalive`（30s 心跳）、`done`（最终结果）

### 2. `POST /api/test/adp_batch` —— 批量分析（SSE）

**Body（JSON）：**

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `items` | array | ✅ | - | 待执行项列表 `[{bugid, description?, trigger_time?}]` |
| `batch_size` | int | ❌ | **6** | 每批并发数（TPM 上限翻倍后默认） |
| `continuous` | bool | ❌ | false | `true`=连续执行所有批；`false`=只跑第一批 |

**示例：**
```json
{
  "items": [
    {"bugid": "VCU-554052", "description": "OTA升级失败", "trigger_time": "2026-06-04 03:00:00"},
    {"bugid": "VCU-495999"}
  ],
  "batch_size": 6,
  "continuous": true
}
```

**行为：**
- 自动去重（排除同来源已执行的 Jira）
- `description`/`trigger_time` 为空时回查 Jira 补全
- 按 `batch_size` 切批并发执行
- **响应类型：`text/event-stream`**，事件：`start`/`dedup`/`batch_start`/`batch_done`/`keepalive`/`done`

### 3. `POST /api/test/adp_lookup` —— 查表执行（SSE）

**Body（JSON）：**

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `mode` | string | ❌ | `manual` | `manual`=手动传 bugids；`auto`=从多维表格自动捞未执行的 |
| `bugids` | array | mode=manual 时必填 | - | Jira 号列表 |
| `limit` | int | ❌ | 10 | auto 模式下每次最多取几条 |
| `batch_size` | int | ❌ | **6** | 并发数（TPM 上限翻倍后默认） |

**示例：**
```json
{ "mode": "auto", "limit": 10, "batch_size": 6 }
```
```json
{ "mode": "manual", "bugids": ["VCU-554052", "VCU-495999"] }
```

**行为：**
- 从 ADP 多维表格读取记录，补全描述/时间
- 2 并发执行，失败自动重试 1 次
- 写回多维表格
- **响应类型：`text/event-stream`**

### 4. `POST /api/test/adp_enrich` —— 批量补全字段（JSON）

**Body（JSON）：**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `bugids` | array | ✅ | Jira 号列表 |

**示例：**
```json
{ "bugids": ["VCU-554052", "VCU-495999"] }
```

**行为：**
- 5 并发回查 Jira，补全 `description` + `trigger_time`
- **响应类型：普通 JSON**：`{ok, data: [{bugid, description, trigger_time, error?}], message}`
- 用于 Excel 导入后批量补全缺失字段

### 5. `POST /api/test/adp_lookup/stop` —— 停止批量任务（JSON）

**Body：** 无（空 body）

**行为：**
- 设置全局 `stop_event`，正在运行的 `adp_batch` / `adp_lookup` 会在下一次循环前终止
- **响应类型：普通 JSON**

### 6. `GET /api/test/adp_report` —— 查看完整报告（文件流）

**Query：**

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `jira_key` | string | ✅ | Jira 号 |

**示例：**
```
GET /api/test/adp_report?jira_key=VCU-554052
```

**行为：**
- 读取 `docs/adp_results/{KEY}/{KEY}_full_analysis.md` 并返回
- **响应类型：`text/markdown`**（`FileResponse`）
- 前端点「查看完整报告」时按需拉取，避免把全文塞进 SSE

## 通用约定

- **SSE 事件格式**：每行 `data: {json}\n\n`，JSON 中至少含 `type` 字段
- **JSON 响应格式**：统一 `{ok: bool, data: any, message?: string}`，走 `_ok()` / `_fail()`
- **Jira 号规范**：所有 `bugid` 均经 `.strip()` 处理，大小写敏感
- **描述字段截断**：`description` 最多取 500 字符（避免 ADP 上下文超限）
- **触发时间**：由 `jira_client.extract_trigger_time_from_issue` 三级优先级提取（优先级见 timestudy 文档）

## 文件落点

```
docs/adp_results/{KEY}/
  ├─ {KEY}_full_analysis.md   成功：完整报告
  ├─ {KEY}_raw_data.json      原始数据
  └─ {KEY}_fail_{时间}.md     失败：快照
reports/adp/{KEY}/*.html      HTML 原件
飞书多维表格                  6 字段 + 报告附件
```

## 关键点

- 预览只回 2000 字，全文靠 `report_path` / `adp_report` 打开；
- 报告链接是附件字段，必须 `file_token`；
- SSE 超时 3600s、心跳 30s、无报告且流超 5 分钟续接 2 轮（各 5 分钟）。
- 460502 输出内容安全拦截：自动在同会话发脱敏继续指令，累计最多 2 次。

## 所属仓库写入规则

- `所属仓库` 取自 ADP HTML 报告里「现象级归因」章节的同名字段，提取函数 `_extract_repo_from_html`。
- 报告里有两种写法，都能匹配：`<strong>所属仓库：</strong>值<br>` 与 `<strong>所属仓库（需复核）：</strong>值<br>`（括号内容一并保留）。
- 值按报告原文写入，不做清洗。实际会出现 4 种形态：
  - 纯仓库名：`PATACSettings`、`PATACGallery`、`SDV_CoreService` 等；
  - 多仓库（斜杠分隔）：`PATACSettings / SGMOnlineMusicService（多候选，不能收敛）`；
  - 仓库名 + 说明：`lyra-assistant（方向弱证据(upstream)）`；
  - 未映射说明：`未映射（WindowManager 不在仓库 映射表，已进知识补充单）` —— 这类不是仓库名，是智能体的映射失败提示。
- 只有拿到 HTML 报告的记录才会有该字段；无报告的分析失败/无法分析记录留空。
- 写入前会检查目标表是否存在 `所属仓库` 列：不存在则跳过该字段（记日志），避免整批 `FieldNameNotFound` 失败。
  - 已加该列的表：`setting模块的问题 1214`（tblfiYbNRN3wE6WP）→ 正常写入；
  - 未加该列的表：`回归测试-剩余待执行`（tblN4N8Av0tNY5aL，config 里的 ADP 主结果表）→ 自动跳过。

## sessionid 回填

- 每次 ADP 执行拿到 `conversation_id` 后，会作为 `sessionid` 写入结果表。
- 写入前自动检查目标表是否存在 `sessionid` 字段，不存在则创建。
- ADP lookup 批量写回同样会补齐 `sessionid`，无需手工加列。
- 失败但已建立 ADP 会话的记录也会带上 sessionid，便于后续按会话复盘。

## root cause 写入规则

- `root cause` 只使用查附件链接接口返回的根因值，不再从 ADP 报告文本反推。
- 兼容字段：`rootCause` / `root_cause` / `rootcause` / `rootCauseDesc` 等。
- 目标表已有 `root cause` 值时，本次执行不覆盖该字段。
- `agent分析的root cause` 仍单独保留 ADP 报告里的根因，两者互不覆盖。

## 失败归因写法

- 失败时 `分析失败归因` 直接写简明分类，不再写长句。
- 简明分类统一为：`证据不可达`、`附件接口异常`、`无日志附件`、`平台限流`、`平台配置错误`、`内容安全`、`模型超时`、`流式中断`、`报告未产出`、`报告下载失败`、`报告归属异常`、`无有效进展`、`智能体拒答`、`智能体追问`、`会话冲突`、`网络异常`、`待人工排查`。
- 详细原因（原始错误码、响应原文）保留在 `failure_detail`、日志和失败快照中；`原因` 字段不再写入。

## conversationid / recordid 回填

- `conversationid` 等于 ADP 会话 ID，与 `sessionid` 同值。
- `recordid` 取 ADP SSE `response.created` 中的 `RecordId`。
- 两者都会写入结果表；目标表不存在对应列时自动创建。
- 历史记录若没有 sessionid/recordid，需要先按 session 查 ADP 才能补。

## 数字字段写入

- `耗时(分)` 是多维表格数字字段，写回时必须传 number，不能传字符串。
- 传 `"20.8"` 会触发 `NumberFieldConvFail (1254061)`。
- 代码已统一用 `round(float(...), 1)` 写入；转换失败则跳过该字段。

## 完成状态判定规则

飞书表格的「完成状态」只有 5 档：`完成` / `降级完成` / `降级完成-但没模块信息` / `分析失败` / `无法分析`。判定分三层：

1. **状态归一化**（`normalize_adp_status`）：ADP 返回的原始状态含“完成”但不在白名单 → 归为 `降级完成`；含“失败” → `分析失败`；其它 → `无法分析`。别名：`无法复现`→无法分析、`超时未完成`→分析失败。
2. **拿到 HTML 报告后**（`run_adp_single`）：HTML + 断点模块 + 置信度齐全，且报告正文**不含“降级”** → `完成`；模块或置信度缺一 → `降级完成-但没模块信息`；报告正文含“降级” → `降级完成`。
3. **写回前一致性校验**（`write_adp_to_feishu` / ADP Lookup 批量写回）：状态 ∈ (完成, 降级完成) 时强制要求 HTML + 模块 + 置信度 三者齐全，缺 HTML 记 `分析失败`（归因 `报告未产出`）。状态优先级：`完成 > 降级完成 > 降级完成-但没模块信息 > 分析失败 / 无法分析`，已有更高优先级不覆盖。

> 注意：报告页顶部徽章「状态 confirmed / rejected」是 **ADP 智能体自评**的主假设判定，系统不参与；它与飞书「完成状态」是两套东西，不能混淆。

**降级怎么认**（`_report_html_is_degraded`）：**只在报告本身的正文里搜“降级”二字，搜到就算降级完成**，不做其它规则（不看固定表述白名单、不剔除否定写法、不看邻近上下文）。

> 搜索对象必须是报告本身，不能用智能体回复正文：回复正文是分析过程叙述，会引用被分析代码里的字样（例如本次 VCU-526902 的回复里写了“扫描被降级为‘只调度不扫描’”，描述的是被分析的代码行为），拿它判定会把正常分析误标成降级完成。
> 报告是 React 单页应用，HTML 里绝大部分体积是脚本，取正文时先剥掉 `<script>/<style>`、注释和标签（`_report_visible_text`），再搜“降级”。

## 置信度写入规则

- 成功 / 降级完成：正常写 `置信度`。
- 分析失败 / 无法分析：不写 `置信度`，历史遗留值会被清空。
- 成功但 ADP 未返回置信度：保持为空，不补默认值。

## 问题模块去 pid

- `agent分析的问题模块` 只保留模块名，不保留 `（pid 2489）` 这类进程号。
- 提取、写回、ADP Lookup 批量写回三处都会清理。

## 批次记录与总耗时

- `执行报错` 优先写 ADP 接口返回的错误信息/响应内容，不再写 `reply_method=...` 内部信号。
- 空返回重试时，`任务开始时间/执行完成时间` 使用新一次重试会话的起止时间。
- 表内「批次号」只用于区分当前子表的执行批次，格式为 `MMDD-序号`（如 `1223-01`、`1223-02`），与云端 ADP 批次记录 `adp_batch_N.csv` 的编号无关。
- 批次号按「同一子表 + 当天」扫描表内已有最大值后递增；云端批次记录仍使用独立的 `adp_batch_N` 编号。
- 「总耗时(分)」按表内批次号重新计算：每个批次取最早 `start_time` ~ 最晚 `end_time` 的墙钟差值；`分析失败`、`无法分析`及未完成记录不参与。
- 「批次总耗时」写回该批次每条记录，值等于该批次墙钟耗时；「总耗时(分)」写回同一子表全部记录，值等于所有批次耗时之和。
- 没有批次号的历史表不重算、不覆盖已有总耗时；新逻辑只对写入了表内批次号的子表生效。
- `耗时(分)`：单条分析耗时，口径不变。
- 云端 `adp_batch_N.csv` 的批次记录仍独立保存，不与表内「批次号」或「批次总耗时」混用。

## 空返回重试

- 空返回重试结果覆盖原记录，不新增行。
- 批次执行记录和批次表都保持原 Jira 行数与顺序。
- `任务开始时间/执行完成时间` 使用新一次重试会话的起止时间。

## 分析失败的 traceid 排查

- 成功和失败都会尝试生成 traceid 排查报告。
- 失败记录的 `traceid排查` 字段写入排查报告链接，作为主要交付物。
- 无 ADP 会话（无法分析）的记录没有 traceid，不生成。

## 失败记录的 traceid排查 字段

- 分析失败不再生成 traceid 排查报告。
- 失败记录的 `traceid排查` 字段写入云端“ADP 分析报告”内容链接（完整分析文本）。
- 成功记录仍写 traceid 排查报告链接。

## 续接次数

- 单条最多续接 **6 轮**，可通过 `adp.max_continues` 覆盖（口径见《ADP接口问题判别与处理策略》11.3）。
- 单条仍有 90 分钟总超时；普通“继续”连续 2 轮无结构化进展即停止，归因 `无有效进展`。
- 报告上传/补报告话术仍按 8.1 的 3 次上限；已收案转“继续”后也受 2 轮无进展保护。
- 超过 6 轮仍无报告才判分析失败。

## “继续”话术的发送规则

- 续接总轮数上限 **6 轮**（`adp.max_continues`），口径见《ADP接口问题判别与处理策略》11.3。
- **终止性返回门控（优先于所有续接话术）**：返回内容命中链接过期/分卷缺失/无法解包/证据不可达 → `证据不可达`；明确拒答 → `智能体拒答`；明确无结论 → `报告未产出`；已捕获 HTML → 不再“继续分析”，只做上传/URL 校验。
- **停止信号门控**：每轮 prompt 和 HTTP 请求前检查 stop_event，收到停止后不再发起新续接。
- **句子完整性前置判断（先于所有其它续接话术）**：每轮续接先看正文结尾是不是完整句子。
  - 没成完整句子（末行停在半句上，如“仍在下”“详见下”）→ **一律先发“继续”**，不走“只补报告”、“收口追链接”“停止继续取证”等其它续接话术（没有结论可投影，智能体只会反过来确认意图）。
  - 是完整句子 → 再按 8.1 等正常逻辑判断该发哪句话术（定向追链接、内容安全脱敏等行为不变）。
  - 内容安全（460502）脱敏话术优先级最高，不受此前置判断影响。
- 智能体输出含 **“收案成功/收案完成”**（报告已渲染、只差上传）时：先按 8.1 定向追链接 3 次；仍无链接则改发“继续”推进交付。
- 普通“继续”连续 2 轮无结构化进展时停止（归因 `无有效进展`）；不再无脑续满 6 轮。
- 本轮续接无任何新内容返回时按 8.1 切换为“停止继续取证，直接输出最终结论和 HTML 报告”；但正文仍停在半句上时不切换。
- 每轮续接保存 `continuation_rounds` 证据（jira_key/prompt/response_excerpt/trace_id/error_code/stopped 等）到 raw_data JSON。
- 话术按场景拆分：截断用 `CONTINUE_TAIL_PROMPT`（从上次中断处续写）；过程叙述/步骤未完成用 `CONTINUE_STEP_PROMPT`（只推进未完成步骤）；报告交付用条件式 `REPORT_READY_PROMPT` / `LATE_REPORT_CONTINUE_PROMPT`；强制收尾用 `FORCE_FINAL_PROMPT`（允许无结论时说明阻塞，不编造报告）。
- 追问自动应答暂保持“按现有描述和附件继续分析，不需要澄清…”既有话术，后续再按选项/问卷类型细分。
- 限流重发原始消息、换会话 ID 重试、内容安全脱敏续接不计入“继续”次数。

## 报告已渲染但没链接

- 智能体已生成 HTML、但停在 FileToURL 之前时，不再一次补报告请求就判失败。
- 最多连续追 3 次链接；若文本里能识别出 `report_full_*.html`，会明确要求只上传该文件并返回下载链接。
- 连续 3 次仍无链接才判“报告未产出”。
- 若智能体已输出“收案成功”（报告已渲染、只差上传）：3 次定向追链接无果后不判失败，改发“继续”推进交付；转“继续”后仍受 2 轮无进展保护。
- 报告文件名/URL 含其他 Jira 号时直接拒绝，归因 `报告归属异常`，避免串案挂载。

## 触发时间扩展字段

- 新建 `触发时间_N` 子表时直接创建 `时间来源/参考时间/时间差秒/窗口命中/时间状态`。
- 已存在的子表用 `ensure_trigger_time_fields` 补齐，避免 `FieldNameNotFound`。

