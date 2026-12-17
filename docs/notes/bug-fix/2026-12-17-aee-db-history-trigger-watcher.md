# MTK AEE 采集改由 db_history 触发点驱动并移除目录文件名黑名单

Status: implemented
Class: bug-fix

## Decision

背景（2026-12-17 PlanRun #2291 现场取证）：PowerCycle 压测期间，MTK 设备每次重启都会更新 `/data/aee_exp/slog` 与 `/data/aee_exp/slog_bak`（累计开机时间记录，随重启次数线性膨胀）。尽管 `AeeDbHistoryReconciler` 已接管 AEE/VENDOR_AEE 信号与 DLE 采集，但 `DeviceLogWatcher` 此前仍将 `/data/[vendor/]aee_exp` 下的全部非黑名单文件送入 `LogPuller` 与 `ArtifactUploader`，导致 12 台设备在 24.5 小时内产生 20,179 条误归类为 `aee_crash` 的垃圾产物（343.7 MB，按重启次数平方增长）。

本次改造确立「`db_history` 触发点 → Reconciler 定向拉取对应 `db.*` 目录」的单一主路径，不再维护 `/data/[vendor/]aee_exp` 伴生文件黑名单：

- **`backend/agent/aee/reconciler.py`**：为 `AeeDbHistoryReconciler` 新增 `wake()` 与带最小间隔地板（`STP_WATCHER_AEE_WAKE_MIN_INTERVAL_SECONDS`，默认 `2.0s`）的 `_wait_until_next_tick()`（与 `UnisocUniviewReconciler.wake()` 同构），`ReconcilerStats.wake_ticks` 同步记录提前唤醒拍数；`stop()` 与自关闭同时唤醒等待循环避免退出滞留。
- **`backend/agent/watcher/device_watcher.py`**：
  - 新增 `set_aee_wake()` 与 `_route_aee_reconciler_wake()`：当 `aee_reconciler_active=True` 时，`AEE` / `VENDOR_AEE` 事件仅在 `filename == "db_history"` 时触发 `reconciler.wake()`，目录内所有文件均不再送入 `LogPuller` 或 `ArtifactUploader`；
  - 兜底路径（`aee_reconciler_active=False`）移除 `_is_non_issue_aee_filename()` 黑名单，改为正向判定 `_is_aee_db_entry_name()`（剥离前导时间戳后仅放行 `db.*`）。
- **`backend/agent/job_session.py`**：在 MTK `AeeDbHistoryReconciler` 启动成功后注入 `set_aee_wake(reconciler.wake)`，并在启动回滚、自关闭回调（#806）及 `__exit__` 退出阶段清除回调。
- **`backend/services/plan_run_job_artifacts.py`、`frontend/src/components/plan-run/DeviceDetailDrawer.tsx`**：读侧历史遗留产物过滤同步由多条黑名单简化为正向白名单前缀（`db.`、`bugreport`），使已入库的 `*_slog` / `*_slog_bak` 立即从 API 与前端抽屉中隐藏。
- **`backend/agent/aee/AGENTS.md`**：同步更新主路径（`db_history` 唤醒 Reconciler）与兜底路径（正向 `db.*` 放行）契约描述。

## Alternatives

1. **在三层黑名单中继续追加 `slog` / `slog_bak`**：代价低，但治标不治本——MTK 固件每次引入新伴生文件（例如 `aee.lck`、`file_tree.txt`、`SWT_JBT_TRACES`、`slog`）都会反复击穿黑名单，且 `AeeDbHistoryReconciler` 接管期间 `DeviceLogWatcher` 仍在对 `/data/[vendor/]aee_exp` 做无意义的二次 `adb pull`。放弃。
2. **让 `InotifydSource` 直接监听 `/data/aee_exp/db_history` 单文件而非目录**：Linux `inotify` 在文件尚未创建或被原子 `rename` 替换时会丢失监听句柄；保持目录级 `inotifyd - /data/aee_exp:nwx` 并在 watcher 侧匹配 `filename == "db_history"` 可同时覆盖创建、追加写入与原子替换。放弃。

## Verification

- Agent 单元测试（经 `scripts/run_pytest.py` 内存保护 runner）：
  - `backend/agent/tests/test_aee_reconciler.py`（含 `test_wake_cuts_baseline_wait_and_increments_wake_ticks`）
  - `backend/agent/tests/test_device_watcher.py`（含 `test_aee_reconciler_active_only_wakes_on_db_history_and_skips_puller`、`test_aee_wake_exception_is_swallowed_without_falling_through`）
  - `backend/agent/tests/test_device_watcher_artifact.py`（含 `slog` / `slog_bak` / 任意非 `db.` 文件与 `reconciler_active=True` 跳过用例）
  - `backend/agent/tests/test_job_session.py`（含 `test_aee_reconciler_wires_and_clears_aee_wake`）
  - 全量 `backend/agent/tests/`
- 后端读过滤单测：`backend/tests/services/test_plan_run_timeline.py`、`backend/tests/services/test_plan_run_summary_artifacts.py`
- 前端单测与类型检查：`DeviceDetailDrawer.test.tsx`、`tsc --noEmit`
- 仓库静态门禁：`scripts/run_gates.py check:quick`（含 ruff / compileall / ip-leak / note 格式校验）

## Revisit

- 若未来新增不以 `db.` 命名的 MTK AEE 崩溃目录或控制面彻底退役 `job_artifact` 中的 `aee_crash` / `vendor_aee_crash` 类型，再同步调整兜底与读侧正向规则。
- 若后续观察到 `db_history` 唤醒频率在极端重启风暴下仍偏高，可按需调大 `STP_WATCHER_AEE_WAKE_MIN_INTERVAL_SECONDS`。
