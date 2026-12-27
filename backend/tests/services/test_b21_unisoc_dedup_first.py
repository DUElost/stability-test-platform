"""B21-U3/U4（ADR-0062 v2.2 阶段 C / #4529）：控制面展锐双平台 DEDUP_FIRST 全链路测试。

覆盖：
1. 正交开关 `STP_DEDUP_FIRST_UNISOC_*` 校验与 MTK/UNISOC 审批隔离；
2. 展锐 `UNIVIEW` 入库 `UPLOAD_PENDING` 压制（DEDUP_FIRST 与候选保留 `LOCAL`，现行保持提升）；
3. 展锐准入 `unisoc_dedup_first_v1` 能力校验与跨平台旧链副作用隔离；
4. 双平台影子轮次调度（`prepare_shadow_scan` 带 `platform="unisoc"` 与平台串号隔离）；
5. `scan_membership` 解析 `DeviceCount` 列（不误将 `1` 当串号）及 `-match_issues` 路由 `Scan-Result-GT`；
6. `shadow_merge`、`evidence_publication`、`shadow_delivery` 展锐端到端发布、校验与归档；
7. 场景 18 双平台混跑分区消费隔离（`scan_task` / `upload_task` / `_partition_targets` / `run_extract_sync`）。
"""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
import xlwt
from sqlalchemy import select

from backend.agent.contracts.capabilities import SCAN_ROUND_V1, UNISOC_DEDUP_FIRST_V1
from backend.agent.contracts.evidence_layout import dir_sha256_and_size
from backend.core.database import AsyncSessionLocal
from backend.core.settings.scheduler import SchedulerSettings, reset_scheduler_settings_cache
from backend.models.device_log_event import DeviceLogEvent
from backend.models.enums import JobStatus, PlanRunStatus
from backend.models.host import Device, Host
from backend.models.issue_fact import DeliveryVersion, EvidencePublication, PartitionMode
from backend.models.job import JobInstance
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun
from backend.models.plan_run_artifact import PlanRunArtifact
from backend.services import dedup_extract, dedup_scan, evidence_publication, shadow_delivery
from backend.services import issue_fact_store as facts
from backend.services import partition_mode_admission as admission
from backend.services import scan_membership, shadow_merge
from backend.services import shadow_scan_rounds as shadow
from backend.services.agent_device_log_events import (
    DeviceLogEventBatchIn,
    DeviceLogEventIn,
    ingest_agent_device_log_events,
)
from backend.services.device_log_event import resolve_initial_upload_state
from backend.tasks import saq_tasks


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _make_settings(**overrides) -> SchedulerSettings:
    defaults = dict(
        stp_scan_round_shadow_enabled=True,
        stp_dedup_first_enabled=False,
        stp_dedup_first_plan_run_ids="",
        stp_dedup_first_mtk_all_runs=False,
        stp_dedup_first_min_plan_run_id=0,
        stp_dedup_first_unisoc_enabled=False,
        stp_dedup_first_unisoc_plan_run_ids="",
        stp_dedup_first_unisoc_all_runs=False,
        stp_dedup_first_unisoc_min_plan_run_id=0,
    )
    defaults.update(overrides)
    return SchedulerSettings(**defaults)


@pytest.fixture
def unisoc_env(monkeypatch):
    def _configure(
        *,
        mtk_enabled: bool = False,
        mtk_whitelist: list[int] | None = None,
        unisoc_enabled: bool = True,
        unisoc_whitelist: list[int] | None = None,
        unisoc_all_runs: bool = False,
        unisoc_min_run_id: int = 0,
        shadow_enabled: bool = True,
    ):
        monkeypatch.setenv("STP_SCAN_ROUND_SHADOW_ENABLED", "1" if shadow_enabled else "0")
        monkeypatch.setenv("STP_DEDUP_FIRST_ENABLED", "1" if mtk_enabled else "0")
        monkeypatch.setenv(
            "STP_DEDUP_FIRST_PLAN_RUN_IDS",
            ",".join(str(x) for x in (mtk_whitelist or [])),
        )
        monkeypatch.setenv("STP_DEDUP_FIRST_MTK_ALL_RUNS", "0")
        monkeypatch.setenv("STP_DEDUP_FIRST_MIN_PLAN_RUN_ID", "0")
        monkeypatch.setenv("STP_DEDUP_FIRST_UNISOC_ENABLED", "1" if unisoc_enabled else "0")
        monkeypatch.setenv(
            "STP_DEDUP_FIRST_UNISOC_PLAN_RUN_IDS",
            ",".join(str(x) for x in (unisoc_whitelist or [])),
        )
        monkeypatch.setenv("STP_DEDUP_FIRST_UNISOC_ALL_RUNS", "1" if unisoc_all_runs else "0")
        monkeypatch.setenv("STP_DEDUP_FIRST_UNISOC_MIN_PLAN_RUN_ID", str(unisoc_min_run_id))
        reset_scheduler_settings_cache()

    yield _configure
    reset_scheduler_settings_cache()


def _create_host(db, *, capabilities: list[str], status: str = "ONLINE") -> Host:
    now = _now()
    host_id = f"host-u-{uuid4().hex[:8]}"
    octet = int(host_id.split("-")[2][:3], 16)
    address = f"198.51.{octet % 250}.{(octet // 10) % 250}"
    host = Host(
        id=host_id,
        hostname=host_id,
        name=host_id,
        ip=address,
        ip_address=address,
        status=status,
        last_heartbeat=now,
        agent_capabilities=list(capabilities),
        agent_capabilities_reported_at=now,
        agent_capabilities_instance_id=f"inst-{uuid4().hex[:6]}",
    )
    db.add(host)
    db.flush()
    return host


def _create_run(db, *, status: str = PlanRunStatus.RUNNING.value) -> PlanRun:
    plan = Plan(name=f"plan-{uuid4().hex[:6]}", created_by="pytest")
    db.add(plan)
    db.flush()
    run = PlanRun(
        plan_id=plan.id,
        status=status,
        plan_snapshot={},
        run_type="MANUAL",
        triggered_by="pytest",
        started_at=_now() - timedelta(minutes=10),
        ended_at=_now() if status != PlanRunStatus.RUNNING.value else None,
    )
    db.add(run)
    db.flush()
    return run


def _attach_device_job(db, run: PlanRun, host: Host, *, platform: str, serial: str | None = None) -> tuple[Device, JobInstance]:
    dev = Device(
        serial=serial or f"SN-{platform[:3]}-{uuid4().hex[:6]}",
        host_id=host.id,
        status="ONLINE",
        platform=platform,
        model="test",
        tags=[],
    )
    db.add(dev)
    db.flush()
    job = JobInstance(
        plan_run_id=run.id,
        plan_id=run.plan_id,
        device_id=dev.id,
        host_id=host.id,
        status=JobStatus.RUNNING.value if run.status == PlanRunStatus.RUNNING.value else JobStatus.COMPLETED.value,
        pipeline_def={"lifecycle": {"init": [], "teardown": []}},
        started_at=_now() - timedelta(minutes=5),
    )
    db.add(job)
    db.flush()
    return dev, job


def test_orthogonal_unisoc_settings_validation_and_approval():
    with pytest.raises(ValueError, match="STP_DEDUP_FIRST_UNISOC_ENABLED requires STP_SCAN_ROUND_SHADOW_ENABLED"):
        _make_settings(stp_scan_round_shadow_enabled=False, stp_dedup_first_unisoc_enabled=True)

    with pytest.raises(ValueError, match="STP_DEDUP_FIRST_UNISOC_ALL_RUNS requires STP_DEDUP_FIRST_UNISOC_ENABLED"):
        _make_settings(stp_dedup_first_unisoc_enabled=False, stp_dedup_first_unisoc_all_runs=True, stp_dedup_first_unisoc_min_plan_run_id=100)

    with pytest.raises(ValueError, match="STP_DEDUP_FIRST_UNISOC_MIN_PLAN_RUN_ID"):
        _make_settings(stp_dedup_first_unisoc_enabled=True, stp_dedup_first_unisoc_all_runs=True, stp_dedup_first_unisoc_min_plan_run_id=0)

    mtk_only = _make_settings(
        stp_dedup_first_enabled=True,
        stp_dedup_first_mtk_all_runs=True,
        stp_dedup_first_min_plan_run_id=100,
    )
    assert mtk_only.is_dedup_first_enabled("mtk") is True
    assert mtk_only.is_dedup_first_enabled("unisoc") is False
    assert mtk_only.is_dedup_first_run_approved(200, platform="mtk") is True
    assert mtk_only.is_dedup_first_run_approved(200, platform="unisoc") is False

    unisoc_only = _make_settings(
        stp_dedup_first_unisoc_enabled=True,
        stp_dedup_first_unisoc_plan_run_ids="501",
        stp_dedup_first_unisoc_all_runs=True,
        stp_dedup_first_unisoc_min_plan_run_id=600,
    )
    assert unisoc_only.is_dedup_first_enabled("mtk") is False
    assert unisoc_only.is_dedup_first_enabled("unisoc") is True
    assert unisoc_only.is_dedup_first_run_approved(501, platform="unisoc") is True
    assert unisoc_only.is_dedup_first_run_approved(550, platform="unisoc") is False
    assert unisoc_only.is_dedup_first_run_approved(600, platform="unisoc") is True
    assert unisoc_only.is_dedup_first_run_approved(600, platform="mtk") is False


def test_resolve_initial_upload_state_suppress_flag():
    assert resolve_initial_upload_state("UNIVIEW", "LOCAL") == "UPLOAD_PENDING"
    assert resolve_initial_upload_state("UNIVIEW", "LOCAL", suppress_auto_upload=True) == "LOCAL"
    assert resolve_initial_upload_state("UNIVIEW", "DETECTED", suppress_auto_upload=True) == "DETECTED"
    # MTK 与 UNISOC 对称：DEDUP_FIRST/获批候选即使上游误传 UPLOAD_PENDING 也强制压回 LOCAL
    assert resolve_initial_upload_state("AEE", "UPLOAD_PENDING", suppress_auto_upload=True) == "LOCAL"
    assert resolve_initial_upload_state("UNIVIEW", "UPLOAD_PENDING", suppress_auto_upload=True) == "LOCAL"
    assert resolve_initial_upload_state("AEE", "UPLOAD_PENDING", suppress_auto_upload=False) == "UPLOAD_PENDING"


@pytest.mark.asyncio
async def test_mtk_ingest_suppresses_upload_pending_symmetrically_for_dedup_first_and_candidate(
    db_session, monkeypatch,
):
    """MTK DEDUP_FIRST 与获批候选分区必须与展锐对称，在入库入口显式拦截 UPLOAD_PENDING。"""
    host = _create_host(db_session, capabilities=[SCAN_ROUND_V1])
    current_run = _create_run(db_session)
    candidate_run = _create_run(db_session)
    dedup_run = _create_run(db_session)
    facts.insert_partition_mode_if_absent(
        db_session, plan_run_id=dedup_run.id, platform="mtk", mode=facts.PARTITION_MODE_DEDUP_FIRST,
    )
    db_session.commit()

    monkeypatch.setenv("STP_SCAN_ROUND_SHADOW_ENABLED", "true")
    monkeypatch.setenv("STP_DEDUP_FIRST_ENABLED", "true")
    monkeypatch.setenv("STP_DEDUP_FIRST_MTK_ALL_RUNS", "false")
    monkeypatch.setenv("STP_DEDUP_FIRST_PLAN_RUN_IDS", str(candidate_run.id))
    reset_scheduler_settings_cache()

    ev_current_id = str(uuid4())
    ev_cand_id = str(uuid4())
    ev_dedup_id = str(uuid4())
    now_iso = _now().isoformat()

    def _mtk_ev(eid: str, run_id: int, suffix: str) -> DeviceLogEventIn:
        return DeviceLogEventIn(
            id=eid,
            serial=f"SN-MTK-{suffix}",
            platform="MTK",
            event_type="AEE",
            event_subtype="JE",
            detected_at=now_iso,
            state="UPLOAD_PENDING",
            local_path=f"/hdd/X6851_1219_MonkeyAEEinfo/SN-MTK-{suffix}/db.fatal.00.JE",
            occurrence_key=hashlib.sha256(f"mtk-{run_id}-{suffix}".encode()).hexdigest(),
            plan_run_id=run_id,
            host_id=host.id,
        )

    try:
        async with AsyncSessionLocal() as adb:
            await ingest_agent_device_log_events(
                adb,
                DeviceLogEventBatchIn(events=[
                    _mtk_ev(ev_current_id, current_run.id, "cur"),
                    _mtk_ev(ev_cand_id, candidate_run.id, "cand"),
                    _mtk_ev(ev_dedup_id, dedup_run.id, "dedup"),
                ]),
            )
    finally:
        reset_scheduler_settings_cache()

    db_session.expire_all()
    assert db_session.get(DeviceLogEvent, UUID(ev_current_id)).state == "UPLOAD_PENDING"
    assert db_session.get(DeviceLogEvent, UUID(ev_cand_id)).state == "LOCAL"
    assert db_session.get(DeviceLogEvent, UUID(ev_dedup_id)).state == "LOCAL"


@pytest.mark.asyncio
async def test_uniview_ingest_suppresses_upload_pending_for_dedup_first_and_candidate(
    db_session, unisoc_env,
):
    host = _create_host(db_session, capabilities=[SCAN_ROUND_V1, UNISOC_DEDUP_FIRST_V1])
    current_run = _create_run(db_session)
    candidate_run = _create_run(db_session)
    dedup_run = _create_run(db_session)
    facts.insert_partition_mode_if_absent(
        db_session, plan_run_id=dedup_run.id, platform="unisoc", mode=facts.PARTITION_MODE_DEDUP_FIRST,
    )
    db_session.commit()

    unisoc_env(unisoc_enabled=True, unisoc_whitelist=[candidate_run.id])

    ev_current_id = str(uuid4())
    ev_cand_id = str(uuid4())
    ev_dedup_id = str(uuid4())
    now_iso = _now().isoformat()

    def _ev(eid: str, run_id: int, suffix: str) -> DeviceLogEventIn:
        return DeviceLogEventIn(
            id=eid,
            serial=f"SN-UNI-{suffix}",
            platform="UNISOC",
            event_type="UNIVIEW",
            event_subtype="ANR",
            detected_at=now_iso,
            state="LOCAL",
            local_path=f"/hdd/uniview_events/{run_id}/MLY-LX2_16_V361_1218_MonkeyYloginfo/SN-UNI-{suffix}/ANR.103000005-2026-12-18-100000",
            occurrence_key=hashlib.sha256(f"{run_id}-{suffix}".encode()).hexdigest(),
            plan_run_id=run_id,
            host_id=host.id,
        )

    async with AsyncSessionLocal() as adb:
        await ingest_agent_device_log_events(
            adb,
            DeviceLogEventBatchIn(events=[
                _ev(ev_current_id, current_run.id, "cur"),
                _ev(ev_cand_id, candidate_run.id, "cand"),
                _ev(ev_dedup_id, dedup_run.id, "dedup"),
            ]),
        )
        # 幂等重放更新分支也必须保持 LOCAL，不得被打成 UPLOAD_PENDING
        await ingest_agent_device_log_events(
            adb,
            DeviceLogEventBatchIn(events=[_ev(ev_dedup_id, dedup_run.id, "dedup")]),
        )

    db_session.expire_all()
    assert db_session.get(DeviceLogEvent, ev_current_id).state == "UPLOAD_PENDING"
    assert db_session.get(DeviceLogEvent, ev_cand_id).state == "LOCAL"
    assert db_session.get(DeviceLogEvent, ev_dedup_id).state == "LOCAL"


def test_unisoc_admission_requires_unisoc_capability_and_isolates_old_chain_effects(db_session):
    run = _create_run(db_session)
    mtk_only_host = _create_host(db_session, capabilities=[SCAN_ROUND_V1])
    _attach_device_job(db_session, run, mtk_only_host, platform="UNISOC")
    _attach_device_job(db_session, run, mtk_only_host, platform="MTK")
    # MTK 旧链产物不得污染 UNISOC 准入
    db_session.add(PlanRunArtifact(
        plan_run_id=run.id,
        host_id=mtk_only_host.id,
        artifact_type="scan_result_xls",
        storage_uri=f"/mnt/stp-log/dedup/{run.id}/mtk/h1_Result_org.xls",
    ))
    db_session.commit()

    settings = _make_settings(
        stp_dedup_first_enabled=True,
        stp_dedup_first_plan_run_ids=str(run.id),
        stp_dedup_first_unisoc_enabled=True,
        stp_dedup_first_unisoc_plan_run_ids=str(run.id),
    )

    # 缺少 unisoc_dedup_first_v1 → UNISOC 候选被 held（不固化，不失格）
    u_action = admission.partition_action(
        db_session, run.id, platform="unisoc", entrypoint=admission.ENTRY_SHADOW_SWEEP, settings=settings,
    )
    assert (u_action.mode, u_action.held, u_action.reason) == (
        None, True, admission.REASON_CAPABILITY_UNVERIFIED,
    )

    # 同主机 MTK 因已有 /mtk/ 旧链报表 → 仅 MTK 固化 CURRENT
    m_action = admission.partition_action(
        db_session, run.id, platform="mtk", entrypoint=admission.ENTRY_SHADOW_SWEEP, settings=settings,
    )
    assert (m_action.mode, m_action.reason) == ("CURRENT", admission.REASON_OLD_CHAIN_EFFECTS)

    # 主机上报 unisoc_dedup_first_v1 后 → UNISOC 成功固化 DEDUP_FIRST
    mtk_only_host.agent_capabilities = [SCAN_ROUND_V1, UNISOC_DEDUP_FIRST_V1]
    mtk_only_host.agent_capabilities_reported_at = _now()
    mtk_only_host.last_heartbeat = mtk_only_host.agent_capabilities_reported_at
    db_session.commit()

    u_action2 = admission.partition_action(
        db_session, run.id, platform="unisoc", entrypoint=admission.ENTRY_SHADOW_SWEEP, settings=settings,
    )
    db_session.commit()
    assert (u_action2.mode, u_action2.held, u_action2.reason) == (
        "DEDUP_FIRST", False, admission.REASON_OWNER_ADMITTED,
    )


def test_read_report_unisoc_device_count_column_and_match_issues_routing(tmp_path: Path, monkeypatch):
    org_xls = tmp_path / "host1_Result_None_None_MonkeyAEE_SPRD_20261218_org.xls"
    wb = xlwt.Workbook(encoding="utf-8")
    ws = wb.add_sheet("aeeexp")
    headers = [
        "Id", "Path", "Version", "ExpTime", "ExpClass", "ExpType ", "CurProcess",
        "Package", "Detail", "CausedBy", "extraTag", "Count", "Activity", "DeviceCount", "Rom_Ram",
    ]
    for col, name in enumerate(headers):
        ws.write(0, col, name)
    path_val = "/hdd/uniview_events/501/MLY-LX2_16_V361_1218_MonkeyYloginfo/0008NX26C3000254/ANR.103000005-2026-12-18-100000"
    row_vals = [
        0, path_val, "MLY-LX2-16-261126V361", "2026-12-18 10:00:00",
        "ANR", "ANR", "com.demo", "com.demo",
        "Device_id: 0008NX26C3000254\nProcess: com.demo", "Input dispatching timed out",
        "", 1, "", 1, "128GB+8GB",
    ]
    for col, val in enumerate(row_vals):
        ws.write(1, col, val)
    wb.save(str(org_xls))

    mapping_path = tmp_path / "mapping.json"
    mapping_path.write_text(json.dumps({
        "rows": [{"sheet": "aeeexp", "row": 2, "path": path_val, "mapped": True, "dle_id": str(uuid4())}],
    }), encoding="utf-8")
    members_path = tmp_path / "members.json"
    members_path.write_text(json.dumps({
        "schema": "stp.scan_membership",
        "schema_version": "1.0",
        "meta": {"reports": {"org_xls": {"sha256": hashlib.sha256(org_xls.read_bytes()).hexdigest()}}},
        "rows": [{
            "org_row": 1, "path": path_val, "device_id": "0008NX26C3000254",
            "branch": "similarity", "group": "g1",
        }],
        "groups": [{
            "group": "g1", "representative_row": 1, "member_rows": [1],
            "representative_signature": {
                "exp_class": "ANR", "package": "com.demo",
                "caused_by": "Input dispatching timed out",
                "caused_by_norm": "Input dispatching timed out",
            },
        }],
    }), encoding="utf-8")

    parsed = scan_membership.read_report({
        "storage_uri": str(org_xls),
        "mapping_uri": str(mapping_path),
        "membership_uri": str(members_path),
        "host_id": "host1",
    })
    assert parsed["status"] == "OK"
    assert parsed["rows"][0]["serial"] == "0008NX26C3000254"

    # 验证 match_issues(platform="unisoc") 路由至已发布 Scan-Result-GT 并核验 release.json
    tool_dir = tmp_path / "scan_result_gt"
    tool_dir.mkdir()
    fake_script = tool_dir / "scan_result.py"
    fake_script.write_text(
        "import json, sys\n"
        "req = json.loads(open(sys.argv[sys.argv.index('-match_issues')+1]).read())\n"
        "out = sys.argv[sys.argv.index('-o')+1]\n"
        "open(out, 'w').write(json.dumps({'schema':'stp.issue_match_result','schema_version':'1.0',"
        "'results':[{'ref':r['ref'],'branch':'singleton','matched_issue_id':None,'new_group':'u1'} for r in req['rows']]}))\n",
        encoding="utf-8",
    )
    (tool_dir / "release.json").write_text(json.dumps({
        "tool": "scan-result-gt", "version": "2.0.0", "git_commit": "abc1234", "git_dirty": False,
    }), encoding="utf-8")
    monkeypatch.setattr(
        scan_membership,
        "resolve_unisoc_merge_tool",
        lambda: {"python": sys.executable, "script": str(fake_script), "name": "Scan-Result-GT", "version": "2.0.0"},
    )
    req = {
        "schema": "stp.issue_match_request",
        "schema_version": "1.0",
        "existing": [],
        "rows": [{"ref": "r1", "path": path_val, "exp_class": "ANR", "package": "com.demo", "caused_by": "timeout"}],
    }
    resp = scan_membership.match_issues(req, platform="unisoc")
    assert resp["results"][0]["new_group"] == "u1"


def test_unisoc_end_to_end_shadow_scan_merge_evidence_publication_and_delivery(
    db_session, tmp_path: Path, monkeypatch, unisoc_env,
):
    host = _create_host(db_session, capabilities=[SCAN_ROUND_V1, UNISOC_DEDUP_FIRST_V1])
    run = _create_run(db_session, status=PlanRunStatus.RUNNING.value)
    mtk_dev, _ = _attach_device_job(db_session, run, host, platform="MTK", serial="SN-MTK-18")
    uni_dev, uni_job = _attach_device_job(db_session, run, host, platform="UNISOC", serial="0008NX26C3000254")

    folder_name = "MLY-LX2_16_261126V361_1218_MonkeyYloginfo"
    occ_name = "ANR.103000005-2026-12-18-100500"
    occ_key = hashlib.sha256(b"unisoc-e2e-occ-1").hexdigest()
    local_occ_path = f"/hdd/uniview_events/{run.id}/{folder_name}/{uni_dev.serial}/{occ_name}"
    dle = DeviceLogEvent(
        id=uuid4(),
        serial=uni_dev.serial,
        platform="UNISOC",
        event_type="UNIVIEW",
        event_subtype="ANR",
        state="LOCAL",
        local_path=local_occ_path,
        occurrence_key=occ_key,
        plan_run_id=run.id,
        host_id=host.id,
        job_id=uni_job.id,
        detected_at=_now(),
    )
    db_session.add(dle)
    db_session.commit()

    unisoc_env(
        mtk_enabled=True,
        mtk_whitelist=[run.id],
        unisoc_enabled=True,
        unisoc_whitelist=[run.id],
    )
    monkeypatch.setenv("STP_AEE_NFS_ROOT", str(tmp_path))
    monkeypatch.setattr(shadow, "resolve_shared_storage_root", lambda: str(tmp_path))
    monkeypatch.setattr(shadow_delivery, "resolve_shared_storage_root", lambda: str(tmp_path))
    monkeypatch.setattr(evidence_publication, "resolve_shared_storage_root", lambda: str(tmp_path))
    queued = MagicMock()
    monkeypatch.setattr(shadow, "enqueue_sync", queued)

    # 1. Sweep 同时为混合运行的 MTK 与 UNISOC 各自固化 DEDUP_FIRST 并建轮
    shadow.sweep_shadow_scan_rounds()
    modes = dict(
        db_session.execute(
            select(PartitionMode.platform, PartitionMode.mode).where(PartitionMode.plan_run_id == run.id)
        ).all()
    )
    assert modes == {"mtk": "DEDUP_FIRST", "unisoc": "DEDUP_FIRST"}

    u_rounds = facts.list_scan_rounds_for_read(db_session, plan_run_id=run.id, platform="unisoc")
    m_rounds = facts.list_scan_rounds_for_read(db_session, plan_run_id=run.id, platform="mtk")
    assert len(u_rounds) == 1 and len(m_rounds) == 1

    # 2. prepare_shadow_scan 对 UNISOC 仅携带展锐串号 + platform="unisoc"，与 MTK 严格隔离
    u_dispatches = shadow.prepare_shadow_scan(run.id, u_rounds[0].id)
    assert len(u_dispatches) == 1
    assert u_dispatches[0].payload["platform"] == "unisoc"
    assert u_dispatches[0].payload["device_serials"] == [uni_dev.serial]
    assert mtk_dev.serial not in u_dispatches[0].payload["device_serials"]
    assert shadow.verify_shadow_scan_dispatch(run.id, u_rounds[0].id, u_dispatches[0]) == host.agent_capabilities_instance_id

    # 3. 构造终态 FINAL 轮次并运行 shadow_merge + ensure_partition_publications
    run.status = PlanRunStatus.SUCCESS.value
    run.ended_at = _now()
    final_round = facts.record_scan_round(
        db_session,
        plan_run_id=run.id,
        platform="unisoc",
        round_no=2,
        kind=facts.SCAN_ROUND_KIND_FINAL,
        expected_set=[{"host_id": host.id, "platform": "unisoc", "coverage": "MISSING"}],
        input_cutoff_at=_now() + timedelta(hours=1),
    )

    report_dir = tmp_path / "dedup" / str(run.id) / "_rounds" / str(final_round.id) / "unisoc"
    report_dir.mkdir(parents=True, exist_ok=True)
    org_xls = report_dir / f"{host.id}_Result_None_None_MonkeyAEE_SPRD_20261218_org.xls"
    wb = xlwt.Workbook(encoding="utf-8")
    ws = wb.add_sheet("aeeexp")
    for col, name in enumerate([
        "Id", "Path", "Version", "ExpTime", "ExpClass", "ExpType ", "CurProcess",
        "Package", "Detail", "CausedBy", "extraTag", "Count", "Activity", "DeviceCount", "Rom_Ram",
    ]):
        ws.write(0, col, name)
    for col, val in enumerate([
        0, local_occ_path, "MLY-LX2-16-261126V361", "2026-12-18 10:05:00",
        "ANR", "ANR", "com.demo", "com.demo",
        f"Device_id: {uni_dev.serial}", "Input dispatching timed out", "", 1, "", 1, "128GB+8GB",
    ]):
        ws.write(1, col, val)
    wb.save(str(org_xls))

    mapping_file = report_dir / (org_xls.name + ".mapping.json")
    mapping_file.write_text(json.dumps({
        "rows": [{
            "sheet": "aeeexp",
            "row": 2,
            "path": local_occ_path,
            "mapped": True,
            "dle_id": str(dle.id),
            "occurrence_key": occ_key,
            "source": "local",
            "evidence": {"unievent_info": True, "primary_archive": True},
        }],
    }), encoding="utf-8")
    members_file = report_dir / org_xls.name.replace("_org.xls", "_members.json")
    members_file.write_text(json.dumps({
        "schema": "stp.scan_membership",
        "schema_version": "1.0",
        "meta": {"reports": {"org_xls": {"sha256": hashlib.sha256(org_xls.read_bytes()).hexdigest()}}},
        "rows": [{
            "org_row": 1, "path": local_occ_path, "device_id": uni_dev.serial,
            "branch": "singleton", "group": "g1",
        }],
        "groups": [{
            "group": "g1", "representative_row": 1, "member_rows": [1],
            "representative_signature": {
                "exp_class": "ANR", "package": "com.demo",
                "caused_by": "Input dispatching timed out",
                "caused_by_norm": "Input dispatching timed out",
            },
        }],
    }), encoding="utf-8")

    facts.record_scan_round_coverage(
        db_session,
        round_id=final_round.id,
        coverage=[{
            "host_id": host.id,
            "platform": "unisoc",
            "coverage": "RECEIVED",
            "reports": [{
                "host_id": host.id,
                "platform": "unisoc",
                "fact_round_id": final_round.id,
                "empty_receipt": False,
                "storage_uri": str(org_xls),
                "mapping_uri": str(mapping_file),
                "membership_uri": str(members_file),
            }],
        }],
    )
    facts.set_scan_round_status(
        db_session, round_id=final_round.id, status=facts.SCAN_ROUND_STATUS_CLOSED, closed_at=_now(),
    )
    db_session.commit()

    def _fake_matcher(request):
        return {
            "schema": "stp.issue_match_result",
            "schema_version": "1.0",
            "results": [
                {"ref": r["ref"], "branch": "singleton", "matched_issue_id": None, "new_group": "u-new-1"}
                for r in request["rows"]
            ],
        }

    merged = shadow_merge.merge_round(db_session, final_round.id, matcher=_fake_matcher)
    assert merged is not None and merged.merge_status == "OK"
    created_pubs = evidence_publication.ensure_partition_publications(
        db_session, plan_run_id=run.id, platform="unisoc",
    )
    db_session.commit()
    assert created_pubs == 1

    # 4. Agent 拉取 S8 待办：含 platform="unisoc" 且目的路径采用 _MonkeyYloginfo
    tasks = evidence_publication.list_agent_tasks(db_session, host_id=host.id)
    assert len(tasks) == 1
    task = tasks[0]
    assert task["platform"] == "unisoc"
    expected_rel = f"evidence/{run.id}_{folder_name}/{uni_dev.serial}/{occ_name}"
    assert task["destination_rel_path"] == expected_rel

    # 5. Agent 上送代表目录后提交 VERIFIED 回执 → 交付版本登记 + DLE 归档为 ARCHIVED
    dest_dir = tmp_path / expected_rel
    dest_dir.mkdir(parents=True, exist_ok=True)
    (dest_dir / "unievent_info").write_text('{"event_name":"ANR"}\n', encoding="utf-8")
    (dest_dir / "001-2026-12-18_10-05-00.tar.gz").write_bytes(b"tar-payload")
    checksum, size_bytes = dir_sha256_and_size(dest_dir)

    receipt = evidence_publication.record_agent_receipt(
        db_session,
        publication_id=task["publication_id"],
        host_id=host.id,
        dle_id=str(dle.id),
        destination_rel_path=expected_rel,
        state="VERIFIED",
        checksum=checksum,
        size_bytes=size_bytes,
        attempts=1,
    )
    db_session.commit()
    assert receipt["state"] == "VERIFIED"

    version_no = evidence_publication.refresh_delivery_and_archive(run.id, "unisoc")
    assert version_no == 1
    db_session.expire_all()
    assert db_session.get(DeviceLogEvent, dle.id).state == "ARCHIVED"
    dv = db_session.execute(
        select(DeliveryVersion).where(
            DeliveryVersion.plan_run_id == run.id,
            DeliveryVersion.platform == "unisoc",
        )
    ).scalar_one()
    assert dv.primary_folders == [f"{run.id}_{folder_name}"]
    pub_row = db_session.get(EvidencePublication, task["publication_id"])
    assert pub_row.state == "VERIFIED"


@pytest.mark.asyncio
async def test_mixed_run_mtk_current_unisoc_dedup_first_consumer_isolation(db_session, unisoc_env):
    """场景 18：同机混部 MTK=CURRENT + UNISOC=DEDUP_FIRST，两侧消费严格隔离。"""
    host = _create_host(db_session, capabilities=[SCAN_ROUND_V1, UNISOC_DEDUP_FIRST_V1])
    run = _create_run(db_session, status=PlanRunStatus.SUCCESS.value)
    mtk_dev, _ = _attach_device_job(db_session, run, host, platform="MTK", serial="SN-MTK-MIX")
    uni_dev, _ = _attach_device_job(db_session, run, host, platform="UNISOC", serial="SN-UNI-MIX")
    mtk_dle = DeviceLogEvent(
        id=uuid4(), serial=mtk_dev.serial, platform="MTK", event_type="ANR", state="LOCAL",
        local_path="/hdd/aee/db.01.ANR", host_id=host.id, plan_run_id=run.id, detected_at=_now(),
    )
    uni_dle = DeviceLogEvent(
        id=uuid4(), serial=uni_dev.serial, platform="UNISOC", event_type="UNIVIEW", state="LOCAL",
        local_path="/hdd/uniview_events/1/MLY_16_1218_MonkeyYloginfo/SN-UNI-MIX/db.01.ANR",
        host_id=host.id, plan_run_id=run.id, detected_at=_now(),
    )
    db_session.add_all([mtk_dle, uni_dle])
    db_session.commit()

    unisoc_env(mtk_enabled=False, unisoc_enabled=True, unisoc_whitelist=[run.id])

    with patch.object(dedup_extract, "collect_upload_event_dir_names", lambda *_: ["db.01.ANR"]):
        await saq_tasks.upload_task({}, plan_run_id=run.id)

    db_session.expire_all()
    assert db_session.get(DeviceLogEvent, mtk_dle.id).state == "UPLOAD_PENDING"
    assert db_session.get(DeviceLogEvent, uni_dle.id).state == "LOCAL"

    current, dedup, held = dedup_scan._partition_targets(run.id)
    assert current == ["mtk"]
    assert dedup == ["unisoc"]
    assert held == []


@pytest.mark.asyncio
async def test_pure_unisoc_dedup_first_skips_legacy_scan_and_extract(db_session, unisoc_env):
    host = _create_host(db_session, capabilities=[SCAN_ROUND_V1, UNISOC_DEDUP_FIRST_V1])
    run = _create_run(db_session, status=PlanRunStatus.SUCCESS.value)
    _attach_device_job(db_session, run, host, platform="UNISOC", serial="SN-UNI-PURE")
    db_session.commit()

    unisoc_env(mtk_enabled=False, unisoc_enabled=True, unisoc_whitelist=[run.id])

    dispatch = AsyncMock()
    hosts_probe = MagicMock(side_effect=AssertionError("legacy scan should be skipped"))
    with patch("backend.realtime.socketio_server.call_agent_control", dispatch), \
         patch.object(saq_tasks, "_query_hosts_for_scan", hosts_probe):
        await saq_tasks.scan_task({}, plan_run_id=run.id, is_final=True)

    dispatch.assert_not_called()
    hosts_probe.assert_not_called()
    assert dedup_extract.run_extract_sync(run.id) == -3


def test_build_request_includes_exp_type_and_defaults_missing():
    from backend.services.scan_membership import build_request

    existing = [
        {"id": 7, "signature_raw": json.dumps({
            "exp_class": "ANR", "exp_type": "data_app_anr",
            "package": "com.demo", "caused_by": "timeout",
        })},
        {"id": 8, "signature_raw": json.dumps({
            "exp_class": "JE", "package": "com.legacy", "caused_by": "NPE",
        })},
    ]
    groups = [
        {"host_id": 1, "filename": "b.xls", "org_row": 2, "ref": "r2", "path": "/p/2",
         "signature": {"exp_class": "ANR", "exp_type": "system_app_anr",
                       "package": "com.demo", "caused_by": "timeout"}},
        {"host_id": 1, "filename": "a.xls", "org_row": 1, "ref": "r1", "path": "/p/1",
         "signature": {"exp_class": "JE", "package": "com.legacy", "caused_by": "NPE"}},
    ]
    request = build_request(existing, groups)
    assert [(item["issue_id"], item["exp_type"]) for item in request["existing"]] == [
        ("7", "data_app_anr"), ("8", "")]
    assert [(row["ref"], row["exp_type"]) for row in request["rows"]] == [
        ("r1", ""), ("r2", "system_app_anr")]
