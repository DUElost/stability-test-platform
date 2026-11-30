# 修复 #4156 Main CI backstop：acceptance72 饼图断言与 seed 面棘轮

Status: implemented
Class: bug-fix

载体 issue：[#4156](https://github.com/DUElost/stability-test-platform/issues/4156)

## Decision

1. **`__acceptance72.test.tsx`**：`#4149` 后遗留面板 legend 把 subtype / 次数 /
   百分比拆成三列，整页 `textContent` 拼成 `NE375%`，原 `/NE\s*75\s*%/` 确定性失败。
   改为按 `preexisting-pie-chart-legend` 分字段断言（与 `AnomalyDashboard.test`
   同口径），仍钉真实 PlanRun 103 payload 的 NE 75% / ANR 25%。
2. **`seed_default_params_face_3289.json`**：`#4182` U2 种子 `log_prepare@1.1.0`
   非空 `default_params` 后棘轮面多出 5 键；按 `#3289` 要求显式登记进 `seed_face`。
3. **`test_dispatch_wifi_branch…`**：已由 [#4251](https://github.com/DUElost/stability-test-platform/pull/4251)
   合入，本单不再改。

## Alternatives

- **回退 AnomalyDashboard 到「类型+百分比」同串文案**：否决——破坏 `#4149` 布局。
- **忽略 seed 棘轮、只修前端**：否决——夜间 `backend-test` 仍会红，#4156 关不掉。

## Verification

- `npx vitest run src/components/plan-run/__acceptance72.test.tsx`
- `scripts/run_pytest.py tests/test_seed_default_params_face_3289.py -q`
- 合入后由 main-ci-backstop 下次全量绿自动关 #4156

## Revisit

- 若 legend DOM 再改结构，acceptance72 与 `AnomalyDashboard.test` 的 legend
  分字段断言需同步。
- U3 若再改 `log_prepare` seed 键集，继续按 `#3289` 更新本 fixture。
