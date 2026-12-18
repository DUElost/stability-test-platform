# Agent Note: Unisoc ADB Fastboot `flash_deltanv`（`flash_firmware_unisoc@1.0.9`）

Status: implemented
Class: feature

## Decision

- Add `flash_deltanv` (default `true`) to `flash_firmware_unisoc` so ADB/fastboot
  flashes `Modem_*_DELTANV` / `*_deltanv*` even when `plan.json` marks them
  `preserve`, matching BSL `flash_firmware_unisoc_bsl@1.0.12`.
- Keep other preserve families (`prodnv`, `persist`, `*_fixnv*`, `userdata`, …)
  skipped; `flash_deltanv=false` restores the pre-1.0.9 skip for DELTANV.
- Pin `flash_deltanv: true` in `backend/schemas/pipeline_templates/flash_unisoc.json`.
- Register `flash_firmware_unisoc@1.0.9` in `tool_manifest.json` (append-only).

## Alternatives

1. **Change `plan.json` preserve flags on staged firmware**: Rejected; staged
   firmware trees are immutable publish units, and other consumers may still need
   preserve semantics.
2. **Default `flash_deltanv=false` and only set it on Plan #428**: Rejected;
   BSL already defaults true after the P525 Modem Assert A/B; ADB default false
   would keep silent drift between the two Unisoc flash families.
3. **Rely on BSL for locked units only**: Incomplete for the unlocked ADB fleet
   that already skipped DELTANV under `1.0.8`.

## Verification

- `scripts/run_pytest.py backend/agent/tests/test_flash_firmware_unisoc.py -q`
- `tools/dev/check_script_packages.py --register flash_firmware_unisoc 1.0.9`
- `tools/dev/check_script_packages.py` and
  `tools/dev/check_tool_manifest.py --base origin/main`

## Revisit

- After merge: `--publish` to `/mnt/stp-aee/packages`, `POST /api/v1/scripts/scan`,
  retarget Plan #428 (and any ADB Unisoc flash Plans that must write DELTANV) to
  `1.0.9`, then reflash units that were written with `1.0.8` if modem parity with
  BSL is required. Flashing-lock units still cannot use the ADB path.
