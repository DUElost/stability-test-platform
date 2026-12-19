# B21 回归修复：将 `UNISOC_DEDUP_FIRST_V1` 移出 `HOST_CAPABILITIES`

Status: implemented
Class: bug-fix
Batch: B21 (#4529)
Refs: #4529, ADR-0062 v2.2, ADR-0071

## Decision

从 `backend/agent/contracts/capabilities.py` 的 `HOST_CAPABILITIES` 元组中移除 `UNISOC_DEDUP_FIRST_V1`，使其保持为 `(USB_NET, FLASH)`；`UNISOC_DEDUP_FIRST_V1` 仍作为 Agent 动态探测能力通过 `capabilities_for_host(..., unisoc_dedup_first_ready=...)` 随心跳上报，由控制面 `backend/services/agent_capabilities.py` 与准入逻辑正常消费。

根因：PR #4531（B21-U2）在新增 `UNISOC_DEDUP_FIRST_V1` 常量时将其误加入 `HOST_CAPABILITIES`。而 `HOST_CAPABILITIES` 是 ADR-0071 / B17 宿主声明式能力策略框架的专用枚举，所有在控制面遍历 `HOST_CAPABILITIES` 的入口（`GET /api/v1/hosts/{id}/capabilities`、`GET /api/v1/hosts` 列表能力投影、以及 `batch_hot_update --direct` 能力校验）都假定其中每一项均已在 `backend/services/host_capabilities.py` 注册了策略规格与收敛器；未注册项会触发 `CapabilityServiceError: Unknown host capability 'unisoc_dedup_first_v1'; registered=['flash', 'usb_net']`（HTTP 500 / 热更新脚本失败）。

## Alternatives

- **备选：在 `backend/services/host_capabilities.py` 为 `unisoc_dedup_first_v1` 注册空壳策略项**。拒绝：`unisoc_dedup_first_v1` 不具备宿主侧策略收敛、回滚或特权包装器语义（仅由运行期 `Scan-Result-GT` 工具版本与中心存储可写性决定），塞入 `host_capability_policy` 表与宿主管理 UI 属于语义越界，也会改变既有宿主列表能力矩阵契约。

## Verification

- 在隔离测试环境中运行此前于 PR #4535 `pr-backend-tests-informational` 全部失败的 7 个后端用例（`test_b17_u2_host_capabilities_api.py`、`test_hosts.py`、`test_hosts_b2_2_pagination_facets_496.py`、`test_batch_hot_update.py`），以及 `test_b21_unisoc_dedup_first.py`、`test_b17_u2_agent_capabilities.py`、`test_unisoc_offline_scan_dedup_first.py`，验证全部通过。
- 运行仓库门禁检查（`ruff`、`compileall`、`check-internal-ip-leak.py`、`check_governance_surface.py`、`check_invariant_diff.py`）。

## Revisit

若后续确需把展锐扫描工具包安装/回滚纳入 ADR-0071 声明式宿主能力治理，应先在 `backend/services/host_capabilities.py` 完成完整策略规格与收敛器实现，再同步扩展 `HOST_CAPABILITIES` 与对应 API/UI 投影契约。
