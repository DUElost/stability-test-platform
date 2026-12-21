# B17 L2 实机修复：`converge_host_capabilities.yml` 纯数字 become 密码崩溃与 `hot-update` 能力终态回放缺失

Status: implemented
Class: bug-fix
Refs: #4392

## Decision

在批次 B17（`#4392`）首次真机 L2 金丝雀验收（`P532AA` 空闲主机）中，暴露了两处后端实机阻断缺陷：

1. **纯数字 `ansible_become_password` 触发 Ansible 2.19 `_AnsibleTaggedInt` 崩溃（`rc=2`）**：
   - `backend/services/host_capabilities.py` 的 `_build_ansible_inventory_file()` 将 `ansible_password` / `ansible_become_password` 无引号写入临时 `.ini` 清单，Ansible 2.19 INI 解析器会将纯数字值（甚至单引号包裹的纯数字）强转为 `_AnsibleTaggedInt`（同时含空格/`#`/引号的密码存在截断风险）；
   - `tools/ansible/playbooks/converge_host_capabilities.yml` 第 24 行写了 `(ansible_become_password | default('') | length) == 0`，缺少 `| string`（对照同仓 `update_agent.yml:100` 使用了 `| string | length`）。
2. **`hot-update` 触发的能力收敛终态回放缺失，导致前端 `HostOperationPanel` 卡死在 `进行中 1` 长达 900s**：
   - `POST /api/v1/hosts/{host_id}/hot-update` 在移交 `start_capability_runconsole` 后未写 `host_capability_converge_request` 审计（对照独立 `/capabilities/converge` 与 `/capabilities/{cap_id}/rollback` 均已落盘该审计）；
   - `GET /api/v1/hosts/{host_id}/capabilities/status` 在活动 RunConsole 结束清位后先判 `if request_row is None: return status="idle"`，忽略已落库的 `host_capability_converge` 终态审计，导致前端 `waitCapabilitiesTerminal()` 持续轮询空转直至 900s 超时；此外极快失败场景还存在 `outcome_row.timestamp < request_row.timestamp` 时误判 `lost` 的竞态。

采取最小双点修复：
- **`tools/ansible/playbooks/converge_host_capabilities.yml`**：将第 23–24 行的 `ansible_user` 与 `ansible_become_password` 显式经 `| string` 转换后再比对与求长度，确保即便直接针对传统 INI 清单调用 playbook 也不崩溃。
- **`backend/services/host_capabilities.py`**：将 `_build_ansible_inventory_file()` 改为输出 `0600` 权限的临时 `.json` 清单（`linux_hosts.hosts.<ip>`），在 Ansible 2.19 下精确保留纯数字与含空格/`#`/引号密码的 `str` 类型，并完整兼容 `group_vars/linux_hosts.yml` 加载。
- **`backend/api/routes/hosts.py`**：
  - `hot_update` 在能力 RunConsole 启动并移交维护窗口后补充写入 `host_capability_converge_request` 审计（含 `entry="hot_update"` 与 `console_run_id`）；
  - `host_capabilities_status` 在无活动运行回放审计时，当 `request_row is None` 但存在 `outcome_row`、或 `outcome_row` 与 `request_row` 的 `console_run_id` 精确一致（消除快失败时间戳竞态）、或 `outcome_row` 严格晚于 `request_row`（按 `(timestamp, id)` 比较）时，均直接回放终态，不再错误返回 `idle`/`lost`。
- **回归测试**：在 `backend/tests/services/test_b17_u2_host_capabilities.py` 与 `backend/tests/api/test_b17_u2_host_capabilities_api.py` 覆盖 JSON 清单纯数字/特殊字符密码、Ansible 真实解析、`hot-update` 能力收敛终态（成功/失败）回放、快失败时间戳竞态、无 request 历史 outcome 回放与真实 `lost` 分流。

## Alternatives

- **仅在 INI 清单给密码加单引号**：实测 `ansible-inventory [core 2.19.11]` 对 INI 中 `ansible_become_password='123456'` 仍解析为 `int`，无法根治；且 INI 对嵌套引号与 `#` 的转义边界脆弱。
- **仅改 playbook 加 `| string` 而不改清单格式**：虽可规避纯数字密码 `length` 报错，但含空格或 `#` 的密码在无引号 INI 中仍会截断或解析失败；改用 JSON 清单可一次性消除整类解析缺陷。
- **仅在前端 `HostOperationPanel` 信任 `LiveConsole` 的 `onTerminalStatus` 而不修 `/capabilities/status`**：前端专门等待 `/capabilities/status` 是为了确保 `on_after_release` 落库与维护窗口释放完成后才释放批处理槽；修好后端审计写路与读路回放才能保证控制面刷新/重连后状态同样一致。

## Verification

- `ansible-playbook --syntax-check playbooks/converge_host_capabilities.yml`：通过。
- `scripts/run_pytest.py backend/tests/services/test_b17_u2_host_capabilities.py backend/tests/api/test_b17_u2_host_capabilities_api.py backend/tests/services/test_b17_u1_host_gates.py tests/test_api_response_shape_contract.py`：**73 passed**（含纯数字 `"123456"` / `"000123"` 与含空格/`#`/引号密码经 `ansible-inventory [core 2.19.11]` 实测解析为 `str` 且加载 `group_vars/linux_hosts.yml`，以及 `hot-update` 能力收敛终态回放、快失败时间戳竞态、无 request 历史 outcome 回放与 `lost` 分流回归）。
- `scripts/run_gates.py check:quick`：**17/17 gates PASS**。
- `tools/dev/check-internal-ip-leak.py`：通过（4690 个文件无真实内网主机地址）。
- 远端 6 项 required CI：待最新推送提交完成后观察。

## Revisit

- 本 PR 合入并随新 release bundle 部署上线后，继续在 `P532AA` 金丝雀靶机复跑 `#4392` 完整 L2/L4 闭环（策略收敛 → 新心跳确认 → `/devices` USB 供网开闭 → 受控回退 → 恢复禁用态）。
