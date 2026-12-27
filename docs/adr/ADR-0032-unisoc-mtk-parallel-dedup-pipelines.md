# ADR-0032：展锐与 MTK 并列日志链路（Watcher 实时 + 归档 dedup）（#463 / #73）

- 状态：**Accepted**（v1.3：D11 控制面 UNISOC merge 从 `scan_result.py -d` 修订为已发布 Scan-Result-GT `2026.12.01+` 的 `scan_result.py -merge_files_list <listfile>`（`-d` 要求 `{version}/{device}/` 目录树，在平铺 `*_org.xls` 副本上实测 `RC=1` 失败），#4280，2026-12-01；v1.2：废止 UNISOC 控制面 merge 复用 MTK `-merge_files_list`，UNISOC 必须走 Scan-Result-GT 自有控制面 merge 链（含 `CURRENT` 分区），#4280，2026-11-30；v1.1：D8 增补展锐 inotifyd 实时唤醒层（opt-in 默认关），#1998，2026-09-19；v1.0：DLE 终态语义两平台同构裁决入 §D10，#463，2026-09-19；v0.9：平台路由收口 R1–R4 已裁决并实施 2026-09-15，R3 条件裁决由 v0.8 的 B3 通过**达成**——该 R3 结论已由 v1.2 废止；v0.8：B3 spike 已执行，D3 转已验证——该结论已由 v1.2 废止；P1 编码已合入 main 2026-08-31）
- 优先级：P1
- 目标里程碑：M7（方案 C 下补齐展锐 **实时信号 + 终态 dedup** 双覆盖面）
- 日期：2026-08-31
- 决策者：平台研发组
- 标签：UNISOC, MTK, dedup, scan, merge, watcher, toolkit, #73, #463, #220
- 背景：[`TOOLKIT_INTEGRATION_FEASIBILITY_2026-08-26.md`](../reviews/TOOLKIT_INTEGRATION_FEASIBILITY_2026-08-26.md) §2.4；Agent Note [`2026-08-31-unisoc-toolkit-73-463-alignment.md`](../notes/architecture/2026-08-31-unisoc-toolkit-73-463-alignment.md)

## 修订记录

| 版本 | 日期 | 变更 |
|------|------|------|
| v0.1–v0.4.1 | 2026-08-31 | 评审迭代（见 git 历史） |
| v0.5 | 2026-08-31 | 范围扩展：Watcher 实时层 + 统一路由；重议 #220 |
| v0.6 | 2026-08-31 | **Accepted**：B1 路径分区 + 双 merge；D3/D4/D7/D8/B5 终裁 |
| v0.7 | 2026-09-04 | P1 编码已合入 main（`922049d2`/`2368228f`，2026-08-31）；剩余 Z258 真机验收与 B3 spike 不阻塞落地记录 |
| v0.8 | 2026-09-15 | **B3 spike 已执行**（§B3）：五项验收实测通过，D3「UNISOC 复用 MTK merge 工具」由断言转为**已验证**；第 1 项精确化为「列数同构、两列命名有差异且被工具归一」；未覆盖平台侧发布路径记入 Revisit |
| v0.9 | 2026-09-15 | **平台路由收口**（§D9 / #2192）：R1 完备性单位由 host 改为 **(host, platform) 期望集**，B1 旧函数名同步为 `scan_completeness`；R2 逐平台 merge 结果落 `run_context.merge_platforms`；R3「同一 merge 工具」的条件裁决由 **v0.8（B3 通过）达成**——D3 维持；R4 未支持态与死接口收口（**a1** 删 `PlatformCollector.detect()` / **b1** 控制面派生 `has_collection_impl` / **b3** Agent 留痕）。**注**：v0.8 已被 B3 占用，平台路由修订故取 v0.9，不挤占已发布版本 |
| v1.0 | 2026-09-19 | **DLE 终态语义两平台同构裁决**（§D10 / #463）：`ARCHIVED` 判定对 MTK/UNISOC **同义同判**（同一 extract 归档链，无平台分支）；否决「上送即归档」（语义分叉）；实现层残余差异（输入来源 / 上送触发源 / 表头归一）登记于契约文档，不构成状态机差异 |
| v1.1 | 2026-09-19 | **D8 增补：展锐 inotifyd 实时唤醒层**（§D8 / #1998 P2 实时性，opt-in **默认关**）：开启且平台=UNISOC 时 watcher 以 UNIVIEW 分类订阅 uniview 根（`required_categories` 随之换 `["UNIVIEW"]`，否则 MTK AEE 类必败 → watcher 恒不创建）；inotifyd 事件**只作 `reconciler.wake()` 唤醒**（绕过 batch 5s 聚合），信号/DLE 仍由 reconciler 独占产出（无双写）；唤醒带最小间隔地板（默认 2s，未真机校准）。**采纳前置 = 真机探测清单**（inotifyd 在位 / 目录可读性 / mask / 写盘时序，见 #1998），探测通过前不启用 |
| v1.2 | 2026-11-30 | **废止 UNISOC 控制面 merge 复用 MTK 工具**（§D11 / #4280，Owner 裁决）：D3 的「控制面同一 merge 工具」、D7 的「控制面同一 `-merge_files_list`」、v0.8 §B3 的「同一工具成立」结论与 v0.9 R3 的「条件达成、D3 维持」结论全部废止；B3 实测只保留为「MTK 工具能消费 15 列输入并产出 xls」的历史证据，不得再作为 UNISOC 问题归并等价的证据。新增 D11：UNISOC 控制面 merge 必须走 Scan-Result-GT 自有链；`CURRENT` 分区的调用形态按当时已发布的 `scan_result.py -d` 暂定（后由 v1.3 修订），`stp.issue_match_*` 对 `CURRENT` 的扩展记为后续切片；MTK 的 merge 工具、命令与路径不变 |
| v1.3 | 2026-12-01 | **修订 D11 UNISOC 控制面 CLI 为 `scan_result.py -merge_files_list <listfile>`**（#4280）：生产实测证明 `scan_result.py -d` 要求 `{version}/{device}/` 问题包目录树，在控制面平铺 `*_org.xls` 副本上退出码为 `1`（`RC=1`）；`DUElost/automation-toolkit#37` 已在 `Scan-Result-GT`（`2026.12.01`）新增互不兼容 `-d` 的 `-merge_files_list <listfile>`（可选 `-o <output_dir>`）入口。修订 D11 第 3 条、落地动作与 Revisit：控制面 UNISOC merge 必须写 UTF-8 临时清单并调用已发布 `Scan-Result-GT` 的 `scan_result.py -merge_files_list <listfile> -o <output_dir>`，不得再调用 `scan_result.py -d` 也不得调用 MTK `start_log_scan -merge_files_list` |

## 背景

1. **覆盖面空白**：生产 **279 台 UNISOC**（Z2581 223 + Z2582 56）。#220 下展锐不进 MTK Reconciler；终态 dedup 仅 MTK `start_log_scan -m 0`。Watcher 与归档两层均缺展锐等价能力。
2. **混平台 host**：30 台 ONLINE host 中 **6 台 MTK+UNISOC 共存**；路由键 **`device.platform`**，per-device 双轨并存。
3. **工具链**（`/mnt/automation-toolkit/python-tools/`，与 MTK **不可混用**）：`scan_log_gt.py`（uniview 主信号）→ `scan_result.py`（15 列 `aeeexp`）。
4. **平台缺口**：`UnisocPlatformCollector` 为 stub；`ScanRunner`/`dedup_scan` 无 UNISOC 分支。

> **术语**：「采集阶段/汇总阶段」= toolkit 位次；「落地批次 P1/P2」= 工程排期。

## 决策

### D0：统一平台路由（Watcher + 归档）

PlanRun 活跃期间按 **`device.platform`** 路由；两层 **共享路由键、不共享工具**。混平台 host **per-device** 双轨。**P1 验收**：Watcher + 归档 **一并交付**。

### D1：两条并列流水线，禁止交叉混用

| 平台 | 归档·采集 | 归档·汇总 | Watcher·信号源 | Watcher·入口 |
|------|-----------|-----------|----------------|--------------|
| MTK | `start_log_scan -m 0` | `run_dedup_org` + merge | `/data/aee_exp`、ZZ_INTERNAL | AEE Reconciler + inotifyd |
| UNISOC | `scan_log_gt -m sprd` | `scan_result.py` + Scan-Result-GT 自有 merge（D11） | uniview + dropbox/ylog | `UnisocPlatformCollector` + UNISOC Reconciler（D8） |

**禁止**：跨平台混工具；未分流 `*_org.xls` 进同一 merge 输入集；展锐走 MTK AEE Reconciler。

**上送命名**：`{host_id}_*_org.xls` 必填；禁止裸 `Result_*_MonkeyAEE_SPRD_*` 上送。

### D2：两层职责（一并交付）

| 层 | MTK | UNISOC |
|----|-----|--------|
| Watcher | ADR-0028 Reconciler 链 | D8 + B5 |
| 归档 | `ScanRunner` + `dedup_scan` | D4 并列 runner + B1 分流 merge |

### B1：混平台 PlanRun / merge（**已裁定**）

**原则**：不同平台 **互不干预**——各自输入集、各自 merge、各自产物；产品面 **一张总表**（UI 合并展示，后端分平台 artifact）。

**裁定**：**路径分区 (iii) + 每平台一次 merge (ii)**，组合不变量：

| 对象 | 路径 |
|------|------|
| scan 上送 | `dedup/{run_id}/mtk/{host_id}_*.xls`；`dedup/{run_id}/unisoc/{host_id}_*.xls` |
| merge 发布 | `dedup/{run_id}/merge/mtk/`；`dedup/{run_id}/merge/unisoc/` |
| 产物区分手段 | **路径分区**（主）；`{host_id}_` 前缀（归因，保留） |

**实现约束**：

- `build_merge_argv` / `_load_org_files_for_merge` 按 `mtk`/`unisoc` 子目录分别收集输入。
- `find_fresh_merge_output_dir` / `_publish_merge_to_center` 扩展为 **每平台各注册/发布一次**，不得只保留 mtime 最大者。
- `scan_completeness(run_id, expected)`（**v0.9** 取代 `count_hosts_with_scan_artifacts`）：完备性单位为 **(host, platform) 对**，期望集由 `load_expected_scan_platforms` 自 PlanRun 设备表派生，无设备证据的 host 不产生期望；语义仍为 MTK/UNISOC **分区各自判定**后分别触发 merge。旧实现 `require_platforms=DEDUP_PLATFORMS` 等价于「每 host 双平台齐」，与 B1 不符——纯 MTK / 纯 UNISOC host 永不完备。
- 逐平台 merge 结果（`ok` / `skipped_failed` / `no_input`）落 `run_context.merge_platforms`（**v0.9**，纯增量记录；`run_merge_all_platforms_sync` 返回字符串与控制流不变，记录失败不影响 merge 结论）。
- 前端：watcher-summary / 终态报表 **一张总表**，数据按 platform 分桶聚合（见 B5）。

### D3：环境键与 fleet 键（**已裁定**）

| 角色 | MTK | UNISOC |
|------|-----|--------|
| Agent 归档采集 | ~~`STP_DEDUP_SCAN_PYTHON` / `STP_DEDUP_SCAN_SCRIPT`~~（已移除，#3075 收口改走 `STP_DEDUP_SCAN_PACKAGE_REF`） | ~~`STP_UNISOC_LOG_SCAN_PYTHON` / `STP_UNISOC_LOG_SCAN_SCRIPT`~~（已移除，ADR-0051 Phase 4b 改走 `STP_UNISOC_LOG_SCAN_PACKAGE_REF`） |
| Agent 归档汇总 | `run_dedup_org`（同脚本） | ~~`STP_UNISOC_SCAN_RESULT_PYTHON` / `STP_UNISOC_SCAN_RESULT_SCRIPT`~~（已移除，ADR-0051 Phase 4b 改走 `STP_UNISOC_SCAN_RESULT_PACKAGE_REF`） |
| Agent Watcher | 内置于 Agent | **(w1) 内置于 Agent**，**不**另设外置 Watcher 脚本 env 键 |
| 控制面 merge | `STP_BACKEND_DEDUP_SCAN_*` | Scan-Result-GT 自有 merge 链（D11）；不得使用 `STP_BACKEND_DEDUP_SCAN_*`；输入按 B1 子目录 |
| fleet `-side` | `STP_DEDUP_SCAN_TAG` | **裁定 A：与 MTK 共用** `STP_DEDUP_SCAN_TAG`（factory/shanghai 逻辑不变） |

> 历史注释（ADR-0051 Phase 4b）：原 `STP_AGENT_UNISOC_*` / `STP_UNISOC_*` 四组路径源键与代理键及 `AGENT_PATH_ENV_KEYS` 校验已移除，统一走 `STP_AGENT_UNISOC_*_PACKAGE_REF` → `STP_UNISOC_*_PACKAGE_REF` 包面解析。hot-update 仅映射 `STP_AGENT_UNISOC_*_PACKAGE_REF` 源键到 Agent 无前缀 `STP_UNISOC_*_PACKAGE_REF`（非路径键，不进 `AGENT_PATH_ENV_KEYS`）；执行者不得将展锐包引用写入 MTK 键。

**v0.9（R3 条件裁决已达成）**：平台路由修订提案曾将「同一 merge 工具」由断言降级为**待验证假设**并绑定条件裁决——B3 通过则维持，失败则引入 `STP_BACKEND_UNISOC_MERGE_PYTHON` / `_SCRIPT` 由 `run_merge_sync` 按平台解析工具。B3 已于 **v0.8（2026-09-15）执行并通过**（§B3：五项验收实测通过），故**条件达成：D3 维持「同一 merge 工具」**，§B3 验收项作为证据入库，B3 作为下一里程碑门禁的要求同步满足。仍**未**验证的是 `merge/unisoc/` 的**平台侧发布路径**（工具能力已验、控制面 HTTP 全链路未验），见 §Revisit。

> **v1.2 废止（2026-11-30，#4280）**：上一段的 R3 结论与本节表格的「同一 merge 工具」表述全部废止。控制面 merge 的工具选择必须按平台分流（D11）：MTK 继续使用 `STP_BACKEND_DEDUP_SCAN_*`，UNISOC 不得使用该工具。v0.9 预留的「由 `run_merge_sync` 按平台解析工具」方向由 D11 接管；具体的工具解析键名由实现批次确定，实施者不得在本修订之外另行裁决工具归属。

### D4：展锐归档采集 Agent 化（**已裁定：c**）

**裁定 (c)**：独立进程 + 产物收割（对齐现有 `ScanRunner`/外置工具模式），与 MTK **触发链同构**——仅脚本与信号源不同：

```text
scan_now（控制面）→ Agent 按 platform 路由
  MTK:    ScanRunner → start_log_scan → run_dedup_org → upload → dedup/{run}/mtk/
  UNISOC: UnisocScanRunner → scan_log_gt → scan_result.py → upload → dedup/{run}/unisoc/
```

- **与 MTK 一致**：终态（或 `scan_now`）触发采集 → 汇总 → `UploadManager` 上送；`scan_result.py` **紧接采集成功后**调用（≡ `run_dedup_org`）。
- **与 MTK 差异**：展锐用 GT 工具链；错误类型/subtype 不同；底层触发为 uniview 轮询而非 AEE db_history。
- **否决 (a)(b)** 作为归档主路径（(a) 与 Watcher 职责混淆；(b) 与 toolkit 后台线程模型冲突）。

### D5：实施顺序

| 维度 | 顺序 |
|------|------|
| Watcher（运行中） | 平台 Reconciler 轮询 → 事件落盘 → `job_log_signal` |
| 归档（终态） | 采集 → 汇总 → upload → **分平台 merge** |
| 工程 | P2 spike（B3）可先行；**P1 = Watcher + 归档** |

### D6：与 #220 的关系（**已裁定：按 platform 分支**）

- **supersede #220「仅 MTK」语义**：`job_session` 按 **`device.platform`** 选择 Reconciler 实现（MTK → `AeeDbHistoryReconciler`；UNISOC → D8），**不再**仅靠 `STP_WATCHER_AEE_RECONCILE_PLATFORMS` 单白名单名承载展锐。
- MTK 路径不变；展锐 **禁止**进入 MTK AEE 监测目录逻辑。

### D7：归档汇总（**已裁定**）

`scan_result.py` ≡ MTK `run_dedup_org`（主机汇总位次）；控制面 merge 必须按平台分流（D11），UNISOC 不得使用 MTK 的 `-merge_files_list`，输入集按 B1 子目录分流。`FAILED PlanRun` → `merge_skip_failed_plan_run`（ADR-0028 D2），无平台例外。

### D8：Watcher 实时层（**已裁定：w1**）

| 项 | 裁定 |
|----|------|
| 形态 | **(w1)** 展锐专用 Reconciler 等价物（轮询 uniview/dropbox/ylog 增量，对齐 toolkit 检测逻辑；**非**整进程 `scan_log_gt` 塞入 Watcher） |
| 路由 | **`device.platform` 分支**（D6） |
| env | **内置**，不暴露独立 Watcher 外置脚本键（D3） |
| 与归档目录 | **串行、分树**：Watcher 运行期落盘至 **Watcher 事件目录**（参照 MTK `STP_AEE_LOCAL_ROOT` 角色）；`scan_now` 归档链 **另起** `scan_log_gt` 工作区，**禁止**两路径并发写同一目录。归档可读 Watcher 已落盘材料，但须在 Reconciler 轮次与 `scan_now` 之间 **串行化**（Job RUNNING 仅 Watcher；终态 scan 仅归档 runner）。 |

**v1.1 增补（2026-09-19，#1998 P2 实时性）**：w1 轮询之上叠加 **opt-in 唤醒层**（默认关）——`STP_WATCHER_UNISOC_INOTIFYD=true` 且平台=UNISOC 时，watcher 以 UNIVIEW 分类订阅 uniview 根（`required_categories` 同步换 `["UNIVIEW"]`，否则缺省 MTK AEE 类必败 → watcher 恒不创建，48h 生产实测 2639 job 100% `unavailable` 的根因）。**形态取「事件源分离、写入方唯一」**：inotifyd 命中只调 `UnisocUniviewReconciler.wake()` 把下一拍从 baseline 提前（带最小间隔地板防风暴），信号/DLE 仍由 reconciler tick 独占产出；否决「inotifyd 直接 emit」（与 reconciler 双写）与「仅照搬 MTK 抑制语义」（无秒级收益）。唤醒等待与 stop 双路即时返回；`wake_ticks` 入 `ReconcilerStats` 供观测。**采纳前置 = #1998 真机探测清单**，探测通过前不启用。

### D9：平台未支持态与死接口收口（**已裁定：a1 + b1 + b3**，2026-09-15 实施）

**事实**：协议曾定义 `PlatformCollector.detect()`，MTK / UNISOC / QCOM 三个实现齐备但**全仓零调用点**；平台判定实际由 `detect_device_platform` 唯一承担。同时 QCOM 既无采集实现也无 Reconciler，前端只显示红字「未等齐」，**无法区分「没有异常」与「平台未支持」**。

**裁定**：

| 编号 | 裁定 | 状态 |
|---|---|---|
| **a1** | **删除** `detect()`：协议收窄为 `platform` + `parse_metadata`，三个实现的 `detect` 一并删除 | 已实施 |
| **b1** | 控制面**显式派生**未支持态：新增 `core.dedup_platform.has_collection_impl` → `WatcherPlatformBucketOut.reconciler_supported` | 已实施 |
| **b3** | Agent 侧留痕 `platform_reconciler_unsupported`（对照 UNISOC 的 degraded 日志） | 已实施 |

- b1 **不复用** `dedup_platform_for_device_platform`，而是新增显式 helper：二者当前的等价性由测试钉住，语义解耦（「平台在词表内」≠「有采集实现」）。
- **否决 a2（工厂化接线）**：会形成 `detect()` 与 `detect_device_platform` **两套平台判定**，与「同一决策只在一处描述」冲突，且每个 Job 多一次 adb 往返。
- **否决 a3（保留 + 注释）**：保留死接口等于承认「定义了却从不调用」的第三态。
- **b2**（Agent 上报平台能力声明）留作升级路径，未采纳：会改变 Agent→控制面的上报契约（新字段 + 迁移），代价高于本修订要解决的问题。

**不变量（不变）**：D0 路由键 `device.platform`、D1 输入集严格按平台分区、D6 与 #220 的 supersede 方向。

### D10：DLE 终态语义两平台同构（**已裁定**，#463，2026-09-19）

**裁决**（方向经 owner 确认：**展锐日志链逻辑与 MTK 保持一致**）：DLE 状态机对两平台
**同义同判**——`ARCHIVED` 的含义统一为「该事件目录已由 run 级 extract 复制进
`jira/{plan_run_id}/` 产物束」，触发与判据全仓唯一（`run_extract_sync` →
`mark_events_archived`，见
[`2026-scan-upload-merge-contract.md`](../design/2026-scan-upload-merge-contract.md)
「DLE 归档」节），**不引入任何平台分支**。

- **#463 2026-09-14 评论的 A/B 取舍**：**否决 A**（「上送即归档」——会让 `ARCHIVED`
  在两平台含义分叉）。**B 的目标（状态机语义一致）已达成**，但达成路径不是 B 原设想
  的「给归档层开无 xls 分支」，而是**给展锐补齐等价输入链**（D4c：`UnisocScanRunner`
  → `scan_result.py` 15 列 → D11 的 UNISOC 自有 merge 链 → `merge_result_xls` 产物），归档层
  **零改动**——优于原设想，也是 D1「并列同构、禁止交叉」的自然结果。
- **生产证据**：真实 run 400/399/397 发布路径三判据核对（#2253，2026-09-16）；
  UNISOC `REMOTE` 660 / `ARCHIVED` 25、推进 7–22s（#1998，2026-09-18 只读实测）。
- **实现层残余差异**（登记于契约文档，**不构成状态机差异**）：scan 输入来源（MTK
  厂商外挂脚本 vs 展锐 Agent 内建 GT 工具链，D3/D4c）、上送触发源（MTK 由 scan xls
  Path 列标记精选子集 vs 展锐入库即提升 `UPLOAD_PENDING`，#1957）、merge 输入表头
  两列命名差异由工具归一（§B3）。
- **同构的对称约束**：`REMOTE` 停留语义对两平台同样适用（#2150 裁决 B）——run 无
  `merge_result_xls` ⇒ `REMOTE` 是事实终态；展锐 run 在 GT 工具链未配置或无输入时
  同样如此，不算卡住。
- #463 2026-09-14 评论的附带要求（展锐专属告警）已由 **#2394** 满足（两条规则 +
  promtool 场景）。

### D11：UNISOC 控制面 merge 必须走 Scan-Result-GT 自有链（**已裁定**，#4280，2026-11-30 起，v1.3 修订于 2026-12-01）

本条废止 D3、D7 与 §B3 中「UNISOC 控制面 merge 复用 MTK 工具」的全部表述，并同时关闭 ADR-0062 v2.0 留下的 `CURRENT` 分区调用问题。现行代码仍按废止前的路径执行时，该代码属于待实现批次收口的不合规存量；任何人不得以「代码仍如此运行」为由主张本条未生效。

1. 控制面必须按平台选择 merge 工具。控制面对 MTK 分区必须继续使用 `STP_BACKEND_DEDUP_SCAN_*` 指向的 `start_log_scan -merge_files_list`；MTK 的归并规则、命令与产物路径不得因本条变更。
2. 控制面对 UNISOC 分区不得调用 MTK `start_log_scan -merge_files_list`，也不得把 MTK 工具产出的 `Result_MergeFiles*.xls` 登记为 UNISOC 问题的终表。控制面必须调用受版本管理的 Scan-Result-GT 完成 UNISOC 的跨 host 问题归并，并把其产出登记为该 UNISOC 分区的 `merge_result_xls`。
3. 对运行模式为 `CURRENT` 的 UNISOC 分区（ADR-0062 D13 的「现行」分区，下同），控制面必须写 UTF-8 临时清单文件，并以已发布的 `Scan-Result-GT`（`2026.12.01` 及后续发布版本）的 `scan_result.py -merge_files_list <listfile>`（配合 `-o <output_dir>`）入口完成控制面 merge，产出与现行 `CURRENT` 链兼容的 legacy `Result_MergeFiles.xls`。控制面不得调用 `scan_result.py -d` 处理控制面平铺 `*_org.xls`（`-d` 要求 `{version}/{device}/` 问题包目录树，在平铺 `*_org.xls` 副本上实测以 `RC=1` 失败），Agent 侧主机汇总（B2）继续使用 `scan_result.py -d`。控制面必须直接向工具提供 B1 分区后的中心 `*_org.xls` 路径清单并由工具只读打开输入文件，不得改写中心原件。
4. ADR-0062 D6 第 1 条的 `stp.issue_match_request` / `stp.issue_match_result` 只约束 `DEDUP_FIRST` 分区的 S6 问题归并，本条不改变该约束。任何人不得以等待 `stp.issue_match_*` 扩展到 `CURRENT` 为由推迟第 2、3 条的落地；把 `stp.issue_match_*` 扩展为 `CURRENT` 的 legacy xls 产出路径属于后续切片，后续切片立项时必须另行写明其与第 3 条的替代关系，未立项前 `CURRENT` 只认第 3 条。
5. 控制面必须只运行已发布且校验通过的 Scan-Result-GT 版本。工具版本身份与校验载体（`tool_manifest.json` 包登记与 sha256、工具仓库 tag 与 `release.json`）之间的对齐方式由实施批次核定并登记；对齐完成前，控制面不得运行未登记进现行发布载体的工作区源码，也不得跳过已登记的校验。
6. UNISOC 终表必须保留 Scan-Result-GT 归并保留的问题类别。实施批次必须以问题数、出现次数与机器数对拍 Scan-Result-GT 的跨机结果作为验收（PlanRun 1750 同类输入的基准：问题 37 条、总 Count 572、DeviceCount 9，其中 Assert 1 条、Count 572、DeviceCount 9，见 #4280）；对拍不一致时，实施者不得登记该终表为就绪产物。
7. 本条只改变 UNISOC 控制面 merge 的工具归属。B1 的路径分区、`merge/{platform}/` 发布形态、D10 的 `ARCHIVED` 同义同判与 ADR-0062 D15 的 FAILED 处理均不变；代表证据与 Jira 交付以 UNISOC 终表为准的下游衔接由实现批次承接，本条不改写已落盘的历史产物。

### B5：`job_log_signal` 与 G10（**已裁定**）

**`extra` 契约（展锐）**：

| 字段 | 值 |
|------|-----|
| `event_type` | 固定 **`UNIVIEW`**（uniview 主路径；dropbox 辅信号若上报另议扩展，P1 以 uniview 为准） |
| `event_subtype` | toolkit **`event_name`**（`unievent_info.json`） |
| `package_name` | 由采集/Reconciler 脚本解析填入（对齐 toolkit 字段） |
| 时间戳 | 由采集/Reconciler 脚本解析填入（对齐 toolkit；字段名与 MTK 对齐为 `aee_ts` 或文档化别名） |
| `nfs_path` | **参照 MTK**：Agent HDD 事件目录路径，供后续 DLE/上送 |

**G10**：展锐 **原始 subtype 字符串直接**进入 `_RISK_RATING_RULES` 匹配；未命中 → **默认 B**（`_DEFAULT_RISK_LEVEL`）。

**UI**：`watcher-summary` **按 `platform` 分桶**展示；PlanRun 终态风险/日志 **一张总表**（B1 产品语义）。

### B3：P2 spike 验收（**已执行** 2026-09-15）

> **v1.2 废止（2026-11-30，#4280）**：本节的「同一工具成立」结论废止。PlanRun 1750 的回放实证表明，MTK `-merge_files_list` 产出的 UNISOC 终表与 Scan-Result-GT 的跨机归并结果不一致（Assert 问题被丢弃，见 #4280），故「能消费 15 列输入并产出 xls」不得再作为「问题归并等价」的证据。本节下文只保留为当时的工具消费能力实测记录。

**结论：D3「UNISOC 复用 MTK merge 工具」✅ 成立**——五项验收实测通过；但第 1 项
「15 列 `aeeexp` 同构」应精确表述为「**列数同构、两列命名有差异且被工具归一**」（见下）。

| # | 验收项 | 结论 | 实测证据 |
|---|---|---|---|
| 1 | 15 列 `aeeexp` 同构 | ⚠️ **列数同构，命名有差异** | 两平台均 **15 列**，但**两列命名不同**：UNISOC `ExpType` / `DeviceCount` vs MTK `ExpType␠`（**尾随空格**）/ `DeviceId`。抽样 **40 UNISOC + 40 MTK**（盘上计 853/320）**各自表头 100% 一致**——差异稳定，非偶发 |
| 2 | `{host_id}_Result_*_org.xls` 在 `dedup/{run}/unisoc/` 可注册 | ✅ | 盘上 `dedup/342/unisoc/` 等含 `172-21-15-*.…_SPRD_*_org.xls`，命名形态与 MTK 侧同构 |
| 3 | 分平台 merge 试跑（`mtk`/`unisoc`） | ✅ | 两平台各自经 `-merge_files_list` 实跑成功（见 #4） |
| 4 | 双 merge 产物均发布 | ✅ | 工具产出 `Result_MergeFiles_org.xls`（UNISOC **285 行**）+ `Result_MergeFiles.xls`（去重后 **4 行**）；MTK 侧同形（5 行 / 2 行）——**两平台产物结构一致** |
| 5 | 无 `_org` 后缀产物不进 merge glob | ✅ | 本 spike 以 `*_org.xls` 显式构造 listfile（`build_merge_argv` 的 `-merge_files_list`），非 glob 展开 |

**第 1 项的关键实测**：merge 工具**能消费** 15 列 UNISOC 输入，且**输出表头统一为
MTK 形态**（`ExpType␠` / `DeviceId`）——即工具内部已做列名归一，**「同一工具」成立**；
但原文「同构」若被读作「列名逐一相同」，则该表述**不准确**。

**观测口径与边界**：以盘上真实产物执行（输入 `dedup/{342/unisoc, 408/mtk}` 的
`*_org.xls`；工具经 `.env.backend` 的 `STP_BACKEND_DEDUP_SCAN_{PYTHON,SCRIPT}` 解析，
控制面同一套键、未引入平台分支）。**未**经控制面 HTTP 全链路——即验证了**工具能力**，
未验证 `merge/unisoc/` 在**平台侧**的发布路径，该差异记入 Revisit。


## 备选方案（已否决）

| 方案 | 原因 |
|------|------|
| PlanRun 拒绝混平台 (B1-i) | 与现网 6/30 混平台 host 冲突 |
| 单 merge 混收两平台 | 违反 D1 |
| 展锐独立 `-side` TAG (D3-B) | 裁定共用 TAG |
| Watcher (w2) 常驻 scan_log_gt | 与归档职责重叠；裁定 w1 |
| 仅归档不做 Watcher | v0.5 已否决 |

## 影响

- **代码**：`UnisocReconciler`（w1）；`UnisocScanRunner`（D4c）；`dedup_scan` 分平台子目录 + 双 merge；`job_session` platform 分支；`report_service` G10 扩展展锐 subtype；`upload_manager` B1 路径。
- **存储**：`dedup/{run_id}/{mtk,unisoc}/` + `merge/{mtk,unisoc}/`。
- **运维**：混平台 host 配双套 **归档** 工具路径；Watcher 无额外外置键。
- **文档**：`aee/CLAUDE.md` 增展锐监测源；`AGENTS.md` 双轨 + 分平台 merge。

## 落地与后续动作

- [x] B1 + D3 + D4 + D7 + D8 + B5 → **Accepted**（v0.6）
- [x] P1 编码：Watcher (w1) + 归档 (D4c) + 控制面双 merge（2026-08-31 合入：`922049d2` / `2368228f`；落地记录见 `docs/notes/feature/2026-08-31-adr0032-p1-unisoc-pipelines.md`）
- [x] P2 spike（B3）——2026-09-15 执行完毕，五项验收见 §B3
- [x] 归档端到端（Z2582 真机）：#1998 P1 上送端到端验收达成（2026-09-18：`REMOTE` 660 / `ARCHIVED` 25，推进 7–22s）
- [ ] Z258 真机：Watcher 冒烟 / 实时性（inotifyd 评估，需真机）—— 跟踪 **#1998**「P2 实时性」
- [x] D11 实现批次：控制面按平台分流 merge 工具（UNISOC 切换为 `Scan-Result-GT/2026.12.01` 的 `scan_result.py -merge_files_list <listfile> -o <output_dir>`，替换此前在平铺 `*_org.xls` 上 `RC=1` 失败的 `-d` 路径）、工具版本身份/校验对齐（`tool_manifest.json` 追加登记 `2026.12.01` + 整包 sha256 + `tools_cache` `.stp-verified`）、1750 3-host 回放（`37` issues / `Count=572` / `Assert=1` / `DeviceCount=9`）与 MTK 路径不变回归已落地（2026-12-01，见 Agent Note `docs/notes/architecture/2026-12-01-unisoc-gt-merge-files-list-4280.md`，前序记录 `2026-12-01-unisoc-control-plane-merge-impl-4280.md`）；生产启用（`automation-toolkit#37` 发布到站点 `packages/` 并在控制面配置 `STP_BACKEND_UNISOC_SCAN_RESULT_PACKAGE_REF=Scan-Result-GT/2026.12.01`）与真实工具 1750 对拍完成前 **#4280** 不关闭
- [x] #463 关闭路径：归档语义裁决完成（§D10，v1.0，落地记录见 Agent Note `2026-09-19-adr0032-d10-archive-semantics-parity-463.md`）；#73 已 CLOSED（采集并入 D4/D8）

## 关联实现 / Issue

- #463；#73；#220（supersede，D6）
- ADR-0025；ADR-0028
- `job_session.py`；`aee/reconciler.py`；`collectors/unisoc.py`；`scan_runner.py`；`dedup_scan.py`；`agent_env_sync.py`
- toolkit：`stability_Monkey-Log-Scan-GT&SPRD`、`stability_Scan-Result-GT`

## Revisit

- **D11 实现批次已落地、生产启用待完成**（v1.3，#4280）：`get_control_plane_merge_engine(platform)` 已按平台分流（MTK `StartLogScanMergeEngine` 不变；UNISOC `ScanResultGtMergeEngine` 改用已发布 `Scan-Result-GT/2026.12.01+` 的 `scan_result.py -merge_files_list <listfile> -o <output_dir>`，替换在平铺 `*_org.xls` 副本上 `RC=1` 失败的 `-d` 路径，工具经 `tool_manifest.json` 登记 + 整包 sha256 校验后解到 `tools_cache` 执行），UTF-8 listfile / `-o` 收割契约、1750 3-host 回放（`37` issues / `Count=572` / `Assert=1` / `DeviceCount=9`）与 MTK 回归见 Agent Note `docs/notes/architecture/2026-12-01-unisoc-gt-merge-files-list-4280.md`（前序记录 `2026-12-01-unisoc-control-plane-merge-impl-4280.md`）。本 PR 合入只完成切换的代码与清单面：在 `DUElost/automation-toolkit#37` 合入并向站点 `packages/` 发布 `Scan-Result-GT/2026.12.01.tar.gz`、控制面 .env 显式设置 `STP_BACKEND_UNISOC_SCAN_RESULT_PACKAGE_REF=Scan-Result-GT/2026.12.01` 且以真实已发布工具对 1750 输入对拍通过前，不得宣称生产已切换，#4280 保持打开。
- **`stp.issue_match_*` 扩展到 `CURRENT`**：见 D11 第 4 条，后续切片另行立项；其触发条件是已发布的 Scan-Result-GT 提供该契约且 `CURRENT` 侧具备其所需的发生/成员输入，在此之前不构成待决问题。
- **平台侧发布路径未验证**：B3 spike 验证的是**工具能力**（`-merge_files_list` 消费 15 列
  UNISOC 输入并产出归一表头），**未**经控制面 HTTP 全链路——即 `merge/unisoc/` 在
  **平台侧**（`run_merge_sync` → `PlanRunArtifact` 登记 → 发布）的路径仍待端到端确认。
  **收口进度（2026-09-16）**：控制面**三段一致**由 #2307 单测覆盖——发布落
  `merge/{platform}/` → `PlanRunArtifact.storage_uri` 同形 →（含 jira bundle 落点）
  下游 `_merge_uri_is_platform_partitioned()` 判真，并附不传 `platform` 的 flat 反向例；
  **真实 run 核对亦已完成（2026-09-16）**：触发条件（首次真实 UNISOC run 走完归档链，
  按 `run_context.merge_platforms` 核对）已发生且核对通过——真实 run **400/399/397** 上
  三条判据（`storage_uri` 含 `/merge/unisoc/`、中心 `dedup/{run}/merge/unisoc/` 盘上
  产物、jira bundle 报告同分区；DB + 盘上双重确认）全部成立，证据见 **#2253**
  2026-09-16 10:28 核对评论。**本项已收口**：验证单 **#2253** 终局关闭、不再作活载体
  （其间 #2307 正文的 `Closes #2253` 曾使其随合入自动关闭，2026-09-16 重开收窄后
  随核对完成关闭）。
- **列名差异的长期风险**：工具当前对 `ExpType`/`DeviceCount` → `ExpType␠`/`DeviceId` 做了
  归一，但该归一**未见于文档**、属工具内部行为。若上游工具改版或引入侧参数差异，
  可能出现「列数仍 15、语义已错位」的静默失败。触发条件：工具升级或新增平台时，
  以「输出表头比对」为验收项重跑本 spike。
  **收口进度（2026-09-16）**：本仓库侧已由 #2307 收口——两处按名依赖取不到列时各记
  WARNING（带**实际读到的表头**，命名见「merge 产物表头契约」），表头契约、容忍面、
  盲区与两处**不阻断**面登记在
  [`2026-scan-upload-merge-contract.md`](../design/2026-scan-upload-merge-contract.md)，
  另有缺列/改名两类漂移单测钉住降级行为。#2256 已就此收口关闭、不再作活载体；
  本项作为**长期风险**保留，触发时以契约文档登记的「输出表头比对」验收项执行。
  跟踪：**#2256**（已收口；本项无需活载体——触发条件未到时不产生待办）。
- **Z258 真机验收**（B3 之外）：Watcher 冒烟 + 归档端到端仍未执行，保持原状。
  跟踪：**#1998**（P1 上送端到端验收 / P2 归档语义）+ **#463**（归档语义裁决）。
  **收口进度（2026-09-19）**：归档端到端已由 #1998 P1 验收达成（2026-09-18 实测，
  `REMOTE` 660 / `ARCHIVED` 25）；归档语义裁决已入 §D10（v1.0，#463 关闭）。
  残余 = **Watcher 冒烟 / 实时性**（inotifyd 评估，需真机），跟踪收窄为
  **#1998**「P2 实时性」。
