# USB 供网主机依赖随普通热更新分发

Status: proposed
Class: architecture

## Decision

[ADR-0071](../../adr/ADR-0071-usb-net-host-prerequisites-on-hot-update.md) 提议为同一管理员操作增加主机依赖检查，代码版本已对齐时也可补齐缺项。

## Alternatives

手工配置在 `.53` 验证成功，但要求管理员另行操作。强制重传代码无法修复主机环境。

## Verification

对照 B13 规划、Agent 热更新契约、批量更新的代码摘要短路与特权工具安装入口。实际热更新闭环及回退待实施后验收。

## Revisit

独立复核时核对逐主机策略来源和作业、会话互斥。任一无法保证时，保留现有管理部署方式。
