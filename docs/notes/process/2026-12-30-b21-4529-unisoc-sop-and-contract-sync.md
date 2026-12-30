# B21（#4529）展锐 DEDUP_FIRST 交付 SOP、契约文档与切量核对清单同步

Status: implemented
Class: process
Date: 2026-12-30
Refs: #4529, #4675, #4677, #4731, #4707, #4266

## Decision

针对批次 B21（`#4529`）在 2026-12-29 P525AA 物料 E 结果收取中暴露的操作文档滞后遗漏，在不触碰已冻结 V1 代码栈（`#4689` Tier 2 `v1-frozen`）的前提下，通过纯文档同步完成 B21 剩余 SOP 收口：

1. 重写 [`.claude/skills/unisoc-stability-result-collect/SKILL.md`](../../../.claude/skills/unisoc-stability-result-collect/SKILL.md)，将 §1 设为强制 `partition_mode` 适用模式前检，主路径（§2）改为 `DEDUP_FIRST` + B11 控制面交付（`/api/v1/jira/handoff/{preflight,bundles,export}` 与前端 `/issue-tracker?tab=handoff`），覆盖 `allow_periodic_snapshot`、单主机 1800s 扫描超时（`#4731`）与已结算无重开 API 边界（`#4675` / `#4677`）、`evidence_incomplete` 缺件告警（`#4707`）、B11 非平台代表 `handoff_evidence_unavailable` / `EVIDENCE_NOT_REPRESENTATIVE` 阻断（`#4677`），以及 `merge_existing` 旧终稿 `.xls` 清理（`#4266`）；原 `CURRENT` 流程降级收拢为 §3 历史兼容路径。
2. 同步 [`docs/design/2026-scan-upload-merge-contract.md`](../../design/2026-scan-upload-merge-contract.md)，新增「B21 UNISOC `DEDUP_FIRST` 离线扫描与 B11 控制面交付」小节并在中心存储路径表登记 `_meta/handoff/{handoff_id}/`，保留既有 `## 控制面 merge` 语义归属锚点与 `## 中心存储路径` 全部已登记存储族。
3. 在 [`docs/development/repository-workflow.md`](../../development/repository-workflow.md)「批次交付流程」与 [`docs/development/ai/batch-planning.md`](../../development/ai/batch-planning.md) §6 增补「模式切换激活前操作文档同步闸门」，要求运行模式从金丝雀推向全量或替换旧链前，同步核销受影响的操作 SOP / skill 并在 skill 首段加入适用模式前检。

所有新写与改动句子均按 ADR-0059（[`docs/development/writing-conventions.md`](../../development/writing-conventions.md)）书写。

## Alternatives

- **在 V1 代码中顺带实现 `shadow_settled_at` 重开 API、B11 单一代表通道或 `merge_existing` 自动归档旧终稿**：放弃。`#4529`、`#4600`、`#4601`、`#4602`、`#4266` 均已于 2026-12-30 加挂 `v1-frozen` 标签归入 `#4689` Tier 2 冻结区，禁止继续向 V1 扩展功能；同源结构问题由 V2 Go Agent 与 `#4678` 交付桶根治，本轮只在 SOP 中如实写明 V1 现行边界与升级路径，不编造不存在的 API。
- **把模式切换文档同步门禁写入已 Accepted 的 `ADR-0062`**：放弃。修改已 Accepted ADR 需要独立修订裁决，而该纪律对所有运行模式切换批次通用（含即将推进的 V2 切量），写入 `repository-workflow.md` 与 `batch-planning.md` 激活清单复用面更广且符合现有 ADR-0058 治理承载。
- **直接删除 `unisoc-stability-result-collect` 中的 `CURRENT` 流程**：放弃。历史存量展锐 PlanRun（`partition_mode.mode = 'CURRENT'` 或无模式记录）仍以 `CURRENT` 语义留存，降级为 §3 并在 §1 经 `partition_mode` 强制分流可避免误用，同时不丢失存量兜底指引。

## Verification

- 按 `docs/development/writing-conventions.md` §5 逐句核对全部新写与改动内容（推荐术语、强度词、SOP 一步一动作与警告前置）。
- 在隔离 worktree 运行 `tests/test_center_storage_families_single_source.py`、`tools/dev/check_governance_surface.py --check --base origin/main`、`tools/dev/check-internal-ip-leak.py --check`、`tools/dev/check_invariant_diff.py --base origin/main` 与 `tools/dev/ai_work.py --self-test`（具体命令与输出见 PR 正文）。

## Revisit

- 当 V2 Go `UNISOCCollector`（`#4724` / `#4734`）与 `#4678` 交付桶完成生产全量切量并执行 `#4689` Tier 2 退役时，需重新评估并切换 `unisoc-stability-result-collect` 至 V2 交付入口，同时退役本文同步的 V1 `DEDUP_FIRST` / B11 与 `CURRENT` 旧链章节，并核销关单 `#4529`。
