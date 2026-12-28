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
from urllib.parse import urlsplit

from . import api_client
from .config import BASE_DIR
from .contracts.capabilities import capabilities_for_host, capabilities_with_usb_net
from .flash_preflight import probe_flash_host_status
from .settings import get_usb_net_settings
from .unisoc_scan_runner import probe_unisoc_dedup_first_host_status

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
        prior_root_uid: Optional[str] = None,
        root_elevated_by_session: bool = False,
        require_validated: bool = False,
        provisioner_pid: Optional[int] = None,
    ) -> dict[str, Any]:
        """Persist controlled device obligation BEFORE mutating device state.

        Preserves the FIRST recorded recovery snapshot (``prior_wifi_on``,
        ``prior_root_uid``, ``root_elevated_by_session``) when re-registering
        the same ``session_id`` so retries never overwrite the original device
        state with post-mutation values.
        """
        now = time.time()
        key = str(int(session_id))
        with self._locked_doc(write=True) as doc:
            existing = doc["sessions"].get(key)
            existing_map = existing if isinstance(existing, dict) else {}
            keep_prior_wifi = (
                existing_map.get("prior_wifi_on")
                if existing_map.get("prior_wifi_on") is not None
                else prior_wifi_on
            )
            keep_prior_root = (
                existing_map.get("prior_root_uid")
                if existing_map.get("prior_root_uid") is not None
                else prior_root_uid
            )
            keep_root_elevated = bool(
                existing_map.get("root_elevated_by_session") or root_elevated_by_session
            )
            entry: dict[str, Any] = {
                "session_id": int(session_id),
                "generation": int(generation),
                "serial": serial,
                "device_id": device_id,
                "usb_devpath": usb_devpath,
                "egress": egress or "direct",
                "source": source or "job",
                "job_id": job_id,
                "bridge_name": bridge_name,
                "subnet_cidr": subnet_cidr,
                "usbnet_grant": usbnet_grant,
                "usbnet_grant_exp": usbnet_grant_exp,
                "disable_wifi_on_usb_net": bool(disable_wifi_on_usb_net),
                "prior_wifi_on": keep_prior_wifi,
                "prior_root_uid": keep_prior_root,
                "root_elevated_by_session": keep_root_elevated,
                "root_elevation_attempted": bool(existing_map.get("root_elevation_attempted", False)),
                "require_validated": bool(require_validated),
                "assigned_ip": None,
                "status": "PROVISIONING",
                "auto_heal_enabled": True,
                "recovery_required": True,
                "consecutive_heal_failures": 0,
                "next_heal_not_before": 0.0,
                "provisioner_pid": int(provisioner_pid) if provisioner_pid is not None else os.getpid(),
                "local_teardown_confirmed": False,
                "local_teardown_evidence": None,
                "updated_at": now,
            }
            doc["sessions"][key] = entry
        return dict(entry)

    def update_entry(self, session_id: int, **changes: Any) -> Optional[dict[str, Any]]:
        key = str(int(session_id))
        with self._locked_doc(write=True) as doc:
            row = doc["sessions"].get(key)
            if not isinstance(row, dict):
                return None
            # Preserve first recovery snapshot fields once recorded.
            if "prior_wifi_on" in changes and row.get("prior_wifi_on") is not None:
                changes.pop("prior_wifi_on", None)
            if "prior_root_uid" in changes and row.get("prior_root_uid") is not None:
                changes.pop("prior_root_uid", None)
            if "root_elevated_by_session" in changes and row.get("root_elevated_by_session") is True:
                changes["root_elevated_by_session"] = True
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

    def remove_entry_if_matches(
        self,
        session_id: int,
        *,
        generation: Optional[int] = None,
        expected_statuses: Optional[set[str]] = None,
        require_local_confirmed: bool = False,
    ) -> bool:
        """Atomically remove an entry ONLY if identity & settlement preconditions match."""
        key = str(int(session_id))
        with self._locked_doc(write=True) as doc:
            row = doc["sessions"].get(key)
            if not isinstance(row, dict):
                return False
            if generation is not None:
                try:
                    if int(row.get("generation", -1)) != int(generation):
                        return False
                except (TypeError, ValueError):
                    return False
            if expected_statuses is not None and row.get("status") not in expected_statuses:
                return False
            if require_local_confirmed and row.get("local_teardown_confirmed") is not True:
                return False
            doc["sessions"].pop(key, None)
            return True

    def has_other_active_for_serial(
        self,
        serial: str,
        *,
        exclude_session_id: Optional[int] = None,
    ) -> bool:
        """Return True if another PROVISIONING/ACTIVE session exists for ``serial``."""
        for row in self.list_entries():
            if row.get("serial") != serial:
                continue
            if exclude_session_id is not None and int(row.get("session_id", -1)) == int(exclude_session_id):
                continue
            if row.get("status") in {"PROVISIONING", "ACTIVE"}:
                return True
        return False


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
    unisoc_dedup_first_probe: Optional[Callable[[], dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Return combined dynamic host capability heartbeat fields (``usb_net`` + ``flash`` + ``unisoc_dedup_first_v1``)."""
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
    unisoc_ready = False
    unisoc_probe_fn = unisoc_dedup_first_probe or probe_unisoc_dedup_first_host_status
    try:
        unisoc_status = dict(unisoc_probe_fn() or {})
        unisoc_ready = bool(unisoc_status.get("capability"))
    except Exception as exc:
        logger.debug("unisoc_dedup_first_capability_probe_failed: %s", exc)
    usbnet_ok = bool((usbnet_fields.get("status") or {}).get("capability"))
    return {
        "capabilities": capabilities_for_host(
            usb_net_enabled=usbnet_ok,
            flash_ready=flash_ready,
            unisoc_dedup_first_ready=unisoc_ready,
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


_USBNET_ROOT_MAX_ATTEMPTS = 2
_USBNET_ROOT_BUDGET_SECONDS = 20.0
_USBNET_ROOT_CMD_TIMEOUT_SECONDS = 8
_USBNET_ROOT_RETRY_DELAY_SECONDS = 2.0
_IPV4_PARENS_RE = re.compile(r"\((\d{1,3}(?:\.\d{1,3}){3})\)")
_IPV4_LEAD_RE = re.compile(r"^\s*(\d{1,3}(?:\.\d{1,3}){3})\b", re.MULTILINE)
_HTTP_STATUS_LINE_RE = re.compile(r"^HTTP/[0-9.]+\s+(\d{3})\b")


def _wait_for_adb_device(adb_path: str, serial: str, timeout: int) -> bool:
    max_wait = max(2, int(timeout))
    deadline = time.monotonic() + max_wait
    max_polls = max(3, max_wait + 2)
    for _ in range(max_polls):
        rc, out, _ = _run_adb(adb_path, serial, ["get-state"], timeout=5)
        if rc == 0 and out.strip() == "device":
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(1.0, remaining))
    return False


def _read_device_usb_state(adb_path: str, serial: str, *, timeout: int = 6) -> str:
    rc, state_out, _ = _run_adb(adb_path, serial, ["shell", "getprop", "sys.usb.state"], timeout=timeout)
    if rc != 0:
        return "unknown"
    val = state_out.strip().lower()
    return val or "unknown"


def _read_device_id_u(adb_path: str, serial: str, *, timeout: int = 6) -> tuple[bool, str]:
    rc, out, err = _run_adb(adb_path, serial, ["shell", "id", "-u"], timeout=timeout)
    cleaned = " ".join((out or "").split())[:40]
    if rc == 0 and cleaned == "0":
        return True, "0"
    if not cleaned and err:
        return False, " ".join(err.split())[:60]
    return False, cleaned


def _read_device_debuggable(adb_path: str, serial: str, *, timeout: int = 5) -> str:
    rc, out, _ = _run_adb(adb_path, serial, ["shell", "getprop", "ro.debuggable"], timeout=timeout)
    return out.strip() if rc == 0 else ""


def _read_device_wifi_on(adb_path: str, serial: str, *, timeout: int = 6) -> Optional[str]:
    rc, out, _ = _run_adb(adb_path, serial, ["shell", "settings", "get", "global", "wifi_on"], timeout=timeout)
    val = out.strip()
    return val if rc == 0 and val in {"0", "1"} else None


def _classify_root_failure(stderr: str, root_rc: Optional[int]) -> str:
    """Short failure classifier aligned with ``ensure_root.py`` v1.0.2."""
    se = (stderr or "").lower()
    if "timeout" in se or root_rc == 124:
        return "timeout"
    if "not found" in se:
        return "not_found"
    if "unauthorized" in se:
        return "unauthorized"
    if "offline" in se:
        return "offline"
    if "closed" in se:
        return "closed"
    if root_rc == 0:
        return "no_root"
    return "other"


def _wait_device_boot_ready(adb_path: str, serial: str, deadline: float) -> bool:
    """Wait boundedly for ``get-state == device`` and ``sys.boot_completed == 1``."""
    for _ in range(15):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        rc_s, out_s, _ = _run_adb(adb_path, serial, ["get-state"], timeout=min(5, max(1, int(remaining))))
        if rc_s == 0 and out_s.strip() == "device":
            rc_b, out_b, _ = _run_adb(
                adb_path,
                serial,
                ["shell", "getprop", "sys.boot_completed"],
                timeout=min(5, max(1, int(remaining))),
            )
            if rc_b == 0 and out_b.strip() == "1":
                return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(2.0, remaining))
    return False


def _verify_reconnected_device_identity(
    adb_path: str,
    serial: str,
    expected_usb_devpath: str,
    *,
    devpath_scanner: Optional[Callable[[], dict[str, str]]] = None,
    require_sysfs_present: bool = False,
) -> tuple[bool, Optional[str]]:
    """Verify serial identity and physical USB devpath after root/RNDIS reconnect."""
    rc_sn, out_sn, err_sn = _run_adb(adb_path, serial, ["get-serialno"], timeout=5)
    if rc_sn != 0:
        return False, f"adb get-serialno failed after reconnect: {err_sn or out_sn or f'rc={rc_sn}'}"
    observed_serial = out_sn.strip()
    if not observed_serial or observed_serial != serial:
        return False, f"reconnected serial mismatch: got {observed_serial!r}, expected {serial!r}"
    if expected_usb_devpath:
        scanner = devpath_scanner or scan_usb_devpaths_by_serial
        try:
            devpaths = scanner()
        except Exception as exc:
            return False, f"usb_devpath rescan failed after reconnect: {exc}"
        strict = devpath_scanner is not None or require_sysfs_present
        if isinstance(devpaths, Mapping):
            actual_port = devpaths.get(serial)
            if actual_port and actual_port != expected_usb_devpath:
                return (
                    False,
                    f"device {serial!r} reconnected on usb_devpath {actual_port!r}, expected {expected_usb_devpath!r}",
                )
            for other_serial, other_port in devpaths.items():
                if other_port == expected_usb_devpath and other_serial != serial:
                    return (
                        False,
                        f"usb_devpath {expected_usb_devpath!r} is now occupied by {other_serial!r}, expected {serial!r}",
                    )
            if strict and not actual_port:
                return (
                    False,
                    f"device {serial!r} missing from USB sysfs after reconnect (expected {expected_usb_devpath!r})",
                )
        if devpath_scanner is None:
            port_dir = Path(_SYSFS_USB_DEVICES_BASE) / expected_usb_devpath
            if port_dir.is_dir():
                try:
                    sysfs_serial = (port_dir / "serial").read_text(encoding="utf-8", errors="ignore").strip()
                except OSError:
                    sysfs_serial = ""
                if sysfs_serial and sysfs_serial != serial:
                    return (
                        False,
                        f"usb_devpath {expected_usb_devpath!r} reports serial {sysfs_serial!r}, expected {serial!r}",
                    )
    return True, None


def ensure_usbnet_device_root(
    adb_path: str,
    serial: str,
    *,
    expected_usb_devpath: str = "",
    budget_seconds: float = _USBNET_ROOT_BUDGET_SECONDS,
    max_attempts: int = _USBNET_ROOT_MAX_ATTEMPTS,
    retry_delay_seconds: float = _USBNET_ROOT_RETRY_DELAY_SECONDS,
    deadline: Optional[float] = None,
    devpath_scanner: Optional[Callable[[], dict[str, str]]] = None,
) -> dict[str, Any]:
    """Controlled bounded automatic root preparation reusing ``ensure_root`` semantics.

    Must be invoked ONLY after device mutex + recovery ledger persistence:
    - Idempotently skips when ``id -u == 0``.
    - Rejects non-debuggable firmware (``ro.debuggable != 1``) without calling ``adb root``.
    - Never treats ``adb root`` rc==0 or ``ro.debuggable=1`` alone as success:
      waits for ADB reconnect, re-verifies serial/physical USB path, and reads ``id -u == 0``.
    """
    is_root, prior_uid = _read_device_id_u(adb_path, serial)
    if is_root:
        return {
            "ok": True,
            "status": "already_root",
            "prior_uid": "0",
            "observed_uid": "0",
            "elevated": False,
            "attempts": 0,
            "history": [],
            "error": None,
        }

    debuggable = _read_device_debuggable(adb_path, serial)
    if debuggable != "1":
        return {
            "ok": False,
            "status": "unsupported_non_debuggable",
            "prior_uid": prior_uid,
            "observed_uid": prior_uid,
            "debuggable": debuggable,
            "elevated": False,
            "attempts": 0,
            "history": [],
            "error": (
                f"usb_net requires rooted device (id -u == 0) or ro.debuggable=1 test firmware "
                f"(id -u={prior_uid!r}, ro.debuggable={debuggable!r}); please switch to a wifi resource pool"
            ),
        }

    was_in_sysfs = False
    if expected_usb_devpath:
        try:
            initial_map = (devpath_scanner or scan_usb_devpaths_by_serial)()
            was_in_sysfs = isinstance(initial_map, Mapping) and serial in initial_map
        except Exception:
            was_in_sysfs = False

    now = time.monotonic()
    eff_deadline = now + max(3.0, float(budget_seconds))
    if deadline is not None:
        eff_deadline = min(eff_deadline, deadline)
    attempts_cap = max(1, int(max_attempts))
    history: list[str] = []
    last_rc: Optional[int] = None
    last_out = ""
    last_err = ""
    last_uid = prior_uid

    for attempt in range(1, attempts_cap + 1):
        remaining = eff_deadline - time.monotonic()
        if remaining <= 1.0:
            history.append(f"{attempt}:budget_exhausted")
            break
        if attempt > 1:
            if not _wait_device_boot_ready(adb_path, serial, min(eff_deadline, time.monotonic() + min(10.0, remaining))):
                history.append(f"{attempt}:not_ready")
                break
            remaining = eff_deadline - time.monotonic()
            if remaining <= 1.0:
                history.append(f"{attempt}:budget_exhausted")
                break

        cmd_timeout = max(2, min(_USBNET_ROOT_CMD_TIMEOUT_SECONDS, int(remaining)))
        rc_root, out_root, err_root = _run_adb(adb_path, serial, ["root"], timeout=cmd_timeout)
        last_rc = rc_root
        last_out = " ".join(out_root.split())[:160]
        last_err = " ".join(err_root.split())[:160]

        remaining = eff_deadline - time.monotonic()
        reconnect_timeout = max(2, min(12, int(max(2.0, remaining))))
        if not _wait_for_adb_device(adb_path, serial, reconnect_timeout):
            history.append(f"{attempt}:reconnect_timeout")
            continue

        id_ok, id_err = _verify_reconnected_device_identity(
            adb_path,
            serial,
            expected_usb_devpath,
            devpath_scanner=devpath_scanner,
            require_sysfs_present=was_in_sysfs,
        )
        if not id_ok:
            history.append(f"{attempt}:identity_mismatch")
            return {
                "ok": False,
                "status": "identity_mismatch",
                "prior_uid": prior_uid,
                "observed_uid": last_uid,
                "debuggable": debuggable,
                "elevated": False,
                "attempts": attempt,
                "history": history,
                "error": id_err or "device identity mismatch after adb root",
            }

        is_root_now, observed_uid = _read_device_id_u(adb_path, serial)
        last_uid = observed_uid
        if is_root_now:
            return {
                "ok": True,
                "status": "elevated",
                "prior_uid": prior_uid,
                "observed_uid": "0",
                "debuggable": debuggable,
                "elevated": True,
                "attempts": attempt,
                "history": history,
                "error": None,
            }
        history.append(f"{attempt}:{_classify_root_failure(last_err, last_rc)}")
        remaining = eff_deadline - time.monotonic()
        if attempt < attempts_cap and remaining > 0.5:
            time.sleep(min(float(retry_delay_seconds), remaining))

    return {
        "ok": False,
        "status": "failed",
        "prior_uid": prior_uid,
        "observed_uid": last_uid,
        "debuggable": debuggable,
        "elevated": False,
        "attempts": len(history),
        "history": history,
        "error": (
            f"controlled adb root failed after {len(history)}/{attempts_cap} attempts "
            f"(history=[{','.join(history)}] rc={last_rc} out={last_out!r} err={last_err!r} id_u={last_uid!r})"
        ),
    }


def _maybe_restore_unroot_locked(
    adb_path: str,
    serial: str,
    *,
    prior_root_uid: Optional[str],
    root_elevated_by_session: bool,
    allow_unroot: bool,
    ledger: UsbNetLedger,
    exclude_session_id: Optional[int],
) -> dict[str, Any]:
    """Conditionally revert ``adb root`` ONLY when elevated by THIS session and safe."""
    if not root_elevated_by_session:
        return {"attempted": False, "ok": True, "reason": "not_elevated_by_session"}
    if prior_root_uid in (None, "", "0"):
        return {"attempted": False, "ok": True, "reason": "prior_was_root_or_unknown"}
    if not allow_unroot:
        return {"attempted": False, "ok": True, "reason": "unroot_suppressed_by_caller"}
    if ledger.has_other_active_for_serial(serial, exclude_session_id=exclude_session_id):
        return {"attempted": False, "ok": True, "reason": "other_active_session_on_serial"}

    rc_un, out_un, err_un = _run_adb(adb_path, serial, ["unroot"], timeout=10)
    reconnected = _wait_for_adb_device(adb_path, serial, 10)
    is_root_after, uid_after = _read_device_id_u(adb_path, serial) if reconnected else (True, "unknown")
    ok = rc_un == 0 and reconnected and not is_root_after
    return {
        "attempted": True,
        "ok": ok,
        "rc": rc_un,
        "observed_uid": uid_after,
        "error": None if ok else (err_un or out_un or f"unroot verify failed uid={uid_after!r}"),
    }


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


def _extract_resolved_ipv4(text: str) -> Optional[str]:
    m_paren = _IPV4_PARENS_RE.search(text or "")
    if m_paren:
        return m_paren.group(1)
    m_lead = _IPV4_LEAD_RE.search(text or "")
    if m_lead:
        return m_lead.group(1)
    return None


def _parse_http_probe_target(http_url: str, fallback_host: str) -> tuple[str, str, int, str]:
    parsed = urlsplit(http_url or "")
    scheme = (parsed.scheme or "http").lower()
    host = (parsed.hostname or fallback_host or "").strip()
    if parsed.port is not None:
        port = int(parsed.port)
    else:
        port = 443 if scheme == "https" else 80
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    return scheme, host, port, path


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
    """Verify gateway + default network (usb0/ETHERNET) + DNS + outbound HTTP/TCP.

    Separates each stage in ``diag`` (``gateway``, ``default_network``, ``dns``,
    ``egress``, ``error_stage``), handles firmware lacking ``getent``/``curl``
    without polluting stderr, and never reports TCP-only ``nc -z`` as HTTP OK.
    """
    diag: dict[str, Any] = {
        "interface": "usb0",
        "error_stage": None,
    }
    if gateway_ip:
        t_gw = time.monotonic()
        rc_gw, out_gw, err_gw = _run_adb(
            adb_path, serial,
            ["shell", "ping", "-c", "1", "-W", str(max(1, min(timeout, 5))), "-I", "usb0", gateway_ip],
            timeout=timeout + 2,
        )
        gw_ms = round((time.monotonic() - t_gw) * 1000.0, 1)
        diag["gateway_ping_rc"] = rc_gw
        diag["gateway"] = {
            "ip": gateway_ip,
            "ok": rc_gw == 0,
            "rc": rc_gw,
            "elapsed_ms": gw_ms,
            "stdout": out_gw[:200],
            "stderr": err_gw[:200],
        }
        if rc_gw != 0:
            diag["error_stage"] = "gateway"
            detail = (err_gw or out_gw or f"rc={rc_gw}").strip()[:200]
            return False, diag, f"usb0 cannot ping bridge gateway {gateway_ip}: {detail}"

    # Snapshot WiFi before optionally disabling it so default network switches to usb0
    prior_wifi_on = _read_device_wifi_on(adb_path, serial, timeout=5)
    diag["prior_wifi_on"] = prior_wifi_on

    rc_c, conn_out, _ = _run_adb(adb_path, serial, ["shell", "dumpsys", "connectivity"], timeout=8)
    default_info = _parse_active_default_network(conn_out if rc_c == 0 else "")
    if not _is_usb0_default_network(default_info):
        if disable_wifi_on_usb_net:
            _run_adb(adb_path, serial, ["shell", "svc", "wifi", "disable"], timeout=8)
            deadline = time.monotonic() + 8.0
            for _ in range(10):
                rc_c, conn_out, _ = _run_adb(adb_path, serial, ["shell", "dumpsys", "connectivity"], timeout=8)
                default_info = _parse_active_default_network(conn_out if rc_c == 0 else "")
                if _is_usb0_default_network(default_info):
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(1.0, remaining))

    rc_c, conn_out, _ = _run_adb(adb_path, serial, ["shell", "dumpsys", "connectivity"], timeout=8)
    default_info = _parse_active_default_network(conn_out if rc_c == 0 else "")
    usb0_default_ok = rc_c == 0 and _is_usb0_default_network(default_info)
    diag["default_network_id"] = default_info["default_network_id"]
    diag["default_interface"] = default_info["interface_name"]
    diag["default_validated"] = default_info["is_validated"]
    diag["usb0_default_route"] = usb0_default_ok
    diag["default_network"] = {
        "network_id": default_info["default_network_id"],
        "interface": default_info["interface_name"],
        "is_ethernet": default_info["is_ethernet"],
        "is_wifi": default_info["is_wifi"],
        "is_usb0": default_info["is_usb0"],
        "validated": default_info["is_validated"],
        "ok": usb0_default_ok,
    }

    if not usb0_default_ok:
        diag["error_stage"] = "default_network"
        if default_info["is_wifi"]:
            return False, diag, "wifi still dominates active default network"
        return False, diag, "default network did not switch to usb0 (ETHERNET)"

    if require_validated and not default_info["is_validated"]:
        diag["error_stage"] = "validated"
        return False, diag, "usb0 network lacks VALIDATED capability (require_validated=true)"

    # Bound DNS probe (usb0): check getent availability cleanly to avoid stderr masking ping
    probe_timeout = max(1, int(timeout))
    quoted_host = shlex.quote(dns_host)
    dns_cmd = (
        f"if command -v getent >/dev/null 2>&1; then "
        f"out=$(getent ahosts {quoted_host} 2>&1); rc=$?; "
        f"echo \"STP_DNS_METHOD=getent STP_DNS_GETENT_RC=$rc\"; "
        f"printf '%s\\n' \"$out\"; "
        f"if [ \"$rc\" -eq 0 ]; then exit 0; fi; "
        f"echo 'STP_DNS_FALLBACK=ping_usb0'; "
        f"ping -c 2 -W {probe_timeout} -I usb0 {quoted_host}; "
        f"else "
        f"echo 'STP_DNS_METHOD=ping_usb0 STP_DNS_GETENT_MISSING=1'; "
        f"ping -c 2 -W {probe_timeout} -I usb0 {quoted_host}; "
        f"fi"
    )
    t_dns = time.monotonic()
    rc_dns, out_dns, err_dns = _run_adb(
        adb_path, serial, ["shell", dns_cmd], timeout=probe_timeout * 2 + 5,
    )
    dns_ms = round((time.monotonic() - t_dns) * 1000.0, 1)
    getent_missing = "STP_DNS_GETENT_MISSING=1" in out_dns
    if "STP_DNS_FALLBACK=ping_usb0" in out_dns:
        dns_method = "getent_then_ping_usb0"
    elif "STP_DNS_METHOD=ping_usb0" in out_dns:
        dns_method = "ping_usb0"
    elif "STP_DNS_METHOD=getent" in out_dns:
        dns_method = "getent"
    else:
        dns_method = "unknown"
    resolved_ip = _extract_resolved_ipv4(out_dns)
    # If ping resolved DNS to an IPv4 address (e.g. ICMP blocked upstream), DNS
    # itself succeeded while icmp_ok=False; egress probe still enforces real L4/L7.
    dns_resolved_via_ping = (
        rc_dns != 0
        and dns_method in ("ping_usb0", "getent_then_ping_usb0")
        and resolved_ip is not None
    )
    dns_ok = (rc_dns == 0) or dns_resolved_via_ping
    diag["dns_probe_rc"] = rc_dns
    diag["dns_ok"] = dns_ok
    diag["dns"] = {
        "host": dns_host,
        "method": dns_method,
        "getent_available": not getent_missing,
        "ok": dns_ok,
        "rc": rc_dns,
        "resolved_ip": resolved_ip,
        "icmp_ok": rc_dns == 0 if dns_method != "getent" else None,
        "elapsed_ms": dns_ms,
        "stdout": out_dns[:300],
        "stderr": err_dns[:300],
    }
    if not dns_ok:
        diag["error_stage"] = "dns"
        detail = (err_dns or out_dns or f"rc={rc_dns}").strip()[:240]
        return False, diag, f"dns probe failed for {dns_host} (method={dns_method}, rc={rc_dns}): {detail}"

    # Bound outbound HTTP/TCP egress probe (never label TCP-only nc -z as HTTP OK)
    scheme, target_host, target_port, target_path = _parse_http_probe_target(http_url, dns_host)
    quoted_url = shlex.quote(http_url)
    quoted_target_host = shlex.quote(target_host)
    quoted_path = shlex.quote(target_path)
    keepopen = max(1, min(2, probe_timeout))
    if scheme == "http":
        # Missing curl on http:// MUST verify a real HTTP 2xx/3xx status line via
        # toybox nc (holding stdin open briefly to avoid premature EOF) and preserve
        # stderr/exit code on failure — NEVER fall back to pure TCP `nc -z`.
        egress_cmd = (
            f"if command -v curl >/dev/null 2>&1; then "
            f"echo 'STP_EGRESS_METHOD=curl_http'; "
            f"curl -fsS --interface usb0 --max-time {probe_timeout} -o /dev/null "
            f"-w 'STP_HTTP_STATUS=%{{http_code}}\\n' {quoted_url}; "
            f"elif command -v toybox >/dev/null 2>&1; then "
            f"echo 'STP_EGRESS_CURL_MISSING=1'; "
            f"echo 'STP_EGRESS_METHOD=toybox_nc_http'; "
            f"out=$( (printf 'GET %s HTTP/1.1\\r\\nHost: %s\\r\\nConnection: close\\r\\n\\r\\n' "
            f"{quoted_path} {quoted_target_host}; sleep {keepopen}) "
            f"| toybox nc -4 -w {probe_timeout} {quoted_target_host} {target_port} 2>&1 ); "
            f"nc_rc=$?; "
            f"hdr=$(printf '%s\\n' \"$out\" | head -n 1 | tr -d '\\r'); "
            f"if [ -n \"$hdr\" ]; then printf 'STP_HTTP_LINE=%s\\n' \"$hdr\"; fi; "
            f"if printf '%s' \"$hdr\" | grep -Eq '^HTTP/[0-9.]+[[:space:]]+[23][0-9]{{2}}'; then exit 0; fi; "
            f"if [ -n \"$out\" ]; then printf '%s\\n' \"$out\" >&2; fi; "
            f"if [ \"$nc_rc\" -ne 0 ]; then exit \"$nc_rc\"; fi; "
            f"exit 1; "
            f"else echo 'STP_EGRESS_METHOD=none STP_EGRESS_NO_CLIENT=1'; exit 127; fi"
        )
    else:
        egress_cmd = (
            f"if command -v curl >/dev/null 2>&1; then "
            f"echo 'STP_EGRESS_METHOD=curl_http'; "
            f"curl -fsS --interface usb0 --max-time {probe_timeout} -o /dev/null "
            f"-w 'STP_HTTP_STATUS=%{{http_code}}\\n' {quoted_url}; "
            f"elif command -v toybox >/dev/null 2>&1; then "
            f"echo 'STP_EGRESS_CURL_MISSING=1'; "
            f"echo 'STP_EGRESS_METHOD=toybox_nc_tcp'; "
            f"toybox nc -4 -z -w {probe_timeout} {quoted_target_host} {target_port}; "
            f"else echo 'STP_EGRESS_METHOD=none STP_EGRESS_NO_CLIENT=1'; exit 127; fi"
        )
    t_eg = time.monotonic()
    rc_http, out_http, err_http = _run_adb(
        adb_path, serial, ["shell", egress_cmd], timeout=probe_timeout * 2 + 5,
    )
    eg_ms = round((time.monotonic() - t_eg) * 1000.0, 1)
    curl_missing = "STP_EGRESS_CURL_MISSING=1" in out_http
    if "STP_EGRESS_METHOD=curl_http" in out_http:
        egress_method = "curl_http"
    elif "STP_EGRESS_METHOD=toybox_nc_http" in out_http:
        egress_method = "toybox_nc_http"
    elif "STP_EGRESS_METHOD=toybox_nc_tcp" in out_http:
        egress_method = "toybox_nc_tcp"
    elif "STP_EGRESS_METHOD=none" in out_http:
        egress_method = "none"
    else:
        egress_method = "unknown"

    http_status: Optional[int] = None
    m_st = re.search(r"STP_HTTP_STATUS=(\d{3})", out_http)
    if m_st:
        http_status = int(m_st.group(1))
    else:
        m_hl = re.search(r"STP_HTTP_LINE=(.+)", out_http)
        if m_hl:
            m_code = _HTTP_STATUS_LINE_RE.match(m_hl.group(1).strip())
            if m_code:
                http_status = int(m_code.group(1))

    tcp_ok = (rc_http == 0) or (egress_method == "toybox_nc_http" and http_status is not None)
    if rc_http != 0:
        http_ok: Optional[bool] = False
    elif egress_method == "curl_http":
        http_ok = (http_status is None) or (200 <= http_status < 400)
    elif egress_method == "toybox_nc_http":
        http_ok = http_status is not None and (200 <= http_status < 400)
    elif egress_method == "toybox_nc_tcp":
        # Pure TCP connect via nc -z is ONLY allowed for non-http (e.g. https:// without curl),
        # and is NEVER labeled as HTTP proof (`http_ok=None`).
        http_ok = False if scheme == "http" else None
    else:
        http_ok = None

    diag["egress_probe_rc"] = rc_http
    diag["tcp_ok"] = tcp_ok
    diag["http_ok"] = http_ok
    diag["target_http_status"] = http_status
    diag["egress"] = {
        "url": http_url,
        "target_host": target_host,
        "target_port": target_port,
        "method": egress_method,
        "curl_available": not curl_missing,
        "tcp_ok": tcp_ok,
        "http_ok": http_ok,
        "http_status": http_status,
        "rc": rc_http,
        "elapsed_ms": eg_ms,
        "stdout": out_http[:300],
        "stderr": err_http[:300],
    }
    if rc_http != 0 or http_ok is False:
        diag["error_stage"] = "egress"
        detail = (err_http or out_http or f"rc={rc_http}").strip()[:240]
        return False, diag, f"egress HTTP/TCP probe failed on usb0 (method={egress_method}, rc={rc_http}): {detail}"

    return True, diag, None


def teardown_usbnet_device_side(
    adb_path: str,
    serial: str,
    *,
    prior_wifi_on: Optional[str] = None,
    timeout: int = 15,
    settle_poll_interval: float = 0.5,
) -> dict[str, Any]:
    """Reset device USB gadget back to pure ``adb`` and read back ``sys.usb.state``.

    ``svc usb setFunctions`` tears down the composite RNDIS gadget asynchronously,
    so the old ADB transport can briefly reply ``get-state == "device"`` before
    USB re-enumeration drops and reconnects. Poll ``sys.usb.state`` until it
    settles to ``"adb"`` (re-waiting for ADB reconnect on transient drop) and
    restore WiFi only once the pure-ADB transport is stable, with bounded retry.
    """
    _run_adb(adb_path, serial, ["shell", "svc", "usb", "setFunctions"], timeout=10)
    max_wait = max(2.0, float(timeout))
    deadline = time.monotonic() + max_wait
    _wait_for_adb_device(adb_path, serial, int(max(2, round(max_wait))))

    poll_step = max(0.05, float(settle_poll_interval))
    rc = 1
    state_norm = "unknown"
    err = ""
    max_state_polls = max(2, int(max_wait / poll_step) + 2)
    for attempt in range(max_state_polls):
        rc, state_out, err = _run_adb(
            adb_path, serial, ["shell", "getprop", "sys.usb.state"], timeout=6,
        )
        state_norm = state_out.strip().lower() if rc == 0 and state_out.strip() else "unknown"
        if rc == 0 and state_norm == "adb":
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0 or attempt + 1 >= max_state_polls:
            break
        time.sleep(min(poll_step, remaining))
        rem_after = deadline - time.monotonic()
        if rc != 0 and rem_after > 0:
            _wait_for_adb_device(adb_path, serial, int(max(2, min(6, rem_after))))

    wifi_restore_attempted = prior_wifi_on == "1"
    wifi_restore_ok = True
    wifi_restore_error: Optional[str] = None
    if wifi_restore_attempted:
        if state_norm == "unknown" and time.monotonic() >= deadline:
            wifi_restore_ok = False
            wifi_restore_error = "skipped_device_unreachable_after_teardown_budget"
        else:
            wifi_restore_ok = False
            wifi_deadline = max(deadline, time.monotonic() + 3.0)
            for w_attempt in range(3):
                rc_wifi, out_wifi, err_wifi = _run_adb(
                    adb_path, serial, ["shell", "svc", "wifi", "enable"], timeout=8,
                )
                if rc_wifi == 0:
                    wifi_restore_ok = True
                    wifi_restore_error = None
                    break
                wifi_restore_error = (
                    err_wifi or out_wifi or f"svc wifi enable failed rc={rc_wifi}"
                ).strip()
                remaining = wifi_deadline - time.monotonic()
                if w_attempt + 1 >= 3 or remaining <= 0:
                    break
                time.sleep(min(poll_step, remaining))
                rem_after = wifi_deadline - time.monotonic()
                if rem_after > 0:
                    _wait_for_adb_device(adb_path, serial, int(max(2, min(5, rem_after))))

            if state_norm != "adb":
                rc2, state_out2, err2 = _run_adb(
                    adb_path, serial, ["shell", "getprop", "sys.usb.state"], timeout=6,
                )
                if rc2 == 0 and state_out2.strip():
                    rc = rc2
                    state_norm = state_out2.strip().lower()
                    err = err2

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


def _host_has_exact_session_binding(
    status: Mapping[str, Any],
    *,
    session_id: int,
    generation: Optional[int] = None,
) -> bool:
    """Strictly match a specific ``(session_id, generation)`` in host ``active_bindings``."""
    for row in status.get("active_bindings") or []:
        if not isinstance(row, Mapping):
            continue
        try:
            if int(row.get("session_id", -1)) != int(session_id):
                continue
            if generation is not None and int(row.get("generation", -1)) != int(generation):
                continue
            return True
        except (TypeError, ValueError):
            continue
    return False


def _teardown_usbnet_locked(
    *,
    adb_path: str,
    serial: str,
    session_id: Optional[int],
    generation: Optional[int],
    usb_devpath: Optional[str],
    prior_wifi_on: Optional[str],
    prior_root_uid: Optional[str],
    root_elevated_by_session: bool,
    allow_unroot: bool,
    ledger: UsbNetLedger,
    priv_runner: Optional[Callable[..., Any]] = None,
    script_name: str = "teardown_network",
    script_version: str = "1.0.3",
) -> dict[str, Any]:
    """Internal lock-held dual-side teardown & readback (caller MUST hold device lock).

    Preserves the local ledger entry in ``RELEASING`` with ``local_teardown_confirmed``
    and ``local_teardown_evidence`` per ADR-0066 D5.2 — entry removal happens ONLY
    after control-plane settlement confirmation.
    """
    if session_id is not None:
        ledger.mark_releasing(session_id=session_id, serial=serial)
    else:
        ledger.mark_releasing(serial=serial)

    dev_res = teardown_usbnet_device_side(
        adb_path, serial, prior_wifi_on=prior_wifi_on,
    )
    root_restore = _maybe_restore_unroot_locked(
        adb_path,
        serial,
        prior_root_uid=prior_root_uid,
        root_elevated_by_session=root_elevated_by_session,
        allow_unroot=allow_unroot,
        ledger=ledger,
        exclude_session_id=session_id,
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
            raw_status = run_priv_usbnet(["usbnet-status"], runner=priv_runner)
            host_ok = (
                "STP_USBNET_DISABLED" in (raw_status.get("stderr") or "")
                or not get_usb_net_settings().stp_usb_net_enabled
            )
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

    evidence = {
        "mode": "disarm",
        "readback": readback,
        "kind": kind,
        "success": both_ok,
        "device_usb_state": dev_res["device_usb_state"],
        "host_bridge_detached": bool(host_ok),
        "wifi_restore_attempted": wifi_restore_attempted,
        "wifi_restore_ok": wifi_restore_ok,
        "root_restore_attempted": bool(root_restore.get("attempted", False)),
        "root_restore_ok": bool(root_restore.get("ok", True)),
        "script_name": script_name,
        "script_version": script_version,
    }
    if wifi_restore_error:
        evidence["wifi_restore_error"] = wifi_restore_error
    if root_restore.get("error"):
        evidence["root_restore_error"] = root_restore["error"]

    if session_id is not None:
        ledger.update_entry(
            session_id,
            auto_heal_enabled=False,
            status="RELEASING",
            local_teardown_confirmed=bool(both_ok),
            local_teardown_evidence=evidence if both_ok else None,
        )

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
        "root_restore_attempted": bool(root_restore.get("attempted", False)),
        "root_restore_ok": bool(root_restore.get("ok", True)),
        "root_restore_error": root_restore.get("error"),
        "session_id": session_id,
        "generation": generation,
        "evidence": evidence,
    }


def _bringup_usbnet_locked(
    *,
    adb_path: str,
    serial: str,
    egress: str,
    usb_devpath: str,
    usbnet_grant: str,
    subnet_cidr: str,
    disable_wifi_on_usb_net: bool,
    require_validated: bool,
    priv_runner: Optional[Callable[..., Any]] = None,
    progress_cb: Optional[Callable[[dict[str, Any]], None]] = None,
    devpath_scanner: Optional[Callable[[], dict[str, str]]] = None,
    deadline: Optional[float] = None,
) -> tuple[bool, dict[str, Any], Optional[str], Optional[str]]:
    """Shared lock-held USB-Net bring-up consumed by BOTH initial setup and self-heal.

    Returns ``(ok, metrics_or_diag, error_stage, error_message)``.
    """
    cfg = get_usb_net_settings()

    def _remaining(cap: float, *, floor: float = 1.0) -> float:
        if deadline is None:
            return cap
        rem = deadline - time.monotonic()
        if rem <= 0:
            return 0.0
        return max(floor, min(cap, rem)) if rem >= floor else rem

    if deadline is not None and deadline - time.monotonic() <= 1.0:
        return False, {}, "provision_budget_exhausted", "usb_net end-to-end provisioning budget exhausted before bridge setup"

    if progress_cb:
        progress_cb({"phase": "usbnet_ensure_bridge", "egress": egress})
    br_res = run_priv_usbnet(["usbnet-ensure-bridge", "--egress", egress], runner=priv_runner)
    if not br_res["ok"]:
        return (
            False,
            {},
            "ensure_bridge",
            f"usbnet-ensure-bridge failed: {br_res['stderr'] or br_res['stdout']}",
        )

    was_in_sysfs = False
    if usb_devpath:
        try:
            initial_map = (devpath_scanner or scan_usb_devpaths_by_serial)()
            was_in_sysfs = isinstance(initial_map, Mapping) and serial in initial_map
        except Exception:
            was_in_sysfs = False

    if progress_cb:
        progress_cb({"phase": "usbnet_set_rndis", "serial": serial})
    _run_adb(adb_path, serial, ["shell", "svc", "usb", "setFunctions", "rndis"], timeout=10)
    rndis_wait = _remaining(float(cfg.stp_usb_net_adb_reconnect_timeout_seconds))
    if rndis_wait <= 0 or not _wait_for_adb_device(adb_path, serial, int(max(1, rndis_wait))):
        return (
            False,
            {},
            "rndis_reconnect",
            "device did not reconnect over ADB after switching to RNDIS",
        )

    id_ok, id_err = _verify_reconnected_device_identity(
        adb_path,
        serial,
        usb_devpath,
        devpath_scanner=devpath_scanner,
        require_sysfs_present=was_in_sysfs,
    )
    if not id_ok:
        return (
            False,
            {},
            "rndis_identity_mismatch",
            id_err or "device identity mismatch after switching to RNDIS",
        )

    iface: Optional[str] = None
    iface_wait = _remaining(10.0)
    iface_deadline = time.monotonic() + max(0.0, iface_wait)
    for _ in range(25):
        iface = find_usbnet_iface_for_devpath(usb_devpath)
        if iface:
            break
        remaining = iface_deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.5, remaining))
    if not iface:
        return (
            False,
            {},
            "host_iface_lookup",
            f"host USB-Net interface not found for usb_devpath={usb_devpath!r}",
        )

    if progress_cb:
        progress_cb({"phase": "usbnet_attach", "iface": iface, "usb_devpath": usb_devpath})
    att_res = run_priv_usbnet(
        [
            "usbnet-attach",
            "--grant", usbnet_grant,
            "--iface", iface,
            "--expect-devpath", usb_devpath,
        ],
        runner=priv_runner,
    )
    if not att_res["ok"]:
        return (
            False,
            {"iface": iface},
            "usbnet_attach",
            f"usbnet-attach failed: {att_res['stderr'] or att_res['stdout']}",
        )

    if not _ensure_device_usb0_name(adb_path, serial):
        return (
            False,
            {"iface": iface},
            "device_usb0_name",
            "device side usb0/rndis0 interface did not appear",
        )

    assigned_ip: Optional[str] = None
    ip_wait = _remaining(15.0)
    ip_deadline = time.monotonic() + max(0.0, ip_wait)
    for _ in range(20):
        assigned_ip = _read_device_usb0_ip(adb_path, serial, subnet_cidr)
        if assigned_ip:
            break
        remaining = ip_deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(1.0, remaining))
    if not assigned_ip:
        return (
            False,
            {"iface": iface, "interface": "usb0"},
            "dhcp_ip",
            f"device usb0 failed to obtain DHCP IP in {subnet_cidr}",
        )

    if deadline is not None and deadline - time.monotonic() <= 1.0:
        return (
            False,
            {"iface": iface, "assigned_ip": assigned_ip},
            "provision_budget_exhausted",
            "usb_net end-to-end provisioning budget exhausted before egress verification",
        )

    probe_timeout = int(
        max(1, min(cfg.stp_usb_net_probe_timeout_seconds, _remaining(float(cfg.stp_usb_net_probe_timeout_seconds))))
    )
    if progress_cb:
        progress_cb({"phase": "usbnet_verify_egress", "assigned_ip": assigned_ip})
    ok_net, diag, err_net = _verify_usb0_real_egress(
        adb_path,
        serial,
        gateway_ip=_gateway_from_cidr(subnet_cidr),
        dns_host=cfg.stp_usb_net_dns_probe_host,
        http_url=cfg.stp_usb_net_http_probe_url,
        timeout=probe_timeout,
        disable_wifi_on_usb_net=disable_wifi_on_usb_net,
        require_validated=require_validated,
    )
    merged = {"iface": iface, "assigned_ip": assigned_ip, **diag}
    if not ok_net:
        return (
            False,
            merged,
            str(diag.get("error_stage") or "egress"),
            err_net or "usb0 real egress verification failed",
        )
    return True, merged, None, None


def provision_usbnet_session(
    *,
    adb_path: str,
    serial: str,
    session_id: Optional[int],
    generation: Optional[int],
    usb_devpath: str,
    usbnet_grant: str,
    usbnet_grant_exp: Optional[int] = None,
    egress: str = "direct",
    source: str = "job",
    job_id: Optional[int] = None,
    device_id: Optional[int] = None,
    bridge_name: str = "",
    subnet_cidr: str = "10.200.0.0/22",
    disable_wifi_on_usb_net: bool = True,
    require_validated: bool = False,
    root_budget_seconds: float = _USBNET_ROOT_BUDGET_SECONDS,
    root_max_attempts: int = _USBNET_ROOT_MAX_ATTEMPTS,
    total_budget_seconds: float = 70.0,
    ledger: Optional[UsbNetLedger] = None,
    priv_runner: Optional[Callable[..., Any]] = None,
    progress_cb: Optional[Callable[[dict[str, Any]], None]] = None,
    devpath_scanner: Optional[Callable[[], dict[str, str]]] = None,
    script_version: str = "1.0.3",
) -> dict[str, Any]:
    """Unified USB-Net provisioning core with single device-lock acquisition.

    Order:
    1. Non-mutating fail-closed checks (egress, MTK, host capability, cooldown,
       session metadata).
    2. Acquire single ``device_usbnet_lock(serial)`` FIRST so concurrent teardown
       cannot leave stale pre-lock snapshots.
    3. Under lock: read fresh ``id -u`` / ``ro.debuggable`` / ``wifi_on`` (reject
       non-debuggable BEFORE persisting ledger or mutating device), then persist
       ``PROVISIONING`` recovery obligation BEFORE any root/RNDIS mutation.
    4. Controlled bounded auto-root (idempotent if already root) + EthernetTracker check,
       sharing an end-to-end ``total_budget_seconds`` deadline that preserves rollback headroom.
    5. Shared ``_bringup_usbnet_locked`` (bridge, RNDIS, identity recheck, attach,
       ``usb0``, DHCP, structured real egress verify).
    6. On any post-obligation failure: run lock-held ``_teardown_usbnet_locked``
       (including conditional ``unroot`` if elevated by this session) keeping
       ledger in ``RELEASING`` until control plane confirms settlement.
    """
    egress_norm = (egress or "direct").strip().lower()
    if egress_norm != "direct":
        return {
            "ok": False,
            "error_message": f"usb_net egress={egress_norm!r} is disabled in Phase 1; select a direct usb_net or wifi pool",
            "metrics": {"resource_type": "usb_net", "error_stage": "egress_policy", "rollback_clean": True},
        }

    is_mtk, platform_desc = _detect_mtk_platform(adb_path, serial)
    if not is_mtk:
        return {
            "ok": False,
            "error_message": (
                f"usb_net is restricted to verified MTK devices (detected {platform_desc!r}); "
                "please select a wifi resource pool"
            ),
            "metrics": {
                "resource_type": "usb_net",
                "platform": platform_desc,
                "error_stage": "platform_check",
                "rollback_clean": True,
            },
        }

    host_status = probe_usbnet_host_status(runner=priv_runner)
    if not host_status.get("capability"):
        return {
            "ok": False,
            "error_message": (
                f"host does not expose usb_net capability ({host_status.get('reason')}); "
                "check STP_USB_NET_ENABLED and /etc/stp-usbnet.conf or choose a wifi pool"
            ),
            "metrics": {"resource_type": "usb_net", "error_stage": "host_capability", "rollback_clean": True},
        }

    in_cd, retry_after = is_egress_in_cooldown(egress_norm, host_status, runner=priv_runner)
    if in_cd:
        return {
            "ok": False,
            "error_message": f"usb_net egress {egress_norm!r} is in teardown cooldown (retry after {retry_after}s)",
            "metrics": {
                "resource_type": "usb_net",
                "retry_after_seconds": retry_after,
                "error_stage": "egress_cooldown",
                "rollback_clean": True,
            },
        }

    if session_id is None or generation is None or not usb_devpath or not usbnet_grant:
        return {
            "ok": False,
            "error_message": "usb_net session metadata/usbnet_grant missing from job claim payload",
            "metrics": {"resource_type": "usb_net", "error_stage": "session_metadata", "rollback_clean": True},
        }

    sid = int(session_id)
    gen = int(generation)
    real_source = str(source or ("job" if job_id is not None else "manual")).strip() or "job"
    store = ledger or UsbNetLedger()

    with device_usbnet_lock(serial, ledger_path=store.path):
        # Capture pre-flight device snapshot strictly INSIDE device lock so a concurrent
        # teardown finishing `svc wifi enable` / `adb unroot` cannot poison the baseline.
        is_root_before, prior_root_uid = _read_device_id_u(adb_path, serial)
        if not is_root_before:
            debuggable = _read_device_debuggable(adb_path, serial)
            if debuggable != "1":
                return {
                    "ok": False,
                    "error_message": (
                        f"usb_net requires rooted device (id -u == 0) or ro.debuggable=1 test firmware "
                        f"(id -u={prior_root_uid!r}, ro.debuggable={debuggable!r}); please switch to a wifi resource pool"
                    ),
                    "metrics": {
                        "resource_type": "usb_net",
                        "session_id": sid,
                        "error_stage": "root_unsupported",
                        "prior_root_uid": prior_root_uid,
                        "debuggable": debuggable,
                        "rollback_clean": True,
                    },
                }

        prior_wifi_on = _read_device_wifi_on(adb_path, serial)
        provision_deadline = (
            time.monotonic() + max(10.0, float(total_budget_seconds))
            if total_budget_seconds and float(total_budget_seconds) > 0
            else None
        )

        # Persist recovery obligation BEFORE mutating adbd root or USB mode (ADR-0066 D4.3 & D5.1)
        reg = store.register_provisioning(
            session_id=sid,
            generation=gen,
            serial=serial,
            usb_devpath=usb_devpath,
            egress=egress_norm,
            source=real_source,
            job_id=job_id,
            device_id=device_id,
            bridge_name=bridge_name,
            subnet_cidr=subnet_cidr,
            usbnet_grant=usbnet_grant,
            usbnet_grant_exp=int(usbnet_grant_exp) if usbnet_grant_exp else None,
            disable_wifi_on_usb_net=disable_wifi_on_usb_net,
            prior_wifi_on=prior_wifi_on,
            prior_root_uid=prior_root_uid,
            root_elevated_by_session=False,
            require_validated=require_validated,
            provisioner_pid=os.getpid(),
        )
        preserved_wifi = reg.get("prior_wifi_on")
        preserved_root_uid = reg.get("prior_root_uid")
        root_elevated = bool(reg.get("root_elevated_by_session"))

        def _fail_with_rollback(
            stage: str,
            message: str,
            extra: Optional[Mapping[str, Any]] = None,
        ) -> dict[str, Any]:
            td = _teardown_usbnet_locked(
                adb_path=adb_path,
                serial=serial,
                session_id=sid,
                generation=gen,
                usb_devpath=usb_devpath,
                prior_wifi_on=preserved_wifi,
                prior_root_uid=preserved_root_uid,
                root_elevated_by_session=root_elevated,
                allow_unroot=True,
                ledger=store,
                priv_runner=priv_runner,
                script_name="setup_network",
                script_version=script_version,
            )
            metrics_out: dict[str, Any] = {
                "resource_type": "usb_net",
                "session_id": sid,
                "generation": gen,
                "source": real_source,
                "error_stage": stage,
                "prior_wifi_on": preserved_wifi,
                "prior_root_uid": preserved_root_uid,
                "root_elevated_by_session": root_elevated,
                "rollback_clean": bool(td["success"]),
                "rollback_evidence": td["evidence"],
            }
            if extra:
                metrics_out.update(dict(extra))
            return {
                "ok": False,
                "error_message": message,
                "rollback_clean": bool(td["success"]),
                "evidence": td["evidence"],
                "metrics": metrics_out,
            }

        # Controlled automatic root preparation (idempotent when already root)
        if not is_root_before:
            if progress_cb:
                progress_cb({"phase": "usbnet_ensure_root", "serial": serial})
            store.update_entry(sid, root_elevation_attempted=True)
        root_res = ensure_usbnet_device_root(
            adb_path,
            serial,
            expected_usb_devpath=usb_devpath,
            budget_seconds=root_budget_seconds,
            max_attempts=root_max_attempts,
            deadline=provision_deadline,
            devpath_scanner=devpath_scanner,
        )
        if not root_res["ok"]:
            return _fail_with_rollback(
                "root_prepare",
                str(root_res.get("error") or "usb_net controlled adb root failed"),
                {"root_prep": root_res},
            )
        if root_res.get("elevated"):
            root_elevated = True
            store.update_entry(sid, root_elevated_by_session=True)

        # EthernetTracker check AFTER real root verified
        rc_eth, eth_out, _ = _run_adb(adb_path, serial, ["shell", "dumpsys", "ethernet"], timeout=8)
        eth_text = (eth_out or "").lower()
        if rc_eth != 0 or ("ethernet state: enabled" not in eth_text and "isstarted: true" not in eth_text):
            return _fail_with_rollback(
                "ethernet_check",
                "device EthernetTracker is not enabled (dumpsys ethernet); please switch to a wifi pool",
                {"root_prep": root_res},
            )

        ok_up, up_diag, err_stage, err_msg = _bringup_usbnet_locked(
            adb_path=adb_path,
            serial=serial,
            egress=egress_norm,
            usb_devpath=usb_devpath,
            usbnet_grant=usbnet_grant,
            subnet_cidr=subnet_cidr,
            disable_wifi_on_usb_net=disable_wifi_on_usb_net,
            require_validated=require_validated,
            priv_runner=priv_runner,
            progress_cb=progress_cb,
            devpath_scanner=devpath_scanner,
            deadline=provision_deadline,
        )
        if not ok_up:
            return _fail_with_rollback(
                err_stage or "bringup",
                err_msg or "usb_net bring-up failed",
                {"root_prep": root_res, **up_diag},
            )

        # Guard against concurrent release arriving before we acquired/updated ACTIVE
        latest = store.get_entry(sid)
        if not latest or latest.get("status") == "RELEASING" or latest.get("auto_heal_enabled") is False:
            return _fail_with_rollback(
                "concurrently_released",
                "usb_net session was marked releasing concurrently during provisioning",
                {"root_prep": root_res, **up_diag},
            )

        final_wifi = preserved_wifi if preserved_wifi is not None else up_diag.get("prior_wifi_on")
        store.update_entry(
            sid,
            status="ACTIVE",
            assigned_ip=up_diag.get("assigned_ip"),
            prior_wifi_on=final_wifi,
            prior_root_uid=preserved_root_uid,
            root_elevated_by_session=root_elevated,
            local_teardown_confirmed=False,
            local_teardown_evidence=None,
        )
        return {
            "ok": True,
            "metrics": {
                "resource_type": "usb_net",
                "egress": egress_norm,
                "source": real_source,
                "session_id": sid,
                "generation": gen,
                "usb_devpath": usb_devpath,
                "prior_wifi_on": final_wifi,
                "prior_root_uid": preserved_root_uid,
                "root_elevated_by_session": root_elevated,
                "root_prep": root_res,
                **up_diag,
            },
        }


def teardown_usbnet_session(
    *,
    adb_path: str,
    serial: str,
    session_id: Optional[int] = None,
    generation: Optional[int] = None,
    usb_devpath: Optional[str] = None,
    prior_wifi_on: Optional[str] = None,
    prior_root_uid: Optional[str] = None,
    root_elevated_by_session: Optional[bool] = None,
    allow_unroot: bool = True,
    ledger: Optional[UsbNetLedger] = None,
    priv_runner: Optional[Callable[..., Any]] = None,
    script_name: str = "teardown_network",
    script_version: str = "1.0.3",
) -> dict[str, Any]:
    """Execute serialized dual-side teardown & readback for a ``usb_net`` session.

    With ``session_id=None`` every tracked session for ``serial`` is torn down
    (#4604): all rows are marked ``RELEASING`` before the device lock (revoking
    auto-heal), the newest ``ACTIVE`` row drives device-side teardown/unroot, and
    every remaining tracked ``(session_id, generation)`` binding is detached and
    recorded in the ledger.
    """
    store = ledger or UsbNetLedger()
    multi_session = session_id is None
    pre_entries = store.get_by_serial(serial) if multi_session else []
    root_was_explicit = root_elevated_by_session is not None
    # Mark RELEASING BEFORE acquiring device lock & touching hardware (ADR-0066 D5.2)
    tracked_entries = store.mark_releasing(session_id=session_id, serial=serial)
    matched_entry: Optional[dict[str, Any]] = None
    extra_entries: list[dict[str, Any]] = []
    if tracked_entries:
        if not multi_session:
            matched_entry = next(
                (e for e in tracked_entries if e.get("session_id") == int(session_id)),
                tracked_entries[0],
            )
        else:
            pre_status: dict[int, str] = {}
            for row in pre_entries:
                try:
                    pre_status[int(row.get("session_id"))] = str(row.get("status") or "")
                except (TypeError, ValueError):
                    continue

            def _entry_sid(entry: dict[str, Any]) -> int:
                try:
                    return int(entry.get("session_id"))
                except (TypeError, ValueError):
                    return -1

            active = [e for e in tracked_entries if pre_status.get(_entry_sid(e)) == "ACTIVE"]
            matched_entry = max(active or tracked_entries, key=_entry_sid)
            session_id = matched_entry.get("session_id")
            extra_entries = [e for e in tracked_entries if e is not matched_entry]
        if generation is None:
            generation = matched_entry.get("generation")
        if not usb_devpath:
            usb_devpath = matched_entry.get("usb_devpath")
        if prior_wifi_on is None:
            prior_wifi_on = matched_entry.get("prior_wifi_on")
        if prior_root_uid is None:
            prior_root_uid = matched_entry.get("prior_root_uid")
        if root_elevated_by_session is None:
            root_elevated_by_session = bool(matched_entry.get("root_elevated_by_session"))
        if multi_session and extra_entries:
            all_entries = [matched_entry, *extra_entries]
            if prior_wifi_on is None:
                prior_wifi_on = next(
                    (e.get("prior_wifi_on") for e in all_entries if e.get("prior_wifi_on") is not None),
                    None,
                )
            if prior_root_uid in (None, "", "0"):
                elevated_prior = next(
                    (
                        e.get("prior_root_uid") for e in all_entries
                        if e.get("root_elevated_by_session") is True
                        and e.get("prior_root_uid") not in (None, "", "0")
                    ),
                    None,
                )
                if elevated_prior is not None:
                    prior_root_uid = elevated_prior
                elif prior_root_uid is None:
                    prior_root_uid = next(
                        (e.get("prior_root_uid") for e in all_entries if e.get("prior_root_uid") is not None),
                        None,
                    )
            if not root_was_explicit and any(
                e.get("root_elevated_by_session") is True for e in extra_entries
            ):
                root_elevated_by_session = True

    with device_usbnet_lock(serial, ledger_path=store.path):
        result = _teardown_usbnet_locked(
            adb_path=adb_path,
            serial=serial,
            session_id=session_id,
            generation=generation,
            usb_devpath=usb_devpath,
            prior_wifi_on=prior_wifi_on,
            prior_root_uid=prior_root_uid,
            root_elevated_by_session=bool(root_elevated_by_session),
            allow_unroot=allow_unroot,
            ledger=store,
            priv_runner=priv_runner,
            script_name=script_name,
            script_version=script_version,
        )
        if not extra_entries:
            return result
        device_state = str(result.get("device_usb_state") or "")
        extra_ok = True
        for entry in extra_entries:
            raw_sid = entry.get("session_id")
            raw_gen = entry.get("generation")
            if raw_sid is None or raw_gen is None:
                continue
            try:
                esid = int(raw_sid)
                egen = int(raw_gen)
            except (TypeError, ValueError):
                continue
            det_args = [
                "usbnet-detach",
                "--session-id", str(esid),
                "--generation", str(egen),
            ]
            if entry.get("usb_devpath"):
                det_args.extend(["--expect-devpath", str(entry["usb_devpath"])])
            det = run_priv_usbnet(det_args, runner=priv_runner)
            det_ok = bool(det["ok"] or "STP_USBNET_DISABLED" in (det.get("stderr") or ""))
            if not det_ok:
                extra_ok = False
            extra_clear = bool(
                det_ok
                and result.get("success") is True
                and device_state == "adb"
            )
            extra_evidence = {
                "mode": "disarm",
                "readback": "clear" if extra_clear else "footprint",
                "kind": "ok" if extra_clear else "footprint",
                "success": extra_clear,
                "device_usb_state": device_state,
                "host_bridge_detached": bool(det_ok and result.get("host_bridge_detached")),
                "wifi_restore_attempted": bool(result.get("wifi_restore_attempted", False)),
                "wifi_restore_ok": bool(result.get("wifi_restore_ok", True)),
                "root_restore_attempted": bool(result.get("root_restore_attempted", False)),
                "root_restore_ok": bool(result.get("root_restore_ok", True)),
                "script_name": script_name,
                "script_version": script_version,
                "primary_session_id": session_id,
                "extra_session_detach": True,
            }
            store.update_entry(
                esid,
                auto_heal_enabled=False,
                status="RELEASING",
                local_teardown_confirmed=extra_clear,
                local_teardown_evidence=extra_evidence if extra_clear else None,
            )
        if extra_ok:
            return result
        overall = dict(result)
        overall["success"] = False
        overall["host_bridge_detached"] = False
        if overall.get("readback") == "clear":
            overall["readback"] = "footprint"
            overall["kind"] = "footprint"
        evidence = dict(overall.get("evidence") or {})
        evidence.update({
            "success": False,
            "readback": overall.get("readback"),
            "kind": overall.get("kind"),
            "host_bridge_detached": False,
        })
        overall["evidence"] = evidence
        if session_id is not None:
            store.update_entry(
                int(session_id),
                local_teardown_confirmed=False,
                local_teardown_evidence=None,
            )
        return overall


def confirm_usbnet_session_settled(
    ledger: UsbNetLedger,
    *,
    session_id: int,
    generation: int,
    serial: Optional[str] = None,
    require_local_confirmed: bool = True,
) -> bool:
    """Clear a matching local ``RELEASING`` ledger row ONLY after control-plane settlement.

    Never mutates device USB state and never removes a different generation or
    an ``ACTIVE``/``PROVISIONING`` entry.
    """
    entry = ledger.get_entry(session_id)
    if not entry:
        return False
    try:
        if int(entry.get("generation", -1)) != int(generation):
            return False
    except (TypeError, ValueError):
        return False
    if entry.get("status") != "RELEASING":
        return False
    if require_local_confirmed and entry.get("local_teardown_confirmed") is not True:
        return False
    target_serial = serial or str(entry.get("serial") or "")
    if not target_serial:
        return ledger.remove_entry_if_matches(
            session_id,
            generation=generation,
            expected_statuses={"RELEASING"},
            require_local_confirmed=require_local_confirmed,
        )
    with device_usbnet_lock(target_serial, ledger_path=ledger.path):
        return ledger.remove_entry_if_matches(
            session_id,
            generation=generation,
            expected_statuses={"RELEASING"},
            require_local_confirmed=require_local_confirmed,
        )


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


_STALE_PROVISIONING_SECONDS = 600.0
_REAL_MONOTONIC = time.monotonic


def _pid_is_dead(pid: Any) -> bool:
    """Return True iff ``pid`` is a positive integer that no longer refers to a live process."""
    try:
        pid_i = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_i <= 0:
        return False
    try:
        os.kill(pid_i, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    except OSError:
        return False
    stat_path = Path(f"/proc/{pid_i}/stat")
    if stat_path.is_file():
        try:
            raw = stat_path.read_text(encoding="utf-8", errors="ignore")
            rparen = raw.rfind(")")
            if rparen >= 0:
                rest = raw[rparen + 1 :].strip().split()
                if rest and rest[0] == "Z":
                    return True
        except OSError:
            pass
    return False


def _is_dead_provisioner(entry: Mapping[str, Any], *, now_ts: float) -> bool:
    """Identify a crashed or abandoned ``PROVISIONING`` ledger entry."""
    pid = entry.get("provisioner_pid")
    if pid is not None and _pid_is_dead(pid):
        return True
    try:
        updated_at = float(entry.get("updated_at") or entry.get("created_at") or 0.0)
    except (TypeError, ValueError):
        updated_at = 0.0
    if updated_at > 0.0 and (now_ts - updated_at) >= _STALE_PROVISIONING_SECONDS:
        return True
    return False


class UsbNetRuntimeCoordinator:
    """Non-blocking heartbeat coordinator for revokes, releases, reconciliation & self-heal.

    ADR-0066 v2.2 D5.2: ``handle_heartbeat_response`` never blocks the heartbeat
    loop on ADB / ``stp-agent-priv`` / HTTP calls. All per-device work is grouped
    by ``serial``, deduplicated while in-flight, and executed on a bounded daemon
    worker pool (default ``max_workers=4``).
    """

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
        max_workers: int = 4,
        sync_execution: bool = False,
    ) -> None:
        self.api_url = api_url
        self.host_id = host_id
        self.adb_path = adb_path
        self.ledger = ledger or UsbNetLedger()
        self.priv_runner = priv_runner
        self.clock = clock
        self.wall_clock = wall_clock
        self._max_workers = max(1, int(max_workers))
        self._sync_execution = bool(sync_execution)
        self._state_lock = threading.Lock()
        self._idle_cond = threading.Condition(self._state_lock)
        self._inflight_serials: set[str] = set()
        self._pending_by_serial: dict[str, dict[str, Any]] = {}
        self._active_workers: int = 0

    def collect_heartbeat_payload(self) -> dict[str, Any]:
        return collect_usbnet_heartbeat_fields(runner=self.priv_runner)

    def wait_idle(self, timeout: Optional[float] = None) -> bool:
        """Wait until all queued and in-flight per-serial background tasks complete."""
        deadline = None if timeout is None else (_REAL_MONOTONIC() + max(0.0, float(timeout)))
        with self._idle_cond:
            while self._active_workers > 0 or self._pending_by_serial:
                if deadline is not None:
                    remaining = deadline - _REAL_MONOTONIC()
                    if remaining <= 0:
                        return False
                    self._idle_cond.wait(timeout=remaining)
                else:
                    self._idle_cond.wait()
            return True

    @staticmethod
    def _merge_session_rows(existing: list[dict[str, Any]], incoming: list[dict[str, Any]]) -> list[dict[str, Any]]:
        merged: list[dict[str, Any]] = list(existing)
        seen = {
            (r.get("session_id"), r.get("generation"), r.get("resource_type"))
            for r in existing
        }
        for row in incoming:
            key = (row.get("session_id"), row.get("generation"), row.get("resource_type"))
            if key not in seen:
                seen.add(key)
                merged.append(row)
        return merged

    def handle_heartbeat_response(
        self,
        response: Optional[Mapping[str, Any]],
        devices: list[dict[str, Any]],
    ) -> None:
        """Schedule per-serial work asynchronously without blocking the heartbeat thread."""
        if not isinstance(response, Mapping):
            return
        online_serials = {
            str(d["serial"])
            for d in devices
            if isinstance(d, Mapping) and d.get("adb_connected") is True and d.get("serial")
        }

        revokes_by_serial: dict[str, list[dict[str, Any]]] = {}
        raw_revokes = response.get("pending_usbnet_revokes")
        if isinstance(raw_revokes, list):
            for item in raw_revokes:
                if not isinstance(item, Mapping):
                    continue
                serial = item.get("device_serial")
                if item.get("session_id") is None or item.get("generation") is None or not isinstance(serial, str) or not serial:
                    continue
                revokes_by_serial.setdefault(serial, []).append(dict(item))

        releases_by_serial: dict[str, list[dict[str, Any]]] = {}
        raw_releases = response.get("pending_manual_network_releases")
        if isinstance(raw_releases, list):
            for item in raw_releases:
                if not isinstance(item, Mapping):
                    continue
                serial = item.get("serial")
                if (
                    item.get("session_id") is None
                    or item.get("generation") is None
                    or not isinstance(serial, str)
                    or serial not in online_serials
                ):
                    continue
                releases_by_serial.setdefault(serial, []).append(dict(item))

        ledger_serials: set[str] = set()
        for entry in self.ledger.list_entries():
            serial = str(entry.get("serial") or "").strip()
            if serial:
                ledger_serials.add(serial)

        target_serials = sorted(
            set(revokes_by_serial.keys()) | set(releases_by_serial.keys()) | ledger_serials
        )
        if not target_serials:
            return

        to_spawn: list[tuple[str, dict[str, Any]]] = []
        for serial in target_serials:
            work = {
                "revokes": revokes_by_serial.get(serial, []),
                "releases": releases_by_serial.get(serial, []),
                "online": serial in online_serials,
            }
            if self._sync_execution:
                self._run_serial_work(serial, work)
                continue
            with self._idle_cond:
                prev = self._pending_by_serial.get(serial)
                if prev is not None:
                    work = {
                        "revokes": self._merge_session_rows(prev["revokes"], work["revokes"]),
                        "releases": self._merge_session_rows(prev["releases"], work["releases"]),
                        "online": work["online"],
                    }
                self._pending_by_serial[serial] = work
                if serial not in self._inflight_serials and self._active_workers < self._max_workers:
                    next_work = self._pending_by_serial.pop(serial)
                    self._inflight_serials.add(serial)
                    self._active_workers += 1
                    to_spawn.append((serial, next_work))

        for serial, work in to_spawn:
            t = threading.Thread(
                target=self._worker_loop,
                args=(serial, work),
                name=f"usbnet-rt-{_safe_serial_slug(serial)}",
                daemon=True,
            )
            t.start()

    def _worker_loop(self, serial: str, work: dict[str, Any]) -> None:
        cur_serial: Optional[str] = serial
        cur_work: Optional[dict[str, Any]] = work
        while cur_serial is not None and cur_work is not None:
            try:
                self._run_serial_work(cur_serial, cur_work)
            except Exception:
                logger.exception("usbnet_runtime_worker_failed serial=%s", cur_serial)
            finally:
                next_serial: Optional[str] = None
                next_work: Optional[dict[str, Any]] = None
                with self._idle_cond:
                    self._inflight_serials.discard(cur_serial)
                    for cand_serial in list(self._pending_by_serial.keys()):
                        if cand_serial not in self._inflight_serials:
                            next_serial = cand_serial
                            next_work = self._pending_by_serial.pop(cand_serial)
                            self._inflight_serials.add(cand_serial)
                            break
                    if next_serial is None:
                        self._active_workers -= 1
                        self._idle_cond.notify_all()
                cur_serial = next_serial
                cur_work = next_work

    def _run_serial_work(self, serial: str, work: Mapping[str, Any]) -> None:
        online_serials = {serial} if work.get("online") else set()
        handled_keys: set[tuple[int, int]] = set()
        self._process_pending_revokes(
            work.get("revokes") or [],
            handled_keys=handled_keys,
        )
        self._process_pending_manual_releases(
            work.get("releases") or [],
            online_serials=online_serials,
            handled_keys=handled_keys,
        )
        self._reconcile_local_ledger_entries(
            online_serials=online_serials,
            skip_keys=handled_keys,
            target_serial=serial,
        )
        self._run_bounded_self_heal(
            online_serials=online_serials,
            target_serial=serial,
        )

    def _process_pending_revokes(
        self,
        rows: Any,
        *,
        handled_keys: Optional[set[tuple[int, int]]] = None,
    ) -> None:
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
            sid_i = int(sid)
            gen_i = int(gen)
            if handled_keys is not None:
                handled_keys.add((sid_i, gen_i))
            self.ledger.mark_releasing(session_id=sid_i, serial=serial)
            with device_usbnet_lock(serial, ledger_path=self.ledger.path):
                res = run_priv_usbnet(
                    [
                        "usbnet-revoke",
                        "--session-id", str(sid_i),
                        "--generation", str(gen_i),
                        "--serial", serial,
                    ],
                    runner=self.priv_runner,
                )
            if res["ok"] or "STP_USBNET_DISABLED" in (res.get("stderr") or ""):
                ack_ok = True
                if self.api_url:
                    try:
                        api_client.ack_usbnet_revoke(
                            self.api_url,
                            sid_i,
                            host_id=self.host_id,
                            generation=gen_i,
                        )
                    except Exception as exc:
                        ack_ok = False
                        logger.warning(
                            "usbnet_revoke_ack_failed session=%s err=%s", sid_i, exc,
                        )
                if ack_ok:
                    confirm_usbnet_session_settled(
                        self.ledger,
                        session_id=sid_i,
                        generation=gen_i,
                        serial=serial,
                        require_local_confirmed=False,
                    )
            else:
                logger.warning(
                    "usbnet_revoke_exec_failed session=%s serial=%s rc=%s err=%s",
                    sid_i, serial, res["rc"], res["stderr"],
                )

    def _process_pending_manual_releases(
        self,
        rows: Any,
        *,
        online_serials: set[str],
        handled_keys: Optional[set[tuple[int, int]]] = None,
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
            sid_i = int(sid)
            gen_i = int(gen)
            if rtype == "wifi":
                res = _rollback_manual_wifi(
                    self.adb_path, serial, item.get("prior_network_snapshot"),
                )
                confirmed = bool(res.get("confirmed"))
                err_msg = res.get("error")
                evidence = res
            elif rtype == "usb_net":
                if handled_keys is not None:
                    handled_keys.add((sid_i, gen_i))
                existing = self.ledger.get_entry(sid_i)
                snap = item.get("prior_network_snapshot")
                snap_map = snap if isinstance(snap, Mapping) else {}
                if (
                    existing is not None
                    and existing.get("status") == "RELEASING"
                    and int(existing.get("generation", -1)) == gen_i
                    and existing.get("local_teardown_confirmed") is True
                    and isinstance(existing.get("local_teardown_evidence"), dict)
                ):
                    confirmed = True
                    err_msg = None
                    evidence = dict(existing["local_teardown_evidence"])
                else:
                    prior_wifi = snap_map.get("prior_wifi_on")
                    prior_root = snap_map.get("prior_root_uid")
                    root_elev = snap_map.get("root_elevated_by_session")
                    res = teardown_usbnet_session(
                        adb_path=self.adb_path,
                        serial=serial,
                        session_id=sid_i,
                        generation=gen_i,
                        usb_devpath=item.get("usb_devpath"),
                        prior_wifi_on=str(prior_wifi) if prior_wifi in {"0", "1", 0, 1} else None,
                        prior_root_uid=str(prior_root) if prior_root is not None else None,
                        root_elevated_by_session=bool(root_elev) if root_elev is not None else None,
                        ledger=self.ledger,
                        priv_runner=self.priv_runner,
                    )
                    confirmed = bool(res.get("success"))
                    err_msg = res.get("wifi_restore_error") or res.get("host_detail") or None
                    evidence = dict(res.get("evidence") or res)
            else:
                continue

            if not self.api_url:
                continue
            try:
                resp = api_client.report_manual_network_release(
                    self.api_url,
                    sid_i,
                    host_id=self.host_id,
                    generation=gen_i,
                    confirmed=confirmed,
                    evidence=evidence,
                    error_message=err_msg,
                )
                # ADR-0066 v2.2 D5.2: fail-closed — require explicit status == "RELEASED"
                # from the control plane before removing local RELEASING row.
                settled = isinstance(resp, Mapping) and resp.get("status") == "RELEASED"
                if confirmed and settled and rtype == "usb_net":
                    confirm_usbnet_session_settled(
                        self.ledger,
                        session_id=sid_i,
                        generation=gen_i,
                        serial=serial,
                        require_local_confirmed=False,
                    )
                elif confirmed and not settled and rtype == "usb_net":
                    logger.warning(
                        "manual_network_release_unconfirmed_settlement session=%s resp=%r",
                        sid_i, resp,
                    )
            except Exception as exc:
                logger.warning(
                    "manual_network_release_report_failed session=%s err=%s", sid_i, exc,
                )

    def _reconcile_local_ledger_entries(
        self,
        *,
        online_serials: set[str],
        skip_keys: set[tuple[int, int]],
        target_serial: Optional[str] = None,
    ) -> None:
        """Recover crashed ``PROVISIONING`` rows and replay settlement for ``RELEASING`` rows.

        Enforces ADR-0066 D5.2: never deletes a local row until the control plane
        confirms ``status == "RELEASED"``, and never resets device USB or detaches a
        newer active session on the same serial.
        """
        entries = self.ledger.list_entries()
        if not entries:
            return
        now_ts = self.wall_clock()
        for entry in entries:
            raw_sid = entry.get("session_id")
            raw_gen = entry.get("generation")
            serial = str(entry.get("serial") or "").strip()
            if raw_sid is None or raw_gen is None or not serial:
                continue
            if target_serial is not None and serial != target_serial:
                continue
            try:
                sid = int(raw_sid)
                gen = int(raw_gen)
            except (TypeError, ValueError):
                continue
            if (sid, gen) in skip_keys:
                continue

            status = str(entry.get("status") or "")

            # 1) Crashed / abandoned PROVISIONING recovery
            if status == "PROVISIONING":
                if not _is_dead_provisioner(entry, now_ts=now_ts):
                    continue
                has_newer = self.ledger.has_other_active_for_serial(serial, exclude_session_id=sid)
                if not has_newer and serial not in online_serials:
                    continue
                with device_usbnet_lock(serial, ledger_path=self.ledger.path):
                    latest = self.ledger.get_entry(sid)
                    if (
                        not latest
                        or latest.get("status") != "PROVISIONING"
                        or int(latest.get("generation", -1)) != gen
                        or not _is_dead_provisioner(latest, now_ts=now_ts)
                    ):
                        continue
                    if self.ledger.has_other_active_for_serial(serial, exclude_session_id=sid):
                        self.ledger.mark_releasing(session_id=sid, serial=serial)
                        det = run_priv_usbnet(
                            [
                                "usbnet-detach",
                                "--session-id", str(sid),
                                "--generation", str(gen),
                            ],
                            runner=self.priv_runner,
                        )
                        if det["ok"] or "STP_USBNET_DISABLED" in (det.get("stderr") or ""):
                            # Invariant: DB partial unique index `uq_device_network_session_active_per_device`
                            # guarantees the superseded session is already `RELEASED` on the control plane,
                            # so `report_manual_network_release_sync` returns idempotent `200 RELEASED`
                            # without passing this delegated marker through `probe_result_policy`.
                            self.ledger.update_entry(
                                sid,
                                auto_heal_enabled=False,
                                status="RELEASING",
                                local_teardown_confirmed=True,
                                local_teardown_evidence={
                                    "mode": "disarm",
                                    "readback": "clear",
                                    "kind": "ok",
                                    "success": True,
                                    "device_usb_state": "delegated_to_newer_session",
                                    "host_bridge_detached": True,
                                    "superseded_by_newer_session": True,
                                    "recovered_from_crashed_provisioning": True,
                                },
                            )
                    else:
                        _teardown_usbnet_locked(
                            adb_path=self.adb_path,
                            serial=serial,
                            session_id=sid,
                            generation=gen,
                            usb_devpath=latest.get("usb_devpath"),
                            prior_wifi_on=latest.get("prior_wifi_on"),
                            prior_root_uid=latest.get("prior_root_uid"),
                            root_elevated_by_session=bool(latest.get("root_elevated_by_session")),
                            allow_unroot=True,
                            ledger=self.ledger,
                            priv_runner=self.priv_runner,
                        )
                entry = self.ledger.get_entry(sid) or {}
                status = str(entry.get("status") or "")

            if status != "RELEASING":
                continue

            # 2) Ensure local teardown confirmation/readback for legacy or mid-crash RELEASING rows
            local_confirmed = entry.get("local_teardown_confirmed") is True
            local_evidence = (
                entry.get("local_teardown_evidence")
                if isinstance(entry.get("local_teardown_evidence"), dict)
                else None
            )
            if not local_confirmed or not local_evidence:
                has_newer = self.ledger.has_other_active_for_serial(serial, exclude_session_id=sid)
                if not has_newer and serial not in online_serials:
                    continue
                with device_usbnet_lock(serial, ledger_path=self.ledger.path):
                    latest = self.ledger.get_entry(sid)
                    if (
                        not latest
                        or latest.get("status") != "RELEASING"
                        or int(latest.get("generation", -1)) != gen
                    ):
                        continue
                    if (
                        latest.get("local_teardown_confirmed") is True
                        and isinstance(latest.get("local_teardown_evidence"), dict)
                    ):
                        local_confirmed = True
                        local_evidence = dict(latest["local_teardown_evidence"])
                    elif self.ledger.has_other_active_for_serial(serial, exclude_session_id=sid):
                        # Newer ACTIVE/PROVISIONING session owns USB; only detach old (sid, gen).
                        # Under DB partial unique index `uq_device_network_session_active_per_device`,
                        # the old session is guaranteed already `RELEASED` on the control plane, so
                        # release-report returns idempotent `200 RELEASED` without invoking probe policy.
                        det = run_priv_usbnet(
                            [
                                "usbnet-detach",
                                "--session-id", str(sid),
                                "--generation", str(gen),
                            ],
                            runner=self.priv_runner,
                        )
                        host_status = probe_usbnet_host_status(runner=self.priv_runner)
                        exact_still_bound = _host_has_exact_session_binding(
                            host_status, session_id=sid, generation=gen,
                        )
                        if (det["ok"] or "STP_USBNET_DISABLED" in (det.get("stderr") or "")) and not exact_still_bound:
                            local_evidence = {
                                "mode": "disarm",
                                "readback": "clear",
                                "kind": "ok",
                                "success": True,
                                "device_usb_state": "delegated_to_newer_session",
                                "host_bridge_detached": True,
                                "superseded_by_newer_session": True,
                            }
                            local_confirmed = True
                            self.ledger.update_entry(
                                sid,
                                auto_heal_enabled=False,
                                status="RELEASING",
                                local_teardown_confirmed=True,
                                local_teardown_evidence=local_evidence,
                            )
                    else:
                        # Non-mutating dual-side readback first (handles legacy .84 RELEASING without USB reset)
                        dev_state = _read_device_usb_state(self.adb_path, serial)
                        host_status = probe_usbnet_host_status(runner=self.priv_runner)
                        host_clear = (
                            (not host_status.get("capability") and "STP_USBNET_DISABLED" in str(host_status.get("reason") or ""))
                            or (
                                bool(host_status.get("capability"))
                                and not _host_has_exact_session_binding(host_status, session_id=sid, generation=gen)
                            )
                        )
                        if dev_state == "adb" and host_clear:
                            # Sync wrapper revocation idempotently; do not reset USB gadget
                            det_args = [
                                "usbnet-detach",
                                "--session-id", str(sid),
                                "--generation", str(gen),
                            ]
                            if latest.get("usb_devpath"):
                                det_args.extend(["--expect-devpath", str(latest["usb_devpath"])])
                            det = run_priv_usbnet(det_args, runner=self.priv_runner)
                            if det["ok"] or "STP_USBNET_DISABLED" in (det.get("stderr") or ""):
                                wifi_restore_attempted = False
                                wifi_restore_ok = True
                                if latest.get("prior_wifi_on") == "1":
                                    cur_wifi = _read_device_wifi_on(self.adb_path, serial)
                                    if cur_wifi == "0":
                                        wifi_restore_attempted = True
                                        rc_w, _out_w, _err_w = _run_adb(
                                            self.adb_path, serial, ["shell", "svc", "wifi", "enable"], timeout=8,
                                        )
                                        wifi_restore_ok = rc_w == 0
                                root_restore = _maybe_restore_unroot_locked(
                                    self.adb_path,
                                    serial,
                                    prior_root_uid=latest.get("prior_root_uid"),
                                    root_elevated_by_session=bool(latest.get("root_elevated_by_session")),
                                    allow_unroot=True,
                                    ledger=self.ledger,
                                    exclude_session_id=sid,
                                )
                                if wifi_restore_ok:
                                    local_evidence = {
                                        "mode": "disarm",
                                        "readback": "clear",
                                        "kind": "ok",
                                        "success": True,
                                        "device_usb_state": "adb",
                                        "host_bridge_detached": True,
                                        "reconciled_readback": True,
                                        "wifi_restore_attempted": wifi_restore_attempted,
                                        "wifi_restore_ok": True,
                                        "root_restore_attempted": bool(root_restore.get("attempted", False)),
                                        "root_restore_ok": bool(root_restore.get("ok", True)),
                                    }
                                    local_confirmed = True
                                    self.ledger.update_entry(
                                        sid,
                                        auto_heal_enabled=False,
                                        status="RELEASING",
                                        local_teardown_confirmed=True,
                                        local_teardown_evidence=local_evidence,
                                    )
                        else:
                            td = _teardown_usbnet_locked(
                                adb_path=self.adb_path,
                                serial=serial,
                                session_id=sid,
                                generation=gen,
                                usb_devpath=latest.get("usb_devpath"),
                                prior_wifi_on=latest.get("prior_wifi_on"),
                                prior_root_uid=latest.get("prior_root_uid"),
                                root_elevated_by_session=bool(latest.get("root_elevated_by_session")),
                                allow_unroot=True,
                                ledger=self.ledger,
                                priv_runner=self.priv_runner,
                            )
                            local_confirmed = bool(td.get("success"))
                            local_evidence = td.get("evidence") if local_confirmed else None

            # 3) Replay control-plane settlement confirmation; delete ONLY on explicit status == RELEASED
            if not local_confirmed or not local_evidence or not self.api_url:
                continue
            try:
                resp = api_client.report_manual_network_release(
                    self.api_url,
                    sid,
                    host_id=self.host_id,
                    generation=gen,
                    confirmed=True,
                    evidence=local_evidence,
                )
            except Exception as exc:
                logger.debug(
                    "usbnet_ledger_reconcile_confirm_pending session=%s gen=%s err=%s",
                    sid, gen, exc,
                )
                continue
            # ADR-0066 v2.2 D5.2: fail-closed — non-JSON / missing status keeps RELEASING row.
            settled = isinstance(resp, Mapping) and resp.get("status") == "RELEASED"
            if settled:
                confirm_usbnet_session_settled(
                    self.ledger,
                    session_id=sid,
                    generation=gen,
                    serial=serial,
                    require_local_confirmed=True,
                )
            else:
                logger.warning(
                    "usbnet_ledger_reconcile_unconfirmed_settlement session=%s gen=%s resp=%r",
                    sid, gen, resp,
                )

    def _run_bounded_self_heal(
        self,
        *,
        online_serials: set[str],
        target_serial: Optional[str] = None,
    ) -> None:
        entries = self.ledger.list_entries()
        if not entries:
            return
        candidates = [
            entry
            for entry in entries
            if entry.get("status") == "ACTIVE"
            and entry.get("auto_heal_enabled") is True
            and str(entry.get("serial") or "") in online_serials
            and (target_serial is None or str(entry.get("serial") or "") == target_serial)
        ]
        if not candidates:
            return
        status = probe_usbnet_host_status(runner=self.priv_runner)
        for entry in candidates:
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
                    _teardown_usbnet_locked(
                        adb_path=self.adb_path,
                        serial=serial,
                        session_id=session_id,
                        generation=int(latest["generation"]),
                        usb_devpath=usb_devpath or None,
                        prior_wifi_on=latest.get("prior_wifi_on"),
                        prior_root_uid=latest.get("prior_root_uid"),
                        root_elevated_by_session=bool(latest.get("root_elevated_by_session")),
                        allow_unroot=True,
                        ledger=self.ledger,
                        priv_runner=self.priv_runner,
                    )
                    return {"action": "revoked", "reason": f"http_{exc.status_code}"}
                except Exception as exc:
                    return self._record_heal_failure(session_id, str(exc))

            # Controlled auto-root recovery (e.g., if device rebooted back to uid=2000 on debuggable build)
            root_res = ensure_usbnet_device_root(
                self.adb_path,
                serial,
                expected_usb_devpath=usb_devpath,
            )
            if not root_res["ok"]:
                return self._record_heal_failure(
                    session_id,
                    str(root_res.get("error") or "controlled adb root failed during self-heal"),
                )
            if root_res.get("elevated"):
                self.ledger.update_entry(session_id, root_elevated_by_session=True)

            # Shared lock-held bring-up + structured egress verification
            subnet = str(latest.get("subnet_cidr") or "")
            ok_up, up_diag, _err_stage, err_msg = _bringup_usbnet_locked(
                adb_path=self.adb_path,
                serial=serial,
                egress=egress,
                usb_devpath=usb_devpath,
                usbnet_grant=grant,
                subnet_cidr=subnet,
                disable_wifi_on_usb_net=bool(latest.get("disable_wifi_on_usb_net", True)),
                require_validated=bool(latest.get("require_validated", False)),
                priv_runner=self.priv_runner,
            )
            if not ok_up:
                return self._record_heal_failure(session_id, err_msg or "usb_net self-heal failed")

            new_ip = str(up_diag.get("assigned_ip") or "")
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
