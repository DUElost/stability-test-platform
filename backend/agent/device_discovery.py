"""
设备发现和采集模块 - 用于测试
"""
import logging
import os
import re
import signal
import subprocess
import sys
import time
from typing import Callable, Dict, List, Any, Optional, Tuple

from .device_platform import PLATFORM_UNKNOWN, detect_device_platform

logger = logging.getLogger(__name__)

_STATIC_DEVICE_SERIALS_ENV = "STP_STATIC_DEVICE_SERIALS"
_ADB_SERVER_PORT_ENV = "ANDROID_ADB_SERVER_PORT"
_DEFAULT_ADB_SERVER_PORT = 5037
_ADB_FORK_SERVER_LINE_RE = re.compile(r"^\s*(\d+)\s+(\d+)\s+(.+)$")
_ADB_FORK_SERVER_ARGS_RE = re.compile(r"\bfork-server\s+server\b")
_ADB_PORT_RE = re.compile(r"(?:-L\s+tcp:(\d+)|-P\s+(\d+))")

# #2757：df 容量 token 的单位后缀（toybox 人类可读形态；busybox 是裸 1K-blocks）
_DF_SIZE_SUFFIXES = {
    "T": 1024 ** 4,
    "G": 1024 ** 3,
    "M": 1024 ** 2,
    "K": 1024,
}


def _parse_df_size(token: str) -> Optional[int]:
    """df 输出里的单个容量 token → 字节数；非容量 token（`53%`、挂载点）→ None。"""
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([TGMK]?)", token.strip())
    if not match:
        return None
    unit = _DF_SIZE_SUFFIXES.get(match.group(2).upper(), 1)
    return int(float(match.group(1)) * unit)


def parse_df_data(output: str) -> Tuple[Optional[int], Optional[int]]:
    """``df /data`` 输出 → ``(total_bytes, used_bytes)``；解析不出返回 ``(None, None)``。

    兼容四种真实形态（判据保守，对不上就 None，不猜）：

    - toybox 两行表：``<fs> <size> <used> <avail> <pct> <mount>``（size 带人类后缀）
    - busybox 两行表：同列布局，但表头是 ``1K-blocks``——裸数字是 KiB，须 ×1024
    - toybox 单行：``/data: <used> <avail> <pct> /data``（total = used + avail）
    - bind 穿透两行表（#3133，ZTE Z2581/Z2582、部分 MLD 实测）：列布局同 busybox，
      但 ``df /data`` 解析到 bind/穿透挂载，**Mounted on 列显示规范挂载点**
      （``/mnt/pass_through/0/emulated``），整行无 ``/data`` 字样——数据行以
      ``/dev`` 文件系统列开头。

    数据行判据（#2757 只认 ``/data`` 字样，#3133 扩为「含 /data 或以 /dev 开头」）：
    ``df`` 带路径参数时只回该文件系统一行，故取首个匹配行无歧义；表头行
    （``Filesystem …``）与错误行（``df: /data: No such …``）天然不匹配 /dev 前缀。
    """
    lines = output.splitlines()
    one_k_blocks = any("1K-blocks" in line for line in lines)
    rows = [
        line for line in lines
        if "/data" in line or line.lstrip().startswith("/dev")
    ]
    if not rows:
        return (None, None)
    tokens = rows[0].split()
    if not tokens:
        return (None, None)

    def _size(token: str) -> Optional[int]:
        parsed = _parse_df_size(token)
        if parsed is None:
            return None
        return parsed * 1024 if one_k_blocks else parsed

    sizes = [s for s in (_size(t) for t in tokens[1:]) if s is not None]
    if tokens[0].endswith(":"):
        # 单行形态：首 token 是 `/data:`，其后可解析的容量依次是 used / avail
        if len(sizes) >= 2:
            return (sizes[0] + sizes[1], sizes[0])
        return (None, None)
    # 两行表形态：跳过 fs 列后依次是 size / used / avail
    if len(sizes) >= 2:
        return (sizes[0], sizes[1])
    return (None, None)


def collect_device_disk(adb_path: str, serial: str) -> Dict[str, Optional[int]]:
    """采集单台设备 ``/data`` 分区容量（#2757）。失败/解析不出 → None 字段。

    静态设备（dev 夹具，``STP_STATIC_DEVICE_SERIALS``）无真实存储，直接返回
    None——不伪造容量，覆盖率统计保持诚实。
    """
    empty = {"disk_total": None, "disk_used": None}
    if serial in set(_static_device_serials()):
        return dict(empty)
    try:
        result = subprocess.run(
            [adb_path, "-s", serial, "shell", "df", "/data"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except Exception as e:
        logger.debug("device_disk_df_failed serial=%s error=%s", serial, e)
        return dict(empty)
    total, used = parse_df_data(result.stdout or "")
    if total is None:
        logger.debug(
            "device_disk_df_unparsed serial=%s out=%r", serial, (result.stdout or "")[:120],
        )
    return {"disk_total": total, "disk_used": used}


def _static_device_serials() -> list[str]:
    """Optional dev/testing override: provide a static device list without ADB.

    When set (CSV), HeartbeatThread will report these devices as connected so
    control-plane smoke tests can run in environments without adb/real devices.
    """
    raw = os.getenv(_STATIC_DEVICE_SERIALS_ENV, "").strip()
    if not raw:
        return []
    return [s.strip() for s in raw.split(",") if s.strip()]


def get_adb_server_port() -> int:
    """Return the ADB server port Agent should own (env or default 5037)."""
    raw = os.getenv(_ADB_SERVER_PORT_ENV, "").strip()
    if not raw:
        return _DEFAULT_ADB_SERVER_PORT
    try:
        port = int(raw)
    except ValueError:
        logger.warning(
            "adb_server_port_invalid value=%r using_default=%d",
            raw, _DEFAULT_ADB_SERVER_PORT,
        )
        return _DEFAULT_ADB_SERVER_PORT
    if not 1 <= port <= 65535:
        logger.warning(
            "adb_server_port_out_of_range value=%d using_default=%d",
            port, _DEFAULT_ADB_SERVER_PORT,
        )
        return _DEFAULT_ADB_SERVER_PORT
    return port


def _parse_fork_server_line(line: str) -> Optional[Dict[str, Any]]:
    """Parse one `ps -eo pid=,uid=,args=` line into an adb fork-server record."""
    match = _ADB_FORK_SERVER_LINE_RE.match(line)
    if not match:
        return None
    pid_str, uid_str, args = match.groups()
    if not _ADB_FORK_SERVER_ARGS_RE.search(args):
        return None
    argv0 = args.split(maxsplit=1)[0] if args.split(maxsplit=1) else ""
    if not os.path.basename(argv0).startswith("adb"):
        return None
    port_match = _ADB_PORT_RE.search(args)
    port = int(port_match.group(1) or port_match.group(2)) if port_match else None
    return {
        "pid": int(pid_str),
        "uid": int(uid_str),
        "port": port,
        "cmdline": args,
    }


def list_adb_fork_servers() -> List[Dict[str, Any]]:
    """Enumerate running adb fork-server daemons (all users, detection only)."""
    try:
        result = subprocess.run(
            ["ps", "-eo", "pid=,uid=,args="],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except Exception as exc:
        logger.warning(f"adb_fork_server_scan_failed: {exc}")
        return []

    servers = []
    for line in result.stdout.splitlines():
        server = _parse_fork_server_line(line)
        if server is not None:
            servers.append(server)
    if servers:
        logger.debug(
            "adb_fork_servers_found ports=%s",
            [s.get("port") for s in servers],
        )
    return servers


def _kill_adb_server(server: Dict[str, Any], adb_path: str) -> bool:
    """Gracefully kill one adb fork-server; falls back to SIGTERM on the pid."""
    port = server.get("port")
    if port is not None:
        env = dict(os.environ)
        env[_ADB_SERVER_PORT_ENV] = str(port)
        try:
            result = subprocess.run(
                [adb_path, "kill-server"],
                capture_output=True,
                text=True,
                timeout=10,
                env=env,
            )
            if result.returncode == 0:
                logger.info(
                    "adb_server_killed pid=%s port=%s",
                    server.get("pid"), port,
                )
                return True
            logger.warning(
                "adb_kill_server_failed pid=%s port=%s rc=%s stderr=%s",
                server.get("pid"), port, result.returncode, result.stderr.strip(),
            )
        except Exception as exc:
            logger.warning(
                "adb_kill_server_exception pid=%s port=%s error=%s",
                server.get("pid"), port, exc,
            )

    try:
        os.kill(int(server["pid"]), signal.SIGTERM)
        logger.warning(
            "adb_server_sigterm_fallback pid=%s port=%s",
            server.get("pid"), server.get("port"),
        )
        return True
    except ProcessLookupError:
        logger.info("adb_server_already_gone pid=%s", server.get("pid"))
        return True
    except OSError as exc:
        logger.warning(
            "adb_server_sigterm_failed pid=%s error=%s",
            server.get("pid"), exc,
        )
        return False


def _start_adb_server(adb_path: str, port: int) -> bool:
    """Start (or attach to) the ADB server on the desired port."""
    env = dict(os.environ)
    env[_ADB_SERVER_PORT_ENV] = str(port)
    try:
        result = subprocess.run(
            [adb_path, "start-server"],
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )
        if result.returncode == 0:
            logger.info("adb_server_started port=%s", port)
            return True
        logger.warning(
            "adb_start_server_failed port=%s rc=%s stderr=%s",
            port, result.returncode, result.stderr.strip(),
        )
        return False
    except Exception as exc:
        logger.warning("adb_start_server_exception port=%s error=%s", port, exc)
        return False


def adb_reconnect_offline(adb_path: str = "adb", timeout: int = 30) -> bool:
    """``adb reconnect offline``：重建 offline 态连接（#2754 自愈半边）。

    针对性轻动作：只作用于 offline 设备、不重启 adb server、不打扰其它设备
    的在途会话——与 [#160 的 server 级收敛](ensure_single_adb_server)（要求
    无活动 Job）不同。典型适应证是 adbd 会话陈旧（host .81 实测 15/16 offline、
    ``lsusb`` 枚举层完好、一条 reconnect 全部恢复）。

    失败只记日志返回 False：自愈动作自身不得产生新的告警噪声。
    """
    try:
        result = subprocess.run(
            [adb_path, "reconnect", "offline"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except Exception as e:
        logger.warning("adb_reconnect_offline_failed error=%s", e)
        return False
    if result.returncode != 0:
        logger.warning(
            "adb_reconnect_offline_rc rc=%s err=%s",
            result.returncode, (result.stderr or "")[:160],
        )
        return False
    logger.info("adb_reconnect_offline_ok")
    return True


def ensure_single_adb_server(
    adb_path: str = "adb",
    port: Optional[int] = None,
) -> Dict[str, Any]:
    """Converge the host to a single ADB server on the Agent's configured port.

    Linux 上每台 USB 设备只能注册到一个 ADB server；多个 fork-server 并存会把
    设备拆分（如 5037=10 + 5039=6）。此函数先清理非目标端口的 daemon，再确保
    目标端口 server 存活并重新枚举全部 USB 设备。

    STP_STATIC_DEVICE_SERIALS 模式（开发/冒烟）下直接 no-op，不碰真实 adb。
    """
    desired_port = port or get_adb_server_port()
    result = {
        "port": desired_port,
        "servers": list_adb_fork_servers(),
        "killed": [],
        "started": False,
        "skipped": False,
    }
    if _static_device_serials():
        result["skipped"] = True
        logger.info(
            "adb_server_reconcile_skipped static_devices_mode port=%s",
            desired_port,
        )
        return result

    current_uid = os.geteuid()
    has_target_server = any(
        server.get("port") == desired_port for server in result["servers"]
    )
    for server in result["servers"]:
        if server.get("port") == desired_port:
            continue
        if server.get("uid") != current_uid:
            logger.warning(
                "adb_server_other_user pid=%s port=%s uid=%s cannot_reconcile",
                server.get("pid"), server.get("port"), server.get("uid"),
            )
            continue
        if _kill_adb_server(server, adb_path):
            result["killed"].append(server)

    if result["killed"] or not has_target_server:
        result["started"] = _start_adb_server(adb_path, desired_port)
    else:
        result["started"] = True
        logger.info("adb_server_already_single port=%s", desired_port)
    return result


def discover_devices(adb_path: str = "adb") -> List[Dict[str, Any]]:
    """
    发现所有 ADB 设备

    Returns:
        设备列表，每个设备包含 serial, adb_state, model
    """
    static_serials = _static_device_serials()
    if static_serials:
        logger.info(
            "discovered_static_devices: %d devices (env=%s)",
            len(static_serials),
            _STATIC_DEVICE_SERIALS_ENV,
        )
        return [
            {"serial": serial, "adb_state": "device", "model": "static"}
            for serial in static_serials
        ]

    try:
        result = subprocess.run(
            [adb_path, "devices", "-l"],
            capture_output=True,
            text=True,
            timeout=10
        )
        lines = result.stdout.splitlines()
    except Exception as e:
        logger.error(f"adb_devices_failed: {e}")
        return []

    devices = []
    for line in lines[1:]:  # 跳过第一行标题
        if not line.strip():
            continue

        parts = line.split()
        if len(parts) < 2:
            continue

        serial = parts[0]
        adb_state = parts[1] if len(parts) > 1 else "unknown"

        # 解析 model；统一大写（#704）：#644 的读端归一匹配 + 成员行写设备
        # 事实原值以「同型号原值唯一」为前提，采集源头不归一时，同型号两种
        # 大小写并存会让 model_facts 取首个原值、第二台全等 join 全线 miss
        # （派发/suite_binding/列表过滤共用 Device.model == match_value）。
        model = None
        product = None
        for part in parts:
            if part.startswith("model:"):
                model = part.split(":", 1)[1].upper()
            elif part.startswith("product:"):
                product = part.split(":", 1)[1] or None

        devices.append({
            "serial": serial,
            "adb_state": adb_state,
            "model": model,
            "product": product,
        })

    logger.info(f"discovered_devices: {len(devices)} devices")
    return devices


# ── lsusb：独立于 ADB 的物理连接计数（与 adb devices 对比用） ──────────────────
#
# 动机：`adb devices` 只反映 ADB 服务**看得到**的设备，授权失败、驱动缺失、
# 多 ADB fork-server 抢占（#160）都会让设备在 USB 上却不在 adb 列表里。
# `lsusb` 直接读 USB 总线，因此可作为「物理连接数」的对照真值。
# 该值**仅供观测对比**，不参与 capacity 槽位/健康门禁计算。

_LSUSB_TIMEOUT_SECONDS = 5
# `Bus 001 Device 013: ID 0e8d:2046 MediaTek Inc. MLD-LX2`
_LSUSB_LINE_RE = re.compile(
    r"^Bus\s+\d+\s+Device\s+\d+:\s+ID\s+([0-9a-fA-F]{4}):([0-9a-fA-F]{4})\s*(.*)$"
)
# Linux Foundation root hub（1d6b:0001/0002/0003）——每台机器固定存在，非外接设备
_ROOT_HUB_VID = "1d6b"
# 明确的外设类别关键词：命中即排除，避免把键鼠/U盘算成待测手机。
# 口径 = 「疑似 Android/手机」，宁可漏算也不虚高（虚高会让 USB vs adb 的差值失去意义）。
_NON_TARGET_USB_KEYWORDS = (
    "root hub",
    "hub",
    "keyboard",
    "mouse",
    "receiver",
    "webcam",
    "camera",
    "audio",
    "headset",
    "bluetooth",
    "ethernet",
    "card reader",
    "fingerprint",
    "touchpad",
    "trackpad",
    "printer",
    "scanner",
    "storage",
    "flash disk",
    "mass storage",
)


def parse_lsusb_output(text: str) -> int:
    """统计 `lsusb` 输出中疑似 Android/手机设备的条数（纯函数）。

    排除 root hub、HID 外设、存储、网卡等；仅保留未被关键词排除的条目。
    Returns: 计数（无匹配时为 0）。
    """
    count = 0
    for line in text.splitlines():
        match = _LSUSB_LINE_RE.match(line.strip())
        if not match:
            continue
        vid, _pid, description = match.group(1).lower(), match.group(2), match.group(3)
        if vid == _ROOT_HUB_VID:
            continue
        lowered = description.lower()
        if any(keyword in lowered for keyword in _NON_TARGET_USB_KEYWORDS):
            continue
        count += 1
    return count


def count_usb_devices() -> Optional[int]:
    """执行 `lsusb` 并返回疑似 Android 设备数。

    Returns:
        int  — 成功采集（0 表示确实没枚举到目标设备）；
        None — 无法判定（lsusb 缺失/超时/非零退出），调用方应显示「未知」而非 0。
    """
    count, _root_hubs = count_usb_devices_and_root_hubs()
    return count


def parse_lsusb_root_hubs(text: str) -> int:
    """统计 `lsusb` 输出里的 root hub 条数（`1d6b:` 系，纯函数，#2902）。

    root hub 每台机器固定存在（USB2/3 各一条）——它是「空树」判据的基线：
    `疑似 Android 设备数 ≤ root hub 数` 且 `discovered_devices == 0`
    ⇒ USB 树上只有控制器、没有任何外设（#2902 的 `usb_tree_empty`）。
    """
    count = 0
    for line in text.splitlines():
        match = _LSUSB_LINE_RE.match(line.strip())
        if match and match.group(1).lower() == _ROOT_HUB_VID:
            count += 1
    return count


def parse_lsusb_summary(text: str) -> Tuple[int, int, int]:
    """一次解析 ``lsusb`` 输出返回 ``(target_devices, root_hubs, other_usb_nodes)``（纯函数）。

    - ``target_devices``：疑似 Android/手机设备数（与 ``parse_lsusb_output`` 同口径）；
    - ``root_hubs``：Linux Foundation root hub（``1d6b:``）条数；
    - ``other_usb_nodes``：被 ``_NON_TARGET_USB_KEYWORDS`` 排除的非 root-hub 节点数
      （外接 Hub / 存储 / 键鼠 / 网卡等，供 ``xhci_auto_rebind.is_usb_tree_verifiably_empty``
      防误拔非目标外设）。
    """
    target_devices = 0
    root_hubs = 0
    other_nodes = 0
    for line in text.splitlines():
        match = _LSUSB_LINE_RE.match(line.strip())
        if not match:
            continue
        vid, _pid, description = match.group(1).lower(), match.group(2), match.group(3)
        if vid == _ROOT_HUB_VID:
            root_hubs += 1
            continue
        lowered = description.lower()
        if any(keyword in lowered for keyword in _NON_TARGET_USB_KEYWORDS):
            other_nodes += 1
            continue
        target_devices += 1
    return target_devices, root_hubs, other_nodes


def count_usb_lsusb_summary() -> Tuple[Optional[int], Optional[int], Optional[int]]:
    """一次 ``lsusb`` 同时取 ``(usb_device_count, usb_root_hub_count, other_usb_nodes)``。

    失败返回 ``(None, None, None)``（未知 ≠ 0）。
    """
    try:
        result = subprocess.run(
            ["lsusb"],
            capture_output=True,
            text=True,
            timeout=_LSUSB_TIMEOUT_SECONDS,
        )
    except FileNotFoundError:
        logger.debug("lsusb_not_found: skipping usb device count")
        return None, None, None
    except subprocess.TimeoutExpired:
        logger.warning("lsusb_timeout: %ss", _LSUSB_TIMEOUT_SECONDS)
        return None, None, None
    except Exception as e:
        logger.debug("lsusb_failed: %s", e)
        return None, None, None

    if result.returncode != 0:
        logger.debug("lsusb_nonzero_exit: rc=%s stderr=%s", result.returncode, result.stderr)
        return None, None, None

    return parse_lsusb_summary(result.stdout or "")


def count_usb_devices_and_root_hubs() -> Tuple[Optional[int], Optional[int]]:
    """一次 `lsusb` 同时取「疑似 Android 设备数」与「root hub 数」（#2902）。

    两次分别调用会各自 fork 一次 lsusb（心跳每拍一次），故合并为单次采集；
    `count_usb_devices()` 保留为薄包装（历史调用方与测试不受影响）。

    Returns: (设备数, root hub 数)；两者同为 None 表示无法判定。
    """
    devices, root_hubs, _other = count_usb_lsusb_summary()
    return devices, root_hubs


# ── ADB 接口层计数（L2/L4 分辨，#2902）───────────────────────────────────────
#
# 只读 sysfs（agent 用户可读，无需 root）：暴露 ADB 接口（bInterfaceClass=ff、
# bInterfaceSubClass=42）的 USB **设备**集合。判别规则（triage §2）：
#   - 接口设备集合 ⊋ `adb devices` 集合 → L2（主机 adb server 漏项）；
#   - 接口设备集合为空 且 `USB n > 0`        → L4（设备没有 ADB 接口，如 MIDI 模式 0e8d:2046）；
#   - 两侧集合相等 → 无 L2，继续看 state（L3，由 `adb devices` 的 state 桶给出）。
# 该值**仅供观测对照**，不参与 capacity 槽位/健康门禁计算（与 usb_device_count 同口径）。

_SYSFS_USB_DEVICES = "/sys/bus/usb/devices"
_ADB_IFACE_CLASS = "ff"
_ADB_IFACE_SUBCLASS = "42"


def count_adb_interface_devices(
    sysfs_root: str = _SYSFS_USB_DEVICES,
) -> Optional[int]:
    """数出暴露 ADB 接口（ff:42）的 USB 设备数（纯文件读取，#2902）。

    接口目录形如 `1-2:1.0`——取 `:` 前的设备名去重（一台设备可能暴露多个接口）。
    目录缺失/不可读 → None（**未知，而非 0**）：把「读不到 sysfs」当成「没有 ADB
    接口」会制造假 L4。
    """
    try:
        entries = os.listdir(sysfs_root)
    except OSError as exc:
        logger.debug("sysfs_usb_unreadable root=%s err=%s", sysfs_root, exc)
        return None

    devices: set[str] = set()
    for name in entries:
        if ":" not in name:
            continue
        iface_dir = os.path.join(sysfs_root, name)
        try:
            with open(os.path.join(iface_dir, "bInterfaceClass"), encoding="utf-8") as fh:
                cls = fh.read().strip().lower()
            if cls != _ADB_IFACE_CLASS:
                continue
            with open(os.path.join(iface_dir, "bInterfaceSubClass"), encoding="utf-8") as fh:
                sub = fh.read().strip().lower()
        except OSError:
            continue
        if sub == _ADB_IFACE_SUBCLASS:
            devices.add(name.split(":", 1)[0])
    return len(devices)


_USB_HUB_DEVICE_CLASS = "09"


def inspect_usb_hub_topology(
    sysfs_root: str = _SYSFS_USB_DEVICES,
) -> Optional[Dict[str, int]]:
    """只读扫描 sysfs 识别外接级联 Hub 数量与半枚举（无驱动绑定）Hub（零提权）。

    背景：近期多台主机出现 SuperSpeed Hub 半枚举（``lsusb -t`` 显示 ``Driver=[none]/0p``，
    对应 ``<Bus.Port>:1.0/driver`` 链接缺失），拖慢 ``uhubctl`` 与 VBUS 切电刷机。
    判据与 ``host-device-visibility-triage.md`` §5.1 / §5.4 一致：

    - ``cascade_hubs``：``bDeviceClass == "09"`` 的非 root-hub 设备数（节点名含 ``-``、
      不含 ``:``、不以 ``usb`` 开头）；
    - ``unbound_hubs``：上述级联 Hub 中没有任何接口目录（``<dev>:*``）存在 ``driver`` 项的数量；
    - ``unbound_idle_bus_hubs``：落在「当前承载 0 台非 Hub 外设」总线上的未绑定 Hub 数
      （用于把无在用设备的 SS 失效分支与在用侧 Hub 异常区分开）。

    目录不可读时返回 None（未知 ≠ 0）。
    """
    try:
        entries = os.listdir(sysfs_root)
    except OSError as exc:
        logger.debug("sysfs_usb_topology_unreadable root=%s err=%s", sysfs_root, exc)
        return None

    interfaces_by_dev: Dict[str, List[str]] = {}
    device_nodes: List[str] = []
    for name in entries:
        if ":" in name:
            dev_name = name.split(":", 1)[0]
            interfaces_by_dev.setdefault(dev_name, []).append(name)
        elif "-" in name and not name.startswith("usb"):
            device_nodes.append(name)

    cascade_hubs: List[str] = []
    active_peripheral_buses: set[str] = set()
    for dev_name in device_nodes:
        cls_path = os.path.join(sysfs_root, dev_name, "bDeviceClass")
        try:
            with open(cls_path, encoding="utf-8") as fh:
                dev_cls = fh.read().strip().lower()
        except OSError:
            continue
        if dev_cls == _USB_HUB_DEVICE_CLASS:
            cascade_hubs.append(dev_name)
        else:
            active_peripheral_buses.add(dev_name.split("-", 1)[0])

    unbound_hubs = 0
    unbound_idle_bus_hubs = 0
    for hub_dev in cascade_hubs:
        ifaces = interfaces_by_dev.get(hub_dev, [])
        has_bound_driver = any(
            os.path.exists(os.path.join(sysfs_root, iface, "driver"))
            for iface in ifaces
        )
        if not has_bound_driver:
            unbound_hubs += 1
            bus_num = hub_dev.split("-", 1)[0]
            if bus_num not in active_peripheral_buses:
                unbound_idle_bus_hubs += 1

    return {
        "cascade_hubs": len(cascade_hubs),
        "unbound_hubs": unbound_hubs,
        "unbound_idle_bus_hubs": unbound_idle_bus_hubs,
    }


_SYSFS_PCI_DEVICES = "/sys/bus/pci/devices"
_PCI_CLASS_XHCI = "0x0c0330"


def _read_sysfs_text(path: str) -> Optional[str]:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return None


def _iter_non_recursive_port_dirs(sysfs_usb_root: str) -> Tuple[List[str], List[str]]:
    """非递归收集 root hub 端口与外接级联 Hub 端口目录（绝不使用 followlinks 递归，防 peer 环路）。"""
    root_ports: List[str] = []
    hub_ports: List[str] = []
    seen_hub_ports: set[str] = set()

    try:
        top_entries = os.listdir(sysfs_usb_root)
    except OSError:
        return root_ports, hub_ports

    for entry in top_entries:
        entry_path = os.path.join(sysfs_usb_root, entry)
        if not os.path.isdir(entry_path):
            continue
        # 1) Root hub 目录 usb1 / usb2 → usb1/1-0:1.0/usb1-port*
        if entry.startswith("usb") and entry[3:].isdigit():
            bus_num = entry[3:]
            rh_iface = os.path.join(entry_path, f"{bus_num}-0:1.0")
            try:
                sub_names = os.listdir(rh_iface)
            except OSError:
                sub_names = []
            for sub in sub_names:
                if "-port" in sub and sub.startswith("usb"):
                    p = os.path.join(rh_iface, sub)
                    if os.path.isdir(p):
                        root_ports.append(p)
            continue

        # 2) 外接级联 Hub 接口目录（形如 1-5:1.0 / 1-5.1:1.0）→ <iface>/<hub>-port*
        if ":" in entry and not entry.split(":", 1)[0].endswith("-0"):
            try:
                sub_names = os.listdir(entry_path)
            except OSError:
                sub_names = []
            for sub in sub_names:
                if "-port" in sub and not sub.startswith("usb"):
                    p = os.path.join(entry_path, sub)
                    if p not in seen_hub_ports and os.path.isdir(p):
                        seen_hub_ports.add(p)
                        hub_ports.append(p)

    return root_ports, hub_ports


def inspect_usb_controller_health(
    sysfs_usb_root: str = _SYSFS_USB_DEVICES,
    sysfs_pci_root: str = _SYSFS_PCI_DEVICES,
) -> Optional[Dict[str, int]]:
    """零权限 sysfs USB 主控与端口硬件异常体检（不依赖内核日志权限，重启不洗白）。

    用于把「设备真实连接但主控/端口硬件失效」与「正常未连接设备的空置主机」硬区分开：
    - ``unbound_xhci_controllers``：PCI 类别 ``0x0c0330``（xHCI）缺少 ``driver`` 链接数
      （覆盖 ``probe with driver xhci_hcd failed -110`` 场景；不单看 ``enable==0``，
      避免对手动 rebind 后 ``enable==0`` 但 ``driver=xhci_hcd`` 在位的正常主机误报）；
    - ``disabled_root_ports``：root hub 端口 ``disable == "1"`` 计数（覆盖 ``HC died``
      后整树被禁用且 Agent 重启洗掉 1h journal latch 的场景）；
    - ``disabled_hub_ports``：外接级联 Hub 端口 ``disable == "1"`` 计数（覆盖 VBUS 切电
      遗留 ``0000 off`` 或 EMI 禁用）；
    - ``over_current_ports``：root / 级联 Hub 端口 ``over_current_count > 0`` 计数；
    - ``stuck_default_ports``：级联 Hub 端口停在 ``state == "default"`` 且无 ``device``
      链接数（覆盖无法完成枚举的单口卡死/坏线态）。

    ``sysfs_usb_root`` 不可读时返回 ``None``（未知 ≠ 0）。
    """
    if not os.path.isdir(sysfs_usb_root):
        return None

    unbound_xhci = 0
    try:
        pci_entries = os.listdir(sysfs_pci_root)
    except OSError:
        pci_entries = []
    for bdf in pci_entries:
        pci_dir = os.path.join(sysfs_pci_root, bdf)
        cls = _read_sysfs_text(os.path.join(pci_dir, "class"))
        if cls is None or cls.lower() != _PCI_CLASS_XHCI:
            continue
        if not os.path.exists(os.path.join(pci_dir, "driver")):
            unbound_xhci += 1

    root_ports, hub_ports = _iter_non_recursive_port_dirs(sysfs_usb_root)

    disabled_root_ports = 0
    over_current_ports = 0
    for port_dir in root_ports:
        if _read_sysfs_text(os.path.join(port_dir, "disable")) == "1":
            disabled_root_ports += 1
        oc_raw = _read_sysfs_text(os.path.join(port_dir, "over_current_count"))
        if oc_raw is not None and oc_raw.isdigit() and int(oc_raw) > 0:
            over_current_ports += 1

    disabled_hub_ports = 0
    stuck_default_ports = 0
    for port_dir in hub_ports:
        if _read_sysfs_text(os.path.join(port_dir, "disable")) == "1":
            disabled_hub_ports += 1
        oc_raw = _read_sysfs_text(os.path.join(port_dir, "over_current_count"))
        if oc_raw is not None and oc_raw.isdigit() and int(oc_raw) > 0:
            over_current_ports += 1
        state = _read_sysfs_text(os.path.join(port_dir, "state"))
        if state == "default" and not os.path.exists(os.path.join(port_dir, "device")):
            stuck_default_ports += 1

    return {
        "unbound_xhci_controllers": unbound_xhci,
        "disabled_root_ports": disabled_root_ports,
        "disabled_hub_ports": disabled_hub_ports,
        "over_current_ports": over_current_ports,
        "stuck_default_ports": stuck_default_ports,
    }


def bucket_adb_states(devices: List[Dict[str, Any]]) -> Dict[str, int]:
    """按 `adb devices` 的 state 给设备分桶（纯函数，#2902）。

    只统计 **adb 可见**（``adb_connected is True``）的行——不在 adb 列表里的设备
    正是 L2/L4 判据要暴露的差集对象，混进 state 桶会让「在线 vs USB 差值」失去
    分辨力。桶：``device`` / ``offline`` / ``unauthorized`` / ``other``（含
    ``unknown`` 等非预期取值），空字符串按 ``other`` 计。
    """
    buckets = {"device": 0, "offline": 0, "unauthorized": 0, "other": 0}
    for dev in devices:
        if dev.get("adb_connected") is not True:
            continue
        state = str(dev.get("adb_state") or "").strip().lower()
        if state in ("device", "offline", "unauthorized"):
            buckets[state] += 1
        else:
            buckets["other"] += 1
    return buckets


def collect_device_info(
    adb_path: str,
    serial: str,
    raw_adb_state: str = "device",
    include_metrics: bool = True,
    timing_sink: Optional[Callable[[str, float], None]] = None,
) -> Dict[str, Any]:
    """
    采集单台设备的基础信息

    Args:
        adb_path: adb 命令路径
        serial: 设备序列号
        raw_adb_state: `adb devices -l` 原始上报状态（discover_devices 产出）。
            非 "device"（如 "unauthorized"/"no permissions"/"authorizing"）说明
            设备已被 ADB 发现但不可用，直接判定为 error，不再探测 shell（探测必然失败）。
        include_metrics: 慢指标（电量/温度 dumpsys、版本 getprop、网络延迟 ping）
            采集开关。False 时只做 echo 连接性快探——心跳对慢指标按 serial due
            门控降频（STP_DEVICE_INFO_SAMPLE_INTERVAL_SECONDS），非 due 拍用它；
            ping 单台最坏 15s×2，是 tick 拖慢在线状态上报的头号来源。
            被跳过的键保持 None，由 HeartbeatThread 用最近一次采样缓存回填。

    Returns:
        设备信息字典
    """
    fast_started = time.monotonic()

    def record_fast() -> None:
        if timing_sink is not None:
            timing_sink("fast", time.monotonic() - fast_started)

    if serial in set(_static_device_serials()):
        record_fast()
        return {
            "serial": serial,
            "adb_state": "device",
            "adb_connected": True,
            "model": "static",
            "battery_level": None,
            "temperature": None,
            "usb_current_max_ma": None,
            "usb_power_type": None,
            "network_latency": None,
            "build_display_id": None,
            "platform": PLATFORM_UNKNOWN,
        }

    info = {
        "serial": serial,
        "adb_state": "unknown",
        "adb_connected": False,
        "model": None,
        "battery_level": None,
        "temperature": None,
        "usb_current_max_ma": None,
        "usb_power_type": None,
        "network_latency": None,
        "build_display_id": None,
        "platform": PLATFORM_UNKNOWN,
    }

    if raw_adb_state and raw_adb_state != "device":
        info["adb_state"] = raw_adb_state
        info["adb_connected"] = False
        logger.warning(f"adb_device_unusable: {serial}, raw_adb_state={raw_adb_state}, adb_connected=False")
        record_fast()
        return info

    # 检查 ADB 连接状态
    try:
        result = subprocess.run(
            [adb_path, "-s", serial, "shell", "echo", "test"],
            capture_output=True,
            text=True,
            timeout=5
        )
        if result.returncode == 0:
            info["adb_state"] = "device"
            info["adb_connected"] = True
            logger.info(f"adb_check_success: {serial}, adb_connected=True")
        else:
            info["adb_state"] = "offline"
            info["adb_connected"] = False
            logger.warning(f"adb_check_failed: {serial}, returncode={result.returncode}, adb_connected=False")
            record_fast()
            return info
    except Exception as e:
        logger.warning(f"adb_check_exception: {serial}, error={e}, adb_connected=False")
        info["adb_state"] = "offline"
        info["adb_connected"] = False
        record_fast()
        return info

    # 采集 SoC 平台 (#73) — 结果按 serial 缓存,只有首次探测真正走 adb
    info["platform"] = detect_device_platform(adb_path, serial)
    record_fast()

    if not include_metrics:
        # 非 due 拍：echo 连接性 + 平台缓存即全本拍职责，慢指标由调用方回填
        return info

    slow_started = time.monotonic()
    # 采集电池与 USB 供电能力信息（#4468：单次 shell 合并读取 sysfs，零额外 ADB 往返）
    try:
        result = subprocess.run(
            [
                adb_path,
                "-s",
                serial,
                "shell",
                (
                    "dumpsys battery; "
                    "printf '__STP_USB_CURRENT_MAX__='; "
                    "cat /sys/class/power_supply/usb/current_max 2>/dev/null || true; "
                    "printf '\\n__STP_USB_TYPE__='; "
                    "cat /sys/class/power_supply/usb/type 2>/dev/null || true; "
                    "printf '\\n'"
                ),
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        battery_text = result.stdout
        info["battery_level"] = _parse_battery_level(battery_text)
        info["temperature"] = _parse_battery_temp(battery_text)
        info["usb_current_max_ma"] = _parse_usb_current_max_ma(battery_text)
        info["usb_power_type"] = _parse_usb_power_type(battery_text)
    except Exception as e:
        logger.warning(f"battery_parse_failed: {serial}, error={e}")

    # 采集版本信息
    try:
        result = subprocess.run(
            [adb_path, "-s", serial, "shell", "getprop", "ro.build.display.id"],
            capture_output=True,
            text=True,
            timeout=5
        )
        if result.returncode == 0 and result.stdout.strip():
            info["build_display_id"] = result.stdout.strip()
    except Exception as e:
        logger.warning(f"build_display_id_failed: {serial}, error={e}")

    # 采集网络延迟 (主目标 223.5.5.5, 备用 8.8.8.8)
    latency = _ping_with_fallback(adb_path, serial, "223.5.5.5", fallback="8.8.8.8")
    if latency is not None:
        info["network_latency"] = latency

    if timing_sink is not None:
        timing_sink("slow", time.monotonic() - slow_started)

    return info


def _parse_battery_level(text: str) -> int:
    """从 dumpsys battery 输出中解析电量"""
    for line in text.splitlines():
        if "level:" in line:
            try:
                return int(line.split(":")[1].strip())
            except (ValueError, IndexError):
                pass
    return 0


def _parse_battery_temp(text: str) -> int:
    """从 dumpsys battery 输出中解析温度"""
    for line in text.splitlines():
        if "temperature:" in line:
            try:
                # 温度通常是 0.1摄氏度为单位
                temp = int(line.split(":")[1].strip()) / 10
                return int(temp)
            except (ValueError, IndexError):
                pass
    return 0


def _parse_usb_current_max_ma(text: str) -> Optional[int]:
    """从合并输出中解析 ``/sys/class/power_supply/usb/current_max`` 并统一折算为 mA。

    Linux power_supply ABI 单位为 µA（如 ``500000`` → ``500`` mA，``1500000`` → ``1500`` mA）；
    若少数驱动直接输出 mA（``1 <= raw <= 20000``），则保留原值。缺失、非正数或越界返回 ``None``。
    """
    marker = "__STP_USB_CURRENT_MAX__="
    for line in text.splitlines():
        if not line.startswith(marker):
            continue
        raw = line[len(marker):].strip()
        if not raw:
            return None
        try:
            value = int(raw)
        except ValueError:
            return None
        if value <= 0:
            return None
        ma = value // 1000 if value > 20000 else value
        if ma <= 0 or ma > 20000:
            return None
        return ma
    return None


def _parse_usb_power_type(text: str) -> Optional[str]:
    """从合并输出中解析 ``/sys/class/power_supply/usb/type``（如 ``USB``、``USB_CDP``）。"""
    marker = "__STP_USB_TYPE__="
    for line in text.splitlines():
        if not line.startswith(marker):
            continue
        raw = line[len(marker):].strip()
        if not raw:
            return None
        return raw[:32]
    return None


def _parse_ping_time(text: str) -> Optional[float]:
    """
    从 ping 输出中解析平均延迟时间

    优先解析 rtt 汇总行获取平均值，如果没有则使用单个 time= 值

    Args:
        text: ping 命令输出文本

    Returns:
        平均延迟时间（毫秒），解析失败返回 None
    """
    try:
        lines = text.splitlines()

        # 第一遍：查找 rtt min/avg/max/mdev 行 (Linux 格式，包含平均值)
        for line in lines:
            if "rtt min/avg/max/mdev" in line or "round-trip" in line:
                # 格式: rtt min/avg/max/mdev = 1.234/5.678/9.012/1.234 ms
                # 或: round-trip min/avg/max = 1.234/5.678/9.012 ms
                parts = line.split("=")[1].strip().split("/")
                if len(parts) >= 2:
                    # parts[1] 是 avg 值，可能包含 "ms" 后缀
                    avg_str = parts[1].strip().replace("ms", "").strip()
                    return float(avg_str)

        # 第二遍：查找 time=XXms 格式 (每行输出，返回最后一个值)
        last_time = None
        for line in lines:
            if "time=" in line and "bytes from" in line:
                # 提取 time=XXms 或 time=XX.Xms
                for part in line.split():
                    if part.startswith("time="):
                        time_str = part.split("=")[1].replace("ms", "").strip()
                        try:
                            last_time = float(time_str)
                        except (ValueError, TypeError):
                            pass

        if last_time is not None:
            return last_time

    except Exception as e:
        logger.debug(f"parse_ping_exception: {e}")

    return None


def _ping_with_fallback(adb_path: str, serial: str, target: str, fallback: Optional[str] = None) -> Optional[float]:
    """
    使用 ping 检测网络延迟，支持备用目标切换

    Args:
        adb_path: adb 命令路径
        serial: 设备序列号
        target: 主 ping 目标
        fallback: 备用 ping 目标（可选）

    Returns:
        平均延迟时间（毫秒），失败返回 None
    """
    def _ping(host: str) -> Tuple[Optional[float], bool]:
        """执行 ping 并返回 (延迟, 是否成功)"""
        try:
            result = subprocess.run(
                [adb_path, "-s", serial, "shell", "ping", "-c", "3", host],
                capture_output=True,
                text=True,
                timeout=15
            )
            # 记录原始输出用于调试
            logger.info(f"ping_raw_output: {serial}, target={host}, returncode={result.returncode}")
            logger.info(f"ping_stdout: {serial}, stdout={result.stdout[:500] if result.stdout else 'empty'}")
            if result.stderr:
                logger.warning(f"ping_stderr: {serial}, stderr={result.stderr[:200]}")

            # 检查是否成功
            if result.returncode != 0:
                logger.warning(f"ping_returncode_failed: {serial}, target={host}, returncode={result.returncode}")
                return None, False
            # 检查是否 100% 丢包
            if "100% packet loss" in result.stdout or "100.0% packet loss" in result.stdout:
                logger.warning(f"ping_packet_loss: {serial}, target={host}, 100% packet loss")
                return None, False
            # 解析延迟
            latency = _parse_ping_time(result.stdout)
            if latency is not None:
                logger.info(f"ping_parse_success: {serial}, target={host}, latency={latency}ms")
            else:
                logger.warning(f"ping_parse_failed: {serial}, target={host}, could not parse latency from output")
            return latency, latency is not None
        except Exception as e:
            logger.error(f"ping_exception: {serial}, target={host}, error={e}")
            return None, False

    # 尝试主目标
    latency, success = _ping(target)
    if success:
        return latency

    # 尝试备用目标
    if fallback:
        latency, success = _ping(fallback)
        if success:
            return latency

    return None


def main(argv: Optional[List[str]] = None) -> int:
    """CLI for inspecting/reconciling ADB fork-server daemons (agentctl 复用)."""
    import argparse
    import json

    def _emit(text: str) -> None:
        sys.stdout.write(text + "\n")

    parser = argparse.ArgumentParser(
        prog="python -m agent.device_discovery",
        description="Inspect/reconcile ADB fork-server daemons on this host.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    inspect_parser = subparsers.add_parser(
        "inspect", help="list running adb fork-server daemons"
    )
    inspect_parser.add_argument("--json", action="store_true", help="output JSON")

    repair_parser = subparsers.add_parser(
        "repair", help="kill foreign adb fork-servers and ensure configured server"
    )
    repair_parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="desired adb server port (default: ANDROID_ADB_SERVER_PORT or 5037)",
    )
    repair_parser.add_argument("--json", action="store_true", help="output JSON")

    args = parser.parse_args(argv)

    if args.command == "inspect":
        servers = list_adb_fork_servers()
        if args.json:
            _emit(json.dumps(servers, indent=2))
        elif not servers:
            _emit("no adb fork-server daemons")
        else:
            for server in servers:
                _emit(
                    "pid={pid} uid={uid} port={port} {cmdline}".format(
                        pid=server["pid"],
                        uid=server["uid"],
                        port=server.get("port") or "-",
                        cmdline=server["cmdline"],
                    )
                )
        return 0

    if args.command == "repair":
        result = ensure_single_adb_server(port=args.port)
        if args.json:
            _emit(json.dumps(result, indent=2, default=str))
        else:
            _emit(f"desired port: {result['port']}")
            _emit(f"adb fork-servers: {len(result['servers'])}")
            if result.get("skipped"):
                _emit("skipped: STP_STATIC_DEVICE_SERIALS mode")
            for server in result.get("killed", []):
                _emit(
                    "killed: pid={pid} port={port}".format(
                        pid=server["pid"], port=server.get("port")
                    )
                )
            if result.get("started"):
                _emit("target adb server ready")
            else:
                _emit("target adb server NOT ready")
                return 1
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
