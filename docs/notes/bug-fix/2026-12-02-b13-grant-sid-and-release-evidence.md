# 修复 usbnet_grant session_id 类型与手动退网 evidence 缺失 mode（#4212 试点灰度发现）

Status: implemented
Class: bug-fix

日期：2026-12-02　基线：`origin/main@08363f7b1`　关联：#4212 B13 试点灰度

## Decision

1. **`sign_usbnet_grant` 统一将 `session_id` 签为字符串**：
   - 试点机真机执行 `usbnet-attach` 时，`stp_agent_priv.py:2459` 要求 `grant["session_id"]` 为匹配 `_USBNET_ID_RE` 的 `str`，而 `backend/services/network_grant.py:306` 原写入 `int(session_id)`，导致 `STP_AGENT_PRIV_ERROR: grant session_id invalid`。
   - 将 `network_grant.py::sign_usbnet_grant` 中的 `"session_id"` 改为 `str(int(session_id))`，并在 `backend/tests/services/test_b13_u1_network_supply.py` 增补用 `stp_agent_priv.verify_usbnet_grant` 端到端验签的跨契约单测。
2. **`teardown_usbnet_session` 返回补齐 `mode="disarm"`**：
   - 控制面 `/api/v1/agent/network-sessions/{id}/release-report` 对 `usb_net` 走 `probe_result_policy("usb_net", ...)` 复核，要求 `evidence["mode"]` 属于 `("probe", "disarm")`，而 `backend/agent/usb_net_manager.py::teardown_usbnet_session` 原先漏写 `"mode"`，导致手动释放回执返回 `422 UNVERIFIED_PROBE_RESULT (mode_missing)`。
   - 在 `teardown_usbnet_session()` 返回字典补齐 `"mode": "disarm"`，并在 `test_b13_u4_usb_net.py` 增加直通 `probe_result_policy("usb_net", ...)` 的回归验证。

## Alternatives

- 也可修改 `stp_agent_priv.py` 同时接受正整数 `session_id`，但该文件受 ADR-0037 D10 提权边界约束且需重新铺开全部主机 wrapper；由控制面签发字符串仅改一处即可零改动兼容已部署的 `stp-agent-priv`。

## Verification

- `scripts/run_pytest.py backend/agent/tests/test_b13_u4_usb_net.py backend/tests/services/test_b13_u1_network_supply.py backend/tests/services/test_b13_u2_network_return.py -q`：本回合运行确认；
- `ruff check`、`check_inner_imports.py`、`check_governance_surface.py --check --base origin/main`、`check-internal-ip-leak.py --check`、`lint-imports`：本回合运行确认。

## Revisit

- 合入并部署后，在试点机完成 `manual/enable` → `setup_network@1.0.0` → 出网与三层隔离 → `manual/release` 全链路实机闭环。
