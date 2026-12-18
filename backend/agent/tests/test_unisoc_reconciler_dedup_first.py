"""ADR-0062 D2.5 / §11 场景 16：展锐不可变单次发生采集、基线冻结、ylog 切片与健康状态测试。"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.agent.aee.collectors.unisoc import UnisocPlatformCollector
from backend.agent.aee.unisoc_reconciler import (
    MAX_YLOG_SEGMENT_BYTES,
    UnisocUniviewReconciler,
    read_unisoc_collection_health,
)
from backend.agent.contracts.evidence import (
    UNISOC_EVENT_META_FILENAME,
    evidence_complete,
    unisoc_event_evidence,
)
from backend.agent.device_platform import PLATFORM_UNISOC
from backend.agent.job_session import JobSession, JobSessionSummary
from backend.agent.watcher.policy import WatcherPolicy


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
        return None

    def pull_fn(remote: str, local: str, _timeout: int) -> bool:
        if pulls_log is not None:
            pulls_log.append(remote)
        if remote.startswith("/data/ylog/uniview_exception/"):
            rel = remote.split("/data/ylog/uniview_exception/", 1)[1]
            src = device_uniview / rel
        elif remote.startswith("/data/ylog/ap/") and ylog_ap_dir is not None:
            src = ylog_ap_dir / Path(remote).name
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
    (anr / "001-1970-01-01_00-01-00.tar.gz").write_bytes(b"old-tar-payload")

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
    (anr / "002-1970-01-01_00-05-00.tar.gz").write_bytes(b"new-tar-payload")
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
    (a_dir / "001-2026-12-18_10-00-01.tar.gz").write_bytes(b"tar-1")
    (a_dir / "002-2026-12-18_10-00-01.tar.gz").write_bytes(b"tar-2")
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
