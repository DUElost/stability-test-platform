"""S0 basic closed-loop scenario: 5 Host x 10 Device six-stage + 4B log funnel + delivery freeze."""

from __future__ import annotations

import re
import time
from collections.abc import Mapping
from typing import Any

from ..stack import TwinStack

SCENARIO_NAME = "s0_six_stage_delivery"
SCENARIO_DESCRIPTION = (
    "Native V2 six-stage lifecycle (pre_test, test_launch, 4A monitor, 4B crash funnel, "
    "5A monkey disarm, 5B collect) + SeaweedFS representative upload + A-stage delivery freeze."
)

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_PROCESS_NAME = "MonkeyTest.sh"


def _select_crash_targets(stack: TwinStack) -> list[tuple[str, str, str]]:
    """Pick up to 2 MTK and 2 UNISOC devices across distinct hosts when available."""
    mtk_targets: list[tuple[str, str, str]] = []
    unisoc_targets: list[tuple[str, str, str]] = []
    used_mtk_hosts: set[str] = set()
    used_unisoc_hosts: set[str] = set()

    for h in stack.hosts:
        for dev in h.devices:
            plat = dev["platform"]
            serial = dev["serial"]
            if plat == "MTK" and len(mtk_targets) < 2 and h.host not in used_mtk_hosts:
                mtk_targets.append((h.host, serial, plat))
                used_mtk_hosts.add(h.host)
            elif plat == "UNISOC" and len(unisoc_targets) < 2 and h.host not in used_unisoc_hosts:
                unisoc_targets.append((h.host, serial, plat))
                used_unisoc_hosts.add(h.host)

    # Fallback if host count == 1 and we still want both platforms covered.
    for h in stack.hosts:
        for dev in h.devices:
            plat = dev["platform"]
            serial = dev["serial"]
            pair = (h.host, serial, plat)
            if plat == "MTK" and len(mtk_targets) < 2 and pair not in mtk_targets:
                mtk_targets.append(pair)
            elif plat == "UNISOC" and len(unisoc_targets) < 2 and pair not in unisoc_targets:
                unisoc_targets.append(pair)

    return mtk_targets + unisoc_targets


def _build_s0_steps() -> list[dict[str, Any]]:
    return [
        {
            "step_id": "pre-sync-time",
            "stage": "WORKFLOW_STAGE_PRE_TEST",
            "action": "builtin:sync_device_time",
            "params": {"max_drift_seconds": 300},
            "timeout_seconds": 30,
        },
        {
            "step_id": "pre-check-data",
            "stage": "WORKFLOW_STAGE_PRE_TEST",
            "action": "builtin:check_data_free",
            "params": {"min_free_mb": 1024},
            "timeout_seconds": 30,
        },
        {
            "step_id": "launch-monkey-probe",
            "stage": "WORKFLOW_STAGE_TEST_LAUNCH",
            "action": "builtin:probe_process",
            "params": {"process_name": _PROCESS_NAME},
            "timeout_seconds": 30,
        },
        {
            "step_id": "mon-boot",
            "stage": "WORKFLOW_STAGE_LOOP_4A_MONITOR",
            "action": "builtin:check_boot_completed",
            "interval_seconds": 3,
            "timeout_seconds": 15,
        },
        {
            "step_id": "mon-monkey-proc",
            "stage": "WORKFLOW_STAGE_LOOP_4A_MONITOR",
            "action": "builtin:probe_process",
            "params": {"process_name": _PROCESS_NAME},
            "interval_seconds": 3,
            "timeout_seconds": 15,
        },
        {
            "step_id": "disarm-monkey",
            "stage": "WORKFLOW_STAGE_POST_5A_DISARM",
            "action": "builtin:stop_process",
            "params": {
                "process_name": _PROCESS_NAME,
                "obligation_family": "monkey",
            },
            "timeout_seconds": 30,
        },
    ]


def run_s0(
    stack: TwinStack,
    *,
    stage4_duration_seconds: int = 12,
    completion_timeout_seconds: float = 150.0,
) -> dict[str, Any]:
    """Execute S0 closed-loop six-stage + 4B crash upload + delivery freeze on TwinStack."""
    assert stack.client is not None
    client = stack.client

    pg_before = stack.read_pg_stat_database()
    all_serials = [s for h in stack.hosts for s in h.serials]
    expected_devices = len(all_serials)
    if expected_devices <= 0:
        raise RuntimeError("S0 requires at least 1 virtual device")

    # 1) Spawn virtual MonkeyTest.sh on every virtual device before dispatch.
    for h in stack.hosts:
        for dev in h.devices:
            stack.control_virtual_adb(
                h.host,
                "spawn-process",
                dev["serial"],
                {
                    "name": _PROCESS_NAME,
                    "args": f"/bin/sh /data/local/tmp/{_PROCESS_NAME}",
                },
            )
    spawned_processes = stack.count_orphan_processes(process_name=_PROCESS_NAME)

    # 2) Exercise V2 read surfaces (catalog, devices, system health, fleet live-telemetry).
    catalog = client.get_trigger_catalog()
    sys_health = client.get_system_health()
    sample_hosts = [h.host for h in stack.hosts[: min(50, len(stack.hosts))]]
    fleet_tel = client.get_fleet_live_telemetry(host_ids=sample_hosts)

    # 3) Preview + atomic fingerprint dispatch.
    preview_body: dict[str, Any] = {
        "mode": "declarative",
        "specialty_key": stack.config.specialty_key,
        "project_id": stack.project_id,
        "serials": all_serials,
        "timeout_seconds": max(5, int(stage4_duration_seconds)),
        "steps": _build_s0_steps(),
    }
    preview = client.trigger_preview(preview_body)
    fatal_blockers = list(preview.get("fatal_blockers") or [])
    fingerprint = str(preview.get("confirmation_fingerprint") or "")
    if fatal_blockers or not fingerprint:
        raise RuntimeError(f"S0 trigger preview blocked: fatal_blockers={fatal_blockers}")

    dispatch_body = {
        **preview_body,
        "confirmation_fingerprint": fingerprint,
        "idempotency_key": f"s0-{stack.config.run_id}",
    }
    dispatch = client.trigger_dispatch(dispatch_body)
    plan_run_id = int(dispatch["plan_run_id"])

    # 4) Wait for Stage 3 LaunchReceipt on crash targets (guaranteeing 4B FreezeBaseline completed).
    crash_targets = _select_crash_targets(stack)
    crash_serials = {serial for _h, serial, _p in crash_targets}
    launch_deadline = time.monotonic() + min(60.0, completion_timeout_seconds)
    launched_targets: set[str] = set()
    while time.monotonic() < launch_deadline and not crash_serials.issubset(launched_targets):
        live = client.get_plan_run_live_state(plan_run_id)
        for job in live.get("jobs") or []:
            receipt = job.get("launch_receipt") or {}
            serial = str(job.get("device_serial") or "")
            if receipt.get("present") is True and serial in crash_serials:
                launched_targets.add(serial)
        if not crash_serials.issubset(launched_targets):
            time.sleep(0.4)

    # 5) Inject real MTK and UNISOC crashes via virtual-adb inject-crash.
    injected_records: list[dict[str, Any]] = []
    injected_platforms: set[str] = set()
    for host_id, serial, platform in crash_targets:
        if platform == "MTK":
            event_type = "NE"
            pkg_name = "com.stp.twin.s0.mtk"
        else:
            event_type = "JE"
            pkg_name = "com.stp.twin.s0.unisoc"
        stack.control_virtual_adb(
            host_id,
            "inject-crash",
            serial,
            {
                "event_type": event_type,
                "package": pkg_name,
                "count": 1,
                "burst_dir_files": 2,
                "payload_bytes": 256,
            },
        )
        injected_platforms.add(platform.lower())
        injected_records.append(
            {
                "host_id": host_id,
                "serial": serial,
                "platform": platform,
                "event_type": event_type,
                "package": pkg_name,
            }
        )
    expected_issue_groups = len(injected_platforms)

    # 6) Wait for all jobs terminal + PlanRun settled + 4B log stream & representative uploads converged.
    deadline = time.monotonic() + float(completion_timeout_seconds)
    live_state: dict[str, Any] = {}
    log_monitor: dict[str, Any] = {}
    projection: dict[str, Any] = {}
    while time.monotonic() < deadline:
        live_state = client.get_plan_run_live_state(plan_run_id)
        projection = client.get_delivery_projection(plan_run_id)
        exec_state = str(projection.get("execution_state") or "")
        log_state = str(projection.get("log_convergence_state") or "")
        delivery_state = str(projection.get("delivery_state") or "")
        if (
            exec_state == "SETTLED"
            and log_state in ("CONVERGED", "CONVERGED_WITH_GAPS")
            and delivery_state in ("READY", "PENDING_EXPORT", "EXPORTED")
        ):
            break
        time.sleep(0.5)

    log_monitor = client.get_plan_run_log_monitor(plan_run_id)
    projection = client.get_delivery_projection(plan_run_id)
    live_state = client.get_plan_run_live_state(plan_run_id)

    # 7) Inspect jobs, leases, debts, virtual-adb gaps, orphan processes, PG deadlocks & SeaweedFS objects.
    jobs = list(live_state.get("jobs") or [])
    completed_jobs = sum(1 for j in jobs if str(j.get("status") or "") == "COMPLETED")
    failed_jobs = sum(1 for j in jobs if str(j.get("status") or "") == "FAILED")
    aborted_jobs = sum(1 for j in jobs if str(j.get("status") or "") == "ABORTED")

    trigger_devices_after = client.get_all_trigger_devices(serials=all_serials)
    api_active_leases = sum(1 for d in trigger_devices_after if d.get("active_lease") is not None)
    pg_active_leases = int(
        stack.query_pg_scalar("SELECT COUNT(*) FROM device_leases WHERE status = 'ACTIVE'") or 0
    )
    open_return_debts = int(
        stack.query_pg_scalar("SELECT COUNT(*) FROM device_return_debt WHERE state = 'open'") or 0
    )

    mux_status = stack.virtual_adb_status()
    virtual_adb_gaps = int(mux_status.get("total_gaps") or 0)
    orphan_processes = stack.count_orphan_processes()

    pg_after = stack.read_pg_stat_database()
    pg_deadlocks = max(0, int(pg_after["deadlocks"]) - int(pg_before["deadlocks"]))

    issue_groups = list(log_monitor.get("issue_groups") or [])
    verified_representatives = 0
    seaweedfs_verified_objects = 0
    rep_summaries: list[dict[str, Any]] = []
    for grp in issue_groups:
        rep = grp.get("representative") if isinstance(grp.get("representative"), dict) else {}
        upload_state = str(rep.get("upload_state") or "")
        occ_key = str(rep.get("occurrence_key") or "")
        bucket = "stp-evidence"
        obj_key = str(rep.get("object_key") or rep.get("upload_object_key") or "")
        if not obj_key and occ_key:
            rows = stack.query_pg_rows(
                "SELECT upload_bucket, upload_object_key FROM v2_log_occurrence WHERE occurrence_key = %s",
                (occ_key,),
            )
            if rows:
                bucket = str(rows[0][0] or "stp-evidence")
                obj_key = str(rows[0][1] or "")
        s3_meta = stack.s3_stat_object(bucket, obj_key) if obj_key else None
        if upload_state == "VERIFIED":
            verified_representatives += 1
        if s3_meta is not None and int(s3_meta.get("size_bytes") or 0) > 0:
            seaweedfs_verified_objects += 1
        rep_summaries.append(
            {
                "platform": str(grp.get("platform") or ""),
                "issue_signature": str(grp.get("issue_signature") or ""),
                "occurrence_key": occ_key,
                "count": int(grp.get("count") or 0),
                "device_count": int(grp.get("device_count") or 0),
                "upload_state": upload_state,
                "zstd_verified": bool(rep.get("zstd_verified")),
                "object_key": obj_key,
                "s3_size_bytes": int(s3_meta["size_bytes"]) if s3_meta else 0,
            }
        )

    # 8) Freeze A-stage delivery package & validate manifest + slice artifacts.
    freeze_summary: dict[str, Any] = {
        "attempted": False,
        "package_id": "",
        "status": "",
        "manifest_sha256": "",
        "slice_count": 0,
        "slice_platforms": [],
        "artifacts_valid": False,
        "detail_verified": False,
        "exports_count": 0,
        "error": "",
    }
    if (
        str(projection.get("execution_state") or "") == "SETTLED"
        and str(projection.get("log_convergence_state") or "") == "CONVERGED"
    ):
        freeze_summary["attempted"] = True
        try:
            pkg = client.create_freeze_package(
                root_plan_run_id=plan_run_id,
                confirm_known_gaps=False,
            )
            package_id = str(pkg.get("package_id") or "")
            pkg_detail = client.get_freeze_package(package_id)
            exports = client.list_delivery_exports(package_id)
            slices = list(pkg_detail.get("slices") or [])
            artifacts_valid = bool(slices)
            slice_platforms: list[str] = []
            for sl in slices:
                slice_platforms.append(str(sl.get("platform") or ""))
                arts = sl.get("artifacts") if isinstance(sl.get("artifacts"), dict) else {}
                for art_key in ("preview_xls", "review_workbook"):
                    meta = arts.get(art_key) if isinstance(arts.get(art_key), dict) else {}
                    sha = str(meta.get("sha256") or "")
                    size = int(meta.get("size_bytes") or 0)
                    if not _SHA256_HEX_RE.fullmatch(sha) or size <= 0:
                        artifacts_valid = False
            freeze_summary.update(
                {
                    "package_id": package_id,
                    "status": str(pkg_detail.get("status") or ""),
                    "manifest_sha256": str(pkg_detail.get("manifest_sha256") or ""),
                    "slice_count": len(slices),
                    "slice_platforms": sorted(set(slice_platforms)),
                    "artifacts_valid": artifacts_valid,
                    "detail_verified": (
                        str(pkg_detail.get("manifest_sha256") or "")
                        == str(pkg.get("manifest_sha256") or "")
                        and _SHA256_HEX_RE.fullmatch(str(pkg_detail.get("manifest_sha256") or ""))
                        is not None
                    ),
                    "exports_count": len(exports),
                }
            )
        except Exception as exc:
            freeze_summary["error"] = str(exc)[:300]

    # 9) Verify /api/v1/plan-runs?limit=200 and /metrics endpoints are healthy.
    plan_runs_page = client.list_plan_runs_v1(limit=200)
    v1_plan_run_items = list(plan_runs_page.get("items") or [])
    v1_run_visible = any(int(item.get("id") or 0) == plan_run_id for item in v1_plan_run_items)
    metrics_text, metrics_ms = client.get_metrics()

    return {
        "scenario": SCENARIO_NAME,
        "gate_tier": stack.config.gate_tier,
        "plan_run_id": plan_run_id,
        "plan_run_status": str(live_state.get("status") or ""),
        "expected_devices": expected_devices,
        "spawned_processes": spawned_processes,
        "completed_jobs": completed_jobs,
        "failed_jobs": failed_jobs,
        "aborted_jobs": aborted_jobs,
        "launch_receipt_count": int(live_state.get("launch_receipt_count") or 0),
        "active_leases_after": max(api_active_leases, pg_active_leases),
        "api_active_leases_after": api_active_leases,
        "pg_active_leases_after": pg_active_leases,
        "open_return_debts": open_return_debts,
        "crashes_injected": len(injected_records),
        "expected_issue_groups": expected_issue_groups,
        "injected_platforms": sorted(injected_platforms),
        "injected_crashes": injected_records,
        "issue_groups_total": len(issue_groups),
        "verified_representatives": verified_representatives,
        "seaweedfs_verified_objects": seaweedfs_verified_objects,
        "representatives": rep_summaries,
        "delivery_projection": {
            "execution_state": str(projection.get("execution_state") or ""),
            "log_convergence_state": str(projection.get("log_convergence_state") or ""),
            "delivery_state": str(projection.get("delivery_state") or ""),
            "requires_gap_confirmation": bool(projection.get("requires_gap_confirmation", True)),
            "gaps_count": len(projection.get("gaps") or []),
            "gap_codes": sorted(
                str(g.get("code") or "") for g in (projection.get("gaps") or []) if isinstance(g, dict)
            ),
        },
        "freeze_package": freeze_summary,
        "virtual_adb": {
            "gaps": virtual_adb_gaps,
            "orphan_processes": orphan_processes,
            "total_hosts": int(mux_status.get("total_hosts") or 0),
            "total_devices": int(mux_status.get("total_devices") or 0),
        },
        "pg": {
            "deadlocks": pg_deadlocks,
            "xact_commit_delta": max(
                0, int(pg_after["xact_commit"]) - int(pg_before["xact_commit"])
            ),
            "tup_inserted_delta": max(
                0, int(pg_after["tup_inserted"]) - int(pg_before["tup_inserted"])
            ),
            "tup_updated_delta": max(
                0, int(pg_after["tup_updated"]) - int(pg_before["tup_updated"])
            ),
        },
        "api_checks": {
            "catalog_v2_enabled": bool(catalog.get("v2_enabled")),
            "system_health_v2_enabled": bool(sys_health.get("v2_enabled")),
            "fleet_telemetry_kv_available": bool(fleet_tel.get("kv_available")),
            "v1_plan_runs_visible": v1_run_visible,
            "metrics_ok": bool(metrics_text.strip()),
            "metrics_latency_ms": round(metrics_ms, 3),
        },
    }


def judge_s0(
    evidence: Mapping[str, Any],
    *,
    gate_tier: str,
    metrics_summary: Mapping[str, Any],
) -> tuple[list[str], list[str]]:
    """Pure offline deterministic judge for S0 closed-loop delivery evidence."""
    del gate_tier, metrics_summary
    failures: list[str] = []
    missing: list[str] = []

    required_fields = (
        "expected_devices",
        "completed_jobs",
        "active_leases_after",
        "open_return_debts",
        "plan_run_status",
        "crashes_injected",
        "expected_issue_groups",
        "verified_representatives",
        "seaweedfs_verified_objects",
        "delivery_projection",
        "freeze_package",
    )
    for field_name in required_fields:
        if field_name not in evidence or evidence[field_name] is None:
            missing.append(f"s0_missing_{field_name}")

    if missing:
        return failures, missing

    expected_devices = evidence["expected_devices"]
    completed_jobs = evidence["completed_jobs"]
    if (
        type(expected_devices) is not int
        or type(completed_jobs) is not int
        or expected_devices <= 0
        or completed_jobs != expected_devices
    ):
        failures.append("s0_jobs_incomplete")

    if evidence["plan_run_status"] != "SUCCESS":
        failures.append("s0_plan_run_not_success")

    if evidence["active_leases_after"] != 0:
        failures.append("s0_active_leases_remaining")

    if evidence["open_return_debts"] != 0:
        failures.append("s0_open_return_debts_nonzero")

    expected_groups = evidence["expected_issue_groups"]
    crashes_injected = evidence["crashes_injected"]
    verified_reps = evidence["verified_representatives"]
    s3_verified = evidence["seaweedfs_verified_objects"]
    if (
        type(expected_groups) is not int
        or expected_groups < 1
        or type(crashes_injected) is not int
        or crashes_injected < expected_groups
    ):
        failures.append("s0_insufficient_crashes_injected")
    if type(verified_reps) is not int or verified_reps < max(1, int(expected_groups or 1)):
        failures.append("s0_representatives_not_verified")
    if type(s3_verified) is not int or s3_verified < max(1, int(expected_groups or 1)):
        failures.append("s0_seaweedfs_objects_missing")

    proj = evidence["delivery_projection"]
    if not isinstance(proj, Mapping):
        missing.append("s0_missing_delivery_projection_object")
    else:
        if proj.get("execution_state") != "SETTLED":
            failures.append("s0_delivery_execution_not_settled")
        if proj.get("log_convergence_state") != "CONVERGED":
            failures.append("s0_delivery_log_not_converged")
        if proj.get("delivery_state") not in ("READY", "PENDING_EXPORT", "EXPORTED"):
            failures.append("s0_delivery_state_not_ready")
        if int(proj.get("gaps_count") or 0) != 0:
            failures.append("s0_delivery_projection_has_gaps")

    pkg = evidence["freeze_package"]
    if not isinstance(pkg, Mapping):
        missing.append("s0_missing_freeze_package_object")
    else:
        manifest_sha = str(pkg.get("manifest_sha256") or "")
        if pkg.get("status") != "PENDING_EXPORT":
            failures.append("s0_freeze_package_status_invalid")
        if not _SHA256_HEX_RE.fullmatch(manifest_sha):
            failures.append("s0_freeze_package_manifest_sha_invalid")
        if int(pkg.get("slice_count") or 0) < max(1, int(expected_groups or 1)):
            failures.append("s0_freeze_package_slice_count_insufficient")
        if pkg.get("artifacts_valid") is not True:
            failures.append("s0_freeze_package_artifacts_invalid")
        if pkg.get("detail_verified") is not True:
            failures.append("s0_freeze_package_detail_unverified")

    return failures, missing
