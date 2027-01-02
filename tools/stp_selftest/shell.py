"""Device-side command subset. Match entire probes, never evaluate shell syntax."""

from __future__ import annotations

import posixpath
import re
import time

from .state import Device
from .sync import DIRECTORIES

Result = tuple[int, str, str]
OK = (0, "", "")
ABSENT = (1, "", "")
ADB_PROBER_SCRIPT = "\n".join([
    'echo "__STP_PROP__boot=$(getprop sys.boot_completed)"',
    'echo "__STP_PROP__model=$(getprop ro.product.model)"',
    'echo "__STP_PROP__product=$(getprop ro.product.name)"',
    'echo "__STP_PROP__build=$(getprop ro.build.display.id)"',
    'echo "__STP_PROP__hw=$(getprop ro.hardware)"',
    'echo "__STP_PROP__plat=$(getprop ro.board.platform)"',
    "cap=$(cat /sys/class/power_supply/battery/capacity 2>/dev/null)",
    "tmp=$(cat /sys/class/power_supply/battery/temp 2>/dev/null)",
    'echo "__STP_PROP__sysfs_bat=$cap"',
    'echo "__STP_PROP__sysfs_temp=$tmp"',
    'if [ -z "$cap" ]; then',
    '  echo "__STP_DUMPSYS_BEGIN__"',
    "  dumpsys battery 2>/dev/null",
    '  echo "__STP_DUMPSYS_END__"',
    "fi",
    'echo "__STP_DF_BEGIN__"',
    "df -k /data 2>/dev/null",
    'echo "__STP_DF_END__"',
])
LOGFUNNEL_META_PROBE = (
    "printf 'SOC=%s\\nPLAT=%s\\nHW=%s\\nDISP=%s\\nFP=%s\\n' "
    '"$(getprop ro.soc.manufacturer)" '
    '"$(getprop ro.board.platform)" '
    '"$(getprop ro.hardware)" '
    '"$(getprop ro.build.display.id)" '
    '"$(getprop ro.build.fingerprint)"'
)
PS_PROBE = "ps -A -o PID,ARGS 2>/dev/null || ps -A 2>/dev/null || ps"
SYNC_TIME_RE = re.compile(
    r"date -u \d{12}\.\d{2} >/dev/null 2>&1 \|\| date -u -s '@\d+' >/dev/null 2>&1; date -u \+%s"
)
KILL_RE = re.compile(r"kill -(TERM|KILL) (\d+(?: \d+)*) 2>/dev/null; true")
FORCE_STOP_RE = re.compile(r"am force-stop ([A-Za-z0-9_.]+)")
LS_1P_RE = re.compile(r"ls -1p (/[A-Za-z0-9_./-]+)")
LS_ALLOWED_ROOTS = (
    "/data/ylog/uniview_exception",
    "/data/aee_exp",
    "/data/vendor/aee_exp",
)
BATTERY = (
    "dumpsys battery; printf '__STP_USB_CURRENT_MAX__='; "
    "cat /sys/class/power_supply/usb/current_max 2>/dev/null || true; "
    "printf '\\n__STP_USB_TYPE__='; cat /sys/class/power_supply/usb/type 2>/dev/null || true; "
    "printf '\\n'"
)
UNLOCK = (
    "input keyevent KEYCODE_WAKEUP; wm dismiss-keyguard 2>/dev/null || true; "
    "input keyevent 82; sleep 0.3; input keyevent 82; sleep 0.3; "
    "input keyevent 82; sleep 0.3; input keyevent KEYCODE_HOME"
)
PLATFORM = (
    "echo board_platform=$(getprop ro.board.platform);"
    "echo soc_manufacturer=$(getprop ro.soc.manufacturer);"
    "echo hardware=$(getprop ro.hardware);echo boot_hardware=$(getprop ro.boot.hardware);"
)
LOG_PROBE = (
    PLATFORM + "echo build_type=$(getprop ro.build.type);echo uid=$(id -u);"
    "echo has_ylogctl=$(if [ -x /product/bin/ylogctl ] || command -v ylogctl >/dev/null 2>&1; "
    "then echo 1; else echo 0; fi);"
    "echo has_loggerui=$(if pm path com.debug.loggerui >/dev/null 2>&1; then echo 1; else echo 0; fi)"
)
SYSDUMP_PROBE = (
    PLATFORM + "echo uid=$(id -u);"
    "if [ -e /proc/sprd_sysdump ]; then echo proc_exists=1; else echo proc_exists=0; fi"
)
SYSDUMP_STATE = (
    "echo persist=$(getprop persist.vendor.sysdump);echo trigger=$(getprop vendor.debug.sysdump.enabled);"
    "if [ -e /proc/sprd_sysdump ]; then echo proc_exists=1; "
    "echo proc_raw=$(cat /proc/sprd_sysdump 2>&1 | tr '\\n' ' '); "
    "else echo proc_exists=0; echo proc_raw=; fi"
)
GPU_FILE = "/sdcard/Auto/gpu_stress_loop.sh"
GPU_PROBE = (
    f"if [ -e {GPU_FILE} ] || [ -L {GPU_FILE} ]; then echo PRESENT; "
    "elif [ -r /sdcard ] && [ -x /sdcard ] && "
    "{ [ ! -d /sdcard/Auto ] || { [ -r /sdcard/Auto ] && [ -x /sdcard/Auto ]; }; }; "
    "then echo ABSENT; else exit 2; fi"
)


def lines(*values) -> Result:
    return 0, "".join(f"{v}\n" for v in values), ""


def _df_data_lines(d: Device) -> tuple[str, str]:
    avail = max(0, d.data_free_kb)
    used = 1_048_576
    total = avail + used
    pct = int(round((used / total) * 100)) if total > 0 else 0
    return (
        "Filesystem 1K-blocks Used Available Use% Mounted on",
        f"/dev/block/dm-1 {total} {used} {avail} {pct}% /data",
    )


def _list_allowed_dir(d: Device, raw_path: str) -> Result | None:
    if "\x00" in raw_path or ".." in raw_path.split("/"):
        return None
    target = posixpath.normpath(raw_path)
    if target.startswith("//"):
        target = "/" + target.lstrip("/")
    if not any(target == root or target.startswith(root + "/") for root in LS_ALLOWED_ROOTS):
        return None
    prefix = target.rstrip("/") + "/"
    exists = target in DIRECTORIES or any(p.startswith(prefix) for p in d.files)
    if not exists:
        return 1, "", f"ls: {target}: No such file or directory\n"
    entries: dict[str, bool] = {}
    for p in DIRECTORIES:
        if p.startswith(prefix) and p != prefix:
            entries[p[len(prefix):].split("/", 1)[0]] = True
    for p in d.files:
        if p.startswith(prefix):
            rest = p[len(prefix):]
            if "/" in rest:
                entries[rest.split("/", 1)[0]] = True
            else:
                entries.setdefault(rest, False)
    if not entries:
        return OK
    return lines(*(f"{name}/" if is_dir else name for name, is_dir in sorted(entries.items())))


def probe(d: Device, cmd: str) -> Result | None:
    p = d.props
    uid = "0" if d.rooted else "2000"
    sprd = d.platform == "UNISOC"
    if cmd == ADB_PROBER_SCRIPT:
        return lines(
            f"__STP_PROP__boot={int(d.ready)}",
            f"__STP_PROP__model={p['ro.product.model']}",
            f"__STP_PROP__product={p['ro.product.name']}",
            f"__STP_PROP__build={p['ro.build.display.id']}",
            f"__STP_PROP__hw={p['ro.hardware']}",
            f"__STP_PROP__plat={p['ro.board.platform']}",
            "__STP_PROP__sysfs_bat=87",
            "__STP_PROP__sysfs_temp=315",
            "__STP_DF_BEGIN__",
            *_df_data_lines(d),
            "__STP_DF_END__",
        )
    if cmd == LOGFUNNEL_META_PROBE:
        return lines(
            f"SOC={p.get('ro.soc.manufacturer', '')}",
            f"PLAT={p.get('ro.board.platform', '')}",
            f"HW={p.get('ro.hardware', '')}",
            f"DISP={p.get('ro.build.display.id', '')}",
            f"FP={p.get('ro.build.fingerprint', '')}",
        )
    if cmd in (LOG_PROBE, SYSDUMP_PROBE):
        common = [f"board_platform={p['ro.board.platform']}",
                  f"soc_manufacturer={p['ro.soc.manufacturer']}",
                  f"hardware={p['ro.hardware']}", f"boot_hardware={p['ro.boot.hardware']}", f"uid={uid}"]
        if cmd == SYSDUMP_PROBE:
            return lines(*common, f"proc_exists={int(sprd)}")
        return lines(*common, f"build_type={p['ro.build.type']}",
                     f"has_ylogctl={int(sprd)}", f"has_loggerui={int(not sprd)}")
    if cmd == SYSDUMP_STATE and sprd:
        value = p["persist.vendor.sysdump"]
        return lines(f"persist={value}", f"trigger={p['vendor.debug.sysdump.enabled']}",
                     "proc_exists=1", f"proc_raw=sysdump_status={int(value == 'on')}")
    if cmd in ("dumpsys battery", BATTERY):
        stats = ["Current Battery Service state:", "  USB powered: true", "  level: 87",
                 "  scale: 100", "  temperature: 315"]
        if cmd == BATTERY:
            stats.extend(["__STP_USB_CURRENT_MAX__=1500000", "__STP_USB_TYPE__=USB"])
        return lines(*stats)
    if cmd == "df /data":
        return lines("Filesystem 1K-blocks Used Available Use% Mounted on",
                     "/dev/block/dm-1 67108864 1048576 66060288 2% /data")
    if cmd == "df -k /data":
        return lines(*_df_data_lines(d))
    if cmd == PS_PROBE:
        rows = ["PID ARGS"]
        for name, pid in sorted(d.processes.items(), key=lambda kv: (kv[1], kv[0])):
            rows.append(f"{pid} {d.process_args.get(name, name)}")
        return lines(*rows)
    if re.fullmatch(r"ping -c 3 [a-zA-Z0-9_.-]+", cmd):
        return lines("64 bytes from virtual: icmp_seq=1 ttl=64 time=2.50 ms",
                     "rtt min/avg/max/mdev = 2.50/2.50/2.50/0.00 ms")
    if cmd == "cmd wifi status":
        return lines("Wi-Fi is enabled")
    if cmd == GPU_PROBE:
        return lines("PRESENT" if GPU_FILE in d.files else "ABSENT")
    if cmd in ("pgrep -f '[g]pu_stress_loop.sh'", "pgrep -f '[T]estStressGpu|[A]ndroidJUnitRunner'",
               "pm path com.tinno.autotesttool", "pm path com.transsion.testcaserepository"):
        return ABSENT
    if cmd == "dumpsys package com.tinno.autotesttool":
        return lines("Unable to find package: com.tinno.autotesttool")
    if cmd == "run-as com.tinno.autotesttool cat shared_prefs/powercycle_runner.xml":
        return 1, "", "run-as: unknown package: com.tinno.autotesttool\n"
    prefs = "/data/data/com.tinno.autotesttool/shared_prefs/powercycle_runner.xml"
    if cmd == f"if [ ! -f {prefs} ]; then echo __STP_PREFS_ABSENT__; else cat {prefs} 2>&1; fi":
        return lines("__STP_PREFS_ABSENT__")

    # Exact read-only primitives and batches used for SoC and time probes.
    def value(expr):
        if expr == "id -u":
            return uid
        if expr == "date +%s":
            return str(int(time.time() + d.clock_offset))
        if expr == "getprop sys.boot_completed":
            return str(int(d.ready))
        if re.fullmatch(r"getprop [\w.-]+", expr):
            return p.get(expr[8:], "")
        return None

    out = []
    for part in cmd.split(";"):
        part = part.strip()
        match = re.fullmatch(r'echo "?(\w+)=\$\(([^()]+)\)"?', part)
        val = value(match[2] if match else part)
        if val is None:
            return None
        out.append(f"{match[1]}={val}" if match else val)
    return lines(*out)


def logger(d: Device, cmd: str) -> Result | None:
    if d.platform == "UNISOC":
        if cmd == "ylogctl version":
            return lines("virtual-ylog-1")
        if cmd == "ylogctl query":
            if "ylog" not in d.processes:
                return lines("status = disable", "file = NULL")
            return lines("status = enable", "file = /data/ylog/current", "pid = 201",
                         "[1] android -> Open -> file", "[2] kernel -> Open -> file")
        if cmd == "ylogctl space":
            return lines("Root:/data/ylog APLogSize:1 DiskFreeSpace:65536 DiskReserved:1024",
                         "APLogMaxSize:" + d.settings.get("aplogmaxsize", "1024"))
        if cmd == "ylogctl enable":
            d.processes["ylog"] = 201
            return OK
        if re.fullmatch(r"ylogctl (rotatelog (enable|disable)|aplogmaxsize \d+)", cmd):
            _, key, value = cmd.split()
            d.settings[key] = value
            return OK
        return None

    match = re.fullmatch(
        r"am broadcast -a com\.debug\.loggerui\.ADB_CMD -e cmd_name "
        r"(start|set_total_log_size_\d+|set_auto_start_[01]) --ei cmd_target 1 "
        r"-n com\.debug\.loggerui/\.framework\.LogReceiver", cmd)
    if match:
        if match[1] == "start":
            d.processes["mobilelog"] = 202
            d.props["vendor.MB.running"] = "1"
            d.props["vendor.MB.realpath"] = "/data/debuglogger/mobilelog"
        else:
            key, _, value = match[1].rpartition("_")
            d.settings[key] = value
        return lines("Broadcast completed: result=0")
    if cmd == "cat /data/user/0/com.debug.loggerui/shared_prefs/*.xml 2>/dev/null || true":
        size = d.settings.get("set_total_log_size", "0")
        auto = str(d.settings.get("set_auto_start") == "1").lower()
        return lines(f'<string name="mobilelog_logsize">{size}</string>',
                     f'<boolean name="mobilelog_autostart" value="{auto}"/>')


def shell(d: Device, cmd: str) -> Result | None:
    cmd = cmd.strip()
    result = probe(d, cmd)
    if result is not None:
        return result
    if SYNC_TIME_RE.fullmatch(cmd):
        d.clock_offset = 0.0
        return lines(str(int(time.time())))
    kill_match = KILL_RE.fullmatch(cmd)
    if kill_match:
        target_pids = {int(tok) for tok in kill_match[2].split()}
        for name, pid in list(d.processes.items()):
            if pid in target_pids and name not in d.sticky_processes:
                d.processes.pop(name, None)
                d.process_args.pop(name, None)
        return OK
    ls_match = LS_1P_RE.fullmatch(cmd)
    if ls_match:
        return _list_allowed_dir(d, ls_match[1])
    if cmd == "cat /proc/sys/kernel/random/boot_id":
        return lines(d.boot_id)
    if re.fullmatch(r"cat /[\w./-]+", cmd) and ".." not in cmd[4:].split("/"):
        file = d.files.get(cmd[4:])
        if not file:
            return 1, "", "No such file or directory\n"
        return 0, file[0].decode(errors="replace"), ""
    if re.fullmatch(r"echo [\w.-]+", cmd):
        return lines(cmd[5:])
    if cmd == "false":
        return 1, "", ""
    if cmd == "echo out; echo err >&2; exit 7":
        return 7, "out\n", "err\n"
    if cmd == "true":
        return OK
    if cmd in ("pkill -f '[g]pu_stress_loop.sh'", "pkill -f '[T]estStressGpu|[A]ndroidJUnitRunner'"):
        return ABSENT
    if cmd == f"rm -f {GPU_FILE}":
        d.files.pop(GPU_FILE, None)
        return OK
    if cmd == "cmd connectivity airplane-mode disable":
        d.settings["global airplane_mode_on"] = "0"
        return OK
    if cmd == "cmd wifi set-wifi-enabled enabled":
        return OK
    force_stop_match = FORCE_STOP_RE.fullmatch(cmd)
    if force_stop_match and ".." not in force_stop_match[1]:
        pkg = force_stop_match[1]
        if pkg not in d.sticky_processes:
            d.processes.pop(pkg, None)
            d.process_args.pop(pkg, None)
        return OK
    if re.fullmatch(r"pidof [\w.]+", cmd):
        pid = d.processes.get(cmd[6:])
        return lines(pid) if pid else ABSENT
    if cmd in ("svc power stayon usb", "locksettings set-disabled true 2>/dev/null || true", UNLOCK):
        d.settings[cmd.split()[0]] = "1"
        return OK
    if re.fullmatch(r"settings get (global|system) \w+", cmd):
        return lines(d.settings.get(cmd[13:], "null"))
    if re.fullmatch(r"settings put (global|system) \w+ \w+", cmd):
        key, _, value = cmd[13:].rpartition(" ")
        d.settings[key] = value
        return OK
    if re.fullmatch(r"cmd alarm set-timezone [\w/+-]+", cmd):
        d.props["persist.sys.timezone"] = cmd.split()[-1]
        return OK
    if re.fullmatch(r"cmd alarm set-time \d{10,15}", cmd):
        d.clock_offset = int(cmd.split()[-1]) / 1000 - time.time()
        return OK
    if re.fullmatch(r"setprop [\w.-]+ [\w./-]+", cmd):
        _, key, value = cmd.split()
        if key.startswith("ro.") or key == "sys.boot_completed":
            return 1, "", "read-only property\n"
        if key == "vendor.debug.sysdump.enabled":
            if not d.rooted or d.platform != "UNISOC":
                return 1, "", "permission denied\n"
            d.props["persist.vendor.sysdump"] = "on" if value == "true" else "off"
        d.props[key] = value
        return OK
    return logger(d, cmd)
