# Agent Note: Unisoc BSL `NV_LTE` / `NV_NR` Calibration Merge (`v1.0.13`) & Fastboot NV Structure Guard (`v1.0.11`)

## Decision

- Implement DLoader-equivalent `NVBackup` merge in `backend/agent/scripts/flash_firmware_unisoc_bsl/flash_firmware_unisoc_bsl.py` (`v1.0.13`, `flash_nv_merge=True` default):
  - Back up the device's `NV_LTE` (`l_fixnv1_a`) / `NV_NR` (`nr_downloadnv_a`) partition before flashing (via `adb root` binary-safe `dd`+`pull`, falling back to `spd_dump read_part` + `reset` when `adb` has no root).
  - Parse `<NVBackup>` items from the PAC XML (`*.xml`, mapping `0xFFFFFFFF` `"Calibration"` -> `0x2` and `"TD_Calibration"` -> `0x516` per `DLoader_R1.19.1901` `Calibration.cpp`), validate `0x4e56` / `0xFFFF` NV structure, copy matching calibration items into the target PAC `nvitem.bin` (with a fresh 4-byte timestamp stamp), and fail-closed on any calibration length/version mismatch before touching flash.
  - Pass the merged file via `write_part` while keeping unmerged `l_fixnv*` / `nr_downloadnv*` / `nr_fixnv*` strictly blocked by `is_protected_partition`.
- Add `_check_nv_structure_compat` preflight guard in `backend/agent/scripts/flash_firmware_unisoc/flash_firmware_unisoc.py` (`v1.0.11`): since `fastboot` cannot `read_part`, fail-closed before `adb reboot bootloader` if target `nvitem.bin` changes any NV item length relative to the device.
- Update `tools/dev/stage_firmware_manifest.py` so newly staged `profiles.unisoc_bsl` manifests include `*nvitem*.bin` and `*.xml`.
- Register `flash_firmware_unisoc_bsl@1.0.13` and `flash_firmware_unisoc@1.0.11` in `tool_manifest.json`.

## Alternatives

1. **Invoke `DLoader_R1.19.1901` directly instead of `spd_dump`**: Rejected; `DLoader` is a 2019 32-bit binary requiring `/dev/ttyUSB*` (`sprd_usb` kernel module) without `--usb-port` physical port binding or modern `super_trimmed` support. Extracting its exact `NVBackup` / `XCheckNVStruct` / `Calibration` rules into `flash_firmware_unisoc_bsl.py` preserves `spd_dump` port-level isolation.
2. **Only block cross-NV-structure upgrades**: Insufficient long-term; BSL `read_part` + `nv_merge` + `write_part` enables seamless upgrades across NV schema changes (such as P525AAN `261219V510` shrinking NV 2595 from `9016` to `4508` bytes).

## Verification

- Extracted `XCheckNVStruct`, `XPreserveNVItem`, `GSMCaliPreserve`, `XTDCaliPreserve`, and `LTECaliPreserve` from `/mnt/stp-aee/packages/dloader/DLoader_R1.19.1901/Bin/sprd_dloader/DLoader` (unstripped ELF with DWARF `debug_info`).
- Verified `nv_merge` prototype against `0008NX26CH000052` (`172.21.15.18`) `l_fixnv1_a` and `P525AAN-HONOR-16-261219V510` `qogirl6_pubcp_exLNA_customer_nvitem.bin`: `45/47` backup items preserved (`NV 0x2`, `NV 0x9c4`, etc. byte-identical), NV 2595 updated from `9016` to `4508`.
- `venv/bin/python scripts/run_pytest.py backend/agent/tests/test_flash_firmware_unisoc_bsl.py backend/agent/tests/test_firmware_manifest_b10_u1.py -q`: `123 passed in 38.29s`.
- `venv/bin/python tools/dev/check_script_packages.py`: passed (`57` families).
- `venv/bin/python tools/dev/check_tool_manifest.py --base origin/main`: passed (`append-only`).

## Revisit

- After PR merge, publish `flash_firmware_unisoc_bsl@1.0.13` and `flash_firmware_unisoc@1.0.11` to `/mnt/stp-aee/packages`, run `POST /api/v1/scripts/scan`, and verify `script-presence/refresh` across Unisoc hosts; then re-flash `0008NX26CH000052` (`172.21.15.18`) to confirm end-to-end recovery from the `LTE_Calibration_NV.c:527` crash loop.
