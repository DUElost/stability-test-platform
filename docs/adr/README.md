# ADR（Architecture Decision Record）索引与规范

本目录用于沉淀 `stability-test-platform` 的架构决策，服务于长期维护与 AI 检索。

## 状态定义

- `Proposed`：已提出，待评审/待实施。
- `Accepted`：已确认并作为当前基线执行。
- `Superseded`：已被后续 ADR 替代。
- `Deprecated`：不再推荐使用，但暂未完全移除。

## 优先级定义

- `P0`：必须优先完成，直接影响系统稳定性/安全性/发布可行性。
- `P1`：应在近期里程碑内完成，显著影响效率与可维护性。
- `P2`：中期推进，偏能力增强与体验提升。

## 编号与命名

- 文件名格式：`ADR-xxxx-<slug>.md`
- 编号规则：按提交顺序递增，不复用旧编号。
- 附录规则（#1523）：ADR 的附录沿用父编号 + 大写字母后缀（`ADR-xxxx-A-<slug>.md`），不占独立编号、不参与编号递增；主文档引用附录用子编号指向。
- 推荐先新增 ADR，再做代码改动；若代码已先落地，需补录 ADR 并标明“补录日期”。

## 编写模板

```md
# ADR-xxxx: 标题
- 状态：Proposed | Accepted | Superseded | Deprecated
- 优先级：P0 | P1 | P2（Proposed 建议必填）
- 目标里程碑：M1 | M2 | M3 | M4 | M5 | M6 | M7（Proposed 建议必填）
- 日期：YYYY-MM-DD
- 决策者：架构组/研发组
- 标签：调度, 数据库, 安全
- 归属域：semantic-ownership <key>（新建 ADR 必填，无对应概念写 `n/a（理由）`；存量触碰时补。key 见 docs/design/2026-semantic-ownership.md）

## 背景

## 决策

## 备选方案与权衡

## 影响

## 落地与后续动作

## 关联实现/文档
```

> `归属域` 字段：**新建 ADR 必填**（S15⑦ 按头部日期 ≥ 2026-09-22 判，`n/a（理由）` 为合法逃生值），
> 存量**触碰即补**，不做一次性全库补齐（#3014 案 1A）。该字段指向的是
> [语义归属索引](../design/2026-semantic-ownership.md) 的表行 key，**不是**把内容裁决权交给索引。
> **修订既有 ADR 时不要把 `- 日期：` 改成修订日**：S15⑦ 以该日期判「是否新建」，修订一律走 `- 版本记录：`。

## 当前 ADR 清单

| 编号 | 标题 | 状态 | 优先级 | 目标里程碑 | 现态摘要 |
|---|---|---|---|---|---|
| [ADR-0001](./ADR-0001-control-plane-and-agent-architecture.md) | 控制面 + 执行面分层架构 | Accepted | - | - | 已实现 |
| [ADR-0002](./ADR-0002-single-process-with-internal-schedulers.md) | 单进程后端 + 内置后台调度线程 | Superseded | - | - | 已被 ADR-0018 取代 |
| [ADR-0003](./ADR-0003-task-run-state-machine-and-device-lock-lease.md) | 任务状态机与设备锁租约机制 | Accepted | - | - | 已实现（统一锁服务 + 会话看门狗） |
| [ADR-0004](./ADR-0004-heartbeat-driven-host-device-liveness.md) | 心跳驱动的主机/设备在线性模型 | Accepted | - | - | 已实现（watchdog 接管心跳超时） |
| [ADR-0005](./ADR-0005-database-strategy-sqlite-first-postgresql-ready.md) | SQLite 起步 + PostgreSQL 兼容演进 | Deprecated | - | - | 已废弃，统一使用 PostgreSQL |
| [ADR-0006](./ADR-0006-realtime-communication-rest-plus-websocket.md) | REST + WebSocket 的实时通信分工 | Accepted | - | - | 已实现 |
| [ADR-0007](./ADR-0007-tool-template-workflow-extension-model.md) | 工具配置 + 任务模板 + 工作流扩展模型 | Accepted | - | - | 已实现 |
| [ADR-0008](./ADR-0008-schema-migration-governance-alembic-only.md) | 统一 Schema 迁移治理（Alembic Only） | Accepted | P0 | M1 | 已实现 |
| [ADR-0009](./ADR-0009-websocket-auth-and-endpoint-config-unification.md) | WebSocket 鉴权与端点配置统一化 | Superseded | P0 | M1 | 已取代 |
| [ADR-0010](./ADR-0010-deployment-pipeline-jobification.md) | 部署能力作业化（异步、幂等、可回放） | Superseded | P1 | M2 | 已被 ADR-0020 取代 |
| [ADR-0011](./ADR-0011-observability-and-alerting-evolution.md) | 可观测性与告警体系演进 | Accepted | P1 | M2 | 第一层已实现（与 ADR-0036 分工 What vs How） |
| [ADR-0012](./ADR-0012-post-completion-pipeline-jira-automation.md) | 后处理流水线到 JIRA 自动提交演进 | Accepted | P2 | M3 | 第 1 层已实现；第 2 层收敛为自动出提单清单待实施，第 3 层不采纳 |
| [ADR-0013](./ADR-0013-frontend-feature-expansion.md) | 前端功能模块扩展（任务实例、问题追踪、环境资源） | Accepted | P1 | M2 | 已实现 |
| [ADR-0014](./ADR-0014-pipeline-execution-engine.md) | Pipeline 执行引擎架构 | Accepted | P1 | M2 | 已实现（锁验证 + 参数表单） |
| [ADR-0015](./ADR-0015-audit-log-system.md) | 审计日志系统 | Accepted | P1 | M2 | 已实现 |
| [ADR-0016](./ADR-0016-deprecate-base-test-case.md) | 废弃 BaseTestCase，以 Pipeline Action 为唯一执行模型 | Accepted | P0 | M2 | 已完成（代码零残留） |
| [ADR-0017](./ADR-0017-phase0-state-closure.md) | Phase 0 状态闭环 | Accepted | P0 | M1 | 已实现 |
| [ADR-0018](./ADR-0018-infrastructure-layer-framework-adoption.md) | 基础设施层框架引入（SAQ / APScheduler / python-socketio） | Accepted | P0 | M2 | 已实现 |
| [ADR-0019](./ADR-0019-android-device-lease-and-capacity-scheduling.md) | Android Device Lease 与容量调度模型 | Accepted | P0 | M3 | 已实现（Phase 1-6e 落地） |
| [ADR-0020](./ADR-0020-plan-step-one-shot-migration.md) | Plan-Step 一次性切换与旧编排模型移除 | Accepted | P0 | M3 | 已实现 |
| [ADR-0021](./ADR-0021-script-content-alignment-gate.md) | 派发门禁 / PlanRun 详情 / 脚本内容对齐 | Accepted | P0 | M3 | 已实现（C5a–C6） |
| [ADR-0022](./ADR-0022-patrol-heartbeat-aggregation.md) | Patrol 周期心跳聚合与退避 | Accepted | P1 | M3 | 已实现 |
| [ADR-0023](./ADR-0023-script-traceability.md) | 脚本溯源与 sha256 契约 | Accepted | P1 | M3 | D1–D4 已实现（#3350）；D6 转源头守卫（#3349）；D5/D7/D8 撤销 |
| [ADR-0024](./ADR-0024-browser-session-security-hardening.md) | 浏览器 Web 会话安全化（HttpOnly Cookie + CSRF + refresh 黑名单） | Accepted | P0 | M3.2 | v1.2：已实现；internal 无 TLS 豁免 Secure 强制与跨标签 refresh 限制（#909/#1200） |
| [ADR-0025](./ADR-0025-phase4-architecture-alignment.md) | Phase 4 架构对齐（方案 C：存储三级 + Agent 归档闭环） | Accepted | P2 | M4 | 已实现（Sprint 1–4） |
| [ADR-0026](./ADR-0026-plan-execution-scaling.md) | 大规模化测试计划执行架构（准入队列 + 四层调度 + 控制面减负） | Accepted | P0 | M5 | P0–P2 已收口；P3 见 ADR-0027 |
| [ADR-0027](./ADR-0027-control-plane-horizontal-scaling.md) | 控制面水平扩展（Leader Election + 多实例） | Accepted | P2 | M6 | P3-1..P3-4 已落地（opt-in 多实例）；merge 仍为单实例绑定（#2189） |
| [ADR-0028](./ADR-0028-device-log-event-and-continuous-upload.md) | 设备日志事件实体 + PlanRun FAILED 触发上送 + 存储路径收敛 | Accepted | P1 | 阶段 3 | 方案 A 生产生效；`PRUNE_LOCAL` 不在 fleet 开启（终态归 ADR-0062） |
| [ADR-0029](./ADR-0029-project-taxonomy-and-param-layering.md) | 项目分类域（TestProject 登记簿 + facet 分类） | Accepted | P1 | M7 | v2.7：派生归属已落地，新增 PRODUCT 匹配维度与 `log_profile` 收敛启用（ADR-0067） |
| [ADR-0030](./ADR-0030-multi-case-suite-management.md) | 多用例平台化管理（test_suite / test_case + 外部管理面） | Accepted | P0+P1 | M7 | v1.10：P0–P2 核心已落地；套件管理面仅接受用户 token（写=admin） |
| [ADR-0031](./ADR-0031-platform-ai-assistant.md) | 平台 AI 助手（运维域 LLM 助手与风险分级自治边界） | Accepted | P1 | M8 | v1.7：阶段二/三已落地，工具面覆盖 T0–T2b 且权限 ⊆ 账号 API 权限 |
| [ADR-0031-A](./ADR-0031-A-appendix-phase3-core-write-tools.md) | ADR-0031 附录 A：阶段三核心业务写操作 | Accepted | P1 | M8 | 已落地；Plan 执行链路写操作纳入助手工具面（#658） |
| [ADR-0032](./ADR-0032-unisoc-mtk-parallel-dedup-pipelines.md) | 展锐与 MTK 并列日志链路（Watcher + 归档） | Accepted | P1 | M7 | v1.3：双平台并行归档与 DLE 同构；UNISOC 控制面 merge 走 Scan-Result-GT（#4280） |
| [ADR-0033](./ADR-0033-tool-kit-ecosystem-integration.md) | 外部工具统一接入契约与包管理解耦模型 | Accepted | P1 | M7 | v1.15：Phase A/B 机械面落地，D3 按 `kind=script/tool` 拆分（后续并入 ADR-0051） |
| [ADR-0034](./ADR-0034-multi-harness-execution-contract.md) | 多 Harness 并行执行契约与执行登记 | Accepted | P1 | M7 | v1.15：细则见 `execution-contract.md`；含 M2 云端实施与对称 PR 前检 |
| [ADR-0035](./ADR-0035-agent-host-identity.md) | Agent 主机身份与凭据体系 | Accepted | P1 | — | v1.2：当前接受共享 `AGENT_SECRET`，目标形态每主机凭据与升级触发条件已定（未实施） |
| [ADR-0036](./ADR-0036-notification-delivery-semantics.md) | 通知投递语义契约 | Accepted | P2 | M7 | v1.0：SAQ 唯一重试 owner + 投递级幂等 + 事实落 DB（与 ADR-0011 分工） |
| [ADR-0037](./ADR-0037-agent-host-privilege-boundary.md) | Agent 主机提权边界（Privilege Boundary Wrapper） | Accepted | P1 | M7 | v0.9：单一 wrapper `/usr/local/sbin/stp-agent-priv`；含 `usb-power`、`xhci-rebind` 与 `usbnet-*` |
| [ADR-0038](./ADR-0038-host-retirement-semantics.md) | 主机退役语义（Host Retirement Semantics） | Accepted | P2 | M7 | v0.3：`retired_at` 终态与 14 面收口已落地；D9 设备面意图已裁决（#3159） |
| [ADR-0039](./ADR-0039-script-version-immutability-narrowing.md) | 脚本版本不可变契约收窄——直至零引用退役 | Superseded | P1 | M7 | 已被 ADR-0051 取代（D5 继承删除纪律） |
| [ADR-0040](./ADR-0040-deployment-artifact-digest-protocol.md) | 部署摘要协议（artifact 内容寻址 + 空操作收敛） | Accepted | P2 | M7 | v1.2：digest 唯一驱动 drift；D8 `host-resources` 层已退役（#3288） |
| [ADR-0041](./ADR-0041-independent-site-delivery-and-management.md) | 独立站点交付与管理边界 | Accepted | — | 多站点 P0 | 站点自治、本地账号与统一交付运维分期交付（未实施） |
| [ADR-0042](./ADR-0042-settings-convergence-and-bare-read-boundary.md) | 配置读取收敛——分域 pydantic-settings 与裸读取边界 | Accepted | P1 | M7 | v1.3：P1 试点与 P2 四片已落地，D3 补 ADR-0033 legacy 键退出豁免 |
| [ADR-0043](./ADR-0043-abort-grace-subject-alignment.md) | 中止宽限的请求主体同构 | Accepted | P1 | M7 | v1.1：已落地（PR #2165）；run/host 主体对齐计时，host 时钟存在即覆盖 |
| [ADR-0044](./ADR-0044-agent-install-execution-ownership.md) | Agent 安装的执行归属——RunConsole 自持 | Accepted | P1 | M7 | v1.1：RunConsole 为安装唯一 owner；审计保留视界对齐 ADR-0050（90d） |
| [ADR-0045](./ADR-0045-risk-level-vocabulary.md) | 风险分级的对外词表——统一到 S/A/B | Accepted | P2 | M7 | v1.0：已落地；对外 `S/A/B/UNKNOWN`，翻译仅保留在前端徽标表 |
| [ADR-0046](./ADR-0046-control-plane-checkout-roles.md) | 控制面检出的角色分离——开发工作区 vs 部署源 | Superseded | P1 | M7 | 已被 ADR-0051 D6 接管 |
| [ADR-0047](./ADR-0047-db-pool-and-connection-capacity.md) | 控制面 DB 连接池与 PG 上限的容量取向 | Accepted | P1 | M7 | v1.3：启动期总量预算硬门禁 + 503 过载语义（20/20、reserve=8）；不合并双池、不引 pgbouncer |
| [ADR-0048](./ADR-0048-execution-status-semantics-v2.md) | 执行状态语义 v2——移除 run 级阈值判红 | Accepted | P1 | M7 | v1.1：废止阈值判红，保留 `PARTIAL_SUCCESS`（`failed_only>0`）与前端派生通过率 |
| [ADR-0049](./ADR-0049-audit-log-retention-layering.md) | `audit_logs` 分层保留期与裁剪 | Accepted | P2 | M7 | v1.0：已落地（#2741）；security/business/session 分层 180/90/30 天 |
| [ADR-0050](./ADR-0050-install-evidence-retention-alignment.md) | `audit_logs` 保留期与 ADR-0044 D3 安装证据对齐 | Accepted | P3 | M7 | v1.0：明示接受 business 90d 审计视界，布尔事实走 `host.extra` |
| [ADR-0051](./ADR-0051-release-unit-and-content-addressing.md) | 发布单元与内容寻址——不可变性移至包 | Accepted | P1 | M7 | v1.9：Phase 0/2a/2b/3 与 D6/D7 已落地（全机队包模式）；Phase 1/4/5 余部待收口 |
| [ADR-0052](./ADR-0052-terminal-fact-parent-aggregation-decoupling.md) | 终态事实与父 Run 聚合解耦 | Accepted | P1 | M7 | v1.1：D1–D5 接受（`plan_run_pending_aggregation` 异步合并），D6 独立队列不采纳 |
| [ADR-0053](./ADR-0053-center-storage-event-dedup.md) | 中心存储事件去重 | Superseded | P1 | M7 | 已被 ADR-0062 取代（D7 提单去重原则由 ADR-0062 承接） |
| [ADR-0054](./ADR-0054-agent-control-plane-shared-contracts.md) | Agent 与控制面的共享契约包 `backend/agent/contracts/` | Accepted | P2 | M7 | v1.0：已落地（#3298）；纯契约包随 `agent-code` 下发，C3 基线清零 |
| [ADR-0055](./ADR-0055-schedule-device-selector.md) | 定时回归链的设备选择（fixed / selector） | Accepted | P2 | M7 | v1.0：存量迁 `fixed`，新增条件现算 `selector` 模式（未实施） |
| [ADR-0056](./ADR-0056-terminal-fact-layer.md) | 终态事实层——签名行、DLE 摘要与 MTBF 分母 | Accepted | P1 | M7 | v1.0：分表、适配器归一签名、租约时长作 MTBF 分母（未实施） |
| [ADR-0057](./ADR-0057-device-retirement-semantics.md) | 设备退役语义 | Accepted | P2 | M7 | v1.1：已实施完成（#2962）；四列迁移、retire/unretire API 与陈旧度隐藏 |
| [ADR-0058](./ADR-0058-planned-batch-execution.md) | 规划—实施—复核分离的批次交付流程 | Accepted | P1 | M7 | v1.9：常态运行；含 D6 v1.9 FIFO 极窄机械复核闸门、D11 有界复核、D12 方案粒度、D13 双轨规划与 L4 验收 |
| [ADR-0059](./ADR-0059-contract-and-sop-writing-conventions.md) | 契约类文档与 SOP 的写作约定 | Accepted | P2 | M7 | v1.0：已落地（`writing-conventions.md` + `contract-sop-writing` skill） |
| [ADR-0060](./ADR-0060-plan-parameter-meaning-and-effective-values.md) | 计划参数的含义与生效值——分层投影与说明登记表 | Accepted | P1 | M7 | v1.2：B5 已验收闭环；同步 `project_preset` 与 `stp-l1-v2` 指纹输入 |
| [ADR-0061](./ADR-0061-device-return-contract.md) | 设备归还契约——结束路径后回到受控状态 | Accepted | P1 | M7 | v1.2：B6 已激活；`MAINTENANCE` 欠账租约、有界解除保护与 vbus 刷后检查时机 |
| [ADR-0062](./ADR-0062-device-log-dedup-before-upload.md) | 设备日志先汇总去重、再按问题上传代表证据 | Accepted | P1 | M7 | v2.2：B8 推进中；覆盖 MTK/UNISOC 离线扫描、NFS 可写门控与 Scan-Result-GT merge |
| [ADR-0063](./ADR-0063-vbus-cycle-flash-without-adb.md) | 无 ADB 设备的 USB 切电刷机（`trigger_mode=vbus_cycle`） | Accepted | P1 | M7 | v1.5：已验收生效；`vbus_slots` 归口 K-Lane，`verify_version` 允许按需关闭 |
| [ADR-0064](./ADR-0064-host-firmware-cache-and-transfer-pacing.md) | Agent host 固件本地缓存、全局传输限流与心跳 NFS 隔离 | Accepted | P1 | M7 | v1.0：B10（#4086）推进；`staging_manifest`、L1 缓存、Redis 传输许可与心跳隔离 |
| [ADR-0065](./ADR-0065-graceful-abort-critical-section-and-finishing-projection.md) | 统一「收尾中（`finishing`）」过渡态模型与临界区保护 | Accepted | P1 | M7 | v1.0：`ui_status="finishing"`、`FinishingGuard` 与 `flash_integrity` 欠账模型 |
| [ADR-0066](./ADR-0066-unified-network-supply-and-usb-net.md) | 统一网络供给模块（WiFi 与 USB 反向供网） | Accepted | P2 | M7 | v2.2：受控自动 root、结构化出口探针、控制面确认后清账闭环与归一化上游 DNS 默认契约 |
| [ADR-0067](./ADR-0067-project-log-profile-and-param-layering.md) | 项目级日志预设（`TestProject.log_profile`）与五层参数合并序 | Accepted | P1 | M7 | v1.1：B16 W1-U3 实施；通用 Plan 单归属自动派生 `log_profile` 与 `stp-l1-v3:` 指纹 |
| [ADR-0068](./ADR-0068-specialty-segment-evidence.md) | 开关机与 Aging DDR 的段级设备执行量与证据归属 | Accepted | P1 | M7 | v0.2：B14（#4263）推进；冻结 `(job_id, slot_key) → segment_id` 与段级证据 |
| [ADR-0069](./ADR-0069-flash-pipeline-lane-scheduling.md) | 刷机流水线通道调度与并发隔离契约（K-Lane） | Accepted | P2 | M7 | v1.0：主机级 K-Lane（首期 MTK `adb_reboot` 默认 `K=1`），统一收编 `vbus_slots` |
| [ADR-0070](./ADR-0070-plan-run-subplan-tree-and-log-rollup.md) | 通用父子 PlanRun 树、子计划终态日志收齐与根级聚合边界 | Accepted | P1 | M7 | v1.0：B15 推进；支持父子 PlanRun 树、叶节点 `manual_attach` 与根级日志聚合 |
| [ADR-0071](./ADR-0071-usb-net-host-prerequisites-on-hot-update.md) | 统一主机能力前置收敛与热更新集成契约 | Accepted | P1 | M7 | v1.1：主机待用设施与设备占用分离、非 `--force` `usbnet-teardown` 与禁用零残留回读 |
| [ADR-0072](./ADR-0072-specialty-registry-and-plan-contract.md) | 稳定性专项分类注册表与测试方案软契约校验 | Accepted | P1 | M7 | v1.0：B16 W1-U2 实施；`specialty_registry.py` 8 专项注册表与前置软校验 |
| [ADR-0073](./ADR-0073-v2-six-stage-workflow-and-execution-model.md) | V2 六阶段测试工作流骨架与执行模型 | Accepted | P0 | M8 | v1.1：原生六阶段、`builtin:*`/`script:*`、刷机双模式、`5A/5B/5C`、有界 `force`；V1 退役后移至切量后 |
| [ADR-0074](./ADR-0074-v2-control-plane-async-nats-jetstream.md) | V2 控制面纯异步单连接池与 NATS JetStream 一体化架构 | Accepted | P0 | M8 | v1.1：`PG + NATS JetStream`、单 `asyncpg` 池、KV 遥测与零 RPC 准入；Redis/SAQ/SocketIO 退役后移至切量后 |
| [ADR-0075](./ADR-0075-v2-go-agent-and-privilege-runtime.md) | V2 单二进制 Go Agent、Go 提权边界与 Protobuf 跨语言契约 | Accepted | P0 | M8 | v1.0：原生 ADB TCP 5037、外置脚本兼容、Pull 原子自更新与三阶真机验证 |
| [ADR-0076](./ADR-0076-v2-zero-mount-object-store-and-log-funnel.md) | V2 全网 Agent 零挂载、15.4 单节点对象存储与单轨实时日志漏斗 | Accepted | P0 | M8 | v1.1：15.4 单节点 S3 对象存储（首选 Apache-2.0 SeaweedFS `weed mini`，RustFS 备选；8.31 预演先行）、全网零挂载、PG 原生去重与同机本盘 B 段导出 |
| [ADR-0077](./ADR-0077-v2-root-tree-finalization-and-jira-delivery.md) | V2 根任务树三维结束投影与双平台统一 JIRA 交付引擎 | Accepted | P1 | M8 | v1.1：`root_plan_run_id` 三维投影、双平台按 Build 隔离导出；V2-S4 复用入口预演、旧 `flock` 切量后退役 |
| [ADR-0078](./ADR-0078-v2-frontend-openapi-ws-and-workbench.md) | V2 前端 OpenAPI 自动类型生成、原生 WS/SSE 增量推流与高频实时掌控面 | Accepted | P1 | M8 | v1.1：OpenAPI 自动生成类型、原生 WS/SSE、前端高频实时掌控面与零挂载双段交付（摒弃重型编排 UI、V1 切量后退役） |
| [ADR-0079](./ADR-0079-frontend-specialty-view-slots.md) | 前端专项结果展示架构——统一平台底座与契约化专项视图插槽 | Accepted | P1 | M8 | v1.1：统一壳子 + 按 `specialty_key` 装配 3 个标准插槽 + 4 类原语，对齐 V2 高频实时掌控面复用入口 |
| [ADR-0080](./ADR-0080-unisoc-bsl-vbus-flash-branch.md) | 展锐 BSL VBUS 切电刷机独立分支（`flash_firmware_unisoc_bsl_vbus` / `spd_dump_vbus`） | Accepted | P1 | M7 | v1.2：展锐 VBUS 刷机单立脚本/工具分支，保留 `adb reboot autoloader` 原链路；SIGTERM 断电隔离与 host 隔离标记；全速入口事件驱动根治 |

## 里程碑看板（由主表「目标里程碑」列派生）

> **维护约定（#2989）**：本表是主清单「目标里程碑」列的派生视图——主表标了 `M7` 的 ADR 必须出现在下行；新增 ADR 写主表时同步补本行。当前 **Proposed（未决）：无**；**ADR 内未裁子项：无**。

| 里程碑 | 目标日期 | 包含 ADR |
|---|---|---|
| M1 | 2026-03-15 | ADR-0008, ADR-0009 |
| M2 | 2026-04-15 | ADR-0011, ADR-0010（由 ADR-0020 取代）, ADR-0013, ADR-0014, ADR-0016, ADR-0018 |
| M3 | 2026-05-15 | ADR-0012, ADR-0019, ADR-0020, ADR-0021–0023 |
| M4 | 2026-06+ | ADR-0025（方案 C Sprint 1–4） |
| M5 | 2026-07 | ADR-0026（P0–P2） |
| M6 | 待定 | ADR-0027（控制面水平扩展） |
| M7 | 进行中 | **Superseded**：ADR-0039、ADR-0046、ADR-0053。<br>**Accepted**：ADR-0029（v2.7）、0030（v1.10）、0032（v1.3）、0033（v1.15）、0034（v1.15）、0036（v1.0）、0037（v0.9）、0038（v0.3）、0040（v1.2）、0042（v1.3）、0043（v1.1）、0044（v1.1）、0045（v1.0）、**ADR-0047**（v1.3）、0048（v1.1）、0049（v1.0）、0050（v1.0）、**0051**（v1.9）、**0052**（v1.1）、**0054**（v1.0）、0055（v1.0）、0056（v1.0）、0057（v1.1）、0058（v1.9）、0059（v1.0）、0060（v1.2）、**0061**（v1.2）、**0062**（v2.2）、**0063**（v1.5）、**0064**（v1.0）、**0065**（v1.0）、**0066**（v2.2）、**0067**（v1.1）、**0068**（v0.2）、**0069**（v1.0）、**0070**（v1.0）、**0071**（v1.1）、**0072**（v1.0）、**0080**（v1.2）。 |
| M8 | V2 进行中 | **Accepted**：ADR-0073（v1.1）、0074（v1.1）、0075（v1.0）、0076（v1.1）、0077（v1.1）、0078（v1.1）、0079（v1.1）。 |

## 维护约定

- 每次关键架构变化必须新增或更新 ADR，并在 PR 中引用。
- 若 ADR 被替代，旧 ADR 不删除，仅将状态改为 `Superseded` 并指向新 ADR。
- AI 生成方案或修改代码时，优先检索本目录并遵循 `Accepted` ADR。
- 索引表只保留当前状态、规范位版本号与一句话要点；历史修订过程写入 ADR 正文，不得在索引行堆砌多版本沿革。
- 里程碑看板与主表「目标里程碑」列必须同批更新（#2989）。
