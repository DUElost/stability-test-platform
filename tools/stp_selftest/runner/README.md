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

一次 `proof` 使用全新的环境。用 `--then` 在相同规模和候选下复用计划、设备和缓存。每个步骤使用新的报告目录，后续目录依次为 `next-01`、`next-02` 等。前一步失败或未验证时，后续步骤不执行。单机验证完成后再安排五主机。下例按阶段分别执行。

```bash
./scripts/project_python.sh -m tools.stp_selftest.runner proof "$EX/ten.json" "$RUN" "$BASE/host" --u3 "$U3" --then "$EX/ignore10.json" --then "$EX/reconnect.json" --then "$EX/abort.json" --then "$EX/ten.json"
./scripts/project_python.sh -m tools.stp_selftest.runner proof "$EX/fifty.json" "$RUN" "$BASE/fleet" --u3 "$U3" --then "$EX/ignore50.json" --then "$EX/recovery.json"
```

## 选择投放方式

| [示例](examples) | 负载 | 通过条件 |
| --- | --- | --- |
| `one.json`、`ten.json`、`fifty.json` | 1×1、1×10、5×10 | 每台各 3 次，总计 3、30、150 次 |
| `ignore10.json`、`ignore50.json` | 只对 H01 或 H03 的第 7 台注入重启无效 | 3 次命令含 2 次重试，目标 0 次，明确 `reboot_not_effective`，其余共 27 或 147 次 |
| `reconnect.json` | H01 第 7 台预览后掉线 1 秒再上线，重新核对 ID 和预览 | 新连接代次和 transport，启动标识不变。重连计 0 次，此后专项共 30 次 |
| `abort.json` | 10 台中有设备出现新启动、就绪且 Agent 确认后请求正常中止 | 中止回执、终态、实际次数和已保存明细一致，释放租约。后接 `ten.json` 检验再认领 |
| `two-pools.json` | H01 两个不相交的单设备池，持续 70 秒，每 55 秒各投放一次 | 并发上限 2，发出 4 个 PlanRun，各 3 次 |
| `recovery.json` | 故障清除后 50 台，每 105 秒一次，连续两轮 | 两轮各 150 次，无漏发，设备复用，Run、Job 和文件无重复 |
| `control5.json` | 每主机选第 1 台，各执行 3 次 | 仅供定位冷缓存问题，单独记录。不得代替空缓存验收 |

复制 JSON 调整参数。`stage` 决定清单规模。`pools` 默认为 `"all"`，也可指定不重叠的多组序列号。`concurrency` 限制同时在途的池数。带故障目标的场景只允许一个池。`target` 必须在该池中。`window_s` 是掉线持续时间或屏蔽重启的最长计划窗口。到窗口、收尾或异常时尝试撤销已注入的故障，实际时间以注入记录和设备事件为准。复核恢复后再投放。

`interval_s` 是相邻计划时刻的秒数。`rounds` 和 `duration_s` 二选一。单调时钟从建单后开始，立即投放首轮。每个时刻轮转优先池，跳过仍忙或超限的池，跨过多个时刻只尝试当前时刻。记录迟到、漏发及未确认派发，禁止批量补发。`poll_s` 是两次采集之间的等待时间。`settle_s` 限制每个已派发任务等待终态和归还的时间，单次阻塞调用还有自己的超时。`max_stall_s` 限制从派发到首次进度及相邻可见进度之间的间隔，未配置时性能项未验证。

## 现场入口和停机

只有 U5 独立验收窗口使用 `run`。现场负责人先按 [U3 说明](https://github.com/DUElost/stability-test-platform/blob/d7afff5cd28e45aaf99962c90fd083e1cef09f1e/deploy/stp-selftest/README.md) 核对场地隔离、预算、版本和相应阶段准入。将 `RUN` 设为已准入的专用运行根目录。下列第一条命令会创建真实测试业务，运行器不会启停 Compose。可在场景中填入 `plan_id` 复用已核对的计划。`proof` 中计划编号由运行器管理。

```bash
OUT="$RUN/evidence/u4-p02"
./scripts/project_python.sh -m tools.stp_selftest.runner run "$EX/one.json" "$RUN" "$OUT" --u3 "$U3"
```

输出路径必须为全新目录，放在 `$RUN/evidence` 下或运行根之外。运行器锁定 U3 的 `run.json`，复核项目、容器 ID、镜像、挂载、网络、资源和存储，只在已核对的 server 容器内访问固定回环 HTTP 地址。故障命令发给指定模拟器实例。设备错配、资源异常、证据不完整或计数矛盾会停止后续投放。网络响应丢失时先核对平台记录，不自动重试建单、派发或中止。

```bash
./scripts/project_python.sh -m tools.stp_selftest.runner status "$OUT"
./scripts/project_python.sh -m tools.stp_selftest.runner stop "$OUT"
./scripts/project_python.sh -m tools.stp_selftest.runner replay "$OUT"
```

从另一个终端查进度或写入 `STOP`。`stop` 写标记后返回，运行进程停止新投放并等待在途任务收尾。串联时对根目录执行 `stop`，用当前子目录查看进度。超时后先核对在途任务、租约与故障清除，再按 U3 的归档退出流程处理本次资源。`replay` 在结束后对每个场景目录单独执行，只读取索引和逐轮证据，重建两份报告。

## 怎样看结果

- `index.json` 保存场景、身份清单、候选和包摘要、镜像 ID（仅 Compose）、计划编号、应发实发及逐轮摘要。
- `round-*.json` 保存预览参数、派发时间、主机和设备归属、故障时间线、去除普通命令后的 U2 事件、Agent 进度、Job 和步骤、专项文件字段与摘要、归还及采样。采集时先校验事件流连续性。复判按实例和序号去重，只把新 `boot_id` 及对应的系统就绪合计一次。
- 终端逐次打印在线、持租约和有实际进度的设备数。`report.md` 汇总每轮和每台设备，`report.json` 列出失败和缺证原因。`proof` 发现已知错误时只提取白名单字段写 `diagnostics.json`。避免收集原始认证响应、完整日志、命令文本或凭据。
- `PASS` 退出 0，`FAIL` 退出 1，`UNVERIFIED` 退出 2。只有预设故障范围、重试、失败原因、归还和清除均符合预期才通过。已证实的错误优先于缺证。未到终态的轮次不据此推断实际次数。设备在线、租约清空与物理解除效果分开记录。`unverified` 的解除回读仍待验证。
- 本期计划使用 `stp-p1` 和 `power-cycle`，保留 7 个步骤并校验 3 个归还包。setup 和 patrol 的 `test_times=3`、等待 1 秒、重启确认 5 秒，巡检间隔 1 秒。当前 U2 未覆盖默认 watcher 和 MTK 子日志命令，计划显式设 `watcher_policy.enabled=false`、`log_prepare.mtk_sublog_cmd=null`。这两条默认路径未验证。脚本包、默认参数、预检和 Agent 保持候选原样。
- 沙箱观测进程 CPU、RSS、进程数、文件描述符和临时空间。Compose 另采样 cgroup CPU 节流、内存、进程、可见文件描述符、可用的 I/O 压力和专用卷余量。心跳、租约、等待与查询时延使用采样值。现场资源上限、真实硬件、完整 Go Agent 业务和长期容量均需另验。

运行离线契约测试用 `./scripts/project_python.sh scripts/run_pytest.py tests/test_stp_selftest_runner.py -q`。
