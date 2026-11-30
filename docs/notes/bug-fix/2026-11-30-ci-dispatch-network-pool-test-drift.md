# 修复 `pr-backend-tests-informational`：dispatch 网络池 catch 测试漂移

Status: implemented
Class: bug-fix

## Decision

`#4228`（B13-U1）把 `execute_dispatch_plan_run` 的准入从 `require_active_wifi_pool`
换成 `require_network_pool_matches_plan`，错误文案也改为
`… not an active network resource pool`。同步更新
`test_dispatch_wifi_branch_extracts_message_from_dict_detail`：patch 目标改为
dispatch 模块内的 `require_network_pool_matches_plan`，期望文案与错误码对齐新路径。
本测仍只钉 dict `detail.message` → `RuntimeError` 的抽取语义，不回退旧 wrapper。

## Alternatives

- **改回 dispatch 调用旧 `require_active_wifi_pool`**：会破坏 B13 双键 / 统一网络供给
  语义，否决。
- **删掉本测**：会失去 ai_assistant catch #4 的直测钉，否决。

## Verification

- `scripts/run_pytest.py backend/tests/services/test_ai_assistant_domain_error_catches_3296.py -q`

## Revisit

- 若后续再改名 `require_network_pool_matches_plan` 或统一错误码枚举，本测 patch 目标与
  `NETWORK_POOL_INACTIVE` 需一并更新。
