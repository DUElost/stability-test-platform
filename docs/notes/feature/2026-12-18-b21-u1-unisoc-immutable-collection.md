# B21-U1：展锐不可变单次发生采集、基线冻结与采集健康记录

Status: implemented
Class: feature
Related: #4529, #4104, ADR-0062 (D2.5 / D8.2 / D9.6 / §11 场景 15–16)

## Decision

升级 Agent 侧展锐采集链（`UnisocUniviewReconciler`、`contracts/uniview_info.py`、`contracts/evidence.py`、`aee/paths.py`、`aee/device_log_event_client.py`、`job_session.py`），使之成为展锐 `DEDUP_FIRST` 离线扫描与代表性证据发布的唯一本地事实源：

1. **按 Job 冻结设备存量基线（免疫 1970 坏时钟）**：`JobSession` 为真实展锐 Job 启动 `UnisocUniviewReconciler(..., baseline_freeze_on_start=True)`，首拍冻结 `/data/ylog/uniview_exception/` 各目录的已有 tar 列表与 `unievent_info` 发生行偏移并持久化到 `state_store`，全程不依赖设备挂钟时间；历史存量不拉取、不发射，基线后新增的发生（即使时钟停在 `1970-01-01`）照常增量采集。
2. **不可变单次发生目录与增量拉取**：复用同一 `event_id` 目录（如 `Assert.110000001`、`NE.103000003`）新增发生时，仅增量拉取最新 `unievent_info` 与新增 `NNN-*.tar.gz` / 展开数字目录，物化到独立不可变目录 `{local_root}/uniview_events/{plan_run_id}/{serial}/{orig_dir}-{YYYY-MM-DD-HHMMSS}[_s{seq}]/`，写入单次发生的 `unievent_info` 与 `.stp_event_meta.json`（含 `occurrence_key`、证据完备性字段及 D9.6 命名属性），并在 Job 首拍缓存设备级 `rom_ram.json`（ROM/RAM SKU + `ro.internal.build.version`），同时对 `/data/ylog/ap/*.ylog` 做单文件 ≤ 40 MiB 的有界切片抓取。
3. **确定性 `occurrence_key` 与双平台证据完备口径**：DLE 注册载荷透传 `compute_occurrence_key(platform="UNISOC", serial, db_path, aee_ts, raw_event_type)`；`contracts/evidence.py` 新增 `unisoc_event_evidence()` 并在 `evidence_complete()` 兼容展锐口径（含无 tar 的 `Reboot` 发生与超限跳过载荷的区分）。
4. **采集健康状态文件与默认开启 `inotifyd` 唤醒**：按 `plan_run_id` 原子维护 `{local_root}/uniview_events/{plan_run_id}/.collection_health.json` 供 U2 离线 S4 扫描区分为真零结果（`EMPTY`）还是 ADB 采空（`MISSING`）；`STP_WATCHER_UNISOC_INOTIFYD` 默认值改为 `true`（设备不支持时自动降级回周期 reconciler）。

## Alternatives

- **方案 A（否决）：继续复用 `uniview_watcher/{stamp}/{serial}/{orig_dir}` 并在原地覆盖**。同目录二次发生会覆盖首次证据且无法在离线 S4 中按发生粒度去重计数，也无法满足 ADR-0062 D2.5 与场景 16。
- **方案 B（否决）：用设备墙钟时间阈值过滤历史事件**。真机 `Reboot.103000002` 等目录实测存在 `1970-01-01` 条目，且刷机/断电后设备时钟常回落，墙钟过滤会系统性漏采新异常或误采历史异常。
- **方案 C（否决）：全量拉取 `/data/ylog/ap/`**。真机实测 `/data/ylog/ap/` 可达 4.2 GiB，全量拉取会阻塞 ADB 提取预算；仅取最近 1–2 个 ≤ 40 MiB 分段即可覆盖 `Scan-Result-GT` 的 ±120s `ylog_enrich` 时间窗。

## Verification

- 在隔离 worktree 运行内存保护测试：
  - `python scripts/run_pytest.py backend/agent/tests/test_unisoc_reconciler_dedup_first.py backend/agent/tests/test_unisoc_reconciler.py backend/agent/tests/test_unisoc_wake.py backend/agent/tests/test_unisoc_reconciler_exit_flush.py backend/agent/tests/test_job_session.py`
  - `python scripts/run_gates.py check:quick`
- 覆盖 1970 坏时钟基线隔离与增量拉取、同秒 `Assert` 连发 `_s1` 不可变目录隔离、无 tar 异常 `Reboot` 证据完备判定、>40 MiB ylog 分段跳过、ADB 断联健康态落盘与恢复、以及 `STP_WATCHER_UNISOC_INOTIFYD` 默认开启。

## Revisit

- 后续 U2 落地离线 `UnisocScanRunner` 时，直接消费 `uniview_events/{plan_run_id}/{serial}/`、`rom_ram.json` 与 `.collection_health.json`。
- 若未来真机出现超过 40 MiB 的单分段 ylog 且确需丰富 `CausedBy`，再评估按时间窗在设备端做尾部截取而非整段拉取。
