"""PostgreSQL schema & constraint contracts for ADR-0066 v2.0 U1.

Verifies ``device_desired_network`` and the extended ``device_network_session``
constraints and split partial unique indexes against real PostgreSQL.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy.exc

from backend.models.device_lease import DeviceLease
from backend.models.host import Device, Host
from backend.models.job import JobInstance
from backend.models.network_session import DeviceDesiredNetwork, DeviceNetworkSession
from backend.models.plan import Plan
from backend.models.plan_run import PlanRun
from backend.models.resource_pool import ResourcePool
from backend.services.network_supply import (
    get_device_desired_network_sync,
    list_device_desired_networks_sync,
)


@pytest.fixture
def schema_fixture(db_session):
    host = Host(id="u1-host", hostname="u1-host")
    plan = Plan(name="u1-plan")
    wifi_pool = ResourcePool(
        name="u1-wifi-pool",
        resource_type="wifi",
        config={"ssid": "Lab-U1", "password": "secret"},
        max_concurrent_devices=10,
    )
    db_session.add_all([host, plan, wifi_pool])
    db_session.flush()

    d1 = Device(serial="u1-dev-1", host_id="u1-host")
    d2 = Device(serial="u1-dev-2", host_id="u1-host")
    plan_run = PlanRun(
        plan_id=plan.id,
        status="RUNNING",
        plan_snapshot={},
        run_type="MANUAL",
    )
    db_session.add_all([d1, d2, plan_run])
    db_session.flush()

    job = JobInstance(
        plan_run_id=plan_run.id,
        plan_id=plan.id,
        device_id=d1.id,
        host_id="u1-host",
        pipeline_def={"lifecycle": {}},
        status="PENDING",
    )
    db_session.add(job)
    db_session.commit()
    return {
        "host": host,
        "plan": plan,
        "plan_run": plan_run,
        "job": job,
        "wifi_pool": wifi_pool,
        "d1": d1,
        "d2": d2,
    }


def _make_maint_lease(db_session, *, device: Device, generation: int) -> DeviceLease:
    now = datetime.now(timezone.utc)
    lease = DeviceLease(
        device_id=device.id,
        job_id=None,
        host_id=device.host_id,
        lease_type="MAINTENANCE",
        status="ACTIVE",
        fencing_token=f"tok-{device.id}-{generation}",
        lease_generation=generation,
        agent_instance_id="control-plane",
        reason="return_debt",
        holder="system",
        acquired_at=now,
        renewed_at=now,
        expires_at=now + timedelta(hours=1),
    )
    db_session.add(lease)
    db_session.flush()
    return lease


class TestDeviceDesiredNetworkSchema:
    def test_wifi_and_usbnet_desired_rows_and_cascade_delete(self, db_session, schema_fixture):
        d1 = schema_fixture["d1"]
        d2 = schema_fixture["d2"]
        pool = schema_fixture["wifi_pool"]

        row_wifi = DeviceDesiredNetwork(
            device_id=d1.id,
            resource_type="wifi",
            egress="direct",
            resource_pool_id=pool.id,
            desired_generation=1,
            enabled_by="alice",
        )
        row_usb = DeviceDesiredNetwork(
            device_id=d2.id,
            resource_type="usb_net",
            egress="vpn",
            resource_pool_id=None,
            desired_generation=2,
            enabled_by="bob",
        )
        db_session.add_all([row_wifi, row_usb])
        db_session.commit()

        fetched = get_device_desired_network_sync(db_session, d1.id)
        assert fetched is not None
        assert fetched.resource_pool_id == pool.id
        listed = list_device_desired_networks_sync(db_session, device_ids=[d1.id, d2.id])
        assert [row.device_id for row in listed] == sorted([d1.id, d2.id])
        assert list_device_desired_networks_sync(db_session, device_ids=[]) == []

        d2_id = d2.id
        db_session.delete(d2)
        db_session.commit()
        db_session.expire_all()
        assert get_device_desired_network_sync(db_session, d2_id) is None

    def test_pool_binding_check_constraints(self, db_session, schema_fixture):
        d1 = schema_fixture["d1"]
        d2 = schema_fixture["d2"]
        pool = schema_fixture["wifi_pool"]

        bad_wifi = DeviceDesiredNetwork(
            device_id=d1.id,
            resource_type="wifi",
            egress="direct",
            resource_pool_id=None,
            desired_generation=1,
        )
        db_session.add(bad_wifi)
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            db_session.commit()
        db_session.rollback()

        bad_usb = DeviceDesiredNetwork(
            device_id=d2.id,
            resource_type="usb_net",
            egress="direct",
            resource_pool_id=pool.id,
            desired_generation=1,
        )
        db_session.add(bad_usb)
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            db_session.commit()
        db_session.rollback()


class TestDeviceNetworkSessionV2Constraints:
    def test_device_source_wifi_allows_release_failed_with_null_lease(
        self, db_session, schema_fixture
    ):
        d1 = schema_fixture["d1"]
        pool = schema_fixture["wifi_pool"]

        sess = DeviceNetworkSession(
            device_id=d1.id,
            host_id=d1.host_id,
            resource_pool_id=pool.id,
            resource_type="wifi",
            egress="direct",
            source="device",
            lease_id=None,
            generation=1,
            status="RELEASE_FAILED",
        )
        db_session.add(sess)
        db_session.commit()
        assert sess.id is not None

    def test_device_source_usbnet_release_failed_requires_lease_and_allows_backfill(
        self, db_session, schema_fixture
    ):
        d1 = schema_fixture["d1"]

        bad_usb = DeviceNetworkSession(
            device_id=d1.id,
            host_id=d1.host_id,
            resource_pool_id=None,
            resource_type="usb_net",
            egress="vpn",
            source="device",
            lease_id=None,
            generation=1,
            status="RELEASE_FAILED",
        )
        db_session.add(bad_usb)
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            db_session.commit()
        db_session.rollback()

        sess = DeviceNetworkSession(
            device_id=d1.id,
            host_id=d1.host_id,
            resource_pool_id=None,
            resource_type="usb_net",
            egress="vpn",
            source="device",
            lease_id=None,
            generation=1,
            status="ACTIVE",
        )
        db_session.add(sess)
        db_session.commit()

        lease = _make_maint_lease(db_session, device=d1, generation=2)
        sess.lease_id = lease.id
        sess.generation = lease.lease_generation
        sess.status = "RELEASE_FAILED"
        db_session.commit()

        sess.status = "RELEASED"
        sess.release_reason = "debt_discharged"
        sess.released_at = datetime.now(timezone.utc)
        db_session.commit()
        assert sess.lease_id == lease.id

    def test_device_source_source_fields_and_wifi_pool_checks(
        self, db_session, schema_fixture
    ):
        d1 = schema_fixture["d1"]
        pool = schema_fixture["wifi_pool"]

        missing_wifi_pool = DeviceNetworkSession(
            device_id=d1.id,
            host_id=d1.host_id,
            resource_pool_id=None,
            resource_type="wifi",
            egress="direct",
            source="device",
            lease_id=None,
            generation=1,
            status="PROVISIONING",
        )
        db_session.add(missing_wifi_pool)
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            db_session.commit()
        db_session.rollback()

        with_ttl = DeviceNetworkSession(
            device_id=d1.id,
            host_id=d1.host_id,
            resource_pool_id=pool.id,
            resource_type="wifi",
            egress="direct",
            source="device",
            lease_id=None,
            generation=1,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            status="PROVISIONING",
        )
        db_session.add(with_ttl)
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            db_session.commit()
        db_session.rollback()

    def test_split_partial_unique_indexes_allow_reserved_plus_runtime_and_reject_duplicates(
        self, db_session, schema_fixture
    ):
        d1 = schema_fixture["d1"]
        pool = schema_fixture["wifi_pool"]
        job = schema_fixture["job"]
        plan_run = schema_fixture["plan_run"]

        runtime_dev = DeviceNetworkSession(
            device_id=d1.id,
            host_id=d1.host_id,
            resource_pool_id=None,
            resource_type="usb_net",
            egress="direct",
            source="device",
            lease_id=None,
            generation=3,
            status="PROVISION_FAILED",
        )
        reserved_job = DeviceNetworkSession(
            device_id=d1.id,
            host_id=d1.host_id,
            resource_pool_id=pool.id,
            resource_type="wifi",
            egress="direct",
            source="job",
            plan_run_id=plan_run.id,
            job_instance_id=job.id,
            lease_id=None,
            generation=None,
            saved_desired_pool_id=None,
            saved_desired_type="usb_net",
            saved_desired_egress="direct",
            saved_desired_generation=3,
            status="RESERVED",
        )
        db_session.add_all([runtime_dev, reserved_job])
        db_session.commit()

        dup_runtime = DeviceNetworkSession(
            device_id=d1.id,
            host_id=d1.host_id,
            resource_pool_id=pool.id,
            resource_type="wifi",
            egress="direct",
            source="device",
            lease_id=None,
            generation=4,
            status="PROVISIONING",
        )
        db_session.add(dup_runtime)
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            db_session.commit()
        db_session.rollback()

        dup_reserved = DeviceNetworkSession(
            device_id=d1.id,
            host_id=d1.host_id,
            resource_pool_id=pool.id,
            resource_type="wifi",
            egress="direct",
            source="job",
            plan_run_id=plan_run.id,
            job_instance_id=job.id,
            lease_id=None,
            generation=None,
            status="RESERVED",
        )
        db_session.add(dup_reserved)
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            db_session.commit()
        db_session.rollback()
