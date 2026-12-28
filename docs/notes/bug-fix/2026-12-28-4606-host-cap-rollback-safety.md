# #4606 主机能力回滚安全闭环（B17-U1 空端口 fail-closed、改前快照捕获与回滚摘要回写）

Status: implemented
Class: bug-fix

关联来源单：`#4606`（#4 + #5 附 P3）、`#4611`（第二梯队独立单元 `T2-5a`）。
相关前置记录：[`2026-12-19-b17-usbnet-policy-validation-and-rollback-sync.md`](./2026-12-19-b17-usbnet-policy-validation-and-rollback-sync.md)（PR `#4542`）。

## Decision

针对 `#4606` 审计确认的 3 处主机能力回滚状态机/参数缺陷及 1 处 Ansible 未注册变量残留，在 [`backend/services/host_capabilities.py`](../../../backend/services/host_capabilities.py) 与 [`tools/ansible/playbooks/converge_host_capabilities.yml`](../../../tools/ansible/playbooks/converge_host_capabilities.yml) 做最小根因收口（不拆分大文件、不触碰 V1 `stp_agent_priv.py` 或前端）：

1. **回滚启用态 `allowed_usb_ports` fail-closed（`prepare_capability_converge`）**：
   - 当 `action == "rollback"` 且 `usbnet_enabled=True` 时，必须对快照内的 `allowed_usb_ports` 做类型检查与 `_normalize_usb_ports` 规范化；若有效端口为空（例如历史 B17-U1 迁移回填主机 `allowed_usb_ports=None` 经 `capture_rollback_snapshot` 产出的 `[]`），直接返回 `ok=False`、`code="MISSING_POLICY"`、`http_status=422`、`missing_items=["allowed_usb_ports"]`，在生成 Ansible 临时文件前即阻断，杜绝下发 `agent_usbnet_allowed_usb_ports=[]` 触发 `stp-agent-priv.parse_usbnet_conf()` 拒启；同步校验启用态 `usbnet_max_devices`（`1..32`）与 `rollback_snapshot is None`（409 `NO_ROLLBACK_SNAPSHOT`）。
   - 当 `usbnet_enabled=False` 时，回滚正常走关闭路径，不要求非空 `allowed_usb_ports`。
2. **修复 `enabled(A) → enabled(B)` 回滚快照捕获时机（`upsert_host_capability_policy` + `_mark_policies_in_progress`）**：
   - 在 `upsert_host_capability_policy` 覆写已有 `policy.*` 之前，当目标摘要发生实质变更（`target_digest != policy.current_digest`）、策略处于已收敛生效态（`ready` 且心跳已上报，或 `disabled_by_policy` 且心跳未上报，且 `policy.target_digest` 未漂离 `policy.current_digest`）、且尚未为当前 `policy.current_digest` 捕获快照时，立即捕获并持久化真实的改前快照 `A`（同时在 `capture_rollback_snapshot` 中对 `egress_profiles` 使用 `copy.deepcopy` 避免嵌套字典别名污染）。
   - `_mark_policies_in_progress` 在 `action == "converge"` 路径检测到 `policy.rollback_snapshot` 已匹配当前 `policy.current_digest`（`previous_digest == policy.current_digest`）时保留该改前快照，不再以新目标 `B` 覆写旧快照 `A`；未收敛前的连续 `PUT`（`A → PUT B → PUT C → converge`）同样保留 `A`，而无变更 `PUT(A)` 不会冲掉既有回滚快照。
3. **修复回滚成功回调的 `current_digest` 回写（`_persist_capability_run_outcome`）**：
   - 回滚成功时改为 `policy.current_digest = snap.get("previous_digest")`，不再误写为快照 JSON 自身的哈希 `policy.rollback_snapshot_digest`。
4. **移除未注册 Ansible 变量（`converge_host_capabilities.yml`）**：
   - 在选择性重启任务（`Restart agent service only when capability configuration changed`）的 `when` 条件中移除从未在 playbook 或 `priv_wrapper.yml` 中注册的 `agent_priv_wrapper_copy.changed`。

## Alternatives

- **在回滚启用态 `allowed_usb_ports` 为空时回退借用当前 DB 中的 `policy.allowed_usb_ports`**：弃——历史 B17-U1 回填主机 DB 中本就为 `None`，且若管理员后续填入过新端口集合 `B`，借用当前策略字段会导致回滚静默恢复 `B` 而非真实历史配置，违背 fail-closed 原则。
- **把改前快照移到独立表或拆分 `host_capabilities.py`**：弃——需新增迁移或扩大重构半径，违背 `T2-5a` 聚焦最小缺陷收口与 `#4611` 现行范围约束（大文件结构收敛继续由 `#4606` 另择机单立）。
- **在 `priv_wrapper.yml` 中补注册 `agent_priv_wrapper_copy`**：弃——超出本单元独占 scope，且 `stp-agent-priv` 为按次拉起的 CLI 提权包装器而非常驻在 Agent 进程内的模块，更新二进制本身不需要重启 Agent 服务。

## Verification

- 新增无 DB 纯逻辑反例单测 [`tests/test_4606_host_capability_rollback_safety.py`](../../../tests/test_4606_host_capability_rollback_safety.py)（6 个用例，覆盖 B17-U1 空端口 fail-closed 与非列表/坏端口/缺快照分支、disabled 回滚放行并对拍 `stp_agent_priv.parse_usbnet_conf`、`enabled(A) → PUT enabled(B) → PUT enabled(C) → converge → rollback` + no-op PUT + 新一轮收敛后更新、`enabled(A) → disabled` 与 `disabled → enabled(B)` 快照生命周期、回滚回调 `current_digest == previous_digest` 覆盖 `usb_net` 启停与 `flash`、以及 `converge_host_capabilities.yml` 移除 `agent_priv_wrapper_copy` 且重启条件 `.changed` 变量全部已注册）。
- 扩展隔离 PG 服务单测 [`backend/tests/services/test_b17_u2_host_capabilities.py`](../../../backend/tests/services/test_b17_u2_host_capabilities.py)（新增 B17-U1 回填行 fail-closed / disabled 放行、`enabled(A) → PUT enabled(B) → converge → rollback → heartbeat` 端到端闭环及 Ansible 重启条件变量守卫）。
- 实跑结果（2026-12-28，全部经 `./scripts/project_python.sh` + `scripts/run_pytest.py` 且 `unset TEST_DATABASE_URL` 走 testcontainers 隔离 PG）：
  - `env -i PATH="$PATH" PYTHONPATH=. ./scripts/project_python.sh scripts/run_pytest.py tests/test_4606_host_capability_rollback_safety.py tests/test_t1_5b_precheck_and_capability_safety.py -q`：`10 passed in 0.64s`；
  - `TESTING=1 JWT_SECRET_KEY=ci-test-secret-key DATABASE_URL=postgresql+psycopg://postgres:postgres@localhost:5432/stability_test ./scripts/project_python.sh scripts/run_pytest.py tests/test_4606_host_capability_rollback_safety.py -q`：`6 passed in 0.63s`；
  - `TESTING=1 JWT_SECRET_KEY=test-secret ./scripts/project_python.sh scripts/run_pytest.py backend/tests/services/test_b17_u2_host_capabilities.py -q`：`20 passed in 8.88s`；
  - `TESTING=1 JWT_SECRET_KEY=test-secret ./scripts/project_python.sh scripts/run_pytest.py backend/tests/api/test_b17_u2_host_capabilities_api.py -q`：`12 passed in 10.26s`；
  - `./scripts/project_python.sh scripts/run_gates.py check:quick`：`schema-at-head`（WARN 跳过，无 `DATABASE_URL`）、`env-inventory`、`ruff`、`eslint`、`tsc` 通过，止于 `knip`（本机主检出共享 `frontend/node_modules` 缺少 `openapi-typescript`，本 PR 零前端改动）；对其余全部 Python/治理门禁逐项实跑——`compileall`、`layering`、`orphan-models`、`gov-surface`、`ai-work`、`god-files`、`inner-imports`、`tool-contract-fixture`、`tool-manifest`、`transitions`、`proto-drift`、`sync-db-ratchet`、`invariant-diff`、`ip-leak`、`pollution`、`export_openapi.py --check --require-live`（跳过 `--require-ts`，由 CI `lint` 强检）全部通过。

## Revisit

- 本 PR 合入并随控制面部署生效后，需结合 `T2-5b`（前端 `#4606 #5`）与后续 V1→Go priv 切量清零及 `host_capabilities.py` 结构拆分，统一核销 `#4606`（本 PR 仅 `Refs #4606, #4611`，不关闭 `#4606`）。
- 现网如仍存在历史 B17-U1 回填且尚未配置 `allowed_usb_ports` 的主机，在回滚至启用态前应先在主机能力策略中显式配置物理 USB 端口白名单并收敛。
