#!/usr/bin/env python3
"""上帝文件行数封顶全仓棘轮门禁（#736 升级版）。

两层防线：
1. **重点瘦身表 `CEILINGS`**（#736 / #1520 历史核心文件）：保留既有严格封顶
   （低于全局阈值 1,000 行），只允许向好的方向走；
2. **全仓扫描棘轮**（扫描 `backend/`、`agent-go/`、`frontend/src/`、`tools/`、`scripts/`
   下的全部手写生产/工具源码，排除测试与自动生成文件）：
   - **默认硬顶 `DEFAULT_MAX_LINES = 1000`**：任何新建或当前 ≤1,000 行的生产/工具文件
     不得超过 1,000 行；
   - **存量大文件基线 `LEGACY_CEILINGS`**：2027-01-02 基线（`main@516a09955`）上
     已超过 1,000 行的 98 个存量文件按实测行数锁定，**只降不升**；拆分瘦身后在同 PR
     下调或移除条目，确需上调必须在 PR 描述里写明理由。

退出码：超限或有**过期条目**（文件已不存在/被改名）→ 1 并逐条列出；
`CEILINGS` 为空 → 2（「什么都没检查」不能长得像「全绿」）；否则 0。
`--self-test` 离线红绿自证（与本文件同 step 运行，防分类规则回归）。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

#: 新建或当前 ≤1,000 行的生产/工具源码默认硬顶。
DEFAULT_MAX_LINES = 1000

#: 全仓扫描根目录（相对仓库根）。
SCAN_DIRS: tuple[str, ...] = (
    "backend",
    "agent-go",
    "frontend/src",
    "tools",
    "scripts",
)

#: 纳入统计的手写源码后缀。
SOURCE_EXTS: frozenset[str] = frozenset(
    {".py", ".ts", ".tsx", ".go", ".js", ".jsx", ".sh"}
)

#: 自动生成产物后缀（豁免行数上限）。
EXCLUDED_SUFFIXES: tuple[str, ...] = (
    ".pb.go",
    "_pb2.py",
    "_pb2.pyi",
    ".d.ts",
)

#: 跳过的目录名（测试目录、依赖、构建产物与自动生成目录）。
EXCLUDED_DIRS: frozenset[str] = frozenset(
    {
        "tests",
        "__tests__",
        "node_modules",
        "__pycache__",
        "generated",
        "proto_v2",
        ".venv",
        "venv",
        ".git",
        "dist",
        "build",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "htmlcov",
        ".tox",
        "vendor",
    }
)

#: 重点瘦身表（#736 / #1520）：保持低于 1,000 行的严苛封顶，禁止删条目。
CEILINGS: dict[str, int] = {
    "backend/api/routes/plan_runs.py": 507,
    "backend/api/routes/agent_api.py": 411,
    "backend/api/routes/projects.py": 378,
    "backend/agent/main.py": 34,
}

#: 存量超千行生产/工具源码冻结基线（2027-01-02 `main@516a09955` 实测，98 个文件）。
#: 棘轮规则：只降不升；瘦身至 ≤1,000 行后可从本表移除，文件改名/删除时须同步移除。
LEGACY_CEILINGS: dict[str, int] = {
    "agent-go/cmd/stp-agent/main.go": 1705,
    "agent-go/internal/engine/actions.go": 1273,
    "agent-go/internal/engine/engine.go": 2513,
    "agent-go/internal/exporter/extract.go": 1211,
    "agent-go/internal/exporter/runner.go": 1076,
    "agent-go/internal/logfunnel/collector_unisoc.go": 1005,
    "agent-go/internal/natsclient/client.go": 1055,
    "agent-go/internal/objstore/client.go": 1118,
    "agent-go/internal/priv/usbnet_cmds.go": 1568,
    "agent-go/internal/priv/usbnet_conf_ledger.go": 1158,
    "backend/agent/aee/reconciler.py": 1528,
    "backend/agent/aee/unisoc_reconciler.py": 2093,
    "backend/agent/contracts/device_return.py": 1312,
    "backend/agent/critical_section.py": 1100,
    "backend/agent/device_discovery.py": 1241,
    "backend/agent/event_uploader.py": 1009,
    "backend/agent/firmware_cache.py": 1738,
    "backend/agent/heartbeat_thread.py": 1113,
    "backend/agent/pipeline_engine.py": 4373,
    "backend/agent/registry/local_db.py": 1875,
    "backend/agent/scripts/custom_memleak_monitor/custom_memleak_monitor.py": 1143,
    "backend/agent/scripts/flash_firmware/flash_firmware.py": 4318,
    "backend/agent/scripts/flash_firmware_unisoc/flash_firmware_unisoc.py": 1256,
    "backend/agent/scripts/flash_firmware_unisoc_bsl/flash_firmware_unisoc_bsl.py": 2419,
    "backend/agent/scripts/flash_firmware_unisoc_bsl_vbus/flash_firmware_unisoc_bsl_vbus.py": 2253,
    "backend/agent/scripts/powercycle_disarm/_lib.py": 1101,
    "backend/agent/scripts/powercycle_setup/_lib.py": 1247,
    "backend/agent/stp_agent_priv.py": 3869,
    "backend/agent/usb_net_manager.py": 3245,
    "backend/api/routes/dedup.py": 1034,
    "backend/api/routes/devices.py": 1086,
    "backend/api/routes/hosts.py": 2629,
    "backend/api/routes/plans.py": 2042,
    "backend/core/metrics.py": 1771,
    "backend/scheduler/cron_scheduler.py": 1170,
    "backend/scheduler/device_lease_reconciler.py": 1600,
    "backend/scheduler/recycler.py": 1770,
    "backend/scripts/batch_hot_update.py": 1074,
    "backend/services/admission_pump.py": 1001,
    "backend/services/admission_v2.py": 3122,
    "backend/services/agent_claim.py": 1203,
    "backend/services/ai_assistant/orchestrator.py": 1105,
    "backend/services/compat_rerun.py": 1054,
    "backend/services/dedup_scan.py": 2061,
    "backend/services/delivery_export_v2.py": 1683,
    "backend/services/delivery_v2.py": 2462,
    "backend/services/device_inventory_query.py": 1154,
    "backend/services/device_return.py": 2839,
    "backend/services/file_server_monitor.py": 1118,
    "backend/services/host_capabilities.py": 2290,
    "backend/services/host_inventory_query.py": 1355,
    "backend/services/issue_fact_store.py": 2004,
    "backend/services/jira_handoff_builder.py": 1967,
    "backend/services/jira_handoff_export.py": 1118,
    "backend/services/jira_handoff_identity.py": 1774,
    "backend/services/log_funnel_v2.py": 2640,
    "backend/services/monitoring_v2.py": 1653,
    "backend/services/network_return.py": 1417,
    "backend/services/network_supply.py": 1522,
    "backend/services/plan_chain_trigger.py": 1308,
    "backend/services/plan_dispatcher_core.py": 1189,
    "backend/services/plan_dispatcher_sync.py": 1995,
    "backend/services/plan_parameter_projection.py": 1595,
    "backend/services/plan_run_abort.py": 1041,
    "backend/services/plan_run_devices.py": 1710,
    "backend/services/plan_run_watcher_summary.py": 1372,
    "backend/services/run_console.py": 1185,
    "backend/services/telemetry_kv.py": 1402,
    "backend/services/trigger_v2.py": 3392,
    "backend/services/usbnet_host_probe.py": 1052,
    "backend/tasks/saq_tasks.py": 1303,
    "frontend/src/components/delivery/V2DeliveryWorkbench.tsx": 1274,
    "frontend/src/components/device/ExpandableDeviceTable.tsx": 1669,
    "frontend/src/components/host/HostDetailDrawer.tsx": 2563,
    "frontend/src/components/issues/HandoffWorkbench.tsx": 1146,
    "frontend/src/components/network/ExpandableHostTable.tsx": 2026,
    "frontend/src/components/pipeline/PlanStepInspector.tsx": 1284,
    "frontend/src/components/plan-run/AnomalyDashboard.tsx": 1396,
    "frontend/src/components/plan-run/DeviceDetailDrawer.tsx": 1047,
    "frontend/src/hooks/useHostOperations.ts": 1192,
    "frontend/src/hooks/useRealtimeV2.ts": 1049,
    "frontend/src/pages/devices/DevicesPage.tsx": 1241,
    "frontend/src/pages/execution/PlanExecutePage.tsx": 1774,
    "frontend/src/pages/hosts/HostsPage.tsx": 1648,
    "frontend/src/pages/orchestration/usePlanEditForm.ts": 1133,
    "frontend/src/pages/scripts/ScriptManagementPage.tsx": 1156,
    "frontend/src/pages/storage/FileServerPage.tsx": 1010,
    "frontend/src/utils/api/types.ts": 4250,
    "scripts/ci/pr_review_gate.py": 1048,
    "tools/dev/ai_work.py": 2086,
    "tools/dev/batch_status.py": 1108,
    "tools/dev/check_governance_surface.py": 2911,
    "tools/dev/check_resource_anchors.py": 3362,
    "tools/dev/check_sync_db_ratchet.py": 1200,
    "tools/dev/doc_search.py": 1020,
    "tools/dev/gen_proto_v2.py": 1342,
    "tools/site_config/agents.py": 1015,
    "tools/site_config/stages.py": 1470,
}


def count_lines(path: Path) -> int:
    """文件行数（`splitlines`——末尾换行不算一行，与 `wc -l` 同口径）。"""
    return len(path.read_text(encoding="utf-8", errors="ignore").splitlines())


def _is_test_filename(name: str) -> bool:
    return name.startswith("test_") or name.endswith(
        (
            "_test.go",
            "_test.py",
            ".test.ts",
            ".test.tsx",
            ".spec.ts",
            ".spec.tsx",
            ".test.js",
            ".spec.js",
        )
    )


def iter_scanned_source_files(
    root: Path = ROOT,
    scan_dirs: tuple[str, ...] = SCAN_DIRS,
) -> list[str]:
    """返回扫描范围内全部手写生产/工具源码的排序相对路径（POSIX 格式）。"""
    results: list[str] = []
    for base in scan_dirs:
        base_dir = root / base
        if not base_dir.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base_dir):
            dirnames[:] = sorted(
                d
                for d in dirnames
                if d not in EXCLUDED_DIRS and not d.startswith(".")
            )
            for fname in sorted(filenames):
                p = Path(dirpath) / fname
                if p.suffix.lower() not in SOURCE_EXTS:
                    continue
                if any(fname.endswith(suf) for suf in EXCLUDED_SUFFIXES):
                    continue
                if _is_test_filename(fname):
                    continue
                results.append(p.relative_to(root).as_posix())
    return sorted(results)


def check_ceilings(
    ceilings: dict[str, int] | None = None,
    root: Path = ROOT,
) -> list[tuple[str, int, int]]:
    """校验指定封顶表，返回超限/过期清单 ``[(相对路径, 实际行数, 封顶值), ...]``。

    文件不存在同样计入（实际行数记 0、封顶值保留），由调用方按「过期条目」报红：
    文件被拆散/改名时应在本 PR 里同步移除条目，否则封顶表会慢慢变成摆设。
    """
    table = CEILINGS if ceilings is None else ceilings
    offenders: list[tuple[str, int, int]] = []
    for rel, limit in sorted(table.items()):
        path = root / rel
        actual = count_lines(path) if path.exists() else 0
        if actual > limit or not path.exists():
            offenders.append((rel, actual, limit))
    return offenders


def check_repo_ratchet(
    *,
    root: Path = ROOT,
    ceilings: dict[str, int] | None = None,
    legacy_ceilings: dict[str, int] | None = None,
    default_max_lines: int = DEFAULT_MAX_LINES,
    scan_dirs: tuple[str, ...] = SCAN_DIRS,
) -> tuple[list[tuple[str, int, int]], list[tuple[str, int, int]], int]:
    """全仓扫描棘轮检查，返回 ``(offenders, slimmed_legacy, scanned_count)``。

    - ``offenders``：超限文件（新建/普通文件 > default_max_lines，或登记文件 > 封顶值）
      以及已不存在的过期条目（actual=0）；
    - ``slimmed_legacy``：已瘦身至 ``<= default_max_lines`` 的存量登记项（仅作提示，不阻断）；
    - ``scanned_count``：本次扫描的手写生产/工具源码文件总数。
    """
    named = CEILINGS if ceilings is None else ceilings
    legacy = LEGACY_CEILINGS if legacy_ceilings is None else legacy_ceilings

    offenders: list[tuple[str, int, int]] = []
    slimmed_legacy: list[tuple[str, int, int]] = []

    # 1. 校验重点封顶表与存量超千行基线（含过期条目）
    seen: set[str] = set()
    for rel, limit in sorted(named.items()):
        seen.add(rel)
        path = root / rel
        actual = count_lines(path) if path.exists() else 0
        if actual > limit or not path.exists():
            offenders.append((rel, actual, limit))

    for rel, limit in sorted(legacy.items()):
        if rel in seen:
            continue
        seen.add(rel)
        path = root / rel
        actual = count_lines(path) if path.exists() else 0
        if not path.exists() or actual > limit:
            offenders.append((rel, actual, limit))
        elif actual <= default_max_lines:
            slimmed_legacy.append((rel, actual, limit))

    # 2. 全仓扫描未登记文件：统一执行 default_max_lines 硬顶
    scanned = iter_scanned_source_files(root=root, scan_dirs=scan_dirs)
    for rel in scanned:
        if rel in seen:
            continue
        actual = count_lines(root / rel)
        if actual > default_max_lines:
            offenders.append((rel, actual, default_max_lines))

    return offenders, slimmed_legacy, len(scanned)


def _format(offenders: list[tuple[str, int, int]]) -> str:
    lines = []
    for rel, actual, limit in offenders:
        if actual == 0:
            lines.append(
                f"  {rel}: 文件不存在（条目过期——拆分/改名时请在本 PR 里移除条目）"
            )
        else:
            lines.append(
                f"  {rel}: {actual} 行 > 封顶 {limit} 行（超出 {actual - limit}）"
            )
    return "\n".join(lines)


def _self_test() -> int:
    """离线红绿自证：重点封顶表 + 全仓棘轮各形态均可判。"""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "backend").mkdir()
        (root / "backend" / "tests").mkdir()
        (root / "backend" / "small.py").write_text("x = 1\n" * 10, encoding="utf-8")
        (root / "backend" / "legacy.py").write_text("x = 1\n" * 25, encoding="utf-8")
        (root / "backend" / "tests" / "test_huge.py").write_text(
            "x = 1\n" * 50, encoding="utf-8"
        )
        (root / "backend" / "auto.pb.go").write_text(
            "// gen\n" * 50, encoding="utf-8"
        )

        # 1. check_ceilings 既有三态兼容
        if check_ceilings({"backend/small.py": 10}, root):
            print("[self-test] 未超限的文件被判超限", file=sys.stderr)
            return 1
        over = check_ceilings({"backend/small.py": 9}, root)
        if [rel for rel, _, _ in over] != ["backend/small.py"]:
            print(f"[self-test] 超限判定错误：{over}", file=sys.stderr)
            return 1
        stale = check_ceilings({"backend/gone.py": 1}, root)
        if [rel for rel, _, _ in stale] != ["backend/gone.py"]:
            print(f"[self-test] 过期条目判定错误：{stale}", file=sys.stderr)
            return 1

        # 2. 全仓棘轮：绿（测试与生成文件豁免、存量在基线内）
        off, slim, cnt = check_repo_ratchet(
            root=root,
            ceilings={"backend/small.py": 10},
            legacy_ceilings={"backend/legacy.py": 25},
            default_max_lines=20,
            scan_dirs=("backend",),
        )
        if off or slim or cnt != 2:
            print(f"[self-test] 绿态误报：off={off} slim={slim} cnt={cnt}", file=sys.stderr)
            return 1

        # 3. 全仓棘轮：新建超限文件 → 红
        (root / "backend" / "new_god.py").write_text("x = 1\n" * 21, encoding="utf-8")
        off_new, _, _ = check_repo_ratchet(
            root=root,
            ceilings={"backend/small.py": 10},
            legacy_ceilings={"backend/legacy.py": 25},
            default_max_lines=20,
            scan_dirs=("backend",),
        )
        if [rel for rel, _, _ in off_new] != ["backend/new_god.py"]:
            print(f"[self-test] 新建超限文件未拦住：{off_new}", file=sys.stderr)
            return 1
        (root / "backend" / "new_god.py").unlink()

        # 4. 全仓棘轮：存量文件增长 1 行 → 红
        (root / "backend" / "legacy.py").write_text("x = 1\n" * 26, encoding="utf-8")
        off_grow, _, _ = check_repo_ratchet(
            root=root,
            ceilings={"backend/small.py": 10},
            legacy_ceilings={"backend/legacy.py": 25},
            default_max_lines=20,
            scan_dirs=("backend",),
        )
        if [rel for rel, _, _ in off_grow] != ["backend/legacy.py"]:
            print(f"[self-test] 存量文件超限未拦住：{off_grow}", file=sys.stderr)
            return 1

        # 5. 全仓棘轮：存量文件瘦身至 ≤ default_max_lines → 绿并给提示
        (root / "backend" / "legacy.py").write_text("x = 1\n" * 18, encoding="utf-8")
        off_slim, slimmed, _ = check_repo_ratchet(
            root=root,
            ceilings={"backend/small.py": 10},
            legacy_ceilings={"backend/legacy.py": 25},
            default_max_lines=20,
            scan_dirs=("backend",),
        )
        if off_slim or [rel for rel, _, _ in slimmed] != ["backend/legacy.py"]:
            print(f"[self-test] 存量瘦身判定错误：off={off_slim} slim={slimmed}", file=sys.stderr)
            return 1

        # 6. 行数口径：末尾换行不算一行（与 wc -l 同）
        (root / "exact.py").write_text("a\nb\nc\n", encoding="utf-8")
        if count_lines(root / "exact.py") != 3:
            print("[self-test] 行数口径错误（末尾换行被多算）", file=sys.stderr)
            return 1

    print("[OK] check_god_files_ceiling self-test 通过（全仓默认硬顶/存量棘轮/瘦身提示/过期/豁免均验证）")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="上帝文件行数封顶全仓棘轮门禁（#736）")
    parser.add_argument("--self-test", action="store_true", help="离线红绿自证")
    args = parser.parse_args(argv)

    if args.self_test:
        return _self_test()

    if not CEILINGS:
        print("[FAIL] CEILINGS 为空——门禁什么都没检查", file=sys.stderr)
        return 2

    offenders, slimmed_legacy, scanned_count = check_repo_ratchet()
    if offenders:
        print(
            "[FAIL] 以下文件超过行数封顶或条目已过期（#736 全仓棘轮）：\n"
            f"{_format(offenders)}\n"
            f"新建/普通生产源码默认硬顶 {DEFAULT_MAX_LINES} 行，存量大文件只降不升；"
            "请拆分领域子模块（确需上调基线须在 PR 描述中写明理由）。",
            file=sys.stderr,
        )
        return 1

    for rel, limit in sorted(CEILINGS.items()):
        print(f"[OK] {rel}: {count_lines(ROOT / rel)} / {limit} 行")
    print(
        f"[OK] 全仓源码棘轮通过：共扫描 {scanned_count} 个手写生产/工具文件"
        f"（默认硬顶 ≤{DEFAULT_MAX_LINES} 行，存量登记 {len(LEGACY_CEILINGS)} 个均未增长）"
    )
    for rel, actual, limit in slimmed_legacy:
        print(
            f"[HINT] {rel}: 已瘦身至 {actual} 行（原基线 {limit}），"
            "可在方便时从 LEGACY_CEILINGS 移除"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
