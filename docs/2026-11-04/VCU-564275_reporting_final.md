# 日志分析报告

## ① 执行摘要

| 项目 | 内容 |
|------|------|
| Bug 标题 | 后排左侧 VA『车窗往下20%』偶现 TTS 反馈『二排右侧车窗锁住了需要手动解锁』 |
| 预期结果 | TTS 反馈『二排**左侧**车窗锁住了需要手动解锁』 |
| 实际结果 | 偶现 TTS 反馈『二排**右侧**车窗锁住了需要手动解锁』 |
| 分析时间范围 | 2026-11-03 14:08:00 ~ 14:18:00（问题时间 14:13:00） |

<div style="background:#fef0f0;border:1px solid #fde2e2;border-radius:8px;padding:16px;margin:12px 0;">
<strong style="color:#f56c6c;">🔴 核心矛盾：</strong>用户期望后排左侧车窗下降20%并收到『二排左侧车窗锁住』提示，但日志窗口内既无『往下20%』指令（仅有『往上』），也未捕获到『二排右侧车窗锁住』完整 TTS 文案——Bug 触发交互不在本日志窗口内，无法完成根因闭环定位。
</div>

**断点模块：** 无法确定（Bug 触发交互不在日志窗口内）
**根因归属：** 未闭环。候选根因：SDV_CoreService 车窗 TopicMapper 字段名跨 mapper 复用（左右信号串用）/ CPECallbackController 丢弃 propId 291504647 / VA zone 解析（DOA=-1 无效）
**置信：** 0.30（low）
**核心依据：** R13、R14、R15、R16、R17、R18、R20

**因果链图：**

```
14:13:00 用户说『车窗往下20%』（Bug 触发交互，不在本窗口）
           ↓
   日志窗口内仅捕获『车窗往上一点』(14:14:13) / 『车窗往上百分之二十』(14:14:23)
           ↓
   ASR 歧义：mldmVar=吹窗往上一点 vs mCdmVar=车窗往上一点
           ↓
   文本无『左/右』侧信息，DOA=-1 声源定位无效 → zone 来源无法确认
           ↓
   TTS 文案『二排右侧车窗锁住』未在窗口内完整捕获 ← Bug 表现无法复现
```

**置信度：** 低。日志窗口内未捕获 Bug 触发交互与完整 TTS 文案，所有候选根因均无法闭环验证。

**错误码含义：** propId 291504647 为 CarProperty 数值属性 ID（非信号 ID），`lookup_signal_id` 无匹配，具体对应属性未知；疑似车窗锁相关属性被 CPECallbackController 持续丢弃。

---

## ② 问题根因

这个问题的直接原因无法从当前日志确认，因为**日志窗口内根本没有出现 Bug 描述的『车窗往下20%』这条指令**——窗口里只有方向相反的『车窗往上一点』和『车窗往上百分之二十』，说明真正触发 Bug 的那次交互发生在日志窗口之外，或者被 ASR 误识成了『往上』。

在无法复现主交互的前提下，日志暴露了三个可疑点：一是车窗信号映射层（SDV_CoreService）中前右车窗的 TopicMapper 复用了右后车窗的字段名，左右信号源疑似串用；二是 CPECallbackController 持续丢弃一个疑似车窗锁相关的属性事件；三是语音文本里完全没有左右侧信息、声源定位 DOA 又是 -1，导致后排左侧的 zone 到底怎么传到锁状态查询和 TTS 文案生成，无从追溯。三者中任何一个都可能导致『左』被当成『右』，但都缺少闭环证据。

---

## ③ 信号链路图 · 请求链路

```mermaid
sequenceDiagram
    participant ASR as ASR_magnus_5593
    participant Cloud as AI-dms_WebsocketClient_5593
    participant DUI as AIN-DuiHomeOutputer_5593
    participant SDV as SDV_CoreService_5300
    ASR->>ASR: [14:14:23.104] 本地识别 {"var":"车窗往上百分之二十"} ✅
    ASR->>Cloud: [14:14:13.416] origin text:车窗往上一点 ✅
    Cloud->>Cloud: [14:14:14.741] sentence=车窗往上一点 (~1325ms) ✅
    Cloud->>DUI: [14:14:13.416] topic=context.input.text ✅
    DUI->>DUI: [14:14:15.906] dm.output skillId=2024031500000086 (~2490ms) ⚠️内容截断
    SDV->>SDV: [14:12:07.286] SomeIp 车窗信号 CurrSeltnVal=1 ✅
    Note over ASR,SDV: ❌ 全链路无『车窗往下20%』指令，Bug 触发交互不在本窗口
```

---

## ④ 信号链路图 · 回调链路

```mermaid
sequenceDiagram
    participant SDV as SDV_CoreService_5300
    participant CPE as CPECallbackController_8758
    participant TTS as TTS_dm.output_5593
    SDV->>CPE: [持续] sRlVCPWLSCurrSeltnVal/srrvcpwlsCurrSeltnVal 发布 ✅
    CPE->>CPE: [持续] carProperty propId 291504647 → Dropping ❌ 丢弃
    SDV->>TTS: [14:14:15.906] skillId=2024031500000086 ⚠️文案截断
    Note over CPE,TTS: ❌ 未见『二排右侧车窗锁住』完整文案，zone 参数来源不可追溯
```

---

## ⑤ 关键证据与日志原文

**证据 1：日志窗口内无『往下20%』指令，仅有方向相反的『往上』（PID 5593）**

```log
14:14:13.416 [5593] AIN-DuiFullDuplexOutputer origin text:车窗往上一点
14:14:14.741 [5593] AI-dms_WebsocketClient sentence=车窗往上一点, pinyin=che chuang wang shang yi dian
14:14:23.104 [5593] magnus asr_local {"var":"车窗往上百分之二十"}
```
> 全窗口仅出现『往上』方向指令，与 Bug 描述的『往下20%』相反，说明 Bug 触发交互不在本日志窗口内。

**证据 2：ASR 存在词形歧义（PID 5593）**

```log
14:14:13.411 [5593] mldmVar=吹窗往上一点
14:14:13.411 [5593] mCdmVar=车窗往上一点
```
> 本地与云端识别结果不一致（吹窗 vs 车窗），handleMixSpeechText 采用 cdm var；歧义仅涉及词形/方向，不涉及左右侧。

**证据 3：该次交互无有效输出，被丢弃（PID 5593）**

```log
14:14:13.414 [5593] doWidget widgetObj=null
14:14:13.414 [5593] doTts nlg= audioUrl= emotion= (全空)
14:14:13.414 [5593] doOutputText display= (空)
```
> 14:14:13 的『车窗往上一点』交互未产生任何有效输出，不是触发 Bug 的那次交互。

**证据 4：车窗 TopicMapper 字段名跨 mapper 复用（PID 5300）**

```log
14:12:07.286 [5300] RearLeftWindowTopicMapper CurrSeltnVal=1
14:12:07.286 [5300] RearRightWindowTopicMapper CurrSeltnVal=1
14:12:07.286 [5300] FrontRightWindowTopicMapper srrvcpwlsCurrSeltnVal=1  ← 复用右后字段名
```
> FrontRight 使用右后字段名 srrvcpwlsCurrSeltnVal，左右信号源疑似串用，是左右侧映射错误的候选根因。

**证据 5：CPECallbackController 持续丢弃 carProperty（PID 8758）**

```log
[8758] CPECallbackController Dropping carProperty propId 291504647
[8758] lookup_signal_id 291504647 → no match
[8758] lookup_signal_id 557908451 → no match
```
> 疑似车窗锁相关属性被持续丢弃，可能导致锁状态未刷新（H3 候选）。

**证据 6：ChildLockRepository 无锁状态查询日志（PID 7317）**

```log
[7317] ChildLockRepository onSpeedOfVehicleSignalChanged 0.0
[7317] ChildLockRepository onSpeedOfVehicleSignalChanged 0.0
```
> 仅有车速信号每秒重复，无车窗锁状态查询/areaId 比对日志，无法验证左右侧锁状态查询映射。

---

## ⑥ 根因分析与关键发现

- 🔴 **Bug 触发交互不在日志窗口内**：全窗口无『车窗往下20%』指令，仅有方向相反的『往上』，无法定位真实触发交互（14:14:13~14:14:23，ASR_5593）
- 🔴 **TTS 文案『二排右侧车窗锁住』未完整捕获**：dm.output 内容截断，无法从文案反推 zone 参数来源（14:14:15.906，dm.output_5593）
- 🟡 **车窗 TopicMapper 字段名跨 mapper 复用**：FrontRight 使用右后字段名 srrvcpwlsCurrSeltnVal，左右信号疑似串用（14:12:07.286，SDV_CoreService_5300）
- 🟡 **VA 左右侧 zone 来源不可确认**：文本无左右侧、DOA=-1 无效，无法验证『后排左侧被误解析为右侧』假设（14:14:13，ASR_5593）
- 🟡 **CPECallbackController 持续丢弃 propId 291504647**：疑似车窗锁属性被丢弃，可能影响锁状态刷新（持续，CPECallbackController_8758）
- 🔵 **ASR 词形歧义**：mldmVar『吹窗』vs mCdmVar『车窗』，仅涉及词形不涉及左右侧（14:14:13.411，ASR_5593）
- 🔵 **14:14:13 交互被丢弃**：doWidget/doTts/doOutputText 全空，非 Bug 触发交互（14:14:13.414，ASR_5593）

---

## ⑦ 模块维度

#### ASR / DUI 语音链路（PID 5593）❌ 无 Bug 触发指令
```log
14:14:13.416 AIN-DuiFullDuplexOutputer origin text:车窗往上一点
14:14:14.741 AI-dms_WebsocketClient sentence=车窗往上一点
14:14:15.906 dm.output skillId=2024031500000086 (内容截断)
```
> 语音识别与 DUI 输出链路正常运转，但输入指令方向与 Bug 相反，且 TTS 文案截断，无法作为根因证据。

#### SDV_CoreService 车窗 TopicMapper（PID 5300）❌ 字段名跨 mapper 复用
```log
14:12:07.286 RearLeftWindowTopicMapper CurrSeltnVal=1
14:12:07.286 FrontRightWindowTopicMapper srrvcpwlsCurrSeltnVal=1
```
> 车窗信号映射层，FrontRight 复用右后字段名，是左右串用的候选断点。

#### CPECallbackController（PID 8758）❌ 丢弃 carProperty
```log
CPECallbackController Dropping carProperty propId 291504647
lookup_signal_id 291504647 → no match
```
> 属性回调层，疑似车窗锁属性被持续丢弃，可能影响锁状态刷新。

#### ChildLockRepository（PID 7317）⚠️ 无锁状态查询日志
```log
ChildLockRepository onSpeedOfVehicleSignalChanged 0.0
```
> 车窗锁状态查询模块，仅有车速信号，无 areaId 映射日志，无法验证左右侧查询逻辑。

---

## ⑧ 修复建议

1. **扩大日志窗口**（首要）：将时间窗口扩展至 14:12:06 之前或 14:14:15 之后，定位真正的『车窗往下20%』交互及其完整 dm.output 文案，确认 TTS 文案 zone 参数来源。
2. **代码级排查 TopicMapper**：核查 SDV_CoreService 中 `FrontRightWindowTopicMapper` 复用 `srrvcpwlsCurrSeltnVal` 字段名是否为设计如此还是左右信号串用缺陷，若是缺陷应改为前右专属字段名。
3. **确认 propId 291504647 属性**：用 lookup_code_owner 查询 CPECallbackController 与 ChildLockRepository 归属，确认该 CarProperty 属性含义，判断丢事件是否影响车窗锁状态刷新。
4. **补充 VA zone 解析日志**：在语音解析层增加 zone/seat 字段日志（当前 DOA=-1 无效、文本无左右侧），追踪后排左侧 zone 如何传递到锁状态查询与 TTS 文案生成。
5. **补充 ChildLockRepository areaId 映射日志**：验证查左后是否实际读取右后锁状态。

---

## ⑨ 未覆盖信息

- **Bug 触发交互的实际日志位置**：『车窗往下20%』不在本窗口，是根因定位的前提，缺失则无法闭环。
- **TTS 文案『二排右侧车窗锁住了需要手动解锁』完整生成日志及 zone 参数来源**：是判断左右侧错误发生在哪一层的直接证据。
- **VA 指令左右侧 zone 的实际来源**：DOA=-1 无效、文本无左右侧、seat/上下文字段未定位，zone 传递链断裂。
- **propId 291504647 对应属性及与车窗锁状态的关系**：决定丢事件是否为根因。
- **FrontRightWindowTopicMapper 字段复用是否为缺陷**：需代码确认。
- **ChildLockRepository 车窗锁状态查询 areaId 映射逻辑**：无相关日志。

**建议补充措施：** ① 复现 Bug 场景并抓取完整时间窗口日志（含 dm.output 全文）；② 在 VA 解析层与 ChildLockRepository 增加 zone/areaId 调试日志；③ 用 lookup_code_owner 确认 TopicMapper 与 CPECallbackController 归属模块后做代码走查。