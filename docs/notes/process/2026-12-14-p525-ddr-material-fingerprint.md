# ADB 内存/闪存物料指纹分类（P525 / V552 / P535）

Status: implemented
Class: process

检索词：DDR 物料、内存物料、一体式、分离式、eMCP、uMCP、ro.boot.ddr_MR5、ro.boot.mem、UFS、eMMC、manfid、物料分类、P525AAN、V552SA、V552AB、P535AA、HONOR V361、MLD_NX2、MLD_NX3

## Decision

用 ADB 只读属性对在线设备做 **DDR + 闪存成套** 物料指纹分类，供按类分池开专项。

### 先分清三件事

1. **DDR / LPDDR** = 运行内存（RAM）。`ddr_MR5` / `ddrsize` 只描述这一侧。
2. **UFS / eMMC** = **闪存（用户存储 NAND）** 的两种接口/器件形态。
   - **UFS**（Universal Flash Storage）是闪存，**不是** DDR，也不是「第三种内存品牌」。
   - **eMMC** 是上一代闪存；与 UFS 互斥出现在同一存储位上（一台机通常二选一）。
3. **一体式 vs 分离式**（BOM 封装）：
   - **一体式**（常见 eMCP / uMCP）：DDR 与闪存同一封装出货，料号本身就是成套；只读 DDR 或只读闪存都会漏掉半边。
   - **分离式**：两颗芯片分开贴，可交叉搭配；分池时仍必须两侧都记，否则「同 DDR 厂商、不同闪存」或反过来会并成假一类。

因此：**不得只看 eMMC/UFS，也不得只看 DDR**。ADB 分类的默认产物是成套指纹；一体式/分离式在 ADB 上往往分不清封装形态，只能靠成套信号逼近 BOM，丝印/MES 才能定封装类型。

### 主键按机型分支（不得默认只用 MR5）

| 池 | 主键 | 补强字段 |
|---|---|---|
| P525AAN V361 | `ro.boot.ddr_MR5` + UFS `vendor/model` | MR5 alone 不足四类；闪存侧是 UFS |
| V552SA | `ro.boot.ddr_MR5`（可单独二分） | eMMC name 与 product 对齐 |
| V552AB | `ro.boot.ddr_MR5` + eMMC `name` | 三料；MR5 alone 只有 2 值 |
| P535AA | **`ro.boot.mem` + 闪存料号（需 `adb root`）** | mem 只是粗档；同 mem 可有多 UFS model / eMMC name；**MR5 全空** |

**通用口径**：

1. 先同时读 `ro.boot.mem` 与 `ro.boot.ddr_MR5`，再选主键；MR5 空不得当「无物料差异」。
2. 需要闪存补强时：UFS 读 SCSI `vendor/model`；eMMC 读 `name/manfid`；Permission denied 则标 `flash_unreadable`。
3. 报告里必须写清「DDR 侧 / 闪存侧（UFS 或 eMMC）」；不得用「内存」一词混指 RAM 与存储。
4. 该方法区分的是 **ADB 可见成套指纹**，**不是**已证明的「N 款独立 DDR 裸片」或「已判定一体/分离封装」。裸片与封装形态必须另取丝印 / MES。

可执行 SOP：`.claude/skills/ddr-material-classify/SKILL.md`。

### 池 1：P525AAN V361（`0008NX26C3000*`，2026-12-14，在线 192）

MR5 alone 只有 `0x6` / `0xAA`；四类靠 **MR5 + UFS model**：

| 类 | 种子 Host | MR5 | UFS vendor | UFS model | 约台数 |
|---|---|---|---|---|---|
| A | 15.79 | `0xAA` | MICRON | `MT128GAXAU2U22` | 47 |
| B | 15.42 | `0xAA` | MICRON | `MT128GASAO4U21` | 47 |
| C | 15.64 | `0x6` | SKhynix | `H9HQ15AFAMADAR` | 51 |
| D | 15.58 | `0x6` | SKhynix | `H9HQ15AFAMBDAR` | 47 |

### 池 2：V552SA / V552AB（2026-12-14，adb `device` 153 台）

机型为 eMMC，无 UFS SCSI 节点。

**V552SA**（57；控制面多为 `BUSY`，adb 仍为 `device`；LPDDR4X / 4GB）— **两料，仅 MR5 即可**：

| MR5 | 约台数 | 控制面 product | eMMC name | eMMC manfid |
|---|---|---|---|---|
| `0x6` | 29 | `MLD-LX3-Movi` | `AKG12A` | `0x0000ab` |
| `0x13` | 28 | `MLD-LX3-Entel` | `AKC11X` | `0x0000ab` |

本池 MR5 与 product（Movi/Entel）及 eMMC name **一一对应**。

**V552AB**（96；LPDDR3 / 3GB）— **三料**（Owner 确认；与 P525 同构：MR5 alone 不足）：

| 类 | MR5 | eMMC name | eMMC manfid | 约台数 | 备注 |
|---|---|---|---|---|---|
| A | `0x1` | `GP6BMB` | `0x000015` | 40 | Samsung 侧；`ddr_vendor=NA` |
| B | `0x1` | `RC1BMB` | `0x000015` | 34 | 与 A 的 DDR prop 全同，仅 eMMC 名可分 |
| C | `0x6` | `hC8aP>` | `0x000090` | 20 | `ddr_vendor=EG01-H9HP52-003` |

另有 2 台 eMMC name 空，标 `OTHER`，不得强行归类。
深度抽测（A=`AVSJNX6B****0281` / B=`…116` / C=`…201`）：A/B 的
`ddr_type`/`ddrsize`/`ddr_freq_step`/`ddr_rank_cnt` 完全一致，纯 DDR prop 无法拆第三料。

### 池 3：P535AA（2026-12-14）

**结论：不能只看 `ro.boot.mem`。** mem 是粗档；同串下已实测出多供（不同闪存料号）。
**`ro.boot.ddr_MR5` 全空**；shell 读闪存 sysfs 常 Permission denied，需 **`adb root`** 后再读。

无 root 时仅能分 7 档 mem；**root 后细分为 ≥11 档**（3 个 mem 为多供）：

| `ro.boot.mem`（粗） | 闪存 vendor/name | 闪存 model/manfid | 台数（root 可读） |
|---|---|---|---|
| `SAMSUNG_LPDDR4X_8_UFS_128` | SAMSUNG | `KM8V8001JM-B813` | 32 |
| 同上 | SAMSUNG | `KM8V9001JM-B813` | 31 |
| 同上 | SAMSUNG | `KM8V7001JA-B813` | 3 |
| `SAMSUNG_LPDDR4X_6_UFS_128` | SAMSUNG | `KM2V8001CM-B707` | 27 |
| 同上 | SAMSUNG | `KM2L9001CM-B518` | 9 |
| `SAMSUNG_LPDDR4X_6_EMMC_128` | `3V6CMB` | manfid `0x000015` | 41 |
| 同上 | `3V6CBB` | manfid `0x000015` | 9 |
| `HYNIX_LPDDR4X_6_UFS_128` | SKhynix | `H9HQ16AECMMDAR` | 37 |
| `HYNIX_LPDDR4X_6_EMMC_128` | `hDEaP3` | `0x000090` | 41 |
| `SAMSUNG_LPDDR4X_8_UFS_256` | SAMSUNG | `KM8F9001JM-B813` | 14 |
| `HYNIX_LPDDR4X_8_UFS_256` | SKhynix | `H9HQ21AFAMADAR` | 11 |

同档 getprop（含 `ufs_gear`/`ufs_lane`/`ddrsize`）无额外区分度。DDR 裸片 1/2/3 供与一体/分离封装：ADB 仍不可证，需丝印/MES。

涉及文件：

- `.claude/skills/ddr-material-classify/SKILL.md`
- `docs/notes/process/2026-12-14-p525-ddr-material-fingerprint.md`（本 note）
- `tools/dev/check-internal-ip-leak.py`（`SAFE_TOKENS` 逐 token 放行 6 个公开原厂 UFS 器件型号，两份文档本体保持受扫描覆盖）
- `tests/test_internal_ip_leak_allowlist.py`（回归校验公开料号放行与真实序列号/IP 仍拦截）

## Alternatives

1. **只记对话 /tmp 扫描结果**：放弃。会话与 `/tmp` 会丢；后续无法用 `doc_search` / skill 召回。
2. **P525 方法原样套到 V552 / P535**：放弃。V552 无 UFS SCSI；P535 无 MR5，主键是 `ro.boot.mem`。
3. **把指纹固化进控制面设备字段**：延后。已覆盖 P525 + V552 + P535，升格前须产品确认「DDR 裸片 vs 成套」口径。
4. **仅用 `ro.boot.ddrsize` / `ddr_type`**：放弃。同项目内容量/类型常同质或粒度不足。

## Verification

- P525：2026-12-14 对 `0008NX` 扫 MR5+UFS；C3000 在线 192 台落入 A–D；Plan `#384`–`#395` 按类分池。
- V552：2026-12-14 对 `project_key=V552SA|V552AB` 且 adb `device` 的 153 台扫 MR5+eMMC；
  AB 三料计数与上表一致（2 台 name 空 → OTHER）；三类代表机 deep getprop 已核。
- P535AA：2026-12-14 先扫 mem（7 粗档）；再 `adb root` 读闪存，255 台可读，
  证实 `SAMSUNG_*_8_UFS_128` / `*_6_UFS_128` / `*_6_EMMC_128` 同 mem 多 model（1/2/3 供）；
  同档其它 getprop 无方差；MR5 全空。
- 2027-01-02 补提 PR 复核：修正 `SKILL.md` §2.1 中 P535AA 跳过闪存读取的步骤矛盾、补齐 ADR-0059 写作约定（警告前置、规则句执行者与强度词、检查步骤查法）、对代表机串号脱敏，并在 `tools/dev/check-internal-ip-leak.py` 中逐 token 放行 6 个公开原厂 UFS 器件型号；经 `check:quick`、`check-internal-ip-leak.py --self-test/--check` 与 `tests/test_internal_ip_leak_allowlist.py` 校验。

## Revisit

- 新项目必须先判主键（MR5 vs `ro.boot.mem`）与闪存形态（UFS vs eMMC），不得套错表。
- 分池与对外表述必须成套（DDR + 闪存）；Owner 若已标明一体式/分离式，报告中必须点名，ADB 不得擅自断言封装形态。
- V552AB 分池必须按三料 `(MR5, emmc_name)`，不得只按 MR5 二分。
- P535AA 分池必须按 `(ro.boot.mem, 闪存 model/name)`；只按 mem 七档会把多供并成一类。
  读闪存必须先 `adb root`；不得用 MR5。
- 若 Owner 要裸片级证明（丝印/MES）而不仅是成套指纹，必须停用「已分 N 款 DDR 裸片」表述。
- 误称「UFS=内存」或「只扫 eMMC=已分内存料」一律视为口径错误，需回改。
