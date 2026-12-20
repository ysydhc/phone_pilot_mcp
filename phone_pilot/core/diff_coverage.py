"""Real-device & merged Diff Code Coverage engine (zero business coupling).

Provides:
- Neutral HTTP probe client (`/pp/v1/ping`, `/pp/v1/coverage/dump`, `/pp/v1/ext/<action>`)
- Symbolizers for Android JaCoCo `.exec` -> XML and iOS LLVM `.profraw` -> LCOV
- Parsers for LCOV and JaCoCo XML line/branch coverage
- `git diff -U0` changed executable line extractor with enclosing branch context
- Dual-metric Diff Coverage calculator (Real-device E2E Diff % & E2E + Unit Merged Diff %)
- Standalone offline HTML renderer & RunSession report integration
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import html as _html
import json
import mmap
import os
import re
import shutil
import struct
import subprocess
import tempfile
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Optional


DEFAULT_PROBE_PORT = 18999
DEFAULT_PROBE_HOST = "127.0.0.1"
PROTOCOL_PREFIX = "/pp/v1"

_CODE_EXTENSIONS = {
    ".java",
    ".kt",
    ".kts",
    ".m",
    ".mm",
    ".h",
    ".c",
    ".cc",
    ".cpp",
    ".swift",
    ".py",
    ".go",
    ".js",
    ".ts",
    ".tsx",
    ".jsx",
}

_NON_EXEC_PREFIXES = (
    "//",
    "/*",
    "*",
    "*/",
    "#import",
    "#include",
    "#pragma",
    "#if",
    "#ifdef",
    "#ifndef",
    "#else",
    "#elif",
    "#endif",
    "#define",
    "import ",
    "package ",
    "@Override",
    "@Nullable",
    "@NonNull",
    "@SuppressWarnings",
    "@Deprecated",
    "@interface",
    "@protocol",
    "@implementation",
    "@end",
    "@property",
    "@synthesize",
    "@dynamic",
    "@class",
)

_PURE_PUNCT_RE = re.compile(r"^[\s\{\}\(\)\[\];,:]+$")
_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_CONTROL_FLOW_RE = re.compile(
    r"^\s*(?:else\s+if|if|switch|case|catch|for|while|guard|when)\b"
)
_METHOD_DECL_RE = re.compile(
    r"^\s*(?:[-+]\s*\([^)]+\)|(?:public|private|protected|internal|static|final|synchronized|override|fun|def|func)\b)"
)
_COMPILE_TIME_CONST_RE = re.compile(
    r"^\s*(?:"
    r"(?:(?:public|private|protected)\s+)?(?:static\s+final|final\s+static)\s+"
    r"(?:int|long|boolean|float|double|byte|short|char|String)\s+[A-Za-z0-9_]+\s*=\s*"
    r"(?:\"[^\"\\]*(?:\\.[^\"\\]*)*\"|'[^'\\]*(?:\\.[^'\\]*)*'|true|false|-?(?:0[xX][0-9a-fA-F_]+[lL]?|[0-9][0-9_]*(?:\.[0-9_]+)?[lLfFdD]?))\s*;"
    r"|(?:extern\s+|static\s+)?NSString\s*\*\s*const\s+[A-Za-z0-9_]+\s*=\s*@\"[^\"]*\"\s*;"
    r")\s*$"
)
_TEST_DIR_SEGMENTS = {"test", "tests", "androidtest", "__tests__", "uitests"}
_TEST_FILE_PATTERNS = (
    re.compile(r".*(?:Test|Tests|Spec)\.(?:java|kt|m|mm|swift)$"),
    re.compile(r"^(?:test_.*|.*_test)\.py$"),
    re.compile(r".*_test\.go$"),
    re.compile(r".*\.(?:test|spec)\.(?:js|jsx|ts|tsx)$"),
)


def is_test_source_path(rel_path: str) -> bool:
    """Return True when `rel_path` belongs to a unit/UI test suite or test-only fixture tree."""
    norm = rel_path.replace("\\", "/").lstrip("./")
    if not norm:
        return False
    parts = [p for p in norm.split("/") if p]
    for part in parts[:-1]:
        low = part.lower()
        if low in _TEST_DIR_SEGMENTS or low.endswith("tests") or low.startswith("test_"):
            return True
    fname = parts[-1]
    return any(pat.match(fname) for pat in _TEST_FILE_PATTERNS)


_MACHO_THIN_MAGICS: dict[bytes, tuple[str, bool]] = {
    b"\xcf\xfa\xed\xfe": ("<", True),   # MH_MAGIC_64 (64-bit little-endian)
    b"\xfe\xed\xfa\xcf": (">", True),   # MH_CIGAM_64 (64-bit big-endian)
    b"\xce\xfa\xed\xfe": ("<", False),  # MH_MAGIC    (32-bit little-endian)
    b"\xfe\xed\xfa\xce": (">", False),  # MH_CIGAM    (32-bit big-endian)
}
_MACHO_FAT_MAGICS: dict[bytes, tuple[str, bool]] = {
    b"\xca\xfe\xba\xbe": (">", False),  # FAT_MAGIC    (32-bit universal header)
    b"\xbe\xba\xfe\xca": ("<", False),  # FAT_CIGAM    (byte-swapped 32-bit universal)
    b"\xca\xfe\xba\xbf": (">", True),   # FAT_MAGIC_64 (64-bit universal header)
    b"\xbf\xba\xfe\xca": ("<", True),   # FAT_CIGAM_64 (byte-swapped 64-bit universal)
}
_LC_SEGMENT = 0x1
_LC_SEGMENT_64 = 0x19
_MAX_MACHO_CMDS_BYTES = 4 * 1024 * 1024
_MAX_FAT_ARCHES = 32
_LLVM_COV_SECTIONS = (b"__llvm_covmap", b"__llvm_covfun")


def _macho_slice_has_llvm_covmap(f: Any, slice_offset: int, slice_size: int) -> bool | None:
    """Inspect a thin Mach-O slice's load commands for LLVM coverage sections.

    Returns True/False when the slice has a structurally valid Mach-O header and
    load command table, or None when non-standard/truncated so caller can fallback.
    """
    if slice_size < 28:
        return None
    f.seek(slice_offset)
    magic = f.read(4)
    spec = _MACHO_THIN_MAGICS.get(magic)
    if spec is None:
        return None
    endian, is_64 = spec
    hdr_size = 32 if is_64 else 28
    if slice_size < hdr_size:
        return None
    hdr_rest = f.read(hdr_size - 4)
    if len(hdr_rest) != hdr_size - 4:
        return None
    ncmds, sizeofcmds = struct.unpack_from(f"{endian}II", hdr_rest, 12)
    if (
        ncmds == 0
        or sizeofcmds == 0
        or sizeofcmds > _MAX_MACHO_CMDS_BYTES
        or hdr_size + sizeofcmds > slice_size
    ):
        return None
    cmds_buf = f.read(sizeofcmds)
    if len(cmds_buf) != sizeofcmds:
        return None

    pos = 0
    saw_segment = False
    for _ in range(ncmds):
        if pos + 8 > sizeofcmds:
            return None
        cmd, cmdsize = struct.unpack_from(f"{endian}II", cmds_buf, pos)
        if cmdsize < 8 or pos + cmdsize > sizeofcmds:
            return None
        if is_64 and cmd == _LC_SEGMENT_64:
            if cmdsize < 72:
                return None
            nsects = struct.unpack_from(f"{endian}I", cmds_buf, pos + 64)[0]
            if 72 + nsects * 80 > cmdsize:
                return None
            saw_segment = True
            sec_off = pos + 72
            for _ in range(nsects):
                sect_name = cmds_buf[sec_off : sec_off + 16].split(b"\x00", 1)[0]
                if sect_name in _LLVM_COV_SECTIONS:
                    return True
                sec_off += 80
        elif (not is_64) and cmd == _LC_SEGMENT:
            if cmdsize < 56:
                return None
            nsects = struct.unpack_from(f"{endian}I", cmds_buf, pos + 48)[0]
            if 56 + nsects * 68 > cmdsize:
                return None
            saw_segment = True
            sec_off = pos + 56
            for _ in range(nsects):
                sect_name = cmds_buf[sec_off : sec_off + 16].split(b"\x00", 1)[0]
                if sect_name in _LLVM_COV_SECTIONS:
                    return True
                sec_off += 68
        pos += cmdsize

    if pos != sizeofcmds or not saw_segment:
        return None
    return False


def _parse_macho_covmap(f: Any, file_size: int) -> bool | None:
    """Parse thin or Universal Fat Mach-O headers without reading section bodies."""
    if file_size < 8:
        return None
    f.seek(0)
    magic = f.read(4)
    if magic in _MACHO_THIN_MAGICS:
        return _macho_slice_has_llvm_covmap(f, 0, file_size)

    fat_spec = _MACHO_FAT_MAGICS.get(magic)
    if fat_spec is None:
        return None
    fat_endian, is_fat64 = fat_spec
    raw_n = f.read(4)
    if len(raw_n) != 4:
        return None
    nfat_arch = struct.unpack(f"{fat_endian}I", raw_n)[0]
    if nfat_arch == 0 or nfat_arch > _MAX_FAT_ARCHES:
        return None
    entry_size = 32 if is_fat64 else 20
    table_end = 8 + nfat_arch * entry_size
    if table_end > file_size:
        return None
    arch_table = f.read(nfat_arch * entry_size)
    if len(arch_table) != nfat_arch * entry_size:
        return None

    slices: list[tuple[int, int]] = []
    for i in range(nfat_arch):
        if is_fat64:
            _, _, s_off, s_size, _, _ = struct.unpack_from(f"{fat_endian}IIQQII", arch_table, i * 32)
        else:
            _, _, s_off, s_size, _ = struct.unpack_from(f"{fat_endian}IIIII", arch_table, i * 20)
        if s_off < table_end or s_size == 0 or s_off + s_size > file_size:
            return None
        slices.append((s_off, s_size))

    for s_off, s_size in slices:
        slice_res = _macho_slice_has_llvm_covmap(f, s_off, s_size)
        if slice_res is None:
            return None
        if slice_res:
            return True
    return False


def _macho_has_llvm_covmap(path: Path) -> bool:
    """Fast binary check (`<1ms`, `<32KB` heap) verifying Mach-O contains Clang coverage mapping."""
    try:
        if not path.is_file():
            return False
        file_size = path.stat().st_size
        if file_size == 0:
            return False
        with path.open("rb") as f:
            parsed = _parse_macho_covmap(f, file_size)
            if parsed is not None:
                return parsed
            with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
                return (mm.find(b"__llvm_covmap") != -1) or (mm.find(b"__llvm_covfun") != -1)
    except (OSError, ValueError):
        return False


def _resolve_bundle_executable(cand: Path) -> Optional[Path]:
    """Resolve `.app` / `.framework` bundle directory to its inner Mach-O binary if needed."""
    p = cand.expanduser().resolve()
    if p.is_file():
        return p
    if p.is_dir() and p.suffix in (".app", ".framework"):
        inner = p / p.stem
        if inner.is_file():
            return inner
    return None


def resolve_ios_coverage_binaries(
    binary_path: str | Path,
    *,
    extra_binaries: Optional[list[str | Path]] = None,
    auto_discover: bool = True,
) -> list[Path]:
    """Resolve primary + extra iOS Mach-O binaries and auto-discover instrumented sibling `.app`/`.framework` targets."""
    resolved: list[Path] = []
    seen: set[str] = set()

    def _add(p: Optional[Path], require_covmap: bool = False) -> None:
        if p is None or not p.is_file():
            return
        rp = str(p.resolve())
        if rp in seen:
            return
        if require_covmap and not _macho_has_llvm_covmap(p):
            return
        seen.add(rp)
        resolved.append(p.resolve())

    raw_inputs: list[str | Path] = [binary_path, *(extra_binaries or [])]
    for item in raw_inputs:
        for tok in (str(item).split(",") if isinstance(item, str) and "," in item else [item]):
            s_tok = str(tok).strip()
            if not s_tok:
                continue
            _add(_resolve_bundle_executable(Path(s_tok)), require_covmap=False)

    if auto_discover and resolved:
        primary = resolved[0]
        # Walk up to locate enclosing `.app` / `.framework` and its `Build/Products/<Config>-*` parent
        bundle_dir = primary.parent if primary.parent.suffix in (".app", ".framework") else None
        products_dir = bundle_dir.parent if bundle_dir is not None else primary.parent
        # 1) Embedded frameworks inside `<App>.app/Frameworks/*.framework`
        if bundle_dir is not None and bundle_dir.suffix == ".app":
            fw_root = bundle_dir / "Frameworks"
            if fw_root.is_dir():
                for fw in sorted(fw_root.glob("*.framework")):
                    _add(_resolve_bundle_executable(fw), require_covmap=True)
        # 2) Sibling `.app` and `.framework` products built alongside primary (e.g. `SampleAdSDK.framework` + `SampleAdDemo.app`)
        if products_dir.is_dir():
            for sib in sorted([*products_dir.glob("*.app"), *products_dir.glob("*.framework")]):
                _add(_resolve_bundle_executable(sib), require_covmap=True)
                if sib.suffix == ".app" and (sib / "Frameworks").is_dir():
                    for fw in sorted((sib / "Frameworks").glob("*.framework")):
                        _add(_resolve_bundle_executable(fw), require_covmap=True)

    return resolved


@dataclasses.dataclass
class FileCoverage:
    """Line and branch hit counts for a single source file."""

    path: str
    lines: dict[int, int] = dataclasses.field(default_factory=dict)
    branches: dict[int, tuple[int, int]] = dataclasses.field(default_factory=dict)

    def merge_from(self, other: "FileCoverage") -> None:
        for ln, hits in other.lines.items():
            self.lines[ln] = self.lines.get(ln, 0) + hits
        for ln, (covered, total) in other.branches.items():
            prev_c, prev_t = self.branches.get(ln, (0, 0))
            self.branches[ln] = (max(prev_c, covered), max(prev_t, total))


class ProbeCoverageClient:
    """HTTP client speaking the neutral `/pp/v1/...` companion probe protocol."""

    def __init__(
        self,
        host: str = DEFAULT_PROBE_HOST,
        port: int = DEFAULT_PROBE_PORT,
        timeout: float = 15.0,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.timeout = float(timeout)
        # Bypass system HTTP proxies for local/loopback device probes
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}{PROTOCOL_PREFIX}"

    def ping(self) -> dict[str, Any]:
        url = f"{self.base_url}/ping"
        req = urllib.request.Request(url, method="GET")
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw)
        except Exception as exc:
            return {"ok": False, "error": str(exc), "url": url}

    def dump_coverage(
        self,
        out_path: str | Path,
        *,
        reset: bool = False,
    ) -> dict[str, Any]:
        """Pull raw `.exec` or `.profraw` bytes from the device probe."""
        suffix = "?reset=true" if reset else ""
        url = f"{self.base_url}/coverage/dump{suffix}"
        req = urllib.request.Request(url, data=b"{}", method="POST")
        req.add_header("Content-Type", "application/json")
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                ctype = (resp.headers.get("Content-Type") or "").lower()
                fmt = (resp.headers.get("X-PP-Coverage-Format") or "").strip().lower()
                body = resp.read()
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            return {
                "ok": False,
                "enabled": False,
                "status_code": exc.code,
                "error": err_body or str(exc),
                "url": url,
            }
        except Exception as exc:
            return {"ok": False, "enabled": False, "error": str(exc), "url": url}

        if "application/json" in ctype or (not fmt and body.lstrip().startswith(b"{")):
            try:
                data = json.loads(body.decode("utf-8", errors="replace"))
            except Exception:
                data = {"ok": False, "enabled": False, "error": "invalid_json_response"}
            data.setdefault("ok", True)
            data.setdefault("enabled", False)
            return data

        out = Path(out_path).expanduser().resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(body)
        return {
            "ok": True,
            "enabled": True,
            "format": fmt or ("llvm-profraw" if out.suffix == ".profraw" else "jacoco-exec"),
            "path": str(out),
            "bytes": len(body),
        }

    def call_extension(
        self,
        action: str,
        payload: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        clean = action.strip().lstrip("/")
        url = f"{self.base_url}/ext/{clean}"
        data = json.dumps(payload or {}).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        req.add_header("Content-Type", "application/json")
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw)
        except Exception as exc:
            return {"ok": False, "error": str(exc), "url": url}


def find_jacococli_jar(explicit: Optional[str] = None) -> Optional[str]:
    """Locate `jacococli.jar` from explicit path, env, or common local caches."""
    candidates: list[str] = []
    if explicit:
        candidates.append(explicit)
    env_jar = os.environ.get("JACOCO_CLI_JAR", "").strip()
    if env_jar:
        candidates.append(env_jar)
    for p in candidates:
        if p and Path(p).is_file():
            return str(Path(p).expanduser().resolve())
    gradle_cache = Path.home() / ".gradle" / "caches"
    if gradle_cache.is_dir():
        for jar in gradle_cache.rglob("org.jacoco.cli-*-nodeps.jar"):
            return str(jar)
    return None


_PP_JACOCO_EXPORTER_JAVA = """\
import org.jacoco.core.analysis.Analyzer;
import org.jacoco.core.analysis.CoverageBuilder;
import org.jacoco.core.analysis.IBundleCoverage;
import org.jacoco.core.tools.ExecFileLoader;
import org.jacoco.report.DirectorySourceFileLocator;
import org.jacoco.report.IReportVisitor;
import org.jacoco.report.MultiSourceFileLocator;
import org.jacoco.report.xml.XMLFormatter;
import org.objectweb.asm.ClassReader;

import java.io.File;
import java.io.FileOutputStream;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.HashSet;
import java.util.List;
import java.util.Set;
import java.util.stream.Stream;

public final class PPJacocoXmlExporter {
    public static void main(String[] args) throws Exception {
        List<File> execFiles = new ArrayList<>();
        List<File> classDirs = new ArrayList<>();
        List<File> srcDirs = new ArrayList<>();
        String xmlOut = null;
        for (int i = 0; i < args.length; i++) {
            if ("--classfiles".equals(args[i]) && i + 1 < args.length) {
                classDirs.add(new File(args[++i]));
            } else if ("--sourcefiles".equals(args[i]) && i + 1 < args.length) {
                srcDirs.add(new File(args[++i]));
            } else if ("--xml".equals(args[i]) && i + 1 < args.length) {
                xmlOut = args[++i];
            } else if (!args[i].startsWith("--")) {
                execFiles.add(new File(args[i]));
            }
        }
        ExecFileLoader loader = new ExecFileLoader();
        for (File ef : execFiles) {
            if (ef.isFile()) {
                loader.load(ef);
            }
        }
        CoverageBuilder builder = new CoverageBuilder();
        Analyzer analyzer = new Analyzer(loader.getExecutionDataStore(), builder);
        Set<String> seenClasses = new HashSet<>();

        for (File dir : classDirs) {
            if (!dir.isDirectory()) continue;
            try (Stream<Path> walk = Files.walk(dir.toPath())) {
                for (Path p : (Iterable<Path>) walk::iterator) {
                    String fn = p.getFileName().toString();
                    if (!fn.endsWith(".class") || "R.class".equals(fn) || fn.startsWith("R$") || "BuildConfig.class".equals(fn)) {
                        continue;
                    }
                    byte[] bytes = Files.readAllBytes(p);
                    try {
                        String clsName = new ClassReader(bytes).getClassName();
                        if (!seenClasses.add(clsName)) {
                            continue;
                        }
                        analyzer.analyzeClass(bytes, p.toString());
                    } catch (Throwable ignored) {
                    }
                }
            }
        }

        IBundleCoverage bundle = builder.getBundle("phone_pilot_diff");
        XMLFormatter fmt = new XMLFormatter();
        try (FileOutputStream fos = new FileOutputStream(xmlOut)) {
            IReportVisitor visitor = fmt.createVisitor(fos);
            visitor.visitInfo(loader.getSessionInfoStore().getInfos(), loader.getExecutionDataStore().getContents());
            MultiSourceFileLocator loc = new MultiSourceFileLocator(4);
            for (File s : srcDirs) {
                if (s.isDirectory()) {
                    loc.add(new DirectorySourceFileLocator(s, "UTF-8", 4));
                }
            }
            visitor.visitBundle(bundle, loc);
            visitor.visitEnd();
        }
    }
}
"""


def _find_gradle_jacoco_classpath(javac_bin: str) -> Optional[str]:
    """Build & cache a tiny zero-dependency JaCoCo XML exporter from standard AGP Gradle cache jars."""
    gradle_cache = Path.home() / ".gradle" / "caches"
    if not gradle_cache.is_dir():
        return None

    def _pick_latest(pattern: str) -> Optional[Path]:
        hits = [
            p
            for p in gradle_cache.rglob(pattern)
            if not p.name.endswith(("-sources.jar", "-javadoc.jar", "-runtime.jar"))
        ]
        if not hits:
            return None
        hits.sort(key=lambda p: p.name, reverse=True)
        return hits[0]

    core_jar = _pick_latest("org.jacoco.core-*.jar")
    rep_jar = _pick_latest("org.jacoco.report-*.jar")
    asm_jar = _pick_latest("asm-9.*.jar") or _pick_latest("asm-*.jar")
    asm_commons = _pick_latest("asm-commons-9.*.jar") or _pick_latest("asm-commons-*.jar")
    asm_tree = _pick_latest("asm-tree-9.*.jar") or _pick_latest("asm-tree-*.jar")
    asm_analysis = _pick_latest("asm-analysis-9.*.jar") or _pick_latest("asm-analysis-*.jar")
    if not (core_jar and rep_jar and asm_jar and asm_tree):
        return None

    jars = [str(p) for p in (core_jar, rep_jar, asm_jar, asm_commons, asm_tree, asm_analysis) if p is not None]
    cache_dir = Path(tempfile.gettempdir()) / "pp_jacoco_exporter_v2"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cls_file = cache_dir / "PPJacocoXmlExporter.class"
    src_file = cache_dir / "PPJacocoXmlExporter.java"
    if not cls_file.is_file():
        src_file.write_text(_PP_JACOCO_EXPORTER_JAVA, encoding="utf-8")
        cp = os.pathsep.join(jars)
        c_proc = subprocess.run(
            [javac_bin, "-cp", cp, "-d", str(cache_dir), str(src_file)],
            capture_output=True,
            text=True,
            timeout=60,
            stdin=subprocess.DEVNULL,
        )
        if c_proc.returncode != 0 or not cls_file.is_file():
            return None
    return os.pathsep.join([str(cache_dir), *jars])


def convert_jacoco_exec_to_xml(
    exec_path: str | Path | list[str | Path],
    class_dirs: list[str | Path],
    xml_out: str | Path,
    *,
    jacococli_jar: Optional[str] = None,
    source_dirs: Optional[list[str | Path]] = None,
) -> dict[str, Any]:
    """Symbolize one or more Android JaCoCo `.exec` files into JaCoCo XML."""
    java_bin = shutil.which("java")
    if not java_bin:
        return {"ok": False, "error": "java_not_found"}

    raw_execs = exec_path if isinstance(exec_path, (list, tuple)) else [exec_path]
    exec_args = [str(Path(ep).expanduser().resolve()) for ep in raw_execs]

    out = Path(xml_out).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)

    jar = find_jacococli_jar(jacococli_jar)
    if jar:
        cmd = [java_bin, "-jar", jar, "report", *exec_args]
    else:
        javac_bin = shutil.which("javac") or str(Path(java_bin).with_name("javac"))
        cp = _find_gradle_jacoco_classpath(javac_bin) if Path(javac_bin).is_file() or shutil.which(javac_bin) else None
        if not cp:
            return {
                "ok": False,
                "error": "jacococli_jar_not_found",
                "hint": "Set JACOCO_CLI_JAR or run an Android Gradle build once to populate org.jacoco.* in ~/.gradle/caches",
            }
        cmd = [java_bin, "-cp", cp, "PPJacocoXmlExporter", *exec_args]

    for cdir in class_dirs:
        cmd.extend(["--classfiles", str(Path(cdir).expanduser().resolve())])
    for sdir in (source_dirs or []):
        cmd.extend(["--sourcefiles", str(Path(sdir).expanduser().resolve())])
    cmd.extend(["--xml", str(out)])

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    if proc.returncode != 0 or not out.is_file():
        return {
            "ok": False,
            "error": "jacoco_report_failed",
            "returncode": proc.returncode,
            "stderr": (proc.stderr or proc.stdout).strip()[:1000],
        }
    return {"ok": True, "xml_path": str(out)}


def convert_llvm_profraw_to_lcov(
    profraw_path: str | Path,
    binary_path: str | Path,
    lcov_out: str | Path,
    *,
    extra_binaries: Optional[list[str | Path]] = None,
    auto_discover_binaries: bool = True,
) -> dict[str, Any]:
    """Symbolize iOS LLVM `.profraw` into LCOV via `xcrun llvm-profdata` + `llvm-cov` (multi-binary aware)."""
    xcrun = shutil.which("xcrun")
    if not xcrun:
        return {"ok": False, "error": "xcrun_not_found"}

    profraw = Path(profraw_path).expanduser().resolve()
    binaries = resolve_ios_coverage_binaries(
        binary_path,
        extra_binaries=extra_binaries,
        auto_discover=auto_discover_binaries,
    )
    if not binaries:
        fallback_bin = Path(binary_path).expanduser().resolve()
        binaries = [fallback_bin]
    out = Path(lcov_out).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="pp_llvm_cov_") as tmp:
        if profraw.suffix == ".profdata":
            profdata = profraw
        else:
            profdata = Path(tmp) / "merged.profdata"
            p1 = subprocess.run(
                [xcrun, "llvm-profdata", "merge", "-sparse", str(profraw), "-o", str(profdata)],
                capture_output=True,
                text=True,
                timeout=120,
                stdin=subprocess.DEVNULL,
            )
            if p1.returncode != 0 or not profdata.is_file():
                return {
                    "ok": False,
                    "error": "llvm_profdata_merge_failed",
                    "stderr": (p1.stderr or p1.stdout).strip()[:1000],
                }
        export_cmd = [
            xcrun,
            "llvm-cov",
            "export",
            "-format=lcov",
            f"-instr-profile={profdata}",
            str(binaries[0]),
            *[f"--object={b}" for b in binaries[1:]],
        ]
        p2 = subprocess.run(
            export_cmd,
            capture_output=True,
            text=True,
            timeout=120,
            stdin=subprocess.DEVNULL,
        )
        if p2.returncode != 0:
            return {
                "ok": False,
                "error": "llvm_cov_export_failed",
                "stderr": (p2.stderr or p2.stdout).strip()[:1000],
            }
        out.write_text(p2.stdout, encoding="utf-8")
    return {"ok": True, "lcov_path": str(out), "binaries": [str(b) for b in binaries]}


def _norm_path(p: str) -> str:
    return p.replace("\\", "/").lstrip("./")


def parse_lcov(source: str | Path) -> dict[str, FileCoverage]:
    """Parse LCOV text or file path into `{norm_path: FileCoverage}`."""
    if isinstance(source, Path) or (
        isinstance(source, str) and "\n" not in source and Path(source).is_file()
    ):
        text = Path(source).read_text(encoding="utf-8", errors="replace")
    else:
        text = str(source)

    result: dict[str, FileCoverage] = {}
    current: Optional[FileCoverage] = None
    branch_acc: dict[int, list[int]] = {}

    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("SF:"):
            sf = _norm_path(line[3:].strip())
            current = result.get(sf)
            if current is None:
                current = FileCoverage(path=sf)
                result[sf] = current
            branch_acc = {}
        elif line.startswith("DA:") and current is not None:
            parts = line[3:].split(",")
            if len(parts) >= 2:
                try:
                    ln = int(parts[0])
                    hits = int(parts[1])
                except ValueError:
                    continue
                current.lines[ln] = current.lines.get(ln, 0) + hits
        elif line.startswith("BRDA:") and current is not None:
            parts = line[5:].split(",")
            if len(parts) >= 4:
                try:
                    ln = int(parts[0])
                    taken = 0 if parts[3] == "-" else int(parts[3])
                except ValueError:
                    continue
                branch_acc.setdefault(ln, []).append(taken)
        elif line == "end_of_record" and current is not None:
            for ln, takens in branch_acc.items():
                covered = sum(1 for t in takens if t > 0)
                total = len(takens)
                prev_c, prev_t = current.branches.get(ln, (0, 0))
                current.branches[ln] = (max(prev_c, covered), max(prev_t, total))
            current = None
            branch_acc = {}

    return result


def parse_jacoco_xml(source: str | Path) -> dict[str, FileCoverage]:
    """Parse JaCoCo XML file or string into `{package/sourcefile: FileCoverage}`."""
    if isinstance(source, Path) or (
        isinstance(source, str) and "<report" not in source and Path(source).is_file()
    ):
        root = ET.parse(str(source)).getroot()
    else:
        root = ET.fromstring(str(source))

    result: dict[str, FileCoverage] = {}
    for pkg in root.findall(".//package"):
        pkg_name = (pkg.attrib.get("name") or "").strip("/")
        for sf in pkg.findall("sourcefile"):
            sf_name = sf.attrib.get("name") or ""
            if not sf_name:
                continue
            rel = _norm_path(f"{pkg_name}/{sf_name}" if pkg_name else sf_name)
            fc = result.get(rel)
            if fc is None:
                fc = FileCoverage(path=rel)
                result[rel] = fc
            for ln_el in sf.findall("line"):
                try:
                    nr = int(ln_el.attrib["nr"])
                    ci = int(ln_el.attrib.get("ci", "0"))
                    mb = int(ln_el.attrib.get("mb", "0"))
                    cb = int(ln_el.attrib.get("cb", "0"))
                except (KeyError, ValueError):
                    continue
                fc.lines[nr] = fc.lines.get(nr, 0) + (1 if ci > 0 else 0)
                if mb + cb > 0:
                    prev_c, prev_t = fc.branches.get(nr, (0, 0))
                    fc.branches[nr] = (max(prev_c, cb), max(prev_t, mb + cb))
    return result


def is_executable_source_line(line: str, ext: str = "") -> bool:
    """Return True if a source line looks like executable code (not comment/blank/brace/declaration)."""
    s = line.strip()
    if not s:
        return False
    if _PURE_PUNCT_RE.match(s):
        return False
    if ext == ".py" and s.startswith("#"):
        return False
    for prefix in _NON_EXEC_PREFIXES:
        if s.startswith(prefix):
            return False
    no_comment = line.split("//", 1)[0].strip()
    if re.match(r"^\}?\s*else\s*\{\s*$", no_comment):
        return False
    if _COMPILE_TIME_CONST_RE.match(no_comment):
        return False
    # Uninitialized Java/C++ member field declaration (e.g. `private int mClickCount;`)
    if re.match(
        r"^(?:public|private|protected)\s+(?:(?:static|final|volatile|transient)\s+)*"
        r"[A-Za-z0-9_<>,.?\[\]]+\s+[A-Za-z0-9_]+\s*;\s*$",
        no_comment,
    ):
        return False
    # Objective-C / C prototype declarations ending with `;` without `{`
    if re.match(r"^[-+]\s*\([^)]+\)[^\{]*;\s*$", no_comment):
        return False
    return True


def _collect_non_executable_decl_lines(source_lines: list[str], ext: str) -> set[int]:
    """Identify declaration-only lines (ObjC `@interface`/`@protocol` blocks, Java/Kotlin `interface` signatures, headers)."""
    non_exec: set[int] = set()
    low_ext = ext.lower()
    in_objc_decl = False
    in_java_interface = False
    java_brace_depth = 0
    hdr_brace_depth = 0
    in_hdr_type_block = False

    for idx, raw in enumerate(source_lines, start=1):
        clean = raw.split("//", 1)[0].strip()
        if not clean:
            continue
        if low_ext in (".m", ".mm", ".h", ".hpp"):
            if clean.startswith(("@interface", "@protocol")):
                non_exec.add(idx)
                # Semicolon-terminated forward `@protocol Foo;` has no `@end`
                if "@end" not in clean and not clean.endswith(";"):
                    in_objc_decl = True
                continue
            if in_objc_decl:
                non_exec.add(idx)
                if clean.startswith("@end") or "@end" in clean:
                    in_objc_decl = False
                continue
            if low_ext in (".h", ".hpp"):
                prev_hdr = hdr_brace_depth
                if prev_hdr == 0 and re.match(r"^(?:typedef\b|enum\b|struct\b|NS_ENUM\b|NS_OPTIONS\b)", clean):
                    in_hdr_type_block = ("{" in clean) and ((clean.count("{") - clean.count("}")) > 0)
                    hdr_brace_depth += clean.count("{") - clean.count("}")
                    non_exec.add(idx)
                    continue
                hdr_brace_depth = max(0, hdr_brace_depth + clean.count("{") - clean.count("}"))
                if in_hdr_type_block:
                    non_exec.add(idx)
                    if hdr_brace_depth == 0:
                        in_hdr_type_block = False
                    continue
                # Top-level prototypes / externs / typedefs without `{` in headers have zero instructions
                if prev_hdr == 0 and "{" not in clean:
                    non_exec.add(idx)
                    continue
        elif low_ext in (".java", ".kt"):
            if not in_java_interface and re.search(r"\binterface\s+[A-Za-z0-9_]+", clean) and not re.search(r"\bclass\s+", clean):
                java_brace_depth = clean.count("{") - clean.count("}")
                in_java_interface = java_brace_depth > 0
                non_exec.add(idx)
                continue
            if in_java_interface:
                prev_depth = java_brace_depth
                java_brace_depth += clean.count("{") - clean.count("}")
                is_kt_expr_body = low_ext == ".kt" and "=" in clean and bool(re.search(r"\b(?:fun|get|set)\b", clean))
                # At interface top-level (`depth <= 1`) without `{` or Kotlin `= expr`, lines are pure signatures/constants
                if prev_depth <= 1 and "{" not in clean and not is_kt_expr_body:
                    non_exec.add(idx)
                if java_brace_depth <= 0:
                    in_java_interface = False
    return non_exec


def find_enclosing_context(source_lines: list[str], target_line: int, max_lookback: int = 35) -> str:
    """Find nearest enclosing control-flow (`if`/`switch`/`catch`) or method declaration."""
    idx = min(max(target_line - 1, 0), len(source_lines) - 1)
    if idx < 0 or not source_lines:
        return ""
    control_hit = ""
    for i in range(idx, max(-1, idx - max_lookback), -1):
        text = source_lines[i].strip()
        if not text:
            continue
        if not control_hit and _CONTROL_FLOW_RE.match(text):
            control_hit = f"L{i + 1}: {text[:120]}"
            break
        if _METHOD_DECL_RE.match(text):
            return f"L{i + 1}: {text[:120]}"
    return control_hit


def extract_diff_changed_lines(
    repo_path: str | Path = ".",
    *,
    base_ref: str = "HEAD",
    diff_text: Optional[str] = None,
    include_untracked: Optional[bool] = None,
    exclude_tests: bool = True,
) -> dict[str, set[int]]:
    """Extract added/modified line numbers per repo-relative path from `git diff -U0`."""
    cwd_path = Path(repo_path).expanduser().resolve()
    cwd = str(cwd_path)
    # Default `include_untracked=True` when diffing a live working tree (`diff_text is None`), `False` for synthetic strings
    eff_untracked = (diff_text is None) if include_untracked is None else bool(include_untracked)
    if diff_text is None:
        proc = subprocess.run(
            ["git", "diff", "-U0", base_ref],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=30,
            stdin=subprocess.DEVNULL,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            raise RuntimeError(f"git diff failed (base={base_ref}, repo={cwd}): {err}")
        diff_text = proc.stdout

    changed: dict[str, set[int]] = {}
    cur_file: Optional[str] = None
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            cand_file = _norm_path(line[6:].strip())
            if exclude_tests and is_test_source_path(cand_file):
                cur_file = None
            else:
                cur_file = cand_file
                changed.setdefault(cur_file, set())
        elif line.startswith("+++ /dev/null"):
            cur_file = None
        elif line.startswith("@@ ") and cur_file is not None:
            m = _HUNK_HEADER_RE.match(line)
            if not m:
                continue
            start = int(m.group(1))
            count = int(m.group(2)) if m.group(2) is not None else 1
            if count == 0:
                continue
            for ln in range(start, start + count):
                changed[cur_file].add(ln)

    if eff_untracked:
        u_proc = subprocess.run(
            ["git", "ls-files", "--others", "--exclude-standard"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=15,
            stdin=subprocess.DEVNULL,
        )
        if u_proc.returncode == 0:
            skip_prefixes = (
                ".venv/",
                "build/",
                "DerivedData/",
                "Pods/",
                "node_modules/",
                ".gradle/",
                ".recordings/",
                "docs/",
                "sandbox/",
                "qa/",
                "fastlane/",
            )
            for raw_rel in u_proc.stdout.splitlines():
                rel = _norm_path(raw_rel.strip())
                if not rel or any(rel.startswith(sp) or f"/{sp}" in rel for sp in skip_prefixes):
                    continue
                if exclude_tests and is_test_source_path(rel):
                    continue
                if Path(rel).suffix.lower() not in _CODE_EXTENSIONS:
                    continue
                fp = cwd_path / rel
                if fp.is_file() and not fp.is_symlink():
                    try:
                        n_lines = len(fp.read_text(encoding="utf-8", errors="replace").splitlines())
                        if n_lines > 0:
                            changed.setdefault(rel, set()).update(range(1, n_lines + 1))
                    except OSError:
                        pass

    return {k: v for k, v in changed.items() if v}


def _match_file_coverage(
    rel_path: str,
    cov_map: dict[str, FileCoverage],
) -> Optional[FileCoverage]:
    """Match a repo-relative source path against LCOV/JaCoCo coverage entries."""
    norm = _norm_path(rel_path)
    if norm in cov_map:
        return cov_map[norm]
    # Suffix matching for Java package paths (e.g. cc/foo/Bar.java) or absolute LCOV paths
    best: Optional[FileCoverage] = None
    best_len = 0
    for key, fc in cov_map.items():
        if norm.endswith("/" + key) or key.endswith("/" + norm) or norm == key:
            if len(key) > best_len:
                best = fc
                best_len = len(key)
    return best


def _pct(covered: int, total: int) -> float:
    if total <= 0:
        return 100.0
    return round((covered / total) * 100.0, 1)


def compute_diff_coverage(
    repo_path: str | Path,
    *,
    e2e_coverage: Optional[dict[str, FileCoverage]] = None,
    unit_coverage: Optional[dict[str, FileCoverage]] = None,
    base_ref: str = "HEAD",
    diff_text: Optional[str] = None,
    changed_lines: Optional[dict[str, set[int]]] = None,
    file_contents: Optional[dict[str, list[str]]] = None,
    include_untracked: Optional[bool] = None,
    exclude_tests: bool = True,
    trust_symbolizer_lines: bool = False,
    save_lcov_out: Optional[str | Path] = None,
    save_xml_out: Optional[str | Path] = None,
) -> dict[str, Any]:
    """Compute dual-metric Diff Coverage (Real-device E2E & Merged with Unit) + AI hunks."""
    repo_root = Path(repo_path).expanduser().resolve()
    e2e_map = e2e_coverage or {}
    unit_map = unit_coverage or {}
    if changed_lines is not None:
        diff_map = {
            k: v
            for k, v in changed_lines.items()
            if not (exclude_tests and is_test_source_path(k))
        }
    else:
        diff_map = extract_diff_changed_lines(
            repo_root,
            base_ref=base_ref,
            diff_text=diff_text,
            include_untracked=include_untracked,
            exclude_tests=exclude_tests,
        )

    total_exec = 0
    e2e_hit_total = 0
    merged_hit_total = 0
    e2e_br_cov = 0
    e2e_br_tot = 0
    merged_br_cov = 0
    merged_br_tot = 0

    files_report: list[dict[str, Any]] = []
    uncovered_hunks: list[dict[str, Any]] = []

    for rel_path in sorted(diff_map.keys()):
        ext = Path(rel_path).suffix.lower()
        if ext and ext not in _CODE_EXTENSIONS:
            continue
        lines_changed = sorted(diff_map[rel_path])
        if not lines_changed:
            continue

        if file_contents and rel_path in file_contents:
            src_lines = file_contents[rel_path]
        else:
            fp = repo_root / rel_path
            if fp.is_file():
                src_lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
            else:
                src_lines = []

        e2e_fc = _match_file_coverage(rel_path, e2e_map)
        unit_fc = _match_file_coverage(rel_path, unit_map)

        # Pure declaration C/ObjC headers without inline bodies have no runtime instructions
        if trust_symbolizer_lines and ext in (".h", ".hpp") and e2e_fc is None and unit_fc is None:
            continue
        decl_only_lines = _collect_non_executable_decl_lines(src_lines, ext)

        file_exec = 0
        file_e2e_hit = 0
        file_merged_hit = 0
        line_items: list[dict[str, Any]] = []
        uncovered_lines_in_file: list[int] = []

        for ln in lines_changed:
            code_text = src_lines[ln - 1] if 1 <= ln <= len(src_lines) else ""
            no_comment_stmt = code_text.split("//", 1)[0].strip()
            e2e_known = e2e_fc is not None and ln in e2e_fc.lines
            unit_known = unit_fc is not None and ln in unit_fc.lines
            e2e_hits = e2e_fc.lines.get(ln, 0) if e2e_fc else 0
            unit_hits = unit_fc.lines.get(ln, 0) if unit_fc else 0

            if ln in decl_only_lines and not (e2e_known or unit_known):
                executable = False
            elif trust_symbolizer_lines and (e2e_fc is not None or unit_fc is not None):
                if e2e_known or unit_known:
                    executable = True
                elif (
                    _METHOD_DECL_RE.match(code_text)
                    and not (no_comment_stmt.endswith(";") and "{" not in no_comment_stmt)
                ):
                    # JVM/Clang often attach entry counter to the first body statement rather than signature line
                    entry_ln = None
                    for probe_ln in range(ln + 1, ln + 6):
                        if probe_ln in decl_only_lines:
                            break
                        if (e2e_fc and probe_ln in e2e_fc.lines) or (unit_fc and probe_ln in unit_fc.lines):
                            entry_ln = probe_ln
                            break
                    if entry_ln is not None:
                        executable = True
                        e2e_hits = e2e_fc.lines.get(entry_ln, 0) if e2e_fc else 0
                        unit_hits = unit_fc.lines.get(entry_ln, 0) if unit_fc else 0
                    else:
                        executable = False
                else:
                    executable = False
            else:
                executable = e2e_known or unit_known or is_executable_source_line(code_text, ext)
            if not executable:
                line_items.append(
                    {
                        "line": ln,
                        "status": "non_executable",
                        "e2e_hits": 0,
                        "unit_hits": 0,
                        "code": code_text,
                    }
                )
                continue

            file_exec += 1
            total_exec += 1
            if e2e_hits > 0:
                status = "e2e"
                file_e2e_hit += 1
                file_merged_hit += 1
                e2e_hit_total += 1
                merged_hit_total += 1
            elif unit_hits > 0:
                status = "unit_only"
                file_merged_hit += 1
                merged_hit_total += 1
            else:
                status = "uncovered"
                uncovered_lines_in_file.append(ln)

            if e2e_fc and ln in e2e_fc.branches:
                c, t = e2e_fc.branches[ln]
                e2e_br_cov += c
                e2e_br_tot += t
            if (e2e_fc and ln in e2e_fc.branches) or (unit_fc and ln in unit_fc.branches):
                ec, et = e2e_fc.branches.get(ln, (0, 0)) if e2e_fc else (0, 0)
                uc, ut = unit_fc.branches.get(ln, (0, 0)) if unit_fc else (0, 0)
                merged_br_cov += max(ec, uc)
                merged_br_tot += max(et, ut)

            line_items.append(
                {
                    "line": ln,
                    "status": status,
                    "e2e_hits": e2e_hits,
                    "unit_hits": unit_hits,
                    "code": code_text,
                }
            )

        if file_exec == 0:
            continue

        # Hydrate ±3 unchanged surrounding source lines around uncovered lines as `non_executable` context
        if uncovered_lines_in_file and src_lines:
            seen_lns = {int(it["line"]) for it in line_items}
            for u_ln in uncovered_lines_in_file:
                for ctx_ln in range(max(1, u_ln - 3), min(len(src_lines), u_ln + 3) + 1):
                    if ctx_ln not in seen_lns:
                        seen_lns.add(ctx_ln)
                        line_items.append(
                            {
                                "line": ctx_ln,
                                "status": "non_executable",
                                "e2e_hits": 0,
                                "unit_hits": 0,
                                "code": src_lines[ctx_ln - 1],
                            }
                        )
            line_items.sort(key=lambda x: int(x["line"]))

        # Group contiguous uncovered lines into actionable hunks for AI agents
        if uncovered_lines_in_file:
            group: list[int] = [uncovered_lines_in_file[0]]
            for ln in uncovered_lines_in_file[1:]:
                if ln <= group[-1] + 2:
                    group.append(ln)
                else:
                    uncovered_hunks.append(
                        {
                            "file": rel_path,
                            "start_line": group[0],
                            "end_line": group[-1],
                            "lines": list(group),
                            "enclosing_if": find_enclosing_context(src_lines, group[0]),
                            "snippet": "\n".join(
                                f"L{x}: {src_lines[x - 1]}"
                                for x in group
                                if 1 <= x <= len(src_lines)
                            ),
                        }
                    )
                    group = [ln]
            uncovered_hunks.append(
                {
                    "file": rel_path,
                    "start_line": group[0],
                    "end_line": group[-1],
                    "lines": list(group),
                    "enclosing_if": find_enclosing_context(src_lines, group[0]),
                    "snippet": "\n".join(
                        f"L{x}: {src_lines[x - 1]}"
                        for x in group
                        if 1 <= x <= len(src_lines)
                    ),
                }
            )

        files_report.append(
            {
                "file": rel_path,
                "executable_lines": file_exec,
                "e2e_covered_lines": file_e2e_hit,
                "merged_covered_lines": file_merged_hit,
                "e2e_pct": _pct(file_e2e_hit, file_exec),
                "merged_pct": _pct(file_merged_hit, file_exec),
                "uncovered_lines": uncovered_lines_in_file,
                "lines": line_items,
            }
        )

    return {
        "schema": "pp_diff_coverage.v1",
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "repo_path": str(repo_root),
        "base_ref": base_ref,
        "summary": {
            "changed_files": len(files_report),
            "executable_lines": total_exec,
            "e2e_covered_lines": e2e_hit_total,
            "merged_covered_lines": merged_hit_total,
            "e2e_diff_pct": _pct(e2e_hit_total, total_exec),
            "merged_diff_pct": _pct(merged_hit_total, total_exec),
            "e2e_branches_covered": e2e_br_cov,
            "e2e_branches_total": e2e_br_tot,
            "merged_branches_covered": merged_br_cov,
            "merged_branches_total": merged_br_tot,
            "uncovered_line_count": total_exec - merged_hit_total,
            "uncovered_hunk_count": len(uncovered_hunks),
        },
        "files": files_report,
        "uncovered_hunks": uncovered_hunks,
    }


def render_diff_coverage_html(
    report: dict[str, Any],
    *,
    title: str = "PhonePilot Diff Code Coverage Report",
    context_radius: int = 3,
) -> str:
    """Render a self-contained offline HTML report with collapsible files, context filter, and tall code panes."""
    s = report.get("summary") or {}
    e2e_pct = s.get("e2e_diff_pct", 0.0)
    merged_pct = s.get("merged_diff_pct", 0.0)
    exec_lines = s.get("executable_lines", 0)
    e2e_cov = s.get("e2e_covered_lines", 0)
    merged_cov = s.get("merged_covered_lines", 0)
    uncovered_cnt = s.get("uncovered_line_count", 0)

    files_list = list(report.get("files") or [])
    file_id_by_path: dict[str, str] = {}
    uncov_file_cnt = 0
    file_sections: list[str] = []

    for f_idx, fobj in enumerate(files_list):
        fpath = str(fobj.get("file", ""))
        fid = f"fcard-{f_idx}"
        file_id_by_path[fpath] = fid
        line_items = list(fobj.get("lines") or [])
        uncov_lns = [
            int(it.get("line", 0)) for it in line_items if it.get("status") == "uncovered"
        ]
        has_uncov = len(uncov_lns) > 0
        if has_uncov:
            uncov_file_cnt += 1

        near_line_set = {
            u_ln + d
            for u_ln in uncov_lns
            for d in range(-context_radius, context_radius + 1)
        }
        near_flags = [int(it.get("line", 0)) in near_line_set for it in line_items]

        rows: list[str] = []
        folded_run = 0
        for i, item in enumerate(line_items):
            st = item.get("status", "non_executable")
            ln = item.get("line", 0)
            code = _html.escape(item.get("code", ""))
            eh = item.get("e2e_hits", 0)
            uh = item.get("unit_hits", 0)
            is_near = near_flags[i]
            if not is_near:
                folded_run += 1
            elif folded_run > 0:
                rows.append(
                    f'<tr class="row-fold-sep" onclick="expandFileAllLines(\'{fid}\')">'
                    f'<td colspan="3">⋯ 已折叠 {folded_run} 行已覆盖/声明代码（点击展开此文件全部代码行） ⋯</td>'
                    f"</tr>"
                )
                folded_run = 0

            if st == "e2e":
                badge = f'<span class="tag tag-e2e">🟢 真机 {eh}x</span>'
            elif st == "unit_only":
                badge = f'<span class="tag tag-unit">🔵 单测 {uh}x | 真机 0x</span>'
            elif st == "uncovered":
                badge = '<span class="tag tag-miss">🔴 未覆盖 0x</span>'
            else:
                badge = '<span class="tag tag-skip">⚪ 非执行行</span>'
            near_attr = "1" if is_near else "0"
            rows.append(
                f'<tr class="row-{st} src-row" id="{fid}-L{ln}" data-near-uncov="{near_attr}">'
                f'<td class="ln">L{ln}</td>'
                f'<td class="st">{badge}</td>'
                f'<td class="cd"><pre>{code}</pre></td>'
                f"</tr>"
            )
        if folded_run > 0 and has_uncov:
            rows.append(
                f'<tr class="row-fold-sep" onclick="expandFileAllLines(\'{fid}\')">'
                f'<td colspan="3">⋯ 尾部已折叠 {folded_run} 行已覆盖/声明代码（点击展开此文件全部代码行） ⋯</td>'
                f"</tr>"
            )

        uncov_n = len(uncov_lns)
        open_attr = " open" if (has_uncov or uncovered_cnt == 0) else ""
        uncov_pill = (
            f'<span class="tag tag-miss" style="margin-left:8px;">未覆盖 {uncov_n} 行</span>'
            if has_uncov
            else '<span class="tag tag-e2e" style="margin-left:8px;">全部覆盖</span>'
        )
        file_sections.append(
            f"""
            <details class="file-card" id="{fid}" data-has-uncov="{"1" if has_uncov else "0"}"{open_attr}>
              <summary class="file-hd">
                <span class="file-name"><span class="caret">▸</span> {_html.escape(fpath)}</span>
                <span class="file-stat">真机 {fobj.get("e2e_pct", 0)}% ({fobj.get("e2e_covered_lines", 0)}/{fobj.get("executable_lines", 0)}) · 合并 {fobj.get("merged_pct", 0)}%{uncov_pill}</span>
              </summary>
              <div class="code-scroll">
                <table class="code-tbl"><tbody>{"".join(rows)}</tbody></table>
              </div>
            </details>
            """
        )

    hunks_html = ""
    hunks = report.get("uncovered_hunks") or []
    if hunks:
        h_items = []
        for h in hunks:
            enc = _html.escape(h.get("enclosing_if") or "（顶层/无外层分支）")
            fid_ref = file_id_by_path.get(str(h.get("file", "")), "")
            st_ln = int(h.get("start_line", 1))
            h_items.append(
                f'<li class="hunk-li" onclick="jumpToDiffFile(\'{fid_ref}\', {st_ln})">'
                f'<code>{_html.escape(h["file"])}:L{st_ln}-L{h["end_line"]}</code> '
                f'<span class="enc">外层上下文: {enc}</span></li>'
            )
        # Closed by default (`<details>` without `open`) so dense hunk lists never flood the initial screen!
        hunks_html = (
            '<details class="hunks-card">'
            f'<summary class="hunks-sum">'
            f'<span>🔴 未覆盖核心修改区间速览（共 {len(hunks)} 处 · 默认收起，点击按需展开）</span>'
            f'<span class="hunks-hint">点击展开 / 收起 ▾</span>'
            f"</summary>"
            f'<ul>{"".join(h_items)}</ul>'
            "</details>"
        )

    tiers_html = ""
    tiers = report.get("tiers") or {}
    if tiers:
        t1 = tiers.get("sdk_core_and_adapter") or {}
        t2 = tiers.get("demo_or_other") or {}
        t1_cls = "val-e2e" if t1.get("passed", True) else "val-miss"
        t2_cls = "val-e2e" if t2.get("passed", True) else "val-miss"
        tiers_html = (
            '<div class="hero">'
            f'<div class="kpi"><div class="lbl">🛡️ SDK 核心 + Adapter 分级门禁（要求 100%）</div>'
            f'<div class="val {t1_cls}">{t1.get("pct", 100.0)}%</div>'
            f'<div class="sub">{t1.get("covered_lines", 0)} / {t1.get("executable_lines", 0)} 行 · '
            f'{"PASS" if t1.get("passed", True) else "FAIL"}</div></div>'
            f'<div class="kpi"><div class="lbl">🧪 Demo / 其他工程分级门禁（要求 ≥ {t2.get("required_pct", 90.0)}%）</div>'
            f'<div class="val {t2_cls}">{t2.get("pct", 100.0)}%</div>'
            f'<div class="sub">{t2.get("covered_lines", 0)} / {t2.get("executable_lines", 0)} 行 · '
            f'{"PASS" if t2.get("passed", True) else "FAIL"}</div></div>'
            "</div>"
        )

    toolbar_html = ""
    if files_list:
        toolbar_html = f"""
        <div class="cov-toolbar">
          <div class="tb-group">
            <button type="button" class="tb-btn active" id="btnViewAll" onclick="setDiffLineMode('all')">全部代码行 ({len(files_list)} 文件)</button>
            <button type="button" class="tb-btn" id="btnViewUncovCtx" onclick="setDiffLineMode('uncov-ctx')">🔍 只看未覆盖（保留前后 {context_radius} 行代码 · {uncov_file_cnt} 文件）</button>
          </div>
          <div class="tb-group">
            <button type="button" class="tb-btn" onclick="toggleAllFileCards(true)">全部展开</button>
            <button type="button" class="tb-btn" onclick="toggleAllFileCards(false)">全部收起</button>
            <button type="button" class="tb-btn" id="btnPaneHeight" onclick="cycleCodePaneHeight()">↕ 视窗高度：高窗 (780px)</button>
          </div>
        </div>
        """

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>{_html.escape(title)}</title>
<style>
  :root {{ --bg:#0f172a; --card:#1e293b; --border:#334155; --text:#e2e8f0; --muted:#94a3b8; --accent:#3b82f6; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:24px; background:var(--bg); color:var(--text); font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; }}
  .wrap {{ max-width:1280px; margin:0 auto; }}
  .hero {{ display:flex; flex-wrap:wrap; gap:16px; margin-bottom:18px; }}
  .kpi {{ flex:1 1 200px; background:var(--card); border:1px solid var(--border); border-radius:12px; padding:16px; }}
  .kpi .lbl {{ font-size:12px; color:var(--muted); }}
  .kpi .val {{ font-size:28px; font-weight:700; margin-top:4px; }}
  .kpi .sub {{ font-size:12px; color:var(--muted); margin-top:4px; }}
  .val-e2e {{ color:#34d399; }} .val-merged {{ color:#60a5fa; }} .val-miss {{ color:#f87171; }}
  .hunks-card {{ background:#2a171c; border:1px solid #7f1d1d; border-radius:12px; margin-bottom:16px; overflow:hidden; }}
  .hunks-sum {{ padding:12px 16px; cursor:pointer; display:flex; justify-content:space-between; align-items:center; gap:12px; font-size:13.5px; font-weight:600; color:#fca5a5; list-style:none; user-select:none; }}
  .hunks-sum::-webkit-details-marker {{ display:none; }}
  .hunks-hint {{ font-size:12px; color:#cbd5e1; font-weight:500; white-space:nowrap; }}
  .hunks-card ul {{ margin:0; padding:4px 18px 14px 32px; font-size:12.5px; border-top:1px solid rgba(248,113,113,0.22); max-height:360px; overflow-y:auto; }}
  .hunk-li {{ padding:3px 0; cursor:pointer; }}
  .hunk-li:hover code {{ color:#fff; text-decoration:underline; }}
  .hunks-card .enc {{ color:#cbd5e1; margin-left:8px; }}
  .cov-toolbar {{ position:sticky; top:0; z-index:20; background:rgba(15,23,42,0.94); backdrop-filter:blur(8px); border:1px solid var(--border); border-radius:12px; padding:10px 14px; margin-bottom:16px; display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap; }}
  .tb-group {{ display:flex; gap:8px; flex-wrap:wrap; align-items:center; }}
  .tb-btn {{ background:#1e293b; color:#e2e8f0; border:1px solid #475569; border-radius:8px; padding:6px 12px; font-size:12.5px; font-weight:600; cursor:pointer; transition:all 0.15s; }}
  .tb-btn:hover, .tb-btn.active {{ background:var(--accent); border-color:var(--accent); color:#fff; }}
  .file-card {{ background:var(--card); border:1px solid var(--border); border-radius:12px; margin-bottom:16px; overflow:hidden; }}
  .file-hd {{ display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap; padding:10px 14px; background:#0b1220; font-size:13px; cursor:pointer; list-style:none; user-select:none; }}
  .file-hd::-webkit-details-marker {{ display:none; }}
  .file-card[open] .file-hd {{ border-bottom:1px solid var(--border); }}
  .caret {{ display:inline-block; transition:transform 0.15s; color:var(--muted); margin-right:4px; }}
  .file-card[open] .caret {{ transform:rotate(90deg); }}
  .file-name {{ font-weight:600; font-family:ui-monospace,SFMono-Regular,Menlo,monospace; word-break:break-all; }}
  .file-stat {{ color:var(--muted); font-size:12px; }}
  .code-scroll {{ max-height:780px; min-height:220px; overflow:auto; resize:vertical; }}
  body.pane-xl .code-scroll {{ max-height:1280px; }}
  body.pane-full .code-scroll {{ max-height:none; resize:none; }}
  .code-tbl {{ width:100%; border-collapse:collapse; font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12.5px; }}
  .code-tbl td {{ padding:3px 10px; border-bottom:1px solid #1e293b; vertical-align:top; }}
  .code-tbl td.ln {{ width:58px; color:var(--muted); text-align:right; user-select:none; }}
  .code-tbl td.st {{ width:150px; white-space:nowrap; }}
  .code-tbl pre {{ margin:0; white-space:pre-wrap; word-break:break-word; }}
  .row-e2e {{ background:rgba(16,185,129,0.12); }}
  .row-unit_only {{ background:rgba(59,130,246,0.12); }}
  .row-uncovered {{ background:rgba(239,68,68,0.20); }}
  .row-non_executable {{ opacity:0.65; }}
  .row-fold-sep {{ display:none; background:#0b1220; color:#93c5fd; text-align:center; font-size:12px; cursor:pointer; }}
  .row-fold-sep td {{ padding:6px 12px; border-top:1px dashed #334155; border-bottom:1px dashed #334155; }}
  .row-fold-sep:hover {{ background:#172554; color:#fff; }}
  body.mode-uncov-ctx .file-card[data-has-uncov="0"] {{ display:none; }}
  body.mode-uncov-ctx .file-card:not(.show-all-lines) .src-row[data-near-uncov="0"] {{ display:none; }}
  body.mode-uncov-ctx .file-card:not(.show-all-lines) .row-fold-sep {{ display:table-row; }}
  .row-flash {{ outline:2px solid #60a5fa; background:rgba(59,130,246,0.35) !important; }}
  .tag {{ display:inline-block; padding:1px 6px; border-radius:999px; font-size:12px; }}
  .tag-e2e {{ background:rgba(16,185,129,0.2); color:#6ee7b7; }}
  .tag-unit {{ background:rgba(59,130,246,0.2); color:#93c5fd; }}
  .tag-miss {{ background:rgba(239,68,68,0.25); color:#fca5a5; }}
  .tag-skip {{ color:var(--muted); }}
  @media (max-width: 768px) {{
    body {{ padding:12px; }}
    .code-tbl td.st {{ width:112px; }}
  }}
</style>
</head>
<body>
<div class="wrap">
  <h1 style="font-size:20px;margin:0 0 14px;">{_html.escape(title)}</h1>
  <div class="hero">
    <div class="kpi"><div class="lbl">真机 E2E Diff 覆盖率</div><div class="val val-e2e">{e2e_pct}%</div><div class="sub">{e2e_cov} / {exec_lines} 改动可执行行</div></div>
    <div class="kpi"><div class="lbl">单测 + 真机合并 Diff 覆盖率</div><div class="val val-merged">{merged_pct}%</div><div class="sub">{merged_cov} / {exec_lines} 改动可执行行</div></div>
    <div class="kpi"><div class="lbl">未覆盖改动行数</div><div class="val val-miss">{uncovered_cnt}</div><div class="sub">{len(hunks)} 个未覆盖区间</div></div>
  </div>
  {tiers_html}
  {hunks_html}
  {toolbar_html}
  {"".join(file_sections) or '<p style="color:#94a3b8;">当前 git diff 无改动可执行代码行。</p>'}
</div>
<script>
  var __paneModeIdx = 0;
  function setDiffLineMode(mode) {{
    var isUncov = (mode === 'uncov-ctx');
    document.body.classList.toggle('mode-uncov-ctx', isUncov);
    document.querySelectorAll('.file-card.show-all-lines').forEach(function(el) {{
      el.classList.remove('show-all-lines');
    }});
    var bAll = document.getElementById('btnViewAll');
    var bUnc = document.getElementById('btnViewUncovCtx');
    if (bAll && bUnc) {{
      bAll.classList.toggle('active', !isUncov);
      bUnc.classList.toggle('active', isUncov);
    }}
    if (isUncov) {{
      document.querySelectorAll('.file-card[data-has-uncov="1"]').forEach(function(d) {{ d.open = true; }});
    }}
  }}
  function expandFileAllLines(fid) {{
    var el = document.getElementById(fid);
    if (el) el.classList.add('show-all-lines');
  }}
  function toggleAllFileCards(openState) {{
    document.querySelectorAll('.file-card').forEach(function(d) {{
      if (getComputedStyle(d).display !== 'none') d.open = openState;
    }});
  }}
  function cycleCodePaneHeight() {{
    __paneModeIdx = (__paneModeIdx + 1) % 3;
    document.body.classList.remove('pane-xl', 'pane-full');
    var btn = document.getElementById('btnPaneHeight');
    if (__paneModeIdx === 1) {{
      document.body.classList.add('pane-xl');
      if (btn) btn.textContent = '↕ 视窗高度：加高 (1280px)';
    }} else if (__paneModeIdx === 2) {{
      document.body.classList.add('pane-full');
      if (btn) btn.textContent = '↕ 视窗高度：全高铺开';
    }} else {{
      if (btn) btn.textContent = '↕ 视窗高度：高窗 (780px)';
    }}
  }}
  function jumpToDiffFile(fid, ln) {{
    if (!fid) return;
    var card = document.getElementById(fid);
    if (!card) return;
    card.open = true;
    var row = document.getElementById(fid + '-L' + ln) || card;
    row.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
    row.classList.add('row-flash');
    setTimeout(function() {{ row.classList.remove('row-flash'); }}, 2200);
  }}
</script>
</body>
</html>
"""


def collect_diff_coverage(
    *,
    repo_path: str | Path = ".",
    platform: str = "android",
    base_ref: str = "HEAD",
    host: str = DEFAULT_PROBE_HOST,
    port: int = DEFAULT_PROBE_PORT,
    reset_probe: bool = False,
    exec_file: Optional[str | Path] = None,
    profraw_file: Optional[str | Path] = None,
    jacoco_xml: Optional[str | Path] = None,
    lcov_file: Optional[str | Path] = None,
    merge_lcov: Optional[str | Path] = None,
    merge_jacoco_xml: Optional[str | Path] = None,
    class_dirs: Optional[list[str | Path]] = None,
    source_dirs: Optional[list[str | Path]] = None,
    binary_path: Optional[str | Path] = None,
    extra_binaries: Optional[list[str | Path]] = None,
    jacococli_jar: Optional[str] = None,
    out_html: Optional[str | Path] = None,
    out_json: Optional[str | Path] = None,
    run_dir: Optional[str | Path] = None,
    include_untracked: Optional[bool] = None,
    exclude_tests: bool = True,
    trust_symbolizer_lines: bool = True,
    save_lcov_out: Optional[str | Path] = None,
    save_xml_out: Optional[str | Path] = None,
) -> dict[str, Any]:
    """End-to-end orchestrator: pull from probe (if needed) -> symbolize -> diff -> render."""
    e2e_cov: dict[str, FileCoverage] = {}
    unit_cov: dict[str, FileCoverage] = {}
    probe_meta: dict[str, Any] = {"source": "offline"}

    with tempfile.TemporaryDirectory(prefix="pp_cov_") as tmp:
        tmp_dir = Path(tmp)
        if not any([jacoco_xml, lcov_file, exec_file, profraw_file]):
            client = ProbeCoverageClient(host=host, port=port)
            ext_name = "coverage.profraw" if platform.lower() == "ios" else "coverage.exec"
            dump_res = client.dump_coverage(tmp_dir / ext_name, reset=reset_probe)
            probe_meta = dump_res
            if not dump_res.get("ok"):
                return {"ok": False, "stage": "probe_dump", "probe": dump_res}
            if not dump_res.get("enabled", False):
                return {
                    "ok": True,
                    "enabled": False,
                    "stage": "probe_dump",
                    "probe": dump_res,
                }
            if dump_res.get("format") == "llvm-profraw" or platform.lower() == "ios":
                profraw_file = dump_res["path"]
            else:
                exec_file = dump_res["path"]

        if exec_file and not jacoco_xml:
            if not class_dirs:
                return {
                    "ok": False,
                    "stage": "symbolize_jacoco",
                    "error": "class_dirs_required_for_jacoco_exec",
                }
            conv = convert_jacoco_exec_to_xml(
                exec_file,
                class_dirs=class_dirs,
                xml_out=tmp_dir / "jacoco.xml",
                jacococli_jar=jacococli_jar,
                source_dirs=source_dirs,
            )
            if not conv.get("ok"):
                return {"ok": False, "stage": "symbolize_jacoco", **conv}
            jacoco_xml = conv["xml_path"]

        if profraw_file and not lcov_file:
            if not binary_path:
                return {
                    "ok": False,
                    "stage": "symbolize_llvm",
                    "error": "binary_path_required_for_llvm_profraw",
                }
            conv = convert_llvm_profraw_to_lcov(
                profraw_file,
                binary_path=binary_path,
                lcov_out=tmp_dir / "e2e.lcov",
                extra_binaries=extra_binaries,
            )
            if not conv.get("ok"):
                return {"ok": False, "stage": "symbolize_llvm", **conv}
            lcov_file = conv["lcov_path"]

        if jacoco_xml:
            if save_xml_out:
                sx = Path(save_xml_out).expanduser().resolve()
                sx.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(jacoco_xml, sx)
            for k, v in parse_jacoco_xml(Path(jacoco_xml)).items():
                e2e_cov.setdefault(k, FileCoverage(path=k)).merge_from(v)
        if lcov_file:
            if save_lcov_out:
                sl = Path(save_lcov_out).expanduser().resolve()
                sl.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(lcov_file, sl)
            for k, v in parse_lcov(Path(lcov_file)).items():
                e2e_cov.setdefault(k, FileCoverage(path=k)).merge_from(v)
        if merge_lcov:
            for k, v in parse_lcov(Path(merge_lcov)).items():
                unit_cov.setdefault(k, FileCoverage(path=k)).merge_from(v)
        if merge_jacoco_xml:
            for k, v in parse_jacoco_xml(Path(merge_jacoco_xml)).items():
                unit_cov.setdefault(k, FileCoverage(path=k)).merge_from(v)

    try:
        report = compute_diff_coverage(
            repo_path=repo_path,
            e2e_coverage=e2e_cov,
            unit_coverage=unit_cov,
            base_ref=base_ref,
            include_untracked=include_untracked,
            exclude_tests=exclude_tests,
            trust_symbolizer_lines=trust_symbolizer_lines,
        )
    except Exception as exc:
        return {"ok": False, "stage": "git_diff", "error": str(exc)}
    report["ok"] = True
    report["enabled"] = True
    report["platform"] = platform.lower()
    report["probe"] = probe_meta

    if out_json:
        jp = Path(out_json).expanduser().resolve()
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        report["json_path"] = str(jp)

    if out_html:
        hp = Path(out_html).expanduser().resolve()
        hp.parent.mkdir(parents=True, exist_ok=True)
        hp.write_text(render_diff_coverage_html(report), encoding="utf-8")
        report["html_path"] = str(hp)

    if run_dir:
        rd = Path(run_dir).expanduser().resolve()
        rd.mkdir(parents=True, exist_ok=True)
        (rd / "diff_coverage.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        report["run_diff_coverage_json"] = str(rd / "diff_coverage.json")

    return report
