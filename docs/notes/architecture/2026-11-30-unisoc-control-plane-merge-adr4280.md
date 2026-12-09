# UNISOC 控制面 merge 废止 MTK `-merge_files_list`（ADR 修订，#4280）

Status: implemented
Class: architecture

## Decision

- ADR-0032 升 v1.2、ADR-0062 升 v2.1。二者是同一裁决（#4280，Owner 2026-11-30）的两个落点。
- 废止「UNISOC 控制面合并 = MTK `start_log_scan -merge_files_list`」：ADR-0032 的 D3「同一 merge 工具」、D7「控制面同一 `-merge_files_list`」、v0.8 §B3「同一工具成立」与 v0.9 R3 结论全部废止；B3 只保留为「MTK 工具能消费 15 列输入并产出 xls」的历史实测。
- 新规则（ADR-0032 D11 / ADR-0062 D6A）：控制面必须按平台选 merge 工具；MTK 继续 `STP_BACKEND_DEDUP_SCAN_*` 的 `-merge_files_list`，规则、命令与路径不变；UNISOC（含 `CURRENT` 分区）必须走受版本管理的 Scan-Result-GT 自有链，不得把 MTK 终表登记为 UNISOC 问题终表。
- `CURRENT` 的调用形态就此定死，不留待选：以已发布的 Scan-Result-GT 的 `scan_result.py -d` 产出与现行链兼容的 legacy merge xls。这是现网已发布的 Scan-Result-GT 唯一公开入口，也是 PlanRun 1750 跨机回放（619 → 37，Assert 1 条 / Count 572）实际使用的入口。
- 本 PR 是 ADR-only：不改 `backend/services/dedup/start_log_scan_merge.py` 与 `DedupMergeEngine`。现行单引擎代码自 ADR 生效起属于待实现批次收口的不合规存量；#4280 保持打开，不关闭。

## Alternatives

| 选项 | 为何不选 |
|---|---|
| `CURRENT` 改走 `stp.issue_match_request` / `stp.issue_match_result` | 该契约在 ADR-0062 D6 只约束 `DEDUP_FIRST` 的 S6 问题归并，依赖成员关系与发生映射输入；`CURRENT` 不产出 legacy merge xls 的已发布路径。记为后续切片，不阻塞废止落地 |
| 只废止表述、`CURRENT` 调用形态留待实现批次再选 | 会让废止本身含糊：实现批次仍可在 `-d` 与 `issue_match_*` 之间摇摆，等于没有关掉 ADR-0062 v2.0 留下的 `CURRENT` 问题 |
| 顺手改 MTK merge 让其保留 Assert | #4280 明确不做：不改 MTK 归并规则、命令与路径 |
| 本 PR 同时做引擎分流代码 | 引擎分流牵动工具解析键、版本校验载体对齐与 1750 对拍，属于新的实现批次（ADR-0058 形态），与 ADR-only 混在一个 PR 会让决策与实现互相绑架 |
| 改写 PlanRun 1750 已落盘终表或 Jira 表单生成 | #4280 明确不做；现场交付已另行处理，本 PR 不碰历史产物 |

## Verification

- 决策证据：#4280 的 PlanRun 1750 对照表（Scan-Result-GT 跨机 37 问题 / Assert 1·572 vs MTK 终表 12 问题 / Assert 0）。
- 文档一致性：`git diff` 逐处核对 ADR-0032（状态行、修订记录、D1/D3/D7/D10、B3 废止注、新增 D11、落地清单、Revisit）、ADR-0062（状态行、版本记录、§5 适用范围、新增 D6A、§7、§9.2 注、§10.10）、`docs/adr/README.md` 两行（含 M7 看板）、`docs/design/2026-semantic-ownership.md` 的 `center-storage-model` 行与变更记录，以及 `docs/design/2026-scan-upload-merge-contract.md` 的待切换注记；DOC-MAP 不逐条登记 ADR-0032/0062，无需改动。`python3 tools/dev/check_governance_surface.py --base origin/main` 通过。
- 本 PR 未改代码，未运行后端测试。`check:quick` 在本检出缺少 `.venv`（`scripts/project_python.sh` 报 UNVERIFIED、裸跑在 `schema-at-head` 因缺 `psycopg` 失败），记为 pending，由 required CI 兜底。

## Revisit

- 实现批次（另开，跟踪 #4280）：`DedupMergeEngine` / `get_control_plane_merge_engine(platform)` 按平台分流、UNISOC 工具解析键与版本身份/校验载体（`tool_manifest.json` 包登记 vs 工具 tag + `release.json`）对齐、`scan_result.py -d` 的控制面输入暂存与产物收割契约、PlanRun 1750 同类输入对拍（Assert 1 / 572）与 MTK 路径不变回归。合入前不得宣称已切换。
- 后续切片：`stp.issue_match_*` 扩展到 `CURRENT` 的 legacy xls 产出——触发条件是已发布的 Scan-Result-GT 提供该契约且 `CURRENT` 具备其所需输入；立项时必须写明与 D11 第 3 条的替代关系。
- 工具侧良性重启过滤随 automation-toolkit#36 发版接入，不在本决策射程内。
