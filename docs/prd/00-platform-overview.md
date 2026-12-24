# PRD：稳定性测试管理平台（平台级）

- **状态**：Living  
- **版本**：1.2
- **日期**：2026-12-21
- **愿景详述**：[`project-vision.md`](../project-vision.md)

---

## 1. 产品陈述

为 Android 稳定性专项提供 **Plan 编排 → 多机多设备执行 → 实时监控 → 崩溃采集 → 去重报告 → JIRA 提单** 的一体化平台，支撑 **数小时至数天** 长跑无人值守。

### 1.1 稳定性测试业务重构目标

**当前首要目标是从稳定性测试业务出发重构整个平台，让平台从「能用」走到「好用」。**
V1 完成的是 0→1 的业务可行性验证，「能用」是那一阶段的及格线；V2 面对的是「从能用到好用」，
衡量成败的核心标尺是三条：减少使用者心智负担、提高执行效率、加强平台运行稳定性与结果可信度。
拿到一个软件版本（Build）后，测试工程师能在平台内安排测试，识别运行中的异常，核实每台设备实际测了多少，
决定哪些需要补测，并向研发和测试负责人交付可复核的结果。日常判断尽量不再依赖查库、登录主机或手工拼表。
下面五个问题可用于开发时对照目标体验。

| 工程师要做的决定 | 平台要给出的依据 |
|---|---|
| 这个版本还缺什么测试？ | 按项目、Build 和专项对照目标与覆盖情况，能追到根任务、子任务和单机作业。 |
| 哪些设备可以开跑？ | 所选方案、目标版本、设备条件、占用或未归还的原因，以及可采取的下一步。 |
| 继续等、介入还是中止？ | 展示专项实际进展、最近有效证据和异常发生时的设备环境，区分等待、失联和已确认的业务失败。 |
| 哪些结果可信，哪些要补测？ | 分开看执行状态、已证实的执行量和专项结论。保留未知与冲突，能核对补跑覆盖了哪个原目标。 |
| 设备能否复用，结果能否交付？ | 分别核对设备侧归还证据、日志缺口、报告归属和可读性。需要 Jira 交付的专项还能看到预检结果和缺失项。 |

**V2 是实现上述目标的一部分。** 当前在 [15.201（原 8.31）独立预演场](../../deploy/staging-v2/README.md)验证 V2，
包括 [Go Agent](../adr/ADR-0075-v2-go-agent-and-privilege-runtime.md) 和[中心存储](../adr/ADR-0076-v2-zero-mount-object-store-and-log-funnel.md)。
中心存储的目标部署位置是 15.4，预演期间由 15.201（原 8.31）承担这个角色。预演使用独立的控制面、数据库和存储。
跑通前不干扰生产环境，不接入现网设备池，不读写生产 15.4 共享目录。
预演通过后，生产灰度和切换仍按[工作流总纲 §10.5](../design/2026-12-08-test-plan-workflow-skeleton.md)及相应批次另行决策。

**执行触发不建重型编排前端。** V2 保留[六阶段编排设计](../adr/ADR-0073-v2-six-stage-workflow-and-execution-model.md)，
用于清晰隔离操作职责与加速排障；摒弃的仅是高成本低回报的重型前端编排与执行界面构建：执行触发写面由
「无前端 Agent」承接——Agent 经结构化询问收集测试信息，走只读查询与 `preview` 干跑预检，经使用者逐项确认后
调用 V2 API 触发执行。该边界已在 [ADR-0078](../adr/ADR-0078-v2-frontend-openapi-ws-and-workbench.md)（Accepted v1.1）定稿，
完整构想见 [GitHub #4541](https://github.com/DUElost/stability-test-platform/issues/4541)。

**平台前端集中做三件实时掌控的事**：测试运行过程反馈、主机 / 设备 / 控制平面实时情况、测试结束时的
平台链路结果收取，三者必须由平台前端直接实时承接，不依赖使用者反复驱动 Agent 查询。现网散落在平台外的
测试脚本统一收口进 V2 4C 自定义脚本循环轨道托管，遏制外置脚本无序膨胀，扩展验收项见
[GitHub #4523](https://github.com/DUElost/stability-test-platform/issues/4523)。

开发时可以挑一个真实问题，对比改动前后工程师看到的证据、少做的手工操作，以及在证据缺失时还能否选对下一步。
例如 Aging DDR 计划 7 轮，仅有启动成功记录时，工程师能否看出执行量未知、缺哪份证据、从哪里继续核查？
具体样例、判断依据和候选指标见[2026-12-12 业务评估](../reviews/STP_BUSINESS_ASSESSMENT_2026-12-12.md)。该评估是历史快照，不增加下文的验收门槛。

---

## 2. 目标用户

| 角色 | 核心任务 |
|------|----------|
| 测试运维 | 创建/调度 Plan、监控 PlanRun、处理失败设备 |
| 开发 | 查看崩溃证据、运行日志、去重报告 |
| 平台研发 | 扩展脚本、维护 Agent、对接 NFS/ADB |

---

## 3. 核心能力（当前已实现）

| 能力 | 说明 | 设计参考 |
|------|------|----------|
| Plan 编排 | init/patrol/teardown + Plan 链 | ADR-0020、`design/01-execution-pipeline.md` |
| 派发门禁 | 脚本 sha 对齐、主机可达 | ADR-0021 |
| 多机执行 | Agent + ADB + 设备租约 | ADR-0019 |
| 实时监控 | SocketIO + PlanRun 聚合 API | ADR-0021 C5 |
| Watcher | AEE/信号检测与拉取 | ADR-0018 |
| 脚本目录 | scan 入库、版本化参数 | ADR-0020、ADR-0023 |
| 去重/JIRA | scan/merge/extract + jira runs | ADR-0025 |
| 安全 | Cookie/CSRF、审计、角色 | ADR-0024、ADR-0015 |
| 定时调度 | Cron 触发 Plan | schedules API |

---

## 4. 核心用户旅程

### 4.1 创建并执行专项

1. 脚本 scan 入库 → 创建 Plan（PlanStep 引用 script:version）  
2. 选择设备/主机 → 执行 → 派发门禁通过  
3. PlanRun 详情页：门禁、时间线、设备矩阵、Watcher 异常  
4. 终态：报告、去重、可选 JIRA

### 4.2 长跑无人值守

1. Patrol 周期执行 monkey_check  
2. Watcher 检测崩溃 → log_signal + HDD 拉取  
3. Agent 重启后 RESUME 恢复 Watcher（ADR-0025 D5）  
4. 过程中/终态归档与去重（方案 C 五触发，Sprint 4）

### 4.3 运维

1. 主机管理、热更新、设备状态  
2. 审计日志、通知规则（admin）  
3. 生产部署 checklist + preprod drill

---

## 5. 非目标（平台级）

- 多控制平面水平扩展（ADR-0025 D1 推迟）  
- Loki 式集中日志检索（D2 不引入）  
- 内置 Monkey 以外的通用 CI/CD  
- 移动端 App

---

## 6. 成功标准（平台级）

| ID | 标准 |
|----|------|
| PS-1 | 单 PlanRun 可从创建至终态完成，设备锁释放 |
| PS-2 | CI：backend pytest + frontend tsc/build 通过 |
| PS-3 | 主链集成测试 `test_main_chain_happy_path` 通过 |
| PS-4 | 生产 checklist 冒烟项可执行（见 acceptance） |
| PS-5 | 真机专项 ≥1 次端到端签字（运维流程，非 CI 强制） |

验收详表：[`acceptance/00-platform-smoke.md`](../acceptance/00-platform-smoke.md)

---

## 7. 子域 PRD

| 主题 | 文档 |
|------|------|
| 方案 C 存储与归档 | [`2026-plan-c-storage-and-archive.md`](./2026-plan-c-storage-and-archive.md) |
| 后续 Epic | [GitHub #32](https://github.com/DUElost/stability-test-platform/issues/32) |

---

## 8. 关联文档

- 系统总览：[`design/00-system-overview.md`](../design/00-system-overview.md)  
- ADR 索引：[`adr/README.md`](../adr/README.md)
