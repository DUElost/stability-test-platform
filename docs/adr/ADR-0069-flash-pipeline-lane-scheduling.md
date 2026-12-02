# ADR-0069：刷机流水线通道调度与并发隔离契约（#4276）

- 状态：**Accepted**（v1.0，2026-12-02 经 PR #4288 第 3 轮权威独立复核通过 `158cbd41a` / 评论 `7332606556`，Owner 裁决转 Accepted；按 ADR-0058 D7 走批次规划与交付；注：`ADR-0068` 已由在途 PR #4275 / 批次 issue #4263 预留占用）
- 归属域：n/a（刷机通道调度跨越控制面 claim、回收器与 Agent 执行引擎，不新增独立语义域）
- **关联议题**：[#4276](https://github.com/DUElost/stability-test-platform/issues/4276)、[#3995](https://github.com/DUElost/stability-test-platform/issues/3995)、[#4222](https://github.com/DUElost/stability-test-platform/issues/4222)、[#3976](https://github.com/DUElost/stability-test-platform/issues/3976)、[#4206](https://github.com/DUElost/stability-test-platform/issues/4206)
- **关联 ADR**：[ADR-0026](./ADR-0026-plan-execution-scaling.md)、[ADR-0061](./ADR-0061-device-return-contract.md)、[ADR-0063](./ADR-0063-vbus-cycle-flash-without-adb.md)、[ADR-0065](./ADR-0065-graceful-abort-critical-section-and-finishing-projection.md)

---

## §1 背景与问题本质

### 1.1 生产实证（PlanRun #1810，某 MTK 16 口测试主机）

2026-11-30 对单台测试主机上 15 台 `261117V108` 设备集中下发 `Plan #263`（`adb_reboot` 恢复刷机 `261121V116`），结果为 `13 COMPLETED` / `2 FAILED`（Job `211515` / 设备 `1926`，Job `211516` / 设备 `1927`）：

- 两台设备均已完成 `flash_firmware` 烧录并升级至 `MLD-NX3-16-261121V116`，但在后续 `oobe`（`oobe_skip`）阶段超时失败（`not adb-ready within 600s`）；
- 时间线实证：`211515` 在 `10:01:11` 完成 `flash` 后等待 **37m24s** 才于 `10:38:35` 启动 `oobe`；`211516` 在 `10:11:55` 完成 `flash` 后等待 **32m14s** 才于 `10:44:09` 启动 `oobe`；两者均在等待期间于开机约 30 分钟时自动关机并枚举为 `0e8d:2046`。

### 1.2 现行调度机制的结构性冲突

1. **非 `vbus_cycle` 刷机全量入场与头阻塞**：`backend/services/agent_claim.py` 仅对满足 `is_vbus_flash_pipeline`（`trigger_mode=vbus_cycle`）的作业走 `_claimable_vbus_jobs` 单机串行守卫；对 MTK `adb_reboot` 等普通刷机，控制面 `claim_agent_jobs` 仍按 `[:effective_capacity]` 多 tick 放行，使同批 15 个 Job 全数进入 `RUNNING`。随后 `PipelineEngine._run_step_with_permit` 每步申请主机全局 `OperationScheduler` permit（默认 `STP_MAX_CONCURRENT_OPERATIONS=5`），而 `flash_firmware` 内部再持主机排他锁 `/tmp/stp-flash-firmware.lock`（同时仅 1 台真刷），导致 5 个 permit 被 1 台在刷 + 4 台空等锁完全占死。
2. **方向 C 已落地但仍不能保障刷后及时进 OOBE**：方向 C（`OperationScheduler.acquire(on_poll=...)` 与 `PipelineEngine._run_step_with_permit` 在 5s 轮询唤醒时不弹出 `_waiters` 队列位置）已通过 PR `#4289`（`14efdca21`→`3d80136f9`）合入 `main`。但因 `flash` 完成后即释放通用 permit，即使严格保持 FIFO，`oobe` 重新入队仍可能排在更早入队的 `flash` 或并行长稳操作之后；因此必须由方向 A 提供通道准入限制与刷后连续持有保障。
3. **两类工作负载模型根本不同**：长稳测试（Monkey / PowerCycle / Sleep / GPU）允许“多机并发 `RUNNING` + 步间交错抢槽”；刷机任务则要求“单设备流水线（含前置预检/检查、刷写、`oobe_skip`、`ensure_root`、`check_device`）独占通道连续走完，再由下一台设备接替”，未来软硬件承载允许时可扩展为同主机 `K ≥ 2` 条并发通道，但单条通道内仍为一机一流水线。

---

## §2 决策（首期聚焦 MTK `adb_reboot`，默认同主机 `K=1`）

### D1 采用「K-Lane 流水线通道」作为目标架构（方向 A）

1. 平台架构与实施必须保留现有 `Plan / PlanRun / Job / DeviceLease / StepTrace` 数据底座，不得另起独立任务系统。
2. 控制面与 Agent 必须针对刷机流水线引入主机级刷机通道并发度 `K`（首期聚焦 MTK `adb_reboot`，默认同主机常量 **`K = 1`**）：同一时刻同一台主机最多允许 `K` 个刷机通道作业持有通道并处于 `RUNNING`，其余同主机排队作业保持 `PENDING`。
3. 方向 C 已通过 PR `#4289` 合入 `main`；方向 B（仅在 Agent 侧局部并段）不作为终态目标，若作过渡止血，实施者必须将“控制面通道准入 + Agent 刷后执行保障均生效”作为明确退出条件。

### D2 刷机通道作业识别谓词、统一 `K` 配额与修订 ADR-0063 D4.5

1. `backend/agent/contracts/vbus_flash.py` 中的 `is_vbus_flash_init` / `is_vbus_flash_lifecycle` 必须继续严格限定 `trigger_mode == "vbus_cycle"`，不得放宽至 `adb_reboot`，以维持 ADR-0063 D4 离线设备准入与健康过滤例外的边界。
2. **共享谓词 `is_flash_lane_pipeline(pipeline_def)`**：契约包 `backend/agent/contracts/` 必须新增独立谓词 `is_flash_lane_pipeline(pipeline_def)`（供控制面 `agent_claim.py`、回收器 `recycler.py` 与 Agent `PipelineEngine` 共用）。当且仅当 `lifecycle.init` 中存在至少一条已启用（`enabled is not False`）且 `action` 属于 `_FLASH_LANE_ACTIONS = {"script:flash_firmware", "script:flash_firmware_unisoc", "script:flash_firmware_unisoc_bsl"}` 的步骤时，判定为**刷机通道作业**。该判据不依赖固定前导前缀，完整覆盖 `flash_unisoc.json`（`flash_preflight_unisoc → check_device → flash_firmware_unisoc → oobe_skip`）、`flash_unisoc_bsl.json`（`check_device → flash_firmware_unisoc_bsl → oobe_skip`）与 MTK 全部 `adb_reboot`/`vbus_cycle` 刷机模板。
3. **修订 ADR-0063 D4 第 5 条并统一 `K` 配额（含 `_recover_unconfirmed_claims`）**：
   - 本 ADR 正式修订 [ADR-0063](./ADR-0063-vbus-cycle-flash-without-adb.md) D4 第 5 条「`vbus_slots` 是独立 host 级并发上限」表述：控制面不得并存 `vbus_slots` 与 `K-Lane` 两套独立刷机并发上限，主机级刷机并发上限统一归口为单一配置 **`K`**（首期控制面默认 **`K = 1`**）；`vbus_slots`（来自 Agent 槽位映射声明）降级为**仅控制是否允许认领离线 `vbus_cycle` 候选设备的开关门控**（`vbus_slots > 0` 时放行满足 ADR-0063 D4 条件的离线 `vbus_cycle` 候选；旧版 Agent 不带 `vbus_slots` 或 `vbus_slots == 0` 时仅放行常规在线健康的非 `vbus_cycle` 刷机通道作业）。
   - 控制面 `claim_agent_jobs` 在同一 `Host FOR UPDATE` 事务内必须先执行 `_recover_unconfirmed_claims` 并将已重投递（redelivered）且仍占用通道的 `is_flash_lane_pipeline` 作业计入 `active_lanes`；随后统计同主机全部 `status == RUNNING`、命中 `is_flash_lane_pipeline` 且 `coalesce(execution_state, '') NOT IN ('WAITING_BARRIER', 'PATROL_SLEEP')` 的作业数作为 `active_lanes`，按 `available_lanes = max(0, K - active_lanes)` 计算可发放通道数（不再在 `_recover_unconfirmed_claims` 中对非 `vbus_cycle` 刷机走 `normal_slots` 扣减而绕过 `K`）。
   - 普通名额段（`agent_claim.py` 第 6a 步）必须过滤掉全部满足 `is_flash_lane_pipeline` 的作业；通道发放段（第 6b 步）必须按 FIFO 顺序（`(created_at, id)`）从两类候选中在 `available_lanes` 上限内统一择优发放：在线健康设备上的非 `vbus_cycle` 刷机通道作业，以及在 `vbus_slots > 0` 且满足 ADR-0063 D4 离线豁免（非 `ERROR`、非 `unauthorized`）设备上的 `vbus_cycle` 作业。

### D3 控制面发通道、Agent 连续持槽与可验收释放点

1. 控制面必须在同一主机 `claim` 事务内完成跨 PlanRun 的通道配额判断、`PENDING → RUNNING` 跃迁与 `DeviceLease(JOB)` 获取。
2. **刷后连续持 permit 不变量**：
   - 对于命中 `is_flash_lane_pipeline` 的作业，Agent `PipelineEngine` 在获取到首个属于刷机流水线临界后继窗口的 `OperationScheduler` permit（即从命中 `_FLASH_LANE_ACTIONS` 的步骤开始）后，**必须连续持有该同一通用 permit 穿过最小后继集，不得在最小后继集步骤之间释放并重新入队 `OperationScheduler`**；
   - 最小后继集定义为 `init` 阶段内紧随 `_FLASH_LANE_ACTIONS` 步骤之后、直至下一个非刷后清理步骤或 `WAITING_BARRIER` / `patrol` 之前连续启用的 `script:oobe_skip`、`script:ensure_root`、`script:check_device`；
   - 在连续持 permit 期间，各步骤仍必须独立执行自身的步骤级超时控制、步骤轨迹上报（`StepTrace`）以及 ADR-0065 `atomic_group` 中止排空与欠账语义；仅当整段最小后继集完成、或任一步失败/被中止收敛时，Agent 才可在 `finally` 中释放该 permit。
3. **通道释放终点集合**：控制面必须仅当持有通道的 Job 满足以下任一条件时，将其移出 `active_lanes`（释放通道给同主机下一台待刷设备）：
   - 完成 `init` 刷机恢复流水线并进入 `WAITING_BARRIER` 或 `PATROL_SLEEP`（释放点必须早于任何跨设备 barrier，避免如 PlanRun 1242 的先到设备持通道死锁同伴）；
   - 到达任一终态（`COMPLETED`、`FAILED`、`ABORTED`）；
   - 因 Agent 断联或重启经恢复/回收流程结算为 `UNKNOWN` 终态或释放 `DeviceLease(JOB)`。
   - 当 `flash` 刚结束但最小后继集尚未完成、`execution_state` 为空（刚认领尚未首报心跳）、或处于 `atomic_group` 排空收尾（`finishing`）期间，控制面不得将通道视为空闲。

### D4 排队投影与 `#3976` 回收器防误杀判据

1. 未拿到通道的同批及跨 PlanRun 刷机设备必须继续以 `PENDING` Job 留在控制面队列中；前端作业视图必须将其投影展示为「等待刷机通道」。
2. 设备排他占位必须继续由现有活跃 Job 唯一约束体现，`DeviceLease(JOB)` 仅在真正 `claim` 拿到通道时建立；用户取消排队中的 `PENDING` 作业时，控制面必须直接终止该作业。
3. **覆盖 `#3976` 的 `recycler` 加合推迟判据**：
   - `backend/scheduler/recycler.py` 对命中 `is_flash_lane_pipeline` 的 `PENDING` 作业**必须保留现有 `host_has_running_job` 保护**（即同主机存在任意非终态 `RUNNING` 作业——**包含**处于 `WAITING_BARRIER` / `PATROL_SLEEP` 状态的作业——均不得判定为 `pending_timeout`）；回收器不得用 `active_lanes > 0` 取代 `host_has_running_job`，亦不得将 `active_lanes == 0` 单独等同于可回收；
   - 在 `host_has_running_job` 为假（例如 `K=1` 串行两台交接的短暂无 `RUNNING` 空闲窗）时，若同时满足：**目标主机在线（`Host.status == ONLINE` 且心跳未超期）** 且 **同主机最近一次已终态刷机通道作业的 `ended_at`（若为空则取 `last_progress_at`）距当前时间未超过交接宽限期 `flash_lane_handoff_grace_seconds`**（具体阈值在批次规划阶段按心跳与认领周期标定），回收器必须推迟 `pending_timeout`；
   - 当且仅当 `~host_has_running_job` 成立 **且**（主机已失联超期 **或** 超出 `flash_lane_handoff_grace_seconds` 仍无新通道认领进展）时，回收器必须正常将其收口为 `pending_timeout`。

### D5 复用 ADR-0065 / B12 语义与同机互斥边界

1. 刷机流水线中的不可中断临界区保护、中止排空与完整性欠账语义，必须复用 [ADR-0065](./ADR-0065-graceful-abort-critical-section-and-finishing-projection.md)（`atomic_group` / `FinishingGuard`）。
2. 控制面与 Agent 实施者必须共同校验认领回包丢失（`_recover_unconfirmed_claims`）、Agent 重启恢复（`UNKNOWN → RESUME`）以及未支持新通道能力标记的旧版 Agent 兼容路径。
3. MTK（`flash_firmware`）、展锐 fastboot（`flash_firmware_unisoc`）与展锐 BSL（`flash_firmware_unisoc_bsl`）共用主机级刷机锁 `/tmp/stp-flash-firmware.lock`；首期虽聚焦 MTK `adb_reboot`，批次验收仍必须覆盖上述仍可进入同一主机的全部刷机路径的同机互斥。

### D6 `K ≥ 2` 演进准入门槛

1. 后续将单主机 `K` 提升至 `≥ 2` 之前，架构与实施验证必须先完成以下四项实测并提交 Owner 裁决配额：
   - USB 主控 / 根 Hub 与物理端口拓扑隔离验证（避免多路写大分区与邻口重枚举相互拖垮）；
   - 刷机工具（`SPFlashToolV6` / `flash_tool` / `spd_dump`）同宿主多实例 `-p` 并发无共享状态竞争验证；
   - 邻口 `authorized=0` 门控与并发实例互不干扰策略；
   - 单通道失败、重启或断电隔离时的局部恢复边界。

---

## §3 交付方式与最低验收门槛

1. **交付方式**：本 ADR 经独立复核与 Owner 裁决转 `Accepted` 后，按 [ADR-0058](./ADR-0058-planned-batch-execution.md) D7 走批次规划与交付。
2. **最低验收场景**：
   - 同主机 15 台设备集中下发 MTK `adb_reboot` 刷机；
   - 同主机两个刷机 PlanRun 同时排队，以及同主机 `vbus_cycle` 与 `adb_reboot`/展锐混排（验证统一 `K=1` 配额与 ADR-0063 D4.5 修订）；
   - 同主机认领丢包重投递（`_recover_unconfirmed_claims` 计入 `active_lanes` 且不超 `K`）；
   - 两台刷机交接间的短暂无 `RUNNING` 空闲窗（验证 `#3976` 不误杀）、长 barrier 等待不误杀、以及主机失联/超宽限期后的正常 `pending_timeout` 收敛；
   - 混合计划（刷机 + 后续测试）跨设备 barrier 提前放通道验证；
   - 并行长稳测试占用 `OperationScheduler` 时，`flash` 至 `oobe_skip` 连续持 permit（不重新入队、间隔无明显排队延迟）；
   - Agent 重启恢复（`UNKNOWN → RESUME`）与用户主动中止（`abort` / `atomic_group`）。
3. **关键观测指标**：逐台记录 `flash COMPLETED → oobe STARTED` 时间间隔，并以目标版本设备 OOBE 自动关机/超时时限作为硬通过线。
