# -*- coding: utf-8 -*-
"""V2-S6 U4：三项 Stage 4C 业务脚本的跨子进程离线单测。

测试通过真实 ``subprocess.run([sys.executable, script_path], env=...)`` 执行脚本，
并注入脱敏 fake ``adb``（固化 15.201 MTK / UNISOC Spike 方言夹具；零真串号、
零内网 IP、零凭据词表）。每组用例至少连续 3 拍跨进程执行，校验跨 tick 原子
状态、产物原子落盘、IPC 事件与通用安全红线。
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tools.dev.source_anchor import SourceGuard

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_ROOT = REPO_ROOT / "backend" / "agent" / "scripts"
FREEZE_SCRIPT = SCRIPTS_ROOT / "custom_freeze_recovery" / "custom_freeze_recovery.py"
MEMLEAK_SCRIPT = SCRIPTS_ROOT / "custom_memleak_monitor" / "custom_memleak_monitor.py"
LAYER_SCRIPT = SCRIPTS_ROOT / "custom_layer_leak_monitor" / "custom_layer_leak_monitor.py"

_RESULT_PREFIX = "__STP_RESULT__:"
_DEMO_SERIAL = "dev-demo-01"
_DOC_IP = "198.51.100.10"

_FAKE_ADB_PY = r'''# -*- coding: utf-8 -*-
import json
import os
import shlex
import sys
import time
from pathlib import Path

base = Path(__FAKE_ADB_DIR__)
state_path = base / "device.json"
log_path = base / "calls.jsonl"

args = sys.argv[1:]
with open(log_path, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(args, ensure_ascii=False) + "\n")

device = json.loads(state_path.read_text(encoding="utf-8"))

def save():
    tmp = base / "device.json.tmp"
    tmp.write_text(json.dumps(device, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, state_path)

def finish(text="", rc=0):
    sys.stdout.write(text)
    sys.stdout.flush()
    sys.exit(rc)

idx = 0
while idx < len(args) and args[idx].startswith("-"):
    flag = args[idx]
    if flag in ("-H", "-P", "-s") and idx + 1 < len(args):
        idx += 2
    else:
        idx += 1
rest = args[idx:]
if not rest:
    finish("", 1)
cmd = rest[0]

if cmd == "root":
    if device.get("root_fallback_works"):
        device["uid"] = "0"
        save()
        finish("restarting adbd as root\n", 0)
    finish("adbd cannot run as root in production builds\n", 1)

if cmd == "pull":
    remote = rest[1]
    local = rest[2]
    files = device.get("remote_files", {})
    if remote not in files:
        finish("remote object does not exist\n", 1)
    info = files[remote]
    size = int(info["size"])
    header = info.get("header", "JAVA PROFILE 1.0.3")
    extra = int(device.get("pull_extra_bytes", 0))
    body = (header + "\x00").encode("utf-8")
    target = size + extra
    if len(body) < target:
        body = body + b"\x00" * (target - len(body))
    else:
        body = body[:target]
    with open(local, "wb") as fh:
        fh.write(body)
    finish("1 file pulled\n", 0)

if cmd != "shell":
    finish("unknown adb command: %s\n" % cmd, 1)

remote_cmd = " ".join(rest[1:])
try:
    parts = shlex.split(remote_cmd)
except ValueError:
    finish("fake_adb: bad quoting\n", 1)
if not parts:
    finish("", 1)
head = parts[0]

props = device.setdefault("props", {})
pids = device.setdefault("pids", {})
dirs = device.setdefault("dirs", {})
history_files = device.setdefault("history_files", {})
remote_files = device.setdefault("remote_files", {})
legacy_files = device.setdefault("legacy_files", {})
tmp_files = device.setdefault("tmp_files", [])

if head == "getprop":
    prop = parts[1] if len(parts) > 1 else ""
    finish(props.get(prop, "") + "\n", 0)

if head == "id" and len(parts) >= 2 and parts[1] == "-u":
    finish(str(device.get("uid", "0")) + "\n", 0)

if head == "pidof":
    name = parts[1] if len(parts) > 1 else ""
    vals = pids.get(name, [])
    if isinstance(vals, str):
        vals = [vals]
    if vals:
        finish(" ".join(str(v) for v in vals) + "\n", 0)
    finish("", 1)

if head == "ps":
    finish(device.get("ps_output", ""), 0)

if head == "kill":
    device.setdefault("kill_calls", []).append(parts[1:])
    if len(parts) >= 3 and parts[1] in ("-TERM", "-15"):
        effect = device.get("on_kill", {})
        target_pkg = device.get("kill_target", "com.android.systemui")
        if "new_pid" in effect:
            pids[target_pkg] = [effect["new_pid"]]
        elif effect.get("remove_pid"):
            pids[target_pkg] = []
        for directory, entry in effect.get("dirs_add", {}).items():
            dirs.setdefault(directory, []).append(entry)
        for path, text in effect.get("history_append", {}).items():
            history_files[path] = history_files.get(path, "") + text
        if effect.get("dropbox_add"):
            device["dropbox"] = device.get("dropbox", "") + effect["dropbox_add"]
        save()
        finish("", 0)
    finish("fake_adb: unexpected kill form\n", 1)

if head == "dumpsys":
    if len(parts) >= 2 and parts[1] == "window":
        if len(parts) >= 3 and parts[2] == "windows":
            finish(device.get("window_windows", ""), 0)
        finish(device.get("window_dump", ""), 0)
    if len(parts) >= 2 and parts[1] == "activity":
        finish(device.get("systemui_dump", ""), 0)
    if len(parts) >= 2 and parts[1] == "SurfaceFlinger":
        if len(parts) >= 3 and parts[2] == "--list":
            text = device.get("sflist", "")
            if text is None:
                finish("", 1)
            finish(text, 0)
        finish(device.get("sf_full", "SurfaceFlinger dump\n"), 0)
    if len(parts) >= 2 and parts[1] == "meminfo":
        if len(parts) >= 3:
            name = parts[2]
            table = device.get("meminfo_proc", {})
            if name not in table:
                finish("No process found for: %s\n" % name, 0)
            entry = table[name]
            if isinstance(entry, dict) and entry.get("fail"):
                finish("", 1)
            finish(entry, 0)
        finish(device.get("meminfo_full", ""), 0)
    if len(parts) >= 2 and parts[1] == "dropbox":
        finish(device.get("dropbox", ""), 0)
    finish("fake_adb: unknown dumpsys\n", 1)

if head == "am" and len(parts) >= 2 and parts[1] == "dumpheap":
    remote = parts[3]
    stats = device.get("dump_stats")
    seq = list(stats) if stats else [int(device.get("dump_size", 4096))]
    remote_files[remote] = {
        "size": int(device.get("dump_size", 4096)),
        "header": device.get("dump_header", "JAVA PROFILE 1.0.3"),
        "stat_seq": seq,
    }
    save()
    finish("", 0)

if head == "stat":
    fmt = parts[2] if len(parts) >= 3 else "%s"
    path = parts[3] if len(parts) >= 4 else ""
    if path in remote_files:
        info = remote_files[path]
        seq = info.get("stat_seq") or [info["size"]]
        if len(seq) > 1:
            value = seq.pop(0)
            info["stat_seq"] = seq
        else:
            value = seq[0]
        save()
        if "%Y" in fmt:
            finish("%d %d\n" % (int(device.get("remote_mtime", int(time.time()))), value), 0)
        finish("%d\n" % value, 0)
    if path in legacy_files:
        info = legacy_files[path]
        size = info["size"]
        if "%Y" not in fmt:
            changes = device.get("legacy_size_change", {})
            if path in changes:
                change = changes[path]
                if isinstance(change, list) and change:
                    size = change.pop(0)
                    info["size"] = size
                    save()
                elif isinstance(change, int):
                    size = change
                    info["size"] = size
                    save()
        if "%Y" in fmt:
            finish("%d %d\n" % (int(info["mtime"]), int(size)), 0)
        finish("%d\n" % int(size), 0)
    finish("stat: cannot stat '%s': No such file or directory\n" % path, 1)

if head == "rm":
    path = parts[-1]
    if path in remote_files:
        del remote_files[path]
    if path in legacy_files:
        del legacy_files[path]
    if path.startswith("/data/local/tmp/"):
        name = path.rsplit("/", 1)[-1]
        if name in tmp_files:
            tmp_files.remove(name)
    save()
    finish("", 0)

if head == "ls":
    target = parts[-1]
    errors = device.get("ls_errors", {})
    if target in errors:
        if errors[target] == "denied":
            finish("ls: %s: Permission denied\n" % target, 1)
        finish("ls: %s: No such file or directory\n" % target, 1)
    if target == "/data/local/tmp":
        finish("\n".join(tmp_files) + ("\n" if tmp_files else ""), 0)
    if target in history_files:
        finish(target.rsplit("/", 1)[-1] + "\n", 0)
    if target in dirs:
        entries = dirs[target]
        finish("\n".join(entries) + ("\n" if entries else ""), 0)
    finish("ls: %s: No such file or directory\n" % target, 1)

if head == "date":
    finish(str(device.get("device_now", int(time.time()))) + "\n", 0)

if head == "cat":
    target = parts[-1]
    if target == "/proc/meminfo":
        finish(device.get("proc_meminfo", "MemTotal: 4096 kB\n"), 0)
    cat_errors = device.get("cat_errors", {})
    if target in cat_errors:
        finish("cat: %s: %s\n" % (target, cat_errors[target]), 1)
    if target in history_files:
        finish(history_files[target], 0)
    finish("cat: %s: No such file or directory\n" % target, 1)

if head == "df":
    finish(device.get("df_data", ""), 0)

if head == "logcat":
    finish(device.get("logcat", ""), 0)

finish("fake_adb: unknown shell command: %s\n" % remote_cmd, 1)
'''

_SPIKE_WINDOW_STUCK = """
  Window #0 Window{9f3a u0 NotificationShade}:
    mHasSurface=true
  Window #1 Window{9f3b u0 StatusBar}:
    mHasSurface=true
"""

_SPIKE_WINDOW_CLEAN = """
  Window #0 Window{9f3b u0 StatusBar}:
    mHasSurface=true
"""

_SPIKE_SYSTEMUI_QS_EXPANDED = """
  mQsExpanded=true
  mQsExpanding=false
  mQsExpanded=true
"""

_SPIKE_SYSTEMUI_QS_COLLAPSED = """
  mQsExpanded=false
  mQsExpanding=false
"""

_SPIKE_DF_DATA = (
    "Filesystem     1K-blocks     Used Available Use% Mounted on\n"
    "/dev/block/dm-9   5000000  1000000   4000000  20% /data\n"
)

_SPIKE_DROPBOX = (
    "Drop box contents: 2 entries\n"
    "2027-01-01 00:00:00 system_app_strictmode (44 bytes)\n"
    "2027-01-01 00:00:01 data_app_crash (128 bytes)\n"
)

_HEAP_COLUMNS = (
    "                   Pss  Private  Private  SwapPss      Rss      Heap     Heap     Heap\n"
    "                 Total    Dirty    Clean    Dirty    Total     Size    Alloc     Free\n"
    "                ------   ------   ------   ------   ------   ------   ------   ------\n"
)

_NO_RSS_COLUMNS = (
    "                   Pss  Private  Private  SwapPss\n"
    "                 Total    Dirty    Clean    Dirty\n"
    "                ------   ------   ------   ------\n"
)


def _meminfo_proc(pid: int, name: str, dalvik_pss: int, dalvik_rss: int | None = None) -> str:
    if dalvik_rss is not None:
        head = f"** MEMINFO in pid {pid} [{name}] **\n" + _HEAP_COLUMNS
        row = f"  Dalvik Heap    {dalvik_pss}    30000     1000        0    {dalvik_rss}    65536    30000    35536\n"
    else:
        head = f"** MEMINFO in pid {pid} [{name}] **\n" + _NO_RSS_COLUMNS
        row = f"  Dalvik Heap    {dalvik_pss}    30000     1000        0\n"
    return head + row


def _meminfo_full(
    system_rss_kb: int = 500000,
    launcher_rss_kb: int = 210000,
    systemui_rss_kb: int = 180000,
    settings_rss_kb: int = 90000,
) -> str:
    return (
        "Total RAM: 7,557,776K (status normal)\n"
        "Total RSS by process:\n"
        f"    {system_rss_kb:,}K: system (pid 1234) / activities\n"
        f"    {systemui_rss_kb:,}K: com.android.systemui (pid 2345) / activities\n"
        f"    {launcher_rss_kb:,}K: com.android.launcher3 (pid 3456) / activities\n"
        f"    {settings_rss_kb:,}K: com.android.settings (pid 4567)\n"
        "Total 123456K: end of section\n"
    )


def _base_device() -> dict:
    return {
        "props": {
            "sys.boot_completed": "1",
            "ro.board.platform": "mt6895",
            "ro.hardware": "mt6895",
            "ro.product.board": "MLD-NX2",
            "ro.product.hardware": "mt6895",
            "ro.boot.hardware": "mt6895",
            "dalvik.vm.heapsize": "512m",
            "dalvik.vm.heapgrowthlimit": "256m",
        },
        "uid": "0",
        "pids": {
            "com.android.systemui": ["2000"],
            "system_server": ["1234"],
            "com.android.launcher3": ["3456"],
            "com.android.settings": ["4567"],
        },
        "window_dump": _SPIKE_WINDOW_CLEAN,
        "systemui_dump": _SPIKE_SYSTEMUI_QS_COLLAPSED,
        "window_windows": (
            "  Window #0 Window{a u0 StatusBar}:\n"
            "  Window #1 Window{b u0 NavigationBar}:\n"
            "  Window #2 Window{c u0 NotificationShade}:\n"
        ),
        "sflist": "\n".join(
            f"RequestedLayerState{{layer_{i}#{i}}}" for i in range(115)
        )
        + "\n",
        "sf_full": "SurfaceFlinger full dump placeholder\n",
        "meminfo_full": _meminfo_full(),
        "meminfo_proc": {
            "system": _meminfo_proc(1234, "system", 104858, 104858),
            "com.android.launcher3": _meminfo_proc(3456, "com.android.launcher3", 65536, 65536),
            "com.android.systemui": _meminfo_proc(2345, "com.android.systemui", 65536, 65536),
            "com.android.settings": _meminfo_proc(4567, "com.android.settings", 65536, 65536),
        },
        "history_files": {
            "/data/aee_exp/db_history": (
                "/data/aee_exp/db.legacy.JE,Java (JE),0,0,0,0,0,0,"
                "com.android.systemui,2027-01-01 00:00:00\n"
            ),
            "/data/vendor/aee_exp/db_history": "",
        },
        "cat_errors": {},
        "dirs": {
            "/data/aee_exp": ["db_history", "legacy_dump_1"],
            "/data/ylog/uniview_exception": ["old_exc"],
            "/data/ylog/uniview_event": ["old_evt"],
        },
        "ls_errors": {},
        "dropbox": _SPIKE_DROPBOX,
        "remote_files": {},
        "legacy_files": {},
        "tmp_files": [],
        "logcat": "",
        "df_data": _SPIKE_DF_DATA,
        "device_now": 1767225600,
        "proc_meminfo": "MemTotal:        8000000 kB\nMemFree:         3000000 kB\n",
        "dump_size": 4096,
        "pull_extra_bytes": 0,
        "on_kill": {"new_pid": "4032"},
    }


class FakeAdb:
    def __init__(self, tmp_path: Path):
        self.dir = tmp_path / "fake_adb"
        self.dir.mkdir()
        self.py_path = self.dir / "fake_adb.py"
        self.py_path.write_text(
            _FAKE_ADB_PY.replace("__FAKE_ADB_DIR__", repr(str(self.dir))),
            encoding="utf-8",
        )
        self.adb_path = self.dir / "adb"
        self.adb_path.write_text(
            "#!/bin/sh\nexec "
            + shlex.quote(sys.executable)
            + " "
            + shlex.quote(str(self.py_path))
            + ' "$@"\n',
            encoding="utf-8",
        )
        self.adb_path.chmod(0o755)
        self.device_path = self.dir / "device.json"
        self.calls_path = self.dir / "calls.jsonl"
        self.set_device(_base_device())

    def get_device(self) -> dict:
        return json.loads(self.device_path.read_text(encoding="utf-8"))

    def set_device(self, device: dict) -> None:
        self.device_path.write_text(json.dumps(device, ensure_ascii=False), encoding="utf-8")

    def patch_device(self, **fields) -> None:
        device = self.get_device()
        device.update(fields)
        self.set_device(device)

    def patch_props(self, **props) -> None:
        device = self.get_device()
        device["props"].update(props)
        self.set_device(device)

    def calls(self) -> list:
        if not self.calls_path.exists():
            return []
        return [
            json.loads(line)
            for line in self.calls_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def reset_calls(self) -> None:
        if self.calls_path.exists():
            self.calls_path.unlink()

    def shell_commands(self) -> list[str]:
        commands = []
        for call in self.calls():
            idx = 0
            while idx < len(call) and call[idx].startswith("-"):
                if call[idx] in ("-H", "-P", "-s") and idx + 1 < len(call):
                    idx += 2
                else:
                    idx += 1
            rest = call[idx:]
            if rest and rest[0] == "shell":
                commands.append(" ".join(rest[1:]))
        return commands


class Workspace:
    def __init__(self, tmp_path: Path, fake: FakeAdb, name: str):
        self.root = tmp_path / name
        self.stage = self.root / "stage"
        self.stage.mkdir(parents=True)
        self.log_dir = self.root / "job-101-epoch-1"
        self.art_dir = self.log_dir / "custom_artifacts" / "s4c-step_00000000"
        self.log_dir.mkdir(parents=True)
        self.art_dir.mkdir(parents=True)
        self.fake = fake

    def env(
        self,
        *,
        params: dict | None = None,
        params_file: dict | None = None,
        params_file_missing: bool = False,
        step_id: str = "s4c-freeze",
        serial: str = _DEMO_SERIAL,
        adb_addr: str | None = None,
    ) -> dict:
        env = {
            "PATH": "/usr/bin:/bin",
            "STP_ADB_PATH": str(self.fake.adb_path),
            "STP_DEVICE_SERIAL": serial,
            "STP_JOB_ID": "101",
            "STP_EXECUTION_EPOCH": "1",
            "STP_STEP_ID": step_id,
            "STP_LOG_DIR": str(self.log_dir),
            "STP_CUSTOM_ARTIFACT_DIR": str(self.art_dir),
        }
        if adb_addr is not None:
            env["STP_ADB_ADDR"] = adb_addr
        if params_file is not None:
            path = self.stage / f"params-{len(list(self.stage.iterdir()))}.json"
            path.write_text(json.dumps(params_file), encoding="utf-8")
            env["STP_PARAMS_FILE"] = str(path)
        elif params_file_missing:
            env["STP_PARAMS_FILE"] = str(self.stage / "missing-params.json")
        merged_params = {"host_min_free_mb": 8}
        if params:
            merged_params.update(params)
        if params is not None or params_file is None:
            env["STP_STEP_PARAMS"] = json.dumps(merged_params)
        return env


def _run_script(script: Path, env: dict, timeout: int = 120) -> tuple[int, dict]:
    proc = subprocess.run(
        [sys.executable, str(script)],
        env=env,
        cwd=str(Path(env["STP_LOG_DIR"])),
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert lines, f"no stdout; rc={proc.returncode}; stderr={proc.stderr}"
    last = lines[-1]
    assert last.startswith(_RESULT_PREFIX), (proc.stdout, proc.stderr)
    payload = json.loads(last[len(_RESULT_PREFIX):])
    assert isinstance(payload.get("metrics"), dict)
    assert isinstance(payload.get("success"), bool)
    return proc.returncode, payload


def _assert_clean_artifacts(art_dir: Path) -> None:
    for path in art_dir.rglob("*"):
        name = path.name
        assert not name.startswith("."), f"dot residue: {path}"
        assert not name.endswith((".tmp", ".part", ".new")), f"temp residue: {path}"


def _state_file(log_dir: Path, script_name: str, step_id: str = "s4c-freeze") -> Path:
    digest = hashlib.sha256(step_id.encode("utf-8")).hexdigest()[:8]
    return log_dir / ".custom_4c_state" / f"{script_name}_{step_id}_{digest}.json"


def _stuck_device() -> dict:
    device = _base_device()
    device["window_dump"] = _SPIKE_WINDOW_STUCK
    device["systemui_dump"] = _SPIKE_SYSTEMUI_QS_EXPANDED
    device["pids"]["com.android.systemui"] = ["1760"]
    return device


class TestFreezeRecovery:
    def test_debounce_kill_term_and_events_across_three_ticks(self, tmp_path):
        fake = FakeAdb(tmp_path)
        fake.set_device(_stuck_device())
        ws = Workspace(tmp_path, fake, "freeze_three_ticks")
        env = ws.env(params={"confirm_count": 3, "cooldown_seconds": 300})

        rc1, payload1 = _run_script(FREEZE_SCRIPT, env)
        assert rc1 == 0 and payload1["success"] is True
        assert payload1["metrics"]["decision"] == "confirming"
        assert payload1["metrics"]["stuck_streak"] == 1
        assert fake.get_device().get("kill_calls") in (None, [])
        assert not any("kill" in cmd for cmd in fake.shell_commands())

        rc2, payload2 = _run_script(FREEZE_SCRIPT, env)
        assert rc2 == 0 and payload2["metrics"]["decision"] == "confirming"
        assert payload2["metrics"]["stuck_streak"] == 2
        assert fake.get_device().get("kill_calls") in (None, [])

        rc3, payload3 = _run_script(FREEZE_SCRIPT, env)
        assert rc3 == 0 and payload3["success"] is True
        metrics3 = payload3["metrics"]
        assert metrics3["decision"] == "recovered"
        assert metrics3["old_pid"] == 1760
        assert metrics3["new_pid"] == 4032
        assert metrics3["recovery_count"] == 1
        assert metrics3["kill_signal"] == "TERM"
        assert metrics3["aee_verify_status"] == "verified"
        assert metrics3["crash_delta"] == 0

        device = fake.get_device()
        assert device["kill_calls"] == [["-TERM", "1760"]]
        all_call_text = json.dumps(fake.calls())
        assert "am crash" not in all_call_text
        assert "-9" not in all_call_text and "-6" not in all_call_text
        assert "-TERM" in all_call_text
        assert "dumpsys activity service com.android.systemui" in fake.shell_commands()

        ipc_path = ws.log_dir / "custom_4c_events.jsonl"
        assert ipc_path.is_file()
        ipc_lines = ipc_path.read_text(encoding="utf-8").splitlines()
        assert len(ipc_lines) == 1
        event = json.loads(ipc_lines[0])
        assert set(event.keys()) == {"ts_unix_ms", "step_id", "event", "detail"}
        assert isinstance(event["ts_unix_ms"], int)
        assert event["step_id"] == "s4c-freeze"
        assert event["event"] == "systemui_restarted"
        assert event["detail"] == "1760->4032"

        artifact_events = ws.art_dir / "freeze_recovery_events.jsonl"
        assert artifact_events.is_file()
        artifact_event = json.loads(artifact_events.read_text(encoding="utf-8").splitlines()[0])
        assert artifact_event == event

        state_path = _state_file(ws.log_dir, "custom_freeze_recovery")
        assert state_path.name == "custom_freeze_recovery_s4c-freeze_4cc7f758.json"
        assert state_path.is_file()
        state = json.loads(state_path.read_text(encoding="utf-8"))
        assert state["stuck_streak"] == 0
        assert state["recovery_count"] == 1
        assert not (ws.art_dir / ".custom_4c_state").exists()
        assert not any(
            p.name.startswith("custom_freeze_recovery_")
            for p in ws.art_dir.rglob("*")
        )
        _assert_clean_artifacts(ws.art_dir)

    def test_non_consecutive_stuck_resets_streak(self, tmp_path):
        fake = FakeAdb(tmp_path)
        fake.set_device(_stuck_device())
        ws = Workspace(tmp_path, fake, "freeze_reset")
        env = ws.env(params={"confirm_count": 3})

        _, p1 = _run_script(FREEZE_SCRIPT, env)
        assert p1["metrics"]["decision"] == "confirming"
        assert p1["metrics"]["stuck_streak"] == 1

        fake.patch_device(
            window_dump=_SPIKE_WINDOW_CLEAN,
            systemui_dump=_SPIKE_SYSTEMUI_QS_COLLAPSED,
        )
        _, p2 = _run_script(FREEZE_SCRIPT, env)
        assert p2["metrics"]["decision"] == "not_stuck"
        assert p2["metrics"]["stuck_streak"] == 0

        fake.patch_device(
            window_dump=_SPIKE_WINDOW_STUCK,
            systemui_dump=_SPIKE_SYSTEMUI_QS_EXPANDED,
        )
        _, p3 = _run_script(FREEZE_SCRIPT, env)
        assert p3["metrics"]["decision"] == "confirming"
        assert p3["metrics"]["stuck_streak"] == 1
        assert fake.get_device().get("kill_calls") in (None, [])

    def test_cooldown_suppresses_repeated_recovery(self, tmp_path):
        fake = FakeAdb(tmp_path)
        fake.set_device(_stuck_device())
        ws = Workspace(tmp_path, fake, "freeze_cooldown")
        env = ws.env(params={"confirm_count": 2, "cooldown_seconds": 600})

        _, p1 = _run_script(FREEZE_SCRIPT, env)
        assert p1["metrics"]["decision"] == "confirming"
        _, p2 = _run_script(FREEZE_SCRIPT, env)
        assert p2["metrics"]["decision"] == "recovered"
        _, p3 = _run_script(FREEZE_SCRIPT, env)
        assert p3["metrics"]["decision"] == "confirming"
        assert p3["metrics"]["stuck_streak"] == 1
        _, p4 = _run_script(FREEZE_SCRIPT, env)
        assert p4["metrics"]["decision"] == "cooldown"
        assert len(fake.get_device()["kill_calls"]) == 1

    def test_boot_not_completed_and_qs_requires_activity_service(self, tmp_path):
        fake = FakeAdb(tmp_path)
        device = _stuck_device()
        device["props"]["sys.boot_completed"] = "0"
        fake.set_device(device)
        ws = Workspace(tmp_path, fake, "freeze_boot")
        env = ws.env(params={"confirm_count": 1})

        _, p1 = _run_script(FREEZE_SCRIPT, env)
        assert p1["metrics"]["decision"] == "boot_not_completed"
        assert fake.get_device().get("kill_calls") in (None, [])

        fake.patch_props(**{"sys.boot_completed": "1"})
        fake.patch_device(window_dump=_SPIKE_WINDOW_STUCK, systemui_dump=_SPIKE_SYSTEMUI_QS_COLLAPSED)
        _, p2 = _run_script(FREEZE_SCRIPT, env)
        assert p2["metrics"]["decision"] == "not_stuck"
        assert p2["metrics"]["qs_expanded"] is False
        assert fake.get_device().get("kill_calls") in (None, [])

        fake.patch_device(systemui_dump=_SPIKE_SYSTEMUI_QS_EXPANDED)
        _, p3 = _run_script(FREEZE_SCRIPT, env)
        assert p3["metrics"]["decision"] == "recovered"
        assert "dumpsys activity service com.android.systemui" in fake.shell_commands()

    def test_non_root_refuses_kill_and_root_fallback_is_opt_in(self, tmp_path):
        fake = FakeAdb(tmp_path)
        device = _stuck_device()
        device["uid"] = "2000"
        fake.set_device(device)
        ws = Workspace(tmp_path, fake, "freeze_root")
        env = ws.env(params={"confirm_count": 1})

        rc1, p1 = _run_script(FREEZE_SCRIPT, env)
        assert rc1 == 0 and p1["metrics"]["decision"] == "root_unavailable"
        assert fake.get_device().get("kill_calls") in (None, [])
        assert not any(call[-1:] == ["root"] for call in fake.calls())

        fake.patch_device(root_fallback_works=True)
        env2 = ws.env(params={"confirm_count": 1, "allow_root_fallback": True})
        rc2, p2 = _run_script(FREEZE_SCRIPT, env2)
        assert rc2 == 0 and p2["metrics"]["decision"] == "recovered"
        assert any(call[-1:] == ["root"] for call in fake.calls())
        assert fake.get_device()["kill_calls"] == [["-TERM", "1760"]]

    def test_unisoc_zero_crash_ignores_strictmode_and_skips_ap_tree(self, tmp_path):
        fake = FakeAdb(tmp_path)
        device = _stuck_device()
        device["props"].update(
            {
                "ro.board.platform": "ums9620",
                "ro.hardware": "ums9620",
                "ro.product.board": "P532AA",
                "ro.product.hardware": "ums9620",
                "ro.boot.hardware": "ums9620",
            }
        )
        device["on_kill"] = {
            "new_pid": "5001",
            "dropbox_add": "2027-01-01 00:00:02 system_app_strictmode (44 bytes)\n",
        }
        fake.set_device(device)
        ws = Workspace(tmp_path, fake, "freeze_unisoc")
        env = ws.env(params={"confirm_count": 1})

        rc, payload = _run_script(FREEZE_SCRIPT, env)
        assert rc == 0 and payload["metrics"]["decision"] == "recovered"
        assert payload["metrics"]["aee_verify_status"] == "verified"
        assert payload["metrics"]["crash_delta"] == 0
        commands = fake.shell_commands()
        assert any("/data/ylog/uniview_exception" in cmd for cmd in commands)
        assert any("/data/ylog/uniview_event" in cmd for cmd in commands)
        assert not any("/data/ylog/ap" in cmd for cmd in commands)
        assert not any("/data/aee_exp" in cmd for cmd in commands)
        assert not any("db_history" in cmd for cmd in commands)

    def test_mtk_crash_delta_detected_and_unreadable_marks_unverified(self, tmp_path):
        fake = FakeAdb(tmp_path)
        device = _stuck_device()
        device["on_kill"] = {
            "new_pid": "5100",
            "dirs_add": {"/data/aee_exp": "db.new_crash.JE"},
        }
        fake.set_device(device)
        ws = Workspace(tmp_path, fake, "freeze_mtk_crash")
        env = ws.env(params={"confirm_count": 1})
        _, p1 = _run_script(FREEZE_SCRIPT, env)
        assert p1["metrics"]["aee_verify_status"] == "crash_detected"
        assert p1["metrics"]["crash_delta"] == 1

        fake.patch_device(ls_errors={"/data/aee_exp": "denied"})
        env2 = ws.env(params={"confirm_count": 1, "cooldown_seconds": 0})
        _, p2 = _run_script(FREEZE_SCRIPT, env2)
        assert p2["metrics"]["aee_verify_status"] == "unverified"
        assert p2["metrics"]["crash_delta"] is None

    @pytest.mark.parametrize(
        "history_path",
        ["/data/aee_exp/db_history", "/data/vendor/aee_exp/db_history"],
    )
    def test_mtk_db_history_file_append_detected_after_kill(
        self, tmp_path, history_path
    ):
        fake = FakeAdb(tmp_path)
        device = _stuck_device()
        new_line = (
            "/data/aee_exp/db.new.JE,Java (JE),0,0,0,0,0,0,"
            "com.android.systemui,2027-01-02 00:00:01\n"
        )
        device["on_kill"] = {
            "new_pid": "5200",
            "history_append": {history_path: new_line},
        }
        dirs_before = {key: list(value) for key, value in device["dirs"].items()}
        dropbox_before = device["dropbox"]
        fake.set_device(device)
        ws = Workspace(tmp_path, fake, "freeze_history_append")
        env = ws.env(params={"confirm_count": 1})

        rc, payload = _run_script(FREEZE_SCRIPT, env)
        assert rc == 0 and payload["metrics"]["decision"] == "recovered"
        assert payload["metrics"]["aee_verify_status"] == "crash_detected"
        assert payload["metrics"]["crash_delta"] == 1
        device_after = fake.get_device()
        assert device_after["dirs"] == dirs_before
        assert device_after["dropbox"] == dropbox_before
        commands = fake.shell_commands()
        assert f"cat {history_path}" in commands
        assert not any("[ -e" in cmd for cmd in commands)

    def test_mtk_db_history_cat_permission_denied_marks_unverified(self, tmp_path):
        fake = FakeAdb(tmp_path)
        device = _stuck_device()
        device["cat_errors"] = {"/data/aee_exp/db_history": "Permission denied"}
        fake.set_device(device)
        ws = Workspace(tmp_path, fake, "freeze_history_denied")
        env = ws.env(params={"confirm_count": 1})

        rc, payload = _run_script(FREEZE_SCRIPT, env)
        assert rc == 0 and payload["metrics"]["decision"] == "recovered"
        assert payload["metrics"]["aee_verify_status"] == "unverified"
        assert payload["metrics"]["crash_delta"] is None
        commands = fake.shell_commands()
        assert "cat /data/aee_exp/db_history" in commands
        assert not any("[ -e" in cmd for cmd in commands)

    def test_mtk_db_history_missing_is_empty_and_verified(self, tmp_path):
        fake = FakeAdb(tmp_path)
        device = _stuck_device()
        device["history_files"] = {}
        device["on_kill"] = {"new_pid": "5300"}
        fake.set_device(device)
        ws = Workspace(tmp_path, fake, "freeze_history_missing")
        env = ws.env(params={"confirm_count": 1})

        rc, payload = _run_script(FREEZE_SCRIPT, env)
        assert rc == 0 and payload["metrics"]["decision"] == "recovered"
        assert payload["metrics"]["aee_verify_status"] == "verified"
        assert payload["metrics"]["crash_delta"] == 0
        commands = fake.shell_commands()
        assert "cat /data/aee_exp/db_history" in commands
        assert "cat /data/vendor/aee_exp/db_history" in commands
        assert not any("[ -e" in cmd for cmd in commands)

    @pytest.mark.parametrize(
        "base_content, appended, expected_delta",
        [
            (
                "/data/aee_exp/db.old.JE,Java (JE),0,0,0,0,0,0,"
                "com.android.systemui,2027-01-01 00:00:00\n",
                "/data/aee_exp/db.old.JE,Java (JE),0,0,0,0,0,0,"
                "com.android.systemui,2027-01-01 00:00:00\n",
                1,
            ),
            (
                "/data/aee_exp/db.old.JE,Java (JE),0,0,0,0,0,0,"
                "com.android.systemui,2027-01-01 00:00:00\n",
                "/data/aee_exp/db.a.JE,Java (JE),0,0,0,0,0,0,"
                "com.android.systemui,2027-01-02 00:00:01\n"
                "/data/aee_exp/db.b.JE,Java (JE),0,0,0,0,0,0,"
                "com.android.systemui,2027-01-02 00:00:02\n",
                2,
            ),
            (
                "/data/aee_exp/db.old.JE,Java (JE),0,0,0,0,0,0,"
                "com.android.systemui,2027-01-01 00:00:00",
                "\n",
                1,
            ),
        ],
    )
    def test_mtk_db_history_repeated_line_and_trailing_newline(
        self, tmp_path, base_content, appended, expected_delta
    ):
        fake = FakeAdb(tmp_path)
        device = _stuck_device()
        device["history_files"]["/data/aee_exp/db_history"] = base_content
        device["on_kill"] = {
            "new_pid": "5400",
            "history_append": {"/data/aee_exp/db_history": appended},
        }
        fake.set_device(device)
        ws = Workspace(tmp_path, fake, "freeze_history_edge")
        env = ws.env(params={"confirm_count": 1})

        rc, payload = _run_script(FREEZE_SCRIPT, env)
        assert rc == 0 and payload["metrics"]["decision"] == "recovered"
        assert payload["metrics"]["aee_verify_status"] == "crash_detected"
        assert payload["metrics"]["crash_delta"] == expected_delta

    def test_params_file_priority_adb_addr_and_input_injection(self, tmp_path):
        fake = FakeAdb(tmp_path)
        fake.set_device(_stuck_device())
        ws = Workspace(tmp_path, fake, "freeze_params")
        env = ws.env(
            params={"confirm_count": 99},
            params_file={"confirm_count": 2, "cooldown_seconds": 300},
            adb_addr=f"{_DOC_IP}:5555",
        )
        _, p1 = _run_script(FREEZE_SCRIPT, env)
        assert p1["metrics"]["decision"] == "confirming"
        assert p1["metrics"]["stuck_streak"] == 1
        first_call = fake.calls()[0]
        assert first_call[:5] == ["-H", _DOC_IP, "-P", "5555", "-s"]
        _, p2 = _run_script(FREEZE_SCRIPT, env)
        assert p2["metrics"]["decision"] == "recovered"

        fake.reset_calls()
        env_bad = ws.env(
            params={"confirm_count": 1, "target_package": "com.android.systemui;reboot"}
        )
        rc_bad, p_bad = _run_script(FREEZE_SCRIPT, env_bad)
        assert rc_bad == 1 and p_bad["success"] is False
        assert p_bad["metrics"]["decision"] == "invalid_param"
        assert fake.calls() == []

        env_serial = ws.env(params={"confirm_count": 1}, serial="dev; reboot")
        rc_serial, p_serial = _run_script(FREEZE_SCRIPT, env_serial)
        assert rc_serial == 1 and p_serial["metrics"]["decision"] == "invalid_param"
        assert fake.calls() == []

        env_port = ws.env(params={"confirm_count": 1}, adb_addr="5556")
        _, _ = _run_script(FREEZE_SCRIPT, env_port)
        assert fake.calls()[0][:2] == ["-P", "5556"]

        fake.reset_calls()
        env_colon = ws.env(params={"confirm_count": 1}, adb_addr=":5557")
        _, _ = _run_script(FREEZE_SCRIPT, env_colon)
        assert fake.calls()[0][:2] == ["-P", "5557"]

        rc_fb, p_fb = _run_script(
            FREEZE_SCRIPT, ws.env(params={"confirm_count": 1}, params_file_missing=True)
        )
        assert rc_fb == 0 and p_fb["metrics"]["decision"] in ("recovered", "cooldown")

    def test_state_corruption_resets_cleanly(self, tmp_path):
        fake = FakeAdb(tmp_path)
        fake.set_device(_stuck_device())
        ws = Workspace(tmp_path, fake, "freeze_corrupt")
        env = ws.env(params={"confirm_count": 2})
        state_path = _state_file(ws.log_dir, "custom_freeze_recovery")
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text("{corrupt json", encoding="utf-8")

        rc1, p1 = _run_script(FREEZE_SCRIPT, env)
        assert rc1 == 0 and p1["metrics"]["decision"] == "confirming"
        assert p1["metrics"]["stuck_streak"] == 1
        rc2, p2 = _run_script(FREEZE_SCRIPT, env)
        assert rc2 == 0 and p2["metrics"]["decision"] == "recovered"
        assert json.loads(state_path.read_text(encoding="utf-8"))["recovery_count"] == 1


_EARLY_LOGCAT = "I ActivityManager: Throwing OutOfMemoryError in system\n"


def _memleak_state(log_dir: Path) -> Path:
    return _state_file(log_dir, "custom_memleak_monitor")


def _set_meminfo(fake: FakeAdb, name: str, pid: int, pss: int, rss: int | None = None) -> None:
    device = fake.get_device()
    device["meminfo_proc"][name] = _meminfo_proc(pid, name, pss, rss)
    fake.set_device(device)


class TestMemleakMonitor:
    def test_heap_l1_l2_crossing_reset_and_no_daily_cap(self, tmp_path):
        fake = FakeAdb(tmp_path)
        _set_meminfo(fake, "system", 1234, 450888, 460000)
        ws = Workspace(tmp_path, fake, "memleak_levels")
        env = ws.env(step_id="s4c-freeze")

        rc1, p1 = _run_script(MEMLEAK_SCRIPT, env)
        assert rc1 == 0 and p1["success"] is True
        assert p1["metrics"]["decision"] == "dumped"
        assert p1["metrics"]["dumped"] == ["system_server"]
        state1 = json.loads(_memleak_state(ws.log_dir).read_text(encoding="utf-8"))
        assert state1["levels"]["system_server"] == 1
        assert state1["peak_pct"]["system_server"] >= 85.0
        assert state1["dump_count"] == 1
        assert _memleak_state(ws.log_dir).name == "custom_memleak_monitor_s4c-freeze_4cc7f758.json"
        assert (ws.art_dir / "meminfo_heap.txt").is_file()
        line1 = (ws.art_dir / "meminfo_heap.txt").read_text(encoding="utf-8").splitlines()[-1]
        assert "level=L1" in line1
        assert "systemui_restarted_by_4c=0" in line1
        assert "systemui_pid_changed=0" in line1
        stat_calls = [c for c in fake.shell_commands() if c.startswith("stat -c %s /data/local/tmp/stp_leak_")]
        assert len(stat_calls) == 3
        assert fake.get_device()["remote_files"] == {}
        hprof_files = sorted(ws.art_dir.glob("leak_system_server_*.hprof"))
        assert len(hprof_files) == 1
        assert hprof_files[0].read_bytes().startswith(b"JAVA PROFILE")
        assert hprof_files[0].stat().st_size == 4096

        _, p2 = _run_script(MEMLEAK_SCRIPT, env)
        assert p2["metrics"]["decision"] == "no_trigger"
        assert len(list(ws.art_dir.glob("leak_system_server_*.hprof"))) == 1

        _set_meminfo(fake, "system", 1234, 503317, 505000)
        _, p3 = _run_script(MEMLEAK_SCRIPT, env)
        assert p3["metrics"]["decision"] == "dumped"
        state3 = json.loads(_memleak_state(ws.log_dir).read_text(encoding="utf-8"))
        assert state3["levels"]["system_server"] == 2
        assert state3["dump_count"] == 2
        assert len(list(ws.art_dir.glob("leak_system_server_*.hprof"))) == 2
        line3 = (ws.art_dir / "meminfo_heap.txt").read_text(encoding="utf-8").splitlines()[-1]
        assert "level=L2" in line3

        _set_meminfo(fake, "system", 1234, 104858, 104858)
        _, p4 = _run_script(MEMLEAK_SCRIPT, env)
        assert p4["metrics"]["decision"] == "no_trigger"
        state4 = json.loads(_memleak_state(ws.log_dir).read_text(encoding="utf-8"))
        assert state4["levels"]["system_server"] == 0
        line4 = (ws.art_dir / "meminfo_heap.txt").read_text(encoding="utf-8").splitlines()[-1]
        assert "level=L0" in line4

        _set_meminfo(fake, "system", 1234, 450888, 460000)
        _, p5 = _run_script(MEMLEAK_SCRIPT, env)
        assert p5["metrics"]["decision"] == "dumped"
        state5 = json.loads(_memleak_state(ws.log_dir).read_text(encoding="utf-8"))
        assert state5["levels"]["system_server"] == 1
        assert state5["dump_count"] == 3
        assert len(list(ws.art_dir.glob("leak_system_server_*.hprof"))) == 3
        _assert_clean_artifacts(ws.art_dir)

    def test_logcat_early_system_server_cooldown_repeat_gate_and_gain(self, tmp_path):
        fake = FakeAdb(tmp_path)
        _set_meminfo(fake, "system", 1234, 262144, 262144)
        device = fake.get_device()
        device["logcat"] = _EARLY_LOGCAT
        fake.set_device(device)
        ws = Workspace(tmp_path, fake, "memleak_ss_early")
        env = ws.env()

        _, p1 = _run_script(MEMLEAK_SCRIPT, env)
        assert p1["metrics"]["decision"] == "dumped"
        assert p1["metrics"]["dumped"] == ["system_server"]
        state1 = json.loads(_memleak_state(ws.log_dir).read_text(encoding="utf-8"))
        assert state1["peak_pct"]["system_server"] >= 50.0
        assert state1["dump_count"] == 1

        _, p2 = _run_script(MEMLEAK_SCRIPT, env)
        assert p2["metrics"]["decision"] == "no_trigger"
        state2 = json.loads(_memleak_state(ws.log_dir).read_text(encoding="utf-8"))
        assert state2["dump_count"] == 1

        env_fast = ws.env(params={"ss_early_cooldown_seconds": 0})
        _, p3 = _run_script(MEMLEAK_SCRIPT, env_fast)
        assert p3["metrics"]["decision"] == "repeat_gate"

        _set_meminfo(fake, "system", 1234, 272630, 272630)
        _, p4 = _run_script(MEMLEAK_SCRIPT, env_fast)
        assert p4["metrics"]["decision"] == "repeat_gate"

        _set_meminfo(fake, "system", 1234, 293602, 293602)
        _, p5 = _run_script(MEMLEAK_SCRIPT, env_fast)
        assert p5["metrics"]["decision"] == "dumped"
        state5 = json.loads(_memleak_state(ws.log_dir).read_text(encoding="utf-8"))
        assert state5["dump_count"] == 2
        assert state5["peak_pct"]["system_server"] >= 56.0
        heap_line = (ws.art_dir / "meminfo_heap.txt").read_text(encoding="utf-8").splitlines()[-1]
        assert "early=Throwing OutOfMemoryError" in heap_line

    def test_logcat_early_apps_min_pct_cooldown_repeat_gate_and_gain(self, tmp_path):
        fake = FakeAdb(tmp_path)
        _set_meminfo(fake, "com.android.launcher3", 3456, 131072, 131072)
        device = fake.get_device()
        device["logcat"] = _EARLY_LOGCAT
        fake.set_device(device)
        ws = Workspace(tmp_path, fake, "memleak_app_early")
        env = ws.env()

        _, p0 = _run_script(MEMLEAK_SCRIPT, env)
        assert p0["metrics"]["decision"] == "no_trigger"

        _set_meminfo(fake, "com.android.launcher3", 3456, 170394, 170394)
        _, p1 = _run_script(MEMLEAK_SCRIPT, env)
        assert p1["metrics"]["decision"] == "dumped"
        assert p1["metrics"]["dumped"] == ["com.android.launcher3"]
        assert len(list(ws.art_dir.glob("leak_com.android.launcher3_*.hprof"))) == 1

        _, p2 = _run_script(MEMLEAK_SCRIPT, env)
        assert p2["metrics"]["decision"] == "cooldown"

        env_fast = ws.env(params={"app_cooldown_seconds": 0})
        _, p3 = _run_script(MEMLEAK_SCRIPT, env_fast)
        assert p3["metrics"]["decision"] == "repeat_gate"

        _set_meminfo(fake, "com.android.launcher3", 3456, 178258, 178258)
        _, p4 = _run_script(MEMLEAK_SCRIPT, env_fast)
        assert p4["metrics"]["decision"] == "repeat_gate"

        _set_meminfo(fake, "com.android.launcher3", 3456, 186122, 186122)
        _, p5 = _run_script(MEMLEAK_SCRIPT, env_fast)
        assert p5["metrics"]["decision"] == "dumped"
        state5 = json.loads(_memleak_state(ws.log_dir).read_text(encoding="utf-8"))
        assert state5["dump_count"] == 2
        assert len(list(ws.art_dir.glob("leak_com.android.launcher3_*.hprof"))) == 2
        launcher_lines = (
            (ws.art_dir / "meminfo_heap_launcher.txt")
            .read_text(encoding="utf-8")
            .splitlines()
        )
        assert launcher_lines
        assert "heap=181MB" in launcher_lines[-1]
        assert "early=Throwing OutOfMemoryError" in launcher_lines[-1]

    def test_rss_fallback_does_not_lift_heap_peak(self, tmp_path):
        fake = FakeAdb(tmp_path)
        device = fake.get_device()
        device["meminfo_full"] = _meminfo_full(system_rss_kb=1258544, launcher_rss_kb=210000)
        fake.set_device(device)
        ws = Workspace(tmp_path, fake, "memleak_rss")
        env = ws.env()

        _, p1 = _run_script(MEMLEAK_SCRIPT, env)
        assert p1["metrics"]["decision"] == "dumped"
        assert p1["metrics"]["dumped"] == ["system_server"]
        state1 = json.loads(_memleak_state(ws.log_dir).read_text(encoding="utf-8"))
        assert state1["peak_pct"] == {}
        assert state1["dump_count"] == 1
        assert state1["last_dump_at"]["system_server"] > 0

        _, p2 = _run_script(MEMLEAK_SCRIPT, env)
        assert p2["metrics"]["decision"] == "cooldown"
        state2 = json.loads(_memleak_state(ws.log_dir).read_text(encoding="utf-8"))
        assert state2["dump_count"] == 1

        env_fast = ws.env(params={"ss_rss_cooldown_seconds": 0})
        _, p3 = _run_script(MEMLEAK_SCRIPT, env_fast)
        assert p3["metrics"]["decision"] == "dumped"
        state3 = json.loads(_memleak_state(ws.log_dir).read_text(encoding="utf-8"))
        assert state3["peak_pct"] == {}
        assert state3["dump_count"] == 2

    def test_rss_app_and_missing_rss_column_falls_back_to_pss(self, tmp_path):
        fake = FakeAdb(tmp_path)
        device = fake.get_device()
        device["meminfo_full"] = _meminfo_full(
            system_rss_kb=500000, launcher_rss_kb=1050000
        )
        device["meminfo_proc"]["system"] = _meminfo_proc(1234, "system", 104858)
        fake.set_device(device)
        ws = Workspace(tmp_path, fake, "memleak_rss_app")
        env = ws.env()

        _, p1 = _run_script(MEMLEAK_SCRIPT, env)
        assert p1["metrics"]["decision"] == "dumped"
        assert p1["metrics"]["dumped"] == ["com.android.launcher3"]
        assert p1["metrics"]["heap_pct"]["system_server"] == pytest.approx(20.0, abs=0.1)
        state = json.loads(_memleak_state(ws.log_dir).read_text(encoding="utf-8"))
        assert state["peak_pct"] == {}
        line = (ws.art_dir / "meminfo_heap.txt").read_text(encoding="utf-8").splitlines()[-1]
        assert "heap=102MB" in line
        assert "pct=20.0%" in line

    def test_dual_disk_guard_blocks_and_state_advances_only_after_landing(self, tmp_path):
        fake = FakeAdb(tmp_path)
        _set_meminfo(fake, "system", 1234, 450888, 460000)
        device = fake.get_device()
        device["df_data"] = (
            "Filesystem     1K-blocks     Used Available Use% Mounted on\n"
            "/dev/block/dm-9   5000000  4500000    500000  90% /data\n"
        )
        fake.set_device(device)
        ws = Workspace(tmp_path, fake, "memleak_disk_guard")
        env = ws.env()

        _, p1 = _run_script(MEMLEAK_SCRIPT, env)
        assert p1["metrics"]["decision"] == "disk_guard"
        assert not any("am dumpheap" in cmd for cmd in fake.shell_commands())
        state1 = json.loads(_memleak_state(ws.log_dir).read_text(encoding="utf-8"))
        assert state1["levels"]["system_server"] == 0
        assert state1["peak_pct"] == {}
        assert state1["last_dump_at"]["system_server"] == 0.0
        assert state1["dump_count"] == 0

        device = fake.get_device()
        device["df_data"] = _SPIKE_DF_DATA
        fake.set_device(device)
        env_host_guard = ws.env(params={"host_min_free_mb": 1073741824})
        _, p2 = _run_script(MEMLEAK_SCRIPT, env_host_guard)
        assert p2["metrics"]["decision"] == "disk_guard"
        assert not any("am dumpheap" in cmd for cmd in fake.shell_commands())

        env_ok = ws.env(params={"host_min_free_mb": 1})
        _, p3 = _run_script(MEMLEAK_SCRIPT, env_ok)
        assert p3["metrics"]["decision"] == "dumped"
        state3 = json.loads(_memleak_state(ws.log_dir).read_text(encoding="utf-8"))
        assert state3["levels"]["system_server"] == 1
        assert state3["dump_count"] == 1
        _assert_clean_artifacts(ws.art_dir)

    def test_header_validation_pull_mismatch_and_corrupt_state(self, tmp_path):
        fake = FakeAdb(tmp_path)
        _set_meminfo(fake, "system", 1234, 450888, 460000)
        device = fake.get_device()
        device["dump_header"] = "NOT_A_PROFILE"
        fake.set_device(device)
        ws = Workspace(tmp_path, fake, "memleak_verify")
        env = ws.env()
        state_path = _memleak_state(ws.log_dir)
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text("{broken state", encoding="utf-8")

        _, p1 = _run_script(MEMLEAK_SCRIPT, env)
        assert p1["metrics"]["decision"] == "header_invalid"
        assert not list(ws.art_dir.glob("leak_*.hprof"))
        assert fake.get_device()["remote_files"] == {}
        state1 = json.loads(state_path.read_text(encoding="utf-8"))
        assert state1["levels"]["system_server"] == 0
        assert state1["dump_count"] == 0
        _assert_clean_artifacts(ws.art_dir)

        device = fake.get_device()
        device["dump_header"] = "JAVA PROFILE 1.0.3"
        device["pull_extra_bytes"] = 16
        fake.set_device(device)
        _, p2 = _run_script(MEMLEAK_SCRIPT, env)
        assert p2["metrics"]["decision"] == "pull_size_mismatch"
        assert not list(ws.art_dir.glob("leak_*.hprof"))
        assert fake.get_device()["remote_files"] == {}
        _assert_clean_artifacts(ws.art_dir)

        device = fake.get_device()
        device["pull_extra_bytes"] = 0
        fake.set_device(device)
        _, p3 = _run_script(MEMLEAK_SCRIPT, env)
        assert p3["metrics"]["decision"] == "dumped"
        hprofs = list(ws.art_dir.glob("leak_system_server_*.hprof"))
        assert len(hprofs) == 1
        assert hprofs[0].read_bytes().startswith(b"JAVA PROFILE")
        assert hprofs[0].stat().st_size == 4096
        assert fake.get_device()["remote_files"] == {}
        state3 = json.loads(state_path.read_text(encoding="utf-8"))
        assert state3["levels"]["system_server"] == 1
        assert state3["dump_count"] == 1
        _assert_clean_artifacts(ws.art_dir)

        _, p4 = _run_script(MEMLEAK_SCRIPT, env)
        assert p4["metrics"]["decision"] == "no_trigger"

    def test_stat_requires_three_consecutive_stable_samples(self, tmp_path):
        fake = FakeAdb(tmp_path)
        _set_meminfo(fake, "system", 1234, 450888, 460000)
        device = fake.get_device()
        device["dump_size"] = 8192
        device["dump_stats"] = [4096, 4096, 8192, 8192, 8192]
        fake.set_device(device)
        ws = Workspace(tmp_path, fake, "memleak_stat_seq")
        env = ws.env()

        _, p1 = _run_script(MEMLEAK_SCRIPT, env)
        assert p1["metrics"]["decision"] == "dumped"
        stat_calls = [c for c in fake.shell_commands() if c.startswith("stat -c %s /data/local/tmp/stp_leak_")]
        assert len(stat_calls) == 5
        hprofs = list(ws.art_dir.glob("leak_system_server_*.hprof"))
        assert len(hprofs) == 1
        assert hprofs[0].stat().st_size == 8192
        _assert_clean_artifacts(ws.art_dir)

    def test_four_curves_double_annotations_and_stale_cleanup(self, tmp_path):
        fake = FakeAdb(tmp_path)
        device = fake.get_device()
        device["pids"]["com.android.systemui"] = ["3000"]
        device["device_now"] = 1767225600
        device["legacy_files"] = {
            "/data/local/tmp/stp_leak_old_stable.hprof": {
                "mtime": 1767225600 - 10000,
                "size": 100,
            },
            "/data/local/tmp/stp_leak_old_growing.hprof": {
                "mtime": 1767225600 - 10000,
                "size": 100,
            },
            "/data/local/tmp/stp_leak_fresh.hprof": {
                "mtime": 1767225600 - 60,
                "size": 100,
            },
        }
        device["legacy_size_change"] = {
            "/data/local/tmp/stp_leak_old_growing.hprof": [200],
        }
        device["tmp_files"] = [
            "stp_leak_old_stable.hprof",
            "stp_leak_old_growing.hprof",
            "stp_leak_fresh.hprof",
        ]
        fake.set_device(device)
        ws = Workspace(tmp_path, fake, "memleak_curves")
        (ws.log_dir / "custom_4c_events.jsonl").write_text(
            json.dumps(
                {
                    "ts_unix_ms": 1767225500000,
                    "step_id": "s4c-freeze",
                    "event": "systemui_restarted",
                    "detail": "2000->3000",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        state_path = _memleak_state(ws.log_dir)
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "levels": {
                        "system_server": 0,
                        "com.android.launcher3": 0,
                        "com.android.systemui": 0,
                        "com.android.settings": 0,
                    },
                    "last_dump_at": {
                        "system_server": 0.0,
                        "com.android.launcher3": 0.0,
                        "com.android.systemui": 0.0,
                        "com.android.settings": 0.0,
                    },
                    "peak_pct": {},
                    "systemui_pid": "2000",
                    "ipc_last_ts_ms": 0,
                    "dump_count": 0,
                }
            ),
            encoding="utf-8",
        )
        env = ws.env()

        _, p1 = _run_script(MEMLEAK_SCRIPT, env)
        assert p1["metrics"]["systemui_restarted_by_4c"] is True
        assert p1["metrics"]["systemui_pid_changed"] is True
        assert p1["metrics"]["stale_removed"] == 1
        assert p1["metrics"]["decision"] == "no_trigger"

        for filename in (
            "meminfo_heap.txt",
            "meminfo_heap_launcher.txt",
            "meminfo_heap_apps.txt",
            "meminfo_rss_top.txt",
        ):
            path = ws.art_dir / filename
            assert path.is_file(), filename
            last_line = path.read_text(encoding="utf-8").splitlines()[-1]
            assert "systemui_restarted_by_4c=1" in last_line, filename
            assert "systemui_pid_changed=1" in last_line, filename
        apps_text = (ws.art_dir / "meminfo_heap_apps.txt").read_text(encoding="utf-8")
        assert "proc=com.android.systemui" in apps_text
        assert "proc=com.android.settings" in apps_text
        launcher_text = (ws.art_dir / "meminfo_heap_launcher.txt").read_text(encoding="utf-8")
        assert "proc=" not in launcher_text
        heap_text = (ws.art_dir / "meminfo_heap.txt").read_text(encoding="utf-8")
        assert "proc=" not in heap_text
        rss_text = (ws.art_dir / "meminfo_rss_top.txt").read_text(encoding="utf-8")
        assert "system=" in rss_text and "launcher=" in rss_text
        assert "systemui=" in rss_text and "settings=" in rss_text

        device_after = fake.get_device()
        legacy_keys = set(device_after["legacy_files"].keys())
        assert "/data/local/tmp/stp_leak_old_stable.hprof" not in legacy_keys
        assert "/data/local/tmp/stp_leak_old_growing.hprof" in legacy_keys
        assert "/data/local/tmp/stp_leak_fresh.hprof" in legacy_keys
        state_after = json.loads(state_path.read_text(encoding="utf-8"))
        assert state_after["systemui_pid"] == "3000"
        assert state_after["ipc_last_ts_ms"] == 1767225500000
        assert state_after["peak_pct"] == {}

        _, p2 = _run_script(MEMLEAK_SCRIPT, env)
        assert p2["metrics"]["systemui_restarted_by_4c"] is False
        assert p2["metrics"]["systemui_pid_changed"] is False
        for filename in (
            "meminfo_heap.txt",
            "meminfo_heap_launcher.txt",
            "meminfo_heap_apps.txt",
            "meminfo_rss_top.txt",
        ):
            last_line = (
                (ws.art_dir / filename).read_text(encoding="utf-8").splitlines()[-1]
            )
            assert "systemui_restarted_by_4c=0" in last_line, filename
            assert "systemui_pid_changed=0" in last_line, filename
        _assert_clean_artifacts(ws.art_dir)


_LAYER_FILE_NAMES = {
    "sflist.txt",
    "sf_full.txt",
    "windows.txt",
    "meminfo_proc.txt",
    "df_data.txt",
    "meminfo_system.txt",
    "meminfo_com.android.launcher3.txt",
    "meminfo_com.android.systemui.txt",
    "meminfo_com.android.settings.txt",
    "logcat_tail.txt",
    "meta.txt",
}


class TestLayerLeakMonitor:
    def test_trend_atomic_11_file_snapshot_and_cooldown(self, tmp_path):
        fake = FakeAdb(tmp_path)
        device = fake.get_device()
        del device["meminfo_proc"]["com.android.settings"]
        device["meminfo_proc"]["com.android.launcher3"] = {"fail": True}
        device["logcat"] = "01-01 00:00:00.000  100  100 I ActivityManager: boot\n"
        fake.set_device(device)
        ws = Workspace(tmp_path, fake, "layer_snapshot")
        env = ws.env(params={"layer_threshold": 10})

        rc1, p1 = _run_script(LAYER_SCRIPT, env)
        assert rc1 == 0 and p1["success"] is True
        assert p1["metrics"]["decision"] == "snapshot"
        assert p1["metrics"]["layers"] == 115
        assert p1["metrics"]["windows"] == 3
        snapshot_dir = ws.art_dir / p1["metrics"]["snapshot_dir"]
        assert re.fullmatch(r"layer_snap_\d{8}_\d{6}", snapshot_dir.name)
        assert snapshot_dir.is_dir()
        assert {p.name for p in snapshot_dir.iterdir()} == _LAYER_FILE_NAMES
        assert len(list(snapshot_dir.iterdir())) == 11
        sflist_lines = [
            line
            for line in (snapshot_dir / "sflist.txt").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert len(sflist_lines) == 115
        assert "RequestedLayerState{" in sflist_lines[0]
        meta = (snapshot_dir / "meta.txt").read_text(encoding="utf-8")
        assert "layers=115" in meta
        assert "windows=3" in meta
        assert "threshold=10" in meta
        settings_placeholder = (
            snapshot_dir / "meminfo_com.android.settings.txt"
        ).read_text(encoding="utf-8")
        assert settings_placeholder.startswith("#")
        assert "com.android.settings" in settings_placeholder
        launcher_placeholder = (
            snapshot_dir / "meminfo_com.android.launcher3.txt"
        ).read_text(encoding="utf-8")
        assert launcher_placeholder.startswith("#")
        assert "MemTotal" in (snapshot_dir / "meminfo_proc.txt").read_text(encoding="utf-8")
        assert "/data" in (snapshot_dir / "df_data.txt").read_text(encoding="utf-8")
        assert "boot" in (snapshot_dir / "logcat_tail.txt").read_text(encoding="utf-8")
        assert (snapshot_dir / "sf_full.txt").is_file()
        assert "Window" in (snapshot_dir / "windows.txt").read_text(encoding="utf-8")

        trend = (ws.art_dir / "surfaceflinger_layers.txt").read_text(encoding="utf-8")
        trend_lines = trend.splitlines()
        assert len(trend_lines) == 1
        assert "layers=115" in trend_lines[0] and "windows=3" in trend_lines[0]
        state_path = _state_file(ws.log_dir, "custom_layer_leak_monitor")
        assert state_path.name == "custom_layer_leak_monitor_s4c-freeze_4cc7f758.json"
        state1 = json.loads(state_path.read_text(encoding="utf-8"))
        assert state1["last_snap_layers"] == 115
        assert state1["snapshot_count"] == 1
        assert not (ws.art_dir / ".custom_4c_state").exists()
        _assert_clean_artifacts(ws.art_dir)

        _, p2 = _run_script(LAYER_SCRIPT, env)
        assert p2["metrics"]["decision"] == "cooldown"
        assert len(list(ws.art_dir.glob("layer_snap_*"))) == 1
        trend_lines2 = (
            (ws.art_dir / "surfaceflinger_layers.txt")
            .read_text(encoding="utf-8")
            .splitlines()
        )
        assert len(trend_lines2) == 2
        _assert_clean_artifacts(ws.art_dir)

    def test_growth_delta_gate_and_repeated_snapshots(self, tmp_path):
        fake = FakeAdb(tmp_path)
        ws = Workspace(tmp_path, fake, "layer_growth")
        env = ws.env(
            params={
                "layer_threshold": 100,
                "cooldown_seconds": 0,
                "layer_growth_delta": 200,
            }
        )

        _, p1 = _run_script(LAYER_SCRIPT, env)
        assert p1["metrics"]["decision"] == "snapshot"
        assert p1["metrics"]["snapshot_count"] == 1

        _, p2 = _run_script(LAYER_SCRIPT, env)
        assert p2["metrics"]["decision"] == "growth_below_delta"

        device = fake.get_device()
        device["sflist"] = (
            "\n".join(f"RequestedLayerState{{layer_{i}#{i}}}" for i in range(314)) + "\n"
        )
        fake.set_device(device)
        _, p3 = _run_script(LAYER_SCRIPT, env)
        assert p3["metrics"]["decision"] == "growth_below_delta"

        time.sleep(1.05)
        device = fake.get_device()
        device["sflist"] = (
            "\n".join(f"RequestedLayerState{{layer_{i}#{i}}}" for i in range(315)) + "\n"
        )
        fake.set_device(device)
        _, p4 = _run_script(LAYER_SCRIPT, env)
        assert p4["metrics"]["decision"] == "snapshot"
        assert p4["metrics"]["snapshot_count"] == 2
        snapshot_dirs = sorted(ws.art_dir.glob("layer_snap_*"))
        assert len(snapshot_dirs) == 2
        state = json.loads(
            _state_file(ws.log_dir, "custom_layer_leak_monitor").read_text(encoding="utf-8")
        )
        assert state["snapshot_count"] == 2
        assert state["last_snap_layers"] == 315
        _assert_clean_artifacts(ws.art_dir)

    def test_windows_fallback_unavailable_and_injection_rejected(self, tmp_path):
        fake = FakeAdb(tmp_path)
        device = fake.get_device()
        device["window_windows"] = ""
        device["window_dump"] = (
            "  Window #0 Window{x u0 StatusBar}:\n"
            "  Window #1 Window{y u0 NavigationBar}:\n"
        )
        fake.set_device(device)
        ws = Workspace(tmp_path, fake, "layer_fallback")
        env = ws.env(params={"layer_threshold": 10})
        _, p1 = _run_script(LAYER_SCRIPT, env)
        assert p1["metrics"]["decision"] == "snapshot"
        assert p1["metrics"]["windows"] == 2
        snapshot_dir = ws.art_dir / p1["metrics"]["snapshot_dir"]
        assert "StatusBar" in (snapshot_dir / "windows.txt").read_text(encoding="utf-8")

        fake.patch_device(sflist=None)
        _, p2 = _run_script(LAYER_SCRIPT, env)
        assert p2["success"] is True
        assert p2["metrics"]["decision"] == "layer_unavailable"

        fake.reset_calls()
        rc_bad, p_bad = _run_script(
            LAYER_SCRIPT,
            ws.env(params={"layer_threshold": "10; reboot"}),
        )
        assert rc_bad == 1 and p_bad["success"] is False
        assert p_bad["metrics"]["decision"] == "invalid_param"
        assert fake.calls() == []


class TestCommonRedlines:
    SCRIPTS = (
        ("custom_freeze_recovery", FREEZE_SCRIPT),
        ("custom_memleak_monitor", MEMLEAK_SCRIPT),
        ("custom_layer_leak_monitor", LAYER_SCRIPT),
    )

    def test_pure_stdlib_and_forbidden_constructs(self):
        allowed_imports = {
            "__future__",
            "datetime",
            "hashlib",
            "json",
            "os",
            "pathlib",
            "re",
            "shutil",
            "subprocess",
            "sys",
            "tempfile",
            "time",
        }
        word_parts = [
            "pass" + "word",
            "pass" + "wd",
            "p" + "wd",
            "sec" + "ret",
            "to" + "ken",
            "cred" + "ential",
            "api" + "_key",
            "private" + "_key",
        ]
        forbidden_word_re = re.compile("|".join(word_parts), re.IGNORECASE)
        for name, script in self.SCRIPTS:
            guard = (
                SourceGuard.of_repo_path(script.relative_to(REPO_ROOT).as_posix())
                .anchored("def _emit_result(")
                .anchored("def _run(")
            )
            guard.assert_absent("__file__", why="4C 脚本不得依赖 __file__ 定位本机资源")
            guard.assert_absent("shell=True", why="外部调用必须传 argv list，禁止本地 shell")
            guard.assert_absent("from backend", why="脚本包自包含，生产插桩不得 import 控制面包")
            guard.assert_absent("import backend", why="脚本包自包含，不依赖仓库源码路径")
            assert re.search(r"\bawk\b", guard.text) is None, name
            assert forbidden_word_re.search(guard.text) is None, name
            guard.assert_present("stdin=subprocess.DEVNULL", why="所有子进程关闭 stdin")
            guard.assert_present("capture_output=True", why="所有子进程捕获输出")
            tree = ast.parse(guard.text)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        assert alias.name.split(".")[0] in allowed_imports, (name, alias.name)
                elif isinstance(node, ast.ImportFrom):
                    assert node.level == 0, name
                    assert (node.module or "").split(".")[0] in allowed_imports, (
                        name,
                        node.module,
                    )

    def test_capabilities_and_family_tree_shape(self):
        for name in (
            "custom_freeze_recovery",
            "custom_memleak_monitor",
            "custom_layer_leak_monitor",
        ):
            family = SCRIPTS_ROOT / name
            assert (family / f"{name}.py").is_file()
            caps = json.loads((family / "capabilities.json").read_text(encoding="utf-8"))
            assert caps == {"capabilities": []}
            children = [p.name for p in family.iterdir()]
            assert not any(child.startswith("v") for child in children), (name, children)

    def test_go_shared_vector_and_step_key_parity(self):
        digest = hashlib.sha256(b"s4c-freeze").hexdigest()[:8]
        assert digest == "4cc7f758"
        assert _state_file(Path("/tmp"), "custom_freeze_recovery").name == (
            "custom_freeze_recovery_s4c-freeze_4cc7f758.json"
        )
        assert _state_file(Path("/tmp"), "custom_memleak_monitor").name == (
            "custom_memleak_monitor_s4c-freeze_4cc7f758.json"
        )
        assert _state_file(Path("/tmp"), "custom_layer_leak_monitor").name == (
            "custom_layer_leak_monitor_s4c-freeze_4cc7f758.json"
        )
        for _name, script in self.SCRIPTS:
            guard = SourceGuard.of_repo_path(
                script.relative_to(REPO_ROOT).as_posix()
            ).anchored("def _resolve_paths(")
            guard.assert_present(".custom_4c_state", why="状态目录固定在 STP_LOG_DIR 下")
            guard.assert_present("SafeCustom4CStepKey", why="step_key 与 Go 同算法需可追溯")

    def test_state_dir_never_written_into_artifact_dir(self):
        for _name, script in self.SCRIPTS:
            guard = SourceGuard.of_repo_path(
                script.relative_to(REPO_ROOT).as_posix()
            ).anchored('Path(log_dir) / ".custom_4c_state"')
            guard.assert_absent(
                'art_dir / ".custom_4c_state"',
                why="状态文件绝不写入产物目录（产物会被 4C 同步上传对象存储）",
            )

    def test_memleak_default_constants_match_v13_spec(self):
        tree = ast.parse(MEMLEAK_SCRIPT.read_text(encoding="utf-8"))
        constants = {}
        for node in tree.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target = node.targets[0]
                if isinstance(target, ast.Name) and isinstance(node.value, ast.Constant):
                    constants[target.id] = node.value.value
        assert constants["_DEFAULT_TIER1_PCT"] == 85.0
        assert constants["_DEFAULT_TIER2_PCT"] == 95.0
        assert constants["_DEFAULT_RESET_PCT"] == 35.0
        assert constants["_DEFAULT_EARLY_SIGNAL_MIN_PCT"] == 60.0
        assert constants["_DEFAULT_APP_COOLDOWN_SECONDS"] == 1800
        assert constants["_DEFAULT_SS_EARLY_COOLDOWN_SECONDS"] == 600
        assert constants["_DEFAULT_SS_RSS_COOLDOWN_SECONDS"] == 7200
        assert constants["_DEFAULT_RSS_THRESHOLD_KB"] == 1000000
        assert constants["_DEFAULT_REPEAT_GAIN_PP"] == 5.0
        assert constants["_DEFAULT_DEVICE_MIN_FREE_MB"] == 1024
        assert constants["_DEFAULT_HOST_MIN_FREE_MB"] == 2048

    def test_other_script_default_constants_match_spec(self):
        freeze = ast.parse(FREEZE_SCRIPT.read_text(encoding="utf-8"))
        freeze_constants = {}
        for node in freeze.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target = node.targets[0]
                if isinstance(target, ast.Name) and isinstance(node.value, ast.Constant):
                    freeze_constants[target.id] = node.value.value
        assert freeze_constants["_DEFAULT_CONFIRM_COUNT"] == 3
        assert freeze_constants["_DEFAULT_COOLDOWN_SECONDS"] == 300
        assert freeze_constants["_DEFAULT_ALLOW_ROOT_FALLBACK"] is False
        assert freeze_constants["_DEFAULT_TARGET_PACKAGE"] == "com.android.systemui"
        layer = ast.parse(LAYER_SCRIPT.read_text(encoding="utf-8"))
        layer_constants = {}
        for node in layer.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target = node.targets[0]
                if isinstance(target, ast.Name) and isinstance(node.value, ast.Constant):
                    layer_constants[target.id] = node.value.value
        assert layer_constants["_DEFAULT_LAYER_THRESHOLD"] == 3500
        assert layer_constants["_DEFAULT_COOLDOWN_SECONDS"] == 300
        assert layer_constants["_DEFAULT_LAYER_GROWTH_DELTA"] == 200

