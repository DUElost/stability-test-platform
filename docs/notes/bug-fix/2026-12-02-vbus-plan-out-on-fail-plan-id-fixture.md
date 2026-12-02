# 修复 `test_vbus_usb_presence_3918` 夹具以适配 `#4325` `PlanOut` 新增子计划树字段

Status: implemented
Class: bug-fix

日期：2026-12-02　基线：`origin/main@dda4f28bc`

## Decision

- 为 `backend/tests/api/test_vbus_usb_presence_3918.py::test_plan_out_carries_is_vbus_flash` 中的 `SimpleNamespace` 补齐 `on_fail_plan_id=None`、`fallback_device_scope=None`、`auto_merge_on_fail=False`。
- 根因：`#4325`（B15-U1）在 `backend/api/routes/plans.py::_plan_out` 中新增读取 `plan.on_fail_plan_id`、`plan.fallback_device_scope` 与 `plan.auto_merge_on_fail` 三个字段；该单测以 `SimpleNamespace` 构造轻量 `plan` 桩且未同步补齐，合入后导致后续全部 PR（`#4336` / `#4340` / `#4343` / `#4344` 及全部在途 Draft）在 `pr-backend-tests-informational` 确定性报 `AttributeError: 'types.SimpleNamespace' object has no attribute 'on_fail_plan_id'`。

## Alternatives

- 曾考虑将 `_plan_out` 里的字段访问改为 `getattr(plan, ...)`，但 `_plan_out` 的类型契约是 ORM 模型 `Plan`，在生产代码中为兼容单测 `SimpleNamespace` 弱化属性访问反而会掩盖真实模型漂移；同步补齐单测夹具字段更准确且不改生产逻辑。

## Verification

- `unset TEST_DATABASE_URL && TESTING=1 JWT_SECRET_KEY=test-secret .venv/bin/python scripts/run_pytest.py backend/tests/api/test_vbus_usb_presence_3918.py -q`：`12 passed in 5.60s`。
- `ruff check backend/tests/api/test_vbus_usb_presence_3918.py`、`check_governance_surface.py --check --base origin/main`、`check-internal-ip-leak.py --check`、`compileall`：全部通过。
- 前端门禁（未改前端文件）与完整 PR required CI + `pr-backend-tests-informational`：pending（交由 PR CI 闭环）。

## Revisit

- 若后续 `Plan` 模型再向 `_plan_out` 新增必读字段，可在测试夹具层考虑直接实例化内存 `Plan(...)` 对象替代手写 `SimpleNamespace`，减少字段同步漂移。
