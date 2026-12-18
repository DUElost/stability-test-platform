# Agent Note: V2-S3-U3 根任务树三维结束投影与双平台统一 JIRA 交付引擎（A 段冻结）

Status: implemented
Class: feature
Date: 2026-12-18
Related: [ADR-0077](../../adr/ADR-0077-v2-root-tree-finalization-and-jira-delivery.md)、[ADR-0076](../../adr/ADR-0076-v2-zero-mount-object-store-and-log-funnel.md)、[ADR-0074](../../adr/ADR-0074-v2-control-plane-async-nats-jetstream.md)、[ADR-0070](../../adr/ADR-0070-plan-run-subplan-tree-and-log-rollup.md)、[2026-12-08-test-plan-workflow-skeleton.md](../../design/2026-12-08-test-plan-workflow-skeleton.md)（§7、§8）、backend/services/delivery_v2.py、backend/models/delivery_v2.py

## Decision

落地竖切 3 第三单元（V2-S3-U3），构建阶段 6 根任务树只读三维结束投影与 MTK/UNISOC 双平台统一 JIRA 交付引擎的 A 段冻结闭环（零外部共享根写入，零外部 scan/merge CLI 调用，纯 PostgreSQL 实时事实直接出表）：

1. **单数交付包事实表（backend/models/delivery_v2.py、g20261218a3u3）**：
   - 新增 v2_delivery_package 记录 A 段 PENDING_EXPORT 冻结包与 B 段 EXPORTED 终态（package_id 唯一、status 检查约束 PENDING_EXPORT/EXPORTED、root_plan_run_id + created_at 索引）；对 plan_run 仅存整数引用不建级联外键（ADR-0056）。
2. **只读三维结束投影（backend/services/delivery_v2.py::build_root_tree_projection）**：
   - 入口统一为 root_plan_run_id，并向后兼容单个 plan_run_id（自动解析所属根树）；
   - execution_state：RUNNING（存在非终态 Run 或 PENDING/RUNNING/UNKNOWN 作业）/ FINISHING（全部 Run 与作业终态，但存在 terminal_effects_state=pending 的 Run）/ SETTLED（全部终态且无未排空在飞作业）；绝不改写 PlanRun.status（ADR-0048）；
   - log_convergence_state：COLLECTING（仍有活跃 Run/作业）/ CONVERGING（终态边界水位 max_received_seq、received_occurrence_count 尚未对齐或代表上传 GRANTED 未核验）/ CONVERGED / CONVERGED_WITH_GAPS（存在显性缺口）；判据直接读取 v2_job_stream_state、v2_log_occurrence 与期望主机集合（PlanRunHost + JobInstance 主机覆盖）；
   - delivery_state：最近冻结包为 EXPORTED → EXPORTED；PENDING_EXPORT → PENDING_EXPORT；否则执行 SETTLED 且日志收敛（CONVERGED / CONVERGED_WITH_GAPS）→ READY，其余 NOT_READY；
   - gaps 清单覆盖：run_not_terminal、terminal_effects_pending、jobs_not_terminal、host_not_collected、stream_state_missing、log_stream_final_seq_missing、log_stream_incomplete、stream_watermark_behind、stream_count_mismatch、collector_health_unresolved、representative_upload_pending、representative_not_verified、build_version_missing、unsupported_platform。
3. **强门禁与缺口诚实（create_freeze_package）**：
   - 投影仍有任何缺口、执行未 SETTLED 或日志收敛态非 CONVERGED 时，无显式 confirm_known_gaps=true 一律 409 delivery_freeze_requires_gap_confirmation 硬拒绝（根治 #4395）；
   - 显式确认后允许冻结，但缺口清单原样写入不可变 manifest.json 的 gaps 字段与复核工作簿「概览」封面（逐条 code/scope/detail + 附加字段 JSON，根治 #3316）；
   - 空事实树（0 条 v2_log_occurrence）拒绝冻结 422 delivery_no_occurrences，不产出空表。
4. **双平台统一 A 段冻结预览（直接读 PG 实时去重事实）**：
   - 按 (platform, build_version) 拆分交付切片，不跨 Build 混并统计；Count 为组内 occurrence_key 幂等发生行数，DeviceCount 为组内 distinct device_serial，跨主/子 PlanRun 直接聚合而非逐 Run 相加；
   - 缺失/空 build_version 显式登记 build_version_missing 缺口且保持空分隔，不伪造 unknown（根治 #4417）；
   - 基线口径：以根树最早 PlanRun.started_at 为界按 occurred_at 归属 current/baseline，问题级输出 current_only/mixed/baseline_only（延续 ADR-0053 D7 标注语义）；
   - 落盘受控目录 _meta/handoff/<package_id>/（拒绝根及祖先 symlink）：不可变 manifest.json（manifest_sha256 对去除自身字段的规范化 JSON 求 sha256）、builds/<slice_key>/ 下标准 15 列预览 .xls（FORM_COLUMNS 逐列一致，Path 列恒写 PENDING_EXPORT://<platform>/<build_slug>/<serial>/<entry> 占位）与 5 页签复核工作簿（概览+缺口清单封面、问题汇总、代表证据清单、全部发生、口径说明）；所有文本单元格走 safe_xls_cell 公式中和；
   - 无外部 scan/merge CLI、无 15.4 写入，单根树出表仅依赖少量 PG 聚合查询 + 本地 xlwt 渲染。
5. **纯异步路由与 OpenAPI 同步（backend/api/routes/delivery_v2.py、schemas/delivery_v2.py）**：
   - 路由前缀 /api/v2/delivery，全部登录鉴权、纯异步 get_async_db（不新增同步 DB 消费方，保持 sync-db-ratchet 77/77）；
   - 端点：GET /plan-runs/{plan_run_id}/projection、POST /freeze-packages（root_plan_run_id/plan_run_id 二选一 + confirm_known_gaps）、GET /freeze-packages、GET /freeze-packages/{package_id}、GET /freeze-packages/{package_id}/files/{artifact_kind}（manifest/preview_xls/review_workbook 白名单，下载前校验 artifact sha256 与 manifest_sha256）；
   - 同步刷新 contracts/openapi/openapi.json 与 frontend/src/utils/api/generated/schema.d.ts（270 路径 / 543 Schemas，openapi-drift 零漂移）。

## Alternatives

1. **在既有 V1 /api/v1/jira/handoff 上直接放宽 20 节点上限并复用其外部 merge CLI**：不采用。V1 链路仍依赖归档/外部扫描工具，无法满足 ADR-0077 D2.3「直接读 PG 实时去重事实表、单根树 <1s」与双平台同构切片；且改动 V1 已固化行为会破坏其在窗测试与绞杀者过渡边界。本单元以新 /api/v2/delivery 端点承载 V2 统一引擎，V1 在 S4 工作台切换后再物理退役。
2. **投影状态落库或扩写 PlanRun.status 为交付枚举**：不采用。违反 ADR-0048 执行态与业务交付态正交原则；投影保持纯只读实时派生，仅冻结包元数据落 v2_delivery_package。
3. **缺失 build_version 归入 unknown 切片静默出表**：不采用。会重现 #4417 伪版本污染；改为空版本切片 + build_version_missing 显性缺口并纳入强门禁确认。
4. **缺口只记日志或响应不持久化**：不采用。缺口清单必须原样进入冻结 manifest 与复核工作簿封面，确保人工复核与 B 段导出均可追溯（#3316）。

## Verification

- cgroup 内存保护 pytest（独立 testcontainers PostgreSQL）：backend/tests/test_delivery_v2.py 6 passed —— 覆盖三维状态机（RUNNING/COLLECTING、FINISHING、SETTLED/CONVERGED/READY、CONVERGING 水位落后、CONVERGED_WITH_GAPS、EXPORTED）、强门禁 409 与确认后缺口原样落 manifest/封面、双平台 x Build 切片（mtk V150/V151、unisoc、缺失 build）与跨 Run Count/DeviceCount 去重、15 列预览表与 PENDING_EXPORT 占位、多页签复核工作簿、manifest/artifact 篡改检测、单 plan_run_id 兼容与 21 节点树不再受 20 限制、空事实树 422；
- scripts/run_gates.py check:quick（19 gates）全绿：ruff、layering、orphan-models、gov-surface、god-files、inner-imports、sync-db-ratchet（77/77 零新增回流）、openapi-drift（live backend + ts codegen 零漂移）等；
- tools/dev/check_pr_migrate.py：空库 alembic upgrade head + ORM schema 比对（基线 5 / 新增 0）+ seed 身份对拍通过（postgres:16 一次性容器）；
- 独立复核状态：Draft PR 待独立复核（遵守 ADR-0058 待复核单元保持 Draft，未手动合并/操作 auto-merge）。

## Revisit

- 竖切 3 第四单元 V2-S3-U4（15.4 同机本盘 B 段受控导出执行器 stp-exporter）将消费本单元冻结 manifest_sha256、slices artifacts 与 gaps，校验后把 v2_delivery_package.status 从 PENDING_EXPORT 推进为 EXPORTED 并写 exported_at/export_receipt.json；本单元只读投影已支持 EXPORTED 终态。
- 竖切 4（V2-S4）前端工作台接入三维投影与一键交付页后，可评估下线旧 /api/v1/jira/handoff 的单 flock/外部 merge CLI 路径（ADR-0076 D5）。
- 本单元未实现 #3351 的 S/A 级根树自动预生成 A 段冻结包；待 8.31 真机预演（V2-S3-U5）与双平台切量稳定后按项目策略另行开启。
