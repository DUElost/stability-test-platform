# flash_firmware adb_reboot 先过 OOBE 再版本核验

Status: implemented
Class: feature

## Decision

在 `flash_firmware@1.4.8` 中，把 `trigger_mode=adb_reboot` 的刷后锁内顺序改成与
`vbus_cycle` 一致：重枚举 → boot 稳定 → 跳过 OOBE → 版本核验。OOBE 未收敛则本步骤
失败且不调用版本核验。新增参数 `oobe_timeout_seconds`（缺省 60，范围 1..3600）。
`vbus_cycle` 路径与 ADR-0063 D3 既有顺序不变。

## Alternatives

1. 仅在 Plan 层把 `oobe_skip` 排到独立「版本核验」步骤之前——否决：adb 路径的版本核验
   仍在 `flash_firmware` 内、持主机锁期间执行，Plan 步骤无法插入该临界区。
2. `adb_reboot` 关闭 `verify_version`，另加核验脚本——否决：扩大脚本面与 Plan 模板，
   且与 vbus 锁内核验口径分叉。
3. 原地改 1.4.7——否决：已发布版本不可变（ADR-0051）。

## Verification

- 单测：`test_adb_reboot_post_flash_order_oobe_before_verify`、
  `test_adb_reboot_oobe_failure_skips_verify`、
  `test_adb_reboot_rejects_oobe_timeout_out_of_range`，以及更新后的
  `test_default_path_never_touches_usb_power`。
- `python tools/dev/check_script_packages.py --register flash_firmware 1.4.8` 后
  `check_script_packages` / `check_tool_manifest --base origin/main` 绿。

## Revisit

合入并 `--publish` + `POST /scripts/scan` 后，引用 `flash_firmware` 的刷机 Plan 须按
`script-versioning.md` 重指到 1.4.8（或接受仍走旧序的 pinned 版本）。若生产仍保留
Plan 内 `oobe_skip`，与脚本内跳过为幂等叠加，可择机评估是否从模板去掉重复步骤。
