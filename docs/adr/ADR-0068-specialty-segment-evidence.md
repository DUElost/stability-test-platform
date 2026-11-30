# ADR-0068：专项测试段的设备执行量与证据归属

- 状态：**Proposed** v0.1，待独立复核与 Owner 裁决
- 优先级：P1
- 目标里程碑：M7
- 日期：2026-11-30
- 决策者：Owner（待裁决）
- 归属域：n/a（本提案定义跑次内的专项执行量，现行 `run-terminal-semantics` 管执行链终态，`terminal-fact-layer` 管长期事实）
- 批次：[B14 #4263](https://github.com/DUElost/stability-test-platform/issues/4263)，需求 [#3938](https://github.com/DUElost/stability-test-platform/issues/3938)
- 证据基线：`af3fe43df`。首期为开关机与 Aging DDR，交付至 PlanRun 详情和导出。

## 1. 背景与现有数据通路

Job 终态描述执行链。设备业务结论与能证明的动作量属于两个不同维度。设备真正进入第 4 轮 DDR 后失败，仍贡献已执行轮次；一份旧 PASS 报告无法说明本段执行了几轮。

| 来源 | 当前能证明什么 | 边界 |
|---|---|---|
| [Agent 生成 MQ trace](../../backend/agent/pipeline_engine.py) → [本地缓存](../../backend/agent/registry/local_db.py) → [上传](../../backend/agent/step_trace_uploader.py) → [HTTP 接收](../../backend/services/agent_step_status.py) → [StepTrace](../../backend/models/job.py) | 同一逻辑 trace 以 `trace_event_id` 重传；数据库有唯一约束。MQ 键含 Job、fencing token、stage、step、事件类型、retry、patrol cycle。接收方校验有效租约。 | STARTED、COMPLETED、续租接管后的事件可能是不同键。单个 trace 的键不能关联同一段的 setup、巡检与 finish。旧租约迟到上报还可能被拒。 |
| [开关机 finish](../../backend/agent/scripts/powercycle_finish/powercycle_finish.py) 和[解析器](../../backend/agent/scripts/powercycle_finish/_lib.py) | 读取 STP 或 R30 的结果文件，记录轮次、失败数、结果与明细。 | STP 的 cycle 行可以是开始指令。finish 的 `run_id` 用收取时间和设备标识生成。文件存在和单个计数均无法证明设备在本段重启。R30 的动作证据须独立校准。 |
| [DDR setup](../../backend/agent/scripts/aging_ddr_setup/aging_ddr_setup.py) → [finish 及明细](../../backend/agent/scripts/aging_ddr_finish/aging_ddr_finish.py) | setup 生成会话 UUID；明细保有 pipeline 与 DDR 两份会话。 | finish 摘要优先取 pipeline 的 session_id，再回退 DDR 的 ID，单看摘要会遮住分歧。当前轮号、已进入轮数、已通过轮数分别有不同含义。 |
| [用例摄入](../../backend/services/case_result_ingest.py) 与[模型](../../backend/models/case_result.py) | 按 Job 从最近带 detail_uri 的 trace 取 JSON，消费 testpoints；键为 (job_id, case_name)。 | 开关机 entries 和 DDR 会话明细不具备这套 testpoints 契约；同一 Job 多个 finish 也不能靠最新 URI 区分。 |
| [导出](../../backend/services/plan_run_export.py) 与[保留任务](../../backend/scheduler/cron_scheduler.py) | 摘要覆盖全量 Job，设备明细有上限；运行行按站点 PlanRun 保留策略清理。 | 源 trace 与明细文件的寿命可能不同。本批解决在保留期内查看跑次的需求。 |

## 2. 决策（提请裁决）

**D1　段边界与身份。** 一个测试段表示一个设备 Job 中一次有意启动的专项，包含与之关联的 setup、巡检和 finish。控制面必须从冻结编排为可识别的专项段登记预期位置。Agent 必须在首次可能产生专项动作之前持久化本次段实例的标识。Agent 必须在同一段重试、恢复或重传期间复用段标识。Agent 必须为同一 Job 中有意开始的下一段分配新的标识。控制面必须用 Job 所属设备和冻结的专项位置核验段关联。Agent 必须在支持段协议的事件键输入中加入段实例标识，以免两个真实段在现行唯一约束处合并。Agent 必须在重传时沿用已持久化的事件键。

建议的最小协议为在既有 trace metadata 中携带段实例标识与冻结位置，并在 Agent checkpoint 和本地持久上报记录中保存映射。一个 Job 可以含多个 setup/finish 对。同族配对或恢复有歧义时，控制面必须显示无法归属。Agent 在动作是否已发生无法确认时，不得仅为补齐结果而再次启动设备测试。旧 Agent 或无 setup 证据的预期段，控制面必须保留为证据不足；对无法枚举段数的旧编排，控制面必须另列未覆盖的 Job 数。

段启动的最小回执由段实例标识、所属 Job、冻结的专项位置、重试时复用的事件键，以及设备侧会话或基线引用构成。控制面必须按预期段与已绑定段做对账，分别列出已识别的未知段和无法枚举的历史 Job。Agent 必须在恢复时核验持久化段标识与设备侧会话的连续性。设备已启动但 checkpoint 缺失或恢复时会话不符时，控制面必须保留冲突并停止累计该段。首次执行在 setup 之前失败时，控制面必须使用冻结编排中的预期段保留未知，避免重复计入一个尚未绑定实例的位置。

**D2　判定与计量。** 控制面必须为每段分别记录执行链终态、专项业务结论与设备动作证据判定。证据判定分为已证实发生、已证实零次、证据不足。控制面必须将发生量表示为可证明的下界，并保留计量单位、计划量（如有）、判定理由、证据引用和规则版本。控制面必须以覆盖整段的设备侧反证支持零次。控制面必须用空值表示未知量。有同段互斥证据时，控制面必须保留冲突来源并将该判定标记为证据不足。

**D3　专项证据。** 开关机适配器必须在段窗口内以设备启动代次变化或等价的设备侧证明确认重启，并核对设备身份、专项动作记录及其他重启来源。巡检时钟中断、时钟跳变或存在竞争重启来源而无法消歧时，适配器必须只输出能证明的下界。开关机适配器不得从开始指令、服务存活或旧文件单个计数推断一次重启。Aging DDR 适配器必须将 setup 会话与所用明细的会话逐一核验。适配器必须用本会话的执行进度或明细互证已进入的 DDR 模块轮次。适配器不得把配置的总轮数、通过轮数或当前指针直接当作实际执行量。独立报告缺少会话标识时，适配器必须提供同段绑定证据才能使用其记录。缺 CSV 时控制面可以使用仍然充分的会话和设备进展证据。

**D4　读取与保留。** 控制面必须以可重算的段级投影统一供给 API、详情和导出。控制面必须以去重后的证据集更新投影，保留重传幂等性及迟到证据修正未知的能力。控制面必须在有效租约校验或可信的已接收证据范围内接纳证据。控制面不得为接纳过期 token 修改既有接收边界。读侧必须在明细分页之前按全量段统计。读侧必须按专项和单位分组汇总。控制面必须在跑次保留期内保存最小判定依据及引用，标明原件可读状态；只有外链且原件已失、缺少可复核依据时必须投影为证据不足。长期 MTBF 分母继续遵循 ADR-0056 D4。

## 3. U0 样本回放

[回放记录与复核步骤](../notes/architecture/2026-11-30-b14-segment-evidence-replay.md)。运行级明细提供了历史现场正反例；同 Job 两段和错配 DDR 会话为离线人为构造的反例。两类证据仅用于设计验证。

## 4. 备选方案与权衡

| 方案 | 优点 | 代价或缺口 |
|---|---|---|
| 直接调整 COMPLETED 或专项 PASS | 改动入口少 | 一次真实执行触发的故障会和零执行混淆，改变 ADR-0048 聚合和调度语义。 |
| 就地取最后一次 finish、按时间或 trace ID 拼接 | 旧 Agent 即可展示 | 同 Job 多段、重试、异步收尾或旧文件可串段，且未启动设备会从统计中消失。 |
| **建议采用 D1–D4**，复用 trace 通道，补持久段身份，服务端统一判定 | 可重放、兼容滚动升级；双专项共享归属逻辑 | 新旧 Agent 并存时未知占比会增加。开关机需补段内设备证据，不能由模板版本或已完成 Job 数推算覆盖率。 |

## 5. 迁移、退出与 Owner 裁决项

1. Owner 裁决 D1 的段身份及冻结位置映射、D2–D3 的下界和证据适用条件、D4 的跑次内保留边界。规划者据此在 #4263 固定 U1–U4 的实施范围、复核和单元反例。
2. U1 先建立兼容旧载荷的读取/接收与影子投影。U2、U3 再接入两族设备证据。脚本变化以 ADR-0051 新版本表达，已有 Plan 继续按原 pin 执行。
3. U4 在两族各一个新跑次完成逐段对账后启用详情及导出。核对总段数、未知数、未覆盖 Job 数、数量和单位，以及重复送达、进程恢复、冲突和证据过期反例。
4. **判据不符**：发现跨段误配、重传增量或未知被计零，暂停展示并退回产生该差异的单元，保留原运行结果用于对账。**安全停止**：涉及追写历史终态、修改 MTBF 分母或放宽过期租约准入，提交 Owner 裁决。回退界面后可以继续复核已采集证据。

相关决策：[执行链语义 ADR-0048](./ADR-0048-execution-status-semantics-v2.md) · [长期事实 ADR-0056](./ADR-0056-terminal-fact-layer.md) · [批次交付 ADR-0058](./ADR-0058-planned-batch-execution.md)。
