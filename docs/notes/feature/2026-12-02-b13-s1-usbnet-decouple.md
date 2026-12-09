# B13 S1: USB-Net Pool Decoupling, Manual/Job Ownership & Pre-Flash Clear

Status: implemented
Class: feature

- **关联单**：Refs #4212

## Decision
- Decoupled `usb_net` from mandatory `ResourcePool` selection while preserving `wifi` pool constraints:
  - Added Alembic migration `b13s1a2b3c4d5` (`device_network_session.resource_pool_id` nullable, new `ck_device_network_session_pool_by_type`, updated `ck_device_network_session_lease_binding` & `ck_device_network_session_source_fields` allowing leaseless/TTL-less `source='manual', resource_type='usb_net'` rows with non-null `generation >= 1`, plus `pre_flash_cleared` release reason).
  - Updated `plan_wifi.py`, `plan_dispatcher_core.py`, `plan_dispatcher_sync.py`, `admission_pump.py`, `precheck/scripts.py`, and `api/routes/plans.py` so `setup_network` (`usb_net` / default direct) executes without `network_pool_id`, checks per-host `usb_net` capability and cumulative `usbnet_max_devices` cap, freezes `teardown_network` in `plan_snapshot.auto_teardown_network` for precheck script verification, and auto-appends `teardown_network(mode='disarm')` for Plan-opened `source='job'` `usb_net` jobs without requiring manual teardown configuration on Plan save.
  - Added ownership arbitration between `source='manual', status='ACTIVE', resource_type='usb_net'` and Plans: compatible/no-network Plans admit, reuse, and preserve the manual connection; incompatible (`wifi`-only) Plans block; flash Plans trigger `RELEASING` (`pre_flash_cleared`) and defer claim until `RELEASED`.
  - Updated `network_supply.py` (`reserve_manual_usbnet_session_sync`, `finalize_manual_usbnet_enable_sync`, nullable pool/lease compatibility) and `network_return.py` (`require_idle_device` / `DEVICE_IN_USE`, heartbeat outerjoin for leaseless manual releases, ADR-0061 debt creation on unconfirmed leaseless release).

## Alternatives
- Creating a fake global `usb_net` default pool: rejected because USB topology is strictly determined by host port/capability and pools add unnecessary operator CRUD.
- Holding a 4-hour `MAINTENANCE` lease on manually enabled USB-Net: rejected because it prevents reusing manual USB-Net across compatible Plans.

## Verification
- Targeted pytest suites in `.wt/feat-b13-s1-usbnet-decouple`:
  - `test_b13_u1_network_supply.py`, `test_b13_u2_network_return.py`, `test_precheck_scripts.py`, `test_plan_dispatcher_device_validation.py`, `test_b13_s1_usbnet_decouple.py`.
- Alembic empty-DB upgrade/downgrade and repo static/lint gates.

## Revisit
- Legacy `enable_manual_network_supply_sync(..., resource_pool_id)` remains compatible during S1–S2 until S3 removes standalone `usb_net` pool creation and the standalone manual modal from UI workflows.
