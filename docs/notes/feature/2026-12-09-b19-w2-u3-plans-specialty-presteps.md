# B19 W2-U3：测试方案页 8 专项一级切换、通用/项目分层、Init 标准前置默认收起与无状态草稿前置补齐

Status: implemented
Class: feature

## Decision

承接批次载体 [#4432](https://github.com/DUElost/stability-test-platform/issues/4432)（ADR-0058 Track B · Wave 2 实施单元 `W2-U3`，**高危单元，需合入前独立复核**，对齐总纲 `docs/design/2026-12-07-domain-and-frontend-ia-redesign.md` §3.4 / §4.1 / §5.3 与 `ADR-0072`）：

1. **`PlanListPage` 8 专项一级切换、专项契约摘要与通用/项目分层（`frontend/src/pages/orchestration/PlanListPage.tsx`）**：
   - 顶部以 `StateTabs`（`data-testid="plan-specialty-tabs"`）承载「全部 + 8 专项」一级切换，数据源为服务端 `GET /api/v1/specialties`（按 `sort_order` 升序），双向同步 `?specialty=` URL Query，保留多页全量加载透传（#3195）；从 `mtbf` 切往其他专项时自动清除 `?tab=suites`。
   - 选中专项且返回 `contract` 时渲染只读契约摘要卡 `SpecialtyContractSummaryCard`（`data-testid="plan-specialty-summary"`）：呈现离线预期/默认异常离线阈值（`offline_expected` / `default_abnormal_offline_seconds`）、标准前置清单及推荐最低版本，并在 `default_template` 非空时提供「基于默认模板新建」直达按钮（透传当前 `?project=` 筛选上下文）。
   - 保留 `W2-U1` 的 MTBF 次级分段切换（「测试方案 / 用例套件」内嵌 `<TestSuitesPage embedded />`）。
   - 方案列表显式按 **通用方案（`project_key == null`，`data-testid="plan-layer-generic"`）** 与 **项目专属方案（`project_key != null`，`data-testid="plan-layer-project"` 按项目分组）** 分层呈现，并辅以范围筛选（全部 / 仅通用 / 仅项目专属）；每行依据 `plan.contract_warnings` 渲染非阻断「前置待补齐 (N)」软提示徽章。

2. **`PlanEditPage` / `PlanCanvas` / `usePlanEditForm`：Init 视觉分层、软契约提示与无状态草稿前置补齐（严守 ADR-0020 显式 `PlanStep` 落库与零隐式后端注入）**：
   - `frontend/src/pages/orchestration/planEditUtils.ts`（保持 `EMPTY_LIFECYCLE` 零改动，守住 `#3109` 守卫）：新增 `standardPrestepScriptNames`、`rebuildLifecycleFromStepInputs`（与 `rebuildLifecycleFromPlan` 字段缺省与 `params`/原子组保留语义一致）及 `evaluateDraftContractWarnings`（镜像 `backend/services/plan_contract.py` 的客户端实时软提示计算）。
   - `frontend/src/components/pipeline/PlanCanvas.tsx`：
     - 当选中专项声明 `requires_standard_presteps === true` 且包含标准前置清单时，将 `Init` 阶段在视觉上拆为 **「标准前置步骤（默认收起）」**（`data-testid="standard-presteps-section"`，折叠态展示精简 `script@version` 摘要，选中其中任意步骤时自动展开）与 **「专项核心步骤」**（`data-testid="core-init-steps-section"`）。两组内的 `StepRow` 均绑定真实的 `lifecycle.lifecycle.init` 原始索引（`origIndex`），确保编号、上移、下移、复制与删除完全作用于真实步骤序；`flash` / `ops` 或未声明 `requires_standard_presteps` 时保持原有平铺渲染。
     - 展示非阻断软契约提示盒（`data-testid="plan-contract-warnings"`）与「一键补齐标准前置（草稿）」入口（`data-testid="sync-standard-presteps-btn"`），以及同步后的草稿变更摘要条（`data-testid="prestep-sync-changes-banner"`，逐项列出新增/升级/重排/启用及「零数据库写入，请核对后保存」提示）。
   - `frontend/src/pages/orchestration/usePlanEditForm.ts`：
     - 接入 `POST /api/v1/plans/sync-standard-presteps-draft`（`api.plans.syncStandardPrestepsDraft`），**严格零 DB 写入**：仅在 `res.changed` 时通过 `rebuildLifecycleFromStepInputs` 更新本地 `lifecycle` 草稿（自然触发 `isDirty = true` 与 `draftParameterProjection`），用户核对差异后经既有 `PUT /api/v1/plans/{id}` 或 `POST /api/v1/plans` 显式落库全部步骤；不触碰任何既有执行安全硬门禁（ADR-0030/0061/0068）。
     - 支持 `/orchestration/plans/new?specialty=&project=` URL 预填，以及 `?template=&project=` 保留当前项目归属上下文。
   - `frontend/src/pages/orchestration/usePlanEditHeaderSlot.tsx`：面包屑术语对齐 `ENTITY_LABELS.plan`（「测试方案」）。

## Alternatives

- **方案 B（保存时由后端静默注入标准前置步骤）**：违反 ADR-0020 显式 `PlanStep` 真源原则，且会令用户在编辑器内无法预见实际落库的步骤、版本与参数。ADR-0072 D3.3 已明令禁止，故不采纳。
- **方案 C（在 `PlanCanvas` 内重排物理数组，把标准前置强行前置并脱离 `origIndex`）**：会导致 `log_prepare` 与 `clean_env` / `monkey_setup` / `gpu_setup` 的真实执行顺序被界面掩盖，上移/下移错位。采纳「视觉分组 + 真实 `origIndex`」方案，既降噪又保真。

## Verification

- **前端类型、Lint、死代码与单元测试（隔离 worktree）**：
  - `npm run type-check`（`tsc --noEmit && tsc --noEmit -p tsconfig.node.json`）：通过；
  - `npx eslint src --max-warnings 0`：0 errors / 0 warnings；
  - `npx knip --include files --dependencies`：无未引用文件或依赖；
  - `npx vitest run --maxWorkers=4`：168 个测试文件、1556 项用例全绿（含更新/新增 `PlanListPage.test.tsx` 14 项、`PlanCanvas.test.tsx` 43 项、`usePlanEditForm.test.ts` 11 项、`PlanEditPage.test.tsx` 21 项）。
- **静态契约守卫与全量本地门禁**：
  - `.venv/bin/python scripts/run_pytest.py tests/test_frontend_filter_workbench_guard.py tests/test_frontend_product_layout.py tests/test_frontend_bulk_selection_guard_2614.py tests/test_frontend_device_table_virtual_guard_83.py tests/test_frontend_sticky_header_opacity.py tests/test_plan_editor_empty_lifecycle_3109.py`：30 passed；
  - `.venv/bin/python tools/dev/check-internal-ip-leak.py --check`、`check_invariant_diff.py --base origin/main`、`check_governance_surface.py --check --base origin/main`：全绿（S1–S15 / S5x）；
  - `.venv/bin/python scripts/run_gates.py check:quick`：16/16 gates PASS。
- **隔离预览栈 `stp-ui-review` 实机 Playwright 验收（UI 治理契约 §6.2）**：
  - 启动 `.venv/bin/python tools/dev/ui_review_env.py up --sha 746d63a604c8f268c400507ec670e032b37ed3b5`；
  - 定向 W2-U3 Playwright 实机探针 39/39 项通过（`failures: []`、`pageErrors: []`、`http5xx: []`）：
    - `GET /api/v1/specialties` 返回 8 专项及只读 `contract`；`/orchestration/plans` 9 个页签（「全部专项」+ 8 专项）在 `1280×800` 下全高无压扁裁切、页头「测试方案」不截断、`docOverflow === 0`；
    - 通用方案（`plan-layer-generic`）与项目专属方案（`plan-layer-project`）双层分离展示、范围切换互斥生效、列表行软警告徽章「前置待补齐 (4)」可见；
    - 切至 `monkey` / `aging-ddr` 同步 URL Query 与专项契约摘要卡（`1800s` / `允许预期离线` / 4 项标准前置 / `基于默认模板新建`）；切至 `mtbf` → 用例套件内嵌挂载 → 切往 `aging-ddr` 自动清除 `tab=suites`；
    - `/orchestration/plans/<id>` 页头面包屑显示「测试方案」，非阻断软契约提示盒列出缺失与旧版本 `log_prepare@1.1.0`，`Init` 阶段「标准前置步骤」默认收起（`aria-expanded="false"`）而「专项核心步骤」直接可见；
    - 点击「一键补齐标准前置（草稿）」实调 `POST /api/v1/plans/sync-standard-presteps-draft` 返回 HTTP 200、期间零 `PUT` 写库、顶栏切换「未保存」并渲染「新增 + 升级 (`1.1.0 → 1.2.0`)」变更摘要、展开标准前置可见全部 4 步；未保存刷新页面确认零落库（仍为原 1 步 `log_prepare@1.1.0`）；带软警告直接修改描述并保存 `PUT` 返回 HTTP 200（证明软提示不阻断保存）；
    - `/orchestration/plans/new?specialty=aging-ddr&project=<key>` URL 预填正确、`docOverflow === 0`；
    - 通过 `read_file` 人工审阅 5 张亮/暗双主题截图（初轮截图捕获 `PageContainer` `flex-col` 下 `StateTabs` 纵向压扁及 `1280×800` 标题截断，补 `shrink-0` 并精简副标题后重建复验闭合）；
  - 仓库内置 `node tools/dev/ux_invariant_crawler.mjs --out-dir /tmp/ux-probe-w2-u3 --slow-ms 300`：`routesChecked: 14`、`errors: 0`；
  - 验收完成后已执行 `.venv/bin/python tools/dev/ui_review_env.py down` 清理全部预览容器。
- **第 1 轮独立复核返修验证（PR #4439 R1 B1/B2）**：
  - `usePlanEditForm.ts` 为无状态草稿补齐引入单调请求序列（`prestepSyncReqSeqRef`）、变更代次（`prestepMutationEpochRef`）及草稿快照引用校验（`prestepDraftSnapshotRef` + `setLifecycleRaw` 函数式基准比对），步骤增删改、参数编辑、专项切换、模板导入、远端重载、保存或路由切换均立即失效在途补齐结果并解除 `syncingPresteps` 阻塞；`PlanEditPage.test.tsx` 改为 `await screen.findByText('未保存')` 等待顶栏 effect 刷新；
  - 复跑 `type-check` / `eslint --max-warnings 0` / `knip` 全绿；标准 4 文件 Vitest 组合（含新增 2 项 B1 延迟 Promise 回归）连续 3 轮均 **91/91 passed**；Python UI + `#3109` 守卫 **30 passed**；`check-internal-ip-leak.py`、`check_invariant_diff.py`、`check_governance_surface.py` 与 `check:quick` **16/16 PASS**。

## Revisit

- `W2-U4` 落地 `PlanExecutePage` 时，可直接对接 `PlanListPage` / `PlanEditPage` 已有 `/execution/plan-execute?plan=<id>` 入口并补齐 `?project=&specialty=&devices=` 联动与 ADR-0067 v1.1 预设预览。
- 后续若新增第 9 个专项或调整标准前置版本下限，前端零硬编码：直接由 `GET /api/v1/specialties` 返回的 `contract` 与 `POST /api/v1/plans/sync-standard-presteps-draft` 驱动。
