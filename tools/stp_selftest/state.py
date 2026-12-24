"""One logical host, owned by a single asyncio loop. No work is driven by STP counts."""

from __future__ import annotations

import asyncio
import itertools
import json
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TextIO

from . import __version__


def load_profile(path: Path) -> dict:
    profile = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(profile, dict) or set(profile) != {"host", "devices", "offline_ms", "boot_ms"}:
        raise ValueError("expected host, devices, offline_ms, boot_ms")
    name = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
    if not isinstance(profile["host"], str) or not name.fullmatch(profile["host"]):
        raise ValueError("invalid host")
    for key in ("offline_ms", "boot_ms"):
        if type(profile[key]) is not int or not 1 <= profile[key] <= 300_000:
            raise ValueError(f"invalid {key}")
    devices = profile["devices"]
    if not isinstance(devices, list) or not 1 <= len(devices) <= 10:
        raise ValueError("expected 1..10 devices per host")
    seen = set()
    for spec in devices:
        if not isinstance(spec, dict) or set(spec) != {"serial", "platform"}:
            raise ValueError("expected serial and platform")
        serial = spec["serial"]
        if not isinstance(serial, str) or not name.fullmatch(serial) or serial in seen:
            raise ValueError("invalid or duplicate serial")
        if spec["platform"] not in ("MTK", "UNISOC"):
            raise ValueError("unsupported platform")
        seen.add(serial)
    return profile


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
    clock_offset: float = -90
    ignore_reboot: bool = False
    interrupts: set[str] = field(default_factory=set)
    files: dict[str, tuple[bytes, int, int]] = field(default_factory=dict)
    processes: dict[str, int] = field(default_factory=dict)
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

    def snapshot(self) -> dict:
        return dict(serial=self.serial, transport_id=self.transport, generation=self.generation,
                    state="device" if self.online else "offline", boot_id=self.boot_id,
                    ready=self.ready, ignore_reboot=self.ignore_reboot)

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
        fields = device.snapshot() if device else {"serial": None}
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
        device.processes.clear()
        device.rooted = False
        device.props["vendor.MB.running"] = "0"
        self.record("rebooted", device, old_boot_id=old)

        def complete():
            device.booting = False
            self.record("ready", device, old_boot_id=old)

        def attach():
            self.link(device, True)
            asyncio.get_running_loop().call_later(self.boot, complete)

        asyncio.get_running_loop().call_later(self.offline, attach)

    def control(self, action: str, serial: str | None) -> dict:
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
            else:
                raise ValueError("unknown action")
            self.record("fault", d, command=action)
        return dict(host=self.host, instance=self.instance, version=__version__, gaps=self.gaps,
                    devices=[d.snapshot() for d in self.devices.values()])
