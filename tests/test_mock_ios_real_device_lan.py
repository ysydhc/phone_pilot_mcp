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


def test_render_ios_defaults_template_uses_data_host() -> None:
    from phone_pilot.core.pp_profile import render_ios_defaults_template

    tpl = {"mockUrl": "{mock_host}/sdk/bid", "port": "{mock_port}"}
    assert render_ios_defaults_template(tpl, mock_port=8123) == {
        "mockUrl": "http://127.0.0.1:8123/sdk/bid",
        "port": "8123",
    }
    assert render_ios_defaults_template(tpl, mock_port=8123, data_host="198.51.100.9") == {
        "mockUrl": "http://198.51.100.9:8123/sdk/bid",
        "port": "8123",
    }


def test_scene_restore_replay_mock_binds_lan_ip_and_rewrites_urls(tmp_path) -> None:
    import json
    from phone_pilot.core import scene_restore

    lan = _lan_ip_or_skip()
    (tmp_path / "mock_rules.json").write_text(
        json.dumps([{"method": "GET", "path": "/sdk/bid", "status": 200, "body": {"img": "http://127.0.0.1:8090/media/a.png"}}]),
        encoding="utf-8",
    )
    port = scene_restore._start_replay_mock_server(tmp_path, lambda *a, **kw: None, ctrl_port=0, data_port=0, data_host=lan)
    try:
        assert port > 0
        with urllib.request.urlopen(f"http://{lan}:{port}/sdk/bid", timeout=3) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        assert payload["img"] == f"http://{lan}:{port}/media/a.png"
    finally:
        if scene_restore._REPLAY_MOCK_SERVER is not None:
            scene_restore._REPLAY_MOCK_SERVER.stop()
            scene_restore._REPLAY_MOCK_SERVER = None


def test_restore_scene_ios_real_device_without_lan_ip_fails_loudly(tmp_path, monkeypatch) -> None:
    import json
    from phone_pilot.core import scene_restore

    _as_ios_real_device(monkeypatch, "127.0.0.1")
    (tmp_path / "mock_rules.json").write_text(json.dumps([{"method": "POST", "path": "/sdk/bid", "status": 200, "body": {}}]))
    manifest = {"package": {"name": "com.example.demo"}, "actions": [{"type": "force_stop"}, {"type": "launch"}]}
    with pytest.raises(scene_restore.SceneError) as exc_info:
        scene_restore._restore_scene_ios(
            root=tmp_path,
            m=manifest,
            digest="d0",
            device_serial="00008150-0019750E21E2401C",
            planned_steps=[{"title": "s1", "detail": ""}, {"title": "s2", "detail": ""}, {"title": "s3", "detail": ""}],
            final_step_idx=3,
            output={},
            prefix="",
            emit=lambda *a, **kw: None,
            mode="online",
        )
    assert exc_info.value.code == "ios_real_device_no_lan_ip"
