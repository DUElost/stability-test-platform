# #4707 V1 过渡止血：展锐 uniview 归档完整性校验 + 有界 Settle + #4600-2/3/4 收口

Status: implemented
Class: bug-fix
Related: #4707, #4600, #4689, #4611, #4529, ADR-0062 (D2.5 / D8.2 / D9.6), ADR-0054

## Decision

按 Owner 2026-12-28 拍板的「选项 A」授权（授权留痕 `#4689`）实施 `#4707` `V1-U1`，合并收口 `#4707` 的 V1 采集/证据完备性缺陷与 `#4600` 剩余 P1（#2/#3/#4）。本实现已按 `#4707` 执行规划修订 v1.1（响应 PR `#4711` 第 1 轮独立复核「退回规划者」，计入方案退回 1 次）闭合 B-1/B-2/B-3/B-6 与 A 项文档/PR 要求：

- **性质与出口**：本变更是 **过渡止血 + 终态出口 = #4689 Tier 2 随 V2 切量退役**；不新建持久化状态机、不新增 `STP_*` 环境变量、不改 `evidence_publication` / `shadow_merge` / `shadow_delivery` / `jira_handoff_*`。V2 Go Agent 同源根治归 `#4707` 的 `V2-U1`，排在 `#4697` U3 合入 `main` 后独立实施。
- **共享契约（`backend/agent/contracts/evidence.py`）**：新增纯标准库 `validate_uniview_archive(path)`，按物理类型分发而非按 `.tar.gz` 后缀猜类型。symlink 一律拒绝；regular `*.tar.gz` 必须通过 `tarfile.open(..., "r:gz")` 遍历全部成员、完整读通成员数据并排空压缩流至 EOF（验证 gzip CRC32/ISIZE，异常归为 `corrupt`），且至少含 1 个非零字节非壳成员；目录态（`001-...tar.gz/` 或无后缀 `001-.../`）递归不跟随 symlink，剔除壳文件（`unievent_info`、`unievent_info.json`、`.stp_event_meta.json`、`exp_main.txt`、`exp_detail.txt`、`NOT_DUMPED_FILES_RECORD`）与 0 字节文件/空子目录后须有至少 1 个 payload 文件，目录名以 `.tar.gz` 结尾记 `committed=True`。`unisoc_event_evidence()` 仅对校验通过的主归档（或既有单文件 `tombstone*`/`detail.txt`、或既有 `Reboot` 无 tar 豁免）置 `primary_archive=True`，空壳展开目录与损坏 tar 返回 `False`，使 `shadow_merge` 既有 `evidence_complete` 代表优选与 `shadow_delivery` 的 `READY_WITH_GAPS` 自动生效。
- **采集状态机（`backend/agent/aee/unisoc_reconciler.py`）**：
  - `#4600` #2：远端变化检测改为「父目录 `ls -l` 签名 + `unievent_info` 字节/秒级 mtime + 目录子项 `ls -l` 清单」哈希；旧测试桩无标记输出时回退父目录签名。原地追加 `unievent_info`、同分钟补写 dump、`001-...` 改名为 `001-...tar.gz` 均可被下一拍检出。
  - `#4600` #3：发射意图键改为 `orig_dir#sha256(raw_line)` 稳定键，删除按下标 `orig_dir`/`#idx` 命名；同目录多条发生部分失败重试不再命中前条意图而吞掉后条。
  - `#4600` #4：`_match_archive_in_dir` 在有 `kick_datetime` 时只接受时间戳吻合且通过校验的候选，删除无匹配回退 `candidates[-1]`；排除集合并入 `baseline_tars | _seen_tars | used_tars`；损坏 regular tar 不占用名额并优先回退同时间戳完整展开目录。全目录拉取回退路径同样经该排除集合匹配。
  - `#4707` 有界 Settle（纯内存 `_pending_settle`，键同发生哈希）：构造参数注入 `monotonic_fn` 与 `archive_settle_seconds`（`baseline_freeze_on_start=True` 默认 20.0s，否则 0.0s 兼容历史单拍单测）。等待窗内（`now < first_seen + settle_seconds` 且非退出收口）严格区分 `committed`：`kind == "tar_gz"` 合法 regular `*.tar.gz` 零等待立即物化；`kind == "expanded_dir"` 且 `committed=True` 的目录态 `*.tar.gz/` 连续两拍目录指纹（目录名 + 条目集合 + 文件大小/总字节数）稳定且校验通过才可提前物化；`kind == "expanded_dir"` 且 `committed=False` 的无后缀工作目录（`meta_only` / `partial_dump`）窗口内一律禁止提前物化（即使两拍指纹相同也必须等设备提交为 `*.tar.gz` 或窗口到期）；`Reboot` 无 tar 豁免与 `payload_oversized_skipped` 维持零等待。等待窗到期或退出收口时照常物化保 Count：若此时仅有无后缀有效展开目录（PowerCycle 断电残留/不改名 ROM）则按有效展开目录接收（`has_primary_tar=True`），否则 `has_primary_tar=False` 并按既有规则抓侧车，由 `evidence.py` 拦住代表优选；已物化目录不做覆盖刷新（保留 `occurrence_key` 唯一）。pending 存在时 `_wait_until_next_tick` 把 180s 基线休眠截断为 3s 探测间隔。
  - `#4707` v1.1 B-2（发生级幂等检查点）：哈希型 `intent_name`（含 `#`）在 `_lookup_emit_intent`/`_acquire_emit_intent` 中按 `(intent_name, job_id)` 复用（校验 `dle_params.job_id == self._job_id` 防跨 Job 串染），解绑易变目录 `signature`；意图记录持久化 `signal_enqueued` 标记，enqueue 成功后即使 `create_local_event` 瞬断/目录签名变化，重试复用同一 `seq_no`/`envelope`/`dle_event_id`/`local_path` 且不重复 enqueue。`_emit_event_dir` 返回 `_EMIT_RESULT_PENDING` 且 `emitted_count > 0` 时立即 `_save_job_baseline_state()` 落盘已发射项的 `_emitted_occ_lines`/`_seen_tars`，且仅当其返回 `True`（检查点真实写入成功）时才清理已成功发射项对应的 `intent_name`；no-op（`baseline_freeze_on_start=False` / `state_store is None`）或写入异常（返回 `False`）时保留 intent 供同 Job/同 `state_store` 幂等重放（不提前写整目录 `_processed`，不清未发射/待重放项意图）。
  - `#4707` v1.1 B-3/B-6（有界退出保计数）：严守 `stop(timeout)` 有界不阻塞租约释放；`_run()` 退出前若 `_final_sweep_evt.is_set()`、`not _final_sweep_done.is_set()` 且 `_pending_settle` 非空（含 final_sweep 超时后 `stop()` 置停机位场景），执行一次零 ADB 本地 pending 收口——不调 `_sync_device_events_to_local`/`_capture_bounded_ylog`/`capture_throttled_sidecars`，仅基于本地已落盘 `event_dir` 强制物化残留 pending 项、登记 Signal/DLE、持久化状态并清空 `_pending_settle`，随后置 `_final_sweep_done`；本地收口仅在 `baseline_saved` 为真时清理全部已发射项 intent，否则仅在 `processed_saved` 为真时清理已写入 `_processed` 的目录对应 intent，二者皆落盘失败时保留 intent；`_emit_event_dir` 因 `NOT_REPORTABLE` 或 `new_occs` 为空提前返回时清理该 `orig_dir` 残留 `_pending_settle` 条目。
  - `_capture_bounded_ylog` 因单段 `> 40 MiB` 跳过时，在 `.stp_event_meta.json` 增记 `ylog_skipped_reason="oversize"` 与 `ylog_segment_size`（仅元数据留痕，不做 268 MB 截取）。
- **夹具判据不符更新（v1.1 §1 Scope / §5）**：既有单测向 `.tar.gz` 写入非 gzip 伪字节的夹具同步替换为合法 gzip+tar 字节且保持原业务断言：`backend/agent/tests/test_unisoc_reconciler_dedup_first.py`、`backend/agent/tests/test_unisoc_sidecar.py`（同时把 `0-20261219-100600.tar.gz` 对齐为 `kick_datetime` 吻合的 `001-2026-12-19_10-06-00.tar.gz`）、`backend/agent/tests/test_unisoc_offline_scan_dedup_first.py`（v1.1 §1 Scope 显式补列；`platform_event_evidence` 直接消费）。`test_unisoc_reconciler.py` 中仅断言旧意图键名的两行随 #4600 #3 改为前缀断言，业务断言保持不变。

## Alternatives

- **新建持久化 settle 表/SQLite 状态机**：弃——`#4689` 冻结红线明确禁止；pending 只承载 20s 内的瞬时写中态，纯内存即可有界收敛。
- **按事件类型硬编码预期文件名白名单（`DUMPSYS_*`/`SYS_WINSCOPE`/`pid_*_half`）**：弃——易随机型、ROM 与 `event_options` 漂移误杀；改用提交态优先 + 有界 Settle + 去壳非空 + 物理类型校验。
- **修改 `evidence_publication` 的 `VERIFIED` 语义或下游选优**：弃——下游已按 `evidence_complete` 选优/记 gap，根因是 `contracts/evidence.py` 凭目录存在谎报 `primary_archive`；收紧契约即可生效且不触碰禁改文件。
- **目录态 `.tar.gz/` 也走零等待 / 无后缀目录两拍稳定即提前物化**：弃——设备改名提交后仍可能继续补写，无后缀工作目录两拍静止也可能是 `partial_dump`（B-1 已证实会把残缺件以 `evidence_complete=True` 永久封口）；v1.1 明确仅 `committed=True` 的 `.tar.gz/` 可两拍稳定提前物化，无后缀目录窗口内一律暂缓。
- **哈希型 intent 继续绑定易变目录 `signature` / 部分发射不落盘检查点**：弃——富签名随子项清单变化叠加 DLE 瞬断/重启会产生重复 `seq_no` 与重复 DLE UUID（B-2 已证实）；改为 `(intent_name, job_id)` 复用 + `signal_enqueued` 标记 + PENDING 已发射项基线检查点。
- **final_sweep 超时后延长 stop 预算或跳过本地收口**：弃——有界租约释放优先，不能突破 `stop(timeout)`；v1.1 以零 ADB 本地 pending 收口在停机退出前保 Count（B-3）。
- **V1 实现 268 MB ylog 截取或一次性审计脚本入仓**：弃——超限保护阈值有意保留，P532 存量 58 条已人工审计补收清零；本次只补 2 个元数据字段。
- **同时修改 V2 Go Agent**：弃——`V2-U1` 硬前置为 `#4697` U3 合入 `main` 且为独立单元，不在 `V1-U1` Scope。

## Verification

- 先红：新测试先于实现落盘运行，`tests/test_uniview_archive_validation.py` 因缺少 `validate_uniview_archive` 收集失败，`backend/agent/tests/test_unisoc_reconciler_dedup_first.py` 因缺少 `SETTLE_POLL_INTERVAL_SECONDS` 收集失败；实现后全部转绿。
- 新增/更新单测覆盖 §4.1 全部 8 项与 v1.1 新增反例：`tests/test_uniview_archive_validation.py`（目录态 `.tar.gz/`、空壳 `/` 0 字节拦截、截断 gzip/截断 tar/坏 CRC、合法 tar 壳/非壳 payload、symlink、Reboot 豁免）与 `backend/agent/tests/test_unisoc_reconciler_dedup_first.py`（损坏 tar 回退展开目录且不入 `_seen_tars`、注入单调时钟的目录态/regular tar 时序交错、**v1.1 B-1：T+2/T+5 无后缀目录两拍静止仍不提前物化 + T+21 超时接收 PowerCycle 无后缀有效目录**、超窗 JE/ANR 保计数与侧车、`final_sweep` pending 立即物化、**B-2① DLE 瞬断 + 签名变化复用同一 seq_no/dle_event_id、B-2② 混合 pending 重启 + 签名变化总计 2 seq/2 唯一 DLE id、哈希意图拒绝跨 Job 残留**、**B-3 真实后台线程 + 可中断慢 shell 的 final_sweep 超时→stop→零 ADB 本地收口**、**B-6 NOT_REPORTABLE 提前返回清理 pending**、**第 2 轮返修：legacy/检查点写失败时保留已发射 intent 并在重启复用原 seq_no/dle_event_id + 本地收口持久化失败不误删 intent**、原地追加签名、意图哈希重试、时间戳错配回归、全目录回退排除 `_seen_tars`、pending 休眠截断、ylog 超限留痕）。
- 实跑（2026-12-28，worktree `fix/4707-unisoc-uniview-archive-settle`）：
  - `./scripts/project_python.sh scripts/run_pytest.py tests/test_uniview_archive_validation.py backend/agent/tests/test_unisoc_reconciler_dedup_first.py backend/agent/tests/test_unisoc_reconciler.py backend/agent/tests/test_unisoc_sidecar.py backend/agent/tests/test_unisoc_wake.py backend/agent/tests/test_unisoc_reconciler_exit_flush.py -q`：91 passed；
  - `./scripts/project_python.sh scripts/run_pytest.py backend/agent/tests/test_unisoc_offline_scan_dedup_first.py backend/agent/tests/test_b8_g3_round_scan.py backend/agent/tests/test_b11_u4_evidence_dec.py backend/agent/tests/test_unisoc_signal_trigger_v101.py backend/agent/tests/test_unisoc_signal_trigger_v102.py backend/agent/tests/test_platform_collector.py backend/agent/tests/test_4600_unknown_platform_mtk_partition.py tests/test_agent_import_boundary.py -q`：122 passed；
  - v1.1 返修后：`./scripts/project_python.sh scripts/run_pytest.py /tmp/repro_4711_review.py -q -k "not repro_5"`（第 1 轮复核反例脚本，B-4 已归 `#4600` #7b）→ 5 passed（R1/R2/R3/R3b/R4 全绿）；
  - `./scripts/project_python.sh scripts/run_pytest.py backend/agent/tests -q`：4249 passed, 2 skipped, 1 既有无关环境失败 `test_flash_preflight_v102.py::test_dialout_absent_and_no_rule_fails`（与 2026-12-28 `#4600-1` Agent Note 记录同项，本改动路径外）；
  - `./scripts/project_python.sh tools/dev/check-internal-ip-leak.py --check`：通过（5093 文件）；
  - `./scripts/project_python.sh -m ruff check ...` 涉及文件：All checks passed；
  - `./scripts/project_python.sh scripts/run_gates.py check:quick`：ruff/eslint/tsc 通过后止于 `knip` 既有环境失败（`openapi-typescript` Unused devDependencies / Unlisted binaries，主检出复现同项）；其余 quick gates 逐项实跑通过：compileall、layering、orphan-models、gov-surface、ai-work、god-files、inner-imports、tool-contract-fixture、tool-manifest、transitions、proto-drift、sync-db-ratchet；`openapi-drift` 因本机 `openapi-typescript` 不可用未通过（与 `#4600-1` Agent Note 记录同项）。
  - PR Required CI 6/6（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）以 PR 页面结果为准；本地成功不替代 required CI。

## Revisit

- 合入不等于生效：硬前置为独立复核结论「通过」后由 Owner 转 `ready` 合入；随后按激活流程先部署控制面（生效 `backend/agent/contracts/evidence.py`），再向展锐现网机队推送 Agent 热更新（生效 `unisoc_reconciler.py`）。
- `V2-U1` 待 `#4697` U3 合入 `main` 后切分支开工，在 `agent-go/internal/logfunnel/collector_unisoc.go` 实现跨语言同构校验与 Go 端侧 Settle 根治；其后 V1 本次改动模块按 `#4689` Tier 2 随 V2 切量整片退役。
- 观察（不阻断）：`_remote_dir_change_signature` 为每个远端 uniview 目录每拍增加 1 次组合 `adb shell` 探测（`stat` + `ls -l`）；pending 期间休眠截断为 3s，生产需关注多主机高频异常时的 adb 往返开销。目录态稳定性指纹包含候选目录名，仅改名也会重置一次稳定性观测（保守多等 1 拍）。
- 观察（不阻断）：`archive_settle_seconds` 默认 20s 依赖真实 Job 的 `baseline_freeze_on_start=True`；未启用基线冻结的直调单测/旧调用保持 0s 兼容路径，不引入新环境变量。
- 已知边界（不扩大本轮 Scope）：同目录字节完全相同的 `raw_line` 折叠（B-4）归 `#4600` #7b（P2）；`_remote_dir_change_signature` 探测瞬断回退 `fallback_sig` 抖动（B-5）保留旧 stub 兼容回退，非阻塞；若宿主机遭遇不可中断阻塞导致退出线程在 `stop(timeout)` 内未返回，`stop(timeout)` 仍按超时立刻返回以保证租约释放（有界租约释放优先于不可中断阻塞后的补收）。
