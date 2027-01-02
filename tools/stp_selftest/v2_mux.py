"""Single-process multi-host virtual ADB multiplexer for V2 digital-twin scale tests."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import signal
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path

from . import __version__
from .__main__ import LOOPBACK, emit, handle_control, request
from .server import serve_connection
from .state import Lab, validate_profile

MAX_MUX_HOSTS = 150
MAX_MUX_DEVICES_PER_HOST = 100
MANIFEST_FILE = "mux.json"


def validate_manifest(data: object) -> dict:
    if not isinstance(data, dict) or set(data) != {"hosts"}:
        raise ValueError("manifest must be a JSON object with a single 'hosts' key")
    raw_hosts = data["hosts"]
    if not isinstance(raw_hosts, list) or not 1 <= len(raw_hosts) <= MAX_MUX_HOSTS:
        raise ValueError(f"expected 1..{MAX_MUX_HOSTS} hosts in manifest")

    seen_hosts: set[str] = set()
    seen_serials: set[str] = set()
    seen_ports: set[int] = set()
    normalized_hosts: list[dict] = []

    for entry in raw_hosts:
        validated = validate_profile(entry, max_devices=MAX_MUX_DEVICES_PER_HOST, allow_port=True)
        host_name = validated["host"]
        if host_name in seen_hosts:
            raise ValueError(f"duplicate host in manifest: {host_name}")
        seen_hosts.add(host_name)

        port = validated.get("port", 0)
        if port != 0:
            if port in seen_ports:
                raise ValueError(f"duplicate non-zero port in manifest: {port}")
            seen_ports.add(port)

        devices_copy: list[dict] = []
        for spec in validated["devices"]:
            serial = spec["serial"]
            if serial in seen_serials:
                raise ValueError(f"duplicate serial across hosts: {serial}")
            seen_serials.add(serial)
            devices_copy.append({"serial": serial, "platform": spec["platform"]})

        normalized_hosts.append(
            {
                "host": host_name,
                "port": port,
                "offline_ms": validated["offline_ms"],
                "boot_ms": validated["boot_ms"],
                "devices": devices_copy,
            }
        )

    return {"hosts": normalized_hosts}


def load_manifest(path: Path) -> dict:
    return validate_manifest(json.loads(path.read_text(encoding="utf-8")))


def _write_metadata_atomic(run_dir: Path, payload: dict) -> Path:
    target = run_dir / MANIFEST_FILE
    tmp = run_dir / f".{MANIFEST_FILE}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, separators=(",", ":")) + "\n")
            handle.flush()
        os.replace(tmp, target)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return target


async def _close_server_bounded(server: asyncio.Server, timeout: float = 1.0) -> None:
    server.close()
    try:
        async with asyncio.timeout(timeout):
            await server.wait_closed()
    except TimeoutError:
        pass


async def run_mux(
    manifest: dict,
    run_dir: Path,
    *,
    on_ready: Callable[[dict], None] | None = None,
    stop_event: asyncio.Event | None = None,
    install_signals: bool = True,
) -> dict:
    normalized = validate_manifest(manifest)
    if run_dir.exists() and run_dir.is_symlink():
        raise ValueError("run_dir must not be a symlink")
    run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    run_dir.chmod(0o700)
    resolved_run_dir = run_dir.resolve()

    stop_ev = stop_event if stop_event is not None else asyncio.Event()
    loop = asyncio.get_running_loop()
    installed_sigs: list[signal.Signals] = []
    if install_signals:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop_ev.set)
            installed_sigs.append(sig)

    labs: list[Lab] = []
    tcp_servers: list[asyncio.Server] = []
    unix_servers: list[asyncio.Server] = []
    control_socks: list[Path] = []
    host_descriptors: list[dict] = []

    with contextlib.ExitStack() as stack:
        try:
            for spec in normalized["hosts"]:
                host_name = spec["host"]
                host_dir = resolved_run_dir / host_name
                if host_dir.exists() and host_dir.is_symlink():
                    raise ValueError(f"host run dir must not be a symlink: {host_name}")
                host_dir.mkdir(mode=0o700, parents=False, exist_ok=False)
                events_path = host_dir / "events.jsonl"
                events = stack.enter_context(events_path.open("x", encoding="utf-8"))

                profile = {
                    "host": host_name,
                    "offline_ms": spec["offline_ms"],
                    "boot_ms": spec["boot_ms"],
                    "devices": spec["devices"],
                }
                lab = Lab(profile, events)
                lab.stop = stop_ev
                labs.append(lab)

                tcp = await asyncio.start_server(
                    partial(serve_connection, lab),
                    LOOPBACK,
                    spec["port"],
                )
                tcp_servers.append(tcp)
                bound_port = tcp.sockets[0].getsockname()[1]

                sock_path = host_dir / "control.sock"
                local = await asyncio.start_unix_server(
                    partial(handle_control, lab),
                    path=sock_path,
                )
                sock_path.chmod(0o600)
                unix_servers.append(local)
                control_socks.append(sock_path)

                lab.record("started", version=__version__, port=bound_port, pid=os.getpid())
                host_descriptors.append(
                    {
                        "host": host_name,
                        "port": bound_port,
                        "instance": lab.instance,
                        "run_dir": str(host_dir),
                        "control_sock": str(sock_path),
                        "devices": [d["serial"] for d in spec["devices"]],
                    }
                )

            started_payload = {
                "event": "mux_started",
                "version": __version__,
                "pid": os.getpid(),
                "run_dir": str(resolved_run_dir),
                "hosts": host_descriptors,
            }
            _write_metadata_atomic(resolved_run_dir, started_payload)
            if on_ready is not None:
                on_ready(started_payload)

            await stop_ev.wait()
            return started_payload
        finally:
            for sig in installed_sigs:
                loop.remove_signal_handler(sig)
            for lab in labs:
                for device in lab.devices.values():
                    if device.adbd_restart is not None:
                        device.adbd_restart.cancel()
                        device.adbd_restart = None
                    if device.reboot_timer is not None:
                        device.reboot_timer.cancel()
                        device.reboot_timer = None
                for client in list(lab.clients):
                    client.close()
                for tracker in list(lab.trackers):
                    tracker.close()
            for server in tcp_servers:
                await _close_server_bounded(server)
            for server in unix_servers:
                await _close_server_bounded(server)
            for sock_path in control_socks:
                sock_path.unlink(missing_ok=True)
            for lab in labs:
                try:
                    lab.record("stopped")
                except OSError:
                    pass


def read_metadata(run_dir: Path) -> dict:
    meta_path = run_dir / MANIFEST_FILE
    data = json.loads(meta_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("hosts"), list):
        raise ValueError("invalid mux metadata")
    return data


async def control_host(
    host_info: dict,
    action: str,
    serial: str | None = None,
    params: dict | None = None,
    *,
    timeout: float = 3.0,
) -> dict:
    async with asyncio.timeout(timeout):
        return await request(
            Path(host_info["run_dir"]),
            host_info["instance"],
            action,
            serial,
            params,
        )


async def status(
    run_dir: Path,
    hosts: list[dict] | None = None,
    *,
    timeout: float = 5.0,
) -> dict:
    meta = read_metadata(run_dir) if hosts is None else {"pid": None, "hosts": hosts}
    host_list = meta["hosts"]
    async with asyncio.timeout(timeout):
        results = list(
            await asyncio.gather(
                *(
                    request(Path(h["run_dir"]), h["instance"], "status")
                    for h in host_list
                )
            )
        )
    return {
        "pid": meta.get("pid"),
        "run_dir": str(run_dir),
        "total_hosts": len(results),
        "total_devices": sum(len(item["devices"]) for item in results),
        "total_gaps": sum(item["gaps"] for item in results),
        "hosts": results,
    }


def _is_pid_gone_or_zombie(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    stat_path = Path(f"/proc/{pid}/stat")
    try:
        stat_text = stat_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    rparen = stat_text.rfind(")")
    if rparen == -1:
        return False
    fields = stat_text[rparen + 1 :].split()
    return bool(fields) and fields[0] == "Z"


def stop(run_dir: Path, *, timeout: float = 5.0) -> bool:
    meta = read_metadata(run_dir)
    pid = meta.get("pid")
    if type(pid) is not int or pid <= 1 or pid == os.getpid():
        raise ValueError(f"invalid mux pid: {pid!r}")
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    deadline = time.monotonic() + max(0.1, timeout)
    while time.monotonic() < deadline:
        if _is_pid_gone_or_zombie(pid):
            return True
        time.sleep(0.05)
    return _is_pid_gone_or_zombie(pid)


async def _run_cli(args: argparse.Namespace) -> int:
    if args.mode == "serve":
        manifest = load_manifest(args.manifest)
        await run_mux(manifest, args.run_dir, on_ready=lambda payload: emit(**payload))
        return 0
    if args.mode == "status":
        emit(**await status(args.run_dir, timeout=args.timeout))
        return 0
    stopped = stop(args.run_dir, timeout=args.timeout)
    emit(event="mux_stop", run_dir=str(args.run_dir), stopped=stopped)
    return 0 if stopped else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)

    serve_cmd = modes.add_parser("serve")
    serve_cmd.add_argument("--manifest", type=Path, required=True)
    serve_cmd.add_argument("--run-dir", type=Path, required=True)

    status_cmd = modes.add_parser("status")
    status_cmd.add_argument("--run-dir", type=Path, required=True)
    status_cmd.add_argument("--timeout", type=float, default=5.0)

    stop_cmd = modes.add_parser("stop")
    stop_cmd.add_argument("--run-dir", type=Path, required=True)
    stop_cmd.add_argument("--timeout", type=float, default=5.0)

    args = parser.parse_args()
    try:
        return asyncio.run(_run_cli(args))
    except (OSError, ValueError, asyncio.IncompleteReadError, TimeoutError) as exc:
        emit(event="mux_error", reason=str(exc) or type(exc).__name__)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
