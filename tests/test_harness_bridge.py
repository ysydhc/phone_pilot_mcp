"""Unit tests for cross-platform AppHarnessClient (`phone_pilot.core.harness_bridge`)."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any
from unittest.mock import MagicMock, patch

from phone_pilot.core.harness_bridge import AppHarnessClient


class _MockAppHarnessHandler(BaseHTTPRequestHandler):
    state: dict[str, Any] = {"env": "normal", "slot": "home", "resets": 0}

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, code: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.path.startswith("/uacp/v1/ping"):
            self._send_json(200, {"ok": True, "protocol": "uacp/1.0", "pid": 4242, "env": self.state["env"]})
        elif self.path.startswith("/uacp/v1/diagnostics"):
            self._send_json(200, {"ok": True, "nodes_triggered": ["request", "impression"]})
        elif self.path.startswith("/uacp/v1/ui_anchors"):
            self._send_json(200, {"ok": True, "anchors": {"@btn.close": {"x": 350, "y": 60}}})
        else:
            self._send_json(404, {"ok": False, "error": "not_found"})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
        if self.path == "/uacp/v1/reset":
            self.state["resets"] += 1
            if "env" in payload:
                self.state["env"] = payload["env"]
            self._send_json(200, {"ok": True, "resets": self.state["resets"], "env": self.state["env"]})
        elif self.path == "/uacp/v1/configure":
            if "env" in payload:
                self.state["env"] = payload["env"]
            self._send_json(200, {"ok": True, "env": self.state["env"]})
        elif self.path == "/uacp/v1/navigate":
            self.state["slot"] = payload.get("slot", "home")
            self._send_json(200, {"ok": True, "slot": self.state["slot"]})
        else:
            self._send_json(404, {"ok": False, "error": "not_found"})


def test_ios_simulator_loopback_rpc_roundtrip() -> None:
    server = HTTPServer(("127.0.0.1", 0), _MockAppHarnessHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        client = AppHarnessClient(
            platform="ios",
            device_serial="872D400E-B7C7-44A9-B74B-943F7930C05F",
            remote_port=port,
        )
        ping = client.wait_ready(timeout_s=2.0)
        assert ping["ok"] is True
        assert ping["pid"] == 4242

        rst = client.reset(env="test", mock_host="http://127.0.0.1:18090")
        assert rst["ok"] is True
        assert rst["env"] == "test"

        nav = client.navigate("video_slot", auto_action="load_show")
        assert nav["ok"] is True
        assert nav["slot"] == "video_slot"

        diag = client.diagnostics(slot_type="video_slot")
        assert diag["ok"] is True
        assert "impression" in diag["nodes_triggered"]

        anc = client.ui_anchors()
        assert anc["ok"] is True
        assert anc["anchors"]["@btn.close"]["x"] == 350
    finally:
        server.shutdown()
        server.server_close()


def test_android_and_harmony_port_forward_commands() -> None:
    with patch("subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        c_and = AppHarnessClient(platform="android", device_serial="SER123", remote_port=18999, local_port=28999)
        tun = c_and.ensure_tunnel()
        assert tun["ok"] is True
        assert tun["mode"] == "adb_forward"
        c_and.close_tunnel()
        calls = [c.args[0] for c in mock_run.call_args_list]
        assert calls[0] == ["adb", "-s", "SER123", "forward", "tcp:28999", "tcp:18999"]
        assert calls[1] == ["adb", "-s", "SER123", "forward", "--remove", "tcp:28999"]

    with patch("subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        c_oh = AppHarnessClient(platform="harmony", device_serial="OH999", remote_port=18999, local_port=29999)
        tun = c_oh.ensure_tunnel()
        assert tun["ok"] is True
        assert tun["mode"] == "hdc_fport"
        c_oh.close_tunnel()
        calls = [c.args[0] for c in mock_run.call_args_list]
        assert calls[0] == ["hdc", "-t", "OH999", "fport", "tcp:29999", "tcp:18999"]
        assert calls[1] == ["hdc", "-t", "OH999", "fport", "rm", "tcp:29999", "tcp:18999"]


def test_ios_real_device_iproxy_syntax_reuse_and_early_exit() -> None:
    real_udid = "00008110-001234567890001E"

    with patch("shutil.which", return_value="iproxy"), patch("subprocess.Popen") as mock_popen, patch("time.sleep"):
        live_proc = MagicMock()
        live_proc.poll.return_value = None
        mock_popen.return_value = live_proc

        client = AppHarnessClient(platform="ios", device_serial=real_udid, remote_port=18999, local_port=28111)
        tun1 = client.ensure_tunnel()
        assert tun1["ok"] is True
        assert tun1["mode"] == "iproxy"
        assert mock_popen.call_args_list[0].args[0] == ["iproxy", "-u", real_udid, "28111:18999"]

        # Calling ensure_tunnel() again reuses the live process rather than leaking a second iproxy
        tun2 = client.ensure_tunnel()
        assert tun2["ok"] is True
        assert tun2["mode"] == "iproxy_reused"
        assert mock_popen.call_count == 1

        client.close_tunnel()
        live_proc.terminate.assert_called_once()

    with patch("shutil.which", return_value="iproxy"), patch("subprocess.Popen") as mock_popen, patch("time.sleep"):
        dead_proc = MagicMock()
        dead_proc.poll.return_value = 1
        dead_proc.returncode = 1
        mock_popen.return_value = dead_proc

        client_fail = AppHarnessClient(platform="ios", device_serial=real_udid, remote_port=18999, local_port=28112)
        tun_fail = client_fail.ensure_tunnel()
        assert tun_fail["ok"] is False
        assert tun_fail["error"] == "iproxy_exited_early"
        assert client_fail._forwarded is False


def test_forwarding_binary_missing_or_timeout_returns_structured_error() -> None:
    import subprocess as sp

    with patch("subprocess.run", side_effect=FileNotFoundError("adb missing")):
        c = AppHarnessClient(platform="android", device_serial="SER1", local_port=28200)
        res = c.ping()
        assert res["ok"] is False
        assert res["error"] == "adb_not_found"

    with patch("subprocess.run", side_effect=sp.TimeoutExpired(cmd=["hdc"], timeout=5)):
        c_oh = AppHarnessClient(platform="harmony", device_serial="OH1", local_port=28201)
        res_oh = c_oh.ping()
        assert res_oh["ok"] is False
        assert res_oh["error"] == "hdc_fport_timeout"
