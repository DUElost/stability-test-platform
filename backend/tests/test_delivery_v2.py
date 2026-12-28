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
import logging
import os
from types import SimpleNamespace
from typing import Any, Optional
import uuid

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
import xlrd

from backend.api.routes.auth import get_current_active_user_async
from backend.api.routes.delivery_v2 import router as delivery_v2_router
from backend.api.schemas.delivery_v2 import (
    DeliveryV2PackageListItemOut,
    DeliveryV2PackageOut,
    DeliveryV2ProjectionOut,
)
from backend.core.database import get_async_db, get_db, normalize_async_database_url
from backend.models.delivery_v2 import V2DeliveryPackage
from backend.models.enums import JobStatus, PlanRunStatus
from backend.models.host import Device, Host
from backend.models.issue_fact import IssueOccurrence, IssueSignature
from backend.models.job import JobInstance
from backend.models.log_funnel_v2 import V2JobStreamState, V2LogOccurrence
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun
from backend.services import delivery_v2 as delivery_v2_module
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
from backend.services.jira_handoff_builder import list_handoff_bundles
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
            platform_raw = str(spec.get("platform", "MTK"))
            platform = platform_raw.strip().upper() or "UNSPECIFIED"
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
                platform=platform_raw,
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


async def _build_api_app(async_db_factory, *, authed: bool = True) -> FastAPI:
    app = FastAPI()
    app.include_router(delivery_v2_router)

    async def _override_async_db():
        async with async_db_factory() as session:
            yield session

    app.dependency_overrides[get_async_db] = _override_async_db
    if authed:
        app.dependency_overrides[get_current_active_user_async] = lambda: SimpleNamespace(
            id=None, username="qa_owner", role="admin", is_active=True,
        )
    else:
        def _dummy_sync_db():
            yield None

        app.dependency_overrides[get_db] = _dummy_sync_db
    return app


def _api_client(app: FastAPI) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    )


# ── 6. 第 1 轮独立复核回归（R1–R5 + N1–N4）─────────────────────────────────────


@pytest.mark.asyncio
async def test_r1_detached_child_occurrences_do_not_pollute_root(async_db_factory, tmp_path):
    plan_id = await _create_plan(async_db_factory)
    root_id = await _create_run(async_db_factory, plan_id=plan_id, chain_role="root")
    child_id = await _create_run(
        async_db_factory, plan_id=plan_id, root_plan_run_id=root_id,
        parent_plan_run_id=root_id, chain_role="catchup", chain_index=1,
    )
    await _add_job(
        async_db_factory, plan_id=plan_id, plan_run_id=root_id,
        root_plan_run_id=root_id,
        host_id=f"h-r1-root-{uuid.uuid4().hex[:6]}",
        serial=f"SER-R1A-{uuid.uuid4().hex[:6]}",
        stream={}, occurrences=[_verified_spec(build_version="MLD-NX2-16-V150")],
    )
    await _add_job(
        async_db_factory, plan_id=plan_id, plan_run_id=child_id,
        root_plan_run_id=root_id,
        host_id=f"h-r1-child-{uuid.uuid4().hex[:6]}",
        serial=f"SER-R1B-{uuid.uuid4().hex[:6]}",
        stream={},
        occurrences=[_verified_spec(
            build_version="", build_version_missing=True,
            is_representative=False, upload_state="NONE",
            zstd_verified=False, upload_bucket=None, upload_object_key=None,
            upload_sha256=None, upload_size_bytes=None, upload_verified_at=None,
            issue_signature="mtk|JE|com.child|detail",
        )],
    )
    # 按 ADR-0070 D3.3 detach：只改 PlanRun 指针与角色，历史发生 anchor 保持 root_id
    async with async_db_factory() as session:
        child = await session.get(PlanRun, child_id)
        child.parent_plan_run_id = None
        child.root_plan_run_id = child_id
        child.chain_role = "root"
        await session.commit()

    async with async_db_factory() as session:
        proj = await build_root_tree_projection(session, root_plan_run_id=root_id)
    assert proj["plan_run_ids"] == [root_id]
    assert proj["log_convergence"]["occurrence_count"] == 1
    assert proj["log_convergence"]["slices"][0]["build_version"] == "MLD-NX2-16-V150"
    assert proj["gaps"] == []
    assert proj["requires_gap_confirmation"] is False

    async with async_db_factory() as session:
        manifest = await create_freeze_package(
            session, root_plan_run_id=root_id, storage_root=str(tmp_path),
        )
    assert manifest["plan_run_ids"] == [root_id]
    assert len(manifest["slices"]) == 1
    issue = manifest["slices"][0]["issues"][0]
    assert issue["source_runs"] == [root_id]
    assert issue["count"] == 1
    assert manifest["gaps"] == []


@pytest.mark.asyncio
async def test_r2_freeze_snapshot_is_consistent_under_concurrent_insert(
    async_db_factory, tmp_path, monkeypatch,
):
    plan_id, root_id, _job_id = await _seed_clean_single_job_tree(async_db_factory)
    original_loader = delivery_v2_module._load_projection_snapshot
    injected = {"done": False}

    async def _wrapped_loader(session, root, runs):
        snapshot = await original_loader(session, root, runs)
        if not injected["done"]:
            injected["done"] = True
            async with async_db_factory() as other:
                occ = (
                    await other.execute(select(V2LogOccurrence).limit(1))
                ).scalar_one()
                now = datetime.now(timezone.utc)
                bad_occ_key = f"occ-bad-{uuid.uuid4().hex[:16]}"
                bad_issue_occ = IssueOccurrence(
                    signature_id=int(occ.issue_signature_id),
                    occurrence_key=bad_occ_key,
                    serial="SER-BAD",
                    build_version=None,
                    risk_level="B",
                    observed_at=now,
                    first_seen_source="local",
                    first_seen_plan_run_id=int(occ.plan_run_id),
                )
                other.add(bad_issue_occ)
                await other.flush()
                other.add(V2LogOccurrence(
                    occurrence_key=bad_occ_key,
                    plan_run_id=int(occ.plan_run_id),
                    root_plan_run_id=int(occ.root_plan_run_id),
                    job_id=int(occ.job_id),
                    host_id=str(occ.host_id),
                    device_serial="SER-BAD",
                    platform=str(occ.platform),
                    build_version="",
                    build_version_missing=True,
                    issue_signature_id=int(occ.issue_signature_id),
                    issue_occurrence_id=int(bad_issue_occ.id),
                    issue_signature=str(occ.issue_signature),
                    event_subtype=str(occ.event_subtype),
                    process_name=str(occ.process_name),
                    risk_level="B",
                    event_dir_name="JE.BAD",
                    summary_excerpt="concurrent bad row",
                    occurred_at=now,
                    collector_health="OK",
                    execution_epoch=1,
                    lease_fencing_token=1,
                    stream_seq=2,
                    is_representative=False,
                    upload_state="NONE",
                    zstd_verified=False,
                ))
                await other.commit()
        return snapshot

    monkeypatch.setattr(delivery_v2_module, "_load_projection_snapshot", _wrapped_loader)
    async with async_db_factory() as session:
        manifest = await create_freeze_package(
            session, root_plan_run_id=root_id, storage_root=str(tmp_path),
        )
    assert injected["done"] is True
    # 门禁与切片共享同一快照：新提交的坏发生不进入冻结包，manifest 自洽
    assert manifest["log_convergence_state"] == LOG_STATE_CONVERGED
    assert manifest["confirm_known_gaps"] is False
    assert manifest["gaps"] == []
    assert len(manifest["slices"]) == 1
    sl = manifest["slices"][0]
    assert sl["build_version"] == "MLD-NX2-16-V150"
    assert sl["build_version_missing"] is False
    assert sl["occurrence_count"] == 1
    assert all(
        issue["representative"]["upload_state"] == "VERIFIED"
        for issue in sl["issues"]
    )
    assert all("occ-bad-" not in key for issue in sl["issues"] for key in issue["member_occurrence_keys"])


@pytest.mark.asyncio
async def test_r2_cross_table_repeatable_read_blocks_mid_snapshot_torn_read(
    async_db_factory, tmp_path,
):
    """并发事务在 SELECT V2JobStreamState 与 SELECT V2LogOccurrence 之间提交时，
    PostgreSQL REPEATABLE READ READ ONLY 快照必须钉住跨表一致性，杜绝读到旧
    V2JobStreamState(received=1/OK) + 新 V2LogOccurrence(2 条) 导致的门禁穿透。
    """
    plan_id, root_id, job_id = await _seed_clean_single_job_tree(async_db_factory)
    injected = {"done": False}

    async with async_db_factory() as session:
        original_execute = session.execute

        async def _intercept_execute(statement, *args, **kwargs):
            res = await original_execute(statement, *args, **kwargs)
            sql_text = str(statement)
            if not injected["done"] and "v2_job_stream_state" in sql_text:
                injected["done"] = True
                async with async_db_factory() as other:
                    st = (
                        await other.execute(
                            select(V2JobStreamState).where(
                                V2JobStreamState.job_id == job_id
                            )
                        )
                    ).scalar_one()
                    occ = (
                        await other.execute(
                            select(V2LogOccurrence).where(
                                V2LogOccurrence.job_id == job_id
                            )
                        )
                    ).scalar_one()
                    # 同签名、合法 build 的第 2 条非代表发生 + 流计数超限与健康降级；
                    # 若未开启 REPEATABLE READ，随后的 SELECT V2LogOccurrence 会读到 2 条
                    # 但沿用旧 V2JobStreamState（received=1 == expected=1, OK），击穿 409 门禁。
                    st.received_occurrence_count = 2
                    st.max_received_seq = 2
                    st.collector_health_status = "PERMISSION_DENIED"
                    st.health_alert_active = True
                    now = datetime.now(timezone.utc)
                    occ_key2 = f"occ-torn-{uuid.uuid4().hex[:16]}"
                    issue_occ2 = IssueOccurrence(
                        signature_id=int(occ.issue_signature_id),
                        occurrence_key=occ_key2,
                        serial=str(occ.device_serial),
                        build_version=str(occ.build_version),
                        risk_level="A",
                        observed_at=now,
                        first_seen_source="local",
                        first_seen_plan_run_id=int(occ.plan_run_id),
                    )
                    other.add(issue_occ2)
                    await other.flush()
                    other.add(V2LogOccurrence(
                        occurrence_key=occ_key2,
                        plan_run_id=int(occ.plan_run_id),
                        root_plan_run_id=int(occ.root_plan_run_id),
                        job_id=int(occ.job_id),
                        host_id=str(occ.host_id),
                        device_serial=str(occ.device_serial),
                        platform=str(occ.platform),
                        build_version=str(occ.build_version),
                        build_version_missing=False,
                        issue_signature_id=int(occ.issue_signature_id),
                        issue_occurrence_id=int(issue_occ2.id),
                        issue_signature=str(occ.issue_signature),
                        event_subtype=str(occ.event_subtype),
                        process_name=str(occ.process_name),
                        risk_level="A",
                        event_dir_name="JE.TORN",
                        summary_excerpt="mid-snapshot concurrent occurrence",
                        occurred_at=now,
                        collector_health="OK",
                        execution_epoch=1,
                        lease_fencing_token=1,
                        stream_seq=2,
                        is_representative=False,
                        upload_state="NONE",
                        zstd_verified=False,
                    ))
                    await other.commit()
            return res

        session.execute = _intercept_execute  # type: ignore[method-assign]
        manifest = await create_freeze_package(
            session, root_plan_run_id=root_id, storage_root=str(tmp_path),
        )

    assert injected["done"] is True
    # T1 单一 MVCC 快照自洽：未撕裂读到 T2 的第 2 条发生
    assert manifest["gaps"] == []
    assert manifest["log_convergence_state"] == LOG_STATE_CONVERGED
    assert manifest["slices"][0]["occurrence_count"] == 1
    assert manifest["slices"][0]["issues"][0]["count"] == 1

    # 冻结后的下一次投影（T2）完整可见新提交的 2 条发生与两项缺口
    async with async_db_factory() as session:
        proj_after = await build_root_tree_projection(session, root_plan_run_id=root_id)
    assert proj_after["log_convergence"]["occurrence_count"] == 2
    assert proj_after["log_convergence_state"] == LOG_STATE_CONVERGED_WITH_GAPS
    gap_codes = {g["code"] for g in proj_after["gaps"]}
    assert "stream_count_mismatch" in gap_codes
    assert "collector_health_unresolved" in gap_codes


@pytest.mark.asyncio
async def test_r3_active_job_collector_health_blindness_reported_and_persisted(
    async_db_factory, tmp_path,
):
    plan_id = await _create_plan(async_db_factory)
    root_id = await _create_run(
        async_db_factory, plan_id=plan_id, status=PlanRunStatus.RUNNING.value,
        terminal_effects_state=None,
    )
    blind_job = await _add_job(
        async_db_factory, plan_id=plan_id, plan_run_id=root_id,
        root_plan_run_id=root_id,
        host_id=f"h-r3a-{uuid.uuid4().hex[:6]}",
        serial=f"SER-R3A-{uuid.uuid4().hex[:6]}",
        job_status=JobStatus.RUNNING.value,
        stream={
            "collector_health_status": "PERMISSION_DENIED",
            "health_alert_active": True,
            "log_stream_final_seq": None,
            "log_occurrence_count": None,
        },
        occurrences=[_verified_spec()],
    )
    fresh_job = await _add_job(
        async_db_factory, plan_id=plan_id, plan_run_id=root_id,
        root_plan_run_id=root_id,
        host_id=f"h-r3b-{uuid.uuid4().hex[:6]}",
        serial=f"SER-R3B-{uuid.uuid4().hex[:6]}",
        job_status=JobStatus.RUNNING.value,
        stream={
            "collector_health_status": "UNSPECIFIED",
            "health_alert_active": False,
            "log_stream_final_seq": None,
            "log_occurrence_count": None,
        },
        occurrences=[],
    )
    async with async_db_factory() as session:
        proj = await build_root_tree_projection(session, plan_run_id=root_id)
    assert proj["log_convergence_state"] == LOG_STATE_COLLECTING
    assert proj["log_convergence"]["jobs_with_stream_state"] == 2
    health_gaps = [
        g for g in proj["gaps"] if g["code"] == "collector_health_unresolved"
    ]
    assert [int(g["job_id"]) for g in health_gaps] == [blind_job]
    assert all(int(g["job_id"]) != fresh_job for g in health_gaps)

    async with async_db_factory() as session:
        with pytest.raises(DeliveryV2Error) as exc_info:
            await create_freeze_package(
                session, root_plan_run_id=root_id, storage_root=str(tmp_path),
            )
    assert exc_info.value.status_code == 409
    async with async_db_factory() as session:
        manifest = await create_freeze_package(
            session, root_plan_run_id=root_id, confirm_known_gaps=True,
            storage_root=str(tmp_path),
        )
    assert any(
        g["code"] == "collector_health_unresolved" and int(g["job_id"]) == blind_job
        for g in manifest["gaps"]
    )
    async with async_db_factory() as session:
        path, _, _ = await resolve_freeze_package_download_file(
            session, manifest["package_id"], "review_workbook",
            slice_key=manifest["slices"][0]["slice_key"], storage_root=str(tmp_path),
        )
    wb = xlrd.open_workbook(str(path))
    cover = wb.sheet_by_name("概览")
    text = " | ".join(
        str(cover.cell_value(r, c)) for r in range(cover.nrows) for c in range(cover.ncols)
    )
    assert "collector_health_unresolved" in text


@pytest.mark.asyncio
async def test_r4_mixed_case_platform_merges_slices_and_verified_representative(
    async_db_factory, tmp_path,
):
    plan_id = await _create_plan(async_db_factory)
    root_id = await _create_run(async_db_factory, plan_id=plan_id)
    serial = f"SER-R4-{uuid.uuid4().hex[:6]}"
    sig = "mtk|JE|com.r4|detail"
    await _add_job(
        async_db_factory, plan_id=plan_id, plan_run_id=root_id,
        root_plan_run_id=root_id,
        host_id=f"h-r4-{uuid.uuid4().hex[:6]}", serial=serial,
        stream={},
        occurrences=[
            _verified_spec(platform="MTK", issue_signature=sig, serial=serial),
            _verified_spec(
                platform="mtk", issue_signature=sig, serial=serial,
                is_representative=False, upload_state="NONE",
                zstd_verified=False, upload_bucket=None, upload_object_key=None,
                upload_sha256=None, upload_size_bytes=None, upload_verified_at=None,
            ),
        ],
    )
    async with async_db_factory() as session:
        proj = await build_root_tree_projection(session, root_plan_run_id=root_id)
    assert len(proj["log_convergence"]["slices"]) == 1
    assert proj["log_convergence"]["slices"][0]["platform"] == "mtk"
    assert proj["log_convergence"]["slices"][0]["issue_count"] == 1
    assert proj["log_convergence"]["slices"][0]["occurrence_count"] == 2
    assert proj["log_convergence"]["representative_groups_verified"] == 1
    assert proj["log_convergence"]["representative_groups_missing"] == 0
    assert proj["log_convergence_state"] == LOG_STATE_CONVERGED
    assert proj["gaps"] == []
    assert proj["requires_gap_confirmation"] is False

    async with async_db_factory() as session:
        manifest = await create_freeze_package(
            session, root_plan_run_id=root_id, storage_root=str(tmp_path),
        )
    assert len(manifest["slices"]) == 1
    sl = manifest["slices"][0]
    assert sl["platform"] == "mtk"
    assert sl["issue_count"] == 1
    assert sl["issues"][0]["count"] == 2
    assert sl["issues"][0]["representative"]["upload_state"] == "VERIFIED"


@pytest.mark.asyncio
async def test_r5_count_overrun_is_gap_not_stuck_and_none_count_is_explicit(
    async_db_factory, tmp_path,
):
    # Case A: received > expected（不可逆超限）→ CONVERGED_WITH_GAPS，非永久 CONVERGING
    plan_id, root_id, _job_id = await _seed_clean_single_job_tree(async_db_factory)
    async with async_db_factory() as session:
        st = (
            await session.execute(select(V2JobStreamState))
        ).scalars().one()
        st.log_stream_final_seq = 1
        st.log_occurrence_count = 1
        st.max_received_seq = 3
        st.received_occurrence_count = 3
        st.log_stream_complete = True
        await session.commit()
    async with async_db_factory() as session:
        proj = await build_root_tree_projection(session, root_plan_run_id=root_id)
    assert proj["log_convergence_state"] == LOG_STATE_CONVERGED_WITH_GAPS
    assert proj["delivery_state"] == DELIVERY_STATE_READY
    assert any(g["code"] == "stream_count_mismatch" for g in proj["gaps"])
    assert proj["requires_gap_confirmation"] is True
    async with async_db_factory() as session:
        with pytest.raises(DeliveryV2Error) as exc_info:
            await create_freeze_package(
                session, root_plan_run_id=root_id, storage_root=str(tmp_path),
            )
    assert exc_info.value.status_code == 409
    async with async_db_factory() as session:
        manifest = await create_freeze_package(
            session, root_plan_run_id=root_id, confirm_known_gaps=True,
            storage_root=str(tmp_path),
        )
    assert any(g["code"] == "stream_count_mismatch" for g in manifest["gaps"])

    # Case B: log_occurrence_count=None 必须显式成缺口，不可静默按 0
    plan2 = await _create_plan(async_db_factory)
    root2 = await _create_run(async_db_factory, plan_id=plan2)
    await _add_job(
        async_db_factory, plan_id=plan2, plan_run_id=root2,
        root_plan_run_id=root2,
        host_id=f"h-r5b-{uuid.uuid4().hex[:6]}",
        serial=f"SER-R5B-{uuid.uuid4().hex[:6]}",
        stream={
            "log_stream_final_seq": 1,
            "log_occurrence_count": None,
            "log_stream_complete": True,
            "max_received_seq": 1,
            "received_occurrence_count": 0,
        },
        occurrences=[_verified_spec()],
    )
    async with async_db_factory() as session:
        proj2 = await build_root_tree_projection(session, root_plan_run_id=root2)
    assert proj2["log_convergence_state"] == LOG_STATE_CONVERGED_WITH_GAPS
    assert any(g["code"] == "log_occurrence_count_missing" for g in proj2["gaps"])


@pytest.mark.asyncio
async def test_n1_review_workbook_overflows_sheets_without_biff8_crash(
    async_db_factory, tmp_path, monkeypatch,
):
    monkeypatch.setattr(delivery_v2_module, "_XLWT_MAX_DATA_ROWS", 2)
    serial = f"SER-N1-{uuid.uuid4().hex[:6]}"
    sig = "mtk|JE|com.n1|detail"
    occs = [
        _verified_spec(issue_signature=sig, serial=serial, event_dir_name=f"JE.{3000 + idx}")
        for idx in range(4)
    ]
    for idx in range(1, len(occs)):
        occs[idx] = {
            **occs[idx],
            "is_representative": False,
            "upload_state": "NONE",
            "zstd_verified": False,
            "upload_bucket": None,
            "upload_object_key": None,
            "upload_sha256": None,
            "upload_size_bytes": None,
            "upload_verified_at": None,
        }
    plan_id = await _create_plan(async_db_factory)
    root_id = await _create_run(async_db_factory, plan_id=plan_id)
    await _add_job(
        async_db_factory, plan_id=plan_id, plan_run_id=root_id,
        root_plan_run_id=root_id,
        host_id=f"h-n1-{uuid.uuid4().hex[:6]}", serial=serial,
        stream={}, occurrences=occs,
    )
    async with async_db_factory() as session:
        manifest = await create_freeze_package(
            session, root_plan_run_id=root_id, storage_root=str(tmp_path),
        )
    async with async_db_factory() as session:
        path, _, _ = await resolve_freeze_package_download_file(
            session, manifest["package_id"], "review_workbook",
            slice_key=manifest["slices"][0]["slice_key"], storage_root=str(tmp_path),
        )
    wb = xlrd.open_workbook(str(path))
    names = set(wb.sheet_names())
    assert "全部发生" in names
    assert "全部发生_2" in names


@pytest.mark.asyncio
async def test_n2_v1_list_skips_v2_manifests_silently(
    async_db_factory, tmp_path, caplog,
):
    plan_id, root_id, _job_id = await _seed_clean_single_job_tree(async_db_factory)
    async with async_db_factory() as session:
        await create_freeze_package(
            session, root_plan_run_id=root_id, storage_root=str(tmp_path),
        )
    with caplog.at_level(logging.WARNING, logger="backend.services.jira_handoff_builder"):
        bundles = list_handoff_bundles(storage_root=str(tmp_path))
    assert bundles == []
    assert not any(
        "skipping unreadable or corrupted handoff manifest" in rec.getMessage()
        for rec in caplog.records
    )


@pytest.mark.asyncio
async def test_n4_unsupported_platform_filename_and_bad_clock_baseline(
    async_db_factory, tmp_path,
):
    plan_id = await _create_plan(async_db_factory)
    root_id = await _create_run(async_db_factory, plan_id=plan_id)
    await _add_job(
        async_db_factory, plan_id=plan_id, plan_run_id=root_id,
        root_plan_run_id=root_id,
        host_id=f"h-n4-{uuid.uuid4().hex[:6]}",
        serial=f"SER-N4-{uuid.uuid4().hex[:6]}",
        stream={},
        occurrences=[_verified_spec(
            platform="OTHER", build_version="V1",
            occurred_at=datetime(1970, 1, 1, tzinfo=timezone.utc),
        )],
    )
    async with async_db_factory() as session:
        proj = await build_root_tree_projection(session, root_plan_run_id=root_id)
    assert proj["log_convergence_state"] == LOG_STATE_CONVERGED_WITH_GAPS
    assert any(g["code"] == "unsupported_platform" for g in proj["gaps"])
    async with async_db_factory() as session:
        manifest = await create_freeze_package(
            session, root_plan_run_id=root_id, confirm_known_gaps=True,
            storage_root=str(tmp_path),
        )
    sl = manifest["slices"][0]
    assert sl["platform"] == "other"
    assert "_OTHER_" in sl["artifacts"]["preview_xls"]["filename"]
    assert sl["issues"][0]["baseline_class"] == "current_only"
    assert any(g["code"] == "unsupported_platform" for g in manifest["gaps"])


@pytest.mark.asyncio
async def test_n4_download_fails_closed_when_artifact_sha_missing(
    async_db_factory, tmp_path,
):
    plan_id, root_id, _job_id = await _seed_clean_single_job_tree(async_db_factory)
    async with async_db_factory() as session:
        manifest = await create_freeze_package(
            session, root_plan_run_id=root_id, storage_root=str(tmp_path),
        )
    bundle_dir = tmp_path / "_meta" / "handoff" / manifest["package_id"]
    manifest_path = bundle_dir / "manifest.json"
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    raw["slices"][0]["artifacts"]["preview_xls"]["sha256"] = ""
    new_sha = compute_manifest_sha256(raw)
    raw["manifest_sha256"] = new_sha
    manifest_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    async with async_db_factory() as session:
        row = (
            await session.execute(
                select(V2DeliveryPackage).where(
                    V2DeliveryPackage.package_id == manifest["package_id"]
                )
            )
        ).scalar_one()
        row.manifest_sha256 = new_sha
        await session.commit()
    async with async_db_factory() as session:
        with pytest.raises(DeliveryV2Error) as exc_info:
            await resolve_freeze_package_download_file(
                session, manifest["package_id"], "preview_xls",
                slice_key=manifest["slices"][0]["slice_key"],
                storage_root=str(tmp_path),
            )
    assert exc_info.value.status_code == 500
    assert exc_info.value.code == "delivery_artifact_corrupted"


@pytest.mark.asyncio
async def test_http_delivery_v2_routes_end_to_end(async_db_factory, tmp_path, monkeypatch):
    monkeypatch.setenv("STP_AEE_NFS_ROOT", str(tmp_path))
    plan_id, root_id, _job_id = await _seed_clean_single_job_tree(async_db_factory)

    # 未认证 → 401
    unauth_app = await _build_api_app(async_db_factory, authed=False)
    async with _api_client(unauth_app) as client:
        r_unauth = await client.get(f"/api/v2/delivery/plan-runs/{root_id}/projection")
    assert r_unauth.status_code == 401

    app = await _build_api_app(async_db_factory, authed=True)
    async with _api_client(app) as client:
        # 404：不存在的 PlanRun
        r_404 = await client.get("/api/v2/delivery/plan-runs/99999999/projection")
        assert r_404.status_code == 404
        assert r_404.json()["detail"]["code"] == "delivery_plan_run_not_found"

        # 200：投影
        r_proj = await client.get(f"/api/v2/delivery/plan-runs/{root_id}/projection")
        assert r_proj.status_code == 200
        body = r_proj.json()["data"]
        assert body["root_plan_run_id"] == root_id
        assert body["execution_state"] == EXECUTION_STATE_SETTLED
        assert body["delivery_state"] == DELIVERY_STATE_READY

        # 422：Pydantic XOR 校验（同时给 root_plan_run_id 与 plan_run_id）
        r_422 = await client.post(
            "/api/v2/delivery/freeze-packages",
            json={"root_plan_run_id": root_id, "plan_run_id": root_id},
        )
        assert r_422.status_code == 422

        # 200：干净已收敛树正常冻结
        r_freeze = await client.post(
            "/api/v2/delivery/freeze-packages",
            json={"root_plan_run_id": root_id, "confirm_known_gaps": False},
        )
        assert r_freeze.status_code == 200
        pkg = r_freeze.json()["data"]
        package_id = pkg["package_id"]
        slice_key = pkg["slices"][0]["slice_key"]

        # 400：非法 package_id 与非法 artifact_kind / 缺 slice_key
        r_bad_id = await client.get("/api/v2/delivery/freeze-packages/bad")
        assert r_bad_id.status_code == 400
        r_bad_kind = await client.get(
            f"/api/v2/delivery/freeze-packages/{package_id}/files/secret",
            params={"slice_key": slice_key},
        )
        assert r_bad_kind.status_code == 400
        r_missing_slice = await client.get(
            f"/api/v2/delivery/freeze-packages/{package_id}/files/preview_xls"
        )
        assert r_missing_slice.status_code == 400
        r_unknown_slice = await client.get(
            f"/api/v2/delivery/freeze-packages/{package_id}/files/preview_xls",
            params={"slice_key": "mtk__nope"},
        )
        assert r_unknown_slice.status_code == 404

        # 200：列表 / 详情 / 产物下载
        r_list = await client.get(
            "/api/v2/delivery/freeze-packages", params={"root_plan_run_id": root_id}
        )
        assert r_list.status_code == 200
        assert r_list.json()["data"][0]["package_id"] == package_id
        r_detail = await client.get(
            f"/api/v2/delivery/freeze-packages/{package_id}"
        )
        assert r_detail.status_code == 200
        assert r_detail.json()["data"]["manifest_sha256"] == pkg["manifest_sha256"]
        r_manifest = await client.get(
            f"/api/v2/delivery/freeze-packages/{package_id}/files/manifest"
        )
        assert r_manifest.status_code == 200
        assert "application/json" in r_manifest.headers["content-type"]
        r_preview = await client.get(
            f"/api/v2/delivery/freeze-packages/{package_id}/files/preview_xls",
            params={"slice_key": slice_key},
        )
        assert r_preview.status_code == 200
        assert "ms-excel" in r_preview.headers["content-type"]
        r_review = await client.get(
            f"/api/v2/delivery/freeze-packages/{package_id}/files/review_workbook",
            params={"slice_key": slice_key},
        )
        assert r_review.status_code == 200

        # 409：非收敛树未确认缺口冻结
        plan2 = await _create_plan(async_db_factory)
        root2 = await _create_run(
            async_db_factory, plan_id=plan2, status=PlanRunStatus.RUNNING.value,
            terminal_effects_state=None,
        )
        await _add_job(
            async_db_factory, plan_id=plan2, plan_run_id=root2,
            root_plan_run_id=root2,
            host_id=f"h-http409-{uuid.uuid4().hex[:6]}",
            serial=f"SER-HTTP409-{uuid.uuid4().hex[:6]}",
            job_status=JobStatus.RUNNING.value,
            stream={"log_stream_final_seq": None, "log_occurrence_count": None},
            occurrences=[_verified_spec()],
        )
        r_409 = await client.post(
            "/api/v2/delivery/freeze-packages",
            json={"root_plan_run_id": root2, "confirm_known_gaps": False},
        )
        assert r_409.status_code == 409
        assert r_409.json()["detail"]["code"] == "delivery_freeze_requires_gap_confirmation"

        # 422：空事实树（已收敛但 0 occurrence）
        plan3 = await _create_plan(async_db_factory)
        root3 = await _create_run(async_db_factory, plan_id=plan3)
        r_no_occ = await client.post(
            "/api/v2/delivery/freeze-packages",
            json={"root_plan_run_id": root3},
        )
        assert r_no_occ.status_code == 422
        assert r_no_occ.json()["detail"]["code"] == "delivery_no_occurrences"


# ── I2：纯 V1 根树零误报 + 包冻结事件推送 ──────────────────────────────────────


@pytest.mark.asyncio
async def test_pure_v1_root_tree_projection_returns_execution_engine_v1_without_false_v2_gaps(
    async_db_factory,
):
    plan_id = await _create_plan(async_db_factory)
    root_id = await _create_run(async_db_factory, plan_id=plan_id, chain_role="root")
    async with async_db_factory() as session:
        run = await session.get(PlanRun, root_id)
        assert run is not None
        run.run_context = {"execution_engine": "v1"}
        await session.commit()
    await _add_job(
        async_db_factory,
        plan_id=plan_id,
        plan_run_id=root_id,
        root_plan_run_id=root_id,
        host_id=f"h-v1-{uuid.uuid4().hex[:6]}",
        serial=f"SER-V1-{uuid.uuid4().hex[:6]}",
        job_status=JobStatus.COMPLETED.value,
        stream=None,
        occurrences=None,
    )

    async with async_db_factory() as session:
        proj = await build_root_tree_projection(session, root_plan_run_id=root_id)
    assert proj["execution_engine"] == "v1"
    assert proj["gaps"] == []
    assert proj["log_convergence"]["missing_hosts"] == []
    assert proj["log_convergence_state"] == LOG_STATE_CONVERGED
    assert proj["delivery_state"] == DELIVERY_STATE_READY
    assert proj["requires_gap_confirmation"] is False
    DeliveryV2ProjectionOut.model_validate(proj)


@pytest.mark.asyncio
async def test_freeze_package_emits_event_hub_package_frozen_best_effort(
    async_db_factory, tmp_path, monkeypatch,
):
    _plan_id, root_id, _job_id = await _seed_clean_single_job_tree(async_db_factory)
    events: list[tuple[str, str, dict[str, Any]]] = []

    async def _record(room: str, event_type: str, payload: dict[str, Any]):
        events.append((room, event_type, dict(payload)))
        return None

    monkeypatch.setattr(delivery_v2_module, "is_ws_v2_enabled", lambda: True)
    monkeypatch.setattr(delivery_v2_module, "publish_ui_event", _record)
    async with async_db_factory() as session:
        manifest = await create_freeze_package(
            session, root_plan_run_id=root_id, storage_root=str(tmp_path),
        )
    frozen = [e for e in events if e[1] == "v2.delivery.package_frozen"]
    assert len(frozen) == 1
    room, _event_type, payload = frozen[0]
    assert room == f"plan_run:{root_id}"
    assert payload["package_id"] == manifest["package_id"]
    assert payload["status"] == PACKAGE_STATUS_PENDING_EXPORT
    assert payload["manifest_sha256"] == manifest["manifest_sha256"]
    assert payload["slice_count"] == 1
