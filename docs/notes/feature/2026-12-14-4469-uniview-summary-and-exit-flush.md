# #4469：UNIVIEW 异常摘要前端直显与 Job 退出前有界末次补扫

Status: implemented
Class: feature

## Decision

承接 `#4469` 与 `ADR-0079` D4，零 DB 迁移解决展锐（UNISOC）`UNIVIEW` 异常（尤其是 `Reboot.103000002` `uvlo pwroff`）在前端「只见单薄标签、需下载解压才能定性」以及「Job 异常退出前因 180s 周期漏扫导致同源异常漏显」两处缺口：

1. **共享解析与中文语义映射（`backend/agent/contracts/uniview_info.py`，ADR-0054）**：
   - 新增 `extract_uniview_event_summary` 与 `summarize_unievent_info_text`，从 `unievent_info` 折叠结果提取 `event_summary`、`pwroff_reason`、`reboot_reason`、`kick_datetime` 与 `hint_category`（区分 `environment_power` 供电/低电/过温类与 `kernel_panic` 系统异常重启类）。
2. **Agent 侧元数据富化与 Job 退出前有界末次补扫**：
   - `EventMetadata` 与 `UnisocPlatformCollector` 在采集时即填充 `extra_summary`，经 `UnisocUniviewReconciler._emit_event` 写入 `job_log_signal.extra`；
   - `UnisocUniviewReconciler` 新增 `request_final_sweep(timeout=4.0)`（单线程唤醒跳过 180s 休眠地板执行一次有界补扫，超时即交由 `stop()` 中断，绝不阻塞租约释放），并在 `JobSession.__exit__` Phase 1a 调用 `stop()` 前自动触发，解决 `patrol_fail` 刚触发即退出导致漏拉最新 `Reboot.103000002` 的问题。
3. **控制面读侧双源兜底（同时兼容历史与新事件）与前端直显**：
   - `backend/services/plan_run_watcher_summary.py`（`crash-details`）优先读 `extra`，对历史未带摘要的事件按单请求缓存只读中心存储 `unievent_info` 补齐；
   - `backend/services/plan_run_result_views.py`（`log-events` DLE 列表）对白名单存储根内的 `UNIVIEW` 目录同样补齐 `event_summary` / `pwroff_reason` / `reboot_reason` / `hint_category`，同步刷新 OpenAPI 3.1 与 `schema.d.ts`；
   - `AnomalyDashboard.tsx`（`CrashDetailPanel`）与 `LogEventsCard.tsx` 直接展示摘要行与 `供电/环境` / `系统异常` 语义徽章（不引入在线日志浏览器）。

## Alternatives

- **备选 1（为 `device_log_event` 新增持久列并跑回填脚本）**：放弃。历史 `unievent_info` 仅 ~1KB 且已随事件目录归档在中心存储白名单路径内，读侧带单请求路径缓存解析可零迁移立即生效于历史 Run（如 `#2188`），同时新事件在 Agent 侧已写入 `job_log_signal.extra`。
- **备选 2（直接把 `STP_WATCHER_UNISOC_RECONCILE_INTERVAL_SECONDS` 从 180s 压到 5s）**：放弃。高频全机群 `adb shell ls` 会显著增加 78+ 台主机 ADB 负载；仅在 Job 退出前做一次有界 `request_final_sweep` 零稳态开销即可闭合退出窗口漏扫。

## Verification

- Agent & 后端 pytest：`scripts/run_pytest.py backend/agent/tests/test_unisoc_reconciler_exit_flush.py backend/agent/tests/test_unisoc_reconciler.py backend/agent/tests/test_unisoc_wake.py backend/tests/test_uniview_event_summary.py tests/test_openapi_drift.py`（62 passed）
- 前端 Vitest：`vitest run src/components/plan-run/LogEventsCard.test.tsx src/components/plan-run/AnomalyDashboard.test.tsx`（全部通过）+ `npm run build` 通过
- 门禁：`scripts/run_gates.py check:quick`（19 gates 全绿，含 `openapi-drift`、`sync-db-ratchet`、`proto-drift`、`eslint --max-warnings 0`、`tsc`、`knip`、`layering`、`god-files`、`gov-surface`、`ruff`、`compileall`）+ `check-internal-ip-leak` 通过
- 真实浏览器验收（Playwright + 隔离 `vite preview` Chromium）：验证 `AnomalyDashboard` 包名抽屉 `uvlo` 明细直显 `供电/环境` 徽章与 `低电欠压断电（uvlo pwroff / Sudden momentary power loss）` 摘要、验证 `LogEventsCard` 表格行内摘要直显、`1440×900` 与 `1280×800` `docOverflow === 0` 且零 `pageerror`，并审阅两张截图微调了表格摘要列宽防挤压。
- Required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）：pending，待 GitHub Actions 完成。

## Revisit

- 部署并完成 Agent 热更新后，验证展锐专项 `patrol_fail` 退出时 `unisoc_reconciler_final_sweep_tick` 的实际耗时与捕获率。
