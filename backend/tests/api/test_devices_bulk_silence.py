"""POST /api/v1/devices/bulk-silence"""

from __future__ import annotations

import pytest

from backend.models.audit import AuditLog
from backend.models.host import Device
from backend.models.script import Script
from backend.realtime.socketio_server import AgentNotConnectedError


def _ensure_device_silence_script(
    db_session,
    *,
    version: str = "1.0.0",
    package_sha256: str | None = "b" * 64,
    is_active: bool = True,
    default_params: dict | None = None,
) -> Script:
    existing = (
        db_session.query(Script)
        .filter(Script.name == "device_silence", Script.version == version)
        .first()
    )
    if existing is not None:
        existing.package_sha256 = package_sha256
        existing.is_active = is_active
        existing.default_params = (
            default_params if default_params is not None else {}
        )
        db_session.commit()
        db_session.refresh(existing)
        return existing

    script = Script(
        name="device_silence",
        display_name="device_silence",
        category="device",
        script_type="python",
        version=version,
        nfs_path=f"device_silence/v{version}/device_silence.py",
        content_sha256="c" * 64,
        package_sha256=package_sha256,
        default_params=default_params if default_params is not None else {},
        is_active=is_active,
    )
    db_session.add(script)
    db_session.commit()
    db_session.refresh(script)
    return script


def _deactivate_all_device_silence(db_session) -> None:
    db_session.query(Script).filter(Script.name == "device_silence").update(
        {"is_active": False}
    )
    db_session.commit()


@pytest.mark.asyncio
async def test_bulk_silence_success_uses_latest_packaged_script_and_audits(
    client, db_session, sample_device, sample_host, admin_headers, monkeypatch,
):
    _deactivate_all_device_silence(db_session)
    _ensure_device_silence_script(db_session, version="1.0.0", package_sha256="2" * 64)

    async def fake_rpc(host_id, event, data, *, timeout=10.0):
        assert host_id == sample_host.id
        assert event == "control"
        assert data["command"] == "set_device_silence"
        payload = data["payload"]
        assert payload["serials"] == [sample_device.serial]
        assert payload["script"]["name"] == "device_silence"
        assert payload["script"]["version"] == "1.0.0"
        assert payload["script"]["package_sha256"] == "2" * 64
        assert payload["params"]["enabled"] is True
        assert timeout >= 60.0
        return {
            "ok": True,
            "script_version": "1.0.0",
            "results": [{"serial": sample_device.serial, "ok": True}],
        }

    monkeypatch.setattr(
        "backend.services.device_silence.call_agent_rpc",
        fake_rpc,
    )
    response = client.post(
        "/api/v1/devices/bulk-silence",
        json={"device_ids": [sample_device.id], "enabled": True},
        headers=admin_headers,
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["enabled"] is True
    assert data["script_version"] == "1.0.0"
    assert data["ok"] == 1
    assert data["failed"] == 0
    assert data["skipped"] == 0

    audit = (
        db_session.query(AuditLog)
        .filter(AuditLog.action == "bulk_silence")
        .order_by(AuditLog.id.desc())
        .first()
    )
    assert audit is not None
    assert audit.details["enabled"] is True
    assert audit.details["script_version"] == "1.0.0"


def test_bulk_silence_forbidden_for_non_admin(
    client, sample_device, auth_headers,
):
    response = client.post(
        "/api/v1/devices/bulk-silence",
        json={"device_ids": [sample_device.id], "enabled": False},
        headers=auth_headers,
    )
    assert response.status_code == 403


def test_bulk_silence_empty_ids(client, admin_headers):
    response = client.post(
        "/api/v1/devices/bulk-silence",
        json={"device_ids": [], "enabled": True},
        headers=admin_headers,
    )
    assert response.status_code == 422


def test_bulk_silence_missing_device(client, admin_headers):
    response = client.post(
        "/api/v1/devices/bulk-silence",
        json={"device_ids": [999999], "enabled": True},
        headers=admin_headers,
    )
    assert response.status_code == 404


def test_bulk_silence_returns_409_when_no_active_script(
    client, db_session, sample_device, admin_headers,
):
    _deactivate_all_device_silence(db_session)
    response = client.post(
        "/api/v1/devices/bulk-silence",
        json={"device_ids": [sample_device.id], "enabled": True},
        headers=admin_headers,
    )
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "DEVICE_SILENCE_SCRIPT_NOT_FOUND"


def test_bulk_silence_returns_409_when_script_unpackaged(
    client, db_session, sample_device, admin_headers,
):
    _deactivate_all_device_silence(db_session)
    _ensure_device_silence_script(db_session, version="1.0.0", package_sha256=None)
    response = client.post(
        "/api/v1/devices/bulk-silence",
        json={"device_ids": [sample_device.id], "enabled": True},
        headers=admin_headers,
    )
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "DEVICE_SILENCE_SCRIPT_UNPACKAGED"


@pytest.mark.asyncio
async def test_bulk_silence_skips_offline_host_but_allows_busy(
    client, db_session, sample_host, sample_offline_host, admin_headers, monkeypatch,
):
    _deactivate_all_device_silence(db_session)
    _ensure_device_silence_script(db_session, version="1.0.0", package_sha256="3" * 64)

    offline = Device(
        serial="OFF-SILENCE-1",
        host_id=sample_offline_host.id,
        status="ONLINE",
    )
    busy = Device(
        serial="BUSY-SILENCE-1",
        host_id=sample_host.id,
        status="BUSY",
    )
    db_session.add_all([offline, busy])
    db_session.commit()
    db_session.refresh(offline)
    db_session.refresh(busy)

    seen_serials: list[str] = []

    async def fake_rpc(host_id, event, data, *, timeout=10.0):
        assert host_id == sample_host.id
        seen_serials.extend(data["payload"]["serials"])
        return {
            "ok": True,
            "results": [
                {"serial": serial, "ok": True}
                for serial in data["payload"]["serials"]
            ],
        }

    monkeypatch.setattr(
        "backend.services.device_silence.call_agent_rpc",
        fake_rpc,
    )
    response = client.post(
        "/api/v1/devices/bulk-silence",
        json={"device_ids": [offline.id, busy.id], "enabled": True},
        headers=admin_headers,
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["skipped"] == 1
    assert data["ok"] == 1
    assert seen_serials == [busy.serial]
    by_serial = {row["serial"]: row for row in data["results"]}
    assert by_serial[offline.serial]["status"] == "skipped"
    assert by_serial[busy.serial]["status"] == "ok"


@pytest.mark.asyncio
async def test_bulk_silence_agent_offline_counts_failed(
    client, db_session, sample_device, admin_headers, monkeypatch,
):
    _deactivate_all_device_silence(db_session)
    _ensure_device_silence_script(db_session, version="1.0.0", package_sha256="4" * 64)

    async def fake_rpc(*args, **kwargs):
        raise AgentNotConnectedError("down")

    monkeypatch.setattr(
        "backend.services.device_silence.call_agent_rpc",
        fake_rpc,
    )
    response = client.post(
        "/api/v1/devices/bulk-silence",
        json={"device_ids": [sample_device.id], "enabled": False},
        headers=admin_headers,
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["enabled"] is False
    assert data["failed"] == 1
    assert data["ok"] == 0
    assert data["results"][0]["error"] == "agent not connected"
