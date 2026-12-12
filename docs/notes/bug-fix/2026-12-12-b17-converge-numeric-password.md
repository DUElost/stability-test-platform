# B17 L2 实机修复：`converge_host_capabilities.yml` 纯数字 become 密码 `_AnsibleTaggedInt` 崩溃与 JSON 清单序列化

Status: implemented
Class: bug-fix
Refs: #4392

## Decision

在批次 B17（`#4392`）首次真机 L2 金丝雀验收（`P532AA` 空闲主机）中，执行 `converge_host_capabilities.yml` 第 1 个 task 时触发 Ansible 2.19 失败（`rc=2`）：
`The filter plugin 'ansible.builtin.length' failed: object of type '_AnsibleTaggedInt' has no len()`。

根因由两处耦合形成：
1. `backend/services/host_capabilities.py` 的 `_build_ansible_inventory_file()` 将 `ansible_password` / `ansible_become_password` 无引号写入临时 `.ini` 清单，Ansible 2.19 INI 解析器会将纯数字值（甚至单引号包裹的纯数字）强转为 `_AnsibleTaggedInt`（同时含空格/`#`/引号的密码存在截断风险）；
2. `tools/ansible/playbooks/converge_host_capabilities.yml` 第 24 行写了 `(ansible_become_password | default('') | length) == 0`，缺少 `| string`（对照同仓 `update_agent.yml:100` 使用了 `| string | length`）。

采取双保险最小修复：
- **`tools/ansible/playbooks/converge_host_capabilities.yml`**：将第 23–24 行的 `ansible_user` 与 `ansible_become_password` 显式经 `| string` 转换后再比对与求长度，确保即便直接针对传统 INI 清单调用 playbook 也不崩溃。
- **`backend/services/host_capabilities.py`**：将 `_build_ansible_inventory_file()` 改为输出 `0600` 权限的临时 `.json` 清单（`linux_hosts.hosts.<ip>`），在 Ansible 2.19 下精确保留纯数字与含空格/`#`/引号密码的 `str` 类型，并完整兼容 `group_vars/linux_hosts.yml` 加载。
- **`backend/tests/services/test_b17_u2_host_capabilities.py`**：补充 playbook `| string | length` 守卫、`_build_ansible_inventory_file` 纯数字/特殊字符密码与 `0600` 权限单测，以及本机存在 `ansible-inventory` 时的真实解析与 `group_vars` 加载验证。

## Alternatives

- **仅在 INI 清单给密码加单引号**：实测 `ansible-inventory [core 2.19.11]` 对 INI 中 `ansible_become_password='123456'` 仍解析为 `int`，无法根治；且 INI 对嵌套引号与 `#` 的转义边界脆弱。
- **仅改 playbook 加 `| string` 而不改清单格式**：虽可规避纯数字密码 `length` 报错，但含空格或 `#` 的密码在无引号 INI 中仍会截断或解析失败；改用 JSON 清单可一次性消除整类解析缺陷。

## Verification

- `ansible-playbook --syntax-check playbooks/converge_host_capabilities.yml`：通过。
- `scripts/run_pytest.py backend/tests/services/test_b17_u2_host_capabilities.py backend/tests/api/test_b17_u2_host_capabilities_api.py backend/tests/services/test_b17_u1_host_gates.py`：**57 passed**（含纯数字 `"123456"` / `"000123"` 与含空格/`#`/引号密码经 `ansible-inventory [core 2.19.11]` 实测解析为 `str` 且正确加载 `group_vars/linux_hosts.yml`）。
- `scripts/run_gates.py check:quick`：**17/17 gates PASS**。
- 远端 6 项 required CI：待 PR 推送后观察。

## Revisit

- 本 PR 合入并随新 release bundle 部署上线后，继续在 `P532AA` 金丝雀靶机复跑 `#4392` 完整 L2/L4 闭环（策略收敛 → 新心跳确认 → `/devices` USB 供网开闭 → 受控回退 → 恢复禁用态）。
