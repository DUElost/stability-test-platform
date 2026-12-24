"""Loopback ADB smart socket server. No USB, adb daemon or host shell backend."""

from __future__ import annotations

import asyncio
import struct

from .shell import shell
from .state import Device, Lab
from .sync import sync

VERSION = "0029"  # adb 1.0.41
FEATURES = "shell_v2,cmd"


def frame(data: bytes) -> bytes:
    return f"{len(data):04x}".encode() + data


async def read_frame(reader) -> bytes:
    length = int(await reader.readexactly(4), 16)
    if not 0 <= length <= 65535:
        raise ValueError("invalid length")
    return await reader.readexactly(length)


def fail(writer, why: str):
    writer.write(b"FAIL" + frame(why.encode()))


def select(lab: Lab, kind: str, name: str) -> Device:
    if kind in ("any", "usb", "transport-any", "transport-usb"):
        matches = list(lab.devices.values())
    elif kind in ("transport-id", "id"):
        matches = [d for d in lab.devices.values() if str(d.transport) == name]
    elif kind in ("serial", "transport"):
        matches = [d for d in lab.devices.values() if d.serial == name]
    else:
        lab.gap(None, f"selector:{kind}")
        raise ValueError("unsupported selector")
    if len(matches) != 1:
        raise ValueError("more than one device/emulator" if matches else "device not found")
    return matches[0]


async def handle_host(lab: Lab, service: str, reader, writer):
    prefix, _, op = service.partition(":")
    device = None
    if prefix in ("host-serial", "host-transport-id"):
        name, _, op = op.partition(":")
        device = select(lab, prefix.removeprefix("host-"), name)
    elif prefix != "host":
        lab.gap(None, service)
        raise ValueError("unsupported service")
    if op in ("track-devices", "track-devices-l"):
        long = op.endswith("-l")
        lab.trackers[writer] = long
        try:
            writer.write(b"OKAY" + frame(lab.listing(long)))
            await writer.drain()
            await reader.read(1)
        finally:
            lab.trackers.pop(writer, None)
        return
    if op == "version":
        data = VERSION.encode()
    elif op == "stp-instance":
        data = lab.instance.encode()
    elif op in ("devices", "devices-l"):
        data = lab.listing(op.endswith("-l"))
    elif op == "host-features":
        data = FEATURES.encode()
    elif op in ("features", "get-state", "get-serialno", "get-devpath"):
        device = device or select(lab, "any", "")
        if not device.online and op != "get-state":
            raise ValueError("device offline")
        data = {"features": FEATURES, "get-state": device.snapshot()["state"],
                "get-serialno": device.serial, "get-devpath": f"usb:1-{device.port}"}[op].encode()
    elif op in ("wait-for-any-device", "wait-for-usb-device", "wait-for-any-disconnect"):
        device = device or select(lab, "any", "")
        writer.write(b"OKAY")
        want_online = op.endswith("-device")
        token = device.transport
        while device.online != want_online and (want_online or device.transport == token):
            if reader.at_eof():
                return
            await asyncio.sleep(0.025)
        writer.write(b"OKAY")
        return
    else:
        lab.gap(device, service)
        fail(writer, "unsupported host service")
        return
    writer.write(b"OKAY" + frame(data))


async def handle_device(lab: Lab, d: Device, service: str, reader, writer):
    kind, _, command = service.partition(":")
    lab.record("received", d, command=service[:512])
    if service == "sync:":
        writer.write(b"OKAY")
        await sync(lab, d, reader, writer)
        return
    if service == "reboot:":
        if d.booting:
            fail(writer, "boot in progress")
            lab.record("rejected", d, command="reboot", result="busy")
            return
        writer.write(b"OKAY")
        lab.reboot(d)
        return
    if service in ("root:", "unroot:"):
        if d.booting:
            fail(writer, "boot in progress")
            lab.record("rejected", d, command=kind, result="busy")
            return
        rooted = kind == "root"
        if rooted == d.rooted:
            user = "root" if rooted else "non root"
            writer.write(b"OKAY" + f"adbd is already running as {user}\n".encode())
        else:
            d.rooted = rooted
            writer.write(b"OKAYrestarting adbd " + (b"as root\n" if rooted else b"as non root\n"))
            lab.link(d, False)
            d.adbd_restart = asyncio.get_running_loop().call_later(0.1, lab.link, d, True)
        lab.record("completed", d, command=kind)
        return
    if kind.split(",")[0] in ("shell", "exec"):
        reply = shell(d, command.strip())
        if reply is None:
            lab.gap(d, command)
            reply = 127, "", "unsupported virtual shell command\n"
        rc, stdout, stderr = reply
        writer.write(b"OKAY")
        if "v2" in kind.split(","):
            for channel, payload in ((1, stdout.encode()), (2, stderr.encode()), (3, bytes([rc]))):
                if payload:
                    writer.write(struct.pack("<BI", channel, len(payload)) + payload)
        else:
            writer.write((stdout + stderr).encode())
        lab.record("completed", d, command=command[:512], result="ok" if rc == 0 else "error",
                   exit_code=rc)
        # A fast EXIT can race the client's CLOSE_STDIN. Half-close, then
        # drain that frame so TCP does not discard our reply with a reset.
        writer.write_eof()
        try:
            async with asyncio.timeout(1):
                await reader.read(65536)
        except TimeoutError:
            pass
        return
    lab.gap(d, service)
    fail(writer, "unsupported device service")


async def serve_connection(lab: Lab, reader, writer):
    lab.clients.add(writer)
    service = ""
    try:
        service = (await read_frame(reader)).decode()
        lab.record("request", command=service[:256])
        if not service.startswith(("host:transport", "host:tport:")):
            await handle_host(lab, service, reader, writer)
            return
        tport = service.startswith("host:tport:")
        selector = service.split(":", 2)[2] if tport else service[5:]
        kind, _, name = selector.partition(":")
        d = select(lab, kind, name)
        if not d.online:
            raise ValueError("device offline")
        token = d.transport
        writer.write(b"OKAY" + (struct.pack("<Q", token) if tport else b""))
        service = (await read_frame(reader)).decode()
        if not d.online or d.transport != token:
            raise ValueError("transport lost")
        await handle_device(lab, d, service, reader, writer)
    except (asyncio.IncompleteReadError, ConnectionError):
        pass
    except ValueError as exc:
        lab.record("rejected", command=service[:256], result="failed", reason=str(exc)[:120])
        fail(writer, str(exc)[:120])
    finally:
        lab.clients.discard(writer)
        writer.close()
