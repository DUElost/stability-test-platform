# 终端设备日志链 · 全局语义

- **状态**：Living（语义汇总；不新增决策）
- **读者**：需要整条设备日志链语义（含已选定的 ADR-0033 Phase 2 选项 A）的人；不要求读完全部 ADR
- **权威关系**：行为细节以代码与测试为准；Accepted ADR 与 [`2026-scan-upload-merge-contract.md`](./2026-scan-upload-merge-contract.md) 为内容权威；本文是**可引用汇总**（填 ownership X2「缺可引用汇总」），不新增决策
- **全链地图**：系统级链路图 / 逻辑坐标 / Central namespace 见 [`2026-device-log-chain-contract.md`](./2026-device-log-chain-contract.md)（Living Contract；**非**第五 owner；本文为其阶段展开）
- **关联**：ADR-0025 / 0027 / 0028 / 0032 / 0033 / 0053；[`2026-semantic-ownership.md`](./2026-semantic-ownership.md) X2；[`2026-09-18-adr0033-phase2-unisoc-merge-blocker.md`](../notes/architecture/2026-09-18-adr0033-phase2-unisoc-merge-blocker.md)；#745 / #2546 / #463
- **日期**：2026-09-25

---

## 1. 一句话：是什么 / 不是什么

**是什么**：把设备上的异常日志，经 Agent 主机预处理，按需上送中心存储，再由控制面合并与提取，最终形成可追踪事件台账与可交付产物（xls / jira 束）的端到端能力。

**不是什么**：

| 不是 | 说明 |
|------|------|
| 不是「一个叫 scan 的黑盒」 | 采集、主机汇总去重、多 host merge、extract 归档是**不同阶段、不同宿主、不同工具 argv** |
| 不是厂商工具本体 | 平台自研的是 DLE / log_signal / 分区完备性 / merge 编排 / 状态机；`start_log_scan` / `scan_log_gt` / `scan_result` 是**外置 CLI** |
| 不是运行日志链路 | Agent SSD 上的 `logs/runs/{job_id}/` **永不**上中心（ADR-0025） |
| 不是未拍板的 Tool Contract 全量 | ADR-0033 Phase 2 **选项 A** 已落地 B5 薄 `DedupMergeEngine`（包现态 `-merge_files_list`）；包存储 / Phase 3 / D2 全量契约仍未落地；GT 仍只在 B2 |

---

## 2. 端到端阶段图

两条**互补**层（ADR-0032 D2），共享路由键 `device.platform`，**不共享工具**：

| 层 | 何时跑 | 一句话 |
|----|--------|--------|
| **A. Watcher 实时** | PlanRun / Job **RUNNING** | 设备异常 → Agent HDD + 信号/DLE；**不出**汇总 xls、**不做** merge |
| **B. 归档终态** | 终态 / 手动 / `auto_archive` → `scan_now` | 扫 HDD → **host 汇总** → 上送 → **控制面 merge** → extract |

```text
设备 ──► Agent HDD ──►（仅层 B）中心 dedup/ + devices/ ──► 控制面 merge/extract ──► jira/
         ▲ 层 A 止于此
```

编号表见 [§2.A](#2a-watcher-实时编号流水线) / [§2.B](#2b-归档终态编号流水线)；**完整流程图**见 [§2.D](#2d-完整流程图mermaid)。

**串行（UNISOC，D8）**：RUNNING 只跑层 A；归档只跑层 B——禁止两路径并发写同一目录。细节见 §3。

### 2.A Watcher 实时（编号流水线）

| # | 阶段 | 宿主 | 模块 / CLI | 输入 → 输出 | 事实落点 |
|---|------|------|------------|-------------|----------|
| A1 | 探测 / 拉取 | **Agent** | MTK：`AeeDbHistoryReconciler`（+inotifyd）；UNISOC：`UnisocUniviewReconciler` | 设备目录 → HDD 事件目录 | 文件：Agent HDD |
| A2 | 上报信号 | **Agent→控制面** | `SignalEmitter` → `POST /agent/log-signals` | 元数据 → `job_log_signal` | DB：`job_log_signal`（权威流） |
| A3 | 建事件台账 | **Agent→控制面** | DLE 客户端 / API | 事件 → `DETECTED→LOCAL` | DB：`device_log_event`（台账） |

层 A **到此结束**。不调用 Scan-Result-GT，不调用 `-merge_files_list`。

### 2.B 归档终态（编号流水线）

编排：`scan_task → upload_task → merge_task → extract_task`（SAQ）。Agent 侧由 `scan_now` 触发 runner。

| # | 阶段 | 宿主 | 模块 / CLI | 输入 → 输出 | 事实落点 |
|---|------|------|------------|-------------|----------|
| B1 | **采集**（扫 HDD / 问题包） | **Agent** | MTK：`ScanRunner` + `start_log_scan -m 0`；UNISOC：`UnisocScanRunner` + `scan_log_gt -m sprd` | HDD / 设备材料 → 本机扫描产物或问题包目录 | 仍在 Agent 本机 |
| B2 | **主机汇总去重**（单 host） | **Agent** | MTK：`start_log_scan -dedup_org`；UNISOC：**`scan_result.py -d`（Scan-Result-GT）** ⚠️ | 本机扫描根 / `_org` → host 级 `*_org.xls` | 仍在 Agent 本机 |
| B3 | **上送 xls** | **Agent** | `UploadManager` | `*_org.xls` → 中心 | 路径：`dedup/{run}/{mtk\|unisoc}/{host_id}_*`；产物登记：`plan_run_artifact` |
| B4 | **上送事件目录** | **Agent** | `EventUploader`（唯一拷贝者）；控制面 `upload_task` 只标状态 | 精选 / 待传事件 → 中心 | 路径：`devices/{run}/`；DLE：`UPLOAD_PENDING→REMOTE` |
| B5 | **多 host merge** | **控制面** | `dedup_scan` 按平台分流：MTK `start_log_scan -merge_files_list`；UNISOC 已发布 `Scan-Result-GT` `scan_result.py -merge_files_list`（ADR-0032 v1.3 D11） | 中心各 host `*_org.xls` → 分区总表 | 路径：`dedup/{run}/merge/{platform}/`；类型：`merge_result_xls` |
| B6 | **extract / 终态归档** | **控制面** | `dedup_extract` → `mark_events_archived` | merge 引用 → jira 束 | 路径：`jira/{run}/`；DLE：`REMOTE→ARCHIVED`（唯一写入点） |

### 2.C 易混点在流水线上的位置（拍 A/B/C 必看）

```text
  B2  Agent 主机汇总          B5  控制面多 host merge
  ─────────────────          ─────────────────────────
  UNISOC: Scan-Result-GT     两平台: start_log_scan
          scan_result -d              -merge_files_list
  MTK:    start_log_scan -dedup_org   （同一二进制，不同 argv）

  ⚠️ 二者不是同一阶段。v1.4 阻塞正是把 B2 的 GT 误写成「插进 B5」；v1.5 选项 A 已把样板挂回 B5。
```

| 若选… | 接缝挂在哪一格 |
|-------|----------------|
| **A（已选）** | 包 **B5** 现态 merge CLI；GT 留在 **B2** |
| **B** | 改 **B5** 让 unisoc 换独立 merge 工具（须先有多文件契约；GT 现态仍无） |
| **C** | 包 **B2** 的 GT 调用为 Agent Adapter；**不**改 B5 |

平台对照（B1/B2 两列）与 DLE/路径细则见 §3–§4。全路径见下方 [§2.D 完整流程图](#2d-完整流程图mermaid)。

### 2.D 完整流程图（Mermaid）

单张图：**左→右四列泳道**（devices → hosts → 控制平面 → 中心存储）；**上层 = 层 A，下层 = 层 B** 两条平行主链。与 §2.A / §2.B 同信息。高亮 = **B2 @ hosts** vs **B5 @ 控制平面**。

```mermaid
flowchart LR
  subgraph DEV["① devices"]
    direction TB
    Da["层A · 异常日志源"]
    Db["层B · 同左<br/>aee_exp / uniview"]
  end

  subgraph HOST["② hosts / Agent"]
    direction TB
    A1["A1 拉取"]
    HDD[("HDD")]
    A2["A2 发信号"]
    B0["收 scan_now"]
    B1["B1 采集<br/>MTK -m 0 / UNISOC scan_log_gt"]
    B2["B2 主机汇总<br/>MTK -dedup_org<br/>UNISOC Scan-Result-GT -d"]
    B3["B3 UploadManager"]
    B4["B4 EventUploader"]
  end

  subgraph CP["③ 控制平面"]
    direction TB
    A3["A2收 + A3 DLE<br/>【层A止 · 不上中心报表】"]
    TR["SAQ 触发/编排"]
    B5["B5 merge<br/>-merge_files_list<br/>读中心 *_org.xls"]
    B6["B6 extract"]
  end

  subgraph ST["④ 中心存储"]
    direction TB
    Pa["（层A无中心报表）"]
    P1["dedup/{run}/{platform}/"]
    P2["devices/{run}/"]
    P3["merge/{platform}/"]
    P4["jira/{run}/"]
  end

  %% 层 A：只向右，止于控制面
  Da --> A1 --> HDD --> A2 --> A3
  A3 --> Pa

  %% 层 B：唯一「右→左」边 = 触发下发；其余单向向右或写入存储
  TR -->|唯一折返: 下发| B0
  Db --> B0 --> B1 --> B2 --> B3 --> B4 --> B5 --> B6
  B3 --> P1
  B4 --> P2
  B5 --> P3
  B6 --> P4

  classDef confuse fill:#fff3cd,stroke:#856404,stroke-width:2px
  class B2,B5 confuse
```

**如何消交叉（读图约定）**

| 规则 | 本图做法 |
|------|----------|
| 四列左→右 | ① devices → ② hosts → ③ 控制平面 → ④ 中心存储 |
| 层 A / 层 B 分行 | 上：`Da→A1→…→A3`；下：`B0→…→B6`；**不从 HDD 扇出**到 A2 与 TR |
| 禁止锯齿读写 | **无** `P1→B5→P3→B6→P4`；B5/B6 **只写出**到 `P3`/`P4`（读路径写在 B5 节点内文） |
| 产物谁写谁连 | `B3→P1`、`B4→P2`（hosts→存储）；`B5→P3`、`B6→P4`（控制面→存储） |
| 编排 vs 执行 | `TR` 在控制面；执行在 hosts；**仅一条** `TR→B0` 折返边表示 `scan_now` 下发 |

| 泳道 | 干什么 |
|------|--------|
| **① devices** | 日志源 |
| **② hosts** | 拉日志 / 本机 scan·汇总 / copy；含 **B2 GT** |
| **③ 控制平面** | DLE·信号台账、SAQ 触发、**B5 merge**、B6 extract |
| **④ 中心存储** | 只挂路径节点（无计算） |

---

## 3. 分阶段：谁执行、工具、I/O、事实权威

### 3.1 Watcher 实时（跑测中）

| | MTK | UNISOC |
|--|-----|--------|
| **执行方** | Agent `AeeDbHistoryReconciler`（+ inotifyd 兜底） | Agent `UnisocUniviewReconciler` |
| **模块** | `backend/agent/aee/`；`job_session` 按 `device.platform` 路由 | 同左 + `unisoc_reconciler` |
| **输入** | 设备 `db_history` / AEE 目录 | uniview / dropbox·ylog 增量 |
| **输出** | HDD 事件目录；`job_log_signal`；DLE `DETECTED→LOCAL` | 同形；`event_type=UNIVIEW` |
| **事实权威** | **信号流**：`job_log_signal`（ADR-0018）；**事件台账**：`device_log_event`（ADR-0028）；文件在 HDD | 同左 |
| **权威文档** | ADR-0028；`aee/AGENTS.md`；ADR-0032 D8/B5 | 同左 |

QCOM：无 Reconciler / 无采集实现；控制面标 `reconciler_supported=false`（ADR-0032 D9）。

### 3.2 归档·采集（host 级扫 HDD / 问题包）

触发：PlanRun 终态（含 FAILED）或手动/`auto_archive` → 控制面 `scan_now` → Agent。

| | MTK | UNISOC |
|--|-----|--------|
| **执行方** | Agent `ScanRunner` | Agent `UnisocScanRunner` |
| **工具** | `start_log_scan.py -m 0 -d {staging} -side …`（**不是** `-dedup_org`） | `scan_log_gt.py -m sprd`（Monkey-Log-Scan-GT-SPRD） |
| **env** | `STP_DEDUP_SCAN_*` | `STP_UNISOC_LOG_SCAN_*` |
| **输出** | 本机 `Result_*_org.xls`（扫描产物） | 问题包目录（供下一步汇总） |
| **事实权威** | 文件落 Agent 本机；尚未是中心权威 | 同左 |

### 3.3 归档·主机汇总去重（仍是 Agent，单 host）

| | MTK | UNISOC |
|--|-----|--------|
| **工具** | 同一 `start_log_scan` 的 `-dedup_org`（`ScanRunner.run_dedup_org`） | **`scan_result.py -d <dir>`**（Scan-Result-GT） |
| **env** | 同 `STP_DEDUP_SCAN_*` | `STP_UNISOC_SCAN_RESULT_*` |
| **语义** | 对本机已产出的 `_org.xls` 再去重 | 对第一阶段保存根做汇总 → `*_org.xls` |
| **与 merge 的关系** | **等价位次 ≠ 同一阶段**：这是 **host 汇总**，不是控制面多文件 merge | **GT ≡ MTK 的 `run_dedup_org`**（ADR-0032 D7），**不是** `-merge_files_list` |

### 3.4 上送（xls 与事件目录是两条路）

| 对象 | 执行方 | 落点 | 权威 |
|------|--------|------|------|
| scan / 汇总 xls | Agent `UploadManager` | `dedup/{run_id}/{mtk\|unisoc}/{host_id}_*.xls` | 中心文件 + 控制面 `plan_run_artifact`（`run_scan_sync` 登记） |
| 事件目录 | **仅** Agent `EventUploader` | `devices/{plan_run_id}/`（或 spill 路径） | DLE：`UPLOAD_PENDING→REMOTE`；控制面 `upload_task` **只标状态、不拷贝** |

过滤模型（ADR-0025 / 0028）：CIFS 只收 scan 引用的有效子集 + HDD≥95% 溢出；**无**「连续全量上送」。

实现层差异（**不构成 DLE 状态机分叉**，ADR-0032 D10）：MTK 由 `upload_task` 读 xls Path 列精选；UNISOC 可入库即提升 `UPLOAD_PENDING`（#1957）。

### 3.5 控制面 merge（多 host → 分区总表）

| | 内容 |
|--|------|
| **执行方** | 控制面 `dedup_scan.run_merge_sync` / `run_merge_all_platforms_sync`（SAQ `merge_task` 或手动 API） |
| **工具** | **按平台分流（ADR-0032 v1.3 D11）**：MTK 走 `STP_BACKEND_DEDUP_SCAN_*` → `start_log_scan.py -merge_files_list {listfile} -side …`；UNISOC 走 `STP_BACKEND_UNISOC_SCAN_RESULT_PACKAGE_REF`（已发布 `Scan-Result-GT/2026.12.01+`）→ `scan_result.py -merge_files_list {listfile} -o <output_dir>` |
| **输入** | 中心 `dedup/{run}/{mtk|unisoc}/` 下本轮 `*_org.xls`（分平台各一次 merge） |
| **输出** | 本机工具目录中转 → 发布 `dedup/{run}/merge/{platform}/`；登记 `merge_result_xls` |
| **事实权威** | 中心路径 + `plan_run_artifact`；`run_context.merge_platforms` 记逐平台 ok/skip |
| **FAILED** | 自动链 `skipped_failed`；手动可 `allow_failed`（ADR-0028 D2 / #697） |
| **多实例** | merge 为本机 `flock` + 本机工具目录 → **实例绑定**（ADR-0027 清单第 7 条） |

### 3.6 extract 与 DLE 终态归档

| | 内容 |
|--|------|
| **执行方** | 控制面 `dedup_extract.run_extract_sync`（SAQ `extract_task`） |
| **输入** | 必须有本轮 `merge_result_xls`；否则 `dedup_extract_skip_no_merge` |
| **输出** | `jira/{plan_run_id}/` 产物束 |
| **DLE** | **唯一** `REMOTE→ARCHIVED` 写入点 = extract 内 `mark_events_archived`；MTK/UNISOC **同义同判**（D10） |
| **口径** | 无 `merge_result_xls` ⇒ 停在 `REMOTE` 是**事实终态**，不是卡住 |

### 3.7 SAQ 链（控制面编排）

```text
scan_task → upload_task → merge_task → extract_task
```

完备性单位：**(host, platform) 对**（`scan_completeness`），不是「每 host 双平台齐」。细节见 scan-upload-merge 契约。

---

## 4. 易混概念对照表

| 概念 | 宿主 | 做什么 | 不是什么 |
|------|------|--------|----------|
| **采集（Watcher）** | Agent | 设备→HDD；发 signal / 建 DLE | 不是出 `_org.xls`；不是 merge |
| **采集（归档 scan）** | Agent | 扫 HDD/问题包，为汇总准备输入 | MTK 的 `-m 0` ≠ `-dedup_org` ≠ `-merge_files_list` |
| **导出 / 上送** | Agent UploadManager + EventUploader | xls→`dedup/`；事件→`devices/` | 控制面 `upload_task` 不 copy 文件 |
| **主机去重 / 汇总** | Agent | MTK `-dedup_org`；UNISOC **Scan-Result-GT `-d`** | **不是**控制面多 host merge |
| **Scan-Result-GT** | Agent（B2）+ 控制面（B5，`2026.12.01+`） | B2 `scan_result.py -d <dir>` → host `*_org.xls`；B5 控制面 `scan_result.py -merge_files_list <listfile> -o <dir>` → `Result_MergeFiles.xls` | 控制面不得对平铺 `*_org.xls` 调用 `-d`；B2 与 B5 阶段不同 |
| **控制面 merge** | 控制面 | MTK `start_log_scan -merge_files_list` / UNISOC `Scan-Result-GT` `scan_result.py -merge_files_list` 合并多 host `_org.xls` | 不是 Watcher；不是 extract |
| **`start_log_scan` 三种用法** | 看 argv | `-m 0` 本机扫描；`-dedup_org` host 再去重；`-merge_files_list` **仅控制面**多文件合并 | 同一二进制、**三种语义** |
| **dedup（口语）** | 含糊 | 常混指「整条归档链」或「某次去重」 | 精确场合应说：host 汇总 / 控制面 merge / 路径族 `dedup/` |
| **extract / ARCHIVED** | 控制面 | 按 merge 引用抽事件进 jira 束并标 ARCHIVED | 「上送即归档」已否决（D10） |
| **log_signal vs DLE** | 控制面 DB | signal = 异常事件**流**；DLE = 事件生命周期**台账** | 风险计数以 DLE 为主、未链接 signal 为补充 |

**Phase 2 混淆的一句话**：ADR-0033 文案曾把「unisoc 分区的 `DedupMergeEngine`」写成挂 **Scan-Result-GT**——但现态 GT 只做 **Agent 主机汇总（§2 B2）**，控制面 merge 已由 **同一 `start_log_scan -merge_files_list`（§2 B5）** 承担（D3）。二者叠成一个接缝即冲突。

---

## 5. 与 ADR / ownership（X2）的映射

ADR-0053 v0.2 于 2026-09-25 Accepted，Phase A–D 尚未实施；本节更新定义权路由，
前文路径与调用链仍描述现态。内容对象与 DLE 观察分离的完整裁决见
[ADR-0053](../adr/ADR-0053-center-storage-event-dedup.md)，不在汇总页复制一套规范。

ownership 索引（`2026-semantic-ownership.md`）**X2**：日志域四层权威**并存且都对**——缺的是可引用汇总（本文填此位）。

| X2 层 | 回答什么 | 权威锚 | 本文对应 |
|-------|----------|--------|----------|
| **DLE 台账** | 事件在哪、什么状态 | ADR-0028「唯一权威记录」→ `dle-record` | §3.1 / §3.6 |
| **log_signal 流** | 异常事件权威流 | ADR-0018 → `log-signal-stream` | §3.1 |
| **dedup 行为与分区** | 并列流水线、禁止混工具 | ADR-0032 D1 → `dedup-pipeline-behavior` | §2–§3、§4 |
| **中心存储模型** | 上送选择、代表证据、交付登记与留存 | ADR-0062 §5 → `center-storage-model`（2026-11-02 取代 ADR-0053） | 目标已接受、待实施；§3.4–§3.6 为当前链路，三阶段职责仍见 ADR-0025 D4 |
| **merge 执行位置** | 控制面实例绑定 | ADR-0027 第 7 条 → `R-merge-locus` | §3.5 |
| **merge 消费关系** | merge 消费谁的产物 | scan-upload-merge 契约 → `R-merge-consumes-log` | §3.5 |
| **工具宿主分层** | Tier1/2/3 | ADR-0033 D1 → `R-tool-hosted-by-tier` | 采集=Tier2；merge=Tier1 |
| **跨进程契约** | SAQ / 完备性 / 路径 | `2026-scan-upload-merge-contract.md` | §3.7 |

**产品类 B（终端日志链）**：平台深嵌自研核心（DLE、编排、状态机）；厂商 CLI **不入仓**；Adapter 为薄接缝（Phase 2 选项 A：B5 `StartLogScanMergeEngine` 已落地）。

---

## 6. Phase 2 A/B/C：语义前提（**已选定 A**）

背景：v1.4 阻塞——不得把 Scan-Result-GT（B2）写成控制面 `DedupMergeEngine`。**2026-09-19 Owner 选定 A**（ADR-0033 v1.5；Agent Note `2026-09-19-adr0033-phase2-option-a`）。

| 选项 | 语义上意味什么 | 与现态权威的关系 | 状态 |
|------|----------------|------------------|------|
| **A** | 包 **§2 B5** 现态控制面 merge CLI（`start_log_scan -merge_files_list`）；GT **继续只做** **§2 B2** Agent host 汇总 | **行为不变**；样板=ACL 接缝，工具仍 D3 | **已选** |
| **B** | 改 **§2 B5**：unisoc 控制面改用**独立** merge 工具 | **修订 ADR-0032 D3**；GT 现态仍无多文件 merge | 未选 |
| **C** | 包 **§2 B2** Agent 侧 GT Adapter | 兑现「GT 适配器」字面；**不**改 B5 | 未选（可另开） |

```text
  §2 B2  Agent 主机汇总              §2 B5  控制面多 host merge
  ┌─────────────────────┐           ┌──────────────────────────┐
  │ MTK: -dedup_org     │           │ 两平台: -merge_files_list │
  │ UNISOC: GT -d       │ ────────► │ （D3 同一工具）            │
  └─────────────────────┘           └──────────────────────────┘
       ▲ C 可另挂                         ▲ A 已挂这里
                                          B = 拆掉「同一工具」、unisoc 另挂
```

---

## 7. 非目标与已知过渡例外

**选项 A 本轮明确不做**

- 不做包存储 / Phase 3 / 修订 D3（B）/ 以 GT Adapter 当 Phase 2 主样板（C）
- 不改 `run_merge_sync` 的编排位置与 merge 产物语义（仅 argv 经 B5 薄引擎）

**已落地（v1.5）**：`backend/services/dedup/` 薄 `DedupMergeEngine`（`StartLogScanMergeEngine`）

**已知过渡例外（ADR-0033 §5.4）**

| 例外 | 形态 | 边界 |
|------|------|------|
| 展锐三族 | 中心 `tools/{name}/` **未打包源码目录** + 私有路径 env | 仅这三族；不得扩散；不得再增工具私有 env 键 |
| 族名 | `Start-Log-Scan` / `Monkey-Log-Scan-GT-SPRD` / `Scan-Result-GT` | 终态仍是 Package Store；**2026-09-22 评估：§5.4 已触发**（条件 4·多站点；[`评估笔记`](../notes/architecture/2026-09-22-adr0033-package-store-multisite-trigger.md)；实现 [#3075](https://github.com/DUElost/stability-test-platform/issues/3075)） |

**其他已知边界**

- merge 多实例无跨路径互斥（0027 §7）——登记限制，非本汇总可解
- QCOM 无采集实现
- 列名归一（UNISOC→MTK 表头）靠 merge 工具内部行为；漂移时 WARNING、不阻断发布（契约 #2256）

---

## 8. 权威索引（速查）

| 主题 | 文档 / 代码 |
|------|-------------|
| 并列双轨 + D3 同一 merge | [ADR-0032](../adr/ADR-0032-unisoc-mtk-parallel-dedup-pipelines.md) |
| 过滤上送 + DLE | [ADR-0025](../adr/ADR-0025-phase4-architecture-alignment.md)、[ADR-0028](../adr/ADR-0028-device-log-event-and-continuous-upload.md) |
| merge 实例绑定 | [ADR-0027](../adr/ADR-0027-control-plane-horizontal-scaling.md) 清单第 7 |
| 工具结构 / Phase 2 选项 A | [ADR-0033](../adr/ADR-0033-tool-kit-ecosystem-integration.md) v1.11；[选项 A Note](../notes/architecture/2026-09-19-adr0033-phase2-option-a.md)；[§5.4 包存储评估·已触发](../notes/architecture/2026-09-22-adr0033-package-store-multisite-trigger.md) |
| 跨进程契约 | [`2026-scan-upload-merge-contract.md`](./2026-scan-upload-merge-contract.md) |
| 上送时序图 | [`2026-adr-0025-log-flow-sequence.md`](./2026-adr-0025-log-flow-sequence.md) |
| ownership X2 | [`2026-semantic-ownership.md`](./2026-semantic-ownership.md) §1 |
| 全链地图 / 逻辑坐标 | [`2026-device-log-chain-contract.md`](./2026-device-log-chain-contract.md) |
| Agent scan | `backend/agent/scan_runner.py`、`unisoc_scan_runner.py`、`upload_manager.py`、`event_uploader.py` |
| 控制面 | `backend/services/dedup_scan.py`、`dedup_extract.py`、SAQ tasks |

**冲突处理**：代码/测试与本文或 ADR 散文不一致时，以代码与测试为准，并回写权威文档。
