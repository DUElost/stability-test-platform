# U4 逐 Job 取证与历史失败复判

Status: implemented
Class: testing

[需求 #4577](https://github.com/DUElost/stability-test-platform/issues/4577) · [基线 PR #4570](https://github.com/DUElost/stability-test-platform/pull/4570) · [实测依据](https://github.com/DUElost/stability-test-platform/issues/4525#issuecomment-7905333087) · [字段及复判方法](../../../tools/stp_selftest/runner/README.md#逐-job-取证和复判)

## Decision

保留 U4 的业务判据和时间预算。设备矩阵记录的巡检心跳、Job 详情里的执行心跳和进度可能各自停在不同时间。逐次记录这些字段和占用情况，收尾时再按本轮 PlanRun 只读查询隔离环境的回收和终态审计。只从本次 Agent 的日志中提取允许的事件，按主机、实例和 Job 归属写入本轮摘要覆盖的证据。没有 Job 标识的解包错误停留在主机记录。

中止请求和回执分别记录。Agent 处理指令、停止巡检及进入收尾按实际观测列出。恢复同步触发、具体动作、控制面恢复 RUNNING 和最终状态分别保存。当前产品没有逐 Job 的 NOOP 日志。缺直接证据时动作留空，注明缺口。终态前原因为 `recovery_resume_unknown` 只能证明发生了恢复。

## Alternatives

整场日志按 Job 编号拼接会把不同临时环境中的同号任务混在一起。仅按设备次数验收也会漏掉有效 150 次但确认 145 次的失败。采用轮次内嵌事件，旧版补充证据另核对文件 SHA-256、投放和设备身份。旧的无归属日志不自动关联。补充文件来自独立可信取证，摘要仅用于匹配原始轮次。

## Verification

- `./scripts/project_python.sh scripts/run_pytest.py tests/test_stp_selftest_evidence.py tests/test_stp_selftest_runner.py tests/test_inner_import_ratchet.py -q --tb=short` 通过 82 项。覆盖错误归属、失租、控制指令、同步及多种裁决、缺证、损坏补充文件、敏感内容过滤和 50 台设备少记反例。
- 在只有回环接口且未启动任何服务的命名空间内，用 CLI 对副本各复判两次。原 32 份场景、37 个 PlanRun 仍为 24 通过、6 失败、2 未验证。原恢复轮 6 个中止 Job 保留缺证。另对独立复验 5 个 Job 加载脱敏补充文件，5 条链路均为恢复后以 `job_not_running` 中止，未推断具体动作。退出码、两份报告的 SHA-256 逐次一致。
- 实施中使用未部署的 U3 候选 `d7afff5cd` 临时隔离联调。单台 3 次，单主机正例 30 次。两次普通中止均为 10 次有效、5 次确认，退出 1，各保留 10 条控制处理、10 条收尾和 10 条终态审计。独立冷缓存 150 次，另一次同计划每主机先 1 台、指定故障、两轮恢复为 15 → 147 → 150 → 150。新收集的 9 份场景、10 个 PlanRun 也完成断网双重复判。各次结果不能推算故障概率。
- 本轮现场 Compose 只核对命令、容器归属和只读约束，没有启动现场环境或连接真机。冷缓存竞争和恢复后意外中止本轮未再次命中，沿用历史证据与可控反例。

## Revisit

[后续校准 #4580](2026-12-22-stp-selftest-timing.md) 识别 #4578 新增的逐 Job 巡检裁决日志。历史样本缺少的裁决仍保持未验证。

[后续终态审计 #4637](2026-12-23-stp-selftest-terminal-audit.md) 在此取证之上核对唯一终态审计、释放欠账与缺证边界。旧归档继续按原证据范围复判。

若产品补充逐 Job 同步裁决或更明确的停止确认，优先复用该事件并补来源、时间精度和兼容测试。#4578、#4579、#4582 处理产品问题，#4580、#4581 分别处理时间预算与中止计数口径。当前改动不覆盖这些决策。
