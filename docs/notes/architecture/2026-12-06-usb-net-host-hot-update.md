# 统一主机能力前置收敛与热更新集成契约（ADR-0071 v0.4）

Status: proposed
Class: architecture

## Decision

将 [ADR-0071](../../adr/ADR-0071-usb-net-host-prerequisites-on-hot-update.md) 完善至 v0.4：以控制面逐 `Agent host` 能力策略表为真源，建立声明式主机能力注册表，采用「同步 `agent-code` + 异步 `RunConsole` 授权前置收敛」双轨道并在 `/hosts` 投影统一能力矩阵与收敛交互（首期覆盖 `usb_net` 并收编 `flash` 前置）。

## Alternatives

- 仅针对 USB 供网补充专用 API 与前端按钮：未采纳。继续复制 `flash-prereqs` 独立路径会导致主机运维面与互斥逻辑碎片化。
- 把所有热更新改为纯异步 `RunConsole` 或让 `precheck/sync.py` 装系统包：未采纳。前者破坏现有同步热更新调用方与批量脚本契约，后者会在派发准入关键路径阻塞调度。

## Verification

对照 `backend/api/routes/hosts.py`、`backend/services/host_updater.py`、`backend/services/host_upgrade_gate.py`、`backend/services/flash_prereqs.py`、`backend/services/agent_env_sync.py`、`backend/services/precheck/sync.py`、`backend/services/network_supply.py`、`frontend/src/hooks/useHostOperations.ts` 与 `frontend/src/pages/hosts/HostsPage.tsx` 完成多轮独立复核对齐；待实施与 `.53` 场景真机验收。

## Revisit

若首期实现或评审阶段触发以下任一情况，需回到 ADR 重新裁决：① 逐 `Agent host` 策略真源需由控制面 DB 迁回 Git/站点文件单源；② `hot_update` 与 `RunConsole` 双轨道反馈在前端/CLI 协同上引发不可接受的复杂度；③ 存量 `flash-prereqs` 兼容路由下线前无法在单切片内完成旧 UI 按钮替换。
