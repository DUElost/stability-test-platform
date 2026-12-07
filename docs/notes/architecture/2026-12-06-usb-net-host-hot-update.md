# 统一主机能力前置收敛与热更新集成契约（ADR-0071 v1.0（Accepted））

Status: implemented
Class: architecture

## Decision

依据 PR #4381 独立复核（`b6401a318`）的 4 项阻塞反馈将 [ADR-0071](../../adr/ADR-0071-usb-net-host-prerequisites-on-hot-update.md) 转正为 Accepted v1.0（基于 `93ca05471` 经 PR #4381 独立复核通过并由 Owner 裁决接受）：明确 `host_upgrade_gate` 在异步 `RunConsole`/取消清理/回退期间的租约续期与进程退出释锁边界；将 `source="manual"` 会话与维护窗口保护补齐至 `precheck/sync.py`、Ansible `update_agent.yml` 与委托 `flash-prereqs/ensure`；将控制面 DB 禁用策略即时接入 `host_supports_usbnet` 等全链路供网准入；并冻结 `hot-update` 同步返回字段（`ok` / `converged` / `code_status` / `capability_status` / `capability_outcomes`）及无 `RunConsole` ID 部分失败的兼容聚合规则。

## Alternatives

- 维持静态 900s 窗口 TTL 或允许 `precheck/sync.py` / `update_agent.yml` 跳过手动会话与窗口检查：未采纳。复核已通过基线对照证明会在超时、取消、重启或准入回退时打断在跑写入或手动供网会话。
- 继续仅靠心跳 `agent_capabilities` 判定是否可新建 `usb_net` 会话：未采纳。策略禁用后回写失败或心跳滞后窗口期内仍会放行新会话与新授权。

## Verification

对照 PR #4381 复核列出的全部源码锚点（`host_maintenance.py`、`agent_claim.py`、`run_console.py`、`precheck/{runner,sync}.py`、`update_agent.yml`、`network_supply.py`、`device_usbnet_bulk.py`、`plan_dispatcher_sync.py`、`useHostOperations.ts`、`batch_hot_update.py`、`seed_and_smoke.py`）补齐契约边界，运行 ADR-0059 规则用词校验、ADR 索引测试与 `check:quick`。实施与真机 `.53` 验收仍待裁决执行。

## Revisit

若首期实现或评审阶段触发以下任一情况，需回到 ADR 重新裁决：① `host_upgrade_gate` 租约续期与孤儿恢复需拆分为独立并发状态机；② 逐 `Agent host` 策略真源需由控制面 DB 迁回站点文件单源；③ 存量 `flash-prereqs` 兼容路由下线前无法在单切片内完成旧 UI 按钮替换。
