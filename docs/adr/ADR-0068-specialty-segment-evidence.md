# ADR-0068：专项测试段的设备执行量与证据归属

- 状态：**Accepted** v0.2（2026-12-02 经 PR #4275 第二轮独立复核通过（`c2826853e`）并由 Owner 同日裁决接受 D1–D4；关联 [#4263](https://github.com/DUElost/stability-test-platform/issues/4263) v0.2 裁决范围：首期覆盖开关机 APK STP/R30 与 Aging DDR，宿主 ADB（`powercycle_adb_*`）标为未覆盖，D4 逻辑容量界限与证据损失语义见 [#4263 §5](https://github.com/DUElost/stability-test-platform/issues/4263)）
- 优先级：P1
- 目标里程碑：M7
- 日期：2026-11-30 起草，2026-12-01 首轮返修
- 决策者：Owner（2026-12-02 裁决接受）
- 归属域：n/a（本提案定义跑次内的专项执行量，现行 `run-terminal-semantics` 管执行链终态，`terminal-fact-layer` 管长期事实）
- 批次：[B14 #4263](https://github.com/DUElost/stability-test-platform/issues/4263)（v0.2，U1 已派单 [#4310](https://github.com/DUElost/stability-test-platform/issues/4310)），需求 [#3938](https://github.com/DUElost/stability-test-platform/issues/3938)
- 裁决记录：[#4263 issuecomment-7332820480](https://github.com/DUElost/stability-test-platform/issues/4263#issuecomment-7332820480)、[PR #4275 issuecomment-7332825220](https://github.com/DUElost/stability-test-platform/pull/4275#issuecomment-7332825220)
- 证据基线：`af3fe43df`。首期为开关机 APK（STP/R30）与 Aging DDR，交付至 PlanRun 详情和导出；宿主 ADB 暂记未覆盖。

## 1. 背景与现有数据通路

Job 终态描述执行链。设备业务结论与能证明的动作量属于两个不同维度。设备真正进入第 4 轮 DDR 后失败，仍贡献已执行轮次；一份旧 PASS 报告无法说明本段执行了几轮。

| 来源 | 当前能证明什么 | 边界 |
|---|---|---|
| [Agent 生成 MQ trace](../../backend/agent/pipeline_engine.py) → [本地缓存](../../backend/agent/registry/local_db.py) → [上传](../../backend/agent/step_trace_uploader.py) → [HTTP 接收](../../backend/services/agent_step_status.py) → [StepTrace](../../backend/models/job.py) | 同一逻辑 trace 以 `trace_event_id` 重传；数据库有唯一约束。MQ 键含 Job、fencing token、stage、step、事件类型、retry、patrol cycle。接收方校验有效租约。 | STARTED、COMPLETED、续租接管后的事件可能是不同键。单个 trace 的键不能关联同一段的 setup、巡检与 finish。旧租约迟到上报还可能被拒。 |
| [开关机 finish](../../backend/agent/scripts/powercycle_finish/powercycle_finish.py) 和[解析器](../../backend/agent/scripts/powercycle_finish/_lib.py) | 读取 STP 或 R30 的结果文件，记录轮次、失败数、结果与明细。 | STP 的 cycle 行可以是开始指令。finish 的 `run_id` 用收取时间和设备标识生成。文件存在和单个计数均无法证明设备在本段重启。R30 的动作证据须独立校准。 |
| [DDR setup](../../backend/agent/scripts/aging_ddr_setup/aging_ddr_setup.py) → [finish 及明细](../../backend/agent/scripts/aging_ddr_finish/aging_ddr_finish.py) | setup 生成会话 UUID；明细保有 pipeline 与 DDR 两份会话。 | finish 摘要优先取 pipeline 的 session_id，再回退 DDR 的 ID，单看摘要会遮住分歧。当前轮号、已进入轮数、已通过轮数分别有不同含义。 |
| [用例摄入](../../backend/services/case_result_ingest.py) 与[模型](../../backend/models/case_result.py) | 按 Job 从最近带 detail_uri 的 trace 取 JSON，消费 testpoints；键为 (job_id, case_name)。 | 开关机 entries 和 DDR 会话明细不具备这套 testpoints 契约；同一 Job 多个 finish 也不能靠最新 URI 区分。 |
| [导出](../../backend/services/plan_run_export.py) 与[保留任务](../../backend/scheduler/cron_scheduler.py) | 摘要覆盖全量 Job，设备明细有上限；运行行按站点 PlanRun 保留策略清理。 | 源 trace 与明细文件的寿命可能不同。本批解决在保留期内查看跑次的需求。 |

### 1.1 两族字段与来源

下表的 stdout 指脚本的结构化结果。Agent 在保留该事件时将其作为 `StepTrace.output` 上报，输出可能被截断。脚本 `metrics` 也进入 Agent 步骤共享上下文。进度戳、宿主侧状态和设备端文件各有独立寿命，见 D4。

| 专项与步骤 | 字段及生产位置 | 承载或持久化位置 | 可证明的事实与归属限制 |
|---|---|---|---|
| 开关机 STP / R30 · setup | `metrics.apk_flavor`、`test_times`、`current_count`、`service_started`、`reboot_method`。[setup `_run`](../../backend/agent/scripts/powercycle_setup/powercycle_setup.py) 分支调用 STP `set_prefs` 或 R30 `prepare_r30_state`。[设备初始化](../../backend/agent/scripts/powercycle_setup/_lib.py) | stdout → init trace。STP prefs，R30 私有 prefs 与活动结果文件 | 记录 APK 路径、目标轮数、启动探测、起始计数。R30 含已有计数恢复分支。服务启动与 REBOOT 权限不能证明本段重启。 |
| 开关机 STP / R30 · check | `progress.cycles_done`、`expected_cycles`、`result_bytes`、`device_online`、`service_alive`，分支含 `run_finished`、`offline_elapsed_seconds`、`last_collected_run_id`、`collect_error`。[check](../../backend/agent/scripts/powercycle_check/powercycle_check.py) 读取设备结果、prefs 和服务探测 | stdout / 进度戳；宿主临时 JSON 以 `job_id` 校验，记录 `seq`、离线和采集状态；成功巡检默认无 trace | 可见计数进展、完成标记或探测失败。离线分支也可能报告 0，无法作为零重启证据。该路径无内核 boot 代次，宿主状态没有段身份。 |
| 开关机 STP · finish | `metrics.run_id`、`cycles_done`、`expected_cycles`、`reboot_failures`、`final_status`、`result_bytes`；`entries` 按 `cycle/total`、`reboot_failed/message`、`finished/result`、`stopped` 记录。[finish](../../backend/agent/scripts/powercycle_finish/powercycle_finish.py) 与 [STP 解析器](../../backend/agent/scripts/powercycle_finish/_lib.py) | stdout `detail_uri` → 中心存储 `power-cycle/{project}/results/{run_id}.json`，存 `run_id, metrics, entries` | `cycle N/M start` 能证明文本中有启动指令。它单独不能证明重启。文件名由收取时间和设备生成，需独立证明结果流属于本段。 |
| 开关机 R30 · finish | 同一组 `metrics`；R30 `entries` 有 `cycle/result`、`screen_on`、`screen_off`、`finished/result`。[R30 解析器 `parse_r30_powercycle_result`](../../backend/agent/scripts/powercycle_finish/_lib.py) 读取 `The N time implement result-PASS/FAIL` 等行 | 同 STP JSON 结构与路径 | 证明 APK 结果流记下某轮结果及屏幕检查失败。文本行没有内核 boot 代次。轮次上界、旧记录边界与真实重启关系需独立校准。 |
| 开关机 STP / R30 · disarm | `disarm_result`、`readback`、`readback_summary`、`mode`、`evidence.running`、`auto_resume`、`stop_steps`、`boot_completed`。[disarm `_run`](../../backend/agent/scripts/powercycle_disarm/powercycle_disarm.py) | stdout → 步骤 trace 及解除结果链路 | 停止动作、服务和续跑足迹回读。只能描述探测时点，不能回证本段执行量或整段零动作。 |
| 开关机 host ADB · setup | `metrics.driver=host_adb`、`test_times`、`initial_boot_id`；状态含 `job_id`、`last_boot_id`、`phase`、`entries`。[ADB setup `_run`](../../backend/agent/scripts/powercycle_adb_setup/powercycle_adb_setup.py) 读内核 `/proc/sys/kernel/random/boot_id` | stdout → init trace；[宿主临时文件](../../backend/agent/scripts/powercycle_adb_setup/_lib.py) `powercycle_adb_{serial}.json` | 同设备下一次观测可与初始 boot 代次对照。建立基线本身没有确认重启。 |
| 开关机 host ADB · patrol | `progress.phase`、`current_cycle`、`cycles_done`、`expected_cycles`、`reboot_failures`、`device_online`、`observed`；成功 `entries` 含 `cycle, status, reboot_sent_at, boot_completed_at, boot_duration_s, boot_id, unlock_applied`。[ADB patrol](../../backend/agent/scripts/powercycle_adb_patrol/powercycle_adb_patrol.py) 在系统就绪后比较 boot ID | 更新宿主状态与 `last_boot_id`，stdout / 进度戳；成功巡检默认无 trace，逐轮 ID 保存在状态 `entries` | 内核 ID 变化证明观测间发生启动代次转换。下发 reboot、离线或超时本身不能证明成功。即使有代次转换也需关联命令与设备、排除竞争来源。就绪之前的重启可能未记入。 |
| 开关机 host ADB · finish | `metrics.driver`、`run_id`、`cycles_done`、`expected_cycles`、`reboot_failures`、`final_status`、`avg_boot_duration_s`、`max_boot_duration_s`、`device_online_on_finish`、可选 `failure_reason`；stdout 另含 `result_bytes`。[ADB finish `_run`](../../backend/agent/scripts/powercycle_adb_finish/powercycle_adb_finish.py) | stdout `detail_uri` → `power-cycle/{project}/results/powercycle_adb_{时间}_{设备}.json`，包含 `driver, metrics, entries` | 汇总宿主状态的逐轮观测。可用 Job 校验状态文件，缺独立段键。同设备同 Job 的另一个段可能覆盖临时状态。无 APK 自启服务，也无对应 disarm 脚本。 |
| Aging DDR · setup | `metrics.session_id`、`module_pass_count`、`enabled_items`、`started_marker`、`dst_marker`、`dropped_adb`、`status`。[setup `_run`](../../backend/agent/scripts/aging_ddr_setup/aging_ddr_setup.py) 在清理历史 DataStore 后写 UUID、`active`、`started_at_ms`、`stage_status`，再触发专项 | stdout → init trace；设备端 `aging_pipeline_session.preferences_pb` 与 `ddr_test_params.preferences_pb` | 可提供会话绑定、计划量与启动观察。setup 完成或配置轮数不能证明已执行模块。重跑清理会覆盖本次会话现场。 |
| Aging DDR · check | `progress.session_id`、`pipeline_active`、`pipeline_status`、`stage_status`、`ddr_running`、`current_module_pass`、`module_pass_count`、`current_item_index`、`current_reboot_count`、`report_result`、`last_error` 等。[check `_build_progress_snapshot`](../../backend/agent/scripts/aging_ddr_check/aging_ddr_check.py) 读 pipeline / DDR session / report | stdout / 进度戳；宿主 `aging_ddr_check_{serial}.json` 以 `job_id` 校验，存活性与进展签名用于巡检；成功巡检默认无 trace | 有归属的子项进展可互证已进入轮次。摘要 `session_id` 取 pipeline 优先再回退 DDR，会隐藏分歧。轮次指针或服务状态不能单独证明模块已执行。 |
| Aging DDR · finish | `metrics.run_id`、`session_id`、`final_status`、`pipeline_status`、`stage_status`、`report_result`、`last_error`、`current_module_pass`、`module_pass_count`、`current_reboot_count`、`ddr_test_flag`、`csv_filename`、`csv_bytes`。[finish `_collect_once` / `_run`](../../backend/agent/scripts/aging_ddr_finish/aging_ddr_finish.py) 读 DataStore、`/cache/ddr_test_flag` 及导出目录 | stdout `detail_uri` → `aging-ddr/{project}/results/{run_id}.json`，含 `pipeline_session`、`ddr_session`、`ddr_params`、`report_records`、`remote_csv`；有成功拉取才可另写 `csv_uri`，无中心存储目录配置时仅有摘要 | 两份明细会话必须与 setup 对上。报告正文和 CSV 路径仍须独立验证归属。没有 `EXPORT:` 时 `ls -1t` 可选中旧 CSV，归档名改为本次收取名也不能绑定会话。 |
| Aging DDR · disarm | `disarm_result`、`readback`、`readback_summary`、`mode`、`evidence`，含 `stop_steps.stop_service_rc`、`force_stop_rc`、`pipe_rewritten`、`ddr_rewritten`。[disarm `_stop_and_clear` / `_run`](../../backend/agent/scripts/aging_ddr_disarm/aging_ddr_disarm.py) | stdout → 步骤 trace 及解除结果链路；回写设备 DataStore 的 active / running 状态 | 证明解除过程与回读状态。解除可改变会话状态，不能用退出后的停止状态回推历史执行量。 |

[脚本标签](../../backend/services/script_tags.py) 已将三个 `powercycle_adb_*` 归入 `power-cycle`。建议首期动作量验收先覆盖 APK STP、R30 和 Aging DDR，ADB 路径先登记为未覆盖。ADB 有比 APK 文本计数更直接的启动代次证据，但仍需验证同 Job 多段状态隔离、重启在途恢复、boot ID 已换而系统未就绪、竞争重启及 finish 缺失时的证据保全。Owner 可以裁决同批纳入，届时 #4263 须明确上述反例与负责单元。

## 2. 决策（提请裁决）

**D1　段边界、写入及恢复。** 一个测试段表示一个设备 Job 在一个冻结专项槽位中的一次有意启动。控制面必须为可识别的 setup、巡检和 finish 配对冻结 `slot_key`，建议直接取 setup 的 `step_key`。同一 Plan 的 `step_key` 有 [唯一约束](../../backend/models/plan.py)。同一 Job 的两个真实段使用不同静态槽位；同一槽位恢复重入继续原段。两段共用设备状态或结果文件时，适配器必须证明各自的观测边界。文件被后段覆盖且缺少早段绑定证据时，早段必须保留为未知。首期提案每槽位一个逻辑实例，实际启动之前也可以枚举为预期段。无法唯一配对时，控制面必须标明归属不明。以后若允许同一槽位有意重复启动，须另行冻结可枚举的实例序号。

| 概念 | 候选契约 |
|---|---|
| 段身份 | 控制面在冻结派发数据中为 `(job_id, slot_key)` 分配稳定的 `segment_id`，恢复载荷从同一份冻结数据读取。控制面从 Job 解析 `plan_run_id` 和设备身份。Agent 在独立持久记录中保存实例映射、动作准备状态和可验证的设备基线。 |
| 事件去重 | `trace_event_id` 由 `job_id, segment_id, stage, step_id, event_type, observation_seq` 的无歧义编码派生。`observation_seq` 为该段内持久分配的观测序号。Agent 必须在首次发送前原子保存事件及序号。接管后的新观测必须从可验证的序号水位继续分配，水位无法确认时必须先对账或登记缺口。重传必须使用原键和原观测内容。真正的新观测分配新序号，跨 token 恢复同一观测时复用。重复键且内容一致时，接收方必须幂等确认。Agent 和控制面在发现同键异内容时必须保留冲突和两方来源。租约、发送时间等传输字段不参与观测内容比较。 |
| 租约准入 | 当前有效租约及 `fencing_token` 决定发送是否被准入。接收方必须独立校验 Job、设备、冻结槽位及发送者，不能通过相同事件键绕过准入。控制面保留原始接收来源与观测发生时的租约代次；恢复者以新租约重新观察取得的新证据使用新事件键。 |

写入事件的最小字段为以下各组。字段名暂作逻辑契约，落表或端点仍待裁决。

- 事件封套包含 `schema_version, job_id, slot_key, segment_id, trace_event_id, observation_seq, stage, step_id, event_type, observed_at`。发送携带 `fencing_token`。接收方记录 `received_at` 和准入来源。设备时间可附作现场信息，不能用于确定段身份、去重或决定冲突优先级。
- 事实字段包含 `evidence_kind`（段预备、动作意图、动作确认、巡检观测、专项结论或归属冲突）、`source_ref`（生产位置、脚本版本、原件类型、URI 或内部引用、可核对的内容摘要或定位）及 `evidence`。有动作证据时，`evidence` 至少包含可复核的专项会话或设备基线、动作单元标识及观测值。开关机用设备启动代次或等价基线，DDR 用已校验的会话和模块轮次及进展。缺值写 `null` 并附原因。预备、意图和存活事件不产生动作量。
- 归并时，控制面必须将同段内同一个设备启动转换或同一个 DDR 会话的模块轮次只计一次，事件键不同也适用。累计读数不能直接逐条相加。缺归属或存在互斥证据时保留原因与引用。现行旧载荷仍进入旧时间线，已枚举段显示证据不足；无法枚举段的历史 Job 另计未覆盖。

恢复时序如下。现行 [patrol checkpoint](../../backend/agent/registry/patrol_checkpoint_store.py) 按 Job 保存巡检周期或 teardown 恢复位置，[`pipeline_runner`](../../backend/agent/pipeline_runner.py) 加载后由 [`PipelineEngine`](../../backend/agent/pipeline_engine.py) 决定 `skip_init`。init 中途没有这份 checkpoint。现行 DDR setup 重入会清理设备状态并生成新 UUID。

| 时点 | 候选写入与恢复规则 | 可核验结果 |
|---|---|---|
| 首次设备动作之前 | Agent 必须先在独立于巡检 checkpoint 的持久存储登记 `(job_id, slot_key, segment_id)` 和基线或预分配的 DDR 会话，再在每个可能改变设备状态的准备、清理、触发动作前以独立的设备动作标识持久提交该动作的意图。 | 只有段登记时 `skip_init` 仍为 false，读侧数量为空。崩在登记前时只有冻结预期段。 |
| init 中途崩溃 | Agent 必须区分无意图、已提交意图但结果未知、已确认。已提交意图覆盖“设备已执行、确认还没落盘”的窗口。只有可靠回读或动作本身有可验证幂等性，才能解析这个窗口。 | 工作器不能用缺 COMPLETED 当作未执行。仅在有独立的 init 完成检查点且前置条件已满足时才可以整体跳过 init。 |
| 换租约恢复 | Agent 必须从冻结映射找回同一段，核对动作记录、设备身份及 DDR UUID 或开关机基线。开始新设备动作前，Agent 必须具有有效执行授权，并确认旧工作器已停止驱动该设备或有等价的设备侧排他保证。HTTP 租约准入无法撤销已经送达设备的动作。确证已完成则保留动作并从安全步骤续接；确证未执行才可首次执行。意图未决、宿主记录丢失或会话冲突且无法对账时，Agent 必须停止破坏性重入，保留原件和未知/冲突原因，交现行恢复或收尾路径。 | S1 写入并已触发重启但尚无 trace 的 DDR 反例中，能核验 S1 及进展就保留 S1；无法核验时也不能盲清 S1 并创建 S2。持久意图降低风险，无法给不支持原子设备操作的脚本提供恰好一次承诺。 |
| 迟到上报 | Agent 必须保留旧事件键。入库过的证据仍可从持久接收记录重算。旧 token 被拒时，读侧只可以从其他已接收且同段的证据，或恢复者通过新有效租约做出的可复核新观测，补足原判定。 | 跨 token 的同一观测至多贡献一次。不能通过替换旧载荷的 token 把 409 变为接纳。丢失的唯一观测留下未知，见 D4。 |

**D2　判定与计量。** 控制面必须为每段分别记录执行链终态、专项业务结论与设备动作证据判定。证据判定分为已证实发生、已证实零次、证据不足。控制面必须将发生量表示为可证明的下界，并保留计量单位、计划量（如有）、判定理由、证据引用和规则版本。控制面必须以覆盖整段的设备侧反证支持零次。控制面必须用空值表示未知量。有同段互斥证据时，控制面必须保留冲突来源并将该判定标记为证据不足。

**D3　专项证据。** 开关机适配器必须在段窗口内以设备启动代次变化或等价的设备侧证明确认重启，并核对设备身份、专项动作记录及其他重启来源。巡检时钟中断、时钟跳变或存在竞争重启来源而无法消歧时，适配器必须只输出能证明的下界。开关机适配器不得从开始指令、服务存活或旧文件单个计数推断一次重启。Aging DDR 适配器必须将 setup 会话与所用明细的会话逐一核验。适配器必须用本会话的执行进度或明细互证已进入的 DDR 模块轮次。适配器不得把配置的总轮数、通过轮数或当前指针直接当作实际执行量。独立报告缺少会话标识时，适配器必须提供同段绑定证据才能使用其记录。缺 CSV 时控制面可以使用仍然充分的会话和设备进展证据。

**D4　读取、准入与保留。** 控制面必须让 API、详情和导出读取同一段级投影。以下字段是候选最小读取契约。

| 字段 | 读取规则 |
|---|---|
| `plan_run_id, job_id, device_id, specialty, slot_key, segment_id` | 从冻结预期段和 Job 构造，旧载荷的未绑定段允许 `segment_id=null`。无法枚举段时单列 `uncovered_jobs`，不虚构段。 |
| `job_status, segment_phase, business_status` | `job_status` 沿用 ADR-0048。`segment_phase` 取预期、已绑定、已收尾或未知，取决于已接收证据。`business_status` 保留专项原始 PASS / FAIL / INCOMPLETE，缺可归属结论时为 `null`。 |
| `verdict, proven_count, unit, planned_count, reason_codes, rule_version` | `proven_positive` 对应正整数下界，`proven_zero` 对应有整段反证的 0，`insufficient_evidence` 对应 `null`。计划量缺失时为 `null`。原因可含 `missing_finish`、`session_conflict`、`source_unavailable` 等。无证据证明未执行时保持未知。 |
| `evidence_refs` | 每项含 `trace_event_id` 或可信来源 ID、原件定位与可用内容摘要、最小判定材料和 `original_state`（`readable`、`missing`、`unreachable`、`unchecked`）。控制面必须独立表达依据是否充分以及原件是否可读。 |

控制面必须在分页或导出明细截断前对所有段计数，动作量按专项和单位汇总，未知段数单列。控制面必须保留已接收事实并按规则版本重算，接纳的迟到证据可修正未知或暴露冲突。长期 MTBF 分母继续遵循 ADR-0056 D4。

| 情形 | 现行可读证据 | 提案与待裁决取舍 |
|---|---|---|
| 正常 patrol 抑制成功 trace | 普通成功巡检的 STARTED / COMPLETED 被抑制。仍可读已入库的 init、teardown、失败 / SKIPPED trace 和引用仍可达的专项收尾文件。[巡检心跳](../../backend/agent/patrol_heartbeat_uploader.py) 的周期计数与 `current_step` 只能证明执行链巡检进展。进度戳、脚本临时状态和设备 DataStore 可能可现场读取，当前无通用的持久读侧保证。 | 建议保持普通成功 trace 抑制。仅在首次段绑定、出现新的可归属动作或判定变化及收尾时保存段级证据，并对巡检进展合并、限量上传。Owner 裁决走持久证据事件还是扩展现有通道，以及采样上限与最坏证据损失。通用心跳若不持久化专项依据，只用于执行链诊断。 |
| 旧租约 409 后本地确认 | [接收端](../../backend/services/agent_step_status.py) 校验 ACTIVE 租约、有效 token、未过期及 Job RUNNING。[上传器](../../backend/agent/step_trace_uploader.py) 遇 409 或 404 标记 ack，停止重传，acked 缓存仅保留最近部分。409 和本地 ack 都不能证明服务端持有这条 trace。读侧仍可用此前已接受的同段事件、当前租约已接受的观测和已绑定原件。 | 建议只以持久接纳回执为已接收证据。无绑定的文件和 409 不增加动作量。Owner 裁决是否另保留有界的拒绝诊断及留存期。拒绝诊断只能解释证据缺口，不能作为动作依据。 |
| trace、文件、投影不同寿命 | [PlanRun 保留清理](../../backend/scheduler/cron_scheduler.py) 删除对应运行行、StepTrace 与 `jobs/{job_id}/` 等目录。该任务不清 `power-cycle/{project}/results/` 或 `aging-ddr/{project}/results/`，剩余文件名不带可信段键，实际文件可能比 trace 早失或晚失。 | 建议投影与最小复核材料随 PlanRun 保留，包含可重算的标准化观测及来源指纹。保留材料充分且原件已失时仍展示判定，并标明原件缺失或不可达。只剩 URI、材料不足时转未知；原件在而归属链已经丢失也仍未知。Owner 裁决证据材料体积、原件独立留存和到期清理归属。本提案不将孤立 JSON/CSV 升格为长期事实。 |

[`test_case_result`](../../backend/models/case_result.py) 保持现有用例结果边界。[摄入器](../../backend/services/case_result_ingest.py) 从每个 Job 最近的带 `detail_uri` 的 trace 读取 `testpoints`，唯一键为 `(job_id, case_name)`。两族 JSON 的 `entries`、会话和报告不是该载荷。控制面可以复用安全读文件与校验等通用能力。控制面不得把段投影写入 `test_case_result`，也不得用该表的缺行、最新 URI 或用例 PASS 推导段身份和动作量。

## 3. U0 样本回放

[回放记录与复核步骤](../notes/architecture/2026-11-30-b14-segment-evidence-replay.md)。运行级明细提供了历史现场正反例；同 Job 两段和错配 DDR 会话为离线人为构造的反例。两类证据仅用于设计验证。

## 4. 备选方案与权衡

| 方案 | 优点 | 代价或缺口 |
|---|---|---|
| 直接调整 COMPLETED 或专项 PASS | 改动入口少 | 一次真实执行触发的故障会和零执行混淆，改变 ADR-0048 聚合和调度语义。 |
| 就地取最后一次 finish、按时间或 trace ID 拼接 | 旧 Agent 即可展示 | 同 Job 多段、重试、异步收尾或旧文件可串段，且未启动设备会从统计中消失。 |
| **建议采用 D1–D4**，复用 trace 通道，补持久段身份，服务端统一判定 | 可重放、兼容滚动升级；双专项共享归属逻辑 | 新旧 Agent 并存时未知占比会增加。开关机需补段内设备证据，不能由模板版本或已完成 Job 数推算覆盖率。 |

## 5. 迁移、退出与 Owner 裁决项

1. Owner 裁决 ADB 路径是否纳入首期（§1.1），以及 D1 的冻结身份、独立 init 持久载体、动作未决时的恢复出口和最小事件字段。
2. Owner 裁决 D2–D3 的下界与归属条件，以及 D4 的最小读侧字段、巡检证据通道、409 诊断保留及原件清理责任。规划者据此在 #4263 固定 U1–U4 的实施范围、复核和单元反例。
3. U1 先建立兼容旧载荷的读取/接收与影子投影。U2、U3 再接入两族设备证据。脚本变化以 ADR-0051 新版本表达，已有 Plan 继续按原 pin 执行。
4. U4 在两族各一个新跑次完成逐段对账后启用详情及导出。核对总段数、未知数、未覆盖 Job 数、数量和单位，以及重复送达、进程恢复、冲突和证据过期反例。
5. **判据不符**：发现跨段误配、重传增量或未知被计零，暂停展示并退回产生该差异的单元，保留原运行结果用于对账。**安全停止**：涉及追写历史终态、修改 MTBF 分母或放宽过期租约准入，提交 Owner 裁决。回退界面后可以继续复核已采集证据。

相关决策：[执行链语义 ADR-0048](./ADR-0048-execution-status-semantics-v2.md) · [长期事实 ADR-0056](./ADR-0056-terminal-fact-layer.md) · [批次交付 ADR-0058](./ADR-0058-planned-batch-execution.md)。
