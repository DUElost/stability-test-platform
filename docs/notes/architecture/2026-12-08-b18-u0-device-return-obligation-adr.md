# B18 U0：ADR-0061 v1.3 / ADR-0063 v1.6 / ADR-0065 v1.1 修订（设备归还义务统一契约与受控原子重刷自愈）

Status: implemented
Class: architecture

## Decision

依据批次 B18 规划方案 [#4406](https://github.com/DUElost/stability-test-platform/issues/4406)（§2、§3 `U0`）与修订草案 [#4407](https://github.com/DUElost/stability-test-platform/issues/4407)（关联 `#4398`、`#3837`），完成 Phase 2 前置架构文档修订与索引同步（仅文档变更，无代码/迁移/manifest 改动）：

1. 修订 [ADR-0061](../../adr/ADR-0061-device-return-contract.md) 至 v1.3（保留头部 `- 日期：2026-10-14` 不变，增补 `- 版本记录：` 与 `- 状态：`）：
   - D1 修订第 4 条（区分常驻足迹族与事件屏障族聚合口径），新增第 10–11 条（`backend/agent/contracts/device_return.py::OBLIGATION_FAMILIES` 唯一权威注册表、写入源 Fail-Closed）；
   - D2 新增第 10–11 条（新义务族全消费面完备接入不变量、按 Job 冻结实际 `teardown` 步骤角色判定未拆分旧 `finish` 脚本 `failed` 为 `unverified`）；
   - D5 修订第 1、4、5、7、10 条并新增第 12 条（引入 `discharge_capability` 四态分层、消除 Agent host 静默丢弃与 422 停摆失明、全义务族人工放行与前置确认、`device.return_state` 关闭侧同事务双向一致，以及纯 `flash_integrity` 洁净失败欠账在满足六项硬约束时由人工纯原子刷机 PlanRun 经 `Host → JobInstance → Device → DeviceLease` 锁序原地交接 `MAINTENANCE ↔ JOB` 租约）；
   - D7 新增第 4 条（`stp_device_return_debt_open{family}` 全族输出与 `stp_device_return_debt_stalled{family, reason}` 停摆指标告警）。
2. 修订 [ADR-0063](../../adr/ADR-0063-vbus-cycle-flash-without-adb.md) 至 v1.6（保留头部 `- 日期：2026-11-07` 不变）：修订 D4 第 2 条与 D5 第 2 条，使显式声明 `remediate_flash_integrity=true` 且满足 ADR-0061 D5 第 12 条全部六项条件的纯原子 `vbus_cycle` 刷机 PlanRun 可以原地接管纯 `flash_integrity` 洁净失败欠账设备，其余欠账与混债仍照常拒绝。
3. 修订 [ADR-0065](../../adr/ADR-0065-graceful-abort-critical-section-and-finishing-projection.md) 至 v1.1（保留头部 `- 日期：2026-11-26` 不变）：修订 D3 第 21 条第 8 款（`cancel_pre_registration` 按 `request_id` 与 `source_job_id == job.id` 精确撤销本 Job 义务，不得误清历史 Job 存量欠账）与 D4 第 26、27、30、31 条（对齐 `OBLIGATION_FAMILIES`、C15.2 核销同步更新 `device.return_state["flash_integrity"]` 为 `returned`、纳入受控原子重刷出口及人工放行宿主机无残留刷机进程确认门禁）。
4. 同步 [ADR 索引](../../adr/README.md) 主表与 M7 里程碑看板、[语义归属索引](../../design/2026-semantic-ownership.md)（`device-return`、`finishing-guard` 行及 §10 修订记录）与 [执行协议契约](../../design/07-execution-protocol.md)（§9.5 欠账生命周期、人工放行前置确认与受控原子重刷原地交接）。

## Alternatives

- **在 `#4198` 深度停止证明落地前对 `force=true` / `UNKNOWN` / 失租产生的 `flash_integrity` 欠账开放重刷自愈**：未采纳。不确定中断可能伴随宿主机残留刷机进程，未经进程清理核验直接重刷存在设备与总线冲突风险，故继续要求人工确认无残留进程后走 `return-override`。
- **在修复 Job 处于 `PENDING` 期间提前释放 `MAINTENANCE` 欠账租约**：未采纳。提前释放会打开无租约保护窗口，允许其他 PlanRun 或清理路径并发抢占或误判空闲；改为保持 `MAINTENANCE` 欠账租约直至认领事务内原地原子交接为 `JOB` 租约。
- **沿用无 `source_job_id` 过滤的 `cancel_pre_registration`**：未采纳。前任失败 Job 的存量 `flash_integrity` 欠账会被后任未触碰硬件 Job 的预登记撤销一并误清，破坏硬件隔离不变量。

## Verification

- 按 `docs/development/writing-conventions.md` §5 逐项核对本次全部新写与改动句子（术语推荐名、强度词「必须 / 不得 / 建议 / 可以」与显式执行者主语、未改写历史句子与 ADR 头部 `- 日期：` 字段）。
- 运行 `venv/bin/python scripts/run_gates.py check:quick` 与 `venv/bin/python tools/dev/check_governance_surface.py --check --base origin/main` 验证治理面 S1–S15、S5x 与索引/归属表一致性。

## Revisit

- 本 PR 为必须复核单元（draft PR，至多两轮独立复核，ADR-0058 D13 第 4 条），复核意见收敛并经 Owner 在 `#4406` 正式裁决 Accepted 后方解除 Phase 2（U5 `#4412`）阻塞；
- 当 `#4198` 深度停止证明与宿主重启替代证明裁决并落地时，重审 ADR-0061 D5 第 12 条与 ADR-0065 D4 第 30–31 条中人工确认前置门禁与 `FAILED` 来源限制。
