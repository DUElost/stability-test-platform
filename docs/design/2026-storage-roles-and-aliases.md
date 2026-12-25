# 存储与部署角色：统一语义（别称对照）

- **状态**：Living（2026-12-21：控制面现 15.200；中心存储现网 15.4。2026-11-22：同步 ADR-0064 Accepted v1.0，登记 Agent host `firmware_cache/` 与 §4.4 hard mount 复议记录；B8 G0-b 已完成，见 2026-11-04 部署计划）
- **目的**：角色、别称、env、IP 一一对应；冲突时以本文 + 代码为准
- **关联**：ADR-0025、[方案 C 存储](./2026-plan-c-storage-and-access.md)、[#205](https://github.com/DUElost/stability-test-platform/issues/205)（健康页双目标，切盘前冻结）

正文只用**推荐名**。口头/旧文档里的别称见各表「合法别称」。

---

## 1. 九个角色

| # | 推荐名 | 一句话 |
|---|--------|--------|
| 1 | **设备** | Android 被测机 |
| 2 | **Agent host** | 跑 Agent 的 Linux 机（约 20 台） |
| 3 | **控制面** | FastAPI / Dashboard / SAQ，生产现 **15.200** |
| 4 | **中心存储（CIFS / NFS）** | 日志分享盘：`devices/`、`dedup/`、`jira/`、`_meta/`，以及 G6 登记的 `evidence/`；分发内容与 `jobs/` 属于控制面根 |
| 5 | **PG** | 业务库（元数据，不是日志文件） |
| 6 | **Redis** | 仅 SAQ broker（+ 可选 SocketIO adapter） |
| 7 | **扫描工具** | `start_log_scan.py`（Agent scan + 控制面 merge） |
| 8 | **JIRA** | 下游消费者；STP 只往中心存储 `jira/` 放路径 |
| 9 | **监控** | Prometheus + 控制面健康页等 |

**CIFS = NFS = 中心存储（角色 4）**。不是控制面，不是健康页，不是两台机器。`STP_AEE_NFS_ROOT` 指日志分享；历史脚本键 `STP_NFS_ROOT` 镜像控制面根，键名不表示挂载协议（B8 G0-a）。

**文件服务器 / File Server** = 控制面 admin **共享存储健康页**（`/storage`），不是一台机器、不是角色 4。

日志根主键是 **`STP_AEE_NFS_ROOT`**（#289 的 CIFS/WATCHER 弃用别名仍已删除）。
控制面根是 **`STP_CONTROL_PLANE_STORAGE_ROOT`**，未设置时回落到日志根。
控制面必须显式设置脚本扫描根 **`STP_SCRIPT_ROOT`**。控制面不得用 `STP_NFS_ROOT/scripts` 代替脚本扫描根。

---

### 1.1 中心存储内部角色（ADR-0053 已被 ADR-0062 取代，待实施）

> 2026-11-02：[ADR-0062](../adr/ADR-0062-device-log-dedup-before-upload.md) Accepted 并取代 ADR-0053。目标改为上送前按问题选代表，中心按主文件夹 / SN / 事件目录存放代表证据（ADR-0062 D9 第 6 条）；下文的 blob、manifest 与引用 GC 模型不再实施，保留为历史记录。日志消费者创建可写工作区时，必须按 ADR-0062 D10 第 4 条隔离证据。

[ADR-0053 v0.2](../adr/ADR-0053-center-storage-event-dedup.md) 于 2026-09-25 Accepted：
中心存储内部区分不可变文件 blob、版本化事件 manifest 和可再生的 scan/extract/Jira 工作区；
PG 保存 DLE 观察、内容引用与使用保活，Redis 不保存这些事实。内容对象独立于首次上传 run，
工作区可写且不共享证据 inode。共享根仍是同一存储角色，CAS 不要求引入新存储服务。

Phase A–D 尚未实施；对象根的具体布局随实施定义。本文 `devices/{run}/` 等路径是当前实现坐标，
不能据此要求目标保留每 run 的完整物理副本，也不能直接用 run 目录删除代替目标引用 GC。

## 2. 当前部署 vs 目标

依据 [#3800 切盘方案 v1.2](https://github.com/DUElost/stability-test-platform/issues/3800#issuecomment-6572427631)
的 2026-11-02 规划快照：当前日志、分发内容与 Job 日志同在 `/mnt/stp-aee`。
G0-a 只实现解析与配置，下面的目标布局由 G0-b 在 Owner 在场时切换。

| 根 | 切盘后位置 | 内容 | env |
|---|---|---|---|
| 日志根 | 15.4 新挂载点（方案示例 `/mnt/stp-log`） | `devices/`、`dedup/`、`jira/`、`_meta/`、B8 的 `evidence/` | `STP_AEE_NFS_ROOT` |
| 控制面根 | 控制面本机原地 `/mnt/stp-aee`，Agent 继续挂载现有 NFS | 固件、脚本包、工具、`apk-repo/`、`resources/`、`sleep/`、`power-cycle/`、`gpu/`、`mtbf/`、`jobs/` | `STP_CONTROL_PLANE_STORAGE_ROOT` |
| 只读旧日志根 | 原地 `/mnt/stp-aee` | 已结束 run 的 `devices/`、`dedup/`、`jira/`、`_meta/` | `STP_LEGACY_LOG_STORAGE_ROOT` |

旧日志不迁移。只读旧日志根只扩充下载校验范围，写入、上传目标、retention 都不选择它。
族的根归属以 `backend/storage_families.py` 为唯一来源，消费方不得自带归属清单。
G6 登记 `evidence/` 时沿用日志根。

---

## 3. 中心存储的两种写法（不是两个角色）

角色 4 只有一台分享 / 一块逻辑盘，两种坐标：

| 推荐名 | 类型 | 例子（当前过渡） | 谁用 |
|--------|------|------------------|------|
| **分享身份（UNC）** | 网络身份 | `//192.0.2.4/jxtinno/sonic_tinno/stp` | fstab / `mount`；程序**不读** |
| **共享根（挂载点）** | 本机路径 | `/mnt/nfs/aee_events`、`/home/android/aee-nfs` | `STP_AEE_NFS_ROOT` |

20 台 Agent + 控制面的挂载路径字符串可以不同，必须指向**同一个 UNC**。  
G0-b 按切盘方案创建日志新挂载点；控制面根与旧日志保持原地。

---

## 4. 别称对照（按角色）

### 4.1 设备

| 推荐名 | 合法别称 | 不要当成 |
|--------|----------|----------|
| 设备 | Android、被测机、`device`、`serial` / `device_serial`、`device_id` | `host_id`、Agent IP |
| SoC | `MTK` / `UNISOC` / `QCOM` / `UNKNOWN`（#73） | Agent host 机型 |

`/data/aee_exp`、`db_history` 是**设备本地**路径，不是 Agent HDD，也不是 CIFS。

### 4.2 Agent host

| 推荐名 | 合法别称 | 不要当成 |
|--------|----------|----------|
| Agent host | Agent、执行平面、Linux host、`host`、`host_id`、`android@<ip>`、`/opt/stability-test-agent` | 控制面、`debian13` |
| Agent SSD | `logs/runs/{job_id}/`、运行日志唯一副本 | CIFS |
| Agent 固件缓存（[ADR-0064](../adr/ADR-0064-host-firmware-cache-and-transfer-pacing.md)） | `STP_FIRMWARE_CACHE_DIR`（默认 `{AGENT_INSTALL_DIR}/firmware_cache`）、`STP_FIRMWARE_CACHE_FALLBACK_DIR`（异盘本地溢出，兼容纯 HDD 主机） | 中心存储 `firmware/`、`/var/tmp/stp_flash`（待退役） |
| Agent HDD | L1、`STP_AEE_LOCAL_ROOT`、`aee-local`、`/mnt/hdd/aee_events` | `STP_AEE_NFS_ROOT`（那是 CIFS 挂载点） |
| LocalDB | `agent_state.db` | PG |

### 4.3 控制面

| 推荐名 | 合法别称 | 不要当成 |
|--------|----------|----------|
| 控制面 | 控制平面、backend、FastAPI、**15.200**（旧称 8.202） | CIFS / 中心存储 |
| Dashboard | React、前端 | 整台控制面机 / CIFS |
| `.env.backend` | 生产唯一 env 源 | `backend/.env`（本地开发覆盖） |
| `logs/console` | `STP_RUN_CONSOLE_LOG_ROOT`、RunConsole | `/tmp`、CIFS |
| `merge_result/` | 控制面本机 merge 缓存 | CIFS `jira/` 最终件 |

### 4.4 中心存储（CIFS / NFS）

**Agent 侧挂载的两个语义（#2321，工作站内已权衡，改动需重新裁决）：**

1. **挂载源语法**：NFS 源必须是 `<host>:<export>`，IPv6 字面量写作 **`[addr]:/path`**。
   控制面从站点入口派生服务端主机（`agent_installer.nfs_server_from_api_url`）时**保留方括号**
   ——`urlsplit().hostname` 会剥掉它，拼出 `2001:db8::1:/srv/...` 是冒号歧义，挂载必然失败，
   且现象与「网络真的不通」不可区分。
2. **hard mount（默认，未加 `soft/timeo/retrans`）**：控制面分享断线时，触碰该路径的 Agent
   线程进入**不可中断睡眠**——`STP_AEE_NFS_ROOT` 是 AEE reconciler / 事件上传 / dedup 的落点，
   而 `nofail,_netdev` 只解决开机顺序、不解决运行期断线；恢复只能等对端回来或强杀进程。
   **维持 hard 的理由**：站点内网同机房、可用性由 NFS 侧保证；改 soft 的代价是断线以 `EIO`
   暴露，而 Agent 侧对 `EIO` 的处理路径未经验证（改成 soft 之前必须先有那条处理链的验证）。
   复议触发：出现「控制面/NFS 侧非计划断线导致 Agent 线程挂死」的现场实例。
   **2026-11-20 复议记录（#4054 / [ADR-0064](../adr/ADR-0064-host-firmware-cache-and-transfer-pacing.md) Accepted v1.0 D5）**：2026-11-18 控制面磁盘 I/O 饱和期间，多台 Agent 出现 NFS 子进程卡死在 `rpc_wait_bit_killabl`（>18 分钟）并伴随心跳停止上送；直读 `heartbeat_thread._tick()` 确认心跳主线程中 `check_mounts` 对 NFS 挂载点执行同步 `ismount`/`exists` 探测（唯一同步触达 NFS 的路径），命中上述复议触发器。裁决**维持 `hard` mount 不变**（避免未经验证的 `EIO` 传播到事件上送链），改为在 Agent 侧将心跳挂载判定迁至非阻塞 `/proc/self/mountinfo` + 独立后台探针线程，隔离非本地文件系统拥塞对心跳与租约续期的连坐。

| 推荐名 | 合法别称 | 不要当成 |
|--------|----------|----------|
| 中心存储 | **CIFS**、**NFS**、中心日志服务器、L2、归档盘、sonic_tinno、`jxtinno` | 控制面、健康页 |
| 15.4 / 15.4 CIFS | 中心存储现网主机 | 控制面 |
| `STP_AEE_NFS_ROOT` | 共享根主键（键名带 NFS，指向的就是中心存储挂载点） | `STP_FILE_SERVER_ADDRESS` |
| `STP_NFS_ROOT` | Agent 上 hot-update 与 PipelineEngine 镜像控制面根（旧脚本 env）；控制面根未设置时回落日志根。控制面本机同名值不下发；脚本扫描用 `STP_SCRIPT_ROOT` | 独立脚本盘 |
| `STP_AGENT_NFS_ROOT` | **已停用**（不再映射） | 第三块盘 |

日志根子目录（角色 4 的内容，不是角色）：`devices/`、`dedup/`、`jira/{plan_run_id}/`、
`_meta/{plan_run_id}/{host_id}.json`（#2188 D 步写侧登记分片：Agent 写、控制面读，与 run 同生命周期，
由 run 级 retention 一并清；设计见
[2026-09-17-2188-dstep-manifest-design](../notes/architecture/2026-09-17-2188-dstep-manifest-design.md)）。

控制面根子目录包括 `jobs/{job_id}/`、
`mtbf/{project}/`（MTBF 清单/全局参数 + `results/{run_dir}__job{job_id}__{serial}.json`（`mtbf_finish` v1.5.0+ 稳定身份，缺维度省略对应段）；
控制面写配置、Agent 写 `results/`，见 [P0 设计 §4.4](../design/2026-08-mtbf-p0-runner-design.md)）、`tools/`（外部工具，ADR-0033）：
**现态**为 `tools/{name}/` 下的版本化源码目录，由 Agent 经路径 env 配置调用（展锐三工具族，
legacy 例外，见 ADR-0033 v1.2 §5.4）；**终态（已触发、待实现）**为
`tools/{name}/{version}/` 的 `.tar.gz` + sha256 校验（§5.4 条件 4·多站点已触发，见同节）。
**2026-09-22 评估**：§5.4 **已触发**（条件 4），包存储可排期——见
[`2026-09-22-adr0033-package-store-multisite-trigger.md`](../notes/architecture/2026-09-22-adr0033-package-store-multisite-trigger.md)
与实现跟踪 [#3075](https://github.com/DUElost/stability-test-platform/issues/3075)
（2026-09-20「未触发」快照仍保留作历史）。

### 4.5 PG / Redis

| 推荐名 | 合法别称 | 不要当成 |
|--------|----------|----------|
| PG | `DATABASE_URL`、生产库 **`stp`** | 日志文件；Compose **`stp_dev`** |
| Redis | `REDIS_URL`、SAQ broker | 业务数据、日志 |

### 4.6 扫描工具

| 推荐名 | 合法别称 | 说明 |
|--------|----------|------|
| 扫描工具 | `start_log_scan.py`、Start-Log-Scan、AEE_TNE、`-m 0` | Agent 上 **scan**；控制面上 **merge** |
| `STP_BACKEND_DEDUP_SCAN_PYTHON` / `_SCRIPT` | **仅控制面** | merge/scan 工具解释器与 `start_log_scan.py` 路径（`services/dedup_scan.py`）；#518 起不再回落无前缀键 |
| ~~`STP_DEDUP_SCAN_PYTHON` / `STP_DEDUP_SCAN_SCRIPT`~~ | **已移除**（#3075 收口） | 原 Agent 侧 scan 工具路径；改由 `STP_DEDUP_SCAN_PACKAGE_REF` + `tools_cache` 解析（角色分离口径见 [`01-execution-pipeline.md`](./01-execution-pipeline.md) §8.3） |
| `STP_DEDUP_SCAN_PACKAGE_REF` | **仅 Agent** | Start-Log-Scan 包引用（唯一配置通道） |
| `STP_AGENT_DEDUP_SCAN_PACKAGE_REF` | **仅控制面** | hot-update 写成 Agent 无前缀 `STP_DEDUP_SCAN_PACKAGE_REF` |
| `dedup/` | 中心存储上的目录 | ≠ 扫描工具 ≠ SAQ 整条链 |

推荐：工具叫**扫描工具**，目录叫 **`dedup/`**，SAQ 叫 **归档链**（scan→upload→merge→extract）。

### 4.7 JIRA

| 推荐名 | 合法别称 | 不要当成 |
|--------|----------|----------|
| JIRA | 提单、归档-3、extract、`jira/{plan_run_id}/` | 整块 CIFS；JIRA 服务进程 |

### 4.8 监控 / 共享存储健康页

| 推荐名 | 合法别称 | 说明 |
|--------|----------|------|
| 共享存储健康页 | 文件服务器、File Server、`/storage`、`FileServerPage`、`GET /api/v1/stats/file-server` | 控制面 admin UI，**盯** CIFS + 控制面负载 |
| `STP_FILE_SERVER_ADDRESS` | 健康页上**控制面**展示 IP | **不是** UNC，不是挂载点，不是 CIFS |
| Prometheus | `/metrics`、`STP_PROMETHEUS_URL`、`job=file-server` | 现刮控制面；中心存储另刮 15.4 |

健康页已按 [#205](https://github.com/DUElost/stability-test-platform/issues/205) 分源：左栏控制面 15.200，右栏中心存储 15.4。

---

## 5. 错绑速查

| 别称 | 常被当成 | 实际 |
|------|----------|------|
| 8.202 | 现网控制面 | 旧控制面地址（现网控制面 15.200） |
| 15.200 | 中心存储 | 控制面（现网） |
| 15.4 | 控制面 | 中心存储（现网） |
| 9.4 | Agent 网段 | CIFS **候选机** |
| NFS / CIFS | 两种协议、两台机器 | **都是中心存储（同一角色、同一台分享）** |
| `STP_NFS_ROOT` | 独立脚本盘 | 镜像控制面根（未设置时回落日志根）；CP 拿它拼 `/scripts` 是误用 |
| 文件服务器 | 中心存储 | 健康页 |
| `STP_FILE_SERVER_ADDRESS` | CIFS 根 | 健康页控制面 IP |
| `STP_DEDUP_SCAN_*` | 全球唯一路径 | 控制面 merge 一套 + Agent scan 一套 |
| HDD / CIFS / 15.4 | 互相替换 | HDD = Agent 第一落点；CIFS = 中心存储 |

---

## 6. env 与角色（程序真正读写）

| 键 | 角色 | 类型 |
|----|------|------|
| `API_URL` | Agent → 控制面 | URL |
| `STP_FILE_SERVER_ADDRESS` | 健康页 → 控制面展示 IP | IP（现 15.200） |
| `STP_AEE_LOCAL_ROOT` | Agent HDD | 本机路径 |
| `STP_AEE_NFS_ROOT` | **中心存储** 挂载点（主键） | 本机路径；控制面与 Agent 指向同一 UNC |
| `STP_AEE_CIFS_ROOT` / `STP_WATCHER_NFS_BASE_DIR` | 已删除（#289）——只认 `STP_AEE_NFS_ROOT` | 同盘路径或留空 |
| `STP_NFS_ROOT` | Agent 脚本 env 镜像控制面根；CP 本机同名值不下发 | 本机路径 |
| `STP_CONTROL_PLANE_STORAGE_ROOT` | 控制面根；未设置时回落 `STP_AEE_NFS_ROOT` | 本机路径，控制面与 Agent 同值 |
| `STP_LEGACY_LOG_STORAGE_ROOT` | 只读旧日志根；未设置不增加下载候选 | 本机路径，写入与清理不使用 |
| ~~`STP_DEDUP_SCAN_PYTHON` / `STP_DEDUP_SCAN_SCRIPT`~~ | 已移除（#3075 收口） | 控制面 = merge（`STP_BACKEND_DEDUP_SCAN_*`）；Agent = 包引用 `STP_DEDUP_SCAN_PACKAGE_REF` |
| `STP_DEDUP_SCAN_PACKAGE_REF` | 控制面持有的 **Agent 侧** Start-Log-Scan 包引用 | hot-update 源键 `STP_AGENT_DEDUP_SCAN_PACKAGE_REF` |
| `STP_AEE_SHARE_ADDRESS` / `_UNC` | 健康页 B 栏中心存储机；现网已设 | CIFS 机 IP / UNC |

`batch_hot_update` 只推 env，**不会**改 fstab。迁 CIFS 必须 remount。

---

## 7. 共享存储健康页（切盘后，#205）

页永远挂在控制面。CIFS 迁离控制面后拆成：

| 栏 | 盯谁 | 要点 |
|----|------|------|
| A | 控制面 15.200 | CPU/内存/本机是否已 **客户端挂载** CIFS；`STP_FILE_SERVER_ADDRESS` 跟随控制面 IP |
| B | 中心存储（CIFS）15.4 | 容量 + **服务端**分享；须刮存储机 Prometheus |
| C | Agent 挂载合规 | 心跳 `mount_status`，挂在 B 下 |
| D | 各 host 设备日志盘（#273） | 心跳 `extra.disk_usage_aee`（`STP_AEE_LOCAL_ROOT` 所在文件系统）；`device_log_disks` 汇总 + ≥90% warning / ≥95% critical 告警，与 HddSpill 触发口径一致 |

过渡期未设 `STP_AEE_SHARE_ADDRESS` 时 A/B 可同源，并标明「CIFS 与控制面同机」。

设备日志盘与 `/hosts` 页的系统盘（`disk_usage('/')`）语义不同：前者是 Agent AEE/日志
落盘（如 `/mnt/hdd`、`/home/android/aee-local`），水位直接影响 HddSpill 与
PRUNE_LOCAL 可用余量；后者是 Linux 系统盘。两处数据分别来自心跳
`disk_usage_aee` 与系统盘字段，不混用。

---

## 8. 修订

| 日期 | 变更 |
|------|------|
| 2026-12-21 | 控制面现网地址改为 15.200；中心存储现网 UNC 在 15.4 |
| 2026-11-22 | 同步 ADR-0064（Accepted v1.0，经 U0 六轮复核通过与 Owner 裁决）：§4.2 登记 Agent 固件缓存角色（兼容 SSD/HDD 任意本地盘）；§4.4 记录 #4054 命中 hard mount 复议触发器与心跳非阻塞隔离裁决；同步顶栏 G0-b 已完成状态 |
| 2026-11-02 | B8 G0-a：日志根与控制面根分离；旧日志只读下载；`STP_NFS_ROOT` 镜像控制面根。合入不等于 G0-b 切盘 |
| 2026-09-25 | 同步 ADR-0053 v0.2 Accepted：内容对象、观察引用、派生工作区职责分离；实施尚未开始 |
| 2026-08-09 | 初版：九角色 + CIFS=中心存储 + 健康页≠CIFS + 8.202 过渡 / 15.4·9.4 目标 + #205 |
| 2026-09-16 | §4.4 补 Agent 侧挂载的两个语义（#2321）：**IPv6 源保留方括号**（`urlsplit().hostname` 会剥掉 → 冒号歧义，挂载必失败且与「网络不通」不可区分）；**hard mount 语义记录在案**（维持 hard 的理由 + 复议触发），此前仓库无任何权衡记录 |
| 2026-08-09 | 口头 **NFS = 中心存储**（与 CIFS 同角色）；`STP_NFS_ROOT` 仅作历史键名，不简称「NFS」 |
| 2026-08-20 | 健康页 §7 增 D 栏：各 host 设备日志盘水位展示（#273） |
| 2026-08-09 | 锁死 **NFS = CIFS = 中心存储**（同一台分享）。`STP_NFS_ROOT` 不是第二种 NFS，是同角色键的误用（CP 脚本默认根） |
| 2026-08-09 | 落地：HDD 不再回落中心存储；挂载点只认 `STP_AEE_NFS_ROOT`（WATCHER/CIFS 别名一层）；强制 `STP_SCRIPT_ROOT`；停 `STP_AGENT_NFS_ROOT` |
| 2026-08-09 | 活文档/UI/docstring 对齐：overview §6、健康页副标题、env 注释、上送路径注释；ADR 历史正文仍靠 Living 注记 |
