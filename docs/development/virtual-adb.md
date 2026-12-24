# STP 自测的虚拟 ADB 服务

[#4525](https://github.com/DUElost/stability-test-platform/issues/4525) 第一阶段 U2（[#4545](https://github.com/DUElost/stability-test-platform/issues/4545)）。版本 `1.0.0`，事件格式 `schema=1`。

每台逻辑主机运行一个 Python 标准库进程，监听本机回环。真实 adb CLI、Python Agent 和 Go 原生客户端使用同一组虚拟设备。设备命令由白名单匹配，文件在内存中，模拟器不执行宿主 Shell，也不读写 USB。服务没有调度器、数据库、Web 服务或前端。

## 在开发机复验

在仓库根目录运行。快速回归只使用临时回环端口。兼容性验证另需 Linux、可创建隔离网络与 PID 命名空间的 Bubblewrap、`adb 34.0.5-debian`、仓库指定的 Go 工具链和完整 Git 历史。使用项目虚拟环境。输出路径必须是新目录。

```bash
./scripts/project_python.sh scripts/run_pytest.py tests/test_virtual_adb.py -q
./scripts/project_python.sh -m tools.stp_selftest.compat /tmp/stp-u2-run-001
```

第二条命令在宿主上核验客户端版本、编译 Go 测试二进制、重建脚本包并比对摘要。随后在独立的网络、PID、临时目录和合成 `/dev` 中执行真实客户端和脚本。隔离失败时直接退出，不降级为在宿主上试跑。不要单独执行内部的 `exercise` 模块。Agent 启动时可能清理同用户的其他 adb 进程，所以仅更换端口无法隔离。测试只在沙箱内用前台普通 adb 验证端口被接管的反例。

产物包括 `versions.json`（候选提交、adb 二进制 SHA-256、Go 版本与各包摘要）、`profile-{1,10}.json`、`{1,10}/events.jsonl`、`{1,10}/go.log`、`steps.jsonl` 和脚本生成的 `power-cycle/*/results/*.json`。退出码为 0 且输出 `U2 compatibility passed` 表示兼容性验证通过，包含预设的专项失败。缺失依赖、未知命令、摘要不匹配或断言失败都不能作为通过证据。

## U3 主机接入

1. 在独立容器中配置私有网络、PID 和存储。不得挂载宿主 USB、adb 套接字或真实凭据。按[设备画像](../../tools/stp_selftest/profile.json)生成每主机一份 JSON。将 `host` 设为清单中的主机标识，每台配置 1 至 10 个唯一序列号和 `MTK` 或 `UNISOC`。跨主机唯一性、固定 IP 与 `STP_AGENT_REPORT_IP` 的一致性由 U3 校验。不得启用 `STP_STATIC_DEVICE_SERIALS`。
2. 仅在隔离容器中按下列参数启动前台进程。示例使用仓库入口，精简镜像只需 Python 3.11+ 与 `tools/stp_selftest` 服务代码。用新的运行目录，父目录由本机管理进程持有。不要将端口发布到宿主或其他容器。

```bash
export ADB_SERVER_SOCKET=tcp:127.0.0.1:5037
PROFILE=/lab/H01.json
RUN=/lab/runs/R01/H01
./scripts/project_python.sh -m tools.stp_selftest serve --profile "$PROFILE" --run-dir "$RUN"
```

3. 监督进程从首行 JSON 读取 `event=started`、`host`、`pid`、`instance`、`version` 和 `port`。固定本轮 `instance`，不得在失败后自动接受新值。以下示例的 `INSTANCE` 来自首行，命令在同一个容器的其他进程中执行。

```bash
./scripts/project_python.sh -m tools.stp_selftest check --profile "$PROFILE" --run-dir "$RUN" --instance "$INSTANCE"
./scripts/project_python.sh -m tools.stp_selftest guard --profile "$PROFILE" --run-dir "$RUN" --instance "$INSTANCE"
```

4. `check` 仅检查一次，`guard` 常驻。两者通过原始 TCP 和私有 Unix 套接字核对实例标识、协议版本、主机、清单和覆盖缺口，不调用可能拉起守护进程的 adb。首次所有设备就绪才输出 `permit=true`。先启动监视，再放行 Agent，完成 Agent 启动检查后、首次派发前再调用 `check`。Agent 重启时保持模拟器和运行目录不变。
5. 监视间隔为 0.5 秒，每轮检查限时 3 秒。已知序列号处于预设离线或启动过渡期时，监视继续。端口消失、其他实例或普通 adb 接管、设备集不符、控制通道断开或检测到覆盖缺口时，输出 `event=admission_stopped`、`permit=false` 和原因，退出码为 2。**U3/U4 必须把监视进程退出、超时或输出中断也视为撤销许可，停止新增投放并保存证据。** 服务自身不操作平台任务。按计划停止时先停投放和 Agent，再向模拟器发送 SIGTERM，归档本次目录。设备状态只在同一模拟器进程内有效，重建后另起一轮。

## U4 故障与事件

控制入口为运行目录下的 `control.sock`（0600）。每次请求携带已固定的 `instance`。示例针对第 7 台设备。

```bash
./scripts/project_python.sh -m tools.stp_selftest control --run-dir "$RUN" --instance "$INSTANCE" status
./scripts/project_python.sh -m tools.stp_selftest control --run-dir "$RUN" --instance "$INSTANCE" ignore-reboot STP-H01-07
./scripts/project_python.sh -m tools.stp_selftest control --run-dir "$RUN" --instance "$INSTANCE" allow-reboot STP-H01-07
```

| 动作 | 作用与恢复 |
| --- | --- |
| `status` | 返回本机实例、覆盖缺口数、设备状态、连接编号、代次、启动标识和就绪状态。查询结果不能替代独立准入检查。 |
| `offline SERIAL` / `online SERIAL` | 断开与重新连接。旧 transport 失效，重新分配编号，代次递增，保留文件和 boot_id。重启过渡期间拒绝这两种操作。 |
| `ignore-reboot SERIAL` / `allow-reboot SERIAL` | 持续接受 reboot 但不实际生效，直至明确恢复。窗口由 U4 控制，补发也会记录。 |
| `interrupt-push SERIAL` / `interrupt-pull SERIAL` | 在下一次对应传输中断开连接，单次生效。未提交的上传不会覆盖已有文件，下载缺少 DONE 时必须重试。 |
| `disconnect-trackers` | 主动断开本实例的所有设备列表订阅，不改变任何设备的连接代次或启动标识。 |

`events.jsonl` 每行一个事件。以 `host + instance + seq` 唯一定位，`seq` 从 1 开始按实例递增。用 `at`（UTC）和 `monotonic_ns` 对齐窗口及耗时。主机级事件的 `serial` 为空。设备事件包含 `serial`、`generation`、`transport_id`、`state`、`old_boot_id`、`boot_id`、`ready`，命令包含 `command`、`result`，Shell 另有 `exit_code`，成功传输另有 `path`、`size` 和 `sha256`。

- [正常重启节选](../../tools/stp_selftest/samples/reboot.jsonl)依次出现 `received`、`reboot_accepted`、`offline`、`rebooted`、`connected`、`ready`。画像默认断开 300 ms，上线后再等 600 ms 才就绪。按同一设备的新旧标识配对 `rebooted` 与 `ready`，只对已变化且就绪的唯一新标识计一次。连接代次变化、Shell 返回 0、注册或补发均不能单独证明重启。
- [重连与注入节选](../../tools/stp_selftest/samples/ignored.jsonl)含一次重连和 `reboot_ignored`。即使仍显示就绪，启动标识不变，实绩为 0。两个样本只保留相关事件，完整文件中序号应连续。
- `coverage_gap` 表示模拟范围不足。未知 Shell 命令返回 127，未知协议服务明确拒绝。日志缺失、实例变化、覆盖不足或事件断档时停止投放并标为未验证，保留其他已确认的失败。U4 根据自身记录的执行窗口、PlanRun、Job 和设备对应关系对账，模拟器不读取期望轮数。

## 协议覆盖和本地验证记录

真实 adb 1.0.41（34.0.5-debian）与 Go 1.26.12 已通过上述隔离复验。支持版本协商、设备列表及订阅、serial / transport 选机、状态等待、Shell v2、root、reboot、sync 的 STAT、STA2、LIST、SEND、RECV。[报文样本](../../tools/stp_selftest/samples/wire.json)保留长度前缀和响应字节。文件上限为单个 8 MiB，每设备合计 32 MiB、512 个文件。仅实现首批白名单操作，不提供交互式终端、APK 运行环境或通用 Android 仿真。

| 路径 | 本次观测 |
| --- | --- |
| 真实 CLI 上传、Go 原生下载 | 200000 字节，SHA-256 `4328a03fb8c5763642959fe7ea130165b8b65afc7103c97111559a68fb4fb951` |
| Go 原生上传、真实 CLI 下载 | 200004 字节，SHA-256 `dfed442809c5e60a92586492a2628f881c4364fd913ef90ba053a6c0f2503c6f` |
| 传输与订阅 | 双端上传、下载中断均返回失败，重试完整。第 7 台离线时其余 9 台同路径写读互不覆盖，重连后旧编号失效。订阅重连快照与 CLI 一致。 |
| Python Agent 和脚本 | 启动检查后实例不变，真实发现 1 台和 10 台。MTK、UNISOC 均执行检查、校时和日志准备，仅 UNISOC 应用 sysdump。归还探针按原始 readback 与实际 disarm 分开核对。 |
| 专项结果 | 第 1 台 3 次有效重启，明细标识与事件逐一相符。第 7 台故障时接受 2 次、实际 0 次，巡检以 `reboot_not_effective` 终止，收尾为 FAIL。 |
| 准入保护 | 模拟器退出、普通 adb 接管、额外设备和未知命令均被拒绝。 |

[开关机模板](../../backend/schemas/pipeline_templates/powercycle_adb.json)的 7 个包与 3 个归还包均按 `tool_manifest.json` 校验。此次通过的组合如下。

| 环节 | 脚本与版本 |
| --- | --- |
| 初始化 | `check_device@1.0.2`、`sync_device_time@1.0.1`、`unisoc_sysdump_config@1.0.0`、`log_prepare@1.2.0` |
| 宿主开关机 | `powercycle_adb_setup@1.0.0`、`powercycle_adb_patrol@1.0.1`、`powercycle_adb_finish@1.0.0` |
| 归还检查 | `powercycle_disarm@1.0.12`、`gpu_disarm@1.0.0`、`teardown_network@1.0.0`（从历史 Git tree 重建） |

兼容性用例用步骤参数覆盖 3 轮、间隔 1 秒、确认限时 5 秒、补发 1 次，校时使用主机时钟回退，USB 反向供网关闭。没有改动发布包、脚本默认值或产品代码。测试范围是 Python Agent 入口函数、真实脚本进程及 Go 原生客户端。完整计划派发、并发负载、真实租约归还和 8.31 验收留给后续单元，完整 Go Agent 派发另行验证。
