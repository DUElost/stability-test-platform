"""Service-level & Ansible contract tests for B17-U2 (#4392 / ADR-0071)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from backend.core.settings.network_supply import reset_network_supply_settings_cache
from backend.models.host import Host
from backend.services.agent_env_sync import (
    PROTECTED_ENV_KEYS,
    hot_update_env_overrides,
    merge_env_overrides,
)
from backend.services.host_capabilities import (
    CAPABILITY_REGISTRY,
    CapabilityServiceError,
    _build_ansible_inventory_file,
    capture_rollback_snapshot,
    compute_capability_target_digest,
    prepare_capability_converge,
    resolve_control_plane_verify_pubkey,
    validate_wrapper_rollback_safety,
    verify_usbnet_host_idle_readonly,
)
from backend.services.host_updater import required_priv_wrapper_capabilities
from backend.services.usbnet_host_probe import get_remote_usbnet_probe_source

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_stp_usb_net_enabled_is_protected_and_preserved_across_env_sync(monkeypatch):
    assert "STP_USB_NET_ENABLED" in PROTECTED_ENV_KEYS
    monkeypatch.setenv("STP_USB_NET_ENABLED", "true")
    overrides = hot_update_env_overrides("/opt/stability-test-agent")
    assert "STP_USB_NET_ENABLED" not in overrides

    new_lines, updated, _removed = merge_env_overrides(
        ["HOST_ID=h1", "STP_USB_NET_ENABLED=true", "LOG_DIR=/old"],
        {"STP_USB_NET_ENABLED": "false", "LOG_DIR": "/opt/stability-test-agent/logs"},
    )
    assert "STP_USB_NET_ENABLED=true" in new_lines
    assert "STP_USB_NET_ENABLED" not in updated


def test_capability_registry_registers_usb_net_and_flash():
    assert set(CAPABILITY_REGISTRY) == {"usb_net", "flash"}
    assert "STP_USB_NET_ENABLED" in CAPABILITY_REGISTRY["usb_net"].protected_env_keys
    assert "dnsmasq-base" in CAPABILITY_REGISTRY["usb_net"].shared_packages
    assert "iptables" in CAPABILITY_REGISTRY["usb_net"].shared_packages
    assert "uhubctl" in CAPABILITY_REGISTRY["flash"].shared_packages


def test_resolve_control_plane_verify_pubkey_reads_from_server_signing_key(monkeypatch):
    monkeypatch.delenv("STP_USBNET_GRANT_SIGNING_KEY", raising=False)
    reset_network_supply_settings_cache()
    assert resolve_control_plane_verify_pubkey(required=False) is None
    with pytest.raises(CapabilityServiceError) as exc_info:
        resolve_control_plane_verify_pubkey(required=True)
    assert exc_info.value.code == "USBNET_GRANT_KEY_NOT_CONFIGURED"

    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    monkeypatch.setenv("STP_USBNET_GRANT_SIGNING_KEY", priv_pem)
    reset_network_supply_settings_cache()
    pub_pem = resolve_control_plane_verify_pubkey(required=True)
    assert pub_pem is not None
    assert "BEGIN PUBLIC KEY" in pub_pem
    assert "PRIVATE KEY" not in pub_pem


class _FakeChannel:
    def __init__(self, rc: int):
        self._rc = rc

    def recv_exit_status(self) -> int:
        return self._rc


class _FakeStream:
    def __init__(self, text: str, rc: int = 0):
        self._text = text
        self.channel = _FakeChannel(rc)

    def read(self) -> bytes:
        return self._text.encode("utf-8")


class _FakeSSHClient:
    def __init__(self, *, stdout_text: str = "", rc: int = 0, raise_exc: Exception | None = None):
        self._stdout_text = stdout_text
        self._rc = rc
        self._raise_exc = raise_exc
        self.closed = False

    def exec_command(self, _cmd: str, timeout: int = 10):
        if self._raise_exc is not None:
            raise self._raise_exc
        return None, _FakeStream(self._stdout_text, self._rc), _FakeStream("", self._rc)

    def close(self):
        self.closed = True


def test_verify_usbnet_host_idle_readonly_three_branches():
    host = Host(
        id="h-probe",
        hostname="h-probe",
        ip="192.0.2.99",
        ssh_port=22,
        ssh_user="android",
        ssh_auth_type="key",
        ssh_key_path="/tmp/fake.key",
    )

    # Branch 1: verified clean idle
    res_idle = verify_usbnet_host_idle_readonly(
        host,
        ssh_client_factory=lambda **_kw: _FakeSSHClient(
            stdout_text=json.dumps({"status": "idle", "reason": "verified_idle", "residuals": []})
        ),
    )
    assert res_idle["status"] == "idle"

    # Branch 2: residual detected (kernel br-stpusb-* / ledger / priv active bindings)
    res_residual = verify_usbnet_host_idle_readonly(
        host,
        ssh_client_factory=lambda **_kw: _FakeSSHClient(
            stdout_text=json.dumps(
                {
                    "status": "residual_detected",
                    "reason": "residual_usbnet_state",
                    "residuals": ["kernel_bridge:br-stpusb-dir"],
                }
            )
        ),
    )
    assert res_residual["status"] == "residual_detected"
    assert res_residual["residuals"] == ["kernel_bridge:br-stpusb-dir"]

    # Branch 3: probe failed (SSH error / command failure) -> fail-closed, NEVER idle
    res_err = verify_usbnet_host_idle_readonly(
        host,
        ssh_client_factory=lambda **_kw: _FakeSSHClient(raise_exc=OSError("connection refused")),
    )
    assert res_err["status"] == "probe_failed"

    res_rc = verify_usbnet_host_idle_readonly(
        host,
        ssh_client_factory=lambda **_kw: _FakeSSHClient(stdout_text="", rc=1),
    )
    assert res_rc["status"] == "probe_failed"


def test_validate_wrapper_rollback_safety_blocks_downgrade():
    required = list(required_priv_wrapper_capabilities())
    assert "apply-code" in required
    assert "sync-env/retired-keys" in required

    # Valid superset passes
    validate_wrapper_rollback_safety(required + ["usbnet", "usbnet/grant-v1"])

    # Missing sync-env/retired-keys -> blocked 409 WRAPPER_DOWNGRADE_BLOCKED
    degraded = [c for c in required if c != "sync-env/retired-keys"]
    with pytest.raises(CapabilityServiceError) as exc_info:
        validate_wrapper_rollback_safety(degraded)
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "WRAPPER_DOWNGRADE_BLOCKED"
    assert "sync-env/retired-keys" in exc_info.value.missing_items


def test_converge_playbook_guards_shared_packages_and_wrapper_rollback():
    pb = REPO_ROOT / "tools/ansible/playbooks/converge_host_capabilities.yml"
    plays = yaml.safe_load(pb.read_text(encoding="utf-8"))
    assert isinstance(plays, list) and plays
    tasks = plays[0]["tasks"]

    for task in tasks:
        apt_cfg = task.get("ansible.builtin.apt") or task.get("apt")
        if isinstance(apt_cfg, dict):
            assert apt_cfg.get("state") != "absent"
        for mod in ("ansible.builtin.shell", "shell", "ansible.builtin.command", "command"):
            cmd = task.get(mod)
            if isinstance(cmd, str):
                assert "apt-get remove" not in cmd
                assert "apt-get purge" not in cmd
                assert "--force" not in cmd

    rendered_tasks = json.dumps(tasks, ensure_ascii=False)
    assert "(agent_cap_action | default('converge')) != 'rollback'" in rendered_tasks
    assert "--mode precheck" in rendered_tasks
    assert "--mode teardown-if-needed" in rendered_tasks
    assert "--mode verify-disabled" in rendered_tasks
    assert "STP_USBNET_RESIDUAL_OR_UNVERIFIED" in get_remote_usbnet_probe_source()
    assert "STP_MISSING_MANAGEMENT_CREDS: become_nopasswd_required" in rendered_tasks
    assert "/usr/local/sbin/stp-agent-priv restart" in rendered_tasks

    # Strict ordering: precheck -> teardown-if-needed -> deploy conf -> restart -> verify-disabled
    names = [t.get("name", "") for t in tasks]
    idx_precheck = next(i for i, n in enumerate(names) if "Read-only residual check before usb_net" in n)
    idx_teardown = next(i for i, n in enumerate(names) if "Tear down idle managed usb_net facilities" in n)
    idx_conf = next(i for i, n in enumerate(names) if "Deploy root-owned /etc/stp-usbnet.conf" in n)
    idx_restart = next(i for i, n in enumerate(names) if "Restart agent service" in n)
    idx_verify = next(i for i, n in enumerate(names) if "Verify zero managed usb_net facility residue" in n)
    assert idx_precheck < idx_teardown < idx_conf < idx_restart < idx_verify

    # update_agent.yml opt-in usbnet block must carry the exact same 3 lifecycle guards in order
    upd_pb = REPO_ROOT / "tools/ansible/playbooks/update_agent.yml"
    upd_text = upd_pb.read_text(encoding="utf-8")
    assert upd_text.index("--mode precheck") < upd_text.index("--mode teardown-if-needed")
    assert upd_text.index("--mode teardown-if-needed") < upd_text.index("Deploy root-owned /etc/stp-usbnet.conf template")
    assert upd_text.index("Restart agent after usbnet env change") < upd_text.index("--mode verify-disabled")

    # B17 L2 regression (#4392): Ansible 2.19 parses pure-digit INI passwords as
    # _AnsibleTaggedInt, so | string is required before | length.
    first_when = tasks[0].get("when") or []
    assert any("ansible_become_password | default('') | string | length" in str(w) for w in first_when)
    assert any("ansible_user | default('') | string" in str(w) for w in first_when)

    # #4606-5 P3 regression: never reference unregistered agent_priv_wrapper_copy.changed
    assert "agent_priv_wrapper_copy" not in rendered_tasks
    registered_vars = {t["register"] for t in tasks if isinstance(t, dict) and t.get("register")}
    restart_when = str(tasks[idx_restart].get("when") or "")
    referenced_changed = set(re.findall(r"([a-zA-Z_][a-zA-Z0-9_]*)\.changed", restart_when))
    assert referenced_changed and referenced_changed <= registered_vars


@pytest.mark.parametrize(
    "password",
    [
        "123456",
        "000123",
        "p@ss word#1'2\"3",
    ],
)
def test_build_ansible_inventory_file_preserves_numeric_and_special_passwords(
    tmp_path: Path, password: str
):
    creds = SimpleNamespace(user="android", password=password, key_path=None)
    inv_path = _build_ansible_inventory_file(
        ansible_dir=tmp_path,
        ip="192.0.2.74",
        port=22,
        creds=creds,
    )
    try:
        assert inv_path.endswith(".json")
        mode = stat.S_IMODE(os.stat(inv_path).st_mode)
        assert mode == 0o600
        doc = json.loads(Path(inv_path).read_text(encoding="utf-8"))
        host_vars = doc["linux_hosts"]["hosts"]["192.0.2.74"]
        assert host_vars["ansible_host"] == "192.0.2.74"
        assert host_vars["ansible_port"] == 22
        assert host_vars["ansible_user"] == "android"
        assert host_vars["ansible_password"] == password
        assert host_vars["ansible_become_password"] == password
        assert isinstance(host_vars["ansible_become_password"], str)

        if shutil.which("ansible-inventory"):
            ansible_dir = REPO_ROOT / "tools/ansible"
            gv_link = tmp_path / "group_vars"
            if not gv_link.exists():
                gv_link.symlink_to(ansible_dir / "group_vars")
            env = dict(os.environ, ANSIBLE_CONFIG=str(ansible_dir / "ansible.cfg"))
            parsed = json.loads(
                subprocess.check_output(
                    ["ansible-inventory", "-i", inv_path, "--host", "192.0.2.74"],
                    text=True,
                    env=env,
                    cwd=str(ansible_dir),
                )
            )
            assert parsed["ansible_password"] == password
            assert parsed["ansible_become_password"] == password
            assert isinstance(parsed["ansible_become_password"], str)
            assert "agent_usbnet_packages" in parsed
    finally:
        os.unlink(inv_path)


def _make_fake_bin_dir(
    tmp_path: Path,
    *,
    ip_stdout: str = "1: lo: <LOOPBACK,UP>\n",
    ip_rc: int = 0,
    iptables_filter_stdout: str = "-P INPUT ACCEPT\n-P FORWARD ACCEPT\n",
    iptables_nat_stdout: str = "-P POSTROUTING ACCEPT\n",
    iptables_rc: int = 0,
) -> tuple[Path, Path]:
    fake_bin_dir = tmp_path / "fake_bin"
    fake_bin_dir.mkdir(parents=True, exist_ok=True)
    fake_sudo = fake_bin_dir / "sudo"
    fake_sudo.write_text("#!/bin/sh\nshift\nFAKE_SUDO_RAN=1 exec \"$@\"\n", encoding="utf-8")
    fake_sudo.chmod(0o755)
    fake_ip = fake_bin_dir / "ip"
    fake_ip.write_text(
        f"#!/bin/sh\ncat <<'IP_EOF'\n{ip_stdout.rstrip()}\nIP_EOF\nexit {ip_rc}\n",
        encoding="utf-8",
    )
    fake_ip.chmod(0o755)
    fake_iptables = fake_bin_dir / "iptables"
    fake_iptables.write_text(
        "#!/bin/sh\n"
        f"if [ {iptables_rc} -ne 0 ]; then echo 'iptables failed' >&2; exit {iptables_rc}; fi\n"
        "table='filter'\n"
        "while [ $# -gt 0 ]; do\n"
        "  if [ \"$1\" = '-t' ]; then table=\"$2\"; shift 2; continue; fi\n"
        "  shift\n"
        "done\n"
        "if [ \"$table\" = 'nat' ]; then\n"
        f"  cat <<'NAT_EOF'\n{iptables_nat_stdout.rstrip()}\nNAT_EOF\n"
        "else\n"
        f"  cat <<'FLT_EOF'\n{iptables_filter_stdout.rstrip()}\nFLT_EOF\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    fake_iptables.chmod(0o755)
    return fake_bin_dir, fake_iptables


def _make_sandbox_sysfs_and_proc(
    case_dir: Path,
    *,
    bridges: dict[str, list[str] | None] | None = None,
    dnsmasq_bridges: list[str] | None = None,
) -> tuple[Path, Path]:
    """Build isolated fake ``/sys/class/net`` (with ``brif``) and ``/proc`` trees."""
    sysfs = case_dir / "sys_class_net"
    sysfs.mkdir(parents=True, exist_ok=True)
    for br_name, members in (bridges or {}).items():
        br_dir = sysfs / br_name
        br_dir.mkdir(parents=True, exist_ok=True)
        if members is not None:
            brif = br_dir / "brif"
            brif.mkdir(parents=True, exist_ok=True)
            for member in members:
                (brif / member).write_text("", encoding="utf-8")

    proc_root = case_dir / "proc"
    proc_root.mkdir(parents=True, exist_ok=True)
    for idx, br_name in enumerate(dnsmasq_bridges or [], start=4200):
        pid_dir = proc_root / str(idx)
        pid_dir.mkdir(parents=True, exist_ok=True)
        cmdline = b"\x00".join(
            [
                b"/usr/sbin/dnsmasq",
                b"--port=0",
                f"--interface={br_name}".encode("utf-8"),
                b"--bind-interfaces",
            ]
        ) + b"\x00"
        (pid_dir / "cmdline").write_bytes(cmdline)
    return sysfs, proc_root


def _run_probe_subprocess(
    tmp_path: Path,
    case_name: str,
    *,
    mode: str,
    priv_script: str | None = None,
    priv_path_override: Path | None = None,
    conf_content: str | None = None,
    conf_symlink: bool = False,
    agent_ledger_content: str | None = None,
    agent_ledger_symlink: bool = False,
    priv_run_dir_mode: str = "absent",  # absent | empty | valid_empty | active | non_dict | null_bindings | dangling_symlink | dir_symlink
    priv_dnsmasq_files: list[str] | None = None,
    ip_stdout: str = "1: lo: <LOOPBACK,UP>\n",
    ip_rc: int = 0,
    bridges: dict[str, list[str] | None] | None = None,
    dnsmasq_bridges: list[str] | None = None,
    iptables_filter_stdout: str = "-P INPUT ACCEPT\n",
    iptables_nat_stdout: str = "-P POSTROUTING ACCEPT\n",
    iptables_rc: int = 0,
    simulate_root: bool = False,
    extra_cli_args: list[str] | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    case_dir = tmp_path / case_name
    case_dir.mkdir(parents=True, exist_ok=True)
    install_dir = case_dir / "agent"
    install_dir.mkdir(parents=True, exist_ok=True)
    run_agent_ledger = case_dir / "run_agent_sessions.json"
    priv_run_dir = case_dir / "run_priv"
    usbnet_conf = case_dir / "etc_stp_usbnet.conf"

    if conf_symlink:
        os.symlink(str(case_dir / "target_conf.json"), usbnet_conf)
    elif conf_content is not None:
        usbnet_conf.write_text(conf_content, encoding="utf-8")

    agent_ledger = install_dir / "usbnet-sessions.json"
    if agent_ledger_symlink:
        os.symlink(str(case_dir / "dangling_agent_ledger.json"), agent_ledger)
    elif agent_ledger_content is not None:
        agent_ledger.write_text(agent_ledger_content, encoding="utf-8")

    if priv_run_dir_mode == "dir_symlink":
        os.symlink(str(case_dir / "nonexistent_dir"), priv_run_dir)
    elif priv_run_dir_mode != "absent":
        priv_run_dir.mkdir(parents=True, exist_ok=True)
        ledger = priv_run_dir / "usbnet-bindings.json"
        if priv_run_dir_mode == "valid_empty":
            ledger.write_text(json.dumps({"schema": 1, "active_bindings": {}}), encoding="utf-8")
        elif priv_run_dir_mode == "active":
            ledger.write_text(
                json.dumps({"schema": 1, "active_bindings": {"1:1": {"state": "attached"}}}),
                encoding="utf-8",
            )
        elif priv_run_dir_mode == "non_dict":
            ledger.write_text('["corrupted-non-dict"]', encoding="utf-8")
        elif priv_run_dir_mode == "null_bindings":
            ledger.write_text(json.dumps({"schema": 1, "active_bindings": None}), encoding="utf-8")
        elif priv_run_dir_mode == "dangling_symlink":
            os.symlink(str(case_dir / "dangling_target.json"), ledger)
        for fname in priv_dnsmasq_files or []:
            (priv_run_dir / fname).write_text("9999\n", encoding="utf-8")

    if priv_path_override is not None:
        priv_bin = priv_path_override
    elif priv_script is not None:
        priv_bin = case_dir / "fake-stp-agent-priv"
        priv_bin.write_text(priv_script, encoding="utf-8")
        priv_bin.chmod(0o755)
    else:
        priv_bin = case_dir / "absent-stp-agent-priv"

    fake_bin_dir, fake_iptables = _make_fake_bin_dir(
        case_dir,
        ip_stdout=ip_stdout,
        ip_rc=ip_rc,
        iptables_filter_stdout=iptables_filter_stdout,
        iptables_nat_stdout=iptables_nat_stdout,
        iptables_rc=iptables_rc,
    )
    sysfs_dir, proc_dir = _make_sandbox_sysfs_and_proc(
        case_dir,
        bridges=bridges,
        dnsmasq_bridges=dnsmasq_bridges,
    )

    source = get_remote_usbnet_probe_source()
    if simulate_root:
        anchor = "from __future__ import annotations\n"
        assert anchor in source
        source = source.replace(
            anchor,
            anchor + "import os as _os; _os.geteuid = lambda: 0\n",
            1,
        )

    argv = [
        sys.executable,
        "-c",
        source,
        "--mode",
        mode,
        "--install-dir",
        str(install_dir),
        "--run-agent-ledger",
        str(run_agent_ledger),
        "--priv-run-dir",
        str(priv_run_dir),
        "--usbnet-conf",
        str(usbnet_conf),
        "--net-sysfs-base",
        str(sysfs_dir),
        "--proc-root",
        str(proc_dir),
        "--priv-bin",
        str(priv_bin),
        "--iptables-bin",
        str(fake_iptables),
        *(extra_cli_args or []),
    ]
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("STP_USB_NET_LEDGER_PATH", "STP_AGENT_STATE_DB", "AGENT_INSTALL_DIR", "STP_USB_NET_PRIV_BIN")
    }
    env["PATH"] = f"{fake_bin_dir}:{env.get('PATH', '/usr/bin:/bin')}"
    if extra_env:
        env.update(extra_env)
    return subprocess.run(argv, env=env, capture_output=True, text=True, check=False)


def test_playbook_usbnet_residual_check_subprocess_all_branches(tmp_path: Path):
    """Execute the canonical probe in ``precheck`` mode across all PR #4499 R1-R3 + PR 2 facility/occupancy branches."""
    # 0) Blank host without wrapper or conf -> idle (rc=0)
    r_blank = _run_probe_subprocess(tmp_path, "blank_host", mode="precheck", simulate_root=True)
    assert r_blank.returncode == 0 and "OK: usbnet idle (absent" in r_blank.stdout, r_blank.stdout + r_blank.stderr

    # 1) Legacy pre-B17 wrapper lacking usbnet-status -> idle (rc=0)
    legacy_priv = (
        "#!/bin/sh\n"
        "if [ \"$1\" = 'capabilities' ]; then printf 'apply-code\\nrestart\\n'; exit 0; fi\n"
        "echo \"stp-agent-priv: error: argument command: invalid choice: '$1'\" >&2\n"
        "exit 2\n"
    )
    r_legacy = _run_probe_subprocess(tmp_path, "legacy", mode="precheck", priv_script=legacy_priv, simulate_root=True)
    assert r_legacy.returncode == 0 and "OK: usbnet idle" in r_legacy.stdout, r_legacy.stdout + r_legacy.stderr

    # 1b) Legacy host with orphan empty br-stpusb-dir -> MUST fail-closed (rc=2)
    r_legacy_orphan = _run_probe_subprocess(
        tmp_path,
        "legacy_orphan_bridge",
        mode="precheck",
        priv_script=legacy_priv,
        ip_stdout="1: lo: <LOOPBACK,UP>\n14: br-stpusb-dir: <NO-CARRIER,UP> state DOWN\n",
        bridges={"br-stpusb-dir": []},
        simulate_root=True,
    )
    assert r_legacy_orphan.returncode == 2 and "orphan_bridge:br-stpusb-dir" in r_legacy_orphan.stdout

    # 2) New wrapper + absent /etc/stp-usbnet.conf + exact missing-conf error -> idle (rc=0)
    r_missing = _run_probe_subprocess(
        tmp_path,
        "missing_conf",
        mode="precheck",
        priv_script=(
            "#!/bin/sh\n"
            "if [ \"$1\" = 'capabilities' ]; then printf 'apply-code\\nusbnet-status\\n'; exit 0; fi\n"
            f"echo 'STP_AGENT_PRIV_ERROR: cannot open usbnet config {tmp_path / 'missing_conf' / 'etc_stp_usbnet.conf'}: [Errno 2] No such file or directory' >&2\n"
            "exit 2\n"
        ),
        simulate_root=True,
    )
    assert r_missing.returncode == 0 and "OK: usbnet idle" in r_missing.stdout, r_missing.stdout + r_missing.stderr

    # 3) R1 counterexample: real stp_agent_priv.py with missing STP_AGENT_PRIV_CONF -> MUST fail-closed (rc=2)
    real_priv_wrapper = tmp_path / "real_priv_runner.sh"
    real_priv_wrapper.write_text(
        f"#!/bin/sh\nexec {sys.executable} {REPO_ROOT / 'backend/agent/stp_agent_priv.py'} \"$@\"\n",
        encoding="utf-8",
    )
    real_priv_wrapper.chmod(0o755)
    r_real_missing_priv_conf = _run_probe_subprocess(
        tmp_path,
        "real_missing_priv_conf",
        mode="precheck",
        priv_path_override=real_priv_wrapper,
        extra_env={"STP_AGENT_PRIV_CONF": str(tmp_path / "does-not-exist-priv.conf")},
        simulate_root=True,
    )
    assert r_real_missing_priv_conf.returncode == 2

    # 4) R1 counterexample: generic unrelated ENOENT -> MUST fail-closed (rc=2)
    r_generic_enoent = _run_probe_subprocess(
        tmp_path,
        "generic_enoent",
        mode="precheck",
        priv_script=(
            "#!/bin/sh\n"
            "if [ \"$1\" = 'capabilities' ]; then printf 'apply-code\\nusbnet-status\\n'; exit 0; fi\n"
            "echo 'sudo: /usr/local/sbin/stp-agent-priv: No such file or directory' >&2\n"
            "exit 2\n"
        ),
        simulate_root=True,
    )
    assert r_generic_enoent.returncode == 2

    # 5) Conf file EXISTS + spoofed missing-conf stderr -> MUST fail-closed (rc=2)
    r_conf_exists_spoof = _run_probe_subprocess(
        tmp_path,
        "conf_exists_spoof",
        mode="precheck",
        conf_content='{"usbnet_enabled": true}\n',
        priv_script=(
            "#!/bin/sh\n"
            "if [ \"$1\" = 'capabilities' ]; then printf 'apply-code\\nusbnet-status\\n'; exit 0; fi\n"
            f"echo 'STP_AGENT_PRIV_ERROR: cannot open usbnet config {tmp_path / 'conf_exists_spoof' / 'etc_stp_usbnet.conf'}: [Errno 2] No such file or directory' >&2\n"
            "exit 2\n"
        ),
        simulate_root=True,
    )
    assert r_conf_exists_spoof.returncode == 2

    # 6) R2 counterexamples: /run/stp-agent-priv & usbnet-bindings.json + disabled facility residuals
    disabled_priv = (
        "#!/bin/sh\n"
        "if [ \"$1\" = 'capabilities' ]; then printf 'apply-code\\nusbnet-status\\nusbnet-teardown\\n'; exit 0; fi\n"
        "echo 'STP_USBNET_DISABLED: disabled' >&2\n"
        "exit 2\n"
    )
    assert (
        _run_probe_subprocess(
            tmp_path,
            "priv_valid_empty",
            mode="precheck",
            conf_content='{"usbnet_enabled": false}\n',
            priv_script=disabled_priv,
            priv_run_dir_mode="valid_empty",
            simulate_root=True,
        ).returncode
        == 0
    )
    for bad_mode in ("active", "non_dict", "null_bindings", "dangling_symlink", "dir_symlink"):
        r_bad = _run_probe_subprocess(
            tmp_path,
            f"priv_{bad_mode}",
            mode="precheck",
            conf_content='{"usbnet_enabled": false}\n',
            priv_script=disabled_priv,
            priv_run_dir_mode=bad_mode,
            simulate_root=True,
        )
        assert r_bad.returncode == 2, f"precheck must fail-closed for priv_run_dir_mode={bad_mode}: {r_bad.stdout}"

    # Disabled host with orphan empty bridge / running dnsmasq / pid file / iptables chain -> MUST fail-closed (rc=2)
    r_dis_bridge = _run_probe_subprocess(
        tmp_path,
        "disabled_orphan_bridge",
        mode="precheck",
        conf_content='{"usbnet_enabled": false}\n',
        priv_script=disabled_priv,
        priv_run_dir_mode="valid_empty",
        ip_stdout="1: lo: <LOOPBACK,UP>\n14: br-stpusb-dir: <NO-CARRIER,UP> state DOWN\n",
        bridges={"br-stpusb-dir": []},
        simulate_root=True,
    )
    assert r_dis_bridge.returncode == 2 and "orphan_bridge:br-stpusb-dir" in r_dis_bridge.stdout

    r_dis_dm = _run_probe_subprocess(
        tmp_path,
        "disabled_orphan_dnsmasq",
        mode="precheck",
        conf_content='{"usbnet_enabled": false}\n',
        priv_script=disabled_priv,
        priv_run_dir_mode="valid_empty",
        dnsmasq_bridges=["br-stpusb-dir"],
        simulate_root=True,
    )
    assert r_dis_dm.returncode == 2 and "orphan_dnsmasq:br-stpusb-dir" in r_dis_dm.stdout

    r_dis_ipt = _run_probe_subprocess(
        tmp_path,
        "disabled_orphan_iptables",
        mode="precheck",
        conf_content='{"usbnet_enabled": false}\n',
        priv_script=disabled_priv,
        priv_run_dir_mode="valid_empty",
        iptables_filter_stdout="-N STP_USBNET_IN_DIRECT\n",
        simulate_root=True,
    )
    assert r_dis_ipt.returncode == 2 and "orphan_iptables:filter:STP_USBNET_IN_DIRECT" in r_dis_ipt.stdout

    # 7) PR 2 core: Authorized enabled host with warm empty br-stpusb-dir + dnsmasq + iptables -> IDLE (convergible!)
    enabled_idle_priv = (
        "#!/bin/sh\n"
        "if [ \"$1\" = 'capabilities' ]; then printf 'apply-code\\nusbnet-status\\nusbnet-teardown\\n'; exit 0; fi\n"
        "echo '{\"usbnet_enabled\": true, \"allowed_egresses\": [\"direct\"], "
        "\"managed_bridges\": {\"direct\": {\"bridge\": \"br-stpusb-dir\", \"exists\": true}}, "
        "\"dnsmasq\": {\"direct\": {\"running\": true}}, \"active_bindings\": []}'\n"
        "exit 0\n"
    )
    r_standby = _run_probe_subprocess(
        tmp_path,
        "enabled_warm_standby",
        mode="precheck",
        conf_content='{"usbnet_enabled": true, "allowed_egresses": ["direct"]}\n',
        priv_script=enabled_idle_priv,
        priv_run_dir_mode="valid_empty",
        priv_dnsmasq_files=["dnsmasq-direct.pid", "dnsmasq-direct.leases"],
        ip_stdout="1: lo: <LOOPBACK,UP>\n14: br-stpusb-dir: <NO-CARRIER,BROADCAST,MULTICAST,UP> state DOWN\n",
        bridges={"br-stpusb-dir": []},
        dnsmasq_bridges=["br-stpusb-dir"],
        iptables_filter_stdout="-N STP_USBNET_IN_DIRECT\n-N STP_USBNET_FWD_DIRECT\n",
        iptables_nat_stdout="-N STP_USBNET_NAT_DIRECT\n",
        simulate_root=True,
    )
    assert r_standby.returncode == 0, r_standby.stdout + r_standby.stderr
    assert "enabled_standby" in r_standby.stdout

    # 7b) Unknown/bogus iptables chain suffix (e.g. legacy mistaken DIR) MUST fail-closed (rc=2)
    r_bogus_ipt = _run_probe_subprocess(
        tmp_path,
        "enabled_bogus_iptables_suffix",
        mode="precheck",
        conf_content='{"usbnet_enabled": true, "allowed_egresses": ["direct"]}\n',
        priv_script=enabled_idle_priv,
        priv_run_dir_mode="valid_empty",
        iptables_filter_stdout="-N STP_USBNET_IN_DIR\n",
        simulate_root=True,
    )
    assert r_bogus_ipt.returncode == 2 and "unauthorized_iptables:unknown:DIR" in r_bogus_ipt.stdout

    # 8) Real bridge member in brif -> MUST fail-closed (rc=2)
    r_br_member = _run_probe_subprocess(
        tmp_path,
        "enabled_bridge_member",
        mode="precheck",
        conf_content='{"usbnet_enabled": true, "allowed_egresses": ["direct"]}\n',
        priv_script=enabled_idle_priv,
        priv_run_dir_mode="valid_empty",
        ip_stdout="1: lo: <LOOPBACK,UP>\n14: br-stpusb-dir: <BROADCAST,MULTICAST,UP> state UP\n",
        bridges={"br-stpusb-dir": ["enx021122334455"]},
        simulate_root=True,
    )
    assert r_br_member.returncode == 2 and "bridge_member:br-stpusb-dir:enx021122334455" in r_br_member.stdout

    # 8b) Real bridge member reported via ip link master -> MUST fail-closed (rc=2)
    r_master_member = _run_probe_subprocess(
        tmp_path,
        "enabled_ip_master_member",
        mode="precheck",
        conf_content='{"usbnet_enabled": true, "allowed_egresses": ["direct"]}\n',
        priv_script=enabled_idle_priv,
        priv_run_dir_mode="valid_empty",
        ip_stdout=(
            "1: lo: <LOOPBACK,UP>\n"
            "14: br-stpusb-dir: <UP> state UP\n"
            "15: usb0: <UP> master br-stpusb-dir state UP\n"
        ),
        bridges={"br-stpusb-dir": []},
        simulate_root=True,
    )
    assert r_master_member.returncode == 2 and "bridge_member:br-stpusb-dir:usb0" in r_master_member.stdout

    # 8c) Bridge in ip link with missing/unreadable brif -> MUST fail-closed probe_failed (rc=2)
    r_no_brif = _run_probe_subprocess(
        tmp_path,
        "enabled_bridge_no_brif",
        mode="precheck",
        conf_content='{"usbnet_enabled": true, "allowed_egresses": ["direct"]}\n',
        priv_script=enabled_idle_priv,
        priv_run_dir_mode="valid_empty",
        ip_stdout="1: lo: <LOOPBACK,UP>\n14: br-stpusb-dir: <UP> state DOWN\n",
        bridges={"br-stpusb-dir": None},
        simulate_root=True,
    )
    assert r_no_brif.returncode == 2 and "bridge_brif_unreadable:br-stpusb-dir" in r_no_brif.stdout

    # 8d) Zero bridge members NEVER overrides active_bindings or Agent RELEASING obligation or unauthorized bridge
    r_zero_mem_active_binding = _run_probe_subprocess(
        tmp_path,
        "zero_mem_active_binding",
        mode="precheck",
        conf_content='{"usbnet_enabled": true}\n',
        priv_script=(
            "#!/bin/sh\n"
            "if [ \"$1\" = 'capabilities' ]; then printf 'apply-code\\nusbnet-status\\n'; exit 0; fi\n"
            "echo '{\"usbnet_enabled\": true, \"managed_bridges\": {\"direct\": {\"bridge\": \"br-stpusb-dir\"}}, \"active_bindings\": [{\"serial\": \"SN-LIVE\"}]}'\n"
            "exit 0\n"
        ),
        ip_stdout="1: lo: <LOOPBACK,UP>\n14: br-stpusb-dir: <NO-CARRIER,UP> state DOWN\n",
        bridges={"br-stpusb-dir": []},
        simulate_root=True,
    )
    assert r_zero_mem_active_binding.returncode == 2 and "priv_active_bindings:1" in r_zero_mem_active_binding.stdout

    r_zero_mem_agent_releasing = _run_probe_subprocess(
        tmp_path,
        "zero_mem_agent_releasing",
        mode="precheck",
        conf_content='{"usbnet_enabled": true}\n',
        priv_script=enabled_idle_priv,
        agent_ledger_content=json.dumps({"sessions": {"44": {"status": "RELEASING"}}}),
        ip_stdout="1: lo: <LOOPBACK,UP>\n14: br-stpusb-dir: <NO-CARRIER,UP> state DOWN\n",
        bridges={"br-stpusb-dir": []},
        simulate_root=True,
    )
    assert r_zero_mem_agent_releasing.returncode == 2 and "ledger_session:44:RELEASING" in r_zero_mem_agent_releasing.stdout

    r_unauth_bridge = _run_probe_subprocess(
        tmp_path,
        "enabled_unauthorized_bridge",
        mode="precheck",
        conf_content='{"usbnet_enabled": true}\n',
        priv_script=enabled_idle_priv,
        ip_stdout="1: lo: <LOOPBACK,UP>\n14: br-stpusb-vpn: <NO-CARRIER,UP> state DOWN\n",
        bridges={"br-stpusb-vpn": []},
        simulate_root=True,
    )
    assert r_unauth_bridge.returncode == 2 and "unauthorized_bridge:br-stpusb-vpn" in r_unauth_bridge.stdout

    # 8e) Symlinked Agent ledger -> MUST fail-closed probe_failed (rc=2)
    r_sym_agent = _run_probe_subprocess(
        tmp_path,
        "agent_ledger_symlink",
        mode="precheck",
        priv_script=legacy_priv,
        agent_ledger_symlink=True,
        simulate_root=True,
    )
    assert r_sym_agent.returncode == 2 and "ledger_not_regular_file" in r_sym_agent.stdout


def test_host_capabilities_residual_probe_subprocess_all_branches(tmp_path: Path):
    """Execute structured probe in isolated subprocesses covering root + non-root R1-R3 and PR 2 standby separation."""

    def _run_structured(case_name: str, **kwargs) -> dict:
        proc = _run_probe_subprocess(tmp_path, case_name, mode="structured", **kwargs)
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout.strip().splitlines()[-1])

    legacy_priv = (
        "#!/bin/sh\n"
        "if [ \"$1\" = 'capabilities' ]; then printf 'apply-code\\nrestart\\nxhci-rebind\\n'; exit 0; fi\n"
        "echo \"stp-agent-priv: error: argument command: invalid choice: '$1'\" >&2\n"
        "exit 2\n"
    )
    assert _run_structured("legacy", priv_script=legacy_priv)["status"] == "idle"

    # Legacy wrapper whose capabilities needs sudo -n fallback -> idle
    sudo_only_caps = (
        "#!/bin/sh\n"
        "if [ \"$1\" = 'capabilities' ]; then\n"
        "  if [ -z \"${FAKE_SUDO_RAN:-}\" ]; then exit 1; fi\n"
        "  printf 'apply-code\\nrestart\\n'\n"
        "  exit 0\n"
        "fi\n"
        "exit 2\n"
    )
    assert _run_structured("legacy_sudo_caps", priv_script=sudo_only_caps)["status"] == "idle"

    # Missing conf + absent priv_run_dir -> idle
    res_missing = _run_structured(
        "missing_conf",
        priv_script=(
            "#!/bin/sh\n"
            "if [ \"$1\" = 'capabilities' ]; then printf 'apply-code\\nusbnet-status\\n'; exit 0; fi\n"
            f"echo 'STP_AGENT_PRIV_ERROR: cannot open usbnet config {tmp_path / 'missing_conf' / 'etc_stp_usbnet.conf'}: [Errno 2] No such file or directory' >&2\n"
            "exit 2\n"
        ),
    )
    assert res_missing["status"] == "idle", res_missing

    # Real stp_agent_priv.py with missing STP_AGENT_PRIV_CONF -> probe_failed
    real_priv_wrapper = tmp_path / "real_priv_probe_runner.sh"
    real_priv_wrapper.write_text(
        f"#!/bin/sh\nexec {sys.executable} {REPO_ROOT / 'backend/agent/stp_agent_priv.py'} \"$@\"\n",
        encoding="utf-8",
    )
    real_priv_wrapper.chmod(0o755)
    res_real_missing = _run_structured(
        "real_missing_priv_conf",
        priv_path_override=real_priv_wrapper,
        extra_env={"STP_AGENT_PRIV_CONF": str(tmp_path / "missing-priv-conf.json")},
    )
    assert res_real_missing["status"] == "probe_failed", res_real_missing

    # Non-root with priv_run_dir present + missing conf or legacy wrapper -> probe_failed
    res_nonroot_run_dir = _run_structured(
        "nonroot_run_dir_missing_conf",
        priv_run_dir_mode="active",
        priv_script=(
            "#!/bin/sh\n"
            "if [ \"$1\" = 'capabilities' ]; then printf 'apply-code\\nusbnet-status\\n'; exit 0; fi\n"
            f"echo 'STP_AGENT_PRIV_ERROR: cannot open usbnet config {tmp_path / 'nonroot_run_dir_missing_conf' / 'etc_stp_usbnet.conf'}: [Errno 2] No such file or directory' >&2\n"
            "exit 2\n"
        ),
    )
    assert res_nonroot_run_dir["status"] == "probe_failed"
    assert res_nonroot_run_dir["reason"] == "priv_run_dir_unreadable_nonroot"

    res_nonroot_legacy = _run_structured("nonroot_legacy_run_dir", priv_script=legacy_priv, priv_run_dir_mode="empty")
    assert res_nonroot_legacy["status"] == "probe_failed"
    assert res_nonroot_legacy["reason"] == "priv_run_dir_unreadable_nonroot"

    # Root-mode inspection of /run/stp-agent-priv/usbnet-bindings.json under STP_USBNET_DISABLED
    disabled_priv = (
        "#!/bin/sh\n"
        "if [ \"$1\" = 'capabilities' ]; then printf 'apply-code\\nusbnet-status\\n'; exit 0; fi\n"
        "echo 'STP_USBNET_DISABLED: disabled' >&2\n"
        "exit 2\n"
    )
    assert (
        _run_structured(
            "root_valid_empty",
            conf_content='{"usbnet_enabled": false}\n',
            priv_script=disabled_priv,
            priv_run_dir_mode="valid_empty",
            simulate_root=True,
        )["status"]
        == "idle"
    )
    res_root_active = _run_structured(
        "root_active",
        conf_content='{"usbnet_enabled": false}\n',
        priv_script=disabled_priv,
        priv_run_dir_mode="active",
        simulate_root=True,
    )
    assert res_root_active["status"] == "residual_detected"
    assert res_root_active["residuals"] == ["priv_ledger_active_bindings:1"]
    for bad_mode in ("non_dict", "null_bindings", "dangling_symlink", "dir_symlink"):
        res_bad = _run_structured(
            f"root_{bad_mode}",
            conf_content='{"usbnet_enabled": false}\n',
            priv_script=disabled_priv,
            priv_run_dir_mode=bad_mode,
            simulate_root=True,
        )
        assert res_bad["status"] == "probe_failed", f"Root probe must fail-closed on {bad_mode}: {res_bad}"

    # Non-root disabled host with priv_run_dir present cannot read it -> MUST fail-closed (#4606-1)
    res_nonroot_disabled_run_dir = _run_structured(
        "disabled_with_run_dir",
        conf_content='{"usbnet_enabled": false}\n',
        priv_script=disabled_priv,
        priv_run_dir_mode="valid_empty",
    )
    assert res_nonroot_disabled_run_dir["status"] == "probe_failed"
    assert res_nonroot_disabled_run_dir["reason"] == "priv_run_dir_unreadable_nonroot"
    # Non-root disabled host with absent priv_run_dir and valid conf -> idle
    assert (
        _run_structured(
            "disabled_without_run_dir",
            conf_content='{"usbnet_enabled": false}\n',
            priv_script=disabled_priv,
            priv_run_dir_mode="absent",
        )["status"]
        == "idle"
    )
    # Non-root disabled host with symlinked conf -> probe_failed
    assert (
        _run_structured(
            "disabled_symlink_conf",
            conf_symlink=True,
            priv_script=disabled_priv,
        )["status"]
        == "probe_failed"
    )

    # Non-root authorized enabled host with warm empty standby br-stpusb-dir -> idle + standby metadata!
    enabled_standby_priv = (
        "#!/bin/sh\n"
        "if [ \"$1\" = 'capabilities' ]; then printf 'apply-code\\nusbnet-status\\nusbnet-teardown\\n'; exit 0; fi\n"
        "echo '{\"usbnet_enabled\": true, \"allowed_egresses\": [\"direct\"], "
        "\"managed_bridges\": {\"direct\": {\"bridge\": \"br-stpusb-dir\", \"exists\": true}}, "
        "\"active_bindings\": []}'\n"
        "exit 0\n"
    )
    res_standby = _run_structured(
        "nonroot_enabled_standby",
        conf_content='{"usbnet_enabled": true}\n',
        priv_script=enabled_standby_priv,
        ip_stdout="1: lo: <LOOPBACK,UP>\n14: br-stpusb-dir: <NO-CARRIER,UP> state DOWN\n",
        bridges={"br-stpusb-dir": []},
        dnsmasq_bridges=["br-stpusb-dir"],
    )
    assert res_standby["status"] == "idle", res_standby
    assert res_standby["facility_state"] == "enabled_standby"
    assert res_standby["standby_bridges"] == ["br-stpusb-dir"]
    assert res_standby["standby_egresses"] == ["direct"]


def test_usbnet_teardown_if_needed_and_verify_disabled_subprocesses(tmp_path: Path):
    """Test real subprocess teardown-if-needed (non---force) and verify-disabled across all lifecycle transitions."""
    old_direct_profile = {
        "bridge": "br-stpusb-dir",
        "subnet_cidr": "10.200.0.0/22",
        "upstream_dns": ["223.5.5.5", "114.114.114.114"],
        "uplink_iface": None,
        "local_dns_forward": False,
        "vpn_gateway_ips": [],
    }
    new_direct_profile = {
        **old_direct_profile,
        "upstream_dns": ["223.5.5.5", "223.6.6.6"],
    }
    vpn_profile = {
        "bridge": "br-stpusb-vpn",
        "subnet_cidr": "10.200.4.0/22",
        "upstream_dns": ["223.5.5.5", "223.6.6.6"],
        "uplink_iface": "tun0",
        "local_dns_forward": False,
        "vpn_gateway_ips": ["10.200.4.2"],
    }

    def _recording_priv_script(log_path: Path, *, egresses: list[str], teardown_rc: int = 0, include_teardown_cap: bool = True) -> str:
        caps = "apply-code\\nusbnet-status\\n" + ("usbnet-teardown\\n" if include_teardown_cap else "")
        bridges_json = json.dumps(
            {eg: {"bridge": "br-stpusb-dir" if eg == "direct" else "br-stpusb-vpn", "exists": True} for eg in egresses}
        )
        egresses_json = json.dumps(egresses)
        return (
            "#!/bin/sh\n"
            f"echo \"$*\" >> {shlex.quote(str(log_path))}\n"
            f"if [ \"$1\" = 'capabilities' ]; then printf '{caps}'; exit 0; fi\n"
            "if [ \"$1\" = 'usbnet-status' ]; then\n"
            f"  printf '{{\"usbnet_enabled\": true, \"allowed_egresses\": %s, \"managed_bridges\": %s, \"active_bindings\": []}}\\n' "
            f"{shlex.quote(egresses_json)} {shlex.quote(bridges_json)}\n"
            "  exit 0\n"
            "fi\n"
            "if [ \"$1\" = 'usbnet-teardown' ]; then\n"
            f"  if [ {teardown_rc} -ne 0 ]; then echo 'STP_USBNET_ACTIVE_BINDINGS egress=direct count=1' >&2; exit {teardown_rc}; fi\n"
            "  echo '{\"result\": \"teardown_ok\", \"egress\": \"'\"$3\"'\"}'\n"
            "  exit 0\n"
            "fi\n"
            "exit 2\n"
        )

    # 1) Disable enabled host with warm empty br-stpusb-dir -> invokes non---force usbnet-teardown!
    log_dis = tmp_path / "calls_disable.log"
    r_dis = _run_probe_subprocess(
        tmp_path,
        "td_disable",
        mode="teardown-if-needed",
        conf_content=json.dumps({"usbnet_enabled": True, "allowed_egresses": ["direct"], "egress_profiles": {"direct": old_direct_profile}}),
        priv_script=_recording_priv_script(log_dis, egresses=["direct"]),
        priv_run_dir_mode="valid_empty",
        ip_stdout="1: lo: <LOOPBACK,UP>\n14: br-stpusb-dir: <NO-CARRIER,UP> state DOWN\n",
        bridges={"br-stpusb-dir": []},
        dnsmasq_bridges=["br-stpusb-dir"],
        iptables_filter_stdout="-N STP_USBNET_IN_DIRECT\n",
        simulate_root=True,
        extra_cli_args=["--target-enabled", "false", "--desired-config-json", json.dumps({"allowed_egresses": ["direct"], "egress_profiles": {"direct": new_direct_profile}})],
    )
    assert r_dis.returncode == 0 and "TEARDOWN_DONE: direct" in r_dis.stdout, r_dis.stdout + r_dis.stderr
    td_lines = [ln for ln in log_dis.read_text(encoding="utf-8").splitlines() if ln.startswith("usbnet-teardown")]
    assert td_lines == ["usbnet-teardown --egress direct"], f"Must call non---force teardown, got {td_lines}"

    # 2) Disable enabled host with ZERO facilities (never used) -> NOOP, never calls usbnet-teardown
    log_noop_dis = tmp_path / "calls_noop_dis.log"
    r_noop_dis = _run_probe_subprocess(
        tmp_path,
        "td_disable_noop",
        mode="teardown-if-needed",
        conf_content=json.dumps({"usbnet_enabled": True, "allowed_egresses": ["direct"], "egress_profiles": {"direct": new_direct_profile}}),
        priv_script=_recording_priv_script(log_noop_dis, egresses=["direct"]),
        priv_run_dir_mode="valid_empty",
        simulate_root=True,
        extra_cli_args=["--target-enabled", "false"],
    )
    assert r_noop_dis.returncode == 0 and "NOOP:" in r_noop_dis.stdout
    assert not any(ln.startswith("usbnet-teardown") for ln in log_noop_dis.read_text(encoding="utf-8").splitlines())

    # 3) Re-converge enabled host with changed upstream_dns (114 -> 223.6.6.6) -> tears down direct cleanly
    log_dns = tmp_path / "calls_dns.log"
    r_dns = _run_probe_subprocess(
        tmp_path,
        "td_dns_change",
        mode="teardown-if-needed",
        conf_content=json.dumps({"usbnet_enabled": True, "allowed_egresses": ["direct"], "egress_profiles": {"direct": old_direct_profile}}),
        priv_script=_recording_priv_script(log_dns, egresses=["direct"]),
        priv_run_dir_mode="valid_empty",
        ip_stdout="1: lo: <LOOPBACK,UP>\n14: br-stpusb-dir: <NO-CARRIER,UP> state DOWN\n",
        bridges={"br-stpusb-dir": []},
        simulate_root=True,
        extra_cli_args=["--target-enabled", "true", "--desired-config-json", json.dumps({"allowed_egresses": ["direct"], "egress_profiles": {"direct": new_direct_profile}})],
    )
    assert r_dns.returncode == 0 and "TEARDOWN_DONE: direct" in r_dns.stdout
    assert "usbnet-teardown --egress direct" in log_dns.read_text(encoding="utf-8")

    # 4) Re-converge enabled host removing egress 'vpn' while keeping unchanged 'direct' -> tears down ONLY 'vpn'
    log_rm_eg = tmp_path / "calls_rm_eg.log"
    r_rm_eg = _run_probe_subprocess(
        tmp_path,
        "td_remove_vpn",
        mode="teardown-if-needed",
        conf_content=json.dumps({"usbnet_enabled": True, "allowed_egresses": ["direct", "vpn"], "egress_profiles": {"direct": new_direct_profile, "vpn": vpn_profile}}),
        priv_script=_recording_priv_script(log_rm_eg, egresses=["direct", "vpn"]),
        priv_run_dir_mode="valid_empty",
        ip_stdout="1: lo: <LOOPBACK,UP>\n14: br-stpusb-dir: <NO-CARRIER,UP> state DOWN\n15: br-stpusb-vpn: <NO-CARRIER,UP> state DOWN\n",
        bridges={"br-stpusb-dir": [], "br-stpusb-vpn": []},
        simulate_root=True,
        extra_cli_args=["--target-enabled", "true", "--desired-config-json", json.dumps({"allowed_egresses": ["direct"], "egress_profiles": {"direct": new_direct_profile}})],
    )
    assert r_rm_eg.returncode == 0 and "TEARDOWN_DONE: vpn" in r_rm_eg.stdout
    td_rm_lines = [ln for ln in log_rm_eg.read_text(encoding="utf-8").splitlines() if ln.startswith("usbnet-teardown")]
    assert td_rm_lines == ["usbnet-teardown --egress vpn"]

    # 5) Re-converge enabled host with unchanged profile (e.g. ports-only update) -> NOOP (no 30s cooldown)
    log_ports = tmp_path / "calls_ports.log"
    r_ports = _run_probe_subprocess(
        tmp_path,
        "td_ports_only",
        mode="teardown-if-needed",
        conf_content=json.dumps({"usbnet_enabled": True, "allowed_egresses": ["direct"], "egress_profiles": {"direct": new_direct_profile}}),
        priv_script=_recording_priv_script(log_ports, egresses=["direct"]),
        priv_run_dir_mode="valid_empty",
        ip_stdout="1: lo: <LOOPBACK,UP>\n14: br-stpusb-dir: <NO-CARRIER,UP> state DOWN\n",
        bridges={"br-stpusb-dir": []},
        simulate_root=True,
        extra_cli_args=["--target-enabled", "true", "--desired-config-json", json.dumps({"allowed_egresses": ["direct"], "egress_profiles": {"direct": new_direct_profile}})],
    )
    assert r_ports.returncode == 0 and "NOOP:" in r_ports.stdout
    assert not any(ln.startswith("usbnet-teardown") for ln in log_ports.read_text(encoding="utf-8").splitlines())

    # 6) Negative: wrapper lacking usbnet-teardown capability -> fails closed
    log_nocap = tmp_path / "calls_nocap.log"
    r_nocap = _run_probe_subprocess(
        tmp_path,
        "td_no_cap",
        mode="teardown-if-needed",
        conf_content=json.dumps({"usbnet_enabled": True, "allowed_egresses": ["direct"], "egress_profiles": {"direct": old_direct_profile}}),
        priv_script=_recording_priv_script(log_nocap, egresses=["direct"], include_teardown_cap=False),
        priv_run_dir_mode="valid_empty",
        ip_stdout="1: lo: <LOOPBACK,UP>\n14: br-stpusb-dir: <NO-CARRIER,UP> state DOWN\n",
        bridges={"br-stpusb-dir": []},
        simulate_root=True,
        extra_cli_args=["--target-enabled", "false"],
    )
    assert r_nocap.returncode == 2 and "lacks usbnet-teardown" in r_nocap.stdout

    # 7) Negative: wrapper usbnet-teardown fails (rc=3 active bindings race) -> fails closed
    log_race = tmp_path / "calls_race.log"
    r_race = _run_probe_subprocess(
        tmp_path,
        "td_race_fail",
        mode="teardown-if-needed",
        conf_content=json.dumps({"usbnet_enabled": True, "allowed_egresses": ["direct"], "egress_profiles": {"direct": old_direct_profile}}),
        priv_script=_recording_priv_script(log_race, egresses=["direct"], teardown_rc=3),
        priv_run_dir_mode="valid_empty",
        ip_stdout="1: lo: <LOOPBACK,UP>\n14: br-stpusb-dir: <NO-CARRIER,UP> state DOWN\n",
        bridges={"br-stpusb-dir": []},
        simulate_root=True,
        extra_cli_args=["--target-enabled", "false"],
    )
    assert r_race.returncode == 2 and "STP_USBNET_TEARDOWN_FAILED" in r_race.stdout

    # 8) verify-disabled: clean disabled host -> rc=0
    disabled_priv = (
        "#!/bin/sh\n"
        "if [ \"$1\" = 'capabilities' ]; then printf 'apply-code\\nusbnet-status\\nusbnet-teardown\\n'; exit 0; fi\n"
        "echo 'STP_USBNET_DISABLED: disabled' >&2\n"
        "exit 2\n"
    )
    r_vok = _run_probe_subprocess(
        tmp_path,
        "verify_dis_ok",
        mode="verify-disabled",
        conf_content='{"usbnet_enabled": false}\n',
        priv_script=disabled_priv,
        priv_run_dir_mode="valid_empty",
        simulate_root=True,
    )
    assert r_vok.returncode == 0 and "OK: usbnet disabled zero-residue verified" in r_vok.stdout

    # 9) verify-disabled counterexamples: leftover conf=true / bridge / dnsmasq / pid-file / iptables / iptables error -> rc=2
    for cname, overrides in (
        ("vd_conf_true", {"conf_content": '{"usbnet_enabled": true}\n'}),
        ("vd_bridge", {"ip_stdout": "1: lo: <LOOPBACK,UP>\n14: br-stpusb-dir: <NO-CARRIER,UP> state DOWN\n", "bridges": {"br-stpusb-dir": []}}),
        ("vd_dnsmasq", {"dnsmasq_bridges": ["br-stpusb-dir"]}),
        ("vd_pidfile", {"priv_dnsmasq_files": ["dnsmasq-direct.leases"]}),
        ("vd_iptables", {"iptables_nat_stdout": "-N STP_USBNET_NAT_DIRECT\n"}),
        ("vd_ipt_err", {"iptables_rc": 1}),
    ):
        kw = {
            "conf_content": '{"usbnet_enabled": false}\n',
            "priv_script": disabled_priv,
            "priv_run_dir_mode": "valid_empty",
            "simulate_root": True,
        }
        kw.update(overrides)
        r_fail = _run_probe_subprocess(tmp_path, cname, mode="verify-disabled", **kw)
        assert r_fail.returncode == 2 and "STP_USBNET_DISABLE_VERIFY_FAILED" in r_fail.stdout, (
            f"verify-disabled must fail closed for {cname}: rc={r_fail.returncode} out={r_fail.stdout}"
        )


def test_ansible_rendered_usbnet_lifecycle_scripts_execute_in_subprocess(tmp_path: Path):
    """Render exact converge_host_capabilities.yml tasks via real Ansible 2.19 and execute them via /bin/sh."""
    if not shutil.which("ansible-playbook"):
        pytest.skip("ansible-playbook unavailable")

    pb = yaml.safe_load(
        (REPO_ROOT / "tools/ansible/playbooks/converge_host_capabilities.yml").read_text(encoding="utf-8")
    )
    tasks = pb[0]["tasks"]
    precheck_tpl = next(t["ansible.builtin.shell"] for t in tasks if "Read-only residual check before usb_net" in t.get("name", ""))
    teardown_tpl = next(t["ansible.builtin.shell"] for t in tasks if "Tear down idle managed usb_net facilities" in t.get("name", ""))
    verify_tpl = next(t["ansible.builtin.shell"] for t in tasks if "Verify zero managed usb_net facility residue" in t.get("name", ""))

    out_file = tmp_path / "rendered.json"
    render_pb = tmp_path / "render.yml"
    render_pb.write_text(
        yaml.safe_dump(
            [
                {
                    "name": "Render converge_host_capabilities usbnet scripts",
                    "hosts": "localhost",
                    "connection": "local",
                    "gather_facts": False,
                    "vars": {
                        "stp_repo_root": str(REPO_ROOT),
                        "agent_install_dir": str(tmp_path / "agent"),
                        "agent_usbnet_enabled": False,
                        "agent_usbnet_allowed_egresses": ["direct"],
                        "agent_usbnet_default_egress_profiles": {
                            "direct": {
                                "bridge": "br-stpusb-dir",
                                "subnet_cidr": "10.200.0.0/22",
                                "upstream_dns": ["223.5.5.5", "223.6.6.6"],
                            }
                        },
                    },
                    "tasks": [
                        {
                            "name": "Dump rendered shell scripts",
                            "ansible.builtin.copy": {
                                "dest": str(out_file),
                                "content": "{{ {'precheck': p_s, 'teardown': t_s, 'verify': v_s} | to_json }}",
                            },
                            "vars": {
                                "p_s": precheck_tpl,
                                "t_s": teardown_tpl,
                                "v_s": verify_tpl,
                            },
                        }
                    ],
                }
            ]
        ),
        encoding="utf-8",
    )
    render_proc = subprocess.run(["ansible-playbook", str(render_pb)], capture_output=True, text=True, check=False)
    assert render_proc.returncode == 0, render_proc.stdout + render_proc.stderr
    rendered = json.loads(out_file.read_text(encoding="utf-8"))
    for name, script in rendered.items():
        chk = subprocess.run(["/bin/sh", "-n"], input=script, text=True, capture_output=True, check=False)
        assert chk.returncode == 0, f"Rendered {name} failed sh -n: {chk.stderr}"
        assert "STP_USBNET_PROBE_EOF" in script
    assert "--desired-config-b64" in rendered["teardown"]


def test_rollback_snapshot_wraps_default_egress_profile_and_digest_reflects_defaults(
    monkeypatch, tmp_path: Path
):
    host = Host(
        id="h-snap",
        hostname="h-snap",
        ip="192.0.2.84",
        ssh_port=22,
        ssh_user="android",
        ssh_auth_type="key",
        ssh_key_path="/tmp/fake.key",
        agent_capabilities=["usb_net"],
    )
    policy = SimpleNamespace(
        capability_id="usb_net",
        current_digest="sha256:" + "1" * 64,
        current_version="usbnet/grant-v1",
        convergence_stage="ready",
        allowed_usb_ports=["1-1.2"],
        allowed_egresses=["direct"],
        usbnet_max_devices=4,
        egress_profiles=None,
    )
    snap = capture_rollback_snapshot(host, policy)
    assert "direct" in snap["egress_profiles"]
    assert snap["egress_profiles"]["direct"]["bridge"] == "br-stpusb-dir"
    assert snap["egress_profiles"]["direct"]["upstream_dns"] == ["223.5.5.5", "223.6.6.6"]

    # prepare_capability_converge(action="rollback") defensively wraps legacy unwrapped direct profile
    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    monkeypatch.setenv("STP_USBNET_GRANT_SIGNING_KEY", priv_pem)
    reset_network_supply_settings_cache()

    class _FakeDB:
        def get(self, _model, hid):
            return host if hid == host.id else None

        def query(self, _model):
            return SimpleNamespace(filter=lambda *_a, **_k: SimpleNamespace(all=lambda: []))

        def close(self):
            pass

    from backend.services import host_capabilities as hc_mod

    monkeypatch.setattr(hc_mod._core_database, "SessionLocal", lambda: _FakeDB())
    monkeypatch.setattr(shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    legacy_unwrapped = {
        "capability_id": "usb_net",
        "usbnet_enabled": True,
        "allowed_usb_ports": ["1-1.2"],
        "allowed_egresses": ["direct"],
        "usbnet_max_devices": 4,
        "egress_profiles": {
            "bridge": "br-stpusb-dir",
            "subnet_cidr": "10.200.0.0/22",
            "upstream_dns": ["223.5.5.5", "223.6.6.6"],
        },
    }
    prep = prepare_capability_converge(
        host.id,
        capabilities=["usb_net"],
        action="rollback",
        rollback_snapshot=legacy_unwrapped,
    )
    assert prep["ok"] is True, prep
    try:
        ev_arg = next(a for a in prep["cmd"] if a.startswith("@"))[1:]
        ev = json.loads(Path(ev_arg).read_text(encoding="utf-8"))
        assert "direct" in ev["agent_usbnet_egress_profiles"]
        assert ev["agent_usbnet_egress_profiles"]["direct"]["bridge"] == "br-stpusb-dir"
    finally:
        prep["cleanup"]()

    # Digest reflects effective default egress_profiles vs custom DNS
    d_default = compute_capability_target_digest(
        "usb_net",
        target_state="enabled",
        allowed_usb_ports=["1-1.2"],
        allowed_egresses=["direct"],
        usbnet_max_devices=4,
        egress_profiles=None,
        verify_pubkey="PUBKEY",
    )
    d_old_dns = compute_capability_target_digest(
        "usb_net",
        target_state="enabled",
        allowed_usb_ports=["1-1.2"],
        allowed_egresses=["direct"],
        usbnet_max_devices=4,
        egress_profiles={
            "direct": {
                "bridge": "br-stpusb-dir",
                "subnet_cidr": "10.200.0.0/22",
                "upstream_dns": ["223.5.5.5", "114.114.114.114"],
                "uplink_iface": None,
                "local_dns_forward": False,
                "vpn_gateway_ips": [],
            }
        },
        verify_pubkey="PUBKEY",
    )
    assert d_default != d_old_dns


def test_usbnet_host_probe_matches_stp_agent_priv_constants_and_chain_names():
    """Contract parity: usbnet_host_probe bridge/chain constants MUST match stp_agent_priv.py exactly."""
    from backend.agent import stp_agent_priv
    from backend.services import usbnet_host_probe as probe

    assert probe._EGRESS_DEFAULT_BRIDGE == stp_agent_priv.USBNET_EGRESS_BRIDGE_NAME
    assert probe._EGRESS_CHAIN_SUFFIX == stp_agent_priv.USBNET_EGRESS_CHAIN_SUFFIX

    for egress in stp_agent_priv.USBNET_ALLOWED_EGRESS_CHOICES:
        chain_names = stp_agent_priv._usbnet_chain_names(egress)
        assert len(chain_names) == 3
        for cname in chain_names:
            match = probe._IPTABLES_CHAIN_RE.search(f"-N {cname}")
            assert match is not None, f"probe regex failed to match real chain {cname}"
            assert match.group(1) == cname
            assert probe._SUFFIX_TO_EGRESS.get(match.group(2)) == egress


def test_host_capabilities_egress_profile_schema_matches_stp_agent_priv():
    """Contract parity: host_capabilities profile validation keys/bridges MUST match stp_agent_priv.py."""
    from backend.agent import stp_agent_priv
    from backend.services import host_capabilities as hc_mod

    assert hc_mod._USBNET_PROFILE_KEYS == stp_agent_priv.USBNET_PROFILE_KEYS
    assert hc_mod._USBNET_EGRESS_BRIDGE_NAME == stp_agent_priv.USBNET_EGRESS_BRIDGE_NAME
    assert hc_mod._VALID_EGRESSES == frozenset(stp_agent_priv.USBNET_ALLOWED_EGRESS_CHOICES)

    # Valid profile accepted & normalized identically
    valid = {
        "direct": {
            "bridge": "br-stpusb-dir",
            "subnet_cidr": "10.200.0.0/22",
            "upstream_dns": ["223.5.5.5", "223.6.6.6", "223.5.5.5"],
            "uplink_iface": "eth0",
            "local_dns_forward": False,
            "vpn_gateway_ips": [],
        }
    }
    norm = hc_mod._normalize_egress_profiles(valid, allowed_egresses=["direct"], require_allowed_coverage=True)
    assert norm["direct"]["upstream_dns"] == ["223.5.5.5", "223.6.6.6"]
    assert norm["direct"]["bridge"] == "br-stpusb-dir"

    # Every invalid shape that stp_agent_priv rejects MUST be rejected upfront with 422 INVALID_EGRESS_PROFILES
    invalid_cases = [
        {},
        {"direct": {"dns_servers": ["223.5.5.5"]}},  # A7 real defect: unknown key dns_servers
        {"bogus": valid["direct"]},
        {"direct": {**valid["direct"], "bridge": "br-stpusb-vpn"}},
        {"direct": {**valid["direct"], "subnet_cidr": "8.8.8.0/24"}},  # non-private CIDR
        {"direct": {**valid["direct"], "subnet_cidr": "10.200.0.1/22"}},  # host bits set
        {"direct": {**valid["direct"], "subnet_cidr": "10.200.0.0/30"}},  # prefix > 29
        {"direct": {**valid["direct"], "upstream_dns": []}},
        {"direct": {**valid["direct"], "upstream_dns": ["127.0.0.1"]}},  # loopback DNS
        {"direct": {**valid["direct"], "uplink_iface": "br-bad"}},
        {"direct": {**valid["direct"], "local_dns_forward": "false"}},  # non-bool
        {"direct": {**valid["direct"], "vpn_gateway_ips": ["169.254.1.1"]}},  # link-local
        {"direct": {**valid["direct"], 123: "non_string_key"}},  # non-string key must raise 422, not TypeError
    ]
    for bad in invalid_cases:
        with pytest.raises(CapabilityServiceError) as exc_info:
            hc_mod._normalize_egress_profiles(bad, allowed_egresses=["direct"], require_allowed_coverage=True)
        assert exc_info.value.status_code == 422
        assert exc_info.value.code == "INVALID_EGRESS_PROFILES"

    # Missing coverage for an allowed egress rejected when require_allowed_coverage=True
    with pytest.raises(CapabilityServiceError) as exc_cov:
        hc_mod._normalize_egress_profiles(
            valid, allowed_egresses=["direct", "vpn"], require_allowed_coverage=True
        )
    assert exc_cov.value.status_code == 422
    assert exc_cov.value.code == "INVALID_EGRESS_PROFILES"

    # Omitted/empty egress_profiles defaults ONLY to "direct", so allowed_egresses containing "vpn" MUST fail 422
    for empty_raw in (None, {}):
        with pytest.raises(CapabilityServiceError) as exc_vpn:
            hc_mod._resolve_effective_egress_profiles(
                empty_raw,
                allowed_egresses=["direct", "vpn"],
                require_allowed_coverage=True,
            )
        assert exc_vpn.value.status_code == 422
        assert exc_vpn.value.code == "INVALID_EGRESS_PROFILES"
        assert "vpn" in exc_vpn.value.message


def test_prepare_capability_converge_rejects_corrupted_db_egress_profiles(monkeypatch):
    """Defense-in-depth: bad or vpn-missing egress_profiles in DB or rollback snapshot cannot reach /etc/stp-usbnet.conf."""
    from backend.services import host_capabilities as hc_mod

    host = Host(
        id="h-bad-prof",
        hostname="h-bad-prof",
        ip="192.0.2.85",
        ssh_port=22,
        ssh_user="android",
        ssh_auth_type="key",
        ssh_key_path="/tmp/fake.key",
        agent_capabilities=["usb_net"],
    )
    active_policies = [
        SimpleNamespace(
            capability_id="usb_net",
            target_state="enabled",
            allowed_usb_ports=["1-1.2"],
            allowed_egresses=["direct"],
            usbnet_max_devices=4,
            egress_profiles={"direct": {"dns_servers": ["223.5.5.5"]}},
        )
    ]

    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    monkeypatch.setenv("STP_USBNET_GRANT_SIGNING_KEY", priv_pem)
    reset_network_supply_settings_cache()

    class _FakeDB:
        def get(self, _model, hid):
            return host if hid == host.id else None

        def query(self, _model):
            return SimpleNamespace(filter=lambda *_a, **_k: SimpleNamespace(all=lambda: list(active_policies)))

        def close(self):
            pass

    monkeypatch.setattr(hc_mod._core_database, "SessionLocal", lambda: _FakeDB())
    monkeypatch.setattr(shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    # Case 1: converge rejects corrupted DB egress_profiles (unknown key dns_servers)
    prep = prepare_capability_converge(host.id, capabilities=["usb_net"], action="converge")
    try:
        assert prep["ok"] is False
        assert prep["code"] == "INVALID_EGRESS_PROFILES"
        assert prep["http_status"] == 422
    finally:
        if callable(prep.get("cleanup")):
            prep["cleanup"]()

    # Case 2: converge rejects allowed_egresses=["direct", "vpn"] when egress_profiles is None or {}
    for omitted in (None, {}):
        active_policies[0] = SimpleNamespace(
            capability_id="usb_net",
            target_state="enabled",
            allowed_usb_ports=["1-1.2"],
            allowed_egresses=["direct", "vpn"],
            usbnet_max_devices=4,
            egress_profiles=omitted,
        )
        prep_vpn = prepare_capability_converge(host.id, capabilities=["usb_net"], action="converge")
        try:
            assert prep_vpn["ok"] is False
            assert prep_vpn["code"] == "INVALID_EGRESS_PROFILES"
            assert prep_vpn["http_status"] == 422
            assert "vpn" in prep_vpn["message"]
        finally:
            if callable(prep_vpn.get("cleanup")):
                prep_vpn["cleanup"]()

    # Case 3 (M3 coverage): rollback rejects corrupted rollback_snapshot egress_profiles
    bad_snap = {
        "capability_id": "usb_net",
        "usbnet_enabled": True,
        "allowed_usb_ports": ["1-1.2"],
        "allowed_egresses": ["direct"],
        "usbnet_max_devices": 4,
        "egress_profiles": {"direct": {"dns_servers": ["223.5.5.5"]}},
    }
    prep_rb_bad = prepare_capability_converge(
        host.id, capabilities=["usb_net"], action="rollback", rollback_snapshot=bad_snap
    )
    try:
        assert prep_rb_bad["ok"] is False
        assert prep_rb_bad["code"] == "INVALID_EGRESS_PROFILES"
        assert prep_rb_bad["http_status"] == 422
    finally:
        if callable(prep_rb_bad.get("cleanup")):
            prep_rb_bad["cleanup"]()

    # Case 4: rollback rejects enabled snapshot with allowed_egresses=["vpn"] and omitted/empty egress_profiles
    for omitted in (None, {}):
        vpn_snap = {
            "capability_id": "usb_net",
            "usbnet_enabled": True,
            "allowed_usb_ports": ["1-1.2"],
            "allowed_egresses": ["vpn"],
            "usbnet_max_devices": 4,
            "egress_profiles": omitted,
        }
        prep_rb_vpn = prepare_capability_converge(
            host.id, capabilities=["usb_net"], action="rollback", rollback_snapshot=vpn_snap
        )
        try:
            assert prep_rb_vpn["ok"] is False
            assert prep_rb_vpn["code"] == "INVALID_EGRESS_PROFILES"
            assert prep_rb_vpn["http_status"] == 422
            assert "vpn" in prep_rb_vpn["message"]
        finally:
            if callable(prep_rb_vpn.get("cleanup")):
                prep_rb_vpn["cleanup"]()


def test_start_capability_runconsole_restores_in_progress_stage_on_start_failure(
    db_session, monkeypatch, tmp_path: Path
):
    """#4606-2: RunConsole.start 失败必须回退 convergence_stage，不滞留 in_progress。"""
    from backend.models.host import HostCapabilityPolicy
    from backend.services import host_capabilities as hc_mod
    from backend.services.run_console import RunConsoleError

    host = Host(
        id="h-t1-5b-stage-rb",
        hostname="h-t1-5b-stage-rb",
        name="t1-5b-stage-rb",
        ip="192.0.2.88",
        status="ONLINE",
        last_heartbeat=datetime.now(timezone.utc),
        agent_capabilities=[],
    )
    db_session.add(host)
    db_session.add(
        HostCapabilityPolicy(
            host_id=host.id,
            capability_id="flash",
            target_state="enabled",
            policy_version=2,
            convergence_stage="pending_verify",
            last_error="previous_error",
            updated_by="alice",
        )
    )
    db_session.commit()

    class _FailingConsole:
        def start(self, **_kwargs):
            raise RunConsoleError("spawn failed")

    monkeypatch.setattr(hc_mod.RunConsole, "instance", classmethod(lambda cls: _FailingConsole()))

    cleaned: list[bool] = []

    def fake_prepare(host_id, **_kwargs):
        return {
            "ok": True,
            "host_id": host_id,
            "ip": host.ip,
            "cmd": ["true"],
            "env": {},
            "cwd": str(tmp_path),
            "cleanup": lambda: cleaned.append(True),
            "cmd_line": "true",
        }

    result = hc_mod.start_capability_runconsole(
        host.id,
        capabilities=["flash"],
        prepare_fn=fake_prepare,
    )
    assert result == {"ok": False, "code": "RUN_CONSOLE_ERROR", "message": "spawn failed"}
    assert cleaned == [True]
    db_session.expire_all()
    row = (
        db_session.query(HostCapabilityPolicy)
        .filter_by(host_id=host.id, capability_id="flash")
        .one()
    )
    assert row.convergence_stage == "pending_verify"
    assert row.last_error == "previous_error"
    assert row.rollback_snapshot is None

    # 新插入行在启动失败后删除，避免留下 in_progress 孤儿
    host2 = Host(
        id="h-t1-5b-stage-rb-new",
        hostname="h-t1-5b-stage-rb-new",
        name="t1-5b-stage-rb-new",
        ip="192.0.2.89",
        status="ONLINE",
        last_heartbeat=datetime.now(timezone.utc),
        agent_capabilities=[],
    )
    db_session.add(host2)
    db_session.commit()
    result2 = hc_mod.start_capability_runconsole(
        host2.id,
        capabilities=["flash"],
        prepare_fn=fake_prepare,
    )
    assert result2["code"] == "RUN_CONSOLE_ERROR"
    db_session.expire_all()
    assert (
        db_session.query(HostCapabilityPolicy)
        .filter_by(host_id=host2.id)
        .all()
        == []
    )


def test_b17_u1_backfill_rollback_fails_closed_and_disabled_rollback_succeeds(
    db_session, monkeypatch
):
    """#4606-4 (DB): 历史 B17-U1 回填主机回滚拒绝空 allowed_usb_ports；disabled 回滚正常放行。"""
    from backend.models.host import HostCapabilityPolicy
    from backend.services import host_capabilities as hc_mod

    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    monkeypatch.setenv("STP_USBNET_GRANT_SIGNING_KEY", priv_pem)
    reset_network_supply_settings_cache()

    host = Host(
        id="h-4606-legacy-backfill",
        hostname="h-4606-legacy-backfill",
        name="h-4606-legacy-backfill",
        ip="192.0.2.91",
        ssh_port=22,
        ssh_user="android",
        ssh_auth_type="key",
        ssh_key_path="/tmp/fake.key",
        status="ONLINE",
        last_heartbeat=datetime.now(timezone.utc),
        agent_capabilities=["usb_net"],
    )
    db_session.add(host)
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
    db_session.add(legacy_policy)
    db_session.commit()

    monkeypatch.setattr(shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    monkeypatch.setattr(
        hc_mod,
        "resolve_host_ssh_credentials",
        lambda *_a, **_k: (
            SimpleNamespace(user="android", password=None, key_path="/tmp/fake.key", known_hosts_path=""),
            False,
        ),
    )

    try:
        snap = capture_rollback_snapshot(host, legacy_policy)
        assert snap["usbnet_enabled"] is True
        assert snap["allowed_usb_ports"] == []

        prep = prepare_capability_converge(
            host.id,
            capabilities=["usb_net"],
            action="rollback",
            rollback_snapshot=snap,
        )
        assert prep["ok"] is False
        assert prep["code"] == "MISSING_POLICY"
        assert prep["http_status"] == 422
        assert prep["missing_items"] == ["allowed_usb_ports"]

        disabled_snap = dict(snap, usbnet_enabled=False, allowed_usb_ports=[])
        prep_disabled = prepare_capability_converge(
            host.id,
            capabilities=["usb_net"],
            action="rollback",
            rollback_snapshot=disabled_snap,
        )
        assert prep_disabled["ok"] is True, prep_disabled
        try:
            ev_arg = next(a for a in prep_disabled["cmd"] if a.startswith("@"))[1:]
            ev = json.loads(Path(ev_arg).read_text(encoding="utf-8"))
            assert ev["agent_usbnet_enabled"] is False
            assert ev["agent_usbnet_allowed_usb_ports"] == []
            assert ev["agent_usbnet_env_value"] == "false"
        finally:
            prep_disabled["cleanup"]()
    finally:
        reset_network_supply_settings_cache()


def test_enabled_a_to_enabled_b_converge_rollback_restores_a_and_previous_digest(
    db_session, monkeypatch
):
    """#4606-4 (DB): enabled(A) → PUT enabled(B) → converge → rollback 恢复 A 并回写 previous_digest。"""
    from backend.models.host import HostCapabilityPolicy
    from backend.services import host_capabilities as hc_mod

    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    monkeypatch.setenv("STP_USBNET_GRANT_SIGNING_KEY", priv_pem)
    reset_network_supply_settings_cache()

    host = Host(
        id="h-4606-a-to-b-db",
        hostname="h-4606-a-to-b-db",
        name="h-4606-a-to-b-db",
        ip="192.0.2.92",
        ssh_port=22,
        ssh_user="android",
        ssh_auth_type="key",
        ssh_key_path="/tmp/fake.key",
        status="ONLINE",
        last_heartbeat=datetime.now(timezone.utc),
        agent_capabilities=[],
    )
    db_session.add(host)
    db_session.commit()

    monkeypatch.setattr(shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    monkeypatch.setattr(
        hc_mod,
        "resolve_host_ssh_credentials",
        lambda *_a, **_k: (
            SimpleNamespace(user="android", password=None, key_path="/tmp/fake.key", known_hosts_path=""),
            False,
        ),
    )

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
            "subnet_cidr": "10.202.0.0/22",
            "upstream_dns": ["114.114.114.114"],
            "uplink_iface": "eth0",
            "local_dns_forward": False,
            "vpn_gateway_ips": [],
        }
    }

    try:
        # 1) Configure & converge enabled(A)
        hc_mod.upsert_host_capability_policy(
            db_session,
            host,
            "usb_net",
            target_state="enabled",
            allowed_usb_ports=["1-1.1"],
            allowed_egresses=["direct"],
            usbnet_max_devices=4,
            egress_profiles=profile_a,
            updated_by="admin",
        )
        hc_mod._mark_policies_in_progress(
            db_session,
            host,
            capabilities=["usb_net"],
            action="converge",
            initiated_by="admin",
        )
        hc_mod._persist_capability_run_outcome(
            host.id,
            capabilities=["usb_net"],
            action="converge",
            run=SimpleNamespace(status="SUCCESS", exit_code=0, run_id=None),
            initiated_by="admin",
        )
        db_session.expire_all()
        host = db_session.get(Host, host.id)
        host.agent_capabilities = ["usb_net"]
        hc_mod.sync_host_capabilities_from_heartbeat(
            db_session,
            host,
            reported_capabilities=["usb_net"],
            now=datetime.now(timezone.utc) + timedelta(seconds=1),
            instance_id="inst-a",
            reported_max_devices=4,
        )
        db_session.commit()

        pol_a = (
            db_session.query(HostCapabilityPolicy)
            .filter_by(host_id=host.id, capability_id="usb_net")
            .one()
        )
        assert pol_a.convergence_stage == "ready"
        digest_a = pol_a.current_digest
        assert digest_a and digest_a == pol_a.target_digest

        # 2) PUT enabled(B) captures pre-change snapshot A before overwriting policy.*
        hc_mod.upsert_host_capability_policy(
            db_session,
            host,
            "usb_net",
            target_state="enabled",
            allowed_usb_ports=["1-1.2", "1-1.3"],
            allowed_egresses=["direct"],
            usbnet_max_devices=12,
            egress_profiles=profile_b,
            updated_by="admin",
        )
        db_session.expire_all()
        pol_put_b = (
            db_session.query(HostCapabilityPolicy)
            .filter_by(host_id=host.id, capability_id="usb_net")
            .one()
        )
        assert pol_put_b.rollback_snapshot["usbnet_enabled"] is True
        assert pol_put_b.rollback_snapshot["allowed_usb_ports"] == ["1-1.1"]
        assert pol_put_b.rollback_snapshot["usbnet_max_devices"] == 4
        assert pol_put_b.rollback_snapshot["previous_digest"] == digest_a

        # 3) converge(B) preserves snapshot A instead of overwriting with B
        host = db_session.get(Host, host.id)
        hc_mod._mark_policies_in_progress(
            db_session,
            host,
            capabilities=["usb_net"],
            action="converge",
            initiated_by="admin",
        )
        db_session.expire_all()
        pol_conv_b = (
            db_session.query(HostCapabilityPolicy)
            .filter_by(host_id=host.id, capability_id="usb_net")
            .one()
        )
        assert pol_conv_b.rollback_snapshot["allowed_usb_ports"] == ["1-1.1"]
        assert pol_conv_b.rollback_snapshot["previous_digest"] == digest_a

        hc_mod._persist_capability_run_outcome(
            host.id,
            capabilities=["usb_net"],
            action="converge",
            run=SimpleNamespace(status="SUCCESS", exit_code=0, run_id=None),
            initiated_by="admin",
        )
        db_session.expire_all()
        host = db_session.get(Host, host.id)
        hc_mod.sync_host_capabilities_from_heartbeat(
            db_session,
            host,
            reported_capabilities=["usb_net"],
            now=datetime.now(timezone.utc) + timedelta(seconds=2),
            instance_id="inst-b",
            reported_max_devices=12,
        )
        db_session.commit()

        pol_ready_b = (
            db_session.query(HostCapabilityPolicy)
            .filter_by(host_id=host.id, capability_id="usb_net")
            .one()
        )
        assert pol_ready_b.convergence_stage == "ready"
        assert pol_ready_b.current_digest == pol_ready_b.target_digest
        assert pol_ready_b.current_digest != digest_a

        # 4) rollback prepares A (not B) and callback writes current_digest = previous_digest (digest_a)
        prep_rb = prepare_capability_converge(
            host.id,
            capabilities=["usb_net"],
            action="rollback",
            rollback_snapshot=pol_ready_b.rollback_snapshot,
        )
        assert prep_rb["ok"] is True, prep_rb
        try:
            ev_arg = next(a for a in prep_rb["cmd"] if a.startswith("@"))[1:]
            ev = json.loads(Path(ev_arg).read_text(encoding="utf-8"))
            assert ev["agent_usbnet_enabled"] is True
            assert ev["agent_usbnet_allowed_usb_ports"] == ["1-1.1"]
            assert ev["agent_usbnet_max_devices"] == 4
            assert ev["agent_usbnet_egress_profiles"]["direct"]["upstream_dns"] == ["223.5.5.5"]
        finally:
            prep_rb["cleanup"]()

        hc_mod._persist_capability_run_outcome(
            host.id,
            capabilities=["usb_net"],
            action="rollback",
            run=SimpleNamespace(status="SUCCESS", exit_code=0, run_id=None),
            initiated_by="admin",
        )
        db_session.expire_all()
        pol_after_rb = (
            db_session.query(HostCapabilityPolicy)
            .filter_by(host_id=host.id, capability_id="usb_net")
            .one()
        )
        assert pol_after_rb.current_digest == digest_a
        assert pol_after_rb.current_digest != pol_after_rb.rollback_snapshot_digest
        assert pol_after_rb.target_digest == digest_a
        assert pol_after_rb.allowed_usb_ports == ["1-1.1"]
        assert pol_after_rb.usbnet_max_devices == 4
        assert pol_after_rb.convergence_stage == "pending_verify"

        # 5) Heartbeat confirms rollback back to A -> ready
        host = db_session.get(Host, host.id)
        hc_mod.sync_host_capabilities_from_heartbeat(
            db_session,
            host,
            reported_capabilities=["usb_net"],
            now=datetime.now(timezone.utc) + timedelta(seconds=3),
            instance_id="inst-rb-a",
            reported_max_devices=4,
        )
        db_session.commit()
        db_session.expire_all()
        pol_final = (
            db_session.query(HostCapabilityPolicy)
            .filter_by(host_id=host.id, capability_id="usb_net")
            .one()
        )
        assert pol_final.convergence_stage == "ready"
        assert pol_final.current_digest == digest_a
        assert pol_final.target_digest == digest_a
    finally:
        reset_network_supply_settings_cache()
