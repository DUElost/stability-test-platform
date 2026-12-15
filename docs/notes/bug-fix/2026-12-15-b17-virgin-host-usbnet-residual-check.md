# B17 L2 实机修复：存量旧 wrapper 与未建 `/etc/stp-usbnet.conf` 空白主机 `usb_net` 残余核验死锁

Status: implemented
Class: bug-fix
Refs: #4392

## Decision

在批次 B17（`#4392`）对空白 MTK 主机（存量旧版 `stp-agent-priv`，无 `/etc/stp-usbnet.conf`，无 `dnsmasq-base`/`iptables`）首次开启 `usb_net` 的真机金丝雀验证中，发现一个会导致所有未启过 `usb_net` 的存量主机无法自助开通的引导死锁：

1. `tools/ansible/playbooks/converge_host_capabilities.yml:197`（`Read-only residual check before usb_net configuration change`）执行顺序位于升级 `stp-agent-priv`（line 235）与下发 `/etc/stp-usbnet.conf`（line 255）之前，但其直接调用 `stp-agent-priv usbnet-status` 且仅豁免 `STP_USBNET_DISABLED`：
   - 对旧版 `stp-agent-priv`（无 `usbnet-status` 子命令），调用直接以 `rc=2`（`invalid choice: 'usbnet-status'`）中止 playbook，永远无法到达第 235 行升级 wrapper；
   - 即便升级了新版 `stp-agent-priv`，在空白主机尚未生成 `/etc/stp-usbnet.conf` 时，`_load_usbnet_conf()` 报 `STP_AGENT_PRIV_ERROR: cannot open usbnet config /etc/stp-usbnet.conf: [Errno 2] No such file or directory`（而非 `STP_USBNET_DISABLED`），同样触发失败。
2. `backend/services/host_capabilities.py` 的 `_REMOTE_USBNET_IDLE_STRUCTURED_PROBE`（供 `verify_usbnet_host_idle_readonly` 调用）存在同源盲区。

采取最小安全修复（严格保持 ADR-0071 §4.2 fail-closed 语义，零改动 `backend/agent/**`）：
- **`tools/ansible/playbooks/converge_host_capabilities.yml`**：
  - 在只读残余核验中补充检查 `/run/stp-agent-priv/usbnet-bindings.json`（特权 wrapper 运行期绑定台账），即使配置被带外删除仍能 fail-closed 拦截残余绑定；
  - 调用 `usbnet-status` 前先只读执行 `[priv, "capabilities"]`：仅当 `rc == 0` 且明确不含 `usbnet-status`（存量旧版 wrapper）时跳过 `usbnet-status`；
  - 若 `usbnet-status` 返回非零，除既有 `STP_USBNET_DISABLED` 外，仅在 `/etc/stp-usbnet.conf` 确实不存在且报错为缺少该配置文件时视为空白主机放行；其余一切错误（sudo 失败、权限异常、配置损坏、活跃绑定）仍严格 fail-closed。
- **`backend/services/host_capabilities.py`**：在 `_REMOTE_USBNET_IDLE_STRUCTURED_PROBE` 同步上述两项空白主机判定，保持控制面只读探针与 playbook 口径一致。
- **`backend/tests/services/test_b17_u2_host_capabilities.py`**：新增真实子进程回归测试，覆盖旧 wrapper 缺 `usbnet-status`、新 wrapper 缺 `/etc/stp-usbnet.conf`、未知错误 fail-closed（`probe_failed`）及存在 `active_bindings`（`residual_detected`）四条分支。

## Alternatives

- **把 `priv_wrapper.yml` 挪到残余核验之前**：虽可解决旧 wrapper 问题，但（a）违背 ADR-0071「任何远端写动作前先只读核验空闲」纪律，（b）仍无法解决空白主机缺少 `/etc/stp-usbnet.conf` 时 `usbnet-status` 报 `ENOENT` 的问题。
- **修改 `backend/agent/stp_agent_priv.py` 让缺配置时返回 `STP_USBNET_DISABLED`**：会改动 `backend/agent/**` 并改变全 fleet `agent-code` 摘要，且无法解救远端尚未升级的旧版 `stp-agent-priv`；在控制面 playbook 与只读探针中兼容引导态是零 fleet 扰动的最小方案。

## Verification

- `ansible-playbook --syntax-check playbooks/converge_host_capabilities.yml`：PASS。
- `scripts/run_pytest.py backend/tests/services/test_b17_u2_host_capabilities.py backend/tests/api/test_b17_u2_host_capabilities_api.py backend/tests/services/test_b17_u1_host_gates.py`：**59 passed**；修正单测 `PATH` 环境变量扫描后重跑 `test_b17_u2_host_capabilities.py`：**10 passed**（真实子进程覆盖旧 wrapper 缺 `usbnet-status`、空白主机缺 `/etc/stp-usbnet.conf`、未知错误 `probe_failed` 与活跃绑定 `residual_detected` 四条分支）。
- `check:quick` 门禁：`schema-at-head`、`env-inventory`（356 键）、`ruff`、`eslint`、`tsc`、`compileall`、`layering`、`orphan-models`、`gov-surface`、`ai-work`、`god-files`、`inner-imports`、`tool-contract-fixture`、`tool-manifest`、`transitions`、`proto-drift`、`sync-db-ratchet` **17/17 PASS**，`tools/dev/check-internal-ip-leak.py` **PASS**（本机共享 `frontend/node_modules` 未含 `openapi-typescript`，`knip` 与 `openapi-drift --require-ts` 留待远端 CI `npm ci` 环境核验；本 PR 未改动前端与 API Schema）。
- 远端 6 项 required CI：待 PR 推送后观察。

## Revisit

- 本 PR 合入并部署上线后，立即在指定空闲 MTK 主机（551 项目设备）完成 `usb_net` 空白主机开通收敛、`/devices` 开启供网、线下稳定性和连通性测试、`/devices` 零残留关闭并收口关闭 `#4392`。
