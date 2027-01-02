"""One logical host, owned by a single asyncio loop. No work is driven by STP counts."""

from __future__ import annotations

import asyncio
import gzip
import io
import itertools
import json
import re
import tarfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TextIO

from . import __version__

NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
SAFE_PROCESS_NAME_RE = re.compile(r"^[A-Za-z0-9._:@/+-]{1,128}$")
SAFE_PACKAGE_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
CRASH_EVENT_TYPES = ("NE", "JE", "ANR", "KE")
MTK_EVENT_SPECS = {
    "NE": ("Native (NE)", "SIGSEGV"),
    "JE": ("Java (JE)", "Java Exception"),
    "ANR": ("ANR", "ANR"),
    "KE": ("Kernel (KE)", "Kernel Exception"),
}
MAX_CRASH_COUNT = 64
MAX_BURST_DIR_FILES = 32
MIN_PAYLOAD_BYTES = 64
MAX_PAYLOAD_BYTES = 65_536
MAX_CRASH_FILES = 4096
MAX_CRASH_TOTAL_BYTES = 256 * 1024 * 1024
DEFAULT_DATA_FREE_KB = 67_108_864  # 64 GiB
DEFAULT_MAX_FILE_BYTES = 8 * 1024 * 1024
DEFAULT_MAX_TOTAL_BYTES = 32 * 1024 * 1024
DEFAULT_MAX_FILES = 512


def validate_profile(profile: object, *, max_devices: int = 10, allow_port: bool = False) -> dict:
    if type(max_devices) is not int or not 1 <= max_devices <= 100:
        raise ValueError("invalid max_devices")
    required = {"host", "devices", "offline_ms", "boot_ms"}
    allowed = required | ({"port"} if allow_port else set())
    if not isinstance(profile, dict) or not required.issubset(profile) or not set(profile).issubset(allowed):
        raise ValueError("expected host, devices, offline_ms, boot_ms")
    if not isinstance(profile["host"], str) or not NAME_RE.fullmatch(profile["host"]):
        raise ValueError("invalid host")
    if allow_port and "port" in profile:
        port = profile["port"]
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError("invalid port")
    for key in ("offline_ms", "boot_ms"):
        if type(profile[key]) is not int or not 1 <= profile[key] <= 300_000:
            raise ValueError(f"invalid {key}")
    devices = profile["devices"]
    if not isinstance(devices, list) or not 1 <= len(devices) <= max_devices:
        raise ValueError(f"expected 1..{max_devices} devices per host")
    seen = set()
    for spec in devices:
        if not isinstance(spec, dict) or set(spec) != {"serial", "platform"}:
            raise ValueError("expected serial and platform")
        serial = spec["serial"]
        if not isinstance(serial, str) or not NAME_RE.fullmatch(serial) or serial in seen:
            raise ValueError("invalid or duplicate serial")
        if spec["platform"] not in ("MTK", "UNISOC"):
            raise ValueError("unsupported platform")
        seen.add(serial)
    return profile


def load_profile(path: Path, *, max_devices: int = 10) -> dict:
    profile = json.loads(path.read_text(encoding="utf-8"))
    return validate_profile(profile, max_devices=max_devices, allow_port=False)


def _validate_process_name(value: object) -> str:
    if not isinstance(value, str) or not SAFE_PROCESS_NAME_RE.fullmatch(value) or ".." in value:
        raise ValueError("invalid process name")
    return value


def _validate_process_args(value: object, default_name: str) -> str:
    if value is None:
        return default_name
    if not isinstance(value, str):
        raise ValueError("invalid process args")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 512 or any(ch in cleaned for ch in ("\n", "\r", "\x00")):
        raise ValueError("invalid process args")
    return cleaned


def _validate_package_name(value: object) -> str:
    if not isinstance(value, str) or not SAFE_PACKAGE_RE.fullmatch(value) or ".." in value:
        raise ValueError("invalid package name")
    return value


def _make_burst_payload(event_type: str, package: str, payload_bytes: int) -> bytes:
    header = f"stp-virtual-crash:{event_type}:{package}\n".encode()
    if len(header) >= payload_bytes:
        return header[:payload_bytes]
    pad_len = payload_bytes - len(header)
    filler = b"0123456789abcdef" * ((pad_len // 16) + 1)
    return header + filler[:pad_len]


def _build_unisoc_tar_gz(event_type: str, package: str, seq: int, mtime: int) -> bytes:
    content = f"unisoc_virtual_crash event_type={event_type} package={package} seq={seq}\n".encode()
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", compresslevel=1, fileobj=buf, mtime=mtime) as gz:
        with tarfile.open(fileobj=gz, mode="w") as tar:
            info = tarfile.TarInfo(name="crash_payload.txt")
            info.size = len(content)
            info.mtime = mtime
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(content))
    return buf.getvalue()


@dataclass
class Device:
    serial: str
    platform: str
    port: int
    transport: int
    generation: int = 1
    boot_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    online: bool = True
    booting: bool = False
    rooted: bool = False
    adbd_restart: asyncio.TimerHandle | None = None
    reboot_timer: asyncio.TimerHandle | None = None
    clock_offset: float = -90
    ignore_reboot: bool = False
    interrupts: set[str] = field(default_factory=set)
    files: dict[str, tuple[bytes, int, int]] = field(default_factory=dict)
    processes: dict[str, int] = field(default_factory=dict)
    process_args: dict[str, str] = field(default_factory=dict)
    sticky_processes: set[str] = field(default_factory=set)
    next_pid: int = 1000
    crash_seq: int = 0
    last_crash_ts: int = 0
    data_free_kb: int = DEFAULT_DATA_FREE_KB
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES
    max_files: int = DEFAULT_MAX_FILES
    settings: dict[str, str] = field(default_factory=lambda: {"global airplane_mode_on": "0"})
    props: dict[str, str] = field(init=False)

    def __post_init__(self):
        mtk = self.platform == "MTK"
        board = "mt6789" if mtk else "ums9230"
        self.props = {
            "ro.serialno": self.serial, "ro.product.model": "STP_" + self.platform,
            "ro.product.device": board, "ro.product.name": "stp_" + board,
            "ro.soc.manufacturer": "MediaTek" if mtk else "Unisoc",
            "ro.hardware": board, "ro.boot.hardware": board, "ro.board.platform": board,
            "ro.build.version.sdk": "34", "ro.build.type": "userdebug", "ro.debuggable": "1",
            "ro.build.display.id": "STP_" + board + "_test", "sys.usb.state": "adb",
            "persist.sys.timezone": "UTC", "persist.vendor.sysdump": "off",
            "vendor.debug.sysdump.enabled": "false", "vendor.MB.running": "0",
        }

    @property
    def ready(self) -> bool:
        return self.online and not self.booting

    def reset_runtime_on_reboot(self) -> None:
        self.processes.clear()
        self.process_args.clear()
        self.sticky_processes.clear()

    def snapshot(self, *, include_processes: bool = True) -> dict:
        snap = dict(
            serial=self.serial,
            transport_id=self.transport,
            generation=self.generation,
            state="device" if self.online else "offline",
            boot_id=self.boot_id,
            ready=self.ready,
            ignore_reboot=self.ignore_reboot,
        )
        if include_processes:
            snap["processes"] = [
                {"pid": pid, "name": name, "args": self.process_args.get(name, name)}
                for name, pid in sorted(self.processes.items())
            ]
        return snap

    def listing(self, long: bool) -> str:
        state = "device" if self.online else "offline"
        if not long:
            return f"{self.serial}\t{state}\n"
        p = self.props
        return (f"{self.serial:<22} {state} usb:1-{self.port} product:{p['ro.product.name']} "
                f"model:{p['ro.product.model']} device:{p['ro.product.device']} "
                f"transport_id:{self.transport}\n")


class Lab:
    def __init__(self, profile: dict, events: TextIO):
        self.host = profile["host"]
        self.instance = uuid.uuid4().hex
        self.events = events
        self.sequence = itertools.count(1)
        self.transports = itertools.count(1)
        self.devices = {
            spec["serial"]: Device(**spec, port=i, transport=next(self.transports))
            for i, spec in enumerate(profile["devices"], 1)
        }
        self.offline = profile["offline_ms"] / 1000
        self.boot = profile["boot_ms"] / 1000
        self.trackers: dict[asyncio.StreamWriter, bool] = {}
        self.clients: set[asyncio.StreamWriter] = set()
        self.gaps = 0
        self.stop = asyncio.Event()

    def record(self, event: str, device: Device | None = None, *, result="ok",
               command="", old_boot_id=None, **extra) -> None:
        fields = device.snapshot(include_processes=False) if device else {"serial": None}
        entry = dict(schema=1, host=self.host, instance=self.instance, seq=next(self.sequence),
                     at=datetime.now(timezone.utc).isoformat(), monotonic_ns=time.monotonic_ns(),
                     event=event, command=command, result=result, **fields, **extra)
        if device:
            entry["old_boot_id"] = old_boot_id or device.boot_id
        try:
            self.events.write(json.dumps(entry, separators=(",", ":")) + "\n")
            self.events.flush()
        except OSError:
            self.stop.set()
            raise

    def gap(self, device: Device | None, command: str):
        self.gaps += 1
        self.record("coverage_gap", device, command=command[:512], result="unsupported")

    def listing(self, long: bool) -> bytes:
        return "".join(d.listing(long) for d in self.devices.values()).encode()

    def publish(self):
        for writer, long in self.trackers.items():
            if writer.is_closing() or writer.transport.get_write_buffer_size() > 65536:
                writer.close()
                continue
            payload = self.listing(long)
            writer.write(f"{len(payload):04x}".encode() + payload)

    def link(self, device: Device, online: bool):
        # Explicit link faults supersede a pending root/unroot reconnect.
        if device.adbd_restart is not None:
            device.adbd_restart.cancel()
            device.adbd_restart = None
        if online == device.online:
            return
        device.online = online
        if online:
            device.transport = next(self.transports)
            device.generation += 1
        self.record("connected" if online else "offline", device)
        self.publish()

    def reboot(self, device: Device):
        self.record("reboot_accepted", device, command="reboot")
        if device.ignore_reboot:
            self.record("reboot_ignored", device, result="injected")
            return
        old = device.boot_id
        device.booting = True
        self.link(device, False)
        device.boot_id = str(uuid.uuid4())
        device.reset_runtime_on_reboot()
        device.rooted = False
        device.props["vendor.MB.running"] = "0"
        self.record("rebooted", device, old_boot_id=old)

        def complete():
            device.reboot_timer = None
            device.booting = False
            self.record("ready", device, old_boot_id=old)

        def attach():
            self.link(device, True)
            device.reboot_timer = asyncio.get_running_loop().call_later(self.boot, complete)

        if device.reboot_timer is not None:
            device.reboot_timer.cancel()
        device.reboot_timer = asyncio.get_running_loop().call_later(self.offline, attach)

    def _inject_crash(self, d: Device, params: dict) -> None:
        event_type = params.get("event_type")
        if not isinstance(event_type, str) or event_type not in CRASH_EVENT_TYPES:
            raise ValueError("invalid event_type")
        package = _validate_package_name(params.get("package"))
        count = params.get("count", 1)
        burst_dir_files = params.get("burst_dir_files", 0)
        payload_bytes = params.get("payload_bytes", 128)
        if type(count) is not int or not 1 <= count <= MAX_CRASH_COUNT:
            raise ValueError("invalid count")
        if type(burst_dir_files) is not int or not 0 <= burst_dir_files <= MAX_BURST_DIR_FILES:
            raise ValueError("invalid burst_dir_files")
        if type(payload_bytes) is not int or not MIN_PAYLOAD_BYTES <= payload_bytes <= MAX_PAYLOAD_BYTES:
            raise ValueError("invalid payload_bytes")

        per_crash_files = 2 + burst_dir_files
        new_files_est = count * per_crash_files + (1 if d.platform == "MTK" else 0)
        max_files_cap = max(d.max_files, MAX_CRASH_FILES)
        if len(d.files) + new_files_est > max_files_cap:
            raise ValueError("virtual crash storage file limit exceeded")
        used_bytes = sum(len(item[0]) for item in d.files.values())
        added_bytes_est = count * (burst_dir_files * payload_bytes + 1024)
        max_bytes_cap = max(d.max_total_bytes, MAX_CRASH_TOTAL_BYTES)
        if used_bytes + added_bytes_est > max_bytes_cap:
            raise ValueError("virtual crash storage byte limit exceeded")

        burst_payload = _make_burst_payload(event_type, package, payload_bytes) if burst_dir_files else b""
        now_sec = int(time.time())

        if d.platform == "MTK":
            exp_class, exc_type = MTK_EVENT_SPECS[event_type]
            history_path = "/data/aee_exp/db_history"
            existing_history = d.files.get(history_path, (b"", 0o100644, now_sec))[0]
            history_chunks = [existing_history] if existing_history else []
            for _ in range(count):
                d.crash_seq += 1
                seq = d.crash_seq
                event_ts = max(now_sec, d.last_crash_ts + 1)
                d.last_crash_ts = event_ts
                dir_path = f"/data/aee_exp/db.{seq:02d}.{event_type}"
                ts_str = datetime.fromtimestamp(event_ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                zz_bytes = f"{exp_class},0,0,0,0,0,0,{package},0\n".encode()
                exp_main_bytes = (
                    f"Defect Class: {exp_class}\n"
                    f"Exception Class: {exp_class}\n"
                    f"Exception Type: {exc_type}\n"
                    f"Package: {package}\n"
                    f"Process: {package}\n"
                ).encode()
                d.files[f"{dir_path}/ZZ_INTERNAL"] = (zz_bytes, 0o100644, event_ts)
                d.files[f"{dir_path}/__exp_main.txt"] = (exp_main_bytes, 0o100644, event_ts)
                for idx in range(burst_dir_files):
                    d.files[f"{dir_path}/burst_{idx:02d}.bin"] = (burst_payload, 0o100644, event_ts)
                history_chunks.append(
                    f"{dir_path},{exp_class},0,0,0,0,0,0,{package},{ts_str}\n".encode()
                )
            d.files[history_path] = (b"".join(history_chunks), 0o100644, d.last_crash_ts)
            return

        sw_version = d.props.get("ro.build.display.id", "STP_ums9230_test")
        soc_model = d.props.get("ro.board.platform", "ums9230")
        for _ in range(count):
            d.crash_seq += 1
            seq = d.crash_seq
            event_ts = max(now_sec, d.last_crash_ts + 1)
            d.last_crash_ts = event_ts
            event_id = f"evt_{seq:03d}"
            dir_path = f"/data/ylog/uniview_exception/{event_type}.{event_id}"
            kick_dt = datetime.fromtimestamp(event_ts, tz=timezone.utc).strftime("%Y-%m-%d_%H:%M:%S.000")
            kick_slug = datetime.fromtimestamp(event_ts, tz=timezone.utc).strftime("%Y-%m-%d_%H-%M-%S")
            line_a = json.dumps(
                {"sn": d.serial, "software_version": sw_version, "soc_model": soc_model},
                separators=(",", ":"),
            )
            line_b = json.dumps(
                {
                    "event_id": event_id,
                    "event_type": "FAULT",
                    "event_level": "GENERAL",
                    "event_name": event_type,
                },
                separators=(",", ":"),
            )
            line_c = json.dumps(
                {
                    "kick_datetime": kick_dt,
                    "event_time": event_ts * 1000,
                    "package_name": package,
                    "proc": package,
                    "tag": "stp_virtual_crash",
                },
                separators=(",", ":"),
            )
            info_bytes = f"{line_a}\n{line_b}\n{line_c}\n".encode()
            archive_bytes = _build_unisoc_tar_gz(event_type, package, seq, event_ts)
            d.files[f"{dir_path}/unievent_info"] = (info_bytes, 0o100644, event_ts)
            d.files[f"{dir_path}/{event_id}-{kick_slug}.tar.gz"] = (archive_bytes, 0o100644, event_ts)
            for idx in range(burst_dir_files):
                d.files[f"{dir_path}/burst_{idx:02d}.bin"] = (burst_payload, 0o100644, event_ts)

    def control(self, action: str, serial: str | None, params: dict | None = None) -> dict:
        if params is not None and not isinstance(params, dict):
            raise ValueError("params must be an object")
        payload = params or {}
        if action == "disconnect-trackers":
            for writer in self.trackers:
                writer.close()
            self.record("fault", command=action)
        elif action != "status":
            d = self.devices.get(serial)
            if d is None:
                raise ValueError("unknown serial")
            if action in ("offline", "online"):
                if d.booting:
                    raise ValueError("reboot in progress")
                self.link(d, action == "online")
            elif action in ("ignore-reboot", "allow-reboot"):
                d.ignore_reboot = action == "ignore-reboot"
            elif action in ("interrupt-push", "interrupt-pull"):
                d.interrupts.add(action)
            elif action == "spawn-process":
                proc_name = _validate_process_name(payload.get("name"))
                proc_args = _validate_process_args(payload.get("args"), proc_name)
                pid = d.next_pid
                d.next_pid += 1
                d.processes[proc_name] = pid
                d.process_args[proc_name] = proc_args
            elif action == "kill-process":
                proc_name = _validate_process_name(payload.get("name"))
                d.processes.pop(proc_name, None)
                d.process_args.pop(proc_name, None)
            elif action == "set-sticky-process":
                proc_name = _validate_process_name(payload.get("name"))
                d.sticky_processes.add(proc_name)
            elif action == "clear-sticky-process":
                proc_name = _validate_process_name(payload.get("name"))
                d.sticky_processes.discard(proc_name)
            elif action == "inject-crash":
                self._inject_crash(d, payload)
            else:
                raise ValueError("unknown action")
            self.record("fault", d, command=action)
        return dict(host=self.host, instance=self.instance, version=__version__, gaps=self.gaps,
                    devices=[d.snapshot() for d in self.devices.values()])
