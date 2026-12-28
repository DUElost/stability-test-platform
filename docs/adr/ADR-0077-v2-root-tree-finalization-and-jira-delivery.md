# ADR-0077：V2 根任务树三维结束投影与双平台统一 JIRA 交付引擎

- 状态：**Accepted** v1.1（2026-12-09 Owner 定型阶段 6 根树收口与双平台统一 JIRA 待提单数据报表出口，2026-12-10 初版定稿；2026-12-21 v1.1 修订：依 `#4576` 校准 §5——`V2-S4` 在既有交付入口挂载独立 V2 子组件并在 `15.201` 预演、现网 V1 零影响，旧单 `flock` 合并接口物理退役后移至生产 V1→V2 切换后的独立退役里程碑）
- 优先级：P1
- 目标里程碑：M8
- 日期：2026-12-10
- 版本记录：
  - v1.0（2026-12-10）：初版定稿，确立 `root_plan_run_id` 根任务树只读三维结束投影（`执行态 × 日志收敛态 × 交付态`）、强操作门禁、MTK/UNISOC 双平台同构 JIRA 待提单数据报表交付引擎与按 Build 物理目录隔离导出契约。
  - v1.1（2026-12-21）：依批次 `V2-S4` `#4576` v1.2 校准 §5——明确 `V2-S4` 在既有交付入口挂载独立 V2 子组件上线三维投影与 A/B 双段受控交付（`15.201` 原 `8.31` 预演、现网 V1 零影响），将旧单 `flock` 合并接口移除后移至生产 V1→V2 切换后的独立退役里程碑。
- 决策者：Owner（2026-12-09 裁决拍板、2026-12-21 `#4576` v1.1 修订裁决）；起草：Antigravity（本地工作面）；v1.1 修订：Claude Code（批次 `V2-S4` U0）
- 标签：测试结束, 根任务树, JIRA报表, 双平台交付, V2宪章
- 归属域：semantic-ownership jira-post-completion
- 关联：
  [`2026-12-08-test-plan-workflow-skeleton.md`](../design/2026-12-08-test-plan-workflow-skeleton.md)（§7、§8、§9.3 板块 6 & 7）；
  [ADR-0012](./ADR-0012-post-completion-pipeline-jira-automation.md)（后处理与 JIRA 闭环，由本 ADR 升级为 V2 平台深嵌双平台交付引擎）；
  [ADR-0045](./ADR-0045-risk-level-vocabulary.md)（风险分级 `S/A/B`，完整继承）；
  [ADR-0048](./ADR-0048-execution-status-semantics-v2.md)（执行终态三态，完整继承）；
  [ADR-0070](./ADR-0070-plan-run-subplan-tree-and-log-rollup.md)（`root_plan_run_id` 根任务树，完整继承）；
  [ADR-0076](./ADR-0076-v2-zero-mount-object-store-and-log-funnel.md)（实时事实表与 15.4 同机本盘 B 段导出）。

---

## 1. 背景

现行测试结束与 JIRA 报表产出链路存在五项突出缺口：

1. **缺少统一收口态视图**：用户无法在一屏看清一个专项（含补跑 `catchup`、兜底 `fallback`、事后挂载 `manual_attach`）的执行是否完成、全部主机日志是否收齐、交付报表处于哪一阶段；扫描未完时前端仍允许触发合并（`#4395`）；
2. **仅放行 MTK 且手工拼 Run ID**：现行 `jira_handoff_builder.py` 仅支持 `platform="mtk"` 且要求人工传入 `plan_run_ids ≤ 20`（`#4299`），展锐（UNISOC）无法同构出表；
3. **版本维度污染与覆盖**：`shadow_merge` 漏传 `build_version` 导致版本退化为 `["unknown"]`（`#4417`）；多 Build 导出到同一目标目录时后序导出覆盖先序 `.xls`（`#4266`）；
4. **尾段出表极慢**：依赖全量归档与单 `flock` 外部 merge CLI，出表耗时 10–30 分钟（`#3328`）；
5. **载荷与清理债**：`GET /plan-runs/{id}` 冗余 jobs 载荷占比达 98.9%（`#2623`），`counter_reconciler`/`recycler` 存在无界查询与锁序债（`#3526`/`#3457`/`#3456`）。

---

## 2. 决策

> 以下 D1–D4 节规则句遵循 [ADR-0059](./ADR-0059-contract-and-sop-writing-conventions.md) 写作约定：仅使用「必须 / 不得 / 建议 / 可以」，并写明执行者。

### D1 根任务树只读三维结束投影（阶段 6）

1. 控制面必须在 `root_plan_run_id` 根任务树维度提供只读三维状态投影，供详情页与交付门禁共同消费（不得修改数据库 `PlanRun.status` 既有 ADR-0048 三态定义）：
   - **执行态（`execution_state`）**：`RUNNING / FINISHING / SETTLED`（全部主/子 Run 达到终态且无未排空在飞作业）；
   - **日志收敛态（`log_convergence_state`）**：`COLLECTING / CONVERGING / CONVERGED / CONVERGED_WITH_GAPS`（逐主机核验完成覆盖率、`collector_health` 盲态与代表证据落盘状态）；
   - **交付态（`delivery_state`）**：`NOT_READY / READY / PENDING_EXPORT / EXPORTED`。
2. 控制面 API 与前端必须共享同一套强操作门禁：当根任务树仍有主机处于采集/收敛未完成状态时，后端必须硬拒绝生成终稿冻结包（根治 `#4395`），除非人工显式确认携带已知缺口继续（缺口清单必须原样写入冻结清单与报表封面，不得包装为无问题 `#3316`）。

### D2 双平台统一 JIRA 待提单数据报表交付引擎

1. 控制面必须将交付引擎入口统一为 **`root_plan_run_id`**（自动展开全部关联主/子 `PlanRun`，彻底取消手工 `plan_run_ids ≤ 20` 限制，根治 `#4299`），同时向后兼容单 `plan_run_id` 查询（自动解析其所属根树）。
2. 交付引擎必须同构支持 **MTK** 与 **UNISOC** 双平台，按 **`平台 × 软件版本（build_version）`** 拆分交付切片，不得跨 Build 混并统计；所有进入事实层的发生记录必须携带已校验的非空 `build_version`（缺失时显式标记缺口而非静默落为 `unknown`，根治 `#4417`）。
3. 交付引擎必须直接读取 PostgreSQL 实时去重事实表生成 A 段冻结预览包（`PENDING_EXPORT`），单根树出表耗时目标 **< 1 秒**（相对旧 10–30 分钟提速 600×+），包含不可变 `manifest.json`（含 `manifest_sha256`）、标准 15 列 JIRA 待提单预览 `.xls`（`Path` 列使用显式 `PENDING_EXPORT://...` 占位，不伪造共享路径）与多页签人工复核工作簿。

### D3 按 Build 物理隔离的 B 段受控导出

1. 执行 B 段受控导出（`PENDING_EXPORT → EXPORTED`）时，系统必须强校验 `manifest_sha256` 与人工确认的目标目录名（拒绝路径穿越、symlink 与内网 IP 字面量），并按 **`<目标根目录>/<platform>_<sanitized_build_version>/`** 实施物理子目录与独立文件名隔离，彻底杜绝多 Build 导出相互覆盖（根治 `#4266`）。
2. B 段导出必须由 15.4 本机执行器从同盘 MinIO `stp-evidence` 校验 `SHA256` 并落盘代表证据目录（ADR-0076 D4），待全部 `Path` 校验落盘可达后原子写入终稿 `.xls` 与 `export_receipt.json`。
3. 双平台交付引擎稳定后，控制面可以按项目策略对命中 S/A 级风险的已收敛根任务树自动预生成只读 A 段冻结预览包（`#3351`），但 B 段导出至 15.4 共享目录与实际 JIRA 建单必须保持人工触发与审计留痕。

### D4 终态查询裁剪与平台尾段性能收口

1. 控制面必须在 V2 详情接口默认裁剪超大 `jobs` 全量明细，改用分页/按需展开接口（根治 `#2623` 98.9% 载荷浪费）；
2. 控制面后台收口与对账必须消除无界全表查询，统一行锁序（根治 `#3526`/`#3457`/`#3456`），并修齐链断告警枚举与漏报（`#3499`/`#3500`/`#3480`）。

---

## 3. 备选方案与权衡

- **备选 A（MTK 与 UNISOC 继续维护两套独立出表器与前端页）**：不采用。两套实现重复维护去重、基线、导出安全检查与权限审计，成本翻倍且体验割裂。
- **备选 B（在数据库中增加新的 `PlanRun.status` 交付枚举）**：不采用。违反 ADR-0048 执行态与业务交付态正交原则，也会破坏既有报表统计口径；采用只读三维投影清晰且零污染。

---

## 4. 影响与修订边界

- **修订的既有 ADR**：`ADR-0012`（将第 2 层自动出提单清单收敛为双平台同构 A/B 两段式平台原生交付引擎）、`ADR-0070`（补齐根任务树三维结束投影与自动展开交付入口）。
- **扩展预留**：交付物层完全解耦于阶段 6 之后，后续扩展 MTBF 用例汇总报告、版本准出矩阵或 JIRA 建单回写台账均无需改动执行骨架。

---

## 5. 落地与验证

- **竖切 3（`V2-S3`）**：随单轨实时日志漏斗落地双平台统一交付引擎与 15.4 同机 B 段导出，验证 MTK + UNISOC 混合多 Build 根树亚秒级产出 A 段预览且 B 段物理目录零覆盖；
- **竖切 4（`V2-S4`）**：在既有任务详情交付区与结果导出入口（`/issue-tracker?tab=handoff`）挂载独立 V2 子组件，上线根任务树三维结束投影与 A/B 双段受控交付闭环（`15.201` 原 `8.31` 预演，现网 V1 零影响）；
- **独立退役里程碑（生产 V1→V2 切换完成后）**：整套 V2 开发验收完成并完成生产 V1→V2 切换后，物理移除旧单 `flock` 合并接口。

---

## 6. 关联实现与文档

- 总纲设计：[`docs/design/2026-12-08-test-plan-workflow-skeleton.md`](../design/2026-12-08-test-plan-workflow-skeleton.md)
- 现有交付基线：`backend/services/jira_handoff_builder.py`、`backend/services/jira_handoff_export.py`
- 根树契约：[ADR-0070](./ADR-0070-plan-run-subplan-tree-and-log-rollup.md)
