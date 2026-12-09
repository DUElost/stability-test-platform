"""#4406 B18-U3 / #4410 — Agent ReturnDebtConsumer observability & 422 stalled counter-examples."""
from __future__ import annotations

import logging

import pytest

from backend.agent import device_return
from backend.agent.contracts.device_return import ONBOARDED
from backend.agent.device_return import ReturnDebtConsumer
from backend.agent.pipeline_engine import PipelineEngine
from backend.agent.registry.script_registry import ScriptEntry
from backend.agent.tests.test_return_init_u4_3729 import device_factory  # noqa: F401

DEVICES = [{"serial": "u4-test-device", "adb_connected": True}]


@pytest.fixture(autouse=True)
def _preserve_onboarded_order():
    """Restore exact ONBOARDED key order after FrozenReturnDevice monkeypatch teardown."""
    saved_items = [(k, dict(v) if isinstance(v, dict) else v) for k, v in ONBOARDED.items()]
    yield
    ONBOARDED.clear()
    for k, v in saved_items:
        ONBOARDED[k] = v


def _heartbeat(families: list[str], *, token: str = "u3-debt-token", device_id: int = 1) -> dict:
    return {
        "return_init_check_available": True,
        "return_debts": [
            {
                "device_id": device_id,
                "serial": "u4-test-device",
                "fencing_token": token,
                "families": families,
            }
        ],
    }


def _consumer_for(device) -> ReturnDebtConsumer:
    return ReturnDebtConsumer(
        api_url="http://u4-test.invalid",
        adb_path="test-only",
        script_registry=device.registry,
        local_db=device.local_db,
        get_scheduler=lambda: device.scheduler,
        is_active=lambda _did: False,
        engine_factory=PipelineEngine,
        clock=lambda: device.clock,
        launch=lambda fn: fn(),
    )


def test_unsupported_family_warns_once_per_token_and_dispatches_onboarded(device_factory, caplog):
    """#4406 §4.2 U3 #1: non-ONBOARDED families warn once per (device_id, token_digest, family)
    while ONBOARDED families in the same heartbeat continue to execute normally.
    """
    device = device_factory()
    consumer = _consumer_for(device)

    with caplog.at_level(logging.WARNING, logger=device_return.logger.name):
        consumer.receive(_heartbeat(["flash_integrity", "power-cycle"]), DEVICES)
        consumer.receive(_heartbeat(["flash_integrity", "power-cycle"]), DEVICES)
        consumer.receive(_heartbeat(["flash_integrity", "flash_integrity"]), DEVICES)

    unsupported_records = [
        r for r in caplog.records
        if r.levelno == logging.WARNING and "return_debt_family_not_supported" in r.message
    ]
    assert len(unsupported_records) == 1
    assert "device_id=1" in unsupported_records[0].message
    assert "serial=u4-test-device" in unsupported_records[0].message
    assert "family=flash_integrity" in unsupported_records[0].message
    assert device.modes == ["disarm"]
    assert consumer._debts[1].families == []

    # New fencing_token or different unsupported family logs once for the new tuple
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=device_return.logger.name):
        consumer.receive(_heartbeat(["flash_integrity", "monkey"], token="u3-debt-token-2"), DEVICES)
        consumer.receive(_heartbeat(["flash_integrity", "monkey"], token="u3-debt-token-2"), DEVICES)

    unsupported_records_2 = [
        r for r in caplog.records
        if r.levelno == logging.WARNING and "return_debt_family_not_supported" in r.message
    ]
    assert len(unsupported_records_2) == 2
    assert {r.message.split("family=")[-1] for r in unsupported_records_2} == {
        "flash_integrity",
        "monkey",
    }


def test_http_422_records_unverified_rejected_logs_error_and_retries_on_reconnect(device_factory, caplog):
    """#4406 §4.2 U3 #2: 422 sets attempt='unverified_rejected', logs ERROR stalled,
    does not auto-retry on periodic timer, and retries when reconnect epoch increments.
    """
    device = device_factory()
    device.report_statuses = [422, 200]
    consumer = _consumer_for(device)

    with caplog.at_level(logging.WARNING, logger=device_return.logger.name):
        consumer.receive(_heartbeat(["power-cycle"]), DEVICES)

    error_records = [
        r for r in caplog.records
        if r.levelno == logging.ERROR and "return_debt_discharge_unverified_stalled" in r.message
    ]
    assert len(error_records) == 1
    assert "device_id=1" in error_records[0].message
    assert "family=power-cycle" in error_records[0].message
    assert "status=422" in error_records[0].message
    assert "return_debt_report_http_error" not in caplog.text

    debt = consumer._debts[1]
    assert debt.attempts["power-cycle"][1] == "unverified_rejected"
    assert debt.attempts["power-cycle"][1] != "executed_unverified"
    assert len(device.reports) == 1

    # Periodic heartbeat after 30 minutes without reconnect or policy change does not retry
    device.advance(1800)
    consumer.receive(_heartbeat(["power-cycle"]), DEVICES)
    assert len(device.reports) == 1
    assert debt.attempts["power-cycle"][1] == "unverified_rejected"

    # Physical disconnect + reconnect increments epoch and allows re-evaluation
    consumer.receive(_heartbeat(["power-cycle"]), [])
    consumer.receive(_heartbeat(["power-cycle"]), DEVICES)
    assert len(device.reports) == 2
    assert debt.attempts["power-cycle"][1] == "confirmed"


@pytest.mark.parametrize("change_kind", ["min_version", "package_sha", "verified_classes"])
def test_http_422_retries_when_onboarded_policy_or_package_changes(
    device_factory, monkeypatch, change_kind
):
    """#4406 §3 U3 #2: changing ONBOARDED min_version, package_sha256, or verified_device_classes
    allows re-triggering discharge after unverified_rejected without reconnect or token rotation.
    """
    device = device_factory()
    device.report_statuses = [422, 200]
    consumer = _consumer_for(device)

    consumer.receive(_heartbeat(["power-cycle"]), DEVICES)
    assert len(device.reports) == 1
    assert consumer._debts[1].attempts["power-cycle"][1] == "unverified_rejected"

    # No change -> does not retry
    consumer.receive(_heartbeat(["power-cycle"]), DEVICES)
    assert len(device.reports) == 1

    if change_kind == "min_version":
        monkeypatch.setitem(ONBOARDED["power-cycle"], "disarm_min_version", "1.0.9")
        # Return entry for 1.0.9 when execute_registered resolves it
        monkeypatch.setattr(
            device_return,
            "execute_registered",
            lambda *_a, **_kw: {"result": "confirmed", "evidence": {"script_version": "1.0.9"}},
        )
    elif change_kind == "package_sha":
        new_entry = ScriptEntry(
            1,
            "powercycle_disarm",
            "1.0.8",
            "python",
            "powercycle_disarm.py",
            "",
            "f" * 64,
        )
        device.entry = new_entry
        monkeypatch.setattr(
            device_return,
            "execute_registered",
            lambda *_a, **_kw: {"result": "confirmed", "evidence": {"package_sha256": "f" * 64}},
        )
    elif change_kind == "verified_classes":
        new_classes = list(ONBOARDED["power-cycle"]["verified_device_classes"]) + [
            {"platform": "UNISOC", "model": "U3_NEW_MODEL", "permission_model": "root"}
        ]
        monkeypatch.setitem(ONBOARDED["power-cycle"], "verified_device_classes", new_classes)

    consumer.receive(_heartbeat(["power-cycle"]), DEVICES)
    assert len(device.reports) == 2
    assert consumer._debts[1].attempts["power-cycle"][1] == "confirmed"
