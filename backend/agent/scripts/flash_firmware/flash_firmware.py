"""Flash firmware via SP Flash Tool (MTK platform).

v1.4.10（2026-12-07 / V552AB MOD V777 canary PlanRun 2083 / Job 212908 实证）：
  **verdict 判序修正**——工具抢口窗口会打印良性行（如 `open VID device failed!`，
  随后正常捕获 BROM 并完成全部烧写），而旧判序把裸 `FAIL`/`ERROR` 子串与专用状态码
  （`S_DA_HANDSHAKE_FAILED` 等）同权、且优先于 pass token，导致 exit 0 +
  `All command exec done!` + 100% 写入的成功刷机被误判失败，重试环再整机烧写一遍
  （真烧 2 次），job 终态仍 FAILED、设备带归还欠账（PlanRun 2058 的 `2555` 与
  2083 的 `2588` 均为该形态：设备实际已刷到目标版本）。
  新判序：① 专用 `S_*` 状态码命中任意位置 → 失败（保持 #4367 前的「fail 压 pass」
  契约与 11-13 的 SLA 瞬态判据不变）；② pass token 命中 → 成功；③ 无 pass token 时
  裸 `FAIL`/`ERROR` 仍按失败信号（11-13 类「烧写中断」形态不受影响——其输出没有
  pass token）；④ 两者皆无 → `no pass token found`。不改参数面、不改命令行为。

v1.4.8（2026-12-01）：`trigger_mode=adb_reboot` 刷后顺序与 `vbus_cycle` 对齐——
  重枚举 → boot 稳定 → 跳过 OOBE（配方同 `_vbus_skip_oobe` / oobe_skip 1.1.x）→
  版本核验。OOBE 未收敛则失败且不做版本核验；`oobe_timeout_seconds` 缺省 60。
  Plan 后续 `oobe_skip` 步骤仍可保留（标志已为 1 时幂等）。`vbus_cycle` 路径不变。

v1.4.7（2026-12-01 / #4206 B12 U6 / ADR-0065，因上游 #4267 B13-U4 已先合入 1.4.6 而顺延）：
  - 接入 UDS `critical_section_guard` 握手（`capabilities.json` 声明
    `critical_section_guard` + `min_critical_section_seconds=300` +
    `default_max_critical_section_seconds=3600`，**不**把 `atomic_commit` 写入
    `requires_agent_capabilities`，D5.6）；
  - 当 `STP_CRITICAL_SECTION_REQUIRED=1` 时，在持主机锁之后、邻口门控（`authorized=0`）
    与首次 `adb reboot` / VBUS 切电 / `flashtool` 写入之前阻塞 `enter`；被拒或
    通道异常零硬件写操作 fail-closed；烧写与必要校验完成后 best-effort 发 UDS `exit`
    （UDS `OSError` 仅打 warning、不抛异常、不跳过 `_settle_lock()`）。无 `REQUIRED=1`
    时按旧兼容路径继续。

v1.4.6（2026-11-30 / #4212 B13-U4 / ADR-0066 D4.5 / ADR-0063 D3.11 增补）：
  - 在 `trigger_mode=vbus_cycle` 取锁后、首次 `usb-power off` 之前，增加本机
    `usb_net` 残留切电前复核（不影响正常在线 ADB `0e8d:201c` 路径）：
    ① 调用 `stp-agent-priv usbnet-status` 核验目标槽位物理口与设备序列号在宿主
       网桥无残留绑定；② 若设备为 ADB `device` 态且 `sys.usb.state` 仍含
       `rndis`/`ncm`，在 `adb reboot -p` 之前先 `svc usb setFunctions` 切回纯
       `adb` 并回读确认，失败则立即止损不切电。

v1.4.4（2026-11-23 / #4086 U4 / ADR-0064 D4）：接入 Agent L1 `ensure_firmware`
（profile=`mtk`）。四段次序：① 零设备访问启动自检 `FIRMWARE_CACHE_API_VERSION==1`；
② 保留固件目标解析、V5/V6、`skip_if_current`、取锁前遗留门控恢复（不改 ADR-0063
D1–D7）；③ 主机锁外完成缓存并持 `LOCK_SH`；④ 再取 `/tmp/stp-flash-firmware.lock`
进入下载/烧录。工具命令行指向本地缓存；`metrics.firmware_cache` 记录命中摘要。
能力声明 `requires_agent_capabilities: ["firmware_cache_v1"]`。


v1.4.3（#3892，15.93 LX3 金丝雀 PlanRun 1265 / Job 206967）：
  - 根因：`_tty_usb_port` 用「路径段含 `:`」判断 USB 接口边界。真实 x86 sysfs 路径在
    USB 端口之前有 `pci0000:00` / `0000:00:14.0` 两个含冒号的 PCI 段，循环在第一个就
    break，tty 永远解析不出口。1.4.1 的实时核对与 1.4.2 的采样历史因此都为空，工具回显
    到达后按「cannot be resolved」止损（现场：tty 在 `1-13.2.2:1.0`，15:13:56 仍在）。
  - 只把 `<端口>:<配置>.<接口>` 形态的段当作接口边界，PCI 段直接跳过；解析规则与
    `symbolic_link` 尾段一致。新增 `test_flash_firmware_v143.py` 覆盖带 PCI 前缀的真实路径。

v1.4.2（#3892，15.93 LX3 金丝雀 PlanRun 1255 / Job 206578）：
  - 根因：V5 工具的 stdout 接 PIPE 时块缓冲，`com portName is: /dev/ttyACM0` 到达时
    `/sys/class/tty/ttyACM0` 已经消失，1.4.1 按「解析不出口」止损，固件未写入。
  - V5 vbus（带槽位口）经 coreutils `stdbuf -oL -eL` 启动工具，回显按行到达
    （现场实测：回显 6.22s 到达，节点 8.89s 才消失）。找不到 `stdbuf` 时在取锁、
    切电之前失败。
  - 每次尝试起一个约 0.1s 间隔的采样线程，记录上电之后见过的 ttyACM 节点 → sysfs 口。
    回显的口取实时解析与历史的并集：恰好一个口才用；没有 = 无法解析；多于一个 =
    有歧义，两者都止损。每行仍只查一次实时 sysfs；1.4.1 的失败闭合语义不变。
  - 复核 #3924 第 1 轮：每行先查实时再取历史快照；wrapper 上电返回之后才开窗；每轮一个
    上下文，上一轮遗留 reader 的回调不再写状态；工具退出后先停采样、冻结记录，再按本轮
    回显重算（只计回显到达前开始的采样），采样线程没停下即判不可信；信号结算同样先停采样。
  - 复核 #3924 第 2 轮：reader 线程在 join 宽限后仍存活（可能有回显没核对完）即判不可信；
    reset 放回调用 wrapper 之前，调用期间的采样保留（通电可能早于返回）；`stop()` 不取
    记录锁（信号自锁）、只等待一次；采样线程起不来按启动失败处理，结算照常完成。
  - 复核 #3924 第 3 轮退回规划者，按 ADR-0063 v1.3 D3 第 4 条补写的判据实现：输出完整消费
    （替换解码；两个 reader 都读到 EOF、无读取异常、无核对回调异常，否则不可信）；停止采样
    只置布尔量，不碰任何同步原语（信号处理器可能打断持有 Event 内部锁的主线程）。
  - 复核 #3924 第 4 轮：vbus 下每一处绑定标记都严格解析并逐一核对（标记数 ≠ 严格回显数、
    带端口字样的行里有替换字符，均止损）；结算按步骤记完成，信号中途重入时接着做完。
  - 复核 #3924 第 5–8 轮的回显判据（V5 只认 `com portName is`；行内 `/dev/ttyACM` 白名单
    `/dev/ttyACM<数字>` 后只能是行尾、空白或 `)`；标记计数与严格解析同为不区分大小写；V5
    出现 symbolic_link 即止损；节点名归一为 `ttyACM<数字>`，同一行同一节点只解析一次）。同期提出的在途特权操作与门控恢复机制按 Owner 2026-11-11
    裁定拆出另做，本版恢复行为与第 4 轮（结算按步骤、停采样不取锁）一致。
  - V6、非 vbus 的 V5 命令行与 1.4.1 逐字一致。

v1.4.1（#3892 推广，15.93 试点）：
  - 机型族路由表补 `MLD_NX3` / `MLD-NX3` → `MLD`（535 平台第二个机型，与 NX2 同族、
    同 V6 代际；代际仍以版本目录 manifest 为准）；
  - vbus_cycle 也允许 V5（552 机型只能用 flashtool）：V5 同样带 `-p <槽位口>`，
    回显 `com portName is: /dev/ttyACMn` 经 `/sys/class/tty` 解析成 sysfs 口后逐行核对，
    门控只压制可刷态口（与 V6 相同）。依据 2026-11-10 15.93 实测（#3892 comment
    6764214206）：V5 `-p` 在 Linux 上按 sysfs 口名过滤（P1/P3 不绑错口），绑定目标口后
    完整刷机成功（P2）；2026-08 的「打开层不动作」与当时的 ttyACM 权限问题一并消失。
  - 非 vbus 路径（`adb_reboot`）V5 命令行与 1.4.0 逐字一致，不带 `-p`，也不核对 V5 回显。
  - 复核 #3917 第 1 轮：V5 vbus 回显的 tty 解析不出口时立即止损；工具退出前从未回显
    目标口时判失败（`port-unverified`，不重试，断电隔离）；vbus 门控口径强制 brom，
    参数、环境变量和未知取值都不能改成 full。
  - 复核 #3917 第 2 轮：每行回显只解析一次 tty（`_check_bound_echo`），sysfs 在查询之间
    变化时，判错口与记已验证不会用到不同结果。

v1.4.0（#3892 / ADR-0063 D3）：新增 `trigger_mode`，缺省 `adb_reboot` 与 1.3.20 逐项
一致（结果 metrics 多一个 `trigger_mode` 键）。`vbus_cycle` 给**关机、没有 ADB** 的
设备用：经可控 USB Hub 单口切 VBUS，让设备上电最初几秒的 BROM 窗口落进工具扫描。
  - 取锁前三道闸，任一不过直接失败且不做任何切电动作：本机映射
    `/etc/stp-agent/usb-power-slots.json` 里有本 serial 的槽位；wrapper
    `capabilities` 含 `usb-power`；设备已关机——槽位口上没有除可刷态与关机态
    （`0e8d:2046`，Owner 现场 lsusb）之外的 USB 枚举
    （开机态断电再上电不经过 BROM，工具抓不到刷机口；开机但没开 ADB 的设备只能
    在 USB 层识别）。锁内切电前再复核一次。
  - 前置关机：adb `device` 态的设备，取锁前先核对它确实在映射槽位口上；取锁后、
    第一次切电前 `adb reboot -p`，等它从 adb 消失且槽位口回到可刷态或关机态
    （`vbus_poweroff_timeout_seconds`）。只有 unauthorized（adb 关机与重启都做
    不到）直接拒绝，offline 等其它状态进切电流程（Owner 2026-11-07 裁定）。
  - 每次断电都核对 wrapper 回显的实际槽位：与脚本读到的不一致（映射在两次读之间
    被改写）即停手，不再做任何切电。
  - 机型：关机读不到 `ro.product.model`，无 `firmware_dir` 时必须由步骤参数
    `model` 声明；路由其余判据不变，刷后回读核对，声明错判失败。
  - 锁内每次尝试：断电 → 等 `vbus_off_settle_seconds` → 起工具 → 就绪回调里上电
    （不发 adb reboot）。门控与 V6 `-p` 目标口取自槽位 `<hub_location>.<port>`，
    不按 serial 反查。上电后 `vbus_brom_timeout_seconds` 内没捕获到 BROM → 杀工具、
    下一次尝试重新切电；绑错口仍立即终止不重试。
  - 刷后锁内：开机到 ADB（boot_completed=1）→ boot 稳定 → 跳过 OOBE（与
    oobe_skip 同配方，脚本内实现）→（`verify_version=true` 时）版本核验，
    各阶段独立硬超时。`verify_version` 缺省 true；显式 false 时不得因关闭核验
    拒绝 vbus（ADR-0063 D3；#4339）。`verify_version=true` 且 route 无目标版本时
    仍在取锁前拒绝。
  - 上电后任一失败、异常或 SIGTERM/SIGINT/SIGHUP，都在交出锁前对本槽位断电
    隔离；只有全链成功才保持供电。结果带 `vbus` 段（槽位、切电记录、阶段耗时、
    是否隔离）。

⚠ v1.3.20（#3688 / run 921 事故）：**V6 刷机必须先确定"操作的是哪个物理 USB 口"**。
三处收紧，全部只在 `tool_generation=v6` 且 Linux 上默认生效，**V5 分支零变化**：
  1. 目标身份 fail-closed：按 serial 反查 sysfs 端口查不到、且 adb 状态不是
     `device`、且该口当前也不处于可刷态 → 直接判失败，**不得**起工具"等 USB"。
     （1.3.19 在这种情况下只往 `pre_reboot.skip_reason` 记一句话就照常起工具。）
  2. V6 命令行带 `-p <sysfs 端口>`，把工具钉在目标口（实测：给 `-p 1-99` 时现场
     有 2 个可捕获 preloader 口也绑不到任何设备；不给时回显空线索并全盘扫描）。
  3. 逐行核工具回显的 `symbolic_link` 绑定口：≠ 目标口 → 立刻 SIGTERM/SIGKILL
     整棵工具树并终止尝试环（不再重试）。这道闸不依赖 `-p` 是否生效——工具自己
     说绑到哪，就以它为准。
  4. V6 的门控口径改为「只压制工具真会去绑的态」(`_BROM_GATE_PIDS`)，**不再**
     压制邻机的 `0e8d:201c`（正常 adb 态）。压制它非但挡不住工具，反而把邻机
     推进 preloader，当场制造出一个可被绑定的错目标——这就是 run 921 的根因。
事故链（run 921 / job 185452，plan 80，目标设备 id 939）：目标派发时 adb 已
不可用（`pre_state=no-device`）→ 工具照起 → 初始门控把 10 个 201c 邻机口压到
`authorized=0` → 其中 1-8（设备 943）重枚举逃逸成 `0e8d:2000` → 工具绑 1-8 并
下发 DA，失败于 `enter 1st DA mode ... checksum mismatched` → 943 与 939 双双
滞留 preloader，需现场长按电源/重插才恢复。**合入不等于生效**：必须走完
「发包 → /scripts/scan → script-presence 预热」链才算落到主机。

v1.3.19（MLD_NX2 / 535 项目）：支持 SP Flash Tool **V6** 代际——
`SPFlashToolV6 -c firmware-upgrade -f download_agent/flash.xml -b auto`。
V5 与 V6 的差别不是「多一个参数」，而是**下载入口物**不同：
  - V5 `flash_tool -d <DA.bin> -s <scatter.txt>`：DA 与 scatter 由命令行给；
  - V6 `SPFlashToolV6 -f <flash.xml>`：`download_agent/flash.xml` 内部自带
    `<dagent>` 与 `<scatter>`（按 flash.xml 所在目录相对解析；实测
    `DA_BR.bin` + `../MT6835_Android_scatter.xml`），命令行不再给 DA/scatter。
代际由**固件版本目录的 manifest.json** 决定（`tool_generation`，缺省 v5）——
刷机代际是固件包的属性而不是计划的属性，与 ADR-0029 v2「执行差异归脚本路由」
一致；调用方不需要按机型传参。指纹路由 / host 锁 / 门控 / 重试 / 版本核验 /
boot 稳定两代共用；**V5 分支的参数拼接与判据逐字不变**（在用 552 刷机计划零
行为变化）。
代际取值是闭集：`tool_generation` 非 v5/v6 → fail-fast，不猜、不回落 v5。
证据（2026-10-12，本机 flashtool 1.2444.00.100 包内两代二进制各跑 `-h`）：
  - `SPFlashToolV6 -h`：`-f, --flash_xml`（无 config.xml 时必填）、
    `-c, --operation` 支持 `firmware-upgrade`、`-b, --reboot`；
  - V5 `flash_tool -h`：`-s, --scatter` / `-d, --da_agent` / `-c, --operation`，
    `-b, --reboot` **同为布尔**——现行 `-b auto` 里的 `auto` 是工具忽略的位置
    参数（552 生产形态一直如此）。本版不改 V5 拼接，V6 沿用同形以对齐现场已
    验证的手工命令；把 `boot_mode` 改名为真实语义属行为中性重构，另单处理；
  - 现场成功日志以 `All command exec done!` 收场（`_PASS_TOKENS` 已覆盖），
    进度行 `N% of [part [i/n]] data has been sent` 命中既有百分比解析。

v1.3.17（#2353）：ttyACM 写入路径判据改按**规则形态 × 本进程组集合**——
`_udev_has_mtk_0666_rule()`（只认 0666 文本）换成 `_udev_rule_form()`
（`0660+dialout` / `0666` / 无）。此前在已升 0660 的宿主上会误报
"no udev MODE=0666 rule"（只影响 WARNING 级），且若把"规则在位"当可写，
"0660 + 进程不在 dialout"这一**写不了**的状态会被放行；现该状态明确判否
并给出「补组 + 重启 agent」指引。

v1.3.16（#2133 / ADR-0037 D5）：门控回落面收敛为 wrapper 窄面——authorized
直写失败后改调 `stp-agent-priv usb-authorized --port <p> --value <v>`
（不再有 `sudo -n sh -c` 任意命令面；port 正则 + idVendor=0e8d 校验在
wrapper 内强制）。能力探针带子命令本体（#2011 教训）；wrapper 缺失/旧版本
时门控降级为 no-priv-face 并如实记录（非致命，单设备 host 无感）。

v1.3.15（#1591）：门控口持久化 + 启动孤儿恢复——abort/SIGKILL 若打断
``_settle_lock`` 的 authorized=1 恢复，邻机口会永久滞留隐藏态；下次进入
刷机前先读 ``/tmp/stp-flash-firmware.gated.json`` 补恢复。

v1.3.14（#1591）：fingerprint 前 _wait_model_ready（model 轮询，默认 90s）——
刷机后 adb 已连但系统未起时不再直接判失败；失败后 _attempt_device_recovery
（adb reboot）——避免停在 BROM/USB 死态。

v1.3.13（#811）：超时逃生不再假定 SIGTERM 已杀进程——SIGTERM→宽限→SIGKILL
兜底，并在进入下一次尝试前用 poll() 确认 flash_tool 已死；仍存活则 fail-closed
（避免与未死实例并发抢刷同一 BROM/DA）。

v1.3.12（#816）：host lock 打开改 os.open(O_NOFOLLOW)——低权限用户预置
symlink 时明确拒绝，不再静默跟随截断 agent 可写文件（对齐 flash_preflight
v1.0.1 用法）。

Environment:
    STP_NFS_ROOT         (prepended to relative firmware_dir; firmware 根默认
                          取 {STP_NFS_ROOT}/firmware)
    STP_STEP_PARAMS      (required JSON)
    STP_FLASH_TOOL_DIR   (optional override for flash_tool location)
    STP_FLASH_TOOL_V6_DIR(optional; 引擎按 requires_tools 注入的 V6 包根)
    STP_JOB_ID           (used to tag metrics)
    STP_DEVICE_SERIAL    (fingerprint 路由与刷前/刷后版本比对用)
    STP_ADB_PATH         (default adb)

STP_STEP_PARAMS schema:
    firmware_dir            : str  (显式固件目录；缺省走指纹路由，见下)
    da_file                 : str  (显式 DA 文件；可由 manifest.json 提供)
    scatter_file            : str  (显式 scatter 文件；可由 manifest.json 提供)
    tool_generation         : str  (optional; 缺省取 manifest.json 的 tool_generation，
                          两处都没有则 "v5"。"v5"=flash_tool -d/-s，
                          "v6"=SPFlashToolV6 -f；其余取值 fail-fast)
    flash_xml_file          : str  (optional; V6 下载入口 download_agent/flash.xml，
                          相对 firmware_dir；可由 manifest.json 提供)
    command                 : str  (optional, default firmware-upgrade)
    boot_mode               : str  (optional, default auto)
    timeout_seconds         : int  (optional, default 1200)
    flash_tool_dir          : str  (optional; overrides STP_FLASH_TOOL_DIR)
    flash_tool_v6_dir       : str  (optional; overrides STP_FLASH_TOOL_V6_DIR)
    reboot_to_flash         : bool (optional, default true; adb reboot before flash_tool)
    reboot_target           : str  (optional, default "normal"; "normal" 发不带 target 的
                          adb reboot——完整上电流经 BROM 窗口，工具才能抓中；
                          "bootloader"/"fastboot" 为显式选项，热重启直达专用
                          模式会跳过 BROM（v1.3.2 真机实证）)
    pre_reboot_wait_seconds : int  (optional, default 5; v1.3.3 起语义为工具
                          进入 USB 扫描后、发 adb reboot 前的提前量)
    firmware_root           : str  (optional; env STP_FLASH_FIRMWARE_ROOT；
                          默认 {STP_NFS_ROOT}/firmware)
    version                 : str  (optional; env STP_FLASH_FIRMWARE_VERSION；
                          缺省读 {root}/{family}/latest.json)
    family                  : str  (optional; 显式指定机型族，缺省按指纹路由)
    skip_if_current         : bool (optional, default true; env STP_FLASH_SKIP_IF_CURRENT；
                          刷前 getprop 比对，已是目标版本则 skipped 收场)
    allow_nfs_direct_fallback : bool (optional, default false; L1 缓存空间不足时直读 NFS)
    allow_permit_bypass     : bool (optional, default false; 仅许可不可达超限时降级)
    verify_version          : bool (optional, default true; env STP_FLASH_VERIFY_VERSION；
                          刷后回读版本核验，不一致判失败；adb_reboot / vbus 均在
                          跳过 OOBE 之后才核验。缺省 true；显式 false 时 vbus 不
                          拒绝，成功收在写包+开机+OOBE（#4339）)
    verify_wait_seconds     : int  (optional, default 300; 刷后等设备回到 adb 的上限)
    oobe_timeout_seconds    : int  (optional, default 60, 1..3600; 仅 adb_reboot：
                          刷后锁内跳过 OOBE 的硬上限；vbus 用 vbus_oobe_timeout_seconds)
    boot_stabilize_seconds  : int  (optional, default 20; 刷后 boot_completed=1 且
                          MTK USB 拓扑稳定的持续窗口——首刷二次重启窗口在锁内
                          消化；拓扑只取 MTK 口（见 _usb_topology_fingerprint）)
    boot_stabilize_max_wait : int  (optional, default 120; boot 稳定等待上限,超时按
                          「设备确认卡死」语义放行,不判失败)
    gate_other_mtk          : bool (optional, default true; env STP_FLASH_GATE_OTHER_MTK；
                          隐藏同 host 其它处于刷机态的 MTK 口（authorized=0），刷完恢复。
                          只动非目标口；普通态(pid=2046)手机不受影响)
    max_attempts            : int  (optional, default 2, 1..4; env STP_FLASH_MAX_ATTEMPTS；
                          整链路尝试次数：每次 = 重启 + 启动 flash_tool + 等结果)
    retry_backoff_seconds   : int  (optional, default 10; env STP_FLASH_RETRY_BACKOFF；
                          相邻两次尝试之间的间隔)
    strict_env_check        : bool (optional, default false; env STP_FLASH_STRICT_ENV_CHECK；
                          true 时把 ttyACM 写入路径不明确从 WARNING 升级为失败)
    require_port_binding    : bool (optional; env STP_FLASH_REQUIRE_PORT_BINDING。
                          默认：v6 且 Linux = true，v5/非 Linux = false。true 时
                          目标口必须在 sysfs 里查得到（否则 fail-closed），且
                          V6 命令行带 `-p <口>`，并逐行校验工具回显的绑定口)
    require_adb_ready       : bool (optional; env STP_FLASH_REQUIRE_ADB_READY。
                          默认同 require_port_binding。true 时 adb 状态非 `device`
                          的目标，只有其口当前已处于可刷态才放行——不得让工具
                          对着一台不可控的手机盲等)
    gate_pid_scope          : str  (optional; "brom"=只压制可刷态口（v6 默认），
                          "full"=沿用历史全量集合（v5 默认，含 201c）；
                          env STP_FLASH_GATE_PID_SCOPE)
    trigger_mode            : str  (optional, default "adb_reboot"; v1.4.0。
                          "vbus_cycle" = 关机设备经 usb-power 切电触发 BROM，
                          要求 require_port_binding=true（V6 + Linux）；
                          其余取值 fail-fast)
    model                   : str  (optional; 仅 vbus_cycle 且无 firmware_dir 时
                          必填：声明机型，代替 adb 读 ro.product.model)
    vbus_off_settle_seconds : int  (optional, default 12, 10..30; 断电后等待)
    vbus_poweroff_timeout_seconds : int (optional, default 60; adb 在线设备前置
                          `adb reboot -p` 后等它关机的上限)
    vbus_brom_timeout_seconds   : int (optional, default 120; 上电后 BROM 捕获上限)
    vbus_boot_timeout_seconds   : int (optional, default 300; 刷后开机到 ADB 上限)
    vbus_oobe_timeout_seconds   : int (optional, default 60; 跳过 OOBE 上限)
    vbus_verify_timeout_seconds : int (optional, default 60; 版本核验上限)
                          （以上 vbus_* 越界直接拒绝，不夹逼；只在 vbus_cycle 生效）
    flash_port              : str  (optional; env STP_FLASH_PORT。运维显式指定
                          sysfs 目标口（如 `1-8` / `1-5.2.3`），用于设备已卡在
                          BROM/preloader、sysfs 读不到 serial 的救砖路径。
                          **不得**用作常规入口：常规刷机按 serial 反查，指定错
                          口会把固件刷进另一台手机)

v1.3.6 相对 v1.3.5（per-model 版本映射）：
  - 族级指针 latest.json 支持机型级版本：{"versions": {"MLD_LX2": "...",
    "MLD_LX3": "..."}}，按 getprop model 取版本；旧 {"version": "..."} 单键
    兼容回落。机型键匹配支持下划线/连字符互转（双拼写现场教训）。
  - 背景：同族多机型多固件并存时（LX2 V62 / LX3 V71），单键指针只能指
    一个版本——换版本需切指针+错峰派发（2026-08-28 LX2 批量验证的补丁
    形态）。本版使 LX2/LX3 可并行路由，无需新 Plan/切指针。
  - 本机型无 versions 键 → fail-fast，错误信息指引补键。

v1.3.11 相对 v1.3.10（取消/超时后门控口不再滞留 authorized=0，#1025）：
  - 门控恢复此前只挂在 _settle_lock（正常完成 / 异常 / 失败三处）。Agent
    取消与超时是向进程组发 SIGTERM→SIGKILL，脚本没有任何信号处理器 ——
    进程直接死在结算之外，被门控的邻机 MTK 口永久滞留 authorized=0
    （authorized 只对当前 USB 实例生效，重枚举也不会自己回来）→ 邻机在人工
    干预前一直不可用。
  - 新增 SIGTERM/SIGINT/SIGHUP 处理器：先 _settle_lock()（恢复门控 + 释放
    host lock），再把该信号还原为默认动作并 self-signal —— 进程仍以
    WIFSIGNALED 收场，退出码命名空间不变（ADR-0033 §D2：信号死亡语义不改）。
  - 处理器只在 gating / host lock 就位后注册；注册窗口内被 SIGTERM 命中时
    flock 由内核在进程死亡时自动释放，无额外泄漏风险。

v1.3.10 相对 v1.3.9（boot 稳定指纹收窄——非 MTK USB 抖动不再重置窗口）：
  - v1.3.7 的 boot 稳定等待用整棵 USB 树做拓扑指纹——hub 重枚举、串口
    适配器、邻机非 MTK 设备插拔都会重置稳定窗口。多机 host 串行首刷时
    守卫退化成每台耗满 boot_stabilize_max_wait 才按超时放行（.68 串行
    14 台约多 21min）。
  - 收窄：指纹只取 MTK 口（vid=0e8d，复用 _list_mtk_ports）——判据与
    风险面同构，下一任持锁者的 flash_tool 只可能撞上 MTK 可捕获态。
  - _wait_boot_stable：首轮即记基线（不空烧 poll 周期）；空指纹不误判。
  - PROGRESS `done` 戳挪到 boot-stabilize **之后**——此前设备还可能再
    重启一次，按 stage 解析终态的下游会误判。

v1.3.9 相对 v1.3.8（门控保持收窄——201c 风暴干扰目标捕获）：
  - v1.3.8 的周期 regate 隐藏所有刷机态口（含 201c 正常态设备），每 10s
    toggle 14 个口制造 udev 风暴——run 261 实证：工具 120s 扫描被事件
    淹没，S_TIMEOUT(1042) 连目标 3 秒 BROM 窗口都抓不到（attempt 1
    连接后设备已离开、attempt 2 彻底错过）。
  - 收窄：保持阶段只压制 BROM/preloader 态口（0003/2000/2001/3000）——
    幽灵（serial 空 pid 2000）持续被压制，201c 不再周期 toggle。工具的
    BROM 扫描目标只有 2000，201c 本就不干扰捕获。
  - _gate_other_mtk 新增 hold_pids 参数（覆盖被隐藏的 pid 集合；初始
    门控仍用全量 _FLASH_STAGE_PIDS）。

v1.3.8 相对 v1.3.7（门控保持——BROM 幽灵重枚举逃逸，2026-08-30 实证）：
  - **一次性门控可被重枚举逃逸**。.68 存在常驻 BROM 幽灵设备（1-7.4.4，
    serial 空 pid 2000）：authorized=0 只对当前 USB 实例生效，设备周期性
    重枚举后新实例回到 auth=1——工具扫描/下载期间抓到幽灵，3.3G 固件写进
    它（BROM 态不变），目标设备空等 → verify mismatch。dmesg 佐证：
    run 260 目标 BROM 窗口仅 3s（正常重启流程快速经过），幽灵 2000 常驻
    （我手动禁用 10 分钟后它随 run 260 门控重枚举回归）。
  - 修复：**门控保持**——工具运行期间周期重写非目标刷机态口
    authorized=0：on_running（adb reboot 前）一次 + on_percent 每 10s
    节流一次，直到下载完成。重试轮既有 regate 保留。
  - metrics.gating 新增 `regate_count`（压制轮次,诊断用）。

v1.3.7 相对 v1.3.6（锁内 boot 稳定等待，2026-08-30 run 258 实证）：
  - **verify 通过 ≠ 设备完成首次开机**。run 258（.68 串行 14 台）11 台
    「Download Succeeded 但目标设备未变」：verify 只等 adb 回归 + 版本一致，
    而 HONOR 首刷后 boot 完成后会再重启一次（初始化），重启窗口期以
    BROM/preloader 可捕获态暴露（新 USB 实例 authorized=1,门控失效），
    下一任持锁者的工具扫描撞上它,把新固件刷进上一台。v1.3.4 持锁穿过
    verify 只覆盖 verify 期间；本版在 verify 通过后**继续持锁**等
    boot_completed=1 且 MTK USB 拓扑指纹稳定 boot_stabilize_seconds（设备
    不再重启）才释放锁。失败/卡死路径保持 v1.3.4 兜底语义（确认卡死
    即放行——卡死设备不会重启,无窗口）。
  - 拓扑指纹只取 MTK 口（v1.3.10 收窄；v1.3.7–v1.3.9 曾扫整棵 USB 树）。
  - 新增 PROGRESS 阶段 `boot-stabilize`（打在 `done` 之前）；metrics 新增
    顶层键 `boot_stable`（boot_completed / stable_seconds_elapsed / ok / reason）。

v1.3.5 相对 v1.3.4（核验预算上调）：
  - verify_wait_seconds 默认 180 → **300**。`.87` hub 树三台次实测：刷后
    启动回归普遍超过 180s（046 在预算耗尽后自行回归、166/193 停 OOBE 需
    人工），而 `.66` 从未超过 ~105s——上调对快 host 无损、对慢 host 是
    把「刷写成功却判失败」修正为「多等一会儿拿真结论」。

v1.3.4 相对 v1.3.3（锁语义真机修正）：
  - **持锁穿过 re-enumerate 与 verify**。场景 2 实证（2026-08-26 .66 双机
    并发）：旧顺序在工具退出后立即释放锁，本机手机的看门狗重启发生在锁外，
    下一任持锁者的工具扫描窗撞上这个可捕获态，把新固件刷进了错误的手机
    （B 核验失败拦截、A 被重复刷写一遍）。改为成功路径在 verify 完成、
    自己的手机稳定后才交出锁；失败与异常路径立即结算保持原兜底语义。
  - 新增 PROGRESS 阶段 `lock-released`；metrics.gating.restore 契约不变。

v1.3.3 相对 v1.3.2（reboot 时序真机修正）：
  - **工具先启动、reboot 后发**。172.21.15.66 实证：脚本旧顺序（reboot →
    睡 5s → 才起 flash_tool）下，BROM 窗口在上电最初几秒即关闭，工具启动时
    只能通过 udev add@ 事件看到普通态(2046)枚举、两轮 S_TIMEOUT(1042)；
    同机对照「工具先扫描 → 再 reboot」秒抓 BROM 并 Download Succeeded。
    Agent Note Decision 流程图的原序（工具在前）才是正确时序，v1.2.0 遗留
    的实现顺序与之相悖且从未被真机验证。
  - 实现：_run_flash_tool_with_progress 新增 on_running 回调（Popen 与
    reader 线程就绪后、进入轮询前触发一次），adb reboot 移入该回调；
    pre_reboot_wait_seconds 语义变为「工具起扫后的提前量」（缺省 5s，
    手工成功样本为 8s）。

v1.3.2 相对 v1.3.1（reboot 语义真机修正）：
  - **默认 reboot_target 从 "bootloader" 改为 "normal"**。172.21.15.66 对照
    实验（2026-08-25）：`adb reboot bootloader` 热重启直达 HONOR
    fastboot/download 态(pid 201c)，跳过 BROM → 等待中的 flash_tool 两轮
    S_TIMEOUT(1042)；不带 target 的普通 `adb reboot` 走完整上电、流经
    BROM(2000) 窗口 → 工具秒抓并 Download Succeeded @36MB/s。该参数自
    v1.2.0 引入以来从未被真机验证，今日首验即证伪。
  - `"normal"` / `""` / 缺省 → 发不带 target 的 `adb reboot`；
    "bootloader"/"fastboot" 保留为显式选项。

v1.3.1 相对 v1.3.0（真机回归发现的路由表缺口）：
  - getprop ro.product.model 实测返回**连字符**型号（MLD-LX3，172.21.15.66
    回归实测；adb devices 的 model 字段显示下划线，两者不是同一来源），
    路由表原只有下划线键 → 默认参数无法路由、必须显式传 family。
    补齐连字符键（MLD-LX2/LX3、ELA-LX2/LX3），下划线键保留——不同批次
    固件两种拼写可能并存。manifest models 白名单与路由表无关，不受影响。

v1.3.0 相对 v1.2.0（多设备消歧 · 门控 / 重试环 / 环境预检）：
  - **环境预检**：启动 flash_tool 前一次性检查——可执行位、动态库完整性
    （ldd "not found" 扫描）、adb 可用性、ttyACM 写入路径（进程组集合覆盖
    dialout；否则看规则形态：`0666` 对任何人放行，`0660+dialout` 只对成员放行，
    v1.3.17 起后者在非成员进程下判否——两者皆无 → WARNING，
    strict_env_check 时升级为失败）。
    硬失败项在拿锁之前短路，错误信息直接给修复动作
    （15.66 实测：缺 dialout 组时症状是刷机中途 STATUS_ERR，极难定位）。
  - **门控**：以 STP_DEVICE_SERIAL 在 sysfs 反查目标口（必须在 adb reboot
    **之前**做——BROM 态手机 serial 为空），然后把其它所有处于刷机态
    （pid ∈ {0003,2000,2001,201c,2026,3000}）的 MTK 口 authorized=0；
    普通态(2046)手机不受影响、不干扰并行测试。刷完 try/finally 恢复。
    无提权窄面（wrapper 缺失/旧版本）/ 目标 serial 缺失 / 非 Linux 时跳过
    并记录原因（单设备 host 无感）。
    背景实验结论（2026-08-24/25，详见 Agent Note
    docs/notes/feature/2026-08-25-mtk-flash-fleet-automation.md）：
    SPFT Linux console 版 `-p` 打开层损坏不可用；工具对启动前已存在的设备
    失明、只附着 BROM(PID 2000)；无-p 模式下"唯一可见设备"由门控保证。
  - **重试环**：整链路按 max_attempts 循环（重启+刷写各算一次尝试），
    attempt>1 打 stage="retry" 戳并退避。SPFT 的 USB 搜索窗口只有 120s 且
    对 remove@ uevent 敏感，偶发抓取超时/下载中死亡靠重试承接；
    PlanStep 层重试粒度太粗（整步重来会重复路由/预检），故内建。
  - 兼容性：v1.2.0 的参数、输出契约（success/skipped/metrics.*）、PROGRESS
    戳语义全部保留；metrics 新增 env_precheck / gating / attempts /
    attempt_count 字段，原字段含义不变（exit_code/stdout_tail 等取最后一次尝试）。

v1.2.0 相对 v1.1.0（Honor 刷机自动化 · 方向 A）：
  - **固件指纹路由**（ADR-0029 v2「执行差异归脚本路由」先例）：firmware_dir
    缺省时按 `getprop ro.product.model` 路由到
    `{firmware_root}/{family}/{version}/`，family 由 `_MODEL_FAMILY_ROUTES`
    映射（MLD_LX2/LX3→MLD，ELA_LX2/LX3→ELA），version 取
    `STP_FLASH_FIRMWARE_VERSION` env 或 `{family}/latest.json` 指针文件。
    路由决策（decided_by/model/family/version/manifest 版本）全部写进
    metrics.route，step_trace 可审计；机型不在路由表 → fail-fast。
  - **manifest.json 固件清单**：每版本目录一份（family/version/version_prop/
    scatter_file/da_file/models），路由模式必读，显式 firmware_dir 模式存在
    则用于补缺 da/scatter 与提供比对版本。
  - **刷前版本比对**：目标版本与 `getprop {version_prop}`（默认
    ro.build.version.incremental）相同 → `skipped:true` 不刷。adb 不可达
    （设备已在 BROM 等）不阻断，记录 version_check 后照刷。
  - **刷后版本核验**：刷完等设备回 adb（get-state == device），回读版本与
    manifest 不一致 → 失败（重试可由 PlanStep.retry 承接）。verify 关闭时
    保持 v1.1.0 语义：枚举慢只记录不判败。
  - 参数解析对齐 MTBF P0 先例：`STP_STEP_PARAMS > STP_FLASH_* env > 代码默认`
    （平台 default_params 恒空、逐计划参数通道不存在，ADR-0029 D1 挂起）。

v1.1.0 相对 v1.0.1：**flash 阶段打 PROGRESS 戳**（#115 阶段 2 / #134）。
停滞判据只认 PROGRESS 戳（普通输出不算活），flash 是长耗时且时长不可预估
的步骤，必须自己打戳：
  - adb reboot 进入 flash 模式 → 一戳
  - flash_tool 运行期：解析其 stdout/stderr，识别到新阶段关键字
    （DA handshake / download / format / erase / verify 等）→ seq+1 打戳；
    识别到百分比 → 打 percent 字段戳（粒度更细）
  - 阶段内无输出 = seq 不涨 = **诚实的停滞信号**——阶段静默容忍在
    PlanStep 上配大 stall_seconds（如 600s），不靠重复打印制造"活着"的假象
  - flash_tool 退出后轮询 adb devices 等设备重新枚举（每 5s 一戳），
    最后打 done 戳

注：flash_tool 输出格式以 SP Flash Tool 为准；解析不到任何阶段关键字时，
脚本只在 reboot / done 打戳，长静默阶段依赖 PlanStep 的 stall_seconds 兜底。
"""

import json
import os
import platform
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from typing import Optional

# Keep in sync with capabilities.json min_critical_section_seconds.
_MIN_CRITICAL_SECTION_SECONDS = 300


class CriticalSectionDenied(RuntimeError):
    """Raised when a required critical-section enter fails closed."""

    def __init__(self, reason: str, *, request_id: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.request_id = request_id


def _cs_request_enter(
    *,
    min_critical_section_seconds: int,
    step_key: str = "",
    step_timeout_seconds: Optional[int] = None,
    request_id: Optional[str] = None,
    timeout_seconds: float = 45.0,
) -> Optional[str]:
    """Blocking UDS enter when REQUIRED=1; no-op otherwise (ADR-0065 D5.6).

    Enter reuses Agent ``script_client_request_enter`` (lazy import, same
    pattern as ``_load_firmware_cache_api``). No ``__file__`` / sibling module.
    """
    if os.environ.get("STP_CRITICAL_SECTION_REQUIRED") != "1":
        return None
    rid = (request_id or "").strip() or str(uuid.uuid4())
    sock_path = (os.environ.get("STP_CRITICAL_SECTION_SOCK") or "").strip()
    if not sock_path:
        raise CriticalSectionDenied("missing_sock", request_id=rid)
    try:
        from agent.critical_section import script_client_request_enter  # type: ignore
    except Exception:
        try:
            from backend.agent.critical_section import (  # type: ignore
                script_client_request_enter,
            )
        except Exception as exc:  # noqa: BLE001 - fail-closed
            raise CriticalSectionDenied(
                f"import_failed:{type(exc).__name__}", request_id=rid,
            ) from exc
    try:
        msg = script_client_request_enter(
            sock_path,
            request_id=rid,
            min_critical_section_seconds=int(min_critical_section_seconds),
            step_key=step_key or "",
            step_timeout_seconds=step_timeout_seconds,
            timeout_seconds=float(timeout_seconds),
        )
    except OSError as exc:
        raise CriticalSectionDenied(f"connect_failed:{exc}", request_id=rid) from exc
    except Exception as exc:  # noqa: BLE001
        raise CriticalSectionDenied(f"socket_error:{exc}", request_id=rid) from exc
    if not isinstance(msg, dict):
        raise CriticalSectionDenied("bad_json_type", request_id=rid)
    if msg.get("op") == "grant" and str(msg.get("request_id") or "") == rid:
        return rid
    raise CriticalSectionDenied(
        str(msg.get("reason") or msg.get("op") or "deny"), request_id=rid,
    )


def _cs_request_exit(
    request_id: Optional[str], *, timeout_seconds: float = 10.0,
) -> None:
    """Best-effort UDS ``op=exit``; never raises to invert a successful flash."""
    if not request_id or os.environ.get("STP_CRITICAL_SECTION_REQUIRED") != "1":
        return
    sock_path = (os.environ.get("STP_CRITICAL_SECTION_SOCK") or "").strip()
    if not sock_path:
        return
    conn: Optional[socket.socket] = None
    try:
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.settimeout(float(timeout_seconds))
        conn.connect(sock_path)
        conn.sendall(
            (
                json.dumps({"op": "exit", "request_id": request_id}, ensure_ascii=False)
                + "\n"
            ).encode("utf-8")
        )
        buf = b""
        while b"\n" not in buf:
            chunk = conn.recv(4096)
            if not chunk:
                break
            buf += chunk
    except OSError as exc:
        try:
            sys.stderr.write(
                f"WARNING: critical_section exit failed (request_id={request_id}): {exc}\n"
            )
            sys.stderr.flush()
        except OSError:
            pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass

_PASS_TOKENS = (
    "All command exec done",
    "All commands are executed successfully",
)
# v1.4.10：失败 token 分两级——专用状态码在任何位置命中都判失败（可压 pass token，
# 维持原「fail-token wins」契约）；裸 FAIL/ERROR 只在**无 pass token** 时算失败信号，
# 否则抢口窗口的良性重试行（`open VID device failed!`）会把整机成功的刷机误判失败。
_CRITICAL_FAIL_TOKENS = (
    "S_DA_HANDSHAKE_FAILED",
    "S_FT_DOWNLOAD_FAIL",
    "S_NOT_ENOUGH_STORAGE_SPACE",
    "S_FT_FORMAT_FAIL",
    "S_FT_GET_DEV_INFO_FAIL",
)
_BARE_FAIL_TOKENS = (
    "FAIL",
    "ERROR",
)

_LOCK_PATH = "/tmp/stp-flash-firmware.lock"
# #1591：门控隐藏口清单——SIGKILL 打断 settle 时下一任刷机启动前补恢复
_GATE_STATE_PATH = "/tmp/stp-flash-firmware.gated.json"

# ── v1.3.0 门控 / 环境预检 ───────────────────────────────────────────
#
# sysfs 基址做成参数：单测注入 tmp 树，生产用默认值。
_SYSFS_USB_BASE = "/sys/bus/usb/devices"
_MTK_VENDOR_ID = "0e8d"
# 处于这些 pid 的 MTK 设备被视为"刷机态"——门控只隐藏它们：
#   0003/2000/2001 = MTK BROM/preloader 经典态
#   201c/2026      = HONOR DA / download-mode（本机型实测）
#   3000           = 部分 DA 变体
# 普通态(2046, audio 复合接口)不隐藏——flash_tool 本来就不理会它们，
# 隐藏反而会打断同 host 其它手机的测试任务。
_FLASH_STAGE_PIDS = {"0003", "2000", "2001", "201c", "2026", "3000"}
# v1.3.9：门控保持只压制 BROM/preloader 态。201c（HONOR DA/adb 态）不在
# 工具的 BROM 扫描目标内，周期 toggle 只会制造 udev 风暴干扰目标捕获
# （run 261 实证：v1.3.8 每 10s toggle 14 个 201c 口 → 工具 120s S_TIMEOUT）。
_BROM_STAGE_PIDS = {"0003", "2000", "2001", "3000"}
# v1.3.20（#3688 run 921）：V6 的**初始**门控同样收到"只压制工具真会去绑的态"
# 这个口径。`201c` 不得再被压制——它是 MLD-LX2/LX3/NX2 的正常 adb 态（#3690），
# 压制它既挡不住工具，又会把邻机推进 preloader，当场制造出一个"合法的"错刷机
# 目标（run 921：1-8 被压制后重枚举成 0e8d:2000，工具转而绑它）。
# `2026` 仍是 download-mode，保留在可刷态集合里。V5 沿用历史集合，行为零变化。
_BROM_GATE_PIDS = _BROM_STAGE_PIDS | {"2026"}

# V6 `-p/--com_port` 在 Linux 上就是 sysfs 端口名（`1-8` / `1-10` / hub 嵌套
# `1-5.2.3`），与 symbolic_link 回显的末段同形态。
_PORT_PATH_RE = re.compile(r"^\d+-(?:\d+\.)*\d+$")
# USB 接口目录：`<端口>:<配置>.<接口>`（如 `1-13.2.4:1.0`）。不能用「含冒号」判断：
# x86 的 sysfs 路径在 USB 端口之前还有 PCI 段 `pci0000:00` / `0000:00:14.0`（v1.4.3）。
_USB_INTERFACE_RE = re.compile(r"^\d+-(?:\d+\.)*\d+:\d+\.\d+$")
_SYMBOLIC_LINK_RE = re.compile(r"symbolic_link:\s*(\S+)")
# v1.4.2（ADR-0063 v1.3 D3 第 4 条「标记与解析同源」，复核 #3924 第 6 轮）：vbus 下标记计数与
# 严格解析使用同一组标志（均不区分大小写），V5 与 V6 都如此。非 vbus 路径仍用上面的旧正则。
_SYMBOLIC_LINK_STRICT_RE = re.compile(r"symbolic_link:\s*(\S+)", re.IGNORECASE)
# v1.4.1（#3892）：V5 不回显 symbolic_link，只回显它打开的 tty 节点（15.93 P2 实测
# `com portName is: /dev/ttyACM0`）；经 `/sys/class/tty/<name>` 解析成 sysfs 口再核对。
_V5_PORTNAME_RE = re.compile(r"com portName is:\s*/dev/(ttyACM\d+)")
# v1.4.2（ADR-0063 v1.3 D3 第 4 条「回显逐次核对」，复核 #3924 第 4 轮）：vbus 下一行里的
# 每一处绑定标记都必须严格解析。节点名后面紧跟字母数字或替换字符（解码失败）不算严格匹配。
# 标记与严格解析同一大小写口径（均不区分），`portName is` 才是绑定标记——P2 日志第 120 行
# 的 `port name(/dev/ttyACM0)` 是普通信息（复核 #3924 第 5 轮）。节点名必须以空白或行尾结束。
_V5_PORTNAME_STRICT_RE = re.compile(r"com\s+portName\s+is:\s*/dev/(ttyACM\d+)(?=\s|$)",
                                    re.IGNORECASE)
_BIND_MARKER_RE = re.compile(r"portName\s+is\b|symbolic_link", re.IGNORECASE)
_BIND_HINT_RE = re.compile(r"port|tty|acm|link", re.IGNORECASE)
# v1.4.2（ADR-0063 v1.3 D3 第 4 条「tty 引用白名单」，复核 #3924 第 6 轮）：V5 行内每一处
# `/dev/ttyACM`（不区分大小写）都必须恰好是 `/dev/ttyACM<数字>`，数字之后只能是行尾、空白或 `)`。
# 形态取自 P2 日志与 PlanRun 1255 日志；其他任何字符（`;` `@` `,` `:` `-` 字母……）都按无法核对
# 止损，不再按「分隔符黑名单」截取名字。
_DEV_TTYACM_OPEN_RE = re.compile(r"/dev/ttyacm", re.IGNORECASE)
_DEV_TTYACM_REF_RE = re.compile(r"/dev/(ttyACM\d+)(?=$|\s|\))", re.IGNORECASE)
_SYS_CLASS_TTY = "/sys/class/tty"


def _tty_usb_port(tty_name: str, base: str = _SYS_CLASS_TTY) -> "str | None":
    """`ttyACM0` → 它所在的 sysfs USB 口（如 `1-13.2.4`）；解析不到返回 None。

    `/sys/class/tty/ttyACM0` 指向
    `.../pci0000:00/0000:00:14.0/usb1/1-13/1-13.2/1-13.2.4/1-13.2.4:1.0/tty/ttyACM0`，
    取 USB 接口目录之前最后一个形如端口名的路径段；PCI 段里的冒号不参与判断（v1.4.3）。
    """
    try:
        real = os.path.realpath(os.path.join(base, tty_name))
    except (OSError, ValueError):
        return None
    port = None
    for part in real.split(os.sep):
        if _USB_INTERFACE_RE.match(part):
            break
        if _PORT_PATH_RE.match(part):
            port = part
    return port


def _list_acm_ttys(base: str = _SYS_CLASS_TTY) -> "list[str]":
    """`/sys/class/tty` 下当前存在的 ttyACM 节点名；目录读不到返回空表。"""
    try:
        return [n for n in os.listdir(base) if n.startswith("ttyACM")]
    except OSError:
        return []


class _TtyPortHistory:
    """v1.4.2（#3892 PlanRun 1255）：后台按固定间隔记录 ttyACM 节点 → sysfs 口。

    V5 工具的 `com portName is: /dev/ttyACMn` 回显可能晚于节点消失才到（PIPE 下块缓冲；
    即使改行缓冲，节点也只存在几秒）。只查实时 sysfs 时，这一行会被判成「解析不出口」。
    这里记下本次尝试上电之后见过的「节点名 → 口」，每条记录带采样开始时刻，核对回显时与
    实时结果合并：合并后恰好一个口才算解析成功；一个都没有、或同名节点挂过不同的口，
    都按无法核对止损（失败闭合不变）。

    - `reset()` 在调用 wrapper 上电**之前**调用：此前本设备没有供电，采到的同名节点属于别的
      设备。采样跨过 reset 时用代次丢弃。wrapper 调用期间的采样全部保留：通电可能早于
      wrapper 返回，目标口的记录不能丢（复核 #3924 第 2 轮第 3 项）；调用期间若有邻口用了
      同名节点，工具此时已在扫描，该节点确实可能被打开，按歧义止损（失败闭合，见 ADR-0063
      D3 第 4 条 v1.3）。
    - `stop()` 之后记录冻结（`_closed`），仍未退出的采样线程写不进来；返回线程是否已停止，
      调用方据此失败闭合。`stop()` 不取记录锁（信号处理可能打断持锁的主线程，复核 #3924
      第 2 轮第 4 项），重复调用直接返回首次结果，不再等待。
    """

    def __init__(self, base: str = _SYS_CLASS_TTY, interval: float = 0.1) -> None:
        self._base = base
        self._interval = interval
        self._seen: "dict[str, list[tuple[float, str]]]" = {}
        self._gen = 0
        self._closed = False
        self._stopped: "bool | None" = None
        self._lock = threading.Lock()
        # 停止用普通布尔量：信号处理器里的 stop() 不能碰任何同步原语（含 Event 内部锁），
        # 被打断的主线程可能正持有它（复核 #3924 第 3 轮第 4 项）。_tick 只由采样线程等待，
        # 没有任何人 set，主线程从不触碰。
        self._halt = False
        self._tick = threading.Event()
        self._thread: "threading.Thread | None" = None

    def sample(self) -> None:
        with self._lock:
            if self._closed:
                return
            gen = self._gen
        started = time.monotonic()
        found = []
        for name in _list_acm_ttys(self._base):
            port = _tty_usb_port(name, self._base)
            if port:
                found.append((name, port))
        with self._lock:
            if gen != self._gen or self._closed:
                return
            for name, port in found:
                self._seen.setdefault(name, []).append((started, port))

    def reset(self) -> None:
        with self._lock:
            self._gen += 1
            self._seen = {}

    def ports(self, name: str, until: "float | None" = None) -> "frozenset[str]":
        """该节点名记录过的口；`until` 给出时只取采样开始时刻不晚于它的记录。"""
        with self._lock:
            return frozenset(port for t, port in self._seen.get(name, ())
                             if until is None or t <= until)

    def snapshot(self) -> "dict[str, list[str]]":
        with self._lock:
            return {k: sorted({p for _, p in v}) for k, v in sorted(self._seen.items())}

    def start(self) -> None:
        def _loop() -> None:
            while not self._halt:
                try:
                    self.sample()
                except Exception:
                    pass
                self._tick.wait(self._interval)

        thread = threading.Thread(target=_loop, name="tty-port-history", daemon=True)
        thread.start()  # 抛出时 _thread 保持 None，stop() 不会 join 未启动的线程
        self._thread = thread

    def stop(self, timeout: float = 2.0) -> bool:
        """停止采样并冻结记录；返回采样线程是否已退出。可重复调用，只等待一次。"""
        if self._stopped is not None:
            return self._stopped
        self._halt = True  # 不调用 Event.set()：见 __init__
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        # 不取 self._lock：信号处理器可能在主线程持锁时运行，取锁即自锁。
        # 赋值之后采样线程不再写入；join 已返回的线程，其最后一次写入早于这里。
        self._closed = True
        self._stopped = thread is None or not thread.is_alive()
        return self._stopped


def _final_v5_binding_reason(echoes: list, history: "_TtyPortHistory",
                             sampler_stopped: bool, target_port: str,
                             serial: str, readers: "dict | None" = None) -> "str | None":
    """工具退出、采样线程停止之后，对 V5 vbus 绑定做最终判定；不可信则返回理由。

    复核 #3924 第 1 项：逐行核对时的历史快照可能漏掉正在写入的采样，且回调可能来自
    上一轮遗留的 reader。最终判定只用本轮记下的回显，并在记录冻结之后重算：每条回显的
    「实时结果 ∪ 回显到达前开始的采样」必须恰好等于目标口。
    """
    readers = readers or {}
    if readers.get("stuck") or readers.get("eof") is False or readers.get("errors"):
        # ADR-0063 v1.3 D3 第 4 条「输出完整消费」：reader 未在宽限内结束、没读到 EOF、
        # 读取或核对抛过异常，都说明可能有回显没有完成核对（复核 #3924 第 2、3 轮第 1 项）。
        return (f"tool output was not fully checked before the verdict (stuck="
                f"{bool(readers.get('stuck'))}, eof={readers.get('eof')}, errors="
                f"{readers.get('errors') or []}; target port {target_port!r}, "
                f"serial={serial}); result not trusted")
    if not sampler_stopped:
        return (f"tty sampler did not stop before settling (target port {target_port!r}, "
                f"serial={serial}); binding evidence incomplete, result not trusted")
    if not echoes:
        return (f"V5 tool exited without a verifiable bound-port echo for target "
                f"port {target_port!r} (serial={serial}); result not trusted")
    for name, echo_at, live in echoes:
        ports = set(history.ports(name, until=echo_at))
        if live is not None:
            ports.add(live)
        if ports != {target_port}:
            return (f"V5 echo /dev/{name} resolves to {sorted(ports)} once all samples up to "
                    f"the echo are counted, not exactly target port {target_port!r} "
                    f"(serial={serial}); result not trusted")
    return None


def _line_buffered_argv(argv: list, stdbuf: str) -> list:
    """v1.4.2：用 coreutils `stdbuf` 让 V5 工具的 stdout/stderr 按行刷出。

    PIPE 下 V5 工具块缓冲，`com portName` 回显在节点消失之后才到（PlanRun 1255：
    节点 6.22s 出现、8.89s 消失，块缓冲时回显晚于消失）。`stdbuf -oL` 实测回显在 6.22s 到达。
    """
    return [stdbuf, "-oL", "-eL", *argv]


class FlashToolAborted(RuntimeError):
    """脚本判定工具正在操作非目标设备，主动杀进程后上抛（#3688）。

    与普通刷机失败分开记账：这是**止损成功**，不得进入下一次尝试——重试等于
    再去抢一次别人的手机。
    """

    def __init__(self, reason: str, kind: str = "port-mismatch") -> None:
        super().__init__(reason)
        self.reason = reason
        # v1.4.0（#3892）：vbus_cycle 的 BROM 捕获超时也走「杀树上抛」，但它
        # 可以重试（再切一次电）；port-mismatch 仍然立即终止尝试环。
        self.kind = kind


def _parse_bound_port(line: str, *, v5_echo: bool = False) -> "str | None":
    """从工具回显取「工具实际绑到的物理 USB 口」；取不到返回 None。

    `v5_echo=True` 时才认 V5 的 `com portName is: /dev/ttyACMn`（只有 vbus 分支
    传入，复核 #3917 B3：非 vbus 的 V5 不继承这条回显规则）。

    实测形态（Linux，run 921 与本机探针一致）::

        scan device succeed, symbolic_link: COM:///dev/ttyACM1@/dev/ttyACM1@1-8

    末段才是端口。Windows 形态（`COM://\\?\\usb#vid_...`）不匹配端口正则 → None，
    因此不会在 Windows 侧产生跨形态误判。
    """
    m = _SYMBOLIC_LINK_RE.search(line)
    if not m:
        v5 = _V5_PORTNAME_RE.search(line) if v5_echo else None
        return _tty_usb_port(v5.group(1)) if v5 else None
    tail = m.group(1).rstrip(".").split("@")[-1]
    return tail if _PORT_PATH_RE.match(tail) else None


def _port_mismatch_reason(line: str, target_port: str, serial: str,
                          *, v5_echo: bool = False) -> "str | None":
    """工具这一行输出是否声明"我绑到了非目标口"。是 → 返回止损理由。

    只认工具自己的绑定回显（V6 `symbolic_link`；`v5_echo` 时加上 V5 `com portName`）：
    `-p` 是否真生效、拓扑口名与 sysfs 是否一致，都不能靠假设。取不到端口形态
    （Windows 形态、别的行）一律 None。

    v1.4.1（复核 #3917 B1）：`v5_echo` 时，V5 回显了 tty 节点却解析不出 sysfs 口
    （节点已消失、链接形态异常），按「无法核对」止损——不能把它当成普通日志放过。
    """
    return _check_bound_echo(line, target_port, serial, v5_echo=v5_echo)[1]


def _check_bound_echo(line: str, target_port: str, serial: str,
                      *, v5_echo: bool = False,
                      tty_history: "_TtyPortHistory | None" = None,
                      observed: "list | None" = None,
                      ) -> "tuple[str | None, str | None]":
    """一行工具输出 → (绑定口, 止损理由)。每行只查一次 sysfs。

    复核 #3917 第 2 轮 B1-R2：同一行若分几次解析 tty，sysfs 在两次查询之间变化时，
    「判错口」与「记已验证」会用到不同结果，首次查到的错口可能被后一次覆盖。
    这里只解析一次，可解析、错口、已验证三项判断都用同一个结果。

    v1.4.2：`tty_history` 给出时，实时结果与本次尝试见过的「节点 → 口」合并成一个
    候选集合：恰好一个口才用它；空集合 = 无法解析；多于一个口 = 有歧义，都止损。
    先查实时、后取历史快照（复核 #3924 第 1 项）：实时查询期间写入的采样也计入候选。
    `observed` 给出时追加 `(节点名, 实时结果)`，供工具退出后的最终判定重算。
    """
    if v5_echo:
        return _check_vbus_bind_line(line, target_port, serial, tty_history, observed)
    bound = _parse_bound_port(line)
    if bound is not None and target_port and bound != target_port:
        return bound, (
            f"tool bound USB port {bound!r} != target port {target_port!r} "
            f"(serial={serial}): 已终止工具，未继续下发")
    return bound, None


def _check_vbus_bind_line(line: str, target_port: str, serial: str,
                          tty_history: "_TtyPortHistory | None",
                          observed: "list | None") -> "tuple[str | None, str | None]":
    """vbus 下的一行输出（ADR-0063 v1.3 D3 第 4 条「回显逐次核对」）。返回 (绑定口, 止损理由)。

    - 带端口 / tty 字样的行里出现解码替换字符：无法核对，止损；
    - 绑定标记（`portName is`、`symbolic_link`）的个数必须等于严格解析出的回显个数；
    - V5（`tty_history` 给出时）：行内每一处 `/dev/ttyACM` 都必须恰好是 `/dev/ttyACM<数字>`，
      其后只能是行尾、空白或 `)`（白名单，复核 #3924 第 6 轮）；每个名字查一次实时 sysfs 再取
      历史快照，合并后恰好一个口且等于目标口；
    - 每一处都核对：任一处解析不出、有歧义或不等于目标口都止损。
    绑定口只在本行有严格绑定回显时返回；其余引用只核对、不计为已验证回显。
    """
    def _stop(why: str) -> str:
        return (f"{why} (target port {target_port!r}, serial={serial}): "
                "已终止工具，未继续下发")

    if "\ufffd" in line and _BIND_HINT_RE.search(line):
        return None, _stop(f"undecodable bytes in a port/tty line {line.strip()[:120]!r}: "
                           "无法核对绑定口")
    markers = len(_BIND_MARKER_RE.findall(line))
    links = _SYMBOLIC_LINK_STRICT_RE.findall(line)
    echo_names = _V5_PORTNAME_STRICT_RE.findall(line)
    if len(links) + len(echo_names) != markers:
        return None, _stop(f"unparseable bind echo {line.strip()[:120]!r}: 无法核对绑定口")
    if tty_history is not None and links:
        # V5 不回显 symbolic_link（复核 #3924 第 7 轮）：出现即按无法核对止损，不看链接内容。
        return None, _stop(f"V6 symbolic_link echo in V5 output {line.strip()[:120]!r}: "
                           "无法核对绑定口")
    ports: list = []
    for link in links:
        tail = link.rstrip(".").split("@")[-1]
        if not _PORT_PATH_RE.match(tail):
            return None, _stop(f"unparseable symbolic_link {link!r}: 无法核对绑定口")
        ports.append(tail)
    # V5：行内所有 ttyACM 引用（含绑定回显本身）逐一核对。V6 不按 tty 核对（只认 symbolic_link）。
    # 节点名归一为内核写法 `ttyACM<数字>`（复核 #3924 第 9 轮：`/DEV/TTYACM0` 原样查询会查不到）；
    # 同一行里同一节点只查一次实时、取一次历史（单次解析），回显按标记所在位置逐个计数。
    def _canon(name: str) -> str:
        return "ttyACM" + name[len("ttyACM"):]

    echo_names = [_canon(n) for n in echo_names]
    if tty_history is not None:
        refs = []
        for opened in _DEV_TTYACM_OPEN_RE.finditer(line):
            ref = _DEV_TTYACM_REF_RE.match(line, opened.start())
            if ref is None:
                frag = line[opened.start():opened.start() + 40].strip()
                return None, _stop(f"unparseable tty reference {frag!r}: 无法核对绑定口")
            refs.append(_canon(ref.group(1)))
    else:
        refs = list(echo_names)
    resolved: dict = {}
    for name in dict.fromkeys(refs):
        live = _tty_usb_port(name)
        candidates = set(tty_history.ports(name)) if tty_history is not None else set()
        if live is not None:
            candidates.add(live)
        if not candidates:
            return None, _stop(f"tool opened /dev/{name} but its USB port cannot be resolved: "
                               "无法核对绑定口")
        if len(candidates) > 1:
            return None, _stop(f"tool opened /dev/{name} but that node was seen on several USB "
                               f"ports {sorted(candidates)} during this attempt: 绑定口有歧义")
        resolved[name] = live
        ports.extend(candidates)
    if observed is not None:
        for name in echo_names:
            observed.append((name, resolved[name]))
    for port in ports:
        if target_port and port != target_port:
            return port, _stop(f"tool bound USB port {port!r} != target port {target_port!r}")
    if not links and not echo_names:
        return None, None
    return (ports[0] if ports else None), None


def _resolve_target_identity(
    *, serial: str, adb_path: str, explicit_port: str,
    require_binding: bool, require_adb_ready: bool,
    base: str = _SYSFS_USB_BASE,
) -> "tuple[str | None, dict]":
    """确定"这次刷机操作的是哪个物理 USB 口"，判不出即返回 error（fail-closed）。

    为什么必须有（#3688 run 921）：不带 `-p` 的 V6 扫的是**所有** MTK 口，抓到
    第一个 preloader 就下 DA。目标机 adb 不可用时，1.3.19 只在 `pre_reboot`
    记一条 skip_reason 就照样起工具，于是把 3.5G 固件的 DA 发进了邻机。

    判据（`report["error"]` 非空 = 不得起工具）：
      - require_binding：端口必须查得到（按 serial 反查 sysfs，或运维显式
        `flash_port`——后者是设备已卡在 BROM/preloader、sysfs 读不到 serial
        时的救砖通道）；查不到 → 拒绝。
      - require_adb_ready：adb 状态非 `device` 时，只有该口**当前**就处于可刷态
        （pid ∈ `_BROM_GATE_PIDS`）才放行——即"已经在 preloader 里等刷"；
        否则视为设备不可控 → 拒绝，不得让工具盲等。
    """
    report: dict = {
        "checked": True,
        "require_port_binding": require_binding,
        "require_adb_ready": require_adb_ready,
        "explicit_port": explicit_port or None,
    }
    adb_state = _adb_device_state(serial, adb_path)
    ports = _list_mtk_ports(base)
    port_by_serial = _port_for_serial(serial, base)
    port = port_by_serial or (explicit_port or None)
    info = ports.get(port) if port else None
    report.update({
        "adb_state": adb_state,
        "port_by_serial": port_by_serial,
        "port": port,
        "port_source": ("serial" if port_by_serial
                        else ("explicit_param" if port else None)),
        "port_pid": (info or {}).get("pid"),
        "port_authorized": (info or {}).get("authorized"),
    })

    errors: list[str] = []
    if require_binding and not port:
        errors.append(
            f"无法确定目标 USB 口：sysfs 里按 serial={serial or '(空)'} 查不到设备，"
            "且未显式给 flash_port；拒绝让工具去绑任意一个进入 preloader 的口")
    if require_adb_ready and adb_state != "device":
        catchable = bool(info) and info.get("pid") in _BROM_GATE_PIDS
        report["port_catchable"] = catchable
        if not catchable:
            errors.append(
                f"目标不可控：adb 状态={adb_state}，端口 {port or '(未定)'} 当前 "
                f"pid={report.get('port_pid') or '(不可读)'} 不在可刷态 "
                f"{sorted(_BROM_GATE_PIDS)}；拒绝起刷")
    if errors:
        report["error"] = "；".join(errors)
    return port, report

_PRIV_WRAPPER = "/usr/local/sbin/stp-agent-priv"
_priv_wrapper_cache: "list[bool | None]" = [None]


def _is_linux() -> bool:
    return platform.system() == "Linux"


def _sysfs_read(path: str) -> "str | None":
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip()
    except (OSError, ValueError):
        return None


def _list_mtk_ports(base: str = _SYSFS_USB_BASE) -> "dict[str, dict]":
    """枚举 base 下所有 MTK USB 设备（跳过 :1.x 接口目录与根 hub）。

    返回 {port_name: {"pid": str, "authorized": str}}；读不到的属性留空串。
    """
    ports: dict[str, dict] = {}
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return ports
    for name in names:
        # 只跳过接口目录(含 ':')与根 hub(usbN，无 '-')。带点的名字
        # (如 1-5.2.3)是 hub 树下的合法设备实例，必须参与门控 —— .87 的
        # RTS5411 拓扑里目标与干扰源几乎全挂在 hub 后面。
        if ":" in name or "-" not in name:
            continue
        dev_dir = os.path.join(base, name)
        if _sysfs_read(os.path.join(dev_dir, "idVendor")) != _MTK_VENDOR_ID:
            continue
        ports[name] = {
            "pid": (_sysfs_read(os.path.join(dev_dir, "idProduct")) or "").lower(),
            "authorized": _sysfs_read(os.path.join(dev_dir, "authorized")) or "",
        }
    return ports


def _port_for_serial(serial: str, base: str = _SYSFS_USB_BASE) -> "str | None":
    """按序列号反查 sysfs 端口名。必须在 adb reboot **之前**调用：
    BROM/preloader 态手机 serial 为空，刷机中途查不到。"""
    if not serial:
        return None
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return None
    for name in names:
        if ":" in name or not "-" in name:
            continue
        value = _sysfs_read(os.path.join(base, name, "serial"))
        if value == serial:
            return name
    return None


def _priv_wrapper_usable() -> bool:
    """stp-agent-priv 是否具备 usb-authorized 窄面（ADR-0037 D5 / #2133）。

    探针带子命令本身（#2011 教训：纯 `--help` 探针抓不到「探针过、真调用挂」）；
    旧 wrapper / 无 wrapper / 无免密 sudo → False，门控降级并记录原因。
    """
    if _priv_wrapper_cache[0] is None:
        try:
            proc = subprocess.run(
                ["sudo", "-n", _PRIV_WRAPPER, "usb-authorized", "--help"],
                capture_output=True, timeout=10,
            )
            _priv_wrapper_cache[0] = proc.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            _priv_wrapper_cache[0] = False
    return _priv_wrapper_cache[0]


def _set_authorized(port: str, value: str, base: str = _SYSFS_USB_BASE) -> "tuple[bool, str]":
    """写 authorized；直写（root/0666）失败回落 wrapper 窄面。返回 (ok, how)。

    v1.3.16（#2133）：回落面从 `sudo -n sh -c` 收敛为
    `stp-agent-priv usb-authorized --port <p> --value <v>`（port 正则 +
    idVendor 校验在 wrapper 内强制）；不再存在任意命令面。
    """
    path = os.path.join(base, port, "authorized")
    try:
        with open(path, "w") as handle:
            handle.write(value)
        return True, "direct"
    except (OSError, ValueError):
        pass
    if not _priv_wrapper_usable():
        return False, "no-priv-face"
    try:
        proc = subprocess.run(
            ["sudo", "-n", _PRIV_WRAPPER, "usb-authorized",
             "--port", port, "--value", value],
            capture_output=True, timeout=10,
        )
        return proc.returncode == 0, "wrapper"
    except (OSError, subprocess.TimeoutExpired):
        return False, "wrapper-failed"


def _gate_other_mtk(target_port: "str | None", base: str = _SYSFS_USB_BASE,
                    hold_pids: "set[str] | None" = None) -> dict:
    """隐藏除 target_port 外所有刷机态 MTK 口。返回报告（永不 raise）。

    hold_pids: 覆盖被隐藏的 pid 集合。v1.3.9 门控保持传 _BROM_STAGE_PIDS
    （只压制 BROM/preloader 幽灵）；初始门控用全量 _FLASH_STAGE_PIDS。
    """
    report: dict = {"hidden": [], "errors": {}, "skipped_reason": None,
                    "target_port": target_port}
    if not _is_linux():
        report["skipped_reason"] = "non-linux host"
        return report
    if not target_port:
        report["skipped_reason"] = (
            "target port unknown (serial not found in sysfs or STP_DEVICE_SERIAL "
            "empty); gating skipped to avoid hiding the target itself")
        return report

    stage_pids = set(hold_pids) if hold_pids else _FLASH_STAGE_PIDS
    ports = _list_mtk_ports(base)
    others = {
        name: info for name, info in ports.items()
        if name != target_port and info["pid"] in stage_pids
    }
    if not others:
        report["skipped_reason"] = "no other flash-stage MTK devices visible"
        return report

    # 直写能成（root 跑 agent）就不必探测 sudo；探测留给首次失败后。
    for name in sorted(others):
        ok, how = _set_authorized(name, "0", base)
        if ok:
            report["hidden"].append(name)
        else:
            report["errors"][name] = f"authorize-0 failed via {how}"
    if not report["hidden"]:
        report["skipped_reason"] = (
            "cannot write authorized (need root/dialout+udev or stp-agent-priv usb-authorized)"
        )
    return report


def _restore_gated(gated: "dict | None", base: str = _SYSFS_USB_BASE) -> dict:
    """把门控隐藏过的口全部恢复 authorized=1。永不 raise。"""
    restored: list = []
    errors: dict = {}
    if not gated:
        return {"restored": [], "errors": {}}
    for name in gated.get("hidden", []):
        ok, how = _set_authorized(name, "1", base)
        if ok:
            restored.append(name)
        else:
            errors[name] = f"authorize-1 failed via {how}"
    return {"restored": restored, "errors": errors}


def _persist_gated_ports(
    hidden: list, path: str = _GATE_STATE_PATH,
) -> None:
    """#1591：把当前隐藏口落到磁盘，供 SIGKILL 后孤儿恢复。"""
    try:
        payload = json.dumps(
            {"hidden": list(hidden), "pid": os.getpid()},
            ensure_ascii=False,
        )
        tmp = f"{path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.replace(tmp, path)
    except OSError:
        pass


def _clear_gated_state(path: str = _GATE_STATE_PATH) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _restore_orphaned_gates(
    base: str = _SYSFS_USB_BASE, path: str = _GATE_STATE_PATH,
) -> dict:
    """#1591：启动时恢复上次未 settle 的门控口（abort→SIGKILL 常见）。"""
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError, TypeError):
        return {"restored": [], "errors": {}, "skipped_reason": "no orphan state"}
    hidden = data.get("hidden") if isinstance(data, dict) else None
    if not isinstance(hidden, list) or not hidden:
        _clear_gated_state(path)
        return {"restored": [], "errors": {}, "skipped_reason": "empty orphan state"}
    report = _restore_gated({"hidden": [str(x) for x in hidden]}, base)
    _clear_gated_state(path)
    report["orphan_cleared"] = True
    return report


def _user_in_dialout() -> bool:
    """当前进程的有效 gid 集合是否覆盖 dialout（ttyACM 默认组）。"""
    try:
        import grp
        entry = grp.getgrnam("dialout")
        return entry.gr_gid in os.getgroups()
    except (KeyError, OSError, ValueError):
        return False


def _udev_rule_form(rules_dir: str = "/etc/udev/rules.d") -> "str | None":
    """rules_dir 里 ttyACM(0e8d) 规则的形态：`"0660"` / `"0666"` / `None`（#2353）。

    两种形态**放行面不同**：`0666` 对任何本地用户放行；`0660 + GROUP="dialout"` 只对
    dialout 成员放行。故"规则在位"不能当作"当前进程可写"的证据（v1.3.16 只认 0666 文本，
    对 0660 返回 False → 命中 dialout 成员的主机会被误报"无规则"；反过来若拿"在位"当可写，
    非成员主机就会被漏报）。rules_dir 可注入（单测），与 sysfs base 同一约定。
    """
    try:
        files = sorted(
            os.path.join(rules_dir, n) for n in os.listdir(rules_dir)
            if n.endswith(".rules")
        )
    except OSError:
        return None
    for path in files:
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                content = handle.read()
        except OSError:
            continue
        for line in content.splitlines():
            low = line.lower().replace(" ", "")
            if 'idvendor}=="0e8d"' not in low and 'kernel=="ttyacm' not in low:
                continue
            if "0660" in low and "dialout" in low:
                return "0660"
            if "0666" in low:
                return "0666"
    return None


def _ttyacm_writable_now() -> "bool | None":
    """/dev/ttyACM* 存在时任一可写 → True；存在但全不可写 → False；
    一个都没有（手机都在正常态）→ None（无法判断，不算失败）。"""
    try:
        nodes = [n for n in os.listdir("/dev") if n.startswith("ttyACM")]
    except OSError:
        return None
    if not nodes:
        return None
    return any(os.access(f"/dev/{n}", os.W_OK) for n in nodes)


def _ldd_missing_libs(exe_path: str, env: dict) -> "list[str]":
    """ldd 扫描缺库清单；非 Linux / 无 ldd 时返回空表（无法判断≠缺失）。"""
    if not _is_linux():
        return []
    try:
        proc = subprocess.run(
            ["ldd", exe_path], capture_output=True, text=True, timeout=30,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    missing = set()
    for line in (proc.stdout or "").splitlines():
        if "not found" in line:
            missing.add(line.strip().split()[0])
    return sorted(missing)


def _precheck_environment(
    flash_tool_exe: str, adb_path: str, need_adb: bool, strict: bool,
) -> "tuple[bool, dict]":
    """环境预检。返回 (hard_ok, report)；WARNING 只记录，strict 时升级。

    - 可执行位缺失 / 缺动态库 → 硬失败（工具必然起不来）
    - adb 缺失且本流程需要 adb → 硬失败
    - ttyACM 写入路径不明 → WARNING（87 上 crw-rw-rw- 也能跑），strict 升级
    """
    items: list[dict] = []

    exe_ok = os.access(flash_tool_exe, os.X_OK)
    items.append({
        "check": "flash-tool-executable",
        "ok": exe_ok,
        "detail": "" if exe_ok else (
            f"not executable: {flash_tool_exe}; fix: chmod +x"),
    })

    env = _build_subprocess_env(os.path.dirname(flash_tool_exe))
    missing = _ldd_missing_libs(flash_tool_exe, env)
    items.append({
        "check": "shared-libs",
        "ok": not missing,
        "detail": "" if not missing else (
            "missing: " + ", ".join(missing)),
    })

    adb_found = bool(adb_path) and (
        os.path.isabs(adb_path) and os.access(adb_path, os.X_OK)
        or _shutil_which(adb_path) is not None
    )
    adb_item = {
        "check": "adb-present",
        "ok": adb_found,
        "detail": "" if adb_found else f"adb not found on PATH: {adb_path}",
        "needed": need_adb,
    }
    items.append(adb_item)

    writable = _ttyacm_writable_now()
    if writable is True:
        tty_detail, tty_ok = "", True
    elif writable is False:
        tty_detail = "/dev/ttyACM* present but not writable by current user"
        tty_ok = False
    elif _user_in_dialout():
        tty_detail, tty_ok = "user in dialout group", True
    else:
        # #2353：节点还没出现（BROM 前）时按**规则形态 × 本进程组集合**判可写性。
        form = _udev_rule_form()
        if form == "0666":
            tty_detail, tty_ok = "udev 0666 rule installed", True
        elif form == "0660":
            tty_detail = (
                "0660+dialout rule present but current process is NOT in dialout "
                "— 0660 grants write only to the group; BROM handshake may fail "
                "with EACCES; fix: usermod -aG dialout <user> then restart the agent")
            tty_ok = False
        else:
            tty_detail = (
                "no /dev/ttyACM* yet to probe; user NOT in dialout and no udev "
                "0e8d rule — BROM handshake may fail with EACCES; fix: "
                "usermod -aG dialout <user> (provisioning) or install udev rule")
            tty_ok = False
    items.append({"check": "ttyacm-write-path", "ok": tty_ok,
                  "detail": tty_detail, "probed_live": writable is not None})

    # 可执行位/动态库必然致命；adb 缺失仅在流程需要 adb 时致命；
    # ttyACM 写入路径不明默认只记 WARNING（87 实测 0666 也能跑），
    # strict_env_check 把全部 WARNING 升级为硬失败。
    non_fatal = {"adb-present", "ttyacm-write-path"}
    failed = [it for it in items if not it["ok"]]
    hard_fail = [
        it for it in failed
        if it["check"] not in non_fatal
        or (it["check"] == "adb-present" and it.get("needed"))
        or strict
    ]
    warnings = [it["check"] for it in failed if it not in hard_fail]
    return not hard_fail, {"items": items, "warnings": warnings}


def _shutil_which(cmd: str) -> "str | None":
    import shutil
    return shutil.which(cmd)


# ── v1.2.0 固件指纹路由 ─────────────────────────────────────────────
#
# getprop ro.product.model → 机型族（= firmware/ 下的一级目录）。
# 新机型接入 = 往这张表加一行 + NFS 放固件目录；表是权威源，
# 未列机型 fail-fast 而不是猜。ELA 先留路由项，固件包到位即可用。
_MODEL_FAMILY_ROUTES = {
    "MLD_LX2": "MLD",
    "MLD_LX3": "MLD",
    # v1.3.19（535 / MLD_NX2）：同族不同代际——NX2 固件包的 manifest 写
    # tool_generation=v6，LX2/LX3 的包没有该键即 v5。族目录仍是 MLD，
    # 版本靠 latest.json 的 per-model 映射分流（v1.3.6 能力）。
    "MLD_NX2": "MLD",
    "MLD-NX2": "MLD",
    # v1.4.1（#3892 推广）：535 平台第二个机型。vbus 刷机的机型取自步骤参数 `model`
    # （设备关机读不到 getprop），未列机型 fail-fast。
    "MLD_NX3": "MLD",
    "MLD-NX3": "MLD",
    "ELA_LX2": "ELA",
    "ELA_LX3": "ELA",
    # 真机实测（2026-08-25 .66 回归）：getprop 返回连字符拼写；
    # adb devices 的 model 字段是下划线，两处来源不同。两套键都收。
    "MLD-LX2": "MLD",
    "MLD-LX3": "MLD",
    "ELA-LX2": "ELA",
    "ELA-LX3": "ELA",
}

# 每版本固件目录里的清单文件；latest.json 是族级版本指针
# （CIFS 上 symlink 不可靠，用指针文件）。
_MANIFEST_NAME = "manifest.json"
_LATEST_POINTER_NAME = "latest.json"
_DEFAULT_VERSION_PROP = "ro.build.version.incremental"

# ── PROGRESS 打戳（#115 阶段 2 / #134）──────────────────────────────
#
# 停滞判据只认 PROGRESS 戳（普通输出不算活）。flash 是长耗时且时长不可预估
# 的步骤，阶段推进时打戳；阶段内无输出 = seq 不涨 = 诚实的停滞信号 ——
# 阶段静默容忍在 PlanStep 上配大 stall_seconds（如 600s），不靠重复打印制造
# "活着"的假象。
#
# 阶段来源：解析 flash_tool 的 stdout/stderr（SP Flash Tool 输出），
# 识别到新阶段关键字 → seq+1 打戳；识别到百分比 → 附加 percent 字段打戳
# （粒度更细）。识别不到任何阶段输出时，只在 reboot 完成与设备重新枚举
# 时打戳。
_PHASE_TOKENS = (
    "S_DA_HANDSHAKE",
    "DOWNLOAD",
    "FORMAT",
    "ERASE",
    "VERIFY",
    "RECOVERY",
    "PRELOADER",
    "BOOTING",
    # v1.3.19：V6 控制台输出的阶段词（实测日志「scan device START」
    # 「connect brom successed」「enter 1st DA mode successed」
    # 「CMD:FLASH-UPDATE command execute successed」）。V5 输出命中时同样
    # 只是多打一个阶段戳，语义仍是「进入该阶段」。
    "SCAN DEVICE",
    "CONNECT BROM",
    "DA MODE",
    "FLASH-UPDATE",
)
_PROGRESS_PREFIX = "PROGRESS "


def _progress_stamp(seq: int, **fields) -> str:
    payload = {"seq": seq, "step": "flash", **fields}
    return _PROGRESS_PREFIX + json.dumps(payload, ensure_ascii=False)


def _emit_progress(seq: "list[int]", **fields) -> None:
    seq[0] += 1
    sys.stderr.write(_progress_stamp(seq[0], **fields) + "\n")
    sys.stderr.flush()


def _run_flash_tool_with_progress(
    cmd: list,
    cwd: str,
    env: dict,
    timeout: int,
    on_stage: "callable",
    on_percent: "callable",
    on_running: "callable | None" = None,
    abort_check: "callable | None" = None,
    poll_check: "callable | None" = None,
    readers_status: "dict | None" = None,
) -> "tuple[str, int]":
    """Popen + 双 reader 线程跑 flash_tool，逐行喂给阶段/进度解析。

    readers_status（v1.4.2，ADR-0063 v1.3 D3 第 4 条「输出完整消费」）：给出时，输出按
    ``errors="replace"`` 解码（非法字节不中断读取），返回或上抛之前写入：
    ``stuck``——join 宽限后仍有 reader 存活；``eof``——两个 reader 都读到 EOF 正常结束；
    ``errors``——读取异常与 abort_check 异常的记录。stuck、非 eof 或有 errors 时，说明有输出
    没有完成核对，调用方不得据此判成功。缺省 None，此前各调用方行为（含解码方式）不变。

    不能用 subprocess.run(capture_output)：flash_tool 可能运行几十分钟，
    期间必须持续打戳让停滞判据满意；readline 阻塞问题用 reader 线程解决
    （与引擎 _pump_process 同构）。

    on_running：进程与 reader 线程就绪后、进入轮询前回调一次——v1.3.3 起
    调用方在此发 adb reboot（工具须先于 reboot 进入 USB 扫描，BROM 窗口
    才有观测者；顺序颠倒则窗口空过，真机实证见模块 docstring v1.3.3 节）。

    abort_check（v1.3.20 / #3688）：逐行调用，返回**非空字符串就是止损指令**——
    立即杀掉整棵工具进程树并以 FlashToolAborted 上抛。为什么必须边读边判：不带
    `-p` 的 V6 从 `scan device succeed`（绑到别人的口）到 `enter 1st DA mode` 只有
    几秒，等进程退出后再看 stdout 判失败，DA 已经发进邻机了（run 921 实况）。
    回调必须无副作用且快；判据自身异常一律按「不中止」处理——解析缺陷不得放大
    成刷机中断。

    poll_check（v1.4.0 / #3892）：轮询环每秒调用一次，返回 ``(kind, reason)``
    就杀树并以 ``FlashToolAborted(reason, kind)`` 上抛。用途是「工具一行都不
    打时也要能判 BROM 捕获超时」——abort_check 只在有输出时才被调用。缺省
    None，此前各版本的调用方行为不变。
    """
    popen_kwargs: dict = {"errors": "replace"} if readers_status is not None else {}
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        **popen_kwargs,
    )
    if on_running is not None:
        try:
            on_running()
        except Exception:
            pass
    collected: list[str] = []
    seen_phases: set[str] = set()
    aborted: "dict[str, str]" = {}

    def _stop_tree() -> None:
        # 止损停机：SIGTERM 整树 → 3s 宽限 → SIGKILL。不复用 #811 超时路径的
        # 「未死则拒绝下一尝试」判据：那条上抛语义属于超时，混用会让排查者把
        # 「绑错口被杀」读成「工具卡死」。
        if "_killed" in aborted:
            return
        aborted["_killed"] = "1"
        try:
            os.killpg(os.getpgid(proc.pid), 15)
        except ProcessLookupError:
            return
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), 9)
            except ProcessLookupError:
                return
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass

    reader_eof: list = []
    reader_errors: list = []

    def _reader(stream) -> None:
        try:
            for line in stream:
                collected.append(line)
                if abort_check is not None and "reason" not in aborted:
                    try:
                        reason = abort_check(line)
                    except Exception as exc:
                        # 不中止（解析缺陷不放大成刷机中断），但这一行没有完成核对。
                        reader_errors.append(f"abort_check: {type(exc).__name__}: {exc}")
                        reason = None
                    if reason:
                        aborted["reason"] = str(reason)
                        _stop_tree()
                        break
                upper = line.upper()
                matched = False
                for tok in _PHASE_TOKENS:
                    if tok in upper and tok not in seen_phases:
                        seen_phases.add(tok)
                        try:
                            on_stage(tok)
                        except Exception:
                            pass
                        matched = True
                        break
                if matched:
                    continue
                m = re.search(r"(\d{1,3})%", line)
                if m:
                    try:
                        on_percent(int(m.group(1)))
                    except Exception:
                        pass
            else:
                reader_eof.append(True)  # for 循环自然结束 = 读到 EOF
        except (ValueError, OSError) as exc:
            reader_errors.append(f"read: {type(exc).__name__}: {exc}")
        except BaseException as exc:
            reader_errors.append(f"read: {type(exc).__name__}: {exc}")
            raise
        finally:
            try:
                stream.close()
            except Exception:
                pass

    threads = [
        threading.Thread(target=_reader, args=(proc.stdout,), daemon=True),
        threading.Thread(target=_reader, args=(proc.stderr,), daemon=True),
    ]
    for th in threads:
        th.start()
    deadline = time.monotonic() + timeout
    try:
        while proc.poll() is None:
            if time.monotonic() >= deadline:
                try:
                    os.killpg(os.getpgid(proc.pid), 15)  # SIGTERM,杀整树
                except ProcessLookupError:
                    pass
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                # #811：SIGTERM 后必须确认进程真的死了——flash_tool 卡不可中断
                # IO（如 NFS/CIFS 读大镜像）时会忽略 SIGTERM。宽限内未退则
                # SIGKILL 兜底，再确认 poll() 非 None 才允许超时上抛（否则下
                # 一次尝试会与未死实例并发抢刷同一 BROM/DA）。
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(os.getpgid(proc.pid), 9)  # SIGKILL
                    except ProcessLookupError:
                        pass
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        pass
                if proc.poll() is None:
                    raise RuntimeError(
                        "flash_tool 未能在超时后终止（即使 SIGKILL 后仍存活）——"
                        "拒绝进入下一次尝试，避免与未死实例并发抢刷"
                    )
                raise subprocess.TimeoutExpired([str(cmd)], timeout)
            if poll_check is not None and "reason" not in aborted:
                try:
                    verdict = poll_check()
                except Exception:
                    verdict = None
                if verdict:
                    aborted["kind"], aborted["reason"] = verdict
                    _stop_tree()
                    break
            time.sleep(1)
        proc.wait(timeout=10)
    finally:
        for th in threads:
            th.join(timeout=2)
        if readers_status is not None:
            readers_status["stuck"] = any(th.is_alive() for th in threads)
            readers_status["eof"] = len(reader_eof) == len(threads)
            readers_status["errors"] = list(reader_errors)
    if "reason" in aborted:
        # 工具已被杀掉，绝不能按「正常退出」往下判 verdict：绑错口的实例可能
        # 已经收到 DA，而 stdout 里未必有 FAIL 字样。
        raise FlashToolAborted(aborted["reason"],
                               aborted.get("kind", "port-mismatch"))
    return "".join(collected), proc.returncode


def _wait_device_back(
    serial: str, adb_path: str, timeout: int, on_tick: "callable",
) -> bool:
    """flash_tool 退出后轮询 adb devices，等设备重新枚举（打戳阶段）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            proc = subprocess.run(
                [adb_path, "devices"], capture_output=True, text=True, timeout=10,
            )
            if serial and serial in (proc.stdout or ""):
                return True
        except Exception:
            pass
        try:
            on_tick()
        except Exception:
            pass
        time.sleep(5)
    return False


_DEFAULT_REL_FLASH_TOOL = (
    "..", "..", "..", "resources", "flashtool",
    "SP_Flash_Tool_Selector_exe_Linux_v1.2444.00.100",
)


# ── v1.3.19 SP Flash Tool 代际（V5 / V6）──────────────────────────────
#
# 代际是**固件包**的属性（版本目录 manifest.json 的 tool_generation）：
# V5 用 `-d <DA> -s <scatter>`，V6 用 `-f <download_agent/flash.xml>`。
# 闭集判据，未知取值 fail-fast——把 v6 静默回落成 v5 只会拼出一条工具直接
# 报错的命令行，失败点后移到刷机窗口里（真机时间不可回收）。
GENERATION_V5 = "v5"
GENERATION_V6 = "v6"
_TOOL_GENERATIONS = (GENERATION_V5, GENERATION_V6)

_V5_EXE_NAMES = ("flash_tool", "flash_tool.exe")
_V6_EXE_NAMES = ("SPFlashToolV6", "SPFlashToolV6.exe")
#: 各代际在工具根下的子目录名。工具根既可能是「代际内容平铺」（现行
#: flashtool@1.2444.00.100 的包根＝V5 内容），也可能是原厂 selector 原样解压
#: 布局 `…/SP_Flash_Tool_Selector_…/SP_Flash_Tool_V{5,6}`（资源目录、中心存储
#: 过渡目录都是这个形状）。两代并存于同一根时靠这个子目录区分。
_GENERATION_SUBDIR = {
    GENERATION_V5: "SP_Flash_Tool_V5",
    GENERATION_V6: "SP_Flash_Tool_V6",
}
#: selector 布局下 V6 相对族树的回退（与 _DEFAULT_REL_FLASH_TOOL 同根）
_DEFAULT_REL_FLASH_TOOL_V6 = _DEFAULT_REL_FLASH_TOOL + (
    _GENERATION_SUBDIR[GENERATION_V6],
)


def _step_params() -> dict:
    raw = os.environ.get("STP_STEP_PARAMS", "{}")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {}


def _output(success: bool, **kwargs) -> None:
    payload = {"success": success, "skipped": False, **kwargs}
    print(json.dumps(payload, ensure_ascii=False))


def _resolve_under(root: str, candidate: str) -> str:
    if os.path.isabs(candidate):
        return candidate
    return os.path.normpath(os.path.join(root, candidate))


def _resolve_firmware_dir(rel: str) -> str:
    if os.path.isabs(rel):
        return rel
    nfs_root = os.environ.get("STP_NFS_ROOT", "")
    if nfs_root:
        return os.path.normpath(os.path.join(nfs_root, rel))
    return rel


def _locate_flash_tool_dir(params_override) -> str:
    if params_override:
        return params_override
    env_override = os.environ.get("STP_FLASH_TOOL_DIR", "")
    if env_override:
        return env_override
    script_dir = os.path.dirname(os.path.abspath(__file__))
    return os.path.normpath(os.path.join(script_dir, *_DEFAULT_REL_FLASH_TOOL))


def _locate_flash_tool_v6_dir(params_override, v5_tool_dir: str = "") -> str:
    """V6 工具根解析：参数 > 引擎注入 env > V5 根的 selector 布局兄弟。

    `STP_FLASH_TOOL_V6_DIR` 由引擎按 capabilities 的 `requires_tools` 注入
    （ADR-0051 v1.7 D7：整包核验拉取后注入包根，fail-closed，**不回退**主机
    `.env` 同名键）。后两档是「同一份 selector 解压物里 V5/V6 并存」的既有
    磁盘布局（资源目录、中心存储过渡目录），不要求运维再放一份。

    与 `_locate_flash_tool_dir` 同语义：本函数只**选根**，是否存在由调用方
    判（错误信息直指根路径），不在这里静默换根。
    """
    if params_override:
        return str(params_override)
    env_override = os.environ.get("STP_FLASH_TOOL_V6_DIR", "")
    if env_override:
        return env_override
    script_dir = os.path.dirname(os.path.abspath(__file__))
    candidates = [os.path.normpath(os.path.join(script_dir, *_DEFAULT_REL_FLASH_TOOL_V6))]
    if v5_tool_dir:
        candidates.append(os.path.join(v5_tool_dir, _GENERATION_SUBDIR[GENERATION_V6]))
        candidates.append(os.path.join(
            os.path.dirname(v5_tool_dir.rstrip("/")),
            _GENERATION_SUBDIR[GENERATION_V6],
        ))
    for cand in candidates:
        if _pick_flash_tool_exe(cand, GENERATION_V6):
            return cand
    return candidates[0]


def _pick_flash_tool_exe(tool_dir: str, generation: str = GENERATION_V5):
    names = _V6_EXE_NAMES if generation == GENERATION_V6 else _V5_EXE_NAMES
    search_roots = [tool_dir]
    subdir = _GENERATION_SUBDIR.get(generation)
    if subdir:
        search_roots.append(os.path.join(tool_dir, subdir))
    for root in search_roots:
        for name in names:
            path = os.path.join(root, name)
            if os.path.isfile(path):
                return path
    return None


def _build_flash_argv(
    exe: str, generation: str, command: str, boot_mode: str, *,
    da_file: "str | None" = None,
    scatter_file: "str | None" = None,
    flash_xml_file: "str | None" = None,
    port: "str | None" = None,
    v5_port: "str | None" = None,
) -> list:
    """按代际拼命令行（v1.3.19）。

    V5 分支的 token 顺序与内容**与 1.3.18 逐字一致**（在用 552 刷机计划零变化）。
    两代 `-h` 实测 `-b` 都是 `--reboot` 布尔，`auto` 是被工具忽略的位置参数；
    本版沿用现场已验证的手工命令形态，不改任何一侧。

    v1.3.20（#3688）：V6 可选 `-p <sysfs 端口>`，把工具**钉在目标口**上。判据来自
    本机实测（`.85` 包内二进制 `-h` + 两次探针）：
      - `-p, --com_port` 在 Linux 上的形态就是 sysfs 端口名（help 原文
        `5-2+1-6`(BROM download) / `5-1`(preloader download)），与成功回显
        `symbolic_link: COM:///dev/ttyACM0@/dev/ttyACM0@1-9` 的末段同形态；
      - 给 `-p 1-99` 时回显 `com port clue: COM://1-99.`，且现场存在 2 个可捕获
        preloader 口时仍然绑不到任何设备（探针 A2）——说明它真按端口过滤，不是
        收下参数却照旧全盘扫描；
      - 不给 `-p` 时回显 `com port clue: COM://.`（空线索）→ 全盘扫描；run 921
        就是这样抓到了被自家门控推进 preloader 的邻机。
    V5 一侧不得带 `-p`：`flash_tool` 的端口参数形态不同，552 零变化是红线。

    v1.4.1（#3892）：只有 vbus_cycle 才给 V5 传 `v5_port`，形态同 V6（sysfs 口名，15.93 P0
    `-h` 原文与 P2 实测）。`port` 对 V5 仍然忽略，非 vbus 路径的 V5 命令行逐字不变。
    """
    if generation == GENERATION_V6:
        if not flash_xml_file:
            raise ValueError("flash_xml_file is required for tool_generation v6")
        argv = [exe, "-c", command, "-f", flash_xml_file, "-b", boot_mode]
        if port:
            argv += ["-p", port]
        return argv
    if not da_file or not scatter_file:
        raise ValueError("da_file and scatter_file are required for tool_generation v5")
    argv = [exe, "-c", command, "-d", da_file, "-s", scatter_file, "-b", boot_mode]
    if v5_port:
        argv += ["-p", v5_port]
    return argv


def _output_caught_brom(output: str) -> bool:
    """工具是否真的接管到 BROM/preloader（两代措辞各自匹配）。"""
    if "BROM connected" in output:
        return True
    return "connect brom successed" in output.lower()


def _scan_output_for_verdict(stdout: str, stderr: str):
    """按两级失败 token 判刷机结果（v1.4.10 判序，见族树头部）。

    返回 (ok, evidence)：专用 `S_*` 状态码 → 失败（优先于 pass token）；
    pass token → 成功；无 pass 时裸 FAIL/ERROR → 失败；都没有 → no pass token found。
    """
    combined = "\n".join(s for s in (stdout, stderr) if s)
    upper = combined.upper()
    for tok in _CRITICAL_FAIL_TOKENS:
        if tok in upper:
            return False, f"fail token hit: {tok}"
    for tok in _PASS_TOKENS:
        if tok in combined:
            return True, f"pass token hit: {tok}"
    for tok in _BARE_FAIL_TOKENS:
        if tok in upper:
            return False, f"fail token hit: {tok}"
    return False, "no pass token found"


def _acquire_host_lock(on_wait_tick: "callable | None" = None):
    if platform.system() == "Windows":
        return None
    import fcntl

    # #816：O_NOFOLLOW——低权限用户可预置 symlink 让 open("w") 截断 agent
    # 可写文件（对齐 flash_preflight v1.0.1 用法）；symlink 存在时明确拒绝
    # 而不是静默跟随。
    try:
        fd = os.open(_LOCK_PATH, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        raise RuntimeError(
            f"flash lock 文件打开失败（拒绝跟随 symlink）: {_LOCK_PATH}: {exc}"
        ) from exc
    lock_fd = os.fdopen(fd, "w")
    # **轮询式等待**（#142 review）：flock(LOCK_EX) 阻塞期间不打任何戳，
    # permit cap=5 下同一 host 多个设备进 flash 时，等待中的设备会被停滞钟
    # 误杀。改 LOCK_NB 轮询 + 每 5s 打一次 stage="lock-wait" 戳——等待本身
    # 也是可见的进度。
    waited = 0
    while True:
        try:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except (IOError, OSError):
            waited += 5
            if on_wait_tick is not None:
                try:
                    on_wait_tick(waited)
                except Exception:
                    pass
            time.sleep(5)
    return lock_fd


def _install_termination_cleanup(settle: "callable") -> None:
    """#1025：注册 SIGTERM/SIGINT/SIGHUP —— 被取消也要先恢复门控再死。

    Why: 门控恢复此前只挂在 _settle_lock（正常完成 / 异常 / 失败三处），而
         Agent 取消与超时走的是向进程组发 SIGTERM→SIGKILL：没有处理器时进程
         直接死在结算之外，被门控的邻机 MTK 口永久滞留 authorized=0
         （authorized 只对当前 USB 实例生效，重枚举也不回来）。
    How to apply: settle 必须幂等（v1.4.2 起按步骤记完成，重入从未完成的步骤接着做）；清理后
                 还原默认动作并 self-signal —— 仍以 WIFSIGNALED 收场，退出码
                 命名空间不变（ADR-0033 §D2：信号死亡视为工具缺陷，语义不改）。
    """
    def _on_signal(signum, _frame) -> None:
        try:
            settle(int(signum))
        except Exception:
            pass
        # 清理完必须继续死：还原默认动作后 self-signal，保持信号死亡语义
        try:
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)
        except Exception:
            # self-signal 都没能终止进程时兜底退出 —— 绝不能吞掉取消
            os._exit(128 + int(signum))

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            signal.signal(sig, _on_signal)
        except (ValueError, OSError, AttributeError):
            # 非主线程注册 / Windows 无 SIGHUP —— 保持原有行为，不因注册失败
            # 影响刷机主流程
            pass


def _release_host_lock(lock_fd) -> None:
    if lock_fd is None:
        return
    try:
        lock_fd.close()
    except OSError:
        pass


def _build_subprocess_env(tool_dir: str) -> dict:
    """Mirror flash_tool.sh: prepend tool_dir and tool_dir/lib to LD_LIBRARY_PATH on Linux.

    Without this, flash_tool fails to dlopen libflashtool.so / libQt5Core.so under lib/.
    No-op on Windows (Qt DLLs resolved via PATH or co-located).
    """
    env = os.environ.copy()
    if platform.system() == "Windows":
        return env
    import posixpath
    lib_dir = posixpath.join(tool_dir, "lib")
    prefix = f"{tool_dir}:{lib_dir}"
    existing = env.get("LD_LIBRARY_PATH", "")
    env["LD_LIBRARY_PATH"] = f"{prefix}:{existing}" if existing else prefix
    return env


def _adb_device_state(serial: str, adb_path: str) -> str:
    """Probe ADB get-state; returns 'device', 'offline', 'unauthorized', 'no-device', or 'unknown'."""
    if not serial or not adb_path:
        return "no-device"
    try:
        proc = subprocess.run(
            [adb_path, "-s", serial, "get-state"],
            capture_output=True, text=True, timeout=5,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return "unknown"
    if proc.returncode != 0:
        # adb returns non-zero when device isn't visible; stderr usually contains 'not found' / 'no device'
        return "no-device"
    return (proc.stdout or "").strip() or "unknown"


def _adb_getprop(prop: str, adb_path: str, serial: str, timeout: int = 10) -> "str | None":
    """读设备 prop；任何失败返回 None（调用方决定是否阻断）。"""
    if not serial or not adb_path:
        return None
    try:
        proc = subprocess.run(
            [adb_path, "-s", serial, "shell", "getprop", prop],
            capture_output=True, text=True, timeout=timeout,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None
    if proc.returncode != 0:
        return None
    value = (proc.stdout or "").strip()
    return value or None


def _reboot_into_flash_mode(serial: str, target: str, adb_path: str, wait_seconds: int) -> dict:
    """Best-effort: ask the device to reboot via ADB.

    target="normal"（或缺省/空串）发不带参数的 `adb reboot`：完整上电流程
    流经 BROM(2000) 窗口，等待中的 flash_tool 才能抓中。"bootloader" /
    "fastboot" 是显式选项——热重启直达专用模式会跳过 BROM（v1.3.2 真机实证，
    见模块 docstring）。

    Returns a metrics dict; never raises. flash_tool will USB-poll for the device
    regardless of this outcome — if the device is already in preloader/BROM, the
    adb call simply no-ops (no device visible) and flash_tool takes over.
    """
    normalized = str(target or "").strip().lower()
    if normalized in ("", "normal"):
        effective = "normal"
        argv_tail = ["reboot"]
    else:
        effective = normalized
        argv_tail = ["reboot", normalized]
    result: dict = {"attempted": False, "target": effective}
    if not serial:
        result["skip_reason"] = "STP_DEVICE_SERIAL not set"
        return result
    if not adb_path:
        result["skip_reason"] = "STP_ADB_PATH not set"
        return result

    pre_state = _adb_device_state(serial, adb_path)
    result["pre_state"] = pre_state
    # Only "device" means the ADB channel is fully usable. offline / unauthorized /
    # no-device / unknown all mean reboot via adb would either be rejected, hang the
    # 15s best-effort timeout, or produce confusing stderr — let flash_tool USB-poll instead.
    if pre_state != "device":
        result["skip_reason"] = f"device not ready for adb reboot (state={pre_state}); flash_tool will wait on USB"
        return result

    result["attempted"] = True
    try:
        proc = subprocess.run(
            [adb_path, "-s", serial] + argv_tail,
            capture_output=True, text=True, timeout=15,
        )
        result["exit_code"] = proc.returncode
        if proc.returncode != 0:
            result["stderr_tail"] = (proc.stderr or "")[-300:]
    except subprocess.TimeoutExpired:
        result["error"] = "adb reboot timed out after 15s"
    except FileNotFoundError as exc:
        result["error"] = f"adb not found: {exc}"
    except Exception as exc:
        result["error"] = f"adb reboot failed: {exc}"

    if wait_seconds > 0:
        time.sleep(wait_seconds)
        result["waited_seconds"] = wait_seconds
    return result


# ── v1.2.0：参数/env 解析 + 固件路由 ─────────────────────────────────


def _param_or_env(cfg: dict, key: str, env_key: str, default):
    """STP_STEP_PARAMS > STP_FLASH_* env > 代码默认（MTBF P0 先例同款）。

    平台 scan 注册的脚本 default_params 恒为空、逐计划参数通道不存在
    （ADR-0029 D1 挂起）；部署级配置经 hot-update 同步的 env 注入。
    """
    value = cfg.get(key)
    if value is not None and str(value) != "":
        return value
    raw = os.environ.get(env_key, "")
    if raw != "":
        return raw
    return default


def _as_bool(value, default: bool) -> bool:
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


_AGENT_FW_CACHE_UNAVAILABLE = "agent_firmware_cache_unavailable"


def _load_firmware_cache_api():
    """① 零设备访问启动自检：导入 L1 并校验 API 版本（ADR-0064 D2/D4）。

    生产路径：``from agent.firmware_cache``（引擎双路径 PYTHONPATH）。
    回退 ``backend.agent.firmware_cache`` 仅覆盖仓内 pytest 以仓库根为
    ``sys.path`` 的布局；两者均失败或 API 版本不匹配 → fail-closed。
    """
    try:
        from agent.firmware_cache import (  # type: ignore
            FIRMWARE_CACHE_API_VERSION,
            FirmwareCacheError,
            ensure_firmware,
        )
    except Exception:
        try:
            from backend.agent.firmware_cache import (  # type: ignore
                FIRMWARE_CACHE_API_VERSION,
                FirmwareCacheError,
                ensure_firmware,
            )
        except Exception as exc:  # noqa: BLE001 - fail-closed structured error
            return None, None, (
                f"{_AGENT_FW_CACHE_UNAVAILABLE}: import failed ({type(exc).__name__})"
            )
    if FIRMWARE_CACHE_API_VERSION != 1:
        return None, None, (
            f"{_AGENT_FW_CACHE_UNAVAILABLE}: API version "
            f"{FIRMWARE_CACHE_API_VERSION!r} != 1"
        )
    return ensure_firmware, FirmwareCacheError, None


def _firmware_cache_metrics(fw_cache, elapsed_seconds: float) -> dict:
    return {
        "hit": bool(getattr(fw_cache, "hit", False)),
        "elapsed_seconds": round(float(elapsed_seconds), 3),
        "tier": getattr(fw_cache, "tier", None),
        "sealed": bool(getattr(fw_cache, "sealed", False)),
        "cache_key": getattr(fw_cache, "cache_key", None),
        "fallback_reason": getattr(fw_cache, "fallback_reason", None),
        "permit_degraded": bool(getattr(fw_cache, "permit_degraded", False)),
    }


def _remap_under_cache(path: "str | None", src_root: str, cache_root: str) -> "str | None":
    """把源固件目录下的绝对路径改写到本地缓存目录（工具命令行指向 L1）。"""
    if not path:
        return path
    src = os.path.realpath(src_root)
    dst = os.path.realpath(cache_root)
    real = os.path.realpath(path)
    if real == src or real.startswith(src + os.sep):
        return dst + real[len(src):]
    return path



def _load_json_file(path: str):
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _manifest_generation(manifest: dict) -> "tuple[str | None, str | None]":
    """manifest 声明的刷机代际（v1.3.19）。缺省 v5；未知取值返回错误。

    旧 manifest（552/553 在用的全部版本目录）没有 `tool_generation` 键，
    缺省判 v5 即与 v1.3.18 行为逐字一致；写了别的值不能猜——v6 固件用
    v5 命令行跑必定在刷机窗口里失败。
    """
    raw = manifest.get("tool_generation")
    if raw is None or str(raw).strip() == "":
        return GENERATION_V5, None
    generation = str(raw).strip().lower()
    if generation not in _TOOL_GENERATIONS:
        return None, (
            f"manifest.json tool_generation {raw!r} is not supported; "
            f"known generations: {', '.join(_TOOL_GENERATIONS)}"
        )
    return generation, None


def _resolve_generation(args: dict, manifest: "dict | None") -> "tuple[str | None, str | None]":
    """代际优先级：step 参数 > manifest > v5（v1.3.19）。

    参数档只给显式 `firmware_dir` 分支救急用（现场先拿到一包没有 manifest 的
    V6 固件时，不必等运维补文件）；常规路径是 manifest——代际属于固件包。
    """
    raw = str(args.get("tool_generation") or "").strip()
    if raw:
        generation = raw.lower()
        if generation not in _TOOL_GENERATIONS:
            return None, (
                f"param tool_generation {raw!r} is not supported; "
                f"known generations: {', '.join(_TOOL_GENERATIONS)}"
            )
        return generation, None
    return _manifest_generation(manifest or {})


def _load_manifest(firmware_dir: str) -> "tuple[dict | None, str | None]":
    """读版本目录的 manifest.json；(manifest, error) 二选一。

    v1.3.19：按代际校验必备的下载入口物——v5 必须给 scatter+DA，v6 必须给
    `flash_xml_file`（DA 与 scatter 由 flash.xml 内部引用，命令行不再给）。
    v6 的 manifest 里再写 scatter_file/da_file 不参与命令行拼接，不算错误。
    """
    path = os.path.join(firmware_dir, _MANIFEST_NAME)
    if not os.path.isfile(path):
        return None, None
    data = _load_json_file(path)
    if data is None:
        return None, f"manifest.json is missing or malformed: {path}"
    generation, err = _manifest_generation(data)
    if err:
        return None, err
    if generation == GENERATION_V6:
        if not (data.get("flash_xml_file") or ""):
            return None, (
                "manifest.json must define flash_xml_file for tool_generation "
                f"v6: {path}"
            )
        return data, None
    scatter = data.get("scatter_file") or ""
    da = data.get("da_file") or ""
    if not scatter or not da:
        return None, (
            f"manifest.json must define scatter_file and da_file: {path}"
        )
    return data, None


def _resolve_route(args: dict) -> "tuple[dict | None, str | None]":
    """解析固件目标：显式 firmware_dir 优先，缺省按设备指纹路由。

    返回 (route, error)。route 字段：
      decided_by: "params"（显式 firmware_dir）| "fingerprint"（指纹路由）
      model / family / version / version_prop / firmware_dir /
      tool_generation / da_file / scatter_file / flash_xml_file / manifest_path
      （v6 的 da_file/scatter_file 为 None，入口物是 flash_xml_file；v5 反之）
    version 为 None 表示无比对基准（显式目录且无 manifest）。
    """
    serial = os.environ.get("STP_DEVICE_SERIAL", "")
    adb_path = os.environ.get("STP_ADB_PATH", "adb")

    firmware_dir_raw = str(args.get("firmware_dir") or "").strip()
    if firmware_dir_raw:
        return _resolve_explicit_dir(args, firmware_dir_raw)
    return _resolve_by_fingerprint(args, serial, adb_path)


def _resolve_explicit_dir(args: dict, firmware_dir_raw: str) -> "tuple[dict | None, str | None]":
    firmware_dir = _resolve_firmware_dir(firmware_dir_raw)
    if not os.path.isdir(firmware_dir):
        return None, f"firmware_dir not found: {firmware_dir}"

    manifest, err = _load_manifest(firmware_dir)
    if err:
        return None, err

    generation, err = _resolve_generation(args, manifest)
    if err:
        return None, err

    da_file = scatter_file = flash_xml_file = None
    if generation == GENERATION_V6:
        xml_name = (
            str(args.get("flash_xml_file") or "").strip()
            or (manifest or {}).get("flash_xml_file") or ""
        )
        if not xml_name:
            return None, (
                "flash_xml_file is required (param or manifest.json) for "
                "tool_generation v6"
            )
        flash_xml_file = _resolve_under(firmware_dir, xml_name)
    else:
        da_raw = str(args.get("da_file") or "").strip()
        scatter_raw = str(args.get("scatter_file") or "").strip()
        da_name = da_raw or (manifest or {}).get("da_file") or ""
        scatter_name = scatter_raw or (manifest or {}).get("scatter_file") or ""
        if not da_name:
            return None, "da_file is required (param or manifest.json)"
        if not scatter_name:
            return None, "scatter_file is required (param or manifest.json)"

        da_file = _resolve_under(firmware_dir, da_name)
        scatter_file = _resolve_under(firmware_dir, scatter_name)
    version = (manifest or {}).get("version")
    version_prop = (manifest or {}).get("version_prop") or _DEFAULT_VERSION_PROP

    route = {
        "decided_by": "params",
        "model": None,
        "family": (manifest or {}).get("family"),
        "version": version,
        "version_prop": version_prop,
        "firmware_dir": firmware_dir,
        "tool_generation": generation,
        "da_file": da_file,
        "scatter_file": scatter_file,
        "flash_xml_file": flash_xml_file,
        "manifest_path": (
            os.path.join(firmware_dir, _MANIFEST_NAME) if manifest else None
        ),
    }
    return route, None


def _read_latest_version(pointer: "dict | None", model: str) -> "str | None":
    """族级指针解析目标版本（v1.3.6 per-model 映射）。

    两种形态（向后兼容）：
      {"version": "..."}                         → 全族单版本（旧行为）
      {"versions": {"MLD_LX2": "...", ...}}      → 按机型取版本
    机型键匹配支持下划线/连字符互转（getprop 与 adb 拼写差异，2026-08-26
    现场教训）：model=MLD-LX2 时 versions 键可写 MLD_LX2 或 MLD-LX2。
    本机型无键 → None（调用方 fail-fast，错误信息指引补 versions）。
    """
    if not pointer:
        return None
    versions = pointer.get("versions")
    if isinstance(versions, dict):
        for key in (model, model.replace("_", "-"), model.replace("-", "_")):
            value = versions.get(key)
            if value:
                return str(value).strip() or None
        return None
    version = pointer.get("version")
    return str(version).strip() or None if version else None


def _attempt_device_recovery(serial: str, adb_path: str) -> dict:
    """v1.3.14（#1591）：flash 失败后 best-effort 恢复设备到正常态。

    实证（2026-09-12）：失败设备可能停在 BROM/preloader——USB 层完全
    未枚举（lsusb 不可见），需现场拔插。此处主动尝试 adb reboot 让设备
    回到正常启动路径（成功时可避免 USB 死态；失败仅记录不阻断）。
    """
    try:
        r = subprocess.run(
            [adb_path, "-s", serial, "reboot"],
            capture_output=True, text=True, timeout=30)
        return {"attempted": "adb_reboot", "rc": r.returncode,
                "tail": ((r.stderr or "") + (r.stdout or ""))[-200:]}
    except Exception as exc:  # noqa: BLE001
        return {"attempted": "adb_reboot", "error": str(exc)[:160]}


def _wait_model_ready(
    serial: str, adb_path: str, timeout_s: int,
) -> "str | None":
    """v1.3.14（#1591）：读 ro.product.model 前等设备 Android 就绪。

    实测（2026-09-12 刷机重试）：刷机后 adb 已连但系统未完全起（getprop
    返回空）——原实现直接判 fingerprint routing failed，把「刷机成功但
    设备未就绪」误判为失败（7 台实际 ro.debuggable 已 =1）。
    此处轮询 model 非空，超时才放弃。
    """
    deadline = time.time() + max(0, timeout_s)
    while True:
        model = _adb_getprop("ro.product.model", adb_path, serial)
        if model:
            return model
        if time.time() >= deadline:
            return None
        time.sleep(5)


def _resolve_by_fingerprint(
    args: dict, serial: str, adb_path: str,
    model_override: "str | None" = None,
) -> "tuple[dict | None, str | None]":
    # v1.4.0（#3892）：vbus_cycle 的目标机关机、读不到 adb，机型由步骤参数
    # `model` 声明（model_override）；其余路由判据（族表 / latest.json / manifest
    # models 白名单 / 版本目录一致）与指纹路由逐项相同。缺省 None 时行为不变。
    if model_override:
        model = model_override
    else:
        ready_wait = args.get("model_ready_wait_seconds")
        try:
            ready_wait = int(ready_wait) if ready_wait is not None else 90
        except (TypeError, ValueError):
            ready_wait = 90
        model = (_adb_getprop("ro.product.model", adb_path, serial)
                 or _wait_model_ready(serial, adb_path, ready_wait))
    if not model:
        return None, (
            "fingerprint routing failed: cannot read ro.product.model via adb "
            "(device not reachable?); set firmware_dir explicitly or wait for "
            "the device to come back to Android"
        )

    family = str(args.get("family") or "").strip()
    if not family:
        family = _MODEL_FAMILY_ROUTES.get(model)
        if not family:
            known = ", ".join(sorted(_MODEL_FAMILY_ROUTES))
            return None, (
                f"no firmware family route for model {model}; "
                f"known models: {known}"
            )

    firmware_root = str(
        _param_or_env(args, "firmware_root", "STP_FLASH_FIRMWARE_ROOT", "")
    ).strip()
    if not firmware_root:
        nfs_root = os.environ.get("STP_NFS_ROOT", "").strip()
        if not nfs_root:
            return None, (
                "firmware root unknown: set STP_FLASH_FIRMWARE_ROOT or STP_NFS_ROOT"
            )
        firmware_root = os.path.join(nfs_root, "firmware")

    version = str(
        _param_or_env(args, "version", "STP_FLASH_FIRMWARE_VERSION", "")
    ).strip()
    if not version:
        pointer_path = os.path.join(firmware_root, family, _LATEST_POINTER_NAME)
        pointer = _load_json_file(pointer_path)
        version = _read_latest_version(pointer, model)
        if not version:
            return None, (
                f"no target version for model {model}: set "
                f"STP_FLASH_FIRMWARE_VERSION, or write "
                f'{{"version": "..."}} / {{"versions": {{"{model}": "..."}}}} '
                f"to {pointer_path}"
            )

    firmware_dir = os.path.join(firmware_root, family, version)
    if not os.path.isdir(firmware_dir):
        return None, f"firmware_dir not found: {firmware_dir}"

    manifest, err = _load_manifest(firmware_dir)
    if err:
        return None, err
    if manifest is None:
        return None, (
            f"fingerprint routing requires manifest.json in {firmware_dir}"
        )

    allowed_models = manifest.get("models")
    if isinstance(allowed_models, list) and allowed_models \
            and model not in [str(m) for m in allowed_models]:
        return None, (
            f"model {model} not in manifest models {allowed_models} "
            f"of {firmware_dir}"
        )

    manifest_version = str(manifest.get("version") or "")
    if manifest_version != version:
        return None, (
            f"manifest version {manifest_version} != resolved dir version "
            f"{version} under {firmware_dir}"
        )

    # 路由模式下一代际**只认 manifest**：代际属于固件包，不接受计划参数按机型
    # 传参（ADR-0029 v2「执行差异归脚本路由」+ 新脚本评审 checklist 第 1 条）。
    generation, err = _manifest_generation(manifest)
    if err:
        return None, err
    if generation == GENERATION_V6:
        da_file = scatter_file = None
        flash_xml_file = _resolve_under(firmware_dir, manifest["flash_xml_file"])
    else:
        da_file = _resolve_under(firmware_dir, manifest["da_file"])
        scatter_file = _resolve_under(firmware_dir, manifest["scatter_file"])
        flash_xml_file = None

    route = {
        "decided_by": "declared_model" if model_override else "fingerprint",
        "model": model,
        "family": family,
        "version": manifest_version,
        "version_prop": manifest.get("version_prop") or _DEFAULT_VERSION_PROP,
        "firmware_dir": firmware_dir,
        "tool_generation": generation,
        "da_file": da_file,
        "scatter_file": scatter_file,
        "flash_xml_file": flash_xml_file,
        "manifest_path": os.path.join(firmware_dir, _MANIFEST_NAME),
    }
    return route, None


def _precheck_version(route: dict, serial: str, adb_path: str) -> dict:
    """刷前版本比对。返回 {"skip": bool, ...}；adb 不可达不阻断。"""
    target = route.get("version")
    if not target:
        return {"checked": False, "reason": "no target version (no manifest)"}
    current = _adb_getprop(route.get("version_prop") or _DEFAULT_VERSION_PROP,
                           adb_path, serial)
    if current is None:
        return {
            "checked": False,
            "reason": "adb getprop unavailable; proceeding with flash",
            "target": target,
        }
    return {
        "checked": True,
        "current": current,
        "target": target,
        "skip": current == target,
    }


def _wait_device_ready(
    serial: str, adb_path: str, timeout: int, on_tick: "callable",
) -> bool:
    """等设备回到完全可用的 adb 状态（get-state == device）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _adb_device_state(serial, adb_path) == "device":
            return True
        try:
            on_tick()
        except Exception:
            pass
        time.sleep(5)
    return False


def _verify_after_flash(
    route: dict, serial: str, adb_path: str, wait_seconds: int,
    on_tick: "callable",
) -> "tuple[bool, dict]":
    """刷后核验：设备回 adb + 回读版本与 manifest 比对。"""
    report: dict = {"wait_seconds": wait_seconds}
    target = route.get("version")
    if not target:
        report["skipped_reason"] = "no target version (no manifest)"
        return True, report

    if not _wait_device_ready(serial, adb_path, wait_seconds, on_tick):
        report["error"] = (
            f"device did not become adb-ready within {wait_seconds}s after flash"
        )
        return False, report

    actual = _adb_getprop(
        route.get("version_prop") or _DEFAULT_VERSION_PROP, adb_path, serial,
    )
    report["current"] = actual
    report["target"] = target
    if actual is None:
        report["error"] = "post-flash version readback failed (getprop)"
        return False, report
    if actual != target:
        report["error"] = f"post-flash version mismatch: expected {target}, got {actual}"
        return False, report
    return True, report


_BOOT_COMPLETED_PROP = "sys.boot_completed"


def _usb_topology_fingerprint(base: str = _SYSFS_USB_BASE) -> str:
    """MTK 设备拓扑快照：`port:pid` 排序拼接（复用 _list_mtk_ports）。

    只取 MTK（vid=0e8d）设备——判据与风险面必须同构：下一任持锁者的
    flash_tool 扫描窗只可能撞上 **MTK** 可捕获态。若把整棵 USB 树纳入
    指纹，非 MTK 的 USB 事件（hub 重枚举、串口适配器、键鼠插拔）与本次
    风险无关，却会无限重置稳定窗口：host 上只要有邻机周期性重启，指纹
    几乎不可能收敛，每台都会耗满 boot_stabilize_max_wait 才按「超时
    放行」结算——窗口守卫退化成每轮白等（.68 串行 14 台约多 21 分钟）。

    跳过规则（接口目录含 ':'、根 hub 无 '-'）由 _list_mtk_ports 单点维护；
    门控写 authorized=0 不会把设备目录移出 sysfs，故门控不影响指纹。
    """
    return "|".join(
        f"{name}:{info['pid']}"
        for name, info in sorted(_list_mtk_ports(base).items())
    )


def _wait_boot_stable(
    serial: str, adb_path: str,
    stable_seconds: int = 20, max_wait: int = 120,
    on_tick: "callable | None" = None,
    usb_base: str = _SYSFS_USB_BASE,
    poll_interval: float = 5.0,
) -> dict:
    """首刷二次重启窗口守卫：boot_completed=1 且 USB 拓扑稳定后才算稳定。

    返回 report dict（永不抛异常）；ok=False 不代表失败——调用方按
    v1.3.4「adb 已回归或确认卡死」语义决定是否放行（卡死设备不会重启,
    无窗口可撞）。拓扑指纹为空（瞬时读失败）按不稳定处理,不计入稳定窗口。
    """
    report: dict = {
        "stable_seconds": stable_seconds,
        "max_wait": max_wait,
    }
    deadline = time.monotonic() + max_wait
    last_fp: "str | None" = None
    stable_since: "float | None" = None
    booted_seen = False
    while time.monotonic() < deadline:
        booted = _adb_getprop(_BOOT_COMPLETED_PROP, adb_path, serial)
        fp = _usb_topology_fingerprint(usb_base)
        booted_seen = booted_seen or booted == "1"
        if not fp:
            # 指纹为空 = 瞬时读失败：无从判定稳定，也不留旧基线（避免把
            # 失败前后的读数误当成"未变化"）。
            stable_since = None
            last_fp = None
        elif last_fp is None:
            # 首轮只记基线：没有上一次指纹可比，但不必为此空烧一个 poll
            # 周期——此刻若已 boot_completed，稳定窗口就从当前读数起算。
            last_fp = fp
            stable_since = time.monotonic() if booted == "1" else None
        elif fp != last_fp:
            last_fp = fp
            stable_since = None
        elif booted != "1":
            stable_since = None
        else:
            if stable_since is None:
                stable_since = time.monotonic()
            if time.monotonic() - stable_since >= stable_seconds:
                report.update({
                    "ok": True,
                    "boot_completed": True,
                    "stable_seconds_elapsed": round(
                        time.monotonic() - stable_since, 1),
                })
                return report
        if on_tick is not None:
            try:
                on_tick()
            except Exception:
                pass
        time.sleep(poll_interval)
    report.update({
        "ok": False,
        "boot_completed": booted_seen,
        "reason": f"device not boot-stable within {max_wait}s",
    })
    return report


# ── v1.4.0（#3892 / ADR-0063 D3）：vbus_cycle 触发 ─────────────────────
#
# 目标机关机、没有 ADB 时，脚本无法 `adb reboot` 把它送进 BROM。可控 USB Hub
# 能单口切 VBUS：断电 → 起工具扫描 → 上电，设备上电最初几秒的 BROM 窗口就落在
# 工具的观测里。切电只经 stp-agent-priv 的 `usb-power` 窄面（ADR-0037 待裁 D8），
# 槽位只从 root 属主的主机本地映射文件读（ADR-0063 D1）——脚本不接受步骤参数
# 里的 hub 位置或端口号，调用方无从指定任意一个口去断电。
TRIGGER_ADB_REBOOT = "adb_reboot"
TRIGGER_VBUS_CYCLE = "vbus_cycle"
_TRIGGER_MODES = (TRIGGER_ADB_REBOOT, TRIGGER_VBUS_CYCLE)
_VBUS_SLOTS_PATH = "/etc/stp-agent/usb-power-slots.json"
_VBUS_MAX_PORT = 16
_VBUS_SETTLE_RANGE = (10, 30)
_VBUS_STAGE_TIMEOUT_MAX = 3600
#: 关机（插着 USB）态的 MTK PID。Owner 2026-11-07 现场 lsusb：关机的 MLD-LX3 在
#: 槽位口上呈现 `0e8d:2046`，`adb devices` 为空。与 `_BROM_GATE_PIDS` 合起来就是
#: 「可以切电」的 USB 形态；其它枚举一律按开机态拒绝。
_VBUS_POWERED_OFF_PIDS = {"2046"}
_SUW_PACKAGE = "com.google.android.setupwizard"


def _resolve_trigger_mode(args: dict) -> "tuple[str | None, str | None]":
    """`trigger_mode` 闭集：缺省 adb_reboot；未知取值 fail-fast，不回落。"""
    raw = str(args.get("trigger_mode") or "").strip().lower()
    if not raw:
        return TRIGGER_ADB_REBOOT, None
    if raw not in _TRIGGER_MODES:
        return None, (
            f"unknown trigger_mode {raw!r}; expected one of {list(_TRIGGER_MODES)}")
    return raw, None


def _vbus_int_param(key: str, value, default: int,
                    lo: int, hi: int) -> "tuple[int | None, str | None]":
    if value is None or value == "":
        return default, None
    if isinstance(value, bool):
        return None, f"{key} must be an integer in [{lo}, {hi}], got {value!r}"
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None, f"{key} must be an integer in [{lo}, {hi}], got {value!r}"
    if not lo <= parsed <= hi:
        return None, f"{key} must be an integer in [{lo}, {hi}], got {parsed}"
    return parsed, None


def _vbus_params(args: dict) -> "tuple[dict | None, str | None]":
    """vbus_cycle 参数：越界直接拒绝（不夹逼——夹逼会把手滑写成"能跑"）。

    各阶段硬超时缺省值见 ADR-0063 D3 第 7 条；写包阶段沿用 timeout_seconds。
    键逐个字面读取：参数说明登记表的源码抽取只认 ``args.get("<键>")`` 形态。
    """
    hi = _VBUS_STAGE_TIMEOUT_MAX
    specs = (
        ("vbus_off_settle_seconds", args.get("vbus_off_settle_seconds"), 12,
         *_VBUS_SETTLE_RANGE),
        ("vbus_poweroff_timeout_seconds", args.get("vbus_poweroff_timeout_seconds"),
         60, 1, hi),
        ("vbus_brom_timeout_seconds", args.get("vbus_brom_timeout_seconds"), 120, 1, hi),
        ("vbus_boot_timeout_seconds", args.get("vbus_boot_timeout_seconds"), 300, 1, hi),
        ("vbus_oobe_timeout_seconds", args.get("vbus_oobe_timeout_seconds"), 60, 1, hi),
        ("vbus_verify_timeout_seconds", args.get("vbus_verify_timeout_seconds"), 60, 1, hi),
    )
    params: dict = {}
    for key, value, default, lo, top in specs:
        parsed, err = _vbus_int_param(key, value, default, lo, top)
        if err:
            return None, err
        params[key[len("vbus_"):]] = parsed
    return params, None


def _load_vbus_slot(serial: str, path: str = _VBUS_SLOTS_PATH) -> "tuple[dict | None, str | None]":
    """只读查本机槽位映射。判据与 wrapper 同口径：整份文件有一处不合法就拒绝。

    这里不做属主校验——真正的信任边界在 wrapper（它按 root 属主重读同一文件）；
    脚本读它只为两件事：取锁前确认「这台能切电」，以及取门控目标口。
    """
    if not serial:
        return None, "vbus_cycle requires STP_DEVICE_SERIAL"
    try:
        with open(path, "r", encoding="utf-8") as handle:
            body = json.load(handle)
    except FileNotFoundError:
        return None, f"usb power slot map not found: {path}（本机未登记可切电槽位）"
    except (OSError, ValueError) as exc:
        return None, f"usb power slot map unreadable: {path}: {exc}"
    if not isinstance(body, dict) or body.get("schema") != 1 \
            or not isinstance(body.get("slots"), list):
        return None, f"usb power slot map schema invalid: {path}"
    seen_serials: set = set()
    seen_slots: set = set()
    found: "dict | None" = None
    for row in body["slots"]:
        if not isinstance(row, dict):
            return None, f"usb power slot map row invalid: {row!r}"
        row_serial = row.get("serial")
        location = row.get("hub_location")
        port = row.get("port")
        if not isinstance(row_serial, str) or not row_serial \
                or not isinstance(location, str) or not _PORT_PATH_RE.match(location) \
                or isinstance(port, bool) or not isinstance(port, int) \
                or not 1 <= port <= _VBUS_MAX_PORT:
            return None, f"usb power slot map row invalid: {row!r}"
        if row_serial in seen_serials or (location, port) in seen_slots:
            return None, (
                f"usb power slot map has duplicate serial or slot: {row!r}；"
                "整份映射拒绝使用")
        seen_serials.add(row_serial)
        seen_slots.add((location, port))
        if row_serial == serial:
            found = {"hub_location": location, "port": port,
                     "gate_port": f"{location}.{port}"}
    if found is None:
        return None, f"serial {serial} has no usb power slot in {path}"
    return found, None


def _vbus_port_powered_on(gate_port: str, base: str = _SYSFS_USB_BASE) -> "str | None":
    """槽位口上已有 USB 枚举且不在可刷态 → 返回描述（= 设备在开机态）；否则 None。

    Owner 2026-11-07：VBUS 方案的前提是设备已关机。开机态的手机断电再上电不会
    经过 BROM，工具抓不到刷机口；而开机但没开 ADB 的设备在 adb 那边看不见，只能
    在 USB 层识别。已在 BROM/preloader 可刷态（`_BROM_GATE_PIDS`）或关机态
    （`_VBUS_POWERED_OFF_PIDS`，现场实测 2046）的 MTK 口放行。
    """
    vid = _sysfs_read(os.path.join(base, gate_port, "idVendor"))
    if vid is None:
        return None
    pid = _sysfs_read(os.path.join(base, gate_port, "idProduct")) or "?"
    if vid.lower() == _MTK_VENDOR_ID and (
            pid.lower() in _BROM_GATE_PIDS or pid.lower() in _VBUS_POWERED_OFF_PIDS):
        return None
    return f"{vid}:{pid}"


def _vbus_adb_power_off(serial: str, adb_path: str, gate_port: str, timeout: int,
                       base: str = _SYSFS_USB_BASE,
                       poll_interval: float = 3.0) -> dict:
    """前置关机：ADB 可控（device 态）的设备 `adb reboot -p`，等它从 adb 消失且槽位口
    不再呈现开机态（可刷态与关机态 2046 都算已关机）。调用方必须持有主机锁。

    Owner 2026-11-07：「设备已关机」这个前提可以由前置动作满足，但只限能用命令
    达成的设备；unauthorized 这类命令不可达的不在此列（调用方直接拒绝）。
    返回 {"ok", "rc", "seconds", "last_state", "occupant"}，永不抛异常。
    """
    started = time.monotonic()
    report: dict = {"attempted": True}
    try:
        proc = subprocess.run([adb_path, "-s", serial, "reboot", "-p"],
                              capture_output=True, text=True, timeout=30)
        report["rc"] = proc.returncode
    except (OSError, subprocess.TimeoutExpired) as exc:
        report["rc"] = None
        report["error"] = str(exc)[:160]
    deadline = started + timeout
    while True:
        state = _adb_device_state(serial, adb_path)
        occupant = _vbus_port_powered_on(gate_port, base)
        report.update({"last_state": state, "occupant": occupant})
        if state == "no-device" and occupant is None:
            report["ok"] = True
            break
        if time.monotonic() >= deadline:
            report["ok"] = False
            break
        time.sleep(poll_interval)
    report["seconds"] = round(time.monotonic() - started, 1)
    return report


def _vbus_check_usbnet_clear(
    serial: str,
    target_port: str,
    adb_path: str,
    *,
    needs_adb_poweroff: bool,
    usbnet_unverified: bool = False,
) -> "tuple[bool, dict, str | None]":
    """ADR-0063 D3.11 / ADR-0066 D4.5: pre-power-off host bridge & device gadget check.

    Runs inside host flash lock before ``adb reboot -p`` / ``usb-power off``:
    1) Check ``stp-agent-priv usbnet-status`` has zero active binding matching
       ``target_port`` or ``serial`` (unless host disables usb_net).
    2) For ADB ``device`` targets, read ``sys.usb.state``; if ``rndis``/``ncm``
       remains, reset ``svc usb setFunctions`` to pure ``adb`` and read back
       confirmation before powering off. Normal ``0e8d:201c`` (``adb``) paths
       are never mutated.
    """
    info: dict = {"checked": True, "usbnet_unverified": bool(usbnet_unverified)}
    try:
        argv = (
            [_PRIV_WRAPPER, "usbnet-status"]
            if os.geteuid() == 0
            else ["sudo", "-n", _PRIV_WRAPPER, "usbnet-status"]
        )
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        proc = None
        info["host_status_error"] = str(exc)[:160]
        if usbnet_unverified:
            return False, info, (
                f"usbnet-status failed during unverified usb_net preflight: {info['host_status_error']}"
            )

    if proc is not None:
        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        if proc.returncode == 0 and stdout.startswith("{"):
            try:
                status_doc = json.loads(stdout)
            except ValueError:
                status_doc = None
            if isinstance(status_doc, dict):
                for binding in status_doc.get("active_bindings") or []:
                    if not isinstance(binding, dict):
                        continue
                    if (
                        (target_port and binding.get("usb_devpath") == target_port)
                        or (serial and binding.get("device_serial") == serial)
                    ):
                        info["residual_binding"] = binding
                        return False, info, (
                            f"host bridge still has active usb_net binding for "
                            f"{serial} at {target_port}; refusing vbus power-off"
                        )
                info["host_bridge_clear"] = True
            elif usbnet_unverified:
                info["host_status_error"] = "invalid usbnet-status JSON output"
                return False, info, "invalid usbnet-status JSON during unverified preflight"
        else:
            disabled_or_missing = (
                "STP_USBNET_DISABLED" in stderr
                or "STP_USBNET_DISABLED" in stdout
                or "invalid choice" in stderr
            )
            info["host_status_rc"] = proc.returncode
            if disabled_or_missing:
                info["host_bridge_clear"] = True
            elif usbnet_unverified:
                info["host_status_error"] = stderr or stdout or f"rc={proc.returncode}"
                return False, info, (
                    f"usbnet-status check failed (rc={proc.returncode}): "
                    f"{info['host_status_error']}"
                )

    if needs_adb_poweroff:
        usb_state = (_adb_getprop("sys.usb.state", adb_path, serial, timeout=6) or "").strip().lower()
        info["initial_usb_state"] = usb_state or None
        if "rndis" in usb_state or "ncm" in usb_state:
            rc, err_txt = _adb_shell_rc(serial, adb_path, ["svc", "usb", "setFunctions"], timeout=10)
            info["reset_functions_rc"] = rc
            if rc != 0:
                return False, info, (
                    f"failed to clear usb_net gadget on {serial} before power-off: {err_txt}"
                )
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                if _adb_device_state(serial, adb_path) == "device":
                    break
                time.sleep(0.5)
            after_state = (_adb_getprop("sys.usb.state", adb_path, serial, timeout=6) or "").strip().lower()
            info["after_usb_state"] = after_state or None
            if after_state != "adb":
                return False, info, (
                    f"device {serial} sys.usb.state={after_state!r} did not revert to pure adb before power-off"
                )
    return True, info, None


def _priv_has_usb_power() -> bool:
    """wrapper `capabilities` 是否同时列出 usb-power 与 usb-power/expect-slot。

    旧 wrapper / 无免密 sudo → False。只报 `usb-power` 的 wrapper 未实现
    `--expect-slot`，锁内第一次切电才会被 argparse 拒绝；参数级标记让脚本在
    取锁前 fail-closed（ADR-0063 D3 第 9 条；复核 #3899 comment 6731346242 P2-1）。
    """
    try:
        proc = subprocess.run(
            ["sudo", "-n", _PRIV_WRAPPER, "capabilities"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if proc.returncode != 0:
        return False
    tokens = set((proc.stdout or "").split())
    return {"usb-power", "usb-power/expect-slot"} <= tokens


_USB_POWER_OK_RE = re.compile(
    r"STP_USB_POWER_OK serial=(\S+) location=(\S+) port=(\d+) action=(\S+)")


def _usb_power_echo_matches(result: dict, slot: dict) -> bool:
    """wrapper 成功时回显的槽位是否就是脚本读到的那一个（ADR-0063 D3 第 13 条第 2 款）。"""
    echo = result.get("echo") or {}
    return (echo.get("hub_location"), echo.get("port")) == (
        slot["hub_location"], slot["port"])


def _usb_power_echo(tail: str) -> "dict | None":
    """解析 wrapper 成功行回显的本次实际槽位；取不到返回 None。"""
    m = _USB_POWER_OK_RE.search(tail or "")
    if not m:
        return None
    return {"serial": m.group(1), "hub_location": m.group(2),
            "port": int(m.group(3)), "action": m.group(4)}


_USB_POWER_SLOT_MISMATCH = "STP_USB_POWER_SLOT_MISMATCH"


def _usb_power(serial: str, action: str, slot: dict) -> dict:
    """经 wrapper 切本 serial 的槽位供电。永不抛异常；返回 {"ok", "rc", "tail", "seconds"}。

    `--expect-slot` 带上脚本读到的槽位：wrapper 查表结果与之不一致时在调用 uhubctl
    之前拒绝（`slot_refused`），映射被改写时不会先切错一次（ADR-0063 D2 第 8 条）。
    """
    started = time.monotonic()
    expect = f"{slot['hub_location']}:{slot['port']}"
    try:
        proc = subprocess.run(
            ["sudo", "-n", _PRIV_WRAPPER, "usb-power",
             "--serial", serial, "--expect-slot", expect, "--action", action],
            capture_output=True, text=True, timeout=75,
        )
        ok = proc.returncode == 0
        tail = ((proc.stdout or "") + (proc.stderr or "")).strip()[-200:]
        rc: "int | None" = proc.returncode
    except (OSError, subprocess.TimeoutExpired) as exc:
        ok, rc, tail = False, None, str(exc)[:200]
    return {"action": action, "ok": ok, "rc": rc, "tail": tail,
            "echo": _usb_power_echo(tail) if ok else None,
            "slot_refused": (not ok) and _USB_POWER_SLOT_MISMATCH in tail,
            "seconds": round(time.monotonic() - started, 2)}


def _wait_boot_to_adb(serial: str, adb_path: str, timeout: int,
                      on_tick: "callable | None" = None,
                      poll_interval: float = 5.0) -> "tuple[bool, str]":
    """等设备回到 adb `device` 且 sys.boot_completed=1（OOBE 只在开机完成后才有意义）。"""
    deadline = time.monotonic() + timeout
    last_state = "unknown"
    while True:
        last_state = _adb_device_state(serial, adb_path)
        if last_state == "device" \
                and _adb_getprop(_BOOT_COMPLETED_PROP, adb_path, serial) == "1":
            return True, "device"
        if time.monotonic() >= deadline:
            return False, last_state
        if on_tick is not None:
            try:
                on_tick()
            except Exception:
                pass
        time.sleep(poll_interval)


def _adb_shell_rc(serial: str, adb_path: str, shell_args: "list[str]",
                  timeout: int = 15) -> "tuple[int, str]":
    try:
        proc = subprocess.run(
            [adb_path, "-s", serial, "shell", *shell_args],
            capture_output=True, text=True, timeout=timeout,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        return -1, str(exc)[:160]
    return proc.returncode, ((proc.stdout or "") + (proc.stderr or "")).strip()[-160:]


def _budget(deadline: float, cap: int = 15) -> int:
    """单条 adb 命令的超时：不超过 cap，也不超过 deadline 剩余（至少 1s）。"""
    return max(1, min(cap, int(deadline - time.monotonic())))


def _vbus_skip_oobe(serial: str, adb_path: str, timeout: int,
                    poll_interval: float = 5.0) -> dict:
    """锁内跳过 OOBE（ADR-0063 D3 第 6 条）。与 oobe_skip 1.1.x 同配方、同判据：

    写两个 provisioning 标志 → force-stop setupwizard → 唤醒 224 → 解锁 82 →
    HOME 3；权威判据是两个标志回读为 1。预算内未收敛 → ok=False（调用方判失败）。
    不 import oobe_skip 包：脚本包之间不得互相依赖（ADR-0051）。
    """
    deadline = time.monotonic() + timeout
    report: dict = {"timeout_seconds": timeout, "rounds": 0}
    writes = (
        ["settings", "put", "secure", "user_setup_complete", "1"],
        ["settings", "put", "global", "device_provisioned", "1"],
    )
    reads = (
        ("user_setup_complete", ["settings", "get", "secure", "user_setup_complete"]),
        ("device_provisioned", ["settings", "get", "global", "device_provisioned"]),
    )
    clear = (
        ["am", "force-stop", _SUW_PACKAGE],
        ["input", "keyevent", "224"],
        ["input", "keyevent", "82"],
        ["input", "keyevent", "3"],
    )
    while True:
        report["rounds"] += 1
        # 单条命令的超时取剩余预算，`oobe_timeout_seconds` 才是整段硬上限。
        for cmd in writes + clear:
            _adb_shell_rc(serial, adb_path, list(cmd), timeout=_budget(deadline))
        values: dict = {}
        for name, cmd in reads:
            rc, tail = _adb_shell_rc(serial, adb_path, list(cmd),
                                     timeout=_budget(deadline))
            lines = tail.splitlines()
            values[name] = lines[-1].strip() if rc == 0 and lines else None
        report["values"] = values
        if all(v == "1" for v in values.values()):
            report["ok"] = True
            return report
        if time.monotonic() + poll_interval >= deadline:
            report["ok"] = False
            report["error"] = f"OOBE flags not set within {timeout}s: {values}"
            return report
        time.sleep(poll_interval)


def _vbus_post_flash(
    route: dict, serial: str, adb_path: str, cfg: dict, report: dict,
    boot_stabilize_seconds: int, boot_stabilize_max_wait: int, seq: "list[int]",
    *, verify_version: bool = True,
) -> "tuple[bool, bool, dict, dict]":
    """vbus 刷后阶段，返回 (reenumerated, ok, verify_report, boot_stable_report)。

    每个阶段有自己的硬超时；任一不过 → ok=False，verify_report["error"] 写明阶段。
    不在这里断电：断电属于锁结算（成功与否只在一处决定，信号路径同口径）。
    ``verify_version=false`` 时跳过 prop 版本核验（#4339 / ADR-0063）；开机与 OOBE
    仍必须通过。声明机型路由的刷后机型回读不因关闭版本核验而跳过。
    """
    stages = report.setdefault("stages", {})
    verify_report: dict = {"stage": None}
    boot_stable_report: dict = {"skipped_reason": "not reached"}

    started = time.monotonic()
    booted, last_state = _wait_boot_to_adb(
        serial, adb_path, cfg["boot_timeout_seconds"],
        on_tick=lambda: _emit_progress(seq, stage="vbus-boot-wait"))
    stages["boot_to_adb_seconds"] = round(time.monotonic() - started, 1)
    _emit_progress(seq, stage="vbus-boot", ok=booted)
    if not booted:
        verify_report.update({"stage": "boot_to_adb", "error": (
            f"device did not boot to adb within {cfg['boot_timeout_seconds']}s "
            f"after flash (last state {last_state})")})
        return False, False, verify_report, boot_stable_report

    # v1.3.7 首刷二次重启守卫：OOBE 前先等拓扑稳定，避免初始化重启打断跳过。
    boot_stable_report = _wait_boot_stable(
        serial=serial, adb_path=adb_path,
        stable_seconds=boot_stabilize_seconds,
        max_wait=boot_stabilize_max_wait,
        on_tick=lambda: _emit_progress(seq, stage="boot-stabilize"),
    )

    started = time.monotonic()
    oobe = _vbus_skip_oobe(serial, adb_path, cfg["oobe_timeout_seconds"])
    stages["oobe_seconds"] = round(time.monotonic() - started, 1)
    report["oobe"] = oobe
    _emit_progress(seq, stage="vbus-oobe", ok=bool(oobe.get("ok")))
    if not oobe.get("ok"):
        verify_report.update({"stage": "oobe", "error": oobe.get("error")})
        return True, False, verify_report, boot_stable_report

    if verify_version:
        started = time.monotonic()
        ok, version_report = _verify_after_flash(
            route, serial, adb_path, cfg["verify_timeout_seconds"],
            on_tick=lambda: _emit_progress(seq, stage="verify-wait"),
        )
        stages["verify_seconds"] = round(time.monotonic() - started, 1)
        verify_report.update(version_report)
    else:
        ok = True
        verify_report["skipped_reason"] = "verify_version disabled"
        stages["verify_seconds"] = 0.0

    if ok and route.get("decided_by") == "declared_model":
        # 机型是声明的、不是读出来的：刷后必须回读核对，声明错就判失败。
        actual_model = _adb_getprop("ro.product.model", adb_path, serial)
        verify_report["model"] = {"declared": route.get("model"),
                                  "actual": actual_model}
        if actual_model != route.get("model"):
            ok = False
            verify_report["error"] = (
                f"declared model {route.get('model')!r} != device model "
                f"{actual_model!r} after flash")
    if not ok:
        verify_report["stage"] = "verify"
    _emit_progress(seq, stage="verify", ok=ok)
    return True, ok, verify_report, boot_stable_report


def main() -> None:
    # ① 零设备访问启动自检（任何 getprop / ADB / 主机锁之前）
    ensure_firmware, FirmwareCacheError, api_err = _load_firmware_cache_api()
    if api_err is not None:
        _output(False, error_message=_AGENT_FW_CACHE_UNAVAILABLE)
        return

    args = _step_params()
    serial = os.environ.get("STP_DEVICE_SERIAL", "")
    adb_path = os.environ.get("STP_ADB_PATH", "adb")

    # ── v1.4.0（#3892）：触发方式。缺省 adb_reboot，与 1.3.20 逐项一致 ────
    trigger_mode, trigger_error = _resolve_trigger_mode(args)
    if trigger_error is not None:
        _output(False, error_message=trigger_error)
        return
    vbus = trigger_mode == TRIGGER_VBUS_CYCLE
    vbus_cfg: dict = {}
    if vbus:
        vbus_cfg, vbus_error = _vbus_params(args)
        if vbus_error is not None:
            _output(False, error_message=vbus_error,
                    metrics={"trigger_mode": trigger_mode,
                             "vbus": {"power_actions": [], "isolated": False}})
            return

    # ── v1.2.0：固件目标解析（显式 firmware_dir / 指纹路由）────────
    if vbus and not str(args.get("firmware_dir") or "").strip():
        # 关机设备读不到 ro.product.model：机型必须由步骤参数声明，路由其余
        # 判据（族表 / latest.json / manifest models）不变；刷后再回读核对。
        declared_model = str(args.get("model") or "").strip()
        if not declared_model:
            _output(False, error_message=(
                "vbus_cycle requires firmware_dir or model: the target is "
                "powered off, so its model cannot be read via adb"),
                metrics={"trigger_mode": trigger_mode})
            return
        route, route_error = _resolve_by_fingerprint(
            args, serial, adb_path, model_override=declared_model)
    else:
        route, route_error = _resolve_route(args)
    if route_error is not None or route is None:
        _output(False, error_message=route_error or "route resolution failed",
                **({"metrics": {"trigger_mode": trigger_mode}} if vbus else {}))
        return

    skip_if_current = _as_bool(
        _param_or_env(args, "skip_if_current", "STP_FLASH_SKIP_IF_CURRENT", ""),
        default=True,
    )
    verify_version = _as_bool(
        _param_or_env(args, "verify_version", "STP_FLASH_VERIFY_VERSION", ""),
        default=True,
    )
    if vbus and verify_version and not route.get("version"):
        # ADR-0063 D3（#4339）：开启核验时必须有目标版本；关闭核验不再堵死 vbus。
        _output(False, error_message=(
            "vbus_cycle with verify_version=true requires a target version "
            "(manifest.json version)"),
            metrics={"trigger_mode": trigger_mode, "route": route})
        return

    started_at = time.time()
    # seq 必须先于锁等待定义：锁被占用时第一次 tick 就要打戳，
    # 定义晚了会 NameError(被 _acquire_host_lock 的 except 吞掉 → 不打戳)。
    seq: list[int] = [0]

    # ── v1.2.0：刷前版本比对（同版本 → skipped 收场）────────────────
    # 必须先于 da/scatter 与 flash_tool 校验：skipped 语义是"无事可做"，
    # 不应因刷机工具未部署（flashtool 二进制不进 git，CI/新 worktree 无）
    # 或包内个别文件缺失而失败——真要刷的设备才需要完整的包与工具。
    version_check = _precheck_version(route, serial, adb_path)
    _emit_progress(seq, stage="version-check", result=json.dumps(
        version_check, ensure_ascii=False))
    if skip_if_current and version_check.get("skip"):
        _output(True, skipped=True, metrics={
            "route": route,
            "version_check": version_check,
            "duration_seconds": round(time.time() - started_at, 2),
            **({"trigger_mode": trigger_mode} if vbus else {}),
        })
        return

    generation = route.get("tool_generation") or GENERATION_V5
    da_file = route["da_file"]
    scatter_file = route["scatter_file"]
    flash_xml_file = route.get("flash_xml_file")
    firmware_dir = route["firmware_dir"]
    if generation == GENERATION_V6:
        # V6 的入口物只有一件事：flash.xml（DA 与 scatter 由它内部引用）。
        # 校验对象与命令行实际传的东西保持一致，不去查 flash.xml 里引用的文件
        # 是否存在——那是工具的 XML schema 校验职责（现场日志：「XML schema
        # validation passed!」），脚本重复一遍只会把失败点后挪、不改变结果。
        if not flash_xml_file:
            _output(False, error_message=(
                f"flash_xml_file missing for tool_generation {generation}"),
                metrics={"route": route, "version_check": version_check})
            return
        if not os.path.isfile(flash_xml_file):
            _output(False, error_message=f"flash_xml_file not found: {flash_xml_file}",
                    metrics={"route": route, "version_check": version_check})
            return
    else:
        if not os.path.isfile(da_file):
            _output(False, error_message=f"da_file not found: {da_file}",
                    metrics={"route": route, "version_check": version_check})
            return
        if not os.path.isfile(scatter_file):
            _output(False, error_message=f"scatter_file not found: {scatter_file}",
                    metrics={"route": route, "version_check": version_check})
            return

    if generation == GENERATION_V6:
        tool_dir = _locate_flash_tool_v6_dir(
            args.get("flash_tool_v6_dir"),
            _locate_flash_tool_dir(args.get("flash_tool_dir")),
        )
        dir_error = f"flash_tool_v6_dir not found: {tool_dir}"
    else:
        tool_dir = _locate_flash_tool_dir(args.get("flash_tool_dir"))
        dir_error = f"flash_tool_dir not found: {tool_dir}"
    if not os.path.isdir(tool_dir):
        _output(False, error_message=dir_error,
                metrics={"route": route, "version_check": version_check})
        return
    flash_tool_exe = _pick_flash_tool_exe(tool_dir, generation)
    if not flash_tool_exe:
        _output(False, error_message=(
            f"flash_tool executable not found under {tool_dir} "
            f"(tool_generation {generation})"),
            metrics={"route": route, "version_check": version_check})
        return

    command = args.get("command") or "firmware-upgrade"
    boot_mode = args.get("boot_mode") or "auto"
    try:
        timeout = int(args.get("timeout_seconds", 1200))
    except (TypeError, ValueError):
        timeout = 1200
    try:
        verify_wait = int(args.get("verify_wait_seconds", 300))
    except (TypeError, ValueError):
        verify_wait = 300
    try:
        oobe_timeout = int(args.get("oobe_timeout_seconds", 60))
    except (TypeError, ValueError):
        oobe_timeout = 60
    if not 1 <= oobe_timeout <= _VBUS_STAGE_TIMEOUT_MAX:
        _output(False, error_message=(
            f"oobe_timeout_seconds must be an integer in [1, {_VBUS_STAGE_TIMEOUT_MAX}], "
            f"got {oobe_timeout}"))
        return
    try:
        boot_stabilize_seconds = int(args.get("boot_stabilize_seconds", 20))
    except (TypeError, ValueError):
        boot_stabilize_seconds = 20
    try:
        boot_stabilize_max_wait = int(args.get("boot_stabilize_max_wait", 120))
    except (TypeError, ValueError):
        boot_stabilize_max_wait = 120

    # ── v1.3.0：重试 / 门控 / 预检参数 ──────────────────────────────
    try:
        max_attempts = int(
            _param_or_env(args, "max_attempts", "STP_FLASH_MAX_ATTEMPTS", 2))
    except (TypeError, ValueError):
        max_attempts = 2
    max_attempts = max(1, min(4, max_attempts))  # 上限 4：防手滑打满 host
    try:
        retry_backoff = int(_param_or_env(
            args, "retry_backoff_seconds", "STP_FLASH_RETRY_BACKOFF", 10))
    except (TypeError, ValueError):
        retry_backoff = 10
    retry_backoff = max(0, retry_backoff)
    try:
        pre_reboot_wait = int(args.get("pre_reboot_wait_seconds", 5) or 0)
    except (TypeError, ValueError):
        pre_reboot_wait = 5
    gate_other_mtk = _as_bool(
        _param_or_env(args, "gate_other_mtk", "STP_FLASH_GATE_OTHER_MTK", ""),
        default=True,
    )
    strict_env_check = _as_bool(
        _param_or_env(args, "strict_env_check", "STP_FLASH_STRICT_ENV_CHECK", ""),
        default=False,
    )
    # v1.3.2：缺省/"normal"/空串 → 普通 adb reboot（流经 BROM 窗口）；
    # "bootloader"/"fastboot" 显式选择热重启直达模式。
    reboot_target = str(args.get("reboot_target") or "").strip().lower() or "normal"

    # ── v1.3.20（#3688 run 921）：V6 的三档收紧，V5 一律保持历史行为 ─────
    # 事故：run 921（plan 80 / job 185452）目标 939 在派发时 adb 已不可用
    # （pre_state=no-device），1.3.19 只记一条 skip_reason 就照样起工具"等 USB"；
    # 工具不带 `-p` 时扫的是**所有** MTK 口，而自家初始门控又把 10 个 201c
    # （= 正常 adb 态）邻机口压制到 authorized=0，其中 1-8 重枚举逃逸成
    # 0e8d:2000 preloader —— 工具于是绑了 1-8 并下发 DA（checksum mismatch 而止）。
    # 结论：三处都必须 fail-closed，而不是"让工具自己挑一个"。
    v6_native = generation == GENERATION_V6 and _is_linux()
    # v1.4.1（#3892）：vbus_cycle 下 V5 也带 `-p`（15.93 实测），绑定缺省按「Linux 上的
    # vbus」打开；非 vbus 的 V5 缺省仍为关，行为与 1.4.0 一致。
    binding_native = v6_native or (vbus and _is_linux())
    require_binding = _as_bool(
        _param_or_env(args, "require_port_binding",
                      "STP_FLASH_REQUIRE_PORT_BINDING", ""),
        default=binding_native,
    )
    require_adb_ready = _as_bool(
        _param_or_env(args, "require_adb_ready",
                      "STP_FLASH_REQUIRE_ADB_READY", ""),
        default=v6_native,
    )
    gate_pid_scope = str(
        args.get("gate_pid_scope") or os.environ.get("STP_FLASH_GATE_PID_SCOPE") or ""
    ).strip().lower() or ("brom" if binding_native else "full")
    if vbus and gate_pid_scope != "brom":
        # v1.4.1（复核 #3917 B2）：vbus 只按 brom 口径门控，参数、环境变量和拼错的
        # 值都不能把它改成 full——full 会压制邻机的 201c 正常态（run 921 机制）。
        gate_pid_scope = "brom"
    explicit_port = str(
        args.get("flash_port") or os.environ.get("STP_FLASH_PORT") or ""
    ).strip()
    subprocess_env = _build_subprocess_env(os.path.dirname(flash_tool_exe))

    # ── v1.3.0：环境预检（拿锁前短路，硬失败信息直指修复动作）────────
    need_adb = bool(serial) and (
        bool(args.get("reboot_to_flash", True)) or verify_version)
    env_ok, env_precheck = _precheck_environment(
        flash_tool_exe, adb_path if adb_path else "adb",
        need_adb=need_adb, strict=strict_env_check,
    )
    _emit_progress(seq, stage="precheck", ok=env_ok, result=json.dumps(
        {"warnings": env_precheck["warnings"]}, ensure_ascii=False))
    if not env_ok:
        failed = [it for it in env_precheck["items"] if not it["ok"]]
        _output(False,
                error_message=(
                    "environment precheck failed: "
                    + "; ".join(
                        f"{it['check']}: {it['detail']}" for it in failed)),
                metrics={"route": route, "version_check": version_check,
                         "env_precheck": env_precheck})
        return

    # ── v1.3.20：起刷前必须知道"这次操作的是哪个物理口、设备可不可控" ──
    # 放在抢锁之前：判不出目标就没有理由去占用整台 host 的刷机锁。
    identity: dict = {
        "checked": False,
        "require_port_binding": require_binding,
        "require_adb_ready": require_adb_ready,
        "gate_pid_scope": gate_pid_scope,
        "explicit_port": explicit_port or None,
    }
    identity_port: "str | None" = None
    vbus_report: dict = {}
    v5_stdbuf: "str | None" = None
    if vbus:
        # ADR-0063 D3 第 4、9 条：取锁前确认能切电，且门控目标口只取自槽位
        # （不按 serial 反查——关机设备在 sysfs 里本就没有 serial）。任一不满足
        # 直接失败，且此前没有任何切电动作。
        slot, slot_error = _load_vbus_slot(serial)
        if slot_error is None and not (require_binding and _is_linux()):
            # D3 第 4 条：工具必须用 `-p` 绑定槽位口，绑错口逐行止损也挂在这上面。
            # 关掉绑定（计划传 require_port_binding=false）或不在 Linux 上，等于让工具扫
            # 全部 MTK 口，回到 run 921 的缺口（复核 #3902 comment 6706267244 B2）。
            # v1.4.1：V5 与 V6 一样带 `-p`（ADR-0063 v1.1 D3 第 4 条）。
            slot_error = (
                "vbus_cycle requires port binding (tool on Linux with "
                f"require_port_binding=true; got generation={generation}, "
                f"linux={_is_linux()}, require_port_binding={require_binding}); "
                "refusing to power-cycle without -p")
        if slot_error is None and generation != GENERATION_V6:
            # v1.4.2（PlanRun 1255）：V5 的绑定口回显必须按行到达，节点还在时才核得上。
            # 找不到 stdbuf 就在切电之前失败，不带着块缓冲去刷。
            v5_stdbuf = _shutil_which("stdbuf")
            if v5_stdbuf is None:
                slot_error = (
                    "V5 vbus_cycle needs coreutils `stdbuf` on PATH to line-buffer the "
                    "tool's bound-port echo; not found — refusing vbus_cycle")
            identity["v5_stdbuf"] = v5_stdbuf
        pre_state = _adb_device_state(serial, adb_path)
        identity.update({"checked": True, "port_source": "vbus_slot",
                         "adb_state": pre_state})
        if slot_error is None and not _priv_has_usb_power():
            slot_error = (
                "stp-agent-priv lacks the usb-power capability or its "
                "usb-power/expect-slot marker (wrapper not updated on this "
                "host?); refusing vbus_cycle")
        # 取锁前只做只读探测；`adb reboot -p` 是改变设备状态的动作，挪到锁内
        # 第一次切电之前（ADR-0063 D3 第 5、11 条；复核 #3899 comment 6706217246）。
        needs_adb_poweroff = slot_error is None and pre_state == "device"
        if needs_adb_poweroff:
            # 映射写错时先关的会是另一台：device 态读得到 serial，先核对它确实
            # 在映射槽位上。
            actual_port = _port_for_serial(serial, _SYSFS_USB_BASE)
            identity["port_by_serial"] = actual_port
            if actual_port != slot["gate_port"]:
                slot_error = (
                    f"device {serial} is on USB port {actual_port!r}, not on its "
                    f"mapped slot port {slot['gate_port']!r}; fix "
                    "usb-power-slots.json before vbus_cycle")
        elif slot_error is None and pre_state == "unauthorized":
            # unauthorized：adb 看得见却不能下命令，既关不了机也重启不了，新旧刷机
            # 方式都不可行。平台派发处同样判 device_error 拒绝（ADR-0063 §8 第 4 条，
            # Owner 2026-11-07 裁定）。offline / unknown / no-device 等其它状态进切电
            # 流程，「是否已关机」由下面的槽位口 USB 枚举判定。
            slot_error = (
                f"device {serial} is visible to adb but not controllable "
                f"(state {pre_state}); it can neither be powered off nor "
                "rebooted by command — refusing vbus_cycle")
        if slot_error is None and not needs_adb_poweroff:
            occupant = _vbus_port_powered_on(slot["gate_port"], _SYSFS_USB_BASE)
            identity["port_occupant"] = occupant
            if occupant:
                slot_error = (
                    f"slot port {slot['gate_port']} already has a USB device "
                    f"({occupant}): the device looks powered on; vbus_cycle "
                    "requires it to be powered off")
        if slot_error is None:
            identity_port = slot["gate_port"]
            identity["port"] = identity_port
            vbus_report = {"slot": slot, "power_actions": [],
                           "stages": {}, "isolated": False}
        else:
            identity["error"] = slot_error
        _emit_progress(seq, stage="target-identity",
                       result=json.dumps(identity, ensure_ascii=False))
        if identity.get("error"):
            _output(False, error_message=identity["error"],
                    metrics={"route": route, "version_check": version_check,
                             "env_precheck": env_precheck,
                             "identity": identity,
                             "trigger_mode": trigger_mode,
                             "vbus": {"slot": slot, "power_actions": [],
                                      "stages": {}, "isolated": False},
                             "tool_generation": generation,
                             "duration_seconds":
                                 round(time.time() - started_at, 2)})
            return
    elif require_binding or require_adb_ready:
        if explicit_port and not _PORT_PATH_RE.match(explicit_port):
            identity["error"] = (
                f"flash_port 形态非法：{explicit_port!r}；必须是 sysfs 端口名"
                "（如 1-8 / 1-10 / 1-5.2.3）")
        else:
            identity_port, identity = _resolve_target_identity(
                serial=serial, adb_path=adb_path, explicit_port=explicit_port,
                require_binding=require_binding,
                require_adb_ready=require_adb_ready,
                base=_SYSFS_USB_BASE,
            )
            identity.setdefault("require_port_binding", require_binding)
            identity.setdefault("require_adb_ready", require_adb_ready)
            identity["gate_pid_scope"] = gate_pid_scope
        _emit_progress(seq, stage="target-identity",
                       result=json.dumps(identity, ensure_ascii=False))
        if identity.get("error"):
            _output(False, error_message=identity["error"],
                    metrics={"route": route, "version_check": version_check,
                             "env_precheck": env_precheck,
                             "identity": identity,
                             "tool_generation": generation,
                             "duration_seconds":
                                 round(time.time() - started_at, 2)})
            return

    # #1591：上次 abort/SIGKILL 可能打断 settle——先恢复孤儿门控再抢锁
    orphan_gates = _restore_orphaned_gates()
    if orphan_gates.get("restored") or orphan_gates.get("errors"):
        _emit_progress(
            seq, stage="orphan-gate-restore",
            result=json.dumps(orphan_gates, ensure_ascii=False),
        )

    # ③ 锁外固件缓存准备与封包校验；持 LOCK_SH 覆盖整个刷机生命周期
    allow_nfs = _as_bool(args.get("allow_nfs_direct_fallback"), False)
    allow_bypass = _as_bool(args.get("allow_permit_bypass"), False)
    source_firmware_dir = firmware_dir
    cache_t0 = time.time()
    _fw_cm = ensure_firmware(
        source_firmware_dir,
        profile="mtk",
        progress_callback=lambda **kw: _emit_progress(seq, **kw),
        allow_nfs_direct_fallback=allow_nfs,
        allow_permit_bypass=allow_bypass,
        label=str(route.get("version") or "") or None,
    )
    fw_cache_metrics = None
    _fw_entered = False
    try:
        try:
            fw_cache = _fw_cm.__enter__()
            _fw_entered = True
        except FirmwareCacheError as exc:
            _output(
                False,
                error_message=getattr(exc, "code", None) or str(exc),
                metrics={
                    "route": route,
                    "version_check": version_check,
                    "env_precheck": env_precheck,
                    "trigger_mode": trigger_mode,
                },
            )
            return
        fw_cache_metrics = _firmware_cache_metrics(fw_cache, time.time() - cache_t0)
        local_firmware_dir = str(fw_cache.local_dir)
        da_file = _remap_under_cache(da_file, source_firmware_dir, local_firmware_dir)
        scatter_file = _remap_under_cache(
            scatter_file, source_firmware_dir, local_firmware_dir
        )
        flash_xml_file = _remap_under_cache(
            flash_xml_file, source_firmware_dir, local_firmware_dir
        )
        firmware_dir = local_firmware_dir

        # ④ 持 LOCK_SH 后再取主机刷机排他锁
        try:
            lock_fd = _acquire_host_lock(
                on_wait_tick=lambda waited: _emit_progress(
                    seq, stage="lock-wait", waited_seconds=waited,
                )
            )
        except OSError as exc:
            _output(False, error_message=f"lock setup failed: {exc}",
                    metrics={"route": route, "version_check": version_check,
                             "firmware_cache": fw_cache_metrics})
            return
        lock_acquired_at = time.time()

        # ── v1.3.0：目标口只读反查（必须在 adb reboot 之前；BROM 态无 serial）
        # v1.3.20：目标口优先取身份判定结果；判定已跑过（V6）时不再二次反查，
        # 避免"判定用一个口、门控用另一个口"的两条真相。
        target_port = identity_port
        if target_port is None and _is_linux():
            # 显式传 base：默认参数在定义时绑定，不传就吃不到运行期的基址
            target_port = _port_for_serial(serial, _SYSFS_USB_BASE)
        initial_gate_pids = _BROM_GATE_PIDS if gate_pid_scope == "brom" else None
        gating: dict = {
            "hidden": [],
            "errors": {},
            "skipped_reason": "pending critical section enter",
            "target_port": target_port,
        }
        hidden_ports: list = []
        gating_executed = False

        # require_binding ⇒ 目标口非空：这一点在**抢锁之前**的身份判定里已经是硬
        # 判据（判不出即 fail-closed），这里不再重复检查——在锁内 return 会漏结算。
        bound_port = target_port if require_binding else None
        cmd = _build_flash_argv(
            flash_tool_exe, generation, command, boot_mode,
            da_file=da_file, scatter_file=scatter_file, flash_xml_file=flash_xml_file,
            port=bound_port,
            v5_port=bound_port if vbus else None,
        )
        # v1.4.2：V5 vbus 带槽位口时，工具经 stdbuf 按行输出，并在每次尝试里记录 tty 历史。
        v5_vbus_echo = bool(vbus and bound_port and generation != GENERATION_V6)
        if v5_vbus_echo and v5_stdbuf:
            cmd = _line_buffered_argv(cmd, v5_stdbuf)

        attempts_report: list = []
        aborted_report: "dict | None" = None
        final_output, final_rc = "", None
        final_error: "tuple[str, str] | None" = ("exhausted", "no attempt made")
        verdict_ok = False
        verdict_evidence = ""
        pre_reboot: dict = {"attempted": False, "skip_reason": "not attempted"}

        # ── v1.3.4：锁结算幂等化 + 持锁穿过核验 ────────────────────────────
        # 场景 2 实证（2026-08-26 .66 双机并发）：旧顺序在工具退出后立即释放
        # 锁，而本机手机的看门狗重启发生在锁外——下一任持锁者的工具扫描窗会
        # 撞上这个可捕获态，把新固件刷进错误的手机。改为：成功路径持锁穿过
        # re-enumerate 与 verify（自己的手机稳定后——adb 已回归或确认卡死——
        # 才交出锁）；失败与异常路径立即结算，保持原兜底语义。
        lock_settled = False
        # v1.4.0：vbus 成功收尾前置 True；其余任何路径（失败 / 异常 / 信号）在交出锁
        # 之前都要把本槽位断电（ADR-0063 D3 第 8 条：隔离一台状态不明的设备）。
        vbus_keep_power = False
        # 必须先于 _settle_lock 的任何调用点（含信号处理器）定义。
        vbus_state: dict = {"power_on_at": None, "brom_seen": False, "ctx": None}

        # v1.4.2（ADR-0063 v1.3 D3 第 4 条「信号打断停止流程」，复核 #3924 第 4 轮）：结算按步骤
        # 记完成。信号在任一步中途到达时，处理器里重入的结算从未完成的那一步接着做完，而不是
        # 因为「已开始结算」直接返回（旧闸门 lock_settled 在第一步之前就置位，信号处理器随后
        # 终止进程，隔离与释放锁都没有执行）。步骤本身都可重复执行：重复断电、重复恢复门控无害；
        # 释放锁只做一次（标记在调用之前置位）。
        settle_done: set = set()

        def _settle_step(name: str, fn: "callable") -> None:
            if name in settle_done:
                return
            fn()
            settle_done.add(name)

        def _settle_stop_sampler() -> None:
            ctx = vbus_state.get("ctx")
            if ctx is not None and ctx.get("tty_history") is not None:
                ctx["tty_history"].stop()

        def _settle_isolate() -> None:
            if vbus and not vbus_keep_power and vbus_report.get("power_actions") \
                    and not vbus_state.get("slot_mismatch"):
                # 一次切电都没做过（如锁内复核发现设备在开机态）就不碰供电。
                # 槽位取脚本读到的那一份：映射此后被改写时 wrapper 会拒绝，记为隔离失败，
                # 而不是去断映射里的新槽位。
                isolate = _usb_power(serial, "off", vbus_report["slot"])
                vbus_report["power_actions"].append(dict(isolate, phase="isolate"))
                echo_ok = bool(isolate.get("ok")) and _usb_power_echo_matches(
                    isolate, vbus_report["slot"])
                if isolate.get("ok") and not echo_ok:
                    # 回显的是另一个槽位：本设备没有被隔离（复核 #3902 B3）。
                    vbus_state["slot_mismatch"] = True
                    vbus_report["isolate_echo_mismatch"] = True
                vbus_report["isolated"] = echo_ok

        def _settle_restore() -> None:
            if gating_executed:
                gating["restore"] = _restore_gated({"hidden": hidden_ports}, _SYSFS_USB_BASE)
                _clear_gated_state()
            else:
                gating["restore"] = {"restored": [], "errors": {}}

        def _settle_release() -> None:
            settle_done.add("release")  # 先置位：释放锁不重入
            _release_host_lock(lock_fd)
            _emit_progress(seq, stage="lock-released")

        def _settle_lock() -> None:
            nonlocal lock_settled
            if "release" in settle_done:
                return
            lock_settled = True
            # 复核 #3924 第 4 项：先停采样、冻结记录，再动供电与锁。
            _settle_step("stop-sampler", _settle_stop_sampler)
            _settle_step("isolate", _settle_isolate)
            _settle_step("restore", _settle_restore)
            _settle_step("release", _settle_release)

        def _settle_on_signal(signum: int) -> None:
            # #1025：取消/超时路径唯一会经过的清理点——先结算再死
            _settle_lock()
            _emit_progress(seq, stage="signal-cleanup", signal=signum)

        _install_termination_cleanup(_settle_on_signal)

        # ADR-0065: enter AFTER host lock, BEFORE neighbor USB gating (authorized=0)
        # and BEFORE first irreversible reboot / VBUS power cycle / flashtool write.
        cs_rid: Optional[str] = None
        try:
            cs_rid = _cs_request_enter(
                min_critical_section_seconds=_MIN_CRITICAL_SECTION_SECONDS,
                step_key="flash_firmware",
            )
        except CriticalSectionDenied as exc:
            _settle_lock()
            _output(
                False,
                error_message=f"critical_section_enter_denied:{exc.reason}",
                metrics={
                    "route": route,
                    "version_check": version_check,
                    "env_precheck": env_precheck,
                    "gating": gating,
                    "trigger_mode": trigger_mode,
                    "firmware_cache": fw_cache_metrics,
                },
            )
            return
        _emit_progress(
            seq,
            stage="critical-section-enter",
            granted=cs_rid is not None,
            request_id=cs_rid or "",
        )

        try:
            gating_executed = True
            if gate_other_mtk:
                gating_result = _gate_other_mtk(
                    target_port, base=_SYSFS_USB_BASE, hold_pids=initial_gate_pids,
                )
            else:
                gating_result = {
                    "hidden": [],
                    "errors": {},
                    "skipped_reason": "disabled by params",
                    "target_port": target_port,
                }
            gating.clear()
            gating.update(gating_result)
            _emit_progress(seq, stage="gating", result=json.dumps(
                {"hidden": gating.get("hidden", []),
                 "skipped_reason": gating.get("skipped_reason"),
                 "target_port": gating.get("target_port")},
                ensure_ascii=False))
            hidden_ports[:] = list(gating.get("hidden", []))
            if hidden_ports:
                _persist_gated_ports(hidden_ports)

            for attempt in range(1, max_attempts + 1):
                if vbus and attempt == 1:
                    usbnet_unverified = _as_bool(
                        _param_or_env(args, "usbnet_unverified", "STP_USBNET_RETURN_UNVERIFIED", ""),
                        default=False,
                    )
                    un_ok, un_info, un_err = _vbus_check_usbnet_clear(
                        serial,
                        target_port,
                        adb_path,
                        needs_adb_poweroff=needs_adb_poweroff,
                        usbnet_unverified=usbnet_unverified,
                    )
                    identity["usbnet_precheck"] = un_info
                    vbus_report["stages"]["usbnet_precheck"] = un_info
                    _emit_progress(seq, stage="vbus-usbnet-precheck", ok=un_ok)
                    if not un_ok:
                        attempts_report.append({"attempt": attempt,
                                                "outcome": "vbus-usbnet-residual"})
                        final_error = ("vbus-usbnet-residual", un_err or "usb_net residual check failed")
                        break
                if vbus and attempt == 1 and needs_adb_poweroff:
                    poweroff = _vbus_adb_power_off(
                        serial, adb_path, target_port,
                        vbus_cfg["poweroff_timeout_seconds"], _SYSFS_USB_BASE)
                    identity["adb_poweroff"] = poweroff
                    vbus_report["stages"]["adb_poweroff_seconds"] = poweroff.get("seconds")
                    _emit_progress(seq, stage="vbus-adb-poweroff", ok=bool(poweroff.get("ok")))
                    if not poweroff.get("ok"):
                        attempts_report.append({"attempt": attempt,
                                                "outcome": "vbus-adb-poweroff-failed"})
                        final_error = ("vbus-adb-poweroff", (
                            f"device {serial} did not power off via adb within "
                            f"{vbus_cfg['poweroff_timeout_seconds']}s "
                            f"(last state {poweroff.get('last_state')}, "
                            f"port occupant {poweroff.get('occupant')})"))
                        break
                if vbus and attempt == 1:
                    # 等锁期间设备可能被人开机：切电前在锁内复核一次。
                    occupant = _vbus_port_powered_on(target_port, _SYSFS_USB_BASE)
                    if occupant:
                        attempts_report.append({"attempt": attempt,
                                                "outcome": "vbus-device-powered-on",
                                                "occupant": occupant})
                        final_error = ("vbus-powered-on", (
                            f"slot port {target_port} has a USB device ({occupant}) "
                            "at flash time; device must be powered off"))
                        break
                if vbus:
                    # 每次尝试都从断电起算：上一次尝试可能停在 BROM/DA 半程。
                    vbus_state.update({"power_on_at": None, "brom_seen": False,
                                       "attempt": attempt, "abort": None})
                    off = _usb_power(serial, "off", vbus_report["slot"])
                    vbus_report["power_actions"].append(
                        dict(off, phase="pre-flash", attempt=attempt))
                    _emit_progress(seq, stage="vbus-off", ok=off["ok"],
                                   attempt=attempt)
                    if off.get("slot_refused"):
                        # wrapper 在切电之前发现映射与脚本读到的不一致：本次没有切任何口。
                        attempts_report.append({"attempt": attempt,
                                                "outcome": "vbus-slot-refused"})
                        final_error = ("vbus-slot-mismatch", (
                            "wrapper refused before powering anything: the slot map no "
                            f"longer maps {serial} to {vbus_report['slot']['hub_location']}:"
                            f"{vbus_report['slot']['port']} ({off['tail']})"))
                        break
                    if not off["ok"]:
                        attempts_report.append({"attempt": attempt,
                                                "outcome": "vbus-power-off-failed"})
                        final_error = ("vbus-power",
                                       f"usb-power off failed: {off['tail']}")
                        break
                    # 纵深防御：wrapper 已按 --expect-slot 在切电前比对；回显仍不符说明
                    # wrapper 没有按约定执行，立即停手，不再做任何切电（含隔离）。
                    slot = vbus_report["slot"]
                    echo = off.get("echo") or {}
                    if not _usb_power_echo_matches(off, slot):
                        vbus_state["slot_mismatch"] = True
                        attempts_report.append({"attempt": attempt,
                                                "outcome": "vbus-slot-mismatch",
                                                "echo": echo or None})
                        final_error = ("vbus-slot-mismatch", (
                            f"wrapper powered off slot {echo or '(no echo)'} but the "
                            f"script resolved {slot['hub_location']}:{slot['port']}; "
                            "slot map changed underneath — stopped without further "
                            "power actions"))
                        break
                    settle_started = time.monotonic()
                    time.sleep(vbus_cfg["off_settle_seconds"])
                    vbus_report["stages"]["off_settle_seconds"] = round(
                        time.monotonic() - settle_started, 1)
                if attempt > 1:
                    _emit_progress(seq, stage="retry", attempt=attempt,
                                   total=max_attempts)
                    if retry_backoff > 0:
                        time.sleep(retry_backoff)
                    # 防御性重画门控：上次尝试期间可能有别的手机重启进刷机态
                    # （authorized=0 只对当前实例生效，见 note §Decision.3）
                    # v1.3.20：口径与初始门控一致——V6 不得在这里把邻机的正常 adb 态
                    # (201c) 再压制一遍，那正是 run 921 制造出错刷目标的机制。
                    regate = _gate_other_mtk(target_port, base=_SYSFS_USB_BASE,
                                             hold_pids=initial_gate_pids)
                    for name in regate.get("hidden", []):
                        if name not in hidden_ports:
                            hidden_ports.append(name)
                    if hidden_ports:
                        _persist_gated_ports(hidden_ports)

                # v1.3.3 时序：工具先启动进入 USB 扫描，on_running 回调里再发
                # adb reboot——BROM 窗口只存在于上电最初几秒，观测者必须就位在先
                # （Agent Note Decision 流程图的原序；v1.2.0 遗留的先 reboot 后起
                # 工具顺序真机证伪：工具只能看到窗口过后的普通态枚举）。重试轮里
                # 即使 params 关了 reboot 也照发（设备多半已在 BROM/DA 态，adb
                # 调用会 no-op）。
                do_reboot = bool(args.get("reboot_to_flash", True)) or attempt > 1

                # ── v1.3.8：门控保持 ──────────────────────────────────────
                # 实证（2026-08-30 run 258/259/260，.68）：BROM 幽灵设备
                # （1-7.4.4，serial 空 pid 2000）周期性重枚举——新 USB 实例
                # authorized 回到 1（门控只对当前实例生效），一次性门控被
                # 逃逸；工具扫描/下载期间抓到它，3.3G 固件写进幽灵（BROM
                # 态不变），目标设备空等 → verify mismatch。dmesg 佐证：
                # run 260 目标 BROM 窗口仅 3s（正常重启流程快速经过），而
                # 幽灵 2000 常驻。修复：工具运行期间周期重写非目标刷机态口
                # authorized=0——on_running（reboot 前）一次 + on_percent
                # 每 10s 节流一次，直到下载完成。
                regate_count = 0
                # -inf：首次调用必触发（on_running 就在定义后 ~15s 内到达,
                # 若用当前时刻会把 reboot 前那次关键压制节流掉）
                last_regate_at = float("-inf")

                def _regate() -> None:
                    nonlocal regate_count, last_regate_at, hidden_ports
                    now = time.monotonic()
                    if now - last_regate_at < 10:
                        return
                    last_regate_at = now
                    # v1.3.9：保持阶段只压制 BROM/preloader 态口——201c 正常
                    # 态设备周期 toggle 会制造 udev 风暴,干扰工具捕获目标的
                    # 3 秒 BROM 窗口（run 261 实证:120s S_TIMEOUT）。
                    regate = _gate_other_mtk(target_port, base=_SYSFS_USB_BASE,
                                             hold_pids=_BROM_STAGE_PIDS)
                    for name in regate.get("hidden", []):
                        if name not in hidden_ports:
                            hidden_ports.append(name)
                    if hidden_ports:
                        _persist_gated_ports(hidden_ports)
                    regate_count += 1

                tty_history = _TtyPortHistory() if v5_vbus_echo else None
                # 复核 #3924 第 1 项：每轮一个上下文。回调以缺省参数绑定本轮上下文，上一轮遗留的
                # reader 回调发现上下文已换就不再写任何状态；最终判定只读本轮记下的回显。
                attempt_ctx: dict = {"tty_history": tty_history, "echoes": [], "readers": {}}
                vbus_state["ctx"] = attempt_ctx

                def _abort_on_wrong_port(line: str) -> "str | None":
                    # 第二道闸（`-p` 之外的独立判据）：逐行核工具回显的绑定口。
                    # 只在 require_binding 时才接进工具循环——V5 不经过这条新路径。
                    return _port_mismatch_reason(line, target_port, serial)

                run_kwargs: dict = {}
                if require_binding:
                    run_kwargs["abort_check"] = _abort_on_wrong_port
                if vbus:
                    def _vbus_line_check(line: str, ctx: dict = attempt_ctx) -> "str | None":
                        if vbus_state.get("ctx") is not ctx:
                            return None  # 上一轮遗留的 reader：不改本轮任何状态
                        echo_at = time.monotonic()
                        if _output_caught_brom(line) or re.search(r"\d{1,3}%", line):
                            vbus_state["brom_seen"] = True
                        if not require_binding:
                            return None
                        # v1.4.1：vbus 分支才认 V5 的 com portName 回显（复核 #3917 B3）；
                        # 每行只解析一次，判错口与记已验证用同一结果（复核 #3917 B1-R2）。
                        observed: list = []
                        bound, reason = _check_bound_echo(line, target_port, serial,
                                                          v5_echo=True,
                                                          tty_history=ctx["tty_history"],
                                                          observed=observed)
                        if reason:
                            return reason
                        if bound == target_port:
                            for name, live in observed:
                                ctx["echoes"].append((name, echo_at, live))
                        return None

                    def _vbus_brom_deadline() -> "tuple[str, str] | None":
                        if vbus_state.get("abort"):
                            return vbus_state["abort"]
                        on_at = vbus_state["power_on_at"]
                        if on_at is None or vbus_state["brom_seen"]:
                            return None
                        if time.monotonic() - on_at < vbus_cfg["brom_timeout_seconds"]:
                            return None
                        return ("brom-timeout",
                                f"no BROM capture within "
                                f"{vbus_cfg['brom_timeout_seconds']}s after power-on")

                    run_kwargs["abort_check"] = _vbus_line_check
                    run_kwargs["poll_check"] = _vbus_brom_deadline

                def _fire_reboot_when_tool_ready() -> None:
                    nonlocal pre_reboot
                    _regate()  # v1.3.8：reboot 前再压制一轮（堵重枚举逃逸）
                    if vbus:
                        # 工具已进入 USB 扫描：此刻上电，BROM 窗口落在观测里。
                        time.sleep(pre_reboot_wait)
                        history = (vbus_state.get("ctx") or {}).get("tty_history")
                        if history is not None:
                            # 调用 wrapper 之前开窗：此前本设备没有供电，采到的同名节点属于别的
                            # 设备。调用期间的采样保留（通电可能早于返回，复核 #3924 第 2 轮第 3 项）。
                            history.reset()
                        on = _usb_power(serial, "on", vbus_report["slot"])
                        vbus_report["power_actions"].append(
                            dict(on, phase="trigger", attempt=vbus_state["attempt"]))
                        vbus_state["power_on_at"] = time.monotonic()
                        _emit_progress(seq, stage="vbus-on", ok=on["ok"])
                        # 上电失败或回显另一个槽位：不能让工具继续等，下一秒的 poll_check
                        # 杀工具并终止尝试环（复核 #3902 B3）；工具先于 poll_check 退出时
                        # 由工具返回后的补查终止（B4）。
                        if on["ok"] and not _usb_power_echo_matches(on, vbus_report["slot"]):
                            vbus_state["slot_mismatch"] = True
                            vbus_state["abort"] = ("slot-mismatch", (
                                f"wrapper powered on slot {on.get('echo')} but the script "
                                f"resolved {vbus_report['slot']['hub_location']}:"
                                f"{vbus_report['slot']['port']}; stopped without further "
                                "power actions"))
                        elif not on["ok"]:
                            vbus_state["abort"] = ("vbus-power", (
                                "wrapper refused before powering anything: slot map changed"
                                if on.get("slot_refused")
                                else f"usb-power on failed: {on['tail']}"))
                        return
                    if not do_reboot:
                        return
                    time.sleep(pre_reboot_wait)  # 给工具进入扫描的提前量
                    pre_reboot = _reboot_into_flash_mode(
                        serial=serial,
                        target=reboot_target,
                        adb_path=adb_path,
                        wait_seconds=0,
                    )
                    if pre_reboot.get("attempted"):
                        # reboot 进入 flash 模式本身是一个阶段（#134）
                        _emit_progress(seq, stage="reboot", target=reboot_target)

                attempt_record: dict = {"attempt": attempt}
                if tty_history is not None:
                    run_kwargs["readers_status"] = attempt_ctx["readers"]
                try:
                    if tty_history is not None:
                        # 放进 try：线程起不来按启动失败处理，finally 照常停采样（复核 #3924 第 2 轮第 4 项）。
                        tty_history.start()
                    output, flash_rc = _run_flash_tool_with_progress(
                        cmd,
                        cwd=os.path.dirname(flash_tool_exe),
                        env=subprocess_env,
                        timeout=timeout,
                        on_stage=lambda tok: _emit_progress(seq, stage=tok),
                        on_percent=lambda pct: (
                            _emit_progress(seq, percent=pct),
                            _regate(),
                        ),
                        on_running=_fire_reboot_when_tool_ready,
                        **run_kwargs,
                    )
                    # 工具在第一次 poll_check 之前就退出时，上电那一步写下的 abort
                    # 没被消费：返回后补查一次，按同一分支终止尝试环，不按输出判定
                    # 成败、也不重试（ADR-0063 D3 第 13 条第 2 款；复核 #3902 B4）。
                    if vbus and vbus_state.get("abort"):
                        kind, reason = vbus_state["abort"]
                        raise FlashToolAborted(reason, kind=kind)
                except FlashToolAborted as exc:
                    if exc.kind == "brom-timeout":
                        # 没抓到 BROM：工具已被杀，下一次尝试重新断电再上电。
                        attempt_record.update({"outcome": "brom-timeout",
                                               "reason": exc.reason})
                        attempts_report.append(attempt_record)
                        final_error = ("brom-timeout", exc.reason)
                        continue
                    if exc.kind in ("slot-mismatch", "vbus-power"):
                        # 上电那一步出错：重试只会再切一次电，立即终止尝试环。
                        attempt_record.update({"outcome": f"vbus-{exc.kind}",
                                               "reason": exc.reason})
                        attempts_report.append(attempt_record)
                        final_error = (exc.kind, exc.reason)
                        break
                    # 止损成功：记 attempt 后**立即终止尝试环**——重试只会让工具
                    # 再去找一个非目标口。门控与锁由统一结算路径恢复。
                    attempt_record.update({"outcome": "aborted-port-mismatch",
                                           "reason": exc.reason})
                    attempts_report.append(attempt_record)
                    aborted_report = {"attempt": attempt, "reason": exc.reason}
                    final_error = ("port-mismatch", exc.reason)
                    break
                except subprocess.TimeoutExpired:
                    attempt_record.update({"outcome": "timeout",
                                           "timeout_seconds": timeout})
                    attempts_report.append(attempt_record)
                    final_error = ("timeout",
                                   f"flash_tool timed out after {timeout}s")
                    continue
                except FileNotFoundError as exc:
                    attempts_report.append(
                        {"attempt": attempt, "outcome": "launch-failed"})
                    final_error = (
                        "launch",
                        f"flash_tool not executable ({exc}); chmod +x or check libs")
                    break  # 环境性问题，重试无意义
                except Exception as exc:
                    attempts_report.append(
                        {"attempt": attempt, "outcome": "launch-failed"})
                    final_error = ("launch", f"flash_tool launch failed: {exc}")
                    break
                finally:
                    if tty_history is not None:
                        attempt_record["tty_sampler_stopped"] = tty_history.stop()
                        attempt_record["tty_history"] = tty_history.snapshot()

                unverified = None
                if vbus and require_binding and generation != GENERATION_V6:
                    # v1.4.1（复核 #3917 B1）：V5 vbus 工具退出时始终没有回显过本槽位口，
                    # 就无法证明写的是目标机。按止损处理：不判成功、不重试，结算时断电隔离。
                    # v1.4.2（复核 #3924 第 1、4 项）：采样停止、记录冻结之后按本轮回显重算。
                    unverified = (_final_v5_binding_reason(
                        attempt_ctx["echoes"], tty_history,
                        bool(attempt_record.get("tty_sampler_stopped")), target_port, serial,
                        readers=attempt_ctx["readers"])
                        if tty_history is not None else
                        f"V5 tool exited without a verifiable bound-port echo for target "
                        f"port {target_port!r} (serial={serial}); result not trusted")
                if unverified:
                    reason = unverified
                    attempt_record.update({"outcome": "aborted-port-unverified",
                                           "exit_code": flash_rc, "reason": reason})
                    attempts_report.append(attempt_record)
                    aborted_report = {"attempt": attempt, "reason": reason}
                    final_output, final_rc = output, flash_rc
                    final_error = ("port-unverified", reason)
                    break

                v_ok, v_evidence = _scan_output_for_verdict(output, "")
                attempt_record.update({
                    "outcome": "ok" if v_ok else "verdict-failed",
                    "exit_code": flash_rc,
                    # 两代措辞不同：V5 打「BROM connected」，V6 打「connect brom
                    # successed.」（2026-10-12 真机日志与本机实测一致）。只认 V5 字样
                    # 会让 v6 的每次成功刷机都在 attempts 里留下 caught_brom=false 的
                    # 假诊断——排查时会被引向「没抓到 BROM」这个错误方向。
                    "caught_brom": _output_caught_brom(output),
                    "verdict": v_evidence,
                })
                attempts_report.append(attempt_record)
                if vbus and vbus_state["power_on_at"] is not None:
                    attempt_record["seconds_since_power_on"] = round(
                        time.monotonic() - vbus_state["power_on_at"], 1)
                final_output, final_rc = output, flash_rc
                verdict_ok, verdict_evidence = v_ok, v_evidence
                final_error = None if v_ok else ("verdict", v_evidence)
                if v_ok:
                    break

        except Exception:
            try:
                if cs_rid is not None:
                    _cs_request_exit(cs_rid)
            finally:
                _settle_lock()  # 异常兜底：不能把邻机留在 authorized=0 的隐藏态
            raise

        if not verdict_ok:
            kind, detail = final_error
            try:
                if cs_rid is not None:
                    _cs_request_exit(cs_rid)
            finally:
                _settle_lock()
            # v1.3.14（#1591）：失败后尝试恢复设备态（避免停在 BROM → USB 死态）
            # v1.4.0：vbus 已在结算里断电隔离，adb reboot 对断电设备没有意义。
            if vbus:
                recovery = {"skipped_reason": "vbus_cycle: slot powered off for isolation"}
            else:
                recovery = _attempt_device_recovery(serial, adb_path)
            _output(False,
                    error_message=(
                        f"flash failed after {len(attempts_report)} attempt(s): "
                        f"{detail}"),
                    metrics={"command_argv": cmd,
                             "route": route,
                             "version_check": version_check,
                             "env_precheck": env_precheck,
                             "gating": gating,
                             "target_port": target_port,
                             # v1.3.20：排查"绑错口/目标不可控"必须一眼看到这三项
                             "identity": identity,
                             "port_binding": {"required": require_binding,
                                              "bound_port": bound_port},
                             "aborted": aborted_report,
                             "attempts": attempts_report,
                             "attempt_count": len(attempts_report),
                             "recovery": recovery,
                             "pre_reboot": pre_reboot,
                             "stdout_tail": final_output[-1500:],
                             "trigger_mode": trigger_mode,
                             "critical_section_request_id": cs_rid,
                             **({"vbus": vbus_report} if vbus else {}),
                             "duration_seconds":
                                 round(time.time() - started_at, 2)})
            return

        if vbus:
            # ── v1.4.0：vbus 刷后阶段（锁内，各自独立硬超时，ADR-0063 D3 第 3、7 条）
            # 开机到 ADB → boot 稳定（沿用 v1.3.7 首刷二次重启守卫）→ 跳过 OOBE →
            # 版本核验 → 机型回读。任一不过即失败，结算时断电隔离。
            # 上电之后抛出的任何异常都必须先断电隔离再交出锁（D3 第 8 条；复核 #3902
            # comment 6706267244 B1）：vbus_keep_power 只在整条收尾不抛异常后才置 True。
            try:
                reenumerated, verify_ok, verify_report, boot_stable_report = \
                    _vbus_post_flash(route, serial, adb_path, vbus_cfg, vbus_report,
                                     boot_stabilize_seconds, boot_stabilize_max_wait,
                                     seq, verify_version=verify_version)
                vbus_success = verify_ok and verdict_ok and final_rc == 0
                _emit_progress(seq, stage="done")
            except Exception:
                try:
                    if cs_rid is not None:
                        _cs_request_exit(cs_rid)
                finally:
                    _settle_lock()
                raise
            vbus_keep_power = vbus_success
        else:
            # flash_tool 退出后：等设备重新枚举（最长 60s），期间打戳。
            # 设备没回来**不判失败**——flash 成功但枚举慢是常态，记录字段供诊断。
            reenumerated = _wait_device_back(
                serial=serial,
                adb_path=adb_path,
                timeout=60,
                on_tick=lambda: _emit_progress(seq, stage="re-enumerate"),
            )

            # ── v1.3.7 / v1.4.8：锁内 boot 稳定 → 跳过 OOBE → 版本核验 ────────
            # 与 vbus_cycle 同序：首刷二次重启窗口先在锁内消化，再过 OOBE，最后
            # 才回读版本。OOBE 未收敛则失败且不做核验（避免在 setup wizard 态
            # 误读版本，也避免核验通过后设备再掉到 OOBE 关机）。
            boot_stable_report = _wait_boot_stable(
                serial=serial, adb_path=adb_path,
                stable_seconds=boot_stabilize_seconds,
                max_wait=boot_stabilize_max_wait,
                on_tick=lambda: _emit_progress(seq, stage="boot-stabilize"),
            )
            # boot 稳定超时（ok=False）不判失败——卡死设备不会重启,无窗口可撞。

            oobe_report = _vbus_skip_oobe(serial, adb_path, oobe_timeout)
            _emit_progress(seq, stage="oobe", ok=bool(oobe_report.get("ok")))
            if not oobe_report.get("ok"):
                verify_ok = False
                verify_report = {
                    "stage": "oobe",
                    "error": oobe_report.get("error"),
                    "oobe": oobe_report,
                }
            elif verify_version:
                verify_ok, verify_report = _verify_after_flash(
                    route, serial, adb_path, verify_wait,
                    on_tick=lambda: _emit_progress(seq, stage="verify-wait"),
                )
                verify_report = dict(verify_report)
                verify_report["oobe"] = oobe_report
                _emit_progress(seq, stage="verify", ok=verify_ok)
            else:
                verify_ok = True
                verify_report = {
                    "skipped_reason": "verify_version disabled",
                    "oobe": oobe_report,
                }

            # done 戳必须落在 OOBE/核验**之后**：此前设备还可能再重启一次，
            # 称 done 名不副实，会让按 stage 解析终态的下游误判。
            _emit_progress(seq, stage="done")

        # v1.3.8：门控保持计数并入 gating（诊断：重枚举逃逸被压制的轮次）
        gating["regate_count"] = regate_count

        # Hardware flash + necessary post-burn verify done → best-effort exit.
        # Must not invert an already-successful burn if the exit socket is gone.
        # v1.3.4 核心改动点：核验完成后才结算锁。此刻自己的手机已稳定
        # （adb 回归或确认卡死），下一任持锁者的门控/扫描不会撞上可捕获态。
        try:
            if cs_rid is not None:
                _cs_request_exit(cs_rid)
                _emit_progress(seq, stage="critical-section-exit", request_id=cs_rid)
        finally:
            _settle_lock()

        stdout = final_output
        stderr = ""
        duration = round(time.time() - started_at, 2)
        lock_wait = round(lock_acquired_at - started_at, 2)

        metrics = {
            "duration_seconds": duration,
            "lock_wait_seconds": lock_wait,
            "device_reenumerated": reenumerated,
            "exit_code": final_rc,
            "command_argv": cmd,
            "tool_generation": generation,
            "da_file": da_file,
            "scatter_file": scatter_file,
            "flash_xml_file": flash_xml_file,
            "firmware_dir": firmware_dir,
            "source_firmware_dir": source_firmware_dir,
            "route": route,
            "version_check": version_check,
            "post_flash_verify": verify_report,
            "pre_reboot": pre_reboot,
            "stdout_tail": stdout[-1500:],
            "stderr_tail": stderr[-500:],
            # ── v1.3.0 ──
            "env_precheck": env_precheck,
            "gating": gating,
            "target_port": target_port,
            # v1.3.20：每次刷机都要留下"身份如何确定、工具绑在哪个口"的账
            "identity": identity,
            "port_binding": {"required": require_binding, "bound_port": bound_port},
            "aborted": aborted_report,
            "attempts": attempts_report,
            "attempt_count": len(attempts_report),
            # ── v1.3.7 ──
            "boot_stable": boot_stable_report,
            # ── v1.4.0 ──
            "trigger_mode": trigger_mode,
            # ── v1.4.4 / ADR-0064 D4 ──
            "firmware_cache": fw_cache_metrics,
            # ── v1.4.5 / ADR-0065 ──
            "critical_section_request_id": cs_rid,
        }
        if vbus:
            metrics["vbus"] = vbus_report

        if final_rc != 0:
            _output(False,
                    error_message=f"flash_tool exited {final_rc}: {(stderr or stdout)[:1500]}",
                    metrics=metrics)
            return

        # 判决已在尝试环内得出（verdict_ok / verdict_evidence）；此处仅落账。
        if not verdict_ok:
            _output(False, error_message=f"verdict failed: {verdict_evidence}",
                    metrics=metrics)
            return

        if not verify_ok:
            _output(False,
                    error_message=f"post-flash verify failed: {verify_report.get('error')}",
                    metrics=metrics)
            return

        metrics["verdict"] = verdict_evidence
        _output(True, metrics=metrics)
    finally:
        # 退出 ensure_firmware 上下文：释放条目 LOCK_SH（进程退出由内核兜底）
        if _fw_entered:
            try:
                _fw_cm.__exit__(None, None, None)
            except Exception:
                pass


if __name__ == "__main__":
    main()
