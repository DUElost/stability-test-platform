# V2 准入测试 `_seed_precheck_run` Host IP 哈希碰撞 Flake

Status: implemented
Class: bug-fix

## Decision

将 `backend/tests/test_admission_v2.py` 中 `_seed_precheck_run` 的 Host IP 分配从
`abs(hash(host_id)) % 200 + 1`（及覆盖主机的硬编码 `.222`）改为模块级单调递增分配器
`_next_precheck_host_ip()`，在 RFC 5737 TEST-NET-2（`198.51.100.1`–`198.51.100.250`）
内顺序发放唯一地址。

背景：PR #4674 的 `pr-backend-tests-informational` 运行中，
`test_admit_plan_run_v2_retired_host_and_drift_fail_fast_and_wall_budget_requeues` 在单测内
连续调用 3 次 `_seed_precheck_run`（`host-ret`、`host-d1`、`host-slow`），因 Python 3 随机
`PYTHONHASHSEED` 在 200 个桶内发生生日碰撞（约 1.5% 概率；当次撞在 `198.51.100.109`），
触发 PostgreSQL `uq_host_ip` 唯一约束错误。同文件另有一处连续两次调用的用例亦受同类约 0.5%
碰撞风险影响。`db_session` 在每个测试前执行 `TRUNCATE ... CASCADE`，单测内顺序递增即可保证
零碰撞且与 `PYTHONHASHSEED` 无关。

影响面：仅 `backend/tests/test_admission_v2.py`。

## Alternatives

- 改用确定性哈希（如 `hashlib.sha256(host_id)` 模 200）：虽消除跨进程随机性，但不同
  `host_id` 仍可能在固定小桶上碰撞，新增用例时仍暗藏撞车风险。
- 在每个调用点手写显式 `ip=` 参数：需同步改 13 处调用点且新增调用时易复制粘贴出重复 IP。
- 不修用例、只靠重跑 informational job：约 1.5%–2% 的整套件随机红会持续污染 PR 侧 flake 率采集。

## Verification

- 多组 `PYTHONHASHSEED`（`0` / `1` / `23` / `42` / `99999`）下通过 `.venv/bin/python`（Python 3.11.18）导入 `backend.tests.test_admission_v2` 并连续调用 `_next_precheck_host_ip()` 250 次：均得到 250 个不重复的 `198.51.100.1`–`198.51.100.250` 地址且第 251 次回绕至 `198.51.100.1`。
- 本地静态门禁：`./scripts/project_python.sh scripts/run_gates.py check:quick` 中 `env-inventory`、`ruff`、`eslint`、`tsc`、`compileall`、`layering`、`orphan-models`、`gov-surface`、`ai-work`、`god-files`、`inner-imports`、`tool-contract-fixture`、`tool-manifest`、`transitions`、`proto-drift`、`sync-db-ratchet` 及 `pollution`、`ip-leak` 均通过；`schema-at-head` 因未配置本地 `DATABASE_URL` 跳过；`knip` 与 `openapi-drift --require-ts` 因本机缺少 `openapi-typescript` 失败（与 `origin/main` 现状一致）。
- `scripts/run_pytest.py backend/tests/test_admission_v2.py`：本机为 macOS 无 Linux cgroup v2 与 Docker，按规范未裸跑 pytest，标记为 pending；PG 实测交由 PR CI（required checks + `pr-backend-tests-informational`）验证。

## Revisit

若其它测试文件中的 `hash(host_id)` IP 辅助函数（如 `backend/tests/services/test_b1*.py`，当前为
40,000 桶低概率）在 CI 观测到 `uq_host_ip` 碰撞，按同样顺序分配器收口；本次不顺手扩大改动面。
