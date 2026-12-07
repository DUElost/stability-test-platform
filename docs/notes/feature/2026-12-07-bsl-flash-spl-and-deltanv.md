# Agent Note: Unisoc BSL Flash `splloader` (`spl_a`) & `*_deltanv*` Support (`v1.0.12`)

Status: implemented
Class: feature

## Decision

- Update `backend/agent/scripts/flash_firmware_unisoc_bsl/flash_firmware_unisoc_bsl.py` to support flashing `splloader` (`spl_a`, selecting `SPLLoaderUFS` or `SPLLoaderEMMC` from `/proc/cmdline` `sprdboot.flash` / `ro.boot.boot_devices`) and `*_deltanv*` (`Modem_LTE_DELTANV` / `Modem_NR_DELTANV`) by default, aligning with Windows ResearchDownload's default `.pac` scheme.
- Add `flash_spl` (`"auto"|"always"|"never"`, default `"auto"`, comparing `head -c <size> /dev/block/by-name/spl_a | sha256sum` before overwriting without pre-erasing `splloader`) and `flash_deltanv` (default `True`, overriding `plan.json` `preserve: true` for `*_deltanv*` entries), plus `fallback_fw_dir` lookup for pre-existing sealed NFS manifests whose `profiles.unisoc_bsl` cache does not yet contain `u-boot-spl-16k-*.bin` / `*_deltanv.bin`.
- Update `tools/dev/stage_firmware_manifest.py` so newly staged `profiles.unisoc_bsl` manifests include `SPLLoaderUFS`, `SPLLoaderEMMC`, and `Modem_*_DELTANV`.
- Keep `prodnv`, `calinv`, `miscdata`, `persist`, `*_fixnv*`, `*_runtimenv*`, `nr_factorynv`, and `nr_downloadnv*` strictly protected.
- Register `flash_firmware_unisoc_bsl@1.0.12` in `tool_manifest.json`.

## Alternatives

1. **Keep `splloader` and `l_deltanv_a` skipped and require Windows manual flashing**: Rejected; 72-hour controlled A/B testing on `172.21.x.x` (`rfhw.id=41008`, `MLY-LX2-16-261130****TMP`) showed 2/2 unmodified controls reproduced `layer1_adx_dsp.c:675` (`LTEDSP: unknown LTE DSP`) within ~10 hours, while 0/2 `spl_a`-updated devices reproduced over 73–87 hours.
2. **Pre-erase `splloader` before `write_part splloader`**: Rejected; direct `write_part splloader` avoids leaving the device without a valid SPL on mid-flash USB drop and avoids `SPRD4:AutoD` `LIBUSB_ERROR_IO` observed when `erase_part splloader` was included.

## Verification

- Real-device 72h A/B experiment on `172.21.x.x` (`0008NX26****8052` / `0008NX26****7975` vs `0008NX26****8006` / `0008NX26****8013`).
- `venv/bin/python scripts/run_pytest.py backend/agent/tests/test_flash_firmware_unisoc_bsl.py backend/agent/tests/test_firmware_manifest_b10_u1.py -q`: `119 passed in 38.42s`.
- `venv/bin/python tools/dev/check_script_packages.py`: passed (`56` families match `tool_manifest.json`).
- `venv/bin/python tools/dev/check_tool_manifest.py --base origin/main`: passed (`append-only`).
- `venv/bin/python -m ruff check` (via `scripts/run_gates.py check:quick`): passed (`env-inventory` and `ruff` green; `eslint` skipped in worktree without `frontend/node_modules`, no frontend files touched).

## Revisit

- After PR merge, publish `flash_firmware_unisoc_bsl@1.0.12` to `/mnt/stp-aee/packages`, run `POST /api/v1/scripts/scan`, and verify `script-presence/refresh` across Unisoc hosts per `script-version-lifecycle` SOP.
