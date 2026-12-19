# 收口 DEDUP_FIRST 双平台（MTK/UNISOC）三处结构性隔离缺口

Status: implemented
Class: bug-fix
Refs: #4529

## Decision

在 MTK 与展锐双平台均已开启 `DEDUP_FIRST` 全量放量的背景下，按第一性原理收口三处隐藏的跨平台耦合与不对称防线，消除隐式前提：

1. **事实轮次 `scan_now` 显式携带单平台归属，禁止 MTK 轮次穿透展锐分支**：
   - 控制面 `backend/services/plan_run_scan_scope.py`（`build_scan_now_payload`）对所有带 `fact_round_id` 的轮次一律显式输出 `payload["platform"] = target_platform`（包含 `"mtk"`，不再对 MTK 省略该键；已核验全网存量旧 Agent 的 `control_handler` 按 `("fact_round_id", "spill_inputs")` 白名单抽取参数，100% 向后兼容）。
   - Agent 侧 `backend/agent/scan_runner.py`（`_execute_job`）在 `job.fact_round_id is not None` 且 `platform is None` 时强制归一为 `"mtk"`（与 `round_report_dir(..., norm_platform or "mtk")` 契约一致），彻底消除 MTK 新链每轮扫完后穿透进 `UnisocScanRunner` 分支并对全部 MTK 串号执行无谓 `adb getprop` 探测的问题。
2. **`ScanRunner` 入队合并键纳入 `platform`**：
   - `ScanRunner.enqueue_scan_now` 与 `_worker_loop` 延迟重入队列键由 `(plan_run_id, fact_round_id)` 改为 `(plan_run_id, fact_round_id, platform)`，防止同 run 不同平台指令在队列中互相覆盖。
3. **MTK 与 UNISOC 入库自动上送拦截对称化**：
   - `backend/services/agent_device_log_events.py`（`_should_suppress_auto_upload`）由仅判 `UNIVIEW/unisoc` 泛化为同时覆盖 `mtk` 与 `unisoc` 的已固化 `DEDUP_FIRST` 及获批候选分区。
   - `backend/services/device_log_event.py`（`resolve_initial_upload_state`）在 `suppress_auto_upload=True` 时对误传 `UPLOAD_PENDING` 一律压回 `LOCAL`，使 MTK 不再隐式依赖外部环境变量 `STP_EVENT_UPLOADER_CONTINUOUS=0` 才守住逐层筛选不变量。

## Alternatives

- **方案甲（仅改控制面 `build_scan_now_payload`，不动 Agent）**：否决。若未来控制面回滚或重放历史不带 `platform` 的 `fact_round_id` 载荷，Agent 侧仍会穿透到展锐分支；两端对称收紧才满足防御纵深。
- **方案乙（保持 MTK 依赖 `STP_EVENT_UPLOADER_CONTINUOUS=0` 与 `upload_task` 过滤）**：否决。属隐式配置前置而非代码不变量，一旦某台主机或环境误改变量即可绕过 `DEDUP_FIRST` 产生全量上送回退。

## Verification

- Agent 扫描隔离与队列键单测：`scripts/run_pytest.py backend/agent/tests/test_scan_runner.py backend/agent/tests/test_unisoc_offline_scan_dedup_first.py backend/agent/tests/test_unisoc_scan_runner.py -q`
- 控制面载荷与对称拦截单测：`scripts/run_pytest.py backend/tests/services/test_plan_run_scan_scope.py backend/tests/services/test_device_log_event_uniview_upload_1956.py backend/tests/services/test_b21_unisoc_dedup_first.py -q`
- 后端/仓库静态门禁：`ruff`、`compileall`、`layering`、`gov-surface`、`ip-leak`、`invariant-diff`、`inner-imports`、`god-files`、`sync-db-ratchet`、`pollution`。

## Revisit

- 待后续进入 ADR-0062 §9.2 阶段 D 下线 `CURRENT` 旧链时，可一并清理 `platform=None` 的双平台旧链兼容分支。
