# 修复 device_return/device_retirement I3/I5 缺陷并补强租约形式化模型保真度（Refs #4610）

Status: implemented
Class: bug-fix

## Decision

针对 `#4610` 第 1 项证实的两处生产代码缺陷及 `#4594` 形式化模型盲区，在同 PR 内同步修复真源代码并升级形式化模型，使模型能够直接复现修前缺陷（红）并验证修后基线（绿）：

1. **修复 I5 缺陷（`backend/services/device_return.py`）**：
   - `_acquire_debt_lease_sync` 与 `_acquire_debt_lease_async` 改为先检查 `_active_lease_{sync,async}`，仅在确认无既有 ACTIVE 租约后再推进 `device.lease_generation`；
   - 将 `_bump_generation` + `DeviceLease` 写入与 `flush()` 包进 savepoint（`begin_nested()`），避免并发 `IntegrityError` 留下孤儿代次推进或污染外层事务；
   - 保持 `Job → Device → Lease` 锁序不变（所有调用方进入前均已持 `Device FOR UPDATE` 行锁）。
2. **修复 I3 缺陷（`backend/services/device_retirement.py`）**：
   - `unretire_device` 在清除 `retired_at` 之前检查：若设备存在未关闭归还欠账（`open_debts_for_device_sync`）且 `device.host_id` 为空（`DeviceLease.host_id` 为 `NOT NULL` 外键，无法重建欠账租约），直接抛出 `409 Conflict` 拒绝解除退役，杜绝带欠账设备在无租约保护下恢复在役；无欠账设备不受影响。
3. **升级形式化模型保真度（`tools/dev/verify_device_lease_model.py` 与 `tests/test_device_lease_formal_model.py`）**：
   - 消除 `I6` 重言式：`emergency_release_job_lease` 在正常路径下真实参与终态 JOB 释放转移，并对 `DEBT` 租约走显式拒绝路径；
   - 纳入 `has_host`（`host_id=None` 解绑/重绑）、`SCRIPT` 非欠账租约、租约过期回收（`reconcile_expired_job_lease`）与 `init_stock_debt` 转移；
   - 故障注入扩充至 7 组，新增 `drop_unretire_host_id_guard`（命中 `I3`）与 `bump_gen_before_active_lease_check`（命中 `I5`），精确复刻 `#4610` 修前的两处真实代码缺陷。
4. **新增纯隔离业务回归单测**：`backend/tests/services/test_device_return_acquire_debt_lease_4610.py`（6 个用例覆盖 sync/async 先查后自增、savepoint 回滚、无宿主欠账拒复役及无欠账放行）。

## Alternatives

- **为允许无宿主欠账设备复役而把 `device_leases.host_id` 改为可空**：否决——违反既有「`host_id` 必须是设备真实宿主、不得虚构平台宿主」的架构约束且需生产库表结构迁移；先重新接入宿主机或人工放行欠账后再解除退役更安全、零迁移风险。

## Verification

- `./scripts/project_python.sh tools/dev/verify_device_lease_model.py --self-test` → **`[OK] self-test 通过：基线穷举 644 状态 / 2300 转移零违例，7 组故障注入均命中预期不变量`**（其中 `drop_unretire_host_id_guard` 4 步命中 `I3`，`bump_gen_before_active_lease_check` 2 步命中 `I5`）
- `./scripts/project_python.sh scripts/run_pytest.py backend/tests/services/test_device_return_acquire_debt_lease_4610.py tests/test_device_lease_formal_model.py tests/test_api_4xx_advice_has_real_exit.py tests/test_source_scan_anchor_ratchet.py -q` → **26 passed**
- `./scripts/project_python.sh tools/dev/check-internal-ip-leak.py` → 通过（4919 个文件无真实内网主机地址）
- `./scripts/project_python.sh scripts/run_gates.py check:quick` → **`[OK] check:quick (19 gates)`**（worktree 未配 `DATABASE_URL`，`schema-at-head` 按契约 WARN 跳过）
- pending：PR required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）及 PG 锁序/欠账集成套件（`pr-backend-tests-informational`）

## Revisit

- 待本 PR 合入后，按需把 `tools/dev/verify_device_lease_model.py` 的 `SYNC_COMMIT` 保持与真源同步；
- `#4610` 第 3 项（`TESTING=1` 下 `job_terminalization.py` 单飞取消竞态）属独立模块，留待单独修复 PR 处理（本 PR 使用 `Refs #4610` 不提前关单）。
