"""iOS 真机 Mock 直连测试 / iOS real devices reach the MockServer data plane over LAN.

iOS has no adb-reverse equivalent, so the data plane must listen on the host LAN IP
that the device is told to use; the control plane stays loopback-only.
"""

from __future__ import annotations

import socket
import urllib.error
import urllib.request

import pytest

from phone_pilot.ios.proxy import get_host_lan_ip
from phone_pilot.mock.reverse import ReverseManager
from phone_pilot.mock.rules import RequestLog, RuleStore
from phone_pilot.mock.server import MockServer
from phone_pilot.script_api.context import ScriptContext
from phone_pilot.script_api.mock import mock_server_start, mock_server_stop


def _lan_ip_or_skip() -> str:
    ip = get_host_lan_ip()
    if ip == "127.0.0.1":
        pytest.skip("host has no LAN address")
    return ip


def _reachable(host: str, port: int) -> bool:
    try:
        urllib.request.urlopen(f"http://{host}:{port}/probe", timeout=3)
        return True
    except urllib.error.HTTPError:
        return True
    except OSError:
        return False


def _as_ios_real_device(monkeypatch, lan_ip: str) -> None:
    monkeypatch.setattr("phone_pilot.ios.pmd.utils.detect_form_factor", lambda s: "real")
    monkeypatch.setattr("phone_pilot.ios.proxy.get_host_lan_ip", lambda: lan_ip)


def test_default_data_plane_is_loopback_only() -> None:
    lan = _lan_ip_or_skip()
    srv = MockServer(RuleStore(), RequestLog())
    assert srv.start()["ok"]
    try:
        assert _reachable("127.0.0.1", srv.data_port)
        assert not _reachable(lan, srv.data_port)
    finally:
        srv.stop()


def test_ios_real_device_data_plane_reachable_over_lan(monkeypatch) -> None:
    lan = _lan_ip_or_skip()
    _as_ios_real_device(monkeypatch, lan)
    ctx = ScriptContext(platform="ios", device_serial="real-iphone-udid")
    res = mock_server_start(ctx)
    assert res["ok"], res
    try:
        assert res["data_host"] == lan
        assert _reachable(lan, res["data_port"])
        assert not _reachable(lan, res["ctrl_port"])
    finally:
        assert mock_server_stop(ctx)["ok"]


def test_ios_real_device_without_lan_ip_fails_loudly(monkeypatch) -> None:
    _as_ios_real_device(monkeypatch, "127.0.0.1")
    ctx = ScriptContext(platform="ios", device_serial="real-iphone-udid")
    res = mock_server_start(ctx)
    assert res["ok"] is False
    assert res["error"].startswith("ios_real_device_no_lan_ip")
    assert ctx._mock_server is None


def test_ios_simulator_keeps_loopback(monkeypatch) -> None:
    monkeypatch.setattr("phone_pilot.ios.pmd.utils.detect_form_factor", lambda s: "simulator")
    ctx = ScriptContext(platform="ios", device_serial="sim-udid")
    res = mock_server_start(ctx)
    assert res["ok"], res
    try:
        assert res["data_host"] == "127.0.0.1"
        assert _reachable("127.0.0.1", res["data_port"])
    finally:
        mock_server_stop(ctx)


def test_data_bind_failure_releases_ctrl_port() -> None:
    # 203.0.113.0/24 (TEST-NET-3) is never assigned to a local interface.
    srv = MockServer(RuleStore(), RequestLog(), data_host="203.0.113.7")
    res = srv.start()
    assert res["ok"] is False
    assert "data_bind_failed" in res["error"]
    assert not srv.is_running
    assert srv._ctrl_server is None


def test_ios_real_device_teardown_never_runs_adb(monkeypatch) -> None:
    _as_ios_real_device(monkeypatch, "192.168.1.100")
    calls: list[list[str]] = []
    mgr = ReverseManager("real-iphone-udid", platform="ios", runner=lambda cmd, **kw: calls.append(cmd))
    assert mgr.teardown(8090)["ok"]
    assert mgr.remove_all()["ok"]
    assert mgr.list() == []
    assert calls == []


def test_lan_ip_helper_returns_local_interface() -> None:
    lan = _lan_ip_or_skip()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((lan, 0))
