#!/usr/bin/env python3
"""Unit & integration tests for XCodeCross IDE backend (project model, profiler, HTTP APIs)."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IDE_DIR = ROOT / "tools" / "xcross-ide"
if str(IDE_DIR) not in sys.path:
    sys.path.insert(0, str(IDE_DIR))

from profiler_parser import inspect_profiler_artifact  # noqa: E402
from project_model import (  # noqa: E402
    XcodeProjectWorkspace,
    extract_symbols,
    read_ide_file,
    resolve_input_target,
    search_in_project,
    write_ide_file,
)
from server import start_server  # noqa: E402


class TestXCodeCrossIDE(unittest.TestCase):
    def test_canary2_project_parse(self):
        proj = ROOT / "samples" / "canaries" / "Canary2_MacUniversalApp" / "Canary2_MacUniversalApp.xcodeproj"
        if not proj.exists():
            self.skipTest("Canary2 project not present")
        target = resolve_input_target(proj)
        self.assertEqual(target["kind"], "xcodeproj")
        ws = XcodeProjectWorkspace(target)
        summary = ws.get_summary()
        self.assertEqual(summary["name"], "Canary2_MacUniversalApp")
        self.assertTrue(len(summary["targets"]) >= 1)
        self.assertEqual(summary["tree"]["isa"], "PBXProject")

    def test_extract_symbols_objc_and_metal(self):
        objc = """
#pragma mark - Rendering
@implementation AAPLRenderer
- (void)drawInMTKView:(MTKView *)view {
}
@end
"""
        syms = extract_symbols(objc, "objective-c")
        names = [s["name"] for s in syms]
        self.assertTrue(any("Rendering" in n for n in names))
        self.assertTrue(any("@implementation AAPLRenderer" in n for n in names))
        self.assertTrue(any("-drawInMTKView:" in n for n in names))

        msl = """
struct GBufferData { float4 albedo; };
vertex float4 gbuffer_vertex(uint vid [[vertex_id]]) { return float4(0); }
fragment float4 gbuffer_fragment() { return float4(1); }
"""
        msyms = extract_symbols(msl, "metal")
        mnames = [s["name"] for s in msyms]
        self.assertTrue(any("gbuffer_vertex()" in n for n in mnames))
        self.assertTrue(any("gbuffer_fragment()" in n for n in mnames))

    def test_read_write_preserve_crlf(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "sample.m"
            p.write_bytes(b"// line1\r\nint x = 1;\r\n")
            info = read_ide_file(p)
            self.assertEqual(info["language"], "objective-c")
            self.assertEqual(info["eol"], "CRLF")
            write_ide_file(p, "// line1\nint x = 2;\n")
            self.assertIn(b"\r\n", p.read_bytes())

    def test_profiler_parsers(self):
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            # Speedscope
            sp = tdp / "cpu.speedscope.json"
            sp.write_text(json.dumps({
                "exporter": "xcross",
                "shared": {"frames": [{"name": "main"}, {"name": "-[AAPLRenderer draw]"}]},
                "profiles": [{"samples": [[0, 1], [0, 1], [0]], "weights": [5, 5, 2]}],
            }), encoding="utf-8")
            res_sp = inspect_profiler_artifact(sp)
            self.assertEqual(res_sp["kind"], "speedscope")
            self.assertEqual(res_sp["hotspots"][0]["symbol"], "main")

            # Apple .ips crash report
            ips = tdp / "DeferredLighting.ips"
            header = json.dumps({"app_name": "DeferredLighting", "bundleID": "com.xcross.dl", "os_version": "macOS 26.5"})
            body = json.dumps({
                "exception": {"type": "EXC_BAD_ACCESS", "signal": "SIGSEGV"},
                "faultingThread": 0,
                "usedImages": [{"name": "DeferredLighting"}],
                "threads": [{"frames": [{"imageIndex": 0, "symbol": "-[AAPLRenderer draw]", "sourceFile": "AAPLRenderer.m", "sourceLine": 120}]}],
            })
            ips.write_text(header + "\n" + body, encoding="utf-8")
            res_ips = inspect_profiler_artifact(ips)
            self.assertEqual(res_ips["kind"], "crash_ips")
            self.assertEqual(res_ips["frames"][0]["symbol"], "-[AAPLRenderer draw]")

            # .wpaProfile
            wpa = ROOT / "examples" / "ios-cpu.wpaProfile"
            if wpa.exists():
                res_wpa = inspect_profiler_artifact(wpa)
                self.assertEqual(res_wpa["kind"], "wpaprofile")

    def test_http_server_endpoints(self):
        proj = ROOT / "samples" / "canaries" / "Canary2_MacUniversalApp" / "Canary2_MacUniversalApp.xcodeproj"
        srv, _, port = start_server(port=0, initial_path=str(proj) if proj.exists() else None)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=5) as r:
                data = json.loads(r.read().decode("utf-8"))
                self.assertTrue(data["ok"])
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=5) as r:
                st = json.loads(r.read().decode("utf-8"))
                self.assertTrue(st["ok"])
                if proj.exists():
                    self.assertEqual(st["workspace"]["name"], "Canary2_MacUniversalApp")
            # Breakpoint clear + toggle API (idempotent across runs)
            clr = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/debug/breakpoint/clear",
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(clr, timeout=5) as r:
                self.assertTrue(json.loads(r.read().decode("utf-8"))["ok"])

            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/debug/breakpoint/toggle",
                data=json.dumps({"file": str(ROOT / "README.md"), "line": 10}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                bp_res = json.loads(r.read().decode("utf-8"))
                self.assertTrue(bp_res["ok"])
                self.assertFalse(bp_res["removed"])
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
