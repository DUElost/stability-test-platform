---
name: ddr-material-classify
description: >-
  用 ADB 只读属性对在线设备做 DDR（运行内存）与闪存（UFS/eMMC）物料成套指纹分类。优先读机型已校准主键：P525 / V552 用 ro.boot.ddr_MR5 加 UFS/eMMC；P535AA 用 ro.boot.mem 加 root 闪存料号（本池 MR5 全空）。触发时机：按内存/闪存物料分池；排查 P525 / V552SA / V552AA / V552AB / P535AA 能否辨别；询问 MR5 / ro.boot.mem / UFS / eMMC 怎么扫。执行者不得把本方法表述为已读出独立 DDR 裸片料号。
---

# DDR + 闪存物料成套指纹分类 SOP

> 经验权威与取舍见
> `docs/notes/process/2026-12-14-p525-ddr-material-fingerprint.md`。
> 校准：2026-12-14 P525AAN V361（UFS）；V552SA / V552AA / V552AB（eMMC）；P535AA（`ro.boot.mem` + 闪存）。

适用条件：目标设备在 Agent host 上 `adb devices` 状态为 `device`；执行者开展按物料分池或核对物料类标。

> 警告：
> - 执行者不得在未先判断机型主键（`ro.boot.ddr_MR5` vs `ro.boot.mem`）与闪存形态（UFS vs eMMC）的情况下套用字段或校准表。
> - 执行者不得把 UFS/eMMC（闪存）料号写成 DDR（运行内存）颗粒料号。
> - 执行者不得只看 DDR 侧或只看闪存侧就宣称「内存物料已分完」——一体式与分离式都必须成套核对。
> - 执行者不得仅凭 MR5 取值个数宣称已分完 Owner 认定的料数；MR5 为空时执行者必须改读 `ro.boot.mem` 等替代主键。
> - 如果 Owner 要求证明 N 款 DDR 裸片不同而 ADB 可见指纹不足 N，执行者必须停止夸大口径并上报（裸片级与封装形态必须另取丝印或 MES）。

## 0. 术语与已校准表

执行者必须区分两套硬件与两种封装：

| 用语 | 是什么 | 不是什么 |
|---|---|---|
| DDR / LPDDR | **运行内存**（RAM），ADB 常见 `ro.boot.ddr_MR5` / `ddrsize` / `ddr_type` | 不是用户存储空间 |
| **UFS** | **Universal Flash Storage**，手机里的**闪存（NAND）接口/器件**，接在存储控制器上；ADB 常见 SCSI `vendor/model`，P535 的 `ro.boot.mem` 串里写 `UFS_128`/`UFS_256` | **不是** DDR；也不是「另一种内存品牌」 |
| eMMC | 上一代嵌入式闪存（相对 UFS 更旧），ADB 常见 mmc `name`/`manfid` | 同样是闪存，不是 DDR |
| 一体式（eMCP / uMCP 等） | DDR 与闪存**同一封装/同一 BOM 料号**出货，厂商成套绑定 | 执行者不得只拆 DDR 或只拆闪存当「整料」 |
| 分离式 | DDR 芯片与闪存芯片**分开贴装**，理论上可交叉搭配 | 执行者仍建议成套记录；任一侧变化都可能是不同物料组合 |
| 成套指纹 | **DDR 侧信号 + 闪存侧信号**（或机型已合并的 `ro.boot.mem` 加闪存料号） | 单看 MR5 或单看 eMMC/UFS model 都不够 |

| 字段 | 含义 |
|---|---|
| MR5 | `getprop ro.boot.ddr_MR5`（P535AA 全空，无法用作主键） |
| `ro.boot.mem` | MTK 已把「厂商 + LPDDR + 容量 + UFS/eMMC + 闪存容量」收成一串（P535AA 粗档主键） |
| UFS 指纹 | `/sys/block/sda/device/{vendor,model}` 或 `/sys/bus/scsi/devices/*/vendor` + `model`（无 root 时可能不可读） |
| eMMC 指纹 | `/sys/block/mmcblk0/device/{name,manfid}` 或 `/sys/class/mmc_host/mmc0/mmc*/name` + `manfid`（P535 shell 常 Permission denied） |

### 0.1 P525 V361（UFS，`0008NX26C3000*`）

| 类标 | MR5 | ufs_vendor | ufs_model |
|---|---|---|---|
| A | `0xAA` | `MICRON` | `MT128GAXAU2U22` |
| B | `0xAA` | `MICRON` | `MT128GASAO4U21` |
| C | `0x6` | `SKhynix` | `H9HQ15AFAMADAR` |
| D | `0x6` | `SKhynix` | `H9HQ15AFAMBDAR` |

单看 MR5 只有 2 值；执行者划分四类时必须加 UFS `model`。

### 0.2 V552SA（eMMC，LPDDR4X 4GB）

| MR5 | product（控制面） | emmc_name | emmc_manfid |
|---|---|---|---|
| `0x6` | `MLD-LX3-Movi` | `AKG12A` | `0x0000ab` |
| `0x13` | `MLD-LX3-Entel` | `AKC11X` | `0x0000ab` |

本池执行者**可以**仅用 MR5 二分，并用 Movi/Entel `product` 与 eMMC `name` 交叉校验。

### 0.2b V552AA（eMMC，LPDDR3 4GB）— **不是 UFS**

与 V552SA/AB 同族闪存形态：**仅 eMMC**，无 `/sys/block/sda`，不适用 UFS `model`。`ro.boot.mem` 为空；类标使用 `(MR5, eMMC name[, ddr_vendor/emmc_vendor])`。

2026-12-14 在线抽测（`JS2622830*` 同前缀 5 台 + `ADDYNX*` 2 台）：

| 批次 | MR5 | ddr_vendor | emmc name | emmc_vendor prop | 备注 |
|---|---|---|---|---|---|
| `JS2622830*` | `0x1` | `KMRH60014M_B614` | `RH64MB` | 同左（一体式料号同串） | host 15.14 |
| `ADDYNX6616*` | `0x1` | `EG01-KMRH60-005` | `RH64AB` | 空 | host 15.16 |

执行者读取 eMMC sysfs 时建议先执行 `adb root`。控制面「禁调」指 Agent host `health=UNSCHEDULABLE`，与物料指纹无关。

### 0.3 V552AB（eMMC，LPDDR3 3GB）— **三料**

Owner 口径为三款内存物料。单看 MR5 只有 2 值；执行者划分三类时必须加 eMMC `name`：

| 类标 | MR5 | emmc_name | emmc_manfid | 约台数（2026-12-14） |
|---|---|---|---|---|
| A | `0x1` | `GP6BMB` | `0x000015` | 40 |
| B | `0x1` | `RC1BMB` | `0x000015` | 34 |
| C | `0x6` | `hC8aP>` | `0x000090` | 20 |

同为 `0x1` 的 A/B：`ddr_type`/`ddrsize`/`ddr_freq_step`/`ddr_rank_cnt` 全同，`ddr_vendor=NA`；仅 eMMC `name`（及 `fwrev`/`cid`）可分。C 另有 `ddr_vendor=EG01-H9HP52-003`。

JEDEC 阅读辅助：`0x1` Samsung；`0x6` SK Hynix；`0x13` / `0xAA` 以现场表为准。

### 0.4 P535AA（MTK NX2/NX3）— **`ro.boot.mem` 粗档不足，必须加闪存料号**

本池 **`ro.boot.ddr_MR5` 全空**。`ro.boot.mem` 只是粗档（厂商+LPDDR+容量+UFS/eMMC+闪存容量）；**同一 `ro.boot.mem` 下仍可能有 1/2/3 供（不同 UFS `model` / eMMC `name`）**。

采集要点：

1. 无 root 时读取 `ro.boot.mem` + `ro.boot.ddrsize`（仅能得粗档）。
2. 对 debuggable 机型执行 `adb root`（普通 shell 读闪存 sysfs 会 `Permission denied`）。
3. 读 UFS `/sys/block/sda/device/{vendor,model,rev}` 或 eMMC `/sys/block/mmcblk0/device/{name,manfid,fwrev}`。
4. 类标记为 `(ro.boot.mem, flash_vendor/name, flash_model/manfid)`。

2026-12-14 root 复扫（可读闪存 255/280）：**3 个 `ro.boot.mem` 粗档为多供**：

| `ro.boot.mem` | 闪存侧（root） | 台数 |
|---|---|---|
| `SAMSUNG_LPDDR4X_8_UFS_128` | UFS `SAMSUNG` / `KM8V8001JM-B813` | 32 |
| 同上 | UFS `SAMSUNG` / `KM8V9001JM-B813` | 31 |
| 同上 | UFS `SAMSUNG` / `KM8V7001JA-B813` | 3 |
| `SAMSUNG_LPDDR4X_6_UFS_128` | UFS `SAMSUNG` / `KM2V8001CM-B707` | 27 |
| 同上 | UFS `SAMSUNG` / `KM2L9001CM-B518` | 9 |
| `SAMSUNG_LPDDR4X_6_EMMC_128` | eMMC `3V6CMB` / manfid `0x15` | 41 |
| 同上 | eMMC `3V6CBB` / manfid `0x15` | 9 |
| `HYNIX_LPDDR4X_6_UFS_128` | UFS `SKhynix` / `H9HQ16AECMMDAR` | 37（单供） |
| `HYNIX_LPDDR4X_6_EMMC_128` | eMMC `hDEaP3` / `0x90` | 41（单供） |
| `SAMSUNG_LPDDR4X_8_UFS_256` | UFS `SAMSUNG` / `KM8F9001JM-B813` | 14（单供） |
| `HYNIX_LPDDR4X_8_UFS_256` | UFS `SKhynix` / `H9HQ21AFAMADAR` | 11（单供） |

无 root 时执行者不得宣称「同 `ro.boot.mem` = 同物料」。一体式/分离式与 DDR 裸片多供：ADB 无法判定（无 MR5）。

## 1. 前置检查

> 警告：连接 Agent host 时，执行者不得在对话、日志或仓库文件中打印 SSH 口令或敏感清单内容。

按顺序执行以下步骤：

1. 在控制面设备列表或 `GET /api/v1/devices` 中核对目标设备的 `project_key` 与所属机型池（P525、V552SA、V552AA、V552AB、P535AA 或其它）。
2. 如果目标机型不在 §0 已校准池内，停止套用上表类标，改先抽样读取全量 DDR 与闪存属性并扩充校准表。
3. 从控制面设备列表导出目标 Agent host 清单，通过本机 `/home/debian13/hosts.ini` 配合 Ansible（或已验证 SSH）连接目标 Agent host。
4. 在目标 Agent host 上运行 `adb devices`，核对目标串号状态为 `device`（控制面处于 `BUSY`/`ONLINE` 时均可以只读扫指纹，以 `adb devices` 为准）。

## 2. 判断主键并读取

> 警告：在 `while read` 循环中调用 `adb shell` 时，执行者必须附加 `</dev/null`，否则标准输入中的后续串号列表会被 `adb` 吞掉，导致漏扫。

按顺序执行以下步骤：

1. 同时读取 `ro.boot.mem` 与 `ro.boot.ddr_MR5`：
   `adb -s <serial> shell 'printf "%s\t%s\n" "$(getprop ro.boot.mem)" "$(getprop ro.boot.ddr_MR5)"' </dev/null`
2. 如果 `project_key=P535AA`，或 `ro.boot.ddr_MR5` 为空且 `ro.boot.mem` 非空，以 `ro.boot.mem` 作为 DDR 侧粗档主键并继续执行步骤 3–6；否则以 `ro.boot.ddr_MR5` 作为 DDR 侧主键（其中 `V552SA` 执行者可以仅用 MR5 二分，再按步骤 3–5 交叉核验）。
3. 如果需要读取受权限保护的闪存 sysfs（例如 `P535AA` 或 `V552AA` 报 `Permission denied`）且目标为 debuggable 设备，执行 `adb -s <serial> root </dev/null` 并等待设备恢复 `device` 状态。
   预期：`adb -s <serial> shell id </dev/null` 返回 `uid=0(root)`。
4. 探测存储形态：在设备内检查 `/sys/block/sda`（或 `/sys/bus/scsi/devices/*/vendor` 非空）判定 UFS；否则检查 `/sys/block/mmcblk0` 判定 eMMC。
5. 读取闪存侧指纹：UFS 读取首个非空 `vendor` 与 `model`（`/sys/block/sda/device/{vendor,model}` 或 `/sys/bus/scsi/devices/*/{vendor,model}`）；eMMC 读取 `name` 与 `manfid`（`/sys/block/mmcblk0/device/{name,manfid}` 或 `/sys/class/mmc_host/mmc0/mmc*/{name,manfid}`）。如果仍无权限，记录为 `flash_unreadable`，执行者不得臆造。
6. 将成套指纹与 §0 对应已校准表匹配；如果不在表中，标记为 `OTHER`，执行者不得强行归类。

## 3. 批量扫描

按顺序执行以下步骤：

1. 按 Agent host 拆分串号列表，通过 Ansible `copy` 下发串号列表与只读扫描脚本，再用 `shell` 执行。
2. 汇总各 Agent host 输出为单份 TSV，至少包含列 `serial, mr5, mem, storage_kind, flash_name, flash_id`。
3. 统计各物料类标台数、输出每类 serial 列表与 `OTHER` / `flash_unreadable` 清单，并对比控制面台账列出缺失设备。

## 4. 分池

> 警告：
> - 执行者必须保证不同物料类标的设备集合互斥，不得把同一台设备同时划入两个专项池。
> - 当某类标可用设备不足目标配额时，执行者必须先报告 Owner，不得跨类借机凑数。

按顺序执行以下步骤：

1. 校验各物料类标 serial 集合的交集为空。
   预期：任意两类 serial 列表交集行数为 `0`。
2. 核对各物料类标可用设备数是否满足 Owner 目标配额；如果不足，停止建单并向 Owner 报告缺口。
3. 将通过核验的分类名单交给 `stability-plan-launch` 流程建单开跑（本 skill 只负责分类名单，不创建 Plan 或 PlanRun）。

## 5. 误判速查

| 现象 | 处置 |
|---|---|
| V552 扫不到 UFS | 预期（eMMC）；改读 mmc `name`/`manfid` |
| V552SA MR5 与 Movi/Entel 对齐 | 预期；执行者可以用 MR5 或 `product` 交叉校验 |
| V552AB 只按 MR5 分成 2 池 | 错误；本池是三料，执行者必须按 `(MR5, emmc_name)` 分 A/B/C |
| V552AB 同为 `0x1` 但 eMMC 名不同 | 预期：A=`GP6BMB` vs B=`RC1BMB`，DDR prop 其余字段相同 |
| P535AA 去读 MR5 / 套 P525 表 | 错误；本池 MR5 全空 |
| P535 只按 `ro.boot.mem` 分池 | 不够；同 `ro.boot.mem` 可有多 UFS `model` / eMMC `name`（1/2/3 供） |
| P535 闪存 sysfs Permission denied | 预期（普通 shell）；先执行 `adb root` 再读 `vendor`/`model` 或 `name`/`manfid` |
| 把 UFS 说成「另一种 DDR/内存」 | 错误；UFS 是闪存接口/器件，必须与 LPDDR 成套看 |
| 只扫 eMMC 或只扫 MR5 就报「内存料分完」 | 错误；一体式/分离式都必须 DDR + 闪存成套核对 |
| 控制面 `BUSY` 但 adb `device` | 执行者可以只读扫指纹；开跑仍受租约约束 |
