# 稳定性测试业务重构评估（2026-12-12）

> 历史快照 · 基线 `85edc42d4` · [对应代码](https://github.com/DUElost/stability-test-platform/tree/85edc42d410b570caa03e385ef7d055045833058) · 产品目标与当前预演边界见[平台级 PRD §1.1](../prd/00-platform-overview.md)。
> 下文的优先顺序、验收样例和指标供开发时取舍。方案以已接受的 ADR 为准，进度以对应批次为准。

**测试负责人拿到一个 Build，能否在平台内说清楚这版测了什么、还差什么、哪些结果可以交付？**
STP 已经能组织大规模长跑。下一步最值得投入的地方，是减少工程师为了回答这个问题，还要逐台查日志、拼表、追补跑记录的工作。
如果某个版本有一百台设备进了任务，页面只告诉人一百台都结束了，工程师仍然不知道该补测哪几台。

## 1. 先用一场 Aging DDR 测试检验「好用」

[ADR-0079 §1](../adr/ADR-0079-frontend-specialty-view-slots.md) 记录了一个真实场景。一个 7 轮 Aging DDR 方案分 4 个跑次，覆盖 194 台去重设备。
复盘需要看本轮报告、执行期间的电量和异常原因。事后电量已恢复，当前快照无法解释测试中发生了什么。
这个问题横跨设备、运行、证据和结果页面，适合作为整个平台重构的第一条对照路径。

建议验收时请测试工程师从项目的 **Build × 专项矩阵** 出发，定位根任务及补跑，打开单机作业，逐项核实执行量和报告归属，再回到版本视角作出补测或交付决定。
以下均为构造样例，不能据此推算上述 194 台的结果。

| 工程师看到的事实 | 可以得出的结论 | 页面能帮他做的下一步 |
|---|---|---|
| 计划 7 轮，只有启动成功 | 执行量未知，缺会话内进展 | 查看最后一条证据和采集状态，决定等回报还是核查设备 |
| 同会话前 3 轮通过，第 4 轮已进入后失败 | 至少进入 4 轮，通过 3 轮，保留失败 | 查第 4 轮明细、异常时电量与供电记录，分别排查产品和环境，证据不足时保留待定 |
| 读到一份旧会话的 7/7 报告 | 旧报告不能证明本轮通过 | 对照会话和原件来源，标明错配，继续查找本轮报告 |
| 本轮进展充分，CSV 暂不可读 | 已证实的执行量仍成立，交付缺原件 | 先尝试恢复原件，避免仅因下载失败就重测整批 |
| 补跑覆盖了原目标，另有同一观测重传 | 原目标只算一次，原失败仍可追溯 | 回到版本矩阵看剩余缺口，保留两次执行各自的结论 |

落地可以串起[段级证据 #4263](https://github.com/DUElost/stability-test-platform/issues/4263)、
[报告收取与展示 #4467](https://github.com/DUElost/stability-test-platform/issues/4467)、
[运行期电量和供电 #4468](https://github.com/DUElost/stability-test-platform/issues/4468)与
[异常摘要 #4469](https://github.com/DUElost/stability-test-platform/issues/4469)。
[DDR 收取脚本](https://github.com/DUElost/stability-test-platform/blob/85edc42d410b570caa03e385ef7d055045833058/backend/agent/scripts/aging_ddr_finish/aging_ddr_finish.py#L128-L139)在找不到导出记录时会按时间查找最近的 CSV。
因此「文件下载成功」和「文件属于本次会话」值得分别验证。

第二个对照可以用 APK 开关机。复用根任务导航、设备归还和证据入口，换成核对设备启动代次变化。
Monkey 关心有效时长和崩溃证据，刷机关心前后版本与失败阶段。公共页面能复用多少，取决于这些专项是否还能清楚表达自己的结果。

## 2. 已有能力值得保留，几条边界需要显式呈现

| 已有依据 | 可以复用的部分 | 仍需回答的问题 |
|---|---|---|
| [B16 验收](https://github.com/DUElost/stability-test-platform/issues/4388#issuecomment-7647615740)、[B19 验收](https://github.com/DUElost/stability-test-platform/issues/4432#issuecomment-7647617167)、[矩阵测试](https://github.com/DUElost/stability-test-platform/blob/85edc42d410b570caa03e385ef7d055045833058/backend/tests/api/test_b16_w1_u4_matrix_and_device_runs.py) | 八类专项、项目归属、设备发起、根任务与子任务切换、单机历史 | 任务出现过的格子里，有多少设备达到测试目标？混合版本和缺版本能否单独追查？ |
| [B20 验收](https://github.com/DUElost/stability-test-platform/issues/4447#issuecomment-7647618648)、[B11 验收](https://github.com/DUElost/stability-test-platform/issues/4174#issuecomment-7273317921) | 项目矩阵与按根任务做 Jira 预检。B20 样例验证了覆盖不足时拦截，B11 有 MTK 正向导出记录 | [基线导出器](https://github.com/DUElost/stability-test-platform/blob/85edc42d410b570caa03e385ef7d055045833058/backend/services/jira_handoff_builder.py#L89-L97)限定 MTK。UNISOC 交付仍需独立样本。专项是否需要 Jira 也要区分。 |
| [B18 第一阶段验收](https://github.com/DUElost/stability-test-platform/issues/4406#issuecomment-7557785821) | 12 月 10 日记录了 487 台设备的历史误标清理和 8 台目标设备经核实恢复就绪 | 清理标记与确认设备可复用是两类结果。强停、失联后，上一轮执行体是否已退出？ |

建议保留现有[领域与导航设计](../design/2026-12-07-domain-and-frontend-ia-redesign.md)中的关联关系。工程师从版本查到单机，处理后还要能回到原来的版本和筛选条件。
[ADR-0048](../adr/ADR-0048-execution-status-semantics-v2.md)区分执行链与业务结论。
[V2 的根任务树设计](../adr/ADR-0077-v2-root-tree-finalization-and-jira-delivery.md)再分别展示执行、日志收敛和交付进度。
这些信息合在一起才能解释为什么作业结束了，设备还不可用，或者报告还不能交出去。

## 3. 已复现的计数偏差

[11 月评估 §4.1](./OUTSIDE_OBSERVER_ASSESSMENT_2026-11-11_c4a06a107_claude.md)和
[#3938](https://github.com/DUElost/stability-test-platform/issues/3938)提出了测试有效性问题。
这次在 B14 影子统计里复现了一个更具体的偏差。

### 3.1 六组输入与读数

按 [ADR-0068 D2–D4](../adr/ADR-0068-specialty-segment-evidence.md)，DDR 需要同会话的模块进展，APK 开关机需要启动代次变化或等价证据。
下列六组都没有这种证据，预期均为 `insufficient_evidence`，数量为 `null`。判为零次还需要覆盖整段的反证。

| 模拟 setup 输出 | Aging DDR（计划 7 轮） | APK 开关机 | 对照预期 |
|---|---|---|---|
| `success=false` | 证据不足，数量为空 | 证据不足，数量为空 | 2 项符合 |
| `success=true`，仅启动信息 | `proven_positive`，1 个模块 | `proven_positive`，1 次重启 | 2 项不符 |
| `success=true, skipped=true` | `proven_positive`，1 个模块 | `proven_positive`，1 次重启 | 2 项不符 |

**四组异常都带有 `missing_finish`，专项结论 `business_status` 仍为空。**
跳过是模拟脚本的返回值，区别于禁用步骤，未验证现场脚本会产生这一组合。实验只证明了影子统计可能多计，不能据此断言生产任务被判通过或设备实际执行零次。

### 3.2 复核路径

1. 分别读取 [DDR](https://github.com/DUElost/stability-test-platform/blob/85edc42d410b570caa03e385ef7d055045833058/backend/schemas/pipeline_templates/aging_ddr.json) 和 [APK 开关机](https://github.com/DUElost/stability-test-platform/blob/85edc42d410b570caa03e385ef7d055045833058/backend/schemas/pipeline_templates/powercycle.json)模板，沿用[隔离 PostgreSQL 测试](https://github.com/DUElost/stability-test-platform/blob/85edc42d410b570caa03e385ef7d055045833058/backend/tests/services/test_b14_u1_segment_evidence_pg.py)的作业与有效租约。每例新建 SQLite 和作业，只执行对应的 init setup。
2. 用输出 JSON 的子进程替代真实脚本。启动成功组的 DDR `metrics` 为 `{"session_id":"simulated","started_marker":true,"dst_marker":true,"module_pass_count":7}`，开关机为 `{"service_started":true,"current_count":0}`。不构造模块明细、设备启动代次变化或 finish。
3. 走 [PipelineEngine](https://github.com/DUElost/stability-test-platform/blob/85edc42d410b570caa03e385ef7d055045833058/backend/agent/pipeline_engine.py#L2515-L2535)、SQLite、[上传载荷转换](https://github.com/DUElost/stability-test-platform/blob/85edc42d410b570caa03e385ef7d055045833058/backend/agent/step_trace_uploader.py)、[租约校验与接收](https://github.com/DUElost/stability-test-platform/blob/85edc42d410b570caa03e385ef7d055045833058/backend/services/agent_step_status.py)，调用 [`build_plan_run_segment_evidence_shadow`](https://github.com/DUElost/stability-test-platform/blob/85edc42d410b570caa03e385ef7d055045833058/backend/services/segment_evidence.py#L455) 读回 `verdict`、`proven_count`、`business_status` 和 `reason_codes`。
4. 对照 `29d052eef` 初测与 `85edc42d4` 复测，独立断言均为 4 项失败、2 项通过。用的是一次性 PostgreSQL 16 容器，未经过 HTTP、真机或生产报表。独立实验未纳入常规测试套件。

[脚本解析](https://github.com/DUElost/stability-test-platform/blob/85edc42d410b570caa03e385ef7d055045833058/backend/agent/pipeline_engine.py#L2920-L2932)把启动指标放在 `metrics`，执行引擎从 `metadata` 取段级证据，确认时传入 `result.success`。
缺专项证据时，[动作确认](https://github.com/DUElost/stability-test-platform/blob/85edc42d410b570caa03e385ef7d055045833058/backend/agent/segment_evidence_runtime.py#L219-L247)把步骤标识填进 `action_unit_id`。
实测分别读到 `init:aging_ddr_setup` 和 `init:powercycle_setup`。
[共享判定函数](https://github.com/DUElost/stability-test-platform/blob/85edc42d410b570caa03e385ef7d055045833058/backend/agent/contracts/segment_evidence.py#L485-L564)将它们计入动作集合，[服务端重算](https://github.com/DUElost/stability-test-platform/blob/85edc42d410b570caa03e385ef7d055045833058/backend/services/segment_evidence.py#L136-L179)复用该判定，于是正下界变成了 1。

**建议先补回归再修计数。** 保留启动意图供恢复使用，只有专项证据才能增加动作量。对历史占位值按规则版本回放，保留旧判定和依据。
除表中六例外，加入真执行后失败、同一动作重复上报、旧会话 PASS、原件丢失等对照，防止改成所有样本都报未知。

## 4. 在 8.31 上怎样判断 V2 跑通了

[预演指南](../../deploy/staging-v2/README.md)和 [ADR-0076](../adr/ADR-0076-v2-zero-mount-object-store-and-log-funnel.md)区分了预演位置与目标拓扑。
本阶段 Go Agent、V2 控制面和未来由 15.4 承担的中心存储角色都在 8.31 预演。实验使用独立的预演库、凭据、存储和测试设备，交付也以隔离目录为终点。
不向生产派发，不改生产配置，不借用生产库或 15.4 现网共享目录。本文没有执行预演或生产切换。

### 4.1 从用户发起到拿到结果

下面是建议的对照实验。使用相同的方案、输入和故障条件，在隔离环境记录每个环节的结果。组件测试、模拟设备、真机和浏览器实测分别标注，未覆盖的环节保留为空缺。

| 场景 | 在预演中观察什么 | 为什么优先看它 |
|---|---|---|
| 常规页面发起任务，同时让扫描积压 | 记录排队、就绪核验、租约、派发、Agent 确认分别耗时，检查是否漏发或重复执行 | [#4397 诊断](https://github.com/DUElost/stability-test-platform/issues/4397#issuecomment-7477586773)曾发现扫描长轮询占满 10 个 SAQ 并发槽。对比[现有入口](https://github.com/DUElost/stability-test-platform/blob/85edc42d410b570caa03e385ef7d055045833058/backend/services/admission_pump.py#L968-L987)与 [V2 路径](https://github.com/DUElost/stability-test-platform/blob/85edc42d410b570caa03e385ef7d055045833058/backend/services/admission_v2.py#L1348-L1451)时，先确认本次实际经过哪条路径。 |
| 运行中断线，恢复后重复投递或刷新页面 | 核对旧作业、租约和设备侧进展，检查重连后详情、列表、重新读取的结果能否对上 | [事件分发](https://github.com/DUElost/stability-test-platform/blob/85edc42d410b570caa03e385ef7d055045833058/backend/realtime/event_hub.py#L427-L437)和[页面订阅](https://github.com/DUElost/stability-test-platform/blob/85edc42d410b570caa03e385ef7d055045833058/frontend/src/layouts/AppShell.tsx#L43-L48)要沿同一条业务事件验证。服务能连上时，页面仍可能没有收到变化。 |
| 正常停止、紧急中止、主机失联 | 对照设备侧执行体、解除结果、租约和归还状态。失联时保留待核验原因，恢复后再确认可复用 | [#4420](https://github.com/DUElost/stability-test-platform/issues/4420)曾记录强停后 Monkey 残留。[旧引擎](https://github.com/DUElost/stability-test-platform/blob/85edc42d410b570caa03e385ef7d055045833058/backend/agent/pipeline_engine.py#L3302-L3324)存在跳过收尾的路径。判断依据见[设备归还契约](../adr/ADR-0061-device-return-contract.md)。 |
| 日志溢出、报告缺失、代表文件不可读 | 对照同一组事件的身份、遗漏、重复和代表证据归属，打开导出文件核验。再比较字节数和耗时 | [#4418](https://github.com/DUElost/stability-test-platform/issues/4418)记录 Run 2072 落盘 473 GB，旧扫描遗漏 367 个溢出事件，影子轮召回了这些事件。旧合并结果的 33 条代表路径中有 15 条无法访问。该差异限于此样本。 |

复测时可以记录一行结果，如「版本与方案 / 输入设备与故障 / 实际经过的组件 / 工程师看到的结论 / 设备与原件佐证 / 仍需人工的步骤」。
对能解释故障、可以恢复且结论一致的样本，再比较资源和耗时。预演结果供后续决策使用。
[Go Agent 三阶真机验证](../adr/ADR-0075-v2-go-agent-and-privilege-runtime.md)中的生产金丝雀属于后续阶段，单机预演不会自动授权灰度。

### 4.2 性能数字的适用范围

- [50 并发测试](https://github.com/DUElost/stability-test-platform/blob/85edc42d410b570caa03e385ef7d055045833058/backend/tests/test_admission_v2.py#L817-L888)的 p99 < 150 ms 是两台主机的 KV 就绪评估目标。数据库写入、租约和实际派发不在该计时内。
- [150 主机 × 25 设备的遥测测试](https://github.com/DUElost/stability-test-platform/blob/85edc42d410b570caa03e385ef7d055045833058/backend/tests/test_telemetry_kv_v2.py#L147-L216)用模拟消息总线。3,000 次心跳触发 150 次会话打开，95% 的降幅对应这个计数，不能换算为生产数据库写入 QPS。
- [B17 验收](https://github.com/DUElost/stability-test-platform/issues/4392#issuecomment-7648833455)记录了 50 台主机完整响应为 113,196 字节，超过 102,400 字节目标。精简测试数据漏掉了这个问题。预演可用脱敏构造的完整字段分布，叠加心跳、扫描和终态回报，再比较连接等待、超时与用户可见的延迟。

## 5. 独立开发的取舍

2026-11-12 19:00 至 2026-12-12 19:00（北京时间，左闭右开）的 GitHub 快照覆盖至 [`25ac81763`](https://github.com/DUElost/stability-test-platform/commit/25ac817639902d381587fe068de659b76b4319b6)。
以下数字用于判断维护负担，不代表当前待办或生产故障率。链接指向可复查的查询，Issue 重开和重新执行 CI 会改变读数。

- [合入 main 的 PR](https://github.com/DUElost/stability-test-platform/pulls?q=is%3Apr%20is%3Amerged%20base%3Amain%20merged%3A2026-11-12T11%3A00%3A00Z..2026-12-12T10%3A59%3A59Z) 共 342 个，含机器人 51 个。[新建 Issue](https://github.com/DUElost/stability-test-platform/issues?q=is%3Aissue%20created%3A2026-11-12T11%3A00%3A00Z..2026-12-12T10%3A59%3A59Z) 166 条，[关闭](https://github.com/DUElost/stability-test-platform/issues?q=is%3Aissue%20is%3Aclosed%20closed%3A2026-11-12T11%3A00%3A00Z..2026-12-12T10%3A59%3A59Z) 106 条。297 条开放 Issue 中有 184 条至少 30 天未更新，含批次、需求和子任务，不能当作缺陷数。
- 窗口末两周，非机器人 PR 的改动文件数中位数从 6 增到 13，创建至合入的中位时间从 55 分钟增到 659 分钟，包含 Draft、排队与等待验收。仅凭这组数无法定位瓶颈。评估变更量时还要单列生成物，比如 [#4463](https://github.com/DUElost/stability-test-platform/pull/4463/files) 新增 68,001 行，其中 66,714 行来自生成类型与 OpenAPI JSON。
- [主干全量 CI 样本](https://github.com/DUElost/stability-test-platform/actions/workflows/ci.yml?query=event%3Aworkflow_dispatch)共 31 次，18 次首遍通过、2 次重跑后通过、11 次最终失败，涉及 9 个不同的失败提交。判断当前质量时需要再看对应提交和失败步骤。

**建议按能独立验收的一段用户旅程安排工作。** 先把计量反例和设备归还风险带入验收，再从版本矩阵走完 DDR 单机判断与补测，最后用另一专项检验复用。
8.31 的技术预演可以沿这些样例推进。为减少同一位 Owner 反复拼接上下文的成本，可以把相关 PR 的业务证据放回同一个批次，保留独立复核。
有些改进，如显示证据不足的原因、保留列表筛选、解释报告缺失，可以独立验证，不必等所有 V2 组件就绪。

## 6. 如何判断比以前好用

下列是候选指标。本次未采集生产基线，也未设置考核阈值。按 Build 和专项分别比较相近规模的样本，记录分子、分母及未知项，先从少量任务人工核对。

| 候选指标 | 建议口径 | 容易掩盖的情况 |
|---|---|---|
| 有效覆盖率 | 有证据达到计划执行量的设备专项段数 / 有明确执行目标的计划段数。补跑按原目标去重 | 单列未知、目标未定义、无法枚举和业务失败。执行量达标仍可能测出产品缺陷 |
| 设备归还时长 | 从单机作业终态到确认可复用，记录已归还设备的 P95 | 同时列出尚未归还数量及最长等待，避免只观察已完成样本 |
| 交付完整率 | 可读且归属正确的代表证据数 / 应交付的代表证据数 | 无需交付标为不适用，另列无法确定应交付清单的任务 |
| 人工介入率 | 为得出结论而查库、登录主机或手工搬文件的根任务数 / 核查的根任务数 | 将正常的工程师复核与因平台信息不足而被迫排查分开 |

开发时可以在需求或验收记录里补全一句话供复核者对照。

> 过去，〔角色〕需要〔手工操作〕才能判断〔业务问题〕。改动后，在〔入口〕能看到〔证据〕，据此决定〔下一步〕。当〔关键证据〕缺失或冲突时，页面显示〔原因〕，仍可从〔位置〕继续核查。
