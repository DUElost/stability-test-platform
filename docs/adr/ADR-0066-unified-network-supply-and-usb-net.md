# ADR-0066：统一网络供给模块（WiFi 与 USB 反向供网）及出口策略预留

- 状态：**Accepted** v2.1（2026-12-02 Owner 首期收窄裁定，锚定 `#4212` `issuecomment-7338548399`；经 `B13-S1` `#4328`、`B13-S2` `#4332`、`B13-S3` 三枚 Draft PR 待复核；未合入与人工复核通过前不改变现行基线）
- 优先级：P2
- 目标里程碑：M7
- 日期：2026-11-26
- 版本记录：
  - v2.1（2026-12-02 Owner 首期收窄裁定，见 `#4212` [issuecomment-7338548399](https://github.com/DUElost/stability-test-platform/issues/4212#issuecomment-7338548399)）：收敛首期直接交付边界，仅保留两个用户入口并去除独立选机弹窗、USB 建池/选池与长期网络策略复杂度：① **Plan 内置无池直连**：在 Plan 前置步骤加入 `setup_network` 后，平台调度器与 `PlanExecute` 不得要求为 `usb_net` 创建或选择 `resource_pool`（`device_network_session.resource_pool_id` 对 `usb_net` 允许 `NULL`），调度器自动为其装配受保护 `teardown_network(mode='disarm')` 收尾；② **`/devices` 复用筛选与批量操作**：直接复用 `/devices` 项目/主机/机型筛选、`selection-preview` 与按主机分组批量脚本执行通道（`POST /api/v1/devices/bulk-usb-net`（与 `bulk_skip_oobe` 同级限 `require_admin`）+ Agent `bulk_usb_net` RPC），提供「开启 USB 供网」「关闭 USB 供网」直接操作与原地逐台结果展示（`<Usb />` / `<Wifi />` 图标区分），移除 `/network-supply` 的独立手动开启选机弹窗与新建 `usb_net` 池表单（保留 WiFi 池配置、全网会话监控与强释/审计放行兜底；后端 `POST/PUT /api/v1/resource-pools` 对 `usb_net` 建池接口收口与历史池退役留作兼容后置，由 `v2.1` 首期之后统一下线）；③ **所有权与无租约手动状态**：手动开启的 `usb_net`（`source="manual"`）允许无 `MAINTENANCE` 独占租约且无 TTL 过期、保持至手动关闭；兼容 Plan 通过 `network_session["reused_manual"]` 复用既有手动连接并在结束后保留；计划自己开启的连接由该计划自动关闭；设备正被依赖该连接的任务占用时，批量关闭返回 `DEVICE_IN_USE`；`flash_firmware` 前由平台自动触发 `pre_flash_cleared` 退网校验并恢复纯 `ADB`；保留宿主能力/白名单授权、`stp-agent-priv` 隔离、开启后默认网络/真实出口核验与 ADR-0061 失联欠账清偿闭环；④ **显式后置**：`device_desired_network` 长期策略表、跨 WiFi/USB 池覆盖与任务后自动恢复原策略、设备重启后无限期自动重建、`usb_net` VPN 出口与统一 WiFi 产品重构、以及关闭后端 `resource_pool` `usb_net` 建池兼容口从首期后置。
  - v2.0（2026-12-02 修订草案，按 PR #4319 复核收口全部 P1/P2）：依据一线试用复盘与 `/grill-me` 需求对齐修订 D1–D7 / D8 / §5：① `resource_pool` 收敛为仅管理外部路由器配置差异化的 `wifi` 池，`usb_net` 作为 `Agent host` 固有能力彻底脱离手工建池（以 `resource_type="usb_net"` + `egress` 直选，参数由宿主机 `/etc/stp-usbnet.conf` 与 `Host.usbnet_max_devices` 权威约束，`DeviceDesiredNetwork` 与 `DeviceNetworkSession` 对 `usb_net` 允许 `resource_pool_id = NULL`）；② 新增 `device_desired_network` 表达无 TTL、不占用 `DeviceLease(MAINTENANCE)` 的设备期望网络态作为主体（替代原 4h `manual_network_supply` 独占调试锁，保留强释与专用审计放行兜底），拆分为 `RESERVED` 与运行态两组部分唯一索引消除时点 1 冲突、补充 `PROVISION_FAILED` 先双侧回滚后上报（回滚失败直转 `RELEASE_FAILED` + 欠账）、补齐心跳 `pending_device_network_provisions` 下发（含 `USBNET_EGRESS_COOLDOWN` 冷却暂缓）与 Agent 后台线程池异步建网及 `provision-report` 回报；③ 确立普通离线与同方式/同池兼容 `PlanRun` 复用设备期望网络（跑完不拆网；`disable` 遇在跑 `JOB` 租约延迟至终态退网）、异池/异方式覆盖 `PlanRun` 借助 `saved_desired_{type,egress,pool_id,generation}` 快照于终态/清偿收口后按最新意图恢复、`source="device"` `usb_net` 失联转欠账新建 `MAINTENANCE` 欠账租约并回填 `lease_id`、以及 `flash_firmware` 准入预清并等待全部未释 `wifi`/`usb_net` 会话退网（关机设备需强释/审计放行解除）的完整仲裁；④ 将 `/devices`（复用既有「网络」列、项目筛选与跨页 `selection-preview`）设为批量启停网络主操作面（开放给 `普通登录用户` 选用去密池与 `usb_net` 直连），`/network-supply` 聚焦 `wifi` 供给池配置、全网会话监控与高危审计放行（限 `管理员`）。
  - v1.1（2026-11-27）：Owner 依据 PR #4213 / B13 #4212 规划复核裁决勘误 D6.2 / D6.3 / §5 Phase 1b：① 因 `lease_generation` 按设备单调递增、不能跨设备比较，`revocation_state` 单调代次水位收敛为仅按 `device_serial` 索引（`min_allowed_generation_by_serial`），移除按 `usb_devpath` 索引的水位，物理口互斥由 `active_bindings` 单口唯一占用保障；② 明确可执行 sysfs 校验（经 `realpath` 解析内核 `/sys/class/net/<iface>`、`device` 与 `driver` 符号链接并限定目标位于 `/sys/devices/` 与 `/sys/bus/usb/drivers/`，叶子属性经 `dir_fd` + `O_NOFOLLOW` 读取）；③ 补齐 `usbnet-teardown` 无条件推进 `min_allowed_iat_by_egress` 覆盖已签发但尚未挂桥授权、`attaching` 满额重入与预写未入桥 `detached_unbridged` 收敛，以及「先 `down` → 挂桥 → 回读 `brport/isolated == "1"` → `up`」隔离前置判据。
  - v1.0（2026-11-27）：第四轮独立复核通过（`f6e9252e1`），Owner 同日裁决转 `Accepted`（确认采纳全文与 Phase 1 允许登记 `wifi+vpn` 池），同步补入两项非阻塞表述收紧（首签 `usb_devpath` 取自最近心跳 USB 拓扑；已签发 `usbnet_grant` 会话回收撤销义务总则），在 `docs/design/2026-semantic-ownership.md` 登记 `network-supply` 归属域并在 ADR-0063 关联区交叉引用 D4.5 对 D3.11 的受限增补。
  - v0.4（2026-11-27）：按 PR #4185 三轮独立复核（`31a02fd05`）收口三项 P1 阻塞与两项 P2 契约冲突。
  - v0.3（2026-11-27）：按 PR #4185 二轮独立复核（`96434a79`）与 Owner 跨轨协调记录修订。
  - v0.2（2026-11-26）：按 PR #4185 一轮独立复核（`52f3242c2`）收口四项 P1 阻塞与三项 P2 契约补充。
  - v0.1（2026-11-26）：初稿，完成架构分支对齐与本机双机实证。
- 决策者：Owner
- 标签：网络供给, WiFi, USB 反向供网, 资源池, Agent 主机, 提权边界
- 归属域：semantic-ownership network-supply
- 关联：
  [ADR-0019](./ADR-0019-android-device-lease-and-capacity-scheduling.md)（设备租约与容量调度）；
  [ADR-0020](./ADR-0020-plan-step-one-shot-migration.md)（PlanStep 与参数约束）；
  [ADR-0023](./ADR-0023-script-traceability.md)（脚本溯源与 `ResourceAllocation` 事实源）；
  [ADR-0031-A](./ADR-0031-A-appendix-phase3-core-write-tools.md)（AI 助手派发工具面 `wifi_pool_id`）；
  [ADR-0037](./ADR-0037-agent-host-privilege-boundary.md)（Agent host 提权边界 `stp-agent-priv`，本 ADR D6 拟增补 `usbnet-*` 白名单子命令草案）；
  [ADR-0042](./ADR-0042-settings-convergence-and-bare-read-boundary.md)（分域 Settings 收敛）；
  [ADR-0051](./ADR-0051-release-unit-and-content-addressing.md)（发布单元与脚本版本化）；
  [ADR-0054](./ADR-0054-agent-control-plane-shared-contracts.md)（Agent 与控制面共享契约包）；
  [ADR-0058](./ADR-0058-planned-batch-execution.md)（批次交付流程）；
  [ADR-0059](./ADR-0059-contract-and-sop-writing-conventions.md)（契约写作约定）；
  [ADR-0061](./ADR-0061-device-return-contract.md)（设备归还契约、欠账租约、`ReturnDebtConsumer` 清偿与 `apply_late_confirmed`）；
  [ADR-0063](./ADR-0063-vbus-cycle-flash-without-adb.md)（`vbus_cycle` 刷机，本 ADR D4.5 对 D3.11 增补 `usb_net` 人工放行未验证态的切电前本机复核，不动 D7.3）；
  [ADR-0065](./ADR-0065-graceful-abort-critical-section-and-finishing-projection.md)（Accepted v1.0，A 类 `teardown_disarm` `FinishingGuard` 收尾保护）；
  `#3856`（心跳不得因 `MAINTENANCE` 租约钉死挪机设备 `host_id`）、`#3904`（`/devices` 区分测试中 / 归还欠账 / 维护占用）、`#4182` / `#4195`（展锐实机联合探路与五层参数合并序）；
  `backend/models/resource_pool.py`、`backend/services/resource_pool.py`、`backend/services/admission_pump.py`、`backend/services/agent_claim.py`、`backend/services/agent_completion.py`、`backend/services/device_return.py`、`backend/services/lease_manager.py`、`backend/services/plan_wifi.py`、`backend/services/plan_dispatcher_core.py`、`backend/services/plan_dispatcher_sync.py`、`backend/agent/device_return.py`、`backend/agent/stp_agent_priv.py`、`frontend/src/pages/wifi/WifiPage.tsx`

---

## 1. 背景与实测证据（2026-11-26，基线 `origin/main@f11ecf3dc`）

### 1.1 业务场景与问题本质

STP 平台中，绝大多数稳定性专项（离线 Monkey、Aging DDR、GPU、PowerCycle、刷机等）无需设备联网；对时已由 `sync_device_time` 通过本地 `cmd alarm` 脱网完成，APK 与资源由 `adb push` 下发。真正需要设备联网的仅限少数特定专项：

1. **联网 Monkey 专项**：需要基础外网访问，部分场景关注 App 联网压测而非 WiFi 硬件本身；
2. **MTBF 专项**：依赖真实 `wlan0` 连接与套件 `UiAutomatorTestData.xml` 中的 `wifiName`/`wifiPWD` 配置，测试对象包含无线链路与功耗路径；
3. **在线视频待机专项（如定时浏览 YouTube）**：以普通网络访问为主，同时需要海外出口（VPN 链路）的扩展空间。

现状存在两方面结构性矛盾：
- **机房无线 AP 瓶颈 vs 宿主宽带闲置**：高密度测试机房的无线路由器带机量与速率受限，而挂载设备的 Linux Agent host 普遍具备高带宽有线网络；
- **模型泛化但产品面窄化**：数据库层早已采用泛化的 `resource_pool`（含 `resource_type` 与 `config: JSONB`）与 `resource_allocation` 表，但前端页面（`/wifi`）和调度胶水（`wifi_pool_id`、`plan_wifi.py`）仅暴露单一的 WiFi 供给形态，缺少按「接入方式 × 出口策略」统一建模以及对当前启用供网设备的集中观测与回收面。

与此同时，**WiFi 模块不能被 USB 反向供网替代**：MTBF 套件强依赖 `wlan0`、长稳需真实覆盖 WiFi 驱动/固件/休眠唤醒路径、部分系统组件（如 `com.mediatek.ims`）显式监听 `TRANSPORT_WIFI`，且 `connect_wifi` 免 root、重启可自连。因此正确方向是将原「WiFi 资源池」升格为统一的 **网络供给（Network Supply）** 模块，把 **WiFi** 与 **USB 反向供网** 作为平级子模块共存，并与 **出口策略（`direct` / `vpn`）** 正交解耦。

### 1.2 真机实验与代码事实

| # | 事实 | 来源 |
|---|---|---|
| F1 | 在本机离线实机（样机 A，MTK `HNMLD-M1`，Android 16 / SDK 36，root adbd，`wlan0 DOWN`，无 VPN）上实测：`svc usb setFunctions rndis` 切换为 `rndis,adb` 后 ADB 在 **3.07s** 内重连；Android 侧 `EthernetTracker` 的接口匹配正则为 `(usb\|eth)\d+`，将设备侧 `rndis0` 改名为 `usb0` 后，Android 原生 `EthernetTracker` + `IpClientManager` 在 **3s** 内自动完成 DHCP 并向 `ConnectivityService` 注册 `Active default network`（`Transports: ETHERNET`，`NOT_METERED & INTERNET & NOT_VPN`）。实测 `ping` 宿主 RTT **0.36 ms**、公网 `223.5.5.5` **19.75 ms**、`www.baidu.com`（DNS + ICMP）**21.47 ms**、`HTTP HEAD www.baidu.com` 返回 `200 OK`，Host→Android 实测下行吞吐 **260.9 Mbps（31.1 MB/s）**（同期同机连接 5G WiFi 的样机 B 链路协商速率为 Tx 78 / Rx 14 Mbps）。 | 2026-11-26 本机实机实验（已全量无痕清理） |
| F2 | 在本机双机（样机 A + 样机 B）上实测宿主单网桥（`br-stpusb-exp`）+ 单份 DHCP-only `dnsmasq`（`--port=0`，不占宿主 53 端口）+ 单条 `MASQUERADE` NAT：两台设备同时获派 `10.200.x.x` 独立地址并并发访问外网正常；执行 `svc usb setFunctions` 恢复纯 `adb` 后两机均完全回退至实验前状态。 | 2026-11-26 本机双机并发实验 |
| F3 | 对比实测 `adb reverse` + 宿主 HTTP 代理 + `settings put global http_proxy`：在离线样机 A 上 `ConnectivityManager` 仍报 `Active default network: none`，ICMP 与 DNS 全不可达，无法作为通用 Android 上网主方案。 | 2026-11-26 本机对比实验 |
| F4 | `usb_net` 实测工程约束：① `ip link set rndis0 name usb0` 强依赖设备 root（`CAP_NET_ADMIN`）；② 切 `rndis,adb` 会闪断 ADB 2–3s 且 USB PID 由 `0e8d:201c` 变为 `0e8d:2005`；③ 设备重启后恢复纯 `adb` 且 `usb0` 消失；④ 国内直连无翻墙时，Android 16 默认探测 `gstatic.com` 失败导致 `VALIDATED` 标志未点亮（普通 TCP/DNS/HTTP 正常，强校验 `NET_CAPABILITY_VALIDATED` 的任务受影响）。 | 2026-11-26 本机实测 |
| F5 | `backend/models/resource_pool.py` 已定义 `resource_pool(resource_type, config, max_concurrent_devices, host_group, is_active)` 与 `resource_allocation(job_instance_id, resource_pool_id, device_id, allocated_params)`；`/api/v1/resource-pools/available` 已通过 `PUBLIC_CONFIG_KEYS` 白名单向非管理员剥密返回可用池。 | `resource_pool.py`、`resource_pools.py` |
| F6 | `backend/agent/stp_agent_priv.py`（ADR-0037）是唯一被 NOPASSWD sudoers 授权的提权入口，其信任边界建立在 root 属主配置文件冻结而非 Agent 可写配置（如 D8 `usb-power` 以 root 属主映射为真源，调用方参数仅作预期比对）；`Host.agent_capabilities`（#4044）已在每拍心跳权威声明当前 Agent 实例支持的能力列表。 | `stp_agent_priv.py`、`ADR-0037`、`host.py` |
| F7 | 现行作业租约与归还生命周期为三段式：`admission_transaction`（`Host → Device` 锁序）只写 `PENDING` Job 与 `ResourceAllocation`，尚无 `JOB` 租约；`agent_claim.py:517-534` 在 Agent 认领时才创建 `DeviceLease(JOB)` 与 `fencing_token`；`agent_completion.py:557-572` 经 `handle_job_lease_release` 统一裁定释放或原地转换为 `MAINTENANCE` 欠账租约（推进 `lease_generation`）；`device_return.py:963-987` 的 `apply_discharge_sync` 校验当前欠账令牌且跳过未在 `FAMILY_STEPS`/`ONBOARDED` 登记的专项；`device_return.py:1133-1190` 的 `apply_late_confirmed` 可凭匹配的原 Job 令牌关闭欠账并在余债为零时释放欠账租约。 | `admission_pump.py`、`agent_claim.py`、`agent_completion.py`、`device_return.py` |

---

## 2. 决策

> 以下 D1–D8 节规则句遵循 [ADR-0059](./ADR-0059-contract-and-sop-writing-conventions.md) 写作约定：仅使用「必须 / 不得 / 建议 / 可以」，并明确执行者。

### D1 顶层架构与正交分层（设备网络主体 × 接入方式 × 出口策略）

1. 控制面与前端必须将「Android 设备的网络状态控制」作为网络供给域的主体，并将 `PlanRun` 内的 `setup_network` / `teardown_network` 收敛为任务周期内的快捷前置与临时覆盖；控制面与前端不得要求 `usb_net` 复用「路由器供给池」的人工建池流程。
2. 平台网络供给包含两个平级接入方式，并与出口策略 `egress ∈ {"direct", "vpn"}` 正交解耦：
   - `"wifi"`：设备通过 `wlan0` 接入无线 AP；由于无线路由器存在独立 SSID、密码、带机量与旁路由出口差异，控制面与 `管理员` 必须继续使用 `resource_pool`（`resource_type = "wifi"`）管理 WiFi 供给池，控制面在新建与启用供给池接口时不得再创建 `resource_type = "usb_net"` 记录（历史存量记录仅保留只读外键兼容）；
   - `"usb_net"`：设备通过 USB RNDIS（`rndis0 → usb0`）接入所属 `Agent host` 的本地 NAT 网桥；`usb_net` 属于 `Agent host` 固有联网能力，其网桥名、保留子网、上游 DNS 与单机并发硬上限 `usbnet_max_devices` 必须以宿主机 root 属主 `/etc/stp-usbnet.conf` 为唯一参数真源，控制面与用户直接以 `(resource_type = "usb_net", egress)` 选用，不得要求关联 `resource_pool_id`。
3. 出口策略在 WiFi 池上存放于 `resource_pool.config.egress`，在设备期望态与会话上存放于显式 `egress` 列，合法值枚举为 `"direct"`（缺省，普通直连）与 `"vpn"`（预留，YouTube 等海外访问出口）。历史记录缺少 `config.egress` 键时，控制面必须将其等同于 `"direct"` 处理。
4. Phase 2 启用 `"vpn"` 出口时，平台必须优先采用**网关侧出口分流**（`usb_net` 在 `Agent host` 侧经独立出口网桥或策略路由导向透明代理/TUN；`wifi` 指向已配置海外旁路由的专属 SSID），控制面与 `Agent` 不得将「在测试机上安装并分发第三方 VPN 应用及订阅凭据」作为平台主路径。
5. 未启用网络供给的离线 `PlanRun`（如离线 Monkey、Aging DDR、PowerCycle、普通测试）不得消耗额外配额或擅自改动设备既有的期望网络状态；`Agent` 不得对既无设备期望网络又无任务网络分配的设备修改 USB 复合模式或 WiFi 状态。
6. 参数合并序与项目解耦：网络供给池必须保持与测试项目正交（不隶属于项目实体），派发期参数注入必须遵循 `#4182 Phase 3`（[ADR-0067](./ADR-0067-project-log-profile-and-param-layering.md)）在 `plan_dispatcher_core.py` 维护的唯一五层合并序。

### D2 设备期望网络态主体、三时点交接、非阻塞互斥与单机配额

1. 网络供给必须以「设备期望网络态（主路径）」为核心，并兼容「`PlanRun` 任务级快捷前置/临时覆盖（辅助路径）」两种入口：
   - **设备期望网络态入口（主路径）**：`普通登录用户` 或 `管理员` 可以按项目、主机、机型或勾选对一台或多台在线未退役设备批量启用或关闭目标网络（`"usb_net"` 直连或已启用的 `wifi` 池）；该状态无 TTL 自动过期，且**不得占用 `DeviceLease(MAINTENANCE)`**，已启用期望网络的设备必须继续保持对普通离线与兼容联网 `PlanRun` 的可派发能力；
   - **任务级快捷入口（辅助路径）**：`PlanRun` 可以在准入物化事务内选用 `network_supply_mode = "usb_net"` 或 `network_pool_id`（`wifi` 池），并在任务认领与执行期按需复用设备既有期望态或临时覆盖切换，在 `teardown`（接入 ADR-0065 A 类 `teardown_disarm`）与 Job 终态完成临时会话核销或恢复。
   - **废弃独占调试锁**：控制面必须用上述无 TTL、非独占的设备期望网络态（`source = "device"`）替代 v1.1 的 4h `manual_network_supply` `DeviceLease(MAINTENANCE)` 独占调试锁，仅保留「强制释放」与「专用审计放行」作为异常失联或残留卡死的运维兜底。
2. 控制面必须新增设备期望网络表 `device_desired_network`（`device_id` 主键、单数表名），作为设备长期期望连网配置的唯一权威；同时沿用 `device_network_session` 作为运行时受管硬件/网络绑定台账：
   - `device_desired_network` 必须包含 `device_id`、`resource_type`（`"wifi"` | `"usb_net"`）、`egress`（`"direct"` | `"vpn"`）、`resource_pool_id`（`wifi` 时非空、`usb_net` 时为 `NULL`）、`desired_generation`、`enabled_by`、`enabled_at`、`last_error` 与 `updated_at`；数据库 `CHECK` 约束必须强校验 `(resource_type = 'wifi' AND resource_pool_id IS NOT NULL) OR (resource_type = 'usb_net' AND resource_pool_id IS NULL)`；
   - `device_network_session` 必须支持 `resource_pool_id` 可空（与上述相同 `CHECK` 规则）、`source ∈ {"device", "job", "manual"}`（其中 `"manual"` 仅作存量过渡兼容）、新增状态 `"PROVISION_FAILED"`（表示异步建网在完成无残留双侧回滚后失败）、新增 `release_reason`（`"desired_cleared"`、`"pre_flash_cleared"`、`"temp_plan_replaced"`），以及记录被异池 `PlanRun` 临时覆盖前原期望态的 `saved_desired_pool_id`、`saved_desired_type`、`saved_desired_egress` 与 `saved_desired_generation`；
   - **数据库 `CHECK` 约束**：`lease_id IS NULL` 仅可以出现在以下三类会话中：① `source = 'device' AND (resource_type = 'wifi' OR status != 'RELEASE_FAILED') AND generation IS NOT NULL`（即设备级 `wifi` 全生命周期——含失联 `RELEASE_FAILED`——均不建 `DeviceLease` 且保持 `lease_id IS NULL`，而 `source = 'device'` 的 `usb_net` 仅在尚未转欠账时允许 `lease_id IS NULL`；由控制面在写会话时单调推进 `device.lease_generation` 作为防重放代次；若 `source = 'device'` 的 `usb_net` 会话转入 `"RELEASE_FAILED"` 欠账，控制面必须为其新建 ADR-0061 欠账租约并回填 `lease_id`、同时保持原绑定 `generation` 不变，且后续经清偿或审计放行进入 `"RELEASED"` 时继续保留 `lease_id IS NOT NULL`）；② `source = 'job' AND status = 'RESERVED'`（`generation IS NULL`）；③ `source = 'job' AND status = 'RELEASED' AND release_reason = 'unclaimed_canceled'`（`generation IS NULL`）；其余状态必须满足 `lease_id IS NOT NULL AND generation IS NOT NULL`。
3. 控制面必须通过两条部分唯一索引分别约束预留占位与运行时占位，使设备持有 `source="device"` 运行会话期间仍可以为异池覆盖 `PlanRun` 写入 `RESERVED` 预留而无唯一键冲突：
   - **预留唯一索引（`uq_device_network_session_reserved_per_device`）**：强制同一 `device_id` 至多持有一条 `status = 'RESERVED'` 的会话记录；
   - **运行态唯一索引（`uq_device_network_session_runtime_per_device`）**：强制同一 `device_id` 至多持有一条 `status IN ('PROVISIONING', 'ACTIVE', 'PROVISION_FAILED', 'RELEASING', 'RELEASE_FAILED')` 的会话记录；
   - 两类索引在配额计算时必须按本条第 7 款以 `device_id` 并集去重，不得对同一设备重复计费。
4. **任务会话三时点租约交接、设备期望态复用/覆盖、终态恢复与未认领核销**：
   - **时点 1（准入物化预留）**：`admission_transaction` 在 `materialize_jobs_and_allocations` 同事务内为需要新开或临时切换网络的 `PENDING` `JobInstance` 写入 `device_network_session(source="job", status="RESERVED", lease_id=NULL, generation=NULL)`（当 `network_supply_mode="usb_net"` 时，`resource_pool_id=NULL` 且不写入虚拟 `resource_allocation`）；若设备已存在匹配的 `device_desired_network`（同 `resource_type`、`egress` 及同 `resource_pool_id`），`PlanRun` 可以直接复用既有设备网络并在步骤参数注入 `desired_network_preserved = true`（不写新会话）；若 `PlanRun` 显式要求不同网络方式或不同 `wifi` 池，控制面必须在同事务内将原 `device_desired_network` 快照写入新 `RESERVED` 会话的 `saved_desired_{type,egress,pool_id,generation}` 字段，并将当前未释放的 `source="device"` 运行态会话置为 `"RELEASING"`（`release_reason="temp_plan_replaced"`）以触发退网让位。
   - **时点 2（认领绑定租约与首次签发 `usbnet_grant`）**：`agent_claim.py` 在为 `PENDING` Job 获取 `DeviceLease(JOB)` 的同一嵌套事务内，若存在关联 `"RESERVED"` 会话，控制面必须先核验该设备不存在任何未释放的运行态会话（`PROVISIONING` / `ACTIVE` / `PROVISION_FAILED` / `RELEASING` / `RELEASE_FAILED`）；若旧 `source="device"` 会话仍在 `"RELEASING"` 退网中，控制面必须回滚本次认领并暂缓至下次心跳完成退网进入 `"RELEASED"`（释放 `uq_device_network_session_runtime_per_device`）后再认领；确认运行态槽位空闲后，控制面必须在同事务将 `RESERVED` 会话原子写入 `lease_id = lease.id`、`generation = lease.lease_generation`、状态推进至 `"PROVISIONING"`，同时向 `Agent` 下发会话身份与（对 `usb_net`）短期 `usbnet_grant`；若应有预留会话缺失或已被释放，控制面必须回滚该 Job 的认领嵌套事务。
   - **时点 3（开启前校验与复用断网补恢复归属）**：`setup_network` 在执行任何设备状态变更之前，必须核验已拿到有效的 `(session_id, generation)`，或在 `desired_network_preserved = true` 复用路径下由 `setup_network` 持 `device_usbnet_lock(serial)` 共用 `UsbNetLedger` 入口核验本机连通性（若发现 `usb0` 或 WiFi 掉线，必须由 `setup_network` 持同一设备锁基于 `source="device"` 会话的 `(session_id, generation)` 走 `grant-renew` 补拉起并调用 `provision-report` 更新状态，不得与后台自愈线程池双路径争抢）；缺失有效凭据时必须 fail-closed 退出。
   - **异池/异方式覆盖终态恢复原期望态契约**：当携带 `saved_desired_type` 的临时 `source="job"` 会话真正进入 `"RELEASED"` 的同一 `Device FOR UPDATE` 事务内（覆盖 `handle_job_lease_release`、`apply_discharge_sync`、`apply_late_confirmed[_sync]` 与 `audit_override_network_session_sync`），控制面必须仅在同时满足以下四项前提时恢复原期望网络：① 临时 `source="job"` 会话已置为 `"RELEASED"`（若临时会话因退网失败转入 `"RELEASE_FAILED"` 与 `usb_net` 欠账，恢复动作必须延后至欠账清偿/迟到确认/审计放行完结后执行）；② 设备当前再无任何未释放 `device_network_session`、无未关闭 ADR-0061 欠账且未处于 `MAINTENANCE` 租约占用，且设备未退役；③ 控制面重新加锁读取 `device_desired_network` 确认其**仍然存在**且 `(resource_type, egress, resource_pool_id, desired_generation)` 与 `saved_desired_*` 完全一致（若用户在任务期间已通过 `/devices` 关闭或改绑了期望网络，控制面不得用旧快照覆盖用户最新意图）；④ 若原期望为 `wifi`，对应 `ResourcePool` 仍处于 `is_active=True` 且满足并发上限；满足全部前提时，控制面必须在同一事务内推进 `device.lease_generation` 并写入新的 `device_network_session(source="device", status="PROVISIONING", lease_id=NULL, generation=new_gen)` 交由心跳异步重建。
   - **未认领即终态核销**：当 `PENDING` Job 在被 `Agent` 认领前即因中止、取消或失败进入终态时，控制面必须在将其置为终态的同一数据库事务内将关联的 `"RESERVED"` 会话直接推进为 `"RELEASED"`（`release_reason="unclaimed_canceled"`，`lease_id=NULL`，`generation=NULL`，`released_at=now`），不得遗留未释放预留会话，也不得触碰不存在的 `JOB` 租约；若该 `"RESERVED"` 会话曾附带 `saved_desired_*` 并将原 `source="device"` 会话推为 `"RELEASING"`/`"RELEASED"`，且当前设备无运行态会话、无欠账且 `device_desired_network` 与 `saved_desired_generation` 仍匹配，控制面必须在同事务内重写 `source="device", status="PROVISIONING"` 恢复原期望网络。
5. **批量设备期望态启用、部分放行与心跳异步收敛（闭合心跳下发链路）**：
   - 控制面在批量启停接口（`POST /api/v1/devices/bulk-network-supply`）中必须支持 `普通登录用户` 发起请求（仅可以选用经白名单剥密的活跃 `wifi` 池或 `usb_net` 直连），并按 `host_id` 顺序获取 `Host FOR UPDATE` → `Device FOR UPDATE`（`wifi` 再锁 `ResourcePool FOR UPDATE`）锁并逐台判定：① 设备与所属 `Agent host` 未退役且处于 `ONLINE`；② 无活跃 `JOB`/`SCRIPT` 租约或活跃 `JobInstance`（含 `flash_firmware`）、无开放 `usb_net` 归还欠账、无正在进行的 `RELEASING` 会话；③ 满足本条第 7 款的主机与池并发配额；④ 若为 `usb_net`，额外校验 `Host.agent_capabilities` 含 `"usb_net"`、具备最近心跳 `usb_devpath` 且未处于 `usbnet-teardown` 冷却窗；
   - 批量接口必须采用**部分放行**语义：合格设备原子写入/更新 `device_desired_network`、推进 `device.lease_generation` 并写入 `device_network_session(source="device", status="PROVISIONING", lease_id=NULL, generation=new_gen)`；不合格设备不得阻断同批其他合格设备，控制面必须在响应体返回逐台 `ok` / `skipped` / `failed` 原因明细并记录审计日志（不得在审计明文写入 WiFi 密码）；
   - **心跳下发、`PROVISION_FAILED` 回滚与结果回报闭环**：控制面必须在心跳响应中通过 `pending_device_network_provisions` 向所属 `Agent` 下发 `source="device" AND status="PROVISIONING"` 的建网指令（`usb_net` 在每次下发时按控制面真实墙钟实时签发短期 `usbnet_grant`，若宿主尚处 `USBNET_EGRESS_COOLDOWN` 冷却窗则暂缓签发与下发直至冷却期满；`wifi` 凭据经已鉴权的 `X-Agent-Secret` 心跳响应信道下发），并通过 `pending_device_network_releases`（兼容保留 `pending_manual_network_releases`）下发 `status="RELEASING"` 退网指令；当 `Agent` 异步执行 `usb_net` 建网在写入本地受控表或变更设备 USB 模式/挂桥之后发生失败（如 DHCP/DNS/出网/默认路由校验未通过）时，`Agent` 必须先执行双侧回滚（调用 `teardown_usbnet_session` 切回纯 `adb` + `usbnet-detach` + 按快照恢复 WiFi）再携带回滚结果上报 `provision-report`：
     - 建网成功：控制面将 `device_network_session` 置为 `"ACTIVE"` 并落库 `assigned_ip` 与 `prior_network_snapshot`（清空 `device_desired_network.last_error`）；
     - 建网失败且回滚确认干净（或尚未触碰硬件）：控制面将 `device_network_session` 置为 `"PROVISION_FAILED"` 并更新 `device_desired_network.last_error`；
     - 建网失败且回滚未确认干净（例如切 `rndis` 后设备失联）：控制面不得停留在 `"PROVISION_FAILED"`，必须按 D4 第 5 条直接将 `device_network_session` 置为 `"RELEASE_FAILED"` 并新建 ADR-0061 欠账租约（`N+1`）隔离设备；
   - **非阻塞派发**：`admission_transaction` 不得因设备持有 `source="device"` 的 `"ACTIVE"` 或已确认无残留回滚的 `"PROVISION_FAILED"` 会话而拒绝普通离线或兼容联网 `PlanRun`；当设备处于 `"RELEASING"` / `"RELEASE_FAILED"`、持有活跃 `JOB`/`SCRIPT` 租约、持有 ADR-0061 归还欠账、或未释 `source="job"`/`"manual"` 会话时，控制面必须拦截新 `PlanRun` 派发直至收口。
6. **设备期望态的关闭、与在跑任务并发保护、强制释放与专用审计放行**：
   - `普通登录用户` 或 `管理员` 批量关闭设备网络时，控制面必须删除 `device_desired_network`：① 若设备当前不存在活跃 `JOB`/`SCRIPT` 租约，控制面必须将对应 `source="device"` 会话推进为 `"RELEASING"`（若尚未真实建链且未触碰设备，控制面可以直接核销为 `"RELEASED"`/`"desired_cleared"` 并对 `usb_net` 记录待撤销屏障）；② 若设备当前正持有活跃 `JOB`/`SCRIPT` 租约（含已复用 `desired_network_preserved=true` 的兼容 `PlanRun`），控制面不得在任务运行期触发 `svc usb setFunctions` 导致 ADB 闪断，必须先删除 `device_desired_network`（停止后续复用与重启自愈）并在响应明细返回 `status="deferred_until_job_done"`，由该 `JobInstance` 终态的 `handle_job_lease_release` 在核查到 `device_desired_network` 已不存在时统一执行双侧退网与会话收口；
   - `Agent` 完成双侧退网回读并回调释放确认接口后，控制面将 `device_network_session` 置为 `"RELEASED"`；若设备失联导致回收失败，会话转入 `"RELEASE_FAILED"`（对于 `usb_net`，按 D4 第 5 条新建 ADR-0061 欠账租约并转入隔离待重连清偿；对于 `wifi`，保留会话待重连回调或由 `管理员` 执行专用审计放行）。
7. **跨池单机硬上限与目标 WiFi 池全局去重配额口径**：
   - 每台 `Agent host` 的 `usb_net` 绝对并发硬上限 `usbnet_max_devices`（缺省 `8`，范围 `1–32`）必须由该主机 root 属主 `/etc/stp-usbnet.conf` 权威定义，并由 `Agent` 随心跳上报控制面存入 `Host` 显式列（不得写进 `Host.extra` 裸键）；因 `usb_net` 不再建池，控制面在准入物化与批量启用 `usb_net` 时直接统计该主机下全部持有 `device_desired_network(resource_type="usb_net")` 或未释放 `device_network_session(resource_type="usb_net")` 的 `device_id` 并集基数，不得超过 `host.usbnet_max_devices`；
   - **目标 WiFi 池全局去重口径**：目标 `wifi` 资源池的当前全局占用必须按 `device_id` 去重统计并集大小——即同一 `resource_pool_id` 下「持有 `device_desired_network(resource_pool_id=...)` 或未释放 `device_network_session`（含 `source='device'` / `'job'` / `'manual'`）的设备集合」与「持有处于 `ACTIVE_JOB_STATUSES` 的 `JobInstance` 对应 `resource_allocation` 的设备集合」之并集基数，加上本次待新增设备数不得超过 `pool.max_concurrent_devices`。

### D3 Plan 编排、API 契约、出口匹配与向后兼容

1. `PlanRun` 触发接口（`POST /api/v1/plans/{plan_id}/run` 及干跑预览端点）与 `plan_run.run_context` 必须支持 `network_supply_mode: Optional[Literal["usb_net"]]` 与 `network_pool_id: Optional[int]`（`wifi` 池）；控制面必须继续接受既有 `wifi_pool_id` 作为 `network_pool_id` 的兼容别名，当请求同时携带 `network_pool_id` 与 `wifi_pool_id` 且两者不等、或同时携带 `network_supply_mode="usb_net"` 与池 ID 时，控制面必须返回 `400 Bad Request`。AI 助手派发工具（ADR-0031-A）必须同步兼容两键及 `network_supply_mode` 并沿用「必须显式传参、不得自动推断」原则。
2. 平台必须保留并演进统一脚本族 `setup_network` 与 `teardown_network`（按 ADR-0051 仅通过新增版本演进，不得原地修改已发布版本）：
   - `setup_network` 的步骤参数必须支持可选能力约束 `required_type`（`""` | `"wifi"` | `"usb_net"`）、`required_egress`（`"direct"` | `"vpn"`，缺省 `"direct"`）、`require_validated`（布尔值，缺省 `false`）、`disable_wifi_on_usb_net`（布尔值，缺省 `true`）与 `required`（布尔值，缺省 `false`）；未指定 `network_pool_id`/`network_supply_mode`、且设备不存在匹配期望网络且 `required=false` 时，`setup_network` 必须跳过并回报 `skipped=true`；
   - `setup_network` 必须在同一 Plan 模板下根据派发器注入的 `resource_type`（`wifi` 或 `usb_net`）或设备期望网络态自动分派至 WiFi 连接实现或 USB 反向供网实现，且当控制面注入 `desired_network_preserved=true` 时仅核验连通性（断网时补恢复）而不覆盖设备既有期望网络态；
   - `teardown_network` 必须与 `setup_network` 成对出现于 `teardown` 阶段，直接复用 **ADR-0065 A 类 `teardown_disarm`（`FinishingGuard`）**的受保护收尾窗（不另建第二套中止宽限），并支持可选参数 `disconnect_on_teardown`（布尔值，缺省 `false`）；当控制面注入 `desired_network_preserved=true` 时，`teardown_network` 必须保留设备期望网络态（不得强拆网），仅在异池临时覆盖或纯任务会话场景按需收口（`usb_net` 在非保留任务会话下无论 `disconnect_on_teardown` 取值如何都必须全量回收）。
3. **Phase 1 出口闸门、双向匹配与旧 Plan 兼容校验**（升级 `backend/services/plan_wifi.py` 为通用网络供给准入模块）：
   - Phase 1 中，控制面必须拒绝 `resource_type="usb_net"` 与 `egress="vpn"` 组合（留待 Phase 2 宿主网关 VPN 出口验收通过后解锁）；Phase 1 可以登记 `resource_type="wifi"` 且 `config.egress="vpn"` 的资源池（用于已配置海外旁路由的实验室专属 SSID，Owner 已于 2026-11-27 裁决确认）；
   - **纯存量 Plan 显式选网约束**：仅含存量 `connect_wifi` 或 `monkey_setup`（不含 `setup_network`）的 Plan，无论调用方通过 `network_pool_id` 还是 `wifi_pool_id` 传入池 ID，控制面都必须限定只可以选用 `resource_type="wifi"` 的活跃池；显式传入 `network_supply_mode="usb_net"` 或历史 `usb_net` 池时，控制面必须返回 `400 Bad Request` 拒绝；
   - **双向出口匹配**：步骤声明 `required_egress="direct"`（含缺省）时，控制面不得分配 `egress="vpn"` 的池或模式；步骤声明 `required_egress="vpn"` 时，控制面不得分配 `egress="direct"` 的池或模式；
   - 存量 `connect_wifi` 未显式传入 `network_pool_id`/`wifi_pool_id` 且设备未持有兼容 `wifi` 期望态时，控制面自动选池必须仅从 `resource_type="wifi"` 且 `config.egress == "direct"`（缺省视同 `"direct"`）的活跃池中按负载选取，不得误选 `egress="vpn"` 池；
   - 存量 `monkey_setup` 未传入池且步骤参数未硬编码 SSID 时，必须保持 v2.0.0 跳过语义；
   - 同一 Plan 同时包含 `setup_network` 与存量 `connect_wifi` 或 `monkey_setup` 启用步骤时，控制面必须对全部启用网络步骤的 `required_type` 与 `required_egress` 取交集（存量 `connect_wifi` 隐含 `required_type="wifi"`，存量 `monkey_setup` 注入池时隐含 `required_type="wifi"`）；若交集为空（例如 `setup_network(required_type="usb_net")` 与 `connect_wifi` 同存），控制面必须在 Plan 保存与触发校验期直接拒绝该非法组合；
   - 不含任何启用网络消费步骤的 Plan 携带 `network_pool_id` / `wifi_pool_id` / `network_supply_mode` 时，控制面必须直接拒绝请求。
4. **WiFi 变更快照、回收与失联闭环（不产生未登记 ADR-0061 欠账）**：
   - `setup_network`（`wifi` 分支）与设备级 `wifi` 供网在执行任何 `svc wifi enable` 或 `connect-network` 之前，必须读取并持久化设备原 `wifi_on` 状态与原连接 SSID 到 `device_network_session.prior_network_snapshot`；
   - 任务级 `teardown_network`（`wifi` 分支）默认仅通过终态归还入口核销 `device_network_session` 并释放池分配，不强制关闭 WiFi；当步骤显式设置 `disconnect_on_teardown=true`、非设备期望态保留且本次任务确曾开启 WiFi 或切换 SSID 时，`teardown_network` 必须仅撤销自身造成的变更（断开新建连接或恢复 `wifi_on=0`）并回读确认；
   - **非任务 `wifi` 关闭与失联闭环**：设备级或存量手动 `wifi` 会话不涉及 USB 复合模式足迹，控制面不得为其创建未登记于 ADR-0061 `ONBOARDED` 的 `device_return_debt` 条目；在关闭或管理员强释时：
     - 设备可达时，`Agent` 必须按 `prior_network_snapshot` 撤销本次会话造成的 WiFi 开启或 SSID 切换、回读确认 `cmd -w wifi status` 与 `settings get global wifi_on` 后，携带 `(session_id, generation)` 回调释放确认接口；控制面校验会话代次匹配后，在同一 `Device FOR UPDATE` 事务内将 `device_network_session` 置为 `"RELEASED"`（`release_reason="desired_cleared"` 或 `"manual_released"`）并按需释放关联旧版 `MAINTENANCE` 租约；
     - 设备失联或回读失败时，控制面必须将 `device_network_session` 置为 `"RELEASE_FAILED"`（若属存量 `manual_network_supply` 则保留其租约占位；若属 `source="device"` 则该设备已清除期望态但会话未闭环）；设备重连恢复可达后，`Agent` 必须按心跳下发的待回收会话清单重试上述快照回退与回读并回调同一接口完成收口；设备长期不可达时，`管理员` 必须经 D4 第 5 条规定的专用审计放行事务（填写 `reason_category` 与 `evidence_ref` 并落审计）触发放行，控制面必须在单事务内将 `device_network_session` 置为 `"RELEASED"`（`release_reason="manual_override"`）。
5. 资源池配置剥密与脱敏必须保持 fail-closed 白名单机制：`GET /api/v1/resource-pools/available` 与 `loads` 只可以暴露白名单内的非机密键（`wifi` 延续 `ssid`、`band`、`router_ip`、`mac_filter`，通用键 `egress`）；`password` 及未来任何代理凭据不得进入普通用户端点、审计明文或前端可见步骤参数。

### D4 `usb_net` 准入、真实出口核验、终态统一裁定与欠账/放行闭环

1. Phase 1 的 `usb_net` 仅承诺已 root（设备端 `id -u == 0`）的 Android 设备（MTK 平台先行；展锐机型在完成实机 `svc usb setFunctions rndis/ncm` 与 `EthernetTracker` 探测并登记兼容结论前，实施者不得放开其 `usb_net` 准入）。
2. 当 `PlanRun` 或设备期望态请求为设备启用 `usb_net` 时，控制面与 `Agent` 必须依次校验：
   - 所属 `Agent host` 已在最近一次心跳的 `Host.agent_capabilities` 中声明 `"usb_net"`（前提见 D6 第 5 条，含 root 属主授权）；
   - 目标设备具备 root 权限（`id -u == 0`）且 `dumpsys ethernet` 报告 `Ethernet State: enabled`。
   任一条件不满足时，控制面、`Agent` 或 `setup_network` 脚本必须 fail-closed 并返回可操作错误（提示改选 `wifi` 池或检查主机授权），不得静默降级或挂起等待。
3. **先登记回收义务再变更设备，并以真实业务出口与默认路由作为 `ACTIVE` 判据**：
   - 在向设备下发 `svc usb setFunctions rndis` 之前，任务路径必须已经历 D2 第 4 条认领绑定（控制面已落 `device_network_session(status="PROVISIONING", lease_id=..., generation=...)` 并下发有效 `usbnet_grant`），设备期望态路径已按 D2 第 5 条落库并经心跳下发有效 `usbnet_grant`，且 `Agent` 必须先在本地持久化受控记录（包含 `session_id`、`generation`、`serial`、`usb_devpath`、`source`、`recovery_required=true`、`auto_heal_enabled=true`），确保此后任一时刻发生 `Agent` 崩溃或设备掉线均有回收锚点；
   - `setup_network`（`usb_net` 分支）必须依次执行：经 `stp-agent-priv usbnet-ensure-bridge` 确保目标网桥、隔离规则与 DHCP-only `dnsmasq`（`--port=0`）就绪 → 设备执行 `svc usb setFunctions rndis` 并等待该串号 ADB 重连（默认 `20s` 超时）→ 携带控制面签名 `usbnet_grant` 与物理 USB 路径调用 `stp-agent-priv usbnet-attach` 挂桥 → 设备将 `rndis0` 改名为 `usb0` 并拉起（若固件原生为 `usb0` 则跳过改名）→ 回读 `usb0` 已获派目标子网 IPv4 且能够 `ping` 通宿主网桥网关；
   - **真实出口与默认路径核验（防假阳性 `ACTIVE`）**：仅获派 IP 与网关可达不得判为 `ACTIVE`。脚本必须追加完成以下有界核验后才可以上报成功并将 `device_network_session` 置为 `"ACTIVE"`：
     1. **绑定 `usb0` 的 DNS 与业务出口探测**：经 `usb0` 完成可配置目标的有界 DNS 解析与 HTTP/TCP 连通探测（单次默认超时 `5s`，不经过其他网卡），证明宿主机 NAT、转发链与上游 DNS 全链可用；
     2. **默认网络路径核验**：对依赖系统默认网络的场景，脚本必须回读 `dumpsys connectivity` 确认 `Active default network` 指向 `usb0`（`Transports: ETHERNET`）。若 `wlan0` 或蜂窝网络仍占据默认网络，当 `disable_wifi_on_usb_net=true` 时脚本必须先快照原 `wifi_on` 状态再关闭 `wlan0` 并复验默认网络切换至 `usb0`；若仍未切换或 `disable_wifi_on_usb_net=false`，脚本必须 fail-closed 报错并触发回收，不得报 `ACTIVE`；
     3. **强 `VALIDATED` 专项独立门控**：当步骤声明 `require_validated=true` 时，脚本必须额外核验 `usb0` 网络能力包含 `VALIDATED`，未满足时必须失败。
4. **任务路径的双侧确认证据上报与终态统一归还裁定（不提前释放 JOB 租约）**：
   - 平台必须将 `usb_net` 注册为 **ADR-0061 已接入专项族**（唯一新增注册于 `backend/agent/contracts/device_return.py` 的 `ONBOARDED` 族表，对应解除脚本与双侧探针判据）；
   - 任务路径执行 `teardown_network` 时，Agent 必须先按 D5 第 2 条撤销自愈资格并与在途自愈串行，再执行双侧回收与回读：① 设备侧恢复 `svc usb setFunctions` 纯 `adb`（若因 `disable_wifi_on_usb_net` 关闭了 WiFi 则按快照恢复）并回读确认 `sys.usb.state == adb`；② 宿主侧经 `stp-agent-priv usbnet-detach --session-id <id> --generation <gen>` 确认目标绑定已摘桥并由 wrapper 记录该 `(session_id, generation)` 已撤销（防止未过期旧 `usbnet_grant` 再次挂桥）；
   - **`teardown_network` 不得直接释放 `JOB` 租约**：脚本必须将上述双侧确认结果组装为 `usb_net` 专项的 `disarm_results` 解除证据（双侧均确认记 `confirmed`，任一侧失败/设备不可达记 `failed`/`incomplete`），随 Job 终态上报；
   - **唯一终态裁定入口**：控制面必须在 `agent_completion.py` / reconciler / emergency release 等全部终态路径中，经由统一的 `handle_job_lease_release`（ADR-0061 D5）在**同一数据库事务内**原子完成两件事：① 根据 `usb_net` 解除证据裁定 `device_network_session`（`confirmed` → 置 `"RELEASED"`、`release_reason="teardown_confirmed"`；未确认 → 保留 `"RELEASING"`/`"RELEASE_FAILED"` 并登记 `device_return_debt(family="usb_net", source_kind="job", source_job_id=job.id, source_fencing_token=job_token)`）；② 根据该设备**全部专项**的未关闭欠账总数决定释放 `JOB` 租约还是原地将其转换为 ADR-0061 `MAINTENANCE` 欠账租约（推进 `lease_generation` 为 `N+1`）。当 `usb_net` 已确认清除而同设备另一专项（如 `power-cycle`）仍存在未关闭欠账时，控制面必须将 `device_network_session` 记为 `"RELEASED"`，同时将 `JOB` 租约转为欠账租约，不得提前释放租约或绕过其他专项欠账。
5. **`usb_net` 欠账代次 `N+1` 清偿、迟到 `confirmed` 同步收口、专用审计放行、刷机退网闸门与 VBUS 切电前复核**：
   - **任务、设备期望态与存量手动 `usb_net` 失联后的欠账转换与代次 `N+1` 清偿**：
     - **`source="device"` `usb_net` 会话失联转欠账**：原 `lease_id IS NULL`、持有防重放代次 `N` 的 `source="device"` `usb_net` 会话在退网/强释/刷机预清或回滚失败未能达成双侧确认时，控制面必须在同一 `Device FOR UPDATE` 事务内：① 删除对应 `device_desired_network`（若仍存在）并将会话置为 `"RELEASE_FAILED"`；② 推进 `device.lease_generation` 至 `N+1` 并**新建**标准 ADR-0061 欠账租约 `DeviceLease(lease_type="MAINTENANCE", reason="归还欠账", lease_generation=N+1, fencing_token=f"{device.id}:{N+1}")`，同时将该新建 `lease.id` 回填至 `device_network_session.lease_id`（保持原绑定 `session.generation = N` 不变，用于后续宿主台账摘桥与满足 `ck_device_network_session_lease_binding` 约束）；③ 写入 `device_return_debt(family="usb_net", source_kind="device_network_session", source_session_id=session.id, source_fencing_token=f"{device.id}:{N}")`；
     - **存量 `source="manual"` `usb_net` 会话失联转欠账**：在到期或强释未能达成双侧确认时，控制面必须在同一 `Device FOR UPDATE` 事务内将 `device_network_session` 置为 `"RELEASE_FAILED"`，并将绑定的 `manual_network_supply` `MAINTENANCE` 租约（代次 `N`）原地转换为标准 **ADR-0061 欠账租约**（推进 `lease_generation` 至 `N+1`，写 `device_return_debt(family="usb_net", source_kind="manual_network_session", source_session_id=session.id)`）；
     - 无论任务路径、设备期望态路径还是存量手动 `usb_net` 路径转入欠账后，控制面必须通过既有心跳待清偿欠账清单（`ReturnDebtConsumer` 通道）向 Agent 下发**当前活跃欠账租约的 `fencing_token`（`N+1`）**与已注册专项 `usb_net`；设备重连可达后，Agent 必须持设备锁撤销自愈资格、执行双侧确认回收（`usbnet-detach` 使用会话原绑定 `(session_id, session.generation)` 摘桥并写入撤销水位），并以**当前欠账令牌 `N+1`** 调用 `POST /api/v1/agent/devices/{device_id}/return-discharge`；控制面 `apply_discharge_sync` 校验 `N+1` 匹配后，必须在同一 `Device FOR UPDATE` 事务内：① 关闭该设备 `usb_net` 全部未关闭欠账条目；② 将关联的未释放 `device_network_session`（`resource_type="usb_net"`）置为 `"RELEASED"`（`release_reason="debt_discharged"`，`released_at=now`）；③ 仅当全设备再无其他专项未关闭欠账时经 `_maybe_release_debt_lease_sync` 释放欠账租约（若该临时覆盖任务曾携带 `saved_desired_*`，按 D2 第 4 条终态恢复前提同步判定是否恢复原期望网络）；
   - **合法迟到 `confirmed` 同步收口会话（闭合 `apply_late_confirmed` 遗漏）**：旧 Job 令牌 `N` 不得充当重连清偿授权（传给 `return-discharge` 必须返回 `DEBT_TOKEN_INVALID`），只可以按 ADR-0061 D5 第 6 条经 `try_apply_late_confirmed → apply_late_confirmed` 核对来源一致（`source_job_id` 与 `source_fencing_token == N`）的迟到终态回报。当 `apply_late_confirmed`（及同步版 `apply_late_confirmed_sync`）凭匹配的原 Job 令牌 `N` 关闭 `usb_net` 欠账条目时，控制面必须在**同一 `Device FOR UPDATE` 事务内**同步将匹配 `(source="job", job_instance_id=job_id, generation=N)` 且尚未释放的 `device_network_session` 置为 `"RELEASED"`（`release_reason="late_confirmed"`，`released_at=now`），然后再判定是否释放欠账租约与是否按 D2 第 4 条恢复被覆盖的设备期望网络；同一迟到载荷重复重放时必须保持幂等，且不得影响该设备后续更高代次的新会话；
   - **专用审计放行事务（覆盖 `usb_net` 欠账、设备级/存量手动 `usb_net` 及失联 `wifi` 会话）**：只有 Owner 或管理员可以发起审计放行（必须填写 `reason_category` 与 `evidence_ref` 并落审计记录）。控制面必须在单个 `Device FOR UPDATE` 事务内原子完成：① 删除关联的 `device_desired_network`（若仍存在，防止后续自动重建）；② 若放行对象涉及 `usb_net`，关闭该设备 `usb_net` 全部未关闭欠账条目并将设备 `usb_net` 归还状态记为 **`「未验证（人工放行）」`**（不得记为「已归还」）；③ 将关联的未释放 `device_network_session`（`usb_net` 或失联 `wifi`）置为 **`"RELEASED"`**（`release_reason="manual_override"`，`released_at=now`），彻底闭合未释放会话检查；④ 校验全设备剩余未关闭 ADR-0061 欠账条目——若为零则释放当前活跃 `MAINTENANCE` 租约（同时覆盖标准欠账租约与存量 `manual_network_supply` 租约），若仍有其他专项未关闭欠账则保留或原地转换为标准欠账租约，不得释放；⑤ 对涉及 `usb_net` 的会话，控制面必须同步通知所属 Agent 调用 `stp-agent-priv usbnet-revoke` 撤销该 `(session_id, generation)` 的挂桥资格；
   - **撤销义务总则**：任何已签发 `usbnet_grant` 的会话进入回收、清偿或终止路径时，Agent 必须通过 `usbnet-detach` 或 `usbnet-revoke` 将该 `(session_id, generation)` 写入 wrapper 的 `revocation_state`，控制面不得仅依赖 `grant.exp` 自然过期作为失效边界；
   - **`flash_firmware` 作业对设备期望网络的自动预清与刷机前认领闸门**：
     - 当 `admission_transaction` 为包含 `flash_firmware` 步骤的 `PlanRun`（无论 `trigger_mode` 为 `vbus_cycle` 或 `adb_reboot`）物化作业时，控制面必须在同一事务内清除目标设备的 `device_desired_network` 记录，并将尚未释放的 `source="device"` 会话（覆盖 `usb_net` 与 `wifi`）置为 `"RELEASING"`（`release_reason="pre_flash_cleared"`）；
     - `agent_claim.py` 在为 `flash_firmware` 作业获取设备租约前，控制面必须核验目标设备不存在**任意网络方式**（`usb_net` 与 `wifi`）的未释放运行态会话（`status IN ('PROVISIONING', 'ACTIVE', 'PROVISION_FAILED', 'RELEASING', 'RELEASE_FAILED')`）且不存在未关闭 `usb_net` 欠账；若旧会话仍处于 `"RELEASING"` 退网中（含 `wifi` 快照回退中），控制面必须暂缓认领该刷机作业，待 `Agent` 回报退网确认进入 `"RELEASED"` 后再放行认领；
     - 若待走 `vbus_cycle` 刷机的目标设备已关机或长期失联且仍持有未释放的 `usb_net` 或 `wifi` 会话（无法通过 ADB 完成双侧退网回读），控制面不得绕过上述闸门直接放行认领；`管理员` 必须先通过**强制释放**（或当设备无法回读确认时通过**专用审计放行**将 `usb_net` 标为 `「未验证（人工放行）」`、收口会话并触发 `usbnet-revoke`），随后 `vbus_cycle` 刷机方可按下方 ADR-0063 D3.11 切电前宿主网桥残留复核接续执行；
   - **放行后（`usb_net` 未验证态）的任务与 VBUS 刷机准入（受限增补 ADR-0063 D3.11，不动 D7.3）**：
     - **控制面准入与正常在线 VBUS 路径不变**：控制面准入与认领严格沿用 ADR-0063 D4 与 D7.3（心跳 `usb_presence` 保持纯观测，不作为准入依据）；未处于 `usb_net` 人工放行未验证态的正常在线 ADB 设备（如 `0e8d:201c`）进入 `vbus_cycle` 刷机时，完全沿用 ADR-0063 D3.11 第 1 款（取锁前核对槽位、锁内 `adb reboot -p` 关机后切电）；
     - **普通任务**：下一个普通任务执行前，Agent 必须按 ADR-0061 D6 第 1 条在 `init` 执行 `usb_net` 残留核验（确认 `sys.usb.state == adb` 且宿主无挂桥）；
     - **`vbus_cycle` 刷机对 `usb_net`「未验证（人工放行）」设备的切电前本机复核（受限修订 ADR-0063 D3.11）**：当目标设备的 `usb_net` 归还状态为「未验证（人工放行）」且作业走 `trigger_mode=vbus_cycle` 时，刷机脚本在取锁后、第一次 `usb-power off` 之前必须追加两项本机复核：① 调用 `stp-agent-priv usbnet-status` 核验目标槽位物理口在宿主网桥无残留绑定（存在残留时必须立即失败并拒绝切电）；② 若设备当前为 ADB `device` 态且 `sys.usb.state` 仍含 `rndis`（如 `0e8d:2005`），脚本必须在执行 `adb reboot -p` 前先执行 `svc usb setFunctions` 切回纯 `adb` 并回读确认（失败则拒绝切电），再按 ADR-0063 D3.11 完成关机后切电；若设备无 ADB 且槽位口仍枚举非关机态（如 `0e8d:2005`），仍由 ADR-0063 D3.11 第 4 款在首次切电前直接拒绝。刷机成功后，按 ADR-0063 D5 第 3 条由推迟探针完成 `usb_net` 残留核验并将状态推进为「已归还」。

### D5 Agent 异步收敛与轻量自愈（不阻塞心跳、与回收串行及长稳续签）

1. `Agent` 必须在本地运行目录维护持久化的受控 `usb_net` 设备表（每条记录含 `session_id`、`generation`、`serial`、`usb_devpath`、`source`、`status`、`auto_heal_enabled`、`recovery_required`），随任务开启/回收及控制面心跳指令原子落盘更新。`Agent` 不得对不在该受控表中的任何设备执行 `svc usb setFunctions` 或网卡操作。
2. **心跳异步收敛与回收串行协议**：
   - `Agent` 必须将耗时建网（`pending_device_network_provisions`）、退网（`pending_device_network_releases`）及自愈中的 ADB/RNDIS 阻塞操作卸载至按 `serial` 去重的后台有界线程池，`Agent` 不得在心跳主线程内阻塞执行跨设备建网或退网；
   - `Agent` 必须为每台设备维护本地互斥锁，所有建网、自愈动作、任务 `teardown_network`、设备关闭退网与欠账清偿动作在触碰设备或调用 `stp-agent-priv` 前都必须获取该设备锁；
   - 收到回收触发（`teardown_network`、中止、关闭期望网络、强释、异池替换或本地 `recovery_required=true` 的崩溃遗留会话）时，`Agent` 必须先将该受控表条目的 `auto_heal_enabled` 置为 `false`、`status` 置为 `"RELEASING"` 并持久化（**不得在双侧确认与控制面收口前移出受控表**），再持设备锁等待或终止当前在途自愈，然后执行双侧回收与回读；确认成功并收到控制面释放或清偿确认后，`Agent` 才可以移出本地受控表。
3. **长稳自愈与短期 `usbnet_grant` 续签**：
   - 仅当受控表条目满足 `auto_heal_enabled == true` 且 `status == "ACTIVE"`，且目标设备在运行期间（含设备期望态下普通测试跑完或设备重启重连后）缺失 `usb0` 或未绑定宿主网桥时，`Agent` 才可以持设备锁触发恢复流程；
   - 若本地缓存的短期 `usbnet_grant` 已临近或超过 `exp`，`Agent` 必须先调用控制面专用续签接口 `POST /api/v1/agent/network-sessions/{session_id}/grant-renew`（`X-Agent-Secret` 鉴权，提交 `host_id`、`generation`、`usb_devpath`）申请新短期 `usbnet_grant`；控制面必须在校验「会话仍为 `PROVISIONING`/`ACTIVE`、代次与 `host_id` 匹配、（`source="device"` 时）`device_desired_network` 仍在位、（`source="manual"` 时）绑定租约仍 `ACTIVE` 且 `now < expires_at`、（`source="job"` 时）绑定租约仍 `ACTIVE` 且 `JobInstance` 仍为 `RUNNING` 未进入中止/收尾」全部通过后才可以签发新短期 `usbnet_grant`；续签被拒绝（`409/410`）时，`Agent` 必须立即停止自愈并按控制面状态转入回收；
   - 取得有效 `usbnet_grant` 后，`Agent` 必须按 D4 第 3 条重走恢复流程（切 `rndis` → 挂桥 → 改名 `usb0` → DNS/出口与默认路径复验），并携带 `(session_id, generation)` 上报恢复事件与新 `assigned_ip`。
4. Agent 必须对单台设备的连续自愈失败设置指数退避与有界上限（例如连续 3 次失败后停止高频重试并上报告警事件），不得在设备反复重启时形成重枚举风暴或阻塞其他设备心跳。
5. 当 `usb_net` 设备因失联转入 ADR-0061 欠账并重新恢复可达时，Agent 必须经由 `ReturnDebtConsumer` 持设备锁消费心跳下发的**当前欠账令牌（`N+1`）**，先撤销本地遗留条目的自愈资格，再执行双侧回收（`usbnet-detach` 使用原绑定 `(session_id, generation)` 摘桥，不依赖已过期的 `usbnet_grant`）并调用 `return-discharge` 上报清偿；清偿成功且控制面返回确认后，Agent 必须清理本地对应遗留记录。

### D6 Agent host 提权边界、可信目标授权、撤销屏障与网桥隔离（修订 ADR-0037 草案项）

1. **Root 属主授权锚点与物理口白名单（对齐 ADR-0037 §4 不变量与 D8 信任边界）**：Agent host 侧的授权配置必须写入 root 属主、非 group/other 可写、非 symlink、父目录为 root 属主真实目录的配置文件（`/etc/stp-agent-priv.conf` 扩展节或同级 `/etc/stp-usbnet.conf`），由运维经 Ansible/root 安装期下发，内容必须包含：
   - `usbnet_enabled`（布尔授权开关，缺省 `false`）；
   - `host_id`（本机身份标识）；
   - `control_plane_verify_pubkey`（控制面用于签发 `usbnet_grant` 的 Ed25519 公钥，私钥仅驻留控制面、不得下发至 Agent host）；
   - `allowed_usb_ports`（本机授权开展 `usb_net` 的物理 USB 端口拓扑白名单，排除主机管理 USB 网卡与非测试口）；
   - `allowed_egresses`（已授权出口列表，Phase 1 仅限 `["direct"]`）、受控网桥名/子网 CIDR、上游 DNS 白名单与单机硬上限 `usbnet_max_devices`（缺省 `8`）。
   Agent 侧 `backend/agent/settings.py` 中的 `STP_USB_NET_ENABLED`（默认 `false`）仅作为进程运行开关；若 root 属主配置未显式授权 `usbnet_enabled=true`，`stp-agent-priv` 必须对全部 `usbnet-*` 子命令 fail-closed 退出。
2. **单一提权白名单子命令与 root 属主状态台账**：Agent host 侧全部需要 root / `CAP_NET_ADMIN` 的网络操作必须收敛至 `/usr/local/sbin/stp-agent-priv`（ADR-0037），Agent 与脚本不得新增独立 root systemd 服务，也不得使用 `sudo sh -c`；wrapper 必须维护 root 属主受控文件 `/run/stp-agent-priv/usbnet-bindings.json`（`root:root`、`0600`、`flock` 串行、原子写），同时持久化两张表：`active_bindings`（已挂桥及挂桥中成员表，按 `usb_devpath` 与 `iface` 强约束单口唯一占用）与 `revocation_state`（已撤销 `(session_id, generation)` 集合 `revoked_sessions`、**仅按 `device_serial` 索引**的单调最小准入代次水位 `min_allowed_generation_by_serial`，以及按 `egress` 索引的单调关闭签发时间屏障 `min_allowed_iat_by_egress`；因 `lease_generation` 按设备递增、不能跨设备比较，wrapper 不得维护按 `usb_devpath` 索引的代次水位）：
   - `usbnet-ensure-bridge --egress <direct|vpn>`：幂等创建 root 配置绑定的受控网桥（`br-stpusb-dir` / 预留 `br-stpusb-vpn`）、配置固定保留子网、安装本条第 4 款三层防火墙专属规则链，并管理严格绑定该网桥的 DHCP-only `dnsmasq`（`--port=0 --bind-interfaces`）；
   - `usbnet-attach --grant <signed_grant> --iface <ifname> --expect-devpath <bus-port>`：核验控制面签名授权、三项撤销屏障与物理口身份后，经两阶段台账（`attaching → attached`）按「`down` → 挂桥 → 开启并回读 `brport/isolated == "1"` → `up`」顺序执行隔离挂桥；
   - `usbnet-detach --session-id <id> --generation <gen> [--expect-iface <ifname>] [--expect-devpath <bus-port>]`：严格从 `active_bindings` 按 `(session_id, generation)` 查绑定（覆盖 `attached` 与未收敛 `attaching`，含「预写后、挂桥前中断」的未入桥条目）并核验实时内核接口身份后按三分支收敛，同时将 `(id, gen)` 记入 `revocation_state`；
   - `usbnet-revoke --session-id <id> --generation <gen> --serial <serial>`：当会话进入释放、审计放行或未曾挂桥即终止时，将 `(id, gen)` 记入 `revoked_sessions` 并推进 `min_allowed_generation_by_serial[serial]`，立即阻断尚未过期的旧 `usbnet_grant` 再次挂桥，同时**不得删除 `active_bindings` 中尚未完成的真实挂桥记录**（保留后续 `usbnet-detach` 对旧绑定的受限摘桥能力）；
   - `usbnet-teardown --egress <direct|vpn> [--force]`：存在该出口活跃绑定时默认拒绝（退出码 `3`）；在无活跃绑定或显式传入 `--force` 时，无论是否存在活跃绑定均先将 `min_allowed_iat_by_egress[egress]` 单调推进至 `max(cur, now + 30)`（覆盖关闭前已签发但尚未挂桥的旧授权）并将全部活跃绑定记入 `revoked_sessions` 原子落盘，随后逐一摘桥、停用 `dnsmasq`、摘除专属防火墙规则链、删除受控网桥并复核零残留；
   - `usbnet-status`：未授权启用或配置异常时按本条第 1 款一律 fail-closed 退出码 `2` 拒绝；授权启用且自检通过时返回退出码 `0` 并只读输出当前授权状态、单机硬上限、受控网桥、`active_bindings` 成员、`revocation_state` 摘要（至少包含 `min_allowed_iat_by_egress` 与 `min_allowed_generation_by_serial`，缺席键默认视为 `0`）、租约与 `dnsmasq` 健康态。
3. **挂桥、撤销失效与受限摘桥校验（防错绑他人设备、防释放后旧授权复用、防接口名复用）**：`stp-agent-priv` 的所有 `usbnet-*` 解析器必须设置 `allow_abbrev=False`，并严格执行以下校验：
   - **`usbnet-grant` 载荷、有效期与冷却签发契约**：控制面签发的 `usbnet_grant` 必须包含 `session_id`、`generation`、`host_id`、`device_serial`、`usb_devpath`、`egress`、`iat` 与短期 `exp`（默认 `15m`，范围 `5m–30m`）。控制面在认领首签、心跳 `pending_device_network_provisions` 下发与 `grant-renew` 时必须始终按控制面真实墙钟写入 `iat = int(time.time())`，不得向未来伪造 `iat`；控制面必须结合 `Agent` 从 `usbnet-status` 上报的 `min_allowed_iat_by_egress` 核验 `iat > min_allowed_iat_by_egress.get(egress, 0)`：若宿主尚在 `usbnet-teardown` 冷却窗内（`iat <= barrier`），`grant-renew` 与存量手动入口必须返回可重试 `503`（错误码 `USBNET_EGRESS_COOLDOWN` 与 `Retry-After` 秒数），控制面批量启网接口与心跳 `pending_device_network_provisions` 下发必须暂缓签发与下发该出口的 `usbnet_grant`（设备保持 `PROVISIONING` 等待冷却期满后的后续心跳再发），任务认领必须暂缓派发/签发该出口直至冷却期满（`iat > barrier`）；
   - **`usbnet-attach` 校验**：① 使用 root 属主 `control_plane_verify_pubkey` 校验 `--grant` 的 Ed25519 签名、`now < exp`、`grant.iat <= now + 30` 秒与 `exp - iat` 位于 `[300, 1800]` 秒，核验 `grant.host_id == conf.host_id` 且 `grant.egress` 位于 `conf.allowed_egresses`；② 在持有台账锁下核验三项撤销屏障（两张水位映射表缺席键均默认视为 `0`）：`(grant.session_id, grant.generation)` **不在** `revocation_state.revoked_sessions` 中、`grant.generation >= min_allowed_generation_by_serial[grant.device_serial]`（仅按 `device_serial` 比较，不得按 `usb_devpath` 跨设备比较代次）且 `grant.iat > min_allowed_iat_by_egress[grant.egress]`（阻断上次 `usbnet-teardown` 之前已签发但尚未挂桥的旧授权），任一命中即以 `STP_USBNET_GRANT_REVOKED` 硬拒绝（即使签名有效且尚未到 `exp`）；③ 按 ADR-0037 D10.4 可执行 sysfs 判据校验 `--iface`：校验接口名合法且非宿主默认路由上联口/`lo`/`docker0`/网桥，对内核 `/sys/class/net/<iface>`、`device` 与 `driver` 符号链接执行 `realpath` 并限定解析目标落于 `/sys/devices/`（排除 `/sys/devices/virtual/`）与 `/sys/bus/usb/drivers/` 且驱动属于 `{rndis_host, cdc_ncm}`，以 `O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC` 打开已校验真实目录 `<net_real>` 与 `<usb_dev_real>`，对其下全部叶子属性（`ifindex`/`address`/`serial`/`idVendor`）以 `O_NOFOLLOW` + `S_ISREG` 有界读取；④ 校验内核 sysfs 实读 `usb_devpath` 落于 root 属主 `allowed_usb_ports` 白名单、与 `--expect-devpath` 及 `grant.usb_devpath` 全等；⑤ 校验内核 sysfs 实读 USB 设备 `serial`（`iSerial`）与 `grant.device_serial` 全等；⑥ 排除当前重试键 `(grant.session_id, grant.generation)` 自身后，校验其余活跃条目数小于 `conf.usbnet_max_devices` 且 `usb_devpath` 与 `iface` 未被其他会话占用（满额时同一 `attaching` 会话重入不受自身占位阻塞），随后按 ADR-0037 D10.4 执行「预写 `attaching` → 置 `down` → 挂桥 → 开启并回读 `brport/isolated == "1"` → 仅核验通过后置 `up` → 更新 `attached`」，确保隔离未就绪时端口不得转发，成功后将 `min_allowed_generation_by_serial[grant.device_serial]` 单调推进至 `grant.generation`（使同一设备所有更低代次未过期授权立即失效，同时不影响同一物理口后续换入的新设备）；
   - **`usbnet-detach` 校验（独立于短期 `usbnet_grant` 有效期）**：① 在持有台账锁下按 `(session_id, generation)` 查询 `active_bindings`（同时覆盖 `attached` 与未收敛 `attaching` 条目；无论该会话的 `usbnet_grant` 是否已过期或已调用 `usbnet-revoke`，只要台账中仍有该旧绑定记录，wrapper 都必须支持按本条受限收敛；未命中台账时仅补记 `revoked_sessions` 并返回幂等成功，不得盲操作任意 `--iface`）；② 若调用方提供了 `--expect-iface` 或 `--expect-devpath` 且与台账记录不符，wrapper 必须拒绝并返回非零退出码（对齐 ADR-0037 D8 `--expect-slot`）；③ 按本款可执行 sysfs 判据比对 `ifindex`、`usb_devpath` 与 `mac` 并按完备三分支收敛：接口消失或任一项身份不符时（原设备拔出且接口名被复用），wrapper **不得触碰当前同名新接口**，仅删除旧台账、记入 `revoked_sessions` 并返回 `already_gone_or_reused`；身份匹配但当前未挂入任何网桥（含「预写 `attaching` 后、挂桥前中断」）时，先确保置 `down`、删除台账并记入 `revoked_sessions`，返回 `detached_unbridged`（若接口意外挂在非本受控网桥上，wrapper 不得操作他桥成员，仅清理自身无效台账、记入 `revoked_sessions` 并推进水位，返回 `already_gone_or_reused`）；身份与本受控网桥成员关系完全匹配时，先置 `down` 并摘桥，再删除台账并记入 `revoked_sessions`。
4. **三层默认拒绝网桥访问边界**：`usbnet-ensure-bridge` 与 `usbnet-attach` 必须落实以下隔离策略，不得仅依赖 `DOCKER-USER` 转发链：
   - **测试机 → 宿主机本机服务（`INPUT` 链）**：对源自受控网桥 `br-stpusb-*` 的入站流量默认 `DROP`，仅显式放行 DHCP（`UDP 67/68`）、ICMP echo-request（用于网关连通自检）以及（若 root 配置显式启用本地 DNS 转发时）绑定该网桥 IP 的 `UDP/TCP 53`；必须阻断测试机访问宿主机 SSH、控制面 HTTP、PostgreSQL、Redis 及其他一切本机监听端口；
   - **测试机 → 宿主管理网段与内网（`FORWARD` / `DOCKER-USER` 链）**：`stp-agent-priv` 必须配置默认阻断规则，不得将 `br-stpusb-*` 流量转发至宿主所属内网管理网段、其他 Docker 网桥及 RFC1918 / link-local 地址段（仅白名单放行 root 配置中登记的上游 DNS 服务器 `UDP/TCP 53` 及 Phase 2 显式授权的 VPN 出口网关），其余仅放行发往公网的出站流量与 `RELATED,ESTABLISHED` 回包；
   - **同桥测试机二层互访（L2 隔离）**：`usbnet-attach` 必须对每个挂桥 USB 网卡执行 `bridge link set dev <iface> isolated on`，阻断同网桥多台测试机之间的二层互访。
5. **能力上报与跨主机就地桥接拓扑**：
   - 只有当主机 root 配置授权 `usbnet_enabled=true`、`STP_USB_NET_ENABLED=true`、内核具备 `rndis_host` 驱动、宿主已安装 `dnsmasq` 且 `stp-agent-priv usbnet-status` 自检通过（退出码 `0`）时，Agent 才可以在心跳 `Host.agent_capabilities` 中声明 `"usb_net"`（常量定义于 `backend/agent/contracts/capabilities.py`，遵守 ADR-0054）并上报 `usbnet_max_devices` 及 `usbnet-status` 返回的 `min_allowed_iat_by_egress`（在 `host_now <= min_allowed_iat_by_egress[egress]` 冷却窗内暂缓该出口挂桥与自愈）；
   - 每台已声明 `"usb_net"` 能力的 `Agent host` 各自使用本地 `/etc/stp-usbnet.conf` 定义的保留 NAT 子网（默认 `10.200.0.0/22`）就地桥接本机 USB 设备，跨主机批量启网与跨主机 `PlanRun`（`network_supply_mode="usb_net"`）直接按各设备所属 `Agent host` 独立就地建网并受各宿主 `Host.usbnet_max_devices` 硬上限约束，无需绑定逻辑 `usb_net` 资源池。

### D7 前端「物理设备」批量控制与「网络供给」管理面及权限边界

1. 前端必须以 `/devices`（物理设备页）作为设备级网络状态观测与批量启停的主操作面，同时将 `/network-supply`（保留 `/wifi` 重定向、`adminOnly: true`）收敛为「WiFi 供给池配置」与「全网受管会话监控及高危审计放行」管理页：
   - **权限边界**：`普通登录用户` 可以在 `/devices` 对选中在线设备批量启用或关闭网络（仅可以选用直连 `usb_net` 或经 `/api/v1/resource-pools/available` 脱密后的活跃 `wifi` 池，控制面必须记录审计日志且不得写入密码）；新建、编辑、停用或删除 `wifi` 供给池、查看池明文密码与执行「专用审计放行」必须维持 `管理员` 权限（`require_admin`）。
2. `/devices` 与 `/network-supply` 的交互契约必须满足以下要求：
   - **`/devices` 页**：前端必须直接复用既有表格的「网络」列（将列显隐判据扩展为同时覆盖 `network_latency` 与受管网络供给摘要），并在复用项目/主机/机型筛选与跨页 `selection-preview` 的批量工具栏中提供「启用网络 / 关闭网络」入口（直接平级列出「USB 反向供网（直连）」与各已启用 WiFi 池），提交后展示逐台放行/跳过原因明细；
   - **`/network-supply` 页**：**Tab 1（WiFi 供给池管理）** 仅管理 `resource_type = "wifi"` 资源池（移除新建 `usb_net` 池表单及网桥/网段手工输入，并在页首导览前往 `/devices` 进行批量联网）；前端在 **Tab 2（已启用供网设备受管会话视图）** 必须支持按项目、Host、方式（`usb_net` / `wifi`）与状态筛选，以 `device_network_session` 为权威数据源覆盖 `source ∈ {"device", "job", "manual"}`（含 `PROVISION_FAILED` / `RELEASING` / `RELEASE_FAILED`），明示排除非受管硬编码 SSID 与激活前存量 WiFi Job，并保留一键强制断开与专用审计放行兜底入口。
3. `PlanRun` 发起弹窗中的网络供给选择器必须按当前 Plan 全部启用网络步骤的交集约束（`required_type` / `required_egress`）直接列出「USB 反向供网（直连）」（对应传参 `network_supply_mode="usb_net"`，仅当交集含 `usb_net` 时出现）与各脱密 WiFi 池（对应传参 `network_pool_id`），不得向非管理员暴露凭据字段，并明示「留空时沿用设备既有网络或跳过」。

### D8 显式不做（Out of Scope）与复议触发器

| 暂不做项 | 理由 | 复议触发器 |
|---|---|---|
| Phase 1 非 root 设备的本地 `VpnService`（如 `gnirehtet`）自动回退 | 引入辅助 APK 分发、系统授权弹窗与 VPN 槽位占用，违背「无 VPN 简单供网」核心诉求 | 出现规模化非 root 量产机必须走 USB 供网且无法扩容机房 WiFi AP 时 |
| Phase 1 生产开启 `usb_net` 的 `egress="vpn"` 透明代理链路 | 当前待机 YouTube 专项尚在筹备期，先冻结字段、双向出口匹配与架构边界，避免过早引入宿主机代理运维复杂度 | 在线视频待机专项正式立项并确认合规宿主出口节点与监控要求时 |
| 全机群默认开启 `usb_net` 常驻网桥 | 多数主机仅跑离线/刷机专项，无需额外网络守护与提权面 | 超过半数在线 Agent host 常态化承接联网专项时 |
| 移除既有 WiFi 模块与 `connect_wifi` / `monkey_setup` 存量路径 | MTBF、真实无线稳定性覆盖、非 root 与重启自连不可替代 | 仅当全部测试专项均不再验证 WiFi 驱动与无线场景时（预期不会触发） |

---

## 3. 备选方案与权衡

| 备选方案 | 放弃原因 |
|---|---|
| **方案 1：用 USB 反向供网彻底取代并移除 WiFi 模块** | 违背手机稳定性测试目标（摘除 `wlan0` 驱动/固件/功耗缺陷暴露面）、破坏 MTBF 套件（依赖真实 WiFi 与 `UiAutomatorTestData.xml`）、无法覆盖非 root 量产机。 |
| **方案 2：`adb reverse` + 宿主 HTTP 代理 + `settings put global http_proxy`** | 本机实测（F3）在离线设备上 `Active default network: none`，DNS/ICMP/UDP 全不通，多数 Android App 直接判无网，仅对极少数裸 HTTP 客户端有效。 |
| **方案 3：`gnirehtet`（`adb reverse` + 设备端本地 `VpnService`）** | 需安装与维护设备端 APK 及授权、占用唯一 VPN 槽位、与实机可能运行的诊断工具冲突，且用户态包转发吞吐显著低于内核态 USB RNDIS。 |
| **方案 4：独立 `stp-usbnetd` root systemd 服务** | 破坏 ADR-0037「单一提权入口」原则，额外增加一套跨主机安装、升级、健康探测与进程守护运维面。 |
| **方案 5：手动供网仅写 `device_network_session`，不持 `DeviceLease`** | 一轮复核已在内存库复现离线/刷机任务与手动会话并发双写；改用 ADR-0019 `DeviceLease(MAINTENANCE)` + 同锁序彻底闭合。 |
| **方案 6：将手动 WiFi 失联也塞入未注册的 `wifi_manual` ADR-0061 欠账条目** | 三轮复核已在归还函数隔离验证：未在 `ONBOARDED` 登记的专项会被 Agent 过滤、控制面跳过且无法清偿；WiFi 本身无 USB 复合模式足迹，保持 `manual_network_supply` 租约占位 + 独立重连回退与专用审计放行最干净。 |
| **方案 7：wrapper 仅验 `usbnet_grant` 签名与 `exp`、不设本地撤销水位** | 会话提前释放或换代后，尚未过期的旧 `grant` 仍可在余下 TTL 内重新挂桥；增补 root 属主 `revocation_state`（已撤销集合 + 单调代次水位）与 `usbnet-revoke` 彻底闭合，同时 `usbnet-detach` 仍可安全摘除已登记的旧绑定。 |
| **方案 8（v2.0 复盘放弃）：继续将 `usb_net` 塞入 `resource_pool`（或系统预置假池）+ `MAINTENANCE` 手动调试锁** | `usb_net` 网桥与子网参数实际固化在宿主机 `/etc/stp-usbnet.conf`，手工建 `usb_net` 池（甚至预置空壳池）只会增加心智负担与配置漂移；`MAINTENANCE` 独占锁会阻断设备在联网后继续运行普通/联网测试任务。v2.0 改为设备期望网络态主体 + `usb_net` 脱离建池直选。 |

---

## 4. 影响与风险

1. **安全与提权面（ADR-0037）**：`stp-agent-priv` 新增 `usbnet-*` 子命令前必须通过独立安全复核与边界单元测试（覆盖 root 属主未授权拒绝、自洽但未授权物理口/缺合法 `usbnet_grant` 拒绝、释放/换代后未过期旧授权拒绝再挂桥、摘桥接口名复用保护、`INPUT`/`FORWARD`/L2 三层隔离规则验证）。
2. **与设备归还、收尾保护及刷机的交互（ADR-0061 / ADR-0063 / ADR-0065）**：任务 `teardown_network` 接入 ADR-0065 A 类 `teardown_disarm`（`FinishingGuard`）；`JOB` 租约统一由 `handle_job_lease_release` 裁定；`usb_net` 接入 ADR-0061 `ONBOARDED` 族表，任务/手动 `usb_net` 未确认回收转标准欠账租约（`N+1`）并前置阻断 VBUS 刷机派发与认领，合法迟到 `confirmed` 同步收口会话；人工放行后对 ADR-0063 D3.11 作受限切电前复核增补而不改动 D7.3 纯观测边界。
3. **跨轨前置依赖（Owner 2026-11-26 协调裁决）**：`#3856`（挪机设备心跳不得被 `MAINTENANCE` 租约钉死 `host_id`）与 `#3904`（`/devices` 区分测试中 / 归还欠账 / 维护占用）是 Phase 1 激活前的必清前置项。
4. **USB 2.0 Hub 带宽竞争**：高密度 10/16 口 USB 2.0 Hub 共享 480 Mbps 带宽；D2 第 7 条与 D6 第 1 条通过 root 属主主机硬上限 `usbnet_max_devices`（跨池、双入口、未确认回收合并计数）严格兜底，建议优先在 USB 3.0 直连口或低密度 Hub 宿主机试点。
5. **跨芯片兼容缺口**：展锐机型（`unisoc`）的 USB gadget 函数名与 `EthernetTracker` 正则已合并至 `#4182` / `#4195` 单次联合实机探路清单（Phase 0）。

---

## 5. 分期落地切片与验收门槛（按 ADR-0058 批次交付规划）

> 本 ADR 转 `Accepted` 后，按 ADR-0058 批次流程拆分实施单元，不一次性大改主干。其中 Phase 0 / Phase 1a / Phase 1b / Phase 1c 为 B13（`#4212`）v1.1 基线；`v2.0` 完整设备期望态规划现按 Owner 2026-12-02 首期收窄裁定（`#4212` `issuecomment-7338548399`）收敛为先交付 **`v2.1` 切片（`B13-S1` / `B13-S2` / `B13-S3`）**，待首期三条实机路径验收闭环后再单独立项评估后置能力。以下逐阶段列出前置依赖、正向闭环与必测反例。

### v2.1 首期收窄交付切片（`B13-S1` → `B13-S2` → `B13-S3`，锚定 `#4212`）

| 切片 | 范围与契约对齐 | 验收门槛（含实机三条主路径） |
|---|---|---|
| **B13-S1（数据与仲裁，`#4328`）** | ① Alembic 允许 `DeviceNetworkSession.resource_pool_id` 可空（`ck_device_network_session_pool_by_type`），放开无租约无 TTL 手动 `usb_net` 与 `pre_flash_cleared` 释放原因；② Plan 内 `setup_network` 走无池 `usb_net(direct)` 并自动追加 `teardown_network(mode='disarm')` 快照/执行（复用手动 `usb_net` 时不拆网）；③ 手动开启幂等、关闭校验 `DEVICE_IN_USE`（仅被活跃任务占用时拒绝）、`flash_firmware` 预清转 `pre_flash_cleared` 并阻断认领直至退网确认。 | `test_b13_s1_usbnet_decouple.py` 全过；空库迁移 + `compare_metadata` 一致；Plan 保存与派发无需再配 `teardown_network` 且无需为 `usb_net` 建池。 |
| **B13-S2（`/devices` 批量开关与 Agent 复用，`#4332`）** | ① 新增 `POST /api/v1/devices/bulk-usb-net`（`require_admin`，复用 500 台批量写上限 + 按主机分组调用 Agent `bulk_usb_net` RPC，逐台返回成功/跳过/`DEVICE_IN_USE`/待清理明细；`enable` 超时或回滚未确认维持 `RELEASING`）；② `DeviceListItemOut` / `DeviceOut` 投影 `active_network_type/status/source`，`/devices` 表格与抽屉以 `<Usb />` 与 `<Wifi />` 区分图标；③ `pipeline_engine.py` 在 `network_session["reused_manual"]` 为真时跳过重复建网与误撤网。 | 在 `/devices` 按筛选勾选 1 台、多台或全部筛选设备直接开关，原地核对逐台状态与 `<Usb />` 图标；兼容 Plan 跑完后手动 `usb_net` 仍保留；关闭时拔线转待清理、重连归还。 |
| **B13-S3（UI 清理与 ADR 收口，`#4333`）** | ① `PlanExecutePage` / `DispatchCockpit` 允许含 `setup_network`（`required_type=usb_net` 或可走无池直连）的 Plan 不选池直接预览与执行，并在 `required_type=""` 且 `required=false` 时明确提示默认跳过语义；② `NetworkSupplyPage` 移除独立「手动开启调试供网」选机弹窗与新建 `usb_net` 资源池表单，保留 WiFi 池管理、会话监控与强释/审计放行（后端 `POST/PUT /api/v1/resource-pools` `usb_net` 建池兼容入口明确后置收敛）；③ 同步本 ADR `v2.1` 与 Agent Note。 | Vitest 与 `check:quick` 全绿；仅配一条前置 `setup_network` 的 Plan 在发起页无需选池直接启动并自动完成联网与收尾。 |

| 阶段 | 切片内容与前置依赖 | 验收门槛（含必测反例） |
|---|---|---|
| **Phase 0（前置探路、清雷与裁决）** | ① 本 ADR（含 Phase 1 允许登记 `wifi+vpn` 池）已于 2026-11-27 转 `Accepted`，后续实施前须完成 ADR-0037 D10（`usbnet-*` 提权子命令）独立复核；② 完成 Owner 指定的 Phase 1 必清前置单：**`#3856`**（心跳不得因 `MAINTENANCE` 租约钉死挪机 `host_id`，保障 `usb_net` 欠账挪机自动清偿；另一前置单 **`#3904`** 已于 PR #4207 / `a76b32fb5` 合入 `main`）；③ 随 `#4182` / `#4195` 联合实机探路清单完成 1 台展锐实机 `svc usb setFunctions rndis/ncm` 与 `EthernetTracker` 探测。 | ADR-0037 D10 复核通过；`#3856` 合入并生效（`#3904` 已合入）；展锐实机探测结论落文档。 |
| **Phase 1a（数据面与控制面契约）** | ① Alembic 迁移新增 `device_network_session` 表（含 `RESERVED` 预留态、D2.2 精确 `CHECK` 约束允许 `RESERVED` 与 `RELEASED/unclaimed_canceled` 空租约、部分唯一索引及 `release_reason` 含 `late_confirmed`）与 `Host.usbnet_max_devices` 显式列；② `resource_pool` 校验支持 `usb_net`、Phase 1 拒绝 `usb_net+vpn`、双向出口匹配、纯存量 Plan 双键选池约束与新旧混排交集校验；③ 任务三时点交接（物化 `RESERVED` → 认领绑定 `JOB` 租约并签发 `usbnet_grant` → 终态 `handle_job_lease_release` 统一裁定与未认领取消核销）；④ 手动供网同事务获取 `DeviceLease(MAINTENANCE)` 并为 `usb_net` 签发首个 `usbnet_grant`、新增 `grant-renew` 续签端点、跨池单机硬上限与目标池去重全局上限校验；⑤ `usb_net` 欠账交接（`N → N+1`、`apply_discharge_sync` 与 `apply_late_confirmed` 同事务同步收口会话）、手动 `wifi` 失联保持 `manual_network_supply` 租约与重连释放回调、专用审计放行事务。 | 后端测试全绿，必须覆盖以下反例：① **手动开启 vs 普通离线 / 刷机 / VBUS PlanRun 并发竞态**（同事务仅一方成功）；② **存在无活跃 Job 的归还欠账 `ACTIVE` 租约时**手动开启被拒；③ **未认领（`PENDING`）即取消/中止**时 `RESERVED` 会话同事务转为 `RELEASED/unclaimed_canceled` 通过 `CHECK` 约束且不触碰租约（同时验证 `PROVISIONING` 或 `teardown_confirmed` 空租约被 `CHECK` 拒绝）；④ **`usb_net` 双侧已清、但同设备另一专项仍欠账时**，`device_network_session` 核销为 `RELEASED` 而 `JOB` 租约转为欠账租约不提前释放；⑤ **任务代次 `N` 转欠账 `N+1` 后用 `N+1` 重连清偿成功**并同步收口会话与欠账租约，**旧代次 `N` 调清偿返回 `DEBT_TOKEN_INVALID`**；⑥ **先收到匹配原 Job 令牌 `N` 的合法迟到 `confirmed` 终态**，同事务关闭欠账、将 `device_network_session` 置 `RELEASED(late_confirmed)` 并释放欠账租约，随后设备重连可正常派发；**重复重放同一迟到终态幂等且不触碰新会话**；⑦ **手动 `wifi` 失联释放不产生未登记 `device_return_debt` 行**，保持 `RELEASE_FAILED` + `manual_network_supply` 租约占位，重连回调或专用审计放行均能同事务收口会话与租约；⑧ **手动 `usb_net` 未确认转欠账后重连清偿或专用审计放行**同时收口会话与租约；⑨ **`grant-renew` 仅对活跃会话与有效租约签发**，会话已 `RELEASING`/`RELEASED`、代次不符或手动过期均被拒；⑩ **跨多主机共享同池 + 跨池 + 终态后仍 `RELEASING` 占位**不重复计数且触顶拒绝；⑪ **纯存量 Plan 双键传 `usb_net` 被拒**、`connect_wifi` 自动选 `wifi(direct)`、`monkey_setup` 无 SSID 跳过、混排交集拒绝；⑫ 凭据剥密白名单零回归。 |
| **Phase 1b（提权边界与 Agent 供网闭环）** | ① `stp-agent-priv` 新增 `usbnet-*`（含 `usbnet-revoke`）白名单子命令、root 属主配置与 `allowed_usb_ports`、`control_plane_verify_pubkey` 验签 `usbnet_grant`、root 属主 `active_bindings` + `revocation_state`（水位仅按 `device_serial`）两阶段台账、可执行 sysfs 身份校验、`usbnet-teardown` 关闭语义及 `INPUT`/`FORWARD`/L2 三层隔离与边界单测；② `backend/agent/settings.py` 收敛 `STP_USB_NET_*`（默认关）与心跳上报 `"usb_net"` + `usbnet_max_devices`；③ 新增脚本族 `setup_network` / `teardown_network`（`teardown_network` 接入 **ADR-0065 A 类 `teardown_disarm` `FinishingGuard`**，含 `wifi` 变更快照回退与 `usb_net` 真实 DNS/出口/默认路由校验）；④ 注册 `usb_net` 到 ADR-0061 `ONBOARDED` 族表，接入 `ReturnDebtConsumer` 重连 `N+1` 清偿、手动 `wifi` 失联重连回调、长稳 `grant-renew` 续签自愈及 ADR-0063 D3.11 受限切电前复核。 | Wrapper 单测 + 在 1–2 台试点主机完成双机真机验收，必须覆盖以下反例：① **root 属主未授权时** wrapper 全拒（含 `usbnet-status` 退出码 `2`）；② **自洽但未在 `allowed_usb_ports` 或缺少合法签名 `usbnet_grant` 的目标**被 `usbnet-attach` 拒绝；③ **手动 `usb_net` 首次启网签发生效**、**长稳超过 `usbnet_grant` 有效期后经 `grant-renew` 自愈恢复**、**同一设备会话释放/调用 `usbnet-revoke`/换代后未过期旧 `usbnet_grant` 被 `usbnet-attach` 拒绝（`STP_USBNET_GRANT_REVOKED`）**，同时成对验证**同一物理 USB 口换入低代次新设备后，新设备合法 `usbnet_grant` 仍可以正常挂桥**，且**在旧授权已过期或撤销状态下 `usbnet-detach` 仍能基于台账安全摘除该旧绑定**；④ **旧会话 `usbnet-detach` 遇到接口名被另一活跃会话复用**（`ifindex`/`usb_devpath` 不符），wrapper 仅清旧台账且绝不摘除新会话网卡；⑤ **`usbnet-teardown` 有活跃绑定默认拒绝、空绑定关闭及 `--force` 关闭均先推进 `min_allowed_iat_by_egress` 并落盘撤销再摘桥/停 `dnsmasq`/清规则/删桥且零残留**，且成对验证 **`usbnet-status` 暴露 `min_allowed_iat_by_egress` 与 `min_allowed_generation_by_serial`（缺席键默认 `0`），冷却窗内控制面拒绝签发（`503 USBNET_EGRESS_COOLDOWN + Retry-After`）且不伪造未来 `iat`，冷却期满后按真实 `iat > barrier` 新签的 `usbnet_grant` 可以正常挂桥，而故意使用 `teardown` 前 `iat`（含已挂桥及「已签发、尚未挂桥」）仍被 `STP_USBNET_GRANT_REVOKED` 拒绝**，以及 **`attaching` 故障收敛与隔离前置**（预写后挂桥前中断由 `usbnet-detach` 返回 `detached_unbridged` 并写撤销；满额时同一 `attaching` 会话重入 `usbnet-attach` 不自阻塞；挂桥前强制 `down` 且 `brport/isolated == "1"` 回读前不得 `up`，隔离失败或回滚未完成时端口保持 `down` 不转发）；⑥ **测试机访问宿主本机端口、宿主内网管理段、同桥另一台测试机**全被阻断；⑦ **网关通而外网/NAT/DNS 断**与 **WiFi 仍为默认网络**均不得报 `ACTIVE`；⑧ **刚切 RNDIS 后模拟 Agent 崩溃 / 回收时拔线失联**，确认保留欠账并阻断 VBUS 刷机，重连经 `ReturnDebtConsumer`（`N+1`）清偿回纯 `adb` 再刷机零冲突；⑨ **在途自愈与回收并发**持锁串行无竞态；⑩ 人工放行后下个普通任务触发 `init` 残留核验；VBUS 刷机对人工放行未验证态设备在首次切电前阻断残留网桥绑定或先切回纯 `adb`，同时回归验证**正常在线 ADB 设备（`0e8d:201c`）VBUS 刷机路径不受破坏**。 |
| **Phase 1c（前端「网络供给」管理面）** | ① `/wifi` 升级为「网络供给」（`/network-supply` + `/wifi` 重定向），落地「供给池管理」与「已启用供网设备（受管会话视图）」双 Tab（明示排除非受管硬编码 SSID 与激活前存量 WiFi Job，标注 `legacy_path=true`、`RESERVED`/`RELEASING`/`RELEASE_FAILED`、支持手动调试启停/续期/强释/专用审计放行）；② PlanRun 发起弹窗升级为「网络供给选择器」。 | Vitest + 隔离预览实机截图核验（普通用户无凭据泄漏、受管视图口径与界面提示一致、冲突/欠账状态清晰）。 |
| **Phase 2（按需激活 VPN 出口）** | ① 解锁 `usb_net` 的 `egress="vpn"` 准入并在试点宿主网关侧打通 `br-stpusb-vpn` 透明代理/TUN 出口与隔离策略；② 在线视频待机专项 Plan 声明 `required_egress="vpn"` + `require_validated=true` 跑通 YouTube 定时播放闭环。 | 待机专项真机连续 24h YouTube 播放验收通过，验证 `VALIDATED` 点亮且手机零 VPN App、零宿主本机端口暴露。 |
| **v2.0 迭代（设备网络主体化 + `usb_net` 解耦建池 + 心跳异步收敛）** | ① **U1（Schema 与模型）**：Alembic 迁移新增 `device_desired_network` 表、`DeviceNetworkSession.resource_pool_id` 可空与 `source='device'`/`PROVISION_FAILED`/`saved_desired_{type,egress,pool_id,generation}`，并拆分为 `RESERVED` 与运行态两组部分唯一索引；② **U2（控制面 API、心跳与仲裁）**：`resource_pool` 回归纯 `wifi` 池，新增 `POST /api/v1/devices/bulk-network-supply`（普通用户可用、部分放行、`disable` 遇在跑 `JOB` 延迟至终态退网）、心跳下发 `pending_device_network_provisions`（含冷却暂缓）与 `provision-report` 回报（`PROVISION_FAILED` 先双侧回滚、回滚失败直转 `RELEASE_FAILED` + 欠账）、`PlanRun` 支持 `network_supply_mode="usb_net"`、四路派发仲裁（普通/同池复用不拆网、异池临时切换并按最新意图恢复、`flash_firmware` 自动预清并等待全部 `wifi`/`usb_net` 会话退网，关机设备须强释/审计放行）及 `DeviceListItemOut.network_supply_summary`；③ **U3（Agent 异步收敛与脚本新版本）**：`UsbNetRuntimeCoordinator` 建网/退网/自愈卸至按 `serial` 去重的后台 `ThreadPoolExecutor`（不阻塞 5s 心跳），发布 `setup_network@1.1.0` 与 `teardown_network@1.1.0`（支持 `desired_network_preserved` 且共用 `device_usbnet_lock`）；④ **U4（前端双入口）**：`/devices` 复用既有「网络」列并接入批量启停弹窗、`/network-supply` 收敛为纯 `wifi` 池管理与全网会话筛选监控、`PlanExecute` 直选 `usb_net` 或 `wifi` 池。 | ① 后端测试覆盖：批量启停部分放行与 `usbnet_max_devices` 限额、普通用户无权建池但可批量启停、两组部分唯一索引下异池覆盖 `RESERVED` 与 `source='device'` 共存及终态按最新意图恢复、`PROVISION_FAILED` 回滚失败直转 `RELEASE_FAILED` + 新建欠账租约、普通/同池 `PlanRun` 复用不拆网、`disable` 遇在跑 `JOB` 延迟退网、`flash_firmware` 预清期望态并等待全部 `wifi`/`usb_net` 会话 `RELEASING` 退网后认领（含关机 `vbus_cycle` 拦截直至审计放行）、`usb_net` 无 `resource_pool_id` 端到端链路；② Agent 测试覆盖：心跳异步建网/线程池不阻塞心跳、断线重连后自愈恢复；③ 前端 Vitest + `ui-preview-review` 截图验收（含按项目筛选批量连网并观察复用「网络」列收敛）；④ 1 台含 `#4297` 的 Debian 13 试点主机真机实测通过。 |

---

## 6. 关联实现与文档

- 数据模型与资源池服务：`backend/models/resource_pool.py`、`backend/services/resource_pool.py`、`backend/api/routes/resource_pools.py`
- 准入事务、认领、终态归还与租约：`backend/services/admission_pump.py`、`backend/services/agent_claim.py`、`backend/services/agent_completion.py`、`backend/services/device_return.py`、`backend/services/lease_manager.py`、`backend/agent/device_return.py`
- 派发与准入校验：`backend/services/plan_wifi.py`、`backend/services/plan_dispatcher_core.py`、`backend/services/plan_dispatcher_sync.py`、`backend/api/routes/plans.py`
- 既有联网脚本：`backend/agent/scripts/connect_wifi/connect_wifi.py`、`backend/agent/scripts/monkey_setup/monkey_setup.py`
- Agent 提权与能力：`backend/agent/stp_agent_priv.py`、`backend/agent/contracts/capabilities.py`、`backend/models/host.py`
- 前端管理面：`frontend/src/pages/wifi/WifiPage.tsx`、`frontend/src/layouts/navItems.ts`
