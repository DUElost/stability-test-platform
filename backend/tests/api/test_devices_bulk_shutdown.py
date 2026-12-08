"""POST /api/v1/devices/bulk-shutdown"""

from __future__ import annotations

import pytest

from backend.models.audit import AuditLog
from backend.models.host import Device
from backend.realtime.socketio_server import AgentNotConnectedError


@pytest.mark.asyncio
async def test_bulk_shutdown_success_and_audits(
    client, db_session, sample_device, sample_host, admin_headers, monkeypatch,
):
    async def fake_rpc(host_id, event, data, *, timeout=10.0):
        assert host_id == sample_host.id
        assert event == "control"
        assert data["command"] == "shutdown_devices"
        assert data["payload"]["serials"] == [sample_device.serial]
        assert timeout >= 30.0
        return {
            "ok": True,
            "results": [{"serial": sample_device.serial, "ok": True}],
        }

    monkeypatch.setattr(
        "backend.services.device_shutdown.call_agent_rpc",
        fake_rpc,
    )
    response = client.post(
        "/api/v1/devices/bulk-shutdown",
        json={"device_ids": [sample_device.id]},
        headers=admin_headers,
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["ok"] == 1
    assert data["failed"] == 0
    assert data["skipped"] == 0
    assert data["results"][0]["status"] == "ok"

    audit = (
        db_session.query(AuditLog)
        .filter(AuditLog.action == "bulk_shutdown")
        .order_by(AuditLog.id.desc())
        .first()
    )
    assert audit is not None
    assert audit.details["ok"] == 1
    assert audit.details["device_ids"] == [sample_device.id]


def test_bulk_shutdown_forbidden_for_non_admin(
    client, sample_device, auth_headers,
):
    response = client.post(
        "/api/v1/devices/bulk-shutdown",
        json={"device_ids": [sample_device.id]},
        headers=auth_headers,
    )
    assert response.status_code == 403


def test_bulk_shutdown_empty_ids(client, admin_headers):
    response = client.post(
        "/api/v1/devices/bulk-shutdown",
        json={"device_ids": []},
        headers=admin_headers,
    )
    assert response.status_code == 422


def test_bulk_shutdown_missing_device(client, admin_headers):
    response = client.post(
        "/api/v1/devices/bulk-shutdown",
        json={"device_ids": [999999]},
        headers=admin_headers,
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_bulk_shutdown_skips_offline_host_no_host_and_busy_device(
    client, db_session, sample_host, sample_offline_host, admin_headers, monkeypatch,
):
    dev_offline_host = Device(
        serial="OFF-SHUT-1",
        host_id=sample_offline_host.id,
        status="ONLINE",
    )
    dev_no_host = Device(
        serial="NOHOST-SHUT-1",
        host_id=None,
        status="ONLINE",
    )
    dev_busy = Device(
        serial="BUSY-SHUT-1",
        host_id=sample_host.id,
        status="BUSY",
    )
    db_session.add_all([dev_offline_host, dev_no_host, dev_busy])
    db_session.commit()
    for dev in (dev_offline_host, dev_no_host, dev_busy):
        db_session.refresh(dev)

    called = False

    async def fake_rpc(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("must not RPC when all selected devices are skipped")

    monkeypatch.setattr(
        "backend.services.device_shutdown.call_agent_rpc",
        fake_rpc,
    )
    response = client.post(
        "/api/v1/devices/bulk-shutdown",
        json={"device_ids": [dev_offline_host.id, dev_no_host.id, dev_busy.id]},
        headers=admin_headers,
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["skipped"] == 3
    assert data["ok"] == 0
    assert data["failed"] == 0
    assert called is False
    by_serial = {r["serial"]: r for r in data["results"]}
    assert by_serial["OFF-SHUT-1"]["error"] == "host offline"
    assert by_serial["NOHOST-SHUT-1"]["error"] == "no host"
    assert by_serial["BUSY-SHUT-1"]["error"] == "device busy"


@pytest.mark.asyncio
async def test_bulk_shutdown_agent_offline_counts_failed(
    client, sample_device, admin_headers, monkeypatch,
):
    async def fake_rpc(*args, **kwargs):
        raise AgentNotConnectedError("down")

    monkeypatch.setattr(
        "backend.services.device_shutdown.call_agent_rpc",
        fake_rpc,
    )
    response = client.post(
        "/api/v1/devices/bulk-shutdown",
        json={"device_ids": [sample_device.id]},
        headers=admin_headers,
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["failed"] == 1
    assert data["ok"] == 0
    assert data["results"][0]["error"] == "agent not connected"
