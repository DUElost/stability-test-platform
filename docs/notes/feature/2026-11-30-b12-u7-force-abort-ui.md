# B12 U7：force=true 二次确认、abort 回执与终态徽章投影

Status: implemented
Class: feature

## Decision

落地 ADR-0065 阶段 3 单元 U7（`#4206` v1.3）：

1. **中止交互**：详情 Hero 与列表行共用 `PlanRunAbortDialog`。存在 `ui_status=finishing`
   或非空 `finishing_kind_counts` 时保留默认普通中止，并提供「强制立即中断」二次确认，
   明确警示变砖与 `flash_integrity` 欠账后才发送 `{ reason, force: true }`。
2. **回执反馈**：`planRuns.abort` 透传 `force`；详情/列表 mutation 消费
   `already_terminal` / `force_requested_before_complete_settled` /
   `force_unsupported_hosts`，旧版主机清单以 warning toast 明示，不宣称强杀成功。
3. **终态细节只读投影**：`PlanRunJobDetailOut` 与 `plan_run_job_detail` 从
   `RUN_COMPLETE` StepTrace.output.update 安全解析
   `completed_during_abort_drain` / `atomic_group_completed`（缺省 null）；
   Minimap 7 字段不动。`types.ts` 同步后，`DeviceDetailDrawer` 以独立徽章展示并与
   COMPLETED/ABORTED 主状态区分。

## Alternatives

- 仅在详情页加 force、列表不暴露中止：与方案「详情页 / 列表页」验收不符，否决。
- 把终态布尔塞进 Minimap / DeviceMatrixItem：破坏契约 §5.1 与 U2 边界，否决。
- force 与普通中止共用同一确认文案：无法满足 D2.7 显式警示，否决。

## Verification

- 后端：`test_plan_run_job_detail_terminal_flags_u7_4206.py` +
  `tests/test_api_response_shape_contract.py` 通过（19 passed）。
- 前端：`tsc --noEmit`、改动文件 ESLint `--max-warnings 0`、定向 Vitest
  （AbortDialog / feedback / Drawer / Detail / List）通过。
- Playwright/Chromium 夹具核验（`/tmp/stp-4206-u7/`）：二次确认弹窗、
  `force_unsupported_hosts` toast、抽屉终态徽章、列表 force 入口；
  1440×900 / 1280×800 `docOverflow=0`。
- `check:quick`：见 PR 正文当时运行结果。

## Revisit

- U5 合入后 Agent 才会稳定写入上述终态布尔；本单元对缺键返回 null，前端不猜测。
- 阶段 3 激活后以真实刷机 finishing Run 抽检 force 回执与旧版主机清单。
