# Scan / Upload / Merge 跨进程契约

本文记录控制面与 Agent 之间无法从单个模块推导的设备日志归档契约。总体时序见
[`06-realtime-and-background.md`](./06-realtime-and-background.md) §9，存储角色见
[`2026-storage-roles-and-aliases.md`](./2026-storage-roles-and-aliases.md)。

## ADR-0053 已接受的存储演进边界（已被 ADR-0062 取代）

> 2026-11-02：[ADR-0062](../adr/ADR-0062-device-log-dedup-before-upload.md) Accepted 并取代 ADR-0053，本节下文的内容/引用模型不再实施。对「先去重」分区，触发、上传选择、代表证据与交付登记按 ADR-0062 执行；「现行」分区继续按本文执行契约。

[ADR-0053 v0.2](../adr/ADR-0053-center-storage-event-dedup.md) 于 2026-09-25 Accepted，
Phase A–D 尚未实施。以下执行契约继续描述当前实现；切换时以该 ADR 的内容/引用模型为目标：

- EventUploader 复用调度、重试和回执链，执行缺失 blob 上送、校验发布与引用绑定；确认前不得 prune。
- scan 通过 manifest 物化完整输入，保留工具所需平台/serial/路径语义；这一步完成前不启用 baseline 免拉取。
- merge 路径重写、extract、下载与 run/unassigned/orphan 回收统一经对象解析边界，
  不能继续将某个 run 的绝对路径当共享内容身份。
- 可写提取/工具工作区不硬链接不可变证据；回收受持久引用、正在使用的保活与最终复核约束。
- baseline/runtime 对拍覆盖 signal、DLE、scan、merge、extract 和提单输入，目录存在不代表语义等价。

这不改变现有筛选上送范围、平台分区或 SAQ 链；API、状态映射与迁移细节随实施切片同步。

## 控制面 merge

> **按平台分工（ADR-0032 v1.3 D11 / ADR-0062 v2.2 D6A，#4280）**：控制面 merge 必须按分区平台选工具。「UNISOC 控制面 merge = MTK `start_log_scan -merge_files_list`」已废止；UNISOC 分区（含 `CURRENT`）必须以已发布的 `Scan-Result-GT`（`2026.12.01+`）`scan_result.py -merge_files_list <listfile>`（配合 `-o <output_dir>`）产出 legacy `Result_MergeFiles.xls`，控制面不得调用 `scan_result.py -d` 处理平铺 `*_org.xls`（`-d` 要求 `{version}/{device}/` 目录树，实测 `RC=1` 失败）；MTK 分区命令与路径不变。控制面不得把 MTK 工具产出登记为 UNISOC 问题终表（PlanRun 1750 实证：MTK 归并丢失 Assert 行）。

`backend/services/dedup_scan.py:run_merge_sync` 读取中心存储 `dedup/`，按 `platform` 分流：

**MTK 分区（及未指定平台的历史 flat 调用）**——行为不变：

1. `scan_tool_supports_merge_files_list()` 运行一次 `start_log_scan.py -h` 并缓存结果；
2. 支持时写同轮临时清单，使用 `-merge_files_list {listfile}`；
3. 工具过旧、脚本缺失或探测失败时抛 `RuntimeError`，不回退到 `-merge_files`；
4. `STP_DEDUP_SCAN_TAG` 含 `factory` 时传 `-side factory`，否则传
   `-side shanghai`。

**UNISOC 分区（`platform="unisoc"`，含 `CURRENT`）**——`_run_unisoc_merge_sync`：

1. 控制面必须只认已发布且校验通过的 Scan-Result-GT 包：`STP_BACKEND_UNISOC_SCAN_RESULT_PACKAGE_REF`（只接受 `Scan-Result-GT/<version>`）→ `tool_manifest.json` 登记条目（`kind: tool`、未 retired）→ 站点 `packages/Scan-Result-GT/<version>.tar.gz` 整包 sha256 必须等于登记的 `package_sha256`，且成员不得含绝对路径、`..`、符号/硬链接或设备文件 → 解到本机 `tools_cache`（`STP_TOOLS_CACHE_ROOT`，缺省 manifest 旁 `tools_cache/`）并落 `.stp-verified` 标记后才执行；条目 `python` 为 null 时用控制面解释器。任一环失败时控制面必须按「工具未配置」跳过并记 `merge_skip_unisoc_tool_not_configured`，**不得**回落 MTK 工具、Agent 源键或未登记的工作区源码；
2. 控制面必须把本轮 UNISOC 中心 `*_org.xls` 路径写进 UTF-8 临时清单文件，持 `_exclusive_merge_tool_lock` 锁调用 `scan_result.py -merge_files_list <listfile> -o <output_dir>`（cwd 为包内脚本父目录，超时 300s，失败语义与 MTK 链一致，输入 `*_org.xls` 原件由工具只读打开，控制面不得改写中心原件，并在子进程结束后的 `finally` 删除临时清单）；控制面不得对平铺 `*_org.xls` 调用 `scan_result.py -d`；
3. 控制面必须校验并收割 `<output_dir>/Result_MergeFiles.xls`，再走既有发布 → 登记管线落 `dedup/{run_id}/merge/unisoc/`；`<output_dir>` 在发布到中心或失败后清理，中心未配置且登记成功时保留作交付目录。

`stp.issue_match_*` 仍只约束 `DEDUP_FIRST` 分区的问题归并（ADR-0062 D6），与本节两条 merge 链无关。UNISOC `DEDUP_FIRST` 分区的离线扫描、跨机归并与 B11 控制面交付契约见下方「B21 UNISOC `DEDUP_FIRST` 离线扫描与 B11 控制面交付」。

### merge 产物表头契约（#2256）

本仓库**按列名**消费工具产出的 merge 报告，不写死列序号——工具已实证会做列名归一
（UNISOC 输入输出为 MTK 形态：`ExpType` 带尾随空格、`DeviceCount` → `DeviceId`，
见 ADR-0032 §B3 spike 的抽样比对）。按名依赖共两处：

| 消费点 | 依赖列 | 取不到时 |
|---|---|---|
| `dedup_scan._rewrite_merge_report_paths_to_center` | `Path` | 该 xls 不重写中心路径，记 WARNING `merge_report_path_column_missing`（带实际表头） |
| `dedup_extract._event_dir_names_from_xls` | `Path`、`Detail`（可选） | 返回空集，记 WARNING `dedup_xls_path_column_missing`（带实际表头） |

两处都容忍大小写、首尾空白与列位置移动。**改名、删列、以及 `str.strip()` 不剥的
不可见字符（如 BOM `U+FEFF`）会命中 WARNING**——「表头漂移」与「本轮确实无数据」不得
只能靠人工比对区分。工具升级或新增平台时，**输出表头比对**是验收项（ADR-0032 §Revisit）。

已登记的两处**不阻断**面（知道就好，不要当成新故障）：

- `_rewrite_merge_report_paths_to_center` 的整段失败（读/写 xls 异常）只记
  `merge_report_rewrite_*_failed`，**不阻断发布**——中心副本的 Path 列仍是 Agent 本机
  路径（链接不可达），发布与登记照常；
- 列整体缺失时该 xls 被跳过（见上表），其余 xls 继续处理。

### 本机中转清理的引用判据（#2281）

控制面本机 `{工具目录}/merge_result/{ts}/` 是工具唯一可写位置：发布到中心并登记后
立即删除（I-13 方案 A），失败残留由 `sweep_stale_local_merge_outputs` 兜底。
兜底清理要求**三条同时成立**，缺一即保留：

1. 中心已配置（`resolve_shared_storage_root()` 可解析）；
2. **没有** `plan_run_artifact` 行指着该目录（`local_merge_artifact_refs`）——
   中心配置**之前**登记的 run 其 artifact 指向本机目录（`_publish_merge_to_center`
   返回 `None` 时的回退分支），对它们是「唯一副本」而非中转；
3. 目录形态像工具产物（含 `Result_MergeFiles*.xls`）且 mtime 超过
   `_MERGE_LOCAL_RETENTION_HOURS`（24h）。

第 2 条的查询失败时**跳过本轮清理**（留残留优于毁交付物）；被保留与被删除的目录都在
日志里留名（`merge_local_sweep_kept_referenced` / `merge_local_stale_swept`）。

### 重复 merge 的产物语义（#2888 裁决）

中心发布的落点是**固定路径** `dedup/{plan_run_id}/merge[/{platform}]`，产物名稳定
（`Result_MergeFiles*.xls`），写入用 `copytree(dirs_exist_ok=True)` ⇒ 同一 run +
platform 的**第二次 merge 会覆盖**中心同名文件。登记侧幂等键是
`(plan_run_id, storage_uri)`：URI 不变时命中既有行。

**裁决（2026-09-20）：允许覆盖**，语义为「同一 URI = 该 run+platform 的**最新** merge
结果」；登记行随之刷新 `size_bytes`，旧值进 `merge_artifact_overwritten` warning 留痕
（表内无「上一版尺寸」列）。需要历次产物并存时应改中心路径带批次/时间戳
（`storage_uri` 天然唯一，判重逻辑自动正确），属另一个方向，本裁决不含。

## SAQ 链和完备性

```text
scan_task → upload_task → merge_task → extract_task
```

`upload_task` 只把 scan xls 引用的 LOCAL 事件标为 `UPLOAD_PENDING`。Agent
EventUploader 是唯一复制执行者，轮询后 copytree 到中心存储，并负责重试、校验、
PRUNE 和 HDD spill force。

`scan_task` 在下发 `scan_now` 前记录 `since` 水位线，随后按**可配置预算**轮询等待
（`STP_SCAN_POLL_INTERVAL` 默认 10s、`STP_SCAN_POLL_MAX_WAIT` 默认 300s，另可按 host 数叠加
`STP_SCAN_POLL_PER_HOST_SECONDS`；近齐时给一次 near-complete grace，`STP_SCAN_POLL_GRACE_*`；
#732）。等待超时仍会 enqueue 后继，避免单台慢 host 把部分报告变成零报告。

完备性由 `dedup_scan.scan_completeness(run_id, expected, since=...)` 判断，其中
`expected` 为 `{host_id: {平台分区}}`，由
`plan_run_scan_scope.load_expected_scan_platforms` 按**各 host 在本 PlanRun 中的设备
平台构成**派生：

- 完备性单位是 **(host, platform) 对**：纯 MTK host 只被要求 `mtk`、纯 UNISOC host
  只被要求 `unisoc`、混平台 host 才要求两者都到（ADR-0032 B1「MTK/UNISOC **分区
  各自**完备性判定」）；
- **对口径同时是下游展示口径**（#2271）：轮询屏障与 `run_context.archive` / 前端
  阶段判定都看 `units_satisfied / units_expected`——只有屏障用对口径、展示用 host 级
  数字时，「host 期望 2 平台、只交付 1 平台」会在前端显示 ok（假绿）；
- `hosts_with_artifacts` 保留为 host 级计数，但语义是「**在期望平台内**有产物的
  host 数」（交非期望平台产物不算完成），按 host 去重、不按产物文件数；
- `hosts_expected` 是「有期望平台映射的 host 数」——`hosts_triggered` 是它的**超集**
  （无平台映射的 host 不进 `expected`），展示面拿 triggered 当分母会永远追不上
  （#2271 的永久 warn）；
- 只统计本轮 `expected` 内的 host（=本轮 triggered）；
- 只统计 `since` 之后登记的产物；
- 无采集/扫描实现的平台（如 QCOM）不产生期望——它们无法产出 scan 产物，不让 PlanRun 空等。

零产物记录 `saq_scan_no_artifacts`（ERROR），部分产物记录
`saq_scan_partial_artifacts`（WARNING）。两者都写
`PlanRun.run_context.archive` 的 `hosts_triggered`、`hosts_expected`、
`hosts_with_artifacts`、`units_satisfied`、`units_expected` 与
`scan_artifacts_registered`；`result_summary.scan_failed` **每轮显式重写**
（true/false 都写：#2271 之前只写 true，一次零产物轮次后即使补齐也永久显示
「扫描未产生任何报表」），判据是**对口径**的「该交的 (host, 平台) 一个都没交」。

### DLE 归档（`REMOTE → ARCHIVED`）的触发与判据（#2150 裁决 B）

**唯一触发**：run 级 `extract_task`（`backend/services/dedup_extract.py` 的
`run_extract_sync` → `mark_events_archived`）——归档写入点全仓只此一处。

**前置条件**：extract 的第一步是查本轮 `merge_result_xls` 产物；**没有它直接
`dedup_extract_skip_no_merge` 返回**（在归档调用之前）。因此：

> **该 run 无 `merge_result_xls` ⇒ 它的 DLE 行停在 `REMOTE` 是事实终态，不是卡住。**

对无 scan 产物的 run 这是常态：merge 无输入 → 无 merge 产物 → extract 空跑 → 永不
归档（2026-09-19 更正：原文「对 UNIVIEW 平台这是常态、永不归档」已过期——展锐 GT
工具链配置后，UNISOC run 会产出 `merge_result_xls` 并走**同一**归档链，见下节与
[ADR-0032 §D10](../adr/ADR-0032-unisoc-mtk-parallel-dedup-pipelines.md)）。另一个
自然边界是 **late-arriving**：事件在 extract 列举之后才变 `REMOTE`（含历史回填），
同样不会被补归档。

**平台语义一致性（ADR-0032 §D10，#463 裁决，2026-09-19）**：DLE 终态判定对 MTK /
UNISOC **同义同判**——`ARCHIVED` 统一为「事件目录已复制进 `jira/{plan_run_id}/`」，
extract 归档链**无平台分支**。实现层残余差异（不构成状态机差异）：scan 输入来源
（MTK 厂商外挂脚本 `STP_DEDUP_SCAN_*` vs 展锐 Agent 内建 GT 工具链 `STP_UNISOC_*`）、
上送触发源（MTK 由 `upload_task` 读 scan xls Path 列标记精选子集 vs 展锐入库即提升
`UPLOAD_PENDING`，#1957）、merge 输入表头两列命名差异由工具归一（见
「merge 产物表头契约」）。`REMOTE` 停留语义两平台同规：run 无 `merge_result_xls`
即事实终态，不算卡住。

**B8 分区例外（ADR-0062 D13 第 4 条 / D16，G7）**：run 存在分区模式记录时，
extract 只消费「现行」分区——「先去重」分区的 DLE 与 merge 报表不进入输入，只有
「先去重」分区时路由返回 409，混合运行仍提取现行侧。归档完成判据同样按分区：
「先去重」分区以交付状态 `READY` / `READY_WITH_GAPS` 为完成（不要求 merge 产物或
extract），现行分区沿用上面两条前置判据，且**混合运行时每个现行分区必须有本分区
的 `merge_result_xls`**（按产物 URI 的 `merge/{platform}/` 分区路径归类）；先去重
侧或另一平台的旧报表不能替它完成归档。没有模式记录的存量运行保持 run 级语义
（任意一份 merge 报表 + extract 记录）。

### B21 UNISOC `DEDUP_FIRST` 离线扫描与 B11 控制面交付（ADR-0062 阶段 C，#4529）

对 `partition_mode.mode = 'DEDUP_FIRST'` 的 UNISOC 分区，控制面与 Agent 必须按以下跨进程契约执行，不得回退到 `CURRENT` 旧链：

1. **准入与自动上送抑制**：控制面只有在目标 Agent host 上报 `unisoc_dedup_first_v1` 能力且 `STP_AEE_NFS_ROOT` 在位可写时，才可以将 UNISOC 分区固化为 `DEDUP_FIRST`。对 `DEDUP_FIRST` 或待定模候选分区，控制面在事件入库、状态重放与未归属认领路径不得将常规 `UNIVIEW` 事件置为 `UPLOAD_PENDING`。对上述分区，Agent 必须将常规 `UNIVIEW` 事件保留为 `LOCAL`，只有在 S7 选中为代表或触发 HddSpill 溢出时才可以上传至中心存储。
2. **旧链 SAQ 跳过语义**：控制面 SAQ `scan_task` 遇到 `DEDUP_FIRST` 分区时必须跳过旧链派发（记录 `saq_scan_skip_legacy_for_partition` 并返回 HTTP 200 无动作），中心存储不生成扁平 `dedup/{run_id}/unisoc/` 目录。执行者不得通过手动 `POST /dedup/scan` 或 `POST /dedup/merge` 驱动 `DEDUP_FIRST` 分区。
3. **Agent 唯一 ADB 采集与离线 S4 扫描**：Agent 必须仅由 `UnisocUniviewReconciler` 经 ADB 采集展锐异常事件并落盘至不可变本地目录 `uniview_events/{plan_run_id}/{folder}/{serial}/`（含按需落盘的限流 JE/ANR 侧车）。S4 轮次扫描时，Agent `UnisocScanRunner` 必须纯离线调用已发布且 `release.json` 校验通过的 `Scan-Result-GT >= 2.0.0`（`scan_result.py -d` 输出 `*_org.xls`、`stp.scan_membership` 成员关系文件与 `--allow-empty` 零结果证明），并将报表与伴随映射写入 `{root}/dedup/{run_id}/_rounds/{round_id}/unisoc/`。在展锐 `DEDUP_FIRST` 分区的 S4 扫描阶段，Agent 不得调用 `scan_log_gt.py` 或经 ADB 重新拉取设备日志。
4. **控制面跨机归并与 S8 代表发布**：控制面 `shadow_merge` 必须调用已发布 `Scan-Result-GT` 的 `-match_issues` 入口完成跨主机问题归并并写入 `representative_selection`。S8 `EvidenceUploader` 必须只将选中的代表事件目录复制到 `{root}/evidence/{主PlanRun编号}_{采集时目录名}/{SN}/{事件目录名}/`；收到校验回执后控制面登记 `delivery_version` 与 `{root}/_meta/{run_id}/_delivery/unisoc/v{n}.json`。UNISOC 交付目录无 `.dbg` / `.DEC`，控制面与 Agent 均不得调用 MTK `aee_extract`。
5. **B11 控制面交付至 15.4**：操作员通过控制面 `/api/v1/jira/handoff/{preflight,bundles,export}`（前端 `/issue-tracker?tab=handoff`，`platform="unisoc"`）执行 A 段覆盖率与身份预检并在 `{root}/_meta/handoff/{handoff_id}/` 冻结 `manifest.json`（零 15.4 写入），再由人工显式指定 `target_folder_name` 与 `merge_strategy` 后执行 B 段受控导出，向 15.4 写入 Yloginfo 布局（`{folder}/{serial}/{entry}/`，无 `aee_exp/`）并发布 `Result_None_None_MonkeyAEE_SPRD_<ts>.xls`。操作 SOP 见 `.claude/skills/unisoc-stability-result-collect/SKILL.md`。

**判据为什么不能写成「`REMOTE` 即终态」**（生产反例，2026-09-16 只读核对）：
run 400（SUCCESS）**有** `merge_result_xls`、`jira/400/` 在，其 2 行 UNIVIEW 正常
`ARCHIVED`；同批 run 401/410/411/412（均 FAILED）**无**产物的行停在 `REMOTE`。
粗口径会把「有产物却没归档」这类真卡住一并掩盖。

**排查口径**（运维 / 界面）：看到 `REMOTE` 先查该 run 有无 `merge_result_xls`
（`plan_run_artifact.artifact_type='merge_result_xls'`，或中心存储 `jira/{run_id}/`
是否存在）——有产物而未归档才算异常。

## Fleet env 与热刷新

控制面 scan 工具只读 `STP_BACKEND_DEDUP_SCAN_*`。Agent 的
`STP_DEDUP_SCAN_*` 与 `STP_UNISOC_*` 分别由控制面
`STP_AGENT_DEDUP_SCAN_*`、`STP_AGENT_UNISOC_*` 映射下发。

Agent `STP_NFS_ROOT` 由 `STP_AEE_NFS_ROOT` 镜像；不得下发控制面本机
`STP_NFS_ROOT`。`_FLEET_ENV_KEYS` 只包含两侧同值的键。热更新先合并 Agent `.env`
再重启，并回报 `AGENT_PATH_ENV_KEYS` 缺失项；热更新返回前不要并发触发
`reload_config`。

`POST /api/v1/plan-runs/hosts/{host_id}/reload-config` 通过 SocketIO 让 Agent 重读
安装目录 `.env`。Agent 侧刷新的组件见 `backend/agent/AGENTS.md`。

## 风险与链接健康

风险摘要由 `backend/services/log_observation.py:aggregate_risk_summary` 计算：
DeviceLogEvent 是权威计数，未链接 `job_log_signal` 只作补充。

| 等级 | 条件 |
|---|---|
| S | SWT、Fatal NE、Fatal JE、HWT、Kernel/KE、HW Reboot、HANG 任一非零 |
| A | ANR ≥ 10、JE ≥ 3、NE ≥ 2 或 Java ≥ 3 |
| B | 其他非零 |

`GET /plan-runs/{id}/watcher-summary` 的 `archive.link_stats` 将信号分成 linked、
unlinked_fixable、not_yet_archived。链接故障只看
`fixable_link_rate = linked / (linked + unlinked_fixable)`；分母为零时是 1.0。
`fixable_link_rate < 1.0` 或 `unlinked_fixable > 0` 时检查
`signal_link_reconcile_done` 和 `backend/scheduler/signal_link_reconciler.py`。
`not_yet_archived` 高表示归档及时性问题，不是链接故障。

终态事件使用 `GET /plan-runs/{id}/log-events`；RUNNING 仍使用 watcher-summary 和
`job_log_signal`。

## 中心存储路径

| 对象 | 路径 |
|---|---|
| JobArtifact | `{root}/jobs/{job_id}/` |
| 事件目录 | `{root}/devices/{plan_run_id}/` 或 `{root}/devices/unassigned/{event_id}/` |
| scan / merge | `{root}/dedup/{run_id}/`；merge 发布到 `merge/`，按平台执行时落 `merge/{platform}/` |
| extract | `{root}/jira/{run_id}/` |
| 上传清单分片 | `{root}/_meta/{run_id}/{host_id}.json`（#2188 D 步；scan 侧聚合后注册产物，与 run 同生命周期） |
| 证据区（B8 G6） | `{root}/evidence/{主PlanRun编号}_{采集时目录名}/{SN}/{事件目录名}/`（ADR-0062 D9 第 6 条；按链留存，不进 `RUN_FAMILIES`） |
| 交付统计导出（B8 G7） | `{root}/_meta/{run_id}/_delivery/{platform}/v{n}.json`（D9 第 8 条；下载按 `delivery_version` 登记定位） |
| B11 提单冻结包（B11） | `{root}/_meta/handoff/{handoff_id}/`（A 段冻结 `manifest.json`、预览/审阅表与 B 段导出回执；零 15.4 写入） |
| 代表证据下载（B8 G7） | 按 `evidence_publication.destination_rel_path`，仅 `VERIFIED`；`DLE.remote_path` 只留作溢出补扫 |
| 补跑派生族（B8 U5） | `{root}/compat_reruns/{plan_run_id}/{platform}/r{compat_rerun_id}/`（#4045：一次受控兼容补跑的独立产物与独占副本） |

本表的族清单正本是 `backend/storage_families.py`（`RUN_FAMILIES` / `JOBS_FAMILY` /
`CHAIN_FAMILIES` / `DERIVED_FAMILIES`）——retention purge 桶与 `measure_center_storage.py`
的 E-1/E-2 测量族都从它取，本表由 `tests/test_center_storage_families_single_source.py`
与它逐族对拍（曾经三处各写一份、`_meta` 在两份里缺席，导致「有清理、无观测」）。

`evidence/` 是链主键族、`compat_reruns/` 是派生族（`run × 平台 × 一笔登记`），两者都
**不得**被按 run 的清理器消费。派生族的回收必须逐笔判定（登记终态 `COMPLETED` 且完成时间
已知、所属 run 与补跑完成两侧都超期、无 I4 保护、无链引用、目录解析后仍在族根下），判据
在 `backend/services/compat_rerun_retention.py`；到期锚点是本族自己的
`COMPAT_RERUNS_RETENTION_DAYS`，**不得**继承 `PLAN_RUN_RETENTION_DAYS` 的生产覆盖。
回收只能通过 `python -m backend.scripts.compat_rerun_retention --purge-rerun-id <id>
--operator <name>` 逐笔点名发生，删除前用当前库状态重判定；只删 `r{id}/` 叶子与腾空后的
父目录，**不得**触碰 `evidence/`、`devices/`、`dedup/` 与 `source_records[].source_path`
指向的共享源。登记行本身不删，回收动作写 `compat_rerun_purge` 审计并把
`compat_rerun.artifact_purged_at` 记下（审计事实与累计发生数的可追溯入口）。自动回收窗口
未开，原过渡台账 `compat-reruns-auto-window` 已于 2026-12-31 按 Owner 裁决转 `dropped`（保持人工逐笔确认，不计划为 V1 开放自动调度窗口）。

`merge/{platform}/` 是**平台分区**形态：下游 `dedup_extract._merge_uri_is_platform_partitioned`
按 `PlanRunArtifact.storage_uri` 的**路径形状**判定平台，并据此决定 jira bundle 的落点
（#766）。发布路径与登记路径必须同形——登记落 flat 而产物在分区目录时，下游会静默
合并到错误位置。

中心存储根只配置 `STP_AEE_NFS_ROOT`。`STP_AEE_LOCAL_ROOT` 是按机 L1 路径，不由
hot-update 覆盖。`job_id IS NULL` 的 orphan signal 不进入 PlanRun watcher-summary；
管理员从 `GET /api/v1/log-signals/orphans` 查询。
