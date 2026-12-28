# #4600-1 现网 V1 P0 止血：UNISOC 空回执采集健康按 host-local 串号校验

Status: implemented
Class: bug-fix
Related: #4600, #4677, #4675, #4611, #4689, #4529, ADR-0062 (D4.9 / §11 场景 15)

## Decision

按 #4689 2026-12-28 三代退役路线中「V1 冻结期仅允许 P0 最小止血（如 #4600-1）」的裁决，修复多主机 `DEDUP_FIRST` 中零异常主机永久拒发 `EMPTY` 空回执的 P0 缺陷：

- **根因**：影子扫描载荷 `device_serials` 按 PlanRun 全量下发（跨 host），而 `UnisocScanRunner._collection_health_verified` 用它逐台查询本机 `.collection_health.json`；本机健康文件只写本机启动过 `JobSession` 的设备，因此多主机 run 中零事件 host 必然命中外机串号，返回 `collection_health_missing:<外机串号>` 并永久停在 `MISSING`，FINAL shadow round 无法闭环，B11 preflight 被 coverage 硬门禁阻断。
- **控制面**：新增 `plan_run_scan_scope.load_plan_run_host_platform_serials(db, plan_run_id, host_id, platform)`，返回该 host 上 `JobInstance.started_at IS NOT NULL` 的预期平台设备串号（排除仅存在于 `PlanRunTargetDevice` 或 `PENDING → ABORTED` 从未启动 `JobSession` 的设备）。`build_scan_now_payload` 在 **UNISOC shadow** 路径额外下发 `host_device_serials`；`device_serials` 保持 PlanRun 全量，扫描 staging/mapping 契约不变。
- **Agent 透传**：`control_handler` 校验并透传 `host_device_serials`（要求同时有 `fact_round_id` 且为 list）→ `ScanRunner.enqueue_scan_now`/`_ScanJob` → `_execute_job`（仅传给 UNISOC runner）→ `UnisocScanRunner.run_scan_and_upload` → `_run_offline_round_scan_and_upload` → `_collection_health_verified(..., host_device_serials=...)`。
- **健康门禁**：显式提供 `host_device_serials` 时只校验本机预期串号的 `healthy` / `baseline_frozen` / `ticks_succeeded>=1`；显式空列表（本机无实际启动的 UNISOC JobSession 设备）允许 EMPTY，但仍拒绝已有本地健康记录中的不健康项；未提供字段（旧控制面）沿用原 `device_serials` 校验行为，保证 fail-closed 兼容。同步修正 `unisoc_shadow_empty_receipt_refused` 日志 reason 重复 `collection_` 前缀的问题。
- **兼容/激活**：旧控制面 + 新 Agent 回退旧校验；新控制面 + 旧 Agent 忽略新增字段，仍走旧监听逻辑。因此需先部署控制面，再向机队推 Agent 热更新后生效；本 PR 不改 DB 结构、不触碰现网环境。

## Alternatives

- **收窄影子 `device_serials` 为本机串号**：弃——`device_serials` 同时承担 PlanRun 全量 staging/mapping 作用域，收窄可能漏掉跨 host 迁移或历史目录中的日志，且改动面更大；拆出仅用于健康门禁的 `host_device_serials` 是最小方案。
- **Agent 侧直接按本机健康文件 key 交集校验**：弃——会把「本机预期设备缺健康记录」误判为健康，破坏 ADR-0062 D4.9 fail-closed 语义。
- **把所有 `JobInstance`（含 `PENDING → ABORTED` 未启动）都作为本机预期**：弃——从未启动 `JobSession` 的设备和仅在 `PlanRunTargetDevice` 快照中的设备不会写 `.collection_health.json`，沿用会继续阻塞 `EMPTY`（#4677）。
- **顺带处理 #4600-2–#7 或架构整合**：弃——#4689 冻结期只允许 P0 最小止血；其余项继续由 #4600/#4601 门禁管理，结构整合归 V2（#4678）。

## Verification

- 新增/更新单测：
  - `backend/agent/tests/test_unisoc_offline_scan_dedup_first.py`：多主机 payload 含外机串号时按本机 `host_device_serials` 签发 EMPTY；本机缺健康/不健康仍拒绝；显式空 host 预期集允许 EMPTY；旧控制面无字段时保持原 fail-closed。
  - `backend/agent/tests/test_scan_runner.py`：`_ScanJob.host_device_serials` 仅透传给 UNISOC runner。
  - `backend/agent/tests/test_control_handler_736.py`：新字段校验、透传与缺 `fact_round_id` 拒绝。
  - `backend/tests/services/test_plan_run_scan_scope.py`：UNISOC shadow payload 新增 `host_device_serials`（仅本机已启动 UNISOC Job），MTK shadow 与 legacy payload 不变；未启动 Job / 仅 TargetDevice 不入本机预期集。
- 实跑（2026-12-28）：
  - `env -i PATH="$PATH" PYTHONPATH=. scripts/run_pytest.py backend/agent/tests/test_unisoc_offline_scan_dedup_first.py test_control_handler_736.py test_scan_runner.py test_b8_g3e_empty_receipt.py -q`：95 passed；
  - `backend/agent/tests/test_unisoc_scan_runner.py test_b8_g3_round_scan.py test_scan_runner_shard_failure_visibility.py test_scan_runner_worker_guard.py test_unisoc_reconciler_dedup_first.py`：88 passed；
  - `backend/tests/services/test_plan_run_scan_scope.py`：13 passed；
  - `backend/tests/services/test_shadow_scan_rounds.py test_shadow_scan_capability_4044.py test_b8_4043_partition_hold.py test_shadow_scan_send_3875.py`：53 passed；
  - 全量 `backend/agent/tests/`：4228 passed, 2 skipped, 1 与本次改动无关的既有环境失败 `test_flash_preflight_v102.py::test_dialout_absent_and_no_rule_fails`（单跑同样失败，位于 flash preflight，不在本次变更路径）；
  - `ruff check` 涉及文件通过，`compileall` 通过；`scripts/run_gates.py check:quick` 在本 worktree 因无独立 frontend `node_modules` 止于 `eslint: not found`，其余 Python quick gates（env-inventory/ruff/compileall/layering/orphan-models/gov-surface/ai-work/god-files/inner-imports/tool-contract-fixture/tool-manifest/transitions/proto-drift/sync-db-ratchet）单独运行全部通过；`openapi-drift` 因无 `openapi-typescript` 未验证（本 PR 无前端改动）。

## Revisit

- 合并后需按现网 V1 维护窗口流程另行取得 Owner 对新基线部署授权（当前生产 `current=741c67f5b`，`/health` 503 SAQ_NOT_READY；既有授权基线为 `9788101ce`），构建新 release 并完成控制面部署 + Agent 热更新后，重触发已卡住的 P532 FINAL shadow round 验证 EMPTY 回执和 `_delivery` 生成。
- 待全机队 Agent 均支持 `host_device_serials` 后，可移除 Agent 对缺失字段的旧 `device_serials` 回退路径。
- #4600-2–#7、#4601 剩余项及 #4677 的采集→去重→15.4 架构裂缝仍按原门禁/V2 路线收口，不在本 P0 止血内。
