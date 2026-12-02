# 修复 `test_disarm_u8_3752` 在浮点抖动下的 1-ULP 舍入 Flake

Status: implemented
Class: bug-fix

日期：2026-12-02　基线：`origin/main@f699ba6a7`

## Decision

- `backend/agent/tests/test_disarm_u8_3752.py::test_coordinator_60s_configuration_still_delivers_every_30s` 的断言 `assert all(b-a <= 30 ...)` 放宽 1e-9 浮点容差（`<= 30 + 1e-9`），并输出实际 `deltas` 便于诊断。
- 根因：`#4279` 为 `HostRunCoordinator._loop()` 引入随机浮点 `jittered_interval(interval, max_seconds=30)` 后，当 `jittered_interval` 被上界钳位到 `30.0` 且前序 `started` 为非整数浮点时，测试假时钟计算 `(a + 10.0) + ((a + 30.0) - (a + 10.0))` 在 IEEE-754 float64 下约 3.3% 概率（10,000 次实测命中 332 次）产生 1 ULP 向上舍入（`b - a = 30.000000000000007 > 30`），随机击红 required check `pr-agent-tests` 并阻塞 FIFO 队首（实证：PR `#4311` / 告警 `#4317`）。

## Alternatives

- 曾考虑在测试中 monkeypatch `jittered_interval` 为确定性常量 `30.0`，但会丧失对生产抖动路径与 `max_seconds=30` 钳位逻辑的真实覆盖；保持真实 `jittered_interval` 调用、仅在浮点减法断言上引入 `1e-9` 容差既保住 30s 业务上界守卫，又消除 1-ULP 舍入误报。

## Verification

- `env -i PATH="$PATH" PYTHONPATH=. .venv/bin/python scripts/run_pytest.py backend/agent/tests/test_disarm_u8_3752.py -q`：`107 passed in 0.35s`。
- 连续 500 次复跑 `test_coordinator_60s_configuration_still_delivers_every_30s`：`500/500 passed`（修复前 3.3% 失败率下连续 500 次全过概率约 `5e-8`）。
- `ruff check backend/agent/tests/test_disarm_u8_3752.py`、`check_governance_surface.py --check --base origin/main`、`check-internal-ip-leak.py --check`、`compileall`：全部通过。
- 前端门禁（未改动前端文件）与完整 PR required CI：pending（交由 PR CI 闭环）。

## Revisit

- 无；若后续 `DISARM_COORDINATOR_MAX_SECONDS` 或 `jittered_interval` 契约变化，按新上界同步该测试。
