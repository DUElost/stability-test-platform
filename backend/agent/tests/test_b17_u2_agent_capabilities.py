"""Agent-side capability probe & heartbeat wiring tests (ADR-0071 §5.1 / B17-U2)."""

from __future__ import annotations

import subprocess
import threading
from types import SimpleNamespace

from backend.agent.contracts.capabilities import (
    AGENT_CAPABILITIES,
    FLASH,
    HOST_CAPABILITIES,
    UNISOC_DEDUP_FIRST_V1,
    USB_NET,
    capabilities_for_host,
)
from backend.agent.contracts.flash_prereqs import (
    ANDROID_USB_UDEV_RULE_LINE,
    ANDROID_USB_UDEV_RULE_LINE_LEGACY,
    FLASH_ALL_PACKAGES,
    MODEMMANAGER_IGNORE_RULE_LINE,
    MTK_TTYACM_UDEV_RULE_LINE,
    MTK_TTYACM_UDEV_RULE_LINE_LEGACY,
)
from backend.agent.flash_preflight import probe_flash_host_status
from backend.agent.heartbeat_bindings import RecoveryActionsSlot, build_heartbeat_thread
from backend.agent.settings import get_usb_net_settings, reset_agent_settings_caches
from backend.agent.usb_net_manager import collect_host_capability_heartbeat_fields


def _write_udev_files(rules_dir, *, mtk_line=MTK_TTYACM_UDEV_RULE_LINE, adb_line=ANDROID_USB_UDEV_RULE_LINE):
    (rules_dir / "98-ttyacm-mtk.rules").write_text(mtk_line, encoding="utf-8")
    (rules_dir / "99-ttyacms.rules").write_text(MODEMMANAGER_IGNORE_RULE_LINE, encoding="utf-8")
    (rules_dir / "90-android.rules").write_text(adb_line, encoding="utf-8")


def _dpkg_runner(installed_pkgs):
    def _run(argv, **_kwargs):
        lines = [f"{pkg}\tinstall ok installed" for pkg in installed_pkgs]
        return subprocess.CompletedProcess(argv, 0, "\n".join(lines) + "\n", "")
    return _run


def test_flash_probe_ready_with_t64_and_groups(tmp_path):
    rules = tmp_path / "rules.d"
    rules.mkdir()
    _write_udev_files(rules)
    # Substitute Debian 13 t64 variant for libglib2.0-0
    pkgs = [
        ("libglib2.0-0t64" if p == "libglib2.0-0" else p)
        for p in FLASH_ALL_PACKAGES
    ]
    res = probe_flash_host_status(
        rules_dir=str(rules),
        runner=_dpkg_runner(pkgs),
        group_checker=lambda g: g in ("dialout", "plugdev"),
    )
    assert res["ready"] is True
    assert res["capability"] is True
    assert res["missing_items"] == []
    assert capabilities_for_host(usb_net_enabled=False, flash_ready=True) == (
        *AGENT_CAPABILITIES,
        FLASH,
    )


def test_flash_probe_fails_closed_when_group_or_pkg_or_udev_missing(tmp_path):
    rules = tmp_path / "rules.d"
    rules.mkdir()
    _write_udev_files(rules)

    # 1) 0660 rule but process lacks dialout & plugdev
    res_grp = probe_flash_host_status(
        rules_dir=str(rules),
        runner=_dpkg_runner(FLASH_ALL_PACKAGES),
        group_checker=lambda _g: False,
    )
    assert res_grp["ready"] is False
    assert "group:dialout" in res_grp["missing_items"]
    assert "group:plugdev" in res_grp["missing_items"]

    # 2) Missing package uhubctl
    pkgs_missing = [p for p in FLASH_ALL_PACKAGES if p != "uhubctl"]
    res_pkg = probe_flash_host_status(
        rules_dir=str(rules),
        runner=_dpkg_runner(pkgs_missing),
        group_checker=lambda _g: True,
    )
    assert res_pkg["ready"] is False
    assert "pkg:uhubctl" in res_pkg["missing_items"]

    # 3) Missing udev rule file
    (rules / "99-ttyacms.rules").unlink()
    res_udev = probe_flash_host_status(
        rules_dir=str(rules),
        runner=_dpkg_runner(FLASH_ALL_PACKAGES),
        group_checker=lambda _g: True,
    )
    assert res_udev["ready"] is False
    assert "udev:99-ttyacms.rules" in res_udev["missing_items"]

    # 4) dpkg-query unavailable -> fail-closed
    def _no_dpkg(*_a, **_k):
        raise FileNotFoundError("dpkg-query")

    res_no_dpkg = probe_flash_host_status(
        rules_dir=str(rules),
        runner=_no_dpkg,
        group_checker=lambda _g: True,
    )
    assert res_no_dpkg["ready"] is False
    assert any("dpkg_unavailable" in item for item in res_no_dpkg["missing_items"])


def test_flash_probe_legacy_0666_udev_emits_warning_without_blocking(tmp_path):
    rules = tmp_path / "rules.d"
    rules.mkdir()
    _write_udev_files(
        rules,
        mtk_line=MTK_TTYACM_UDEV_RULE_LINE_LEGACY,
        adb_line=ANDROID_USB_UDEV_RULE_LINE_LEGACY,
    )
    res = probe_flash_host_status(
        rules_dir=str(rules),
        runner=_dpkg_runner(FLASH_ALL_PACKAGES),
        group_checker=lambda _g: False,
    )
    assert res["ready"] is True
    assert "udev_legacy_0666:98-ttyacm-mtk.rules" in res["warnings"]
    assert "udev_legacy_0666:90-android.rules" in res["warnings"]


def test_usbnet_settings_handles_empty_or_invalid_toggle(monkeypatch):
    monkeypatch.setenv("STP_USB_NET_ENABLED", "")
    reset_agent_settings_caches()
    assert get_usb_net_settings().stp_usb_net_enabled is False

    monkeypatch.setenv("STP_USB_NET_ENABLED", "not-a-bool")
    reset_agent_settings_caches()
    assert get_usb_net_settings().stp_usb_net_enabled is False


def test_collect_host_capability_heartbeat_fields_merges_usbnet_and_flash(monkeypatch):
    monkeypatch.delenv("STP_USB_NET_ENABLED", raising=False)
    reset_agent_settings_caches()
    fields = collect_host_capability_heartbeat_fields(
        flash_probe=lambda: {"ready": True, "capability": True},
    )
    assert FLASH in fields["capabilities"]
    assert USB_NET not in fields["capabilities"]

    # Probe exception fails closed without breaking heartbeat
    fields_err = collect_host_capability_heartbeat_fields(
        flash_probe=lambda: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    assert FLASH not in fields_err["capabilities"]


def test_build_heartbeat_thread_wires_combined_capability_probe(monkeypatch):
    local_db = SimpleNamespace(
        set_state=lambda *_a, **_k: None,
        get_active_jobs=lambda: [],
        count_pending_terminals=lambda: 0,
        count_pending_log_signals=lambda: 0,
        count_log_signal_dead_letters=lambda: 0,
        count_terminal_dead_letters=lambda: 0,
    )
    hb = build_heartbeat_thread(
        api_url="http://127.0.0.1:8000",
        host_id="h-1",
        adb_path="adb",
        mount_points=[],
        host_info={},
        poll_interval=10.0,
        sio_client=SimpleNamespace(),
        script_registry=SimpleNamespace(version="1", initialize=lambda: None),
        local_db=local_db,
        mq_producer=SimpleNamespace(set_log_rate_limit=lambda *_a: None),
        agent_instance_id="inst-1",
        boot_id="boot-1",
        agent_version="1.0.0",
        agent_code_revision="abc1234",
        active_jobs_lock=threading.Lock(),
        active_job_ids=set(),
        active_device_ids=set(),
        recovery_actions_slot=RecoveryActionsSlot(),
    )
    monkeypatch.setattr(
        "backend.agent.usb_net_manager.probe_flash_host_status",
        lambda: {"ready": True, "capability": True},
    )
    monkeypatch.delenv("STP_USB_NET_ENABLED", raising=False)
    reset_agent_settings_caches()
    payload = hb._get_usbnet_heartbeat_fields()
    assert FLASH in payload["capabilities"]
    assert USB_NET not in payload["capabilities"]


def test_host_capabilities_only_lists_declarative_policy_capabilities():
    """HOST_CAPABILITIES 仅包含 B17 控制面宿主能力策略框架注册项，不得混入 unisoc_dedup_first_v1。"""
    assert HOST_CAPABILITIES == (USB_NET, FLASH)
    assert UNISOC_DEDUP_FIRST_V1 not in HOST_CAPABILITIES
    assert UNISOC_DEDUP_FIRST_V1 in capabilities_for_host(unisoc_dedup_first_ready=True)

