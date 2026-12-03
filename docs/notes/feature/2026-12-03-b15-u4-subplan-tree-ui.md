# B15 U4：PlanRun 详情页根级树聚合视图与子计划运维入口

Status: implemented
Class: feature

## Decision

依据 `#4296`（v1.2 §3/§4 U4）与 `ADR-0070`（D3/D6），在 `PlanRunDetailPage` 接入以 `root_plan_run_id` 为聚合根的主/子 PlanRun 树视图与运维入口：

1. 在 `frontend/src/utils/api/types.ts` 与 `frontend/src/utils/api/planRuns.ts` 补齐 `PlanRunTree`、`PlanRunTreeResolve`、`PlanRunDeriveChildInput`、`PlanRunAttachChildInput` 等类型及 `getTree`、`getTreePlanRunIds`、`deriveChild`、`attachChild`、`detachChild` 客户端方法，并在 `tests/test_api_response_shape_contract.py` 登记 6 组响应形状双向对拍。
2. 在 `frontend/src/hooks/plan-run/usePlanRunDetailData.ts` 接入 `treeQ` 轮询/Socket 失效与 `deriveChildMut` / `attachChildMut` / `detachChildMut` 变更同步。
3. 新增 `frontend/src/components/plan-run/PlanRunTreePanel.tsx` 并在 `PlanRunDetailPage.tsx` 渲染：展示树节点层级、`chain_role` 角色标签、执行状态、`scan_status`/`merge_status`、`root_errors` 根级汇总报错，以及「派生子计划」「挂载子计划」「解绑」操作入口；`SUCCESS`/`FAILED` 仅作执行状态标注，不隐藏或禁用日志查看与扫描入口；非 `manual_attach`、非终态或含子节点的节点禁用解绑按钮并给出明确原因。

## Alternatives

- 将根树视图放入侧栏 `PlanChainSidebar` 或仅放在「日志与交付」子页签：侧栏宽度受限且只展示线性 `next_plan_id` 链，子页签需要额外切换才能发现子计划派生与根级报错；在主视图 `DeviceOverview` 下方直接呈现 `PlanRunTreePanel` 更直观，且不改动 `queryKeys.ts` 等 scope 外文件。

## Verification

- `.venv/bin/python scripts/run_pytest.py tests/test_api_response_shape_contract.py -q`
- `cd frontend && npm run lint && npm run type-check && npm run knip && npm run test`
- `.venv/bin/python scripts/run_gates.py check:quick`

## Revisit

- 后续 `#4299` 交付 `/issue-tracker` 按根树自动展开与 Jira 表单生成时，直接复用本次已暴露的 `api.planRuns.getTreePlanRunIds` 与 `PlanRunTreeResolve` 类型。
