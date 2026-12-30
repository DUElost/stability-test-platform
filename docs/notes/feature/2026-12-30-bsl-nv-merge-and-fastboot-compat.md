# Agent Note: Unisoc BSL Calibration NV Merge (v1.0.13) & Fastboot NV Structure Guard (v1.0.11)

Status: implemented
Class: feature

## Decision

- In `flash_firmware_unisoc_bsl@1.0.13` (family tree `backend/agent/scripts/flash_firmware_unisoc_bsl/`), add optional-by-default calibration NV merge (`flash_nv_merge=true`) that mirrors DLoader's `<NVBackup>` rules while keeping unmerged `*fixnv*` / `nr_downloadnv*` writes blocked by `is_protected_partition`:
  - Collect a single NV merge target (`NV_LTE` / `NV_NR` or `NV_COMM*` flush types) from `images/plan.json`. Plans with more than one NV merge target are explicitly rejected in `_load_flash_spec` before device access locks.
  - Resolve XML and target PAC `nvitem.bin` from the local cache `images/` first, falling back to the source `images/` directory (`fw_dir` in `run()` is `images_dir`). Existing sealed BSL caches whose `unisoc_bsl` profile lacks `*.xml` / `*nvitem*.bin` therefore still find them in source `images/` without re-staging. XML selection requires a unique `.xml` containing `<NVBackup>` in that directory (ignoring non-NV XMLs; ambiguous or missing XML fails closed).
  - Pure read-only preflight (XML uniqueness, PAC NV existence/readability, non-empty `<NVBackup>` ID list, partition `size`) runs **before** `critical_section_enter` so static file errors reject without a pointless enter/exit. Device NV backup and merge run **after** `critical_section_enter` grant (and host lock / download-port gate), because both the `adb root` transition and the `spd_dump` fallback (`reboot autodloader`, `read_part`, `reset`) have hardware side effects. `enter` denial performs zero backup or flash operations.
  - Backup path: `adb root` -> bounded `get-state` wait -> retry `dd` -> `pull`; fallback `spd_dump read_part` reads the partition's byte size from PAC XML `<Partition size>` (MiB units, e.g. `l_fixnv1_a` = 2 MiB, `nr_downloadnv_a` = 35 MiB; fallback minimum 32 MiB aligned to PAC NV size when absent/dynamic), avoiding fixed 2 MiB truncation of large NR NV partitions.
  - Merge validates NV structure (strip `VN\x00\x00` flash header if present, bounds check, `0xFFFF` terminator), maps `0xFFFFFFFF` `Calibration` -> `0x2` and `TD_Calibration` -> `0x516`, checks calibration version words and item lengths, and fails closed if `backup_ids` is empty, `copied == 0`, or any copied item mismatches in length/version. The merged file is passed to `build_spd_dump_args(..., merged_nv=...)` and its temp directory lives until `run_spd_dump` finishes.
  - `tools/dev/stage_firmware_manifest.py` adds the plan's NV image(s) and `images/*.xml` to newly staged `unisoc_bsl` profiles so future sealed caches are self-contained; existing sealed caches need no re-staging.
- In `flash_firmware_unisoc@1.0.11` (family tree `backend/agent/scripts/flash_firmware_unisoc/`), add `_check_nv_structure_compat` preflight guard:
  - Inspect only NV entries/partitions that `_planned_partitions()` will actually write; `preserve=true` NV entries skipped by fastboot are not read or blocked.
  - In `mode="adb"` after `ensure_root` and before `adb reboot bootloader`, read device NV via `dev.run(...)` (`dd` + `pull`, using `Cmd.exe` internally). Any `dd`/`pull` non-zero rc, missing/empty output, or NV parse error (truncation, zero entry, missing `0xFFFF`, empty item set) raises `RuntimeError` (fail-closed, never `continue`).
  - Compare full NV item key sets and lengths against the target PAC image resolved by `image_for()` (local cache `images/` with source fallback); item additions, removals, or length changes raise `RuntimeError`. Recovery temp files are cleaned best-effort without masking the original error.
  - In `mode="fastboot"` recovery, if the plan would write NV entries without `preserve`, refuse fail-closed (cannot read device NV via adb while already in bootloader); if NV entries are preserved/skipped, proceed.
- Version pin governance: register both versions in `tool_manifest.json` without bumping pipeline template pins before production activation; keep `1.0.10` / `1.0.11` template pins via `EXCEPTIONS` with explicit deletion conditions until `--publish` + `scripts/scan` activation completes.

## Alternatives

1. **Invoke `DLoader` directly instead of extracting `<NVBackup>` rules into `spd_dump` flow**: Rejected; legacy `DLoader` requires `/dev/ttyUSB*` (`sprd_usb` kernel module), lacks `--usb-port` physical port binding and modern `super_trimmed` support. Extracting its backup/merge rules preserves `spd_dump` port-level isolation and existing critical-section integration.
2. **Bump pipeline template pins to 1.0.13 / 1.0.11 in the same PR**: Rejected; templates validate against DB active rows, so pinning unactivated script versions would make new Plans from those templates fail prepare with 422. `EXCEPTIONS` + post-activation pin catch-up is the established flow.
3. **Support multiple NV merge targets in one BSL run**: Deferred; `merged_nv` in `build_spd_dump_args` is single-target and current target plans (P525AA `NV_LTE`, P532AA `NV_NR`) each carry exactly one NV target. Explicit rejection avoids silently flashing an unmerged second NV partition.
4. **Only block cross-schema upgrades with length mismatches on common IDs**: Insufficient — item additions/removals or unreadable/truncated NV would slip through. Full key-set + length comparison with strict parser and adb failure fail-closed closes that gap.

## Verification

- Real firmware layout and binary checks (read-only against site firmware tree, generalized identifiers):
  - Existing sealed `unisoc_bsl` staging manifests omit XML/nvitem (`32` / `29` files), but `run()`'s `fw_dir` is source `<version>/images`, so XML and PAC NV fallback paths resolve to existing files there.
  - PAC XMLs parse with 47 `<NVBackup>` IDs (P525AAN, including `0x2` and `0x516`) and 981 IDs (P532AA). P532AA `QogirN5_..._nvitem.bin` is 25,822,624 bytes with `<Partition size="35">`; truncating it to 2 MiB reproduces `ValueError: truncated NV item 0x17f5`, confirming why partition-sized `read_part` is required.
  - Prototype merge on target P525AA device NV + V510 PAC `nvitem.bin` preserved calibration items (45/47 matched items copied, including `0x2`) and updated NV 2595 from 9016 to 4508 bytes.
- Unit and flow tests (`scripts/run_pytest.py` under cgroup memory guard):
  - Pure merge tests: XML parsing/`0xFFFFFFFF` mapping, calibration length/version mismatch rejection, empty `backup_ids` / `copied=0` fail-closed, unique-`<NVBackup>` XML selection and ambiguity rejection, XML `size` MiB-to-byte parsing.
  - BSL `run()` integration tests: old sealed cache (local `images/` missing XML/nvitem) resolves fallback from source `images/`; event order is lock -> enter -> backup -> write -> exit and `enter` denial performs zero backup/write; `spd_dump` fallback uses XML partition byte length (`0x2300000` for 35 MiB) in `read_part`; merged temp file is passed to `write_part` (not raw PAC NV) and cleaned up; multi-NV plan rejected; missing XML and empty `<NVBackup>` reject before `enter` (events == `["lock"]`).
  - Test clocks: BSL tests that avoid real sleeps use `_patch_advancing_clock` (advances fake `time`, `monotonic`, `monotonic_ns` on `sleep`) rather than no-op sleep stubs, satisfying root guard `tests/test_agent_clock_stub_guard_3202.py` with zero new entries in `_ADVANCING_CLOCK_DEBT`.
  - Fastboot guard tests: real `Cmd` executable path (no `adb_bin` attribute error), `dd`/`pull` rc!=0 and invalid NV binary fail-closed, key-set additions/removals and length mismatch rejected, preserve=true NV entries not read, fastboot recovery mode rejects unprotected NV write but skips preserved NV, cleanup failure does not mask original mismatch error.
  - Repository gates and full-suite runs:
  - Root guards `tests/test_agent_clock_stub_guard_3202.py` (4 passed) and `tests/test_pipeline_template_script_pins_2865.py` (7 passed) pass locally via `scripts/run_pytest.py`.
  - Exact CI `pr-agent-tests` repo-level subset (`pytest tests/ -q` with CI's 5 `--ignore` files) against a disposable isolated `postgres:16` container on a random loopback port (destroyed afterwards; no production DB touched): `3285 passed, 20 skipped`, exit code 0 (includes the clock-stub guard).
  - BSL/manifest consumer agent suites (all agent test files referencing `flash_firmware_unisoc_bsl` or `tool_manifest`, plus clock guard and pin tests): `342 passed`.
  - `check_script_packages.py`, `check_tool_manifest.py --base <merge-base>` (PR diff append-only), governance S10 and `check-internal-ip-leak.py --check` pass.

## Revisit

- After PR merge and review pass, publish `flash_firmware_unisoc_bsl@1.0.13` and `flash_firmware_unisoc@1.0.11` to the site packages directory, run `POST /api/v1/scripts/scan`, verify `script-presence/refresh` across Unisoc hosts, then remove the two `EXCEPTIONS` entries and catch template pins up to `1.0.13` / `1.0.11` (updating `test_flash_critical_section_u6_4206.py` hardcoded pins in that same activation PR).
- Canary on target Unisoc models before fleet rollout: verify P525AA (LTE NV merge across schema change, previously stuck in `LTE_Calibration_NV.c:527` crash loop) and P532AA (`NV_NR` merge) — both adb-pull backup and forced non-root `spd_dump read_part` fallback — checking job-level success and post-flash boot, not only `plan_run.status`.
