# B16 W1-U4：新首见 IssueOccurrence 可空上下文传递、项目 Build × 专项覆盖矩阵与单设备近期历史只读接口

Status: implemented
Class: feature

## Decision

承接批次载体 [#4388](https://github.com/DUElost/stability-test-platform/issues/4388)（Track B Wave 1 最终单元 `W1-U4`，紧随已合入的 `W1-U1` `#4389`、`W1-U2` `#4399`、`W1-U3` `#4423`），在不改写或回填任何历史事实行的前提下，落地三项后端数据面与只读接口底座、增补一张可逆覆盖索引迁移并同步前端 API 契约（含 PR #4425 第 1 轮独立复核 B1–B4 返修）：

1. **新首见 `IssueOccurrence` 可空 4 列上下文传递（严守 ADR-0056 D1/D6、ADR-0062 I1、ADR-0045、ADR-0072 D2.2）**：
   - 在 `backend/services/plan_run_offline_policy.py` 抽离并共享 `extract_frozen_specialty_key`，统一「显式冻结 `plan_snapshot["plan"]["specialty_key"] = None` 不得回退活表 `Plan.specialty_id`、仅历史缺键快照允许回退」单一口径；
   - 在 `backend/services/report_service.py` 导出纯函数 `classify_single_event_risk_level`（基于 `_RISK_RATING_RULES` 阈值 `<= 1` 规则并覆盖 AEE 缩略名 `ke` / `hw reboot`，使用词边界匹配防短词误命中；无匹配规则返回 `None` 而非降级默认 `B`，符合 ADR-0045）；
   - 在 `backend/services/shadow_merge.py` 中，每次 `_ingest` 仅 O(1) 预加载 `PlanRun` 冻结上下文与本 Run 的 `JobInstance(id -> device_id)` 映射，并**仅在 `if occurrence is None:` 新建首见 `IssueOccurrence` 分支**传入可证明的 `project_key`、`specialty_key`、`build_version`、`risk_level`：
     - `project_key` 仅来自 `plan_run.project_id`（删项目哨兵后仅在快照 `project_id` 一致时兜底读取），绝不回读活表设备归属；
     - `build_version` 优先通过 `dle.job_id -> device_id -> run_context["device_builds"]` 精确取单机冻结值；无 `job_id` 时仅在全 Run 冻结版本一致时取 `plan_run.build_version`，混 Build 或部分设备缺版本时合法落 `NULL`，绝不回读活表 `Device.build_display_id`；
     - `risk_level` 按优先级依次评估 `exp_class` → `dle.event_subtype` → `dle.event_type`（第 1 轮复核 B1 修正：当厂商粗类如 `External (EE)` 无法定级时继续检查后续 DLE 候选如 `HWT → S`），全部不可判定时合法落 `NULL`；
     - 复用既有 `IssueOccurrence`（按 `occurrence_key` 或无键 `dle_id` 命中）时绝不修改、覆盖或回填原行；保持现有 MTK 路径（UNISOC 随 ADR-0062 §9.2 激活自然覆盖）。

2. **项目 `Build × 专项` 覆盖矩阵读接口（`GET /api/v1/projects/{project_key}/matrix`）**：
   - 新增 `backend/services/project_matrix.py` 与 `ProjectCoverageMatrixOut` 族 Schema（不暴露数字 `project_id`，遵循 ADR-0029 F2），薄壳挂载于 `backend/api/routes/projects.py`（维持 god-file 行数 `376 / 378`）；
   - 严格按根 `PlanRun` 的冻结 `PlanRun.project_id == project.id` 分区聚合根任务树（`effective_root_id`，ADR-0070），自动纳入通用方案（`Plan.project_id IS NULL`）派发到目标项目的 Run（ADR-0067 v1.1），同时隔绝他项目根树与混项目 `project_id IS NULL` 根树；
   - 第 1 轮复核 B2 修正：根树内按 `(root_id, node_specialty_key)` 切片聚合，并按全树节点批量加载 `Plan` 元数据——同专项 `catchup`/`append`/`manual_attach` 子节点去重合并为一棵根树切片；跨专项挂载或链式子任务（如 `GPU / Build B` 挂到 `Monkey / Build A`）各自归属其自身专项与 Build、不串混 Build，同时保留 `latest_root_run_id` 根树关联；
   - 第 1 轮复核 B3 修正：覆盖设备数通过带源标记的 `UNION ALL` 兼容无 `plan_run_target_device` 的早期真实 Job，同时严格排除 `run_context.dispatch_rejected_devices` 标记的串号冲突物化拒绝态 `JobInstance`；
   - 多版本混 Build 与未上报 Build 显式落入 `__mixed__`（`混合 Build`）/ `__unknown__`（`未上报 Build`）桶；返回规范 8 专项列（来自 `SPECIALTY_REGISTRY`）；全程 O(1) 批量查询无 N+1。

3. **单台设备近期历史任务读接口（`GET /api/v1/devices/{device_id}/runs`）与覆盖索引迁移**：
   - 新增可逆增量迁移 `backend/alembic/versions/d20261209a1b4_add_job_instance_device_plan_run_index.py`（接 `#4405` 合入后的 `b17u1a2b3c4d` 保持唯一线性 head）并在 `backend/models/job.py` 声明 `idx_job_instance_device_plan_run(device_id, plan_run_id)`；
   - 新增 `backend/services/device_run_history.py` 与 `DeviceRecentRunsOut` 族 Schema，增量挂载于 `backend/api/routes/devices.py`（登录可读，`limit` 默认 `5`、范围 `1..50`，未知或超 int32 设备 ID 返回 `404 DEVICE_NOT_FOUND`）；
   - 严格只返回近期历史 `PlanRun` 列表（含根树指针、通用方案标记、冻结归属/专项与单机冻结 `build_version`、关联 `job_id`/`job_status`），不重复实现既有 `GET /api/v1/jobs/active-by-device` 的实时占用语义；
   - 第 1 轮复核 B4 修正：主查询经 `plan_run_target_device`（`idx_prtd_device`）与 `job_instance`（`idx_job_instance_device_plan_run`）双索引 `UNION ALL + GROUP BY` 合并去重，既支持含 `QUEUED`/`PRECHECK` 的 ADR-0026+ 派发快照，也无缝覆盖早期仅含执行 `JobInstance` 的历史 Run，并在 `LIMIT` 前排除 `dispatch_rejected_devices` 拒绝态未执行 Job；其余关联批量预取，总 SQL 查询数 O(1)（零 N+1）。

4. **前端 API 类型、客户端、Query Keys 与双向响应形状契约**：
   - 同步更新 `frontend/src/utils/api/types.ts`、`projects.ts`（`projects.matrix`）、`devices.ts`（`devices.recentRuns`）与 `queryKeys.ts`（`projectKeys.matrix`、`deviceKeys.recentRuns`）；
   - 在 `tests/test_api_response_shape_contract.py::_MODEL_PAIRS` 登记全部 6 组新建 Pydantic ↔ TS 响应模型双向对拍。

## Alternatives

1. **是否对历史 `IssueOccurrence` 执行迁移/重放回填 4 列**：否决。违反 ADR-0056 D1（事实只追加不改写）与 ADR-0062 I1（同 `occurrence_key` 保持原行不动；无键发生重放会制造重复发生计数），且命中 `#4388` 安全停止红线。历史行合法保留 `NULL`，新首见发生自然落盘可证明上下文。
2. **是否在不加索引的情况下直接回扫 `job_instance(device_id)` 或放弃早期历史 Run**：均否决。首轮仅查 `plan_run_target_device` 会遗漏 ADR-0026 前仅有 `job_instance` 的真实历史（R1-B4），而无索引回扫 `job_instance` 会触发全表扫描违背索引查询约束；增补一张轻量可逆覆盖索引 `idx_job_instance_device_plan_run(device_id, plan_run_id)` 即可让新旧两路查询均稳定走索引且零表结构改写。
3. **项目矩阵是否把整棵根树强行压入根节点单一专项**：否决（R1-B2）。ADR-0070 的派生与 `attach-child` 合法允许跨专项根树；按 `(root_id, node_specialty_key)` 切片既保留根树去重与跳转锚点，又避免把子任务 Build 串混到根专项或吞掉子专项覆盖。

## Verification

- 隔离 PostgreSQL（`testcontainers`，经 `.venv/bin/python scripts/run_pytest.py` + `unset TEST_DATABASE_URL`）：
  - 7 个套件（`test_b16_w1_u4_shadow_merge_context.py`、`test_b16_w1_u4_matrix_and_device_runs.py`、`test_shadow_merge.py`、`test_project_routes.py`、`test_devices.py`、`test_adr0072_specialty_registry_w1_u2.py`、`test_plan_run_offline_policy.py`）：**194 passed**（81.09s）；
  - 覆盖 B1（`External (EE)` + AEE `HWT` → `S`）、B2（实调 `POST /api/v1/plan-runs/{root}/attach-child` 跨专项不串混）、B3（`materialize_serial_rejected_jobs` 排除拒绝设备 + 兼容早期真实 Job）、B4（无目标快照早期历史可查 + 拒绝态排除 + 双索引 `EXPLAIN` 命中 `idx_prtd_device` 与 `idx_job_instance_device_plan_run`）、O(1) SQL 查询数守卫及全部原不变量。
- 空库 PostgreSQL 迁移门禁（`tools/dev/check_pr_migrate.py`，`postgres:16` 一次性容器）：`alembic upgrade head`（唯一线性 head `d20261209a1b4`，父版本已重锚至 `b17u1a2b3c4d`）+ `compare_metadata`（基线 5，新增 0，未命中 0）+ `check-seed-identity`（49 行 / 56 版本一致）通过。
- 根契约测试（`tests/test_api_response_shape_contract.py` + `tests/test_agent_import_boundary.py`）：**24 passed**（首版全量离线契约子集 **2750 passed, 19 skipped**；前端 API Vitest **10 files / 56 passed**，本次返修未改前端文件）。
- 本地静态与治理门禁：
  - `scripts/run_gates.py check:quick`：**16/16 gates PASS**（含 `ruff`、`eslint --max-warnings 0`、`tsc`、`knip`、`compileall`、`layering` 5 kept / 0 broken、`orphan-models`、`gov-surface` S1–S15/S5x、`god-files` `projects.py` 376/378 行、`inner-imports` 602≤602、`tool-manifest`、`transitions`、`ai-work`）；
  - `tools/dev/check_alembic_revision_immutability.py --base origin/main`：通过；
  - `tools/dev/check_invariant_diff.py --base origin/main`：通过；
  - `tools/dev/check-internal-ip-leak.py --check`：通过（4675 个文件无真实内网主机地址）。
- 远端 required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）：返修推送后状态为 `PENDING`。

## Revisit

- **Wave 2 (`W2-U2`) 与 Wave 3 (`W3-U2`) 消费接入**：`DeviceDetailDrawer` 对接 `devices.recentRuns`（并继续复用 `jobs/active-by-device`），`ProjectDetailPage` 对接 `projects.matrix` 渲染「Build × 专项」矩阵并支持空格直达 `/execution/plan-execute?project=&specialty=`；届时可按实机 UI 反馈微调默认 `limit_builds` 或补充可选筛选参数。
- **UNISOC 事实落盘**：待 ADR-0062 §9.2 激活 UNISOC `shadow_merge` 路径后，复用本单元的 `_load_run_occurrence_context` 与 `_resolve_occurrence_risk_level` 即可自动覆盖 UNISOC 新首见 `IssueOccurrence`，无需另起分支逻辑。
- **Alembic head 协调**：`#4405` 已合入 `main` 后，本 PR 已将 `d20261209a1b4` 的 `down_revision` 重锚至 `b17u1a2b3c4d`；若合入前 `main` 再新增迁移，须再次对齐单 head。
