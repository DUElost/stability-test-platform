# ADR-0079：前端专项结果展示架构（统一平台底座与契约化专项视图插槽）

Status: implemented
Class: architecture

## Decision

基于 2026-12-12 P525AA V406 Aging DDR（Plan `#378`）复盘暴露的前端展现缺口（`#4467`、`#4468`、`#4469`），与 Owner 确认「底座统一、插槽定制、契约驱动、原语复用」的长期演进方向，并先行固化为正式架构决策记录 [`ADR-0079`](../../adr/ADR-0079-frontend-specialty-view-slots.md)（`Accepted v1.0`）：

1. **新增 `ADR-0079`**：确立 `PlanRun` 详情页与单机抽屉的「统一平台底座（Shell）+ 按 `specialty_key` 声明式装配的 3 个标准插槽（专项 KPI 与不适用卡片显隐 / 设备表扩展列 / 单机抽屉专项详情与产物区）」双层架构，明确契约优先于 UI、四类可复用数据形态原语（轮次/进度型、崩溃/事件排行型、用例矩阵型、状态迁移/阶段漏斗型）及渐进落地路径（以 `aging-ddr` 为首个非崩溃型标杆）。
2. **同步治理索引与语义归属**：
   - 在 `docs/adr/README.md` 主清单与 `M8` 里程碑看板同步登记 `ADR-0079`（`Accepted v1.0`）；
   - 在 `docs/design/2026-semantic-ownership.md` §5.1 矩阵与 §5.2 Ownership 表新增 `frontend-specialty-views` 归属行，锚定 `docs/adr/ADR-0079-frontend-specialty-view-slots.md :: ## 2. 决策`，与 `frontend-feature-expansion`（ADR-0078）及 `project-taxonomy`（ADR-0072）清晰划界。
3. **规则句合规**：`ADR-0079` 的「## 2. 决策」节逐句按 `docs/development/writing-conventions.md`（ADR-0059）编写与自查。

## Alternatives

- **备选 1（不立 ADR，直接在 `#4467` 代码 PR 中加 `if (specialty === 'aging-ddr')` 补丁）**：放弃。多个专项缺口并行推进时，散落的条件分支会迅速演变成不可维护的巨石页面，缺少统一插槽与原语约束无法形成跨专项复利。
- **备选 2（合并进 ADR-0078 修订为 v1.1）**：放弃。ADR-0078 聚焦 V2 前端底层传输/类型契约（OpenAPI 3.1、原生 WS/SSE）与六阶段工作台，而专项结果视图插槽跨越 V1 现行页面渐进演进与 V2 消费层，独立成篇并与 ADR-0068 / ADR-0072 / ADR-0078 双向引用边界更清晰。

## Verification

- `tools/dev/check_governance_surface.py --self-test` 与 `--check --base origin/main`（阻塞项 S1–S15、S5x 全部通过，验证 `ADR-0079` 头部 `归属域`、`docs/adr/README.md` 与 `docs/design/2026-semantic-ownership.md` 锚点精确唯一命中）
- `tools/dev/check-internal-ip-leak.py --check -q`（通过）
- `tools/dev/check_transitions.py`（通过，15 条 / 9 在途）
- 按 `docs/development/writing-conventions.md` §5 逐项完成 `ADR-0079` 决策节自查
- 注：本变更仅涉及 `docs/` 文档，未改动前端或后端代码；required CI（`lint`、`CodeQL`、`pr-typecheck`、`pr-compileall`、`pr-agent-tests`、`pr-migrate-empty-db`）待 PR 创建后由 GitHub Actions 执行。

## Revisit

- 首个标杆专项 `aging-ddr`（`#4467`）及 `power-cycle`/`sleep` 接入轮次/进度型原语时，按实际接口与交互实证复核 3 个标准插槽粒度是否需要微调；
- V2 竖切 4（ADR-0078）合流六阶段工作台时，确认现行插槽注册表与四类原语组件可零重写迁入 V2 页面。
