# ADR-0075：V2 单二进制 Go Agent、Go 提权边界与 Protobuf 跨语言契约

- 状态：**Accepted** v1.0（2026-12-09 Owner 定型 Go Agent + Go `stp-agent-priv` + 外置脚本零迁移门槛架构，2026-12-10 正式立项定稿）
- 优先级：P0
- 目标里程碑：M8
- 日期：2026-12-10
- 版本记录：
  - v1.0（2026-12-10）：初版定稿，确立单二进制 Go Agent（原生 ADB Server TCP 5037 协议）、Go 版 `stp-agent-priv`、外置脚本 `os/exec` 托管、Pull 原子自更新与自动回滚、每主机 mTLS/Ed25519 身份、唯一 Protobuf 契约及三阶真机验证门禁。
- 决策者：Owner（2026-12-09 裁决拍板）；起草：Antigravity（本地工作面）
- 标签：Go Agent, ADB协议, 提权边界, Protobuf, 自更新, V2宪章
- 归属域：semantic-ownership agent-cp-contracts
- 关联：
  [`2026-12-08-test-plan-workflow-skeleton.md`](../design/2026-12-08-test-plan-workflow-skeleton.md)（§10.2–§10.5）；
  [ADR-0035](./ADR-0035-agent-host-identity.md)（Agent 主机身份，由本 ADR 触发升级至每主机凭据）；
  [ADR-0037](./ADR-0037-agent-host-privilege-boundary.md)（`stp-agent-priv` 窄提权白名单，完整继承）；
  [ADR-0040](./ADR-0040-deployment-artifact-digest-protocol.md)、[ADR-0051](./ADR-0051-release-unit-and-content-addressing.md)、[ADR-0054](./ADR-0054-agent-control-plane-shared-contracts.md)（发布单元与共享契约，由本 ADR 在 V2 路径收窄与升级）；
  [ADR-0073](./ADR-0073-v2-six-stage-workflow-and-execution-model.md)、[ADR-0074](./ADR-0074-v2-control-plane-async-nats-jetstream.md)、[ADR-0076](./ADR-0076-v2-zero-mount-object-store-and-log-funnel.md)。

---

## 1. 背景

现行 Python Agent（`backend/agent/` 242 文件、90,738 行）在 78–150 台主机规模下面临四重结构性瓶颈：

1. **高频 fork 性能天花板**：每次巡检、设备发现与日志拉取频繁 `subprocess` 拉起 Python 与 `adb` CLI 进程，单主机带机量受限于 ~25 台；
2. **宿主 Python 环境与运维债务**：批量热更新依赖控制面 SSH 凭据推送及宿主机 `pip` 环境（频发 pip 403、依赖冲突、更新失败无法自动回滚 `#3324`）；
3. **提权边界冷启动重**：Python 版 `stp-agent-priv`（3,869 行）每次 `sudo` 调用都承担解释器启动开销；
4. **全局共享弱凭据**：全机队共享单一 `AGENT_SECRET`，缺少每主机独立吊销与强认证能力（ADR-0035 §6 预留升级条件已触及）。

同时，仓内已沉淀 56 个脚本目录（98 个 `.py`、1 个 `.sh`）及复杂原厂刷机/扫描工具，强制全部一次性改写为 Go 既不现实也会引入巨大回归风险。

---

## 2. 决策

> 以下 D1–D6 节规则句遵循 [ADR-0059](./ADR-0059-contract-and-sop-writing-conventions.md) 写作约定：仅使用「必须 / 不得 / 建议 / 可以」，并写明执行者。

### D1 单二进制 Go Agent 与原生 ADB Server TCP 协议

1. V2 执行面必须以独立 Go 模块（`agent-go/`）构建零运行时依赖的静态单二进制 `stp-agent`，通过 `nats.go` 长连接接入控制面 NATS JetStream。
2. Go Agent 与本地官方 `adb server` 的高频交互必须直接走 `127.0.0.1:5037` TCP Wire Protocol：
   - 设备上下线发现必须使用事件推送式 `host:track-devices`，取代定时轮询 `adb devices`；
   - 高频状态探测、4A 进程监控与 `5A` 解除命令必须使用 `shell,v2`（明确分离 stdout/stderr/exit_code）；
   - 高频设备日志拉取必须使用流式 `sync` 协议零进程 fork 传输；
   - 低频复杂命令（如 `adb bugreport`、`install-multiple`、原厂特化命令）可以委托本地官方 `adb` CLI 执行。
3. Go Agent 必须内置六阶段高频通用驱动（`builtin:*`），目标将高频巡检提速 30–100×、单主机安全带机能力提升至 100+ 台。

### D2 外置脚本与原厂工具零迁移门槛托管

1. 实施者不得强求现有 Python/Shell 脚本库一次性重写为 Go；Go Agent 必须提供标准 `os/exec` 托管层（`agent-go/internal/execrunner/`），通过环境变量、参数文件与结构化 stdout/exit_code 契约直接运行：
   - 现有复杂刷机封装（如 `flash_firmware*`）与存量专项 Python/Shell 脚本；
   - 原厂独立二进制与扫描工具（`SPFlashTool`、`spd_dump`、`start_log_scan`、`Scan-Result-GT`）；
   - 阶段 4C 自定义脚本循环（测试工程师可以继续以 Python/Shell 快速编写特殊日志拉取脚本）。
2. 原厂二进制与大体积固件包必须继续遵守外部资产不入代码仓原则，经 15.4 对象存储按 SHA256 内容寻址按需拉取至主机本地缓存（ADR-0051 不可变包机制收窄聚焦于外部工具与自定义脚本）。

### D3 单二进制 Go `stp-agent-priv`（继承 ADR-0037）

1. V2 主机提权边界必须重构为静态单二进制 Go 版 `/usr/local/sbin/stp-agent-priv`，完整继承 ADR-0037 全部安全不变量：仅接受严格校验的子命令白名单（`uhubctl` / `usb-power` / `xhci-rebind` / `usbnet-*`），拒绝任意 shell 拼接或宽 `sudoers` 回流。
2. Go 版 `stp-agent-priv` 必须通过既有 `tools/dev/stp_agent_priv_smoke.sh` 等价安全回归验证后方可替换宿主 Python 版提权器。

### D4 Pull-based 原子自更新与 30s 健康自检自动回滚

1. V2 Agent 升级必须采用 **Pull-based 原子自更新**机制，替代控制面 SSH 推送与宿主 `pip` 安装（Ansible 仅保留用于新主机首次装机初始化）：
   - 控制面经 NATS 下发带版本号、15.4 对象存储预签名下载链接与 `sha256` 的 `AgentReleaseNotice`；
   - Go Agent 下载新二进制至本地暂存路径、校验 `sha256` 后以原子 `rename` 切换并执行自重启；
   - 新版本启动后必须在 30 秒健康窗口内完成 NATS 建连、本地 ADB 连通与能力自报；若窗口内健康自检失败或崩溃，supervisor 必须自动回滚至上一已知良好二进制并上报回滚事件（根治 `#3324`）。

### D5 每主机独立身份凭据与唯一 Protobuf 契约

1. V2 Agent 接入 NATS 与控制面预签名 API 必须采用**每主机独立 mTLS 客户端证书或 Ed25519 密钥对**身份认证，支持单主机独立轮换与即时吊销；全局共享 `AGENT_SECRET` 仅在 V1 过渡期保留（落实 ADR-0035 §6 升级路径）。
2. 控制面（Python）与 Go Agent（Go）之间的全部线上协议必须由仓库内唯一权威文件 `contracts/proto/agent_v2.proto` 定义；双方不得手写第二套漂移结构体，CI 必须运行 `proto-drift` 门禁强制代码生成物与 `.proto` 零漂移（将 ADR-0054 跨进程共享契约升级为跨语言强类型契约）。

### D6 强制三阶真机验证放量门禁

Go Agent 在向全网 78+ 生产主机放量前，实施者与运维方必须依次通过以下三阶真机验证门禁，不得跳步：

1. **阶段 1（单机全机型矩阵冒烟）**：在 MTK（NX2/NX3/LX3）+ UNISOC（P525/P532）+ Android 16 真机矩阵上，逐项验证 `host:track-devices` 拔插实时感知、`shell,v2` 退出码/流控、500 MB+ 大文件 `sync` 拉取与中途拔线恢复、分级 `force` 30s 5A Disarm 及 ADB/VBUS 刷机闭环；
2. **阶段 2（单机 25+ 台 24h 满载压测）**：同机 25+ 台真机连续运行 24 小时，实测对比 V1 Python Agent 的 CPU 占用、RSS 内存水位、巡检延迟 p99 与零 goroutine/句柄泄漏；
3. **阶段 3（3–5 台生产金丝雀 72h–7D 长稳灰度）**：承接真实 Monkey / MTBF / 开关机专项运行 72 小时至 7 天，零脱缰设备、零采集致盲、零回滚失败后，方可按批次滚动切换全网机队。

---

## 3. 备选方案与权衡

- **备选 A（继续优化 Python Agent，用异步重写）**：不采用。仍受限于 GIL、宿主 Python/pip 运维脆弱性、打包体积与高频子进程开销，无法实现单机 100+ 台带机与零依赖原子自更新。
- **备选 B（Rust 重写 Agent）**：不采用。Go 在 goroutine 并发模型、原生静态交叉编译速度、团队可读性与 `nats.go` 官方生态上投入产出比明显更高。
- **备选 C（一次性把 98 个脚本全改写成 Go）**：不采用。工作量巨大且容易破坏久经验证的机型刷机细节；`os/exec` 兼容层可实现平滑渐进演进（高频通用与专项驱动按 `#4738` 分批收编进 `builtin:*`）。
- **备选 D（逆向或自研重写芯片原厂闭源刷机协议 `SPFlashTool` / `spd_dump`）**：不采用（Owner 2026-12-30 锁定维持不变，详见 [`docs/governance/out-of-scope.md`](../governance/out-of-scope.md)）。芯片厂商私有烧录协议迭代快、机型特判多，逆向重写维护成本高且风险不可控；平台保持 Go `execrunner` 托管原厂二进制，并聚焦外层不可变固件清单、端口隔离与 K-Lane 互斥。

---

## 4. 影响与修订边界

- **修订的既有 ADR**：`ADR-0035`（从共享 `AGENT_SECRET` 升级为每主机 mTLS/Ed25519）、`ADR-0040`（部署摘要收敛至单二进制 + 外部工具包）、`ADR-0051`（平台内置能力随 Go 二进制原子发布，不可变包收窄至外部工具与用户自定义脚本）、`ADR-0054`（跨语言唯一契约升级至 `contracts/proto/agent_v2.proto`）。
- **仓库分层边界**：Python 生成代码置于 `backend/core/proto_v2/`（遵循 `.importlinter` C1/C4）；Go 代码完全独立于 `agent-go/` 目录，不破坏既有 `backend/agent/` 回归测试。

---

## 5. 落地与验证

- **阶段 0（`V2-S0`）**：落地 `contracts/proto/agent_v2.proto`、`tools/dev/gen_proto_v2.py` 与 `proto-drift` 门禁；
- **竖切 2（`V2-S2`）**：实现 `agent-go/` 核心与 Go `stp-agent-priv`，完整执行 D6 三阶真机验证门禁后开启金丝雀放量。

---

## 6. 关联实现与文档

- 总纲设计：[`docs/design/2026-12-08-test-plan-workflow-skeleton.md`](../design/2026-12-08-test-plan-workflow-skeleton.md)
- Protobuf 契约：`contracts/proto/agent_v2.proto`
- 提权基线：[ADR-0037](./ADR-0037-agent-host-privilege-boundary.md)
- 已裁定维持不变边界：[`docs/governance/out-of-scope.md`](../governance/out-of-scope.md)
