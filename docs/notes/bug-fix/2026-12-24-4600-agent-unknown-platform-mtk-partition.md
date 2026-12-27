# 修复 #4600-8：ScanRunner 与 scan_scope 将 UNKNOWN/空平台 DLE 归入 mtk 分区（Refs #4600, #4611）

Status: implemented
Class: bug-fix

## Decision

修复 `#4600` 第 8 项（T1-5a-agent，`#4611` 第一梯队）：Agent 侧扫描链路不再因严格字符串比较
而丢弃 `device.platform` 为 `UNKNOWN` 或空值的 MTK DLE 事件。

- **根因**：`backend/agent/scan_runner.py:478-485` 以 `str(platform or "mtk").lower() == "mtk"`
  过滤 `_scan_events`，`UNKNOWN` 被丢；`backend/agent/aee/scan_scope.py:272-276`（`scan_sources`）
  在 mtk 分区丢弃 `UNKNOWN`、却把空平台事件放进展锐分区；同文件 `312`（`stage_spill_inputs`）
  以 `platform.upper() == "MTK"/"UNISOC"` 精确比对，`UNKNOWN` 与空值在任一分区都被拒。
  这与 `backend/core/dedup_platform.py` 的 `_DEVICE_TO_DEDUP_PLATFORM`（`""`/`UNKNOWN` → `mtk`）
  及 `backend/agent/aee/CLAUDE.md`「`UNKNOWN` 恒放行（按 MTK 处理）」不一致。
- **修法**：在 `scan_scope.py` 新增 `dedup_partition_for_platform()`，按控制面同一词表映射
  `""`/`UNKNOWN`/`MTK` → `mtk`、`UNISOC` → `unisoc`、其余（如 `QCOM`）→ `None`；
  `scan_runner.py`（同包相对导入，不导入控制面 `backend.core.*`）、`scan_sources` 与
  `stage_spill_inputs` 统一改用该映射判定分区。空值 / `UNKNOWN` 现在只进 MTK 分区、
  不再泄漏进 UNISOC 分区；`platform="UNISOC"` DLE 不会误入 MTK。
- **影响文件**：`backend/agent/aee/scan_scope.py`、`backend/agent/scan_runner.py`、
  新增隔离单测 `backend/agent/tests/test_4600_unknown_platform_mtk_partition.py`。
  仅改 `#4600` 第 8 项，不涉及其余 7 项展锐缺陷。

## Alternatives

- **直接 `from backend.core.dedup_platform import ...`**：否决——违反 Agent import 边界
  （ADR-0054：Agent 部署在无控制面的主机上，越界即 `ImportError`）。
- **在真的是两个文件各写一份 `if platform in ("", "UNKNOWN", "MTK")`**：否决——三处判定
  需要同词表且都与控制面 `dedup_platform` 对齐，单点映射便于复核与后续收敛。
- **只在 `scan_runner` 过滤时放行 `UNKNOWN`、不动 `scan_sources`/`stage_spill_inputs`**：否决——
  `#4600-8` 明确指向三处；`scan_sources` 会把空平台误放进展锐分区，`stage_spill_inputs`
  仍会拒绝 spill。修后由三处共用同一分区函数。

## Verification

- **先红证明**：仅新增测试、未改生产代码时运行
  `./scripts/project_python.sh scripts/run_pytest.py backend/agent/tests/test_4600_unknown_platform_mtk_partition.py -q`
  → **8 failed, 11 passed**（`UNKNOWN`/空值被 MTK `_scan_events`、`scan_sources`、`stage_spill_inputs`
  丢弃或泄漏进展锐分区）。
- **修后绿灯**：同命令 → **19 passed**；覆盖 `MTK`/`UNKNOWN`/`""`/`None` 进入 MTK
  `_scan_events`、`scan_sources` 与 `stage_spill_inputs`，`""`/`UNKNOWN` 不进入 UNISOC，
  `UNISOC` 事件不误入 MTK，UNISOC 正常通过。
- `./scripts/project_python.sh scripts/run_pytest.py tests/test_agent_import_boundary.py -q`
  → **9 passed**。
- `./scripts/project_python.sh scripts/run_pytest.py backend/agent/tests/ -q`
  → **4078 passed, 2 skipped, 1 failed**；唯一失败为
  `test_flash_preflight_v102.py::test_dialout_absent_and_no_rule_fails`（本机用户组含
  `dialout` 致环境相关失败，与本次改动无关；required CI 隔离环境为准）。
- `./scripts/project_python.sh scripts/run_gates.py check:quick` → `schema-at-head` WARN
  （未配置 `DATABASE_URL`）、`env-inventory`/`ruff`/`eslint`/`tsc` 通过，**在 `knip` 失败**：
  本机共享 `frontend/node_modules` 缺 `openapi-typescript`（`frontend/package.json` 的
  devDependency 未安装）。依次补跑 knip 之后的后端门禁，`compileall`、`layering`、
  `orphan-models`、`gov-surface`、`ai-work`、`god-files`、`inner-imports`、
  `tool-contract-fixture`、`tool-manifest`、`transitions`、`proto-drift`、`sync-db-ratchet`
  全部通过；`openapi-drift` 因同一缺 `openapi-typescript` 环境原因失败。属本机依赖安装
  缺口，非代码门禁问题。
- pending：PR required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、
  `pr-agent-tests`、`pr-migrate-empty-db`）。

## Revisit

- 若控制面 `backend/core/dedup_platform.py` 平台词表后续增减（例如新增平台分区或改变
  `UNKNOWN` 归属），`dedup_partition_for_platform` 需同步核对；两处目前靠注释和本单测
  对齐，尚无跨包一致性守卫。
- 本次仅修复 Agent 侧扫描分区；`#4600` 其余 7 项展锐 P0/P1/P2 仍按批次门禁保留。
