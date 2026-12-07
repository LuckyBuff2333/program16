# 日志分析报告

## ① 执行摘要

| 项目 | 内容 |
|------|------|
| Bug 标题 | [Vehicle_Control]【NDLB MY26】【8155 R7】备车压测唤醒失败，报 9v002 |
| 预期结果 | 备车设定 15:50，系统按时唤醒且备车业务判定成功，无异常 |
| 实际结果 | 系统 15:50:10 物理唤醒成功，但 HMI 上报 9v002 唤醒失败 |
| 分析时间范围 | 2026-11-06 15:45:00 ~ 15:55:00（日志实际覆盖 15:50:10.277 ~ 15:51:39.798） |

<div style="background:#fef0f0;border:1px solid #fde2e2;border-radius:8px;padding:16px;margin:12px 0;">
<strong style="color:#f56c6c;">🔴 核心矛盾：</strong>系统在 15:50:10 确实被唤醒（DEEP_SLEEP_EXIT，休眠仅约 14 秒，与备车 15:50 高度吻合），但唤醒瞬间 RTC 闹钟数据库为空（data base no alarm），备车业务层据此判定唤醒失败并上报 9v002——物理唤醒成功与业务判定失败并存。
</div>

**断点模块：** RemoteRtcService_AlarmStorage（pid 745）
**根因归属：** 唤醒瞬间 RTC 闹钟 DB 为空，备车闹钟记录缺失，业务层判定失败（判定逻辑本身不在本 Android 日志内）
**置信：** 0.55（medium）
**核心依据：** R16、R17（data base no alarm）、R15（alarm 69 非备车闹钟被 cancel）、R18（9v002 零匹配）

**因果链图：**

```
备车闹钟设置时刻（约 15:39~15:50 前，日志窗口外）
        ↓
15:49:56.368  系统进入 SUSPEND(4)
        ↓
15:50:10.657  被唤醒 DEEP_SLEEP_EXIT(3)（休眠仅 ~14s，疑为备车闹钟触发）
        ↓
15:50:09.049  RemoteRtcService 打印 "data base no alarm"（DB 为空）← 断点
        ↓
15:50:10.659  alarm 69（84h 最大休眠闹钟，非备车闹钟）被读取
        ↓
15:50:10.660  DELETE alarm 69 → cancel → CANCEL_ALARM_ACK, IDLE
        ↓
备车业务层判定唤醒失败 → HMI 上报 9v002（错误码与业务日志不在本 Android 日志内，链路末端断裂）
```

**置信度：** 中。物理唤醒与 DB 为空均有直接日志佐证，但备车闹钟是否曾写入 DB、9v002 精确含义、真实唤醒源均无法在本日志窗口内确认。

**错误码精确含义：** 9v002 为 HMI/上层备车唤醒失败错误码，本日志（116732 行）零匹配，精确含义需查 HMI 错误码表或 QNX 侧日志。

---

## ② 问题根因

这个问题的直接原因是：系统在 15:50:10 被成功唤醒的那一刻，RTC 闹钟数据库里查不到任何有效闹钟记录（打印 `data base no alarm`），备车业务层拿不到"备车闹钟已触发"的凭据，于是判定唤醒失败并上报 9v002。

需要说明的是，物理唤醒动作本身是成功的（休眠约 14 秒后正常 DEEP_SLEEP_EXIT），失败发生在"业务判定"环节而非"唤醒"环节。至于备车闹钟当初是否真的写进了 RTC 数据库，由于设置时刻在日志窗口之外，本日志无法证实——这是当前最关键的未确认点。

---

## ③ 信号链路图 · 请求链路

```mermaid
sequenceDiagram
    participant Set as 备车闹钟设置(窗口外)
    participant RTC as RemoteRtcService_AlarmStorage_745
    participant AM as AlarmManager_745
    Set->>RTC: [窗口外] 设定 15:50 备车闹钟（结果未知）
    RTC->>RTC: [15:50:09.049] 唤醒瞬间查询 DB → data base no alarm ❌
    RTC->>AM: [15:50:10.659] getAlarms 查询
    AM->>AM: [15:50:10.659] 返回 Alarm(69) 84h闹钟（非备车闹钟）⚠️
    AM->>AM: [15:50:10.660] DELETE FROM alarm WHERE Id=69
    AM->>AM: [15:50:10.678] cancel current alarm(69) → postMessage WAIT_CANCEL_ACK
    AM->>AM: [15:50:10.751] onAlarmEvent CANCEL_ALARM_ACK, IDLE ✅
```

> 请求链路在"唤醒瞬间查询 DB"处断裂：DB 为空，后续操作的是 84h 最大休眠闹钟而非备车闹钟。

---

## ④ 信号链路图 · 回调链路

```mermaid
sequenceDiagram
    participant CPMS as CarPowerManagementService
    participant VSC as VendorServiceController
    participant HAL as GMVHAL.POWER_1446
    participant Proc as 多进程
    CPMS->>CPMS: [15:50:10.650] power cycle(4) ✅
    CPMS->>VSC: [15:50:10.652] State=3 → onPowerResumed() ✅
    VSC->>HAL: [15:50:10.657] onPowerStateReport DEEP_SLEEP_EXIT(3) ✅
    HAL->>Proc: [15:50:10.659] onPowerModeChanged -1 各进程恢复 ✅
    Note over Proc: 物理唤醒链路全部成功，但业务判定失败（9v002 不在本日志）
```

> 回调链路（电源状态恢复）全程正常，说明"唤醒失败"并非电源层问题，而是上层业务判定问题。

---

## ⑤ 关键证据与日志原文

**证据 1：唤醒瞬间 RTC 闹钟 DB 为空（RemoteRtcService，pid 745）**

```log
15:50:09.049 745  RemoteRtcService: data base no alarm
15:50:09.049 745  RemoteRtcService: Time set to 1793951412, offset: 32
```

> 唤醒瞬间闹钟数据库为空，这是备车业务判定失败的直接触发点；同时存在 32s 时间偏移，可能影响绝对触发时间计算。

**证据 2：物理唤醒成功（GMVHAL.POWER，pid 1446）**

```log
15:49:56.368 1446 GMVHAL.POWER: onPowerModeChanged SUSPEND_PREPARE(3)->SUSPEND(4)
15:50:10.657 1446 GMVHAL.POWER: onPowerStateReport DEEP_SLEEP_EXIT(3)
```

> 休眠约 14 秒后正常唤醒，唤醒时刻与备车 15:50 高度吻合，物理唤醒动作成功。

**证据 3：alarm 69 为 84h 闹钟且被主动 cancel（AlarmManager，pid 745）**

```log
15:50:10.659 745 AlarmManager: getAlarms: Alarm(69) clientID=GMVHAL.POWER.RemoteAlarmClient, triggerTime=1794253188
15:50:10.660 745 AlarmManager: DELETE FROM alarm WHERE Id = 69
15:50:10.678 745 AlarmManager: cancel current alarm(69) / postMessage TYPE_WAIT_CACELALARM_ACK
15:50:10.751 745 AlarmManager: onAlarmEvent alarmStatus=ALARM_STATUS_IDLE, triggerType=TRIGGER_TYPE_CANCEL_ALARM_ACK
```

> alarm 69 的 triggerTime=1794253188 对应约 83.8h（3.5 天）后，并非 15:50 备车闹钟，且是被主动 cancel 而非自然触发。

**证据 4：唤醒后闹钟调度机制正常（pid 745）**

```log
15:51:37.542 745 AlarmManager: INSERT INTO alarm DueTime=1794253897, AlarmType=2, ClientId=GMVHAL.POWER.RemoteAlarmClient
15:51:37.579 745 AlarmManager: scheduleMaxSuspendAlarm 84 hour(s)
```

> 唤醒后重新调度 84h 最大休眠闹钟成功，说明闹钟调度机制本身无故障。

---

## ⑥ 根因分析与关键发现

- 🔴 **唤醒瞬间 RTC 闹钟 DB 为空**：备车业务层拿不到有效闹钟记录，直接导致判定失败（15:50:09.049，RemoteRtcService）
- 🟡 **alarm 69 非备车闹钟却被 cancel**：84h 最大休眠闹钟被主动取消，备车闹钟记录缺失，无法证明备车闹钟曾写入（15:50:10.660，AlarmManager）
- 🟡 **9v002 与备车业务日志完全缺失**：错误码零匹配、RemoteAlarmManager/RemoteAlarmClient 无日志，判定逻辑不在本 Android 日志内（全日志，N/A）
- 🔵 **物理唤醒成功**：DEEP_SLEEP_EXIT 正常，休眠仅 14s 与备车时间吻合，排除电源层故障（15:50:10.657，GMVHAL.POWER）
- 🔵 **32s 时间偏移**：Time set offset:32 来源不明，可能影响备车闹钟绝对触发时间计算（15:50:09.049，RemoteRtcService）

---

## ⑦ 模块维度

#### RemoteRtcService_AlarmStorage（pid 745）❌ 断点位置

```log
15:50:09.049 745 RemoteRtcService: data base no alarm
15:50:09.049 745 RemoteRtcService: Time set to 1793951412, offset: 32
```

> 唤醒瞬间查询闹钟 DB 为空，是整条链路的断点，备车闹钟记录在此缺失。

#### AlarmManager（pid 745）

```log
15:50:10.659 745 AlarmManager: getAlarms: Alarm(69) triggerTime=1794253188
15:50:10.660 745 AlarmManager: DELETE FROM alarm WHERE Id = 69
15:51:37.542 745 AlarmManager: INSERT INTO alarm DueTime=1794253897
```

> 操作的是 84h 闹钟而非备车闹钟，且唤醒后重新调度正常，说明调度机制无故障。

#### GMVHAL.POWER（pid 1446）

```log
15:49:56.368 1446 GMVHAL.POWER: onPowerModeChanged SUSPEND(4)
15:50:10.657 1446 GMVHAL.POWER: onPowerStateReport DEEP_SLEEP_EXIT(3)
```

> 电源状态正常进入休眠并成功唤醒，物理唤醒链路无异常。

---

## ⑧ 修复建议

1. **代码级（RemoteRtcService）**：唤醒瞬间查询 DB 为空时，应增加对"备车闹钟是否曾写入"的兜底校验，避免直接判定失败。伪代码：
   ```
   onWakeup():
       alarms = queryDB()
       if alarms.isEmpty():
           log("data base no alarm")
           // 增加：回查备车闹钟设置记录 / 上报明确缺失原因
           reportWakeupResult(reason="ALARM_DB_EMPTY")
   ```
2. **配置级**：核查备车闹钟写入 RTC 的时序，确保设置后立即持久化到 AlarmStorage，避免休眠前未落盘。
3. **排查方向**：
   - 获取 HMI/QNX 侧日志，定位 9v002 精确含义与上报方
   - 获取备车闹钟设置时刻（约 15:39~15:50 前）的 AlarmStorage 日志，确认是否曾 INSERT
   - 在 QNX/PM 侧搜索 wakeup source，确认 15:50:10 真实唤醒源
   - 核查 Time set offset:32 的 32s 偏移来源

---

## ⑨ 未覆盖信息

- **备车闹钟是否曾写入 DB**：设置时刻在日志窗口外，无法确认，是判定根因的关键前提。
- **9v002 精确含义与上报方**：本日志零匹配，需 HMI/QNX 侧日志。
- **真实唤醒源**：GMVHAL.POWER 无 wakeup/wake_source 日志，无法确认是否备车闹钟触发。
- **alarm 69 被 cancel 的发起方**：无法确认是否为设计行为。
- **32s 时间偏移来源**：可能影响备车闹钟绝对触发时间计算。

**建议补充措施：**
1. 扩大日志采集窗口至备车闹钟设置时刻（前推 15 分钟以上），覆盖 INSERT 动作。
2. 在 RemoteRtcService 唤醒路径增加"唤醒源 + DB 快照"结构化日志。
3. 复现对比：正常唤醒成功场景 vs 本次失败场景的 DB 状态对比。