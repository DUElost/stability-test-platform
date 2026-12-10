# B19 W2-U4：发起测试页 URL 上下文透传（`?project=&specialty=&plan=&devices=`）与 ADR-0067 v1.1 预设预览

Status: implemented
Class: feature

## Decision

承接批次载体 [#4432](https://github.com/DUElost/stability-test-platform/issues/4432)（ADR-0058 Track B · Wave 2 实施单元 `W2-U4`，**高危单元，需合入前独立复核**，对齐总纲 `docs/design/2026-12-07-domain-and-frontend-ia-redesign.md` §3.1 / §5.3 与 `ADR-0067` v1.1）：

1. **消费全站统一跨页 URL 上下文（`?project=&specialty=&plan=&devices=`）**：
   - `frontend/src/pages/execution/PlanExecutePage.tsx`：
     - 显式解析 `project`、`specialty`、`plan`、`devices` 四类 URL 查询键；当 URL 显式带入 `?project=`、`?specialty=` 或 `?devices=`（且未指定 `?plan=`）时，不回填 `sessionStorage` 中的陈旧草稿 Plan 与阶段，避免跨页跳转被旧会话污染；
     - 保持 `PlanSelectPhase`（专项 + 项目筛选，选中具体项目时同时展示该项目专属方案与通用方案且专属方案置前）与 `DeviceFilterBar`（按项目 / 未归属项目过滤选机池，双向同步 `?project=` 与可清除筛选芯片）跨步骤共享项目上下文；
     - 完整承接设备页批量发起入口（`W2-U2`：`/execution/plan-execute?devices=1,2&project=P525` 无 `?plan=`）：预选设备集合后在选方案步骤展示「已预选 N 台设备」上下文横幅，选定方案进入选机/发起时无缝携带。
   - `frontend/src/components/execution/plan-execute/planExecuteFilters.ts`、`planExecutePlanOptions.ts`、`PlanSelectPhase.tsx`、`DeviceFilterBar.tsx`、`types.ts`、`frontend/src/utils/planExecuteReadiness.ts`：
     - 补齐 `ReadinessDevice.project_key` / `attribution_source` 与 `project` 筛选芯片解析/回写；
     - `PlanSelectPhase` 增加专项与项目 `SearchableSelect`、上下文提示条及列表项专项/通用/软提示徽章。

2. **增强 ADR-0067 v1.1 `project_preset` 全链路可视性与 `device_derived` / `skipped_*` 说明**：
   - 新增纯函数 `summarizeSelectionProjectAttribution`（镜像 ADR-0067 v1.1 含 `#2649` 冲突设备剔除逻辑），仅用于预览前的客户端实时预检提示（权威判定仍严格以服务端 `POST /api/v1/plans/{id}/run/preview` 为准）：
     - 在选机右栏 `SelectedDevicesRail`（`data-testid="selection-project-attribution"`）实时呈现「通用方案单项目推导就绪 / 匹配绑定项目 / 跨项目或未归属混选回退 / 全序列号冲突」；
     - 在 `DispatchCockpit` 预览前展示 `dispatch-prepreview-attribution` 说明，预览返回后隐藏预检卡并仅以服务端 `preview.project_log_profile` 权威展示；同步在「参数与检查单」展示方案专项、通用/项目归属及非阻断标准前置软提示数。
   - `frontend/src/components/parameters/ProjectLogProfileBanner.tsx`：
     - 命中 `applied`（含 `resolution_source="device_derived"` 与 `"plan_bound"`）时增补只读白名单 `effective_profile` 键值芯片（`data-testid="project-log-profile-effective-kv"`），直观核对生效日志参数；
     - 纯未映射设备回退时明确标注「无可用项目预设」，完整保留既有 `skipped_device_mismatch` / `skipped_empty_profile` / `skipped_project_inactive` / `skipped_unbound_plan` 及 `#2649` 剔除提示。

3. **严格守住全部执行安全硬不变量**：
   - 未改动 `stp-l1-v3:` 确认指纹生成、代次守卫（`previewGenerationRef`）与 `409 PLAN_CONFIRMATION_CHANGED` 处理；
   - 未改动 ADR-0063 `vbus` 关机刷机候选标记（`markVbusSelectable`）、ADR-0066 网络供给约束（`analyzePlanNetworkRequirements` / `api.resourcePools.available`）与 ADR-0061 归还欠账预览告警。

## Alternatives

- **方案 B（仅在 Step 3 点击「生成执行预览」后才告知用户设备归属是否满足项目预设）**：用户在 Step 2 选机阶段无法感知跨项目混选或未映射设备会导致回退，必须来回退步重选。在选机右栏和预览前增加轻量客户端预检、预览后交由服务端权威裁决体验更佳。
- **方案 C（在 `PlanSelectPhase` 选中 `?project=P525` 时只显示 `plan.project_key === 'P525'` 的方案）**：会隐藏通用方案（`project_key == null`），与 ADR-0067 v1.1「通用方案 + 单项目设备自动推导预设」的核心设计背道而驰，故采纳「项目专属置前 + 通用方案同显」。

## Verification

- **前端类型、Lint、死代码与单元测试（隔离 worktree）**：
  - `npm run type-check`（`tsc --noEmit && tsc --noEmit -p tsconfig.node.json`）：通过；
  - `npx eslint src --max-warnings 0`：0 errors / 0 warnings；
  - `npx knip --include files --dependencies`：无未引用文件或依赖；
  - `npx vitest run --maxWorkers=4`：168 个测试文件、1553 项用例全绿（含更新/新增 `planExecuteFilters.test.ts` 4 项、`planExecutePlanOptions.test.ts` 7 项、`DispatchCockpit.test.tsx` 7 项、`ParameterProjectionList.test.tsx` 6 项、`PlanExecutePage.test.tsx` 77 项）。
- **静态契约守卫与全量本地门禁**：
  - `.venv/bin/python scripts/run_pytest.py tests/test_frontend_filter_workbench_guard.py tests/test_frontend_product_layout.py tests/test_frontend_bulk_selection_guard_2614.py tests/test_frontend_device_table_virtual_guard_83.py tests/test_frontend_sticky_header_opacity.py`：28 passed；
  - `.venv/bin/python tools/dev/check-internal-ip-leak.py --check`、`check_invariant_diff.py --base origin/main`、`check_governance_surface.py --check --base origin/main`：全绿（S1–S15 / S5x）；
  - `.venv/bin/python scripts/run_gates.py check:quick`：16/16 gates PASS。
- **隔离预览栈 `stp-ui-review` 实机 Playwright 验收（UI 治理契约 §6.2）**：
  - 启动 `.venv/bin/python tools/dev/ui_review_env.py up --sha 8e8c3ef63902d8402f0190768d199c6deb61aa1b`；
  - 定向 W2-U4 实机 Playwright 探针 28/28 项通过（`failures: []`、`pageErrors: []`、`http5xx: []`、`1280×800` 与 `1440×900` 均 `docOverflow === 0`）：
    - `/execution/plan-execute?project=UI-REVIEW-LONG-PROJECT-2026&specialty=monkey` 正确渲染上下文条、保留目标项目专属与通用 Monkey 方案并排除他项目专属方案；进入选机后自动按项目过滤至目标 2 台设备并显示可清除芯片 `项目:UI-REVIEW-LONG-PROJECT-2026`，全选就绪后右栏呈现 `device_derived_ready`；
    - `/execution/plan-execute?devices=2,32&project=UI-REVIEW-LONG-PROJECT-2026`（模拟设备页无 `?plan=` 批量发起）正确在选方案步展示「已预选 2 台设备」，进入发起步预览前呈现 `dispatch-prepreview-attribution`，点击「生成执行预览」实调 `POST /api/v1/plans/{id}/run/preview` 返回 HTTP 200、`stp-l1-v3:` 指纹与服务端 `status="applied", resolution_source="device_derived"`，界面隐藏预检卡并展示 `来源：设备推导` 及 `mobilelog_size_mb=2048` / `aee_mode=3` 键值芯片；
    - `/execution/plan-execute?plan=<id>&devices=2,4`（跨项目混选 `UI-REVIEW-LONG-PROJECT-2026` + `W2U4-PROJ-B`）右栏呈现 `mismatch_fallback`，点击预览后服务端返回 `skipped_device_mismatch`，界面横幅如实列出两个项目键与安全回退说明；
    - 通过 `read_file` 人工审阅 5 张亮/暗双主题截图，布局、对比度与对齐均正常；
  - 仓库内置 `node tools/dev/ux_invariant_crawler.mjs --out-dir /tmp/ux-probe-w2-u4 --slow-ms 300`：`routesChecked: 14`、`errors: 0`；
  - 验收完成后已执行 `.venv/bin/python tools/dev/ui_review_env.py down` 清理全部预览容器。
- **第 1 轮独立复核返修验证（PR #4440 R1 R1/R2 + N2/N3）**：
  - `PlanExecutePage.tsx` + `PlanSelectPhase.tsx` 增加 `pendingVbusPrefillIds`，无 `?plan=` 的 `?devices=` 入口暂留合法关机 VBUS 候选并在选中 `is_vbus_flash=true` 方案后自动承接；选中普通方案进入选机时清空暂存并提示不可用，严守不放宽普通方案离线准入；
  - `planExecuteFilters.ts` + `PlanExecutePage.tsx` 将「仅通用方案」（`__generic__`）双向同步至 `?project=__generic__` 且从设备项目筛选解析/芯片构造中严格隔离，刷新往返与选机池均不再丢失或误过滤；同步修正 `PlanExecutePage.test.tsx` 草稿键名（N2）与预检提示措辞（N3）；
  - 复跑 `type-check` / `eslint --max-warnings 0` / `knip` 全绿；定向 5 套 Vitest（含新增 R1 三路对照与 R2 往返/隔离回归）**104/104 passed**；Python UI 静态守卫 **28 passed**；`check-internal-ip-leak.py`、`check_invariant_diff.py`、`check_governance_surface.py` 与 `check:quick` **16/16 PASS**。

## Revisit

- `W3-U2`（`ProjectDetailPage` `Build × 专项` 覆盖矩阵）空格点击跳 `/execution/plan-execute?project=<key>&specialty=<spec>` 时，将直接命中本次落地的上下文透传闭环，无需二次改造 `PlanExecutePage`。
