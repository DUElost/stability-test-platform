---
name: unisoc-stability-result-collect
description: 展锐（UNISOC）稳定性专项 PlanRun 结果收取、模式前检（DEDUP_FIRST 与存量 CURRENT 分流）、B11 控制面 15.4 Yloginfo 交付与终稿核对 SOP（人工显式调用；MTK AEE 改走 monkey-aee-dedup-handoff）。
disable-model-invocation: true
---

# 展锐稳定性结果收取 SOP

> 协议权威：扫描、上送与控制面 merge 契约见
> `docs/design/2026-scan-upload-merge-contract.md`（ADR-0062 v2.2 阶段 C / D6A、ADR-0032 D11）；
> 存储与部署角色见 `docs/design/2026-storage-roles-and-aliases.md`；
> 设备日志链术语见 `docs/design/2026-log-chain-global-semantics.md` §4。
> 执行者只读查询 PG 时必须走 `prod-db-readonly-diagnose` skill。
> 校准来源：2026-12-02 存量 `CURRENT` 实跑（13gong/15gong），以及 2026-12-21 至 2026-12-29 生产 `DEDUP_FIRST` + B11 实跑（P532AA 与 P525AA 物料 E，关联 `#4529`、`#4675`、`#4677`、`#4731`、`#4707`、`#4266`）。

适用条件：目标稳定性专项 PlanRun 的设备平台为展锐（UNISOC / SPRD），执行者完成运行模式前检后，按 `DEDUP_FIRST` 主路径（B11 控制面交付）或存量 `CURRENT` 兼容路径向 Jira 交付共享根（15.4）交付 Yloginfo 目录与去重表单。

> 警告：本流程会 abort 仍在 `RUNNING` 的 PlanRun，并向 `/mnt/jxtinno-sonic/<folder>/` 写入代表证据目录与去重表单。执行者必须先完成 §1「前置检查与模式分流」，并取得 Owner 对 PlanRun 集合、快照口径、目标目录名及合并策略的明确确认；执行者不得自行推断目录日期或批次后缀，不得未确认覆盖既有批次目录，不得将 MTK `start_log_scan` 用于展锐控制面 merge，也不得在未获 Owner 授权时直接修改生产 PG 数据。

## 0. 术语与路径（本 SOP 内的限定语）

| 本 SOP 用语 | 含义 | 本机路径 / 约定 | 用途 |
|---|---|---|---|
| 日志分享盘 | 中心存储日志根（角色 4，`STP_AEE_NFS_ROOT`） | `/mnt/stp-log`、`/mnt/stp-aee` | `DEDUP_FIRST` 的 `dedup/<run>/_rounds/`、`evidence/`、`_meta/`；存量 `CURRENT` 的 `dedup/<run>/unisoc/`、`devices/<run>/` |
| Jira 交付共享根 | 厂商消费共享盘（15.4） | `/mnt/jxtinno-sonic` | 写入 `<folder>/<serial>/<entry>/` 与终稿 `.xls` |
| 厂商机挂载路径 | 厂商侧同一共享盘挂载点 | `/home/jxtinno/sonic_tinno/...` | 终稿表单 `Path` 列必须使用该前缀 |
| Agent host | 跑 Agent 的 Linux 主机 | 短后缀 `.NN` | SSH `android@<host-ip>`；`DEDUP_FIRST` 不可变本地缓冲 `/mnt/hdd/aee_events/uniview_events/<run>/<folder>/<serial>/` |
| 汇总与匹配工具 | `Scan-Result-GT` | `DEDUP_FIRST` 与 B11 必须 `>= 2.0.0`（建议 `2.1.3+`，`release.json` 中 `git_dirty=false`）；存量 `CURRENT` 必须 `2026.12.01+` | Agent S4 离线 `-d`；控制面 `shadow_merge` `-match_issues`；控制面与 B11 `-merge_files_list` |
| Yloginfo 布局 | 展锐 15.4 交付目录形态 | `{folder}/{serial}/{entry}/` | 无 `aee_exp/` 子目录，无 `.dbg` / `.DEC` 解包目录 |

专项与目录名中缀对照（向 Owner 确认前缀、日期与批次后缀后套用）：

| 专项 | 目录中缀 | 常见报表形态 |
|---|---|---|
| Monkey | `MonkeyYloginfo` | Assert / JE / NE / ANR / SR 混杂 |
| 开关机 | `PowerCycleYloginfo` | 以重启类异常为主 |
| 休眠唤醒 | `SleepYloginfo` | 常仅 `SR`（如 `Reboot.103000002`）；不能按扫描失败判定 |

## 1. 前置检查与模式分流（必做）

执行者必须先按 `prod-db-readonly-diagnose` 以只读角色直连 PG，按顺序执行以下检查：

1. 查询目标 PlanRun 的状态、根计划关系与设备数（`<runs>` 为逗号分隔的 PlanRun id）：
   ```sql
   SELECT pr.id, pr.root_plan_run_id, pr.status, p.name AS plan_name,
          pr.started_at, pr.ended_at,
          (SELECT count(DISTINCT device_id) FROM plan_run_target_device t
           WHERE t.plan_run_id = pr.id) AS n_dev
   FROM plan_run pr
   JOIN plan p ON p.id = pr.plan_id
   WHERE pr.id IN (<runs>)
   ORDER BY pr.id;
   ```
   预期：每条 PlanRun 的根计划 id、专项名、设备数与状态（`RUNNING` / 终态）已记录。

2. 查询目标 PlanRun 的展锐分区模式与结算态（**适用模式前检**）：
   ```sql
   SELECT plan_run_id, platform, mode, written_at, shadow_settled_at
   FROM partition_mode
   WHERE plan_run_id IN (<runs>)
   ORDER BY plan_run_id, platform;
   ```
   预期：明确每条 PlanRun 的 `platform` 与 `mode`（`DEDUP_FIRST`、`CURRENT` 或无记录）。

3. 如果目标 PlanRun 仅包含 `mtk` 平台（无展锐设备或无 `unisoc` 分区），停止本流程，改走 `monkey-aee-dedup-handoff`。

4. 如果目标 PlanRun 的 `unisoc` 分区模式为 `DEDUP_FIRST`（自生产放量起，所有新展锐 PlanRun 均为 `DEDUP_FIRST`），转入 §2「主路径（`DEDUP_FIRST` + B11 控制面交付）」。

> 警告：对 `DEDUP_FIRST` 分区调用旧链 `POST /api/v1/plan-runs/<id>/dedup/scan` 时，控制面 SAQ `scan_task` 会记录 `saq_scan_skip_legacy_for_partition` 并以 HTTP 200 直接返回无动作，中心存储也不会生成扁平 `dedup/<run>/unisoc/` 目录。执行者不得对 `DEDUP_FIRST` 分区沿用 §3 存量 `CURRENT` 流程，也不得将 `dedup/status` 中旧产物数为 0 误判为扫描未执行。

5. 如果目标 PlanRun 的 `unisoc` 分区模式为 `CURRENT` 或 `partition_mode` 无记录（历史存量 run），转入 §3「历史兼容路径（仅限存量 `CURRENT` 分区）」。

6. 如果同一批次混含 `DEDUP_FIRST` 与 `CURRENT` 分区，停止自动混并，向 Owner 汇报两类 PlanRun 清单，按模式分别走 §2 与 §3（不得把两类分区混入同一手工脚本）。

7. 检查 Jira 交付共享根余量与目标目录现状（查法：`df -h /mnt/jxtinno-sonic && ls -ld /mnt/jxtinno-sonic/<folder> 2>&1`）。
   预期：`/mnt/jxtinno-sonic` 有足够余量，且确认目标目录尚不存在或 Owner 明确授权 `merge_existing`。

## 2. 主路径（`DEDUP_FIRST` + B11 控制面交付）

本路径适用于 `partition_mode.mode = 'DEDUP_FIRST'` 的展锐 PlanRun。控制面登录 token 获取方式见 `control-plane-deploy` §0（后续命令中 `$AUTH` 表示 `Authorization: Bearer $TOK`）。按顺序执行以下步骤：

### 阶段 A：终态判定、轮次覆盖与代表就绪核对

1. 如果目标 PlanRun 仍处于 `RUNNING`，向 Owner 确认本次收取策略：
   - **终态交付**：中止目标 PlanRun，等待控制面自动执行 `FINAL` 轮次后导出；
   - **运行中快照**：不中止 PlanRun，在 B11 预检与建包时显式传入 `allow_periodic_snapshot: true`，读取最近已关闭的 `PERIODIC` 轮次。

2. 如果 Owner 选择终态交付，对仍在 `RUNNING` 的 PlanRun 调用控制面中止接口：
   ```bash
   curl -sS -X POST -H "$AUTH" "http://127.0.0.1:8000/api/v1/plan-runs/<id>/abort"
   ```
   预期：目标 `plan_run.status` 进入终态，控制面自动创建或推进该分区的 `FINAL` 扫描轮次。

3. 查询目标 PlanRun 的轮次覆盖、交付版本缺口、代表完整度与代表证据发布状态：
   ```sql
   SELECT id, plan_run_id, round_no, kind, status, merge_status, created_at, closed_at, expected_set
   FROM scan_round
   WHERE plan_run_id IN (<runs>) AND platform = 'unisoc'
   ORDER BY plan_run_id, round_no;

   SELECT plan_run_id, version_no, round_ids, pending_items, gaps, primary_folders, registered_at
   FROM delivery_version
   WHERE plan_run_id IN (<runs>) AND platform = 'unisoc'
   ORDER BY plan_run_id, version_no;

   SELECT plan_run_id, state, count(*)
   FROM evidence_publication
   WHERE plan_run_id IN (<runs>) AND platform = 'unisoc'
   GROUP BY 1, 2
   ORDER BY 1, 2;

   SELECT plan_run_id, selection_status, evidence_status, count(*)
   FROM representative_selection
   WHERE plan_run_id IN (<runs>) AND platform = 'unisoc'
   GROUP BY 1, 2, 3
   ORDER BY 1, 2, 3;
   ```
   预期：
   - 终态交付场景下，每个目标 PlanRun 存在 `kind = 'FINAL'` 且 `status = 'CLOSED'`、`merge_status = 'SUCCEEDED'` 的轮次（或有已关闭 `SUPPLEMENT` 轮次补齐 `effective_coverage`），`expected_set` 中各 host 均为 `RECEIVED` 或 `EMPTY`；
   - `evidence_publication` 中目标代表已进入 `VERIFIED`，`delivery_version.pending_items` 为空。

4. 如果存在 host 在 `expected_set` 中为 `MISSING`（无 `RECEIVED` / `EMPTY` 回执），检查对应 Agent host 的 `Scan-Result-GT` 日志（查法：`ssh android@<host-ip> 'journalctl -u stability-test-agent --since "6 hours ago" --no-pager | grep -E "unisoc_scan_result_exception|unisoc_shadow_empty_receipt_refused|TimeoutExpired"'`），识别以下两类已知断点：
   - **`TimeoutExpired` / `tool_rc_-1`（`#4731`）**：单 host 事件量过大超过 Agent 固定 1800s 扫描超时上限；
   - **`collection_health_missing:<serial>`（`#4600-1` / `#4675`）**：旧版 Agent 在多主机零异常场景下误拒发 `EMPTY` 空回执（检查主机 `agent_code_sync_status` 是否落后于含 PR `#4691` 的版本）。

> 警告：当前 V1 控制面（Tier 2 冻结）没有面向已结算分区的补收、补扫或重开 API；当 `partition_mode.shadow_settled_at IS NOT NULL` 时，控制面不会自动受理迟到报表或新建 `SUPPLEMENT` 轮次（`#4675` / `#4677`）。执行者不得擅自手工改写生产库 `partition_mode.shadow_settled_at` 或绕过状态机手工插入 `evidence_publication` 记录。

5. 如果第 3 步或第 4 步发现 `MISSING` 主机、待传 `evidence_publication` 卡死或 `shadow_settled_at` 已置位导致覆盖不全，停止进入阶段 B，将缺失主机、轮次 id、日志根因与 `shadow_settled_at` 状态一屏汇报 Owner，由 Owner 裁决是否等待重派、走 `allow_periodic_snapshot: true` 阶段快照，或立项专项应急补齐。

6. 如果 `delivery_version.gaps` 中存在 `kind = "evidence_incomplete"`（对应 `representative_selection.evidence_status = 'INCOMPLETE'`，`#4707`），查询具体缺件代表路径并在中心存储核对目录内容与字节数，在向 Owner 确认导出前单列提示。查法：
   ```sql
   SELECT rs.plan_run_id, rs.signature_id, rs.dle_id, rs.evidence_status,
          ep.state AS pub_state, ep.destination_rel_path, ep.size_bytes
   FROM representative_selection rs
   LEFT JOIN evidence_publication ep
     ON ep.plan_run_id = rs.plan_run_id
    AND ep.platform = rs.platform
    AND ep.dle_id = rs.dle_id
   WHERE rs.plan_run_id IN (<runs>)
     AND rs.platform = 'unisoc'
     AND rs.evidence_status = 'INCOMPLETE'
   ORDER BY rs.plan_run_id, rs.signature_id;
   ```
   预期：明确哪些问题存在源归档缺件或空壳风险，不将缺件问题当成完整证据交付。

### 阶段 B：B11 A 段预检与冻结建包（零 15.4 写入）

执行者可以通过前端 `/issue-tracker?tab=handoff`（切换平台为「展锐 UNISOC」）或下列控制面 API 完成阶段 B；两者共用同一后端契约。

7. 调用 B11 A 段预检接口（按根计划整树时传 `root_plan_run_id`，按显式 run 列表时传 `plan_run_ids`，二者互斥；运行中快照加 `"allow_periodic_snapshot": true`）：
   ```bash
   curl -sS -X POST -H "$AUTH" -H 'Content-Type: application/json' \
     http://127.0.0.1:8000/api/v1/jira/handoff/preflight \
     -d '{"root_plan_run_id": <root_id>, "platform": "unisoc", "allow_periodic_snapshot": false}' \
     | jq '.data | {platform, snapshot_cutoff, allow_periodic_snapshot, gates, identity_gate, runs: [.runs[] | {plan_run_id, partition_mode, snapshot_source, missing_hosts, mapping_status}], builds}'
   ```
   预期：`gates.coverage_complete` 为 `true`，`gates.blocking_issues` 为空，`runs[].missing_hosts` 为空，且记录每个 build 的 `suggested_target_folder_name`（形如 `{prefix}_{MMDD}_{Specialty}Yloginfo`）。

8. 如果 `gates.coverage_complete` 为 `false` 或 `gates.blocking_issues` 非空，停止建包并按 `blocking_issues`、`missing_hosts`、`unbound_rows` 向 Owner 汇报。

9. 调用 B11 A 段冻结建包接口生成不可变 `manifest.json`、预览表单与 5 页审阅工作簿（仅写入中心存储 `_meta/handoff/<handoff_id>/`，不写入 15.4）：
   ```bash
   curl -sS -X POST -H "$AUTH" -H 'Content-Type: application/json' \
     http://127.0.0.1:8000/api/v1/jira/handoff/bundles \
     -d '{"root_plan_run_id": <root_id>, "platform": "unisoc", "allow_periodic_snapshot": false}' \
     | jq '.data | {handoff_id, status, manifest_sha256, scan_tool_release, gates, builds: [.builds[] | {build, suggested_target_folder_name, unique_events, issue_count, filtered_events, non_center_reps: [.issues[] | select(.representative.evidence_tier != "evidence") | {issue_index, serial: .representative.serial, entry: .representative.entry, tier: .representative.evidence_tier}]}]}'
   ```
   预期：`status` 为 `PENDING_EXPORT`，返回 64 位 `manifest_sha256`，`scan_tool_release.tool` 为 `scan-result-gt` 且版本 `>= 2.0.0`。

10. 检查上一步输出的 `non_center_reps`（即 `representative.evidence_tier != "evidence"` 的问题）：
    - 如果 `non_center_reps` 非空（常见于 B11 重新归并结果与平台 `representative_selection` 选中代表不一致，`#4677`），B 段导出会返回 HTTP 422 `handoff_evidence_unavailable`，且 Agent 回执接口会按不变量拒绝非平台代表（HTTP 409 `EVIDENCE_NOT_REPRESENTATIVE`）；
    - 如果命中该情况，停止进入阶段 C，列出受影响的问题与 `evidence_tier` 汇报 Owner 裁决，不得擅自绕过状态机写入数据库。

11. 按需下载冻结审阅工作簿与预览表单供 Owner 核对（查法：`GET /api/v1/jira/handoff/bundles/<handoff_id>/files/review_workbook` 与 `GET /api/v1/jira/handoff/bundles/<handoff_id>/files/preview_xls`）。

12. 向 Owner 一屏汇报并等待确认：`handoff_id` 与 `manifest_sha256`、每个 build 的最终 `target_folder_name`（不得含内网 IP 或路径穿越）、每个 build 的 `merge_strategy`（字面 `create_new` 或 `merge_existing`，不得自动推断），以及任何 `evidence_incomplete` 缺件告警或 `gates.warnings`。

### 阶段 C：B11 B 段受控导出至 15.4 与终稿核对

> 警告：下一步会向 `/mnt/jxtinno-sonic/<target_folder_name>/` 写入代表证据目录与终稿 `.xls`。执行者必须先取得 Owner 对 `target_folder_name` 与 `merge_strategy` 的逐 build 确认；执行者不得猜测目录名，也不得在未核对 `manifest_sha256` 时发起导出。

13. 调用 B11 B 段受控导出接口写入 15.4（请求体中的 `builds` 必须覆盖冻结 manifest 的全部 build）：
    ```bash
    curl -sS -X POST -H "$AUTH" -H 'Content-Type: application/json' \
      "http://127.0.0.1:8000/api/v1/jira/handoff/bundles/<handoff_id>/export" \
      -d '{
        "manifest_sha256": "<64位sha256>",
        "builds": [
          {
            "build": "<build>",
            "target_folder_name": "<target_folder_name>",
            "merge_strategy": "create_new"
          }
        ]
      }' \
      | jq '.data | {handoff_id, status, exported_at, builds: [.builds[] | {build, target_folder_name, merge_strategy, verified_path_count, final_xls}]}'
    ```
    预期：`status` 为 `EXPORTED`，每个 build 的 `verified_path_count` 等于该 build 的问题数，`final_xls.filename` 形如 `Result_None_None_MonkeyAEE_SPRD_<ts>.xls`。

> 警告：当 `merge_strategy` 为 `merge_existing` 时，控制面 `_publish_final_xls_with_backup` 只会把既有 `Result_None_None_MonkeyAEE_SPRD_*.xls` 复制为 `.xls.bak-<ts>`，不会移走原旧终稿（`#4266`）。目录内同时残留多份 `Result_None_None_MonkeyAEE_SPRD_*.xls` 会导致下游 Jira 工具误选旧表。

14. 如果本次导出使用了 `merge_existing`，检查目标目录内的终稿文件清单（查法：`ls -la /mnt/jxtinno-sonic/<target_folder_name>/Result_None_None_MonkeyAEE_SPRD_*.xls*`）。
    预期：明确列出本次新终稿 `final_xls.filename`、旧终稿及 `.bak-<ts>` 备份文件。

15. 如果第 14 步发现目标目录内存在多份活动 `Result_None_None_MonkeyAEE_SPRD_*.xls`，经 Owner 确认后，将已被取代的旧终稿及其 `.bak-<ts>` 备份移出 `/mnt/jxtinno-sonic/<target_folder_name>/` 至本地归档目录（例如 `/home/debian13/tmp/handoff_rollback/<target_folder_name>/`），目标目录内仅保留本次导出的单一权威终稿。
    预期：`/mnt/jxtinno-sonic/<target_folder_name>/` 下恰有 1 份 `Result_None_None_MonkeyAEE_SPRD_*.xls`（文件名与 `export_receipt.json` 中的 `final_xls.filename` 一致）。

## 3. 历史兼容路径（仅限存量 `CURRENT` 分区）

本节仅适用于 §1 确认 `partition_mode.mode = 'CURRENT'` 或无分区模式记录的历史展锐 PlanRun。执行者不得对 `DEDUP_FIRST` 分区执行本节步骤。

变量约定：`$WORK` 为本地工作目录（如 `/home/debian13/tmp/<campaign>_<yyyymmdd>`），`$CUT` 为快照截止时间（`YYYY-MM-DD HH:MM:SS+08`），`$FOLDER` 为 Owner 确认的 15.4 目标目录名，`$TARGET=/mnt/jxtinno-sonic/$FOLDER`，`$VENDOR=/home/jxtinno/sonic_tinno/$FOLDER`。

按顺序执行以下步骤：

> 警告：Agent 活进程环境中的 `STP_UNISOC_SCAN_RESULT_PACKAGE_REF` 如果早于 `Scan-Result-GT/2026.12.01`，Assert 的 `CausedBy` 会退化为不可用兜底文案，导致控制面 merge 计数失真。执行者必须核对活进程 `/proc/<pid>/environ`，不得只看磁盘 `.env`。

1. 在每个目标 Agent host 核对活进程 `STP_UNISOC_SCAN_RESULT_PACKAGE_REF`：
   ```bash
   ssh android@<host-ip> 'pid=$(systemctl show -p MainPID --value stability-test-agent);
     tr "\0" "\n" < /proc/$pid/environ | grep SCAN_RESULT_PACKAGE_REF'
   ```
   预期：输出为 `Scan-Result-GT/2026.12.01` 或更新的已发布版本；如果过旧，通过站点包升级 Agent 后再继续。

2. 对仍在 `RUNNING` 的 `CURRENT` PlanRun 调用 `POST /api/v1/plan-runs/<id>/abort`。
   预期：`plan_run.status` 进入终态。

3. 触发存量控制面 scan：`POST /api/v1/plan-runs/<id>/dedup/scan`。
   预期：返回 `enqueued=scan_task` 且 `triggered_hosts` 非空。

> 警告：同机多 PlanRun 混部共用 `uniview_watcher/<mmdd>` 时，默认全量 `adb devices` 采集会把外 run 串号写入 `*_org.xls`，导致 Agent 以 `outside_run` 拒收。出现拒收或串号缺口时，执行者必须改走按串号白名单过滤的本机采集，不得反复盲目重试控制面 scan。

4. 如果第 3 步出现 `outside_run` 拒收或串号缺口，在目标 Agent host 用串号白名单运行 `scan_log_gt.py -p <STAGING> -m sprd`，补充离线串号的 `uniview_watcher/<mmdd>/<SN>/` 后，以 `2026.12.01+` 的 `scan_result.py -d <STAGING>` 生成 `*_org.xls`，放入 `/mnt/stp-log/dedup/<run>/unisoc/` 并确认 `plan_run_artifact`（`artifact_type=scan_result_xls`）已登记。
   预期：中心存储 `dedup/<run>/unisoc/*_org.xls` 覆盖本 run 串号且库内 `size_bytes` 一致。

5. 触发存量控制面 merge：`POST /api/v1/plan-runs/<id>/dedup/merge`（控制面使用已发布 `Scan-Result-GT` 的 `-merge_files_list`，执行者不得改用 MTK `start_log_scan`）。
   预期：`/mnt/stp-log/dedup/<run>/merge/unisoc/Result_MergeFiles.xls` 生成。

6. 冻结 `$CUT` 窗口内 DLE（按 `(serial, entry)` 去重），将中心存储已有事件复制到 `$TARGET/<serial>/<entry>/`（无 `aee_exp/`），写入去重终稿并将每行 `Path` 改写为 `$VENDOR/<serial>/<entry>/`，记录 `$WORK/handoff/DONE.json`。
   预期：每个代表目录非空，表单 `Path` 映射回本机 `$TARGET` 后目录存在。

## 4. 后置验证

按顺序核对，任一项未通过不得报告完成：

1. **主路径（`DEDUP_FIRST` + B11）核对**：
   - `export_receipt.json` 中 `status == "EXPORTED"` 且各 build 的 `verified_path_count` 等于对应问题数（查法：`GET /api/v1/jira/handoff/bundles/<handoff_id>`）；
   - `/mnt/jxtinno-sonic/<target_folder_name>/` 下为 Yloginfo 布局（`<serial>/<entry>/`，无 `aee_exp/`、无 `.DEC` 目录），且每个代表目录非空（查法：`find /mnt/jxtinno-sonic/<target_folder_name> -maxdepth 2 -mindepth 2 -type d`）；
   - 终稿表单 `Result_None_None_MonkeyAEE_SPRD_*.xls` 仅保留当前权威 1 份，且 `Path` 列均以 `/home/jxtinno/sonic_tinno/<target_folder_name>/` 开头；
   - 如果存在 `evidence_incomplete` 缺件告警，已逐条写明并交付 Owner 知悉。
2. **历史兼容路径（`CURRENT`）核对**：
   - 每个 run 的 `dedup/<run>/unisoc/*_org.xls` 与 `merge/unisoc/Result_MergeFiles.xls` 存在；
   - `$TARGET` 下串号目录数与有效 DLE 串号数一致，表单 `Path` 映射到本机路径后目录存在。
3. **合规核对**：
   - 未写入错误批次或错误 build 目录；
   - 未在文档、PR、issue 评论或脚本中写入凭据、口令或四段真实内网主机 IP。

## 5. 踩坑守卫（负向约束）

以下各条均为要求：

- 执行者必须先查 `partition_mode` 完成模式前检，不得对 `DEDUP_FIRST` 分区调用旧链 `POST /dedup/scan` 并把 HTTP 200 无动作当成扫描成功。
- 执行者不得在未获 Owner 授权时修改生产 PG（例如清空 `partition_mode.shadow_settled_at` 或手工插入 `evidence_publication`）。
- 执行者不得使用 MTK `start_log_scan` 或 `aee_exp` 目录布局处理展锐交付。
- 执行者不得忽略 `merge_existing` 后目标目录内残留的旧版 `Result_None_None_MonkeyAEE_SPRD_*.xls`。
- 执行者不得将休眠专项「仅 `SR`」结果误判为扫描失败。
- 执行者不得原地修改已发布的 `packages/` 与 `tool_manifest.json` 条目（ADR-0051）；升级 `Scan-Result-GT` 必须走新版本发布与 `REF` 切换。
- 执行者不得在文档、脚本或目录名中写入四段真实内网主机 IP（统一使用 `.NN` 短后缀或 `<host-ip>`），也不得使用已废弃网段。

## 6. 与相邻 skill 的分流

| 场景 | 走 |
|---|---|
| 展锐稳定性结果收取 / `DEDUP_FIRST` B11 Yloginfo 交付 / 存量 `CURRENT` 兜底 | **本 skill** |
| MTK Monkey AEE、`aee_exp`、`MonkeyAEE_SH` 表单交付 | `monkey-aee-dedup-handoff` |
| 生产 / 本机业务库只读查询 | `prod-db-readonly-diagnose` |
| 旧链 scan 产物缺口告警分诊 | `scan-artifact-gap-triage` |
| 控制面部署与 Agent 热更新 | `control-plane-deploy` |
