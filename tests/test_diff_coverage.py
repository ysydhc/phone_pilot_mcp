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


def test_denominator_hygiene_excludes_tests_headers_interfaces_and_includes_untracked(tmp_path: Path):
    """Verify the 4 accuracy fixes: exclude test files, skip non-executable decls, include untracked prod files, and auto-discover iOS binaries."""
    from phone_pilot.core.diff_coverage import (
        is_test_source_path,
        resolve_ios_coverage_binaries,
    )

    assert is_test_source_path("sample_lib_sdk/src/test/java/cc/demo/SampleBannerViewTest.java") is True
    assert is_test_source_path("Tests/SampleBannerHtmlRendererTests.m") is True
    assert is_test_source_path("test/test_api/src/main/java/cc/demo/CloudConfigRegistry.java") is True
    assert is_test_source_path("sample_lib_sdk/src/main/java/cc/demo/SampleBannerView.java") is False

    # Build a git repo with tracked prod + tracked test + header + Java interface + untracked new prod + untracked new test
    repo = tmp_path / "sdk_repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=repo, check=True)

    prod_m = repo / "SDK/Core/SampleBannerRequestInfo.m"
    prod_h = repo / "SDK/Core/SampleBannerRequestInfo.h"
    java_iface = repo / "SDK/Api/IAdRequestParam.java"
    old_test = repo / "Tests/SampleBannerTests.m"
    for p in (prod_m, prod_h, java_iface, old_test):
        p.parent.mkdir(parents=True, exist_ok=True)
    prod_m.write_text("// base\n", encoding="utf-8")
    prod_h.write_text("// base h\n", encoding="utf-8")
    java_iface.write_text("public interface IAdRequestParam {}\n", encoding="utf-8")
    old_test.write_text("// base test\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    # 1) Modify tracked `.m` (including an internal `@interface` forward decl + `NSString *const` constant + real logic)
    prod_m.write_text(
        "@interface SampleAdRequestInfo (Forward)\n"
        "- (NSDictionary *)getAdUnitProperty;\n"
        "@end\n"
        "NSString *const kSampleKeySupportWeb = @\"support_web\";\n"
        "@implementation SampleBannerRequestInfo\n"
        "- (int)computeFlag:(BOOL)on {\n"
        "    if (on) {\n"
        "        return 1;\n"
        "    }\n"
        "    return 0;\n"
        "}\n"
        "@end\n",
        encoding="utf-8",
    )
    # 2) Modify pure declaration `.h` header and Java `interface` + `static final` constants
    prod_h.write_text(
        "@interface SampleBannerRequestInfo : NSObject\n"
        "- (BOOL)isHtmlCreative;\n"
        "- (instancetype)initWithWidth:(int)w\n"
        "                       height:(int)h;\n"
        "@end\n",
        encoding="utf-8",
    )
    java_iface.write_text(
        "public interface IAdRequestParam {\n"
        "    public static final String SUPPORT_WEB = \"support_web\";\n"
        "    int getLogicalWidthDp();\n"
        "}\n",
        encoding="utf-8",
    )
    # 3) Modify tracked test file AND add untracked new test file (both MUST be excluded!)
    old_test.write_text("void testSomething() { assert(1 == 1); }\n", encoding="utf-8")
    new_test = repo / "src/test/java/cc/demo/NewRendererTest.java"
    new_test.parent.mkdir(parents=True, exist_ok=True)
    new_test.write_text("public class NewRendererTest { void t() { int a = 1; } }\n", encoding="utf-8")

    # 4) Add brand-new untracked production file (MUST be included automatically when diffing working tree!)
    new_prod = repo / "SDK/Renderer/SampleBannerHtmlRenderer.m"
    new_prod.parent.mkdir(parents=True, exist_ok=True)
    new_prod.write_text(
        "@implementation SampleBannerHtmlRenderer\n"
        "- (void)mount {\n"
        "    int x = 42;\n"
        "}\n"
        "@end\n",
        encoding="utf-8",
    )

    lcov_txt = (
        "TN:\n"
        "SF:SDK/Core/SampleBannerRequestInfo.m\n"
        "DA:7,5\n"
        "DA:8,5\n"
        "DA:10,0\n"
        "end_of_record\n"
        "TN:\n"
        "SF:SDK/Renderer/SampleBannerHtmlRenderer.m\n"
        "DA:3,2\n"
        "end_of_record\n"
    )
    lcov_p = tmp_path / "merged.lcov"
    lcov_p.write_text(lcov_txt, encoding="utf-8")
    json_out = tmp_path / "clean_cov.json"
    rc = cli_main(
        [
            "cov",
            "collect",
            "--platform",
            "ios",
            "--repo",
            str(repo),
            "--base",
            "HEAD",
            "--lcov-file",
            str(lcov_p),
            "--json-out",
            str(json_out),
        ]
    )
    assert rc == 0
    rep = json.loads(json_out.read_text(encoding="utf-8"))
    reported_files = {f["file"] for f in rep["files"]}
    # Only the 2 real production implementation files appear; tests, `.h`, and pure Java interface are all excluded!
    assert reported_files == {"SDK/Core/SampleBannerRequestInfo.m", "SDK/Renderer/SampleBannerHtmlRenderer.m"}
    # Only L10 (`return 0;`) in `SampleBannerRequestInfo.m` is uncovered; L2 forward decl & L4 `NSString *const` are NOT false red lines!
    assert rep["summary"]["uncovered_line_count"] == 1
    assert rep["uncovered_hunks"][0]["file"] == "SDK/Core/SampleBannerRequestInfo.m"
    assert rep["uncovered_hunks"][0]["lines"] == [10]

    # 5) Verify `resolve_ios_coverage_binaries` auto-discovers instrumented sibling `.app` + `.framework` and skips uninstrumented pods
    prod_dir = tmp_path / "Build" / "Products" / "Debug-iphonesimulator"
    sdk_fw = prod_dir / "SampleAdSDK.framework" / "SampleAdSDK"
    demo_app = prod_dir / "SampleZzDemoApp.app" / "SampleZzDemoApp"
    third_party_fw = prod_dir / "SampleZzDemoApp.app" / "Frameworks" / "ThirdPartyAds.framework" / "ThirdPartyAds"
    for b in (sdk_fw, demo_app, third_party_fw):
        b.parent.mkdir(parents=True, exist_ok=True)
    sdk_fw.write_bytes(b"\xcf\xfa\xed\xfe__llvm_covmap_sdk")
    demo_app.write_bytes(b"\xcf\xfa\xed\xfe__llvm_covmap_demo")
    third_party_fw.write_bytes(b"\xcf\xfa\xed\xfe_plain_closed_source_binary")

    bins = resolve_ios_coverage_binaries(sdk_fw.parent)
    assert bins == [sdk_fw.resolve(), demo_app.resolve()]

    # 6) Verify edge cases: `@protocol Foo;`, runtime static initializer, Kotlin interface `= expr`, inline `.h`, 1-line interface
    edge_rep = compute_diff_coverage(
        repo_path=tmp_path,
        changed_lines={
            "SDK/ForwardProto.m": {1, 2, 3, 4},
            "SDK/RuntimeInit.java": {1, 2, 3, 4, 5},
            "SDK/KtIface.kt": {1, 2, 3},
            "SDK/InlineMath.h": {1, 2, 3, 4},
        },
        file_contents={
            "SDK/ForwardProto.m": [
                "@protocol SampleDelegate;",
                "@implementation SampleWorker",
                "- (int)work { return 7; }",
                "@end",
            ],
            "SDK/RuntimeInit.java": [
                "public class RuntimeInit {",
                "    interface Listener { void call(); }",
                "    public static final int CONST_VAL = 10;",
                "    public static int dynamicVal = readConfig();",
                "}",
            ],
            "SDK/KtIface.kt": [
                "interface KtIface {",
                "    fun abstractOp(): Int",
                "    fun defaultOp(): Int = computeDefault()",
                "}",
            ],
            "SDK/InlineMath.h": [
                "int declaredOnly(int x);",
                "static inline int clampPos(int x) {",
                "    return x > 0 ? x : 0;",
                "}",
            ],
        },
        trust_symbolizer_lines=False,
    )
    uncov_by_file = {f["file"]: f["uncovered_lines"] for f in edge_rep["files"]}
    assert uncov_by_file["SDK/ForwardProto.m"] == [3]
    assert uncov_by_file["SDK/RuntimeInit.java"] == [1, 4]
    assert uncov_by_file["SDK/KtIface.kt"] == [3]
    assert uncov_by_file["SDK/InlineMath.h"] == [2, 3]


def test_render_diff_coverage_html_default_closed_hunks_and_uncov_context_filter(tmp_path: Path):
    """Verify UI enhancements: closed-by-default hunks summary, collapsible files, ±3 context filter, and tall pane."""
    src_lines = [f"    int line_{i} = {i};" for i in range(1, 21)]
    src_lines[0] = "    private int mClickCount;"  # uninitialized field -> non-executable
    e2e_lcov = parse_lcov(
        "TN:\nSF:SDK/BigService.java\n"
        + "".join(f"DA:{i},3\n" for i in range(2, 21) if i != 12)
        + "DA:12,0\nend_of_record\n"
    )
    rep = compute_diff_coverage(
        repo_path=tmp_path,
        e2e_coverage=e2e_lcov,
        changed_lines={"SDK/BigService.java": set(range(1, 21))},
        file_contents={"SDK/BigService.java": src_lines},
    )
    assert rep["summary"]["uncovered_line_count"] == 1
    html_txt = render_diff_coverage_html(rep)
    # 1) Hunks summary is closed by default (`<details class="hunks-card">` without `open`)
    assert '<details class="hunks-card">' in html_txt
    assert '<details class="hunks-card" open' not in html_txt
    # 2) File cards are collapsible `<details class="file-card"` and support `mode-uncov-ctx` + ±3 context rows
    assert '<details class="file-card"' in html_txt
    assert "setDiffLineMode('uncov-ctx')" in html_txt
    assert "row-fold-sep" in html_txt
    assert 'id="fcard-0-L9" data-near-uncov="1"' in html_txt
    assert 'id="fcard-0-L15" data-near-uncov="1"' in html_txt
    assert 'id="fcard-0-L3" data-near-uncov="0"' in html_txt
    # 3) Tall resizable code scroll pane (`max-height:780px` + `cycleCodePaneHeight`)
    assert "max-height:780px" in html_txt
    assert "cycleCodePaneHeight()" in html_txt

    # 4) Sparse diff ({1, 10, 20}, only L10 uncovered): L7..L13 hydrated & near=1, L1 and L20 remain near=0
    sparse_cov = parse_lcov("TN:\nSF:SDK/BigService.java\nDA:2,1\nDA:10,0\nDA:20,1\nend_of_record\n")
    sparse_rep = compute_diff_coverage(
        repo_path=tmp_path,
        e2e_coverage=sparse_cov,
        changed_lines={"SDK/BigService.java": {2, 10, 20}},
        file_contents={"SDK/BigService.java": src_lines},
    )
    sparse_html = render_diff_coverage_html(sparse_rep)
    assert 'id="fcard-0-L7" data-near-uncov="1"' in sparse_html
    assert 'id="fcard-0-L13" data-near-uncov="1"' in sparse_html
    assert 'id="fcard-0-L2" data-near-uncov="0"' in sparse_html
    assert 'id="fcard-0-L20" data-near-uncov="0"' in sparse_html


def _pack_macho_slice(*, is_64: bool, endian: str, section_names: list[bytes]) -> bytes:
    import struct

    magic = 0xFEEDFACF if is_64 else 0xFEEDFACE
    lc_seg = 0x19 if is_64 else 0x1
    nsects = len(section_names)
    if is_64:
        cmdsize = 72 + 80 * nsects
        hdr = struct.pack(f"{endian}IIIIIIII", magic, 0x0100000C, 0, 0x2, 1, cmdsize, 0, 0)
        seg = struct.pack(
            f"{endian}II16sQQQQiiII",
            lc_seg,
            cmdsize,
            b"__TEXT".ljust(16, b"\x00"),
            0x100000000,
            65536,
            0,
            65536,
            7,
            5,
            nsects,
            0,
        )
        sects = b"".join(
            struct.pack(
                f"{endian}16s16sQQIIIIIIII",
                s[:16].ljust(16, b"\x00"),
                b"__LLVM_COV".ljust(16, b"\x00"),
                0,
                64,
                4096,
                4,
                0,
                0,
                0,
                0,
                0,
                0,
            )
            for s in section_names
        )
    else:
        cmdsize = 56 + 68 * nsects
        hdr = struct.pack(f"{endian}IIIIIII", magic, 0x7, 0, 0x2, 1, cmdsize, 0)
        seg = struct.pack(
            f"{endian}II16sIIIIiiII",
            lc_seg,
            cmdsize,
            b"__TEXT".ljust(16, b"\x00"),
            0x1000,
            65536,
            0,
            65536,
            7,
            5,
            nsects,
            0,
        )
        sects = b"".join(
            struct.pack(
                f"{endian}16s16sIIIIIIIII",
                s[:16].ljust(16, b"\x00"),
                b"__LLVM_COV".ljust(16, b"\x00"),
                0,
                64,
                4096,
                4,
                0,
                0,
                0,
                0,
                0,
            )
            for s in section_names
        )
    return hdr + seg + sects + (b"\x00" * 512)


def test_macho_covmap_header_parser_thin_fat_mmap_and_low_heap(tmp_path: Path, monkeypatch):
    """Verify 64/32-bit LE/BE Mach-O, Universal Fat slices, mmap fallback, and <32KB heap on 100MB+ Mach-O."""
    import struct
    import tracemalloc

    from phone_pilot.core.diff_coverage import _macho_has_llvm_covmap

    monkeypatch.setattr(
        Path,
        "read_bytes",
        lambda self: (_ for _ in ()).throw(AssertionError("read_bytes forbidden in _macho_has_llvm_covmap")),
    )

    # 1) 64-bit & 32-bit, little-endian & big-endian thin Mach-O slices
    for is_64 in (True, False):
        for endian in ("<", ">"):
            cov_p = tmp_path / f"macho_{64 if is_64 else 32}_{'le' if endian == '<' else 'be'}_cov.bin"
            cov_p.write_bytes(_pack_macho_slice(is_64=is_64, endian=endian, section_names=[b"__text", b"__llvm_covfun"]))
            assert _macho_has_llvm_covmap(cov_p) is True

            plain_p = tmp_path / f"macho_{64 if is_64 else 32}_{'le' if endian == '<' else 'be'}_plain.bin"
            plain_p.write_bytes(_pack_macho_slice(is_64=is_64, endian=endian, section_names=[b"__text", b"__const"]))
            assert _macho_has_llvm_covmap(plain_p) is False

    # 2) Universal Fat Binary (`FAT_MAGIC` big-endian & `FAT_CIGAM` little-endian) with 2 slices
    slice_plain = _pack_macho_slice(is_64=True, endian="<", section_names=[b"__text"])
    slice_cov = _pack_macho_slice(is_64=True, endian="<", section_names=[b"__text", b"__llvm_covmap"])
    off1 = 4096
    off2 = 8192
    for fat_endian, fat_name in ((">", "fat_be"), ("<", "fat_le")):
        fat_hdr = struct.pack(
            f"{fat_endian}II",
            0xCAFEBABE,
            2,
        ) + struct.pack(
            f"{fat_endian}IIIII",
            0x01000007,
            3,
            off1,
            len(slice_plain),
            12,
        ) + struct.pack(
            f"{fat_endian}IIIII",
            0x0100000C,
            0,
            off2,
            len(slice_cov),
            12,
        )
        blob = bytearray(off2 + len(slice_cov))
        blob[: len(fat_hdr)] = fat_hdr
        blob[off1 : off1 + len(slice_plain)] = slice_plain
        blob[off2 : off2 + len(slice_cov)] = slice_cov
        fat_p = tmp_path / f"{fat_name}.bin"
        fat_p.write_bytes(bytes(blob))
        assert _macho_has_llvm_covmap(fat_p) is True

    # 3) Non-Mach-O / Java `.class` (`0xCAFEBABE` + major version 55) falls back to read-only mmap
    java_cls = tmp_path / "Fake.class"
    java_cls.write_bytes(b"\xca\xfe\xba\xbe\x00\x00\x00\x37_not_a_fat_binary")
    assert _macho_has_llvm_covmap(java_cls) is False

    non_macho_cov = tmp_path / "custom_blob.bin"
    non_macho_cov.write_bytes(b"CUSTOM_ARCHIVE\x00__llvm_covmap\x00")
    assert _macho_has_llvm_covmap(non_macho_cov) is True

    # 4) 104 MB Mach-O binary: peak Python heap allocation MUST stay strictly < 32 KB
    big_uninst = tmp_path / "big_104mb_uninst.bin"
    hdr_blob = _pack_macho_slice(is_64=True, endian="<", section_names=[b"__text", b"__data"])
    with big_uninst.open("wb") as f:
        f.write(hdr_blob)
        f.truncate(104 * 1024 * 1024)

    big_inst = tmp_path / "big_104mb_inst.bin"
    hdr_cov_blob = _pack_macho_slice(is_64=True, endian="<", section_names=[b"__text", b"__llvm_covmap"])
    with big_inst.open("wb") as f:
        f.write(hdr_cov_blob)
        f.truncate(104 * 1024 * 1024)

    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        assert _macho_has_llvm_covmap(big_uninst) is False
        _, peak_u = tracemalloc.get_traced_memory()
        tracemalloc.reset_peak()
        assert _macho_has_llvm_covmap(big_inst) is True
        _, peak_i = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak_u < 32 * 1024, f"Expected <32KB heap peak, got {peak_u} bytes"
    assert peak_i < 32 * 1024, f"Expected <32KB heap peak, got {peak_i} bytes"


def test_cov_and_all_cli_subcommands_help_format_cleanly(capsys):
    """Ensure all CLI --help flags (especially `cov collect --help` with `%`) render cleanly on Python 3.13+."""
    import pytest

    for help_argv in (
        ["--help"],
        ["cov", "--help"],
        ["cov", "ping", "--help"],
        ["cov", "collect", "--help"],
        ["gc", "--help"],
        ["runs", "gc", "--help"],
        ["cache", "gc", "--help"],
        ["dashboard", "--help"],
    ):
        with pytest.raises(SystemExit) as exc_info:
            cli_main(help_argv)
        assert exc_info.value.code == 0, f"Unexpected exit code for {help_argv}: {exc_info.value.code}"

    captured = capsys.readouterr().out
    assert "Fail with exit 2 if merged diff % < threshold." in captured




