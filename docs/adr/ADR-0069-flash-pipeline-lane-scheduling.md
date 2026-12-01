# ADR-0069：刷机流水线通道调度与并发隔离契约（#4276）

- 状态：Proposed（v0.1，2026-12-01 起草，待独立复核与 Owner 裁决）
- 归属域：n/a（刷机通道调度跨越控制面 claim 与 Agent 执行引擎，不新增独立语义域）
- **关联议题**：[#4276](https://github.com/DUElost/stability-test-platform/issues/4276)、[#3995](https://github.com/DUElost/stability-test-platform/issues/3995)、[#4222](https://github.com/DUElost/stability-test-platform/issues/4222)、[#3976](https://github.com/DUElost/stability-test-platform/issues/3976)、[#4206](https://github.com/DUElost/stability-test-platform/issues/4206)
- **关联 ADR**：[ADR-0026](./ADR-0026-plan-execution-scaling.md)、[ADR-0061](./ADR-0061-device-return-contract.md)、[ADR-0063](./ADR-0063-vbus-cycle-flash-without-adb.md)、[ADR-0065](./ADR-0065-graceful-abort-critical-section-and-finishing-projection.md)

---

## §1 背景与问题本质

### 1.1 生产实证（PlanRun #1810，主机 `172-21-15-100`）

2026-11-30 对 `172-21-15-100` 上 15 台 `261117V108` 设备集中下发 `Plan #263`（`adb_reboot` 恢复刷机 `261121V116`），结果为 `13 COMPLETED` / `2 FAILED`（Job `211515` / 设备 `1926`，Job `211516` / 设备 `1927`）：

- 两台设备均已完成 `flash_firmware` 烧录并升级至 `MLD-NX3-16-261121V116`，但在后续 `oobe`（`oobe_skip`）阶段超时失败（`not adb-ready within 600s`）；
- 时间线实证：`211515` 在 `10:01:11` 完成 `flash` 后等待 **37m24s** 才于 `10:38:35` 启动 `oobe`；`211516` 在 `10:11:55` 完成 `flash` 后等待 **32m14s** 才于 `10:44:09` 启动 `oobe`；两者均在等待期间于开机约 30 分钟时自动关机并枚举为 `0e8d:2046`。

### 1.2 现行调度机制的结构性冲突

1. **全量入场与头阻塞**：控制面按设备全量物化为 `PENDING`，Agent `claim_loop` 跨心跳将全部 15 个 Job 认领入 `RUNNING`；`PipelineEngine._run_step_with_permit` 每步申请主机全局 `OperationScheduler` permit（默认 `STP_MAX_CONCURRENT_OPERATIONS=5`），而 `flash_firmware` 内部再持主机排他锁 `/tmp/stp-flash-firmware.lock`（同时仅 1 台真刷），导致 5 个 permit 被 1 台在刷 + 4 台空等锁完全占死。
2. **步骤切分破坏刷后连续交付**：`flash` 完成后立即释放通用 permit，`oobe` 必须重新入队与尚未开始烧录的 `flash` 排队竞争（叠加原 `timeout=5.0` 轮询出队重排，放大为 30+ 分钟饥饿）；即便修复 `OperationScheduler` FIFO 顺位（#4276 方向 C），`oobe` 仍可能排在更早入队的 `flash` 之后，因此刷后及时执行需要独立保障。
3. **两类工作负载模型根本不同**：长稳测试（Monkey / PowerCycle / Sleep / GPU）允许“多机并发 `RUNNING` + 步间交错抢槽”；刷机任务则要求“单设备流水线（`precheck → flash → oobe → root → check`）独占通道连续走完，再由下一台设备接替”，未来软硬件承载允许时可扩展为同主机 `K ≥ 2` 条并发通道，但单条通道内仍为一机一流水线。

---

## §2 决策（首期聚焦 MTK `adb_reboot`，默认同主机 `K=1`）

### D1 采用「K-Lane 流水线通道」作为目标架构（方向 A），方向 C 独立先行

1. 保留现有 `Plan / PlanRun / Job / DeviceLease / StepTrace` 数据底座，不另起独立任务系统。
2. 针对刷机流水线引入**主机级刷机通道并发度 `K`**（首期聚焦 MTK `adb_reboot`，同主机默认 **`K = 1`**）：同一时刻同一台主机最多允许 `K` 个刷机 Job 持有通道并处于 `RUNNING`，其余同主机排队 Job 保持 `PENDING`。
3. 方向 C（`OperationScheduler` 在轮询间隔唤醒时不破坏原 FIFO 排位）作为正交基础修复单独先行交付；方向 B（仅在 Agent 侧局部并段）不作为终态目标，若作过渡止血则以“控制面通道准入 + Agent 刷后执行保障均生效”作为退出条件。

### D2 控制面在 claim 发放通道，Agent 负责本机连续交付

1. 控制面必须在**同一主机 `claim` 事务内**完成跨 PlanRun 的刷机通道配额判断、`PENDING → RUNNING` 跃迁与 `DeviceLease(JOB)` 获取，不得仅靠单次 `effective_slots` 限流而把超额刷机 Job 全量放入 `RUNNING`。
2. Agent 必须在烧录前落实刷后执行保障，确保同一设备在 `flash` 完成后及时进入 `oobe` 并完成必要核验，不被后续或等待中的其他 Job 抢占打断。
3. 通道必须在**本机刷机流水线交付结束或安全收敛后立即释放**；通道释放点**必须早于任何跨设备 barrier**（不得重演如 PlanRun 1242 的先到设备跨 barrier 持通道等待未获准认领同伴的死锁）。

### D3 排队继续使用 `PENDING`，前端展示「等待刷机通道」

1. 未拿到通道的同批及跨 PlanRun 刷机设备继续以 `PENDING` Job 留在控制面队列中；前端作业视图将其投影展示为「等待刷机通道」。
2. 设备排他占位继续由现有活跃 Job 唯一约束体现，`DeviceLease(JOB)` 仅在真正 `claim` 拿到通道时建立；取消排队中的 `PENDING` 作业时直接终止该作业。
3. 首期必须覆盖 **#3976**：只要同主机刷机通道队列仍在推进，两台切换间隙出现短暂无 `RUNNING` Job 的空闲窗口时，控制面与超时守卫**不得**误杀排队 PlanRun；失联或持续无进展仍须能够正常收敛终态。

### D4 复用 ADR-0065 / B12 语义与同机互斥边界

1. 刷机流水线中的不可中断临界区保护、中止排空与完整性欠账语义，必须复用 [ADR-0065](./ADR-0065-graceful-abort-critical-section-and-finishing-projection.md)（`atomic_group` / `FinishingGuard`）。
2. 当前执行引擎仍维持逐步申请通用 `OperationScheduler` permit 的接口，刷机通道准入与刷后保障设计必须同时校验以下异常路径：认领回包丢失、Agent 重启恢复（`UNKNOWN → RESUME`）以及旧版 Agent 兼容路径。
3. MTK（`flash_firmware`）、展锐 fastboot（`flash_firmware_unisoc`）与展锐 BSL（`flash_firmware_unisoc_bsl`）共用主机级刷机锁 `/tmp/stp-flash-firmware.lock`；首期虽聚焦 MTK `adb_reboot`，但所有仍可进入同一主机的刷机路径均必须纳入同机互斥验收。

### D5 `K ≥ 2` 演进准入门槛

1. 后续评估将单主机 `K` 提升至 `≥ 2` 之前，必须先完成四项真机与工具验证后再由 Owner 裁决配额：
   - USB 主控 / 根 Hub 与物理端口拓扑隔离验证（避免多路写大分区与邻口重枚举相互拖垮）；
   - 刷机工具（`SPFlashToolV6` / `flash_tool` / `spd_dump`）同宿主多实例 `-p` 并发无共享状态竞争验证；
   - 邻口 `authorized=0` 门控与并发实例互不干扰策略；
   - 单通道失败/重启/断电隔离时的局部恢复边界。

---

## §3 交付方式与最低验收门槛

1. **交付方式**：本 ADR 经独立复核与 Owner 裁决转 `Accepted` 后，按 [ADR-0058](./ADR-0058-planned-batch-execution.md) D7 走批次规划与交付。
2. **最低验收场景**：
   - 同主机 15 台设备集中下发刷机；
   - 同主机两个刷机 PlanRun 同时排队（跨 PlanRun 通道配额仲裁）；
   - 两台刷机交接间的短暂无 `RUNNING` 空闲窗（#3976 不误杀）；
   - 混合计划（刷机 + 后续测试）跨设备 barrier 提前放通道验证；
   - Agent 重启恢复与用户主动中止（`abort` / `atomic_group`）。
3. **关键观测指标**：逐台记录 `flash COMPLETED → oobe STARTED` 时间间隔，并以目标版本设备 OOBE 自动关机/超时时限作为硬通过线。
