"""V2-S3-U3 根任务树三维投影与双平台统一 JIRA 交付引擎测试（ADR-0077 D1/D2）。

覆盖：
1. 三维投影状态机（执行态 x 日志收敛态 x 交付态）与只读性；
2. 强门禁（未确认缺口拒绝 / 确认后缺口清单原样写入 manifest 与复核工作簿封面）；
3. 双平台 MTK/UNISOC x build_version 切片、PG 事实真实 Count/DeviceCount 去重、
   缺失 build_version 显性缺口（不以 unknown 伪造）、标准 15 列预览表与
   PENDING_EXPORT:// 占位、多页签复核工作簿；
4. root_plan_run_id 统一入口、单 plan_run_id 兼容解析所属根树、取消 20 Run 上限；
5. 冻结产物完整性（manifest_sha256、下载白名单、篡改检测）与 EXPORTED 投影。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from typing import Any, Optional
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
import xlrd

from backend.api.schemas.delivery_v2 import (
    DeliveryV2PackageListItemOut,
    DeliveryV2PackageOut,
    DeliveryV2ProjectionOut,
)
from backend.core.database import normalize_async_database_url
from backend.models.delivery_v2 import V2DeliveryPackage
from backend.models.enums import JobStatus, PlanRunStatus
from backend.models.host import Device, Host
from backend.models.issue_fact import IssueOccurrence, IssueSignature
from backend.models.job import JobInstance
from backend.models.log_funnel_v2 import V2JobStreamState, V2LogOccurrence
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun
from backend.services.delivery_v2 import (
    DELIVERY_STATE_EXPORTED,
    DELIVERY_STATE_NOT_READY,
    DELIVERY_STATE_PENDING_EXPORT,
    DELIVERY_STATE_READY,
    EXECUTION_STATE_FINISHING,
    EXECUTION_STATE_RUNNING,
    EXECUTION_STATE_SETTLED,
    LOG_STATE_COLLECTING,
    LOG_STATE_CONVERGED,
    LOG_STATE_CONVERGED_WITH_GAPS,
    LOG_STATE_CONVERGING,
    PACKAGE_STATUS_EXPORTED,
    PACKAGE_STATUS_PENDING_EXPORT,
    DeliveryV2Error,
    build_root_tree_projection,
    compute_manifest_sha256,
    create_freeze_package,
    get_freeze_package_detail,
    list_freeze_packages,
    resolve_freeze_package_download_file,
)
from backend.services.jira_handoff_identity import FORM_COLUMNS


@pytest.fixture
async def async_db_factory(db_session):  # noqa: ARG001
    async_url = normalize_async_database_url(os.environ["TEST_DATABASE_URL"])
    engine = create_async_engine(async_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()


async def _create_plan(factory: async_sessionmaker[AsyncSession]) -> int:
    async with factory() as session:
        plan = Plan(name=f"v2-delivery-plan-{uuid.uuid4().hex[:8]}", timeout_seconds=3600)
        session.add(plan)
        await session.commit()
        return int(plan.id)


async def _create_run(
    factory: async_sessionmaker[AsyncSession],
    *,
    plan_id: int,
    root_plan_run_id: Optional[int] = None,
    parent_plan_run_id: Optional[int] = None,
    status: str = PlanRunStatus.SUCCESS.value,
    terminal_effects_state: Optional[str] = "done",
    chain_role: str = "root",
    chain_index: int = 0,
    started_at: Optional[datetime] = None,
) -> int:
    async with factory() as session:
        run = PlanRun(
            plan_id=plan_id,
            status=status,
            plan_snapshot={"plan": {"name": "delivery-plan"}, "steps": []},
            run_type="MANUAL",
            root_plan_run_id=root_plan_run_id,
            parent_plan_run_id=parent_plan_run_id,
            chain_role=chain_role,
            chain_index=chain_index,
            terminal_effects_state=terminal_effects_state,
            started_at=started_at or datetime.now(timezone.utc),
            total_job_count=0,
        )
        session.add(run)
        await session.commit()
        return int(run.id)


async def _add_job(
    factory: async_sessionmaker[AsyncSession],
    *,
    plan_id: int,
    plan_run_id: int,
    root_plan_run_id: int,
    host_id: str,
    serial: str,
    job_status: str = JobStatus.COMPLETED.value,
    stream: Optional[dict[str, Any]] = None,
    occurrences: Optional[list[dict[str, Any]]] = None,
) -> int:
    occ_specs = list(occurrences or [])
    now = datetime.now(timezone.utc)
    async with factory() as session:
        host = await session.get(Host, host_id)
        if host is None:
            host = Host(
                id=host_id,
                hostname=host_id,
                status="ONLINE",
                ip_address="198.51.100.10",
            )
            session.add(host)
            await session.flush()
        device = Device(
            serial=serial,
            host_id=host_id,
            status="BUSY",
            adb_connected=True,
            lease_generation=1,
        )
        session.add(device)
        await session.flush()
        job = JobInstance(
            plan_run_id=plan_run_id,
            plan_id=plan_id,
            device_id=device.id,
            host_id=host_id,
            status=job_status,
            pipeline_def={"lifecycle": {"init": [], "patrol": [], "teardown": []}},
        )
        session.add(job)
        await session.flush()

        if stream is not None:
            clean = {
                "collector_health_status": "OK",
                "health_alert_active": False,
                "log_stream_final_seq": len(occ_specs),
                "log_occurrence_count": len(occ_specs),
                "log_stream_complete": True,
                "max_received_seq": len(occ_specs),
                "received_occurrence_count": len(occ_specs),
                "terminal_status": job_status,
                "completed_at": now,
                "baseline_frozen_at": now,
            }
            clean.update(stream)
            session.add(V2JobStreamState(
                job_id=int(job.id),
                plan_run_id=plan_run_id,
                root_plan_run_id=root_plan_run_id,
                host_id=host_id,
                device_serial=serial,
                platform=str(stream.get("platform", "MTK")),
                collector_health_status=str(clean["collector_health_status"]),
                health_alert_active=bool(clean["health_alert_active"]),
                max_received_seq=int(clean["max_received_seq"]),
                received_occurrence_count=int(clean["received_occurrence_count"]),
                log_stream_final_seq=clean["log_stream_final_seq"],
                log_occurrence_count=clean["log_occurrence_count"],
                log_stream_complete=clean["log_stream_complete"],
                terminal_status=clean["terminal_status"],
                completed_at=clean["completed_at"],
                baseline_frozen_at=clean["baseline_frozen_at"],
            ))

        for seq, spec in enumerate(occ_specs, start=1):
            platform = str(spec.get("platform", "MTK")).upper()
            build_version = str(spec.get("build_version", "MLD-NX2-16-V150"))
            build_missing = bool(spec.get("build_version_missing", not build_version.strip()))
            issue_sig = str(spec.get("issue_signature", "mtk|JE|com.demo.app|detail"))
            event_subtype = str(spec.get("event_subtype", "JE"))
            normalized_key = issue_sig[:512]
            sig = (
                await session.execute(
                    select(IssueSignature).where(
                        IssueSignature.platform == platform,
                        IssueSignature.event_type == event_subtype,
                        IssueSignature.normalized_key == normalized_key,
                    )
                )
            ).scalar_one_or_none()
            occurred_at = spec.get("occurred_at") or now
            if sig is None:
                sig = IssueSignature(
                    signature_raw=issue_sig,
                    normalized_key=normalized_key,
                    platform=platform,
                    event_type=event_subtype,
                    issue_keys=[],
                    first_seen_at=occurred_at,
                    last_seen_at=occurred_at,
                )
                session.add(sig)
                await session.flush()
            occ_key = str(spec.get("occurrence_key") or f"occ-{uuid.uuid4().hex[:24]}")
            occ_serial = str(spec.get("serial", serial))
            issue_occ = IssueOccurrence(
                signature_id=int(sig.id),
                occurrence_key=occ_key,
                serial=occ_serial,
                build_version=build_version if not build_missing else None,
                risk_level=str(spec.get("risk_level", "A")),
                observed_at=occurred_at,
                first_seen_source="local",
                first_seen_plan_run_id=plan_run_id,
            )
            session.add(issue_occ)
            await session.flush()
            session.add(V2LogOccurrence(
                occurrence_key=occ_key,
                plan_run_id=plan_run_id,
                root_plan_run_id=root_plan_run_id,
                job_id=int(job.id),
                host_id=host_id,
                device_serial=occ_serial,
                platform=platform,
                build_version=build_version if not build_missing else "",
                build_version_missing=build_missing,
                issue_signature_id=int(sig.id),
                issue_occurrence_id=int(issue_occ.id),
                issue_signature=issue_sig,
                event_subtype=event_subtype,
                process_name=str(spec.get("process_name", "com.demo.app")),
                risk_level=str(spec.get("risk_level", "A")),
                event_dir_name=str(spec.get("event_dir_name", f"JE.{1000 + seq}")),
                summary_excerpt=str(spec.get("summary_excerpt", "excerpt")),
                occurred_at=occurred_at,
                collector_health=str(spec.get("collector_health", "OK")),
                execution_epoch=int(spec.get("execution_epoch", 1)),
                lease_fencing_token=int(spec.get("lease_fencing_token", 1)),
                stream_seq=int(spec.get("stream_seq", seq)),
                is_representative=bool(spec.get("is_representative", False)),
                upload_state=str(spec.get("upload_state", "NONE")),
                upload_bucket=spec.get("upload_bucket"),
                upload_object_key=spec.get("upload_object_key"),
                upload_sha256=spec.get("upload_sha256"),
                upload_size_bytes=spec.get("upload_size_bytes"),
                zstd_verified=bool(spec.get("zstd_verified", False)),
                upload_verified_at=spec.get("upload_verified_at"),
            ))
        await session.commit()
        return int(job.id)


def _verified_spec(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "platform": "MTK",
        "build_version": "MLD-NX2-16-V150",
        "issue_signature": "mtk|JE|com.demo.app|detail",
        "event_subtype": "JE",
        "process_name": "com.demo.app",
        "risk_level": "A",
        "event_dir_name": "JE.1001",
        "summary_excerpt": "NullPointerException",
        "is_representative": True,
        "upload_state": "VERIFIED",
        "upload_bucket": "stp-evidence",
        "upload_object_key": "runs/1/evidence/mtk/abc.tar.zst",
        "upload_sha256": "a" * 64,
        "upload_size_bytes": 2048,
        "zstd_verified": True,
        "upload_verified_at": datetime.now(timezone.utc),
    }
    base.update(overrides)
    return base


async def _seed_clean_single_job_tree(
    factory: async_sessionmaker[AsyncSession],
    *,
    occurrences: Optional[list[dict[str, Any]]] = None,
) -> tuple[int, int, int]:
    plan_id = await _create_plan(factory)
    root_id = await _create_run(factory, plan_id=plan_id, chain_role="root")
    occ = occurrences if occurrences is not None else [_verified_spec()]
    job_id = await _add_job(
        factory,
        plan_id=plan_id,
        plan_run_id=root_id,
        root_plan_run_id=root_id,
        host_id=f"h-delivery-{uuid.uuid4().hex[:6]}",
        serial=f"SER-D-{uuid.uuid4().hex[:6]}",
        stream={},
        occurrences=occ,
    )
    return plan_id, root_id, job_id


# ── 1. 三维投影状态机与交付态 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_projection_three_states_and_exported_projection(
    async_db_factory, tmp_path,
):
    plan_id, root_id, job_id = await _seed_clean_single_job_tree(async_db_factory)

    async with async_db_factory() as session:
        proj = await build_root_tree_projection(session, plan_run_id=root_id)
    assert proj["root_plan_run_id"] == root_id
    assert proj["execution_state"] == EXECUTION_STATE_SETTLED
    assert proj["log_convergence_state"] == LOG_STATE_CONVERGED
    assert proj["delivery_state"] == DELIVERY_STATE_READY
    assert proj["requires_gap_confirmation"] is False
    assert proj["gaps"] == []
    assert proj["execution"]["jobs_terminal"] == 1
    assert proj["log_convergence"]["stream_converged_jobs"] == 1
    assert proj["log_convergence"]["representative_groups_verified"] == 1
    assert proj["log_convergence"]["slices"][0]["platform"] == "mtk"
    assert proj["log_convergence"]["slices"][0]["issue_count"] == 1
    assert proj["latest_package"] is None
    DeliveryV2ProjectionOut.model_validate(proj)

    async with async_db_factory() as session:
        manifest = await create_freeze_package(
            session, root_plan_run_id=root_id, storage_root=str(tmp_path),
            username="tester",
        )
    assert manifest["status"] == PACKAGE_STATUS_PENDING_EXPORT
    assert manifest["delivery_state"] == PACKAGE_STATUS_PENDING_EXPORT
    assert len(manifest["manifest_sha256"]) == 64
    assert manifest["manifest_sha256"] == compute_manifest_sha256(manifest)
    assert manifest["confirm_known_gaps"] is False
    DeliveryV2PackageOut.model_validate(manifest)
    assert len(manifest["slices"]) == 1
    slice_entry = manifest["slices"][0]
    assert slice_entry["platform"] == "mtk"
    assert slice_entry["build_version"] == "MLD-NX2-16-V150"
    assert slice_entry["issues"][0]["preview_path"].startswith("PENDING_EXPORT://")
    assert slice_entry["issues"][0]["count"] == 1
    assert slice_entry["issues"][0]["device_count"] == 1

    async with async_db_factory() as session:
        proj2 = await build_root_tree_projection(session, root_plan_run_id=root_id)
    assert proj2["delivery_state"] == DELIVERY_STATE_PENDING_EXPORT
    assert proj2["latest_package"]["package_id"] == manifest["package_id"]

    # B 段执行器（V2-S3-U4）回填 EXPORTED 后，投影与详情均反映终态
    async with async_db_factory() as session:
        row = (
            await session.execute(
                select(V2DeliveryPackage).where(
                    V2DeliveryPackage.package_id == manifest["package_id"]
                )
            )
        ).scalar_one()
        row.status = PACKAGE_STATUS_EXPORTED
        row.exported_at = datetime.now(timezone.utc)
        await session.commit()
    async with async_db_factory() as session:
        proj3 = await build_root_tree_projection(session, plan_run_id=root_id)
        detail = await get_freeze_package_detail(
            session, manifest["package_id"], storage_root=str(tmp_path),
        )
    assert proj3["delivery_state"] == DELIVERY_STATE_EXPORTED
    assert detail["status"] == PACKAGE_STATUS_EXPORTED
    assert detail["delivery_state"] == PACKAGE_STATUS_EXPORTED
    assert detail["exported_at"] is not None
    DeliveryV2PackageOut.model_validate(detail)
    DeliveryV2ProjectionOut.model_validate(proj3)


@pytest.mark.asyncio
async def test_projection_execution_finishing_and_not_ready(async_db_factory):
    plan_id = await _create_plan(async_db_factory)
    root_id = await _create_run(
        async_db_factory, plan_id=plan_id,
        status=PlanRunStatus.SUCCESS.value,
        terminal_effects_state="pending",
    )
    await _add_job(
        async_db_factory, plan_id=plan_id, plan_run_id=root_id,
        root_plan_run_id=root_id,
        host_id=f"h-eff-{uuid.uuid4().hex[:6]}",
        serial=f"SER-E-{uuid.uuid4().hex[:6]}",
        stream={}, occurrences=[_verified_spec()],
    )
    async with async_db_factory() as session:
        proj = await build_root_tree_projection(session, root_plan_run_id=root_id)
    assert proj["execution_state"] == EXECUTION_STATE_FINISHING
    assert proj["log_convergence_state"] == LOG_STATE_CONVERGED
    assert proj["delivery_state"] == DELIVERY_STATE_NOT_READY
    assert proj["requires_gap_confirmation"] is True
    assert any(g["code"] == "terminal_effects_pending" for g in proj["gaps"])


# ── 2. 强门禁与缺口诚实 ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_gate_blocks_unconfirmed_and_writes_gaps_into_manifest_and_cover(
    async_db_factory, tmp_path,
):
    plan_id = await _create_plan(async_db_factory)
    root_id = await _create_run(async_db_factory, plan_id=plan_id)
    job_id = await _add_job(
        async_db_factory, plan_id=plan_id, plan_run_id=root_id,
        root_plan_run_id=root_id,
        host_id=f"h-gate-{uuid.uuid4().hex[:6]}",
        serial=f"SER-G-{uuid.uuid4().hex[:6]}",
        job_status=JobStatus.RUNNING.value,
        stream=None,
        occurrences=[_verified_spec()],
    )

    # a) 采集进行中（RUNNING / COLLECTING）必须拒绝无确认冻结
    async with async_db_factory() as session:
        proj = await build_root_tree_projection(session, plan_run_id=root_id)
        with pytest.raises(DeliveryV2Error) as exc_info:
            await create_freeze_package(
                session, root_plan_run_id=root_id, storage_root=str(tmp_path),
            )
    assert proj["execution_state"] == EXECUTION_STATE_RUNNING
    assert proj["log_convergence_state"] == LOG_STATE_COLLECTING
    assert proj["delivery_state"] == DELIVERY_STATE_NOT_READY
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "delivery_freeze_requires_gap_confirmation"
    assert exc_info.value.payload["gaps"] == proj["gaps"]

    # b) 作业终态但水位未对齐（CONVERGING）仍拒绝
    async with async_db_factory() as session:
        job = await session.get(JobInstance, job_id)
        job.status = JobStatus.COMPLETED.value
        session.add(V2JobStreamState(
            job_id=job_id, plan_run_id=root_id, root_plan_run_id=root_id,
            host_id=job.host_id, device_serial="SER-G", platform="MTK",
            collector_health_status="OK", health_alert_active=False,
            log_stream_final_seq=5, log_occurrence_count=5,
            log_stream_complete=True, max_received_seq=2,
            received_occurrence_count=2,
            terminal_status=JobStatus.COMPLETED.value,
            completed_at=datetime.now(timezone.utc),
        ))
        await session.commit()
    async with async_db_factory() as session:
        proj2 = await build_root_tree_projection(session, plan_run_id=root_id)
        assert proj2["log_convergence_state"] == LOG_STATE_CONVERGING
        assert any(g["code"] == "stream_watermark_behind" for g in proj2["gaps"])
        with pytest.raises(DeliveryV2Error) as exc2:
            await create_freeze_package(
                session, root_plan_run_id=root_id, storage_root=str(tmp_path),
            )
    assert exc2.value.status_code == 409

    # c) 水位对齐但采集健康告警未解除（CONVERGED_WITH_GAPS），确认后可冻结且缺口原样落盘
    async with async_db_factory() as session:
        st = (
            await session.execute(
                select(V2JobStreamState).where(V2JobStreamState.job_id == job_id)
            )
        ).scalar_one()
        st.max_received_seq = 5
        st.received_occurrence_count = 5
        st.collector_health_status = "PERMISSION_DENIED"
        st.health_alert_active = True
        await session.commit()
    async with async_db_factory() as session:
        proj3 = await build_root_tree_projection(session, plan_run_id=root_id)
        assert proj3["log_convergence_state"] == LOG_STATE_CONVERGED_WITH_GAPS
        assert any(g["code"] == "collector_health_unresolved" for g in proj3["gaps"])
        with pytest.raises(DeliveryV2Error) as exc3:
            await create_freeze_package(
                session, root_plan_run_id=root_id, storage_root=str(tmp_path),
            )
    assert exc3.value.status_code == 409

    async with async_db_factory() as session:
        manifest = await create_freeze_package(
            session, root_plan_run_id=root_id, confirm_known_gaps=True,
            storage_root=str(tmp_path), username="tester",
        )
    assert manifest["confirm_known_gaps"] is True
    assert manifest["log_convergence_state"] == LOG_STATE_CONVERGED_WITH_GAPS
    assert manifest["gaps"] == proj3["gaps"]
    assert any(g["code"] == "collector_health_unresolved" for g in manifest["gaps"])
    assert all(
        "collector_health_unresolved" not in json.dumps(s)
        or s["issues"] == []
        for s in manifest["slices"]
    )  # 缺口仅承载于 manifest.gaps，不被伪装成无问题

    # 复核工作簿封面必须带缺口清单原文与确认标记
    async with async_db_factory() as session:
        path, _, _ = await resolve_freeze_package_download_file(
            session, manifest["package_id"], "review_workbook",
            slice_key=manifest["slices"][0]["slice_key"], storage_root=str(tmp_path),
        )
    wb = xlrd.open_workbook(str(path))
    cover = wb.sheet_by_name("概览")
    cover_text = " | ".join(str(cover.cell_value(r, c)) for r in range(cover.nrows) for c in range(cover.ncols))
    assert "确认带已知缺口冻结" in cover_text
    assert "是" in cover_text
    assert "collector_health_unresolved" in cover_text


# ── 3. 双平台 x Build 切片、真实去重口径与缺失 Build 缺口 ───────────────────────


@pytest.mark.asyncio
async def test_dual_platform_build_slices_dedup_and_tamper_detection(
    async_db_factory, tmp_path,
):
    plan_id = await _create_plan(async_db_factory)
    t0 = datetime(2026, 12, 18, 1, 0, tzinfo=timezone.utc)
    root_id = await _create_run(
        async_db_factory, plan_id=plan_id, started_at=t0,
        chain_role="root",
    )
    child_id = await _create_run(
        async_db_factory, plan_id=plan_id, root_plan_run_id=root_id,
        parent_plan_run_id=root_id, started_at=t0 + timedelta(minutes=5),
        chain_role="catchup", chain_index=1,
    )
    serial_a = f"SER-A-{uuid.uuid4().hex[:6]}"
    serial_b = f"SER-B-{uuid.uuid4().hex[:6]}"
    sig_a = "mtk|JE|com.demo.a|sig-a"
    sig_b = "mtk|ANR|com.demo.b|sig-b"
    sig_c = "unisoc|ANR|com.demo.c|sig-c"
    sig_d = "mtk|JE|com.demo.d|sig-d"

    root_occs = [
        _verified_spec(
            issue_signature=sig_a, event_dir_name="JE.2001",
            serial=serial_a, occurred_at=t0 + timedelta(minutes=10),
            occurrence_key="occ-a-root-1",
            upload_object_key="runs/root/evidence/mtk/a.tar.zst",
        ),
        _verified_spec(
            issue_signature=sig_a, event_dir_name="JE.2002",
            serial=serial_a, occurred_at=t0 + timedelta(minutes=11),
            is_representative=False, upload_state="NONE", zstd_verified=False,
            upload_bucket=None, upload_object_key=None, upload_sha256=None,
            upload_size_bytes=None, upload_verified_at=None,
            occurrence_key="occ-a-root-2",
        ),
        _verified_spec(
            issue_signature=sig_b, event_dir_name="ANR.3001",
            serial=serial_a, build_version="MLD-NX2-16-V151",
            risk_level="S", event_subtype="ANR",
            occurred_at=t0 + timedelta(minutes=12),
            occurrence_key="occ-b-root-1",
            upload_object_key="runs/root/evidence/mtk/b.tar.zst",
        ),
        _verified_spec(
            platform="UNISOC", issue_signature=sig_c, event_subtype="ANR",
            process_name="com.demo.c", risk_level="B",
            build_version="P532AA-V56", event_dir_name="ANR.4001",
            serial=serial_a, occurred_at=t0 + timedelta(minutes=13),
            occurrence_key="occ-c-root-1",
            upload_object_key="runs/root/evidence/unisoc/c.tar.zst",
        ),
        _verified_spec(
            issue_signature=sig_d, event_dir_name="JE.5001",
            build_version="", build_version_missing=True,
            serial=serial_a, occurred_at=t0 + timedelta(minutes=14),
            occurrence_key="occ-d-root-1",
            upload_object_key="runs/root/evidence/mtk/d.tar.zst",
        ),
    ]
    await _add_job(
        async_db_factory, plan_id=plan_id, plan_run_id=root_id,
        root_plan_run_id=root_id,
        host_id=f"h-root-{uuid.uuid4().hex[:6]}", serial=serial_a,
        stream={}, occurrences=root_occs,
    )
    child_occs = [
        # 同签名 sig_a 同 Build V150 跨 Run 重复发生：真实 Count=3 / DeviceCount=2
        _verified_spec(
            issue_signature=sig_a, event_dir_name="JE.2003",
            serial=serial_b, occurred_at=t0 + timedelta(minutes=20),
            is_representative=False, upload_state="NONE", zstd_verified=False,
            upload_bucket=None, upload_object_key=None, upload_sha256=None,
            upload_size_bytes=None, upload_verified_at=None,
            occurrence_key="occ-a-child-1",
        ),
        # 基线事件（早于根树最早 started_at，用于基线标注口径）
        _verified_spec(
            issue_signature=sig_a, event_dir_name="JE.2000",
            serial=serial_b, occurred_at=t0 - timedelta(hours=2),
            is_representative=False, upload_state="NONE", zstd_verified=False,
            upload_bucket=None, upload_object_key=None, upload_sha256=None,
            upload_size_bytes=None, upload_verified_at=None,
            occurrence_key="occ-a-child-2",
        ),
    ]
    await _add_job(
        async_db_factory, plan_id=plan_id, plan_run_id=child_id,
        root_plan_run_id=root_id,
        host_id=f"h-child-{uuid.uuid4().hex[:6]}", serial=serial_b,
        stream={}, occurrences=child_occs,
    )

    async with async_db_factory() as session:
        proj = await build_root_tree_projection(session, root_plan_run_id=root_id)
    assert proj["execution_state"] == EXECUTION_STATE_SETTLED
    assert proj["log_convergence_state"] == LOG_STATE_CONVERGED_WITH_GAPS
    assert proj["delivery_state"] == DELIVERY_STATE_READY
    assert any(g["code"] == "build_version_missing" for g in proj["gaps"])
    assert proj["requires_gap_confirmation"] is True
    assert len(proj["log_convergence"]["slices"]) == 4
    assert proj["log_convergence"]["occurrence_count"] == 7
    assert proj["log_convergence"]["build_version_missing_occurrence_count"] == 1

    async with async_db_factory() as session:
        with pytest.raises(DeliveryV2Error) as exc_info:
            await create_freeze_package(
                session, root_plan_run_id=root_id, storage_root=str(tmp_path),
            )
    assert exc_info.value.status_code == 409

    async with async_db_factory() as session:
        manifest = await create_freeze_package(
            session, root_plan_run_id=root_id, confirm_known_gaps=True,
            storage_root=str(tmp_path), username="tester",
        )
    assert manifest["gaps"] == proj["gaps"]
    assert len(manifest["slices"]) == 4
    by_key = {(s["platform"], s["build_version"]): s for s in manifest["slices"]}
    assert set(by_key) == {
        ("mtk", "MLD-NX2-16-V150"),
        ("mtk", "MLD-NX2-16-V151"),
        ("unisoc", "P532AA-V56"),
        ("mtk", ""),
    }

    v150 = by_key[("mtk", "MLD-NX2-16-V150")]
    assert v150["issue_count"] == 1
    assert v150["occurrence_count"] == 4
    assert v150["device_count"] == 2
    issue_a = v150["issues"][0]
    assert issue_a["issue_signature"] == sig_a
    assert issue_a["count"] == 4
    assert issue_a["device_count"] == 2
    assert sorted(issue_a["device_ids"]) == sorted([serial_a, serial_b])
    assert issue_a["source_runs"] == sorted([root_id, child_id])
    assert issue_a["baseline_class"] == "mixed"
    assert issue_a["representative"]["upload_state"] == "VERIFIED"
    assert issue_a["representative"]["evidence_tier"] == "evidence"
    assert issue_a["preview_path"].startswith("PENDING_EXPORT://mtk/")

    v151 = by_key[("mtk", "MLD-NX2-16-V151")]
    assert v151["issue_count"] == 1
    assert v151["issues"][0]["risk_level"] == "S"
    assert v151["issues"][0]["count"] == 1

    unisoc = by_key[("unisoc", "P532AA-V56")]
    assert unisoc["issue_count"] == 1
    assert unisoc["issues"][0]["issue_signature"] == sig_c
    assert unisoc["artifacts"]["preview_xls"]["filename"].startswith(
        "preview_Result_None_None_MonkeyAEE_SPRD_"
    )

    missing_build = by_key[("mtk", "")]
    assert missing_build["build_version_missing"] is True
    assert missing_build["build_version"] == ""
    assert "missing_build" in missing_build["build_slug"]

    # 标准 15 列预览表与 PENDING_EXPORT:// 占位（逐切片核对）
    async with async_db_factory() as session:
        for slice_entry in manifest["slices"]:
            path, _, _ = await resolve_freeze_package_download_file(
                session, manifest["package_id"], "preview_xls",
                slice_key=slice_entry["slice_key"], storage_root=str(tmp_path),
            )
            wb = xlrd.open_workbook(str(path))
            sheet = wb.sheet_by_name("aeeexp")
            header = [sheet.cell_value(0, c) for c in range(sheet.ncols)]
            assert tuple(header) == FORM_COLUMNS
            assert sheet.nrows == 1 + slice_entry["issue_count"]
            for r in range(1, sheet.nrows):
                assert str(sheet.cell_value(r, 1)).startswith("PENDING_EXPORT://")
                assert str(sheet.cell_value(r, 2)) == slice_entry["build_version"]
            # 多页签复核工作簿
            review_path, _, _ = await resolve_freeze_package_download_file(
                session, manifest["package_id"], "review_workbook",
                slice_key=slice_entry["slice_key"], storage_root=str(tmp_path),
            )
            review_wb = xlrd.open_workbook(str(review_path))
            assert {
                "概览", "问题汇总", "代表证据清单", "全部发生", "口径说明",
            }.issubset(set(review_wb.sheet_names()))

    # 列表与详情 + manifest_sha256 校验
    async with async_db_factory() as session:
        items = await list_freeze_packages(session, root_plan_run_id=root_id)
        detail = await get_freeze_package_detail(
            session, manifest["package_id"], storage_root=str(tmp_path),
        )
    assert len(items) == 1
    assert items[0]["package_id"] == manifest["package_id"]
    assert items[0]["slice_count"] == 4
    assert items[0]["issue_count_total"] == 4
    assert detail["manifest_sha256"] == manifest["manifest_sha256"]
    DeliveryV2PackageListItemOut.model_validate(items[0])
    DeliveryV2PackageOut.model_validate(detail)

    # 篡改预览表 → 下载 sha256 校验拒绝
    async with async_db_factory() as session:
        preview_path, _, _ = await resolve_freeze_package_download_file(
            session, manifest["package_id"], "preview_xls",
            slice_key=v150["slice_key"], storage_root=str(tmp_path),
        )
    original = preview_path.read_bytes()
    preview_path.write_bytes(original + b"tampered")
    async with async_db_factory() as session:
        with pytest.raises(DeliveryV2Error) as exc_tamper:
            await resolve_freeze_package_download_file(
                session, manifest["package_id"], "preview_xls",
                slice_key=v150["slice_key"], storage_root=str(tmp_path),
            )
    assert exc_tamper.value.status_code == 500
    assert exc_tamper.value.code == "delivery_artifact_corrupted"
    preview_path.write_bytes(original)

    # 篡改 manifest → 详情与下载均拒绝
    manifest_path = tmp_path / "_meta" / "handoff" / manifest["package_id"] / "manifest.json"
    original_manifest = manifest_path.read_bytes()
    tampered = json.loads(original_manifest)
    tampered["gaps"] = []
    manifest_path.write_bytes(json.dumps(tampered).encode("utf-8"))
    async with async_db_factory() as session:
        with pytest.raises(DeliveryV2Error) as exc_m:
            await get_freeze_package_detail(
                session, manifest["package_id"], storage_root=str(tmp_path),
            )
    assert exc_m.value.status_code == 500
    assert exc_m.value.code == "delivery_manifest_corrupted"
    manifest_path.write_bytes(original_manifest)


# ── 4. 统一 root_plan_run_id 入口 / 单 Run 兼容 / 取消 20 Run 上限 ──────────────


@pytest.mark.asyncio
async def test_single_plan_run_id_compat_and_over_20_run_tree_allowed(
    async_db_factory, tmp_path,
):
    plan_id = await _create_plan(async_db_factory)
    root_id = await _create_run(
        async_db_factory, plan_id=plan_id, chain_role="root",
    )
    started = datetime.now(timezone.utc)
    last_child_id = root_id
    for idx in range(20):
        last_child_id = await _create_run(
            async_db_factory, plan_id=plan_id,
            root_plan_run_id=root_id, parent_plan_run_id=root_id,
            chain_role="catchup", chain_index=idx + 1,
            started_at=started + timedelta(seconds=idx),
        )
    await _add_job(
        async_db_factory, plan_id=plan_id, plan_run_id=last_child_id,
        root_plan_run_id=root_id,
        host_id=f"h-many-{uuid.uuid4().hex[:6]}",
        serial=f"SER-M-{uuid.uuid4().hex[:6]}",
        stream={}, occurrences=[_verified_spec()],
    )

    async with async_db_factory() as session:
        proj = await build_root_tree_projection(session, plan_run_id=last_child_id)
    assert proj["root_plan_run_id"] == root_id
    assert len(proj["plan_run_ids"]) == 21
    assert proj["execution_state"] == EXECUTION_STATE_SETTLED
    assert proj["log_convergence_state"] == LOG_STATE_CONVERGED
    assert proj["requires_gap_confirmation"] is False

    async with async_db_factory() as session:
        manifest = await create_freeze_package(
            session, plan_run_id=last_child_id, storage_root=str(tmp_path),
        )
    assert manifest["root_plan_run_id"] == root_id
    assert len(manifest["plan_run_ids"]) == 21
    assert len(manifest["slices"]) == 1
    assert manifest["slices"][0]["issues"][0]["source_runs"] == [last_child_id]


# ── 5. 空事实树拒绝冻结（422）────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_clean_tree_without_occurrences_rejects_freeze_422(async_db_factory, tmp_path):
    plan_id = await _create_plan(async_db_factory)
    root_id = await _create_run(async_db_factory, plan_id=plan_id)
    async with async_db_factory() as session:
        proj = await build_root_tree_projection(session, root_plan_run_id=root_id)
        assert proj["execution_state"] == EXECUTION_STATE_SETTLED
        assert proj["log_convergence_state"] == LOG_STATE_CONVERGED
        assert proj["delivery_state"] == DELIVERY_STATE_READY
        with pytest.raises(DeliveryV2Error) as exc_info:
            await create_freeze_package(
                session, root_plan_run_id=root_id, storage_root=str(tmp_path),
            )
    assert exc_info.value.status_code == 422
    assert exc_info.value.code == "delivery_no_occurrences"
