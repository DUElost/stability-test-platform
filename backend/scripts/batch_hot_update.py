"""Batch hot-update all ONLINE hosts with no active jobs.

Usage:
    # Via API (needs STP_ADMIN_PASSWORD, subject to login rate limit):
    STP_ADMIN_PASSWORD=... STP_SMOKE_ORIGIN=http://127.0.0.1 \\
      PYTHONPATH=. python backend/scripts/batch_hot_update.py

    # Direct SSH (no API auth; uses DB + ansible inventory):
    PYTHONPATH=. python backend/scripts/batch_hot_update.py --direct

    # 有活跃 Job 时：默认跳过；显式 abort 排空后再升级（ADR-0021 D8 / #1249）：
    PYTHONPATH=. python backend/scripts/batch_hot_update.py --direct \\
      --include-active --abort-running-jobs
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from typing import Any

from backend.scripts.seed_and_smoke import (
    APIClient,
    _unwrap,
    default_smoke_origin,
    load_repo_dotenv,
)
from backend.services import host_capabilities as hc_svc
from backend.services.host_updater import get_agent_code_version


def _list_hosts(client: APIClient) -> list[dict]:
    hosts: list[dict] = []
    skip = 0
    while True:
        resp = client.get("/api/v1/hosts", params={"skip": skip, "limit": 100})
        if resp.status_code != 200:
            raise RuntimeError(f"list hosts failed: {resp.status_code} {resp.text[:300]}")
        body = _unwrap(resp.json())
        if isinstance(body, dict) and "items" in body:
            batch = body["items"]
        elif isinstance(body, list):
            batch = body
        else:
            raise RuntimeError(f"unexpected hosts response: {body!r}")
        if not batch:
            break
        hosts.extend(batch)
        if len(batch) < 100:
            break
        skip += 100
    return hosts


def _derive_capability_status_from_matrix(
    matrix: dict[str, Any] | None,
    *,
    console_status: str | None,
    initial_outcomes: dict[str, Any] | None = None,
) -> tuple[str, dict[str, dict[str, Any]]]:
    """Derive terminal capability_status & capability_outcomes from host capability matrix."""
    outcomes: dict[str, dict[str, Any]] = {
        str(k): dict(v)
        for k, v in (initial_outcomes or {}).items()
        if isinstance(v, dict)
    }
    caps = (matrix or {}).get("capabilities")
    if isinstance(caps, list) and caps:
        for item in caps:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("capability_id") or "")
            if not cid:
                continue
            target_state = str(item.get("target_state") or "unconfigured")
            stage = str(item.get("convergence_stage") or "unconfigured")
            ready = bool(item.get("ready"))
            missing_items = list(item.get("missing_items") or [])
            last_error = item.get("last_error")
            error_code = outcomes.get(cid, {}).get("error_code")

            if target_state == "unconfigured":
                status = "converged"
                error_code = None
            elif target_state == "enabled":
                if ready:
                    status = "converged"
                    error_code = None
                elif stage == "pending_verify":
                    status = "pending_verify"
                    error_code = error_code or "PENDING_HEARTBEAT_VERIFY"
                elif stage == "blocked":
                    status = "blocked"
                    if not error_code and isinstance(last_error, str) and "MISSING_MANAGEMENT_CREDS" in last_error:
                        error_code = "MISSING_MANAGEMENT_CREDS"
                elif stage in ("failed", "conflict", "manual_required", "missing"):
                    status = "failed"
                else:
                    status = "pending_verify" if console_status == "SUCCESS" else "failed"
            elif target_state == "disabled":
                if ready or stage == "disabled_by_policy":
                    status = "disabled_by_policy"
                    error_code = None
                elif stage == "pending_verify":
                    status = "pending_verify"
                    error_code = error_code or "PENDING_HEARTBEAT_VERIFY"
                elif stage == "blocked":
                    status = "blocked"
                else:
                    status = "failed"
            else:
                status = "failed"

            outcomes[cid] = {
                "capability_id": cid,
                "target_state": target_state,
                "status": status,
                "error_code": error_code,
                "missing_items": missing_items,
                "message": last_error or outcomes.get(cid, {}).get("message"),
            }

    statuses = [str(v.get("status") or "") for v in outcomes.values()]
    non_noop = [
        v for v in outcomes.values() if v.get("target_state") != "unconfigured"
    ]
    non_noop_statuses = [str(v.get("status") or "") for v in non_noop]

    if console_status in ("FAILED", "CANCELED", "LOST"):
        if non_noop_statuses and all(s == "blocked" for s in non_noop_statuses):
            return "blocked", outcomes
        if any(s in ("blocked", "failed", "partial_failed") for s in statuses):
            return "partial_failed", outcomes
        return "partial_failed", outcomes

    if non_noop_statuses and all(s == "blocked" for s in non_noop_statuses):
        return "blocked", outcomes
    if any(s in ("blocked", "failed", "partial_failed") for s in statuses):
        return "partial_failed", outcomes
    if any(s == "pending_verify" for s in statuses):
        return "pending_verify", outcomes
    if non_noop_statuses and all(s == "disabled_by_policy" for s in non_noop_statuses):
        return "disabled_by_policy", outcomes
    if matrix is None and console_status == "SUCCESS":
        return "pending_verify", outcomes
    if not outcomes and console_status == "SUCCESS":
        return "pending_verify", outcomes
    return "converged", outcomes


def _wait_http_capability_console(
    client: APIClient,
    host_id: str,
    run_id: str,
    *,
    initial_outcomes: dict[str, Any] | None,
    timeout_sec: float,
    poll_interval: float,
) -> tuple[str, dict[str, dict[str, Any]], str | None]:
    """Poll GET /hosts/{id}/capabilities/status until RunConsole + on_complete settle."""
    deadline = time.monotonic() + max(1.0, timeout_sec)
    terminal_status: str | None = None
    room_clear_checks = 0

    while time.monotonic() < deadline:
        resp = client.get(f"/api/v1/hosts/{host_id}/capabilities/status")
        if resp.status_code == 200:
            st = _unwrap(resp.json())
            if isinstance(st, dict):
                st_status = str(st.get("status") or "")
                cs = st.get("console_status")
                st_run_id = st.get("console_run_id")
                is_terminal = (
                    st_status in ("succeeded", "failed", "canceled", "lost")
                    or cs in ("SUCCESS", "FAILED", "CANCELED")
                )
                if is_terminal and (st_run_id is None or st_run_id == run_id or st_status == "lost"):
                    if st.get("room") and st.get("console_found") and room_clear_checks < 3:
                        room_clear_checks += 1
                        time.sleep(min(0.2, poll_interval))
                        continue
                    if cs in ("SUCCESS", "FAILED", "CANCELED"):
                        terminal_status = str(cs)
                    elif st_status == "succeeded":
                        terminal_status = "SUCCESS"
                    elif st_status == "canceled":
                        terminal_status = "CANCELED"
                    elif st_status == "lost":
                        terminal_status = "LOST"
                    else:
                        terminal_status = "FAILED"
                    break
        time.sleep(max(0.05, poll_interval))

    if terminal_status is None:
        return (
            "partial_failed",
            dict(initial_outcomes or {}),
            f"capability RunConsole {run_id} timed out after {timeout_sec:.0f}s",
        )

    matrix: dict[str, Any] | None = None
    cap_resp = client.get(f"/api/v1/hosts/{host_id}/capabilities")
    if cap_resp.status_code == 200:
        parsed = _unwrap(cap_resp.json())
        if isinstance(parsed, dict):
            matrix = parsed

    cap_status, outcomes = _derive_capability_status_from_matrix(
        matrix,
        console_status=terminal_status,
        initial_outcomes=initial_outcomes,
    )
    return cap_status, outcomes, None


def _wait_direct_capability_console(
    host_id: str,
    run_id: str,
    *,
    timeout_sec: float,
    poll_interval: float,
) -> str:
    """Wait until RunConsole finishes AND on_after_release clears active registry."""
    deadline = time.monotonic() + max(1.0, timeout_sec)
    while time.monotonic() < deadline:
        active_cid = hc_svc.get_active_capability_console_id(host_id)
        snap = hc_svc.capability_outcome_snapshot(run_id)
        snap_status = snap.get("status")
        if active_cid != run_id and (not snap.get("found") or snap_status != "RUNNING"):
            if snap_status in ("SUCCESS", "FAILED", "CANCELED"):
                return str(snap_status)
            return "SUCCESS"
        time.sleep(min(0.05, max(0.01, poll_interval)))
    return "TIMEOUT"


def _await_and_derive_direct_capability_status(
    db: Any,
    host_cls: Any,
    host: Any,
    *,
    run_id: str,
    initial_outcomes: dict[str, Any] | None,
    timeout_sec: float,
    poll_interval: float,
    row: dict[str, Any],
) -> tuple[str, dict[str, dict[str, Any]], Any]:
    """Wait for an active direct RunConsole and derive final capability status/outcomes."""
    cs = _wait_direct_capability_console(
        host.id,
        run_id,
        timeout_sec=timeout_sec,
        poll_interval=poll_interval,
    )
    db.expire_all()
    refreshed_host = db.get(host_cls, host.id) or host
    if cs == "TIMEOUT":
        row["capability_error"] = f"capability RunConsole {run_id} timed out"
        return "partial_failed", dict(initial_outcomes or {}), refreshed_host
    matrix = hc_svc.get_host_capability_matrix(db, refreshed_host)
    cap_status, cap_outcomes = _derive_capability_status_from_matrix(
        matrix,
        console_status=cs,
        initial_outcomes=initial_outcomes,
    )
    return cap_status, cap_outcomes, refreshed_host


def _apply_blocked_outcomes(
    base_outcomes: dict[str, dict[str, Any]],
    targets: list[str],
    *,
    error_code: str,
    missing_items: list[str],
    message: str,
) -> tuple[str, dict[str, dict[str, Any]]]:
    outcomes = {k: dict(v) for k, v in base_outcomes.items()}
    for cid in targets:
        prior = outcomes.get(cid, {})
        outcomes[cid] = {
            "capability_id": cid,
            "target_state": prior.get("target_state", "enabled"),
            "status": "blocked",
            "error_code": error_code,
            "missing_items": list(missing_items),
            "message": message,
        }
    statuses = {v.get("status") for v in outcomes.values()}
    if "converged" in statuses or "disabled_by_policy" in statuses:
        return "partial_failed", outcomes
    return "blocked", outcomes


def _format_capability_issue_detail(row: dict[str, Any]) -> str:
    outcomes = row.get("capability_outcomes") or {}
    parts: list[str] = []
    for cid, item in outcomes.items():
        if not isinstance(item, dict):
            continue
        st = item.get("status")
        if st in ("converged", "disabled_by_policy"):
            continue
        err = item.get("error_code") or st or "unknown"
        missing = item.get("missing_items") or []
        suffix = f" missing={missing}" if missing else ""
        parts.append(f"{cid}:{err}{suffix}")
    return "; ".join(parts)


def _summarize_and_exit(
    results: list[dict[str, Any]],
    *,
    expected_code: str | None = None,
    ignore_capabilities: bool = False,
    allow_pending_verify: bool = False,
) -> int:
    ok = sum(1 for r in results if r.get("ok") is True)
    converged = sum(1 for r in results if r.get("converged") is True)
    fail = sum(1 for r in results if r.get("ok") is False)
    skipped = sum(1 for r in results if r.get("skipped"))
    partial_failed = sum(
        1 for r in results if r.get("capability_status") == "partial_failed"
    )
    blocked = sum(1 for r in results if r.get("capability_status") == "blocked")
    pending_verify = sum(
        1 for r in results if r.get("capability_status") == "pending_verify"
    )
    in_progress = sum(
        1 for r in results if r.get("capability_status") == "in_progress"
    )

    summary_parts = [
        f"SUMMARY ok={ok}",
        f"converged={converged}",
        f"fail={fail}",
        f"skipped={skipped}",
        f"partial_failed={partial_failed}",
        f"blocked={blocked}",
        f"pending_verify={pending_verify}",
    ]
    if expected_code is not None:
        summary_parts.append(f"expected_code_version={expected_code!r}")
    print("\n" + " ".join(summary_parts))

    for row in results:
        cap_status = row.get("capability_status")
        if cap_status in ("partial_failed", "blocked", "pending_verify", "in_progress"):
            detail = _format_capability_issue_detail(row)
            run_id = row.get("capability_console_run_id") or "-"
            print(
                f"  CAPABILITY[{cap_status}] {row.get('hostname') or row.get('host_id')} "
                f"console_run_id={run_id} {detail}".rstrip()
            )

    print(json.dumps(results, ensure_ascii=False, indent=2, default=str))
    if fail > 0:
        return 1
    if not ignore_capabilities:
        if partial_failed > 0 or blocked > 0 or in_progress > 0:
            return 1
        if pending_verify > 0 and not allow_pending_verify:
            return 1
    return 0


def _hot_update_direct(
    *,
    include_active: bool,
    abort_running_jobs: bool,
    force: bool = False,
    ignore_capabilities: bool = False,
    allow_pending_verify: bool = False,
    capability_timeout: float = 900.0,
    capability_poll_interval: float = 0.2,
) -> int:
    from backend.core.database import SessionLocal
    from backend.core.ssh_security import SshSecurityConfigError, resolve_host_ssh_credentials
    from backend.models.enums import JobStatus
    from backend.models.host import Host
    from backend.models.job import JobInstance
    from backend.services.host_updater import (
        _build_tarball,
        _resolve_ssh_creds,
        execute_hot_update,
        get_agent_code_version,
    )
    from backend.services.agent_version_info import finalize_hot_update_outcome
    from backend.services.artifact_digest import plan_convergence
    from backend.services.host_maintenance import (
        HostMaintenanceConflict,
        start_maintenance_lease_keeper,
    )
    from backend.services.host_upgrade_gate import (
        HostUpgradeGateError,
        begin_host_upgrade,
        end_host_upgrade,
        hold_upgrade_gate_lease,
        session_factory_for_db,
    )

    active_statuses = {
        JobStatus.PENDING.value,
        JobStatus.RUNNING.value,
        JobStatus.UNKNOWN.value,
    }
    expected = get_agent_code_version()
    print(f"control_plane_code_version={expected!r}")

    results: list[dict] = []
    with SessionLocal() as db:
        hosts = (
            db.query(Host)
            .filter(Host.status == "ONLINE")
            # ADR-0038 D5：执行/配置类动作不触达退役主机（活体退役也会出现在
            # ONLINE 集合里，必须显式排除；--direct 路径另有门禁兜底）。
            .filter(Host.retired_at.is_(None))
            .order_by(Host.hostname)
            .all()
        )
        print(f"online_hosts={len(hosts)}")
        # #1903 / ADR-0040 §5.1（P0）：整批只构建一次 tarball —— 此前每台在
        # execute_hot_update 内重复构建（实测 ~16.6s/台、48 台 ≈13 分钟纯 CPU）。
        # #1907 / ADR-0040 D3（P1）：构建惰性化到首个全量部署主机——整批
        # digest-matched 时零构建零传输（no-op 稳态）。
        code_tarball: bytes | None = None
        for host in hosts:
            active = (
                db.query(JobInstance)
                .filter(
                    JobInstance.host_id == host.id,
                    JobInstance.status.in_(active_statuses),
                )
                .count()
            )
            row: dict = {
                "host_id": host.id,
                "hostname": host.hostname,
                "ip": host.ip,
                "active_jobs": active,
            }
            if active and not include_active:
                row["skipped"] = "active_jobs"
                print(f"  SKIP {host.hostname} active_jobs={active}")
                results.append(row)
                continue

            if not hasattr(host, "agent_capabilities"):
                host.agent_capabilities = []

            plan = plan_convergence(host, force=force)
            cap_plan = (
                None
                if ignore_capabilities
                else hc_svc.evaluate_host_capabilities_plan(db, host, explicit_request=False)
            )
            needs_cap_converge = bool(cap_plan is not None and cap_plan.needs_converge)

            # ADR-0040 D3 / ADR-0071 §2.5：仅 code converged 且无需能力收敛时走零窗口 no-op
            if plan.converged and plan.no_op_result is not None and not needs_cap_converge:
                if ignore_capabilities:
                    finalize_hot_update_outcome(
                        db, host, plan.no_op_result, entry="batch_direct",
                    )
                    row["ok"] = True
                    row["code_status"] = "matched"
                    row["capability_status"] = "skipped"
                    row["capability_outcomes"] = {}
                    row["converged"] = False
                    print(f"  OK {host.hostname} code=matched capability=skipped")
                    results.append(row)
                    continue

                assert cap_plan is not None
                cap_console_run_id: str | None = None
                target_host = host
                if cap_plan.capability_status == "in_progress" and cap_plan.active_console_run_id:
                    cap_console_run_id = cap_plan.active_console_run_id
                    print(
                        f"  WAIT {host.hostname} capability_console_run_id={cap_console_run_id} "
                        f"(initial capability_status={cap_plan.capability_status})"
                    )
                    cap_status, cap_outcomes, target_host = _await_and_derive_direct_capability_status(
                        db,
                        Host,
                        host,
                        run_id=cap_console_run_id,
                        initial_outcomes=cap_plan.capability_outcomes,
                        timeout_sec=capability_timeout,
                        poll_interval=capability_poll_interval,
                        row=row,
                    )
                else:
                    cap_status = cap_plan.capability_status
                    cap_outcomes = cap_plan.capability_outcomes
                overall_converged = cap_status in ("converged", "disabled_by_policy")
                finalize_hot_update_outcome(
                    db,
                    target_host,
                    {**plan.no_op_result, "converged": overall_converged},
                    entry="batch_direct",
                )
                row["ok"] = True
                row["code_status"] = "matched"
                row["capability_status"] = cap_status
                row["capability_console_run_id"] = cap_console_run_id
                row["capability_outcomes"] = cap_outcomes
                row["converged"] = overall_converged
                print(
                    f"  {'CONVERGED' if overall_converged else 'PARTIAL'} "
                    f"{host.hostname} code=matched capability={cap_status}"
                )
                results.append(row)
                continue

            # code_status == matched 且需要收敛能力，先检查管理通道凭据（缺凭据零窗口返回）
            if plan.converged and plan.no_op_result is not None and needs_cap_converge:
                assert cap_plan is not None
                creds_ok, missing_items, _st, creds_msg = hc_svc.check_management_credentials(host)
                if not creds_ok:
                    cap_status, cap_outcomes = _apply_blocked_outcomes(
                        cap_plan.capability_outcomes,
                        cap_plan.converge_targets,
                        error_code="MISSING_MANAGEMENT_CREDS",
                        missing_items=missing_items,
                        message=creds_msg,
                    )
                    finalize_hot_update_outcome(
                        db,
                        host,
                        {**plan.no_op_result, "converged": False},
                        entry="batch_direct",
                    )
                    row["ok"] = True
                    row["code_status"] = "matched"
                    row["capability_status"] = cap_status
                    row["capability_console_run_id"] = None
                    row["capability_outcomes"] = cap_outcomes
                    row["converged"] = False
                    row["message"] = creds_msg
                    print(
                        f"  BLOCKED {host.hostname} code=matched capability={cap_status} "
                        f"reason=MISSING_MANAGEMENT_CREDS"
                    )
                    results.append(row)
                    continue

            if not plan.converged:
                try:
                    creds, _ = resolve_host_ssh_credentials(
                        host, inventory_lookup=_resolve_ssh_creds,
                    )
                except SshSecurityConfigError as exc:
                    row["ok"] = False
                    row["code_status"] = "failed"
                    row["capability_status"] = "skipped"
                    row["error"] = str(exc)
                    print(f"  FAIL {host.hostname} ssh_config: {exc}")
                    results.append(row)
                    continue
                if not creds.password and not creds.key_path:
                    row["ok"] = False
                    row["code_status"] = "failed"
                    row["capability_status"] = "skipped"
                    row["error"] = "no_ssh_credentials"
                    print(f"  FAIL {host.hostname} no ssh creds")
                    results.append(row)
                    continue

            print(f"\n=== hot-update {host.hostname} ({host.ip}) ===")
            # #960/#1249：门禁 + 维护窗口统一走 host_upgrade_gate —— 与 UI/API
            # 同一把窗口锁；abort 排空也同一实现，direct 模式不再绕过协议。
            holder = f"batch:{uuid.uuid4().hex[:8]}"
            try:
                gate = begin_host_upgrade(
                    db,
                    host.id,
                    holder=holder,
                    abort_running_jobs=abort_running_jobs,
                    triggered_by="batch-direct",
                )
            except HostUpgradeGateError as exc:
                row["ok"] = False
                row["code_status"] = "failed"
                row["capability_status"] = "skipped"
                row["error"] = exc.code
                print(f"  FAIL {host.hostname} {exc.code}: {exc}")
                results.append(row)
                continue
            except HostMaintenanceConflict:
                row["ok"] = False
                row["code_status"] = "failed"
                row["capability_status"] = "skipped"
                row["error"] = "HOST_IN_MAINTENANCE"
                print(f"  FAIL {host.hostname} HOST_IN_MAINTENANCE")
                results.append(row)
                continue

            row["aborted_jobs"] = (
                (gate["aborted_summary"] or {}).get("aborted_jobs", [])
            )

            handoff_to_runconsole = False
            lease_entered = False
            code_status = "matched"
            result: dict[str, Any]

            try:
                if not plan.converged:
                    try:
                        if not needs_cap_converge:
                            lease_entered = True
                            with hold_upgrade_gate_lease(db, host.id, holder) as keeper:
                                if plan.code_drift and code_tarball is None:
                                    build_t0 = time.monotonic()
                                    code_tarball = _build_tarball(kind="code")
                                    print(
                                        f"batch_code_tarball_size_bytes={len(code_tarball)} "
                                        f"build_seconds={time.monotonic() - build_t0:.1f}"
                                    )
                                if keeper.lease_lost or keeper.limit_reached:
                                    raise HostMaintenanceConflict(
                                        f"host {host.id} maintenance window lease lost before hot-update"
                                    )
                                result = execute_hot_update(
                                    host_ip=host.ip or "",
                                    ssh_port=host.ssh_port or 22,
                                    ssh_user=creds.user,
                                    ssh_password=creds.password,
                                    ssh_key_path=creds.key_path,
                                    known_hosts_path=creds.known_hosts_path,
                                    code_version=expected,
                                    artifact_digest=plan.code_digest,
                                    code_drift=plan.code_drift,
                                    code_tarball=code_tarball if plan.code_drift else None,
                                )
                        else:
                            keeper = start_maintenance_lease_keeper(
                                host_id=host.id,
                                holder=holder,
                                session_factory=session_factory_for_db(db),
                            )
                            try:
                                if plan.code_drift and code_tarball is None:
                                    build_t0 = time.monotonic()
                                    code_tarball = _build_tarball(kind="code")
                                    print(
                                        f"batch_code_tarball_size_bytes={len(code_tarball)} "
                                        f"build_seconds={time.monotonic() - build_t0:.1f}"
                                    )
                                if keeper.lease_lost or keeper.limit_reached:
                                    raise HostMaintenanceConflict(
                                        f"host {host.id} maintenance window lease lost before hot-update"
                                    )
                                result = execute_hot_update(
                                    host_ip=host.ip or "",
                                    ssh_port=host.ssh_port or 22,
                                    ssh_user=creds.user,
                                    ssh_password=creds.password,
                                    ssh_key_path=creds.key_path,
                                    known_hosts_path=creds.known_hosts_path,
                                    code_version=expected,
                                    artifact_digest=plan.code_digest,
                                    code_drift=plan.code_drift,
                                    code_tarball=code_tarball if plan.code_drift else None,
                                )
                            finally:
                                keeper.stop()
                                db.expire_all()
                            if keeper.lease_lost or keeper.limit_reached:
                                raise HostMaintenanceConflict(
                                    f"host {host.id} maintenance window lease lost during hot-update"
                                )
                    except HostMaintenanceConflict as exc:
                        result = {
                            "ok": False,
                            "message": f"maintenance_window_lease_lost: {exc}",
                        }

                    row.update(result)
                    finalize_hot_update_outcome(
                        db, host, result, entry="batch_direct", code_version=expected,
                    )
                    if not result.get("ok"):
                        row["code_status"] = "failed"
                        row["capability_status"] = "skipped"
                        row["converged"] = False
                        print(
                            f"  FAIL {host.hostname} "
                            f"deps_refreshed={result.get('deps_refreshed')} "
                            f"msg={(result.get('message') or '')[:120]}"
                        )
                        results.append(row)
                        continue
                    code_status = "updated"
                else:
                    assert plan.no_op_result is not None
                    result = dict(plan.no_op_result)
                    code_status = "matched"
                    row.update(result)
                    finalize_hot_update_outcome(
                        db,
                        host,
                        {**plan.no_op_result, "converged": False},
                        entry="batch_direct",
                    )

                cap_console_run_id: str | None = None
                if ignore_capabilities:
                    cap_status = "skipped"
                    cap_outcomes: dict[str, dict[str, Any]] = {}
                elif not needs_cap_converge:
                    assert cap_plan is not None
                    if cap_plan.capability_status == "in_progress" and cap_plan.active_console_run_id:
                        cap_console_run_id = cap_plan.active_console_run_id
                        print(
                            f"  WAIT {host.hostname} capability_console_run_id={cap_console_run_id} "
                            f"(initial capability_status={cap_plan.capability_status})"
                        )
                        cap_status, cap_outcomes, _refreshed = (
                            _await_and_derive_direct_capability_status(
                                db,
                                Host,
                                host,
                                run_id=cap_console_run_id,
                                initial_outcomes=cap_plan.capability_outcomes,
                                timeout_sec=capability_timeout,
                                poll_interval=capability_poll_interval,
                                row=row,
                            )
                        )
                    else:
                        cap_status = cap_plan.capability_status
                        cap_outcomes = cap_plan.capability_outcomes
                else:
                    assert cap_plan is not None
                    creds_ok, missing_items, _st, creds_msg = hc_svc.check_management_credentials(host)
                    if not creds_ok:
                        cap_status, cap_outcomes = _apply_blocked_outcomes(
                            cap_plan.capability_outcomes,
                            cap_plan.converge_targets,
                            error_code="MISSING_MANAGEMENT_CREDS",
                            missing_items=missing_items,
                            message=creds_msg,
                        )
                    else:
                        started = hc_svc.start_capability_runconsole(
                            host.id,
                            capabilities=cap_plan.converge_targets,
                            action="converge",
                            initiated_by="batch-direct",
                            gate_holder=holder,
                        )
                        if started.get("ok"):
                            handoff_to_runconsole = True
                            cap_console_run_id = started["console_run_id"]
                            cap_status, cap_outcomes, _refreshed = (
                                _await_and_derive_direct_capability_status(
                                    db,
                                    Host,
                                    host,
                                    run_id=cap_console_run_id,
                                    initial_outcomes=cap_plan.capability_outcomes,
                                    timeout_sec=capability_timeout,
                                    poll_interval=capability_poll_interval,
                                    row=row,
                                )
                            )
                        elif started.get("code") in (
                            "MISSING_MANAGEMENT_CREDS",
                            "MISSING_POLICY",
                            "USBNET_GRANT_KEY_NOT_CONFIGURED",
                        ):
                            cap_status, cap_outcomes = _apply_blocked_outcomes(
                                cap_plan.capability_outcomes,
                                cap_plan.converge_targets,
                                error_code=str(started["code"]),
                                missing_items=list(started.get("missing_items") or []),
                                message=str(started.get("message") or ""),
                            )
                        else:
                            cap_status, cap_outcomes = _apply_blocked_outcomes(
                                cap_plan.capability_outcomes,
                                cap_plan.converge_targets,
                                error_code=str(started.get("code") or "CAPABILITY_CONVERGE_FAILED"),
                                missing_items=list(started.get("missing_items") or []),
                                message=str(started.get("message") or "capability convergence failed"),
                            )
                            if "converged" not in {v.get("status") for v in cap_outcomes.values()}:
                                cap_status = "partial_failed"
            finally:
                if not lease_entered and not handoff_to_runconsole:
                    end_host_upgrade(db, host.id, holder)

            code_converged = (code_status == "matched") or (
                code_status == "updated" and bool(result.get("converged"))
            )
            overall_converged = code_converged and cap_status in ("converged", "disabled_by_policy")
            row["ok"] = True
            row["code_status"] = code_status
            row["capability_status"] = cap_status
            row["capability_console_run_id"] = cap_console_run_id
            row["capability_outcomes"] = cap_outcomes
            row["converged"] = overall_converged
            print(
                f"  OK {host.hostname} code={code_status} capability={cap_status} "
                f"deps_refreshed={result.get('deps_refreshed')} "
                f"msg={(result.get('message') or '')[:120]}"
            )
            results.append(row)

    return _summarize_and_exit(
        results,
        ignore_capabilities=ignore_capabilities,
        allow_pending_verify=allow_pending_verify,
    )


def _hot_update_http(
    client: APIClient,
    *,
    expected_code: str,
    include_active: bool,
    abort_running_jobs: bool,
    retry_abort_pending: bool,
    force: bool = False,
    ignore_capabilities: bool = False,
    allow_pending_verify: bool = False,
    capability_timeout: float = 900.0,
    capability_poll_interval: float = 2.0,
) -> int:
    hosts = _list_hosts(client)
    online = [h for h in hosts if h.get("status") == "ONLINE"]
    print(f"online_hosts={len(online)}")

    results: list[dict] = []
    deferred: list[tuple[dict, int]] = []

    def _hot_update(host: dict, *, abort: bool = False) -> dict:
        host_id = host["id"]
        hostname = host.get("hostname") or host.get("ip") or host_id
        params: dict[str, str] = {}
        if abort:
            params["abort_running_jobs"] = "true"
        if force:
            params["force"] = "true"
        if ignore_capabilities:
            params["code_only"] = "true"
        started = time.time()
        resp = client.post(f"/api/v1/hosts/{host_id}/hot-update", params=params or None)
        elapsed_ms = int((time.time() - started) * 1000)
        row: dict[str, Any] = {
            "host_id": host_id,
            "hostname": hostname,
            "status_code": resp.status_code,
            "elapsed_ms": elapsed_ms,
        }
        try:
            body = resp.json()
        except Exception:
            body = {"raw": resp.text[:500]}
        row["body"] = body
        if resp.status_code == 200:
            data = _unwrap(body) if isinstance(body, dict) else body
            data_dict = data if isinstance(data, dict) else {}
            row["ok"] = bool(data_dict.get("ok", True))
            row["code_status"] = data_dict.get("code_status") or (
                "updated" if row["ok"] else "failed"
            )
            row["code_version"] = data_dict.get("code_version")
            row["deps_refreshed"] = data_dict.get("deps_refreshed")
            cap_status = data_dict.get("capability_status") or (
                "skipped" if ignore_capabilities else "converged"
            )
            cap_run_id = data_dict.get("capability_console_run_id")
            cap_outcomes = data_dict.get("capability_outcomes") or {}
            converged = bool(data_dict.get("converged", False))

            if cap_run_id and not ignore_capabilities:
                print(
                    f"  WAIT {hostname} capability_console_run_id={cap_run_id} "
                    f"(initial capability_status={cap_status})"
                )
                cap_status, cap_outcomes, wait_err = _wait_http_capability_console(
                    client,
                    str(host_id),
                    str(cap_run_id),
                    initial_outcomes=cap_outcomes,
                    timeout_sec=capability_timeout,
                    poll_interval=capability_poll_interval,
                )
                if wait_err:
                    row["capability_error"] = wait_err
                code_ok = row["code_status"] in ("matched", "updated") and row["ok"]
                converged = code_ok and cap_status in ("converged", "disabled_by_policy")

            row["capability_status"] = cap_status
            row["capability_console_run_id"] = cap_run_id
            row["capability_outcomes"] = cap_outcomes
            row["converged"] = converged
            print(
                f"  OK {hostname} code={row['code_status']} capability={cap_status} "
                f"converged={converged} code_version={row.get('code_version')} "
                f"deps_refreshed={row.get('deps_refreshed')} duration={elapsed_ms}ms"
            )
        else:
            row["ok"] = False
            row["code_status"] = "failed"
            row["capability_status"] = "skipped"
            row["converged"] = False
            detail = body.get("detail") if isinstance(body, dict) else body
            if isinstance(detail, dict):
                row["code"] = detail.get("code")
                row["retry_after_seconds"] = detail.get("retry_after_seconds")
            print(f"  FAIL {hostname} status={resp.status_code} detail={detail}")
        return row

    for host in online:
        active_jobs = host.get("active_jobs") or []
        if active_jobs and not include_active:
            print(
                f"  SKIP {host.get('hostname')} active_jobs={len(active_jobs)}"
            )
            results.append({
                "host_id": host["id"],
                "hostname": host.get("hostname"),
                "ok": None,
                "skipped": "active_jobs",
                "active_jobs": len(active_jobs),
            })
            continue

        print(f"\n=== hot-update {host.get('hostname')} ({host['id']}) ===")
        row = _hot_update(host, abort=abort_running_jobs)
        results.append(row)
        if (
            not row.get("ok")
            and row.get("code") == "HOST_ABORT_PENDING"
            and retry_abort_pending
        ):
            wait = int(row.get("retry_after_seconds") or 60) + 2
            print(f"  retry after {wait}s (HOST_ABORT_PENDING)")
            deferred.append((host, wait))

    for host, wait in deferred:
        time.sleep(wait)
        print(f"\n=== retry hot-update {host.get('hostname')} ===")
        results.append(_hot_update(host))

    return _summarize_and_exit(
        results,
        expected_code=expected_code,
        ignore_capabilities=ignore_capabilities,
        allow_pending_verify=allow_pending_verify,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Batch hot-update ONLINE hosts")
    parser.add_argument(
        "--direct",
        action="store_true",
        help="bypass HTTP API; SSH hot-update via DB host list (no login rate limit)",
    )
    parser.add_argument(
        "--include-active",
        action="store_true",
        help=(
            "also process hosts that currently have active jobs; pair with "
            "--abort-running-jobs, otherwise the upgrade gate rejects them"
        ),
    )
    parser.add_argument(
        "--abort-running-jobs",
        action="store_true",
        help=(
            "allow abort-then-drain for active jobs (only with --include-active); "
            "works in both API and --direct modes"
        ),
    )
    parser.add_argument(
        "--retry-abort-pending",
        action="store_true",
        default=True,
        help="retry HOST_ABORT_PENDING hosts once after grace (default: on)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "ADR-0040 D3: skip the digest no-op gate and force a full agent-code "
            "deploy (audit trail via hot_update_result outcome; the host-resources "
            "layer is retired since ADR-0040 D8 and never shipped)"
        ),
    )
    parser.add_argument(
        "--ignore-capabilities",
        "--code-only",
        dest="ignore_capabilities",
        action="store_true",
        help=(
            "ADR-0071 §2.3: explicitly ignore host capability prerequisites "
            "(passes code_only=true and exits 0 if agent-code succeeds)"
        ),
    )
    parser.add_argument(
        "--allow-pending-verify",
        action="store_true",
        help=(
            "ADR-0071 §2.3: allow exit 0 when hosts end in pending_verify "
            "(partial_failed and blocked still fail unless --ignore-capabilities)"
        ),
    )
    parser.add_argument(
        "--capability-timeout",
        type=float,
        default=900.0,
        help="seconds to wait for RunConsole capability convergence (default: 900)",
    )
    parser.add_argument(
        "--capability-poll-interval",
        type=float,
        default=2.0,
        help="polling interval seconds for capability status (default: 2.0)",
    )
    args = parser.parse_args()

    if args.direct:
        return _hot_update_direct(
            include_active=args.include_active,
            abort_running_jobs=args.abort_running_jobs,
            force=args.force,
            ignore_capabilities=args.ignore_capabilities,
            allow_pending_verify=args.allow_pending_verify,
            capability_timeout=args.capability_timeout,
            capability_poll_interval=args.capability_poll_interval,
        )

    load_repo_dotenv()
    password = os.getenv("STP_ADMIN_PASSWORD")
    if not password:
        print("STP_ADMIN_PASSWORD is required", file=sys.stderr)
        return 2

    expected_code = get_agent_code_version()
    print(f"control_plane_code_version={expected_code!r}")

    client = APIClient(
        os.getenv("STP_BACKEND_URL", "http://127.0.0.1:8000"),
        default_smoke_origin(),
        timeout=180.0,
    )
    client.login(os.getenv("STP_ADMIN_USER", "stp-admin"), password)

    return _hot_update_http(
        client,
        expected_code=expected_code,
        include_active=args.include_active,
        abort_running_jobs=args.abort_running_jobs,
        retry_abort_pending=args.retry_abort_pending,
        force=args.force,
        ignore_capabilities=args.ignore_capabilities,
        allow_pending_verify=args.allow_pending_verify,
        capability_timeout=args.capability_timeout,
        capability_poll_interval=args.capability_poll_interval,
    )


if __name__ == "__main__":
    raise SystemExit(main())
