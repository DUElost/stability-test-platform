"""#2983：控制面 host 健康探针——解析/对账/SSH 白名单执行器。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from backend.services.host_health_probe import (
    ProbeArgvRefused,
    ProbeRound,
    ProbeVerdict,
    RemoteProbeOutput,
    TOPOLOGY_BLIND,
    TOPOLOGY_EMPTY_CABINET,
    TOPOLOGY_OK,
    assert_argv_whitelisted,
    build_sudo_s_command,
    classify_lsusb_topology,
    collect_failure_reason,
    collect_probe_round_via_ssh,
    consecutive_strike_open,
    parse_journal_probe,
    reconcile_agent_health,
    resolve_probe_argv,
    run_whitelisted_sudo,
    select_probe_host_ids,
)

# .102 死亡定式（与 kernel_usb_faults / issue 同字面）
_HC_DIED_JOURNAL = [
    "xhci_hcd 0000:00:14.0: xHCI host not responding to stop endpoint command",
    "xhci_hcd 0000:00:14.0: xHCI host controller not responding, assume dead",
    "xhci_hcd 0000:00:14.0: HC died; cleaning up",
]

_LSUSB_BLIND = [
    "Bus 001 Device 001: ID 1d6b:0002 Linux Foundation 2.0 root hub",
    "Bus 001 Device 002: ID 0bda:5411 Realtek Semiconductor Corp. Hub",
    "Bus 001 Device 003: ID 0bda:5411 Realtek Semiconductor Corp. Hub",
]

_LSUSB_EMPTY_CABINET = [
    "Bus 001 Device 001: ID 1d6b:0002 Linux Foundation 2.0 root hub",
    "Bus 002 Device 001: ID 1d6b:0003 Linux Foundation 3.0 root hub",
]

_LSUSB_OK = [
    "Bus 001 Device 001: ID 1d6b:0002 Linux Foundation 2.0 root hub",
    "Bus 001 Device 002: ID 0bda:5411 Realtek Semiconductor Corp. Hub",
    "Bus 001 Device 010: ID 18d1:4ee7 Google Inc. Nexus/Pixel Device",
]


def test_parse_journal_probe_hc_died_replay():
    facts = parse_journal_probe(_HC_DIED_JOURNAL)
    assert facts.hc_dead_seen is True
    assert facts.lines == 3


def test_journal_parsing_is_the_shared_contract_implementation():
    """ADR-0054 第 4 步：控制面 journal 解析与控制面/Agent 共用契约**同一实现**。

    探针侧的「签名必须与 agent 一致」不再靠对拍（两边各写一份）维持——契约包
    `backend/agent/contracts/kernel_usb_faults.py` 是唯一解析实现。两条退化路径都被
    当场暴露：控制面**私有重写**解析 → 本判据红；**回落 import agent 内部模块**
    （`backend.agent.kernel_usb_faults`）→ `layering` 门禁 C3 BROKEN（基线行已随本步删除，
    实测复查过）。
    """
    from backend.agent.contracts import kernel_usb_faults as contract
    from backend.services import host_health_probe as probe

    assert probe.parse_kernel_usb_faults is contract.parse_kernel_usb_faults


def test_classify_topology_blind_vs_empty_cabinet():
    blind = classify_lsusb_topology(_LSUSB_BLIND)
    assert blind.classification == TOPOLOGY_BLIND
    assert blind.cascade_hub_count >= 1
    assert blind.peripheral_count == 0

    empty = classify_lsusb_topology(_LSUSB_EMPTY_CABINET)
    assert empty.classification == TOPOLOGY_EMPTY_CABINET
    assert empty.cascade_hub_count == 0

    ok = classify_lsusb_topology(_LSUSB_OK)
    assert ok.classification == TOPOLOGY_OK
    assert ok.peripheral_count == 1


def test_reconcile_agent_mute_on_hc_died_when_agent_healthy():
    round_ = ProbeRound(
        journal=parse_journal_probe(_HC_DIED_JOURNAL),
        topology=classify_lsusb_topology(_LSUSB_BLIND),
    )
    result = reconcile_agent_health([], round_)
    assert result.verdict == ProbeVerdict.AGENT_MUTE
    assert "probe_hc_dead" in result.signals


def test_reconcile_empty_cabinet_not_blind():
    round_ = ProbeRound(
        journal=parse_journal_probe(["unrelated kernel line"]),
        topology=classify_lsusb_topology(_LSUSB_EMPTY_CABINET),
    )
    result = reconcile_agent_health(["usb_tree_empty"], round_)
    assert result.verdict == ProbeVerdict.ALIGNED
    assert "empty_cabinet_not_blind" in result.signals


def test_reconcile_hc_died_on_root_hub_only_is_agent_mute_not_empty_cabinet():
    """xHCI HC died 后级联 Hub 全部消失，lsusb 只剩 root hub，不得按空柜早退成 ALIGNED。"""
    round_ = ProbeRound(
        journal=parse_journal_probe(_HC_DIED_JOURNAL),
        topology=classify_lsusb_topology(_LSUSB_EMPTY_CABINET),
    )
    result = reconcile_agent_health([], round_)
    assert result.verdict == ProbeVerdict.AGENT_MUTE
    assert "probe_hc_dead" in result.signals
    assert "empty_cabinet_not_blind" not in result.signals


def test_consecutive_strike_requires_n_rounds():
    assert consecutive_strike_open([ProbeVerdict.AGENT_MUTE], need=2) is False
    assert (
        consecutive_strike_open(
            [ProbeVerdict.ALIGNED, ProbeVerdict.AGENT_MUTE, ProbeVerdict.AGENT_MUTE],
            need=2,
        )
        is True
    )
    assert (
        consecutive_strike_open(
            [ProbeVerdict.AGENT_MUTE, ProbeVerdict.PROBE_QUIET],
            need=2,
        )
        is False
    )


def test_probe_argv_whitelist_refuses_unknown():
    with pytest.raises(ProbeArgvRefused):
        resolve_probe_argv("rm_rf")
    with pytest.raises(ProbeArgvRefused):
        assert_argv_whitelisted(["bash", "-c", "id"])
    cmd = build_sudo_s_command(resolve_probe_argv("lsusb"))
    assert cmd.startswith("sudo -S -p '' -- ")
    assert "lsusb" in cmd
    assert ";" not in cmd


class _FakeChannel:
    def __init__(self, rc: int = 0):
        self._rc = rc

    def shutdown_write(self) -> None:
        return None

    def recv_exit_status(self) -> int:
        return self._rc


class _FakeFile:
    def __init__(self, data: bytes = b"", *, channel: _FakeChannel | None = None):
        self._data = data
        self.channel = channel or _FakeChannel()

    def write(self, _data: str) -> None:
        return None

    def flush(self) -> None:
        return None

    def read(self) -> bytes:
        return self._data


class _FakeSSH:
    def __init__(self, outputs: dict[str, tuple[int, str, str]]):
        self.outputs = outputs
        self.commands: list[str] = []

    def exec_command(self, cmd: str, timeout: int = 10):
        self.commands.append(cmd)
        if "lsusb" in cmd:
            key = "lsusb"
        elif "uhubctl" in cmd:
            key = "uhubctl"
        elif "--lines=1" in cmd and "journal_kernel_readable" in self.outputs:
            key = "journal_kernel_readable"
        else:
            key = "journal_kernel_2h"
        rc, out, err = self.outputs.get(
            key,
            (127, "", "uhubctl: not found") if key == "uhubctl" else (1, "", "missing"),
        )
        ch = _FakeChannel(rc)
        return (
            _FakeFile(channel=ch),
            _FakeFile(out.encode(), channel=ch),
            _FakeFile(err.encode(), channel=ch),
        )


def test_run_whitelisted_sudo_and_collect_round():
    client = _FakeSSH(
        {
            "lsusb": (0, "\n".join(_LSUSB_BLIND) + "\n", ""),
            "journal_kernel_2h": (0, "\n".join(_HC_DIED_JOURNAL) + "\n", ""),
        }
    )
    out = run_whitelisted_sudo(client, "lsusb", sudo_password="secret-not-logged")
    assert out.rc == 0
    assert "0bda" in out.stdout
    assert all("secret" not in c for c in client.commands)

    round_ = collect_probe_round_via_ssh(client, sudo_password="secret-not-logged")
    assert round_.journal.hc_dead_seen is True
    assert round_.topology.classification == TOPOLOGY_BLIND
    result = reconcile_agent_health([], round_)
    assert result.verdict == ProbeVerdict.AGENT_MUTE


def test_select_probe_host_ids_filters_retired_maintenance_offline():
    now = datetime(2026, 9, 21, 12, 0, tzinfo=timezone.utc)
    hosts = [
        SimpleNamespace(
            id="online", status="ONLINE", retired_at=None, maintenance_until=None,
        ),
        SimpleNamespace(
            id="offline", status="OFFLINE", retired_at=None, maintenance_until=None,
        ),
        SimpleNamespace(
            id="retired", status="ONLINE",
            retired_at=now - timedelta(days=1), maintenance_until=None,
        ),
        SimpleNamespace(
            id="maint", status="ONLINE", retired_at=None,
            maintenance_until=now + timedelta(minutes=10),
        ),
    ]
    assert select_probe_host_ids(hosts, now=now) == ["online"]


def test_apply_probe_result_opens_strike_after_need_agent_mute_rounds():
    from backend.services.host_health_probe import (
        HEALTH_PROBE_EXTRA_KEY,
        apply_probe_result_to_extra,
    )

    now = datetime(2026, 9, 22, 10, 0, tzinfo=timezone.utc)
    extra = apply_probe_result_to_extra(
        {"health": {"reasons": []}},
        verdict=ProbeVerdict.AGENT_MUTE.value,
        signals=("probe_hc_dead",),
        topology=TOPOLOGY_BLIND,
        now=now,
        strike_need=2,
    )
    assert extra[HEALTH_PROBE_EXTRA_KEY]["strike_open"] is False

    extra = apply_probe_result_to_extra(
        extra,
        verdict=ProbeVerdict.AGENT_MUTE.value,
        signals=("probe_hc_dead",),
        topology=TOPOLOGY_BLIND,
        now=now + timedelta(minutes=10),
        strike_need=2,
    )
    assert extra[HEALTH_PROBE_EXTRA_KEY]["strike_open"] is True
    assert extra[HEALTH_PROBE_EXTRA_KEY]["recent_verdicts"] == [
        "agent_mute",
        "agent_mute",
    ]


def test_probe_one_host_writes_extra_and_audits_on_strike(engine, monkeypatch):
    from backend.core.database import SessionLocal
    from backend.core.ssh_security import ResolvedSshCredentials, encrypt_ssh_password
    from backend.models.audit import AuditLog
    from backend.models.enums import HostStatus
    from backend.models.host import Host
    from backend.services.host_health_probe import (
        HEALTH_PROBE_EXTRA_KEY,
        ProbeRound,
        parse_journal_probe,
        classify_lsusb_topology,
        probe_one_host,
    )

    db = SessionLocal()
    try:
        host = Host(
            id="probe-host-102",
            hostname="probe-102",
            ip_address="192.0.2.102",
            status=HostStatus.ONLINE.value,
            ssh_user="root",
            ssh_port=22,
            ssh_password_enc=encrypt_ssh_password("not-logged"),
            extra={"health": {"status": "HEALTHY", "reasons": []}},
        )
        db.add(host)
        db.commit()
    finally:
        db.close()

    mute_round = ProbeRound(
        journal=parse_journal_probe(_HC_DIED_JOURNAL),
        topology=classify_lsusb_topology(_LSUSB_BLIND),
    )

    class _FakeClient:
        def close(self):
            return None

    def _fake_connect(**kwargs):
        assert kwargs.get("hostname") == "192.0.2.102"
        return _FakeClient()

    def _fake_collect(client, *, sudo_password, timeout):
        assert sudo_password == "not-logged"
        return mute_round

    monkeypatch.setattr(
        "backend.core.ssh_security.resolve_host_ssh_credentials",
        lambda host, inventory_lookup=None: (
            ResolvedSshCredentials(user="root", password="not-logged"),
            False,
        ),
    )

    # First tick — no strike yet
    s1 = probe_one_host(
        "probe-host-102",
        timeout=5,
        strike_need=2,
        ssh_connect=_fake_connect,
        collect_round=_fake_collect,
    )
    assert s1["ok"] is True
    assert s1["strike_open"] is False

    s2 = probe_one_host(
        "probe-host-102",
        timeout=5,
        strike_need=2,
        ssh_connect=_fake_connect,
        collect_round=_fake_collect,
    )
    assert s2["strike_open"] is True

    db = SessionLocal()
    try:
        host = db.get(Host, "probe-host-102")
        assert host.extra[HEALTH_PROBE_EXTRA_KEY]["strike_open"] is True
        audits = (
            db.query(AuditLog)
            .filter(AuditLog.action == "host_health_probe_agent_mute")
            .all()
        )
        assert len(audits) == 1
        assert "password" not in str(audits[0].details).lower()
        assert "not-logged" not in str(audits[0].details)
    finally:
        db.close()


# ---------------------------------------------------------------------------
# #2983 复核：采集失败必须是独立结论（不能顺着分支被读成「干净」）
# ---------------------------------------------------------------------------


def test_collect_failure_reason_truth_table():
    assert collect_failure_reason(RemoteProbeOutput("lsusb", 0, "bus\n", "")) is None
    assert collect_failure_reason(RemoteProbeOutput("lsusb", 127, "x", "")) == "lsusb:rc=127"
    # 非特权 journalctl 的形态：rc=0 + 空输出（#2957）—— 不得当成「读过且干净」
    assert (
        collect_failure_reason(RemoteProbeOutput("journal_kernel_2h", 0, "", "hint"))
        == "journal_kernel_2h:empty_stdout"
    )
    assert (
        collect_failure_reason(RemoteProbeOutput("lsusb", 0, "   \n", ""))
        == "lsusb:empty_stdout"
    )


def test_successful_collect_records_no_failures():
    client = _FakeSSH(
        {
            "lsusb": (0, "\n".join(_LSUSB_BLIND) + "\n", ""),
            "journal_kernel_2h": (0, "\n".join(_HC_DIED_JOURNAL) + "\n", ""),
        }
    )
    round_ = collect_probe_round_via_ssh(client, sudo_password="pw")
    assert round_.collect_failed == ()


def test_sudo_failure_is_recorded_and_does_not_read_as_aligned():
    """sudo 失败（rc=127/密码错）时，空结果不得被读成 ALIGNED。"""
    client = _FakeSSH({"lsusb": (127, "", "sudo: command not found"),
                       "journal_kernel_2h": (127, "", "sudo: command not found")})
    round_ = collect_probe_round_via_ssh(client, sudo_password="pw")
    assert round_.collect_failed == ("lsusb:rc=127", "journal_kernel_2h:rc=127")
    assert reconcile_agent_health([], round_).verdict == ProbeVerdict.PROBE_ERROR


def test_unprivileged_journal_shape_is_probe_error_not_aligned():
    """#2957 的形态（journalctl rc=0 + 空输出）在探针侧必须成 PROBE_ERROR。"""
    client = _FakeSSH(
        {
            "lsusb": (0, "\n".join(_LSUSB_BLIND) + "\n", ""),
            "journal_kernel_2h": (0, "", "Hint: You are currently not seeing messages..."),
        }
    )
    round_ = collect_probe_round_via_ssh(client, sudo_password="pw")
    assert round_.collect_failed == ("journal_kernel_2h:empty_stdout",)
    assert reconcile_agent_health([], round_).verdict == ProbeVerdict.PROBE_ERROR


def test_collect_failure_beats_empty_cabinet_alignment():
    """空柜早退不得掩盖采集失败——否则「采不到」被读成「机柜空、一切正常」。"""
    client = _FakeSSH({"lsusb": (127, "", "boom"), "journal_kernel_2h": (127, "", "boom")})
    round_ = collect_probe_round_via_ssh(client, sudo_password="pw")
    result = reconcile_agent_health(["usb_tree_empty"], round_)
    assert result.verdict == ProbeVerdict.PROBE_ERROR
    assert any(s.startswith("collect_failed:") for s in result.signals)


def test_collect_failure_beats_probe_quiet():
    """agent 自报故障 + 探针采不到 ⇒ PROBE_ERROR（不是「探针本轮安静」，那是替哑探针背书）。"""
    client = _FakeSSH({"lsusb": (127, "", "boom"), "journal_kernel_2h": (127, "", "boom")})
    round_ = collect_probe_round_via_ssh(client, sudo_password="pw")
    result = reconcile_agent_health(["usb_host_controller_dead"], round_)
    assert result.verdict == ProbeVerdict.PROBE_ERROR


def test_quiet_2h_journal_verified_readable_is_not_probe_error():
    """安静主机 2h 无内核日志，但 --boot --lines=1 可读 ⇒ 正常安静，不误报 PROBE_ERROR。"""
    client = _FakeSSH(
        {
            "lsusb": (0, "\n".join(_LSUSB_EMPTY_CABINET) + "\n", ""),
            "journal_kernel_2h": (0, "", ""),
            "journal_kernel_readable": (0, "Linux version 6.12.73\n", ""),
        }
    )
    round_ = collect_probe_round_via_ssh(client, sudo_password="pw")
    assert round_.collect_failed == ()
    result = reconcile_agent_health(["usb_tree_empty"], round_)
    assert result.verdict == ProbeVerdict.ALIGNED
    assert "empty_cabinet_not_blind" in result.signals


def test_quiet_2h_journal_with_unreadable_boot_probe_stays_probe_error():
    """2h 输出为空且 --boot --lines=1 也读不到一行 ⇒ 保持 PROBE_ERROR。"""
    client = _FakeSSH(
        {
            "lsusb": (0, "\n".join(_LSUSB_EMPTY_CABINET) + "\n", ""),
            "journal_kernel_2h": (0, "", ""),
            "journal_kernel_readable": (0, "", ""),
        }
    )
    round_ = collect_probe_round_via_ssh(client, sudo_password="pw")
    assert round_.collect_failed == ("journal_kernel_2h:empty_stdout",)
    assert reconcile_agent_health(["usb_tree_empty"], round_).verdict == ProbeVerdict.PROBE_ERROR


_UHUBCTL_MIXED = """\
Current status for hub 1-5.1 [0bda:5411 Generic 4-Port USB 2.0 Hub, USB 2.10, 4 ports, ppps]
  Port 1: 0100 power
  Port 2: 0000 off
  Port 3: 0503 power highspeed enable connect [0e8d:201c]
  Port 4: 0000 off
Current status for hub 1-5 [0bda:5411 Generic 4-Port USB 2.0 Hub, USB 2.10, 4 ports, ppps]
  Port 1: 0503 power highspeed enable connect [0bda:5411]
"""


def test_parse_uhubctl_powered_off_ports():
    from backend.services.host_health_probe import parse_uhubctl_powered_off_ports

    ports = parse_uhubctl_powered_off_ports(_UHUBCTL_MIXED.splitlines())
    assert ports == ("1-5.1:2", "1-5.1:4")


def test_collect_probe_round_uhubctl_outcomes_do_not_pollute_collect_failed():
    from backend.services.host_health_probe import (
        UHUBCTL_STATUS_OK,
        UHUBCTL_STATUS_SKIPPED_UNBOUND_HUB,
        UHUBCTL_STATUS_TIMEOUT,
        UHUBCTL_STATUS_UNAVAILABLE,
    )

    # 1) 正常解析 0000 off 端口
    c_ok = _FakeSSH(
        {
            "lsusb": (0, "\n".join(_LSUSB_OK) + "\n", ""),
            "journal_kernel_2h": (0, "unrelated line\n", ""),
            "uhubctl": (0, _UHUBCTL_MIXED, ""),
        }
    )
    r_ok = collect_probe_round_via_ssh(c_ok, sudo_password="pw")
    assert r_ok.collect_failed == ()
    assert r_ok.uhubctl.status == UHUBCTL_STATUS_OK
    assert r_ok.uhubctl.powered_off_ports == ("1-5.1:2", "1-5.1:4")

    # 2) 未安装 uhubctl (rc=127) -> unavailable，不污染 collect_failed
    c_missing = _FakeSSH(
        {
            "lsusb": (0, "\n".join(_LSUSB_OK) + "\n", ""),
            "journal_kernel_2h": (0, "unrelated line\n", ""),
            "uhubctl": (127, "", "timeout: failed to run command 'uhubctl'"),
        }
    )
    r_missing = collect_probe_round_via_ssh(c_missing, sudo_password="pw")
    assert r_missing.collect_failed == ()
    assert r_missing.uhubctl.status == UHUBCTL_STATUS_UNAVAILABLE
    assert r_missing.uhubctl.powered_off_ports == ()

    # 3) 超时 (rc=124) -> timeout，不污染 collect_failed
    c_timeout = _FakeSSH(
        {
            "lsusb": (0, "\n".join(_LSUSB_OK) + "\n", ""),
            "journal_kernel_2h": (0, "unrelated line\n", ""),
            "uhubctl": (124, "", ""),
        }
    )
    r_timeout = collect_probe_round_via_ssh(c_timeout, sudo_password="pw")
    assert r_timeout.collect_failed == ()
    assert r_timeout.uhubctl.status == UHUBCTL_STATUS_TIMEOUT

    # 4) 半枚举 Hub 主机跳过 uhubctl，完全不下发 uhubctl 命令
    c_skip = _FakeSSH(
        {
            "lsusb": (0, "\n".join(_LSUSB_OK) + "\n", ""),
            "journal_kernel_2h": (0, "unrelated line\n", ""),
            "uhubctl": (0, _UHUBCTL_MIXED, ""),
        }
    )
    r_skip = collect_probe_round_via_ssh(c_skip, sudo_password="pw", skip_uhubctl=True)
    assert r_skip.uhubctl.status == UHUBCTL_STATUS_SKIPPED_UNBOUND_HUB
    assert r_skip.uhubctl.powered_off_ports == ()
    assert all("uhubctl" not in cmd for cmd in c_skip.commands)


def test_apply_probe_result_uhubctl_debounce_for_active_jobs():
    from backend.services.host_health_probe import (
        HEALTH_PROBE_EXTRA_KEY,
        UHUBCTL_STATUS_OK,
        apply_probe_result_to_extra,
    )

    now = datetime(2026, 11, 26, 6, 0, tzinfo=timezone.utc)
    # 空闲主机：单轮即确认
    idle_extra = apply_probe_result_to_extra(
        {},
        verdict=ProbeVerdict.ALIGNED.value,
        signals=(),
        topology=TOPOLOGY_OK,
        now=now,
        strike_need=2,
        uhubctl_status=UHUBCTL_STATUS_OK,
        raw_powered_off_ports=("1-5.1:2",),
        active_jobs=0,
    )
    assert idle_extra[HEALTH_PROBE_EXTRA_KEY]["powered_off_ports"] == ["1-5.1:2"]

    # 忙碌主机（可能有 12s vbus_cycle 刷机）：首轮暂不确认，连续两轮才确认
    busy_r1 = apply_probe_result_to_extra(
        {},
        verdict=ProbeVerdict.ALIGNED.value,
        signals=(),
        topology=TOPOLOGY_OK,
        now=now,
        strike_need=2,
        uhubctl_status=UHUBCTL_STATUS_OK,
        raw_powered_off_ports=("1-5.1:2", "1-5.1:4"),
        active_jobs=1,
    )
    assert busy_r1[HEALTH_PROBE_EXTRA_KEY]["powered_off_ports"] == []
    assert busy_r1[HEALTH_PROBE_EXTRA_KEY]["uhubctl_raw_off_ports"] == ["1-5.1:2", "1-5.1:4"]

    busy_r2 = apply_probe_result_to_extra(
        busy_r1,
        verdict=ProbeVerdict.ALIGNED.value,
        signals=(),
        topology=TOPOLOGY_OK,
        now=now + timedelta(minutes=10),
        strike_need=2,
        uhubctl_status=UHUBCTL_STATUS_OK,
        raw_powered_off_ports=("1-5.1:2",),
        active_jobs=1,
    )
    assert busy_r2[HEALTH_PROBE_EXTRA_KEY]["powered_off_ports"] == ["1-5.1:2"]


# ---------------------------------------------------------------------------
# #4259：probe_one_host 三段短事务（SSH 期间零 DB 会话 / 并发心跳不丢更新 /
# 凭据迁移持久化 / 探针期间主机被删除 / 写回锁降级 FOR NO KEY UPDATE）
# ---------------------------------------------------------------------------


def _create_probe_host(host_id: str, *, extra=None, ssh_password_enc=None, ip="192.0.2.120"):
    from backend.core.database import SessionLocal
    from backend.core.ssh_security import encrypt_ssh_password
    from backend.models.enums import HostStatus
    from backend.models.host import Host

    db = SessionLocal()
    try:
        host = Host(
            id=host_id,
            hostname=host_id,
            ip_address=ip,
            status=HostStatus.ONLINE.value,
            ssh_user="root",
            ssh_port=22,
            ssh_password_enc=(
                ssh_password_enc
                if ssh_password_enc is not None
                else encrypt_ssh_password("not-logged")
            ),
            extra=extra if extra is not None else {"health": {"status": "HEALTHY", "reasons": []}},
        )
        db.add(host)
        db.commit()
    finally:
        db.close()


def _quiet_probe_round():
    return ProbeRound(
        journal=parse_journal_probe(["unrelated kernel line"]),
        topology=classify_lsusb_topology(_LSUSB_OK),
    )


def test_probe_one_host_holds_no_db_connection_during_ssh(engine, monkeypatch):
    """SSH 与远程采集回调期间，sync 连接池不得被本探针新占连接。"""
    from backend.core import database
    from backend.services.host_health_probe import probe_one_host

    _create_probe_host("probe-short-tx-pool")
    baseline = database.engine.pool.checkedout()
    seen: list[tuple[str, int]] = []

    class _FakeClient:
        def close(self):
            return None

    def _fake_connect(**kwargs):
        seen.append(("ssh_connect", database.engine.pool.checkedout()))
        return _FakeClient()

    def _fake_collect(client, *, sudo_password, timeout):
        seen.append(("collect_round", database.engine.pool.checkedout()))
        return _quiet_probe_round()

    summary = probe_one_host(
        "probe-short-tx-pool",
        timeout=5,
        strike_need=2,
        ssh_connect=_fake_connect,
        collect_round=_fake_collect,
    )
    assert summary["ok"] is True
    assert [name for name, _ in seen] == ["ssh_connect", "collect_round"]
    assert all(checked == baseline for _, checked in seen), (
        f"SSH 采集期间仍持有 DB 连接：baseline={baseline}, seen={seen}"
    )


def test_probe_one_host_succeeds_when_ssh_outlasts_idle_in_tx_timeout(engine, monkeypatch):
    """真实 PG：idle_in_transaction_session_timeout=200ms 时，SSH 模拟耗时 >350ms 仍成功。

    若 SSH 仍包在 DB 事务内（旧实现），事务空闲超 200ms 会被 PG 以 25P03 掐断，
    本用例必红。
    """
    import time

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from backend.core.database import get_sync_engine_kwargs
    from backend.models.host import Host
    from backend.services.host_health_probe import (
        HEALTH_PROBE_EXTRA_KEY,
        probe_one_host,
    )

    raw_url = engine.url.render_as_string(hide_password=False)
    if raw_url.startswith("sqlite"):
        pytest.skip("需要 PostgreSQL")
    monkeypatch.setenv("STP_DB_IDLE_IN_TX_TIMEOUT_MS", "200")
    monkeypatch.setenv("STP_DB_LOCK_TIMEOUT_MS", "5000")
    probe_engine = create_engine(raw_url, **get_sync_engine_kwargs(raw_url))
    ProbeSession = sessionmaker(
        bind=probe_engine, autocommit=False, autoflush=False, future=True,
    )
    monkeypatch.setattr("backend.services.host_health_probe.SessionLocal", ProbeSession)
    try:
        _create_probe_host("probe-short-tx-idle")

        class _FakeClient:
            def close(self):
                return None

        def _fake_collect(client, *, sudo_password, timeout):
            time.sleep(0.4)
            return _quiet_probe_round()

        summary = probe_one_host(
            "probe-short-tx-idle",
            timeout=5,
            strike_need=2,
            ssh_connect=lambda **kwargs: _FakeClient(),
            collect_round=_fake_collect,
        )
        assert summary["ok"] is True, summary
        with ProbeSession() as db:
            host = db.get(Host, "probe-short-tx-idle")
            assert host.extra[HEALTH_PROBE_EXTRA_KEY]["verdict"] == summary["verdict"]
    finally:
        probe_engine.dispose()


def test_probe_one_host_phase_c_merges_latest_heartbeat_extra(engine, monkeypatch):
    """SSH 期间并发心跳写入的新字段必须保留，且回写逻辑基于最新 extra 计算。"""
    from backend.core.database import SessionLocal
    from backend.models.host import Host
    from backend.services.host_health_probe import (
        HEALTH_PROBE_EXTRA_KEY,
        UHUBCTL_STATUS_OK,
        UhubctlProbeFacts,
        probe_one_host,
    )

    _create_probe_host(
        "probe-heartbeat-merge",
        extra={"capacity": {"active_jobs": 0}, "health": {"reasons": []}},
    )

    class _FakeClient:
        def close(self):
            return None

    def _fake_collect(client, *, sudo_password, timeout):
        db = SessionLocal()
        try:
            host = db.get(Host, "probe-heartbeat-merge")
            host.extra = {
                "capacity": {"active_jobs": 1},
                "health": {"reasons": ["usb_tree_empty"]},
                "heartbeat_marker": "fresh",
            }
            db.add(host)
            db.commit()
        finally:
            db.close()
        return ProbeRound(
            journal=parse_journal_probe(["unrelated kernel line"]),
            topology=classify_lsusb_topology(_LSUSB_OK),
            uhubctl=UhubctlProbeFacts(
                status=UHUBCTL_STATUS_OK,
                powered_off_ports=("1-5.1:2",),
            ),
        )

    summary = probe_one_host(
        "probe-heartbeat-merge",
        timeout=5,
        strike_need=2,
        ssh_connect=lambda **kwargs: _FakeClient(),
        collect_round=_fake_collect,
    )
    assert summary["ok"] is True

    db = SessionLocal()
    try:
        host = db.get(Host, "probe-heartbeat-merge")
        extra = host.extra
    finally:
        db.close()
    assert extra["heartbeat_marker"] == "fresh"
    assert extra["capacity"]["active_jobs"] == 1
    assert extra["health"]["reasons"] == ["usb_tree_empty"]
    probe_block = extra[HEALTH_PROBE_EXTRA_KEY]
    assert probe_block["uhubctl_raw_off_ports"] == ["1-5.1:2"]
    # 最新 extra 的 active_jobs=1 命中防抖：首轮不确认断电端口
    assert probe_block["powered_off_ports"] == []


def test_probe_one_host_persists_credential_migration_even_when_ssh_fails(engine):
    """migrated=True 的凭据迁移必须在阶段 (a) 退出前落库；SSH 失败仍写 probe_error。"""
    from backend.core.database import SessionLocal
    from backend.models.host import Host
    from backend.services.host_health_probe import (
        HEALTH_PROBE_EXTRA_KEY,
        probe_one_host,
    )

    _create_probe_host(
        "probe-cred-migrate",
        extra={"ssh_password": "legacy-secret", "health": {"reasons": []}},
        ssh_password_enc="",
    )

    def _failing_connect(**kwargs):
        raise RuntimeError("ssh boom")

    summary = probe_one_host(
        "probe-cred-migrate",
        timeout=5,
        strike_need=2,
        ssh_connect=_failing_connect,
        collect_round=_quiet_probe_round,
    )
    assert summary["ok"] is False
    assert summary["error"] == "RuntimeError"

    db = SessionLocal()
    try:
        host = db.get(Host, "probe-cred-migrate")
        assert host.ssh_password_enc
        assert "ssh_password" not in (host.extra or {})
        probe_block = host.extra[HEALTH_PROBE_EXTRA_KEY]
        assert probe_block["verdict"] == "probe_error"
        assert "ssh_or_remote_failed" in probe_block["signals"]
    finally:
        db.close()


def test_probe_one_host_returns_host_not_found_if_deleted_during_ssh(engine):
    """探针期间主机被删：阶段 (c) 安全返回 host_not_found，不抛异常。"""
    from backend.core.database import SessionLocal
    from backend.models.host import Host
    from backend.services.host_health_probe import probe_one_host

    _create_probe_host("probe-deleted-midflight")

    class _FakeClient:
        def close(self):
            return None

    def _fake_collect(client, *, sudo_password, timeout):
        db = SessionLocal()
        try:
            db.query(Host).filter(Host.id == "probe-deleted-midflight").delete()
            db.commit()
        finally:
            db.close()
        return _quiet_probe_round()

    summary = probe_one_host(
        "probe-deleted-midflight",
        timeout=5,
        strike_need=2,
        ssh_connect=lambda **kwargs: _FakeClient(),
        collect_round=_fake_collect,
    )
    assert summary == {
        "host_id": "probe-deleted-midflight",
        "ok": False,
        "error": "host_not_found",
    }


def test_probe_one_host_writeback_uses_for_no_key_update(engine, monkeypatch):
    """阶段 (c) 写回现读 Host 必须用 FOR NO KEY UPDATE（with_for_update(key_share=True)）。"""
    from sqlalchemy import event

    from backend.core import database
    from backend.services.host_health_probe import probe_one_host

    if engine.dialect.name != "postgresql":
        pytest.skip("FOR NO KEY UPDATE 仅在 PostgreSQL 编译/下发")
    _create_probe_host("probe-lock-degrade")

    statements: list[str] = []

    def _capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(database.engine, "before_cursor_execute", _capture)
    try:
        summary = probe_one_host(
            "probe-lock-degrade",
            timeout=5,
            strike_need=2,
            ssh_connect=lambda **kwargs: type(
                "_FakeClient", (), {"close": lambda self: None}
            )(),
            collect_round=lambda client, *, sudo_password, timeout: _quiet_probe_round(),
        )
    finally:
        event.remove(database.engine, "before_cursor_execute", _capture)
    assert summary["ok"] is True
    assert any(
        "FOR NO KEY UPDATE" in stmt and "host" in stmt.lower()
        for stmt in statements
    ), f"未观察到 Host 写回的 FOR NO KEY UPDATE 锁：{statements}"
