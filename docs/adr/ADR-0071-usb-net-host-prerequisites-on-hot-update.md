# ADR-0071：统一主机能力前置收敛与热更新集成契约

- 状态：Proposed v0.4
- 优先级：P1
- 目标里程碑：M7
- 日期：2026-12-06
- 版本记录：
  - v0.4（2026-12-07 修订）：明确同步热更新向异步 `RunConsole` 移交 `host_upgrade_gate` 维护窗口所有权及前端/批量脚本等待终态口径，并补充 `flash-prereqs/status` 兼容端点、`MISSING_MANAGEMENT_CREDS` 双入口响应与 `flash` 探针共享契约约束。
  - v0.3（2026-12-07 修订）：回应 PR #4381 第二轮独立复核提出的 6 项阻塞歧义，明确同步热更新与异步 `RunConsole` 双轨道接口、控制面逐主机策略真源、与 ADR-0040 D3/D5 及 `agent_env_sync` 的边界、离线与 `abort_running_jobs` 精确语义、`flash` 心跳探针与旧按钮收编、回退事务边界，并按 ADR-0059 规范执行者名、术语限定与单句单规则格式。
  - v0.2（2026-12-07 修订）：将单点 USB 供网补齐升级为可扩展的通用主机能力前置框架与 `/hosts` 前端承接契约，规划收编存量 `flash` 前置入口。
  - v0.1（2026-12-06 初稿）：提出在普通热更新中补齐 USB 供网主机依赖并完成首轮独立复核。
- 决策者：Owner
- 标签：热更新, 主机能力, 前置依赖, 提权边界, 前端运维面
- 归属域：semantic-ownership network-supply
- 协同域：host-privilege-wrapper（ADR-0037）、flash-tool（ADR-0033/0063）；转 Accepted 前于 docs/design/2026-semantic-ownership.md 复核跨边界锚点

## 背景

`172-21-x-x` 的 Agent 代码已对齐，但缺少 USB 供网主机配置。运维手工补齐依赖后，第一次开启仍因 `Agent host` 尚未上报能力而被拒绝；收到新心跳后，设备 2269 通过网关、DNS、外网连通和关闭验证。现有架构存在两重结构性缺口：

1. **热更新与主机依赖割裂**：按 [ADR-0040](./ADR-0040-deployment-artifact-digest-protocol.md) D8，通用 `host-resources` 层已退役，`host_hot_update` 与 `batch_hot_update.py` 在 `agent-code` 摘要匹配时直接走零窗口 `no-op` 早退；按 [ADR-0037](./ADR-0037-agent-host-privilege-boundary.md)，常规热更新不触碰系统包与 root 属主配置。
2. **专用前置通道无法持续扩展**：平台此前为刷机前置单独建设了 `POST /api/v1/hosts/{host_id}/flash-prereqs/ensure`（经异步 `RunConsole` 执行 `ensure_flash_prereqs.yml`）与 `/hosts` 专属「刷机前置」按钮，而 `Host.agent_capabilities` 等能力事实尚未投影到 `/hosts` 界面；现行 `host_upgrade_gate` 也尚未与 `ADR-0066 v2.1` 无租约 `source="manual"` 设备会话建立双向互斥。若每新增一项主机级能力（如 `usb_net`、后续扩展采集或出口能力）都单独建通道与按钮，运维面和并发锁秩序将持续碎片化。

本提案在不恢复已退役通用资源包、不扩大 Agent 运行时权限、不破坏 B13（`#4212`）设备会话模型的前提下，确立声明式主机能力前置模型与 `/hosts` 前端承接契约。

## 决策（拟议）

### 1. 声明式主机能力注册表与 `flash` / `usb_net` 收编

1.1 控制面与管理部署端必须建立统一的主机能力前置注册表，首期注册 `usb_net` 并收编存量 `flash`（替代分散的 `flash-prereqs` 专属模式）。
1.2 后续新增主机级批量功能时，控制面不得为单个功能再建独立的后端专属接口，前端不得为单个功能再建专属按钮。
1.3 每个注册能力条目必须声明能力标识、目标组件版本或配置摘要、站点策略与逐 `Agent host` 目标状态来源、授权管理通道收敛单元（系统包、`stp-agent-priv` 版本、root 属主配置或 udev/NetworkManager 规则、受保护环境变量）、进程重启判定规则与只读核验判据。

### 2. 双轨道执行载体、`ADR-0040` 收敛门禁与环境变量划界

2.1 `POST /api/v1/hosts/{host_id}/hot-update` 必须保持向后兼容的同步响应形态（保留既有 `ok`、`converged`、`artifact_digest` 等字段）；当同时存在主机能力前置变更时，控制面必须通过授权异步 `RunConsole` 轨道执行依赖 `ansible` / SSH `become` 的系统与特权变更，并在热更新响应中附加 `capability_console_run_id`、`capability_room` 与分项状态字段。
2.2 若异步 `RunConsole` 任务成功启动，控制面路由层不得在 HTTP 返回前提前释放 `host_upgrade_gate` 维护窗口，控制面必须将同一 `holder` 的释放责任移交 `RunConsole` 终态回调（仅在未启动异步任务或启动失败时由路由 `finally` 释放，并辅以窗口租约过期兜底）。
2.3 前端与 `batch_hot_update.py` 在收到 `capability_console_run_id` 时，必须订阅或轮询该 `RunConsole` 至终态后再释放客户端并发槽位并汇总成功或失败结果，不得仅凭 HTTP 200 立即判为收敛完成。
2.4 控制面必须另行提供统一的能力前置对齐入口（单机与批量），使管理员在不重传 `agent-code` 的前提下对目标 `Agent host` 执行只读检查或按注册能力列表收敛前置环境，该入口与热更新前置阶段共用同一 `RunConsole` 与审计轨道。
2.5 仅当 `agent-code` 摘要匹配且该 `Agent host` 全部已注册且有明确目标态（启用或待收敛禁用）的能力前置均已确认就绪或确认按策略禁用时，控制面与 `batch_hot_update.py` 才可以执行零窗口 `no-op` 早退；只要任一能力存在缺失、待收敛禁用、冲突或待核验，控制面必须进入 `host_upgrade_gate` 维护窗口。
2.6 在 [ADR-0040](./ADR-0040-deployment-artifact-digest-protocol.md) D5 四入口中，`UI/API`（`host_hot_update`）、`batch_hot_update.py --direct` 与 `update_agent.yml` 必须联动评估并按授权触发主机能力前置收敛；`PlanRun` 准入修复通道 `backend/services/precheck/sync.py` 不得触发能力前置系统包或特权工具安装，仅保留既有脚本与代码同步。
2.7 控制面仅当 `agent-code`、受保护环境变量、系统用户组（如 `dialout`/`plugdev`）或受管前置配置发生要求重新加载进程的实际变更时，才可以重启 Agent 进程；所有已声明项均已满足且能力校验有效时，控制面必须跳过写入与重启。
2.8 控制面必须继续通过 `agent_env_sync.py` 同步全机群同值环境变量；逐 `Agent host` 差异能力开关（如 `STP_USB_NET_ENABLED`）必须加入 `agent_env_sync.py` 的 `PROTECTED_ENV_KEYS` 保护集，控制面与管理部署端仅可以按该 `Agent host` 策略写入安装目录 `.env` 文件，普通热更新的全机群环境变量同步不得覆盖保护键。

### 3. 逐 `Agent host` 策略权威源、授权边界与禁用收敛

3.1 控制面数据库中的逐 `Agent host` 能力策略表（由 `管理员` 经控制面接口管理，支持与站点基线配置对账）必须作为逐 `Agent host` 策略与目标态（启用 / 显式禁用 / 未配置）的唯一权威源，不得仅依赖临时命令行参数或静态脚本传参；控制面私钥不得离开控制面，验签公钥（`control_plane_verify_pubkey`）必须由控制面从服务端公钥源读取并下发。
3.2 管理部署端必须经站点授权的管理通道（`ansible` / 受控 SSH `become`）安装版本固定的系统依赖、`/usr/local/sbin/stp-agent-priv` 与 root 属主配置文件（如 `/etc/stp-usbnet.conf`）；`Agent` 不得写入 root 属主策略，管理部署端不得根据相邻物理口或其他 `Agent host` 的配置推断端口白名单或出口授权。
3.3 若控制面缺少 `ansible-playbook` / `sshpass`，或目标 `Agent host` 缺少具备授权写权限的 SSH / `become` 凭据（含仅配置非 root 密钥且 `become` 预检失败无免密 sudo 权限的情况），管理部署端必须暂停该主机依赖提权的能力前置变更并报告 `MISSING_MANAGEMENT_CREDS` 与具体缺项；若此时触发的是独立能力前置入口，控制面必须返回 `400` / `501`（附具体缺项），若触发的是 `hot-update` 且 `agent-code` 独立满足代码更新门禁，控制面可以完成代码更新并返回 `200`（在能力分项中报告 `MISSING_MANAGEMENT_CREDS`）。
3.4 若 `Agent host` 缺少 `usb_net` 等必需站点策略（如缺少 `allowed_usb_ports` 或 `usbnet_max_devices`）或已有配置与策略冲突，管理部署端必须暂停该能力启用并报告具体缺项或冲突原因，不得自动写入默认放行端口。
3.5 当控制面策略对某 `Agent host` 为「显式禁用」时，管理部署端必须保留禁用目标；若主机当前空闲无绑定且存在已开启的残余配置（如 `/etc/stp-usbnet.conf` 中 `usbnet_enabled=true`），管理部署端必须在维护窗口内将其主动收敛写回 `usbnet_enabled=false` 并关闭对应运行开关（如 `STP_USB_NET_ENABLED`）。控制面仅在核实主机实际已禁用、无对应绑定且当前心跳未声明该能力后，才可以报告「按策略禁用」；实态不符时控制面必须报告「策略冲突」，实态未知时控制面必须报告「待核验」。

### 4. 并发互斥、只读核验、离线兼容与中止语义

4.1 控制面必须使 `host_upgrade_gate`、能力前置收敛与 [ADR-0066](./ADR-0066-unified-network-supply-and-usb-net.md) 的 `network_supply` / `bulk-usb-net` 共享双向维护窗口互斥：主机处于热更新或能力前置维护窗口内时，控制面必须拒绝新的设备联网启用或任务认领。
4.2 管理部署端在执行会写入主机前置或重启 Agent 的变更前，必须复核主机当前是否存在活跃 `JobInstance`、未释放受管设备网络会话及本地主机绑定：
   - 存在未进入终态的活跃 `JobInstance` 时，控制面必须在普通热更新与前置对齐中拒绝并发变更并返回可重试延期。
   - 不存在活跃 `JobInstance`、但存在未释放 `source="manual"` 设备网络会话（如手动 `usb_net` 或手动 `wifi`）时，控制面必须拒绝任何会改写受管网络配置或重启 Agent 进程的热更新与前置变更并明确列出占用会话；控制面与管理部署端在热更新和前置收敛中不得擅自拆除既有设备会话。
   - 首次安装或 `stp-agent-priv` 处于禁用态导致 `usbnet-status` 拒绝服务时，管理部署端必须经授权管理通道执行只读检查，联合核对主机绑定台账文件与内核网络接口、受控网桥成员等实际状态；管理部署端仅在证实无绑定记录且无受管网络残留时才可以判为空闲，不得把探测失败返回的空列表解释为无绑定，探测异常或存在孤立残留时必须标记延期或待人工处理。
4.3 当 `管理员` 在代码热更新入口显式指定 `abort_running_jobs=true` 时，控制面必须先按 [ADR-0021](./ADR-0021-script-content-alignment-gate.md) 流程排空全部活跃 `JobInstance`；仅当活跃 `JobInstance` 已全部排空归零、维护窗口锁取得且按 4.2 确认不存在未释放 `source="manual"` 会话阻塞时，控制面才可以继续执行能力前置收敛；排空未完成期间控制面必须按 `HOST_ABORT_PENDING` 拒绝并提示重试，管理部署端在能力前置阶段不得将中止参数用于强拆 `source="manual"` 设备供网会话。
4.4 控制面在热更新入口（`hot-update`）必须维持目标 `Agent host` 状态为 `ONLINE` 的前提；独立能力前置对齐入口（含收编后的 `flash` 前置）可以针对「已安装 Agent（含 `OFFLINE`）且管理通道 SSH 可达」的 `Agent host` 执行系统环境前置补齐，执行前管理部署端仍必须满足 4.2 空闲与只读残余核验及维护窗口互斥，离线主机完成后控制面必须标记能力为 `PENDING_HEARTBEAT_VERIFY` 直至主机重新上线并由心跳或只读探针确认。

### 5. 心跳能力探针、`/hosts` 能力矩阵投影与统一前端承接

5.1 `Agent` 必须为注册能力（含 `usb_net` 与 `flash`）提供轻量只读运行探针并在心跳周期权威上报 `agent_capabilities`（其中 `flash` 探针校验的包列表与 udev 规则必须与 Ansible `group_vars` 共用 `backend/agent/contracts/` 共享契约并配备对称测试）；控制面同时必须持久化每台 `Agent host` 各注册能力的收敛阶段、目标/当前摘要、缺项明细与确认时间。
5.2 控制面必须在主机列表投影与单机详情接口中暴露轻量能力就绪矩阵（列表投影严控字节体积预算，`agent_capabilities` 与分能力状态摘要入列表，完整缺失项与配置明细入详情接口）。
5.3 前端必须在 `/hosts` 列表、筛选器、主机详情抽屉与批量操作栏承接能力矩阵展示（区分「代码已对齐 / 代码漂移」与各能力的「已就绪 / 未补齐（含缺项）/ 按策略禁用 / 策略冲突 / 待核验」），并在 `/hosts` 提供统一的「热更新 / 主机能力收敛」交互与逐台实时日志/分项结果展示（复用 `RunConsole` 与批量结果汇总，缺管理凭据或策略缺项时在变更前提示并引导补齐）。
5.4 在同一前端交互切片落地统一能力选择与收敛入口时，前端必须将原独立的「刷机前置」按钮收编入统一能力选择器，前端不得继续保留或新增分散的前置专用按钮；迁移窗口期内后端必须保留 `POST /api/v1/hosts/{host_id}/flash-prereqs/ensure` 与 `GET /api/v1/hosts/{host_id}/flash-prereqs/status` 兼容路由并委托同一能力前置服务执行与记账，待确认无外部调用方后可以通过独立变更下线上述兼容路由。

### 6. 审计记录、断点重试、心跳确认与安全回退

6.1 管理部署端必须按 `Agent host` 与能力分别记录目标版本、变更前原配置版本与快照摘要、各阶段结果及验证时间。
6.2 某能力在收敛中途失败后，管理部署端必须依据主机当前实际状态从缺项幂等重试，不得依赖强制全量重传 `agent-code` 掩盖系统依赖或策略缺项；前置依赖或策略校验未通过时，管理部署端不得打开对应运行开关（如 `STP_USB_NET_ENABLED`）。
6.3 对获准启用的能力，控制面仅在收到变更后产生的对应心跳能力断言（或约定只读探针通过）后才可以报告该能力就绪，等待超时时必须报告「待核验」；对站点显式禁用的能力，控制面不得等待启用能力断言。
6.4 本契约的「主机配置回退」界定为变更失败时的当次事务恢复，以及 `管理员` 显式触发的单 `Agent host` 受控配置回退；管理部署端执行回退时必须先通过第 4 节空闲与会话核验，并仅恢复已记录的上一版已批准受管配置（如 `/etc/stp-usbnet.conf` 与能力运行开关）。
6.5 管理部署端与控制面不得因回退 `agent-code` 而自动撤销既有设备会话、覆盖站点能力策略或卸载共享系统包（如 `dnsmasq-base`、`iptables`、udev 规则）；管理部署端不得将 `/usr/local/sbin/stp-agent-priv` 回退至低于当前在跑 `agent-code` 所需 `capabilities` 子命令集合的版本。回退后状态无法核实时，控制面必须标记「待人工处理」。

## 备选方案与权衡

| 备选方案 | 放弃原因 |
|---|---|
| 沿用独立 Ansible 手动脚本或强制 `--force` 重传 Agent 代码 | `matched` 主机仍依赖人工二次运维，`--force` 仅覆盖代码而不处理系统包、wrapper 与主机策略。 |
| 恢复 ADR-0040 D8 已退役的通用 `host-resources` 层 | 重新引入跨主机非差异化大包身份耦合，且无法表达逐主机端口白名单、系统包与网络策略差异。 |
| 仿照 `flash-prereqs` 为 `usb_net` 再建一套专属路由与 `/hosts` 按钮 | 每增一项批量能力即增加一套脚本、API、进度状态机和前端按钮，导致主机运维面碎片化且缺少全局能力视图。 |
| 声明式能力注册表 + 同步代码/RunConsole 前置双轨道 + `/hosts` 能力矩阵统一承接 | 兼容既有同步热更新与异步实时日志，共用安全边界与维护窗口，解决长期扩展问题；代价是需建立控制面逐主机策略表与能力读模型投影并收编存量 `flash-prereqs`。 |

## 影响、落地与验收

本提案当前处于规划阶段，按 [ADR-0058](./ADR-0058-planned-batch-execution.md) 先经独立复核与 Owner 裁决，再拆分为可独立验收的实施单元（`Host` 能力策略/读模型与 `host_upgrade_gate` 双向互斥 → 声明式能力引擎与热更新/RunConsole 双轨道编排 → `/hosts` 能力矩阵与统一收敛前端及存量 `flash` 收编）。

- **`.53` 历史故障回归验收**：在可恢复空闲测试主机构造「代码已 `matched`、主机 `usb_net` 依赖缺失且控制面策略已批准启用」的初态；管理员在 `/hosts` 触发一次普通热更新，核对 `agent-code` 跳过同步传输、RunConsole 前置任务补齐 `stp-agent-priv` / 依赖 / `/etc/stp-usbnet.conf` / 开关并收到变更后 `usb_net` 心跳断言，随后在 `/devices` 开启一台支持设备的 USB 供网，验证网关、DNS、外网连通与关闭零残留。
- **能力矩阵、禁用收敛与缺项门禁**：验证 `/hosts` 列表与详情准确呈现各能力状态（就绪 / 缺失明细 / 按策略禁用 / 策略冲突 / 待核验 / 待心跳核验）；对站点显式禁用主机验证空闲时回写禁用状态或报冲突，且普通热更新代码独立完成不等待 `usb_net` 心跳；对缺管理凭据、无免密 `become` 或缺策略主机验证代码层与前置层的正确解耦降级。
- **并发互斥与 `abort_running_jobs` 验证**：覆盖存在活跃 `JobInstance`（含 `abort_running_jobs=true` 排空过程与排空后衔接）、仅存在 `source="manual"` `usb_net` 会话（不得强拆）、首次安装只读残余核验（无残留 / 孤立绑定 / 探测失败三分支）与维护窗口内禁止新增 `usb_net` 会话。
- **统一框架与存量 `flash` 收编验证**：同一能力收敛入口与 `/hosts` 交互覆盖 `usb_net` 与 `flash` 两类能力及离线主机 `flash` 补齐；验证 `precheck/sync.py` 不触发系统包变更；注入包安装失败、并发请求、心跳超时与受限回退（保留共享包且受 wrapper 最小能力约束）确认无误报就绪与无残留破坏。

## 关联实现/文档

- 热更新与门禁路由/服务：`backend/api/routes/hosts.py`、`backend/services/host_updater.py`、`backend/services/host_upgrade_gate.py`、`backend/services/agent_env_sync.py`、`backend/services/precheck/sync.py`、`backend/scripts/batch_hot_update.py`
- 存量前置通道与安装：`backend/services/flash_prereqs.py`、`tools/ansible/playbooks/ensure_flash_prereqs.yml`、`tools/ansible/playbooks/update_agent.yml`、`tools/ansible/roles/agent_deploy/tasks/priv_wrapper.yml`
- Agent 能力与提权边界：`backend/agent/contracts/capabilities.py`、`backend/agent/stp_agent_priv.py`、`backend/agent/usb_net_manager.py`、`backend/agent/settings.py`
- 网络供给互斥与主机模型：`backend/models/host.py`、`backend/api/schemas/host.py`、`backend/services/network_supply.py`、`backend/services/device_usbnet_bulk.py`
- 前端主机管理面：`frontend/src/pages/hosts/HostsPage.tsx`、`frontend/src/components/host/HostBulkActionBar.tsx`、`frontend/src/components/host/HostDetailDrawer.tsx`、`frontend/src/hooks/useHostOperations.ts`
- 关联决策：[ADR-0021](./ADR-0021-script-content-alignment-gate.md)、[ADR-0037](./ADR-0037-agent-host-privilege-boundary.md)、[ADR-0040](./ADR-0040-deployment-artifact-digest-protocol.md)、[ADR-0058](./ADR-0058-planned-batch-execution.md)、[ADR-0059](./ADR-0059-contract-and-sop-writing-conventions.md)、[ADR-0066](./ADR-0066-unified-network-supply-and-usb-net.md)
