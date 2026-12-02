# #4294 将参数文档离线守卫迁入根 `tests/` 以进入 PR required 离线子集

Status: implemented
Class: testing

日期：2026-12-02　基线：`origin/main@fad25e51b`

## Decision

- 将 `backend/tests/services/test_param_docs_content.py` 与 `backend/tests/services/test_param_docs_registry.py` 迁入仓库根 `tests/`（`tests/test_param_docs_content.py`、`tests/test_param_docs_registry.py`）。
- 背景：2026-11-30 `#4273`（`monkey_check@2.0.5`）与 2026-12-01 `#4300`（`flash_firmware@1.4.8`）连续两天出现脚本新增/重构参数而漏更新 `backend/schemas/param_docs/*.json` 或读取扫描器。两份测试本身纯离线、无 DB/容器依赖、全量耗时约 0.5 秒，原置于 `backend/tests/services/` 时仅由非 required 的 `pr-backend-tests-informational` 与夜间 `main` 全量 CI 执行，导致回归在合入后拖红大面积无关 PR。
- 迁移后两份测试直接落入现有 `pr-agent-tests`（`Run repo-level tests` 并行步）与本地 `repo-tests` 离线子集，**不新增任何 CI workflow 或 required check**（遵守 ADR-0060 D2 第 6 条与 ADR-0059 D5）。
- 适配细节：
  - `tests/test_param_docs_content.py` 的 `REPO_ROOT` 由 `parents[3]` 调整为 `parents[1]`；
  - 因 `backend.services.parameter_redaction` 经 `backend.core` 导入期解析 `DATABASE_URL` 而根 `tests/` 无 `conftest.py` 注入，沿用同目录既有约定（`test_leader_election.py`、`test_build_info_version_source.py`）通过 `os.environ.setdefault("DATABASE_URL", "sqlite:///./test-param-docs-content.db")` 保证 `env -i` 离线自足；测试全程纯内存/只读文件，不访问任何数据库。
- 同步更新 `docs/development/script-versioning.md` 中的测试路径与口径说明。

## Alternatives

- 方案 B（保留在 `backend/tests/services/` 并在 `.github/workflows/ci.yml` 与 `scripts/run_gates.py` 单独追加调用）：需要跨过 `backend/tests/conftest.py` 的测试库/PG 守卫并维护额外命令同步点，耦合度明显高于直接迁入根 `tests/`。

## Verification

- `env -i PATH="$PATH" PYTHONPATH=. .venv/bin/python scripts/run_pytest.py tests/test_param_docs_content.py tests/test_param_docs_registry.py tests/test_offline_subset_guard.py -q`：`139 passed, 1 skipped in 0.49s`（纯离线无环境变量验证）。
- `env -i PATH="$PATH" PYTHONPATH=. .venv/bin/python scripts/run_pytest.py tests/test_param_docs_registry.py -q`：`5 passed in 0.03s`。
- `TMPDIR=<scratch> .venv/bin/python scripts/run_pytest.py tests/test_param_docs_content.py tests/test_param_docs_registry.py tests/test_offline_subset_guard.py tests/test_source_scan_anchor_ratchet.py tests/test_cross_package_import_symbols.py tests/test_agent_import_boundary.py tests/test_production_env_source.py tests/test_ci_*.py -q`：`213 passed, 1 skipped in 22.54s`。
- `scripts/run_gates.py` 非前端门禁项（`schema-at-head`、`env-inventory`、`ruff`、`compileall`、`layering`、`orphan-models`、`gov-surface`、`ai-work`、`god-files`、`inner-imports`、`tool-contract-fixture`、`tool-manifest`、`transitions`、`ip-leak`）：14/14 全部通过。
- 前端门禁（`eslint` / `tsc` / `knip`，未改动前端文件且 worktree 未装 `node_modules`）与全量 required CI（含 `pr-agent-tests` 完整 `repo-level tests`）：pending（交由 PR required CI 闭环）。

## Revisit

- 若后续 `backend/tests/` 中出现其他纯静态/零 DB 依赖的契约守卫反复在信息性 CI 中漏网并拖红多 PR，可沿用同一判据（纯离线、秒级、无 testcontainer 依赖）逐项评估迁入根 `tests/`。
