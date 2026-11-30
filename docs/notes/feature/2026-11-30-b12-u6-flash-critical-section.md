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
3. 各脚本包内 `_critical_section_client.py` 实现 UDS `\n` 定界 `enter`/`exit`：
   REQUIRED=1 时 fail-closed；否则 no-op。`enter` 落在主机锁之后、首次不可逆写入之前；
   成功校验后 best-effort `exit`，不得倒打已成功烧写。入口脚本在 sibling import 前把
   `dirname(abspath(__file__))` 插入 `sys.path`（`import_bootstrap` A29–A31），使
   `spec_from_file_location` 存量测试也能导入。
4. 模板 `flash_unisoc_bsl.json` / `flash_unisoc.json` pin 新版本，并给刷机步骤与
   `oobe_skip` 标注同一 `atomic_group=flash_delivery`；前置检查保持在组外；
   `oobe_skip` 不设 `skip_satisfies_delivery`。
5. `docs/design/07-execution-protocol.md` 增补 §10（ADR-0059 强度词与执行者）。

## Alternatives

- 仅做 BSL + MTK、后置 unisoc：与 #4206 v2.0 Q1 推荐三套全量不一致，放弃。
- 把 `atomic_commit` 写入 `requires_agent_capabilities`：会拦死未升级旧 Agent，违背 D5.6。
- 用 stdout 协议发 `critical_section=exit`：与已合入 U5 UDS `op=exit`/`ack` 实装不一致；
  本单元按 U5 实装对齐（见 PR 偏离说明）。
- 与在途 B13-U4（#4267）合并同一 `flash_firmware@1.4.5`：版本号冲突；本单元按方案占用
  `1.4.5`，B13 需改走 `1.4.6`。

## Verification

- `pytest backend/agent/tests/test_flash_firmware*.py` +
  `test_flash_critical_section_u6_4206.py` + template pin/budget/stages → 526 passed
  （含 `test_flash_firmware_progress` / `test_flash_firmware_v*` 收集期不再
  `ModuleNotFoundError: _critical_section_client`）
- `check_script_packages.py` / `check_tool_manifest.py --base origin/main` /
  `check_resource_anchors.py --base origin/main` → OK
- `scripts/run_gates.py check:quick` → OK（16 gates）

## Revisit

- 激活前按 script-version-lifecycle `--publish` + scan + 预热；不得在本 Draft PR 内执行。
- B13-U4 #4267 若仍登记 `flash_firmware@1.4.5`，必须 rebase 到 `1.4.6`（或等待本单元合入后重登记）。
- 若实机冒烟发现 `min_critical_section_seconds=300` 过紧/过松，用新脚本版本调整，不得原地改已发布条目。
