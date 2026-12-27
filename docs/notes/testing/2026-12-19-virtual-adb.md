# Agent Note: 用真实 ADB 客户端验证虚拟设备的重启与重连

Status: implemented
Class: testing
Date: 2026-12-19
Related: #4525、#4545、[虚拟 ADB 操作和事件说明](../../development/virtual-adb.md)

## Decision

#4525 的首条自测链需要独立确认宿主 ADB 发出的重启是否生效。U2 在每台逻辑主机的回环端口提供真实 adb 和 Go 客户端都能使用的 ADB Server。设备状态、传输提交和事件序列由同一事件循环维护。掉线、重连、内核启动与系统就绪分别记录，避免补发或 adbd 重连虚增重启数。故障入口仅使用运行目录内的 Unix 套接字。

## Alternatives

替换 adb 命令会绕开 Go 原生协议和真实客户端的错误处理。复用 Go 单测中的假服务无法覆盖 Python Agent、专项子进程和跨客户端的设备状态。虚拟 ADB 采用限定的协议与命令集合，缺少行为时显式记录缺口，禁止转发给宿主 Shell。

## Verification

- `tests/test_virtual_adb.py` 在临时回环端口验证报文、事件、故障、隔离和进程退出。
- `tools.stp_selftest.compat` 用专用网络和 PID 命名空间执行 Python Agent 发现、真实 adb、10 个摘要匹配的脚本包和 Go 模块内的 `TestVirtualADBInterop`。普通 Go 测试没有隔离实例时会跳过该用例，不能单凭普通 Go 套件通过判定互通。
- 已验证 3 次有效重启、重启未生效的补发和终止、10 台中的单台断连、传输中断恢复及端口被普通 adb 接管。详细版本、摘要和范围见关联文档。

## Revisit

U3 负责监督模拟器与 Agent、固定实例和清单。U4 对照事件与业务结果，监视退出时停止投放。切换 adb 版本、模板或归还脚本包后先复跑互通测试。新增命令根据真实协议缺口扩展，保持拒绝未支持行为的默认值。此单未部署或执行 8.31 验收。
