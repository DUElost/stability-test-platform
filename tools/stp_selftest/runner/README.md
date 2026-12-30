# 用真实计划压测 STP

[第一阶段 #4525](https://github.com/DUElost/stability-test-platform/issues/4525) · [运行器 U4](https://github.com/DUElost/stability-test-platform/issues/4547) · [现场复验 U5](https://github.com/DUElost/stability-test-platform/issues/4548) · [已知问题和试验记录](../../../docs/notes/testing/2026-12-21-stp-selftest-runner.md)

运行器只通过现有用户 API 登录、建单、预览、发起 PlanRun、查询和正常中止。每个设备池对应一个独立的 PlanRun，各轮复用同一个计划定义。真实 Python Agent 执行登记的宿主 ADB 开关机专项。判定器用 U2 的设备事件独立计算重启次数。全程无需前端或对外监听。

## 先在本地复验

在 U4 仓库根目录执行。Linux 普通用户需要项目虚拟环境、完整 Git 历史、Compose V2 配置解析、Bubblewrap 私有网络和 PID 命名空间、PostgreSQL 17、Redis、系统 adb 34.0.5-debian 和 U3 锁定的两个 wheel。离线安装可在执行 `proof` 前设置 `PIP_NO_INDEX=1` 和 `PIP_FIND_LINKS`。共享主机上先通过用户 cgroup 限制 CPU、内存、交换和进程数。

示例固定 [U3 候选](https://github.com/DUElost/stability-test-platform/tree/d7afff5cd28e45aaf99962c90fd083e1cef09f1e/deploy/stp-selftest)，从单独的可信工作树导入 U3。准备阶段还需 U3 固定的 [U1](https://github.com/DUElost/stability-test-platform/commit/737da7f065f46b36ea6cff7a3059318d30b37759) 和 [U2](https://github.com/DUElost/stability-test-platform/commit/d63f83368443ad9613c935c22576cefe69b0ab56) Git 对象。切换候选时重新准备目录，核对 `evidence/versions.json` 中的后端、身份模块、模拟器、模板和包摘要，更新场景副本中的完整 `candidate`。不要用未核验的目录作为 `--u3`。

```bash
EX=tools/stp_selftest/runner/examples
BASE="$(mktemp -d)"
U3="$BASE/candidate"
RUN="$BASE/lab"
OUT="$BASE/smoke"
git worktree add --detach "$U3" d7afff5cd28e45aaf99962c90fd083e1cef09f1e
ln -s "$(realpath .venv)" "$U3/.venv"
(cd "$U3" && ./scripts/project_python.sh -m deploy.stp-selftest.lab prepare "$RUN")
./scripts/project_python.sh -m tools.stp_selftest.runner proof "$EX/one.json" "$RUN" "$OUT" --u3 "$U3"
./scripts/project_python.sh -m tools.stp_selftest.runner replay "$OUT"
```

`prepare` 只组装候选和校验 Compose 配置。`proof` 仅在隔离命名空间内启动临时 PostgreSQL、Redis、后端、调度器、虚拟 ADB 和真实 Agent。沙箱只有回环网络、临时存储和合成的 `/dev`，看不到 USB、Docker 套接字、宿主数据库或宿主 ADB。五主机使用沙箱内的 5037–5041。退出后只保留指定的报告和准备目录。保管好 `$RUN/private`，归档时排除它，实验结束后销毁本次临时输入。

一次 `proof` 使用全新的环境。`--then` 要求规模、候选和 `timing` 相同，复用计划、设备和缓存。后续步骤分别写入 `next-01`、`next-02` 等子目录。前一步失败或未验证时，后续步骤不执行。下面的命令分别用于单机校准、五主机联验和独立诊断。先审核单机结果并冻结实际输入，再执行五主机命令。仓库样例固定在 U3 自身的版本。联合验证还需准备包含 [#4578](https://github.com/DUElost/stability-test-platform/issues/4578) 和 [#4579](https://github.com/DUElost/stability-test-platform/issues/4579) 的候选，按上文更新样例副本并将 `EX` 指向副本目录。

```bash
./scripts/project_python.sh -m tools.stp_selftest.runner proof "$EX/ten.json" "$RUN" "$BASE/host" --u3 "$U3"
sha256sum "$EX"/{one,ten,fifty,ignore50,recovery,repro-1s}.json > "$BASE/frozen.sha256"
sha256sum -c "$BASE/frozen.sha256"
./scripts/project_python.sh -m tools.stp_selftest.runner proof "$EX/fifty.json" "$RUN" "$BASE/fleet" --u3 "$U3" --then "$EX/ignore50.json" --then "$EX/recovery.json"
./scripts/project_python.sh -m tools.stp_selftest.runner proof "$EX/repro-1s.json" "$RUN" "$BASE/diagnostic" --u3 "$U3"
```

## 区分正常负载和短间隔复现

新投放必须提供 `timing`。以下数值以秒计。正常组采用产品模板的 60 秒巡检基线。建单时明确写入计划巡检间隔，setup 和 patrol 都设为每台 3 次并使用同一等待、确认参数。保留模板的开机超时 300 秒、内联等待上限 35 秒和 U4 计划超时 1200 秒。产品回收阈值保持原样。

| 场景 | `timing.profile` | `patrol_interval_s` | `wait_s` | `confirm_timeout_s` | `poll_s` | `interval_s` | `max_stall_s` | `settle_s` |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 单机校准 | normal | 60 | 2 | 5 | 2 | 360 | 155 | 420 |
| 五主机联验 | normal | 60 | 2 | 5 | 2 | 300 | 150 | 360 |
| 五主机复现 | diagnostic | 1 | 1 | 5 | 2 | 105 | 170 | 230 |

巡检周期、两次重启之间的等待、重启确认时限属于 `timing`，其余字段在 JSON 顶层。正常组禁止用 1 秒巡检。短间隔组固定前三项为 1、1、5。专项等待限于 1 到 35 秒，确认时限限于 5 到 300 秒。对三次重启，运行器以三次巡检加两次等待估算最低时间预算。收尾时限和重复投放间隔都要超过这个值。屏蔽重启时，一次重试至少等到覆盖确认时限的下一次巡检，窗口要覆盖两次重试，收尾要容纳第三次确认。样例给屏蔽重启留 260 秒。

单机测量、余量和适用范围见 [#4580 校准记录](../../../docs/notes/testing/2026-12-22-stp-selftest-timing.md)。更换候选或资源后，先复测单机。保存候选和配置摘要，核验通过后再开始空缓存联验。运行期间保持投放和判定条件不变。需要调整时保留原证据，在新的报告目录开始下一组试验。

## 选择投放方式

| [示例](examples) | 负载 | 通过条件 |
| --- | --- | --- |
| `one.json`、`ten.json`、`fifty.json` | 1×1、1×10、5×10 | 每台各 3 次，总计 3、30、150 次 |
| `ignore10.json`、`ignore50.json` | 只对 H01 或 H03 的第 7 台注入重启无效 | 3 次命令含 2 次重试，目标 0 次，明确 `reboot_not_effective`，其余共 27 或 147 次 |
| `reconnect.json` | H01 第 7 台预览后掉线 1 秒再上线，重新核对 ID 和预览 | 新连接代次和 transport，启动标识不变。重连计 0 次，此后专项共 30 次 |
| `abort.json` | 10 台中有设备出现新启动、就绪且 Agent 确认后请求普通中止 | 逐设备核对确认明细、有效差额、终态、租约与归还。用 `--reclaim ten.json` 独立验证再认领 |
| `two-pools.json` | H01 两个不相交的单设备池，持续 375 秒，每 360 秒各投放一次 | 并发上限 2，发出 4 个 PlanRun，各 3 次 |
| `recovery.json` | 故障清除后 50 台，每 300 秒一次，连续两轮 | 两轮各 150 次，无漏发，设备复用，Run、Job 和文件无重复 |
| `repro-1s.json` | 独立 5×10，保留 105 秒投放间隔，连续两轮 | 单列业务结果及恢复链是否触发，未命中时复现未验证 |
| `control5.json` | 每主机选第 1 台，各执行 3 次 | 仅供定位冷缓存问题，单独记录。不得代替空缓存验收 |

复制 JSON 调整参数。`stage` 决定清单规模。`pools` 默认为 `"all"`，也可指定不重叠的多组序列号。`concurrency` 限制同时在途的池数。带故障目标的场景只允许一个池。`target` 必须在该池中。`window_s` 是掉线持续时间或屏蔽重启的最长计划窗口。到窗口、收尾或异常时尝试撤销已注入的故障，实际时间以注入记录和设备事件为准。复核恢复后再投放。

`interval_s` 是相邻计划时刻的秒数。`rounds` 和 `duration_s` 二选一。单调时钟从建单后开始，立即投放首轮。每个时刻轮转优先池，跳过仍忙或超限的池，跨过多个时刻只尝试当前时刻。记录迟到、漏发及未确认派发，禁止批量补发。`poll_s` 是两次采集之间的等待时间。`settle_s` 从发出派发请求前计至观察到终态和归还，包含请求耗时。超时不会自动发中止。即使最后一次查询返回成功，超出收尾时限仍判失败。`max_stall_s` 限制从派发到首次专项确认及相邻可见确认之间的间隔，须大于一次巡检周期加一次专项等待，小于收尾上限。查询间隔须小于停滞上限。

## P07 普通中止与原设备再认领

沿用 [#4580 冻结配置](../../../docs/notes/testing/2026-12-22-stp-selftest-timing.md)。单机先正常执行 30 次，再复用计划中止。中止场景的查询间隔为 0.75 秒，其余时间预算与 `ten.json` 相同。默认在任一设备确认至少 1 次有效重启后立即发出普通中止；若需定点复现第 2 次或第 3 次重启在途时序，可在 `case="abort"` 场景中显式设置可选整数 `abort_after_accepted`（范围 1～3），要求同一设备先确认有效重启且虚拟 ADB 已受理达到指定次数的 `reboot_accepted` 后再发出中止。该字段未设置时不写入序列化配置，保持历史归档的 `config_sha256` 与 `timing.requested` 兼容。先按上文准备候选、场景副本及独立输出目录。

```bash
./scripts/project_python.sh -m tools.stp_selftest.runner proof "$EX/ten.json" "$RUN" "$BASE/p07" --u3 "$U3" \
  --then "$EX/abort.json" --reclaim "$EX/ten.json"
ROUND="$BASE/p07/next-01"
./scripts/project_python.sh -m tools.stp_selftest.runner replay "$ROUND" --reclaim "$ROUND/reclaim"
```

`--then` 仍只在前一步通过后执行。仅隔离的 `proof` 可显式指定 `--reclaim` 场景文件。它要求末项为单池单轮中止，后续是同规模、同候选、同池、同计划时钟的一轮正常任务。确认每个 Job 都由运行器请求中止、处于 ABORTED、有唯一终态审计、无欠账、已释放租约且设备已归还后，才单独投放一次。若仅有已证实的有效次数多于确认次数，仍可检查原池再认领，原判定保持失败。其他矛盾、缺证或停止标记会阻止此次投放。现场 `run` 没有自动续投权限。

`replay --reclaim` 接收后续证据目录，无需服务。复判重新读取两份索引和轮次，用同一候选、清单、计划、主机实例、设备 ID、序列号和连续的启动标识核对原池，要求新的 PlanRun、Job、结果文件以及实际持租约观测。省略该参数时只重建本次中止报告。单次中止通过不能证明再认领成功。

| 证据 | 判定边界 |
| --- | --- |
| 受理和重试 | 按主机、U2 实例、序列号、Job 和旧启动标识绑定。同实例同序号只处理一次，内容冲突判失败。新命令受理、掉线和重连均不单独计次。 |
| 实际生效 | 从原启动标识跟踪到唯一的新 `boot_id`，再观察对应系统就绪，计一次。回执后继续收集直至归还。只有受理或尚未就绪时保留在途，缺证为未验证。 |
| 专项确认和保存 | 核对请求前快照、逐次确认数、最终 Agent 状态、结果文件 PASS 条目及平台 finish 汇总。已确认前缀必须保留。有效次数大于确认次数仍判失败，不能用在途解释免除差额。 |
| 时间与停止 | 请求、API 回执、Agent 处理控制、该 Job 因中止进入收尾是四个独立观测。进入收尾证明巡检已经停止。旧样本仅用回执前匹配进度的末次采样作为请求下界。回执后才就绪本身不能证明新发命令。 |
| 停止后的命令 | 仅按同一 Job 的中止收尾日志和 U2 新命令受理核对，留出日志毫秒截断区间。若能匹配到更早的发令记录则标出时序不确定。已证实停止后新受理判失败。缺时间或时钟不可比记未验证，保留其他已证实的错误。 |

自 [#4638](https://github.com/DUElost/stability-test-platform/issues/4638) 起，受中止影响的 Job 必须由本轮普通控制发起：来源为失租、换主、强制中止、非本次普通中止的 `ABORT_LOCAL`、`CLEANUP` 或其他明确来源冲突时判 `FAIL`，回执和后续再认领成功不消除原失败。周期 `recovery_sync` 在同一 Job 收到本轮 `runner_acknowledged` 与 `control_abort(requested=true, force=false)` 且在请求时刻后记录的 `recovery_executor` `ABORT_LOCAL(reason=abort_requested)` 视为同一普通中止的兜底送达，不判来源冲突；缺少 `reason`、`reason=other`、`patrol_decision=true`、未配对本轮普通控制或早于请求的 `ABORT_LOCAL` 仍判 `FAIL`。新版（含 `abort_request` 或内嵌 `diagnostics`）缺少整段或逐设备的 `abort_snapshot`、请求/控制/收尾时钟不可比时判 `UNVERIFIED`；已证实的确认回退、前缀丢失、错误归属、重复计数或停止后新发令仍判 `FAIL`。`replay --reclaim` 另核对后续轮使用同一候选、清单、计划、主机实例、设备 ID 和连续启动标识，归还审计沿用 [#4637](https://github.com/DUElost/stability-test-platform/issues/4637)；后续目录的候选或清单校验冲突判失败，不降级为缺证。

`report.json` 的 `rounds[].abort` 列出专项确认、成功明细、平台计数和差额，`devices[].abort.attempts` 保留周期、重试序号、启动标识、时序及明细命中情况。相对时间以轮次开始为零点。在本机隔离环境用请求的 UTC 和单调时钟锚点对齐，跨时钟不一致时不推断先后。专项状态仅保留末次发令时刻，只有能与当前周期和重试序号匹配时才列出。详见 [#4581 复判样本](../../../docs/notes/testing/2026-12-23-stp-selftest-p07.md)。

## 现场入口和停机

只有 U5 独立验收窗口使用 `run`。现场负责人先按 [U3 说明](https://github.com/DUElost/stability-test-platform/blob/d7afff5cd28e45aaf99962c90fd083e1cef09f1e/deploy/stp-selftest/README.md) 核对场地隔离、预算、版本和相应阶段准入。将 `RUN` 设为已准入的专用运行根目录。下列第一条命令会创建真实测试业务，运行器不会启停 Compose。可在场景中填入 `plan_id` 复用已核对的计划。`proof` 中计划编号由运行器管理。

```bash
OUT="$RUN/evidence/u4-p02"
./scripts/project_python.sh -m tools.stp_selftest.runner run "$EX/one.json" "$RUN" "$OUT" --u3 "$U3"
```

输出路径必须为全新目录，放在 `$RUN/evidence` 下或运行根之外。运行器锁定 U3 的 `run.json`，复核项目、容器 ID、镜像、挂载、网络、资源和存储，只在已核对的 server 容器内访问固定回环 HTTP 地址。故障命令发给指定模拟器实例。设备错配、资源异常、证据不完整、终态或归还矛盾及计数矛盾会停止后续投放。网络响应丢失时先核对平台记录，不自动重试建单、派发或中止。

```bash
./scripts/project_python.sh -m tools.stp_selftest.runner status "$OUT"
./scripts/project_python.sh -m tools.stp_selftest.runner stop "$OUT"
./scripts/project_python.sh -m tools.stp_selftest.runner replay "$OUT"
```

从另一个终端查进度或写入 `STOP`。`stop` 写标记后返回，运行进程停止新投放并等待在途任务收尾。串联时对根目录执行 `stop`，用当前子目录查看进度。超时后先核对在途任务、租约与故障清除，再按 U3 的归档退出流程处理本次资源。`replay` 在结束后对每个场景目录单独执行，只读取索引和逐轮证据，重建两份报告。

## 怎样看结果

- `index.json` 保存场景、身份清单、候选和包摘要、镜像 ID（仅 Compose）、计划编号、应发实发及逐轮摘要。
- `round-*.json` 保存预览参数、派发时间、主机和设备归属、故障时间线、去除普通命令后的 U2 事件、Agent 进度、Job 和步骤、专项文件字段与摘要、归还及采样。采集时先校验事件流连续性。复判按实例和序号去重，只把新 `boot_id` 及对应的系统就绪合计一次。自 [#4637](https://github.com/DUElost/stability-test-platform/issues/4637) 起，新轮次还在索引条目和轮次文件写入 `audit_schema=1`；版本不符或缺失时标记未验证，旧版归档按显式预览特征单独识别。
- 终端逐次打印在线、持租约和有实际进度的设备数。`report.md` 汇总每轮和每台设备，`report.json` 列出失败和缺证原因。自 [#4577](https://github.com/DUElost/stability-test-platform/issues/4577) 起，诊断字段随轮次写入并参与摘要计算。旧版根目录的 `diagnostics.json` 没有逐轮身份，复判时不自动合并。
- `PASS` 退出 0，`FAIL` 退出 1，`UNVERIFIED` 退出 2。只有预设故障范围、重试、失败原因、终态审计、归还和清除均符合预期才通过。已证实的错误优先于缺证。未到终态的轮次不据此推断实际次数。设备在线、租约清空与物理解除效果分开记录。`unverified` 的解除回读仍待验证。
- 本期计划使用 `stp-p1` 和 `power-cycle`，保留 7 个步骤并校验 3 个归还包。当前 U2 未覆盖默认 watcher 和 MTK 子日志命令，计划显式设 `watcher_policy.enabled=false`、`log_prepare.mtk_sublog_cmd=null`。这两条默认路径未验证。脚本包、默认参数、预检和 Agent 保持候选原样。
- 沙箱观测进程 CPU、RSS、进程数、文件描述符和临时空间。Compose 另采样 cgroup CPU 节流、内存、进程、可见文件描述符、可用的 I/O 压力和专用卷余量。心跳、租约、等待与查询时延使用采样值。现场资源上限、真实硬件、完整 Go Agent 业务和长期容量均需另验。

### 核对生效参数和诊断结果

每次派发前重读计划，再核对预览。重连后重新预览。轮次中的 `timing.requested` 记录当轮使用的场景，`timing.plan` 和 `timing.preview` 分别保存两个接口的时间字段。复判再与索引、Agent 专项状态核对。明确矛盾判失败，缺失证据标为未验证。`config_sha256` 对补齐默认值、按键排序的紧凑 JSON 计算，包括串联时运行器填入的计划编号。它与冻结输入文件的字节摘要用途不同。无 `timing` 的历史证据仅支持原口径复判，不能作为新正常组成绩。

报告按 `profile` 分组。`rounds[].clocks` 给出派发后首次新启动就绪、首次专项确认、可见巡检间隔、可配对单步耗时的最大值，以及派发至终态、终态至归还和整轮耗时。首次就绪取虚拟设备事件与运行器墙钟之差，需要时钟同步。其余相对轮次的观测时间使用单调时钟。归还取首次同时满足终态、在线、ADB 已连接、无活动租约和虚拟设备就绪的采样，可能与终态同次观测。整轮含准入和证据收集。成功巡检可能不逐次上报步骤，只统计同一 Job 同一步骤有唯一开始和结束的记录。缺少观测时保留空值。

诊断组的 `business_status` 仍按逐设备对账和投放预算判定。另看 `recovery_observed` 和逐轮 `recovery_jobs`。同一个 Job 必须在终态前按时间出现 1 秒巡检、3 倍阈值的停滞审计、`JOB_NOT_RUNNING`、巡检恢复同步以及直接裁决。至少一个 Job 命中才证明触发。缺少完整链时增加 `recovery_not_observed`，业务通过也只能给出 `UNVERIFIED`。已确认的业务失败仍为 `FAIL`。两组结果分别归档，不合计通过率。

## 逐 Job 取证和复判

先看 `report.md` 的异常记录，再到 `report.json` 的 `rounds[].evidence.jobs[]` 查看时间线。用项目、轮次、PlanRun、Job、主机及 U2 实例、设备 ID 和序列号联合定位。不同临时环境都会从低编号开始，单独的 Job 号不足以关联。触发、裁决、恢复到 RUNNING 和最终中止是各自独立的事实。

自 [#4637](https://github.com/DUElost/stability-test-platform/issues/4637) 起，对每个要求归还的 Job 核对唯一且同归属的终态审计：项目、轮次、PlanRun、Job、设备、主机及实例必须匹配，`job_terminalized` 的 `after` 与平台终态一致，`released=true`、`debt=false`，并且最终无活动租约、无归还欠账。重复终态、状态矛盾、错误归属、明确未释放、转欠账或残留租约判 `FAIL`，即使设备随后在线或空闲。新格式缺少终态审计、释放字段、欠账字段或整段 `diagnostics` 判 `UNVERIFIED`，已证实的错误仍优先。旧版宽松路径只对 [#4577](https://github.com/DUElost/stability-test-platform/issues/4577) 之前的显式预览特征生效，新版缺字段不回退到旧版。任一非 `PASS` 都会阻止后续投放。

| 字段 | 数据来源与解释 |
| --- | --- |
| `preview.patrol_interval_s`、`evidence.patrol_interval_s` | 运行前已核对的计划巡检周期。回收审计的 `interval_s`、`age_s`、`multiplier`、`pre_heartbeat` 记录实际判定输入。年龄为服务端取整秒数 |
| `samples[].jobs[序列号]`、`evidence.jobs[].history` | 计划详情提供执行状态、执行心跳和进度。设备矩阵提供巡检心跳、巡检次数、Job 状态及持租约情况。两个请求有先后，采样只代表当次观测。history 合并连续相同值 |
| `observed_patrol_gaps_s` | 相邻不同且递增的可见巡检心跳之间的秒数。漏采时可能跨多轮，不代表精确的发送间隔。执行心跳、进度与巡检心跳不能互相替代 |
| `events`、`prior`、`terminal_reason` | 区分 `patrol_stall_detected`、`job_running_timeout`、心跳 409 的 `JOB_NOT_RUNNING` 和 `lease_invalid`、恢复触发、收尾与终态。终态审计记录前后状态、前因、释放与欠账，最终原因取可识别的 Job 原因码。最终租约观测见 `no_active_lease`，设备解除回读另看 `devices[].releases` |
| `terminal_count`、`released`、`debt`、`failures`、`missing` | 逐 Job 统计终态审计条数并给出唯一审计的释放、欠账字段。`failures` 记录冲突，`missing` 与 `gaps` 记录缺证；两者可同时存在，`FAIL` 优先于 `UNVERIFIED` |
| `actions`、`gaps` | 只接受同一 Job 有直接记录的恢复动作。除原有 RESUME、ABORT_LOCAL 和 CLEANUP 外，含 #4578 修复的 Agent 还记录巡检专属的 NOOP 或 ABORT_LOCAL。后者两种带 `patrol_decision=true`。`recovery_executor` 的 `ABORT_LOCAL` 仅按白名单投影 `reason=abort_requested`，其余非空原因统一折算为 `other`、不导出自由文本。同步触发、批量成功和 `recovery_resume_unknown` 都不能证明 NOOP。无明细时保留空数组和 `recovery_action` 缺口 |
| `request`、`receipt_s`、`receipt_utc_ns`、`runner_acknowledged`、`source` | U4 发出普通中止和收到回执分别打点。回执关联以 Job 列表为准。`control_abort` 是 Agent 处理指令的日志，`patrol_stop` 表示停止巡检，`teardown` 表示进入收尾。没有直接证据时不据此还原精确的停止时刻 |
| `unassigned` | 只有主机和实例的解包失败保留包名、版本与 errno。即便同一主机同时出现 `package_unavailable`，也不按时间邻近分配给 Job |

轮次 `elapsed_s` 取单调时钟，记录至 0.0001 秒。`utc_ns` 是运行器墙钟的 Unix 纳秒读数。API 和隔离 PostgreSQL 时间保留源时间戳精度，Agent 日志按 U3 镜像和 proof 的 UTC 时钟解析到毫秒。跨源先核实时钟，字段精度不代表实际同步精度。旧证据没有时间戳时留空。

`proof` 在私有命名空间中通过本轮临时 PostgreSQL 套接字查询审计。`run` 只对已准入的 U3 容器 ID 读取当前轮次的 Agent 日志和数据库容器内的本地套接字。查询固定数据库、只读事务和 PlanRun 条件，不使用宿主连接配置。日志逐行筛选，只留允许的事件字段。诊断源不可用、需要的裁决缺失或补充文件无法读取时标记未验证，已证实的失败优先。

### 复判 #4570 的失败样本

在归档的工作副本执行，`replay` 只重建两份报告，不访问平台。下例的 `ORIGINAL` 指向含原 `series` 的证据目录，`RECHECK` 指向含独立复验 `same` 的目录。两条命令的预期退出码均为 1。

```bash
./scripts/project_python.sh -m tools.stp_selftest.runner replay "$ORIGINAL/series/next-02"
./scripts/project_python.sh -m tools.stp_selftest.runner replay "$RECHECK/same/next-02" \
  --diagnostics tools/stp_selftest/runner/samples/recovery-4577.json
```

第一组保留 144 次有效、138 次确认和 6 个来源不明的中止。第二组保留 150 次有效、145 次确认和 5 个中止。[补充文件](samples/recovery-4577.json) 只含 [#4525 复验](https://github.com/DUElost/stability-test-platform/issues/4525#issuecomment-7905333087) 的 5 个 Job 脱敏事件。它需要原始 `round-00001.json` 及其 `index.json`，没有包含整份业务数据。

`--diagnostics` 仅用于补充一个旧版轮次。使用可信的脱敏 JSON，核对 `round_sha256` 与索引及原文件完全相同，再核对完整身份。摘要用于防止错配，不能认证补充内容。补充文件不能覆盖新版内嵌证据。缺少原档时，可以单独运行离线回归，其中包含 50 台 150/145 反例和上述 5 个 Job 的取证样本。

```bash
./scripts/project_python.sh scripts/run_pytest.py tests/test_stp_selftest_runner.py tests/test_stp_selftest_evidence.py -q
```
