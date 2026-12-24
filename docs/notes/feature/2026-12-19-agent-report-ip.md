# Agent Note: Python Agent 在隔离网络中指定上报 IPv4

Status: implemented
Class: feature
Date: 2026-12-19
Related: #4525、#4544、[Agent 环境变量](../../development/environment-variables.md#3-agent)

## Decision

在 #4525 的隔离网络中，当容器没有默认路由时，多台 Agent 可能都回退到 `127.0.0.1`。控制面在主机 ID 未命中时还会按 IP 查找已有主机，多个容器可能因此认领同一身份。

Python Agent 在 `get_host_info()` 读取可选的 `STP_AGENT_REPORT_IP`，由启动流程把同一份 `host_info` 交给自动注册、版本检查和周期心跳。只在变量缺省时保留原有选路探测与失败回退。显式值非法时，启动流程记录变量名并以状态码 2 退出，避免注册重试掩盖配置错误。地址变更在重启后生效。

## Alternatives

额外的选源路由会增加容器网络配置和权限要求。复用 `HOST_IP` 会改变现有测试脚本变量的作用范围。单独读取新变量可保留 `HOST_ID` 和 `AUTO_REGISTER_*` 的解析时机，也无需调整心跳协议。

## Verification

- `backend/agent/tests/test_agent_report_ip.py` 覆盖探测成功和失败、跳过探测、两种主机 ID 模式下的请求体、热重载与重新启动。空值、错误格式、回环、全零和组播地址均在发出请求前被拒绝。
- `backend/agent/tests/test_agent_settings_heartbeat.py` 检查注册配置的延迟读取。隔离数据库中的 `backend/tests/api/test_heartbeat.py` 覆盖按 IP 注册与冲突保护。
- 配置示例默认注释，运行 `tools/dev/env_inventory.py --check` 检查清单。

## Revisit

U3（#4546）在 Compose 启动前核对容器固定 IP、上报 IP 和主机 ID 的对应关系及唯一性。U5（#4548）在隔离环境复核一台到五台主机的身份与业务结果。U1 未部署，也未做多主机实测。
