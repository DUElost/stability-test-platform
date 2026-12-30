# U4 `ABORT_LOCAL(reason=abort_requested)` 归因与 P07 可选触发参数

Status: implemented
Class: testing

[总方案 #4525](https://github.com/DUElost/stability-test-platform/issues/4525) · [现场验收 #4548](https://github.com/DUElost/stability-test-platform/issues/4548) · [独立复核结论](https://github.com/DUElost/stability-test-platform/issues/4548#issuecomment-8176907459) · [来源统一 #4638](2026-12-23-stp-selftest-abort-source.md) · [字段与命令](../../../tools/stp_selftest/runner/README.md#p07-普通中止与原设备再认领)

## Decision

在 U5（`#4548`）现场执行 P07 2/2（单台第二次重启在途）时，周期 `recovery_sync` 在正常中止收尾期间命中服务端持久中止意图，按现有产品协议返回 `ABORT_LOCAL(reason=abort_requested)`，Agent `recovery_executor` 记录 `recovery_abort_local_deferred_cleanup job=<id> reason=abort_requested`。旧版 `diagnostics.py` 丢弃了 `reason` 字段，且 `evidence.py` 与 `abort.py` 将所有 `ABORT_LOCAL` 一律判为 `abort_source_conflict`；同时 P07 2/2 的触发时序依赖仓库外临时补丁。

本次仅改动 U4 测试运行器与单测，不修改产品代码、发布脚本、生产模板或时间预算：

1. **受控投影 `ABORT_LOCAL` `reason`（`diagnostics.py`、`evidence.py`）**：
   - `diagnostics.py` 解析 `recovery_executor` 的 `recovery_abort_local` 与 `recovery_abort_local_deferred_cleanup` 时捕获紧随 `job=<id>` 的可选 `reason=<val>`；仅当值精确等于 `abort_requested` 时投影为 `reason="abort_requested"`，其他非空值统一折算为 `other`（不导出自由文本），缺省时不写 `reason`。
   - `evidence.py` 的 `Signal` 按 `kind` 严格约束 `reason`：`ABORT_LOCAL` 仅在非 `patrol_decision` 时允许 `None` / `"abort_requested"` / `"other"`，`patrol_decision=True` 禁止携带 `reason`；`teardown` 与 `terminal_reason` 维持原有允许集合不变。
2. **严格配对的普通中止兜底归因（`evidence.py`、`abort.py`）**：
   - 新增公共判定函数 `is_ordinary_abort_recovery(event, *, acknowledged, controls)`，仅当同一 Job 同时满足 `kind=="ABORT_LOCAL"`、非 `patrol_decision`、`reason=="abort_requested"`、`runner_acknowledged==True`、存在 `control_abort` 且全部 `control_abort` 均为 `requested=True` 且 `force=False` 时返回 `True`。
   - 在现代轮次中，`abort.py` 额外核验该 `ABORT_LOCAL` 时间戳不早于本轮 `abort_request`（保留 1ms 日志截断容差）且未超出轮次时长；早于请求仍判 `FAIL abort_source_conflict`，缺失或越界时钟判 `UNVERIFIED abort_clock`。
   - 所有缺少 `reason`（含历史归档）、`reason="other"`、`patrol_decision=True`、无 `control_abort`、`requested=False`、`force=True`、未确认归属、并存其他 `ABORT_LOCAL`/`CLEANUP`/`lease_invalid` 的情况均保持 fail-closed（`FAIL abort_source_conflict`）。原始 `ABORT_LOCAL` 事件与 `actions` 字段完整保留，不隐匿观测。
3. **P07 可选触发参数入 schema（`scenario.py`、`execute.py`）**：
   - 在 `Scenario` 新增可选字段 `abort_after_accepted: int | None = Field(default=None, ge=1, le=3)`，仅允许在 `case == "abort"` 时配置（非 `abort` 场景抛出 `unexpected_abort_trigger`）。
   - `execute.py` 抽取 `should_abort()`：未配置该字段时保持既有行为；配置为 `N` 时要求同一设备既已确认有效重启，且事件流中该设备的 `reboot_accepted` 累计达到 `N` 次后再发送普通中止，以消除仓库外触发补丁。
   - 通过 Pydantic v2 `@model_serializer(mode="wrap")` 在 `abort_after_accepted is None` 时从 `model_dump()` 省略该键，确保历史归档的 `config_sha256` 与 `timing.requested` 零破坏兼容；显式设置时纳入 `config_sha256` 与 `scenario_drift` 校验。

## Alternatives

- **放宽所有 `recovery_executor` 的 `ABORT_LOCAL`**：会掩盖 `host_retired`、`no_active_lease`、`lease_not_active`、`recovery_ownership_mismatch` 等真实恢复冲突，且会让历史缺 `reason` 归档回溯误判通过，违反 fail-closed 原则，因此不采用。
- **修改产品侧跳过 `recovery_sync` 对持久中止意图的 `ABORT_LOCAL` 派发**：`backend/services/agent_recovery.py` 的持久中止意图是 `#990` 的可靠兜底设计，防止 Socket.IO 丢消息导致中止遗漏；问题在测试判定器过度归类，不改产品逻辑。
- **在 `model_dump()` 中始终输出 `"abort_after_accepted": null`**：会改变所有历史归档的 `Scenario.fingerprint()` 并触发 `config_digest` / `scenario_drift` 失败，因此采用未设置时省略序列化键的向后兼容做法。

## Verification

- 目标 pytest（cgroup 内存限额 6 GiB、禁 swap）：
  ```bash
  ./scripts/project_python.sh -B scripts/run_pytest.py \
    tests/test_stp_selftest_abort.py tests/test_stp_selftest_evidence.py \
    tests/test_stp_selftest_runner.py tests/test_stp_selftest_timing.py \
    tests/test_stp_selftest_terminal_audit.py tests/test_inner_import_ratchet.py \
    -q -p no:cacheprovider --tb=short
  ```
  结果：235 passed。新增正反例覆盖：`recovery_abort_local_deferred_cleanup` / `recovery_abort_local` 的 `reason=abort_requested`、`other`、自由文本脱敏与缺省解析；`Signal` 跨类型 `reason` 拒绝；正例（含 `reclaim.can_reclaim` 与 `replay --reclaim` 返回 0）；10 项反例（缺 `reason`、`other`、`patrol_decision`、缺 `control_abort`、`requested=False`、`force=True`、未确认归属、混入其他 `ABORT_LOCAL`、早于请求时钟、超出轮次时钟）；`abort_after_accepted` 参数边界、历史指纹不变性及等第 2 次 `reboot_accepted` 才发中止的执行器单测。
- 历史 U5 归档副本离线双重复判：对本地只读 U5 验收包中的全部 15 个 `u4-*` 目录（16 个 PlanRun）做临时副本离线 `replay` 两次，全部逐字节一致且无 `config_digest` / `scenario_drift` 回归；其中 `u4-p07-abort-single-2`（归档不含 `reason`）保持 `FAIL abort_source_conflict`（退出码 1）；在临时副本上仅对 `ABORT_LOCAL` 补写 `reason="abort_requested"` 并重算单轮摘要后，联合 `replay --reclaim` 返回 0（`PASS`，`source=runner_abort`，`reclaim=PASS`）。临时解压目录在验证后立即删除。
- 静态与门禁检查：
  - `./scripts/project_python.sh -B tools/dev/check-internal-ip-leak.py --check`：通过（5125 个文件无真实内网主机地址）。
  - `./scripts/project_python.sh -B scripts/run_gates.py check:quick`：19 gates 全部通过（`schema-at-head` 因未配置 `DATABASE_URL` WARN 跳过，其余 18 项实跑绿）。
  - `git diff --check`：通过（零空白/格式问题）。

本次未连接预演机、未执行现场 P07 2/2 补验；U5 定点补验与独立复核留待本 PR 经独立复核合入后按 `#4548` 流程开展。

## Revisit

若后续产品侧新增其他属于普通中止兜底的 `recovery_executor` 原因码，或 `recovery_abort_local*` 日志格式变更，需同步更新 `diagnostics.py`、`evidence.py`、`abort.py` 与对应单测。待本 PR 合入并在预演机完成 P07 2/2 定点补验（留存脱敏原始 Agent 日志并经独立复核确认）后，再评估 `#4548` 收口。
