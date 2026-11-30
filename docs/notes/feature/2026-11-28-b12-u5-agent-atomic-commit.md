# B12-U5：Agent 临界区仲裁、VBUS 冻结、护盾心跳与停机 CAS

Status: implemented
Class: feature

## Decision

落地 ADR-0065 阶段 3 单元 U5（`#4206` v2.0）Agent 侧，并在 U4b（PR #4256）合入后一次性闭合第 1 轮复核 B1–B10：

1. **递达证明（B1/B3）**：`grant_sent` / 本地 `granted` / 护盾心跳仅在 UDS `sendall` 成功后翻转；未写出字节且 `script_exited=True` 时携 `grant_never_dispatched` + `non_delivery_reason` 调 U4b `cancel-pre-registration`；写失败/半写/递达不明严禁伪报撤销。
2. **真实派发与环境（B2）**：直接消费 U4b 下发的 `atomic_group` / `skip_satisfies_delivery`；协商后向脚本同时注入 `STP_CRITICAL_SECTION_SOCK` + `STP_CRITICAL_SECTION_REQUIRED=1`；VBUS 二层冻结展开 `device_return` 逐专项 `return_check.<family>`（脚本名/版本/超时/重试预算）。
3. **UDS / 余量（B4）**：`\n` 定界完整帧；复用 grant 校验 `request_id`；激活回包缺租约/宿主余量或扣 RTT 后不足一律 deny。
4. **排空 / 退保 / 证据（B5）**：`JobRunnerState.is_aborted` 不再把普通 abort 当成失租；`atomic_group` 自然完成后 `release_protection`；`skip_satisfies_delivery` 无版本实证按 FAILED；`/complete` 附 `atomic_group_evidence`。
5. **force teardown（B6）**：实时与 `ABORT_LOCAL(force=true)` 杀灭 teardown 活跃进程组并阻断后续 teardown 启动。
6. **心跳与 D_atomic（B7）**：护盾心跳绝对周期调度；临界区步骤 `stall=None`，截止动态读 `D_atomic`。
7. **终态 CAS（B8/B9）**：worker 重建 payload 保留原子字段；`/complete` 与 graceful_shutdown 的 atomic/disarm outbox 均串 CAS，败方不 POST/不写冲突 outbox。
8. **能力词表（B10）**：`AGENT_CAPABILITIES` 五项，同步 `test_shadow_scan_capability_4044.py`。

### 偏离说明（IPC 协议，供 U6 消费）

- **传输**：`AF_UNIX` `SOCK_STREAM`；路径由 Agent 创建并经 `STP_CRITICAL_SECTION_SOCK` 注入；协商后同时设 `STP_CRITICAL_SECTION_REQUIRED=1`。
- **帧**：UTF-8 JSON 单行 + `\n`；EOF 前无 `\n` 半帧不得视为 grant。
- **脚本 → Agent**：`{"op":"enter","request_id":"...","min_critical_section_seconds":N,"step_key":"...","step_timeout_seconds":N?}`；硬件完成后 `{"op":"exit","request_id":"..."}`。
- **Agent → 脚本**：`{"op":"grant","request_id":"...","D_atomic":epoch,"permit_id":"..."}` 或 `{"op":"deny","request_id":"...","reason":"..."}`。
- **不变量**：未收到 `grant` 前不得写硬件；deny / 超时 / 断连一律失败退出；递达不明保留控制面 `granted` 与 `flash_integrity` 欠账。

## Alternatives

- **stdio 旁路协议**：与现有 stdout JSON 结果契约冲突风险高，否决。
- **仅 stderr 单向打点**：ADR-0065 D3.15 明确禁止；必须同步 grant。

## Verification

```bash
./scripts/project_python.sh scripts/run_pytest.py \
  backend/agent/tests/test_b12_u5_critical_section_4206.py \
  backend/agent/tests/test_vbus_init_check_order_3892.py \
  backend/agent/tests/test_graceful_shutdown_736.py \
  backend/agent/tests/test_pipeline_engine_process_group.py \
  backend/agent/tests/test_capabilities_4044.py \
  backend/tests/services/test_shadow_scan_capability_4044.py::test_server_and_client_read_the_same_capability_constant \
  -q
./scripts/project_python.sh scripts/run_gates.py check:quick
```

## Revisit

- U6 刷机脚本接入 `STP_CRITICAL_SECTION_SOCK` / `REQUIRED=1` enter/exit，并在 `capabilities.json` 声明 `critical_section_guard`（不得硬阻 `atomic_commit`）。
- 第 2 轮独立复核（本单元必须复核，保持 Draft）。
