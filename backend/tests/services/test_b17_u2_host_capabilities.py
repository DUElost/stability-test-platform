"""Service-level & Ansible contract tests for B17-U2 (#4392 / ADR-0071)."""

from __future__ import annotations

import json
import os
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
    resolve_control_plane_verify_pubkey,
    validate_wrapper_rollback_safety,
    verify_usbnet_host_idle_readonly,
)
from backend.services.host_updater import required_priv_wrapper_capabilities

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

    rendered_tasks = json.dumps(tasks, ensure_ascii=False)
    assert "(agent_cap_action | default('converge')) != 'rollback'" in rendered_tasks
    assert "STP_USBNET_RESIDUAL_OR_UNVERIFIED" in rendered_tasks
    assert "STP_MISSING_MANAGEMENT_CREDS: become_nopasswd_required" in rendered_tasks
    assert "/usr/local/sbin/stp-agent-priv restart" in rendered_tasks
    # B17 L2 regression (#4392): Ansible 2.19 parses pure-digit INI passwords as
    # _AnsibleTaggedInt, so | string is required before | length.
    first_when = tasks[0].get("when") or []
    assert any("ansible_become_password | default('') | string | length" in str(w) for w in first_when)
    assert any("ansible_user | default('') | string" in str(w) for w in first_when)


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


def test_virgin_host_residual_probe_handles_legacy_wrapper_missing_conf_and_stays_fail_closed(
    tmp_path: Path,
):
    """Regression: virgin hosts with legacy stp-agent-priv (no usbnet-status) or missing /etc/stp-usbnet.conf must not deadlock."""
    from backend.services.host_capabilities import _REMOTE_USBNET_IDLE_STRUCTURED_PROBE

    # 1) Playbook residual check must inspect capabilities, /run/stp-agent-priv/usbnet-bindings.json, and missing conf
    playbook = (
        REPO_ROOT / "tools/ansible/playbooks/converge_host_capabilities.yml"
    ).read_text(encoding="utf-8")
    assert '"/run/stp-agent-priv/usbnet-bindings.json"' in playbook
    assert '[priv, "capabilities"]' in playbook
    assert '"usbnet-status" not in caps' in playbook
    assert 'not os.path.lexists("/etc/stp-usbnet.conf")' in playbook

    # 2) Execute the real _REMOTE_USBNET_IDLE_STRUCTURED_PROBE script in isolated subprocesses
    fake_bin_dir = tmp_path / "bin"
    fake_bin_dir.mkdir()
    fake_sudo = fake_bin_dir / "sudo"
    fake_sudo.write_text("#!/bin/sh\nshift\nexec \"$@\"\n", encoding="utf-8")
    fake_sudo.chmod(0o755)

    # Also stub `ip` so host bridges on the test runner cannot pollute the test
    fake_ip = fake_bin_dir / "ip"
    fake_ip.write_text("#!/bin/sh\necho '1: lo: <LOOPBACK,UP>'\nexit 0\n", encoding="utf-8")
    fake_ip.chmod(0o755)

    def _run_probe(priv_script: str) -> dict:
        fake_priv = tmp_path / "fake-stp-agent-priv"
        fake_priv.write_text(priv_script, encoding="utf-8")
        fake_priv.chmod(0o755)
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("STP_USB_NET_LEDGER_PATH", "STP_AGENT_STATE_DB", "AGENT_INSTALL_DIR")
        }
        env["STP_USB_NET_LEDGER_PATH"] = str(tmp_path / "no-ledger.json")
        env["AGENT_INSTALL_DIR"] = str(tmp_path / "agent")
        env["STP_USB_NET_PRIV_BIN"] = str(fake_priv)
        env["PATH"] = f"{fake_bin_dir}:{env.get('PATH', '/usr/bin:/bin')}"
        proc = subprocess.run(
            [sys.executable, "-c", _REMOTE_USBNET_IDLE_STRUCTURED_PROBE],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout.strip().splitlines()[-1])

    # Case A: Legacy pre-B17 wrapper lacking usbnet-status (rc=2 invalid choice if called) -> idle
    res_legacy = _run_probe(
        "#!/bin/sh\n"
        "if [ \"$1\" = 'capabilities' ]; then\n"
        "  printf 'apply-code\\nrestart\\nxhci-rebind\\n'\n"
        "  exit 0\n"
        "fi\n"
        "echo \"stp-agent-priv: error: argument command: invalid choice: '$1'\" >&2\n"
        "exit 2\n"
    )
    assert res_legacy["status"] == "idle", res_legacy

    # Case B: New wrapper with usbnet-status, virgin host without /etc/stp-usbnet.conf -> idle
    if not os.path.lexists("/etc/stp-usbnet.conf"):
        res_missing_conf = _run_probe(
            "#!/bin/sh\n"
            "if [ \"$1\" = 'capabilities' ]; then\n"
            "  printf 'apply-code\\nusbnet-status\\n'\n"
            "  exit 0\n"
            "fi\n"
            "echo 'STP_AGENT_PRIV_ERROR: cannot open usbnet config /etc/stp-usbnet.conf: [Errno 2] No such file or directory' >&2\n"
            "exit 2\n"
        )
        assert res_missing_conf["status"] == "idle", res_missing_conf

    # Case C: New wrapper with unexpected error (e.g. sudo failure / broken conf) -> fail-closed probe_failed
    res_broken = _run_probe(
        "#!/bin/sh\n"
        "if [ \"$1\" = 'capabilities' ]; then\n"
        "  printf 'apply-code\\nusbnet-status\\n'\n"
        "  exit 0\n"
        "fi\n"
        "echo 'STP_AGENT_PRIV_ERROR: permission denied or invalid json' >&2\n"
        "exit 2\n"
    )
    assert res_broken["status"] == "probe_failed", res_broken

    # Case D: New wrapper reporting active_bindings -> fail-closed residual_detected
    res_active = _run_probe(
        "#!/bin/sh\n"
        "if [ \"$1\" = 'capabilities' ]; then\n"
        "  printf 'apply-code\\nusbnet-status\\n'\n"
        "  exit 0\n"
        "fi\n"
        "echo '{\"usbnet_enabled\": true, \"active_bindings\": [{\"serial\": \"SN-LIVE\"}]}'\n"
        "exit 0\n"
    )
    assert res_active["status"] == "residual_detected", res_active
    assert res_active["residuals"] == ["priv_active_bindings:1"]
