# 退役 PR 侧信息性全量后端测试并并行分片 `pr-agent-tests`

Status: implemented
Class: process

## Decision

基于近 60 个已合入 PR（`#4670`–`#4780`，2026-12-27 至 2027-01-01，约 11.8 PR/天）的实测 CI 耗时与稳定性数据，对 `.github/workflows/ci.yml` 的 PR 路径做两项定向瘦身与加速（不改变 6 项分支保护 required check 名称，也不减少 PR 侧必跑测试覆盖面）：

1. **退役 `pr-backend-tests-informational`（收口 `#3572` 观察期）**：
   - 实证：`pr-backend-tests-informational` 中位耗时 **39.0 min**（p90 53.1 min / 最长 68.3 min），失败率 **20%（12/60）** 且抽检（`#4773`、`#4765` 及纯前端依赖单 `#4752`）均为已知 flake（`test_r523_backflow_meets_all_acceptance_lines`、`uq_host_ip` 冲突），**93.3%（56/60）** 在 PR 已合入后才结束；同时它让 `workflow_run` 触发的 `pr-update-branch.yml` 延迟 40–68 min 并在 20% 假红时被跳过。
   - 改动：从 `.github/workflows/ci.yml` 移除 `pr-backend-tests-informational`，全量 `backend-test` 统一保留在夜间 `main-ci-backstop` 与手工 `workflow_dispatch`；`tests/test_pr_backend_tests_informational_3572.py` 翻转为退役防回潮守卫；`tests/test_ci_pytest_progress.py` 收口为仅校验 `backend-test`；同步更新 `docs/development/repository-workflow.md`、`docs/governance/out-of-scope.md` 与 [`2026-10-01-backend-test-promotion-eval-3572.md`](./2026-10-01-backend-test-promotion-eval-3572.md)。
2. **并行分片 `pr-agent-tests`（将 required 关键路径从 9.4–11.8 min 压回 ~3 min）**：
   - 实证：原单 runner `pr-agent-tests` 中位 **9.4 min**（p90 11.3 min / 最长 11.8 min），其中 `tests/` 离线子集（3,300 用例，6m20s）与 `backend/agent/tests/`（4,290 用例，4m09s）在同 runner 争抢 2 vCPU，尾部再串行跑 Go `go test -race`（~50s）与 3.10 下限/OpenAPI 校验（~1m），已严重突破 [2026-08-14 注意力预算](./2026-08-14-merge-path-attention-budget.md) 并拖慢 FIFO 串行队列。
   - 改动：
     - 新增零第三方依赖 pytest 插件 `scripts/ci/pytest_shard.py`：按文件粒度做确定性 LPT（大文件优先、POSIX 路径决胜）分片，保证文件内 module/class fixture 局部性、零漏跑、零重复、且完全兼容 `env -i`；
     - 将原 `pr-agent-tests` 拆为 4 组独立并行子作业：`pr-agent-preflight`（3.10 安装器/依赖下限 + clean-env 收集 + 实时 OpenAPI 3.1 校验）、`pr-agent-python-tests`（2 路分片，`env -i` 真跑）、`pr-repo-tests`（3 路分片，保持与 `scripts/run_gates.py` 一致的 `--ignore` 离线子集）、`pr-agent-go-tests`（独立 runner 跑 `go vet` + `go test -race`）；
     - 保留精确同名的 required check 聚合 job `pr-agent-tests`（`if: ${{ !cancelled() && github.event_name == 'pull_request' }}` + `needs` 全部 4 组子作业，显式逐项校验 `result == success`，确保上游失败时 fail-closed 报错而非变为 `skipped` 假绿）；
     - 同步 `tests/test_agent_env_selfsufficiency.py`、`tests/test_agent_requirements_python_floor.py`、`tests/test_site_installer_python_floor.py`，并新增 `tests/test_ci_pytest_shard.py` 锁定分片完备性、matrix↔`--num-shards` 一致性与聚合门禁 fail-closed 契约。

## Alternatives

- **给 `pr-agent-tests` 加 `paths-filter` 按改动路径跳过部分套件**：暂不采用。`tests/` 含文档断链、ADR 索引、env 清单、治理面等跨目录契约测试，纯文档/配置改动也会触发失败；且引入第三方 path-filter Action 会增加供应链与漏跑风险。并行分片后全部 4 组子作业在 ~3 min 内完成，已与 `lint`（2.3m）和 `pr-migrate-empty-db`（2.3m）持平，无需靠路径跳过换取速度。
- **使用 `pytest-xdist` 在单 runner 内多进程加速**：否决。需要新增开发依赖并重生成 `backend/requirements-dev.lock`，且 2-vCPU runner 核数受限，单机并发仍远不如跨 runner 2+3 路分片。
- **修改分支保护 required checks 名单、直接暴露 4 个新 job 名**：否决。需手工改 GitHub 分支保护配置并同步 `AGENTS.md` / S5 / `pr-automerge-queue.sh` / `queue_head_telemetry.py`；保留同名 fail-closed 聚合 job `pr-agent-tests` 零配置切换且向后兼容全部工具。
- **将 `pr-backend-tests-informational` 改为 PR 显式标签触发**：否决。`ci.yml` 的全量 `backend-test` 原本就支持 `workflow_dispatch`（`gh workflow run ci.yml --ref <branch>`），无需在 `ci.yml` 维护一套重复的 65 行副本。

## Verification

- 本地静态门禁与语法/契约自证（macOS 开发机无 Linux cgroup v2，`scripts/run_pytest.py` 按契约 fail-closed；本机运行全部非 pytest 门禁，完整 pytest 与真实并行墙钟由本 PR 的 required CI 在 `ubuntu-latest` 实跑验证）：
  - `./scripts/project_python.sh -m ruff check backend/ tools/ scripts/ tests/`
  - `./scripts/project_python.sh -m compileall -q backend/ tools/ scripts/ tests/`
  - `./scripts/project_python.sh tools/dev/check_governance_surface.py --self-test && --check --base origin/main`
  - `./scripts/project_python.sh tools/dev/check_invariant_diff.py --base origin/main`
  - `./scripts/project_python.sh tools/dev/check-internal-ip-leak.py --check`
  - 纯函数及 YAML 守卫本地校验（`pytest_shard` 划分完备性 + `ci.yml` 结构校验）
- PR Required CI（`ubuntu-latest` 实跑）：`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`（含全部 4 组并行子作业实测墙钟）、`pr-migrate-empty-db`。

## Revisit

- 若 `backend/agent/tests/` 或 `tests/` 离线子集继续增长，导致任一分片中位墙钟再次超过 4 分钟，可将对应 `matrix.shard` 与 `--num-shards` 同步扩容（`tests/test_ci_pytest_shard.py` 会强制守住两者一致）。
- 若未来夜间 `main-ci-backstop` 的确定性 `backend-test` 回归频次显著升高，且全量套件时长/稳定性满足 `docs/governance/out-of-scope.md` 复议条件，再评估是否按子集前移，而非恢复无边界的信息性全量副本。
