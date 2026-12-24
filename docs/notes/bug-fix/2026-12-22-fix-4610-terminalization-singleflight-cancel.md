# 修复 TESTING=1 内联聚合单飞在 CancelledError 下的并发与线性化竞态（Closes #4610）

Status: implemented
Class: bug-fix

## Decision

针对 `#4610` 第 3 项证实的 `TESTING=1` 内联聚合单飞取消竞态，重构 `backend/services/job_terminalization.py::_drain_plan_run_inline_coalesced`：

- **根因**：原实现直接在 leader 协程内 `await asyncio.to_thread(drain_plan_run_aggregation_sync, plan_run_id)`。当 leader 协程收到 `asyncio.CancelledError` 时，底层已启动的同步线程继续运行，但 leader 的 `finally` 立即推进 `gate.finished_epoch`、将 `gate.running` 置 `False` 并释放 `current_fut`——导致同轮等待者提前返回（破坏线性化），且后续调用者立即再起第二条同步排空线程（实测 `max_inflight == 2`，破坏单飞）。
- **修法**：新增 `_start_inline_drain_task`，将 `asyncio.to_thread` 的执行与 `gate` 状态收尾放进独立于单个调用者生命周期的后台 `asyncio.Task`（`gate.current_task`），全部调用方统一经 `await asyncio.shield(task)` 等待：
  - 单个调用方被取消时仅退出自身等待，`gate.running` 保持 `True` 且 `finished_epoch` 不提前推进，严格保证 `max_inflight == 1` 与线性一致性；
  - 后台 `Task` 在同步线程真正完成（或捕获并记录常规 `Exception`）后才推进 `finished_epoch`、重置 `running` 并在 `waiters == 0` 时自动从 `_INLINE_DRAIN_GATES` 回收 `gate`（零内存泄漏）。
- **验证回归**：新增 `backend/tests/services/test_job_terminalization_singleflight_4610.py`（修前 2 例确定性失败复现缺陷，修后全绿）。

## Alternatives

- **在 leader 协程内仅屏蔽 `CancelledError` 直到同步线程结束**：否决——会令被取消的调用方在同步排空结束前无法及时响应取消，违背 asyncio 取消语义；改由独立 `Task` + `asyncio.shield` 可同时做到「调用方立刻响应取消」与「底层单飞不破坏」。

## Verification

- 修前负向证伪：未修复 `job_terminalization.py` 时运行 `backend/tests/services/test_job_terminalization_singleflight_4610.py` → **2 failed**（精确复现 leader 取消后 follower 提前完成并发双飞及 gate 提前弹出）
- 修后验证：`DATABASE_URL='postgresql+psycopg://test:test@127.0.0.1:5432/test_unused' ./scripts/project_python.sh scripts/run_pytest.py backend/tests/services/test_job_terminalization_singleflight_4610.py tests/test_plan_run_finalization_structure_3299.py tests/test_cross_package_import_symbols.py -q` → **14 passed**
- `./scripts/project_python.sh tools/dev/check-internal-ip-leak.py` → 通过（4933 个文件无真实内网主机地址）
- `./scripts/project_python.sh scripts/run_gates.py check:quick` → **`[OK] check:quick (19 gates)`**（worktree 未配 `DATABASE_URL`，`schema-at-head` 按契约 WARN 跳过）
- pending：PR required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）及 `pr-backend-tests-informational`

## Revisit

- 生产路径走 SAQ `key="agg:{plan_run_id}"` 去重不受影响；若未来 `TESTING=1` 也切为独立进程内聚合 worker，则本 `_InlineDrainGate` 可整体退役。
