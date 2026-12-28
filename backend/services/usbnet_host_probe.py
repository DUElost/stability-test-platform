"""Canonical read-only USB-Net host state probe, safe teardown & disable verifier.

Single source of truth shared across:
- ``backend/services/host_capabilities.py`` (``verify_usbnet_host_idle_readonly``)
- ``backend/services/host_maintenance.py`` (orphan maintenance window verification)
- ``tools/ansible/playbooks/converge_host_capabilities.yml`` (precheck / teardown / verify-disabled)
- ``tools/ansible/playbooks/update_agent.yml`` (opt-in ``agent_configure_usbnet`` lifecycle guards)

IMPORTANT: This module MUST remain stdlib-only and runnable standalone via
``python3 - <args>`` or ``python3 -c <source> <args>`` on remote Linux Agent hosts
(Python 3.8+, zero third-party or ``backend.*`` imports).

Contract (ADR-0071 v1.1 / #4392 / #4212):
- Separates **device occupancy** (Agent ledger obligations, privileged
  ``active_bindings``, real kernel bridge members under ``br-stpusb-*/brif`` or
  ``master br-stpusb-*``) from **authorized warm standby host facility**
  (empty ``br-stpusb-*`` bridge + ``dnsmasq`` + ``STP_USBNET_*`` iptables chains
  on an authorized ``usbnet_enabled=true`` host).
- Zero bridge members NEVER overrides active bindings, Agent obligations, or
  corrupted/symlink ledgers.
- Missing conf, legacy wrapper, non-root unreadable ``/run/stp-agent-priv``,
  corrupted/symlink ledgers, unreadable ``brif``, unauthorized bridges, and
  disabled-host facility residuals all fail closed.
- Teardown ALWAYS invokes non-``--force`` ``stp-agent-priv usbnet-teardown``.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

ACTIVE_LEDGER_STATUSES = frozenset(
    {"RESERVED", "PROVISIONING", "ACTIVE", "RELEASING", "RELEASE_FAILED"}
)
_BRIDGE_NAME_RE = re.compile(r"^br-stpusb-[A-Za-z0-9_.-]+$")
_MASTER_BRIDGE_RE = re.compile(r"\bmaster\s+(br-stpusb-[A-Za-z0-9_.-]+)\b")
_CAP_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9_./-]*$")
_IPTABLES_CHAIN_RE = re.compile(r"\b(STP_USBNET_(?:IN|FWD|NAT)_([A-Za-z0-9_]+))\b")
_DNSMASQ_FILE_RE = re.compile(r"^dnsmasq-([a-z0-9_-]+)\.(pid|leases)$")
_EGRESS_DEFAULT_BRIDGE = {
    "direct": "br-stpusb-dir",
    "vpn": "br-stpusb-vpn",
}
_EGRESS_CHAIN_SUFFIX = {
    "direct": "DIRECT",
    "vpn": "VPN",
}
_SUFFIX_TO_EGRESS = {v: k for k, v in _EGRESS_CHAIN_SUFFIX.items()}


def _read_dotenv(env_file: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not env_file.is_file():
        return out
    try:
        for raw in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            out[key.strip()] = val.strip().strip('"').strip("'")
    except OSError:
        return {}
    return out


def _read_regular_json_nofollow(path: str, label: str) -> tuple[Optional[Any], Optional[str]]:
    """Open ``path`` strictly as a non-symlink regular file and parse JSON."""
    try:
        meta = os.lstat(path)
    except OSError as exc:
        return None, f"{label}_stat_failed:{exc}"
    if not stat.S_ISREG(meta.st_mode):
        return None, f"{label}_not_regular_file"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        return None, f"{label}_open_failed:{exc}"
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            return json.load(fh), None
    except Exception as exc:
        return None, f"{label}_unreadable:{exc}"


def _candidate_agent_ledgers(
    install_dir: str,
    run_agent_ledger: str,
) -> list[Path]:
    """Mirror ``backend/agent/usb_net_manager.py`` ledger path resolution priority."""
    env = os.environ
    explicit = (env.get("STP_USB_NET_LEDGER_PATH") or "").strip()
    if explicit:
        return [Path(explicit)]
    state_db = (env.get("STP_AGENT_STATE_DB") or "").strip()
    if state_db:
        return [Path(state_db).resolve().parent / "usbnet-sessions.json"]

    eff_install = (env.get("AGENT_INSTALL_DIR") or install_dir or "/opt/stability-test-agent").strip()
    dotenv = _read_dotenv(Path(eff_install) / ".env")
    d_explicit = (dotenv.get("STP_USB_NET_LEDGER_PATH") or "").strip()
    d_state_db = (dotenv.get("STP_AGENT_STATE_DB") or "").strip()
    if d_explicit:
        return [Path(d_explicit)]
    if d_state_db:
        return [Path(d_state_db).resolve().parent / "usbnet-sessions.json"]

    candidates: list[Path] = [Path(eff_install) / "usbnet-sessions.json"]
    if eff_install == "/opt/stability-test-agent":
        if (Path.cwd() / "backend" / "agent" / "config.py").is_file():
            candidates.append(Path.cwd() / "usbnet-sessions.json")
    candidates.append(Path(run_agent_ledger))

    seen: set[str] = set()
    uniq: list[Path] = []
    for cand in candidates:
        key = str(cand)
        if key not in seen:
            seen.add(key)
            uniq.append(cand)
    return uniq


def _resolve_priv_bin(install_dir: str, explicit_priv_bin: Optional[str]) -> str:
    if explicit_priv_bin:
        return explicit_priv_bin
    eff_install = (
        os.environ.get("AGENT_INSTALL_DIR") or install_dir or "/opt/stability-test-agent"
    ).strip()
    dotenv = _read_dotenv(Path(eff_install) / ".env")
    return (
        (os.environ.get("STP_USB_NET_PRIV_BIN") or "").strip()
        or (dotenv.get("STP_USB_NET_PRIV_BIN") or "").strip()
        or "/usr/local/sbin/stp-agent-priv"
    )


def _resolve_iptables_bin(explicit_iptables_bin: Optional[str]) -> tuple[Optional[str], bool]:
    """Return ``(path_or_none, was_explicit)``."""
    if explicit_iptables_bin is not None:
        return explicit_iptables_bin, True
    for candidate in ("/usr/sbin/iptables", "/sbin/iptables"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate, False
    found = shutil.which("iptables")
    return found, False


def _parse_capabilities_output(proc: subprocess.CompletedProcess[str]) -> Optional[set[str]]:
    """Parse ``stp-agent-priv capabilities`` output strictly as capability tokens.

    Rejects JSON or arbitrary mock output so non-capability responses fall
    through to ``usbnet-status`` rather than falsely bypassing it as legacy.
    """
    if proc.returncode != 0:
        return None
    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    if not lines:
        return None
    if not all(_CAP_TOKEN_RE.match(ln) for ln in lines):
        return None
    return set(lines)


def _inspect_kernel_bridges(
    ip_bin: str,
    net_sysfs_base: str,
) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """Inspect kernel ``br-stpusb-*`` bridges and real member interfaces."""
    try:
        ip_proc = subprocess.run(
            [ip_bin, "-o", "link", "show"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        return None, f"ip_link_exec_failed:{exc}"
    if ip_proc.returncode != 0:
        return None, f"ip_link_failed:rc={ip_proc.returncode}"

    bridges: set[str] = set()
    members_by_bridge: dict[str, set[str]] = {}

    for raw_line in (ip_proc.stdout or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        matched_this_line = False
        parts = line.split(":", 2)
        if len(parts) >= 3:
            ifname = parts[1].strip().split("@", 1)[0]
            rest = parts[2]
            if _BRIDGE_NAME_RE.match(ifname):
                bridges.add(ifname)
                members_by_bridge.setdefault(ifname, set())
                matched_this_line = True
            master_match = _MASTER_BRIDGE_RE.search(rest)
            if master_match is not None:
                master_br = master_match.group(1)
                bridges.add(master_br)
                members_by_bridge.setdefault(master_br, set()).add(ifname)
                matched_this_line = True
        if "br-stpusb-" in line and not matched_this_line:
            return None, f"unparsed_br_stpusb_link_line:{line[:120]}"

    if not os.path.isdir(net_sysfs_base):
        return None, f"net_sysfs_unavailable:{net_sysfs_base}"
    try:
        sysfs_entries = sorted(os.listdir(net_sysfs_base))
    except OSError as exc:
        return None, f"net_sysfs_unreadable:{exc}"
    for entry in sysfs_entries:
        if _BRIDGE_NAME_RE.match(entry):
            bridges.add(entry)
            members_by_bridge.setdefault(entry, set())

    for br in sorted(bridges):
        brif_dir = os.path.join(net_sysfs_base, br, "brif")
        if not os.path.isdir(brif_dir):
            return None, f"bridge_brif_unreadable:{br}"
        try:
            brif_members = sorted(os.listdir(brif_dir))
        except OSError as exc:
            return None, f"bridge_brif_list_failed:{br}:{exc}"
        for member in brif_members:
            members_by_bridge.setdefault(br, set()).add(member)

    return (
        {
            "bridges": sorted(bridges),
            "members_by_bridge": {
                br: sorted(members_by_bridge.get(br, set())) for br in sorted(bridges)
            },
        },
        None,
    )


def _scan_managed_dnsmasq_processes(proc_root: str) -> dict[str, list[int]]:
    """Find running ``dnsmasq`` processes bound to ``--interface=br-stpusb-*``."""
    found: dict[str, list[int]] = {}
    if not os.path.isdir(proc_root):
        return found
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return found
    for entry in entries:
        if not entry.isdigit():
            continue
        cmdline_path = os.path.join(proc_root, entry, "cmdline")
        try:
            with open(cmdline_path, "rb") as fh:
                raw = fh.read(4096)
        except OSError:
            continue
        if not raw:
            continue
        parts = [p.decode("utf-8", "replace") for p in raw.split(b"\x00") if p]
        if not parts or os.path.basename(parts[0]) != "dnsmasq":
            continue
        for arg in parts[1:]:
            if arg.startswith("--interface="):
                iface = arg.split("=", 1)[1].strip()
                if _BRIDGE_NAME_RE.match(iface):
                    found.setdefault(iface, []).append(int(entry))
    for iface in found:
        found[iface].sort()
    return found


def _scan_managed_iptables(
    iptables_bin: Optional[str],
    *,
    explicit: bool,
) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """Inspect filter/nat tables for ``STP_USBNET_*`` chains and jump rules (root only)."""
    if os.geteuid() != 0:
        return {"checked": False, "chains": [], "egresses": []}, None
    if not iptables_bin:
        if explicit:
            return None, "iptables_bin_missing"
        return {"checked": False, "chains": [], "egresses": []}, None
    if not (os.path.isfile(iptables_bin) and os.access(iptables_bin, os.X_OK)):
        return None, f"iptables_bin_not_executable:{iptables_bin}"

    chains: set[str] = set()
    egresses: set[str] = set()
    for table in ("filter", "nat"):
        try:
            proc = subprocess.run(
                [iptables_bin, "-w", "-t", table, "-S"],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as exc:
            return None, f"iptables_exec_failed:{table}:{exc}"
        if proc.returncode != 0:
            return None, f"iptables_inspect_failed:{table}:rc={proc.returncode}"
        for line in (proc.stdout or "").splitlines():
            for match in _IPTABLES_CHAIN_RE.finditer(line):
                chain_name = match.group(1)
                suffix = match.group(2)
                chains.add(f"{table}:{chain_name}")
                egresses.add(_SUFFIX_TO_EGRESS.get(suffix, f"unknown:{suffix}"))
    return {"checked": True, "chains": sorted(chains), "egresses": sorted(egresses)}, None


def inspect_usbnet_host_state(
    *,
    install_dir: str = "/opt/stability-test-agent",
    run_agent_ledger: str = "/run/stp-agent/usbnet-sessions.json",
    priv_run_dir: str = "/run/stp-agent-priv",
    usbnet_conf: str = "/etc/stp-usbnet.conf",
    net_sysfs_base: str = "/sys/class/net",
    proc_root: str = "/proc",
    ip_bin: str = "ip",
    priv_bin: Optional[str] = None,
    iptables_bin: Optional[str] = None,
) -> dict[str, Any]:
    """Unified read-only inspection separating occupancy from warm standby facility."""
    resolved_priv_bin = _resolve_priv_bin(install_dir, priv_bin)
    resolved_iptables, explicit_iptables = _resolve_iptables_bin(iptables_bin)

    # 1. Agent ledger obligations (fail-closed on symlink/malformed/unreadable)
    agent_obligations: list[str] = []
    for ledger_path in _candidate_agent_ledgers(install_dir, run_agent_ledger):
        ledger_str = str(ledger_path)
        if not os.path.lexists(ledger_str):
            continue
        data, err = _read_regular_json_nofollow(ledger_str, "ledger")
        if err is not None:
            return {"status": "probe_failed", "reason": err, "residuals": []}
        if not isinstance(data, dict) or not isinstance(data.get("sessions"), dict):
            return {"status": "probe_failed", "reason": "ledger_malformed", "residuals": []}
        for sid, val in data["sessions"].items():
            if not isinstance(val, dict):
                return {
                    "status": "probe_failed",
                    "reason": f"ledger_entry_malformed:{sid}",
                    "residuals": [],
                }
            st = val.get("status")
            if st in ACTIVE_LEDGER_STATUSES:
                agent_obligations.append(f"ledger_session:{sid}:{st}")

    # 2. Kernel managed bridges & real bridge members (brif + ip link master)
    bridge_info, bridge_err = _inspect_kernel_bridges(ip_bin, net_sysfs_base)
    if bridge_err is not None or bridge_info is None:
        return {"status": "probe_failed", "reason": bridge_err or "bridge_probe_failed", "residuals": []}
    kernel_bridges: list[str] = bridge_info["bridges"]
    members_by_bridge: dict[str, list[str]] = bridge_info["members_by_bridge"]

    # 3. Managed dnsmasq processes & iptables chains
    live_dnsmasq = _scan_managed_dnsmasq_processes(proc_root)
    iptables_info, ipt_err = _scan_managed_iptables(
        resolved_iptables, explicit=explicit_iptables
    )
    if ipt_err is not None or iptables_info is None:
        return {"status": "probe_failed", "reason": ipt_err or "iptables_probe_failed", "residuals": []}

    # 4. Privileged runtime directory & ledger (/run/stp-agent-priv)
    priv_ledger_path = os.path.join(priv_run_dir, "usbnet-bindings.json")
    priv_run_dir_exists = os.path.lexists(priv_run_dir)
    priv_ledger_bindings_count = 0
    priv_dnsmasq_files: list[str] = []
    if priv_run_dir_exists:
        try:
            dir_meta = os.lstat(priv_run_dir)
        except OSError as exc:
            return {
                "status": "probe_failed",
                "reason": f"priv_run_dir_stat_failed:{exc}",
                "residuals": [],
            }
        if not stat.S_ISDIR(dir_meta.st_mode):
            return {
                "status": "probe_failed",
                "reason": "priv_run_dir_not_dir",
                "residuals": [],
            }
        if os.geteuid() == 0:
            if os.path.lexists(priv_ledger_path):
                pdata, perr = _read_regular_json_nofollow(priv_ledger_path, "priv_ledger")
                if perr is not None:
                    return {"status": "probe_failed", "reason": perr, "residuals": []}
                if not isinstance(pdata, dict) or not isinstance(
                    pdata.get("active_bindings"), dict
                ):
                    return {
                        "status": "probe_failed",
                        "reason": "priv_ledger_malformed",
                        "residuals": [],
                    }
                priv_ledger_bindings_count = len(pdata["active_bindings"])
            try:
                for fname in sorted(os.listdir(priv_run_dir)):
                    if _DNSMASQ_FILE_RE.match(fname):
                        priv_dnsmasq_files.append(fname)
            except OSError as exc:
                return {
                    "status": "probe_failed",
                    "reason": f"priv_run_dir_list_failed:{exc}",
                    "residuals": [],
                }

    # 5. Privilege wrapper capabilities & usbnet-status
    conf_state = "absent"  # absent | legacy | disabled | enabled
    wrapper_caps: Optional[set[str]] = None
    status_payload: Optional[dict[str, Any]] = None
    status_active_bindings = 0
    authorized_bridges: set[str] = set()
    authorized_egresses: list[str] = []
    status_dnsmasq_running_egresses: list[str] = []

    priv_bin_available = os.path.isfile(resolved_priv_bin) and os.access(
        resolved_priv_bin, os.X_OK
    )
    if priv_bin_available:
        try:
            cap_proc = subprocess.run(
                [resolved_priv_bin, "capabilities"],
                capture_output=True,
                text=True,
                check=False,
            )
            if cap_proc.returncode != 0 and os.geteuid() != 0:
                cap_proc = subprocess.run(
                    ["sudo", "-n", resolved_priv_bin, "capabilities"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
        except OSError as exc:
            return {
                "status": "probe_failed",
                "reason": f"priv_capabilities_exec_failed:{exc}",
                "residuals": [],
            }
        wrapper_caps = _parse_capabilities_output(cap_proc)

        if wrapper_caps is not None and "usbnet-status" not in wrapper_caps:
            if os.geteuid() != 0 and priv_run_dir_exists:
                return {
                    "status": "probe_failed",
                    "reason": "priv_run_dir_unreadable_nonroot",
                    "residuals": [],
                }
            conf_state = "legacy"
        else:
            argv = (
                [resolved_priv_bin, "usbnet-status"]
                if os.geteuid() == 0
                else ["sudo", "-n", resolved_priv_bin, "usbnet-status"]
            )
            try:
                st_proc = subprocess.run(
                    argv,
                    capture_output=True,
                    text=True,
                    check=False,
                )
            except OSError as exc:
                return {
                    "status": "probe_failed",
                    "reason": f"usbnet_status_exec_failed:{exc}",
                    "residuals": [],
                }

            if st_proc.returncode == 0:
                try:
                    payload = json.loads(st_proc.stdout or "")
                except Exception as exc:
                    return {
                        "status": "probe_failed",
                        "reason": f"usbnet_status_json_error:{exc}",
                        "residuals": [],
                    }
                if not isinstance(payload, dict):
                    return {
                        "status": "probe_failed",
                        "reason": "usbnet_status_not_dict",
                        "residuals": [],
                    }
                if "usbnet_enabled" in payload and payload.get("usbnet_enabled") is not True:
                    return {
                        "status": "probe_failed",
                        "reason": "usbnet_status_not_enabled",
                        "residuals": [],
                    }
                bindings = payload.get("active_bindings")
                if not isinstance(bindings, list):
                    return {
                        "status": "probe_failed",
                        "reason": "usbnet_status_missing_bindings_field",
                        "residuals": [],
                    }
                managed_bridges = payload.get("managed_bridges")
                if managed_bridges is not None and not isinstance(managed_bridges, dict):
                    return {
                        "status": "probe_failed",
                        "reason": "usbnet_status_malformed_managed_bridges",
                        "residuals": [],
                    }
                status_payload = payload
                status_active_bindings = len(bindings)
                conf_state = "enabled"
                if isinstance(managed_bridges, dict):
                    for egress, info in managed_bridges.items():
                        if isinstance(egress, str):
                            authorized_egresses.append(egress)
                        if isinstance(info, dict) and isinstance(info.get("bridge"), str):
                            authorized_bridges.add(info["bridge"])
                if not authorized_egresses and isinstance(payload.get("allowed_egresses"), list):
                    authorized_egresses = [
                        str(e) for e in payload["allowed_egresses"] if isinstance(e, str)
                    ]
                dm_map = payload.get("dnsmasq")
                if isinstance(dm_map, dict):
                    for egress, dm in dm_map.items():
                        if isinstance(dm, dict) and dm.get("running"):
                            status_dnsmasq_running_egresses.append(str(egress))
            else:
                combined = f"{st_proc.stdout or ''} {st_proc.stderr or ''}"
                missing_conf = (
                    not os.path.lexists(usbnet_conf)
                    and f"cannot open usbnet config {usbnet_conf}" in combined
                    and ("No such file or directory" in combined or "Errno 2" in combined)
                )
                if "STP_USBNET_DISABLED" in combined:
                    if os.geteuid() != 0 and priv_run_dir_exists:
                        return {
                            "status": "probe_failed",
                            "reason": "priv_run_dir_unreadable_nonroot",
                            "residuals": [],
                        }
                    if not os.path.lexists(usbnet_conf):
                        return {
                            "status": "probe_failed",
                            "reason": "usbnet_disabled_without_conf",
                            "residuals": [],
                        }
                    try:
                        conf_meta = os.lstat(usbnet_conf)
                    except OSError as exc:
                        return {
                            "status": "probe_failed",
                            "reason": f"usbnet_conf_stat_failed:{exc}",
                            "residuals": [],
                        }
                    if not stat.S_ISREG(conf_meta.st_mode):
                        return {
                            "status": "probe_failed",
                            "reason": "usbnet_conf_not_regular_file",
                            "residuals": [],
                        }
                    conf_state = "disabled"
                elif missing_conf:
                    if os.geteuid() != 0 and priv_run_dir_exists:
                        return {
                            "status": "probe_failed",
                            "reason": "priv_run_dir_unreadable_nonroot",
                            "residuals": [],
                        }
                    conf_state = "absent"
                else:
                    return {
                        "status": "probe_failed",
                        "reason": f"usbnet_status_rc={st_proc.returncode}",
                        "residuals": [],
                    }
    else:
        if os.geteuid() != 0 and priv_run_dir_exists:
            return {
                "status": "probe_failed",
                "reason": "priv_run_dir_unreadable_nonroot",
                "residuals": [],
            }
        conf_state = "absent"

    # 6. Separate device occupancy from authorized warm standby facility
    residuals: list[str] = []
    residuals.extend(agent_obligations)
    if priv_ledger_bindings_count > 0:
        residuals.append(f"priv_ledger_active_bindings:{priv_ledger_bindings_count}")
    if status_active_bindings > 0:
        residuals.append(f"priv_active_bindings:{status_active_bindings}")

    for br in kernel_bridges:
        for member in members_by_bridge.get(br, []):
            residuals.append(f"bridge_member:{br}:{member}")

    standby_bridges: list[str] = []
    standby_egresses_set: set[str] = set()

    if conf_state == "enabled":
        bridge_to_egress: dict[str, str] = {}
        if isinstance(status_payload, dict) and isinstance(
            status_payload.get("managed_bridges"), dict
        ):
            for eg, info in status_payload["managed_bridges"].items():
                if isinstance(info, dict) and isinstance(info.get("bridge"), str):
                    bridge_to_egress[info["bridge"]] = str(eg)

        for br in kernel_bridges:
            if br not in authorized_bridges:
                residuals.append(f"unauthorized_bridge:{br}")
            elif not members_by_bridge.get(br):
                standby_bridges.append(br)
                eg = bridge_to_egress.get(br)
                if eg:
                    standby_egresses_set.add(eg)

        for br in sorted(live_dnsmasq):
            if br not in authorized_bridges:
                residuals.append(f"unauthorized_dnsmasq:{br}")
            else:
                eg = bridge_to_egress.get(br)
                if eg:
                    standby_egresses_set.add(eg)
        for eg in status_dnsmasq_running_egresses:
            standby_egresses_set.add(eg)
        for fname in priv_dnsmasq_files:
            m = _DNSMASQ_FILE_RE.match(fname)
            if m:
                eg = m.group(1)
                if eg in authorized_egresses:
                    standby_egresses_set.add(eg)
                else:
                    residuals.append(f"unauthorized_dnsmasq_file:{fname}")
        for eg in iptables_info["egresses"]:
            if eg in authorized_egresses:
                standby_egresses_set.add(eg)
            else:
                residuals.append(f"unauthorized_iptables:{eg}")
    else:
        # Host is disabled, absent, or legacy: ANY managed bridge/dnsmasq/iptables is a residual!
        for br in kernel_bridges:
            residuals.append(f"orphan_bridge:{br}")
        for br, pids in sorted(live_dnsmasq.items()):
            residuals.append(f"orphan_dnsmasq:{br}:pids={','.join(str(p) for p in pids)}")
        for fname in priv_dnsmasq_files:
            residuals.append(f"orphan_dnsmasq_file:{fname}")
        for chain in iptables_info["chains"]:
            residuals.append(f"orphan_iptables:{chain}")

    standby_egresses = sorted(standby_egresses_set)
    has_standby_facility = bool(
        standby_bridges
        or standby_egresses
        or live_dnsmasq
        or status_dnsmasq_running_egresses
        or priv_dnsmasq_files
        or iptables_info["chains"]
    )

    if conf_state == "enabled":
        facility_state = "enabled_standby" if has_standby_facility else "enabled_clean"
    elif conf_state == "disabled":
        facility_state = "disabled_clean" if not residuals else "disabled_residual"
    elif conf_state == "legacy":
        facility_state = "legacy_clean" if not residuals else "legacy_residual"
    else:
        facility_state = "absent" if not residuals else "orphan_residual"

    facts = {
        "conf_state": conf_state,
        "kernel_bridges": kernel_bridges,
        "bridge_members": {k: v for k, v in members_by_bridge.items() if v},
        "live_dnsmasq": live_dnsmasq,
        "status_dnsmasq_running_egresses": sorted(set(status_dnsmasq_running_egresses)),
        "priv_dnsmasq_files": priv_dnsmasq_files,
        "iptables_checked": iptables_info["checked"],
        "iptables_chains": iptables_info["chains"],
        "authorized_egresses": sorted(set(authorized_egresses)),
        "authorized_bridges": sorted(authorized_bridges),
        "wrapper_capabilities": sorted(wrapper_caps) if wrapper_caps is not None else None,
    }

    if residuals:
        return {
            "status": "residual_detected",
            "reason": "residual_usbnet_state",
            "residuals": residuals,
            "facility_state": facility_state,
            "standby_bridges": standby_bridges,
            "standby_egresses": standby_egresses,
            "facts": facts,
        }

    reason = (
        "verified_idle_with_standby_facility"
        if facility_state == "enabled_standby"
        else "verified_idle"
    )
    return {
        "status": "idle",
        "reason": reason,
        "residuals": [],
        "facility_state": facility_state,
        "standby_bridges": standby_bridges,
        "standby_egresses": standby_egresses,
        "facts": facts,
    }


def _normalize_egress_profile(egress: str, raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, Any] = {}
    for key, val in raw.items():
        if key == "upstream_dns" and isinstance(val, list):
            out[key] = [str(item).strip() for item in val]
        elif key == "vpn_gateway_ips" and isinstance(val, list):
            out[key] = [str(item).strip() for item in val]
        elif key == "local_dns_forward":
            out[key] = bool(val)
        elif key == "uplink_iface":
            out[key] = str(val).strip() if val is not None and str(val).strip() else None
        else:
            out[key] = val
    out.setdefault("bridge", _EGRESS_DEFAULT_BRIDGE.get(egress, ""))
    out.setdefault("uplink_iface", None)
    out.setdefault("local_dns_forward", False)
    out.setdefault("vpn_gateway_ips", [])
    return out


def _egress_has_facility(egress: str, current_profiles: Mapping[str, Any], facts: Mapping[str, Any]) -> bool:
    prof = current_profiles.get(egress)
    bridge = (
        prof.get("bridge")
        if isinstance(prof, Mapping) and isinstance(prof.get("bridge"), str)
        else _EGRESS_DEFAULT_BRIDGE.get(egress, "")
    )
    if bridge and bridge in (facts.get("kernel_bridges") or []):
        return True
    if bridge and bridge in (facts.get("live_dnsmasq") or {}):
        return True
    if egress in (facts.get("status_dnsmasq_running_egresses") or []):
        return True
    for fname in facts.get("priv_dnsmasq_files") or []:
        if fname in (f"dnsmasq-{egress}.pid", f"dnsmasq-{egress}.leases"):
            return True
    suffix = _EGRESS_CHAIN_SUFFIX.get(egress)
    if suffix:
        marker = f"_{suffix}"
        for chain in facts.get("iptables_chains") or []:
            if chain.endswith(marker):
                return True
    return False


def teardown_usbnet_facilities_if_needed(
    *,
    target_enabled: bool,
    desired_config: Mapping[str, Any],
    install_dir: str = "/opt/stability-test-agent",
    run_agent_ledger: str = "/run/stp-agent/usbnet-sessions.json",
    priv_run_dir: str = "/run/stp-agent-priv",
    usbnet_conf: str = "/etc/stp-usbnet.conf",
    net_sysfs_base: str = "/sys/class/net",
    proc_root: str = "/proc",
    ip_bin: str = "ip",
    priv_bin: Optional[str] = None,
    iptables_bin: Optional[str] = None,
) -> tuple[int, str]:
    """Safely invoke non-``--force`` ``usbnet-teardown`` before disable/reconfigure."""
    state = inspect_usbnet_host_state(
        install_dir=install_dir,
        run_agent_ledger=run_agent_ledger,
        priv_run_dir=priv_run_dir,
        usbnet_conf=usbnet_conf,
        net_sysfs_base=net_sysfs_base,
        proc_root=proc_root,
        ip_bin=ip_bin,
        priv_bin=priv_bin,
        iptables_bin=iptables_bin,
    )
    if state["status"] != "idle":
        return (
            2,
            f"STP_USBNET_RESIDUAL_OR_UNVERIFIED: {state['reason']} residuals={state.get('residuals')}",
        )

    facts = state.get("facts") or {}
    if facts.get("conf_state") != "enabled":
        return 0, "NOOP: host usbnet not currently enabled; zero facilities to tear down"

    current_conf, conf_err = _read_regular_json_nofollow(usbnet_conf, "usbnet_conf")
    if conf_err is not None or not isinstance(current_conf, dict):
        return 2, f"STP_USBNET_TEARDOWN_FAILED: unreadable current conf ({conf_err or 'not_dict'})"

    current_egresses = [
        str(e) for e in (current_conf.get("allowed_egresses") or []) if isinstance(e, str)
    ]
    current_profiles = (
        current_conf.get("egress_profiles")
        if isinstance(current_conf.get("egress_profiles"), dict)
        else {}
    )
    desired_egresses = [
        str(e) for e in (desired_config.get("allowed_egresses") or []) if isinstance(e, str)
    ]
    desired_profiles = (
        desired_config.get("egress_profiles")
        if isinstance(desired_config.get("egress_profiles"), dict)
        else {}
    )
    if target_enabled and not desired_egresses:
        return 2, "STP_USBNET_TEARDOWN_FAILED: missing desired allowed_egresses for target_enabled=true"

    to_teardown: list[str] = []
    for egress in current_egresses:
        if not _egress_has_facility(egress, current_profiles, facts):
            continue
        if not target_enabled:
            to_teardown.append(egress)
        elif egress not in desired_egresses:
            to_teardown.append(egress)
        else:
            cur_norm = _normalize_egress_profile(egress, current_profiles.get(egress))
            des_norm = _normalize_egress_profile(egress, desired_profiles.get(egress))
            if cur_norm != des_norm:
                to_teardown.append(egress)

    if not to_teardown:
        return 0, "NOOP: no managed usbnet facility requires teardown"

    resolved_priv_bin = _resolve_priv_bin(install_dir, priv_bin)
    wrapper_caps = facts.get("wrapper_capabilities")
    if wrapper_caps is not None and "usbnet-teardown" not in wrapper_caps:
        return 2, "STP_USBNET_TEARDOWN_FAILED: privilege wrapper lacks usbnet-teardown capability"

    torn_down: list[str] = []
    for egress in to_teardown:
        # Strictly non---force so wrapper independently re-verifies zero active_bindings.
        argv = [resolved_priv_bin, "usbnet-teardown", "--egress", egress]
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, check=False)
        except OSError as exc:
            return 2, f"STP_USBNET_TEARDOWN_FAILED: egress={egress} exec_error={exc}"
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[:240]
            return (
                2,
                f"STP_USBNET_TEARDOWN_FAILED: egress={egress} rc={proc.returncode} detail={detail}",
            )
        try:
            payload = json.loads((proc.stdout or "").strip().splitlines()[-1])
        except Exception as exc:
            return 2, f"STP_USBNET_TEARDOWN_FAILED: egress={egress} bad_json={exc}"
        if not isinstance(payload, dict) or payload.get("result") != "teardown_ok":
            return 2, f"STP_USBNET_TEARDOWN_FAILED: egress={egress} unexpected_result={payload!r}"
        torn_down.append(egress)

    return 0, f"TEARDOWN_DONE: {','.join(torn_down)}"


def verify_usbnet_disabled_zero_residue(
    *,
    install_dir: str = "/opt/stability-test-agent",
    run_agent_ledger: str = "/run/stp-agent/usbnet-sessions.json",
    priv_run_dir: str = "/run/stp-agent-priv",
    usbnet_conf: str = "/etc/stp-usbnet.conf",
    net_sysfs_base: str = "/sys/class/net",
    proc_root: str = "/proc",
    ip_bin: str = "ip",
    priv_bin: Optional[str] = None,
    iptables_bin: Optional[str] = None,
) -> tuple[int, str]:
    """Post-disable/rollback readback verification ensuring zero managed residue."""
    errors: list[str] = []

    if not os.path.lexists(usbnet_conf):
        errors.append("usbnet_conf_missing")
    else:
        conf_data, conf_err = _read_regular_json_nofollow(usbnet_conf, "usbnet_conf")
        if conf_err is not None or not isinstance(conf_data, dict):
            errors.append(f"usbnet_conf_invalid:{conf_err or 'not_dict'}")
        elif conf_data.get("usbnet_enabled") is not False:
            errors.append(f"usbnet_conf_not_disabled:{conf_data.get('usbnet_enabled')!r}")

    state = inspect_usbnet_host_state(
        install_dir=install_dir,
        run_agent_ledger=run_agent_ledger,
        priv_run_dir=priv_run_dir,
        usbnet_conf=usbnet_conf,
        net_sysfs_base=net_sysfs_base,
        proc_root=proc_root,
        ip_bin=ip_bin,
        priv_bin=priv_bin,
        iptables_bin=iptables_bin,
    )
    if state["status"] != "idle":
        errors.append(
            f"state_{state['status']}:{state['reason']}:{','.join(state.get('residuals') or [])}"
        )
    else:
        facts = state.get("facts") or {}
        if facts.get("conf_state") == "enabled":
            errors.append("wrapper_still_reports_enabled")
        if facts.get("kernel_bridges"):
            errors.append(f"bridges_remaining:{','.join(facts['kernel_bridges'])}")
        if facts.get("live_dnsmasq"):
            errors.append(f"dnsmasq_remaining:{sorted(facts['live_dnsmasq'])}")
        if facts.get("priv_dnsmasq_files"):
            errors.append(f"dnsmasq_files_remaining:{','.join(facts['priv_dnsmasq_files'])}")
        if facts.get("iptables_chains"):
            errors.append(f"iptables_chains_remaining:{','.join(facts['iptables_chains'])}")

    if errors:
        return 2, f"STP_USBNET_DISABLE_VERIFY_FAILED: {'; '.join(errors)}"
    return 0, "OK: usbnet disabled zero-residue verified"


def _parse_bool_flag(raw: str) -> bool:
    val = (raw or "").strip().lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"invalid boolean value: {raw!r}")


def _decode_desired_config(raw_json: Optional[str], raw_b64: Optional[str]) -> dict[str, Any]:
    text = raw_json
    if raw_b64:
        text = base64.b64decode(raw_b64.encode("ascii")).decode("utf-8")
    if not text:
        return {}
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("desired config must be a JSON object")
    return parsed


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="STP USB-Net host managed-state probe")
    parser.add_argument(
        "--mode",
        choices=("structured", "exit-code", "precheck", "teardown-if-needed", "verify-disabled"),
        default="structured",
    )
    parser.add_argument("--install-dir", default="/opt/stability-test-agent")
    parser.add_argument("--run-agent-ledger", default="/run/stp-agent/usbnet-sessions.json")
    parser.add_argument("--priv-run-dir", default="/run/stp-agent-priv")
    parser.add_argument("--usbnet-conf", default="/etc/stp-usbnet.conf")
    parser.add_argument("--net-sysfs-base", default="/sys/class/net")
    parser.add_argument("--proc-root", default="/proc")
    parser.add_argument("--ip-bin", default="ip")
    parser.add_argument("--priv-bin", default=None)
    parser.add_argument("--iptables-bin", default=None)
    parser.add_argument("--target-enabled", default="false")
    parser.add_argument("--desired-config-json", default=None)
    parser.add_argument("--desired-config-b64", default=None)
    args = parser.parse_args(list(argv) if argv is not None else None)

    common = {
        "install_dir": args.install_dir,
        "run_agent_ledger": args.run_agent_ledger,
        "priv_run_dir": args.priv_run_dir,
        "usbnet_conf": args.usbnet_conf,
        "net_sysfs_base": args.net_sysfs_base,
        "proc_root": args.proc_root,
        "ip_bin": args.ip_bin,
        "priv_bin": args.priv_bin,
        "iptables_bin": args.iptables_bin,
    }

    if args.mode == "structured":
        result = inspect_usbnet_host_state(**common)
        sys.stdout.write(json.dumps(result, sort_keys=True) + "\n")
        return 0

    if args.mode == "exit-code":
        result = inspect_usbnet_host_state(**common)
        if result["status"] == "idle":
            return 0
        sys.stderr.write(json.dumps(result, sort_keys=True) + "\n")
        return 2

    if args.mode == "precheck":
        result = inspect_usbnet_host_state(**common)
        if result["status"] == "idle":
            sys.stdout.write(
                f"OK: usbnet idle ({result.get('facility_state')}, "
                f"standby_bridges={result.get('standby_bridges')})\n"
            )
            return 0
        sys.stdout.write(
            f"STP_USBNET_RESIDUAL_OR_UNVERIFIED: {result['status']} "
            f"{result['reason']} residuals={result.get('residuals')}\n"
        )
        return 2

    if args.mode == "teardown-if-needed":
        try:
            target_enabled = _parse_bool_flag(args.target_enabled)
            desired_cfg = _decode_desired_config(args.desired_config_json, args.desired_config_b64)
        except Exception as exc:
            sys.stdout.write(f"STP_USBNET_TEARDOWN_FAILED: invalid arguments: {exc}\n")
            return 2
        rc, msg = teardown_usbnet_facilities_if_needed(
            target_enabled=target_enabled,
            desired_config=desired_cfg,
            **common,
        )
        sys.stdout.write(msg + "\n")
        return rc

    if args.mode == "verify-disabled":
        rc, msg = verify_usbnet_disabled_zero_residue(**common)
        sys.stdout.write(msg + "\n")
        return rc

    return 2


# ── Control-plane helpers (only invoked when imported as a module) ──────────


def get_remote_usbnet_probe_source() -> str:
    """Return this module's standalone source for remote execution over SSH."""
    return Path(__file__).read_text(encoding="utf-8")


def build_remote_usbnet_probe_cmd(
    *,
    mode: str = "structured",
    extra_args: Sequence[str] = (),
) -> str:
    """Build a single shell command executing this canonical probe via ``python3 -c``."""
    source = get_remote_usbnet_probe_source()
    parts = ["python3", "-c", source, "--mode", mode, *extra_args]
    return " ".join(shlex.quote(p) for p in parts)


if __name__ == "__main__":
    sys.exit(main())
