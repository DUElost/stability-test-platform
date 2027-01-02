"""V2 Go Agent virtual-adb protocol, control primitives, and multi-host mux tests."""

from __future__ import annotations

import asyncio
import io
import json
import struct
import sys
import tarfile
import time
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path

import pytest

from tools.stp_selftest import v2_mux
from tools.stp_selftest.__main__ import handle_control, query, request
from tools.stp_selftest.server import frame, read_frame, serve_connection
from tools.stp_selftest.shell import ADB_PROBER_SCRIPT, LOGFUNNEL_META_PROBE, PS_PROBE
from tools.stp_selftest.state import Lab, load_profile

PROFILE = Path(__file__).resolve().parents[1] / "tools/stp_selftest/profile.json"
MTK_SERIAL = "STP-H01-01"
UNISOC_SERIAL = "STP-H01-02"


@pytest.fixture
def profile():
    return load_profile(PROFILE)


@pytest.fixture
async def server(tmp_path, profile):
    lab = Lab(profile, io.StringIO())
    async with await asyncio.start_server(partial(serve_connection, lab), "127.0.0.1", 0) as tcp:
        async with await asyncio.start_unix_server(
            partial(handle_control, lab), path=tmp_path / "control.sock"
        ):
            yield lab, tcp.sockets[0].getsockname()[1]


@asynccontextmanager
async def channel(port, *services):
    async with asyncio.timeout(5):
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            for service in services:
                writer.write(frame(service.encode()))
                assert await reader.readexactly(4) == b"OKAY", service
            yield reader, writer
        finally:
            writer.close()
            await writer.wait_closed()


def decode_shell_v2(raw: bytes) -> tuple[int, str, str]:
    stdout = bytearray()
    stderr = bytearray()
    rc = -1
    pos = 0
    while pos < len(raw):
        channel_id, length = struct.unpack_from("<BI", raw, pos)
        pos += 5
        payload = raw[pos : pos + length]
        pos += length
        if channel_id == 1:
            stdout.extend(payload)
        elif channel_id == 2:
            stderr.extend(payload)
        elif channel_id == 3:
            rc = payload[0]
    return rc, stdout.decode(), stderr.decode()


async def shell_v2(port: int, command: str, serial: str = MTK_SERIAL) -> tuple[int, str, str]:
    async with channel(port, f"host:transport:{serial}", f"shell,v2,TERM=dumb:{command}") as (reader, _):
        return decode_shell_v2(await reader.read())


def sync_packet(kind: bytes, arg: bytes) -> bytes:
    return struct.pack("<4sI", kind, len(arg)) + arg


async def sync_stat64(port: int, remote_path: str, serial: str) -> tuple[int, int, int, int]:
    async with channel(port, f"host:transport:{serial}", "sync:") as (reader, writer):
        writer.write(sync_packet(b"STA2", remote_path.encode()))
        await writer.drain()
        raw = await reader.readexactly(72)
        writer.write(sync_packet(b"QUIT", b""))
        await writer.drain()
    cmd, errno, _dev, _ino, mode, _nlink, _uid, _gid, size, _at, mtime, _ct = struct.unpack(
        "<4sIQQIIIIQQQQ", raw
    )
    assert cmd == b"STA2"
    return errno, mode, size, mtime


async def sync_list(port: int, remote_dir: str, serial: str) -> list[tuple[str, int, int, int]]:
    entries: list[tuple[str, int, int, int]] = []
    async with channel(port, f"host:transport:{serial}", "sync:") as (reader, writer):
        writer.write(sync_packet(b"LIST", remote_dir.encode()))
        await writer.drain()
        while True:
            tag = await reader.readexactly(4)
            if tag == b"DONE":
                await reader.readexactly(16)
                break
            assert tag == b"DENT", tag
            mode, size, mtime, name_len = struct.unpack("<IIII", await reader.readexactly(16))
            name = (await reader.readexactly(name_len)).decode()
            entries.append((name, mode, size, mtime))
        writer.write(sync_packet(b"QUIT", b""))
        await writer.drain()
    return entries


async def sync_recv(port: int, remote_path: str, serial: str) -> bytes:
    data = bytearray()
    async with channel(port, f"host:transport:{serial}", "sync:") as (reader, writer):
        writer.write(sync_packet(b"RECV", remote_path.encode()))
        await writer.drain()
        while True:
            tag, length = struct.unpack("<4sI", await reader.readexactly(8))
            if tag == b"DATA":
                data.extend(await reader.readexactly(length))
            elif tag == b"DONE":
                break
            else:
                msg = await reader.readexactly(length)
                raise AssertionError(f"unexpected sync frame {tag!r}: {msg!r}")
        writer.write(sync_packet(b"QUIT", b""))
        await writer.drain()
    return bytes(data)


def test_load_profile_max_devices_default_and_override(tmp_path):
    base = load_profile(PROFILE)
    devices_100 = [
        {"serial": f"DEV-{i:03d}", "platform": "MTK" if i % 2 == 0 else "UNISOC"}
        for i in range(100)
    ]
    p100 = tmp_path / "p100.json"
    p100.write_text(json.dumps({**base, "devices": devices_100}), encoding="utf-8")

    # Default ceiling stays at 10 for Phase 1 compatibility.
    with pytest.raises(ValueError, match="1..10"):
        load_profile(p100)

    loaded = load_profile(p100, max_devices=100)
    assert len(loaded["devices"]) == 100

    p101 = tmp_path / "p101.json"
    devices_101 = [*devices_100, {"serial": "DEV-100", "platform": "MTK"}]
    p101.write_text(json.dumps({**base, "devices": devices_101}), encoding="utf-8")
    with pytest.raises(ValueError, match="1..100"):
        load_profile(p101, max_devices=100)
    with pytest.raises(ValueError, match="max_devices"):
        load_profile(p100, max_devices=101)


async def test_adb_prober_and_logfunnel_metadata_probe(server):
    lab, port = server
    rc, stdout, stderr = await shell_v2(port, "\n" + ADB_PROBER_SCRIPT + "\n", MTK_SERIAL)
    assert (rc, stderr) == (0, "")
    assert "__STP_PROP__boot=1\n" in stdout
    assert "__STP_PROP__model=STP_MTK\n" in stdout
    assert "__STP_PROP__product=stp_mt6789\n" in stdout
    assert "__STP_PROP__build=STP_mt6789_test\n" in stdout
    assert "__STP_PROP__hw=mt6789\n" in stdout
    assert "__STP_PROP__plat=mt6789\n" in stdout
    assert "__STP_PROP__sysfs_bat=87\n" in stdout
    assert "__STP_PROP__sysfs_temp=315\n" in stdout
    assert "__STP_DF_BEGIN__\n" in stdout
    assert "67108864" in stdout
    assert "__STP_DF_END__\n" in stdout

    # When device is booting, boot prop reports 0.
    lab.devices[UNISOC_SERIAL].booting = True
    rc_u, stdout_u, stderr_u = await shell_v2(port, ADB_PROBER_SCRIPT, UNISOC_SERIAL)
    assert (rc_u, stderr_u) == (0, "")
    assert "__STP_PROP__boot=0\n" in stdout_u
    assert "__STP_PROP__hw=ums9230\n" in stdout_u
    lab.devices[UNISOC_SERIAL].booting = False

    rc_m, stdout_m, stderr_m = await shell_v2(port, LOGFUNNEL_META_PROBE, MTK_SERIAL)
    assert (rc_m, stderr_m) == (0, "")
    assert "SOC=MediaTek\nPLAT=mt6789\nHW=mt6789\nDISP=STP_mt6789_test\n" in stdout_m

    rc_mu, stdout_mu, stderr_mu = await shell_v2(port, LOGFUNNEL_META_PROBE, UNISOC_SERIAL)
    assert (rc_mu, stderr_mu) == (0, "")
    assert "SOC=Unisoc\nPLAT=ums9230\nHW=ums9230\nDISP=STP_ums9230_test\n" in stdout_mu
    assert lab.gaps == 0


async def test_all_v2_builtins_and_process_control_primitives(server, tmp_path):
    lab, port = server
    d = lab.devices[MTK_SERIAL]
    assert d.clock_offset == -90

    # 1. sync_device_time
    now = int(time.time())
    sync_cmd = f"date -u 010215042027.00 >/dev/null 2>&1 || date -u -s '@{now}' >/dev/null 2>&1; date -u +%s"
    rc, stdout, stderr = await shell_v2(port, sync_cmd, MTK_SERIAL)
    assert (rc, stderr) == (0, "")
    assert d.clock_offset == 0.0
    assert abs(int(stdout.strip()) - int(time.time())) <= 2

    # 2. check_data_free
    rc, stdout, stderr = await shell_v2(port, "df -k /data", MTK_SERIAL)
    assert (rc, stderr) == (0, "")
    assert "67108864" in stdout
    d.data_free_kb = 204_800
    rc, stdout, _ = await shell_v2(port, "df -k /data", MTK_SERIAL)
    assert rc == 0 and "204800" in stdout

    # 3. check_boot_completed
    rc, stdout, _ = await shell_v2(port, "getprop sys.boot_completed", MTK_SERIAL)
    assert (rc, stdout) == (0, "1\n")

    # 4. spawn-process + snapshot + probe_process (ps)
    status = await request(
        tmp_path,
        lab.instance,
        "spawn-process",
        MTK_SERIAL,
        {"name": "MonkeyTest.sh", "args": "/bin/sh /sdcard/MonkeyTest.sh --throttle 300"},
    )
    dev_snap = next(item for item in status["devices"] if item["serial"] == MTK_SERIAL)
    assert dev_snap["processes"] == [
        {
            "pid": 1000,
            "name": "MonkeyTest.sh",
            "args": "/bin/sh /sdcard/MonkeyTest.sh --throttle 300",
        }
    ]
    await request(tmp_path, lab.instance, "spawn-process", MTK_SERIAL, {"name": "com.stp.demo"})
    rc, stdout, stderr = await shell_v2(port, PS_PROBE, MTK_SERIAL)
    assert (rc, stderr) == (0, "")
    assert stdout.startswith("PID ARGS\n")
    assert "1000 /bin/sh /sdcard/MonkeyTest.sh --throttle 300\n" in stdout
    assert "1001 com.stp.demo\n" in stdout

    # 5. stop_process: sticky refuses kill -TERM, kill -KILL, and am force-stop
    await request(tmp_path, lab.instance, "set-sticky-process", MTK_SERIAL, {"name": "com.stp.demo"})
    rc, _, _ = await shell_v2(port, "kill -TERM 1000 1001 2>/dev/null; true", MTK_SERIAL)
    assert rc == 0
    assert "MonkeyTest.sh" not in d.processes
    assert "com.stp.demo" in d.processes

    rc, _, _ = await shell_v2(port, "kill -KILL 1001 2>/dev/null; true", MTK_SERIAL)
    assert rc == 0 and "com.stp.demo" in d.processes

    rc, _, _ = await shell_v2(port, "am force-stop com.stp.demo", MTK_SERIAL)
    assert rc == 0 and "com.stp.demo" in d.processes

    await request(tmp_path, lab.instance, "clear-sticky-process", MTK_SERIAL, {"name": "com.stp.demo"})
    rc, _, _ = await shell_v2(port, "am force-stop com.stp.demo", MTK_SERIAL)
    assert rc == 0 and "com.stp.demo" not in d.processes and "com.stp.demo" not in d.process_args

    # 6. kill-process control primitive and reboot cleanup
    await request(tmp_path, lab.instance, "spawn-process", MTK_SERIAL, {"name": "runner.sh"})
    await request(tmp_path, lab.instance, "kill-process", MTK_SERIAL, {"name": "runner.sh"})
    assert "runner.sh" not in d.processes

    await request(tmp_path, lab.instance, "spawn-process", MTK_SERIAL, {"name": "sticky.sh"})
    await request(tmp_path, lab.instance, "set-sticky-process", MTK_SERIAL, {"name": "sticky.sh"})
    lab.offline, lab.boot = 0.01, 0.01
    async with channel(port, f"host:transport:{MTK_SERIAL}", "reboot:") as (reader, _):
        assert await reader.read() == b""
    assert d.processes == {}
    assert d.process_args == {}
    assert d.sticky_processes == set()
    await asyncio.sleep(0.05)

    assert lab.gaps == 0


async def test_logfunnel_shell_sync_and_inject_crash_mtk_and_unisoc(server, tmp_path):
    lab, port = server

    # Empty pre-baseline checks must produce zero coverage_gap.
    for path in ("/data/aee_exp/db_history", "/data/vendor/aee_exp/db_history"):
        rc, stdout, stderr = await shell_v2(port, f"cat {path}", MTK_SERIAL)
        assert rc == 1 and stdout == "" and "No such file or directory" in stderr
    for root in ("/data/ylog/uniview_exception", "/data/aee_exp", "/data/vendor/aee_exp"):
        rc, stdout, stderr = await shell_v2(port, f"ls -1p {root}", UNISOC_SERIAL)
        assert (rc, stdout, stderr) == (0, "", "")

    # Inject MTK crashes with burst files.
    await request(
        tmp_path,
        lab.instance,
        "inject-crash",
        MTK_SERIAL,
        {
            "event_type": "NE",
            "package": "com.stp.race.bucket",
            "count": 2,
            "burst_dir_files": 3,
            "payload_bytes": 256,
        },
    )
    rc, hist, stderr = await shell_v2(port, "cat /data/aee_exp/db_history", MTK_SERIAL)
    assert (rc, stderr) == (0, "")
    hist_lines = [line for line in hist.splitlines() if line.strip()]
    assert len(hist_lines) == 2
    cols = hist_lines[0].split(",")
    assert len(cols) == 10
    assert cols[0] == "/data/aee_exp/db.01.NE"
    assert cols[1] == "Native (NE)"
    assert cols[8] == "com.stp.race.bucket"

    rc, ls_out, stderr = await shell_v2(port, "ls -1p /data/aee_exp", MTK_SERIAL)
    assert (rc, stderr) == (0, "")
    assert set(ls_out.splitlines()) == {"db.01.NE/", "db.02.NE/", "db_history"}

    # Nested sync LIST / STA2 / RECV on MTK event dir.
    top_entries = await sync_list(port, "/data/aee_exp", MTK_SERIAL)
    entry_map = {name: mode for name, mode, _, _ in top_entries}
    assert entry_map["db.01.NE"] == 0o40755
    assert entry_map["db_history"] & 0o170000 == 0o100000

    dir_entries = await sync_list(port, "/data/aee_exp/db.01.NE", MTK_SERIAL)
    assert {name for name, _, _, _ in dir_entries} == {
        "ZZ_INTERNAL",
        "__exp_main.txt",
        "burst_00.bin",
        "burst_01.bin",
        "burst_02.bin",
    }
    errno, mode, size, mtime = await sync_stat64(port, "/data/aee_exp/db.01.NE/ZZ_INTERNAL", MTK_SERIAL)
    assert errno == 0 and (mode & 0o170000) == 0o100000 and size > 0 and mtime > 0
    zz_text = (await sync_recv(port, "/data/aee_exp/db.01.NE/ZZ_INTERNAL", MTK_SERIAL)).decode()
    zz_cols = zz_text.strip().split(",")
    assert len(zz_cols) >= 8 and zz_cols[0] == "Native (NE)" and zz_cols[7] == "com.stp.race.bucket"
    burst = await sync_recv(port, "/data/aee_exp/db.01.NE/burst_00.bin", MTK_SERIAL)
    assert len(burst) == 256

    # Inject UNISOC crashes with burst files and validate JSONL + tar.gz archive.
    await request(
        tmp_path,
        lab.instance,
        "inject-crash",
        UNISOC_SERIAL,
        {
            "event_type": "JE",
            "package": "com.stp.race.bucket",
            "count": 2,
            "burst_dir_files": 2,
            "payload_bytes": 512,
        },
    )
    rc, ls_u, stderr = await shell_v2(port, "ls -1p /data/ylog/uniview_exception", UNISOC_SERIAL)
    assert (rc, stderr) == (0, "")
    assert set(ls_u.splitlines()) == {"JE.evt_001/", "JE.evt_002/"}

    u_entries = await sync_list(port, "/data/ylog/uniview_exception/JE.evt_001", UNISOC_SERIAL)
    u_names = {name for name, _, _, _ in u_entries}
    assert "unievent_info" in u_names
    assert "burst_00.bin" in u_names and "burst_01.bin" in u_names
    tar_names = [name for name in u_names if name.endswith(".tar.gz")]
    assert len(tar_names) == 1

    info_bytes = await sync_recv(port, "/data/ylog/uniview_exception/JE.evt_001/unievent_info", UNISOC_SERIAL)
    jsonl = [json.loads(line) for line in info_bytes.decode().splitlines() if line.strip()]
    assert len(jsonl) == 3
    assert jsonl[0]["software_version"] == "STP_ums9230_test"
    assert jsonl[1]["event_name"] == "JE"
    assert jsonl[2]["package_name"] == "com.stp.race.bucket"
    assert "kick_datetime" in jsonl[2]

    tar_bytes = await sync_recv(
        port, f"/data/ylog/uniview_exception/JE.evt_001/{tar_names[0]}", UNISOC_SERIAL
    )
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
        members = tf.getmembers()
        assert len(members) == 1 and members[0].name == "crash_payload.txt" and members[0].size > 0

    assert lab.gaps == 0


async def test_unknown_and_malicious_commands_trigger_coverage_gap_never_execute(server, tmp_path):
    lab, port = server
    marker = tmp_path / "must-not-be-created"
    malicious = [
        "rm -rf /",
        f"am force-stop com.foo; touch {marker}",
        f"kill -TERM 1000; touch {marker} 2>/dev/null; true",
        "ls -1p /etc",
        "ls -1p /data/ylog/uniview_exception/../../etc",
        f"ls -1p /data/aee_exp; touch {marker}",
        "cat /data/aee_exp/../../etc/passwd",
        f"date -u 010215042027.00 >/dev/null 2>&1 || date -u -s '@1' >/dev/null 2>&1; date -u +%s; touch {marker}",
    ]
    for idx, cmd in enumerate(malicious, 1):
        rc, _, stderr = await shell_v2(port, cmd, MTK_SERIAL)
        assert rc == 127, cmd
        assert "unsupported" in stderr, cmd
        assert lab.gaps == idx, cmd
        assert not marker.exists()


async def test_control_cli_params_json_and_validation(tmp_path):
    run_dir = tmp_path / "cli_run"
    serve_args = [
        sys.executable,
        "-m",
        "tools.stp_selftest",
        "serve",
        "--profile",
        str(PROFILE),
        "--port",
        "0",
        "--run-dir",
        str(run_dir),
    ]
    async with asyncio.timeout(10):
        proc = await asyncio.create_subprocess_exec(*serve_args, stdout=asyncio.subprocess.PIPE)
        try:
            hello = json.loads(await proc.stdout.readline())
            ctl = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "tools.stp_selftest",
                "control",
                "--run-dir",
                str(run_dir),
                "--instance",
                hello["instance"],
                "spawn-process",
                MTK_SERIAL,
                "--params-json",
                json.dumps({"name": "MonkeyTest.sh", "args": "sh MonkeyTest.sh"}),
                stdout=asyncio.subprocess.PIPE,
            )
            out, _ = await ctl.communicate()
            assert ctl.returncode == 0
            resp = json.loads(out)
            dev = next(d for d in resp["devices"] if d["serial"] == MTK_SERIAL)
            assert dev["processes"] == [{"pid": 1000, "name": "MonkeyTest.sh", "args": "sh MonkeyTest.sh"}]

            # Reject invalid inject-crash params cleanly.
            with pytest.raises(ValueError, match="event_type"):
                await request(
                    run_dir,
                    hello["instance"],
                    "inject-crash",
                    MTK_SERIAL,
                    {"event_type": "BAD", "package": "com.stp.x"},
                )
            with pytest.raises(ValueError, match="count"):
                await request(
                    run_dir,
                    hello["instance"],
                    "inject-crash",
                    MTK_SERIAL,
                    {"event_type": "NE", "package": "com.stp.x", "count": 65},
                )
            with pytest.raises(ValueError, match="payload_bytes"):
                await request(
                    run_dir,
                    hello["instance"],
                    "inject-crash",
                    MTK_SERIAL,
                    {"event_type": "NE", "package": "com.stp.x", "payload_bytes": 16},
                )
        finally:
            proc.terminate()
            await proc.wait()


def test_v2_mux_manifest_validation_boundaries():
    def make_host(idx: int, n_devices: int, *, serial_prefix: str | None = None, port: int = 0) -> dict:
        pfx = serial_prefix or f"H{idx:03d}"
        return {
            "host": f"twin-h{idx:03d}",
            "port": port,
            "offline_ms": 50,
            "boot_ms": 100,
            "devices": [
                {"serial": f"{pfx}-D{d:03d}", "platform": "MTK" if d % 2 == 0 else "UNISOC"}
                for d in range(n_devices)
            ],
        }

    # Max scale 150 hosts x 100 devices validates cleanly.
    valid_max = {"hosts": [make_host(i, 100) for i in range(150)]}
    normalized = v2_mux.validate_manifest(valid_max)
    assert len(normalized["hosts"]) == 150

    # Reject > 150 hosts, 0 hosts, > 100 devices/host, duplicate host, duplicate cross-host serial, duplicate port.
    with pytest.raises(ValueError, match="1..150"):
        v2_mux.validate_manifest({"hosts": []})
    with pytest.raises(ValueError, match="1..150"):
        v2_mux.validate_manifest({"hosts": [make_host(i, 1) for i in range(151)]})
    with pytest.raises(ValueError, match="1..100"):
        v2_mux.validate_manifest({"hosts": [make_host(1, 101)]})
    with pytest.raises(ValueError, match="duplicate host"):
        v2_mux.validate_manifest({"hosts": [make_host(1, 1), make_host(1, 1, serial_prefix="OTHER")]})
    with pytest.raises(ValueError, match="duplicate serial across hosts"):
        v2_mux.validate_manifest({"hosts": [make_host(1, 2, serial_prefix="DUP"), make_host(2, 2, serial_prefix="DUP")]})
    with pytest.raises(ValueError, match="duplicate non-zero port"):
        v2_mux.validate_manifest({"hosts": [make_host(1, 1, port=15037), make_host(2, 1, port=15037)]})


async def test_v2_mux_10_hosts_x_25_devices_isolation_and_graceful_shutdown(tmp_path):
    manifest = {
        "hosts": [
            {
                "host": f"h{h:02d}",
                "port": 0,
                "offline_ms": 20,
                "boot_ms": 40,
                "devices": [
                    {
                        "serial": f"TWIN-H{h:02d}-D{d:02d}",
                        "platform": "MTK" if d % 2 == 0 else "UNISOC",
                    }
                    for d in range(25)
                ],
            }
            for h in range(10)
        ]
    }
    manifest_path = tmp_path / "m.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    run_dir = tmp_path / "r"

    cmd = [
        sys.executable,
        "-m",
        "tools.stp_selftest.v2_mux",
        "serve",
        "--manifest",
        str(manifest_path),
        "--run-dir",
        str(run_dir),
    ]
    async with asyncio.timeout(15):
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE)
        try:
            started = json.loads(await proc.stdout.readline())
            assert started["event"] == "mux_started"
            assert started["pid"] == proc.pid
            hosts = started["hosts"]
            assert len(hosts) == 10
            ports = {h["port"] for h in hosts}
            assert len(ports) == 10 and all(p > 0 for p in ports)
            all_serials = [s for h in hosts for s in h["devices"]]
            assert len(all_serials) == 250 and len(set(all_serials)) == 250

            # Status helper queries all 10 hosts concurrently.
            mux_status = await v2_mux.status(run_dir)
            assert mux_status["total_hosts"] == 10
            assert mux_status["total_devices"] == 250
            assert mux_status["total_gaps"] == 0

            # Every host's TCP listener exposes only its own 25 devices.
            listings = await asyncio.gather(*(query(h["port"], "host:devices-l") for h in hosts))
            for host_info, listing in zip(hosts, listings, strict=True):
                visible = [line.split()[0] for line in listing.splitlines() if line.strip()]
                assert visible == host_info["devices"]

            # Isolation check: process + crash on host 0 dev 0 does not bleed to host 1 or host 0 dev 1.
            h0, h1 = hosts[0], hosts[1]
            s00, s01, s10 = h0["devices"][0], h0["devices"][1], h1["devices"][0]
            await v2_mux.control_host(h0, "spawn-process", s00, {"name": "MonkeyTest.sh"})
            await v2_mux.control_host(
                h0,
                "inject-crash",
                s00,
                {"event_type": "NE", "package": "com.stp.isolated", "count": 1},
            )
            rc00, ps00, _ = await shell_v2(h0["port"], PS_PROBE, s00)
            rc01, ps01, _ = await shell_v2(h0["port"], PS_PROBE, s01)
            rc10, ps10, _ = await shell_v2(h1["port"], PS_PROBE, s10)
            assert rc00 == 0 and "MonkeyTest.sh" in ps00
            assert rc01 == 0 and "MonkeyTest.sh" not in ps01
            assert rc10 == 0 and "MonkeyTest.sh" not in ps10

            rc_c00, hist00, _ = await shell_v2(h0["port"], "cat /data/aee_exp/db_history", s00)
            rc_c10, hist10, _ = await shell_v2(h1["port"], "cat /data/aee_exp/db_history", s10)
            assert rc_c00 == 0 and "com.stp.isolated" in hist00
            assert rc_c10 == 1 and hist10 == ""

            # CLI `v2_mux status` works against the live run_dir.
            cli_status = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "tools.stp_selftest.v2_mux",
                "status",
                "--run-dir",
                str(run_dir),
                stdout=asyncio.subprocess.PIPE,
            )
            cli_status_out, _ = await cli_status.communicate()
            assert cli_status.returncode == 0
            parsed_status = json.loads(cli_status_out)
            assert parsed_status["total_hosts"] == 10
            assert parsed_status["total_devices"] == 250
            assert parsed_status["total_gaps"] == 0

            # Graceful SIGTERM with active tracker subscriber closes cleanly and cleans all sockets.
            async with channel(h0["port"], "host:track-devices-l") as (reader, _):
                assert s00.encode() in await read_frame(reader)
                assert v2_mux.stop(run_dir, timeout=5.0) is True
                assert await proc.wait() == 0
                assert await reader.read() == b""
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()

        for h in hosts:
            host_dir = Path(h["run_dir"])
            assert not (host_dir / "control.sock").exists()
            events = [json.loads(line) for line in (host_dir / "events.jsonl").read_text().splitlines()]
            assert events[0]["event"] == "started"
            assert events[-1]["event"] == "stopped"

        # Reusing an existing run_dir fails cleanly without clobbering events.jsonl.
        first_evidence = (Path(hosts[0]["run_dir"]) / "events.jsonl").read_bytes()
        restart = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE)
        restart_out, _ = await restart.communicate()
        assert restart.returncode == 2
        assert json.loads(restart_out)["event"] == "mux_error"
        assert (Path(hosts[0]["run_dir"]) / "events.jsonl").read_bytes() == first_evidence
