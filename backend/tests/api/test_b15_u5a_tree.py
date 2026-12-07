"""B15 U5a — 树详情与挂载候选的 HTTP 反例。"""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from backend.models.device_lease import DeviceLease
from backend.models.device_log_event import DeviceLogEvent
from backend.models.host import Device
from backend.models.job import JobInstance
from backend.models.network_session import DeviceNetworkSession
from backend.models.plan import Plan, PlanStep
from backend.models.plan_run import PlanRun, PlanRunHost, PlanRunTargetDevice
from backend.models.script import Script
from backend.services.plan_dispatcher_sync import prepare_plan_run
from backend.services.plan_run_tree import build_plan_run_tree


NOW = datetime(2026, 12, 3, tzinfo=timezone.utc)


@pytest.fixture
def new_run(db_session):
    plan = Plan(name="b15_u5a")
    db_session.add(plan)
    db_session.flush()

    def create(*, parent=None, end=NOW, **kwargs):
        run = PlanRun(
            plan_id=plan.id, plan_snapshot={}, run_type="MANUAL",
            status=kwargs.pop("status", "SUCCESS"), ended_at=end,
            started_at=(end or NOW) - timedelta(hours=1),
            parent_plan_run_id=parent.id if parent else None,
            root_plan_run_id=(parent.root_plan_run_id or parent.id) if parent else None,
            chain_role="catchup" if parent else "root", **kwargs,
        )
        db_session.add(run)
        db_session.flush()
        return run

    return create


def add_job(db, run, device, status="FAILED", end=NOW):
    db.add(JobInstance(
        plan_id=run.plan_id, plan_run_id=run.id, device_id=device.id,
        status=status, pipeline_def={}, ended_at=end,
        started_at=(end or NOW) - timedelta(minutes=5),
    ))


def add_targets(db, run, host, devices):
    group = PlanRunHost(plan_run_id=run.id, host_id=host.id)
    db.add(group)
    db.flush()
    for device in devices:
        db.add(PlanRunTargetDevice(
            plan_run_id=run.id, plan_run_host_id=group.id,
            device_id=device.id, host_id_snapshot=host.id,
        ))


def get_data(client, headers, run, endpoint):
    response = client.get(f"/api/v1/plan-runs/{run.id}/{endpoint}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_live_readiness_counts_latest_attempt_and_planned_targets(
    db_session, client, auth_headers, sample_host, new_run,
):
    root = new_run()
    child = new_run(parent=root)
    statuses = ["ONLINE", "OFFLINE", "BUSY", "ONLINE", "ONLINE", "ONLINE", "ONLINE"]
    devices = [
        Device(serial=f"u5a-{n}", host_id=sample_host.id, status=status)
        for n, status in enumerate(statuses)
    ]
    db_session.add_all(devices)
    db_session.flush()
    recovered, offline, busy, leased, free, running, target_only = devices
    for device in devices[:-1]:
        add_job(db_session, root, device, end=NOW - timedelta(days=1))
    add_targets(db_session, root, sample_host, [target_only, recovered])
    add_job(db_session, child, recovered, "COMPLETED")
    add_job(db_session, child, running, "RUNNING", end=None)
    lease = DeviceLease(
        device_id=leased.id, host_id=sample_host.id, status="ACTIVE", lease_type="SCRIPT",
        fencing_token="u5a", lease_generation=1, agent_instance_id="u5a",
        expires_at=NOW + timedelta(days=1),
    )
    db_session.add(lease)
    db_session.commit()

    tree = get_data(client, auth_headers, child, "tree")
    assert tree["planned_device_count"] == 7
    assert tree["passed_device_count"] == 1
    assert tree["failed_device_count"] == 4
    assert tree["recoverable_online_count"] == 1
    rows = {r["device_id"]: r for r in tree["latest_devices"]}
    assert len(rows) == 6
    assert rows[recovered.id]["plan_run_id"] == child.id
    assert rows[running.id]["job_status"] == "RUNNING"
    assert rows[offline.id]["device_status"] == "OFFLINE"
    assert rows[busy.id]["device_status"] == "BUSY"
    assert rows[leased.id]["has_active_lease"] is True
    assert rows[free.id]["has_active_lease"] is False
    assert rows[free.id]["is_recoverable_online"] is True
    assert rows[free.id]["recovery_blocker"] is None
    assert tree["recoverable_online_count"] == sum(r["is_recoverable_online"] for r in rows.values())
    assert {
        device.id: rows[device.id]["recovery_blocker"]
        for device in (recovered, running, offline, busy, leased)
    } == {
        recovered.id: "job_not_recoverable",
        running.id: "active_job",
        offline.id: "device_offline",
        busy.id: "device_busy",
        leased.id: "active_lease",
    }
    assert (rows[free.id]["device_serial"], rows[free.id]["host_id"]) == (free.serial, sample_host.id)
    assert tree["device_log_summary"] == {"total": 0, "by_event_type": {}, "representative_events": []}

    lease.status = "RELEASED"
    offline.status = "ONLINE"
    db_session.commit()
    assert get_data(client, auth_headers, root, "tree")["recoverable_online_count"] == 3


@pytest.mark.parametrize(
    ("scenario", "expected_blocker", "expected_job_status"),
    [
        ("device_retired", "device_retired", "FAILED"),
        ("host_retired", "host_retired", "FAILED"),
        ("latest_unknown", "active_job", "UNKNOWN"),
        ("PENDING", "active_job", "FAILED"),
        ("RUNNING", "active_job", "FAILED"),
        ("UNKNOWN", "active_job", "FAILED"),
    ],
)
def test_admission_blocks_online_failed_device_without_lease(
    db_session, client, auth_headers, sample_device, sample_host, new_run,
    scenario, expected_blocker, expected_job_status,
):
    root = new_run()
    add_job(db_session, root, sample_device, end=NOW - timedelta(days=1))
    if scenario == "device_retired":
        sample_device.retired_at = NOW
    elif scenario == "host_retired":
        sample_host.retired_at = NOW
    elif scenario == "latest_unknown":
        add_job(db_session, new_run(parent=root), sample_device, "UNKNOWN", end=None)
    else:
        other_run = new_run(status="RUNNING", end=None)
        add_job(db_session, other_run, sample_device, scenario, end=None)
    db_session.commit()

    tree = get_data(client, auth_headers, root, "tree")
    (device,) = tree["latest_devices"]
    assert device["job_status"] == expected_job_status
    assert device["device_status"] == "ONLINE"
    assert device["has_active_lease"] is False
    assert device["is_recoverable_online"] is False
    assert device["recovery_blocker"] == expected_blocker
    assert tree["failed_device_count"] == 1
    assert tree["recoverable_online_count"] == 0


@pytest.fixture
def network_recovery_run(db_session, sample_device, sample_host, monkeypatch):
    monkeypatch.setenv("STP_PLAN_ADMISSION_QUEUE_ENABLED", "1")
    monkeypatch.setattr("backend.core.admission_queue.is_queue_pump_ready", lambda: True)
    plan = Plan(name="b15_u5a_network_recovery")
    db_session.add(plan)
    for name in ("adb_work", "connect_wifi"):
        db_session.add(Script(
            name=name, version="1.0.0", script_type="python",
            nfs_path=f"{name}/1.0.0", content_sha256="a" * 64,
        ))
    db_session.flush()
    step = PlanStep(
        plan_id=plan.id, stage="init", step_key="recovery",
        script_name="adb_work", script_version="1.0.0",
    )
    db_session.add(step)
    db_session.commit()

    root = prepare_plan_run(plan.id, [sample_device.id], "pytest", db_session)
    assert "lifecycle" not in root.plan_snapshot
    assert root.plan_snapshot["steps"][0]["script_name"] == "adb_work"
    root.status = "PARTIAL_SUCCESS"
    root.ended_at = NOW
    add_job(db_session, root, sample_device, "FAILED")
    db_session.add(DeviceNetworkSession(
        device_id=sample_device.id,
        host_id=sample_host.id,
        source="manual",
        status="ACTIVE",
        resource_type="usb_net",
        generation=1,
    ))
    db_session.commit()
    return root, step


@pytest.mark.parametrize("scenario", ["default", "edited", "edited_legacy_snapshot", "selected"])
def test_recovery_network_policy_matches_child_dispatch(
    db_session, client, auth_headers, sample_device, network_recovery_run, scenario,
):
    root, step = network_recovery_run
    expected_plan_id = root.plan_id
    tree_endpoint = "tree"
    payload = {"chain_role": "catchup", "device_ids": [sample_device.id], "timeout_seconds": 120}
    if scenario in ("edited", "edited_legacy_snapshot"):
        step.script_name = "connect_wifi"
        if scenario == "edited_legacy_snapshot":
            root.plan_snapshot = {
                **root.plan_snapshot,
                "lifecycle": {"init": [{"action": "script:adb_work"}]},
            }
    elif scenario == "selected":
        wifi_plan = Plan(name="b15_u5a_wifi")
        db_session.add(wifi_plan)
        db_session.flush()
        db_session.add(PlanStep(
            plan_id=wifi_plan.id, stage="init", step_key="wifi",
            script_name="connect_wifi", script_version="1.0.0",
        ))
        expected_plan_id = wifi_plan.id
        tree_endpoint = f"tree?target_plan_id={wifi_plan.id}"
        payload["plan_id"] = wifi_plan.id
    db_session.commit()

    tree = get_data(client, auth_headers, root, tree_endpoint)
    (device,) = tree["latest_devices"]
    recoverable = scenario == "default"
    assert tree["target_plan_id"] == expected_plan_id
    assert device["job_status"] == "FAILED"
    assert device["device_status"] == "ONLINE"
    assert device["has_active_lease"] is False
    assert device["is_recoverable_online"] is recoverable
    expected_blocker = None if recoverable else "active_network_session"
    assert device["recovery_blocker"] == expected_blocker
    assert tree["recoverable_online_count"] == int(recoverable)

    response = client.post(f"/api/v1/plan-runs/{root.id}/children", headers=auth_headers, json=payload)
    assert response.status_code == 200, response.text
    child = response.json()["data"]
    assert child["plan_id"] == expected_plan_id
    assert child["status"] == "QUEUED"
    assert child["queue_reason"] == (None if recoverable else "DEVICE_BUSY")
    blockers = child["run_context"].get("queue_blockers", [])
    assert [blocker["reason"] for blocker in blockers] == ([] if recoverable else [expected_blocker])

    if scenario == "selected":
        # 请求节点为子 Run 时，缺省目标跟随该节点的 Plan。
        child_run = db_session.get(PlanRun, child["id"])
        child_tree = get_data(client, auth_headers, child_run, "tree")
        assert child_tree["target_plan_id"] == expected_plan_id
        assert child_tree["latest_devices"][0]["recovery_blocker"] == expected_blocker


@pytest.mark.parametrize("target_plan_id", [999999, 0, -1, 2**31, -(2**31) - 1, 2**63])
def test_unknown_target_plan_is_404_even_without_devices(client, auth_headers, new_run, target_plan_id):
    root = new_run()
    response = client.get(
        f"/api/v1/plan-runs/{root.id}/tree?target_plan_id={target_plan_id}", headers=auth_headers,
    )
    assert response.status_code == 404, response.text


@pytest.mark.parametrize("enabled", [True, False])
def test_legacy_aee_plan_is_hidden_as_target_but_history_stays_browsable(
    db_session, client, auth_headers, sample_device, sample_offline_device, new_run, enabled,
):
    root = new_run()
    db_session.add(PlanStep(
        plan_id=root.plan_id, stage="init", step_key="legacy",
        script_name="scan_aee", script_version="1.0.0", enabled=enabled,
    ))
    add_job(db_session, root, sample_device)
    add_job(db_session, root, sample_offline_device, "COMPLETED")
    db_session.commit()

    response = client.get(f"/api/v1/plans/{root.plan_id}", headers=auth_headers)
    assert response.status_code == 404, response.text
    response = client.get(
        f"/api/v1/plan-runs/{root.id}/tree?target_plan_id={root.plan_id}", headers=auth_headers,
    )
    assert response.status_code == 404, response.text

    tree = get_data(client, auth_headers, root, "tree")
    assert tree["target_plan_id"] == root.plan_id
    assert tree["recoverable_online_count"] == 0
    assert len(tree["latest_devices"]) == 2
    for device in tree["latest_devices"]:
        assert device["is_recoverable_online"] is False
        assert device["recovery_blocker"] == "legacy_aee_scripts_disabled"


def test_tree_resolves_network_policy_in_read_only_transaction(engine, network_recovery_run):
    root, _ = network_recovery_run
    with Session(engine) as reader:
        reader.execute(text("SET TRANSACTION READ ONLY"))
        tree = build_plan_run_tree(reader, root.id, target_plan_id=root.plan_id)
        assert tree["target_plan_id"] == root.plan_id
        assert tree["recoverable_online_count"] == 1


def test_tree_reads_target_plan_while_editor_holds_row_lock(engine, network_recovery_run):
    root, _ = network_recovery_run
    with Session(engine) as editor, Session(engine) as reader:
        locked_id = editor.execute(
            select(Plan.id).where(Plan.id == root.plan_id).with_for_update()
        ).scalar_one()
        assert locked_id == root.plan_id
        reader.execute(text("SET LOCAL lock_timeout = '250ms'"))
        tree = build_plan_run_tree(reader, root.id, target_plan_id=root.plan_id)
        assert tree["target_plan_id"] == root.plan_id
        assert tree["recoverable_online_count"] == 1


def test_recovery_snapshot_fallback_requires_missing_default_plan(
    client, auth_headers, network_recovery_run, monkeypatch,
):
    root, _ = network_recovery_run
    # 现行外键禁止保留已硬删 Plan 的 Run，用缺失的加载结果验证存量兼容分支。
    monkeypatch.setattr(
        "backend.services.plan_run_tree.resolve_network_dispatch_policy_for_plan_sync",
        lambda db, plan_id: None,
    )
    tree = get_data(client, auth_headers, root, "tree")
    assert tree["target_plan_id"] == root.plan_id
    assert tree["latest_devices"][0]["is_recoverable_online"] is True
    assert tree["recoverable_online_count"] == 1
    response = client.get(
        f"/api/v1/plan-runs/{root.id}/tree?target_plan_id={root.plan_id}", headers=auth_headers,
    )
    assert response.status_code == 404, response.text


def test_dle_summary_includes_all_levels_and_excludes_other_trees(
    db_session, client, auth_headers, sample_host, new_run,
):
    root = new_run()
    child = new_run(parent=root)
    grandchild = new_run(parent=child)
    other = new_run()
    events = []
    for i, (run, kind) in enumerate([(root, "AEE"), (child, "YLOG"), (grandchild, "AEE"), (other, "AEE")]):
        event = DeviceLogEvent(
            serial=f"device-{i}", platform="MTK" if kind == "AEE" else "UNISOC",
            plan_run_id=run.id, host_id=sample_host.id, event_type=kind, event_subtype="sample",
            local_path="/fixture", detected_at=NOW + timedelta(minutes=i),
        )
        db_session.add(event)
        events.append(event)
    db_session.commit()
    tree = get_data(client, auth_headers, grandchild, "tree")
    assert tree["root_errors"] == []
    summary = tree["device_log_summary"]
    assert summary["total"] == 3
    assert summary["by_event_type"] == {"AEE": 2, "YLOG": 1}
    reps = {r["event_type"]: (r["plan_run_id"], r["id"]) for r in summary["representative_events"]}
    assert reps == {"AEE": (grandchild.id, str(events[2].id)), "YLOG": (child.id, str(events[1].id))}


def test_attach_candidates_filters_orphans_ranks_tree_overlap_and_end_time(
    db_session, client, auth_headers, new_run, sample_host, sample_device, sample_offline_device,
):
    old = NOW - timedelta(days=30)
    root = new_run()
    anchor = new_run(parent=root, project_id=77, build_version="B15")
    add_targets(db_session, root, sample_host, [sample_device])
    add_job(db_session, anchor, sample_offline_device)

    most_overlap = new_run(end=old, project_id=77)
    most_overlap.root_plan_run_id = most_overlap.id
    add_targets(db_session, most_overlap, sample_host, [sample_device, sample_offline_device])
    add_job(db_session, most_overlap, sample_device)
    same_build = new_run(end=old, build_version="B15", status="PARTIAL_SUCCESS")
    add_job(db_session, same_build, sample_offline_device)
    nearby = new_run(end=NOW + timedelta(days=1), status="FAILED")
    add_job(db_session, nearby, sample_device)
    empty = new_run()
    new_run(end=old, build_version="elsewhere", project_id=88)
    new_run(status="RUNNING", end=None)
    other_tree = new_run()
    new_run(parent=other_tree)
    foreign_root_pointer = new_run()
    foreign_root_pointer.root_plan_run_id = other_tree.id
    db_session.commit()

    rows = get_data(client, auth_headers, anchor, "attach-candidates")
    assert [r["id"] for r in rows] == [most_overlap.id, nearby.id, same_build.id, empty.id]
    assert [(r["overlap_device_count"], r["device_count"]) for r in rows] == [(2, 2), (1, 1), (1, 1), (0, 0)]
    assert rows[0]["plan_name"] == "b15_u5a"
    assert rows[0]["status"] == "SUCCESS"
    assert datetime.fromisoformat(rows[0]["ended_at"]) == old
    # 独立根作为请求节点时，即使其余候选条件满足也不能挂载自身。
    assert empty.id not in [r["id"] for r in get_data(client, auth_headers, empty, "attach-candidates")]
