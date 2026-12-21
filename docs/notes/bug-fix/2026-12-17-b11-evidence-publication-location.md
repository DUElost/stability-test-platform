# B11 接通 B8 EvidencePublication 证据定位与分组代表择优

Status: implemented
Class: bug-fix

## Decision

修复 B8（ADR-0062 `DEDUP_FIRST`）与 B11（`jira/handoff`）之间的两处集成断层：

1. **优先读取 `EvidencePublication(VERIFIED)` 台账**（`backend/services/jira_handoff_identity.py`）：
   - 按 ADR-0062 D8/D9 与 `backend/services/evidence_publication.py` 契约，`DEDUP_FIRST` 下 Agent 上传代表到 `evidence/{root}_{folder}/{SN}/{entry}` 时只回执 `evidence_publication.destination_rel_path`，绝不回写 `DeviceLogEvent.remote_path`（该列保留给 HddSpill 溢出语义）。
   - `collect_handoff_identity()` 现以单次批量查询加载选中分区的 `EvidencePublication(state="VERIFIED")` 记录，`_pick_evidence_location()` 按 `VERIFIED EvidencePublication → DLE.remote_path → DLE.local_path` 顺序解析 `evidence_location` 与 `evidence_tier`；`PENDING` / `RETRYING` / `FAILED` 发布记录不作为可用中心证据。
2. **问题分组内优先选择中心已有证据的代表成员**（`backend/services/jira_handoff_builder.py`）：
   - `DEDUP_FIRST` 每个问题仅上传 1 份代表，而 `-dedup_org` 在跨发生归并时可能把未上传的 `local` 成员记为 `representative_row`。
   - 新增 `_select_group_representative()`：在遵循既有规则（`mixed` 仅在 `current` 成员内选取、不选 `baseline`）的前提下，优先选择 `EVIDENCE_TIER_RANK` 最高的成员（`evidence > devices > local > none`），同级保持原默认代表，确保 B 段 `export_handoff_bundle()` 命中中心已校验且含 `.DEC` 的代表目录。

## Alternatives

- **方案甲（在 `evidence_publication.record_agent_receipt` 中回写 `DLE.remote_path`）**：否决。直接破坏 `evidence_publication.py` 与 `evidence_uploader.py` 明确声明的「`DLE.remote_path` 保留给 HddSpill 溢出补扫读取」不变量，且无法覆盖已历史归档的 `EvidencePublication` 行。
- **方案乙（仅修 `jira_handoff_identity.py` 而不调分组代表选择）**：否决。多发生归并时只要 `-dedup_org` 的 `representative_row` 未落在 B8 选中的那条 DLE 上，B 段导出仍会因代表落点为 `local` 而 422 失败。

## Verification

- 离线 + 隔离 PostgreSQL 回归测试：`scripts/run_pytest.py backend/tests/services/test_jira_handoff_evidence_publication.py backend/tests/services/test_jira_handoff_b11_u1.py backend/tests/services/test_jira_handoff_b11_u3_export.py backend/tests/api/test_jira_handoff_api.py -q`
- 仓级静态门禁：`scripts/run_gates.py check:quick`

## Revisit

- 生产开启 MTK `DEDUP_FIRST` 后，在首批真实 `DEDUP_FIRST` PlanRun 上验证 B11 A 段 `evidence_tier=="evidence"` 与 B 段零 `aee_extract` 补解导出到 15.4。
