---
name: unisoc-stability-result-collect
description: 展锐（UNISOC）稳定性专项 PlanRun 的结果收取 SOP（只读摸底 → Agent Scan-Result-GT 版本核对 → abort/终态 → 过滤 ADB 扫描上送 org → 控制面 merge → 冻结 DLE → 15.4 Yloginfo 交付）。触发时机：用户要求对展锐 Monkey / 开关机 / 休眠唤醒等专项「结果收取」「扫完上 15.4」「Ngong/15gong 交付」、同机混部 outside_run 拒收后补扫、Assert CausedBy 乱码需用 2026.12.01+ 重扫，或明确点名 host 短后缀（如 .82/.91）上的 P525 展锐 PlanRun。不得用于 MTK AEE / start_log_scan 路径（改走 monkey-aee-dedup-handoff）。
---

# 展锐稳定性结果收取 SOP

> 协议权威：扫描/上送/合并见
> `docs/design/2026-scan-upload-merge-contract.md`（UNISOC 控制面 merge =
> `Scan-Result-GT/2026.12.01+` 的 `scan_result.py -merge_files_list`，ADR-0032 D11 /
> ADR-0062 D6A）；存储角色见 `docs/design/2026-storage-roles-and-aliases.md`；
> 日志链术语见 `docs/design/2026-log-chain-global-semantics.md` §4。
> 只读库访问必须走 `prod-db-readonly-diagnose`。
> 校准来源：2026-12-02 hang-test（13gong：1740–1743/1749/1751/1758/1760/1761；
> 15gong：`.82` Monkey 1744、`.91` 休眠 1745）。

适用条件：目标 PlanRun 的设备平台为展锐（UNISOC / SPRD），事件落在
`uniview_watcher` / `device_log_event`，中心产物分区为 `dedup/<run>/unisoc/`；
Owner 已授权向 Jira 交付共享根（15.4）写入，且已确认目标目录名中的日期与
`Ngong` / `15gong` 等后缀。

> 警告：本流程会 abort 仍在 RUNNING 的 PlanRun、在 Agent host 上拉起扫描进程，并向
> `/mnt/jxtinno-sonic/<folder>/` 写入事件目录与表单。执行者必须先完成「前置检查」且
> 获得 Owner 对 run 集合与目标目录名的确认；执行者不得自行推断目录日期或后缀，
> 不得覆盖既有 13gong/其他批次目录，不得把 MTK `start_log_scan` 用于 UNISOC merge。

## 0. 术语与路径（本 SOP 内的限定语）

| 本 SOP 用语 | 含义 | 本机路径 / 约定 | 用途 |
|---|---|---|---|
| 日志分享盘 | 中心存储日志根（角色 4） | `/mnt/stp-log`、`/mnt/stp-aee` | DLE `remote_path`、`dedup/<run>/unisoc/` |
| Jira 交付共享根 | 厂商消费盘（15.4） | `/mnt/jxtinno-sonic` | 写入 `<folder>/<串号>/<entry>/` |
| 厂商机挂载路径 | 厂商侧同一共享盘 | `/home/jxtinno/sonic_tinno/...` | 表单 `Path` 必须用它 |
| Agent host | 跑 Agent 的 Linux 机 | 短后缀 `.77`…`.91` | SSH `android@172.21.15.<suf>`；本地事件 `/mnt/hdd/aee_events/uniview_watcher/<mmdd>/<SN>/` |
| 采集工具 | Monkey-Log-Scan-GT-SPRD | Agent `tools_cache` 或 `/mnt/stp-aee/tools/...` | `scan_log_gt.py -p <save> -m sprd` |
| 汇总工具 | Scan-Result-GT | **必须** `2026.12.01+`（Assert 读 `unievent.message`） | host 侧 `-d <staging>` 出 `*_org.xls`；控制面 merge 用 `-merge_files_list` |
| Yloginfo 布局 | 展锐交付目录形态 | `{folder}/{serial}/{entry}/` | **不是** MTK 的 `{folder}/{serial}/aee_exp/{entry}/` |

变量（工作目录内统一，步骤间不得改义）：

| 变量 | 含义 |
|---|---|
| `$WORK` | 本批次工作目录，如 `/home/debian13/tmp/<campaign>_15gong_<yyyymmdd>` |
| `$RUNS` | 本批次 PlanRun id 列表 |
| `$CUT` | 快照截止，`YYYY-MM-DD HH:MM:SS+08` |
| `$FOLDER` | 15.4 目录名，如 `MLY-LX3_16_261119V343_1125_MonkeyYloginfo_15gong` |
| `$TARGET` | `/mnt/jxtinno-sonic/$FOLDER` |
| `$VENDOR` | `/home/jxtinno/sonic_tinno/$FOLDER` |

专项与目录名中缀对照（Owner 确认后缀后套用）：

| 专项 | 目录中缀 | 常见 org 形态 |
|---|---|---|
| Monkey | `MonkeyYloginfo` | Assert/JE/NE/ANR/SR 混杂；Assert 归并后 Count/DeviceCount 有意义 |
| 开关机 | `PowerCycleYloginfo` | 以重启类为主 |
| 休眠唤醒 | `SleepYloginfo` | 常仅 `SR`（download-finish / `Reboot.103000002`）；**不是失败** |

## 1. 前置检查

按 `prod-db-readonly-diagnose` 以 `stp_ro` 只读连 PG。查法（`<runs>` 逗号分隔）：

```sql
SELECT pr.id, pr.status, p.name, pr.started_at, pr.ended_at,
       (SELECT count(DISTINCT device_id) FROM plan_run_target_device t
        WHERE t.plan_run_id=pr.id) AS n_dev
FROM plan_run pr JOIN plan p ON p.id=pr.plan_id
WHERE pr.id IN (<runs>) ORDER BY pr.id;

SELECT plan_run_id, state, count(*), count(DISTINCT serial)
FROM device_log_event WHERE plan_run_id IN (<runs>)
GROUP BY 1,2 ORDER BY 1,2;
```

- [ ] **run 集合与终态**：每条 PlanRun 的专项名、主机、设备数、`RUNNING`/`FAILED` 已记录。
- [ ] **平台确认为展锐**：串号/product/build 与 `dedup/.../unisoc/` 分区一致；若实为 MTK，停止本流程，改走 `monkey-aee-dedup-handoff`。
- [ ] **向 Owner 确认**：① run 集合；② `$CUT`（RUNNING 是否按快照切）；③ `$FOLDER` 的日期与 `Ngong`/`15gong` 后缀；④ 新建还是并入既有目录。
- [ ] **磁盘与共享根可写**：`df -h /mnt/jxtinno-sonic`；目标目录不存在或 Owner 明确允许写入。

## 2. 标准作业流程（SOP）

按顺序执行以下步骤。每步只做一个动作；会改变状态的步骤后写「预期：」。

### 阶段 A：Agent 工具版本（Assert 正确性门禁）

> 警告：Agent 进程环境里的 `STP_UNISOC_SCAN_RESULT_PACKAGE_REF` 若仍是
> `2026.11.20` 及更早，Assert 的 `CausedBy` 会落到随机/无信息文本，merge 计数不可信。
> 执行者必须先核对**活进程** environ，不得只看磁盘 `.env`。

1. 在每个目标 Agent host 上核对活进程 REF：
   ```bash
   ssh android@172.21.15.<suf> 'pid=$(systemctl show -p MainPID --value stability-test-agent);
     tr "\0" "\n" < /proc/$pid/environ | grep SCAN_RESULT_PACKAGE_REF'
   ```
   预期：值为 `Scan-Result-GT/2026.12.01` 或更新的已发布版本。

2. 如果 REF 过旧，把站点包落到 host cache、改 `.env`、重启 Agent：
   ```bash
   PKG=/mnt/stp-aee/packages/Scan-Result-GT/2026.12.01.tar.gz
   scp "$PKG" android@172.21.15.<suf>:/tmp/Scan-Result-GT-2026.12.01.tar.gz
   # host 上：sed 改 STP_UNISOC_SCAN_RESULT_PACKAGE_REF → Scan-Result-GT/2026.12.01
   # tar 解到 tools_cache/Scan-Result-GT/2026.12.01/，touch .stp-verified
   # sudo systemctl restart stability-test-agent 后再核活进程 environ
   ```
   预期：活进程 REF 已更新；`scan_result.py` 存在且含 Assert/`unievent.message` 逻辑。

### 阶段 B：终态与扫描

3. 对仍为 `RUNNING` 的 PlanRun 调控制面 abort（站点 admin 凭据，不得把口令写入命令历史以外的文件）：
   `POST /api/v1/plan-runs/<id>/abort`。
   预期：`plan_run.status` 进入 `FAILED`/`ABORTED`/`SUCCESS`/`PARTIAL_SUCCESS` 之一。

4. 触发控制面 scan：`POST /api/v1/plan-runs/<id>/dedup/scan`。
   预期：返回 `enqueued=scan_task` 且 `triggered_hosts` 非空；或明确改为下方过滤扫描。

> 警告：同机混部（多 PlanRun / AA+AAN 共用 `uniview_watcher/<mmdd>`）时，默认
> `adb devices` 全量采集会把外 run 串号写进 org，Agent 以 `outside_run` 拒收。
> SAQ 默认 `max_workers=4` 在设备多、Assert 密时也可能只扫完部分串号就交卷。
> 出现拒收、串号缺口或 org 明显偏少时，执行者必须改走过滤 ADB 扫描，不得反复盲触
> 控制面 scan。

5. 如果需要过滤扫描，在目标 host 上：
   1. 复制 `Monkey-Log-Scan-GT-SPRD` 到 `/tmp/...`，把 `config.json` 的
      `general.max_thread_pool_workers` 提到本 run 串号数（建议 ≤ 在线台数）；
   2. 用 PATH 前置的 `adb` 包装只放行本 run 串号白名单；
   3. `timeout <秒> python3 scan_log_gt.py -p <STAGING> -m sprd -i <间隔>`；
   4. 首轮采集稳定后可以结束 collector（`timeout` 到期或对 `scan_log_gt` 发终止信号）；
   5. 对仍缺目录的离线串号，从 `uniview_watcher/<mmdd>/<SN>/` 注入到
      `<STAGING>/<BUILD>/<SN>/`（DLE 台账有、ADB 无的串号）；
   6. 用 **2026.12.01+** 的 `scan_result.py -d <STAGING>` 生成 `*_org.xls`；
   7. 将 org 放到 `/mnt/stp-log/dedup/<run>/unisoc/<host-id>_…_org.xls`（必要时备份不完整旧 org）。
   预期：org 覆盖本 run 在线串号；`ExpClass` 中 Assert 的 `CausedBy` 为可读指纹
   （如 `Modem Assert …`），不是「未获取到详细信息」类随机兜底；休眠专项可以只有 `SR×N`。

6. 登记或更新 `plan_run_artifact`（`artifact_type=scan_result_xls`，`storage_uri` 指向新 org）。
   预期：库内 URI 与磁盘文件一致且 `size_bytes` 匹配。

7. 触发控制面 merge：`POST /api/v1/plan-runs/<id>/dedup/merge`。
   预期：`dedup/<run>/merge/unisoc/Result_MergeFiles.xls` 生成；Assert 行（若有）
   `Count`/`DeviceCount` 合理。FAILED PlanRun 走手动 merge API（实现侧已
   `allow_failed=True`）；执行者不得改用 MTK `-merge_files_list`。

### 阶段 C：冻结与 15.4 交付

8. 取 `$CUT`，拉取窗口内 DLE，按 `(serial, entry)` 去重写入 `$WORK/meta/master_frozen.json`。
   查法：
   ```sql
   SELECT plan_run_id, serial, host_id, state, coalesce(size_bytes,0)::bigint,
          split_part(local_path,'/',array_length(string_to_array(local_path,'/'),1)) AS entry,
          coalesce(remote_path,''), local_path,
          to_char(detected_at,'YYYY-MM-DD HH24:MI:SS')
   FROM device_log_event
   WHERE plan_run_id IN (<runs>) AND detected_at <= '<CUT>'
   ORDER BY plan_run_id, serial, detected_at;
   ```
   预期：唯一事件数 = 非空 `entry` 的 distinct `(serial,entry)`；`center=true` 表示
   `remote_path` 目录存在。

9. 把中心已有事件复制到 `$TARGET/<serial>/<entry>/`（Yloginfo 布局，**无** `aee_exp`）。
   预期：每个唯一事件目录非空；写 `$WORK/handoff/copy_manifest.json`；失败进
   `copy_errors.json`，不得静默丢弃。

10. 放置表单到 `$TARGET/`：
    - `Result_MergeFiles.xls`（自 `dedup/<run>/merge/unisoc/`）
    - `Result_MergeFiles_pr<run>.xls`（可与上同内容，便于按 run 追溯）
    - `Result_None_None_MonkeyAEE_SPRD_<ts>.xls`（去重后表）
    并把每行 `Path` 改写为 `$VENDOR/<serial>/<entry>/`，其中 `<entry>` 必须能在
    `$TARGET` 上 `isdir`（按 `ExpClass` 映射到已交付的 `Assert.*` / `JE.*` /
    `Reboot.*` 等 DLE 目录名）。
    预期：主表 Path 命中率接近 100%；无 DLE 仅出现在 org 的串号单独记入 DONE 说明。

11. 写 `$WORK/handoff/DONE.json`（`cut`、events_copied、bytes、folder、merge 摘要、
    离线/无 DLE 备注）。
    预期：DONE 与文件系统现状一致。

## 3. 后置验证

1. 每个 run 的 `dedup/<run>/unisoc/*_org.xls` 与 `merge/unisoc/Result_MergeFiles.xls` 存在。
2. Assert（若有）merge 后问题行的 `CausedBy` 稳定可读；`Count`/`DeviceCount` 与 org 聚合一致。
3. `$TARGET` 下串号目录数与有 DLE 的串号数一致；表单 Path 映射到本机路径后目录存在。
4. 未把事件写进错误的 `*13gong*` 或其他 build 目录；未提交凭据或内网 IP 全地址。

## 4. 踩坑守卫（负向约束）

- 执行者不得用 MTK `start_log_scan` / `aee_exp` 布局处理展锐交付。
- 执行者不得在 Assert 仍指向 `2026.11.20` 活进程时验收 merge 计数。
- 执行者不得把休眠专项「仅 SR×N」当成扫描失败；与 13gong Sleep 口径一致。
- 同机多 run：执行者必须串号白名单过滤 ADB；全量 `adb devices` 会触发 `outside_run`。
- `packages/` 与 `tool_manifest.json` 只增不改（ADR-0051）；旧 Scan-Result-GT 版本只允许改 REF/退役，不得删包。
- SSH 目标必须是 `android@172.21.15.<suf>`；执行者不得使用已废弃的 `192.168.10.x` 段。

## 5. 与相邻 skill 的分流

| 场景 | 走 |
|---|---|
| 展锐稳定性收取 / Yloginfo / Ngong 交付 | **本 skill** |
| MTK Monkey AEE、`aee_exp`、厂商 `MonkeyAEE_SH` 表 | `monkey-aee-dedup-handoff` |
| 只读查库 | `prod-db-readonly-diagnose` |
| scan 产物缺口告警分诊 | `scan-artifact-gap-triage` |
| 控制面部署 / Agent 热更新 | `control-plane-deploy` |
