---
name: verify-device-lease-model
description: 设备租约、归还欠账与退役/复役并发状态机的形式化模型复核 SOP（改动 lease_manager / device_return / device_retirement / emergency_release 时人工显式调用）。
disable-model-invocation: true
---

# 设备租约与归还欠账并发状态机形式化复核 SOP

> 适用条件：修改以下任一文件或其状态转移、租约锁/代次、欠账清偿/放行/退役逻辑时执行：
> - `backend/services/lease_manager.py`（`acquire_lease`）
> - `backend/services/device_lease_emergency_release.py`（`release_terminal_job_lease`）
> - `backend/services/device_return.py`（`handle_job_lease_release_sync`、`_acquire_debt_lease_sync`、`apply_discharge_sync`、`apply_override_sync`、`apply_late_confirmed_sync`、`init_device_return_sync`、`release_debt_lease_for_retirement_sync`、`restore_debt_lease_on_unretire_sync`）
> - `backend/services/device_retirement.py`（`retire_device`、`unretire_device`）
>
> 模型入口：`tools/dev/verify_device_lease_model.py`（零外部依赖 BFS 显式状态空间模型检查器）。
> 同步基线：`SYNC_COMMIT` 见 `tools/dev/verify_device_lease_model.py` 文件头。

## 0. 验证边界与 6 条不变量（人类可读）

有界范围：单设备、2 个义务族（`f1` / `f2`）、最多 2 轮 Job、最大 `lease_generation = 5`，在单设备行锁事务原语下穷举全部并发交错顺序（含 `JOB` / `SCRIPT` / `DEBT` 租约、租约过期回收、stock 欠账初始化、`emergency_release` 终态释放、`host_id` 解绑/重绑与退役/复役）。本模型**不覆盖**跨多设备死锁锁序（由 `tests/test_lock_order_pr_path_contract.py` 锚定的 10 份锁序测试覆盖）、USB-Net 独立会话表（`device_network_session`）与数据库隔离级细节。

| ID | 不变量 | 破防后的线上后果 |
|---|---|---|
| `I1` | 租约字段与单设备至多 1 条 `ACTIVE` 租约一致 | 同一设备同时存在双占用或字段脏态 |
| `I2` | 已退役设备不得持有任何 `ACTIVE` 租约 | 已退役设备继续被占用或被新 PlanRun 选中 |
| `I3` | 在役且有未关闭欠账时不得处于无租约状态 | 脏设备裸奔，新 PlanRun 可直接抢占未归还设备 |
| `I4` | 全部欠账关闭后不得残留 `MAINTENANCE` 欠账租约 | 设备被幽灵欠账永久锁死，无法复用 |
| `I5` | `lease_generation` 单调递增，历史旧 `fencing_token` 不得通过清偿校验 | 延迟到达的旧 Agent 回调误关闭新轮次欠账或释放新租约 |
| `I6` | 紧急释放接口不得释放 `MAINTENANCE` 欠账租约 | 管理员紧急释放绕过 ADR-0061 D5.4 欠账保护 |

## 1. 按顺序执行复核步骤

1. 检查自上次同步以来上述 4 个真源文件是否发生改动：
   ```bash
   SYNC=$(./scripts/project_python.sh -c 'from tools.dev.verify_device_lease_model import SYNC_COMMIT; print(SYNC_COMMIT)')
   git log --oneline "${SYNC}..HEAD" -- \
     backend/services/lease_manager.py \
     backend/services/device_lease_emergency_release.py \
     backend/services/device_return.py \
     backend/services/device_retirement.py
   ```
   预期：若输出为空，说明模型与当前代码处于已同步态；若非空，执行者必须先核对改动是否改变了状态转移或守卫条件。
2. 运行模型检查器基线与 5 组故障注入红/绿自证：
   ```bash
   ./scripts/project_python.sh tools/dev/verify_device_lease_model.py --self-test
   ./scripts/project_python.sh scripts/run_pytest.py tests/test_device_lease_formal_model.py -q
   ```
   预期：输出 `[OK] self-test 通过` 且 pytest 全部通过。
3. 如需直观审查状态转移全景，生成 Mermaid 抽象状态图：
   ```bash
   ./scripts/project_python.sh tools/dev/verify_device_lease_model.py --mermaid
   ```
   预期：输出合法 `stateDiagram-v2` 状态转移图。
> 警告：执行者不得为让检查通过而弱化 `I1–I6`，也不得在模型与代码不一致时更新 `SYNC_COMMIT`；前者会让检查失去判别力，后者会把未验证的模型标成已同步。

4. 如果本次业务改动修改了 4 个真源文件的状态转移语义，执行者必须按真实新代码同步修改 `tools/dev/verify_device_lease_model.py` 中的对应转换动作。
   预期：模型转换动作与新代码的状态转移及守卫条件一致。
5. 如果第 4 步修改了模型，执行者必须运行第 2 步的两条命令。
   预期：输出 `[OK] self-test 通过` 且 pytest 全部通过。
6. 如果第 5 步出现违例，执行者记录最短反例路径。
   预期：反例路径已记录且可复现。
7. 如果第 6 步记录了反例路径，执行者区分该违例是「模型写错」还是「业务代码缺陷」。
   预期：每条违例都有明确归因。
8. 如果第 7 步判定为「业务代码缺陷」，执行者必须先修改业务代码。
   预期：业务代码缺陷已修复。
9. 如果第 8 步修改了业务代码，执行者从第 1 步重新执行复核流程。
   预期：第 1 步输出为空（模型与已修代码同步），第 2 步全绿。
10. 如果模型与新代码一致且第 2 步全绿，执行者将 `SYNC_COMMIT` 更新为当前同步提交短 SHA。
    预期：模型与代码保持同步，所有故障注入变异体继续命中各自预期不变量。
