"""ADR-0062 D2.5 / §11 场景 16：展锐不可变单次发生采集、基线冻结、ylog 切片与健康状态测试。"""

from __future__ import annotations

import gzip
import io
import json
import shutil
import tarfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.agent.aee.collectors.unisoc import UnisocPlatformCollector
from backend.agent.aee.unisoc_reconciler import (
    MAX_YLOG_SEGMENT_BYTES,
    SETTLE_POLL_INTERVAL_SECONDS,
    UnisocUniviewReconciler,
    read_unisoc_collection_health,
)
from backend.agent.aee.unisoc_sidecar import (
    CRASH_LOGCAT_FILENAME,
    DROPBOX_DETAIL_FILENAME,
)
from backend.agent.contracts.evidence import (
    UNISOC_EVENT_META_FILENAME,
    evidence_complete,
    unisoc_event_evidence,
)
from backend.agent.device_platform import PLATFORM_UNISOC
from backend.agent.job_session import JobSession, JobSessionSummary
from backend.agent.watcher.policy import WatcherPolicy


def _tar_gz(members: Optional[Dict[str, bytes]] = None) -> bytes:
    """构造合法 gzip+tar 字节（替换历史非 gzip 伪字节夹具，#4707）。"""
    files = members or {"DUMPSYS_WINDOW": b"payload"}
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return gzip.compress(buf.getvalue())


class _RecordingEmitter:
    def __init__(self) -> None:
        self.enqueued: List[Dict[str, Any]] = []
        self._seq = 0

    def prepare(self, *, category, source, path_on_device, detected_at=None, artifact_uri=None, extra=None, **_kw):
        self._seq += 1
        return self._seq, {
            "seq_no": self._seq,
            "category": category,
            "source": source,
            "path_on_device": path_on_device,
            "artifact_uri": artifact_uri,
            "extra": dict(extra or {}),
        }

    def enqueue(self, seq_no: int, envelope: Dict[str, Any]) -> int:
        self.enqueued.append(dict(envelope))
        return int(seq_no)


class _MemStore:
    def __init__(self) -> None:
        self._data: Dict[str, str] = {}

    def get_state(self, key: str, default: str = "") -> str:
        return self._data.get(key, default)

    def set_state(self, key: str, value: str) -> None:
        self._data[key] = value


class _RecordingDleClient:
    def __init__(self) -> None:
        self.created: List[Dict[str, Any]] = []

    def create_local_event(self, **kwargs: Any) -> str:
        self.created.append(dict(kwargs))
        return str(kwargs.get("event_id") or "ev")

    @staticmethod
    def dir_size_bytes(path: Path) -> int:
        return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def _build_device_shell_and_pull(
    device_uniview: Path,
    *,
    ylog_ap_dir: Optional[Path] = None,
    dir_sigs: Dict[str, str],
    fail_list: Optional[Dict[str, bool]] = None,
    pulls_log: Optional[List[str]] = None,
    dropbox_files: Optional[Dict[str, str]] = None,
    logcat_text: Optional[str] = None,
):
    """构造模拟展锐真机的 shell_fn 与 pull_fn（覆盖 ls -l / ls -1 / cat / getprop / df / ylog）。"""

    def shell_fn(cmd: str, _timeout: int) -> Optional[str]:
        if "getprop ro.product.name" in cmd:
            return (
                "ro.product.name=MLY-LX2\n"
                "ro.build.display.id=MLY-LX2-16-261126V361\n"
                "ro.build.version.incremental=P525AAN-HONOR-16-261126V361\n"
                "ro.build.version.release=16\n"
                "ro.internal.build.version=P525AAN-HONOR-16-261126V361\n"
                "ro.boot.ddrsize=8192M\n"
                "__STP_DF__\n"
                "Filesystem 1K-blocks Used Available Use% Mounted on\n"
                "/dev/block/dm-51 109659136 7097828 102430236 7% /data/user/0\n"
            )
        if cmd.startswith("stat -c '%s %Y' /data/ylog/uniview_exception/"):
            # #4600-2 富签名探测：unievent_info 字节/秒级 mtime + 目录子项清单
            rel = cmd.split("/data/ylog/uniview_exception/", 1)[1].split(
                "/unievent_info", 1,
            )[0]
            target = device_uniview / rel
            info_path = target / "unievent_info"
            head = ""
            if info_path.is_file():
                st = info_path.stat()
                head = f"{st.st_size} {int(st.st_mtime)}"
            lines: List[str] = []
            if target.is_dir():
                for item in sorted(target.iterdir()):
                    try:
                        st = item.stat()
                    except OSError:
                        continue
                    kind = "d" if item.is_dir() else "-"
                    lines.append(
                        f"{kind}rwxr-xr-x 1 root root {st.st_size} "
                        f"{int(st.st_mtime)} {item.name}"
                    )
            return f"{head}\n__STP_DIRSIG__\n" + "\n".join(lines) + "\n"
        if cmd.startswith("ls -l /data/ylog/uniview_exception"):
            if fail_list and fail_list.get("broken"):
                return None
            lines = []
            for d in sorted(device_uniview.iterdir()):
                if d.is_dir():
                    sig = dir_sigs.get(d.name, "drwxrwxrwx 2 root root 3452 2026-12-18 10:00")
                    lines.append(f"{sig} {d.name}")
            return "\n".join(lines) + "\n__STP_RC__:0\n"
        if cmd.startswith("ls -1 /data/ylog/uniview_exception/"):
            rel = cmd.split("/data/ylog/uniview_exception/", 1)[1].split()[0]
            target = device_uniview / rel
            if not target.is_dir():
                return "__STP_RC__:2\n"
            names = sorted(p.name for p in target.iterdir())
            return "\n".join(names) + "\n__STP_RC__:0\n"
        if cmd.startswith("cat /data/ylog/uniview_exception/"):
            rel = cmd.split("/data/ylog/uniview_exception/", 1)[1].split()[0]
            target = device_uniview / rel
            return target.read_text(encoding="utf-8") if target.is_file() else ""
        if cmd.startswith("ls /data/ylog/uniview_exception/") and "unievent_info" in cmd:
            rel = cmd.split("/data/ylog/uniview_exception/", 1)[1].split()[0]
            target = device_uniview / rel
            return f"/data/ylog/uniview_exception/{rel}\n" if target.is_file() else ""
        if cmd.startswith("du -sk /data/ylog/uniview_exception/"):
            return "12\t/data/ylog/uniview_exception/x\n"
        if cmd.startswith("ls -1t /data/ylog/ap/*.ylog"):
            if ylog_ap_dir is None or not ylog_ap_dir.is_dir():
                return ""
            segs = sorted(ylog_ap_dir.glob("*.ylog"), key=lambda p: p.name, reverse=True)
            return "\n".join(f"/data/ylog/ap/{p.name}" for p in segs[:2]) + "\n"
        if cmd.startswith("stat -c %s /data/ylog/ap/"):
            if ylog_ap_dir is None:
                return ""
            seg = Path(cmd.split("/data/ylog/ap/", 1)[1].split()[0]).name
            p = ylog_ap_dir / seg
            return f"{p.stat().st_size}\n" if p.is_file() else ""
        if "/data/system/dropbox/" in cmd:
            if dropbox_files:
                return "\n".join(sorted(dropbox_files)) + "\n"
            return ""
        if "logcat -b crash" in cmd:
            return logcat_text
        return None

    def pull_fn(remote: str, local: str, _timeout: int) -> bool:
        if pulls_log is not None:
            pulls_log.append(remote)
        if remote.startswith("/data/ylog/uniview_exception/"):
            rel = remote.split("/data/ylog/uniview_exception/", 1)[1]
            src = device_uniview / rel
        elif remote.startswith("/data/ylog/ap/") and ylog_ap_dir is not None:
            src = ylog_ap_dir / Path(remote).name
        elif remote.startswith("/data/system/dropbox/") and dropbox_files:
            name = Path(remote).name
            if name not in dropbox_files:
                return False
            dst = Path(local)
            dst.mkdir(parents=True, exist_ok=True)
            (dst / name).write_text(dropbox_files[name], encoding="utf-8")
            return True
        else:
            return False
        if not src.exists():
            return False
        dst = Path(local)
        if src.is_dir():
            target = dst / src.name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src, target, dirs_exist_ok=True)
            return True
        if dst.is_dir():
            shutil.copy2(src, dst / src.name)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        return True

    return shell_fn, pull_fn


def test_scenario_16_baseline_freeze_immune_to_1970_clock_and_incremental_pull(tmp_path: Path):
    """ADR-0062 场景 16：1970 坏时钟下冻结存量基线，新增事件仅增量拉取新 tar 并物化不可变目录。"""
    device_uv = tmp_path / "dev_uv"
    anr = device_uv / "ANR.103000005"
    anr.mkdir(parents=True)
    header = (
        '{"sn":"SN_U1","software_version":"MLY-LX2-16-261126V361","soc_model":"UMS9230E"}\n'
        '{"event_id":"103000005","event_type":"FAULT","event_level":"GENERAL","event_name":"ANR"}\n'
    )
    old_occ = '{"kick_datetime":"1970-01-01_00:01:00.100","pid":"100","proc":"com.old","tag":"system_app_anr"}\n'
    (anr / "unievent_info").write_text(header + old_occ, encoding="utf-8")
    (anr / "001-1970-01-01_00-01-00.tar.gz").write_bytes(_tar_gz({"DUMPSYS_WINDOW": b"old"}))

    dir_sigs = {"ANR.103000005": "drwxrwxrwx 2 root root 3452 1970-01-01 00:01"}
    pulls: List[str] = []
    shell_fn, pull_fn = _build_device_shell_and_pull(device_uv, dir_sigs=dir_sigs, pulls_log=pulls)

    emitter = _RecordingEmitter()
    dle = _RecordingDleClient()
    rec = UnisocUniviewReconciler(
        signal_emitter=emitter,
        state_store=_MemStore(),
        serial="SN_U1",
        job_id=9001,
        host_id="host-66",
        local_root=tmp_path / "hdd",
        run_date_stamp="1218",
        plan_run_id=501,
        platform_collector=UnisocPlatformCollector(),
        device_log_client=dle,
        shell_fn=shell_fn,
        pull_fn=pull_fn,
        baseline_freeze_on_start=True,
    )

    # Tick 1：冻结存量基线（含 1970 历史事件），0 拉取 0 发射
    assert rec.tick_once() == 0
    assert pulls == []
    assert dle.created == []
    rom_ram = json.loads(
        (
            tmp_path
            / "hdd"
            / "uniview_events"
            / "501"
            / "MLY-LX2_16_261126V361_1218_MonkeyYloginfo"
            / "SN_U1"
            / "rom_ram.json"
        ).read_text()
    )
    assert rom_ram["rom"] == 128 and rom_ram["ram"] == 8
    assert rom_ram["ro.internal.build.version"] == "P525AAN-HONOR-16-261126V361"

    # Tick 2：无变化 → 0 拉取 0 发射
    assert rec.tick_once() == 0
    assert pulls == []

    # 设备同目录在 1970 坏时钟下追加新事件 002
    new_occ = '{"kick_datetime":"1970-01-01_00:05:00.250","pid":"200","proc":"com.new","tag":"system_app_anr"}\n'
    (anr / "unievent_info").write_text(header + old_occ + new_occ, encoding="utf-8")
    (anr / "002-1970-01-01_00-05-00.tar.gz").write_bytes(_tar_gz({"DUMPSYS_WINDOW": b"new"}))
    dir_sigs["ANR.103000005"] = "drwxrwxrwx 2 root root 4096 1970-01-01 00:05"

    assert rec.tick_once() == 1
    # 增量拉取：只拉 unievent_info + 002，绝不拉历史 001
    assert any(p.endswith("002-1970-01-01_00-05-00.tar.gz") for p in pulls)
    assert not any("001-1970-01-01_00-01-00.tar.gz" in p for p in pulls)

    assert len(dle.created) == 1
    created = dle.created[0]
    occ_dir = Path(created["local_path"])
    assert occ_dir.name == "ANR.103000005-1970-01-01-000500"
    assert (occ_dir / "002-1970-01-01_00-05-00.tar.gz").is_file()
    assert not (occ_dir / "001-1970-01-01_00-01-00.tar.gz").exists()
    info_lines = (occ_dir / "unievent_info").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["proc"] for line in info_lines[2:]] == ["com.new"]
    assert created["occurrence_key"] and len(created["occurrence_key"]) == 64

    meta = json.loads((occ_dir / UNISOC_EVENT_META_FILENAME).read_text(encoding="utf-8"))
    assert meta["orig_dir"] == "ANR.103000005"
    assert meta["occurrence_key"] == created["occurrence_key"]
    assert meta["has_primary_tar"] is True
    assert meta["device_props"]["ro.product.name"] == "MLY-LX2"
    ev = unisoc_event_evidence(occ_dir)
    assert ev["unievent_info"] is True and ev["primary_archive"] is True
    assert evidence_complete(ev) is True


def test_reused_assert_same_second_collisions_and_multi_occurrence_tick(tmp_path: Path):
    """复用 Assert.110000001 同秒连发两次：各自落不可变目录（_s1 后缀）且不互相覆盖。"""
    device_uv = tmp_path / "dev_uv"
    device_uv.mkdir()
    dir_sigs: Dict[str, str] = {}
    shell_fn, pull_fn = _build_device_shell_and_pull(device_uv, dir_sigs=dir_sigs)

    emitter = _RecordingEmitter()
    dle = _RecordingDleClient()
    rec = UnisocUniviewReconciler(
        signal_emitter=emitter,
        state_store=_MemStore(),
        serial="SN_U2",
        job_id=9002,
        host_id="host-66",
        local_root=tmp_path / "hdd",
        run_date_stamp="1218",
        plan_run_id=502,
        platform_collector=UnisocPlatformCollector(),
        device_log_client=dle,
        shell_fn=shell_fn,
        pull_fn=pull_fn,
        baseline_freeze_on_start=True,
    )
    assert rec.tick_once() == 0  # 空基线冻结

    # 同拍内同秒出现两次 Assert
    a_dir = device_uv / "Assert.110000001"
    a_dir.mkdir()
    hdr = (
        '{"sn":"SN_U2","software_version":"MLY-LX2-16-261126V361"}\n'
        '{"event_id":"110000001","event_type":"FAULT","event_level":"CRITICAL","event_name":"CP2 Assert"}\n'
    )
    o1 = '{"kick_datetime":"2026-12-18_10:00:01.100","message":"WCN loopcheck erro!"}\n'
    o2 = '{"kick_datetime":"2026-12-18_10:00:01.850","message":"WCN loopcheck erro!"}\n'
    (a_dir / "unievent_info").write_text(hdr + o1 + o2, encoding="utf-8")
    (a_dir / "001-2026-12-18_10-00-01.tar.gz").write_bytes(_tar_gz({"DUMPSYS_WINDOW": b"one"}))
    (a_dir / "002-2026-12-18_10-00-01.tar.gz").write_bytes(_tar_gz({"DUMPSYS_WINDOW": b"two"}))
    dir_sigs["Assert.110000001"] = "drwxrwxrwx 2 root root 4096 2026-12-18 10:00"

    assert rec.tick_once() == 2
    assert len(dle.created) == 2
    paths = [Path(c["local_path"]) for c in dle.created]
    assert paths[0].name == "Assert.110000001-2026-12-18-100001"
    assert paths[1].name == "Assert.110000001-2026-12-18-100001_s1"
    assert paths[0].is_dir() and paths[1].is_dir()
    assert dle.created[0]["occurrence_key"] != dle.created[1]["occurrence_key"]
    assert (paths[0] / "001-2026-12-18_10-00-01.tar.gz").is_file()
    assert (paths[1] / "002-2026-12-18_10-00-01.tar.gz").is_file()


def test_tarless_reboot_and_bounded_ylog_capture(tmp_path: Path):
    """无 tar 的异常 Reboot 满足证据完备；ylog 抓取跳过超 40MiB 分段并硬链有效分段。"""
    device_uv = tmp_path / "dev_uv"
    rb = device_uv / "Reboot.103000002"
    rb.mkdir(parents=True)
    hdr = (
        '{"sn":"SN_U3","software_version":"MLY-LX2-16-261126V361"}\n'
        '{"event_id":"103000002","event_type":"FAULT","event_level":"GENERAL","event_name":"Boot Category"}\n'
    )
    norm = '{"kick_datetime":"2026-12-18_09:00:00.000","reboot_reason":"normalboot"}\n'
    (rb / "unievent_info").write_text(hdr + norm, encoding="utf-8")

    ylog_ap = tmp_path / "dev_ylog_ap"
    ylog_ap.mkdir()
    (ylog_ap / "2720-1218_100000.ylog").write_bytes(b"small ylog segment\n")
    huge = ylog_ap / "2721-1218_100500.ylog"
    with open(huge, "wb") as f:
        f.truncate(MAX_YLOG_SEGMENT_BYTES + 1024)

    dir_sigs = {"Reboot.103000002": "drwxrwxrwx 2 root root 3452 2026-12-18 09:00"}
    shell_fn, pull_fn = _build_device_shell_and_pull(
        device_uv, ylog_ap_dir=ylog_ap, dir_sigs=dir_sigs,
    )

    dle = _RecordingDleClient()
    rec = UnisocUniviewReconciler(
        signal_emitter=_RecordingEmitter(),
        state_store=_MemStore(),
        serial="SN_U3",
        job_id=9003,
        host_id="host-66",
        local_root=tmp_path / "hdd",
        run_date_stamp="1218",
        plan_run_id=503,
        platform_collector=UnisocPlatformCollector(),
        device_log_client=dle,
        shell_fn=shell_fn,
        pull_fn=pull_fn,
        baseline_freeze_on_start=True,
    )
    assert rec.tick_once() == 0

    panic = '{"kick_datetime":"2026-12-18_10:05:10.100","reboot_reason":"ap_watchdog_timeout"}\n'
    (rb / "unievent_info").write_text(hdr + norm + panic, encoding="utf-8")
    dir_sigs["Reboot.103000002"] = "drwxrwxrwx 2 root root 4096 2026-12-18 10:05"

    assert rec.tick_once() == 1
    occ_dir = Path(dle.created[0]["local_path"])
    assert (occ_dir / "ylog_ap" / "2720-1218_100000.ylog").is_file()
    assert not (occ_dir / "ylog_ap" / "2721-1218_100500.ylog").exists()
    meta = json.loads((occ_dir / UNISOC_EVENT_META_FILENAME).read_text(encoding="utf-8"))
    assert meta["has_primary_tar"] is False
    assert meta["ylog_captured"] is True
    assert meta["ylog_skipped_reason"] == "oversize"
    assert meta["ylog_segment_size"] > MAX_YLOG_SEGMENT_BYTES
    ev = unisoc_event_evidence(occ_dir)
    assert ev == {"unievent_info": True, "primary_archive": True, "ylog": True}
    assert evidence_complete(ev) is True


def test_collection_health_marks_unhealthy_on_adb_failure_and_recovers(tmp_path: Path):
    """ADR-0062 场景 15 前置：ADB 列举失败不得标记 healthy，恢复后才转 healthy。"""
    device_uv = tmp_path / "dev_uv"
    device_uv.mkdir()
    fail_list = {"broken": True}
    shell_fn, pull_fn = _build_device_shell_and_pull(
        device_uv, dir_sigs={}, fail_list=fail_list,
    )

    rec = UnisocUniviewReconciler(
        signal_emitter=_RecordingEmitter(),
        state_store=_MemStore(),
        serial="SN_U4",
        job_id=9004,
        host_id="host-66",
        local_root=tmp_path / "hdd",
        run_date_stamp="1218",
        plan_run_id=504,
        platform_collector=UnisocPlatformCollector(),
        device_log_client=_RecordingDleClient(),
        shell_fn=shell_fn,
        pull_fn=pull_fn,
        baseline_freeze_on_start=True,
    )
    assert rec.tick_once() == 0
    h1 = read_unisoc_collection_health(tmp_path / "hdd", 504)["SN_U4"]
    assert h1["healthy"] is False
    assert h1["baseline_frozen"] is False
    assert h1["last_error"] == "baseline_list_failed"

    # ADB 恢复 → 冻结基线并转 healthy
    fail_list["broken"] = False
    assert rec.tick_once() == 0
    h2 = read_unisoc_collection_health(tmp_path / "hdd", 504)["SN_U4"]
    assert h2["healthy"] is True
    assert h2["baseline_frozen"] is True
    assert h2["ticks_succeeded"] == 1

    # 后续 ADB 断联 → 立即转 unhealthy
    fail_list["broken"] = True
    assert rec.tick_once() == 0
    h3 = read_unisoc_collection_health(tmp_path / "hdd", 504)["SN_U4"]
    assert h3["healthy"] is False
    assert h3["last_error"] == "remote_list_failed"


def test_unisoc_inotifyd_defaults_on_when_env_unset(monkeypatch):
    """ADR-0062 D2.5：未显式设置 STP_WATCHER_UNISOC_INOTIFYD 时默认开启展锐 inotifyd 唤醒。"""
    monkeypatch.delenv("STP_WATCHER_UNISOC_INOTIFYD", raising=False)
    monkeypatch.setattr(
        "backend.agent.device_platform.detect_device_platform",
        lambda *_a, **_k: PLATFORM_UNISOC,
    )

    class _StubMgr:
        def get_dep(self, name):
            return "adb" if name == "adb_path" else None

    session = JobSession.__new__(JobSession)
    session._manager = _StubMgr()
    session._policy = WatcherPolicy()
    session._serial = "UNI-DEF"
    session._job_id = 9005
    session._summary = JobSessionSummary(
        job_id=9005, policy_snapshot=session._policy.to_dict(),
    )
    session._maybe_apply_unisoc_inotifyd_paths()
    assert "UNIVIEW" in session._policy.paths
    assert session._policy.required_categories == ["UNIVIEW"]


# ---------------------------------------------------------------------------
# #4707 + #4600 #2/#3/#4：归档校验、有界 Settle、签名与意图键回归
# ---------------------------------------------------------------------------


class _FailSecondEnqueueEmitter(_RecordingEmitter):
    """第 2 次 enqueue 瞬时失败一次（#4600-3 intent 键稳定性回归）。"""

    def __init__(self) -> None:
        super().__init__()
        self._enqueue_calls = 0
        self._failed = False

    def enqueue(self, seq_no: int, envelope: Dict[str, Any]) -> int:
        self._enqueue_calls += 1
        if not self._failed and self._enqueue_calls == 2:
            self._failed = True
            raise RuntimeError("transient enqueue outage")
        return super().enqueue(seq_no, envelope)


def _ne_header(sn: str = "SN_U5") -> str:
    return (
        f'{{"sn":"{sn}","software_version":"MLY-LX2-16-261126V361"}}\n'
        '{"event_id":"103000003","event_type":"FAULT","event_level":"GENERAL","event_name":"Native Crash"}\n'
    )


def _je_header(sn: str = "SN_U6") -> str:
    return (
        f'{{"sn":"{sn}","software_version":"MLY-LX2-16-261126V361"}}\n'
        '{"event_id":"103000004","event_type":"FAULT","event_level":"GENERAL","event_name":"Java Crash"}\n'
    )


def test_corrupt_tar_falls_back_to_expanded_dir_and_never_marks_seen(tmp_path: Path):
    """#4707 §4.1-3：损坏 regular tar 拒绝且不入 _seen_tars，优先回退完整展开目录。"""
    device_uv = tmp_path / "dev_uv"
    ne = device_uv / "NE.103000003"
    ne.mkdir(parents=True)
    occ = '{"kick_datetime":"2026-12-19_10:00:10.100","pid":"100","proc":"com.one","tag":"data_app_native_crash"}\n'
    (ne / "unievent_info").write_text(_ne_header() + occ, encoding="utf-8")
    corrupt_name = "001-2026-12-19_10-00-10.tar.gz"
    corrupt_bytes = _tar_gz({"DUMPSYS_WINDOW": b"truncated"})
    (ne / corrupt_name).write_bytes(corrupt_bytes[: len(corrupt_bytes) // 2])
    good_dir = ne / "001-2026-12-19_10-00-10"
    good_dir.mkdir()
    (good_dir / "DUMPSYS_WINDOW").write_text("complete payload", encoding="utf-8")

    dir_sigs = {"NE.103000003": "drwxrwxrwx 2 root root 3452 2026-12-19 10:00"}
    shell_fn, pull_fn = _build_device_shell_and_pull(device_uv, dir_sigs=dir_sigs)
    dle = _RecordingDleClient()
    rec = UnisocUniviewReconciler(
        signal_emitter=_RecordingEmitter(),
        state_store=_MemStore(),
        serial="SN_U5",
        job_id=9011,
        host_id="host-66",
        local_root=tmp_path / "hdd",
        run_date_stamp="1219",
        plan_run_id=511,
        platform_collector=UnisocPlatformCollector(),
        device_log_client=dle,
        shell_fn=shell_fn,
        pull_fn=pull_fn,
        baseline_freeze_on_start=False,
    )

    assert rec.tick_once() == 1
    assert len(dle.created) == 1
    occ_dir = Path(dle.created[0]["local_path"])
    meta = json.loads((occ_dir / UNISOC_EVENT_META_FILENAME).read_text(encoding="utf-8"))
    assert meta["tar_name"] == "001-2026-12-19_10-00-10"
    assert meta["has_primary_tar"] is True
    assert (occ_dir / "001-2026-12-19_10-00-10" / "DUMPSYS_WINDOW").is_file()
    assert not (occ_dir / corrupt_name).exists()
    assert corrupt_name not in rec._seen_tars.get("NE.103000003", set())
    assert unisoc_event_evidence(occ_dir)["primary_archive"] is True


def test_settle_dir_form_replay_interleaving_with_injected_clock(tmp_path: Path):
    """#4707 v1.1 §4.1-4：无后缀目录窗内两拍静止仍不提前物化；改名 .tar.gz/ 稳定后物化一次。"""
    device_uv = tmp_path / "dev_uv"
    device_uv.mkdir()
    dir_sigs: Dict[str, str] = {}
    shell_fn, pull_fn = _build_device_shell_and_pull(device_uv, dir_sigs=dir_sigs)
    clock = [1000.0]
    dle = _RecordingDleClient()
    rec = UnisocUniviewReconciler(
        signal_emitter=_RecordingEmitter(),
        state_store=_MemStore(),
        serial="SN_U7",
        job_id=9012,
        host_id="host-66",
        local_root=tmp_path / "hdd",
        run_date_stamp="1223",
        plan_run_id=512,
        platform_collector=UnisocPlatformCollector(),
        device_log_client=dle,
        shell_fn=shell_fn,
        pull_fn=pull_fn,
        baseline_freeze_on_start=True,
        monotonic_fn=lambda: clock[0],
    )
    assert rec.tick_once() == 0  # 空基线冻结

    em = device_uv / "Jank.102200004"
    em.mkdir()
    hdr = (
        '{"sn":"SN_U7","software_version":"MLY-LX2-16-261126V361"}\n'
        '{"event_id":"102200004","event_type":"FAULT","event_level":"GENERAL","event_name":"Jank"}\n'
    )
    occ = '{"kick_datetime":"2026-12-23_23:01:05.984","pid":"26133","proc":"com.demo","tag":"data_app_jank"}\n'
    (em / "unievent_info").write_text(hdr + occ, encoding="utf-8")
    work = em / "001-2026-12-23_23-01-05"
    work.mkdir()
    (work / "exp_main.txt").write_text("meta", encoding="utf-8")
    dir_sigs["Jank.102200004"] = "drwxrwxrwx 2 root root 3452 2026-12-23 23:01"

    assert rec.tick_once() == 0  # T+0：仅 exp_main.txt（meta_only）
    assert dle.created == []
    assert rec._pending_settle

    clock[0] = 1002.0
    (work / "DUMPSYS_ACTIVITY").write_text("partial dump", encoding="utf-8")
    dir_sigs["Jank.102200004"] = "drwxrwxrwx 2 root root 4096 2026-12-23 23:01"
    assert rec.tick_once() == 0  # T+2：无后缀 partial_dump 首拍观测
    assert dle.created == []

    clock[0] = 1005.0
    assert rec.tick_once() == 0  # T+5：无后缀目录两拍指纹相同仍严禁提前物化（B-1）
    assert dle.created == []
    assert rec._pending_settle

    clock[0] = 1008.0
    (work / "SYS_WINSCOPE").mkdir()
    (work / "SYS_WINSCOPE" / "dump-wm_log.winscope").write_text("winscope", encoding="utf-8")
    (work / "pid_26133_2026-12-23-23-01-05-402_half").write_text("pid", encoding="utf-8")
    completed = em / "001-2026-12-23_23-01-05.tar.gz"
    work.rename(completed)
    assert rec.tick_once() == 0  # T+8：改名后首拍观测

    clock[0] = 1011.0
    assert rec.tick_once() == 1  # 下一拍稳定 + 校验通过 → 仅物化发射一次
    assert len(dle.created) == 1
    occ_dir = Path(dle.created[0]["local_path"])
    assert occ_dir.name == "Jank.102200004-2026-12-23-230105"
    meta = json.loads((occ_dir / UNISOC_EVENT_META_FILENAME).read_text(encoding="utf-8"))
    assert meta["has_primary_tar"] is True
    assert meta["tar_name"] == "001-2026-12-23_23-01-05.tar.gz"
    assert (
        occ_dir / "001-2026-12-23_23-01-05.tar.gz" / "SYS_WINSCOPE" / "dump-wm_log.winscope"
    ).is_file()
    assert (occ_dir / "001-2026-12-23_23-01-05.tar.gz" / "pid_26133_2026-12-23-23-01-05-402_half").is_file()
    assert dle.created[0]["occurrence_key"]
    assert len(dle.created[0]["occurrence_key"]) == 64
    assert rec._pending_settle == {}
    assert rec.tick_once() == 0
    assert len(dle.created) == 1


def test_settle_regular_tar_committed_fast_path(tmp_path: Path):
    """#4707 §4.1-4（regular tar）：合法 tar.gz 自证提交完成，零等待立即物化。"""
    device_uv = tmp_path / "dev_uv"
    je = device_uv / "JE.103000004"
    je.mkdir(parents=True)
    occ = '{"kick_datetime":"2026-12-19_10:05:00.100","event_time":1797645900100,"pid":"5555","proc":"com.android.music","tag":"data_app_crash"}\n'
    (je / "unievent_info").write_text(_je_header() + occ, encoding="utf-8")
    tar_name = "001-2026-12-19_10-05-00.tar.gz"
    (je / tar_name).write_bytes(_tar_gz({"DUMPSYS_ACTIVITY": b"complete payload"}))

    dir_sigs = {"JE.103000004": "drwxrwxrwx 2 root root 3452 2026-12-19 10:05"}
    shell_fn, pull_fn = _build_device_shell_and_pull(device_uv, dir_sigs=dir_sigs)
    dle = _RecordingDleClient()
    rec = UnisocUniviewReconciler(
        signal_emitter=_RecordingEmitter(),
        state_store=_MemStore(),
        serial="SN_U8",
        job_id=9013,
        host_id="host-66",
        local_root=tmp_path / "hdd",
        run_date_stamp="1219",
        plan_run_id=513,
        platform_collector=UnisocPlatformCollector(),
        device_log_client=dle,
        shell_fn=shell_fn,
        pull_fn=pull_fn,
        baseline_freeze_on_start=False,
        archive_settle_seconds=20.0,
        monotonic_fn=lambda: 2000.0,
    )

    assert rec.tick_once() == 1
    assert len(dle.created) == 1
    occ_dir = Path(dle.created[0]["local_path"])
    meta = json.loads((occ_dir / UNISOC_EVENT_META_FILENAME).read_text(encoding="utf-8"))
    assert meta["has_primary_tar"] is True
    assert meta["tar_name"] == tar_name
    assert rec._pending_settle == {}
    assert unisoc_event_evidence(occ_dir)["primary_archive"] is True


def test_settle_regular_tar_fast_path_after_partial_dir_timeline(tmp_path: Path):
    """#4707 §4.1-4（regular tar 时间线）：T+8 打成合法 tar.gz 即零等待物化一次。"""
    device_uv = tmp_path / "dev_uv"
    device_uv.mkdir()
    dir_sigs: Dict[str, str] = {}
    shell_fn, pull_fn = _build_device_shell_and_pull(device_uv, dir_sigs=dir_sigs)
    clock = [1000.0]
    dle = _RecordingDleClient()
    rec = UnisocUniviewReconciler(
        signal_emitter=_RecordingEmitter(),
        state_store=_MemStore(),
        serial="SN_U14",
        job_id=9020,
        host_id="host-66",
        local_root=tmp_path / "hdd",
        run_date_stamp="1223",
        plan_run_id=520,
        platform_collector=UnisocPlatformCollector(),
        device_log_client=dle,
        shell_fn=shell_fn,
        pull_fn=pull_fn,
        baseline_freeze_on_start=True,
        monotonic_fn=lambda: clock[0],
    )
    assert rec.tick_once() == 0

    em = device_uv / "JE.103000004"
    em.mkdir()
    hdr = _je_header("SN_U14")
    occ = '{"kick_datetime":"2026-12-19_10:05:00.100","event_time":1797645900100,"pid":"5555","proc":"com.android.music","tag":"data_app_crash"}\n'
    (em / "unievent_info").write_text(hdr + occ, encoding="utf-8")
    work = em / "001-2026-12-19_10-05-00"
    work.mkdir()
    (work / "exp_main.txt").write_text("meta", encoding="utf-8")
    dir_sigs["JE.103000004"] = "drwxrwxrwx 2 root root 3452 2026-12-19 10:05"
    assert rec.tick_once() == 0

    clock[0] = 1004.0
    (work / "DUMPSYS_ACTIVITY").write_text("partial dump", encoding="utf-8")
    assert rec.tick_once() == 0
    assert dle.created == []

    clock[0] = 1008.0
    shutil.rmtree(work)
    tar_name = "001-2026-12-19_10-05-00.tar.gz"
    (em / tar_name).write_bytes(_tar_gz({"DUMPSYS_ACTIVITY": b"complete payload"}))
    assert rec.tick_once() == 1
    assert len(dle.created) == 1
    occ_dir = Path(dle.created[0]["local_path"])
    meta = json.loads((occ_dir / UNISOC_EVENT_META_FILENAME).read_text(encoding="utf-8"))
    assert meta["has_primary_tar"] is True
    assert meta["tar_name"] == tar_name
    assert dle.created[0]["occurrence_key"]
    assert rec._pending_settle == {}
    assert rec.tick_once() == 0
    assert len(dle.created) == 1


def test_settle_timeout_tarless_je_materializes_count_and_sidecars(tmp_path: Path):
    """#4707 §4.1-5：超窗仍无主归档 → 照常物化保 Count、has_primary_tar=False、触发侧车。"""
    device_uv = tmp_path / "dev_uv"
    device_uv.mkdir()
    dir_sigs: Dict[str, str] = {}
    dropbox_name = "data_app_crash@1797645901100.txt"
    dropbox_files = {
        dropbox_name: "Process: com.android.music\njava.lang.IllegalStateException: boom\n",
    }
    logcat_text = (
        "12-19 10:05:01.200  5555  5555 E AndroidRuntime: "
        "Process: com.android.music, PID: 5555\n"
        "12-19 10:05:01.200  5555  5555 E AndroidRuntime: "
        "java.lang.IllegalStateException: boom\n"
    )
    shell_fn, pull_fn = _build_device_shell_and_pull(
        device_uv, dir_sigs=dir_sigs,
        dropbox_files=dropbox_files, logcat_text=logcat_text,
    )
    clock = [2000.0]
    dle = _RecordingDleClient()
    rec = UnisocUniviewReconciler(
        signal_emitter=_RecordingEmitter(),
        state_store=_MemStore(),
        serial="SN_U9",
        job_id=9014,
        host_id="host-66",
        local_root=tmp_path / "hdd",
        run_date_stamp="1219",
        plan_run_id=514,
        platform_collector=UnisocPlatformCollector(),
        device_log_client=dle,
        shell_fn=shell_fn,
        pull_fn=pull_fn,
        baseline_freeze_on_start=True,
        monotonic_fn=lambda: clock[0],
    )
    assert rec.tick_once() == 0  # 空基线冻结

    je = device_uv / "JE.103000004"
    je.mkdir()
    occ = json.dumps({
        "kick_datetime": "2026-12-19_10:05:00.100",
        "event_time": 1797645900100,
        "pid": "5555",
        "proc": "com.android.music",
        "tag": "data_app_crash",
    }) + "\n"
    (je / "unievent_info").write_text(_je_header("SN_U9") + occ, encoding="utf-8")
    dir_sigs["JE.103000004"] = "drwxrwxrwx 2 root root 3452 2026-12-19 10:05"

    assert rec.tick_once() == 0  # 首次发现：写中暂缓
    assert dle.created == []
    assert rec._pending_settle

    clock[0] = 2015.0
    assert rec.tick_once() == 0  # 未到 20s 等待窗
    assert dle.created == []

    clock[0] = 2021.0
    assert rec.tick_once() == 1  # 超窗照常物化保计数并抓侧车
    assert len(dle.created) == 1
    occ_dir = Path(dle.created[0]["local_path"])
    meta = json.loads((occ_dir / UNISOC_EVENT_META_FILENAME).read_text(encoding="utf-8"))
    assert meta["has_primary_tar"] is False
    assert meta["dropbox_sidecar_captured"] is True
    assert meta["crash_logcat_captured"] is True
    assert (occ_dir / DROPBOX_DETAIL_FILENAME).is_file()
    assert (occ_dir / CRASH_LOGCAT_FILENAME).is_file()
    assert rec._pending_settle == {}
    ev = unisoc_event_evidence(occ_dir)
    assert ev["unievent_info"] is True
    assert ev["primary_archive"] is False
    assert evidence_complete(ev) is False
    assert dle.created[0]["occurrence_key"]


def test_final_sweep_materializes_pending_tarless_immediately(tmp_path: Path):
    """final_sweep 收口必须立刻物化 pending 项，绝不等待 settle 超时。"""
    device_uv = tmp_path / "dev_uv"
    je = device_uv / "JE.103000004"
    je.mkdir(parents=True)
    occ = '{"kick_datetime":"2026-12-19_10:05:00.100","pid":"5555","proc":"com.android.music","tag":"data_app_crash"}\n'
    (je / "unievent_info").write_text(_je_header() + occ, encoding="utf-8")
    dir_sigs = {"JE.103000004": "drwxrwxrwx 2 root root 3452 2026-12-19 10:05"}
    shell_fn, pull_fn = _build_device_shell_and_pull(device_uv, dir_sigs=dir_sigs)
    dle = _RecordingDleClient()
    rec = UnisocUniviewReconciler(
        signal_emitter=_RecordingEmitter(),
        state_store=_MemStore(),
        serial="SN_U10",
        job_id=9015,
        host_id="host-66",
        local_root=tmp_path / "hdd",
        run_date_stamp="1219",
        plan_run_id=515,
        platform_collector=UnisocPlatformCollector(),
        device_log_client=dle,
        shell_fn=shell_fn,
        pull_fn=pull_fn,
        baseline_freeze_on_start=False,
        archive_settle_seconds=20.0,
        monotonic_fn=lambda: 3000.0,
    )

    assert rec.tick_once() == 0
    assert dle.created == []
    rec._final_sweep_active = True
    try:
        assert rec.tick_once() == 1
    finally:
        rec._final_sweep_active = False
    assert len(dle.created) == 1


def test_inplace_unievent_info_append_detected_with_unchanged_parent_ls(tmp_path: Path):
    """#4600-2：父目录 ls -l 不变，原地追加 unievent_info 仍触发增量采集。"""
    device_uv = tmp_path / "dev_uv"
    je = device_uv / "JE.103000004"
    je.mkdir(parents=True)
    old_occ = '{"kick_datetime":"2026-12-19_09:59:00.000","pid":"100","proc":"com.old","tag":"data_app_crash"}\n'
    (je / "unievent_info").write_text(_je_header("SN_U11") + old_occ, encoding="utf-8")
    parent_sig = "drwxrwxrwx 2 root root 3452 2026-12-19 10:00"
    dir_sigs = {"JE.103000004": parent_sig}
    shell_fn, pull_fn = _build_device_shell_and_pull(device_uv, dir_sigs=dir_sigs)
    dle = _RecordingDleClient()
    rec = UnisocUniviewReconciler(
        signal_emitter=_RecordingEmitter(),
        state_store=_MemStore(),
        serial="SN_U11",
        job_id=9016,
        host_id="host-66",
        local_root=tmp_path / "hdd",
        run_date_stamp="1219",
        plan_run_id=516,
        platform_collector=UnisocPlatformCollector(),
        device_log_client=dle,
        shell_fn=shell_fn,
        pull_fn=pull_fn,
        baseline_freeze_on_start=True,
    )
    assert rec.tick_once() == 0  # 冻结存量基线

    new_occ = '{"kick_datetime":"2026-12-19_10:00:05.000","pid":"200","proc":"com.new","tag":"data_app_crash"}\n'
    (je / "unievent_info").write_text(_je_header("SN_U11") + old_occ + new_occ, encoding="utf-8")
    tar_name = "001-2026-12-19_10-00-05.tar.gz"
    (je / tar_name).write_bytes(_tar_gz({"DUMPSYS_WINDOW": b"payload"}))
    assert dir_sigs["JE.103000004"] == parent_sig

    assert rec.tick_once() == 1
    assert len(dle.created) == 1
    occ_dir = Path(dle.created[0]["local_path"])
    meta = json.loads((occ_dir / UNISOC_EVENT_META_FILENAME).read_text(encoding="utf-8"))
    assert meta["has_primary_tar"] is True
    assert meta["tar_name"] == tar_name


def test_intent_key_by_occurrence_hash_retries_second_without_replaying_first(tmp_path: Path):
    """#4600-3：同目录第 2 条 enqueue 瞬断，下一拍只补发第 2 条，不重放第 1 条。"""
    device_uv = tmp_path / "dev_uv"
    je = device_uv / "JE.103000004"
    je.mkdir(parents=True)
    o1 = '{"kick_datetime":"2026-12-19_10:00:01.100","pid":"111","proc":"com.app.one","tag":"data_app_crash"}\n'
    o2 = '{"kick_datetime":"2026-12-19_10:00:02.100","pid":"222","proc":"com.app.two","tag":"data_app_crash"}\n'
    (je / "unievent_info").write_text(_je_header("SN_U12") + o1 + o2, encoding="utf-8")
    (je / "001-2026-12-19_10-00-01.tar.gz").write_bytes(_tar_gz({"DUMPSYS_WINDOW": b"one"}))
    (je / "002-2026-12-19_10-00-02.tar.gz").write_bytes(_tar_gz({"DUMPSYS_WINDOW": b"two"}))
    dir_sigs = {"JE.103000004": "drwxrwxrwx 2 root root 3452 2026-12-19 10:00"}
    shell_fn, pull_fn = _build_device_shell_and_pull(device_uv, dir_sigs=dir_sigs)
    emitter = _FailSecondEnqueueEmitter()
    dle = _RecordingDleClient()
    rec = UnisocUniviewReconciler(
        signal_emitter=emitter,
        state_store=_MemStore(),
        serial="SN_U12",
        job_id=9017,
        host_id="host-66",
        local_root=tmp_path / "hdd",
        run_date_stamp="1219",
        plan_run_id=517,
        platform_collector=UnisocPlatformCollector(),
        device_log_client=dle,
        shell_fn=shell_fn,
        pull_fn=pull_fn,
        baseline_freeze_on_start=False,
    )

    assert rec.tick_once() == 0  # 第 2 条 enqueue 瞬断
    assert [e["extra"]["package_name"] for e in emitter.enqueued] == ["com.app.one"]
    assert len(dle.created) == 1

    assert rec.tick_once() == 1
    assert [e["extra"]["package_name"] for e in emitter.enqueued] == [
        "com.app.one", "com.app.two",
    ]
    assert len(dle.created) == 2
    keys = [c["occurrence_key"] for c in dle.created]
    assert len(set(keys)) == 2
    assert rec._processed


def test_archive_matching_requires_occurrence_timestamp(tmp_path: Path):
    """#4600-4：同目录多次发生不得把他次 tar.gz 错配给无 tar 发生。"""
    device_uv = tmp_path / "dev_uv"
    ne = device_uv / "NE.103000003"
    ne.mkdir(parents=True)
    o1 = '{"kick_datetime":"2026-12-19_10:00:10.100","pid":"111","proc":"com.one","tag":"data_app_native_crash"}\n'
    o2 = '{"kick_datetime":"2026-12-19_10:01:00.100","pid":"222","proc":"com.two","tag":"data_app_native_crash"}\n'
    (ne / "unievent_info").write_text(_ne_header("SN_U13") + o1 + o2, encoding="utf-8")
    tar_name = "002-2026-12-19_10-01-00.tar.gz"
    (ne / tar_name).write_bytes(_tar_gz({"DUMPSYS_WINDOW": b"payload"}))
    dir_sigs = {"NE.103000003": "drwxrwxrwx 2 root root 3452 2026-12-19 10:01"}
    shell_fn, pull_fn = _build_device_shell_and_pull(device_uv, dir_sigs=dir_sigs)
    dle = _RecordingDleClient()
    rec = UnisocUniviewReconciler(
        signal_emitter=_RecordingEmitter(),
        state_store=_MemStore(),
        serial="SN_U13",
        job_id=9018,
        host_id="host-66",
        local_root=tmp_path / "hdd",
        run_date_stamp="1219",
        plan_run_id=518,
        platform_collector=UnisocPlatformCollector(),
        device_log_client=dle,
        shell_fn=shell_fn,
        pull_fn=pull_fn,
        baseline_freeze_on_start=False,
    )

    assert rec.tick_once() == 2
    assert len(dle.created) == 2
    metas = []
    for item in dle.created:
        occ_dir = Path(item["local_path"])
        meta = json.loads((occ_dir / UNISOC_EVENT_META_FILENAME).read_text(encoding="utf-8"))
        metas.append(meta)
    first = next(m for m in metas if m["occurrence_dir"].endswith("100010"))
    second = next(m for m in metas if m["occurrence_dir"].endswith("100100"))
    assert first["tar_name"] is None
    assert first["has_primary_tar"] is False
    assert second["tar_name"] == tar_name
    assert second["has_primary_tar"] is True


def test_pending_settle_truncates_baseline_wait_to_probe_interval(tmp_path: Path):
    """存在 pending settle 项时休眠截断至短探测间隔，绝不空等 180s 基线周期。"""
    clock = [100.0]
    rec = UnisocUniviewReconciler(
        signal_emitter=_RecordingEmitter(),
        state_store=_MemStore(),
        serial="SN_WAIT",
        job_id=9019,
        host_id="host-66",
        local_root=tmp_path / "hdd",
        run_date_stamp="1219",
        baseline_interval_seconds=180.0,
        monotonic_fn=lambda: clock[0],
    )
    rec._pending_settle["JE.103000004#hash"] = {
        "orig_dir": "JE.103000004",
        "first_seen": 100.0,
        "observation": None,
    }
    rec._last_tick_monotonic = 100.0
    waits: List[float] = []

    class _WakeStub:
        def is_set(self) -> bool:
            return False

        def clear(self) -> None:
            return None

        def wait(self, delay: float) -> bool:
            waits.append(float(delay))
            clock[0] += float(delay)
            return False

    rec._wake_evt = _WakeStub()  # type: ignore[assignment]
    assert rec._wait_until_next_tick() == "baseline"
    assert waits
    assert sum(waits) <= SETTLE_POLL_INTERVAL_SECONDS + 1e-6


def test_settle_timeout_tarless_anr_keeps_count(tmp_path: Path):
    """#4707 §4.1-5（ANR）：超窗仍无主归档时同样照常物化保 Count。"""
    device_uv = tmp_path / "dev_uv"
    anr = device_uv / "ANR.103000005"
    anr.mkdir(parents=True)
    hdr = (
        '{"sn":"SN_U15","software_version":"MLY-LX2-16-261126V361"}\n'
        '{"event_id":"103000005","event_type":"FAULT","event_level":"GENERAL","event_name":"ANR"}\n'
    )
    occ = '{"kick_datetime":"2026-12-19_10:05:00.100","pid":"5555","proc":"com.android.music","tag":"system_app_anr"}\n'
    (anr / "unievent_info").write_text(hdr + occ, encoding="utf-8")
    dir_sigs = {"ANR.103000005": "drwxrwxrwx 2 root root 3452 2026-12-19 10:05"}
    shell_fn, pull_fn = _build_device_shell_and_pull(device_uv, dir_sigs=dir_sigs)
    clock = [4000.0]
    dle = _RecordingDleClient()
    rec = UnisocUniviewReconciler(
        signal_emitter=_RecordingEmitter(),
        state_store=_MemStore(),
        serial="SN_U15",
        job_id=9021,
        host_id="host-66",
        local_root=tmp_path / "hdd",
        run_date_stamp="1219",
        plan_run_id=521,
        platform_collector=UnisocPlatformCollector(),
        device_log_client=dle,
        shell_fn=shell_fn,
        pull_fn=pull_fn,
        baseline_freeze_on_start=False,
        archive_settle_seconds=20.0,
        monotonic_fn=lambda: clock[0],
    )

    assert rec.tick_once() == 0
    clock[0] = 4021.0
    assert rec.tick_once() == 1
    assert len(dle.created) == 1
    occ_dir = Path(dle.created[0]["local_path"])
    meta = json.loads((occ_dir / UNISOC_EVENT_META_FILENAME).read_text(encoding="utf-8"))
    assert meta["has_primary_tar"] is False
    assert evidence_complete(unisoc_event_evidence(occ_dir)) is False


def test_matching_excludes_seen_tar_on_full_pull_fallback(tmp_path: Path):
    """#4600-4：全目录拉取回退路径同样排除 `_seen_tars`，不得复用旧 tar。"""
    device_uv = tmp_path / "dev_uv"
    je = device_uv / "JE.103000004"
    je.mkdir(parents=True)
    hdr = _je_header("SN_U16")
    o1 = '{"kick_datetime":"2026-12-19_10:00:00.100","pid":"111","proc":"com.app.one","tag":"data_app_crash"}\n'
    (je / "unievent_info").write_text(hdr + o1, encoding="utf-8")
    tar_name = "001-2026-12-19_10-00-00.tar.gz"
    (je / tar_name).write_bytes(_tar_gz({"DUMPSYS_WINDOW": b"payload"}))
    dir_sigs = {"JE.103000004": "drwxrwxrwx 2 root root 3452 2026-12-19 10:00"}
    base_shell, pull_fn = _build_device_shell_and_pull(device_uv, dir_sigs=dir_sigs)
    fail_incremental = {"on": False}

    def shell_fn(cmd: str, timeout: int) -> Optional[str]:
        if fail_incremental["on"] and cmd.startswith("ls -1 /data/ylog/uniview_exception/"):
            return None
        return base_shell(cmd, timeout)

    dle = _RecordingDleClient()
    rec = UnisocUniviewReconciler(
        signal_emitter=_RecordingEmitter(),
        state_store=_MemStore(),
        serial="SN_U16",
        job_id=9022,
        host_id="host-66",
        local_root=tmp_path / "hdd",
        run_date_stamp="1219",
        plan_run_id=522,
        platform_collector=UnisocPlatformCollector(),
        device_log_client=dle,
        shell_fn=shell_fn,
        pull_fn=pull_fn,
        baseline_freeze_on_start=False,
    )
    assert rec.tick_once() == 1
    assert tar_name in rec._seen_tars["JE.103000004"]

    o2 = '{"kick_datetime":"2026-12-19_10:00:00.100","pid":"222","proc":"com.app.two","tag":"data_app_crash"}\n'
    (je / "unievent_info").write_text(hdr + o1 + o2, encoding="utf-8")
    fail_incremental["on"] = True
    assert rec.tick_once() == 1
    assert len(dle.created) == 2
    second_dir = Path(dle.created[1]["local_path"])
    meta = json.loads((second_dir / UNISOC_EVENT_META_FILENAME).read_text(encoding="utf-8"))
    assert meta["tar_name"] is None
    assert meta["has_primary_tar"] is False
    assert not (second_dir / tar_name).exists()


def test_settle_timeout_accepts_suffixless_valid_dir(tmp_path: Path):
    """#4707 v1.1 §4.1-4：T+21 窗口到期仍仅无后缀有效目录（PowerCycle 残留）正常落盘。"""
    device_uv = tmp_path / "dev_uv"
    device_uv.mkdir()
    dir_sigs: Dict[str, str] = {}
    shell_fn, pull_fn = _build_device_shell_and_pull(device_uv, dir_sigs=dir_sigs)
    clock = [1000.0]
    dle = _RecordingDleClient()
    rec = UnisocUniviewReconciler(
        signal_emitter=_RecordingEmitter(),
        state_store=_MemStore(),
        serial="SN_U17",
        job_id=9023,
        host_id="host-66",
        local_root=tmp_path / "hdd",
        run_date_stamp="1223",
        plan_run_id=523,
        platform_collector=UnisocPlatformCollector(),
        device_log_client=dle,
        shell_fn=shell_fn,
        pull_fn=pull_fn,
        baseline_freeze_on_start=True,
        monotonic_fn=lambda: clock[0],
    )
    assert rec.tick_once() == 0

    em = device_uv / "Jank.102200004"
    em.mkdir()
    hdr = (
        '{"sn":"SN_U17","software_version":"V1"}\n'
        '{"event_id":"102200004","event_type":"FAULT","event_level":"DEBUG","event_name":"Jank"}\n'
    )
    occ = '{"kick_datetime":"2026-12-23_23:01:05.984","pid":"26133","proc":"com.demo","tag":"data_app_jank"}\n'
    (em / "unievent_info").write_text(hdr + occ, encoding="utf-8")
    work = em / "001-2026-12-23_23-01-05"
    work.mkdir()
    (work / "DUMPSYS_ACTIVITY").write_text("powercycle residue", encoding="utf-8")
    dir_sigs["Jank.102200004"] = "drwxrwxrwx 2 root root 3452 2026-12-23 23:01"

    assert rec.tick_once() == 0  # 无后缀有效目录，窗口内仍暂缓
    clock[0] = 1005.0
    assert rec.tick_once() == 0
    assert dle.created == []

    clock[0] = 1021.0
    assert rec.tick_once() == 1  # 超窗：接收有效无后缀展开目录
    assert len(dle.created) == 1
    occ_dir = Path(dle.created[0]["local_path"])
    meta = json.loads((occ_dir / UNISOC_EVENT_META_FILENAME).read_text(encoding="utf-8"))
    assert meta["has_primary_tar"] is True
    assert meta["tar_name"] == "001-2026-12-23_23-01-05"
    assert (occ_dir / "001-2026-12-23_23-01-05" / "DUMPSYS_ACTIVITY").is_file()
    assert unisoc_event_evidence(occ_dir)["primary_archive"] is True
    assert rec._pending_settle == {}


class _FlakyDleOnce(_RecordingDleClient):
    def __init__(self, fail_on_call: int) -> None:
        super().__init__()
        self.calls = 0
        self.fail_on_call = fail_on_call

    def create_local_event(self, **kwargs: Any) -> str:
        self.calls += 1
        if self.calls == self.fail_on_call:
            raise RuntimeError("transient DLE create failure")
        return super().create_local_event(**kwargs)


def test_intent_hash_reuse_across_signature_change_and_dle_transient_failure(tmp_path: Path):
    """B-2①：enqueue 成功后 create_local_event 瞬断 + 下拍签名变化，复用同一 seq_no/DLE id。"""
    device_uv = tmp_path / "dev_uv"
    je = device_uv / "JE.103000004"
    je.mkdir(parents=True)
    o1 = '{"kick_datetime":"2026-12-19_10:00:01.100","pid":"111","proc":"com.app.one","tag":"data_app_crash"}\n'
    o2 = '{"kick_datetime":"2026-12-19_10:00:02.100","pid":"222","proc":"com.app.two","tag":"data_app_crash"}\n'
    (je / "unievent_info").write_text(_je_header("SN_U18") + o1 + o2, encoding="utf-8")
    (je / "001-2026-12-19_10-00-01.tar.gz").write_bytes(_tar_gz({"DUMPSYS_WINDOW": b"one"}))
    (je / "002-2026-12-19_10-00-02.tar.gz").write_bytes(_tar_gz({"DUMPSYS_WINDOW": b"two"}))
    dir_sigs = {"JE.103000004": "drwxrwxrwx 2 root root 3452 2026-12-19 10:00"}
    shell_fn, pull_fn = _build_device_shell_and_pull(device_uv, dir_sigs=dir_sigs)
    emitter = _RecordingEmitter()
    dle = _FlakyDleOnce(fail_on_call=2)
    rec = UnisocUniviewReconciler(
        signal_emitter=emitter,
        state_store=_MemStore(),
        serial="SN_U18",
        job_id=9024,
        host_id="host-66",
        local_root=tmp_path / "hdd",
        run_date_stamp="1219",
        plan_run_id=524,
        platform_collector=UnisocPlatformCollector(),
        device_log_client=dle,
        shell_fn=shell_fn,
        pull_fn=pull_fn,
        baseline_freeze_on_start=False,
        archive_settle_seconds=0.0,
    )

    assert rec.tick_once() == 0  # o1 成功；o2 enqueue 成功但 DLE 瞬断
    sig_t1 = rec._pending_signatures.get("JE.103000004")
    assert [e["extra"]["package_name"] for e in emitter.enqueued] == [
        "com.app.one", "com.app.two",
    ]
    assert len(dle.created) == 1

    (je / "003-2026-12-19_10-00-03.txt").write_text("signature change", encoding="utf-8")
    assert rec.tick_once() == 1
    sig_t2 = rec._pending_signatures.get("JE.103000004")
    assert sig_t2 and sig_t2 != sig_t1

    pkgs = [e["extra"]["package_name"] for e in emitter.enqueued]
    assert sorted(pkgs) == ["com.app.one", "com.app.two"]  # 未重复 enqueue
    seq_by_pkg: Dict[str, set] = {}
    for env in emitter.enqueued:
        seq_by_pkg.setdefault(env["extra"]["package_name"], set()).add(env["seq_no"])
    assert all(len(seqs) == 1 for seqs in seq_by_pkg.values())
    ids = [c["event_id"] for c in dle.created]
    assert len(ids) == 2 and len(set(ids)) == 2
    assert sorted(c["link_signal_seq_no"] for c in dle.created) == [1, 2]


class _SharedSeqEmitter(_RecordingEmitter):
    def __init__(self, shared: Dict[str, int]) -> None:
        super().__init__()
        self._shared = shared

    def prepare(self, **kwargs: Any):
        self._seq = int(self._shared.get("seq", 0))
        seq, env = super().prepare(**kwargs)
        self._shared["seq"] = int(seq)
        return seq, env


def test_mixed_pending_restart_with_signature_change_no_duplicate_emission(tmp_path: Path):
    """B-2②：混合 pending 期间重启 + 远端签名变化，已发射项不重复且总计 2 seq/2 DLE id。"""
    device_uv = tmp_path / "dev_uv"
    device_uv.mkdir()
    dir_sigs: Dict[str, str] = {}
    shell_fn, pull_fn = _build_device_shell_and_pull(device_uv, dir_sigs=dir_sigs)
    clock = [1000.0]
    store = _MemStore()
    shared_seq = {"seq": 0}
    dle = _RecordingDleClient()

    def _make(emitter: _RecordingEmitter) -> UnisocUniviewReconciler:
        return UnisocUniviewReconciler(
            signal_emitter=emitter,
            state_store=store,
            serial="SN_U19",
            job_id=9025,
            host_id="host-66",
            local_root=tmp_path / "hdd",
            run_date_stamp="1219",
            plan_run_id=525,
            platform_collector=UnisocPlatformCollector(),
            device_log_client=dle,
            shell_fn=shell_fn,
            pull_fn=pull_fn,
            baseline_freeze_on_start=True,
            monotonic_fn=lambda: clock[0],
        )

    emitter1 = _SharedSeqEmitter(shared_seq)
    rec1 = _make(emitter1)
    assert rec1.tick_once() == 0  # 空基线冻结

    je = device_uv / "JE.103000004"
    je.mkdir()
    o1 = '{"kick_datetime":"2026-12-19_10:01:00.100","pid":"1","proc":"com.app.one","tag":"data_app_crash"}\n'
    o2 = '{"kick_datetime":"2026-12-19_10:01:05.100","pid":"2","proc":"com.app.two","tag":"data_app_crash"}\n'
    (je / "unievent_info").write_text(_je_header("SN_U19") + o1 + o2, encoding="utf-8")
    (je / "001-2026-12-19_10-01-00.tar.gz").write_bytes(_tar_gz({"DUMPSYS_ACTIVITY": b"one"}))
    work2 = je / "002-2026-12-19_10-01-05"
    work2.mkdir()
    (work2 / "exp_main.txt").write_text("meta", encoding="utf-8")
    dir_sigs["JE.103000004"] = "drwxrwxrwx 2 root root 3452 2026-12-19 10:01"

    assert rec1.tick_once() == 1  # o1 发射；o2 写中 pending
    assert "JE.103000004" not in rec1._processed
    assert rec1._pending_settle
    assert len(dle.created) == 1
    assert len(emitter1.enqueued) == 1

    # 进程退出期间 o2 写完导致远端目录签名变化
    shutil.rmtree(work2)
    (je / "002-2026-12-19_10-01-05.tar.gz").write_bytes(
        _tar_gz({"DUMPSYS_ACTIVITY": b"two"}),
    )
    clock[0] = 1010.0
    emitter2 = _SharedSeqEmitter(shared_seq)
    rec2 = _make(emitter2)
    assert rec2.tick_once() == 0  # 重启首拍：加载基线检查点
    clock[0] = 1035.0
    assert rec2.tick_once() == 1  # 只补发 o2

    all_env = emitter1.enqueued + emitter2.enqueued
    assert [e["extra"]["package_name"] for e in all_env] == [
        "com.app.one", "com.app.two",
    ]
    assert sorted(e["seq_no"] for e in all_env) == [1, 2]
    assert len(dle.created) == 2
    assert len({c["event_id"] for c in dle.created}) == 2
    occ_dirs = sorted(
        p for p in (tmp_path / "hdd").rglob("JE.103000004-*") if p.is_dir()
    )
    assert len(occ_dirs) == 2


def test_final_sweep_timeout_then_stop_drains_local_pending_without_adb(tmp_path: Path):
    """B-3 / §4.1-9：final_sweep 超时 + stop 中断慢 shell 后，零 ADB 本地收口保 Count。"""
    device_uv = tmp_path / "dev_uv"
    je = device_uv / "JE.103000004"
    je.mkdir(parents=True)
    occ = '{"kick_datetime":"2026-12-19_10:05:00.100","pid":"5555","proc":"com.android.music","tag":"data_app_crash"}\n'
    (je / "unievent_info").write_text(_je_header("SN_U20") + occ, encoding="utf-8")
    dir_sigs = {"JE.103000004": "drwxrwxrwx 2 root root 3452 2026-12-19 10:05"}
    base_shell, pull_fn = _build_device_shell_and_pull(device_uv, dir_sigs=dir_sigs)
    shell_calls: List[str] = []
    local_sweep_calls: List[str] = []
    phase = {"local_sweep": False}
    state = {"slow": False, "entered": threading.Event()}
    holder: Dict[str, Any] = {}

    def slow_shell(cmd: str, timeout: int) -> Optional[str]:
        shell_calls.append(cmd)
        if phase["local_sweep"]:
            local_sweep_calls.append(cmd)
        rec = holder.get("rec")
        if state["slow"] and cmd.startswith("stat -c '%s %Y'"):
            state["entered"].set()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if rec is not None and rec._stop_evt.is_set():
                    return None
                time.sleep(0.01)
            return None
        if rec is not None and rec._stop_evt.is_set():
            return None
        return base_shell(cmd, timeout)

    emitter = _RecordingEmitter()
    dle = _RecordingDleClient()
    rec = UnisocUniviewReconciler(
        signal_emitter=emitter,
        state_store=_MemStore(),
        serial="SN_U20",
        job_id=9026,
        host_id="host-66",
        local_root=tmp_path / "hdd",
        run_date_stamp="1219",
        plan_run_id=526,
        platform_collector=UnisocPlatformCollector(),
        device_log_client=dle,
        shell_fn=slow_shell,
        pull_fn=pull_fn,
        baseline_freeze_on_start=False,
        archive_settle_seconds=20.0,
        baseline_interval_seconds=180.0,
    )
    holder["rec"] = rec
    orig_drain = rec._drain_pending_settle_local_only

    def wrapped_drain() -> None:
        phase["local_sweep"] = True
        try:
            orig_drain()
        finally:
            phase["local_sweep"] = False

    rec._drain_pending_settle_local_only = wrapped_drain  # type: ignore[method-assign]

    assert rec.tick_once() == 0
    assert rec._pending_settle
    assert dle.created == []

    state["slow"] = True
    rec._stop_evt.clear()
    rec._thread = threading.Thread(
        target=rec._run, name="unisoc-exit-settle-test", daemon=True,
    )
    rec._started = True
    rec._thread.start()
    try:
        assert state["entered"].wait(timeout=3.0), "thread did not enter slow shell probe"

        t0 = time.monotonic()
        ok_sweep = rec.request_final_sweep(timeout=0.2)
        dt_sweep = time.monotonic() - t0
        assert ok_sweep is False
        assert dt_sweep < 1.0

        t1 = time.monotonic()
        rec.stop(timeout=1.0)
        dt_stop = time.monotonic() - t1
        assert dt_stop < 1.0
        rec._thread.join(timeout=2.0)
        assert not rec._thread.is_alive()
    finally:
        state["slow"] = False
        rec._stop_evt.set()
        rec._thread.join(timeout=1.0)

    assert len(dle.created) == 1
    assert rec._pending_settle == {}
    assert rec._final_sweep_done.is_set()
    assert len(emitter.enqueued) == 1
    assert local_sweep_calls == []
    assert shell_calls  # 慢探测确实发生，收口阶段零新增


def test_not_reportable_early_return_clears_pending_settle(tmp_path: Path):
    """B-6：目录变为 NOT_REPORTABLE 提前返回时同步清理残留 pending 条目。"""
    device_uv = tmp_path / "dev_uv"
    je = device_uv / "JE.103000004"
    je.mkdir(parents=True)
    occ = '{"kick_datetime":"2026-12-19_10:05:00.100","pid":"5555","proc":"com.android.music","tag":"data_app_crash"}\n'
    (je / "unievent_info").write_text(_je_header("SN_U21") + occ, encoding="utf-8")
    work = je / "001-2026-12-19_10-05-00"
    work.mkdir()
    (work / "exp_main.txt").write_text("meta", encoding="utf-8")
    dir_sigs = {"JE.103000004": "drwxrwxrwx 2 root root 3452 2026-12-19 10:05"}
    shell_fn, pull_fn = _build_device_shell_and_pull(device_uv, dir_sigs=dir_sigs)
    rec = UnisocUniviewReconciler(
        signal_emitter=_RecordingEmitter(),
        state_store=_MemStore(),
        serial="SN_U21",
        job_id=9027,
        host_id="host-66",
        local_root=tmp_path / "hdd",
        run_date_stamp="1219",
        plan_run_id=527,
        platform_collector=UnisocPlatformCollector(),
        device_log_client=_RecordingDleClient(),
        shell_fn=shell_fn,
        pull_fn=pull_fn,
        baseline_freeze_on_start=False,
        archive_settle_seconds=20.0,
        monotonic_fn=lambda: 1000.0,
    )

    assert rec.tick_once() == 0
    assert rec._pending_settle

    # 远端 unievent_info 被清空 => parse_metadata 抛 CollectorError → NOT_REPORTABLE
    (je / "unievent_info").write_text("", encoding="utf-8")
    assert rec.tick_once() == 0
    assert rec._pending_settle == {}


def test_intent_hash_reuse_rejects_other_job(tmp_path: Path):
    """B-2：哈希意图按 (intent_name, job_id) 复用，不得串用其他 Job 的残留意图。"""
    import hashlib

    from backend.agent.aee.emit_intent import intent_state_key

    device_uv = tmp_path / "dev_uv"
    je = device_uv / "JE.103000004"
    je.mkdir(parents=True)
    o1 = '{"kick_datetime":"2026-12-19_10:00:01.100","pid":"111","proc":"com.app.one","tag":"data_app_crash"}'
    (je / "unievent_info").write_text(_je_header("SN_U22") + o1 + "\n", encoding="utf-8")
    (je / "001-2026-12-19_10-00-01.tar.gz").write_bytes(_tar_gz({"DUMPSYS_WINDOW": b"one"}))
    dir_sigs = {"JE.103000004": "drwxrwxrwx 2 root root 3452 2026-12-19 10:00"}
    shell_fn, pull_fn = _build_device_shell_and_pull(device_uv, dir_sigs=dir_sigs)
    store = _MemStore()
    emitter = _RecordingEmitter()
    dle = _RecordingDleClient()
    rec = UnisocUniviewReconciler(
        signal_emitter=emitter,
        state_store=store,
        serial="SN_U22",
        job_id=9030,
        host_id="host-66",
        local_root=tmp_path / "hdd",
        run_date_stamp="1219",
        plan_run_id=530,
        platform_collector=UnisocPlatformCollector(),
        device_log_client=dle,
        shell_fn=shell_fn,
        pull_fn=pull_fn,
        baseline_freeze_on_start=False,
        archive_settle_seconds=0.0,
    )
    intent_name = f"JE.103000004#{hashlib.sha256(o1.encode('utf-8')).hexdigest()}"
    old_record = {
        "signature": "old-sig",
        "seq_no": 99,
        "envelope": {"seq_no": 99, "job_id": 111, "extra": {"package_name": "com.old"}},
        "detected_at": "2026-12-19T10:00:00+00:00",
        "dle_event_id": "old-dle-id",
        "local_path": str(tmp_path / "old_occ_dir"),
        "dle_params": {"job_id": 111},
    }
    store.set_state(
        intent_state_key(rec._state_key()),
        json.dumps({intent_name: old_record}),
    )

    assert rec.tick_once() == 1
    assert [e["seq_no"] for e in emitter.enqueued] == [1]
    assert len(dle.created) == 1
    assert dle.created[0]["event_id"] != "old-dle-id"


class _FailingKeyStore(_MemStore):
    def __init__(self) -> None:
        super().__init__()
        self.fail_keys: set[str] = set()

    def set_state(self, key: str, value: str) -> None:
        if key in self.fail_keys:
            raise RuntimeError("injected set_state failure")
        super().set_state(key, value)


def _setup_partial_emission_dir(device_uv: Path) -> Path:
    je = device_uv / "JE.103000004"
    je.mkdir(parents=True)
    o1 = '{"kick_datetime":"2026-12-19_10:00:01.100","pid":"111","proc":"com.app.one","tag":"data_app_crash"}\n'
    o2 = '{"kick_datetime":"2026-12-19_10:00:02.100","pid":"222","proc":"com.app.two","tag":"data_app_crash"}\n'
    (je / "unievent_info").write_text(_je_header("SN_U23") + o1 + o2, encoding="utf-8")
    (je / "001-2026-12-19_10-00-01.tar.gz").write_bytes(_tar_gz({"DUMPSYS_ACTIVITY": b"one"}))
    work2 = je / "002-2026-12-19_10-00-02"
    work2.mkdir()
    (work2 / "DUMPSYS_ACTIVITY").write_text("partial", encoding="utf-8")
    return je


def test_pending_partial_emission_legacy_restart_keeps_intent(tmp_path: Path):
    """反例 1：baseline_freeze_on_start=False + settle>0，检查点 no-op 不得误删已发射项 intent。"""
    import hashlib

    from backend.agent.aee.emit_intent import intent_state_key

    device_uv = tmp_path / "dev_uv"
    device_uv.mkdir()
    store = _MemStore()
    shared_seq = {"seq": 0}
    dle = _RecordingDleClient()
    clock = [1000.0]

    def _make(emitter: _RecordingEmitter) -> UnisocUniviewReconciler:
        return UnisocUniviewReconciler(
            signal_emitter=emitter,
            state_store=store,
            serial="SN_U23",
            job_id=9031,
            host_id="host-66",
            local_root=tmp_path / "hdd",
            run_date_stamp="1219",
            plan_run_id=531,
            platform_collector=UnisocPlatformCollector(),
            device_log_client=dle,
            shell_fn=shell_fn,
            pull_fn=pull_fn,
            baseline_freeze_on_start=False,
            archive_settle_seconds=20.0,
            monotonic_fn=lambda: clock[0],
        )

    je = _setup_partial_emission_dir(device_uv)
    dir_sigs = {"JE.103000004": "drwxrwxrwx 2 root root 3452 2026-12-19 10:00"}
    shell_fn, pull_fn = _build_device_shell_and_pull(device_uv, dir_sigs=dir_sigs)
    emitter1 = _SharedSeqEmitter(shared_seq)
    rec1 = _make(emitter1)

    assert rec1.tick_once() == 1  # o1 发射，o2 无后缀目录 pending
    o1 = '{"kick_datetime":"2026-12-19_10:00:01.100","pid":"111","proc":"com.app.one","tag":"data_app_crash"}'
    intent_name = f"JE.103000004#{hashlib.sha256(o1.encode('utf-8')).hexdigest()}"
    intents = json.loads(store.get_state(intent_state_key(rec1._state_key()), "{}"))
    assert intent_name in intents, "legacy 模式检查点 no-op 时误删已发射项 intent"
    orig_event_id = intents[intent_name]["dle_event_id"]
    assert [e["seq_no"] for e in emitter1.enqueued] == [1]
    assert len(dle.created) == 1
    assert "JE.103000004" not in rec1._processed

    clock[0] = 1005.0
    emitter2 = _SharedSeqEmitter(shared_seq)
    rec2 = _make(emitter2)
    assert rec2.tick_once() == 1  # 重启后 o1 幂等重放（o2 仍 pending）
    all_env = emitter1.enqueued + emitter2.enqueued
    assert [e["seq_no"] for e in all_env] == [1]  # 无新 seq_no
    assert [e["seq_no"] for e in emitter2.enqueued] == []
    assert len({c["event_id"] for c in dle.created}) == 1
    assert dle.created[-1]["event_id"] == orig_event_id
    assert dle.created[-1]["link_signal_seq_no"] == 1
    assert je.is_dir()


def test_pending_checkpoint_save_failure_keeps_intent_and_reuses_identity(tmp_path: Path):
    """反例 2：baseline 检查点写失败时保留已发射项 intent，重启复用原 seq_no/dle_event_id。"""
    import hashlib

    from backend.agent.aee.emit_intent import intent_state_key

    device_uv = tmp_path / "dev_uv"
    device_uv.mkdir()
    store = _FailingKeyStore()
    shared_seq = {"seq": 0}
    dle = _RecordingDleClient()
    clock = [1000.0]
    dir_sigs: Dict[str, str] = {}
    shell_fn, pull_fn = _build_device_shell_and_pull(device_uv, dir_sigs=dir_sigs)

    def _make(emitter: _RecordingEmitter) -> UnisocUniviewReconciler:
        return UnisocUniviewReconciler(
            signal_emitter=emitter,
            state_store=store,
            serial="SN_U23",
            job_id=9032,
            host_id="host-66",
            local_root=tmp_path / "hdd",
            run_date_stamp="1219",
            plan_run_id=532,
            platform_collector=UnisocPlatformCollector(),
            device_log_client=dle,
            shell_fn=shell_fn,
            pull_fn=pull_fn,
            baseline_freeze_on_start=True,
            archive_settle_seconds=20.0,
            monotonic_fn=lambda: clock[0],
        )

    emitter1 = _SharedSeqEmitter(shared_seq)
    rec1 = _make(emitter1)
    assert rec1.tick_once() == 0  # 空基线冻结

    _setup_partial_emission_dir(device_uv)
    dir_sigs["JE.103000004"] = "drwxrwxrwx 2 root root 3452 2026-12-19 10:00"
    baseline_key = rec1._job_baseline_state_key()
    store.fail_keys.add(baseline_key)
    assert rec1.tick_once() == 1  # o1 发射，o2 pending；baseline 检查点写失败

    o1 = '{"kick_datetime":"2026-12-19_10:00:01.100","pid":"111","proc":"com.app.one","tag":"data_app_crash"}'
    intent_name = f"JE.103000004#{hashlib.sha256(o1.encode('utf-8')).hexdigest()}"
    intents = json.loads(store.get_state(intent_state_key(rec1._state_key()), "{}"))
    assert intent_name in intents, "检查点写失败时误删已发射项 intent"
    orig_event_id = intents[intent_name]["dle_event_id"]
    assert [e["seq_no"] for e in emitter1.enqueued] == [1]
    assert len(dle.created) == 1
    store.fail_keys.discard(baseline_key)

    clock[0] = 1010.0
    emitter2 = _SharedSeqEmitter(shared_seq)
    rec2 = _make(emitter2)
    rec2._load_processed_state()
    rec2._load_job_baseline_state()
    assert rec2.tick_once() == 1
    all_env = emitter1.enqueued + emitter2.enqueued
    assert [e["seq_no"] for e in all_env] == [1]
    assert [e["seq_no"] for e in emitter2.enqueued] == []
    assert len({c["event_id"] for c in dle.created}) == 1
    assert dle.created[-1]["event_id"] == orig_event_id
    assert dle.created[-1]["link_signal_seq_no"] == 1
    occ_dirs = [p for p in (tmp_path / "hdd").rglob("JE.103000004-*") if p.is_dir()]
    assert len(occ_dirs) == 1


def test_drain_local_only_persistence_failure_keeps_intent(tmp_path: Path):
    """B-3 同族：本地收口时 baseline/processed 皆落盘失败，严禁删除已发射项 intent。"""
    import hashlib

    from backend.agent.aee.emit_intent import intent_state_key

    device_uv = tmp_path / "dev_uv"
    device_uv.mkdir()
    dir_sigs: Dict[str, str] = {}
    shell_fn, pull_fn = _build_device_shell_and_pull(device_uv, dir_sigs=dir_sigs)
    store = _FailingKeyStore()
    emitter = _RecordingEmitter()
    dle = _RecordingDleClient()
    clock = [1000.0]
    rec = UnisocUniviewReconciler(
        signal_emitter=emitter,
        state_store=store,
        serial="SN_U24",
        job_id=9033,
        host_id="host-66",
        local_root=tmp_path / "hdd",
        run_date_stamp="1219",
        plan_run_id=533,
        platform_collector=UnisocPlatformCollector(),
        device_log_client=dle,
        shell_fn=shell_fn,
        pull_fn=pull_fn,
        baseline_freeze_on_start=True,
        archive_settle_seconds=20.0,
        monotonic_fn=lambda: clock[0],
    )
    assert rec.tick_once() == 0  # 空基线冻结

    je = device_uv / "JE.103000004"
    je.mkdir()
    o1 = '{"kick_datetime":"2026-12-19_10:00:01.100","pid":"111","proc":"com.app.one","tag":"data_app_crash"}'
    (je / "unievent_info").write_text(_je_header("SN_U24") + o1 + "\n", encoding="utf-8")
    dir_sigs["JE.103000004"] = "drwxrwxrwx 2 root root 3452 2026-12-19 10:00"
    assert rec.tick_once() == 0  # 写中暂缓
    assert rec._pending_settle

    store.fail_keys.update({
        rec._job_baseline_state_key(),
        rec._state_key(),
    })
    rec._drain_pending_settle_local_only()
    assert len(dle.created) == 1
    assert rec._pending_settle == {}
    intent_name = f"JE.103000004#{hashlib.sha256(o1.encode('utf-8')).hexdigest()}"
    intents = json.loads(store.get_state(intent_state_key(rec._state_key()), "{}"))
    assert intent_name in intents, "收口持久化失败时误删 intent"
