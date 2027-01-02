"""ADB sync v1 plus the 64-bit stat used by the native client."""

from __future__ import annotations

import asyncio
import hashlib
import posixpath
import struct

from .state import Device, Lab

MAX_FILE = 8 * 1024 * 1024
MAX_TOTAL = 32 * 1024 * 1024
MAX_FILES = 512
HEADER = struct.Struct("<4sI")
DIRECTORIES = {
    "/",
    "/data",
    "/data/aee_exp",
    "/data/local",
    "/data/local/tmp",
    "/data/vendor",
    "/data/vendor/aee_exp",
    "/data/ylog",
    "/data/ylog/uniview_exception",
    "/sdcard",
    "/sdcard/Auto",
}


def metadata(d: Device, path: str) -> tuple[int, int, int]:
    if path in d.files:
        data, mode, mtime = d.files[path]
        return mode, len(data), mtime
    if path in DIRECTORIES or any(p.startswith(path + "/") for p in d.files):
        return 0o40755, 0, 0
    return 0, 0, 0


def fail(writer, message: bytes):
    writer.write(HEADER.pack(b"FAIL", len(message)) + message)


async def receive(reader, d: Device) -> tuple[bytes, int]:
    data = bytearray()
    while True:
        kind, n = HEADER.unpack(await reader.readexactly(8))
        if kind == b"DATA" and n <= 65536 and len(data) + n <= d.max_file_bytes:
            data.extend(await reader.readexactly(n))
        elif kind != b"DONE":
            raise ValueError("invalid or oversized DATA")
        # An empty upload can start with DONE, without a single DATA frame.
        if "interrupt-push" in d.interrupts:
            d.interrupts.remove("interrupt-push")
            raise ConnectionAbortedError("injected interruption")
        if kind == b"DONE":
            return bytes(data), n


async def sync(lab: Lab, d: Device, reader, writer):
    token = d.transport
    while True:
        cmd, length = HEADER.unpack(await reader.readexactly(8))
        if cmd == b"QUIT":
            return
        op = cmd.decode("ascii", errors="replace")
        if cmd not in (b"STAT", b"STA2", b"LST2", b"LIST", b"SEND", b"RECV"):
            lab.gap(d, "sync:" + op)
            fail(writer, b"unsupported sync request")
            return
        if length > 1024:
            lab.record("sync", d, command=op, result="failed", reason="path too long")
            fail(writer, b"path too long")
            return
        arg = (await reader.readexactly(length)).decode()
        if not d.online or d.transport != token:
            lab.record("sync", d, command=op, result="failed", reason="transport lost")
            fail(writer, b"transport lost")
            return
        path, _, mode = arg.rpartition(",") if cmd == b"SEND" else (arg, "", "")
        if not path.startswith("/") or "\x00" in path or ".." in path.split("/"):
            lab.record("sync", d, command=op, result="failed", reason="invalid virtual path")
            fail(writer, b"invalid virtual path")
            return
        path = posixpath.normpath(path)
        if path.startswith("//"):
            path = "/" + path.lstrip("/")
        meta = metadata(d, path)
        if cmd == b"STAT":
            writer.write(struct.pack("<4sIII", cmd, *meta))
        elif cmd in (b"STA2", b"LST2"):
            m, size, ts = meta
            writer.write(struct.pack("<4sIQQIIIIQQQQ", cmd, 0 if m else 2, 0, 0,
                                     m, 1, 0, 0, size, ts, ts, ts))
        elif cmd == b"LIST":
            prefix = path.rstrip("/") + "/"
            entries = {p[len(prefix):].split("/")[0] for p in DIRECTORIES | d.files.keys()
                       if p.startswith(prefix) and p != prefix}
            for name in sorted(entries):
                stat = metadata(d, prefix + name)
                writer.write(struct.pack("<4sIIII", b"DENT", *stat, len(name.encode())) + name.encode())
            writer.write(b"DONE" + bytes(16))
        elif cmd in (b"SEND", b"RECV"):
            try:
                if cmd == b"SEND":
                    data, mtime = await receive(reader, d)
                    if not d.online or d.transport != token:
                        raise ConnectionAbortedError("stale transport")
                    used = sum(len(f[0]) for f in d.files.values())
                    if (used - meta[1] + len(data) > d.max_total_bytes or meta[0] == 0o40755
                            or (len(d.files) >= d.max_files and path not in d.files)):
                        raise ValueError("virtual storage unavailable")
                    d.files[path] = data, 0o100000 | (int(mode) & 0o777), mtime
                    writer.write(HEADER.pack(b"OKAY", 0))
                else:
                    if path not in d.files:
                        raise ValueError("No such file or directory")
                    data = d.files[path][0]
                    for i in range(0, len(data), 65536):
                        chunk = data[i:i + 65536]
                        writer.write(HEADER.pack(b"DATA", len(chunk)) + chunk)
                        await writer.drain()
                        if not d.online or token != d.transport:
                            raise ConnectionAbortedError("stale transport")
                        if "interrupt-pull" in d.interrupts:
                            break
                    if "interrupt-pull" in d.interrupts:
                        d.interrupts.remove("interrupt-pull")
                        raise ConnectionAbortedError("injected interruption before DONE")
                    writer.write(HEADER.pack(b"DONE", 0))
                await writer.drain()
            except (ConnectionError, asyncio.IncompleteReadError, ValueError) as exc:
                lab.record("sync", d, command=op, path=path, result="failed", reason=str(exc)[:120])
                if isinstance(exc, ValueError):
                    fail(writer, str(exc).encode())
                return
            lab.record("sync", d, command=op, path=path, size=len(data),
                       sha256=hashlib.sha256(data).hexdigest())
            continue
        lab.record("sync", d, command=op, path=path)
        await writer.drain()
