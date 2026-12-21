# monkey-aee-dedup-handoff 踩坑守卫全量与数据形状（按需参考）

本文承接 [SKILL.md](SKILL.md) §4 的全量负向约束与关键数据形状。执行者进入阶段 D/G/H、回填厂商表单、排查 `CurProcessNone` / `PULL_FAILED` / 0 字节 `*_org.xls` 或核对列序与 `*_members.json` 结构时读取本文。

## 全量踩坑守卫（负向约束）

- **执行者不得自行推断目标目录名与日期**。`<日期>` 由 Owner 指定；同一 build 只建一个 `<product>_<build>_<日期>_MonkeyAEEinfo` 目录。目录已存在时执行者必须按「并入」处理，只新增 `<串号>/aee_exp/<事件目录>`，不得覆盖既有事件目录或表单；更名既有目录走 `mv` 并同步更新所有目标路径与表单 `Path`。
- **执行者不得把 `plan_run.status` 当作事件集完整性的判据**。`SUCCESS`/`FAILED` 只描述 run 终态；事件来源必须是 `device_log_event`（DLE 台账）。`RUNNING` run 必须冻结快照，结束后新增事件必须补扫并重跑。
- **执行者不得只凭 `--help` 断定扫描工具参数生效**。`-m 0`（AEE_TNE）分派不消费 `-project` / `-build` / `-reporter`，报表文件名里的 `None` 来自工具本地配置 `jira_repo`/`reporter`，不是项目或版本（#3831）。`Version` 必须由合并输入表写入，不得靠 argv 传。
- **执行者不得用 `-s` / `-sz` 跑 `-m 0` 扫描**。跳过解压会产出空报表或只有 `_summary.json` 而无 `_org.xls`（2026-11-05 实跑）。
- **执行者不得混用 `start_log_scan` 的三种 argv 语义**：`-m 0` 本机扫描、`-dedup_org` 主机/离线去重、`-merge_files_list` 仅控制面 merge（术语见 `2026-log-chain-global-semantics.md` §4）。跨 run 去重用 `-dedup_org`，且必须用产出 `*_members.json` 的 V2.1.0 安装。
- **执行者不得用 `Path` 字符串直接拼接或 `cp`**。merge 报表与目标表单的 `Path` 可能是旧格式 ID 或指向别的 run；事件身份必须按 `(串号, aee_exp 事件目录名)` 解析，同一物理事件的多路径副本只保留一份。
- **执行者不得静默丢弃 `PULL_FAILED` 与缺失事件**。这类行 `local_path` 为空，必须单列缺失清单、报 Owner、不计入 `Count`；补拉只在 Owner 授权后进行。
- **宿主 tar 的解压根必须是 `$TARGET` / `$STAGING` 根**，不是 `<serial>/aee_exp`。tar 内路径已含 `<serial>/aee_exp/<entry>`；解压到内层会多套一层目录，代表日志看似复制成功但内容为空（2026-11-12 实跑踩过，必须用 `BUILD_INFO` + `mobilelog/` 或 `*.dbg` 的 `full_ok` 判据复核）。
- **复制 `.DEC` 时执行者必须用 `cp -r` 并校验 `__exp_main.txt`**，不得 `cp -a` 覆盖 CIFS 同名文件（权限报错）；每个代表目录必须有含 `__exp_main.txt` 的 `.DEC`，否则表单 `Path` 指向空文件。
- **执行者不得把表单原始 `Count` 当异常总数**。厂商生成的原始 `Count` 是代表日志的行级出现次数（恒为 1）；必须按 `(DeviceId, ExpTime, CausedBy)` 去重回填，`DeviceCount` 取不同 `DeviceId` 数、跨 run 取并集，并在交付说明写明口径。
- **执行者不得在未备份时覆盖共享表单**。覆盖前保留 `.xls.bak-<ts>` 并核对 md5；厂商工具再次重扫会重新生成 `Count=1` 的表单并覆盖回填结果，重扫后执行者必须重新回填。
- **合并输入表与 Jira 表单的第 13 列不是同一字段**：合并输入 `_org.xls` 是 `DeviceId`（串号），Jira 表单是 `DeviceCount`（整数设备数）。回填时改的是 Jira 表单；写错列会把串号写进设备数。
- **「仅基线」问题只标注建议，执行者不得自动剔除**。运行前遗留的 V56/V78 事件是否交付、是否提交 Jira 由 Owner 决定；基线拆分以首轮 run 开始时间为界，2010 类占位时间回退 `detected_at`。
- **扫描报表里不在 DLE 登记内的 `*_temp` / 预分析 / baseline 目录不得纳入**（2026-11-05 有 109 条）。纳入会把往期遗留问题重复计入本专项。
- **`Result_MergeFiles_org.xls`（及 host `*_org.xls`）里的 `CurProcessNone` 不是进程名**。它与 `ExpClassNone` / `ExpTypeNone` / `PackageNone` 同属扫描工具在解析失败时写入的占位串；Path 常为事件目录 `*_temp`，解密中间名常为 `db.<随机>` 而非 `db.00.<TYPE>.dbg.DEC`。执行者必须把交付与计数对准去重后的 `Result_MergeFiles.xls`（其中通常无此类行），不得把 org 占位行当独立问题；溯源步骤与 PlanRun 1594 实证见 [`docs/notes/process/2026-11-25-curprocessnone-temp-org-rows.md`](../../../docs/notes/process/2026-11-25-curprocessnone-temp-org-rows.md)。
- **表单 `Path` 必须使用厂商机挂载路径** `/home/jxtinno/sonic_tinno/...`；本机校验时映射到 `/mnt/jxtinno-sonic/...`。执行者不得把本机挂载路径写进 Jira 表单。
- **执行者不得把内网主机 IP 全地址写进文档、PR 正文、issue 评论或脚本注释**；用 `.NN` 短后缀或 `172.21.x.x` 脱敏形态。
- **执行者不得把 PG 连接串、口令或 token 写入脚本、命令行、文档与 PR diff**；查库按 `prod-db-readonly-diagnose` skill 走只读角色与站点配置。
- **执行者不得把「复制完成」「命令退出码 0」当作验证通过**。必须逐目录核对文件数与字节数、回读表单行数与 md5、核对 `Path` 存在；未跑的检查标为 pending。
- **执行者不得跳过中心存储 `_rounds/` 复用而把全量 `.dbg` 拉回控制面重扫**。2026-12-14 P535AA 组合链实测：只读旧扁平目录 `dedup/2177/mtk/` 误判缺失 8,344 条，实际 `_rounds/2066/mtk/` 与 `2078/mtk/` 已 100% 覆盖；盲目拉回控制面 `/` 原地解压打满根分区并触发生产 PostgreSQL 异常恢复。
- **执行者不得在同一目录并发运行多个 `start_log_scan.py` 实例**，也不得把 0 字节 `*_org.xls` 当作有效扫描分片；遇到 0 字节文件必须回退读取同主机更早有效轮次或登记缺失。

## 关键数据形状

- **事件去重键**：`(serial, split_part(local_path,'/',array_length(string_to_array(local_path,'/'),1)))`，即串号 + `aee_exp` 下事件目录名。
- **问题归并规则**（V2.1.0 `-dedup_org`）：`ExpClass` 相同、`Package` 相同、`CausedBy` 规范化后相似度 ≥ 90 归为同一问题；工具同时按 `pkglist` 白名单过滤 `discard_dbg_package`。
- **`*_members.json`**：`stats` / `meta` / `rows[]`（`org_row`、`branch`、`filter_reason`、`group`、`final_row`）/ `groups[]`（`group`、`final_row`、`count`、`device_ids`、`member_rows`、`representative_row`）。
- **合并输入 `_org.xls` 列**：`Id, Path, Version, ExpTime, ExpClass, "ExpType ", CurProcess, Package, Detail, CausedBy, extraTag, Count, Activity, DeviceId, Rom_Ram`。
- **Jira 表单列**：同上，但第 13 列为 `DeviceCount`；`Count` 与 `DeviceCount` 为整数。
- **交付目录层级**：`<folder>/<串号>/aee_exp/<事件目录>/`，`*.DEC/__exp_main.txt` 位于事件目录内。
- **两份扫描工具**：`/home/debian13/Start-Log-Scan`（V2.0.9，用于 `-m 0` 扫描）与 `/home/debian13/start-log-scan-releases/2.1.0`（V2.1.0，用于 `-dedup_org` 与所有 `xlrd`/`xlwt` 脚本）。仓库 `venv/bin/python` 不带 `xlrd`，不得用于读写这些表。
- **实跑参考脚本**：已固化在 `scripts/`（`per-build` 6 个），清单、数据契约与红线见 [scripts-guide.md](scripts-guide.md)；执行者不得依赖 `/home/debian13/tmp/<campaign>_*/` 仍在场。
