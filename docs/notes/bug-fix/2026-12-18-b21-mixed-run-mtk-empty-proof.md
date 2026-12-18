# B21 场景 18 真机混部修复：MTK ScanRunner 过滤展锐 DLE 以免误阻零故障空回执

Status: implemented
Class: bug-fix
Batch: B21 (#4529)
Refs: #4529, ADR-0062 v2.2

## Decision

在 `backend/agent/scan_runner.py` 的 `ScanRunner.run_scan_and_upload` 中，对 `load_scan_events(host_id, plan_run_id)` 返回的 DLE 列表按 `platform == "mtk"`（缺省字段回退 `"mtk"`）做显式过滤，再用于 `self._scan_events` 与 `empty_result_proof_blocked = "events_present"` 判定。

## Alternatives

- 曾考虑修改控制面 `/api/v1/agent/device-log-events` 强制要求 `platform` 查询参数；但 `UnisocScanRunner` 侧已按 `platform == "unisoc"` 过滤且存量 Agent 不带该参数，在 `ScanRunner` 本地按平台过滤改动最小且完全向后兼容。

## Verification

- 现场在金丝雀主机（`172.21.x.x`）真机混部 `#2337`（MTK `2679` 零故障 + 展锐 `3072` 2 条 `JE.103000004`）复现 `scan_runner_empty_result_unproven evidence=events_present`；
- 新增回归测试 `test_mtk_scan_runner_ignores_unisoc_events_for_empty_proof` 并运行 `test_b8_g3_round_scan.py`、`test_unisoc_offline_scan_dedup_first.py`、`ruff`、`compileall`、`check_governance_surface.py --base origin/main` 及仓库级静态守卫。

## Revisit

- 随下一轮控制面发版与全量展锐主机热更新一并收敛。
