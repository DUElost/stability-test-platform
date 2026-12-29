"""#1043 — UNISOC realtime chain: producer + UNIVIEW emit + state API."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import patch

from backend.agent.aee.collectors.unisoc import UnisocPlatformCollector
from backend.agent.aee.unisoc_reconciler import UnisocUniviewReconciler
from backend.agent.registry.local_db import LocalDB
from backend.agent.watcher.emitter import SignalEmitter

def _ls_l(names, *, sig="drwxrwxrwx 2 root root 3452 2026-09-14 22:49"):
    """#2010：把名字列表渲染成 `ls -l` 形状（size+mtime 即签名），供 shell_fn 桩使用。"""
    listing = "".join(f"{sig} {n}\n" for n in names)
    return listing + "__STP_RC__:0\n"


def _real_unievent_info(*, event_id: str, event_name: str, proc: str, kick: str, tag: str) -> str:
    """#2083：真机形状夹具——A 设备头 + B 元数据行 + C 发生行（JSONL）。"""
    return "\n".join([
        json.dumps({"sn": "UNI-1", "software_version": "MyOS16.0.1_Z2581_GEN_AF",
                    "soc_model": "UMS9230E", "event_count": "1"}, ensure_ascii=False),
        json.dumps({"event_id": event_id, "event_type": "FAULT",
                    "event_level": "GENERAL", "event_name": event_name},
                   ensure_ascii=False),
        json.dumps({"kick_datetime": kick, "pid": "1234", "proc": proc, "tag": tag},
                   ensure_ascii=False),
    ])




class _RecordingEmitter:
    """#2040：按真实 SignalEmitter 形状实现 prepare/enqueue（unisoc 路已改为
    「先持久化 keys、后做效果」——emit() 只是两者的便捷组合）。"""

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []
        self.enqueued: List[Dict[str, Any]] = []
        self._seq = 0

    def prepare(
        self,
        *,
        category: str,
        source: str,
        path_on_device: str,
        detected_at=None,
        artifact_uri=None,
        extra=None,
        **_ignored: Any,
    ):
        self._seq += 1
        self.calls.append({
            "category": category,
            "source": source,
            "path_on_device": path_on_device,
            "detected_at": detected_at,
            "artifact_uri": artifact_uri,
            "extra": extra,
        })
        envelope: Dict[str, Any] = {
            "job_id": 42,
            "seq_no": self._seq,
            "category": category,
            "source": source,
            "path_on_device": path_on_device,
            "detected_at": detected_at.isoformat() if detected_at else None,
        }
        if artifact_uri is not None:
            envelope["artifact_uri"] = artifact_uri
        if extra is not None:
            envelope["extra"] = extra
        return self._seq, envelope

    def enqueue(self, seq_no: int, envelope: Dict[str, Any]) -> int:
        self.enqueued.append({"seq_no": int(seq_no), "envelope": dict(envelope)})
        return int(seq_no)

    def emit(self, **kwargs) -> int:
        seq_no, envelope = self.prepare(**kwargs)
        self.enqueue(seq_no, envelope)
        return seq_no


class _MemStore:
    def __init__(self) -> None:
        self._data: Dict[str, str] = {}

    def get_state(self, key: str, default: str = "") -> str:
        return self._data.get(key, default)

    def set_state(self, key: str, value: str) -> None:
        self._data[key] = value


class _FakeDleClient:
    def __init__(self) -> None:
        self.created: List[Dict[str, Any]] = []

    def create_local_event(self, **kwargs) -> None:
        self.created.append(dict(kwargs))

    @staticmethod
    def dir_size_bytes(path: Path) -> int:
        total = 0
        for p in path.rglob("*"):
            if p.is_file():
                total += p.stat().st_size
        return total


def _make_reconciler(
    tmp_path: Path,
    *,
    emitter=None,
    store=None,
    shell_fn=None,
    pull_fn=None,
    device_log_client=None,
    collector=None,
) -> UnisocUniviewReconciler:
    return UnisocUniviewReconciler(
        signal_emitter=emitter or _RecordingEmitter(),
        state_store=store if store is not None else _MemStore(),
        serial="UNI-1",
        job_id=42,
        host_id="host-u",
        local_root=tmp_path / "aee_local",
        run_date_stamp="0908",
        baseline_interval_seconds=3600,
        platform_collector=collector or UnisocPlatformCollector(),
        device_log_client=device_log_client,
        shell_fn=shell_fn or (lambda *_a, **_k: None),
        pull_fn=pull_fn or (lambda *_a, **_k: False),
        plan_run_id=7,
    )


def test_tick_once_emits_uniview_and_creates_dle(tmp_path):
    """Pre-seeded local event → real collector + emit UNIVIEW + DLE."""
    emitter = _RecordingEmitter()
    dle = _FakeDleClient()
    r = _make_reconciler(tmp_path, emitter=emitter, device_log_client=dle)
    root = tmp_path / "aee_local" / "uniview_watcher" / "0908" / "UNI-1"
    ev = root / "evt_ke_1"
    ev.mkdir(parents=True)
    (ev / "unievent_info").write_text(
        _real_unievent_info(event_id="103000099", event_name="KE",
                            proc="sys", kick="2026-09-08_06:59:12.031",
                            tag="system_app_crash"),
        encoding="utf-8",
    )

    assert r.tick_once() == 1
    assert len(emitter.calls) == 1
    assert emitter.calls[0]["category"] == "UNIVIEW"
    assert emitter.calls[0]["source"] == "reconciler"
    assert len(dle.created) == 1
    assert dle.created[0]["event_type"] == "UNIVIEW"
    assert dle.created[0]["event_subtype"] == "KE"

    # Idempotent: processed state persists via get_state/set_state
    assert r.tick_once() == 0


def test_same_dir_with_new_content_is_repulled_and_reemitted(tmp_path):
    """#2010：展锐复用同一 event_id 目录追加新异常（真机已确认）。

    目录名不变、内容签名（size+mtime）变化 → 必须重拉并**再次发射**；
    签名不变 → 不得重拉重发（本用例第 2 拍即反例）。
    """
    emitter = _RecordingEmitter()
    device_root = tmp_path / "device" / "uniview_exception"
    remote_ev = device_root / "JE.103000004"
    remote_ev.mkdir(parents=True)
    (remote_ev / "unievent_info").write_text(
        _real_unievent_info(event_id="103000004", event_name="Java Crash",
                            proc="com.android.camera2",
                            kick="2026-09-08_06:59:12.031",
                            tag="system_app_crash"),
        encoding="utf-8",
    )
    sig = {"v": "drwxrwxrwx 2 root root 3452 2026-09-08 06:59"}

    def shell_fn(cmd: str, _t: int):
        if cmd.startswith("ls -l /data/ylog/uniview_exception"):
            return f"{sig['v']} JE.103000004\n__STP_RC__:0\n"
        if cmd.startswith("ls -l /data/"):
            return "__STP_RC__:2\n"
        if "unievent_info" in cmd:
            return "unievent_info\n"
        return None

    pulls: List[str] = []

    def pull_fn(remote: str, local: str, _t: int) -> bool:
        pulls.append(remote)
        dest = Path(local) / Path(remote).name
        dest.mkdir(parents=True, exist_ok=True)
        shutil.copytree(remote_ev, dest, dirs_exist_ok=True)
        return True

    r = _make_reconciler(tmp_path, emitter=emitter, shell_fn=shell_fn, pull_fn=pull_fn)
    assert r.tick_once() == 1   # 首拍：从未处理 → 拉取 + 发射
    first_pulls = len(pulls)
    assert r.tick_once() == 0   # 签名未变 → 不重拉、不重发（反例）
    assert len(pulls) == first_pulls, "签名未变却重拉"
    # 设备侧同目录被追加新异常（签名随之变化）
    (remote_ev / "unievent_info").write_text(
        _real_unievent_info(event_id="103000004", event_name="Java Crash",
                            proc="com.android.camera2",
                            kick="2026-09-14_22:49:03.117",
                            tag="system_app_crash"),
        encoding="utf-8",
    )
    sig["v"] = "drwxrwxrwx 2 root root 4180 2026-09-14 22:49"
    assert r.tick_once() == 1   # 签名变化 → 重拉 + 重发
    assert len(pulls) == first_pulls + 1, "签名变化却没有重拉"
    assert len(emitter.calls) == 2


def test_tick_once_pulls_device_events_then_emits(tmp_path):
    """Fake adb listing + pull populates local tree then emits (#1043 producer)."""
    device_root = tmp_path / "device" / "uniview"
    remote_ev = device_root / "remote_evt"
    remote_ev.mkdir(parents=True)
    (remote_ev / "unievent_info").write_text(
        _real_unievent_info(event_id="103000003", event_name="NE",
                            proc="app", kick="2026-09-07_01:36:44.329",
                            tag="native_crash"),
        encoding="utf-8",
    )

    def shell_fn(cmd: str, _timeout: int) -> Optional[str]:
        if cmd.startswith("ls -l /data/ylog/uniview_exception"):
            return _ls_l(["remote_evt"])
        if cmd.startswith("ls -l /data/vendor/uniview"):
            return "__STP_RC__:2\n"
        if "unievent_info" in cmd and "remote_evt" in cmd:
            return "unievent_info\n"
        return None

    def pull_fn(remote: str, local: str, _timeout: int) -> bool:
        assert remote.endswith("/remote_evt")
        dest = Path(local) / "remote_evt"
        dest.mkdir(parents=True, exist_ok=True)
        shutil.copytree(remote_ev, dest, dirs_exist_ok=True)
        return True

    emitter = _RecordingEmitter()
    r = _make_reconciler(
        tmp_path, emitter=emitter, shell_fn=shell_fn, pull_fn=pull_fn,
    )
    assert r.tick_once() == 1
    local = (
        tmp_path / "aee_local" / "uniview_watcher" / "0908" / "UNI-1" / "remote_evt"
        / "unievent_info"
    )
    assert local.is_file()
    assert emitter.calls[0]["category"] == "UNIVIEW"
    assert emitter.calls[0]["extra"]["event_subtype"] == "NE"


def test_real_signal_emitter_accepts_uniview_category(tmp_path):
    """Contract + SignalEmitter path accepts category=UNIVIEW (#1043 / #806)."""
    db = LocalDB()
    db.initialize(str(tmp_path / "agent.db"))
    try:
        emitter = SignalEmitter(
            local_db=db,
            job_id=9,
            host_id="h",
            device_serial="S",
            fencing_token="9:1",
            agent_instance_id="agent-test",
        )
        seq = emitter.emit(
            category="UNIVIEW",
            source="reconciler",
            path_on_device="evt1",
            artifact_uri="/tmp/evt1",
            extra={"event_type": "UNIVIEW"},
        )
        assert seq == 1
        rows = db.get_pending_log_signals()
        assert rows[0]["envelope"]["category"] == "UNIVIEW"
    finally:
        db.close()


def test_processed_state_uses_get_set_state(tmp_path):
    store = _MemStore()
    emitter = _RecordingEmitter()
    r = _make_reconciler(tmp_path, emitter=emitter, store=store)
    root = tmp_path / "aee_local" / "uniview_watcher" / "0908" / "UNI-1"
    ev = root / "e1"
    ev.mkdir(parents=True)
    (ev / "unievent_info").write_text(
        _real_unievent_info(event_id="103000005", event_name="ANR",
                            proc="com.android.nfc",
                            kick="2026-08-15_09:31:40.477",
                            tag="system_app_anr"),
        encoding="utf-8",
    )
    assert r.tick_once() == 1
    key = r._state_key()
    assert key in store._data
    assert "e1" in json.loads(store._data[key])

    r2 = _make_reconciler(tmp_path, emitter=_RecordingEmitter(), store=store)
    r2._load_processed_state()
    assert "e1" in r2._processed


def test_emit_aee_ts_is_device_timestamp_not_subtype(tmp_path):
    """#785: aee_ts 必须是设备时间戳原文，不得塞 event_subtype。"""
    emitter = _RecordingEmitter()
    r = _make_reconciler(tmp_path, emitter=emitter)
    root = tmp_path / "aee_local" / "uniview_watcher" / "0908" / "UNI-1"
    ev = root / "evt_ts"
    ev.mkdir(parents=True)
    (ev / "unievent_info").write_text(
        json.dumps({
            "event_name": "KE",
            "package_name": "sys",
            "timestamp": "2026-09-01 12:34:56",
        }),
        encoding="utf-8",
    )
    assert r.tick_once() == 1
    extra = emitter.calls[0]["extra"]
    assert extra["event_subtype"] == "KE"
    assert extra["aee_ts"] == "2026-09-01 12:34:56"
    assert extra["aee_ts"] != extra["event_subtype"]
    # 无时区原文时 to_utc 可为 None（与 MTK 口径一致）


class TestProcessedPrune:
    """#767：_processed 只增不减 → 状态存储线性膨胀。

    裁剪语义：名字「连续 N 拍不在设备列表且不在当前本地树」才移除——
    设备仍存留的事件不会被重拉重发，本地树内事件仍被重扫去重；设备列表
    失败（None）当拍不裁剪且清零滞回。state key/JSON 格式不变，存量全量
    集随列表恢复自然收敛。
    """

    def _seed_store(self, names, serial_key: str = "watcher:unisoc:UNI-1:processed_event_dirs"):
        store = _MemStore()
        store.set_state(serial_key, json.dumps(sorted(names)))
        return store

    def _device_shell(self, names):
        """返回 shell_fn：两个 root 都列出 names（或 None=失败）。"""
        listing = _ls_l(names)
        return lambda cmd, _t: (
            listing if cmd.startswith("ls -l /data/") else None
        )

    def test_stale_name_pruned_after_streak_live_kept(self, tmp_path, monkeypatch):
        monkeypatch.setenv("STP_WATCHER_UNISOC_PROCESSED_PRUNE_AFTER_TICKS", "2")
        store = self._seed_store(["live1", "stale1", "stale2"])
        r = _make_reconciler(
            tmp_path, store=store, shell_fn=self._device_shell(["live1"]),
        )
        r._load_processed_state()
        assert r.tick_once() == 0  # 滞回第 1 拍：不裁剪
        assert set(r._processed) == {"live1", "stale1", "stale2"}
        assert r.tick_once() == 0  # 滞回第 2 拍：stale 裁剪
        assert set(r._processed) == {"live1"}
        assert list(json.loads(store._data[r._state_key()])) == ["live1"]

    def test_local_tree_name_kept_even_if_absent_from_device(self, tmp_path, monkeypatch):
        monkeypatch.setenv("STP_WATCHER_UNISOC_PROCESSED_PRUNE_AFTER_TICKS", "1")
        store = self._seed_store(["loc1", "gone1"])
        r = _make_reconciler(
            tmp_path, store=store, shell_fn=self._device_shell([]),
        )
        r._load_processed_state()
        # loc1 在当前 stamp 本地树（设备已清理但本地未滚动）：仍须去重
        root = tmp_path / "aee_local" / "uniview_watcher" / "0908" / "UNI-1"
        ev = root / "loc1"
        ev.mkdir(parents=True)
        (ev / "unievent_info").write_text("{}", encoding="utf-8")
        r.tick_once()
        assert set(r._processed) == {"loc1"}

    def test_cap_eviction_never_drops_names_still_present(self, tmp_path, monkeypatch):
        """#2060：上限驱逐不得把仍在场（设备列表/本地树）的条目踢出去。

        原实现只按滞回计数排序取前 overflow 个，未排除在场名字 → 设备事件目录数
        超过上限时，在场条目被驱逐，而 emit 循环唯一的去重就是本集合成员判定
        （`_sync_device_events_to_local` 对已同步目录不再重拉、也不把名字加回来）
        → 稳态下每拍以新 seq_no 重复 emit。
        """
        monkeypatch.setenv("STP_WATCHER_UNISOC_PROCESSED_PRUNE_AFTER_TICKS", "99")
        monkeypatch.setenv("STP_WATCHER_UNISOC_PROCESSED_MAX_ENTRIES", "2")
        store = self._seed_store(["live1", "live2", "live3"])
        r = _make_reconciler(
            tmp_path, store=store,
            shell_fn=self._device_shell(["live1", "live2", "live3"]),
        )
        r._load_processed_state()
        r.tick_once()
        assert set(r._processed) == {"live1", "live2", "live3"}, (
            "在场条目被上限驱逐 → 下一拍会以新 seq_no 重发（稳态重复 emit）"
        )

    def test_cap_eviction_still_drops_absent_entries(self, tmp_path, monkeypatch):
        """上限仍是防膨胀的最后防线：不在场的条目照常驱逐（行为不变）。"""
        monkeypatch.setenv("STP_WATCHER_UNISOC_PROCESSED_PRUNE_AFTER_TICKS", "99")
        monkeypatch.setenv("STP_WATCHER_UNISOC_PROCESSED_MAX_ENTRIES", "2")
        store = self._seed_store(["live1", "gone1", "gone2"])
        r = _make_reconciler(
            tmp_path, store=store, shell_fn=self._device_shell(["live1"]),
        )
        r._load_processed_state()
        r.tick_once()
        # 上限只要求「不超过」：本次 overflow=1，故驱逐 1 条不在场的、保留在场的那条
        assert "live1" in r._processed, "在场条目必须保留"
        assert len(r._processed) == 2
        assert len({"gone1", "gone2"} & set(r._processed)) == 1

    def test_listing_failure_suspends_prune_and_resets_streak(self, tmp_path, monkeypatch):
        monkeypatch.setenv("STP_WATCHER_UNISOC_PROCESSED_PRUNE_AFTER_TICKS", "1")
        store = self._seed_store(["stale1"])
        r = _make_reconciler(
            tmp_path, store=store, shell_fn=lambda *_a, **_k: None,
        )
        r._load_processed_state()
        r.tick_once()
        assert set(r._processed) == {"stale1"}  # 列表失败：不裁剪
        assert r._absent_streak == {}     # 滞回清零

    def test_missing_root_is_authoritative_empty(self, tmp_path, monkeypatch):
        """#1820：两 root 均 rc!=0 是权威空列表——裁剪照常收敛，不再永久挂起。"""
        monkeypatch.setenv("STP_WATCHER_UNISOC_PROCESSED_PRUNE_AFTER_TICKS", "1")
        store = self._seed_store(["stale1", "stale2"])

        def shell_fn(cmd: str, _t: int):
            return (
                "__STP_RC__:2\n" if cmd.startswith("ls -l /data/") else None
            )

        r = _make_reconciler(tmp_path, store=store, shell_fn=shell_fn)
        r._load_processed_state()
        r.tick_once()
        assert set(r._processed) == set()

    def test_missing_marker_treated_as_incomplete(self, tmp_path, monkeypatch):
        """#1820：rc 标记缺失（异常输出/旧桩）保守视为不完整——不裁剪。"""
        monkeypatch.setenv("STP_WATCHER_UNISOC_PROCESSED_PRUNE_AFTER_TICKS", "1")
        store = self._seed_store(["stale1", "live1"])

        def shell_fn(cmd: str, _t: int):
            # 无 __STP_RC__: 标记——模拟异常输出/旧桩
            if cmd.startswith("ls -l /data/"):
                return "live1\n"
            return None

        r = _make_reconciler(tmp_path, store=store, shell_fn=shell_fn)
        r._load_processed_state()
        r.tick_once()
        assert set(r._processed) == {"stale1", "live1"}

    def test_legacy_huge_set_converges_to_device_listing(self, tmp_path, monkeypatch):
        monkeypatch.setenv("STP_WATCHER_UNISOC_PROCESSED_PRUNE_AFTER_TICKS", "2")
        legacy = {f"evt_{i:05d}" for i in range(1000)} | {"live_a", "live_b"}
        store = self._seed_store(legacy)
        r = _make_reconciler(
            tmp_path, store=store, shell_fn=self._device_shell(["live_a", "live_b"]),
        )
        r._load_processed_state()
        r.tick_once()
        r.tick_once()
        assert set(r._processed) == {"live_a", "live_b"}
        assert len(list(json.loads(store._data[r._state_key()]))) == 2

    def test_pruned_name_not_repulled(self, tmp_path, monkeypatch):
        monkeypatch.setenv("STP_WATCHER_UNISOC_PROCESSED_PRUNE_AFTER_TICKS", "1")
        store = self._seed_store(["stale1", "fresh1"])
        pulls: List[str] = []

        def pull_fn(remote: str, _local: str, _t: int) -> bool:
            pulls.append(remote)
            return False

        def shell_fn(cmd: str, _t: int):
            if cmd.startswith("ls -l /data/"):
                return _ls_l(["fresh1"])
            if "unievent_info" in cmd:
                return "unievent_info\n"
            return None

        r = _make_reconciler(
            tmp_path, store=store, shell_fn=shell_fn, pull_fn=pull_fn,
        )
        r._load_processed_state()
        r.tick_once()
        assert not any("stale1" in p for p in pulls)
        # #2010 行为变化：旧格式状态（签名未知）下本拍会为 fresh1 重新确认一次内容，
        # 以发现「同名目录被追加新异常」。签名落定后不再无谓重拉——
        # 见 test_same_dir_with_new_content_is_repulled_and_reemitted 的第 2 拍。
        assert any("fresh1" in p for p in pulls)

    def test_hard_cap_evicts_longest_absent_first(self, tmp_path, monkeypatch):
        monkeypatch.setenv("STP_WATCHER_UNISOC_PROCESSED_PRUNE_AFTER_TICKS", "1000")
        monkeypatch.setenv("STP_WATCHER_UNISOC_PROCESSED_MAX_ENTRIES", "5")
        names = {f"evt_{i:02d}" for i in range(10)} | {"live1"}
        store = self._seed_store(names)
        r = _make_reconciler(
            tmp_path, store=store, shell_fn=self._device_shell(["live1"]),
        )
        r._load_processed_state()
        r.tick_once()  # 滞回未到 → 靠硬上限驱逐；live1 滞回 0 最不易被驱逐
        assert len(r._processed) <= 5
        assert "live1" in r._processed

    def test_prune_alone_triggers_state_save(self, tmp_path, monkeypatch):
        monkeypatch.setenv("STP_WATCHER_UNISOC_PROCESSED_PRUNE_AFTER_TICKS", "1")
        store = self._seed_store(["stale1", "live1"])
        r = _make_reconciler(
            tmp_path, store=store, shell_fn=self._device_shell(["live1"]),
        )
        r._load_processed_state()
        assert r.tick_once() == 0  # 无新发射，仅裁剪
        # 裁剪必须落盘（否则重启后旧集回归）
        assert list(json.loads(store._data[r._state_key()])) == ["live1"]

    def test_missing_uniview_root_treated_as_empty_allows_prune(
        self, tmp_path, monkeypatch,
    ):
        """#1820：单 root 持久缺失（ls rc≠0）不阻塞裁剪。"""
        monkeypatch.setenv("STP_WATCHER_UNISOC_PROCESSED_PRUNE_AFTER_TICKS", "1")
        store = self._seed_store(["stale1", "live1"])

        def shell_fn(cmd: str, _t: int):
            if cmd.startswith("ls -l /data/ylog/uniview_exception"):
                return _ls_l(["live1"])
            if cmd.startswith("ls -l /data/vendor/uniview"):
                return "__STP_RC__:2\n"
            return None

        r = _make_reconciler(tmp_path, store=store, shell_fn=shell_fn)
        r._load_processed_state()
        r.tick_once()
        assert set(r._processed) == {"live1"}


def _single_dir_device(tmp_path: Path, dirname: str, content: str):
    """单目录设备桩：shell 列举 + pull 拷贝；返回 (shell_fn, pull_fn, pulls)。"""
    remote_ev = tmp_path / "device" / "uniview" / dirname
    remote_ev.mkdir(parents=True)
    (remote_ev / "unievent_info").write_text(content, encoding="utf-8")
    sig = "drwxrwxrwx 2 root root 3452 2026-08-12 02:00"

    def shell_fn(cmd: str, _t: int):
        if cmd.startswith("ls -l /data/ylog/uniview_exception"):
            return f"{sig} {dirname}\n__STP_RC__:0\n"
        if cmd.startswith("ls -l /data/"):
            return "__STP_RC__:2\n"
        if "unievent_info" in cmd:
            return "unievent_info\n"
        return None

    pulls: List[str] = []

    def pull_fn(remote: str, local: str, _t: int) -> bool:
        pulls.append(remote)
        dest = Path(local) / dirname
        dest.mkdir(parents=True, exist_ok=True)
        shutil.copytree(remote_ev, dest, dirs_exist_ok=True)
        return True

    return shell_fn, pull_fn, pulls


def test_normalboot_only_dir_records_signature_and_stops_repull(tmp_path):
    """#2083：确定性不可上报（normalboot-only）也必须落签名，否则每拍重拉。

    真机形状：目录有独立 meta 行（`event_name:"Boot Category"`）、发生行全部
    normalboot。修复前它被 emit 成假阳性；只改判据不落签名，则同步侧短路
    （`prev == signature`）永不成立 → 每拍 `adb pull`（本用例第 2 拍即反例）。
    """
    emitter = _RecordingEmitter()
    store = _MemStore()
    content = "\n".join([
        json.dumps({"sn": "UNI-1", "soc_model": "UMS9230E"}, ensure_ascii=False),
        json.dumps({"event_id": "103000002", "event_type": "FAULT",
                    "event_level": "GENERAL", "event_name": "Boot Category"},
                   ensure_ascii=False),
        json.dumps({"kick_datetime": "2026-08-11_19:50:25.382",
                    "event_time": 1786470625382,
                    "reboot_reason": "normalboot"}, ensure_ascii=False),
    ])
    shell_fn, pull_fn, pulls = _single_dir_device(tmp_path, "Reboot.103000002", content)
    r = _make_reconciler(tmp_path, emitter=emitter, store=store,
                         shell_fn=shell_fn, pull_fn=pull_fn)

    assert r.tick_once() == 0, "normalboot-only 不得 emit（#2083 假阳性）"
    assert emitter.calls == []
    assert len(pulls) == 1
    assert "Reboot.103000002" in r._processed, "确定性不可上报必须落签名"
    assert list(json.loads(store._data[r._state_key()])) == ["Reboot.103000002"]

    assert r.tick_once() == 0
    assert len(pulls) == 1, "签名未变却重拉（#2083 复发）"


class _FlakyCollector:
    """#2083：第 1 次 parse 抛瞬时异常，之后回落真实 collector（模拟文件竞态）。"""

    def __init__(self) -> None:
        self.calls = 0
        self._real = UnisocPlatformCollector()

    def parse_metadata(self, event_dir: Path):
        self.calls += 1
        if self.calls == 1:
            raise OSError("transient read race")
        return self._real.parse_metadata(event_dir)


def test_transient_metadata_error_not_recorded_retries(tmp_path):
    """#2083：非 ``CollectorError`` 的 parse 异常是瞬时失败——不落签名、下一拍重试。"""
    emitter = _RecordingEmitter()
    store = _MemStore()
    content = _real_unievent_info(event_id="103000004", event_name="Java Crash",
                                  proc="com.android.camera2",
                                  kick="2026-09-14_22:48:51.563",
                                  tag="system_app_crash")
    shell_fn, pull_fn, pulls = _single_dir_device(tmp_path, "JE.103000004", content)
    collector = _FlakyCollector()
    r = _make_reconciler(tmp_path, emitter=emitter, store=store, collector=collector,
                         shell_fn=shell_fn, pull_fn=pull_fn)

    assert r.tick_once() == 0
    assert "JE.103000004" not in r._processed, "瞬时失败不得落签名（否则丢事件）"
    assert store._data.get(r._state_key()) is None, "瞬时失败不得写状态"

    assert r.tick_once() == 1, "下一拍必须重试并恢复发射"
    assert len(pulls) == 2
    assert emitter.calls[0]["extra"]["event_subtype"] == "Java Crash"


# ── #2079：拉取失败不得推进签名（否则陈旧内容重发 + 新内容永久丢失） ──────


def _device_event_dir(tmp_path: Path, name: str = "JE.103000004", *, kick: str) -> Path:
    """设备侧事件目录（pull_fn 桩的真源——必须真拷贝，才构成「拉取成功」）。"""
    remote = tmp_path / "device" / "uniview_exception" / name
    remote.mkdir(parents=True, exist_ok=True)
    (remote / "unievent_info").write_text(
        _real_unievent_info(event_id=name.split(".")[-1], event_name="Java Crash",
                            proc="com.android.camera2", kick=kick, tag="system_app_crash"),
        encoding="utf-8",
    )
    return remote


def _uniview_shell(signature: str, name: str = "JE.103000004"):
    def shell_fn(cmd: str, _t: int):
        if cmd.startswith("ls -l /data/ylog/uniview_exception"):
            return f"{signature} {name}\n__STP_RC__:0\n"
        if cmd.startswith("ls -l /data/"):
            return "__STP_RC__:2\n"
        if "unievent_info" in cmd:
            return "unievent_info\n"
        return None
    return shell_fn


def _copying_pull_fn(device_dir: Path, state: Dict[str, Any]):
    """真拷贝语义的 pull 桩（state["ok"]=False 时模拟传输失败）。"""
    def pull_fn(remote: str, local: str, _t: int) -> bool:
        if not state.get("ok", True):
            return False
        dest = Path(local) / Path(remote).name
        dest.mkdir(parents=True, exist_ok=True)
        shutil.copytree(device_dir, dest, dirs_exist_ok=True)
        return True
    return pull_fn


def test_pull_failure_keeps_signature_and_retries(tmp_path):
    """#2079：远端签名已变、但本拍拉取失败 → 不发射、不推进签名，下拍补上。

    反例（修复前）：pending 被推进到新签名 → 发射循环拿**陈旧**本地内容上报，
    并记下新签名；真实新内容此后既不重拉也不再发射。
    """
    emitter = _RecordingEmitter()
    old_sig = "drwxrwxrwx 2 root root 3452 2026-09-08 06:59"
    new_sig = "drwxrwxrwx 2 root root 4180 2026-09-14 22:49"
    device_ev = _device_event_dir(tmp_path, kick="2026-09-14_22:49:03.117")
    state = {"ok": False}                       # 本拍拉取失败
    r = _make_reconciler(
        tmp_path, emitter=emitter, shell_fn=_uniview_shell(new_sig),
        pull_fn=_copying_pull_fn(device_ev, state),
    )
    # 本地只有**陈旧**内容（旧 kick），processed 记录的是旧签名
    local_ev = tmp_path / "aee_local" / "uniview_watcher" / "0908" / "UNI-1" / "JE.103000004"
    local_ev.mkdir(parents=True)
    (local_ev / "unievent_info").write_text(
        _real_unievent_info(event_id="103000004", event_name="Java Crash",
                            proc="com.android.camera2",
                            kick="2026-09-08_06:59:12.031", tag="system_app_crash"),
        encoding="utf-8",
    )
    with r._state_lock:
        r._processed["JE.103000004"] = old_sig

    assert r.tick_once() == 0, "拉取失败却发射了陈旧内容"
    assert emitter.calls == []
    assert r._processed["JE.103000004"] == old_sig, "拉取失败却推进了签名（新内容将被吞掉）"

    state["ok"] = True                          # 下一拍拉取成功
    assert r.tick_once() == 1, "拉取恢复后新内容没有补发"
    assert len(emitter.calls) == 1
    assert emitter.calls[0]["extra"]["aee_ts"] == "2026-09-14_22:49:03.117", "上报的不是新内容"
    assert r._processed["JE.103000004"] == new_sig


def test_pull_failure_skips_emit_even_for_unprocessed_dir(tmp_path):
    """守卫：从未处理过的目录碰上拉取失败，也不得拿本地陈旧内容发射。"""
    emitter = _RecordingEmitter()
    device_ev = _device_event_dir(tmp_path, kick="2026-09-14_22:49:03.117")
    r = _make_reconciler(
        tmp_path, emitter=emitter,
        shell_fn=_uniview_shell("drwxrwxrwx 2 root root 4180 2026-09-14 22:49"),
        pull_fn=_copying_pull_fn(device_ev, {"ok": False}),
    )
    local_ev = tmp_path / "aee_local" / "uniview_watcher" / "0908" / "UNI-1" / "JE.103000004"
    local_ev.mkdir(parents=True)
    (local_ev / "unievent_info").write_text(
        _real_unievent_info(event_id="103000004", event_name="Java Crash",
                            proc="com.android.camera2",
                            kick="2026-09-08_06:59:12.031", tag="system_app_crash"),
        encoding="utf-8",
    )

    assert r.tick_once() == 0
    assert emitter.calls == []


# ── #2040：先落 keys 后做效果（崩溃窗重放复用同一组幂等键） ──────────────


def _real_emitter(db: LocalDB) -> SignalEmitter:
    return SignalEmitter(
        local_db=db, job_id=42, host_id="host-u", device_serial="UNI-1",
        fencing_token="42:1", agent_instance_id="agent-test",
    )


def _local_event_dir(tmp_path: Path, name: str = "JE.103000004",
                     *, kick: str = "2026-09-08_06:59:12.031") -> Path:
    ev = tmp_path / "aee_local" / "uniview_watcher" / "0908" / "UNI-1" / name
    ev.mkdir(parents=True, exist_ok=True)
    (ev / "unievent_info").write_text(
        _real_unievent_info(event_id="103000004", event_name="Java Crash",
                            proc="com.android.camera2", kick=kick,
                            tag="system_app_crash"),
        encoding="utf-8",
    )
    return ev


def test_crash_window_replay_reuses_keys_no_duplicate_signal(tmp_path):
    """#2040：emit 已发生、processed 未落盘即崩溃 → 重启重扫复用同一组 keys。

    真实 LocalDB + SignalEmitter：重放走 outbox ``(job_id, seq_no)`` UNIQUE，
    平台侧不会出现第二条信号；DLE 侧复用同一预分配 event_id（按 id upsert）。
    """
    db = LocalDB()
    db.initialize(str(tmp_path / "agent.db"))
    try:
        ev = tmp_path / "aee_local" / "uniview_watcher" / "0908" / "UNI-1" / "JE.103000004"
        ev.mkdir(parents=True)
        (ev / "unievent_info").write_text(
            _real_unievent_info(event_id="103000004", event_name="Java Crash",
                                proc="com.android.camera2",
                                kick="2026-09-08_06:59:12.031", tag="system_app_crash"),
            encoding="utf-8",
        )
        dle1 = _FakeDleClient()
        r1 = _make_reconciler(tmp_path, emitter=_real_emitter(db), store=db,
                              device_log_client=dle1)
        # 模拟「已 emit、未落 processed 就崩溃」：屏蔽 processed 落盘
        with patch.object(r1, "_save_processed_state", return_value=False):
            assert r1.tick_once() == 1
        rows = db.get_pending_log_signals()
        assert len(rows) == 1 and rows[0]["seq_no"] == 1

        # 重启：新实例、同一 state store（processed 未落盘、意图簿已落盘）
        dle2 = _FakeDleClient()
        r2 = _make_reconciler(tmp_path, emitter=_real_emitter(db), store=db,
                              device_log_client=dle2)
        assert r2.tick_once() == 1

        rows2 = db.get_pending_log_signals()
        assert len(rows2) == 1, "重放产生了第二条 log_signal（#2040 未修复）"
        assert rows2[0]["seq_no"] == 1, "重放没有复用原 seq_no"
        assert dle2.created[0]["event_id"] == dle1.created[0]["event_id"], "DLE 未复用 event_id"
        assert dle2.created[0]["link_signal_seq_no"] == 1
    finally:
        db.close()


def test_intent_removed_after_processed_persisted(tmp_path):
    """#2040：processed 落盘后意图记录回收——否则同名目录的下一次新内容
    会被误判成重放、复用旧 keys，在平台侧当作重复丢掉。"""
    from backend.agent.aee.emit_intent import load_intents

    store = _MemStore()
    emitter = _RecordingEmitter()
    r = _make_reconciler(tmp_path, emitter=emitter, store=store)
    _local_event_dir(tmp_path)
    assert r.tick_once() == 1
    assert load_intents(store, r._state_key()) == {}, "processed 已落盘，意图记录应回收"

    # 同名目录被追加新内容（签名变化）→ 必须拿新 seq_no，不得复用旧 keys
    device_ev = _device_event_dir(tmp_path, kick="2026-09-14_22:49:03.117")
    r2 = _make_reconciler(
        tmp_path, emitter=emitter, store=store,
        shell_fn=_uniview_shell("drwxrwxrwx 2 root root 4180 2026-09-14 22:49"),
        pull_fn=_copying_pull_fn(device_ev, {}),
    )
    assert r2.tick_once() == 1
    assert [call["seq_no"] for call in emitter.enqueued] == [1, 2], "新内容必须拿新 seq_no"


def test_intent_removed_when_name_pruned(tmp_path):
    """#2040：名字被 #767 裁剪时，其意图记录必须一并回收。"""
    from backend.agent.aee.emit_intent import load_intents

    store = _MemStore()
    emitter = _RecordingEmitter()
    r = _make_reconciler(tmp_path, emitter=emitter, store=store)
    key = r._state_key()
    _local_event_dir(tmp_path)
    # 模拟「已 emit、processed 未落盘」→ 意图记录留存
    with patch.object(r, "_save_processed_state", return_value=False):
        assert r.tick_once() == 1
    assert any(name.startswith("JE.103000004#") for name in load_intents(store, key))

    # 设备列表权威空集 + 本地目录消失 → 连续 N 拍后裁剪
    shutil.rmtree(tmp_path / "aee_local" / "uniview_watcher" / "0908" / "UNI-1" / "JE.103000004")
    r._shell_fn = _uniview_shell("", name="")   # 只有 rc=0 行 → 空集
    r._prune_after_ticks = 1
    r.tick_once()

    assert "JE.103000004" not in r._processed
    remaining = load_intents(store, key)
    assert not any(
        name == "JE.103000004" or name.startswith("JE.103000004#") for name in remaining
    ), "裁剪未回收意图记录"


# ── #2272：签名不可得不得落空签名；确定性失败须有上限 ──────────────────────


def test_signature_probe_failure_does_not_emit_or_record_empty_signature(tmp_path):
    """#2272 主症状：远端**列到了**目录但 `unievent_info` 探测失败 → 不发射、
    不落空签名。修复前：`prev` 未知时带 `None` 发射，并写 `_processed[key]=""`；
    下一拍拿到真签名 S 时 `"" != S` → 整目录重拉 + 重新分配 seq_no/DLE id
    → 平台侧同一条物理事件落成**第二条记录**。
    """
    emitter = _RecordingEmitter()
    sig = "drwxrwxrwx 2 root root 3452 2026-09-08 06:59"

    def shell_fn(cmd: str, _t: int):
        if cmd.startswith("ls -l /data/ylog/uniview_exception"):
            return f"{sig} JE.103000004\n__STP_RC__:0\n"
        if "unievent_info" in cmd:
            return None          # ← 探测失败：签名不可得
        return None

    r = _make_reconciler(tmp_path, emitter=emitter, shell_fn=shell_fn)
    ev = tmp_path / "aee_local" / "uniview_watcher" / "0908" / "UNI-1" / "JE.103000004"
    ev.mkdir(parents=True)
    (ev / "unievent_info").write_text(
        _real_unievent_info(event_id="103000004", event_name="Java Crash",
                            proc="com.x", kick="2026-09-08_06:59:12.031",
                            tag="system_app_crash"),
        encoding="utf-8",
    )

    assert r.tick_once() == 0, "签名不可得时不应发射"
    assert emitter.calls == [], emitter.calls
    assert r._processed.get("JE.103000004", None) is None, (
        "不得把「签名不可得」落成空签名（会触发下拍重拉 + 重复 DLE）"
    )


def test_signature_available_next_tick_emits_once(tmp_path):
    """#2272 补充：探测恢复后应**正常发射一次**（修复不得把该目录永久静默）。"""
    emitter = _RecordingEmitter()
    sig = "drwxrwxrwx 2 root root 3452 2026-09-08 06:59"
    state = {"probe": False}

    def shell_fn(cmd: str, _t: int):
        if cmd.startswith("ls -l /data/ylog/uniview_exception"):
            return f"{sig} JE.103000005\n__STP_RC__:0\n"
        if "unievent_info" in cmd:
            return "unievent_info\n" if state["probe"] else None
        return None

    # pull 桩：probe 失败时不拉；恢复后真拷贝（否则一直 unconfirmed，测不到「恢复」）
    device_ev = _device_event_dir(tmp_path, name="JE.103000005",
                                  kick="2026-09-08_06:59:12.031")

    def pull_fn(remote: str, local: str, _t: int) -> bool:
        if not state["probe"]:
            return False
        dest = Path(local) / Path(remote).name
        dest.mkdir(parents=True, exist_ok=True)
        shutil.copytree(device_ev, dest, dirs_exist_ok=True)
        return True

    r = _make_reconciler(tmp_path, emitter=emitter, shell_fn=shell_fn, pull_fn=pull_fn)

    assert r.tick_once() == 0, "首拍探测失败 → 不发射"
    state["probe"] = True
    assert r.tick_once() == 1, "探测恢复后应发射一次"
    assert len(emitter.calls) == 1


def test_local_listing_failure_still_emits_preseeded_event(tmp_path):
    """#2272 负向对照：远端**整体列举失败**（离线/预置）仍应发射。

    与主症状的区别：该目录根本不在本拍列举里（`_last_listed is None`），
    属既有的本地预置/离线补发通道，**不得**被收紧。
    """
    emitter = _RecordingEmitter()
    r = _make_reconciler(tmp_path, emitter=emitter)   # shell_fn 默认 None → 列举失败
    ev = tmp_path / "aee_local" / "uniview_watcher" / "0908" / "UNI-1" / "KE.103000006"
    ev.mkdir(parents=True)
    (ev / "unievent_info").write_text(
        _real_unievent_info(event_id="103000006", event_name="KE",
                            proc="sys", kick="2026-09-08_06:59:12.031",
                            tag="system_app_crash"),
        encoding="utf-8",
    )
    assert r.tick_once() == 1, "列举失败场景的本地预置发射被误伤"
    assert r.tick_once() == 0, "第二拍应幂等（不重复发射）"


def test_repeated_probe_failure_abandons_dir_after_limit(tmp_path):
    """#2272 附带缺口：确定性失败须有上限，达限放弃并计入 signals_dropped。

    修复前：每拍重拉整目录且不收敛，也不计入 `signals_dropped`（操作侧不可见）。
    """
    from backend.agent.aee.unisoc_reconciler import MAX_DIR_ATTEMPTS

    emitter = _RecordingEmitter()
    sig = "drwxrwxrwx 2 root root 3452 2026-09-08 06:59"

    def shell_fn(cmd: str, _t: int):
        if cmd.startswith("ls -l /data/ylog/uniview_exception"):
            return f"{sig} JE.103000007\n__STP_RC__:0\n"
        if "unievent_info" in cmd:
            return None          # 确定性失败（永不出现）
        return None

    r = _make_reconciler(tmp_path, emitter=emitter, shell_fn=shell_fn)
    ev = tmp_path / "aee_local" / "uniview_watcher" / "0908" / "UNI-1" / "JE.103000007"
    ev.mkdir(parents=True)
    (ev / "unievent_info").write_text(
        _real_unievent_info(event_id="103000007", event_name="Java Crash",
                            proc="com.x", kick="2026-09-08_06:59:12.031",
                            tag="system_app_crash"),
        encoding="utf-8",
    )

    for _ in range(MAX_DIR_ATTEMPTS):
        r.tick_once()
    assert "JE.103000007" in r._abandoned_dirs, "达上限后应放弃该目录"
    assert r.stats.signals_dropped >= 1, "放弃须计入 signals_dropped（可见性）"


def _oversized_shell_fn(kib: Optional[int], *, name: str = "NE.103000003"):
    """#2252：`du -sk` 返回给定占用（None = 探测失败），其余探测按真机形状。"""
    def shell_fn(cmd: str, _t: int):
        if cmd.startswith("du -sk "):
            if kib is None:
                return None
            return f"{kib}\t/data/ylog/uniview_exception/{name}\n"
        if cmd.startswith("ls -l /data/ylog/uniview_exception"):
            return _ls_l([name])
        if cmd.startswith("ls -l /data/"):
            return "__STP_RC__:2\n"
        if "unievent_info" in cmd:
            return "unievent_info\n"
        return None

    return shell_fn


def _big_device_event_dir(tmp_path: Path, name: str) -> Path:
    remote_ev = tmp_path / "device" / "uniview_exception" / name
    remote_ev.mkdir(parents=True)
    (remote_ev / "unievent_info").write_text(
        _real_unievent_info(event_id=name.split(".")[-1], event_name="NE",
                            proc="system_server", kick="2026-09-16_10:00:00.000",
                            tag="system_app_crash"),
        encoding="utf-8",
    )
    (remote_ev / "huge.bin").write_bytes(b"x" * 4096)   # 载荷（真机为 GB 级）
    return remote_ev


def _recording_pull_fn(pulls: List[str], fixture: Path):
    """假 adb pull：远端路径是虚构的，内容一律取自 *fixture*（既有用例同款姿势）。

    单文件形式（``.../unievent_info``）走降级路径，其余走整目录拉取。
    """
    def pull_fn(remote: str, local: str, _t: int) -> bool:
        pulls.append(remote)
        dest_root = Path(local)
        if Path(remote).name == "unievent_info":
            dest_root.mkdir(parents=True, exist_ok=True)
            shutil.copy2(fixture / "unievent_info", dest_root / "unievent_info")
            return True
        dest = dest_root / fixture.name
        dest.mkdir(parents=True, exist_ok=True)
        shutil.copytree(fixture, dest, dirs_exist_ok=True)
        return True

    return pull_fn


def test_oversized_dir_degrades_to_metadata_only_and_still_emits(tmp_path):
    """#2252：超限目录不整拉——只取 unievent_info，信号照常发射并标记载荷缺失。

    真机形态（Z2582 / NE.103000003）：1.9GB / 999 文件在 180s 超时内传不完 →
    整目录拉取只会白烧 host 提取预算（#740 与 MTK 路共享），且按 #2079「失败不推进
    签名」该目录**永久无信号**。
    """
    from backend.agent.aee.unisoc_reconciler import (
        PAYLOAD_STATE_OVERSIZED_SKIPPED,
    )

    emitter, dle = _RecordingEmitter(), _FakeDleClient()
    ev = _big_device_event_dir(tmp_path, "NE.103000003")
    pulls: List[str] = []
    r = _make_reconciler(
        tmp_path, emitter=emitter, device_log_client=dle,
        shell_fn=_oversized_shell_fn(1945600),
        pull_fn=_recording_pull_fn(pulls, ev),
    )

    assert r.tick_once() == 1

    assert pulls and all(p.endswith("unievent_info") for p in pulls), pulls
    local_ev = (tmp_path / "aee_local" / "uniview_watcher" / "0908" / "UNI-1"
                / "NE.103000003")
    assert (local_ev / "unievent_info").is_file()
    assert not (local_ev / "huge.bin").exists(), "载荷不应被拉取"

    extra = emitter.calls[0]["extra"]
    assert extra["payload_state"] == PAYLOAD_STATE_OVERSIZED_SKIPPED
    assert extra["payload_remote_kib"] == 1945600, "远端占用要留痕（区分病态目录/阈值过小）"
    assert len(dle.created) == 1 and dle.created[0]["event_type"] == "UNIVIEW"

    # 签名未变 → 不重拉：降级态不得引入「每拍重烧」
    assert r.tick_once() == 0
    assert len(pulls) == 1, "降级路径每拍重拉"
    assert "NE.103000003" not in r._abandoned_dirs, "降级不是失败，不得进放弃集"


def test_dir_below_limit_still_pulls_full_payload(tmp_path):
    """#2252 反向对照：未超限目录行为不变（整目录拉取、无降级标记）。"""
    emitter = _RecordingEmitter()
    ev = _big_device_event_dir(tmp_path, "NE.103000004")
    pulls: List[str] = []
    r = _make_reconciler(
        tmp_path, emitter=emitter,
        shell_fn=_oversized_shell_fn(1024, name="NE.103000004"),
        pull_fn=_recording_pull_fn(pulls, ev),
    )

    assert r.tick_once() == 1

    assert pulls and not pulls[0].endswith("unievent_info"), "未超限却走了降级路径"
    local_ev = (tmp_path / "aee_local" / "uniview_watcher" / "0908" / "UNI-1"
                / "NE.103000004")
    assert (local_ev / "huge.bin").is_file(), "未超限应整目录拉取"
    assert "payload_state" not in emitter.calls[0]["extra"]


def test_du_probe_failure_falls_back_to_full_pull(tmp_path):
    """#2252：「不知道占用」不得当成超限（会静默丢载荷）也不得当安全——回落整拉。"""
    emitter = _RecordingEmitter()
    ev = _big_device_event_dir(tmp_path, "NE.103000005")
    pulls: List[str] = []
    r = _make_reconciler(
        tmp_path, emitter=emitter,
        shell_fn=_oversized_shell_fn(None, name="NE.103000005"),
        pull_fn=_recording_pull_fn(pulls, ev),
    )

    assert r.tick_once() == 1

    assert pulls and not pulls[0].endswith("unievent_info")
    assert "payload_state" not in emitter.calls[0]["extra"]
    local_ev = (tmp_path / "aee_local" / "uniview_watcher" / "0908" / "UNI-1"
                / "NE.103000005")
    assert (local_ev / "huge.bin").is_file()


def test_degraded_pull_failure_counts_as_dir_failure(tmp_path):
    """#2252：降级路径失败按原失败语义记账（计入失败上限，可被 #2272 放弃）。"""
    from backend.agent.aee.unisoc_reconciler import MAX_PULL_DIR_KIB

    emitter = _RecordingEmitter()
    _big_device_event_dir(tmp_path, "NE.103000006")
    r = _make_reconciler(
        tmp_path, emitter=emitter,
        shell_fn=_oversized_shell_fn(MAX_PULL_DIR_KIB + 1, name="NE.103000006"),
        pull_fn=lambda *_a, **_k: False,
    )

    assert r.tick_once() == 0
    assert r._dir_attempts.get("NE.103000006") == 1, "降级失败须照常记失败次数"


# ---------------------------------------------------------------------------
# #2394-①：unresolved gauge / abandoned / oversized 计数
# ---------------------------------------------------------------------------


def test_pull_fail_escalates_to_one_time_warn_then_abandoned(tmp_path, caplog):
    """恒失败目录：第 3 拍一次性 WARN，第 5 拍放弃——两态都进 reconciler_stats。"""
    import logging

    def shell_fn(cmd, _t):
        if cmd.startswith("ls -l /data/ylog/uniview_exception"):
            return _ls_l(["NE.103000003"])
        return None

    r = _make_reconciler(
        tmp_path, emitter=_RecordingEmitter(), shell_fn=shell_fn,
        pull_fn=lambda *_a, **_k: False,
    )
    with caplog.at_level(logging.WARNING):
        for _tick in range(4):
            assert r.tick_once() == 0
        warns = [
            rec for rec in caplog.records
            if "unisoc_reconciler_unresolved_dir" in rec.getMessage()
        ]
        assert len(warns) == 1, "进入阈值只 WARN 一次，不逐拍刷屏"
        assert r.stats.unresolved_dirs == 1
        assert r.stats.dirs_abandoned == 0
        assert r.tick_once() == 0  # 第 5 拍：达上限放弃
    stats = r.stats.to_dict()
    assert stats["dirs_abandoned"] == 1
    assert stats["unresolved_dirs"] == 0, "放弃是终态，不再计入 unresolved"


def test_no_pending_dirs_yields_zero_gauges(tmp_path):
    """空 listing：三个观测计数全 0（负向对照，防 gauge 悬空假阳性）。"""
    def shell_fn(cmd, _t):
        if cmd.startswith("ls -l /data/ylog/uniview_exception"):
            return _ls_l([])
        return None

    r = _make_reconciler(
        tmp_path, emitter=_RecordingEmitter(), shell_fn=shell_fn,
        pull_fn=lambda *_a, **_k: True,
    )
    assert r.tick_once() == 0
    stats = r.stats.to_dict()
    assert (stats["unresolved_dirs"], stats["dirs_abandoned"],
            stats["dirs_oversized_skipped"]) == (0, 0, 0)


def test_oversized_skip_counter_bridged_to_stats(tmp_path):
    """#2252 降级路径的目录数经 reconciler_stats 桥出（此前只有日志/DLE extra）。"""
    ev = _big_device_event_dir(tmp_path, "NE.103000003")
    pulls: List[str] = []
    r = _make_reconciler(
        tmp_path, emitter=_RecordingEmitter(), device_log_client=_FakeDleClient(),
        shell_fn=_oversized_shell_fn(1945600),
        pull_fn=_recording_pull_fn(pulls, ev),
    )
    assert r.tick_once() == 1
    stats = r.stats.to_dict()
    assert stats["dirs_oversized_skipped"] == 1
    assert stats["unresolved_dirs"] == 0, "降级发射完成即落账，不挂 unresolved"
    # 累计语义：第 2 拍无新内容（skip 集为空）也必须保留历史事件量——
    # 真机 run 17948 的收尾拍归零坑（快照语义）由本断言钉死。
    assert r.tick_once() == 0
    assert r.stats.dirs_oversized_skipped == 1, "oversized 必须是本 job 累计，不得随收尾拍归零"
