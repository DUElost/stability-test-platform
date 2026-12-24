# ADR-0073：V2 六阶段测试工作流骨架与执行模型

- 状态：**Accepted** v1.1（2026-12-09 Owner 裁决授权 V2 架构重构与修订既有约束，2026-12-10 初版定稿；2026-12-21 v1.1 修订：依 `#4541` / `#4523` / `#4576` Owner 裁定，将 V1 退役时机后移至生产 V1→V2 切换后的独立退役里程碑，并对齐 `ADR-0078 v1.1` 保留六阶段编排模型、摒弃重型前端编排 UI 与 `V2-S5` 无前端 Agent 触发定位）
- 优先级：P0
- 目标里程碑：M8
- 日期：2026-12-10
- 版本记录：
  - v1.0（2026-12-10）：初版定稿，承接 [`2026-12-08-test-plan-workflow-skeleton.md`](../design/2026-12-08-test-plan-workflow-skeleton.md) v1.0 与 Owner 2026-12-09 业务策略裁定，确立 V2 原生六阶段状态机、刷机双模式共存、`LaunchReceipt`、4C 自定义循环、后置 `5A/5B/5C` 三分及分级 `force` 中止契约。
  - v1.1（2026-12-21）：依 Owner 2026-12-21 裁定（`#4541#issuecomment-7903519608`、`#4523#issuecomment-7903520320`、批次 `V2-S4` `#4576` v1.2）修订 D1.2 与 §5——将 V1 `lifecycle` 兼容截止点与三段式编排路径物理退役由竖切 4 后移至「整套 V2 完成并完成生产 V1→V2 切换后」的独立退役里程碑，拆清 `V2-S4`（六阶段运行监控/分级强停/交付，摒弃重型前端编排 UI）、`V2-S5`（无前端 Agent 触发）与 `4C` 独立切片边界。
- 决策者：Owner（2026-12-09 裁决授权并拍板、2026-12-21 `#4541`/`#4523`/`#4576` v1.1 修订裁决）；起草：Antigravity（本地工作面）；v1.1 修订：Claude Code（批次 `V2-S4` U0）
- 标签：工作流骨架, 执行引擎, 刷机, 设备归还, V2宪章
- 归属域：semantic-ownership pipeline-action-model
- 关联：
  [`2026-12-08-test-plan-workflow-skeleton.md`](../design/2026-12-08-test-plan-workflow-skeleton.md)（V2 测试计划工作流总纲）；
  [ADR-0014](./ADR-0014-pipeline-execution-engine.md)、[ADR-0016](./ADR-0016-deprecate-base-test-case.md)、[ADR-0020](./ADR-0020-plan-step-one-shot-migration.md)（现行三段式与 `script:` 模型，由本 ADR 在 V2 路径修订）；
  [ADR-0019](./ADR-0019-android-device-lease-and-capacity-scheduling.md)（`DeviceLease` fencing token，完整继承）；
  [ADR-0048](./ADR-0048-execution-status-semantics-v2.md)（执行链与业务结论分离，完整继承）；
  [ADR-0061](./ADR-0061-device-return-contract.md)、[ADR-0063](./ADR-0063-vbus-cycle-flash-without-adb.md)、[ADR-0065](./ADR-0065-graceful-abort-critical-section-and-finishing-projection.md)（设备归还、VBUS 刷机与收尾临界区，由本 ADR 修订分工）；
  [ADR-0069](./ADR-0069-flash-pipeline-lane-scheduling.md)（刷机 K-Lane 互斥，完整继承）；
  [ADR-0070](./ADR-0070-plan-run-subplan-tree-and-log-rollup.md)（`root_plan_run_id` 根任务树，完整继承）；
  [ADR-0074](./ADR-0074-v2-control-plane-async-nats-jetstream.md)、[ADR-0075](./ADR-0075-v2-go-agent-and-privilege-runtime.md)、[ADR-0076](./ADR-0076-v2-zero-mount-object-store-and-log-funnel.md)、[ADR-0077](./ADR-0077-v2-root-tree-finalization-and-jira-delivery.md)、[ADR-0078](./ADR-0078-v2-frontend-openapi-ws-and-workbench.md)（V2 宪章同组 ADR）。

---

## 1. 背景

现行平台沿用三段式 `lifecycle = {init, patrol, teardown}` 与唯一动作格式 `script:<name>`（ADR-0014 / ADR-0016 / ADR-0020）。在 78+ 主机、291 条 Open Issue 的生产实证中，三段式抽象已被六类结构性矛盾撑破：

1. **刷机与软件前置混装**：刷机塞在 `init` 中，迫使系统靠脚本下标反推（`vbus_flash.py`），在刷机前误跑软件级 `init_return_check`（`#4004`、`#4368`），且刷机临界区失败产生 `flash_integrity` 欠账后缺少受控原地重刷自愈出口（`#4398`）；
2. **启动器与前置混写且计时失真**：`pipeline_engine.py` 在 `init` 前即赋值 `init_completed_at`，导致刷机/前置/barrier 耗时侵占有效测试时长 `timeout_seconds`；30 份脚本 helper 副本漂移（`#3498`），跨 run 续跑造成状态污染（`#3488`）；
3. **循环阶段无法承载自定义拉取**：单周期 `_run_patrol_loop` 与共享 `failure_streak` 退避无法安全隔离设备进程监控（4A）、日志逐层筛选（4B）与特殊日志自定义脚本循环（4C）；
4. **后置解除与结果收取混同**：`teardown` 混放设备解除与日志收取，导致收取失败升级为锁机欠账（`#3837`、`#3867`、`#118`），并滋生按专项名硬编码过滤（GPU）；
5. **`force` 强杀语义一刀切**：`force=true` 粗暴跳过全部后置导致手机端 `MonkeyTest.sh` 等压测进程变成幽灵进程并批量触发欠账（`#4420`）。

Owner 于 2026-12-09 明确授权通过正式 V2 宪章 ADR 修订既有约束，以原生六阶段状态机取代旧三段式补丁。

---

## 2. 决策

> 以下 D1–D6 节规则句遵循 [ADR-0059](./ADR-0059-contract-and-sop-writing-conventions.md) 写作约定：仅使用「必须 / 不得 / 建议 / 可以」，并写明执行者。

### D1 原生六阶段状态机与双形态动作

1. 平台编排层与 V2 执行引擎必须以原生六阶段顺序建模单机与 PlanRun 生命周期，并在阶段 6 之后挂接独立交付物层：
   - **阶段 1 `FLASH`（刷机）**：ADB / VBUS 同构硬件交付阶段；
   - **阶段 2 `PRE_TEST`（测试前置）**：环境就绪、时钟同步、磁盘水位检查、网络供给、APK 与日志开关准备；
   - **阶段 3 `TEST_LAUNCH`（测试启动）**：轻量专项测试点火门与活跃实证；
   - **阶段 4 `LOOP`（循环）**：三条正交解耦轨道——`4A` 设备端测试进程监控、`4B` 设备端日志拉取与逐层筛选、`4C` 自定义脚本循环；
   - **阶段 5 `POST_TEST`（测试后置）**：显式三分为 `5A` 设备解除（`Device Disarm`）、`5B` 可选结果收取（`Result Collect`）、`5C` Agent 端清理（`Agent Cleanup`）；
   - **阶段 6 `FINALIZATION`（测试结束）**：控制面根任务树（`root_plan_run_id`）收敛与只读三维投影；
   - **最终交付物（`DELIVERABLE`）**：以双平台 JIRA 待提单数据报表为核心出口（细则见 ADR-0077）。
2. V2 编排动作格式必须支持 `builtin:<driver>`（Go Agent 内置高频原生驱动）与 `script:<name>`（外置受管脚本与厂商工具适配器）双形态，取代「唯一 `script:<name>`」硬约束；过渡期内，控制面必须保持对 V1 `lifecycle` 计划快照的向后兼容，直至整套 V2 完成并完成生产 V1→V2 切换后在独立退役里程碑中退役 V1。
3. 实施者不得将本阶段状态枚举直接替换 PostgreSQL `PlanRun.status` 既有终态枚举；持久化终态必须继续继承 ADR-0048 终态语义，阶段进度归属实时运行态与只读投影。

### D2 阶段 1 刷机：独立硬件交付与双编排模式共存

1. 控制面与 V2 执行引擎必须同时支持两种刷机编排形态，且底层共享同一套阶段 1 硬件交付状态机与主机级 K-Lane 互斥（继承 ADR-0069）：
   - **单 Plan 内置阶段 1 刷机**：同一 `Plan` 内依次编排 `1.FLASH → 2.PRE_TEST → 3.TEST_LAUNCH → 4.LOOP → 5.POST_TEST`，适合一键刷机开测；
   - **独立刷机 Plan 级联触发**：独立刷机 `Plan` 仅执行 `1.FLASH`，终态完成后经既有 `next_plan_id` / `root_plan_run_id`（ADR-0070）自动衔接下游专项测试 `Plan`，适合一次刷机复用多轮专项与按批独立控并发。
2. V2 执行引擎进入 `1.FLASH` 阶段前必须跳过软件级 `init_return_check`（消除 `#4004`/`#4368` 误伤），仅校验主机 K-Lane 许可、不可变固件清单（`products + models + scatter/pac sha256`，根治 `#3762`/`#4367`）与设备目标槽位。
3. 对持有 `flash_integrity` 欠账的设备，控制面必须支持受控原子重刷任务在 `MAINTENANCE ↔ JOB` 闭环中原地消费并清偿该欠账（根治 `#4398`），不得形成刷机死锁。

### D3 阶段 2 测试前置与阶段 3 测试启动（`LaunchReceipt`）

1. 平台必须将「阶段 2 测试前置」与「阶段 3 测试启动」严格解耦：阶段 2 仅负责幂等环境准备（含统一 `/data` 水位检查、时钟同步、`log_prepare` 与网络供给）；阶段 3 仅负责启动目标专项执行体并产出结构化 `LaunchReceipt`。
2. V2 执行引擎必须在阶段 3 全部目标启动器产出有效 `LaunchReceipt`（包含进程/执行体活跃实证、启动时间戳与段级意图）且通过齐步 barrier 进入阶段 4 之刻，才开始扣减有效测试时长 `timeout_seconds`。
3. 实施者必须彻底移除 `powercycle` 与 `sleep` 的跨 Run 计数保存与续跑分支（`#3488`）；每次 `PlanRun` 的阶段 3 启动均为独立全新起点。

### D4 阶段 4 循环：4A / 4B / 4C 三轨正交解耦

1. V2 循环引擎必须将 4A（进程监控）、4B（日志采集与筛选）与 4C（自定义脚本循环）运行在彼此独立的调度定时器与故障隔离域中：
   - **4A 进程监控**：必须以 `sys.boot_completed=1` 作为在线真就绪基线判据（根治 `#4222`），并在每次周期核验专项执行体存活与段级进展；
   - **4B 日志逐层筛选**：采集器必须在「阶段 2 完成 → 阶段 3 点火前」冻结基线水线后启动（细则见 ADR-0076），不得在刷机/前置期提前拉取旧 dump；
   - **4C 自定义脚本循环**：每个自定义脚本组必须持有独立执行周期、超时上限、非致命故障退避（4C 失败不得污染 4A `failure_streak` 或误杀主测试）及独立对象存储产物前缀 `stp-custom-artifacts/`。

### D5 阶段 5 测试后置三分、分级 `force` 中止与终态确认闭环

1. V2 执行引擎必须将测试后置显式三分为：
   - **`5A Device Disarm`（强制解除）**：停止设备端压测执行体、恢复受控状态并经设备侧回读验证；全部稳定性专项义务族（**`mtbf`、`power-cycle`、`gpu`、`monkey`、`sleep`、`aging-ddr`、`usb_net`、`flash_integrity`**，完整保留 `device_return.py` 既有 `mtbf_setup → mtbf_finish` 等 OSM/常驻执行体足迹关系）必须纳入统一 `OBLIGATION_FAMILIES`。步骤执行成功本身**不得**直接等同于设备已归还；仅当逐专项回读判定非 `confirmed` 时，控制面才必须按 ADR-0061 规则建立对应义务族的 `MAINTENANCE` 欠账租约（继承 ADR-0019 / ADR-0061）；
   - **`5B Result Collect`（尽力结果收取）**：执行终态尾段日志扫描与摘要上报；`5B` 失败必须记录证据缺口，但**不得**建立锁机 `MAINTENANCE` 欠账（根治 `#3837`/`#3867`/`#118`）；
   - **`5C Agent Cleanup`（Agent 端清理）**：排空本地采集协程、释放主机锁与并发许可，严格遵守 ADR-0062 I4 原件保留护栏。
2. **唯一终态边界、逐专项 6 值解除语义与保租约 ACK 闭环（继承 `07-execution-protocol.md` §1/§3 与 ADR-0061 D3/D4）**：
   - `StageProgressEvent` 仅承载非终态过程进度，控制面**不得**据此落作业终态或释放 `ACTIVE` 租约；
   - V2 作业终态写入唯一入口必须为 `JobCompletionReport`（语义等价于 V1 `POST /api/v1/agent/jobs/{id}/complete`），必须携带 `execution_epoch`、`lease_fencing_token`、`terminal_payload_digest` 幂等摘要、`teardown_status` 元数据（遵循 ADR-0048：后置结果不改变作业 `terminal_status`）以及逐义务族的 `FamilyDisarmResult` 列表（完整保留 ADR-0061 六值机器语义：`confirmed` / `executed_unverified` / `failed` / `readback_failed` / `not_executed` / `incomplete`）；
   - 控制面必须在单次原子事务内完成终态落库与同一入口租约处置（释租约或转 `MAINTENANCE` 欠账），并向 Agent 回发 `JobCompletionAck`；Agent 在收到终局 ACK（`ACCEPTED` / `IDEMPOTENT_DUPLICATE` / `STALE_EPOCH_OR_LEASE` / `PAYLOAD_CONFLICT`）前，必须将终态报告持久化于本地磁盘 Outbox 并重试，控制面在收到 Agent 终态 ACK 或超过保租约中止宽限前**不得**提前释放 `ACTIVE` 租约。
3. 控制面与 V2 执行引擎必须按以下两档执行 `force` 强制中止（根治 `#4420`）：
   - **默认 `force=true`（`skip_disarm=false`）**：立即终止主循环与失控主步骤并跳过耗时的 `5B Result Collect`，但**必须**保留有界 `5A Device Disarm`（默认硬上限 ≤30s，执行快速停进程与基础解除）；若设备离线或超时 30s 未达成，立即停止等待并经 `JobCompletionReport` 如实上报 `incomplete` / `not_executed`，由控制面在终态事务内释放 `ACTIVE` 租约并按 ADR-0061 规则登记欠账；
   - **极端硬跳过（`force=true` 且显式二次强确认 `skip_disarm=true`）**：立即强杀主进程、跳过 `5A` 与 `5B`，经 `JobCompletionReport` 上报 `not_executed`（`skipped_by_operator=true`），由控制面同步释放 `ACTIVE` 租约并将受影响设备显式登记为对应专项 `MAINTENANCE` 欠账（含操作人审计留痕）。

### D6 必须继承的安全护栏与不变量

实施者在全部 V2 重构中必须完整保留并继承以下既有护栏：

1. ADR-0019 的 `DeviceLease` 独占租约与单调 `fencing_token`；
2. ADR-0048 的执行状态与测试业务结论分离原则；
3. ADR-0069 的主机级刷机 K-Lane 互斥通道调度；
4. ADR-0070 的 `root_plan_run_id` 通用父子根任务树模型。

---

## 3. 备选方案与权衡

- **备选 A（继续在 `init/patrol/teardown` 上增量打补丁）**：不采用。现有 291 条 Open Issue 中超过 60% 的高优故障直接源于三段式职责混装，继续打补丁只会持续抬高特判数量与维护税。
- **备选 B（强制拆分刷机与测试，彻底禁止单 Plan 内置刷机）**：不采用。日常版本验证中「一键刷机并开跑 72h Monkey」是高频操作，双模式共享同一阶段 1 状态机即可兼顾直觉体验与级联复用。
- **备选 C（`force` 强杀继续一刀切跳过 5A）**：不采用。实证 `#4420` 表明跳过 5A 会遗留后台幽灵压测进程污染后续任务；默认保留 ≤30s 有界 5A 既控制停单延迟又防止设备脱缰。

---

## 4. 影响与修订边界

- **修订的既有 ADR**：`ADR-0016`、`ADR-0020`（新增 V2 六阶段与 `builtin:*` 动作形态）、`ADR-0061`（拆分 5A/5B 欠账边界与刷机免软件前检）、`ADR-0063`（移除脚本下标推断）、`ADR-0065`（升级分级 `force` 语义与 `flash_integrity` 原子重刷自愈）。
- **契约与原型影响**：`contracts/proto/agent_v2.proto` 直接按本 ADR 阶段枚举与 `AbortCommand(force, disarm_timeout_seconds, skip_disarm)` 建模。

---

## 5. 落地与验证

- **阶段 0（`V2-S0`）**：本 ADR 与 `contracts/proto/agent_v2.proto` 同批落地；
- **竖切 2（`V2-S2`）**：Go Agent `internal/engine/` 实现原生六阶段引擎、`LaunchReceipt`、4C 轨道与分级 `force`，经三阶真机验证放量；
- **竖切 4（`V2-S4`）**：上线六阶段运行监控、分级强停与根任务树零挂载双段交付闭环（保留本 ADR 六阶段编排模型，摒弃重型前端编排/执行 UI，见 [ADR-0078](./ADR-0078-v2-frontend-openapi-ws-and-workbench.md) v1.1），全部验证在 `15.201`（原 `8.31`）预演场地完成，对现网 V1 零影响；
- **竖切 5（`V2-S5`）与 `4C` 独立切片**：落地原生六阶段无前端 Agent 触发 REST API 与外部 Skill（`#4541`），并将 `4C` 自定义脚本循环（`#4523`）作为独立一等切片解耦推进；
- **独立退役里程碑（生产 V1→V2 切换完成后）**：整套 V2 开发验收完成并完成生产 V1→V2 切换后，物理退役 V1 三段式编排路径。

---

## 6. 关联实现与文档

- 总纲设计：[`docs/design/2026-12-08-test-plan-workflow-skeleton.md`](../design/2026-12-08-test-plan-workflow-skeleton.md)
- Wire 契约：`contracts/proto/agent_v2.proto`
- 语义归属表：[`docs/design/2026-semantic-ownership.md`](../design/2026-semantic-ownership.md)
