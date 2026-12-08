# B18 U0：ADR-0061 v1.3 / ADR-0063 v1.6 / ADR-0065 v1.1 修订（设备归还义务统一契约与受控原子重刷自愈）

Status: implemented
Class: architecture

## Decision

依据批次 B18 规划方案 [#4406](https://github.com/DUElost/stability-test-platform/issues/4406)（§2、§3 `U0`）与修订草案 [#4407](https://github.com/DUElost/stability-test-platform/issues/4407)（关联 `#4398`、`#3837`），并按 PR `#4413` 第 1 轮独立复核（`#4413#issuecomment-7508875271`）闭环 B1–B5 全部 5 项阻塞后，完成 Phase 2 前置架构文档修订与索引同步（仅文档变更，无代码/迁移/manifest 改动）：

1. 修订 [ADR-0061](../../adr/ADR-0061-device-return-contract.md) 至 v1.3（保留头部 `- 日期：2026-10-14` 不变，增补 `- 版本记录：` 与 `- 状态：`）：
   - D1 修订第 3 条表注、第 4 条（区分常驻足迹族与事件屏障族聚合口径）与第 7 条存量初始化（显式引用 D2 第 11 条区分已拆分独立解除脚本与未拆分旧 `finish` 脚本 `failed` 为「未验证」），新增第 10–11 条（`backend/agent/contracts/device_return.py::OBLIGATION_FAMILIES` 唯一权威注册表、写入源 Fail-Closed）；
   - D2 新增第 10–11 条（义务族接入全消费面完备性不变量、按 `JobInstance` 冻结实际 `teardown` 步骤角色判定未拆分旧 `finish` 脚本 `failed` 为「未验证」）；
   - D5 修订第 1、4、5、7、10 条并新增第 12 条（明确 D5 第 1 条接管例外仅引用 D5 第 12 条、`discharge_capability` 四态分层、消除 Agent host 静默丢弃与 422 停摆失明、全义务族人工放行与目标 Agent host 无残留进程前置确认、`device.return_state` 关闭侧同事务双向一致，以及纯 `flash_integrity` 洁净失败欠账经受控原子重刷三阶段状态机转换——派发期无活跃 `JobInstance`、`PENDING` 期保持 `MAINTENANCE` 欠账租约不变且认领前中止零变动、认领事务内排除本条 `PENDING` `JobInstance` 复核后经 `Host → JobInstance → Device → DeviceLease` 锁序原地转换 `MAINTENANCE → JOB` 并递增 `device.lease_generation`、原地转换后未通过 C15.2 核验结束才转回 `MAINTENANCE`）；
   - D7 新增第 4 条（`stp_device_return_debt_open{family}` 全族输出与 `stp_device_return_debt_stalled{family, reason}` 停摆指标告警）。
2. 修订 [ADR-0063](../../adr/ADR-0063-vbus-cycle-flash-without-adb.md) 至 v1.6（保留头部 `- 日期：2026-11-07` 不变，补齐 `- 版本记录：`）：修订 D4 第 2 条、D4 第 6 条（在 VBUS 候选限定中显式补充第 2 条与 ADR-0061 D5 第 12 条的唯一欠账租约例外，保留 `ERROR`、`unauthorized`、`K` 并发上限与 `vbus_slots` 门控不变）与 D5 第 2 条。
3. 修订 [ADR-0065](../../adr/ADR-0065-graceful-abort-critical-section-and-finishing-projection.md) 至 v1.1（保留头部 `- 日期：2026-11-26` 不变，补齐 `- 版本记录：`）：同步 §1.2 总览树状图三种合法关闭出口、D5 第 1 条第 2 款（对齐 ADR-0061 D2 第 11 条与 D8 第 4 条）、D3 第 21 条第 8 款（`cancel_pre_registration` 按 `request_id` 与 `source_job_id == job.id` 精确撤销本 `JobInstance` 义务，不得误清历史 `JobInstance` 存量欠账）与 D4 第 26、27、30、31 条（对齐 `OBLIGATION_FAMILIES`、C15.2 核销同步更新 `device.return_state["flash_integrity"]` 为 `returned`、严格区分三种终态关闭出口与认领期原地租约交接、以及人工放行目标 Agent host 无残留刷机进程确认门禁）。
4. 同步 [ADR 索引](../../adr/README.md) 主表与 M7 里程碑看板、[语义归属索引](../../design/2026-semantic-ownership.md)（`device-return`、`finishing-guard` 行及 §10 修订记录）与 [执行协议契约](../../design/07-execution-protocol.md)（顶部「最后更新」刷新为 `2026-12-08`、§9.5 欠账生命周期与三阶段交接门槛、§10.4 第 2 条三条合法关闭/撤销出口）。

## Alternatives

- **在 `#4198` 深度停止证明落地前对 `force=true` / `UNKNOWN` / 失租产生的 `flash_integrity` 欠账开放重刷自愈**：未采纳。不确定中断可能伴随目标 Agent host 残留刷机进程，未经进程清理核验直接重刷存在设备与总线冲突风险，故继续要求人工确认无残留进程后走 `return-override`。
- **在修复 `JobInstance` 处于 `PENDING` 期间提前释放 `MAINTENANCE` 欠账租约**：未采纳。提前释放会打开无租约保护窗口，允许其他 `PlanRun` 或清理路径并发抢占或误判空闲；改为保持 `MAINTENANCE` 欠账租约直至认领事务内原地原子交接为 `JOB` 租约。
- **沿用无 `source_job_id` 过滤的 `cancel_pre_registration`**：未采纳。前任失败 `JobInstance` 的存量 `flash_integrity` 欠账会被后任未触碰硬件 `JobInstance` 的预登记撤销一并误清，破坏硬件隔离不变量。

## Verification

- 按 `docs/development/writing-conventions.md` §5 逐项核对本次全部新写与改动句子（术语推荐名 `JobInstance` / `目标 Agent host`、强度词「必须 / 不得 / 建议 / 可以」与显式执行者主语、拆开并列规则、未改写无关历史句子与 ADR 头部 `- 日期：` 字段）。
- 运行 `venv/bin/python tools/dev/check_governance_surface.py --check --base origin/main`、`venv/bin/python scripts/run_gates.py check:quick`、`env -u TEST_DATABASE_URL -u DATABASE_URL venv/bin/python scripts/run_pytest.py tests/test_adr_index_status_2989.py -q` 与 `venv/bin/python tools/dev/check-internal-ip-leak.py --check -q`。

## Revisit

- 本 PR 为必须复核单元（draft PR，至多两轮独立复核，ADR-0058 D13 第 4 条），复核意见收敛并经 Owner 在 `#4406` 正式裁决 Accepted 后方解除 Phase 2（U5 `#4412`）阻塞；
- 当 `#4198` 深度停止证明与宿主重启替代证明裁决并落地时，重审 ADR-0061 D5 第 12 条与 ADR-0065 D4 第 30–31 条中人工确认前置门禁与 `FAILED` 来源限制。
