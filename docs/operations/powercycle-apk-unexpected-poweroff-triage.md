# APK 开关机专项设备异常关机排障与预防手册

**最后更新**：2026-12-02  
**适用范围**：使用 APK 驱动开关机模板（[`powercycle.json`](../../backend/schemas/pipeline_templates/powercycle.json) 与 `AutoTestTool` `com.tinno.autotesttool`）执行开关机专项（`power-cycle`）时，受测设备在重启或关开机循环过程中停留于关机状态、且人工长按电源键开机后未继续自动跑测或长期处于「归还欠账」锁定的排查、恢复与预防。

**关联文档**：
- 开关机清偿与 `MAINTENANCE` 租约放行：[`powercycle-chain-disarm-runbook.md`](./powercycle-chain-disarm-runbook.md)
- 开机动画死锁（`adb_state=device` 假在线）：[`incident-2026-11-28-p535aa-v108-bootanim-deadlock-and-recovery.md`](./incident-2026-11-28-p535aa-v108-bootanim-deadlock-and-recovery.md)
- 主机 USB/ADB 四层可见性判别：[`host-device-visibility-triage.md`](./host-device-visibility-triage.md)
- ROM 权限与自启动拦截：[`zte-v537a-powercycle-apk-debugging.md`](./zte-v537a-powercycle-apk-debugging.md)
- 宿主 ADB 驱动开关机模板选型说明：[`2026-11-27-powercycle-adb-host-driven.md`](../notes/feature/2026-11-27-powercycle-adb-host-driven.md)

---

## 1. 现象与快速分型

在 APK 开关机压测中，受测设备出现「掉线、任务长时间不前进或卡在收尾」时，排障人员**必须**先区分三类表象相似但根因与处置路径不同的故障：

| 故障分型 | `adb` 状态与 USB 枚举 | 设备屏幕与系统属性 | 典型日志线索 | 处置入口 |
|---|---|---|---|---|
| **A. 冷关机失联（本手册覆盖）** | `adb_state=offline`，主机 `lsusb` 无 ADB 接口；若 `ro.vendor.usb.kpoc_adb=0`，插线充电仍无 ADB | 黑屏冷关机；人工长按电源键方可开机，开机时电池电量通常充足 | 人工开机后 `/data/vendor/aee_exp/db_history` 出现 `androidboot.bootreason=reboot_longkey`；`/data/system/shutdown-checkpoints/` 末条为正常 `reboot` | 按本手册第 3–5 节排查与恢复 |
| **B. 开机动画死锁** | `adb_state=device`（在线） | 停留在开机 Logo/动画，桌面未就绪 | `sys.boot_completed` 为空，且 `init.svc.bootanim=running` | 转 [`incident-2026-11-28-p535aa-v108-bootanim-deadlock-and-recovery.md`](./incident-2026-11-28-p535aa-v108-bootanim-deadlock-and-recovery.md) |
| **C. 开机成功但测试未继续** | `adb_state=device`（在线） | 已进桌面，`sys.boot_completed=1` | APK 缺少 `android.permission.REBOOT`、系统自启动拦截，或 `powercycle_runner.xml` 中 `auto_resume=false` / `running=false` | 转 [`zte-v537a-powercycle-apk-debugging.md`](./zte-v537a-powercycle-apk-debugging.md) 或按本手册第 2.5 节核对清偿态 |

---

## 2. 停滞机理与「开机后不续跑」成因拆解

### 2.1 设备侧重启窗口冷掉电（触发点）

在 `mode="reboot"` 下，APK `PowerCycleService.executeCycle` 递增周期计数并将 `cycle N/total start` 写入结果文件后，调用 `PowerManager.reboot(null)` 发起系统重启（不设置关机 RTC 唤醒闹钟，内核日志可见 `No power-off alarm is set`）。

当设备在以下任一阶段未能完成上电重拉时，便会停留在冷关机状态：
1. 系统完成关机下电流程后，PMIC/Preloader/LK 在重启上电路径中触发掉电或引导中止；
2. 高并发同 Hub 多台设备同时上电或重启阶段产生电流波动/线缆压降；
3. 目标版本固件本身存在概率性重启掉电缺陷。

由于多数受测设备固件默认 `ro.vendor.usb.kpoc_adb=0`（关机充电模式不启用 `adbd`）且重启模式无 RTC 定时开机保护，设备一旦落入冷关机或纯关机充电态，USB 数据线插接无法自行唤醒进入 Android 系统，只能等待人工长按电源键开机。

### 2.2 旧版巡检脚本对设备离线存在盲区（放大耗时）

- 旧版本巡检脚本 `powercycle_check`（例如 `v1.0.11`）在主阶段缺少离线持续时长熔断逻辑，只机械按周期轮询。设备在中途关机后，`powercycle_check` 会空跑完整个 `run_duration_seconds`（常见长稳周期为 3 天），直到总时长届满才进入 `teardown`。
- 新版本 [`powercycle_check@1.0.13`](../../backend/agent/scripts/powercycle_check/powercycle_check.py) 与模板 [`powercycle.json`](../../backend/schemas/pipeline_templates/powercycle.json) 已内置三项超时熔断阈值：
  - `max_offline_seconds=1800`：设备连续离线超过 1800 s（30 分钟）即判定失败并提前终止巡检；
  - `boot_hang_timeout_seconds=600`：设备 `adb` 在线但 `boot_completed` 未就绪超过 600 s 时熔断；
  - `zero_result_timeout_seconds=900`：连续 900 s 结果计数未新增时熔断。

### 2.3 未同步设备时间导致排查时钟偏移

若 Plan 的 `init` 阶段未编排 `sync_device_time@1.0.1`，设备在离线压测且未接入公网授时时，系统时钟可能产生数天漂移（现网曾观测到设备时钟落后控制面约 6 天 8 小时），使 `powercycle_result.txt` 时间戳与控制面 `PlanRun` 事件线无法直接对应。

### 2.4 收尾清偿失败与 `executed_unverified` 锁定（为何长期保持「归还欠账」）

1. 主阶段结束后控制面进入 `teardown` 执行 `powercycle_disarm`；设备此时仍处于冷关机离线态，`powercycle_disarm` 超时并返回 `online=false`、`exit_code=124`，记录为 `incomplete` 清偿欠账。
2. 控制面保留设备的 `MAINTENANCE` 租约（前端页面显示「归还欠账」），阻止新 `PlanRun` 再次向该设备派发任务。
3. 人工将设备长按开机并重新接入已运行 STP Agent 的测试主机后，主机上报在位并由平台触发 `return-discharge` 自动清偿；此时存在两条常见阻塞分支：
   - 若设备人工开机后插在**未运行 STP Agent** 的主机（例如控制面宿主机）上，Agent 心跳收不到该设备，无法触发 `return-discharge`；
   - 若设备所属 `device_class` 尚未登记到 [`backend/agent/contracts/device_return.py`](../../backend/agent/contracts/device_return.py) 的 `ONBOARDED["power-cycle"]["verified_device_classes"]` 白名单（当前仅含 `MLD_LX2`、`MLD_LX3`、`P532AA`，未覆盖如 `MLD_NX2`、`MLD_NX3` 等新机型类），`disarm` 虽已向设备写入 `auto_resume=false`，但校验结果记为 `executed_unverified`，不会自动销账，仍需执行人工 `return-override` 放行。

### 2.5 人工开机后「只多重启 1 次或直接停止」的机制解释

结合 `AutoTestTool` 的 `BootCompletedReceiver`、`PowerCycleActivity` 与 `PowerCycleService` 实现逻辑：

- **`BootCompletedReceiver` 门控**：收到 `LOCKED_BOOT_COMPLETED` / `BOOT_COMPLETED` 后读取 `powercycle_runner.xml`；若 `running=false`（日志 `"not running, skip boot resume"`）或 `auto_resume=false`（日志 `"auto_resume=false, skip"`），立即跳过不拉起测试；仅当原 `PlanRun` 仍在运行窗口内且未执行过 `disarm` 时才会按原配置续跑。
- **`PowerCycleActivity.onCreate()` 副作用**：人工开机后若操作人员在桌面手动点开 `AutoTestTool` 应用，Activity 的 `onCreate()` 会无条件向 `PowerCycleService` 发送 `POWER_CYCLE_START`（将 `running` 重新设为 `true`，但不改回 `auto_resume`）。若设备先前已被 `powercycle_disarm` / `return-discharge` 设为 `auto_resume=false`，此操作会额外触发 1 轮重启；下一轮开机时 `BootCompletedReceiver` 检测到 `auto_resume=false` 便再次停止。这属于预期保护逻辑，并非「开机后又卡住」。

---

## 3. 现网实证参考（2026-11 至 2026-12）

- **压测批次**：`PlanRun #1595`（所属 `Plan #222`，`MLD_NX2` / `MLD_NX3` 设备共 76 台，配置 `powercycle_setup@1.2.10` `mode=reboot`、`wait_seconds=60`、`powercycle_check@1.0.11`，未编排 `sync_device_time`）。
- **离线与欠账表现**：76 台设备中有 9 台（分布于 4 台 Agent 主机）在主阶段途中发生冷关机离线，`teardown` 阶段 `powercycle_disarm` 返回 `online=false` / `exit_code=124`，进入 `归还欠账`；其余机型批量压测中累计 30 台产生 `power-cycle` `归还欠账`。
- **单机只读取证（2 台滞留样机）**：分别于第 438 轮、第 78 轮首次掉线，人工长按唤醒后短暂跑至第 449 轮、第 103 轮再次冷关机；人工唤醒时电池电量 98%–100%，`/data/vendor/aee_exp/db_history` 记录 `androidboot.bootreason=reboot_longkey`，`powercycle_result.txt` 时间较控制面滞后约 6 天 8 小时。
- **集中清偿核查结果**：对全量 357 台同项目设备复查显示，30 台处于 `power-cycle` 欠账中，其中 27 台在人工开机后经 `return-discharge` 已执行停止（`disarm_result=executed_unverified`），因所属 `device_class` 不在 `verified_device_classes` 内需人工 `return-override` 放行；3 台仍处于离线状态待开机确认。

---

## 4. 标准化排查与恢复 SOP

### 4.1 控制面状态与宿主归属核查

1. 排障人员**必须**先按 [`powercycle-chain-disarm-runbook.md`](./powercycle-chain-disarm-runbook.md) §1 读取目标设备在控制面的租约类型（是否为 `MAINTENANCE` 归还欠账）、`return-debts` 状态与最近 `PlanRun` 的 `disarm_result`。
2. 检查目标设备当前物理接入的主机是否部署并运行了 STP Agent 服务：
   - 若设备接入在无 STP Agent 的主机（例如控制面宿主机），排障人员**必须**将设备移接回正常运行 STP Agent 的测试主机，否则平台无法感知设备上线并触发 `return-discharge`。
   - 若设备仍未枚举到 USB 或 `adb`，按 4.2 节先核查主机侧链路与供电。

### 4.2 主机侧 USB 链路与供电排查（未开机前只读核对）

3. 在受测设备连接的测试主机上执行只读 USB 枚举与 ADB 列表查询：

```bash
lsusb && adb devices -l
```

   - 若受测设备未出现在 `lsusb` 与 `adb devices -l` 中，说明设备正处于冷关机态，或 USB Hub 端口下电/上行链路异常。
4. 若同一 Hub 下多台设备同时在重启过程出现异常关机，排障人员**建议**按 [`host-device-visibility-triage.md`](./host-device-visibility-triage.md) 与 [VBUS 刷机 Hub 排障规范](../../.claude/skills/vbus-flash-ops/SKILL.md) 核查 Hub 独立电源供电、USB 线缆压降与 `uhubctl` 端口状态，并执行单变量交叉对比（问题机换接已知正常的独立供电口，正常机换接原问题槽位），区分缺陷归属设备固件/硬件还是 Hub 槽位供电。

### 4.3 人工开机与设备侧只读取证

> **警告**：受测设备人工开机联机后，操作人员**不得**在设备桌面手动点开 `AutoTestTool` 应用图标。打开 `PowerCycleActivity` 会无条件向 `PowerCycleService` 发送 `POWER_CYCLE_START` 将 `running` 置为 `true`，即便该设备先前已执行过 `disarm`（`auto_resume=false`），仍会额外触发 1 次重启并干扰现网状态判定。

5. 操作人员人工长按受测设备电源键直至屏幕亮起并开机；待设备重新上线后执行只读属性与时钟检查：

```bash
adb -s <SERIAL> shell "getprop sys.boot_completed; getprop init.svc.bootanim; date"
```

   - 若 `adb_state=device` 但 `sys.boot_completed` 为空且 `init.svc.bootanim=running`，排障人员**必须**停止按本手册处置，立即转入 [`incident-2026-11-28-p535aa-v108-bootanim-deadlock-and-recovery.md`](./incident-2026-11-28-p535aa-v108-bootanim-deadlock-and-recovery.md) 处理。
6. 若设备已完成开机，操作人员**建议**立即执行以下只读采集命令保留现场证据（用于区分「冷掉电关机」「电池耗尽」「已 `disarm` 等待放行」）：

```bash
adb -s <SERIAL> shell "tail -n 10 /data/vendor/aee_exp/db_history 2>/dev/null; ls -lt /data/system/shutdown-checkpoints/ 2>/dev/null | head -n 5"
adb -s <SERIAL> shell "dumpsys battery | grep -E 'level|powered|AC|USB'; cat /data/data/com.tinno.autotesttool/shared_prefs/powercycle_runner.xml 2>/dev/null; tail -n 20 /sdcard/Android/data/com.tinno.autotesttool/files/PowerCycle/powercycle_result.txt /sdcard/AutoTestTool/PowerCycle/powercycle_result.txt 2>/dev/null"
```

   - **核验要点**：
     - `db_history` 末条出现 `androidboot.bootreason=reboot_longkey`，且 `dumpsys battery` 电量充足（非 0% 耗尽），可佐证上一轮重启发生了冷掉电或引导卡死未启动；
     - `shutdown-checkpoints` 仅记录上一次正常发起 `reboot`，且设备发生真断电时 `/sys/fs/pstore/console-ramoops-0` 通常仅保留本轮长按后的启动日志（含 `No power-off alarm is set`），因此排障人员**不得**仅凭本轮 `ramoops` 推断上一轮关机瞬间的内核原因；若需深入定位固件/PMIC 掉电根因，**必须**接入串口（UART）抓取掉电前完整控制台日志；
     - `powercycle_runner.xml` 中确认 `auto_resume` 与 `running` 是否均已为 `false`（`disarm` 已生效）。

### 4.4 归还欠账确认与集中放行

> **警告**：执行人工 `return-override` 放行前，操作人员**必须**先通过 4.3 节确认 `powercycle_runner.xml` 中 `auto_resume=false`（或等待在线触发一次 `return-discharge`），不得对尚未停止循环重启的设备强行放行，否则设备带载进入下一个任务时会立即被残留进程重启打断。

7. 按 [`powercycle-chain-disarm-runbook.md`](./powercycle-chain-disarm-runbook.md) §1 核查目标设备的 `return-debts` 记录：
   - 若自动清偿已返回 `complete`，等待控制面自动解除 `MAINTENANCE` 租约；
   - 若因机型 `device_class` 不在 `verified_device_classes` 内而持续停留于 `executed_unverified`（设备 `adb_state=device` 且 `auto_resume=false` 已核实），按 runbook 执行单台或批量人工 `return-override` 放行。  
   预期：控制面 `MAINTENANCE` 租约清除，设备状态恢复为 `READY` 空闲可调度态。

---

## 5. 预防与治理措施

### 5.1 新建与存量 Plan 编排规范（强制硬化项）

测试发起人在新建或更新任何 APK 开关机 Plan 时，**必须**遵循内置模板 [`backend/schemas/pipeline_templates/powercycle.json`](../../backend/schemas/pipeline_templates/powercycle.json) 与稳定性专项启动前置约定：
1. 在 `init` 阶段**必须**编排 `sync_device_time@1.0.1`，确保设备端系统时间在压测开始前与控制面时钟同步，防止长期跑测日志时间线偏移。
2. 在主阶段**必须**使用 `powercycle_check@1.0.13` 或更高版本，并使用模板默认熔断参数（或按机型特性下调以下数值）：
   - `max_offline_seconds=1800`（离线 30 分钟熔断）；
   - `boot_hang_timeout_seconds=600`（开机超时 10 分钟熔断）；
   - `zero_result_timeout_seconds=900`（结果停滞 15 分钟熔断）。
3. 在 `setup` / `teardown` 阶段**必须**使用模板对应版本（`powercycle_setup@1.2.11` 与 `powercycle_disarm@1.0.12`），不得继续沿用缺少离线熔断与状态核验的旧脚本版本创建新 Plan。

### 5.2 APK 模板（`powercycle.json`）与宿主 ADB 模板（`powercycle_adb.json`）选型

平台同时保留 APK 驱动模板 [`powercycle.json`](../../backend/schemas/pipeline_templates/powercycle.json) 与宿主 ADB 驱动模板 [`powercycle_adb.json`](../../backend/schemas/pipeline_templates/powercycle_adb.json)，测试发起人**可以**按以下原则选型：
- 若压测目标覆盖**设备侧 APK 自主闭环、高节拍连续重启/关开机或弱宿主耦合场景**，且目标 ROM 已适配 `REBOOT` 权限与自启链路时，测试发起人**可以**继续使用 `powercycle.json`（APK 驱动）。
- 若目标项目遇到 **ROM 权限或自启动拦截适配成本高、测试要求逐轮强核验内核 `boot_id` 变化并在失败时触发可控宿主重试（`reboot_retry_attempts`），或要彻底消除 `AutoTestTool` 桌面残留状态风险**时，测试发起人**建议**选用 `powercycle_adb.json`（宿主 ADB 驱动）。
- 底层若为硬件 PMIC/ROM/Hub 供电引起的重启瞬间真断电，切换为 `powercycle_adb.json` 会通过逐轮 `boot_id` 校验和有限重试更快暴露失败轮次并准确上报，不能消除掉电根因本身。

### 5.3 新机型归还核验白名单补齐

若某一新 `device_class`（例如 `MLD_NX2`、`MLD_NX3`）在现场反复出现 `return-discharge` 返回 `executed_unverified` 导致大批设备等待人工 `return-override`，平台研发人员**建议**在完成实机 `powercycle_disarm` 停止语义验证后，将该 `device_class` 增补至 [`backend/agent/contracts/device_return.py`](../../backend/agent/contracts/device_return.py) 的 `ONBOARDED["power-cycle"]["verified_device_classes"]`，使后续联网清偿自动闭环。
