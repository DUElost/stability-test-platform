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
  - 残余核验增加 `/run/stp-agent-priv` 与 `/run/stp-agent-priv/usbnet-bindings.json` 严格校验：`os.path.lexists` + `os.lstat` 拒绝 symlink/非常规文件，经 `O_NOFOLLOW` 读取 JSON 并强校验 `isinstance(pdata, dict)` 且 `isinstance(pdata.get("active_bindings"), dict)`（非 dict、null、损坏或非空绑定一律 `sys.exit(2)` fail-closed）；
  - 调用 `usbnet-status` 前先只读执行 `[priv, "capabilities"]`：仅当 `rc == 0` 且明确不含 `usbnet-status`（存量旧版 wrapper）时跳过 `usbnet-status`；`usbnet-status` 返回 `rc == 0` 时同样校验 `dict` 与 `active_bindings` 为 `list`；
  - 若 `usbnet-status` 返回非零，除既有 `STP_USBNET_DISABLED` 外，仅在 `/etc/stp-usbnet.conf` 确实不存在且报错精确包含 `cannot open usbnet config /etc/stp-usbnet.conf` 以及 `No such file or directory` / `Errno 2` 时放行（移除过宽的裸 `No such file or directory` 匹配，杜绝缺失 `STP_AGENT_PRIV_CONF` 或 `sudo` ENOENT 误放行）。
- **`backend/services/host_capabilities.py`**：
  - 在 `_REMOTE_USBNET_IDLE_STRUCTURED_PROBE` 同步收紧 `missing_conf` 精确匹配、补齐 `/run/stp-agent-priv` 校验（`os.geteuid() == 0` 同口径经 `O_NOFOLLOW` 校验 `usbnet-bindings.json`；非 root 若 `/run/stp-agent-priv` 已存在则禁止走 `missing_conf` 或旧 wrapper 豁免，直接 `probe_failed` fail-closed）；
  - 非 root 执行 `capabilities` 失败时补充 `sudo -n` 只读回退，兼容 `/etc/stp-agent-priv.conf` 权限收紧主机。
- **`backend/tests/services/test_b17_u2_host_capabilities.py`**：
  - 直接通过 `yaml.safe_load` 提取并子进程真实执行 `converge_host_capabilities.yml` 嵌入脚本，以及同步子进程测试 `_REMOTE_USBNET_IDLE_STRUCTURED_PROBE`（含模拟 root 与非 root、真实 `backend/agent/stp_agent_priv.py` 缺 `STP_AGENT_PRIV_CONF` 反例、无关 ENOENT、`conf` 存在伪造报错、`usbnet-bindings.json` 活跃/非 dict/null/悬空 symlink、目录 symlink 及非 root `priv_run_dir` 存在拦截），全部通过路径本地化执行，消除宿主机文件系统条件跳过。

## Alternatives

- **把 `priv_wrapper.yml` 挪到残余核验之前**：虽可解决旧 wrapper 问题，但（a）违背 ADR-0071「任何远端写动作前先只读核验空闲」纪律，（b）仍无法解决空白主机缺少 `/etc/stp-usbnet.conf` 时 `usbnet-status` 报 `ENOENT` 的问题。
- **修改 `backend/agent/stp_agent_priv.py` 让缺配置时返回 `STP_USBNET_DISABLED`**：会改动 `backend/agent/**` 并改变全 fleet `agent-code` 摘要，且无法解救远端尚未升级的旧版 `stp-agent-priv`；在控制面 playbook 与只读探针中兼容引导态是零 fleet 扰动的最小方案。

## Verification

- `ansible-playbook --syntax-check playbooks/converge_host_capabilities.yml`：PASS。
- `scripts/run_pytest.py backend/tests/services/test_b17_u2_host_capabilities.py backend/tests/api/test_b17_u2_host_capabilities_api.py backend/tests/services/test_b17_u1_host_gates.py`：**60 passed**（含 `test_playbook_usbnet_residual_check_subprocess_all_branches` 与 `test_host_capabilities_residual_probe_subprocess_all_branches`，零宿主机跳过）。
- `tools/dev/export_openapi.py --check`：PASS（live-backend 266 路径 / 524 Schemas 零漂移）。
- `check:quick` 门禁：`schema-at-head`、`env-inventory`（356 键）、`ruff`、`eslint`、`tsc`、`compileall`、`layering`、`orphan-models`、`gov-surface`、`ai-work`、`god-files`、`inner-imports`、`tool-contract-fixture`、`tool-manifest`、`transitions`、`proto-drift`、`sync-db-ratchet` **17/17 PASS**，`tools/dev/check-internal-ip-leak.py` **PASS**（本机共享 `frontend/node_modules` 未含 `openapi-typescript`，`knip` 与 `openapi-drift --require-ts` 留待远端 CI `npm ci` 环境核验；本 PR 未改动前端与 API Schema）。
- 远端 6 项 required CI：待第 2 轮提交推送后观察。

## Revisit

- 本 PR 合入并部署上线后，立即在指定空闲 MTK 主机（551 项目设备）完成 `usb_net` 空白主机开通收敛、`/devices` 开启供网、线下稳定性和连通性测试、`/devices` 零残留关闭并收口关闭 `#4392`。
