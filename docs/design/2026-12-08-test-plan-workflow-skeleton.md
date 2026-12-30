# 测试计划主工作流骨架设计（Test Plan Workflow Skeleton）

> **最后更新**：2026-12-30  
> **状态**：**v1.0（Owner 已定型 V2 工作流骨架与顶层技术选型）**——基于 2026-12-09 代码基线与全量 291 条 Open Issue 审计，完成端到端六阶段主工作流骨架（§1–§8）、第一性原理缺陷归簇与旧路径淘汰清单（§9）及 V2 顶层技术架构总纲（§10：控制面 `PG + NATS JetStream`、Go 单二进制 Agent + 提权器、15.4 本机部署轻量对象存储与全网 Agent 零挂载、ADR 授权修订清单与平滑切换策略）；本总纲为后续正式 V2 宪章 ADR 与分批实施的唯一架构蓝图，不直接改写现行 V1 执行协议或数据库结构。  
> **代码基线**：`main@1272729e7`（实测基线：~32.7 万行代码 / 73 份 ADR / 177 份迁移 / 319 个环境变量 / 56 个脚本目录 / 291 条开放 Issue）  
> **定位**：定义稳定性测试管理平台 V2 端到端测试计划主工作流骨架（**刷机 → 测试前置 → 测试启动 → 循环 → 测试后置 → 测试结束 → 最终交付物**）与第一性原理技术架构总纲。  
> **关联权威文档**：  
> - 主链路与硬契约：[`01-execution-pipeline.md`](./01-execution-pipeline.md)、[`07-execution-protocol.md`](./07-execution-protocol.md)、[`05-data-model.md`](./05-data-model.md)  
> - 设备日志链路：[`2026-device-log-chain-contract.md`](./2026-device-log-chain-contract.md)、[`2026-log-chain-global-semantics.md`](./2026-log-chain-global-semantics.md)、[`2026-scan-upload-merge-contract.md`](./2026-scan-upload-merge-contract.md)  
> - 领域与前端 IA 重构：[`2026-12-07-domain-and-frontend-ia-redesign.md`](./2026-12-07-domain-and-frontend-ia-redesign.md)  
> - 关联 Accepted ADR：ADR-0012（后处理与 JIRA）、ADR-0019（设备租约）、ADR-0020（Plan-Step 模型）、ADR-0022（巡检心跳）、ADR-0025/0028/0032（设备日志与双平台并行）、ADR-0030（MTBF 套件）、ADR-0043（中止宽限）、ADR-0048（执行状态语义）、ADR-0052（终态聚合解耦）、ADR-0056（终态事实层）、ADR-0061（设备归还）、ADR-0062（先去重再上传代表证据）、ADR-0063（VBUS 切电刷机）、ADR-0064（固件缓存与传输限流）、ADR-0065（收尾护盾与刷机临界区）、ADR-0066（统一网络供给）、ADR-0067（项目日志预设）、ADR-0068（段级执行证据）、ADR-0069（刷机 K-Lane 通道调度）、ADR-0070（父子 PlanRun 树与根级聚合）、ADR-0072（专项分类注册表）

本文术语沿用 [`05-data-model.md`](./05-data-model.md)、[`2026-storage-roles-and-aliases.md`](./2026-storage-roles-and-aliases.md) 与 [`2026-log-chain-global-semantics.md`](./2026-log-chain-global-semantics.md) 中的推荐名（如 `Plan` / 测试方案、`PlanRun` / 专项任务、`JobInstance` / 单机作业、`Agent host`、中心存储），规则句按 [ADR-0059](../adr/ADR-0059-contract-and-sop-writing-conventions.md)（[`writing-conventions.md`](../development/writing-conventions.md)）书写，仅使用「必须 / 不得 / 建议 / 可以」并写明执行者。

---

## 0. 背景：为何重构测试计划工作流骨架

当前平台自 ADR-0020 起采用 `init → patrol → teardown` 三段式单机执行骨架（`pipeline_def.lifecycle`）。随着大规模长稳测试、无 ADB 切电刷机、设备归还契约、设备日志先去重再上传、父子 `PlanRun` 树与 JIRA 交付闭环等能力逐步落地，现行三段式表达暴露出四处结构性混杂：

1. **`init` 阶段职责过载**：把「刷机（固件写包 + OOBE）」「测试前置（环境检查、时钟同步、日志配置、网络供给、静态资源下发）」「测试启动（专项测试启动器点火、建立设备足迹、开启有效施压）」全部平铺在同一个 `init` 数组中，导致环境准备失败与启动器失败混同、刷机调度与临界区边界需要靠脚本名谓词反推、有效测试起点不显式。
2. **「循环」阶段多轨割裂**：`patrol` 只显式表达单机脚本周期，而设备异常日志的实时拉取与逐层筛选链（拉取 → 本机扫描汇总 → 控制面跨机合并 → 代表证据同步）藏在 `JobSession` 与后台 SAQ 流水线中；同时缺乏一等的「自定义脚本循环」抽象来承接特殊日志拉取或定制采样需求，容易倒逼研发把非标准动作塞进进程监控脚本或标准 Watcher。
3. **单机清理与平台结束职责跨层**：`teardown` 解决的是单台设备与 Agent host 的环境清理与足迹解除，而平台控制面围绕 `PlanRun` 终态所做的聚合、状态判定、欠账交接、计划链触发、终态日志收齐与留存起算分散在多个服务模块中，缺少统一的工作流阶段视角。
4. **交付出口未纳入主工作流闭环**：测试计划跑完只代表执行链到达终态，不代表交付物就绪；需要将「JIRA 待提单数据报表」显式确立为主工作流的终点交付物，贯通从执行到问题交付的完整链路。

本次重构的目标，是在充分复用既有数据与协议底座的前提下，**把测试计划的主工作流显式收束为「六阶段 + 最终交付物」标准骨架**，作为后续领域建模、编排器重构、Agent 引擎演进与前后端交互设计的共同语言。

---

## 1. 主工作流骨架总览（六阶段 + 最终交付物）

### 1.1 端到端流程骨架图

```mermaid
flowchart LR
    S1["1. 刷机 (可选)\nADB 刷机 / VBUS 刷机"]
    S2["2. 测试前置\n环境就绪与资产准备"]
    S3["3. 测试启动\n专项测试启动器"]

    subgraph S4["4. 循环 (运行期三类并行轨道)"]
        direction TB
        L1["4A. 设备端测试进程监控\n确认测试持续有效运行"]
        L2["4B. 设备端日志拉取与逐层筛选\n拉取 -> 扫描 -> 合并 -> 同步"]
        L3["4C. 自定义脚本循环\n特殊日志拉取与定制采样"]
    end

    S5["5. 测试后置\n设备端与 Agent 端清理归还"]
    S6["6. 测试结束\n平台端 PlanRun 状态处理与收口"]
    OUT["最终交付物\nJIRA 待提单数据报表 (含冻结清单与代表证据)"]

    S1 -->|"稳定在线 ADB 态"| S2
    S2 -->|"环境就绪 (未点火)"| S3
    S3 -->|"负载已激活 + 锚点已登记"| S4
    S4 -->|"到点 / 完成 / 中止 / 异常退出"| S5
    S5 -->|"终态 + 解除结果回报 /complete"| S6
    S6 -->|"根树终态 + 末轮日志收齐就绪"| OUT
```

### 1.2 阶段职责、执行面与交接总表

| 序号 | 阶段名称 | 核心职责 | 主执行面 | 粒度 | 能否省略 / 独立 | 退出与交接锚点 |
|---|---|---|---|---|---|---|
| **1** | **刷机** | 将设备烧录至目标软件版本并完成开机与 OOBE 跳过 | Agent host + 设备端（控制面做通道与临界区协同） | 单机作业 `JobInstance` | 可省略（不刷机直接测）；也可独立成刷机计划 | 烧录与版本核验实证完成，设备进入在线 ADB 态，刷机通道释放 |
| **2** | **测试前置** | 完成归还检查、时钟/日志配置、网络供给与静态测试资产准备，使设备就绪 | Agent host + 设备端 | 单机作业 `JobInstance` | 常规稳定性专项必经；独立刷机计划可最小化 | 设备健康、时间与日志配置就绪、资源到位，且**尚未启动测试负载** |
| **3** | **测试启动** | 调用专项测试启动器激活真实负载，建立设备足迹并冻结运行期基线 | Agent host + 设备端 | 单机作业 `JobInstance` | 常规稳定性专项必经；独立刷机计划可省略 | 专项负载确认启动、足迹已登记、日志基线水线与段级意图已冻结 |
| **4** | **循环** | 稳态持续运行：进程监控（4A）+ 设备日志拉取与逐层筛选（4B）+ 自定义脚本循环（4C） | 设备端 + Agent host + 控制面 + 中心存储 | 单机持续 + 分区周期轮 | 常规长稳专项必经；一次性动作计划可省略 | 达到总时长、专项自报完成、人工中止或不可恢复故障，触发退出 |
| **5** | **测试后置** | 停止测试负载、解除设备足迹并回读验证、收取专项结果、清理 Agent 端会话/锁/暂存并回报终态 | 设备端 + Agent host | 单机作业 `JobInstance` | **任何已建足迹的结束路径均不得跳过解除** | `/complete` 唯一终态载荷与 `disarm_results` 送达（或落本地 outbox） |
| **6** | **测试结束** | 结算租约/欠账、聚合父 `PlanRun` 终态、编排通知/缓存/计划链与根树、驱动终态日志收齐与留存起算 | 平台控制面（协同 Agent 末轮扫描） | `PlanRun` 与根任务树 | 任何 `PlanRun` 必经 | `PlanRun` 终态落库、副作用完成、末轮/补充轮日志收齐并登记交付版本 |
| **交付** | **最终交付物** | 基于根任务树与去重事实层生成可复核、可受控导出的 **JIRA 待提单数据报表** | 平台控制面 + 中心存储（受控导出至外部共享根） | 根任务树 × 平台 × Build | 稳定性测试交付闭环出口 | A 段只读冻结（`PENDING_EXPORT`）→ 人工复核 → B 段导出终稿（`EXPORTED`） |

### 1.3 两层作用域与两种组合形态

1. **单机执行层（阶段 1–5）vs 平台收口层（阶段 6 + 交付物）**：
   - 阶段 1–5 以单台设备的 `JobInstance` 为主线在 Agent host 与设备端推进，由控制面提供准入、设备独占租约（`device_leases`）、刷机通道（K-Lane）、收尾护盾（`FinishingGuard`）与跨设备屏障协同。
   - 阶段 6 与最终交付物以平台端 `PlanRun` 及父子根任务树（`root_plan_run_id`，ADR-0070）为主线推进，负责跨设备、跨主机、跨补跑子计划的统一汇聚与交付。
2. **两种合法编排形态映射到同一骨架**：
   - **单 `Plan` 完整形态**：一个测试方案内顺序包含「刷机（可选）→ 测试前置 → 测试启动 → 循环 → 测试后置」，结束时统一进平台收口与交付。
   - **链式 `Plan` 组合形态**：将「刷机」编排为独立 `Plan`，经 `next_plan_id`（`chain_role="sequence"`）在刷机终态后自动串联下游「稳定性专项 `Plan`」（执行测试前置 → 测试启动 → 循环 → 测试后置）；补跑或兜底子计划（`catchup` / `fallback` / `append` / `manual_attach`）统一挂入同一 `root_plan_run_id` 根任务树。

---

## 2. 阶段 1：刷机（Flashing）

### 2.1 阶段定位

刷机是测试计划的可选首阶段（也可作为独立 `flash` 专项运行），核心目标是将目标设备从当前任意受控状态安全烧录至目标 Build，并恢复至可被「测试前置」接管的稳定在线 ADB 态。

### 2.2 两类刷机路径：ADB 刷机 vs VBUS 刷机

| 维度 | ADB 刷机（在线触发） | VBUS 刷机（无 ADB / 关机切电触发，ADR-0063） |
|---|---|---|
| **适用设备态** | 开机且 ADB 处于健康在线态（`ONLINE` + `adb_state=device`） | 关机态（如 MTK `0e8d:2046`）、User 版本禁调试、或系统假死无 ADB |
| **平台与现行脚本** | MTK `flash_firmware`（`trigger_mode="adb_reboot"`）；展锐 fastboot `flash_firmware_unisoc`；展锐 BSL 静默直刷 `flash_firmware_unisoc_bsl` | MTK `flash_firmware`（`trigger_mode="vbus_cycle"`）；支持 V5（`flash_tool` 行缓冲 + tty 历史合并核对）与 V6（`SPFlashToolV6`）；展锐 BSL VBUS 分支 `flash_firmware_unisoc_bsl_vbus`（`trigger_mode="vbus_cycle"`，ADR-0080） |
| **进下载模式方式** | 经 `adb reboot` / fastboot / autodloader 协议切入烧录口 | 经 root 属主槽位映射 `/etc/stp-agent/usb-power-slots.json` + 窄提权 `stp-agent-priv usb-power`（ADR-0037 D8）逐口断电放电（默认 12s）后，在工具就绪回调中重新上电触发；MTK 触达 BROM/Preloader，展锐 BSL VBUS 走 PC-tool 入口握手进入 high-speed autoloader（ADR-0080） |
| **端口隔离与防误刷** | 刷机前可做 `flash_preflight` / 指纹路由（`2026-08-honor-flash-firmware-routing.md`）与邻口门控 | 强制端口绑定 `-p <槽位口>`，逐行校验工具回显绑定口；非 Linux 或关绑定直接取锁前失败；任何绑定歧义或刷后异常立即止损并断电隔离 |
| **派发与认领准入** | 常规在线健康设备准入 | 仅对 VBUS 刷机步骤放行关机 `OFFLINE` 设备（排除 `ERROR` / `unauthorized`），受 `vbus_slots > 0` 主机能力门控；ADR-0061 init 残留检查推迟至刷机成功后执行（ADR-0063 D5.3） |
| **刷后闭环** | 烧录 → 等待开机 ADB → `oobe_skip` →（可选 `ensure_root` / `check_device`）→ 版本核验 | 整链持主机锁完成：切电 → 烧录 → 等开机 ADB → 脚本内跳过 OOBE → 版本核验（`verify_version` 默认 true，按 ADR-0063 v1.5 必要时可设 false，关闭时以写包 + 开机 + OOBE 为成功判据） |

### 2.3 刷机阶段的三大平台级底座约束

1. **固件缓存与全局传输限流（ADR-0064）**：
   - 固件包经不可变 `staging_manifest.json` 校验，由 Agent L1 `FirmwareCacheManager` 拉取至本地缓存，并受 Redis 全局传输并发许可限流。
   - 固件准备必须在获取宿主机刷机排他锁（`/tmp/stp-flash-firmware.lock`）之外完成，避免网络复制长期空占刷机通道。
2. **主机级 K-Lane 通道调度与刷后连续持槽（ADR-0069）**：
   - 控制面按主机级统一配额 `K`（首期默认 `K=1`，统一归口 ADB 与 VBUS 刷机）发放通道，未拿到通道的作业保持 `PENDING`（「等待刷机通道」）。
   - Agent 在进入刷机步骤后，必须连续持有同一 `OperationScheduler` permit 穿过最小后继集（`oobe_skip` / `ensure_root` / `check_device`），防止刷完重排队导致设备在 OOBE 界面超时自动关机。
   - 通道必须在跨设备 barrier（`WAITING_BARRIER`）之前释放，避免先刷完的设备持通道等待同伴造成死锁。
3. **不可中断临界区保护与 `flash_integrity` 欠账（ADR-0065）**：
   - 刷写步骤与紧随其后的 `oobe_skip` 组成 `atomic_group`；脚本必须在持锁后、首次不可逆硬件写入前经 UDS 向 Agent 完成 `enter → grant` 握手（两阶段许可：`pre_register` + `activate_permit`）。
   - 临界区激活期间若收到普通 `abort`，Agent 必须先排空本机 `atomic_group` 再中止并跳过后续测试；仅 `force=true` 可以强杀。
   - 控制面在批准进入临界区同事务内预登记 `flash_integrity` 欠账，未产生完整实证证据（失败、强杀、失租或超期）时保留欠账并转 `MAINTENANCE` 隔离设备。

---

## 3. 阶段 2：测试前置（Pre-test / Environment Preparation）

### 3.1 阶段定位与边界原则

测试前置负责将设备与宿主机环境收敛到**统一、干净、可观测的待测就绪态（Ready-to-Launch）**。

- **硬边界**：测试前置阶段**不得**拉起专项持续施压负载（如 Monkey 事件流、MTBF 用例循环、开关机/休眠/GPU/Aging DDR 定时或常驻压测任务），也**不得**把前置耗时混算为有效测试时长。
- **配置透明性（ADR-0020 / ADR-0067 / ADR-0072）**：前置步骤必须以显式步骤配置落库（不得在运行期隐式黑盒注入），前置日志参数按 ADR-0067 五层合并序消费项目级 `TestProject.log_profile`（通用 `Plan` 在单归属设备集下自动派生命中），标准前置清单由 `specialty_registry` 驱动软自检与草稿一键补齐。

### 3.2 标准测试前置子环节

建议按以下有序分层编排测试前置，各子环节相互职责正交：

| 顺序 | 前置子环节 | 核心动作与目的 | 现行脚本 / 机制映射 |
|---|---|---|---|
| **2.1** | **设备归还残留检查** | 核验设备无上一轮测试遗留的持久化足迹；若发现残留则先尝试自动解除，仍不通过则阻断进入后续步骤 | `return_check.<family>`（ADR-0061 D6，已接入专项自动前置；VBUS 刷机在刷后执行） |
| **2.2** | **设备连通与基础态确认** | 校验 ADB 稳定在线、采集平台/型号/Build 属性、确保必要 root 权限、桌面初始化与静音防干扰 | `check_device`、`oobe_skip`（若非刷机后）、`ensure_root`、`clear_recents`、`device_silence` |
| **2.3** | **时钟对齐与脏环境清理** | 将设备时钟与时区对齐控制面（防止坏钟导致日志时间戳错乱与归属错误）；清理历史残留日志与临时目录 | `sync_device_time`、`clean_env`（注意：`log_prepare` 必须在 `clean_env` 之后执行） |
| **2.4** | **系统异常日志采集配置** | 开启并配置平台底层异常日志捕获（MTK AEE / mobilelog；UNISOC sysdump / ylog），固化环缓大小与日志开关 | `unisoc_sysdump_config`、`log_prepare`（消费 ADR-0067 `log_profile`；兼容 `aee_prepare`） |
| **2.5** | **网络供给前置（可选）** | 为需要联网的专项建立受管 WiFi 或主机 USB 反向供网连接，并自动配对后置拆网归还义务 | `setup_network`（ADR-0066 v2.1，配对 `teardown_network`；兼容 `connect_wifi`） |
| **2.6** | **测试资产与静态资源部署** | 存储预填充、安装待测或辅助 APK、推送测试素材与静态配置（如 MTBF 套件 `runtask.xml` / 资源包） | `fill_storage`、`install_apk`、`push_resources`、`monkey_resource_push` |

### 3.3 准出判据

所有启用的前置步骤执行成功，设备在线、时间与日志采集参数已生效、网络与测试静态资产已就位，且设备尚未开始任何稳定性施压。任一关键前置失败时，作业可直接按前置失败收口（若曾建立 `usb_net` 等前置受管资源，Agent 仍必须经测试后置释放）。

---

## 4. 阶段 3：测试启动（Test Launch / 专项测试启动器）

### 4.1 为什么必须与「测试前置」区分开

测试启动是连接「静态环境准备」与「动态持续循环」的**唯一点火门（Ignition Gate）**，专门承载**专项测试启动器**。将测试启动从测试前置中独立出来，解决四个关键边界问题：

| 对比维度 | 阶段 2：测试前置（Environment Preparation） | 阶段 3：测试启动（Specialty Test Launcher） |
|---|---|---|
| **核心目的** | 让设备与环境「具备开跑条件」 | 真正「点起专项测试负载」 |
| **跨专项复用性** | 高（大多数稳定性专项共享同一套标准公共前置） | 专项专属（每个专项有独立启动器协议与参数） |
| **设备持久足迹（ADR-0061）** | 一般不建立专项施压足迹（仅网络前置涉及受管网络） | **建立专项持久足迹的起点**（触发强制后置解除义务） |
| **日志基线与有效计时** | 清理旧日志并打开日志配置 | **冻结设备异常日志基线水线 + 锚定有效测试起点** |
| **失败归因** | 环境准备失败（设备/时钟/网络/推包故障） | 专项启动器故障（APK 拉起失败、配置拒绝、负载未起） |
| **幂等与副作用** | 高幂等，重复准备基本无业务污染 | 具有点火副作用，触发真实测试轮次与设备压力 |

### 4.2 专项启动器的两类形态与现行映射

1. **设备端常驻驱动型启动器**（在设备端拉起持续进程、服务或定时重启/唤醒调度）：
   - **Monkey**：`monkey_launch`（以及现行 `monkey_setup` 中的启动逻辑）
   - **MTBF**：`mtbf_setup`（受 ADR-0030 硬绑定门禁保护，必须关联已启用的 `TestSuite`）
   - **开关机压测（APK 驱动）**：`powercycle_setup`
   - **休眠唤醒（APK 驱动）**：`sleep_setup`
   - **GPU 压测**：`gpu_setup`
   - **Aging DDR**：`aging_ddr_setup`
2. **宿主驱动初始化型启动器**（在设备端完成最小初始化，随后由循环阶段从 Agent 宿主侧经 ADB 逐轮驱动）：
   - **开关机压测（宿主 ADB 驱动）**：`powercycle_adb_setup`
   - **休眠唤醒（宿主 ADB 驱动）**：`sleep_adb_setup`

> **重构拆解提示**：在现行脚本库中，部分 `*_setup` 脚本同时做了「安装 APK / 推送配置（前置职责）」与「启动压测（启动器职责）」。在骨架重构中，建议先在工作流模型与契约层把两类职责明确切分；对存量脚本遵循 ADR-0051「已发布版本不可原地修改」原则，通过新版本脚本或渐进拆分将静态准备工作前移至阶段 2，使阶段 3 收敛为纯粹、可校验的专项启动器。

### 4.3 启动时刻必须确立的四项事实锚点

测试启动器成功返回前，Agent（协同控制面）必须完成以下四项状态锚定：

1. **足迹登记（ADR-0061）**：若该启动器会在设备端建立需显式解除的持久施压状态，Agent 必须在启动动作开始时记录 `footprint_started`；自此任何结束路径均不得跳过阶段 5 的解除步骤。
2. **设备异常日志基线快照冻结（ADR-0062 D2.5）**：在负载激活前完成设备当前异常日志目录基线水线冻结（如 MTK `db_history` 基线、UNISOC `uniview_exception` 不可篡改水线），确保历史残留事件或设备坏钟目录不被误归为本次测试新发问题。
3. **段级执行意图持久化（ADR-0068）**：对已接入段级证据的专项（如开关机 APK、Aging DDR），在点火前持久化 `(job_id, slot_key) → segment_id` 及目标执行配置，使循环监控与终态结算可计算可证明执行量下界。
4. **多机齐步屏障与有效时长起点（可选）**：当测试方案启用了跨设备初始化屏障时，已完成启动的设备进入 `WAITING_BARRIER` 等待同批设备对齐（受 `barrier_timeout_seconds` / `barrier_max_wait_seconds` 保护），齐步进入阶段 4 循环并记录有效测试开始时刻。

---

## 5. 阶段 4：循环（Loop / Steady-State Execution）

进入循环阶段后，测试计划进入长周期稳态执行（常见 24h / 72h / 7D），直至触发退出条件（总时长 `timeout_seconds` 到点、专项自报完成、人工 `manual_exit`、人工 `abort`、或不可恢复故障）。

为避免把不同性质的周期任务耦合成单一黑盒，循环阶段拆分为**三类职责清晰、节奏独立、故障隔离的循环轨道**：

- **4A. 设备端测试进程监控**（保「测在持续跑」）
- **4B. 设备端日志拉取与逐层筛选机制**（保「问题不漏抓、日志不爆盘、中心只存精华」）
- **4C. 自定义脚本循环**（保「特殊日志拉取与定制采样可扩展、不污染主链」）

### 5.1 循环一（4A）：设备端测试进程监控

- **核心目的**：周期性验证设备端的专项测试负载是否在真实、持续地推进（回应 `#3938`：防止刺激未实际发生仍把作业记为 `COMPLETED` 并污染 MTBF 分母）。
- **典型动作**：
  1. 检查测试进程/服务/APK 调度是否存活（如 `monkey_check`、`mtbf_check`、`powercycle_check`、`sleep_check`、`gpu_check`、`aging_ddr_check`）；
  2. 对宿主驱动型专项（如 `powercycle_adb_patrol`、`sleep_adb_patrol`），在每个循环周期执行一轮受控刺激与回读验证；
  3. 读取并上报进展增量与段级执行量证据（ADR-0068，如已完成重启次数、已跑用例数、已注入事件数），经 `patrol-heartbeat` 与 `step_trace` 汇总至控制面（ADR-0022）；
  4. 按专项离线预期策略判定设备离线是否异常（`plan_run_offline_policy.py` / ADR-0072：`power-cycle` / `aging-ddr` 默认预期离线；`monkey` / `mtbf` / `sleep` / `gpu` 按默认 `1800s` 或步骤显式 `max_offline_seconds` 判定）；
  5. 检测到进程意外退出时，按专项策略执行退避自愈拉起或上报异常并支持运维 `manual-retry` / `manual-exit`（ADR-0022）。
- **调度与心跳**：运行在独立巡检周期（`interval_seconds`，常见 30s–300s），使用独立的巡检心跳超时窗口（`PATROL_RUNNING_HEARTBEAT_TIMEOUT_SECONDS`）。

### 5.2 循环二（4B）：设备端日志拉取与逐层筛选机制

本轨道是平台最核心的数据流转骨架，涵盖 **拉取 → 本机扫描汇总 → 控制面跨主机合并 → 代表证据按需同步** 四级逐层筛选（以 [ADR-0062](../adr/ADR-0062-device-log-dedup-before-upload.md) `DEDUP_FIRST` 为目标主链，兼容过渡期 `CURRENT` 分区）。

#### 5.2.1 逐层筛选全景流转图

```mermaid
flowchart LR
    subgraph DEV["设备端 (Device)"]
        E0["异常日志产生\nMTK: aee_exp\nUNISOC: ylog/uniview"]
    end

    subgraph L1["第 1 层: 实时拉取与台账 (Agent 持续)"]
        P1["平台 Reconciler 拉取\nMTK: AeeDbHistory (+inotifyd)\nUNISOC: UnisocUniview (唯一 ADB 源)"]
        HDD[("Agent 本地 HDD\n不可变发生目录")]
        SIG["实时上报\njob_log_signal + DLE (LOCAL)"]
        SPILL["HddSpill 磁盘防爆逃生\n(仅高压触发, 仍回接扫描 I2)"]
    end

    subgraph L2["第 2 层: 本机离线扫描与单机汇总 (Agent 周期/末轮)"]
        SC["本机离线扫描 + 单机去重\nMTK: start_log_scan -m 0 & -dedup_org\nUNISOC: Scan-Result-GT 纯离线"]
        XLS["轻量主机汇总报表\n*_org.xls + scan_membership + 伴随映射"]
    end

    subgraph L3["第 3 层: 控制面跨主机合并与发生入库 (控制面)"]
        COV["轮次覆盖判定 (S5)\n收到 / 空回执 / 缺失 / 迟到"]
        MG["跨主机归并 (S6)\n受版本管理匹配工具"]
        DB[("长期事实层 DB\nissue_signature\nissue_occurrence (I1 幂等)")]
    end

    subgraph L4["第 4 层: 代表精选与按需同步 (控制面 -> Agent -> 中心)"]
        SEL["代表事件精选 (S7)\n每分区 x 问题仅选 1 份\n(优先最早且三件齐全)"]
        SYNC["Agent EvidenceUploader (S8)\n写前校验挂载可写 -> 仅传代表目录"]
        CTR[("中心存储标准证据区\n主PlanRun_项目_版本_时间/SN/事件\n+ 交付物登记 (S9, ARCHIVED)")]
    end

    E0 --> P1 --> HDD
    P1 --> SIG
    HDD -.->|"磁盘超阈值"| SPILL
    HDD --> SC
    SPILL -.->|"回接快照 (I2)"| SC
    SC --> XLS --> COV --> MG --> DB
    MG --> SEL -->|"回传选中清单"| SYNC --> CTR
    HDD -.->|"读取代表原件"| SYNC
    SPILL -.->|"溢出副本作源"| SYNC
```

#### 5.2.2 四层逐层筛选机制拆解

| 筛选层级 | 动作 | 宿主与触发节奏 | 输入 → 输出（体量收敛效应） | 核心不变量与契约 |
|---|---|---|---|---|
| **第 1 层：拉取（Pull / S1–S2）** | 设备端增量探测、拉取至 Agent HDD、发实时异常信号与建 DLE 台账 | **Agent**（`JobSession` 随作业持续运行；MTK 用 `AeeDbHistoryReconciler` + `inotifyd` 兜底；UNISOC 用 `UnisocUniviewReconciler` 唯一 ADB 源） | 设备多份原始转储 → Agent HDD 不可变发生目录 + 轻量 DB 台账（`job_log_signal` / `device_log_event` 状态 `LOCAL`）；**常规事件不上中心** | 采集时计算 `occurrence_key` 并固化版本/命名输入；缺件事件照常登记不丢弃；HDD 高压时 `HddSpill` 逃生且溢出副本仍纳入后续扫描（I2）；Agent SSD 运行日志 `logs/runs/{job_id}/` 永不上中心 |
| **第 2 层：本机扫描与单机汇总（Scan / S3–S4）** | 按 `(实际 PlanRun × 平台 × Agent host)` 冻结本地不可变快照与溢出副本，离线扫描并单机去重 | **Agent**（`ScanRunner` / `UnisocScanRunner`；由控制面按周期轮默认 6h、终态最后一轮及补充轮触发） | Agent 本机数 GB 原始目录 → 单主机轻量 `*_org.xls` + `stp.scan_membership` 成员关系 + 全量发生伴随映射（无事件且采集正常时登记有效空回执 `EMPTY`） | 仅运行带不可变 tag 与 `release.json` 校验通过的发布工具；UNISOC S4 纯离线扫描、不得再调 ADB 抓设备；上送回执后仅清理可重建 `.stp-scan` 暂存，Agent 不得删除受 I4 保护的本地原件 |
| **第 3 层：控制面跨主机合并（Merge / S5–S6）** | 汇总期望集 `(host, platform)` 报表覆盖，跨主机归并同一问题并幂等落库每次发生 | **平台控制面**（SAQ 编排；期望集全齐或等待期默认 2h 届满关闭本轮；调用受版本管理跨机匹配工具） | 多主机 `*_org.xls` → 跨主机统一 `issue_signature` 问题清单 + 按 `occurrence_key` 幂等去重的 `issue_occurrence` 事实表 | 发生事实幂等累计（I1）：重扫/迟到/补跑绝不重复累加 `Count` 与机器数；问题归并规则唯一归属扫描工具，控制面不得自写相似度规则；期望集全缺失记「无输入」，不得伪装成「零问题」 |
| **第 4 层：代表精选与按需同步（Sync / S7–S9）** | 按 `(实际 PlanRun × 平台 × 问题)` 选唯一代表，仅将选中代表同步至中心标准证据区并登记交付版本 | **控制面选定（S7）→ Agent `EvidenceUploader` 上传（S8）→ 控制面校验登记（S9）** | 跨主机去重问题清单 → **每问题仅同步 1 份代表目录**（实证从 ~110 GB 压缩至 ~3.8 GB，降幅约 96.6%）至中心标准证据区 + `delivery_version` 交付登记 | 优先选最早且 `dblog`/`mobilelog`/`bugreport` 同源三件齐全事件，不得跨设备/跨发生拼凑；选定后不改选；一事件对应多问题只上传一次；写前强制校验 `STP_AEE_NFS_ROOT` 实时可写（ADR-0062 D2.4）；仅校验入档后才置 `ARCHIVED` |

> **多状态解耦约束（ADR-0062 I3）**：报表覆盖（收到/空回执/缺失/迟到）、merge 结果（成功/失败/无输入）、代表选择（待选/已选）、证据完整度（齐全/不全）、证据发布（已校验/重试中/失败）、交付就绪（就绪/就绪但有缺口/未就绪）、本地留存（保护中/可回收/已回收）必须分列维护，任何组件不得把它们折叠进单一状态。

### 5.3 循环三（4C）：自定义脚本循环

- **核心目的**：为**特殊日志拉取要求**与定制化周期采样/采集提供一等扩展槽位，在不破坏循环一（进程监控）与循环二（标准异常日志逐层筛选链）稳定性的前提下满足业务差异化诉求。
- **典型应用场景**：
  1. **特殊日志定时拉取**：拉取不在标准 AEE / Ylog 监控路径下的设备目录（如特定业务 App 私有日志、相机/音频/Modem/Kernel 定制日志、特定崩溃转储）；
  2. **周期性运行画像采样**：定时抓取内存快照（`dumpsys meminfo`）、句柄/线程数、温度/电量/帧率统计并落盘归档；
  3. **定制环境维护**：特定专项或项目要求的周期性设备端日志轮转、定向清理或外置探针检查。
- **重构目标约束（确保可扩展且不拖垮主链）**：
  1. **独立周期与多任务编排**：自定义脚本循环建议支持独立于进程监控（4A）的执行间隔（如每 30–60 分钟触发一次），避免重 I/O 拉取阻塞高频进程心跳。
  2. **故障隔离语义**：自定义脚本单次失败或超时，默认不得导致正在施压的专项测试终止或将单机作业判为 `FAILED`；Agent 必须上报独立的执行轨迹与失败指标，按策略决定跳过或下次重试。
  3. **资源与并发护栏**：自定义循环脚本必须经过 Agent `OperationScheduler` 并发 permit 与步骤墙钟/停滞钟约束，不得无界占用 ADB 通道或磁盘带宽。
  4. **物理隔离的产物落点**：自定义脚本拉取的特殊日志必须写入与标准 AEE/Ylog 缓冲目录物理隔离的专用路径（避免被 `ScanRunner` / `UnisocScanRunner` 误扫），并显式声明产物去向（留存 Agent 本机、经 `JobArtifact` 登记、或按需同步至中心定制产物区）。
  5. **统一脚本治理**：自定义循环脚本必须沿用平台 `Script` 版本管理、包分发与 `script:<name>` 契约（ADR-0051），不得执行未版本化的临时命令。

### 5.4 三类循环轨道横向对比

| 维度 | 4A. 设备端测试进程监控 | 4B. 设备端日志拉取与逐层筛选 | 4C. 自定义脚本循环 |
|---|---|---|---|
| **解决的核心问题** | 测试是不是还在真实、持续地跑？ | 设备出了什么异常？如何省带宽省存储地收齐代表证据？ | 如何满足非标准路径的特殊日志拉取与定制采样？ |
| **典型频率** | 高频（30s–5m） | 拉取持续（秒/分钟级）；扫描合并周期轮（默认 6h）+ 终态末轮 | 中低频、按脚本独立配置（如 15m–60m） |
| **执行载体** | Agent `pipeline_engine` 巡检步骤 | Agent `JobSession` Reconciler + `ScanRunner` + 控制面 SAQ 链 + `EvidenceUploader` | Agent 独立周期脚本槽位（重构新增抽象） |
| **失败对测试主链的影响** | 连续失活/超阈值可触发自愈或标记作业失败 | 采集/扫描失败记覆盖缺口与重试，**不中断**测试施压 | 默认隔离，记轨迹/告警，**不中断**测试施压 |
| **现行状态** | 已存在（`lifecycle.patrol`） | 已存在（Watcher/Reconciler + ADR-0062 B8 演进中） | **重构新增显式轨道**（当前只能硬塞进 `patrol` 且与监控同频耦合） |

---

## 6. 阶段 5：测试后置（Post-test / Teardown & Cleanup）

### 6.1 阶段定位与必达原则

测试后置归属于**单机作业（`JobInstance`）的收尾阶段**，核心职责是把**设备端**与 **Agent 端**的测试环境清理干净、解除所有持久化测试足迹并完成单机终态回报。

- **必达原则（ADR-0061 / ADR-0065）**：只要作业在阶段 3 建立了设备足迹（或在阶段 2 建立了受管网络），无论因自然到点、专项完成、普通 `abort`、`manual_exit`、循环失败、barrier 超时还是 Agent 优雅停机退出，Agent **必须**执行后置解除步骤。
- **失租边界**：Agent 在每个解除步骤启动前必须单次核对 `extend_lock`；收到 409 确认失租时必须立即停止解除并记 `not_executed/lease_lost`，防止旧进程干扰已转移的设备。

### 6.2 设备端清理与受控归还（Device-side）

1. **停止施压与解除持久足迹**：执行专项停止与解除脚本（如 `monkey_teardown` / `stop_aimonkey`、`powercycle_disarm`、`gpu_disarm`、`aging_ddr_disarm`），彻底终止设备端后台进程、定时器与自启动调度。
2. **可信回读探针验证（ADR-0061）**：对已接入归还契约的专项执行设备侧回读核验，生成权威六值解除结果（`confirmed` / `executed_unverified` / `failed` / `readback_failed` / `not_executed` / `incomplete`）。解除结果与作业测试结论保持正交，解除失败不得覆盖作业测试结论。
3. **受管网络与环境复原（ADR-0066）**：对通过 `setup_network` 建立的受管连接（特别是 `usb_net`），执行 `teardown_network(mode='disarm')` 完成摘桥与授权撤销。
4. **专项自定义结果收取**：执行结果拉回步骤（如 `mtbf_finish`、`powercycle_finish`、`sleep_finish`、`gpu_finish`、`aging_ddr_finish`、`powercycle_adb_finish`、`sleep_adb_finish`）并上传专项结果产物；`manual_exit` 路径可以按策略跳过结果收取，但不得跳过足迹解除。
5. **收尾护盾有界保护（ADR-0065 `FinishingGuard`）**：后置解除过程受 `teardown_disarm` 护盾保护（排队预算 `Q=7200s`、步骤冻结墙钟 `E_i`、总尾段封顶 `D_job`、实时 `PROGRESS` 取证），前端投影为 `finishing`（持久化状态保持 `RUNNING`），避免控制面回收器在正常解除过程中误杀作业。

### 6.3 Agent 端清理与终态回报（Agent-side）

1. **Watcher 末次排空与信号冲刷**：`JobSession` 退出 Phase 1 对 Reconciler / Watcher 执行有界同步排空（`exit_drain_timeout_seconds`），尽量拉走测试停止前最后时刻产生的设备异常事件并冲刷本地信号 outbox。
2. **本机资源与锁释放**：`JobSession` 退出 Phase 2 必定执行——从 `LeaseRenewer` 活跃集合注销该作业、释放 `OperationScheduler` permit 与主机级刷机锁（若持有），确保不被 Phase 1 异常阻塞。
3. **本机临时工作区清理与原件保护**：清理作业级的临时工作目录与可重建缓存；**Agent 不得在测试后置中删除受 ADR-0062 I4 保护的 HDD 设备异常日志原件**（原件需支撑阶段 6 触发的终态最后一轮扫描及补充轮，统一由留存控制环 S11 回收）。
4. **唯一终态回报与断网兜底**：通过唯一终态入口 `POST /api/v1/agent/jobs/{job_id}/complete` 上报终态（`COMPLETED` / `FAILED` / `ABORTED`）、`teardown_status`、`disarm_results`、`watcher_summary` 与 `terminal_payload_digest`。若遭遇 Agent 优雅停机（最多等待已开始解除 20s）或控制面不可达，Agent 必须以有效租约 `fencing_token` 将未完成终态落盘 LocalDB outbox 等待恢复补报。

---

## 7. 阶段 6：测试结束（PlanRun Finalization — 平台端状态处理）

### 7.1 阶段定位

测试结束处于**平台控制面**，涵盖从「单机作业陆续进入终态 / 触发计划结束流程」到「整场 `PlanRun`（及根任务树）完成状态定型、资源交接、衍生编排与数据收齐」的全部平台侧职责。

按照 [ADR-0052](../adr/ADR-0052-terminal-fact-parent-aggregation-decoupling.md) 确立的架构边界，**单机终态写入与父 `PlanRun` 聚合及副作用必须解耦**：单机 `/complete` 事务不得锁写 `plan_run` 热行，以消除大规模设备并发收尾时的行锁放大与 DB 连接池耗尽风险。

### 7.2 平台端测试结束处理四步全链路

```mermaid
flowchart TD
    J["单机终态到达\nAgent /complete 或 Reaper 超时回收"] --> S61["6.1 单机终态结算 (Job 事务)\n校验幂等/探针 -> 统一归还入口\n释 JOB 租约 或 原地转 MAINTENANCE 欠账租约\n写 PlanRunPendingAggregation 持久标记"]
    S61 -->|"提交后异步唤醒"| S62["6.2 父 PlanRun 合并聚合 (独立事务)\nFOR NO KEY UPDATE -> 按 Job 事实重算计数\n守卫: 无 PENDING/RUNNING/UNKNOWN\n落定 SUCCESS / PARTIAL_SUCCESS / FAILED\n写 ended_at + terminal_effects_state='pending' 并提交"]
    S62 --> S63["6.3 终态后有序副作用编排 (提交后执行)"]

    subgraph FX["平台端终态副作用清单"]
        direction TB
        F1["a. 状态推送与告警通知\nSocketIO plan_run_status / RUN_COMPLETED / RUN_FAILED / RISK_HIGH\n零产出与断链观测信号"]
        F2["b. 报告缓存与事实层定格\n批量刷新 job.report_json 最终快照\n收敛段级证据与终态事实"]
        F3["c. 计划链与根任务树编排 (ADR-0070)\n非人工中止独立评估触发 next_plan_id (sequence)\n与 on_fail_plan_id (fallback); 承接补跑挂载"]
        F4["d. 触发终态日志收齐末轮 (ADR-0062 / 0070)\n无论 SUCCESS / PARTIAL_SUCCESS / FAILED\n均触发 scan -> merge -> 代表同步 -> 交付物登记"]
    end

    S63 --> FX
    FX -->|"副作用全部派发完成"| DONE["置 terminal_effects_state='done'\n(崩溃窗口由 reconciler 幂等重放)"]
    DONE --> S64["6.4 根任务树完结与留存控制环 (S11)\n最后一轮关闭 -> 确立本地保留 N 天起算点\n判定交付就绪态 -> 进入最终交付物出口"]
```

#### 步骤 6.1：单机终态接入与设备租约/欠账原子结算

- **唯一终态入口**：控制面经 `complete_agent_job`（含 `terminal_payload_digest` 幂等与 409 冲突守卫）或超时/中止回收器（`device_lease_reconciler` / `recycler`）写入 `JobInstance` 终态（`COMPLETED` / `FAILED` / `ABORTED`）。
- **探针结果核验**：控制面对 `disarm_results` 执行统一 `probe_result_policy` 核验；不可信的 `confirmed` / `readback_failed` 按 trace 降级推导并写 `unverified_probe_result` 诊断审计，不整份拒收终态回报。
- **租约与欠账同事务原子交接**：按 `Job → Device → Lease` 锁序经统一释放入口（`handle_job_lease_release`）检查设备全部未关闭欠账（ADR-0061 解除欠账 + ADR-0065 `flash_integrity` 欠账 + ADR-0066 `usb_net` 欠账）：
  - 无未关闭欠账 → 释放 `DeviceLease(JOB)`，设备回归空闲可调度；
  - 存在任一未关闭欠账 → 将 `JOB` 租约**原地转换**为 `MAINTENANCE` 欠账租约（`holder=platform`）并推进 `fencing_token`，阻断该设备被其他任务误调度，转入 Agent 后台自动清偿（`ReturnDebtConsumer`）或管理员人工放行路径。
- **登记待聚合标记**：同事务插入 `PlanRunPendingAggregation`，提交后异步唤醒父聚合任务。

#### 步骤 6.2：父 `PlanRun` 异步合并聚合与终态判定

- **按事实重算（不增量累加）**：`plan_run_finalization.py::drain_plan_run_aggregation_sync` 排空待聚合标记，按 `JobInstance` 事实重算 `PlanRun` 与 `PlanRunHost` 计数，杜绝并发计数漂移。
- **严格终态守卫**：只要该 `PlanRun` 下仍存在 `PENDING`、`RUNNING` 或 `UNKNOWN`（围栏恢复态）作业，控制面**不得**将 `PlanRun` 置为终态。
- **执行链三态终态判定（ADR-0048 v1.1）**：全部 Job 落终态后按以下规则落定 `PlanRun.status`：
  - `aborted > 0` 或 `abort_requested=True` → **`FAILED`**；
  - 否则 `failed_only > 0` → **`PARTIAL_SUCCESS`**（黄色，不设失败率阈值判红、不中断后续计划链）；
  - 否则 → **`SUCCESS`**。
  - **语义分离**：`PlanRun.status` 只表达**执行链是否完整跑完**，不等于业务测试零缺陷；测试结论由结果层指标、段级证据与问题台账表达。
- **先提交终态再跑副作用**：同事务落库 `ended_at`、`result_summary` 与 `terminal_effects_state="pending"` 并立即提交，确保后续任何副作用异常都不会回滚已提交的终态事实。

#### 步骤 6.3：终态后有序副作用编排（`finalize_parent_run`）

父终态提交后，控制面依次执行以下幂等副作用：

1. **状态广播、通知与观测信号**：向前端推送 SocketIO `plan_run_status`；派发 `RUN_COMPLETED`（含 `SUCCESS` 与 `PARTIAL_SUCCESS`）或 `RUN_FAILED` 通知；若聚合风险达到 S 级，经 `run_context.risk_high_notified` 去重发送 `RISK_HIGH` 告警；触发整窗零产出与断链可见性监控信号。
2. **报告缓存终态定格与事实收敛**：后台异步批量刷新各作业的 `report_json` 缓存（`refresh_report_cache_for_plan_run`），使「缓存快照 = 最终结果」；同步收敛段级执行量证据（ADR-0068）与终态事实层（ADR-0056）。
3. **计划链与父子 `PlanRun` 树编排（ADR-0070）**：
   - 若为非人工中止终态，控制面独立并行评估并幂等触发 `next_plan_id`（`chain_role="sequence"`，由 `next_plan_triggered` 防重）与 `on_fail_plan_id`（`chain_role="fallback"`，由 `fallback_plan_triggered` 防重且仅针对 `failed_only` 设备子集）；
   - 人工中止的 `FAILED` 终态不得触发自动后继链；
   - 运维可以在整场测试未收口前派生补跑子计划（`catchup` / `append`）或事后挂载历史终态孤立 Run（`manual_attach`），全部归属同一 `root_plan_run_id`。
4. **触发终态日志收齐最后一轮（ADR-0062 D3.4 / ADR-0070 D5）**：
   - 无论主 `PlanRun` 还是子 `PlanRun`，也无论终态是 `SUCCESS`、`PARTIAL_SUCCESS` 还是 `FAILED`，控制面必须自动触发终态最后一轮日志收齐（`scan → merge → 代表精选与同步 → 交付物登记`；注：过渡期 `CURRENT` 分区 `FAILED` 自动跳过 `merge`、可通过 `allow_failed=True` 补跑；`DEDUP_FIRST` 分区 `FAILED` 照常走完末轮 merge 与代表发布以保存事故证据）；
   - 控制面持久化最后一轮与后续迟到报表触发的「补充轮」，入队失败由调度器持续重试直至该轮关闭。
5. **副作用闭环标记**：所有副作用派发完成后独立提交 `terminal_effects_state="done"`；崩溃窗口由 `counter_reconciler` 与 `plan_chain_reconciler` 自动补偿重放。

#### 步骤 6.4：根任务树完结确认与留存控制环接管

- **交付就绪判定**：当根任务树下所有主/子 `PlanRun` 均到达执行终态、且各 `(PlanRun × 平台)` 分区最后一轮（及已关闭补充轮）完成归并、代表同步与校验回执后，控制面按序判定各分区交付物状态（`未就绪` / `就绪` / `就绪但有缺口`，ADR-0062 D9.5），作为进入最终交付物出口的前置事实。
- **留存控制环（ADR-0062 S11）**：控制面记录各分区最后一轮关闭时刻，作为全机队 Agent 清理未选中本地日志原件（保留 `N` 天）的统一安全起算点；中心证据区主文件夹与代表证据按整条根链受控留存，执行者清理前必须取得 Owner 显式确认。

### 7.3 不同结束路径下的端到端行为对照

| 结束触发场景 | 阶段 5（Agent / 设备端） | 阶段 6（平台端 `PlanRun` 状态处理） |
|---|---|---|
| **自然到点 / 专项全部完成** | 正常退出循环 → 执行完整后置解除与结果收取 → `/complete` 报 `COMPLETED` | 释租约（无欠账）→ 聚合 `SUCCESS`（或含失败机时 `PARTIAL_SUCCESS`）→ 触发后继链 + 终态末轮日志收齐 |
| **用户发起普通 `abort`** | 排队中 `PENDING` 直接 `ABORTED`；运行中按主体落时钟（ADR-0043）→ 刷机临界区先排空 `atomic_group` → 跳过循环 → 执行有界 `teardown_disarm` → `/complete` 报 `ABORTED` | 租约按欠账结果结算 → 聚合 **`FAILED`** → **不触发** `next_plan_id` / `on_fail_plan_id` → 仍触发终态末轮日志收齐保存已发问题证据 |
| **用户发起二次确认 `force=true` 强杀** | 覆盖普通护盾强杀临界区或解除进程；不支持强杀的旧版 Agent 如实报入 `force_unsupported_hosts` | 缺完整实证或解除未完成时保留 `flash_integrity` / 归还欠账并转 `MAINTENANCE` 隔离 → 聚合 `FAILED` → 触发终态日志收齐 |
| **部分设备单机失败（执行异常）** | 失败设备执行后置解除并报 `FAILED`；其余设备继续跑满窗口 | 失败机按归还结果结算租约；全部终态后聚合 **`PARTIAL_SUCCESS`** → 不判红、正常触发 `next_plan_id` 与可选 `on_fail_plan_id`（仅针对失败机）+ 终态日志收齐 |
| **Agent 失联 / 心跳超期 / Abort 未 ACK** | 设备进程存活未知 | 控制面将 Job 先转 `UNKNOWN`（**保留 ACTIVE 租约不提前释放**）→ 宽限期满仍未恢复则转 `FAILED` 并转欠账租约隔离 → 全部非 `UNKNOWN` 后方聚合 `PlanRun` 终态 |

---

## 8. 最终交付物：JIRA 待提单数据报表

### 8.1 交付定位与出口原则

测试计划工作流在阶段 6 完成状态收敛与日志收齐后，进入最终交付物阶段。**当前核心交付物初步定为「JIRA 待提单数据报表」（配套不可变冻结清单与代表证据包）**。

遵循 [ADR-0012](../adr/ADR-0012-post-completion-pipeline-jira-automation.md) 与 B11 Jira Handoff（`jira_handoff_builder.py` / `jira_handoff_export.py`）确立的两条核心交付原则：

1. **单一正式交付出口**：单机草稿（`JobInstance.jira_draft_json`）仅作为作业级即时预览，不构成交付出口；正式交付统一以根任务树为输入，生成冻结待提单数据报表与代表证据包。
2. **人工复核与受控发布（不做无人值守直建 JIRA 单）**：系统先只读生成冻结预览报表与复核工作簿，经工程师复核确认并显式指定目标导出参数后，再受控导出至厂商共享根（如 15.4）并交付建单，全程留痕审计。

### 8.2 交付物生成与发布流程（A 段只读冻结 → B 段受控导出）

```mermaid
flowchart LR
    R["输入: 根任务树 root_plan_run_id\n(展开全部主/子 PlanRun, 按平台 x Build 分组)"]
    PRE["前置双门禁预检\nPOST /api/v1/jira/handoff/preflight\n主机覆盖率硬阻断 + 发生身份绑定核验"]
    A["A 段: 只读生成与冻结\nPOST /api/v1/jira/handoff/bundles\n零外部共享根写入, 恒标 PENDING_EXPORT"]
    REV["人工复核\n审阅 15 列待提单预览表 + 多页签复核工作簿\n核对真实 Count / DeviceCount / 基线 / 缺口"]
    B["B 段: 受控导出与发布终稿\nPOST /api/v1/jira/handoff/bundles/{id}/export\n校验 manifest_sha256 -> 幂等导出代表证据 -> 校验 Path 可达"]
    FIN["最终交付物 (EXPORTED)\n厂商标准 JIRA 待提单数据报表 (.xls)\n+ 共享根代表证据目录 + export_receipt.json"]

    R --> PRE --> A --> REV --> B --> FIN
```

#### 交付物核心数据口径

| 要素 | 规范定义与口径 |
|---|---|
| **聚合粒度** | 以 `root_plan_run_id` 根任务树展开全部关联主/子 `PlanRun`（含补跑 `catchup`、兜底 `fallback`、事后挂载 `manual_attach`），并按 **平台（MTK / UNISOC）× 软件版本（Build）** 拆分输出，不混并不同 Build |
| **去重与真实统计** | 跨 `PlanRun` 按 `(串号, 事件目录名)` 与发生身份（`occurrence_key`）幂等去重，按受版本管理扫描工具规则归并问题签名（`issue_signature`），产出真实去重 `Count`（发生次数）与 `DeviceCount`（影响设备数），控制面不得逐 Run 简单相加 |
| **基线与风险分级** | 标注风险等级（`S / A / B`，ADR-0045）与问题基线判定（ADR-0053 D7：同一发生跨 Run 不重复提单，基线首见默认不提，同签名新发生照常提） |
| **硬门禁与缺口诚实** | 主机覆盖率门禁为硬阻断；未绑定发生明细全量返回；存在缺失主机、证据不全或代表上传失败时必须显式列出缺口，不得包装为无问题 |
| **A 段冻结产物（`PENDING_EXPORT`）** | 落盘中心受控目录 `_meta/handoff/<handoff_id>/`，含：① 不可变 `manifest.json`（及 `manifest_sha256`）；② 标准 15 列 JIRA 待提单预览表（`Path` 列填显式 `PENDING_EXPORT://...` 占位，不伪造共享路径）；③ 多页签人工复核工作簿（`review_workbook`） |
| **B 段受控导出终稿（`EXPORTED`）** | 强校验 `manifest_sha256` 与人工显式目录名/合并策略（拒绝路径穿越、symlink 与内网 IP）；幂等拷贝代表证据目录（过渡期若缺 `*.DEC/__exp_main.txt`，在全局 `flock` 并发=1 与低 I/O 优先级保护下仅对选定子集隔离补解）；全部 `Path` 校验落盘可达后原子发布含真实共享路径的终稿 `.xls` 与 `export_receipt.json` |

### 8.3 交付物层的后续扩展预留

骨架将「交付物层」解耦在「阶段 6 测试结束」之后，当前优先闭环 MTK / UNISOC 双平台的 **JIRA 待提单数据报表**（注：现行 B11 一期 `jira_handoff_builder.py` 仅放行 `mtk`，UNISOC 双平台统一按根树导出归属 ADR-0062 v2.0 与 `#4299` 后续演进）。后续如需扩展以下交付物，均可在交付物层横向扩展而不改执行骨架：

- 专项测试汇总报表（如 MTBF 用例通过率与有效时长报告、开关机 / 休眠 / Aging DDR 段级统计报表）；
- 项目维度验收报告（结合 `Build × 专项` 覆盖矩阵生成的版本准出摘要）；
- JIRA 建单状态回写台账（记录人工触发建单后的 `issue_keys` 与发生级追踪）。

---

## 9. 现行架构映射、Open Issue 根因归簇与第一性原理重构路线（v0.2）

基于 `main@1272729e7` 代码核查与 2026-12-09 全量 **291 条 Open Issue** 审计，当前生产链路上多簇反复出现的 P1/P2 缺陷，本质上是既有三段式抽象与历史双轨叠加已经超出承载边界。遵循**第一性原理与长期复利原则**：对本身存在较大结构性缺陷的板块，规划者与实施者不得继续在旧抽象上层层打补丁，而必须通过契合新六阶段工作流骨架的重构方案一次性根治整簇问题。

### 9.1 目标骨架 vs 现行代码映射盘点

| 目标工作流阶段 | 现行落点（代码 / 协议） | 现行状态与代码实证缺口 | 重构核心目标 |
|---|---|---|---|
| **0. 跨阶段运行底座** | `plan_admission_task`、`agent_claim.py`、`recycler.py`、`database.py` | 准入期同步扇出 `verify_scripts` RPC 持锁可悬挂停摆（`#4397`、`#3422`）；DB 池满 503 叠加无代次 `UNKNOWN↔RESUME` 振荡导致双 worker 自毁或挂死（`#4259`、`#4253`、`#4278`） | 准入零网络 RPC 化（异步事实声明 + 纯 DB 事务）+ 恢复态单调 Epoch 与有界收敛 |
| **1. 刷机** | `flash_firmware*`、`vbus_flash.py`、`critical_section.py`、ADR-0063/0064/0065/0069 | 混在 `lifecycle.init` 中靠下标/脚本名反推（`vbus_flash.py:43-178`），刷机前被迫跑软件级 `init_return_check`（`#4004`、`#4368`），`flash_integrity` 欠账死锁（`#4398`） | 独立为硬件交付阶段（跳过软件前检、支持受控原子重刷自愈），统一 ADB/VBUS 四段驱动与不可变固件清单 |
| **2. 测试前置** | `check_device`、`sync_device_time`、`log_prepare`、`setup_network`、`project_log_profile.py`、ADR-0061/0066/0067/0072 | 与刷机、启动器混在同一扁平 `init` 列表；缺设备 `/data` 水位前置检查（`#3085`、`#3066`）；`install_apk` 版本比对误判（`#3984`）；APK/资源缺项目绑定（`#3823`） | 显式沉淀跨专项复用前置契约、统一磁盘水位自检与装包原语、收口 B16/B13 |
| **3. 测试启动** | `monkey_launch`、`*_setup` 脚本、`pipeline_engine.py:3109`、`device_return.py`、`segment_evidence.py` | `init_completed_at` 在 `init` 前即赋值致前置/barrier 耗时侵占有效测试时长；`powercycle/gpu/mtbf_setup` 混写准备与启动、30 份 helper 副本漂移（`#3498`）；跨 run 续跑引发多处冲突（`#3488`）；启动假阳性（`#3801`、`#3722`） | 独立为轻量纯启动器并确立 `LaunchReceipt` 实证契约、删除跨 run 续跑、打包期冻结共享 Device Execution SDK、修正有效测试计时起点 |
| **4A. 进程监控** | `lifecycle.patrol`、`*_check` / `*_adb_patrol`、`plan_run_offline_policy.py` | 漏检开机动画卡死 24h 假健康（`#4222`）；单周期单 `failure_streak` 退避时钟（`pipeline_engine.py:3480-3638`）；池超时误判 `patrol_stall`（`#4253`） | 强化真实就绪（`sys.boot_completed`）与段级进展实证（B14 `#4263` / `#3938`），与 4C 彻底解耦调度与退避 |
| **4B. 日志拉取与逐层筛选** | `JobSession`、`reconciler.py` / `unisoc_reconciler.py`、`scan_runner.py`、`unisoc_scan_runner.py`、`evidence_uploader.py`、`cron_scheduler.py` | `JobSession.__enter__` 在刷机/前置前过早启采集（`job_runner.py:401-460`）且缺基线水线（旧 dump 占 57%–96%，`#3936`/`#4033`）；Watcher 与 Reconciler 双拉目录（`#3898`）；`CURRENT` 全传 473 GB 漏扫 HddSpill（`#4418`）；采集权限失败静默致盲（`#3786`）；双观测口径互斥（`#3886`） | 采集后移至「前置完成 → 启动前」强冻结基线；砍掉 Watcher 拉文件实现每平台单采集者 + `collector_health` 显性化；MTK + UNISOC 全量切 `DEDUP_FIRST` 四层漏斗并退役 `CURRENT` / `extract_task` |
| **4C. 自定义脚本循环** | **尚无独立抽象**（硬塞入 `patrol` 会被迫同频且污染主监控 `failure_streak`） | 结构性缺口 | 在循环引擎内原生实现独立周期、非致命故障隔离、独立 `custom_artifacts/` 目录族的自定义循环轨道 |
| **5. 测试后置** | `lifecycle.teardown`、`*_disarm` / `*_finish`、`JobSession.__exit__`、`pipeline_engine.py:3310-3344` | `disarm` 与 `collect` 混同致收取失败转硬件锁死欠账（`#3837`、`#3867`、`#118`）；`force=true` 一刀切阻断 teardown 致 `MonkeyTest.sh` 脱缰滞留并批量产 136 条欠账（`#4420`）；`monkey`/`sleep` 未入 ONBOARDED（`#4421`）；硬编码过滤 GPU 采集步（`pipeline_engine.py:3336`） | 显式三分为 `5A Device Disarm`（全族入 `OBLIGATION_FAMILIES`）、`5B Result Collect`（永不建锁机欠账）与 `5C Agent Cleanup`；分级 `force` 中止语义 |
| **6. 测试结束** | `agent_completion.py`、`plan_run_finalization.py`、`plan_run_tree.py`、`plan_run_catalog.py` | 缺少平台收口统一阶段投影；merge 全局单 `flock` 串行（`#3328`）；`counter_reconciler`/`recycler` 存在无界查询与锁序债（`#3526`、`#3457`、`#3456`）；`GET /plan-runs/{id}` 冗余载荷占 98.9%（`#2623`） | 建立 `root_plan_run_id` 根树「执行态 × 日志收敛态 × 交付态」只读投影与强操作门禁；清偿尾段性能与锁序债 |
| **最终交付物** | `jira_handoff_builder.py`、`jira_handoff_export.py`、`api/routes/jira_handoff.py` | 仅支持 `platform="mtk"`、手工传 `plan_run_ids ≤ 20`（`#4299`）；`shadow_merge` 漏传 `build_version` 致版本变 `["unknown"]`（`#4417`）；多 Build 同目录导出覆盖先序表（`#4266`）；扫描未完仍可点合并（`#4395`） | 重构为按 `root_plan_run_id` 自动展开、MTK/UNISOC 双平台同构、按 Build 物理隔离导出的统一 JIRA 待提单交付引擎 |

### 9.2 明确淘汰、停止打补丁的 5 条旧路径

为避免在旧抽象上持续付出维护税，规划者与实施者不得再对以下 5 条旧路径投入增量补丁，必须将其纳入对应重构波次直接替换或退役：

1. **淘汰 `CURRENT` 日志上送链与 `extract_task`**：涉及 `#4418`（473 GB 失控与漏扫 HddSpill）、`#4101`（空等 30 分钟）、`#4102`（CIFS 拷贝 300s 超时）、`#4103`（UNISOC basename 冲突）、`#3832`（重复上送 23%）。MTK 与 UNISOC 统一收敛至 ADR-0062 `DEDUP_FIRST` 四层漏斗。
2. **淘汰 `DeviceLogWatcher` 文件拉取支路与双口径观测**：涉及 `#3898`（与 Reconciler 双目录重复拉取无 DLE）、`#3789`（双命名失真）、`#3886`（`JobLogSignal` 与 `DLE` 计数互斥）。`inotifyd` 仅保留零 I/O 唤醒职责，文件采集与观测口径彻底单源化。
3. **淘汰 `powercycle` / `sleep` 跨 Run 续跑逻辑**：按 `#3488` Owner 已定方向直接删除跨 Run 保存计数与续跑分支，消除与装包卸载、清理 `shared_prefs` 及 `#3523` prefs 静默 no-op 的根源冲突。
4. **淘汰 `vbus_flash.py` 脚本下标推断与 `pipeline_engine.py` 专项名硬编码**：涉及 `#3779`、`#4004`、`#4368`、`pipeline_engine.py:3336`。用显式阶段模型与步骤角色元数据取代启发式前缀/下标切片。
5. **淘汰准入期跨主机同步 `verify_scripts` RPC 强门禁**：涉及 `#4397`（持锁悬挂全局停摆）、`#3422`（≥30 主机必超时）。改为心跳/能力异步声明 + 准入纯 DB 判定。

### 9.3 按功能板块的第一性原理重构方案与 Open Issue 映射

以下各板块均遵循「直接保留成熟数据与状态机底座（`Plan/PlanRun/JobInstance/DeviceLease`、ADR-0048/0052/0056/0061/0062/0065/0069/0070 事实表与核心护栏），只重构被实证撑破的抽象层」原则：

#### 板块 0：跨阶段运行底座（准入 / 调度 / 恢复态）
- **根因集群**：`#4397`、`#3422`、`#3231`、`#4259`、`#4253`、`#4278`、`#3403`、`#3323`、`#3598`、`#3750`、`#4074`、`#3518`、`#3324`。
- **重构目标**：
  1. 控制面准入链路（`plan_admission_task`）必须做到**零同步网络 RPC**——主机脚本包与能力就绪态经心跳与 B17（`#4392` / ADR-0071）异步收敛入库，准入仅读库判定，并为任务施加有界墙钟与 reaper 强接管；
  2. 为单机作业引入单调 **Execution Epoch** 与有限 **Resume 预算**，将控制面 503 传输抖动与设备/进程失活彻底剥离，杜绝同实例并发双 worker 自毁（`#4253`）与 `UNKNOWN↔RESUME` 永不收敛（`#4278`）；
  3. 同步治理 fleet 同相突发 jitter（`#3518`）、心跳不覆写探针状态（`#3598`）及 Agent 更新可回滚（`#3324`）。

#### 板块 1：阶段 1 刷机（ADB / VBUS 同构硬件交付）
- **根因集群**：`#4398`、`#4406`、`#4412`、`#4367`、`#3762`、`#3690`、`#3976`、`#4004`、`#4368`、`#3779`、`#3776`、`#4042`、`#4054`、`#4063`、`#3181`、`#3512`、`#1591`。
- **重构目标**：
  1. 将 `flash` 显式建模为一等**硬件交付阶段**：进入刷机前跳过软件级 `init_return_check`（灭 `#4004`、`#4368` 误伤），并将受控原子重刷确立为 `flash_integrity` 欠账的 `MAINTENANCE ↔ JOB` 原地自愈闭环（灭 `#4398`、承接 `#4412`）；
  2. 抽象统一四段刷机驱动契约（`preflight_verify_manifest → enter_download(adb|vbus) → write_and_oobe → verify_build`），强制绑定含 `products + models + 官方 scatter/pac sha256` 的不可变固件清单（灭 `#3762` 跨刷、`#4367` 私有改 scatter 变砖、`#3776` 误写 boot0）；
  3. 收口主机级 K-Lane 与安全门控（`#4276`、`#3690` 剔除 `201c`、`#3976` 交接宽限、`#4063` 断电态可观测、`#3181` 防 playbook 强杀在飞刷机）。

#### 板块 2 & 3：阶段 2 测试前置 & 阶段 3 测试启动
- **根因集群**：`#4388`、`#4415`、`#4212`、`#3984`、`#3085`、`#3066`、`#3823`、`#3683`、`#3735`、`#3736`、`#3801`、`#3722`、`#4416`、`#774`、`#3488`、`#3498`、`#4263`、`#3938`。
- **重构目标**：
  1. 显式切分「阶段 2 标准化前置」与「阶段 3 轻量纯启动器」，并落实 **打包期冻结共享 Device Execution SDK（`#3498`）** 消灭 30 份脚本 helper 副本；
  2. 阶段 2 收口统一设备 `/data` 水位检查与清理（`#3085`、`#3066`）、统一装包版本判定（`#3984`）、项目级 APK/资源绑定（`#3823`）、B16 专项前置注册表与通用方案预设命中（`#4388`）及 B13 网络供给（`#4212`）；
  3. 阶段 3 彻底删除跨 run 续跑（`#3488`），强制所有专项启动器产出含活跃实证与段级意图的 **`LaunchReceipt`**（灭 `#3801`、`#3722`，对接 B14 `#4263`），并将有效测试时长 `timeout_seconds` 锚定在阶段 3 达成且通过 barrier 进入阶段 4 之刻。

#### 板块 4：阶段 4 循环（4A 进程监控 / 4B 单轨日志漏斗 / 4C 自定义脚本循环）
- **根因集群**：`#4418`、`#3786`、`#3886`、`#3898`、`#3789`、`#3936`、`#4033`、`#4078`、`#4280`、`#4104`、`#3830`、`#3884`、`#3766`、`#3720`、`#4101–#4103`、`#4109`、`#4393`、`#4394`、`#4396`、`#4342`、`#4222`、`#4070`、`#3177`、`#715`。
- **重构目标**：
  1. **4A 进程监控**：统一增加 `sys.boot_completed=1` 在线真就绪判据（灭 `#4222` 24h 假健康）与段级进展实证（`#3938` / `#4263`），推进结构化 `PROGRESS` 停滞钟（`#715`、`#3177`）；
  2. **4B 日志逐层筛选单轨重构**：
     - 采集器启动门后移至「阶段 2 完成 → 阶段 3 点火前」并强冻结基线水线（灭 `#3936`、`#4033`、`#4078`）；
     - 删 Watcher 拉文件，每平台单 Reconciler + 上报 `collector_health` 显性盲态（灭 `#3898`、`#3789`、`#3786`），观测面收口至 `DLE`/`issue_occurrence` 单源（灭 `#3886`）；
     - MTK 与 UNISOC（`#4280`、`#4104`）全量切入 `DEDUP_FIRST` 四层漏斗并退役 `CURRENT`/`extract_task`（灭 `#4418`、`#4101–#4103`、`#3766`、`#3830`），工具包升级统一走 ADR-0051 内容寻址与可观测校验（灭 `#4393`、`#4394`、`#4396`、`#4109`）；
  3. **4C 自定义脚本循环**：在循环执行器内原生实现独立周期、非致命故障隔离、并发 permit 护栏与独立 `custom_artifacts/` 存储目录族的自定义循环轨道。

#### 板块 5：阶段 5 测试后置（设备端解除 / 结果收取 / Agent 清理三分）
- **根因集群**：`#4420`、`#4421`、`#4406–#4411`、`#4368`、`#3837`、`#4254`、`#3867`、`#3696`、`#3523`、`#3524`、`#3521`、`#4422`、`#3856`、`#3904`、`#118`。
- **重构目标**：
  1. 将后置显式三分为 **`5A Device Disarm`**（强制解除，经 `OBLIGATION_FAMILIES` 覆盖 `mtbf`/`power-cycle`/`gpu`/`monkey`/`sleep`/`aging-ddr`/`usb_net`/`flash_integrity`，承接 B18 `#4406` 与 `#4421`，动态派生清偿版本灭 `#4254`，修正探针真足迹灭 `#4368`）、**`5B Result Collect`**（尽力收取，失败永不建锁机欠账，灭 `#3837`、`#3867`、`#118` 与 GPU 硬编码）与 **`5C Agent Cleanup`**（排空 Watcher、释放锁与 permit、严守 I4 原件保护）；
  2. 重构 `force` 中止语义分级：区分「强杀失控主步骤但保留有界 `5A Disarm`」与「极端跳过解除并显式转欠账」，根治 `#4420` 批量脱缰欠账；
  3. 补齐存量长期离线欠账与设备退役自动联动治理（`#4422`、`#3856`、`#3904`）。

#### 板块 6 & 7：阶段 6 测试结束 & 最终交付物（JIRA 待提单数据报表）
- **根因集群**：`#4296`、`#4299`、`#4395`、`#4266`、`#4417`、`#4281`、`#3095`、`#3316`、`#3326`、`#3328`、`#3351`、`#3403`、`#3526`、`#3457`、`#3456`、`#3499`、`#3500`、`#3480`、`#2623`。
- **重构目标**：
  1. 在 `root_plan_run_id` 根任务树上建立只读三维工作流投影（**`执行态 × 日志收敛态 × 交付态`**，保持 DB `PlanRun.status` 三态不变）并固化后端/前端操作门禁（扫描未完成时不得合并 `#4395`、缺口显性暴露 `#3316`）；
  2. 清理平台终态尾段性能与可靠性债：merge 按 `(plan_run_id, platform)` 分片锁（`#3328`）、`counter_reconciler`/`recycler` 有界批处理与索引（`#3526`、`#3457`）、`step_trace` 锁序统一（`#3456`）、裁剪 `GET /plan-runs/{id}` 冗余 jobs 载荷（`#2623`）、修复链断告警枚举与漏报（`#3499`、`#3500`、`#3480`）；
  3. 重构统一的 **双平台 JIRA 待提单数据报表交付引擎（`#4299`）**：以 `root_plan_run_id` 为唯一入口自动展开全树（解除手工 `≤20` 限制）、补齐 `IssueOccurrence.build_version`（`#4417`）、MTK/UNISOC 双平台同构生成、按 Build 物理目录与文件名隔离导出杜绝相互覆盖（`#4266`）、完善结构化错误与未绑定明细下钻（`#4281`）；双平台稳定后再无缝接入 `#3351`（S/A 级自动预生成 A 段 `PENDING_EXPORT` 预览包）。

### 9.4 长期复利重构波次（Wave A–D）

```mermaid
flowchart LR
    WA["Wave A\n底座解耦 + 刷机硬件阶段\n+ 后置 5A/5B/5C 三分与义务闭环"]
    WB["Wave B\n单轨日志逐层筛选漏斗\n(MTK + UNISOC 全量切 DEDUP_FIRST)"]
    WC["Wave C\n新六阶段编排 + LaunchReceipt\n+ 共享执行 SDK + 4C 自定义循环"]
    WD["Wave D\n根任务树三维结束投影\n+ 双平台 JIRA 交付引擎闭环"]

    WA -->|"稳定准入/恢复/归还底座"| WB
    WA -->|"刷机与后置阶段契约就绪"| WC
    WB -->|"干净单源事实层与 build_version"| WD
    WC -->|"六阶段与三轨运行态打通"| WD
```

| 波次 | 对应骨架板块 | 核心重构交付 | 一次根治的 Open Issue 簇 |
|---|---|---|---|
| **Wave A** | 底座 + 阶段 1 刷机 + 阶段 5 后置 | 准入零 RPC 化与恢复 Epoch 收敛；`flash` 独立硬件阶段（跳过软件前检 + 原子重刷自愈 + 不可变固件清单）；后置 `5A/5B/5C` 三分 + 全族 `OBLIGATION_FAMILIES` + 分级 `force` 中止 | `#4397`、`#3422`、`#4259`、`#4253`、`#4278`、`#4398`、`#4406–#4412`、`#4420`、`#4421`、`#4368`、`#4004`、`#3837`、`#3867`、`#3696`、`#4367`、`#3762`、`#3690`、`#3976` |
| **Wave B** | 阶段 4B 设备端日志逐层筛选 | 采集后移至「前置后 → 启动前」冻结基线；砍掉 Watcher 拉文件实现每平台单 Reconciler + `collector_health` 盲态显性化；MTK + UNISOC 全切 `DEDUP_FIRST` 并退役 `CURRENT`/`extract_task`；补 `build_version` 与工具包内容寻址统一分发 | `#4418`、`#3786`、`#3886`、`#3898`、`#3789`、`#3936`、`#4033`、`#4078`、`#4280`、`#4104`、`#4417`、`#4101–#4103`、`#3766`、`#3830`、`#4393`、`#4396` |
| **Wave C** | 阶段 2 前置 + 阶段 3 启动 + 阶段 4A/4C 循环 | 显式六阶段编排模型与 `LaunchReceipt` 启动器契约（修 `init_completed_at` 锚点、删 `#3488` 跨 run 续跑、融合 B16 前置与 B14 段级证据）；打包期冻结 Device Execution SDK（`#3498`）；循环引擎原生落地 **4C 自定义脚本循环** | `#3488`、`#3498`、`#3801`、`#3722`、`#4222`、`#3938`、`#4263`、`#4388`、`#3984`、`#3085`、`#3066`、`#3823`、`#4070`、`#3177`、`#3779` |
| **Wave D** | 阶段 6 测试结束 + JIRA 待提单数据报表 | 根任务树 `执行态 × 日志收敛态 × 交付态` 只读投影与强门禁；双平台（MTK + UNISOC）按根树展开、按 Build 隔离导出的 JIRA 交付引擎；收口终态性能债（分片锁/有界对账/载荷裁剪） | `#4296`、`#4299`、`#4395`、`#4266`、`#4281`、`#3316`、`#3328`、`#3403`、`#3526`、`#3457`、`#3456`、`#2623`、`#3499`、`#3500`、`#3480` |

### 9.5 业务策略裁定记录与剩余待细化项（其余顶层选型已于 §10 定型）

> 编排协议演进、Agent 运行时语言、中间件与存储拓扑等顶层技术选型已由 Owner 于 2026-12-09 裁定并落地为 **6 份 V2 宪章 ADR（`ADR-0073`–`ADR-0078`）**；以下四项业务策略中前两项已由 Owner 同日拍板固化，后两项在进入对应实施波次前确认细值：

1. **「刷机 + 稳定性测试」的编排形态（✅ 2026-12-09 Owner 已拍板，见 [`ADR-0073`](../adr/ADR-0073-v2-six-stage-workflow-and-execution-model.md) D2）**：
   - **两者兼顾**：底层共用同一套阶段 1 硬件交付状态机与主机级 K-Lane 互斥，同时支持「单 `Plan` 内置阶段 1 刷机 + 阶段 2–5 测试」与「独立刷机 `Plan` + `next_plan_id` 级联触发下游专项 `Plan`」。
2. **强制中止 `force` 的两档分级边界（✅ 2026-12-09 Owner 已拍板，见 [`ADR-0073`](../adr/ADR-0073-v2-six-stage-workflow-and-execution-model.md) D5，`#4420`）**：
   - **默认 `force=true`（`skip_disarm=false`）**：跳过耗时的 `5B Result Collect`，但保留**有界 `5A Device Disarm`（硬上限 ≤30s）**以防设备端压测进程脱缰；仅前端二次强确认携带 `skip_disarm=true` 时才硬跳过 5A 并显式转 `MAINTENANCE` 欠账。
3. **自定义脚本循环（4C）的多周期与产物保留策略（✅ 2026-12-21 Owner 已确认为 V2 真实刚需并立项为独立一等切片，见 `#4523`）**：
   - 与 `V2-S4`、`V2-S5` 解耦排期，由 `#4523` 独立批次定稿单个 `Plan` 的自定义脚本循环组上限与 15.4 对象存储 `stp-custom-artifacts/` 桶默认生命周期 TTL（建议默认 14 天），保持三轨正交故障隔离。
4. **JIRA 待提单数据报表的自动预生成时机（待竖切 3 细化，`#3351`）**：
   - 双平台交付引擎稳定后，是否开启对 S/A 级风险根任务树自动预生成 A 段只读冻结包（`PENDING_EXPORT`），B 段导出至 15.4 共享目录与 JIRA 建单保持人工触发。

---

## 10. V2 第一性原理技术架构总纲（Owner 已定型）

### 10.1 终极北极星目标与修订授权

本次全范围重构的终极目标不限于清零既有 Issue List，而是实现五项长期复利跃迁：

1. **更好用**：保留六阶段编排模型于后端、协议、Agent 与过程排障以屏蔽底层技术噪音，摒弃重型前端编排与执行 UI（写面触发交由 `V2-S5` 无前端 Agent API 与 Skill，见 `#4541`），前端聚焦高频实时掌控面，测试结束后直达零挂载双段交付物（`ADR-0078 v1.1`）。
2. **维护更便利**：打破巨石单文件、30 份脚本副本、319 个环境变量与 73 份叠罗汉 ADR 的维护税。
3. **复杂度大范围降低**：目标将核心代码与概念面压缩 **60%–70%**，彻底淘汰历史双轨、过渡开关与补丁式特判。
4. **平台性能快 100 倍**：在控制面吞吐、Agent 高频执行、日志去重与 JIRA 报表产出上实现数量级跨越。
5. **稳定性测试工作流稳定、可靠**：确定性终态收敛、零挂载卡死、零欠账死锁、零静默致盲、零脱缰设备。

> **架构修订授权（Owner 2026-12-09 明确授予）**：若既有 ADR、框架硬不变量或代码约束限制或违背上述五项初衷，架构设计与后续 V2 宪章 ADR 可以对其进行正式修订或替代（`Superseded`），但实施前仍必须通过正式 ADR 完成边界书面化并保留已验证的核心安全护栏。

### 10.2 已拍板 V2 黄金技术栈与系统拓扑

Owner 已于 2026-12-09 最终定型 V2 核心技术组合：**控制面 `PG + NATS JetStream（消息 + KV 一体）`**、**单二进制 Go Agent 与提权器**、**轻量对象存储直接部署在 15.4 存储机且全网 Agent 彻底零挂载**。

```mermaid
flowchart TB
    FE["前端工作台\nReact 19 + Vite + TanStack\nOpenAPI 自动生成类型 + 原生 WS/SSE 增量推送"]

    subgraph CP["控制平面主机 (仅 2 个基础服务: PG + NATS)"]
        API["纯异步 FastAPI + asyncpg 单连接池\n(移除双引擎 / SocketIO / SAQ / APScheduler 13 轮询)"]
        NATS[("NATS JetStream\n消息总线 + 持久化队列 + KV 瞬时遥测/在线态")]
        PG[("PostgreSQL\n仅存状态跃迁边 / 独占租约 / 长期事实表")]
    end

    subgraph FLEET["78-150 台 Linux Agent Host (彻底零 NFS / CIFS 挂载)"]
        GOA["单二进制 Go Agent\n原生 ADB TCP (127.0.0.1:5037)\n6 阶段内置驱动 + 外置脚本/工具托管 + 原子自更新回滚"]
        PRIV["单二进制 Go stp-agent-priv\n窄提权白名单 (uhubctl / usbnet / usb-authorized)"]
        HDD[("Agent 本地 HDD\n全量异常日志缓冲 N 天\n+ 本地固件缓存")]
        EXT["外置扩展 (零迁移门槛)\n存量刷机脚本 / 厂商工具 / 4C 自定义 Python·Shell"]
    end

    subgraph S154["15.4 存储机 (大容量本地物理盘)"]
        MINIO[("轻量对象存储\n单节点 MinIO / HTTP Store\n固件包 / 工具包 / 代表证据桶 (zstd+SHA256)")]
        SHARE["15.4 SMB 共享目录\n(QA 与厂商 JIRA 工具消费出口)"]
    end

    FE <==>|"HTTP/REST + 原生 WS/SSE 增量"| API
    API <--> PG
    API <==>|"nats-py 纯异步"| NATS
    NATS <==>|"nats.go 单双向长连接\nProtobuf 强类型契约 (agent_v2.proto)"| GOA
    GOA --- PRIV
    GOA --- HDD
    GOA -->|"os/exec 契约托管"| EXT
    GOA -->|"HTTP GET/PUT 预签名直传\n(固件下发 / 仅传每问题 1 份代表)"| MINIO
    API -.->|"签发预签名 URL + 触发 B 段交付"| MINIO
    MINIO -->|"同机本盘解压/硬链落盘\n零跨网拷贝发布终稿 .xls + 代表目录"| SHARE
```

#### 各层定型设计要点

1. **控制面（极简双基础服务：`PG + NATS JetStream`）**：
   - **纯异步 FastAPI + `asyncpg` 单引擎**：彻底退役 sync SQLAlchemy 引擎（DB 连接占用从 80 降至 ~20），热路径采用 Core SQL 批量写，杜绝连接池耗尽（`#4259`）与事件循环阻塞（`#3403`）。
   - **NATS JetStream 一体化中枢**：一个 ~20 MB 单二进制同时承担四项职责——① 控制面 ↔ 150 台 Agent 实时双向信令（控制面重启发版时 Agent 不断线）；② JetStream 持久化事件队列（替代 SAQ + APScheduler 13 个定时扫库 reconciler）；③ NATS KV 存储 3,750–10,000 台设备瞬时在线态/电量温度/实时阶段进度与并发限流（PG 写 QPS 下降 **95%+**，长期可退役 Redis）；④ 天然多控制面无状态路由（无需粘性会话与手工转发）。
   - **PostgreSQL 回归本质**：只持久化不可丢的状态跃迁边、设备独占租约（`device_leases`）、统一义务欠账与长期问题事实层（`issue_signature` / `issue_occurrence` / `delivery_version`），并在 V2 里程碑执行一次安全基线迁移压平（收口 177 份历史迁移）。
2. **Agent 与提权边界（单二进制 Go + 外置脚本零门槛兼容）**：
   - **单二进制 Go Agent**：原生连接本地官方 `adb server`（`127.0.0.1:5037` TCP wire protocol，`host:track-devices` 事件式发现 + `shell,v2` + `sync`），高频监控与采集零进程 fork；低频复杂命令（`adb bugreport` / `install-multiple`）仍委托官方 CLI。
   - **内置 vs 外置清晰分工**：高频通用动作（设备监控、4A 巡检、4B 单 Reconciler 采集解析、通用前置、常用 5A 解除探针）内建于 Go；**现有脚本库（98 个 `.py` / 1 个 `.sh`）无需一次性转 Go**，极复杂刷机封装（`flash_firmware*`）、厂商工具（`SPFlashTool` / `spd_dump` / 扫描引擎）与 **4C 自定义脚本循环** 全部通过 `os/exec` 标准契约托管运行。
   - **运维与安全升级**：Go 版单二进制 `stp-agent-priv` 收敛 root 启动耗时与安全面；全面切换为 **Pull-based 原子自更新与 30s 健康自检自动回滚**（摆脱 SSH 凭据依赖与宿主机 pip 403，Ansible 仅负责新机首次装机）；每主机升级为独立 **mTLS / Ed25519 身份凭证**（废除全局共享 `AGENT_SECRET`）。
   - **跨语言唯一契约**：仓库内维护唯一 Protobuf 定义（`contracts/proto/agent_v2.proto`），自动生成控制面 Python 与 Agent Go 强类型代码，编译期与 CI 强校验零漂移。
3. **存储与 15.4 交付链路（全网 Agent 零挂载 + 15.4 本机直出）**：
   - **全网 78–150 台 Agent Host 彻底零 NFS / CIFS 挂载**，根除内核 hard mount D 态不可杀挂死、挂载漂移（`#4109`）与权限冲突（`#4396`）。
   - **轻量对象存储（单节点 MinIO / HTTP Store）直接部署在 15.4 存储机本机本地物理盘**（独立数据目录，与外部 SMB 共享目录隔离；不占用控制面 `15.200` 磁盘与网卡带宽）。
   - **无挂载端到端日志流**：全量原始日志留在 Agent HDD（`N` 天后自动回收）→ Agent 经 NATS 仅推 ~2 KB 发生摘要到控制面实时入 PG 去重 → 控制面选定每问题 1 份代表并签发预签名 URL → Agent 边打包边 `zstd` 压缩 + SHA256 经 **HTTP PUT** 直传 15.4 本机对象存储 → 结束时控制面亚秒级读 PG 产出 A 段只读预览（`PENDING_EXPORT`）→ 工程师复核确认后点击 B 段导出，由 15.4 本机执行**同机本盘解压/硬链落盘（零跨网拷贝）**，发布终稿 **JIRA 待提单 `.xls` 报表** 与代表目录至 15.4 共享目录（`EXPORTED`），下游 QA 与厂商 JIRA 工具零改动兼容。
4. **前端（保留现代底座 + 高频实时掌控面，ADR-0078 v1.1）**：
   - 前端必须保留 **React 19 + TypeScript + Vite + Tailwind + Radix UI + TanStack Query/Virtual**；
   - 前端必须对所有新增 V2 端点使用 **FastAPI OpenAPI 自动生成 TypeScript 类型与客户端**（存量 3,941 行手写 `types.ts` 保持现网 V1 兼容，待整套 V2 开发完成并完成生产 V1→V2 切换后独立退役）；
   - 控制面与前端在 V2 路径必须使用 **FastAPI 原生 WebSocket / SSE 增量推送**（`python-socketio`、`socket.io-client` 与 `socketio.ASGIApp` 保持过渡并存，待生产 V1→V2 切换后独立退役）；
   - 平台必须摒弃高成本、低回报的重型六阶段前端编排与执行 UI 构建（完整保留 ADR-0073 六阶段后端、协议、Agent 模型与过程排障，原生六阶段写面触发交由 `V2-S5` 无前端 Agent API 与 Skill 承接，4C 自定义脚本循环保留为 `#4523` 独立一等切片），前端聚焦**高频实时掌控面**（测试运行六阶段反馈/日志盲态/分级强停、主机/设备/控制平面实时健康、测试结束根树三维投影与零挂载双段交付），并以独立子组件挂载既有入口壳（含 `FileServerPage` §5.2 窄只读插槽授权）。

#### 明确维持不变的三项技术栈边界（Owner 2026-12-30 锁定）

围绕「Linux Agent Host 从 Python 切换为 Go」的长期复利延伸演进（跟踪载体 `#4738`–`#4742`），以下三项边界经 Owner 2026-12-30 正式裁定**维持不变**（完整裁决与复议触发条件见 [`docs/governance/out-of-scope.md`](../governance/out-of-scope.md)）：

1. **控制面后端语言维持 Python FastAPI**：高频遥测已由 NATS KV 承载、大文件直连对象存储、高频执行下沉 Go Agent；规划者与实施者不得以对标 Go Agent 为由将 FastAPI 业务编排层整体重写为 Go 或 Rust。实施者必须将控制面优化聚焦于清零存量同步 DB 文件（`#517`）与按 `#4689` 退役旧代码；若未来出现已实证的热流瓶颈，规划者可以仅将单一极热事件消费器下沉为独立 Go worker。
2. **前端框架栈维持 React 19 + Vite + TanStack**：实施者不得更换前端框架或引入第二套并行前端框架。实施者必须围绕页面减法（`#4742`）、OpenAPI 自动类型生成与高频实时掌控面推进前端演进（[ADR-0078](../adr/ADR-0078-v2-frontend-openapi-ws-and-workbench.md) v1.1 D4）。
3. **原厂闭源刷机协议不逆向重写**：规划者与实施者不得自研或逆向重写芯片厂商私有烧录协议（如 `SPFlashTool`、`spd_dump` 底层下载协议）。实施者必须维持 Go `execrunner` 托管原厂二进制，并将平台侧投入聚焦于外层状态机、不可变固件清单校验、端口隔离与 K-Lane 互斥（[ADR-0075](../adr/ADR-0075-v2-go-agent-and-privilege-runtime.md) D2、`#4738`）。

### 10.3 五大「100× 提速 + 大幅降复杂」架构收益预期

| 架构层 | V1 实测基线 | V2 定型架构目标 | 核心跃迁收益 |
|---|---|---|---|
| **控制面数据与通信** | 双 SQLAlchemy 池（80 连接）、15s 全量心跳写 PG、10+ REST 轮询 + SocketIO + 13 个扫库 reconciler | 单异步 `asyncpg` 池（~20 连接）+ `NATS JetStream`（总线/队列/KV 一体）+ 原生 WS/SSE | PG 写 QPS **降 95%+**；指令/中止延迟 **30s → <100 ms**；控制面重启 150 台 Agent 零断连 |
| **Agent 执行与运维** | 9.1 万行 Python + 56 脚本目录 + 每次巡检 fork Python/ADB + SSH/pip 推送 | 单二进制 Go Agent（原生 ADB TCP 零 fork）+ Go `stp-agent-priv` + Pull 原子自更新回滚 | 高频监控提速 **30–100×**；单机带机量 **25 → 100+ 台**；Agent 核心代码 **降 70%+**；彻底消灭 pip 403 与 SSH 运维债 |
| **设备日志与 JIRA 交付** | `CURRENT` 全传 473 GB + 78 台直挂 CIFS + 全局单 `flock` 调 Py3.7 CLI 合并 `.xls` + `extract_task` 二次拷贝 | 全网 Agent 零挂载 + 实时解析推摘要 + DB 原生去重 + 15.4 本机对象存储仅传代表 + 同机秒级落盘导出 | 跨网传输量 **降 96%+**；出表耗时 **10–30 分钟 → <1 秒（600×+）**；彻底消灭内核 D 态挂死与挂载漂移 |
| **工作流与安全模型** | 三段式 `init/patrol/teardown` + 脚本下标反推 + `teardown` 混放解除与收取 + `force` 一刀切 | 原生六阶段状态机（`flash` 免软件前检 + 4C 原生轨道 + `5A/5B/5C` 三分）+ 统一 `OBLIGATION_FAMILIES` + 分级 `force` | 模型与业务 1:1 对齐；彻底消灭欠账死锁、误伤刷机与脱缰执行体 |
| **文档与配置治理** | 73 份叠加 ADR + 319 个环境变量 + 177 份迁移 + 3,941 行手写 `types.ts` | 收束为 **6 份 V2 宪章 ADR** + **<30 个强类型配置** + 压平基线迁移 + OpenAPI 自动生成前端类型 | 整体维护复杂度 **下降 60%–70%** |

### 10.4 授权修订 / 替代的既有 ADR 与硬约束清单（已由 `ADR-0073`–`ADR-0078` 正式立项）

以下既有约束已获 Owner 授权并经 6 份 V2 宪章 ADR（[`ADR-0073`](../adr/ADR-0073-v2-six-stage-workflow-and-execution-model.md)、[`ADR-0074`](../adr/ADR-0074-v2-control-plane-async-nats-jetstream.md)、[`ADR-0075`](../adr/ADR-0075-v2-go-agent-and-privilege-runtime.md)、[`ADR-0076`](../adr/ADR-0076-v2-zero-mount-object-store-and-log-funnel.md)、[`ADR-0077`](../adr/ADR-0077-v2-root-tree-finalization-and-jira-delivery.md)、[`ADR-0078`](../adr/ADR-0078-v2-frontend-openapi-ws-and-workbench.md)）正式修订或替代，实施者必须同步保留底行所列的既有核心安全护栏：

| 类别 | 涉及 ADR / 约束 | V2 处置动作 |
|---|---|---|
| **编排与动作格式** | `AGENTS.md` 硬不变量、ADR-0016、ADR-0020 | **修订**：解除 `lifecycle={init,patrol,teardown}` 与唯一 `script:<name>` 限制，确立原生六阶段 + 三轨循环协议与 `builtin:*` / `script:*` 双形态 |
| **数据分层与连接池** | `AGENTS.md` Redis 约束、ADR-0004、ADR-0018、ADR-0047 D3 | **修订 / 替代**：瞬时在线态与高频遥测迁入 NATS KV（PG 只写状态边与事实）；合并为单异步 `asyncpg` 连接池；以 NATS JetStream + 原生 WS/SSE 替代 SAQ / APScheduler / `python-socketio` |
| **脚本发布与部署** | ADR-0035、ADR-0040、ADR-0051 | **修订收窄**：平台内置能力随 Go Agent 单二进制原子发布并支持自动回滚；不可变包机制收窄至外部厂商工具与用户自定义脚本；主机认证由共享 `AGENT_SECRET` 升级为每主机 mTLS / Ed25519 |
| **设备日志与存储** | ADR-0025、ADR-0027 #7、ADR-0028、ADR-0032、ADR-0062（双轨与挂载条款） | **替代（Supersede）**：废止 `CURRENT`、`extract_task`、Agent 直挂 NFS/CIFS、中间 `.xls` 与控制面全局单 `flock`；确立单一实时流 + DB 原生去重 + 15.4 本机对象存储代表直传 + 亚秒级直出 `.xls` |
| **设备归还与临界区** | ADR-0061、ADR-0063、ADR-0065 | **修订**：`flash` 硬件阶段跳过软件级 `init_return_check` 并支持受控原子重刷自愈欠账；`post_test` 拆清 `5A Disarm` 与 `5B Collect`（收取永不建锁机欠账）；`force` 中止分级保障非刷机专项的 `5A Disarm` |
| **必须完整保留继承的护栏资产** | ADR-0019（`DeviceLease` fencing token）、ADR-0037（`stp-agent-priv` 窄提权白名单）、ADR-0048（执行链与业务结论分离）、ADR-0056/0062 I1（发生幂等事实模型）、ADR-0069（刷机 K-Lane 互斥）、ADR-0070（`root_plan_run_id` 根树模型） | **完整保留并继承**：V2 重构不得弱化或丢弃既有生产踩坑换来的安全与正确性不变量 |

### 10.5 绞杀者模式（Strangler-Fig）平滑切换与真机验证门槛

为防止「全面重写停摆半年」风险，平台必须采用**不推倒业务库、按独立竖切渐进演进、在 `15.201`（原 `8.31`）预演场地验证通过后再切量现网**的绞杀者策略（切量前对现网 V1 零影响）：

1. **竖切 1（通信与数据底座先上线）**：部署 `NATS JetStream` + 15.4 本机轻量对象存储；控制面迁单异步 `asyncpg` 池并将实时遥测迁入 NATS KV，前端切原生 WS/SSE 与 OpenAPI 自动类型生成（立即消除 503 与准入停摆）。
2. **竖切 2（Go Agent 核心 + 真机三阶验证 + 灰度放量）**：交付 `agent_v2.proto`、单二进制 Go Agent（原生 ADB TCP + 六阶段执行器 + 外置脚本托管 + 原子自更新）与 Go `stp-agent-priv`；必须通过三阶真机验证——① 单机全机型矩阵冒烟（MTK NX2/NX3/LX3 + UNISOC P525/P532 + Android 16，验证 `track-devices` / `shell,v2` / 大文件 `sync` / 中途拔线）；② 单机 25+ 台 24h 满载压测（与现网 Python Agent 对比 CPU/内存/p99）；③ 3–5 台生产金丝雀主机 72h–7D 长稳灰度后滚动放量。
3. **竖切 3（单轨实时日志漏斗 + 亚秒级 JIRA 交付引擎）**：上线端侧单 Reconciler 实时摘要上报 + DB 原生去重 + 15.4 本机对象存储代表直传 + 15.4 同机本盘 B 段导出终稿 `.xls`；完成 MTK + UNISOC 双平台切量后，物理下线 `CURRENT`、`extract_task` 与全网 Agent 的 NFS/CIFS 挂载。
4. **竖切 4（`V2-S4`：前端高频实时掌控面、分级强停与零挂载双段交付，ADR-0078 v1.1）**：前端必须在既有入口壳（零新路由/页面/菜单、含 `FileServerPage` §5.2 窄只读插槽授权）挂载独立 V2 子组件，交付测试运行六阶段反馈与日志盲态/实时去重、分级 `force` 强停、主机/设备/控制平面实时健康，以及根任务树三维投影与 A/B 零挂载双段交付闭环；实施者必须在 `15.201`（原 `8.31`）预演场地执行全部验证，不得开启现网 V1 的 `STP_V2_*` 开关，也不得改动或移除既有的 V1 路径。
5. **竖切 5（`V2-S5`：无前端 Agent 触发 API + Skill）与 `4C` 独立切片**：平台必须交付原生六阶段无前端 Agent 触发 REST API（`preview` + 不可变确认指纹 + `dispatch` 409 防漂移）与外部 Agent Skill（`#4541`），并将 `4C` 自定义脚本循环（`#4523`）作为独立一等切片解耦推进。
6. **生产 V1→V2 切换后独立退役里程碑**：待整套 V2 开发验收完成并完成生产 V1→V2 切换后，平台必须在独立退役里程碑中物理移除 `python-socketio`、`socket.io-client`、`socketio.ASGIApp` 包装层、存量手写 `frontend/src/utils/api/types.ts`、Redis/SAQ/APScheduler 轮询代码与过期环境变量，并收束历史过渡文档。
