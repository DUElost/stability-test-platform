# ADR-0063：无 ADB 设备的 USB 切电刷机（`trigger_mode=vbus_cycle`）

- 状态：**Accepted** v1.6（2026-12-08 批次 B18 修订 D4 第 2 条与 D5 第 2 条：在严格满足 ADR-0061 D5 第 12 条六项硬约束时，允许显式声明 `remediate_flash_integrity=true` 的纯原子 `vbus_cycle` 刷机 PlanRun 原地接管纯 `flash_integrity` 洁净失败欠账设备，其余欠账与混债仍照常拒绝；2026-12-02 v1.5：Owner 在 #4339 裁定——`verify_version` 缺省 true，必要情况下步骤参数可以设为 false，脚本不得因此拒绝 `vbus_cycle`；关闭核验时成功判据为写包成功、开机到 ADB、跳过 OOBE，并修订 D3 第 3、5 条与新增第 14 条、§5.2；落地 `flash_firmware` 1.4.9。v1.4：2026-12-02 v1.4：由 [ADR-0069](./ADR-0069-flash-pipeline-lane-scheduling.md) v1.0 D2.3 修订本 ADR D4 第 6 条「独立 `vbus_slots` 主机并发上限」表述——主机刷机并发上限统一归口为单一配置 `K`（默认 `K=1`），`vbus_slots` 降级为仅控制是否认领离线 `vbus_cycle` 候选设备的开关门控，含 `_recover_unconfirmed_claims` 同口径扣减；2026-11-10 v1.3：15.93 LX3 金丝雀（PlanRun 1255 / Job 206578）中，V5 工具接 PIPE 时块缓冲，`com portName` 回显到达时 tty 节点已消失，按 D3 第 4 条判「解析不出口」止损，未写入固件；D3 第 4 条补写：V5 `vbus_cycle` 必须以行缓冲启动工具，并按本次尝试上电后的 tty → 口历史与实时结果合并核对，合并后恰好一个口才可用，失败闭合语义不变；按 #3924 复核第 1 轮补写：先查实时后取记录、记录从 wrapper 上电返回后开始、工具退出后停采样冻结记录再按本轮回显重算、上一轮遗留回调不得影响本轮；按第 2 轮补写：输出 reader 未在宽限内结束不得判成功，记录改为从调用 wrapper 上电之前开始；第 3 轮退回规划者（ADR-0058 D11 第 3 条），补写「输出完整消费」判据与信号打断停止流程时的结算要求；第 4 轮补写「回显逐次核对」与结算按步骤完成；第 5 轮按 P2 完整日志订正绑定标记的定义（只认 `portName is` 与 `symbolic_link`，大小写规则与严格解析一致），V5 行内每一处 `/dev/ttyACM` 引用都必须解析到槽位口，并补写特权调用与结算的信号临界区；第 6 轮再次退回规划者：tty 引用改为白名单形态、V5 与 V6 的标记与严格解析同源，信号结算改为无锁登记加有界排空（取代第 5 轮的信号临界区），排空超时的残余登记为已知限制（Owner 2026-11-11 在决策卡上裁定）；第 7 轮第三次退回规划者，V5 出现 `symbolic_link` 即止损；第 9 轮补写节点名归一与同一行单次解析，并写明结算时限归 #3933；第 8 轮第四次退回规划者后 Owner 在决策卡上选择拆分：第 5–8 轮为在途特权操作与门控恢复补写的判据（信号临界区、在途排空、门控恢复、预算）全部撤回，本版恢复行为与第 4 轮一致，这部分属原有问题（#1025、#1591），另由 #3933 设计；v1.2：Owner 在决策卡上选甲，新增 D7（槽位 USB 在位观测与派发页选择，#3918），只增加观测面与前端选择，D1–D6 不变；按 #3919 复核第 1 轮补写 D7 第 2 条：Agent 读取映射与 wrapper 同一套 D1 约束；按 #3921 复核第 1 轮补写 D7 第 5 条「在线主机」含心跳时效、第 6 条排除欠账设备；v1.1：15.93 实测 V5 `flash_tool` 的 `-p` 在 Linux 上按 sysfs 口名过滤并能完成刷机（#3892 comment 6764214206），Owner 确认 552 只能用 V5；D3 第 4 条订正为 V5 与 V6 都必须带 `-p` 并核对回显绑定口，不再只允许 V6；按 #3917 复核第 1 轮补写：V5 缺少可信绑定回显时不得判成功，vbus 门控口径不得改成 `full`，§5.2 同步；第 2 轮补写每行回显只解析一次；v1.0：阶段 B 真机验收通过（PlanRun 1245，#3892 comment 6759014489），Owner 裁定转 Accepted（§8 第 7 项）；ADR-0037 D8 同批生效（ADR-0037 v0.7）；本版决策无改动；v0.12：阶段 B 真机验收（PlanRun 1242）发现派发时已关机的设备过不了 ADR-0061 D6 第 1 条的 init 残留检查（adb 探针），刷机前必然失败并记成欠账；Owner 裁定选甲，新增 D5 第 3 条（vbus 刷机作业的残留检查推迟到第一个步骤成功之后），D6 第 1 条增补其发布面，§5 第 3 项同步；v0.11：阶段 B 真机验收（PlanRun 1242）发现 D4 第 6 条的串行守卫把停在 INIT→PATROL barrier 的作业算作在跑，两台设备互相等待；订正为只计仍在刷机的作业（`execution_state` 非 `WAITING_BARRIER`/`PATROL_SLEEP`），§5.3 同步；v0.10：按 #3899 定向复核（comment 6731346242）P2 订正 D2 第 6 条与 D3 第 9 条（参数级能力标记 `usb-power/expect-slot`）、D3 第 4 条与第 11 条的措辞、D6 第 1 条的执行主体，§5.2 补旧 wrapper 反例；v0.9：按 #3899 定向复核（comment 6708089815）新增 `--expect-slot` 切电前比对（D2 第 1、8 条，D3 第 13 条），消解 D3 第 8 与第 13 条的冲突，补写作约定与 §5 验收清单；v0.8：Owner 裁定 §8 第 6 项选甲，D2 第 9 条的残余面第一期接受，§8 无待裁项；v0.7：按 U2–U4 独立复核订正 D3 第 4、6、8 条与 D4 第 6 条——vbus 必须开启 V6 端口绑定，OOBE 只取跳过部分，刷后异常同样隔离，vbus 作业不论设备在线与否只走 vbus 名额；v0.6：按独立复核（PR #3899 comment 6706217246）收口 D1/D2/D3/D4/D6 与写作约定，D2 新增第 8 条残余面待 Owner 裁定（§8 第 6 项），§6 拆分 U2 激活步骤；v0.5：Owner 提供关机态 lsusb（`0e8d:2046`），§8 第 5 项转已裁，D3 第 11 条放行集合补 2046；v0.4：Owner 裁定 §8 第 4 项（unauthorized 排除）与「设备必须已关机」前提，新增 D3 第 11–12 条，订正 D3 第 6 条键序；新增 §8 第 5 项待裁；v0.3：Owner 答复 §8 三项，见 §8；新增 §8 第 4 项待裁；v0.2：补 F11 与 D4 第 5–6 条，Agent 认领侧也要改，D6 第 1 条随之订正为随 Agent 代码发布；v0.1 2026-11-07 起草；Owner 已在项目对话中裁定「与 B8 并行实施、第一期不加迁移」，本稿待定向复核通过后转 Accepted）
- 优先级：P1
- 目标里程碑：M7
- 日期：2026-11-07
- 决策者：Owner
- 标签：刷机, 提权, USB Hub, 派发准入, Agent 主机
- 归属域：semantic-ownership flash-tool
- 关联：[#3892](https://github.com/DUElost/stability-test-platform/issues/3892)（需求载体）；
  [风险台账 R-05](../notes/architecture/2026-09-03-platform-risk-register.md)；
  [ADR-0037](./ADR-0037-agent-host-privilege-boundary.md)（本稿 D2 修订其白名单，对应其 D8，ADR-0037 v0.7 生效）；
  [ADR-0051](./ADR-0051-release-unit-and-content-addressing.md)（脚本按新版本发布）；
  [ADR-0058](./ADR-0058-planned-batch-execution.md)（本需求命中 D7「协调激活 + 安全」强判据，按批次交付）；
  [ADR-0061](./ADR-0061-device-return-contract.md)（失败后的设备归还与欠账）；
  [ADR-0066](./ADR-0066-unified-network-supply-and-usb-net.md)（v1.0 D4 第 5 条对本稿 D3 第 11 条增补 `usb_net` 人工放行未验证态设备的首次切电前本机复核，不动 D4、D7 第 3 条纯观测边界及正常在线 ADB 路径）；
  [刷机路由设计](../design/2026-08-honor-flash-firmware-routing.md)
- 版本记录：
  - v1.0 2026-11-10 阶段 B 真机验收通过（PlanRun 1245），Owner 裁定转 Accepted（§8 第 7 项）。
  - v1.1 2026-11-10 修订 D3 第 4 条：V5 与 V6 都必须带 `-p` 并核对回显绑定口。
  - v1.2 2026-11-10 新增 D7：槽位 USB 在位观测与派发页选择关机设备（`#3918`）。
  - v1.3 2026-11-10 修订 D3 第 4 条：V5 `vbus_cycle` 行缓冲启动与上电后 tty → 口历史核对（PlanRun 1255）。
  - v1.4 2026-12-02 由 ADR-0069 v1.0 D2.3 修订 D4 第 6 条：统一归口主机并发上限 `K` 并降级 `vbus_slots` 为离线候选门控。
  - v1.5 2026-12-02 Owner 在 `#4339` 裁定：`verify_version` 缺省 true，必要情况下可设为 false，修订 D3 第 3、5 条与新增第 14 条。
  - v1.6 2026-12-08 批次 B18 修订 D4 第 2 条与 D5 第 2 条：满足 ADR-0061 D5 第 12 条六项硬约束时允许受控原子 `vbus_cycle` 重刷原地接管纯 `flash_integrity` 洁净失败欠账设备。

## 1. 背景与证据（2026-11-07，main `3e605a1`）

### 1.1 需求

现行 `flash_firmware` 依赖设备开机且 ADB 在线：刷前用 `adb reboot` 让设备流经 BROM/Preloader 窗口。
设备关机（插着 USB 时呈现 `0e8d:2046`，§8 第 5 项）、User 版本关闭调试或系统假死时，ADB 不可用，现场只能人工插拔。
#3892 要求用可逐口切电的 USB Hub（`uhubctl`）代替人工插拔，并把「切电 → 刷写 → 开机 → 跳过 OOBE →
版本核验」做成单台闭环，单主机严格串行。
`0e8d:201c` 是 MLD-LX2/LX3/NX2 开机后的正常 ADB 态（也是 HONOR DA 态），不是关机态；槽位口出现 201c 即按开机态处理（D3 第 11 条）。

### 1.2 现行代码事实

| # | 事实 | 位置 |
|---|---|---|
| F1 | 设备心跳缺失超过 `DEVICE_OFFLINE_TIMEOUT`（默认 60s）后，控制面把设备行改为 `OFFLINE`。关机设备因此一律是 `OFFLINE`。 | `backend/api/routes/heartbeat.py:142-169` |
| F2 | 派发准入对 `OFFLINE` 设备以 `device_offline` 拒绝。 | `backend/services/plan_dispatcher_sync.py:197` |
| F3 | Agent 认领再过滤一次：`adb_connected=False`、`adb_state∈{offline,unknown}` 或 `status=OFFLINE` 的设备不进入候选。 | `backend/services/agent_claim.py:209-216` |
| F4 | `adb reboot` 前若设备不在 `device` 态，脚本跳过 reboot，工具停在 USB 上等待；现场人工插拔即可被捕获。vbus 方案等价于把「人工插拔」换成「工具就绪后开启端口供电」。 | `backend/agent/scripts/flash_firmware/flash_firmware.py:1444` |
| F5 | 门控（隐藏非目标 MTK 口）按 `STP_DEVICE_SERIAL` 在 sysfs 反查目标口；关机设备没有可查的 serial，必须改用静态槽位。 | `flash_firmware.py:522`、`:2213` |
| F6 | 主机锁 `/tmp/stp-flash-firmware.lock` 由单个脚本进程以 `flock` 持有；锁不能跨 Pipeline 步骤。 | `flash_firmware.py:346`、`:1283` |
| F7 | 刷后已有 `boot_completed` + USB 拓扑稳定等待（`boot_stabilize_seconds`）与 `ro.build.version.incremental` 核验。 | `flash_firmware.py:116`、`:871`、`:1885` |
| F8 | wrapper `stp-agent-priv` 不随热更新下发，更新需逐台跑 `update_agent.yml`（ADR-0037 §4「运维代价」、§5 第 5 条先例）。 | `tools/ansible/playbooks/update_agent.yml:134-163` |
| F9 | 脚本按包分发，不进 Agent 代码载荷（ADR-0051 Phase 3）；已发布版本不可原地改。 | `stp_agent_priv.py` `FIXED_EXCLUDES` 的 `scripts/` 项 |
| F10 | `Device` 表没有机架或槽位字段（R-05）。 | `backend/models/host.py`（`class Device`） |
| F11 | Agent 的认领槽位 = 在线健康设备数 − 活跃设备数；在线健康设备为 0 时健康闸门也返回 0。槽位 ≤ 0 时 Agent 不调用认领接口，且只保留前 `available_slots` 个作业。设备全部关机的刷机主机因此永远不会认领。 | `backend/agent/capacity_reporter.py:106-109`、`backend/agent/claim_loop.py:51-60` |

### 1.3 与 B8 的关系

B8（#3800）在途单元 G4（#3877 / PR #3897）、#3875（PR #3896）、#3889 改动的是扫描、上送、影子轮与心跳计数，
与本 ADR 涉及的文件（刷机脚本树、wrapper、派发与认领准入、Agent 认领循环）没有交集。本 ADR 第一期不加迁移，
因此不进入 B8 的迁移链排序。脚本走包分发、wrapper 走 Ansible；但 Agent 认领循环（F11、D4 第 5 条）是
Agent 代码，会改变控制面的期望 digest，而 #3875 的影子能力守卫要求主机 digest 与期望值一致，
所以这部分必须进入 B8 的 Agent 代码滚动（见 D6 第 1 条）。
其余三个发布面（wrapper、脚本包、控制面准入）都不在 Agent 代码载荷内，不改变期望 digest。

## 2. 决策

### D1 槽位映射：主机本地、root 属主的单一来源

1. 每台装有可控 Hub 的主机必须有一份映射文件 `/etc/stp-agent/usb-power-slots.json`，属主 `root:root`，
   权限 `0644`；父目录 `/etc/stp-agent` 必须为 `root:root 0755`，不得 group/other 可写（防同目录 rename 替换；
   Agent 进程要读这份文件，目录必须可搜索）。内容为 serial 到槽位的映射：

   ```json
   {"schema": 1, "slots": [{"serial": "<adb serial>", "hub_location": "1-1.4", "port": 3}]}
   ```

2. 映射文件必须只由 Ansible（inventory `host_vars`）写入；其他主体不得写入，Agent 用户不得有写权限。
3. wrapper（D2）与刷机脚本（D3）都必须只从这份文件读取槽位；脚本不得接受步骤参数里的 `hub_location` 或 `port`。
4. 映射文件中 `serial` 必须唯一，`(hub_location, port)` 必须唯一；`schema` 必须为 1，每条只含 `serial`、`hub_location`、`port`
   三个字段，`hub_location` 必须匹配 `usb-authorized` 的端口名正则，`port` 必须是 1–16 的整数。wrapper 读到违反任一条的文件时
   必须拒绝全部切电请求（`uhubctl -p` 接受端口列表与范围，未校验的 `port` 可以一次切断整个 Hub）。
5. 第一期不得新增数据库迁移。槽位入库（R-05 的 rack/slot 字段）留作第二期，另立单元。

### D2 提权窄面：`usb-power` 子命令（修订 ADR-0037，对应其 D8）

1. wrapper 新增子命令：

   ```
   stp-agent-priv usb-power --serial <serial> --expect-slot <hub_location>:<port> --action {on|off|cycle} [--delay <int>]
   ```

2. wrapper 必须按 `--serial` 在 D1 映射文件中查槽位；查不到时必须以非零退出拒绝。wrapper 不得接受用来指定切电目标的
   Hub 位置或端口参数；`--expect-slot` 只用于第 8 条的比对，切电目标必须只取自映射。
3. wrapper 必须要求 `--serial` 匹配 `^[A-Za-z0-9._:-]{1,64}\Z`；必须要求 `--expect-slot` 存在，且其 `hub_location`
   匹配 D1 第 4 条的正则、`port` 为整数 1–16；必须只在 `--action cycle` 时接受 `--delay`，取值 1–30，越界即拒绝；
   parser 必须设 `allow_abbrev=False`。
4. wrapper 必须用固定 argv 调用 `/usr/sbin/uhubctl -l <hub_location> -p <port> -a <action> [-d <delay>]`，
   不经 shell；子进程环境只留 `LC_ALL=C` 与 `PATH=/usr/bin:/bin`，超时 60s。
5. wrapper 必须在调用前校验：
   - `/usr/sbin/uhubctl` 是 root 属主、非 group/other 可写的普通文件；
   - 映射文件以 `O_NOFOLLOW` 打开，`fstat` 为普通文件、root 属主、非 group/other 可写、不超过 64 KiB；父目录同样为 root 属主且非 group/other 可写；
   - `hub_location` 在 `/sys/bus/usb/devices/` 下解析为 `/sys/devices` 内同名的真实目录（沿用 `usb-authorized` 的判定）。
6. `capabilities` 输出必须包含 `usb-power` 与参数级标记 `usb-power/expect-slot`（后者表示本子命令实现了第 1 条的 `--expect-slot` 比对）；ADR-0037 §4 不变量第 2、3 条的强控制与测试清单必须同批补上本子命令。
7. 安装链不得新增或修改 sudoers 行（ADR-0037 D6：仍是 wrapper 单命令）。
8. wrapper 必须在调用 `uhubctl` 之前比对查表得到的槽位与 `--expect-slot`；不一致时必须以 exit 2 拒绝，stderr 带
   `STP_USB_POWER_SLOT_MISMATCH`，且不得执行任何切电（映射在调用方与 wrapper 两次读取之间被改写时，不会先切错一次）。
   wrapper 成功时必须在 stdout 回显本次实际使用的 `serial`、`hub_location`、`port` 与 `action`，供调用方做纵深核对（D3 第 13 条）。
9. 信任边界的残余面：wrapper 不校验主机锁、作业或租约，Agent 用户可以对映射里任一已登记 serial 直接切电，
   包括同主机上另一台正在跑测试的设备。本边界只保证「不能指定任意 Hub 或端口」，不保证「只能操作当前作业的设备」。
   Owner 2026-11-07 裁定第一期接受这一残余面（§8 第 6 项，甲）；第二期槽位入库时，规划者必须重新评估作业绑定。

### D3 刷机脚本：`flash_firmware` 新版本增加 `trigger_mode`

1. 实施者必须以 `flash_firmware` 的新版本落地（ADR-0051；不得原地改已发布版本），新增步骤参数
   `trigger_mode ∈ {"adb_reboot", "vbus_cycle"}`，缺省为 `adb_reboot`。
2. `trigger_mode` 缺省时，新版本的行为必须与上一版本逐项一致；现有版本测试必须全部通过。
3. `vbus_cycle` 的单台流程按顺序为：取主机锁 →（ADB `device` 态时 `adb reboot -p`，见第 11 条）→ `usb-power off` → 等待
   `vbus_off_settle_seconds`（缺省 12，取值 10–30，下限对齐 #3892 的 10–15s 放电要求）→ 启动刷机工具进入 USB 扫描 → 工具就绪回调中
   `usb-power on` → 捕获与写包 → 等待开机与 ADB → 跳过 OOBE →（`verify_version` 为 true 时）版本核验 → 释放主机锁。
4. 门控目标口必须取自槽位（sysfs 名 `<hub_location>.<port>`），不得在 `vbus_cycle` 下按 serial 反查。
   `vbus_cycle` 必须开启端口绑定：工具带 `-p <槽位口>`，并逐行核对工具回显的绑定口。V6 回显 `symbolic_link`，取其末段；
   V5 回显 `com portName is: /dev/ttyACMn`，脚本必须经 `/sys/class/tty` 把它解析成 sysfs 口再核对。主机不是 Linux 时，
   即使步骤参数 `require_port_binding=true`，脚本也必须在取锁前失败；`require_port_binding=false` 时，脚本同样必须在取锁前失败（复核 #3902：关掉绑定等于让工具扫全部 MTK 口）。
   v1.1 订正：v1.0 只允许 V6。2026-11-10 在 15.93 实测 V5 `-p`（#3892 comment 6764214206）：给不存在的口时，现场 BROM 设备被跳过、
   不绑定；给槽位口时完整刷机成功；给别的口时目标设备被跳过。2026-08 记录的「打开层不动作」与当时的 ttyACM 权限问题一并消失。
   每行回显只解析一次 sysfs，判可解析、判错口与记已验证必须用同一个结果。同一行里同一节点被多处引用时，脚本必须只查一次实时 sysfs、只取一次记录，
   并复用该结果；已验证回显按 `com portName is` 标记所在位置逐个计数，普通引用不计入（#3924 第 9 轮）。
   节点名必须先归一为内核写法 `ttyACM<数字>` 再查询（大写路径 `/DEV/TTYACM0` 指向同一节点，#3924 第 9 轮）。
   v1.3 补写（PlanRun 1255）：V5 工具的 stdout 接管道时块缓冲，回显可能在 tty 节点消失之后才到达。V5 的 `vbus_cycle` 必须用 coreutils
   `stdbuf -oL -eL` 启动工具；主机上找不到 `stdbuf` 时，脚本必须在取锁前失败。脚本必须在每次尝试中记录上电之后出现过的 ttyACM 节点及其 sysfs 口，
   核对回显时把实时结果与该记录合并：合并后恰好一个口才可以作为绑定口；没有口按「解析不出」处理，多于一个口按歧义处理，两者都必须立即终止工具。
   调用 wrapper 上电之前的记录不得计入；调用期间的记录必须保留（通电可能早于 wrapper 返回），期间若有别的口用过同名节点，按歧义处理。
   每行必须先查实时结果，再读取记录。工具退出后，脚本必须先停止采样并冻结记录，再按本轮记下的每条回显重算
   （只计回显到达之前开始的采样）；任一条不恰好等于槽位口、采样线程未能停止、或工具输出的 reader 未在宽限内结束，都不得判成功。上一轮遗留的输出回调不得改变本轮的核对状态。
   信号结算同样必须先停止采样，再断电隔离与释放锁。
   **输出完整消费**（v1.3，#3924 第 3 轮退回规划者）：V5 `vbus_cycle` 判成功之前，脚本必须确认工具的 stdout 与 stderr 都已读到 EOF，
   且每一行都已完成绑定核对。输出必须以替换方式解码，非法字节不得中断读取。下列任一情况发生时，脚本不得判成功，必须按「无法核对」处理
   （不重试，结算时断电隔离）：任一 reader 未读到 EOF；任一 reader 在等待宽限后仍未结束；读取抛出异常；任一行的核对回调抛出异常。
   **信号打断停止流程**（v1.3，同上）：信号处理中停止采样，不得获取被打断的主线程可能持有的任何锁或同步原语（含 `threading.Event` 的内部锁）；
   主线程在停止采样、读取或写入记录的任一步被信号打断时，停止采样都必须在有界时间内返回，信号结算随后依次执行断电隔离、门控恢复与释放锁。
   结算必须按步骤记录完成情况：信号在结算的任一步中途到达时，处理器里的结算必须从未完成的步骤继续做完，不得因结算已经开始而直接返回（#3924 第 4 轮）。
   **范围说明**（v1.3，Owner 2026-11-11 决策卡裁定）：本条不规定在途特权操作（wrapper 切电、`authorized` 写入）与信号结算的先后顺序，
   也不规定门控恢复记录的落盘、删除时机与孤儿恢复的前提。这些行为与 1.4.1 相同，属原有问题（#1025、#1591），由 #3933 另行设计；
   本条也不规定整段信号结算的时限：结算能否在 Agent 对 `flash_firmware` 的 8 秒强杀宽限内完成，同样归 #3933。本条保留的只是停采样不取锁
   与结算按步骤完成两项要求。#3924 第 5–8 轮复核中复现的反例记录在 #3933。
   **回显逐次核对**（v1.3，#3924 第 4 轮；第 5 轮订正）：`vbus_cycle` 下，一行里每一处绑定标记（`portName is`、`symbolic_link`）都必须严格解析并逐一核对；
   每类标记的计数与严格解析必须使用同一组匹配标志（均不区分大小写），V5 与 V6 都如此（#3924 第 6 轮）。
   V5 工具在回显之后还会打印 `path name(/dev/ttyACMn), port name(/dev/ttyACMn)` 一类的行（P2 日志），这类行不是绑定标记。
   **tty 引用白名单**（#3924 第 6 轮）：V5 下一行里每一处 `/dev/ttyACM`（不区分大小写）都必须恰好是 `/dev/ttyACM<数字>`，数字之后只能是行尾、空白或 `)`；
   其他任何字符都必须按「无法核对」止损，不得截取前缀作为节点名。该形态取自 P2 日志与 PlanRun 1255 日志；V5 输出出现新形态时，必须先修订本条，
   修订之前一律止损。每处引用都必须按先实时、后记录合并后恰好解析到槽位口，否则必须止损。只有 `com portName is` 回显计为绑定回显。
   V5 不回显 `symbolic_link`：V5 输出中出现 `symbolic_link` 标记时，不论链接内容如何，脚本都必须按「无法核对」止损（#3924 第 7 轮）。
   标记个数与严格解析出的回显个数不等时，脚本必须按「无法核对」止损。节点名之后紧跟字母、数字或替换字符的，不算严格解析。
   带端口或 tty 字样的行里出现解码替换字符时，脚本也必须按「无法核对」止损。任一处解析不出、有歧义或不等于槽位口，都必须止损。V5 回显的 tty 解析不出 sysfs 口时，脚本必须立即终止工具；V5 工具退出前始终没有回显目标口时，脚本不得判成功，必须按止损处理（不重试，结算时断电隔离）。
   V5 与 V6 在 `vbus_cycle` 下的门控都必须只压制可刷态口（不含 `201c`），步骤参数、环境变量与未知取值都不得改成 `full`，初始门控与重试前重新门控都如此。
   非 `vbus_cycle` 路径的 V5 命令行与回显处理不变。
5. 主机锁必须覆盖第 3 条从「取锁」到「跳过 OOBE」的全部阶段；`verify_version` 为 true 时还必须覆盖版本核验。锁外不得开启任何槽位的供电。
6. 跳过 OOBE 必须在本脚本内完成，配方取现行 `oobe_skip` 1.1.x 的跳过部分：写 `user_setup_complete` 与
   `device_provisioned` 两个标志 → force-stop setupwizard → 唤醒 224 → 解锁 82 → HOME 3，以两个标志回读为 1
   作为判据（v0.3 写成「224 → 82 → force-stop → 3」，与 `oobe_skip` 实际顺序不符，v0.4 订正）；
   单条 adb 命令的超时不得超过本阶段剩余预算。`oobe_skip` 的 `adb root` 与 `system_locales` 不属于跳过 OOBE，
   脚本不得在锁内执行；需要时由 Plan 在后续步骤用 `ensure_root` / `oobe_skip` 完成（与 §8 第 2 项「`ensure_root` 不进锁」同口径）。
   脚本不得 import 其他脚本包的代码。
7. 脚本必须为各阶段设置独立硬超时，缺省值：BROM 捕获 120s、写包沿用现行工具超时、开机到 ADB 300s、OOBE 60s、版本核验 60s。
8. 开启供电之后的任一阶段失败、超时或抛出异常，脚本必须对本槽位执行 `usb-power off`，再释放锁；只有全链成功且没有抛出异常时，
   脚本才可以保持供电。第 13 条第 2 款的情形是唯一例外：脚本不得再做隔离断电。隔离断电同样必须带脚本读到的槽位，
   wrapper 因映射已改写而拒绝时，脚本必须把结果记为隔离失败；
   SIGTERM / SIGINT / SIGHUP 处理器必须走同一收尾路径。`usb-power off` 本身失败时，脚本仍必须释放锁，并在结果 JSON
   标记隔离失败。SIGKILL 不可捕获，门控由下一任脚本按现有 gate-state 机制恢复；槽位供电状态由下一任 vbus 刷机的首次断电覆盖。
9. 脚本在取锁之前必须确认 wrapper `capabilities` 同时含 `usb-power` 与 `usb-power/expect-slot`（只报 `usb-power` 的旧 wrapper 未实现 `--expect-slot`），且本机有 D1 映射文件、目标 serial 在其中；
   任一不满足时必须直接失败，并且不得执行任何切电动作。
10. 结果 JSON 必须带 `trigger_mode` 与 `vbus` 段（槽位、各阶段耗时、隔离是否执行）。
11. 设备必须已关机（Owner 2026-11-07）：开机态的手机断电再上电不经过 BROM，工具检测不到刷机口。脚本必须按下列规则
    满足或拒绝这一前提，拒绝时不得执行任何切电动作。取锁之前脚本必须只做只读探测（ADB 状态、槽位口枚举、wrapper 能力、映射）；既有的孤儿门控恢复（上一任脚本被 SIGKILL 后把残留的 `authorized=0` 恢复为 1，见第 8 条）是唯一例外，它不切电，但可能改变被上一任门控端口的 `authorized`（本 job 的槽位口恰是上一任的非目标口时，该口的 USB 授权状态会变）；锁内第一次切电前的复核覆盖这一变化：
    - ADB 为 `device` 态时，脚本必须在取锁前按 serial 反查 sysfs，确认设备就在映射槽位口上，不符即失败；
      然后在取锁后、第一次 `usb-power off` 之前执行 `adb reboot -p`，等设备从 adb 消失、且槽位口不再呈现开机态
      （可刷态与关机态 `0e8d:2046` 都算已关机；`vbus_poweroff_timeout_seconds`，缺省 60），超时即失败；
    - ADB 为 `unauthorized` 时，脚本必须直接失败：关机与重启都无法用命令做到（与 D4 第 2 条 `device_error` 照常拒绝同口径）；
    - 其它 ADB 状态（`offline`、不可见等）进切电流程；
    - 槽位口 `<hub_location>.<port>` 上已有不在可刷态（`0e8d` 且 PID ∈ `_BROM_GATE_PIDS` = `0003/2000/2001/3000/2026`，
      不含 `201c`）、也不在关机态（`0e8d:2046`，§8 第 5 项）的 USB 枚举时，脚本必须判为开机态并失败；这一条识别
      「开机但没开 ADB」的设备。取锁后第一次切电前必须再复核一次。
12. `trigger_mode=vbus_cycle` 且未给 `firmware_dir` 时，设备读不到 `ro.product.model`，步骤必须用参数 `model` 声明机型；
    脚本必须在切电前按族表与固件 manifest 的 `models` 校验声明值，刷后必须回读机型，与声明不一致判失败。
    `adb_reboot` 路径不读本参数，指纹路由不变。
13. 槽位一致性按两款执行：
    - 第 1 款：脚本每次调用 `usb-power` 都必须带 `--expect-slot <脚本读到的 hub_location>:<port>`。wrapper 以
      `STP_USB_POWER_SLOT_MISMATCH` 拒绝（D2 第 8 条，此时没有任何口被切）时，脚本必须立即失败；第 8 条的隔离断电照常尝试，
      映射仍不一致时 wrapper 会再次拒绝，结果记为隔离失败。
    - 第 2 款：断电、上电、隔离三处，wrapper 回显的槽位仍与脚本读到的不一致（说明 wrapper 没有按 D2 第 8 条比对）时，
      脚本必须立即失败，并且不得再执行任何切电动作，包括第 8 条的隔离断电；上电回显不符或上电失败时，脚本必须杀掉刷机工具
      并终止尝试，不得重试；隔离回显不符时，脚本必须把结果记为隔离失败。
14. `verify_version` 缺省必须为 true。实施者可以在步骤参数中把 `verify_version` 设为 false；脚本不得因关闭版本核验而拒绝
    `vbus_cycle`。关闭核验时，脚本必须以写包成功、开机到 ADB、跳过 OOBE 作为成功判据，并在结果中记录核验已跳过。
    `verify_version` 为 true 时，脚本必须在取锁前确认路由有目标版本（固件 `manifest.json` 的 `version`），否则必须失败且不得切电。
    声明机型路由的刷后机型回读不因关闭版本核验而跳过。

### D4 派发与认领准入：只为 vbus 刷机步骤放行 `device_offline`

1. 派发准入（F2）与 Agent 认领（F3）对同一判据放行：作业 `pipeline_def.lifecycle.init` 的第一个步骤是
   `script:flash_firmware` 且其参数 `trigger_mode == "vbus_cycle"`。两处必须用同一个判定函数。派发侧有三个调用点，
   必须都接入，且都按冻结的 Plan 快照判定（判定参数不得有放行缺省值）：
   - `prepare_plan_run`（排队理由）；
   - 准入泵终检 `admission_pump.admission_transaction`（用 `pr.plan_snapshot`）；
   - legacy `complete_plan_run_dispatch` → `_validate_dispatch_devices_sync`。
   认领侧按作业的 `pipeline_def` 判定。
2. 对普通 `vbus_cycle` 刷机作业，控制面在放行时仅可以豁免 `device_offline` 与认领侧的 ADB 状态过滤；控制面必须对 `not_found`、`no_host`、`host_retired`、`device_retired`、`serial_conflict`、`device_error`、`host_offline`、`host_maintenance`、`device_return_debt`、`active_lease` 照常拒绝。当该 `vbus_cycle` 刷机 `PlanRun` 同时满足 ADR-0061 D5 第 12 条全部六项受控原子重刷条件时，控制面可以额外放行纯 `flash_integrity` 洁净失败欠账及其承载的 `MAINTENANCE` 欠账租约。在上述受控原子重刷 `JobInstance` 被认领时，控制面必须在认领事务内执行原地 `MAINTENANCE → JOB` 租约交接。对含任何其他义务族欠账、非洁净失败欠账或非欠账 `ACTIVE` 租约的设备，控制面必须照常拒绝。认领侧豁免 ADB 过滤后，控制面必须在 vbus 候选查询中继续显式排除 `status=ERROR` 与 `adb_state=unauthorized`。
3. 被放行的设备必须已有设备行且绑定到某台主机；第一期控制面不得为从未上线的设备自动建行。
4. 不满足第 1 条的作业，控制面的准入与认领行为必须与现行完全一致。
5. Agent 在本机存在 D1 映射文件时，必须在认领请求中带 `vbus_slots=1`，并且在 `available_slots ≤ 0` 时也调用认领接口；
   映射文件不存在时，Agent 不得带该字段，行为与现行一致。
6. 控制面必须把 vbus 刷机作业与普通作业分开计数：普通作业仍受 `capacity` 限制；放行的关机设备上的 vbus 作业
   每次认领最多返回 `vbus_slots` 个，不占用 `capacity`。（**ADR-0069 v1.0 D2.3 修订**：主机级刷机并发上限统一归口为单一配置 `K`（默认 `K=1`），`vbus_slots` 不再作为独立于 `K` 之外的第二套刷机并发上限，而是降级为仅控制是否允许认领离线 `vbus_cycle` 候选设备的开关门控，并与 `_recover_unconfirmed_claims` 共同计入同一 `active_lanes`/`K`；未带 `vbus_slots` 的旧 Agent 仍不得认领关机设备上的作业。）
   vbus 候选查询在 `capacity=0` 时也必须执行。未带 `vbus_slots` 的请求（旧 Agent）不得认领关机设备上的作业。
   关机设备上只有最早一条 PENDING 作业是 vbus 刷机作业时，控制面才可以认领它；`uq_job_active_per_device` 保证一台设备同时只有
   一条 PENDING/RUNNING 作业，所以不存在「较早非 vbus + 较晚 vbus」的混合队列。本 host 已有仍在刷机的 vbus 作业时，
   控制面不得再返回新的 vbus 作业。「仍在刷机」指作业为 RUNNING，且运行子状态 `execution_state` 不是 `WAITING_BARRIER`
   或 `PATROL_SLEEP`；子状态为空（刚认领、首个心跳未到）也算仍在刷机。停在 INIT→PATROL barrier 的作业在等同 PlanRun 的
   下一台设备到达，控制面不得把它算作仍在刷机（阶段 B 真机验收 PlanRun 1242：算进来会让两台互相等到 barrier 超时）。
   vbus 刷机作业不论设备是否在线，控制面都必须只经 vbus 名额认领：控制面必须先从普通候选中滤掉 vbus 刷机作业，再按 `capacity` 截断，
   使 vbus 作业既不被普通名额认领、也不挤占普通名额（复核 #3901：否则普通路径可绕过上一句的守卫）。控制面必须将 vbus 名额的候选限定为目标 Agent host 上未退役、非 `ERROR`、非 `unauthorized` 且满足以下租约条件之一的在线或关机设备：当前无 `ACTIVE` 租约，或仅持有 `MAINTENANCE` 欠账租约且该待认领 `vbus_cycle` `JobInstance` 满足本节第 2 条与 ADR-0061 D5 第 12 条全部受控原子重刷条件。控制面必须继续维持 `K` 并发上限与 `vbus_slots` 门控限制。未带 `vbus_slots` 的请求
   （旧 Agent）认领不到任何 vbus 作业，作业保持 PENDING（D6 第 4 条）。

### D5 与设备归还契约的关系

1. `vbus_cycle` 失败后槽位处于断电态，设备不会回到在线；这一结果按 ADR-0061 进入欠账，本 ADR 不新增例外。
2. 除满足 ADR-0061 D5 第 12 条全部六项条件的受控原子重刷 `PlanRun` 外，控制面不得将有欠账的设备派发给 `vbus_cycle` 刷机作业。对不满足该条件的欠账设备，控制面必须在 Owner 或管理员按 ADR-0061 完成清偿或人工放行后才可以允许派发。
3. ADR-0061 D6 第 1 条要求 Agent host 在每个 job 跑 init 步骤之前做残留检查，探针走 adb；派发时已关机的设备在刷机前
   必然得不到探针结果（阶段 B 真机验收 PlanRun 1242：设备 B 等满 600s 后 `init_return_check:failed`，并记成欠账）。
   对满足 D4 第 1 条的作业，Agent host 必须先执行 `lifecycle.init` 的第一个步骤（vbus 刷机），该步骤成功后再做残留检查，
   检查通过后才执行其余 init 步骤。刷机步骤不建立任何专项足迹，ADR-0061 D6 第 1 条「建立本 job 足迹之前先确认」的要求不变；
   刷后设备已开机，探针能给出真实回读。判据与控制面共用 `backend/agent/contracts/vbus_flash.py`。
   - 刷机步骤已启动且返回失败时，Agent host 不得执行残留检查，并且必须执行本 job 的 teardown（与先查后刷的作业一致）。
   - 刷机步骤启动前（含执行许可交接之后、进入 STARTED 之前）已知租约丢失或作业已取消时，Agent host 不得启动刷机，
     必须以 abort 结束本 job，且不得执行本 job 的 teardown（本 job 没有任何动作；复核 #3915 P1）。
   - 推迟的残留检查返回失败或抛出异常时，Agent host 必须以 init 失败结束本 job，且不得执行本 job 的 teardown
     （与先查后刷的作业一致；复核 #3915 P2）。
   - 对不满足 D4 第 1 条的作业，Agent host 必须保持现行的残留检查时机。

### D6 发布与激活

1. 本 ADR 有五个发布面：wrapper + 映射文件 + `uhubctl` 包经 Ansible 只下发到装有可控 Hub 的主机；
   脚本新版本经包发布；准入改动随控制面常规部署；Agent 认领循环（D4 第 5 条）随 Agent 代码发布。
   D5 第 3 条（init 残留检查推迟）是第五个发布面，实施者必须让它随 Agent 代码发布。
   前三者不改变 Agent 期望 digest，实施者不得把前三者与 B8 的 Agent 代码滚动合批。Agent 认领循环与 D5 第 3 条的改动，
   实施者都必须随一次联合 Agent 发布滚动（认领循环首选 G4、#3875、#3889 那一次；赶不上截止就顺延到下一次），并且不得单独部署 Agent。
   对 D5 第 3 条的改动，实施者必须同批发布控制面与全机队 Agent。理由：它们改变期望 digest，
   #3875 守卫要求全机队 digest 一致；它在没有映射文件的主机上不改变行为。U4 部署前，实施者必须核对控制面
   `compute_desired_artifact_digest` 与该次联合发布一致；影子开关保持关闭，直到全机队 digest 匹配。
2. 激活只发生在 Plan 显式选择 `trigger_mode=vbus_cycle` 时；不设全局开关。
3. 首次真机验收必须在 1 台主机、2 台设备上完成 #3892 验收清单；只有验收通过后，实施者才可以在其他主机下发映射文件。
4. 实施者必须只把 vbus Plan 派到已具备映射文件与新 Agent 的主机；旧 Agent 不带 `vbus_slots`，作业会一直 PENDING。

### D7 槽位 USB 在位观测与派发页选择（v1.2，#3918）

1. 关机态 `0e8d:2046` 在 lsusb 里没有 serial，只有 D1 映射文件能把 USB 口对到设备行。存在映射文件的主机上，Agent 必须在每次心跳
   按映射逐条读 `/sys/bus/usb/devices/<hub_location>.<port>/idVendor` 与 `idProduct`，并在 `capacity.usb_power_slots` 上报
   `{serial: [<hub_location>:<port>, vid_pid 或 null]}`。读取不得经 wrapper，也不得需要 root。
2. 映射文件不存在、不可读或格式不对时，Agent 不得上报该键，心跳其余部分不受影响。「格式不对」与 D1 第 4 条同一套数据约束：
   wrapper 整份拒绝的映射（含两个 serial 对到同一物理口），Agent 必须整份不上报；wrapper 接受的映射，Agent 必须逐条上报，
   不得另设主机级条数上限。属主与权限检查仍只在 wrapper（D1、D2）。
3. 在位状态是纯观测，不得参与 capacity、健康闸门、派发准入或 Agent 认领判定；D4 不变。
4. 在位分类只用共享契约 `backend/agent/contracts/usb_presence.py` 的一个函数：`0e8d:2046` 为关机（`powered_off`），
   `0e8d:201c` 为开机 ADB 态（`adb_mode`），其他非空值为 `other`，空为 `absent`。控制面与前端不得另写判据。
5. 控制面在设备列表上按 serial 给出该设备的在位状态，并给出 Plan 是否满足 D4 第 1 条（同一判定函数）。没有上报的主机，字段为空。
   在位数据只存在主机心跳 `host.extra` 中，不新增表，不进 Redis。设备列表默认隐藏陈旧设备（ADR-0057），但在线主机（状态为 `ONLINE` 且心跳未超过
   `HOST_HEARTBEAT_TIMEOUT_SECONDS`，徽标与豁免用同一判据）报告为 `powered_off` 的映射设备不得按陈旧隐藏：它在物理上就在槽位上，关机多久都不影响 vbus 刷机。
6. 派发页只在 Plan 满足 D4 第 1 条时，允许勾选 `OFFLINE`、无欠账且在位状态为 `powered_off` 的设备；其他 `OFFLINE` 设备仍不可选。
   派发页的放开不替代后端准入，`run/preview` 与 D4 的拒绝理由照常生效。
7. 第 1、2 条改变 Agent 代码输入集，实施者必须让它随一次全机队 Agent 发布（D6 第 1 条）；第 5、6 条只改控制面，
   可以先于 Agent 发布上线，此时字段为空，页面行为与现行一致。

## 3. 备选与否决

- **wrapper 接受 `--location` / `--port`（#3892 原写法）**：否决。sudoers 不约束 wrapper 参数（ADR-0037 D6），
  按位置与端口切电等于让 Agent 用户能断开主机上任何 Hub 口，包括正在跑测试的设备。按 serial 查 root 属主映射，
  参数空间收窄到映射里登记的槽位。
- **槽位写进 `Device` 表**：推迟到第二期。要加迁移，必须排在 B8 迁移链（PR #3896、#3897）之后，拖慢交付。
- **OOBE 与自检作为后续 Pipeline 步骤**：否决用于锁内阶段。锁不能跨步骤（F6），#3892 要求锁覆盖到主界面确认。
  `check_device` / `ensure_root` 不进锁（§8 第 2 项已裁）。
- **新建独立脚本族 `flash_firmware_vbus`**：否决。门控、进度戳、工具驱动与重试逻辑必须复用；跨族不能 import，复制会让两份刷机实现漂移。
- **D7 改为解析主机级 `lsusb` 输出**：否决。关机态没有 serial，只能计数，对不上设备行；按槽位读 sysfs 才能逐台对应。
- **派发侧加全局开关**：否决。激活面已经由 Plan 参数显式表达，再加开关只多一处配置漂移。

## 4. 影响

- 新增一个提权子命令，ADR-0037 白名单与测试清单同步扩展。
- 准入多一条按作业内容判定的分支；`device_offline` 不再是对所有作业都成立的拒绝理由。
- 刷机主机需要额外装 `uhubctl` 与映射文件；没有映射文件的主机行为不变。

## 5. 验收

沿用 #3892 验收清单，并补充：

1. wrapper（单测）：
   - 未登记 serial、`--delay` 超限或用于非 `cycle`、缩写参数、缺 `--expect-slot` 或其取值非法，均被拒绝；
   - `--expect-slot` 与映射不一致时，在调用 `uhubctl` 之前拒绝；
   - 映射文件：symlink、group/other 可写、非 root 属主、超过 64 KiB、父目录 group/other 可写或非 root 属主、`schema`/字段/`port` 1–16 非法、
     serial 或槽位重复，均整份拒绝；
   - `uhubctl` 非 root 属主或 group/other 可写时拒绝；`hub_location` 不在内核 sysfs 树内时拒绝；
   - 固定 argv、环境只留 `LC_ALL`/`PATH`、超时 60s、非 root 拒绝；成功时回显实际槽位。
2. 脚本（单测）：
   - `trigger_mode` 缺省时与上一版本逐项一致（现有测试全绿）；
   - 取锁前各闸失败时零切电：映射、`capabilities`（含旧 wrapper 只报 `usb-power`、缺 `usb-power/expect-slot` 的反例）、端口绑定（V5 与 V6）、`unauthorized`、`device` 态端口身份、槽位口开机态
     （`0e8d:2046` 放行、`201c` 拒绝）、未声明 `model`、`verify_version=true` 且无目标版本；
   - `verify_version=false` 不得在取锁前拒绝；成功路径跳过 prop 版本核验并记录 `skipped_reason`，开机与 OOBE 仍必须通过；
   - `device` 态的 `adb reboot -p` 在取锁之后执行；
   - 上电后各阶段失败、超时、抛出异常与收到信号，都在释放锁前断电隔离；成功时保持供电；
   - wrapper 以槽位不一致拒绝时不切任何口；回显不一致时不再切电。
   - V5 的 `vbus_cycle` 命令行带 `-p <槽位口>`；回显口不等于槽位口、回显的 tty 解析不出口、工具退出前始终没有回显目标口，三种情况都判失败、不重试并断电隔离；
   - V5 的 `vbus_cycle` 经 `stdbuf -oL -eL` 启动，缺 `stdbuf` 时零切电；回显在 tty 节点消失后到达、记录中只有槽位口时核对通过；
     记录中只有邻口时判错口；同名节点在本次尝试中出现过两个口时判歧义；调用 wrapper 之前的记录不计入，调用期间采到的目标口记录保留；实时查询期间写入的邻口记录计入；
     reader 未结束时判失败；采样线程启动失败时结算照常完成；
     输出完整消费：stderr 出现非法字节后，后续行（含回显）仍逐行核对；核对回调抛异常、读取抛异常、未读到 EOF，三种都判失败、不重试、断电隔离；
     不传完整消费参数的调用方解码方式不变；
     信号结算：主线程持有采样器的锁或同步原语时注入信号，停止采样在有界时间内返回，隔离与释放锁照常执行；
     正常结算进行到一半时收到信号，处理器里的结算完成其余步骤后进程才终止（只验步骤完整，不验时限；时限归 #3933）；
     全大写路径 `/DEV/TTYACM0` 在节点仍在与只剩记录两种情况下都按标准节点核对通过；同一行重复引用同一节点时实时与记录各查一次，
     回显只按标记计数（v1.3 第 9 轮）；
     回显逐次核对：节点名夹非法字节、节点名后紧跟字母、标记在但形态不对、同一行先目标口后邻口（V5 与 `symbolic_link` 各一例），都判止损；
     15.93 P2 成功刷机完整日志逐行回放（节点存在与已消失两种）不误杀且只计一处绑定回显，同一日志映射到邻口时止损；`/dev/ttyACM0-neighbor` 与
     `path name(...)` 行里的非完整节点名或邻口都止损；大写回显按同一规则解析（v1.3 第 5 轮）；
     tty 引用白名单：目标口回显之后出现 `path name(/dev/ttyACM0<分隔符>neighbor)`，分隔符取 `;` `@` `,` `:` `-` 字母 `/` `.` 都止损；
     已知形态（行尾、空白、`)`、`\r`、全大写路径）通过；`symbolic_link` 的各种大小写写法在 V6 下按同一规则解析并核对，邻口止损；
     V5 行里出现 V6 链接形态时止损（v1.3 第 6 轮）；V5 先收到正确回显、再收到带目标口的 `symbolic_link`（含 `/dev/ttyUSB0` 链接）时止损（v1.3 第 7 轮）；
     逐行核对之后才写入的在途邻口记录在最终判定中计入；上一轮超时遗留的回显回调不能让本轮判成功；采样线程未停止时判失败；信号结算先停采样（v1.3）；
   - `gate_pid_scope` 的步骤参数、环境变量取 `full` 或未知取值时，`vbus_cycle` 的初始门控与重试前重新门控仍只压制可刷态口；非 `vbus_cycle` 的 V5 不核对 V5 回显。
3. 准入（单测，覆盖派发与认领两处）：
   - 只有满足 D4 第 1 条的作业放行 `device_offline`，三个派发调用点都覆盖；其他拒绝理由不受影响；
   - 认领：`ERROR`/`unauthorized`、退役、ACTIVE 租约不放行；`capacity=0` 时 vbus 名额照常认领；旧 Agent 认领不到 vbus 作业；
     在线设备上的 vbus 作业只走 vbus 名额；本 host 已有仍在刷机的 vbus 作业时不再返回新的；
     停在 `WAITING_BARRIER` / `PATROL_SLEEP` 的 vbus 作业不阻挡同 PlanRun 的下一台。
   - Agent（单测）：vbus 刷机作业的执行顺序是「刷机 → 残留检查 → 其余 init 步骤」；非 vbus 作业仍先做残留检查；
     刷机已启动且失败时不做残留检查且执行本 job 的 teardown；刷机启动前丢租约、推迟的残留检查失败或抛出异常时，
     不执行本 job 的 teardown（D5 第 3 条）。
4. 在位观测（单测，D7）：有映射与无映射；四类分类；映射格式错误时不上报且心跳不受影响；控制面按 serial 匹配，未上报时为空；
   派发页在 vbus Plan 下可选关机设备，非 vbus Plan 下不可选，无映射的 `OFFLINE` 设备不可选。
5. 真机：1 台主机、2 台关机设备，串行完成全链路；注入卡开机，确认断电隔离后第 2 台照常完成。

## 6. 实施单元（按 ADR-0058 批次）

| 单元 | 内容 | 复核 |
|---|---|---|
| U1 | 本 ADR + ADR-0037 D8 | Owner 裁定 + 独立复核 |
| U2 | wrapper `usb-power`、Ansible 下发映射文件与 `uhubctl`、测试（激活拆为 U2a / U2b / U2c，见下） | 必须复核（安全） |
| U3 | `flash_firmware` 新版本 `trigger_mode=vbus_cycle`、测试 | 必须复核（难回退：物理断电） |
| U4 | 派发与认领准入放行、Agent 认领循环 `vbus_slots`、测试 | 必须复核 |
| U5（v1.2） | D7：Agent 上报与共享分类（U5a，随全机队 Agent 发布）；控制面字段与前端两页（U5b，随控制面部署） | 必须复核 |

U2、U3、U4 可以并行实施。激活顺序：
1. U2a：wrapper 与 `uhubctl` 下发到装有可控 Hub 的主机（`update_agent.yml` + `ensure_usb_power_slots.yml` 的安装部分）；
2. U2b：映射文件只下发到验收主机；
3. U3 发布；
4. U4 部署（控制面 + 随联合 Agent 发布滚动，D6 第 1 条）；
5. 真机验收（D6 第 3 条）；
6. U2c：验收通过后，其余主机下发映射文件。

## 7. Revisit

1. 第二期槽位入库（R-05）落地后，D1 映射文件改为由控制面下发或由数据库生成；届时重审 D2 的查表来源。
2. 若出现「从未上线的新设备也要 vbus 刷机」的需求，重审 D4 第 3 条。

## 8. Owner 裁定与待裁项

已裁（2026-11-07，Owner 在项目对话中答复）：

1. Hub：16 口 USB Hub，芯片 Realtek RTS5411（USB 3.2 节点 `0bda:0411`，USB 2.1 节点 `0bda:5411`）。
   Owner 已用 `uhubctl` 实测可以单独给一个口断电。D3 的真机验收以该 Hub 为准。
2. `check_device` / `ensure_root` 不进锁：设备落到 OOBE 之前，这两步没有意义。锁内只做到 OOBE 跳过与版本核验；
   这两步作为同一 Plan 的后续步骤在锁外执行。
3. 待刷设备在平台都已有设备行（平台另有 lsusb 方式确认物理在线，但 ADB 不一定在线）。D4 第 3 条成立。
   注：lsusb 只计物理连接数，不建设备行，也不改设备状态；关机设备的状态仍按 F1 变为 `OFFLINE`。

4. ADB 为 `unauthorized` 的设备（控制面置 `ERROR`，派发按 `device_error` 拒绝）不放行，且以后也不加入：
   平台无法用 adb 让它关机或重启，新旧刷机方式都不可行。
   凡能用命令或编程手段满足「已关机」前提的设备（`device` 态先 `adb reboot -p`；`offline` 等已关机且 lsusb 可识别的设备）
   都可以进入 vbus 刷机计划，见 D3 第 11 条。

5. 已关机、lsusb 可识别的设备在槽位口上呈现 `0e8d:2046`（Owner 2026-11-07 现场 lsusb：MLD-LX3 关机 18 台全为
   `0e8d:2046 MediaTek Inc. MLD-LX3`，`adb devices` 为空）。D3 第 11 条据此放行 2046。
   开机但没开 ADB、同样呈现 2046 的设备在 USB 层无法与关机态区分，这类设备会在 BROM 捕获超时后失败并断电隔离（D3 第 8 条）。
   其它机型的关机态 PID 若不同，以新脚本版本补放行集合。

已裁（续）：

6. D2 第 9 条的残余面：Agent 用户可对任一已登记 serial 直接切电，wrapper 不校验主机锁、作业或租约。
   **已裁（Owner 2026-11-07）：甲**，第一期接受，记为残余风险。备选：
   - 甲：第一期接受，写入残余风险。同一 Agent 用户现在已能经 `usb-authorized` 隐藏任一 MTK 口、经 adb 重启任一设备，
     风险等级相同；第二期槽位入库时再评估作业绑定。
   - 乙：wrapper 校验调用时刻持有主机刷机锁（`/tmp/stp-flash-firmware.lock` 的 flock 持有者为调用方进程树）。
     只证明「有刷机在进行」，不证明是本 serial 的作业。
   - 丙：控制面签发一次性 token（作业 id + serial + 有效期），wrapper 校验。需要新的控制面接口与密钥管理，超出第一期。

已裁（2026-11-10）：

7. 转 Accepted：阶段 A（15.81，#3892 comment 6737590366）与阶段 B（15.94，PlanRun 1245，#3892 comment 6759014489）
   真机验收通过。阶段 B 实证了两条准入路径（派发时在线由脚本在锁内关机、派发前已关机直接放行 `device_offline`）、
   D4 第 6 条的 barrier 订正（A 进入 `WAITING_BARRIER` 后 3 秒 B 被认领）与 D5 第 3 条的检查顺序（刷机后才做残留检查）。
   15.94 的映射文件与 wrapper 作为第一期 vbus 主机长期保留（D6 第 3 条）；其余主机下发映射文件（§6 U2c）按需另行安排。
