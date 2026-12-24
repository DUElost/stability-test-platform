"""U2 protocol tests: ephemeral loopback only, no adb installation or hardware required."""

from __future__ import annotations

import asyncio
import io
import json
import struct
import sys
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path

import pytest

from tools.stp_selftest.__main__ import handle_control, query, request, verify
from tools.stp_selftest.server import frame, read_frame, serve_connection
from tools.stp_selftest.state import Lab, load_profile

PROFILE = Path(__file__).resolve().parents[1] / "tools/stp_selftest/profile.json"
FIRST = "STP-H01-01"
SAMPLES = PROFILE.parent / "samples"


@pytest.fixture
def profile():
    return load_profile(PROFILE)


@pytest.mark.parametrize("issue", ["duplicate", "empty", "bad_name", "unknown", "time", "count"])
def test_reject_bad_profile(tmp_path, profile, issue):
    devices = profile["devices"]
    if issue == "duplicate":
        devices[1] = devices[0]
    elif issue == "empty":
        devices.clear()
    elif issue == "bad_name":
        devices[0]["serial"] = "a:b"
    elif issue == "unknown":
        devices[3]["platform"] = "bad"
    elif issue == "count":
        devices.append(dict(serial="extra", platform="MTK"))
    else:
        profile["offline_ms"] = -1
    path = tmp_path / "profile"
    path.write_text(json.dumps(profile))
    with pytest.raises(ValueError):
        load_profile(path)


@pytest.fixture
async def server(tmp_path, profile):
    lab = Lab(profile, io.StringIO())
    async with await asyncio.start_server(partial(serve_connection, lab), "127.0.0.1", 0) as tcp:
        async with await asyncio.start_unix_server(
            partial(handle_control, lab), path=tmp_path / "control.sock"
        ):
            yield lab, tcp.sockets[0].getsockname()[1]


def history(lab):
    return [json.loads(line) for line in lab.events.getvalue().splitlines()]


@asynccontextmanager
async def channel(port, *services):
    async with asyncio.timeout(4):
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            for service in services:
                writer.write(frame(service.encode()))
                assert await reader.readexactly(4) == b"OKAY", service
            yield reader, writer
        finally:
            writer.close()
            await writer.wait_closed()


async def invoke(port, service, serial=FIRST):
    async with channel(port, "host:transport:" + serial, service) as (reader, _):
        return await reader.read()


async def test_wire_examples_replay_byte_for_byte(server):
    _, port = server
    for exchange in json.loads((SAMPLES / "wire.json").read_text()):
        async with channel(port) as (reader, writer):
            writer.write(exchange["request_ascii"].encode("ascii"))
            assert await reader.read() == bytes.fromhex(exchange["response_hex"])


async def test_connect_startup_and_reject_foreign_listener(server, profile, tmp_path):
    lab, port = server
    assert await query(port, "host:version") == "0029"
    assert len((await query(port, "host:devices-l")).splitlines()) == 10
    assert (await verify(port, tmp_path, lab.instance, profile))["gaps"] == 0
    with pytest.raises(ValueError, match="instance"):
        await request(tmp_path, "wrong", "offline", FIRST)
    assert lab.devices[FIRST].online
    with pytest.raises(ValueError, match="unknown serial"):
        await request(tmp_path, lab.instance, "offline", "missing")
    with pytest.raises(ValueError, match="inventory"):
        await verify(port, tmp_path, lab.instance, dict(profile, devices=profile["devices"][:1]))

    async def impostor(reader, writer):
        # Even a server claiming the right instance cannot add devices.
        service = await read_frame(reader)
        answers = {b"host:version": b"0029", b"host:stp-instance": lab.instance.encode(),
                   b"host:devices-l": lab.listing(True) + b"EXTRA device\n"}
        writer.write(b"OKAY" + frame(answers[service]))
        writer.close()

    async with await asyncio.start_server(impostor, "127.0.0.1", 0) as other:
        with pytest.raises(ValueError, match="ADB inventory"):
            await verify(other.sockets[0].getsockname()[1], tmp_path, lab.instance, profile)
    with pytest.raises(ValueError, match="instance"):
        await verify(port, tmp_path, "replaced", profile)


async def test_boot_evidence_is_not_a_command_counter(server, tmp_path):
    lab, port = server
    d = lab.devices[FIRST]
    original = d.boot_id
    lab.offline, lab.boot = 0.03, 0.2
    async with channel(port, "host:track-devices") as (reader, _):
        assert b"STP-H01-01\tdevice\n" in await read_frame(reader)
        assert not await invoke(port, "reboot:")
        assert b"STP-H01-01\toffline\n" in await read_frame(reader)
        assert b"STP-H01-01\tdevice\n" in await read_frame(reader)
        assert await invoke(port, "shell:getprop sys.boot_completed") == b"0\n"
        while await invoke(port, "shell:getprop sys.boot_completed") != b"1\n":
            await asyncio.sleep(0.01)
    assert d.boot_id != original and d.ready
    await request(tmp_path, lab.instance, "ignore-reboot", FIRST)
    for _ in range(2):
        assert not await invoke(port, "reboot:")
    events = history(lab)
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    assert [e["monotonic_ns"] for e in events] == sorted(e["monotonic_ns"] for e in events)
    assert [e["event"] for e in events if e["event"] not in ("request", "received", "completed")] == [
        "reboot_accepted", "offline", "rebooted", "connected", "ready",
        "fault", "reboot_accepted", "reboot_ignored", "reboot_accepted", "reboot_ignored",
    ]
    ready = next(e for e in events if e["event"] == "ready")
    assert ready["old_boot_id"] == original and ready["boot_id"] == d.boot_id
    assert ready["ready"] and ready["generation"] == 2 and ready["host"] == "H01"
    for name in ("reboot", "ignored"):
        for line in (SAMPLES / f"{name}.jsonl").read_text().splitlines():
            sample = json.loads(line)
            emitted = next(e for e in events if e["event"] == sample["event"])
            assert sample["schema"] == emitted["schema"] == 1
            assert sample.keys() == emitted.keys()
    await request(tmp_path, lab.instance, "allow-reboot", FIRST)
    assert not d.ignore_reboot


async def test_shell_v2_no_host_execution_and_coverage_gap(server, profile, tmp_path):
    lab, port = server
    marker = tmp_path / "must-not-exist"
    raw = await invoke(port, f"shell,v2,raw:echo test; touch {marker}")
    assert raw.startswith(b"\x02") and b"unsupported" in raw
    assert raw.endswith(struct.pack("<BIB", 3, 1, 127))
    assert not marker.exists()
    gap = next(e for e in history(lab) if e["event"] == "coverage_gap")
    assert gap["serial"] == FIRST and "touch" in gap["command"]
    with pytest.raises(ValueError, match="unsupported"):
        await verify(port, tmp_path, lab.instance, profile)


def packet(kind, arg):
    return struct.pack("<4sI", kind, len(arg)) + arg


async def test_unknown_sync_operation_stops_admission_even_without_path(server, profile, tmp_path):
    lab, port = server
    async with channel(port, "host:transport:" + FIRST, "sync:") as (reader, writer):
        writer.write(packet(b"XXXX", b""))
        assert await reader.read() == packet(b"FAIL", b"unsupported sync request")
    gap = next(e for e in history(lab) if e["event"] == "coverage_gap")
    assert (gap["serial"], gap["command"]) == (FIRST, "sync:XXXX")
    with pytest.raises(ValueError, match="unsupported"):
        await verify(port, tmp_path, lab.instance, profile)


async def test_sync_interrupted_or_stale_never_commits(server):
    lab, port = server
    d = lab.devices[FIRST]
    d.files["/sdcard/test"] = (b"old", 0o100600, 4)
    start = packet(b"SEND", b"/sdcard/test,33188") + packet(b"DATA", b"new")
    selector = "host:transport:" + FIRST
    async with channel(port, selector, "sync:") as (reader, writer):
        writer.write(start)
        writer.write_eof()
        assert not await reader.read()
    assert d.files["/sdcard/test"][0] == b"old"
    async with channel(port, selector, "sync:") as (reader, writer):
        writer.write(start)
        lab.link(d, False)
        lab.link(d, True)
        writer.write(b"DONE" + bytes(4))
        assert not (await reader.read()).startswith(b"OKAY")
    assert d.files["/sdcard/test"][0] == b"old"
    async with channel(port, selector, "sync:") as (reader, writer):
        writer.write(start + b"DONE" + bytes(4))
        assert await reader.readexactly(8) == b"OKAY" + bytes(4)
    assert d.files["/sdcard/test"][0] == b"new"
    assert "/sdcard/test" not in lab.devices["STP-H01-02"].files


async def test_empty_push_consumes_fault_before_commit(server, tmp_path):
    lab, port = server
    device = lab.devices[FIRST]
    device.files["/sdcard/empty"] = (b"original", 0o100600, 4)
    await request(tmp_path, lab.instance, "interrupt-push", FIRST)
    empty = packet(b"SEND", b"/sdcard/empty,33188") + b"DONE" + bytes(4)
    for reply, content in ((b"", b"original"), (b"OKAY" + bytes(4), b"")):
        async with channel(port, "host:transport:" + FIRST, "sync:") as (reader, writer):
            writer.write(empty)
            writer.write_eof()
            assert await reader.read() == reply
        assert device.files["/sdcard/empty"][0] == content
    assert [e["result"] for e in history(lab) if e["event"] == "sync"] == ["failed", "ok"]


async def test_old_selected_socket_invalid_after_link_change(server):
    lab, port = server
    device = lab.devices[FIRST]
    async with channel(port, "host:transport-id:1") as (reader, writer):
        lab.link(device, False)
        lab.link(device, True)
        writer.write(frame(b"shell:setprop persist.quarantine 1"))
        assert await reader.readexactly(4) == b"FAIL"
    assert "persist.quarantine" not in device.props
    with pytest.raises(ValueError):
        await query(port, "host-transport-id:1:get-state")


async def test_device_settings_and_processes_are_private(server):
    lab, port = server
    assert not await invoke(port, "shell:setprop persist.virtual first")
    assert await invoke(port, "shell:getprop persist.virtual") == b"first\n"
    assert await invoke(port, "shell:getprop persist.virtual", "STP-H01-02") == b"\n"
    await invoke(port, "shell:ylogctl enable", "STP-H01-02")
    assert await invoke(port, "shell:pidof ylog", "STP-H01-02") == b"201\n"
    assert not await invoke(port, "shell:pidof ylog")
    assert lab.gaps == 0


async def test_link_fault_cancels_adbd_reattach(server, tmp_path):
    lab, port = server
    device = lab.devices[FIRST]
    boot = device.boot_id
    assert b"restarting" in await invoke(port, "root:")
    pending = device.adbd_restart
    assert pending is not None
    await request(tmp_path, lab.instance, "offline", FIRST)
    assert pending.cancelled() and not device.online
    await request(tmp_path, lab.instance, "online", FIRST)
    assert device.boot_id == boot and device.generation == 2
    assert await invoke(port, "shell:id -u") == b"0\n"


async def test_sigterm_with_live_subscription_and_no_evidence_reuse(tmp_path):
    directory = tmp_path / "run"
    args = [sys.executable, "-m", "tools.stp_selftest", "serve", "--profile", str(PROFILE),
            "--port", "0", "--run-dir", str(directory)]
    async with asyncio.timeout(8):
        proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE)
        try:
            hello = json.loads(await proc.stdout.readline())
            async with channel(hello["port"], "host:track-devices-l") as (reader, _):
                assert FIRST.encode() in await read_frame(reader)
                proc.terminate()
                assert await proc.wait() == 0
                assert await reader.read() == b""
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        evidence = (directory / "events.jsonl").read_bytes()
        assert json.loads(evidence.splitlines()[-1])["event"] == "stopped"
        restart = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE)
        stdout, _ = await restart.communicate()
        assert restart.returncode == 2 and not json.loads(stdout)["permit"]
        assert evidence == (directory / "events.jsonl").read_bytes()
