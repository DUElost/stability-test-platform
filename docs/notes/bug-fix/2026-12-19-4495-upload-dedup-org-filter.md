# 2026-12-19 — Fix `#4495`: Prefer `*_dedup_org_*.xls` in `collect_upload_event_dir_names` & Scope Targeted Scan Uploads

Status: implemented
Class: bug-fix

- **Issue**: `#4495`
- **Branch**: `fix/4495-upload-dedup-org`

## Decision

1. **Per-`(host, platform)` preference for `*_dedup_org_*.xls` in `collect_upload_event_dir_names()`** (`backend/services/dedup_extract.py`):
   - Group `scan_result_xls` rows by `(host_id, platform)` via `_select_upload_scan_artifacts()`.
   - When a partition has at least one existing, non-empty `*_dedup_org_*.xls` file, exclude raw undeduplicated `*_org.xls` files for that partition so `UPLOAD_PENDING` only targets per-host deduplicated representatives.
   - When a partition has no usable `*_dedup_org_*.xls` (e.g. UNISOC `Scan-Result-GT` or legacy hosts emitting only `*_org.xls`, or a 0-byte broken dedup file), fall back to the partition's existing rows unchanged.
2. **Targeted host scoping and opt-in `skip_upload_mark` on scan follow-ups** (`backend/tasks/saq_tasks.py`, `backend/services/dedup_scan.py`, `backend/api/routes/dedup.py`):
   - `scan_task(..., target_host_ids=...)` forwards `target_host_ids` into `upload_task`, which restricts both `collect_upload_event_dir_names(..., target_host_ids=...)` and the `UPDATE device_log_event ... WHERE host_id IN (...)` statement to the requested host subset.
   - Add `skip_upload_mark: bool = Query(default=False)` to `POST /api/v1/plan-runs/{run_id}/dedup/scan` and `scan_task` (with distinct `:noupload` SAQ key suffix); when `True`, `scan_task` skips enqueuing `upload_task` and records a round-scoped `upload_mark` watermark (`marked=0, skipped=True`) so downstream `merge_task` does not stall waiting for `_wait_for_upload_mark`.

## Alternatives

- **Register `*_dedup_org_*.xls` under a separate `artifact_type`**: rejected as unnecessary schema/consumer churn; multiple existing readers (`scan_completeness`, `legacy_report_scope`, artifact download) expect `scan_result_xls`. Filtering at `collect_upload_event_dir_names()` is minimal, backward-compatible, and immediately protects existing PlanRuns already running in production (`CURRENT` mode).
- **Drop `upload_task` entirely in `CURRENT` mode**: rejected because `CURRENT` mode still relies on `EventUploader` to push selected representative events to `/mnt/stp-log/devices/{run}/` for `extract_task`.
- **Wait for full `STP_DEDUP_FIRST_ENABLED` cutover**: rejected because active large MTK PlanRuns (e.g. P535AA 5D runs ending soon) run in `CURRENT` mode today and would otherwise trigger another 80× `UPLOAD_PENDING` storm upon completion.

## Verification

- Targeted pytest suite via memory-capped `scripts/run_pytest.py` (with `unset TEST_DATABASE_URL` so `conftest` uses isolated testcontainers Postgres):
  - `backend/tests/services/test_dedup_extract.py`
  - `backend/tests/tasks/test_saq_scan_pipeline.py`
  - `backend/tests/tasks/test_b8_g6_upload_mark.py`
  - `backend/tests/api/test_dedup_scan_endpoints.py`
- Static & quick gate suite: `.venv/bin/python scripts/run_gates.py check:quick` + Python 3.11 syntax check via `ruff` / `compileall`.

## Revisit

- Once MTK and UNISOC partitions are 100% migrated to `DEDUP_FIRST` (ADR-0062) and legacy `CURRENT` `upload_task` is retired, `_select_upload_scan_artifacts()` and `skip_upload_mark` can be removed together with legacy `upload_task`.
