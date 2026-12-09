"""USB-Net Agent runtime manager: host capability probe, ledger, locks & self-heal.

Implements ADR-0066 D4.5 / D5 / D6.5 & #4212 B13-U4:
- Host opt-in gate: ``usb_net`` capability is reported ONLY when
  ``STP_USB_NET_ENABLED=true`` AND ``stp-agent-priv usbnet-status`` exits 0.
- Teardown cooldown observability: extracts ``min_allowed_iat_by_egress`` from
  ``usbnet-status`` so Heartbeat & ``grant-renew`` report it to the control
  plane and Agent defers attach/self-heal while ``now <= barrier``.
- Persistent atomic ledger & per-device lock serializing teardown, self-heal,
  debt cleanup and manual release callbacks.
"""

from __future__ import annotations

import contextlib
import fcntl
import ipaddress
import json
import logging
import os
import re
import shlex
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Optional

from . import api_client
from .config import BASE_DIR
from .contracts.capabilities import capabilities_for_host, capabilities_with_usb_net
from .flash_preflight import probe_flash_host_status
from .settings import get_usb_net_settings

logger = logging.getLogger(__name__)

_SYSFS_NET_BASE = "/sys/class/net"
_SYSFS_USB_DEVICES_BASE = "/sys/bus/usb/devices"
_USB_PORT_RE = re.compile(r"^\d+-\d+(?:\.\d+)*$")
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_RNDIS_DRIVERS = frozenset({"rndis_host", "cdc_ncm"})

_DEVICE_LOCKS_GUARD = threading.Lock()
_DEVICE_LOCKS: dict[str, threading.Lock] = {}


def _default_ledger_path() -> Path:
    cfg = get_usb_net_settings()
    explicit = (cfg.stp_usb_net_ledger_path or "").strip()
    if explicit:
        return Path(explicit)
    state_db = (os.getenv("STP_AGENT_STATE_DB") or "").strip()
    if state_db:
        return Path(state_db).resolve().parent / "usbnet-sessions.json"
    if BASE_DIR:
        return Path(BASE_DIR) / "usbnet-sessions.json"
    return Path("/run/stp-agent/usbnet-sessions.json")


def _safe_serial_slug(serial: str) -> str:
    return _SAFE_NAME_RE.sub("_", serial or "unknown")


def _thread_lock_for_serial(serial: str) -> threading.Lock:
    key = serial or "unknown"
    with _DEVICE_LOCKS_GUARD:
        lock = _DEVICE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _DEVICE_LOCKS[key] = lock
        return lock


@contextlib.contextmanager
def device_usbnet_lock(serial: str, *, ledger_path: Optional[Path] = None) -> Iterator[None]:
    """Serialize all USB-Net / manual release / self-heal actions per serial.

    Combines an in-process per-serial mutex with an inter-process ``flock`` file
    lock so Agent background threads and script subprocesses never race.
    """
    tlock = _thread_lock_for_serial(serial)
    base_dir = (ledger_path or _default_ledger_path()).parent
    base_dir.mkdir(parents=True, exist_ok=True)
    lock_file = base_dir / f".usbnet-{_safe_serial_slug(serial)}.lock"
    with tlock:
        fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


class UsbNetLedger:
    """Atomic, flock-serialized local ledger for controlled ``usb_net`` sessions."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self._path = path or _default_ledger_path()

    @property
    def path(self) -> Path:
        return self._path

    @contextlib.contextmanager
    def _locked_doc(self, *, write: bool) -> Iterator[dict[str, Any]]:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self._path.with_suffix(".lock")
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            doc = self._read_raw()
            yield doc
            if write:
                self._write_raw(doc)
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _read_raw(self) -> dict[str, Any]:
        if not self._path.exists():
            return {"schema": 1, "sessions": {}}
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("usbnet_ledger_corrupt_reset path=%s", self._path)
            return {"schema": 1, "sessions": {}}
        if not isinstance(data, dict) or not isinstance(data.get("sessions"), dict):
            return {"schema": 1, "sessions": {}}
        return data

    def _write_raw(self, doc: Mapping[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".usbnet-sessions-",
            suffix=".tmp",
            dir=str(self._path.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(doc, handle, sort_keys=True, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, self._path)
        except Exception:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise

    def list_entries(self) -> list[dict[str, Any]]:
        with self._locked_doc(write=False) as doc:
            return [
                dict(val)
                for val in doc["sessions"].values()
                if isinstance(val, dict)
            ]

    def get_entry(self, session_id: int) -> Optional[dict[str, Any]]:
        with self._locked_doc(write=False) as doc:
            row = doc["sessions"].get(str(int(session_id)))
            return dict(row) if isinstance(row, dict) else None

    def get_by_serial(self, serial: str) -> list[dict[str, Any]]:
        return [row for row in self.list_entries() if row.get("serial") == serial]

    def register_provisioning(
        self,
        *,
        session_id: int,
        generation: int,
        serial: str,
        usb_devpath: str,
        egress: str = "direct",
        source: str = "job",
        job_id: Optional[int] = None,
        device_id: Optional[int] = None,
        bridge_name: str = "",
        subnet_cidr: str = "",
        usbnet_grant: str = "",
        usbnet_grant_exp: Optional[int] = None,
        disable_wifi_on_usb_net: bool = True,
        prior_wifi_on: Optional[str] = None,
        require_validated: bool = False,
    ) -> dict[str, Any]:
        """Persist controlled device obligation BEFORE mutating device USB state."""
        now = time.time()
        entry: dict[str, Any] = {
            "session_id": int(session_id),
            "generation": int(generation),
            "serial": serial,
            "device_id": device_id,
            "usb_devpath": usb_devpath,
            "egress": egress or "direct",
            "source": source,
            "job_id": job_id,
            "bridge_name": bridge_name,
            "subnet_cidr": subnet_cidr,
            "usbnet_grant": usbnet_grant,
            "usbnet_grant_exp": usbnet_grant_exp,
            "disable_wifi_on_usb_net": bool(disable_wifi_on_usb_net),
            "prior_wifi_on": prior_wifi_on,
            "require_validated": bool(require_validated),
            "assigned_ip": None,
            "status": "PROVISIONING",
            "auto_heal_enabled": True,
            "recovery_required": True,
            "consecutive_heal_failures": 0,
            "next_heal_not_before": 0.0,
            "updated_at": now,
        }
        with self._locked_doc(write=True) as doc:
            doc["sessions"][str(int(session_id))] = entry
        return dict(entry)

    def update_entry(self, session_id: int, **changes: Any) -> Optional[dict[str, Any]]:
        key = str(int(session_id))
        with self._locked_doc(write=True) as doc:
            row = doc["sessions"].get(key)
            if not isinstance(row, dict):
                return None
            row.update(changes)
            row["updated_at"] = time.time()
            return dict(row)

    def mark_releasing(
        self,
        *,
        session_id: Optional[int] = None,
        serial: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """Disable auto-heal & mark RELEASING in place (ADR-0066 D5.2)."""
        touched: list[dict[str, Any]] = []
        now = time.time()
        with self._locked_doc(write=True) as doc:
            for _key, row in doc["sessions"].items():
                if not isinstance(row, dict):
                    continue
                if session_id is not None and int(row.get("session_id", -1)) != int(session_id):
                    continue
                if serial is not None and row.get("serial") != serial:
                    continue
                row["auto_heal_enabled"] = False
                row["status"] = "RELEASING"
                row["updated_at"] = now
                touched.append(dict(row))
        return touched

    def remove_entry(self, session_id: int) -> bool:
        key = str(int(session_id))
        with self._locked_doc(write=True) as doc:
            return doc["sessions"].pop(key, None) is not None


def _priv_argv(priv_args: list[str], *, priv_bin: Optional[str] = None) -> list[str]:
    binary = priv_bin or get_usb_net_settings().stp_usb_net_priv_bin
    if os.geteuid() == 0:
        return [binary, *priv_args]
    return ["sudo", "-n", binary, *priv_args]


def run_priv_usbnet(
    priv_args: list[str],
    *,
    priv_bin: Optional[str] = None,
    timeout: int = 15,
    runner: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """Invoke ``stp-agent-priv usbnet-*`` subcommand without shell expansion."""
    argv = _priv_argv(priv_args, priv_bin=priv_bin)
    exec_fn = runner or subprocess.run
    try:
        proc = exec_fn(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if isinstance(proc, dict):
            return {
                "ok": bool(proc.get("ok", False)),
                "rc": int(proc.get("rc", 0 if proc.get("ok") else 1)),
                "stdout": str(proc.get("stdout") or ""),
                "stderr": str(proc.get("stderr") or ""),
                "data": proc.get("data"),
            }
        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        parsed: Optional[dict[str, Any]] = None
        if stdout.startswith("{"):
            try:
                loaded = json.loads(stdout)
                if isinstance(loaded, dict):
                    parsed = loaded
            except ValueError:
                parsed = None
        return {
            "ok": proc.returncode == 0,
            "rc": int(proc.returncode),
            "stdout": stdout,
            "stderr": stderr,
            "data": parsed,
        }
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "rc": 124,
            "stdout": "",
            "stderr": f"timeout after {timeout}s running {argv!r}",
            "data": None,
        }
    except OSError as exc:
        return {
            "ok": False,
            "rc": 127,
            "stdout": "",
            "stderr": str(exc),
            "data": None,
        }


def _normalize_iat_map(raw: Any) -> dict[str, int]:
    out: dict[str, int] = {}
    if not isinstance(raw, Mapping):
        return out
    for k, v in raw.items():
        if not isinstance(k, str) or not k.strip():
            continue
        if isinstance(v, bool):
            continue
        try:
            iv = int(v)
        except (TypeError, ValueError):
            continue
        if iv >= 0:
            out[k.strip()] = iv
    return out


def probe_usbnet_host_status(
    *,
    runner: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """Probe local USB-Net readiness & teardown barrier (fail-closed)."""
    cfg = get_usb_net_settings()
    if not cfg.stp_usb_net_enabled:
        return {
            "enabled": False,
            "capability": False,
            "usbnet_max_devices": None,
            "min_allowed_iat_by_egress": {},
            "active_bindings": [],
            "reason": "STP_USB_NET_ENABLED is false",
        }
    res = run_priv_usbnet(["usbnet-status"], timeout=10, runner=runner)
    data = res.get("data")
    if not res["ok"] or not isinstance(data, dict) or data.get("usbnet_enabled") is not True:
        return {
            "enabled": False,
            "capability": False,
            "usbnet_max_devices": None,
            "min_allowed_iat_by_egress": {},
            "active_bindings": [],
            "rc": res["rc"],
            "reason": res["stderr"] or res["stdout"] or "usbnet-status failed",
        }
    rev = data.get("revocation_state")
    raw_iat = rev.get("min_allowed_iat_by_egress") if isinstance(rev, Mapping) else {}
    return {
        "enabled": True,
        "capability": True,
        "host_id": data.get("host_id"),
        "usbnet_max_devices": data.get("usbnet_max_devices"),
        "allowed_egresses": list(data.get("allowed_egresses") or []),
        "allowed_usb_ports": list(data.get("allowed_usb_ports") or []),
        "managed_bridges": dict(data.get("managed_bridges") or {}),
        "active_bindings": list(data.get("active_bindings") or []),
        "min_allowed_iat_by_egress": _normalize_iat_map(raw_iat),
        "revocation_state": dict(rev) if isinstance(rev, Mapping) else {},
    }


def collect_usbnet_heartbeat_fields(
    *,
    runner: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """Return heartbeat fields derived from ``probe_usbnet_host_status``."""
    status = probe_usbnet_host_status(runner=runner)
    caps = capabilities_with_usb_net(bool(status.get("capability")))
    return {
        "capabilities": caps,
        "usbnet_max_devices": (
            status.get("usbnet_max_devices") if status.get("capability") else None
        ),
        "usbnet_min_allowed_iat_by_egress": (
            status.get("min_allowed_iat_by_egress") if status.get("capability") else None
        ),
        "status": status,
    }


def collect_host_capability_heartbeat_fields(
    *,
    usbnet_runner: Optional[Callable[..., Any]] = None,
    flash_probe: Optional[Callable[[], dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Return combined dynamic host capability heartbeat fields (``usb_net`` + ``flash``)."""
    usbnet_fields = collect_usbnet_heartbeat_fields(runner=usbnet_runner)
    flash_ready = False
    flash_status: dict[str, Any] = {}
    probe_fn = flash_probe or probe_flash_host_status
    try:
        flash_status = dict(probe_fn() or {})
        flash_ready = bool(flash_status.get("capability"))
    except Exception as exc:
        logger.debug("flash_capability_probe_failed: %s", exc)
        flash_status = {"ready": False, "capability": False, "error": str(exc)}
    usbnet_ok = bool((usbnet_fields.get("status") or {}).get("capability"))
    return {
        "capabilities": capabilities_for_host(
            usb_net_enabled=usbnet_ok,
            flash_ready=flash_ready,
        ),
        "usbnet_max_devices": usbnet_fields.get("usbnet_max_devices"),
        "usbnet_min_allowed_iat_by_egress": usbnet_fields.get("usbnet_min_allowed_iat_by_egress"),
        "status": usbnet_fields.get("status"),
        "flash_status": flash_status,
    }


def is_egress_in_cooldown(
    egress: str,
    status: Optional[Mapping[str, Any]] = None,
    *,
    now_ts: Optional[float] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> tuple[bool, int]:
    """Return ``(in_cooldown, retry_after_seconds)`` per ADR-0066 D6.3 / #4212 v1.3."""
    info = status if status is not None else probe_usbnet_host_status(runner=runner)
    barriers = _normalize_iat_map(info.get("min_allowed_iat_by_egress"))
    barrier = barriers.get(egress, 0)
    now_i = int(time.time() if now_ts is None else now_ts)
    if barrier > 0 and now_i <= barrier:
        return True, max(1, barrier - now_i + 1)
    return False, 0


def scan_usb_devpaths_by_serial(
    *,
    sysfs_usb_base: str = _SYSFS_USB_DEVICES_BASE,
) -> dict[str, str]:
    """Map USB device serial -> sysfs port ``usb_devpath`` (skipping hubs & interfaces)."""
    base = Path(sysfs_usb_base)
    if not base.is_dir():
        return {}
    mapping: dict[str, str] = {}
    try:
        entries = sorted(base.iterdir(), key=lambda p: p.name)
    except OSError:
        return {}
    for entry in entries:
        port = entry.name
        if not _USB_PORT_RE.match(port):
            continue
        try:
            dev_class = (entry / "bDeviceClass").read_text(encoding="utf-8", errors="ignore").strip()
            if dev_class == "09":
                continue
            serial = (entry / "serial").read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            continue
        if serial and serial not in mapping:
            mapping[serial] = port
    return mapping


def find_usbnet_iface_for_devpath(
    usb_devpath: str,
    *,
    sysfs_net_base: str = _SYSFS_NET_BASE,
) -> Optional[str]:
    """Find host ``rndis_host``/``cdc_ncm`` netdev whose device sysfs matches ``usb_devpath``."""
    base = Path(sysfs_net_base)
    if not base.is_dir() or not usb_devpath:
        return None
    target_segment = f"/{usb_devpath}/"
    for entry in sorted(base.iterdir()):
        if not entry.name or entry.is_file():
            continue
        dev_link = entry / "device"
        if not dev_link.exists():
            continue
        try:
            dev_real = os.path.realpath(dev_link)
            drv_real = os.path.realpath(dev_link / "driver")
        except OSError:
            continue
        if not dev_real.startswith("/sys/devices/") or dev_real.startswith("/sys/devices/virtual/"):
            continue
        drv_name = Path(drv_real).name
        if drv_name not in _RNDIS_DRIVERS:
            continue
        if f"{dev_real}/".find(target_segment) >= 0 or dev_real.endswith(f"/{usb_devpath}"):
            return entry.name
    return None


def _run_adb(
    adb_path: str,
    serial: str,
    args: list[str],
    *,
    timeout: int = 10,
) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            [adb_path or "adb", "-s", serial, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return int(proc.returncode), (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except subprocess.TimeoutExpired:
        return 124, "", f"adb timeout after {timeout}s"
    except OSError as exc:
        return 127, "", str(exc)


def _detect_mtk_platform(adb_path: str, serial: str) -> tuple[bool, str]:
    """Fail-closed MTK check (#4212 §2 Q3: non-MTK / unverified blocked)."""
    props: list[str] = []
    for key in ("ro.hardware", "ro.board.platform", "ro.product.manufacturer"):
        rc, out, _ = _run_adb(adb_path, serial, ["shell", "getprop", key], timeout=5)
        if rc == 0 and out:
            props.append(out.strip().lower())
    joined = " ".join(props)
    is_mtk = bool(re.search(r"\b(mt\d+|mtk|mediatek)\b", joined))
    return is_mtk, joined or "unknown"


def _gateway_from_cidr(subnet_cidr: str) -> str:
    if not subnet_cidr:
        return ""
    try:
        net = ipaddress.ip_network(subnet_cidr, strict=False)
        hosts = net.hosts()
        return str(next(hosts))
    except (ValueError, StopIteration):
        return ""


def _wait_for_adb_device(adb_path: str, serial: str, timeout: int) -> bool:
    deadline = time.monotonic() + max(2, timeout)
    while time.monotonic() < deadline:
        rc, out, _ = _run_adb(adb_path, serial, ["get-state"], timeout=5)
        if rc == 0 and out.strip() == "device":
            return True
        time.sleep(1.0)
    return False


def _ensure_device_usb0_name(adb_path: str, serial: str) -> bool:
    rc_usb0, _, _ = _run_adb(adb_path, serial, ["shell", "ip", "link", "show", "usb0"], timeout=5)
    if rc_usb0 == 0:
        _run_adb(adb_path, serial, ["shell", "ip", "link", "set", "usb0", "up"], timeout=5)
        return True
    rc_rndis, _, _ = _run_adb(adb_path, serial, ["shell", "ip", "link", "show", "rndis0"], timeout=5)
    if rc_rndis != 0:
        return False
    _run_adb(adb_path, serial, ["shell", "ip", "link", "set", "rndis0", "down"], timeout=5)
    rc_ren, _, _ = _run_adb(adb_path, serial, ["shell", "ip", "link", "set", "rndis0", "name", "usb0"], timeout=5)
    _run_adb(adb_path, serial, ["shell", "ip", "link", "set", "usb0", "up"], timeout=5)
    return rc_ren == 0


def _read_device_usb0_ip(adb_path: str, serial: str, subnet_cidr: str) -> Optional[str]:
    rc, out, _ = _run_adb(adb_path, serial, ["shell", "ip", "-4", "addr", "show", "dev", "usb0"], timeout=5)
    if rc != 0:
        return None
    m = re.search(r"\binet\s+(\d+\.\d+\.\d+\.\d+)/(\d+)", out)
    if not m:
        return None
    ip_str = m.group(1)
    if subnet_cidr:
        try:
            net = ipaddress.ip_network(subnet_cidr, strict=False)
            if ipaddress.ip_address(ip_str) not in net:
                return None
        except ValueError:
            pass
    return ip_str


def _extract_network_agent_blocks(conn_out: str) -> list[str]:
    """Extract individual ``NetworkAgentInfo{...}`` blocks from ``dumpsys connectivity``."""
    section = conn_out
    if "Current Networks:" in conn_out:
        section = conn_out.split("Current Networks:", 1)[1]
    blocks: list[str] = []
    marker = "NetworkAgentInfo{"
    idx = 0
    while True:
        start = section.find(marker, idx)
        if start < 0:
            break
        depth = 0
        end = -1
        for pos in range(start + len("NetworkAgentInfo"), len(section)):
            ch = section[pos]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = pos + 1
                    break
        if end < 0:
            next_start = section.find(marker, start + len(marker))
            end = next_start if next_start >= 0 else len(section)
        blocks.append(section[start:end])
        idx = end
    return blocks


def _parse_active_default_network(conn_out: str) -> dict[str, Any]:
    """Parse the active default network ID and inspect only that network's record."""
    m = re.search(r"Active default network:\s*([^\s,]+)", conn_out or "")
    raw_id = m.group(1).strip() if m else ""
    default_net_id = raw_id if raw_id.isdigit() else None
    default_record = ""
    if default_net_id is not None:
        id_pat = re.compile(rf"(?:\bnetwork\{{{re.escape(default_net_id)}\}}|\bnetId={re.escape(default_net_id)}\b)")
        for block in _extract_network_agent_blocks(conn_out or ""):
            if id_pat.search(block):
                default_record = block
                break

    transports_m = re.search(r"Transports:\s*([^\]]+)", default_record)
    transports_str = transports_m.group(1) if transports_m else ""
    is_ethernet = bool(re.search(r"\bETHERNET\b", transports_str))
    is_wifi = bool(re.search(r"\bWIFI\b", transports_str))
    iface_m = re.search(r"\bInterfaceName:\s*([A-Za-z0-9_.-]+)", default_record)
    iface = iface_m.group(1) if iface_m else None
    is_validated = bool(re.search(r"\bVALIDATED\b", default_record))
    return {
        "default_network_id": default_net_id,
        "record_found": bool(default_record),
        "is_ethernet": is_ethernet,
        "is_wifi": is_wifi,
        "interface_name": iface,
        "is_usb0": iface == "usb0",
        "is_validated": is_validated,
    }


def _is_usb0_default_network(info: Mapping[str, Any]) -> bool:
    return bool(
        info.get("default_network_id")
        and info.get("record_found")
        and info.get("is_ethernet")
        and not info.get("is_wifi")
        and info.get("is_usb0")
    )


def _verify_usb0_real_egress(
    adb_path: str,
    serial: str,
    *,
    gateway_ip: str,
    dns_host: str,
    http_url: str,
    timeout: int,
    disable_wifi_on_usb_net: bool,
    require_validated: bool,
) -> tuple[bool, dict[str, Any], Optional[str]]:
    """Verify gateway + DNS + outbound egress + default network = usb0/ETHERNET."""
    diag: dict[str, Any] = {}
    if gateway_ip:
        rc_gw, _, err_gw = _run_adb(
            adb_path, serial,
            ["shell", "ping", "-c", "1", "-W", str(max(1, min(timeout, 5))), "-I", "usb0", gateway_ip],
            timeout=timeout + 2,
        )
        diag["gateway_ping_rc"] = rc_gw
        if rc_gw != 0:
            return False, diag, f"usb0 cannot ping bridge gateway {gateway_ip}: {err_gw}"

    # Snapshot WiFi before optionally disabling it so default network switches to usb0
    rc_w, w_out, _ = _run_adb(adb_path, serial, ["shell", "settings", "get", "global", "wifi_on"], timeout=5)
    prior_wifi_on = w_out.strip() if rc_w == 0 and w_out.strip() in {"0", "1"} else None
    diag["prior_wifi_on"] = prior_wifi_on

    rc_c, conn_out, _ = _run_adb(adb_path, serial, ["shell", "dumpsys", "connectivity"], timeout=8)
    default_info = _parse_active_default_network(conn_out if rc_c == 0 else "")
    if not _is_usb0_default_network(default_info):
        if disable_wifi_on_usb_net:
            _run_adb(adb_path, serial, ["shell", "svc", "wifi", "disable"], timeout=8)
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                rc_c, conn_out, _ = _run_adb(adb_path, serial, ["shell", "dumpsys", "connectivity"], timeout=8)
                default_info = _parse_active_default_network(conn_out if rc_c == 0 else "")
                if _is_usb0_default_network(default_info):
                    break
                time.sleep(1.0)

    rc_c, conn_out, _ = _run_adb(adb_path, serial, ["shell", "dumpsys", "connectivity"], timeout=8)
    default_info = _parse_active_default_network(conn_out if rc_c == 0 else "")
    diag["default_network_id"] = default_info["default_network_id"]
    diag["default_interface"] = default_info["interface_name"]
    diag["default_validated"] = default_info["is_validated"]

    if rc_c != 0 or not _is_usb0_default_network(default_info):
        if default_info["is_wifi"]:
            return False, diag, "wifi still dominates active default network"
        return False, diag, "default network did not switch to usb0 (ETHERNET)"

    if require_validated and not default_info["is_validated"]:
        return False, diag, "usb0 network lacks VALIDATED capability (require_validated=true)"

    # Bound DNS + HTTP/TCP egress probe (must traverse usb0, not fallback NIC)
    probe_timeout = max(1, timeout)
    quoted_host = shlex.quote(dns_host)
    rc_dns, out_dns, err_dns = _run_adb(
        adb_path, serial,
        ["shell", f"getent ahosts {quoted_host} || ping -c 1 -W {probe_timeout} -I usb0 {quoted_host}"],
        timeout=probe_timeout * 2 + 3,
    )
    diag["dns_probe_rc"] = rc_dns
    if rc_dns != 0:
        return False, diag, f"dns probe failed for {dns_host}: {err_dns or out_dns}"

    quoted_url = shlex.quote(http_url)
    rc_http, out_http, err_http = _run_adb(
        adb_path, serial,
        ["shell", f"curl -fsS --interface usb0 --max-time {probe_timeout} {quoted_url} >/dev/null || toybox nc -4 -z -w {probe_timeout} {quoted_host} 443"],
        timeout=probe_timeout * 2 + 4,
    )
    diag["egress_probe_rc"] = rc_http
    if rc_http != 0:
        return False, diag, f"egress HTTP/TCP probe failed on usb0: {err_http or out_http}"

    return True, diag, None


def teardown_usbnet_device_side(
    adb_path: str,
    serial: str,
    *,
    prior_wifi_on: Optional[str] = None,
    timeout: int = 15,
) -> dict[str, Any]:
    """Reset device USB gadget back to pure ``adb`` and read back ``sys.usb.state``."""
    _run_adb(adb_path, serial, ["shell", "svc", "usb", "setFunctions"], timeout=10)
    _wait_for_adb_device(adb_path, serial, timeout)
    wifi_restore_attempted = prior_wifi_on == "1"
    wifi_restore_ok = True
    wifi_restore_error: Optional[str] = None
    if wifi_restore_attempted:
        rc_wifi, out_wifi, err_wifi = _run_adb(
            adb_path, serial, ["shell", "svc", "wifi", "enable"], timeout=8,
        )
        if rc_wifi != 0:
            wifi_restore_ok = False
            wifi_restore_error = (
                err_wifi or out_wifi or f"svc wifi enable failed rc={rc_wifi}"
            ).strip()
    rc, state_out, err = _run_adb(adb_path, serial, ["shell", "getprop", "sys.usb.state"], timeout=6)
    state_norm = state_out.strip().lower() if rc == 0 else "unknown"
    return {
        "ok": rc == 0 and state_norm == "adb" and wifi_restore_ok,
        "device_usb_state": state_norm,
        "wifi_restore_attempted": wifi_restore_attempted,
        "wifi_restore_ok": wifi_restore_ok,
        "wifi_restore_error": wifi_restore_error,
        "error": err or wifi_restore_error or None,
    }


def _host_has_active_binding(
    status: Mapping[str, Any],
    *,
    session_id: Optional[int] = None,
    serial: Optional[str] = None,
    usb_devpath: Optional[str] = None,
) -> bool:
    for row in status.get("active_bindings") or []:
        if not isinstance(row, Mapping):
            continue
        if session_id is not None and row.get("session_id") is not None:
            try:
                if int(row["session_id"]) == int(session_id):
                    return True
            except (TypeError, ValueError):
                pass
        if serial and row.get("device_serial") == serial:
            return True
        if usb_devpath and row.get("usb_devpath") == usb_devpath:
            return True
    return False


def teardown_usbnet_session(
    *,
    adb_path: str,
    serial: str,
    session_id: Optional[int] = None,
    generation: Optional[int] = None,
    usb_devpath: Optional[str] = None,
    prior_wifi_on: Optional[str] = None,
    ledger: Optional[UsbNetLedger] = None,
    priv_runner: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """Execute serialized dual-side teardown & readback for a ``usb_net`` session."""
    store = ledger or UsbNetLedger()
    # Mark RELEASING BEFORE acquiring device lock & touching hardware (ADR-0066 D5.2)
    tracked_entries = store.mark_releasing(session_id=session_id, serial=serial)
    if tracked_entries:
        if session_id is not None:
            matched_entry = next(
                (e for e in tracked_entries if e.get("session_id") == int(session_id)),
                tracked_entries[0],
            )
        else:
            matched_entry = tracked_entries[0]
            session_id = matched_entry.get("session_id")
        if generation is None:
            generation = matched_entry.get("generation")
        if not usb_devpath:
            usb_devpath = matched_entry.get("usb_devpath")
        if prior_wifi_on is None:
            prior_wifi_on = matched_entry.get("prior_wifi_on")

    with device_usbnet_lock(serial, ledger_path=store.path):
        dev_res = teardown_usbnet_device_side(
            adb_path, serial, prior_wifi_on=prior_wifi_on,
        )
        host_ok = False
        host_detail = ""
        if session_id is not None and generation is not None:
            det_args = [
                "usbnet-detach",
                "--session-id", str(int(session_id)),
                "--generation", str(int(generation)),
            ]
            if usb_devpath:
                det_args.extend(["--expect-devpath", usb_devpath])
            det = run_priv_usbnet(det_args, runner=priv_runner)
            if det["ok"]:
                host_ok = True
            elif "STP_USBNET_DISABLED" in (det.get("stderr") or ""):
                host_ok = True
            else:
                host_detail = det.get("stderr") or det.get("stdout") or "usbnet-detach failed"
        else:
            host_status = probe_usbnet_host_status(runner=priv_runner)
            if not host_status.get("capability"):
                # Host usbnet is disabled — verify disabled explicitly when enabled
                raw_status = run_priv_usbnet(["usbnet-status"], runner=priv_runner)
                host_ok = "STP_USBNET_DISABLED" in (raw_status.get("stderr") or "") or not get_usb_net_settings().stp_usb_net_enabled
                if not host_ok:
                    host_detail = raw_status.get("stderr") or "usbnet-status unavailable"
            else:
                has_binding = _host_has_active_binding(
                    host_status, serial=serial, usb_devpath=usb_devpath,
                )
                host_ok = not has_binding
                if has_binding:
                    host_detail = "active host usbnet binding still present"

        wifi_restore_attempted = bool(dev_res.get("wifi_restore_attempted", False))
        wifi_restore_ok = bool(dev_res.get("wifi_restore_ok", True))
        wifi_restore_error = dev_res.get("wifi_restore_error")
        both_ok = bool(dev_res["ok"] and host_ok)
        if both_ok:
            readback = "clear"
            kind = "ok"
        elif dev_res["device_usb_state"] == "unknown":
            readback = "readback_failed"
            kind = "transient"
        elif not wifi_restore_ok:
            readback = "readback_failed"
            kind = "wifi_restore_failed"
        else:
            readback = "footprint"
            kind = "footprint"
        return {
            "mode": "disarm",
            "success": both_ok,
            "readback": readback,
            "kind": kind,
            "device_usb_state": dev_res["device_usb_state"],
            "host_bridge_detached": bool(host_ok),
            "host_detail": host_detail or None,
            "wifi_restore_attempted": wifi_restore_attempted,
            "wifi_restore_ok": wifi_restore_ok,
            "wifi_restore_error": wifi_restore_error,
            "session_id": session_id,
            "generation": generation,
        }


def _rollback_manual_wifi(
    adb_path: str,
    serial: str,
    snapshot: Optional[Mapping[str, Any]],
) -> dict[str, Any]:
    """Revert manual WiFi changes per ``prior_network_snapshot`` & verify readback."""
    snap = snapshot if isinstance(snapshot, Mapping) else {}
    prior_wifi_on = snap.get("prior_wifi_on")
    prior_ssid = snap.get("prior_ssid") or ""
    applied_ssid = snap.get("applied_ssid") or ""

    rc_cur, status_out, err = _run_adb(adb_path, serial, ["shell", "cmd", "-w", "wifi", "status"], timeout=8)
    if rc_cur != 0:
        return {"confirmed": False, "error": err or "wifi status unavailable"}

    if prior_wifi_on == "0":
        _run_adb(adb_path, serial, ["shell", "svc", "wifi", "disable"], timeout=8)
        rc_w, w_out, w_err = _run_adb(adb_path, serial, ["shell", "settings", "get", "global", "wifi_on"], timeout=6)
        ok = rc_w == 0 and w_out.strip() == "0"
        return {
            "confirmed": ok,
            "wifi_on": w_out.strip() if rc_w == 0 else None,
            "error": None if ok else (w_err or f"wifi_on={w_out!r}"),
        }

    # Prior WiFi was enabled: disconnect only if we switched away or connected our own SSID
    if applied_ssid and prior_ssid != applied_ssid:
        _run_adb(adb_path, serial, ["shell", "cmd", "-w", "wifi", "disconnect"], timeout=8)
        if prior_ssid:
            _run_adb(adb_path, serial, ["shell", "cmd", "-w", "wifi", "connect-network", prior_ssid, "open"], timeout=10)
    rc_after, after_out, after_err = _run_adb(adb_path, serial, ["shell", "cmd", "-w", "wifi", "status"], timeout=8)
    if rc_after != 0:
        return {"confirmed": False, "error": after_err or "wifi status readback failed"}
    still_on_ours = bool(applied_ssid and prior_ssid != applied_ssid and f'"{applied_ssid}"' in after_out)
    return {
        "confirmed": not still_on_ours,
        "status_tail": after_out[-200:],
        "error": None if not still_on_ours else f"still connected to {applied_ssid}",
    }


class UsbNetRuntimeCoordinator:
    """Heartbeat-driven handler for manual releases, revokes & bounded self-heal."""

    def __init__(
        self,
        *,
        api_url: str,
        host_id: str,
        adb_path: str,
        ledger: Optional[UsbNetLedger] = None,
        priv_runner: Optional[Callable[..., Any]] = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.api_url = api_url
        self.host_id = host_id
        self.adb_path = adb_path
        self.ledger = ledger or UsbNetLedger()
        self.priv_runner = priv_runner
        self.clock = clock
        self.wall_clock = wall_clock

    def collect_heartbeat_payload(self) -> dict[str, Any]:
        return collect_usbnet_heartbeat_fields(runner=self.priv_runner)

    def handle_heartbeat_response(
        self,
        response: Optional[Mapping[str, Any]],
        devices: list[dict[str, Any]],
    ) -> None:
        if not isinstance(response, Mapping):
            return
        online_serials = {
            str(d["serial"])
            for d in devices
            if isinstance(d, Mapping) and d.get("adb_connected") is True and d.get("serial")
        }
        self._process_pending_revokes(response.get("pending_usbnet_revokes"))
        self._process_pending_manual_releases(
            response.get("pending_manual_network_releases"),
            online_serials=online_serials,
        )
        self._run_bounded_self_heal(online_serials=online_serials)

    def _process_pending_revokes(self, rows: Any) -> None:
        if not isinstance(rows, list):
            return

        for item in rows:
            if not isinstance(item, Mapping):
                continue
            sid = item.get("session_id")
            gen = item.get("generation")
            serial = item.get("device_serial")
            if sid is None or gen is None or not isinstance(serial, str) or not serial:
                continue
            self.ledger.mark_releasing(session_id=int(sid), serial=serial)
            with device_usbnet_lock(serial, ledger_path=self.ledger.path):
                res = run_priv_usbnet(
                    [
                        "usbnet-revoke",
                        "--session-id", str(int(sid)),
                        "--generation", str(int(gen)),
                        "--serial", serial,
                    ],
                    runner=self.priv_runner,
                )
            if res["ok"] or "STP_USBNET_DISABLED" in (res.get("stderr") or ""):
                self.ledger.remove_entry(int(sid))
                if self.api_url:
                    try:
                        api_client.ack_usbnet_revoke(
                            self.api_url,
                            int(sid),
                            host_id=self.host_id,
                            generation=int(gen),
                        )
                    except Exception as exc:
                        logger.warning(
                            "usbnet_revoke_ack_failed session=%s err=%s", sid, exc,
                        )
            else:
                logger.warning(
                    "usbnet_revoke_exec_failed session=%s serial=%s rc=%s err=%s",
                    sid, serial, res["rc"], res["stderr"],
                )

    def _process_pending_manual_releases(
        self,
        rows: Any,
        *,
        online_serials: set[str],
    ) -> None:
        if not isinstance(rows, list):
            return

        for item in rows:
            if not isinstance(item, Mapping):
                continue
            sid = item.get("session_id")
            gen = item.get("generation")
            serial = item.get("serial")
            rtype = item.get("resource_type")
            if sid is None or gen is None or not isinstance(serial, str) or serial not in online_serials:
                continue
            if rtype == "wifi":
                res = _rollback_manual_wifi(
                    self.adb_path, serial, item.get("prior_network_snapshot"),
                )
                confirmed = bool(res.get("confirmed"))
                err_msg = res.get("error")
                evidence = res
            elif rtype == "usb_net":
                res = teardown_usbnet_session(
                    adb_path=self.adb_path,
                    serial=serial,
                    session_id=int(sid),
                    generation=int(gen),
                    usb_devpath=item.get("usb_devpath"),
                    ledger=self.ledger,
                    priv_runner=self.priv_runner,
                )
                confirmed = bool(res.get("success"))
                err_msg = res.get("host_detail") or None
                evidence = res
            else:
                continue

            if not self.api_url:
                continue
            try:
                api_client.report_manual_network_release(
                    self.api_url,
                    int(sid),
                    host_id=self.host_id,
                    generation=int(gen),
                    confirmed=confirmed,
                    evidence=evidence,
                    error_message=err_msg,
                )
                if confirmed and rtype == "usb_net":
                    self.ledger.remove_entry(int(sid))
            except Exception as exc:
                logger.warning(
                    "manual_network_release_report_failed session=%s err=%s", sid, exc,
                )

    def _run_bounded_self_heal(self, *, online_serials: set[str]) -> None:
        entries = self.ledger.list_entries()
        if not entries:
            return
        status = probe_usbnet_host_status(runner=self.priv_runner)
        for entry in entries:
            if entry.get("status") != "ACTIVE" or entry.get("auto_heal_enabled") is not True:
                continue
            serial = str(entry.get("serial") or "")
            if not serial or serial not in online_serials:
                continue
            self.heal_session(int(entry["session_id"]), status=status)

    def heal_session(
        self,
        session_id: int,
        *,
        status: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        """Attempt bounded recovery for one controlled ``ACTIVE`` usb_net session."""
        cfg = get_usb_net_settings()
        entry = self.ledger.get_entry(session_id)
        if not entry or entry.get("status") != "ACTIVE" or entry.get("auto_heal_enabled") is not True:
            return {"action": "skipped", "reason": "not_active_or_heal_disabled"}

        serial = str(entry.get("serial") or "")
        egress = str(entry.get("egress") or "direct")
        usb_devpath = str(entry.get("usb_devpath") or "")
        mono_now = self.clock()
        failures = int(entry.get("consecutive_heal_failures") or 0)
        if failures >= cfg.stp_usb_net_heal_max_failures:
            return {"action": "halted", "reason": "heal_max_failures_reached"}
        if mono_now < float(entry.get("next_heal_not_before") or 0.0):
            return {"action": "deferred", "reason": "backoff"}

        host_status = status if status is not None else probe_usbnet_host_status(runner=self.priv_runner)
        if not host_status.get("capability"):
            return {"action": "skipped", "reason": "usbnet_host_disabled"}

        in_cd, retry_after = is_egress_in_cooldown(
            egress, host_status, now_ts=self.wall_clock(), runner=self.priv_runner,
        )
        if in_cd:
            return {"action": "deferred", "reason": "egress_cooldown", "retry_after": retry_after}

        with device_usbnet_lock(serial, ledger_path=self.ledger.path):
            # Re-read under lock in case teardown marked RELEASING concurrently
            latest = self.ledger.get_entry(session_id)
            if not latest or latest.get("status") != "ACTIVE" or latest.get("auto_heal_enabled") is not True:
                return {"action": "skipped", "reason": "concurrently_released"}

            host_bound = _host_has_active_binding(
                host_status, session_id=session_id, serial=serial, usb_devpath=usb_devpath,
            )
            dev_ip = _read_device_usb0_ip(self.adb_path, serial, str(latest.get("subnet_cidr") or ""))
            if host_bound and dev_ip:
                return {"action": "healthy", "assigned_ip": dev_ip}

            grant = str(latest.get("usbnet_grant") or "")
            grant_exp = int(latest.get("usbnet_grant_exp") or 0)
            now_wall = int(self.wall_clock())
            if not grant or now_wall >= grant_exp - cfg.stp_usb_net_grant_renew_margin_seconds:
                if not self.api_url:
                    return {"action": "failed", "reason": "missing_api_url_for_renew"}
                try:
                    renewed = api_client.renew_usbnet_grant(
                        self.api_url,
                        session_id,
                        host_id=self.host_id,
                        generation=int(latest["generation"]),
                        usb_devpath=usb_devpath,
                        min_allowed_iat_by_egress=host_status.get("min_allowed_iat_by_egress"),
                    )
                    grant = str(renewed["usbnet_grant"])
                    grant_exp = int(renewed["exp"])
                    self.ledger.update_entry(
                        session_id,
                        usbnet_grant=grant,
                        usbnet_grant_exp=grant_exp,
                    )
                except api_client.UsbnetCooldownError as exc:
                    return {
                        "action": "deferred",
                        "reason": "server_egress_cooldown",
                        "retry_after": exc.retry_after_seconds,
                    }
                except api_client.UsbnetSessionRejectedError as exc:
                    logger.info(
                        "usbnet_heal_aborted_session_rejected session=%s status=%s",
                        session_id, exc.status_code,
                    )
                    self.ledger.update_entry(
                        session_id, auto_heal_enabled=False, status="RELEASING",
                    )
                    teardown_usbnet_device_side(
                        self.adb_path, serial, prior_wifi_on=latest.get("prior_wifi_on"),
                    )
                    run_priv_usbnet(
                        [
                            "usbnet-detach",
                            "--session-id", str(session_id),
                            "--generation", str(int(latest["generation"])),
                        ],
                        runner=self.priv_runner,
                    )
                    return {"action": "revoked", "reason": f"http_{exc.status_code}"}
                except Exception as exc:
                    return self._record_heal_failure(session_id, str(exc))

            # Re-provision device RNDIS -> host bridge attach -> usb0 -> verify
            bridge = run_priv_usbnet(["usbnet-ensure-bridge", "--egress", egress], runner=self.priv_runner)
            if not bridge["ok"]:
                return self._record_heal_failure(session_id, bridge["stderr"] or "ensure-bridge failed")

            _run_adb(self.adb_path, serial, ["shell", "svc", "usb", "setFunctions", "rndis"], timeout=10)
            if not _wait_for_adb_device(self.adb_path, serial, cfg.stp_usb_net_adb_reconnect_timeout_seconds):
                return self._record_heal_failure(session_id, "adb reconnect timeout after rndis")

            iface = find_usbnet_iface_for_devpath(usb_devpath)
            if not iface:
                return self._record_heal_failure(session_id, f"no usbnet iface at {usb_devpath}")

            attach = run_priv_usbnet(
                [
                    "usbnet-attach",
                    "--grant", grant,
                    "--iface", iface,
                    "--expect-devpath", usb_devpath,
                ],
                runner=self.priv_runner,
            )
            if not attach["ok"]:
                return self._record_heal_failure(session_id, attach["stderr"] or "usbnet-attach failed")

            if not _ensure_device_usb0_name(self.adb_path, serial):
                return self._record_heal_failure(session_id, "usb0 interface missing on device")

            subnet = str(latest.get("subnet_cidr") or "")
            new_ip: Optional[str] = None
            ip_deadline = time.monotonic() + 15.0
            while time.monotonic() < ip_deadline:
                new_ip = _read_device_usb0_ip(self.adb_path, serial, subnet)
                if new_ip:
                    break
                time.sleep(1.0)
            if not new_ip:
                return self._record_heal_failure(session_id, "usb0 did not receive DHCP IP")

            ok_net, _diag, err_net = _verify_usb0_real_egress(
                self.adb_path,
                serial,
                gateway_ip=_gateway_from_cidr(subnet),
                dns_host=cfg.stp_usb_net_dns_probe_host,
                http_url=cfg.stp_usb_net_http_probe_url,
                timeout=cfg.stp_usb_net_probe_timeout_seconds,
                disable_wifi_on_usb_net=bool(latest.get("disable_wifi_on_usb_net", True)),
                require_validated=bool(latest.get("require_validated", False)),
            )
            if not ok_net:
                return self._record_heal_failure(session_id, err_net or "egress verify failed")

            self.ledger.update_entry(
                session_id,
                assigned_ip=new_ip,
                consecutive_heal_failures=0,
                next_heal_not_before=0.0,
            )
            return {"action": "healed", "assigned_ip": new_ip}

    def _record_heal_failure(self, session_id: int, reason: str) -> dict[str, Any]:
        cfg = get_usb_net_settings()
        cur = self.ledger.get_entry(session_id) or {}
        failures = int(cur.get("consecutive_heal_failures") or 0) + 1
        delay = cfg.stp_usb_net_heal_backoff_base_seconds * (2 ** (failures - 1))
        self.ledger.update_entry(
            session_id,
            consecutive_heal_failures=failures,
            next_heal_not_before=self.clock() + delay,
        )
        logger.warning(
            "usbnet_self_heal_failed session=%s failures=%s/%s reason=%s",
            session_id, failures, cfg.stp_usb_net_heal_max_failures, reason,
        )
        return {
            "action": "failed",
            "reason": reason,
            "consecutive_heal_failures": failures,
        }
