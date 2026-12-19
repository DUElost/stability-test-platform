# 展锐节流无 tar.gz JE/ANR 轻量侧车采集与 Scan-Result-GT 2.1.0 登记

Status: implemented
Class: feature
Refs: #4529

## Decision

针对展锐（UNISOC）`uniview` 在同目录短时间高频复现 JE/ANR 时仅追加 `unievent_info`、因冷却节流不生成 `.tar.gz` 导致离线扫描缺少堆栈并落入 200 位随机 `CausedBy` 兜底而无法去重的问题，实施两处协同增强：

1. **Agent 侧轻量侧车采集（`backend/agent/aee/unisoc_sidecar.py`、`backend/agent/aee/unisoc_reconciler.py`）**：
   - 在 `UnisocUniviewReconciler._materialize_immutable_occurrence_dir` 中，仅当本次发生为 `JE` 或 `ANR` **且** `has_primary_tar` 为 `False` 时，执行纯尽力（best-effort）侧车抓取，绝不阻断事件落盘，也绝不拉取 256MB 级 `.ylog` 文件。
   - **Dropbox 侧车（`dropbox_detail.txt`）**：按 UTC `event_time`（缺失时回退本地 `kick_datetime`）在 ±20s 窗口内检索 `/data/system/dropbox/*crash*.txt[.gz]` 或 `*anr*.txt[.gz]`，按 `tag` 吻合度与时间差排序并校验 `Process:` 同包后落盘（自动解压 `.gz`，单文件硬顶 2 MiB；无锚点 fail-closed）。
   - **JE Crash Logcat 侧车（`crash_logcat.txt`）**：仅对 `JE` 抓取 `logcat -b crash -v threadtime -d -t 200`，按 `kick_datetime`（±30s）与 `pid`/`proc` 精准切片落盘，防止历史或同窗其他应用崩溃串染。
   - **严重类型严格隔离**：`SWT`、`KE`、`SR`/`Reboot`、`Assert`、`WCN`、`NE`、`Jank` 与带主 `.tar.gz` 的正常事件完全跳过侧车采集；`.stp_event_meta.json` 增补 `dropbox_sidecar_captured` 与 `crash_logcat_captured` 布尔字段，`unisoc_event_evidence` 仍以主 `.tar.gz` 判定 `primary_archive` 以确保 S7 优先挑选带完整归档的代表件。
2. **登记 `Scan-Result-GT/2.1.0`（`tool_manifest.json`）**：
   - 按 ADR-0051 只增不改约束在 `tool_manifest.json` 追记 `Scan-Result-GT/2.1.0`（对应 `DUElost/automation-toolkit#47` / tag `scan-result-gt/v2.1.0` 产物，原生解析 `dropbox_detail.txt`、`crash_logcat.txt` 与流式解析 `YLOG-ZIP` 二进制通道）。

## Alternatives

- **方案甲（在 Reconciler 放宽 `MAX_YLOG_SEGMENT_BYTES` 拉取 256MB `.ylog`）**：否决。每次高频 JE 复现拉取 256MB 会导致单机盘与 ADB 通道带宽爆炸，且设备端 `ylog` 仍可能轮转；数 KB 级的 `dropbox_detail.txt` 与 `crash_logcat.txt` 在发生当下即可低成本固化真实堆栈。
- **方案乙（仅靠 Scan-Result-GT 放宽兜底策略，按包名合并无堆栈 JE/ANR）**：否决。同一应用可能同时存在多个不同根因的崩溃（例如 `NullPointerException` 与 `ForegroundServiceStartNotAllowedException`），缺失堆栈时粗粒度按包名合并会掩盖真实新问题；捕获真实堆栈才能做到准确去重。

## Verification

- 新增并运行展锐侧车与 reconciler/S4 测试：`scripts/run_pytest.py backend/agent/tests/test_unisoc_sidecar.py backend/agent/tests/test_unisoc_reconciler.py backend/agent/tests/test_unisoc_reconciler_dedup_first.py backend/agent/tests/test_unisoc_offline_scan_dedup_first.py backend/agent/tests/test_unisoc_scan_runner.py -q`
- 离线验证 `Scan-Result-GT/2.1.0` 解析侧车目录产出的 `CausedBy` 与非兜底去重结果。
- 运行仓库静态检查与 `tool_manifest` 校验：`tools/dev/check_tool_manifest.py --self-test`、`tools/dev/check_tool_manifest.py --base origin/main`、`tools/dev/check-internal-ip-leak.py --check` 及 `scripts/run_gates.py check:quick`。

## Revisit

- PR 合入后，在站点 `/mnt/stp-aee/packages/tool_manifest.json` 同步并切控制面/Agent `STP_*_UNISOC_SCAN_RESULT_PACKAGE_REF=Scan-Result-GT/2.1.0` 后，观察新展锐长稳 PlanRun 中节流 JE/ANR 的 `dropbox_sidecar_captured` / `crash_logcat_captured` 命中率与随机兜底占比是否收敛到 0。
