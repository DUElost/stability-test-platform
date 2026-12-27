# 宿主 ADB 开关机专项普通中止时补核在途重启

Status: implemented
Class: bug-fix

[产品问题 #4582](https://github.com/DUElost/stability-test-platform/issues/4582) · [总方案 #4525](https://github.com/DUElost/stability-test-platform/issues/4525) · [P07 判定 #4581](https://github.com/DUElost/stability-test-platform/pull/4631) · [脚本版本规则](../../development/script-versioning.md)

## Decision

巡检在确认内核启动标识变化和系统就绪后才保存成功条目。普通中止可能先于下一次巡检到达。此前收尾仅等待设备上线，并把已有明细作为最终结果，因而会漏掉最后一轮。

- 巡检 1.0.2 在首次发令、内联下一轮和重试前保存 `dispatch`，记录 Job、序列号、轮次、重试序号和当时读到的旧启动标识。`prepared` 表示准备发令。`adb reboot` 返回零才记录 `sent`，并随 WAIT_REBOOT 状态原子保存。非零返回可能源自 USB 断开，仍按原巡检逻辑处理。仅凭非零返回或中断留下的意图，收尾无法补记。
- Python Agent 在匹配本地执行线程的普通中止控制到达时标记来源。该标记与中止收尾原因、当前执行权同时成立时，Agent 才向该步骤传入 [私有描述符](../../development/environment-variables.md)。恢复、关停、强制中止、接管后的续收尾和未知来源均不授权补核。强制中止仍走原有终止和阻断路径。
- 每轮只读探测和提交前，父进程以原有 fencing token 调用 `extend_lock` 并核对 Job。409 会锁定失租。超时、拒绝和响应不符均停止补核。每个 ADB 调用前还要检查本地执行线程、失租和强制中止。子进程不接收 fencing token。该通道依赖 POSIX 描述符继承。
- 收尾 1.0.1 核对同一 Job、序列号、在途轮次、已确认前缀与旧启动标识。在原 `wait_device_online_seconds` 窗口内轮询，最多 400 轮，单次 ADB 读取超时 5 秒，预算为零不轮询。系统就绪读数前后必须是同一新启动标识，且未出现在初始标识或历史明细中。此路径只读设备，不解锁、不补发重启。WAIT_INTERVAL 已入账的轮次不重记。
- 提交前再次比对原状态。成功条目、次数、末次启动标识与 `abort_readback=confirmed` 一起原子替换到本机状态。随后用相同状态写结果文件，同目录临时文件替换完成后才向平台返回汇总。中止轮用任务启动时间和序列号构造原格式文件名。重复收尾复用已核实结果。中止即使补齐目标次数也保留 INCOMPLETE，Job 仍为 ABORTED。
- 收尾指标 `abort_readback` 区分已补记、已确认、发令或归属证据不足、无授权、旧标识、未就绪等情况。旧巡检状态缺发令凭据时保留既有明细和差额。错误 Job 或设备状态直接拒绝使用。正常完成和失败继续沿用原有判定。

## Alternatives

只根据设备重新上线或回执时间增加次数会误计重连，也会漏掉已发出但在回执后才就绪的启动。只传一次中止布尔值无法覆盖等待期间的换主和失租。专项不负责清偿欠账或释放租约，这些操作仍由原终态链路执行。

## Verification

在独立网络、PID 和临时 PostgreSQL、Redis 环境中运行真实 API、Python Agent 和虚拟 ADB。基于 [#4580 冻结配置](https://github.com/DUElost/stability-test-platform/pull/4619) 重建组合指纹 `d7aee45b49ca3443a5471d16ca25162a58c9017b`，包括 #4612 和 #4614。叠加本单产品改动并仅在隔离候选的模板中同时选择两个新包，组合指纹 `1618c7afa58a48235a254c988b42889b5b730558`。单组上限 4 核、6 GiB。巡检 60 秒、等待 2 秒、确认 5 秒、投放 360 秒、停滞 155 秒、收尾 420 秒。普通中止轮查询间隔 0.75 秒，复用轮 2 秒。

使用 [#4577 取证](https://github.com/DUElost/stability-test-platform/pull/4593) 和 [#4581 严格判据](https://github.com/DUElost/stability-test-platform/blob/d656e00a09864183366ffa46709cf146f5b8ebfe/tools/stp_selftest/runner/README.md#p07-普通中止与原设备再认领)。每组以 `proof` 运行中止场景，显式 `--reclaim` 同池正常场景。单台对照把规模改为 1×1。仅跨回执样本在临时运行器副本上增加触发条件，等第二条受理事件后才请求中止。配置预算和判定器保持不变。

| 场景 | 请求前确认 | 补记 | 有效 / 确认 / 文件 / 平台 | 原设备再次执行 |
| --- | ---: | ---: | --- | --- |
| 1×10 请求前已就绪 | 5 | 5 | 10 / 10 / 10 / 10 | 30 / 30 |
| 1×1 第二轮在途 | 1 | 1 | 2 / 2 / 2 / 2 | 3 / 3 |
| 1×1 WAIT_INTERVAL | 1 | 0 | 1 / 1 / 1 / 1 | 3 / 3 |

十台中第 2、3、5、6、10 台在 25.562–25.643 秒已就绪，84.9129 秒发起中止。单台第二次命令在 76.251 秒受理，76.6097 秒发起中止，76.6254 秒收到回执，77.152 秒就绪。三个中止轮的 PlanRun 均为 FAILED，12 个 Job 都是 ABORTED。再认领由同一计划的新 Run、新 Job 使用原设备和连续启动标识，结果文件独立。

独立核对六轮原始记录的受理、启动、就绪、状态、文件及 finish 汇总，24 个 Job 各有一条终态审计，均释放且无欠账，未见重复计数或重复归还。设备投影中 USB-Net 为 returned，GPU 和 power-cycle 为 unverified。宿主 ADB 路径未使用 APK 的 `powercycle_setup`，本次只验证实际租约与复用，不据此认定所有专项清理通过。

首版候选在文件名中加入 Job 编号，被原校验器以 `foreign_artifact` 拒绝。恢复原命名格式后重新执行上述三组。旧版 10/5、2/1 保留失败，1/1 仍为通过。

## Revisit

本次只登记新包并在临时目录核验。按 [模板版本守卫](../../../tests/test_pipeline_template_script_pins_2865.py) 保留巡检 1.0.1 和收尾 1.0.0 两个正式 pin。后续授权窗口内，支持该授权通道的 Python Agent 到位、两包发布并扫描激活、核对实际到位和预检后，同时追平模板并移除两条例外。存量计划的重指需单独核对。本次未部署、未发布或扫描站点、未改存量计划，也未进行 U5 现场验收。
