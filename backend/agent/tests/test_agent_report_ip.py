"""#4544: the Python Agent resolves host.ip once, before registration."""

from unittest.mock import Mock

import pytest

from backend.agent import host_registry
from backend.agent.heartbeat_thread import HeartbeatThread
from backend.agent.startup_guards import check_agent_version
from backend.agent.startup_identity import bootstrap_process_identity

API_URL = "http://server"


@pytest.fixture
def probe(monkeypatch):
    network = Mock()
    monkeypatch.setattr(host_registry, "socket", network)
    return network.socket


@pytest.fixture
def post(monkeypatch):
    request = Mock()
    request.return_value.json.return_value = {"host_id": "registered-host"}
    monkeypatch.setattr("requests.post", request)
    return request


def test_unset_report_ip_keeps_route_probe_and_fallback(monkeypatch, probe):
    monkeypatch.delenv("STP_AGENT_REPORT_IP", raising=False)
    monkeypatch.setenv("HOST_IP", "198.51.100.99")  # Test scripts only.
    sock = probe.return_value
    sock.getsockname.return_value = ("198.51.100.6", 12345)

    assert host_registry.get_host_info() == {"ip": "198.51.100.6"}
    sock.connect.assert_called_once_with(("8.8.8.8", 80))

    sock.connect.side_effect = OSError("no route")
    assert host_registry.get_host_info() == {"ip": "127.0.0.1"}


@pytest.mark.parametrize(
    ("host_id", "expected_ids"),
    [
        ("AUTO", [0, "registered-host", "registered-host"]),
        ("fixed-host", ["fixed-host", "fixed-host"]),
    ],
)
def test_report_ip_shared_by_registration_version_and_heartbeat(
    monkeypatch, probe, post, host_id, expected_ids
):
    monkeypatch.setenv("HOST_ID", host_id)
    monkeypatch.setenv("STP_AGENT_REPORT_IP", "172.30.0.11")
    probe.side_effect = OSError("no route")
    monkeypatch.setattr("backend.agent.system_monitor.collect_system_stats", dict)
    monkeypatch.setattr("backend.agent.device_discovery.discover_devices", lambda adb: [])
    monkeypatch.setattr("backend.agent.device_discovery.list_adb_fork_servers", list)

    identity = bootstrap_process_identity(API_URL)
    # An environment change must not split the identity of a running process.
    monkeypatch.setenv("STP_AGENT_REPORT_IP", "172.30.0.12")
    check_agent_version(API_URL, identity.host_id, [], identity.host_info)
    thread = HeartbeatThread(
        api_url=API_URL,
        host_id=identity.host_id,
        adb_path=identity.adb_path,
        mount_points=[],
        host_info=identity.host_info,
        poll_interval=identity.poll_interval,
    )
    thread.reload_from_settings()
    thread._tick()

    payloads = [call.kwargs["json"] for call in post.call_args_list]
    assert [payload["host_id"] for payload in payloads] == expected_ids
    assert all(payload["host"] == {"ip": "172.30.0.11"} for payload in payloads)
    assert bootstrap_process_identity(API_URL).host_info == {"ip": "172.30.0.12"}
    probe.assert_not_called()


@pytest.mark.parametrize(
    "value",
    [
        "",
        "   ",
        "bad-ip",
        "256.0.0.1",
        "192.0.2.1/24",
        "192.0.2.1:80",
        "::1",
        "0.0.0.0",
        "127.0.0.1",
        "127.1.2.3",
        "224.0.0.1",
        "239.255.255.255",
    ],
)
def test_invalid_report_ip_exits_before_registration(monkeypatch, probe, post, caplog, value):
    monkeypatch.setenv("HOST_ID", "AUTO")
    monkeypatch.setenv("STP_AGENT_REPORT_IP", value)

    with pytest.raises(SystemExit) as exc:
        bootstrap_process_identity(API_URL)

    assert exc.value.code == 2
    assert "STP_AGENT_REPORT_IP" in caplog.text
    probe.assert_not_called()
    post.assert_not_called()
