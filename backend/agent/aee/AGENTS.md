# AEE crash detection chain (初筛选)

> 本文件仅叠加 AEE 领域细节；**任何任务开始前**，若祖先契约尚未加载，依次读取
> [仓库根 `AGENTS.md`](../../../AGENTS.md)、[Agent 契约](../AGENTS.md)，再使用本文件。
> **风险评级 S/A/B 的实现在控制面** `backend/services/log_observation.py:aggregate_risk_summary`（DLE 权威 + 未链接 signal），
> 规则表见 `docs/design/2026-scan-upload-merge-contract.md` —— 本文只写 Agent 侧的采集与上报。

两层互补，Reconciler 为主、inotifyd 为兜底：

## 平台路由（#73 / ADR-0032 D6，supersede #220 单白名单）

AEE 是**联发科专有机制**，展锐/高通机型没有 `/data/aee_exp`。`JobSession` 在启动
Reconciler 前先探测 `ro.soc.manufacturer`（回退 `ro.board.platform` 前缀）归一化为
`MTK` / `UNISOC` / `QCOM` / `UNKNOWN`，再按平台路由（`job_session._resolve_reconciler_class`）：
MTK/UNKNOWN → `AeeDbHistoryReconciler`，UNISOC → `UnisocUniviewReconciler`
（`unisoc_reconciler.py`，轮询本地 `uniview_watcher` 树，ADR-0032 D8），QCOM → 跳过。
原 `STP_WATCHER_AEE_RECONCILE_PLATFORMS` 单白名单键已随路由删除。

Collector 同样按平台分发（`collector.get_collector_for_platform`）：MTK/UNKNOWN →
`MtkPlatformCollector`；UNISOC → `UnisocPlatformCollector`（**真实现**：`parse_metadata`
读 `/data/ylog/uniview_exception/{Type}.{event_id}/unievent_info`——**JSONL**，无 `.json`
后缀；旧文件名 `unievent_info.json` 仅作兼容回退，真机从未观测到）；QCOM → stub
（`parse_metadata` 抛 `CollectorError`），有对应设备时跳过。协议**只有** `parse_metadata`：
`detect` 已随 R4-a a1 删除（全仓零调用点，平台判定唯一权威是
`backend.agent.device_platform.detect_device_platform`，见 `collector.py` 的 Protocol docstring）。

- 探测结果按 serial 进程内缓存，并随心跳写入 `device.platform`
- `UNKNOWN` **恒放行**（按 MTK 处理）— adb 抖动导致的探测失败不该让 MTK 机型漏采崩溃信号
- 生产实测（2026-07-26）：Z2581/Z2582 = UNISOC（`ums9230`），DAM-M500 / ELA-LX2 /
  ELA-LX3 / MLD-LX3 = MTK（`mt6768`）

## Reconciler（主路径，默认开）

启用判定、baseline/burst 节奏与配置优先级以 [`reconciler.py`](./reconciler.py) 的
`is_reconciler_enabled` / `AeeDbHistoryReconciler.__init__` 和 [Agent 配置示例](../.env.example)
为准；本入口不复制周期默认值。单次采集流程：
1. `inotifyd` 监听 `/data/aee_exp` 与 `/data/vendor/aee_exp` 时，Reconciler 接管期间仅将 `db_history` 更新作为触发点调用 `AeeDbHistoryReconciler.wake()`（受最小唤醒间隔保护），不再对目录下其他伴生文件（如 `slog`、`slog_bak`、`aee.lck`、`file_tree.txt`）走 `LogPuller` 或 `ArtifactUploader`
2. 唤醒或定时拍执行 `adb shell cat /data/aee_exp/db_history` + `/data/vendor/aee_exp/db_history` → sha256 对比判断是否变化
3. 新行 → 按 `db_history` 中记录的 `db_path` 直接 `adb pull` 对应的 `db.*` 整目录到 Agent HDD
4. 读 **`ZZ_INTERNAL`** 优先解析（CSV：parts[0]=exp_class, parts[7]=cur_process）
5. 读 `__exp_main.txt` fallback
6. `SignalEmitter.emit(source="reconciler")` → `extra={event_type, event_subtype, package_name, aee_ts, nfs_path}`

日志标记：`aee_reconciler_emit`（DEBUG 级，含 `pkg=` / `subtype=`）

## inotifyd（兜底路径）

Reconciler 启动失败或自关闭时自动回退：
1. `adb shell inotifyd - /data/aee_exp:nwx /data/vendor/aee_exp:nwx` 实时监听，仅正向放行 `db.*` 条目（不再维护黑名单）
2. 匹配条目拉取/创建 → `SignalEmitter.emit(source="inotifyd")`
3. 不读 ZZ_INTERNAL，`extra` 为 NULL（仅提供计数）

日志标记：`device_log_watcher_emit_fallback`（INFO 级，表示兜底激活）
回退标记：`aee_reconciler_emit_rollback`（WARNING 级，表示 Reconciler 启动失败）

## 监测目录

- MTK：`/data/aee_exp` + `/data/vendor/aee_exp`（`/data/aee_exp` 包含 ANR 信息，`/data/anr` 不再监测）
- UNISOC：`/data/ylog/uniview_exception`（单一真源：`collectors/unisoc.py` 的 `UNIVIEW_ROOT`，
  `unisoc_reconciler._DEVICE_UNIVIEW_ROOTS` 直接复用它）。旧值 `/data/uniview` +
  `/data/vendor/uniview` 是**框架侧**目录，真机从未在其下出现事件目录 → 采集恒空（#73）

## 数据流

```
ZZ_INTERNAL / __exp_main.txt → SignalEmitter → local SQLite outbox
  → POST /agent/log-signals → job_log_signal 表 (extra JSONB)
  → Frontend watcher-summary (按 category/package 聚合)
  → AnomalyDashboard (双饼图 + 包名榜) / WatcherSummaryCard (异常率进度条)
```

`count_dbg_process.py`（scan tool 目录下）独立统计工具，同样读 ZZ_INTERNAL，不与平台代码集成但解析逻辑对齐。
