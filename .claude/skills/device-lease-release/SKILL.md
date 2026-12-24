---
name: device-lease-release
description: >-
  设备租约紧急释放与「归还欠账」分流——ACTIVE JOB 租约未释放导致无法复用，或 PlanRun
  force abort / 解除未执行后设备页显示「归还欠账」、新 PlanRun 准入被阻断时执行。
  触发时机：设备租约异常 / 紧急释放、PlanRun 卡住需强制让出设备、设备复用前清理租约、
  force abort 后批量「归还欠账」、开跑前发现 MAINTENANCE 欠账租约。
---

# 设备租约紧急释放与归还欠账分流

适用条件：设备无法被新 PlanRun 租用，且原因是 ACTIVE 租约未释放，或平台以
`MAINTENANCE` 租约承载的「归还欠账」阻断派发。

> 警告：本流程涉及生产业务库写入（紧急释放或归还人工放行）。Agent 必须先确认当前
> Requirement 明确授权本次写入，再调用管理端接口。

按顺序执行以下步骤：

1. 用只读查询或 `GET /api/v1/devices/<设备 id>` 核对设备当前 ACTIVE 租约类型与
   `return_state` / 归还欠账展示。
   预期：能区分 `lease_type=JOB` 的残留占用，与 `lease_type=MAINTENANCE`、
   holder=`platform`、reason=`归还欠账` 的欠账载体。
2. 如果是未关闭的「归还欠账」（`MAINTENANCE` 欠账租约），停止紧急释放路径，改走本节
   「归还欠账与 force abort」出口。
3. 如果是终态 Job 残留的 ACTIVE `JOB` 租约，读取 `docs/operations/device-lease-emergency-release.md`
   全文，并按该文档步骤顺序执行，不跳步。

## 归还欠账与 force abort

以下各条均为对操作者的要求：

- 操作者必须把「紧急释放 JOB 租约」与「归还欠账人工放行（return-override）」当成两条出口：
  紧急释放接口对欠账租约返回 HTTP 409 `LEASE_IS_RETURN_DEBT`；欠账的日常出口是专项解除清偿
  或 Owner 授权的 return-override，不是紧急释放。
- 当 PlanRun 以 `force=true` 中止、且 Job 已完成会建立设备足迹的 setup（例如 `monkey_setup`
  已 `COMPLETED`）、但尚未进入 `teardown` 解除时，Agent 将专项解除记为 `not_executed`
  （`disarm_results.*.step_id` 可为空）。控制面必须按 ADR-0061 / ADR-0065 为已接入专项落下
  「归还欠账」。该结果是契约内预期，不是控制面随机故障。
- 操作者在主测阶段（`RUNNING` / patrol、尚未 `finishing`）需要立刻清场时，可以经
  `POST /api/v1/plan-runs/<run_id>/abort` 传 `force: true`。UI 默认「确认中止」是普通 abort
  （`force` 缺省 false）；UI 仅在 PlanRun 存在 `finishing`（或 `finishing_kind_counts` 非零）
  时提供「强制立即中断」二次确认。操作者不得假定界面中止等于 force abort。
- 普通 abort 应尽量跑完 teardown 解除；force abort 会跳过收尾保护并阻断后续 teardown。
  操作者选择 force 前必须接受批量「归还欠账」与后续人工放行成本。
- AI Agent 或 Harness 不得在未取得 Owner 授权时执行 force abort、Agent 停机等进程树终止路径；
  普通 abort 不受此限制。未经授权的终止会绕过刷机脚本的 SIGTERM 清理，可能导致半刷设备保持上电。
- 误拆组合链或错池开跑后，操作者必须先 force/普通中止错误 PlanRun，再对受影响设备做
  return-override（证据写明 Owner 授权与原因），确认无未关闭欠账后，才允许按
  `stability-plan-launch` 重新派发。

按顺序执行以下步骤（欠账放行）：

1. 核对当前 Requirement 对归还人工放行的 Owner 授权与证据文案。
2. 如果没有该授权，停止本流程并上报，不得调用 return-override。
3. 按 [`docs/operations/powercycle-chain-disarm-runbook.md`](../../../docs/operations/powercycle-chain-disarm-runbook.md)
   「设备归还排障」读取目标设备归还状态与未关闭条目，确认放行族集合。
4. 调用控制面 return-override 接口（或手册等价入口）写入放行，`evidence_ref` /
   原因字段填入本次授权证据。
   预期：目标设备不再持有未关闭「归还欠账」；新 PlanRun 准入不再因该欠账被拒。
5. 用 `GET /api/v1/devices/<设备 id>`（或手册回查步骤）确认 `MAINTENANCE` 欠账租约已关闭。

## 踩坑守卫（负向约束）

- 本流程是**生产业务库写操作**。Agent 必须先完成文档的只读前置检查，再调用管理端释放接口。
- 当前 Requirement 没有明确授权写入生产业务库时，Agent 不得调用管理端释放接口。
- Agent 必须在调用管理端释放接口后按文档「后置验证」回查。
- Agent 不得手工 `UPDATE` `device_leases`。
- Agent 不得修改 `device` 表或 Agent 文件。
- Agent 不得把 force abort 后的批量 `not_executed` 欠账当成「B18 等归还修复未生效」；
  `not_executed` 在足迹已立且解除未开始时必须记欠账。
- Agent 不得用紧急释放接口绕过「归还欠账」放行。
