# B16 W1-U4：新首见 IssueOccurrence 可空上下文传递、项目 Build × 专项覆盖矩阵与单设备近期历史只读接口

Status: implemented
Class: feature

## Decision

承接批次载体 [#4388](https://github.com/DUElost/stability-test-platform/issues/4388)（Track B Wave 1 最终单元 `W1-U4`，紧随已合入的 `W1-U1` `#4389`、`W1-U2` `#4399`、`W1-U3` `#4423`），在不修改任何数据库表结构、不改写或回填任何历史事实行的前提下，落地三项后端数据面与只读接口底座并同步前端 API 契约：

1. **新首见 `IssueOccurrence` 可空 4 列上下文传递（严守 ADR-0056 D1/D6、ADR-0062 I1、ADR-0045、ADR-0072 D2.2）**：
   - 在 `backend/services/plan_run_offline_policy.py` 抽离并共享 `extract_frozen_specialty_key`，统一「显式冻结 `plan_snapshot["plan"]["specialty_key"] = None` 不得回退活表 `Plan.specialty_id`、仅历史缺键快照允许回退」单一口径；
   - 在 `backend/services/report_service.py` 导出纯函数 `classify_single_event_risk_level`（基于 `_RISK_RATING_RULES` 阈值 `<= 1` 规则并覆盖 AEE 缩略名 `ke` / `hw reboot`，使用词边界匹配防短词误命中；无匹配规则返回 `None` 而非降级默认 `B`，符合 ADR-0045）；
   - 在 `backend/services/shadow_merge.py` 中，每次 `_ingest` 仅 O(1) 预加载 `PlanRun` 冻结上下文与本 Run 的 `JobInstance(id -> device_id)` 映射，并**仅在 `if occurrence is None:` 新建首见 `IssueOccurrence` 分支**传入可证明的 `project_key`、`specialty_key`、`build_version`、`risk_level`：
     - `project_key` 仅来自 `plan_run.project_id`（删项目哨兵后仅在快照 `project_id` 一致时兜底读取），绝不回读活表设备归属；
     - `build_version` 优先通过 `dle.job_id -> device_id -> run_context["device_builds"]` 精确取单机冻结值；无 `job_id` 时仅在全 Run 冻结版本一致时取 `plan_run.build_version`，混 Build 或部分设备缺版本时合法落 `NULL`，绝不回读活表 `Device.build_display_id`；
     - `risk_level` 优先按厂商签名 `exp_class` 判定（非占位词即权威、不再回落 DLE 字段），仅占位/缺失时回落 `dle.event_subtype` / `dle.event_type`，无法判定合法落 `NULL`；
     - 复用既有 `IssueOccurrence`（按 `occurrence_key` 或无键 `dle_id` 命中）时绝不修改、覆盖或回填原行；保持现有 MTK 路径（UNISOC 随 ADR-0062 §9.2 激活自然覆盖）。

2. **项目 `Build × 专项` 覆盖矩阵读接口（`GET /api/v1/projects/{project_key}/matrix`）**：
   - 新增 `backend/services/project_matrix.py` 与 `ProjectCoverageMatrixOut` 族 Schema（不暴露数字 `project_id`，遵循 ADR-0029 F2），薄壳挂载于 `backend/api/routes/projects.py`（维持 god-file 行数 `<= 378`）；
   - 严格按根 `PlanRun` 的冻结 `PlanRun.project_id == project.id` 分区聚合根任务树（`effective_root_id`，ADR-0070），自动纳入通用方案（`Plan.project_id IS NULL`）派发到目标项目的 Run（ADR-0067 v1.1），同时隔绝他项目根树与混项目 `project_id IS NULL` 根树；
   - 同一根树下的 `catchup` / `append` / `manual_attach` / `sequence` / `fallback` 子节点合并计作 1 棵根任务树并去重统计设备数；多版本混 Build 与未上报 Build 显式落入 `__mixed__`（`混合 Build`）/ `__unknown__`（`未上报 Build`）桶；返回规范 8 专项列（来自 `SPECIALTY_REGISTRY`）；全程 O(1) 批量查询无 N+1。

3. **单台设备近期历史任务读接口（`GET /api/v1/devices/{device_id}/runs`）**：
   - 新增 `backend/services/device_run_history.py` 与 `DeviceRecentRunsOut` 族 Schema，增量挂载于 `backend/api/routes/devices.py`（登录可读，`limit` 默认 `5`、范围 `1..50`，未知或超 int32 设备 ID 返回 404 `DEVICE_NOT_FOUND`）；
   - 严格只返回近期历史 `PlanRun` 列表（含根树指针、通用方案标记、冻结归属/专项与单机冻结 `build_version`、关联 `job_id`/`job_status`），不重复实现既有 `GET /api/v1/jobs/active-by-device` 的实时占用语义；
   - 主查询经 `plan_run_target_device` 既有 `idx_prtd_device` 索引关联 `plan_run`（避免全表扫无 `device_id` 索引的 `job_instance`），其余关联全部批量预取，总 SQL 查询数为 O(1)（零 N+1）。

4. **前端 API 类型、客户端、Query Keys 与双向响应形状契约**：
   - 同步更新 `frontend/src/utils/api/types.ts`、`projects.ts`（`projects.matrix`）、`devices.ts`（`devices.recentRuns`）与 `queryKeys.ts`（`projectKeys.matrix`、`deviceKeys.recentRuns`）；
   - 在 `tests/test_api_response_shape_contract.py::_MODEL_PAIRS` 登记全部 6 组新建 Pydantic ↔ TS 响应模型双向对拍。

## Alternatives

1. **是否对历史 `IssueOccurrence` 执行迁移/重放回填 4 列**：否决。违反 ADR-0056 D1（事实只追加不改写）与 ADR-0062 I1（同 `occurrence_key` 保持原行不动；无键发生重放会制造重复发生计数），且命中 `#4388` 安全停止红线。历史行合法保留 `NULL`，新首见发生自然落盘可证明上下文。
2. **是否让 `GET /api/v1/devices/{device_id}/runs` 直接查询 `job_instance` 或新增数据库迁移加索引**：否决。`job_instance` 仅有 `(plan_run_id, device_id)` 与活跃态部分索引，直接按 `device_id` 查历史会全表扫描；而 `plan_run_target_device` 已存在 `idx_prtd_device(device_id)` 索引且覆盖 ADR-0026+ 所有派发目标（同时排除 `serial_conflict` 拒绝态假任务），无需新增 DDL 迁移即可实现 O(1) 索引查询。
3. **项目矩阵是否纳入 `root.project_id IS NULL` 但子节点归属本项目的根树**：否决。若将 `project_id IS NULL` 的跨项目混选根树拉入某个项目的矩阵，会将其整棵树的他项目子节点与设备一并污染进来并破坏项目间互斥分区；严格按根 Run 冻结 `PlanRun.project_id == project.id` 分区语义清晰且无跨项目渗漏。

## Verification

- 隔离 PostgreSQL（`testcontainers`，经 `.venv/bin/python scripts/run_pytest.py` + `unset TEST_DATABASE_URL`）：
  - `backend/tests/services/test_b16_w1_u4_shadow_merge_context.py` + `backend/tests/api/test_b16_w1_u4_matrix_and_device_runs.py` + 4 个既有回归套件（`test_shadow_merge.py`、`test_project_routes.py`、`test_devices.py`、`test_adr0072_specialty_registry_w1_u2.py`）：**187 passed**（63.75s）；
  - 实测覆盖单次风险词边界与 `None` 守卫、混 Build 单机/无 `job_id` 区分、显式冻结 `specialty_key=None`、同 `occurrence_key` 跨 Run 重放零改写/零回填、无键按 `dle_id` 复用、矩阵根树聚合与通用方案纳入、混/未知 Build 分桶、矩阵与设备历史 O(1) SQL 查询数验证及 PostgreSQL `EXPLAIN` 命中 `idx_prtd_device` 验证。
- 根目录离线契约全集（与 CI `pr-agent-tests` 同参数，含 `test_api_response_shape_contract.py` 15 passed 与 `test_agent_import_boundary.py`）：**2750 passed, 19 skipped**。
- 前端 API Vitest（`npm --prefix frontend run test -- --run src/utils/api/`）：**10 files / 56 passed**。
- 本地静态与治理门禁：
  - `scripts/run_gates.py check:quick`：**16/16 gates PASS**（含 `ruff`、`eslint --max-warnings 0`、`tsc`、`knip`、`compileall`、`layering` 5 kept / 0 broken、`orphan-models`、`gov-surface` S1–S15/S5x、`god-files` `projects.py` 376/378 行、`inner-imports` 602≤602、`tool-manifest`、`transitions`、`ai-work`）；
  - `tools/dev/check_invariant_diff.py --base origin/main`：通过；
  - `tools/dev/check-internal-ip-leak.py --check`：通过（4674 个文件无真实内网主机地址）。
- 远端 required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）：Draft PR 创建后状态为 `PENDING`。

## Revisit

- **Wave 2 (`W2-U2`) 与 Wave 3 (`W3-U2`) 消费接入**：`DeviceDetailDrawer` 对接 `devices.recentRuns`（并继续复用 `jobs/active-by-device`），`ProjectDetailPage` 对接 `projects.matrix` 渲染「Build × 专项」矩阵并支持空格直达 `/execution/plan-execute?project=&specialty=`；届时可按实机 UI 反馈微调默认 `limit_builds` 或补充可选筛选参数。
- **UNISOC 事实落盘**：待 ADR-0062 §9.2 激活 UNISOC `shadow_merge` 路径后，复用本单元的 `_load_run_occurrence_context` 与 `_resolve_occurrence_risk_level` 即可自动覆盖 UNISOC 新首见 `IssueOccurrence`，无需另起分支逻辑。
- **历史 pre-ADR-0026 无 `plan_run_target_device` 行**：若后续确认生产仍有大量 pre-ADR-0026 历史 Run 需在单机历史抽屉展示，可另单评估为 `job_instance(device_id, created_at DESC)` 增补索引并合并去重读；当前不引入无必要 DDL。
