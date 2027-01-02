"""Start, verify or control one virtual ADB server. stdout is a JSON lines interface."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
from functools import partial
from pathlib import Path

from . import __version__
from .server import VERSION, frame, read_frame, serve_connection
from .state import Lab, load_profile

LOOPBACK = "127.0.0.1"
CONTROL_ACTIONS = (
    "status",
    "offline",
    "online",
    "ignore-reboot",
    "allow-reboot",
    "interrupt-push",
    "interrupt-pull",
    "disconnect-trackers",
    "spawn-process",
    "kill-process",
    "set-sticky-process",
    "clear-sticky-process",
    "inject-crash",
)


def emit(**fields):
    print(json.dumps(fields, separators=(",", ":")), flush=True)


async def handle_control(lab: Lab, reader, writer):
    try:
        async with asyncio.timeout(3):
            req = json.loads(await reader.readline())
            if not isinstance(req, dict) or req.get("instance") != lab.instance:
                raise ValueError("instance mismatch")
            result = lab.control(req.get("action"), req.get("serial"), req.get("params"))
            writer.write(json.dumps(result).encode() + b"\n")
            await writer.drain()
    except (ValueError, TypeError, TimeoutError, ConnectionError) as exc:
        writer.write(json.dumps({"error": str(exc)}).encode() + b"\n")
    finally:
        writer.close()


async def serve(args):
    profile = load_profile(args.profile)
    args.run_dir.mkdir(mode=0o700, parents=True)
    control = args.run_dir / "control.sock"
    # Never let two instances share evidence or silently replace an old endpoint.
    with (args.run_dir / "events.jsonl").open("x", encoding="utf-8") as events:
        lab = Lab(profile, events)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, lab.stop.set)
        async with await asyncio.start_server(partial(serve_connection, lab), LOOPBACK, args.port) as tcp:
            port = tcp.sockets[0].getsockname()[1]
            async with await asyncio.start_unix_server(partial(handle_control, lab), path=control) as local:
                control.chmod(0o600)
                lab.record("started", version=__version__, port=port, pid=os.getpid())
                emit(event="started", host=lab.host, version=__version__, instance=lab.instance,
                     port=port, pid=os.getpid())
                await lab.stop.wait()
                tcp.close()
                local.close()
                # Long-lived track-devices subscriptions must not block SIGTERM.
                for client in lab.clients:
                    client.close()
                control.unlink(missing_ok=True)
                lab.record("stopped")


async def request(
    path: Path,
    instance: str,
    action="status",
    serial=None,
    params: dict | None = None,
) -> dict:
    reader, writer = await asyncio.open_unix_connection(path / "control.sock")
    try:
        payload: dict = dict(instance=instance, action=action, serial=serial)
        if params is not None:
            payload["params"] = params
        writer.write(json.dumps(payload).encode() + b"\n")
        await writer.drain()
        result = json.loads(await reader.readline())
        if "error" in result:
            raise ValueError(result["error"])
        if result.get("instance") != instance:
            raise ValueError("control instance mismatch")
        return result
    finally:
        writer.close()


async def query(port: int, service: str) -> str:
    # Do not invoke the adb binary for health checks: it could spawn a real daemon.
    reader, writer = await asyncio.open_connection(LOOPBACK, port)
    try:
        writer.write(frame(service.encode()))
        if await reader.readexactly(4) != b"OKAY":
            raise ValueError(f"unexpected server on {port}: {service} failed")
        return (await read_frame(reader)).decode()
    finally:
        writer.close()


async def verify(port: int, directory: Path, instance: str, profile: dict) -> dict:
    async with asyncio.timeout(3):
        if await query(port, "host:stp-instance") != instance:
            raise ValueError("ADB server instance changed")
        if await query(port, "host:version") != VERSION:
            raise ValueError("ADB protocol version changed")
        status = await request(directory, instance)
        if status["version"] != __version__:
            raise ValueError("simulator version mismatch")
        expected = sorted(spec["serial"] for spec in profile["devices"])
        visible = (await query(port, "host:devices-l")).splitlines()
        if status["host"] != profile["host"] or sorted(d["serial"] for d in status["devices"]) != expected:
            raise ValueError("host or control inventory mismatch")
        if sorted(row.split()[0] for row in visible if row.strip()) != expected:
            raise ValueError("ADB inventory mismatch")
        if status["gaps"]:
            raise ValueError(f"unsupported ADB operations: {status['gaps']}")
        return status


async def run(args):
    if args.mode == "serve":
        return await serve(args)
    if args.mode == "control":
        params = None
        if args.params_json is not None:
            params = json.loads(args.params_json)
            if not isinstance(params, dict):
                raise ValueError("--params-json must decode to a JSON object")
        async with asyncio.timeout(3):
            emit(**await request(args.run_dir, args.instance, args.action, args.serial, params))
        return
    profile = load_profile(args.profile)
    first = True
    while True:
        status = await verify(args.port, args.run_dir, args.instance, profile)
        if first:
            if not all(d["ready"] for d in status["devices"]):
                raise ValueError("not all devices ready at admission")
            emit(permit=True, **status)
            first = False
        if args.mode == "check":
            return
        await asyncio.sleep(0.5)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    for mode in ("serve", "check", "guard", "control"):
        cmd = modes.add_parser(mode)
        cmd.add_argument("--run-dir", type=Path, required=True)
        if mode != "serve":
            cmd.add_argument("--instance", required=True)
        if mode != "control":
            cmd.add_argument("--profile", type=Path, required=True)
            cmd.add_argument("--port", type=int, default=5037)
        else:
            cmd.add_argument("action", choices=CONTROL_ACTIONS)
            cmd.add_argument("serial", nargs="?")
            cmd.add_argument("--params-json", default=None, help="Optional JSON object for action params")
    args = parser.parse_args()
    try:
        asyncio.run(run(args))
    except (OSError, ValueError, asyncio.IncompleteReadError, OverflowError) as exc:
        emit(permit=False, event="admission_stopped", instance=getattr(args, "instance", None),
             reason=str(exc) or type(exc).__name__)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
