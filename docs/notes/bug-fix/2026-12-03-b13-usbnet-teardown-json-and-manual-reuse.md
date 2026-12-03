# B13 `usb_net` 实机验收修复：teardown 尾部 PROGRESS 解析与手动复用防误拆

Status: implemented
Class: bug-fix

- **Issue / PR**: `#4212`
- **Branch**: `fix/b13-usbnet-teardown-and-reuse`

## Decision

在 `172-21-15-70`（`P535AA` / `MLD_NX3` `userroot`）实机验收 `B13` 时发现两处单元测试未覆盖的边界故障并一并修复：

1. **解析带 `stderr` 进度行混排的 disarm 输出（`backend/agent/pipeline_engine.py`）**
   - `_execute_step()` 会将子进程 `stdout` 与 `stderr`（含 `_adb.progress_stamp` 打印的 `PROGRESS: {...}`）拼接到 `StepResult.output`。
   - `_record_disarm_for_step()` 原先直接调用 `json.loads(raw)`，遇到换行后的 `PROGRESS:` 行必然抛出 `JSONDecodeError`，清空 `evidence`（`mode=None, success=False, readback=None`），导致每一次 Plan 自动 `auto_usbnet_teardown` 都退化为 `executed_unverified` → `DeviceNetworkSession` 转 `RELEASE_FAILED` 并触发 `ReturnDebtConsumer` 二次拆网。
   - 改为 `json.JSONDecoder().raw_decode(raw)` 解析前导 JSON 对象并忽略其后的 `PROGRESS:` 行。

2. **跳过已复用手动 `usb_net` 的 `setup_network` 不再触发控制面虚构欠账（`backend/services/disarm_derive.py`、`backend/services/device_return.py`、`backend/services/network_return.py`）**
   - 当设备已持有 `source="manual"` `usb_net` 会话并运行包含 `setup_network` 的兼容 Plan 时，Agent 会跳过 `setup_network`（写 `status="SKIPPED"`, `output="reused_manual_usb_net"`）且不附带 `usb_net` 的 `disarm_results`。
   - 控制面完成链先前会按 `SKIPPED` trace 逆向推导出 `usb_net` 足迹与 `"not_executed"` 占位结果，使 `job_usbnet_footprint_decision_*` 误放行欠账生成，进而被 `ReturnDebtConsumer` 在任务刚完成时拆掉用户原有的手动连接。
   - 现同时在 trace 足迹推导层排除 `usb_net` 的 `init` `SKIPPED` 轨迹，并在 `job_usbnet_footprint_decision_sync` / `_async`（抽取公共纯函数 `_usbnet_footprint_decision_from_rows`）中拒绝对无 `source="job"` 会话且仅含空 `step_id` `not_executed` 占位的记录放行 `usb_net` 欠账。

## Alternatives

- 仅修改 `teardown_network/_adb.py` 去掉 `progress_stamp`：会丢弃实机长耗时拆网阶段的心跳进度观测，且其他同样写 `PROGRESS:` 到 `stderr` 的解除脚本仍会踩同一 `json.loads(combined_output)` 问题，因此选择在引擎 `_record_disarm_for_step()` 从根因修复。
- 仅改 Agent 上报空结构而非同时收口 `disarm_derive` / `network_return`：旧版 Agent 或补丁窗口仍可通过 `StepTrace` 推导路径误拆用户手动 `usb_net`，前后端双侧闭环更稳妥。

## Verification

- 目标 `agent` 单元测试（含新增 `PROGRESS:` 混排回归用例）与控制面隔离 PG 测试（含新增 `SKIPPED` `setup_network` + `derive_disarm_results_from_traces` + `verify_job_results` + `handle_job_lease_release_sync` 回归用例）。
- 仓库静态门禁与收集检查（`ruff`、`compileall`、`layering`、`gov-surface`、`invariant-diff`、`agent-tests-collect`）。
- 合入并部署/热更新 `172-21-15-70` 后将在 `P535AA` 真机复测 Plan 自动 `teardown_network` 收口与复用手动会话保留。

## Revisit

- 复测 `172-21-15-70` 两项修复链路通过后，可确认 `#4212` 首期实机验收全部闭环并回收已合入工作树。
