"""V2-S3-U4 零挂载 A 段对象存储落盘 + 15.4/8.31 本机 B 段受控导出控制面测试（ADR-0076 D4 / ADR-0077 D3）。"""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import socket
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
import backend.core.nats_bus as nats_bus_mod
import backend.core.object_store as obj_store_mod
from backend.core.database import get_async_db, get_db, normalize_async_database_url
from backend.core.object_store import (
    ObjectRole,
    ObjectStoreClient,
    ObjectStoreError,
    PresignedUrlGrant,
    StoredObjectMeta,
    validate_object_key,
)
from backend.core.settings.v2_infra import ObjectStoreSettings, reset_v2_infra_settings_cache
from backend.models.audit import AuditLog
from backend.models.delivery_v2 import V2DeliveryExport, V2DeliveryPackage
from backend.models.enums import JobStatus, PlanRunStatus
from backend.models.host import Device, Host
from backend.models.issue_fact import IssueOccurrence, IssueSignature
from backend.models.job import JobInstance
from backend.models.log_funnel_v2 import V2JobStreamState, V2LogOccurrence
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun
import backend.services.delivery_export_v2 as export_v2_mod
import backend.services.delivery_v2 as delivery_v2_mod
from backend.services.delivery_export_v2 import (
    EXPORT_DISPATCH_SCHEMA,
    EXPORT_ERROR_CANCELLED_BY_OPERATOR,
    EXPORT_RECEIPT_SCHEMA,
    EXPORT_STATUS_FAILED,
    EXPORT_STATUS_PENDING,
    EXPORT_STATUS_SUCCEEDED,
    cancel_delivery_export,
    claim_delivery_export,
    complete_delivery_export,
    get_delivery_export,
    list_delivery_exports_for_package,
    render_delivery_export_final_xls,
    request_delivery_export,
    validate_target_folder_name,
    validate_vendor_path_prefix,
)
from backend.services.delivery_v2 import (
    DELIVERY_STATE_EXPORTED,
    PACKAGE_STATUS_EXPORTED,
    PACKAGE_STATUS_PENDING_EXPORT,
    STORAGE_BACKEND_OBJECT_STORE,
    DeliveryV2Error,
    build_root_tree_projection,
    create_freeze_package,
    delivery_package_object_prefix,
    get_freeze_package_detail,
    resolve_freeze_package_download_payload,
)
from backend.services.jira_handoff_identity import FORM_COLUMNS


class FakeObjectStore:
    """内存版 S3 兼容对象存储桩（实现 ObjectStoreClient 异步接口，零外部依赖）。"""

    def __init__(self) -> None:
        self.blobs: dict[tuple[str, str], bytes] = {}
        self.fail_puts = False

    def bucket_for_role(self, role: ObjectRole) -> str:
        return f"stp-{role.value}"

    async def put_bytes(
        self,
        *,
        role: ObjectRole,
        object_key: str,
        data: bytes,
        content_type: str = "application/octet-stream",
    ) -> StoredObjectMeta:
        if self.fail_puts:
            raise ObjectStoreError("injected put failure")
        safe_key = validate_object_key(object_key)
        bucket = self.bucket_for_role(role)
        self.blobs[(bucket, safe_key)] = bytes(data)
        return StoredObjectMeta(
            bucket=bucket,
            object_key=safe_key,
            size_bytes=len(data),
            etag=hashlib.md5(data).hexdigest(),
            content_type=content_type,
            last_modified=datetime.now(timezone.utc),
            metadata={},
        )

    async def get_bytes(
        self,
        *,
        role: ObjectRole,
        object_key: str,
        max_bytes: int = 128 * 1024 * 1024,
    ) -> Optional[bytes]:
        safe_key = validate_object_key(object_key)
        bucket = self.bucket_for_role(role)
        data = self.blobs.get((bucket, safe_key))
        if data is not None and len(data) > max_bytes:
            raise ObjectStoreError("exceeded max_bytes")
        return data

    async def delete_object(self, *, role: ObjectRole, object_key: str) -> None:
        safe_key = validate_object_key(object_key)
        bucket = self.bucket_for_role(role)
        self.blobs.pop((bucket, safe_key), None)

    def presign_get(
        self,
        *,
        role: ObjectRole,
        object_key: str,
        ttl_seconds: Optional[int] = None,
    ) -> PresignedUrlGrant:
        safe_key = validate_object_key(object_key)
        bucket = self.bucket_for_role(role)
        ttl = int(ttl_seconds or 900)
        return PresignedUrlGrant(
            url=f"http://127.0.0.1:9000/{bucket}/{safe_key}?X-Amz-Expires={ttl}",
            method="GET",
            bucket=bucket,
            object_key=safe_key,
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=ttl),
            ttl_seconds=ttl,
        )


class FakeNatsBus:
    def __init__(self, *, fail_publish: bool = False) -> None:
        self.published: list[dict[str, Any]] = []
        self.fail_publish = fail_publish

    async def publish_jetstream(
        self,
        subject: str,
        payload: bytes,
        *,
        msg_id: Optional[str] = None,
    ) -> None:
        if self.fail_publish:
            raise RuntimeError("injected NATS jetstream outage")
        self.published.append({
            "subject": subject,
            "payload": json.loads(payload.decode("utf-8")),
            "msg_id": msg_id,
        })


@pytest.fixture
async def async_db_factory(db_session):  # noqa: ARG001
    async_url = normalize_async_database_url(os.environ["TEST_DATABASE_URL"])
    engine = create_async_engine(async_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()


async def _seed_dual_platform_multi_build_tree(
    factory: async_sessionmaker[AsyncSession],
    *,
    unverified_rep: bool = False,
    unsupported_platform: bool = False,
) -> tuple[int, int]:
    now = datetime.now(timezone.utc)
    async with factory() as session:
        plan = Plan(name=f"v2-export-plan-{uuid.uuid4().hex[:8]}", timeout_seconds=3600)
        session.add(plan)
        await session.flush()
        root = PlanRun(
            plan_id=int(plan.id),
            status=PlanRunStatus.SUCCESS.value,
            plan_snapshot={"plan": {"name": "export-plan"}, "steps": []},
            run_type="MANUAL",
            chain_role="root",
            chain_index=0,
            terminal_effects_state="done",
            started_at=now - timedelta(minutes=30),
            total_job_count=1,
        )
        session.add(root)
        await session.flush()
        host_id = f"h-exp-{uuid.uuid4().hex[:6]}"
        session.add(Host(id=host_id, hostname=host_id, status="ONLINE", ip_address="198.51.100.20"))
        await session.flush()
        serial_a = f"SER-A-{uuid.uuid4().hex[:6]}"
        dev = Device(serial=serial_a, host_id=host_id, status="IDLE", adb_connected=True, lease_generation=1)
        session.add(dev)
        await session.flush()
        job = JobInstance(
            plan_run_id=int(root.id),
            plan_id=int(plan.id),
            device_id=int(dev.id),
            host_id=host_id,
            status=JobStatus.COMPLETED.value,
            pipeline_def={"lifecycle": {"init": [], "patrol": [], "teardown": []}},
        )
        session.add(job)
        await session.flush()

        seed_tag = uuid.uuid4().hex[:6]
        specs = [
            {
                "platform": "OTHER" if unsupported_platform else "MTK",
                "build_version": "MLD-V150",
                "sig": f"mtk|JE|com.demo.v150.{seed_tag}|npe",
                "subtype": "JE",
                "entry": "db.01.JE",
                "obj_key": f"runs/{root.id}/evidence/mtk/v150.tar.zst",
                "sha": "1" * 64,
            },
            {
                "platform": "MTK",
                "build_version": "MLD-V151",
                "sig": f"mtk|ANR|com.demo.v151.{seed_tag}|anr",
                "subtype": "ANR",
                "entry": "db.02.ANR",
                "obj_key": f"runs/{root.id}/evidence/mtk/v151.tar.zst",
                "sha": "2" * 64,
            },
            {
                "platform": "UNISOC",
                "build_version": "P532AA-V56",
                "sig": f"unisoc|ANR|com.demo.uni.{seed_tag}|anr",
                "subtype": "ANR",
                "entry": "ANR.4001",
                "obj_key": f"runs/{root.id}/evidence/unisoc/v56.tar.zst",
                "sha": "3" * 64,
            },
        ]
        session.add(V2JobStreamState(
            job_id=int(job.id),
            plan_run_id=int(root.id),
            root_plan_run_id=int(root.id),
            host_id=host_id,
            device_serial=serial_a,
            platform="MTK",
            collector_health_status="OK",
            health_alert_active=False,
            max_received_seq=len(specs),
            received_occurrence_count=len(specs),
            log_stream_final_seq=len(specs),
            log_occurrence_count=len(specs),
            log_stream_complete=True,
            terminal_status=JobStatus.COMPLETED.value,
            completed_at=now,
            baseline_frozen_at=now - timedelta(minutes=25),
        ))

        for seq, sp in enumerate(specs, start=1):
            sig = IssueSignature(
                signature_raw=sp["sig"],
                normalized_key=sp["sig"],
                platform=sp["platform"],
                event_type=sp["subtype"],
                issue_keys=[],
                first_seen_at=now,
                last_seen_at=now,
            )
            session.add(sig)
            await session.flush()
            occ_key = f"occ-u4-{uuid.uuid4().hex[:16]}"
            io_row = IssueOccurrence(
                signature_id=int(sig.id),
                occurrence_key=occ_key,
                serial=serial_a,
                build_version=sp["build_version"],
                risk_level="A",
                observed_at=now,
                first_seen_source="local",
                first_seen_plan_run_id=int(root.id),
            )
            session.add(io_row)
            await session.flush()
            is_bad = unverified_rep and seq == 1
            session.add(V2LogOccurrence(
                occurrence_key=occ_key,
                plan_run_id=int(root.id),
                root_plan_run_id=int(root.id),
                job_id=int(job.id),
                host_id=host_id,
                device_serial=serial_a,
                platform=sp["platform"],
                build_version=sp["build_version"],
                build_version_missing=False,
                issue_signature_id=int(sig.id),
                issue_occurrence_id=int(io_row.id),
                issue_signature=sp["sig"],
                event_subtype=sp["subtype"],
                process_name="com.demo.app",
                risk_level="A",
                event_dir_name=sp["entry"],
                summary_excerpt="summary",
                occurred_at=now,
                collector_health="OK",
                execution_epoch=1,
                lease_fencing_token=1,
                stream_seq=seq,
                is_representative=not is_bad,
                upload_state="NONE" if is_bad else "VERIFIED",
                upload_bucket=None if is_bad else "stp-evidence",
                upload_object_key=None if is_bad else sp["obj_key"],
                upload_sha256=None if is_bad else sp["sha"],
                upload_size_bytes=None if is_bad else 4096,
                zstd_verified=not is_bad,
                upload_verified_at=None if is_bad else now,
            ))
        await session.commit()
        return int(plan.id), int(root.id)


@pytest.mark.asyncio
async def test_zero_mount_stage_a_object_store_freeze_detail_download_and_tamper(
    async_db_factory, monkeypatch,
):
    # 彻底清空 STP_AEE_NFS_ROOT 证明零挂载可独立完成 A 段冻结、详情与全部产物下载
    monkeypatch.delenv("STP_AEE_NFS_ROOT", raising=False)
    fake_store = FakeObjectStore()
    _, root_id = await _seed_dual_platform_multi_build_tree(async_db_factory)

    async with async_db_factory() as session:
        manifest = await create_freeze_package(
            session, root_plan_run_id=root_id, object_store=fake_store, username="qa",
        )
    package_id = manifest["package_id"]
    prefix = delivery_package_object_prefix(root_id, package_id)
    assert ("stp-evidence", f"{prefix}/manifest.json") in fake_store.blobs

    async with async_db_factory() as session:
        row = (
            await session.execute(
                select(V2DeliveryPackage).where(V2DeliveryPackage.package_id == package_id)
            )
        ).scalar_one()
        assert row.storage_backend == STORAGE_BACKEND_OBJECT_STORE
        detail = await get_freeze_package_detail(session, package_id, object_store=fake_store)
    assert detail["manifest_sha256"] == manifest["manifest_sha256"]
    assert len(detail["slices"]) == 3

    slice0 = manifest["slices"][0]
    async with async_db_factory() as session:
        p, raw_preview, fname, mtype = await resolve_freeze_package_download_payload(
            session, package_id, "preview_xls", slice_key=slice0["slice_key"], object_store=fake_store,
        )
    assert p is None
    assert raw_preview is not None and len(raw_preview) > 0
    assert fname.endswith(".xls")
    assert "ms-excel" in mtype
    wb = xlrd.open_workbook(file_contents=raw_preview)
    assert tuple(wb.sheet_by_name("aeeexp").row_values(0)) == FORM_COLUMNS

    # 篡改对象存储内预览 .xls → 下载必须 500 delivery_artifact_corrupted fail-closed
    preview_obj_key = f"{prefix}/{slice0['artifacts']['preview_xls']['rel_path']}"
    orig_preview = fake_store.blobs[("stp-evidence", preview_obj_key)]
    fake_store.blobs[("stp-evidence", preview_obj_key)] = orig_preview + b"tampered"
    async with async_db_factory() as session:
        with pytest.raises(DeliveryV2Error) as exc_art:
            await resolve_freeze_package_download_payload(
                session, package_id, "preview_xls", slice_key=slice0["slice_key"], object_store=fake_store,
            )
    assert exc_art.value.status_code == 500
    assert exc_art.value.code == "delivery_artifact_corrupted"
    fake_store.blobs[("stp-evidence", preview_obj_key)] = orig_preview

    # 篡改对象存储内 manifest.json → 详情必须 500 delivery_manifest_corrupted fail-closed
    manifest_key = ("stp-evidence", f"{prefix}/manifest.json")
    orig_manifest = fake_store.blobs[manifest_key]
    tampered_doc = json.loads(orig_manifest.decode("utf-8"))
    tampered_doc["gaps"] = [{"code": "forged", "scope": "x", "detail": "y"}]
    fake_store.blobs[manifest_key] = json.dumps(tampered_doc).encode("utf-8")
    async with async_db_factory() as session:
        with pytest.raises(DeliveryV2Error) as exc_m:
            await get_freeze_package_detail(session, package_id, object_store=fake_store)
    assert exc_m.value.status_code == 500
    assert exc_m.value.code == "delivery_manifest_corrupted"
    fake_store.blobs[manifest_key] = orig_manifest


@pytest.mark.asyncio
async def test_stage_b_export_full_lifecycle_fencing_final_xls_and_exported_projection(
    async_db_factory,
):
    fake_store = FakeObjectStore()
    fake_nats = FakeNatsBus()
    _, root_id = await _seed_dual_platform_multi_build_tree(async_db_factory)

    async with async_db_factory() as session:
        manifest = await create_freeze_package(
            session, root_plan_run_id=root_id, object_store=fake_store, username="qa",
        )
    package_id = manifest["package_id"]
    msha = manifest["manifest_sha256"]

    # 1. 目标目录名安全拦截（内网 IP / 穿越 / 空白）
    for bad in ("../etc", "run_10.1.2.3", "run_172-21-8-31", " bad "):
        with pytest.raises(DeliveryV2Error) as exc_f:
            validate_target_folder_name(bad)
        assert exc_f.value.status_code == 400

    # 2. 错误 manifest_sha256 必须 409 拒绝
    async with async_db_factory() as session:
        with pytest.raises(DeliveryV2Error) as exc_sha:
            await request_delivery_export(
                session,
                package_id,
                manifest_sha256="f" * 64,
                target_folder_name="Release_R1",
                merge_strategy="create_new",
                object_store=fake_store,
                nats_bus=fake_nats,
            )
    assert exc_sha.value.status_code == 409
    assert exc_sha.value.code == "delivery_manifest_sha256_mismatch"

    # 3. 合法发起 B 段导出 → 入库 PENDING 并发布至 stp.jobs.delivery.export
    async with async_db_factory() as session:
        exp = await request_delivery_export(
            session,
            package_id,
            manifest_sha256=msha,
            target_folder_name="Release_R1",
            merge_strategy="create_new",
            vendor_path_prefix="/home/jxtinno",
            object_store=fake_store,
            nats_bus=fake_nats,
            username="qa_lead",
        )
    export_id = exp["export_id"]
    assert exp["status"] == EXPORT_STATUS_PENDING
    assert len(fake_nats.published) == 1
    assert fake_nats.published[0]["subject"] == "stp.jobs.delivery.export"
    assert fake_nats.published[0]["payload"]["schema"] == EXPORT_DISPATCH_SCHEMA
    assert fake_nats.published[0]["payload"]["export_id"] == export_id

    # 4. 同包并发发起第二次导出必须 409 delivery_export_in_progress
    async with async_db_factory() as session:
        with pytest.raises(DeliveryV2Error) as exc_dup:
            await request_delivery_export(
                session,
                package_id,
                manifest_sha256=msha,
                target_folder_name="Release_R2",
                merge_strategy="create_new",
                object_store=fake_store,
                nats_bus=fake_nats,
            )
    assert exc_dup.value.status_code == 409
    assert exc_dup.value.code == "delivery_export_in_progress"

    # 5. 执行器 A 认领（attempt=1）→ 租期内执行器 B 认领被拒（409）→ 租期过期后 B 接管（attempt=2）
    t0 = datetime(2026, 12, 19, 8, 0, tzinfo=timezone.utc)
    async with async_db_factory() as session:
        claim1 = await claim_delivery_export(
            session, export_id, exporter_host_id="storage-831-a", object_store=fake_store, now=t0,
        )
    assert claim1["attempt"] == 1
    assert len(claim1["slices"]) == 3
    assert len({s["slice_dir_name"] for s in claim1["slices"]}) == 3  # 物理目录隔离

    async with async_db_factory() as session:
        with pytest.raises(DeliveryV2Error) as exc_busy:
            await claim_delivery_export(
                session, export_id, exporter_host_id="storage-831-b",
                object_store=fake_store, now=t0 + timedelta(minutes=5),
            )
    assert exc_busy.value.status_code == 409
    assert exc_busy.value.code == "delivery_export_claimed_by_other"

    t_takeover = t0 + timedelta(hours=1)
    async with async_db_factory() as session:
        claim2 = await claim_delivery_export(
            session, export_id, exporter_host_id="storage-831-b",
            object_store=fake_store, now=t_takeover,
        )
    assert claim2["attempt"] == 2

    # 6. 构造已验证本盘路径；旧 attempt=1 回调必须 409 delivery_export_stale_attempt
    render_slices = []
    for sl in claim2["slices"]:
        rpaths = []
        for rep in sl["representatives"]:
            if sl["platform"] == "unisoc":
                vp = f"/home/jxtinno/Release_R1/{sl['slice_dir_name']}/{rep['serial']}/{rep['entry']}/"
            else:
                vp = f"/home/jxtinno/Release_R1/{sl['slice_dir_name']}/{rep['serial']}/aee_exp/{rep['entry']}/{rep['entry']}.dbg.DEC/__exp_main.txt"
            rpaths.append({"occurrence_key": rep["occurrence_key"], "vendor_path": vp})
        render_slices.append({"slice_key": sl["slice_key"], "resolved_paths": rpaths})

    async with async_db_factory() as session:
        with pytest.raises(DeliveryV2Error) as exc_stale:
            await render_delivery_export_final_xls(
                session, export_id, attempt=1, exporter_host_id="storage-831-a",
                slices=render_slices, object_store=fake_store,
            )
    assert exc_stale.value.status_code == 409
    assert exc_stale.value.code == "delivery_export_stale_attempt"

    # 7. 非法越根 Path 必须 400 拒绝
    bad_slices = json.loads(json.dumps(render_slices))
    bad_slices[0]["resolved_paths"][0]["vendor_path"] = "/home/jxtinno/OTHER_FOLDER/evil/__exp_main.txt"
    async with async_db_factory() as session:
        with pytest.raises(DeliveryV2Error) as exc_vp:
            await render_delivery_export_final_xls(
                session, export_id, attempt=2, exporter_host_id="storage-831-b",
                slices=bad_slices, object_store=fake_store,
            )
    assert exc_vp.value.status_code == 400
    assert exc_vp.value.code == "delivery_export_invalid_vendor_path"

    # 8. 合法 attempt=2 渲染 15 列同源 xlwt 终稿 .xls，并核验真实 Path 列与摘要
    async with async_db_factory() as session:
        rendered = await render_delivery_export_final_xls(
            session, export_id, attempt=2, exporter_host_id="storage-831-b",
            slices=render_slices, object_store=fake_store, now=t_takeover,
        )
    assert len(rendered["slices"]) == 3
    receipt_slices = []
    for rsl in rendered["slices"]:
        raw_xls = base64.b64decode(rsl["content_b64"])
        assert len(raw_xls) == rsl["size_bytes"]
        assert hashlib.sha256(raw_xls).hexdigest() == rsl["sha256"]
        wb = xlrd.open_workbook(file_contents=raw_xls)
        sh = wb.sheet_by_name("aeeexp")
        assert tuple(sh.row_values(0)) == FORM_COLUMNS
        assert str(sh.cell_value(1, 1)).startswith("/home/jxtinno/Release_R1/")
        assert not str(sh.cell_value(1, 1)).startswith("PENDING_EXPORT://")
        receipt_slices.append({
            "slice_key": rsl["slice_key"],
            "final_xls_filename": rsl["filename"],
            "final_xls_sha256": rsl["sha256"],
            "final_xls_size_bytes": rsl["size_bytes"],
            "verified_path_count": 1,
        })

    # 9. 旧 attempt=1 尝试 complete 必须 409 拒绝
    receipt_doc = {
        "schema": EXPORT_RECEIPT_SCHEMA,
        "schema_version": "1.0",
        "status": "EXPORTED",
        "export_id": export_id,
        "package_id": package_id,
        "target_folder_name": "Release_R1",
        "merge_strategy": "create_new",
        "manifest_sha256": msha,
        "slices": receipt_slices,
    }
    async with async_db_factory() as session:
        with pytest.raises(DeliveryV2Error) as exc_sc:
            await complete_delivery_export(
                session, export_id, attempt=1, exporter_host_id="storage-831-a",
                status=EXPORT_STATUS_SUCCEEDED, manifest_sha256=msha, receipt=receipt_doc,
            )
    assert exc_sc.value.status_code == 409

    # 10. attempt=2 原子结算 SUCCEEDED → 包状态跃迁 EXPORTED、三维投影为 EXPORTED、重发导出幂等返回
    async with async_db_factory() as session:
        done = await complete_delivery_export(
            session, export_id, attempt=2, exporter_host_id="storage-831-b",
            status=EXPORT_STATUS_SUCCEEDED, manifest_sha256=msha, receipt=receipt_doc,
            now=t_takeover + timedelta(seconds=10),
        )
    assert done["status"] == EXPORT_STATUS_SUCCEEDED
    async with async_db_factory() as session:
        proj = await build_root_tree_projection(session, root_plan_run_id=root_id)
        detail = await get_freeze_package_detail(session, package_id, object_store=fake_store)
        listed = await list_delivery_exports_for_package(session, package_id)
        fetched = await get_delivery_export(session, export_id)
        idempotent_req = await request_delivery_export(
            session, package_id, manifest_sha256=msha,
            target_folder_name="Release_R1", merge_strategy="create_new",
            object_store=fake_store, nats_bus=fake_nats,
        )
    assert proj["delivery_state"] == DELIVERY_STATE_EXPORTED
    assert detail["status"] == PACKAGE_STATUS_EXPORTED
    assert len(listed) == 1 and fetched["status"] == EXPORT_STATUS_SUCCEEDED
    assert idempotent_req["export_id"] == export_id
    assert len(fake_nats.published) == 1  # 未重复派发


@pytest.mark.asyncio
async def test_stage_b_dispatch_outage_failed_retry_and_precondition_guards(
    async_db_factory,
):
    fake_store = FakeObjectStore()
    _, root_id = await _seed_dual_platform_multi_build_tree(async_db_factory)
    async with async_db_factory() as session:
        manifest = await create_freeze_package(
            session, root_plan_run_id=root_id, object_store=fake_store, username="qa",
        )
    package_id = manifest["package_id"]
    msha = manifest["manifest_sha256"]

    # 1. NATS 发布失败必须把 V2DeliveryExport 标为 FAILED，不得遗留孤儿 PENDING 阻塞重试
    broken_nats = FakeNatsBus(fail_publish=True)
    async with async_db_factory() as session:
        with pytest.raises(DeliveryV2Error) as exc_pub:
            await request_delivery_export(
                session, package_id, manifest_sha256=msha,
                target_folder_name="Retry_Target", merge_strategy="create_new",
                object_store=fake_store, nats_bus=broken_nats,
            )
    assert exc_pub.value.status_code == 503
    async with async_db_factory() as session:
        rows = (
            await session.execute(
                select(V2DeliveryExport).where(V2DeliveryExport.package_id == package_id)
            )
        ).scalars().all()
    assert len(rows) == 1 and rows[0].status == EXPORT_STATUS_FAILED

    # 2. NATS 恢复后可立即重发；执行器回报 FAILED 时冻结包必须保持 PENDING_EXPORT
    ok_nats = FakeNatsBus()
    async with async_db_factory() as session:
        exp2 = await request_delivery_export(
            session, package_id, manifest_sha256=msha,
            target_folder_name="Retry_Target", merge_strategy="create_new",
            object_store=fake_store, nats_bus=ok_nats,
        )
        claim = await claim_delivery_export(
            session, exp2["export_id"], exporter_host_id="storage-831", object_store=fake_store,
        )
        failed = await complete_delivery_export(
            session, exp2["export_id"], attempt=claim["attempt"], exporter_host_id="storage-831",
            status=EXPORT_STATUS_FAILED, manifest_sha256=msha,
            error_code="delivery_dec_missing", error_detail="missing .DEC",
        )
        pkg = (
            await session.execute(
                select(V2DeliveryPackage).where(V2DeliveryPackage.package_id == package_id)
            )
        ).scalar_one()
    assert failed["status"] == EXPORT_STATUS_FAILED
    assert pkg.status == PACKAGE_STATUS_PENDING_EXPORT

    # 3. 带未核验代表证据的 confirm_known_gaps=True 冻结包在 B 段必须 422 拒收
    _, root_unverified = await _seed_dual_platform_multi_build_tree(async_db_factory, unverified_rep=True)
    async with async_db_factory() as session:
        m_unv = await create_freeze_package(
            session, root_plan_run_id=root_unverified, confirm_known_gaps=True, object_store=fake_store,
        )
        with pytest.raises(DeliveryV2Error) as exc_unv:
            await request_delivery_export(
                session, m_unv["package_id"], manifest_sha256=m_unv["manifest_sha256"],
                target_folder_name="Unv_Target", merge_strategy="create_new",
                object_store=fake_store, nats_bus=ok_nats,
            )
    assert exc_unv.value.status_code == 422
    assert exc_unv.value.code == "delivery_export_evidence_unverified"

    # 4. 非 mtk/unisoc 平台切片在 B 段必须 422 拒收
    _, root_other = await _seed_dual_platform_multi_build_tree(async_db_factory, unsupported_platform=True)
    async with async_db_factory() as session:
        m_other = await create_freeze_package(
            session, root_plan_run_id=root_other, confirm_known_gaps=True, object_store=fake_store,
        )
        with pytest.raises(DeliveryV2Error) as exc_other:
            await request_delivery_export(
                session, m_other["package_id"], manifest_sha256=m_other["manifest_sha256"],
                target_folder_name="Other_Target", merge_strategy="create_new",
                object_store=fake_store, nats_bus=ok_nats,
            )
    assert exc_other.value.status_code == 422
    assert exc_other.value.code == "delivery_export_unsupported_platform"


@pytest.mark.asyncio
async def test_http_stage_b_routes_zero_mount_download_and_exporter_token_auth(
    async_db_factory, monkeypatch,
):
    fake_store = FakeObjectStore()
    fake_nats = FakeNatsBus()

    monkeypatch.delenv("STP_AEE_NFS_ROOT", raising=False)
    monkeypatch.setenv("STP_V2_OBJECT_STORE_ENABLED", "1")
    monkeypatch.setenv("STP_V2_NATS_ENABLED", "1")
    monkeypatch.delenv("STP_V2_DELIVERY_EXPORTER_TOKEN", raising=False)
    reset_v2_infra_settings_cache()

    monkeypatch.setattr(obj_store_mod, "_object_store", fake_store)
    monkeypatch.setattr(delivery_v2_mod, "is_object_store_enabled", lambda: True)
    monkeypatch.setattr(delivery_v2_mod, "is_object_store_ready", lambda: True)
    monkeypatch.setattr(delivery_v2_mod, "get_object_store", lambda: fake_store)
    monkeypatch.setattr(export_v2_mod, "is_object_store_enabled", lambda: True)
    monkeypatch.setattr(export_v2_mod, "is_object_store_ready", lambda: True)
    monkeypatch.setattr(export_v2_mod, "get_object_store", lambda: fake_store)
    monkeypatch.setattr(export_v2_mod, "is_nats_enabled", lambda: True)
    monkeypatch.setattr(export_v2_mod, "is_nats_ready", lambda: True)
    monkeypatch.setattr(export_v2_mod, "get_nats_bus", lambda: fake_nats)
    monkeypatch.setattr(nats_bus_mod, "_nats_bus", fake_nats)

    _, root_id = await _seed_dual_platform_multi_build_tree(async_db_factory)

    app = FastAPI()
    app.include_router(delivery_v2_router)

    async def _override_async_db():
        async with async_db_factory() as session:
            yield session

    def _dummy_sync_db():
        yield None

    app.dependency_overrides[get_async_db] = _override_async_db
    app.dependency_overrides[get_db] = _dummy_sync_db
    app.dependency_overrides[get_current_active_user_async] = lambda: SimpleNamespace(
        id=None, username="qa_admin", role="admin", is_active=True,
    )

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            # 1. 零挂载 A 段冻结 + 详情 + 下载（对象存储 bytes 响应）
            r_freeze = await client.post(
                "/api/v2/delivery/freeze-packages",
                json={"root_plan_run_id": root_id, "confirm_known_gaps": False},
            )
            assert r_freeze.status_code == 200
            pkg = r_freeze.json()["data"]
            package_id = pkg["package_id"]
            msha = pkg["manifest_sha256"]
            slice0 = pkg["slices"][0]

            r_dl = await client.get(
                f"/api/v2/delivery/freeze-packages/{package_id}/files/preview_xls",
                params={"slice_key": slice0["slice_key"]},
            )
            assert r_dl.status_code == 200
            assert "attachment;" in r_dl.headers["content-disposition"]
            assert len(r_dl.content) > 0

            # 2. 用户触发 B 段导出
            r_exp = await client.post(
                f"/api/v2/delivery/freeze-packages/{package_id}/exports",
                json={
                    "manifest_sha256": msha,
                    "target_folder_name": "HTTP_Release_1",
                    "merge_strategy": "create_new",
                },
            )
            assert r_exp.status_code == 200
            export_id = r_exp.json()["data"]["export_id"]

            r_get = await client.get(f"/api/v2/delivery/exports/{export_id}")
            assert r_get.status_code == 200
            assert r_get.json()["data"]["status"] == EXPORT_STATUS_PENDING

            # 3. 未配置 STP_V2_DELIVERY_EXPORTER_TOKEN → 503 fail-closed
            r_503 = await client.post(
                f"/api/v2/delivery/exports/{export_id}/claim",
                json={"exporter_host_id": "storage-831"},
            )
            assert r_503.status_code == 503

            # 4. 配置密钥后，错密钥 401，正确密钥 200 走完 claim -> render-final-xls -> complete
            monkeypatch.setenv("STP_V2_DELIVERY_EXPORTER_TOKEN", "exporter-prod-secret")
            reset_v2_infra_settings_cache()

            r_401 = await client.post(
                f"/api/v2/delivery/exports/{export_id}/claim",
                headers={"X-STP-Exporter-Token": "wrong"},
                json={"exporter_host_id": "storage-831"},
            )
            assert r_401.status_code == 401

            headers = {"X-STP-Exporter-Token": "exporter-prod-secret"}
            r_claim = await client.post(
                f"/api/v2/delivery/exports/{export_id}/claim",
                headers=headers,
                json={"exporter_host_id": "storage-831"},
            )
            assert r_claim.status_code == 200
            claim = r_claim.json()["data"]
            assert claim["attempt"] == 1

            render_slices = []
            for sl in claim["slices"]:
                vp_list = []
                for rep in sl["representatives"]:
                    if sl["platform"] == "unisoc":
                        vp = f"/home/jxtinno/HTTP_Release_1/{sl['slice_dir_name']}/{rep['serial']}/{rep['entry']}/"
                    else:
                        vp = f"/home/jxtinno/HTTP_Release_1/{sl['slice_dir_name']}/{rep['serial']}/aee_exp/{rep['entry']}/{rep['entry']}.dbg.DEC/__exp_main.txt"
                    vp_list.append({"occurrence_key": rep["occurrence_key"], "vendor_path": vp})
                render_slices.append({"slice_key": sl["slice_key"], "resolved_paths": vp_list})

            r_render = await client.post(
                f"/api/v2/delivery/exports/{export_id}/render-final-xls",
                headers=headers,
                json={
                    "attempt": 1,
                    "exporter_host_id": "storage-831",
                    "slices": render_slices,
                },
            )
            assert r_render.status_code == 200
            rendered = r_render.json()["data"]

            r_comp = await client.post(
                f"/api/v2/delivery/exports/{export_id}/complete",
                headers=headers,
                json={
                    "attempt": 1,
                    "exporter_host_id": "storage-831",
                    "status": "SUCCEEDED",
                    "manifest_sha256": msha,
                    "receipt": {
                        "schema": EXPORT_RECEIPT_SCHEMA,
                        "schema_version": "1.0",
                        "status": "EXPORTED",
                        "export_id": export_id,
                        "package_id": package_id,
                        "target_folder_name": "HTTP_Release_1",
                        "merge_strategy": "create_new",
                        "manifest_sha256": msha,
                        "slices": [
                            {
                                "slice_key": s["slice_key"],
                                "final_xls_filename": s["filename"],
                                "final_xls_sha256": s["sha256"],
                                "final_xls_size_bytes": s["size_bytes"],
                                "verified_path_count": 1,
                            }
                            for s in rendered["slices"]
                        ],
                    },
                },
            )
            assert r_comp.status_code == 200
            assert r_comp.json()["data"]["status"] == EXPORT_STATUS_SUCCEEDED

            r_list = await client.get(f"/api/v2/delivery/freeze-packages/{package_id}/exports")
            assert r_list.status_code == 200
            assert r_list.json()["data"][0]["status"] == EXPORT_STATUS_SUCCEEDED
    finally:
        reset_v2_infra_settings_cache()


@pytest.mark.asyncio
async def test_r3_toctou_exported_blocks_duplicate_dispatch_and_foreign_receipt(
    async_db_factory, monkeypatch,
):
    """R3 + N1 + N2 + N3 回归：并发 TOCTOU 禁二次派发、已 EXPORTED 参数冲突 409、回执身份与类型强校验、claim 无损 503。"""
    fake_store = FakeObjectStore()
    fake_nats = FakeNatsBus()
    _, root_id = await _seed_dual_platform_multi_build_tree(async_db_factory)

    async with async_db_factory() as session:
        manifest = await create_freeze_package(
            session, root_plan_run_id=root_id, object_store=fake_store, username="qa",
        )
    package_id = manifest["package_id"]
    msha = manifest["manifest_sha256"]

    # 1. 发起 E1；验证 N3 ①：claim 期间对象存储不可达时不得消耗 attempt 或置 RUNNING
    async with async_db_factory() as session:
        exp1 = await request_delivery_export(
            session,
            package_id,
            manifest_sha256=msha,
            target_folder_name="Race_Target_1",
            merge_strategy="create_new",
            vendor_path_prefix="/home/jxtinno",
            object_store=fake_store,
            nats_bus=fake_nats,
        )
    exp1_id = exp1["export_id"]
    assert len(fake_nats.published) == 1

    class _OutageStore(FakeObjectStore):
        async def get_bytes(self, **kwargs):  # noqa: ARG002
            raise ObjectStoreError("simulated s3 outage during claim")

    async with async_db_factory() as session:
        with pytest.raises(DeliveryV2Error) as exc_outage:
            await claim_delivery_export(
                session, exp1_id, exporter_host_id="storage-831", object_store=_OutageStore(),
            )
        assert exc_outage.value.status_code == 503
        row_after_outage = (
            await session.execute(
                select(V2DeliveryExport).where(V2DeliveryExport.export_id == exp1_id)
            )
        ).scalar_one()
        assert row_after_outage.status == EXPORT_STATUS_PENDING
        assert int(row_after_outage.attempt) == 0

    # 2. 正常认领 E1 并渲染终稿，测试 R3-3 + N1：错配回执身份 / 非法 verified_path_count 必须 400（绝不 500 或 200）
    async with async_db_factory() as session:
        claim1 = await claim_delivery_export(
            session, exp1_id, exporter_host_id="storage-831", object_store=fake_store,
        )
    render_slices = []
    for sl in claim1["slices"]:
        rpaths = []
        for rep in sl["representatives"]:
            if sl["platform"] == "unisoc":
                vp = f"/home/jxtinno/Race_Target_1/{sl['slice_dir_name']}/{rep['serial']}/{rep['entry']}/"
            else:
                vp = f"/home/jxtinno/Race_Target_1/{sl['slice_dir_name']}/{rep['serial']}/aee_exp/{rep['entry']}/{rep['entry']}.dbg.DEC/__exp_main.txt"
            rpaths.append({"occurrence_key": rep["occurrence_key"], "vendor_path": vp})
        render_slices.append({"slice_key": sl["slice_key"], "resolved_paths": rpaths})

    async with async_db_factory() as session:
        rendered = await render_delivery_export_final_xls(
            session, exp1_id, attempt=1, exporter_host_id="storage-831",
            slices=render_slices, object_store=fake_store,
        )
    good_receipt_slices = [
        {
            "slice_key": s["slice_key"],
            "final_xls_filename": s["filename"],
            "final_xls_sha256": s["sha256"],
            "final_xls_size_bytes": s["size_bytes"],
            "verified_path_count": 1,
        }
        for s in rendered["slices"]
    ]
    good_receipt = {
        "schema": EXPORT_RECEIPT_SCHEMA,
        "schema_version": "1.0",
        "status": "EXPORTED",
        "export_id": exp1_id,
        "package_id": package_id,
        "target_folder_name": "Race_Target_1",
        "merge_strategy": "create_new",
        "manifest_sha256": msha,
        "slices": good_receipt_slices,
    }

    bad_receipts = [
        {**good_receipt, "export_id": "exp_foreign_999999"},
        {**good_receipt, "package_id": "dlv_foreign_999999"},
        {**good_receipt, "target_folder_name": "Wrong_Folder"},
        {**good_receipt, "merge_strategy": "merge_existing"},
        {
            **good_receipt,
            "slices": [{**good_receipt_slices[0], "verified_path_count": "not-an-int"}, *good_receipt_slices[1:]],
        },
        {
            **good_receipt,
            "slices": [{**good_receipt_slices[0], "verified_path_count": True}, *good_receipt_slices[1:]],
        },
    ]
    for bad_rcpt in bad_receipts:
        async with async_db_factory() as session:
            with pytest.raises(DeliveryV2Error) as exc_bad:
                await complete_delivery_export(
                    session, exp1_id, attempt=1, exporter_host_id="storage-831",
                    status=EXPORT_STATUS_SUCCEEDED, manifest_sha256=msha, receipt=bad_rcpt,
                )
            assert exc_bad.value.status_code == 400
            assert exc_bad.value.code == "delivery_export_receipt_invalid"

    # 3. 精确复现 R3 TOCTOU 窗口：R2 读到 PENDING_EXPORT 并 rollback 后，在加载 manifest 期间 E1 并发结算为 EXPORTED
    orig_load = export_v2_mod.load_frozen_package_manifest
    raced = {"done": False}

    async def _racing_load_manifest(ref, **kwargs):
        res = await orig_load(ref, **kwargs)
        if not raced["done"]:
            raced["done"] = True
            async with async_db_factory() as s_complete:
                await complete_delivery_export(
                    s_complete, exp1_id, attempt=1, exporter_host_id="storage-831",
                    status=EXPORT_STATUS_SUCCEEDED, manifest_sha256=msha, receipt=good_receipt,
                )
        return res

    monkeypatch.setattr(export_v2_mod, "load_frozen_package_manifest", _racing_load_manifest)
    async with async_db_factory() as session:
        r2_same = await request_delivery_export(
            session,
            package_id,
            manifest_sha256=msha,
            target_folder_name="Race_Target_1",
            merge_strategy="create_new",
            vendor_path_prefix="/home/jxtinno",
            object_store=fake_store,
            nats_bus=fake_nats,
        )
    monkeypatch.setattr(export_v2_mod, "load_frozen_package_manifest", orig_load)

    assert raced["done"] is True
    assert r2_same["export_id"] == exp1_id
    assert r2_same["status"] == EXPORT_STATUS_SUCCEEDED
    assert len(fake_nats.published) == 1  # 严禁派发第 2 条 NATS 消息
    async with async_db_factory() as session:
        all_rows = (
            await session.execute(
                select(V2DeliveryExport).where(V2DeliveryExport.package_id == package_id)
            )
        ).scalars().all()
    assert len(all_rows) == 1

    # 4. N2：已 EXPORTED 包若换用不同 target_folder_name 或 merge_strategy，必须明确 409 并附带既有导出详情
    async with async_db_factory() as session:
        with pytest.raises(DeliveryV2Error) as exc_diff:
            await request_delivery_export(
                session,
                package_id,
                manifest_sha256=msha,
                target_folder_name="Different_Folder_2",
                merge_strategy="create_new",
                vendor_path_prefix="/home/jxtinno",
                object_store=fake_store,
                nats_bus=fake_nats,
            )
    assert exc_diff.value.status_code == 409
    assert exc_diff.value.code == "delivery_package_already_exported"
    assert exc_diff.value.payload["existing_export"]["export_id"] == exp1_id

    # 5. R3-2：即便历史/异常场景存在第 2 条未终态导出行，包已 EXPORTED 后 claim 与 complete 也必须 409 拒收
    orphan_id = f"exp_orphan_{uuid.uuid4().hex[:8]}"
    async with async_db_factory() as session:
        now = datetime.now(timezone.utc)
        session.add(V2DeliveryExport(
            export_id=orphan_id,
            package_id=package_id,
            root_plan_run_id=root_id,
            manifest_sha256=msha,
            target_folder_name="Orphan_Target",
            merge_strategy="create_new",
            vendor_path_prefix="/home/jxtinno",
            status=EXPORT_STATUS_PENDING,
            attempt=1,
            exporter_host_id="storage-831",
            created_at=now,
            updated_at=now,
        ))
        await session.commit()

    async with async_db_factory() as session:
        with pytest.raises(DeliveryV2Error) as exc_claim_exp:
            await claim_delivery_export(
                session, orphan_id, exporter_host_id="storage-831", object_store=fake_store,
            )
    assert exc_claim_exp.value.status_code == 409
    assert exc_claim_exp.value.code == "delivery_package_already_exported"

    async with async_db_factory() as session:
        with pytest.raises(DeliveryV2Error) as exc_comp_exp:
            await complete_delivery_export(
                session, orphan_id, attempt=1, exporter_host_id="storage-831",
                status=EXPORT_STATUS_SUCCEEDED, manifest_sha256=msha,
                receipt={**good_receipt, "export_id": orphan_id, "target_folder_name": "Orphan_Target"},
            )
    assert exc_comp_exp.value.status_code == 409
    assert exc_comp_exp.value.code == "delivery_package_already_exported"


@pytest.mark.asyncio
async def test_r4_object_store_transport_error_maps_to_503(async_db_factory, monkeypatch):
    """R4 回归：对象存储端口不可达时必须包装为 ObjectStoreError 并对外返回 503，绝不穿透为 urllib3/500。"""
    monkeypatch.delenv("STP_AEE_NFS_ROOT", raising=False)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    closed_port = sock.getsockname()[1]
    sock.close()

    settings = ObjectStoreSettings(
        stp_v2_object_store_enabled=True,
        stp_v2_object_store_endpoint=f"127.0.0.1:{closed_port}",
        stp_v2_object_store_public_endpoint=f"127.0.0.1:{closed_port}",
        stp_v2_object_store_secure=False,
        stp_v2_object_store_access_key="test-ak",
        stp_v2_object_store_secret_key="test-sk",
        stp_v2_object_store_connect_timeout_seconds=1,
        stp_v2_object_store_read_timeout_seconds=1,
    )
    client = ObjectStoreClient(settings)

    with pytest.raises(ObjectStoreError):
        await client.put_bytes(role=ObjectRole.EVIDENCE, object_key="runs/1/probe.txt", data=b"x")
    with pytest.raises(ObjectStoreError):
        await client.get_bytes(role=ObjectRole.EVIDENCE, object_key="runs/1/probe.txt")
    with pytest.raises(ObjectStoreError):
        await client.delete_object(role=ObjectRole.EVIDENCE, object_key="runs/1/probe.txt")
    with pytest.raises(ObjectStoreError):
        await client.stat_object(role=ObjectRole.EVIDENCE, object_key="runs/1/probe.txt")

    _, root_id = await _seed_dual_platform_multi_build_tree(async_db_factory)
    async with async_db_factory() as session:
        with pytest.raises(DeliveryV2Error) as exc_503:
            await create_freeze_package(
                session, root_plan_run_id=root_id, object_store=client, username="qa",
            )
    assert exc_503.value.status_code == 503
    assert exc_503.value.code == "delivery_object_store_unavailable"


@pytest.mark.asyncio
async def test_r5_vendor_path_prefix_canonical_normalization_parity(async_db_factory):
    """R5 回归：Python 与 Go 对 vendor_path_prefix 规范化口径一致，重复斜杠/点段入库后不触发 render-final-xls 400。"""
    for raw in ("/home//jxtinno", "//home//jxtinno/", "/home/./jxtinno/", "/home/jxtinno/"):
        assert validate_vendor_path_prefix(raw) == "/home/jxtinno"
    for bad in ("", "/", "//", "/.", "relative/path", "/home/../etc", r"/home\jxtinno"):
        with pytest.raises(DeliveryV2Error) as exc:
            validate_vendor_path_prefix(bad)
        assert exc.value.status_code == 400

    fake_store = FakeObjectStore()
    fake_nats = FakeNatsBus()
    _, root_id = await _seed_dual_platform_multi_build_tree(async_db_factory)
    async with async_db_factory() as session:
        manifest = await create_freeze_package(
            session, root_plan_run_id=root_id, object_store=fake_store, username="qa",
        )
        exp = await request_delivery_export(
            session,
            manifest["package_id"],
            manifest_sha256=manifest["manifest_sha256"],
            target_folder_name="Norm_Prefix_Run",
            merge_strategy="create_new",
            vendor_path_prefix="/home//jxtinno/",
            object_store=fake_store,
            nats_bus=fake_nats,
        )
        claim = await claim_delivery_export(
            session, exp["export_id"], exporter_host_id="storage-831", object_store=fake_store,
        )
    assert exp["vendor_path_prefix"] == "/home/jxtinno"
    assert claim["vendor_path_prefix"] == "/home/jxtinno"

    render_slices = []
    for sl in claim["slices"]:
        rpaths = []
        for rep in sl["representatives"]:
            if sl["platform"] == "unisoc":
                vp = f"/home/jxtinno/Norm_Prefix_Run/{sl['slice_dir_name']}/{rep['serial']}/{rep['entry']}/"
            else:
                vp = f"/home/jxtinno/Norm_Prefix_Run/{sl['slice_dir_name']}/{rep['serial']}/aee_exp/{rep['entry']}/{rep['entry']}.dbg.DEC/__exp_main.txt"
            rpaths.append({"occurrence_key": rep["occurrence_key"], "vendor_path": vp})
        render_slices.append({"slice_key": sl["slice_key"], "resolved_paths": rpaths})

    async with async_db_factory() as session:
        rendered = await render_delivery_export_final_xls(
            session, exp["export_id"], attempt=1, exporter_host_id="storage-831",
            slices=render_slices, object_store=fake_store,
        )
    assert len(rendered["slices"]) == 3


# ── I5：v2_delivery_export 僵死导出取消逃生门与事件推送 ────────────────────────


@pytest.mark.asyncio
async def test_cancel_stale_export_escape_hatch_releases_lock_and_allows_reissue(
    async_db_factory, monkeypatch,
):
    fake_store = FakeObjectStore()
    fake_nats = FakeNatsBus()
    _, root_id = await _seed_dual_platform_multi_build_tree(async_db_factory)
    events: list[tuple[str, str, dict[str, Any]]] = []

    async def _record(room: str, event_type: str, payload: dict[str, Any]):
        events.append((room, event_type, dict(payload)))
        return None

    monkeypatch.setattr(export_v2_mod, "is_ws_v2_enabled", lambda: True)
    monkeypatch.setattr(export_v2_mod, "publish_ui_event", _record)

    async with async_db_factory() as session:
        manifest = await create_freeze_package(
            session, root_plan_run_id=root_id, object_store=fake_store, username="qa",
        )
    package_id = manifest["package_id"]
    msha = manifest["manifest_sha256"]

    # 1) PENDING 可直接取消，冻结包保持 PENDING_EXPORT，随后可立即重发
    async with async_db_factory() as session:
        exp1 = await request_delivery_export(
            session, package_id, manifest_sha256=msha,
            target_folder_name="Cancel_Target_1", merge_strategy="create_new",
            object_store=fake_store, nats_bus=fake_nats, username="qa",
        )
        cancelled = await cancel_delivery_export(
            session, exp1["export_id"], force=False, is_admin=False, username="qa",
            reason="operator abort stale pending",
        )
        pkg = (
            await session.execute(
                select(V2DeliveryPackage).where(V2DeliveryPackage.package_id == package_id)
            )
        ).scalar_one()
    assert cancelled["status"] == EXPORT_STATUS_FAILED
    assert cancelled["error_code"] == EXPORT_ERROR_CANCELLED_BY_OPERATOR
    assert cancelled["completed_at"] is not None
    assert pkg.status == PACKAGE_STATUS_PENDING_EXPORT
    async with async_db_factory() as session:
        audit_rows = (
            await session.execute(
                select(AuditLog).where(
                    AuditLog.action == "v2_delivery_export_cancelled",
                    AuditLog.resource_id == exp1["export_id"],
                )
            )
        ).scalars().all()
    assert len(audit_rows) == 1
    assert audit_rows[0].details["previous_status"] == EXPORT_STATUS_PENDING

    # 已终态行再次取消 409
    async with async_db_factory() as session:
        with pytest.raises(DeliveryV2Error) as exc_terminal:
            await cancel_delivery_export(session, exp1["export_id"], is_admin=True, force=True)
    assert exc_terminal.value.status_code == 409
    assert exc_terminal.value.code == "delivery_export_terminal"

    # 2) RUNNING 未过期：非 admin force 403、无 force 409，均不改行；已过期可普通取消
    t0 = datetime.now(timezone.utc)
    async with async_db_factory() as session:
        exp2 = await request_delivery_export(
            session, package_id, manifest_sha256=msha,
            target_folder_name="Cancel_Target_2", merge_strategy="create_new",
            object_store=fake_store, nats_bus=fake_nats, username="qa", now=t0,
        )
        claim = await claim_delivery_export(
            session, exp2["export_id"], exporter_host_id="storage-831",
            object_store=fake_store, now=t0,
        )
    assert claim["attempt"] == 1

    async with async_db_factory() as session:
        with pytest.raises(DeliveryV2Error) as exc_force:
            await cancel_delivery_export(
                session, exp2["export_id"], force=True, is_admin=False, now=t0 + timedelta(seconds=10),
            )
    assert exc_force.value.status_code == 403
    assert exc_force.value.code == "delivery_export_force_forbidden"

    async with async_db_factory() as session:
        with pytest.raises(DeliveryV2Error) as exc_active:
            await cancel_delivery_export(
                session, exp2["export_id"], force=False, is_admin=False, now=t0 + timedelta(seconds=10),
            )
    assert exc_active.value.status_code == 409
    assert exc_active.value.code == "delivery_export_claim_active"
    async with async_db_factory() as session:
        row = (
            await session.execute(
                select(V2DeliveryExport).where(V2DeliveryExport.export_id == exp2["export_id"])
            )
        ).scalar_one()
        assert row.status == "RUNNING"

    async with async_db_factory() as session:
        expired_cancel = await cancel_delivery_export(
            session, exp2["export_id"], force=False, is_admin=False,
            now=t0 + timedelta(seconds=2000), username="qa",
        )
        pkg2 = (
            await session.execute(
                select(V2DeliveryPackage).where(V2DeliveryPackage.package_id == package_id)
            )
        ).scalar_one()
    assert expired_cancel["status"] == EXPORT_STATUS_FAILED
    assert expired_cancel["error_code"] == EXPORT_ERROR_CANCELLED_BY_OPERATOR
    assert pkg2.status == PACKAGE_STATUS_PENDING_EXPORT

    # 3) admin 显式强撤未过期 RUNNING，且取消后可立即重发导出
    async with async_db_factory() as session:
        exp3 = await request_delivery_export(
            session, package_id, manifest_sha256=msha,
            target_folder_name="Cancel_Target_3", merge_strategy="create_new",
            object_store=fake_store, nats_bus=fake_nats, username="qa", now=t0,
        )
        await claim_delivery_export(
            session, exp3["export_id"], exporter_host_id="storage-831",
            object_store=fake_store, now=t0,
        )
        admin_cancelled = await cancel_delivery_export(
            session, exp3["export_id"], force=True, is_admin=True,
            now=t0 + timedelta(seconds=1), username="superadmin",
            reason="manual force revoke",
        )
        pkg3 = (
            await session.execute(
                select(V2DeliveryPackage).where(V2DeliveryPackage.package_id == package_id)
            )
        ).scalar_one()
    assert admin_cancelled["status"] == EXPORT_STATUS_FAILED
    assert admin_cancelled["error_code"] == EXPORT_ERROR_CANCELLED_BY_OPERATOR
    assert pkg3.status == PACKAGE_STATUS_PENDING_EXPORT

    async with async_db_factory() as session:
        reissued = await request_delivery_export(
            session, package_id, manifest_sha256=msha,
            target_folder_name="Cancel_Target_4", merge_strategy="create_new",
            object_store=fake_store, nats_bus=fake_nats, username="qa",
        )
    assert reissued["status"] == EXPORT_STATUS_PENDING

    status_events = [e for e in events if e[1] == "v2.delivery.export_status"]
    assert status_events, "取消路径必须发布 v2.delivery.export_status"
    assert all(e[0] == f"plan_run:{root_id}" for e in status_events)
    cancelled_events = [
        e[2] for e in status_events
        if e[2]["status"] == EXPORT_STATUS_FAILED
        and e[2]["error_code"] == EXPORT_ERROR_CANCELLED_BY_OPERATOR
    ]
    assert len(cancelled_events) == 3
    assert any(e["event_reason"] == "cancelled" for e in cancelled_events)


@pytest.mark.asyncio
async def test_http_cancel_export_endpoint_role_rules_and_reissue(
    async_db_factory, monkeypatch,
):
    fake_store = FakeObjectStore()
    fake_nats = FakeNatsBus()
    _, root_id = await _seed_dual_platform_multi_build_tree(async_db_factory)
    async with async_db_factory() as session:
        manifest = await create_freeze_package(
            session, root_plan_run_id=root_id, object_store=fake_store, username="qa",
        )
        package_id = manifest["package_id"]
        msha = manifest["manifest_sha256"]
        exp = await request_delivery_export(
            session, package_id, manifest_sha256=msha,
            target_folder_name="Http_Cancel_Target", merge_strategy="create_new",
            object_store=fake_store, nats_bus=fake_nats, username="qa",
        )
    export_id = exp["export_id"]

    app = FastAPI()
    app.include_router(delivery_v2_router)
    holder = {"role": "user"}

    async def _override_async_db():
        async with async_db_factory() as session:
            yield session

    def _dummy_sync_db():
        yield None

    app.dependency_overrides[get_async_db] = _override_async_db
    app.dependency_overrides[get_db] = _dummy_sync_db
    app.dependency_overrides[get_current_active_user_async] = lambda: SimpleNamespace(
        id=None, username="qb_user", role=holder["role"], is_active=True,
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        r_cancel = await client.post(f"/api/v2/delivery/exports/{export_id}/cancel")
        assert r_cancel.status_code == 200, r_cancel.text
        data = r_cancel.json()["data"]
        assert data["status"] == EXPORT_STATUS_FAILED
        assert data["error_code"] == EXPORT_ERROR_CANCELLED_BY_OPERATOR

    async with async_db_factory() as session:
        pkg = (
            await session.execute(
                select(V2DeliveryPackage).where(V2DeliveryPackage.package_id == package_id)
            )
        ).scalar_one()
        assert pkg.status == PACKAGE_STATUS_PENDING_EXPORT
        exp2 = await request_delivery_export(
            session, package_id, manifest_sha256=msha,
            target_folder_name="Http_Cancel_Target_2", merge_strategy="create_new",
            object_store=fake_store, nats_bus=fake_nats, username="qa",
        )
        await claim_delivery_export(
            session, exp2["export_id"], exporter_host_id="storage-831",
            object_store=fake_store,
        )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        r_force_user = await client.post(
            f"/api/v2/delivery/exports/{exp2['export_id']}/cancel",
            json={"force": True, "reason": "try force"},
        )
        assert r_force_user.status_code == 403
        assert r_force_user.json()["detail"]["code"] == "delivery_export_force_forbidden"

        holder["role"] = "admin"
        r_force_admin = await client.post(
            f"/api/v2/delivery/exports/{exp2['export_id']}/cancel",
            json={"force": True, "reason": "admin revoke"},
        )
        assert r_force_admin.status_code == 200, r_force_admin.text
        assert r_force_admin.json()["data"]["status"] == EXPORT_STATUS_FAILED
        assert r_force_admin.json()["data"]["error_code"] == EXPORT_ERROR_CANCELLED_BY_OPERATOR
