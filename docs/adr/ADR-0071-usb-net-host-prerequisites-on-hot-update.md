# ADR-0071：统一主机能力前置收敛与热更新集成契约

- 状态：**Accepted** v1.1（2026-12-15 Owner 联合收敛裁决，锚定 `#4392` `issuecomment-7730484069` 与 `#4212` `issuecomment-7730505045`；原 v1.0 经 PR #4381 独立复核通过 `93ca05471`）
- 优先级：P1
- 目标里程碑：M7
- 日期：2026-12-06
- 版本记录：
  - v1.1（2026-12-17，落实 2026-12-15 Owner 联合收敛裁决，见 `#4392` [issuecomment-7730484069](https://github.com/DUElost/stability-test-platform/issues/4392#issuecomment-7730484069) 与 `#4212` [issuecomment-7730505045](https://github.com/DUElost/stability-test-platform/issues/4212#issuecomment-7730505045)）：增补「主机待用设施与设备占用分离」与禁用/重配清理契约（§3.6、§4.2）：① 控制面（`host_capabilities.py`、`host_maintenance.py`、`host_upgrade_gate.py`）与管理部署端（`converge_host_capabilities.yml`、`update_agent.yml`）共用统一受管状态探针（`usbnet_host_probe.py`），联合核对控制面全源未释放会话、Agent 本地未完成义务、特权活跃绑定、真实网桥成员（`/sys/class/net/br-stpusb-*/brif`）与受管设施状态；② 已授权启用主机上零义务、零绑定且零成员的待用空桥设施可以判为可收敛空闲，但零成员不得覆盖活跃绑定、未完成义务或损坏/符号链接台账，未启用或已禁用主机上的任何受管网桥、`dnsmasq` 或 `STP_USBNET_*` 规则链仍必须 fail-closed；③ 禁用、回退至禁用、移除出口或变更出口配置前，管理部署端必须在维护窗口内先调用非 `--force` 的 `stp-agent-priv usbnet-teardown` 清理受管设施，再改写 `/etc/stp-usbnet.conf` 并回读验证零残留。
  - v1.0（2026-12-07）：PR #4381 独立复核通过（`93ca05471`），Owner 同日裁决转 `Accepted` 并授权将 PR #4381 转为 Ready；同步在 `docs/design/2026-semantic-ownership.md` 登记 `network-supply` / `host-privilege-wrapper` / `flash-tool` 跨边界锚点（拆批细化时同步明确 `_recover_unconfirmed_claims` 重投与在跑会话 `grant-renew` 在禁用切换瞬间的口径）。
  - v0.5（2026-12-07 修订）：回应 PR #4381 独立复核（`b6401a318`）提出的 4 项阻塞问题：① 维护窗口实行运行期租约续期并绑定进程退出及回调释放，`RunConsole.cancel()` 不提前置终态或释锁；② 将 `source="manual"` 会话保护与维护窗口扩展至 `precheck/sync.py`、Ansible `update_agent.yml`（含 opt-in 依赖段）与 `flash-prereqs/ensure`；③ 将控制面 DB 禁用策略即时接入 `host_supports_usbnet` 及全链路供网准入，阻止旧心跳放行新会话与新授权；④ 冻结 `hot-update` 同步返回字段（`ok` / `converged` / `code_status` / `capability_status` / `capability_outcomes`）及无 `RunConsole` ID 部分失败的兼容与聚合规则，并补齐对应验收反例。
  - v0.4（2026-12-07 修订）：明确同步热更新向异步 `RunConsole` 移交 `host_upgrade_gate` 维护窗口所有权及前端/批量脚本等待终态口径，补充 `flash-prereqs/status` 兼容端点、`MISSING_MANAGEMENT_CREDS` 双入口响应与 `flash` 探针共享契约约束。
  - v0.3（2026-12-07 修订）：补充双轨道接口、控制面 DB 逐主机策略真源、与 ADR-0040 D3/D5 及 `agent_env_sync` 边界、离线与 `abort_running_jobs` 语义、`flash` 心跳探针与旧按钮收编、回退边界及 ADR-0059 格式对齐。
  - v0.2（2026-12-07 修订）：升级为可扩展的通用主机能力前置框架与 `/hosts` 前端承接契约，规划收编存量 `flash` 前置入口。
  - v0.1（2026-12-06 初稿）：提出在普通热更新中补齐 USB 供网主机依赖并完成首轮独立复核。
- 决策者：Owner
- 标签：热更新, 主机能力, 前置依赖, 提权边界, 前端运维面
- 归属域：semantic-ownership network-supply
- 协同域：host-privilege-wrapper（ADR-0037）、flash-tool（ADR-0033/0063）；已在 [2026-semantic-ownership.md](../design/2026-semantic-ownership.md) 登记跨边界锚点

## 背景

`172-21-x-x` 的 Agent 代码已对齐，但缺少 USB 供网主机配置。运维手工补齐依赖后，第一次开启仍因 `Agent host` 尚未上报能力而被拒绝；收到新心跳后，设备 2269 通过网关、DNS、外网连通和关闭验证。现有架构存在以下结构性缺口：

1. **热更新与主机依赖割裂**：按 [ADR-0040](./ADR-0040-deployment-artifact-digest-protocol.md) D8，通用 `host-resources` 层已退役，`host_hot_update` 与 `batch_hot_update.py` 在 `agent-code` 摘要匹配时直接走零窗口 `no-op` 早退；按 [ADR-0037](./ADR-0037-agent-host-privilege-boundary.md)，常规热更新不触碰系统包与 root 属主配置。
2. **专用前置通道与并发门禁碎片化**：平台此前为刷机前置单独建设了 `POST /api/v1/hosts/{host_id}/flash-prereqs/ensure` 与 `/hosts` 专属「刷机前置」按钮，而 `Host.agent_capabilities` 等能力事实尚未投影到 `/hosts` 界面。同时，现行固定 TTL 维护窗口、`precheck/sync.py`、Ansible `update_agent.yml` 先释锁后装包段、以及仅看旧心跳的能力判据 `host_supports_usbnet`，均未与异步长任务生命周期及 [ADR-0066](./ADR-0066-unified-network-supply-and-usb-net.md) v2.1 无租约 `source="manual"` 设备会话闭合互斥。

本提案在不恢复已退役通用资源包、不扩大 Agent 运行时权限、不破坏 B13（`#4212`）设备会话模型的前提下，确立声明式主机能力前置模型、全入口并发窗口与 `/hosts` 前端承接契约。

## 决策

### 1. 声明式主机能力注册表与 `flash` / `usb_net` 收编

1.1 控制面与管理部署端必须建立统一的主机能力前置注册表，首期注册 `usb_net` 并收编存量 `flash`（替代分散的 `flash-prereqs` 专属模式）。
1.2 后续新增主机级批量功能时，控制面不得为单个功能再建独立的后端专属接口，前端不得为单个功能再建专属按钮。
1.3 每个注册能力条目必须声明能力标识、目标组件版本或配置摘要、控制面 DB 逐 `Agent host` 目标状态来源、授权管理通道收敛单元（系统包、`stp-agent-priv` 版本、root 属主配置或 udev/NetworkManager 规则、受保护环境变量）、进程重启判定规则与只读核验判据。

### 2. 双轨道执行载体、维护窗口生命周期与响应聚合口径

2.1 `POST /api/v1/hosts/{host_id}/hot-update` 必须保持同步响应形态并显式区分代码层与能力层结果：
   - `ok`（布尔值）必须保留既有 `agent-code` 层成功语义（代码收敛或更新成功时为 `true`，供仅校验代码更新的存量冒烟脚本继续判别 HTTP 200）；
   - `code_status`（`"matched"` | `"updated"` | `"failed"`）必须表达 `agent-code` 实际结果；
   - `capability_status`（`"converged"` | `"disabled_by_policy"` | `"in_progress"` | `"partial_failed"` | `"blocked"` | `"pending_verify"` | `"skipped"`）必须表达本次能力前置评估或收敛状态（其中不存在任何启用或待收敛禁用目标且无需动作的「未配置」主机，`capability_status` 必须为 `"converged"`；仅当 `code_status="failed"` 终止或显式代码专用模式跳过前置检查时，控制面才可以返回 `"skipped"`）；
   - `capability_console_run_id`、`capability_room` 与 `capability_outcomes`（按能力记录状态、错误码如 `MISSING_MANAGEMENT_CREDS` / `MISSING_POLICY` / `DEFERRED_MANUAL_SESSION` / `PENDING_HEARTBEAT_VERIFY` 及 `missing_items`）必须透出前置执行载体与分项明细；
   - `converged`（布尔值）仅当 `code_status` 为 `"matched"` 或 `"updated"` 且 `capability_status` 为 `"converged"` 或 `"disabled_by_policy"` 时才可以为 `true`；当 `ok=true` 但存在未完成异步任务、无 `capability_console_run_id` 的部分失败/阻塞（如缺管理凭据）或待心跳核验时，`converged` 必须为 `false`。
2.2 异步执行器、`RunConsole` 与 `host_upgrade_gate` 维护窗口生命周期必须严格绑定远端写入、清理及失败回退的真正结束：
   - 若异步 `RunConsole` 任务成功启动，控制面路由层不得在 HTTP 返回前提前释放 `host_upgrade_gate` 维护窗口，控制面必须将同一 `holder` 的释放责任移交后台收敛协调器（仅在未启动异步任务或启动失败时由路由 `finally` 释放）。
   - 在异步 `RunConsole`、`update_agent.yml` 长耗时前置写入、取消清理及失败回退运行期间，后台执行器或管理通道必须按低于窗口 TTL 的周期持续校验 `host.maintenance_holder == holder` 并续期 `maintenance_until`（同时受单次最大执行总超时上限约束），不得使静态 TTL 在远端写入或回退尚未结束时过期并恢复任务认领或新增供网。
   - `RunConsole.cancel()` 收到取消请求时，控制面与 `RunConsole` 可以标记取消请求态，但不得在子进程及进程组实际退出并由控制面收敛协调器完成取消后清理与受控配置回退（不得仅依赖被强杀 Ansible 进程的 `rescue` 块）前发布终态完成或释放 `host_upgrade_gate` 窗口。
   - 若控制面进程异常崩溃或重启导致活动任务丢失，控制面重启恢复流程或过期接管路径在清理孤儿窗口前必须先核实远端主机状态并按需将未确认能力置为「待核验 / 待人工处理」；仅在同一 `holder` 匹配时才可以释放窗口，迟到的旧 `holder` 释放请求不得擦除后续新窗口。
2.3 调用方汇总规则必须区分「有异步任务 ID」「无任务 ID 的同步部分失败」与「旧版纯代码调用方」：
   - 前端与 `batch_hot_update.py` 在收到 `capability_console_run_id` 时，必须等待服务端在 `on_complete` 清理及维护窗口释放全部持久化完成后的终态记录（而不得仅凭 HTTP 200 或取消信号提前结束等待），随后再依据最终能力核验结果释放客户端并发槽并汇总状态；
   - 当 `capability_console_run_id` 为空且 `ok=true`、`capability_status` 为 `"partial_failed"` / `"blocked"` / `"pending_verify"`（含 HTTP 200 但 `MISSING_MANAGEMENT_CREDS` 的场景）时，前端与 `batch_hot_update.py` 不得将其计为完全成功，前端必须按分项状态呈现「代码已对齐，主机能力未就绪 / 待核验」及具体缺项，`batch_hot_update.py` 必须单列 `partial_failed` / `blocked` / `pending_verify` 摘要，并在存在任意 `partial_failed`、`blocked` 或未放行 `pending_verify` 时默认返回非零退出码（仅在显式忽略前置或显式放行待核验的运维开关下放行零退出码）；
   - 仅关心 Agent 代码的既有调用方（如 `seed_and_smoke.py`）可以继续凭 HTTP 200 与 `ok=true` 判定代码部署成功。
2.4 控制面必须另行提供统一的能力前置对齐入口（单机与批量），使 `管理员` 在不重传 `agent-code` 的前提下对目标 `Agent host` 执行只读检查或按注册能力列表收敛前置环境，该入口与热更新前置阶段共用同一 `RunConsole` 生命周期与审计轨道。
2.5 仅当 `agent-code` 摘要匹配且该 `Agent host` 全部已注册且有明确目标态（启用或待收敛禁用）的能力前置均已确认就绪或确认按策略禁用时，控制面与 `batch_hot_update.py` 才可以执行零窗口 `no-op` 早退；只要任一能力存在缺失、待收敛禁用、冲突或待核验，控制面必须进入 `host_upgrade_gate` 维护窗口。
2.6 在 [ADR-0040](./ADR-0040-deployment-artifact-digest-protocol.md) D5 四入口中，`UI/API`（`host_hot_update`）、`batch_hot_update.py --direct` 与 `update_agent.yml` 必须联动评估并按授权在维护窗口内收敛主机能力前置；`update_agent.yml` 不得在释放 `upgrade-gate` 后再执行 `agent_ensure_flash_prereqs`、`agent_configure_usbnet` 等可选依赖写入或服务重启，所有依赖写入、重启与回退必须在同一 `upgrade-gate` 窗口内完成并统一由终态或异常恢复块释放。`PlanRun` 准入修复通道 `backend/services/precheck/sync.py` 不得触发能力前置系统包或特权工具安装，且在调用会重启 Agent 的热更新前必须先通过第 4.2 节活跃 `JobInstance` 与 `source="manual"` 会话检查。
2.7 控制面仅当 `agent-code`、受保护环境变量、系统用户组（如 `dialout`/`plugdev`）或受管前置配置发生要求重新加载进程的实际变更时，才可以重启 Agent 进程；所有已声明项均已满足且能力校验有效时，控制面必须跳过写入与重启。
2.8 控制面必须继续通过 `agent_env_sync.py` 同步全机群同值环境变量；逐 `Agent host` 差异能力开关（如 `STP_USB_NET_ENABLED`）必须加入 `agent_env_sync.py` 的 `PROTECTED_ENV_KEYS` 保护集，控制面与管理部署端仅可以按该 `Agent host` 策略写入安装目录 `.env` 文件，普通热更新的全机群环境变量同步不得覆盖保护键。

### 3. 逐 `Agent host` 策略权威源、授权边界与禁用即时准入阻断

3.1 控制面数据库中的逐 `Agent host` 能力策略表（由 `管理员` 经控制面接口管理，并在启用迁移前将存量已配置主机回填至该表，支持与站点基线配置对账）必须作为逐 `Agent host` 策略与目标态（启用 / 显式禁用 / 未配置）的唯一权威源，不得仅依赖临时命令行参数或静态脚本传参；控制面私钥不得离开控制面，验签公钥（`control_plane_verify_pubkey`）必须由控制面从服务端公钥源读取并下发。
3.2 管理部署端必须经站点授权的管理通道（`ansible` / 受控 SSH `become`）安装版本固定的系统依赖、`/usr/local/sbin/stp-agent-priv` 与 root 属主配置文件（如 `/etc/stp-usbnet.conf`）；`Agent` 不得写入 root 属主策略，管理部署端不得根据相邻物理口或其他 `Agent host` 的配置推断端口白名单或出口授权。
3.3 若控制面缺少 `ansible-playbook` / `sshpass`，或目标 `Agent host` 缺少具备授权写权限的 SSH / `become` 凭据（含仅配置非 root 密钥且 `become` 预检失败无免密 sudo 权限的情况），管理部署端必须暂停该主机依赖提权的能力前置变更并报告 `MISSING_MANAGEMENT_CREDS` 与具体缺项；触发独立能力前置入口时控制面必须返回 `400` 或 `501`，触发 `hot-update` 且 `agent-code` 独立满足代码更新门禁时控制面可以完成代码更新并返回 `200`（按 2.1 与 2.3 将 `converged` 置为 `false` 并在 `capability_status` / `capability_outcomes` 报告 `MISSING_MANAGEMENT_CREDS`）。
3.4 若 `Agent host` 缺少 `usb_net` 等必需站点策略（如缺少 `allowed_usb_ports` 或 `usbnet_max_devices`）或已有配置与策略冲突，管理部署端必须暂停该能力启用并报告具体缺项或冲突原因，不得自动写入默认放行端口。
3.5 当控制面策略对某 `Agent host` 非「启用」状态（含落库为「显式禁用」及迁移完成后的「未配置」）时，控制面必须在统一供网准入判据（含 `host_supports_usbnet`、`/devices/bulk-usb-net`、`PlanRun` 准入与派发、`agent_claim` 签发 `usbnet_grant` 及手动 `network_supply`）中即时阻止新建 `usb_net` 会话、绑定 `usb_net` 会话与签发新 `usbnet_grant`，即使远端配置回写失败或主机心跳尚未刷新仍上报旧 `"usb_net"` 能力亦不得放行，同时控制面不得据此阻断不依赖 `usb_net` 的普通 `JobInstance` 认领；该 `Agent host` 上既有已激活的 `usb_net` 会话必须通过原任务终态 `teardown`、`/devices` 关闭或 [ADR-0061](./ADR-0061-device-return-contract.md) 归还清偿流程自然收口，控制面不得因策略变更强拆在跑会话。
3.6 对策略为「显式禁用」的 `Agent host`，管理部署端必须保留禁用目标；若主机当前空闲无绑定且存在已开启的残余配置（如 `/etc/stp-usbnet.conf` 中 `usbnet_enabled=true`），管理部署端必须在维护窗口内将其主动收敛写回 `usbnet_enabled=false` 并关闭对应运行开关（如 `STP_USB_NET_ENABLED`）。控制面仅在核实主机实际已禁用、无对应绑定且当前心跳未声明该能力后，才可以报告「按策略禁用」；实态不符或回写失败时控制面必须报告「策略冲突」，实态未知时控制面必须报告「待核验」。管理部署端在维护窗口内对当前已启用 `usb_net` 的 `Agent host` 执行禁用收敛、回退至禁用态、移除已授权出口或变更既有出口配置前，必须先经统一只读探针确认无设备占用，再对存在受管设施（受控网桥、`dnsmasq` 进程或 PID/租约文件、`STP_USBNET_*` 防火墙规则链）的对应出口调用非 `--force` 的 `stp-agent-priv usbnet-teardown`，随后才可以改写 `/etc/stp-usbnet.conf` 与 `STP_USB_NET_ENABLED` 开关。禁用或回退至禁用态写入完成并按需重启 `Agent` 后，管理部署端必须回读核验 `/etc/stp-usbnet.conf` 已为 `usbnet_enabled=false` 且受控网桥、受管 `dnsmasq` 进程与文件、专属 `STP_USBNET_*` 防火墙规则链及特权活跃绑定全部清零；回读核验失败时管理部署端必须以非零退出中止，控制面不得将其标记为「按策略禁用」。

### 4. 全入口并发互斥、只读核验、离线兼容与中止语义

4.1 控制面必须使 `host_upgrade_gate`、能力前置收敛与 [ADR-0066](./ADR-0066-unified-network-supply-and-usb-net.md) 的 `network_supply` / `bulk-usb-net` 共享双向维护窗口互斥：当 `Agent host` 处于热更新、独立能力前置或 Ansible `upgrade-gate` 维护窗口内时，控制面必须拒绝该 `Agent host` 上所有新的设备联网启用与新的 `JobInstance` 认领；当主机不在维护窗口内但特定能力（如 `usb_net`）策略非「启用」时，控制面必须按第 3.5 节仅拒绝该能力对应的设备联网与依赖该能力的任务认领及授权签发。
4.2 所有会写入主机配置或重启 Agent 进程的入口（含 `hot-update`、`batch_hot_update.py`、`capabilities/converge`、委托 `flash-prereqs/ensure`、`update_agent.yml` 与 `precheck/sync.py`）在执行写入或重启前，必须获取 `host_upgrade_gate` 维护窗口并复核 `Agent host` 是否存在活跃 `JobInstance`、未释放受管设备网络会话及本地主机绑定：
   - 存在未进入终态的活跃 `JobInstance` 时，控制面必须在普通热更新、准入热更新修复与前置对齐中拒绝并发变更并返回可重试延期；
   - 不存在活跃 `JobInstance`、但存在未释放 `source="manual"` 设备网络会话（如手动 `usb_net` 或手动 `wifi`）时，控制面必须拒绝任何会改写受管网络配置或重启 Agent 进程的热更新、准入修复重启与前置变更并明确列出占用会话；控制面与管理部署端在热更新和前置收敛中不得擅自拆除既有设备会话；
   - 首次安装或 `stp-agent-priv` 处于禁用态导致 `usbnet-status` 拒绝服务时，管理部署端必须经授权管理通道执行只读检查，联合核对主机绑定台账文件与内核网络接口、受控网桥成员等实际状态；管理部署端仅在证实无绑定记录且无受管网络残留时才可以判为空闲，不得把探测失败返回的空列表解释为无绑定，探测异常或存在孤立残留时必须标记延期或待人工处理。
   - 控制面（含 `host_upgrade_gate.py`、`host_capabilities.py`、`host_maintenance.py`）与管理部署端（含 `converge_host_capabilities.yml`、`update_agent.yml`）必须采用统一的受管状态事实与空闲判据，联合核对控制面全源未释放 `DeviceNetworkSession`（含活跃 `JobInstance` 归零后仍未收口的 `source="job"` 会话）、`Agent` 本地未完成义务（`usbnet-sessions.json`）、特权绑定（`/run/stp-agent-priv/usbnet-bindings.json` 与 `usbnet-status`）、内核受控网桥真实成员（`/sys/class/net/br-stpusb-*/brif` 与 `ip -o link show` `master` 关系）及设施状态。对于当前配置已授权启用且满足零未释放会话、零 `Agent` 未完成义务、零特权绑定与零网桥成员的待用空桥设施，控制面与管理部署端可以判为可收敛空闲；控制面与管理部署端不得仅凭零网桥成员忽略未知特权绑定、未完成义务或损坏台账，也不得在未授权、已禁用、缺配置、旧 wrapper、非 root 无法读取 `/run/stp-agent-priv`、台账损坏或符号链接及无关 `ENOENT` 分支上放行空闲判定。
4.3 当 `管理员` 在代码热更新入口显式指定 `abort_running_jobs=true` 时，控制面必须先核查是否存在会阻止本次变更或重启的未释放 `source="manual"` 设备网络会话（存在阻塞会话时必须先拒绝，避免无谓中止活跃 `JobInstance`），随后再按 [ADR-0021](./ADR-0021-script-content-alignment-gate.md) 流程排空全部活跃 `JobInstance`；仅当活跃 `JobInstance` 已全部排空归零、维护窗口锁取得且按 4.2 再次确认无 `source="manual"` 会话阻塞时，控制面才可以继续执行热更新与能力前置收敛；排空未完成期间控制面必须按 `HOST_ABORT_PENDING` 拒绝并提示重试，管理部署端在能力前置阶段不得将中止参数用于强拆 `source="manual"` 设备供网会话。
4.4 控制面在热更新入口（`hot-update`）必须维持目标 `Agent host` 状态为 `ONLINE` 的前提；独立能力前置对齐入口（含委托后的 `flash-prereqs/ensure`）可以针对「已安装 Agent（含 `OFFLINE`）且管理通道 SSH 可达」的 `Agent host` 执行系统环境前置补齐，执行前管理部署端仍必须获取 `host_upgrade_gate` 窗口并满足 4.2 空闲与只读残余核验，离线主机完成后控制面必须标记能力为 `PENDING_HEARTBEAT_VERIFY` 直至主机重新上线并由心跳或只读探针确认。

### 5. 心跳能力探针、`/hosts` 能力矩阵投影与统一前端承接

5.1 `Agent` 必须为注册能力（含 `usb_net` 与 `flash`）提供轻量只读运行探针并在心跳周期权威上报 `agent_capabilities`（其中 `flash` 探针校验的包列表与 udev 规则必须与 Ansible `group_vars` 共用 `backend/agent/contracts/` 共享契约并配备对称测试）；控制面同时必须持久化每台 `Agent host` 各注册能力的收敛阶段、目标/当前摘要、缺项明细与确认时间。
5.2 控制面必须在主机列表投影与单机详情接口中暴露轻量能力就绪矩阵（列表投影严控字节体积预算，`agent_capabilities` 与分能力状态摘要入列表，完整缺失项与配置明细入详情接口）。
5.3 前端必须在 `/hosts` 列表、筛选器、主机详情抽屉与批量操作栏承接能力矩阵展示（区分「代码已对齐 / 代码漂移」与各能力的「已就绪 / 未补齐（含缺项）/ 按策略禁用 / 策略冲突 / 待核验」），并在 `/hosts` 提供统一的「热更新 / 主机能力收敛」交互与逐台实时日志/分项结果展示（复用 `RunConsole` 与批量结果汇总，缺管理凭据或策略缺项时在变更前提示并引导补齐）。
5.4 在同一前端交互切片落地统一能力选择与收敛入口时，前端必须将原独立的「刷机前置」按钮收编入统一能力选择器，前端不得继续保留或新增分散的前置专用按钮；迁移窗口期内后端必须保留 `POST /api/v1/hosts/{host_id}/flash-prereqs/ensure` 与 `GET /api/v1/hosts/{host_id}/flash-prereqs/status` 兼容路由并委托同一能力前置服务（含 4.2 窗口互斥与手动会话保护）执行与记账，待确认无外部调用方后可以通过独立变更下线上述兼容路由。

### 6. 审计记录、断点重试、心跳确认与安全回退

6.1 管理部署端必须按 `Agent host` 与能力分别记录目标版本、变更前原配置版本与快照摘要、各阶段结果及验证时间。
6.2 某能力在收敛中途失败后，管理部署端必须依据主机当前实际状态从缺项幂等重试，不得依赖强制全量重传 `agent-code` 掩盖系统依赖或策略缺项；前置依赖或策略校验未通过时，管理部署端不得打开对应运行开关（如 `STP_USB_NET_ENABLED`）。
6.3 对获准启用的能力，控制面仅在收到变更后产生的对应心跳能力断言（或约定只读探针通过）后才可以报告该能力就绪，等待超时时必须报告「待核验」；对站点显式禁用的能力，控制面不得等待启用能力断言。
6.4 本契约的「主机配置回退」界定为变更失败时的当次事务恢复，以及 `管理员` 显式触发的单 `Agent host` 受控配置回退；管理部署端执行回退时必须先持有第 4 节维护窗口与空闲核验，并在整个回退完成且窗口释放后才可以恢复派发或供网。
6.5 管理部署端与控制面不得因回退 `agent-code` 而自动撤销既有设备会话、覆盖站点能力策略或卸载共享系统包（如 `dnsmasq-base`、`iptables`、udev 规则）；管理部署端不得将 `/usr/local/sbin/stp-agent-priv` 回退至低于当前在跑 `agent-code` 所需 `capabilities` 子命令集合的版本。回退后状态无法核实时，控制面必须标记「待人工处理」。

## 备选方案与权衡

| 备选方案 | 放弃原因 |
|---|---|
| 沿用独立 Ansible 手动脚本或强制 `--force` 重传 Agent 代码 | `matched` 主机仍依赖人工二次运维，`--force` 仅覆盖代码而不处理系统包、wrapper 与主机策略。 |
| 恢复 ADR-0040 D8 已退役的通用 `host-resources` 层 | 重新引入跨主机非差异化大包身份耦合，且无法表达逐主机端口白名单、系统包与网络策略差异。 |
| 仿照 `flash-prereqs` 为 `usb_net` 再建一套专属路由与 `/hosts` 按钮 | 每增一项批量能力即增加一套脚本、API、进度状态机和前端按钮，导致主机运维面碎片化且缺少全局能力视图。 |
| 继续依赖静态 900s 窗口 TTL、仅查心跳能力判据与旧 HTTP 200 布尔聚合 | 异步安装/取消/回退超时或控制面重启时会过早放行认领，禁用回写失败前旧心跳会继续放行新供网，无 ID 的 200 部分失败会被前端与批量脚本误计为完全成功。 |
| 声明式能力注册表 + 同步代码/续期 `RunConsole` 双轨道 + DB 策略即时准入 + `/hosts` 能力矩阵统一承接 | 兼容既有同步调用方与异步实时日志，闭合全入口手动会话与窗口生命周期竞态，代价是需落地策略表、窗口租约续期、`precheck`/`update_agent` 门禁补齐与旧按钮迁移。 |

## 影响、落地与验收

本 ADR 已于 2026-12-07 经 PR #4381 独立复核通过（`93ca05471`）并由 Owner 裁决转 `Accepted`，按 [ADR-0058](./ADR-0058-planned-batch-execution.md) 拆分为可独立验收的实施单元推进（优先落地 `Host` 策略真源、`host_upgrade_gate`/续期、`RunConsole.cancel()` 释锁及 `precheck/sync.py` / `update_agent.yml` 门禁前置切片，再到声明式能力引擎与双轨道收敛，最后落地 `/hosts` 能力矩阵与存量 `flash` 前端按钮收编；拆批细化时同步明确 `_recover_unconfirmed_claims` 重投与在跑会话 `grant-renew` 在禁用切换瞬间的口径）。

- **`.53` 历史故障回归验收**：在可恢复空闲测试主机构造「代码已 `matched`、主机 `usb_net` 依赖缺失且控制面策略已批准启用」的初态；管理员在 `/hosts` 触发一次普通热更新，核对 `agent-code` 跳过同步传输、RunConsole 前置任务在持锁维护窗口内补齐 `stp-agent-priv` / 依赖 / `/etc/stp-usbnet.conf` / 开关并收到变更后 `usb_net` 心跳断言，随后在 `/devices` 开启一台支持设备的 USB 供网，验证网关、DNS、外网连通与关闭零残留。
- **能力矩阵、禁用即时准入阻断与无 ID 部分失败口径**：验证 `/hosts` 列表与详情准确呈现各能力状态；验证「DB 禁用目标已落库、主机旧心跳仍报 `usb_net`、远端回写因缺凭据失败」时，`/devices/bulk-usb-net`、新 `usb_net` `PlanRun` 准入派发及此前已物化 `RESERVED` 待认领 `JobInstance` 在 `agent_claim` 阶段均立即被阻止绑定或签发 `usbnet_grant`，而既有在跑供网会话经原归还路径收口、不依赖 `usb_net` 的普通 `JobInstance` 仍可正常认领且普通热更新代码层独立完成；验证「无 `capability_console_run_id` 的 HTTP 200 部分失败（`ok=true, converged=false, capability_status="blocked", MISSING_MANAGEMENT_CREDS`）」、「异步执行完成但心跳尚未确认（`capability_status="pending_verify", converged=false`）」及「无配置/无需动作主机返回 `capability_status="converged", converged=true`」下，前端批量、CLI 汇总与退出码及存量 `seed_and_smoke.py` 各自表现符合 2.1/2.3/2.5。
- **窗口续期、取消时序与全入口手动会话互斥验收**：覆盖「异步安装/回退超过初始 TTL 仍靠续期锁住窗口、阻止 `plan_dispatcher_sync` / `agent_claim` / `bulk-usb-net`」「`RunConsole.cancel()` 必须待子进程退出、清理/回退完成并执行 `on_complete` 释放后才解除窗口与结束客户端等待」「控制面重启恢复与旧 `holder` 迟到不误删新窗口」「零活跃 `JobInstance` 但有 `source="manual"` `usb_net` 会话时触发 `precheck/sync.py` 重启回退被拒绝」「Ansible `update_agent.yml` 开启 `agent_ensure_flash_prereqs`/`agent_configure_usbnet` 时 `upgrade-gate` 全程保持锁定至写入重启结束后释放且并发开启供网被拒」，以及 `abort_running_jobs=true` 先排空 `JobInstance` 后置收敛与首次安装只读残余核验三分支。
- **统一框架与存量 `flash` 收编验证**：同一能力收敛入口与 `/hosts` 交互覆盖 `usb_net` 与 `flash` 两类能力、离线主机 `flash` 补齐（经 `upgrade-gate` 与 `PENDING_HEARTBEAT_VERIFY`）及 `flash-prereqs/ensure` 与 `status` 兼容委托；注入包安装失败、并发请求、心跳超时与受限回退确认无误报就绪与无残留破坏。

## 关联实现/文档

- 热更新、准入与门禁服务：`backend/api/routes/hosts.py`、`backend/services/host_capabilities.py`、`backend/services/usbnet_host_probe.py`、`backend/services/host_updater.py`、`backend/services/host_upgrade_gate.py`、`backend/services/host_maintenance.py`、`backend/services/run_console.py`、`backend/services/agent_env_sync.py`、`backend/services/precheck/runner.py`、`backend/services/precheck/sync.py`、`backend/scripts/batch_hot_update.py`、`backend/scripts/seed_and_smoke.py`
- 存量前置通道与安装：`backend/services/flash_prereqs.py`、`tools/ansible/playbooks/converge_host_capabilities.yml`、`tools/ansible/playbooks/ensure_flash_prereqs.yml`、`tools/ansible/playbooks/update_agent.yml`、`tools/ansible/roles/agent_deploy/tasks/priv_wrapper.yml`
- Agent 能力与提权边界：`backend/agent/contracts/capabilities.py`、`backend/agent/stp_agent_priv.py`、`backend/agent/usb_net_manager.py`、`backend/agent/settings.py`
- 网络供给准入、互斥与主机模型：`backend/models/host.py`、`backend/api/schemas/host.py`、`backend/services/network_supply.py`、`backend/services/device_usbnet_bulk.py`、`backend/services/plan_dispatcher_sync.py`、`backend/services/agent_claim.py`
- 前端主机管理面：`frontend/src/pages/hosts/HostsPage.tsx`、`frontend/src/components/host/HostBulkActionBar.tsx`、`frontend/src/components/host/HostDetailDrawer.tsx`、`frontend/src/hooks/useHostOperations.ts`
- 关联决策：[ADR-0021](./ADR-0021-script-content-alignment-gate.md)、[ADR-0037](./ADR-0037-agent-host-privilege-boundary.md)、[ADR-0040](./ADR-0040-deployment-artifact-digest-protocol.md)、[ADR-0058](./ADR-0058-planned-batch-execution.md)、[ADR-0059](./ADR-0059-contract-and-sop-writing-conventions.md)、[ADR-0061](./ADR-0061-device-return-contract.md)、[ADR-0066](./ADR-0066-unified-network-supply-and-usb-net.md)
