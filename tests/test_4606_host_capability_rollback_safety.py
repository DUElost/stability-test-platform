"""#4611 T2-5a（#4606 #4 + #5 附 P3）：主机能力回滚安全与 Ansible 清理回归（无 DB 单测）。

覆盖：
1. ``#4606-4 (a)``：历史 B17-U1 回填主机（``allowed_usb_ports=None`` + ``was_enabled=True``）
   执行 ``capture_rollback_snapshot`` -> ``prepare_capability_converge(action="rollback")``
   必须 fail-closed 返回明确错误（422 ``MISSING_POLICY``），严禁生成
   ``agent_usbnet_allowed_usb_ports=[]``；当 ``usbnet_enabled=False`` 时正常关闭不要求端口；
2. ``#4606-4 (b)``：``enabled(A) → PUT enabled(B) → converge → rollback`` 在覆写策略前
   捕获快照 ``A``，``converge`` 保留对应 ``current_digest`` 的快照 ``A``，回滚恢复 ``A``
   而非 ``B``（含连续未收敛 PUT、no-op PUT 及新一轮收敛后更新边界）；
3. ``#4606-4 (c)``：回滚成功回调 ``_persist_capability_run_outcome`` 将
   ``policy.current_digest`` 写为 ``snap.get("previous_digest")``，而非
   ``policy.rollback_snapshot_digest``；
4. ``#4606-5 附 P3``：``tools/ansible/playbooks/converge_host_capabilities.yml`` 移除未注册的
   ``agent_priv_wrapper_copy.changed``，且重启任务的 ``.changed`` 依赖全部已注册。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
from types import SimpleNamespace

os.environ.setdefault("DATABASE_URL", "sqlite:///./test-4606-host-cap-rollback-safety.db")

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest
import yaml

from backend.agent import stp_agent_priv
from backend.core.settings.network_supply import reset_network_supply_settings_cache
from backend.models.host import Host, HostCapabilityPolicy
from backend.services import host_capabilities as hc
from tools.dev.source_anchor import SourceGuard


@pytest.fixture()
def ed25519_signing_key(monkeypatch):
    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    monkeypatch.setenv("STP_USBNET_GRANT_SIGNING_KEY", priv_pem)
    reset_network_supply_settings_cache()
    yield priv_pem
    reset_network_supply_settings_cache()


def _make_host(host_id: str, *, agent_capabilities: list[str] | None = None) -> Host:
    return Host(
        id=host_id,
        hostname=host_id,
        name=host_id,
        ip="192.0.2.90",
        ip_address="192.0.2.90",
        ssh_port=22,
        ssh_user="android",
        ssh_auth_type="key",
        ssh_key_path="/tmp/fake.key",
        agent_capabilities=list(agent_capabilities or []),
    )


class _FakeCreds:
    def __init__(self) -> None:
        self.user = "android"
        self.password = None
        self.key_path = "/tmp/fake.key"
        self.known_hosts_path = ""


class _InMemoryPolicyDB:
    """Minimal in-memory SQLAlchemy Session stand-in for pure unit tests."""

    def __init__(self, host: Host, policies: dict[str, HostCapabilityPolicy] | None = None):
        self.host = host
        self.policies: dict[str, HostCapabilityPolicy] = dict(policies or {})
        self.commits = 0

    def get(self, _model, hid):
        return self.host if hid == self.host.id else None

    def query(self, model):
        policies = self.policies

        class _Query:
            def __init__(self, items):
                self._items = items

            def filter(self, *criteria):
                filtered = list(self._items)
                for expr in criteria:
                    left = getattr(expr, "left", None)
                    right = getattr(expr, "right", None)
                    col = getattr(left, "name", None)
                    val = getattr(right, "value", None)
                    if col is not None:
                        filtered = [item for item in filtered if getattr(item, col, None) == val]
                return _Query(filtered)

            def first(self):
                return self._items[0] if self._items else None

            def all(self):
                return list(self._items)

        if model is HostCapabilityPolicy:
            return _Query(list(policies.values()))
        return _Query([])

    def add(self, obj):
        if isinstance(obj, HostCapabilityPolicy):
            self.policies[obj.capability_id] = obj

    def commit(self):
        self.commits += 1

    def refresh(self, _obj):
        pass

    def close(self):
        pass


def _setup_prepare_env(monkeypatch, tmp_path: Path, db: _InMemoryPolicyDB) -> Path:
    repo_root = tmp_path / "repo"
    playbooks = repo_root / "tools" / "ansible" / "playbooks"
    playbooks.mkdir(parents=True, exist_ok=True)
    (playbooks / "converge_host_capabilities.yml").write_text("---\n", encoding="utf-8")
    monkeypatch.setattr(hc, "_repo_root", lambda: repo_root)
    monkeypatch.setattr(hc._core_database, "SessionLocal", lambda: db)
    monkeypatch.setattr(
        hc, "resolve_host_ssh_credentials", lambda *_a, **_k: (_FakeCreds(), False)
    )
    monkeypatch.setattr(shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    return repo_root / "tools" / "ansible"


def _render_usbnet_conf_from_extra_vars(ev: dict) -> str:
    """Mirror converge_host_capabilities.yml L253-264 /etc/stp-usbnet.conf rendering."""
    doc = {
        "usbnet_enabled": bool(ev["agent_usbnet_enabled"]),
        "host_id": ev["agent_host_id"],
        "control_plane_verify_pubkey": ev["agent_usbnet_verify_pubkey"],
        "allowed_usb_ports": ev["agent_usbnet_allowed_usb_ports"],
        "allowed_egresses": ev["agent_usbnet_allowed_egresses"],
        "usbnet_max_devices": int(ev["agent_usbnet_max_devices"]),
        "egress_profiles": ev["agent_usbnet_egress_profiles"],
    }
    return json.dumps(doc)


def test_rollback_legacy_b17_u1_backfill_empty_ports_fails_closed(
    tmp_path: Path, monkeypatch, ed25519_signing_key
):
    """#4606-4: 历史 B17-U1 回填主机（allowed_usb_ports=None, was_enabled=True）回滚必须 fail-closed。"""
    host = _make_host("h-legacy-b17u1", agent_capabilities=["usb_net"])
    legacy_policy = HostCapabilityPolicy(
        host_id=host.id,
        capability_id="usb_net",
        target_state="enabled",
        allowed_usb_ports=None,
        allowed_egresses=["direct"],
        usbnet_max_devices=8,
        egress_profiles=None,
        policy_version=1,
        updated_by="migration:b17u1a2b3c4d",
        convergence_stage="ready",
        target_digest=None,
        current_digest=None,
        missing_items=[],
    )
    db = _InMemoryPolicyDB(host, {"usb_net": legacy_policy})
    ansible_dir = _setup_prepare_env(monkeypatch, tmp_path, db)

    snap = hc.capture_rollback_snapshot(host, legacy_policy)
    assert snap["usbnet_enabled"] is True
    assert snap["allowed_usb_ports"] == []

    prep = hc.prepare_capability_converge(
        host.id,
        capabilities=["usb_net"],
        action="rollback",
        rollback_snapshot=snap,
    )
    assert prep["ok"] is False
    assert prep["code"] == "MISSING_POLICY"
    assert prep["http_status"] == 422
    assert prep["missing_items"] == ["allowed_usb_ports"]
    assert "allowed_usb_ports" in prep["message"]
    assert list(ansible_dir.glob(".stp-cap-*")) == []

    # None / invalid port / non-list ports / missing snapshot also fail closed
    for bad_ports, expected_code in (
        (None, "MISSING_POLICY"),
        ([], "MISSING_POLICY"),
        (["not-a-usb-port"], "INVALID_USB_PORT"),
        ("1-1.2", "INVALID_USB_PORT"),
    ):
        bad_snap = dict(snap, allowed_usb_ports=bad_ports)
        res = hc.prepare_capability_converge(
            host.id,
            capabilities=["usb_net"],
            action="rollback",
            rollback_snapshot=bad_snap,
        )
        assert res["ok"] is False
        assert res["code"] == expected_code
        assert res["http_status"] == 422

    res_none = hc.prepare_capability_converge(
        host.id,
        capabilities=["usb_net"],
        action="rollback",
        rollback_snapshot=None,
    )
    assert res_none["ok"] is False
    assert res_none["code"] == "NO_ROLLBACK_SNAPSHOT"
    assert res_none["http_status"] == 409
    assert list(ansible_dir.glob(".stp-cap-*")) == []


def test_rollback_disabled_snapshot_allows_empty_ports_and_passes_priv_parser(
    tmp_path: Path, monkeypatch
):
    """#4606-4: usbnet_enabled=False 时回滚正常关闭，不要求 allowed_usb_ports。"""
    host = _make_host("h-rb-disable", agent_capabilities=["usb_net"])
    db = _InMemoryPolicyDB(host)
    ansible_dir = _setup_prepare_env(monkeypatch, tmp_path, db)

    for raw_ports in ([], None):
        snap = {
            "capability_id": "usb_net",
            "usbnet_enabled": False,
            "allowed_usb_ports": raw_ports,
            "allowed_egresses": ["direct"],
            "usbnet_max_devices": 8,
            "previous_digest": None,
        }
        prep = hc.prepare_capability_converge(
            host.id,
            capabilities=["usb_net"],
            action="rollback",
            rollback_snapshot=snap,
        )
        assert prep["ok"] is True, prep
        try:
            ev_path = Path(next(a for a in prep["cmd"] if a.startswith("@"))[1:])
            ev = json.loads(ev_path.read_text(encoding="utf-8"))
            assert ev["agent_usbnet_enabled"] is False
            assert ev["agent_usbnet_allowed_usb_ports"] == []
            assert ev["agent_usbnet_env_value"] == "false"
            # Rendered /etc/stp-usbnet.conf must be recognized as cleanly disabled (not schema PrivError)
            with pytest.raises(stp_agent_priv.UsbnetDisabledError):
                stp_agent_priv.parse_usbnet_conf(_render_usbnet_conf_from_extra_vars(ev))
        finally:
            prep["cleanup"]()
    assert list(ansible_dir.glob(".stp-cap-*")) == []


def test_enabled_a_to_enabled_b_captures_a_before_overwrite_and_rolls_back_to_a(
    tmp_path: Path, monkeypatch, ed25519_signing_key
):
    """#4606-4: enabled(A) → PUT enabled(B) → converge → rollback 必须恢复 A 而非 B。"""
    host = _make_host("h-a-to-b", agent_capabilities=["usb_net"])
    verify_pubkey = hc.resolve_control_plane_verify_pubkey(required=True)
    profile_a = {
        "direct": {
            "bridge": "br-stpusb-dir",
            "subnet_cidr": "10.200.0.0/22",
            "upstream_dns": ["223.5.5.5"],
            "uplink_iface": None,
            "local_dns_forward": False,
            "vpn_gateway_ips": [],
        }
    }
    profile_b = {
        "direct": {
            "bridge": "br-stpusb-dir",
            "subnet_cidr": "10.201.0.0/22",
            "upstream_dns": ["114.114.114.114"],
            "uplink_iface": "eth0",
            "local_dns_forward": False,
            "vpn_gateway_ips": [],
        }
    }
    digest_a = hc.compute_capability_target_digest(
        "usb_net",
        target_state="enabled",
        allowed_usb_ports=["1-1.1"],
        allowed_egresses=["direct"],
        usbnet_max_devices=4,
        egress_profiles=profile_a,
        verify_pubkey=verify_pubkey,
    )
    initial_disabled_snap = {
        "capability_id": "usb_net",
        "usbnet_enabled": False,
        "allowed_usb_ports": [],
        "allowed_egresses": ["direct"],
        "usbnet_max_devices": 8,
        "previous_digest": None,
    }
    policy = HostCapabilityPolicy(
        host_id=host.id,
        capability_id="usb_net",
        target_state="enabled",
        allowed_usb_ports=["1-1.1"],
        allowed_egresses=["direct"],
        usbnet_max_devices=4,
        egress_profiles=profile_a,
        policy_version=1,
        updated_by="admin",
        updated_at=datetime.now(timezone.utc) - timedelta(minutes=5),
        convergence_stage="ready",
        target_digest=digest_a,
        current_digest=digest_a,
        target_version="usbnet/grant-v1",
        current_version="usbnet/grant-v1",
        missing_items=[],
        rollback_snapshot=dict(initial_disabled_snap),
        rollback_snapshot_digest="sha256:" + "0" * 64,
    )
    db = _InMemoryPolicyDB(host, {"usb_net": policy})
    monkeypatch.setattr(hc, "record_audit", lambda *_a, **_k: None)
    _setup_prepare_env(monkeypatch, tmp_path, db)

    # 1) No-op PUT with identical config A must NOT clobber the prior disabled rollback snapshot
    hc.upsert_host_capability_policy(
        db,
        host,
        "usb_net",
        target_state="enabled",
        allowed_usb_ports=["1-1.1"],
        allowed_egresses=["direct"],
        usbnet_max_devices=4,
        egress_profiles=profile_a,
        updated_by="admin",
    )
    assert policy.convergence_stage == "ready"
    assert policy.rollback_snapshot["usbnet_enabled"] is False
    assert policy.rollback_snapshot["previous_digest"] is None

    # 2) PUT enabled(B) on converged enabled(A) captures pre-change snapshot A before overwriting policy.*
    hc.upsert_host_capability_policy(
        db,
        host,
        "usb_net",
        target_state="enabled",
        allowed_usb_ports=["1-1.2", "1-1.3"],
        allowed_egresses=["direct"],
        usbnet_max_devices=12,
        egress_profiles=profile_b,
        updated_by="admin",
    )
    assert policy.allowed_usb_ports == ["1-1.2", "1-1.3"]
    assert policy.convergence_stage == "missing"
    assert policy.rollback_snapshot is not None
    assert policy.rollback_snapshot["usbnet_enabled"] is True
    assert policy.rollback_snapshot["allowed_usb_ports"] == ["1-1.1"]
    assert policy.rollback_snapshot["usbnet_max_devices"] == 4
    assert policy.rollback_snapshot["egress_profiles"]["direct"]["upstream_dns"] == ["223.5.5.5"]
    assert policy.rollback_snapshot["previous_digest"] == digest_a
    snap_digest_a = policy.rollback_snapshot_digest
    assert snap_digest_a and snap_digest_a != digest_a

    # 3) Second pre-converge PUT enabled(C) must NOT overwrite snapshot A with unconverged B
    hc.upsert_host_capability_policy(
        db,
        host,
        "usb_net",
        target_state="enabled",
        allowed_usb_ports=["2-1.4"],
        allowed_egresses=["direct"],
        usbnet_max_devices=16,
        egress_profiles=profile_b,
        updated_by="admin",
    )
    assert policy.rollback_snapshot["allowed_usb_ports"] == ["1-1.1"]
    assert policy.rollback_snapshot["previous_digest"] == digest_a
    assert policy.rollback_snapshot_digest == snap_digest_a

    # 4) converge (_mark_policies_in_progress) detects matching previous_digest == current_digest and keeps A
    hc._mark_policies_in_progress(
        db,
        host,
        capabilities=["usb_net"],
        action="converge",
        initiated_by="admin",
    )
    assert policy.rollback_snapshot["allowed_usb_ports"] == ["1-1.1"]
    assert policy.rollback_snapshot["usbnet_max_devices"] == 4
    assert policy.rollback_snapshot["previous_digest"] == digest_a
    assert policy.rollback_snapshot_digest == snap_digest_a

    # Simulate convergence completion to C
    digest_c = policy.target_digest
    assert digest_c != digest_a
    policy.current_digest = digest_c
    policy.convergence_stage = "ready"

    # 5) prepare_capability_converge(action="rollback") renders A (NOT B/C) and passes stp_agent_priv parser
    prep = hc.prepare_capability_converge(
        host.id,
        capabilities=["usb_net"],
        action="rollback",
        rollback_snapshot=policy.rollback_snapshot,
    )
    assert prep["ok"] is True, prep
    try:
        ev_path = Path(next(a for a in prep["cmd"] if a.startswith("@"))[1:])
        ev = json.loads(ev_path.read_text(encoding="utf-8"))
        assert ev["agent_usbnet_enabled"] is True
        assert ev["agent_usbnet_allowed_usb_ports"] == ["1-1.1"]
        assert ev["agent_usbnet_max_devices"] == 4
        assert ev["agent_usbnet_egress_profiles"]["direct"]["upstream_dns"] == ["223.5.5.5"]
        assert ev["agent_usbnet_egress_profiles"]["direct"]["subnet_cidr"] == "10.200.0.0/22"

        parsed = stp_agent_priv.parse_usbnet_conf(_render_usbnet_conf_from_extra_vars(ev))
        assert parsed["usbnet_enabled"] is True
        assert parsed["allowed_usb_ports"] == ["1-1.1"]
        assert parsed["usbnet_max_devices"] == 4
    finally:
        prep["cleanup"]()

    # 6) Once converged to C (current_digest == digest_c), a subsequent PUT enabled(D) captures C (not A)
    hc.upsert_host_capability_policy(
        db,
        host,
        "usb_net",
        target_state="enabled",
        allowed_usb_ports=["3-1.1"],
        allowed_egresses=["direct"],
        usbnet_max_devices=6,
        egress_profiles=profile_a,
        updated_by="admin",
    )
    assert policy.rollback_snapshot["allowed_usb_ports"] == ["2-1.4"]
    assert policy.rollback_snapshot["usbnet_max_devices"] == 16
    assert policy.rollback_snapshot["previous_digest"] == digest_c


def test_enabled_to_disabled_and_disabled_to_enabled_preserve_prechange_snapshot(
    monkeypatch, ed25519_signing_key
):
    """#4606-4: enabled(A)→disabled 与 disabled→enabled(B) 均在改前捕获并跨 converge 保留快照。"""
    host = _make_host("h-en-dis-cycle", agent_capabilities=["usb_net"])
    verify_pubkey = hc.resolve_control_plane_verify_pubkey(required=True)
    digest_a = hc.compute_capability_target_digest(
        "usb_net",
        target_state="enabled",
        allowed_usb_ports=["1-1.1"],
        allowed_egresses=["direct"],
        usbnet_max_devices=4,
        egress_profiles=None,
        verify_pubkey=verify_pubkey,
    )
    policy = HostCapabilityPolicy(
        host_id=host.id,
        capability_id="usb_net",
        target_state="enabled",
        allowed_usb_ports=["1-1.1"],
        allowed_egresses=["direct"],
        usbnet_max_devices=4,
        egress_profiles=None,
        policy_version=1,
        updated_by="admin",
        updated_at=datetime.now(timezone.utc),
        convergence_stage="ready",
        target_digest=digest_a,
        current_digest=digest_a,
        target_version="usbnet/grant-v1",
        current_version="usbnet/grant-v1",
        missing_items=[],
        rollback_snapshot=None,
        rollback_snapshot_digest=None,
    )
    db = _InMemoryPolicyDB(host, {"usb_net": policy})
    monkeypatch.setattr(hc, "record_audit", lambda *_a, **_k: None)

    # 1) enabled(A) -> PUT disabled captures A before overwrite, converge keeps A
    hc.upsert_host_capability_policy(
        db,
        host,
        "usb_net",
        target_state="disabled",
        updated_by="admin",
    )
    assert policy.rollback_snapshot["usbnet_enabled"] is True
    assert policy.rollback_snapshot["allowed_usb_ports"] == ["1-1.1"]
    assert policy.rollback_snapshot["previous_digest"] == digest_a

    hc._mark_policies_in_progress(
        db, host, capabilities=["usb_net"], action="converge", initiated_by="admin"
    )
    assert policy.rollback_snapshot["usbnet_enabled"] is True
    assert policy.rollback_snapshot["previous_digest"] == digest_a

    # 2) Converged disabled_by_policy -> PUT enabled(B) captures disabled snapshot before overwrite
    digest_dis = policy.target_digest
    assert digest_dis and digest_dis != digest_a
    policy.current_digest = digest_dis
    policy.convergence_stage = "disabled_by_policy"
    host.agent_capabilities = []

    hc.upsert_host_capability_policy(
        db,
        host,
        "usb_net",
        target_state="enabled",
        allowed_usb_ports=["1-1.2"],
        allowed_egresses=["direct"],
        usbnet_max_devices=8,
        updated_by="admin",
    )
    assert policy.rollback_snapshot["usbnet_enabled"] is False
    assert policy.rollback_snapshot["previous_digest"] == digest_dis
    # Pre-change snapshot retains pre-PUT ports (A), not post-PUT B
    assert policy.rollback_snapshot["allowed_usb_ports"] == ["1-1.1"]

    hc._mark_policies_in_progress(
        db, host, capabilities=["usb_net"], action="converge", initiated_by="admin"
    )
    assert policy.rollback_snapshot["usbnet_enabled"] is False
    assert policy.rollback_snapshot["previous_digest"] == digest_dis


def test_rollback_outcome_writes_previous_digest_not_snapshot_digest(
    monkeypatch, ed25519_signing_key
):
    """#4606-4: 回滚成功回调必须写入 snap['previous_digest']，绝非 rollback_snapshot_digest。"""
    host = _make_host("h-rb-digest", agent_capabilities=["usb_net", "flash"])
    verify_pubkey = hc.resolve_control_plane_verify_pubkey(required=True)
    digest_a = hc.compute_capability_target_digest(
        "usb_net",
        target_state="enabled",
        allowed_usb_ports=["1-1.1"],
        allowed_egresses=["direct"],
        usbnet_max_devices=4,
        egress_profiles=None,
        verify_pubkey=verify_pubkey,
    )
    digest_b = hc.compute_capability_target_digest(
        "usb_net",
        target_state="enabled",
        allowed_usb_ports=["1-1.2"],
        allowed_egresses=["direct"],
        usbnet_max_devices=8,
        egress_profiles=None,
        verify_pubkey=verify_pubkey,
    )
    snap_digest = "sha256:" + "e" * 64
    assert snap_digest != digest_a

    usb_policy = HostCapabilityPolicy(
        host_id=host.id,
        capability_id="usb_net",
        target_state="enabled",
        allowed_usb_ports=["1-1.2"],
        allowed_egresses=["direct"],
        usbnet_max_devices=8,
        egress_profiles=None,
        policy_version=2,
        convergence_stage="in_progress",
        target_digest=digest_b,
        current_digest=digest_b,
        rollback_snapshot={
            "capability_id": "usb_net",
            "usbnet_enabled": True,
            "allowed_usb_ports": ["1-1.1"],
            "allowed_egresses": ["direct"],
            "usbnet_max_devices": 4,
            "egress_profiles": {"direct": dict(hc._DEFAULT_DIRECT_EGRESS_PROFILE)},
            "previous_digest": digest_a,
            "previous_version": "usbnet/grant-v1",
        },
        rollback_snapshot_digest=snap_digest,
    )
    flash_prev_digest = "sha256:" + "a" * 64
    flash_snap_digest = "sha256:" + "b" * 64
    flash_policy = HostCapabilityPolicy(
        host_id=host.id,
        capability_id="flash",
        target_state="enabled",
        policy_version=2,
        convergence_stage="in_progress",
        current_digest="sha256:" + "c" * 64,
        rollback_snapshot={
            "capability_id": "flash",
            "previous_digest": flash_prev_digest,
            "previous_version": "flash-v1",
        },
        rollback_snapshot_digest=flash_snap_digest,
    )
    db = _InMemoryPolicyDB(host, {"usb_net": usb_policy, "flash": flash_policy})
    monkeypatch.setattr(hc._core_database, "SessionLocal", lambda: db)
    monkeypatch.setattr(hc, "record_audit", lambda *_a, **_k: None)

    hc._persist_capability_run_outcome(
        host.id,
        capabilities=["usb_net", "flash"],
        action="rollback",
        run=SimpleNamespace(status="SUCCESS", exit_code=0, run_id=None),
        initiated_by="admin",
    )

    assert usb_policy.current_digest == digest_a
    assert usb_policy.current_digest != usb_policy.rollback_snapshot_digest
    assert usb_policy.target_digest == digest_a
    assert usb_policy.allowed_usb_ports == ["1-1.1"]
    assert usb_policy.usbnet_max_devices == 4
    assert usb_policy.convergence_stage == "pending_verify"

    assert flash_policy.current_digest == flash_prev_digest
    assert flash_policy.current_digest != flash_policy.rollback_snapshot_digest
    assert flash_policy.convergence_stage == "pending_verify"

    # Disabled rollback with previous_digest=None writes None (never rollback_snapshot_digest)
    usb_policy.convergence_stage = "in_progress"
    usb_policy.rollback_snapshot = {
        "capability_id": "usb_net",
        "usbnet_enabled": False,
        "allowed_usb_ports": [],
        "allowed_egresses": ["direct"],
        "usbnet_max_devices": 8,
        "previous_digest": None,
        "previous_version": None,
    }
    usb_policy.rollback_snapshot_digest = "sha256:" + "d" * 64
    hc._persist_capability_run_outcome(
        host.id,
        capabilities=["usb_net"],
        action="rollback",
        run=SimpleNamespace(status="SUCCESS", exit_code=0, run_id=None),
        initiated_by="admin",
    )
    assert usb_policy.current_digest is None
    assert usb_policy.current_digest != usb_policy.rollback_snapshot_digest
    assert usb_policy.convergence_stage == "rolled_back"


def test_converge_playbook_removes_unregistered_agent_priv_wrapper_copy_var():
    """#4606-5 附 P3: converge_host_capabilities.yml 不得引用从未注册的 agent_priv_wrapper_copy。"""
    guard = SourceGuard.of_repo_path(
        "tools/ansible/playbooks/converge_host_capabilities.yml"
    ).anchored("Restart agent service only when capability configuration changed")
    guard.assert_absent(
        "agent_priv_wrapper_copy",
        why="#4606-5 附 P3: agent_priv_wrapper_copy 从未在 playbook 或 priv_wrapper.yml 中注册",
    )

    plays = yaml.safe_load(guard.text)
    tasks = plays[0]["tasks"]
    registered = {t["register"] for t in tasks if isinstance(t, dict) and t.get("register")}

    restart_tasks = [
        t
        for t in tasks
        if isinstance(t, dict)
        and "Restart agent service" in str(t.get("name", ""))
    ]
    assert len(restart_tasks) == 1
    when_expr = str(restart_tasks[0].get("when", ""))
    referenced = set(re.findall(r"([a-zA-Z_][a-zA-Z0-9_]*)\.changed", when_expr))
    assert referenced, "restart task should still guard on registered task .changed flags"
    assert referenced <= registered, f"unregistered .changed vars in restart when: {referenced - registered}"
