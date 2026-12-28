"""#4611 T1-5b：纯后端热更新预检真源对齐与主机能力安全止血回归（无 DB 单测）。

覆盖：
1. ``#4606-1``：非 root ``usbnet_host_probe`` 在 ``STP_USBNET_DISABLED`` 分支遇
   ``/run/stp-agent-priv`` 存在即 fail-closed（即使其中仍有残留 ``usbnet-bindings.json``），
   对照 root 仍能检出 ``residual_detected``；
2. ``#4606-2``：``prepare_capability_converge`` 在 ``_build_extra_vars_file`` 抛异常时
   清理含明文 SSH 密码的 ``.stp-cap-inv-*.json`` 临时文件；
3. ``#4606-2``：``start_capability_runconsole`` 在 DB 标记阶段抛异常时清理密码临时文件；
   ``RunConsole.start`` 失败时回退 ``convergence_stage``/``last_error`` 且不滞留
   ``in_progress``（既有行恢复原态，新插入行删除）。

DB 级预检真源回归（心跳超时判 ``offline``、``source="job"`` 未释放会话阻断）见
``backend/tests/api/test_hosts.py::TestHostHotUpdatePrecheckBatch``。
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
from types import SimpleNamespace

os.environ.setdefault("DATABASE_URL", "sqlite:///./test-t1-5b-precheck-capability.db")

import pytest

from backend.models.host import Host
from backend.services import host_capabilities as hc
from backend.services import usbnet_host_probe as probe
from backend.services.run_console import RunConsoleError


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def _run_disabled_host_probe(
    tmp_path: Path,
    monkeypatch,
    *,
    case_name: str,
    euid: int,
    residual_bindings: bool,
) -> dict:
    case_dir = tmp_path / case_name
    case_dir.mkdir(parents=True, exist_ok=True)
    priv_dir = case_dir / "run_stp_agent_priv"
    priv_dir.mkdir()
    if residual_bindings:
        (priv_dir / "usbnet-bindings.json").write_text(
            json.dumps({"schema": 1, "active_bindings": {"1:1": {"state": "attached"}}}),
            encoding="utf-8",
        )
    conf = case_dir / "etc_stp_usbnet.conf"
    conf.write_text('{"usbnet_enabled": false}\n', encoding="utf-8")

    priv_bin = case_dir / "stp-agent-priv"
    _write_executable(
        priv_bin,
        "#!/bin/sh\n"
        "if [ \"$1\" = 'capabilities' ]; then printf 'apply-code\\nusbnet-status\\n'; exit 0; fi\n"
        "echo 'STP_USBNET_DISABLED: disabled' >&2\n"
        "exit 2\n",
    )
    fake_bin = case_dir / "bin"
    fake_bin.mkdir()
    _write_executable(fake_bin / "sudo", '#!/bin/sh\nshift\nexec "$@"\n')
    fake_ip = fake_bin / "ip"
    _write_executable(fake_ip, "#!/bin/sh\necho '1: lo: <LOOPBACK,UP>'\nexit 0\n")
    fake_iptables = fake_bin / "iptables"
    _write_executable(fake_iptables, "#!/bin/sh\necho '-P INPUT ACCEPT'\nexit 0\n")
    sysfs = case_dir / "sys_class_net"
    sysfs.mkdir()
    proc = case_dir / "proc"
    proc.mkdir()

    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}")
    monkeypatch.setattr(probe.os, "geteuid", lambda: euid)
    return probe.inspect_usbnet_host_state(
        install_dir=str(case_dir / "agent"),
        run_agent_ledger=str(case_dir / "agent" / "usbnet-sessions.json"),
        priv_run_dir=str(priv_dir),
        usbnet_conf=str(conf),
        net_sysfs_base=str(sysfs),
        proc_root=str(proc),
        ip_bin=str(fake_ip),
        priv_bin=str(priv_bin),
        iptables_bin=str(fake_iptables),
    )


def test_nonroot_disabled_host_with_residual_priv_ledger_fails_closed(tmp_path, monkeypatch):
    """#4606-1: 非 root 无法读取 /run/stp-agent-priv，disabled 分支必须 fail-closed。"""
    root_res = _run_disabled_host_probe(
        tmp_path,
        monkeypatch,
        case_name="root_disabled_residual",
        euid=0,
        residual_bindings=True,
    )
    assert root_res["status"] == "residual_detected", root_res
    assert "priv_ledger_active_bindings:1" in root_res["residuals"]

    nonroot_res = _run_disabled_host_probe(
        tmp_path,
        monkeypatch,
        case_name="nonroot_disabled_residual",
        euid=1000,
        residual_bindings=True,
    )
    assert nonroot_res["status"] == "probe_failed", nonroot_res
    assert nonroot_res["reason"] == "priv_run_dir_unreadable_nonroot"
    assert nonroot_res["residuals"] == []


def _cap_host(host_id: str) -> Host:
    return Host(
        id=host_id,
        hostname=host_id,
        name=host_id,
        ip="192.0.2.60",
        ip_address="192.0.2.60",
        ssh_port=22,
        ssh_user="android",
        ssh_auth_type="key",
        ssh_key_path="/tmp/fake.key",
        agent_capabilities=[],
    )


class _FakeCreds:
    def __init__(self, user: str = "root", password: str = "s3cret-pw"):
        self.user = user
        self.password = password
        self.key_path = None
        self.known_hosts_path = ""


class _PrepareDB:
    def __init__(self, host: Host):
        self._host = host

    def get(self, _model, hid):
        return self._host if hid == self._host.id else None

    def query(self, *_args, **_kwargs):
        return SimpleNamespace(
            filter=lambda *_a, **_k: SimpleNamespace(all=lambda: [])
        )

    def close(self):
        pass


def test_prepare_capability_converge_cleans_password_inventory_when_extra_vars_build_fails(
    tmp_path, monkeypatch
):
    """#4606-2: _build_extra_vars_file 异常不得残留含明文密码的 inventory 临时文件。"""
    repo_root = tmp_path / "repo"
    playbooks = repo_root / "tools" / "ansible" / "playbooks"
    playbooks.mkdir(parents=True)
    (playbooks / "converge_host_capabilities.yml").write_text("---\n", encoding="utf-8")
    monkeypatch.setattr(hc, "_repo_root", lambda: repo_root)

    host = _cap_host("h-t1-5b-prepare")
    monkeypatch.setattr(hc._core_database, "SessionLocal", lambda: _PrepareDB(host))
    monkeypatch.setattr(
        hc, "resolve_host_ssh_credentials", lambda *_a, **_k: (_FakeCreds(), False)
    )
    monkeypatch.setattr(shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    ansible_dir = repo_root / "tools" / "ansible"
    observed_inv: list[Path] = []

    def failing_extra_vars(**_kwargs):
        observed_inv.extend(ansible_dir.glob(".stp-cap-inv-*.json"))
        assert observed_inv, "inventory temp file must exist before extra vars build"
        assert any(
            "s3cret-pw" in p.read_text(encoding="utf-8") for p in observed_inv
        ), "inventory temp file must carry the plaintext SSH password"
        raise RuntimeError("disk_full_after_inventory")

    monkeypatch.setattr(hc, "_build_extra_vars_file", failing_extra_vars)
    with pytest.raises(RuntimeError, match="disk_full_after_inventory"):
        hc.prepare_capability_converge(host.id, capabilities=["flash"])

    assert list(ansible_dir.glob(".stp-cap-*")) == []


class _FakePolicyStore:
    def __init__(self, host: Host):
        self.host = host
        self.policies: dict[str, object] = {}
        self.commits = 0


class _FakeCapSession:
    def __init__(self, store: _FakePolicyStore):
        self._store = store

    def get(self, _model, hid):
        return self._store.host if hid == self._store.host.id else None

    def query(self, *_args):
        store = self._store
        return SimpleNamespace(
            filter=lambda *_a, **_k: SimpleNamespace(
                all=lambda: list(store.policies.values())
            )
        )

    def add(self, obj):
        self._store.policies[obj.capability_id] = obj

    def delete(self, obj):
        for key, val in list(self._store.policies.items()):
            if val is obj:
                del self._store.policies[key]

    def commit(self):
        self._store.commits += 1

    def rollback(self):
        pass

    def close(self):
        pass


def _fake_prepare(tmp_path: Path, cleaned: list[bool], marker_name: str):
    def prepare(host_id, **_kwargs):
        marker = tmp_path / marker_name
        marker.write_text('{"ansible_password": "s3cret-pw"}', encoding="utf-8")

        def cleanup() -> None:
            cleaned.append(True)
            try:
                marker.unlink()
            except FileNotFoundError:
                pass

        return {
            "ok": True,
            "host_id": host_id,
            "ip": "192.0.2.60",
            "cmd": ["true"],
            "env": {},
            "cwd": str(tmp_path),
            "cleanup": cleanup,
            "cmd_line": "true",
        }

    return prepare


def test_start_capability_runconsole_cleans_temp_file_when_mark_policies_raises(
    tmp_path, monkeypatch
):
    """#4606-2: DB 提交异常时清理含明文密码临时文件（cleanup 此前未被调用）。"""
    host = _cap_host("h-t1-5b-dbboom")
    store = _FakePolicyStore(host)
    monkeypatch.setattr(hc._core_database, "SessionLocal", lambda: _FakeCapSession(store))

    def boom(*_args, **_kwargs):
        raise RuntimeError("db_commit_boom")

    monkeypatch.setattr(hc, "_mark_policies_in_progress", boom)

    cleaned: list[bool] = []
    marker_name = ".stp-cap-inv-dbboom.json"
    with pytest.raises(RuntimeError, match="db_commit_boom"):
        hc.start_capability_runconsole(
            host.id,
            capabilities=["flash"],
            prepare_fn=_fake_prepare(tmp_path, cleaned, marker_name),
        )

    assert cleaned == [True]
    assert not (tmp_path / marker_name).exists()


def test_start_capability_runconsole_restores_stage_when_start_fails(tmp_path, monkeypatch):
    """#4606-2: RunConsole.start 失败回退 convergence_stage，不滞留 in_progress。"""
    old_updated_at = datetime(2026, 12, 1, tzinfo=timezone.utc)
    host = _cap_host("h-t1-5b-rb")
    store = _FakePolicyStore(host)
    policy = SimpleNamespace(
        capability_id="flash",
        target_state="enabled",
        policy_version=2,
        updated_by="alice",
        updated_at=old_updated_at,
        target_digest="digest-target",
        target_version="flash-target-v2",
        rollback_snapshot=None,
        rollback_snapshot_digest=None,
        current_digest="digest-current",
        current_version="flash-v1",
        convergence_stage="pending_verify",
        last_error="previous_error",
    )
    store.policies["flash"] = policy
    state = {"store": store}
    monkeypatch.setattr(
        hc._core_database, "SessionLocal", lambda: _FakeCapSession(state["store"])
    )

    class _FailingConsole:
        def start(self, **_kwargs):
            raise RunConsoleError("spawn failed")

    monkeypatch.setattr(hc.RunConsole, "instance", classmethod(lambda cls: _FailingConsole()))

    cleaned: list[bool] = []
    marker_name = ".stp-cap-inv-rb.json"
    result = hc.start_capability_runconsole(
        host.id,
        capabilities=["flash"],
        prepare_fn=_fake_prepare(tmp_path, cleaned, marker_name),
    )
    assert result == {"ok": False, "code": "RUN_CONSOLE_ERROR", "message": "spawn failed"}
    assert cleaned == [True]
    assert not (tmp_path / marker_name).exists()
    restored = store.policies["flash"]
    assert restored.convergence_stage == "pending_verify"
    assert restored.last_error == "previous_error"
    assert restored.rollback_snapshot is None
    assert restored.updated_at == old_updated_at

    # 新插入的策略行在启动失败后应被删除，而不是留在 in_progress
    host_new = _cap_host("h-t1-5b-rb-new")
    store_new = _FakePolicyStore(host_new)
    state["store"] = store_new
    cleaned_new: list[bool] = []
    result_new = hc.start_capability_runconsole(
        host_new.id,
        capabilities=["flash"],
        prepare_fn=_fake_prepare(tmp_path, cleaned_new, ".stp-cap-inv-rb-new.json"),
    )
    assert result_new["code"] == "RUN_CONSOLE_ERROR"
    assert cleaned_new == [True]
    assert store_new.policies == {}
