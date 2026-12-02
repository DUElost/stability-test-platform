# Agent Note：ADR-0063 v1.5 — vbus 允许关闭版本核验（#4339）

Status: implemented
Class: feature

## Decision

- `verify_version` 缺省保持 true；步骤参数可以显式设为 false。
- `flash_firmware` 不得因 `verify_version=false` 拒绝 `vbus_cycle`；关闭时成功判据为写包成功 → 开机到 ADB → 跳过 OOBE，并记录 `skipped_reason`。
- `verify_version=true` 且 route 无目标版本时，仍在取锁前失败。
- 以新版本 `1.4.9` 登记（ADR-0051）；修订 ADR-0063 D3 第 3/5/14 条与 §5.2、参数文档。

## Alternatives

- 仅在有 `firmware_dir` 时允许关闭：否决——Owner 要求的是「必要情况下」通用出口，不是绑定某一路由形态。
- 继续硬拒绝、靠改 manifest 字符串对齐业务显示：否决——与「最终显示版本未定」场景矛盾，且不能先验证刷写本身。

## Verification

- `pytest backend/agent/tests/test_flash_firmware_v140.py -k 'verify_version or happy_path or requires_target'`
- `python tools/dev/check_script_packages.py --register flash_firmware 1.4.9`
- `python tools/dev/check_script_packages.py` 与 `check_tool_manifest.py --base origin/main`

## Revisit

- 若关闭核验后误刷率上升，收紧为：仅 admin / 显式 note 才允许 false，或要求 `firmware_dir` 同时存在。
