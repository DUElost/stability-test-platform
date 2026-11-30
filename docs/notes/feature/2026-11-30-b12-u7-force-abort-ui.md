# B12 U7：force=true 二次确认、abort 回执与终态徽章投影

Status: implemented
Class: feature

## Decision

落地 ADR-0065 阶段 3 单元 U7（`#4206` v2.0；PR `#4252` r2 闭合首轮复核 B1/B2）：

1. **中止交互（D2.7）**：详情 Hero 与列表行共用 `PlanRunAbortDialog`。存在
   `ui_status=finishing` 或非空 `finishing_kind_counts` 时保留默认普通中止；进入
   force 第二步后须勾选风险确认，确认按钮位于独立确认区且未勾选时禁用，防止首阶段
   「强制立即中断…」同坐标连击直接提交 `force=true`。
2. **回执反馈（D2.6 / D5.8）**：`planRuns.abort` 透传 `force`。零新增动作
   （`aborted_jobs` 与 `abort_requested_jobs` 皆空）明确提示「本次无新增 Job 中止」，
   不宣称「中止已发起 / 已请求强制中断」。混合主机 `force` 请求在 warning 中同时保留
   「支持主机已 force」与「旧主机兼容中止 + 主机清单」。
3. **终态细节只读投影（D5.1–D5.3）**：`PlanRunJobDetailOut` 从最新一条
   `__job__/RUN_COMPLETE` trace（按 `original_ts`/`id` 降序取 1）安全解析
   `completed_during_abort_drain` / `atomic_group_completed`；Minimap 7 字段不动。

## Alternatives

- 仅在详情页加 force、列表不暴露中止：与方案「详情页 / 列表页」验收不符，否决。
- 把终态布尔塞进 Minimap / DeviceMatrixItem：破坏契约 §5.1 与 U2 边界，否决。
- force 第二步仅替换同坐标按钮文案、无勾选门闩：首轮复核 B1 证明同坐标连击可误提交，否决。
- 混合主机回执 early-return 只列旧主机：丢失支持主机已 force 的事实（B2），否决。

## Verification

- 后端：`test_plan_run_job_detail_terminal_flags_u7_4206.py` +
  `tests/test_api_response_shape_contract.py`。
- 前端：`tsc --noEmit`、改动文件 ESLint `--max-warnings 0`、定向 Vitest
  （AbortDialog 含 ack 门闩 / feedback 含 B2 零动作与混合主机 / Drawer / Detail / List）。
- Playwright/Chromium（`/tmp/stp-4206-u7/`）：B1 同坐标双击（delay=90ms）不产生
  `force:true` POST；B2 零动作与混合主机 toast；抽屉终态徽章；1440/1280 overflow=0。
- `check:quick`：见 PR 正文当时运行结果。

## Revisit

- U5 合入后 Agent 才会稳定写入终态布尔；本单元对缺键返回 null，前端不猜测。
- 阶段 3 激活后以真实刷机 finishing Run 抽检 force 回执与旧版主机清单。
