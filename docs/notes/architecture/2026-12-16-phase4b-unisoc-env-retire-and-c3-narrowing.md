# ADR-0051 Phase 4b 收口展锐四路径键 & C3 过渡项窄化续期（2026-12-16）

Status: implemented
Class: architecture

## Decision

针对 `docs/governance/transitions.json` 于 `2026-12-15` 到期的两条在途过渡项，核对生产真实配置（`/home/debian13/stp-releases/env.backend` 与 `/mnt/stp-aee/packages/`）后分别处置：

1. **收口 `unisoc-env-path-keys`（Phase 4b → `done`）**
   - 核实生产 `env.backend` 已启用 `STP_AGENT_UNISOC_LOG_SCAN_PACKAGE_REF=Monkey-Log-Scan-GT-SPRD/2026.11.20` 与 `STP_AGENT_UNISOC_SCAN_RESULT_PACKAGE_REF=Scan-Result-GT/2026.12.07`，且两包已在站点 `packages/` 发布就位；
   - 按 ADR-0042 v1.3 D3 豁免条款与 `agent_env_sync` 退役顺序，移除 `UnisocScanRunner.configure` 对 `STP_UNISOC_{LOG_SCAN,SCAN_RESULT}_{PYTHON,SCRIPT}` 的 env 回退读取；从 `_AGENT_SCOPED_ENV_KEYS` 移出四项 `STP_AGENT_UNISOC_*_{PYTHON,SCRIPT}`，从 `AGENT_PATH_ENV_KEYS` 移出四项 `STP_UNISOC_*_{PYTHON,SCRIPT}`；
   - 将上述 8 个退役键同步登记至 `docs/development/environment-variables.md` §6、`backend/services/agent_env_sync.py::RETIRED_ENV_KEYS`（随热更新清理主机 `.env` 遗留行）与 `tests/test_removed_env_keys.py::MIN_LEDGER_KEYS`，清理 `backend/.env.example` / `backend/agent/.env.example`，为 `ADR-0032` §D3 表格加行内移除标注并重跑 `env_inventory.py --write`。

2. **窄化并短续期 `dedup-scan-env-fallback-window`（#3075 C3 → `active`，`due` 2026-12-31）**
   - 核实生产 `env.backend` 尚未设置 `STP_AGENT_DEDUP_SCAN_PACKAGE_REF`，机队仍通过 `STP_AGENT_DEDUP_SCAN_{PYTHON,SCRIPT}` 运行 `Start-Log-Scan-releases/2.1.1-runtime-20261106`，且 `tool_manifest.json` / 站点 `packages/Start-Log-Scan/` 仅登记至 `2026.09.22`；`EvidenceUploader._resolve_aee_extract_tool` 亦依赖 `STP_DEDUP_SCAN_SCRIPT`；
   - 因此不能直接删除 `ScanRunner` 的 env 路径回退与 `STP_DEDUP_SCAN_*` 键，否则生产 MTK 扫描与 `aee_extract` 会中断。将该条目 `what` 窄化为仅限 `ScanRunner` / `Start-Log-Scan`，并按合规短续期至 `2026-12-31`。

## Alternatives

- **连同 `ScanRunner` / `STP_DEDUP_SCAN_*` 一并移除**：弃——生产未启用 `STP_AGENT_DEDUP_SCAN_PACKAGE_REF` 且 `2.1.1-runtime-20261106` 尚未打包登记，直接撤回退会造成生产扫描停摆。
- **两项都仅续期不做 Phase 4b 收口**：弃——Unisoc 两侧包引用已在生产生效，继续留着四组旧路径键与回退读取面只是在途技术债。

## Verification

- `env_inventory.py --write && --check`
- `check_transitions.py --self-test && check_transitions.py`
- `tests/test_removed_env_keys.py`、`backend/agent/tests/test_unisoc_scan_runner.py`、`backend/tests/services/test_agent_env_sync.py`、`tests/test_transitions_registry.py`
- `scripts/run_gates.py check:quick`

## Revisit

- 完成 `Start-Log-Scan@2.1.1-runtime-20261106` 打包登记（`tool_manifest.json` + 站点 `packages/`）、在生产 `env.backend` 启用 `STP_AGENT_DEDUP_SCAN_PACKAGE_REF` 并实机验证全机队（含 `EvidenceUploader._resolve_aee_extract_tool`）后，另单移除 `ScanRunner` env 回退与 `STP_DEDUP_SCAN_{PYTHON,SCRIPT}` 并把 `dedup-scan-env-fallback-window` 转为 `done`。
