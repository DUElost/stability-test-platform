# 稳定性测试业务重构的开发参照

Status: implemented
Class: process

## Decision

在[平台级 PRD §1.1](../../prd/00-platform-overview.md)记录 Owner 确认的产品目标、V2 的范围和 8.31 预演边界，
从[文档地图](../../DOC-MAP.md)直接进入。把实测、工程判断与候选指标放入[日期评估](../../reviews/STP_BUSINESS_ASSESSMENT_2026-12-12.md)。
这次只更新文档，沿用现行 ADR 和批次，不改变验收门槛或部署状态。

## Alternatives

把目标只放在 V2 总纲里，会遗漏可以独立改善的选机、补测和交付体验。
把代码偏差和 GitHub 统计都写进长期 PRD，会让历史读数混入当前产品要求。

## Verification

对照 [ADR-0068](../../adr/ADR-0068-specialty-segment-evidence.md)、[ADR-0079](../../adr/ADR-0079-frontend-specialty-view-slots.md)
和[独立预演指南](../../../deploy/staging-v2/README.md)核对示例与环境边界。
在 `85edc42d4` 的隔离 PostgreSQL 16 容器复测段级证据，独立断言 4 项失败、2 项通过，适用范围见评估 §3。
文档验证覆盖 `tests/test_doc_search.py`、现行与历史分层检索、相对链接和 `check:quick`。

## Revisit

若 Owner 调整目标或预演进入下一阶段，更新 PRD 并引用新的决策依据。
当计数、报告归属或归还路径变化时，对照原样例重新取证，把新结果留在对应批次。
