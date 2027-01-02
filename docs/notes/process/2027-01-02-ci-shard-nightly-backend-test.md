# 并行分片夜间全量 `backend-test` 并暴露 `--durations`

Status: implemented
Class: process

## Decision

复用既有零依赖确定性 LPT 文件级分片器 [scripts/ci/pytest_shard.py](../../../scripts/ci/pytest_shard.py)，将 `.github/workflows/ci.yml` 中夜间全量 `backend-test` monolith 拆为 4 组独立并行子作业 + 同名 fail-closed 聚合门禁（与 PR 侧 `pr-agent-tests` 同构）：

实测动因（2026-12-30 至 2027-01-02 全量 run）：
- `53213562663`（`fe63b6360`）：`backend-test` 总计 **63m00s**（`backend/tests` 43m56s / `agent` 4m20s / `tests/` 12m44s / `go` 0m59s）
- `53052174438`（`d6bac2cc0`）：`backend-test` 总计 **71m18s**（`backend/tests` 51m18s / `agent` 4m32s / `tests/` 13m25s / `go` 1m00s）
- 已占 `timeout-minutes: 90` 预算的 70%–79%，且任一子套件抖动或单用例失败都会拖累整包重跑。

具体拓扑（全部 `if: github.event_name != 'pull_request'`）：
1. `nightly-backend-tests`：`matrix.shard: [0, 1, 2, 3]`（`fail-fast: false`，每片独立 `postgres:16` 容器，`timeout-minutes: 45`），保留 `scripts.ci.pytest_progress` 并接入 `scripts.ci.pytest_shard --num-shards=4` 与 `--durations=25`。
2. `nightly-agent-tests`：独立 runner（`timeout-minutes: 20`），保留步骤级 `DATABASE_URL` 与 `--durations=15`。
3. `nightly-repo-tests`：`matrix.shard: [0, 1]`（`fail-fast: false`，`timeout-minutes: 30`），双 pin 安装 `promtool` 并注入 `PROMTOOL_REQUIRED: "1"`，接入 `scripts.ci.pytest_shard --num-shards=2` 与 `--durations=25`。
4. `nightly-go-tests`：独立 runner（`timeout-minutes: 15`），运行 `go vet ./...` 与 `go test -race -count=1 ./...`。
5. `backend-test`：保留精确 job 名作为 fail-closed 聚合门禁（`if: ${{ !cancelled() && github.event_name != 'pull_request' }}`），逐项校验 4 组上游 `result == 'success'`，兼容 `docker-build.needs` 与 `main-ci-backstop.yml`。

同步更新 6 项结构守卫测试，全部锚定新拓扑而非放宽约束：
- `tests/test_ci_pytest_shard.py`：新增夜间分片与 `backend-test` fail-closed 聚合校验及 3 项反向自证。
- `tests/test_backend_test_timeout_budget_3576.py`：按 4 组并行 worker 校核最小安全超时余量与聚合门禁。
- `tests/test_ci_promtool_scenario_gate.py`：`NIGHTLY_JOB = "nightly-repo-tests"`。
- `tests/test_ci_pytest_progress.py`：`JOBS = ("nightly-backend-tests",)`，将 `${{ matrix.shard }}` / `--num-shards=4` 替换为单分片本地探针以端到端验证 `pytest_progress + pytest_shard + --durations=25` 插件链。
- `tests/test_ci_test_db_guard_wiring.py`：改为校验 `nightly-backend-tests` 的 job 级与 `Run backend tests` 步骤级 env 不得包含 `DATABASE_URL`（防 `#1547` / `#1716`）。
- `tests/test_pr_backend_tests_informational_3572.py`：改为校验 `nightly-backend-tests` 执行全量 `backend/tests/` 且被 `backend-test` 聚合依赖。

不修改 `scripts/ci/backstop-attribution.sh`：`SLOW_JOBS` 默认仍保留 `backend-test`（`WAIT_MAX=120 × 30s = 60m` 已覆盖各子分片最大超时 45m）；矩阵 job 名带 ` (0)`/` (1)` 等后缀保持唯一，失败时只重跑失败分片与聚合 job。

## Alternatives

- 仅将 `backend-test` 的 `timeout-minutes` 从 90 提到 120：不解决单机串行增长与失败整包重跑问题，只会延迟超时与挂死反馈，不采用。
- 在单 runner 内引入 `pytest-xdist`：需新增依赖并重生成 lock 文件，2-vCPU runner 争用仍明显，且无法隔离 Postgres 容器与单独重跑失败分片，不采用。
- 直接改变 `docker-build.needs` 与 `SLOW_JOBS` 命名：扩大影响面且破坏既有归因测试锚点；保留同名 fail-closed `backend-test` 聚合 job 可零破坏切换。

## Verification

- 本地运行（隔离 worktree `.wt/ci-shard-nightly-backend-test`，基于 `origin/main@4885a49d6`）：
  - `yaml.safe_load('.github/workflows/ci.yml')`：通过，共 16 个 jobs（新增 `nightly-backend-tests`、`nightly-agent-tests`、`nightly-repo-tests`、`nightly-go-tests`，保留同名聚合 `backend-test`）。
  - `.venv/bin/python scripts/run_pytest.py --`（15 个 CI 守卫测试文件，涵盖 `test_ci_pytest_shard.py`、`test_backend_test_timeout_budget_3576.py`、`test_ci_promtool_scenario_gate.py`、`test_ci_pytest_progress.py`、`test_ci_test_db_guard_wiring.py`、`test_pr_backend_tests_informational_3572.py`、`test_offline_subset_guard.py`、`test_lock_order_pr_path_contract.py`、`test_static_guard_pr_path_contract.py`、`test_backstop_attribution*.py`、`test_agent_env_selfsufficiency.py`、`test_agent_requirements_python_floor.py`、`test_site_installer_python_floor.py`）：**155 passed in 25.04s**。
  - `ruff check`（改动 6 个测试文件）：`All checks passed!`。
  - `check_governance_surface.py --self-test && --check --base origin/main`：通过（S1–S15、S5x 全绿）。
  - `check_invariant_diff.py --base origin/main`：通过。
  - `check-internal-ip-leak.py --check`：通过（5181 个文件无真实内网主机地址）。
  - `scripts/run_gates.py check:quick`：`env-inventory`（373 个读取名）与 `ruff` 通过；`schema-at-head` 因未设 `DATABASE_URL` 跳过；`eslint` 因隔离 worktree 未安装 `frontend/node_modules` 失败（本 PR 未改前端，由 CI `lint` 校验）。
- PR Required CI：`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`（pending，待 PR 触发）。
- 夜间真实分片墙钟与 `--durations=25` 基线：待下一次 `workflow_dispatch` / `main-ci-backstop` 验证。

## Revisit

- 收集 2–4 周夜间分片墙钟与 `--durations=25` 数据后：若任一 `nightly-backend-tests` 分片常态超过 25 min（说明按文件数的 LPT 出现小文件重 DB 倾斜），再考虑将 `matrix.shard` 扩至 6 或引入耗时权重表，并同步治理 Top 慢用例。
- 下一步（独立 PR）：将 `main-ci-backstop.yml` 的 `verify-and-cleanup` / `notify-*` 收敛逻辑迁入 `ci.yml` 的 `workflow_dispatch`-only 末尾 job，根治 backstop 与 rerun 的口径不一致。
