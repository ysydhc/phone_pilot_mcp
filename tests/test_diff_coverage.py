"""Unit tests for phone_pilot.core.diff_coverage, CLI `cov`, and 4-in-1 HTML report."""

from __future__ import annotations

import http.server
import json
import socketserver
import subprocess
import threading
from pathlib import Path

from phone_pilot.cli import main as cli_main
from phone_pilot.core.diff_coverage import (
    ProbeCoverageClient,
    collect_diff_coverage,
    compute_diff_coverage,
    extract_diff_changed_lines,
    parse_jacoco_xml,
    parse_lcov,
    render_diff_coverage_html,
)
from phone_pilot.core.html_report import generate_html_report


SAMPLE_JAVA = """\
package com.example.demo;

import java.util.List;

public class Calculator {
    // comment line
    public int evaluate(int x) {
        if (x > 10) {
            int bonus = x * 2;
            return bonus + 1;
        }
        if (x < 0) {
            return -1;
        }
        return x;
    }
}
"""

SAMPLE_DIFF = """\
diff --git a/app/src/main/java/com/example/demo/Calculator.java b/app/src/main/java/com/example/demo/Calculator.java
--- a/app/src/main/java/com/example/demo/Calculator.java
+++ b/app/src/main/java/com/example/demo/Calculator.java
@@ -6,0 +6,10 @@
+    // comment line
+    public int evaluate(int x) {
+        if (x > 10) {
+            int bonus = x * 2;
+            return bonus + 1;
+        }
+        if (x < 0) {
+            return -1;
+        }
+        return x;
"""

SAMPLE_JACOCO_XML = """\
<?xml version="1.0" encoding="UTF-8"?>
<report name="demo">
  <package name="com/example/demo">
    <sourcefile name="Calculator.java">
      <line nr="8" mi="0" ci="3" mb="1" cb="1"/>
      <line nr="9" mi="0" ci="4" mb="0" cb="0"/>
      <line nr="10" mi="0" ci="3" mb="0" cb="0"/>
      <line nr="12" mi="3" ci="0" mb="2" cb="0"/>
      <line nr="13" mi="2" ci="0" mb="0" cb="0"/>
      <line nr="15" mi="2" ci="0" mb="0" cb="0"/>
    </sourcefile>
  </package>
</report>
"""

SAMPLE_UNIT_LCOV = """\
TN:
SF:app/src/main/java/com/example/demo/Calculator.java
DA:8,2
DA:12,2
DA:13,1
DA:15,0
BRDA:12,0,0,1
BRDA:12,0,1,1
end_of_record
"""


def test_extract_diff_and_dual_metric_merge(tmp_path: Path):
    changed = extract_diff_changed_lines(tmp_path, diff_text=SAMPLE_DIFF)
    rel = "app/src/main/java/com/example/demo/Calculator.java"
    assert rel in changed
    assert 8 in changed[rel] and 15 in changed[rel]

    e2e_map = parse_jacoco_xml(SAMPLE_JACOCO_XML)
    unit_map = parse_lcov(SAMPLE_UNIT_LCOV)

    report = compute_diff_coverage(
        repo_path=tmp_path,
        e2e_coverage=e2e_map,
        unit_coverage=unit_map,
        diff_text=SAMPLE_DIFF,
        file_contents={rel: SAMPLE_JAVA.splitlines()},
    )
    summary = report["summary"]
    # Executable lines in diff: L7 (method decl), L8, L9, L10, L12, L13, L15 (L6 comment, L11/L14 braces skipped)
    assert summary["executable_lines"] == 7
    assert summary["e2e_covered_lines"] == 3  # L8, L9, L10
    assert summary["merged_covered_lines"] == 5  # + L12, L13 from unit LCOV
    assert summary["uncovered_line_count"] == 2  # L7, L15
    assert summary["e2e_diff_pct"] == 42.9
    assert summary["merged_diff_pct"] == 71.4

    # Check uncovered hunks include enclosing context
    hunks = report["uncovered_hunks"]
    assert len(hunks) >= 1
    l15_hunk = [h for h in hunks if 15 in h["lines"]][0]
    assert "if (x < 0)" in l15_hunk["enclosing_if"] or "evaluate" in l15_hunk["enclosing_if"]

    html = render_diff_coverage_html(report)
    assert "42.9%" in html
    assert "71.4%" in html
    assert "Calculator.java" in html


def test_probe_http_client_binary_and_disabled_graceful(tmp_path: Path):
    state = {"enabled": True, "ext_called": ""}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):
            if self.path == "/pp/v1/ping":
                body = json.dumps(
                    {
                        "ok": True,
                        "protocol": "pp/v1",
                        "platform": "android",
                        "coverage_capable": state["enabled"],
                        "extensions": ["echo"],
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length).decode("utf-8", errors="replace")
            if self.path.startswith("/pp/v1/coverage/dump"):
                if state["enabled"]:
                    payload = b"\x01\xc0\xc0FAKE_EXEC_DATA"
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("X-PP-Coverage-Format", "jacoco-exec")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                else:
                    body = json.dumps(
                        {"ok": True, "enabled": False, "reason": "jacoco_runtime_not_present"}
                    ).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
            elif self.path == "/pp/v1/ext/echo":
                state["ext_called"] = raw_body
                body = json.dumps({"ok": True, "echo": raw_body}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

    with socketserver.TCPServer(("127.0.0.1", 0), Handler) as srv:
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            client = ProbeCoverageClient(host="127.0.0.1", port=port)
            ping = client.ping()
            assert ping["ok"] is True
            assert ping["protocol"] == "pp/v1"

            out_exec = tmp_path / "cov.exec"
            res = client.dump_coverage(out_exec)
            assert res["ok"] is True
            assert res["enabled"] is True
            assert res["format"] == "jacoco-exec"
            assert out_exec.read_bytes() == b"\x01\xc0\xc0FAKE_EXEC_DATA"

            ext = client.call_extension("echo", {"hello": "world"})
            assert ext["ok"] is True
            assert "world" in state["ext_called"]

            state["enabled"] = False
            disabled = client.dump_coverage(tmp_path / "cov2.exec")
            assert disabled["ok"] is True
            assert disabled["enabled"] is False
            assert disabled["reason"] == "jacoco_runtime_not_present"
        finally:
            srv.shutdown()


def test_cli_collect_and_html_report_4in1_integration(tmp_path: Path):
    # Initialize a tiny git repo with 1 modified file
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=repo, check=True)
    src = repo / "app/src/main/java/com/example/demo/Calculator.java"
    src.parent.mkdir(parents=True)
    src.write_text("package com.example.demo;\npublic class Calculator {}\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    # Modify file
    src.write_text(SAMPLE_JAVA, encoding="utf-8")
    xml_path = tmp_path / "e2e.xml"
    xml_path.write_text(SAMPLE_JACOCO_XML, encoding="utf-8")
    unit_lcov = tmp_path / "unit.lcov"
    unit_lcov.write_text(SAMPLE_UNIT_LCOV, encoding="utf-8")

    run_dir = tmp_path / ".recordings" / "runs" / "demo_run_01"
    run_dir.mkdir(parents=True)
    (run_dir / "run_meta.json").write_text(
        json.dumps(
            {
                "run_id": "demo_run_01",
                "script_name": "cov_test",
                "status": "passed",
                "started_at": "2026-12-10T12:00:00",
                "duration_ms": 1200,
                "steps": {"total": 1, "passed": 1, "failed": 0},
                "artifacts": {
                    "screenshots": 0,
                    "screen_recordings": 0,
                    "logcat_dumps": 0,
                    "meminfo_snapshots": 0,
                },
            }
        ),
        encoding="utf-8",
    )

    html_out = tmp_path / "diff_cov.html"
    json_out = tmp_path / "diff_cov.json"
    rc = cli_main(
        [
            "cov",
            "collect",
            "--platform",
            "android",
            "--repo",
            str(repo),
            "--base",
            "HEAD",
            "--jacoco-xml",
            str(xml_path),
            "--merge-lcov",
            str(unit_lcov),
            "--out",
            str(html_out),
            "--json-out",
            str(json_out),
            "--run-dir",
            str(run_dir),
        ]
    )
    assert rc == 0
    assert html_out.is_file()
    assert json_out.is_file()
    assert (run_dir / "diff_coverage.json").is_file()

    # Verify threshold gate returns exit 2 when min_diff_cov is not met
    rc_gate = cli_main(
        [
            "cov",
            "collect",
            "--platform",
            "android",
            "--repo",
            str(repo),
            "--base",
            "HEAD",
            "--jacoco-xml",
            str(xml_path),
            "--min-diff-cov",
            "99.0",
        ]
    )
    assert rc_gate == 2

    # Generate 4-in-1 RunSession HTML report and assert diff coverage section is rendered
    report_html = generate_html_report(run_dir)
    content = report_html.read_text(encoding="utf-8")
    assert "增量代码覆盖率" in content
    assert "Calculator.java" in content
    assert "真机增量代码覆盖率" in content
