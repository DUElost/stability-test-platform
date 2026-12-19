# 2026-12-19 — Optimize AEE Real-Time `bugreport` Export (`#4521`)

Status: implemented
Class: bug-fix

- **Issue**: `#4521`
- **Branch**: `fix/4521-bugreport-realtime`

## Decision

1. **Disable `bugreport` on baseline backlog & add freshness gate** (`backend/agent/aee/reconciler.py`, `backend/agent/aee/bugreport.py`, `backend/agent/aee/processor.py`):
   - `_run_baseline_snapshot()` sets `export_bugreport=False` on `baseline_cfg` so historical `db_history` backlog pulled at PlanRun start never triggers 60–120s live `adb bugreport`.
   - `export_bugreport_for_timestamp()` adds `max_event_age_seconds` (wired via `ProcessConfig.bugreport_max_event_age_seconds` from `STP_BUGREPORT_MAX_EVENT_AGE_SECONDS`, default `900s`; `0` disables). Events whose `now - event_ts` exceeds the threshold are skipped before directory creation or cooldown mutation and logged via `bugreport_stale_skipped`.
   - Successful exports log `event_age_s` for capture-latency observability.
2. **Capture `bugreport` before `mobilelog` and decouple concurrency slots** (`backend/agent/aee/processor.py`, `backend/agent/aee/extraction_slot.py`):
   - Release `host_extraction_slot` immediately after fast `.dbg` pull, verification, and `on_new_entry` finalization.
   - Run `export_bugreport_for_timestamp()` **before** `export_correlated_mobilelogs()` (which pulls 300–450 MiB), under a separate `host_bugreport_slot` (`STP_AEE_MAX_CONCURRENT_BUGREPORTS`, default `2`), then re-acquire `host_extraction_slot` only for HDD-heavy `mobilelog` pulls.
3. **Fine-grained cooldown with short device debounce** (`backend/agent/aee/bugreport.py`):
   - Narrow primary cooldown key from `serial` to `(serial, event_subtype, pkg_name)` so a single recurring crash (e.g. camera JE) no longer starves other packages on the same device.
   - Preserve a short per-device physical debounce (`STP_BUGREPORT_DEVICE_DEBOUNCE_SECONDS`, default `30s`; capped by `cooldown_seconds` and bypassed when `cooldown_seconds <= 0`) to prevent back-to-back `dumpstate` CPU spikes on one device.
4. **Atomic output eliminating empty `bugreport/` directories** (`backend/agent/aee/bugreport.py`):
   - Write `.partial` output inside `output_dir`, validate `st_size > 0` and ZIP magic header (`PK\x03\x04` / `PK\x05\x06`), and only create `bugreport/` right before `os.replace()`. Timeouts, failures, stale skips, and cooldown hits leave zero empty `bugreport/` directories.

## Alternatives

- **Run `adb bugreport` asynchronously in a separate detached thread**: rejected in Phase 1 because `JobSession` stop/drain semantics (`stop_event`), per-device ADB serialization, and `EventUploader` readiness invariants are simpler and safer when side exports stay within the per-job reconciler lifecycle while releasing `host_extraction_slot`.
- **Use full `zipfile.is_zipfile()` EOCD verification on every 50–100 MiB zip**: rejected for Phase 1 in favor of non-empty + 4-byte ZIP magic check (`PK\x03\x04` / `PK\x05\x06`), which avoids extra disk I/O and keeps existing lightweight test fixtures compatible while still rejecting 0-byte files and plain-text ADB error outputs.
- **Cross-device fingerprint deduplication / exemption (85ms `.dbg` probe)**: explicitly deferred to Phase 2 (`#4522`) because it requires control-plane / cross-host coordination design.

## Verification

- Clean-env full Agent test suite (`env -i PATH="$PATH" PYTHONPATH=. .venv/bin/python scripts/run_pytest.py backend/agent/tests/ -q`) plus `tests/test_agent_import_boundary.py`.
- Quick gate suite (`.venv/bin/python scripts/run_gates.py check:quick`, incl. `env-inventory`, `ruff`, `gov-surface`, `layering`, `openapi-drift`) + `ip-leak` + `invariant-diff` + Python 3.11 AST check (`python:3.11-slim`).

## Revisit

- When `#4522` (Phase 2 cross-device 85ms `.dbg` fingerprint + tiered exemption) lands, `export_bugreport_for_timestamp` can accept an explicit exemption decision ahead of `host_bugreport_slot` acquisition while retaining the Phase 1 freshness gate, slot isolation, and atomic directory guarantees as local safety rails.
