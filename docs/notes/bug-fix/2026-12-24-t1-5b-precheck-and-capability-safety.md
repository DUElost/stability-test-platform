# #4611 T1-5b：批量热更新预检真源对齐 + 主机能力安全止血

Status: implemented
Class: bug-fix

## Decision

按 #4611 v1.1（`issuecomment-7938970017` T1-5b）与 #4605 §1 / #4606 #1–#2 执行纯后端最小止血（不改前端、不做 `host_capabilities.py` 结构拆分）：

1. **#4605 §1（`host_inventory_query.precheck_hosts_for_hot_update`）**：在线判定改用全仓统一真源 `effective_host_status(host)`（候选筛选与 skipped 分类两处同口径），心跳缺失/超时但 DB 仍存 `ONLINE` 的主机不再误判为 `eligible`；供网会话查询去掉 `source.in_(MANUAL_BLOCKING_SESSION_SOURCES)` 过滤，拦截全源未释放会话（含 `source="job"` 的 `ACTIVE`/`RELEASING`/`RELEASE_FAILED` 残留），与 `host_upgrade_gate.begin_host_upgrade` / ADR-0071 v1.1 §4.2 对齐。响应字段 `manual_session_count` 与 `reason="manual_network_session"` 保持不变以兼容既有 API schema/前端枚举。
2. **#4606-1（`usbnet_host_probe.inspect_usbnet_host_state`）**：`STP_USBNET_DISABLED` 分支补 `if os.geteuid() != 0 and priv_run_dir_exists` fail-closed（`probe_failed / priv_run_dir_unreadable_nonroot`），与下方 `missing_conf`（L565）守卫一致；非 root 不能因读不到 `/run/stp-agent-priv` 就把 disabled 主机判为 `idle / disabled_clean`。
3. **#4606-2（`host_capabilities` 临时文件与收敛态）**：
   - `_build_ansible_inventory_file` / `_build_extra_vars_file` 写文件失败即自清理；`prepare_capability_converge` 在创建 inventory 后若 extra vars 构建抛异常，清理已创建的含明文 SSH 密码临时文件（`_unlink_quietly`）。
   - `start_capability_runconsole` 把 `cleanup` 提前到 DB 标记之前，标记阶段任何异常（含 `_mark_policies_in_progress` 的 DB commit 异常）都先 `cleanup()` 再抛出。
   - 标记前用 `_capture_policy_progress_snapshot` 捕获目标策略行原态（含新建行标记为 `None`）；`RunConsole.start` 抛 `RunKeyBusyError` / `RunConsoleError`（及 wrapper 初始化/其他启动异常）时由 `_restore_policy_progress_snapshot` 恢复原字段或删除本次新建行，`convergence_stage` 不再滞留 `in_progress`。

## Alternatives

- **只改 `precheck` 的 skipped 文案、保留裸 `host.status` 用于候选查询**：否决。候选查询漏掉心跳超时主机后仍会进入 jobs/sessions 聚合，且两处口径分裂会再次漂移；候选筛选与最终分类必须同用 `effective_host_status`。
- **新增独立 `job_network_session` reason 让前端区分任务源会话**：否决。`HostHotUpdatePrecheckSkippedOut.reason` 是枚举契约，新增取值需同步 schema 与前端（超出 T1-5b 纯后端边界）；最小止血保持 `manual_network_session` 并让计数覆盖全源，语义修正与前端拆分留原单。
- **`RunConsole.start` 失败时只把 `convergence_stage` 改成固定 `failed`**：否决。失败前可能已有 `ready`/`pending_verify` 或其他在跑会话的 `in_progress`，固定值会覆盖真实前态；按字段快照恢复才能不制造新的假状态。
- **清临时文件只在 `cleanup` 外层加 `try/finally` 到函数返回**：否决。`prep` 返回后文件所有权已移交调用方，异常路径跨越 `start_capability_runconsole` 的多次 DB/进程调用；必须在 `prepare` 内部处理构建中途异常，并在 `start` 的标记/启动失败分支显式收口。

## Verification

- 新增无 DB 回归单测 `tests/test_t1_5b_precheck_and_capability_safety.py`（4 例）：非 root 含残留 `usbnet-bindings.json` 的 disabled 主机 fail-closed（对照 root 仍 `residual_detected`）；`_build_extra_vars_file` 异常清理含明文密码 inventory 临时文件；`_mark_policies_in_progress` 抛异常必调 `cleanup`；`RunConsole.start` 失败恢复既有策略行原态并删除新建行。修复前该文件 4 failed，修复后 4 passed。
- DB 回归：`backend/tests/api/test_hosts.py::TestHostHotUpdatePrecheckBatch` 增补心跳超时（DB 仍 `ONLINE`）判 `offline` 与 `source="job"` `RELEASE_FAILED` 会话判 `manual_network_session`；`backend/tests/services/test_b17_u2_host_capabilities.py` 将非 root disabled + `priv_run_dir` 存在的旧 `idle` 断言改为 `probe_failed / priv_run_dir_unreadable_nonroot`，并新增真实 DB 的策略行恢复/新建行删除用例。
- 实跑命令与结果见 PR 正文（`tests/` 全量、受影响 `backend/tests/` 与 `check:quick` 均通过；required CI 为 pending）。

## Revisit

- 预检 `not_installed` 分支在真源对齐后对「有效在线」主机不可达：缺失心跳主机统一按 `effective_host_status` 判 `offline`，原 API 测试的 `h_noinst` 夹具已改按 `offline` 断言；若产品上需要区分「曾在线但未安装 Agent」，需另定 `derive_agent_installed` 语义。
- `#4605` §2 前端 4 项（>500 分片、`retired` 计数、`Retry-After` 合并、旧客户端死代码）与 `#4606` 余项（egress 已由 #4636 U4 收敛、历史回填回滚、抽屉 409、大文件拆分）保留原单，用 `Refs` 留痕不提前关闭。
- 本 PR 仅控制面代码；合入不等于生效，须按 #4611 激活流程部署控制面。
