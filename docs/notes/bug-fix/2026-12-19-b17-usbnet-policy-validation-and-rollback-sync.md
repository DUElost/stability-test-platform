# B17 主机能力策略 `egress_profiles` 入口强校验与 `disabled -> enabled` 受控回退状态同步（PR 4）

Status: implemented
Class: bug-fix

关联批次载体：#4392（B17 统一主机能力前置收敛）、#4212（B13 USB 反向供网闭环）。
前置 PR：#4501（PR 1）、#4511（PR 2）、#4532（PR 3）。

## Decision

在二轮 A7 真机生命周期复验中，发现两处控制面能力策略缺陷，本 PR 在 [`backend/services/host_capabilities.py`](../../../backend/services/host_capabilities.py) 做最小根因收口并补齐契约对拍与 API 端到端单测：

1. **在 `PUT /api/v1/hosts/{id}/capabilities/usb_net/policy` 与 `prepare_capability_converge` 前置严格校验 `egress_profiles`**
   - 根因：控制面此前仅做 `dict(egress_profiles)` 透传，未按 [`backend/agent/stp_agent_priv.py`](../../../backend/agent/stp_agent_priv.py) 的 `USBNET_PROFILE_KEYS` 与 `_validate_usbnet_profile` 校验；非法键（如 `dns_servers` 而非 `upstream_dns`）、错误网桥名、非私网 CIDR 或非法 DNS/网关 IP 会被落库并写入远端 `/etc/stp-usbnet.conf`，致使 `stp-agent-priv usbnet-status` 报 `rc=2` 并反向阻塞后续收敛/回退。
   - 修复：新增 `_normalize_egress_profiles` 与 `_resolve_effective_egress_profiles`（缺失/空配置回落默认 `{"direct": ...}` 后同样执行 `allowed_egresses` 覆盖性校验，杜绝 `allowed_egresses` 含 `"vpn"` 且 `egress_profiles` 省略/为空时绕过校验导致远端报 `rc=2`），在 `upsert_host_capability_policy` 落库前及 `prepare_capability_converge`（`converge` 与 `rollback` 双分支）下发 Ansible 前按与 `stp_agent_priv.py` 同源规则校验出口键、字段白名单、固定网桥名、私网 CIDR（`/16..29` 且无主机位）、合法单播 IPv4 DNS/VPN 网关、`uplink_iface` 与 `local_dns_forward` 布尔类型，违规统一返回 `422 INVALID_EGRESS_PROFILES`；并新增对拍测试锁定 `_USBNET_PROFILE_KEYS` / `_USBNET_EGRESS_BRIDGE_NAME` / `_VALID_EGRESSES` 与 `stp_agent_priv.py` 严格一致。

2. **修复 `POST /api/v1/hosts/{id}/capabilities/usb_net/rollback` 在 `disabled -> enabled` 方向回退时未同步策略目标态导致心跳误报 `conflict`**
   - 根因：当主机从 `disabled_by_policy` 回退到变更前 `usbnet_enabled=true` 的快照时，Ansible 已将物理主机恢复为启用态并重启 Agent 上报 `usb_net`，但 `_persist_capability_run_outcome` 回调未同步将 DB 中 `policy.target_state` 及快照内策略字段（端口白名单、出口、最大设备数、`egress_profiles`、`target_digest`）恢复为 `"enabled"`，导致后续心跳命中 `target_state == "disabled" and reported` 分支被判为 `conflict`。
   - 修复：`_persist_capability_run_outcome` 在 `action == "rollback"` 成功且 `cap_id == "usb_net"`、`snap.get("usbnet_enabled") is True` 时，经 `_resolve_effective_egress_profiles` 规范化快照内的 `egress_profiles`（快照缺失时统一回退默认 `direct` 而非残留旧 DB 策略），将快照内策略字段与 `target_state="enabled"`、`target_digest`、`target_version`、`policy_version` 同步落库并置 `convergence_stage="pending_verify"`（`missing_items=["heartbeat_verify"]`），使主机随后上报 `usb_net` 心跳时一步收敛至 `ready`；对 `snap["usbnet_enabled"] is False` 的既有 `enabled -> disabled` 回退（`rolled_back` / `pending_verify`）保持行为不变。

## Alternatives

- **方案 B（仅在 Pydantic Schema 层用模型约束 `egress_profiles`）**：无法拦截数据库中既有遗留坏配置或旧版 `rollback_snapshot` 在 `prepare_capability_converge` 阶段落盘到 `/etc/stp-usbnet.conf`，且会同步扩大 OpenAPI Schema / 前端 TS 变更面；将校验下沉到 `host_capabilities.py` 服务层并同时守住 `upsert` 与 `prepare` 入口，既满足 HTTP 422 入口拦截，又形成下发前纵深防线且零前端/OpenAPI 破坏性变更。
- **方案 C（保留 `rollback` 后人工再调一次 `PUT target_state=enabled`）**：违背 ADR-0071 §6.4 受控回退闭环语义，会导致主机真实启用态与控制面声明态持续分裂并反复触发 `conflict` 告警。

## Verification

- 隔离单测（`scripts/run_pytest.py`）：`backend/tests/services/test_b17_u2_host_capabilities.py` 与隔离 PostgreSQL 套件 `backend/tests/api/test_b17_u2_host_capabilities_api.py` 全绿；
- 可逆负向变异（M1–M6）：分别移除 `upsert` 新建/既有 DB 重校验与 `vpn` 省略覆盖校验、`prepare_capability_converge` 的 `converge`/`rollback` 双分支校验、以及 `rollback` 回调 `target_state = "enabled"` 同步，全部变异均精准打红对应回归用例，恢复后全绿；
- 仓库门禁：`scripts/run_gates.py check:quick` 与 `tools/dev/check-internal-ip-leak.py` 全绿；零迁移、零脚本包、`tool_manifest.json`、Agent 运行时或前端改动。

## Revisit

- 本 PR 合入并部署控制面后，在授权靶机复验一次 A7 `disabled_by_policy -> rollback -> ready` 一步回退闭环，确认零人工 `PUT enabled` 干预直达 `ready`，随后统一关闭 `#4392` 与 `#4212`；
- 后续若扩展 `vpn` 出口或迁移至 Go wrapper，宜将纯 `egress_profiles` 校验函数收敛至 `backend/agent/contracts/usb_net.py` 单一真相源并与 Go 侧建立跨语言对拍向量。
