"""USB 供电槽位隔离标记（VBUS 刷机失败 / SIGTERM 断电隔离）。

契约包（ADR-0054）：Agent 心跳、刷机脚本与控制面共用同一份标记格式与读写路径。
标记位于 Agent 安装目录下的 ``usb-power-isolated/<serial>.json``，按 serial 分文件，
避免并发写入互相覆盖；文件采用临时文件 + ``os.replace`` 原子落盘。

标记只表达「该槽位已被脚本断电隔离，设备可能处于半刷态」。后续 VBUS 刷机可以自然
覆盖（脚本会重新 off → on，并在成功后清除标记）；非 VBUS 计划由控制面预检阻断，
操作者确认设备状态后按运行手册显式恢复或重刷。
"""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional

SCHEMA_VERSION = 1
MARKER_DIRNAME = "usb-power-isolated"
DEFAULT_INSTALL_DIR = "/opt/stability-test-agent"

_SERIAL_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}\Z")
_MAX_FILE_BYTES = 8 * 1024
_MAX_MARKERS = 512


def resolve_marker_dir(
    install_dir: Optional[str] = None,
    marker_dir: Optional[str] = None,
) -> str:
    """返回隔离标记目录；显式 marker_dir 优先，其次 install_dir / 环境变量。"""
    if marker_dir:
        return str(marker_dir)
    base = (
        install_dir
        or os.environ.get("STP_AGENT_INSTALL_DIR")
        or os.environ.get("AGENT_INSTALL_DIR")
        or DEFAULT_INSTALL_DIR
    )
    base = str(base).strip() or DEFAULT_INSTALL_DIR
    return os.path.join(base, MARKER_DIRNAME)


def _validate_serial(serial: Any) -> str:
    if not isinstance(serial, str) or not _SERIAL_RE.match(serial) or serial in (".", ".."):
        raise ValueError(f"invalid serial for usb power isolation marker: {serial!r}")
    return serial


def _marker_path(serial: str, marker_dir: Optional[str] = None, install_dir: Optional[str] = None) -> str:
    root = resolve_marker_dir(install_dir=install_dir, marker_dir=marker_dir)
    return os.path.join(root, f"{_validate_serial(serial)}.json")


def build_marker(
    *,
    serial: str,
    slot: str,
    job_id: Any = "",
    reason: str = "failure",
    time: Optional[str] = None,
    power_off_ok: Optional[bool] = None,
    power_off_tail: str = "",
) -> Dict[str, Any]:
    """构造隔离标记文档（纯函数，便于脚本与测试复用）。"""
    slot = str(slot or "").strip()
    if not slot or len(slot) > 64:
        raise ValueError(f"invalid isolation slot: {slot!r}")
    reason = str(reason or "failure").strip()[:64] or "failure"
    if time is None:
        time = datetime.now(timezone.utc).isoformat(timespec="seconds")
    marker: Dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "serial": _validate_serial(serial),
        "slot": slot,
        "job_id": "" if job_id is None else str(job_id),
        "time": str(time),
        "reason": reason,
        "power_off_ok": power_off_ok,
    }
    tail = str(power_off_tail or "")[-200:]
    if tail:
        marker["power_off_tail"] = tail
    return marker


def write_marker(
    marker: Dict[str, Any],
    *,
    marker_dir: Optional[str] = None,
    install_dir: Optional[str] = None,
) -> str:
    """原子写入一条隔离标记；返回标记文件路径。"""
    serial = _validate_serial(marker.get("serial"))
    path = _marker_path(serial, marker_dir=marker_dir, install_dir=install_dir)
    root = os.path.dirname(path)
    os.makedirs(root, mode=0o755, exist_ok=True)
    body = json.dumps(marker, ensure_ascii=False, sort_keys=True) + "\n"
    tmp = os.path.join(root, f".{serial}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(body)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
    try:
        dfd = os.open(root, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass
    return path


def _valid_marker(doc: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA_VERSION:
        return None
    serial = doc.get("serial")
    slot = doc.get("slot")
    job_id = doc.get("job_id")
    time = doc.get("time")
    reason = doc.get("reason")
    if not isinstance(serial, str) or not _SERIAL_RE.match(serial) or serial in (".", ".."):
        return None
    if not isinstance(slot, str) or not slot or len(slot) > 64:
        return None
    if not isinstance(job_id, str) or len(job_id) > 64:
        return None
    if not isinstance(time, str) or not time or len(time) > 64:
        return None
    if not isinstance(reason, str) or not reason or len(reason) > 64:
        return None
    power_off_ok = doc.get("power_off_ok")
    if power_off_ok is not None and not isinstance(power_off_ok, bool):
        return None
    return doc


def read_markers(
    *,
    marker_dir: Optional[str] = None,
    install_dir: Optional[str] = None,
) -> Dict[str, Dict[str, Any]]:
    """读取全部合法隔离标记；目录不存在 / 文件损坏时跳过，不抛异常。"""
    root = resolve_marker_dir(install_dir=install_dir, marker_dir=marker_dir)
    try:
        names = sorted(
            name for name in os.listdir(root)
            if name.endswith(".json") and not name.startswith(".")
        )
    except OSError:
        return {}
    markers: Dict[str, Dict[str, Any]] = {}
    for name in names[:_MAX_MARKERS]:
        path = os.path.join(root, name)
        try:
            with open(path, "rb") as fh:
                raw = fh.read(_MAX_FILE_BYTES + 1)
        except OSError:
            continue
        if len(raw) > _MAX_FILE_BYTES:
            continue
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
        marker = _valid_marker(doc)
        if marker is not None and name == f"{marker['serial']}.json":
            markers[marker["serial"]] = marker
    return markers


def clear_marker(
    serial: str,
    *,
    marker_dir: Optional[str] = None,
    install_dir: Optional[str] = None,
) -> bool:
    """删除指定 serial 的隔离标记；文件不存在返回 False。"""
    path = _marker_path(serial, marker_dir=marker_dir, install_dir=install_dir)
    try:
        os.unlink(path)
    except FileNotFoundError:
        return False
    return True
