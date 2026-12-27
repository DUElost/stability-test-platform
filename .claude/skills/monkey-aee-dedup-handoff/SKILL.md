---
name: monkey-aee-dedup-handoff
description: MTK Monkey 长稳专项 AEE 事件日志跨 PlanRun 去重汇总、15.4 代表证据导出与厂商 Jira 表单回填 SOP（人工显式调用；展锐改走 unisoc-stability-result-collect）。
disable-model-invocation: true
---

# Monkey AEE 日志去重汇总与 Jira 交付 SOP

> 权威细节（阶段划分、计数口径、缺口与建设建议）见
> `docs/operations/2026-10-30-monkey-aee-jira-handoff-reference.md`；日志链术语以
> `docs/design/2026-log-chain-global-semantics.md` §4 为准，存储角色以
> `docs/design/2026-storage-roles-and-aliases.md` 为准，扫描/上送/合并协议以
> `docs/design/2026-scan-upload-merge-contract.md` 为准。本文只写触发、顺序、命令模板与红线，不重复定义协议。
> 校准来源：2026-11-05（run 1179/1193/1195/1198、1190/1196、1200）与 2026-11-12（P535AA 四 run、8 个 build）实跑。
> 按需参考：全量踩坑细则与数据形状见 [pitfalls-and-schemas.md](pitfalls-and-schemas.md)；`scripts/` 下 6 个清洗版实跑脚本清单一览与红线见 [scripts-guide.md](scripts-guide.md)。
> 展锐（UNISOC）PlanRun / `dedup/<run>/unisoc/` / Yloginfo 布局：停止本流程，改走
> `unisoc-stability-result-collect`。

适用条件：一个或多个 **MTK** Monkey 长稳 PlanRun 需要合成一份 Jira 输入；事件日志可能在中心存储、也可能仍留在 Agent host；共享交付根可写。

> 警告：本流程会向 Jira 交付共享根写入目录与表单，写错目录会污染下游 Jira 输入且难以从目录反查来源。执行者必须先向 Owner 确认下节「前置检查」的全部四项；执行者不得自行推断目标目录名与日期、不得未备份覆盖既有表单或事件目录、不得沿用其他会话的授权。
>
> 主路选择：执行者必须优先评估控制面 B11 平台化交付链路（`/api/v1/jira/handoff/preflight`、`bundles`、`export`，或前端 `/issue-tracker?tab=handoff`）。只有在覆盖率门禁未满足或跨批次离线补差场景下，执行者才可以转入下节的离线补扫兜底流程。

## 0. 术语与路径（本 SOP 内的限定语）

「中心存储」在本流程可能指两处不同存储，误写根目录会改变操作结果，故按下表区分：

| 本 SOP 用语 | 含义 | 本机路径 | 用途 |
|---|---|---|---|
| 日志分享盘（中心存储日志根） | 角色 4 的日志盘 | `/mnt/stp-log`、`/mnt/stp-aee` | 只读来源：`devices/<run>/`、`dedup/<run>/` |
| Jira 交付共享根 | 厂商消费的共享盘（15.4） | `/mnt/jxtinno-sonic` | 写入目标：`<folder>/<串号>/aee_exp/<事件目录>/` |
| 厂商机挂载路径 | 厂商侧同一共享盘的挂载点 | `/home/jxtinno/sonic_tinno/...` | 表单 `Path` 字段必须用它 |
| Agent host | 跑 Agent 的 Linux 机 | 短后缀记法，如 `.83`、`.86`、`.92` | `LOCAL` 事件来源 `/mnt/hdd/aee_events/<folder>/` |
| PG | 业务库 | `device_log_event`（DLE 台账） | 事件观测的唯一权威来源 |
| 扫描工具 | `start_log_scan.py` | 见 §1 | `-m 0` 本机扫描 / `-dedup_org` 离线去重 |

UNC 写作 `\\172.21.x.x\jxtinno\sonic_tinno\<folder>\`（脱敏形态，实际地址现场确认）。执行者不得在文档、PR 正文、issue 评论或脚本注释里写内网主机 IP 全地址；用 `.NN` 短后缀或 `172.21.x.x`。

变量约定（执行者在工作目录内统一使用，不得在步骤间改义）：

| 变量 | 含义 |
|---|---|
| `$WORK` | 本批次工作目录，如 `/home/debian13/tmp/<campaign>_<yyyymmdd>` |
| `$STAGING` | `$WORK/events`，暂存的最小事件集，层级 `<serial>/aee_exp/<entry>/` |
| `$TARGET` | `/mnt/jxtinno-sonic/<folder>`，Jira 交付共享根下的本批次目录 |
| `$CONS` | 某 build 的合并输入表 `$WORK/<build>/merge_input/<build>_org.xls` |
| `CUT` | 快照截止时间，格式 `YYYY-MM-DD HH:MM:SS+08` |
| `<首轮 started_at>` | 首轮 run 的 `started_at`，本次/基线拆分的下界 |

## 1. 前置检查

按 `prod-db-readonly-diagnose` skill 以只读角色直连 PG，目标取自站点当前权威配置，凭据经环境变量传入；执行者不得把连接串或口令写入命令行、脚本、文档或 PR diff。

- [ ] **确认 run 集合与终态**：查 `plan_run` 与 `job_instance`，记录每个 run 的状态、起止时间、作业数与中止原因。
      查法（`<runs>` 是逗号分隔的 run id）：
      ```sql
      SELECT pr.id, pr.status, p.name AS plan_name, pr.started_at, pr.ended_at,
             pr.total_job_count, pr.completed_job_count, pr.failed_job_count,
             pr.aborted_job_count, pr.build_version, pr.plan_id
      FROM plan_run pr JOIN plan p ON p.id=pr.plan_id
      WHERE pr.id IN (<runs>) ORDER BY pr.id;
      ```
      预期：同一 build 的 run 集合完整，包含中止尝试与补跑；`RUNNING` 的 run 单独标出。
- [ ] **确认事件观测面**：查 `device_log_event` 的 `state` 分布与跨 run 重叠。
      查法：
      ```sql
      SELECT plan_run_id, state, count(*), count(DISTINCT serial)
      FROM device_log_event WHERE plan_run_id IN (<runs>) GROUP BY 1,2 ORDER BY 1,2;

      WITH e AS (
        SELECT plan_run_id, serial,
               split_part(local_path,'/',array_length(string_to_array(local_path,'/'),1)) AS entry
        FROM device_log_event WHERE plan_run_id IN (<runs>)
      ), k AS (
        SELECT serial, entry, array_agg(DISTINCT plan_run_id ORDER BY plan_run_id) AS runs
        FROM e WHERE entry <> '' GROUP BY 1,2
      )
      SELECT runs::text, count(*) FROM k GROUP BY runs ORDER BY count(*) DESC;
      ```
      预期：能解释「早期 run 独有事件」的条数与来源；`PULL_FAILED` 行数单独记录。
- [ ] **确认 build 与产品命名**：build 取锚点 run 的 `run_context.device_builds` 逐设备映射，产品前缀取 `device.product`。
      查法：
      ```sql
      SELECT d.serial,
             (pr.run_context->'device_builds'->>ji.device_id::text) AS build
      FROM plan_run pr JOIN job_instance ji ON ji.plan_run_id=pr.id
      JOIN device d ON d.id=ji.device_id WHERE pr.id=<锚点run>;

      SELECT DISTINCT d.product, d.model, d.build_display_id
      FROM job_instance ji JOIN device d ON d.id=ji.device_id
      WHERE ji.plan_run_id IN (<runs>);
      ```
      预期：每个串号有 build；产品前缀与 `device.product` 一致（`MLD-NX3Carrier` 的判别见 `docs/notes/feature/2026-10-15-device-product.md`）。
- [ ] **向 Owner 确认四项并等回复**：① 按哪些 run 合并去重（建议含早期中止 run 的独有事件）；② 快照截止时间与 `RUNNING` run 是否按快照处理；③ 目标目录名中的日期（`<product>_<build>_<日期>_MonkeyAEEinfo`，同一 build 只建一个目录）；④ 是否并入既有目录、是否纳入基线事件、缺失事件是否补拉。
      查法：把上三步的表格与建议选项一屏列出，不自行拍板。历史里目录日期被多次改（`1102`→`1029`、`1102`→`1103`、统一 `1106`），执行者不得按首轮日期推断。
- [ ] **确认磁盘与工具**：`df -h /home/debian13` 有余量；`/home/debian13/Start-Log-Scan/venv/bin/python` 与 `/home/debian13/start-log-scan-releases/2.1.0/venv/bin/python` 均可 `import xlrd, xlwt`；`soffice` 在场。
      预期：两个 venv 的 `xlrd`/`xlwt` 均可用（实测 2.0.2 / 1.3.0）。

## 2. 标准作业流程（SOP）

按顺序执行以下步骤。每步只做一个动作；会改变状态的步骤后写「预期：」。

### 阶段 A：冻结快照并构建事件主清单

1. 取当前时刻作为快照截止 `CUT`（格式 `YYYY-MM-DD HH:MM:SS+08`），后续所有查询带 `detected_at <= '<CUT>'`。
   预期：`CUT` 写入工作目录的 `master_frozen.json` 元数据，全流程只用它。

> 警告：对 `RUNNING` 的 run，不冻结会让扫描期间新增的事件混入不同批次查询，产出不可复核的拼接表。执行者不得用多次未冻结查询的结果拼表。

2. 拉取冻结窗口内的 DLE 观测并写 `master_frozen.json`。查法：
       ```sql
       SELECT plan_run_id, serial, host_id, state, coalesce(size_bytes,0)::bigint,
              split_part(local_path,'/',array_length(string_to_array(local_path,'/'),1)) AS entry,
              coalesce(remote_path,''), local_path,
              to_char(detected_at,'YYYY-MM-DD HH24:MI:SS')
       FROM device_log_event
       WHERE plan_run_id IN (<runs>) AND detected_at <= '<CUT>'
       ORDER BY plan_run_id, detected_at;
       ```
       每行按 `(serial, entry)` 归并，记录 `runs[]`、`build`、`center`（`remote_path` 且 `os.path.isdir` 为真）、`local`、`host`、`size`。`entry` 为空的行（多为 `PULL_FAILED`）跳过并另记缺失清单。
       预期：唯一事件数等于 SQL 的 `count(DISTINCT (serial, entry))`；每个唯一事件标注来源为「中心存储已有」或「需从 Agent host 拉取」。

3. 按 build 分组统计并回报 Owner。
   预期：每 build 的设备数、唯一事件数、中心已有数、需 host 拉取数、估算大小一屏可读。

### 阶段 A2：优先复用中心存储已有 `*_org.xls`（含 `_rounds/`）

> 警告：只读扁平目录 `dedup/<run>/mtk/` 会漏掉 `dedup/<run>/_rounds/<round_id>/mtk/` 已完成的扫描报表，并把已扫事件误判为缺失而拉回控制面重解。执行者不得跳过本阶段直接全量拉取 `.dbg` 到控制面。

3a. 联合扫描目标 PlanRun 在中心存储日志根 `/mnt/stp-log/dedup/<run>/mtk/` 与 `/mnt/stp-log/dedup/<run>/_rounds/*/mtk/` 下的全部 `*_org.xls`。
    查法：
    ```bash
    find /mnt/stp-log/dedup/<run>/mtk /mnt/stp-log/dedup/<run>/_rounds -name '*_org.xls' 2>/dev/null | sort
    ```
    预期：得到全部 `*_org.xls` 路径清单（含 0 字节文件）。

3b. 跳过 0 字节文件与损坏工作簿，得到可用工作簿清单。
    预期：可用工作簿清单不含 0 字节文件与无法打开的文件。

3c. 记录被跳过的 0 字节 `*_org.xls` 路径。
    预期：0 字节路径单独留档。

3d. 按 `(serial, entry)` 与最新 mtime 聚合可用工作簿中的既有解析行。
    预期：得到中心存储已覆盖的 `(serial, entry)` 集合与真实缺失差集。

3e. 如果真实缺失差集为空，停止阶段 B 与阶段 C，直接携中心存储已有解析行进入阶段 D。

3f. 如果真实缺失差集超过 500 条，停止本机控制面拉取，改为通过控制面触发缺失 Agent host 本地补扫（`POST /api/v1/plan-runs/<run_id>/dedup/scan`）；只有远端补扫不可用且经 Owner 确认后，执行者才可以进入阶段 B 与阶段 C。

### 阶段 B：暂存差集事件目录

> 警告：执行者必须仅对阶段 A2 确认的真实缺失差集执行以下阶段 B 与阶段 C，不得把已在中心存储 `*_org.xls` 中存在的事件重复拉回控制面解压；重复拉取会占用控制面磁盘与解压时间。

4. 对每个「中心存储已有」的差集事件，复制 `BUILD_INFO`、`ZZ_INTERNAL` 与 `*.dbg` 到 `$STAGING/<serial>/aee_exp/<entry>/`。
   预期：每个事件目录至少有一个 `.dbg`；`-m 0` 扫描只需这三样即可产出 `_org.xls` 与 `.DEC/__exp_main.txt`（2026-11-12 最小文件集实测）。

5. 对每个「需从 Agent host 拉取」的差集事件，按 host 与根目录分组，用 tar 流拉取。命令模板：
       ```bash
       ssh -o BatchMode=yes -o StrictHostKeyChecking=no android@<host-ip> \
         "cd '<root>' && tar --ignore-failed-read -cf - \
           '<serial>/aee_exp/<entry>/BUILD_INFO' \
           '<serial>/aee_exp/<entry>/ZZ_INTERNAL' \
           '<serial>/aee_exp/<entry>'/*.dbg" \
         | tar -C "$STAGING" -xf -
       ```
       `<root>` 由 `local_path` 在 `/<serial>/aee_exp/` 处切分得到；解压根必须是 `$STAGING`，因为 tar 内的路径已含 `<serial>/aee_exp/<entry>/`。
       预期：`$STAGING` 下每个事件目录都有 `.dbg`；缺失 `.dbg` 的事件单列复核。

6. 复核 host 侧事件目录存在性（逐 host 一次 SSH）：
       ```bash
       ssh ... android@<host-ip> \
         "while IFS= read -r p; do [ -d \"$p\" ] && echo OK || echo MISSING; done"
       ```
       预期：全部 `OK`；`MISSING` 的事件记入缺失清单，不静默丢弃。

### 阶段 C：差集扫描

> 警告：MTK `.dbg` 解压为 `.DEC` 体积膨胀约 7.3 倍，且本机根分区 `/` 与 Swap 及生产 PostgreSQL 共用同一块系统 NVMe。执行者不得在同一目录并发启动多个 `start_log_scan.py` 实例，也不得在 `/` 剩余空间不足「差集 `.dbg` 总大小 × 8 + 20 GB」时原地全量解压；否则会打满 `/` 并触发生产 PostgreSQL 异常恢复。

7a. 检查目标磁盘余量（查法：`df -h "$STAGING" /mnt/stp-aee`）。
    预期：目标盘剩余空间大于「差集 `.dbg` 总大小 × 8 + 20 GB」（流式清理模式大于 20 GB）。

7b. 确认无同目录在途扫描进程（查法：`ps -ef | grep start_log_scan.py | grep -v grep`）。
    预期：输出中没有使用同一目标目录的 `start_log_scan.py` 进程。

7c. 如果已部署 V2.1.2+，以单实例方式运行 `-m 0` 扫描，并加入 `--clean-dec`、独立物理盘临时目录 `--work-dir /mnt/stp-aee/tmp/scan_work` 与 `nice -n 15` 降权：
       ```bash
       cd /home/debian13/start-log-scan-releases/<version>
       nice -n 15 ./venv/bin/python start_log_scan.py -m 0 -d "$STAGING" -p SH -end \
         --clean-dec --work-dir /mnt/stp-aee/tmp/scan_work -w 2 \
         > "$WORK/scan.log" 2>&1
       ```
       预期：`$STAGING/Result_None_None_MonkeyAEE_SH_<ts>_org.xls` 存在且行数等于差集事件数；`/` 剩余空间始终高于 20 GB。

7d. 如果未部署 V2.1.2+，执行者必须把 `$STAGING` 迁至独立盘 `/mnt/stp-aee`。
    预期：`$STAGING` 位于独立盘 `/mnt/stp-aee` 下。

7e. 如果未部署 V2.1.2+，执行者按每批不超过 300 个 `.dbg` 分批以单实例方式运行 `-m 0` 扫描。
    预期：每批产出 `_org.xls` 且行数等于该批事件数；`/` 剩余空间始终高于 20 GB。

7f. 如果未部署 V2.1.2+，执行者在每批产出 `_org.xls` 后立即清理该批 `.DEC`。
    预期：该批 `.DEC` 已清理，`/` 剩余空间始终高于 20 GB。

> 警告：下一步的 `-dedup_org` 只有 V2.1.0 安装产出 `*_members.json`。执行者不得用 `/home/debian13/Start-Log-Scan`（V2.0.9）跑 `-dedup_org` 后期待成员映射。

### 阶段 D：合并输入表与离线去重

8. 按每个 build 生成一份合并输入表 `<build>_org.xls`，列为（顺序与表头逐字一致，`ExpType ` 带尾空格）：
       `Id, Path, Version, ExpTime, ExpClass, "ExpType ", CurProcess, Package, Detail, CausedBy, extraTag, Count, Activity, DeviceId, Rom_Ram`。
       其中 `Path` = `$TARGET/<serial>/aee_exp/<entry>/`，`Version` = build，`Count` = 1，`DeviceId` = 串号，其余字段取该事件在扫描 `_org.xls` 中的行。按 `ExpTime` 升序排序。
       预期：行数等于该 build 的唯一事件数；`Path` 全部落在交付共享根。

9. 运行离线去重：
       ```bash
       cd /home/debian13/start-log-scan-releases/2.1.0
       ./venv/bin/python start_log_scan.py -dedup_org "$CONS" -side shanghai \
         > "$WORK/dedup_org.log" 2>&1
       ```
       预期：同目录产出 `<base>_dedup_org_<ts>.xls`（问题行）与 `<base>_dedup_org_<ts>_members.json`（成员映射、过滤原因、分组统计）。

10. 读 `*_members.json`，按 `rows[].branch` 区分 `grouped` 与 `filtered`（`filter_reason` 多为 `discard_dbg_package` / `not_in_pkglist`），记录过滤条数。
    预期：`stats` 的分组数、成员数、过滤数与表单行数一致。

### 阶段 E：分组、本次/基线拆分与代表选择

11. 按 `groups[]` 构建 `groups_final.json`：每个问题记录 `count`（发生次数）、`device_count`（`device_ids` 去重数）、`device_ids`、`runs`、`first`/`last`、`rep_key`、`rep_source`、`target_exists`。
    预期：`sum(count)` 等于 `grouped` 成员数；`device_count` 等于 `device_ids` 长度。

12. 以 `<首轮 started_at>` 为界做本次/基线拆分：`ExpTime >= <首轮 started_at>` 为「本次」，更早为「基线」；`ExpTime` 为 2010 类占位值（如 `RebootException`）时回退用该事件的 `detected_at` 判定。问题类别记「本次 / 混合 / 仅基线」。
    预期：三类计数之和等于问题数；「仅基线」问题单独标注，供 Owner 决定是否提交 Jira。

13. 选代表：混合问题优先取「本次」最早事件，其余取最早事件；记录代表源路径、大小（排除 `*.DEC`）与文件数。
    预期：每个问题恰有一个代表事件目录，且源目录可读。

### 阶段 F：生成去重汇总工作簿

14. 生成 5 页工作簿：概览、问题汇总、代表日志清单、全部事件、口径说明。概览写快照时刻、run 列表、唯一事件数、问题数、本次/基线、过滤数、缺失数、目标目录与交付状态；口径说明写去重键、归并规则、Count/DeviceCount 口径、代表选择、目标目录规则、运行状态与待确认项。
    预期：问题汇总行数等于去重后问题数；代表日志清单行数等于问题数。

15. 导出 `.xls` 与 `.xlsx`（`soffice --headless --convert-to xlsx`）、三张明细 CSV、`manifest.json`，复制到稳定目录 `/home/debian13/<campaign>_<yyyymmdd>/`。
    预期：`manifest.json` 含 `snapshot_cutoff`、build 列表、逐问题事件清单与计数；目录可读。

### 阶段 G：复制代表日志到交付共享根

> 警告：本阶段写 Jira 交付共享根。执行者必须先确认 `TARGET` 目录名与 Owner 授权的「新建 / 并入」；执行者不得覆盖既有事件目录。目录已存在且内容一致时跳过，不一致时先报差异。

16. 对每个代表事件，整目录复制到 `$TARGET/<serial>/aee_exp/<entry>/`。中心存储来源用本地 tar；Agent host 来源用：
       ```bash
       ssh ... android@<host-ip> "cd '<root>' && tar -cf - '<serial>/aee_exp/<entry>'" \
         | tar -C "$TARGET" --no-same-owner --touch -xf -
       ```
       解压根必须是 `$TARGET`（不是 `$TARGET/<serial>/aee_exp`）。
       预期：目标目录含 `BUILD_INFO` 且有 `mobilelog/` 或 `*.dbg`；无 `*.DEC` 残留。

17. 把该事件扫描产出的 `*.DEC`（含 `__exp_main.txt`）复制到目标目录；已存在同名目录且已有 `__exp_main.txt` 时跳过。
    预期：每个代表目录恰有一个含 `__exp_main.txt` 的 `.DEC` 目录。

18. 逐目录核对文件数与字节数（排除 `*.DEC`），写入 `copy_manifest_*.tsv`。
    预期：全部一致；不一致的目录重传或标记失败，不得只报「复制完成」。

### 阶段 H：产出或回填 Jira 表单

19. 若 Owner 已在共享目录用厂商工具生成表单，走回填路径：
    1. 取该目录按 mtime 最新的 `Result_None_None_MonkeyAEE_SH_*.xls`。
    2. 逐行按 `Path` 解析 `(serial, entry)`，映射到问题分组；精确匹配失败时按同串号 + 事件时间前缀回退（同秒副本如 `..._110843_32412` 与 `..._110843_271` 属同一次发生，不得重复计数）。
    3. 备份原件为 `.xls.bak-<ts>` 并核对 md5。
    4. 写 `*_counted.xls`：保留全部列与行，仅把第 11 列 `Count` 与第 13 列 `DeviceCount` 改为分组值。
    5. 用临时文件 + `mv` 原子替换共享表单，回读 md5 与行数，写 `count_sync_*.tsv` 逐行旧值/新值账本。
       预期：行数不变、`sum(Count)` 等于 `grouped` 成员数、md5 与本地回填文件一致、备份 md5 与原件一致。

20. 若由本流程直接生成表单，写 `Result_None_None_MonkeyAEE_SH_<ts>.xls`：`Path` = `/home/jxtinno/sonic_tinno/<folder>/<serial>/aee_exp/<entry>/<dec>/__exp_main.txt`，`Count` = 分组 `count`，`DeviceCount` = 分组 `device_count`，`Version` = build，其余字段取问题行的代表行。
    预期：行数等于问题数；每个 `Path` 映射到本机 `/mnt/jxtinno-sonic/...` 后 `os.path.isfile` 为真。

21. 更新汇总工作簿概览的「交付状态」与「Jira 表单」两行，写明表单文件名、行数、Count 合计、备份名；重新导出 `.xlsx` 与 CSV。
    预期：汇总表与共享表单计数一致。

## 3. 后置验证

按顺序核对，任一项不满足不得报完成：

1. `master_frozen.json` 的唯一事件数、各 build 事件数、缺失清单与前置检查的 SQL 结果一致。
2. 扫描 `_org.xls` 行数等于唯一事件数；`*_members.json` 的 `grouped + filtered` 等于扫描行数。
3. 每份 Jira 表单行数等于该 build 的问题数；`sum(Count)` 等于 `grouped` 成员数；`sum(DeviceCount)` 可由 `device_ids` 复算。
4. 每个表单 `Path` 映射到本机路径后存在；UNC 与目标目录名不含内网 IP 全地址。
5. `copy_manifest_*.tsv` 全部 `ok`，目标目录无 `.DEC` 之外的半成品、无覆盖既有目录。
6. 共享表单有原件备份且 md5 匹配；`count_sync_*.tsv` 与 `manifest.json` 已归档到稳定目录。
7. 汇总工作簿 5 页可读，概览的交付状态与文件系统现状一致。

## 4. 踩坑守卫（负向约束）

以下为全程必守红线；进入阶段 D/G/H、回填厂商表单、排查 `CurProcessNone` / `PULL_FAILED` / 0 字节 `*_org.xls` 或核对列序与工具参数时，执行者必须读取 [pitfalls-and-schemas.md](pitfalls-and-schemas.md) 中的全量 21 条细则：

- **执行者不得自行推断目标目录名与日期**，也不得在未备份时覆盖既有表单或事件目录。
- **执行者不得跳过中心存储 `_rounds/` 复用而把全量 `.dbg` 拉回控制面重扫**，也不得在同一目录并发启动多个 `start_log_scan.py` 实例。
- **执行者不得把厂商表单原始 `Count` 当异常总数**，也不得把合并输入表第 13 列（`DeviceId`）与 Jira 表单第 13 列（`DeviceCount`）混写。
- **执行者必须把表单 `Path` 写成厂商机挂载路径** `/home/jxtinno/sonic_tinno/...`，不得写入本机挂载路径 `/mnt/jxtinno-sonic/...`。
- **执行者不得把内网主机 IP 全地址、PG 连接串、口令或 token 写入脚本、命令行、文档或 PR diff**。
- **执行者不得把「复制完成」「命令退出码 0」当作验证通过**，必须完成 §3 逐项核对。

## 附录：按需参考

- **关键数据形状与全量踩坑细则**（去重键、归并规则、`*_members.json`、列序、两份扫描工具路径）：[pitfalls-and-schemas.md](pitfalls-and-schemas.md)。
- **固化参考脚本（`scripts/`）**（6 个清洗版 `per-build` 样本脚本清单、数据链与使用红线）：需要对照复用样本脚本时读取 [scripts-guide.md](scripts-guide.md)。
