# B12 U6：刷机脚本临界区握手 + 模板/manifest/协议（#4206 / ADR-0065）

Status: implemented
Class: feature

## Decision

1. 三套刷机脚本发新版本并声明 `critical_section_guard`：
   `flash_firmware_unisoc_bsl@1.0.11`、`flash_firmware_unisoc@1.0.8`、
   `flash_firmware@1.4.7`（见下方「偏离说明」第 3 条）；`min_critical_section_seconds=300`，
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
7. 第 2 轮复核返修（PR #4269 issuecomment-7280484341，不扩 U6 文件集）：
   - B3：`flash_firmware.py` 将 `_gate_other_mtk` + `_persist_gated_ports` 后移至
     `_cs_request_enter` 成功之后（deny / UDS 断连零 sysfs `authorized` 与
     状态文件改写）；`flash_firmware_unisoc.py` 将 `mode="adb"` 的 `ensure_root`
     （`adb root`）后移至 `_cs_request_enter` 成功之后；`flash_firmware_unisoc_bsl.py`
     经核验 enter 前已只读；
   - B6：三套脚本 `_cs_request_exit` 内将 `conn = None` 初始化、`socket.socket`
     与 `settimeout` 全部纳入 `try ... except OSError`，打印 stderr warning
     且不抛异常；`flash_firmware.py` 全部 4 处 `_settle_lock()` 外包
     `try ... finally`，确保任何 exit 异常均不跳过锁结算与门控恢复；
   - 协议对齐：`docs/design/07-execution-protocol.md` §10.2(2) 将响应校验执行者
     对齐为「脚本侧客户端」；
   - 基线与版本：已 rebase 至最新 `origin/main`（合入 Monkey 三项登记与 #4267 B13-U4
     `flash_firmware@1.4.6`），零改 `tool_manifest.json` 既有条目（保留 `1.4.6` 原位与 sha），
     `flash_firmware` 顺延登记为 `1.4.7`，仅重算 U6 三个未合入新版本的 `package_sha256`。

### 偏离说明

1. `exit` 线协议：设计文稿早期曾写 stdout `critical_section=exit`；按已合入 U5
   `backend/agent/critical_section.py` 实装对齐，U6 统一采用纯 stdlib `AF_UNIX`
   发送 `{"op": "exit", "request_id": ...}` 并等待 `ack`。
2. `flash_firmware` 版本号顺延至 `1.4.7`（原返修指示为 `1.4.5`）：#4206 v2.1 原约定
   B12-U6 占 `1.4.5`、B13-U4（#4267）让位 `1.4.6`；但在本轮 rebase 期间，#4267 已于
   2026-12-01 09:53 CST 先行合入 `origin/main`（`705432949`）并固化 `1.4.6` 为既有不可变
   条目（append-only 门禁禁止在 `1.4.6` 之前插入 `1.4.5` 或修改 `1.4.6`，且
   `check_script_packages` 强制要求族树重建 sha 等于 `version_key` 最新条目）。为保持
   与最新 `origin/main` 零冲突、零改 `tool_manifest.json` 既有条目并使两项门禁全绿，
   本分支保留 `1.4.6` 原样并将 B12-U6 合并后的版本顺延登记为 `flash_firmware@1.4.7`。
3. 跨单元契约回退（U6 原范围不扩文件集，以下三项根因位于已合入 U4/U5 文件，
   已在本机隔离 PG16 与非 mock 执行器下实证复现并记录回退证据，留待 U4/U5 跟进）：
   - **C11.3 / B1**（`backend/agent/pipeline_engine.py:2220`，U5）：真实
     `PipelineEngine._run_lifecycle_steps` + `OperationScheduler()` 在混合 Plan
     （`atomic_group=flash_delivery` + `patrol` + `teardown_disarm`）普通
     `abort`（`cancel(force=False)`）下，`init` 排干阶段放行了组内 `oobe_skip`，
     但 `_execute_step` 第 2220 行未豁免 `self._atomic_drain_active()` 下的组内
     步骤，将其误判为 `not_executed:lease_lost`，导致 `atomic_group_completed=False`；
     U6 已在 `test_flash_critical_section_u6_4206.py` 补充非 mock
     `test_c11_3_real_execute_step_reproduces_u5_oobe_skip_abort_contract`
     （`@pytest.mark.xfail(strict=False)`）固定复现证据；
   - **B4**（`backend/services/agent_completion.py:53,584`，U4）：隔离 PG16 实证
     `complete_agent_job(..., status="ABORTED", update={"atomic_group_completed": True, "atomic_group_evidence": {}})`
     在缺交付证据时仍将 `flash_integrity` 屏障从 `open` 推进为 `closed/discharged`；
   - **B5**（`backend/services/finishing_guard.py:550-564` U4 +
     `backend/agent/pipeline_engine.py:2349` U5）：U6 脚本在 `enter` 帧已始终不上报
     `step_timeout_seconds`（`None`）；但控制面 `pre_register_atomic_commit_sync` 仍以
     `if step_timeout_seconds is not None:` 采纳调用方覆盖、且缺失 `step_key` 时
     退回成员列表索引 `0`，同时 `pipeline_engine.py:2349` 未将 `step_key` 写入
     脚本子进程环境。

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
- 第 2 轮返修（rebase 至 `origin/main` `5eae49d6f` 后，本机隔离 PG16
  `stability_test` + 6 GiB cgroup runner）：
  - `tools/dev/check_tool_manifest.py --self-test` & `--base origin/main` → OK
    （62 族 / 334 版本条目，相对 `origin/main` append-only）；
  - `tools/dev/check_script_packages.py --self-test` & `--check` → OK（55 个族树等价）；
  - Agent / Flash / Anchor 套件（`test_flash_critical_section_u6_4206.py` +
    `test_b12_u5_critical_section_4206.py` + `test_finishing_guard_u1_4206.py` +
    `test_flash_firmware*.py` + `tests/test_check_resource_anchors.py`）→
    `591 passed, 1 xfailed`（`xfail` 为 U5 `pipeline_engine.py:2220` C11.3
    非 mock 复现用例）；
  - 后端隔离 PG16 与 B13-U4 套件（`test_b13_u4_usb_net.py` +
    `test_pipeline_templates_stages.py` + 全量 `*_4206.py`
    服务/调度/集成测试）→ `80 passed`；
  - `STP_GATE_BASE_REF=origin/main .venv/bin/python scripts/run_gates.py check:quick`
    → `[OK] check:quick (16 gates)`。
- CI 返修（rebase 至 `origin/main` `164c9d91e`）：Unisoc `adb root` 流级用例改用
  `_patch_advancing_clock` 推进假时钟；C11.3 复现用例从
  `backend.agent.operation_scheduler` 导入 `OperationScheduler`。脚本树未改，
  manifest sha 未动。`pytest tests/test_agent_clock_stub_guard_3202.py
  tests/test_cross_package_import_symbols.py
  backend/agent/tests/test_flash_critical_section_u6_4206.py` →
  `50 passed, 1 xfailed`；`check_script_packages.py` /
  `check_tool_manifest.py --base origin/main` / `check:quick` → OK。

## Revisit

- 激活前按 script-version-lifecycle `--publish` + scan + 预热；不得在本 Draft PR 内执行。
- B13-U4 #4267 若仍登记 `flash_firmware@1.4.5`，必须 rebase 到 `1.4.6`（或等待本单元合入后重登记）。
- 若实机冒烟发现 `min_critical_section_seconds=300` 过紧/过松，用新脚本版本调整，不得原地改已发布条目。
