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


def _extract_playbook_residual_python() -> str:
    """Parse tools/ansible/playbooks/converge_host_capabilities.yml and return the exact embedded residual-check script."""
    plays = yaml.safe_load(
        (REPO_ROOT / "tools/ansible/playbooks/converge_host_capabilities.yml").read_text(
            encoding="utf-8"
        )
    )
    tasks = plays[0]["tasks"]
    target = next(
        t for t in tasks if "Read-only residual check before usb_net" in t.get("name", "")
    )
    shell_body = target["ansible.builtin.shell"]
    marker = "python3 - <<'PY'\n"
    start = shell_body.index(marker) + len(marker)
    end = shell_body.rindex("\nPY")
    return shell_body[start:end]


def _make_fake_bin_dir(tmp_path: Path) -> Path:
    fake_bin_dir = tmp_path / "fake_bin"
    fake_bin_dir.mkdir(exist_ok=True)
    fake_sudo = fake_bin_dir / "sudo"
    fake_sudo.write_text("#!/bin/sh\nshift\nexec \"$@\"\n", encoding="utf-8")
    fake_sudo.chmod(0o755)
    fake_ip = fake_bin_dir / "ip"
    fake_ip.write_text("#!/bin/sh\necho '1: lo: <LOOPBACK,UP>'\nexit 0\n", encoding="utf-8")
    fake_ip.chmod(0o755)
    return fake_bin_dir


def test_playbook_usbnet_residual_check_subprocess_all_branches(tmp_path: Path):
    """Execute the exact embedded Python script from converge_host_capabilities.yml across all R1-R3 branches."""
    raw_script = _extract_playbook_residual_python()
    for literal in (
        '{{ agent_install_dir | default(\'/opt/stability-test-agent\') }}',
        '"/run/stp-agent/usbnet-sessions.json"',
        '"/run/stp-agent-priv"',
        '"/usr/local/sbin/stp-agent-priv"',
        '"/etc/stp-usbnet.conf"',
    ):
        assert literal in raw_script, f"Expected path anchor {literal} in playbook residual check"

    fake_bin_dir = _make_fake_bin_dir(tmp_path)

    def _run_playbook_check(
        case_name: str,
        *,
        priv_script: str | None = None,
        priv_path_override: Path | None = None,
        create_conf: bool = False,
        priv_run_dir_mode: str = "absent",  # absent | empty | valid_empty | active | non_dict | null_bindings | dangling_symlink | dir_symlink
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        case_dir = tmp_path / case_name
        case_dir.mkdir(parents=True, exist_ok=True)
        install_dir = case_dir / "agent"
        run_agent_ledger = case_dir / "run_agent_sessions.json"
        priv_run_dir = case_dir / "run_priv"
        usbnet_conf = case_dir / "etc_stp_usbnet.conf"

        if create_conf:
            usbnet_conf.write_text('{"usbnet_enabled": true}\n', encoding="utf-8")

        if priv_run_dir_mode == "dir_symlink":
            os.symlink(str(case_dir / "nonexistent_dir"), priv_run_dir)
        elif priv_run_dir_mode != "absent":
            priv_run_dir.mkdir()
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

        if priv_path_override is not None:
            priv_bin = priv_path_override
        else:
            priv_bin = case_dir / "fake-stp-agent-priv"
            assert priv_script is not None
            priv_bin.write_text(priv_script, encoding="utf-8")
            priv_bin.chmod(0o755)

        localized = (
            raw_script.replace(
                "{{ agent_install_dir | default('/opt/stability-test-agent') }}",
                str(install_dir),
            )
            .replace('"/run/stp-agent/usbnet-sessions.json"', json.dumps(str(run_agent_ledger)))
            .replace('"/run/stp-agent-priv"', json.dumps(str(priv_run_dir)))
            .replace('"/usr/local/sbin/stp-agent-priv"', json.dumps(str(priv_bin)))
            .replace('"/etc/stp-usbnet.conf"', json.dumps(str(usbnet_conf)))
        )

        env = dict(os.environ)
        env["PATH"] = f"{fake_bin_dir}:{env.get('PATH', '/usr/bin:/bin')}"
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, "-c", localized],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    # 1) Legacy pre-B17 wrapper lacking usbnet-status -> idle (rc=0)
    r_legacy = _run_playbook_check(
        "legacy",
        priv_script=(
            "#!/bin/sh\n"
            "if [ \"$1\" = 'capabilities' ]; then printf 'apply-code\\nrestart\\n'; exit 0; fi\n"
            "echo \"stp-agent-priv: error: argument command: invalid choice: '$1'\" >&2\n"
            "exit 2\n"
        ),
    )
    assert r_legacy.returncode == 0 and "OK: usbnet idle" in r_legacy.stdout, r_legacy.stdout + r_legacy.stderr

    # 2) New wrapper + absent /etc/stp-usbnet.conf + exact missing-conf error -> idle (rc=0)
    r_missing = _run_playbook_check(
        "missing_conf",
        priv_script=(
            "#!/bin/sh\n"
            "if [ \"$1\" = 'capabilities' ]; then printf 'apply-code\\nusbnet-status\\n'; exit 0; fi\n"
            f"echo 'STP_AGENT_PRIV_ERROR: cannot open usbnet config {tmp_path / 'missing_conf' / 'etc_stp_usbnet.conf'}: [Errno 2] No such file or directory' >&2\n"
            "exit 2\n"
        ),
    )
    assert r_missing.returncode == 0 and "OK: usbnet idle" in r_missing.stdout, r_missing.stdout + r_missing.stderr

    # 3) R1 counterexample: real stp_agent_priv.py with missing STP_AGENT_PRIV_CONF -> MUST fail-closed (rc=2)
    real_priv_wrapper = tmp_path / "real_priv_runner.sh"
    real_priv_wrapper.write_text(
        f"#!/bin/sh\nexec {sys.executable} {REPO_ROOT / 'backend/agent/stp_agent_priv.py'} \"$@\"\n",
        encoding="utf-8",
    )
    real_priv_wrapper.chmod(0o755)
    r_real_missing_priv_conf = _run_playbook_check(
        "real_missing_priv_conf",
        priv_path_override=real_priv_wrapper,
        extra_env={"STP_AGENT_PRIV_CONF": str(tmp_path / "does-not-exist-priv.conf")},
    )
    assert r_real_missing_priv_conf.returncode == 2, (
        "Missing STP_AGENT_PRIV_CONF must fail-closed even when /etc/stp-usbnet.conf is absent"
    )

    # 4) R1 counterexample: generic unrelated ENOENT (e.g. sudo or unrelated file) -> MUST fail-closed (rc=2)
    r_generic_enoent = _run_playbook_check(
        "generic_enoent",
        priv_script=(
            "#!/bin/sh\n"
            "if [ \"$1\" = 'capabilities' ]; then printf 'apply-code\\nusbnet-status\\n'; exit 0; fi\n"
            "echo 'sudo: /usr/local/sbin/stp-agent-priv: No such file or directory' >&2\n"
            "exit 2\n"
        ),
    )
    assert r_generic_enoent.returncode == 2

    # 5) Conf file EXISTS + spoofed missing-conf stderr -> MUST fail-closed (rc=2)
    r_conf_exists_spoof = _run_playbook_check(
        "conf_exists_spoof",
        create_conf=True,
        priv_script=(
            "#!/bin/sh\n"
            "if [ \"$1\" = 'capabilities' ]; then printf 'apply-code\\nusbnet-status\\n'; exit 0; fi\n"
            f"echo 'STP_AGENT_PRIV_ERROR: cannot open usbnet config {tmp_path / 'conf_exists_spoof' / 'etc_stp_usbnet.conf'}: [Errno 2] No such file or directory' >&2\n"
            "exit 2\n"
        ),
    )
    assert r_conf_exists_spoof.returncode == 2

    # 6) R2 counterexamples: /run/stp-agent-priv & usbnet-bindings.json (valid empty vs active/malformed/symlink)
    disabled_priv = (
        "#!/bin/sh\n"
        "if [ \"$1\" = 'capabilities' ]; then printf 'apply-code\\nusbnet-status\\n'; exit 0; fi\n"
        "echo 'STP_USBNET_DISABLED: disabled' >&2\n"
        "exit 2\n"
    )
    assert _run_playbook_check("priv_valid_empty", priv_script=disabled_priv, priv_run_dir_mode="valid_empty").returncode == 0
    for bad_mode in ("active", "non_dict", "null_bindings", "dangling_symlink", "dir_symlink"):
        r_bad = _run_playbook_check(f"priv_{bad_mode}", priv_script=disabled_priv, priv_run_dir_mode=bad_mode)
        assert r_bad.returncode == 2, f"Playbook must fail-closed for priv_run_dir_mode={bad_mode}: {r_bad.stdout}"

    # 7) Active bindings reported by usbnet-status -> MUST fail-closed (rc=2)
    r_active_st = _run_playbook_check(
        "active_st",
        create_conf=True,
        priv_script=(
            "#!/bin/sh\n"
            "if [ \"$1\" = 'capabilities' ]; then printf 'apply-code\\nusbnet-status\\n'; exit 0; fi\n"
            "echo '{\"usbnet_enabled\": true, \"active_bindings\": [{\"serial\": \"SN-LIVE\"}]}'\n"
            "exit 0\n"
        ),
    )
    assert r_active_st.returncode == 2


def test_host_capabilities_residual_probe_subprocess_all_branches(tmp_path: Path):
    """Execute _REMOTE_USBNET_IDLE_STRUCTURED_PROBE in isolated subprocesses covering R1-R3 (root + non-root, zero host-fs skips)."""
    from backend.services.host_capabilities import _REMOTE_USBNET_IDLE_STRUCTURED_PROBE

    fake_bin_dir = _make_fake_bin_dir(tmp_path)

    def _run_probe(
        case_name: str,
        *,
        priv_script: str | None = None,
        priv_path_override: Path | None = None,
        create_conf: bool = False,
        priv_run_dir_mode: str = "absent",
        simulate_root: bool = False,
        extra_env: dict[str, str] | None = None,
    ) -> dict:
        case_dir = tmp_path / case_name
        case_dir.mkdir(parents=True, exist_ok=True)
        priv_run_dir = case_dir / "run_priv"
        usbnet_conf = case_dir / "etc_stp_usbnet.conf"

        if create_conf:
            usbnet_conf.write_text('{"usbnet_enabled": true}\n', encoding="utf-8")

        if priv_run_dir_mode == "dir_symlink":
            os.symlink(str(case_dir / "nonexistent_dir"), priv_run_dir)
        elif priv_run_dir_mode != "absent":
            priv_run_dir.mkdir()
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

        if priv_path_override is not None:
            fake_priv = priv_path_override
        else:
            fake_priv = case_dir / "fake-stp-agent-priv"
            assert priv_script is not None
            fake_priv.write_text(priv_script, encoding="utf-8")
            fake_priv.chmod(0o755)

        localized = (
            _REMOTE_USBNET_IDLE_STRUCTURED_PROBE.replace(
                '"/run/stp-agent-priv"', json.dumps(str(priv_run_dir))
            ).replace('"/etc/stp-usbnet.conf"', json.dumps(str(usbnet_conf)))
        )
        if simulate_root:
            localized = "import os as _os; _os.geteuid = lambda: 0\n" + localized

        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("STP_USB_NET_LEDGER_PATH", "STP_AGENT_STATE_DB", "AGENT_INSTALL_DIR")
        }
        env["STP_USB_NET_LEDGER_PATH"] = str(case_dir / "no-ledger.json")
        env["AGENT_INSTALL_DIR"] = str(case_dir / "agent")
        env["STP_USB_NET_PRIV_BIN"] = str(fake_priv)
        env["PATH"] = f"{fake_bin_dir}:{env.get('PATH', '/usr/bin:/bin')}"
        if extra_env:
            env.update(extra_env)
        proc = subprocess.run(
            [sys.executable, "-c", localized],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout.strip().splitlines()[-1])

    # 1) Legacy pre-B17 wrapper lacking usbnet-status -> idle (when priv_run_dir absent)
    legacy_priv = (
        "#!/bin/sh\n"
        "if [ \"$1\" = 'capabilities' ]; then printf 'apply-code\\nrestart\\nxhci-rebind\\n'; exit 0; fi\n"
        "echo \"stp-agent-priv: error: argument command: invalid choice: '$1'\" >&2\n"
        "exit 2\n"
    )
    assert _run_probe("legacy", priv_script=legacy_priv)["status"] == "idle"

    # 1b) Non-blocking: legacy wrapper whose capabilities needs sudo -n fallback -> idle
    sudo_only_caps = (
        "#!/bin/sh\n"
        "if [ \"$1\" = 'capabilities' ]; then\n"
        "  if [ -z \"${FAKE_SUDO_RAN:-}\" ]; then exit 1; fi\n"
        "  printf 'apply-code\\nrestart\\n'\n"
        "  exit 0\n"
        "fi\n"
        "exit 2\n"
    )
    fake_sudo = fake_bin_dir / "sudo"
    fake_sudo.write_text("#!/bin/sh\nshift\nFAKE_SUDO_RAN=1 exec \"$@\"\n", encoding="utf-8")
    fake_sudo.chmod(0o755)
    assert _run_probe("legacy_sudo_caps", priv_script=sudo_only_caps)["status"] == "idle"

    # 2) New wrapper + absent usbnet_conf + absent priv_run_dir + exact missing-conf error -> idle (zero host-fs skip!)
    res_missing = _run_probe(
        "missing_conf",
        priv_script=(
            "#!/bin/sh\n"
            "if [ \"$1\" = 'capabilities' ]; then printf 'apply-code\\nusbnet-status\\n'; exit 0; fi\n"
            f"echo 'STP_AGENT_PRIV_ERROR: cannot open usbnet config {tmp_path / 'missing_conf' / 'etc_stp_usbnet.conf'}: [Errno 2] No such file or directory' >&2\n"
            "exit 2\n"
        ),
    )
    assert res_missing["status"] == "idle", res_missing

    # 3) R1 counterexample: real stp_agent_priv.py with missing STP_AGENT_PRIV_CONF -> MUST fail-closed probe_failed
    real_priv_wrapper = tmp_path / "real_priv_probe_runner.sh"
    real_priv_wrapper.write_text(
        f"#!/bin/sh\nexec {sys.executable} {REPO_ROOT / 'backend/agent/stp_agent_priv.py'} \"$@\"\n",
        encoding="utf-8",
    )
    real_priv_wrapper.chmod(0o755)
    res_real_missing = _run_probe(
        "real_missing_priv_conf",
        priv_path_override=real_priv_wrapper,
        extra_env={"STP_AGENT_PRIV_CONF": str(tmp_path / "missing-priv-conf.json")},
    )
    assert res_real_missing["status"] == "probe_failed", res_real_missing

    # 4) R1 counterexample: generic unrelated ENOENT -> probe_failed
    res_generic = _run_probe(
        "generic_enoent",
        priv_script=(
            "#!/bin/sh\n"
            "if [ \"$1\" = 'capabilities' ]; then printf 'apply-code\\nusbnet-status\\n'; exit 0; fi\n"
            "echo 'sudo: /usr/local/sbin/stp-agent-priv: No such file or directory' >&2\n"
            "exit 2\n"
        ),
    )
    assert res_generic["status"] == "probe_failed", res_generic

    # 5) usbnet_conf EXISTS + spoofed missing-conf stderr -> probe_failed
    res_spoof = _run_probe(
        "conf_exists_spoof",
        create_conf=True,
        priv_script=(
            "#!/bin/sh\n"
            "if [ \"$1\" = 'capabilities' ]; then printf 'apply-code\\nusbnet-status\\n'; exit 0; fi\n"
            f"echo 'STP_AGENT_PRIV_ERROR: cannot open usbnet config {tmp_path / 'conf_exists_spoof' / 'etc_stp_usbnet.conf'}: [Errno 2] No such file or directory' >&2\n"
            "exit 2\n"
        ),
    )
    assert res_spoof["status"] == "probe_failed", res_spoof

    # 6) R2 non-root counterexample: out-of-band deleted usbnet_conf while /run/stp-agent-priv exists -> probe_failed
    res_nonroot_run_dir = _run_probe(
        "nonroot_run_dir_missing_conf",
        priv_run_dir_mode="active",
        priv_script=(
            "#!/bin/sh\n"
            "if [ \"$1\" = 'capabilities' ]; then printf 'apply-code\\nusbnet-status\\n'; exit 0; fi\n"
            f"echo 'STP_AGENT_PRIV_ERROR: cannot open usbnet config {tmp_path / 'nonroot_run_dir_missing_conf' / 'etc_stp_usbnet.conf'}: [Errno 2] No such file or directory' >&2\n"
            "exit 2\n"
        ),
    )
    assert res_nonroot_run_dir["status"] == "probe_failed", res_nonroot_run_dir
    assert res_nonroot_run_dir["reason"] == "priv_run_dir_unreadable_nonroot"

    # Non-root with legacy wrapper while /run/stp-agent-priv exists -> probe_failed
    res_nonroot_legacy = _run_probe("nonroot_legacy_run_dir", priv_script=legacy_priv, priv_run_dir_mode="empty")
    assert res_nonroot_legacy["status"] == "probe_failed"
    assert res_nonroot_legacy["reason"] == "priv_run_dir_unreadable_nonroot"

    # 7) R2 root-mode counterexamples: directly inspect /run/stp-agent-priv/usbnet-bindings.json
    disabled_priv = (
        "#!/bin/sh\n"
        "if [ \"$1\" = 'capabilities' ]; then printf 'apply-code\\nusbnet-status\\n'; exit 0; fi\n"
        "echo 'STP_USBNET_DISABLED: disabled' >&2\n"
        "exit 2\n"
    )
    assert _run_probe("root_valid_empty", priv_script=disabled_priv, priv_run_dir_mode="valid_empty", simulate_root=True)["status"] == "idle"
    res_root_active = _run_probe("root_active", priv_script=disabled_priv, priv_run_dir_mode="active", simulate_root=True)
    assert res_root_active["status"] == "residual_detected"
    assert res_root_active["residuals"] == ["priv_ledger_active_bindings:1"]
    for bad_mode in ("non_dict", "null_bindings", "dangling_symlink", "dir_symlink"):
        res_bad = _run_probe(f"root_{bad_mode}", priv_script=disabled_priv, priv_run_dir_mode=bad_mode, simulate_root=True)
        assert res_bad["status"] == "probe_failed", f"Root probe must fail-closed on {bad_mode}: {res_bad}"

    # 8) Active bindings via usbnet-status -> residual_detected; STP_USBNET_DISABLED with priv_run_dir -> idle
    res_active = _run_probe(
        "active_usbnet_status",
        create_conf=True,
        priv_script=(
            "#!/bin/sh\n"
            "if [ \"$1\" = 'capabilities' ]; then printf 'apply-code\\nusbnet-status\\n'; exit 0; fi\n"
            "echo '{\"usbnet_enabled\": true, \"active_bindings\": [{\"serial\": \"SN-LIVE\"}]}'\n"
            "exit 0\n"
        ),
    )
    assert res_active["status"] == "residual_detected", res_active
    assert res_active["residuals"] == ["priv_active_bindings:1"]
    assert _run_probe("disabled_with_run_dir", create_conf=True, priv_script=disabled_priv, priv_run_dir_mode="valid_empty")["status"] == "idle"
