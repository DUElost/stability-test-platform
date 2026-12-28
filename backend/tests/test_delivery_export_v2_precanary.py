"""#4624 U5 / #4608 P1 #2：Stage B 导出一致性预检反例（service 层直测，不耦合路由鉴权）。

覆盖：
1. `request_delivery_export` 持 `V2DeliveryPackage → V2DeliveryExport` 固定锁序惰性回收：
   - 僵死 `PENDING`（`claim_expires_at IS NULL` 且 `created_at` 超阈）→ `FAILED` + 审计留痕；
   - 过期 `RUNNING`（`claim_expires_at <= now`）→ `FAILED` + 审计留痕；
   - 回收后同事务成功创建新导出（不再撞 `uq_v2_delivery_export_one_active_per_pkg`）；
   - 未超阈/未过期时仍返回 409 `delivery_export_in_progress`。
2. `_validate_resolved_vendor_path` 与 `render_delivery_export_final_xls` 双端白名单：
   - 同切片复用 `(serial, entry)` 的确定性安全后缀 `<entry>__<sha8>` 被接受；
   - 非法后缀/路径穿越仍被 CP 400 `delivery_export_invalid_vendor_path` 拒绝。
"""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from typing import Any, Optional
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
import xlrd

from backend.core.database import normalize_async_database_url
from backend.core.object_store import (
    ObjectRole,
    ObjectStoreError,
    PresignedUrlGrant,
    StoredObjectMeta,
    validate_object_key,
)
from backend.models.audit import AuditLog
from backend.models.delivery_v2 import V2DeliveryExport, V2DeliveryPackage
from backend.models.enums import JobStatus, PlanRunStatus
from backend.models.host import Device, Host
from backend.models.issue_fact import IssueOccurrence, IssueSignature
from backend.models.job import JobInstance
from backend.models.log_funnel_v2 import V2JobStreamState, V2LogOccurrence
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun
from backend.services.delivery_export_v2 import (
    EXPORT_ERROR_RECLAIMED_EXPIRED_RUNNING,
    EXPORT_ERROR_RECLAIMED_STALE_PENDING,
    EXPORT_STATUS_FAILED,
    EXPORT_STATUS_PENDING,
    PENDING_EXPORT_STALE_TIMEOUT,
    DeliveryV2Error,
    _validate_resolved_vendor_path,
    claim_delivery_export,
    render_delivery_export_final_xls,
    request_delivery_export,
)
from backend.services.delivery_v2 import (
    PACKAGE_STATUS_PENDING_EXPORT,
    create_freeze_package,
)


class FakeObjectStore:
    """内存版 S3 兼容对象存储桩（实现 ObjectStoreClient 异步接口，零外部依赖）。"""

    def __init__(self) -> None:
        self.blobs: dict[tuple[str, str], bytes] = {}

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
    def __init__(self) -> None:
        self.published: list[dict[str, Any]] = []

    async def publish_jetstream(
        self,
        subject: str,
        payload: bytes,
        *,
        msg_id: Optional[str] = None,
    ) -> None:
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


def _default_specs(tag: str) -> list[dict[str, str]]:
    return [
        {
            "platform": "MTK",
            "build_version": "MLD-V150",
            "sig": f"mtk|JE|com.demo.precanary.{tag}|npe",
            "subtype": "JE",
            "entry": "db.01.JE",
            "obj_key": f"runs/precanary/{tag}/v150.tar.zst",
            "sha": "1" * 64,
        },
    ]


async def _seed_tree(
    factory: async_sessionmaker[AsyncSession],
    *,
    specs: Optional[list[dict[str, str]]] = None,
) -> tuple[int, int]:
    tag = uuid.uuid4().hex[:6]
    active_specs = specs if specs is not None else _default_specs(tag)
    now = datetime.now(timezone.utc)
    async with factory() as session:
        plan = Plan(name=f"u5-precanary-plan-{tag}", timeout_seconds=3600)
        session.add(plan)
        await session.flush()
        root = PlanRun(
            plan_id=int(plan.id),
            status=PlanRunStatus.SUCCESS.value,
            plan_snapshot={"plan": {"name": "u5-precanary-plan"}, "steps": []},
            run_type="MANUAL",
            chain_role="root",
            chain_index=0,
            terminal_effects_state="done",
            started_at=now - timedelta(minutes=30),
            total_job_count=1,
        )
        session.add(root)
        await session.flush()
        host_id = f"h-u5-{tag}"
        session.add(Host(id=host_id, hostname=host_id, status="ONLINE", ip_address="198.51.100.30"))
        await session.flush()
        serial = f"SER-U5-{tag}"
        dev = Device(serial=serial, host_id=host_id, status="IDLE", adb_connected=True, lease_generation=1)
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
        session.add(V2JobStreamState(
            job_id=int(job.id),
            plan_run_id=int(root.id),
            root_plan_run_id=int(root.id),
            host_id=host_id,
            device_serial=serial,
            platform="MTK",
            collector_health_status="OK",
            health_alert_active=False,
            max_received_seq=len(active_specs),
            received_occurrence_count=len(active_specs),
            log_stream_final_seq=len(active_specs),
            log_occurrence_count=len(active_specs),
            log_stream_complete=True,
            terminal_status=JobStatus.COMPLETED.value,
            completed_at=now,
            baseline_frozen_at=now - timedelta(minutes=25),
        ))
        sig_cache: dict[tuple[str, str, str], IssueSignature] = {}
        for seq, sp in enumerate(active_specs, start=1):
            sig_value = sp.get("sig") or f"{sp['platform'].lower()}|{sp['subtype']}|com.demo.{tag}|sig-{seq}"
            sig_key = (sp["platform"], sp["subtype"], sig_value)
            sig = sig_cache.get(sig_key)
            if sig is None:
                sig = IssueSignature(
                    signature_raw=sig_value,
                    normalized_key=sig_value,
                    platform=sp["platform"],
                    event_type=sp["subtype"],
                    issue_keys=[],
                    first_seen_at=now,
                    last_seen_at=now,
                )
                session.add(sig)
                await session.flush()
                sig_cache[sig_key] = sig
            occ_key = f"occ-u5-{uuid.uuid4().hex[:16]}"
            io_row = IssueOccurrence(
                signature_id=int(sig.id),
                occurrence_key=occ_key,
                serial=serial,
                build_version=sp["build_version"],
                risk_level=sp.get("risk_level", "B"),
                observed_at=now,
                first_seen_source="local",
                first_seen_plan_run_id=int(root.id),
            )
            session.add(io_row)
            await session.flush()
            upload_state = str(sp.get("upload_state", "VERIFIED"))
            verified = upload_state == "VERIFIED"
            session.add(V2LogOccurrence(
                occurrence_key=occ_key,
                plan_run_id=int(root.id),
                root_plan_run_id=int(root.id),
                job_id=int(job.id),
                host_id=host_id,
                device_serial=serial,
                platform=sp["platform"],
                build_version=sp["build_version"],
                build_version_missing=False,
                issue_signature_id=int(sig.id),
                issue_occurrence_id=int(io_row.id),
                issue_signature=sig_value,
                event_subtype=sp["subtype"],
                process_name="com.demo.app",
                risk_level=sp.get("risk_level", "B"),
                event_dir_name=sp["entry"],
                summary_excerpt="summary",
                occurred_at=now,
                collector_health="OK",
                execution_epoch=1,
                lease_fencing_token=1,
                stream_seq=seq,
                is_representative=bool(sp.get("is_representative", True)),
                upload_state=upload_state,
                upload_bucket="stp-evidence" if verified else None,
                upload_object_key=sp["obj_key"] if verified else None,
                upload_sha256=sp["sha"] if verified else None,
                upload_size_bytes=4096 if verified else None,
                zstd_verified=verified,
                upload_verified_at=now if verified else None,
            ))
        await session.commit()
        return int(plan.id), int(root.id)


async def _make_package(factory, fake_store: FakeObjectStore) -> tuple[str, str]:
    _, root_id = await _seed_tree(factory)
    async with factory() as session:
        manifest = await create_freeze_package(
            session, root_plan_run_id=root_id, object_store=fake_store, username="qa",
        )
    return str(manifest["package_id"]), str(manifest["manifest_sha256"])


@pytest.mark.asyncio
async def test_lazy_reclaim_stale_pending_and_expired_running(async_db_factory):
    fake_store = FakeObjectStore()
    fake_nats = FakeNatsBus()
    package_id, msha = await _make_package(async_db_factory, fake_store)

    t0 = datetime(2026, 12, 23, 1, 0, tzinfo=timezone.utc)
    async with async_db_factory() as session:
        exp1 = await request_delivery_export(
            session, package_id, manifest_sha256=msha,
            target_folder_name="Precanary_Target_1", merge_strategy="create_new",
            object_store=fake_store, nats_bus=fake_nats, username="qa", now=t0,
        )
    assert exp1["status"] == EXPORT_STATUS_PENDING
    stale_row_id = exp1["export_id"]

    # 1) PENDING 未超受控僵死阈值 → 仍 409 delivery_export_in_progress
    async with async_db_factory() as session:
        with pytest.raises(DeliveryV2Error) as exc_pending_active:
            await request_delivery_export(
                session, package_id, manifest_sha256=msha,
                target_folder_name="Precanary_Target_2", merge_strategy="create_new",
                object_store=fake_store, nats_bus=fake_nats, username="qa",
                now=t0 + PENDING_EXPORT_STALE_TIMEOUT - timedelta(seconds=1),
            )
    assert exc_pending_active.value.status_code == 409
    assert exc_pending_active.value.code == "delivery_export_in_progress"

    # 2) PENDING 超阈（claim_expires_at IS NULL、created_at 超阈）→ 惰性回收 FAILED + 审计并放行新导出
    async with async_db_factory() as session:
        exp2 = await request_delivery_export(
            session, package_id, manifest_sha256=msha,
            target_folder_name="Precanary_Target_2", merge_strategy="create_new",
            object_store=fake_store, nats_bus=fake_nats, username="qa",
            now=t0 + PENDING_EXPORT_STALE_TIMEOUT + timedelta(seconds=1),
        )
    assert exp2["status"] == EXPORT_STATUS_PENDING
    assert exp2["export_id"] != stale_row_id
    async with async_db_factory() as session:
        old_row = (
            await session.execute(
                select(V2DeliveryExport).where(V2DeliveryExport.export_id == stale_row_id)
            )
        ).scalar_one()
        pkg_row = (
            await session.execute(
                select(V2DeliveryPackage).where(V2DeliveryPackage.package_id == package_id)
            )
        ).scalar_one()
        audits = (
            await session.execute(
                select(AuditLog).where(
                    AuditLog.action == "v2_delivery_export_failed",
                    AuditLog.resource_id == stale_row_id,
                )
            )
        ).scalars().all()
    assert old_row.status == EXPORT_STATUS_FAILED
    assert old_row.claim_expires_at is None
    assert old_row.error_code == EXPORT_ERROR_RECLAIMED_STALE_PENDING
    assert old_row.completed_at is not None
    assert pkg_row.status == PACKAGE_STATUS_PENDING_EXPORT
    assert len(audits) == 1
    assert audits[0].details["reclaim_reason"] == "stale_pending"
    assert audits[0].details["previous_status"] == EXPORT_STATUS_PENDING

    # 3) RUNNING 未过期 → 409；过期（claim_expires_at <= now）→ 惰性回收 FAILED + 审计并放行新导出
    t1 = datetime(2026, 12, 23, 2, 0, tzinfo=timezone.utc)
    async with async_db_factory() as session:
        claim = await claim_delivery_export(
            session, exp2["export_id"], exporter_host_id="storage-831",
            object_store=fake_store, now=t1,
        )
    assert claim["attempt"] == 1
    async with async_db_factory() as session:
        with pytest.raises(DeliveryV2Error) as exc_running_active:
            await request_delivery_export(
                session, package_id, manifest_sha256=msha,
                target_folder_name="Precanary_Target_3", merge_strategy="create_new",
                object_store=fake_store, nats_bus=fake_nats, username="qa",
                now=t1 + timedelta(seconds=1799),
            )
    assert exc_running_active.value.status_code == 409
    assert exc_running_active.value.code == "delivery_export_in_progress"

    async with async_db_factory() as session:
        exp3 = await request_delivery_export(
            session, package_id, manifest_sha256=msha,
            target_folder_name="Precanary_Target_3", merge_strategy="create_new",
            object_store=fake_store, nats_bus=fake_nats, username="qa",
            now=t1 + timedelta(seconds=1801),
        )
    assert exp3["status"] == EXPORT_STATUS_PENDING
    async with async_db_factory() as session:
        running_row = (
            await session.execute(
                select(V2DeliveryExport).where(V2DeliveryExport.export_id == exp2["export_id"])
            )
        ).scalar_one()
        audits2 = (
            await session.execute(
                select(AuditLog).where(
                    AuditLog.action == "v2_delivery_export_failed",
                    AuditLog.resource_id == exp2["export_id"],
                )
            )
        ).scalars().all()
    assert running_row.status == EXPORT_STATUS_FAILED
    assert running_row.error_code == EXPORT_ERROR_RECLAIMED_EXPIRED_RUNNING
    assert len(audits2) == 1
    assert audits2[0].details["reclaim_reason"] == "expired_running"
    assert audits2[0].details["previous_status"] == "RUNNING"


@pytest.mark.asyncio
async def test_freeze_package_escalates_frequency_a_and_keeps_unknown(async_db_factory):
    fake_store = FakeObjectStore()
    tag = uuid.uuid4().hex[:6]
    anr_specs = [
        {
            "platform": "MTK",
            "build_version": "MLD-V150",
            "sig": f"mtk|ANR|com.demo.freq.{tag}|anr",
            "subtype": "ANR",
            "entry": f"db.{idx:02d}.ANR",
            "obj_key": f"runs/precanary/{tag}/anr-{idx}.tar.zst",
            "sha": "3" * 64,
            "risk_level": "B",
            "is_representative": idx == 1,
            "upload_state": "VERIFIED" if idx == 1 else "NONE",
        }
        for idx in range(1, 11)
    ]
    _, root_id = await _seed_tree(async_db_factory, specs=anr_specs)
    async with async_db_factory() as session:
        manifest = await create_freeze_package(
            session, root_plan_run_id=root_id, object_store=fake_store, username="qa",
        )
    issue = manifest["slices"][0]["issues"][0]
    assert issue["count"] == 10
    assert issue["event_subtype"] == "ANR"
    assert issue["risk_level"] == "A"

    # 未知事件组：NONE x 5，存 UNKNOWN，不得误命中 "ne" / "je" 升 A 或折成 B
    unknown_specs = [
        {
            "platform": "MTK",
            "build_version": "MLD-V150",
            "sig": f"mtk|NONE|com.demo.unknown.{tag}|none",
            "subtype": "NONE",
            "entry": f"db.{idx:02d}.NONE",
            "obj_key": f"runs/precanary/{tag}/none-{idx}.tar.zst",
            "sha": "4" * 64,
            "risk_level": "UNKNOWN",
            "is_representative": idx == 1,
            "upload_state": "VERIFIED" if idx == 1 else "NONE",
        }
        for idx in range(1, 6)
    ]
    _, root_id2 = await _seed_tree(async_db_factory, specs=unknown_specs)
    async with async_db_factory() as session:
        manifest2 = await create_freeze_package(
            session, root_plan_run_id=root_id2, object_store=fake_store, username="qa",
        )
    issue2 = manifest2["slices"][0]["issues"][0]
    assert issue2["count"] == 5
    assert issue2["event_subtype"] == "NONE"
    assert issue2["risk_level"] == "UNKNOWN"


@pytest.mark.asyncio
async def test_render_accepts_deterministic_reuse_suffix_and_rejects_illegal_suffix(async_db_factory):
    fake_store = FakeObjectStore()
    fake_nats = FakeNatsBus()
    tag = uuid.uuid4().hex[:6]
    entries = [
        {
            "platform": "MTK",
            "build_version": "MLD-V150",
            "sig": f"mtk|JE|com.demo.shared.{tag}|one",
            "subtype": "JE",
            "entry": "db.01.JE",
            "obj_key": f"runs/precanary/{tag}/one.tar.zst",
            "sha": "a" * 64,
        },
        {
            "platform": "MTK",
            "build_version": "MLD-V150",
            "sig": f"mtk|JE|com.demo.shared.{tag}|two",
            "subtype": "JE",
            "entry": "db.01.JE",
            "obj_key": f"runs/precanary/{tag}/two.tar.zst",
            "sha": "b" * 64,
        },
    ]
    _, root_id = await _seed_tree(async_db_factory, specs=entries)
    async with async_db_factory() as session:
        manifest = await create_freeze_package(
            session, root_plan_run_id=root_id, object_store=fake_store, username="qa",
        )
    package_id = str(manifest["package_id"])
    msha = str(manifest["manifest_sha256"])

    t0 = datetime(2026, 12, 23, 3, 0, tzinfo=timezone.utc)
    async with async_db_factory() as session:
        exp = await request_delivery_export(
            session, package_id, manifest_sha256=msha,
            target_folder_name="Precanary_Reuse", merge_strategy="create_new",
            object_store=fake_store, nats_bus=fake_nats, username="qa", now=t0,
        )
        claim = await claim_delivery_export(
            session, exp["export_id"], exporter_host_id="storage-831",
            object_store=fake_store, now=t0,
        )
    assert len(claim["slices"]) == 1
    sl = claim["slices"][0]
    assert len(sl["representatives"]) == 2
    prefix = f"/home/jxtinno/Precanary_Reuse/{sl['slice_dir_name']}"
    reps = sl["representatives"]
    plain_path = (
        f"{prefix}/{reps[0]['serial']}/aee_exp/{reps[0]['entry']}/"
        f"{reps[0]['entry']}.dbg.DEC/__exp_main.txt"
    )
    suffixed_entry = f"{reps[1]['entry']}__{reps[1]['sha256'][:8]}"
    suffixed_path = (
        f"{prefix}/{reps[1]['serial']}/aee_exp/{suffixed_entry}/"
        f"{reps[1]['entry']}.dbg.DEC/__exp_main.txt"
    )
    slices_payload = [{
        "slice_key": sl["slice_key"],
        "resolved_paths": [
            {"occurrence_key": reps[0]["occurrence_key"], "vendor_path": plain_path},
            {"occurrence_key": reps[1]["occurrence_key"], "vendor_path": suffixed_path},
        ],
    }]

    async with async_db_factory() as session:
        rendered = await render_delivery_export_final_xls(
            session, exp["export_id"], attempt=claim["attempt"],
            exporter_host_id="storage-831", slices=slices_payload,
            object_store=fake_store, now=t0,
        )
    assert len(rendered["slices"]) == 1
    raw_xls = base64.b64decode(rendered["slices"][0]["content_b64"])
    wb = xlrd.open_workbook(file_contents=raw_xls)
    sheet = wb.sheet_by_name("aeeexp")
    rendered_paths = {
        str(sheet.cell_value(row_idx, 1))
        for row_idx in range(1, sheet.nrows)
    }
    assert plain_path in rendered_paths
    assert suffixed_path in rendered_paths

    # 非法后缀（不匹配该代表归档 sha256 前 8 位）与路径穿越必须 400 拒绝
    bad_suffix_payload = json.loads(json.dumps(slices_payload))
    bad_suffix_payload[0]["resolved_paths"][1]["vendor_path"] = (
        f"{prefix}/{reps[1]['serial']}/aee_exp/{reps[1]['entry']}__deadbeef/"
        f"{reps[1]['entry']}.dbg.DEC/__exp_main.txt"
    )
    async with async_db_factory() as session:
        with pytest.raises(DeliveryV2Error) as exc_bad_suffix:
            await render_delivery_export_final_xls(
                session, exp["export_id"], attempt=claim["attempt"],
                exporter_host_id="storage-831", slices=bad_suffix_payload,
                object_store=fake_store, now=t0,
            )
    assert exc_bad_suffix.value.status_code == 400
    assert exc_bad_suffix.value.code == "delivery_export_invalid_vendor_path"

    traversal_payload = json.loads(json.dumps(slices_payload))
    traversal_payload[0]["resolved_paths"][1]["vendor_path"] = (
        f"{prefix}/{reps[1]['serial']}/aee_exp/../../evil/__exp_main.txt"
    )
    async with async_db_factory() as session:
        with pytest.raises(DeliveryV2Error) as exc_traversal:
            await render_delivery_export_final_xls(
                session, exp["export_id"], attempt=claim["attempt"],
                exporter_host_id="storage-831", slices=traversal_payload,
                object_store=fake_store, now=t0,
            )
    assert exc_traversal.value.status_code == 400
    assert exc_traversal.value.code == "delivery_export_invalid_vendor_path"


def test_validate_resolved_vendor_path_both_platforms_whitelist():
    sha = "0123456789abcdef" + "0" * 48
    sha8 = sha[:8]
    # UNISOC plain + matching deterministic suffix
    plain_uni = "/home/jxtinno/Target/unisoc_V56_aaaaaaaa/SER1/ANR.4001/"
    assert _validate_resolved_vendor_path(
        platform="unisoc", vendor_prefix="/home/jxtinno", target_folder_name="Target",
        slice_dir_name="unisoc_V56_aaaaaaaa", serial="SER1", entry="ANR.4001",
        resolved_path=plain_uni, archive_sha256=sha,
    ) == plain_uni
    suffixed_uni = f"/home/jxtinno/Target/unisoc_V56_aaaaaaaa/SER1/ANR.4001__{sha8}/"
    assert _validate_resolved_vendor_path(
        platform="unisoc", vendor_prefix="/home/jxtinno", target_folder_name="Target",
        slice_dir_name="unisoc_V56_aaaaaaaa", serial="SER1", entry="ANR.4001",
        resolved_path=suffixed_uni, archive_sha256=sha,
    ) == suffixed_uni
    with pytest.raises(DeliveryV2Error) as exc_uni_bad:
        _validate_resolved_vendor_path(
            platform="unisoc", vendor_prefix="/home/jxtinno", target_folder_name="Target",
            slice_dir_name="unisoc_V56_aaaaaaaa", serial="SER1", entry="ANR.4001",
            resolved_path="/home/jxtinno/Target/unisoc_V56_aaaaaaaa/SER1/ANR.4001__deadbeef/",
            archive_sha256=sha,
        )
    assert exc_uni_bad.value.status_code == 400
    assert exc_uni_bad.value.code == "delivery_export_invalid_vendor_path"

    # MTK plain + matching suffix; mismatched suffix / traversal rejected
    plain_mtk = (
        "/home/jxtinno/Target/mtk_V150_bbbbbbbb/SER2/aee_exp/db.01.JE/"
        "db.01.JE.dbg.DEC/__exp_main.txt"
    )
    assert _validate_resolved_vendor_path(
        platform="mtk", vendor_prefix="/home/jxtinno", target_folder_name="Target",
        slice_dir_name="mtk_V150_bbbbbbbb", serial="SER2", entry="db.01.JE",
        resolved_path=plain_mtk, archive_sha256=sha,
    ) == plain_mtk
    suffixed_mtk = (
        f"/home/jxtinno/Target/mtk_V150_bbbbbbbb/SER2/aee_exp/db.01.JE__{sha8}/"
        "db.01.JE.dbg.DEC/__exp_main.txt"
    )
    assert _validate_resolved_vendor_path(
        platform="mtk", vendor_prefix="/home/jxtinno", target_folder_name="Target",
        slice_dir_name="mtk_V150_bbbbbbbb", serial="SER2", entry="db.01.JE",
        resolved_path=suffixed_mtk, archive_sha256=sha,
    ) == suffixed_mtk
    with pytest.raises(DeliveryV2Error) as exc_mtk_bad:
        _validate_resolved_vendor_path(
            platform="mtk", vendor_prefix="/home/jxtinno", target_folder_name="Target",
            slice_dir_name="mtk_V150_bbbbbbbb", serial="SER2", entry="db.01.JE",
            resolved_path=(
                "/home/jxtinno/Target/mtk_V150_bbbbbbbb/SER2/aee_exp/db.01.JE__deadbeef/"
                "db.01.JE.dbg.DEC/__exp_main.txt"
            ),
            archive_sha256=sha,
        )
    assert exc_mtk_bad.value.status_code == 400
    assert exc_mtk_bad.value.code == "delivery_export_invalid_vendor_path"
