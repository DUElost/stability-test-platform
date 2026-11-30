# B12 U6：刷机脚本临界区握手 + 模板/manifest/协议（#4206 / ADR-0065）

Status: implemented
Class: feature

## Decision

1. 三套刷机脚本发新版本并声明 `critical_section_guard`：
   `flash_firmware_unisoc_bsl@1.0.11`、`flash_firmware_unisoc@1.0.8`、
   `flash_firmware@1.4.5`；`min_critical_section_seconds=300`，
   `default_max_critical_section_seconds` 分别为 3600 / 1800 / 3600。
2. **不得**把 `atomic_commit` 写入 `requires_agent_capabilities`（保持
   `firmware_cache_v1`），由 U5 注入 `STP_CRITICAL_SECTION_REQUIRED=1` 区分严格护盾
   与旧 Agent 降级（D5.6）。
3. 三套刷机入口内联临界区握手：REQUIRED=1 时 lazy 导入
   `agent.critical_section.script_client_request_enter`（fallback
   `backend.agent...`）做阻塞 `enter`；`exit` 用纯 stdlib `AF_UNIX` 发
   `op=exit`。无 REQUIRED 时 no-op。**不**附带 sibling `_critical_section_client.py`，
   **不**用 `__file__`/`sys.path` import_bootstrap（避免越界改
   `resource_anchor_contract.json`）。`enter` 落在主机锁之后、首次不可逆写入之前；
   成功校验后 best-effort `exit`，不得倒打已成功烧写。
4. 模板 `flash_unisoc_bsl.json` / `flash_unisoc.json` pin 新版本，并给刷机步骤与
   `oobe_skip` 标注同一 `atomic_group=flash_delivery`；前置检查保持在组外；
   `oobe_skip` 不设 `skip_satisfies_delivery`。
5. `docs/design/07-execution-protocol.md` 增补 §10（ADR-0059 强度词与执行者）。
6. 首轮复核返修（#4206 v2.1 裁定）：三套脚本发起 `enter` 时不得上报
   `step_timeout_seconds`（省略或传 `None`），控制面从冻结 `plan_snapshot`
   成员的 `timeout_seconds` 权威取数；§10.2 第 7–8 条同步该约束。U6 测试
   删除两处死断言，新增真实流级顺序守卫（lock → enter → 首次硬件写入 →
   exit；deny 零写入；`dry_run` 不 enter）并断言 enter 帧该字段为 `None`；
   三个未合入新版本的 manifest sha 已按返修后族树重登记，历史条目未改。

## Alternatives

- 仅做 BSL + MTK、后置 unisoc：与 #4206 v2.0 Q1 推荐三套全量不一致，放弃。
- 把 `atomic_commit` 写入 `requires_agent_capabilities`：会拦死未升级旧 Agent，违背 D5.6。
- 用 stdout 协议发 `critical_section=exit`：与已合入 U5 UDS `op=exit`/`ack` 实装不一致；
  本单元按 U5 实装对齐（见 PR 偏离说明）。
- 与在途 B13-U4（#4267）合并同一 `flash_firmware@1.4.5`：版本号冲突；本单元按方案占用
  `1.4.5`，B13 需改走 `1.4.6`。

## Verification

- `pytest tests/test_check_resource_anchors.py` → 锚面仍为 A01..A28
- `pytest backend/agent/tests/test_flash_firmware*.py` +
  `test_flash_critical_section_u6_4206.py` + template pin/budget/stages
- `check_script_packages.py` / `check_tool_manifest.py --base origin/main` → OK
- `scripts/run_gates.py check:quick` → OK（16 gates）
- 返修轮：指定清单 581 passed（stages 用本机隔离 PG 库，其余直跑）；
  变异自检 M7（unisoc 恢复上报 `step_timeout_seconds`）与 M1（BSL enter
  挪到 `run_spd_dump` 之后）均被新流级测试打红，还原后全绿。

## Revisit

- 激活前按 script-version-lifecycle `--publish` + scan + 预热；不得在本 Draft PR 内执行。
- B13-U4 #4267 若仍登记 `flash_firmware@1.4.5`，必须 rebase 到 `1.4.6`（或等待本单元合入后重登记）。
- 若实机冒烟发现 `min_critical_section_seconds=300` 过紧/过松，用新脚本版本调整，不得原地改已发布条目。
