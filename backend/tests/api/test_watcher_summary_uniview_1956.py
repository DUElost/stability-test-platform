"""#1956 — 异常仪表盘必须计入 UNIVIEW（展锐）信号。

背景：采集侧修好（#1946）后真机事件已进 ``job_log_signal``，但仪表盘取数硬编码
``category IN ('AEE', 'VENDOR_AEE', 'ANR')``，于是出现「DLE 有行、异常仪表盘为 0」。
本用例锁住三件事：

1. UNIVIEW 信号计入 ``current_run.total_events`` / 细分类型占比 / 包名榜；
2. UNIVIEW 的 ``ANR`` **不并入** MTK 的 ``AEE/ANR`` 桶（分组独立，混平台时不失真）；
3. 同一物理事件被重复拉取时按 ``nfs_path`` 去重，不重复计数。

另有一条防线用例：仪表盘的类别口径必须来自
``log_observation.ANOMALY_SIGNAL_CATEGORIES``（曾经两处各写一份清单 → 漂移）。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from backend.models.enums import JobStatus, PlanRunStatus
from backend.models.host import Device, Host
from backend.models.job import JobInstance, JobLogSignal
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun
from backend.services import plan_run_watcher_summary as watcher_slice_module
from tools.dev.source_anchor import SourceGuard


def _now() -> datetime:
    return datetime.now(timezone.utc)


@pytest.fixture
def uniview_setup(db_session):
    """一台展锐设备 + 一台 MTK 设备各一个 job，混合 UNIVIEW / AEE 信号。"""
    host = Host(
        id="host-uniview", hostname="host-uniview",
        status="ONLINE", ip="10.9.0.1",
        ssh_user="root", ssh_port=22, extra={},
        last_heartbeat=_now(),
    )
    db_session.add(host)

    dev_uni = Device(
        serial="62002360", host_id="host-uniview", status="BUSY",
        adb_connected=True, adb_state="device", platform="UNISOC",
    )
    dev_mtk = Device(
        serial="AYCGNX6728006525", host_id="host-uniview", status="BUSY",
        adb_connected=True, adb_state="device", platform="MTK",
    )
    db_session.add_all([dev_uni, dev_mtk])
    db_session.commit()

    plan = Plan(name="#1956 展锐仪表盘")
    db_session.add(plan)
    db_session.commit()

    run = PlanRun(
        plan_id=plan.id, status=PlanRunStatus.RUNNING.value,
        plan_snapshot={"plan": {"id": plan.id, "name": plan.name}, "steps": []},
        run_type="MANUAL", triggered_by="tester",
        started_at=_now() - timedelta(minutes=10),
    )
    db_session.add(run)
    db_session.commit()

    job_uni = JobInstance(
        plan_run_id=run.id, plan_id=plan.id,
        device_id=dev_uni.id, host_id=host.id,
        status=JobStatus.COMPLETED.value,
        pipeline_def={"lifecycle": {}},
        started_at=_now() - timedelta(minutes=8),
        ended_at=_now() - timedelta(minutes=1),
    )
    job_mtk = JobInstance(
        plan_run_id=run.id, plan_id=plan.id,
        device_id=dev_mtk.id, host_id=host.id,
        status=JobStatus.COMPLETED.value,
        pipeline_def={"lifecycle": {}},
        started_at=_now() - timedelta(minutes=8),
        ended_at=_now() - timedelta(minutes=1),
    )
    db_session.add_all([job_uni, job_mtk])
    db_session.commit()

    def _sig(sig_id, job, serial, seq, category, path, extra, minutes_ago):
        return JobLogSignal(
            id=sig_id, job_id=job.id, host_id=host.id, device_serial=serial,
            seq_no=seq, category=category, source="reconciler",
            path_on_device=path,
            detected_at=_now() - timedelta(minutes=minutes_ago),
            extra=extra,
        )

    # UNIVIEW（真机形态的 extra：event_subtype 取自 unievent_info 的 event_name）
    uniview_jc = {
        "aee_ts": "2026-09-08_06:59:12.031", "aee_ts_utc": None,
        "event_type": "UNIVIEW", "event_subtype": "Java Crash",
        "package_name": "com.android.camera2", "entry_origin": "runtime",
        "nfs_path": "/mnt/hdd/aee_events/uniview_watcher/0914/62002360/JE.103000004",
        "schema_version": 2,
    }
    uniview_anr = dict(
        uniview_jc,
        event_subtype="ANR", package_name="com.android.nfc",
        nfs_path="/mnt/hdd/aee_events/uniview_watcher/0914/62002360/ANR.103000005",
    )
    aee_je = {
        "event_type": "JE", "event_subtype": "JE",
        "package_name": "com.android.settings", "entry_origin": "runtime",
        "nfs_path": "/mnt/hdd/aee_events/run/62002360/aee_exp/db.01.JE",
        "schema_version": 2,
    }
    aee_anr = {
        "event_type": "ANR", "event_subtype": "ANR",
        "package_name": "com.android.settings", "entry_origin": "runtime",
        "nfs_path": "/mnt/hdd/aee_events/run/62002360/aee_exp/db.02.ANR",
        "schema_version": 2,
    }

    db_session.add_all([
        # 同一物理事件（同 nfs_path）被拉取两次 → 只应计 1 次
        _sig(20001, job_uni, dev_uni.serial, 1, "UNIVIEW", "JE.103000004", uniview_jc, 6),
        _sig(20002, job_uni, dev_uni.serial, 2, "UNIVIEW", "JE.103000004", dict(uniview_jc), 4),
        _sig(20003, job_uni, dev_uni.serial, 3, "UNIVIEW", "ANR.103000005", uniview_anr, 3),
        # 对照：MTK 的 AEE 家族不应受影响，且 ANR 与展锐 ANR 分属不同分组
        _sig(20004, job_mtk, dev_mtk.serial, 1, "AEE", "db.01.JE", aee_je, 5),
        _sig(20005, job_mtk, dev_mtk.serial, 2, "ANR", "db.02.ANR", aee_anr, 2),
    ])
    db_session.commit()

    return {"run": run, "uniview_serial": dev_uni.serial, "mtk_serial": dev_mtk.serial}


def test_uniview_signals_enter_anomaly_dashboard(client, auth_headers, uniview_setup):
    run = uniview_setup["run"]
    resp = client.get(
        f"/api/v1/plan-runs/{run.id}/watcher-summary",
        params={"time_scope": "all"},
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    section = resp.json()["data"]["current_run"]

    # 去重后：展锐 2 条（Java Crash + ANR，重复拉取合并）+ MTK 2 条（JE + ANR）
    assert section["total_events"] == 4, section
    dist = {(item["group"], item["subtype"]): item["count"] for item in section["subtype_distribution"]}
    assert dist[("UNIVIEW", "Java Crash")] == 1, dist
    assert dist[("UNIVIEW", "ANR")] == 1, dist
    # 关键：同名 subtype 走两个分组，互不合并
    assert dist[("AEE", "ANR")] == 1, dist
    assert dist[("AEE", "JE")] == 1, dist

    packages = {row["package_name"]: row for row in section["package_ranking"]}
    assert packages["com.android.camera2"]["total_count"] == 1, packages
    assert packages["com.android.nfc"]["total_count"] == 1, packages
    # 包名细分组带 group，供前端上色/去重
    nfc_breakdown = packages["com.android.nfc"]["subtype_breakdown"]
    assert nfc_breakdown[0]["subtype"] == "ANR"
    assert nfc_breakdown[0]["group"] == "UNIVIEW", nfc_breakdown


def test_dashboard_category_source_is_shared_with_risk_summary():
    """防线：口径必须来自单一真源，不要再在仪表盘里硬编码类别清单。"""
    from backend.services.log_observation import ANOMALY_SIGNAL_CATEGORIES

    assert "UNIVIEW" in ANOMALY_SIGNAL_CATEGORIES

    # #1520 切片后 watcher/AEE 聚合的真源在 services/plan_run_watcher_summary；
    # 守卫跟着所有权走：仍要求单源引用 ANOMALY_SIGNAL_CATEGORIES、禁止硬编码三元组。
    # #2639：先证锚点在（模块再搬家时这条会红并说明「用例已过期」），再判否定形态。
    guard = SourceGuard.of_module(watcher_slice_module).anchored("ANOMALY_SIGNAL_CATEGORIES")
    guard.assert_absent(
        'category.in_(["AEE", "VENDOR_AEE", "ANR"])',
        why="#1956 曾漏掉 UNIVIEW 的硬编码三元组不得再出现",
    )


def test_uniview_reboot_dashboard_filters_normal_and_labels_watchdog(
    client, auth_headers, db_session, tmp_path, monkeypatch,
):
    """#4346：仪表盘细分类型占比与包名榜过滤正常重启，异常重启展示 ap_watchdog_timeout。"""
    normal_dir = tmp_path / "dev-normal" / "Reboot.103000002"
    normal_dir.mkdir(parents=True)
    (normal_dir / "unievent_info").write_text(
        '{"sn":"DEV-NORM","event_count":"0"}\n'
        '{"event_id":"103000002","event_type":"FAULT","event_name":"Boot Category"}\n'
        '{"kick_datetime":"1970-01-01_00:06:02.276","reboot_reason":"unknow_reboot",'
        '"reboot_reason":"Reboot into normal due to download finish"}\n'
        '{"kick_datetime":"2026-11-28_11:30:42.529","reboot_reason":"normalboot",'
        '"reboot_reason":"Reboot into normal"}\n',
        encoding="utf-8",
    )

    watchdog_dir = tmp_path / "dev-watchdog" / "Reboot.103000002"
    watchdog_dir.mkdir(parents=True)
    (watchdog_dir / "001-2026-12-02_21-02-41.tar.gz").write_bytes(b"")
    (watchdog_dir / "unievent_info").write_text(
        '{"sn":"DEV-WDG","event_count":"1"}\n'
        '{"event_id":"103000002","event_type":"FAULT","event_name":"Boot Category"}\n'
        '{"kick_datetime":"2026-12-02_21:02:41.333","event_options":64,'
        '"file_path":["/data/minidump/1/"],"reboot_reason":" ap_watchdog_timeout",'
        '"reboot_reason":"Reboot due to sysdump finish"}\n',
        encoding="utf-8",
    )

    monkeypatch.setattr(
        watcher_slice_module,
        "_resolve_dashboard_local_aee_dir",
        lambda *, nfs_path="", artifact_uri=None: (
            normal_dir if "dev-normal" in nfs_path else (
                watchdog_dir if "dev-watchdog" in nfs_path else None
            )
        ),
    )

    host = Host(
        id="host-reboot-dash", hostname="host-reboot-dash",
        status="ONLINE", ip="10.9.0.2",
        ssh_user="root", ssh_port=22, extra={},
        last_heartbeat=_now(),
    )
    db_session.add(host)
    dev = Device(
        serial="0010NX26BE009600", host_id="host-reboot-dash", status="BUSY",
        adb_connected=True, adb_state="device", platform="UNISOC",
    )
    db_session.add(dev)
    db_session.commit()

    plan = Plan(name="#4346 正常与异常重启区分")
    db_session.add(plan)
    db_session.commit()

    run = PlanRun(
        plan_id=plan.id, status=PlanRunStatus.RUNNING.value,
        plan_snapshot={"plan": {"id": plan.id, "name": plan.name}, "steps": []},
        run_type="MANUAL", triggered_by="tester",
        started_at=_now() - timedelta(minutes=10),
    )
    db_session.add(run)
    db_session.commit()

    job = JobInstance(
        plan_run_id=run.id, plan_id=plan.id,
        device_id=dev.id, host_id=host.id,
        status=JobStatus.COMPLETED.value,
        pipeline_def={"lifecycle": {}},
        started_at=_now() - timedelta(minutes=8),
        ended_at=_now() - timedelta(minutes=1),
    )
    db_session.add(job)
    db_session.commit()

    db_session.add_all([
        JobLogSignal(
            job_id=job.id,
            host_id=host.id,
            device_serial=dev.serial,
            seq_no=1,
            category="UNIVIEW",
            source="reconciler",
            path_on_device="/data/ylog/uniview_exception/Reboot.103000002",
            detected_at=_now() - timedelta(minutes=5),
            extra={
                "event_type": "UNIVIEW",
                "event_subtype": "Boot Category",
                "aee_ts": "2026-11-28_11:30:42.529",
                "nfs_path": str(normal_dir),
                "entry_origin": "runtime",
            },
        ),
        JobLogSignal(
            job_id=job.id,
            host_id=host.id,
            device_serial=dev.serial,
            seq_no=2,
            category="UNIVIEW",
            source="reconciler",
            path_on_device="/data/ylog/uniview_exception/Reboot.103000002",
            detected_at=_now() - timedelta(minutes=3),
            extra={
                "event_type": "UNIVIEW",
                "event_subtype": "Boot Category",
                "aee_ts": "2026-12-02_21:02:41.333",
                "nfs_path": str(watchdog_dir),
                "entry_origin": "runtime",
            },
        ),
    ])
    db_session.commit()

    resp = client.get(
        f"/api/v1/plan-runs/{run.id}/watcher-summary",
        params={"time_scope": "all"},
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    section = resp.json()["data"]["current_run"]

    assert section["total_events"] == 1, section
    dist = {(item["group"], item["subtype"]): item["count"] for item in section["subtype_distribution"]}
    assert dist == {("UNIVIEW", "Reboot"): 1}, dist
    packages = {row["package_name"]: row for row in section["package_ranking"]}
    assert list(packages.keys()) == ["ap_watchdog_timeout"], packages
    assert packages["ap_watchdog_timeout"]["total_count"] == 1


def test_uniview_assert_and_jank_dashboard_normalization(client, auth_headers, db_session):
    """Modem Assert -> Assert/Assert；dmabuf leak (Jank.102200005) -> Jank/dmabuf leak。"""
    host = Host(
        id="host-uni-norm", hostname="host-uni-norm",
        status="ONLINE", ip="10.9.0.3",
        ssh_user="root", ssh_port=22, extra={},
        last_heartbeat=_now(),
    )
    db_session.add(host)
    dev = Device(
        serial="DEV-NORM-1", host_id="host-uni-norm", status="BUSY",
        adb_connected=True, adb_state="device", platform="UNISOC",
    )
    db_session.add(dev)
    db_session.commit()

    plan = Plan(name="UNIVIEW Assert/Jank 口径")
    db_session.add(plan)
    db_session.commit()

    run = PlanRun(
        plan_id=plan.id, status=PlanRunStatus.RUNNING.value,
        plan_snapshot={"plan": {"id": plan.id, "name": plan.name}, "steps": []},
        run_type="MANUAL", triggered_by="tester",
        started_at=_now() - timedelta(minutes=10),
    )
    db_session.add(run)
    db_session.commit()

    job = JobInstance(
        plan_run_id=run.id, plan_id=plan.id,
        device_id=dev.id, host_id=host.id,
        status=JobStatus.COMPLETED.value,
        pipeline_def={"lifecycle": {}},
        started_at=_now() - timedelta(minutes=8),
        ended_at=_now() - timedelta(minutes=1),
    )
    db_session.add(job)
    db_session.commit()

    db_session.add_all([
        JobLogSignal(
            job_id=job.id,
            host_id=host.id,
            device_serial=dev.serial,
            seq_no=1,
            category="UNIVIEW",
            source="reconciler",
            path_on_device="Assert.110000001",
            detected_at=_now() - timedelta(minutes=5),
            extra={
                "event_type": "UNIVIEW",
                "event_subtype": "Modem Assert",
                "aee_ts": "2026-11-26_18:05:22.316",
                "nfs_path": "/mnt/hdd/aee_events/uniview_watcher/1126/DEV-NORM-1/Assert.110000001",
                "entry_origin": "runtime",
            },
        ),
        JobLogSignal(
            job_id=job.id,
            host_id=host.id,
            device_serial=dev.serial,
            seq_no=2,
            category="UNIVIEW",
            source="reconciler",
            path_on_device="Jank.102200005",
            detected_at=_now() - timedelta(minutes=3),
            extra={
                "event_type": "UNIVIEW",
                "event_subtype": "dmabuf leak",
                "aee_ts": "2026-11-29_21:21:33.862",
                "nfs_path": "/mnt/hdd/aee_events/uniview_watcher/1126/DEV-NORM-1/Jank.102200005",
                "entry_origin": "runtime",
            },
        ),
    ])
    db_session.commit()

    resp = client.get(
        f"/api/v1/plan-runs/{run.id}/watcher-summary",
        params={"time_scope": "all"},
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    section = resp.json()["data"]["current_run"]
    dist = {(item["group"], item["subtype"]): item["count"] for item in section["subtype_distribution"]}
    assert dist == {("UNIVIEW", "Assert"): 1, ("UNIVIEW", "Jank"): 1}, dist
    packages = {row["package_name"]: row["total_count"] for row in section["package_ranking"]}
    assert packages == {"Assert": 1, "dmabuf leak": 1}, packages


def test_uniview_reboot_falls_back_to_linked_dle_remote_path(
    client, auth_headers, db_session, tmp_path, monkeypatch,
):
    """信号 nfs_path 指向远端 Host 时，应回退关联 DeviceLogEvent.remote_path 读取 unievent_info。"""
    from backend.models.device_log_event import DeviceLogEvent

    remote_dir = tmp_path / "stp-log" / "devices" / "1904" / "dle-1" / "Reboot.103000002"
    remote_dir.mkdir(parents=True)
    (remote_dir / "unievent_info").write_text(
        '{"sn":"DEV-1904","event_count":"NA"}\n'
        '{"event_id":"103000002","event_type":"FAULT","event_name":"Boot Category"}\n'
        '{"kick_datetime":"1970-01-01_00:03:42.685","reboot_reason":"unknow_reboot",'
        '"reboot_reason":"Reboot into normal due to download finish"}\n',
        encoding="utf-8",
    )

    monkeypatch.setattr(
        watcher_slice_module,
        "_resolve_dashboard_local_aee_dir",
        lambda *, nfs_path="", artifact_uri=None: (
            remote_dir if artifact_uri == str(remote_dir) else None
        ),
    )

    host = Host(
        id="host-1904", hostname="host-1904",
        status="ONLINE", ip="10.9.0.4",
        ssh_user="root", ssh_port=22, extra={},
        last_heartbeat=_now(),
    )
    db_session.add(host)
    dev = Device(
        serial="DEV-1904", host_id="host-1904", status="BUSY",
        adb_connected=True, adb_state="device", platform="UNISOC",
    )
    db_session.add(dev)
    db_session.commit()

    plan = Plan(name="1904 DLE remote_path fallback")
    db_session.add(plan)
    db_session.commit()

    run = PlanRun(
        plan_id=plan.id, status=PlanRunStatus.RUNNING.value,
        plan_snapshot={"plan": {"id": plan.id, "name": plan.name}, "steps": []},
        run_type="MANUAL", triggered_by="tester",
        started_at=_now() - timedelta(minutes=10),
    )
    db_session.add(run)
    db_session.commit()

    job = JobInstance(
        plan_run_id=run.id, plan_id=plan.id,
        device_id=dev.id, host_id=host.id,
        status=JobStatus.COMPLETED.value,
        pipeline_def={"lifecycle": {}},
        started_at=_now() - timedelta(minutes=8),
        ended_at=_now() - timedelta(minutes=1),
    )
    db_session.add(job)
    db_session.commit()

    dle = DeviceLogEvent(
        job_id=job.id,
        plan_run_id=run.id,
        host_id=host.id,
        serial=dev.serial,
        platform="UNISOC",
        event_type="UNIVIEW",
        event_subtype="Boot Category",
        local_path="/mnt/hdd/aee_events/uniview_watcher/1202/DEV-1904/Reboot.103000002",
        remote_path=str(remote_dir),
        detected_at=_now() - timedelta(minutes=5),
    )
    db_session.add(dle)
    db_session.commit()

    db_session.add(
        JobLogSignal(
            job_id=job.id,
            host_id=host.id,
            device_serial=dev.serial,
            device_log_event_id=dle.id,
            seq_no=1,
            category="UNIVIEW",
            source="reconciler",
            path_on_device="/data/ylog/uniview_exception/Reboot.103000002",
            artifact_uri="/mnt/hdd/aee_events/uniview_watcher/1202/DEV-1904/Reboot.103000002",
            detected_at=_now() - timedelta(minutes=5),
            extra={
                "event_type": "UNIVIEW",
                "event_subtype": "Boot Category",
                "aee_ts": "1970-01-01_00:03:42.685",
                "nfs_path": "/mnt/hdd/aee_events/uniview_watcher/1202/DEV-1904/Reboot.103000002",
                "entry_origin": "runtime",
            },
        )
    )
    db_session.commit()

    resp = client.get(
        f"/api/v1/plan-runs/{run.id}/watcher-summary",
        params={"time_scope": "all"},
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    section = resp.json()["data"]["current_run"]
    assert section["total_events"] == 0, section


def test_uniview_reboot_without_tar_gz_is_filtered_out(tmp_path, monkeypatch):
    """Reboot.103000002 目录未生成 .tar.gz 时（如仅记录 unknow_reboot），应视为无效并跳过。"""
    reboot_dir = tmp_path / "Reboot.103000002"
    reboot_dir.mkdir(parents=True)
    (reboot_dir / "unievent_info").write_text(
        '{"sn":"NA","event_count":"NA"}\n'
        '{"event_id":"103000002","event_type":"FAULT","event_name":"Boot Category"}\n'
        '{"kick_datetime":"2026-11-18_14:35:11.562","reboot_reason":"unknow_reboot",'
        '"pmic_info":"pwroff_reason = &write-pwroff,reboot_reason = Charger connected"}\n',
        encoding="utf-8",
    )

    monkeypatch.setattr(
        watcher_slice_module,
        "_resolve_dashboard_local_aee_dir",
        lambda *, nfs_path="", artifact_uri=None: (
            reboot_dir if artifact_uri == str(reboot_dir) else None
        ),
    )

    assert watcher_slice_module._inspect_uniview_reboot_event(
        "UNIVIEW",
        "Boot Category",
        dle_remote_path=str(reboot_dir),
        path_on_device="/data/ylog/uniview_exception/Reboot.103000002",
    ) == (True, None)

    (reboot_dir / "001-2026-11-18_14-35-11.tar.gz").write_bytes(b"")
    assert watcher_slice_module._inspect_uniview_reboot_event(
        "UNIVIEW",
        "Boot Category",
        dle_remote_path=str(reboot_dir),
        path_on_device="/data/ylog/uniview_exception/Reboot.103000002",
    ) == (False, "unknow_reboot")
